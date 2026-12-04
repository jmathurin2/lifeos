#!/usr/bin/env python3
"""Person & Event Relationship Prep Context Gatherer (W-84).

WHY THIS FILE EXISTS
====================
Before seeing someone (spouse, kids, friends, colleagues) or walking into an event, you want a
grounded, relationship-first brief — where you left off, threads worth picking back up, open
commitments, deeper questions to ask, and honest blind spots.

This module is the single shared, deterministic, strictly read-only gatherer used by both:
  1. `api/main.py` (`POST /prep` in the LifeOS PWA), and
  2. Hermes' `person-prep` skill (`~/.hermes/profiles/personal/skills/person-prep/SKILL.md`).

THE RULES IT KEEPS
==================
  * READ-ONLY UPSTREAMS. `lifeos.db` and `answers.db` are opened `mode=ro` (never writable).
    Nothing on disk is mutated.
  * CANONICAL STORES ONLY. SMS is read exclusively from `source='sms' AND source_store='sms'`
    (never summed with `events.db`'s 3-day projection, per docs/00 §2).
  * CANONICAL CLOCK ONLY. Every sort, window, and age uses `occurred_at_utc` (never raw
    `occurred_at`), emitting `_utc` timestamps everywhere and converting to `America/Chicago`
    only for human-readable local labels.
  * FULL-ARCHIVE LATEST TOUCHPOINTS. Rather than dropping friends you haven't texted in 6 months,
    queries pull the newest N matching rows across the archive with explicit timestamps.
  * LOOPBACK-ONLY HINDSIGHT. Optional recall calls `127.0.0.1:8889/v1/default/banks/obsidian/...`
    only (non-loopback hosts and unapproved banks are refused; redirects disabled). Outages
    degrade cleanly and are reported in `coverage.gaps`.
  * HONEST COVERAGE (G5). Always reports known visibility holes (e.g., RCS 1:1 gap, rolling
    calendar window, stale feeds, Hindsight offline) so silence is never mistaken for nothing
    happening.

Exit codes: 0 ok · 2 bad arguments · 4 read model missing/unreadable.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote as urlquote, urlparse
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent

RECORD_VERSION = 1
LOCAL_TZ = ZoneInfo("America/Chicago")
UTC = timezone.utc

DEFAULT_DB = HERE / "lifeos.db"
DEFAULT_ANSWERS_DB = HERE / "answers.db"
DEFAULT_HINDSIGHT_URL = os.environ.get("LIFEOS_HINDSIGHT_URL", "http://127.0.0.1:8889")
DEFAULT_HINDSIGHT_BANK = os.environ.get("LIFEOS_HINDSIGHT_BANK", "obsidian")
HINDSIGHT_BANK_OK = re.compile(r"^(obsidian|lifeos-verify-\d{8}-[a-z0-9]{4,16})$")
HINDSIGHT_TIMEOUT = 10.0

EXIT_OK, EXIT_ARGS, EXIT_SOURCE = 0, 2, 4

MAX_SMS_DEFAULT = 30
MAX_EMAIL_DEFAULT = 12
MAX_CALENDAR_DEFAULT = 10
MAX_LEDGER_DEFAULT = 15
MAX_DEBRIEF_DEFAULT = 8
MAX_HINDSIGHT_DEFAULT = 15
MAX_MSG_NOTIF_DEFAULT = 15
MSG_NOTIF_SMS_DEDUPE_WINDOW_S = 180

MESSAGING_NOTIF_PACKAGES = frozenset({
    "com.google.android.apps.messaging",
    "com.groupme.android",
})

_WS_RE = re.compile(r"\s+")
_NON_WORD_RE = re.compile(r"[^a-z0-9]+")

# Leading conversational prefixes stripped when parsing a free-form prep request.
_PREP_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"(?:can\s+you\s+|could\s+you\s+|please\s+)?"
    r"(?:give\s+me\s+(?:a\s+)?|do\s+(?:a\s+)?|run\s+(?:a\s+)?)?"
    r"(?:deep\s+dive\s+|full\s+|quick\s+|short\s+|detailed\s+)?"
    r"(?:prep(?:\s+brief|\s+me)?|brief(?:\s+me)?|catch\s+me\s+up|update\s+me|dossier|summary|meeting\s+prep)"
    r"(?:\s+(?:me\s+)?(?:for|on|about|before|with))?"
    r"|(?:i(?:'m|\s+am)\s+)?(?:about\s+to\s+see|going\s+to\s+see|meeting(?:\s+with)?|catching\s+up\s+with|seeing|heading\s+to)"
    r"|(?:before\s+(?:i\s+see|seeing|my|the))"
    r")\s+",
    re.I,
)
_DEEP_HINT_RE = re.compile(
    r"\b(deep\s+dive|full\s+prep|full\s+brief|detailed|in\s+depth|thorough|everything\s+about|long\s+version)\b",
    re.I,
)
_STOPWORDS = frozenset({
    "a", "an", "and", "about", "at", "be", "before", "brief", "by", "call", "catch", "catching",
    "coffee", "deep", "detailed", "dinner", "dive", "do", "event", "for", "from", "full", "get",
    "give", "going", "have", "heading", "help", "i", "im", "in", "is", "it", "lunch", "me",
    "meet", "meeting", "my", "next", "of", "on", "our", "please", "pm", "am", "prep", "prepare",
    "quick", "see", "seeing", "session", "short", "someone", "talk", "the", "this", "to", "today",
    "tomorrow", "tonight", "up", "update", "we", "with", "you",
})

# Reuse lightweight SMS noise filters so OTP/reactions never crowd out real conversation.
_SMS_NOISE_RE = re.compile(
    r"(?:your\s+verification\s+code|enter\s+code|\botp\b|t-mobile:|verizon:|bankofamerica|"
    r"chase\s+alert|liked\s+an\s+image|loved\s+an\s+image|"
    r"(?:verification|security|login|sign-?in|one-?time|2fa|auth(?:entication)?|confirmation)\s+code|"
    r"\b\d{4,8}\s+is\s+your\b|\breply\s+stop\b|\btext\s+stop\b|\bopt\s*out\b)",
    re.I,
)
_SHORTCODE_TITLE_RE = re.compile(r"^\d{4,6}$")
_REACTION_PREFIX_RE = re.compile(
    r"^(?:liked|loved|laughed\s+at|emphasized|disliked|questioned)\s+"
    r"(?:a\s+(?:message|photo|video|image)|an\s+image|[\"\u201c])",
    re.I,
)


class _LoopbackNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_LOOPBACK_OPENER = urllib.request.build_opener(_LoopbackNoRedirect)


class PrepContextError(Exception):
    """Category-only error (never echoes personal text)."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(stamp: str | None) -> datetime | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    s = stamp.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def fmt_local_label(stamp: str | None) -> str | None:
    dt = parse_utc(stamp)
    if dt is None:
        return None
    loc = dt.astimezone(LOCAL_TZ)
    hour = loc.hour % 12 or 12
    ampm = "am" if loc.hour < 12 else "pm"
    return f"{loc.strftime('%a %b')} {loc.day}, {loc.year} {hour}:{loc.minute:02d} {ampm} {loc.tzname()}"


def clean_text(text: str | None, limit: int = 360) -> str:
    if not text:
        return ""
    s = _WS_RE.sub(" ", str(text)).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "\u2026"


def open_ro(path: Path) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only (`mode=ro`, fallback `immutable=1` if WAL sidecars absent)."""
    resolved = str(Path(path).resolve())
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        uri = f"file:{urlquote(resolved)}{suffix}"
        try:
            con = sqlite3.connect(uri, uri=True)
            con.row_factory = sqlite3.Row
            con.execute("SELECT 1").fetchone()
            return con
        except sqlite3.OperationalError:
            continue
    raise PrepContextError(f"could not open SQLite store read-only: {Path(path).name}")


def check_loopback_url(url: str) -> str:
    """Validate `url` resolves strictly to a loopback address (127.0.0.1 / ::1)."""
    parts = urlparse(str(url or ""))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PrepContextError("hindsight URL is not a valid http(s) address")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80, proto=socket.IPPROTO_TCP)
    except OSError:
        raise PrepContextError("hindsight host did not resolve") from None
    if not infos:
        raise PrepContextError("hindsight host did not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_loopback:
            raise PrepContextError("hindsight host is not loopback — refusing non-local call")
    return str(url).rstrip("/")


def wants_deep_dive(query: str | None) -> bool:
    """Detect whether a free-form prep request explicitly asks for a deep dive."""
    return bool(query and _DEEP_HINT_RE.search(query))


def extract_target(query: str | None) -> tuple[str, list[str]]:
    """Strip conversational prep phrasing to extract the target subject and search tokens."""
    raw = _WS_RE.sub(" ", str(query or "")).strip()
    if not raw:
        return "", []
    cleaned = raw
    for _ in range(3):
        nxt = _PREP_PREFIX_RE.sub("", cleaned).strip(" ?!.,;:-—–\"'")
        if nxt == cleaned:
            break
        cleaned = nxt
    # Strip trailing time/deep-dive fluff if something substantive remains before it
    tail_stripped = re.sub(
        r"\s+(?:today|tomorrow|tonight|later|please|deep\s+dive|full\s+prep|detailed)$",
        "",
        cleaned,
        flags=re.I,
    ).strip(" ?!.,;:-—–\"'")
    subject = tail_stripped if len(tail_stripped) >= 2 else (cleaned or raw)

    tokens: list[str] = []
    seen: set[str] = set()
    for part in _NON_WORD_RE.split(subject.lower()):
        if len(part) >= 2 and part not in _STOPWORDS and part not in seen:
            seen.add(part)
            tokens.append(part)
    if not tokens:
        for part in _NON_WORD_RE.split(raw.lower()):
            if len(part) >= 2 and part not in seen:
                seen.add(part)
                tokens.append(part)
    return subject, tokens[:6]


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (ValueError, TypeError):
        return []


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _table_cols(con: sqlite3.Connection, name: str) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute(f"PRAGMA table_info({name})").fetchall()}
    except sqlite3.OperationalError:
        return set()


def _digits_tail(value: str | None) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    return digits[-10:] if len(digits) >= 7 else ""


def _matches_terms(haystack: str | None, subject_low: str, tokens: list[str]) -> bool:
    if not haystack:
        return False
    low = haystack.lower()
    if subject_low and len(subject_low) >= 2 and subject_low in low:
        return True
    if not tokens:
        return False
    if len(tokens) == 1:
        return bool(re.search(rf"\b{re.escape(tokens[0])}", low))
    # For multi-word subjects (e.g. "Alice Smith" or "Dentist Bob"), match if all tokens appear
    # or any distinctive token (>= 3 chars) matches a word boundary.
    if all(t in low for t in tokens):
        return True
    return any(len(t) >= 3 and re.search(rf"\b{re.escape(t)}\b", low) for t in tokens)


def _match_people(
    con: sqlite3.Connection,
    subject: str,
    tokens: list[str],
    extra_person_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    if not _table_exists(con, "person"):
        return []
    cols = _table_cols(con, "person")
    select_cols = [
        c for c in ("id", "display_name", "alias", "role", "handles", "numbers", "emails",
                    "upstream_actor", "is_household", "notes")
        if c in cols
    ]
    rows = con.execute(f"SELECT {', '.join(select_cols)} FROM person ORDER BY id ASC").fetchall()
    subj_low = subject.lower().strip()
    extra_ids = extra_person_ids or set()

    scored: list[tuple[int, dict[str, Any]]] = []
    for r in rows:
        d = dict(r)
        pid = int(d["id"])
        name = str(d.get("display_name") or "").strip()
        alias = str(d.get("alias") or "").strip()
        actor = str(d.get("upstream_actor") or "").strip()
        emails = [str(x).strip() for x in _parse_json_list(d.get("emails")) if x]
        numbers = [str(x).strip() for x in _parse_json_list(d.get("numbers")) if x]
        handles = _parse_json_list(d.get("handles"))
        for h in handles:
            if isinstance(h, dict):
                val = str(h.get("value") or "").strip()
                htype = str(h.get("type") or "").lower()
                if htype == "email" and val and val not in emails:
                    emails.append(val)
                elif htype == "phone" and val and val not in numbers:
                    numbers.append(val)

        score = 0
        if pid in extra_ids:
            score = max(score, 90)
        name_low = name.lower()
        alias_low = alias.lower()
        actor_low = actor.lower()
        if subj_low:
            if name_low == subj_low or (alias_low and alias_low == subj_low):
                score = max(score, 100)
            elif (name_low and subj_low in name_low) or (alias_low and subj_low in alias_low):
                score = max(score, 85)
            elif (name_low and name_low in subj_low and len(name_low) >= 3) or (
                alias_low and alias_low in subj_low and len(alias_low) >= 3
            ):
                score = max(score, 80)
            elif actor_low and subj_low in actor_low:
                score = max(score, 70)
        for tok in tokens:
            if len(tok) < 2:
                continue
            if any(re.search(rf"\b{re.escape(tok)}\b", s) for s in (name_low, alias_low, actor_low) if s):
                score = max(score, 75)
            elif any(tok in e.lower() for e in emails):
                score = max(score, 65)

        if score > 0:
            scored.append((
                score,
                {
                    "id": pid,
                    "display_name": name or alias or f"Person {pid}",
                    "role": d.get("role"),
                    "is_household": bool(d.get("is_household")),
                    "numbers": numbers,
                    "emails": emails,
                    "match_score": score,
                },
            ))

    scored.sort(key=lambda x: (-x[0], x[1]["id"]))
    return [item for _, item in scored[:5]]


def _load_latest_answers(answers_db: Path | None) -> tuple[dict[str, dict[str, Any]], str]:
    """Read latest answer per ask_id from `answers.db` strictly read-only."""
    if answers_db is None or not Path(answers_db).exists():
        return {}, "absent"
    try:
        con = open_ro(Path(answers_db))
    except PrepContextError:
        return {}, "unreadable"
    try:
        if not _table_exists(con, "answer"):
            return {}, "absent"
        rows = con.execute(
            """
            SELECT a.ask_id, a.state, a.note, a.answered_at_utc
            FROM answer a
            JOIN (SELECT ask_id, MAX(seq) AS max_seq FROM answer GROUP BY ask_id) m
              ON m.ask_id = a.ask_id AND m.max_seq = a.seq
            """
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            if r["state"] == "open":
                continue
            out[str(r["ask_id"])] = {
                "state": str(r["state"]),
                "note": r["note"],
                "answered_at_utc": r["answered_at_utc"],
            }
        return out, "ok"
    except sqlite3.OperationalError:
        return {}, "unreadable"
    finally:
        con.close()


def recall_hindsight(
    query: str,
    *,
    base_url: str = DEFAULT_HINDSIGHT_URL,
    bank: str = DEFAULT_HINDSIGHT_BANK,
    max_tokens: int = 1200,
    limit: int = MAX_HINDSIGHT_DEFAULT,
    timeout: float = HINDSIGHT_TIMEOUT,
) -> tuple[list[dict[str, Any]], str]:
    """Query loopback Hindsight `memories/recall` read-only. Never raises on outage."""
    if not query or not query.strip():
        return [], "skipped"
    if not HINDSIGHT_BANK_OK.match(str(bank or "")):
        raise PrepContextError("hindsight bank is not allowlisted")
    base = check_loopback_url(base_url)
    url = f"{base}/v1/default/banks/{urlquote(bank, safe='')}/memories/recall"
    payload = json.dumps({"query": query.strip()[:240], "max_tokens": int(max_tokens)}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with _LOOPBACK_OPENER.open(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        return [], "unavailable"

    items = raw.get("results") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(items, list):
        return [], "ok"

    facts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        if isinstance(it, str):
            text = clean_text(it, 360)
            ts = None
            src = None
        elif isinstance(it, dict):
            text = clean_text(
                it.get("text") or it.get("content") or it.get("fact") or it.get("memory") or "",
                360,
            )
            ts = it.get("occurred_start") or it.get("mentioned_at") or it.get("timestamp")
            src = it.get("document_id") or it.get("context") or it.get("type")
        else:
            continue
        if not text:
            continue
        norm = text.lower()
        if norm in seen:
            continue
        seen.add(norm)
        dt = parse_utc(str(ts)) if ts else None
        facts.append({
            "text": text,
            "occurred_at_utc": iso_utc(dt) if dt else None,
            "source": str(src)[:80] if src else None,
        })
        if len(facts) >= limit:
            break
    return facts, "ok"


def _gather_calendar(
    con: sqlite3.Connection,
    *,
    event_id: int | None,
    subject_low: str,
    tokens: list[str],
    person_ids: set[int],
    now: datetime,
    limit: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], set[int]]:
    """Return (focus_event, upcoming_events, crossrefs, discovered_person_ids)."""
    if not _table_exists(con, "event"):
        return None, [], [], set()
    cols = _table_cols(con, "event")
    has_part = "participants" in cols
    part_sel = "participants" if has_part else "'[]' AS participants"
    rows = con.execute(
        f"""
        SELECT id, actor_id, {part_sel}, occurred_at_utc, window_start_at, window_end_at,
               all_day, title, summary, body, raw
        FROM event
        WHERE source = 'calendar' AND ignored_at IS NULL
        ORDER BY occurred_at_utc ASC, id ASC
        """
    ).fetchall()

    focus: dict[str, Any] | None = None
    matched: list[dict[str, Any]] = []
    extra_pids: set[int] = set()
    cutoff_upcoming = now - timedelta(hours=2)

    for r in rows:
        rid = int(r["id"])
        title = clean_text(r["title"] or r["summary"] or "", 200)
        body = clean_text(r["body"], 260)
        parts = _parse_json_list(r["participants"])
        row_pids: set[int] = set()
        if r["actor_id"] is not None:
            try:
                row_pids.add(int(r["actor_id"]))
            except (TypeError, ValueError):
                pass
        for p in parts:
            try:
                row_pids.add(int(p))
            except (TypeError, ValueError):
                pass

        is_focus = event_id is not None and rid == event_id
        is_hit = is_focus or bool(row_pids & person_ids) or _matches_terms(f"{title} {body}", subject_low, tokens)
        if not is_hit:
            continue

        start_dt = parse_utc(r["occurred_at_utc"])
        end_dt = parse_utc(r["window_end_at"])
        is_upcoming = bool(
            (start_dt and start_dt >= cutoff_upcoming) or (end_dt and end_dt >= now)
        )
        ev_obj = {
            "id": rid,
            "title": title or "(untitled event)",
            "start_at_utc": r["occurred_at_utc"],
            "end_at_utc": iso_utc(end_dt) if end_dt else None,
            "local_when": fmt_local_label(r["occurred_at_utc"]),
            "all_day": bool(r["all_day"]),
            "is_upcoming": is_upcoming,
            "notes": body or None,
        }
        if is_focus:
            focus = ev_obj
            extra_pids.update(row_pids)
        matched.append(ev_obj)

    # Prefer upcoming events first, then newest past events
    upcoming = [e for e in matched if e["is_upcoming"]]
    past = [e for e in matched if not e["is_upcoming"]]
    past.reverse()
    selected = (upcoming + past)[:limit]
    if focus and all(e["id"] != focus["id"] for e in selected):
        selected.insert(0, focus)

    crossrefs: list[dict[str, Any]] = []
    cal_ids = [e["id"] for e in selected]
    if cal_ids and _table_exists(con, "v_crossref"):
        placeholders = ",".join("?" for _ in cal_ids)
        try:
            xrows = con.execute(
                f"""
                SELECT calendar_event_id, related_event_id, related_source, related_at_utc,
                       direction, related_title, related_summary, minutes_relative,
                       shared_person_id, shared_person_name, match_basis
                FROM v_crossref
                WHERE calendar_event_id IN ({placeholders})
                  AND match_basis = 'person_time_window'
                ORDER BY related_at_utc DESC
                LIMIT 12
                """,
                cal_ids,
            ).fetchall()
            for xr in xrows:
                if xr["shared_person_id"] is not None:
                    try:
                        extra_pids.add(int(xr["shared_person_id"]))
                    except (TypeError, ValueError):
                        pass
                crossrefs.append({
                    "calendar_event_id": int(xr["calendar_event_id"]),
                    "related_event_id": int(xr["related_event_id"]),
                    "source": xr["related_source"],
                    "related_at_utc": xr["related_at_utc"],
                    "local_when": fmt_local_label(xr["related_at_utc"]),
                    "direction": xr["direction"],
                    "summary": clean_text(xr["related_summary"] or xr["related_title"] or "", 220),
                    "person": xr["shared_person_name"],
                    "minutes_relative": xr["minutes_relative"],
                })
        except sqlite3.OperationalError:
            pass

    return focus, selected, crossrefs, extra_pids


def _gather_sms(
    con: sqlite3.Connection,
    *,
    subject_low: str,
    tokens: list[str],
    person_ids: set[int],
    phone_tails: set[str],
    now: datetime,
    limit: int,
) -> dict[str, Any]:
    """Gather newest canonical SMS (`source='sms' AND source_store='sms'`) across the full archive."""
    if not _table_exists(con, "event"):
        return {"messages": [], "archive_matches": 0, "awaiting_reply": False, "last_message_at_utc": None, "days_since_last": None}
    cols = _table_cols(con, "event")
    has_part = "participants" in cols
    part_sel = "participants" if has_part else "'[]' AS participants"
    has_att = "attachments" in cols
    att_sel = "attachments" if has_att else "NULL AS attachments"

    # Load person lookup for clean sender labels
    person_names: dict[int, str] = {}
    if _table_exists(con, "person"):
        for pr in con.execute("SELECT id, display_name FROM person").fetchall():
            person_names[int(pr["id"])] = str(pr["display_name"] or "")

    # Step 1: discover threads belonging to matched person(s) or phone numbers, plus direct hits.
    matched_threads: set[str] = set()
    rows = con.execute(
        f"""
        SELECT id, actor_id, {part_sel}, occurred_at_utc, channel, direction, thread_key,
               title, summary, body, {att_sel}, raw
        FROM event
        WHERE source = 'sms' AND source_store = 'sms' AND ignored_at IS NULL
        ORDER BY occurred_at_utc DESC, id DESC
        """
    ).fetchall()

    direct_rows: list[sqlite3.Row] = []
    for r in rows:
        raw = _parse_json_dict(r["raw"])
        addr_tail = _digits_tail(raw.get("address") or raw.get("phone") or "")
        pid = None
        if r["actor_id"] is not None:
            try:
                pid = int(r["actor_id"])
            except (TypeError, ValueError):
                pid = None
        parts = _parse_json_list(r["participants"])
        row_pids = {pid} if pid is not None else set()
        for p in parts:
            try:
                row_pids.add(int(p))
            except (TypeError, ValueError):
                pass

        by_identity = bool((person_ids and (row_pids & person_ids)) or (phone_tails and addr_tail and addr_tail in phone_tails))
        if by_identity and r["thread_key"]:
            matched_threads.add(str(r["thread_key"]))
        if by_identity:
            direct_rows.append(r)

    # Collect messages from matched threads (includes BOTH inbound & outbound replies in those threads!)
    # plus fallback name mentions in body/title when no person thread matched (or as supplemental context).
    candidates: list[sqlite3.Row] = []
    seen_ids: set[int] = set()
    if matched_threads:
        for r in rows:
            if r["thread_key"] and str(r["thread_key"]) in matched_threads:
                candidates.append(r)
                seen_ids.add(int(r["id"]))
    for r in direct_rows:
        if int(r["id"]) not in seen_ids:
            candidates.append(r)
            seen_ids.add(int(r["id"]))

    if not candidates and (subject_low or tokens):
        for r in rows:
            text = f"{r['title'] or ''} {r['summary'] or ''} {r['body'] or ''}"
            if _matches_terms(text, subject_low, tokens):
                candidates.append(r)
                seen_ids.add(int(r["id"]))

    # Deduplicate (thread_key, normalized_body) within 2 minutes and filter OTP/reaction noise.
    deduped: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for r in candidates:
        body = clean_text(r["body"] or r["summary"] or "", 320)
        raw = _parse_json_dict(r["raw"])
        att_count = int(raw.get("attachment_count") or 0)
        if not body and att_count <= 0 and not r["attachments"]:
            continue
        if body and _SMS_NOISE_RE.search(body):
            continue
        norm_body = _WS_RE.sub(" ", body.lower()).strip()
        tkey = str(r["thread_key"] or "")
        key = (tkey, norm_body[:140])
        if norm_body and key in seen_pairs:
            continue
        if norm_body:
            seen_pairs.add(key)

        direction = str(r["direction"] or "unknown").lower()
        sender = "You" if direction == "outbound" else (
            person_names.get(int(r["actor_id"])) if r["actor_id"] is not None and str(r["actor_id"]).isdigit() else None
        ) or str(raw.get("contact_name") or raw.get("sender") or "Contact")
        deduped.append({
            "id": int(r["id"]),
            "occurred_at_utc": r["occurred_at_utc"],
            "local_when": fmt_local_label(r["occurred_at_utc"]),
            "direction": direction,
            "channel": r["channel"],
            "thread_key": tkey or None,
            "sender": sender,
            "text": body if body else "[photo/attachment]",
        })

    archive_matches = len(deduped)
    latest_slice = deduped[:limit]
    last_msg = latest_slice[0] if latest_slice else None
    last_ts = last_msg["occurred_at_utc"] if last_msg else None
    last_dt = parse_utc(last_ts)
    days_since = round((now - last_dt).total_seconds() / 86400.0, 1) if last_dt else None
    awaiting_reply = bool(last_msg and last_msg["direction"] == "inbound")

    # Return chronologically (oldest -> newest within the selected slice) for natural reading
    latest_slice.reverse()
    return {
        "messages": latest_slice,
        "archive_matches": archive_matches,
        "awaiting_reply": awaiting_reply,
        "last_message_at_utc": last_ts,
        "days_since_last": days_since,
    }


def _norm_msg_preview(body: str | None) -> str:
    return _WS_RE.sub(" ", (body or "")).strip().casefold().rstrip(".\u2026").strip()


def _is_msg_notif_noise(title: str, body: str) -> bool:
    if not body:
        return True
    if _SHORTCODE_TITLE_RE.match(title.strip()):
        return True
    if _SMS_NOISE_RE.search(body) or _REACTION_PREFIX_RE.search(body.strip()):
        return True
    return False


def _matches_sms_list(
    occ_dt: datetime,
    title: str,
    body_norm: str,
    sms_messages: list[dict[str, Any]],
) -> bool:
    if not body_norm:
        return False
    title_low = _WS_RE.sub(" ", title or "").strip().casefold()
    for sm in sms_messages:
        sdt = parse_utc(sm.get("occurred_at_utc"))
        if sdt is None or abs((occ_dt - sdt).total_seconds()) > MSG_NOTIF_SMS_DEDUPE_WINDOW_S:
            continue
        snorm = _WS_RE.sub(" ", str(sm.get("text") or "")).strip().casefold()
        if not snorm:
            continue
        if len(body_norm) < 12:
            sender_low = _WS_RE.sub(" ", str(sm.get("sender") or "")).strip().casefold()
            same_sender = bool(title_low and sender_low and (title_low == sender_low or title_low in sender_low or sender_low in title_low))
            if body_norm == snorm and same_sender:
                return True
        else:
            if body_norm == snorm or (len(body_norm) >= 20 and snorm.startswith(body_norm)):
                return True
    return False


def _gather_message_notifications(
    con: sqlite3.Connection,
    *,
    subject_low: str,
    tokens: list[str],
    person_names: list[str],
    phone_tails: set[str],
    sms_messages: list[dict[str, Any]],
    limit: int = MAX_MSG_NOTIF_DEFAULT,
) -> list[dict[str, Any]]:
    """Gather matched Messages (RCS/iMessage) & GroupMe notification previews, deduped against SMS."""
    if not _table_exists(con, "event"):
        return []
    rows = con.execute(
        """
        SELECT id, occurred_at_utc, title, body, raw
        FROM event
        WHERE source = 'notification' AND source_store = 'funnel' AND ignored_at IS NULL
          AND json_extract(raw, '$.package') IN ('com.google.android.apps.messaging', 'com.groupme.android')
        ORDER BY occurred_at_utc DESC, id DESC
        """
    ).fetchall()

    selected: list[dict[str, Any]] = []
    seen_funnel: set[tuple[str, str, str]] = set()
    for r in rows:
        raw = _parse_json_dict(r["raw"])
        pkg = str(raw.get("package") or "")
        title = clean_text(r["title"] or "", 140)
        body = clean_text(r["body"] or "", 320)
        if _is_msg_notif_noise(title, body):
            continue

        title_low = title.lower()
        title_tail = _digits_tail(title)
        person_hit = any(pn and len(pn) >= 2 and pn in title_low for pn in person_names)
        phone_hit = bool(phone_tails and title_tail and title_tail in phone_tails)
        term_hit = _matches_terms(f"{title} {body}", subject_low, tokens)
        if not (person_hit or phone_hit or term_hit):
            continue

        occ_dt = parse_utc(r["occurred_at_utc"])
        if occ_dt is None:
            continue
        body_norm = _norm_msg_preview(body)
        if pkg == "com.google.android.apps.messaging" and _matches_sms_list(occ_dt, title, body_norm, sms_messages):
            continue

        thread_label = title or ("GroupMe" if pkg == "com.groupme.android" else "Unknown thread")
        fkey = (pkg, thread_label.casefold(), body_norm)
        if fkey in seen_funnel:
            continue
        seen_funnel.add(fkey)

        is_group = "," in thread_label
        selected.append({
            "id": int(r["id"]),
            "occurred_at_utc": r["occurred_at_utc"],
            "local_when": fmt_local_label(r["occurred_at_utc"]),
            "app": "GroupMe" if pkg == "com.groupme.android" else "Messages",
            "package": pkg,
            "thread_label": thread_label,
            "sender": None if is_group else thread_label,
            "is_group": is_group,
            "text": body,
            "source_class": "notification_preview",
            "reply_status": "unknown_inbound_only",
        })
        if len(selected) >= limit:
            break

    selected.reverse()
    return selected


def _gather_email(
    con: sqlite3.Connection,
    *,
    subject_low: str,
    tokens: list[str],
    person_emails: set[str],
    limit: int,
) -> list[dict[str, Any]]:
    if not _table_exists(con, "event"):
        return []
    rows = con.execute(
        """
        SELECT id, occurred_at_utc, direction, title, summary, body, raw, has_action
        FROM event
        WHERE source = 'email' AND ignored_at IS NULL
        ORDER BY occurred_at_utc DESC, id DESC
        """
    ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        raw = _parse_json_dict(r["raw"])
        sender = str(raw.get("from") or "").strip()
        recip = str(raw.get("to") or "").strip()
        subj = str(r["title"] or raw.get("subject") or "").strip()
        body = clean_text(r["body"] or r["summary"] or "", 320)
        hay = f"{sender} {recip} {subj} {body}"
        email_hit = bool(person_emails and any(e in hay.lower() for e in person_emails))
        if not email_hit and not _matches_terms(hay, subject_low, tokens):
            continue
        out.append({
            "id": int(r["id"]),
            "occurred_at_utc": r["occurred_at_utc"],
            "local_when": fmt_local_label(r["occurred_at_utc"]),
            "sender": sender[:100] if sender else None,
            "subject": clean_text(subj, 160) or "(no subject)",
            "snippet": body,
            "has_action": bool(r["has_action"]),
        })
        if len(out) >= limit:
            break
    return out


def _gather_ledger(
    con: sqlite3.Connection,
    *,
    subject_low: str,
    tokens: list[str],
    limit: int,
) -> dict[str, list[dict[str, Any]]]:
    if not _table_exists(con, "event"):
        return {"open_loops": [], "recent_entries": []}
    rows = con.execute(
        """
        SELECT id, occurred_at_utc, title, summary, body, raw
        FROM event
        WHERE source = 'ledger' AND ignored_at IS NULL
        ORDER BY occurred_at_utc DESC, id DESC
        """
    ).fetchall()

    open_loops: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    for r in rows:
        raw = _parse_json_dict(r["raw"])
        ukind = str(raw.get("upstream_kind") or "")
        text = clean_text(r["body"] or r["summary"] or r["title"] or "", 260)
        if not _matches_terms(text, subject_low, tokens):
            continue
        item = {
            "id": int(r["id"]),
            "occurred_at_utc": r["occurred_at_utc"],
            "local_when": fmt_local_label(r["occurred_at_utc"]),
            "text": text,
        }
        if ukind == "ledger_open_item":
            if len(open_loops) < limit:
                open_loops.append(item)
        else:
            if len(entries) < limit:
                entries.append(item)
        if len(open_loops) >= limit and len(entries) >= limit:
            break
    return {"open_loops": open_loops, "recent_entries": entries}


def _gather_debriefs(
    con: sqlite3.Connection,
    *,
    subject_low: str,
    tokens: list[str],
    answers: dict[str, dict[str, Any]],
    limit: int,
) -> dict[str, list[dict[str, Any]]]:
    mentions: list[dict[str, Any]] = []
    asks: list[dict[str, Any]] = []
    if not _table_exists(con, "debrief"):
        return {"mentions": mentions, "asks": asks}

    rows = con.execute(
        """
        SELECT id, kind, slot, debrief_date, written_at_utc, sections
        FROM debrief
        ORDER BY debrief_date DESC, written_at_utc DESC, id DESC
        LIMIT 60
        """
    ).fetchall()
    for r in rows:
        secs = _parse_json_list(r["sections"])
        for s in secs:
            if not isinstance(s, dict):
                continue
            heading = clean_text(s.get("heading"), 120)
            text = clean_text(s.get("text"), 360)
            if not _matches_terms(f"{heading} {text}", subject_low, tokens):
                continue
            mentions.append({
                "debrief_id": int(r["id"]),
                "kind": r["kind"],
                "slot": r["slot"],
                "debrief_date": r["debrief_date"],
                "written_at_utc": r["written_at_utc"],
                "heading": heading,
                "excerpt": text,
            })
            if len(mentions) >= limit:
                break
        if len(mentions) >= limit:
            break

    if _table_exists(con, "debrief_ask"):
        arows = con.execute(
            """
            SELECT a.ask_id, a.debrief_id, a.kind, a.prompt, a.quote, a.repeats_ask_id,
                   d.debrief_date, d.written_at_utc
            FROM debrief_ask a
            JOIN debrief d ON d.id = a.debrief_id
            ORDER BY d.written_at_utc DESC, a.ordinal ASC
            LIMIT 120
            """
        ).fetchall()
        for ar in arows:
            if not _matches_terms(f"{ar['prompt']} {ar['quote']}", subject_low, tokens):
                continue
            aid = str(ar["ask_id"])
            ans = answers.get(aid) or (answers.get(str(ar["repeats_ask_id"])) if ar["repeats_ask_id"] else None)
            asks.append({
                "ask_id": aid,
                "kind": ar["kind"],
                "prompt": clean_text(ar["prompt"], 220),
                "quote": clean_text(ar["quote"], 220),
                "debrief_date": ar["debrief_date"],
                "written_at_utc": ar["written_at_utc"],
                "answer_state": ans["state"] if ans else None,
            })
            if len(asks) >= limit:
                break

    return {"mentions": mentions, "asks": asks}


def _gather_coverage(con: sqlite3.Connection, hindsight_status: str, answers_status: str) -> dict[str, Any]:
    gaps: list[str] = []
    sources: dict[str, dict[str, Any]] = {}
    if _table_exists(con, "connection"):
        for r in con.execute(
            "SELECT name, status, note FROM connection WHERE name IN ('sms-sync','calendar','email','eventlog','debriefs')"
        ).fetchall():
            name = str(r["name"])
            status = str(r["status"])
            note = clean_text(r["note"], 200)
            sources[name] = {"status": status, "note": note}
            if status in ("partial", "dead"):
                if name == "sms-sync":
                    gaps.append(
                        "SMS 1:1 RCS threads are not captured in sms.db — recent RCS texts with this person rely on inbound Messages/GroupMe notification previews (outbound replies not visible)."
                    )
                elif name == "calendar":
                    gaps.append("Calendar covers a rolling window (-2 days to +14 days) only.")
                elif name == "email":
                    gaps.append("Email covers recent cached mail only; older threads may not be imported.")
                elif note:
                    gaps.append(f"{name}: {note}")
    if _table_exists(con, "source_health"):
        for r in con.execute("SELECT source, visibility, caveat FROM source_health").fetchall():
            src = str(r["source"])
            vis = str(r["visibility"])
            if vis == "none":
                gaps.append(f"{src} feed is currently not reporting (visibility: none).")
    if hindsight_status == "unavailable":
        gaps.append("Hindsight long-term memory (:8889) was unreachable — relying on lifeos.db records only.")
    if answers_status == "unreadable":
        gaps.append("Saved debrief answers could not be read — some asks may already be handled.")

    # Deduplicate gaps while preserving order
    uniq_gaps = list(dict.fromkeys(gaps))
    return {
        "sources": sources,
        "hindsight_status": hindsight_status,
        "answers_status": answers_status,
        "gaps": uniq_gaps,
    }


def gather_prep(
    con: sqlite3.Connection,
    *,
    query: str | None = None,
    event_id: int | None = None,
    answers_db: Path | None = DEFAULT_ANSWERS_DB,
    use_hindsight: bool = True,
    hindsight_url: str = DEFAULT_HINDSIGHT_URL,
    hindsight_bank: str = DEFAULT_HINDSIGHT_BANK,
    hindsight_fn: Callable[[str], tuple[list[dict[str, Any]], str]] | None = None,
    now: datetime | None = None,
    max_sms: int = MAX_SMS_DEFAULT,
    max_email: int = MAX_EMAIL_DEFAULT,
    max_calendar: int = MAX_CALENDAR_DEFAULT,
    max_ledger: int = MAX_LEDGER_DEFAULT,
    max_debrief: int = MAX_DEBRIEF_DEFAULT,
    max_hindsight: int = MAX_HINDSIGHT_DEFAULT,
    max_message_notifications: int = MAX_MSG_NOTIF_DEFAULT,
) -> dict[str, Any]:
    """Gather a complete, read-only relationship prep bundle from `lifeos.db` + optional Hindsight."""
    now_dt = (now or utc_now()).astimezone(UTC)
    subject, tokens = extract_target(query)
    if not subject and event_id is None:
        raise PrepContextError("provide a person/topic query or a calendar event_id")

    # Initial person match from query text
    matched_people = _match_people(con, subject, tokens)
    person_ids = {p["id"] for p in matched_people}

    # Calendar lookup (also resolves focus event + any participants on that event)
    focus_event, calendar_events, crossrefs, cal_pids = _gather_calendar(
        con,
        event_id=event_id,
        subject_low=subject.lower(),
        tokens=tokens,
        person_ids=person_ids,
        now=now_dt,
        limit=max_calendar,
    )

    if event_id is not None and focus_event is None:
        raise PrepContextError(f"calendar event {event_id} not found")

    # If we started from an event_id without a query (or discovered participants), enrich target & people
    if focus_event is not None:
        if not subject:
            subject, tokens = extract_target(focus_event["title"])
        if cal_pids - person_ids or (not matched_people and subject):
            matched_people = _match_people(con, subject, tokens, extra_person_ids=person_ids | cal_pids)
            person_ids = {p["id"] for p in matched_people} | cal_pids

    # Enrich search tokens with matched person display names so email/ledger/debrief search catches them
    search_tokens = list(tokens)
    for p in matched_people:
        for tok in _NON_WORD_RE.split(str(p.get("display_name") or "").lower()):
            if len(tok) >= 2 and tok not in _STOPWORDS and tok not in search_tokens:
                search_tokens.append(tok)
    search_tokens = search_tokens[:8]
    subject_low = (matched_people[0]["display_name"] if matched_people else subject).lower()

    phone_tails = {
        tail for p in matched_people for tail in (_digits_tail(n) for n in p.get("numbers", [])) if tail
    }
    person_emails = {
        e.lower() for p in matched_people for e in p.get("emails", []) if e
    }

    answers, answers_status = _load_latest_answers(answers_db)

    sms_data = _gather_sms(
        con,
        subject_low=subject_low,
        tokens=search_tokens,
        person_ids=person_ids,
        phone_tails=phone_tails,
        now=now_dt,
        limit=max_sms,
    )
    person_names = [
        str(p.get("display_name") or "").strip().lower()
        for p in matched_people
        if p.get("display_name")
    ]
    msg_notifs = _gather_message_notifications(
        con,
        subject_low=subject_low,
        tokens=search_tokens,
        person_names=person_names,
        phone_tails=phone_tails,
        sms_messages=sms_data["messages"],
        limit=max_message_notifications,
    )
    emails = _gather_email(
        con,
        subject_low=subject_low,
        tokens=search_tokens,
        person_emails=person_emails,
        limit=max_email,
    )
    ledger = _gather_ledger(con, subject_low=subject_low, tokens=search_tokens, limit=max_ledger)
    debriefs = _gather_debriefs(
        con,
        subject_low=subject_low,
        tokens=search_tokens,
        answers=answers,
        limit=max_debrief,
    )

    hindsight_facts: list[dict[str, Any]] = []
    hindsight_status = "skipped"
    if use_hindsight:
        hs_query = matched_people[0]["display_name"] if matched_people else subject
        if focus_event and focus_event["title"] and hs_query.lower() not in focus_event["title"].lower():
            hs_query = f"{hs_query} {focus_event['title']}".strip()
        if hindsight_fn is not None:
            hindsight_facts, hindsight_status = hindsight_fn(hs_query)
        else:
            hindsight_facts, hindsight_status = recall_hindsight(
                hs_query,
                base_url=hindsight_url,
                bank=hindsight_bank,
                limit=max_hindsight,
            )

    coverage = _gather_coverage(con, hindsight_status, answers_status)
    display_target = matched_people[0]["display_name"] if matched_people else (
        focus_event["title"] if focus_event else subject
    )

    counts = {
        "people": len(matched_people),
        "sms": len(sms_data["messages"]),
        "sms_archive_matches": sms_data["archive_matches"],
        "message_notifications": len(msg_notifs),
        "email": len(emails),
        "calendar": len(calendar_events),
        "crossref": len(crossrefs),
        "ledger_open": len(ledger["open_loops"]),
        "ledger_entries": len(ledger["recent_entries"]),
        "debrief_mentions": len(debriefs["mentions"]),
        "debrief_asks": len(debriefs["asks"]),
        "hindsight_facts": len(hindsight_facts),
    }

    return {
        "version": RECORD_VERSION,
        "generated_at_utc": iso_utc(now_dt),
        "target": display_target,
        "raw_query": query,
        "event_id": event_id,
        "focus_event": focus_event,
        "people": matched_people,
        "sms": sms_data,
        "message_notifications": msg_notifs,
        "email": emails,
        "calendar": calendar_events,
        "crossref": crossrefs,
        "ledger": ledger,
        "debriefs": debriefs,
        "hindsight": hindsight_facts,
        "counts": counts,
        "coverage": coverage,
    }


def format_prep_prompt_context(bundle: dict[str, Any]) -> str:
    """Format a gathered prep bundle as compact, grounded plain-text context for a local LLM."""
    lines: list[str] = [
        f"TARGET: {bundle.get('target') or '(unknown)'}",
        f"CURRENT TIME (UTC): {bundle.get('generated_at_utc')}",
    ]
    focus = bundle.get("focus_event")
    if focus:
        lines.append(
            f"FOCUS EVENT: {focus['title']} ({focus.get('local_when') or focus.get('start_at_utc')})"
        )

    people = bundle.get("people") or []
    if people:
        p_desc = ", ".join(
            f"{p['display_name']} (role={p.get('role') or 'unknown'}, household={'yes' if p.get('is_household') else 'no'})"
            for p in people
        )
        lines.append(f"MATCHED PEOPLE: {p_desc}")

    sms = bundle.get("sms") or {}
    msgs = sms.get("messages") or []
    lines.append(
        f"\nRECENT SMS ({len(msgs)} shown of {sms.get('archive_matches', 0)} archive matches; "
        f"awaiting_reply={'YES' if sms.get('awaiting_reply') else 'no'}; "
        f"days_since_last={sms.get('days_since_last')}):"
    )
    if msgs:
        for m in msgs[-25:]:
            lines.append(
                f"  - [{m.get('local_when') or m.get('occurred_at_utc')}] ({m.get('direction')}) "
                f"{m.get('sender')}: {m.get('text')}"
            )
    else:
        lines.append("  (none found in canonical SMS archive)")

    msg_notifs = bundle.get("message_notifications") or []
    if msg_notifs:
        lines.append(
            f"\nRECENT MESSAGES & GROUPME NOTIFICATION PREVIEWS ({len(msg_notifs)} shown; "
            "inbound-only — reply status unknown, do NOT assume unanswered):"
        )
        for mn in msg_notifs[-15:]:
            kind_lbl = f"{mn.get('app')}{' group' if mn.get('is_group') else ''}, inbound-only"
            lines.append(
                f"  - [{mn.get('local_when') or mn.get('occurred_at_utc')}] ({kind_lbl}) "
                f"{mn.get('thread_label')}: {mn.get('text')}"
            )

    emails = bundle.get("email") or []
    if emails:
        lines.append(f"\nRECENT EMAIL ({len(emails)}):")
        for e in emails[:10]:
            lines.append(
                f"  - [{e.get('local_when') or e.get('occurred_at_utc')}] from {e.get('sender') or 'unknown'} | "
                f"{e.get('subject')}: {e.get('snippet')}"
            )

    cals = bundle.get("calendar") or []
    if cals:
        lines.append(f"\nCALENDAR ({len(cals)}):")
        for c in cals[:8]:
            tag = "UPCOMING" if c.get("is_upcoming") else "PAST"
            lines.append(f"  - [{tag}] {c.get('local_when') or c.get('start_at_utc')}: {c.get('title')}")

    xrefs = bundle.get("crossref") or []
    if xrefs:
        lines.append(f"\nLINKED MESSAGES AROUND EVENT ({len(xrefs)}):")
        for x in xrefs[:8]:
            lines.append(
                f"  - [{x.get('source')}, {x.get('local_when') or x.get('related_at_utc')}] {x.get('summary')}"
            )

    ledger = bundle.get("ledger") or {}
    loops = ledger.get("open_loops") or []
    entries = ledger.get("recent_entries") or []
    if loops or entries:
        lines.append(f"\nFAMILY LEDGER (open loops: {len(loops)}, recent entries: {len(entries)}):")
        for item in loops[:8]:
            lines.append(f"  - [OPEN] ({item.get('local_when') or item.get('occurred_at_utc')}) {item.get('text')}")
        for item in entries[:6]:
            lines.append(f"  - [LOG] ({item.get('local_when') or item.get('occurred_at_utc')}) {item.get('text')}")

    deb = bundle.get("debriefs") or {}
    asks = deb.get("asks") or []
    mentions = deb.get("mentions") or []
    if asks or mentions:
        lines.append(f"\nRECENT DEBRIEFS (asks: {len(asks)}, mentions: {len(mentions)}):")
        for a in asks[:6]:
            st = a.get("answer_state") or "open"
            lines.append(f"  - [ASK {st}] ({a.get('debrief_date')}) {a.get('prompt')}")
        for m in mentions[:5]:
            lines.append(f"  - [{m.get('debrief_date')} {m.get('heading')}] {m.get('excerpt')}")

    facts = bundle.get("hindsight") or []
    if facts:
        lines.append(f"\nLONG-TERM MEMORY (Hindsight obsidian bank, {len(facts)} facts):")
        for f in facts[:15]:
            lines.append(f"  - {f.get('text')}")

    gaps = (bundle.get("coverage") or {}).get("gaps") or []
    if gaps:
        lines.append("\nHONEST COVERAGE GAPS (mention briefly if relevant):")
        for g in gaps:
            lines.append(f"  - {g}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only person & event prep context gatherer (W-84).")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to lifeos.db (opened read-only).")
    ap.add_argument("--answers-db", type=Path, default=DEFAULT_ANSWERS_DB, help="Path to answers.db (read-only).")
    ap.add_argument("--person", "--query", dest="query", default=None, help="Person name or prep query.")
    ap.add_argument("--event-id", type=int, default=None, help="Calendar event id in lifeos.db.")
    ap.add_argument("--hindsight", action="store_true", help="Also query loopback Hindsight obsidian bank.")
    ap.add_argument("--hindsight-url", default=DEFAULT_HINDSIGHT_URL)
    ap.add_argument("--hindsight-bank", default=DEFAULT_HINDSIGHT_BANK)
    ap.add_argument("--max-sms", type=int, default=MAX_SMS_DEFAULT)
    ap.add_argument("--json", action="store_true", help="Emit full JSON bundle to stdout.")
    ap.add_argument("--counts-only", action="store_true", help="Emit counts & coverage only (zero personal text).")
    args = ap.parse_args(argv)

    if not args.query and args.event_id is None:
        print("error: provide --person/--query or --event-id", file=sys.stderr)
        return EXIT_ARGS
    if not args.db.exists():
        print(f"error: read model missing: {args.db}", file=sys.stderr)
        return EXIT_SOURCE

    try:
        con = open_ro(args.db)
    except PrepContextError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SOURCE

    try:
        bundle = gather_prep(
            con,
            query=args.query,
            event_id=args.event_id,
            answers_db=args.answers_db,
            use_hindsight=bool(args.hindsight),
            hindsight_url=args.hindsight_url,
            hindsight_bank=args.hindsight_bank,
            max_sms=max(1, min(100, args.max_sms)),
        )
    except PrepContextError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ARGS
    finally:
        con.close()

    if args.counts_only:
        summary = {
            "version": bundle["version"],
            "generated_at_utc": bundle["generated_at_utc"],
            "counts": bundle["counts"],
            "coverage": {
                "hindsight_status": bundle["coverage"]["hindsight_status"],
                "answers_status": bundle["coverage"]["answers_status"],
                "gap_count": len(bundle["coverage"]["gaps"]),
            },
        }
        print(json.dumps(summary, indent=2))
    elif args.json:
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
    else:
        print(format_prep_prompt_context(bundle))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
