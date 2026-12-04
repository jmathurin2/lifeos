-- =============================================================================
-- lifeos read model — SQLite edition
-- =============================================================================
-- One wide `event` table is the only thing the overlay reads (plus small
-- dimension/telemetry tables). Nothing here writes upstream: the importers open
-- ~/eventlog/events.db, ~/sms-sync/data/sms.db and
-- ~/notification-funnel/data/funnel.db READ-ONLY and project rows INTO this file.
--
-- Target engine: SQLite >= 3.37 (STRICT tables) and >= 3.31 (generated columns).
-- Verified on this box against 3.45.1. Create with:
--     python3 -c "import sqlite3;sqlite3.connect('lifeos.db').executescript(open('schema.sql').read())"
-- (python3's sqlite3.execute() takes ONE statement per call — always use
-- executescript for this file.)
--
-- The script DROPs before it CREATEs, so re-running it rebuilds the read model
-- from scratch. That is safe by construction: lifeos.db is derived data and is
-- never authoritative — the upstream stores are the evidence chain.
--
-- =============================================================================
-- POSTGRES PORT — every SQLite-ism in this file, and its Postgres equivalent
-- =============================================================================
-- The DDL is written so translation is mechanical. Read this table before
-- touching anything; if you add a construct not listed here, add it here too.
--
--  SQLite construct                       | Postgres equivalent
--  ---------------------------------------|-------------------------------------
--  INTEGER PRIMARY KEY                    | bigint GENERATED ALWAYS AS IDENTITY
--    (rowid alias, autoincrementing)      |   PRIMARY KEY   (or bigserial for a
--                                         |   drop-in as-written translation)
--    event.id is written EXPLICITLY (W-33) | BY DEFAULT, not ALWAYS (or INSERT ...
--    as BASE[source_store]+source_row_id   |   OVERRIDING SYSTEM VALUE); the id CHECK
--    (see the id CHECK on `event`)         |   below is a plain CASE and ports as is
--  INTEGER / REAL / TEXT / BLOB           | int|bigint / double precision /
--                                         |   text / bytea
--  TEXT 'YYYY-MM-DDTHH:MM:SSZ'            | timestamptz, stored UTC with an
--    ISO-8601 UTC, fixed width, so        |   explicit offset. Do NOT rely on the
--    string compare == chronological      |   session TimeZone; importers must send
--    compare (we rely on this a lot)      |   tz-aware values.
--  TEXT holding JSON                      | jsonb (the JSON1 calls below map 1:1)
--  json_valid(x)                          | CHECK (jsonb_typeof(x) = 'array')
--  json_extract(x,'$.k') / x -> '$.k'     | x -> 'k'  (jsonb) / x ->> 'k' (text)
--  json_extract(x,'$[0]')                 | x -> 0
--  json_each(x) (table-valued)            | jsonb_array_elements_text(x) used in
--                                         |   LATERAL / FROM — see the note under
--                                         |   v_crossref, which is the only place
--                                         |   it matters
--  STRICT tables                          | nothing — PG columns are already
--                                         |   strictly typed; DROP the keyword
--  GENERATED ALWAYS AS (expr) VIRTUAL     | GENERATED ALWAYS AS (expr) STORED
--    (we use VIRTUAL for attention_band,  |   (PG has no VIRTUAL form; brief.word_count
--     no generated column for word_count)|    is WRITTEN here — see its comment for why)
--  DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')) | DEFAULT now()
--  strftime('%Y-%m-%dT%H:%M:%SZ', ts, '-3 days') | ts - interval '3 days'
--  julianday(a) - julianday(b)            | EXTRACT(EPOCH FROM (a - b))
--  PRAGMA foreign_keys = ON               | nothing — FK enforced by default
--  PRAGMA journal_mode = WAL              | nothing — MVCC
--  DROP VIEW / DROP TABLE IF EXISTS       | identical (add CASCADE for FKs)
--  partial index WHERE ...                | identical
--  UNION ALL view with NULL-typed columns | add an explicit ::integer / ::text
--                                         |   cast on the NULL placeholders in the
--                                         |   first arm, or PG infers "text"
--  "attention_score computed by the       | same discipline: computed by the
--   importer at insert, never at query"   |   importer; optionally a BEFORE
--                                         |   INSERT/UPDATE TRIGGER in PG
--
-- What we deliberately do NOT use, because it ports badly: SQLite type
-- coercion, AUTOINCREMENT, COLLATE NOCASE, rowid, and `||` on non-text.
-- What we DO lean on because it ports cleanly: CHECK, UNIQUE, FOREIGN KEY,
-- NOT NULL, partial indexes, self-joins, correlated subqueries, CTEs.
--
-- One known divergence: SQLite cannot index inside a JSON document, so the
-- crossref participant match is an in-memory array compare (fine at ~3k rows).
-- Postgres replaces event_crossref_idx with a GIN index on participants.
--
-- =============================================================================
-- STRICT TABLES — which ones, and why the rest are not
-- =============================================================================
-- STRICT is on for every table whose columns are all INTEGER/REAL/TEXT:
--   connection, person, conflict, brief_topic, listen_history, debrief,
--   source_health, ingest_run.
--
-- NOT STRICT: `event` and `brief`. Both carry GENERATED columns, and SQLite
-- derives a generated column's type from its expression rather than from the
-- declared type — so a CASE expression that yields text where REAL was declared
-- is exactly where the strict type check becomes version-dependent. `event` is
-- also the table most likely to be re-shaped during the first import
-- experiments and the one table where a landed row must never be rejected
-- mid-import. We lose runtime coercion; we keep every column explicitly typed,
-- every closed set a CHECK, and every JSON column guarded by json_valid().
-- =============================================================================


PRAGMA foreign_keys = ON;

-- -----------------------------------------------------------------------------
-- Drop order: views first, then children, then parents (FK dependency order).
-- -----------------------------------------------------------------------------
DROP VIEW  IF EXISTS v_crossref;
DROP VIEW  IF EXISTS v_timeline;
DROP VIEW  IF EXISTS v_needs_you;
DROP VIEW  IF EXISTS v_inbox;
DROP TABLE IF EXISTS debrief_ask;
DROP TABLE IF EXISTS debrief_ask_set;
DROP TABLE IF EXISTS debrief;
DROP TABLE IF EXISTS listen_history;
DROP TABLE IF EXISTS brief_topic;
DROP TABLE IF EXISTS brief;
DROP TABLE IF EXISTS conflict;
DROP TABLE IF EXISTS event;
DROP TABLE IF EXISTS person;
DROP TABLE IF EXISTS source_health;
DROP TABLE IF EXISTS ingest_run;
DROP TABLE IF EXISTS connection;


-- =============================================================================
-- 1. connection — a Hermes collector as a first-class object
-- =============================================================================
-- Upstream collectors registered as first-class connection records: the feeds that produce
-- rows. Modelling them as a table rather than a string column on `event` means
-- every "why is this empty?" question has one join target, and a dead collector
-- shows up as a row in `partial`/`dead` — not as an absence of rows, which is
-- indistinguishable from a quiet day.
--
-- status:
--   ok      — collecting fully
--   partial — collecting, but a declared hole exists (MUST be surfaced in the UI)
--   dead    — not collecting; its window is UNKNOWN, not "nothing happened"
CREATE TABLE connection (
  id                  INTEGER PRIMARY KEY,
  name                TEXT    NOT NULL UNIQUE,   -- stable slug, e.g. 'sms-sync'
  display_name        TEXT    NOT NULL,
  upstream_path       TEXT    NOT NULL,          -- absolute path/endpoint: a POINTER, never a copy
  upstream_table      TEXT,                      -- the main table we read, when applicable
  kind                TEXT    NOT NULL
                        CHECK (kind IN ('sqlite','http','script','file','systemd')),
  -- GRANULARITY, added 2026-11-03 because this table had two authors and neither said
  -- which unit it meant. 'source' = one logical feed (sms-sync, calendar) — the level
  -- the UI lists. 'collector' = one concrete mechanism feeding that source
  -- (sms-sync:kdeconnect, funnel:macrodroid) — the level ops debugs. A connection row
  -- of either kind is legitimate; the bug was conflating them, which is why 21 rows
  -- existed with two different rows both claiming source 'sms'.
  -- RULE FOR THE UI: list scope='source' by default; drill into children with
  -- parent_id. Never UNION the two levels — that double-counts a feed's health.
  scope               TEXT    NOT NULL DEFAULT 'source'
                        CHECK (scope IN ('source','collector')),
  parent_id           INTEGER REFERENCES connection(id) ON DELETE CASCADE,  -- collector -> its source row; NULL for scope='source'
  cadence             TEXT,                      -- human cadence: '15min','hourly','daily','on-demand'
  cadence_seconds     INTEGER,                   -- machine cadence; NULL = irregular
  last_successful_run TEXT,                      -- ISO-8601 UTC; NULL = never observed by us
  status              TEXT    NOT NULL DEFAULT 'ok'
                        CHECK (status IN ('ok','partial','dead')),
  note                TEXT,                      -- the caveat, shown verbatim in the UI
  created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
) STRICT;

-- Seed from docs/00-hermes-data-inventory.md (verified on-box inventory).
-- Deliberately NOT stored here: row counts. They change every cron tick, and a
-- stale count committed to a git repo is worse than no count. `source_health`
-- and `ingest_run` hold the moving numbers.
INSERT INTO connection (name, display_name, upstream_path, upstream_table, kind, cadence, cadence_seconds, status, note) VALUES
  ('eventlog',    'Event log (spine)',         '~/eventlog/events.db',                  'events',        'sqlite',  'daily',      86400, 'ok',
   'Append-only normalized spine: UNIQUE(source, source_ref), FTS5, persons, conflicts, source_health. The overlay''s primary backend. VERIFIED: source=''calendar'' rows ARE already in here (see the calendar connection below) — doc 00 was silent on this.'),
  ('calendar',    'Calendar (Google Workspace)','~/eventlog/events.db',                  'events',        'script',  'hourly',     3600,  'partial',
   'VERIFIED: 41 rows source=''calendar'' kind=''calendar_event'', source_ref=''<calendar-label>|<google-event-id>'', meta={start,end,location}, text=verbatim title. Fed by elog.py cmd_ingest_calendar() via eventlog-ingest.sh stage elog:calendar (rc=0). ROLLING WINDOW ONLY: --back 2 --fwd 14, so rows span roughly 2026-10-25..2026-11-17 and NOTHING OLDER EXISTS ANYWHERE. Calendar history is not backfillable; never promise "look back 6 months". actor_id holds a real person NAME, so participant matching must go through `person`.'),
  ('sms-sync',    'SMS / MMS sync',            '~/sms-sync/data/sms.db',                'messages',      'sqlite',  '15min',      900,   'partial',
   'RCS 1:1 threads NEVER arrive (upstream source_health declares visibility=partial); the 86 high-severity silent_1to1_channel conflicts follow from this. The spouse channel is the single biggest fidelity hole.'),
  ('notification','Notification funnel',       '~/notification-funnel/data/funnel.db',  'notifications', 'sqlite',  'on-demand',  NULL,  'partial',
   'MacroDroid -> notification-receiver.py. Retains only ~3 days; phone-clock posted_at vs server-clock received_at. Its Phase-2 triage columns tier/confidence/decided_at/pushed are reserved but NEVER written upstream — we compute them.'),
  ('zkr',         'Evidence -> claims memory', '~/.zkr/mathurin.db',                    'claims',        'sqlite',  'daily',      86400, 'ok',
   'sources -> evidence -> claims + claim_evidence with confidence_basis_points. daily_reviews exists but is EMPTY (0 rows, no writer) — upstream designed the brief and never built it.'),
  ('hermes',      'Hermes agent profiles',     '~/.hermes/profiles/*/state.db',         'messages',      'sqlite',  'continuous', NULL,  'ok',
   'Per-profile agent conversations (personal: 43,169 messages / 1,538 sessions), FTS + trigram. NOTE: ~/.hermes/state.db fails under mode=ro — needs ?mode=ro&immutable=1.'),
  ('hindsight',   'Hindsight facts',           'http://127.0.0.1:8889/v1/',             NULL,            'http',    'daily',      86400, 'ok',
   'Bank obsidian, ~36k extracted facts. Routes are /v1/... NOT /api/v1. Recall source only — not materialized into event.'),
  ('infra',       'Infra health scripts',      '~/.hermes/scripts/',                    NULL,            'script',  'hourly',     3600,  'ok',
   'infra_health_check.py, arr_stack_health.py, vllm-endpoint-watch.sh, tailscale-key-expiry.sh, job-role-watch.py. Feeds source=infra events.'),
  ('email',       'Email (mailbox)',           '~/.hermes/gmail/google_token.json',     NULL,            'http',    'on-demand',  NULL,  'partial',
   'Gmail/Outlook credentials exist for Hermes, but email is NOT in events.db today. Until a mailbox reader lands, mail arrives only as a truncated notification title + ~90 chars of body. Declared partial on purpose: this is gap #1 in docs/00.'),
  ('system',      'Hermes cron / systemd',     '~/.hermes/',                            NULL,            'systemd', 'continuous', NULL,  'ok',
   'The collector runner itself: cron entries, service restarts, watchdog firings.'),
  -- W-45 (2026-11-14). Not a collector and not an event source: Hermes WRITES finished debriefs
  -- (the 03:00 morning report, the 14:45 catch-up) as files in the Obsidian vault, and
  -- import_debriefs.py copies them into `debrief` at build time. Seeded `dead` on purpose: a
  -- build that has not (yet) imported any must read as "not imported", never as a healthy feed.
  -- The importer rewrites status/note/last_successful_run from what it actually found.
  ('debriefs',    'Hermes debriefs (vault)',   'Obsidian vault: Agents/Tiddles/memory/catchup-archive/ and Daily/', NULL, 'file', 'daily', 86400, 'dead',
   'No debriefs have been imported into this build yet. That is a missing feed, not a day without one.');


-- =============================================================================
-- 2. person — projection of upstream events.persons (UPSTREAM IS AUTHORITATIVE)
-- =============================================================================
-- A read-side projection of `~/eventlog/events.db` -> `persons` (~10 rows). It
-- exists so the overlay can render a display name in one query instead of
-- ATTACHing the upstream store on every request. It is NOT the source of truth:
-- never fix data here expecting it to propagate, and prefer re-projecting
-- (importer upsert) over manual edits.
-- Upstream `role` is NOT copied verbatim — it embeds a child's date of birth
-- inline. We project a coarse enum instead; see the `role` column comment below.
--
-- No PII in this repo (AGENTS.md rule 2/3): fixtures and examples use ALICE/BOB.
--
-- WHY THIS TABLE IS THE JOIN KEY FOR THE CALENDAR SIDE — read this before
-- touching v_crossref or the calendar importer.
-- Upstream calendar rows are NOT pseudonymised: `events.actor_id` for a
-- calendar_event holds a real person's NAME (calendar labels are personal names,
-- and source_health.calendar notes "event titles verbatim"). SMS rows, by
-- contrast, carry resolved person ids. So the two sides of a cross-reference do
-- not share an identifier space, and the ONLY safe bridge is this table:
--   * `upstream_actor` holds the raw upstream identifier (name string, number,
--     'unknown:<digits>') exactly as it appears upstream — it is an IDENTIFIER,
--     not a display value, and it is never rendered.
--   * `display_name` is what the UI renders, and it is OURS to choose.
-- An importer MUST resolve a calendar actor through (connection_id, upstream_actor)
-- and MUST NOT string-copy an upstream name into display_name as a shortcut: that
-- both leaks a real name into this repo's fixtures and wilts the moment a
-- calendar is relabelled. (upstream_actor_id, connection_id) is the mapping anchor.
CREATE TABLE person (
  id              INTEGER PRIMARY KEY,       -- mirrors upstream persons.id
  display_name    TEXT    NOT NULL,          -- OURS to choose; upstream authoritative ONLY for persons it resolved
  alias           TEXT,                      -- UI-safe name (ALICE/BOB) when display_name came from upstream
  -- COARSE enum deliberately, NOT the upstream `persons.role` values.
  -- WHY upstream role is not copied: upstream `role` DOES NOT hold a role. It
  -- embeds a child's DATE OF BIRTH inline (the cell is a name plus a birth date),
  -- and `persons.emails` is NULL on 10/10 rows. Copying it verbatim would put a
  -- minor's DOB in this repo's read model and in any fixture derived from it.
  -- So we project a coarse, checkable label and keep the free-text detail in
  -- `notes` only if the importer has a reason. Five values, no more:
  --   self / adult / child / service / unknown
  --   (household membership is separate: is_household)
  role            TEXT
                    CHECK (role IS NULL OR role IN ('self','adult','child','service','unknown')),
  handles         TEXT    NOT NULL DEFAULT '[]',  -- JSON: [{"type":"phone"|"email"|"contact_id","value":"..."}]
  numbers         TEXT    NOT NULL DEFAULT '[]',  -- JSON array, verbatim shape from upstream
  emails          TEXT    NOT NULL DEFAULT '[]',  -- JSON array, verbatim shape from upstream
  -- the identifier this person carries in ONE upstream store (see the note above)
  upstream_actor      TEXT,                  -- raw upstream identifier: a name string, a number, 'unknown:<digits>'
  upstream_connection INTEGER REFERENCES connection(id) ON DELETE SET NULL,  -- which store that identifier lives in
  is_household    INTEGER NOT NULL DEFAULT 0 CHECK (is_household IN (0,1)),
  notes           TEXT,
  -- provenance OF THE PROJECTION, so a stale person row is visible as stale
  upstream_row_id INTEGER,
  projected_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK (json_valid(handles)),
  CHECK (json_valid(numbers)),
  CHECK (json_valid(emails))
) STRICT;

-- 'who are the household adults?' — the only role query the UI needs
CREATE INDEX person_role_idx ON person (role);
-- the calendar-side lookup: "which person owns this upstream identifier?"
-- (NULL upstream_actor rows are excluded — they are not part of any mapping)
CREATE UNIQUE INDEX person_upstream_actor_uniq
  ON person (upstream_connection, upstream_actor)
  WHERE upstream_actor IS NOT NULL;


-- =============================================================================
-- 3. event — the single read model. One row per happened-thing.
-- =============================================================================
-- Reuse-and-improve of the ~55-line draft DDL in docs/40 §4. What changed, why:
--
--   * `source` is a closed seven-value taxonomy (eventlog, sms, notification,
--     calendar, ledger, infra, email). The draft listed `agent`; folded into
--     `eventlog` because that IS where agent runs land, and keeping notification
--     traffic distinguishable from agent traffic was worth the one extra value.
--
--     REALITY CHECK against the data, so nobody reads this list as a promise that
--     all seven are populated:
--       PRESENT in events.db  : ledger, sms, calendar, chat, report
--       ABSENT everywhere     : email, notification, infra
--     - `notification` rows come from funnel.db, a SEPARATE store, not events.db;
--       they reach here via source_store='funnel'.
--     - `email` has no collector at all yet — it will be EMPTY for now. It stays
--       in the CHECK list because a closed set that omits a real source just moves
--       the lie; the honesty lives in source_health.visibility='partial'.
--     - `infra` has no in-scope store either: the infra scripts write to
--       Hindsight/Obsidian. Infra events may therefore have to be synthesised from
--       `connection` telemetry rather than imported as events. If that happens,
--       source_store grows a 'hindsight' member (see its CHECK note).
--     - upstream also has `chat` (telegram) and `report`; both are projected into
--       `eventlog` rather than getting their own source values, because they are
--       rows of the same spine and the distinction is a `raw` detail, not a
--       different kind of evidence.
--
--   * `kind` was DROPPED as a free-text column. For the five screens (docs/20),
--     `source` x `channel` x `has_action` already partitions the row space, and a
--     second unconstrained dimension is a place for drift to hide. Anything an
--     importer genuinely needs to keep goes in `raw`.
--
--   * `body` AND `body_ref` both exist. `body` is display/search text mapped from
--     upstream `events.text` (or sms.db `body`); `body_ref` is a POINTER STRING to
--     the upstream row ('sms.db/messages#1841'). UI needs text inline; audit needs
--     the pointer. body_ref is never a copy of the store.
--
--   * `source_store` is NEW, and it encodes the single most important structural
--     fact about this read model: THERE ARE TWO SMS STORES, and the interesting
--     rows are in the one that is NOT the spine.
--       ~/eventlog/events.db  holds only   953 sms rows (its ingest runs --days 3)
--       ~/sms-sync/data/sms.db holds    41,653 sms rows, 2022-03 -> 2026-11 (4.7 y)
--     The importer reads sms.db DIRECTLY for history, and uses events.db sms rows
--     only for enrichment and conflict linkage. So `source_row_id` is meaningless
--     unless you say WHICH table's PK it is — hence an explicit closed enum column
--     rather than a prefix buried in body_ref (a column can be indexed and
--     CHECKed; a string convention can only be hoped for).
--
--     Same measurement, same place: use sms.db `timestamp`, NOT `date_sent` —
--     `date_sent` is stale (max 2026-02-19 vs `timestamp` max 2026-11-03).
--
--   * `dedupe_key` formulas are FIXED, collision-tested against real data, and
--     written down so nobody "improves" them later:
--        events.db -> 'source|source_ref'      3,563/3,563 distinct, 0 collisions
--        sms.db    -> sha256('sms|' + sms.db.source + '|' + internal_id)
--                     41,653 distinct, 0 collisions — THREE fields, per docs/15 §2.3.
--                     (internal_id is unique only WITHIN a sms.db source; today all
--                     41,654 happen to be distinct without it, which is luck, not a
--                     property. Keep the third field.)
--        funnel.db -> funnel's own dedupe_key  (it already has the column; 0 collisions)
--     REJECTED — do not resurrect:
--        'source|occurred_at|actor_id'  loses 2,628 rows (74%) because all 2,563
--          ledger rows sit at exactly 00:00:00 with a single actor and collapse;
--        'package|title|posted_minute' loses 277 rows.
--
--   * `thread_key` IS REAL FOR SMS ONLY. sms -> sms.db `thread_id` verbatim
--     (2,067 threads, max 6,208 messages in one). Note 39.2% of messages have a
--     NULL address and 333 threads have zero addresses at all, so any
--     address-derived key is unusable — use thread_id. Everything else is
--     SYNTHESISED: notification -> 'notif:<package>', calendar -> 'cal:<label-hash>',
--     ledger -> 'ledger', chat -> 'chat:telegram'. Therefore thread_key is a
--     GROUPING CONVENIENCE, NOT A CONVERSATION OBJECT: do not build features that
--     assume two rows sharing a thread_key are one conversation.
--
--   * `actor_id` is a SOFT reference — deliberately NO foreign key to person(id).
--     3,085 upstream rows carry an actor_id with no matching persons row (2,563
--     ledger + 521 sms + 1 report). A hard FK would either reject those rows at
--     import or force the importer to invent persons in the same transaction. The
--     importer instead creates PLACEHOLDER persons (role='unknown') as it goes, and
--     the join simply returns nothing until then. `participants` (the JSON list) is
--     the rendered identity; `actor_id` is the raw claim.
--
--   * The draft's `provenance` jsonb is split: the machine-readable pointer lives
--     in `source_row_id` + `body_ref` + `connection_id` (all indexable), and the
--     loose collector junk (collector_ver, address, internal_id) goes in `raw`.
--     One authoritative pointer beats two half-pointers.
--
--   * The draft's per-row `coverage` jsonb is GONE from event and moved to
--     source_health / ingest_run. Per-row coverage was 3,162 copies of the same
--     object; freshness is a fact about a connection, not about an event.
--
--   * `urgency` / `requires_action` / `trust` fold into the funnel's own reserved
--     vocabulary (docs/00 §3): `tier`, `confidence`, `has_action`, plus the
--     generated `attention_band`.
--
--   * `window_start_at` / `window_end_at` are NEW and exist because calendar
--     rows are verified to be IN events.db already: 41 rows, source='calendar',
--     kind='calendar_event', source_ref='<calendar-label>|<google-event-id>',
--     meta={start,end,location}, text=verbatim title, fed hourly by
--     eventlog-ingest.sh stage `elog:calendar`. A meeting is not an instant, it
--     is an INTERVAL, and v_crossref must overlap intervals, not timestamps.
--     For a calendar row: window_start_at = meta.start, window_end_at = meta.end,
--     and occurred_at is ALSO meta.start (so the timeline sort key is right without
--     a view-side COALESCE everywhere). For every other source the two window
--     columns are NULL and the row is an instant.
--
-- NOTE: deliberately not STRICT — see the header block.
CREATE TABLE event (
  id              INTEGER PRIMARY KEY,

  -- --- where it came from ---------------------------------------------------
  source          TEXT    NOT NULL
                    CHECK (source IN ('eventlog','sms','notification','calendar','ledger','infra','email')),
  -- WHICH UPSTREAM STORE the pointer columns below refer to. Two SMS stores exist
  -- (see the note above) and they are not interchangeable, so the store is part of
  -- the identity of a row, not a convention.
  --   'events'  -> ~/eventlog/events.db  (the spine; sms rows there are only --days 3)
  --   'sms'     -> ~/sms-sync/data/sms.db (41,653 rows, 2022-03 -> 2026-11)
  --   'funnel'  -> ~/notification-funnel/data/funnel.db
  -- THIS LIST IS DELIBERATELY EXTENSIBLE: add a member in the same commit as the
  -- importer that writes it, never speculatively. The likely next member is
  -- 'hindsight' (or 'obsidian') — the infra scripts were verified to write to
  -- Hindsight/Obsidian and to NO in-scope store, so `source='infra'` rows may end
  -- up pointing there rather than at events.db.
  source_store    TEXT    NOT NULL DEFAULT 'events'
                    -- 'gmail' added 2026-11-03 in the same wave as its importer
                    -- (readmodel/import_email.py): email has NO upstream store on this box,
                    -- so lifeos owns email storage. The importer shells out to the EXISTING
                    -- Hermes tool ~/.hermes/shared-skills/productivity/google-workspace/scripts/
                    -- google_api.py using only `gmail search|get|labels`. That OAuth token also
                    -- carries gmail.send and gmail.modify — those subcommands must never be
                    -- invoked from this repo. Token scopes verified 2026-11-03: gmail.readonly
                    -- present on the root and finance profiles, absent on the personal profile.
                    CHECK (source_store IN ('events','sms','funnel','gmail')),
  source_row_id   INTEGER,                 -- PK of the upstream row, in the store named above
  body_ref        TEXT,                    -- human-readable pointer, e.g. 'sms.db/messages#1841' — never a store copy
  connection_id   INTEGER REFERENCES connection(id) ON DELETE SET NULL,
  -- Soft reference, NO FK — see the actor_id note above (3,085 orphan upstream rows).
  actor_id        INTEGER,                 -- upstream events.actor_id, unresolved is normal

  -- --- when -----------------------------------------------------------------
  occurred_at     TEXT    NOT NULL,        -- upstream text VERBATIM: when it happened, in
                                           --   whatever clock upstream wrote it. NOT
                                           --   necessarily UTC — read `time_basis` to know
                                           --   what this string means. Never rewritten, never
                                           --   given a suffix it did not arrive with.
  received_at     TEXT,                    -- ISO-8601 UTC: when it was RECORDED (upstream events.recorded_at).
                                           --   occurred != received is real and often hours; the UI shows both.
  -- --- the interval, for things that occupy time rather than happen -----------
  -- Calendar rows only (importer maps upstream meta.start / meta.end).
  -- NULL/NULL everywhere else: absence of a window means "instant", never "unknown".
  --
  -- TWO UPSTREAM DATE FORMS (measured: 35 of 41 events are ISO-with-offset, 6 are
  -- ALL-DAY `YYYY-MM-DD` with no time component). The importer MUST normalise both
  -- into this column, and v_crossref independently tolerates both (it treats a
  -- bare-date window as spanning the whole day) because an importer bug here would
  -- silently empty the most-praised screen. Rule for the importer:
  --   ISO with offset -> convert to UTC, window_start_at/window_end_at = UTC ISO
  --   bare YYYY-MM-DD -> window_start_at = 'YYYY-MM-DDT00:00:00Z',
  --                      window_end_at   = 'YYYY-MM-DDT23:59:59Z' (local-day, all-day)
  -- Also: `occurred_at` upstream DROPS THE TIMEZONE, so never derive the window
  -- from occurred_at — take it from meta.start/meta.end.
  -- And meta.location is non-NULL on 41/41 but EMPTY on 32, so `location IS NOT
  -- NULL` is worthless as a filter; test for a non-empty string.
  -- Constraint: a half-specified window is a bug, and end < start is corruption.
  window_start_at TEXT,
  window_end_at   TEXT,

  -- --- how to READ `occurred_at` (added 2026-11-03 after import_events.py measured it) --
  -- This column exists because upstream is NOT uniformly UTC, and pretending
  -- otherwise produced a silent 5-6 hour error. Measured: events.db `occurred_at`
  -- is meta.start with the OFFSET STRIPPED and the wall clock preserved
  -- (35/35 calendar rows had occurred_at[:16] == meta.start[:16]). The format
  -- contract still requires a trailing 'Z' so text comparison stays chronological,
  -- which means the letter Z is a LIE for those rows — `time_basis` is where the
  -- truth lives. Never "fix" it by rewriting the value: only upstream (elog.py
  -- emitting real UTC) can, and shifting locally would move occurred_at away from
  -- its own window, which is already true UTC.
  time_basis      TEXT    NOT NULL DEFAULT 'utc'
                    CHECK (time_basis IN ('utc','local_naive','unknown')),
  -- Offset IN MINUTES EAST OF UTC for THIS ROW's wall clock; NULL = genuinely unknown.
  -- It is per-row on purpose: the SMS archive spans 4.7 years of US Central time and
  -- crosses DST, measured as 6,611 rows at -5h and 3,673 at -6h with both appearing
  -- only in the March/November transition months. One global constant offset would be
  -- wrong for a large slice of the archive.
  tz_offset_minutes INTEGER
                    CHECK (tz_offset_minutes IS NULL
                           OR (tz_offset_minutes BETWEEN -840 AND 840)),
  -- THE SORTABLE COLUMN. Every ORDER BY, bucket and time-window join in this schema
  -- reads THIS, never `occurred_at` — because the stores do not share a clock
  -- (verified: 41,655 sms rows are local wall clock carrying a literal 'Z'; funnel
  -- and Gmail rows are true UTC). Sorting on occurred_at interleaves a 5-6h error.
  --   basis 'utc'         -> the same instant, normalised into this fixed-width form
  --                          (the RAW column keeps upstream's text, which may be a bare
  --                          'YYYY-MM-DD' or lack any suffix — they are not string-equal)
  --   basis 'local_naive' -> occurred_at shifted by tz_offset_minutes into real UTC
  --   basis 'unknown'     -> best-effort normalisation; the row is present but its
  --                          position on a timeline is NOT trustworthy
  -- `occurred_at` itself is NEVER rewritten by an importer: it is the upstream
  -- evidence pointer, and shifting it would break reconciliation against the store.
  occurred_at_utc TEXT    NOT NULL
                    CHECK (occurred_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  -- NO INVENTED SUFFIX (2026-11-03). A row labelled 'local_naive' must NOT carry a raw
  -- stamp ending in 'Z'. Importers used to append one so text comparison stayed
  -- chronological, which put a UTC marker on 45,330 naive local stamps — in the one
  -- column whose job is to be the upstream witness. Upstream writes
  -- '2026-06-14T00:00:00', no suffix. Sortability now lives in `occurred_at_utc` above,
  -- which is real UTC and is the only place the 'Z' contract belongs.
    -- (the enforcing CHECK is at the END of this table — SQLite forbids table
  --  constraints among column definitions, and the raw column keeps upstream's text)
  -- All-day calendar events: the upstream all-day `end` is EXCLUSIVE (D -> D+1),
  -- so a literal read gives a 2-day window; importers clamp it and set all_day=1.
  -- v_crossref and any UI that renders "all day" must read THIS flag, not infer it
  -- from a midnight boundary.
  all_day         INTEGER NOT NULL DEFAULT 0
                    CHECK (all_day IN (0,1)),

  -- --- shape of the thing ---------------------------------------------------
  channel         TEXT
                    CHECK (channel IS NULL OR channel IN ('1:1','group','email','calendar','system','infra')),
  -- 'unknown' added 2026-11-03: sms.db carries a third direction value on 288 rows.
  -- Mapping it to 'self' turned "we do not know" into an assertion. Importers put the
  -- upstream value in raw.direction_upstream and use 'unknown' here.
  direction       TEXT    NOT NULL DEFAULT 'unknown'
                    CHECK (direction IN ('inbound','outbound','self','unknown')),
  participants    TEXT    NOT NULL DEFAULT '[]',  -- JSON: person IDS on both sides (see v_crossref);
                                                  --   {'handle':...} only for genuinely unresolved actors
  thread_key      TEXT,                    -- grouping key. REAL (sms.db thread_id) for sms; SYNTHESISED for
                                           --   everything else ('notif:<package>', 'cal:<label-hash>', 'ledger',
                                           --   'chat:telegram'). A grouping convenience, NOT a conversation object.
  dedupe_key      TEXT    NOT NULL UNIQUE,  -- deterministic hash of source+source_row_id -> idempotent re-import

  -- --- content --------------------------------------------------------------
  title           TEXT,
  summary         TEXT,                    -- one line, written at import; the card headline.
                                           --   NULL is a real answer: the source withholds a
                                           --   one-liner. Never a `source/kind` coordinate —
                                           --   the CHECK at the end of this table refuses one.
  body            TEXT,                    -- display/search text (upstream events.text)
  url             TEXT,                    -- link back to the thing (calendar htmlLink, mail permalink, issue URL)
  attachments     TEXT    NOT NULL DEFAULT '[]',  -- JSON METADATA ONLY ({name,mime,size,path}); no blobs, no media copies
  raw             TEXT,                    -- JSON escape hatch: upstream meta, address, internal_id, collector_ver

  -- --- what it is worth -----------------------------------------------------
  -- attention_score is computed AT INSERT by the importer, from the rubric in
  -- readmodel/README.md. It is NEVER computed at query time: the render budget is
  -- <50 ms with no model call in the request path (docs/20). The importer must
  -- also set `tier` consistently with it.
  attention_score REAL    NOT NULL CHECK (attention_score >= 0.0 AND attention_score <= 1.0),
  -- GENERATED so the band can never drift from the score it buckets.
  attention_band  TEXT GENERATED ALWAYS AS (
                    CASE
                      WHEN attention_score >= 0.70 THEN 'now'
                      WHEN attention_score >= 0.45 THEN 'today'
                      WHEN attention_score >= 0.25 THEN 'soon'
                      WHEN attention_score >= 0.10 THEN 'fyi'
                      ELSE 'noise'
                    END) VIRTUAL,
  tier            TEXT    NOT NULL DEFAULT 'fyi'
                    CHECK (tier IN ('now','today','soon','fyi','noise')),
  confidence      REAL    NOT NULL DEFAULT 0.5
                    CHECK (confidence >= 0.0 AND confidence <= 1.0),  -- confidence in DERIVED fields (person, action)
  has_action      INTEGER NOT NULL DEFAULT 0 CHECK (has_action IN (0,1)),
  ignored_at      TEXT,                    -- user dismissed/snoozed it; NULL = still eligible for the queue
  -- W-92 (PRJ-16): 5-pillar life-goal classification (computed at build time; NULL = honest unclassified).
  pillar          TEXT,
  pillar_source   TEXT,

  created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),

  CHECK (json_valid(participants)),
  CHECK (json_valid(attachments)),
  CHECK (raw IS NULL OR json_valid(raw)),
  -- NO COORDINATE IN THE HEADLINE. `summary` is the one-liner a card renders WITHOUT
  -- loading `body`, and `/timeline` sends it to the client as `preview`. Every row this
  -- layer writes from events.db used to carry its own database coordinate there:
  -- `calendar/calendar_event`, `ledger/ledger_entry`. Measured on the 2026-11-04T05:23:39Z
  -- build (`mode=ro`, query run 2026-11-12): **3,677 rows** — calendar 41/41, ledger
  -- 2,632/2,632, sms 998, chat/report-as-eventlog 6 — while `event.title` on the very same
  -- row held the thing's actual text (calendar avg 19 chars, ledger 101). A coordinate
  -- answers "which row is this"; it never answers "what is this".
  -- The predicate is an EQUALITY against the row's own provenance, not a shape match, and
  -- that choice is measured, not stylistic: a shape CHECK (`summary GLOB '[a-z_]*/[a-z_]*'`)
  -- would also reject **16 legitimate rows** on the same build — all `email`, body snippets
  -- beginning `https://` — and 16 more on a 2026-11-12 scratch build of events.db alone (all
  -- `sms`, a message whose whole body is a URL). It reads
  -- `raw.upstream_source`, NOT the `source` column, because upstream `chat`/`report` land
  -- as source='eventlog' (import_events.py SOURCE_MAP) — a `source`-based predicate misses
  -- exactly those 6 rows. NULL `summary` stays legal: import_sms.py writes NULL on purpose
  -- ("a fixed, content-free descriptor — never a truncation of `body`", :644-647), and a
  -- missing one-liner is rendered as a stated unknown at the far end, never invented here.
  CHECK (summary IS NULL
         OR summary <> COALESCE(json_extract(raw, '$.upstream_source'), source)
                      || '/' || COALESCE(json_extract(raw, '$.upstream_kind'), '')),
  -- a window is all-or-nothing, and never negative
  CHECK ((window_start_at IS NULL) = (window_end_at IS NULL)),
  CHECK (window_end_at IS NULL OR window_end_at >= window_start_at),
  CHECK (window_start_at IS NULL OR source = 'calendar'),
  -- A row must be either renderable or traceable. Neither => it is unauditable
  -- AND unreferenceable, and would be an invisible hole in the evidence chain.
  -- (infra rows legitimately have no body: their title is the whole message.)
  CHECK (body IS NOT NULL OR body_ref IS NOT NULL OR source = 'infra'),
  -- NO INVENTED SUFFIX. A row we label 'local_naive' must not carry a raw stamp ending
  -- in 'Z'. Importers used to append one for text-sortability, which put a UTC claim on
  -- 45,330 naive local stamps in the one column whose job is to be the upstream witness;
  -- upstream itself writes '2026-06-14T00:00:00'. Sortability moved to `occurred_at_utc`,
  -- which is real UTC and is the only place a 'Z' contract belongs.
  CHECK (time_basis <> 'local_naive'
         OR occurred_at IS NULL
         OR occurred_at NOT GLOB '*Z'),
  -- A ROW KEEPS ITS ID ACROSS REBUILDS (W-33). `id` used to be assigned in insertion order, so
  -- one new upstream row renumbered everything imported after it and a client holding an id
  -- named a different row. Now, wherever a row points at an upstream row, its id IS that
  -- pointer: BASE[source_store] + source_row_id. The bases are defined once in
  -- readmodel/ids.py and repeated here because SQL cannot import; validate_schema.py proves
  -- the two agree. A pointer in the 'gmail' store is refused: mail has none (source_row_id
  -- NULL); its id is 3,000,000,000 + its row id in readmodel/email.db, set by
  -- import_email_cache.py. That range is NOT a CHECK here, deliberately: email.db is created
  -- from this same file and holds the raw cache ids (1, 2, 3 ...) that the copy rebases.
  CONSTRAINT event_id_is_source_pointer
    CHECK (source_row_id IS NULL
         OR (source_store <> 'gmail'
             AND id = source_row_id + CASE source_store
                                        WHEN 'events' THEN 0
                                        WHEN 'sms'    THEN 1000000000
                                        WHEN 'funnel' THEN 2000000000
                                      END)),
  CONSTRAINT event_pillar_ck
    CHECK (pillar IS NULL OR pillar IN ('faith_people','health','career','creative_learning','life_ops')),
  CONSTRAINT event_pillar_source_ck
    CHECK (pillar_source IS NULL OR pillar_source IN ('rule','llm','override')),
  CONSTRAINT event_pillar_pair_ck
    CHECK ((pillar IS NULL) = (pillar_source IS NULL))
);

-- -----------------------------------------------------------------------------
-- EVENT INDEXES — access patterns, no speculation.
-- -----------------------------------------------------------------------------
-- (1) INBOX — "Waiting on me": the action queue, the opening screen and the one
--     users check 20x/day (docs/40 §2). Query shape:
--         WHERE ignored_at IS NULL AND has_action = 1
--         ORDER BY attention_score DESC, occurred_at_utc DESC
--     PARTIAL on the live queue only: resolved/ignored rows become the majority
--     over time and this screen never reads them, so keeping them out keeps the
--     index small and hot. Column order matches the ORDER BY exactly, so it is
--     an ordered scan with no sort step.
CREATE INDEX event_inbox_idx
  ON event (attention_score DESC, occurred_at_utc DESC)
  WHERE ignored_at IS NULL AND has_action = 1;
CREATE INDEX event_pillar_inbox_idx
  ON event (pillar, attention_score DESC, occurred_at_utc DESC)
  WHERE ignored_at IS NULL AND has_action = 1 AND pillar IS NOT NULL;

-- (2) TIMELINE — every source on one axis, collapsed by hour, grouped by
--     thread_key. Two queries must not sort: the window scan
--         WHERE occurred_at_utc >= :from AND occurred_at_utc < :to ORDER BY occurred_at_utc DESC
--     and the per-thread fetch `WHERE thread_key = ?`. Leading occurred_at DESC
--     serves the window + order; the trailing thread_key/source make it
--     covering for the GROUP BY, so the timeline never touches the table to
--     compute its group keys or source chips.
CREATE INDEX event_timeline_idx
  ON event (occurred_at_utc DESC, thread_key, source);

-- (3) CROSSREF — the calendar<->conversation join behind v_crossref. The query
--     drives from the calendar side, so leading `source` seek the calendar slice,
--     `occurred_at` turns the ±window into a range scan, and `participants` is
--     carried along so the participant compare reads from the index, not the
--     page. (SQLite cannot index inside a JSON array; PG would use GIN here.)
CREATE INDEX event_crossref_idx
  ON event (source, occurred_at_utc, participants);

-- (4) INFRA — "what did this collector produce, newest first". The Infra screen
--     is per-CONNECTION, not per-source (one connection can own several sources),
--     and this is also the reconciliation back-pointer the importer needs after a
--     partial run.
CREATE INDEX event_connection_idx
  ON event (connection_id, occurred_at DESC);

-- (5) BRIEF — "latest brief" is a different table; see brief_latest_idx below.
--     Listed in the README next to the other four so the five-pattern list reads
--     in one place.

-- Not indexed, on purpose: `dedupe_key` (UNIQUE already indexes it), `body` (no
-- FTS in this commit — deferred, see README), `participants` (JSON; see (3)).


-- =============================================================================
-- 4. conflict — mirror of upstream events.conflicts
-- =============================================================================
-- `events.conflicts` is the most overlay-shaped thing in the stack: a machine-
-- ranked list of "things that need your attention". This table mirrors its five
-- kinds VERBATIM and adds what upstream lacks: a normalised `severity`, the
-- channel/source a conflict is ABOUT, and `attention_contribution` — the weight
-- the row hands to the inbox rubric. This is the data path for screen #1,
-- "Waiting on me", which is the app's opening move and the reason it becomes habit.
--
-- MEASURED upstream distribution (730 rows, NONE resolved):
--   unexplained_event      277  medium
--   commitment_due_passed  241  medium
--   silent_1to1_channel     99  high
--   correction_on_record    86  info
--   stale_source            27  medium
--
-- THE STRUCTURAL FACT THIS SCHEMA IS BUILT AROUND: `event_ids` is NULL on
-- 99/99 silent_1to1_channel rows and 27/27 stale_source rows. Those two kinds
-- CANNOT attach to a single event — they are facts about a CHANNEL or a SOURCE.
-- So `channel` and `source` are first-class key columns here, not fields buried
-- in `detail`, and `event_id` is nullable by necessity rather than by laziness.
-- A conflict with no event_id is normal; a conflict with no channel AND no
-- source AND no event_id is a bug.
CREATE TABLE conflict (
  id                     INTEGER PRIMARY KEY,
  -- provenance of the mirror: which upstream conflicts row this came from
  upstream_row_id        INTEGER,
  dedupe_key             TEXT    NOT NULL UNIQUE,

  kind                   TEXT    NOT NULL
                           CHECK (kind IN ('unexplained_event','commitment_due_passed',
                                           'silent_1to1_channel','correction_on_record',
                                           'stale_source')),
  severity               TEXT    NOT NULL DEFAULT 'medium'
                           CHECK (severity IN ('info','low','medium','high','critical')),

  -- WHAT THE CONFLICT IS ABOUT — at least one of these is set for the kinds that
  -- have no event_id (silent_1to1_channel -> channel; stale_source -> source).
  -- SINGLE-VALUED ON PURPOSE. Upstream `conflicts.event_ids` is a SCALAR column despite the
  -- plural name — not a JSON array — and the same id repeats across rows, resolving to only
  -- ~15 distinct events. It marks a cluster, not a relationship set, so a real array column
  -- here would be inventing structure the evidence does not have.
  event_id               INTEGER REFERENCES event(id)      ON DELETE CASCADE,   -- NULLABLE: see above
  person_id              INTEGER REFERENCES person(id)     ON DELETE SET NULL,
  connection_id          INTEGER REFERENCES connection(id) ON DELETE SET NULL,  -- which collector's silence/drift
  channel                TEXT                                               -- the channel that went silent
                           CHECK (channel IS NULL OR channel IN ('1:1','group','email','calendar','system','infra')),
  source                 TEXT                                               -- the source that went stale
                           CHECK (source IS NULL OR source IN
                                  ('eventlog','sms','notification','calendar','ledger','infra','email')),

  -- 0..1, COMPUTED BY THE IMPORTER from the rubric below and stored, exactly like
  -- event.attention_score — never recomputed at query time. Stored (not derived)
  -- because it depends on `opened_at` vs an import-time clock and on whether the
  -- row could be linked; both are known only at insert.
  --
  --   contribution = base(severity) * recency(age_days) * linkable(?)
  --     base    : high 1.0 | medium 0.5 | info 0.0     (critical = 1.0)
  --     recency : exp(-age_days / 7)                   (half-life ~4.85 days)
  --     linkable: 1.0 if event_id IS NOT NULL, else 0.5
  --   age_days = (import_now - opened_at) / 86400
  -- The linkable penalty is deliberate and is NOT a flaw: an unlinkable conflict
  -- (silent channel, stale source) is weaker EVIDENCE than one you can point at,
  -- and halving it keeps the queue from being flooded by 126 unlinkable rows.
  attention_contribution REAL    NOT NULL DEFAULT 0.0
                           CHECK (attention_contribution >= 0.0 AND attention_contribution <= 1.0),

  title                  TEXT    NOT NULL,   -- one line, UI-ready
  detail                 TEXT,
  -- NOT UTC. Same writer as events.recorded_at (`elog.py: now() -> datetime.now().isoformat()`),
  -- so this is naive local wall clock carrying a `Z` it did not earn. Verified by C against
  -- `ingest.log`, whose run stamps do carry a real `-06:00`. `opened_at` is kept verbatim as
  -- the upstream evidence pointer; `opened_at_utc` is the sortable, corrected instant.
  opened_at              TEXT    NOT NULL,
  opened_at_utc          TEXT    NOT NULL
                           CHECK (opened_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  due_at                 TEXT,               -- commitment_due_passed: the commitment's deadline
  due_at_utc             TEXT
                           CHECK (due_at_utc IS NULL OR due_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  time_basis             TEXT NOT NULL DEFAULT 'unknown'
                           CHECK (time_basis IN ('utc','local_naive','unknown')),
  tz_offset_minutes      INTEGER CHECK (tz_offset_minutes IS NULL
                                        OR (tz_offset_minutes BETWEEN -840 AND 840)),
  -- Same rule as `event`: upstream `conflicts.found_at` is '2026-10-27T16:29:07' with no
  -- suffix. An importer that stores it as '...T16:29:07Z' has fabricated a UTC claim.
  -- (Enforcing CHECK is at the END of this table.)
  -- NULL = open. NOTE: all 730 upstream conflicts are unresolved and there is NO
  -- engagement or dismissal signal anywhere in the data. We do not invent one:
  -- `resolved_at`/`resolution` are written by the APP when the user acts, and they
  -- start NULL for every imported row. Until the app has been used for a while,
  -- this column carries no information.
  resolved_at            TEXT,
  resolution             TEXT
                           CHECK (resolution IS NULL OR resolution IN
                                  ('replied','dismissed','paid','acknowledged','corrected','superseded')),
  -- DISMISSAL, distinct from RESOLUTION. A dismissed conflict is one the person chose
  -- not to act on; a resolved one is one that was replied to / paid / corrected. They
  -- are separate columns on purpose: collapsing dismissal into resolution would destroy
  -- the only real engagement signal this table will ever carry, and the queue must stop
  -- showing dismissed rows without pretending they were settled.
  -- (Added 2026-11-03 because docs/16 §3 promised `POST /dismiss {"kind":"conflict"}`
  -- and this column did not exist — 737 of the 904 queue rows were undismissable.)
  ignored_at             TEXT,
  pillar                 TEXT,
  pillar_source          TEXT,
  created_at             TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK (length(dedupe_key) > 0),
  -- a conflict must be about SOMETHING addressable
  CHECK (event_id IS NOT NULL OR channel IS NOT NULL OR source IS NOT NULL OR connection_id IS NOT NULL),
  -- NO INVENTED SUFFIX (same rule as `event`): upstream `conflicts.found_at` is
  -- '2026-10-27T16:29:07' with no suffix; storing it as '...T16:29:07Z' fabricates UTC.
  CHECK (time_basis <> 'local_naive' OR opened_at NOT GLOB '*Z'),
  CONSTRAINT conflict_pillar_ck
    CHECK (pillar IS NULL OR pillar IN ('faith_people','health','career','creative_learning','life_ops')),
  CONSTRAINT conflict_pillar_source_ck
    CHECK (pillar_source IS NULL OR pillar_source IN ('rule','llm','override')),
  CONSTRAINT conflict_pillar_pair_ck
    CHECK ((pillar IS NULL) = (pillar_source IS NULL))
) STRICT;

-- open conflicts, worst first — the queue's conflict feed.
-- `ignored_at IS NULL` is part of "open": a dismissed conflict leaves the queue
-- without being marked resolved, and the index has to agree with the view or the
-- queue silently re-grows every run.
CREATE INDEX conflict_open_idx
  ON conflict (attention_contribution DESC, opened_at_utc DESC)
  WHERE resolved_at IS NULL AND ignored_at IS NULL;
CREATE INDEX conflict_kind_idx  ON conflict (kind, opened_at_utc DESC);
CREATE INDEX conflict_event_idx ON conflict (event_id);
-- the unlinkable kinds: find the open conflicts about one channel or one source
CREATE INDEX conflict_channel_idx ON conflict (channel, opened_at_utc DESC) WHERE resolved_at IS NULL;
CREATE INDEX conflict_source_idx  ON conflict (source,  opened_at_utc DESC) WHERE resolved_at IS NULL;


-- =============================================================================
-- 5. brief / brief_topic / listen_history — the nightly briefing
-- =============================================================================
-- Daily brief storage, built cleanly over the normalized event readmodel
-- because the nightly job needs somewhere to land. Vocabulary stolen from
-- `brief_topic` (a user-tunable topic that shapes the briefing — better
-- than a free-text interests bag) and `listenHistory` (a first-class record of
-- what the user actually opened/listened to — this is the thing that makes a
-- briefing improve instead of stagnate).
--
-- ALL THREE OF THESE TABLES ARE BORN EMPTY, and that is by design, not by
-- accident. Measured upstream: events.db.reports = 0, report_claims = 0,
-- zkr.daily_reviews = 0, and there is nothing anywhere that resembles
-- brief_topic or listen_history. So all three are APP-WRITTEN and APPEND-ONLY:
-- no importer fills them, no importer deletes from them, and nothing in the read
-- model depends on them having rows.
--
--   brief          written by the nightly local-vLLM cron job; one row per day,
--                  superseded by a new brief_date rather than updated in place.
--   brief_topic    user-tunable; seeded with 4 defaults below, then user-owned.
--   listen_history append-only engagement log; INSERT only, never UPDATE.
--
-- The views are written to degrade gracefully when these are empty (they join and
-- sort, never INNER JOIN to a fact table), and validate_schema.py asserts all
-- three views return 0 rows cleanly on a completely empty database.
--
-- CAUTION on the urge to derive listens from notifications:
--   com.spotify.music appears as 46 notifications in funnel.db.
--   A NOTIFICATION IS NOT A LISTEN. It is proof an app posted something, nothing
--   more. Do not seed listen_history from the notification stream; it would fill
--   the one table that exists to measure real attention with a proxy for it.
--
-- `daily_reviews` in ~/.zkr/mathurin.db has this shape, exists, and is EMPTY.
-- Per docs/20 non-goals we write OUR row first and migrate later if the shape
-- proves out. Uploading into the evidence chain before the shape is settled is
-- how an overlay becomes a second source of truth.
--
-- NOTE: deliberately not STRICT (generated column) — see the header block.
CREATE TABLE brief (
  id             INTEGER PRIMARY KEY,
  brief_date     TEXT    NOT NULL,          -- 'YYYY-MM-DD', local calendar day; one brief per day
  -- LOCAL ON PURPOSE. This is "what day it is for the human" (America/Chicago), the one date in
  -- this schema that is not UTC, and it is not a bug to be fixed: derive it with ZoneInfo from the
  -- run instant, never by truncating a UTC string (a 01:00Z row belongs to yesterday evening here).
  -- The instants that fill it are in window_start_utc/window_end_utc below. docs/17 §3.
  generated_at   TEXT    NOT NULL,
  model          TEXT,                      -- local vLLM model id that wrote it (AGENTS.md rule 4)
  headline       TEXT    NOT NULL,          -- the one sentence the "Now" screen shows above the fold
  body           TEXT,                      -- markdown long form
  -- provenance -> the rows that produced it. A brief you cannot trace is a
  -- decorative paraphrase of data you do not believe yet (docs/20).
  event_ids      TEXT    NOT NULL DEFAULT '[]',   -- JSON array of event.id
  conflict_ids   TEXT    NOT NULL DEFAULT '[]',   -- JSON array of conflict.id
  -- The window this brief summarised, recorded rather than re-derivable.
  -- docs/17 §2: a brief over the open backlog is a guilt counter — the queue is 897 rows, 744 of
  -- them open conflicts (measured 2026-11-04T01:54:58Z). So each brief covers
  -- [previous published brief's window_end_utc, this run's now], and `window_start_utc` is a
  -- copy of our own previous window_end_utc (first run: now - 24 h, and the brief says so).
  -- Both sides are our own clock, so canonical UTC is not negotiable: same GLOB enforcement as
  -- every derived stamp in this schema, and the ordering check only works because the format is
  -- fixed-width — a naive stamp here would make a DST day look 1 h longer than it is.
  window_start_utc TEXT
                   CHECK (window_start_utc IS NULL
                          OR window_start_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  window_end_utc   TEXT    NOT NULL
                   CHECK (window_end_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  audio_path     TEXT,                      -- local TTS artifact path (VibeVoice / chatterbox_tts.py)
  audio_seconds  REAL,
  -- Written by the generator, NOT derived. It used to be
  --   GENERATED ALWAYS AS ((length(body) - length(replace(body,' ',''))) + 1) STORED
  -- with the comment "derived so it cannot drift". That claim was true of the formula and
  -- false of the meaning: it counts SPACES, so every word separated only by a newline is
  -- invisible to it and every run of spaces counts twice. On the live published body it
  -- read 349 while the body beside it has 366 words — a stored number that disagrees with
  -- the text printed next to it, which is the same defect class as the UI once printing
  -- "0 events, 0 conflicts". SQLite cannot count whitespace *runs* in an expression, so an
  -- exact word count has to come from the code that wrote the body; the guard is the CHECK
  -- below plus a validator check that the stored value equals len(body.split()).
  word_count     INTEGER NOT NULL DEFAULT 0 CHECK (word_count >= 0),
  status         TEXT    NOT NULL DEFAULT 'draft'
                   CHECK (status IN ('draft','published','failed')),
  created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK (json_valid(event_ids)),
  CHECK (json_valid(conflict_ids)),
  CHECK (length(brief_date) = 10),
  -- Table-level, so after every column definition (SQLite grammar; a parse error here names the
  -- NEXT column, not the constraint).
  CHECK (window_start_utc IS NULL OR window_end_utc > window_start_utc)
);
CREATE UNIQUE INDEX brief_day_uniq ON brief (brief_date);

-- (5) BRIEF — "latest brief" is the most-requested read of this table:
--         SELECT * FROM brief WHERE status='published' ORDER BY brief_date DESC LIMIT 1
--     brief_day_uniq already answers it; this index exists so the access pattern
--     has a NAMED index instead of silently borrowing another one's. It is
--     partial on status='published' because draft/failed rows are never served.
CREATE INDEX brief_latest_idx ON brief (brief_date DESC) WHERE status = 'published';

-- user-tunable topics that shape the brief
CREATE TABLE brief_topic (
  id           INTEGER PRIMARY KEY,
  slug         TEXT    NOT NULL UNIQUE,     -- stable handle: 'waiting','today','household','infra'
  label        TEXT    NOT NULL,            -- what the UI shows
  description  TEXT,                        -- instruction text handed to the brief generator
  -- where in the read model this topic pulls from, so a topic is testable, not vibes
  sources      TEXT    NOT NULL DEFAULT '[]',  -- JSON array of event.source values
  keywords     TEXT    NOT NULL DEFAULT '[]',  -- JSON array of match terms (local model now, FTS later)
  -- The detector's OWN vocabulary: conflict.kind values this topic covers. Added
  -- 2026-11-04 after measuring that a keyword *substring* hides ~40% of what a topic
  -- should see: in the live 24 h window `waiting` was source-eligible for 61 conflicts
  -- and its keywords ['reply','commitment','overdue'] let through 36 — including every
  -- `silent_1to1_channel`, which is one of the highest-signal proactive checks in the system
  -- (someone went quiet on you) and mentions none of those words.
  -- Semantics, binding on the generator: a conflict is eligible when it is
  -- source-eligible AND ANY of — kinds non-empty and kind ∈ kinds; keywords non-empty
  -- and a keyword matches the row text; both lists empty (no term filter at all).
  -- kinds is the primary route because it is a stable, enumerable identifier space the
  -- detector chose; keywords stay as the secondary route for text-only shapes.
  kinds        TEXT    NOT NULL DEFAULT '[]',  -- JSON array of conflict.kind values
  -- W-96 (PRJ-16): optional canonical life-goal pillar gate. When set, brief.py selects
  -- only events/conflicts whose `pillar` matches this slug; NULL preserves legacy behavior.
  pillar       TEXT
                 CONSTRAINT brief_topic_pillar_ck CHECK (pillar IS NULL OR pillar IN (
                   'faith_people','health','career','creative_learning','life_ops')),
  weight       REAL    NOT NULL DEFAULT 1.0 CHECK (weight >= 0.0 AND weight <= 1.0),  -- share of the brief
  max_items    INTEGER NOT NULL DEFAULT 3   CHECK (max_items >= 0),
  position     INTEGER NOT NULL DEFAULT 0,  -- ordering inside the brief
  enabled      INTEGER NOT NULL DEFAULT 1   CHECK (enabled IN (0,1)),
  created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK (json_valid(sources)),
  CHECK (json_valid(keywords)),
  CHECK (json_valid(kinds))
) STRICT;

-- W-96 (PRJ-16): Seed the 5 owner-confirmed calm life-goal pillars in canonical order.
-- Every pillar reads across all relevant sources gated deterministically by `pillar`,
-- and carries the detector's `kinds` vocabulary so conflicts route cleanly without keyword blindness.
INSERT INTO brief_topic (slug, label, description, sources, keywords, kinds, pillar, weight, max_items, position) VALUES
  ('faith_people',      'Faith & People',      'Spiritual growth, family, kids, school, church, and personal relationships.',
   '["sms","email","calendar","ledger","notification","eventlog"]', '[]',
   '["commitment_due_passed","silent_1to1_channel","correction_on_record","unexplained_event"]',
   'faith_people',      1.0, 3, 0),
  ('health',            'Health',              'Physical habits, workouts, sleep, medical/dental, energy, and therapy.',
   '["sms","email","calendar","ledger","notification","eventlog"]', '[]',
   '["commitment_due_passed","unexplained_event"]',
   'health',            0.9, 3, 1),
  ('career',            'Career',              'Work comms, projects, career growth, and job search.',
   '["sms","email","calendar","ledger","notification","eventlog"]', '[]',
   '["commitment_due_passed","unexplained_event"]',
   'career',            0.8, 3, 2),
  ('creative_learning', 'Creative & Learning', 'Creative projects, music, writing, and learning French.',
   '["sms","email","calendar","ledger","notification","eventlog"]', '[]',
   '["commitment_due_passed","unexplained_event"]',
   'creative_learning', 0.7, 2, 3),
  ('life_ops',          'Life Ops',            'Organization, bills/finance, errands, logistics, homelab, and feed health.',
   '["sms","email","calendar","ledger","notification","infra","eventlog"]', '[]',
   '["stale_source","commitment_due_passed","unexplained_event"]',
   'life_ops',          0.6, 3, 4);

-- What the user actually consumed (`listen_history`). First-class on purpose:
-- without feedback signals, briefings stagnate.
CREATE TABLE listen_history (
  id               INTEGER PRIMARY KEY,
  brief_id         INTEGER REFERENCES brief(id) ON DELETE CASCADE,
  brief_date       TEXT    NOT NULL,
  -- 'brief' = the whole thing; 'topic' = one section; 'event' = a card
  -- drill-down; 'audio' = the TTS artifact; 'crossref' = the calendar<->mail join
  target           TEXT    NOT NULL CHECK (target IN ('brief','topic','event','audio','crossref')),
  target_ref       TEXT,                    -- brief_topic.slug | event.id as text | crossref pair key
  started_at       TEXT    NOT NULL,
  ended_at         TEXT,
  seconds_listened REAL    CHECK (seconds_listened IS NULL OR seconds_listened >= 0),
  completion       REAL    CHECK (completion IS NULL OR (completion >= 0.0 AND completion <= 1.0)),
  skipped          INTEGER NOT NULL DEFAULT 0 CHECK (skipped IN (0,1)),
  device           TEXT,                    -- 'pwa' | 'android' | 'desktop'
  created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CHECK (ended_at IS NULL OR ended_at >= started_at)
) STRICT;

CREATE INDEX listen_recent_idx ON listen_history (started_at DESC);
CREATE INDEX listen_target_idx ON listen_history (target, target_ref, started_at DESC);


-- -----------------------------------------------------------------------------
-- debrief — Hermes' FINISHED debriefs, copied from the vault (W-45, ADR 0001)
-- -----------------------------------------------------------------------------
-- The morning report and the catch-up are the product the owner wants on the phone. Hermes
-- composes them and leaves each as a file in the Obsidian vault; `import_debriefs.py` reads
-- those files (read-only) at build time and this table is what `GET /debrief*` serves. The API
-- never reads the vault. A file with no usable text is not a row (the importer counts it).
--
--   kind          'morning' (Daily/<date>.md) | 'catchup' (catchup-archive/<date>[-evening]-script.txt)
--   slot          'morning' | 'afternoon' (the 14:45 catch-up) | 'evening' (W-47). A catch-up
--                 file names its slot; a morning report is always slot 'morning'.
--   debrief_date  the LOCAL calendar day the debrief is FOR (America/Chicago), as written in the
--                 file's own name. Deliberately not a `_utc` name and not a timestamp -- the same
--                 rule as brief.brief_date: never Date.parse it, never derive it from a UTC string.
--   written_at_utc  the file's mtime, an instant. A later edit of the file moves it; that is the
--                 only clock the vault gives us. It is NOT debrief_date's start of day.
--   source_path   vault-relative path: a POINTER to the evidence, never served by the API.
--   sections      JSON array of {"heading", "text"} -- `##` sections of a morning report, paragraphs
--                 of a catch-up script (heading derived from the paragraph's lead phrase).
--   chars         total characters of every section's `text`; written by the importer, checked
--                 against the JSON by import_debriefs.py's tests (SQL cannot sum a JSON array).
--   audio_path    local audio file for this debrief when one exists (morning reports only today;
--                 Hermes deletes the catch-up audio after delivery -- W-48). A path on THIS box:
--                 the API serves only `has_audio` until a streaming route exists.
--   audio_sections  W-52: where each section STARTS in that audio -- JSON [{"index", "start_s"}], one
--                 per section, in seconds from the start, non-decreasing (a section with nothing to
--                 speak shares the next one's start). Taken from the render's manifest, or estimated
--                 from the ogg's length for Hermes' own morning file. NULL when there is no audio or
--                 no usable length. `import_debriefs.py` checks every element (SQL cannot walk a JSON
--                 array in a CHECK); the CHECKs below hold the shape: an array, as long as `sections`,
--                 present only with audio and with a stated timing.
--   audio_section_timing  how those starts were made: 'estimated_by_characters' (proportional to the
--                 characters each section contributes to the spoken script) or 'snapped_to_pause'
--                 (that estimate moved to the nearest silence, speak.py). NULL exactly when
--                 audio_sections is. Never a claim of exactness: the lane is asked for one render.
--
-- `id` is a function of the key, like event.id (W-33): YYYYMMDD * 10 + slot code. It is written
-- explicitly by the importer, so a client holding an id across a rebuild still names the same
-- debrief, and the CHECK refuses an id that disagrees with its own key. Constraints are NAMED so
-- a refusal says which promise was broken (validate_schema.py asserts on the name, W-36).
--
-- Table-level CHECKs come after every column (SQLite grammar). `date(x) IS x` rather than `=`:
-- date() of a month 13 or a day 32 is NULL, and a CHECK that evaluates to NULL PASSES; a Feb 30
-- is not NULL but rolls over to Mar 2 (measured on 3.45.1), which only a comparison catches.
CREATE TABLE debrief (
  id             INTEGER PRIMARY KEY,
  kind           TEXT    NOT NULL,
  slot           TEXT    NOT NULL,
  debrief_date   TEXT    NOT NULL,
  written_at_utc TEXT    NOT NULL,
  source_path    TEXT    NOT NULL,
  sections       TEXT    NOT NULL,
  chars          INTEGER NOT NULL,
  audio_path     TEXT,
  audio_sections TEXT,
  audio_section_timing TEXT,
  created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CONSTRAINT debrief_kind_ck CHECK (kind IN ('morning','catchup')),
  CONSTRAINT debrief_slot_ck CHECK (slot IN ('afternoon','evening','morning')),
  CONSTRAINT debrief_kind_slot_ck CHECK ((kind = 'morning') = (slot = 'morning')),
  CONSTRAINT debrief_date_ck CHECK (debrief_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    AND date(debrief_date) IS debrief_date),
  CONSTRAINT debrief_written_utc_ck CHECK (written_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CONSTRAINT debrief_sections_json_ck CHECK (json_valid(sections)
                                             AND json_type(sections) = 'array'
                                             AND json_array_length(sections) >= 1),
  CONSTRAINT debrief_chars_ck CHECK (chars > 0),
  CONSTRAINT debrief_source_path_ck CHECK (length(source_path) > 0),
  CONSTRAINT debrief_id_ck CHECK (id = CAST(replace(debrief_date, '-', '') AS INTEGER) * 10
                                       + CASE slot WHEN 'morning' THEN 1 WHEN 'afternoon' THEN 2 ELSE 3 END),
  CONSTRAINT debrief_audio_timing_ck CHECK (audio_section_timing IS NULL
                                            OR audio_section_timing IN ('estimated_by_characters','snapped_to_pause')),
  CONSTRAINT debrief_audio_pair_ck CHECK ((audio_sections IS NULL) = (audio_section_timing IS NULL)),
  CONSTRAINT debrief_audio_sections_ck CHECK (audio_sections IS NULL
                                              OR (audio_path IS NOT NULL
                                                  AND json_valid(audio_sections)
                                                  AND json_type(audio_sections) = 'array'
                                                  AND json_array_length(audio_sections) = json_array_length(sections)
                                                  AND json_type(audio_sections, '$[0].start_s') IN ('integer','real')
                                                  AND json_extract(audio_sections, '$[0].start_s') = 0)),
  CONSTRAINT debrief_key_uniq UNIQUE (kind, debrief_date, slot)
) STRICT;

-- "the newest debriefs" -- /debrief/latest's selection and the per-day lookup both read this.
CREATE INDEX debrief_latest_idx ON debrief (debrief_date DESC, written_at_utc DESC);


-- -----------------------------------------------------------------------------
-- debrief_ask_set / debrief_ask — what a debrief ASKS of the reader (W-53)
-- -----------------------------------------------------------------------------
-- `readmodel/asks.py` (its own timer; a LOCAL model; never the build) reads a debrief and leaves
-- `readmodel/asks/<kind>-<slot>-<date>.json`. `import_debriefs.py` loads a file ONLY when its
-- `text_sha256` still matches the debrief's current text, re-checks every ask, and writes:
--
--   debrief_ask_set  one row per debrief WHOSE ASKS WERE READ -- so "read, and it asks nothing" (a row
--                    with ask_count 0) is different from "not read yet" (no row). The API serves the
--                    first as `asks_extracted: true, asks: []` and the second as `asks_extracted: false`.
--   debrief_ask      one row per ask. `ask_id` = first 16 hex chars of sha256(key, section_index, quote):
--                    a function of the ask, so it is the same after every rebuild and re-extraction.
--                    `quote` is a verbatim substring of sections[section_index].text -- SQL cannot see
--                    into the JSON, so the importer checks it (and its tests prove it).
--
-- The ANSWERS are not here: this file is recreated every 15 minutes. They live in `readmodel/answers.db`,
-- which the API appends to (docs/16 `POST /debrief/ask`) and no build touches.
CREATE TABLE debrief_ask_set (
  debrief_id       INTEGER PRIMARY KEY REFERENCES debrief(id) ON DELETE CASCADE,
  text_sha256      TEXT    NOT NULL,
  model            TEXT    NOT NULL,
  extracted_at_utc TEXT    NOT NULL,
  ask_count        INTEGER NOT NULL,
  CONSTRAINT debrief_ask_set_sha_ck CHECK (length(text_sha256) = 64 AND text_sha256 NOT GLOB '*[^0-9a-f]*'),
  CONSTRAINT debrief_ask_set_utc_ck CHECK (extracted_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CONSTRAINT debrief_ask_set_count_ck CHECK (ask_count >= 0)
) STRICT;

CREATE TABLE debrief_ask (
  ask_id        TEXT    PRIMARY KEY,
  debrief_id    INTEGER NOT NULL REFERENCES debrief_ask_set(debrief_id) ON DELETE CASCADE,
  ordinal       INTEGER NOT NULL,
  section_index INTEGER NOT NULL,
  quote         TEXT    NOT NULL,
  kind          TEXT    NOT NULL,
  prompt        TEXT    NOT NULL,
  repeats_ask_id TEXT   REFERENCES debrief_ask(ask_id) ON DELETE SET NULL,   -- W-56, see below
  pillar        TEXT,
  pillar_source TEXT,
  CONSTRAINT debrief_ask_id_ck CHECK (length(ask_id) = 16 AND ask_id NOT GLOB '*[^0-9a-f]*'),
  CONSTRAINT debrief_ask_kind_ck CHECK (kind IN ('do','reply','confirm','answer')),
  CONSTRAINT debrief_ask_section_ck CHECK (section_index >= 0),
  CONSTRAINT debrief_ask_ordinal_ck CHECK (ordinal >= 0),
  CONSTRAINT debrief_ask_quote_ck CHECK (length(quote) > 0),
  CONSTRAINT debrief_ask_prompt_ck CHECK (length(prompt) > 0),
  CONSTRAINT debrief_ask_repeats_ck CHECK (repeats_ask_id IS NULL OR
    (length(repeats_ask_id) = 16 AND repeats_ask_id NOT GLOB '*[^0-9a-f]*' AND repeats_ask_id <> ask_id)),
  CONSTRAINT debrief_ask_pillar_ck
    CHECK (pillar IS NULL OR pillar IN ('faith_people','health','career','creative_learning','life_ops')),
  CONSTRAINT debrief_ask_pillar_source_ck
    CHECK (pillar_source IS NULL OR pillar_source IN ('rule','llm','override')),
  CONSTRAINT debrief_ask_pillar_pair_ck
    CHECK ((pillar IS NULL) = (pillar_source IS NULL)),
  CONSTRAINT debrief_ask_order_uniq UNIQUE (debrief_id, ordinal)
) STRICT;
CREATE INDEX debrief_ask_by_debrief_idx ON debrief_ask (debrief_id, ordinal);
CREATE INDEX debrief_ask_repeats_idx ON debrief_ask (repeats_ask_id) WHERE repeats_ask_id IS NOT NULL;

-- W-56 `repeats_ask_id`: the EARLIER ask this one repeats (readmodel/reasks.py's rule, made by the importer once
-- every ask of the build is in), or NULL. Three things are enforced here and not left to the importer:
--   * it is an ask that exists (the FOREIGN KEY), and when that ask leaves the read model the link goes to NULL
--     (ON DELETE SET NULL) -- a link is dropped, never left dangling;
--   * it is not the ask itself, and has the shape of an ask id (the CHECK);
--   * its debrief was written STRICTLY EARLIER than this ask's (the two triggers: SQLite cannot say that in a
--     CHECK, which cannot see another row). Same debrief, or a later one, is refused -- by NAME in the message.
-- A link the OWNER broke is not stored here at all: it lives in `answers.db` (`link_break`), which no build
-- recreates, and the importer simply writes no link for that ask.
CREATE TRIGGER debrief_ask_repeats_earlier_ins BEFORE INSERT ON debrief_ask
WHEN NEW.repeats_ask_id IS NOT NULL
 AND EXISTS (SELECT 1 FROM debrief_ask t WHERE t.ask_id = NEW.repeats_ask_id)
 AND NOT EXISTS (SELECT 1 FROM debrief_ask t JOIN debrief td ON td.id = t.debrief_id
                 JOIN debrief nd ON nd.id = NEW.debrief_id
                 WHERE t.ask_id = NEW.repeats_ask_id AND td.written_at_utc < nd.written_at_utc)
BEGIN SELECT RAISE(ABORT, 'debrief_ask_repeats_earlier: an ask can only repeat an ask of an earlier debrief'); END;
CREATE TRIGGER debrief_ask_repeats_earlier_upd BEFORE UPDATE OF repeats_ask_id, debrief_id ON debrief_ask
WHEN NEW.repeats_ask_id IS NOT NULL
 AND EXISTS (SELECT 1 FROM debrief_ask t WHERE t.ask_id = NEW.repeats_ask_id)
 AND NOT EXISTS (SELECT 1 FROM debrief_ask t JOIN debrief td ON td.id = t.debrief_id
                 JOIN debrief nd ON nd.id = NEW.debrief_id
                 WHERE t.ask_id = NEW.repeats_ask_id AND td.written_at_utc < nd.written_at_utc)
BEGIN SELECT RAISE(ABORT, 'debrief_ask_repeats_earlier: an ask can only repeat an ask of an earlier debrief'); END;


-- =============================================================================
-- 6. source_health / ingest_run — collection telemetry (the trust signal)
-- =============================================================================
-- Two different questions, two tables:
--   source_health — "is this collector trustworthy RIGHT NOW, and where are its
--                   holes?"  Mirrors upstream events.source_health (2 rows): the
--                   honest-admission table.
--   ingest_run    — "what happened the last time the importer ran?"
--
-- Together they are what lets every screen say "SMS collector last ran 03:12,
-- RCS is not covered" instead of rendering an empty evening. docs/20: this is the
-- feature that decides whether the overlay is trusted enough to depend on. No
-- typical commercial product did it, because they had no incentive to admit
-- gaps.

CREATE TABLE source_health (
  id                       INTEGER PRIMARY KEY,
  connection_id            INTEGER NOT NULL REFERENCES connection(id) ON DELETE CASCADE,
  source                   TEXT    NOT NULL          -- which event.source this describes
                             CHECK (source IN ('eventlog','sms','notification','calendar','ledger','infra','email')),
  visibility               TEXT    NOT NULL DEFAULT 'full'
                             CHECK (visibility IN ('full','partial','none')),
  coverage_start           TEXT,                     -- ISO-8601 UTC: oldest row we hold
  coverage_end             TEXT,                     -- ISO-8601 UTC: newest row we hold
  rows_visible             INTEGER NOT NULL DEFAULT 0,
  expected_cadence_seconds INTEGER,                  -- how stale is too stale
  last_row_at              TEXT,                     -- newest upstream occurred_at seen
  staleness_seconds        INTEGER,                  -- computed AT IMPORT, not at query time
  caveat                   TEXT,                     -- the human-readable admission shown in the UI
  checked_at               TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  UNIQUE (connection_id, source),
  -- These are DERIVED AGGREGATES over `event.occurred_at_utc`, not upstream witnesses, so
  -- they carry the fixed-width UTC contract with no raw escape hatch. import_sms.py used to
  -- take MIN/MAX of the RAW column, which published a local wall clock into
  -- coverage_start/coverage_end/last_row_at for the SMS connection — sitting beside every
  -- other connection's genuine UTC window, indistinguishable, and forwarded verbatim by
  -- GET /infra into `window_end`. MIN/MAX over mixed-format TEXT is also lexicographic, so
  -- it mis-picks across DST. NULL means "no measured window for this connection" (true for
  -- a connector in error); a naive stamp wearing a UTC column name is not an answer.
  CHECK (coverage_start IS NULL OR coverage_start GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (coverage_end   IS NULL OR coverage_end   GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (last_row_at    IS NULL OR last_row_at    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z')
) STRICT;

INSERT INTO source_health (connection_id, source, visibility, expected_cadence_seconds, caveat) VALUES
  ((SELECT id FROM connection WHERE name='eventlog'),     'eventlog',     'full',    86400, 'Append-only spine: corrections supersede, nothing is deleted.'),
  ((SELECT id FROM connection WHERE name='sms-sync'),     'sms',          'partial', 900,   'RCS 1:1 threads never arrive. A quiet SMS day may be the collector, not the day.'),
  ((SELECT id FROM connection WHERE name='notification'), 'notification', 'partial', 3600,  'Funnel retains ~3 days only. Anything older is gone, not absent.'),
  ((SELECT id FROM connection WHERE name='eventlog'),     'calendar',     'partial', 3600,  'ROLLING WINDOW ONLY (--back 2 --fwd 14): nothing older than ~2 days before the run exists, and no history is backfillable. Match calendar actors to people through the person table, never by copying the name.'),
  ((SELECT id FROM connection WHERE name='eventlog'),     'ledger',       'full',    86400, 'Household ledger ingested from events.db.'),
  ((SELECT id FROM connection WHERE name='infra'),        'infra',        'full',    3600,  'Script-driven probes: a FAILED probe is a missing row, not a healthy one.'),
  ((SELECT id FROM connection WHERE name='email'),        'email',        'partial', NULL,  'Email is not in events.db today — only truncated notification text arrives until a mailbox reader lands.');

-- One row per importer execution: the heartbeat the Infra screen renders, and
-- the idempotency audit trail. rows_in vs rows_upserted is the proof that
-- dedupe_key works — a second run over the same window must upsert ~0 and skip ~0.
CREATE TABLE ingest_run (
  id             INTEGER PRIMARY KEY,
  connection_id  INTEGER REFERENCES connection(id) ON DELETE SET NULL,
  source         TEXT    NOT NULL
                   -- 'lifeos' is NOT an upstream collector: it is this layer reporting on its
                   -- own scheduled work, so a broken generator stops being indistinguishable
                   -- from a quiet day. rows_in/rows_upserted are honestly 0 there; the signal
                   -- is ok/error. Deliberately kept in this table rather than invented as a
                   -- new one, because "when did a job last run, and did it work" is already
                   -- this table's meaning. source_health is NOT written for 'lifeos' — there
                   -- is no collector freshness to claim, only run outcomes.
                   --
                   -- 'debriefs' (W-45) is import_debriefs.py's heartbeat: it reads the vault, not an
                   -- event store, so it has a run row (Infra's "last ran") but NO `source_health`
                   -- row -- that table's `source` is an `event.source`, and a debrief is not an event.
                   CHECK (source IN ('eventlog','sms','notification','calendar','ledger','infra','email','lifeos','debriefs')),
  started_at     TEXT    NOT NULL,
  finished_at    TEXT,
  rows_in        INTEGER NOT NULL DEFAULT 0,   -- rows read upstream
  rows_upserted  INTEGER NOT NULL DEFAULT 0,   -- rows inserted or updated here
  rows_skipped   INTEGER NOT NULL DEFAULT 0,   -- no valid dedupe_key / unparseable
  ok             INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0,1)),
  error          TEXT,
  -- what the importer believed about its own window; lets a later run detect a hole
  window_start   TEXT,
  window_end     TEXT,
  -- the funnel's reserved-but-unwritten Phase-2 columns (docs/00 §3), computed
  -- by US per run: how many rows the classifier actually decided, and when.
  triaged_rows   INTEGER NOT NULL DEFAULT 0,
  undecided_rows INTEGER NOT NULL DEFAULT 0,
  decided_at     TEXT,
  pushed         INTEGER NOT NULL DEFAULT 0 CHECK (pushed IN (0,1)),  -- batch pushed to ntfy/phone
  collector_ver  TEXT,
  CHECK (finished_at IS NULL OR finished_at >= started_at),
  -- Same rule as source_health: every stamp on this table is either our own clock or a
  -- MIN/MAX over `occurred_at_utc`. `started_at`/`finished_at`/`decided_at` are ours
  -- (always UTC); `window_start`/`window_end` are derived from the corrected column, so
  -- there is no legitimate way for a naive stamp to belong here.
  CHECK (started_at    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (finished_at   IS NULL OR finished_at   GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (window_start  IS NULL OR window_start  GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'),
  CHECK (window_end    IS NULL OR window_end    GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z')
) STRICT;

-- "last N runs per connection" — the Infra tile query
CREATE INDEX ingest_recent_idx ON ingest_run (connection_id, started_at DESC);
CREATE INDEX ingest_source_idx ON ingest_run (source, started_at DESC);


-- -----------------------------------------------------------------------------
-- meta — provenance of THIS build, so staleness is detectable instead of anecdotal
-- -----------------------------------------------------------------------------
-- Added 2026-11-03 after a real incident: the read model was rebuilt, the schema was
-- amended minutes later, and the on-disk DB quietly kept serving the OLD view shape
-- (no conflict clock columns, 15-column v_inbox). Nothing in the file said which
-- revision it was, so the only way to find out was to PRAGMA it by hand — and a
-- consumer would have served those stale shapes while reporting itself healthy.
--   schema_sha256 : sha256 of the schema.sql that produced this file
--   built_at      : when build.sh finished
--   built_by      : which importers ran (their own version stamps)
-- A consumer that sees a mismatch with the schema.sql on disk must say so in
-- data_notes and must not claim the read model is current.
CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;


-- =============================================================================
-- 7. VIEWS
-- =============================================================================

-- -----------------------------------------------------------------------------
-- v_inbox — "Waiting on me": the app's opening move (screen #1, built first).
-- -----------------------------------------------------------------------------
-- A row is in the queue if EITHER it has an action attached and the user has not
-- dismissed it, OR an open conflict points at it. The two arms are genuinely
-- different things and are unioned rather than blended:
--   * event.has_action is a PER-ROW flag — "this message asks something of you".
--   * conflict is a CROSS-ROW detector — "this channel went silent" (a
--     silent_1to1_channel has no single owning row by definition).
-- Conflict-only rows therefore surface with event_id NULL and their
-- title/detail promoted into the display columns, so the screen still gets ONE
-- uniform shape (event_id, conflict_id, origin, score, band, who, why).
--
-- `band` comes from the GENERATED attention_band column on arm (a) and from the
-- mirrored bucket expression on arm (b) — the two must stay identical, which is
-- why both are listed one above the other here.
CREATE VIEW v_inbox AS
  WITH base AS (
  -- (a) events that asked something of you
  SELECT
    e.id                                                     AS event_id,
    NULL                                                     AS conflict_id,
    'event'                                                  AS origin,
    e.source                                                 AS source,
    e.channel                                                AS channel,
    e.occurred_at                                            AS occurred_at,
    -- SORT AND DISPLAY THIS, not occurred_at. Same contract as v_timeline: the raw
    -- column mixes clocks across sources (see docs/16 §4.1).
    e.occurred_at_utc                                          AS occurred_at_utc,
    e.time_basis                                               AS time_basis,
    e.attention_score                                        AS attention_score,
    e.attention_band                                         AS band,
    e.tier                                                   AS tier,
    e.has_action                                             AS has_action,
    e.thread_key                                             AS thread_key,
    e.title                                                  AS title,
    e.summary                                                AS summary,
    0                                                        AS is_conflict,
    COALESCE(
      (SELECT p.display_name FROM person p
        WHERE p.id = CAST(json_extract(e.participants, '$[0]') AS INTEGER)),
      e.title)                                               AS who,
    e.pillar                                                 AS pillar,
    e.pillar_source                                          AS pillar_source,
    -- inputs to the display columns below (x_ = not part of the view's contract)
    NULL                                                     AS x_kind,
    NULL                                                     AS x_detail,
    NULL                                                     AS x_csource,
    NULL                                                     AS x_opened_utc,
    e.title                                                  AS x_ev_title,
    e.raw                                                    AS x_raw,
    e.body                                                   AS x_body
  FROM event e
  WHERE e.ignored_at IS NULL
    AND e.has_action = 1
  UNION ALL
  -- (b) open conflicts, whether or not a single event owns them
  SELECT
    c.event_id                                               AS event_id,
    c.id                                                     AS conflict_id,
    'conflict'                                               AS origin,
    COALESCE(e.source, 'eventlog')                           AS source,
    e.channel                                                AS channel,
    COALESCE(c.due_at, c.opened_at)                          AS occurred_at,
    -- The conflict arm's clock is the DETECTOR's, not the event's: when the detector
    -- fired (or the commitment's deadline), a different quantity from when the thing
    -- happened. Zone-corrected the same way (upstream wrote it naive local), but NOT
    -- interchangeable with the linked event's occurred_at_utc — measured 0/737 conflicts
    -- have the two equal. Consumers needing the event's instant must follow event_id.
    COALESCE(c.due_at_utc, c.opened_at_utc)                  AS occurred_at_utc,
    c.time_basis                                             AS time_basis,
    c.attention_contribution                                 AS attention_score,
    CASE                                                     -- must mirror event.attention_band
      WHEN c.attention_contribution >= 0.70 THEN 'now'
      WHEN c.attention_contribution >= 0.45 THEN 'today'
      WHEN c.attention_contribution >= 0.25 THEN 'soon'
      WHEN c.attention_contribution >= 0.10 THEN 'fyi'
      ELSE 'noise'
    END                                                      AS band,
    CASE c.severity
      WHEN 'critical' THEN 'now'
      WHEN 'high'     THEN 'now'
      WHEN 'medium'   THEN 'today'
      ELSE                 'soon'
    END                                                      AS tier,
    1                                                        AS has_action,
    e.thread_key                                             AS thread_key,
    c.title                                                  AS title,
    c.detail                                                 AS summary,
    1                                                        AS is_conflict,
    p.display_name                                           AS who,
    c.pillar                                                 AS pillar,
    c.pillar_source                                          AS pillar_source,
    c.kind                                                   AS x_kind,
    c.detail                                                 AS x_detail,
    c.source                                                 AS x_csource,
    c.opened_at_utc                                          AS x_opened_utc,
    e.title                                                  AS x_ev_title,   -- the LINKED event's
    e.raw                                                    AS x_raw,
    NULL                                                     AS x_body
  FROM conflict c
  LEFT JOIN event  e ON e.id = c.event_id
  LEFT JOIN person p ON p.id = c.person_id
  -- Open means: not resolved by an action AND not dismissed. Without the second
  -- half, POST /dismiss on a conflict would be a write with no visible effect.
  WHERE c.resolved_at IS NULL
    AND c.ignored_at  IS NULL
  ),
  -- ---------------------------------------------------------------------------
  -- THE WORDS ON THE ROW (W-40). Rule 1: the choice of text is made HERE, once, at build,
  -- not in the API and not in the client. Five columns, all derived from the row's own
  -- data, none from the detector's clock:
  --   display_title    what it is, in a person's words
  --   display_line     one line under it (NULL = nothing honest to say)
  --   waiting_since_utc the instant it has been waiting FROM (NULL = not known; never the
  --                    detector's clock — a conflict is re-raised every few minutes)
  --   label            a one-or-two-word chip
  --   display_why      one plain sentence of why it is here (the opened row leads with it)
  -- None of them may carry `#123`, an ISO stamp, a hex hash, the word "conflict" or a
  -- snake_case kind; validate_schema.py §11 walks every row and fails on any.
  -- Stage 1: tidy the text inputs (a row's own words are one line), find the raw inputs.
  s1 AS (
    SELECT base.*,
           trim(replace(replace(base.title,      char(10), ' '), char(13), ' '))  AS t1,
           trim(replace(replace(base.summary,    char(10), ' '), char(13), ' '))  AS s1,
           trim(replace(replace(base.x_ev_title, char(10), ' '), char(13), ' '))  AS evt1,
           -- A notification's `summary` is the importer's own coordinate, "<package_class>: <package>"
           -- (measured 2026-11-14: 94 of 94 action-flagged notifications), never the message; the
           -- message is `body`. So a notification's words come from title + body, and any
           -- summary that is such a dump (a snake_case prefix before a colon, or a package id)
           -- is treated as no summary at all.
           trim(replace(replace(base.x_body,     char(10), ' '), char(13), ' '))  AS b1,
           NULLIF(trim(json_extract(base.x_raw, '$.app_name')), '')                AS app_name,
           -- commitment_due_passed: the deadline is STRUCTURED on the linked commitment event
           -- (raw.meta.due, naive America/Chicago wall clock) and only repeated in the
           -- detector's prose; the structured value wins, the prose is the fallback.
           CASE WHEN instr(base.summary, ':') > 1
                 AND substr(base.summary, 1, instr(base.summary, ':') - 1) NOT GLOB '*[^a-z0-9_]*'
                 AND substr(base.summary, 1, instr(base.summary, ':') - 1) GLOB '*_*'
                  OR base.summary GLOB '*com.[a-z]*.[a-z]*'
                THEN 1 ELSE 0 END                                                  AS s_is_dump,
           CASE WHEN base.x_kind = 'commitment_due_passed'
                THEN json_extract(base.x_raw, '$.meta.due') END                    AS due_meta,
           CASE WHEN base.x_kind = 'commitment_due_passed' AND instr(base.x_detail, ' due ') > 0
                THEN substr(base.x_detail, instr(base.x_detail, ' due ') + 5, 19) END AS due_text,
           -- silent_1to1_channel has no person_id; its prose is "<Name> (<handle>): ...".
           -- ONE strict pattern: the text before the first " (" , 2..40 chars, starting with a
           -- capital and made only of letters, spaces, apostrophes, dots and hyphens, and the
           -- handle's closing "): " must follow. Anything else is NOT a name (-> NULL).
           CASE WHEN base.x_kind = 'silent_1to1_channel'
                 AND instr(base.x_detail, ' (') BETWEEN 3 AND 41
                 AND instr(base.x_detail, '): ') > instr(base.x_detail, ' (')
                 AND substr(base.x_detail, 1, instr(base.x_detail, ' (') - 1) GLOB '[A-Z]*'
                 AND substr(base.x_detail, 1, instr(base.x_detail, ' (') - 1)
                       NOT GLOB '*[^A-Za-z ''’.-]*'
                THEN substr(base.x_detail, 1, instr(base.x_detail, ' (') - 1) END  AS silent_name,
           -- "... has been silent 123d ..." -> 123 (1..4 digits, then the letter d)
           CASE WHEN base.x_kind = 'silent_1to1_channel'
                     AND instr(base.x_detail, 'has been silent ') > 0
                THEN substr(base.x_detail, instr(base.x_detail, 'has been silent ') + 16, 6) END AS silent_raw
    FROM base
  ),
  -- Stage 1b: which of those texts may be shown. They are other people's words (a message, a
  -- subject, a commitment someone wrote), and the row's rule is that no title or line carries
  -- a record number (#123), a date stamp, a snake_case identifier or the word "conflict". A
  -- text that trips it is NOT shown (the row falls back to a plainer title / no line); it is
  -- never rewritten. A hex hash is not gated here (GLOB cannot tell a hash from the word
  -- "decade"; measured 0 on the 2026-11-14 build) — validate_schema.py §11's guard still fails
  -- on one, so it would be seen, not shipped silently.
  sb AS (
    SELECT s1.*,
           COALESCE(t1 GLOB '*#[0-9]*'
                OR t1 GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                OR t1 GLOB '*[a-z]_[a-z0-9]*'
                OR lower(t1) LIKE '%conflict%', 0) AS t_bad,
           COALESCE(s1 GLOB '*#[0-9]*'
                OR s1 GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                OR s1 GLOB '*[a-z]_[a-z0-9]*'
                OR lower(s1) LIKE '%conflict%', 0) AS s_bad,
           COALESCE(b1 GLOB '*#[0-9]*'
                OR b1 GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                OR b1 GLOB '*[a-z]_[a-z0-9]*'
                OR lower(b1) LIKE '%conflict%', 0) AS b_bad,
           COALESCE(evt1 GLOB '*#[0-9]*'
                OR evt1 GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                OR evt1 GLOB '*[a-z]_[a-z0-9]*'
                OR lower(evt1) LIKE '%conflict%', 0) AS evt_bad
    FROM s1
  ),
  -- Stage 2: validate the two parsed instants and numbers.
  s2 AS (
    SELECT sb.*,
           CASE WHEN length(due_meta) = 19
                 AND due_meta GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                 AND datetime(replace(due_meta, 'T', ' ')) IS NOT NULL
                THEN replace(due_meta, 'T', ' ')
                WHEN length(due_text) = 19
                 AND due_text GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                 AND datetime(replace(due_text, 'T', ' ')) IS NOT NULL
                THEN replace(due_text, 'T', ' ') END                              AS due_local,
           CASE WHEN silent_raw GLOB '[0-9]d*'            THEN CAST(substr(silent_raw, 1, 1) AS INTEGER)
                WHEN silent_raw GLOB '[0-9][0-9]d*'       THEN CAST(substr(silent_raw, 1, 2) AS INTEGER)
                WHEN silent_raw GLOB '[0-9][0-9][0-9]d*'  THEN CAST(substr(silent_raw, 1, 3) AS INTEGER)
                WHEN silent_raw GLOB '[0-9][0-9][0-9][0-9]d*' THEN CAST(substr(silent_raw, 1, 4) AS INTEGER)
                END                                                               AS silent_days,
           (SELECT value FROM meta WHERE key = 'built_at')                        AS built_at
    FROM sb
  ),
  -- Stage 3: the deadline as a UTC instant. due_local is America/Chicago wall clock; the
  -- offset is the US rule (CDT -5 h from the second Sunday of March 02:00 to the first Sunday
  -- of November 02:00, CST -6 h otherwise), computed per row — SQLite has no zone database.
  -- validate_schema.py §11 checks this expression against zoneinfo across 2025-2030,
  -- including the hours either side of both transitions.
  s3 AS (
    SELECT s2.*,
           CASE WHEN due_local IS NOT NULL THEN
             strftime('%Y-%m-%dT%H:%M:%SZ', due_local,
               CASE WHEN due_local >= datetime(date(substr(due_local, 1, 4) || '-03-01',
                                                    'weekday 0', '+7 days') || ' 02:00:00')
                     AND due_local <  datetime(date(substr(due_local, 1, 4) || '-11-01',
                                                    'weekday 0') || ' 02:00:00')
                    THEN '+5 hours' ELSE '+6 hours' END)
           END                                                                    AS due_utc
    FROM s2
  )
  SELECT
    event_id, conflict_id, origin, source, channel, occurred_at, occurred_at_utc, time_basis,
    attention_score, band, tier, has_action, thread_key, title, summary, is_conflict, who,
    pillar, pillar_source,

    -- display_title -------------------------------------------------------------------
    CASE x_kind
      WHEN 'commitment_due_passed' THEN
        COALESCE(CASE WHEN evt_bad = 0 THEN NULLIF(evt1, '') END, 'A commitment is past its due time')
      WHEN 'silent_1to1_channel' THEN
        CASE WHEN silent_name IS NOT NULL THEN silent_name || ': your texts have gone quiet'
             ELSE 'A text thread has gone quiet' END
      WHEN 'unexplained_event' THEN COALESCE(CASE WHEN evt_bad = 0 THEN NULLIF(evt1, '') END, 'A calendar event')
      WHEN 'correction_on_record' THEN 'An earlier record was corrected'
      WHEN 'stale_source' THEN
        CASE x_csource WHEN 'sms' THEN 'Your texts' WHEN 'email' THEN 'Your email'
          WHEN 'notification' THEN 'Your notifications' WHEN 'calendar' THEN 'Your calendar'
          WHEN 'ledger' THEN 'Your ledger' WHEN 'infra' THEN 'Infrastructure status'
          WHEN 'eventlog' THEN 'The event log' ELSE 'A data feed' END || ' may be out of date'
      ELSE
        CASE
          WHEN is_conflict = 1 THEN 'Something needs a look'
          WHEN source = 'notification' THEN
            COALESCE(app_name, 'Notification') || ': ' ||
            COALESCE(CASE WHEN length(t1) >= 3 AND t_bad = 0 THEN t1 END,
                     CASE WHEN length(b1) >= 1 AND b_bad = 0 THEN b1 END, 'new notification')
          WHEN source = 'sms' THEN
            CASE WHEN length(COALESCE(who, '')) >= 1 THEN 'Text from ' || who ELSE 'A text is waiting' END
          ELSE COALESCE(CASE WHEN t_bad = 0 THEN NULLIF(t1, '') END, 'Something is waiting')
        END
    END AS display_title,

    -- display_line --------------------------------------------------------------------
    CASE x_kind
      WHEN 'commitment_due_passed' THEN
        CASE WHEN due_local IS NULL THEN 'Past its due time'
          ELSE 'Was due ' ||
               substr('SunMonTueWedThuFriSat', CAST(strftime('%w', due_local) AS INTEGER) * 3 + 1, 3) || ' ' ||
               substr('JanFebMarAprMayJunJulAugSepOctNovDec', (CAST(strftime('%m', due_local) AS INTEGER) - 1) * 3 + 1, 3) || ' ' ||
               CAST(strftime('%d', due_local) AS INTEGER) || ', ' ||
               CASE WHEN CAST(strftime('%H', due_local) AS INTEGER) % 12 = 0 THEN 12
                    ELSE CAST(strftime('%H', due_local) AS INTEGER) % 12 END || ':' ||
               strftime('%M', due_local) ||
               CASE WHEN CAST(strftime('%H', due_local) AS INTEGER) < 12 THEN ' am' ELSE ' pm' END
               -- No "N days overdue" here (W-44): the row's meta chip already says "Overdue · N days"
               -- from waiting_since_utc, and the age said twice read as two different facts.
        END
      WHEN 'silent_1to1_channel' THEN
        'Nothing on your usual thread for ' ||
        CASE WHEN silent_days IS NULL THEN 'a while'
             WHEN silent_days = 1 THEN '1 day' ELSE silent_days || ' days' END ||
        ' — they may have moved to RCS or iMessage'
      WHEN 'unexplained_event' THEN 'Nothing in your messages mentions it — the plan may live somewhere else'
      WHEN 'correction_on_record' THEN 'A later note on record corrects it'
      WHEN 'stale_source' THEN 'It has stopped reporting, so recent items may be missing'
      ELSE
        CASE
          WHEN is_conflict = 1 THEN NULL
          WHEN source = 'notification' THEN
            CASE WHEN length(t1) >= 3 AND t_bad = 0 AND length(b1) >= 1 AND b_bad = 0 THEN b1 END   -- else the body is already the title
          WHEN source = 'sms' THEN NULL                                   -- a text's one-liner is withheld by design
          WHEN s_is_dump = 1 OR s_bad = 1 THEN NULL
          ELSE NULLIF(s1, '')
        END
    END AS display_line,

    -- waiting_since_utc: when it started waiting on you, or NULL ----------------------------
    CASE
      WHEN x_kind = 'commitment_due_passed' THEN due_utc
      WHEN x_kind = 'silent_1to1_channel' THEN
        CASE WHEN silent_days IS NOT NULL
             THEN strftime('%Y-%m-%dT%H:%M:%SZ', x_opened_utc, '-' || silent_days || ' days') END
      WHEN is_conflict = 1 THEN NULL
      ELSE occurred_at_utc
    END AS waiting_since_utc,

    -- label ---------------------------------------------------------------------------
    CASE x_kind
      WHEN 'commitment_due_passed' THEN 'Overdue'
      WHEN 'silent_1to1_channel' THEN 'Gone quiet'
      WHEN 'unexplained_event' THEN 'Unexplained'
      WHEN 'correction_on_record' THEN 'Correction'
      WHEN 'stale_source' THEN 'Out of date'
      ELSE
        CASE WHEN is_conflict = 1 THEN 'Needs a look'
             WHEN source = 'notification' THEN COALESCE(app_name, 'Notification')
             WHEN source = 'email' THEN 'Email'
             WHEN source = 'sms' THEN 'Text'
             WHEN source = 'calendar' THEN 'Calendar'
             WHEN source = 'ledger' THEN 'Ledger'
             WHEN source = 'infra' THEN 'Infrastructure'
             WHEN source = 'eventlog' THEN 'Note'
             ELSE 'Waiting' END
    END AS label,

    -- display_why: one plain sentence the opened row leads with ------------------------------
    CASE x_kind
      WHEN 'commitment_due_passed' THEN 'You committed to this, and nothing on record shows it was done.'
      WHEN 'silent_1to1_channel' THEN 'Your usual one-to-one text thread has gone quiet, so the conversation has probably moved to another app and what you can see of it may be incomplete.'
      WHEN 'unexplained_event' THEN 'This calendar event has no message or mail around it that mentions it, so the plan behind it may be somewhere this system cannot see.'
      WHEN 'correction_on_record' THEN 'A later record corrected an earlier one, so check which version you trust.'
      WHEN 'stale_source' THEN 'This feed has stopped reporting, so what you see from it may be out of date.'
      ELSE
        CASE WHEN is_conflict = 1 THEN 'The system noticed something here that it could not explain.'
             WHEN source = 'notification' THEN 'This notification came with buttons such as Reply, and it has not been dismissed.'
             ELSE 'This asks something of you and has not been dismissed.' END
    END AS display_why
  FROM s3
;


-- -----------------------------------------------------------------------------
-- v_needs_you — the short list on top of v_inbox (W-8, README §4b-ii).
-- -----------------------------------------------------------------------------
-- v_inbox is every open thing; this view says which few of them are "needs you today" and
-- which sit under the fold. The rule is HERE, in SQL, so the API and the client only read it:
--   conflicts  eligible unless severity = 'info', or kind = 'unexplained_event', or kind =
--              'silent_1to1_channel' (D-10, 2026-11-14: a silent channel is a coverage gap in what
--              the system can see, not a to-do; it stays visible under the fold);
--              ordered high/critical first, then oldest linked event first (waiting longest),
--              then id. (No conflict has a person_id or due_at_utc — measured 2026-11-13 —
--              so there is nothing to collapse per person and no "due within 48 h".)
--   events     one row per thread (the newest actionable row of the thread_key), and only if
--              that row is within 48 h of the BUILD (meta.built_at); ordered by
--              attention_score, then newest. Older rows of a thread and older threads fold.
--              A thread whose newest actionable row was DISMISSED is retired from the top: its
--              older rows fold rather than step into the slot the reader just cleared.
--   cap        conflicts first, then events; the first 7 eligible rows are section 'top',
--              everything else is 'fold'. needs_rank is 1..n over eligible rows, else NULL.
-- The 48 h window is anchored on meta.built_at, not the wall clock, so the same database
-- always answers the same way (and a fixture can be tested). A database with no built_at
-- has no events in the window: its events all fold, and say so by being under the fold.
--   not actions  a notification matching a `quiet_rule` row below is never eligible: it folds.
--              `has_action = 1` only says the notification carried buttons ("Snooze", "Reply"),
--              not that anyone must do something (W-42; measured 2026-11-14 on a scratch build:
--              2 of the 7 top rows were a Clock alarm notification and a Gmail notification
--              whose title is "me", i.e. the owner's own sent mail; W-44 added the Phone app's
--              post-call feedback survey, by exact title so missed calls stay eligible).
CREATE VIEW v_needs_you AS
  WITH anchor AS (
    SELECT strftime('%Y-%m-%dT%H:%M:%SZ',
                    (SELECT value FROM meta WHERE key = 'built_at'), '-48 hours') AS cutoff
  ),
  -- THE "NOT AN ACTION" LIST (W-42). One row per rule, each saying WHY; add a row only for
  -- something measured, with the reason beside it. A NULL title means "the whole app".
  -- A match keeps a notification under the fold; it is not hidden and it is not dismissed.
  quiet_rule(package, title_lower, why) AS (
    VALUES
      ('com.google.android.deskclock', NULL,
       'Clock: the alarm is the notification itself (fired / silenced / upcoming); the buttons are Snooze and Dismiss, there is nothing to answer'),
      ('com.google.android.gm', 'me',
       'Gmail titles a notification with the sender; "me" means the owner sent the message, so it is a record of their own mail, not a request'),
      -- W-44. The Phone app asks for a survey after a call: title "Help us improve", body "Send Google
      -- feedback about your call", with buttons. Measured 2026-11-14: 1 such row in the top 7. It is
      -- matched by that exact title ONLY: a missed call and a voicemail come from the same package
      -- and must stay eligible, so the whole app must never be listed here.
      ('com.google.android.dialer', 'help us improve',
       'Phone app: a post-call feedback survey prompt; the button is "Send feedback", nobody is waiting on an answer')
  ),
  -- Event ids that match a quiet_rule. A quiet row is not an act of the reader, so it must
  -- neither retire its thread (below) nor take the thread's newest-row slot (thread_pos).
  quiet_event AS (
    SELECT e.id
    FROM event e
    JOIN quiet_rule q
      ON q.package = json_extract(e.raw, '$.package')
     AND (q.title_lower IS NULL OR q.title_lower = lower(trim(e.title)))
    WHERE e.source = 'notification' AND e.has_action = 1
  ),
  -- The newest actionable row of each thread INCLUDING dismissed ones: a thread whose newest
  -- row was dismissed is retired from the short list, so its older row is not promoted into
  -- the slot the reader just cleared (dismissal has to stick). Quiet rows are left out: a
  -- Gmail thread_key is per app, so a newer "me" row must not fold the real mail under it.
  thread_newest AS (
    SELECT thread_key, MAX(occurred_at_utc) AS newest_utc
    FROM event
    WHERE has_action = 1 AND thread_key IS NOT NULL
      AND id NOT IN (SELECT id FROM quiet_event)
    GROUP BY thread_key
  ),
  cand AS (
    SELECT i.*,
           c.kind      AS conflict_kind,
           c.severity  AS severity,
           le.occurred_at_utc AS linked_event_at,
           tn.newest_utc      AS thread_newest_utc,
           (i.is_conflict = 0 AND qe.id IS NOT NULL) AS is_quiet,
           ROW_NUMBER() OVER (
             PARTITION BY CASE WHEN i.is_conflict = 1 THEN 'c:' || i.conflict_id
                               ELSE COALESCE('t:' || i.thread_key, 'e:' || i.event_id)
                                    || CASE WHEN qe.id IS NOT NULL THEN ':quiet' ELSE '' END END
             ORDER BY i.occurred_at_utc DESC, i.event_id DESC) AS thread_pos
    FROM v_inbox i
    LEFT JOIN quiet_event qe ON qe.id = i.event_id AND i.is_conflict = 0
    LEFT JOIN conflict c  ON c.id  = i.conflict_id
    LEFT JOIN event    le ON le.id = c.event_id
    LEFT JOIN thread_newest tn ON tn.thread_key = i.thread_key AND i.is_conflict = 0
  ),
  flagged AS (
    SELECT cand.*,
           CASE
             WHEN is_conflict = 1 THEN severity <> 'info'
                                    AND conflict_kind NOT IN ('unexplained_event', 'silent_1to1_channel')
             ELSE is_quiet = 0
                  AND thread_pos = 1
                  AND occurred_at_utc >= COALESCE(thread_newest_utc, occurred_at_utc)
                  AND occurred_at_utc >= (SELECT cutoff FROM anchor)
           END AS eligible
    FROM cand
  ),
  ranked AS (
    SELECT flagged.*,
           ROW_NUMBER() OVER (
             PARTITION BY eligible
             ORDER BY is_conflict DESC,
                      CASE WHEN severity IN ('critical', 'high') THEN 0 ELSE 1 END,
                      CASE WHEN is_conflict = 1 THEN COALESCE(linked_event_at, '9999') END,
                      attention_score DESC, occurred_at_utc DESC,
                      COALESCE(conflict_id, event_id) DESC) AS rk
    FROM flagged
  )
  SELECT event_id, conflict_id, origin, source, channel, occurred_at, occurred_at_utc,
         time_basis, attention_score, band, tier, has_action, thread_key, title, summary,
         is_conflict, who, pillar, pillar_source, conflict_kind, severity,
         display_title, display_line, waiting_since_utc, label, display_why,
         CASE WHEN eligible = 1 THEN rk END                           AS needs_rank,
         CASE WHEN eligible = 1 AND rk <= 7 THEN 'top' ELSE 'fold' END AS section
  FROM ranked
;


-- -----------------------------------------------------------------------------
-- v_timeline — every source on one axis, grouped by thread_key.
-- -----------------------------------------------------------------------------
-- One row per event, untouched and unfiltered: the timeline is the unfiltered
-- truth, INCLUDING noise (a filtered timeline is a second, quieter lie). The
-- window predicate belongs to the caller — see event_timeline_idx for the shape
-- it must use.
--
-- Decorations exist so the UI does not issue N+1 queries per card:
--   * thread_len   — how many events share this thread_key (0/1 => no group affordance)
--   * thread_last  — newest occurred_at in the thread ("3 msgs, last 08:14")
--   * hour_bucket  — 'YYYY-MM-DDTHH', so the UI collapses by hour with no string maths
--   * who          — display name of the first resolved participant, else 'UNRESOLVED'
CREATE VIEW v_timeline AS
  SELECT
    e.id                                                             AS event_id,
    e.occurred_at                                                    AS occurred_at,
    e.occurred_at_utc                                                AS occurred_at_utc,
    e.time_basis                                                     AS time_basis,
    substr(e.occurred_at_utc, 1, 13)                                 AS hour_bucket,
    e.received_at                                                    AS received_at,
    e.source                                                         AS source,
    e.channel                                                        AS channel,
    e.direction                                                      AS direction,
    e.thread_key                                                     AS thread_key,
    (SELECT COUNT(*) FROM event e2 WHERE e2.thread_key = e.thread_key)               AS thread_len,
    (SELECT MAX(e3.occurred_at_utc) FROM event e3 WHERE e3.thread_key = e.thread_key)    AS thread_last,
    e.title                                                          AS title,
    e.summary                                                        AS summary,
    e.attention_score                                                AS attention_score,
    e.attention_band                                                 AS band,
    e.tier                                                           AS tier,
    e.has_action                                                     AS has_action,
    e.ignored_at                                                     AS ignored_at,
    COALESCE(
      (SELECT p.display_name FROM person p
        WHERE p.id = CAST(json_extract(e.participants, '$[0]') AS INTEGER)),
      'UNRESOLVED')                                                  AS who
  FROM event e
;


-- -----------------------------------------------------------------------------
-- v_crossref — calendar event JOINed to messages/notifications that overlap its
--               time window and share a participant.
-- -----------------------------------------------------------------------------
-- STATUS: EXPERIMENTAL. Correct as SQL, weak as evidence — read the numbers first.
--
-- Calendar-to-messages cross-reference built as one SQL join. Here both
-- sides are rows in the SAME `event` table differing only by `source`, so it
-- belongs in the first commit rather than behind the brief.
--
-- MEASURED ON REAL DATA (41 calendar events), so nobody over-promises:
--   * raw time-window matching alone: median 0 matches, MAX 808 — and the 808 is
--     just "the whole notification funnel overlaps this long block". Time overlap
--     by itself is not a relationship.
--   * participant-gated (what this view does): 11 of 41 calendar events match.
--   * a typical day therefore yields 0-1 rows. This view is a garnish on the brief,
--     NOT a feed. Do not build a screen that assumes it is full.
--   * the participant link is partly an ACCIDENT OF NAMING: a calendar row's
--     actor_id is a calendar LABEL that happens to be the owner's name. That is
--     exactly why `match_basis` exists below — so a name coincidence can never be
--     rendered as "a message about this meeting".
--
-- WHAT THE CALENDAR SIDE ACTUALLY IS (verified, not hypothetical):
--   41 rows, source='calendar', source_ref='<calendar-label>|<google-event-id>',
--   meta={start,end,location}, text = verbatim title, written hourly by
--   `elog:calendar` (elog.py cmd_ingest_calendar via eventlog-ingest.sh, rc=0).
--   A meeting is an INTERVAL, not a point — hence window_start_at/window_end_at.
--
-- JOIN SEMANTICS, precisely:
--
--   LEFT  `cal`  : source='calendar'. Interval = [coalesce(window_start_at,
--                  occurred_at), coalesce(window_end_at, occurred_at)].
--                  A bare 'YYYY-MM-DD' window (the 6 all-day events, in case an
--                  importer passes one through unnormalised) is normalised in-view
--                  to the full UTC day, so the join still works.
--   RIGHT `msg`  : a CONVERSATIONAL source — sms, notification, email, eventlog.
--                  ledger/infra excluded: money moving and a disk filling up are
--                  not relevant mail for a meeting. funnel.db's calendar-derived
--                  notifications (com.google.android.calendar) arrive here as
--                  source='notification' and are a WEAK SECONDARY SIGNAL — the
--                  phone saw the event, they are not the event.
--   TIME         : msg.occurred_at in [cal.start - 3 days, cal.end + 1 hour].
--                  Asymmetric on purpose: the agenda, the address and the
--                  attachment arrive 24-72 h BEFORE a meeting, and nobody keeps
--                  discussing it past its first hour. Cheap because clocks
--                  disagree: sms.db stamps are the phone's, funnel.db carries both
--                  posted_at (device) and received_at (server), lag is hours.
--   PARTICIPANT  : both rows must resolve to the SAME PERSON, matched THROUGH the
--                  `person` table — never by comparing upstream name strings.
--                  WHY (load-bearing): a calendar actor_id holds a REAL PERSON NAME
--                  while SMS rows hold resolved person ids; two identifier spaces.
--                  So (1) event.participants stores PERSON IDS on both sides,
--                  (2) the calendar importer resolves its actor via
--                  person.upstream_actor and records the id — it does NOT copy the
--                  name into a participant or into display_name, and (3) an actor
--                  that cannot be resolved matches nothing rather than matching
--                  everything. An empty participants array never matches: an
--                  anonymous calendar block cross-references to nothing, and
--                  pretending otherwise is the confident-wrongness that kills trust.
--
--   INNER join on the participant (a time overlap alone is NOT cross-referencing),
--   exploded per shared person so each row says WHO connected the two.
--
-- COVERAGE WARNING, for the UI not the SQL: calendar rows exist only inside the
-- collector's rolling `--back 2 --fwd 14` window and nothing older is reachable
-- anywhere, so calendar history is NOT backfillable. This view returns nothing for
-- dates before that window — a collection hole, not an empty calendar. Callers
-- must join source_health(connection='calendar', visibility='partial') and say so.
-- The overlay must never promise "look back six months at your calendar".
CREATE VIEW v_crossref AS
  SELECT
    cal.id                                                    AS calendar_event_id,
    -- EVERY timestamp this view projects is corrected UTC, and every alias says so.
    -- They used to be `meeting_at` / `meeting_start_at` / `meeting_end_at` / `related_at`
    -- while selecting `occurred_at_utc`, and that cost three separate consumers three
    -- different guesses: the API commented that `related_at` "is the raw upstream stamp"
    -- (false on this build), the web client forbade any payload key named `related_at`,
    -- and neither was sure. In a schema that deliberately keeps raw and corrected columns
    -- side by side, a suffixless view alias is not a neutral name — it is an assumption
    -- the consumer has to invent.
    cal.occurred_at_utc                                       AS meeting_at_utc,
    cal_window.start_at                                       AS meeting_start_at_utc,
    cal_window.end_at                                         AS meeting_end_at_utc,
    cal.title                                                 AS meeting_title,
    cal.url                                                   AS meeting_url,
    cal.source_row_id                                         AS calendar_source_row_id,
    msg.id                                                    AS related_event_id,
    msg.source                                                AS related_source,
    msg.channel                                               AS related_channel,
    msg.occurred_at_utc                                       AS related_at_utc,
    msg.direction                                             AS direction,
    msg.title                                                 AS related_title,
    msg.summary                                               AS related_summary,
    msg.attention_score                                       AS attention_score,
    msg.attention_band                                        AS related_band,
    -- signed offset in minutes vs the meeting START: negative = arrived before
    -- BOTH SIDES OF THIS SUBTRACTION MUST BE `*_utc`. Measured before the fix: 390/390
    -- rows in this view were off by exactly +300/+360 minutes, because the projection
    -- used the raw stamp (local wall clock on SMS/notification rows) against a
    -- window bound that is real UTC. The join already used occurred_at_utc; the
    -- projection did not, so every delta read "5h before the meeting" for a message
    -- that arrived at it. The join being right is not enough — a view can select a
    -- different column than the one it joined on.
    CAST(ROUND((julianday(msg.occurred_at_utc)
                - julianday(cal_window.start_at)) * 24 * 60)  AS INTEGER) AS minutes_relative,
    cp.value                                                  AS shared_person_id,
    (SELECT p.display_name FROM person p
      WHERE p.id = CAST(cp.value AS INTEGER))                 AS shared_person_name,
    -- HOW the match was made. Never collapse this away: 'person_time_window' is a
    -- real cross-reference; 'name_coincidence' means the only thing linking the
    -- two rows is that a calendar LABEL happens to equal a person's name, which is
    -- a coincidence of naming, not evidence about a meeting. The UI must render
    -- these two differently (or not at all, for the latter).
    'person_time_window'                                      AS match_basis
  FROM event cal
  -- normalise the calendar window once, so both the join and the projection agree
  JOIN (
        SELECT id,
               CASE WHEN length(COALESCE(window_start_at, occurred_at_utc)) = 10
                    THEN COALESCE(window_start_at, occurred_at_utc) || 'T00:00:00Z'
                    ELSE COALESCE(window_start_at, occurred_at_utc) END AS start_at,
               CASE WHEN length(COALESCE(window_end_at,   occurred_at_utc)) = 10
                    THEN COALESCE(window_end_at,   occurred_at_utc) || 'T23:59:59Z'
                    ELSE COALESCE(window_end_at,   occurred_at_utc) END AS end_at
        FROM event
        WHERE source = 'calendar'
       ) AS cal_window ON cal_window.id = cal.id
  JOIN event msg
    ON  msg.source IN ('sms','notification','email','eventlog')
    -- INTERVAL overlap: meeting [start-3d, end+1h] against the message instant.
    -- strftime, NOT datetime: we compare ISO-8601 UTC TEXT with a trailing 'Z',
    -- and datetime() returns 'YYYY-MM-DD HH:MM:SS' (space, no 'Z'). Because
    -- 'Z' > ' ' in ASCII, a datetime() bound silently drops rows against a column.
    AND msg.occurred_at_utc >= strftime('%Y-%m-%dT%H:%M:%SZ', cal_window.start_at, '-3 days')
    AND msg.occurred_at_utc <= strftime('%Y-%m-%dT%H:%M:%SZ', cal_window.end_at,   '+1 hour')
    -- participant overlap, by PERSON ID on both sides (see the comment above)
    AND EXISTS (
          SELECT 1
          FROM json_each(cal.participants) c0
          JOIN json_each(msg.participants) m0
            ON CAST(m0.value AS TEXT) = CAST(c0.value AS TEXT)
        )
  -- projection: which person made the match
  JOIN json_each(cal.participants) cp
    ON  EXISTS (
          SELECT 1
          FROM json_each(msg.participants) m1
          WHERE CAST(m1.value AS TEXT) = CAST(cp.value AS TEXT)
        )
  WHERE cal.source = 'calendar'
    AND msg.ignored_at IS NULL
;
-- Where 'name_coincidence' comes from: the match above compares person IDS, so the
-- view cannot itself tell a real participant from a label that got projected into a
-- person row by name. The IMPORTER knows: it sets person.role='unknown' for a
-- placeholder created from an unresolved calendar label. Consumers should treat a
-- match whose shared_person is a placeholder as a coincidence — the UI query is
--   ... FROM v_crossref v JOIN person p ON p.id = v.shared_person_id
--   WHERE p.role <> 'unknown'
-- and that filter is the difference between "ALICE emailed about your 14:00" and
-- "a calendar called ALICE exists". (The empty-table case is the honest one: until
-- the person table is populated, this view returns zero rows, which is correct.)
--
-- Postgres port of the participant half (json_each -> LATERAL unnest):
--   JOIN LATERAL jsonb_array_elements_text(cal.participants) AS cp(shared_person_id)
--     ON EXISTS (SELECT 1 FROM jsonb_array_elements_text(msg.participants) m
--                 WHERE m = cp.shared_person_id)
-- and the window with
--   strftime('%Y-%m-%dT%H:%M:%SZ', a, '-3 days') -> a - interval '3 days'
--   strftime('%Y-%m-%dT%H:%M:%SZ', a, '+1 hour') -> a + interval '1 hour'
-- (In Postgres the bare-date normalisation can use
--   a::date + time '00:00' / a::date + time '23:59:59'  instead of string concat.)
