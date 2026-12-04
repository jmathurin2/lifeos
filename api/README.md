# api — the overlay's read surface

`api/main.py` implements [`docs/16-api-contract.md`](../docs/16-api-contract.md), which is
**binding**: route shapes, the §2 envelope and the §4 hard rules come from there. This file
records how each rule is enforced, how the read-only claim is proved, and — the part the
contract can't supply — **where it was wrong**.

```sh
python3 api/main.py                        # 127.0.0.1:8410, readmodel/lifeos.db
python3 api/main.py --check                # open read-only, print the read-handle proof, exit
python3 api/main.py --db /path/to.db --port 8410
python3 api/main.py --host 0.0.0.0         # REFUSED (exit 2) without --allow-insecure-public

python3 -m pytest api/tests -q             # or: python3 api/tests/test_api.py
```

FastAPI 0.136.3 / uvicorn 0.48.0 / httpx 0.28.1, already on the box. No new dependencies.

---

## 1. Files

| file | what it is |
|---|---|
| [`main.py`](main.py) | the whole API: envelope, routes, read/write handles, CLI |
| [`tests/fixture.py`](tests/fixture.py) | builds a throwaway read model from `readmodel/schema.sql` and fills it with **ALICE / BOB / CHILD** |
| [`tests/test_api.py`](tests/test_api.py) | 100 tests: one or more per §4 rule (1–9), the contract additions, `/event/<id>`, provenance, and a latency guard — against both DBs |

---

## 2. Routes

| route | DB object | status on the real read model |
|---|---|---|
| `GET /inbox` | `v_inbox` | 200 (503 on a pre-amendment read model — see D1) |
| `GET /timeline` | `v_timeline` | 200 |
| `GET /infra` | `connection` + `source_health` + `ingest_run` | 200 |
| `GET /brief/latest` | `brief` + `brief_topic` | 200; `published` when a brief exists, else `not_generated` |
| `GET /crossref` | `v_crossref` | 200 |
| `GET /event/<id>` | `event` primary key | 200; 404 on a missing id; returns dismissed rows |
| `POST /dismiss` | `event.ignored_at` / `conflict.ignored_at` | 200 both kinds; `restore:true` undoes (D2 fixed) |
| `POST /listen` | `listen_history` (append-only INSERT, legacy) | **202**; 422 on any impossible value (superseded by `POST /telemetry`) |
| `POST /telemetry` | `readmodel/telemetry.db` (`telemetry_event`, append-only) | **202**; batched zero-PII PWA usage telemetry; 422 on bad enum/duration/extra key |
| `GET /health` | all tables | 200 |
| `GET /ask`, `POST /ask` | — | **501** with the FTS5 reason (two routes, two `operationId`s) |

Every response — **including every error and `/health`** — is the §2 envelope:

```jsonc
{ "generated_at": "…Z",
  "data_notes": [ { "connection": "sms-sync", "status": "partial", "severity": 1, "note": "…",
                    "visibility": "partial", "rows_visible": 41676, "staleness_seconds": 22084 } ],
  "results": [ … ] }
```

`data_notes` is ordered **worst-first**: `dead` → `partial` → `ok`, ties keeping the route's
declared feed order (deterministic, so two calls agree). `severity` is an ordinal mirroring
`status` (0 = dead, 1 = partial, 2 = ok) so the UI can sort or threshold the collapsed
summary line without re-deriving the rule.

### `data_notes` is computed

`compute_data_notes()` runs a `connection JOIN source_health` for the feeds the route
declares (`ROUTE_FEEDS` at the top of `main.py`), so a route that reads three feeds reports
three notes and a change to `source_health` changes the note
(`test_data_notes_values_come_from_source_health` proves it by mutating the table).
Three details that are interpretations, not the contract's words:

* `status` is folded from two vocabularies — `source_health.visibility` (`full|partial|none`)
  into `connection.status` (`ok|partial|dead`): `none → dead` (its window is UNKNOWN, not
  empty), `partial → partial`, `full → the connection's own status`.
* Feeds that exist only as a `connection` row (`zkr`, `hermes`, `hindsight`, `system`) get a
  note too, with `visibility: null` and `"no source_health row — visibility UNKNOWN, not
  'collected and empty'"`. An INNER JOIN would drop them, turning "not measured" into "not
  mentioned".
* The envelope also carries `severity`, `visibility`, `rows_visible`, `staleness_seconds`,
  `cadence`, `coverage_start/end` beside the contract's three fields — additive, never a rename.

---

## 3. Read-only, and where the one write is

**Every GET** goes through `Store.read()` → `open_read()`:

```python
uri = f"file:{abs_path}?mode=ro&immutable=1"
con = sqlite3.connect(uri, uri=True)
con.execute("PRAGMA query_only=1")
```

`open_read()` then **proves** it before returning the handle — `UPDATE … WHERE 0` must raise,
or it closes and raises `ReadHandleError`. `/health` re-runs that proof at request time and
publishes the result under `db.read_handle`:

```jsonc
"read_handle": { "uri": "file:/…/lifeos.db?mode=ro&immutable=1", "mode": "ro", "immutable": true,
                 "query_only": true,
                 "write_attempt": { "rejected": true, "error_class": "OperationalError" } }
```

`immutable=1` avoids touching the WAL sidecar (`AGENTS.md`'s documented gotcha) and is correct
because the read model is derived data.

**Two writable handles, one per write path**, and a test pins the count so a third cannot
appear unnoticed (`test_writable_paths_are_pinned`, verified fail-first by planting one).

The first is inside `dismiss()`:

```python
uri = f"file:{db_path}?mode=rw"                    # not ro, no immutable, no query_only
con.execute("BEGIN IMMEDIATE")
con.execute(f"UPDATE {table} SET ignored_at = ? WHERE id = ?", (iso_z(utc_now()), body.id))
con.commit()
```

`table` is `"event"` or `"conflict"` — a closed `Literal` input picks it, the client cannot name
a table — and the statement names one column on one row. The response is then re-read through the
**read** path, so the write handle has no other job. `test_dismiss_does_not_touch_the_real_read_model`
asserts that reading every route leaves the real DB's mtime and its `ignored_at` counts
unchanged.

The second is inside `listen()`, and it is an **INSERT into an append-only log** — no UPDATE on
`event` or `conflict`, no derived field (`test_listen_never_touches_event_or_conflict`,
`test_listen_writes_go_through_a_single_insert_statement`).

**A third writable handle is on a different file** (W-53): `append_answer()` opens `readmodel/answers.db`
(`mode=rwc`, the API's own file, never recreated by a build) and does one `INSERT INTO answer` — append-only, with
triggers that refuse an `UPDATE` or `DELETE`. `test_writable_paths_are_pinned` now counts two handles on the read model,
exactly one on `answers_db`, names `answers.db` in the source, confines the handle to `append_answer()`, and refuses a
bare `sqlite3.connect`; `test_the_writable_pin_is_shown_able_to_fail` plants ten ways to add another and watches it fail.
It takes no swap lock (the file is not swapped) and writes nothing to `lifeos.db`.

**The two read-model write paths hold the swap lock** (W-34). `build.sh` replaces the served file with a `mv`
and holds `<db>.swap.lock` exclusively from its state read to its post-swap check; a write
connection opened before that `mv` would write into the file being thrown away. So
`swap_lock_shared(db_path)` (`fcntl.flock`, `LOCK_SH`, polled) is taken **before** the write
connection is opened and released after it is closed. Not obtained within `SWAP_LOCK_WAIT_S`
(15 s) — or the lock file cannot be created — the route answers **503 and writes nothing**.
Shared, so two writers never wait on each other. Tests: `test_dismiss_waits_for_the_swap_then_writes`,
`test_dismiss_gives_up_with_503_…`, the same pair for `/listen`, and
`test_a_swap_lock_that_cannot_be_created_fails_loudly_not_silently`; each fails when the
handler's lock call is removed. The wire does not change (503 was already a documented answer).

### `POST /listen` — append-only attention telemetry

`{"target": "brief"|"topic"|"event"|"audio"|"crossref", "target_ref": "…", "brief_date":
"YYYY-MM-DD", "started_at_utc": "…", "ended_at_utc": "…", "seconds_listened": 41.5, "completion":
0.6, "device": "pwa"}` → **202** `{"recorded": true, "listen_id": N}`.

Four rules, all enforced rather than documented:

* **Request-body instants carry `_utc`** even though this is an input — the deliberate exception
  to `/timeline`'s `from`/`to` leniency. The client *constructs* these values, so the name must
  say which clock they came from. They map to the DB's `started_at`/`ended_at`; `created_at` is
  the **server's** receipt instant. A gap larger than a day between them is returned as a
  `clock_skew` finding and **stored as received**, never normalised
  (`test_listen_reports_clock_skew_rather_than_normalising_it`).
* **Validate, never clamp.** Twelve impossible inputs each return 422 with a reason and write
  nothing: reversed instants, negative or window-exceeding durations, `completion` outside 0..1,
  unknown targets, a ref-less `topic`/`event`, a malformed or impossible `brief_date`, a naive
  instant, a missing `started_at_utc`, a `target='brief'` that resolves to no real brief, and a
  `target='audio'` with no artifact.
* **§4(9) applies to the response** like every other route.
* **No learning in either direction.** The API never synthesises listens from the notification
  stream (a notification is not a listen; a render is not a listen), and nothing in ranking reads
  `listen_history` — `test_listen_rows_do_not_change_ranking` posts five rows and asserts the
  queue is byte-identical.

### `/brief/latest` — the serving path for a real brief

The generator lands separately, so the shape is proven with fixtures first:

* `window_start_utc` / `window_end_utc` are on the wire. **`window_start_utc: null` is a real
  answer** on a first run (no previous brief to continue from; a 24 h look-back), not a gap.
* **`brief_date` is a local calendar day and is deliberately not UTC** — the one date in this
  schema that is not (docs/17 §3). It has no `_utc` suffix and must not be `Date.parse`d:
  a UTC-truncated parse of `2026-11-03` lands at midnight UTC, which is the previous evening in
  America/Chicago, and on a DST boundary it is off by an hour as well. The envelope carries
  `windows_note` so a client author reads that before inventing a parse.
* **`draft` and `failed` rows are never served**, enforced in the query rather than trusted to
  the generator setting its own flag (`test_draft_and_failed_briefs_are_never_served`).
* The §4(9) payload walk runs over a **published** response, not only the `not_generated`
  envelope — a guard that only ever walks the empty case proves nothing. It first ran over a
  live brief that was never a fixture on 2026-11-04.
* `topics[].kinds` (added 2026-11-04) is returned as a **decoded list** on every topic. Topics
  scope conflicts by the detector's `conflict.kind` vocabulary, not by keyword phrasing alone,
  so `kinds` is often the reason a topic matches at all. A test asserts at least one topic
  carries a non-empty `kinds`, so the column cannot silently become decorative.
* `brief_topic.sources` is the **subject** list, not a gate: `infra` carries all seven sources
  (its scope is `kinds = ["stale_source"]`), so do not assert an exact seed list here.

### OpenAPI validity

`/ask` is **two routes with explicit `operationId`s**, not one
`api_route(methods=["GET","POST"])`. A single handler behind two verbs emits two operations
sharing one `operationId`, which the OpenAPI spec forbids — a generated client gets two
operations it cannot name apart. `test_openapi_operation_ids_are_unique` generates the document
inside `catch_warnings(record=True)`, fails on any warning, and checks uniqueness directly;
`test_openapi_guard_can_fail_on_the_original_defect` rebuilds the broken shape and proves both
halves fire.

The suite deliberately surfaces warnings: only third-party `DeprecationWarning`s are silenced,
and a `UserWarning` raised from `main.py` is an error. That defect had been invisible for three
commits because nothing turned warnings into failures.

### Bind policy

`check_bind()` refuses `0.0.0.0`, `::`, `[::]`, `*` unless `--allow-insecure-public` is passed
(exits 2 with the reason). Loopback and a specific Tailscale address are allowed, which is the
intended exposure in §1.

---

## 4. §4 rules — how each is enforced and how each is tested

| §4 | rule | enforcement | test |
|---|---|---|---|
| 1 | sort/filter/window on `occurred_at_utc`, never `occurred_at` | every window, `ORDER BY` and bucket in `timeline()` reads `occurred_at_utc`; `/inbox` returns the joined `event.occurred_at_utc` for event items | `test_rule1_timeline_windows_on_occurred_at_utc_not_occurred_at`, `…_reverses_the_count_on_the_raw_column`, `…_every_timeline_row_carries_the_corrected_timestamp`, `test_rule1_real_db_columns_actually_diverge`, `test_rule1_inbox_reports_a_corrected_time_and_says_which_clock` |
| 2 | never sum `source='sms'` across `source_store` | `/health.counts.sms` = the canonical raw store only; the duplicate is a separate labelled field; `/timeline` and `/inbox` hide the events-spine copy unless `include_duplicate_sms=true` | `test_rule2_sms_count_equals_raw_store_only`, `test_rule2_real_db_sms_count_is_the_raw_store_not_the_sum`, `test_rule2_timeline_does_not_double_count_sms` |
| 3 | `/brief/latest` always carries a status | `status` present on all three branches (`not_generated`, `no_published_brief`, `published`) | `test_rule3_brief_on_fixture_is_not_generated_with_http_200`, `test_rule3_brief_branching_on_fixture_rows`, `test_rule3_real_db_brief_is_not_generated` |
| 4 | `/crossref` items carry `match_basis`; `name_coincidence` distinguishable | computed from the shared person's `role` (`unknown` ⇒ coincidence), with the view's own value preserved as `view_match_basis` | `test_rule4_crossref_both_bases_present_and_distinguishable`, `…_can_be_asked_for_real_links_only`, `test_rule4_real_db_crossref_items_all_carry_match_basis` |
| 5 | `/infra` nests collectors, never a flat list | top level is `scope='source'` only; collectors under `children` | `test_rule5_infra_is_nested_by_scope`, `test_rule5_real_db_infra_top_level_is_sources_only` |

**Rule 1's test is adversarial.** The fixture files four SMS at local wall clock (offset
−360) with their corrected UTC in `occurred_at_utc`, and row 103's raw clock (21:30) and
corrected time (03:30 next day) disagree about membership of the same window in opposite
directions — so a window on the wrong column returns a different *set*, not just a different
order. A second test asks for the window the raw column would satisfy and must get nothing.

---

## 5. Answering the brief's per-route question

Measured on `readmodel/lifeos.db` read-only, 2026-11-03. Counts only — no content.

| route | HTTP | rows returned | notes |
|---|---|---|---|
| `/health` | 200 | 0 (`results` empty by design) | `ok: true`, 7 tables counted |
| `/inbox?limit=50` | 200 | 50 of 918 queue rows | 737 conflicts + 181 actionable events |
| `/timeline` (default 3d) | 200 | window real rows, grouped | default window `now-3d .. now` |
| `/infra` | 200 | 10 source rows, 11 collectors nested | 21 connection rows total |
| `/brief/latest` | 200 | 0 | `status: "not_generated"` |
| `/crossref` | 200 | ≤ limit | `totals` reports the real ratio |
| `/ask` | **501** | 0 | FTS5 deferred |

### `EXPLAIN QUERY PLAN`

`/inbox` — the ordered scan is the partial index, and the tiebreaker costs a temp b-tree
because `v_inbox` is a `UNION ALL` of two differently-sorted arms:

```text
CO-ROUTINE v_inbox
COMPOUND QUERY
LEFT-MOST SUBQUERY
SCAN e USING INDEX event_inbox_idx
UNION ALL
SCAN c USING INDEX conflict_open_idx
SEARCH e USING INTEGER PRIMARY KEY (rowid=?) LEFT-JOIN
SCAN i
USE TEMP B-TREE FOR ORDER BY
```

`/timeline` — the intended covering-index range scan:

```text
SEARCH e USING COVERING INDEX event_timeline_idx (occurred_at_utc>? AND occurred_at_utc<?)
USE TEMP B-TREE FOR RIGHT PART OF ORDER BY
```

`COVERING` is load-bearing and was nearly lost: selecting `channel`/`direction`/`summary`
(not in the index) or ordering by two columns in one direction makes SQLite fall back to a
plain index scan plus a table visit per candidate. The route therefore reads only indexed
columns (+ the `event_id` rowid) in the window query and enriches the ≤`limit` returned rows
by rowid afterwards. The temp b-tree only sorts ties at equal `occurred_at_utc` (168 rows in
the default window).

`thread_len` / `thread_last` are **not** taken from `v_timeline`: both are correlated
subqueries that SQLite re-runs per output row (743 ms for a 200-row page) or per group (95 ms
for 594 groups under a `GROUP BY`). They are computed by `_decorate_threads`, one grouped scan
of `event` keyed on the page's `thread_key`s — same values, flat cost.
`test_plan_timeline_uses_event_timeline_idx` asserts `COVERING INDEX … event_timeline_idx`
is present.

---

## 5a. §4 rules 6 and 7 — no raw timestamps on the wire

**Rule 6: `occurred_at` never appears in a response.** Since 2026-11-03 the read model stores
it verbatim from upstream (`2026-11-03T17:47:59.206000`, `2026-09-27 12:53:00`, or a bare
`2026-10-25`), and the schema's CHECK rejects a `local_naive` row whose stamp ends in `Z`. A
bare date in a field named `*_at` invites `Date.parse` in the viewer's zone — the original bug
wearing a new hat — so every time-shaped field the API emits is a `*_utc` column or a derived
integer. All sorting, keying and comparison moved to `*_utc` too, including the `/inbox`
keyset cursor (`test_no_route_ever_puts_a_raw_occurred_at_on_the_wire` asserts no raw value
reaches any route on the real DB).

**Resolved at the definition layer (2026-11-04).** `source_health.coverage_*` and
`ingest_run.window_*` were MIN/MAX over the **raw** column in `import_sms.py`, so one row of each
held naive microsecond text and there was no `*_utc` twin. This API briefly nulled anything that
did not parse — the right defensive answer while the contract was silent, but the wrong layer, since
those columns are *derived aggregates* rather than upstream witnesses. The importer now aggregates
over `occurred_at_utc` and the schema CHECKs the shape (which also removed a second defect: MIN/MAX
over mixed-format TEXT is lexicographic and mis-picks across DST).

So the runtime substitution is **gone** and values pass through verbatim. A `NULL` there means "no
measured window for this connection" — true for a connector in error — and is reported as such
rather than substituted (`test_a_null_window_is_reported_as_null_not_substituted`). The
assertion survives as a wire-level guard (`test_no_non_utc_stamp_reaches_the_wire`), because a guard
where the value *leaves* the system catches the next instance even when the definition-layer fix is
missed.

**Naming rule: no suffixless timestamp on the wire (§4(9)).** Every timestamp field carries
`_utc`, unless it is on a 14-name allowlist that is **contract, not implementation detail** —
`docs/16` §4(9) carries the authoritative copy in a machine-readable `ts-allowlist:v1` fenced
block, and `test_timestamp_suffix_allowlist_is_pinned_to_the_contract` parses that block **on its
own** — it does not intersect the parsed names with its expectation, because a test that filters
the document through the set it is checking is blind to the document growing, which is the only
direction drift happens in. The parser is anchored on the fence info string, not on position, so
prose reordering cannot retarget it; a missing marker, an empty block or a group with no names
**fails rather than skips**. Fail-first demos (a 15th name in the doc; the marker deleted) are
reproduced in `test_allowlist_parser_fails_loudly_rather_than_skipping`. A name may be exempt only when all three hold: (a) the value is written by this
system or is a derived aggregate the schema CHECKs to canonical UTC; (b) it has no raw twin in
the read model; (c) it is never sourced from a column carrying `time_basis`. `window_end` is the
case that proves the criterion earns its keep — before 2026-11-04 it satisfied none of the three,
because its value came from MIN/MAX of a raw column.

`opened_at` / `occurred_at` / `found_at` / `recorded_at` are the inverse: **never exempt and never
on the wire at all**, enforced separately by `forbidden_raw_witness_paths()`. Finding one is a red
flag, not an exemption to grant.

This is not pedantry — `v_crossref` projected corrected UTC under `meeting_at`/`meeting_start_at`/
`meeting_end_at`/`related_at`, and three consumers made three different guesses about what they
meant (this API's own docstring claimed `related_at` "is the raw upstream stamp", which was false
on that build). The view and this API were renamed together on 2026-11-04, and
`test_no_suffixless_timestamp_field_appears_on_the_wire` now enforces the rule by **field name**,
not just by value — the half that inspecting values cannot catch. `/timeline`'s **response** echoes
`from_utc`/`to_utc`; its **query parameters** stay `from`/`to` on purpose, because inputs carry an
explicit offset and a human types them, while the suffix rule binds response fields the client has
to decide whether to parse.

**`/crossref` carries absolute instants (§3, amended 2026-11-04).** Every item has
`related_at_utc` (the message) and `meeting_start_at_utc`/`meeting_end_at_utc` (the calendar row),
so a delta is checkable and a row can be placed on a timeline. The payload takes the instant from
`event.occurred_at_utc` and falls back to the view's own `related_at_utc`, with
`test_crossref_view_and_event_agree_on_the_related_instant` asserting the two agree on all 390
rows — so a projection regression fails a test instead of reaching a client. `time_basis` still
comes from the event join, because the view does not select it. `minutes_relative` is reported **only**
for `person_time_window`; a `name_coincidence` returns `null` with
`minutes_relative_suppressed: true` (§3 contract law). The asymmetry is deliberate: **absolute
instants ship even for a coincidence** because they are facts about the rows, while the delta is
withheld because it is an interpretation that implies relevance — and a client may not reconstruct
it. "1h before" on an accidental pairing is arithmetically true and rhetorically false. `test_crossref_minutes_relative_matches_its_instants_on_the_real_db`
recomputes the delta independently in SQL over all 390 rows and requires exact agreement.

**Rule 7: deltas from `*_utc`.** `/crossref` returns `minutes_relative` straight from the view,
which now computes it from `msg.occurred_at_utc` against the UTC window. The defect it replaced
had **390/390** rows shifted by exactly the tz offset (+300/+360), so every cross-reference
read "5 h before the meeting". `test_crossref_minutes_relative_uses_corrected_time` pins the
exact figure for a known fixture row (−15 minutes for a message 15 min before the meeting start)
and checks by independent recomputation, plus that not every delta shares one offset.

## 5b. Contract additions (web agent, 2026-11-03)

Six additions, all implemented and tested. They are additive — nothing from the original
contract was reversed.

### `/crossref` payload is FLAT

`shared_person_id` / `shared_person_role` sit beside the other fields; there is no nested
`shared_person` object and no `render_as` (the client branches on `match_basis`). Added
**`related_at_utc`** — the corrected UTC instant of the message side, taken from
`event.occurred_at_utc` via the join, **not** the view's `related_at` (which is the raw
`occurred_at`, so §4(1) applies here too). `related_time_basis` says how it was read. Without
it the UI could only say "29 h before", never a time.

```jsonc
{ "calendar_event_id": 401, "meeting_start_at": "…", "meeting_end_at": "…", "meeting_title": "…",
  "related_event_id": 301, "related_source": "notification",
  "related_at_utc": "2026-11-03T21:45:00Z", "related_time_basis": "utc",
  "minutes_relative": -15, "attention_score": 0.9,
  "shared_person_id": 2, "shared_person_name": "ALICE", "shared_person_role": "adult",
  "shared_person_resolved": true,
  "match_basis": "person_time_window", "view_match_basis": "person_time_window" }
```

`attention_score` is the cached score of the *message* row (the view's
`msg.attention_score`), verbatim.

### `/crossref` has two documented forms

| form | request | default limit | ordering | `window` |
|---|---|---|---|---|
| evidence | `?event_id=<calendar event id>` | **50** (`CROSSREF_DEFAULT_LIMIT`) | message newest-first | `null` |
| recent list | no `event_id` (Brief screen) | **25** (`CROSSREF_LIST_DEFAULT_LIMIT`, hard ceiling 200) | meeting newest-first | `{from, to: null, days: 30, basis: "meeting occurred_at_utc"}` |

Both forms carry `match_basis` on every item, and both report `form`, `window`, `limit`,
`counts` and `totals`. The recent list is bounded by `days` (default 30, on the meeting's
corrected clock) so an empty list is distinguishable from "we did not look" — the response
always states the window it applied.

### `POST /dismiss` takes `restore`

Body: `{"kind": "event", "id": 301, "restore": true}`. Same route, same verb, same single
column: `restore:true` clears `ignored_at` instead of setting it. Idempotent in both
directions — `already_ignored` means "already in the state you asked for", so dismissing a
dismissed row and restoring an undismissed one are both no-ops returning 200. The response
carries `restored` so a client never has to infer the direction from `ignored_at`.

**To amend into §3:** `POST /dismiss` body is
`{"kind": "event"|"conflict", "id": <int>, "restore": <bool, default false>}`; `restore:true`
clears `ignored_at`; both directions idempotent; response includes `restored`.

### `attention_score` display

Exposed verbatim as the stored 0–1 float — no percentage, no rounding, no "priority" label.
`/inbox` says so in `attention_score_note`. The rubric (`readmodel/README.md` §4b) has **no
engagement term**, so any label implying learned priority would be a lie;
`test_attention_score_is_exposed_verbatim` asserts the returned value equals the stored value
and that no `priority`/`percentage`/`rank` field exists.

`band` is exposed beside it because it is the schema's *generated* bucket of the same score
(never a second judgement), and `tier` because the importer is required to keep it consistent.
Neither implies learning.

---

## 5c. Read-model provenance (`meta`)

The read model now carries its own self-description — a `meta` table (`schema_sha256`,
`built_at`) stamped by `build.sh` (commit `199a734`). `/health` publishes it next to the sha of
`readmodel/schema.sql` **on disk**, so drift is discoverable from the API instead of by
PRAGMA-ing the file by hand:

```jsonc
"read_model": {
  "state": "current",                        // current | different | unstamped | unverified
  "built_at": "2026-11-04T00:39:12Z",
  "built_schema_sha256": "07aa870a…",
  "expected_schema_sha256": "07aa870a…",
  "matches": true,
  "meta_keys": ["built_at", "schema_sha256"]
}
```

| state | meaning | note |
|---|---|---|
| `current` | stamped, shas match | `ok` |
| `different` | stamped, shas differ — built from another revision | `partial` |
| `unstamped` | no `meta` table/row: **predates provenance, old by construction** | `partial` |
| `unverified` | stamped but `schema.sql` unreadable from this process | `partial` |

**Every response carries a `readmodel` data note**, not just `/health`, so no screen can
present a stale-model answer as fully current — and because it is an ordinary note, the client's
worst-first severity ordering applies with no special case. The service **never refuses on a
mismatch**: stale-but-labelled beats down, and the client already renders `data_notes` by
severity. `provenance()` is computed once per request and feeds both the `/health` block and the
note from one implementation, so they cannot disagree.

Provenance values are hashes and paths, never content. They are exposed in responses; nothing is
written to a log.

## 6. Deviations, ambiguities and defects — **report only, nothing was changed**

`readmodel/`, `docs/15`, `docs/16` and `web/` are frozen for this agent. Everything below is
reported, not silently "fixed" in the contract.

### Defects — raised by this agent, **fixed upstream on 2026-11-03**

Both were found by implementing the contract against real data, reported rather than
worked around, and are now amended in `docs/16` + `readmodel/schema.sql`. Kept here because
the reasoning is why the amendments exist.

**D1 — `v_inbox.occurred_at` is not one clock. FIXED.** The view had no corrected column, and
its `occurred_at` meant `event.occurred_at` on the event arm (which has a corrected twin on the
same row) and `COALESCE(conflict.due_at, conflict.opened_at)` on the conflict arm — a
**detector** clock with no corrected twin anywhere. Measured: 497 queue rows carried a 5–6 h gap
that was the *event's* offset, not the detector's, and 0 of 737 conflicts had a detector stamp
equal to their linked event's corrected instant.

The first workaround was a `time_basis: "detector_utc"` value — **now illegal**, and rightly:
the schema enum is closed (`utc|local_naive|unknown`) and a validator proves an invented value
is rejected at insert. The amendment is better than the workaround: `v_inbox` exposes
`occurred_at_utc` + `time_basis` on **both** arms (the conflict arm corrected from the
detector's own stamps), and the clock's *role* is a property of `kind`, not a new basis.

What the API does now (§3, §4 rule 5):

* both arms return `occurred_at_utc` / `time_basis` **verbatim from the view** — no invented
  basis values;
* every item carries **`clock_role`** (`"event"` | `"detector"`), which is what a client
  branches on to caption "happened at" vs "flagged"/"detected";
* `timestamp_source` names the column (`event.occurred_at_utc`, `conflict.due_at_utc`,
  `conflict.opened_at_utc`) for debugging;
* `event_occurred_at_utc` carries the linked event's corrected instant when a conflict has
  one, and is `null` for the channel/source conflicts that own no event. A client needing the
  event's instant should still follow `addressable_by.event_id` and re-read that row, as §3
  says.

**A read model built before the amendment is refused, not answered.** `/inbox` returns 503
when `v_inbox` has no `occurred_at_utc`/`time_basis`, with a message naming the cause, because
the only alternatives are falling back to `occurred_at` (§4 rule 1 violation) or labelling a
detector clock as an event time (§4 rule 5 violation).

**D2 — `conflict.ignored_at` did not exist. FIXED.** §1/§3 promised `kind:"conflict"` while the
column was on `event` only, *and* `v_inbox`'s conflict arm filtered on `resolved_at IS NULL`
alone — so 737 of the queue rows were undismissable and, had the value been written, still
would not have left the queue. This agent returned **501** rather than a 200 that wrote
nothing, which the contract now records as the right call.

The amendment adds `conflict.ignored_at`, makes the view filter on it, and makes
`conflict_open_idx` agree with the view. What the API does now:

* `{"kind": "conflict", "id": N}` writes `conflict.ignored_at` — **never** `resolved_at` or
  `resolution`, because dismissal and resolution are different facts and resolution is the
  only real engagement signal this dataset will ever carry;
* the response echoes `resolved_at`, `resolution`, `dismissed_not_resolved` and
  `still_in_queue`, so a client can prove dismissal did not fake a settlement;
* `restore: true` clears it; both directions idempotent; re-dismissing keeps the first stamp;
* a pre-amendment DB (no `conflict.ignored_at`) returns 503 naming the missing column;
* `test_dismiss_never_touches_resolved_columns_on_either_table` audits the module source for
  any `resolved_at =` / `resolution =` write.

**D3 — `/weather` needs a second SQLite file. DEVIATION ACCEPTED 2026-11-10 (docs/16 §1/§3).**
Weather is the one inbound network source (`readmodel/weather.py`, open-meteo), and it refreshes on
its own schedule. Putting it in `lifeos.db` would mean adding a table to `schema.sql` plus a
`build.sh` step — but only the orchestrator writes the read model, so after any skipped rebuild the
module would show a snapshot days old, and there would be no way for an agent to test the fresh
path. It would also need a fake `connection`/`source_health` row, and the `source` enums do not
contain weather (adding one changes `/infra`'s `upstream_sources` count and invents a heartbeat).

So `/weather` opens `readmodel/weather.db` **read-only**, as the second file (§1). The guarantees
that make that safe:

* `mode=ro` **without** `immutable=1` — the collector is still writing it, so `immutable` is a
  promise SQLite cannot keep (every other read handle uses `immutable=1`);
* the write-refusal proof runs against `weather` itself, not `event`;
* a missing file/table/row is `status: "not_reported"` (HTTP 200, note `dead`/`none`, text says
  UNKNOWN), while an existing-but-unreadable file is 503 — an empty 200 must never read as "no
  weather";
* `--weather-db` points at a fixture in tests, so the suite never reads production weather.

`test_writable_paths_are_pinned` still counts exactly two `?mode=rw` sites: no new writable path.

### Ambiguities (worked out, documented here)

**A1 — "Conflicts come first in the ordering" vs. `attention_score` ordering.** §3 says
conflicts come first *because* `conflicts` is the only place a relationship is asserted. Taken
literally as a sort key, a zero-weight `correction_on_record` would outrank a message asking
for an answer today. The rubric already puts high-severity conflicts at the top (1.0 × decay)
and caps email at 0.33, so the API orders by `attention_score DESC, occurred_at DESC, event_id
DESC` and does **not** hoist conflicts. If the UI wants a separate first block it can filter on
`kind`.

**A2 — keyset pagination on a nullable key.** §3 says "keyset pagination on `id`, never
`OFFSET`". `v_inbox` has two ids, and `event_id` is NULL on the 127 conflict-only rows
(100 `silent_1to1_channel` + 27 `stale_source`), so
`ORDER BY score DESC, time DESC, event_id DESC` is a **total** order but the cursor walks back
at most 127 rows when a page boundary lands inside the NULL block. Exactness beats inventing a
synthetic id, so this is disclosed rather than hidden: the ordering is stable and no row is
ever repeated (`test_inbox_ordering_is_score_desc_and_cursor_pages_without_offset` walks every
page and compares with the unpaginated result).

**A3 — `/infra`'s `health` is documented as one object, but a source connection can own
several sources.** The `eventlog` connection describes `calendar`, `ledger` and `eventlog`.
Collapsing that to one object would hide two holes, so `health` follows the contract (the
*worst* source, never the best) and `health_all` carries every source. `window_start` /
`window_end` are the schema's `coverage_start` / `coverage_end` renamed for the UI, plus a
`window_known` boolean.

**A4 — `v_crossref.match_basis` is a hardcoded literal.** The view always says
`'person_time_window'`, so `name_coincidence` cannot come from it. The API derives it from the
shared person's `role` (`unknown` ⇒ coincidence), which the schema's own comment on the view
prescribes as the filter. The view's value is kept as `view_match_basis`, `render_as` is
`connection` vs `possibly_related`, and `match_basis_meaning` spells both out in the payload.

**A5 — `/brief/latest` shape.** §3 shows `{"status": "not_generated", "results": []}` outside
the envelope §2 mandates for "every JSON response". The envelope wins: `status` sits beside
`results`. `status` is also present on the populated path, so a client branches on one field
instead of on emptiness.

**A6 — `/crossref?event_id=` is documented against a calendar event id.** That is what the
implementation means; `event_id` of a *message* returns `results: []` rather than an error.

**A7 — `/health`'s `newest_event_utc` can be in the future.** It is `MAX(occurred_at_utc)`,
which includes calendar rows whose window runs ~14 days ahead (the real DB reports
`staleness_seconds ≈ -1.2e6`). The rule-1-correct choice, reported with a
`staleness_warning` rather than clamped — clamping would hide a real collector property.

**A8 — `/timeline` `limit` bounds raw events, not groups.** §3's `limit=200` is ambiguous;
here it caps the events scanned *into* the grouping, and the response reports
`groups_returned`, `events_returned` and `limited`.

**A10 — `thread_len` counts rows, and the same SMS thread exists in two stores.** So
`thread_len` can exceed the number of distinct messages in a thread. §3's "`thread_len == 1`
means no group affordance" still holds; the number is the view's, not recomputed here (that
would be a second, quieter count).

**A11 — `person.display_name` is rendered by `/crossref` (`shared_person.name`).** The schema
says `display_name` is "OURS to choose" and `alias` is the UI-safe (ALICE/BOB) form, so the
alias is preferred and `display_name` is only a fallback for rows without one. A client should
not assume the field is a real name.

**A12 — `/weather`'s `status` word means "are we collecting?", not "what is the sky doing?".**
The four values are `ok`, `partial`, `unusable_stamp`, `not_reported`. The fourth would have been
a lie as an empty 200: absence of a snapshot is UNKNOWN. `unusable_stamp` is a fourth value rather
than a `partial`/`not_reported` reuse because the two honest alternatives were (a) serve a
minute-precision instant under an `_utc` name, teaching every consumer the wrong format, or
(b) silently drop the row, which is indistinguishable from "never collected". It reports the
refusal and serves no row.

### Not implemented

`/ask` → 501 by design (§3 "Not in v1"; FTS5 deferred, `readmodel/README.md` §7). No
`/search`, nothing that writes upstream, no Gmail calls, no audio — all §3's "Not in v1".

---

## 7. PII: what keeps content out of the repo, the logs and the tests

* **No request/response logging at all.** There is no access-log middleware, and no route
  builds a log line from a row. uvicorn's access record is `method path status`.
  `test_nothing_logs_a_request_or_response_body` audits the module source for log calls and
  fails if one appears.
* `redact()` masks content-bearing keys (`title`, `summary`, `body`, `headline`, `who`,
  `preview`, `detail`, and the person keys `email`/`phone`/`numbers`/`handles`/`displays`) as
  `"<redacted, N chars>"`, keeping the length because shape is a useful fact and content is
  not. It is a deny-list, so the tests assert on this API's own shapes.
  `test_redact_helper_masks_content_and_keeps_shape` is the required test.
* **Tests never assert on content.** Every assertion about the real read model is a count, an
  id, a status, an ordering relation, a column-equality check or a plan string. Nothing
  formats a real `title`/`body`/thread key into a message; where an error message could carry
  a value it carries an exception class instead.
* The fixture is committed code, so it is ALICE/BOB/CHILD with `+155501xxxxx`-style
  placeholders only, and it inserts its own rows into the schema's *seeded* connections rather
  than depending on production data.
* `error.detail` values are route-authored strings (route names, parameter names, paths). No
  row value is echoed back on a 4xx.

---

## 8. Performance (measured on the real read model, over real HTTP)

| route | latency |
|---|---|
| `/inbox?limit=50` | ~150 ms |
| `/timeline` (default window) | ~175 ms |
| `/crossref` (recent list) | ~95 ms |
| `/infra` | ~5 ms |
| `/health` | ~80 ms |
| `/brief/latest` | ~5 ms |
| `/ask` | ~3 ms (501) |

Three costs dominated at some point during development and none of them showed up as a wrong
answer, so each has a regression test (`test_route_latency_on_the_real_db_is_bounded`):

1. **A correlated SMS-dedupe `EXISTS` in a WHERE clause — 30 s.** There is no index on
   `(source, source_store, thread_key, occurred_at)`, so each probe scanned 981 × 41,676 rows,
   before `LIMIT`. Now `_sms_duplicate_ids()` builds the duplicate set once per request
   (two index-driven passes, ~100 ms) and rows are filtered in Python.
2. **The same scan behind `/inbox`'s "how many duplicates were hidden" count — another 30 s.**
   The count now reuses the same set.
3. **`v_timeline`'s `thread_len`/`thread_last` correlated subqueries — 3.3 s per page.** Now one
   grouped scan (`_decorate_threads`).

Read-only + `immutable=1` means no lock, no WAL and no sidecar write, so a request is safe to
serve while an importer runs.
