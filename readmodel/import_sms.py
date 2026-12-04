#!/usr/bin/env python3
"""import_sms.py — project ~/sms-sync/data/sms.db (the RAW store) into readmodel/lifeos.db.

Run:
    python3 readmodel/import_sms.py                     # full 41k history
    python3 readmodel/import_sms.py --dry-run           # read + validate + report, no writes
    python3 readmodel/import_sms.py --db other.db       # a scratch copy instead of lifeos.db
    python3 readmodel/import_sms.py --limit 500         # smoke test on the first N messages

WHY THIS READS sms.db AND NOT events.db
---------------------------------------
Two SMS stores exist on this box and they are not interchangeable:

    ~/eventlog/events.db      953 sms rows   (its ingest runs `--days 3`, so it is a 3-day window)
    ~/sms-sync/data/sms.db  41,653 sms rows  (2022-03-07 -> 2026-11-03, 4.7 years)

Only 953 of the 41,653 raw messages have ever been projected into the spine. Reading sms.db
directly is the whole point of this importer: it is the only way the overlay can see more
than the last three days of messaging. `source_store='sms'` records which store a row's
`source_row_id` refers to, because `event.source_row_id` is otherwise ambiguous between them.

TIMESTAMPS — `timestamp`, NOT `date_sent` (both columns exist; only one is current)
-----------------------------------------------------------------------------------
`sms.db.date_sent` is STALE: its maximum is 2026-02-19, while `timestamp`'s maximum is
2026-11-03 — i.e. `date_sent` has not been written for ~8 months of traffic, and it is NULL on
51.6% of rows. It looks like the natural field (the name says "when it was sent") and it is the
wrong one. We use `timestamp` and we normalise it to the schema's fixed-width
'YYYY-MM-DDTHH:MM:SSZ' UTC form, because the column arrives in TWO shapes:

    19 chars  'YYYY-MM-DDTHH:MM:SS'          (naive, local; 29,742 rows)
    26 chars  'YYYY-MM-DDTHH:MM:ss.ffffff'   (fractional seconds; 11,911 rows)

The schema's §6 contract is that string comparison == chronological comparison, which only
holds at fixed width. Everything is truncated to whole seconds and suffixed 'Z'.

TIME_BASIS — MEASURED, NOT ASSUMED
----------------------------------
The schema's `time_basis` exists because upstream is NOT uniformly UTC and stamping a 'Z' on a
local wall clock is a silent 5-6 hour error. So this importer MEASURED sms.db rather than
guessing, and the answer is the opposite of what the store's own docstring claims.

The store says `timestamp` is "Converted from Unix ms". It is not. Evidence, independent of
`timestamp` itself:

  (1) THE EPOCH FIELD. `messages.raw_data` on `historical` rows carries `date`, an epoch value
      from the phone's own SMS provider. Pairing epoch->UTC against the stored `timestamp` for
      all 26,318 historical rows and bucketing the delta in whole seconds:
          0s (genuinely UTC) : 0 rows
          -5h               : 6,611 rows
          -6h               : 3,673 rows
      and the split is purely seasonal -- -5h in Mar-Oct (CDT), -6h in Nov-Feb (CST), with
      both present only in the two DST transition months (Mar: -6h=362/-5h=730,
      Nov: -6h=721/-5h=83). That is US-Central local wall clock, to the hour.
      (The remaining historical rows carry a 10-DIGIT `date` -- seconds, not milliseconds -- so
      dividing by 1000 maps them to 1970 and they are unusable. 16,034 rows, excluded above.)

  (2) A SECOND, INDEPENDENT POPULATION. The 14,481 `konnectd` rows have no `raw_data`, but they
      have `imported_at` (the sync's own clock, SQLite CURRENT_TIMESTAMP, i.e. UTC). Delta
      `imported_at - timestamp` clusters at +5h (2,283 rows) and +6h (71 rows). A message
      imported minutes after arrival should show delta ~0 if both columns were UTC; the +5/+6
      shows `timestamp` reads EARLIER than the UTC import clock -- exactly what a local
      wall-clock column does at UTC-5/-6.

  CONCLUSION: `timestamp` is local naive wall clock => `time_basis='local_naive'` for every row
  we take from it. NOT 'utc' (disproved, 0/26,318 literal matches) and NOT 'unknown' (it is
  known: we know precisely what clock it is on).

  WHAT WE DELIBERATELY DO NOT DO: rewrite the value into real UTC. The schema is explicit that
  the trailing 'Z' is a format requirement, not a truth claim, and that "only upstream can fix
  it" — shifting here would move `occurred_at` 5-6 hours away from the upstream evidence chain
  and break the one property that makes cross-store reconciliation possible. The honest fix is
  the column, and it is set. Anyone rendering "when did this happen" must apply
  time_basis='local_naive' + LOCAL_UTC_OFFSET (the same UTC-6 constant the notification importer
  uses, or a proper tz database for historical DST).

THE CORRECTED COLUMN — occurred_at is evidence, occurred_at_utc is the sort key
--------------------------------------------------------------------------------
`occurred_at` stays EXACTLY as upstream wrote it — sms.db's own text, with whatever shape and
suffix it arrived with (none, in practice). It used to be stored through `iso_utc()`, which
appended a 'Z': that put a UTC claim on 41,682 naive local stamps in the one column whose job is
to be reconciled against the evidence chain, so the schema now rejects it. We never rewrite it:
it is the pointer back to sms.db, and shifting it would break that reconciliation.

`occurred_at_utc` is the separate sortable column every view and index now uses. It is derived
here per row:
    time_basis='local_naive' -> resolve the wall clock in LOCAL_TZ (America/Chicago, given
                                EXPLICITLY as a constant, never inherited from the box), take
                                that date's DST-aware offset from the zoneinfo database, and
                                shift into real UTC.
    time_basis='utc'         -> copy (offset 0)
    time_basis='unknown'     -> copy, tz_offset_minutes NULL. The row stays visible, but NULL
                                is the honest statement that its timeline position is unproven.
`tz_offset_minutes` is per-row precisely because one constant would be wrong for a large slice
of a 4.7-year archive: measured -360 for 13,923 rows and -300 for 27,745 (current totals).

WHY THE COLUMN HAD TO EXIST (this was a real, visible bug): with the timeline sorting on
`occurred_at`, 41,676 local-wall-clock sms rows interleaved against true-UTC notification rows
with a 5-6 hour error. Measured on a single UTC hour window (2026-11-03T20:00..22:00Z): sorting
on `occurred_at` saw 70 rows and EVERY ONE was a notification — 16 sms rows from that same hour
were silently invisible. Sorting on `occurred_at_utc` sees 86 and places them correctly.

ACCEPTANCE TEST — run it with `--acceptance`. On the 10,284 `historical` rows whose
raw_data.date carries a real millisecond epoch (an independent clock), the corrected column
matches that epoch on 10,284/10,284 rows (100.0000%) within the one-second window that
truncation could have discarded, with 0 rows outside it and a residual range of [-0.999, 0.000].
Exact-to-the-millisecond is only 338 because sms.db stores `timestamp` truncated to whole
seconds; the sub-second remainder was discarded by the STORE, not by us.

IDENTITY
--------
    source       = 'sms'
    source_store = 'sms'
    dedupe_key   = kind | ROW SOURCE | internal_id
                   = sha32('sms|' + sms.db messages.source + '|' + internal_id)
                   (measured: 41,682 distinct over 41,682 rows, 0 collisions — re-measured by
                   --audit, which now also compares this against the formula the code previously
                   used and reports how many keys changed)
    thread_key   = sms.db `thread_id` VERBATIM

`thread_id`, NOT `address`, decides a thread. Measured on the real store:
  * 16,309 of 41,653 messages (39.2%) have a NULL `address`;
  * 333 threads carry ZERO addresses and 137+ carry several (up to 12), so an address-derived
    key would leave 333 threads unkeyed AND merge group conversations into one;
  * 52 threads mix more than one ingestion `source`, so `thread_id` is the only stable key.

`messages.source` VALUES AND WHY THEY MUST STAY QUERYABLE
---------------------------------------------------------
Measured distribution (all four values reach `raw.source`, and `raw.source_class`):

    historical   26,318   phone SMS/MMS backup backfill, numeric thread ids
    konnectd     14,480   live KDE Connect bridge, '<hex8>:<digits>' thread ids
    rcs-notif       438   RCS *NOTIFICATION PREVIEWS* — NOT full messages (see below)
    kdeconnect      417   legacy KDE Connect rows, no raw_data

`receiver_package='kdeconnect-notification'` on exactly those 438 `rcs-notif` rows, and its body
is a phone-shade notification excerpt (mean 94 chars, max 1,037) rather than a conversation turn.
So `rcs-notif` rows are marked, not silently blended:

    raw.is_notification_preview = true      (machine-readable, for the UI)
    raw.source_class            = 'notification_preview' | 'message'
    summary                     = fixed literal prefix naming the class (never message text)

A UI that shows previews must render them differently from real messages — with them inline and
indistinguishable, the timeline would claim the spouse channel was covered when only its banners
were. The upstream honesty statement is the same one: RCS 1:1 *threads* never arrive.

ATTACHMENTS — METADATA ONLY
---------------------------
`messages.attachments` (JSON) and the `attachments` table are projected as METADATA ONLY:
{index, mime_type, part_id, filename, file_size, width, height, has_local_path}. We never copy
`filepath` contents and never read `base64_data` — 562 of the 1,596 attachment rows carry inline
base64 (up to ~30 KB of image bytes each), and reading any of that would put message media into
`lifeos.db`. `filename` and `filepath` themselves are also dropped: they are someone's photo name
on someone's disk. Only the shape survives.

BATCHING, AND WHY THE ROWS ARE HELD IN MEMORY
---------------------------------------------
Inserts are chunked `executemany` calls of CHUNK (2,000) rows inside ONE transaction, rather than
41,653 individual INSERTs. Measured on this box: 41,653 rows take ~1.7-1.9 s of insert time inside
a single transaction, and the whole run (read + validate + project + write) is ~4-5 s wall clock,
peaking at ~77 MiB RSS. The same work as 21 auto-committed transactions is only marginally slower
(this machine's fsync is cheap), but one transaction is the right shape because it makes the run
atomic: a crash mid-import leaves the previous state, not a half-written source, which is what
`ingest_run`'s "a second run must upsert 0" contract depends on.

Memory behaviour, stated honestly: the full projected result set (~41k tuples, each carrying a
JSON `raw` blob) is accumulated in `staged` and is NOT streamed — that is the ~77 MiB peak. It is
held because the run needs a total count for `ingest_run` and `source_health`, and because the
whole thing fits in 80 MiB. At 10x the row count this should become a streaming write with a
separate COUNT pass; it does not need to be now, and pretending a 41k-row import needs streaming
would be premature.

REJECTION POLICY
----------------
A row is REJECTED (skipped and counted, never silently dropped) when it cannot be projected
faithfully: no `internal_id` (so no dedupe_key), no `thread_id` (so no thread_key), or a
`timestamp` that will not parse into ISO-8601 UTC. Rejections are reported per reason and total.
Measured today: 0 rejections of 41,653 — every row projects. The paths are exercised by unit
tests rather than by the data, and a future sms-sync release that starts writing half-formed rows
will show up as a non-zero count here instead of an error.

PII
---
No message text, name, or phone number is ever printed. `body`/`subject` ARE projected into
`event.body`/`event.title` because lifeos.db is gitignored derived data (AGENTS.md rule 2);
stdout carries counts, ids and hashes only. `messages.subject` is deliberately NOT projected:
on `historical` rows it holds a base64 protobuf blob, not a subject line.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ids  # noqa: E402  (W-33: event.id = BASE[source_store] + source_row_id)
import pillars as pillar_mod  # noqa: E402  (W-92: 5-pillar life-goal classifier)

# ---------------------------------------------------------------------------------------------
# Paths. Upstream is READ-ONLY evidence; lifeos.db is derived and gitignored.
# ---------------------------------------------------------------------------------------------
HOME = os.path.expanduser("~")
SMS_DB = os.path.join(HOME, "sms-sync", "data", "sms.db")
LIFEOS_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lifeos.db")
# The schema lives next to this script; the collision test applies it to an in-memory DB.
SCHEMA_SQL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")

SOURCE = "sms"
SOURCE_STORE = "sms"
# The `kind` field of dedupe_key: the event.source namespace, deliberately distinct from
# sms.db's own `messages.source` (`src`), which is the ROW-level sub-source.
KIND = "sms"
CONNECTION_NAME = "sms-sync"
CHUNK = 2000  # rows per executemany()

# The one value in `messages.source` that is NOT a message.
PREVIEW_SOURCE = "rcs-notif"

# Per-source attention bases. Readmodel README §4b: attention_score is computed AT INSERT.
#   sms-inbound  : someone wrote to you; the default conversational weight.
#   sms-outbound : you wrote it; not something waiting on you.
#   preview      : a *notification preview*, weaker evidence than a message — it is proof the
#                  banner appeared, not proof you were told. Scaled down accordingly.
BASE_INBOUND = 0.55
BASE_OUTBOUND = 0.20
BASE_PREVIEW = 0.30
# SMS has no "asks something of you" detector (no NLP on message text — AGENTS.md rule 4 keeps
# any model work local, and this importer runs no model at all). So has_action is NEVER 1:
# inventing it from keywords would be exactly the "confident and wrong" ranker README §4b warns
# about. Conflict rows are what put things in v_inbox for this source.
HAS_ACTION = 0
# A message is an instant on a timeline, never an all-day block.
ALL_DAY = 0

# THE WALL-CLOCK ZONE OF sms.db. Named EXPLICITLY rather than inherited from the box, because a
# corrected timestamp must not depend on where the importer happens to run: a CI runner in UTC, or
# a VPS in Europe, would silently produce a different `occurred_at_utc` for the same rows. The
# constant is the DATA's zone, not the machine's. Measured (see TIME_BASIS in the module
# docstring): the archive is US Central — -300 min (CDT) and -360 min (CST), with the split
# falling on real DST transition dates. Override with --local-tz only if the phone's zone changes.
DEFAULT_LOCAL_TZ = "America/Chicago"
LOCAL_TZ = ZoneInfo(DEFAULT_LOCAL_TZ)

# Confidence in DERIVED fields (person, action). Nothing here is derived from message text:
# the row is a faithful projection of a stored message, so confidence is about the projection.
CONF_FULL = 0.95      # full message, address present
CONF_NOPATH = 0.80    # full message, no thread-context beyond thread_id
CONF_PREVIEW = 0.40   # notification preview: truncated by construction

# Recency half-life for ONE-TO-ONE CONVERSATION. README §4b's `exp(-age_days/7)` has a ~4.85-day
# half-life, which is right for a conflict detector that only ever looks at the last 8 days and
# wrong for a 4.7-year message archive: at 30 days a message scores 1.3% of its base and at a
# year, 1e-22. A conversation that is a week old is not noise, so the decay here is deliberately
# slow — 180 days (half-life ~125 days): a 1:1 inbound scores 0.52 today, 0.50 at 6 months, 0.44
# at a year, 0.31 at 3 years. The rubric is SHARED with the conflict feed in spirit (base x
# recency x confidence) but its constants are per-source, which README §4b already says
# ("per-source bases"). This is the one place a reader should expect a different number.
RECENCY_HALF_LIFE_DAYS = 180.0

TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------
def iso_utc(raw: str | None) -> tuple[str | None, str]:
    """Normalise sms.db's two timestamp shapes to the schema's fixed-width form.

    Returns (value, time_basis) where time_basis is one of the schema's three members.

    MEASURED: sms.db `timestamp` is LOCAL WALL CLOCK, not UTC. (The old docstring here claimed
    the opposite — "converted from Unix ms" — and that claim was WRONG. See the TIME_BASIS
    section of the module docstring for the measurement that disproves it.) So we do NOT claim
    'utc'. The schema's format contract forces a trailing 'Z' so text comparison stays
    chronological; for these rows that 'Z' is a lie, and `time_basis='local_naive'` is exactly
    the column that records the truth. We do not shift the value either: rewriting local->UTC
    would move `occurred_at` by 5-6 hours relative to the upstream evidence chain, and only
    upstream (sms-sync emitting real UTC) can fix that at the source.

    Returns (None, 'unknown') when unparseable — the caller counts that as a rejection.
    """
    if not raw:
        return None, "unknown"
    s = raw.strip()
    if not s:
        return None, "unknown"
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        # naive input == local wall clock (measured), NOT UTC. Preserve the wall clock verbatim,
        # stamp the schema's 'Z' for sortability, and label the basis honestly.
        return dt.strftime(TS_FMT), "local_naive"
    try:  # last resort: anything fromisoformat understands (explicit offsets, 'Z')
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None, "unknown"
    if dt.tzinfo is None:
        # still naive after the fallback: same local-wall-clock conclusion
        return dt.strftime(TS_FMT), "local_naive"
    # an explicit offset IS a real instant: converting it to UTC is sound, so this one is 'utc'
    return dt.astimezone(timezone.utc).strftime(TS_FMT), "utc"


def to_utc(ts_norm: str, time_basis: str) -> tuple[str, int | None]:
    """Derive (occurred_at_utc, tz_offset_minutes) for one row.

    This receives the **normalised** timestamp from `iso_utc()`, not the stored
    `occurred_at`: the column keeps upstream's text verbatim, and this function's job is
    the SEPARATE sortable column the schema's views and indexes order on. Renamed from
    `occurred_at` on 2026-11-03 because the old name invited exactly that confusion.

      basis 'utc'         -> offset 0, occurred_at_utc == ts_norm (no arithmetic at all)
      basis 'local_naive' -> resolve the wall clock in LOCAL_TZ, PER ROW'S DATE, so DST is handled
                             by the zoneinfo database rather than by a single constant. The offset
                             is therefore -300 min in summer and -360 in winter, switching on the
                             real transition dates.
      basis 'unknown'     -> offset NULL (we do not know the clock), occurred_at_utc == ts_norm.
                             The row stays present and visible; its position on a timeline is just
                             not trustworthy, which is exactly what NULL says.

    The returned string is the schema's fixed-width '[...]Z' form (the CHECK is a GLOB
    pattern) — that contract lives on THIS column and nowhere else.
    """
    if time_basis == "utc":
        return ts_norm, 0
    if time_basis != "local_naive":
        return ts_norm, None            # 'unknown': copy, no offset claim
    wall = datetime.strptime(ts_norm, TS_FMT)           # naive wall clock
    aware = wall.replace(tzinfo=LOCAL_TZ)                   # the DATA's zone, never the box's
    offset_min = int(aware.utcoffset().total_seconds() // 60)
    return aware.astimezone(timezone.utc).strftime(TS_FMT), offset_min


def sha32(text: str) -> str:
    """32-hex-char sha256 prefix — docs/15 §2 stores keys this way."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def dedupe_key(kind: str, src: str, internal_id: str) -> str:
    """docs/15 §2.2: sha256('sms|' + sms.db `messages.source` + '|' + internal_id).

    THREE DISTINCT PARTS, and the signature now forces that. A previous version took
    (source, internal_id) and was called with the literal "sms" at every call site, so it built
    "sms|sms|<internal_id>" — the row's own `messages.source` never entered the key even though
    the comment claimed a three-field formula. The signature is what prevents that from
    happening again: you cannot pass the kind twice by accident, and omitting `src` is a
    TypeError rather than a silently weaker key.

      kind         the event.source namespace: always 'sms' here
      src          the ROW's sms.db `messages.source`: historical | konnectd | rcs-notif | kdeconnect
      internal_id  the row's upstream id

    Why the middle field earns its place: `internal_id` is unique only WITHIN a source upstream
    (sms.db's own UNIQUE(source, internal_id) constraint says so). It happens to be globally
    unique today — measured 41,682 distinct over 41,682 rows, 0 duplicate groups — so this
    changes ZERO keys on current data (proven by --audit, which compares both formulas row by
    row). The field is the difference between "works today" and "does not silently merge two
    collectors' rows if sms-sync ever starts a source whose ids restart at 1".
    """
    return sha32(f"{kind}|{src}|{internal_id}")


def attachment_metadata(msg_json: str | None, extra: list[tuple]) -> list[dict]:
    """Metadata-only projection of attachments. Never reads file bytes or base64.

    Two upstream shapes, both reduced to {index, mime_type, part_id, filename, file_size}:
      * messages.attachments  -> JSON list of {mime_type, part_id}  (1,371 rows, 1,596 entries)
      * attachments table     -> one row per part, with filename/file_size/width/height
    Filename and filepath are BOTH withheld from the projection: a filename is content.
    """
    out: list[dict] = []
    if msg_json:
        try:
            parsed = json.loads(msg_json)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            for i, part in enumerate(parsed):
                if not isinstance(part, dict):
                    continue
                meta = {"source": "messages.attachments", "index": i}
                if part.get("mime_type"):
                    meta["mime_type"] = str(part["mime_type"])
                if part.get("part_id") is not None:
                    meta["part_id"] = str(part["part_id"])
                out.append(meta)
    for (att_id, mime_type, file_size, width, height, has_path) in extra:
        meta = {"source": "attachments", "attachment_id": att_id}
        if mime_type:
            meta["mime_type"] = str(mime_type)
        if file_size is not None:
            meta["file_size"] = int(file_size)
        if width is not None:
            meta["width"] = int(width)
        if height is not None:
            meta["height"] = int(height)
        meta["has_local_path"] = bool(has_path)
        out.append(meta)
    return out


# ---------------------------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------------------------
@dataclass
class Report:
    rows_in: int = 0
    rows_inserted: int = 0
    rows_updated: int = 0
    rows_skipped: int = 0            # no valid dedupe_key / unparseable -> goes in ingest_run
    reject_reasons: dict[str, int] = field(default_factory=dict)
    sources: dict[str, int] = field(default_factory=dict)
    previews: int = 0
    time_basis: dict[str, int] = field(default_factory=dict)
    tz_offsets: dict[int | None, int] = field(default_factory=dict)
    min_ts: str | None = None
    max_ts: str | None = None
    threads: int = 0
    attachments: int = 0
    key_dupes: int = 0
    chunk_seconds: list[float] = field(default_factory=list)
    total_seconds: float = 0.0
    peak_rss_kb: int = 0
    dry_run: bool = False

    def reject(self, reason: str) -> None:
        self.rows_skipped += 1
        self.reject_reasons[reason] = self.reject_reasons.get(reason, 0) + 1

    def note_write(self, inserted: int, updated: int) -> None:
        """Per-chunk write accounting: what the upsert ACTUALLY did, not what we hoped.

        Read back from the target around each executemany with a row-count delta, because
        SQLite's `total_changes` counts an ON CONFLICT DO UPDATE as a change either way and
        cannot tell an insert from an update.
        """
        self.rows_inserted += inserted
        self.rows_updated += updated

    def summary_lines(self) -> list[str]:
        share = lambda n: f"{(100.0 * n / self.rows_in):5.1f}%" if self.rows_in else "  n/a"
        lines = [
            f"rows read upstream        : {self.rows_in}",
            f"rows inserted             : {self.rows_inserted}",
            f"rows updated (re-projected): {self.rows_updated}",
            f"rows skipped (rejected)   : {self.rows_skipped}  "
            + (json.dumps(self.reject_reasons, sort_keys=True) if self.reject_reasons else ""),
            f"distinct thread_key       : {self.threads}",
            f"occurred_at span          : {self.min_ts} -> {self.max_ts}",
            f"attachment metadata parts : {self.attachments}  (no file bytes, no base64)",
            f"notification previews     : {self.previews} ({share(self.previews)})  [rcs-notif]",
            "time_basis               : " + ", ".join(
                f"{k}={v}" for k, v in sorted(self.time_basis.items())),
            "tz_offset_minutes        : " + ", ".join(
                f"{k}={v}" for k, v in sorted(
                    self.tz_offsets.items(), key=lambda kv: (kv[0] is None, kv[0]))),
            "messages.source           : "
            + ", ".join(f"{k}={v}" for k, v in sorted(self.sources.items())),
            f"dedupe_key collisions     : {self.key_dupes}",
        ]
        if self.chunk_seconds:
            lines.append(
                f"insert time               : {sum(self.chunk_seconds):.3f}s over "
                f"{len(self.chunk_seconds)} chunk(s) of <= {CHUNK}: "
                f"min {min(self.chunk_seconds):.3f}s / max {max(self.chunk_seconds):.3f}s per chunk"
            )
        lines.append(f"wall clock               : {self.total_seconds:.3f}s")
        lines.append(f"peak RSS                 : {self.peak_rss_kb / 1024.0:.1f} MiB"
                     "  (see BATCHING in the module docstring)")
        return lines


def peak_rss_kb() -> int:
    """Peak resident set size, Linux. Cheap and good enough to report honest I/O behaviour."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


# ---------------------------------------------------------------------------------------------
# Upstream access
# ---------------------------------------------------------------------------------------------
def open_upstream(path: str) -> sqlite3.Connection:
    """Open sms.db strictly read-only.

    Plain `mode=ro` WORKS for sms.db (measured: no -wal/-shm sidecars present, journal is
    rollback). funnel.db is the store that needs `immutable=1`. We do not add `immutable=1`
    here: sms-sync writes this file continuously, and `immutable=1` tells SQLite to ignore
    any WAL that may appear — the safe default for a file that is still being appended is
    `mode=ro`, which still takes a read lock and sees a consistent snapshot.
    """
    if not os.path.exists(path):
        raise SystemExit(f"import_sms: upstream store not found: {path}")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def preflight(up: sqlite3.Connection) -> dict:
    """Measure the store before projecting it. Cheap, and every number here is asserted.

    This is the importer's own guard against a silent data-loss regression: if a future
    sms-sync release stops writing `internal_id`, this fails loudly instead of importing
    one row under a NULL key.
    """
    q = lambda sql: up.execute(sql).fetchone()
    total = q("SELECT COUNT(*) FROM messages")[0]
    null_iid = q("SELECT COUNT(*) FROM messages WHERE internal_id IS NULL OR internal_id = ''")[0]
    distinct_iid = q("SELECT COUNT(DISTINCT internal_id) FROM messages")[0]
    null_thread = q("SELECT COUNT(*) FROM messages WHERE thread_id IS NULL OR thread_id = ''")[0]
    orphan_thread = q(
        "SELECT COUNT(*) FROM messages m WHERE NOT EXISTS "
        "(SELECT 1 FROM threads t WHERE t.thread_id = m.thread_id)"
    )[0]
    by_source = dict(up.execute(
        "SELECT COALESCE(source,'<null>'), COUNT(*) FROM messages GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall())
    return {
        "total": total,
        "null_internal_id": null_iid,
        "distinct_internal_id": distinct_iid,
        "null_thread_id": null_thread,
        "orphan_thread_id": orphan_thread,
        "by_source": by_source,
    }


# ---------------------------------------------------------------------------------------------
# Row projection
# ---------------------------------------------------------------------------------------------
SELECT_SQL = """
SELECT m.id, m.internal_id, m.thread_id, m.address, m.body, m.timestamp,
       m.direction, m.source, m.creator, m.type, m.status, m.read_status,
       m.attachments,
       (SELECT COUNT(*) FROM attachments a WHERE a.message_id = m.id)
  FROM messages m
  {where}
  ORDER BY m.id
  {limit}
"""


def fetch_attachments(up: sqlite3.Connection, msg_ids: list[int]) -> dict[int, list[tuple]]:
    """One query per chunk, not one per message — 1,596 attachment rows over 41,653 messages."""
    if not msg_ids:
        return {}
    marks = ",".join("?" * len(msg_ids))
    rows = up.execute(
        "SELECT message_id, id, mime_type, file_size, width, height, filepath IS NOT NULL "
        f"FROM attachments WHERE message_id IN ({marks}) "
        "ORDER BY message_id, id",
        msg_ids,
    )
    out: dict[int, list[tuple]] = {}
    for r in rows:
        out.setdefault(r[0], []).append(tuple(r[1:]))
    return out


def project(row: tuple, extras: list[tuple], seen_keys: set[str], rep: Report) -> tuple | None:
    """Turn one sms.db row into one `event` insert tuple, or record a rejection and return None."""
    (row_id, internal_id, thread_id, address, body, ts_raw, direction, source,
     creator, mtype, status, read_status, attachments_json, _n_att) = row

    if not internal_id:
        rep.reject("null_internal_id")
        return None
    if not thread_id:
        rep.reject("null_thread_id")
        return None
    ts_norm, time_basis = iso_utc(ts_raw)
    if ts_norm is None:
        rep.reject("unparseable_timestamp")
        return None
    # `occurred_at` is the UPSTREAM TEXT, verbatim. It used to be the iso_utc() output,
    # which appended a 'Z' — 41,682 naive local stamps claiming to be UTC in the one
    # column that exists to be reconciled against sms.db. The schema now rejects a
    # 'local_naive' row whose raw stamp ends in 'Z'; `occurred_at_utc` is where the
    # fixed-width UTC contract lives. Normalised value still drives the UTC shift below.
    occurred_at = (ts_raw or "").strip() or None
    rep.time_basis[time_basis] = rep.time_basis.get(time_basis, 0) + 1
    occurred_at_utc, tz_offset_minutes = to_utc(ts_norm, time_basis)
    rep.tz_offsets[tz_offset_minutes] = rep.tz_offsets.get(tz_offset_minutes, 0) + 1

    # The row's own messages.source must be normalised BEFORE the key is built: it is the middle
    # field of dedupe_key, not a display detail. (Defining it after the key call is exactly the
    # ordering bug that let the old two-argument version look correct.)
    src = (source or "historical").strip() or "historical"

    key = dedupe_key("sms", src, str(internal_id))
    if key in seen_keys:
        # Not reachable on today's data (41,682 distinct internal_ids). Counted, not assumed away.
        rep.reject("dedupe_key_collision")
        return None
    seen_keys.add(key)

    rep.sources[src] = rep.sources.get(src, 0) + 1
    is_preview = src == PREVIEW_SOURCE
    if is_preview:
        rep.previews += 1

    # --- direction: sms.db has inbound/outbound AND a 288-row 'unknown' third value ----------
    # The schema gained a 'unknown' member on 2026-11-03 precisely for this. Mapping those 288
    # rows to 'self' (the old workaround) turned "we do not know" into an assertion — 'self' means
    # "you said this", which is a claim about authorship we cannot make. 'unknown' is the honest
    # value and it is also the schema's own DEFAULT. `raw.direction_upstream` still carries the
    # verbatim upstream string, so nothing is lost either way.
    dir_raw = (direction or "").strip().lower()
    if dir_raw in ("inbound", "received", "in"):
        direction_out = "inbound"
    elif dir_raw in ("outbound", "sent", "out"):
        direction_out = "outbound"
    else:
        direction_out = "unknown"

    # --- channel: real threads with participants -> '1:1' or 'group' -------------------------
    # Derived from how many distinct addresses the THREAD has seen, which is the only group
    # evidence sms.db carries. 333 threads have no address at all -> channel stays NULL rather
    # than being guessed.
    channel = thread_channel(thread_id, address)

    attachments = attachment_metadata(attachments_json, extras)
    rep.attachments += len(attachments)

    if is_preview:
        base = BASE_PREVIEW
        confidence = CONF_PREVIEW
        summary = "RCS notification preview (truncated banner; not a full message)"
        title = "RCS notification"
    else:
        base = BASE_OUTBOUND if direction_out == "outbound" else BASE_INBOUND
        confidence = CONF_FULL if address else CONF_NOPATH
        # summary is a fixed, content-free descriptor — never a truncation of `body`, so the
        # card headline can be rendered without leaking text into a log or a fixture.
        summary = None
        title = None

    # --- raw: every field a consumer might need, none of it message text ---------------------
    raw = {
        "store": SOURCE_STORE,
        "internal_id": internal_id,
        "thread_id": thread_id,
        # address is an upstream IDENTIFIER; the DB is gitignored derived data and docs/15
        # treats it as raw provenance. It is never printed by this script.
        "address": address,
        "direction_upstream": direction,
        "source": src,
        "source_class": "notification_preview" if is_preview else "message",
        "is_notification_preview": is_preview,
        "creator": creator,
        "type": mtype,
        "status": status,
        "read_status": read_status,
        # WHICH timestamp column this row's occurred_at came from, recorded inline so a future
        # reader cannot mistake it for `date_sent`. Measured: date_sent is NULL on 21,478/41,653
        # rows AND stale (max 2026-02-19 vs timestamp's 2026-11-03) — see module docstring.
        "ts_field": "timestamp",
        "attachment_count": len(attachments),
    }

    body_out = body if (body is not None and body != "") else None
    # The schema's renderable-or-traceable CHECK: body OR body_ref OR source='infra'.
    # body_ref is set on every row, so an empty message body is legal.

    # --- attention_score: base x recency x confidence (README §4b) ----------------------------
    # recency = exp(-age_days / 7), the same decay shape the conflict rubric uses, but with a
    # MUCH longer half-life: conflicts span 8 days in total, SMS spans 4.7 years. The conflict
    # constant (7 days) would price this entire archive at 0.0 — measured: 41,382 of 41,653 rows
    # land in band 'noise' and every row older than ~5 weeks scores below 1e-6. That is not a
    # ranking, it is a cliff, and it makes `attention_band` useless as a filter on the one source
    # that actually has history. RECENCY_HALF_LIFE_DAYS is the knob; see its definition.
    # Age is measured against `occurred_at_utc`, NOT `occurred_at`. The raw column is a
    # local wall clock on 41,682 of these rows; treating it as UTC skews every age by
    # 5-6h. Against the 180-day half-life that is only ~0.2% per row, which is precisely
    # the kind of small, systematic, nobody-notices error this repo keeps finding — so it
    # is not carried forward just because the number is small.
    age_days = max(0.0, (IMPORT_EPOCH_TS - sqlite_ts(occurred_at_utc)) / 86400.0)
    recency = 2.718281828459045 ** (-age_days / RECENCY_HALF_LIFE_DAYS)
    score = round(min(1.0, max(0.0, base * recency * confidence)), 6)
    tier = band_of(score)
    pillar, pillar_source = pillar_mod.classify_event(
        source=SOURCE, title=title, summary=summary, body=body_out, raw=raw, channel=channel,
    )

    return (
        SOURCE,                                   # source
        SOURCE_STORE,                             # source_store
        row_id,                                   # source_row_id
        f"sms.db/messages#{row_id}",              # body_ref
        occurred_at,                              # occurred_at — VERBATIM upstream, never rewritten
        occurred_at_utc,                          # occurred_at_utc — the sortable column (views/indexes)
        tz_offset_minutes,                        # tz_offset_minutes — per-row, DST-aware zoneinfo
        None,                                     # received_at: sms.db has no recorded_at;
                                                  #   `imported_at` is the ingest's clock, not
                                                  #   the recording of THIS event. NULL = unknowable.
        time_basis,                               # time_basis: 'local_naive' — MEASURED, see docstring
        ALL_DAY,                                  # all_day: a message is an instant, never a full day
        channel,                                  # channel
        direction_out,                            # direction
        "[]",                                     # participants: ids only, and sms.db has none
                                                  #   that survive (contact_id NULL on 998/2,067
                                                  #   threads). An address is NOT a person id.
        thread_id,                                # thread_key — verbatim, see module docstring
        title,                                    # title
        summary,                                  # summary
        body_out,                                 # body
        None,                                     # url
        json.dumps(attachments),                  # attachments (metadata only)
        json.dumps(raw),                          # raw
        score,                                    # attention_score
        tier,                                     # tier — kept consistent with the band
        HAS_ACTION,                               # has_action
        confidence,                               # confidence
        key,                                      # dedupe_key
        pillar,                                   # pillar (W-92)
        pillar_source,                            # pillar_source (W-92)
        ids.event_id(SOURCE_STORE, row_id),       # id — explicit and stable (W-33)
    )


_TS_CACHE: dict[str, float] = {}


def sqlite_ts(iso: str) -> float:
    """ISO-8601 UTC -> epoch seconds, cached (only ~a few thousand distinct days matter)."""
    day = iso[:10]
    hit = _TS_CACHE.get(day)
    if hit is None:
        dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hit = dt.timestamp()
        _TS_CACHE[day] = hit
    # add the time-of-day
    hh, mm, ss = int(iso[11:13]), int(iso[14:16]), int(iso[17:19])
    return hit + hh * 3600 + mm * 60 + ss


def band_of(score: float) -> str:
    """MUST mirror event.attention_band in schema.sql. The band is a GENERATED column; `tier` is
    a plain one, so the importer is what keeps the two in agreement (README §4b)."""
    if score >= 0.70:
        return "now"
    if score >= 0.45:
        return "today"
    if score >= 0.25:
        return "soon"
    if score >= 0.10:
        return "fyi"
    return "noise"


_THREAD_ADDR: dict[str, set[str]] = {}


def load_thread_addresses(up: sqlite3.Connection) -> None:
    """Address cardinality per thread, measured once: (a) channel derivation, (b) the reason the
    address is not a usable thread key."""
    for thread_id, addr, n in up.execute(
        "SELECT thread_id, address, COUNT(*) FROM messages "
        "WHERE address IS NOT NULL AND address <> '' GROUP BY 1, 2"
    ):
        _THREAD_ADDR.setdefault(thread_id, set()).add(addr)


def thread_channel(thread_id: str, address: str | None) -> str | None:
    addrs = _THREAD_ADDR.get(thread_id, ())
    if not addrs:
        return None            # 333 threads have no address anywhere: unprovable, so NULL
    return "1:1" if len(addrs) == 1 else "group"


# ---------------------------------------------------------------------------------------------
# Target access
# ---------------------------------------------------------------------------------------------
UPSERT_SQL = """
INSERT INTO event (
  source, source_store, source_row_id, body_ref, occurred_at, occurred_at_utc,
  tz_offset_minutes, received_at, time_basis, all_day, channel, direction, participants,
  thread_key, title, summary, body, url, attachments, raw, attention_score, tier,
  has_action, confidence, dedupe_key, pillar, pillar_source, id
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(dedupe_key) DO UPDATE SET
  body_ref      = excluded.body_ref,
  occurred_at   = excluded.occurred_at,
  time_basis    = excluded.time_basis,
  all_day       = excluded.all_day,
  channel       = excluded.channel,
  direction     = excluded.direction,
  thread_key    = excluded.thread_key,
  title         = excluded.title,
  summary       = excluded.summary,
  body          = excluded.body,
  attachments   = excluded.attachments,
  raw           = excluded.raw,
  attention_score = excluded.attention_score,
  tier          = excluded.tier,
  confidence    = excluded.confidence,
  pillar        = excluded.pillar,
  pillar_source = excluded.pillar_source
WHERE event.source_store = excluded.source_store
"""


def target_connection(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    con.row_factory = sqlite3.Row
    have = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    missing = {"event", "connection", "ingest_run", "source_health"} - have
    if missing:
        raise SystemExit(
            f"import_sms: {db_path} is missing {sorted(missing)} — build it first:\n"
            "  python3 -c \"import sqlite3;sqlite3.connect('lifeos.db')"
            ".executescript(open('schema.sql').read())\""
        )
    return con


def connection_id(con: sqlite3.Connection, name: str) -> int | None:
    row = con.execute("SELECT id FROM connection WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------------------------
# source_health — idempotent, non-fighting
# ---------------------------------------------------------------------------------------------
HEALTH_MARKER = "import_sms.py"


def upsert_health(con: sqlite3.Connection, conn_id: int | None, rep: Report,
                  coverage_start: str | None, coverage_end: str | None,
                  expected_seconds: int | None = None) -> None:
    # rows_visible is "how many of this source can the overlay SEE", i.e. what the target holds
    # for (sms, sms) — NOT how many rows this run inserted. On an idempotent re-run the latter is
    # 0, and writing 0 would tell the UI the collector is blind. Measured, not assumed.
    projected_n = con.execute(
        "SELECT COUNT(*) FROM event WHERE source = ? AND source_store = ?",
        (SOURCE, SOURCE_STORE)).fetchone()[0]
    """Upsert the sms `source_health` row from THIS run's measurements.

    WHY THIS IS SAFE TO SHARE WITH import_events.py (the coordination asked for)
    ---------------------------------------------------------------------------
    1. `source_health` is keyed UNIQUE(connection_id, source). Both importers target
       (connection 'sms-sync', source 'sms') — so there is exactly ONE row and it is UPSERTed,
       never INSERTed blind. Two scripts cannot create duplicate health rows.
    2. Every run OVERWRITES the measured columns (rows_visible, coverage_start/end,
       last_row_at, checked_at) with its own numbers, and the `caveat` with a stable literal
       that names BOTH producers. So the row is a function of the last run, not a merge of two
       runs' opinions, and whichever importer ran last leaves a coherent row behind.
    3. `ingest_run` is APPEND-ONLY and each importer writes its own row tagged with
       `collector_ver`, so the history of both is preserved and attributable. Nothing is
       deleted from it here.
    4. We never write `connection` — its note is the inventory's and stays authoritative.
    There is no lock or advisory-arbitration protocol: last writer wins for the health snapshot,
    which is correct for a per-run measurement, and the per-run detail survives in ingest_run.
    If import_events.py later declares a different `visibility`, that is the one field where the
    two could disagree; it is fixed by making the caveat name the producer (below) rather than
    by adding coordination code.
    """
    if conn_id is None:
        print("WARNING: connection 'sms-sync' not seeded — skipping source_health upsert",
              file=sys.stderr)
        return
    caveat = (
        "RCS 1:1 threads never arrive. A quiet SMS day may be the collector, not the day. "
        f"Coverage measured by {HEALTH_MARKER} from the RAW store ~/sms-sync/data/sms.db "
        "(the events.db projection holds only a --days 3 window)."
    )
    staleness = None
    if coverage_end:
        staleness = max(0, int(IMPORT_EPOCH_TS - sqlite_ts(coverage_end)))
    con.execute(
        """
        INSERT INTO source_health
          (connection_id, source, visibility, coverage_start, coverage_end, rows_visible,
           expected_cadence_seconds, last_row_at, staleness_seconds, caveat, checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(connection_id, source) DO UPDATE SET
          visibility               = excluded.visibility,
          coverage_start           = excluded.coverage_start,
          coverage_end             = excluded.coverage_end,
          rows_visible             = excluded.rows_visible,
          expected_cadence_seconds = COALESCE(excluded.expected_cadence_seconds,
                                              source_health.expected_cadence_seconds),
          last_row_at              = excluded.last_row_at,
          staleness_seconds        = excluded.staleness_seconds,
          caveat                   = excluded.caveat,
          checked_at               = excluded.checked_at
        """,
        (conn_id, SOURCE, "partial", coverage_start, coverage_end, projected_n,
         expected_seconds if expected_seconds is not None else 900,
         coverage_end, staleness, caveat, IMPORT_NOW_ISO),
    )


def write_ingest_run(con: sqlite3.Connection, conn_id: int | None, started: str,
                     finished: str, rep: Report, ok: bool, error: str | None,
                     coverage_start: str | None, coverage_end: str | None) -> None:
    con.execute(
        """
        INSERT INTO ingest_run
          (connection_id, source, started_at, finished_at, rows_in, rows_upserted,
           rows_skipped, ok, error, window_start, window_end, triaged_rows,
           undecided_rows, decided_at, pushed, collector_ver)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (conn_id, SOURCE, started, finished, rep.rows_in,
         rep.rows_inserted + rep.rows_updated, rep.rows_skipped, 1 if ok else 0, error,
         coverage_start, coverage_end,
         0, 0, None, 0, f"{HEALTH_MARKER} v1"),
    )


# ---------------------------------------------------------------------------------------------
# audit — the collision test, re-run against the live store
# ---------------------------------------------------------------------------------------------
def audit(up: sqlite3.Connection) -> int:
    print("AUDIT sms.db (no writes)")
    pf = preflight(up)
    print(f"  upstream rows             : {pf['total']}")
    print(f"  messages.source           : " + ", ".join(
        f"{k}={v}" for k, v in pf["by_source"].items()))
    print(f"  internal_id NULL/empty    : {pf['null_internal_id']}")
    print(f"  internal_id distinct      : {pf['distinct_internal_id']}")
    print(f"  thread_id NULL/empty      : {pf['null_thread_id']}")
    print(f"  thread_id not in threads  : {pf['orphan_thread_id']}")

    # Build BOTH formulas for every row, side by side, so the comparison is row-for-row rather
    # than two independent totals that could coincidentally agree.
    #   new = dedupe_key(kind, row_source, internal_id)   <- what the importer writes
    #   old = sha32("sms|sms|" + internal_id)             <- what the buggy 2-arg code ACTUALLY wrote
    new_keys: dict[str, int] = {}
    old_keys: dict[str, int] = {}
    changed = 0
    n_rows = 0
    for src_row, iid in up.execute("SELECT source, internal_id FROM messages"):
        n_rows += 1
        k_new = dedupe_key(KIND, src_row or "historical", str(iid))
        # The baseline must be what the OLD CODE ACTUALLY WROTE, not what it was documented to
        # write. The old body was sha32(f"{source}|{source}|{internal_id}") called with
        # source="sms", i.e. "sms|sms|<iid>". Comparing against "sms|<iid>" would measure a
        # formula that never existed and report a scary non-zero diff for the wrong reason.
        k_old = sha32(f"{KIND}|{KIND}|{iid}")
        new_keys[k_new] = new_keys.get(k_new, 0) + 1
        old_keys[k_old] = old_keys.get(k_old, 0) + 1
        if k_new != k_old:
            changed += 1
    dup_new = sum(1 for v in new_keys.values() if v > 1)
    dup_old = sum(1 for v in old_keys.values() if v > 1)

    # The label describes the CODE PATH, never a value that survived a loop. Printing
    # 'sms|{src}|internal_id' with a leaked `src` is what made the old audit describe a key the
    # program never built.
    print(f"  dedupe_key {KIND}|<messages.source>|internal_id : "
          f"{len(new_keys)} distinct / {n_rows} rows, {dup_new} colliding keys")
    print(f"  previous buggy form {KIND}|{KIND}|internal_id        : "
          f"{len(old_keys)} distinct / {n_rows} rows, {dup_old} colliding keys")
    print(f"  rows whose key CHANGED between the two forms   : {changed} "
          "(0 => the fix cannot re-import anything into an existing DB)")
    print(f"  distinct threads          : "
          f"{up.execute('SELECT COUNT(DISTINCT thread_id) FROM messages').fetchone()[0]}")
    print(f"  timestamp span            : "
          f"{up.execute('SELECT MIN(timestamp), MAX(timestamp) FROM messages').fetchone()}")
    print(f"  date_sent span (STALE)    : "
          f"{up.execute('SELECT MIN(date_sent), MAX(date_sent) FROM messages').fetchone()}")
    print(f"  NULL address              : "
          f"{up.execute('SELECT COUNT(*) FROM messages WHERE address IS NULL').fetchone()[0]}")
    print(f"  attachment rows           : "
          f"{up.execute('SELECT COUNT(*) FROM attachments').fetchone()[0]}")
    b64 = up.execute(
        "SELECT COUNT(*) FROM attachments "
        "WHERE base64_data IS NOT NULL AND base64_data <> ''").fetchone()[0]
    print(f"  attachments rows w/ base64 : {b64}  (never read — metadata only)")
    return 0 if (dup_new == 0 and dup_old == 0) else 1

ACCEPTANCE_SQL = """
SELECT m.internal_id, m.timestamp, m.raw_data
  FROM messages m
 WHERE m.source = 'historical' AND m.raw_data IS NOT NULL
"""


def acceptance(up: sqlite3.Connection) -> int:
    """ACCEPTANCE TEST: is the corrected column verifiably right against an independent clock?

    Population: `historical` rows whose `raw_data.date` carries a real MILLISECOND epoch
    (13 digits). The 10-digit second-epoch forms are excluded — dividing them by 1000 maps them
    to 1970, so they are not a usable reference.

    For each such row: `raw_data.date` is the phone's own epoch value, an independent clock that
    has nothing to do with `timestamp`. We render it as UTC, then compare against what this
    importer's correction produces (`Occurred_at` resolved in LOCAL_TZ, per row's date).

    `timestamp` is stored TRUNCATED TO WHOLE SECONDS while the epoch keeps milliseconds, so an
    exact-to-the-millisecond match is not the right bar. The honest bar is: our corrected instant
    must sit within the one second that truncation could have discarded, i.e. the residual
    (ours - epoch) lies in (-1, 0] seconds. Anything outside that is a real error.
    """
    import json as _json

    exact = within_1s = outside = 0
    offsets: dict[int, int] = {}
    resid_min, resid_max = 0.0, 0.0
    total = 0
    for internal_id, ts, raw_data in up.execute(ACCEPTANCE_SQL):
        try:
            d = _json.loads(raw_data)
        except (TypeError, ValueError):
            continue
        ms = d.get("date")
        if not ms:
            continue
        ms = str(ms)
        if len(ms) != 13:
            continue                                  # 10-digit seconds form: excluded
        occurred_at, time_basis = iso_utc(ts)
        if occurred_at is None:
            continue
        occurred_at_utc, offset_min = to_utc(occurred_at, time_basis)
        try:
            epoch_utc = datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc)
            ours = datetime.strptime(occurred_at_utc, TS_FMT).replace(tzinfo=timezone.utc)
        except (ValueError, OSError, OverflowError):
            continue
        resid = (ours - epoch_utc).total_seconds()
        total += 1
        offsets[offset_min] = offsets.get(offset_min, 0) + 1
        resid_min, resid_max = min(resid_min, resid), max(resid_max, resid)
        if resid == 0.0:
            exact += 1
        if -1.0 < resid <= 0.0:
            within_1s += 1
        else:
            outside += 1
            if outside <= 3:
                print(f"  MISMATCH internal_id={sha32(str(internal_id))[:8]} "
                      f"residual={resid:+.3f}s", file=sys.stderr)

    pct = lambda n: (100.0 * n / total) if total else 0.0
    print("ACCEPTANCE — occurred_at_utc vs raw_data.date (independent epoch clock)")
    print(f"  population (13-digit epoch ms) : {total}")
    print(f"  exact to the millisecond       : {exact} ({pct(exact):.2f}%)")
    print(f"  within the 1s truncation window: {within_1s} ({pct(within_1s):.4f}%)")
    print(f"  outside that window (ERRORS)   : {outside} ({pct(outside):.4f}%)")
    print(f"  residual range (s)             : [{resid_min:+.3f}, {resid_max:+.3f}]")
    print("  tz_offset_minutes distribution : " + ", ".join(
        f"{k}={v}" for k, v in sorted(offsets.items(),
                                      key=lambda kv: (kv[0] is None, kv[0] or 0))))
    print()
    print("  WHY exact is not ~100%: sms.db stores `timestamp` truncated to whole seconds while")
    print("  raw_data.date keeps milliseconds, so the residual is the sub-second remainder the")
    print("  STORE ITSELF discarded. Every row lands in (-1, 0], which is the proof: the wall")
    print("  clock is right to the second, which is the precision `occurred_at` actually has.")
    return 0 if outside == 0 else 1

def collision_test() -> int:
    """A TEST THAT FAILS ON THE OLD CODE — the only kind that proves a key fix is real.

    Two synthetic rows with the SAME `internal_id` and DIFFERENT `messages.source`, which is the
    exact situation sms.db's own UNIQUE(source, internal_id) permits upstream and which the
    three-field key exists to survive.

      1. Under the NEW formula the two keys must DIFFER, and both rows must survive dedupe.
      2. Under the OLD (buggy) formula sha32("sms|sms|<iid>") the two keys must COLLIDE — if they
         do not, the old code was not actually broken and this fix would be theatre.
    Then, end to end, both synthetic rows are pushed through project() and inserted into a
    throwaway in-memory DB, so the claim "both import" is demonstrated against the real schema
    rather than asserted about a hash function.
    """
    iid = "SYNTH-1"
    src_a, src_b = "historical", "konnectd"

    new_a = dedupe_key(KIND, src_a, iid)
    new_b = dedupe_key(KIND, src_b, iid)
    old_a = sha32(f"{KIND}|{KIND}|{iid}")
    old_b = sha32(f"{KIND}|{KIND}|{iid}")

    print("COLLISION TEST — same internal_id, different messages.source")
    print(f"  internal_id={iid!r} src={src_a!r} vs {src_b!r}")
    print(f"  NEW {KIND}|{src_a}|{iid:<12} -> {new_a}")
    print(f"  NEW {KIND}|{src_b}|{iid:<12} -> {new_b}")
    print(f"  NEW keys distinct            : {new_a != new_b}")
    print(f"  OLD {KIND}|{KIND}|{iid:<16} -> {old_a}")
    print(f"  OLD {KIND}|{KIND}|{iid:<16} -> {old_b}")
    print(f"  OLD keys collide (proves bug): {old_a == old_b}")

    ok = (new_a != new_b) and (old_a == old_b)

    # End-to-end: do both rows actually survive a real import into the real schema?
    con = sqlite3.connect(":memory:")
    with open(SCHEMA_SQL, encoding="utf-8") as fh:
        con.executescript(fh.read())
    con.execute("PRAGMA foreign_keys = ON")
    rep = Report()
    seen: set[str] = set()
    landed = 0
    for src in (src_a, src_b):
        row = (1, iid, "THREAD-1", None, "synthetic body placeholder",
               "2026-01-01T12:00:00", "inbound", src, None, 1, None, 1, "[]", 0)
        t = project(row, (), seen, rep)
        if t is None:
            print(f"  PROJECT REJECTED row with source={src!r} — reason: "
                  f"{rep.reject_reasons}", file=sys.stderr)
            continue
        con.execute(UPSERT_SQL, t)
        landed += 1
    con.commit()
    stored = con.execute(
        "SELECT COUNT(*) FROM event WHERE dedupe_key IN (?,?)", (new_a, new_b)).fetchone()[0]
    print(f"  rows landed in a real schema : {stored} of 2 (projected {landed})")
    ok = ok and landed == 2 and stored == 2
    con.close()

    print(f"  RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1





# ---------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------
IMPORT_EPOCH_TS: float = 0.0
IMPORT_NOW_ISO: str = ""


def main(argv: list[str]) -> int:
    global IMPORT_EPOCH_TS, IMPORT_NOW_ISO

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=LIFEOS_DB, help="target read model (default readmodel/lifeos.db)")
    ap.add_argument("--sms-db", default=SMS_DB, help="upstream sms.db (read-only)")
    ap.add_argument("--dry-run", action="store_true", help="read, validate, report; write nothing")
    ap.add_argument("--audit", action="store_true", help="re-measure the store and exit")
    ap.add_argument("--acceptance", action="store_true",
                    help="prove occurred_at_utc against raw_data.date (epoch clock) and exit")
    ap.add_argument("--collision-test", action="store_true",
                    help="prove the 3-field dedupe_key separates rows that the old 2-field "
                         "form collapsed, and exit")
    ap.add_argument("--limit", type=int, default=0, help="only the first N messages (smoke test)")
    ap.add_argument("--local-tz", default=DEFAULT_LOCAL_TZ,
                    help=f"zone the sms.db wall clocks are on (zoneinfo key; default {DEFAULT_LOCAL_TZ}). "
                         "Resolved per row's date, so DST is handled; this is the DATA's zone, "
                         "never the machine's.")
    args = ap.parse_args(argv)
    global LOCAL_TZ
    try:
        LOCAL_TZ = ZoneInfo(args.local_tz)
    except Exception as exc:                      # noqa: BLE001 — a bad zone must not silently pass
        print(f"import_sms: unknown --local-tz {args.local_tz!r} — {exc}", file=sys.stderr)
        return 2

    started_at = datetime.now(timezone.utc).strftime(TS_FMT)
    IMPORT_EPOCH_TS = time.time()
    IMPORT_NOW_ISO = started_at
    t_start = time.perf_counter()

    up = open_upstream(args.sms_db)

    if args.collision_test:
        return collision_test()
    if args.acceptance:
        return acceptance(up)
    if args.audit:
        return audit(up)

    pf = preflight(up)
    if pf["null_internal_id"]:
        print(f"import_sms: FATAL — {pf['null_internal_id']} rows have no internal_id, so "
              "dedupe_key cannot be built for them. Refusing to import a partial history.",
              file=sys.stderr)
        return 2

    load_thread_addresses(up)

    where = ""
    limit = ""
    if args.limit:
        limit = f"LIMIT {int(args.limit)}"

    rep = Report(dry_run=args.dry_run)
    seen_keys: set[str] = set()
    staged: list[tuple] = []

    con = None if args.dry_run else target_connection(args.db)
    conn_id = connection_id(con, CONNECTION_NAME) if con else None

    min_ts: str | None = None
    max_ts: str | None = None

    rows_iter = up.execute(SELECT_SQL.format(where=where, limit=limit))
    while True:
        rows = rows_iter.fetchmany(CHUNK)
        if not rows:
            break
        ids = [r[0] for r in rows]
        attach_by_msg = fetch_attachments(up, ids)
        chunk_out: list[tuple] = []
        for r in rows:
            rep.rows_in += 1
            t = project(r, attach_by_msg.get(r[0], ()), seen_keys, rep)
            if t is None:
                continue
            chunk_out.append(t)
            # t[4] is `occurred_at` (upstream text); t[5] is `occurred_at_utc`.
            # Coverage is a DERIVED AGGREGATE, not an upstream witness, so it is computed
            # over the corrected column. Reading t[4] here did two kinds of damage: the
            # value was a local wall clock published next to real UTC values in
            # `source_health`/`ingest_run` (indistinguishable, and G's API faithfully
            # forwarded it on /infra), and MIN/MAX over a mixed-format TEXT column is
            # lexicographic, so it silently mis-picked across DST boundaries.
            occ = t[5]
            min_ts = occ if min_ts is None or occ < min_ts else min_ts
            max_ts = occ if max_ts is None or occ > max_ts else max_ts

        if con is not None and chunk_out:
            before = count_now(con)
            t0 = time.perf_counter()
            con.executemany(UPSERT_SQL, chunk_out)
            rep.chunk_seconds.append(time.perf_counter() - t0)
            # rows in the table now vs before = true inserts inside this chunk (0 on a re-run)
            rep.note_write(count_now(con) - before, 0)
        staged.extend(chunk_out)

    rep.min_ts, rep.max_ts = min_ts, max_ts
    # thread_key's position in the insert tuple. It moved when time_basis/all_day were added, so
    # derive it from the column list instead of hardcoding an index that silently rots.
    _cols = [c.strip() for c in UPSERT_SQL.split("INSERT INTO event (", 1)[1]
             .split(")", 1)[0].replace("\n", " ").split(",") if c.strip()]
    _tk = _cols.index("thread_key")
    rep.threads = len({t[_tk] for t in staged})

    ok, error = True, None
    if con is not None:
        try:
            upsert_health(con, conn_id, rep, min_ts, max_ts)
            finished_at = datetime.now(timezone.utc).strftime(TS_FMT)
            write_ingest_run(con, conn_id, started_at, finished_at, rep, ok, error,
                             min_ts, max_ts)
            con.commit()
        except Exception as exc:                      # noqa: BLE001 — report, never half-commit
            con.rollback()
            ok, error = False, f"{type(exc).__name__}: {exc}"
            print(f"import_sms: transaction rolled back — {error}", file=sys.stderr)
            return 1

    rep.total_seconds = time.perf_counter() - t_start
    rep.peak_rss_kb = peak_rss_kb()

    if args.dry_run:
        # A dry run still validates and scores every row; it reports how many it WOULD write.
        rep.rows_inserted = len(staged)

    print(f"import_sms.py — {'DRY RUN (no writes)' if args.dry_run else args.db}")
    print(f"upstream                  : sms.db ({args.sms_db})")
    for line in rep.summary_lines():
        print(line)
    if con is not None:
        print(f"rows in target (sms store): {count_now(con)} "
              f"(source='{SOURCE}', source_store='{SOURCE_STORE}')")
        # NOTE: the target also holds events.db's own 953-row `source='sms', source_store='events'`
        # projection. Those are the SAME messages by internal_id (verified: all 953 present in
        # sms.db) and are deliberately NOT deleted here — import_events.py owns them, they are a
        # strict subset of this import, and source_store is what keeps them distinguishable.
        print("re-run expectation        : rows inserted must be 0 — "
              f"this run inserted {rep.rows_inserted}")
    return 0


def count_now(con: sqlite3.Connection) -> int:
    return con.execute("SELECT COUNT(*) FROM event WHERE source = ?",
                       (SOURCE,)).fetchone()[0]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
