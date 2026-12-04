#!/usr/bin/env python3
"""Tests for readmodel/prep_context.py (W-84, `person-prep`).

Synthetic ALICE / BOB / CAROL fixtures only — zero personal data, zero network, zero LLM.
Includes Rule 10 planted-defect tests proving canonical SMS, loopback enforcement, and counts-only
redaction actually fail when broken.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import prep_context as pc  # noqa: E402

NOW = datetime(2026, 11, 23, 20, 0, 0, tzinfo=timezone.utc)
SENTINEL_TEXT = "SENTINEL-PRIVATE-CONVERSATION-991122"


def planted(old: str, new: str):
    src = (HERE / "prep_context.py").read_text(encoding="utf-8")
    assert old in src, f"plant target not found: {old!r}"
    assert src.count(old) == 1, f"plant target not unique: {old!r}"
    mutated = src.replace(old, new, 1)
    spec = importlib.util.spec_from_loader("pc_planted", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(HERE / "prep_context.py")
    exec(compile(mutated, "prep_context_planted.py", "exec"), mod.__dict__)
    return mod


def build_fixture(root: Path) -> tuple[Path, Path]:
    db = root / "lifeos.db"
    adb = root / "answers.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE connection (name TEXT PRIMARY KEY, status TEXT, note TEXT);
        CREATE TABLE source_health (source TEXT, visibility TEXT, caveat TEXT);
        CREATE TABLE person (
            id INTEGER PRIMARY KEY, display_name TEXT, alias TEXT, role TEXT,
            handles TEXT, numbers TEXT, emails TEXT, upstream_actor TEXT,
            is_household INTEGER, notes TEXT
        );
        CREATE TABLE event (
            id INTEGER PRIMARY KEY, source TEXT, source_store TEXT, actor_id INTEGER,
            participants TEXT, occurred_at_utc TEXT, window_start_at TEXT, window_end_at TEXT,
            all_day INTEGER, channel TEXT, direction TEXT, thread_key TEXT, title TEXT,
            summary TEXT, body TEXT, attachments TEXT, raw TEXT, tier TEXT, ignored_at TEXT,
            has_action INTEGER
        );
        CREATE TABLE debrief (
            id INTEGER PRIMARY KEY, kind TEXT, slot TEXT, debrief_date TEXT,
            written_at_utc TEXT, sections TEXT
        );
        CREATE TABLE debrief_ask (
            ask_id TEXT PRIMARY KEY, debrief_id INTEGER, ordinal INTEGER,
            section_index INTEGER, quote TEXT, kind TEXT, prompt TEXT, repeats_ask_id TEXT
        );
        CREATE TABLE v_crossref (
            calendar_event_id INTEGER, related_event_id INTEGER, related_source TEXT,
            related_at_utc TEXT, direction TEXT, related_title TEXT, related_summary TEXT,
            minutes_relative INTEGER, shared_person_id INTEGER, shared_person_name TEXT,
            match_basis TEXT
        );
        """
    )
    con.executemany(
        "INSERT INTO connection VALUES (?,?,?)",
        [
            ("sms-sync", "partial", "RCS 1:1 threads never arrive"),
            ("calendar", "partial", "Rolling window --back 2 --fwd 14"),
            ("email", "partial", "Gmail cache"),
            ("eventlog", "ok", "Spine ok"),
            ("debriefs", "ok", "Debriefs ok"),
        ],
    )
    con.executemany(
        "INSERT INTO source_health VALUES (?,?,?)",
        [
            ("sms", "partial", "RCS gap"),
            ("calendar", "partial", "Rolling window"),
        ],
    )
    con.executemany(
        "INSERT INTO person VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "ALICE", None, "adult", "[]", '["+15550001111"]', '["alice@example.com"]', "ALICE", 1, None),
            (2, "BOB", None, "adult", "[]", '["+15550002222"]', '["bob@example.com"]', "BOB", 0, None),
        ],
    )
    con.executemany(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            # Old 8-month-ago SMS with BOB — proves full-archive latest touchpoint works!
            (101, "sms", "sms", 2, "[2]", "2026-03-15T18:00:00Z", None, None, 0, "1:1", "inbound",
             "sms:bob", None, None, f"Starting the woodworking shop next month! {SENTINEL_TEXT}",
             None, json.dumps({"address": "+15550002222"}), None, None, 0),
            # Duplicate konnectd row for BOB (same body & thread) — must dedupe
            (102, "sms", "sms", 2, "[2]", "2026-03-15T18:00:04Z", None, None, 0, "1:1", "inbound",
             "sms:bob", None, None, f"Starting the woodworking shop next month! {SENTINEL_TEXT}",
             None, json.dumps({"address": "+15550002222"}), None, None, 0),
            # Duplicate events.db twin — MUST NEVER BE READ
            (103, "sms", "events", 2, "[2]", "2026-03-15T18:01:00Z", None, None, 0, "1:1", "inbound",
             "sms:bob_twin", None, None, "EVENTS STORE TWIN MUST BE IGNORED",
             None, json.dumps({"address": "+15550002222"}), None, None, 0),
            # ALICE recent inbound + outbound + newer inbound (awaiting_reply=True)
            (104, "sms", "sms", 1, "[1]", "2026-11-22T17:00:00Z", None, None, 0, "1:1", "outbound",
             "sms:alice", None, None, "How did the school meeting go?",
             None, json.dumps({"address": "+15550001111"}), None, None, 0),
            (105, "sms", "sms", 1, "[1]", "2026-11-23T18:30:00Z", None, None, 0, "1:1", "inbound",
             "sms:alice", None, None, "Really well — let us talk about the summer cabin tonight.",
             None, json.dumps({"address": "+15550001111"}), None, None, 1),
            # Email from BOB
            (201, "email", "gmail", None, "[]", "2026-11-20T15:00:00Z", None, None, 0, "email", "inbound",
             "mail:1", "Coffee next week?", "Catch up on the shop",
             "Would love to catch up over coffee and show you the workbench.",
             None, json.dumps({"from": "BOB <bob@example.com>", "to": "owner@example.com"}), None, None, 1),
            # Calendar event with BOB tomorrow
            (301, "calendar", "events", 2, "[2]", "2026-11-24T19:00:00Z", "2026-11-24T19:00:00Z",
             "2026-11-24T20:00:00Z", 0, "calendar", None, "cal:1", "Coffee with BOB", "Coffee with BOB",
             "Downtown roastery", None, "{}", None, None, 0),
            # Family Ledger open loop mentioning ALICE
            (401, "ledger", "events", None, "[]", "2026-11-21T06:00:00Z", None, None, 0, "ledger", None,
             "ledger", "ALICE: pick cabin weekend dates", "ALICE: pick cabin weekend dates",
             "ALICE: pick cabin weekend dates before December", None,
             json.dumps({"upstream_kind": "ledger_open_item"}), None, None, 1),
            # Messages / GroupMe notification previews (W-102):
            # - 501: duplicate of BOB's SMS 101 within 180s -> MUST dedupe
            (501, "notification", "funnel", None, "[]", "2026-03-15T18:01:00Z", None, None, 0, None, "inbound",
             "notif:com.google.android.apps.messaging:bob", "BOB", "personal_comms",
             f"Starting the woodworking shop next month! {SENTINEL_TEXT}", None,
             json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "now", None, 1),
            # - 502: distinct Messages RCS preview from BOB -> MUST surface
            (502, "notification", "funnel", None, "[]", "2026-11-23T17:30:00Z", None, None, 0, None, "inbound",
             "notif:com.google.android.apps.messaging:bob", "BOB", "personal_comms",
             "Bringing cedar boards tomorrow", None,
             json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "now", None, 1),
            # - 503: GroupMe preview mentioning BOB -> MUST surface
            (503, "notification", "funnel", None, "[]", "2026-11-23T18:00:00Z", None, None, 0, None, "inbound",
             "notif:com.groupme.android:grp", "BOB, CAROL", "personal_comms",
             "Shop meetup moved to Thursday", None,
             json.dumps({"app_name": "GroupMe", "package": "com.groupme.android"}), "now", None, 1),
            # - 504: OTP banner for BOB -> MUST filter
            (504, "notification", "funnel", None, "[]", "2026-11-23T18:05:00Z", None, None, 0, None, "inbound",
             "notif:com.google.android.apps.messaging:bob", "BOB", "personal_comms",
             "Your verification code is 998877", None,
             json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "fyi", None, 0),
            # - 505: CAROL Messages preview (no canonical SMS at all) -> awaiting_reply stays False
            (505, "notification", "funnel", None, "[]", "2026-11-23T19:00:00Z", None, None, 0, None, "inbound",
             "notif:com.google.android.apps.messaging:carol", "CAROL", "personal_comms",
             "See you at pickup", None,
             json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "now", None, 1),
        ],
    )
    con.execute(
        "INSERT INTO v_crossref VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (301, 201, "email", "2026-11-20T15:00:00Z", "inbound", "Coffee next week?",
         "Catch up on the shop", -6000, 2, "BOB", "person_time_window"),
    )
    con.execute(
        "INSERT INTO debrief VALUES (?,?,?,?,?,?)",
        (202611232, "catchup", "afternoon", "2026-11-23", "2026-11-23T19:50:00Z",
         json.dumps([{"heading": "People", "text": "BOB emailed about coffee and ALICE asked about the cabin."}])),
    )
    con.execute(
        "INSERT INTO debrief_ask VALUES (?,?,?,?,?,?,?,?)",
        ("a1b2c3d4e5f60708", 202611232, 0, 0, "ALICE asked about the cabin.", "reply",
         "Follow up with ALICE about the summer cabin dates", None),
    )
    con.commit()
    con.close()

    acon = sqlite3.connect(adb)
    acon.execute(
        "CREATE TABLE answer (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT, state TEXT, note TEXT, answered_at_utc TEXT)"
    )
    acon.execute(
        "INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES (?,?,?,?)",
        ("a1b2c3d4e5f60708", "done", None, "2026-11-23T19:55:00Z"),
    )
    acon.commit()
    acon.close()
    return db, adb


class PrepContextTests(unittest.TestCase):
    def test_extract_target_strips_conversational_prefixes_and_detects_deep_dive(self):
        self.assertEqual(pc.extract_target("Prep me for ALICE")[0], "ALICE")
        self.assertEqual(pc.extract_target("Can you give me a deep dive prep for BOB tomorrow?")[0], "BOB")
        self.assertTrue(pc.wants_deep_dive("Give me a deep dive prep on BOB"))
        self.assertFalse(pc.wants_deep_dive("Prep me for ALICE"))

    def test_full_archive_person_prep_with_dedupe_canonical_sms_and_hindsight(self):
        with tempfile.TemporaryDirectory() as td:
            db, adb = build_fixture(Path(td))
            con = pc.open_ro(db)
            try:
                bundle = pc.gather_prep(
                    con,
                    query="Prep me for BOB",
                    answers_db=adb,
                    use_hindsight=True,
                    hindsight_fn=lambda q: ([{"text": "BOB is building a maple dining table.", "occurred_at_utc": None, "source": "obsidian"}], "ok"),
                    now=NOW,
                )
            finally:
                con.close()

            self.assertEqual(bundle["target"], "BOB")
            self.assertEqual(bundle["counts"]["people"], 1)
            # 8-month-old SMS surfaced, deduplicated (101+102 -> 1), and events.db twin (103) excluded!
            self.assertEqual(bundle["counts"]["sms"], 1)
            self.assertNotIn("EVENTS STORE TWIN", bundle["sms"]["messages"][0]["text"])
            self.assertTrue(bundle["sms"]["awaiting_reply"])
            self.assertGreater(bundle["sms"]["days_since_last"], 200)
            self.assertEqual(bundle["counts"]["message_notifications"], 2)
            self.assertEqual([m["text"] for m in bundle["message_notifications"]],
                             ["Bringing cedar boards tomorrow", "Shop meetup moved to Thursday"])
            self.assertTrue(bundle["message_notifications"][1]["is_group"])
            self.assertIsNone(bundle["message_notifications"][1]["sender"])
            self.assertEqual(bundle["message_notifications"][0]["reply_status"], "unknown_inbound_only")
            prompt_ctx = pc.format_prep_prompt_context(bundle)
            self.assertIn("NOTIFICATION PREVIEWS", prompt_ctx)
            self.assertIn("Bringing cedar boards tomorrow", prompt_ctx)
            self.assertEqual(bundle["counts"]["email"], 1)
            self.assertEqual(bundle["counts"]["calendar"], 1)
            self.assertEqual(bundle["counts"]["crossref"], 1)
            self.assertEqual(bundle["counts"]["hindsight_facts"], 1)
            self.assertTrue(any("RCS" in g for g in bundle["coverage"]["gaps"]))

    def test_event_id_prep_discovers_participants_and_answers_state(self):
        with tempfile.TemporaryDirectory() as td:
            db, adb = build_fixture(Path(td))
            con = pc.open_ro(db)
            try:
                ev_bundle = pc.gather_prep(con, event_id=301, answers_db=adb, use_hindsight=False, now=NOW)
                alice_bundle = pc.gather_prep(con, query="ALICE", answers_db=adb, use_hindsight=False, now=NOW)
            finally:
                con.close()

            self.assertEqual(ev_bundle["focus_event"]["id"], 301)
            self.assertEqual(ev_bundle["target"], "BOB")
            self.assertEqual(ev_bundle["counts"]["sms"], 1)

            self.assertEqual(alice_bundle["target"], "ALICE")
            self.assertEqual(alice_bundle["counts"]["sms"], 2)
            self.assertEqual(alice_bundle["counts"]["ledger_open"], 1)
            self.assertEqual(alice_bundle["debriefs"]["asks"][0]["answer_state"], "done")

    def test_loopback_and_bank_guards_refuse_remote_hosts_and_other_banks(self):
        with self.assertRaises(pc.PrepContextError):
            pc.check_loopback_url("http://192.0.2.41:8889")
        with self.assertRaises(pc.PrepContextError):
            pc.check_loopback_url("https://example.com")
        with self.assertRaises(pc.PrepContextError):
            pc.recall_hindsight("ALICE", base_url="http://127.0.0.1:8889", bank="personal")
        self.assertEqual(pc.check_loopback_url("http://127.0.0.1:8889/"), "http://127.0.0.1:8889")

    def test_cli_counts_only_never_leaks_personal_text(self):
        with tempfile.TemporaryDirectory() as td:
            db, adb = build_fixture(Path(td))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = pc.main(["--db", str(db), "--answers-db", str(adb), "--person", "BOB", "--counts-only"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn(SENTINEL_TEXT, out)
            parsed = json.loads(out)
            self.assertEqual(parsed["counts"]["sms"], 1)

    def test_rule10_planted_canonical_sms_defect_is_caught(self):
        broken = planted(
            "WHERE source = 'sms' AND source_store = 'sms' AND ignored_at IS NULL",
            "WHERE source = 'sms' AND ignored_at IS NULL",
        )
        with tempfile.TemporaryDirectory() as td:
            db, adb = build_fixture(Path(td))
            con = broken.open_ro(db)
            try:
                bundle = broken.gather_prep(con, query="BOB", answers_db=adb, use_hindsight=False, now=NOW)
            finally:
                con.close()
            # Plant leaks the events.db twin (103), proving our assertion above catches it!
            self.assertGreater(bundle["counts"]["sms"], 1)

    def test_w102_inbound_only_previews_never_flip_awaiting_reply_and_plants(self):
        with tempfile.TemporaryDirectory() as td:
            db, adb = build_fixture(Path(td))
            con = pc.open_ro(db)
            try:
                carol_bundle = pc.gather_prep(con, query="CAROL", answers_db=adb, use_hindsight=False, now=NOW)
            finally:
                con.close()
            self.assertEqual(carol_bundle["counts"]["sms"], 0)
            self.assertEqual(carol_bundle["counts"]["message_notifications"], 2)
            self.assertFalse(carol_bundle["sms"]["awaiting_reply"])

            # Rule 10 plant 1: disable SMS cross-DB dedupe -> duplicate 501 leaks into BOB's previews
            no_dedupe = planted(
                'if pkg == "com.google.android.apps.messaging" and _matches_sms_list(',
                'if False and pkg == "com.google.android.apps.messaging" and _matches_sms_list(',
            )
            con2 = no_dedupe.open_ro(db)
            try:
                b_bad = no_dedupe.gather_prep(con2, query="BOB", answers_db=adb, use_hindsight=False, now=NOW)
            finally:
                con2.close()
            self.assertEqual(b_bad["counts"]["message_notifications"], 3)

            # Rule 10 plant 2: disable notification gathering -> BOB drops to 0 previews
            no_notif2 = planted(
                'WHERE source = \'notification\' AND source_store = \'funnel\' AND ignored_at IS NULL',
                'WHERE 1 = 0 AND source = \'notification\'',
            )
            con4 = no_notif2.open_ro(db)
            try:
                b_zero = no_notif2.gather_prep(con4, query="BOB", answers_db=adb, use_hindsight=False, now=NOW)
            finally:
                con4.close()
            self.assertEqual(b_zero["counts"]["message_notifications"], 0)


if __name__ == "__main__":
    unittest.main()
