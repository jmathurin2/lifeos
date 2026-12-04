#!/usr/bin/env python3
"""Let the personal agent know what you answered, through Hindsight (W-54, decision D-11).

WHY THIS FILE EXISTS
====================
Without it, an ask you checked off in the app is asked again tomorrow. Hermes' personal agent recalls from
the Hindsight bank `obsidian` (its profile's HINDSIGHT_BANK_ID), so that bank is the channel: each answer
becomes one plain fact a person would write, retained under a document id that is a function of the ask, so a
changed answer REPLACES the earlier fact and a cleared one RETRACTS it. Nothing under `~/.hermes/` is edited.

  answers.db (read-only)      the latest answer per ask, from POST /debrief/ask (W-53)
  lifeos.db  (read-only)      the ask's own words and which debrief it came from (the answer row has neither)
        |  an answer is SETTLED once it has been the latest for >= 10 minutes (the undo window)
        v
  retain   POST   /v1/default/banks/<bank>/memories  {items:[{content, timestamp, context, metadata,
                  document_id: "lifeos-ask-<ask_id>", tags: ["lifeos-answer","debrief-ask"], update_mode: "replace"}],
                  async: true, operation_id: <uuid5>}
  retract DELETE  /v1/default/banks/<bank>/documents/lifeos-ask-<ask_id>          (the answer was cleared)
        v
  answers_sent.db             this layer's ledger: what was sent for which answer row, with the operation id

SEMANTICS THAT WERE PROVED, not assumed (scratch bank, 2026-11-15; test_answers_to_hermes.py E2E repeats it)
  * `update_mode: "replace"` (also Hindsight's default) deletes the document's old facts and re-extracts: after a
    changed answer, recall finds ONLY the new sentence and the bank holds one document for the ask.
  * `DELETE .../documents/<id>` removes the document and its facts; recall then finds nothing. A second delete is a 404.
  * an async retain answers at once with an `operation_id`; the extraction runs on the server's local model and
    `GET .../operations/<id>` says pending / processing / completed / failed. The same client-supplied
    `operation_id` returns the original operation and creates no new work, so a retry cannot duplicate.

THE RULES IT KEEPS
==================
  * ONLY LOOPBACK. The one host this module talks to is 127.0.0.1 (or localhost / ::1), port 8889 by default; any other
    address is refused, and redirects are not followed.
  * ONLY TWO BANKS ARE EVER ALLOWED: `obsidian` and scratch banks named `lifeos-verify-<yyyymmdd>-<random>`. `personal`,
    `shared` and anything else is refused before a request is made.
  * AN OUTAGE SENDS NOTHING AND RECORDS NOTHING, exits 3, and the next tick retries. A single item that Hindsight
    refuses is not recorded either; the rest still go.
  * ORDER IS KEPT: an ask whose last operation has not finished is left alone (a retract that overtook an extraction
    would be undone by it), and every retry gets a new operation id so a FAILED operation is not "returned" again.
  * NOTHING PRINTED OR WRITTEN TO THE STATUS IS ANSWER TEXT: only counts and category sentences.
  * It never writes `answers.db`, `lifeos.db`, the vault or Hermes; it writes only its own ledger, status file, and
    the gitignored `answers_current.json` snapshot (W-57: settled answers of the last 14 days from `answers.db` alone,
    with no model in the path, refreshed atomically even during a Hindsight outage).

Exit codes: 0 ok (including "nothing to do") · 2 bad arguments · 3 Hindsight is unreachable or an item failed ·
5 filesystem problem.
"""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent

DEFAULT_URL = "http://127.0.0.1:8889"
DEFAULT_BANK = "obsidian"
BANK_OK = re.compile(r"^(obsidian|lifeos-verify-\d{8}-[a-z0-9]{4,16})$")
TAGS = ["lifeos-answer", "debrief-ask"]
DOC_PREFIX = "lifeos-ask-"
CONTEXT = "an answer to a debrief ask, recorded by lifeos"
SETTLE = timedelta(minutes=10)               # the undo window: an answer this young may still be changed
CURRENT_WINDOW = timedelta(days=14)          # W-57: answers_current.json holds settled answers of the last 14 days
NOT_YET_HOLD_DAYS = 3                        # W-57: a `not_yet` answer suppresses re-asking for 3 local days
LOCAL_TZ = ZoneInfo("America/Chicago")
NAMESPACE = uuid.UUID("7d0e2c3a-54a1-4f7e-9a53-1c0f6c1e0a54")   # operation ids are uuid5 of (bank, ask, answer row, attempt)
DEFAULT_ANSWERS = HERE / "answers.db"
DEFAULT_LIFEOS = HERE / "lifeos.db"
DEFAULT_LEDGER = HERE / "answers_sent.db"
CURRENT_NAME = "answers_current.json"
STATUS_NAME = "answers_sent.status"
NAME_ENV = "LIFEOS_DISPLAY_NAME"             # the same variable the API greets with; "the owner" when unset
LOCK_NAME = ".answers_sent.lock"
HTTP_TIMEOUT = 30

EXIT_OK, EXIT_ARGS, EXIT_HINDSIGHT, EXIT_FS = 0, 2, 3, 5
STATE_WORDS = {"done": "is done", "not_yet": "is not done yet", "wrong": "was wrong: the debrief should not have asked it"}
LABELS = {("morning", "morning"): "morning report", ("catchup", "afternoon"): "afternoon catch-up",
          ("catchup", "evening"): "evening catch-up"}
_CTRL = re.compile(r"[\x00-\x1f\x7f  ]")

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS sent (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  ask_id          TEXT    NOT NULL,
  answer_seq      INTEGER NOT NULL,
  action          TEXT    NOT NULL CHECK (action IN ('retain','retract')),
  state           TEXT    NOT NULL,
  bank            TEXT    NOT NULL,
  operation_id    TEXT,
  status          TEXT    NOT NULL CHECK (status IN ('accepted','completed','failed')),
  sent_at_utc     TEXT    NOT NULL,
  checked_at_utc  TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS sent_by_ask ON sent (ask_id, id DESC);
"""


class HindsightError(Exception):
    """A request that did not work. `.reason` is a CATEGORY, never text from an answer."""

    def __init__(self, reason: str, *, status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# what is said -- pure functions, tested on invented text
# --------------------------------------------------------------------------- #
def _clean(text, limit: int) -> str:
    s = _CTRL.sub(" ", str(text or ""))
    s = re.sub(r"[*_`]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return (s[: limit - 1].rstrip() + "…") if len(s) > limit else s


def _same(a: str, b: str) -> bool:
    key = lambda x: re.sub(r"\W+", " ", x.lower()).strip()      # noqa: E731
    return key(a) == key(b)


def day_words(dt: datetime) -> str:
    local = dt.astimezone(LOCAL_TZ)
    return f"{local.strftime('%a')} {local.day} {local.strftime('%b')}"


def debrief_label(kind: str, slot: str, day: str) -> str:
    base = LABELS.get((kind, slot), "debrief")
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{base} of {d.strftime('%a')} {d.day} {d.strftime('%b')}"
    except ValueError:
        return base


def compose(ctx: dict, answer: dict, name: str) -> str:
    """The sentence a person would write: who said what about which ask, when. No ids, no file names, no
    markup. `ctx` = {prompt, quote, kind, slot, debrief_date, debrief_kind}; `answer` = {state, note, at}."""
    when = day_words(parse_utc(answer["at"]))
    prompt = _clean(ctx["prompt"], 200)
    s = (f"On {when}, {name} said that the item \"{prompt}\" "
         f"(from the {debrief_label(ctx['debrief_kind'], ctx['slot'], ctx['debrief_date'])}) {STATE_WORDS[answer['state']]}.")
    quote = _clean(ctx.get("quote"), 300)
    if quote and not _same(quote, prompt):
        s += f" The debrief's own words were \"{quote}\"."
    note = _clean(answer.get("note"), 500)
    if note:
        s += f" {name}'s note: {note}"
    return s


def build_item(ask_id: str, ctx: dict, answer: dict, name: str) -> dict:
    return {
        "content": compose(ctx, answer, name),
        "timestamp": answer["at"],
        "context": CONTEXT,
        "metadata": {"source": "lifeos", "ask_id": ask_id, "state": answer["state"],
                     "debrief": f"{ctx['debrief_kind']}/{ctx['slot']}/{ctx['debrief_date']}"},
        "document_id": DOC_PREFIX + ask_id,
        "tags": list(TAGS),
        "update_mode": "replace",
    }


def operation_id(bank: str, ask_id: str, seq: int, attempt: int) -> str:
    """Deterministic, so a retry after a lost acknowledgement returns the ORIGINAL operation (no duplicate); a new
    `attempt` after a failed operation gives a new id, so the failure is not returned again."""
    return str(uuid.uuid5(NAMESPACE, f"{bank}/{ask_id}/{seq}/{attempt}"))


def build_current_snapshot(answers: list[dict], ctxs: dict[str, dict], now: datetime) -> dict:
    """W-57: current settled answers of the last 14 days, built strictly from `answer` rows (no model in the path).
    Excludes fresh (< SETTLE), older (> CURRENT_WINDOW), cleared (`open`), and orphan asks missing from `ctxs`."""
    settle_before = now - SETTLE
    window_after = now - CURRENT_WINDOW
    ranked: list[tuple[datetime, int, dict]] = []
    for a in answers:
        state = a.get("state")
        if state not in STATE_WORDS:
            continue
        at = parse_utc(a["at"])
        if at > settle_before or at < window_after:
            continue
        ctx = ctxs.get(a["ask_id"])
        if ctx is None:
            continue
        local_day = at.astimezone(LOCAL_TZ).date()
        suppress_until = (local_day + timedelta(days=NOT_YET_HOLD_DAYS)).isoformat() if state == "not_yet" else None
        note = _clean(a.get("note"), 500) or None
        ranked.append((at, int(a.get("seq") or 0), {
            "ask_id": a["ask_id"],
            "state": state,
            "note": note,
            "answered_at_utc": a["at"],
            "answered_date": local_day.isoformat(),
            "suppress_until_date": suppress_until,
            "prompt": _clean(ctx["prompt"], 200),
            "quote": _clean(ctx.get("quote"), 300),
            "source_debrief": {
                "kind": ctx["debrief_kind"],
                "slot": ctx["slot"],
                "date": ctx["debrief_date"],
                "label": debrief_label(ctx["debrief_kind"], ctx["slot"], ctx["debrief_date"]),
            },
        }))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    items = [item for _, _, item in ranked]
    return {
        "v": 1,
        "generated_at_utc": iso(now),
        "window_days": CURRENT_WINDOW.days,
        "settle_minutes": int(SETTLE.total_seconds() // 60),
        "not_yet_suppress_days": NOT_YET_HOLD_DAYS,
        "count": len(items),
        "answers": items,
    }


def write_current(path: Path, doc: dict) -> None:
    """Atomically write `answers_current.json` (gitignored personal text; never logged)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Hindsight
# --------------------------------------------------------------------------- #
def check_url(url: str) -> str:
    """The base URL, or HindsightError: loopback only (the box's own Hindsight), http, no credentials."""
    parts = urlparse(url)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise HindsightError("the Hindsight URL is not a plain http URL")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80, proto=socket.IPPROTO_TCP)
    except OSError:
        raise HindsightError("the Hindsight host did not resolve") from None
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_loopback:
            raise HindsightError("the Hindsight host is not loopback: refusing to send an answer anywhere else")
    return url.rstrip("/")


def check_bank(bank: str) -> str:
    if not BANK_OK.fullmatch(bank or ""):
        raise HindsightError("that memory bank is not one this module may write to")
    return bank


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class Hindsight:
    """The four calls this module makes. A fake with the same four methods stands in for it in the unit tests."""

    def __init__(self, base: str, bank: str):
        self.base, self.bank = check_url(base), check_bank(bank)

    def _call(self, method: str, path: str, body=None, timeout: float = HTTP_TIMEOUT):
        req = urllib.request.Request(
            self.base + path, method=method, data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()                              # the body is never read or echoed: it can quote the input
            return code, None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise HindsightError(f"Hindsight could not be reached ({type(exc).__name__})") from None

    def healthy(self) -> bool:
        try:
            status, _ = self._call("GET", "/health", timeout=8)
        except HindsightError:
            return False
        return status == 200

    def retain(self, item: dict, op_id: str) -> str:
        """Queue one item (async); returns the operation id Hindsight acknowledged."""
        status, body = self._call("POST", f"/v1/default/banks/{quote(self.bank)}/memories",
                                  {"items": [item], "async": True, "operation_id": op_id})
        if status != 200 or not isinstance(body, dict) or body.get("success") is not True:
            raise HindsightError(f"Hindsight refused the item (HTTP {status})", status=status)
        return str(body.get("operation_id") or op_id)

    def operation(self, op_id: str) -> str:
        """pending | processing | completed | failed | cancelled | unknown."""
        status, body = self._call("GET", f"/v1/default/banks/{quote(self.bank)}/operations/{quote(op_id)}")
        if status == 404:
            return "unknown"
        if status != 200 or not isinstance(body, dict):
            raise HindsightError(f"Hindsight could not report an operation (HTTP {status})", status=status)
        return str(body.get("status") or "unknown")

    def retract(self, document_id: str) -> bool:
        """Delete the document; True when it was there, False when it already was not (404). Either way it is gone."""
        status, _ = self._call("DELETE", f"/v1/default/banks/{quote(self.bank)}/documents/{quote(document_id)}")
        if status == 200:
            return True
        if status == 404:
            return False
        raise HindsightError(f"Hindsight refused the retraction (HTTP {status})", status=status)


# --------------------------------------------------------------------------- #
# what there is to send
# --------------------------------------------------------------------------- #
def latest_answers(path: Path) -> list[dict]:
    """The LATEST row per ask of answers.db, oldest first. Read-only; a missing file is no answers."""
    if not path.is_file():
        return []
    con = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT a.seq, a.ask_id, a.state, a.note, a.answered_at_utc AS at FROM answer a"
            " WHERE a.seq = (SELECT MAX(b.seq) FROM answer b WHERE b.ask_id = a.ask_id) ORDER BY a.seq").fetchall()
    except sqlite3.OperationalError:
        return []                                    # the file exists but has no answers table yet
    finally:
        con.close()
    return [dict(r) for r in rows]


def ask_contexts(path: Path, ask_ids: list[str]) -> dict[str, dict]:
    """{ask_id: {prompt, quote, kind, slot, debrief_date, debrief_kind}} from the read model, read-only. An ask the
    read model no longer holds is simply absent."""
    if not ask_ids or not path.is_file():
        return {}
    con = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro&immutable=1", uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        marks = ",".join("?" * len(ask_ids))
        rows = con.execute(
            "SELECT a.ask_id, a.prompt, a.quote, a.kind, d.slot, d.debrief_date, d.kind AS debrief_kind"
            " FROM debrief_ask a JOIN debrief d ON d.id = a.debrief_id WHERE a.ask_id IN (" + marks + ")", ask_ids).fetchall()
    except sqlite3.OperationalError:
        return {}
    finally:
        con.close()
    return {r["ask_id"]: dict(r) for r in rows}


def open_ledger(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(LEDGER_SCHEMA)
    return con


def last_rows(con: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """The newest ledger row per ask."""
    rows = con.execute("SELECT * FROM sent s WHERE s.id = (SELECT MAX(id) FROM sent t WHERE t.ask_id = s.ask_id)").fetchall()
    return {r["ask_id"]: r for r in rows}


def last_good(con: sqlite3.Connection, ask_id: str):
    """The newest row for the ask that is NOT a failure: what Hindsight holds (or is about to)."""
    return con.execute("SELECT * FROM sent WHERE ask_id = ? AND status != 'failed' ORDER BY id DESC LIMIT 1", (ask_id,)).fetchone()


def plan(answers: list[dict], ledger: sqlite3.Connection, now: datetime) -> dict:
    """Decide what each answer needs. Returns {'send': [(answer, 'retain'|'retract')], 'settling': n, 'in_flight': n,
    'done': n}. Pure over the two stores: it sends nothing."""
    out = {"send": [], "settling": 0, "in_flight": 0, "done": 0}
    last = last_rows(ledger)
    for a in answers:
        row = last.get(a["ask_id"])
        if row is not None and row["status"] == "accepted":
            out["in_flight"] += 1                    # its last operation has not finished: do not overtake it
            continue
        if parse_utc(a["at"]) > now - SETTLE:
            out["settling"] += 1                     # the undo window is still open
            continue
        good = last_good(ledger, a["ask_id"])
        if a["state"] == "open":
            if good is not None and good["action"] == "retain":
                out["send"].append((a, "retract"))
            else:
                out["done"] += 1                     # cleared, and Hindsight never held it (or already retracted)
            continue
        if good is not None and good["action"] == "retain" and good["answer_seq"] == a["seq"] and good["state"] == a["state"]:
            out["done"] += 1
            continue
        out["send"].append((a, "retain"))
    return out


# --------------------------------------------------------------------------- #
# one pass
# --------------------------------------------------------------------------- #
def resolve_operations(ledger: sqlite3.Connection, hs, now: datetime) -> dict:
    """Ask Hindsight how each accepted operation ended. completed -> completed; failed / cancelled / unknown -> failed
    (the next plan() sends it again under a new operation id); still running -> left as it is."""
    seen = {"completed": 0, "failed": 0, "running": 0}
    for row in ledger.execute("SELECT id, operation_id FROM sent WHERE status = 'accepted'").fetchall():
        status = hs.operation(row["operation_id"])
        if status == "completed":
            new = "completed"
        elif status in ("failed", "cancelled", "unknown"):
            new = "failed"
        else:
            seen["running"] += 1
            continue
        ledger.execute("UPDATE sent SET status = ?, checked_at_utc = ? WHERE id = ?", (new, iso(now), row["id"]))
        seen[new] += 1
    ledger.commit()
    return seen


def write_status(path: Path, ok: bool, reason: str | None, counts: dict, now: datetime) -> None:
    """The last run's outcome for the importer's `debriefs` note: counts and a category sentence, never a word of an answer."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".partial")
        tmp.write_text(json.dumps({"v": 1, "at_utc": iso(now), "ok": ok, "reason": reason, **counts}) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def counts_of(ledger: sqlite3.Connection, answers: list[dict], pl: dict, orphans: int) -> dict:
    sent = failing = 0
    for ask_id, row in last_rows(ledger).items():
        if row["action"] == "retain" and row["status"] == "completed":
            sent += 1
        elif row["status"] == "failed":
            failing += 1
    waiting = pl["settling"] + pl["in_flight"] + len(pl["send"]) - orphans    # an orphan can never be sent: not 'waiting'
    return {"waiting": waiting, "sent": sent, "failing": failing, "orphans": orphans}


def sweep(answers_db: Path, lifeos_db: Path, ledger_path: Path, status_path: Path, hs, *, name: str, now: datetime,
          current_path: Path | None = None, log=print) -> int:
    """One pass. Returns an exit code. Prints counts only."""
    answers = latest_answers(answers_db)
    # W-57: always refresh answers_current.json from answers.db alone, before any Hindsight check or early exit.
    cur_path = current_path if current_path is not None else ledger_path.with_name(CURRENT_NAME)
    settle_before = now - SETTLE
    window_after = now - CURRENT_WINDOW
    eligible_ids = [a["ask_id"] for a in answers
                    if a.get("state") in STATE_WORDS and window_after <= parse_utc(a["at"]) <= settle_before]
    current_doc = build_current_snapshot(answers, ask_contexts(lifeos_db, eligible_ids), now)
    write_current(cur_path, current_doc)

    ledger = open_ledger(ledger_path)
    try:
        resolved_before = {"completed": 0, "failed": 0, "running": 0}
        pending_ops = ledger.execute("SELECT COUNT(*) FROM sent WHERE status = 'accepted'").fetchone()[0]
        pl = plan(answers, ledger, now)
        if not pending_ops and not pl["send"]:
            counts = counts_of(ledger, answers, pl, 0)
            log(f"answers: {len(answers)} answered ask(s); nothing to send ({pl['settling']} settling, {pl['done']} already sent or cleared; current {current_doc['count']})")
            write_status(status_path, True, None, counts, now)
            return EXIT_OK
        # Hindsight is probed BEFORE anything is sent or recorded: an outage touches nothing but the status line.
        if not hs.healthy():
            counts = counts_of(ledger, answers, pl, 0)
            log(f"answers: Hindsight is not answering; nothing was sent or recorded (current {current_doc['count']})")
            write_status(status_path, False, "Hindsight is not answering", counts, now)
            return EXIT_HINDSIGHT
        try:
            resolved_before = resolve_operations(ledger, hs, now)
        except HindsightError as exc:
            counts = counts_of(ledger, answers, pl, 0)
            log(f"answers: could not check earlier operations: {exc.reason}")
            write_status(status_path, False, exc.reason, counts, now)
            return EXIT_HINDSIGHT
        pl = plan(answers, ledger, now)                  # again: finished operations free their asks
        ctxs = ask_contexts(lifeos_db, [a["ask_id"] for a, _ in pl["send"]])
        sent_n = retracted_n = failed_n = orphans = 0
        reasons: list[str] = []
        for a, action in pl["send"]:
            ctx = ctxs.get(a["ask_id"])
            if ctx is None and action == "retain":
                orphans += 1                             # the read model no longer holds this ask: nothing to say about it
                continue
            attempt = ledger.execute("SELECT COUNT(*) FROM sent WHERE ask_id = ? AND answer_seq = ?", (a["ask_id"], a["seq"])).fetchone()[0]
            try:
                if action == "retain":
                    op = operation_id(hs.bank, a["ask_id"], a["seq"], attempt)
                    got = hs.retain(build_item(a["ask_id"], ctx, a, name), op)
                    status, op_id = "accepted", got
                else:
                    hs.retract(DOC_PREFIX + a["ask_id"])
                    status, op_id = "completed", None
            except HindsightError as exc:
                failed_n += 1
                reasons.append(exc.reason)
                continue                                 # not recorded: the next tick tries again
            ledger.execute(
                "INSERT INTO sent (ask_id, answer_seq, action, state, bank, operation_id, status, sent_at_utc)"
                " VALUES (?,?,?,?,?,?,?,?)", (a["ask_id"], a["seq"], action, a["state"], hs.bank, op_id, status, iso(now)))
            ledger.commit()
            sent_n += action == "retain"
            retracted_n += action == "retract"
        pl = plan(answers, ledger, now)
        counts = counts_of(ledger, answers, pl, orphans)
        log(f"answers: {len(answers)} answered ask(s); sent {sent_n}, retracted {retracted_n}, failed {failed_n}, orphans {orphans}; "
            f"earlier operations completed {resolved_before['completed']}, failed {resolved_before['failed']}, still running {resolved_before['running']}; "
            f"now waiting {counts['waiting']}, held by Hindsight {counts['sent']}, failing {counts['failing']}")
        if failed_n or resolved_before["failed"]:
            write_status(status_path, False, reasons[0] if reasons else "an earlier operation failed", counts, now)
            return EXIT_HINDSIGHT
        write_status(status_path, True, None, counts, now)
        return EXIT_OK
    finally:
        ledger.close()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--answers", default=os.environ.get("LIFEOS_ANSWERS_DB", str(DEFAULT_ANSWERS)), metavar="PATH")
    p.add_argument("--lifeos", default=os.environ.get("LIFEOS_DB", str(DEFAULT_LIFEOS)), metavar="PATH")
    p.add_argument("--ledger", default=os.environ.get("LIFEOS_ANSWERS_LEDGER", str(DEFAULT_LEDGER)), metavar="PATH")
    p.add_argument("--current", default=os.environ.get("LIFEOS_ANSWERS_CURRENT", ""), metavar="PATH")
    p.add_argument("--url", default=os.environ.get("LIFEOS_HINDSIGHT_URL", DEFAULT_URL), metavar="URL")
    p.add_argument("--bank", default=os.environ.get("LIFEOS_HINDSIGHT_BANK", DEFAULT_BANK))
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        hs = Hindsight(args.url, args.bank)
    except HindsightError as exc:
        print(f"answers: {exc.reason}", file=sys.stderr)
        return EXIT_ARGS
    ledger = Path(os.path.expanduser(args.ledger)).resolve()
    status = ledger.with_name(STATUS_NAME)
    current = Path(os.path.expanduser(args.current)).resolve() if args.current else ledger.with_name(CURRENT_NAME)
    name = (os.environ.get(NAME_ENV) or "").strip() or "the owner"
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        lock = open(ledger.parent / LOCK_NAME, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            print("answers: another pass is running; leaving it to finish")
            return EXIT_OK
    except OSError as exc:
        print(f"answers: cannot use {ledger.parent.name}/ ({type(exc).__name__})", file=sys.stderr)
        return EXIT_FS
    try:
        return sweep(Path(os.path.expanduser(args.answers)), Path(os.path.expanduser(args.lifeos)), ledger, status, hs,
                     name=name, now=utc_now(), current_path=current)
    except (sqlite3.Error, OSError) as exc:
        print(f"answers: a local storage problem ({type(exc).__name__})", file=sys.stderr)
        return EXIT_FS
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
