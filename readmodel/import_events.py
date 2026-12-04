#!/usr/bin/env python3
"""import_events.py — project ~/eventlog/events.db into the read model.

    python3 readmodel/import_events.py            # normal run (creates lifeos.db if absent)
    python3 readmodel/import_events.py --dry-run  # read upstream, compute, insert nothing
    python3 readmodel/import_events.py --quiet    # summary only

Override paths with --upstream/--target/--schema; --clock-relative changes the age reference
used by the event rubric (see EVENT_DECAY_HALF_LIFE_DAYS for the trade-off).

WHAT IT WRITES
    connection    the 11 collectors from docs/15 §7 (INSERT OR IGNORE on the UNIQUE name).
                  schema.sql already seeds 10 PER-STORE rows whose names differ from the
                  per-COLLECTOR names in docs/15 §7, so a populated DB ends at 21 rows:
                  10 seed + 11 collector. That is reported, not hidden — see FRICTION #3.
    person        upstream `persons` (10 rows, coarse role enum) + placeholder persons for
                  actor_ids with no persons row
    event         all 3,563 upstream rows, source_store='events'
    conflict      all 730 upstream rows
    source_health 7 seeded by schema.sql + 11 synthesised = 18 rows, one per
                  (collector, source) pair. Upstream supplies only 2 (sms, calendar).
    ingest_run    one row per (source) per run

WHAT IT NEVER DOES
    * write to ~/eventlog/events.db (opened mode=ro, PRAGMA query_only=ON)
    * print a message body, a person name, a display_name, a calendar title, a phone
      number or an upstream `role` cell. Only counts, ids and sha256 prefixes reach stdout.
    * copy upstream `persons.role` — see project_role() below.

IDEMPOTENCY
    Every insert into `event` and `conflict` is INSERT OR IGNORE against their UNIQUE
    `dedupe_key`. A second run over the same upstream snapshot inserts 0. `ingest_run` is
    the one intentional exception: it is the append-only heartbeat, one row per run.

    events.db  -> dedupe_key = sha256('source|source_ref')   (docs/15 §2.2; 0 collisions)
    conflicts  -> dedupe_key = the SUBJECT: sha256('conflict-subject|kind|event_ids or
                  masked summary') — one row per subject, see conflict_subject_key()
                  upstream `conflicts` has no natural key and no UNIQUE constraint, so the
                  formula is a *content* hash, not an id hash. It is stable because
                  upstream never updates a conflict row (resolved_by is NULL on 730/730).
                  A re-detected conflict would get a new found_at and land as a new row —
                  which is what the read model wants: it is a new firing, not a duplicate.

KNOWN ISSUES / FRICTION
    The end of this file carries a FRICTION section: every place the schema or the data
    pushed back, what the importer does about it, and what would need to change. Read it
    before "fixing" any of the odd-looking choices above.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ids  # noqa: E402  (W-33: event.id = BASE[source_store] + source_row_id)
import pillars as pillar_mod  # noqa: E402  (W-92: 5-pillar life-goal classifier)

# ----------------------------------------------------------------------------- paths
HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "schema.sql"
TARGET_PATH = HERE / "lifeos.db"
UPSTREAM_PATH = Path.home() / "eventlog" / "events.db"
SMS_DB_PATH = Path.home() / "sms-sync" / "data" / "sms.db"

UPSTREAM_TABLE = "events"
SOURCE_STORE = "events"

# The wall-clock zone that every events.db timestamp is recorded in.
#
# WHY A NAMED CONSTANT AND NOT "THE BOX'S LOCAL TIME": relying on the host's implicit zone
# makes the import depend on TZ / /etc/localtime / where it is run, which is unpinnable and
# silently changes results on another machine. We name the zone and pin it via
# zoneinfo.ZoneInfo, so DST comes from the tz DATABASE for the row's own date — not from a
# constant, and not from the machine's idea of "now".
#
# BASIS (not a guess): the upstream collector writes America/Chicago wall clock; the box
# clock is CST(-6)/CDT(-5); and shifting the timed calendar rows by this zone reproduces
# their meta.start — which is already true UTC — on 35/35 rows. Override with --local-tz.
LOCAL_TZ_NAME = "America/Chicago"

# ----------------------------------------------------------------------------- constants
# Upstream `events.source` -> the closed seven-value event.source taxonomy in schema.sql.
# docs/15 §1.2: `chat` and `report` are rows of the same spine, not different kinds of
# evidence, so they project to 'eventlog'. The distinction is preserved in `raw.upstream_*`.
SOURCE_MAP = {
    "ledger": "ledger",
    "sms": "sms",
    "calendar": "calendar",
    "chat": "eventlog",
    "report": "eventlog",
}

# thread_key (docs/15 §3.4). SMS keeps its real upstream thread_id verbatim; everything
# else is synthesised and is a GROUPING CONVENIENCE, not a conversation object.
THREAD_MODE = {  # source -> how to build thread_key
    "sms": "verbatim",       # upstream `thread`, 953/953 present, 68 distinct
    "calendar": "cal_label",  # 'cal:' + first 8 of sha256(calendar label)
    "ledger": "const_ledger",  # 'ledger' — single stream, 2,563 rows
    "chat": "const_chat",    # 'chat:telegram' — 5 rows, all telegram in source_ref
    "report": "report_date",  # 'report:<date-of-occurred_at>'
}

# Upstream `persons.role` is free text that embeds a child's date of birth inline
# (docs/15 §11.2, README §0). project_role() therefore maps by exact string against the
# cells below and falls back to 'unknown'; it never stores or prints a cell. The two
# single-word cells in this file are the only upstream role text that appears here at all.
DOB_FREE_ROLE_CELLS = {"self": "self", "wife": "adult", "husband": "adult",
                       "spouse": "adult", "partner": "adult", "adult": "adult"}

# Person ids. schema.sql says `id INTEGER PRIMARY KEY mirrors upstream persons.id`, but
# upstream persons.id is TEXT and IS the person's name. Mirroring it would drag a real name
# into this repo's read model, so: upstream persons get allocated POSITIVE ids from 1000 and
# the raw upstream id goes in person.upstream_actor (the documented mapping anchor).
# Negative ids are reserved for non-person rows so a placeholder is visible in the id.
LEDGER_ORPHAN_PERSON_ID = -1     # sentinel for the actor behind 2,563 ledger + 1 report row
PLACEHOLDER_ID_BASE = -1000      # every other orphan actor: -1000, -1001, ...
# The single actor_id used by all 2,563 ledger rows (and 1 report row) with no persons row.
# Matched by sha256 prefix so the identifier never appears in this file. It is an account
# label rather than a person, so it gets the -1 sentinel instead of a numbered placeholder.
LEDGER_ACTOR_SHA = "471614e5"    # sha256(actor_id)[:8], the value docs/15 §11.2 calls out
SELF_PERSON_ID = -2              # reserved id for 'me', used in participants only

# ----------------------------------------------------------------------------- rubric
# README §4b:  event.attention_score = base(source, channel, has_action) x recency x confidence
# The README names the shape and hands the constants to the importer; these are they.
# Conflicts (conflict.attention_contribution) use the FIXED rubric — never override:
#   base(severity): high 1.0 | medium 0.5 | info 0.0  (critical 1.0)
#   recency:        exp(-age_days / 7)
#   linkable:       1.0 if event_id IS NOT NULL else 0.5
CONFLICT_BASE = {"critical": 1.0, "high": 1.0, "medium": 0.5, "low": 0.25, "info": 0.0}
CONFLICT_DECAY_HALF_LIFE_DAYS = 7.0  # exp(-age_days/7): half-life 4.85 days

# Event bases. Deliberately BORING and deliberately SMALL: nothing here is a learned or
# measured weight, because the data contains no engagement signal to learn from
# (README §4b last para, docs/15 §4.2). The render budget is <50 ms with no model call in
# the request path, so this runs on every import and on nothing else.
#
# WHY THE NUMBERS ARE SO LOW, stated plainly because it looks like a bug otherwise:
# nothing in events.db is an ASK. `has_action` is 0 on all 3,563 rows (no upstream column
# even encodes one — see the has_action note in the event phase), so every event falls into
# the ordinary-record branch, and the conflict arm alone owns the queue. Event scores are
# therefore 0.0-0.13 today and every row lands in 'fyi'/'noise'. That is the honest output,
# not a tuning failure: a ledger bullet is not something that needs you. The day an action
# signal exists (app-written `has_action`, a reply-latency column), EVENT_BASE_HAS_ACTION
# takes over and the queue starts carrying events.
EVENT_BASE = {
    # ledger is money moving on a daily digest at 00:00 — volume exists, urgency does not
    "ledger": 0.10,
    # chat here is 5 frozen commitment/closure/correction rows: those ARE things said
    "eventlog": 0.40,
    # an SMS is a person talking to you; inbound adds EVENT_BASE_INBOUND on top
    "sms": 0.30,
    # a calendar block is an appointment, not a request
    "calendar": 0.25,
    "notification": 0.15,  # not imported yet; stated so the map is total
    "infra": 0.60,         # a FAILED probe is the whole message (schema.sql, infra caveat)
    "email": 0.30,         # not imported yet; stated so the map is total
}
EVENT_BASE_HAS_ACTION = 1.0   # an explicit ask overrides the source base entirely
EVENT_BASE_INBOUND = 0.10     # inbound raises the sms base
DEFAULT_CONFIDENCE = 0.5      # event.confidence DEFAULT in schema.sql; upstream is 1.0 (no info)
# Recency. `WRITTEN_AT` vs `WALL` — choose your poison, both are documented:
#   WRITTEN_AT (default): age = import_wall_clock - occurred_at, decay exp(-age/7), i.e. the
#       SAME half-life and the same instant as the conflict rubric, so the two numbers on the
#       unified queue are commensurable. A row written today is at full strength; the ledger
#       row from 142 days ago is at exp(-20) ~ 2e-9 and correctly 0.
#       COST: on a new import tomorrow every stored event score shifts slightly, because the
#       wall clock moved. Scores are computed AT INSERT and never at query time (schema.sql,
#       README §4b), so that drift is invisible until a re-import rewrites the row — which
#       cannot happen, because INSERT OR IGNORE never updates an existing event. In practice:
#       scores are frozen at first-insert time. Documented, accepted, and the reason
#       ingest_run records when the snapshot was taken.
#   --clock-relative: age = newest_upstream_occurred_at - occurred_at. Perfectly reproducible
#       across runs over an unchanged snapshot, but a FROZEN snapshot then never ages: on the
#       90th day of an untouched events.db the newest row still scores full marks. That is a
#       lie of a worse kind, so it is NOT the default — it exists for tests and for building
#       a fixture you want to be byte-identical.
EVENT_DECAY_HALF_LIFE_DAYS = 7.0
TIER_FROM_BAND = {  # schema.sql: "tier must be set consistently with attention_score"
    "now": "now",
    "today": "today",
    "soon": "soon",
    "fyi": "fyi",
    "noise": "noise",
}

# ----------------------------------------------------------------------------- telemetry
# The 11 collectors of docs/15 §7. schema.sql seeds 10 connection rows whose names differ
# from §7's (schema gives a per-source slug, §7 gives a per-collector one). Since the
# 2026-11-03 schema amendment that difference has a NAME: `scope`. The 10 schema rows are
# scope='source' (the level the UI lists); the 11 below are scope='collector' and each one
# carries a parent_id pointing at the source row it feeds (the level ops debugs). That makes
# `connection` a two-level TREE, not one flat table with duplicate slugs — the 21 rows are
# 10 sources + 11 collectors, and no collector is ever emitted without a parent.
#
# cadence_seconds: only where a cadence is actually OBSERVED (docs/15 §7 read it out of
# ingest.log at 84 runs and sms.db.sync_state). 'continuous' -> NULL (schema: NULL =
# irregular) rather than inventing an integer for a push-driven collector.
#
# PARENT: the `scope='source'` connection each collector feeds. Every entry below maps onto
# one of schema.sql's 10 seeded source rows:
#   eventlog:*        -> 'eventlog'  (the events.db spine; all four are stages of it)
#   zkr:evidence      -> 'zkr'       ; zkr:claims      -> 'zkr'
#   sms-sync:*        -> 'sms-sync'  (all four write ~/sms-sync/data/sms.db)
#   funnel:macrodroid -> 'notification'
# If a parent is missing from the DB the importer REFUSES to insert the collector (it would
# violate "never emit a collector row without a parent") and reports it as a rejection.
DOCS15_CONNECTIONS = [
    # (name, parent_slug, display, path, table, kind, cadence, cadence_s, status, note)
    ("eventlog:sms", "eventlog", "Eventlog stage: SMS", str(UPSTREAM_PATH), "events", "script",
     "hourly", 3600, "ok",
     "elog.py ingest sms, into events.db. Window PINNED in the code as SMS_WINDOW_DAYS=3 "
     "and named in the ingest header; the rescued old CLI's --days default of 30 is not used. "
     "Measured 2026-11-20T05:18Z (events.db and sms.db both mode=ro): 7 of 40,445 sms.db rows "
     "fall in the 3-day window, and all 7 landed — the phone link was last fed 2026-11-18, so "
     "freshness, not the stage, is the limit. occurred_at comes from messages.timestamp ONLY "
     "(date_sent is NULL on about half the rows and stale); unresolved addresses land as "
     "actor_id 'unknown:<digits>'."),
    ("eventlog:calendar", "eventlog", "Eventlog stage: calendar", str(UPSTREAM_PATH), "events", "script",
     "hourly", 3600, "partial",
     "google_api.py calendar list via elog.py, --back 2 --fwd 14. 41 rows, ROLLING WINDOW "
     "ONLY: nothing older than 2 days before the run exists anywhere and no history is "
     "backfillable. Usually reports 0 events added."),
    ("eventlog:ledger", "eventlog", "Eventlog stage: ledger", str(UPSTREAM_PATH), "events", "script",
     "hourly", 3600, "ok",
     "Obsidian Family Ledger.md -> events.db. No window: the whole pinned note is parsed every "
     "run (the /DATA twin is never read). Measured 2026-11-20T05:18Z: 3,452 lines, 1,115 dated "
     "bullets scanned, 1,095 rows stored, 5 bullets skipped as undated, 20 duplicate "
     "(date, normalized-text) pairs collapsed by the source_ref recipe. Re-running inserts 0. "
     "Date-only: every occurred_at is at 00:00:00."),
    ("eventlog:conflicts", "eventlog", "Conflict detectors (inside events.db)", str(UPSTREAM_PATH),
     "conflicts", "script", "hourly", 3600, "ok",
     "Derived inside events.db, not a separate store. 730 rows, none ever resolved."),
    ("zkr:evidence", "zkr", "Evidence capture into zkr", str(Path.home() / ".zkr" / "mathurin.db"),
     "sources", "script", "hourly", 3600, "ok",
     "events.db -> ~/.zkr/mathurin.db over a 7-day window; 2,167 sources."),
    ("zkr:claims", "zkr", "Claims extraction", str(Path.home() / ".zkr" / "mathurin.db"), "claims",
     "script", "hourly", 3600, "ok",
     "45-day window; 91 claims. daily_reviews exists upstream and is EMPTY (no writer)."),
    ("sms-sync:historical", "sms-sync", "SMS history backfill (one-shot)",
     str(SMS_DB_PATH), "messages", "script", "on-demand", None, "partial",
     "COMPLETED AND DORMANT: 26,318 messages, last sync 2026-02-27. One-shot backfill, no "
     "routine cadence — a quiet week here is not a fault."),
    ("sms-sync:konnectd", "sms-sync", "SMS sync via KDE Connect", str(SMS_DB_PATH), "messages", "script",
     "continuous", None, "ok",
     "Continuous; last sync 2026-11-03T15:35 reading '937 events, 0 errors'."),
    ("sms-sync:kdeconnect", "sms-sync", "SMS sync via KDE Connect (second device)", str(SMS_DB_PATH),
     "messages", "script", "continuous", None, "dead",
     "STOPPED. sync_state.status='error', 'Device not reachable', last sync 2026-04-19 — "
     "dead for 6+ months. Nothing in upstream source_health reflects this; the collector has "
     "no health row there at all. Treat SMS coverage as partial even when konnectd is fine."),
    ("sms-sync:termux-push", "sms-sync", "SMS push from Termux (one-shot)", str(SMS_DB_PATH), "messages",
     "script", "on-demand", None, "partial",
     "One-shot, 1 message, last sync 2026-05-06. Completed and dormant."),
    ("funnel:macrodroid", "notification", "Notification funnel (MacroDroid -> receiver)",
     str(Path.home() / "notification-funnel" / "data" / "funnel.db"), "notifications",
     "script", "continuous", None, "partial",
     "UNMONITORED: notifications are flowing, but upstream events.db.source_health has no "
     "row for the funnel at all (it tracks sms and calendar only). Retains ~4.7 days, so "
     "older notifications are gone, not absent."),
]

# Synthesised source_health: the 7 rows schema.sql seeds cover 7 of the 17
# (connection, source) pairs. These fill the other 10. Every one of them exists because
# the read model must be able to SAY why it is incomplete, not because a probe measured it.
SYNTH_SOURCE_HEALTH = [
    # (connection name, source, visibility, expected_cadence_seconds, caveat)
    ("eventlog:sms", "sms", "partial", 3600,
     "elog.py runs --days 3, so events.db holds 953 of the 41,653 rows in sms.db. "
     "Above that window, this read model has no SMS at all."),
    ("eventlog:calendar", "calendar", "partial", 3600,
     "Rolling window (--back 2 --fwd 14). Nothing older than 2 days before the run exists "
     "anywhere; calendar history is NOT backfillable. Event titles are verbatim upstream."),
    ("eventlog:ledger", "ledger", "full", 3600,
     "Obsidian ledger, hourly. Date-only occurred_at: a ledger row is 00:00:00 by "
     "construction, never a time of day."),
    ("eventlog:conflicts", "eventlog", "full", 3600,
     "Conflict detectors live inside events.db. coverage_start covers ledger/chat/report "
     "only — events.db was bootstrapped 2026-10-27 and holds NO sms or calendar rows "
     "(those belong to the connections above, and are reported separately)."),
    ("zkr:evidence", "eventlog", "full", 3600,
     "Evidence mirror of the last 7 days of events.db. zkr.daily_reviews exists upstream and "
     "is EMPTY — the brief it was designed for was never built."),
    ("zkr:claims", "eventlog", "full", 3600,
     "45-day claim extraction. Claims are derived, not evidence; nothing reads them here yet."),
    ("sms-sync:historical", "sms", "partial", None,
     "One-shot backfill, dormant since 2026-02-27. It contributes history and then nothing: "
     "a gap after that date is the next connection's, not a quiet period."),
    ("sms-sync:konnectd", "sms", "partial", 900,
     "Live, but RCS 1:1 threads NEVER arrive (upstream source_health declares "
     "visibility='partial'). The spouse channel is the single biggest fidelity hole."),
    ("sms-sync:kdeconnect", "sms", "none", 900,
     "DEAD since 2026-04-19 (sync_state.status='error', 'Device not reachable'). "
     "visibility='none': this connection's window is UNKNOWN, not empty."),
    ("sms-sync:termux-push", "sms", "none", None,
     "One-shot, 1 message, 2026-05-06. Contributes nothing ongoing."),
    ("funnel:macrodroid", "notification", "partial", 3600,
     "NO UPSTREAM HEALTH ROW: events.db.source_health tracks sms and calendar only, so the "
     "funnel is flowing but unmonitored. Retains ~4.7 days."),
]
# The non-duplicate rows above: seeded rows already cover
#  eventlog:eventlog, eventlog:calendar, eventlog:infra, sms-sync:sms, notification:notification
# by connection NAME; our name-based coverage check resolves them. Only rows whose
# (connection, source) is genuinely new are inserted, and the insert is INSERT OR IGNORE
# against UNIQUE(connection_id, source) regardless.


# ============================================================================== helpers
def sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:8]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verbatim(ts: str | None) -> str | None:
    """Upstream text exactly as written; only surrounding whitespace is removed.

    `occurred_at`, `recorded_at` and `opened_at` are EVIDENCE POINTERS into append-only
    upstream stores. If we edit them, nothing in this repo can prove what the source
    actually said.

    Until 2026-11-03 this importer ran those columns through `iso()`, which appended a
    'Z' — so 45,330 naive local stamps claimed to be UTC in the one column whose job is
    to be honest, while upstream itself writes no 'Z' (`SELECT occurred_at FROM events`
    returns '2026-06-14T00:00:00'). The original reason for the suffix — keeping text
    comparison chronological — disappeared the moment `occurred_at_utc` became the
    sortable column, and the schema now enforces the 'Z' format THERE. No invented
    suffix on a raw stamp, ever; the schema rejects one that ends in 'Z' while
    `time_basis='local_naive'`.
    """
    if ts is None:
        return None
    s = ts.strip()
    return s or None


def iso(ts: str | None) -> str | None:
    """Normalise a timestamp to fixed-width 'YYYY-MM-DDTHH:MM:SSZ'.

    THIS IS FOR DERIVED VALUES ONLY (report headers, the 'newest stamp' cursor, and the
    input to `tz_for`). Raw evidence columns must go through `verbatim()` instead — see
    that docstring for why appending 'Z' to a naive local stamp was a lie that 45,330
    rows were wearing.
    """
    if not ts:
        return None
    s = ts.strip().replace(" ", "T")
    if len(s) == 10:  # bare date
        return s + "T00:00:00Z"
    s = s[:19]
    return s + "Z"


def one_line(text: str | None) -> str | None:
    """Collapse a row's own text to the ONE line `event.summary` is allowed to be.

    `summary` is the card headline: schema.sql calls it "one line, written at import", and
    `/timeline` sends it to the client as `preview` (`api/main.py:_decorate_timeline_rows`).
    Everything inside it is the row's own words; internal runs of whitespace — including
    the newlines a ledger checklist carries — collapse to single spaces, because a
    headline is one line. Empty after collapsing answers `None`, which is a real value:
    nullable `summary` means the source withholds a one-liner and the client must render a
    stated unknown. It is never replaced by a stand-in.

    WHY THIS FUNCTION EXISTS. The line it replaces read `summary = f"{src_up}/{kind}"`,
    which wrote the row's DATABASE COORDINATE into the headline column: `calendar/calendar_event`
    on 41/41 calendar rows, `ledger/ledger_entry` on 2,632/2,632 ledger rows, plus 998 sms
    and 6 chat/report rows — 3,677 rows in the 2026-11-04 build, i.e. most of what the
    Timeline screen could show. The row's actual text was sitting in `event.title` on the
    same row and was never selected by the timeline query. A coordinate answers "which row
    is this" and never "what is this", so it is refused at the write site as well as by the
    `summary` CHECK in schema.sql (AGENTS rule 1: fix the definition, not the display;
    docs/50-backlog.md W-26).

    NO LENGTH CAP, deliberately. `GET /timeline` truncates for the card at
    `SUMMARY_TRUNCATE_CHARS = 240` and says so (`preview_truncated`); the column keeps the
    whole line so a consumer that wants more than the card can ask without a re-import.
    Longest such line measured on the 2026-11-12 scratch build: 1,366 characters — a
    multi-line sms body flattened. (`import_email.py` has its own `one_line`, capped at 140
    with an ellipsis, because an email headline IS a snippet of a body this layer keeps off
    the row; that cap is not copied here.)
    """
    if text is None:
        return None
    return " ".join(text.split()) or None


def tz_for(ts_local: str, zone_name: str) -> tuple[int, str]:
    """(tz_offset_minutes, occurred_at_utc) for a NAIVE LOCAL timestamp.

    schema.sql (2026-11-03) split the timestamp into three columns:
      occurred_at        the upstream value, fixed-width with a 'Z' so text comparison
                         stays chronological — NEVER rewritten (it is the evidence pointer)
      tz_offset_minutes  the row's offset EAST of UTC, per row, because DST
      occurred_at_utc    occurred_at shifted into real UTC; the sortable column

    WHY PER ROW AND NOT ONE CONSTANT: the archive crosses DST. In THIS slice the timed
    calendar rows split -300 (CDT, summer) / -360 (CST, winter); the schema's own comment
    records the SMS archive at 6,611 rows -300 and 3,673 at -360. A single constant would
    be wrong for whichever half of the year it is not.

    WHY THE ZONE IS EXPLICIT: we pass ZoneInfo(LOCAL_TZ_NAME) ourselves rather than
    relying on the box's implicit local zone, so the result does not depend on TZ, on
    /etc/localtime, or on where the importer runs. --local-tz overrides the name.

    Returns offset in MINUTES east of UTC (so -300 for CST), which is the sign
    schema.sql's CHECK expects.
    """
    # Tolerant on purpose: raw evidence columns now arrive VERBATIM (no invented 'Z',
    # 'YYYY-MM-DD HH:MM:SS' as often as the T form), while older call sites still pass
    # iso()-normalised values. Both must produce the same instant.
    s = ts_local.strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1]
    naive = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
    aware = naive.replace(tzinfo=ZoneInfo(zone_name))
    offset = aware.utcoffset()
    minutes = 0 if offset is None else int(offset.total_seconds() // 60)
    utc = aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return minutes, utc


def time_basis_of(upstream_ts: str | None) -> str:
    """What does `event.occurred_at` ACTUALLY mean for this row?

    schema.sql (2026-11-03): 'utc' | 'local_naive' | 'unknown'. The value always keeps the
    trailing-Z format so text comparison stays chronological; this column is the only
    place the letter Z can be called a lie. It is per-ROW on purpose — one snapshot can
    mix all three.

    MEASURED basis for the rules below:
      * events.db occurred_at is meta.start with the offset STRIPPED and the WALL CLOCK
        PRESERVED (35/35 calendar rows: occurred_at[:16] == meta.start[:16]).
      * there is no offset anywhere in the column, so a full timestamp is naive LOCAL.
        That is true for every source, not just calendar: sms/ledger/chat/report stamps
        come from the same elog.py writer.
      * a bare 'YYYY-MM-DD' carries NO wall-clock time, so there is nothing to be wrong
        about: read it as the UTC day it says it is, and mark it 'utc'. (They are also
        all_day=1, which is the flag that actually describes them.)
      * anything we could not parse, or a timestamp that came out of offset_applied from
        a value with no date at all, is 'unknown' — we do not guess.

    So:
      bare date                         -> 'utc'          (no time component to misread)
      full timestamp                    -> 'local_naive'  (the honest answer; the row's
                                                           real UTC offset is then resolved
                                                           per row from the tz database and
                                                           used to fill occurred_at_utc)
      no value / unparseable            -> 'unknown'
    """
    if upstream_ts is None:
        return "unknown"
    raw = upstream_ts.strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return "utc"
    if len(raw) < 19:
        return "unknown"
    return "local_naive"


def parse_calendar_window(start: str | None, end: str | None,
                          all_day_tz=None) -> tuple[str | None, str | None, str]:
    """meta.start/meta.end -> (window_start_at, window_end_at, form).

    Two measured upstream forms (docs/15 §8, 35 / 6 of 41):
      ISO with offset  '2026-10-26T08:05:00-05:00' -> convert to UTC, exact instant
      bare 'YYYY-MM-DD'                             -> the WHOLE DAY

    The schema's rule for the bare form is `T00:00:00Z` .. `T23:59:59Z` (a "local-day,
    all-day" window). We follow it exactly, and note the consequence: with a -06:00 local
    day, a 10:00 local meeting sits at 16:00Z which is INSIDE a UTC 00:00..23:59 day, so
    the schema's form is safe for matching but not literal. `occurred_at` for those rows
    uses the same UTC day, which keeps occurred_at inside [window_start, window_end] —
    the invariant v_crossref silently relies on.
    """
    if not start and not end:
        return None, None, "absent"
    def conv(v: str | None) -> tuple[str | None, bool]:
        if not v:
            return None, False
        v = v.strip()
        if len(v) == 10 and v[4] == "-" and v[7] == "-":
            return v, True  # bare all-day date
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None, False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), False

    s_utc, s_bare = conv(start)
    e_utc, e_bare = conv(end)
    if s_bare or e_bare:
        # all-day: normalise to the full UTC day; Google's all-day `end` is EXCLUSIVE
        # (a one-day event is start=D, end=D+1), so clamp end to the start's day.
        day = (s_utc or e_utc)
        form = "all_day"
        ws = f"{day}T00:00:00Z"
        we = f"{day}T23:59:59Z"
        return ws, we, form
    if s_utc is None or e_utc is None:
        return None, None, "unparseable"
    if e_utc < s_utc:
        # a negative window is corruption (schema CHECK). Keep the start, make it a point.
        return s_utc, s_utc, "end_before_start"
    return s_utc, e_utc, "iso_offset"


def band_of(score: float) -> str:
    """MUST mirror the generated attention_band CASE in schema.sql, byte for byte."""
    if score >= 0.70:
        return "now"
    if score >= 0.45:
        return "today"
    if score >= 0.25:
        return "soon"
    if score >= 0.10:
        return "fyi"
    return "noise"


def event_attention(source: str, channel: str | None, has_action: int, direction: str,
                    occurred_at: str, clock: str, confidence: float) -> float:
    """README §4b, event form: base(source, channel, has_action) x recency x confidence.

    base     : EVENT_BASE_HAS_ACTION if has_action else EVENT_BASE[source]
               (+ EVENT_BASE_INBOUND when direction='inbound')
    recency  : exp(-age_days / 14), age against the import clock (newest occurred_at seen)
    confidence: upstream events.confidence is 1.0 on every row — no information — so the
               schema DEFAULT 0.5 is used and documented, rather than 1.0 pretending to
               vouch for derivations that have not been made.
    """
    base = EVENT_BASE_HAS_ACTION if has_action else EVENT_BASE.get(source, 0.2)
    if direction == "inbound" and not has_action:
        base = base + EVENT_BASE_INBOUND
    age_days = max(0.0, (datetime.strptime(clock, "%Y-%m-%dT%H:%M:%SZ")
                         - datetime.strptime(occurred_at, "%Y-%m-%dT%H:%M:%SZ")
                         ).total_seconds() / 86400.0)
    recency = math.exp(-age_days / EVENT_DECAY_HALF_LIFE_DAYS)
    score = base * recency * confidence
    if score > 1.0:
        return 1.0
    if score < 0.0:
        return 0.0
    return score


# ONE CONFLICT ROW PER SUBJECT (2026-11-13).
#
# The upstream detector re-evaluates the world on every run (about every two hours) and
# appends a row for everything that is STILL true. It has no key, so the same overdue
# commitment is a new `conflicts` row twelve times a day. Measured on the live store
# 2026-11-13T22:22Z: 2,103 open rows were 35 distinct subjects over 206 detector runs
# (601 rows for 3 commitments; 1,022 rows for 27 calendar events), and only 17 of those
# subjects were raised by the latest run. Importing every re-raise is what put "50+
# things waiting on you" on the home screen, and it made dismissal pointless: a dismissed
# row came back two hours later under a new upstream id.
#
# So the importer keeps one row per subject, and only for subjects the LATEST detector
# run still raises — a subject the detector has stopped raising is no longer something
# the detector claims, and this layer does not keep claiming it on its behalf.
#   subject        = kind + event_ids when the row points at events; otherwise kind + its
#                    summary with small numbers masked (the summaries of the two
#                    event-less kinds differ between runs only by counters and stamps).
#                    Runs of five or more digits are left alone, so two channels that
#                    differ by a phone number can never merge.
#   the row        = the LATEST raise, whole: upstream id, found_at, summary, severity.
#                    `opened_at` therefore stays what schema.sql says it is — the instant
#                    the detector fired — and the brief's "noticed in this window" predicate
#                    keeps holding for a conflict that is still standing.
#   conflict.id    = that latest raise's upstream row id, NOT a build-order surrogate. The
#                    brief records the conflict ids it summarised and skips them next time;
#                    a surrogate 1..n would be re-used by different subjects on the next
#                    build and hide them at random. With the upstream id, "already
#                    summarised" means this raise, and a conflict that is still standing
#                    after the next detector run is reported again as still waiting.
#   dedupe_key     = the subject hash, so it is stable across rebuilds and re-raises and
#                    build.sh can carry a dismissal on it.
#   first_found_at = the FIRST raise ("open since"). Computed here and not yet stored:
#                    there is no column for it until the short-list work (W-8) adds one.
_SMALL_NUMBER_RE = re.compile(r"(?<!\d)\d{1,4}(?!\d)")


def conflict_subject_key(kind: str, event_ids: str | None, summary: str | None) -> str:
    ev = (event_ids or "").strip()
    basis = f"events:{ev}" if ev else "text:" + _SMALL_NUMBER_RE.sub("#", summary or "")
    return hashlib.sha256(f"conflict-subject|{kind}|{basis}".encode("utf-8")).hexdigest()[:32]


def collapse_conflicts(rows: list) -> tuple[list[dict], dict]:
    """Upstream re-raise rows -> one dict per subject the latest run still raises.

    Returns (subjects, stats). Pure: no database, so the suite can plant rows."""
    stamps = [r["found_at"] for r in rows if r["found_at"]]
    latest_run = max(stamps) if stamps else None
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(conflict_subject_key(r["kind"], r["event_ids"], r["summary"]), []).append(r)
    subjects: list[dict] = []
    for key, members in groups.items():
        members.sort(key=lambda r: (r["found_at"] or "", r["id"]))
        first, last = members[0], members[-1]
        if latest_run is not None and (last["found_at"] or "") != latest_run:
            continue                      # the detector no longer raises this subject
        row = {k: last[k] for k in ("id", "found_at", "kind", "severity", "summary",
                                    "event_ids", "resolved_by")}
        row["first_found_at"] = first["found_at"]
        row["subject_key"] = key
        row["raises"] = len(members)
        subjects.append(row)
    subjects.sort(key=lambda r: r["id"])
    stats = {"upstream_rows": len(rows), "subjects": len(groups),
             "still_raised": len(subjects), "latest_run": latest_run}
    return subjects, stats


def conflict_contribution(severity: str, opened_at: str, import_now: str,
                          event_id: int | None) -> float:
    """The FIXED rubric (schema.sql §4, README §4b). Not a tunable, not a constant."""
    base = CONFLICT_BASE.get((severity or "medium").lower(), 0.5)
    age_days = max(0.0, (datetime.strptime(import_now, "%Y-%m-%dT%H:%M:%SZ")
                         - datetime.strptime(opened_at, "%Y-%m-%dT%H:%M:%SZ")
                         ).total_seconds() / 86400.0)
    recency = math.exp(-age_days / CONFLICT_DECAY_HALF_LIFE_DAYS)
    linkable = 1.0 if event_id is not None else 0.5
    return max(0.0, min(1.0, base * recency * linkable))


def project_role(upstream_role: str | None) -> str:
    """Upstream role cell -> the coarse five-value enum. NEVER the cell itself.

    docs/15 §11.2: 10 distinct upstream cells, free text, several of the form
    '<name>, b. <YYYY-MM-DD>' — a child's date of birth inline. Mapping is by exact
    string against a known-safe set; the fallback is 'unknown', so a new DOB-bearing cell
    in future proof cannot leak: it simply does not match.
    """
    cell = (upstream_role or "").strip()
    if cell in DOB_FREE_ROLE_CELLS:
        return DOB_FREE_ROLE_CELLS[cell]
    if cell.startswith("child"):
        # a DOB-bearing cell, recognised by PREFIX only — the cell itself is never stored
        return "child"
    if cell in ("service", "system"):
        return "service"
    return "unknown"


def redact_forwarding(v):
    """raw.meta key filter.

    Upstream meta is per-source structural junk (address, internal_id, attachments,
    ledger_date, line, direction, start/end/location, due/what/verdict...). Most of it is
    ids and shapes; some of it (calendar `location`, chat `what`, sms `address`) is
    PII-bearing verbatim text. The read model wants the STRUCTURE, so we forward the keys
    the importer and v_crossref actually use and drop the free text.
    """
    if not isinstance(v, dict):
        return {}
    keep = {}
    for k, val in v.items():
        if k in ("address", "location", "what", "root_cause", "note"):
            keep[k + "_present"] = bool(val)  # presence only, never the value
            continue
        if k in ("start", "end"):
            keep[k] = val  # already normalised into window_*; keep the raw for audit
            continue
        keep[k] = val
    return keep


# ============================================================================== counters
class Counters:
    def __init__(self) -> None:
        self.t = {}

    def add(self, table: str, considered=0, inserted=0, ignored=0, rejected=0):
        c = self.t.setdefault(table, {"considered": 0, "inserted": 0, "ignored": 0,
                                      "rejected": 0, "reasons": {}})
        c["considered"] += considered
        c["inserted"] += inserted
        c["ignored"] += ignored
        c["rejected"] += rejected

    def reject(self, table: str, reason: str):
        c = self.t.setdefault(table, {"considered": 0, "inserted": 0, "ignored": 0,
                                      "rejected": 0, "reasons": {}})
        c["rejected"] += 1
        c["reasons"][reason] = c["reasons"].get(reason, 0) + 1

    def row(self, table: str) -> dict:
        return self.t.setdefault(table, {"considered": 0, "inserted": 0, "ignored": 0,
                                         "rejected": 0, "reasons": {}})


# ============================================================================== main
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--upstream", default=str(UPSTREAM_PATH))
    ap.add_argument("--target", default=str(TARGET_PATH))
    ap.add_argument("--schema", default=str(SCHEMA_PATH))
    ap.add_argument("--dry-run", action="store_true", help="compute, print, insert nothing")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--clock-relative", action="store_true",
                    help="age event scores against the newest upstream occurred_at instead "
                         "of the wall clock (reproducible, but a frozen snapshot never ages)")
    ap.add_argument("--local-tz", default=LOCAL_TZ_NAME,
                    help=f"IANA zone that upstream naive timestamps are recorded in "
                         f"(default {LOCAL_TZ_NAME}). DST is resolved per row from the tz "
                         f"database, so this is a ZONE, not an offset.")
    args = ap.parse_args(argv)

    t_start = time.perf_counter()
    phase_times: dict[str, float] = {}
    ctr = Counters()
    run_started = now_utc()

    def phase(name: str):
        class _P:
            def __enter__(self_):
                self_.t0 = time.perf_counter()
                return self_
            def __exit__(self_, *exc):
                phase_times[name] = phase_times.get(name, 0.0) + (time.perf_counter() - self_.t0)
                return False
        return _P()

    # ---------------------------------------------------------------- open upstream RO
    up_path = Path(args.upstream)
    if not up_path.exists():
        print(f"FATAL: upstream store not found: {up_path}", file=sys.stderr)
        return 2
    up, up_uri = _open_upstream(up_path)

    # ---------------------------------------------------------------- open target
    new_db = not Path(args.target).exists()
    tgt = sqlite3.connect(args.target)
    tgt.row_factory = sqlite3.Row
    tgt.execute("PRAGMA foreign_keys = ON")
    tgt.execute("PRAGMA journal_mode = WAL")
    if new_db:
        with open(args.schema, "r", encoding="utf-8") as fh:
            tgt.executescript(fh.read())
        tgt.commit()

    # schema.sql seeds the 10 scope='source' connection rows, so on a fresh DB they already
    # exist. An OLDER DB may predate some of them, and this importer must not care: it
    # resolves each parent by scope, not by trusting the seed.
    conn_id = {r["name"]: r["id"] for r in tgt.execute("SELECT id, name FROM connection")}

    # ---------------------------------------------------------------- 1. connection
    # TWO-LEVEL TREE (schema amendment 2026-11-03):
    #   scope='source'    — one logical feed. schema.sql owns these; we resolve them and
    #                       NEVER insert a second one for a slug that already has one.
    #   scope='collector' — the 11 concrete mechanisms from docs/15 §7, each with a
    #                       parent_id. No collector without a parent.
    tree_report: dict[str, int] = {}    # source slug -> how many collector children we ensure
    with phase("connection"):
        source_rows = {
            r["name"]: r["id"]
            for r in tgt.execute("SELECT id, name FROM connection WHERE scope='source'")
        }
        for (name, parent_slug, disp, path, utable, kind, cad, cad_s, status, note)                 in DOCS15_CONNECTIONS:
            ctr.add("connection", considered=1)
            parent_id = source_rows.get(parent_slug)
            if parent_id is None:
                # The parent does not exist, so inserting this collector would produce an
                # orphan and break "never emit a collector row without a parent". Refuse.
                ctr.reject("connection",
                           f"parent source {parent_slug!r} not in connection(scope='source') "
                           f"— collector {name!r} NOT inserted")
                continue
            tree_report[parent_slug] = tree_report.get(parent_slug, 0) + 1
            cur = tgt.execute(
                "INSERT OR IGNORE INTO connection"
                " (name, display_name, upstream_path, upstream_table, kind, cadence,"
                "  cadence_seconds, status, note, scope, parent_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,'collector',?)",
                (name, disp, path, utable, kind, cad, cad_s, status, note, parent_id))
            if cur.rowcount:
                ctr.row("connection")["inserted"] += 1
            else:
                ctr.row("connection")["ignored"] += 1
        conn_id = {r["name"]: r["id"] for r in tgt.execute("SELECT id, name FROM connection")}

    # ---------------------------------------------------------------- 2. person
    persons_rows = up.execute("SELECT id, display_name, numbers, emails, role, notes FROM persons").fetchall()
    actors = {r["actor_id"]: r["n"] for r in up.execute(
        "SELECT actor_id, COUNT(*) n FROM events GROUP BY actor_id")}
    person_id_map: dict[str, int] = {}

    with phase("person"):
        next_neg = PLACEHOLDER_ID_BASE
        next_pos = 1000  # positive ids for upstream persons: ours, not upstream's TEXT id

        def add_person(pid: int, display_name: str, role: str, upstream_actor: str | None,
                       connection_name: str, is_household: int,
                       notes: str | None):
            ctr.add("person", considered=1)
            cur = tgt.execute(
                "INSERT OR IGNORE INTO person (id, display_name, alias, role, handles, numbers,"
                " emails, upstream_actor, upstream_connection, is_household, notes, upstream_row_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, display_name, None, role, "[]", "[]", "[]",
                 upstream_actor, conn_id.get(connection_name), is_household, notes,
                 None))
            if cur.rowcount:
                ctr.row("person")["inserted"] += 1
            else:
                ctr.row("person")["ignored"] += 1

        # -- 2a. upstream persons, projected with the coarse role enum.
        #   person.numbers / .emails / .handles stay '[]': upstream `numbers` is a raw
        #   comma-separated list of REAL phone numbers (10/10 rows) and `emails` is NULL
        #   on 10/10. Neither belongs in a derived read model that a browser will query;
        #   the numbers stay in events.db, which is the evidence chain (AGENTS.md rule 2).
        #   person.id: upstream id is TEXT (it is the person's name). schema.sql says
        #   `id mirrors upstream persons.id`, but mirroring a NAME as an integer-keyed id
        #   would drag the name in. We allocate a positive integer and keep the raw
        #   upstream identifier in person.upstream_actor, which is the documented anchor.
        for r in persons_rows:
            up_id = r["id"]
            h = sha(up_id)
            ctr.row("person")["considered"] += 0  # add_person() does the counting
            add_person(
                pid=next_pos,
                display_name=f"person {h}",
                role=project_role(r["role"]),
                upstream_actor=up_id,
                connection_name="eventlog",
                is_household=1,
                notes="projected from upstream persons; role is the coarse enum, "
                      "never the upstream role cell (which embeds dates of birth)",
            )
            row = tgt.execute(
                "SELECT id FROM person WHERE upstream_connection=? AND upstream_actor=?",
                (conn_id.get("eventlog"), up_id)).fetchone()
            person_id_map[up_id] = row[0]
            next_pos += 1

        # -- 2b. placeholder persons for actors with NO persons row (3,085 events,
        #        47 distinct actor_ids). schema.sql: "The importer instead creates
        #        PLACEHOLDER persons (role='unknown') as it goes".
        for actor, n in sorted(actors.items(), key=lambda kv: (-kv[1], kv[0])):
            if actor in person_id_map:
                continue
            pid = LEDGER_ORPHAN_PERSON_ID if sha(actor) == LEDGER_ACTOR_SHA else next_neg
            if pid == next_neg:
                next_neg -= 1
            add_person(
                pid=pid,
                display_name=f"placeholder {sha(actor)}",
                role="unknown",
                upstream_actor=actor,
                connection_name="eventlog",
                is_household=0,
                notes=f"PLACEHOLDER: actor_id with no upstream persons row; {n} events",
            )
            row = tgt.execute(
                "SELECT id FROM person WHERE upstream_connection=? AND upstream_actor=?",
                (conn_id.get("eventlog"), actor)).fetchone()
            person_id_map[actor] = row[0]

    # ---------------------------------------------------------------- 3. event
    # newest upstream stamp, in REAL UTC (it is a wall-clock value upstream, so shift it
    # the same way rows are shifted; a bare date is left alone per the schema rule)
    _newest_raw = up.execute("SELECT MAX(occurred_at) FROM events").fetchone()[0]
    _newest_iso = iso(_newest_raw)
    newest_upstream = (
        _newest_iso if time_basis_of(_newest_raw) != "local_naive"
        else tz_for(_newest_iso, args.local_tz)[1]
    )
    # Age reference for event scores. Default WALL CLOCK (see EVENT_DECAY_HALF_LIFE_DAYS
    # comment for the trade and the reason it is the default).
    import_clock = run_started if not args.clock_relative else newest_upstream

    ev_rows = up.execute(
        "SELECT id, occurred_at, recorded_at, source, source_ref, actor_id, actor_raw, kind,"
        " subject_ids, thread, text, meta, supersedes, confidence FROM events ORDER BY id"
    ).fetchall()

    cal_forms = {"iso_offset": 0, "all_day": 0, "absent": 0, "unparseable": 0,
                 "end_before_start": 0}
    ages: list[float] = []  # age_days of each inserted event, for the score report
    time_basis_hist: dict[str, int] = {}
    tz_hist: dict[int | None, int] = {}
    all_day_count = 0
    by_source: dict[str, int] = {}
    band_hist: dict[str, int] = {}
    has_action_count = 0

    with phase("event"):
        for r in ev_rows:
            src_up = r["source"]
            src = SOURCE_MAP.get(src_up)
            if src is None:
                ctr.add("event", considered=1)
                ctr.reject("event", f"unmapped upstream source {src_up!r}")
                continue
            ctr.add("event", considered=1)

            meta = {}
            if r["meta"]:
                try:
                    meta = json.loads(r["meta"])
                except (ValueError, TypeError):
                    meta = {}
            if not isinstance(meta, dict):
                meta = {}

            # -- THE TIMESTAMP TRIO (schema amendment 2026-11-03):
            #   occurred_at        upstream value as written, never rewritten
            #   time_basis         what that value MEANS ('utc' | 'local_naive' | 'unknown')
            #   tz_offset_minutes  that row's offset east of UTC (NULL when unknown)
            #   occurred_at_utc    the sortable column; every view/index reads THIS
            occurred_at = verbatim(r["occurred_at"])  # NEVER shifted, NEVER re-suffixed
            if occurred_at is None:
                ctr.reject("event", "occurred_at NULL/unparseable")
                continue
            # Normalised copy for the derived/UTC side only. Raw stays upstream's text;
            # `occurred_at_utc` is where the schema's 'Z' format contract lives.
            occurred_at_norm = iso(r["occurred_at"])
            # recorded_at has no _utc companion column, so it stays upstream's exact text.
            # It used to be iso()-stamped with a 'Z' it never earned (FRICTION #13).
            recorded_at = verbatim(r["recorded_at"])
            time_basis = time_basis_of(r["occurred_at"])

            if time_basis == "local_naive":
                # Full wall-clock timestamp with no offset upstream: ask the tz DATABASE
                # for THIS row's offset (DST is per date), then shift a COPY into UTC.
                tz_offset_minutes, occurred_at_utc = tz_for(
                    occurred_at, args.local_tz)
            elif time_basis == "utc":
                # A bare 'YYYY-MM-DD' carries no wall clock to be wrong about: read it as
                # the UTC day it says. Schema rule: offset 0, occurred_at_utc = the same
                # instant — normalised to the 'Z' form, because that column's contract is
                # fixed-width UTC even when the raw column keeps upstream's text.
                tz_offset_minutes, occurred_at_utc = 0, occurred_at_norm
            else:
                # 'unknown': keep the row, do not invent a position on the timeline.
                tz_offset_minutes, occurred_at_utc = None, occurred_at_norm

            time_basis_hist[time_basis] = time_basis_hist.get(time_basis, 0) + 1
            tz_hist[tz_offset_minutes] = tz_hist.get(tz_offset_minutes, 0) + 1

            # -- window (calendar only)
            window_start = window_end = None
            all_day = 0
            if src == "calendar":
                window_start, window_end, form = parse_calendar_window(
                    meta.get("start"), meta.get("end"))
                cal_forms[form] = cal_forms.get(form, 0) + 1
                if form == "all_day":
                    # schema.sql: "importers clamp it and set all_day=1. v_crossref and any
                    # UI that renders 'all day' must read THIS flag, not infer it from a
                    # midnight boundary." So the flag is written from the parsed form, and
                    # the 6 rows are counted from the flag at the end, not re-inferred.
                    all_day = 1
                    all_day_count += 1
                    # Do NOT rewrite `occurred_at` here. This line used to read
                    # `occurred_at = window_start`, which overwrote the upstream witness
                    # with a normalised UTC form: 6 all-day rows whose upstream stamp is
                    # the bare date '2026-10-25' came out as '2026-10-25T00:00:00Z', so
                    # the byte-for-byte reconciliation against events.db broke for them
                    # (3,669/3,675 instead of 3,675/3,675). The reason it existed — "a
                    # bare date cannot be stored" — died with `occurred_at_utc`, which IS
                    # the representable form and already equals window_start for these
                    # rows. The v_crossref containment invariant holds on the _utc column.
                    pass

            # -- direction
            # 'unknown' is a REAL VALUE since the 2026-11-03 amendment, not a placeholder
            # for 'self'. Mapping absent/odd upstream values to 'self' turned "we do not
            # know" into the assertion "you sent this", which is a different claim.
            # MEASURED on our slice: sms meta.direction is inbound 902 / outbound 51 with
            # the key present on 953/953, and NO non-sms source carries a direction at all
            # — so 2,610 rows (2,563 ledger + 41 calendar + 6 chat/report) are genuinely
            # 'unknown' here. (sms.db itself has a third value upstream; that store is
            # import_sms.py's business, not this file's.)
            direction_upstream = meta.get("direction") if src == "sms" else None
            if direction_upstream in ("inbound", "outbound", "self"):
                direction = direction_upstream
            else:
                direction = "unknown"

            # -- channel
            channel = None
            if src == "sms":
                # 953/953 are 1:1: 526 rows carry a numeric thread_id (historical SMS) and
                # 427 are rcs-notif. A group thread would be an address list in thread_id;
                # none exists in events.db. NOTE this is a statement about TODAY'S snapshot
                # — the elog sms stage has no group support, so if that changes, this line
                # is the one that silently mislabels. It is called out in FRICTION #8.
                channel = "1:1"
            elif src == "calendar":
                channel = "calendar"
            elif src == "eventlog":
                channel = "system"

            # -- thread_key
            mode = THREAD_MODE.get(src_up, "none")
            if mode == "verbatim":
                thread_key = r["thread"]
            elif mode == "cal_label":
                label = (r["source_ref"] or "").split("|", 1)[0]
                thread_key = "cal:" + sha(label)
            elif mode == "const_ledger":
                thread_key = "ledger"
            elif mode == "const_chat":
                thread_key = "chat:telegram"
            elif mode == "report_date":
                # the DAY a thread is keyed on must be the UTC day, i.e. the day the rest
                # of the timeline shows it under — otherwise a 19:00 CST report sorts into
                # the next UTC day's group.
                thread_key = "report:" + occurred_at_utc[:10]
            else:
                thread_key = None

            # -- participants: PERSON IDS, never names (v_crossref joins on this)
            actor = r["actor_id"] or ""
            participants: list[int] = []
            pid = person_id_map.get(actor)
            if pid is not None:
                participants = sorted({pid})
            # direction='outbound' means ME sent it: me + the actor, so the crossref has a
            # second side. 'self' is a reserved id, not a placeholder.
            if direction == "outbound" and SELF_PERSON_ID not in participants:
                participants = sorted(set(participants) | {SELF_PERSON_ID})

            # -- has_action: the honest answer today is NO for every upstream row.
            #    events.db has no action/ask/flag column, conflicts are cross-row detectors,
            #    and there is no engagement signal anywhere (docs/15 §4.2). Inventing one
            #    from a keyword match would be a guess dressed as a column. A ledger
            #    open_item is the ONLY upstream shape that semantically is an open ask, and
            #    even that is a state, not a request addressed to the user — so: 0.
            has_action = 0
            confidence = DEFAULT_CONFIDENCE  # upstream confidence is 1.0 on 3,563/3,563
            # Recency is measured on occurred_at_utc: comparing a wall-clock instant
            # against a UTC clock would age rows by a phantom 5-6 hours (or 0, depending on
            # the machine's zone). The schema's rule is that everything sorts/buckets on
            # occurred_at_utc, and a decay is a sort.
            score = event_attention(src, channel, has_action, direction, occurred_at_utc,
                                    import_clock, confidence)
            band = band_of(score)
            ages.append((datetime.strptime(import_clock, "%Y-%m-%dT%H:%M:%SZ")
                         - datetime.strptime(occurred_at_utc, "%Y-%m-%dT%H:%M:%SZ")
                         ).total_seconds() / 86400.0)
            band_hist[band] = band_hist.get(band, 0) + 1
            has_action_count += has_action

            # -- raw: structural junk + the upstream identity, addresses redacted
            raw = {
                "upstream_source": src_up,
                "upstream_kind": r["kind"],
                "meta": redact_forwarding(meta),
                "confidence": r["confidence"],
            }
            if r["supersedes"] is not None:
                raw["supersedes_event_id"] = r["supersedes"]
            if r["subject_ids"]:
                raw["subject_ids"] = r["subject_ids"]  # upstream free text, not JSON
            if r["actor_raw"]:
                raw["actor_raw"] = [{"len": len(r["actor_raw"])}]  # shape only, not value
            # schema.sql: importers put the upstream value here and use 'unknown' in the
            # column. None means the upstream row simply has no direction (non-sms).
            if direction_upstream is not None:
                raw["direction_upstream"] = direction_upstream

            # -- summary: a one-liner the UI can render without the body
            summary = one_line(r["text"])
            if summary == f"{src_up}/{r['kind']}":
                # The coordinate is refused LOUDLY. A row whose own text happens to be its
                # coordinate is indistinguishable from a regression that reintroduced it,
                # and `INSERT OR IGNORE` would resolve a CHECK failure by quietly dropping
                # the row — a missing row is a worse defect than the one being fixed.
                raise SystemExit(
                    f"FATAL: refusing to write the coordinate {src_up}/{r['kind']} as "
                    f"event.summary (upstream event id {r['id']}). A card headline names "
                    f"the thing; a `source/kind` pair names a row's position in a "
                    f"database. See schema.sql's summary CHECK and docs/50-backlog.md W-26.")

            dedupe_key = hashlib.sha256(
                f"{src_up}|{r['source_ref']}".encode("utf-8")).hexdigest()[:32]

            is_hh = False
            p_role = None
            if pid is not None:
                prow = tgt.execute("SELECT is_household, role FROM person WHERE id = ?", (pid,)).fetchone()
                if prow:
                    is_hh = bool(prow[0])
                    p_role = prow[1]
            ev_pillar, ev_pillar_source = pillar_mod.classify_event(
                source=src, title=r["text"], summary=summary, body=r["text"],
                raw=raw, channel=channel, is_household=is_hh, person_role=p_role,
            )

            try:
                cur = tgt.execute(
                    "INSERT OR IGNORE INTO event ("
                    " source, source_store, source_row_id, body_ref, connection_id, actor_id,"
                    " occurred_at, received_at, window_start_at, window_end_at,"
                    " time_basis, tz_offset_minutes, occurred_at_utc, all_day,"
                    " channel, direction, participants, thread_key, dedupe_key,"
                    " title, summary, body, url, attachments, raw,"
                    " attention_score, tier, confidence, has_action, pillar, pillar_source, id)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"
                    "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        src, SOURCE_STORE, r["id"],
                        f"events.db/{UPSTREAM_TABLE}#{r['id']}",
                        conn_id.get("eventlog"),
                        pid,                       # SOFT reference, no FK (schema §3)
                        occurred_at, recorded_at,
                        window_start, window_end,
                        time_basis, tz_offset_minutes, occurred_at_utc, all_day,
                        channel, direction,
                        json.dumps(participants, separators=(",", ":")),
                        thread_key, dedupe_key,
                        r["text"],      # title = upstream text (verbatim; PII stays here)
                        summary,
                        r["text"],      # body  = upstream text
                        None,           # url: upstream has no link column
                        _attachments_meta(meta.get("attachments")),
                        json.dumps(raw, separators=(",", ":"), ensure_ascii=False),
                        score, TIER_FROM_BAND[band], confidence, has_action,
                        ev_pillar, ev_pillar_source,
                        ids.event_id(SOURCE_STORE, r["id"]),   # explicit, stable (W-33)
                    ))
            except sqlite3.IntegrityError as exc:
                ctr.reject("event", f"CHECK/UNIQUE: {str(exc)[:80]}")
                continue
            if cur.rowcount:
                ctr.row("event")["inserted"] += 1
            else:
                # OR IGNORE swallows UNIQUE, PRIMARY KEY *and* CHECK failures alike. The only
                # silent outcome we accept is "this upstream row is already here" (same id AND
                # same dedupe_key: an idempotent re-run). An id that names a different row, or a
                # row the schema refused, is counted and named, never dropped (W-33).
                _id = ids.event_id(SOURCE_STORE, r["id"])
                there = tgt.execute("SELECT dedupe_key FROM event WHERE id = ?", (_id,)).fetchone()
                if there is not None and there[0] == dedupe_key:
                    ctr.row("event")["ignored"] += 1
                elif there is not None:
                    ctr.reject("event", "id already names a different row")
                    continue
                elif tgt.execute("SELECT 1 FROM event WHERE dedupe_key = ?",
                                 (dedupe_key,)).fetchone():
                    ctr.row("event")["ignored"] += 1   # same key from another upstream row
                else:
                    ctr.reject("event", "refused by a schema CHECK (silently ignored by OR IGNORE)")
                    continue
            by_source[src] = by_source.get(src, 0) + 1

    # ---------------------------------------------------------------- 4. conflict
    conf_upstream = up.execute(
        "SELECT id, found_at, kind, severity, summary, event_ids, resolved_by FROM conflicts"
    ).fetchall()
    # one row per subject, and only subjects the latest detector run still raises
    conf_rows, conf_collapse = collapse_conflicts(conf_upstream)
    import_now = run_started
    conf_basis_hist: dict[str, int] = {}
    conf_tz_hist: dict[int | None, int] = {}
    conf_due_hist: dict[str, int] = {}
    ev_source_by_up_id = {r[0]: r[1] for r in up.execute("SELECT id, source FROM events")}

    with phase("conflict"):
        for r in conf_rows:
            ctr.add("conflict", considered=1)
            kind = r["kind"]
            severity = (r["severity"] or "medium").lower()
            if severity not in CONFLICT_BASE:
                ctr.reject("conflict", f"unknown severity {severity!r}")
                continue
            # -- the DETECTOR's clock (schema amendment 8688d21).
            #   opened_at      = upstream found_at, verbatim (evidence pointer)
            #   opened_at_utc  = same instant in real UTC; the only thing indexes sort on
            #   time_basis     = what the upstream value means
            #   tz_offset_minutes = this row's offset east of UTC
            # VERIFIED, not assumed (see FRICTION #14): 705/737 found_at values are
            # BYTE-IDENTICAL to an `--- elog:conflicts ... @ ...-05:00/-06:00 ---` run stamp
            # in ingest.log, which carries a real offset; the remaining 32 predate the log's
            # first entry and sit on the same bootstrap-day wall clocks. So found_at is the
            # SAME naive-local wall clock as events.occurred_at, written by the same now().
            # A conflict's clock ROLE comes from `kind`, not from a new basis value.
            opened_at = verbatim(r["found_at"]) or verbatim(run_started)
            opened_norm = iso(r["found_at"]) or iso(run_started)
            opened_basis = time_basis_of(r["found_at"]) if r["found_at"] else "unknown"
            if opened_basis == "local_naive":
                opened_tz, opened_at_utc = tz_for(opened_at, args.local_tz)
            elif opened_basis == "utc":
                opened_tz, opened_at_utc = 0, opened_norm
            else:
                opened_tz, opened_at_utc = None, opened_norm
            conf_basis_hist[opened_basis] = conf_basis_hist.get(opened_basis, 0) + 1
            conf_tz_hist[opened_tz] = conf_tz_hist.get(opened_tz, 0) + 1

            # -- event_ids upstream is a TEXT column, NOT JSON (json_valid() = 0).
            #    MEASURED over all 737 rows: 610 are a pure single number ('1153'),
            #    127 are NULL/empty, and **0 contain a comma** — an earlier comment here
            #    claimed a '1159,1163' form exists; it does not exist in this data.
            #    Only 15 distinct values appear across 610 rows, so the column marks a
            #    CLUSTER, not "this conflict is about these events".
            event_id = None
            ev_ids_raw = (r["event_ids"] or "").strip()
            if ev_ids_raw:
                first = ev_ids_raw.split(",")[0].strip()
                if first.isdigit():
                    cand = tgt.execute(
                        "SELECT id FROM event WHERE source_store='events' AND source_row_id=?",
                        (int(first),)).fetchone()
                    if cand:
                        event_id = cand[0]
                    else:
                        ctr.reject("conflict", "event_ids points at an unimported event")

            # -- what the conflict is ABOUT. Two kinds have event_ids NULL on 100%
            #    (silent_1to1_channel 99/99, stale_source 27/27): they are facts about a
            #    CHANNEL or a SOURCE, which is why channel/source are first-class keys.
            channel = source = None
            if kind == "silent_1to1_channel":
                channel = "1:1"
                source = "sms"      # structurally true: upstream derives these from
                                    # sms.db threads (elog.py:425-448), so the source is
                                    # a property of the kind, not a guess about the row.
            elif kind == "stale_source":
                # NOT structurally true. Upstream writes these from
                # `SELECT * FROM source_health` as f"{h['source']} last saw data at
                # {h['last_seen']}" with event_ids NULL (elog.py:503-506) — the row says
                # nothing about which collector went stale except in that leading word.
                # This code used to hard-code 'sms', which measured correct for 27/27 rows
                # today and would have been silently wrong the day the calendar collector
                # aged out: a stale calendar would be filed under SMS forever, and the
                # Infra topic would have nothing to say about it. Derive it, and reject
                # loudly if the summary names something outside our vocabulary rather
                # than inventing a plausible source.
                lead = (r["summary"] or "").strip().split(" ", 1)[0]
                source = lead if lead in set(SOURCE_MAP.values()) else None
                if source is None:
                    ctr.reject("conflict", f"stale_source names an unknown source: {lead[:24]!r}")
                    continue
            elif event_id is not None:
                src_up = ev_source_by_up_id.get(int(ev_ids_raw.split(",")[0].strip()))
                source = SOURCE_MAP.get(src_up)

            connection_name = None
            if source == "sms":
                connection_name = "sms-sync"
            elif source == "calendar":
                connection_name = "calendar"
            elif source == "ledger":
                connection_name = "eventlog"

            # age is measured on opened_at_utc: the rubric divides by 86400 seconds, so
            # comparing a wall-clock instant against a UTC clock would inflate the age by a
            # phantom 5-6h and quietly decay every conflict's weight.
            contribution = conflict_contribution(severity, opened_at_utc, import_now, event_id)

            # -- due_at. Upstream `conflicts` HAS NO DEADLINE COLUMN AT ALL (measured:
            #    columns are id, found_at, kind, severity, summary, event_ids, resolved_by).
            #    So there is no upstream due_at value to preserve, and nothing date-only to
            #    mis-resolve. We do NOT synthesise a deadline: `due_at` stays NULL and the
            #    view's COALESCE(due_at_utc, opened_at_utc) is the honest fallback, exactly
            #    as the schema intends.
            #    (The previous code copied opened_at into due_at for commitment_due_passed,
            #    which asserted "the deadline was the moment the detector fired". Removed.)
            due_at = None
            due_at_utc = None

            # dedupe_key: the SUBJECT hash (see conflict_subject_key) — stable across
            # re-raises and rebuilds. It used to hash found_at too, which made every
            # detector run a new conflict.
            dedupe_key = r["subject_key"]

            title = kind.replace("_", " ")
            linked_p, linked_ps = None, None
            if event_id is not None:
                lrow = tgt.execute("SELECT pillar, pillar_source FROM event WHERE id = ?", (event_id,)).fetchone()
                if lrow:
                    linked_p, linked_ps = lrow[0], lrow[1]
            c_pillar, c_pillar_source = pillar_mod.classify_conflict(
                kind=kind, title=title, detail=r["summary"],
                linked_pillar=linked_p, linked_pillar_source=linked_ps,
            )
            try:
                cur = tgt.execute(
                    "INSERT OR IGNORE INTO conflict ("
                    " id, upstream_row_id, dedupe_key, kind, severity, event_id, person_id,"
                    " connection_id, channel, source, attention_contribution, title, detail,"
                    " opened_at, opened_at_utc, time_basis, tz_offset_minutes,"
                    " due_at, due_at_utc, resolved_at, resolution, pillar, pillar_source)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        r["id"],                    # id = the latest raise's upstream id
                        r["id"], dedupe_key, kind, severity, event_id,
                        None,                       # person_id: unknown upstream
                        conn_id.get(connection_name) if connection_name else None,
                        channel, source, contribution,
                        title,
                        r["summary"],               # detail: verbatim (PII stays in .db)
                        opened_at, opened_at_utc, opened_basis, opened_tz,
                        due_at, due_at_utc,
                        None, None,                 # all upstream rows unresolved; never invent
                        c_pillar, c_pillar_source,
                    ))
            except sqlite3.IntegrityError as exc:
                ctr.reject("conflict", f"CHECK/UNIQUE: {str(exc)[:80]}")
                continue
            if cur.rowcount:
                ctr.row("conflict")["inserted"] += 1
            else:
                ctr.row("conflict")["ignored"] += 1

    # ---------------------------------------------------------------- 5. source_health
    with phase("source_health"):
        for (cname, source, visibility, cad_s, caveat) in SYNTH_SOURCE_HEALTH:
            cid = conn_id.get(cname)
            if cid is None:
                ctr.add("source_health", considered=1)
                ctr.reject("source_health", f"connection {cname!r} not present — skipped")
                continue
            ctr.add("source_health", considered=1)
            # COVERAGE BELONGS TO THE SOURCE, NOT TO THE COLLECTOR ROW.
            # Every event we import carries connection_id = the eventlog spine, so filtering
            # by (source, connection_id) would hand 953 SMS rows to the DEAD kdeconnect
            # collector (and to the dormant historical one), and give the funnel 0 rows that
            # are really "not imported yet" rather than "empty". What this importer can
            # honestly say per (collector, source) pair is:
            #   visibility='none'      -> contributes nothing: 0 visible, no window
            #   anything else          -> rows come from the source as a whole
            # The split WITHIN a source (which collector produced which row) is not in
            # events.db — it is in sms.db.sync_state, a different store, out of scope here.
            if visibility == "none":
                cov = (None, None, 0)
            else:
                cov = tgt.execute(
                    "SELECT MIN(occurred_at_utc), MAX(occurred_at_utc), COALESCE(COUNT(*),0)"
                    " FROM event"
                    " WHERE source=? AND source_store='events'",
                    (source,)).fetchone()
            cur = tgt.execute(
                "INSERT OR IGNORE INTO source_health"
                " (connection_id, source, visibility, coverage_start, coverage_end,"
                "  rows_visible, expected_cadence_seconds, last_row_at, staleness_seconds,"
                "  caveat, checked_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (cid, source, visibility, cov[0], cov[1], cov[2] or 0, cad_s, cov[1],
                 _staleness(cov[1], run_started), caveat, run_started))
            if cur.rowcount:
                ctr.row("source_health")["inserted"] += 1
            else:
                ctr.row("source_health")["ignored"] += 1
                # a re-run should still refresh the freshness numbers, otherwise the
                # Infra screen goes stale on an otherwise-idempotent import
                tgt.execute(
                    "UPDATE source_health SET coverage_start=?, coverage_end=?, rows_visible=?,"
                    " last_row_at=?, staleness_seconds=?, checked_at=?"
                    " WHERE connection_id=? AND source=?",
                    (cov[0], cov[1], cov[2] or 0, cov[1], _staleness(cov[1], run_started),
                     run_started, cid, source))

        # The rows schema.sql seeds carry no coverage/staleness. Refresh them too — but
        # split by whether the pair is actually OUR import's business, because a blanket
        # UPDATE would write rows_visible=0 for notification/infra/email on every run
        # (a false "0 rows" right next to a caveat saying the data is merely absent).
        #   * pairs whose events we import    -> coverage/rows/staleness computed here
        #   * pairs we do not import at all    -> freshness only (checked_at)
        # A seeded PER-STORE row (e.g. connection 'eventlog', source 'eventlog') describes
        # the spine as a whole, so "rows we imported under that source" is the right number
        # for it — unlike a per-COLLECTOR row, which only owns what it actually produced.
        # Seeded PER-STORE rows are the ones whose name has no ':' (schema.sql's naming:
        # 'eventlog', 'sms-sync', 'calendar', ...); docs/15 §7 collector rows always do
        # ('eventlog:sms', 'sms-sync:konnectd'). Only the former describe a whole source, so
        # only the former get the source-wide backfill. The latter were already written
        # correctly above, and must not be overwritten by a source-wide number.
        OUR_SOURCES = tuple(sorted(set(SOURCE_MAP.values())))
        marks = ",".join("?" * len(OUR_SOURCES))
        tgt.execute(
            "UPDATE source_health SET"
            " coverage_start=(SELECT MIN(e.occurred_at_utc) FROM event e WHERE e.source=source_health.source),"
            " coverage_end  =(SELECT MAX(e.occurred_at_utc) FROM event e WHERE e.source=source_health.source),"
            " rows_visible  =(SELECT COUNT(*) FROM event e WHERE e.source=source_health.source),"
            " last_row_at   =(SELECT MAX(e.occurred_at_utc) FROM event e WHERE e.source=source_health.source),"
            " staleness_seconds=CASE WHEN (SELECT MAX(e.occurred_at_utc) FROM event e"
            "   WHERE e.source=source_health.source) IS NULL THEN NULL ELSE"
            "   CAST((julianday(?) - julianday((SELECT MAX(e.occurred_at_utc) FROM event e"
            "   WHERE e.source=source_health.source))) * 86400 AS INTEGER) END,"
            " checked_at=?"
            f" WHERE source IN ({marks})"
            "   AND connection_id NOT IN (SELECT id FROM connection WHERE name LIKE '%:%')",
            (run_started, run_started, *OUR_SOURCES))
        tgt.execute(
            f"UPDATE source_health SET checked_at=? WHERE source NOT IN ({marks})",
            (run_started, *OUR_SOURCES))

    # ---------------------------------------------------------------- 6. ingest_run
    with phase("ingest_run"):
        per_source_win = {}
        for r in ev_rows:
            src = SOURCE_MAP.get(r["source"])
            if src is None:
                continue
            # the window we report is in REAL UTC, matching coverage_start/coverage_end
            _o = iso(r["occurred_at"])
            if _o is None:
                continue
            o = (_o if time_basis_of(r["occurred_at"]) != "local_naive"
                 else tz_for(_o, args.local_tz)[1])
            w = per_source_win.setdefault(src, [o, o])
            if o and (w[0] is None or o < w[0]):
                w[0] = o
            if o and (w[1] is None or o > w[1]):
                w[1] = o
        # one ingest_run row per imported source: rows_in = upstream rows read for that
        # source, rows_upserted = rows this run actually inserted, rows_skipped = rejected.
        for src in sorted(set(SOURCE_MAP.values())):
            upstream_n = sum(1 for r in ev_rows if SOURCE_MAP.get(r["source"]) == src)
            run = tgt.execute(
                "INSERT INTO ingest_run (connection_id, source, started_at, finished_at,"
                " rows_in, rows_upserted, rows_skipped, ok, error, window_start, window_end,"
                " triaged_rows, undecided_rows, decided_at, pushed, collector_ver)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (conn_id.get("eventlog"), src, run_started, now_utc(), upstream_n,
                 by_source.get(src, 0), 0, 1, None,
                 (per_source_win.get(src) or [None, None])[0],
                 (per_source_win.get(src) or [None, None])[1],
                 0, upstream_n, None, 0,
                 f"import_events.py tz={args.local_tz}"))
        ctr.add("ingest_run", considered=len(set(SOURCE_MAP.values())),
                inserted=len(set(SOURCE_MAP.values())))

    if args.dry_run:
        tgt.rollback()
    else:
        tgt.commit()

    # ---------------------------------------------------------------- report
    total_wall = time.perf_counter() - t_start
    runtime_per_table = {
        "connection": phase_times.get("connection", 0.0),
        "person": phase_times.get("person", 0.0),
        "event": phase_times.get("event", 0.0),
        "conflict": phase_times.get("conflict", 0.0),
        "source_health": phase_times.get("source_health", 0.0),
        "ingest_run": phase_times.get("ingest_run", 0.0),
    }

    if not args.quiet:
        _ro = ("RO" if "immutable" not in up_uri
               else "RO/immutable=1 (WAL sidecars missing; newest uncheckpointed txns invisible)")
        print(f"import_events.py  upstream={up_path} ({_ro})  target={args.target}"
              f"{'  [DRY RUN]' if args.dry_run else ''}")
        print(f"  upstream rows: events={len(ev_rows)} conflicts={len(conf_rows)}"
              f" persons={len(persons_rows)} distinct actor_ids={len(actors)}")
        print(f"  newest upstream occurred_at: {newest_upstream}"
              f"   event-score clock: {'newest upstream' if args.clock_relative else 'wall'}")
        print()
        hdr = f"{'table':<14}{'considered':>11}{'inserted':>10}{'ignored':>9}{'rejected':>10}{'runtime':>10}"
        print(hdr)
        print("-" * len(hdr))
        order = ["connection", "person", "event", "conflict", "source_health", "ingest_run"]
        for t in order:
            c = ctr.row(t)
            print(f"{t:<14}{c['considered']:>11}{c['inserted']:>10}{c['ignored']:>9}"
                  f"{c['rejected']:>10}{runtime_per_table.get(t, 0.0):>9.3f}s")
            for reason, n in c["reasons"].items():
                print(f"{'':<14}  rejected[{n}]: {reason}")
        print("-" * len(hdr))
        print(f"{'TOTAL':<14}{total_wall:>50.3f}s wall")
        print()
        print("  calendar window normalisation (meta.start/meta.end):")
        for k in ("iso_offset", "all_day", "absent", "unparseable", "end_before_start"):
            print(f"    {k:<18}{cal_forms.get(k, 0):>5}")
        print(f"    all_day=1 rows    {all_day_count:>5}   (written from the parsed form, "
              f"not re-inferred from a midnight boundary)")
        print()
        print("  time_basis distribution:", dict(sorted(time_basis_hist.items())))
        tz_sorted = sorted(tz_hist.items(), key=lambda kv: (kv[0] is None, kv[0]))
        print("  tz_offset_minutes distribution:",
              {("NULL" if k is None else k): v for k, v in tz_sorted})
        print(f"  local zone: {args.local_tz}  (DST resolved per row from the tz database)")
        print()
        # ACCEPTANCE TEST — proves the diagnosis instead of restating it. The timed
        # calendar rows had a LOCAL occurred_at and an ALREADY-TRUE-UTC window_start_at,
        # and meta.start is generated independently upstream. If the shift is right,
        # occurred_at_utc lands exactly on window_start_at; if it is wrong, it does not.
        acc = tgt.execute(
            "SELECT COUNT(*) AS n,"
            " SUM(CASE WHEN occurred_at_utc = window_start_at THEN 1 ELSE 0 END) AS eq,"
            " SUM(CASE WHEN occurred_at_utc < window_start_at THEN 1 ELSE 0 END) AS lt,"
            " SUM(CASE WHEN occurred_at_utc > window_start_at THEN 1 ELSE 0 END) AS gt"
            " FROM event WHERE source='calendar' AND all_day=0").fetchone()
        print(f"  ACCEPTANCE calendar timed rows = {acc['n']}:"
              f" occurred_at_utc == window_start_at {acc['eq']}"
              f" | < {acc['lt']} | > {acc['gt']}")
        print()
        print("  CONFLICT clock (schema amendment 8688d21):")
        print("    time_basis distribution:", dict(sorted(conf_basis_hist.items())))
        conf_tz_sorted = sorted(conf_tz_hist.items(), key=lambda kv: (kv[0] is None, kv[0]))
        print("    tz_offset_minutes distribution:",
              {("NULL" if k is None else k): v for k, v in conf_tz_sorted})
        cac = tgt.execute(
            "SELECT COUNT(*) n,"
            " SUM(CASE WHEN opened_at_utc IS NULL THEN 1 ELSE 0 END) null_utc,"
            " SUM(CASE WHEN opened_at_utc GLOB"
            "   '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'"
            "   THEN 1 ELSE 0 END) glob_ok,"
            " SUM(CASE WHEN due_at_utc IS NOT NULL THEN 1 ELSE 0 END) with_due_utc,"
            " SUM(CASE WHEN due_at IS NOT NULL THEN 1 ELSE 0 END) with_due"
            " FROM conflict").fetchone()
        print(f"    upstream re-raise rows {conf_collapse['upstream_rows']} -> subjects "
              f"{conf_collapse['subjects']} -> still raised by the latest run "
              f"({conf_collapse['latest_run']}) {conf_collapse['still_raised']}; "
              f"{conf_collapse['subjects'] - conf_collapse['still_raised']} subject(s) the "
              "detector stopped raising are not imported")
        print(f"    rows {cac['n']} | opened_at_utc NULL {cac['null_utc']} | GLOB-valid "
              f"{cac['glob_ok']}/{cac['n']} | due_at set {cac['with_due']}"
              f" (due_at_utc {cac['with_due_utc']})")
        print()
        print("  connection tree (scope='source' <- collectors that feed it):")
        tree = tgt.execute(
            "SELECT p.name AS parent, COUNT(c.id) AS kids FROM connection p"
            " LEFT JOIN connection c ON c.parent_id = p.id AND c.scope='collector'"
            " WHERE p.scope='source' GROUP BY p.id ORDER BY p.id").fetchall()
        orphans = tgt.execute(
            "SELECT COUNT(*) FROM connection WHERE scope='collector' AND parent_id IS NULL"
        ).fetchone()[0]
        for r in tree:
            print(f"    {r['parent']:<14}{r['kids']:>3} collector(s)")
        print(f"    orphan collectors (parent_id NULL): {orphans}  [must be 0]")
        print()
        if ages:
            ages.sort()
            n = len(ages)
            def pick(pct: float) -> float:
                return ages[min(n - 1, int(pct * n))]
            print(f"  event age_days vs clock: p10={pick(.10):.1f} median={pick(.50):.1f} "
                  f"p90={pick(.90):.1f} max={ages[-1]:.1f}")
        print("  event attention_band distribution:", dict(sorted(band_hist.items())))
        print("  per-source event counts:", dict(sorted(by_source.items())))
        print(f"  has_action=1 rows: {has_action_count}")

    # The idempotency proof does not live in this file's memory: ingest_run carries
    # rows_in/rows_upserted for every run, so `SELECT started_at, rows_upserted FROM
    # ingest_run` IS the audit trail of a re-run inserting 0.
    up.close()
    if not args.dry_run:
        tgt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    tgt.close()
    return 0


def _staleness(last_row_at: str | None, checked_at: str) -> int | None:
    if not last_row_at:
        return None
    try:
        a = datetime.strptime(last_row_at, "%Y-%m-%dT%H:%M:%SZ")
        b = datetime.strptime(checked_at, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return int((b - a).total_seconds())


def _attachments_meta(v) -> str:
    """schema.sql: attachments is 'JSON METADATA ONLY ({name,mime,size,path}); no blobs'.

    Upstream sms meta carries `attachments` as a JSON STRING on 99/953 rows (the other
    854 have no key at all). Parse it and keep only metadata-looking fields; anything we
    cannot classify is counted by the empty object rather than copied.
    """
    if not v:
        return "[]"
    try:
        parsed = json.loads(v) if isinstance(v, str) else v
    except (ValueError, TypeError):
        return "[]"
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return "[]"
    out = []
    for item in parsed:
        keep = {}
        if isinstance(item, dict):
            for k in ("name", "mime", "size", "mime_type", "type"):
                if k in item and isinstance(item[k], (str, int, float)):
                    keep["mime" if k in ("mime_type", "type") else k] = item[k]
        out.append(keep)
    return json.dumps(out, separators=(",", ":"))


def _open_upstream(up_path) -> tuple[sqlite3.Connection, str]:
    """Open the upstream store READ-ONLY, degrading safely when mode=ro is impossible.

    mode=ro is the contract (AGENTS.md hard rule 1) and it is tried FIRST, because it is the
    only mode that gives us SQLite's own write refusal.

    WHY IT CAN FAIL WITHOUT ANYTHING BEING WRONG: events.db is a WAL-mode database (verified:
    header bytes 18/19 == 2). Opening a WAL database, even read-only, makes SQLite look for
    the -shm/-wal sidecars and CREATE them if they are missing. If the sidecars have been
    checkpointed away (a teammate running `PRAGMA wal_checkpoint(TRUNCATE)` does exactly
    that — observed: the sidecars disappeared at 16:20), then a mode=ro open fails outright
    with "unable to open database file" even though the file is perfectly readable.
    AGENTS.md documents this same class of failure for funnel.db / hermes state.db.

    The fallback is ?mode=ro&immutable=1, which is the mode AGENTS.md prescribes for exactly
    this situation. `immutable=1` tells SQLite to create no sidecars and take NO locks, which
    makes it STRICTLY safer than plain ro on the side effects that matter here: it cannot
    modify the store or its directory. Its documented cost is that it ignores a non-empty
    WAL — i.e. it can miss the newest not-yet-checkpointed transactions. That is why it is
    only ever a FALLBACK, and why the fact that it was used is printed and recorded.
    """
    last = None
    for uri in (f"file:{up_path}?mode=ro", f"file:{up_path}?mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True)
            con.execute("PRAGMA query_only=ON")  # belt and braces
            con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            con.row_factory = sqlite3.Row
            # sqlite3.Connection forbids attribute assignment, so the mode travels beside
            # the handle rather than inside it.
            return con, uri
        except sqlite3.Error as exc:          # noqa: PERF203 — two attempts, by design
            last = exc
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass
    raise SystemExit(
        f"FATAL: cannot open upstream {up_path} read-only in any safe mode.\n"
        f"  tried mode=ro and mode=ro&immutable=1; last error: {last}\n"
        f"  REFUSING to fall back to a writable handle (AGENTS.md hard rule 1).")


def _assert_readonly(con: sqlite3.Connection) -> None:
    """Prove the upstream handle cannot write, before anything else runs.

    mode=ro is the contract (AGENTS.md hard rule 1); this is the check that the contract
    actually holds, so a later refactor cannot quietly drop `?mode=ro` and still pass.
    """
    # immutable=1 also refuses writes, but with a different error; either way a successful
    # CREATE means the handle is NOT read-only and we must stop rather than continue.
    try:
        con.execute("CREATE TABLE _lifeos_write_probe (x INTEGER)")
    except sqlite3.Error:
        return  # expected: readonly / immutable
    raise SystemExit("FATAL: upstream connection accepted a write — refusing to continue")



# ==============================================================================
# FRICTION — every place the schema or the data pushed back, and what we did
# ==============================================================================
# This section exists because the schema is another agent's file and is NOT edited by
# this importer. Each entry: what fought us / what we did / what would fix it properly.
#
# 1. TIMEZONES — FULLY SOLVED 2026-11-03 BY occurred_at / time_basis / tz_offset_minutes /
#    occurred_at_utc.
#    The original defect: `events.occurred_at`/`recorded_at` are NAIVE LOCAL strings with
#    the offset dropped at ingest (docs/15 §8). MEASURED: upstream occurred_at is
#    meta.start with the offset STRIPPED and the WALL CLOCK PRESERVED (35/35 calendar rows:
#    occurred_at[:16] == meta.start[:16] "-05:00"/"-06:00"). So the letter Z was a lie, and
#    v_timeline ordered on that column interleaved two clocks.
#    THE FIX, three columns doing three jobs:
#        occurred_at        the upstream value, untouched — the evidence pointer
#        time_basis         'local_naive' (3,557) | 'utc' (6) | 'unknown' (0)
#        tz_offset_minutes  that ROW's offset east of UTC, from the tz database: -300 (CDT)
#                           or -360 (CST). Per row because the archive crosses DST; a
#                           single constant would be wrong for half the year.
#        occurred_at_utc    occurred_at shifted into real UTC — what every view and index
#                           reads. Bare dates: offset 0, occurred_at_utc = occurred_at.
#    ZONE IS EXPLICIT: ZoneInfo("America/Chicago"), never the box's implicit local zone, so
#    results do not depend on TZ / /etc/localtime / host. `--local-tz` overrides.
#    ACCEPTANCE TEST (proves the shift, does not restate it): meta.start is generated
#    independently upstream and is already true UTC, so for the timed calendar rows
#    occurred_at_utc must land exactly on window_start_at. Measured 35/35 equal, 0 less
#    than, 0 greater than. The old failure mode — 35/41 rows reading as "occurred before
#    their own window" — is gone.
#    REMAINING, and not fixable here: `received_at` has no _utc companion in the schema, so
#    it is still the upstream 'Z'-labelled local form (see #13).

# 2. ALL-DAY CALENDAR ROWS — CLOSED 2026-11-03 BY event.all_day.
#    Google's all-day `end` is EXCLUSIVE (start D, end D+1), so a literal read gives a 2-day
#    window for a 1-day event; and the day is local, not UTC.
#    RESOLVED: we clamp end to the start's day and set `all_day=1` on exactly those rows
#    (6 here), written from the parsed form rather than re-inferred from a midnight boundary
#    — which is what schema.sql now requires consumers to read. occurred_at is pinned to
#    window_start so it stays inside its window (6/6 verified).
#    STILL TRUE: the window is the local day labelled as UTC, a ~6 h slip. `all_day` makes it
#    visible and renderable; `time_basis` records that the timestamp base is not UTC; neither
#    recovers the lost offset.

# 3. connection GRANULARITY — CLOSED 2026-11-03 BY connection.scope + parent_id.
#    The table had two seed authors at different granularities (schema.sql per STORE,
#    docs/15 §7 per COLLECTOR), so 21 flat rows existed with two different rows both
#    claiming source 'sms'.
#    RESOLVED: the 10 schema rows are scope='source'; our 11 collector rows are inserted
#    with scope='collector' and a parent_id resolved to the matching source row (eventlog:*
#    -> eventlog, zkr:* -> zkr, sms-sync:* -> sms-sync, funnel:macrodroid -> notification).
#    We never insert a second scope='source' row, and a collector whose parent cannot be
#    resolved is REFUSED and counted as a rejection rather than inserted as an orphan.
#    Final state: 10 sources + 11 collectors = 21 rows, 0 orphans, every collector under
#    exactly one parent.

# 4. UPSTREAM conflicts.event_ids IS NOT JSON, AND THE COLUMN NAME LIES.
#    Despite the name it holds ONE id as free text: 604/604 non-NULL rows are a single
#    integer, ZERO contain a comma. json_valid() is 0 on every row and json_extract raises
#    "malformed JSON", so any importer reaching for JSON1 here fails at the first row.
#    WHAT WE DID: parse the integer, resolve it through
#    (source_store='events', source_row_id) — NOT upstream events.id, see #12 — and store
#    it in conflict.event_id. All 604 resolved; none dangled.
#    WATCH OUT: those 604 refs point at only 15 DISTINCT events. That is upstream's
#    distribution, not a bug here, but it means "which conflict points at this event?"
#    has an extremely peaked answer and any UI should not paginate by it.
#    FIX (for upstream, not for us): name it event_id and make it an INTEGER.

# 5. `has_action` HAS NO UPSTREAM SOURCE AT ALL, AND THAT DECIDES THE QUEUE.
#    schema.sql/validate_schema.py treat has_action as a per-row "this asks something of
#    you". Nothing in events.db encodes that (no action column; conflicts are cross-row
#    detectors; docs/15 §4.2: no engagement signal anywhere). Set 0 on all 3,563 rows.
#    CONSEQUENCE, stated loudly: v_inbox's event arm is EMPTY today and the whole queue is
#    the 730 conflict rows. Event attention scores are correspondingly tiny (0.0-0.13) and
#    every event lands in 'fyi'/'noise'. This is the honest output, but anyone expecting a
#    populated "Waiting on me" list from events alone should read this line first.
#    FIX: app-written has_action (it is already an app column), or a reply-latency signal.

# 6. person.id CANNOT "MIRROR upstream persons.id" WITHOUT CARRYING THE NAME.
#    Upstream persons.id is TEXT and IS the person's name. schema.sql docs say
#    "id mirrors upstream persons.id" while also forbidding the name from being copied.
#    WHAT WE DID: allocated positive ids from 1000, kept the raw id in person.upstream_actor
#    (the documented mapping anchor), display_name = 'person <sha256(id)[:8]>'.
#    person.numbers stays '[]' — upstream numbers is a raw comma-separated list of REAL
#    phone numbers on 10/10 rows, and a derived table a browser queries is the wrong place
#    for it. (AGENTS.md rule 2.)
#    FIX: nothing, really — upstream_actor is the right anchor. The DDL comment is the
#    thing that is wrong.

# 7. THE LEDGER ACTOR IS NOT A PERSON, BUT THE SCHEMA'S ADVICE IS "CREATE A PLACEHOLDER".
#    One actor_id (sha256 471614e5) backs 2,563 ledger + 1 report row and has no persons
#    row. schema.sql: "the importer instead creates PLACEHOLDER persons (role='unknown')".
#    Creating a HUMAN placeholder for an automated account would inflate the people count
#    and put a fake person in v_crossref matching.
#    WHAT WE DID: id = -1 sentinel, role='unknown', is_household=0, notes say why. It is
#    distinguishable from a real placeholder (which gets -1000 and below).
#    FIX: a person.kind column, or an explicit `is_placeholder` boolean.

# 8. `channel='1:1'` FOR ALL SMS IS A SNAPSHOT FACT, NOT A GUARANTEE.
#    953/953 events.db sms rows are 1:1 today (526 numeric thread ids, 427 rcs-notif). If
#    the elog sms stage ever learns group threads this becomes a mislabel with no warning.
#    FIX: derive channel from the thread shape, once a group shape exists to derive from.
#
# 8b. `direction='unknown'` IS NOW A REAL VALUE, AND ON OUR SLICE IT IS THE MAJORITY.
#    Before the 2026-11-03 amendment the importer had to write 'self' for anything that was
#    not inbound/outbound, which asserted "you sent this" about rows we knew nothing about.
#    MEASURED: sms meta.direction is inbound 902 / outbound 51 (key present on 953/953) and
#    NO non-sms source carries a direction key at all. So 2,610 rows — 2,563 ledger, 41
#    calendar, 6 chat/report — are genuinely 'unknown', and every other row keeps its real
#    value. Nothing is guessed. The upstream string is preserved in raw.direction_upstream.
#    Note the schema comments mention 288 unknown-direction rows in sms.db; that store is
#    import_sms.py's business and those rows reach events.db only through the --days 3
#    ingest window, where direction is always present.

# 9. `sms-sync:kdeconnect` IS `dead` AND NOTHING UPSTREAM SAYS SO.
#    source_health upstream has 2 rows (sms, calendar). The dead collector lives only in
#    sms.db.sync_state. The importer synthesises 11 source_health rows, and models the dead
#    collector as visibility='none' (window UNKNOWN) rather than 0 rows (window EMPTY) —
#    the schema's own distinction. connection.status='dead' carries the rest.
#    FIX: none needed here; this is the designed behaviour. It is listed because it was the
#    single most useful thing the import surfaced and should not be quietly dropped later.

# 10. `ingest_run.triaged_rows`/`undecided_rows`/`decided_at` ARE NOT OURS.
#     They are funnel Phase-2 vocabulary (docs/00 §3). This importer writes triaged_rows=0
#     and undecided_rows=rows_in, i.e. "nothing classified here", rather than inventing
#     numbers in someone else's columns.

# 11. NUMERIC COUPLING NOT EXPRESSIBLE IN DDL: `event.attention_score` vs
#     `conflict.attention_contribution` MEET IN v_inbox BUT DO NOT SHARE A SCALE.
#     They now do on purpose — both use wall-clock age and exp(-age/7) — but nothing in
#     the DDL records that. Changing one half-life silently re-ranks the unified queue.
#     FIX: a comment is all there is; see the two constants at the top of this file.

# 12. conflict.event_id DOES NOT REFERENCE `event.id` AND CANNOT BE ALLOWED TO.
#     conflict.event_id is `REFERENCES event(id) ON DELETE CASCADE`, but the upstream value
#     is an events.db row id. This importer's event ids are assigned by the AUTOINCREMENT
#     on insert, so upstream id 1159 is very likely NOT our id 1159 — inserting the upstream
#     number directly would either dangle (FK violation) or, far worse, silently point at
#     an UNRELATED event and cascade-delete a real row when a conflict is removed.
#     WHAT WE DID: resolve upstream id -> our id via (source_store='events', source_row_id)
#     before writing, and reject (count + reason) rather than guess.
#     FIX: nothing in the DDL, but a bulk re-import that recreates `event` from scratch will
#     leave conflict.event_id pointing at the OLD ids. Lifeos.db is derived, so the rule is:
#     rebuild `event` and `conflict` TOGETHER, never one without the other.

# 13. `received_at` HAS NO UTC COMPANION COLUMN.
#     The amendment gave `occurred_at` the trio (occurred_at / time_basis /
#     tz_offset_minutes / occurred_at_utc) but left `received_at` alone. Upstream
#     `recorded_at` is written by the same elog.py writer, in the same naive wall clock, so
#     `received_at` is local time wearing a 'Z' — the exact bug the amendment fixed for
#     occurred_at, still live in this one column.
#     WHAT WE DID: wrote it through with iso() and nothing else. We do NOT shift it, because
#     there is no time_basis-received or tz_offset-received column to tell a reader what a
#     shifted value would mean, and inventing a second convention in one table is worse than
#     a consistent lie. The ingest lag the column exists to express (occurred != received,
#     "often hours") is SECOND-order next to a constant 5-6 h zone error, which is why this
#     is a labelled defect rather than an urgent one.
#     FIX: mirror the trio — `received_at_utc` (+ reuse tz_offset_minutes). It is the same
#     shift, and it is only not done because the schema does not have the column yet.

# 14. THE CONFLICT CLOCK — VERIFIED, NOT ASSUMED (schema amendment 8688d21).
#     The old column comment claimed `opened_at` was "ISO-8601 UTC". The brief said verify,
#     because a detector could compute opened_at rather than stamp it with now(). VERIFIED
#     on a read-only handle, by anchoring to ~/eventlog/ingest.log, whose run stamps carry a
#     REAL offset ('@ 2026-11-03T16:20:33-06:00'):
#       * 705/737 `found_at` values are BYTE-IDENTICAL to an `elog:conflicts` run stamp
#         (85 distinct run instants, spanning the real CDT->CST change: 52 runs -05:00,
#         33 runs -06:00). Delta to the nearest run: min = median = max = 0 seconds.
#       * the remaining 32 predate the log's first entry (2026-10-28T00:26:09-05:00) and sit
#         on the same bootstrap-day wall clocks (Oct 27 16:29:07, Oct 27 23:18:52,
#         Oct 30 16:20:29) — the log simply does not reach them, so they are one run,
#         not an anomaly.
#       * so found_at IS the same naive-local wall clock as events.occurred_at: same writer.
#     CONSEQUENCE: all 737 rows are time_basis='local_naive', shifted with
#     ZoneInfo("America/Chicago") exactly as events are: -300 (521 rows) / -360 (216 rows),
#     with the boundary visible inside November itself (7 rows at -300, 216 at -360).
#
# 15. `due_at` DOES NOT EXIST UPSTREAM. (schema amendment 8688d21)
#     Measured: upstream `conflicts` columns are id, found_at, kind, severity, summary,
#     event_ids, resolved_by. There is NO deadline field, so there is no date-only value to
#     mis-resolve and nothing to report for "how many due_at are YYYY-MM-DD": the answer is
#     0 of 0, because the column has no upstream source at all.
#     The previous importer copied `opened_at` into `due_at` for commitment_due_passed, which
#     asserted "the deadline was the instant the detector fired" — an invented midnight-grade
#     fiction of exactly the kind the brief forbids. REMOVED: due_at and due_at_utc are NULL
#     on all 737 rows, and v_inbox's COALESCE(due_at_utc, opened_at_utc) falls back to the
#     detector's instant, which is the honest answer.
#     The three chat `commitment` rows DO carry meta.due as a full 19-char timestamp (no
#     date-only values), but that is a different row set; conflating them with the 244
#     commitment_due_passed conflicts would be inventing the link, so we do not.

if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 — a crash must still say WHERE
        traceback.print_exc()
        raise SystemExit(1)
