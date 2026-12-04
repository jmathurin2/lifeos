#!/usr/bin/env python3
"""Tests for readmodel/import_notifications.py (W-102, PRJ-30).

Synthetic ALICE / BOB / CAROL fixtures only — zero personal data, zero network.
Verifies full readmodel/schema.sql integration (CHECKs + v_inbox + v_needs_you) and
Rule 10 planted-defect tests.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA_SQL = (HERE / "schema.sql").read_text(encoding="utf-8")
sys.path.insert(0, str(HERE))
import import_notifications as inotif  # noqa: E402

FUNNEL_DDL = """
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    app_name TEXT,
    package TEXT,
    title TEXT,
    body TEXT,
    posted_at TEXT,
    received_at TEXT NOT NULL,
    actions_json TEXT,
    is_clearable INTEGER,
    is_silent INTEGER,
    device_id TEXT,
    source TEXT NOT NULL DEFAULT 'macrodroid',
    raw_json TEXT,
    tier TEXT,
    confidence REAL,
    decided_at TEXT,
    pushed INTEGER DEFAULT 0
);
"""

SENTINEL_SECRET = "SENTINEL-PRIVATE-TEXT-314159"


def planted(old: str, new: str):
    """Load a copy of import_notifications.py with one exact replacement (Rule 10)."""
    src = (HERE / "import_notifications.py").read_text(encoding="utf-8")
    assert old in src, f"plant target not found: {old!r}"
    assert src.count(old) == 1, f"plant target not unique: {old!r}"
    mutated = src.replace(old, new, 1)
    spec = importlib.util.spec_from_loader("inotif_planted", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(HERE / "import_notifications.py")
    sys.modules["inotif_planted"] = mod
    exec(compile(mutated, "import_notifications_planted.py", "exec"), mod.__dict__)
    return mod


def build_funnel_and_target(root: Path, rows: list[tuple], *, now_utc: datetime) -> tuple[Path, Path]:
    funnel = root / "funnel.db"
    fcon = sqlite3.connect(funnel)
    fcon.executescript(FUNNEL_DDL)
    for r in rows:
        fcon.execute(
            "INSERT INTO notifications (dedupe_key, app_name, package, title, body, posted_at, received_at) "
            "VALUES (?,?,?,?,?,?,?)",
            r,
        )
    fcon.commit()
    fcon.close()

    target = root / "lifeos.db"
    tcon = sqlite3.connect(target)
    try:
        tcon.executescript(SCHEMA_SQL)
        tcon.execute(
            "INSERT INTO meta (key, value) VALUES ('built_at', ?), ('schema_sha256', 'test')",
            (now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        tcon.commit()
    finally:
        tcon.close()
    return funnel, target


def run_import(mod, funnel: Path, target: Path, *, epoch_dt: datetime) -> str:
    buf = io.StringIO()
    old_argv = sys.argv
    old_now = mod.datetime
    old_time_fn = mod.time.time
    try:
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return epoch_dt if tz is None else epoch_dt.astimezone(tz)

        mod.datetime = FixedDatetime
        mod.time.time = lambda: epoch_dt.timestamp()
        sys.argv = ["import_notifications.py", "--funnel-db", str(funnel), "--db", str(target)]
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = mod.main(sys.argv[1:])
        assert rc == 0, f"import_notifications exited {rc}: {buf.getvalue()}"
    finally:
        mod.datetime = old_now
        mod.time.time = old_time_fn
        sys.argv = old_argv
    return buf.getvalue()


class ImportNotificationsTests(unittest.TestCase):
    # Daytime CST anchor: 2026-11-23 14:00 CST = 20:00Z (non-night hours!)
    NOW = datetime(2026, 11, 23, 20, 0, 0, tzinfo=timezone.utc)

    def _base_rows(self) -> list[tuple]:
        t_1h = (self.NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        t_2h = (self.NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        t_3h = (self.NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        t_47h = (self.NOW - timedelta(hours=47)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        t_72h = (self.NOW - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        return [
            # Daytime Messages from ALICE (1h old, and an older one from ALICE)
            ("d1", "Messages", "com.google.android.apps.messaging", "ALICE",
             f"Are we still on for today? {SENTINEL_SECRET}", t_1h, t_1h),
            ("d2", "Messages", "com.google.android.apps.messaging", "ALICE",
             "Earlier ping from Alice", t_3h, t_3h),
            # Daytime Messages from BOB (47h old -> still >= 0.70 inside 48h window)
            ("d3", "Messages", "com.google.android.apps.messaging", "BOB",
             "Can you bring the stroller?", t_47h, t_47h),
            # Daytime GroupMe from CAROL (2h old -> 'now')
            ("d4", "GroupMe", "com.groupme.android", "CAROL",
             "Practice moved to 5pm", t_2h, t_2h),
            # Group thread with order-normalized comma participants
            ("d5", "Messages", "com.google.android.apps.messaging", "ALICE, BOB",
             "Friday potluck thread", t_2h, t_2h),
            ("d6", "Messages", "com.google.android.apps.messaging", "BOB, ALICE",
             "Friday potluck reply", t_1h, t_1h),
            # Old Messages (72h old) -> decays below 0.70 to 'today', has_action=0
            ("d7", "Messages", "com.google.android.apps.messaging", "CAROL",
             "Three days ago text", t_72h, t_72h),
            # Non-human Messages banners -> MUST be demoted to has_action=0, tier='fyi'
            ("n1", "Messages", "com.google.android.apps.messaging", "ALICE",
             f"Your verification code is 482910 {SENTINEL_SECRET}", t_1h, t_1h),
            ("n2", "Messages", "com.google.android.apps.messaging", "73373",
             "Account update available", t_1h, t_1h),
            ("n3", "Messages", "com.google.android.apps.messaging", "BOB",
             "BofA: Payment of $45 posted on card", t_1h, t_1h),
            ("n4", "Messages", "com.google.android.apps.messaging", "ALICE",
             "Loved an image", t_1h, t_1h),
            # Non-messaging Ring baseline (daytime -> today, has_action=0)
            ("r1", "Ring", "com.ringapp", "Front Door",
             "Motion detected", t_1h, t_1h),
        ]

    def test_daytime_messaging_scoring_thread_keys_and_otp_demotion(self):
        with tempfile.TemporaryDirectory() as td:
            funnel, target = build_funnel_and_target(Path(td), self._base_rows(), now_utc=self.NOW)
            out = run_import(inotif, funnel, target, epoch_dt=self.NOW)
            self.assertNotIn(SENTINEL_SECRET, out)

            con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = {
                r["dedupe_key"]: dict(r)
                for r in con.execute(
                    "SELECT dedupe_key, thread_key, attention_score, attention_band, tier, has_action, raw "
                    "FROM event WHERE source='notification'"
                ).fetchall()
            }
            top_rows = con.execute(
                "SELECT event_id, title, thread_key, source, section FROM v_needs_you WHERE section='top'"
            ).fetchall()
            all_actionable_keys = {
                r[0] for r in con.execute("SELECT dedupe_key FROM event WHERE has_action=1").fetchall()
            }
            con.close()

            # Daytime Messages & GroupMe reach tier='now' and has_action=1 across 48h
            for k in ("d1", "d2", "d3", "d4", "d5", "d6"):
                self.assertEqual(rows[k]["tier"], "now", f"{k} expected tier=now: {rows[k]}")
                self.assertEqual(rows[k]["attention_band"], "now")
                self.assertEqual(rows[k]["has_action"], 1)
                self.assertGreaterEqual(rows[k]["attention_score"], 0.70)

            # 72h old decays cleanly out of 'now'
            self.assertEqual(rows["d7"]["tier"], "today")
            self.assertEqual(rows["d7"]["has_action"], 0)

            # Per-conversation thread_keys: distinct senders differ, contain no PII, order-normalized for groups
            self.assertTrue(rows["d1"]["thread_key"].startswith("notif:com.google.android.apps.messaging:"))
            self.assertNotIn("ALICE", rows["d1"]["thread_key"])
            self.assertNotIn("alice", rows["d1"]["thread_key"])
            self.assertEqual(rows["d1"]["thread_key"], rows["d2"]["thread_key"])
            self.assertNotEqual(rows["d1"]["thread_key"], rows["d3"]["thread_key"])
            self.assertEqual(rows["d5"]["thread_key"], rows["d6"]["thread_key"])
            self.assertTrue(rows["d4"]["thread_key"].startswith("notif:com.groupme.android:"))

            # Both ALICE (d1), BOB (d3), CAROL GroupMe (d4), and group thread (d6) surface in v_needs_you top
            top_titles = {r["title"] for r in top_rows}
            self.assertIn("ALICE", top_titles)
            self.assertIn("BOB", top_titles)
            self.assertIn("CAROL", top_titles)
            # Only one row per conversation (d2 collapsed under d1, d5 collapsed under d6)
            self.assertEqual(len([r for r in top_rows if r["title"] == "ALICE"]), 1)

            # OTP / shortcode / automated / reaction demoted cleanly with recorded reason & zero text
            expected_reasons = {"n1": "otp", "n2": "shortcode", "n3": "automated", "n4": "reaction"}
            for k, reason in expected_reasons.items():
                self.assertEqual(rows[k]["has_action"], 0, f"{k} leaked into has_action=1")
                self.assertEqual(rows[k]["tier"], "fyi")
                self.assertEqual(rows[k]["attention_band"], "fyi")
                self.assertNotIn(k, all_actionable_keys)
                sf = json.loads(rows[k]["raw"])["score_factors"]
                self.assertEqual(sf["action_demoted_reason"], reason)
                self.assertNotIn(SENTINEL_SECRET, rows[k]["raw"])

            # Empty title falls back to package-level thread_key
            tk_empty, scope_empty = inotif.notification_thread_key("com.google.android.apps.messaging", "   ")
            self.assertEqual((tk_empty, scope_empty), ("notif:com.google.android.apps.messaging", "package"))

    def test_rule10_plants_catch_broken_base_thread_key_and_demotion(self):
        # Plant 1: revert BASE_DIRECT_MESSAGING to 0.70 -> daytime Messages drops out of tier='now'
        m_base = planted("BASE_DIRECT_MESSAGING = 0.76", "BASE_DIRECT_MESSAGING = 0.70")
        with tempfile.TemporaryDirectory() as td:
            f1, t1 = build_funnel_and_target(Path(td), self._base_rows(), now_utc=self.NOW)
            run_import(m_base, f1, t1, epoch_dt=self.NOW)
            con = sqlite3.connect(f"file:{t1}?mode=ro", uri=True)
            tier_d1 = con.execute("SELECT tier FROM event WHERE dedupe_key='d1'").fetchone()[0]
            con.close()
            self.assertNotEqual(tier_d1, "now")

        # Plant 2: collapse thread_key back to per-package -> BOB disappears from v_needs_you top
        m_tk = planted("if package in DIRECT_MESSAGING_PACKAGES:\n        norm =", "if False and package in DIRECT_MESSAGING_PACKAGES:\n        norm =")
        with tempfile.TemporaryDirectory() as td:
            f2, t2 = build_funnel_and_target(Path(td), self._base_rows(), now_utc=self.NOW)
            run_import(m_tk, f2, t2, epoch_dt=self.NOW)
            con = sqlite3.connect(f"file:{t2}?mode=ro", uri=True)
            msg_in_top = con.execute(
                "SELECT COUNT(*) FROM v_needs_you WHERE section='top' AND thread_key='notif:com.google.android.apps.messaging'"
            ).fetchone()[0]
            con.close()
            self.assertEqual(msg_in_top, 1)  # ALICE and BOB collapsed into one slot!

        # Plant 3: disable OTP/noise demotion -> n1/n2 leak into has_action=1 and v_needs_you
        m_demote = planted("demote_reason = messaging_action_demote_reason(package, title, body)", "demote_reason = None")
        with tempfile.TemporaryDirectory() as td:
            f3, t3 = build_funnel_and_target(Path(td), self._base_rows(), now_utc=self.NOW)
            run_import(m_demote, f3, t3, epoch_dt=self.NOW)
            con = sqlite3.connect(f"file:{t3}?mode=ro", uri=True)
            otp_ha = con.execute("SELECT has_action FROM event WHERE dedupe_key='n1'").fetchone()[0]
            con.close()
            self.assertEqual(otp_ha, 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
