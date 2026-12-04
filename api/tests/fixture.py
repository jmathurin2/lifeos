"""Synthetic read model for tests — ALICE / BOB / CHILD only.

Builds a throwaway SQLite file from `readmodel/schema.sql` and fills it with an invented
household. Nothing in here comes from the real database, and nothing in here may: the
fixture is committed to this repo, so a single copied upstream value would be a leak
(`AGENTS.md` rule 2/3). Phone-shaped values are deliberately fake (`+15550100001`,
matching the +1-555-01xx reserved range) so nobody can mistake them for a real number.

The fixture is shaped to make each of the five §4 rules FAIL if the implementation
regresses:

* **`occurred_at` vs `occurred_at_utc`** — four SMS rows carry verbatim upstream wall clock
  (`local_naive`, -6 h) so the raw column is six hours off the corrected one. A timeline
  window on `occurred_at` misses them entirely.
* **the SMS double count** — the same four messages exist in `source_store='sms'` AND
  `source_store='events'`, with `events.ingest_run` reporting the subset. Summing
  `source='sms'` gives 8; the correct answer is 4.
* **empty brief** — `brief` is never populated (that is the real state, and the route must
  say `not_generated`).
* **name coincidence** — `v_crossref` matches through `person`, and one shared person is a
  placeholder (`role='unknown'`, the CHILD label) so both `match_basis` values exist.
* **infra nesting** — one `scope='source'` row with two collectors, one of them `dead`
  with `visibility='none'` and `rows_visible=0`.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

# tests/ -> api/ -> repo root
SCHEMA = Path(__file__).resolve().parents[2] / "readmodel" / "schema.sql"

import sys  # noqa: E402

sys.path.insert(0, str(SCHEMA.parent))
import ids as idmap  # noqa: E402  (W-33: event.id = BASE[source_store] + source_row_id)
WEATHER_PY = Path(__file__).resolve().parents[2] / "readmodel" / "weather.py"

# The fixture's whole clock is a fixed instant, so no test depends on "now".
NOW = "2026-11-03T22:40:11Z"
# One hour window used by the timeline tests: 2026-11-03T21:00Z .. 22:00Z.
# `occurred_at` is upstream text VERBATIM since 2026-11-03 (§4 rule 6): no invented `Z`.
# sms.db writes microsecond stamps, funnel writes epoch ms, so the fixture uses the same
# shapes the real stores produce. `occurred_at_utc` is that wall clock corrected by
# `tz_offset_minutes`; with offset -360 (US Central, CST) wall clock 15:00 IS 21:00 UTC.
# The schema's CHECK rejects a `local_naive` row whose `occurred_at` ends in 'Z'.
T0 = "2026-11-03T21:00:00Z"
T0_LOCAL = "2026-11-03T15:00:00.206000"     # sms.db style: naive, microseconds
T1 = "2026-11-03T21:30:00Z"
T1_LOCAL = "2026-11-03T15:30:00"            # bare naive, second precision
# Row 103: wall clock 21:30 (looks INSIDE the 21:00-22:00 window) corrects to 03:30 UTC the
# NEXT day (outside). A window on the raw column returns it; one on the corrected column
# does not. A row with a nonzero hour difference, in the direction that matters.
T_OUTSIDE = "2026-11-04T03:30:00Z"
T_OUTSIDE_LOCAL = "2026-11-03 21:30:00"     # space separator, as events.db writes it

# `schema.sql` seeds ids 1-10 (`scope='source'`) and 7 `source_health` rows. The fixture
# therefore never INSERTs a source connection — it UPDATES the seeded ones (so the test
# proves the API works against the schema's own vocabulary) and only INSERTs collectors.
# The real read model's collectors (ids 11-21) are NOT the fixture's, on purpose: a test
# that depends on the shape of production data explains nothing when it passes.
CONNECTION_OVERRIDES = [
    # (id, status, note)
    (3, "partial", "Synthetic: RCS 1:1 threads never arrive."),
    (9, "partial", "Synthetic: no mailbox reader yet."),
    (8, "ok", "Synthetic probes."),
]

CONNECTIONS = [
    # (id, name, display_name, kind, scope, parent_id, cadence, status, note)
    (101, "sms-sync:konnectd", "SMS via Konnectd", "sqlite", "collector", 3, "continuous", "ok",
     "Synthetic live collector."),
    (102, "sms-sync:kdeconnect", "SMS via KDE Connect", "sqlite", "collector", 3, "continuous", "dead",
     "Synthetic dead collector since 2026-04-19."),
    (108, "infra:disk-probe", "Disk probe", "script", "collector", 8, "hourly", "partial",
     "Synthetic probe."),
]

# (connection_id, source, visibility, rows_visible, coverage_start, coverage_end,
#  staleness_seconds, caveat). `UNIQUE(connection_id, source)`, so these REPLACE the
# schema's seed rows rather than duplicating them.
SOURCE_HEALTH = [
    (1, "eventlog", "full", 2, "2026-10-27T12:00:00Z", "2026-11-03T22:00:00Z", 2411,
     "Synthetic spine."),
    (1, "ledger", "full", 1, "2026-06-14T05:00:00Z", "2026-11-02T06:00:00Z", 146351,
     "Synthetic ledger."),
    (2, "calendar", "partial", 2, "2026-10-25T00:00:00Z", "2026-11-18T00:30:00Z", -1261529,
     "Synthetic rolling window only."),
    (3, "sms", "partial", 4, "2026-11-03T20:00:00Z", "2026-11-03T21:30:00Z", 4200,
     "Synthetic: RCS 1:1 threads never arrive."),
    (4, "notification", "partial", 2, "2026-11-03T19:00:00Z", "2026-11-03T22:00:00Z", 2411,
     "Synthetic funnel retains ~3 days."),
    (9, "email", "partial", 0, None, None, None, "Synthetic: no mailbox reader yet."),
    (8, "infra", "full", 1, "2026-11-03T20:00:00Z", "2026-11-03T20:00:00Z", 9611,
     "Synthetic probes."),
    # a collector's own health row: `none` -> the envelope/route must say `dead`
    (101, "sms", "partial", 4, "2026-11-03T20:00:00Z", "2026-11-03T21:30:00Z", 4200,
     "Synthetic live collector."),
    (102, "sms", "none", 0, None, None, None, "Synthetic dead collector."),
]

PERSONS = [
    # (id, display_name, alias, role, upstream_actor, upstream_connection)
    (1, "ME", "ME", "self", "ME", 1),
    (2, "ALICE", "ALICE", "adult", "ALICE", 1),
    (3, "BOB", "BOB", "adult", "BOB", 1),
    (4, "CHILD", "CHILD", "unknown", "CHILD-label", 1),
]

# event rows. Columns kept short; see schema.sql for the full set.
# (id, source, source_store, connection_id, actor_id, occurred_at, occurred_at_utc,
#  time_basis, tz_offset_minutes, channel, direction, thread_key, title, summary,
#  participants, attention_score, has_action, window_start_at, window_end_at, source_row_id)
# The first column is the row's NAME in this fixture (and in the comments of test_api.py), which
# is also its `source_row_id`. The row's real `event.id` is derived from it and its store, as
# the importers do (W-33): sms 101 -> 1_000_000_101, funnel 301 -> 2_000_000_301, events 401 -> 401.
EVENTS = [
    # --- four SMS messages: raw store + the events-spine duplicate of each -----------
    (101, "sms", "sms", None, 2, T0_LOCAL, T0, "local_naive", -360, "1:1", "inbound", "thread-A",
     "Synthetic SMS 1", "Synthetic body 1.", "[2]", 0.20, 0, None, None, 101),
    (102, "sms", "sms", None, 2, T1_LOCAL, T1, "local_naive", -360, "1:1", "outbound", "thread-A",
     "Synthetic SMS 2", "Synthetic body 2.", "[2]", 0.20, 0, None, None, 102),
    # this one sits OUTSIDE the 21:00-22:00 UTC window by its corrected time, but INSIDE
    # it by its raw local time. The §4(1) test turns on this row.
    (103, "sms", "sms", None, 3, T_OUTSIDE_LOCAL, T_OUTSIDE, "local_naive", -360, "1:1", "inbound",
     "thread-B", "Synthetic SMS 3", "Synthetic body 3.", "[3]", 0.20, 0, None, None, 103),
    (104, "sms", "sms", None, 3, "2026-11-01T10:00:00", "2026-11-01T16:00:00Z", "local_naive", -360,
     "1:1", "inbound", "thread-B", "Synthetic SMS 4", "Synthetic body 4.", "[3]", 0.20, 0, None, None, 104),
    # the same four, as events.db holds them (same timestamps, same threads, same dirs)
    (201, "sms", "events", 1, 2, T0_LOCAL, T0, "local_naive", -360, "1:1", "inbound", "thread-A",
     "Synthetic SMS 1", "Synthetic body 1.", "[2]", 0.20, 0, None, None, 201),
    (202, "sms", "events", 1, 2, T1_LOCAL, T1, "local_naive", -360, "1:1", "outbound", "thread-A",
     "Synthetic SMS 2", "Synthetic body 2.", "[2]", 0.20, 0, None, None, 202),
    (203, "sms", "events", 1, 3, T_OUTSIDE_LOCAL, T_OUTSIDE, "local_naive", -360, "1:1", "inbound",
     "thread-B", "Synthetic SMS 3", "Synthetic body 3.", "[3]", 0.20, 0, None, None, 203),
    (204, "sms", "events", 1, 3, "2026-11-01T10:00:00", "2026-11-01T16:00:00Z", "local_naive", -360,
     "1:1", "inbound", "thread-B", "Synthetic SMS 4", "Synthetic body 4.", "[3]", 0.20, 0, None, None, 204),
    # --- one notification, true UTC, actionable (it is the inbox's event arm) --------
    (301, "notification", "funnel", None, 2, "2026-11-03T21:45:00Z", "2026-11-03T21:45:00Z", "utc", 0,
     None, "inbound", "notif:com.example", "Synthetic notification", "Synthetic notification body.",
     "[2]", 0.90, 1, None, None, 301),
    # --- calendar meeting that ALICE attended, used by /crossref --------------------
    (401, "calendar", "events", 1, 2, "2026-11-03T16:00:00", "2026-11-03T22:00:00Z", "local_naive", -360,
     "calendar", "self", "cal:alice", "Synthetic meeting", None, "[2]", 0.50, 0,
     "2026-11-03T22:00:00Z", "2026-11-03T23:00:00Z", 401),
    # --- a calendar meeting whose only participant is the CHILD placeholder ---------
    (402, "calendar", "events", 1, 4, "2026-11-03T16:00:00", "2026-11-03T22:00:00Z", "local_naive", -360,
     "calendar", "self", "cal:child", "Synthetic child meeting", None, "[4]", 0.50, 0,
     "2026-11-03T22:00:00Z", "2026-11-03T23:00:00Z", 402),
    # a message from the CHILD inside that meeting's window -> name_coincidence
    (302, "notification", "funnel", None, 4, "2026-11-03T22:10:00Z", "2026-11-03T22:10:00Z", "utc", 0,
     None, "inbound", "notif:com.kid", "Synthetic kid notification", "Synthetic kid body.",
     "[4]", 0.30, 0, None, None, 302),
    # --- infra rows, so the infra connection is not lying about being fine ---------
    (501, "infra", "events", 9, None, "2026-11-03T20:00:00Z", "2026-11-03T20:00:00Z", "utc", 0,
     "infra", "self", "infra", "Synthetic disk warning", None, "[]", 0.30, 0, None, None, 501),
]

# (id, kind, severity, event_id, person_id, connection_id, channel, source,
#  attention_contribution, title, detail, opened_at, opened_at_utc, due_at, due_at_utc,
#  time_basis)
#
# The two clocks are deliberately DIFFERENT and the naive/corrected pair is realistic: the
# upstream conflict writer stamps naive local wall clock carrying a `Z` it did not earn (the
# schema says so), so `opened_at` is 6 h behind `opened_at_utc` exactly like a real row.
# A test that sorted or rendered on `opened_at` would then be wrong in a way the `-utc`
# column is not — which is the point of §4 rule 5.
LOCAL_OFFSET = "-06:00"  # US Central, matching tz_offset_minutes=-360

CONFLICTS = [
    # commitment past due: has a detector deadline (`due_at`), the case that must be
    # captioned as a DEADLINE rather than "happened at"
    (1, "commitment_due_passed", "medium", idmap.event_id("sms", 101), None, None, None, "sms", 0.42,
     "Synthetic flimnap planetoid", "Synthetic detail.",
     "2026-11-02T06:00:00", "2026-11-02T12:00:00Z", "2026-11-03T09:30:00", T1, "local_naive"),
    # silent channel: no event at all, so no linked event instant either
    (2, "silent_1to1_channel", "high", None, 2, 3, "1:1", "sms", 0.71,
     "Synthetic dribblewort canyon", "Synthetic detail.",
     "2026-11-01T06:00:00", "2026-11-01T12:00:00Z", None, None, "local_naive"),
    (3, "stale_source", "medium", None, None, 3, None, "sms", 0.30,
     "Synthetic quibbleford lamp", "Synthetic detail.",
     "2026-11-03T06:00:00", "2026-11-03T12:00:00Z", None, None, "local_naive"),
    # linked to an event, so `event_occurred_at_utc` is populated — and it is NOT this
    # row's detector clock (the fixture event 501 sits at 20:00Z, not 12:00Z)
    (4, "unexplained_event", "info", 501, None, None, None, "infra", 0.05,
     "Synthetic zorblatt xenon quill", "Synthetic detail.",
     "2026-11-03T06:00:00", "2026-11-03T12:00:00Z", None, None, "local_naive"),
]

INGEST_RUNS = [
    # (connection_id, source, started_at, finished_at, rows_in, rows_upserted, ok)
    (1, "sms", "2026-11-03T22:39:16Z", "2026-11-03T22:39:20Z", 4, 4, 1),
    (3, "sms", "2026-11-03T22:39:18Z", "2026-11-03T22:39:30Z", 4, 4, 1),
    (5, "eventlog", "2026-11-03T22:39:16Z", "2026-11-03T22:39:17Z", 2, 2, 1),
]

# What the /health SMS assertion compares against: the raw store's own view of itself,
# written here by the fixture builder (not by the API) so the test cannot be tautological.
UPSERT_SQL = """
INSERT OR REPLACE INTO event
  (id, source, source_store, connection_id, actor_id, occurred_at, occurred_at_utc,
   time_basis, tz_offset_minutes, channel, direction, thread_key, dedupe_key,
   title, summary, body, participants, attention_score, has_action,
   window_start_at, window_end_at, source_row_id)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def dedupe(source: str, store: str, row_id: int) -> str:
    return f"fixture|{source}|{store}|{row_id}"


def schema_sha256() -> str:
    """sha256 of the `schema.sql` this fixture applies — the honest stamp."""
    import hashlib

    return hashlib.sha256(SCHEMA.read_bytes()).hexdigest()


def stamp(db_path: Path | str, *, schema_sha256_value: str | None = None,
          built_at: str | None = None, omit_built_at: bool = False) -> None:
    """Stamp `meta`, exactly as `readmodel/build.sh` does (commit 199a734).

    Pass `schema_sha256_value` to write a deliberately WRONG sha — that is how the
    `different` provenance state is tested without needing a second schema on disk.
    Pass `None` for the honest (on-disk) hash.

    `built_at` defaults to the REAL clock, not `NOW`: the API judges the build's age against
    its own clock (W-39), so a fixture stamped with the frozen 2026-11-03 would read as a
    stopped refresh in every test. Pass an explicit stamp to plant an old or unreadable one,
    or `omit_built_at=True` for a `meta` with no `built_at` row at all.
    """
    if built_at is None:
        built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con = sqlite3.connect(Path(db_path))
    try:
        con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT")
        for key, value in (
            ("schema_sha256", schema_sha256_value or schema_sha256()),
            *(() if omit_built_at else (("built_at", built_at),)),
        ):
            con.execute(
                "INSERT INTO meta(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        con.commit()
    finally:
        con.close()


def build(db_path: Path | str, *, stamp_meta: bool = True,
          schema_sha256_value: str | None = None) -> Path:
    """Create `db_path` from schema.sql and fill it with the fixture. Overwrites.

    Stamped current by default, so a fixture behaves like a freshly built read model.
    `stamp_meta=False` produces the pre-199a734 shape (no `meta` at all);
    `schema_sha256_value="deadbeef…"` produces a revision mismatch.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    for sidecar in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        if sidecar.exists():
            sidecar.unlink()
    con = sqlite3.connect(path)
    try:
        con.executescript(SCHEMA.read_text(encoding="utf-8"))

        # The schema seeded ids 1-10; update them, then add the fixture's collectors.
        con.executemany(
            "UPDATE connection SET status = ?, note = ?, updated_at = ? WHERE id = ?",
            [(st, note, NOW, cid) for cid, st, note in CONNECTION_OVERRIDES],
        )
        con.executemany(
            "INSERT INTO connection (id, name, display_name, upstream_path, kind, scope,"
            " parent_id, cadence, status, note) VALUES (?,?,?,'synthetic/path',?,?,?,?,?,?)",
            [(c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in CONNECTIONS],
        )
        # `UNIQUE(connection_id, source)`: replace the seed rows with the fixture's.
        con.execute("DELETE FROM source_health")
        con.executemany(
            "INSERT INTO source_health (connection_id, source, visibility, rows_visible,"
            " coverage_start, coverage_end, staleness_seconds, caveat, checked_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            [(*row, NOW) for row in SOURCE_HEALTH],
        )
        con.executemany(
            "INSERT INTO person (id, display_name, alias, role, upstream_actor,"
            " upstream_connection, is_household) VALUES (?,?,?,?,?,?,1)",
            PERSONS,
        )
        rows = []
        for e in EVENTS:
            (eid, source, store, conn_id, actor_id, occurred_at, occurred_at_utc, basis, offset,
             channel, direction, thread_key, title, summary, participants, score, has_action,
             w_start, w_end, src_row) = e
            # `body` is required by the event CHECK (`body IS NOT NULL OR body_ref IS NOT
            # NULL OR source='infra'`); a synthetic string keeps every row renderable.
            assert src_row == eid, "fixture rows are named by their source_row_id"
            eid = idmap.event_id(store, src_row)
            rows.append(
                (eid, source, store, conn_id, actor_id, occurred_at, occurred_at_utc, basis,
                 offset, channel, direction, thread_key, dedupe(source, store, eid),
                 title, summary or "", f"synthetic body for row {eid}", participants, score,
                 has_action, w_start, w_end, src_row)
            )
        con.executemany(UPSERT_SQL, rows)
        con.executemany(
            "INSERT INTO conflict (id, dedupe_key, upstream_row_id, kind, severity, event_id,"
            " person_id, connection_id, channel, source, attention_contribution, title, detail,"
            " opened_at, opened_at_utc, due_at, due_at_utc, time_basis)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # `upstream_row_id` is populated and unique because it is the key `build.sh` uses
            # to carry dismissals across a rebuild (conflict.id is NOT promised to survive).
            # A fixture with NULLs there would make any durability test silently pass on a
            # column production actually depends on.
            [(c[0], f"fixture|conflict|{c[0]}", 9000 + c[0], *c[1:]) for c in CONFLICTS],
        )
        con.executemany(
            "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in,"
            " rows_upserted, ok) VALUES (?,?,?,?,?,?,?)",
            INGEST_RUNS,
        )
        con.commit()
    finally:
        con.close()
    if stamp_meta:
        stamp(path, schema_sha256_value=schema_sha256_value)
    return path


def raw_sms_count(db_path: Path | str) -> int:
    """The fixture's own ground truth for SMS volume: rows the RAW store holds.

    Read straight from the file with a plain connection, deliberately NOT through the
    API's helpers, so `/health` cannot agree with itself by construction.
    """
    con = sqlite3.connect(Path(db_path))
    try:
        return con.execute(
            "SELECT COUNT(*) FROM event WHERE source = 'sms' AND source_store = 'sms'"
        ).fetchone()[0]
    finally:
        con.close()


# A plausible brief delta window (docs/17 §2): a brief summarises [previous window_end,
# this run], never the open backlog. The fixture's window is a 24-hour first run, so any
# row that records a listen against it is a record of a real interval.
BRIEF_WINDOW_END = "2026-11-03T22:40:11Z"
BRIEF_WINDOW_START = "2026-11-02T22:40:11Z"


def insert_brief(db_path: Path | str, *, brief_date: str = "2026-11-03",
                 status: str = "published", headline: str = "Synthetic headline",
                 window_start_utc: str | None = BRIEF_WINDOW_START,
                 window_end_utc: str = BRIEF_WINDOW_END,
                 audio_path: str | None = None) -> int:
    """Insert one brief with a real delta window and return its id.

    `window_end_utc` is NOT NULL in the schema (docs/17 §2), so a fixture that omits it hits
    a constraint failure. The default here is a plausible 24-hour first run rather than a
    placeholder: a brief whose window is nonsense would make every listen row against it
    nonsense too, and that is exactly the kind of fixture bug that encodes the thing it is
    meant to catch.
    """
    con = sqlite3.connect(Path(db_path))
    try:
        # brief.window_start_utc is nullable for a first run; None models that.
        cursor = con.execute(
            "INSERT INTO brief (brief_date, generated_at, headline, status, "
            "window_start_utc, window_end_utc, audio_path) VALUES (?,?,?,?,?,?,?)",
            (brief_date, NOW, headline, status, window_start_utc, window_end_utc, audio_path),
        )
        con.commit()
        return int(cursor.lastrowid)
    finally:
        con.close()


# Debrief paths are server-side pointers; these invented values let a test prove they never
# reach the wire (the API serves `has_audio`, nothing else about them).
DEBRIEF_SOURCE_PATH_MARK = "SYNTHETIC-SOURCE-PATH"
DEBRIEF_AUDIO_PATH_MARK = "SYNTHETIC-AUDIO-PATH"


def synthetic_ogg(size: int = 4096) -> bytes:
    """Bytes with an Ogg capture pattern and a counting body: enough to prove a Range answer is the
    RIGHT slice (every byte differs from its neighbours), and never real audio."""
    return b"OggS" + bytes((i * 7 + 3) % 256 for i in range(size - 4))


def insert_debrief(db_path: Path | str, kind: str, slot: str, debrief_date: str, written_at_utc: str,
                   *, headings: tuple[str, ...] = ("ALICE", "BOB"), audio: bool = False,
                   audio_path: str | None = None, audio_sections: str | None = None,
                   audio_timing: str | None = None) -> int:
    """One synthetic debrief row (ALICE/BOB placeholders), id built the way the importer builds it.

    Returns the id. The text of each section is derived from its heading and the row's own key, so
    a test that asserts what came back compares against what went in, never against a typed copy.
    `audio_path`, when given, is recorded as the row's path (W-48: a test points it at a real file
    in a temp folder, or at somewhere it must NOT be served from); `audio=True` alone records a
    path that does not exist. `audio_sections` / `audio_timing` (W-52) are written AS GIVEN, with the schema's
    CHECKs switched off for that insert only, so a test can plant a series the real schema would refuse and
    prove the API withholds it anyway.
    """
    sections = [{"heading": h, "text": f"Synthetic {h} text for {debrief_date} {slot}."} for h in headings]
    chars = sum(len(s["text"]) for s in sections)
    code = {"morning": 1, "afternoon": 2, "evening": 3}[slot]
    row_id = int(debrief_date.replace("-", "")) * 10 + code
    con = sqlite3.connect(Path(db_path))
    try:
        if audio_sections is not None or audio_timing is not None:
            con.execute("PRAGMA ignore_check_constraints = ON")
        con.execute(
            "INSERT INTO debrief (id, kind, slot, debrief_date, written_at_utc, source_path, sections,"
            " chars, audio_path, audio_sections, audio_section_timing) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (row_id, kind, slot, debrief_date, written_at_utc,
             f"Daily/{DEBRIEF_SOURCE_PATH_MARK}-{debrief_date}.md", json.dumps(sections), chars,
             audio_path or (f"/synthetic/{DEBRIEF_AUDIO_PATH_MARK}-{debrief_date}.ogg" if audio else None),
             audio_sections, audio_timing))
        con.commit()
    finally:
        con.close()
    return row_id


def insert_asks(db_path: Path | str, debrief_id: int, picks=(), *, read: bool = True,
                model: str = "local-model") -> list[str]:
    """W-53: the ask set (and asks) the importer would have written for one debrief; returns the ask ids.

    `picks` is `[(section_index, kind, prompt), ...]`; each ask's `quote` is the WHOLE text of that section
    (the fixture's sections are one synthetic sentence each, so it is verbatim by construction) and its id
    is `asks.ask_id` -- the one definition the importer uses. `read=False` writes no set row at all: the
    debrief "has not been read", which is not the same as "asks nothing" (`picks=()` with `read=True`).
    """
    import asks as asks_mod

    con = sqlite3.connect(Path(db_path))
    ids: list[str] = []
    try:
        con.execute("PRAGMA foreign_keys = ON")
        kind, slot, day, raw = con.execute(
            "SELECT kind, slot, debrief_date, sections FROM debrief WHERE id = ?", (debrief_id,)).fetchone()
        sections = json.loads(raw)
        if read:
            con.execute("INSERT INTO debrief_ask_set (debrief_id, text_sha256, model, extracted_at_utc, ask_count)"
                        " VALUES (?,?,?,?,?)", (debrief_id, "a" * 64, model, "2026-11-13T21:00:00Z", len(picks)))
        for n, (idx, ask_kind, prompt) in enumerate(picks):
            quote = sections[idx]["text"]
            ask_id = asks_mod.ask_id(kind, slot, day, idx, quote)
            con.execute("INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt)"
                        " VALUES (?,?,?,?,?,?,?)", (ask_id, debrief_id, n, idx, quote, ask_kind, prompt))
            ids.append(ask_id)
        con.commit()
    finally:
        con.close()
    return ids


def link_ask(db_path: Path | str, ask_id: str, twin_ask_id: str | None) -> None:
    """W-56: what the importer does once every ask is in -- set `debrief_ask.repeats_ask_id` (with the real schema's
    guards ON, so a link the schema refuses fails here too). `None` clears it."""
    con = sqlite3.connect(Path(db_path))
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("UPDATE debrief_ask SET repeats_ask_id = ? WHERE ask_id = ?", (twin_ask_id, ask_id))
        con.commit()
    finally:
        con.close()


def build_empty(db_path: Path | str, *, stamp_meta: bool = True,
                schema_sha256_value: str | None = None) -> Path:
    """A DB with the schema and none of the fixture — the honest first-run state.

    Stamped by default, like a real build: an empty read model is still *a build*, and
    provenance is about which revision produced the file, not how many rows landed.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    try:
        con.executescript(SCHEMA.read_text(encoding="utf-8"))
        con.commit()
    finally:
        con.close()
    if stamp_meta:
        stamp(path, schema_sha256_value=schema_sha256_value)
    return path


# --------------------------------------------------------------------------------------
# The weather snapshot: a SECOND file, created from the collector's own DDL
# --------------------------------------------------------------------------------------
# `/weather` reads `readmodel/weather.db`, which the collector owns. The fixture loads the
# DDL from `readmodel/weather.py` rather than copying it: two definitions of the same table
# drift, and the drift would show up as a test that passes against a shape production does
# not have (AGENTS.md rule 7, one definition).
def weather_schema() -> str:
    spec = importlib.util.spec_from_file_location("lifeos_readmodel_weather", WEATHER_PY)
    assert spec is not None and spec.loader is not None, f"cannot load {WEATHER_PY}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCHEMA


#: The shape the collector wrote BEFORE 2026-11-04 — no CHECKs, no canonical seconds. Kept
#: here on purpose so a test can prove `/weather` refuses a minute-precision stamp instead
#: of serving it. A history fixture has to be the old shape, not a new one with a bad value.
LEGACY_WEATHER_SCHEMA = """
CREATE TABLE IF NOT EXISTS weather (
  occurred_at_utc   TEXT NOT NULL,
  time_basis        TEXT NOT NULL,
  tz_offset_minutes INTEGER NOT NULL,
  temperature_c     REAL NOT NULL,
  weather_code      INTEGER NOT NULL,
  summary           TEXT NOT NULL,
  is_day            INTEGER NOT NULL,
  source            TEXT NOT NULL,
  fetched_at_utc    TEXT NOT NULL,
  PRIMARY KEY (occurred_at_utc, fetched_at_utc)
);
"""


def utc_ago(seconds: int) -> str:
    """A canonical UTC stamp `seconds` in the past — relative, because freshness is tested
    against the real clock the route uses."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def weather_row(*, occurred_ago: int = 180, fetched_ago: int = 60,
                temperature_c: float = -2.5, weather_code: int = 71,
                summary: str = "light snow", is_day: int = 0) -> tuple:
    """One synthetic snapshot. Invented values only: no real temperature is copied here."""
    return (
        utc_ago(occurred_ago), "utc", 0, temperature_c, weather_code,
        summary, is_day, "open-meteo", utc_ago(fetched_ago),
    )


def build_weather(db_path: Path | str, *, rows: list[tuple] | None = None,
                  ddl: str | None = None) -> Path:
    """Create `db_path` in the weather-snapshot shape. Overwrites.

    `rows=None` inserts one fresh row. `rows=[]` is the honest "collector has never run".
    `ddl=LEGACY_WEATHER_SCHEMA` + an explicit minute-precision row models the pre-fix
    file, which is the only way to exercise the `unusable_stamp` refusal (the current
    table would reject the bad value, which is the point).
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    try:
        con.executescript(ddl or weather_schema())
        payload = [weather_row()] if rows is None else rows
        if payload:
            con.executemany(
                "INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?,?,?,?,?)", payload
            )
        con.commit()
    finally:
        con.close()
    return path


if __name__ == "__main__":  # convenience: build one somewhere and print the counts
    import sys
    import tempfile

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp()) / "fixture.db"
    build(target)
    con = sqlite3.connect(target)
    for table in ("event", "conflict", "connection", "source_health", "ingest_run", "brief"):
        print(f"{table:16s}", con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    print("raw sms        ", raw_sms_count(target))
    con.close()
    print(target)
