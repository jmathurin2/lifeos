"""Tests for the pure parts of import_events.py. Synthetic rows only (ALICE/BOB); no
database, no upstream store.   python3 readmodel/test_import_events.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_events as ie  # noqa: E402

# W-33 end-to-end test: the importers are run as the build runs them (separate processes), from
# the directory in LIFEOS_RM_DIR if set — that is how the test is shown able to fail: point it at
# a checkout of the code from before W-33 (see the docstring of StableIds).
RM_DIR = Path(os.environ.get("LIFEOS_RM_DIR", Path(__file__).resolve().parent))

T1, T2, T3 = "2026-01-01 08:00:00", "2026-01-01 10:00:00", "2026-01-01 12:00:00"


def row(i, found_at, kind, summary, event_ids=None, severity="medium"):
    return dict(id=i, found_at=found_at, kind=kind, severity=severity, summary=summary,
                event_ids=event_ids, resolved_by=None)


class CollapseConflicts(unittest.TestCase):
    """The detector appends a row for everything still true on every run. The read model
    keeps one row per SUBJECT, and only for subjects the latest run still raises."""

    def test_re_raises_of_one_subject_become_one_row_carrying_the_latest_raise(self):
        rows = [row(1, T1, "commitment_due_passed", "due", "7"),
                row(2, T2, "commitment_due_passed", "due", "7"),
                row(3, T3, "commitment_due_passed", "due, still", "7")]
        subjects, stats = ie.collapse_conflicts(rows)
        self.assertEqual(stats["upstream_rows"], 3)
        self.assertEqual(len(subjects), 1, subjects)
        s = subjects[0]
        self.assertEqual((s["id"], s["found_at"], s["summary"]), (3, T3, "due, still"),
                         "the row must be the LATEST raise, whole")
        self.assertEqual(s["first_found_at"], T1, "open-since must be the FIRST raise")
        self.assertEqual(s["raises"], 3)

    def test_the_old_key_would_have_kept_every_re_raise(self):
        """The guard shown able to fail (AGENTS rule 10): the pre-2026-11-13 formula
        hashed found_at, and on these rows it yields three conflicts, not one."""
        rows = [row(i, t, "commitment_due_passed", "due", "7") for i, t in ((1, T1), (2, T2), (3, T3))]
        old = {hashlib.sha256(f"conflict|{r['kind']}|{r['found_at']}|{r['event_ids'] or ''}|{r['summary'] or ''}"
                              .encode()).hexdigest()[:32] for r in rows}
        self.assertEqual(len(old), 3)
        self.assertEqual(len({ie.conflict_subject_key(r["kind"], r["event_ids"], r["summary"]) for r in rows}), 1)

    def test_a_counter_in_the_summary_does_not_make_a_new_subject(self):
        rows = [row(1, T1, "silent_1to1_channel", "ALICE quiet for 3 days, last 2026-01-01T07:59", None, "high"),
                row(2, T2, "silent_1to1_channel", "ALICE quiet for 4 days, last 2026-01-02T08:01", None, "high"),
                row(3, T2, "silent_1to1_channel", "BOB quiet for 4 days, last 2026-01-02T08:01", None, "high")]
        subjects, _ = ie.collapse_conflicts(rows)
        self.assertEqual(sorted(s["summary"].split()[0] for s in subjects), ["ALICE", "BOB"])
        alice = next(s for s in subjects if s["summary"].startswith("ALICE"))
        self.assertEqual((alice["first_found_at"], alice["found_at"], alice["raises"]), (T1, T2, 2))

    def test_long_digit_runs_are_identity_and_never_merge(self):
        """A phone-number-shaped token is who the row is about, not a counter."""
        rows = [row(1, T1, "silent_1to1_channel", "chan 5551230001 quiet for 4 days", None),
                row(2, T1, "silent_1to1_channel", "chan 5551230002 quiet for 4 days", None)]
        subjects, _ = ie.collapse_conflicts(rows)
        self.assertEqual(len(subjects), 2)

    def test_a_subject_the_latest_run_no_longer_raises_is_not_imported(self):
        rows = [row(1, T1, "unexplained_event", "was odd", "9"),
                row(2, T1, "commitment_due_passed", "due", "7"),
                row(3, T2, "commitment_due_passed", "due", "7")]
        subjects, stats = ie.collapse_conflicts(rows)
        self.assertEqual([s["kind"] for s in subjects], ["commitment_due_passed"])
        self.assertEqual((stats["subjects"], stats["still_raised"], stats["latest_run"]), (2, 1, T2))

    def test_different_kinds_about_the_same_event_stay_separate(self):
        rows = [row(1, T1, "commitment_due_passed", "x", "7"), row(2, T1, "unexplained_event", "x", "7")]
        subjects, _ = ie.collapse_conflicts(rows)
        self.assertEqual(len(subjects), 2)

    def test_no_rows_is_no_subjects_not_an_error(self):
        self.assertEqual(ie.collapse_conflicts([]), ([], {"upstream_rows": 0, "subjects": 0,
                                                          "still_raised": 0, "latest_run": None}))


# --------------------------------------------------------------------------- #
# W-33 — a row keeps its id across rebuilds
# --------------------------------------------------------------------------- #
EVENTS_DDL = """
CREATE TABLE persons (id TEXT PRIMARY KEY, display_name TEXT NOT NULL, numbers TEXT, emails TEXT,
                      role TEXT, notes TEXT);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL, source TEXT NOT NULL, source_ref TEXT NOT NULL, actor_id TEXT NOT NULL,
  actor_raw TEXT, kind TEXT NOT NULL, subject_ids TEXT, thread TEXT, text TEXT, meta TEXT,
  supersedes INTEGER, confidence REAL DEFAULT 1.0, UNIQUE(source, source_ref));
CREATE TABLE source_health (source TEXT PRIMARY KEY, last_seen TEXT, checked_at TEXT,
  visibility TEXT, note TEXT);
CREATE TABLE conflicts (id INTEGER PRIMARY KEY AUTOINCREMENT, found_at TEXT NOT NULL, kind TEXT NOT NULL,
  severity TEXT, summary TEXT, event_ids TEXT, resolved_by INTEGER);
"""
SMS_DDL = """
CREATE TABLE contacts (id INTEGER PRIMARY KEY AUTOINCREMENT, phone_number TEXT UNIQUE NOT NULL,
  canonical_number TEXT, name TEXT, display_name TEXT, relationship_type TEXT, notes TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE threads (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT UNIQUE NOT NULL,
  contact_id INTEGER, phone_numbers TEXT, last_message_at DATETIME, unread_count INTEGER DEFAULT 0,
  message_count INTEGER DEFAULT 0, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, internal_id TEXT, thread_id TEXT NOT NULL,
  address TEXT, body TEXT, timestamp DATETIME, date_sent DATETIME, direction TEXT,
  read_status INTEGER DEFAULT 0, type INTEGER, status INTEGER, creator TEXT, subject TEXT,
  attachments TEXT, raw_data TEXT, source TEXT DEFAULT 'historical',
  imported_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(source, internal_id));
CREATE TABLE attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER, filename TEXT,
  filepath TEXT, mime_type TEXT, file_size INTEGER, width INTEGER, height INTEGER, base64_data TEXT);
"""
FUNNEL_DDL = """
CREATE TABLE notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe_key TEXT NOT NULL UNIQUE,
  app_name TEXT, package TEXT, title TEXT, body TEXT, posted_at TEXT, received_at TEXT NOT NULL,
  actions_json TEXT, is_clearable INTEGER, is_silent INTEGER, device_id TEXT,
  source TEXT NOT NULL DEFAULT 'macrodroid', raw_json TEXT, tier TEXT, confidence REAL,
  decided_at TEXT, pushed INTEGER DEFAULT 0);
"""


def make_upstreams(root: Path) -> dict:
    """Three synthetic upstream stores (ALICE / BOB placeholders; no real data)."""
    paths = {"events": root / "events.db", "sms": root / "sms.db", "funnel": root / "funnel.db"}
    con = sqlite3.connect(paths["events"])
    con.executescript(EVENTS_DDL)
    con.execute("INSERT INTO persons VALUES ('p1','ALICE','+15550100001',NULL,'adult',NULL)")
    for i in range(1, 6):
        add_events_row(con, i)
    con.commit()
    con.close()
    con = sqlite3.connect(paths["sms"])
    con.executescript(SMS_DDL)
    con.execute("INSERT INTO threads (thread_id, phone_numbers) VALUES ('T-1', '[\"+15550100001\"]')")
    for i in range(1, 8):
        con.execute(
            "INSERT INTO messages (internal_id, thread_id, address, body, timestamp, date_sent,"
            " direction, source) VALUES (?,?,?,?,?,?,?,?)",
            (f"m{i}", "T-1", "+15550100001", f"synthetic sms {i}", f"2026-11-01T10:{i:02d}:00",
             f"2026-11-01T10:{i:02d}:00", "inbound", "historical"))
    con.commit()
    con.close()
    con = sqlite3.connect(paths["funnel"])
    con.executescript(FUNNEL_DDL)
    for i in range(1, 7):
        con.execute(
            "INSERT INTO notifications (dedupe_key, app_name, package, title, body, posted_at, received_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (f"k{i}", "Synthetic app", "com.example.app", f"synthetic title {i}", "body",
             f"2026-11-01T11:{i:02d}:00Z", f"2026-11-01T11:{i:02d}:01Z"))
    con.commit()
    con.close()
    return paths


def add_events_row(con, i):
    con.execute(
        "INSERT INTO events (occurred_at, recorded_at, source, source_ref, actor_id, kind, thread, text)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (f"2026-11-01T09:{i:02d}:00", f"2026-11-01T09:{i:02d}:30", "chat", f"ref-{i}", "ALICE",
         "telegram", "chat:telegram", f"synthetic chat {i}"))


def run_importers(paths: dict, target: Path) -> None:
    """The three importers, in the build's order, each its own process."""
    steps = [
        ["import_events.py", "--upstream", str(paths["events"]), "--target", str(target), "--quiet"],
        ["import_sms.py", "--sms-db", str(paths["sms"]), "--db", str(target)],
        ["import_notifications.py", "--funnel-db", str(paths["funnel"]), "--db", str(target)],
    ]
    for step in steps:
        r = subprocess.run([sys.executable, str(RM_DIR / step[0]), *step[1:]], cwd=RM_DIR,
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError(f"{step[0]} exited {r.returncode}: {r.stderr[-400:]}")


def ids_by_identity(db: Path) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {(s, st, k): i for i, s, st, k in
                con.execute("SELECT id, source, source_store, dedupe_key FROM event")}
    finally:
        con.close()


def moved(before: dict, after: dict) -> tuple[int, int, int]:
    """-> (rows compared, rows whose id differs, rows missing from `after`)."""
    common = before.keys() & after.keys()
    return (len(common), sum(1 for k in common if before[k] != after[k]),
            len(before.keys() - after.keys()))


class StableIds(unittest.TestCase):
    """W-33. Import a synthetic upstream into fresh file A; append ONE upstream `events` row;
    import into fresh file B. Every row of A has the same id in B.

    Shown able to fail (AGENTS rule 10): with the pre-W-33 importers (ids assigned in insertion
    order) the same test moves every sms and funnel row —
        git show e462286:readmodel/<each file> into a scratch dir, with its schema.sql,
        LIFEOS_RM_DIR=<that dir> python3 readmodel/test_import_events.py StableIds
    """

    def test_a_new_upstream_row_moves_no_earlier_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            paths = make_upstreams(tmp)
            a, b = tmp / "a.db", tmp / "b.db"
            run_importers(paths, a)
            con = sqlite3.connect(paths["events"])
            add_events_row(con, 6)                     # one new upstream events row
            con.commit()
            con.close()
            run_importers(paths, b)
            before, after = ids_by_identity(a), ids_by_identity(b)
            stores = {k[1] for k in before}
            self.assertEqual(stores, {"events", "sms", "funnel"}, "the fixture must cover three stores")
            self.assertEqual(len(after), len(before) + 1, "exactly the appended row is new")
            compared, differing, missing = moved(before, after)
            self.assertEqual((compared, missing), (len(before), 0))
            self.assertEqual(differing, 0, f"{differing} of {compared} rows changed id")

    def test_each_id_is_base_plus_the_upstream_row_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            paths = make_upstreams(tmp)
            a = tmp / "a.db"
            run_importers(paths, a)
            con = sqlite3.connect(f"file:{a}?mode=ro", uri=True)
            rows = con.execute("SELECT id, source_store, source_row_id FROM event").fetchall()
            con.close()
            self.assertEqual(len(rows), 5 + 7 + 6)
            for i, store, row in rows:
                self.assertEqual(i, {"events": 0, "sms": 1_000_000_000, "funnel": 2_000_000_000}[store] + row)

    def test_a_conflict_still_points_at_our_event_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            paths = make_upstreams(tmp)
            con = sqlite3.connect(paths["events"])
            con.execute("INSERT INTO conflicts (found_at, kind, severity, summary, event_ids)"
                        " VALUES ('2026-11-01T12:00:00','unexplained_event','medium','synthetic','3')")
            con.commit()
            con.close()
            a = tmp / "a.db"
            run_importers(paths, a)
            con = sqlite3.connect(f"file:{a}?mode=ro", uri=True)
            linked = con.execute(
                "SELECT c.event_id, e.id, e.source_store, e.source_row_id FROM conflict c"
                " JOIN event e ON e.id = c.event_id").fetchall()
            total = con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0]
            con.close()
            self.assertEqual((total, len(linked)), (1, 1), "the conflict must resolve to an event")
            event_id, same_id, store, row = linked[0]
            self.assertEqual((event_id, store, row), (3, "events", 3))

    def test_the_comparison_can_fail(self):
        """The guard shown able to fail: shift every later row by one, as insertion order did."""
        before = {("s", "sms", f"k{i}"): 1_000_000_000 + i for i in range(1, 6)}
        shifted = {k: v + 1 for k, v in before.items()}
        self.assertEqual(moved(before, before), (5, 0, 0))
        self.assertEqual(moved(before, shifted), (5, 5, 0))
        self.assertEqual(moved(before, {}), (0, 0, 5))

    def test_the_importers_use_the_one_definition_of_the_bases(self):
        import ids
        import import_email_cache as iec
        self.assertEqual(iec.EMAIL_ID_BASE, ids.BASE["gmail"])
        self.assertEqual(ids.event_id("sms", 5), 1_000_000_005)
        for bad in (("gmail", 1), ("postgres", 1), ("sms", 0), ("sms", "1"), ("sms", True)):
            with self.assertRaises(ValueError, msg=str(bad)):
                ids.event_id(*bad)


if __name__ == "__main__":
    unittest.main(verbosity=1)
