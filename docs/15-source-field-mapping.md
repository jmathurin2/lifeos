# 15 — Source field mapping (evidence for the importers)

**Status:** Evidence, frozen — measurements that fed the build; numbers have drifted (re-measure before quoting).

Agent B deliverable. Every number below was read off the live stores on **2026-11-03** with
[`../readmodel/tools/probe_sources.py`](../readmodel/tools/probe_sources.py) — re-run it to
reproduce. Nothing here is inferred where it could be measured.

Target tables are **fixed** by the parallel schema agent:
`event, person, connection, conflict, brief, brief_topic, listen_history, source_health, ingest_run`.
This document maps upstream → those names. **No new target tables are proposed.**

> **PII rule.** No message text, notification body, calendar title, contact name or phone
> number appears in this file. Person identifiers are shown as `sha256(id)[:8]`. Phone numbers
> appear only as shape (`+1555…`). `conflicts.summary` and calendar `text` **do** contain real
> names and event titles upstream — importers must map them, never copy them into fixtures.

---

## 0. TL;DR for the importer author

| question | answer |
|---|---|
| Is `events.db` the right spine? | Yes — 3,563 rows, already deduped, person-resolved, `UNIQUE(source, source_ref)`. |
| Does calendar data exist? | **Yes**, 41 rows. Doc 00 is wrong to imply otherwise. §8. |
| Does email data exist? | **No.** Credentials exist; no collector, no storage. §9. |
| Is `/crossref` (calendar↔email) buildable with current sources? | **No.** Best available is calendar↔SMS+notifications, and it is thin. §10. |
| Safest `dedupe_key`? | `source|source_ref` — 3,563/3,563 distinct, zero collisions. §2. |
| Safest `thread_key`? | Per-source: sms→`thread_id`, everything else→synthesised. §3. |

---

## 1. Distinct `source` values and proposed labels

### 1.1 Actual values in `events.db` (measured)

| `source` | rows | kinds present |
|---|---:|---|
| `ledger` | 2,563 | `ledger_open_item` (1,848), `ledger_entry` (715) |
| `sms` | 953 | `message` |
| `calendar` | 41 | `calendar_event` |
| `chat` | 5 | `commitment` (3), `correction` (1), `closure` (1) |
| `report` | 1 | `claim` |

Doc 00 lists `sms | calendar | ledger | chat | report` — **that part is correct and complete.**
Total 3,563 rows across 5 sources. There is no `email`, no `notification`, no `infra` source.

> **AS OF 2026-11-03, and the collectors are live.** Every count in this document was measured
> once, at a moment. The spine has since grown (3,563 → 3,660 during a single working day) and
> SMS grew 41,653 → 41,682. Treat these as order-of-magnitude with a timestamp, never as
> invariants; `readmodel/build.sh` prints the current numbers, and that is the only authoritative
> source for them.

### 1.2 Proposed labels for rows that are *not yet* in `events.db`

These are target-`event.source` labels for data that exists in the other three stores but has
never been projected into the spine. Each is **additive only** — it does not rename any
existing `events.db` value.

| label | upstream store | rows available today | status |
|---|---|---:|---|
| `sms` | `events.db` (already) | 953 | live |
| `sms` | `sms.db` `messages` (full history, unprojected) | 41,653 | **not ingested** |
| `notification` | `funnel.db` `notifications` | 2,761 | **not ingested** |
| `calendar` | `events.db` (already) | 41 | live |
| `ledger` | `events.db` (already) | 2,563 | live |
| `chat` | `events.db` (already) | 5 | live, frozen (all `2026-10-27`) |
| `report` | `events.db` (already) | 1 | live |
| `infra` | *(none)* | 0 | **no source exists** — see §11 |

**Important:** `sms` as a label is ambiguous across two stores. `events.db` holds 953 projected
SMS rows; `sms.db` holds 41,653 raw ones. Only 953 of the raw ones have ever been projected
(the ingest window is `--days 3`). An importer must not treat "source=`sms`" as "all SMS" —
see §5 for coverage. If both are ever ingested, the 953 events rows are a strict subset of the
41,653 and must be deduped on `internal_id` (§2.3).

> **RESOLVED in the read model, 2026-11-03.** Both *are* ingested now, and the ambiguity is
> answered by a separate column rather than by the label: `event.source_store` is `'events'` for
> the projected subset and `'sms'` for the raw archive. **Never sum `source='sms'`** — 41,676 + 981
> is the same message counted twice. The dedupe key is three-part,
> `sha256('sms' | collector_source | internal_id)`, because `sms.db` carries four different
> collectors (`historical`, `konnectd`, `rcs-notif`, `kdeconnect`). Re-measured today,
> `internal_id` is unique across all 41,682 rows, so the collector component changes no key today
> — it is what keeps the key correct the day a second collector reuses an id, which is precisely
> the case a two-part key loses silently.

> **Re-measured 2026-11-20T05:18Z, after W-64 brought the sms and ledger stages back**
> (both files `mode=ro`): `events.db` holds **1,134** rows — calendar 32, `ledger` 1,095,
> `sms` 7 — and `sms.db` holds **40,445**. The 7 projected messages are a strict subset of
> `sms.db`: 7 of 7 match there (§2.3). The counts in the table above are the 2026-11-03
> snapshot, kept because they are what that measurement found; the store was rebuilt on
> 2026-11-18 (see `docs/rca/20261119-zkr-store-lost-migration.md`).

`infra` is listed above only to answer the question explicitly: **no infra/health collector
writes into any of the four stores.** `~/.hermes/scripts/infra_health_check.py` and
`arr_stack_health.py` exist but write to Hindsight/Obsidian, not to a store in scope.

---

## 2. `dedupe_key` — formula per source, collision-tested

All formulas are `sha256(<canonical string>)`, lowercase hex, first 32 chars stored. Tests ran
against **every real row**, counting how many keys map to more than one row.

### 2.1 Test results (measured)

| candidate formula | rows | distinct keys | colliding keys | extra rows lost |
|---|---:|---:|---:|---:|
| **`source\|source_ref`** (events.db) | 3,563 | 3,563 | **0** | **0** |
| `source\|occurred_at\|actor_id` | 3,563 | 935 | **112** | **2,628** |
| `source\|occurred_at\|left(text,60)` | 3,563 | 1,754 | **687** | **1,809** |
| `source\|thread\|internal_id` (sms only) | 953 | 953 | 0 | 0 |
| `source\|internal_id` (sms.db) | 41,653 | 41,653 | **0** | **0** |
| `thread_id\|timestamp` (sms.db, no id) | 41,653 | 41,070 | **520** | **583** |
| `source\|thread_id\|internal_id` (sms.db) | 41,653 | 41,653 | 0 | 0 |
| `package\|title\|posted_minute` (funnel) | 2,761 | 2,484 | **151** | **277** |
| `dedupe_key` column as stored (funnel) | 2,761 | 2,761 | **0** | **0** |

**Two of these are bugs waiting to happen and must not be used:**

1. `source|occurred_at|actor_id` collapses 3,563 rows into 935 keys. This is real: 2,563 ledger
   rows all carry `occurred_at` at exactly `00:00:00` (date-only, midnight) with a single actor,
   so *every ledger row on the same day has the same key*. Any importer using a timestamp-based
   key silently drops ~74% of the event log. **Rejected.**
2. `package|title|posted_minute` for notifications loses 277 rows — a phone emitting two
   distinct notifications in the same minute with the same title (Telegram does this
   constantly). **Rejected** in favour of the store's own `dedupe_key`.

### 2.2 Adopted formulas

| source | `dedupe_key` | rationale |
|---|---|---|
| `events.db` rows (all 5 sources) | `sha256(source + '|' + source_ref)` | identical to the existing `UNIQUE(source, source_ref)`; 0 collisions over 3,563 rows |
| `events.db` `sms` rows — the stage's own `source_ref` (W-64, 2026-11-20) | `sha256('sms|' + sms.db.source + '|' + sms.db.internal_id)` | deliberately the **same** canonical string as the `sms.db` row below, so `source_ref[:32]` equals the read model's `sms`-store `dedupe_key` for 7 of 7 rows (§2.3). The old `source_ref` was `"<thread>:<address>|<internal_id>"`, which embedded an address and so was not stable across renames |
| `events.db` `ledger` rows (W-64, 2026-11-20) | `sha256('ledger|' + ledger_date + '|' + normalized-item-text)` | **1,095** distinct refs over **1,115** dated bullets (20 in-note duplicates collapse by design: a bullet and a checkbox holding the same text hash the same). Normalization is pinned by fixtures before any real ingest: strip the leading list marker only (`- `, `* `, `- [ ] `, `- [x] `), collapse internal whitespace runs to one space, trim the ends, NFC only, **no** case folding, no punctuation stripping. A re-run inserts 0 rows; an in-place text edit re-emits the item and leaves the old row. Full contract and limits: ADR 0002 |
| `sms.db` messages | `sha256('sms|' + source + '|' + internal_id)` | 0 collisions over 41,653 rows; `internal_id` is unique within a source |
| `funnel.db` notifications | `sha256('notification|' + dedupe_key)` | reuse the store's own 64-hex key: 0 collisions over 2,761 rows |
| `zkr` evidence | `sha256('zkr|' + sources.ingestion_key)` | 2,164 distinct of 2,167 (3 rows have NULL key — see §2.4) |

Note the deliberate namespacing: the `sms|` / `notification|` prefix keeps the two SMS stores
from ever colliding even though both are "SMS".

### 2.3 Cross-store SMS dedupe (the join that matters)

The `events.db` SMS rows and `sms.db` rows **do** join, cleanly — but only on the right key:

| test | result |
|---|---|
| `events.meta.internal_id` exact match in `sms.db.internal_id` | **953 / 953** |
| `events.thread` exact match in `sms.db.thread_id` | **953 / 953** |
| matched rows by `sms.db.source` | `konnectd` 526, `rcs-notif` 427 |

So an importer projecting full SMS history must dedupe on
`(sms.db.source, sms.db.internal_id)` ↔ `(events.meta.internal_id)`, **not** on
`events.source_ref`. The `source_ref` is `"<thread>:<address>|<internal_id>"` — it embeds the
address, so it is not stable across contact renames.

> ⚠️ A caution for future measurement: a first pass reported "0 of 953 overlap" because the
> JSON extraction returned NULL for `internal_id` and NULL never equals NULL. The corrected
> test (953/953) is the one above. Anyone re-checking this must use `COALESCE` and verify the
> extracted column is non-NULL before concluding a join is broken.

> **Re-measured 2026-11-20T05:21Z (W-64, both stores `mode=ro`).** The spine holds 7 projected
> SMS rows again, and the duplicate count this measurement was asked for is **7 messages present
> under both `source_stores`** — 7 of 7 spine rows also exist in `sms.db` (source census:
> `konnectd` 7 of 40,445). Dedupe policy was **not** changed by that item. Two join routes now
> work, and the second is new:
>
> | route | result |
> |---|---|
> | `events.meta.internal_id` exact match in `sms.db.internal_id` | **7 / 7** |
> | `events.source_ref[:32]` == `event.dedupe_key` of the same message's `sms`-store row | **7 / 7** |
>
> The address-embedded `source_ref` below is the **old** shape; the stage writes a digest now
> (§2.2), which is why the key comparison works. `sms.db.source` has **three** values today
> (`historical` 26,318 / `kdeconnect` 417 / `konnectd` 13,710), not the four recorded in 2026-11-03.
>
> The NULL trap has a second form, hit while re-measuring: a read-model probe reported
> **0 of 7** overlap because the two collectors nest the upstream fields differently inside
> `event.raw` — the direct collector keeps `source`/`internal_id` at the top level, the spine
> keeps them under `raw["meta"]` with the upstream source at `raw["upstream_source"]`. Parse
> **both** shapes before concluding a join is broken (working rule 6).

### 2.4 Known collision/near-collision findings to handle

- **`zkr.sources.ingestion_key`**: 3 of 2,167 rows have a NULL `ingestion_key` (the
  `user_correction` kind). `dedupe_key` must fall back to `sha256('zkr|' + id)` for those.
- **`funnel.db`** has a `UNIQUE` constraint on `dedupe_key` already, so re-import is naturally
  idempotent. No action needed.
- **`events.db`** has `UNIQUE(source, source_ref)` — the dedupe key is therefore *derived*, and
  the importer should treat a constraint violation as "already ingested", not as an error.

---

## 3. `thread_key` — what actually identifies a conversation

The three stores use **three incompatible notions of thread**. This is the single biggest
modelling decision in the import.

### 3.1 `sms.db` — thread id, NOT address (measured)

`thread_id` is the conversation key. Evidence:

| measure | value |
|---|---:|
| distinct `thread_id` in `messages` | 2,067 |
| messages | 41,653 |
| threads with exactly 1 message | 1,055 |
| threads with 2–9 messages | 609 |
| threads with 10–49 messages | 260 |
| threads with 50+ messages | 143 |
| max messages in one thread | 6,208 |
| messages whose `thread_id` has no row in `threads` | 0 |

**Address is the wrong key.** 16,309 of 41,653 messages (39.2%) have a NULL `address`, and
grouping by address would merge distinct conversations. Distinct addresses per thread:

| distinct addresses in a thread | threads |
|---:|---:|
| 0 (no address at all) | 333 |
| 1 | 1,476 |
| 2 | 137 |
| 3 | 51 |
| 4+ | 62 (max 12) |

**Critical:** 333 threads carry **zero** addresses and 137+ carry several — so an address-based
`thread_key` would (a) have no key at all for 333 threads and (b) merge group conversations into
a single key. Use `thread_id`.

`thread_id` shape splits by ingestion source, which is itself a signal:

| `messages.source` | rows | `thread_id` shape |
|---|---:|---|
| `historical` | 26,318 | numeric (`<digits>`) |
| `konnectd` | 14,480 | `<hex8>:<digits>` |
| `rcs-notif` | 438 | `<label>:<address-or-uuid>` |
| `kdeconnect` | 417 | other |

### 3.2 `events.db` — `thread` exists only for `sms` (measured)

| source | rows | `thread` NULL | distinct threads |
|---|---:|---:|---:|
| `sms` | 953 | **0 (0%)** | 68 |
| `ledger` | 2,563 | **100%** | 0 |
| `calendar` | 41 | **100%** | 0 |
| `chat` | 5 | **100%** | 0 |
| `report` | 1 | **100%** | 0 |

So `events.thread` is **populated for SMS only**. Messages per SMS thread:

| messages in thread | threads |
|---:|---:|
| 1 | 19 |
| 2–9 | 19 |
| 10+ | 30 |
| **total** | **68** |

Top threads by volume are 117, 96, 65, 61, 49 messages. Two thread populations are visible in
`source_ref`: `rcs-notif:` (427 rows, 29 threads) vs historical SMS (526 rows, 39 threads).

### 3.3 `funnel.db` — **no thread column at all**

`notifications` has no thread/conversation column. The closest grouping key is `package`
(36 distinct packages over 2,761 rows) optionally combined with an app-specific conversation
hint inside `raw_json`. **`actions_json` is NULL on all 2,761 rows**, so there is no
machine-readable deep-link to recover a conversation.

### 3.4 Adopted `thread_key` rule

| source | `thread_key` | derivation |
|---|---|---|
| `sms` (from either store) | `thread_id` verbatim | matches 953/953 between stores |
| `notification` | `'notif:' + package` | best available; 36 groups over 2,761 rows |
| `calendar` | `'cal:' + <calendar label hash>` | 2 groups (the two calendars) |
| `ledger` | `'ledger'` | single stream, 2,563 rows |
| `chat` | `'chat:telegram'` | 5 rows, all from `telegram` prefix in `source_ref` |
| `report` | `'report:<date>'` | 1 row today |

`thread_key` is therefore **NULL for no row** — but it is *synthesised* for everything except
SMS. The importer must not assume `thread_key` implies a real conversation object; only SMS
threads correspond to a real upstream thread.

---

## 4. `attention_score` inputs available today

`conflicts` is the only pre-ranked signal on the box. Measured distribution:

| `conflicts.kind` | severity | count | `event_ids` NULL | found_at range |
|---|---|---:|---:|---|
| `unexplained_event` | medium | 277 | 0 | 2026-10-27 → 2026-11-03 |
| `commitment_due_passed` | medium | 241 | 0 | 2026-10-27 → 2026-11-03 |
| **`silent_1to1_channel`** | **high** | **99** | **99 (100%)** | 2026-10-27 → 2026-11-03 |
| `correction_on_record` | info | 86 | 0 | 2026-10-27 → 2026-11-03 |
| `stale_source` | medium | 27 | 27 (100%) | 2026-10-28 → 2026-11-03 |
| **total** | | **730** | | |

**`conflicts.event_ids` is not JSON, and the name lies about its cardinality.** It is a **scalar**
column holding a single id. `json_each()` over it returns nothing useful; the read model mirrors it
as the single-valued `conflict.event_id` FK, which is the honest shape. It is also *not* per-conflict:
the same id repeats across rows and resolves to only ~15 distinct events, so it marks a **cluster**,
not "this conflict is about these events". Anything built on it — dedupe, heuristics, a "show me the
related events" affordance — must not assume a list, and must not treat one id as one relationship.

`resolved_by` is NULL on **730 / 730** — nothing has ever been resolved, so an "unread inbox"
is currently the whole table.

### 4.1 Which types are already high-signal

- **`silent_1to1_channel` is the only `high` severity type** (99 rows, 13.6% of conflicts). It
  is the strongest available attention signal and the rubric should weight it accordingly.
  Caveat: it has `event_ids = NULL` on every row, so it **cannot be linked to an event** — it
  identifies a channel, not a row. An importer must key it on its summary/thread, not on
  `event_ids`.
- **`stale_source`** (27) also has NULL `event_ids`; it is a connection-health signal, not an
  event signal — it belongs on `connection`/`source_health`, not on `event`.
- **`unexplained_event`** (277) and **`commitment_due_passed`** (241) both carry `event_ids`
  and are directly linkable — these are the two types that can populate a per-event
  `attention_score`.
- **`correction_on_record`** (86) is `info` severity and linkable; it is *provenance*, not
  attention. Recommended weight ~0.

### 4.2 Recommended rubric inputs (all available today)

```
base      = severity weight   high=1.0, medium=0.5, info=0.0
recency   = exp(-age_days / 7)          -- conflicts span 8 days only
linkable  = 1.0 if event_ids present else 0.5
score     = base * recency * linkable
```

That is the whole of what the data supports. There is **no** engagement, reply-latency,
open-rate or dismissal signal anywhere — nothing has ever been resolved. Do not invent one.

---

## 5. Time coverage per source and gaps

### 5.1 `events.db` `occurred_at` / `recorded_at`

| source | occurred min | occurred max | recorded min | recorded max | rows |
|---|---|---|---:|---:|---:|
| `ledger` | 2026-06-14T00:00:00 | 2026-11-02T00:00:00 | 2026-10-27T16:27:42 | 2026-11-03T10:20:30 | 2,563 |
| `sms` | 2026-09-27T12:53:00 | 2026-11-03T14:06:24 | 2026-10-27T16:27:42 | 2026-11-03T14:20:27 | 953 |
| `calendar` | 2026-10-25 (date-only) | 2026-11-17T18:30:00 | 2026-10-27T16:28:01 | 2026-11-03T00:20:29 | 41 |
| `chat` | 2026-10-27T15:05:00 | 2026-10-27T15:05:00 | 2026-10-27T16:27:47 | 2026-10-27T16:27:47 | 5 |
| `report` | 2026-10-27T14:55:00 | 2026-10-27T14:55:00 | 2026-10-27T16:27:47 | 2026-10-27T16:27:47 | 1 |

### 5.2 Gaps — this is the important part

1. **The whole event log is 8 days old.** Every `recorded_at` is `≥ 2026-10-27T16:27`. The
   store was bootstrapped on 2026-10-27 and back-filled nothing older than what the ledger
   and a 3-day SMS window could provide.
2. **SMS in `events.db` covers 38 days of `occurred_at` but only 953 of 41,653 messages.**
   The ingest window is `--days 3` (`~/.hermes/scripts/eventlog-ingest.sh`), so only recent
   traffic ever lands. `sms.db` itself spans **2022-03-07 → 2026-11-03** (41,653 rows) — a
   4.7-year history that the overlay currently cannot see.
3. **Calendar is a rolling 2-back/14-forward window**, so history before 2026-10-25 is
   permanently unavailable (§8). All 41 rows were recorded between 10-27 and 11-03.
4. **`ledger` is date-only.** 2,563 of 2,563 rows have `occurred_at` at exactly `00:00:00` and
   `thread` NULL. Any time-of-day analysis on ledger rows is meaningless.
5. **`chat` is frozen** — all 5 rows share one timestamp, 2026-10-27T15:05.
6. **`sms.db` has a stale `date_sent` column**: max `date_sent` is **2026-02-19** while max
   `timestamp` is **2026-11-03**, and `date_sent` is NULL on 51.6% of rows. Use `timestamp`.

### 5.3 Other stores

| store | coverage | note |
|---|---|---|
| `funnel.db` | 2026-10-30T04:15 → 2026-11-03T21:34 | **4.7 days only**, 2,761 rows. Much narrower than doc 00 implies ("~3 days" — now ~4.7). |
| `~/.zkr/mathurin.db` | epoch 1781413200 → 1794961800 | 2,167 sources, all captured in the same 8-day window |

**Net:** every store except `sms.db` holds roughly **one week** of history. A "life overlay"
built today can only show ~8 days of non-SMS life. This is the single largest honesty
constraint on the product.

---

## 6. `funnel.db` Phase-2 columns — confirmed unwritten

Measured on all 2,761 rows:

| column | NULL | non-NULL | verdict |
|---|---:|---:|---|
| `tier` | **2,761 (100%)** | 0 | **unwritten — ours to compute** |
| `confidence` | **2,761 (100%)** | 0 | **unwritten — ours to compute** |
| `decided_at` | **2,761 (100%)** | 0 | **unwritten — ours to compute** |
| `pushed` | 0 | 0 (all `0`) | **written, but never set to 1** |

**Confirmed.** `tier`, `confidence` and `decided_at` are NULL on every row; `pushed` has a
default of `0` and has never been flipped. Doc 00 §3 is correct.

Additional unwritten columns **not** mentioned in doc 00:

| column | NULL | note |
|---|---:|---|
| `is_silent` | 2,761 (100%) | never populated — no "silent" signal available |
| `is_clearable` | 2,761 (100%) | never populated |
| `actions_json` | 2,761 (100%) | never populated — no deep-links recoverable |
| `device_id` | 2,761 (100%) | never populated |

This matters for `attention_score`: the obvious notification-level signal (`is_silent`) **does
not exist in the data**. Only `package` and timing are usable.

Other measured facts: single `source` value (`macrodroid`), 36 packages, `package` and
`app_name` are 1:1 (36/36), no NULL `posted_at`/`body`/`title`, `dedupe_key` unique 2,761/2,761.

Top emitters (package names only — app identities, not PII):

| package | rows |
|---|---:|
| `org.telegram.messenger` | 1,260 |
| `com.microsoft.teams` | 366 |
| `com.google.android.apps.messaging` | 342 |
| `com.microsoft.office.outlook` | 265 |
| `com.google.android.googlequicksearchbox` | 111 |
| `android` | 88 |
| `com.spotify.music` | 46 |
| `com.ringapp` | 38 |
| `com.google.android.apps.maps` | 32 |
| `io.heckel.ntfy` | 32 |

`org.telegram.messenger` alone is **45.6%** of all notifications — the signal-to-noise problem
is measurable, and the top 4 packages are **80.9%** of volume.

---

## 7. `connection` seed rows — one per collector

`connection` should be seeded from observed reality, not from intent. Cadence below is read
from `~/eventlog/ingest.log` (84 logged ingest runs) and `sms.db.sync_state`.

| # | `connection` | upstream path | observed cadence | status | evidence |
|---|---|---|---|---|---|
| 1 | `eventlog:sms` | `~/sms-sync/data/sms.db` → `events.db` | hourly, `--days 3` window | **live** | `ingest.log` rc=0; `source_health.sms.checked_at` = 2026-11-03T14:20:27 |
| 2 | `eventlog:calendar` | Google Calendar via `google_api.py` → `events.db` | hourly, `--back 2 --fwd 14` | **live, thin** | 84 runs rc=0; usually "0 events added"; `source_health.calendar.visibility='partial'` |
| 3 | `eventlog:ledger` | Obsidian `Family Ledger.md` → `events.db` | hourly | **live** | "scanned ~801 bullet lines"; 2,563 rows |
| 4 | `eventlog:conflicts` | derived inside `events.db` | hourly | **live** | 730 rows, newest 2026-11-03T14:20:30 |
| 5 | `zkr:evidence` | `events.db` → `~/.zkr/mathurin.db` | hourly, 7-day window | **live** | 2,167 sources, `memory_commits` 2,167 |
| 6 | `zkr:claims` | `~/.zkr/mathurin.db` | hourly, 45-day window | **live** | 91 claims (60 fact, 28 task, 3 superseded) |
| 7 | `sms-sync:historical` | phone → `sms.db` | one-shot backfill | **completed, dormant** | `sync_state`: 26,318 msgs, last sync 2026-02-27 |
| 8 | `sms-sync:konnectd` | KDE Connect → `sms.db` | continuous | **live** | last sync 2026-11-03T15:35, "937 events, 0 errors" |
| 9 | `sms-sync:kdeconnect` | KDE Connect → `sms.db` | stopped | **error** | `sync_state.status='error'`, "Device not reachable", last sync 2026-04-19 |
| 10 | `sms-sync:termux-push` | Termux → `sms.db` | one-shot | **completed, dormant** | 1 message, last sync 2026-05-06 |
| 11 | `funnel:macrodroid` | MacroDroid → `funnel.db` | continuous | **live, unwatched** | 2,761 rows to 2026-11-03T21:34; **no `source_health` row exists for it** |

### 7.1 Connection statuses that the UI must surface

- **#9 `sms-sync:kdeconnect` is in a hard `error` state since 2026-04-19** — 6+ months dead.
  Nothing in `source_health` reflects this because `events.db` only tracks `sms` and `calendar`.
- **#11 `funnel:macrodroid` has no `source_health` row at all.** `source_health` has exactly 2
  rows (`sms`, `calendar`). Notifications are flowing but unmonitored.
- **`source_health.visibility`**: `sms` = `partial` (RCS 1:1 threads never arrive),
  `calendar` = `partial`. Both `checked_at` ≈ 2026-11-03T14:20, i.e. refreshed hourly with the
  ingest.

**`source_health` mapping is therefore incomplete upstream** — the target table needs 11 rows
but upstream supplies 2. The importer must synthesise the other 9 from `sync_state` +
`ingest.log`, or accept a partial view.

---

## 8. CRITICAL — does calendar data exist?

### Verdict: **YES. Calendar data exists on this box.**

Doc 00's §"The four stores" diagram implies it and that is correct, but the inventory never
confirms it and never says where it comes from. It is confirmed here:

| evidence | value |
|---|---|
| `events.db` `SELECT DISTINCT source` | includes `calendar` |
| `events` rows with `source='calendar'` | **41** |
| `kind` | `calendar_event` (41/41) |
| `occurred_at` range | 2026-10-25 → 2026-11-17T18:30 |
| `meta` keys | `{start, end, location}` on 41/41 |
| `source_ref` shape | `<calendar-label>|<google-event-id>` |
| `source_health` | `calendar` row, `visibility='partial'` |

### Mechanism (inspected read-only; nothing executed)

1. `~/eventlog/elog.py:250` — `cmd_ingest_calendar()` shells out to
   `python ~/.hermes/shared-skills/productivity/google-workspace/scripts/google_api.py
   calendar list --calendar <id> --start … --end …`.
   That script exists (30 KB, Apr 2026).
2. It loops over **two** calendar ids (`primary` and a second Gmail-hosted calendar) and writes
   `source_ref = "<label>|<event id>"`, `meta = {start, end, location}`, `text = <verbatim
   event title>`.
3. `~/.hermes/scripts/eventlog-ingest.sh` runs the stage as
   `elog.py ingest calendar --back 2 --fwd 14`.
4. `~/eventlog/ingest.log` shows it running **hourly, rc=0** — 84 runs logged, latest
   `2026-11-03T14:20:29`, typically reporting "calendar: 0 events added".
5. `~/.hermes/google_token.json` holds a refresh token with the `calendar` scope (among
   `drive`, `gmail.readonly`, `gmail.send`, `tasks`, `drive.file`).

### Caveats the importer must handle

1. **Rolling window only, no history.** `--back 2 --fwd 14` means calendar data **before
   2026-10-25 does not exist anywhere** and never will, unless someone deliberately widens the
   window (a decision, not a default).
2. **`occurred_at` loses the timezone.** 35 of 41 rows have `meta.start`/`meta.end` as full
   ISO with offset (`2026-10-26T08:05:00-05:00`, 25 chars); `occurred_at` is truncated to
   `[:19]` and the offset is dropped. **6 rows are all-day** (`YYYY-MM-DD`, 10 chars, no `T`).
   An importer reading `occurred_at` alone will mis-place events across DST.
3. **Calendar `actor_id` is a calendar label, not a person id.** The two values are human
   names (`role`-less); they are **not** in `persons`. Contrast with SMS, which uses resolved
   person ids plus `unknown` / `unknown:<digits>`.
4. **`text` is a verbatim event title** and `meta.location` is a non-NULL string on all 41 rows,
   but **empty on 32 of them** (real value on 9/41) — so `location IS NOT NULL` is not a
   usable filter; check for `''` as well. Both `text` and a real `location` are PII-bearing —
   never copy into fixtures.
5. `source_health.calendar.note` = "both calendars; event titles verbatim" — the upstream
   author already flagged the PII issue.

---

## 9. Does email data exist? (verified explicitly)

### Verdict: **NO. No email data exists in any store.**

| check | finding |
|---|---|
| `events.db` `SELECT DISTINCT source` | no `email` / `gmail` / `mail` value |
| `events.db` tables | no email table (12 tables: events, events_fts*, persons, conflicts, source_health, reports, report_claims) |
| `sms.db` tables | no email table |
| `funnel.db` tables | no email table |
| `zkr` `sources.kind` | `document`, `conversation`, `integration`, `user_correction` — no email kind |
| collector scripts (`~/.hermes/scripts`, `~/eventlog`, `~/sms-sync/scripts`) | **no IMAP/Gmail/Outlook collector** — grep for `imap\|gmail\|outlook\|smtp` hits only `elog.py` (a calendar id string) and `zkr_export.py` (a type map) |
| Hermes cron | `~/.hermes/cron/jobs.json` has **`{"jobs": []}`** — zero scheduled jobs |
| credentials | `~/.hermes/google_token.json` **does** carry `gmail.readonly` + `gmail.send` scopes; `google_api.py` **does** implement `gmail search/get/send/reply/labels/modify` |

**So the capability exists but the collector does not.** Email currently reaches the box only as
*notifications* — truncated title + short body:

| package | notifications |
|---|---:|
| `com.microsoft.office.outlook` | 265 |
| `com.google.android.gm` | 9 |

That is 274 rows of ~90-character previews, not email. Per `AGENTS.md`, **building a Gmail
collector is a new ingestion pipeline and is forbidden without an explicit decision.** It is
not proposed here — only measured as the missing input.

---

## 10. `/crossref` join yield — is it worth building?

The parent asked for this measurement because it decides whether `/crossref` is viable.

### 10.1 Method

For each of the 41 calendar events, take the window `[meta.start − N, meta.end + N]` and count
non-calendar rows (953 SMS events + 2,761 notifications) falling inside. Times normalised to
UTC: `meta.start/end` carry `-05:00`/`-06:00` offsets, `events.occurred_at` is naive **local**,
`funnel.posted_at` is `+00:00` UTC. Local→UTC used `+6h` (Nov 2026, CST).

### 10.2 Raw in-window matches

| window | events with ≥1 match | median matches | mean | max | total matches |
|---|---:|---:|---:|---:|---:|
| ±0 min | 17 / 41 | 0 | 31.3 | 808 | 1,123 |
| ±30 min | 20 / 41 | 0 | 39.0 | 813 | 1,447 |
| ±60 min | 21 / 41 | 1 | 44.7 | 821 | 1,686 |

**Read these honestly: they are noise.** The median is 0 and the mean is 31 — the distribution
is bimodal, not centred. A window that catches 808 "matches" is catching the whole 4.7-day
notification funnel, not a signal. Match count is driven by *whether the event falls inside the
narrow funnel period*, not by any relationship. **Raw in-window counting does not demonstrate
crossref value.**

### 10.3 Participant-gated matches (the honest test)

Requiring a **shared participant** — i.e. an SMS event in the window whose `actor_id` equals the
calendar event's `actor_id`:

| window | events with a shared-participant match |
|---|---:|
| ±0 min | **9 / 41** |
| ±30 min | 11 / 41 |
| ±60 min | 12 / 41 |

**But this comparison is invalid, and the invalidity is the finding.** Calendar `actor_id`
is a *calendar label*; SMS `actor_id` is a *person id*. They are different namespaces that
happen to share string values for 2 of the 10 persons:

| measure | value |
|---|---:|
| distinct calendar `actor_id` | **2** |
| distinct SMS `actor_id` | 51 |
| calendar actor ids that also appear as SMS actor ids | **2 of 2** |
| their hashes | `628612b8`, `3460eb80` (roles: `self`, `wife`) |

The join key used was **`events.actor_id` string equality**, which works only because the
calendar label for those two calendars was written as the person's *name* and the person id
happens to be that same name. **This is an accident of naming, not a schema guarantee.** It
breaks for any calendar added under a different label, and it cannot resolve any participant
beyond the calendar's owner.

**Consequence:** "shared participant" for calendar↔SMS can only ever mean "the message is from
or to the calendar's owner" — not "a message about this meeting". It is not a real join.

### 10.4 Bottom line — is `/crossref` worth building?

**On today's data: no, not as a true calendar↔email join.** Stated plainly:

- Calendar holds **41 events over 24 days**; it is a rolling 16-day window, so the maximum
  any view can ever show is ~2 weeks.
- Notifications hold **4.7 days**; SMS-in-events holds **38 days** but only recent traffic.
- There is **no email**, which is the other half of the ideal crossref join.
- The best overlap is 9–12 of 41 events *under an accidental join*, and the ungated version is
  measurably noise (median 0, max 808).
- Most days the view would be **empty or trivially thin**. On a typical day the calendar has
  1–3 events and the join yields ~0–1 rows.

**What would make it genuinely useful (all require an explicit decision — none are proposed as
work here):**

1. **Email ingestion** — the missing half. Credentials and a `gmail` subcommand already exist;
   only the collector is absent. This is the highest-value gap.
2. **Widen the calendar window** (e.g. `--back 90`) to give the join something to work with —
   cheap, but it is a change to a live collector's arguments.
3. **Backfill SMS into the event log** — 41,653 raw messages vs 953 projected. Raising the
   ingest window from `--days 3` would give `/crossref` 4.7 years of counterpart traffic.
4. **A real participant join** — resolve calendar `actor_id` through `persons` rather than
   relying on label/id string coincidence.

Until at least (1) or (3), `/crossref` is a **demo surface, not a product surface**. Recommend
building the endpoint against the schema (cheap, same query shape) but **not promising it to
users** until email or SMS backfill lands.

---

## 11. Column-by-column mapping to target tables

### 11.1 → `event`

| target column | upstream source | notes / derivation |
|---|---|---|
| `id` | `events.id` | INTEGER PK; stable within the store |
| `occurred_at` | `events.occurred_at` | naive local; **date-only (`00:00:00`) for all 2,563 ledger rows** |
| `recorded_at` | `events.recorded_at` | always set; ingest lag is real (hours) |
| `source` | `events.source` | 5 values, §1 |
| `source_ref` | `events.source_ref` | shape `<prefix>:<…>\|<id>` for sms; `<label>\|<id>` for calendar |
| `dedupe_key` | derived | `sha256(source + '|' + source_ref)` — §2 |
| `thread_key` | `events.thread` for sms; derived otherwise | §3.4 |
| `actor_id` | `events.actor_id` | resolved person id, or `unknown`, or `unknown:<digits>` |
| `actor_raw` | `events.actor_raw` | NULL on 28.4% of sms rows (271/953) |
| `kind` | `events.kind` | 8 values: message, calendar_event, ledger_entry, ledger_open_item, commitment, closure, correction, claim |
| `subject_ids` | `events.subject_ids` | NULL on **100% of ledger** rows (2,563) and 100% of calendar/chat/report |
| `text_hash` | `sha256(events.text)` | **store the hash, not the text** — text is PII. If display text is needed, keep it in the vault, not the read-model |
| `text_len` | `length(events.text)` | NULL rate 0% on all sources |
| `meta_json` | `events.meta` | per-source key sets: sms `{address,direction,internal_id(,attachments)}`, calendar `{start,end,location}`, ledger `{ledger_date,line}`, chat `{due,what,channel,closes,root_cause,verified_from}`, report `{report,verdict,backing_events}` |
| `direction` | `meta.direction` (sms only) | inbound 902, outbound 51 |
| `confidence` | `events.confidence` | constant `1.0` everywhere — no information |
| `supersedes` | `events.supersedes` | non-NULL on 1 row only (chat correction) |
| `attention_score` | derived from `conflicts` | §4.2 |
| `brief_id` | NULL | no brief writer exists; `reports` has 0 rows |
| `connection_id` | derived | §7 |

### 11.2 → `person`

| target column | upstream source | notes |
|---|---|---|
| `id` | `persons.id` | TEXT PK, 10 rows |
| `display_name` | `persons.display_name` | **PII — never export**; store hash only |
| `name_hash` | `sha256(persons.display_name)` | safe join key for the read-model |
| `numbers` | `persons.numbers` | present on 10/10; **mask as `+1555…`** |
| `emails` | `persons.emails` | NULL on **10/10** — never populated |
| `role` | `persons.role` | 10 distinct values; free-text, e.g. `self`, `wife`, `friend`, `child, b. <YYYY-MM-DD>` (DOB embedded in upstream role cells — NEVER quote these, they are minors' data; map to a coarse role enum) |
| `notes` | `persons.notes` | not measured for PII; treat as PII |
| `contact_id` | `sms.db.contacts.id` | 1,338 contacts; **998 threads have NULL `contact_id`** — mapping is sparse |
| `is_self` | derived | `persons.role='self'` (exactly 1 row) |

**Integrity gap found:** 6 distinct resolved `actor_id` values exist in `events`, but only **5**
are in `persons`. The odd one out (`sha256` `471614e5`, 7 chars) is used by **2,563 ledger
rows + 1 report row + 521 sms rows** and has **no `persons` row**. Any FK from `event.actor_id`
to `person.id` will fail on 3,085 rows. **The importer must either create a placeholder person
or make `actor_id` a soft reference.**

> **Re-measured 2026-11-20T05:21Z** (`mode=ro`; the store was rebuilt on 2026-11-18, so the
> 10-row census above no longer describes it). `events.persons` holds **2** rows and
> `numbers` is **NULL on both**, so no SMS address can resolve to a person today: the restored
> sms stage emits `unknown:<digits>` / `unknown` (7 of 7 rows) and the read model mints one
> placeholder person per unresolved actor (8 in a scratch build). That paragraph's odd-one-out
> 7-character actor is now identified: `sha256("tiddles")[:8] == 471614e5`, and the ledger note
> sits under `Agents/Tiddles/People/` — it is the household agent that writes the note, not a
> human. The digest is already pinned here as `LEDGER_ACTOR_SHA` (`import_events.py:130`) and
> mapped to `LEDGER_ORPHAN_PERSON_ID = -1`, so the placeholder path is deliberate. What the
> rebuild removed was the *value*: the restored stage has to write it back
> (`ADR 0002 → Consequences`), because a NULL actor makes the importer raise rather than
> placeholder — measured 2026-11-20T05:18Z on `import_events.py:851`.

### 11.3 → `conflict`

| target column | upstream source | notes |
|---|---|---|
| `id` | `conflicts.id` | 730 rows |
| `kind` | `conflicts.kind` | 5 values, §4 |
| `severity` | `conflicts.severity` | high 99, medium 545, info 86 |
| `found_at` | `conflicts.found_at` | 2026-10-27 → 2026-11-03. **Naive LOCAL detector stamp**, written by the same `elog.py` `now()` as `events.recorded_at` — it is not the event's time and it is not UTC. Copied byte-for-byte into `conflict.opened_at` (744/744 verified 2026-11-04T01:01Z); `opened_at_utc` is the shifted, sortable copy. |
| `summary` | `conflicts.summary` | **contains real names — hash or rewrite, do not copy** |
| `event_ids` | `conflicts.event_ids` | NULL on 126 rows (`silent_1to1_channel` 99, `stale_source` 27) |
| `resolved_by` | `conflicts.resolved_by` | NULL on 730/730 — nothing resolved |
| `attention_score` | derived | §4.2 |

**There is no deadline anywhere in upstream `conflicts`.** Its full column list is
`id, found_at, kind, severity, summary, event_ids, resolved_by` — so `conflict.due_at` /
`due_at_utc` have **no upstream source** and are NULL on all 744 rows. This is worth stating
because an earlier version of the importer filled `due_at = opened_at` for the 244
`commitment_due_passed` rows, which made every commitment read as overdue by exactly its own age —
a fabricated instant that no reader could distinguish from a real deadline. It has been removed.
`chat` event rows do carry genuine `meta.due` timestamps, and deliberately were **not** linked into
`conflict.due_at`: that would be a new derivation with no verification behind it, and this table is
where unverified derivations have already cost us twice.

Row counts above are as of the 2026-11-03 survey. The 2026-11-04T01:01Z rebuild measured **744**
open conflicts (up from 737 the previous day) and **48,382** events — the upstream stores are live,
so quote these with their timestamp.

### 11.4 → `source_health`

| target column | upstream source | notes |
|---|---|---|
| `source` | `source_health.source` | **only 2 rows upstream**: `sms`, `calendar` |
| `last_seen` | `source_health.last_seen` | sms 2026-11-03T14:06:24.391000; calendar 2026-11-03T14:20:29 |
| `checked_at` | `source_health.checked_at` | both ≈ 2026-11-03T14:20 |
| `visibility` | `source_health.visibility` | both `partial` |
| `note` | `source_health.note` | 56 / 37 chars; describes the RCS gap and PII caveat — safe, no names |
| *(synthesised rows)* | `sms.db.sync_state`, `ingest.log` | needed for the other 9 connections — §7 |

### 11.5 → `connection`

Seeded from §7. Columns map 1:1: `name`, `upstream_path`, `observed_cadence`, `status`,
`last_success_at` (from `sync_state.last_sync_at` / `source_health.checked_at`), `error`
(from `sync_state.error_message` — present on `kdeconnect`).

### 11.6 → `brief`, `brief_topic`, `listen_history`

| target | upstream | status |
|---|---|---|
| `brief` | **none** | `events.db.reports` = 0 rows, `report_claims` = 0 rows; `zkr.daily_reviews` = 0 rows. No writer exists. All columns NULL/derived. |
| `brief_topic` | **none** | no upstream topic table |
| `listen_history` | **none** | no upstream listens/playback data in any of the four stores. `com.spotify.music` appears only as 46 notifications — a notification is not a listen. |

These three target tables have **no upstream source**. The importer should leave them empty
until a writer exists; the schema agent should know they are born-empty.

### 11.7 → `ingest_run`

| target column | upstream source | notes |
|---|---|---|
| `run_at` | `events.recorded_at` (max per source) | best available proxy; no run table exists |
| `source` | `events.source` | |
| `rows_in` | count per `(source, date(recorded_at))` | |
| `status` | `ingest.log` stage rc | parse `--- elog:<stage> (rc=N) @ <ts> ---` |
| `error` | `ingest.log` / `sync_state.error_message` | |

There is **no `ingest_run` table upstream**. `~/eventlog/ingest.log` is a text log (84 runs) and
`sms.db.sync_state` has 4 rows. The read-model's `ingest_run` must be derived from those two.

---

## 12. Doc 00 drift — what the inventory gets wrong

Doc 00 was accurate when written; several numbers and one structural claim have since moved.

| # | doc 00 claim | measured now | verdict |
|---|---|---|---|
| 1 | `events` = 3,162 rows | **3,563** | **stale** (+401) |
| 2 | `conflicts` = 643 rows; unexplained 256, commitment_due_passed 202, silent 86, correction 73, stale 26 | **730**; 277 / 241 / 99 / 86 / 27 | **stale**, every count |
| 3 | `sms.db` 41,564 messages, 2,063 threads, 1,338 contacts, 1,588 attachments | **41,653 / 2,067 / 1,338 / 1,596** | **stale** (contacts correct) |
| 4 | funnel "~3 days", 2,131 rows | **4.7 days**, **2,761** rows | **stale** |
| 5 | `zkr` sources 1,982 → evidence 1,982 → claims 74 | **2,167 / 2,167 / 91** | **stale** |
| 6 | `sms.db.source` ∈ {`historical`, `kdeconnect`, `kon`} | **{`historical`, `konnectd`, `rcs-notif`, `kdeconnect`}** | **wrong** — `kon` is actually `konnectd`, and `rcs-notif` is a separate source that doc 00 never lists |
| 7 | Hermes profiles: `personal` 43,169 messages / 1,538 sessions, `homelab` ~2 GB | not re-measured (out of scope, no `state.db` read) | unverified |
| 8 | `~/.hermes/scripts/` "are live collectors" incl. `sms-digest.py`, `infra_health_check.py` | present, but `~/.hermes/cron/jobs.json` = `{"jobs": []}` — **zero scheduled jobs** | **misleading** — the scripts exist; nothing schedules them |
| 9 | calendar implied in the diagram, never confirmed | **confirmed**: 41 rows, hourly collector, rolling ±window | **incomplete** — §8 |
| 10 | "Email is not in the event log" | correct, **and there is no email collector at all** (§9) | **correct but understated** |
| 11 | `follow_ups` empty | **confirmed 0 rows** | correct |
| 12 | `daily_reviews` empty | **confirmed 0 rows** | correct |
| 13 | `source_health` (2 rows) | **confirmed 2 rows** (`sms`, `calendar`) | correct |
| 14 | funnel `tier/confidence/decided_at/pushed` unwritten | **confirmed**; also `is_silent`, `is_clearable`, `actions_json`, `device_id` are unwritten | **correct but incomplete** — §6 |
| 15 | "3,162 rows spanning ~5 months of ledger and ~5 weeks of SMS" | ledger 2026-06-14→11-02 (~4.7 mo), SMS-in-events 2026-09-27→11-03 (~5.2 wk) | roughly right |
| 16 | *(not in doc 00)* | `events.actor_id` has a value with **no `persons` row** used by 3,085 rows | **new finding** — §11.2 |
| 17 | *(not in doc 00)* | `sms.db.sync_state.kdeconnect` has been in `error` since 2026-04-19 | **new finding** — §7.1 |
| 18 | *(not in doc 00)* | `funnel.db` has **no** `source_health` row — unmonitored | **new finding** — §7.1 |
| 19 | *(not in doc 00)* | `sms.db.date_sent` is stale (max 2026-02-19) vs `timestamp` (2026-11-03) | **new finding** — §5.2 |
| 20 | *(not in doc 00)* | `persons.emails` is NULL on 10/10; `role` embeds children's DOB | **new finding** — §11.2 |

---

## 13. Reproducing this document

```sh
python3 readmodel/tools/probe_sources.py              # all four stores
python3 readmodel/tools/probe_sources.py --structure  # + per-table column/null detail
python3 readmodel/tools/probe_sources.py --json       # machine-readable
python3 readmodel/tools/probe_sources.py --store funnel
```

The probe opens every store `mode=ro` (`immutable=1` for `funnel.db`, which needs it because of
the WAL sidecar), sets `PRAGMA query_only=ON`, and prints only aggregates, shapes, lengths and
hashes. It never selects `body`, `title`, `text`, `summary`, `display_name` or `address` into
output.
