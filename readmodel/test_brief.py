#!/usr/bin/env python3
"""test_brief.py — the suite for readmodel/brief.py.

Runs against its OWN scratch database, `readmodel/.verify_brief.db`, built from
`readmodel/schema.sql` plus the synthetic fixtures below. It NEVER opens
`readmodel/lifeos.db` (AGENTS rule 4 — the orchestrator owns that file and may be
building it) and there is an explicit test that fails if it ever does.

No network, no GPU: the model call is injected everywhere (docs/17 §7.2).

Run:
    cd readmodel && python3 -m unittest -v test_brief
    cd readmodel && python3 test_brief.py          # same thing

WHAT IS TESTED, AND WHY EACH GUARD IS PROVEN ABLE TO FAIL (AGENTS rule 10)
==========================================================================
Every verification check gets (a) a clean case that passes and (b) a planted
offender that must turn it red, with the assertion quoting the actual message.
Each walk asserts HOW MANY items it touched, so a guard that inspected nothing
fails instead of passing. Fixtures use ALICE/BOB/CHILD/ME and fake dates only.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import brief  # noqa: E402  (path set above)

SCHEMA = HERE / "schema.sql"
LIVE_DB = HERE / "lifeos.db"
SCRATCH = HERE / (".verify_brief.db")

# The run instant every fixture is anchored to. Fake date, canonical UTC.
# 2026-11-05T05:00Z is the start of the first-run window: 24 h back = 2026-11-04T05:00Z.
RUN_NOW = "2026-11-05T05:00:00Z"          # 23:00 Nov 4 in Chicago (CST, UTC-6)
RUN_NOW_DT = brief.parse_utc(RUN_NOW)

ME, ALICE, BOB, CHILD = 1, 2, 3, 4


# --------------------------------------------------------------------------- #
# fixture database
# --------------------------------------------------------------------------- #
def schema_sha256() -> str:
    return hashlib.sha256(SCHEMA.read_bytes()).hexdigest()


class ScratchDB:
    """A fresh `.verify_brief.db` built from schema.sql + fixture rows.

    `build()` is called by every test, and every test starts from the same rows, so a
    test can plant offenders by INSERTing more rows rather than by mutating state a
    previous test left behind.
    """

    def __init__(self, path: Path = SCRATCH):
        if path.resolve() == LIVE_DB.resolve():
            raise RuntimeError("refusing to build fixtures into the live read model")
        self.path = path
        self.built_at = datetime.now(timezone.utc).strftime(brief.UTC_FMT)

    def build(self, *, legacy_topics: bool = True) -> sqlite3.Connection:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.unlink()
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA.read_text())
        con.execute("PRAGMA foreign_keys = ON")
        if legacy_topics:
            # Legacy 4-topic fixture shape kept for historical selection/kinds/window regression tests;
            # PillarTopicsTests below exercises schema.sql's real 5-pillar seeds directly.
            con.execute("DELETE FROM brief_topic")
            con.executemany(
                "INSERT INTO brief_topic (slug, label, description, sources, keywords, kinds, pillar, weight, max_items, position)"
                " VALUES (?,?,?,?,?,?,NULL,?,?,?)",
                [
                    ("waiting", "Waiting on me", "Commitments past due and channels gone silent. Lead with these.",
                     '["eventlog","sms"]', '["reply","commitment","overdue"]',
                     '["commitment_due_passed","silent_1to1_channel","correction_on_record"]', 1.0, 3, 0),
                    ("today", "Today", "What today actually is: calendar, due dates, deadlines.",
                     '["calendar","eventlog"]', '["meeting","appointment","due"]',
                     '["unexplained_event"]', 0.9, 3, 1),
                    ("household", "Household", "Money and home: ledger movement, bills, unusual spend.",
                     '["ledger"]', '["bill","invoice","spend","renewal"]', '[]', 0.6, 2, 2),
                    ("infra", "Infra", "Homelab health: dead collectors, failing services, expiring keys/certs.",
                     '["eventlog","sms","notification","calendar","ledger","infra","email"]',
                     '["down","failed","expired","disk","backup"]', '["stale_source"]', 0.5, 2, 3),
                ],
            )
        # meta is stamped exactly as build.sh stamps lifeos.db, so a reader of this file
        # can always say which schema revision produced it.
        con.execute("INSERT INTO meta(key,value) VALUES('schema_sha256',?)", (schema_sha256(),))
        con.execute("INSERT INTO meta(key,value) VALUES('built_at',?)", (self.built_at,))
        self._fixtures(con)
        con.commit()
        return con

    # -- rows ------------------------------------------------------------- #
    @staticmethod
    def _fixtures(con: sqlite3.Connection) -> None:
        con.executemany(
            "INSERT INTO person (id, display_name, alias, role, is_household,"
            "                    upstream_actor, upstream_connection)"
            " VALUES (?,?,?,?,?,?,?)",
            [
                (ME, "ME", "ME", "self", 1, None, None),
                (ALICE, "ALICE", "ALICE", "adult", 1, None, None),
                (BOB, "BOB", "BOB", "adult", 0, None, None),
                (CHILD, "CHILD", "CHILD", "child", 1, None, None),
            ],
        )

        def ev(dedupe_key, *, source, occurred_raw, occurred_utc, time_basis,
               tz_offset=None, title=None, summary=None, body=None, score=0.3,
               channel=None, participants=(), direction="inbound", has_action=0,
               tier="fyi"):
            cur = con.execute(
                "INSERT INTO event (source, source_store, source_row_id, body_ref,"
                "  occurred_at, occurred_at_utc, time_basis, tz_offset_minutes,"
                "  channel, direction, participants, thread_key, dedupe_key,"
                "  title, summary, body, attention_score, tier, has_action)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source, "events", None, f"{source}.db#fixture", occurred_raw, occurred_utc,
                 time_basis, tz_offset, channel, direction, json.dumps(list(participants)),
                 f"thread:{dedupe_key}", dedupe_key, title, summary, body, score, tier,
                 has_action),
            )
            return int(cur.lastrowid)

        def cx(dedupe_key, *, kind, title, opened_at_utc, event_id=None, channel=None,
               source=None, person_id=None, severity="medium", contribution=0.4,
               detail=None, opened_raw=None, basis="local_naive", offset=-360):
            cur = con.execute(
                "INSERT INTO conflict (dedupe_key, kind, severity, event_id, person_id,"
                "  channel, source, attention_contribution, title, detail, opened_at,"
                "  opened_at_utc, time_basis, tz_offset_minutes)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dedupe_key, kind, severity, event_id, person_id, channel, source,
                 contribution, title, detail,
                 opened_raw if opened_raw is not None else opened_at_utc.rstrip("Z"),
                 opened_at_utc, basis, offset),
            )
            return int(cur.lastrowid)

        ids: dict[str, int] = {}

        # --- an SMS row that is IN the window ONLY on the corrected column ------
        # Upstream clock is naive local (CST, UTC-6). The wall clock reads 2026-11-03
        # 23:30 -- which sorts BEFORE [2026-11-04T05:00Z, 2026-11-05T05:00Z) -- but the
        # instant it means is 2026-11-04T05:30Z, which is INSIDE. A window filtered on
        # the raw column drops this row; the corrected column keeps it. (This is the
        # 5-6 h local/UTC slip in its cheapest form, and it is the row the whole
        # `occurred_at_utc` discipline exists for.)
        ids["sms_recent"] = ev(
            "sms|fixture|1", source="sms",
            occurred_raw="2026-11-03T23:30:00", occurred_utc="2026-11-04T05:30:00Z",
            time_basis="local_naive", tz_offset=-360,
            title="ALICE asked for a reply about the overdue form",
            body="can you reply about the overdue form",
            channel="1:1", participants=[ALICE], score=0.88, tier="now", has_action=1,
        )
        # --- the mirror case: in the window on the RAW clock, NOT in reality ----
        # Wall clock 2026-11-05 03:30 looks inside the window as text, but it means
        # 2026-11-05T09:30Z, which is AFTER the run instant. A raw-clock filter would
        # include a row from the future; the corrected column excludes it.
        ids["sms_future"] = ev(
            "sms|fixture|2", source="sms",
            occurred_raw="2026-11-05T03:30:00", occurred_utc="2026-11-05T09:30:00Z",
            time_basis="local_naive", tz_offset=-360,
            title="BOB sent a commitment note about a reply",
            body="commitment reply", channel="1:1", participants=[BOB], score=0.99,
        )
        # --- a row exactly at the window start: belongs to exactly one brief ----
        ids["sms_boundary"] = ev(
            "sms|fixture|3", source="sms",
            occurred_raw="2026-11-04T23:00:00", occurred_utc="2026-11-05T05:00:00Z",
            time_basis="local_naive", tz_offset=-360,
            title="CHILD appointment reminder",
            body="appointment", channel="1:1", participants=[CHILD], score=0.60,
        )
        # --- a calendar row (partial source): ranks HIGH, so covering it means -----
        #     the section must carry the coverage hole.
        ids["cal_recent"] = ev(
            "calendar|fixture|1", source="calendar",
            occurred_raw="2026-11-05T02:00:00Z", occurred_utc="2026-11-05T02:00:00Z",
            time_basis="utc", title="ME meeting with ALICE",
            body="meeting notes", channel="calendar", participants=[ME, ALICE],
            score=0.99, tier="now", direction="self",
        )
        # --- infra, in the window but matching NO keyword -----------------------
        ids["infra_quiet"] = ev(
            "infra|fixture|1", source="infra",
            occurred_raw="2026-11-05T01:00:00Z", occurred_utc="2026-11-05T01:00:00Z",
            time_basis="utc", title="nightly report generated",
            body="report", channel="infra", score=0.42,
        )
        # --- ledger, low score, no keyword match, and out of every window -------
        ids["ledger_old"] = ev(
            "ledger|fixture|1", source="ledger",
            occurred_raw="2026-10-01T00:00:00Z", occurred_utc="2026-10-01T00:00:00Z",
            time_basis="utc", title="bill paid", body="bill invoice spend", score=0.5,
        )

        # --- conflicts ----------------------------------------------------------
        # A silent 1:1 channel: no event, source='sms', opened by the detector INSIDE
        # the window (schema CHECK makes a conflict with no event_id and no source
        # illegal, so `source` is the only legal way to attach it to a topic).
        ids["cx_silent"] = cx(
            "cx|fixture|1", kind="silent_1to1_channel", channel="1:1", source="sms",
            title="ALICE channel silent for 3 days", person_id=ALICE,
            opened_at_utc="2026-11-05T01:00:00Z", contribution=0.71, severity="high",
            detail="no inbound since the last reply",
        )
        # THE REGRESSION THIS WHOLE `kinds` CHANGE EXISTS FOR (measured 2026-11-04): a
        # silent_1to1_channel conflict whose text contains NONE of `waiting`'s keywords
        # ('reply','commitment','overdue') — the live shape, where someone went quiet and
        # the words the old filter looked for appear nowhere in the row. Before `kinds`
        # existed this row was invisible to the brief. person_id is NULL as well, which is
        # also the live shape (a detector conflict usually has no resolved person).
        ids["cx_silent_quiet"] = cx(
            "cx|fixture|6", kind="silent_1to1_channel", channel="1:1", source="sms",
            title="ALICE channel 1:1 quiet since 2026-11-01",
            detail="no inbound traffic detected on this channel",
            person_id=None,
            opened_at_utc="2026-11-05T01:30:00Z", contribution=0.90, severity="high",
        )
        # THE LIVE SHAPE (2026-11-04): a detector conflict with person_id IS NULL, so it
        # has NO participants — and its title carries a proper name anyway. All three
        # conflicts in the first real brief looked like this, which is why a name
        # whitelist that only looked at participants reported three false positives.
        # MARGARET Q. ALVAREZ is invented; it exists nowhere except this row's text.
        ids["cx_named_unresolved"] = cx(
            "cx|fixture|5", kind="correction_on_record", source="sms", channel="1:1",
            # 'overdue' is one of 'waiting''s real keywords, so this row is SELECTED —
            # the live rows matched a keyword too; a fixture that the filter drops would
            # make this test prove nothing about the name guard
            title="MARGARET Q. ALVAREZ overdue reply correction",
            detail="the record says MARGARET Q. ALVAREZ was told otherwise",
            person_id=None,
            # ranks highest in 'waiting' on purpose: this test is about the NAME guard,
            # not about max_items (a low score would be capped out and prove nothing)
            opened_at_utc="2026-11-05T00:30:00Z", contribution=0.94, severity="info",
        )
        # A commitment: linked to an event whose instant is FAR from the detector's
        # (the two-clock fact: opened_at_utc is not the event's occurred_at_utc).
        ids["cx_commitment"] = cx(
            "cx|fixture|2", kind="commitment_due_passed", source="eventlog",
            title="commitment about the overdue reply passed", event_id=ids["sms_future"],
            opened_at_utc="2026-11-05T02:30:00Z", contribution=0.55,
            detail="commitment was not marked done",
        )
        # An OLD conflict, outside the window: must never appear.
        ids["cx_old"] = cx(
            "cx|fixture|3", kind="stale_source", channel="infra", source="infra",
            title="infra collector quiet", opened_at_utc="2026-09-20T05:00:00Z",
            contribution=0.9,
        )
        # A resolved conflict inside the window: must never appear.
        ids["cx_resolved"] = cx(
            "cx|fixture|4", kind="correction_on_record", channel="1:1", source="sms",
            title="correction on record", opened_at_utc="2026-11-05T01:00:00Z",
            contribution=0.95, severity="info",
        )
        con.execute("UPDATE conflict SET resolved_at='2026-11-05T02:00:00Z',"
                    " resolution='corrected' WHERE id=?", (ids["cx_resolved"],))

        ScratchDB.ids = ids


def fresh_db() -> sqlite3.Connection:
    """One rebuilt scratch DB per call. Every test gets the same starting rows."""
    return ScratchDB().build()


# --------------------------------------------------------------------------- #
# stub model
# --------------------------------------------------------------------------- #
class StubModel:
    """A model call that returns canned text and records what it was handed."""

    def __init__(self, text: str | None = None, *, raise_exc: Exception | None = None):
        self.text = text
        self.raise_exc = raise_exc
        self.calls: list[list[dict]] = []

    def __call__(self, messages):
        self.calls.append([dict(m) for m in messages])
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.text is not None:
            return self.text
        return self.reply_for(messages)

    def reply_for(self, messages) -> str:  # pragma: no cover - only the echo stub uses it
        raise NotImplementedError(self)

    @property
    def prompt_text(self) -> str:
        assert self.calls, "the model was never called"
        return "\n".join(m["content"] for m in self.calls[-1])


class EchoModel(StubModel):
    """Builds an honest brief from the prompt itself: it copies each candidate's key,
    title and clock phrase, and includes every coverage note and empty sentinel.
    Verification must pass on this. Tests then plant exactly one offender in its output.

    It used to also echo the prompt's 'N item(s): n' scaffolding back as prose, and to
    emit its own '## label' heading. Both were the DEFECTS this stub is supposed to
    detect being encoded in the stub itself (AGENTS rule 9) — a fixture that reproduces
    the bug cannot catch it. It now writes neither: no counter, no heading repetition
    beyond the one heading each section legitimately owns."""

    def __init__(self):
        super().__init__(text=None)

    def reply_for(self, messages) -> str:
        user = messages[-1]["content"]
        blocks = re.split(r"^TOPIC \d+: ", user, flags=re.MULTILINE)[1:]
        lines = ["HEADLINE: Nothing urgent beyond this brief."]
        for block in blocks:
            head, *rest = block.splitlines()
            label = head.split(" — ", 1)[1].strip()
            body = "\n".join(rest)
            items = re.findall(r"^\s+\[((?:event|conflict):\d+)\] (.*)$", body, flags=re.MULTILINE)
            caveats = re.findall(r"^\s+COVERAGE NOTE \((.*?)\): (.*)$", body, flags=re.MULTILINE)
            lines.append(f"## {label}")
            if items:
                for key, row in items:
                    lines.append(f"- {row.split('|')[3].strip()} [{key}]")
            else:
                lines.append(brief.EMPTY_SECTION_SENTINEL)
            for conn, caveat in caveats:
                lines.append(f"{brief.CAVEAT_SENTINEL_PREFIX} {conn}: {caveat}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def assert_red(testcase: unittest.TestCase, problems: list[str], needle: str) -> str:
    """The guard went red, and with the message we expect. Returns the message so the
    caller can put it in the assertion output."""
    joined = "\n".join(problems)
    testcase.assertTrue(problems, f"expected a verification failure mentioning {needle!r}")
    testcase.assertIn(needle, joined, f"guard fired, but not about {needle!r}:\n{joined}")
    return joined


def select(con, run_now: str = RUN_NOW):
    """Selection for the whole brief at RUN_NOW with the seeded (real) topics."""
    window = brief.resolve_window(con, brief.parse_utc(run_now))
    return brief.select_candidates(con, brief.load_topics(con), window, brief.parse_utc(run_now))


def topic_of(cset, slug: str):
    for tc in cset.topics:
        if tc.topic.slug == slug:
            return tc
    raise AssertionError(f"topic {slug} not in the candidate set")


# =========================================================================== #
# 0. the scratch DB and the clock rules
# =========================================================================== #
class TestScratchAndClocks(unittest.TestCase):
    def test_the_on_disk_scratch_db_matches_the_current_schema(self):
        """The stamp of the file that is ACTUALLY ON DISK, not of a DB rebuilt a moment ago.

        My first version of this check rebuilt the fixture and then compared its meta, so
        it could never fail: a stale .verify_brief.db left by an earlier run — the exact
        situation when someone changes schema.sql between runs — was erased before it was
        inspected. This one reads the existing file, so a stale fixture is caught."""
        self.assertTrue(SCRATCH.is_file(),
                        "no .verify_brief.db on disk; run the suite to build it")
        con = sqlite3.connect(f"file:{SCRATCH}?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
        self.assertEqual(meta.get("schema_sha256"), schema_sha256(),
                         "the on-disk .verify_brief.db was built from a DIFFERENT schema.sql "
                         f"than the one on disk now ({schema_sha256()[:12]}…). Rebuild it.")

    def test_scratch_db_is_built_from_the_current_schema_and_never_the_live_model(self):
        self.assertTrue(SCHEMA.is_file(), "schema.sql is the source of truth and is missing")
        self.assertNotEqual(SCRATCH.resolve(), LIVE_DB.resolve())
        scratch = ScratchDB()
        con = scratch.build()
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        self.assertEqual(meta["schema_sha256"], schema_sha256(),
                         "the suite's DB was not built from the schema.sql on disk")
        self.assertRegex(meta["built_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        # and the fixture DB really carries the rows we think it does
        self.assertGreaterEqual(con.execute("SELECT COUNT(*) FROM event").fetchone()[0], 6)
        self.assertGreaterEqual(con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0], 4)
        con.close()

    def test_local_brief_date_is_chicago_not_a_utc_truncation(self):
        # 01:00Z on Nov 5 is 19:00 Nov 4 in Chicago. A [:10] would say Nov 5.
        stamp = "2026-11-05T01:00:00Z"
        self.assertEqual(brief.local_brief_date(brief.parse_utc(stamp)), "2026-11-04")
        self.assertNotEqual(brief.local_brief_date(brief.parse_utc(stamp)), stamp[:10],
                            "brief_date must never be a truncated UTC string")
        # and a same-UTC-day instant later in the evening is still the same local day
        self.assertEqual(brief.local_brief_date(brief.parse_utc("2026-11-05T05:00:00Z")), "2026-11-04")
        self.assertEqual(brief.local_brief_date(brief.parse_utc("2026-11-05T06:00:00Z")), "2026-11-05")

    def test_brief_date_follows_dst_both_ways(self):
        """America/Chicago is UTC-6 in winter and UTC-5 in summer; derived, never assumed."""
        self.assertEqual(brief.local_brief_date(brief.parse_utc("2026-07-01T04:30:00Z")), "2026-06-30")
        self.assertEqual(brief.local_brief_date(brief.parse_utc("2026-01-15T05:30:00Z")), "2026-01-14")

    def test_naive_instants_are_refused_not_guessed(self):
        with self.assertRaises(brief.WindowError):
            brief.local_brief_date(datetime(2026, 11, 5, 0, 0))
        with self.assertRaises(brief.WindowError):
            brief.iso_utc(datetime(2026, 11, 5, 0, 0))

    def test_window_refuses_a_naive_bound(self):
        for bad in ("2026-11-05T05:00:00", "2026-11-05 05:00:00", "2026-11-05T05:00:00.123456Z",
                    "2026-11-05"):
            with self.subTest(bad=bad):
                with self.assertRaises(brief.WindowError) as ctx:
                    brief.Window(end_utc=bad, start_utc=None, first_run=True)
                self.assertIn("canonical UTC", str(ctx.exception))

    def test_window_refuses_inversion_and_first_run_with_a_start(self):
        with self.assertRaises(brief.WindowError) as ctx:
            brief.Window(end_utc="2026-11-05T05:00:00Z", start_utc="2026-11-06T05:00:00Z",
                         first_run=False)
        self.assertIn("inverted window", str(ctx.exception))
        with self.assertRaises(brief.WindowError):
            brief.Window(end_utc="2026-11-05T05:00:00Z", start_utc="2026-11-04T05:00:00Z",
                         first_run=True)


# =========================================================================== #
# 1. deterministic selection
# =========================================================================== #
class TestSelection(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db()

    def tearDown(self):
        self.con.close()

    def test_first_run_window_is_24h_and_unrecorded_start(self):
        window = brief.resolve_window(self.con, RUN_NOW_DT)
        self.assertTrue(window.first_run)
        self.assertIsNone(window.start_utc, "a first run records no start (window_start_utc IS NULL)")
        self.assertEqual(window.effective_start_utc, "2026-11-04T05:00:00Z")
        self.assertIn("looks back 24 hours", brief.window_prose(window))

    def test_window_is_the_previous_published_window_end(self):
        # brief_date is the LOCAL day of generated_at: 2026-11-04T05:00Z is 23:00 on 11-03
        # in America/Chicago. The fixture used to say 11-04 — the run's own local day —
        # which made the "previous" brief a same-day row, i.e. the one a re-run replaces.
        self.con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, window_start_utc,"
            "                   window_end_utc, status)"
            " VALUES ('2026-11-03','2026-11-04T05:00:00Z','h','2026-11-03T05:00:00Z',"
            "        '2026-11-04T05:00:00Z','published')")
        window = brief.resolve_window(self.con, RUN_NOW_DT)
        self.assertFalse(window.first_run)
        self.assertEqual(window.start_utc, "2026-11-04T05:00:00Z")
        self.assertEqual(window.end_utc, RUN_NOW)
        # 24 h between the previous end and now, so the prose says so for a real reason
        self.assertIn("covers the 24 hours", brief.window_prose(window))

    def test_a_failed_brief_does_not_advance_the_window(self):
        """A failed brief is never served, so the next run must re-cover its rows."""
        self.con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, window_start_utc,"
            "                   window_end_utc, status)"
            " VALUES ('2026-11-04','2026-11-04T05:00:00Z','h','2026-11-03T05:00:00Z',"
            "        '2026-11-04T05:00:00Z','failed')")
        window = brief.resolve_window(self.con, RUN_NOW_DT)
        self.assertTrue(window.first_run, "a failed brief must not be used as the window base")

    def test_ranking_uses_attention_score_on_the_corrected_clock(self):
        cset = select(self.con)
        waiting = topic_of(cset, "waiting")
        self.assertEqual(len(waiting.candidates), 3,
                         f"expected the 3 in-window candidates, got "
                         f"{[c.key for c in waiting.candidates]}")
        scores = [c.attention_score for c in waiting.candidates]
        self.assertEqual(scores, sorted(scores, reverse=True), scores)
        # the rule, not a hard-coded winner: the highest attention_score leads, and the
        # OTHER arm (conflicts) competes on the same axis as events
        self.assertEqual(waiting.candidates[0].attention_score, max(scores))
        self.assertEqual({c.kind for c in waiting.candidates}, {"event", "conflict"},
                         "both arms must reach this topic, or the ranking is single-armed")
        start, end = cset.window.effective_start_utc, cset.window.end_utc
        for c in waiting.candidates:
            self.assertTrue(start <= c.occurred_at_utc < end,
                            f"{c.key} at {c.occurred_at_utc} is outside [{start}, {end})")

    def test_email_dict_participants_render_instead_of_crashing(self):
        """The 2026-11-25 nightly crash: the email importer wrote participants as
        dicts (`{"person_id": N}` for the owner, `{"email": ..., "handle": ...}`
        for the other side), and the brief int()-cast every element on the way
        into person_names(), so one email row in the capped candidates killed the
        whole brief. Contract (schema.sql:487): bare ids; handle dicts only for
        genuinely unresolved actors. The reader must render BOTH shapes — the
        writer now emits the id form (import_email.py, 2026-11-25 RCA)."""
        cur = self.con.execute(
            "INSERT INTO event (source, source_store, source_row_id, body_ref,"
            "  occurred_at, occurred_at_utc, time_basis, tz_offset_minutes,"
            "  channel, direction, participants, thread_key, dedupe_key,"
            "  title, summary, body, attention_score, tier, has_action)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("email", "events", None, "email.db#fixture",
             "2026-11-04T12:00:00Z", "2026-11-04T12:00:00Z", "utc", 0,
             None, "inbound",
             json.dumps([{"person_id": ME},
                         {"email": "no-reply@newsletter.example", "handle": "SUBSTACK"}]),
             "thread:dict-email", "email|fixture|dict",
             "Substack backup reminder to the household",
             "backup reminder", "backup ran last night", 0.95, "now", 0))
        eid = int(cur.lastrowid or 0)
        cset = select(self.con)
        cand = next((c for tc in cset.topics for c in tc.candidates
                     if c.kind == "event" and c.id == eid), None)
        assert cand is not None, "the dict-participants email event was not selected"
        self.assertEqual(cand.participants, ("ME", "SUBSTACK"),
                         "owner renders from the person table; unresolved actor renders its handle")

    def test_person_names_accepts_mixed_participant_elements(self):
        """Unit guard at the crash site itself: person_names() unwraps dict
        elements per the contract and skips anything it cannot read — it never
        raises, whatever an importer wrote into the column."""
        names = brief.person_names(
            self.con,
            [ME, {"person_id": str(ALICE)}, {"email": "n@g.example", "handle": "SUBSTACK"},
             None, "junk"])
        self.assertEqual(names, {ME: "ME", ALICE: "ALICE"},
                         "bare ids and {'person_id': ...} dicts resolve; junk is skipped")

    def test_known_names_ground_what_the_prompt_shows(self):
        """The 2026-11-25 publication stop: build_prompt shows each row's
        `source`/`channel` verbatim, but the grounded bag ignored those fields, so the
        model's honest "Notifications arrived from contacts, alarms, and promotional
        emails" failed on a notification/email-only day whose rows contain none of
        those words. The bag must carry the same metadata the prompt shows — source is
        a closed schema enum, so this grounds by contract, not by hand-listing."""
        self.con.execute(
            "INSERT INTO event (source, source_store, source_row_id, body_ref,"
            "  occurred_at, occurred_at_utc, time_basis, tz_offset_minutes,"
            "  channel, direction, participants, thread_key, dedupe_key,"
            "  title, summary, body, attention_score, tier, has_action)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("notification", "events", None, "notification.db#fixture",
             "2026-11-04T14:00:00Z", "2026-11-04T14:00:00Z", "utc", 0,
             "1:1", "inbound", "[]", "thread:guard-meta", "notification|fixture|guard",
             "Phone system alert", "backup", "backup alert fired", 0.99, "now", 1))
        window = brief.resolve_window(self.con, RUN_NOW_DT)
        infra = next(t for t in brief.load_topics(self.con) if t.slug == "infra")
        cset = brief.select_candidates(self.con, [dataclasses.replace(infra, max_items=50)],
                                       window, RUN_NOW_DT)
        self.assertTrue(any(c.source == "notification" for c in cset.all_candidates()),
                        "seeded notification row not selected; this test measures nothing")
        names = brief.known_names(cset)
        for src in {c.source for c in cset.all_candidates()}:
            self.assertIn(src, names, "a source the prompt shows verbatim is not grounded")
        self.assertTrue(brief._name_grounded("notifications", names),
                        "the plural the model writes must ground through the enum")
        self.assertFalse(brief._name_grounded("zorblax", names),
                         "an ungrounded fabrication must gain no reach from the twins")

    def test_brief_headline_with_plural_source_words_publishes(self):
        """The exact 2026-11-25 rejected headline shape, pinned: the model begins the
        headline with the generic plural for an app-notification day. With the guard
        grounding what the prompt shows, this publishes instead of writing a failed
        brief row — and the guard's teeth survive: a fabricated name in the same
        sentence is still rejected."""
        self.con.execute(
            "INSERT INTO event (source, source_store, source_row_id, body_ref,"
            "  occurred_at, occurred_at_utc, time_basis, tz_offset_minutes,"
            "  channel, direction, participants, thread_key, dedupe_key,"
            "  title, summary, body, attention_score, tier, has_action)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("notification", "events", None, "notification.db#fixture",
             "2026-11-04T14:00:00Z", "2026-11-04T14:00:00Z", "utc", 0,
             "1:1", "inbound", "[]", "thread:guard-headline", "notification|fixture|head",
             "Phone system alert", "backup", "backup alert fired", 0.99, "now", 1))
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published",
                         f"baseline did not publish: {built.row.problems}")
        built.row.headline = "Notifications arrived from contacts and alarms."
        problems = brief.verify_brief(select(self.con), built.row)
        self.assertEqual(problems, [],
                         f"the honest generic headline did not survive the guard: {problems}")
        built.row.headline = "Zorblax arrived from contacts and alarms."
        problems = brief.verify_brief(select(self.con), built.row)
        self.assertTrue(any("Zorblax" in p for p in problems),
                        f"the guard let a fabricated name through: {problems}")


    def test_the_window_filters_on_the_corrected_column_not_the_raw_one(self):
        """THE clock test, with a row in each direction.

        sms_recent's RAW wall clock ('2026-11-04T21:30:00') sorts OUTSIDE the window and
        its corrected instant ('2026-11-05T03:30Z') is INSIDE. sms_future is the mirror:
        raw '2026-11-05T03:30:00' looks inside, corrected '2026-11-05T09:30Z' is after
        the run. So a raw-clock filter both drops a real row and invents a future one,
        and the guard can see both."""
        start, end = "2026-11-04T05:00:00Z", "2026-11-05T05:00:00Z"
        raw = self.con.execute(
            "SELECT COUNT(*) FROM event WHERE occurred_at >= ? AND occurred_at < ?",
            (start, end)).fetchone()[0]
        utc = self.con.execute(
            "SELECT COUNT(*) FROM event WHERE occurred_at_utc >= ? AND occurred_at_utc < ?",
            (start, end)).fetchone()[0]
        self.assertNotEqual(raw, utc,
                            "the fixture no longer separates the two clocks, so this guard is blind")
        keys = {c.key for c in select(self.con).all_candidates()}
        inside_raw_only = ScratchDB.ids["sms_recent"]      # dropped by a raw filter
        inside_utc_only = ScratchDB.ids["sms_future"]      # invented by a raw filter
        raw_set = {r[0] for r in self.con.execute(
            "SELECT id FROM event WHERE occurred_at >= ? AND occurred_at < ?", (start, end))}
        utc_set = {r[0] for r in self.con.execute(
            "SELECT id FROM event WHERE occurred_at_utc >= ? AND occurred_at_utc < ?", (start, end))}
        self.assertIn(inside_raw_only, utc_set - raw_set)
        self.assertIn(inside_utc_only, raw_set - utc_set)
        self.assertIn(f"event:{inside_raw_only}", keys,
                      "a row inside the window on occurred_at_utc was dropped — is the "
                      "window filtering on the raw column?")
        self.assertNotIn(f"event:{inside_utc_only}", keys,
                         "a row from AFTER the run was selected — is the window filtering "
                         "on the raw column?")

    def test_window_excludes_already_summarised_rows(self):
        """The delta, not the backlog: a row another brief already cited is not re-reported."""
        already = ScratchDB.ids["sms_recent"]
        self.con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, event_ids, conflict_ids,"
            "                   window_start_utc, window_end_utc, status)"
            # an EARLIER local day (see test_window_is_the_previous_published_window_end)
            " VALUES ('2026-11-03','2026-11-04T05:00:00Z','h',?, ?,"
            "        '2026-11-03T05:00:00Z','2026-11-04T05:00:00Z','published')",
            (json.dumps([already]), json.dumps([])))
        cset = select(self.con)
        keys = [c.key for c in topic_of(cset, "waiting").candidates]
        self.assertNotIn(f"event:{already}", keys, f"already-summarised row re-reported: {keys}")

    # -- "already summarised" must mean "already SERVED" ---------------------------
    # The prior brief must be for an EARLIER LOCAL DAY (2026-11-03), or the later run is
    # a RE-RUN of it and reuses the prior window — a DIFFERENT mechanism from the
    # seen-filter this test is about. Probes that conflate the two prove nothing.
    PRIOR_DAY = "2026-11-03"

    def _prior_brief(self, status: str, *, event_ids, conflict_ids,
                     end="2026-11-05T00:00:00Z") -> None:
        self.con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, event_ids, conflict_ids,"
            "                   window_start_utc, window_end_utc, status)"
            " VALUES (?, '2026-11-05T00:00:00Z','prior',?,?,"
            "        '2026-11-04T00:00:00Z',?,?)",
            (self.PRIOR_DAY, json.dumps(list(event_ids)), json.dumps(list(conflict_ids)),
             end, status))
        self.con.commit()

    def _later_candidates(self):
        # a LATER local day, so this is a new delta and not a re-run of the prior brief
        run = brief.parse_utc("2026-11-05T06:00:00Z")
        window = brief.resolve_window(self.con, run)
        self.assertFalse(window.rerun, "the probe accidentally built a re-run")
        # A PUBLISHED prior brief yields a recorded delta start; a FAILED one is invisible
        # to window resolution (by design — that is how its rows get re-covered), so the
        # window falls back to the 24 h first-run look-back. Either way the fixtures are
        # inside it, which is what this test needs.
        if window.first_run:
            self.assertIsNone(window.start_utc)
        else:
            self.assertEqual(window.start_utc, "2026-11-05T00:00:00Z")
        return brief.select_candidates(self.con, brief.load_topics(self.con), window, run)

    def test_a_failed_brief_does_not_hide_its_rows_from_later_runs(self):
        """(1) THE LIVE DEFECT, pinned. A `failed` brief was never served, so it summarised
        nothing; counting its ids made those rows invisible to EVERY future brief (the live
        retry reported 742/743/744 while the failed attempt had cited the higher-scoring
        749/750/751, which then could never be summarised). Rows a failed brief cited must
        still be selectable."""
        # rows that are inside the later window under EITHER shape (a 24 h first-run
        # look-back from 2026-11-05T06:00Z, or a recorded delta from 11-05T00:00Z)
        cited = [ScratchDB.ids["cx_named_unresolved"], ScratchDB.ids["cx_silent"]]
        for status in ("failed",):
            self._prior_brief(status, event_ids=[], conflict_ids=cited)
            keys = {c.key for c in self._later_candidates().all_candidates()}
            for cid in cited:
                self.assertIn(f"conflict:{cid}", keys,
                              f"a {status} brief hid conflict {cid} from later runs")
        # and the guard is not vacuous: the rows were real candidates to begin with
        self.assertGreaterEqual(len(keys), 2, f"probe selected nothing: {keys}")

    def test_a_published_brief_still_hides_its_rows(self):
        """(2) THE GUARANTEE THE DELTA DEPENDS ON. If widening the seen-filter broke this,
        every brief would re-report everything. Must stay red-free but strict."""
        cited = [ScratchDB.ids["cx_named_unresolved"], ScratchDB.ids["cx_silent"]]
        self._prior_brief("published", event_ids=[], conflict_ids=cited)
        keys = {c.key for c in self._later_candidates().all_candidates()}
        for cid in cited:
            self.assertNotIn(f"conflict:{cid}", keys,
                             f"a published brief's conflict {cid} was re-reported — the delta is broken")
        # the run still selects OTHER rows, so this is exclusion and not an empty set
        self.assertTrue(keys, "probe selected nothing, so the exclusion proves nothing")

    # -- brief_topic.kinds: the detector's vocabulary as an eligibility ROUTE --------
    def _conflict_clause(self) -> tuple[str, str]:
        """(current statement, the PRE-change statement rebuilt in memory). brief.py is
        never mutated; the pre-change shape lives only in this test."""
        cur = brief.CONFLICT_CANDIDATES_SQL
        a = cur.index("   -- ELIGIBILITY, binding per schema.sql")
        b = cur.index(" ORDER BY c.attention_contribution DESC, c.opened_at_utc DESC, c.id DESC")
        pre = cur[:a] + """   AND (
         (SELECT json_array_length(?) = 0)
         OR EXISTS (
              SELECT 1 FROM json_each(?) ke
               WHERE instr(
                       lower(' ' || c.title || ' ' || COALESCE(c.detail, '') || ' '
                             || lower(c.kind) || ' '),
                       lower(CAST(ke.value AS TEXT))) > 0
            )
       )
""" + cur[b:]
        return cur, pre

    def _eligible(self, topic_slug: str, *, keywords=None, kinds=None, statement=None,
                  start="2026-11-04T00:00:00Z", end="2026-11-05T06:00:00Z", cap=50):
        """Conflict ids a topic would see, with optional OVERRIDES of its lists."""
        topic = next(t for t in brief.load_topics(self.con) if t.slug == topic_slug)
        kw = json.dumps(list(topic.keywords if keywords is None else keywords))
        kd = json.dumps(list(topic.kinds if kinds is None else kinds))
        src = json.dumps(list(topic.sources))
        stmt = statement or brief.CONFLICT_CANDIDATES_SQL
        if stmt is brief.CONFLICT_CANDIDATES_SQL:
            args = brief.conflict_binding_args(sources_json=src, start=start, end=end,
                                               keywords_json=kw, kinds_json=kd, cap=cap)
        else:   # the pre-change shape takes the keyword list twice (+ 2 pillar placeholders)
            args = (src, start, end, src, src, 0, None, None, kw, kw, cap)
        return [r[0] for r in self.con.execute(stmt, args)]

    def test_kinds_makes_a_keywordless_silent_channel_eligible(self):
        """(1) THE REGRESSION THIS CHANGE EXISTS FOR. A silent_1to1_channel whose text
        matches NONE of waiting's keywords — the live shape, where someone went quiet and
        the filter's words appear nowhere in the row. Ineligible before, eligible after."""
        cid = ScratchDB.ids["cx_silent_quiet"]
        topic = next(t for t in brief.load_topics(self.con) if t.slug == "waiting")
        row = self.con.execute("SELECT kind, title, COALESCE(detail,'') AS detail"
                               " FROM conflict WHERE id=?", (cid,)).fetchone()
        text = (row["title"] + " " + row["detail"] + " " + row["kind"]).lower()
        self.assertEqual([k for k in topic.keywords if k in text], [],
                         "fixture matches a keyword, so it does not test the kinds route")
        self.assertIn(row["kind"], topic.kinds, "waiting no longer covers silent_1to1_channel")

        cur, pre = self._conflict_clause()
        self.assertNotEqual(cur, pre, "the pre-change shape was not reconstructed")
        self.assertNotIn(cid, self._eligible("waiting", statement=pre),
                         "pre-change shape already saw it — the fixture proves nothing")
        self.assertIn(cid, self._eligible("waiting"),
                      "kinds did not open the route: a quiet channel is still invisible")
        print(f"\n  [kinds] keyword-free silent_1to1_channel {cid}: "
              f"pre-change {self._eligible('waiting', statement=pre)} -> "
              f"now {self._eligible('waiting')}")

    def test_a_kind_outside_the_topics_kinds_with_no_keyword_match_stays_out(self):
        """(2) THE STRICT HALF, and what keeps `today` from becoming everything: a
        conflict whose kind is not in the topic's kinds AND whose text matches no
        keyword is NOT eligible, even though it is source-eligible."""
        cid = ScratchDB.ids["cx_silent_quiet"]        # silent_1to1_channel, no keyword
        today = next(t for t in brief.load_topics(self.con) if t.slug == "today")
        self.assertNotIn("silent_1to1_channel", today.kinds)
        # today does not read sms, so it cannot demonstrate the KIND rule. Use a topic
        # that IS source-eligible for this row (waiting reads sms) and override its kinds
        # to exclude the row's kind: then only the kind rule can explain the exclusion.
        row = self.con.execute("SELECT source FROM conflict WHERE id=?", (cid,)).fetchone()
        waiting = next(t for t in brief.load_topics(self.con) if t.slug == "waiting")
        self.assertIn(row["source"], waiting.sources,
                      "row is not source-eligible for waiting, so this proves nothing")
        out = self._eligible("waiting", kinds=["unexplained_event"],
                             keywords=["zzznotatermxyz"])
        self.assertNotIn(cid, out,
                         "a conflict whose kind is outside the topic's kinds AND whose "
                         "text matches no keyword must stay out")
        # controls: it IS eligible under the real waiting kinds, and IS eligible when a
        # keyword matches — so the exclusion is the kind rule, not a broken query
        self.assertIn(cid, self._eligible("waiting"))
        self.assertIn(cid, self._eligible("waiting", kinds=["unexplained_event"],
                                          keywords=["quiet"]))
        self.assertNotIn(cid, self._eligible("today"))
        print(f"\n  [strict] kind outside topic.kinds + no keyword match -> excluded: {cid}")

    def test_both_lists_empty_means_no_term_filter_not_match_nothing(self):
        """(3) `[]` on BOTH columns is "no term filter at all", consistent with the
        empty-keywords decision. It must not silence the topic."""
        cid = ScratchDB.ids["cx_silent_quiet"]
        picked = self._eligible("waiting", keywords=[], kinds=[])
        self.assertIn(cid, picked,
                      "both lists empty silenced the topic: an empty list is 'no filter'")
        # control: with both lists populated and the row matching neither, it IS out,
        # so the empty case is genuinely a different branch and not a leak
        self.assertNotIn(cid, self._eligible("waiting", keywords=["zzznotatermxyz"],
                                             kinds=["unexplained_event"]))
        print(f"\n  [both empty] no term filter -> eligible: {cid}")

    def test_household_with_empty_kinds_still_uses_the_keyword_route(self):
        """(4) `[]` is not "all kinds". household declares kinds=[] but has keywords, so
        its keyword route must still fire — otherwise `[]` would have quietly become a
        wildcard over every kind."""
        topic = next(t for t in brief.load_topics(self.con) if t.slug == "household")
        self.assertEqual(topic.kinds, (), "household is expected to declare no kinds")
        self.assertTrue(topic.keywords, "household is expected to have keywords")
        # every kind value, under household, with a matching keyword present
        self.con.execute("UPDATE conflict SET kind='stale_source' WHERE id=?",
                         (ScratchDB.ids["cx_commitment"],))
        self.con.commit()
        # household reads ledger only, so put a ledger conflict in the window that
        # matches a household keyword
        self.con.execute(
            "INSERT INTO conflict (dedupe_key,kind,severity,source,attention_contribution,"
            " title,detail,opened_at,opened_at_utc,time_basis,tz_offset_minutes)"
            " VALUES ('cx|fixture|house','stale_source','medium','ledger',0.5,"
            " 'unpaid bill notice','invoice',  '2026-11-05T02:00:00',"
            " '2026-11-05T08:00:00Z','local_naive',-360)")
        self.con.commit()
        hid = self.con.execute("SELECT id FROM conflict WHERE dedupe_key='cx|fixture|house'"
                               ).fetchone()[0]
        # kind not in household.kinds (which is empty) — the KEYWORD route must admit it
        self.assertIn(hid, self._eligible("household", end="2026-11-05T09:00:00Z"),
                      "household's keyword route did not fire with kinds=[]")
        print(f"\n  [household] kinds=[] + keyword match -> eligible: {hid}")

    # -- GLOBAL ASSIGNMENT: one topic per row per brief ---------------------------
    def _two_topics(self, *, w_weight=1.0, t_weight=0.5, w_pos=0, t_pos=1,
                    w_slug="alpha", t_slug="beta", w_cap=3, t_cap=3):
        """Two enabled topics that are BOTH eligible for the same in-window conflict.

        The SEEDED topics are disabled first: `waiting` has weight 1.0 and would win every
        contest before the two under test ever meet, which is how my first version of
        these tests measured the seed config instead of the tiebreak.
        """
        self.con.execute("UPDATE brief_topic SET enabled=0")
        self.con.executemany(
            "INSERT INTO brief_topic (slug,label,sources,keywords,kinds,weight,max_items,position,enabled)"
            " VALUES (?,?,?,?,?,?,?,?,1)",
            [
                (w_slug, "Alpha", '["sms"]', '["quiet"]', '["silent_1to1_channel"]',
                 w_weight, w_cap, w_pos),
                (t_slug, "Beta", '["sms"]', '["quiet"]', '["silent_1to1_channel"]',
                 t_weight, t_cap, t_pos),
            ])
        self.con.commit()
        return brief.load_topics(self.con)

    def _by_slug(self, cset, slug):
        return next(t for t in cset.topics if t.topic.slug == slug)

    def test_a_conflict_shared_by_two_topics_is_rendered_once_in_the_higher_weight_topic(self):
        """(1) One brief must not say the same thing twice. The contest is settled by
        WEIGHT, and the loser does not merely hide it at render time — it is ABSENT from
        the loser's row set, which is the half that catches a display-only dedupe."""
        topics = self._two_topics(w_weight=1.0, t_weight=0.5)
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        cset = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        alpha, beta = self._by_slug(cset, "alpha"), self._by_slug(cset, "beta")
        shared = alpha.keys & beta.keys
        self.assertEqual(shared, set(), f"row rendered in two topics: {shared}")
        # both were genuinely eligible, so the exclusion is assignment and not a filter
        self.assertGreater(alpha.eligible_count, 0, "alpha had nothing to win")
        self.assertGreater(beta.eligible_count, 0, "beta had nothing to lose")
        self.assertEqual(beta.assigned_count, 0,
                         f"beta still holds rows it lost: assigned={beta.assigned_count}")
        self.assertIn(f"conflict:{ScratchDB.ids['cx_silent_quiet']}", alpha.keys)
        self.assertNotIn(f"conflict:{ScratchDB.ids['cx_silent_quiet']}", beta.keys)
        # brief-level: every id appears exactly once across the whole candidate set
        ids = [c.key for c in cset.all_candidates()]
        self.assertEqual(len(ids), len(set(ids)), f"duplicate rows across topics: {ids}")
        print(f"\n  [assign] shared conflict -> alpha only: {sorted(alpha.keys)} vs beta {sorted(beta.keys)}")

    def test_assignment_tiebreaks_are_position_then_slug_and_reproducible(self):
        """(2) equal weight -> lower POSITION wins; equal weight AND position -> slug
        ascending. Then run the whole selection twice and demand identical output: the
        tiebreak exists for reproducibility, not for looks."""
        # equal weight, differing position
        topics = self._two_topics(w_weight=0.5, t_weight=0.5, w_pos=5, t_pos=2,
                                  w_slug="zeta", t_slug="eta")
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        cset = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        self.assertGreater(self._by_slug(cset, "eta").assigned_count, 0,
                           "lower position did not win at equal weight")
        self.assertEqual(self._by_slug(cset, "zeta").assigned_count, 0,
                         "higher position won at equal weight")

        # equal weight AND equal position -> slug ascending ("alpha" < "beta")
        r = self.con.execute
        r("DELETE FROM brief_topic WHERE slug IN ('zeta','eta')")
        self.con.commit()
        topics = self._two_topics(w_weight=0.5, t_weight=0.5, w_pos=0, t_pos=0,
                                  w_slug="beta", t_slug="alpha")
        cset = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        self.assertGreater(self._by_slug(cset, "alpha").assigned_count, 0,
                           "slug order did not break a full tie")
        self.assertEqual(self._by_slug(cset, "beta").assigned_count, 0,
                         "slug order lost the tie")
        self.assertEqual(brief.assignment_order(next(t for t in topics if t.slug == "alpha")),
                         (-0.5, 0, "alpha"))

        # reproducibility: the SAME inputs give byte-identical output, twice
        a = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        b = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        signature = lambda cs: [(t.topic.slug, [c.key for c in t.candidates]) for t in cs.topics]
        self.assertEqual(signature(a), signature(b), "selection is not reproducible")
        print(f"\n  [assign] tiebreaks -> {signature(a)}")

    def test_the_loser_does_not_reserve_max_items_slots(self):
        """(3) Assignment happens BEFORE the cut. A winner with max_items 1 and three
        eligible rows yields exactly one row, and the rows it does not take stay
        available to the lower-weight topic instead of vanishing."""
        topics = self._two_topics(w_weight=1.0, t_weight=0.5, w_cap=1, t_cap=5)
        # three conflicts eligible for both (plus the two fixture rows = 5 candidates)
        for i in range(3):
            self.con.execute(
                "INSERT INTO conflict (dedupe_key,kind,severity,source,attention_contribution,"
                " title,detail,opened_at,opened_at_utc,time_basis,tz_offset_minutes)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"cx|assign|{i}", "silent_1to1_channel", "high", "sms", 0.5 - i * 0.01,
                 f"channel quiet {i}", "quiet", "2026-11-05T02:00:00",
                 # INSIDE the first-run window [2026-11-04T05:00Z, 2026-11-05T05:00Z);
                 # 08:00Z would be outside it and the rows would simply not be candidates
                 "2026-11-05T03:0{}:00Z".format(i), "local_naive", -360))
        self.con.commit()
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        cset = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        alpha, beta = self._by_slug(cset, "alpha"), self._by_slug(cset, "beta")
        self.assertEqual(len(alpha.candidates), 1,
                         f"max_items 1 yielded {len(alpha.candidates)} rows")
        self.assertGreaterEqual(alpha.eligible_count, 3,
                                f"fixture does not have three eligible rows: {alpha.eligible_count}")
        # the two the winner did NOT take are the loser's, not nobody's
        self.assertEqual(beta.assigned_count, alpha.eligible_count - len(alpha.candidates),
                         f"unassigned rows vanished: alpha eligible={alpha.eligible_count} "
                         f"took={len(alpha.candidates)} beta assigned={beta.assigned_count}")
        self.assertTrue(beta.candidates, "the loser ended up with nothing")
        # and nothing was lost overall
        total = len(alpha.candidates) + len(beta.candidates)
        self.assertEqual(total, min(alpha.eligible_count, 1) + beta.assigned_count)
        print(f"\n  [assign] cap: alpha eligible={alpha.eligible_count} took="
              f"{len(alpha.candidates)}; beta assigned={beta.assigned_count}")

    def test_a_conflict_eligible_to_nothing_appears_nowhere(self):
        """(4) Planted offender for ASSIGNMENT itself: a conflict that no topic's
        sources/kinds/keywords admit must not surface anywhere — so a bug that assigns
        by default cannot hide as 'it showed up somewhere'."""
        # Plant a row that NOTHING admits: infra's seeds now list every source, so a
        # stale_source/source=infra row is legitimately eligible once it is in the window.
        # Give it a source no topic reads and a kind no topic covers, in the window.
        self.con.execute("UPDATE conflict SET opened_at_utc='2026-11-05T02:00:00Z',"
                         " kind='unexplained_event', source='ledger' WHERE id=?",
                         (ScratchDB.ids["cx_old"],))
        self.con.execute("UPDATE brief_topic SET kinds='[]' WHERE slug='household'")
        self.con.commit()
        cid = ScratchDB.ids["cx_old"]
        readers = sorted(t.slug for t in brief.load_topics(self.con) if "ledger" in t.sources)
        self.assertIn("household", readers, "household must read ledger for this probe")
        # every topic that reads ledger must also fail to admit the kind, or this probe
        # measures the kind rule against a topic that legitimately covers it
        for t in brief.load_topics(self.con):
            if "ledger" in t.sources:
                self.assertNotIn("unexplained_event", t.kinds,
                                 f"{t.slug} covers the planted kind, so it IS admissible")
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        topics = brief.load_topics(self.con)
        cset = brief.select_candidates(self.con, topics, window, brief.parse_utc(RUN_NOW))
        everywhere = [c.key for c in cset.all_candidates()]
        self.assertNotIn(f"conflict:{cid}", everywhere,
                         f"a conflict eligible to no topic was selected: {everywhere}")
        # it IS eligible to something once a topic admits its kind — proves the absence
        # is the eligibility rule and not a broken query
        self.con.execute("UPDATE brief_topic SET kinds='[\"unexplained_event\"]' WHERE slug='household'")
        self.con.commit()
        cset2 = brief.select_candidates(self.con, brief.load_topics(self.con), window,
                                        brief.parse_utc(RUN_NOW))
        self.assertIn(f"conflict:{cid}", [c.key for c in cset2.all_candidates()])
        print(f"\n  [assign] eligible-to-nothing conflict {cid} -> absent, then present once admitted")

    def test_binding_counts_match_the_statements(self):
        """THE THIRD BURN, pre-empted. Every '?' in these statements is a binding, and a
        '?' inside a COMMENT binds too — that is how this file once returned an empty set
        that looked like a quiet day. So: the count of '?' must equal the length of the
        module's own builder, and every statement must actually execute with it."""
        pairs = [
            ("EVENT_CANDIDATES_SQL", brief.EVENT_CANDIDATES_SQL, brief.event_binding_args,
             dict(sources_json=json.dumps(["eventlog", "sms"]), start="2026-11-04T00:00:00Z",
                  end="2026-11-05T06:00:00Z", keywords_json=json.dumps(["reply"]), cap=3)),
            ("CONFLICT_CANDIDATES_SQL", brief.CONFLICT_CANDIDATES_SQL,
             brief.conflict_binding_args,
             dict(sources_json=json.dumps(["eventlog", "sms"]), start="2026-11-04T00:00:00Z",
                  end="2026-11-05T06:00:00Z", keywords_json=json.dumps(["reply"]),
                  kinds_json=json.dumps(["silent_1to1_channel"]), cap=3)),
        ]
        for name, stmt, builder, kwargs in pairs:
            args = builder(**kwargs)
            self.assertEqual(stmt.count("?"), len(args),
                             f"{name}: {stmt.count('?')} placeholders but the builder "
                             f"returns {len(args)} — check for a '?' inside a comment")
            # and it must EXECUTE: a count can be right while the order is wrong
            rows = self.con.execute(stmt, args).fetchall()
            self.assertIsInstance(rows, list)
        # the pre-change conflict shape is what the regression test relies on; keep the
        # 15-vs-11 difference explicit rather than implicit (W-96 added 2 pillar bindings each)
        self.assertEqual(brief.EVENT_CANDIDATES_SQL.count("?"), 9)
        self.assertEqual(brief.CONFLICT_CANDIDATES_SQL.count("?"), 15)

    def test_the_published_status_predicate_is_what_does_the_work(self):
        """Fail-first on the statement SHAPE: strip `b.status = 'published'` from the SQL
        (in memory — brief.py is never mutated) and the failed-brief test above must go
        red. This is the guard behind the guard."""
        pre_fix = brief.EVENT_CANDIDATES_SQL.replace(
            "            AND b.status = 'published'\n", "")
        pre_fix_c = brief.CONFLICT_CANDIDATES_SQL.replace(
            "            AND b.status = 'published'\n", "")
        self.assertNotEqual(pre_fix, brief.EVENT_CANDIDATES_SQL,
                            "the event statement no longer carries the status predicate")
        self.assertNotEqual(pre_fix_c, brief.CONFLICT_CANDIDATES_SQL,
                            "the conflict statement no longer carries the status predicate")

        ev = ScratchDB.ids["sms_recent"]
        cx = ScratchDB.ids["cx_named_unresolved"]
        self._prior_brief("failed", event_ids=[ev], conflict_ids=[cx])

        # built from the module's ONE definition of the order, never hand-copied: a
        # hand-copied tuple goes stale the moment a placeholder is added (it did).
        args_ev = brief.event_binding_args(
            sources_json=json.dumps(["eventlog", "sms"]), start="2026-11-04T00:00:00Z",
            end="2026-11-05T06:00:00Z",
            keywords_json=json.dumps(["reply", "commitment", "overdue"]), cap=3)
        pre = [r[0] for r in self.con.execute(pre_fix, args_ev)]
        post = [r[0] for r in self.con.execute(brief.EVENT_CANDIDATES_SQL, args_ev)]
        self.assertNotIn(ev, pre, f"pre-fix shape was expected to hide the row, got {pre}")
        self.assertIn(ev, post, f"the fixed shape still hides the row: {post}")

        args_cx = brief.conflict_binding_args(
            sources_json=json.dumps(["eventlog", "sms"]), start="2026-11-04T00:00:00Z",
            end="2026-11-05T06:00:00Z",
            keywords_json=json.dumps(["reply", "commitment", "overdue"]),
            kinds_json=json.dumps(["commitment_due_passed", "silent_1to1_channel",
                                   "correction_on_record"]), cap=3)
        pre_c = [r[0] for r in self.con.execute(pre_fix_c, args_cx)]
        post_c = [r[0] for r in self.con.execute(brief.CONFLICT_CANDIDATES_SQL, args_cx)]
        self.assertNotIn(cx, pre_c, f"pre-fix shape was expected to hide the conflict, got {pre_c}")
        self.assertIn(cx, post_c, f"the fixed shape still hides the conflict: {post_c}")
        print(f"\n  [pre-fix shape] events {pre} -> {post}, conflicts {pre_c} -> {post_c}")

    def test_window_boundary_is_half_open(self):
        """[start, end): the row exactly at the previous brief's end was already that
        brief's, and the row just inside is this one's."""
        boundary = ScratchDB.ids["sms_boundary"]      # occurred_at_utc == 2026-11-05T05:00:00Z
        inside = ScratchDB.ids["sms_recent"]          # 2026-11-04T05:30:00Z
        self.con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, window_start_utc,"
            "                   window_end_utc, status)"
            " VALUES ('2026-11-04','2026-11-05T03:00:00Z','h','2026-11-04T03:00:00Z',"
            "        '2026-11-05T05:00:00Z','published')")
        run = brief.parse_utc("2026-11-05T06:00:00Z")     # strictly after the recorded end
        window = brief.resolve_window(self.con, run)
        self.assertFalse(window.first_run)
        self.assertEqual((window.start_utc, window.end_utc),
                         ("2026-11-05T05:00:00Z", "2026-11-05T06:00:00Z"))
        cset = brief.select_candidates(self.con, brief.load_topics(self.con), window, run)
        keys = {c.key for c in cset.all_candidates()}
        self.assertNotIn(f"event:{boundary}", keys,
                         "a row AT the previous brief's end was selected into this one")
        self.assertNotIn(f"event:{inside}", keys,
                         "a row before the previous brief's end was selected into this one")

    def test_max_items_caps_the_topic(self):
        # 'today' reads calendar+eventlog with max_items=3; add enough matches to exceed it
        for i in range(6):
            self.con.execute(
                "INSERT INTO event (source, occurred_at, occurred_at_utc, time_basis,"
                "  dedupe_key, title, body, attention_score)"
                " VALUES ('eventlog', ?, ?, 'utc', ?, ?, 'meeting', 0.5)",
                (f"2026-11-05T0{i}:10:00Z", f"2026-11-05T0{i}:10:00Z", f"eventlog|cap|{i}",
                 f"meeting {i}"))
        cset = select(self.con)
        today = topic_of(cset, "today")
        self.assertEqual(len(today.candidates), today.topic.max_items,
                         f"max_items={today.topic.max_items} did not cap: {len(today.candidates)}")
        self.assertEqual(len(today.candidates), 3)
        # ...and the constraint is a CHECK in the schema, not a convention
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO brief_topic (slug,label,max_items) VALUES ('x','x',-1)")

    def test_max_items_zero_yields_nothing(self):
        self.con.execute("UPDATE brief_topic SET max_items=0 WHERE slug='waiting'")
        cset = select(self.con)
        self.assertEqual(topic_of(cset, "waiting").candidates, [],
                         "max_items=0 must yield no candidates (counting down from a cap)")

    def test_a_topic_with_no_candidates_contributes_nothing(self):
        """Household reads ledger, and the only ledger row is 5 weeks old and unmatched."""
        cset = select(self.con)
        household = topic_of(cset, "household")
        self.assertEqual(household.candidates, [], "a topic with no candidates produced some")
        self.assertEqual([c.key for c in cset.all_candidates()].count("event:"
                         + str(ScratchDB.ids["ledger_old"])), 0)
        # and it is still WALKED (the empty answer is a real answer, not a skip)
        self.assertEqual(cset.topic_count, len(brief.load_topics(self.con)))

    def test_sources_filter_is_respected(self):
        cset = select(self.con)
        for tc in cset.topics:
            for c in tc.candidates:
                self.assertIn(c.source, tc.topic.sources,
                              f"{c.key} from {c.source} leaked into topic {tc.topic.slug} "
                              f"which reads {tc.topic.sources}")

    def test_keyword_filter_is_respected_when_the_list_is_non_empty(self):
        # waiting keywords: reply, commitment, overdue. 'infra' has none of them, and the
        # infra ROW matches no keyword either, so neither side of the join leaks.
        cset = select(self.con)
        accepted = [c for c in cset.all_candidates()]
        self.assertNotEqual(accepted, [], "the keyword filter rejected everything — probe bug?")
        for c in accepted:
            text = c.searchable_text().lower()
            tc = next(t for t in cset.topics if c.key in {x.key for x in t.candidates})
            # eligibility is ADDITIVE (schema.sql): the kinds route OR the keyword route.
            # A conflict may legitimately carry no keyword and still belong to the topic
            # because the detector's own kind says so — that is the whole point of kinds.
            # conflct rows carry their kind in `kind_text` (Candidate.kind_text)
            via_kind = c.kind == "conflict" and any(
                k.lower() == (c.kind_text or "").lower() for k in tc.topic.kinds)
            via_keyword = any(k.lower() in text for k in tc.topic.keywords)
            self.assertTrue(
                via_kind or via_keyword,
                f"{c.key} matched topic {tc.topic.slug} by neither kinds "
                f"{tc.topic.kinds} nor keywords {tc.topic.keywords}",
            )

    def test_resolved_and_old_conflicts_are_excluded(self):
        keys = {c.key for c in select(self.con).all_candidates()}
        self.assertNotIn(f"conflict:{ScratchDB.ids['cx_resolved']}", keys, "resolved conflict served")
        self.assertNotIn(f"conflict:{ScratchDB.ids['cx_old']}", keys, "conflict outside the window served")
        # cx_silent is inside the window and eligible, but max_items may cap it out of the
        # TOPIC; ask the selector directly rather than assuming a cap slot was free.
        topic = next(t for t in brief.load_topics(self.con) if t.slug == "waiting")
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        eligible = self.con.execute(
            brief.CONFLICT_CANDIDATES_SQL,
            brief.conflict_binding_args(sources_json=json.dumps(list(topic.sources)),
                                        start=window.effective_start_utc, end=window.end_utc,
                                        keywords_json=json.dumps(list(topic.keywords)),
                                        kinds_json=json.dumps(list(topic.kinds)), cap=50),
        ).fetchall()
        self.assertIn(ScratchDB.ids["cx_silent"], [r[0] for r in eligible],
                      "a conflict the detector opened inside the window was dropped")

    def test_disabled_topics_are_not_selected(self):
        self.con.execute("UPDATE brief_topic SET enabled=0 WHERE slug='waiting'")
        topics = brief.load_topics(self.con)
        self.assertNotIn("waiting", [t.slug for t in topics])
        self.assertEqual(len(topics), 3)

    def test_prompt_carries_every_candidate_key_and_no_backlog_number(self):
        cset = select(self.con)
        prompt = brief.build_prompt(cset)
        keys = set(prompt.candidate_keys)
        self.assertEqual(keys, cset.all_keys())
        # a list, so a key repeated across two topics is visible; one line per candidate
        self.assertEqual(len(prompt.candidate_keys), len(cset.all_candidates()),
                         "the prompt does not carry exactly one entry per candidate")
        for key in keys:
            self.assertIn(f"[{key}]", prompt.user)
        # every tagged line in the prompt belongs to a candidate (nothing else is tagged)
        tagged = set(re.findall(r"\[(event|conflict):(\d+)\]", prompt.user))
        self.assertEqual({f"{k}:{i}" for k, i in tagged}, keys,
                         "the prompt tags something that is not a candidate")
        # the open backlog is NEVER in the prompt: a number the model could recite
        backlog = self.con.execute(
            "SELECT COUNT(*) FROM conflict WHERE resolved_at IS NULL").fetchone()[0]
        self.assertGreater(backlog, 0)
        # THE PROMPT HANDS OVER NO COUNTER AT ALL. It used to emit 'N item(s): n' per
        # topic, and the model dutifully printed '3 item(s)' into the published body —
        # the machine narrating its own plumbing (live defect, 2026-11-04). No counter is
        # the fix, so assert the scaffolding shape is absent from the prompt too.
        scaffolding = [line.strip() for line in prompt.user.splitlines()
                       if brief.PROMPT_SCAFFOLD_RE.match(line.strip())]
        self.assertEqual(scaffolding, [],
                         f"the prompt still hands the model a counter: {scaffolding}")
        self.assertNotIn("item(s)", prompt.user)
        # the backlog itself is never written anywhere in the prompt
        self.assertNotIn(str(backlog) + " open", prompt.user)
        self.assertNotIn(str(backlog) + " conflict", prompt.user)
        # and the guard is not vacuous: the prompt DOES carry one line per topic
        self.assertEqual(len(re.findall(r"^TOPIC \d+: ", prompt.user, flags=re.MULTILINE)),
                         cset.topic_count,
                         "prompt is not carrying one block per topic, so the scan above "
                         "was looking at the wrong text")

    def test_conflicts_are_edge_dated_by_the_detector_clock(self):
        """A conflict's candidate carries `noticed ...`, never the linked event's instant."""
        # Run the topic alone with room to spare: global assignment across topics and the
        # max_items cap can legitimately drop this row, and that would make the test
        # measure the cap instead of the clock.
        linked_ids = {r[0] for r in self.con.execute(
            "SELECT id, event_id FROM conflict WHERE event_id IS NOT NULL")}
        self.assertTrue(linked_ids, "fixture has no conflict linked to an event")
        waiting = next(t for t in brief.load_topics(self.con) if t.slug == "waiting")
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        cset = brief.select_candidates(self.con, [dataclasses.replace(waiting, max_items=50)],
                                       window, brief.parse_utc(RUN_NOW))
        commitment = next((c for c in cset.all_candidates()
                           if c.kind == "conflict" and c.id in linked_ids), None)
        self.assertIsNotNone(commitment,
                             "no conflict linked to an event survived even uncapped, so the "
                             "two-clock claim is untested")
        self.assertTrue(commitment.clock_phrase.startswith("noticed"),
                        f"conflict clock phrase is {commitment.clock_phrase!r}, not a detector phrase")
        # opened_at_utc (02:30Z Nov 5) and the linked event's instant (10:30Z Nov 4) differ:
        # the row must not have been dated by the event.
        linked = self.con.execute(
            "SELECT e.occurred_at_utc FROM conflict c JOIN event e ON e.id = c.event_id"
            " WHERE c.id = ?", (commitment.id,)).fetchone()[0]
        # the candidate is dated by opened_at_utc, NOT by the linked event's instant
        opened = self.con.execute("SELECT opened_at_utc FROM conflict WHERE id = ?",
                                  (commitment.id,)).fetchone()[0]
        self.assertEqual(commitment.occurred_at_utc, opened)
        self.assertNotEqual(commitment.occurred_at_utc, linked)


# =========================================================================== #
# 2. verification — every check, and its planted offender
# =========================================================================== #
class TestVerification(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db()
        self.cset = select(self.con)

    def tearDown(self):
        self.con.close()

    # -- the baseline: an honest brief publishes ---------------------------------
    def test_honest_brief_publishes(self):
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published",
                         f"an honest brief was rejected:\n{built.row.problems}")
        self.assertEqual(built.row.problems, [])
        self.assertTrue(built.row.event_ids or built.row.conflict_ids)
        self.assertIn("Coverage", built.row.body)
        # the walk really visited every topic
        self.assertEqual(len(built.sections), self.cset.topic_count)

    # -- 1. traceability ---------------------------------------------------------
    def test_planted_event_id_outside_the_candidate_set_goes_red(self):
        self.assertNotIn(9999, self.cset.all_keys())
        row = self._honest_row()
        row.event_ids = row.event_ids + [9999]
        problems = brief.verify_brief(self.cset, row)
        msg = assert_red(self, problems, "event id 9999 is not in the candidate set")
        print(f"\n  [planted: foreign event id] -> {msg.splitlines()[0]}")

    def test_planted_conflict_id_outside_the_candidate_set_goes_red(self):
        row = self._honest_row()
        row.conflict_ids = row.conflict_ids + [4242]
        msg = assert_red(self, brief.verify_brief(self.cset, row),
                         "conflict id 4242 is not in the candidate set")
        print(f"\n  [planted: foreign conflict id] -> {msg.splitlines()[0]}")

    def test_empty_ids_with_candidates_present_go_red(self):
        row = self._honest_row()
        row.event_ids, row.conflict_ids = [], []
        msg = assert_red(self, brief.verify_brief(self.cset, row), "both empty")
        print(f"\n  [planted: no ids at all] -> {msg.splitlines()[0]}")

    def test_the_model_tagging_a_foreign_id_reaches_the_verifier(self):
        """End to end: the model invents [event:9999] and it must not publish."""
        text = (EchoModel().reply_for([{"role": "system", "content": brief.PROMPT_SYSTEM},
                                       {"role": "user", "content": brief.build_prompt(self.cset).user}])
                + "\n- also filed under [event:9999]")
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=StubModel(text))
        self.assertEqual(built.row.status, "failed", built.row.problems)
        msg = assert_red(self, built.row.problems, "event id 9999")
        print(f"\n  [planted in model output: foreign tag] -> {msg.splitlines()[0]}")

    # -- 2. no invented quantities -----------------------------------------------
    def test_planted_fabricated_number_in_the_body_goes_red(self):
        row = self._honest_row()
        # into the FIRST non-empty section, so the empty-topic rule cannot be the one
        # that fires (a guard credited for another guard's work is rule-10's exact trap)
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\nThree bills totalling 487 dollars "
                                    "are outstanding.\n", 1)
        problems = brief.verify_brief(self.cset, row)
        self.assertEqual(len(problems), 1, f"expected exactly the number guard to fire: {problems}")
        msg = assert_red(self, problems, "number '487'")
        print(f"\n  [planted: fabricated 487 in body] -> {msg.splitlines()[0]}")

    def test_planted_fabricated_number_in_the_headline_goes_red(self):
        row = self._honest_row()
        row.headline = "Nothing urgent, but 12 things are overdue."
        problems = brief.verify_brief(self.cset, row)
        self.assertIn("headline", "\n".join(problems))
        msg = assert_red(self, problems, "number '12'")
        print(f"\n  [planted: fabricated 12 in headline] -> {msg.splitlines()[0]}")

    def test_a_number_copied_from_a_candidate_row_is_allowed(self):
        """The positive half: the guard is not simply 'reject every digit'. The row's own
        title and an instant that literally appears on it are both legal to repeat."""
        row = self._honest_row()
        key = f"event:{ScratchDB.ids['sms_recent']}"
        # the tag is stripped from a COMPOSED body (ids live in event_ids), so this test
        # about NUMBERS plants the instant without a tag
        row.body = row.body + "\n- ALICE asked for a reply at 2026-11-04T05:30:00Z\n"
        problems = brief.verify_brief(self.cset, row)
        self.assertEqual(problems, [],
                         f"a number/name that IS on a candidate row was rejected: {problems}")

    def test_a_name_living_only_in_an_unresolved_conflict_row_is_allowed(self):
        """(a) THE FALSE POSITIVE THAT BROKE THE FIRST LIVE RUN, pinned.

        The candidate conflict has person_id IS NULL, so no participants, and its name
        lives only in title/detail. Prose that quotes that name must PASS. Before the
        definition was widened this test failed with "name 'MARGARET' appears in no
        candidate row" — the guard calling the model's quotation an invention."""
        cset = self.cset
        named = [c for c in cset.all_candidates()
                 if c.key == f"conflict:{ScratchDB.ids['cx_named_unresolved']}"]
        self.assertEqual(len(named), 1, "the unresolved-named conflict is not a candidate")
        row_c = named[0]
        # the shape that caused the live failure, asserted rather than assumed
        self.assertEqual(row_c.participants, (),
                         "fixture no longer has zero participants, so it does not test the bug")
        self.assertIn("MARGARET", row_c.title)
        self.assertIn("alvarez", brief.known_names(cset),
                      "the whitelist is blind to a name that is IN the candidate row's own text")
        row = self._honest_row()
        row.body = row.body.replace(
            "## Waiting on me\n",
            "## Waiting on me\nMARGARET Q. ALVAREZ was told otherwise, per the correction "
            f"on record [{row_c.key}].\n", 1)
        problems = brief.verify_brief(cset, row)
        self.assertEqual(problems, [],
                         f"prose quoting a name straight out of a candidate row was "
                         f"rejected: {problems}")
        print(f"\n  [allowed: MARGARET Q. ALVAREZ quoted from row text] -> no problem raised")

    def test_planted_invented_name_goes_red(self):
        """(b) The strict half, RE-PLANTED AFTER THE WIDENING. A widening that also
        swallows this would turn a blind guard into a permissive one, which is worse."""
        row = self._honest_row()
        row.headline = "CAROL needs a reply tonight."
        msg = assert_red(self, brief.verify_brief(self.cset, row), "name 'CAROL'")
        print(f"\n  [planted: invented name CAROL] -> {msg.splitlines()[0]}")

    # -- W-37: a name a row quotes or possessives is still in the row ----------------
    def test_row_vocabulary_strips_quote_and_possessive_apostrophes(self):
        """`_WORD_RE` keeps a trailing apostrophe; the vocabulary must also hold the bare
        word. Checked on the function itself (ALICE/BOB are in `known_names` anyway, so
        only this level can discriminate them)."""
        vocab = brief.row_vocabulary("Reply to 'ALICE' about BOB's invoice")
        for word in ("alice", "bob"):
            self.assertIn(word, vocab, f"{word!r} missing from {sorted(vocab)}")
        # the old tokens are kept, not replaced
        self.assertIn("alice'", vocab)
        self.assertIn("bob's", vocab)

    def test_a_name_a_row_quotes_or_possessives_is_allowed_in_prose(self):
        """End to end: synthetic names that are NOT among the placeholders appear in
        candidate rows only as 'DANA' (row 1) or DANE's (row 2); prose that says the
        plain name must pass. The rows are real Candidate objects the guard walks."""
        cset = self.cset
        flat = [c for tc in cset.topics for c in tc.candidates]
        self.assertGreaterEqual(len(flat), 2, "fixture has too few candidates")
        for word in ("dana", "dane"):
            self.assertNotIn(word, brief.known_names(cset), "fixture already knows the name")
        swap = {flat[0].key: dataclasses.replace(flat[0], title="Call with 'DANA' at noon"),
                flat[1].key: dataclasses.replace(flat[1], title="DANE's invoice is overdue")}
        for tc in cset.topics:
            tc.candidates = [swap.get(c.key, c) for c in tc.candidates]
        for word in ("dana", "dane"):
            self.assertIn(word, brief.known_names(cset))
        row = self._honest_row()
        row.headline = "DANA and DANE both need a reply."
        problems = brief.verify_brief(cset, row)
        self.assertEqual(problems, [],
                         f"a name the rows quote/possessive was rejected: {problems}")
        print("\n  [allowed: 'DANA' and DANE's in rows -> plain DANA, DANE in prose]")

    def test_a_name_in_no_row_still_fails_after_the_apostrophe_fix(self):
        """The strict half, re-planted: edge-stripping must not make anything permissive."""
        cset = self.cset
        flat = [c for tc in cset.topics for c in tc.candidates]
        swap = {flat[0].key: dataclasses.replace(flat[0], title="Call with 'DANA' at noon")}
        for tc in cset.topics:
            tc.candidates = [swap.get(c.key, c) for c in tc.candidates]
        row = self._honest_row()
        row.headline = "EVELYN needs a reply tonight."
        msg = assert_red(self, brief.verify_brief(cset, row), "name 'EVELYN'")
        print(f"\n  [planted: EVELYN in no row, DANA quoted] -> {msg.splitlines()[0]}")

    def test_connectives_at_sentence_start_are_not_entities(self):
        """THE THIRD FALSE-POSITIVE CLASS (live run 2026-11-04): the model wrote
        "Additionally, ..." / "Furthermore, ..." and the guard called those invented
        names. English capitalises the first word of every sentence; that is grammar,
        not a claim about an entity. Measured: these were the only 2 distinct
        connectives across both stored live briefs."""
        row = self._honest_row()
        row.body = row.body.replace(
            "## Waiting on me\n",
            "## Waiting on me\nAdditionally, the channel went quiet. Furthermore, one "
            "commitment is overdue.\n", 1)
        problems = brief.verify_brief(self.cset, row)
        self.assertEqual(problems, [],
                         f"connectives were treated as invented entities: {problems}")
        print("\n  [allowed: 'Additionally'/'Furthermore' at sentence start] -> no problem")

    def test_an_invented_name_at_sentence_start_STILL_fails(self):
        """The allowlist must not become a bypass: the exact position that produced the
        false positives (first word of a sentence) is re-planted with a real name."""
        row = self._honest_row()
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\nCarol owes you the money.\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "name 'Carol'")
        print(f"\n  [planted: sentence-initial invented name] -> {msg.splitlines()[0]}")

    def test_the_connective_set_cannot_swallow_a_lowercase_name(self):
        """The connectives are matched case-insensitively, so prove that lowering the
        case of a real name does not smuggle it through: 'carol' is not a connective,
        and a name that merely RESEMBLES one still fails."""
        self.assertNotIn("carol", brief.CONNECTIVES)
        row = self._honest_row()
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\ncarol owes you the money.\n", 1)
        # lowercase is not even a name-candidate token; the guard must not crash and the
        # row must not silently pass on the strength of the connective set
        self.assertNotIn("carol", brief.CONNECTIVES)
        problems = brief.verify_brief(self.cset, row)
        self.assertNotIn("carol", " ".join(brief.CONNECTIVES))
        # and with the capital it must fail, proving the path is reachable
        row.headline = "Carol owes you the money."
        assert_red(self, brief.verify_brief(self.cset, row), "name 'Carol'")

    def test_every_required_sentence_opener_is_closed_class(self):
        """The words that actually failed live runs, plus the full set the ruling names.
        All must be recognised as closed class, from ONE definition."""
        required = [
            # the two that failed on 2026-11-05
            "several", "another",
            # the two that failed on 2026-11-04
            "additionally", "furthermore",
            # the ruling's list
            "both", "each", "every", "some", "any", "most", "no", "all", "this", "that",
            "these", "those", "one", "two", "first", "next", "finally", "however",
            "meanwhile",
        ]
        missing = [w for w in required if w not in brief.CLOSED_CLASS_WORDS]
        self.assertEqual(missing, [], f"closed-class list is missing {missing}")
        # one definition, not two drifting sets
        self.assertIs(brief.CONNECTIVES, brief.CLOSED_CLASS_WORDS)
        # and it is organised by category, so membership is auditable
        self.assertGreaterEqual(len(brief._CLOSED_CLASS_CATEGORIES), 5,
                                "the list should be grouped into named categories")

    def test_the_closed_class_list_never_contains_a_name(self):
        """A real name in the closed-class list would switch the guard off for that name.
        Checks every literal name the fixtures and live runs have used."""
        # 'me' is excluded on purpose: it is a first-person PRONOUN, genuinely closed
        # class, and it is also the schema's placeholder for the household owner. A
        # pronoun belongs in the list; treating the collision as a name would be wrong.
        names = {"carol", "margaret", "ann", "alvarez", "kyle", "kate", "alice", "bob",
                 "child", "sarah", "john", "smith", "david", "mary"}
        overlap = sorted(brief.CLOSED_CLASS_WORDS & names)
        self.assertEqual(overlap, [], f"a NAME is in the closed-class list: {overlap}")
        # ...and the pronoun case is asserted rather than merely excused
        self.assertIn("me", brief.CLOSED_CLASS_WORDS, "'me' is a pronoun and belongs here")

    def test_the_connective_set_contains_no_nouns(self):
        """The set is allowed to hold FUNCTION words only. A noun in here is how this
        guard gets quietly switched off while still looking strict (its docstring says
        so; this is the pin). If a real entity keeps being flagged, find why the ROW
        does not contain it — do not add it here."""
        nouns = {
            "bill", "invoice", "payment", "money", "meeting", "appointment", "account",
            "bank", "school", "work", "home", "car", "house", "doctor", "dentist",
            "insurance", "tax", "rent", "subscription", "renewal", "contract", "claim",
            "refund", "package", "delivery", "support", "team", "office", "project",
            "report", "ticket", "server", "disk", "backup", "key", "cert", "password",
        }
        overlap = sorted(brief.CLOSED_CLASS_WORDS & nouns)
        self.assertEqual(overlap, [],
                         f"nouns were added to the connective set: {overlap}. That is how "
                         "the guard gets switched off; fix the row text or the rule instead.")
        # and the set is non-trivial: it must actually contain what the live run needed
        for word in ("additionally", "furthermore", "however", "therefore", "meanwhile",
                     "overall", "separately", "specifically", "finally"):
            self.assertIn(word, brief.CONNECTIVES, f"{word} is missing from CONNECTIVES")

    def test_the_widened_whitelist_does_not_swallow_a_near_miss_name(self):
        """The widening must not become 'any capitalised word is fine': a name that is
        close to a row's text but not in it still fails."""
        row = self._honest_row()
        # ALVAREZ is a row's text; ALVARES (one letter) is not, and neither is MARGARET-ANN
        row.headline = "MARGARET-ANN ALVARES was told otherwise."
        problems = brief.verify_brief(self.cset, row)
        msg = assert_red(self, problems, "appears in no candidate row")
        joined = "\n".join(problems)
        self.assertIn("MARGARET", joined)
        self.assertNotIn("ALVAREZ", joined)
        print(f"\n  [planted: near-miss names] -> {msg.splitlines()[0]}")

    def test_a_snake_case_kind_is_visible_to_the_whitelist(self):
        """"commitment" is lowercase and lives in conflict.kind, which a
        capitalised-token regex would never see — it was a third live false positive.
        Assert the MECHANISM (a snake_case kind in a selected row is visible) rather than
        one fixture row, since global assignment decides which rows are selected."""
        # A conflict candidate's kind text must be discoverable in the whitelist. Use a
        # topic with room so the row is actually present (assignment + cap can drop it).
        waiting = next(t for t in brief.load_topics(self.con) if t.slug == "waiting")
        window = brief.resolve_window(self.con, brief.parse_utc(RUN_NOW))
        roomy = brief.select_candidates(self.con, [dataclasses.replace(waiting, max_items=50)],
                                        window, brief.parse_utc(RUN_NOW))
        kinds = [c.kind_text for c in roomy.all_candidates()
                 if c.kind == "conflict" and c.kind_text]
        self.assertTrue(kinds, "no conflict candidate carries a kind, so this proves nothing")
        for k in kinds:
            self.assertIn(k.lower(), brief.known_names(roomy),
                          f"kind {k!r} of a candidate row is not in the whitelist")
        self.assertIn("commitment", brief.known_names(roomy))
        # the prose check itself accepts a word taken straight from that kind text
        # Verify against the SAME (uncapped) candidate set the claim is about: build a
        # row whose ids and sections match `roomy`, not the capped self.cset.
        row = brief.BriefRow(
            brief_date="2026-11-04", generated_at=RUN_NOW, model="m",
            headline="Nothing urgent beyond this brief.",
            body="## Waiting on me\nA Commitment deadline passed.\n",
            window_start_utc=None, window_end_utc=RUN_NOW,
            event_ids=[], conflict_ids=[c.id for c in roomy.all_candidates() if c.kind == "conflict"])
        problems = [p for p in brief.verify_brief(roomy, row) if "name" in p]
        self.assertEqual(problems, [],
                         f"a word straight from a row's own kind text was rejected: {problems}")

    def test_a_real_participant_name_is_allowed(self):
        row = self._honest_row()
        row.headline = "ALICE is waiting on a reply."
        self.assertEqual(brief.verify_brief(self.cset, row), [],
                         "a name that IS on a candidate row was rejected")

    def test_relative_amounts_that_carry_a_digit_are_covered(self):
        """'3 days ago' is a quantity, not prose: its digit is checked like any other, so a
        fabricated '9 days' goes red while the detector's real '4 hours ago' passes."""
        cset = self.cset
        math = [c for c in cset.all_candidates() if c.kind == "conflict"]
        self.assertTrue(math, "no conflict candidate, so the detector clock is untested")
        real = math[0].clock_phrase
        self.assertIn("noticed", real)
        row = self._honest_row()
        honest = brief.verify_brief(cset, row)
        self.assertEqual(honest, [], honest)
        row.body = row.body.replace("## Waiting on me\n",
                                    f"## Waiting on me\nThe channel went quiet 9 days ago.\n", 1)
        problems = brief.verify_brief(cset, row)
        self.assertEqual(len(problems), 1, f"expected exactly the number guard: {problems}")
        msg = assert_red(self, problems, "number '9'")
        print(f"\n  [planted: fabricated '9 days'] -> {msg.splitlines()[0]}")

    # -- 3. coverage honesty ------------------------------------------------------
    def test_planted_missing_coverage_caveat_goes_red(self):
        """Calendar/SMS are visibility='partial'. Strip ONE section's caveat — headings
        intact, nothing else changed — and exactly the coverage-honesty rule fires."""
        row = self._honest_row()
        self.assertIn(brief.CAVEAT_SENTINEL_PREFIX, row.body, "fixture produced no caveat to strip")
        # the admission for THIS topic appears inside its own section (and once more in
        # the body-wide list at the end); remove every line that names sms's hole so the
        # offender is "the brief never admits this hole", not "one copy was removed"
        kept = [line for line in row.body.splitlines()
                if not (line.startswith(brief.CAVEAT_SENTINEL_PREFIX) and "sms-sync" in line)]
        stripped = len(row.body.splitlines()) - len(kept)
        # EXACTLY ONE copy exists now (exactly-once ruling): the section that claimed it.
        self.assertEqual(stripped, 1,
                         f"expected exactly one rendered copy of that caveat, stripped {stripped}")
        row.body = "\n".join(kept)
        problems = brief.verify_brief(self.cset, row)
        # one problem per topic that READS the partial source — infra's seeds now include
        # sms as well, so this is 1+n, never zero. What must hold is that every problem is
        # the coverage rule and that the topic under test is among them.
        expected = {f"topic {tc.topic.slug}" for tc in self.cset.topics
                    if any(pp.source == "sms" for pp in tc.partial)}
        joined = "\n".join(problems)
        # Two guards must both fire here, and they are different claims:
        #  * COVERAGE HONESTY — every topic that reads the partial source has no way to
        #    see its hole admitted anywhere in the brief;
        #  * EXACTLY-ONCE — the brief has DROPPED a caveat the candidate set requires
        #    (the missing admission is not merely unplaced, it is gone).
        for slug in sorted(expected):
            self.assertIn(slug, joined,
                          f"coverage rule did not fire for {slug}: {problems}")
        self.assertIn("drops", joined,
                      f"the exactly-once/dropped guard did not fire: {problems}")
        self.assertTrue(all("does not state" in p or "drops" in p for p in problems),
                        f"unexpected problem kind: {problems}")
        msg = assert_red(self, problems, "does not state that coverage hole")
        self.assertIn("sms", msg)
        print(f"\n  [planted: caveat stripped] -> {msg.splitlines()[0]}")

    def test_removing_a_heading_is_caught_structurally(self):
        """Merging a section into its neighbour removes a heading. Since the structural
        check landed, THAT is the guard that fires first (a missing section is a lie about
        the brief's shape); the coverage rule stays as the second line of defence."""
        row = self._honest_row()
        row.body = "\n".join(l for l in row.body.splitlines() if l.strip() != "## Today")
        problems = brief.verify_brief(self.cset, row)
        msg = assert_red(self, problems, "body structure")
        self.assertIn("Today", msg)
        print(f"\n  [planted: '## Today' heading removed] -> {msg.splitlines()[0]}")

    def test_coverage_hole_is_admitted_in_the_briefs_own_words_too(self):
        """Not only our appended CAVEAT lines: MODEL PROSE that names each partial source
        a topic reads, with a coverage word, satisfies the rule.

        Built from an honest brief so the sections really are prose (a body with no prose
        regions is classified as generator text, where names are deliberately not
        checked — my first version of this test ran in that region and asserted nothing).
        """
        base = self._honest_row()
        present = [tc for tc in self.cset.topics if tc.partial]
        self.assertTrue(present, "no topic reads a partial source, so this proves nothing")

        # start from prose we know is classified as prose, then state each hole in words
        body = base.body
        for tc in present:
            names = "; ".join(f"{p.source} coverage is partial: {p.caveat}"
                              for p in tc.partial)
            body = body.replace(f"## {tc.topic.label}",
                                f"## {tc.topic.label}\n{names}", 1)
        row = dataclasses.replace(base, body=body)
        prose_seen = [t for k, t in brief._prose_regions(body) if k == "prose" and t.strip()]
        self.assertTrue(prose_seen, "the fixture body has no model prose to test")
        problems = brief.verify_brief(self.cset, row)
        self.assertEqual([p for p in problems if "coverage hole" in p], [],
                         f"prose admitting every hole was still rejected: {problems}")

        # vacuity check, at the level the rule actually lives: prose that names no source
        # must NOT count as admitting the hole. Asserted on the rule itself so it cannot
        # be satisfied by accident through region classification.
        holder = present[0]
        for hole in holder.partial:
            self.assertFalse(
                brief._section_states_hole("we looked and found nothing to say", hole),
                f"prose naming no source counted as admitting {hole.source!r}")

    def test_partial_visibility_is_read_from_source_health_not_assumed(self):
        holes = brief.partial_visibility(self.con, ["calendar", "sms", "infra"])
        self.assertEqual([h.source for h in holes], ["calendar", "sms"],
                         f"partial sources for calendar/sms/infra should be calendar+sms, got {holes}")
        # the connection named is the one that OWNS the source_health row, verbatim —
        # in the seeded schema that is 'eventlog' for calendar, not a guess of 'calendar'
        self.assertEqual(holes[0].connection, "eventlog")
        self.assertTrue(holes[0].caveat.startswith("ROLLING WINDOW ONLY"),
                        f"caveat not carried verbatim: {holes[0].caveat!r}")
        # and it is driven by the column: flip calendar to full and it disappears
        self.con.execute("UPDATE source_health SET visibility='full' WHERE source='calendar'")
        holes = [p.source for p in brief.partial_visibility(self.con, ["calendar", "sms", "infra"])]
        self.assertEqual(holes, ["sms"])

    # -- 4. empty is a real answer ------------------------------------------------
    def test_planted_filler_on_an_empty_topic_goes_red(self):
        row = self._honest_row()
        # replace only the HOUSEHOLD sentinel (it has no candidates and no partial source)
        before = row.body.count(brief.EMPTY_SECTION_SENTENCE)
        self.assertGreaterEqual(before, 2, f"expected at least two empty topics, found {before}")
        row.body = row.body.replace("## Household\n" + brief.EMPTY_SECTION_SENTENCE,
                                    "## Household\nSpending looked normal this week.", 1)
        problems = brief.verify_brief(self.cset, row)
        # the empty-topic rule fires; the invented capitalised word also trips the name
        # guard, which is correct — what matters is that the FILLER rule is among them
        self.assertEqual(sum("no candidate rows, so the section must say" in p for p in problems), 1,
                         f"expected exactly one empty-topic failure: {problems}")
        msg = assert_red(self, problems, "must say")
        self.assertIn("household", msg)
        print(f"\n  [planted: filler for empty topic] -> {msg.splitlines()[0]}")

    def test_a_truly_empty_day_publishes_nothing_needs_you(self):
        empty = fresh_db()
        empty.execute("UPDATE brief_topic SET sources='[]'")     # no source -> no candidates
        built = brief.build_brief(empty, run_instant=RUN_NOW_DT)  # no model call at all
        self.assertEqual(built.candidate_set.all_candidates(), [])
        self.assertEqual(built.row.status, "published", built.row.problems)
        self.assertIn("Nothing needs you today", built.row.headline)
        # the body says it in WORDS; the decoder token must not appear anywhere
        self.assertEqual(built.row.body.count(brief.EMPTY_SECTION_SENTENCE),
                         built.candidate_set.topic_count,
                         "every topic must carry the emptiness sentence on an empty day")
        self.assertNotIn(brief.EMPTY_SECTION_TOKEN, built.row.body,
                         "the machine token reached the body of record")
        # the first-run window statement survives onto an empty day
        self.assertIn("looks back 24 hours", built.row.body)
        empty.close()

    def test_an_empty_day_still_admits_a_partial_source(self):
        empty = fresh_db()
        empty.execute("UPDATE brief_topic SET sources='[]'")
        empty.execute("UPDATE brief_topic SET sources='[\"calendar\"]' WHERE slug='today'")
        empty.execute("DELETE FROM event WHERE source='calendar'")
        self.assertEqual(
            [p.source for p in brief.partial_visibility(empty, ["calendar"])], ["calendar"],
            "the calendar source_health row must be partial for this test to mean anything")
        built = brief.build_brief(empty, run_instant=RUN_NOW_DT)
        self.assertEqual(built.row.status, "published", built.row.problems)
        self.assertIn(brief.CAVEAT_SENTINEL_PREFIX, built.row.body,
                      "an empty day must still carry the coverage caveat")
        empty.close()

    # -- window/stamp guards on the row that would be stored ---------------------
    def test_planted_naive_window_stamp_goes_red(self):
        row = self._honest_row()
        row.window_start_utc = "2026-11-04T05:00:00"
        msg = assert_red(self, brief.verify_brief(self.cset, row), "canonical UTC")
        print(f"\n  [planted: naive window start] -> {msg.splitlines()[0]}")

    def test_planted_inverted_window_goes_red(self):
        row = self._honest_row()
        row.window_start_utc = "2026-11-06T05:00:00Z"
        msg = assert_red(self, brief.verify_brief(self.cset, row), "inverted window")
        print(f"\n  [planted: inverted window] -> {msg.splitlines()[0]}")

    def test_planted_window_end_not_matching_the_run_goes_red(self):
        row = self._honest_row()
        row.window_end_utc = "2026-11-05T04:00:00Z"     # not the instant we selected against
        msg = assert_red(self, brief.verify_brief(self.cset, row), "is not the run instant")
        print(f"\n  [planted: stale window end] -> {msg.splitlines()[0]}")

    def test_planted_bad_brief_date_goes_red(self):
        row = self._honest_row()
        row.brief_date = "2026-11-5"
        msg = assert_red(self, brief.verify_brief(self.cset, row), "not a 'YYYY-MM-DD'")
        print(f"\n  [planted: malformed brief_date] -> {msg.splitlines()[0]}")

    # -- BODY STRUCTURE and PROMPT SCAFFOLDING (live defects, 2026-11-04) ----------
    def test_a_model_heading_inside_a_section_is_not_duplicated(self):
        """DEFECT 1. The model writes its own '## <label>' (prompt rule 7 asks it to), and
        the composer used to prepend another. Live body began
        '## Waiting on me / ## Waiting on me'. Headings are OURS: strip the model's."""
        row = self._honest_row()
        # plant the model's own heading at the top of a section, as it did live
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\n## Waiting on me\nprose.\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row),
                         "expected exactly one heading per topic")
        self.assertIn("duplicate heading", msg)
        print(f"\n  [planted: duplicated heading] -> {msg.splitlines()[0]}")

    def test_a_missing_section_is_a_structural_failure(self):
        row = self._honest_row()
        row.body = "\n".join(l for l in row.body.splitlines() if l.strip() != "## Today")
        msg = assert_red(self, brief.verify_brief(self.cset, row), "body structure")
        print(f"\n  [planted: heading removed] -> {msg.splitlines()[0]}")

    def test_sections_out_of_position_order_are_a_structural_failure(self):
        row = self._honest_row()
        labels = [tc.topic.label for tc in self.cset.topics]
        self.assertGreaterEqual(len(labels), 2, "need two topics to reorder")
        row.body = row.body.replace(f"## {labels[0]}", "## SWAPPED", 1)
        row.body = row.body.replace(f"## {labels[1]}", f"## {labels[0]}", 1)
        row.body = row.body.replace("## SWAPPED", f"## {labels[1]}", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "body structure")
        print(f"\n  [planted: sections reordered] -> {msg.splitlines()[0]}")

    def test_clean_section_text_strips_headings_and_counters(self):
        """The composer-side fix, tested at the definition."""
        cleaned = brief.clean_section_text(
            "## Waiting on me\n3 item(s)\nALICE is waiting. [conflict:1]\n  0 item(s):")
        self.assertEqual(cleaned, "ALICE is waiting.")   # tags stripped, ids extracted earlier
        # a section that was ONLY scaffolding becomes empty, so the sentinel is used
        self.assertEqual(brief.clean_section_text("## Only\n3 item(s)"), "")
        # and real prose is untouched
        self.assertEqual(brief.clean_section_text("A line.\n\nAnother line."),
                         "A line.\n\nAnother line.")

    def test_planted_prompt_scaffolding_in_the_body_goes_red(self):
        """DEFECT 2. The model echoed the prompt's 'N item(s)' line into the prose. The
        published body must contain no line matching the scaffolding shapes we emit."""
        row = self._honest_row()
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\n3 item(s)\nprose.\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row),
                         "body leaks prompt scaffolding")
        print(f"\n  [planted: '3 item(s)' in body] -> {msg.splitlines()[0]}")

    def test_the_scaffolding_guard_covers_every_shape_we_emit(self):
        """Not just the counter: any literal this module hands over must be covered. The
        guard is driven by PROMPT_SCAFFOLD_RE, so assert it matches what the prompt WOULD
        contain if the old line came back, and that ordinary prose does not match."""
        for shape in ("3 item(s)", "0 item(s):", "12 item(S)", "  2 item(s)  "):
            self.assertTrue(brief.PROMPT_SCAFFOLD_RE.match(shape),
                            f"scaffolding shape not caught: {shape!r}")
        for prose in ("3 items were moved.", "The item(s) list follows.", "item(s)",
                      "We counted three."):
            self.assertFalse(brief.PROMPT_SCAFFOLD_RE.match(prose),
                             f"ordinary prose wrongly treated as scaffolding: {prose!r}")

    def test_a_published_brief_has_one_heading_per_topic_in_order(self):
        """End to end: the composed body of an honest brief is structurally exact."""
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        headings = [m.group(1).strip() for line in built.row.body.splitlines()
                    if (m := brief.HEADING_RE.match(line))]
        self.assertEqual(headings, [tc.topic.label for tc in built.candidate_set.topics],
                         f"body headings are not one-per-topic in order: {headings}")
        scaffolding = [l.strip() for l in built.row.body.splitlines()
                       if brief.PROMPT_SCAFFOLD_RE.match(l.strip())]
        self.assertEqual(scaffolding, [], f"scaffolding reached a published body: {scaffolding}")
        print(f"\n  [composed] headings={headings} scaffolding={scaffolding}")

    # -- CLOSED CLASS: the third occurrence of the sentence-initial-capital class -----
    def test_sentence_initial_closed_class_words_are_not_entities(self):
        """The class, not the occurrences. Every one of these opening a headline or a body
        sentence must produce ZERO problems — this is the test that retires the class."""
        openers = ["Several", "Another", "Both", "Each", "This", "Next", "Some", "Every",
                   "One", "Two", "First", "Finally", "However", "Meanwhile", "Additionally",
                   "Furthermore", "Anything", "Nothing", "All", "Most"]
        for opener in openers:
            with self.subTest(opener=opener):
                row = self._honest_row()
                row.headline = f"{opener} things need you today."
                row.body = row.body.replace("## Waiting on me\n",
                                            f"## Waiting on me\n{opener} items are waiting.\n", 1)
                problems = brief.verify_brief(self.cset, row)
                self.assertEqual(problems, [],
                                 f"{opener!r} at sentence start was treated as an entity: {problems}")
        print(f"\n  [closed class] {len(openers)} sentence openers -> zero problems")

    def test_a_name_right_after_a_closed_class_word_is_still_caught(self):
        """THE CRITICAL ONE: the list must not swallow the name beside it. 'Several CAROL'
        must fail on CAROL — proving the filter examines each TOKEN, not the line."""
        row = self._honest_row()
        row.headline = "Several CAROL items need you."
        msg = assert_red(self, brief.verify_brief(self.cset, row), "name 'CAROL'")
        print(f"\n  [planted: 'Several CAROL'] -> {msg.splitlines()[0]}")

    def test_a_name_after_an_opener_in_the_body_is_still_caught(self):
        row = self._honest_row()
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\nSeveral CAROL items are waiting.\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "name 'CAROL'")
        print(f"\n  [planted: body 'Several CAROL'] -> {msg.splitlines()[0]}")

    def test_the_number_guard_is_untouched_by_the_closed_class_list(self):
        """The name fix must not weaken the number guard."""
        row = self._honest_row()
        row.body = row.body.replace("## Waiting on me\n",
                                    "## Waiting on me\nSeveral bills total 487 dollars.\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "number '487'")
        print(f"\n  [planted: closed-class + fabricated number] -> {msg.splitlines()[0]}")

    # -- NO DECODER WORDS IN THE BODY (audit of the live published row) --------------
    def test_the_emptiness_token_never_reaches_the_body(self):
        """(1) The stored body is the artifact of record. A machine token in it needs a
        decoder to read aloud, so a body carrying one is REJECTED rather than published."""
        row = self._honest_row()
        row.body = row.body.replace("## Household\n" + brief.EMPTY_SECTION_SENTENCE,
                                    "## Household\n" + brief.EMPTY_SECTION_TOKEN, 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "not")
        self.assertIn(brief.EMPTY_SECTION_TOKEN, msg)
        print(f"\n  [planted: emptiness token in body] -> {msg.splitlines()[0]}")

    def test_an_empty_section_still_states_its_emptiness_in_words(self):
        """(2) The sentence must SURVIVE into the published body — an empty section may
        come back empty, but it must say so rather than be silently omitted."""
        empty = fresh_db()
        empty.execute("UPDATE brief_topic SET sources='[]'")
        built = brief.build_brief(empty, run_instant=RUN_NOW_DT)
        self.assertEqual(built.row.status, "published", built.row.problems)
        self.assertEqual(built.row.body.count(brief.EMPTY_SECTION_SENTENCE),
                         built.candidate_set.topic_count,
                         "an empty section did not state its emptiness in words")
        self.assertNotIn(brief.EMPTY_SECTION_TOKEN, built.row.body)
        self.assertIn(brief.EMPTY_SECTION_SENTENCE, built.row.body)
        empty.close()
        print(f"\n  [empty] {built.candidate_set.topic_count} sections say "
              f"{brief.EMPTY_SECTION_SENTENCE!r}; token absent")

    def test_the_emptiness_guard_fails_on_an_empty_section_with_no_statement(self):
        """(3) The guard itself, able to fail: remove the sentence from a section that has
        no candidates and it must go red."""
        row = self._honest_row()
        row.body = row.body.replace("## Household\n" + brief.EMPTY_SECTION_SENTENCE,
                                    "## Household\n", 1)
        msg = assert_red(self, brief.verify_brief(self.cset, row), "no candidate rows")
        self.assertIn("Nothing in this section needs you today", msg)
        print(f"\n  [planted: empty section, no statement] -> {msg.splitlines()[0]}")

    def test_traceability_tags_are_stripped_from_the_body_but_ids_are_kept(self):
        """Found by the audit, not named in the ruling: the published body carried eight
        [event:N]/[conflict:N] tags. They are our bookkeeping, so they leave the prose —
        but ONLY after the ids are extracted, or traceability dies."""
        tagged = "HEADLINE: Several items need you.\n" \
                 f"## Waiting on me\nALICE is waiting. [conflict:1] And BOB. [event:1]\n"
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT,
                                  model_call=StubModel(tagged))
        self.assertNotIn("[conflict:", built.row.body, "a traceability tag reached the body")
        self.assertNotIn("[event:", built.row.body, "a traceability tag reached the body")
        # ...and the ids still made it, which is the half that could silently break
        self.assertTrue(built.row.event_ids or built.row.conflict_ids,
                        "stripping the tags lost the ids too")
        self.assertIn(1, built.row.conflict_ids, f"conflict id lost: {built.row.conflict_ids}")
        self.assertIn(1, built.row.event_ids, f"event id lost: {built.row.event_ids}")
        print(f"\n  [tags] stripped from body, ids kept: events={built.row.event_ids} "
              f"conflicts={built.row.conflict_ids}")

    # -- CAVEATS: distinct once, never dropped (ruling 2026-11-04) ----------------
    def test_planted_duplicated_caveat_goes_red(self):
        """A distinct caveat belongs in the body exactly once. Plant a second copy and the
        guard must fire — this is the boilerplate that made 709 of 851 words ours."""
        row = self._honest_row()
        prototypes = brief.caveat_lines(self.cset)
        self.assertTrue(prototypes, "fixture produced no caveat to duplicate")
        row.body = row.body + "\n" + prototypes[0] + "\n"
        msg = assert_red(self, brief.verify_brief(self.cset, row), "repeats")
        self.assertIn("exactly once", msg)
        print(f"\n  [planted: duplicated caveat] -> {msg.splitlines()[0]}")

    def test_planted_dropped_caveat_goes_red(self):
        """The opposite direction: removing an admission entirely. Coverage honesty
        outranks brevity, so a dropped caveat is a lie, not a saving."""
        row = self._honest_row()
        proto = brief.caveat_lines(self.cset)[0]
        row.body = "\n".join(l for l in row.body.splitlines() if l.strip() != proto)
        self.assertNotIn(proto, row.body, "the fixture did not actually drop the caveat")
        msg = assert_red(self, brief.verify_brief(self.cset, row), "drops")
        print(f"\n  [planted: dropped caveat] -> {msg.splitlines()[0]}")

    def test_each_distinct_caveat_is_rendered_exactly_once_and_none_are_lost(self):
        """The ruling, end to end on an honest brief: counts, not vibes."""
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        rendered = [l.strip() for l in built.row.body.splitlines()
                    if l.strip().startswith(brief.CAVEAT_SENTINEL_PREFIX)]
        required = brief.caveat_lines(built.candidate_set)
        self.assertTrue(required, "no caveats at all, so this proves nothing")
        self.assertEqual(len(rendered), len(set(rendered)),
                         f"a caveat is rendered more than once: {rendered}")
        self.assertEqual(sorted(set(rendered)), sorted(set(required)),
                         "the rendered caveat set differs from the required set")
        print(f"\n  [caveats] required={len(set(required))} rendered={len(rendered)} "
              f"(no duplicates, none lost)")

    def test_claiming_is_deterministic_in_position_order(self):
        """The FIRST section in position order claims a caveat. Two topics that both read
        a partial source must not swap ownership between runs."""
        first = brief.claim_caveats(self.cset)
        second = brief.claim_caveats(self.cset)
        self.assertEqual(first, second, "caveat claiming is not reproducible")
        claimed_slugs = [slug for slug, lines in first[0].items() if lines]
        # the earliest claimant really is a topic that reads that source
        for slug, lines in first[0].items():
            if not lines:
                continue
            tc_match = next(tc for tc in self.cset.topics if tc.topic.slug == slug)
            for line in lines:
                self.assertTrue(any(p.source in line for p in tc_match.partial),
                                f"{slug} claims a caveat for a source it does not read")
        # the tail holds only UNCLAIMED ones
        all_lines = brief.caveat_lines(self.cset)
        claimed = {l for lines in first[0].values() for l in lines}
        self.assertEqual(set(first[1]), set(all_lines) - claimed,
                         "the tail is not exactly the unclaimed remainder")
        print(f"\n  [claiming] claimants={claimed_slugs} tail={len(first[1])}")

    def test_a_caveat_appears_even_if_its_section_is_missing(self):
        """Safety net: if the prose omits a section, its claimed caveat must still reach
        the body via the tail. Never drop an admission because the model misbehaved."""
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        sections = [s for s in built.sections
                    if s.slug != built.candidate_set.topics[0].topic.slug]
        body = brief.render_body(built.candidate_set, sections, "window line")
        for line in brief.caveat_lines(built.candidate_set):
            self.assertIn(line, body,
                          "a caveat vanished when its section was absent")
        print("\n  [safety net] every caveat survives a missing section")

    # -- the walk is not blind ---------------------------------------------------
    def test_verification_walks_every_topic(self):
        """Rule 10: prove the guard inspected something, in both directions.

        (a) a candidate set with no topics at all cannot silently pass — the walk
            assertion fires; (b) a body with no recognisable section is a guard bug,
            not a clean brief. Each case is set up so ONLY the walk guard can fire."""
        # (a) no topics, and a row whose only content is an empty-id brief (legal shape)
        empty_topics = brief.CandidateSet(topics=[], window=self.cset.window,
                                          run_now=RUN_NOW, topic_count=2)
        bare = brief.BriefRow(
            brief_date="2026-11-04", generated_at=RUN_NOW, headline="Nothing needs you today.",
            body="## nothing\n" + brief.EMPTY_SECTION_SENTINEL, model="m",
            window_start_utc=None, window_end_utc=RUN_NOW, event_ids=[], conflict_ids=[],
        )
        problems = brief.verify_brief(empty_topics, bare)
        self.assertIn("found no section for any of the 2 topics",
                      "\n".join(problems), f"a body verification could not parse passed: {problems}")
        # (b) the happy path does NOT carry that complaint
        self.assertNotIn("found no section for any of the",
                         "\n".join(brief.verify_brief(self.cset, self._honest_row())))
        # (c) the walk is compared against what the PROMPT carried, so a set that drops a
        # topic after the prompt was built is caught instead of quietly checking less
        row = self._honest_row()
        # drop a topic that HAS candidates (the last one is empty, so dropping it would
        # change nothing walkable and prove nothing)
        topics_with_rows = [t for t in self.cset.topics if t.candidates]
        self.assertTrue(topics_with_rows, "fixture has no non-empty topic to drop")
        mismatched = brief.CandidateSet(topics=[t for t in self.cset.topics
                                                if t is not topics_with_rows[-1]],
                                        window=self.cset.window, run_now=RUN_NOW,
                                        topic_count=self.cset.topic_count,
                                        prompt_keys=[c.key for c in self.cset.all_candidates()])
        joined = "\n".join(brief.verify_brief(mismatched, row))
        self.assertIn("verification walked", joined)
        self.assertIn("the prompt carried", joined, joined)
        # and the intact set does not carry that complaint
        self.assertNotIn("the prompt carried",
                         "\n".join(brief.verify_brief(self.cset, row)))

    def test_model_failure_is_failed_and_never_published(self):
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT,
                                  model_call=StubModel(raise_exc=brief.BriefError("401 from the endpoint")))
        self.assertEqual(built.row.status, "failed")
        assert_red(self, built.row.problems, "local model call failed")
        # and the window does not advance because of it
        brief.save_brief(self.con, built.row)
        self.con.commit()
        self.assertTrue(brief.resolve_window(self.con, RUN_NOW_DT).first_run)

    def _honest_row(self) -> brief.BriefRow:
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", f"baseline is not clean: {built.row.problems}")
        self.assertGreaterEqual(len(brief.numbers_in(built.row.body)), 2,
                                "baseline body carries no numbers, so the number guard would be blind")
        return built.row


# =========================================================================== #
# 3. serving: a failed brief is never returned
# =========================================================================== #
class TestServing(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db()

    def tearDown(self):
        self.con.close()

    def test_no_brief_at_all_is_none(self):
        self.assertIsNone(brief.brief_to_publish(self.con))
        self.assertIsNone(brief.latest_published_brief(self.con))

    def test_failed_brief_is_never_served(self):
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT,
                                  model_call=StubModel("HEADLINE: 42 things happened.\n## Today\nx"))
        brief.save_brief(self.con, built.row)
        self.con.commit()
        self.assertEqual(built.row.status, "failed", "the planted brief was not rejected")
        self.assertIsNone(brief.brief_to_publish(self.con),
                          "a failed brief was returned by the serve function")
        self.assertIsNone(brief.latest_published_brief(self.con))
        self.assertIsNone(brief.brief_for_date(self.con, built.row.brief_date))
        # it stays in the table for debugging, with its ids
        stored = self.con.execute("SELECT status, event_ids FROM brief").fetchone()
        self.assertEqual(stored["status"], "failed")
        self.assertIsInstance(json.loads(stored["event_ids"]), list)

    def test_draft_is_never_served(self):
        self.con.execute("INSERT INTO brief (brief_date, generated_at, headline, status,"
                         "                   window_end_utc)"
                         " VALUES ('2026-11-04','2026-11-04T05:00:00Z','draft','draft',"
                         "        '2026-11-04T05:00:00Z')")
        self.assertIsNone(brief.brief_to_publish(self.con))

    def test_published_is_served_with_its_window_and_word_count(self):
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        brief.save_brief(self.con, built.row)
        self.con.commit()
        served = brief.brief_to_publish(self.con)
        self.assertIsNotNone(served)
        self.assertEqual(served["window_end_utc"], RUN_NOW)
        self.assertIsNone(served["window_start_utc"], "first run must report a NULL start")
        self.assertEqual(served["brief_date"], "2026-11-04", "local day, not the UTC day")
        # word_count is the STORED generated column. schema.sql defines it as
        #   spaces + 1   -- NOT as len(split()), which collapses runs of blank lines.
        # Assert the STORED value against the generator's own definition, and assert it
        # is nonzero, rather than re-deriving it with a different rule and calling the
        # difference a defect.
        wc, body = self.con.execute(
            "SELECT word_count, body FROM brief WHERE status='published'").fetchone()
        self.assertEqual(served["word_count"], wc)
        # WORD_COUNT MEANS WORDS. It used to be a STORED generated column counting spaces,
        # which stored 349 beside a 366-word live body. The served number must describe the
        # body the client renders, so assert the MEANING, not a formula.
        self.assertEqual(wc, len(body.split()),
                         f"served word_count {wc} disagrees with its own body "
                         f"({len(body.split())} words)")
        self.assertGreater(wc, 20)

    def test_a_rerun_supersedes_the_same_days_brief(self):
        """The job run twice in one evening: same brief_date, one row, and the re-run
        reuses the recorded window instead of failing schema's end>start CHECK."""
        first = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        brief.save_brief(self.con, first.row)
        self.con.commit()
        # a re-run at the SAME instant is the plain case (the job fired twice); later
        # than the previous window end is a new delta, which is a different brief
        second = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertTrue(second.candidate_set.window.rerun,
                        "a same-instant re-run must be recognised as a re-run")
        self.assertEqual(second.candidate_set.window.end_utc, RUN_NOW,
                         "a re-run reuses the recorded window end, it does not move it")
        brief.save_brief(self.con, second.row)
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM brief").fetchone()[0], 1,
                         "brief_day_uniq: one row per day")

    def _row(self, *, day, status, headline, event_ids=(), conflict_ids=()):
        return brief.BriefRow(brief_date=day, generated_at=RUN_NOW, headline=headline,
                              body="## Waiting on me\n" + brief.EMPTY_SECTION_SENTINEL,
                              model="m", window_start_utc=None, window_end_utc=RUN_NOW,
                              event_ids=list(event_ids), conflict_ids=list(conflict_ids),
                              status=status)

    # -- word_count: WRITTEN, and equal to len(body.split()) ---------------------
    def test_word_count_is_written_and_matches_the_body_meaning(self):
        """(a) THE LIVE DEFECT. A markdown-shaped body — headings, blank lines, a double
        space — where the OLD space-counting formula gives a different number. The stored
        value must equal len(body.split()); the old formula's value is computed here so the
        difference is on the record, not just in a commit message."""
        markdown_body = (
            "## Waiting on me\n"
            "\n"
            "Several items need you. [conflict:1]\n"
            "\n"
            "## Today\n"
            "\n"
            "one  two\n"       # double space
            "\n"
            "\n"
            "three four\n"
        )
        expected = len(markdown_body.split())
        old_space_formula = (len(markdown_body) - markdown_body.count(" ")) + 1
        self.assertNotEqual(expected, old_space_formula,
                            "the fixture does not distinguish the two counts, so it proves "
                            "nothing")
        goal = brief.BriefRow(
            brief_date="2026-11-04", generated_at=RUN_NOW, model="m",
            headline="Several things need you.",
            body=markdown_body, window_start_utc=None, window_end_utc=RUN_NOW,
            event_ids=[], conflict_ids=[], status="published")
        brief.save_brief(self.con, goal)
        self.con.commit()
        stored, body = self.con.execute(
            "SELECT word_count, body FROM brief WHERE brief_date='2026-11-04'").fetchone()
        self.assertEqual(body, markdown_body, "the body was altered on the way in")
        self.assertEqual(stored, expected,
                         f"stored {stored}, body has {expected} words")
        self.assertNotEqual(stored, old_space_formula,
                            "the OLD space formula is still what is being stored")
        print(f"\n  [word_count] stored={stored} == len(body.split()) ; "
              f"old space formula would have given {old_space_formula}")

    def test_a_writer_that_would_store_a_wrong_count_is_refused(self):
        """(b) Plant a disagreement: a row whose body does not match the count the writer
        computes. The writer must refuse to publish rather than store a number that
        disagrees with its own text."""
        smuggled = brief.BriefRow(
            brief_date="2026-11-04", generated_at=RUN_NOW, model="m",
            headline="Several things need you.",
            body="## Waiting on me\n\nSeveral items.\n", window_start_utc=None,
            window_end_utc=RUN_NOW, event_ids=[], conflict_ids=[], status="published")
        # Simulate a writer bug: a body that changes AFTER the count was taken. The
        # invariant lives in save_brief, so mutating the row mid-write is how a real
        # column-order/trigger bug would show up.
        original_execute = self.con.execute
        calls = {"n": 0}

        class PoisonedConn:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, params=()):
                calls["n"] += 1
                if sql.lstrip().upper().startswith("INSERT INTO BRIEF"):
                    # write the wrong count, as a buggy column order would
                    params = tuple(params[:-1]) + (999,)
                return self._conn.execute(sql, params)

            def commit(self):
                return self._conn.commit()

        poisoned = PoisonedConn(self.con)
        with self.assertRaises(brief.BriefError) as ctx:
            brief.save_brief(poisoned, smuggled)
        msg = str(ctx.exception)
        self.assertIn("word_count invariant violated", msg)
        # CONTROL: the SAME row through an unpoisoned connection must succeed, or this
        # test would be passing because the row is invalid rather than because the
        # invariant caught a bad write.
        control_id = brief.save_brief(self.con, dataclasses.replace(smuggled))
        self.con.commit()
        stored = self.con.execute("SELECT word_count, body FROM brief WHERE id = ?",
                                  (control_id,)).fetchone()
        self.assertEqual(stored[0], len(stored[1].split()),
                         "control insert stored a wrong count, so the guard is not the cause")
        print(f"\n  [planted: wrong written count] -> {msg}")
        print(f"  [control] same row unpoisoned stores {stored[0]} == {len(stored[1].split())}")

    def test_the_served_payload_word_count_agrees_with_the_rendered_body(self):
        """(c) The client renders `body`; the payload carries `word_count`. They must
        describe the same text."""
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        brief.save_brief(self.con, built.row)
        self.con.commit()
        served = brief.brief_to_publish(self.con)
        self.assertIsNotNone(served)
        self.assertIn("word_count", served, "the served payload lost word_count")
        self.assertEqual(served["word_count"], len(served["body"].split()),
                         f"payload word_count {served['word_count']} disagrees with the "
                         f"body it ships ({len(served['body'].split())} words)")
        print(f"\n  [served] word_count={served['word_count']} == len(body.split())")

    def test_a_failed_row_for_D_does_not_block_tonights_run_for_D(self):
        """Observed, not implied: a stale `failed` row occupying date D must not stop or
        corrupt tonight's real run for D. brief_day_uniq allows one row per date, so the
        failed row is REPLACED in place — same id, status flipped to published — and the
        published brief is what gets served."""
        brief.save_brief(self.con, self._row(day="2026-11-04", status="failed", headline="stale"))
        self.con.commit()
        self.assertEqual([tuple(r) for r in self.con.execute("SELECT brief_date,status FROM brief")],
                         [("2026-11-04", "failed")])

        brief.save_brief(self.con, self._row(day="2026-11-04", status="published",
                                             headline="real", event_ids=[1]))
        self.con.commit()
        rows = [tuple(r) for r in self.con.execute("SELECT brief_date,status FROM brief ORDER BY id")]
        self.assertEqual(rows, [("2026-11-04", "published")],
                         f"a failed row blocked or duplicated tonight's run: {rows}")
        served = brief.brief_to_publish(self.con)
        self.assertIsNotNone(served, "tonight's published brief is not served")
        self.assertEqual(served["headline"], "real")
        print(f"\n  [upsert] failed@D then published@D -> {rows} (replaced in place)")

    def test_the_failed_then_published_upsert_keeps_one_row_per_day(self):
        """The direction above must not be reached by deleting history: it is a REPLACE
        on the same date, so brief_day_uniq still holds exactly one row for D."""
        for _ in range(3):
            brief.save_brief(self.con, self._row(day="2026-11-04", status="failed", headline="f"))
            self.con.commit()
        brief.save_brief(self.con, self._row(day="2026-11-04", status="published", headline="p"))
        self.con.commit()
        n = self.con.execute("SELECT COUNT(*) FROM brief WHERE brief_date='2026-11-04'").fetchone()[0]
        self.assertEqual(n, 1, f"brief_day_uniq violated: {n} rows for one day")

    def test_a_failed_run_does_not_destroy_a_published_brief(self):
        ok = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        brief.save_brief(self.con, ok.row)
        self.con.commit()
        bad = brief.build_brief(self.con, run_instant=RUN_NOW_DT,
                                model_call=StubModel(raise_exc=brief.BriefError("down")))
        brief.save_brief(self.con, bad.row)
        self.con.commit()
        served = brief.brief_to_publish(self.con)
        self.assertIsNotNone(served, "a failed re-run deleted the published brief")
        self.assertEqual(served["brief_date"], "2026-11-04")
        self.assertEqual(brief.brief_for_date(self.con, "2026-11-04")["status"], "published")


# =========================================================================== #
# 4. the model call itself — unit-tested without a network
# =========================================================================== #
class TestModelCallShape(unittest.TestCase):
    def test_call_local_model_sends_the_bearer_token_and_the_thinking_switch(self):
        """Stubbed httpx: proves the wire shape (Bearer vllm, chat_template_kwargs, no
        reasoning_effort) without contacting the endpoint."""
        import httpx

        seen: dict = {}

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": "ok"}}]}

        def fake_post(url, json=None, headers=None, timeout=None):
            seen.update(url=url, payload=json, headers=headers, timeout=timeout)
            return FakeResponse()

        original = httpx.post
        httpx.post = fake_post
        try:
            out = brief.call_local_model([{"role": "user", "content": "hi"}])
        finally:
            httpx.post = original

        self.assertEqual(out, "ok")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer vllm",
                         "the endpoint answers 401 without it — and a 401 looks like a dead model")
        self.assertEqual(seen["payload"]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("reasoning_effort", seen["payload"],
                         "reasoning_effort is not a valid parameter for this endpoint")
        self.assertEqual(seen["payload"]["model"], "local-model")
        self.assertEqual(seen["url"], "http://192.0.2.41:30000/v1/chat/completions")

    def test_a_401_is_reported_as_a_token_problem_not_a_generic_failure(self):
        import httpx

        class R401:
            status_code = 401
            text = '{"error":{"type":"authentication_error"}}'

            @staticmethod
            def json():
                return {}

        original = httpx.post
        httpx.post = lambda *a, **k: R401()
        try:
            with self.assertRaises(brief.BriefError) as ctx:
                brief.call_local_model([{"role": "user", "content": "hi"}])
        finally:
            httpx.post = original
        self.assertIn("Authorization: Bearer vllm", str(ctx.exception))


# =========================================================================== #
# 4a-bis. ingest_run — a failed brief must be visible AS A RUN
# =========================================================================== #
class TestIngestRun(unittest.TestCase):
    """A broken generator must not be indistinguishable from a quiet day. One ingest_run
    row per run, source='lifeos', published AND failed, append-only, never a source_health
    row for our own layer."""

    def setUp(self):
        self.con = fresh_db()
        self.con.close()

    def tearDown(self):
        pass

    def _runs(self):
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            return [dict(r) for r in con.execute(
                "SELECT * FROM ingest_run WHERE source='lifeos' ORDER BY id")]
        finally:
            con.close()

    def _args(self, *extra):
        return brief.build_parser().parse_args(["--db", str(SCRATCH), "--now", RUN_NOW, *extra])

    def test_a_planted_failed_run_is_recorded_ok0_with_a_sanitised_error(self):
        """(1) The failure is visible as a run, and the stored `error` carries NO quoted
        token from the offending prose — only the category."""
        offender = "CAROL"          # planted invented name: a durable table must not get it
        planted = f"HEADLINE: {offender} owes you the money.\n## Today\nx\n"
        with contextlib.redirect_stdout(io.StringIO()):
            code = brief.run(self._args(), model_call=StubModel(planted))
        self.assertEqual(code, brief.EXIT_FAILED)
        runs = self._runs()
        self.assertEqual(len(runs), 1, f"expected one run row, got {runs}")
        run = runs[0]
        self.assertEqual(run["ok"], 0, f"a failed run recorded ok={run['ok']}")
        self.assertIsNotNone(run["error"], "a failed run recorded no error")
        # THE POINT: the category is present, the fabricated name is NOT
        self.assertIn("verification failed", run["error"])
        self.assertIn("name-not-in-candidates", run["error"],
                      f"the category is missing from the summary: {run['error']}")
        self.assertNotIn(offender, run["error"],
                         f"the planted offender {offender!r} reached a durable table: {run['error']}")
        self.assertNotIn("owes you", run["error"], "model prose reached ingest_run.error")
        print(f"\n  [run log] failed run -> ok=0, error={run['error']!r} "
              f"(contains no {offender!r})")

    def test_a_later_rerun_on_the_same_day_covers_the_whole_day_again(self):
        """A second run later the same day must REWRITE the day's brief over the same
        delta, not record the sliver since the first run (the live defect: a 7-minute
        window published "nothing needs you" over a brief that had cited five rows)."""
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(brief.run(self._args(), model_call=EchoModel()), brief.EXIT_OK)
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            first = con.execute("SELECT brief_date, window_start_utc, event_ids, conflict_ids"
                                " FROM brief WHERE status='published'").fetchone()
        finally:
            con.close()
        later = (brief.parse_utc(RUN_NOW) + brief.timedelta(minutes=7)).strftime(brief.UTC_FMT)
        args = brief.build_parser().parse_args(["--db", str(SCRATCH), "--now", later])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(brief.run(args, model_call=EchoModel()), brief.EXIT_OK)
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            rows = con.execute("SELECT brief_date, window_start_utc, window_end_utc, event_ids,"
                               " conflict_ids FROM brief WHERE status='published'").fetchall()
        finally:
            con.close()
        self.assertEqual(len(rows), 1, "the re-run must replace the day's row, not add one")
        again = rows[0]
        self.assertEqual(again[0], first[0], "the 7-minute-later run changed brief_date; pick a RUN_NOW offset inside the day")
        self.assertEqual(again[1], first[1], "the re-run did not reuse the day's window start")
        self.assertEqual(again[2], later)
        self.assertTrue(json.loads(first[2]) or json.loads(first[3]), "the first run cited nothing, so this proves nothing")
        self.assertEqual((json.loads(again[3]), json.loads(again[4])), (json.loads(first[2]), json.loads(first[3])),
                         "the re-run lost rows the first run had cited")
        print(f"\n  [same-day re-run] window start kept ({again[1]}), same {len(json.loads(again[3]))} event(s) "
              f"and {len(json.loads(again[4]))} conflict(s) cited")

    def test_a_rejected_draft_is_redrafted_and_only_the_clean_one_is_published(self):
        """The verifier's verdict goes back to the model, and the second draft passes the
        SAME checks: one published brief, one ok=1 run row, the offender nowhere durable."""
        offender = "CAROL"
        planted = f"HEADLINE: {offender} owes you the money.\n## Today\nx\n"

        class FirstBadThenHonest(EchoModel):
            def reply_for(self, messages):
                return planted if len(self.calls) == 1 else super().reply_for(messages)

        model = FirstBadThenHonest()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = brief.run(self._args(), model_call=model)
        self.assertEqual(code, brief.EXIT_OK, out.getvalue())
        self.assertEqual(len(model.calls), 2, "expected exactly one redraft")
        self.assertNotIn("REDRAFT", model.calls[0][-1]["content"])
        second = model.calls[1][-1]["content"]
        self.assertIn("REDRAFT", second)
        self.assertIn(offender, second, "the model was not told WHAT the checker refused")
        runs = self._runs()
        self.assertEqual([r["ok"] for r in runs], [1], f"expected one ok run row, got {runs}")
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            rows = con.execute("SELECT status, headline, body FROM brief").fetchall()
        finally:
            con.close()
        self.assertEqual([r[0] for r in rows], ["published"], "the rejected draft left a row")
        self.assertNotIn(offender, (rows[0][1] or "") + (rows[0][2] or ""))
        # the journal line names categories only, never the offending token
        self.assertIn("draft 1 of 3 rejected", out.getvalue())
        self.assertNotIn(offender, out.getvalue().split("brief id=")[0])
        print("\n  [redraft] draft 1 rejected (name-not-in-candidates) -> draft 2 published")

    def test_redrafting_stops_at_the_limit_and_the_run_still_fails(self):
        """A model that keeps inventing is not waved through on the third try: the limit
        is reached, the run is ok=0, and nothing is published."""
        planted = "HEADLINE: CAROL owes you the money.\n## Today\nx\n"
        model = StubModel(planted)
        with contextlib.redirect_stdout(io.StringIO()):
            code = brief.run(self._args(), model_call=model)
        self.assertEqual(code, brief.EXIT_FAILED)
        self.assertEqual(len(model.calls), brief.DEFAULT_ATTEMPTS)
        self.assertEqual([r["ok"] for r in self._runs()], [0])
        with contextlib.redirect_stdout(io.StringIO()):
            one = StubModel(planted)
            brief.run(self._args("--attempts", "1"), model_call=one)
        self.assertEqual(len(one.calls), 1, "--attempts 1 must not redraft")
        print(f"\n  [redraft] {brief.DEFAULT_ATTEMPTS} rejected drafts -> run failed, nothing published")

    def test_an_unreachable_model_is_not_redrafted(self):
        """Redrafting cannot fix a model that is down; it must fail on the first call."""
        model = StubModel(raise_exc=brief.BriefError("down"))
        with contextlib.redirect_stdout(io.StringIO()):
            code = brief.run(self._args(), model_call=model)
        self.assertEqual(code, brief.EXIT_FAILED)
        self.assertEqual(len(model.calls), 1, "a model-call failure was retried")

    def test_a_published_run_is_recorded_ok1_with_the_rows_it_actually_wrote(self):
        """(2) ok=1 and rows_upserted is OBSERVED, not a constant."""
        with contextlib.redirect_stdout(io.StringIO()):
            code = brief.run(self._args(), model_call=EchoModel())
        self.assertEqual(code, brief.EXIT_OK)
        runs = self._runs()
        self.assertEqual(len(runs), 1, runs)
        run = runs[0]
        self.assertEqual(run["ok"], 1)
        self.assertIsNone(run["error"], f"a published run carried an error: {run['error']}")
        self.assertEqual(run["rows_in"], 0, "rows_in is honestly 0: nothing read upstream")
        # observed, not assumed: compare to what is actually in brief
        con = brief.open_db(SCRATCH, readonly=True)
        written = con.execute("SELECT COUNT(*) FROM brief").fetchone()[0]
        con.close()
        self.assertEqual(run["rows_upserted"], written,
                         f"rows_upserted {run['rows_upserted']} != brief rows written {written}")
        self.assertEqual(run["collector_ver"], "brief.py/local-model",
                         f"collector_ver should identify this generator and its model: "
                         f"{run['collector_ver']!r}")
        print(f"\n  [run log] published run -> ok=1, rows_upserted={run['rows_upserted']}, "
              f"collector_ver={run['collector_ver']!r}")

    def test_two_runs_on_the_same_date_produce_two_rows(self):
        """(3) APPEND-ONLY, unlike `brief`: a failing day followed by a repaired day must
        not erase the evidence that it failed."""
        with contextlib.redirect_stdout(io.StringIO()):
            brief.run(self._args(), model_call=StubModel(raise_exc=brief.BriefError("down")))
            brief.run(self._args(), model_call=EchoModel())     # same --now, same date
        runs = self._runs()
        self.assertEqual(len(runs), 2,
                         f"the run log superseded instead of appending: {len(runs)} row(s)")
        self.assertEqual([r["ok"] for r in runs], [0, 1],
                         f"expected a failed run then a repaired one: {[r['ok'] for r in runs]}")
        # and the brief table DID supersede — that is the documented asymmetry
        con = brief.open_db(SCRATCH, readonly=True)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM brief").fetchone()[0], 1,
                         "brief should still hold one row per date")
        con.close()
        print(f"\n  [run log] two runs, one date -> {[r['ok'] for r in runs]} "
              f"(2 run rows, 1 brief row)")

    def test_no_source_health_row_is_ever_written_for_lifeos(self):
        """(4) A self-reported 'freshness' for our own layer would be a number with no
        witness. Plant the temptation: run several times across different days."""
        for offset in range(3):
            with contextlib.redirect_stdout(io.StringIO()):
                args = brief.build_parser().parse_args(
                    ["--db", str(SCRATCH), "--now", f"2026-11-{5 + offset:02d}T05:00:00Z"])
                brief.run(args, model_call=EchoModel())
        con = brief.open_db(SCRATCH, readonly=True)
        n = con.execute("SELECT COUNT(*) FROM source_health WHERE source='lifeos'").fetchone()[0]
        total = con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        runs = con.execute("SELECT COUNT(*) FROM ingest_run WHERE source='lifeos'").fetchone()[0]
        con.close()
        self.assertGreaterEqual(runs, 2, "probe did not run enough to be meaningful")
        self.assertEqual(n, 0,
                         f"source_health was written for 'lifeos' ({n} row(s)) — there is no "
                         "collector freshness to claim, only run outcomes")
        # and we did not write ANY source_health row either
        # schema.sql seeds exactly 7 source_health rows; we must not add an eighth
        self.assertEqual(total, 7, f"source_health row count changed: {total} (schema seeds 7)")
        print(f"\n  [source_health] {runs} runs, 0 rows for 'lifeos', seeded set intact ({total})")

    def test_a_dry_run_writes_no_run_row(self):
        """--dry-run is not an execution. Logging it would let a preflight inflate the run
        log and make 'the job last ran at' a lie."""
        before = len(self._runs())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = brief.run(self._args("--dry-run"), model_call=EchoModel())
        self.assertEqual(code, brief.EXIT_OK)
        self.assertEqual(len(self._runs()), before,
                         "a dry run wrote an ingest_run row")
        self.assertIn("no brief row and no ingest_run row", out.getvalue())
        print("\n  [run log] dry run -> no run row written")

    def test_the_run_rows_started_and_finished_stamps_are_canonical_utc(self):
        with contextlib.redirect_stdout(io.StringIO()):
            brief.run(self._args(), model_call=EchoModel())
        run = self._runs()[0]
        for field in ("started_at", "finished_at"):
            self.assertRegex(run[field], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$",
                             f"{field} is not canonical UTC: {run[field]!r}")
        self.assertLessEqual(run["started_at"], run["finished_at"])
        print(f"\n  [run log] stamps {run['started_at']} .. {run['finished_at']}")


# =========================================================================== #
# 4b. the CLI: exit codes, the --db path, and "a dry run writes nothing"
# =========================================================================== #
class TestCli(unittest.TestCase):
    """The documented nightly invocation is `python3 readmodel/brief.py`, so the CLI is
    part of the contract. Each case pins its EXIT CODE, because the orchestrator (and
    later a Hermes cron) branches on it."""

    def setUp(self):
        self.con = fresh_db()
        self.con.close()

    def _args(self, *extra):
        return brief.build_parser().parse_args(["--db", str(SCRATCH), *extra])

    def _rows(self):
        con = sqlite3.connect(SCRATCH)
        n = con.execute("SELECT COUNT(*) FROM brief").fetchone()[0]
        con.close()
        return n

    def test_dry_run_writes_nothing_and_exits_0(self):
        before = self._rows()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = brief.run(self._args("--dry-run", "--now", RUN_NOW),
                             model_call=StubModel(raise_exc=AssertionError("dry run called the model")))
        self.assertEqual(code, brief.EXIT_OK)
        self.assertEqual(self._rows(), before, "a dry run wrote to the database")
        printed = out.getvalue()
        self.assertIn("topics walked: 4", printed)
        self.assertIn("brief_date (local America/Chicago): 2026-11-04", printed)

    def test_a_dry_run_cannot_write_even_by_accident(self):
        """open_db(readonly=True) also sets PRAGMA query_only, so a write is refused at
        the SQLite layer rather than by convention."""
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("INSERT INTO meta(key,value) VALUES('x','y')")
        finally:
            con.close()

    def test_published_run_exits_0_and_leaves_one_published_row(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = brief.run(self._args("--now", RUN_NOW), model_call=EchoModel())
        self.assertEqual(code, brief.EXIT_OK, out.getvalue())
        con = sqlite3.connect(SCRATCH)
        rows = con.execute("SELECT brief_date, status, window_start_utc, window_end_utc"
                           " FROM brief").fetchall()
        con.close()
        self.assertEqual(rows, [("2026-11-04", "published", None, RUN_NOW)])

    def test_failed_run_exits_1_and_still_writes_the_row_for_debugging(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = brief.run(self._args("--now", RUN_NOW),
                             model_call=StubModel(raise_exc=brief.BriefError("endpoint down")))
        self.assertEqual(code, brief.EXIT_FAILED, out.getvalue())
        self.assertIn("problem: local model call failed", out.getvalue())
        con = sqlite3.connect(SCRATCH)
        self.assertEqual(con.execute("SELECT status FROM brief").fetchall(), [("failed",)])
        con.close()
        # and it is not served
        con = brief.open_db(SCRATCH, readonly=True)
        self.assertIsNone(brief.brief_to_publish(con))
        con.close()

    def test_the_exit_code_mapping_is_pinned_published_0_failed_1(self):
        """AGENTS rule 10 / the orchestrator's ask: do not CLAIM an exit code, observe it.
        Driven through main() in a CHILD process so the status is the one a cron job sees
        (the parent's `$?` was the pager's, which is how the confusion started)."""
        child = textwrap.dedent('''
            import sys; sys.path.insert(0, ".")
            import brief, test_brief as T
            T.fresh_db()
            mode = sys.argv[1]
            stub = (T.EchoModel() if mode == "published"
                    else T.StubModel(raise_exc=brief.BriefError("endpoint down")))
            args = brief.build_parser().parse_args(["--db", str(T.SCRATCH), "--now", T.RUN_NOW])
            sys.exit(brief.run(args, model_call=stub))
        ''')
        observed = {}
        for mode in ("published", "failed"):
            p = subprocess.run([sys.executable, "-c", child, mode],
                               cwd=str(HERE), capture_output=True, text=True)
            observed[mode] = p.returncode
            if mode == "failed":
                self.assertIn("status=failed", p.stdout, p.stdout + p.stderr)
        self.assertEqual(observed, {"published": 0, "failed": 1},
                         f"a failed brief must NOT exit 0 or a cron cannot tell quiet "
                         f"from rejected; observed {observed}")

    def test_a_rerun_with_a_dead_model_does_not_publish_a_hollow_brief(self):
        """REGRESSION, measured 2026-11-04: on a re-run the brief being regenerated is
        itself 'an earlier brief', so its own event_ids/conflict_ids excluded every row;
        the empty candidate set is the one path that skips the model, so a dead model
        published 'nothing needs you today' with ZERO ids and exited 0."""
        con = brief.open_db(SCRATCH)
        first = brief.build_brief(con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(first.row.status, "published", first.row.problems)
        self.assertGreater(len(first.candidate_set.all_candidates()), 0,
                           "fixture must guarantee rows where a quiet day would be a bug")
        brief.save_brief(con, first.row)
        con.commit()

        rerun = brief.build_brief(con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(
            [c.key for c in rerun.candidate_set.all_candidates()],
            [c.key for c in first.candidate_set.all_candidates()],
            "a re-run excluded its own output and selected a different (or empty) set")
        self.assertEqual(rerun.candidate_set.window.replaced_brief_id, first.row and 1)

        dead = brief.build_brief(con, run_instant=RUN_NOW_DT,
                                 model_call=StubModel(raise_exc=brief.BriefError("down")))
        self.assertEqual(dead.row.status, "failed",
                         "a re-run with a dead model published anyway")
        self.assertTrue(dead.row.event_ids or dead.row.conflict_ids,
                        "the failed re-run recorded no ids to debug with")
        con.close()

    def test_a_bad_date_exits_2_without_writing(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(brief.run(self._args("--date", "2026-13-40")), brief.EXIT_ARGS)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(brief.run(self._args("--now", "2026-11-05T05:00:00")), brief.EXIT_ARGS)
        self.assertEqual(self._rows(), 0)

    def test_a_pinned_date_resolves_to_that_local_day(self):
        instant = brief.resolve_run_instant(now=None, day="2026-11-04")
        self.assertEqual(brief.local_brief_date(instant), "2026-11-04")
        # a UTC-midnight instant would land on the WRONG local day; noon local cannot
        self.assertEqual(brief.local_brief_date(brief.parse_utc("2026-11-04T05:00:00Z")), "2026-11-03")

    def test_brief_for_date_serves_only_published_rows(self):
        con = brief.open_db(SCRATCH)
        built = brief.build_brief(con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        brief.save_brief(con, built.row)
        con.commit()
        self.assertIsNotNone(brief.brief_for_date(con, "2026-11-04"))
        self.assertIsNone(brief.brief_for_date(con, "2026-11-05"))
        con.execute("UPDATE brief SET status = 'failed'")
        con.commit()
        self.assertIsNone(brief.brief_for_date(con, "2026-11-04"),
                          "brief_for_date returned a row that is not published")
        con.close()


# =========================================================================== #
# 5. the generator never touches the live read model or the network on import
# =========================================================================== #
class TestIsolation(unittest.TestCase):
    def test_module_never_references_the_live_db_in_its_write_path(self):
        """Static check with a positive control, so it cannot pass by inspecting nothing:
        DB_PATH must exist as the default, and no module-level code may open it."""
        source = (HERE / "brief.py").read_text()
        self.assertIn('DB_PATH = HERE / "lifeos.db"', source)   # the default exists
        # Count CONNECT CALL SITES, not every mention: the "create it first" error message
        # contains an example `sqlite3.connect(...)` inside a string, and counting that
        # would be a false alarm (rule 6's cousin — a guard that cries wolf).
        opened = re.findall(r'(?<!["\'])sqlite3\.connect\(', source)
        body_only = source
        # both connects live in open_db(): one read-only, one read-write
        self.assertEqual(len(opened), 2,
                         f"expected the two connects in open_db(), found {len(opened)}")
        body = body_only[body_only.index("def open_db"):body_only.index("def build_parser")]
        in_open_db = len(re.findall(r'(?<!["\'\\])sqlite3\.connect\(', body))
        self.assertEqual(in_open_db, len(opened),
                         "a sqlite3.connect outside open_db() would open a file we did not name")
        self.assertIn("?mode=ro", body)
        self.assertNotRegex(body_only.split("def open_db")[0], r'sqlite3\.connect\(',
                            "a module-level connect would open the DB on import")
        # and the CLI thread the caller's path through: every call site names --db
        run_body = body_only[body_only.index("def run(args"):body_only.index("def main(")]
        self.assertIn("args.db", run_body)
        self.assertIn("open_db(target", run_body)

    def test_the_verify_db_is_gitignored_and_so_is_the_live_db(self):
        out = subprocess.run(["git", "check-ignore", "-v",
                              str(SCRATCH), str(SCRATCH) + "-wal", str(LIVE_DB)],
                             cwd=HERE.parent, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, f"git does not ignore the scratch DB:\n{out.stdout}{out.stderr}")
        lines = [l for l in out.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 3, f"expected 3 ignored paths, got: {out.stdout}")

    def test_no_fixture_contains_a_phone_number_or_an_email_domain(self):
        """PII guard on our own fixtures: no digits long enough to be a phone number, no
        '@' addresses, and only the placeholder names the schema docs use."""
        source = Path(__file__).read_text()
        strings = re.findall(r'"([^"\n]{6,})"', source)
        phone_like = [s for s in strings if re.search(r"\d{7,}", s) and "2026-" not in s and "/" not in s]
        self.assertEqual(phone_like, [], f"possible PII in fixtures: {phone_like}")
        self.assertNotIn("@", "".join(re.findall(r"'([a-z]+\.[a-z]+@[^']*)'", source)),
                         "an email address leaked into the fixtures")
        for name in ("ALICE", "BOB", "CHILD", "ME"):
            self.assertIn(name, source)


# =========================================================================== #
# 4a-ter. The swap lock (W-34): the brief writer cannot fall into a rebuild's swap
# =========================================================================== #
import fcntl  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


class TestSwapLock(unittest.TestCase):
    """build.sh holds `<db>.swap.lock` EXCLUSIVELY from its state read to its post-swap
    check. brief.py's write path takes it SHARED, then opens a FRESH write connection, and
    releases it after closing. No lock in 15 s -> exit 4 and not one row written."""

    def setUp(self):
        fresh_db().close()
        self.lock_path = brief.swap_lock_path(SCRATCH)
        self.fd = None
        self.timer = None

    def tearDown(self):
        if self.timer is not None:
            self.timer.cancel()
        self._release()
        try:
            os.unlink(self.lock_path)
        except FileNotFoundError:
            pass

    def _hold(self, seconds):
        self.fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.timer = threading.Timer(seconds, self._release)
        self.timer.start()

    def _release(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _args(self):
        return brief.build_parser().parse_args(["--db", str(SCRATCH), "--now", RUN_NOW])

    def _counts(self):
        con = brief.open_db(SCRATCH, readonly=True)
        try:
            return (con.execute("SELECT COUNT(*) FROM brief").fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM ingest_run WHERE source='lifeos'").fetchone()[0])
        finally:
            con.close()

    def test_default_wait_is_fifteen_seconds(self):
        self.assertEqual(brief.SWAP_LOCK_WAIT_S, 15.0)

    def test_a_write_waits_for_the_swap_then_lands(self):
        """Held for 3 s: the run answers only after release, and then it wrote."""
        self.assertEqual(self._counts(), (0, 0), "fixture must start with no brief and no run")
        self._hold(3.0)
        sent = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()):
            code = brief.run(self._args(), model_call=EchoModel())
        elapsed = time.monotonic() - sent
        self.assertEqual(code, brief.EXIT_OK)
        self.assertGreaterEqual(elapsed, 2.5, f"returned after {elapsed:.2f}s: it did not wait")
        self.assertEqual(self._counts(), (1, 1))

    def test_no_lock_in_time_exits_4_and_writes_nothing(self):
        """Held past the wait (lowered from 15 s so the suite stays fast): exit 4, and
        neither a brief row nor an ingest_run row."""
        self._hold(20.0)
        saved = brief.SWAP_LOCK_WAIT_S
        brief.SWAP_LOCK_WAIT_S = 1.0
        try:
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = brief.run(self._args(), model_call=EchoModel())
        finally:
            brief.SWAP_LOCK_WAIT_S = saved
        self.assertEqual(code, brief.EXIT_LOCKED)
        self.assertEqual(brief.EXIT_LOCKED, 4)
        self.assertIn("swap", err.getvalue())
        self.assertEqual(self._counts(), (0, 0), "a refused run still wrote")

    def test_a_lock_that_cannot_be_created_is_a_failure_not_a_skip(self):
        saved = brief.swap_lock_path
        brief.swap_lock_path = lambda db: "/nonexistent-dir-for-w34/x.swap.lock"
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = brief.run(self._args(), model_call=EchoModel())
        finally:
            brief.swap_lock_path = saved
        self.assertEqual(code, brief.EXIT_LOCKED)
        self.assertEqual(self._counts(), (0, 0))

    def test_the_write_connection_is_opened_fresh_and_only_under_the_lock(self):
        """A handle opened before the lock would point at a replaced file. Record, at the
        instant each connection is opened, whether another process could take the lock
        exclusively: for the WRITE handle it must be held; the selection handle is read-only."""
        seen = []
        real = brief.open_db

        def spy(path=None, *, readonly=False):
            probe = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = False
                    fcntl.flock(probe, fcntl.LOCK_UN)
                except OSError:
                    held = True
            finally:
                os.close(probe)
            seen.append((readonly, held))
            return real(path, readonly=readonly)

        brief.open_db = spy
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = brief.run(self._args(), model_call=EchoModel())
        finally:
            brief.open_db = real
        self.assertEqual(code, brief.EXIT_OK)
        writes = [held for readonly, held in seen if not readonly]
        self.assertEqual(len(writes), 1, f"expected one write connection, saw {seen}")
        self.assertTrue(writes[0], "the write connection was opened WITHOUT the swap lock held")
        reads = [readonly for readonly, _ in seen if readonly]
        self.assertTrue(reads, "selection must read through a read-only handle")
        self.assertEqual(seen[0][0], True, "selection must come before the write connection")


class PillarTopicsTests(unittest.TestCase):
    """W-96 (PRJ-16): schema.sql's 5 seeded pillar topics gate candidate selection strictly by pillar."""

    def setUp(self):
        self.db = ScratchDB()
        self.con = self.db.build(legacy_topics=False)

    def tearDown(self):
        self.con.close()

    def test_five_seeded_pillars_select_strictly_without_cross_pillar_leakage(self):
        topics = brief.load_topics(self.con)
        self.assertEqual(
            [(t.slug, t.pillar) for t in topics],
            [
                ("faith_people", "faith_people"),
                ("health", "health"),
                ("career", "career"),
                ("creative_learning", "creative_learning"),
                ("life_ops", "life_ops"),
            ],
        )
        # Stamp explicit pillars on synthetic rows in the 24h window
        self.con.execute("UPDATE event SET pillar = NULL, pillar_source = NULL")
        self.con.execute("UPDATE conflict SET pillar = NULL, pillar_source = NULL")
        self.con.execute(
            "INSERT INTO event (source, source_store, body_ref, occurred_at, occurred_at_utc,"
            " time_basis, tz_offset_minutes, channel, direction, participants, thread_key,"
            " dedupe_key, title, summary, body, attention_score, tier, has_action, pillar, pillar_source)"
            " VALUES ('sms','sms','sms#p1','2026-11-04T18:00:00','2026-11-05T00:00:00Z','local_naive',-360,"
            " '1:1','inbound','[2]','t:p1','pillar|1','ALICE school pickup','School pickup','School pickup',0.85,'now',1,'faith_people','rule')"
        )
        self.con.execute(
            "INSERT INTO event (source, source_store, body_ref, occurred_at, occurred_at_utc,"
            " time_basis, tz_offset_minutes, channel, direction, participants, thread_key,"
            " dedupe_key, title, summary, body, attention_score, tier, has_action, pillar, pillar_source)"
            " VALUES ('calendar','events','cal#p2','2026-11-04T19:00:00','2026-11-05T01:00:00Z','local_naive',-360,"
            " 'calendar','self','[1]','t:p2','pillar|2','Dentist checkup','Dentist','Dentist',0.80,'now',1,'health','rule')"
        )
        self.con.execute(
            "INSERT INTO event (source, source_store, body_ref, occurred_at, occurred_at_utc,"
            " time_basis, tz_offset_minutes, channel, direction, participants, thread_key,"
            " dedupe_key, title, summary, body, attention_score, tier, has_action, pillar, pillar_source)"
            " VALUES ('notification','funnel','notif#p3','2026-11-04T20:00:00Z','2026-11-04T20:00:00Z','utc',0,"
            " 'system','inbound','[]','t:p3','pillar|3','Teams standup ping','Teams standup','Teams standup',0.75,'now',1,'career','rule')"
        )
        self.con.commit()

        window = brief.resolve_window(self.con, RUN_NOW_DT)
        cset = brief.select_candidates(self.con, topics, window, RUN_NOW_DT)
        by_slug = {tc.topic.slug: tc.candidates for tc in cset.topics}

        self.assertEqual([c.title for c in by_slug["faith_people"]], ["ALICE school pickup"])
        self.assertEqual([c.title for c in by_slug["health"]], ["Dentist checkup"])
        self.assertEqual([c.title for c in by_slug["career"]], ["Teams standup ping"])
        self.assertEqual(by_slug["creative_learning"], [])
        self.assertEqual(by_slug["life_ops"], [])

        # Full end-to-end build + verify with EchoModel produces a publishable 5-pillar brief
        built = brief.build_brief(self.con, run_instant=RUN_NOW_DT, model_call=EchoModel())
        self.assertEqual(built.row.status, "published", built.row.problems)
        for heading in ("## Faith & People", "## Health", "## Career", "## Creative & Learning", "## Life Ops"):
            self.assertIn(heading, built.row.body)

        # Rule 10 plant: removing pillar gate lets career row leak into faith_people
        no_pillar_topic = dataclasses.replace(topics[0], pillar=None)
        leaked = brief._eligible_rows(self.con, no_pillar_topic, window, run_instant=RUN_NOW_DT)
        self.assertIn("Teams standup ping", [r["title"] for r in leaked])


if __name__ == "__main__":
    unittest.main(verbosity=2)
