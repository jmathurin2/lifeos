"""Tests for import_email_cache.py — the mail cache and the copy a build makes from it (W-32).

Synthetic rows only (ALICE/BOB subjects, invented ids); throwaway files in a temp dir; no
network, no Gmail, no upstream store.      python3 readmodel/test_import_email_cache.py

Every claim is checked by `copy_problems()`, and each clause of it is shown able to fail by
a planted defect (AGENTS.md rule 10) — see `Plants`.
"""
from __future__ import annotations

import hashlib
import io
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import import_email_cache as iec  # noqa: E402

NOW = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
FETCHED_OK = "2026-01-10T11:30:00Z"        # 30 min before NOW: inside twice the period
FETCHED_LATE = "2026-01-10T07:00:00Z"      # 5 h before NOW: overdue
MAILS = (  # (key, subject, occurred_at_utc)
    ("SYN-A", "ALICE: synthetic subject one", "2026-01-09T08:00:00Z"),
    ("SYN-B", "BOB: synthetic subject two", "2026-01-09T20:15:00Z"),
    ("SYN-C", "ALICE: synthetic subject three", "2026-01-10T10:45:00Z"),
)


def add_mail(con, conn_id, key, subject, stamp):
    con.execute(
        "INSERT INTO event (source, source_store, body_ref, connection_id, occurred_at,"
        " occurred_at_utc, time_basis, direction, thread_key, dedupe_key, title, summary, body,"
        " attention_score, has_action)"
        " VALUES ('email','gmail',?,?,?,?,'utc','inbound',?,?,?,?,?,0.2,0)",
        (f"gmail:{key}", conn_id, stamp, stamp, f"email:thread:{key}", f"email:{key}",
         subject, subject, f"synthetic body for {key}"))


def make_build(path: Path) -> int:
    """A file as build.sh leaves it before step 4: schema only. Returns its email conn id."""
    con = sqlite3.connect(path)
    con.executescript(iec.SCHEMA.read_text(encoding="utf-8"))
    conn_id = con.execute("SELECT id FROM connection WHERE name='email'").fetchone()[0]
    con.commit(); con.close()
    return conn_id


def make_cache(path: Path, *, fetched: str | None = FETCHED_OK, mails=MAILS) -> int:
    """A cache as a real fetch leaves it — except that its `email` connection is given a
    DIFFERENT id from the one a build has, so a copy that trusted ids would be caught."""
    iec.create_cache(path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("DELETE FROM connection WHERE name='email'")       # cascades its health row
    con.execute("INSERT INTO connection (id, name, display_name, upstream_path, kind, cadence,"
                " cadence_seconds, last_successful_run, status, note)"
                " VALUES (777,'email','Email (Gmail, read-only)','synthetic','script','daily',"
                " 86400, ?, 'partial', 'synthetic importer note')", (fetched,))
    for key, subject, stamp in mails:
        add_mail(con, 777, key, subject, stamp)
    con.execute("INSERT INTO source_health (connection_id, source, visibility, coverage_start,"
                " coverage_end, rows_visible, caveat, checked_at)"
                " VALUES (777,'email','partial',?,?,?, 'synthetic caveat from the fetch', ?)",
                (mails[0][2] if mails else None, mails[-1][2] if mails else None, len(mails),
                 fetched or "2026-01-01T00:00:00Z"))
    for started, rows in (("2026-01-10T09:30:00Z", 2), ("2026-01-10T11:30:00Z", 3)):
        con.execute("INSERT INTO ingest_run (connection_id, source, started_at, finished_at,"
                    " rows_in, rows_upserted, ok, collector_ver)"
                    " VALUES (777,'email',?,?,?,?,1,'import_email.py/1')",
                    (started, started, rows, rows))
    con.commit(); con.close()
    return 777


def copy_problems(build: Path, cache: Path, *, expect: int, overdue: bool = False) -> list[str]:
    """Everything W-32 promises about a build after the copy, as a list of broken promises."""
    out: list[str] = []
    b = sqlite3.connect(f"file:{build}?mode=ro", uri=True)
    c = sqlite3.connect(f"file:{cache}?mode=ro", uri=True)
    try:
        conn_id = b.execute("SELECT id FROM connection WHERE name='email'").fetchone()[0]
        cached = dict(c.execute("SELECT dedupe_key, id FROM event WHERE source='email'"))
        rows = b.execute("SELECT id, dedupe_key, connection_id FROM event"
                         " WHERE source='email'").fetchall()
        if len(rows) != expect:
            out.append(f"{len(rows)} mail rows in the build, expected {expect}")
        for row_id, key, row_conn in rows:
            if row_id != iec.EMAIL_ID_BASE + cached.get(key, -1):
                out.append(f"{key}: id {row_id} is not base + the cache row's id")
            if row_conn != conn_id:
                out.append(f"{key}: on connection {row_conn}, not the build's own {conn_id}")
        health = b.execute("SELECT rows_visible, coverage_end, caveat, expected_cadence_seconds,"
                           " staleness_seconds FROM source_health"
                           " WHERE connection_id=? AND source='email'", (conn_id,)).fetchone()
        newest = b.execute("SELECT MAX(occurred_at_utc) FROM event WHERE source='email'").fetchone()[0]
        if health is None:
            out.append("no email source_health row")
        else:
            if health[0] != len(rows):
                out.append(f"rows_visible {health[0]} but {len(rows)} rows landed")
            if health[1] != newest:
                out.append(f"coverage_end {health[1]} is not the newest mail {newest}")
            if health[3] != iec.FETCH_PERIOD_SECONDS:
                out.append(f"expected cadence {health[3]}")
            if newest and health[4] != int((NOW - iec.parse_iso(newest)).total_seconds()):
                out.append(f"staleness {health[4]} was not measured from the build's clock")
        runs = b.execute("SELECT started_at, connection_id FROM ingest_run"
                         " WHERE source='email'").fetchall()
        newest_run = c.execute("SELECT MAX(started_at) FROM ingest_run WHERE source='email'").fetchone()[0]
        if runs != [(newest_run, conn_id)]:
            out.append(f"runs {runs}: expected only the newest fetch, on the build's connection")
        status, note, cadence = b.execute(
            "SELECT status, note, cadence_seconds FROM connection WHERE id=?", (conn_id,)).fetchone()
        if cadence != iec.FETCH_PERIOD_SECONDS:
            out.append(f"connection cadence {cadence}")
        said = "has not been fetched since" in (note or "")
        if overdue and not (status == "dead" and said and "has not been fetched since" in (health[2] or "")):
            out.append(f"an overdue fetch is not declared: status={status}")
        if not overdue and (status == "dead" or said):
            out.append(f"a fresh fetch is declared overdue: status={status}")
    finally:
        b.close(); c.close()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.build, self.cache = self.dir / "build.db", self.dir / "email.db"
        self.build_conn = make_build(self.build)

    def tearDown(self):
        self.tmp.cleanup()

    def copy(self, **kw):
        return iec.copy_into_build(self.build, self.cache, now=NOW, **kw)


class Copy(Base):
    def test_cached_mail_lands_on_the_builds_own_connection_under_based_ids(self):
        cache_conn = make_cache(self.cache)
        self.assertNotEqual(cache_conn, self.build_conn, "fixture is vacuous: same connection id")
        stats = self.copy()
        self.assertEqual((stats["cache_rows"], stats["copied"], stats["refused"]), (3, 3, 0))
        self.assertEqual(copy_problems(self.build, self.cache, expect=3), [])
        ids = [r[0] for r in sqlite3.connect(self.build).execute(
            "SELECT id FROM event WHERE source='email' ORDER BY id")]
        self.assertEqual(ids, [3_000_000_001, 3_000_000_002, 3_000_000_003])

    def test_a_second_copy_adds_nothing(self):
        make_cache(self.cache)
        self.copy()
        stats = self.copy()
        self.assertEqual((stats["copied"], stats["already"], stats["refused"]), (0, 3, 0))
        con = sqlite3.connect(self.build)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM event WHERE source='email'").fetchone()[0], 3)

    def test_a_mail_keeps_its_id_when_the_cache_grows(self):
        make_cache(self.cache)
        self.copy()
        before = dict(sqlite3.connect(self.build).execute(
            "SELECT dedupe_key, id FROM event WHERE source='email'"))
        con = sqlite3.connect(self.cache)
        add_mail(con, 777, "SYN-D", "BOB: a later synthetic mail", "2026-01-10T11:20:00Z")
        con.commit(); con.close()
        second = self.dir / "build2.db"
        make_build(second)
        iec.copy_into_build(second, self.cache, now=NOW)
        after = dict(sqlite3.connect(second).execute(
            "SELECT dedupe_key, id FROM event WHERE source='email'"))
        self.assertEqual(len(after), 4)
        self.assertEqual({k: after[k] for k in before}, before)

    def test_no_cache_is_not_a_failure_and_the_feed_says_it_has_no_mail(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = iec.main(["copy", "--db", str(self.build), "--cache", str(self.cache)])
        self.assertEqual(rc, 0)
        self.assertIn("NO MAIL IN THIS BUILD", out.getvalue())
        con = sqlite3.connect(self.build)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM event WHERE source='email'").fetchone()[0], 0)
        status, = con.execute("SELECT status FROM connection WHERE name='email'").fetchone()
        vis, rows = con.execute("SELECT visibility, rows_visible FROM source_health"
                                " WHERE source='email'").fetchone()
        self.assertEqual((status, vis, rows), ("dead", "none", 0))

    def test_an_overdue_fetch_is_declared_and_a_fresh_one_is_not(self):
        make_cache(self.cache, fetched=FETCHED_LATE)
        stats = self.copy()
        self.assertTrue(stats["overdue"])
        self.assertEqual(copy_problems(self.build, self.cache, expect=3, overdue=True), [])
        # the same data with a fresh fetch stamp must NOT read as overdue (other side of the edge)
        fresh_build, fresh_cache = self.dir / "b2.db", self.dir / "c2.db"
        make_build(fresh_build); make_cache(fresh_cache, fetched=FETCHED_OK)
        self.assertFalse(iec.copy_into_build(fresh_build, fresh_cache, now=NOW)["overdue"])
        self.assertEqual(copy_problems(fresh_build, fresh_cache, expect=3, overdue=False), [])

    def test_a_cache_never_fetched_into_reads_as_never_fetched(self):
        iec.create_cache(self.cache)                      # schema seeds only
        stats = self.copy()
        self.assertEqual((stats["cache_rows"], stats["copied"], stats["overdue"]), (0, 0, True))
        status, note = sqlite3.connect(self.build).execute(
            "SELECT status, note FROM connection WHERE name='email'").fetchone()
        self.assertEqual(status, "dead")
        self.assertIn("never been fetched", note)

    def test_a_row_the_schema_refuses_is_counted_and_named_not_dropped_in_silence(self):
        make_cache(self.cache)
        con = sqlite3.connect(self.cache)
        con.execute("PRAGMA ignore_check_constraints = ON")        # a row an older schema allowed
        con.execute("INSERT INTO event (source, source_store, body_ref, connection_id, occurred_at,"
                    " occurred_at_utc, time_basis, dedupe_key, body, attention_score)"
                    " VALUES ('email','gmail','gmail:BAD',777,'2026-01-09T09:00:00Z',"
                    " '2026-01-09T09:00:00Z','utc','email:BAD','synthetic', 7.5)")
        con.commit(); con.close()
        stats = self.copy()
        self.assertEqual((stats["cache_rows"], stats["copied"], stats["refused"]), (4, 3, 1))
        self.assertTrue(any("attention_score" in why for why in stats["reasons"]), stats["reasons"])
        caveat, = sqlite3.connect(self.build).execute(
            "SELECT caveat FROM source_health WHERE source='email'").fetchone()
        self.assertIn("1 mail row(s) were refused", caveat)


class SchemaChange(Base):
    def test_a_changed_schema_rebuilds_the_cache_and_keeps_every_id(self):
        make_cache(self.cache)
        con = sqlite3.connect(self.cache)
        before = con.execute("SELECT id, dedupe_key FROM event WHERE source='email' ORDER BY id").fetchall()
        runs_before = con.execute("SELECT COUNT(*) FROM ingest_run WHERE source='email'").fetchone()[0]
        created = con.execute("SELECT value FROM meta WHERE key='cache_created_at'").fetchone()[0]
        con.execute("UPDATE meta SET value='an-older-schema' WHERE key='schema_sha256'")
        con.commit(); con.close()
        self.assertEqual(iec.ensure_cache(self.cache).split(":")[0], "rebuilt under the new schema")
        con = sqlite3.connect(self.cache)
        self.assertEqual(con.execute("SELECT id, dedupe_key FROM event WHERE source='email'"
                                     " ORDER BY id").fetchall(), before)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM ingest_run WHERE source='email'").fetchone()[0],
                         runs_before)
        meta = dict(con.execute("SELECT key, value FROM meta"))
        self.assertEqual(meta["schema_sha256"], iec.schema_sha())
        self.assertEqual(meta["cache_created_at"], created)
        self.assertEqual(con.execute("SELECT last_successful_run FROM connection WHERE name='email'").fetchone()[0],
                         FETCHED_OK)
        con.close()
        self.assertEqual(iec.ensure_cache(self.cache), "current")          # and it is stable
        self.copy()                                                         # still feeds a build
        self.assertEqual(copy_problems(self.build, self.cache, expect=3), [])

    def test_ensure_creates_a_missing_cache_stamped_with_the_schema(self):
        self.assertEqual(iec.ensure_cache(self.cache), "created")
        self.assertEqual(iec.cache_sha(self.cache), hashlib.sha256(iec.SCHEMA.read_bytes()).hexdigest())


class Fetch(Base):
    def test_a_profile_with_no_token_stops_before_anything_is_written(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = iec.fetch(self.cache, profile="no-such-profile-xyz", days=2)
        self.assertEqual(rc, iec.EXIT_NO_TOKEN)
        self.assertFalse(self.cache.exists())
        self.assertIn("has no token", err.getvalue())


class Plants(Base):
    """Rule 10: each clause of copy_problems() is shown to fire on a planted defect."""

    def planted(self, sql, *args, overdue=False, **copy_kw):
        make_cache(self.cache, fetched=FETCHED_LATE if overdue else FETCHED_OK)
        self.copy(**copy_kw)
        if sql:
            con = sqlite3.connect(self.build)
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute(sql, args); con.commit(); con.close()
        return copy_problems(self.build, self.cache, expect=3, overdue=overdue)

    def test_unplanted_control_is_clean(self):
        self.assertEqual(self.planted(None), [])

    def test_ids_written_without_the_base_are_caught(self):
        self.assertTrue(any("not base" in p for p in self.planted(None, id_base=0)))

    def test_a_row_left_on_the_caches_connection_id_is_caught(self):
        probs = self.planted("UPDATE event SET connection_id = 777 WHERE dedupe_key = 'email:SYN-B'")
        self.assertTrue(any("not the build's own" in p for p in probs), probs)

    def test_a_dropped_row_is_caught(self):
        probs = self.planted("DELETE FROM event WHERE dedupe_key = 'email:SYN-C'")
        self.assertTrue(any("expected 3" in p for p in probs), probs)

    def test_a_health_row_copied_verbatim_instead_of_measured_is_caught(self):
        probs = self.planted("UPDATE source_health SET staleness_seconds = 0, rows_visible = 99"
                             " WHERE source = 'email'")
        self.assertTrue(any("rows_visible" in p for p in probs) and
                        any("staleness" in p for p in probs), probs)

    def test_an_overdue_fetch_passed_off_as_healthy_is_caught(self):
        probs = self.planted("UPDATE connection SET status = 'partial', note = 'fine'"
                             " WHERE name = 'email'", overdue=True)
        self.assertTrue(any("overdue fetch is not declared" in p for p in probs), probs)

    def test_every_run_copied_instead_of_the_newest_is_caught(self):
        probs = self.planted("INSERT INTO ingest_run (connection_id, source, started_at, ok)"
                             " VALUES (1, 'email', '2026-01-10T09:30:00Z', 1)")
        self.assertTrue(any("only the newest fetch" in p for p in probs), probs)


if __name__ == "__main__":
    unittest.main(verbosity=1)
