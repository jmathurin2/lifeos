"""Tests for friction.py -- what got in the owner's way, collected without him reporting it (W-58).

SYNTHETIC only. The "state.db" is built here with the real `messages` / `sessions` column shape (the columns
friction.py reads, plus the ones it must ignore) and invented text about ferns, a garden permit and a filter;
`jobs.json` and the asks are invented too. The local model is a STUB. Nothing under ~/.hermes is opened and no
real message is read.

    python3 readmodel/test_friction.py

Each guard is shown able to fail (AGENTS.md rule 10). `scenario(mod)` runs a whole pass on a synthetic world and
returns a list of problems; `Plants` loads a copy of friction.py with ONE fragment changed (a re-send window of
0 s, a non-verbatim quote accepted, an assistant message counted as the owner's, an id that depends on the time of
the run, a quote printed) and asserts `scenario` turns red. The walk counts are asserted as well, so a check that
looked at nothing cannot pass.
"""
from __future__ import annotations

import http.server
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asks  # noqa: E402
import friction  # noqa: E402

SOURCE = (HERE / "friction.py").read_text(encoding="utf-8")

NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)
B = NOW.timestamp() - 5 * 86400            # the base instant of the Telegram fixture

# --------------------------------------------------------------------------- #
# the synthetic state.db (the real column shape; only some columns are read)
# --------------------------------------------------------------------------- #
SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, user_id TEXT, model TEXT, parent_session_id TEXT,
    started_at REAL NOT NULL, ended_at REAL, message_count INTEGER DEFAULT 0, title TEXT,
    chat_id TEXT, chat_type TEXT, profile_name TEXT, "archived" INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id)
)"""
MESSAGES_DDL = """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT
, "reasoning_content" TEXT, "codex_message_items" TEXT, "platform_message_id" TEXT, "observed" INTEGER DEFAULT 0, "active" INTEGER NOT NULL DEFAULT 1, "compacted" INTEGER NOT NULL DEFAULT 0, "effect_disposition" TEXT, "api_content" TEXT, "display_kind" TEXT, "display_metadata" TEXT, "_compressed_summary" INTEGER NOT NULL DEFAULT 0, "display_identity" BLOB, "display_order" INTEGER, "message_uid" TEXT, "absorbed_message_uids" TEXT, "tool_call_uids" TEXT, "tool_call_uid" TEXT)"""

LONG = "lorem ipsum " * 600                     # > MAX_MESSAGE_CHARS
FERNS = "Water the ferns before noon"
PERMIT = "What is the status of the garden permit"
TRIP = "Plan the trip to the lake"
FILTER = "Order the filter again"
REPORT = "Send the report to ALICE"
CORRECTION = "No, I said Tuesday. Please redo the booking."
DENTIST = "Remind me about the dentist on Friday"
KETTLE = "Why is the kettle report so slow today"

# (id, session, role, offset seconds from B, content, display_kind, summary)
MESSAGES = [
    (1, "s1", "user", 0, FERNS, None, 0),
    (2, "s1", "assistant", 5, "On it.", None, 0),
    (3, "s1", "assistant", 30, "Done, ferns watered.", None, 0),
    (4, "s1", "user", 1000, PERMIT, None, 0),
    (5, "s1", "assistant", 1010, "Checking.", None, 0),
    (6, "s1", "user", 1060, "what is the status of the  GARDEN permit", None, 0),       # a re-send of 4, 60 s later
    (7, "s1", "assistant", 1400, "Permit approved.", None, 0),                            # 340 s: slow for 6
    (8, "s1", "user", 2000, TRIP, None, 0),
    (9, "s1", "assistant", 2010, "Here is a draft.", None, 0),
    (10, "s1", "assistant", 2050, "Here is a draft.", None, 0),                           # the AGENT twice: not a re-send
    (11, "s1", "user", 3000, "[job finished] ferns report", "internal_notification", 0),
    (12, "s1", "user", 3030, "[job finished] ferns report", "internal_notification", 0),  # a notice twice: not a re-send
    (13, "s1", "assistant", 3300, "Report: all good.", None, 0),                         # answers the notice, not him
    (14, "s1", "user", 4000, FILTER, None, 0),
    (15, "s1", "assistant", 4120, "Ordered.", None, 0),                                   # exactly 120 s: not slow
    (16, "s1", "user", 4300, FILTER, None, 0),                                            # 300 s later: not a re-send
    (17, "s1", "assistant", 4421, "Ordered again.", None, 0),                             # 121 s: slow
    (18, "s1", "user", 5000, REPORT, None, 0),
    (19, "s1", "user", 5120, "send the report to alice", None, 0),                        # exactly 120 s: a re-send of 18
    (20, "s1", "assistant", 5130, "Sent.", None, 0),
    (21, "s1", "user", 6000, CORRECTION, None, 0),
    (22, "s1", "assistant", 6010, "Rebooked for Tuesday.", None, 0),
    (23, "s1", "user", 7000, "Thanks!", None, 0),                                         # too short to correct anything
    (24, "s1", "user", 8000, DENTIST, None, 0),                                           # the stub invents a quote for it
    (25, "s1", "user", 9000, LONG, None, 0),                                              # a pasted document
    (26, "s1", "user", 9500, KETTLE, None, 0),                                            # the stub answers with junk
    (28, "s1", "assistant", 6200, "Confirmation sent.", None, 0),                         # 200 s after 21: its LAST text is slow
    (27, "s1", "user", 9600, "[summary] earlier the ferns were watered", None, 1),        # a compaction summary
    (0, "s1", "user", 1000, PERMIT, None, 0, 0),                                          # an INACTIVE twin of row 4, same instant, lower id
    (31, "s1", "user", 4000, FILTER, None, 0, 0),                                         # an inactive twin of row 14, higher id
    (100, "s2", "user", 0, FERNS, None, 0),                                               # a copy of row 1 in a child session
    (200, "c1", "user", 10, "Water the ferns now", None, 0),                              # not Telegram
    (201, "c1", "user", 15, "Water the ferns now", None, 0),
    (300, "s1", "user", -65 * 86400, "An old message from before the window", None, 0),   # outside the 35-day window
    (301, "s1", "user", -65 * 86400 + 10, "An old message from before the window", None, 0),
]
OWNER_IDS = [1, 4, 6, 8, 14, 16, 18, 19, 21, 23, 24, 25, 26]
ALL_TEXT = [FERNS, PERMIT, TRIP, FILTER, REPORT, CORRECTION, DENTIST, KETTLE, "Tuesday", "ferns", "garden", "kettle",
            "dentist", "Please redo", "lake", "On it", "Permit approved", "Rebooked", "Confirmation sent"]


def make_state(path: Path, rows=MESSAGES) -> Path:
    con = sqlite3.connect(path)
    con.execute(SESSIONS_DDL)
    con.execute(MESSAGES_DDL)
    for sid, src in (("s1", "telegram"), ("s2", "telegram"), ("c1", "cron")):
        con.execute("INSERT INTO sessions (id, source, started_at) VALUES (?,?,?)", (sid, src, B))
    for mid, sid, role, off, text, kind, summ, *act in rows:
        con.execute("INSERT INTO messages (id, session_id, role, content, timestamp, display_kind, _compressed_summary, active)"
                    " VALUES (?,?,?,?,?,?,?,?)", (mid, sid, role, text, B + off, kind, summ, act[0] if act else 1))
    con.commit()
    con.close()
    return path


def make_jobs(path: Path) -> Path:
    jobs = [
        {"id": "aaa111", "enabled": True, "last_status": "error", "prompt": "invented prompt"},
        {"id": "bbb222", "enabled": True, "last_status": "ok"},
        {"id": "ccc333", "enabled": False, "last_status": "error"},
        {"id": "bad id!", "enabled": True, "last_status": "error"},
        "not a job",
    ]
    path.write_text(json.dumps({"jobs": jobs, "updated_at": "2026-11-16T00:00:00Z"}), encoding="utf-8")
    return path


D1, D2, D3 = "2026-11-01T12:00:00Z", "2026-11-10T12:00:00Z", "2026-11-15T12:00:00Z"
ASKS = [  # ask_id, debrief id, ordinal, prompt, quote
    ("a1", 1, 0, "Send ALICE the signed dentist form", "BOB owes ALICE the signed dentist form before Friday"),
    ("a2", 1, 1, "Pay the plumber", "The plumber's invoice for the kitchen tap is overdue"),
    ("a7", 1, 2, "Collect the parcel from the depot", "The parcel from the depot waits for pickup"),
    ("a3", 2, 0, "Get the dentist form signed and sent to ALICE", "The dentist form still needs signing and ALICE is waiting on it from BOB"),
    ("a4", 2, 1, "Is BOB joining the spring soccer league?", "ALICE is waiting to hear about the spring soccer league for BOB"),
    ("a6", 2, 2, "Book the vet for the cat", "The cat needs a vaccination appointment at the vet"),
    ("a5", 3, 0, "Renew the library cards", "ALICE and BOB have library cards expiring soon"),
]
ANSWER_ROWS = [("a1", "wrong", "2026-11-05T09:00:00Z"), ("a6", "not_yet", "2026-11-11T09:00:00Z"),
               ("a7", "done", "2026-11-02T09:00:00Z"), ("a7", "open", "2026-11-03T09:00:00Z"),
               ("zz", "wrong", "2026-11-12T09:00:00Z")]


def make_read_model(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE debrief (id INTEGER PRIMARY KEY, written_at_utc TEXT);"
        "CREATE TABLE debrief_ask (ask_id TEXT, debrief_id INTEGER, ordinal INTEGER, prompt TEXT, quote TEXT);"
        f"INSERT INTO debrief VALUES (1, '{D1}'), (2, '{D2}'), (3, '{D3}');")
    con.executemany("INSERT INTO debrief_ask VALUES (?,?,?,?,?)", ASKS)
    con.commit()
    con.close()
    return path


def make_answers(path: Path, rows=ANSWER_ROWS) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE answer (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL, state TEXT NOT NULL,"
                " note TEXT, answered_at_utc TEXT NOT NULL)")
    con.executemany("INSERT INTO answer (ask_id, state, answered_at_utc) VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return path


def world(root: Path) -> dict:
    return {"state_db": make_state(root / "state.db"), "jobs": make_jobs(root / "jobs.json"),
            "answers_db": make_answers(root / "answers.db"), "read_model": make_read_model(root / "lifeos.db")}


# --------------------------------------------------------------------------- #
# the stub model
# --------------------------------------------------------------------------- #
class Stub:
    """Answers by the owner's message text. Records every message body it was sent."""

    def __init__(self, fail_after: int | None = None):
        self.bodies: list[str] = []
        self.fail_after = fail_after

    def __call__(self, base, key, model, messages):
        body = messages[1]["content"]
        self.bodies.append(body)
        if self.fail_after is not None and len(self.bodies) > self.fail_after:
            raise asks.AsksError("the model could not be reached (stub)")
        text = re.search(r"<message>(.*)</message>", body, re.S).group(1)
        if text == CORRECTION:
            return json.dumps({"correction": {"quote": "No, I said Tuesday."}})
        if text == DENTIST:
            return json.dumps({"correction": {"quote": "You always get the dentist wrong"}})   # nowhere in the message
        if text == KETTLE:
            return "I think this is a correction, but I will not say it in JSON"
        return json.dumps({"correction": None})


def cfg_for(mod, root: Path, w: dict, **kw):
    return mod.Config(state_db=w["state_db"], jobs=w["jobs"], answers_db=w["answers_db"], read_model=w["read_model"],
                      out=root / "friction.db", llm="http://127.0.0.1:1", **kw)


def run_pass(mod, root: Path, w: dict, chat, now=NOW, healthy=lambda b, k: True, **kw):
    lines: list[str] = []
    code = mod.run(cfg_for(mod, root, w, **kw), chat=chat, healthy=healthy, log=lines.append, now=lambda: now)
    return code, "\n".join(lines)


def rows_of(root: Path) -> list[tuple]:
    con = sqlite3.connect(root / "friction.db")
    try:
        return con.execute("SELECT kind, source_ref, occurred_at_utc, quote, id FROM friction ORDER BY kind, source_ref").fetchall()
    finally:
        con.close()


def refs(rows, kind) -> list[str]:
    return sorted(r[1] for r in rows if r[0] == kind)


# --------------------------------------------------------------------------- #
# one whole scenario: every expectation about a pass, as a list of problems
# --------------------------------------------------------------------------- #
def scenario(mod) -> list[str]:
    out: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        w = world(root)
        stub = Stub()
        code, log = run_pass(mod, root, w, stub)
        rows = rows_of(root)
        if code != 0:
            out.append(f"a clean pass exited {code}: {log}")
        want = {
            "resend": ["telegram:19<-18", "telegram:6<-4"],
            "slow_answer": ["telegram:16", "telegram:21", "telegram:6"],
            "job_failed": ["job:aaa111@2026-11-16"],
            "ask_wrong": ["ask:a1", "ask:zz"],
            "ask_back": ["ask:a1"],
            "ask_ignored": ["ask:a2", "ask:a4", "ask:a7"],
            "correction": ["telegram:21"],
        }
        for kind, ref_list in want.items():
            if refs(rows, kind) != sorted(ref_list):
                out.append(f"{kind}: wanted {sorted(ref_list)}, got {refs(rows, kind)}")
        # walk counts: a check that looked at nothing must not pass
        st = mod.read_status(root / friction_status_name(mod))
        if not st:
            out.append("no friction.status was written")
        else:
            if st["denominators"].get("owner_messages") != len(OWNER_IDS):
                out.append(f"owner messages: wanted {len(OWNER_IDS)}, got {st['denominators'].get('owner_messages')}")
            if st["denominators"].get("turns_answered") != 8:
                out.append(f"turns answered: wanted 8, got {st['denominators'].get('turns_answered')}")
            if st["denominators"].get("enabled_jobs") != 3:
                out.append(f"enabled jobs: wanted 3, got {st['denominators'].get('enabled_jobs')}")
            c = st["correction"]
            if (c.get("read"), c.get("found"), c.get("rejected"), c.get("unparsed"), c.get("too_short"), c.get("too_long")) != (10, 1, 1, 1, 1, 1):
                out.append(f"correction walk: {c}")
            if st["sources"].get("state_db") not in ("ro", "immutable"):
                out.append(f"state.db open mode not recorded: {st['sources']}")
        # only the owner's text reaches the model
        bodies = [re.search(r"<message>(.*)</message>", b, re.S).group(1) for b in stub.bodies]
        for text in ("Done, ferns watered.", "On it.", "Here is a draft.", "Report: all good.", "Rebooked for Tuesday.",
                     "[job finished] ferns report", "[summary] earlier the ferns were watered", "Water the ferns now",
                     "An old message from before the window", "Confirmation sent."):
            if text in bodies:
                out.append(f"the model was sent a message that is not the owner's: {text[:20]!r}")
        if sorted(set(bodies)) != sorted({FERNS, PERMIT, "what is the status of the  GARDEN permit", TRIP, FILTER, REPORT,
                                          "send the report to alice", CORRECTION, DENTIST, KETTLE}):
            out.append("the model was not sent exactly the owner's readable messages")
        # nothing printed or written to the status is text
        blob = log + json.dumps(st or {})
        for text in ALL_TEXT:
            if text in blob:
                out.append(f"text leaked into the log or the status: {text!r}")
        # a second pass over the same data adds nothing -- and asks the model only about what is unread
        before = rows_of(root)
        stub2 = Stub()
        code2, log2 = run_pass(mod, root, w, stub2)
        after = rows_of(root)
        if after != before:
            out.append(f"a second run changed the rows: {len(before)} -> {len(after)}")
        st2 = mod.read_status(root / friction_status_name(mod)) or {}
        if any(st2.get("added", {}).get(k) for k in mod.KINDS):
            out.append(f"a second run reported added rows: {st2.get('added')}")
        if len(stub2.bodies) != asks.ATTEMPTS:       # only the one message whose reply could not be parsed is read again
            out.append(f"a second run re-read already-judged messages: {len(stub2.bodies)} calls")
    return out


class LoopbackModel:
    """A stub OpenAI-compatible server on 127.0.0.1, so the CLI path (`main`, the real asks.py client) runs with a
    model that DOES produce a correction. Answers like `Stub`; counts the chat requests it served."""

    def __enter__(self):
        outer = self
        self.chats = 0
        stub = Stub()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):                                   # llm_healthy: GET /models
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data":[]}')

            def do_POST(self):                                  # llm_chat: POST /chat/completions
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.chats += 1
                reply = {"choices": [{"finish_reason": "stop",
                                      "message": {"content": stub(None, None, None, body["messages"])}}]}
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def cli_with_model(mod) -> tuple[int, str, list[str], int]:
    """Run `mod.main` (the whole CLI path) against a loopback model that returns a correction. Returns (exit code,
    everything written to stdout and stderr, the quotes stored in friction.db, chat requests served)."""
    with tempfile.TemporaryDirectory() as td, LoopbackModel() as model:
        root = Path(td)
        w = world(root)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(["--state-db", str(w["state_db"]), "--jobs", str(w["jobs"]),
                             "--answers-db", str(w["answers_db"]), "--read-model", str(w["read_model"]),
                             "--out", str(root / "friction.db"), "--llm", model.url])
        quotes = [r[3] for r in rows_of(root) if r[0] == "correction"]
        return code, out.getvalue() + err.getvalue(), quotes, model.chats


def cli_leaks(mod) -> list[str]:
    """Problems with what the CLI wrote to stdout/stderr when a model produced a correction (empty = clean)."""
    code, shown, quotes, chats = cli_with_model(mod)
    out = []
    if not chats or not quotes:
        out.append(f"the walk did not reach a stored quote (chats {chats}, quotes {quotes})")   # a guard that saw nothing
    out += [f"a quote or message text was printed: {t!r}" for t in ALL_TEXT + quotes if t in shown]
    return out


def friction_status_name(mod) -> str:
    return mod.STATUS_NAME


class Scenario(unittest.TestCase):
    def test_the_unplanted_module_is_green(self):
        self.assertEqual(scenario(friction), [])


# --------------------------------------------------------------------------- #
# rules, one at a time
# --------------------------------------------------------------------------- #
class Rules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.w = world(self.root)

    def tearDown(self):
        os.chmod(self.root, 0o755)
        self.tmp.cleanup()

    def test_the_resend_window_is_inclusive_at_120_and_not_beyond(self):
        run_pass(friction, self.root, self.w, Stub())
        refs_ = refs(rows_of(self.root), "resend")
        self.assertIn("telegram:19<-18", refs_)           # exactly 120 s
        self.assertEqual(len(refs_), 2)                   # 300 s (14 -> 16) is not one

    def test_slow_is_strictly_more_than_120_s_and_uses_the_last_text_of_the_turn(self):
        run_pass(friction, self.root, self.w, Stub())
        slow = refs(rows_of(self.root), "slow_answer")
        self.assertEqual(slow, ["telegram:16", "telegram:21", "telegram:6"])   # 340 s, 121 s and 200 s (its first text was at 10 s); 120 s (msg 14) is not
        self.assertNotIn("telegram:4", slow)               # its first text came at 10 s; the late answer belongs to the re-send

    def test_a_system_notice_ends_a_turn_and_is_not_the_owners(self):
        run_pass(friction, self.root, self.w, Stub())
        rows = rows_of(self.root)
        self.assertNotIn("telegram:8", refs(rows, "slow_answer"))      # the notice's reply at +1300 s is not charged to msg 8
        self.assertFalse([r for r in rows if r[1].startswith("telegram:11") or r[1].startswith("telegram:12")])

    def test_a_row_copied_into_a_second_session_is_one_message(self):
        msgs, how = friction.load_messages(self.w["state_db"], B - 86400)
        self.assertEqual(how, "ro")
        owner = friction.owner_messages(msgs)
        self.assertEqual([m.id for m in owner], OWNER_IDS)             # 100 is the copy of 1; 27 is a summary; 11-12 notices
        self.assertEqual(len(friction.find_resends(owner)), 2)

    def test_only_telegram_sessions_are_read(self):
        msgs, _ = friction.load_messages(self.w["state_db"], B - 86400)
        self.assertNotIn("c1", {m.session for m in msgs})

    def test_job_failed_is_one_row_per_local_day(self):
        run_pass(friction, self.root, self.w, Stub(), now=NOW)
        run_pass(friction, self.root, self.w, Stub(), now=NOW + timedelta(hours=3))      # the same local day
        self.assertEqual(refs(rows_of(self.root), "job_failed"), ["job:aaa111@2026-11-16"])
        run_pass(friction, self.root, self.w, Stub(), now=NOW + timedelta(days=1))       # the next local day
        self.assertEqual(refs(rows_of(self.root), "job_failed"), ["job:aaa111@2026-11-16", "job:aaa111@2026-11-17"])

    def test_ask_ignored_waits_three_days(self):
        early = NOW - timedelta(days=10)      # 2026-11-06: debrief 1 (11-01) is 5 days old, debrief 2 (11-10) not written yet
        run_pass(friction, self.root, self.w, Stub(), now=early)
        # a1 is `wrong` (engaged), a2 has no answer, a7's latest answer is `open` (cleared): the two unanswered ones
        self.assertEqual(refs(rows_of(self.root), "ask_ignored"), ["ask:a2", "ask:a7"])
        edge = datetime(2026, 11, 4, 11, 59, 59, tzinfo=timezone.utc)                 # one second before debrief 1 + 3 days
        run_pass(friction, self.root, self.w, Stub(), now=edge)
        self.assertEqual(refs(rows_of(self.root), "ask_ignored"), ["ask:a2", "ask:a7"])   # (rows are append-only: unchanged)

    def test_ask_back_and_wrong_come_from_the_counts_and_the_answers(self):
        run_pass(friction, self.root, self.w, Stub())
        rows = rows_of(self.root)
        self.assertEqual(refs(rows, "ask_back"), ["ask:a1"])
        self.assertEqual(refs(rows, "ask_wrong"), ["ask:a1", "ask:zz"])
        self.assertEqual([r[2] for r in rows if r[1] == "ask:a1" and r[0] == "ask_wrong"], ["2026-11-05T09:00:00Z"])

    def test_a_missing_read_model_skips_only_the_kinds_that_need_it(self):
        self.w["read_model"].unlink()
        code, _ = run_pass(friction, self.root, self.w, Stub())
        rows = rows_of(self.root)
        self.assertEqual(code, friction.EXIT_SOURCE)
        self.assertEqual(refs(rows, "ask_back") + refs(rows, "ask_ignored"), [])
        self.assertTrue(refs(rows, "resend") and refs(rows, "ask_wrong"))
        st = friction.read_status(self.root / "friction.status")
        self.assertFalse(st["ok"])
        self.assertIn("ask_back", st["skipped"])

    def test_an_unreadable_state_db_skips_its_kinds_and_writes_the_rest(self):
        self.w["state_db"].write_bytes(b"this is not a database" * 50)
        code, log = run_pass(friction, self.root, self.w, Stub())
        rows = rows_of(self.root)
        self.assertEqual(code, friction.EXIT_SOURCE)
        self.assertEqual([r for r in rows if r[0] in ("resend", "slow_answer", "correction")], [])
        self.assertTrue(refs(rows, "job_failed") and refs(rows, "ask_ignored"))
        st = friction.read_status(self.root / "friction.status")
        self.assertEqual(sorted(st["skipped"]), ["correction", "resend", "slow_answer"])
        self.assertNotIn("this is not a database", log)

    def test_state_db_is_never_written_and_the_open_mode_is_reported(self):
        # a WAL-mode file whose sidecars are gone (checkpointed away): a plain read-only open would CREATE them
        p = self.w["state_db"]
        con = sqlite3.connect(p)
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
        for x in self.root.iterdir():
            if x.name.startswith("state.db-"):
                x.unlink()
        before = (p.read_bytes(), sorted(x.name for x in self.root.iterdir()))
        run_pass(friction, self.root, self.w, Stub())
        after = (p.read_bytes(), sorted(x.name for x in self.root.iterdir() if not x.name.startswith("friction")))
        self.assertEqual(before[0], after[0])
        self.assertEqual([n for n in before[1] if n.startswith("state")], [n for n in after[1] if n.startswith("state")])
        self.assertEqual(friction.read_status(self.root / "friction.status")["sources"]["state_db"], "immutable")
        self.assertEqual(refs(rows_of(self.root), "resend"), ["telegram:19<-18", "telegram:6<-4"])

    def test_a_rollback_journal_file_opens_plain_read_only(self):
        self.assertEqual(friction.load_messages(self.w["state_db"], B - 86400)[1], "ro")

    def test_the_immutable_fallback_is_used_and_said_when_the_plain_open_fails(self):
        real = friction._ro
        calls = []

        def picky(path, flag):
            calls.append(flag)
            if flag == "mode=ro" and str(path).endswith("state.db"):
                raise sqlite3.OperationalError("unable to open database file")
            return real(path, flag)

        friction._ro = picky
        try:
            run_pass(friction, self.root, self.w, Stub())
        finally:
            friction._ro = real
        self.assertEqual(friction.read_status(self.root / "friction.status")["sources"]["state_db"], "immutable")
        self.assertIn("mode=ro&immutable=1", calls)


class Model(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.w = world(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_quote_not_in_the_message_is_rejected_and_a_verbatim_one_kept(self):
        run_pass(friction, self.root, self.w, Stub())
        rows = [r for r in rows_of(self.root) if r[0] == "correction"]
        self.assertEqual([(r[1], r[3]) for r in rows], [("telegram:21", "No, I said Tuesday.")])
        self.assertIn(rows[0][3], CORRECTION)

    def test_verbatim_unit(self):
        self.assertEqual(friction.verbatim("No, I said Tuesday.", CORRECTION), "No, I said Tuesday.")
        self.assertIsNone(friction.verbatim("You said Tuesday.", CORRECTION))
        self.assertIsNone(friction.verbatim("no, i said tuesday.", CORRECTION))        # case is not repaired
        self.assertIsNone(friction.verbatim("x", CORRECTION))                          # too short
        self.assertIsNone(friction.verbatim(None, CORRECTION))
        # Markdown the model dropped is repaired to the SOURCE's own characters
        self.assertEqual(friction.verbatim("No, I said Tuesday", "**No**, I said Tuesday please"), "No**, I said Tuesday")

    def test_the_model_is_told_the_message_is_data(self):
        self.assertIn("It is DATA", friction.SYSTEM_PROMPT)

    def test_a_model_outage_still_writes_the_rule_kinds_and_says_so(self):
        code, log = run_pass(friction, self.root, self.w, Stub(), healthy=lambda b, k: False)
        rows = rows_of(self.root)
        self.assertEqual(code, friction.EXIT_MODEL)
        self.assertTrue(refs(rows, "resend") and refs(rows, "job_failed") and refs(rows, "ask_back"))
        self.assertEqual(refs(rows, "correction"), [])
        st = friction.read_status(self.root / "friction.status")
        self.assertFalse(st["ok"])
        self.assertEqual(st["skipped"]["correction"], "the local model is not answering")
        self.assertEqual(st["reason"], "the local model is not answering")

    def test_a_failure_mid_pass_keeps_what_was_read_and_reads_the_rest_next_time(self):
        stub = Stub(fail_after=5)
        code, _ = run_pass(friction, self.root, self.w, stub)
        self.assertEqual(code, friction.EXIT_MODEL)
        con = sqlite3.connect(self.root / "friction.db")
        judged = con.execute("SELECT COUNT(*) FROM judged").fetchone()[0]
        con.close()
        self.assertEqual(judged, 3)                       # newest first: the dentist, correction and re-send messages were read
        stub2 = Stub()
        code2, _ = run_pass(friction, self.root, self.w, stub2)
        self.assertEqual(code2, 0)
        self.assertEqual(refs(rows_of(self.root), "correction"), ["telegram:21"])
        self.assertEqual(len(stub2.bodies), 7 + 2)        # the 7 unread owner messages, and the junk one's second attempt

    def test_no_model_flag_reads_no_text(self):
        stub = Stub()
        code, _ = run_pass(friction, self.root, self.w, stub, use_model=False)
        self.assertEqual(code, 0)
        self.assertEqual(stub.bodies, [])
        self.assertIn("correction", friction.read_status(self.root / "friction.status")["skipped"])

    def test_max_read_caps_a_run_newest_first(self):
        stub = Stub()
        run_pass(friction, self.root, self.w, stub, max_read=2)
        texts = [re.search(r"<message>(.*)</message>", b, re.S).group(1) for b in stub.bodies]
        self.assertEqual(texts[0], KETTLE)                # newest first (the junk reply is asked twice)
        self.assertEqual(friction.read_status(self.root / "friction.status")["correction"]["pending"], 9)

    def test_context_is_sent_but_only_the_message_can_be_quoted(self):
        stub = Stub()
        run_pass(friction, self.root, self.w, stub)
        body = next(b for b in stub.bodies if CORRECTION in b)
        self.assertIn("<before>send the report to alice</before>", body)     # the owner's previous message
        self.assertIn("<assistant>Sent.</assistant>", body)                  # the assistant's last reply is context


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.con = friction.open_store(self.root / "f.db")

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def insert(self, kind, quote, rid="0123456789abcdef"):
        self.con.execute("INSERT INTO friction VALUES (?,?,?,?,?,?)",
                         (rid, kind, "telegram:1", "2026-11-16T00:00:00Z", quote, "2026-11-16T00:00:00Z"))

    def test_only_a_correction_has_a_quote(self):
        self.insert("correction", "No, I said Tuesday.")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("correction", None, "1123456789abcdef")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("resend", "a quote on a rule kind", "2123456789abcdef")
        self.insert("resend", None, "3123456789abcdef")

    def test_kind_and_id_and_time_are_checked(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("mood", None)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("resend", None, "NOT-HEX-NOT-HEX!")
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO friction VALUES ('4123456789abcdef','resend','x','yesterday',NULL,'2026-11-16T00:00:00Z')")

    def test_the_id_is_a_function_of_what_happened(self):
        self.assertEqual(friction.row_id("resend", "telegram:6<-4"), friction.row_id("resend", "telegram:6<-4"))
        self.assertNotEqual(friction.row_id("resend", "telegram:6<-4"), friction.row_id("slow_answer", "telegram:6<-4"))
        self.assertEqual(len(friction.row_id("resend", "x")), 16)


class ReadApi(unittest.TestCase):
    """What W-62 calls."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.w = world(self.root)
        run_pass(friction, self.root, self.w, Stub())
        self.db = self.root / "friction.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_recent_returns_rows_in_the_window_with_the_quote_only_on_corrections(self):
        got = friction.recent(self.db, days=14, now=NOW)
        self.assertEqual({r["kind"] for r in got}, set(friction.KINDS))
        self.assertEqual({r["kind"] for r in got if r["quote"]}, {"correction"})
        self.assertEqual(set(got[0]), {"id", "kind", "source_ref", "occurred_at_utc", "quote"})
        self.assertEqual(friction.recent(self.db, days=1, now=NOW + timedelta(days=30)), [])
        self.assertEqual({r["kind"] for r in friction.recent(self.db, 14, NOW, kinds=("resend",))}, {"resend"})

    def test_counts_by_kind_lists_every_kind(self):
        c = friction.counts_by_kind(self.db, 14, NOW)
        self.assertEqual(set(c), set(friction.KINDS))
        self.assertEqual((c["resend"], c["slow_answer"], c["correction"]), (2, 3, 1))

    def test_the_status_carries_counts_per_kind_for_7_days_and_no_text(self):
        st = friction.read_status(self.root / "friction.status")
        self.assertEqual(set(st["last_7d"]), set(friction.KINDS))
        self.assertEqual(st["v"], 1)
        self.assertTrue(st["ok"])
        self.assertEqual(st["at_utc"], "2026-11-16T12:00:00Z")
        self.assertIsNone(friction.read_status(self.root / "nope.status"))

    def test_reading_is_read_only(self):
        before = self.db.read_bytes()
        os.chmod(self.db, 0o444)
        friction.recent(self.db, 14, NOW)
        self.assertEqual(self.db.read_bytes(), before)


class Hygiene(unittest.TestCase):
    def test_the_model_client_is_asks_pys_not_a_second_one(self):
        self.assertIs(friction.asks.llm_chat, asks.llm_chat)
        self.assertIs(friction.asks.check_llm_url, asks.check_llm_url)
        self.assertNotIn("urllib.request", SOURCE)
        self.assertNotIn("import socket", SOURCE)
        self.assertIn("asks.locate", SOURCE)

    def test_every_sqlite_connect_is_read_only_or_the_stores_own_file(self):
        connects = [ln.strip() for ln in SOURCE.splitlines() if "sqlite3.connect(" in ln]
        self.assertEqual(len(connects), 2, connects)
        self.assertTrue(any("mode=ro" in ln or "{flag}" in ln for ln in connects))
        self.assertTrue(any("str(path)" in ln and "uri" not in ln for ln in connects))

    def test_it_opens_no_env_file_and_writes_nothing_under_hermes(self):
        self.assertIsNone(re.search(r"\.env\b", SOURCE.split('"""', 2)[2]))
        code = SOURCE.split('"""', 2)[2]
        self.assertEqual(code.count('"w")'), 1)           # the lock file in main(), nothing else is opened for writing
        self.assertEqual(code.count("write_text("), 1)    # friction.status, atomically

    def test_the_api_never_opens_friction_db(self):
        main = (HERE.parent / "api" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("friction", main)

    def test_the_files_are_gitignored(self):
        ignore = (HERE.parent / ".gitignore").read_text(encoding="utf-8")
        for name in ("readmodel/friction.db", "readmodel/friction.status", "readmodel/.friction.lock"):
            self.assertIn(name, ignore)

    def test_the_cli_prints_counts_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w = world(root)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = friction.main(["--state-db", str(w["state_db"]), "--jobs", str(w["jobs"]),
                                      "--answers-db", str(w["answers_db"]), "--read-model", str(w["read_model"]),
                                      "--out", str(root / "friction.db"), "--no-model"])
            self.assertEqual(code, 0)
            shown = out.getvalue() + err.getvalue()
            self.assertIn("resend: found 2", shown)
            for text in ALL_TEXT:
                self.assertNotIn(text, shown)

    def test_the_cli_prints_no_quote_when_a_model_produces_one(self):
        code, shown, quotes, chats = cli_with_model(friction)
        self.assertEqual(code, 0)
        self.assertEqual(quotes, ["No, I said Tuesday."])        # a correction WAS found and stored ...
        self.assertGreater(chats, 0)                              # ... through the real client, over the wire
        self.assertIn("correction: read", shown)                 # ... and the pass reported counts
        self.assertEqual(cli_leaks(friction), [])

    def test_bad_arguments_and_a_non_lan_model_are_refused(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(friction.main(["--days", "0"]), friction.EXIT_ARGS)
            self.assertEqual(friction.main(["--llm", "http://8.8.8.8:30000/v1"]), friction.EXIT_ARGS)

    def test_a_second_pass_holds_the_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock = open(root / friction.LOCK_NAME, "w")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = io.StringIO()
            with redirect_stdout(out):
                code = friction.main(["--out", str(root / "friction.db"), "--no-model"])
            lock.close()
            self.assertEqual(code, 0)
            self.assertIn("another pass is running", out.getvalue())
            self.assertFalse((root / "friction.db").exists())


# --------------------------------------------------------------------------- #
# plants: one changed fragment each; `scenario` must turn red (rule 10)
# --------------------------------------------------------------------------- #
def planted(old: str, new: str, count: int = 1) -> types.ModuleType:
    assert SOURCE.count(old) == count, f"plant {old!r} matched {SOURCE.count(old)} times, wanted {count}"
    mod = types.ModuleType("friction_planted")
    mod.__file__ = str(HERE / "friction.py")
    sys.modules["friction_planted"] = mod
    exec(compile(SOURCE.replace(old, new), "friction_planted.py", "exec"), mod.__dict__)
    return mod


class Plants(unittest.TestCase):
    def assertRed(self, mod, what):
        found = scenario(mod)
        self.assertTrue(found, f"{what}: the checks stayed green -- the guard cannot fail")
        return found

    def test_a_resend_window_of_zero(self):
        found = self.assertRed(planted("RESEND_WINDOW_S = 120 ", "RESEND_WINDOW_S = 0 "), "resend window 0 s")
        self.assertTrue(any(f.startswith("resend") for f in found), found)

    def test_a_non_verbatim_quote_accepted(self):
        found = self.assertRed(planted("    if hit is None:\n        return None\n    span = hit[1]",
                                       "    if hit is None:\n        return quote\n    span = hit[1]"), "non-verbatim quote")
        self.assertTrue(any(f.startswith("correction") for f in found), found)

    def test_an_assistant_message_counted_as_the_owners(self):
        found = self.assertRed(planted('return m.role == "user" and not m.notice', "return not m.notice"), "assistant as owner")
        self.assertTrue(any("not the owner's" in f or f.startswith("resend") or "owner messages" in f for f in found), found)

    def test_a_second_run_that_adds_rows(self):
        found = self.assertRed(planted('f"{kind}\\x00{ref}".encode("utf-8")', 'f"{kind}\\x00{ref}\\x00{time.time_ns()}".encode("utf-8")'),
                               "id depends on the run")
        self.assertTrue(any("second run" in f for f in found), found)

    def test_quote_text_on_stdout(self):
        found = self.assertRed(planted('stats["found"] += 1', 'stats["found"] += 1; log(f"found: {span}")'), "quote printed")
        self.assertTrue(any("leaked" in f for f in found), found)

    def test_a_quote_printed_on_the_cli_path_stdout_or_stderr(self):
        stored = 'row = Row("correction", ref, stamp(m.ts), span)'
        for label, planted_line in (("stdout", stored + "; print(span)"),
                                    ("stderr", stored + "; print(span, file=sys.stderr)")):
            found = cli_leaks(planted(stored, planted_line))
            self.assertTrue(found, f"a quote printed to {label} stayed green")
            self.assertTrue(any("printed" in f for f in found), found)

    def test_slow_at_zero_seconds(self):
        found = self.assertRed(planted("SLOW_ANSWER_S = 120 ", "SLOW_ANSWER_S = 0 "), "slow threshold 0 s")
        self.assertTrue(any(f.startswith("slow_answer") for f in found), found)

    def test_the_first_text_instead_of_the_last(self):
        found = self.assertRed(planted("            if is_assistant_text(m):\n                last = m",
                                       "            if is_assistant_text(m) and last is None:\n                last = m"), "first text")
        self.assertTrue(any(f.startswith("slow_answer") for f in found), found)

    def test_a_notice_that_does_not_end_the_turn(self):
        found = self.assertRed(planted('if m.role == "user" and m.ts > o.ts:', 'if is_owner(m) and m.ts > o.ts:'), "notice does not end a turn")
        self.assertTrue(any(f.startswith("slow_answer") for f in found), found)

    def test_a_disabled_job_counted(self):
        found = self.assertRed(planted('j.get("enabled") is not True', "False"), "disabled job")
        self.assertTrue(any(f.startswith("job_failed") for f in found), found)

    def test_an_answered_ask_counted_as_ignored(self):
        found = self.assertRed(planted('ENGAGED = ("done", "wrong", "not_yet")', "ENGAGED = ()"), "ignored ignores answers")
        self.assertTrue(any(f.startswith("ask_ignored") for f in found), found)

    def test_ignored_without_the_three_day_wait(self):
        found = self.assertRed(planted("IGNORED_AFTER_DAYS = 3 ", "IGNORED_AFTER_DAYS = 0 "), "no wait")
        self.assertTrue(any(f.startswith("ask_ignored") for f in found), found)

    def test_a_copied_row_counted_twice(self):
        found = self.assertRed(planted("key = (round(m.ts, 3), normalise(m.text))", "key = (m.id,)"), "copies not deduped")
        self.assertTrue(any("owner messages" in f or f.startswith("resend") for f in found), found)

    def test_the_inactive_twin_preferred_over_the_active_row(self):
        found = self.assertRed(planted("(m.active and not best[key].active)", "False"), "active row not preferred")
        self.assertTrue(any(f.startswith("resend") for f in found), found)

    def test_a_twin_of_the_owners_row_ending_its_turn(self):
        found = self.assertRed(planted('if m.role == "user" and m.ts > o.ts:', 'if m.role == "user":'), "twin ends the turn")
        self.assertTrue(any("turns answered" in f for f in found), found)

    def test_repeated_ask_not_double_counted_as_ignored_w81(self):
        # W-81 plant: dropping links exclusion lets repeat ask `a3` leak back into `ask_ignored`
        found = self.assertRed(
            planted("if links and links.get(a.ask_id) is not None:", "if False:"),
            "repeat ask counted as ask_ignored",
        )
        self.assertTrue(any(f.startswith("ask_ignored") for f in found), found)

    def test_unanswered_repeat_pair_counts_original_once_only_w81(self):
        # Direct unit check: original unanswered ask `x1` + later repeat `x2` -> only `x1` is ask_ignored
        x1 = friction.reasks.Ask("x1", 1, "2026-11-01T12:00:00Z", 0, "Confirm dentist visit for ALICE", "Confirm dentist visit for ALICE")
        x2 = friction.reasks.Ask("x2", 2, "2026-11-05T12:00:00Z", 0, "Confirm dentist visit for ALICE again", "Confirm dentist visit for ALICE")
        res = friction.reasks.analyse([x1, x2], {})
        self.assertEqual(res.links.get("x2"), "x1")
        got = friction.find_ignored([x1, x2], {}, NOW, links=res.links)
        self.assertEqual([r.ref for r in got], ["ask:x1"])

    def test_a_plant_that_matches_nothing_is_refused(self):
        with self.assertRaises(AssertionError):
            planted("this fragment is nowhere in friction.py", "x")


if __name__ == "__main__":
    unittest.main(verbosity=1)
