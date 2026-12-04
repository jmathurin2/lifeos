# 16 — Overlay API contract (v1)

**Status:** Binding — code must match; change in the same commit (`api/main.py` and `web/`). If an implementation needs to deviate, it reports the deviation; it does not silently change the shape.

Read model facts this assumes live in
[`readmodel/README.md`](../readmodel/README.md); the measured gaps live in
[`docs/00-hermes-data-inventory.md`](00-hermes-data-inventory.md).

## 0. The rule this API exists to enforce

Every screen must distinguish **"nothing happened"** from **"we are not collecting"** and from
**"we collected it but the shape is lossy"**. The read model already encodes that
(`connection.status`, `source_health.visibility`, `time_basis`, `match_basis`). The API surfaces
it on every response and the UI renders it. A quiet empty panel is a bug in this product, because
three of our eleven feeds are `partial` and one is `dead`.

## 1. Transport

- FastAPI + uvicorn (already installed on the box: fastapi 0.136.3, uvicorn 0.48.0). No new deps.
- Bind `127.0.0.1:8410` by default. `--host` may widen it. **Never bind `0.0.0.0` without auth** —
  this serves a person's messages. The intended exposure is Tailscale only.
- Read model opened `file:readmodel/lifeos.db?mode=ro&immutable=1` for reads. Two routes may open
  it writable: `POST /dismiss` (the only route that *mutates evidence* — it writes
  `event.ignored_at` / `conflict.ignored_at` and nothing else) and `POST /listen`, **append-only**
  into `listen_history` (legacy; superseded by `POST /telemetry` below). **Three routes open
  lifeos-owned append-only files writable (never `lifeos.db`):**
  - `POST /debrief/ask` (W-53) and `POST /debrief/ask/break` (W-56) append to `readmodel/answers.db`
    through one handle (`open_answers_writer()`) into `answer` and `link_break`.
  - `POST /proposal` (W-63) appends to `readmodel/proposal_answers.db` through one handle
    (`open_proposal_answers_writer()`) into `proposal_answer`.
  - `POST /telemetry` (W-87) appends structural PWA usage events to `readmodel/telemetry.db` through
    one handle (`open_telemetry_writer()`) into `telemetry_event` (survives every `lifeos.db` rebuild
    with zero swap-lock contention).
  The API suite pins the **writable** handles (`?mode=rw`) to exactly these five, names each file
  explicitly, and enforces append-only triggers (`UPDATE`/`DELETE` refused) on all three lifeos-owned
  stores: any extra handle, renamed file, or extra table fails the suite. Read-only handles are not pinned.
- **One route opens a second file, read-only.** `GET /weather` reads `readmodel/weather.db` — the
  collector's own snapshot (`readmodel/weather.py`) — because it is refreshed outside `build.sh`
  and must not go dark when the read model is rebuilt late. It is opened `mode=ro` **without**
  `immutable=1`: the collector still writes that file, so `immutable` would be a promise SQLite
  cannot keep. It is never opened writable.
- **`answers.db` is also read, read-only,** by `GET /debrief*` (`mode=ro`, no `immutable=1`: the API
  itself writes it), to put each ask's latest answer — and, for a repeated ask, its earlier twin's
  (W-56) — on the item, and by `import_debriefs.py` at build time (same flags) to read which links
  the owner broke. A missing file is "nothing answered
  yet"; an unreadable one is a `data_notes` entry that says answers could not be read — the asks are then
  served with `answer: null`, never as a quiet "unanswered".
- **One route reads files, read-only.** `GET /debrief/audio` (W-48) streams an `.ogg` — and only a
  path the read model recorded that resolves, symlinks followed, inside one of two folders (Hermes'
  audio cache, `readmodel/audio/`). It writes nothing and its body is the file, not the §2 envelope
  (its refusals are).
- No cache headers that would let a stale queue survive a re-import; `Cache-Control: no-store`.

## 2. Envelope

Every JSON response is:

```json
{
  "generated_at": "2026-11-03T22:40:11Z",
  "data_notes": [
    {"connection": "sms-sync", "status": "partial",
     "note": "RCS 1:1 threads never arrive — the spouse channel is the biggest fidelity hole"},
    {"connection": "sms-sync:kdeconnect", "status": "dead",
     "note": "in error since 2026-04-19; its window is UNKNOWN, not empty"}
  ],
  "results": [ ... ]
}
```

`data_notes` is computed from `connection` JOIN `source_health` for the sources that feed the
route, not hardcoded. A route that reads three feeds must report notes for those three.

**The read model's own note.** Every response also carries one note with `connection:
"readmodel"`, built from `meta` by the same `provenance()` call `/health` publishes. It is
`ok` only when the file was built from the `schema.sql` this API expects **and** was built
recently; otherwise it is `partial`, whose `note` says which and carries the `provenance`
block. *Recently* means `meta.built_at` is at most 30 minutes before the API's own clock
(`BUILD_STALE_AFTER_SECONDS`; the refresh timer, `deploy/lifeos-refresh.timer`, runs every
15 minutes, so 30 means two ticks missed). The age rides the note in words ("read model was
last built 47 minutes ago — the refresh timer has stopped or its builds are failing …"). A
`meta` with no `built_at`, or one that is not an ISO-8601 instant, is also a `partial` note
("its age is unknown") — never silence. A schema mismatch that is also old keeps both
sentences in the one note. Clients render it like any other note; no route changes.

## 3. Routes

### `GET /inbox?limit=50&before=<cursor>&section=all|top|fold&pillar=<slug|unclassified>` → the "Waiting on me" queue
Backed by `v_inbox` (737 conflicts + events with `has_action=1`). Keyset pagination, never
`OFFSET`. Ordering is `attention_score DESC, occurred_at_utc DESC, id DESC`, so the page
boundary is a **tuple**, not an id: the response returns an opaque `cursor` encoding that
tuple, and the next page is requested by passing it back as `before=<cursor>`.

**Life-goal pillars (W-92/W-93, PRJ-16).** Every `/inbox`, `/debrief*` (sections & asks),
`/proposals`, `/ledger`, `/calendar`, and `/mail` item carries a closed 5-pillar classification
computed in the read model (`readmodel/pillars.py` / `asks.py`), never invented client-side:
- `pillar`: `"faith_people"` | `"health"` | `"career"` | `"creative_learning"` | `"life_ops"` | `null` (`null` = honest unclassified, never silently dumped into `life_ops`).
- `pillar_source`: `"rule"` | `"llm"` | `"override"` | `null` (`pillar` and `pillar_source` are always both `null` or both non-null).
- On `GET /inbox` and `GET /ledger`, optional `?pillar=<slug|unclassified>` filters the stream (`422` on any value outside the 5 slugs + `"unclassified"`), works alongside `section` and keyset pagination (`before`), and `counts.by_pillar` returns exact SQL totals across all 6 keys (`faith_people`, `health`, `career`, `creative_learning`, `life_ops`, `unclassified`) over the unfiltered open set so filter pill badges stay truthful. On `GET /debrief/latest` and `GET /debrief`, each debrief item also carries `pillar_counts: {"sections": {...6 keys...}, "asks": {...6 keys...}}`.

**`before` is not an id.** It is the previous page's `cursor`, opaque to the client. The
ordering above is three columns deep; a bare id cannot resume it, and any client that treats
it as one will re-show or skip rows.

Response envelope carries, alongside §2's fields:

```json
{"cursor": "…opaque, null when there is no next page…",
 "has_more": true, "limit": 50,
 "counts": {"returned": 50, "conflict": 12, "event": 38, "sms_duplicates_hidden": 998}}
```

**`section` (W-8).** `all` (the default) is the whole queue exactly as described above. `top` is the
bounded **"needs you today"** set — at most 7 rows, ordered by the read model's `needs_rank`
(conflicts first), **never paged** (`before` with `section=top` is a 400, `cursor` is always null) —
and `fold` is every other open row, ordered and paged like `all`. The rule that separates them is
`v_needs_you` in the read model (`readmodel/README.md` §4b-ii); the API only filters on that view's
`section` column and never chooses. On `top` and `fold` (not on `all`) the envelope also carries
`section` and two **exact table totals** in `counts`: `top_total` and `fold_total`. Both are
after §4(2) duplicate-SMS hiding, so a hidden duplicate can leave `top` with fewer than 7 rows.
A read model that has no `v_needs_you` answers a `top`/`fold` request with **503**, never a guess.

```json
{"section": "top", "cursor": null, "has_more": false,
 "counts": {"top_total": 7, "fold_total": 113, "returned": 7, "conflict": 4, "event": 3,
            "sms_duplicates_hidden": 0}}
```

`counts.returned`/`conflict`/`event` stay **page-scoped**, not a table total: it answers "what is on this page", not "how
many exist". A client that renders it as a total is inventing a number — the deployed feed is
keyset-limited, so the honest display for a full page is `50+`, which is what the client does.

Item shape:

```json
{"kind": "conflict", "id": 412, "conflict_kind": "commitment_due_passed",
 "title": "...", "summary": "...",
 "display_title": "Send the signed form to the school",
 "display_line": "Was due Wed Oct 28, 2:30 pm",
 "waiting_since_utc": "2026-10-28T19:30:00Z", "label": "Overdue",
 "display_why": "You committed to this, and nothing on record shows it was done.",
 "source": "sms", "source_store": "sms",
 "channel": "1:1", "occurred_at_utc": "2026-11-01T14:02:00Z", "time_basis": "local_naive",
 "attention_score": 0.471, "band": "today",
 "about": [{"person_id": 1004, "role": "unknown"}],
 "addressable_by": {"event_id": 8807}}
```

- `kind` is `"conflict"` or `"event"`. Conflicts come first in the ordering because upstream
  `conflicts` is the only place a *relationship between rows* is asserted.
- `addressable_by` is how the client reaches the underlying thing. It may instead carry
  `{"channel": "1:1"}` or `{"source": "..."}` or `{"connection_id": 3}` — the read model makes
  a conflict addressable by exactly one of those, because `event_ids` is NULL on 99/99
  `silent_1to1_channel` and 27/27 `stale_source` rows. Clients must handle all four.
- **The words on a row (W-40).** `display_title`, `display_line`, `label`, `display_why` and
  `waiting_since_utc` are chosen by the read model (`v_inbox`/`v_needs_you`, `readmodel/README.md`
  §4b-ii) and passed through untouched; the API composes nothing. A client renders `display_title` as
  the row's title, `display_line` under it, `label` as its chip and `display_why` as the first
  sentence of the opened row, and falls back to `title` only when `display_title` is `null` (a read
  model older than W-40). `display_line`, `waiting_since_utc` and `display_why` may be `null` — the
  read model had nothing honest to say, and the client shows nothing rather than inventing it.
  `waiting_since_utc` is the instant the thing has been waiting **from** (a commitment's due time, the
  notification's own time, a silent thread's last quiet day); it is **never** the detector's clock, so
  the age a client shows ("3 days") is computed from it, and is not "flagged 6 minutes ago". The
  text never contains a `#<number>`, an ISO stamp, a hash, the word "conflict" or a snake_case kind
  (`validate_schema.py` §11 walks every row to prove it). `title` and `summary` stay verbatim, the
  detector's own note among them, and sit behind a disclosure on the opened row.
- `time_basis` travels with the timestamp. `local_naive` is historical (see §5).
- **The queue carries two different clocks and both are named `occurred_at_utc`.** On a
  `kind:"event"` item it is the event's corrected instant. On a `kind:"conflict"` item it is the
  **detector's** clock — when the detector fired, or the commitment's deadline — corrected for zone
  the same way but a *different quantity*. Measured on the current DB (744 open conflicts, 616 of
  them linkable to an event, 2026-11-03): **0/616** have a detector stamp equal to their linked
  event's `occurred_at_utc`, and the gap is **not** the timezone offset — only 6/616 land anywhere
  in the 5–7 h band. The real distribution is 3 rows <1 h, 15 at 1–6 h, 96 at 6–24 h, 470 at 1–7
  days, 32 beyond a week; **median 77 h, max 210 h**. A conflict is detected *days after* the thing
  it points at, because that is what a stale-source or overdue-commitment detector does. So:
  - Never caption a conflict with "when it happened", and (W-40) never with "flagged 6m ago" either:
    since W-31 a conflict carries its latest re-raise, so its detector clock is always minutes old and
    says nothing. The row's age comes from `waiting_since_utc`.
  - A client that needs the event's instant must follow `addressable_by.event_id` and re-read that
    row; do not reuse the conflict's value.
  - **Do not invent `time_basis` values.** The schema enum is closed (`utc|local_naive|unknown`) and
    a value like `detector_utc` is rejected at insert. The clock's *role* is a property of the item
    `kind`, not a new basis. `v_inbox` now exposes `occurred_at_utc` and `time_basis` for both arms,
    which is what makes this answerable without a second query.

### `GET /timeline?from=<ISO>&to=<ISO>&source=<csv>&limit=200`
Backed by `v_timeline`, **filtered and ordered on `occurred_at_utc`**. Grouped response:

```json
{"hour_bucket": "2026-11-03T21", "threads": [
  {"thread_key": "…", "thread_len": 14, "source": "sms", "band": "today",
   "n": 3, "last_seen": "2026-11-03T21:41:07Z", "preview": "ALICE: reschedule Tuesday",
   "preview_truncated": false},
  {"thread_key": "cal:9f2c1a", "thread_len": 2, "source": "calendar", "band": "fyi",
   "n": 1, "last_seen": "2026-11-03T20:05:00Z", "preview": "ALICE dentist",
   "preview_truncated": false}]}
```

- **`preview` is the field the client reads for a thread's one-liner**, and it is
  `event.summary` — a value written **at import**, not assembled per request
  (`readmodel/schema.sql` column comment; `api/main.py:_decorate_timeline_rows`). It names the
  thing: a meeting's title, a ledger line, a message's own text. `preview_truncated` is a boolean
  indicating whether `preview` was truncated to the response preview cap (`api/main.py`).
- **`preview: null` is a real answer and must render as a stated unknown.** It means *this
  source withholds a headline*: `import_sms.py` writes NULL for a full message on purpose
  ("a fixed, content-free descriptor — never a truncation of `body`"), so a blank row would
  read as "nothing there" rather than "not shown". A client that fills the gap with the
  `source` name is inventing data (AGENTS rule 1).
- **`preview` is never a `source/kind` coordinate.** Until 2026-11-12 it was: every row that
  came from `events.db` carried its own database coordinate there — **3,677 rows** read
  `calendar/calendar_event` or `ledger/ledger_entry` on the deployed Timeline
  (docs/50-backlog.md W-26). The value is refused where it is written (the `summary` CHECK in
  `readmodel/schema.sql` plus a guard in `import_events.py`), **not** filtered on the way out,
  so a client that receives one is talking to a read model built before that fix — the answer
  is a rebuild, never a display patch. The shape to refuse is `^[a-z_]+/[a-z_]+$`, not "any
  slash": measured 2026-11-12, an unanchored slash match also hits **16 legitimate rows** on
  the deployed read model (all `email`, one-liners beginning `https://`) and 16 more on a
  current scratch build of `events.db` (all `sms`, a message whose whole body is a URL), while
  the anchored pattern flags **0** of those and **3,677 of 3,677** placeholders.
- Default window is "last 3 days"; the SMS archive goes back to 2022, so an unbounded
  timeline is 41k rows and must not be offered.
- `thread_len == 1` means "no group affordance", not "a thread of one".
- The response **echoes the window it applied** as `from_utc`/`to_utc` (named 2026-11-04;
  before that they were `from`/`to`, which was fine as input vocabulary and misleading as
  output vocabulary). The **query parameters stay `from`/`to`** — those are typed by a human
  and carry an explicit offset; the suffix rule binds response fields, where a client has to
  decide whether it may `Date.parse` a value. `last_seen` is a per-thread derived MAX and is
  allowlisted under §4(9).

### `GET /infra`
Backed by `connection`/`source_health`/`ingest_run`. **`scope='source'` rows at the top level,
their collectors nested under `children`** — never a flat list of 21:

```json
{"name": "sms-sync", "status": "partial", "cadence": "15min", "last_successful_run": "...",
 "note": "…", "health": {"visibility": "partial", "rows_visible": 41676,
   "window_start": "...", "window_end": "...", "staleness_seconds": 540},
 "children": [{"name": "sms-sync:kdeconnect", "status": "dead", "note": "since 2026-04-19"}]}
```

`window_start/window_end` are `NULL` when the window is UNKNOWN. The UI must render UNKNOWN
differently from empty. `source_health` for dead collectors reports `rows_visible: 0` with
visibility `none` — that is a statement about us, not about the day.

**`ingest_run.source = 'lifeos'` is this layer's own scheduled work, not a collector.** It is
reported in a separate top-level `own_work` object and is excluded from the source tree, from
every collector heartbeat, and from every count:

```json
"own_work": {"source": "lifeos", "is_upstream_collector": false, "runs_recorded": 1,
  "status": "ok", "error": null,
  "last_run": {"started_at": "…", "finished_at": "…", "ok": true, "rows_in": 0,
    "rows_upserted": 1}}
```

- `status` is `ok` / `failed` / `not_reported`. **`not_reported` means no such row exists, and
  absence must not render as health** — the reason this object exists at all is that a broken
  generator was previously indistinguishable from a quiet day.
- `error` is a **category-level summary only**, e.g. `brief verification failed: 1 problem
  (name-not-in-candidates x1)`. It never carries model prose or a quoted name: the strings the
  brief guard rejects are fabricated entities, and a durable table is where a fake person becomes
  permanent infrastructure. The full free-text problems stay in `brief`, which is never served
  unless `published`.
- `rows_in` is 0 because own-work runs read nothing from an upstream store; the signal is
  `ok`/`error` plus `rows_upserted` as observed by the writer.
- A client must **never** fold `own_work` into an "N sources / N healthy" figure. Counting our own
  jobs as a source manufactures a health claim about ourselves.
- Nothing in the schema forbids an own-work row carrying a non-NULL `connection_id`, and
  "latest run per connection" is how a collector's heartbeat is chosen. Such a row must be
  excluded from every heartbeat query, including a **future-dated** one.

`counts.upstream_sources` is the number of `scope='source'` **connections** — 10 on the
2026-11-04 build, including `zkr`, `hermes`, `hindsight`, and `system`, which have no collectors,
and 11 since W-45, which seeds the `debriefs` feed (the vault's finished debriefs; `kind: file`, an
`ingest_run` heartbeat, no `source_health` row — see `GET /debrief/latest`).
It is not a count of collectors and must not be rendered as "of 7".

### `GET /brief/latest`
`brief` + `brief_topic`. **These tables are empty by design** (app-written, nothing writes them
yet — upstream designed the brief and never built it). The route must return
`{"status": "not_generated", "results": []}`, HTTP 200, and the UI shows a first-run state.
Returning an empty 200 without a status is the failure mode to avoid.

When a brief exists, **only `status='published'` is ever served** — a `draft` or `failed` row is
never rendered, because `failed` means the generator's own verification rejected it (docs/17 §4).
The payload carries the recorded window it summarised, `window_start_utc` / `window_end_utc`
(`window_start_utc` is `null` on the first run, and the brief's text is expected to say so): a
brief over a *window*, not over the open backlog, which is 897 queue rows / 744 open conflicts and
would read as a guilt counter. `brief_date` is a **local** calendar day and is deliberately not
UTC-suffixed and deliberately not a timestamp — the UI must not `Date.parse` it into an instant.
Since W-96, each entry in `topics` also carries `pillar` (`faith_people | health | career |
creative_learning | life_ops | null`), and `brief_topic` seeds the 5 canonical life-goal pillars
in order so nightly briefs select candidates strictly by pillar without cross-pillar leakage.

### `GET /weather`
The newest open-meteo snapshot, from the collector's own `readmodel/weather.db` (see §1). It is the
only route whose data arrives outside `build.sh`: a stale read model must not blank the module.

```json
{"generated_at": "2026-11-10T15:05:00Z",
 "status": "ok",
 "reason": "the snapshot is inside the freshness window",
 "stale_after_seconds": 10800,
 "fetched_age_seconds": 143,
 "observation_age_seconds": 443,
 "results": [
   {"occurred_at_utc": "2026-11-10T15:00:00Z", "time_basis": "utc",
    "tz_offset_minutes": 0, "temperature_c": 4.1, "weather_code": 61,
    "summary": "light rain", "is_day": true, "source": "open-meteo",
    "fetched_at_utc": "2026-11-10T15:02:23Z"}]}
```

`status` is always present and answers **"are we collecting?"**, never "what is the sky doing?":

- `ok` — newest snapshot fetched within `stale_after_seconds` (3 h).
- `partial` — a real snapshot, older than that. Served and labelled; do not drop it.
- `unusable_stamp` — the row's `occurred_at_utc`/`fetched_at_utc` is not canonical UTC
  (`YYYY-MM-DDTHH:MM:SSZ`). **Not served**: `results: []`, and the raw stamp must appear nowhere
  in the body. This is the guard against the 2026-11-04 minute-precision defect.
- `not_reported` — the file or table is absent, or has no rows. `results: []`. This is UNKNOWN,
  not "no weather"; HTTP 200 (absence is an answer, as with `/brief/latest`). An existing but
  *unreadable* file is HTTP 503 instead.

`occurred_at_utc` is the instant the observation describes; `fetched_at_utc` is when the collector
asked. They are different clocks and must never be sorted as one series (§4 rule 2).
`is_day` is a JSON boolean. `tz_offset_minutes` is `0` because the collector asks open-meteo with
`timezone=UTC`.

The §2 note is computed from the snapshot itself — there is no `connection` row for weather,
because `source_health`/`ingest_run` describe the four evidence stores and inventing one would
make `/infra` count it as an upstream source:

```json
{"connection": "weather",
 "status": "ok" | "partial" | "dead",
 "visibility": "full" | "partial" | "none",
 "rows_visible": 1, "staleness_seconds": 143,
 "coverage_start": "2026-11-10T15:00:00Z", "coverage_end": "2026-11-10T15:00:00Z",
 "cadence": null,
 "note": "Open-meteo snapshot fetched 2 min ago"}
```

Absence and an unusable stamp are `dead`/`none` and `partial`/`partial` respectively, both with a
note that says so; the client's `canBeQuiet` logic then keeps them visible.

### `GET /meals?start=<YYYY-MM-DD>` — weekly dinner plan from `meals.example.com` (W-100)
Read-only loopback projection of the family's Dinner Board app (`http://127.0.0.1:8720/api/week`,
strictly loopback-checked with redirects and proxies disabled; zero new SQLite writable handles).
Optional `start` (`YYYY-MM-DD`, `422` on malformed or invalid date) selects any week; omitting it
returns the current week.

- `status` is always `"ok"` or `"not_reported"` (when the meal app is disabled, non-loopback, or
  unreachable — HTTP 200 with `results: []` and a `dead` / `visibility: "none"` `meals` note so an
  outage never reads as an empty week, G5).
- Envelope fields: `app_url` (`"https://meals.example.com"`), `week`
  (`{start, end, title, today, planned, total_days}` or `null`), `today` (today's normalized day
  item or `null`), and `results` (7 day items with `date`, `weekday`, `weekday_long`, `is_today`,
  `is_past`, `picked`, `dinner`, `name`, `sides`, `kind`, `effort`, `minutes`, `note`,
  `evening_load`, `warn`, `pillar: "life_ops"`, `pillar_source: "rule"`).

### `GET /debrief/latest` — the debrief the reader should see now (W-45)
Hermes' finished debriefs — the 03:00 morning report and the 14:45 catch-up (and, once W-47 exists,
an evening one) — copied by `readmodel/import_debriefs.py` from the vault into the `debrief` table
at build time. **The API never reads the vault**; it serves only that table. One debrief comes back
in `results[0]`:

```json
{"generated_at": "2026-11-13T22:00:00Z",
 "status": "ok",
 "reason": "today's afternoon catch-up is the newest debrief",
 "today": "2026-11-13", "selected_because": "todays_catchup", "window_days": 30,
 "missing_today": [],
 "earlier_today": [{"id": 202611131, "kind": "morning", "slot": "morning",
                    "written_at_utc": "2026-11-13T09:02:00Z"}],
 "not_yet_written": 0,
 "results": [
   {"id": 202611132, "kind": "catchup", "slot": "afternoon", "debrief_date": "2026-11-13",
    "written_at_utc": "2026-11-13T20:54:00Z", "age_seconds": 3960, "is_today": true,
    "chars": 4120, "section_count": 11, "has_audio": true,
    "audio_sections": [{"index": 0, "start_s": 0.0}, {"index": 1, "start_s": 18.4}, …],
    "audio_section_timing": "snapped_to_pause",
    "sections": [{"heading": "Quick actions", "text": "…"}]}]}
```

**Which one (`selected_because`).** Rule, in order, over the debriefs whose local day is not after
*today* and whose `written_at_utc` is not after now: `todays_catchup` — today's newest catch-up (the
evening one beats the afternoon one); else `todays_morning` — today's morning report; else
`newest_earlier` — the newest debrief there is, which is **not** today's; else `none`. *Today* is the
local calendar day in America/Chicago. A row stamped later than now has not arrived: it is never
shown and is counted in `not_yet_written` (and named in `reason`), not dropped in silence.

**`status`** answers "are we collecting?", never "what did Hermes say?":

- `ok` — the result is today's **and** nothing expected by now is overdue.
- `partial` — served, but it is not today's (`newest_earlier`), or something expected today has not
  arrived. Both are stated: `results[0].is_today` is `false` for a debrief from another day — the
  client must never present it as today's — and `missing_today` lists each overdue debrief.
- `not_reported` — no debrief rows at all. `results: []`, HTTP 200. This is UNKNOWN, not "nothing
  today", exactly as `/brief/latest`'s `not_generated` and `/weather`'s `not_reported`.

**`missing_today`** — one `{"kind", "slot", "expected_by_local", "note"}` per debrief that should have
arrived by now and has not, `expected_by_local` being a local `HH:MM` deadline (a time of day, not an
instant) and `note` the sentence ("Today's morning report has not arrived — expected by 4:00 am.").
What is expected is fixed in `api/main.py` `DEBRIEF_EXPECTED`, with slack over Hermes' jobs' own times
(file modification times, measured 2026-11-14 over the ten weekday afternoon files since 2026-11-02:
14:52–15:05 local; the morning reports of the last ten days: 03:01–03:04):

| debrief | expected by (local) | when |
|---|---|---|
| morning report | 04:00 | every day |
| afternoon catch-up | 15:30 | Monday–Friday only (the 14:45 job has not run at weekends) |
| evening catch-up | 20:30 | every day, **but only once one has ever been imported** — before the job exists an "expected" note would be a permanent false alarm |

**Item fields.** `kind` is `morning` | `catchup`; `slot` is `morning` | `afternoon` | `evening` (a
`morning` kind always has the `morning` slot). `id` is `YYYYMMDD × 10 + 1|2|3` (morning, afternoon,
evening): a function of the debrief's key, so it never moves across rebuilds. `debrief_date` is a
**local calendar day**, deliberately not a `_utc` name and not a timestamp — never `Date.parse` it
(the same rule as `brief_date`). `written_at_utc` is the file's modification time, an instant;
`age_seconds` is `now − written_at_utc` on the API's clock. `sections` is `[{heading, text}]`: a
morning report's `##` sections, or a catch-up's paragraphs with a heading derived from the
paragraph's lead phrase (a paragraph with no usable lead gets its first six words and an ellipsis).
`text` is the debrief's own words — render it as text, never as markup. `chars` is the sum of the
`text` lengths and `section_count` is `len(sections)`.

**`asks` (W-53) — what the debrief asks of the reader.** Every item carries `asks_extracted` (boolean)
and `asks`, a list (possibly empty) of

```json
{"id": "3f9a1c0d5b7e2a64", "section_index": 1,
 "quote": "Worth a reply to BOB about the signed form?", "kind": "reply",
 "prompt": "Reply to BOB about the signed form?",
 "answer": null,
 "repeats": {"ask_id": "0a1b2c3d4e5f6071",
             "debrief": {"kind": "catchup", "slot": "afternoon", "date": "2026-11-14"},
             "answer": {"state": "done", "note": null, "answered_at_utc": "2026-11-14T22:05:00Z"}}}
```

`readmodel/asks.py` (its own timer, never the build; a **local** model only) reads each debrief of the
last three local days and writes one file per debrief into `readmodel/asks/`; the importer loads a file
only when its `text_sha256` still matches the debrief's current text. So `asks_extracted: true` with
`asks: []` means *the debrief was read and asks nothing of you*, and `asks_extracted: false` means *it
has not been read* (older than three days, the model was down, or the text changed since) — the client
must not present the second as the first. `kind` is `do` | `reply` | `confirm` | `answer`.
`section_index` is a 0-based index into `sections`, and **`quote` is a verbatim substring of that
section's `text`** — the importer re-checks it on every build and drops (and counts) any ask that is not,
which is the guard against a model inventing a sentence. `id` is the first 16 hex characters of
sha256(`<kind>/<slot>/<date>` NUL `<section_index>` NUL `<quote>`): a function of the ask's content, so
it does not move across rebuilds or re-extractions and an answer stays attached. `prompt` is the model's
short imperative restatement — text, never markup. `answer` is `null` or
`{"state": "done" | "not_yet" | "wrong", "note": "…" | null, "answered_at_utc": "…Z"}`, the **latest**
row for that ask in `answers.db` (`state: "open"` rows read back as `null`). No answer ever reaches
Hermes; that is decision D-11 and it is later.

**`repeats` (W-56) — the ask came back.** `null`, or the earlier ask this one repeats:
`{"ask_id", "debrief": {"kind", "slot", "date"}, "answer"}`. `ask_id` is an ask of a debrief written
**strictly earlier** (`debrief.written_at_utc`) that is still in the read model; `debrief` says which
(`date` is that debrief's local day, a `YYYY-MM-DD` day, not an instant); `answer` is that earlier ask's
own **latest** answer, exactly the shape above (`null` while it has none, or after an Undo). The link is
made by the importer with `readmodel/reasks.py`'s rule (written in its header: shared words of prompt and
quote, the earliest earlier ask wins) and stored in `debrief_ask.repeats_ask_id`: `NULL`, or an ask that
exists in an earlier debrief, enforced by the schema; a link to an ask that has left the read model is
dropped, never left dangling. It is a **guess** (W-55 says how often the rule is wrong, the owner's tap
below says which), so:

- `repeats` is `null` when the ask repeats nothing, **when the owner broke the link** (`link_break` in
  `answers.db`, below), and when `answers.db` could not be read (the route's `answers` note says so):
  a broken link never comes back, on this route or after any rebuild.
- `repeats` **never changes `answer`**. `answer` is only what the owner tapped on **this** ask; the twin's
  answer is reported beside it, as the twin's. Nothing reads `repeats` as an answer except the client,
  which draws an ask whose twin is `done` or `wrong` as answered **by that earlier answer** and says so,
  and an ask whose twin is `not_yet` as unanswered, "asked before". An ask with its own `answer` shows
  its own. `readmodel/answers_to_hermes.py` sends the `answer` rows the owner tapped and nothing else:
  nothing is sent for a carried answer or for a break (a test proves it).
- A chain points at its root: B repeats A, C repeats A (the earliest), never C → B.

**`has_audio`**, not a path. `debrief.audio_path` (Hermes' own morning `.ogg`, or the render
`readmodel/speak.py` made) and `source_path` (the vault pointer) are paths on this box that no client
can open, so they never reach the wire. `has_audio` is `true` only when that file can be served
**right now** — recorded, a regular non-empty `.ogg`, and inside one of the two folders
`GET /debrief/audio` serves from (below) — so a table built minutes ago never promises an ogg Hermes
has since deleted. A client draws a play control **only** when `has_audio` is `true`, and asks for the
audio by the item's own `debrief_date`, `kind` and `slot`.

**`audio_sections` and `audio_section_timing`** (W-52) — where each section starts **in that audio**, so a
client can jump by section. `audio_sections` is `[{"index", "start_s"}]`: exactly one entry per
`sections[]` entry, `index` the position in `sections`, `start_s` seconds from the start of the audio
(a number, two decimals, **not** a timestamp: a duration, so no `_utc`). The first is `0`; the series
**never goes backwards** and is strictly rising except where a section has nothing to speak (it then shares
the next section's start, so two entries can be equal). `audio_section_timing` says how they were made and
is one of:

- `estimated_by_characters` — each section's share of the measured length, proportional to the characters it
  contributes to the spoken script. An estimate: a section that is read faster or slower than the average is
  mis-placed by seconds.
- `snapped_to_pause` — that estimate with each start (the first stays 0) moved to the midpoint of the nearest
  silence within 12 s, never out of order. A start lands in a pause, not mid-word. It is still **not exact**:
  the voice lane does not mark a paragraph break with a longer pause than a sentence break, so a snapped
  start is the nearest sentence boundary, not provably the section's own.
- `null` — no times: `audio_sections` is `[]`.

Both are `[]` / `null` — never absent — when there is nothing to seek in: `has_audio` is `false`, or the audio's
length could not be read, or the read model was built before W-52. The API also checks the series itself and
withholds all of it (still `[]` / `null`, `has_audio` unchanged) when it is not one finite start per section
from 0 and never backwards, or the timing is not one of the two labels: a client that seeks by these numbers is
never handed a half-true list. Where they come from: for a render `speak.py` made, its own manifest; for
Hermes' own morning ogg (no manifest) the length is read from the Ogg itself and the starts are estimated by
characters. A client draws jump controls only when `audio_sections` has one entry per section, and treats
`start_s` as where to seek, not as a promise.

**The `debriefs` note and feed.** A `connection` row `debriefs` (`kind: file`, seeded `dead` until an
import says otherwise) carries the importer's own sentence — counts and dates, never a heading or a
word of text — and `GET /infra` lists it like any source; its heartbeat is an `ingest_run` row with
`source = 'debriefs'` (there is no `source_health` row: that table's `source` is an `event.source`
and a debrief is not an event). The §2 note the route attaches is computed from that row plus what
is overdue: `partial` when something is missing or the result is not today's, `dead` when the feed is
dead or empty. A failing import never fails the build; it marks the feed `dead`, and this route
then says so. The note also carries (W-53/W-54) one sentence each about the asks ("Asks: N of M debriefs … have been read") and the answers
sent on to Hermes' memory ("Answers to Hermes: N sent, N waiting, N failing", with the job's own category reason when its last run failed
and a word when it has not run for 45 minutes) — counts only, never a word of an ask or an answer. W-55 adds "Repeats: N of M asks repeat an
earlier one; …" and W-56 ends that sentence with a second one, **"Links you broke: B of N."** (`B` the
links the rule made that the owner broke as "Not the same thing", `N` all the links the rule made, so `B/N` is
the rule's false-link rate as the owner sees it). It is left out when `answers.db` could not be read — never
printed as 0.

### `GET /debrief?date=<YYYY-MM-DD>&kind=<morning|catchup>&slot=<morning|afternoon|evening>`
What Hermes wrote for **one local day**. `date` is required; `kind` and `slot` are optional filters.
With `kind` the answer is **one** debrief — the newest of that kind that day (an evening catch-up beats
an afternoon one unless `slot` says which); with only `date` it is every debrief that day, newest
first (at most three). Items are exactly `/debrief/latest`'s, with `is_today` and `age_seconds`
computed against the API's clock; unlike `/debrief/latest` this route does **not** hide a row whose
`written_at_utc` is in the future — it is an explicit lookup.

```json
{"status": "ok", "reason": "1 debrief(s) for 2026-11-12",
 "date": "2026-11-12", "kind": "morning", "slot": null, "today": "2026-11-13", "window_days": 30,
 "results": [ … ]}
```

Absence is an answer, HTTP 200: `status: "not_found"`, `results: []`, and a `reason` that says which
kind of absence it is — the day **has not happened yet**, it is **outside the 30 days** the read
model keeps, or **none was written that day, or its file could not be used (see the debriefs note)**.
A `date` that is not a real calendar day, a `kind` outside the enum, or a `kind`/`slot` pair that
cannot go together (`morning` with `evening`; `catchup` with `morning`) is a 422 in the §2 envelope.
A read model built before the `debrief` table answers both routes `not_reported` with a `dead` note
that says to rebuild it.

### `GET /debrief/list?limit=<1..90>` — 30-day debrief archive (W-71)
Lightweight metadata list of every eligible debrief in the read model (those with `debrief_date <= today`
and `written_at_utc <= now`), newest first (`debrief_date DESC, written_at_utc DESC, id DESC`), sliced to
`limit` (default `30`, max `90`). Omits section prose (`sections`) and `audio_sections` so the archive
drawer stays small; tapping an entry fetches its full content via `GET /debrief?date=&kind=&slot=`.

```json
{"status": "ok", "reason": "4 debrief(s) in archive",
 "today": "2026-11-13", "window_days": 30, "total": 4,
 "results": [
   {"id": 202611132, "kind": "catchup", "slot": "afternoon", "debrief_date": "2026-11-13",
    "written_at_utc": "2026-11-13T20:54:00Z", "age_seconds": 3960, "is_today": true,
    "chars": 4120, "section_count": 11, "has_audio": true,
    "asks_extracted": true, "ask_count": 5, "answered_count": 1}]}
```

- `status` is `"ok"` when at least one eligible debrief exists, or `"not_reported"` (HTTP 200, `results: []`)
  when no debriefs are imported or the read model predates the `debrief` table — UNKNOWN, never "none".
- `has_audio` uses the same live file verification as `/debrief/latest` (`source_path` and `audio_path` never
  reach the wire). `ask_count` and `answered_count` are counts over `debrief_ask` + `answers.db` (if
  `answers.db` is unreadable, `answered_count` is `0` and the `answers` partial note is appended).
- `debrief_date` is a local calendar day (never `Date.parse` it); `written_at_utc` is the only timestamp.

### `GET /debrief/audio?date=<YYYY-MM-DD>&kind=<morning|catchup>&slot=<morning|afternoon|evening>` — one debrief's audio (W-48)
The `.ogg` (Opus in Ogg) for the debrief `GET /debrief?date=&kind=&slot=` would return — with `slot`
omitted, the newest of that `kind` that day. `date` and `kind` are required. **This is the one route
whose body is not the §2 envelope** — it streams the file — but every refusal is.

- `200` — `Content-Type: audio/ogg`, `Accept-Ranges: bytes`, `Content-Length`, `Cache-Control: no-store`
  (like every route, so a service worker never replays a spoken debrief it should re-ask for).
- `206` — a `Range: bytes=a-b` (or `a-`, or `-n`) request answers the slice with
  `Content-Range: bytes a-b/total`; `416` with `Content-Range: bytes */total` when the start is past
  the end. This is what lets a phone seek and resume without downloading the whole file.
- `404` — in the envelope (`results: []`, `error: {status: 404, detail: "no audio for that debrief"}`),
  and the **same** answer for every reason: no such debrief, no audio recorded for it, the file is
  gone, or the recorded path is not somewhere this route may serve from. The route never says which
  and never names a path.
- `422` — a `date` that is not a real day, a `kind` outside the enum, or a `kind`/`slot` pair that
  cannot go together, as for `GET /debrief`.

**What it may serve.** Only a path the **read model recorded** for that debrief (`debrief.audio_path`),
and only after the path is resolved — symlinks followed — to a regular, non-empty `.ogg` file inside
one of exactly two folders: Hermes' audio cache (`~/.hermes/profiles/personal/audio_cache/`, the
morning report's own ogg) and `readmodel/audio/` (the renders `speak.py` makes for everything Hermes
does not voice, i.e. the catch-ups). A `../` trick, an absolute path elsewhere, a link inside either
folder that points out of it, a directory, an empty file or a non-`.ogg` file is a `404`. No request
parameter ever names a file.

**Where the audio comes from, and when it shows.** `speak.py` runs on its own timer (never inside the
build), renders each debrief of the last three local days that has no playable audio, and leaves
`<kind>-<slot>-<date>.ogg` plus a `.json` manifest in `readmodel/audio/`. The 15-minute rebuild finds
the pair by name and records it as `audio_path`, only when the manifest agrees with the file's size and
with the debrief's current text. So a render is playable at the **next rebuild** after it lands, and a
catch-up Hermes rewrote is not played over its old words until it has been voiced again. A TTS outage
changes nothing: the text still shows and `has_audio` stays `false`.

### `POST /debrief/ask` — answer one of a debrief's asks (W-53)
Body `{"ask_id": "3f9a1c0d5b7e2a64", "state": "done" | "not_yet" | "wrong" | "open", "note": "…"}`.
`note` is optional, at most **500 characters** as sent (it is then trimmed and stripped of control
characters, and a blank note is stored as `null`); `open` **clears** the answer (the way to undo) and
drops any note. `ask_id` is 1-64 characters.

- `200` — the §2 envelope, `results: [{"ask_id", "answer"}]` where `answer` is exactly what
  `GET /debrief*` will now show (`null` after `open`), plus `already: true` when the latest answer
  already had that state and note (nothing was written), and `wrote: {"file": "answers.db", "table":
  "answer"}` (`null` when `already`).
- `404` — `ask_id` is not an ask of any debrief currently in the read model (a malformed id of up to 64
  characters is the same answer; a longer one is a `422`), in the §2 envelope; nothing is written. The id must be one `GET /debrief*` served.
- `422` — a `state` outside the four, a `note` over 500 characters, a missing field: the §2 envelope
  with field names only.
- `503` — `answers.db` could not be opened or written, or the read model is not built: nothing was
  written and the response says so. A client keeps its old state and says the answer was not saved.

**Where it writes.** One `INSERT` into the `answer` table of `readmodel/answers.db` (`seq`, `ask_id`,
`state`, `note`, `answered_at_utc`) — **append-only**: SQLite triggers refuse an `UPDATE` or `DELETE`, the
latest row per `ask_id` is the answer, and an undo is a new `open` row, so the history of changing one's
mind is kept. The file is created on first use, is gitignored, is never recreated by a build, and holds no
debrief text (an id, a state and the reader's own note). It never touches `lifeos.db`, any upstream store,
the vault or anything of Hermes'. **An answer is lifeos' own record and reaches nothing else** — whether
it should reach Hermes' memory is decision D-11.

### `POST /debrief/ask/break` — "Not the same thing": remove a repeat link (W-56)
Body `{"ask_id": "3f9a1c0d5b7e2a64"}` — the **later** ask, the one whose `repeats` is wrong. One verb: there is
no restore (the ask is then an ordinary unanswered ask; if the owner wants it answered, they answer it).

- `200` — the §2 envelope, `results: [{"ask_id", "repeats": null}]`, plus `already: true` when the link was
  already broken (nothing was written) and `wrote: {"file": "answers.db", "table": "link_break"}` (`null` when
  `already`). From now on `GET /debrief*` serves that ask with `repeats: null`, and every later rebuild keeps it so.
- `404` — `ask_id` is not an ask of any debrief currently in the read model (same rule as `POST /debrief/ask`).
- `409` — the ask is in the read model but repeats nothing and was never broken: there is no link to break;
  nothing is written. (A client only offers the control on an ask whose `repeats` it was served.)
- `422` — a missing or over-long (more than 64 characters) `ask_id`, in the §2 envelope, field names only.
- `503` — `answers.db` could not be opened or written, or the read model is not built: nothing was written.

**Where it writes.** One `INSERT` into the `link_break` table of `readmodel/answers.db` (`seq`, `ask_id`,
`twin_ask_id`, `broken_at_utc`), through the one writable `answers.db` handle. **Append-only**: triggers refuse
an `UPDATE` or `DELETE`, and `ask_id` is `UNIQUE`, so a link is broken at most once. `twin_ask_id` is the
ask it was linked to when it was broken (a record, not a pointer). It is **not** a new `answer` state, so
`answers_to_hermes.py` — which reads `answer` only — never sees it. The importer reads `link_break` read-only at
every build and writes no link for a broken ask; if it cannot read it, it writes **no** links that build.

### `POST /debrief/join` — conversational push-to-talk & typed follow-up (W-72, W-75, W-97, W-98)
Conversational "Join" interaction over the local LAN stack only (STT `:8899` faster-whisper, LLM `:30000`
local model, interactive TTS `:8880` faster-qwen3-tts — every host verified private/loopback with
redirects disabled; nothing leaves the LAN, nothing writes to `lifeos.db` or any upstream store).

Request body:
```json
{"debrief_id": 202611132, "section_index": 1, "ask_id": null,
 "question": "Mark that signed form ask done",
 "audio_b64": null, "audio_mime": "audio/webm",
 "speak": false, "spoken_style": true, "voice": "Abigail",
 "history": [{"role": "user", "content": "…"}, {"role": "assistant", "content": "…"}]}
```

- Provide either `question` (1–1000 chars) or `audio_b64` (base64 audio clip, max ~6 MB decoded);
  sending neither is a `422`. `debrief_id` selects the debrief to ground on (omitted → latest
  eligible debrief; unknown id → `404`). `section_index` marks the section the reader/listener paused on.
- `ask_id` (W-98, optional, 1–64 chars): anchors the conversation to a specific debrief ask (from the
  `Discuss` button). When present and found on the debrief, Join focuses on that ask's prompt/quote,
  defaults `section_index` to that ask's section if omitted, and pulls up to 6 matching recent source
  records (`email`, canonical `sms`, `calendar`, `ledger`, `notification`) from `lifeos.db` (`mode=ro`)
  so Join can explain where the item came from or propose a 1-tap `ask_answer` action carrying the
  owner's nuance note.
- `spoken_style` (W-97, optional boolean, default `false`): when `true` (or when `speak` is `true`),
  uses concise spoken-friendly plain-text phrasing so clients can decouple text delivery (`speak: false`)
  from background voice synthesis (`POST /debrief/join/speak`).
- `voice` (W-75, optional): selects the local LAN TTS voice from the verified allowlist
  (`Abigail`, `Ryan`, `Serena`, `Vivian`, `onyx`, `nova`); omitted defaults to `Abigail`; an unknown
  voice returns `422`.
- Grounded strictly in the selected debrief (sections + asks with ids & saved/carried answers),
  upcoming calendar blocks (`source='calendar'`, next 3 days), open `v_needs_you` (`section='top'`) rows,
  recent open ledger loops, and (when `ask_id` is supplied) matching source provenance records.
  The stable debrief/record context is placed ahead of the mutable local wall-clock timestamp so the
  local LLM server's prefix KV cache hits across follow-up turns (W-97).
- **Proposed actions (W-75, read-only until confirmed):** When the owner explicitly asks to update a
  specific debrief ask or dismiss a specific waiting item, the reply may carry a validated
  `proposed_action` (`null` otherwise):
  - `{"type": "ask_answer", "ask_id": "...", "state": "done"|"not_yet"|"wrong", "note": string|null, "label": "..."}`
  - `{"type": "dismiss", "kind": "event"|"conflict", "id": N, "label": "..."}`
  Every proposed `ask_id` or `(kind, id)` is verified in code against the grounded records (hallucinated
  ids are dropped). `POST /debrief/join` itself NEVER writes: the UI shows a 1-tap confirm pill that
  calls `POST /debrief/ask` or `POST /dismiss` only after the owner taps it.
- `200` — the §2 envelope with `results: [one item]`:
  `{"transcript", "answer", "audio_b64", "audio_mime", "tts_status", "voice", "proposed_action", "debrief_id", "section_index", "section_heading", "ask_id", "grounded_in": {"debrief", "asks", "calendar", "queue", "ledger", "provenance"}, "timings_ms": {"stt_ms": int|null, "llm_ms": int, "tts_ms": int|null, "total_ms": int}}`.
  `tts_status` is `"ok"` | `"disabled"` | `"unavailable"` (a TTS hiccup degrades cleanly to text
  instead of dropping the answer). `timings_ms` carries millisecond counts only (zero PII).
- `503` — local STT (for voice input) or local LLM unreachable, in the §2 envelope with a category
  sentence only (no raw upstream error bodies or user text).

### `POST /debrief/join/speak` — decoupled local voice synthesis for Join replies (W-97)
Synthesizes one Join text reply on the local LAN TTS lane (`:8880` faster-qwen3-tts, private/loopback
only, redirects disabled, zero DB writes) so the PWA can display Join's text reply immediately (~1 s)
while audio renders asynchronously in the background.

Request body: `{"text": "Plain text reply (1–1600 chars)", "voice": "Abigail"}`.
- Blank or >1600-char `text`, or an unknown `voice` outside `JOIN_VOICES`, returns `422`.
- `200` — the §2 envelope with `results: [one item]`:
  `{"audio_b64": str|null, "audio_mime": str|null, "tts_status": "ok"|"unavailable", "voice": str, "timings_ms": {"tts_ms": int}}`.
  A local TTS outage degrades cleanly to `200` with `tts_status: "unavailable"` and `audio_b64: null`.

### `POST /feedback/draft` — local zero-PII backlog card drafter (W-99)
Turns typed or spoken in-app feedback (plus optional non-PII UI context and follow-up answers) into a
plain-English, zero-PII Kaneo backlog card draft using the local LAN stack only (STT `:8899`, LLM
`:30000`; private/loopback only, redirects disabled, zero writes to Kaneo or any SQLite DB).

Request body:
```json
{"text": "Make Join faster when voice is on", "audio_b64": null, "audio_mime": "audio/webm",
 "category": "auto",
 "context": {"screen": "debrief", "sheet": "join", "pillar": null, "display_mode": "standalone", "form_factor": "mobile"},
 "clarifications": [{"question": "…", "answer": "…"}]}
```
- Provide `text` (1–1500 chars) or `audio_b64` (max ~6 MB decoded); neither → `422`.
- `category`: `"auto"` | `"bug"` | `"idea"` | `"ux"`.
- Deterministic zero-PII scrubber strips emails, phone numbers, raw ISO timestamps, token prefixes,
  and known `person` names from `lifeos.db` (`mode=ro`) before returning the draft (`pii_redacted: bool`).
- `200` — §2 envelope with `results: [one item]`:
  `{"transcript": str, "draft": {"title", "category", "priority", "for_you", "why", "next_step", "labels"}, "follow_up_questions": [str], "ready_to_queue": bool, "pii_redacted": bool, "context": {...}}`.
  `follow_up_questions` has 0–2 short optional questions (empty when the note is already clear so the
  owner can queue in 1 tap; when present, the owner may either answer & refine or queue immediately).

### `POST /feedback/submit` — queue sanitized feedback to loopback Kaneo backlog (W-99)
Validates a reviewed feedback card against the deterministic zero-PII guard (refusing with `422` if
any personal name, email, phone, raw timestamp, or secret pattern remains — never touching Kaneo),
files a `[lifeos]` card in Kaneo `Projects` (`PRJ`, `backlog` column) via the strictly loopback MCP
bridge (`http://127.0.0.1:5174/mcp`, redirects disabled), and saves an atomic sanitized record in
gitignored `readmodel/feedback/` (pruned to newest 50, zero SQLite writes).

Request body:
`{"title", "category": "bug"|"idea"|"chore", "priority": "low"|"medium"|"high", "for_you", "why", "next_step", "labels": [...], "context": {...}, "client_key": str|null}`.
- `200` — §2 envelope with `results: [one item]`:
  `{"feedback_id", "status": "queued_kaneo"|"saved_local", "kaneo_ticket": "PRJ-N"|null, "title", "category", "priority", "labels", "created_at_utc", "error": str|null}`.
  If loopback Kaneo is temporarily unreachable, the card is honestly saved with `status: "saved_local"`
  and `kaneo_ticket: null` (never lost, never falsely reported queued).

### `GET /feedback/list?limit=<1..50>` — recent in-app feedback submissions (W-99)
Newest-first list of sanitized feedback records from `readmodel/feedback/` (`created_at_utc DESC`,
default `limit=20`). Each item has the same shape as `POST /feedback/submit`. Zero writes.

### `POST /prep` — relationship & event prep brief in text and audio (W-84, W-86)
Read-only personal relationship & event prep over `readmodel/lifeos.db`, `readmodel/answers.db`, and
loopback Hindsight (`127.0.0.1:8889`, `obsidian` bank) via the shared `readmodel/prep_context.py`
gatherer. All AI calls stay strictly on the local LAN/loopback (STT `:8899`, LLM `:30000`, fast
TTS `:8880`, long-form TTS `:8882`, Hindsight `:8889`; redirects disabled; zero writes to any SQLite
DB). Finished briefs and audio files are stored atomically in gitignored `readmodel/preps/`
(pruned to the newest 25) so mobile sleep, phone calls, or app reloads never lose an in-flight or
completed brief.

Request body:
```json
{"query": "Prep me for ALICE",
 "event_id": null,
 "audio_b64": null, "audio_mime": "audio/webm",
 "depth": "auto",
 "speak": true, "voice": "Abigail",
 "async_job": false}
```

- Provide at least one of `query` (1–300 chars), `event_id` (calendar event id in `lifeos.db`), or
  `audio_b64` (max ~6 MB decoded, transcribed locally via `:8899`); sending none returns `422`.
  An unknown `event_id` returns `404`.
- `depth`: `"auto"` (default) | `"quick"` | `"deep"`. In `"auto"`, selects `"deep"` when the query
  explicitly asks for a deep dive (`prep_context.wants_deep_dive`) or when the spoken script exceeds
  1,500 chars; otherwise `"quick"`.
- `voice`: optional allowlist (`Abigail`, `Ryan`, `Serena`, `Vivian`, `onyx`, `nova`); unknown voice
  returns `422`.
- `async_job` (W-86, default `false`):
  - `false` — runs synchronously, saves to `readmodel/preps/`, and returns **`200`** with the full
    brief (`status: "ready"`, `job_id`, `has_audio`, `audio_url`, plus inline `audio_b64`).
  - `true` — validates input (running local STT first if `audio_b64` was supplied), creates a
    durable `running` job record in `readmodel/preps/`, spawns a server background worker, and
    returns **`202 Accepted`** immediately with `{"job_id", "target", "transcript", "event_id", "status": "running", "phase": "gathering", "depth_used", "voice", "started_at_utc", "finished_at_utc": null, "has_audio": false, "audio_url": null}`.
    The worker updates `phase` (`gathering` → `writing` → `voicing` → `ready` | `failed`) so clients
    can safely close, switch apps, or reload and resume via `GET /prep/list` and `GET /prep/{job_id}`.
- **Auto-chosen local audio:** `"quick"` synthesizes via fast `:8880` (`tts_lane: "fast"`); `"deep"`
  uses long-form `:8882` (`tts-long`, `tts_lane: "longform"`), automatically falling back to `:8880`
  (`tts_lane: "fast"`) if `:8882` is unavailable, or text-only (`tts_status: "unavailable"`,
  `tts_lane: "none"`) if both are unavailable.
- `200` — the §2 envelope with `results: [one item]`:
  `{"job_id", "status", "phase", "target", "transcript", "event_id", "depth_used", "summary", "sections": [{"heading", "text"}], "spoken_script", "has_audio", "audio_url", "audio_b64", "audio_mime", "tts_status", "tts_lane", "voice", "started_at_utc", "finished_at_utc", "last_touchpoint_at_utc", "awaiting_reply", "coverage_gaps", "grounded_in", "error"}`.
  `grounded_in` carries integer source counts only (`people`, `sms`, `sms_archive_matches`, `message_notifications`, `email`, `calendar`, `crossref`, `ledger_open`, `ledger_entries`, `debrief_mentions`, `debrief_asks`, `hindsight_facts`).
  Every timestamp carries `_utc` (`started_at_utc`, `finished_at_utc`, `last_touchpoint_at_utc`).
  `data_notes` carries the timeline feed notes so coverage gaps remain visible.
- `503` — local STT (for voice input) or local LLM unreachable, in the §2 envelope with a category
  sentence only.

### `GET /prep/list?limit=<1..50>` — active & saved prep briefs (W-86)
Lightweight newest-first list of server-side prep jobs stored in `readmodel/preps/` (`started_at_utc DESC`,
default `limit=20`). Omits full `sections`, `spoken_script`, and `audio_b64` so polling stays tiny.
Any job still marked `running` older than 5 minutes (e.g. interrupted by a server restart) is surfaced
as `status: "failed"` with a category note rather than stuck forever.
Response envelope carries `running_count`, `ready_count`, and `results[]` of:
`{"job_id", "status", "phase", "target", "transcript", "event_id", "depth_used", "summary", "has_audio", "audio_url", "tts_status", "tts_lane", "voice", "started_at_utc", "finished_at_utc", "last_touchpoint_at_utc", "awaiting_reply", "error"}`.

### `GET /prep/{job_id}` — one prep brief by id (W-86)
Returns the full stored brief (`results: [one item]`, same shape as `POST /prep` with `audio_b64: null`
— clients stream audio from `audio_url`). Invalid `job_id` (not `^[a-f0-9]{12,32}$`) or missing job
returns `404` in the §2 envelope.

### `GET /prep/{job_id}/audio` — stream one prep brief's saved audio (W-86)
Streams the `.wav` or `.ogg` saved beside `<job_id>.json` inside `readmodel/preps/` (`Accept-Ranges: bytes`,
`Cache-Control: no-store`; supports `206` / `416` byte ranges). Symlinks are resolved strictly inside
`readmodel/preps/`; any invalid id, missing audio, or escaped path returns a uniform `404` in the §2
envelope without revealing paths.

### `GET /calendar?days=<1..14>` — upcoming calendar blocks for Today's deck (W-71)
Read-only projection over `event` where `source = 'calendar' AND ignored_at IS NULL`, ordered by
`occurred_at_utc ASC, id ASC` (never `occurred_at` — §4 rule 1), capped at 20 rows. Default `days=3`.
Includes:
- timed blocks (`all_day = 0`) starting in `[now - 2h, now + days]` or currently in progress (`end >= now`), and
- all-day blocks (`all_day = 1`) starting in `[today 00:00 America/Chicago, now + days]`.

```json
{"status": "partial", "reason": "2 upcoming calendar block(s) in the next 3 day(s)",
 "today": "2026-11-03", "window_days": 3,
 "results": [
   {"id": 9102, "title": "Block with ALICE",
    "start_at_utc": "2026-11-04T20:00:00Z", "end_at_utc": "2026-11-04T21:00:00Z",
    "time_basis": "local_naive", "all_day": false, "channel": "calendar",
    "crossref_count": 1}]}
```

- `data_notes` always carries the `calendar` feed note (`ROUTE_FEEDS["calendar"]`).
- `status` mirrors `calendar` feed health (`"ok"` when `visibility='full'`, `"partial"` when
  `visibility='partial'`, `"not_reported"` when `visibility='none'` or missing). When `status` is
  `"not_reported"`, `results` is `[]` and the client must state the gap rather than claim a free day.
- Every timestamp carries `_utc`: `start_at_utc` (from `occurred_at_utc`) and `end_at_utc` (from
  `window_end_at` when canonical UTC, else `null`). Raw `occurred_at` never reaches the wire.
- `crossref_count` is the count of real (`match_basis = 'person_time_window'`) rows in `v_crossref`
  pointing at this calendar event id, so the UI can jump straight to `GET /crossref?event_id=<id>`.

### `GET /mail?limit=<1..20>` — recent emails for Today's deck (W-73)
Read-only projection over `event` where `source = 'email' AND ignored_at IS NULL`, ordered by
`occurred_at_utc DESC, id DESC` (never `occurred_at` — §4 rule 1), default `limit=6`.

```json
{"status": "partial", "reason": "3 recent email(s)", "limit": 6,
 "results": [
   {"id": 3000000001, "sender": "ALICE", "subject": "Confirmation needed by Friday",
    "preview": "Could you send back the signed permission slip before Friday?",
    "body": "Could you send back the signed permission slip before Friday?",
    "occurred_at_utc": "2026-11-03T20:10:00Z", "time_basis": "utc", "has_action": true}]}
```

- `data_notes` always carries the `email` feed note (`ROUTE_FEEDS["mail"]`).
- `status` mirrors `email` feed health (`"ok"` | `"partial"` | `"not_reported"` when `visibility='none'`
  or missing). Every timestamp carries `_utc` (`occurred_at_utc`).

### `GET /search?q=<2..120>&source=<all|debrief|email|calendar|ledger|sms|notification>&limit=<1..50>` (W-73)
Read-only local search across canonical `event` rows (`source != 'sms' OR source_store = 'sms'`,
honoring §4 rule 2 so SMS is never double-counted) and `debrief` sections, sorted newest-first by
`occurred_at_utc DESC`.

```json
{"query": "dentist", "source": "all", "total_returned": 2,
 "results": [
   {"kind": "debrief", "id": 202611032, "source": "debrief", "channel": "afternoon",
    "title": "Catch-up · 2026-11-03", "snippet": "BOB has the dentist at 4:00…",
    "occurred_at_utc": "2026-11-03T20:54:00Z", "time_basis": "utc",
    "debrief_date": "2026-11-03", "debrief_kind": "catchup", "debrief_slot": "afternoon"},
   {"kind": "event", "id": 401, "source": "calendar", "channel": "calendar",
    "title": "Dentist appointment", "snippet": "4:00 pm with BOB",
    "occurred_at_utc": "2026-11-03T22:00:00Z", "time_basis": "local_naive",
    "debrief_date": null, "debrief_kind": null, "debrief_slot": null}]}
```

- `data_notes` carries `TIMELINE_FEEDS` so coverage gaps (e.g. RCS 1:1 hole, rolling calendar window)
  stay visible beside search results. Queries under 2 characters return `422`.

### `GET /ledger?kind=<open|entries|all>&limit=<1..100>` — Family Ledger household hub (W-76)
Read-only projection over `event` where `source = 'ledger' AND ignored_at IS NULL`, ordered by
`occurred_at_utc DESC, id DESC` (never `occurred_at` — §4 rule 1).

```json
{"status": "ok", "reason": "2 open ledger item(s)", "kind": "open", "limit": 40,
 "counts": {"open": 2, "entries": 1, "total": 3},
 "results": [
   {"id": 9801, "ledger_date": "2026-11-03", "entry_kind": "open_item",
    "text": "Confirm BOB's winter soccer registration before Friday",
    "occurred_at_utc": "2026-11-03T06:00:00Z", "time_basis": "local_naive"}]}
```

- `kind=open` (default) filters `raw.upstream_kind = 'ledger_open_item'`; `kind=entries` filters
  `raw.upstream_kind = 'ledger_entry'`; `kind=all` returns both.
- `counts` carries exact SQL counts of non-ignored `open`, `entries`, and `total` rows.
- `status` mirrors `source_health` for `source = 'ledger'` (`"ok"` | `"partial"` | `"not_reported"`
  when `visibility = 'none'` or missing). Every timestamp carries `_utc` (`occurred_at_utc`).
- Dismissing an open item uses the existing `POST /dismiss` (`{"kind": "event", "id": <id>}`) route.

### `GET /proposals` — weekly self-improvement proposals (W-63, W-90)
Read-only projection over the newest weekly file in `readmodel/proposals/<ISO week>.json` (written by
`readmodel/proposals.py`, W-62) joined with the latest per-proposal answer in `readmodel/proposal_answers.db`
and the append-only apply ledger in `readmodel/proposal_applies.db` (read strictly `mode=ro`, W-90).

```json
{"status": "ok", "week": "2026-W47", "generated_at_utc": "2026-11-16T10:20:00Z",
 "window_days": 14, "line": "2 proposals from 9 slow answers, 2 re-sends",
 "unanswered_count": 2,
 "friction_counts": {"slow_answer": 9, "resend": 2, "job_failed": 0, "correction": 1,
                     "ask_wrong": 0, "ask_back": 0, "ask_ignored": 0},
 "not_measured": {},
 "results": [
   {"id": "a1b2c3d4e5f60708", "kind": "resend", "count": 2,
    "first_at_utc": "2026-11-10T14:00:00Z", "last_at_utc": "2026-11-14T18:22:00Z",
    "quote": null, "capability_id": "setting:telegram.reactions",
    "capability_title": "Acknowledge messages with a Telegram reaction while thinking.",
    "capability_state": "available_off", "capability_source": "installed",
    "how": "setting: hermes config set telegram.reactions true", "touches": ["setting"], "caution": false,
    "change": "Turn on Telegram reactions so messages show received right away.",
    "test": "Send a short message and confirm a reaction appears within a few seconds.",
    "undo": "Set telegram.reactions back to false in config.yaml.",
    "answer": null,
    "apply_status": null,
    "apply_note": null,
    "applied_at_utc": null,
    "kaneo_ticket": null}]}
```

- `status`: `"ok"` when the latest week file loaded cleanly · `"partial"` when `proposals.status` says
  the most recent run failed and an older week is being served (or `proposal_answers.db` /
  `proposal_applies.db` could not be read) · `"not_reported"` when no weekly file exists yet
  (`results: []`, `week: null`).
- `friction_counts` carries every friction kind for the window, including kinds with zero count or no
  proposal; `not_measured` names any kind the friction log skipped (never shown as `0`).
- Every timestamp field carries `_utc`: `generated_at_utc`, `first_at_utc`, `last_at_utc`,
  `answer.answered_at_utc`, and `applied_at_utc`.
- `answer` is `null` (unanswered or cleared via `"open"`) or
  `{"state": "approve" | "not_now" | "never", "note": string | null, "answered_at_utc": ISO-Z}`.
- **Apply status (W-90, W-91, G5):** `apply_status` is one of `null | "waiting_undo" | "applied" |
  "rolled_back" | "failed" | "queued_kaneo" | "needs_harness"`, paired with a factual `apply_note`
  (string or `null`, counts/dates/category reasons only, never personal text), `applied_at_utc`
  (ISO-Z when `apply_status == "applied"`, else `null`), and `kaneo_ticket` (`"PRJ-N"` when
  `apply_status == "queued_kaneo"`, else `null`).
  - Tier-1 safe approvals (non-`caution`, non-`secret_named` `setting:` boolean leaves and bundled
    `skill:` installs) show `"waiting_undo"` during the 10-minute undo window (`"Approved — applying in ~N min (tap Undo to cancel)"`)
    or until the next `lifeos-apply.timer` tick, then `"applied"` (`"Applied on <YYYY-MM-DD> · verified active (tap Undo to roll back)"`),
    or `"failed"` (`"Apply failed — rolled back cleanly (<reason>)"`). Clearing an applied approval
    (`state: "open"`) shows `"waiting_undo"` (`"Undo recorded — rolling back on next applier tick"`)
    until the applier finishes and records `"rolled_back"`.
  - Complex / Tier-2 approvals (`update:`, `plugin:`, `frontier:`/`access`, `caution` or
    `secret_named` settings) wait out the 10-minute undo window (`"waiting_undo"`, `"Approved — queuing on Kaneo in ~N min (tap Undo to cancel)"`),
    then `readmodel/apply_proposals.py` files a zero-PII card on loopback Kaneo (`Projects` / `PRJ`,
    `backlog`) and records `"queued_kaneo"` + `kaneo_ticket: "PRJ-N"` (`"Queued on Kaneo (PRJ-N) for harness execution"`).
    If loopback Kaneo is temporarily unreachable, `apply_status` stays `"needs_harness"` (`"Approved — awaiting Kaneo queue on next applier tick (tap Undo to cancel)"`) until the next tick succeeds.
  - The FastAPI process itself NEVER applies changes or calls Kaneo and opens `proposal_applies.db`
    strictly read-only (`mode=ro`), keeping the API writable-handle pin unchanged.

### `POST /proposal` — record Approve / Not now / Never on a proposal (W-63, W-90, W-91)
Body `{"proposal_id": "a1b2c3d4e5f60708", "state": "approve" | "not_now" | "never" | "open", "note": null | "<=500>"}`.
`state: "open"` clears an answer (undo) and drops any note. `proposal_id` is 1–64 characters.

- `200` — the §2 envelope, `results: [{"proposal_id", "answer", "apply_status", "apply_note", "applied_at_utc", "kaneo_ticket"}]`
  (`answer` is `null` after `open`), plus `applied: false` (the API never applies directly),
  `already: true` when the latest answer already had that state and note (nothing written), and
  `wrote: {"file": "proposal_answers.db", "table": "proposal_answer"}` (`null` when `already`).
- `404` — `proposal_id` is not in any weekly proposal file currently under `readmodel/proposals/`;
  nothing is written.
- `422` — bad `state`, `note` over 500 chars, or missing/over-long `proposal_id`.
- `503` — `proposal_answers.db` could not be opened or written; nothing was written.

**Where it writes.** One `INSERT` into the append-only `proposal_answer` table of
`readmodel/proposal_answers.db` (`seq`, `proposal_id`, `state`, `note`, `answered_at_utc`), through the
one writable handle `open_proposal_answers_writer()` (pinned in `api/tests`). SQLite triggers refuse
`UPDATE` and `DELETE`; the latest row per `proposal_id` wins. The file is gitignored, survives every
read-model rebuild, and the API writes nothing else on the box. `proposals.py` reads it read-only:
`never` is never proposed again, `approve` is not proposed again, and `not_now` is held back for 30 days.
`readmodel/apply_proposals.py` (separate timer, W-90) reads `proposal_answers.db` read-only and executes
settled Tier-1 approvals after the 10-minute undo window.

### `GET /crossref?event_id=<id>` — EXPERIMENTAL
Backed by `v_crossref`. Every item carries `match_basis`:

- `"person_time_window"` — a real cross-reference (shared person + inside the window).
- `"name_coincidence"` — do not render as a connection; render as "possibly related".

**Every item also carries its own absolute instants — `related_at_utc` (the message) and
`meeting_start_at_utc`/`meeting_end_at_utc` (the calendar row) — and `minutes_relative` must be
derivable from them.** Added 2026-11-04 at H's request: a row that says "1.1d before" without saying
*when* leaves the client unable to place the message on a timeline, and a delta with no instant
behind it cannot be checked. A client that recomputes `meeting_start_at_utc − related_at_utc` must
get the same number the API reported; if it does not, one of them is wrong and the payload should be
treated as untrustworthy rather than rendered.

**Naming rule, inherited from the read model: every timestamp field on the wire carries the `_utc`
suffix.** There are no suffixless timestamp fields anywhere in a response. This is not pedantry —
`v_crossref` used to project corrected UTC under the names `meeting_at`/`meeting_start_at`/
`meeting_end_at`/`related_at`, and three consumers made three different guesses about what those
meant (the API's own comment claimed `related_at` "is the raw upstream stamp", which was false on
that build). A suffixless timestamp name in a system that keeps raw and corrected columns side by
side is an assumption the consumer has to invent. Renamed 2026-11-04 at both layers so the view and
the payload agree.

**The delta is suppressed at the API, not merely un-rendered by the client.** For
`match_basis = 'name_coincidence'`, `minutes_relative` is `null` with
`minutes_relative_suppressed: true`. A number that must never be displayed should not be on the
wire — that is where guards work (see the RCA). Note the deliberate asymmetry: the absolute instants
*are* still sent for those rows, because they are facts about the rows; the delta is an
*interpretation* that implies temporal relevance, and an accidental pairing has not earned it. A
client must therefore not reconstruct the delta for a name-coincidence from the instants it was
given.

**Assert deltas in SQL, and allow ±1 minute on any reconstruction done outside SQLite.** First run
of the recomputation check flagged 4/390 rows by one minute: `julianday()` carries float precision,
so a nominal half-minute arrives as −2649.4999997 and `ROUND` lands the other way from a Python
reconstruction. Exact agreement is asserted where the arithmetic lives; a foreign reconstruction is
allowed a minute. This is the shape of a false alarm worth naming before it costs a cycle.

Measured reality that the UI must not hide: median 0 matches per calendar event, 11/41 events
have any when participant-gated. A mostly-empty experimental view reported honestly is worth
more than a full one that is wrong.

### `GET /event/<id>` → one event row, for following a reference
Added 2026-11-03 because §3 tells a client that needs a conflict's event instant to "follow
`addressable_by.event_id` and re-read that row" — and there was no route to re-read it with. A
contract that instructs a jump must provide the jump; the alternative (denormalising the event's
title/time onto the conflict item in `/inbox`) duplicates a value the read model already owns and
lets the two copies disagree.

- Backed by the `event` primary key; envelope as everywhere; `limit`/`before` do not apply.
- Returns the row even if `ignored_at` is set, with `ignored_at` in the payload — a dismissed row
  is still evidence, and a conflict pointing at it must be able to explain itself.
- 404 when the id does not exist. A conflict whose `event_id` no longer resolves is not this
  route's problem: the client renders the conflict without the jump.
- **Only `*_utc` columns go on the wire.** `occurred_at` (the upstream witness, verbatim, see §4
  rule 6) is deliberately absent from responses: it is for reconciliation inside the read model,
  and putting a bare date like `2026-10-25` in a JSON field named `*_at` invites a client to
  `Date.parse` it in the viewer's local zone, which is the original bug wearing a new hat.

### `POST /dismiss` — body `{"kind": "conflict"|"event", "id": 412, "restore": false}`
Sets `ignored_at` to now (UTC) on the `event` or `conflict` row. `restore: true` clears it again
(undo); both directions are idempotent, and the response says which happened via `restored`.
**Dismissal is not resolution.** It never writes `resolved_at`/`resolution` — a dismissed conflict
is one the person chose not to act on, a resolved one was replied to, paid, or corrected. Collapsing
the two would destroy the only real engagement signal this dataset will ever carry, so a client must
never render a dismissed row as "handled". This is the app's only write that **mutates evidence**;
`POST /listen` below is append-only telemetry. The attention
rubric deliberately has **no** engagement term because there is no engagement data yet — dismissal
is stored, never fed back into ranking, and the UI must not imply learning.

> **Contract defect fixed 2026-11-03 (D2).** This section promised `kind: "conflict"` while
> `conflict.ignored_at` **did not exist** — the column was on `event` only, and `v_inbox`'s conflict
> arm filtered on `resolved_at IS NULL` alone. So the app's single write could not dismiss **737 of
> the 904 queue rows**, and had it been written it still would not have left the queue. An API agent
> returned `501` for that case rather than a `200` that wrote nothing, which was the right call.
> The schema now has `conflict.ignored_at`, the view filters it, `conflict_open_idx` agrees with the
> view, and the validator proves a dismissed conflict leaves the queue without faking a resolution.

### `POST /listen` — append-only attention telemetry (**route defined first; the client does not send it yet**)
Body: `{"target": "brief"|"topic"|"event"|"audio"|"crossref", "target_ref": "…",
"brief_date": "YYYY-MM-DD", "started_at_utc": "…", "ended_at_utc": "…",
"seconds_listened": 41.5, "completion": 0.6, "device": "pwa"}` → **202** `{"recorded": true, "listen_id": N}`.

Why the route precedes the caller: `listen_history` exists so the brief can eventually learn what is
actually read, and the user's decision on 2026-11-04 was **contract + API first, client after** —
a front-end posting at a route that isn't in this document is how fixtures end up teaching fictions
(the same reason fixture servers may not advertise `DELETE /dismiss`).

Hard rules on this route:

- **A notification is not a listen, and a render is not a listen.** The server never synthesises
  rows from the notification stream, and the client must not report a card merely being painted.
  `target='event'` requires a deliberate open/expand. A table full of impressions is not a measure of
  attention; it is a table that will later train the brief to be wrong.
- **Request-body instants carry `_utc` even though this is an input.** That is a deliberate exception
  to the `/timeline` parameter leniency: the client *constructs* these values, so the name has to say
  which clock they came from (a browser `Date.toISOString()` is real UTC; a hand-formatted device
  wall-clock string is not). They map to the DB's `started_at`/`ended_at`, which are allowlisted
  our-own-write stamps — the API writes them from the received value and stamps `created_at` with the
  **server's** receipt instant. A large gap between the two is a data-quality finding to report, not
  something to silently correct.
- **Validate, never clamp.** `seconds_listened >= 0`; `completion` within 0..1; `ended_at_utc >=
  started_at_utc`; `target` within the enum; a `target='brief'` row must resolve to a real
  `brief.id`/`brief_date`. Reject with 422 and a reason. Clamping an impossible duration hides a
  broken client, which is the opposite of what this table is for.
- **Response carries no suffixless timestamp field** — §4(9) applies to the response like every
  other route.
- **No learning yet.** Ranking never reads `listen_history`, and the UI must not imply that it does —
  same honesty rule as dismissal (§ above).
- **Superseded by `POST /telemetry` (W-87)** — kept intact for backwards compatibility and later retirement.

### `POST /telemetry` — first-party PWA usage telemetry, collect-only (W-87)
Batched, structural, zero-PII usage events from the LifeOS PWA, written append-only to
`readmodel/telemetry.db` (gitignored, survives every `lifeos.db` rebuild, zero swap-lock contention).

Request body (`extra="forbid"` — unrecognised keys are refused with `422`):

```json
{
  "events": [
    {
      "session_id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
      "event_type": "screen_dwell",
      "occurred_at_utc": "2026-11-23T21:14:05Z",
      "display_mode": "standalone",
      "form_factor": "mobile",
      "screen": "debrief",
      "sheet": null,
      "control_id": null,
      "target_ref": "debrief:2026-11-23/catchup/evening",
      "dwell_ms": 42300,
      "audio_ms": null,
      "meta": {"completion": 0.62}
    }
  ]
}
```

- **`events`**: non-empty list, `1 <= len(events) <= 50`.
- **`session_id`**: ephemeral per-launch token matching `^[A-Za-z0-9_-]{8,64}$`.
- **`event_type`**: closed enum `session_start | session_end | screen_dwell | action | audio_segment`.
- **`occurred_at_utc`**: ISO-8601 instant with timezone (`Z` or explicit offset; normalized to fixed-width
  `YYYY-MM-DDTHH:MM:SSZ` on write; naive timestamps are rejected with `422`).
- **`display_mode`**: `standalone | browser`. **`form_factor`**: `mobile | desktop`.
- **`screen`**: closed enum `today | watch | debrief | proposals | records | queue | timeline | ledger | prep | infra | brief | ask`.
- **`sheet`**: optional closed enum `null | settings | debrief_history | mail_detail | join | prep | crossref | media_player | media_channels | media_save`.
- **`control_id`**: optional `^[a-z0-9_.-]{1,64}$` — **required** for `event_type="action"`.
- **`target_ref`**: optional opaque structural identifier matching `^[a-z0-9:_./-]{1,96}$` (no spaces,
  no prose, no search queries, no person names).
- **`dwell_ms`**: integer `0..86_400_000` — **required** for `screen_dwell`, must be `null` for `audio_segment`.
- **`audio_ms`**: integer `0..86_400_000` — **required** for `audio_segment`, must be `null` for `screen_dwell`.
  Screen dwell and audio listening are strictly separate signals (locking the phone pauses `screen_dwell`
  while `audio_segment` records screen-off playback with `meta.screen_hidden: true`).
- **`meta`**: optional flat dict (max 8 keys) of allowlisted numeric/boolean fields only — **never strings**:
  `completion` (`0.0..1.0`), `playback_rate` (`0.5..3.0`), `result_count` (`0..100000`),
  `section_index` (`0..500`), `screen_hidden` (`bool`), `queued_offline` (`bool`). Any unknown key or
  string value returns `422`.
- **Validate, never clamp.** Any bad enum, negative/over-max duration, missing required field, extra key,
  or naive timestamp returns `422` in the §2 envelope; nothing in the batch is written.
- **`202 Accepted`**: §2 envelope with `results: [{"recorded": N, "received_at_utc": "…Z"}]`, plus
  `recorded`, `received_at_utc`, and `wrote: {"file": "telemetry.db", "table": "telemetry_event"}`.
- **`503`**: `telemetry.db` could not be opened or written; nothing was written.
- **Collect-only (G5):** Nothing in ranking, ordering, or proposals reads `telemetry.db` yet, and the UI
  never claims that it adapts. Settings provides a local `"Pause usage telemetry"` toggle
  (`lifeos.telemetry.paused`) that stops recording, queueing, and posting.

### `GET /media`, `POST /media/save`, `POST /media/state`, `POST /media/download`, `POST /media/engage`, `GET /media/{video_id}/stream`, `GET /media/channels`, `POST /media/channel` — Curated 5-pillar Watch & Listen shelf (W-103)
Read/curate surface over gitignored `readmodel/media/` (`channels.json`, `catalog.json`, `inbox.json`,
`history.json`, `media.status`, `downloads/`) plus read-only loopback Engage show/episode ingestion (`127.0.0.1:8899`)
and nightly zero-PII YouTube + Podcast discovery. Zero SQLite writes in `api/main.py`; zero cloud LLMs;
Shorts (`/shorts/`, `#shorts`, and `duration_seconds < 120`) are always stripped.
Media identifiers match `MEDIA_ID_RE` (`^[A-Za-z0-9_-]{11}$` for YouTube, `^pod_[0-9a-f]{16}$` for Podcasts).

- **`GET /media?pillar=<slug|unclassified>&duration=<quick|standard|deep>&kind=<youtube|podcast>&bedtime=<true|false>`**
  - Returns **200** in the §2 envelope with:
    - `status`: `"ok" | "partial" | "not_reported"` (explicitly `"not_reported"` before first curation run)
    - `reason`: honest human status sentence
    - `curation_mode`: `"llm" | "rule_fallback" | "not_reported"`
    - `last_curated_at_utc`: canonical UTC or `null`
    - `last_discovery_at_utc`: canonical UTC of last nightly interest/goal discovery run, or `null`
    - `channels_count`: integer (trusted YouTube channels)
    - `engage_shows_count`: integer (subscribed podcast shows seen from Engage)
    - `engage_url`: canonical Engage PWA URL (`https://engage.example.com/`)
    - `counts`: `{"total": N, "by_pillar": {"faith_people": N, "health": N, "career": N, "creative_learning": N, "life_ops": N, "unclassified": N}, "by_kind": {"youtube": N, "podcast": N}, "bedtime": N, "bedtime_ready": N, "discovered": N, "inbox": N}` (unfiltered active totals)
    - `momentum`: `{"week_watched": N, "week_minutes": N, "by_pillar": {...5 pillars...}, "recent": [{"video_id", "media_kind", "title", "pillar", "takeaway", "watched_at_utc", "duration_seconds"}]}`
    - `results`: finite list (`<= 4` curated picks per pillar + unwatched saved inbox links; when `bedtime=true`, filtered to `bedtime_fit=true` sorted ready-to-listen first), each item containing:
      `video_id`, `media_kind` (`"youtube" | "podcast"`), `title`, `channel_id`, `channel_title`, `pillar`, `pillar_source`, `origin` (`"rss" | "frontier" | "inbox" | "engage" | "discovery"`), `url`, `embed_url` (`youtube-nocookie.com/embed/<id>?rel=0...` or `null` for podcasts), `engage_url` (`https://engage.example.com/` for podcasts or `null`), `in_engage` (`bool`), `can_follow_in_engage` (`bool`), `discovery_reason` (`string | null`), `bedtime_fit` (`bool`), `published_at_utc`, `duration_seconds`, `duration_bucket` (`"quick" | "standard" | "deep" | null`), `quality_score`, `why_it_matters`, `takeaway_prompt`, `ad_free_video_ready`, `ad_free_audio_ready`, `download_status` (`"none" | "downloading" | "ready" | "failed"`), `download_kind` (`"video" | "audio" | null`).
  - Invalid `pillar`, `duration`, or `kind` returns **422**.
- **`POST /media/save`** `{url, pillar?, auto_download?: true}` → **202** `{video_id, pillar, origin: "inbox", download_status}`. Rejects `/shorts/` and non-YouTube URLs with **422**. Enriches metadata + local LLM summary and optionally starts ad-free SponsorBlock download in background.
- **`POST /media/state`** `{video_id, state: "watched"|"dismissed"|"unwatched", takeaway?}` (`takeaway <= 280` chars) → **200** `{video_id, media_kind, state, pillar, takeaway, watched_at_utc, updated_at_utc}` (`404` unknown `video_id`, `422` invalid input).
- **`POST /media/download`** `{video_id, kind: "video"|"audio"}` → **202** `{video_id, kind, download_status}` (`404` unknown `video_id`, `422` invalid input or `kind="video"` on a podcast).
- **`POST /media/engage`** `{video_id}` → **200** `{video_id, in_engage: true, already_subscribed, engage_url}` subscribing a discovered podcast show feed in Engage (`127.0.0.1:8899/api/subscriptions`) so transcripts & timestamped notes can be opened there (`404` unknown `video_id`, `422` non-podcast or missing RSS feed URL, `502` Engage unreachable).
- **`GET /media/{video_id}/stream?kind=video|audio`** → **200** / **206 Partial Content** (`Accept-Ranges: bytes`, `Cache-Control: no-store`) serving symlink-confined `video/mp4` or `audio/mp4` from `readmodel/media/downloads/`, or **404** when absent/confined out. Never cached by `web/sw.js`.
- **`GET /media/channels`** → **200** list of trusted channels (`channel_id`, `handle`, `title`, `pillar`, `note`).
- **`POST /media/channel`** `{action: "add"|"remove", input?, channel_id?, pillar?, title?}` → **200** updated channel list (`422` invalid input, `404` unknown id on remove).

### `GET /health`
`{"ok": true, "db": {...counts...}, "newest_event_utc": "...", "staleness_seconds": N,
"staleness_warning": "...", "read_model": {...}}`.

`read_model` is the provenance block (§2): `state` (`current` | `different` | `unstamped` |
`unverified`, the schema revision), `built_at` (the build's own stamp, or `null`), and
**`built_age_seconds`** — `generated_at − built_at` on the API's clock, an integer, `null` when
`built_at` is missing or unreadable (negative if the stamp is in the future) — and **`build`**:
`fresh` | `stale` (older than 30 minutes) | `missing` | `unreadable`. The Infra heartbeat
prints "built N ago" from `built_age_seconds` and does not compute its own age; when `build` is
`missing` or `unreadable` it says the build time is unknown. `staleness_seconds` above is the
age of the newest *event*, a different clock, and `staleness_warning` notes that `newest_event_utc`
includes calendar rows up to ~14 days ahead so a negative `staleness_seconds` means future calendar
events exist rather than fresh collector data (`GET /infra` does not emit `staleness_warning`).

### Not in v1
`/ask` (standalone LLM Q&A tab deliberately deferred — conversational Q&A lives on `POST /debrief/join` and relationship/event prep lives on `POST /prep`),
anything that writes upstream, anything that calls Gmail directly (that is the importer's job, offline),
and audio — except `GET /debrief/audio` (W-48), `POST /debrief/join` (W-72), and `POST /prep` (W-84).

## 4. Hard rules for both implementations

1. **Sort and filter on `occurred_at_utc`, never `occurred_at`.** Measured on the authoritative
   build: the window `2026-11-03T20:00Z–22:00Z` returns **72 rows** under the raw column
   (notification 70 + email 2, and **zero SMS**) but **104 rows** under the corrected column, with
   all **32** SMS rows present. Any query that buckets, joins, or windows on `occurred_at`
   reintroduces the bug. (Earlier runs reported 70/86 with 16 SMS on a smaller mid-session DB —
   same defect, fewer rows. Quote the 72/104 pair; it comes from `readmodel/lifeos.db`.)
2. **Never sum `source='sms'`.** SMS exists twice: `source_store='sms'` (41,682 raw, 2026-11-03) and
   `source_store='events'` (981, a strict subset via the 3-day ingest window). Default to
   `source_store='sms'`; expose the other only behind an explicit flag. Counts drift with live
   collectors — quote them with a timestamp, never as constants.
3. No personal content in logs, error messages, or tests. Counts, ids, hashes.
4. No new ingestion path. The API never opens an upstream store, and never shells out to
   `google_api.py`.
5. **A conflict's timestamp is a detector clock, never an event time.** See §3. Rendering
   `kind:"conflict"` with "happened at" language is a contract violation even though the column
   name invites it, because `occurred_at_utc` is one name over two quantities.
6. **`occurred_at` is not a timestamp a client may parse.** As of 2026-11-03 the read model stores
   it **verbatim from upstream** — `2026-11-03T17:47:59.206000`, `2026-10-25` (a bare date),
   `2026-09-27 12:53:00` — with no invented `Z`. Importers used to append one, which made 45,330
   naive local stamps claim to be UTC in the column whose only purpose is to be reconciled against
   the evidence chain; the schema now rejects that. Reconciliation is now byte-for-byte
   (`event.occurred_at` == `events.occurred_at` on 3,675/3,675 rows;
   `conflict.opened_at` == `conflicts.found_at` on 744/744; `event.occurred_at` ==
   `messages.timestamp` on 41,682/41,682). Every field a client sorts, compares, formats or
   subtracts must be a `*_utc` column. Two exceptions worth knowing: for `source='notification'`
   and `source='email'` the raw column is **derived** (funnel stores epoch ms, Gmail gives an
   offset-bearing header), so there it is a genuine UTC string, not upstream prose.
7. **Any delta the API reports must be computed from `*_utc` columns.** `/crossref` shipped
   `minutes_relative` computed from the raw stamp against a UTC window bound for its whole life:
   **390/390 rows were wrong by exactly the timezone offset** (+300/+360 minutes), so every
   cross-reference read "5 h before the meeting" for a message that arrived at it. The join was
   correct; only the projection was not — checking the `ON` clause is not enough, a view can
   select a different column than the one it joined on.
 8. **Coverage and run-window stamps are guaranteed UTC by the schema, so they need no client-side
    escape hatch.** `source_health.coverage_start/coverage_end/last_row_at` and
    `ingest_run.window_start/window_end` are **derived aggregates** (MIN/MAX over our own rows),
    not upstream witnesses, so the verbatim rule does not apply to them and the schema CHECKs them
    into fixed-width UTC. `import_sms.py` used to take MIN/MAX of the *raw* column, which put
    `2026-11-03T17:47:59.206000` — a naive local microsecond stamp — into `window_end` beside every
    other connection's genuine UTC window, and `GET /infra` forwarded it (found by G's wire-level
    guard on 2026-11-04; G had correctly started reporting `window_unusable_stamp`, which is now
    unnecessary and should not come back). **A NULL here is a real answer** — "no measured window
    for this connection", true for a connector in error — and the UI should say that rather than
    render a guess. Note the second defect hiding in the same line: MIN/MAX over mixed-format TEXT
    is *lexicographic*, so it mis-picks across DST boundaries even when values look fine.
 9. **A timestamp field on the wire carries the `_utc` suffix, unless it is on this list.** Values
    being correct is not enough — `v_crossref` shipped corrected UTC under the name `related_at`,
    and a client decides whether to parse a field from its **name**, not its content. The rule is
    enforced by name-walking in the test suite (`timestamp_fields_without_utc_suffix`), which found
    two violations in its own first run: `/timeline`'s `from`/`to`, and the still-old
    `meeting_start_at`.

    **A name may be exempt only when all three hold:** (a) the value is written by *this* system
    (`iso_z()`/our own clock) or is a derived aggregate the schema **CHECKs** to canonical UTC —
    never incidental; (b) it has **no raw twin** anywhere in the read model, i.e. no same-named
    column holding upstream text; and (c) it is never sourced from a column that carries
    `time_basis`. `window_end` satisfied none of these before 2026-11-04 (its value came from
    MIN/MAX of a raw column) — the criterion is what would have flagged it.

    This block is **the authoritative copy**, marked so it can be parsed rather than paraphrased.
    Group labels are the exact suffixes of the server's constants (`_TS_ENVELOPE_META`,
    `_TS_OUR_OWN_WRITES`, `_TS_CHECKED_AGGREGATES`):

    ```ts-allowlist:v1
    envelope_meta     : generated_at, built_at
    our_own_writes    : ignored_at, resolved_at, created_at, checked_at, started_at, finished_at, last_successful_run
    checked_aggregates: window_start, window_end, coverage_start, coverage_end, last_seen
    ```

    The server's pin test **must parse this block on its own** — it must not intersect the parsed
    names with its own set before comparing, because a test that filters through its expectation
    cannot notice the document growing, which is the only direction drift actually happens in.
    (As of this writing the existing test does intersect; it is being replaced, not excused.)
    The literal set stays as a separate tripwire: if this block is reformatted, the fence marker
    changes, or the block is deleted, the parse comes back empty and the test **fails rather than
    skipping**. A test that silently skips is how an exemption list goes undocumented a second time.

    **Adding a name here is a contract change, and the commit must argue the criterion**: say which
    group it lands in, and why (a), (b) and (c) each hold for it. A name that cannot pass all three
    gets an `_utc` twin in the read model instead of an entry here.

    That list lives in `api/main.py` as
    `TIMESTAMP_NAMES_WITHOUT_SUFFIX`, and a change to either copy is a contract change — update
    both in the same commit. The server is **required to carry a test that pins the set** (added
    2026-11-04, not yet present: as of this writing the constant has no assertion, which means the
    only thing standing between this document and drift is a renderer noticing). Nothing on the
    list may ever be populated from a raw witness column; `opened_at`, `occurred_at`,
    `found_at` and `recorded_at` are **not** exempt and must never appear in a response at all.

## 5. Timezone display rule

Historical rows carry `time_basis='local_naive'` because the upstream writer emitted naive local
time; `occurred_at_utc` corrected them per row from `ZoneInfo("America/Chicago")`. Rows imported
going forward are already UTC. The UI renders UTC-corrected wall time in the viewer's zone and
**never** shows `occurred_at`. A badge for `time_basis` is not needed once §4(1) is followed,
except on `/infra`, where the distinction explains why a collector's window looks shifted.

## 6. Visual tokens (`web/tokens.css`)

Core dark-glass palette and spacing scale used by the PWA:

| token | value |
|---|---|
| surface | `#15161A` base, `#17181C` raised, border `#313538` |
| text | `#F3F4F8` |
| accent | `#0a7ea4` |
| type scale | 13 · 14 · 15 · 16 · 17 · 20 · 24 px; line-heights 18–30 |
| weights | 700 headline, 600/500 secondary |
| spacing | 10 · 12 · 14 · 16 · 20 · 24 |

Navigation structure: Today plus Records (Queue / Timeline / Infra) and settings as a bottom sheet.
