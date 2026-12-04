"""Tests for answers_to_hermes.py -- your answers reach the personal agent through Hindsight (W-54).

Hindsight is STUBBED: a fake with the module's four methods, and one loopback stub server for the test that proves
what is put on the wire. Synthetic text only: ALICE / BOB placeholders and an invented SENTINEL.

    python3 readmodel/test_answers_to_hermes.py
    LIFEOS_E2E_HINDSIGHT=1 python3 readmodel/test_answers_to_hermes.py     # also the scratch-bank end to end

The END-TO-END class talks to the real Hindsight on 127.0.0.1:8889, but ONLY to a scratch bank it creates
(`lifeos-verify-<yyyymmdd>-<random>`) and deletes; `scratch_guard` refuses any other bank name before a request is made.
Each guard is shown able to fail (AGENTS.md rule 10): `ledger_problems`, `wire_problems` and the `Plants` class.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import answers_to_hermes as ath  # noqa: E402
import asks as asks_mod  # noqa: E402

SENTINEL = "SENTINEL-NOT-A-REAL-ANSWER"
NOW = datetime(2026, 11, 16, 4, 0, 0, tzinfo=timezone.utc)          # Sun 15 Nov, 22:00 in America/Chicago
SETTLED = "2026-11-16T03:00:00Z"                                      # an hour old: past the undo window
FRESH = "2026-11-16T03:55:00Z"                                        # five minutes old: still undoable

ANSWERS_SCHEMA = """
CREATE TABLE answer (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL, state TEXT NOT NULL, note TEXT, answered_at_utc TEXT NOT NULL
) STRICT;
"""
CTX_PROMPT = "Reply to ALICE about the signed permit."
CTX_QUOTE = "Worth a reply to **ALICE** about the permit?"


class Fake:
    """The four calls of `ath.Hindsight`, in memory. `docs` is the bank: document_id -> the item it holds."""

    def __init__(self, bank="lifeos-verify-20261115-abc123"):
        self.bank = bank
        self.down = False
        self.docs: dict = {}
        self.ops: dict = {}                 # operation id -> status
        self.calls: list = []
        self.refuse: set = set()            # document ids whose retain is refused
        self.auto_complete = False

    def healthy(self):
        return not self.down

    def retain(self, item, op_id):
        self.calls.append(("retain", item["document_id"], op_id))
        if self.down:
            raise ath.HindsightError("Hindsight could not be reached (URLError)")
        if item["document_id"] in self.refuse:
            raise ath.HindsightError("Hindsight refused the item (HTTP 500)", status=500)
        self.last_item = item
        if op_id not in self.ops:
            self.ops[op_id] = "completed" if self.auto_complete else "pending"
            self.pending_doc = getattr(self, "pending_doc", {})
            self.pending_doc[op_id] = item
            if self.auto_complete:
                self.docs[item["document_id"]] = item
        return op_id

    def complete(self, op_id, status="completed"):
        self.ops[op_id] = status
        if status == "completed":
            item = self.pending_doc[op_id]
            self.docs[item["document_id"]] = item

    def operation(self, op_id):
        self.calls.append(("operation", op_id))
        if self.down:
            raise ath.HindsightError("Hindsight could not be reached (URLError)")
        return self.ops.get(op_id, "unknown")

    def retract(self, document_id):
        self.calls.append(("retract", document_id))
        if self.down:
            raise ath.HindsightError("Hindsight could not be reached (URLError)")
        return self.docs.pop(document_id, None) is not None

    def verbs(self, name):
        return [c for c in self.calls if c[0] == name]


# ---- fixtures ----------------------------------------------------------------------------------------
def make_answers(path: Path, rows) -> Path:
    con = sqlite3.connect(path)
    con.executescript(ANSWERS_SCHEMA)
    for ask_id, state, note, at in rows:
        con.execute("INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES (?,?,?,?)", (ask_id, state, note, at))
    con.commit(); con.close()
    return path


def add_answer(path: Path, ask_id, state, note, at):
    con = sqlite3.connect(path)
    con.execute("INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES (?,?,?,?)", (ask_id, state, note, at))
    con.commit(); con.close()


def make_lifeos(path: Path, asks) -> Path:
    """A read model with one catch-up debrief and the given asks [(ask_id, prompt, quote)]."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
    secs = [{"heading": "Messages", "text": " ".join(q for _, _, q in asks) or "Nothing."}]
    con.execute("INSERT INTO debrief (id, kind, slot, debrief_date, written_at_utc, source_path, sections, chars)"
                " VALUES (20261115 * 10 + 3, 'catchup', 'evening', '2026-11-15', '2026-11-15T20:00:00Z', 'x', ?, 10)",
                (json.dumps(secs),))
    con.execute("INSERT INTO debrief_ask_set (debrief_id, text_sha256, model, extracted_at_utc, ask_count) VALUES (20261153, ?, 'm', '2026-11-15T20:10:00Z', ?)"
                .replace("20261153", str(20261115 * 10 + 3)), ("a" * 64, len(asks)))
    for n, (ask_id, prompt, quote) in enumerate(asks):
        con.execute("INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt) VALUES (?,?,?,?,?,?,?)",
                    (ask_id, 20261115 * 10 + 3, n, 0, quote, "reply", prompt))
    con.commit(); con.close()
    return path


A1, A2, A3 = "00000000000000a1", "00000000000000a2", "00000000000000a3"


class World(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.answers = make_answers(self.root / "answers.db", [])
        self.lifeos = make_lifeos(self.root / "lifeos.db", [(A1, CTX_PROMPT, CTX_QUOTE), (A2, "Bring the forms.", "Bring the forms."),
                                                            (A3, f"Call BOB {SENTINEL}", f"Call BOB {SENTINEL} today.")])
        self.ledger = self.root / "answers_sent.db"
        self.status = self.root / ath.STATUS_NAME
        self.current = self.root / ath.CURRENT_NAME
        self.hs = Fake()
        self.lines: list = []

    def run_sweep(self, now=NOW):
        return ath.sweep(self.answers, self.lifeos, self.ledger, self.status, self.hs, name="ALICE-OWNER", now=now,
                         current_path=self.current, log=self.lines.append)

    def rows(self):
        if not self.ledger.exists():
            return []
        con = sqlite3.connect(self.ledger)
        try:
            return con.execute("SELECT ask_id, answer_seq, action, state, status, operation_id FROM sent ORDER BY id").fetchall()
        finally:
            con.close()

    def status_json(self):
        return json.loads(self.status.read_text())

    def current_json(self):
        return json.loads(self.current.read_text(encoding="utf-8"))


def ledger_problems(rows, status) -> list[str]:
    """What is wrong with the ledger for the asks in `status`: a ledger that records an operation for a failed
    send, or two live rows for one (ask, answer row)."""
    bad = []
    seen = set()
    for ask_id, seq, action, state, st, op in rows:
        if action == "retain" and not op:
            bad.append("a retain with no operation id")
        if action == "retract" and op:
            bad.append("a retract with an operation id")
        if st != "failed" and (ask_id, seq, action) in seen:
            bad.append(f"{ask_id}: the same answer row sent twice")
        seen.add((ask_id, seq, action))
    return bad


# ---- the words -------------------------------------------------------------------------------------------
class Words(unittest.TestCase):
    CTX = {"prompt": CTX_PROMPT, "quote": CTX_QUOTE, "kind": "reply", "slot": "evening", "debrief_date": "2026-11-15", "debrief_kind": "catchup"}

    def test_each_state_is_a_plain_sentence_with_who_what_when(self):
        got = {st: ath.compose(self.CTX, {"state": st, "note": None, "at": SETTLED}, "ALICE-OWNER") for st in ("done", "not_yet", "wrong")}
        for st, words in (("done", "is done."), ("not_yet", "is not done yet."), ("wrong", "was wrong: the debrief should not have asked it.")):
            self.assertIn("On Sun 15 Nov, ALICE-OWNER said that the item \"Reply to ALICE about the signed permit.\" "
                          "(from the evening catch-up of Sun 15 Nov) " + words, got[st])
        for s in got.values():
            self.assertNotRegex(s, r"[*_`<>]|\b[0-9a-f]{16}\b|\.db|/")

    def test_the_debriefs_own_words_are_added_only_when_they_say_something_else(self):
        s = ath.compose(self.CTX, {"state": "done", "note": None, "at": SETTLED}, "X")
        self.assertIn("The debrief's own words were \"Worth a reply to ALICE about the permit?\"", s)
        same = {**self.CTX, "quote": "**Reply to ALICE about the signed permit**"}
        self.assertNotIn("own words", ath.compose(same, {"state": "done", "note": None, "at": SETTLED}, "X"))

    def test_the_note_is_quoted_cleaned_and_capped(self):
        s = ath.compose(self.CTX, {"state": "wrong", "note": "  It was\nthe other\tBOB. <b>x</b> " + "y" * 900, "at": SETTLED}, "X")
        self.assertIn("X's note: It was the other BOB. <b>x</b> ", s)       # text stays text
        self.assertLess(len(s), 1200)
        self.assertNotIn("\n", s)

    def test_the_day_is_the_answers_local_day_not_utc(self):
        for at, want in (("2026-11-16T03:00:00Z", "Sun 15 Nov"), ("2026-11-16T07:00:00Z", "Mon 16 Nov")):
            self.assertIn(f"On {want},", ath.compose(self.CTX, {"state": "done", "note": None, "at": at}, "X"))

    def test_the_item_is_what_the_server_was_proved_to_replace_by(self):
        item = ath.build_item(A1, self.CTX, {"state": "done", "note": None, "at": SETTLED}, "X")
        self.assertEqual(item["document_id"], "lifeos-ask-" + A1)
        self.assertEqual(item["tags"], ["lifeos-answer", "debrief-ask"])
        self.assertEqual(item["update_mode"], "replace")
        self.assertEqual(item["timestamp"], SETTLED)
        self.assertTrue(all(isinstance(v, str) for v in item["metadata"].values()))
        self.assertNotIn("answer text", json.dumps(item["metadata"]))

    def test_operation_ids_are_stable_per_attempt_and_differ_otherwise(self):
        a = ath.operation_id("obsidian", A1, 3, 0)
        self.assertEqual(a, ath.operation_id("obsidian", A1, 3, 0))
        self.assertRegex(a, r"^[0-9a-f-]{36}$")
        for other in (ath.operation_id("obsidian", A1, 3, 1), ath.operation_id("obsidian", A1, 4, 0),
                      ath.operation_id("obsidian", A2, 3, 0), ath.operation_id("lifeos-verify-20261115-abc123", A1, 3, 0)):
            self.assertNotEqual(a, other)


class Guards(unittest.TestCase):
    def test_only_loopback_over_plain_http(self):
        for ok in ("http://127.0.0.1:8889", "http://localhost:8889", "http://127.0.0.1:8889/"):
            self.assertEqual(ath.check_url(ok), ok.rstrip("/"))
        for bad in ("http://192.0.2.41:8889", "http://8.8.8.8", "https://127.0.0.1:8889", "http://user:pw@127.0.0.1", "ftp://127.0.0.1", "nonsense"):
            with self.assertRaises(ath.HindsightError, msg=bad):
                ath.check_url(bad)

    def test_only_obsidian_and_scratch_banks(self):
        for ok in ("obsidian", "lifeos-verify-20261115-abc123", "lifeos-verify-20261115-0a1b2c3d4e"):
            self.assertEqual(ath.check_bank(ok), ok)
        for bad in ("personal", "shared", "obsidian2", "OBSIDIAN", "lifeos-verify-", "lifeos-verify-2026-abc", "x/obsidian", "", "lifeos-verify-20261115-abc123/../personal"):
            with self.assertRaises(ath.HindsightError, msg=bad):
                ath.check_bank(bad)
        with self.assertRaises(ath.HindsightError):
            ath.Hindsight("http://127.0.0.1:8889", "personal")


# ---- the sweep ---------------------------------------------------------------------------------------
class Sweeping(World):
    def test_an_answer_inside_the_undo_window_waits(self):
        add_answer(self.answers, A1, "done", None, FRESH)
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(self.hs.calls, [])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status_json()["waiting"], 1)
        self.assertTrue(self.status_json()["ok"])
        self.assertEqual(self.run_sweep(NOW + timedelta(minutes=10)), 0)      # ten minutes on, it is settled
        self.assertEqual(len(self.hs.verbs("retain")), 1)

    def test_a_settled_answer_is_retained_once_and_a_rerun_sends_nothing_new(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        self.assertEqual(self.run_sweep(), 0)
        [(_, doc, op)] = self.hs.verbs("retain")
        self.assertEqual(doc, "lifeos-ask-" + A1)
        self.assertEqual(self.rows(), [(A1, 1, "retain", "done", "accepted", op)])
        self.assertEqual(ledger_problems(self.rows(), None), [])
        # the operation is still running: nothing is sent, and it is asked about
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(len(self.hs.verbs("retain")), 1)
        self.hs.complete(op)
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(len(self.hs.verbs("retain")), 1)
        self.assertEqual(self.rows()[0][4], "completed")
        self.assertEqual((self.status_json()["sent"], self.status_json()["waiting"], self.status_json()["failing"]), (1, 0, 0))
        self.assertEqual(self.run_sweep(), 0)                                  # and again: still nothing
        self.assertEqual(len(self.hs.verbs("retain")), 1)

    def test_the_sentence_sent_is_the_one_composed_from_the_asks_own_words(self):
        add_answer(self.answers, A1, "wrong", "It was the other ALICE.", SETTLED)
        self.run_sweep()
        sent = self.hs.last_item
        self.assertIn("ALICE-OWNER said that the item \"Reply to ALICE about the signed permit.\"", sent["content"])
        self.assertIn("It was the other ALICE.", sent["content"])
        self.assertEqual(sent["timestamp"], SETTLED)

    def test_a_changed_answer_replaces_and_leaves_one_current_fact(self):
        self.hs.auto_complete = True
        add_answer(self.answers, A1, "done", None, "2026-11-16T02:00:00Z")
        self.run_sweep()
        self.assertEqual(len(self.hs.docs), 1)
        self.assertIn("is done.", self.hs.docs["lifeos-ask-" + A1]["content"])
        add_answer(self.answers, A1, "not_yet", None, SETTLED)               # undo, then not yet
        self.run_sweep()
        self.assertEqual(len(self.hs.docs), 1)
        self.assertIn("is not done yet.", self.hs.docs["lifeos-ask-" + A1]["content"])
        self.assertEqual([r[1:3] for r in self.rows()], [(1, "retain"), (2, "retain")])
        self.assertTrue(all(c[1] == "lifeos-ask-" + A1 for c in self.hs.verbs("retain")), "one document id for the ask, both times")

    def test_a_cleared_answer_retracts_and_one_never_sent_retracts_nothing(self):
        self.hs.auto_complete = True
        add_answer(self.answers, A1, "done", None, "2026-11-16T02:00:00Z")
        self.run_sweep()
        add_answer(self.answers, A1, "open", None, SETTLED)
        add_answer(self.answers, A2, "done", None, "2026-11-16T02:00:00Z")
        add_answer(self.answers, A2, "open", None, "2026-11-16T02:30:00Z")   # done, undone, all before the first tick
        self.run_sweep()
        self.assertEqual(self.hs.docs, {})
        self.assertEqual(self.hs.verbs("retract"), [("retract", "lifeos-ask-" + A1)], "only the ask Hindsight held was retracted")
        self.assertEqual(self.rows()[-1][1:5], (2, "retract", "open", "completed"))
        n = len(self.hs.calls)
        self.run_sweep()
        self.assertEqual(len(self.hs.calls), n, "a settled retraction is not repeated (and nothing is even asked)")
        self.assertEqual(self.status_json()["sent"], 0)

    def test_answering_again_after_a_retraction_retains_again(self):
        self.hs.auto_complete = True
        add_answer(self.answers, A1, "done", None, "2026-11-16T01:00:00Z")
        self.run_sweep()
        add_answer(self.answers, A1, "open", None, "2026-11-16T02:00:00Z")
        self.run_sweep()
        add_answer(self.answers, A1, "wrong", None, "2026-11-16T03:00:00Z")
        self.run_sweep()
        self.assertEqual([r[2] for r in self.rows()], ["retain", "retract", "retain"])
        self.assertIn("was wrong", self.hs.docs["lifeos-ask-" + A1]["content"])

    def test_an_outage_sends_nothing_records_nothing_exits_3_and_the_next_tick_retries(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        self.hs.down = True
        self.assertEqual(self.run_sweep(), ath.EXIT_HINDSIGHT)
        self.assertEqual(self.hs.calls, [], "not even a request: the probe comes first")
        self.assertEqual(self.rows(), [])
        st = self.status_json()
        self.assertFalse(st["ok"])
        self.assertIn("not answering", st["reason"])
        self.assertEqual((st["waiting"], st["sent"]), (1, 0))
        self.hs.down = False
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(len(self.hs.verbs("retain")), 1)

    def test_an_outage_mid_pass_records_only_what_went(self):
        self.hs.auto_complete = True
        add_answer(self.answers, A1, "done", None, SETTLED)
        add_answer(self.answers, A2, "done", None, SETTLED)
        real = self.hs.retain

        def flaky(item, op_id):
            if item["document_id"].endswith(A2):
                self.hs.down = True
            return real(item, op_id)
        self.hs.retain = flaky
        self.assertEqual(self.run_sweep(), ath.EXIT_HINDSIGHT)
        self.assertEqual([r[0] for r in self.rows()], [A1], "the one that failed is not in the ledger")
        self.hs.down = False
        self.hs.retain = real
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(sorted(r[0] for r in self.rows()), [A1, A2])

    def test_one_refused_item_does_not_stop_the_others_or_get_recorded(self):
        self.hs.auto_complete = True
        self.hs.refuse = {"lifeos-ask-" + A1}
        add_answer(self.answers, A1, "done", None, SETTLED)
        add_answer(self.answers, A2, "done", None, SETTLED)
        self.assertEqual(self.run_sweep(), ath.EXIT_HINDSIGHT)
        self.assertEqual([r[0] for r in self.rows()], [A2])
        self.assertEqual(self.status_json()["waiting"], 2, "the refused one, and the other until its operation is confirmed")
        self.hs.refuse = set()
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(sorted(r[0] for r in self.rows()), [A1, A2])

    def test_a_failed_operation_is_sent_again_under_a_new_operation_id(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        self.run_sweep()
        first = self.rows()[0][5]
        self.hs.complete(first, "failed")
        self.assertEqual(self.run_sweep(), ath.EXIT_HINDSIGHT)              # it says so ...
        rows = self.rows()
        self.assertEqual([r[4] for r in rows], ["failed", "accepted"])        # ... and has already tried again
        self.assertNotEqual(rows[0][5], rows[1][5])
        self.hs.complete(rows[1][5])
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(self.status_json()["sent"], 1)

    def test_an_ask_whose_operation_is_running_is_not_overtaken(self):
        add_answer(self.answers, A1, "done", None, "2026-11-16T01:00:00Z")
        self.run_sweep()
        op = self.rows()[0][5]
        add_answer(self.answers, A1, "open", None, "2026-11-16T02:00:00Z")
        self.run_sweep()
        self.assertEqual(self.hs.verbs("retract"), [], "the extraction has not finished: a retraction now would be undone by it")
        self.assertEqual(self.status_json()["waiting"], 1)
        self.hs.complete(op)
        self.run_sweep()
        self.assertEqual(self.hs.verbs("retract"), [("retract", "lifeos-ask-" + A1)])
        self.assertEqual(self.hs.docs, {})

    def test_an_ask_the_read_model_no_longer_holds_is_an_orphan_not_a_failure(self):
        add_answer(self.answers, "00000000000000ff", "done", None, SETTLED)
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(self.hs.verbs("retain"), [])
        st = self.status_json()
        self.assertEqual((st["orphans"], st["waiting"], st["failing"]), (1, 0, 0))

    def test_nothing_is_printed_or_written_that_is_answer_text(self):
        add_answer(self.answers, A3, "wrong", f"{SENTINEL} note", SETTLED)
        self.hs.down = False
        self.run_sweep()
        self.assertIn(SENTINEL, self.hs.last_item["content"], "the sentence does carry the words to Hindsight")
        shown = "\n".join(self.lines) + self.status.read_text() + json.dumps(self.rows())
        con = sqlite3.connect(self.ledger)
        shown += "".join(str(c) for r in con.execute("SELECT * FROM sent") for c in r)
        con.close()
        for needle in (SENTINEL, "ALICE", "permit", "Bring the forms"):
            self.assertNotIn(needle, shown)
        self.hs.down = True
        add_answer(self.answers, A1, "done", f"{SENTINEL}", SETTLED)
        self.lines.clear()
        self.run_sweep()
        self.assertNotIn(SENTINEL, "\n".join(self.lines) + self.status.read_text())

    def test_the_answers_and_the_read_model_are_only_read(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.answers, self.lifeos)}
        self.hs.auto_complete = True
        self.run_sweep()
        add_answer(self.answers, A2, "done", None, SETTLED)      # (the test itself writes answers.db: re-hash after)
        before["answers.db"] = hashlib.sha256(self.answers.read_bytes()).hexdigest()
        self.run_sweep()
        self.assertEqual(hashlib.sha256(self.lifeos.read_bytes()).hexdigest(), before["lifeos.db"])
        self.assertEqual(hashlib.sha256(self.answers.read_bytes()).hexdigest(), before["answers.db"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         sorted(["answers.db", "lifeos.db", "answers_sent.db", ath.STATUS_NAME, ath.CURRENT_NAME]))

    def test_no_answers_file_or_an_empty_one_is_a_quiet_ok(self):
        self.answers.unlink()
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(self.hs.calls, [])
        self.assertTrue(self.status_json()["ok"])


# --------------------------------------------------------------------------- #
# W-56: only an answer the owner TAPPED is ever sent -- not a carried one, not a break
# --------------------------------------------------------------------------- #
BREAK_SCHEMA = """
CREATE TABLE link_break (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL UNIQUE,
  twin_ask_id TEXT NOT NULL, broken_at_utc TEXT NOT NULL) STRICT;
"""
B1, B2, B3 = "00000000000000b1", "00000000000000b2", "00000000000000b3"


def add_later_debrief(path: Path, links) -> None:
    """A morning report written a day after the evening one `make_lifeos` laid, whose asks repeat earlier ones:
    `links` is [(ask_id, the earlier ask_id it repeats or None)]."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    did = 20261116 * 10 + 1
    con.execute("INSERT INTO debrief (id, kind, slot, debrief_date, written_at_utc, source_path, sections, chars)"
                " VALUES (?, 'morning', 'morning', '2026-11-16', '2026-11-16T09:00:00Z', 'x', ?, 10)",
                (did, json.dumps([{"heading": "Tasks", "text": "Synthetic."}])))
    con.execute("INSERT INTO debrief_ask_set (debrief_id, text_sha256, model, extracted_at_utc, ask_count) VALUES (?,?,?,?,?)",
                (did, "b" * 64, "m", "2026-11-16T09:10:00Z", len(links)))
    for n, (ask_id, twin) in enumerate(links):
        con.execute("INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt, repeats_ask_id)"
                    " VALUES (?,?,?,0,?,?,?,?)", (ask_id, did, n, "Synthetic.", "reply", "Reply to ALICE again.", twin))
    con.commit()
    con.close()


def break_link(path: Path, ask_id: str, twin: str) -> None:
    con = sqlite3.connect(path)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'link_break'").fetchone():
        con.executescript(BREAK_SCHEMA)
    con.execute("INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES (?,?,?)", (ask_id, twin, SETTLED))
    con.commit()
    con.close()


def carried_problems(docs, ledger_rows, tapped) -> list[str]:
    """Everything that reached Hindsight or the ledger must be an ask the owner TAPPED (`tapped`: ask ids with an
    `answer` row). Reported as broken promises so a plant can be seen to turn it red."""
    want = {ath.DOC_PREFIX + a for a in tapped}
    out = []
    if set(docs) != want:
        out.append(f"documents {sorted(docs)} are not exactly the tapped asks {sorted(want)}")
    sent = {r[0] for r in ledger_rows}
    if sent != set(tapped):
        out.append(f"the ledger holds {sorted(sent)}, the owner tapped {sorted(tapped)}")
    return out


class CarriedAndBroken(World):
    def setUp(self):
        super().setUp()
        add_later_debrief(self.lifeos, [(B1, A1), (B2, A2), (B3, None)])   # B1 repeats A1, B2 repeats A2, B3 repeats nothing
        self.hs.auto_complete = True

    def test_a_carried_answer_and_a_break_send_nothing_and_only_the_tapped_answer_goes(self):
        add_answer(self.answers, A1, "done", None, SETTLED)           # the owner tapped A1; B1 repeats it (carried), B2 is not
        break_link(self.answers, B2, A2)                              # and the owner broke B2's link: a break, not an answer
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(carried_problems(self.hs.docs, self.rows(), {A1}), [])
        self.assertEqual([a["ask_id"] for a in self.current_json()["answers"]], [A1],
                         "answers_current.json carries only tapped answer rows, never carried asks or breaks")
        self.assertEqual([c[1] for c in self.hs.verbs("retain")], [ath.DOC_PREFIX + A1])
        self.assertEqual(self.hs.verbs("retract"), [])
        st = self.status_json()
        self.assertEqual((st["failing"], st["orphans"]), (0, 0), "a break is not an orphan answer either")
        self.assertEqual(st["waiting"], 1, "only A1's own retain is in flight; the break and the carried ask add nothing")

    def test_a_break_alone_is_a_quiet_nothing_to_send(self):
        break_link(self.answers, B2, A2)
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(self.hs.calls, [])
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.status_json()["ok"])

    def test_tapping_the_repeated_ask_itself_does_send_it(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        add_answer(self.answers, B1, "wrong", None, SETTLED)           # the owner answers the repeat on its own
        self.run_sweep()
        self.assertEqual(carried_problems(self.hs.docs, self.rows(), {A1, B1}), [])

    def test_the_sender_never_opens_the_break_table(self):
        src = (HERE / "answers_to_hermes.py").read_text(encoding="utf-8")
        for needle in ("link_break", "repeats_ask_id"):
            self.assertNotIn(needle, src, "the sender must not know about links or breaks")

    def test_a_sender_that_expanded_carried_answers_would_be_caught(self):
        """Rule 10: plant the defect (the later ask inherits its twin's answer) and the guard must go red."""
        add_answer(self.answers, A1, "done", None, SETTLED)
        real = ath.latest_answers

        def inheriting(path):
            rows = real(path)
            return rows + [dict(r, ask_id=B1, seq=r["seq"] + 1000) for r in rows if r["ask_id"] == A1]
        ath.latest_answers = inheriting
        try:
            self.run_sweep()
        finally:
            ath.latest_answers = real
        found = carried_problems(self.hs.docs, self.rows(), {A1})
        self.assertTrue(found, "the guard stayed green although a carried answer was sent")
        self.assertIn(ath.DOC_PREFIX + B1, self.hs.docs)

    def test_a_sender_that_counted_a_break_as_an_answer_would_be_caught(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        break_link(self.answers, B2, A2)
        real = ath.latest_answers

        def counting_breaks(path):
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            extra = [{"seq": 2000 + i, "ask_id": a, "state": "done", "note": None, "at": SETTLED}
                     for i, (a,) in enumerate(con.execute("SELECT ask_id FROM link_break"))]
            con.close()
            return real(path) + extra
        ath.latest_answers = counting_breaks
        try:
            self.run_sweep()
        finally:
            ath.latest_answers = real
        self.assertTrue(carried_problems(self.hs.docs, self.rows(), {A1}), "a break was sent and the guard did not notice")


# --------------------------------------------------------------------------- #
# W-57 clause 1: answers_current.json (last 14 days, settled, answers.db alone)
# --------------------------------------------------------------------------- #
def current_problems(doc: dict, expected_ids: list[str], now: datetime) -> list[str]:
    """What is wrong with an answers_current.json document: count, exact ids, settle/window bounds, required
    fields, state allowlist, and not_yet suppress_until_date."""
    bad: list[str] = []
    answers = doc.get("answers")
    if not isinstance(answers, list):
        return ["answers is not a list"]
    if doc.get("count") != len(answers):
        bad.append(f"count {doc.get('count')} != len(answers) {len(answers)}")
    got_ids = [a.get("ask_id") for a in answers]
    if got_ids != expected_ids:
        bad.append(f"ask_ids {got_ids} != expected {expected_ids}")
    settle_before = now - timedelta(minutes=10)
    window_after = now - timedelta(days=14)
    for item in answers:
        st = item.get("state")
        if st not in ("done", "not_yet", "wrong"):
            bad.append(f"{item.get('ask_id')}: disallowed state {st!r}")
        at = ath.parse_utc(item["answered_at_utc"])
        if at > settle_before:
            bad.append(f"{item.get('ask_id')}: inside the 10-minute undo window")
        if at < window_after:
            bad.append(f"{item.get('ask_id')}: older than 14 days")
        for key in ("prompt", "quote", "answered_date", "answered_at_utc"):
            if not item.get(key):
                bad.append(f"{item.get('ask_id')}: missing {key}")
        src = item.get("source_debrief")
        if not isinstance(src, dict) or not all(src.get(k) for k in ("kind", "slot", "date", "label")):
            bad.append(f"{item.get('ask_id')}: incomplete source_debrief")
        if st == "not_yet":
            want_until = (date.fromisoformat(item["answered_date"]) + timedelta(days=3)).isoformat()
            if item.get("suppress_until_date") != want_until:
                bad.append(f"{item.get('ask_id')}: not_yet suppress_until_date {item.get('suppress_until_date')!r} != {want_until!r}")
        elif item.get("suppress_until_date") is not None:
            bad.append(f"{item.get('ask_id')}: non-not_yet has suppress_until_date")
    return bad


class CurrentSnapshot(World):
    def test_settled_14d_answers_are_written_with_full_context_and_not_yet_suppress_date(self):
        add_answer(self.answers, A3, "wrong", "Wrong contact.", "2026-11-16T01:00:00Z")
        add_answer(self.answers, A2, "not_yet", None, "2026-11-16T02:00:00Z")
        add_answer(self.answers, A1, "done", "Sent reply.", SETTLED)
        self.assertEqual(self.run_sweep(), 0)
        doc = self.current_json()
        self.assertEqual(current_problems(doc, [A1, A2, A3], NOW), [])
        self.assertEqual((doc["v"], doc["window_days"], doc["settle_minutes"], doc["not_yet_suppress_days"]), (1, 14, 10, 3))
        by_id = {a["ask_id"]: a for a in doc["answers"]}
        self.assertEqual(by_id[A1]["prompt"], CTX_PROMPT)
        self.assertEqual(by_id[A1]["quote"], "Worth a reply to ALICE about the permit?")
        self.assertEqual(by_id[A1]["note"], "Sent reply.")
        self.assertEqual(by_id[A1]["answered_date"], "2026-11-15")
        self.assertEqual(by_id[A1]["source_debrief"]["label"], "evening catch-up of Sun 15 Nov")
        self.assertEqual(by_id[A2]["suppress_until_date"], "2026-11-18")
        self.assertIsNone(by_id[A1]["suppress_until_date"])
        self.assertIsNone(by_id[A3]["suppress_until_date"])

    def test_fresh_stale_cleared_and_orphan_answers_are_excluded(self):
        add_answer(self.answers, A1, "done", None, FRESH)
        add_answer(self.answers, A2, "done", None, "2026-11-01T00:00:00Z")     # > 14 days before NOW
        add_answer(self.answers, A3, "done", None, "2026-11-16T01:00:00Z")
        add_answer(self.answers, A3, "open", None, SETTLED)                    # cleared
        add_answer(self.answers, "00000000000000ff", "done", None, SETTLED)    # orphan: absent from lifeos.db
        self.assertEqual(self.run_sweep(), 0)
        self.assertEqual(current_problems(self.current_json(), [], NOW), [])
        self.assertEqual(self.run_sweep(NOW + timedelta(minutes=10)), 0)       # A1 is now settled
        self.assertEqual(current_problems(self.current_json(), [A1], NOW + timedelta(minutes=10)), [])

    def test_changed_answer_replaces_and_cleared_answer_removes_from_current(self):
        self.hs.auto_complete = True
        add_answer(self.answers, A1, "done", "First.", "2026-11-16T01:00:00Z")
        self.run_sweep()
        self.assertEqual(self.current_json()["answers"][0]["state"], "done")
        add_answer(self.answers, A1, "not_yet", "Later.", "2026-11-16T02:00:00Z")
        self.run_sweep()
        doc = self.current_json()
        self.assertEqual(current_problems(doc, [A1], NOW), [])
        self.assertEqual((doc["answers"][0]["state"], doc["answers"][0]["note"]), ("not_yet", "Later."))
        add_answer(self.answers, A1, "open", None, SETTLED)
        self.run_sweep()
        self.assertEqual(current_problems(self.current_json(), [], NOW), [])

    def test_current_file_is_written_even_when_hindsight_is_down_or_idle(self):
        self.assertEqual(self.run_sweep(), 0)                                  # idle: no answers yet
        self.assertEqual(current_problems(self.current_json(), [], NOW), [])
        add_answer(self.answers, A1, "done", None, SETTLED)
        self.hs.down = True
        self.assertEqual(self.run_sweep(), ath.EXIT_HINDSIGHT)
        self.assertEqual(self.hs.calls, [])
        self.assertEqual(current_problems(self.current_json(), [A1], NOW), [],
                         "answers_current.json is built from answers.db alone and must update even during a Hindsight outage")

    def test_current_problems_catches_each_planted_defect(self):
        """Rule 10: every guard in current_problems must go red on its planted defect."""
        add_answer(self.answers, A1, "done", None, SETTLED)
        add_answer(self.answers, A2, "not_yet", None, "2026-11-16T02:00:00Z")
        self.run_sweep()
        good = self.current_json()
        self.assertEqual(current_problems(good, [A1, A2], NOW), [])
        for label, mutate, needle in (
                ("count mismatch", lambda d: d.update(count=99), "count 99"),
                ("open state", lambda d: d["answers"][0].update(state="open"), "disallowed state"),
                ("fresh timestamp", lambda d: d["answers"][0].update(answered_at_utc=FRESH), "undo window"),
                ("stale timestamp", lambda d: d["answers"][0].update(answered_at_utc="2026-10-01T00:00:00Z"), "older than 14"),
                ("missing suppress_until", lambda d: d["answers"][1].update(suppress_until_date=None), "suppress_until_date"),
                ("extra suppress_until on done", lambda d: d["answers"][0].update(suppress_until_date="2026-11-18"), "non-not_yet"),
                ("incomplete source_debrief", lambda d: d["answers"][0]["source_debrief"].pop("label"), "source_debrief")):
            copy = json.loads(json.dumps(good))
            mutate(copy)
            self.assertIn(needle, " | ".join(current_problems(copy, [A1, A2], NOW)), label)

    def test_neutralising_settle_or_window_leaks_into_current_and_turns_guard_red(self):
        add_answer(self.answers, A1, "done", None, FRESH)
        add_answer(self.answers, A2, "done", None, "2026-11-01T00:00:00Z")
        self.run_sweep()
        self.assertEqual(current_problems(self.current_json(), [], NOW), [])
        orig_settle, orig_window = ath.SETTLE, ath.CURRENT_WINDOW
        ath.SETTLE = timedelta(0)
        ath.CURRENT_WINDOW = timedelta(days=30)
        try:
            self.run_sweep()
        finally:
            ath.SETTLE, ath.CURRENT_WINDOW = orig_settle, orig_window
        found = " | ".join(current_problems(self.current_json(), [A1, A2], NOW))
        self.assertIn("undo window", found)
        self.assertIn("older than 14", found)


class Cli(unittest.TestCase):
    def run_main(self, *argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        old = dict(os.environ)
        os.environ.update(env or {})
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = ath.main(list(argv))
        finally:
            os.environ.clear(); os.environ.update(old)
        return rc, out.getvalue() + err.getvalue()

    def test_a_refused_url_or_bank_exits_2_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            for argv in (["--url", "http://192.0.2.41:8889"], ["--bank", "personal"], ["--bank", "shared"], ["--url", "https://127.0.0.1:8889"]):
                rc, out = self.run_main(*argv, "--ledger", str(Path(d) / "l.db"))
                self.assertEqual(rc, ath.EXIT_ARGS, argv)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_the_default_is_the_personal_agents_bank_on_the_local_hindsight(self):
        self.assertEqual((ath.DEFAULT_URL, ath.DEFAULT_BANK), ("http://127.0.0.1:8889", "obsidian"))

    def test_a_second_pass_while_one_runs_leaves_it_to_finish(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            held = open(Path(d) / ath.LOCK_NAME, "w")
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc, out = self.run_main("--bank", "lifeos-verify-20261115-abc123", "--ledger", str(Path(d) / "l.db"))
            held.close()
        self.assertEqual(rc, 0)
        self.assertIn("another pass is running", out)


# ---- the wire ------------------------------------------------------------------------------------------
class Wire(unittest.TestCase):
    seen: list = []

    @classmethod
    def setUpClass(cls):
        outer = cls

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=None):
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.seen.append(("GET", self.path, None))
                if self.path == "/health":
                    return self._send(200, {"status": "healthy"})
                if "/operations/" in self.path:
                    return self._send(404) if self.path.endswith("gone") else self._send(200, {"status": "completed"})
                self._send(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append(("POST", self.path, body))
                if "/err" in self.path:
                    return self._send(500, {"detail": "SENTINEL-ERR"})
                if "/redir" in self.path:
                    self.send_response(302); self.send_header("Location", "http://8.8.8.8/x"); self.end_headers()
                    return
                self._send(200, {"success": True, "bank_id": "b", "items_count": 1, "async": True, "operation_id": body.get("operation_id")})

            def do_DELETE(self):
                outer.seen.append(("DELETE", self.path, None))
                self._send(404 if self.path.endswith("missing") else 200, {"success": True})

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def hs(self, bank="lifeos-verify-20261115-abc123"):
        return ath.Hindsight(f"http://127.0.0.1:{self.port}", bank)

    def test_the_requests_are_the_ones_that_were_proved_on_a_scratch_bank(self):
        Wire.seen.clear()
        h = self.hs()
        item = ath.build_item(A1, Words.CTX, {"state": "done", "note": None, "at": SETTLED}, "X")
        op = ath.operation_id(h.bank, A1, 1, 0)
        self.assertEqual(h.retain(item, op), op)
        self.assertTrue(h.healthy())
        self.assertEqual(h.operation(op), "completed")
        self.assertEqual(h.operation("gone"), "unknown")
        self.assertTrue(h.retract("lifeos-ask-" + A1))
        self.assertFalse(h.retract("missing"))
        self.assertEqual(wire_problems(Wire.seen, h.bank, item, op), [])
        self.assertEqual([s[0] for s in Wire.seen], ["POST", "GET", "GET", "GET", "DELETE", "DELETE"])

    def test_an_error_body_is_not_echoed_and_a_redirect_is_not_followed(self):
        h = ath.Hindsight(f"http://127.0.0.1:{self.port}", "lifeos-verify-20261115-abc123")
        h.bank = "lifeos-verify-20261115-abc123"
        n = len(Wire.seen)
        orig = h._call

        def to(path_extra):
            return lambda m, p, b=None, timeout=30: orig(m, p.replace("/memories", path_extra), b, timeout)
        h._call = to("/memories/err")
        with self.assertRaises(ath.HindsightError) as cm:
            h.retain({"content": "x"}, "op")
        self.assertIn("HTTP 500", cm.exception.reason)
        self.assertNotIn("SENTINEL", cm.exception.reason)
        h._call = to("/memories/redir")
        with self.assertRaises(ath.HindsightError) as cm:
            h.retain({"content": "x"}, "op")
        self.assertIn("HTTP 302", cm.exception.reason)
        self.assertEqual(len(Wire.seen) - n, 2, "a redirect was followed")

    def test_an_unreachable_hindsight_is_unhealthy_and_raises_a_category(self):
        dead = ath.Hindsight("http://127.0.0.1:9", "lifeos-verify-20261115-abc123")
        self.assertFalse(dead.healthy())
        with self.assertRaises(ath.HindsightError) as cm:
            dead.retract("x")
        self.assertIn("could not be reached", cm.exception.reason)


def wire_problems(seen, bank, item, op) -> list[str]:
    """What is wrong with the requests made: path, async, operation id, replace mode, tags, bank in the path."""
    bad = []
    posts = [s for s in seen if s[0] == "POST"]
    if not posts:
        return ["no POST was made"]
    _, path, body = posts[-1]
    if path != f"/v1/default/banks/{bank}/memories":
        bad.append(f"retain went to {path}")
    if body.get("async") is not True or body.get("operation_id") != op:
        bad.append("the retain is not async with the deterministic operation id")
    it = (body.get("items") or [{}])[0]
    if it.get("update_mode") != "replace" or it.get("document_id") != item["document_id"] or it.get("tags") != ath.TAGS:
        bad.append("the item is not a replace of the ask's own document with the two tags")
    deletes = [s for s in seen if s[0] == "DELETE"]
    if deletes and not all(s[1].startswith(f"/v1/default/banks/{bank}/documents/") for s in deletes):
        bad.append("a delete outside the bank's documents")
    if any(s[1].startswith("/v1/default/banks/") and not s[1].startswith(f"/v1/default/banks/{bank}/") for s in seen):
        bad.append("a request for a bank other than the one given")
    return bad


class Plants(World):
    """Rule 10: each guard is shown able to fail."""

    def test_ledger_problems_sees_a_double_send_and_a_missing_operation(self):
        self.assertEqual(ledger_problems([(A1, 1, "retain", "done", "completed", "op")], None), [])
        found = " | ".join(ledger_problems([(A1, 1, "retain", "done", "accepted", "op"), (A1, 1, "retain", "done", "accepted", "op2"),
                                            (A2, 1, "retain", "done", "accepted", None), (A2, 2, "retract", "open", "completed", "op")], None))
        for needle in ("sent twice", "no operation id", "retract with an operation id"):
            self.assertIn(needle, found)

    def test_wire_problems_sees_each_defect(self):
        item = ath.build_item(A1, Words.CTX, {"state": "done", "note": None, "at": SETTLED}, "X")
        good = [("POST", "/v1/default/banks/b/memories", {"async": True, "operation_id": "op", "items": [item]})]
        self.assertEqual(wire_problems(good, "b", item, "op"), [])
        bad_item = dict(item, update_mode="append")
        for label, seen, needle in (
                ("wrong bank", [("POST", "/v1/default/banks/personal/memories", good[0][2])], "went to"),
                ("sync retain", [("POST", good[0][1], {**good[0][2], "async": False})], "async"),
                ("append mode", [("POST", good[0][1], {**good[0][2], "items": [bad_item]})], "replace"),
                ("lost tags", [("POST", good[0][1], {**good[0][2], "items": [dict(item, tags=[])]})], "tags"),
                ("a delete elsewhere", good + [("DELETE", "/v1/default/banks/b/memories", None)], "outside"),
                ("another bank touched", good + [("GET", "/v1/default/banks/shared/documents", None)], "other than"),
                ("no post", [], "no POST")):
            self.assertIn(needle, " ".join(wire_problems(seen, "b", item, "op")), label)

    def test_a_sweep_that_forgot_the_settle_window_would_send_a_fresh_answer(self):
        """Neutralise SETTLE and the fresh answer goes: so the window is doing the work."""
        add_answer(self.answers, A1, "done", None, FRESH)
        self.run_sweep()
        self.assertEqual(self.hs.verbs("retain"), [])
        original = ath.SETTLE
        ath.SETTLE = timedelta(0)
        try:
            self.run_sweep()
        finally:
            ath.SETTLE = original
        self.assertEqual(len(self.hs.verbs("retain")), 1)

    def test_a_sweep_without_the_health_probe_would_try_during_an_outage(self):
        add_answer(self.answers, A1, "done", None, SETTLED)
        self.hs.down = True
        self.hs.healthy = lambda: True                                       # the probe is neutralised
        rc = self.run_sweep()
        self.assertEqual(len(self.hs.verbs("retain")), 1, "without the probe the request is attempted")
        self.assertEqual(rc, ath.EXIT_HINDSIGHT)
        self.assertEqual(self.rows(), [], "and even then a failed send is not recorded")

    def test_the_scratch_guard_refuses_a_real_bank(self):
        for bad in ("obsidian", "personal", "shared", "lifeos-verify-", "lifeos-verify-2026"):
            with self.assertRaises(AssertionError, msg=bad):
                scratch_guard(bad)
        scratch_guard("lifeos-verify-20261115-abc123")


# ---- end to end on a scratch bank ----------------------------------------------------------------------------
SCRATCH = re.compile(r"^lifeos-verify-\d{8}-[a-z0-9]{6}$")


def scratch_guard(bank: str) -> str:
    """The E2E may create and delete ONLY this: never obsidian, personal or shared."""
    assert SCRATCH.fullmatch(bank), "refusing to touch a bank that is not a scratch bank"
    return bank


@unittest.skipUnless(os.environ.get("LIFEOS_E2E_HINDSIGHT") == "1", "SKIP: LIFEOS_E2E_HINDSIGHT=1 runs the scratch-bank end to end")
class EndToEnd(unittest.TestCase):
    """retain -> recall finds it -> change the answer -> recall finds only the new one -> clear -> recall finds none.
    The real Hindsight (127.0.0.1:8889), a scratch bank created and deleted here, a real extraction (local model)."""
    MARKER = "Zorblax"

    def call(self, method, path, body=None, timeout=300):
        import urllib.request, urllib.error
        req = urllib.request.Request(ath.DEFAULT_URL + f"/v1/default/banks/{self.bank}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, None

    def setUp(self):
        self.bank = scratch_guard(f"lifeos-verify-{date.today():%Y%m%d}-{secrets.token_hex(3)}")
        self.assertEqual(self.call("PUT", "", {})[0], 200)
        self.addCleanup(self.drop_bank)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.answers = make_answers(root / "answers.db", [])
        self.lifeos = make_lifeos(root / "lifeos.db", [(A1, f"Renew the {self.MARKER} library card.", f"Worth renewing the {self.MARKER} library card?")])
        self.ledger, self.status = root / "answers_sent.db", root / ath.STATUS_NAME
        self.hs = ath.Hindsight(ath.DEFAULT_URL, self.bank)
        self.log: list = []

    def drop_bank(self):
        scratch_guard(self.bank)
        self.call("DELETE", "")
        self.gone = self.call("GET", "/documents")[0]

    def sweep(self):
        return ath.sweep(self.answers, self.lifeos, self.ledger, self.status, self.hs, name="the owner", now=utc_after(), log=self.log.append)

    def finish_ops(self):
        con = sqlite3.connect(self.ledger)
        ops = [r[0] for r in con.execute("SELECT operation_id FROM sent WHERE status = 'accepted'")]
        con.close()
        for op in ops:
            t = time.time()
            while self.hs.operation(op) not in ("completed", "failed") and time.time() - t < 240:
                time.sleep(2)
        return ops

    def recall(self):
        s, b = self.call("POST", "/memories/recall", {"query": f"{self.MARKER} library card", "tags": ["lifeos-answer"], "max_tokens": 800})
        self.assertEqual(s, 200)
        return [json.dumps(r) for r in b["results"]]

    def docs(self):
        s, b = self.call("GET", "/documents")
        items = b.get("items", []) if isinstance(b, dict) else []
        return [d["id"] for d in items]

    def test_retain_recall_replace_retract(self):
        stamp = lambda mins: (datetime.now(timezone.utc) - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")   # noqa: E731
        doc = "lifeos-ask-" + A1
        # 1. retain
        add_answer(self.answers, A1, "done", None, stamp(30))
        self.assertEqual(self.sweep(), 0)
        ops = self.finish_ops()
        self.assertEqual(self.sweep(), 0)
        found = self.recall()
        print(f"\n  E2E bank {self.bank}: retain -> operation {ops[0]} completed; documents {self.docs()}; recall results {len(found)} "
              f"mentioning the marker {sum(self.MARKER in f for f in found)}")
        self.assertEqual(self.docs(), [doc])
        self.assertTrue(any(self.MARKER in f and " done" in f for f in found), "recall finds the answer")
        # 2. change it: replaced, one current fact
        add_answer(self.answers, A1, "not_yet", None, stamp(20))
        self.assertEqual(self.sweep(), 0)
        ops2 = self.finish_ops()
        self.assertEqual(self.sweep(), 0)
        found = self.recall()
        new = [f for f in found if self.MARKER in f]
        print(f"  E2E replace -> operation {ops2[0]} completed; documents {self.docs()}; recall results {len(found)}; "
              f"say 'not done yet' {sum('not done yet' in f for f in new)}; still say 'is done.' {sum('is done.' in f for f in new)}")
        self.assertEqual(self.docs(), [doc], "one document for the ask after the change")
        self.assertTrue(any("not done yet" in f for f in new))
        self.assertFalse(any("is done." in f for f in new), "the old answer is gone")
        # 3. clear it: retracted
        add_answer(self.answers, A1, "open", None, stamp(11))
        self.assertEqual(self.sweep(), 0)
        found = self.recall()
        print(f"  E2E retract -> documents {self.docs()}; recall results mentioning the marker {sum(self.MARKER in f for f in found)}")
        self.assertEqual(self.docs(), [])
        self.assertFalse(any(self.MARKER in f for f in found))
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(len([r for r in sqlite3.connect(self.ledger).execute("SELECT 1 FROM sent")]), 3, "one ledger row per send, none repeated")

    def tearDown(self):
        pass


def utc_after():
    return datetime.now(timezone.utc)


if __name__ == "__main__":
    unittest.main(verbosity=1)
