# readmodel — the overlay's single queryable thing

One SQLite file, `readmodel/lifeos.db`, built from [`schema.sql`](schema.sql). It is **derived
data**: every row here was projected out of a store Hermes already owns, so the upstream stores
stay the evidence chain and this file can always be thrown away and rebuilt.

- Schema: [`schema.sql`](schema.sql) — 11 tables, 4 views (`validate_schema.py`, 2026-11-14), a Postgres port table at the top.
- Validation: [`validate_schema.py`](validate_schema.py) — applies the schema in memory, exercises
  every access pattern and view, and asserts the constraints bite. Synthetic ALICE/BOB data only.

## 0. Hygiene rules for anyone (agent or human) editing this directory

**Never quote an upstream value as an example.** `persons.role` upstream does not hold a role — it
embeds a **child's date of birth inline**, and this already leaked once into
[`docs/15`](../docs/15-source-field-mapping.md), where a real value of the form
`child-name, b. YYYY-MM-DD` had been copied verbatim. It was redacted; do not rediscover it.

Examples in this directory use invented placeholders only: **`ALICE`, `BOB`, `CHILD`, `ME`,
`<YYYY-MM-DD>`**. That applies to SQL comments, fixtures, docs and commit messages. The upstream
`persons.role` cell is never copied into `person.role` — see §2 of
[`schema.sql`](schema.sql), which projects a coarse `self/adult/child/service/unknown` enum
precisely so the DOB cannot ride along.

Related: [`docs/15`](../docs/15-source-field-mapping.md) (source field mapping), [`docs/16`](../docs/16-api-contract.md) (API contract), and [`schema.sql`](schema.sql) (tables, views, and invariants).

---

## 1. Create the DB

`sqlite3` CLI is not installed on this box — use Python (`AGENTS.md`).

```sh
cd readmodel
python3 -c "import sqlite3; sqlite3.connect('lifeos.db').executescript(open('schema.sql').read())"
```

Or, from a clean slate in one go:

```sh
cd readmodel && rm -f lifeos.db && python3 -c "
import sqlite3
con = sqlite3.connect('lifeos.db')
con.executescript(open('schema.sql', encoding='utf-8').read())
con.commit()"
```

Notes that will bite you otherwise:

- **`execute()` takes exactly one statement.** `schema.sql` is dozens. Use `executescript()`.
  It also runs the whole file in one implicit transaction — a syntax error leaves you with
  *nothing*, which is the behaviour you want.
- The script **`DROP`s before it `CREATE`s**, so running it is "rebuild", not "migrate". That is
  safe precisely because `lifeos.db` is derived. Do not put anything in it you cannot re-derive.
- `lifeos.db` is `*.db` and therefore **gitignored** (see [`../.gitignore`](../.gitignore)). The
  read model must never be committed — it is full of personal data (`AGENTS.md` rule 2).
- Seed and live rows at build `2026-11-04T03:02:29Z` (measured, not remembered — upstream is live,
  so re-run these before quoting them): 21 `connection`, 18 `source_health` covering 16
  connections, 7 `ingest_run`, 4 `brief_topic`. `brief` and `listen_history` are **0 by design**:
  they are app-written, never imported, and nothing has written them yet. Everything else is filled
  by the importers in this directory (`import_sms.py`, `import_notifications.py`, the events/calendar
  importers, Gmail via the existing Hermes read path), run by `build.sh`.
- **`build.sh` never works on the file that is being served** (2026-11-13). It builds into
  `<db>.next` and replaces `<db>` in its last step with one `mv`, after the new file validated;
  a build that fails leaves `<db>`, its sidecars and its state file byte-identical. App-written
  state — briefs, listens, dismissals and this layer's own `ingest_run` rows — is read from
  `<db>` after the importers finish and restored into the new file. The state file is per
  database (`.lifeos.state.json` for `lifeos.db`, `<db>.state.json` for anything else), a
  `<db>` holding fewer briefs than its state file is refused before anything is built, and a
  second build of the same path exits at once (`<db>.lock`). The swap order — checkpoint both
  files, `mv`, remove the old `-wal`/`-shm` — is load-bearing: a plain `mv` over a leftover WAL
  breaks the write path (`database disk image is malformed`); the comment in `build.sh` has
  the measurement.
- **Dismissals travel, and writers wait for the swap** (2026-11-14, W-34). The state file
  carries `event_state` (`event.ignored_at`, keyed by `event.dedupe_key`) beside
  `conflict_state`; neither is ever keyed by id. A carried dismissal that matches no row in a
  build is merged back into the next export from the previous state file, so it waits for its
  evidence for as many builds as it takes (an entry whose row *is* present is left to the
  database, so a dismissal the user restored is not resurrected). `<db>.swap.lock` (a second
  `flock` file; `<db>.lock` stays build-vs-build) is held **exclusively** by `build.sh` from
  just before the state read to the post-swap check. `POST /dismiss`, `POST /listen` and
  `brief.py` take it **shared before opening their write connection** and release it after
  closing, waiting up to 15 s; past that they write nothing (503 / exit 4). A lock file that
  cannot be created fails the build (exit 8) or the write; it is never skipped. `brief.py`
  selects through a read-only handle and opens its write connection fresh, under the lock.

- **A build reaches no network** (2026-11-14, W-32). Mail is the one source this layer
  fetches itself, and it is fetched by its own job into its own file: `email.db`, written
  only by `import_email_cache.py fetch` (which runs `import_email.py` against it), never
  rebuilt, so mail accumulates. `build.sh` step 4 is `import_email_cache.py copy`: it
  ATTACHes that file read-only and copies the `email` connection (matched by **name** — a
  connection id is a surrogate of one file), every mail row under an explicit
  `id = 3_000_000_000 + the cache row's id` (the same in every build), a `source_health` row
  measured from what landed, and the newest fetch's `ingest_run` row. No cache file, or a
  fetch that has not succeeded for two hours, is **not** a failed build: the build finishes
  and the email feed is marked `dead`, with the last good stamp. `LIFEOS_EMAIL_CACHE=<path>`
  points a scratch build at another cache. `email.db` is stamped with the `schema.sql` it
  was created from; when that changes, the next fetch rebuilds it under the new schema and
  keeps every id. Tests: `python3 readmodel/test_import_email_cache.py`.

- **Hermes' finished debriefs are a table** (2026-11-14, W-45, ADR 0001). `build.sh` step 5 runs
  `import_debriefs.py`, which reads two folders of the Obsidian vault **read-only** — the morning
  report `Daily/<date>.md` and the catch-up scripts
  `Agents/Tiddles/memory/catchup-archive/<date>[-evening]-script.txt` — plus the morning audio in
  `~/.hermes/profiles/personal/audio_cache/`, and fills `debrief` for the last 30 local days. The key
  is (`kind`, `debrief_date`, `slot`) and the id is `YYYYMMDD×10 + 1|2|3`, so a second run writes
  the same rows and an id never moves; a row whose file has gone is deleted. `debrief_date` is the
  LOCAL day in the file's name; `written_at_utc` is the file's mtime (a later edit moves it); a
  morning report's `##` sections, or a catch-up's paragraphs, are `sections` (JSON
  `[{heading, text}]`; a catch-up paragraph's heading is derived from its lead phrase, else its
  first six words). A file that cannot be used is **counted by reason** (no sections, future-dated,
  impossible date, unrecognised name, undecodable, too large), never dropped in silence, and the
  counts land in the `debriefs` connection's note. **A failure here never fails the build**: it
  marks that connection `dead` (its seed) and writes a failed `ingest_run` (`source='debriefs'`);
  `build.sh` has a fallback (`--mark-failed`) for a crash. There is no `source_health` row for it
  (that table's `source` is an `event.source`). `LIFEOS_VAULT` / `LIFEOS_DEBRIEF_AUDIO` point a
  scratch build at another folder. The importer prints counts, dates and exception class names —
  never a heading or a word of a debrief. Tests: `python3 readmodel/test_import_debriefs.py`
  (invented ALICE/BOB files; planted: no sections, future date, missing day, malformed name).

- **Every debrief can be played** (2026-11-15, W-48). Hermes deletes a catch-up's audio once Telegram
  has it, so `speak.py` (its own timer, `deploy/lifeos-speak.{service,timer}`, **never** `build.sh`)
  renders each debrief of the last 3 local days that has no playable audio with the local long-form lane
  (Chatterbox Turbo, `POST http://192.0.2.41:8882/v1/audio/speech`, `{"model":"tts-long","input":…,
  "response_format":"wav"}`, one request per debrief) into the gitignored `readmodel/audio/<kind>-<slot>-<date>.ogg`
  with a `.json` manifest beside it (`bytes`, `seconds`, `text_sha256`, and `sections[].start_s` — an
  **estimate** by characters over the measured duration, labelled as one: exact times would take one
  request, and one ~45 s server restart, per section). A morning report uses Hermes' own ogg when it
  exists; otherwise it is rendered after a normalisation pass (no markdown, emoji or URLs). **The files
  are the record, not `lifeos.db`:** the read model is recreated every 15 minutes, so `import_debriefs.py`
  re-finds each render by name and records it as `audio_path` only when the manifest agrees with the file
  (same size) and with the debrief's *current* text (same digest) — a catch-up Hermes rewrote is not
  played over its old words. A render is therefore playable at the next rebuild after it lands. A TTS
  outage writes no audio and exits 3; `speak.status` (one line) lets the `debriefs` note on Infra say how
  many debriefs wait for a voice and why. Tests: `python3 readmodel/test_speak.py` (the lane is stubbed:
  no GPU, no network; ffmpeg is the one local binary used).

- **What a debrief asks of you** (2026-11-15, W-53). `asks.py` (its own timer, `deploy/lifeos-asks.{service,timer}`,
  **never** `build.sh`) asks the LOCAL model (`http://192.0.2.41:30000/v1`, `Authorization: Bearer vllm`, model
  `local-model`, thinking off, temperature 0, strict JSON) which sentences of each debrief of the last 3 local
  days ask the reader to do, reply to, confirm or answer, and writes the gitignored
  `readmodel/asks/<kind>-<slot>-<date>.json` (with the text's `text_sha256`). An ask is kept only when its `quote`
  is a **verbatim substring** of the section it names (Markdown the model dropped is repaired back to the source's own
  characters; anything else is rejected and counted). The importer loads a file only when its digest matches the
  debrief's current text, re-checks every ask, and fills `debrief_ask_set` (one row per debrief that WAS read, so
  "asks nothing" differs from "not read yet") and `debrief_ask`. **The reader's answers are not in `lifeos.db`:**
  `POST /debrief/ask` appends to `readmodel/answers.db`, which no build touches. A model outage leaves every file as
  it was, exits 3, and `asks.status` lets the `debriefs` note on Infra say why. Tests: `python3 readmodel/test_asks.py`
  (the model is stubbed; one loopback stub server proves what is put on the wire).

- **Your answers reach the personal agent** (2026-11-15, W-54, decision D-11). `answers_to_hermes.py` (its own timer,
  `deploy/lifeos-answers.{service,timer}`, **never** `build.sh`) reads `readmodel/answers.db` and `lifeos.db` **read-only** and, for each ask
  whose latest answer has stood for 10 minutes (the undo window), retains one plain sentence into the Hindsight bank `obsidian`
  (`POST http://127.0.0.1:8889/v1/default/banks/obsidian/memories`, async, tags `lifeos-answer` + `debrief-ask`,
  `document_id: lifeos-ask-<ask_id>`, `update_mode: replace`): a changed answer replaces the old fact, a cleared one deletes the document.
  The ledger is `readmodel/answers_sent.db` (what was sent for which answer row, with the operation id; a retry re-uses the operation id,
  so a lost acknowledgement cannot duplicate). Loopback only; only the banks `obsidian` and `lifeos-verify-*` are ever allowed; an outage
  sends and records nothing and exits 3; counts only in logs and in the `debriefs` note. Tests: `python3 readmodel/test_answers_to_hermes.py`
  (Hindsight stubbed; `LIFEOS_E2E_HINDSIGHT=1` adds the scratch-bank end to end: retain, recall, replace, retract on a bank it creates and deletes).
- **What the installed Hermes can do that is not in use** (2026-11-16, W-59). `capabilities.py` (no timer: W-62's weekly run calls it)
  compares, **read-only**, what the installed tree `~/.hermes/hermes-agent` offers with the personal profile's `config.yaml` and the names of
  its installed skills, and writes the gitignored `readmodel/capabilities.json`: `{id, title, source: "installed", evidence: {path, key, line},
  state: in_use | available_off, how, sort, ...}`. Three sorts: **setting** (a boolean leaf of `DEFAULT_CONFIG` in `hermes_cli/config_defaults.py`,
  read with `ast`; prose from the comments beside it, `cli-config.yaml.example`, `configuration.md`, by full dotted path), **plugin** (a depth-1
  standalone `plugins/<name>/plugin.yaml`, state from `plugins.enabled`), **skill** (`skills/` and `optional-skills/` frontmatter; in use = installed
  and not in `skills.disabled`). `how` starts with the sort (`setting:` / `plugin:` / `skill:`), which is what W-62 maps to `touches`. The one
  sentence per item (`title`) is written by the LOCAL model (asks.py's client, loopback check and verbatim-quote guard, imported) from the tree's own
  description and kept only with a `quote` that is verbatim in it; otherwise the item keeps its name (`titled: "name"`), and an option the tree
  describes nowhere is `undescribed` and is never asked about. An item whose evidence does not resolve (path inside the tree, the line exists and
  names the key) is dropped. **No secret is read:** `.env` is never opened, no profile value is written for any setting, and a setting named
  key/token/secret/password is by name and state only (`secret_named`); `caution` flags names that widen what the agent may do unasked.
  `built_from` records the tree's `git describe`, the config's sha256 and a digest of the installed skills' names:
  `python3 readmodel/capabilities.py --check` exits 1 when any moved, `--verify` re-checks a file against the tree and config. An outage exits 3 and
  writes nothing. Tests: `python3 readmodel/test_capabilities.py` (model stubbed; a synthetic tree and profile; four planted offenders).
- **What got in your way, collected without you reporting it** (2026-11-16, W-58). `friction.py` (its own nightly timer,
  `deploy/lifeos-friction.{service,timer}`, **never** `build.sh`) appends one row per occurrence to the gitignored `readmodel/friction.db`
  (`friction(id, kind, source_ref, occurred_at_utc, quote, first_seen_utc)`; `id` is a hash of what happened, so a second run adds 0 rows;
  `source_ref` is ids only). **Read-only** sources: the personal profile's `state.db` (Telegram sessions; `mode=ro`, or `immutable=1` when it is
  WAL-mode without sidecars, and the status says which), its `cron/jobs.json`, `answers.db` and `lifeos.db` (the last two through W-55's
  `reasks.py`). Kinds found by rule: `resend` (the owner's same normalised text again within 120 s) · `slow_answer` (the LAST assistant text of a
  turn more than 120 s after his message) · `job_failed` (an enabled job whose last run is `error`, one row per local day) · `ask_wrong` ·
  `ask_back` (`answered_then_back`) · `ask_ignored` (no answer 3 days after the debrief). One kind by the **local model only**: `correction`,
  kept only with a `quote` that is verbatim in the owner's own message (asks.py's client, LAN check and guard, imported); a model outage skips just
  that kind, exits 3 and says why. **The owner's message** is `role = 'user'`, not a system notice (`display_kind`), not a compaction summary, and a
  row Hermes replayed (an inactive twin at the same instant) counts once. Quotes stay in `friction.db`; stdout, the journal and `friction.status`
  carry counts per kind only. **W-62 reads:** `friction.recent(path, days=14, now=None, kinds=None)` (rows incl. `quote`),
  `friction.counts_by_kind(path, days, now)`, `friction.read_status(path)` (`last_7d`, `total`, `added`, `skipped`, `sources`, `ok`/`reason`); the API
  never opens `friction.db`. Tests: `python3 readmodel/test_friction.py` (model stubbed; a synthetic `state.db` with the real column shape; plants).
- **Weekly proposals tying friction to unused capabilities** (2026-11-23, W-62). `proposals.py` (its own weekly timer,
  `deploy/lifeos-proposals.{service,timer}`, Mondays 04:20, **never** `build.sh`) reads the last 14 days of `friction.db`
  and `capabilities.json` (rebuilding `capabilities.json` first via `capabilities.py --check` when stale), asks the
  **local model only** (`asks.py`'s client and LAN check) for at most 3 concrete proposals, and writes the gitignored
  `readmodel/proposals/<ISO week>.json` + counts-only `readmodel/proposals.status`. Code — never the model — checks every
  `friction_id`, verbatim `quote`, `capability_id` state, `touches` mapping (from `how`), deduplication, and the cap of 3.
  Zero is a valid week (nothing pads an empty week); a failed run leaves the last good week untouched. Nothing is applied
  and nothing outside `readmodel/` is written. **W-63 reads:** `load_week`, `latest_week`, `read_status`, and suppresses
  answered proposals via `check_proposals(..., suppressed=ids)`. Tests: `python3 readmodel/test_proposals.py` (stub model +
  planted offenders).

- **Where each section starts in the audio** (2026-11-15, W-52). `debrief.audio_sections` /
  `audio_section_timing` (CHECKed: an array as long as `sections`, only with audio, from 0, a stated label)
  carry `[{index, start_s}]` and how it was made, so the app can jump by section. `speak.py` now snaps each
  estimated start to the midpoint of the nearest silence within ±12 s (`ffmpeg silencedetect`, −35 dB, ≥ 0.35 s;
  never out of order; label `snapped_to_pause` only when one moved) and `python3 readmodel/speak.py --resnap`
  does the same to manifests already on disk from their own ogg — no lane, no vault, no render; the ogg, its
  size and the text digest are untouched, so the pair stays valid. Hermes' own morning ogg has no manifest:
  `import_debriefs.py` reads its length from the Ogg itself (the last page's granule position minus the
  Opus pre-skip, over 48 kHz — pure Python, checked against `ffprobe` and against the five real renders'
  manifests) and estimates by characters. Audio whose length cannot be read gets NULL, counted in the
  importer's output. Measured on the five real renders (2026-11-15): all 46 starts moved, by a median of
  1.1 s and at most 4.8 s — this lane does not pause longer at a paragraph than at a sentence, so a snapped
  start is the nearest *sentence* boundary, not provably the section's own (docs/16 says so). A schema
  change: rebuild, then restart `lifeos-api`.

Validate the schema without touching the real DB:

```sh
cd readmodel && python3 validate_schema.py     # prints PASS/FAIL per check, exit 0 = green
```

---

## 2. Why SQLite and not Postgres

Decided, not considered: **one SQLite file.**

1. **There is no Postgres to use.** This box has no `psql` client, and every Postgres container
   running is private to another application (Hindsight's 5432 among them). Standing up a new
   instance to hold a materialized copy of data that already lives in SQLite files would add a
   daemon, a backup story and a set of credentials in exchange for nothing.
2. **The access pattern is a single-reader PWA.** Five endpoints, all read-only, all served from
   one process on one host. That is SQLite's best case, not a compromise. Render budget is <50 ms
   with no model call in the request path — an in-process file read beats a socket hop.
3. **The data is small and the write cadence is hourly.** ~3.2k events today, growing at roughly
   the rate of the notebook's day, plus ~2.1k notifications per ~3 days. Nothing here needs a
   connection pool.
4. **The upstream stores are already SQLite**, and `ATTACH`-ing one is a real option during
   import experiments. Cross-engine work would cost a translation layer for no benefit.
5. **WAL + `mode=ro` gives the safety property we care about most**: whoever reads the read model
   cannot write it, and cannot corrupt the upstreams, which we only ever open read-only anyway.

What we give up, honestly: concurrent writers (irrelevant — one importer at a time), a proper
`jsonb` with GIN indexing, `timestamptz` semantics, and anything resembling operational
familiarity for a future hosted deployment. If the overlay ever grows multiple writers or leaves
this box, see §3.

---

## 3. The Postgres port path

`schema.sql` opens with a port table: every SQLite-ism in the file, next to its Postgres
equivalent. The short version, in order of how much it will hurt:

| what | why it needs work |
|---|---|
| `STRICT` tables | Delete the keyword. PG columns are already strictly typed; you get the same behaviour for free. |
| `TEXT` timestamps | `'YYYY-MM-DDTHH:MM:SSZ'` becomes `timestamptz`. This is the one place a mechanical translation can produce **wrong** data — send tz-aware values or you will silently shift hours. |
| `TEXT` JSON → `jsonb` | `json_valid(x)` → `CHECK (jsonb_typeof(x)='array')`; `json_extract` → `->`/`->>`; `json_each` → `jsonb_array_elements_text` in a `LATERAL`. The `v_crossref` comment carries the exact rewrite. |
| `GENERATED ... VIRTUAL` | PG has only `STORED`. `attention_band` becomes STORED; `brief.word_count` is already STORED so it transfers unchanged. |
| `strftime(a,'-3 days')` | `a - interval '3 days'`. **Do not** carry a `datetime()` derivation anywhere — see §6. |
| Indexes | Mostly identical. The one real upgrade: `event_crossref_idx` is an in-memory JSON array compare in SQLite (fine at ~3k rows) and becomes a **GIN index on `participants`** in PG. |
| `UNION ALL` in `v_inbox` | Add `::integer` / `::text` casts to the `NULL` placeholders in the first arm, or PG infers `text` for the whole column. |

The port table is the contract: **if you add a construct that is not in it, add it to the table
in the same commit.** That is what keeps "mechanical" true six months from now.

---

## 3b. What the data can and cannot support (measured, not assumed)

Read this before writing a feature that promises coverage.

| fact | consequence |
|---|---|
| **`events.db` was bootstrapped 2026-10-27.** Nothing in it predates that. | The timeline has no history before late October. Anything older must come from `sms.db` directly. |
| **Two SMS stores.** `events.db` holds **996** sms rows (its ingest runs `--days 3`); `~/sms-sync/data/sms.db` holds **41,682** rows spanning 2022-03 → 2026-11 (measured 2026-11-04T01:01Z; both stores are live and grew during the day — quote these with a timestamp, never as constants). | The importer reads `sms.db` for history. `source_store` exists so a row's PK is unambiguous. |
| `sms.db.date_sent` is **stale** (max 2026-02-19); `timestamp` is current (max 2026-11-03). | Use `timestamp`. Do not "fix" this to `date_sent`. |
| **`funnel.db` covers 4.72 days.** | Notifications older than that are gone, not absent. `source_health` says so; the UI must too. |
| **`source_health` upstream has 2 rows for 11 real connections.** `funnel` has no row at all. | The importer must **synthesise 9 rows**. Our seed of 7 is a starting point, not the full set. |
| **`sms-sync:kdeconnect` has been in `error` since 2026-04-19.** | A stale SMS connector is the default state of this stack, not an incident. |
| **Calendar is a rolling window** (`--back 2 --fwd 14`), 41 rows, nothing older anywhere. | Calendar history is **not backfillable**. Never promise "look back 6 months". |
| **All 744 upstream conflicts are unresolved** (measured 2026-11-04T01:01Z; the store grows — it was 737 the previous day); there is no engagement or dismissal signal anywhere. | `conflict.resolved_at` / `resolution` start NULL and carry no information until the app is actually used. Do not invent a heuristic. |
| **Upstream `conflicts` has no deadline column at all.** Its columns are `id, found_at, kind, severity, summary, event_ids, resolved_by`. | `conflict.due_at`/`due_at_utc` are **NULL on all 744 rows**. An earlier importer invented `due_at = opened_at` for the 244 `commitment_due_passed` rows — a fabricated deadline that made every one of them read as overdue-by-exactly-its-own-age. Gone. The `chat` rows carry real `meta.due` timestamps, but linking those into `due_at` was deliberately **not** done: it would be a new derivation nobody verified. |
| **`event_ids` is NULL on 99/99 `silent_1to1_channel` and 27/27 `stale_source`.** | Those kinds attach to a channel or a source, never to one event — hence `conflict.channel` / `conflict.source` are first-class columns. |
| **3,085 upstream rows have an `actor_id` with no `persons` row** (2,563 ledger + 521 sms + 1 report). | `event.actor_id` is a **soft reference with no FK**. Placeholder persons are expected. |
| `persons.emails` is NULL on 10/10; `persons.role` embeds a DOB. | Neither is copied verbatim. See the hygiene rule in §0. |
| `com.spotify.music` posts 46 notifications. | **A notification is not a listen.** `listen_history` is never seeded from the notification stream. |

---

## 4. The five query patterns

Five screens need five queries. Each has exactly one index, and the index exists *because* of the
pattern — no speculative indexes. `validate_schema.py` prints the `EXPLAIN QUERY PLAN` for each and
asserts the intended index is used.

### P1 — Inbox by `attention_score` → `event_inbox_idx`

The "Waiting on me" screen, the app's opening move, the one checked 20×/day.

```sql
SELECT id, source, channel, occurred_at_utc, attention_band, title, summary, attention_score
FROM event
WHERE ignored_at IS NULL AND has_action = 1
ORDER BY attention_score DESC, occurred_at_utc DESC
LIMIT 50;
```

```text
SCAN event USING INDEX event_inbox_idx
```

**Sort on `occurred_at_utc`, never `occurred_at`.** The stores do not share a clock: 41k+ SMS
rows are US-Central wall clock carrying a literal `Z`, while funnel and Gmail rows are true UTC.
Sorting on the raw column was demonstrated to drop a whole source out of an hour window
(2026-11-03 20:00–22:00Z returns **72** rows under the raw column — notification 70, email 2,
SMS **0** — against **104** under the corrected column, with all **32** SMS rows interleaved).
`occurred_at` is kept verbatim as the upstream evidence pointer and is never rewritten.

Partial index (`WHERE ignored_at IS NULL AND has_action = 1`) because ignored rows are the
majority over time and this screen never reads them; column order matches the `ORDER BY`, so there
is no sort step. For the unified queue (events **and** conflicts) read `v_inbox` instead.

### P2 — Timeline by `occurred_at_utc`, grouped by thread → `event_timeline_idx`

```sql
SELECT hour_bucket, thread_key, source, COUNT(*) AS n, MAX(thread_last) AS last_seen
FROM v_timeline
WHERE occurred_at_utc >= :from AND occurred_at_utc < :to
GROUP BY hour_bucket, thread_key, source
ORDER BY hour_bucket DESC, thread_key;
```

```text
SEARCH e USING COVERING INDEX event_timeline_idx (occurred_at_utc>? AND occurred_at_utc<?)
```

A **covering** index: the window scan, the `thread_key` grouping and the source chips all read
from the index without touching the table.

### P3 — Crossref window join → `event_crossref_idx`

The calendar↔message join. Normally called through `v_crossref`; the shape is:

```sql
SELECT cal.id AS calendar_event_id, msg.id AS related_event_id, msg.source, msg.title
FROM event cal
JOIN event msg
  ON  msg.source IN ('sms','notification','email','eventlog')
  AND msg.occurred_at_utc >= strftime('%Y-%m-%dT%H:%M:%SZ', COALESCE(cal.window_start_at, cal.occurred_at_utc), '-3 days')
  AND msg.occurred_at_utc <= strftime('%Y-%m-%dT%H:%M:%SZ', COALESCE(cal.window_end_at,   cal.occurred_at_utc), '+1 hour')
  AND EXISTS (SELECT 1 FROM json_each(cal.participants) c
              JOIN json_each(msg.participants) m ON CAST(m.value AS TEXT) = CAST(c.value AS TEXT))
WHERE cal.source = 'calendar'
ORDER BY cal.occurred_at_utc, msg.occurred_at_utc;
```

Both sides of the window must be true UTC. `window_start_at`/`window_end_at` already are (they come
from `meta.start`/`meta.end`), which is why the view bounds on them; the `COALESCE` fallback is
`occurred_at_utc`, never `occurred_at`, because on calendar rows `occurred_at` is local wall clock
while its own window is UTC.

```text
SEARCH cal USING INDEX event_crossref_idx (source=?)
SEARCH msg USING COVERING INDEX event_crossref_idx (source=? AND occurred_at>? AND occurred_at<?)
```

### P4 — Infra by connection → `event_connection_idx`

```sql
SELECT c.name, c.status, c.note, s.visibility, s.staleness_seconds,
       r.started_at AS last_run, r.ok, e.occurred_at, e.title, e.summary
FROM connection c
LEFT JOIN source_health s ON s.connection_id = c.id
LEFT JOIN ingest_run    r ON r.id = (SELECT id FROM ingest_run
                                      WHERE connection_id = c.id
                                      ORDER BY started_at DESC LIMIT 1)
LEFT JOIN event         e ON e.connection_id = c.id
WHERE c.name = :conn
ORDER BY e.occurred_at DESC
LIMIT 100;
```

```text
SEARCH c USING INDEX sqlite_autoindex_connection_1 (name=?)
SEARCH e USING INDEX event_connection_idx (connection_id=?)
```

The Infra screen is per **connection**, not per source: one collector can own several sources, and
`status`/`visibility`/`staleness_seconds` together are what let every other screen say
*"SMS collector last ran 03:12, RCS is not covered"* instead of rendering an empty evening.

### P5 — Latest brief → `brief_latest_idx`

```sql
SELECT brief_date, headline, body, word_count, generated_at, model,
       window_start_utc, window_end_utc, event_ids, conflict_ids
FROM brief
WHERE status = 'published'
ORDER BY brief_date DESC
LIMIT 1;
```

`window_start_utc`/`window_end_utc` are the **delta this brief summarised**, not the backlog: at this
build the open queue is 901 rows with 751 open conflicts, and a brief over that reads as a guilt
counter (docs/17 §2). `window_start_utc IS NULL` means first run — a 24 h look-back, which the
brief's own text is expected to say. `status = 'published'` in the predicate is not decoration: a
`failed` row is one the generator's own verification rejected, and serving it would render prose the
schema already decided it cannot vouch for. `brief_date` is a local calendar day and is deliberately
not a `*_utc` field — do not present it as an instant.

```text
SCAN brief USING INDEX brief_latest_idx
```

`brief_day_uniq` (one brief per day) would already answer this; `brief_latest_idx` exists so the
pattern has a **named** index rather than silently borrowing another one's.

---

## 4b-ii. "Needs you today" — the short list (`v_needs_you`, W-8)

`v_inbox` is every open thing (17 conflicts + ~100 notifications on 2026-11-13, every
notification ranked "now" because the score decays gently). `v_needs_you` is a view over it that says
which few are *today's*. It is the **only** place the rule lives; the API filters on its `section`
column and the client renders what it is given.

| clause | rule |
|---|---|
| conflicts | eligible unless `severity = 'info'`, `kind = 'unexplained_event'` or `kind = 'silent_1to1_channel'` (those fold; the last is D-10, 2026-11-14: a silent channel is a coverage gap, not a to-do). Order: `high`/`critical` first, then the one whose linked event is **oldest** (waiting longest), then id. |
| events | one row per thread — the newest actionable row of the `thread_key` — and only if it is within **48 h of `meta.built_at`**. Older rows of that thread, and older threads, fold. Order: `attention_score DESC`, newest. |
| not actions | a notification matching a row of `quiet_rule` (in `schema.sql`: package, optional lower-cased title, and *why*) is never eligible and folds — it is neither hidden nor dismissed. Three rows today: the Clock app (`com.google.android.deskclock`, all its notifications), Gmail titled `me` (the owner's own sent mail) and the Phone app (`com.google.android.dialer`) titled `Help us improve` (its post-call feedback survey; W-44). The Phone rule is by exact title: a missed call and a voicemail come from the same package and stay eligible. `has_action = 1` only means the notification carried buttons. A quiet row does not count as its thread's newest row, so a newer `me` cannot fold the real mail under it. Add a row only for something measured, with the reason beside it (W-42). |
| cap | conflicts first, then events; the first **7** eligible rows are `section = 'top'`, `needs_rank` 1..7. Everything else is `fold`, `needs_rank` NULL. |

Not what D-2 literally said, and why: **no conflict has a `person_id` or a `due_at_utc`** (0 of 17 on
2026-11-13), so there is nothing to collapse per person and no "due within 48 h" to test. The 48 h
window is anchored on `built_at`, not the wall clock, so the same file always answers the same way;
a file with no `built_at` folds every event. Measured on a scratch copy of the 2026-11-13T23:22:51Z
build: 120 inbox rows → **7 top** (4 conflicts, 3 events) + 113 fold; 8 events were eligible, 4 of
the 17 conflicts. `validate_schema.py` §8 holds the rule on a synthetic fixture and shows its
mutations of the view (cap, window, fold list incl. silent channels, per-thread, high-first, and each
`quiet_rule` clause) each being caught.

Measured on a scratch build of 2026-11-14T18:29:29Z (W-42): of 98 action-flagged event rows in the
last 7 days, 13 were the Clock app and 2 of 4 Gmail rows were titled `me`; the top 7 held a silent
channel, three overdue commitments, the Clock, a Gmail `me` and a Phone notification. After the
rule and D-10 it holds three overdue commitments and four real notifications.

Measured on a scratch build of 2026-11-14T20:12:11Z (W-44): of 3 `has_action = 1` Phone-app notifications
in the last 7 days, by title class: missed call 1, voicemail 0, feedback prompt 1, other 1 (a spam-call
notice). The feedback prompt had been in the top 7. After the rule the top 7 is three overdue
commitments and four app notifications (Gmail, Outlook, Teams, ServiceNow Agent); the Phone app has 0
eligible rows.

### The words on a row (W-40)

`v_inbox` (and `v_needs_you`, which passes them through) carry five columns that are the only
text a queue row is built from. The read model chooses them at build time; the API passes them
through and the client renders them (`docs/16` §3).

| column | what it is | NULL means |
|---|---|---|
| `display_title` | the thing in a person's words | never null |
| `display_line` | one line under it | nothing honest to say |
| `waiting_since_utc` | the instant it has waited **from** — never the detector's clock | not known |
| `label` | a one-or-two-word chip | never null |
| `display_why` | one plain sentence of why it is here | never null |

| kind | title | line | `waiting_since_utc` | label |
|---|---|---|---|---|
| `commitment_due_passed` | the linked commitment event's own text | `Was due Wed Oct 28, 2:30 pm` (the age is the row's chip, W-44) | the due instant | Overdue |
| `silent_1to1_channel` | `<Name>: your texts have gone quiet`, else `A text thread has gone quiet` | `Nothing on your usual thread for N days — they may have moved to RCS or iMessage` | detection minus N days | Gone quiet |
| notification | `<App name>: <title>` (a title under 3 characters uses the message) | the message (`body`) | its own time | the app name |
| `unexplained_event` · `correction_on_record` · `stale_source` | plain sentences | plain sentences | NULL | Unexplained · Correction · Out of date |
| email · text · other event | its subject · `Text from <who>` · its title | its summary (unless it is a dump) | its own time | Email · Text · … |

Where each input comes from, measured on a scratch build of 2026-11-14T18:29:29Z:

- **The due time is structured.** `commitment_due_passed.due_at` is NULL (no upstream column), but
  the linked commitment event carries `raw.meta.due`, a naive America/Chicago wall clock (3 of 3).
  The detector's prose repeats it (`commitment #N due <stamp> ...`) and is the fallback. SQL has no
  zone database, so the view applies the US rule (CDT from the second Sunday of March 02:00 to the
  first Sunday of November 02:00); `validate_schema.py` §11 compares that expression with
  `zoneinfo` at 240 instants around both transitions for 2025-2030 and shows three planted
  rule errors failing it. The line no longer counts the age (W-44: the chip said "Overdue · 16 days" under a line saying "16 days overdue"); the chip counts from `waiting_since_utc` on the client.
- **The name is one strict pattern.** `silent_1to1_channel` has no `person_id` (0 of 1); its prose is
  `<Name> (<handle>): ...`. The name is the text before the first ` (`, 2-40 characters, starting with
  a capital and made only of letters, spaces, apostrophes, dots and hyphens, with the handle's `): `
  after it. Anything else (a lower-case name, a digit, a hash) gives the generic title. N is the
  `silent <N>d` in the same prose; without it the line says "for a while" and `waiting_since_utc` is NULL.
- **A notification's `summary` is not its message.** It is the importer's own coordinate,
  `<package_class>: <package>` (94 of 94 action-flagged notifications), so a notification's words come
  from `title` + `body` + `raw.app_name`, and any summary shaped like that dump is treated as none.
  (The backlog item said "line = the summary"; the data says otherwise.)
- **Other people's words are withheld, not rewritten.** A title, summary or body that carries a
  `#<digits>`, a date stamp, a `snake_case` word or the word "conflict" is not shown (the row falls
  back to a plainer title or no line). On the same build 3 of 114 rows (two Outlook, one Messages
  notification) would otherwise have failed the rule. A hex hash is not gated in SQL (GLOB cannot
  tell one from the word "decade"; 0 found); the guard still fails on one.

`validate_schema.py` §11 is the guard: it walks every row of `v_inbox` and `v_needs_you` in the
fixture, fails on any rule-5 pattern in a title, line, label or why, and prints how many rows it
walked. `python3 validate_schema.py --guard-db <scratch.db>` runs the same walk over a real read model
(opened `mode=ro`, counts only, exit 1 on any offender; shown failing on a scratch copy with one
planted `#48213`). Measured 2026-11-14 on the 18:29:29Z build: 114 rows walked, 0 offenders. Each pattern, each SQL clause above and the withholding gate has a
planted mutation that it must catch.

---

## 4b. The `attention_score` rubric

Computed **at insert by the importer** and stored. Never computed at query time — the render budget
is <50 ms with no model call in the request path (`docs/20`), and a score that changes under the
user's feet makes the queue feel random.

### Conflicts (the "Waiting on me" feed)

Fitted to the measured distribution of 730 real conflicts (none resolved):

```
contribution = base(severity) × recency(age_days) × linkable(?)
```

| factor | value | rationale |
|---|---|---|
| `base(high)` | **1.0** | 99 rows — `silent_1to1_channel`. The spouse channel going quiet is the highest-signal thing this system can observe. |
| `base(medium)` | **0.5** | 277 + 241 + 27 = 545 rows (`unexplained_event`, `commitment_due_passed`, `stale_source`). Half of high: real, but these fire in bulk and must not all top the queue. |
| `base(info)` | **0.0** | 86 rows — `correction_on_record`. A corrected record is a *data-quality* note, not something the user must act on. Zero by default; visible on the evidence screen, absent from the queue. |
| `recency` | **`exp(-age_days / 7)`** | Half-life ≈ 4.85 days. Old conflicts decay rather than pile up: at 7 days a high conflict scores 0.37, at 14 days 0.14. Without decay, 730 never-resolved rows would freeze the queue's top permanently. |
| `linkable` | **1.0 / 0.5** | 1.0 when `event_id IS NOT NULL`, 0.5 otherwise. An unlinkable conflict is *weaker evidence* — you cannot open the thing it is about. The 0.5 keeps 126 unlinkable rows from flooding the queue while still letting the worst ones through. |

Banker's note on why decay is exponential and not linear: the queue is read many times a day, and
the difference between "3 days old" and "5 days old" should not be a cliff. Exponential is also the
one form that composes — `base × decay` stays in `[0,1]` with no renorm step.

### Events

`event.attention_score` uses the same shape with per-source bases (the importer owns the constants):

```
attention_score = base(source, channel, has_action) × recency(occurred_at) × confidence
```

`tier` must be set consistently with it — `attention_band` is a **generated column** derived from
`attention_score`, so it can never drift, but `tier` is a plain column and the importer is
responsible for keeping the two in agreement. `validate_schema.py` asserts band consistency for
`v_inbox`.

There is **no engagement or dismissal signal in the data**, so no factor uses one. `ignored_at` is
the only dismissal input and it is app-written, meaning it is empty until the app is used. Do not
invent a "learned" weight on top of a column that is always NULL — that is what makes a ranker
feel confident and be wrong.

#### The email constants, and the mistake they replaced

`import_email.py` fills the same shape as

```
base = 0.55 asks something of you (has_action = 1, inbound only)
       0.30 otherwise (it reached a person's mailbox)
       0.15 bulk-listed (CATEGORY_PROMOTIONS/SOCIAL/UPDATES/FORUMS)
recency    = exp(-age_days / 7)      same half-life as conflicts, same reason
confidence = 0.6 flat                keeps every email row ≤ 0.33, i.e. never in 'now'
```

Time columns for this source (schema amendment, 2026-11-03): Gmail's `Date:` header carries a real
numeric offset, so the importer converts once and stores true UTC. That makes the three time
columns collapse to the easy case —

```
time_basis        = 'utc'                    (or 'unknown' for an offsetless header; never 'local_naive')
tz_offset_minutes = 0                        (NULL when time_basis='unknown')
occurred_at_utc   = occurred_at, always      measured 200/200 identical, not assumed
```

`import_email.py` asserts all three relationships at insert, so a future "normalisation" that moved a
value would fail loudly rather than silently shifting mail on the timeline. Note the schema's CHECK
still admits `'local_naive'` (the calendar and SMS importers need it), so for email that rule is
enforced by the importer, not the database.

The first version of the "asks something" test was an untiered keyword regex, and on the real first
import it flagged **191 of 200** rows as actionable — 181 of them categorised promotions. It was
measuring marketing vocabulary, not intent, and would have filled "Waiting on me" with coupons.
The rule is now **inbound AND (a strong request phrase OR (a weak action word AND unread))**, with
bulk mail excluded from `has_action` outright.

On the same 200-message window the current code yields **4** actionable rows (1 `soon`, 12 `fyi`,
188 `noise`). One number, from a real run — verified against `.verify_email.db` built from this
schema, `--days 30 --max-messages 200`, and re-checked with

```sql
SELECT COUNT(*) FROM event WHERE source='email' AND has_action=1;   -- 4
```

Both numbers are counts, not content — the point is that a ranker the user cannot audit starts by
being untrustworthy in exactly this way.

---

## 5. `v_crossref` — the join logic in words

**STATUS: EXPERIMENTAL.** Correct as SQL, weak as evidence — see the measured numbers below.

Calendar-to-messages cross-referencing (`v_crossref`), built as one SQL join. On our stack both sides are
already rows in the **same** `event` table, differing only by `source`.

- **Left side** — `cal`: `source = 'calendar'`. A meeting is an **interval**, not an instant:
  `[coalesce(window_start_at, occurred_at_utc), coalesce(window_end_at, occurred_at_utc)]`, mapped by
  the importer from the upstream `meta.start` / `meta.end`. Both window bounds are real UTC.
- **Right side** — `msg`: a **conversational** source — `sms`, `notification`, `email`,
  `eventlog`. Money moving (`ledger`) and a disk filling up (`infra`) are not relevant mail for a
  meeting, so they are excluded.
- **Time** — `msg.occurred_at_utc ∈ [cal.start − 3 days, cal.end + 1 hour]`. Asymmetric and generous
  on purpose: the agenda, the address, the attachment almost always arrive 24–72 h *before* the
  meeting, and people rarely keep discussing one past its first hour. Generosity is cheap insurance
  because clocks disagree across sources — `sms.db` stamps come from the phone, `funnel.db` carries
  both `posted_at` (device) and `received_at` (server), and ingest lag is routinely hours.
- **This view shipped a clock bug for its whole life (found 2026-11-03).** The *join* used
  `occurred_at_utc`; the *projection* did not — `meeting_at`, `related_at` and the
  `minutes_relative` subtraction all read the raw stamp. Result: **390/390 rows** reported an offset
  wrong by exactly the timezone difference (+300/+360 min), so every cross-reference read "5 h
  before the meeting" for a message that arrived at it. Membership was fine, which is precisely why
  nobody noticed: the row count looked right. Lesson for every view here — **auditing the `ON`
  clause is not enough; a view can select a different column than the one it joins on.**
- **Participant** — both rows must resolve to the **same `person`**, and matching goes *through*
  the `person` table, never by string-comparing upstream names. A calendar row's `actor_id` holds a
  **real person name** (calendar labels are personal names, and upstream `source_health` says
  "event titles verbatim"), while SMS rows carry resolved person ids. Those are two different
  identifier spaces; `person.upstream_actor` is the mapping anchor that bridges them. The importer
  records the person id on both sides — it never copies the name into a participant. A row with no
  resolvable participant matches nothing, because an anonymous calendar block cross-referencing to
  nothing is the truth.
- **Shape** — INNER join on the participant (a time overlap alone is not cross-referencing), with
  the calendar's participant array exploded so each output row carries **which person** connected
  the two, plus a signed `minutes_relative` (negative = the message arrived before the meeting).

**Measured on the real 41 calendar events, so nobody over-promises:**

- raw time-window matching alone gives **median 0 matches and a max of 808** — the 808 is just "the
  whole notification funnel overlaps this long block". Time overlap by itself is not a relationship.
- participant-gated (what the view does): **11 of 41** events match. **A typical day yields 0–1
  rows.** This is a garnish on the brief, not a feed — do not build a screen that expects it full.
- the participant link is partly **an accident of naming**: a calendar `actor_id` is a calendar
  *label* that happens to be the owner's name. That is why the view carries a **`match_basis`**
  column (`person_time_window`), and why consumers must additionally filter placeholder people
  (`person.role = 'unknown'`) before treating a match as real. Without that filter you are reading
  a coincidence of naming as "a message about this meeting".

Two upstream quirks the view absorbs: **6 of 41 windows are all-day bare `YYYY-MM-DD`** (normalised
in-view to the full UTC day) and `occurred_at` **drops the timezone** (so the window must come from
`meta.start`/`meta.end`, never from `occurred_at`). `meta.location` is non-NULL on 41/41 but **empty
on 32**, so `location IS NOT NULL` is worthless as a filter.

**Coverage warning the UI must honour.** Calendar rows exist only inside the collector's rolling
`--back 2 --fwd 14` window; nothing older is reachable anywhere, so **calendar history is not
backfillable**. `v_crossref` returns nothing for a date before that window — a hole in collection,
not an empty calendar. Any caller must join `source_health` (connection `calendar`,
`visibility='partial'`) and say so. The overlay must never promise "look back six months at your
calendar".

---

## 5b. `dedupe_key` — fixed formulas, do not improve

Every formula below was collision-tested against the real stores. `dedupe_key` is `NOT NULL UNIQUE`
and is the only thing making re-import idempotent.

| store | formula | result |
|---|---|---|
| `events.db` | `source \| source_ref` | 3,660/3,660 distinct, 0 collisions (2026-11-03) |
| `sms.db` | `'sms' \| messages.source \| internal_id` | 41,682 distinct, 0 collisions (2026-11-03) |
| `funnel.db` | its own existing `dedupe_key` column | 0 collisions |
| `events.db` `conflicts` | the **subject**: `'conflict-subject' \| kind \| event_ids`, or `kind \| summary` with 1–4-digit numbers masked when the row points at no event (`import_events.conflict_subject_key`) | 2,120 upstream rows → 47 subjects → **17** still raised by the latest detector run and imported (2026-11-13) |

**Conflicts are one row per subject since 2026-11-13.** The detector appends a row for
everything still true on every run (~12 a day) and has no key of its own; the old formula hashed
`found_at`, so each re-raise became a new conflict — 2,103 open rows for 35 things, and a
dismissal that the next run undid. Now the row is the **latest** raise (id, `opened_at`, text),
`conflict.id` is that raise's upstream id rather than a build-order number — the brief skips
conflict ids it already summarised, and a re-used surrogate would hide other subjects — and a
subject the latest run no longer raises is not imported. `build.sh` carries dismissals on this
key. "Open since" (the first raise) is computed but has no column yet (W-8). `python3 readmodel/test_import_events.py` pins it (7 tests).

**A row keeps its id across rebuilds (W-33, 2026-11-14).** `event.id` is not assigned: it is
`BASE[source_store] + source_row_id`, with `events` 0 · `sms` 1,000,000,000 · `funnel`
2,000,000,000, and mail `3,000,000,000 +` its row id in `email.db` (`import_email_cache.py`).
Insertion order used to decide it, so one new upstream row renumbered everything imported
after it, and a client holding an id across a rebuild named a different row. The bases live
once in `readmodel/ids.py`; `schema.sql`'s `event_id_is_source_pointer` CHECK refuses any row
whose id is not its pointer (and a `gmail` row that claims one), and `validate_schema.py` §10
proves the Python and SQL numbers agree. The mail range is *not* a CHECK: `email.db` is built
from the same schema and holds raw ids 1, 2, 3 …, which the build's copy rebases. The ranges
cannot meet (max `source_row_id` 220,973 / 80,340 / 11,899, measured 2026-11-14) and stay far
below 2^53. `conflict.event_id` still resolves through `(source_store='events', source_row_id)`
to the new id. `test_import_events.py` (`StableIds`) pins it end to end.

**Rejected, and why — do not resurrect:**

- `source|occurred_at|actor_id` — **loses 2,628 rows (74%)**. All 2,563 ledger rows sit at exactly
  `00:00:00` with a single actor, so they collapse into one.
- `package|title|posted_minute` — loses 277 rows.

If a new source needs a formula, add a row to this table in the same commit, with a collision count
from the real store. A dedupe formula nobody measured is a data-loss bug with a comment attached.

### Changing a formula is a destructive change, not a refactor

The SMS key went from `sms|sms|internal_id` (what the code actually wrote — it passed the literal
`"sms"` twice, so the collector source never entered the hash) to
`sms|<messages.source>|internal_id`. **All 41,682 keys changed.** Two things that look like the same
claim are not:

- *`internal_id` is globally unique* (true: 41,682/41,682) only says two rows cannot **collide**.
  It says nothing about whether a row's key **value** changes — the old body hashed `"sms"`, the new
  one hashes `"historical"`, and those are different strings.
- Therefore **a populated pre-fix `lifeos.db` cannot be upgraded by re-running the importer**: it
  would insert 41,682 rows under new keys and orphan the old ones. The action is delete and rebuild
  (`build.sh` always builds a fresh file and swaps it in). Any future key change carries the same rule.

Baseline discipline, because this is how the bug survived: the "old" formula in the audit must be
**read out of the code that ran**, not taken from the documentation. The documented two-field form
and the two-literal form the code wrote are different strings, and measuring against the assumed
one reported 41,682 changed keys for the wrong reason.

---

## 6. Timestamps, and the two bugs this schema already survived

**There are two timestamp columns per row and they are different kinds of fact.**

| column | what it is | format | who may use it |
|---|---|---|---|
| `occurred_at` | the **upstream witness** — exactly the text the source stored | *whatever upstream wrote*: `2022-03-07T16:12:13.982000`, `2026-09-27 12:53:00`, `2026-10-25` (bare date), `2026-10-30T04:15:49Z` (funnel, genuinely UTC) | reconciliation against the source, and nothing else |
| `occurred_at_utc` | the **corrected instant** | fixed-width `YYYY-MM-DDTHH:MM:SSZ`, enforced by a CHECK | every ORDER BY, WHERE, bucket, join and delta |

Fixed width on `occurred_at_utc` is what makes the timeline and crossref indexes range scans over
text — plain string comparison *is* chronological comparison. That property only holds on the
`*_utc` columns, and only if both sides of a comparison use the same format.

**Bug 1 — `datetime()` vs `strftime()`.** SQLite's `datetime()` returns `'YYYY-MM-DD HH:MM:SS'`,
space separator, no `Z`. In ASCII `'Z' > ' '`, so a `datetime()`-derived bound against a
`strftime()`d column silently drops rows. An early `v_crossref` did exactly that and the fixture
caught it. Use `strftime('%Y-%m-%dT%H:%M:%SZ', ts, '-3 days')`, or store integers.

**Bug 2 — the invented `Z` (2026-11-03).** The importers used to run raw stamps through a
normaliser that appended `Z`, so `occurred_at` held `2026-11-03T16:20:30Z` for a row whose source
text was `2026-11-03 16:20:30` — a local wall clock wearing a UTC marker, on **45,330 rows**. The
suffix was added for sortability, which stopped being its job the day `occurred_at_utc` became the
sortable column; what it kept doing was making the witness column lie, the one thing that column
exists to avoid. It also made the error *plausible*: filtering the raw column over
`2026-11-03T20:00Z–22:00Z` returned **72 rows** that looked fine while hiding all **32** SMS rows
of that hour, against **104** rows on the corrected column. After the fix the same naive filter
returns **0** — uglier, and honest: the raw column can no longer pass itself off as a comparable
instant. Four different formats now sit in it, one per source family, because that is what the
sources actually contain.

Enforcement is a table CHECK on both `event` and `conflict`: a row labelled `local_naive` may not
carry a raw stamp ending in `Z`. It must sit at the **end** of the table definition — SQLite
rejects a table constraint among the column definitions, and the parse error points at the *next
column name*, which is a fun half-hour.

Consequence for anyone writing an importer: **the raw column is not a value to normalise, it is a
string to copy.** `iso()`-style helpers are for the derived side only.

In Postgres this whole class disappears — `timestamptz` compares as time, not as text — see §3.

## 7. Deferred, on purpose

- **FTS5 full-text search over `body`/`title`.** Intended path for the later `/ask` screen, not
  this commit. An external-content FTS5 table needs the importers to maintain sync triggers *and*
  the rebuild path, which would complicate every importer before there is anything to search. When
  it lands it is an external-content FTS5 index on `event` plus triggers, not a second table of
  derived text. Postgres equivalent: a GIN index on `to_tsvector('simple', title || ' ' || body)`.
- **Embeddings / semantic search.** `zkr.embeddings` upstream is 0 rows for a reason
  ([`docs/20`](../docs/20-architecture.md) non-goals): not until the queue is trusted.
- **`certificate_kind` style per-source refinements** and a `show`/`episode` layer (optional `userShows` model) — not needed for v1.
- **Splitting `raw` into typed columns.** It is an escape hatch; typed columns get added when a
  second consumer needs them, not in anticipation.

---

## 8. Scheduling

### 8.0 What runs now (2026-11-14)

| unit (`deploy/`) | when | does | on failure |
|---|---|---|---|
| `lifeos-email.timer` | hourly at :50 | `import_email_cache.py fetch` — Gmail, read-only, last 2 days, into `email.db` | failed unit; `email.db` untouched; a rebuild more than 2 h after the last good fetch marks the email feed `dead` |
| `lifeos-refresh.timer` | every 15 min at :07 :22 :37 :52 (never 05:30; no `Persistent=`, a missed tick is skipped) | `build.sh`, no brief — `SuccessExitStatus=7` (another build holds the lock: a skipped tick) | failed unit; the served read model keeps serving untouched |
| `lifeos-nightly.timer` | 05:30 local | `build.sh` (waits up to 300 s for a running refresh tick, `LIFEOS_BUILD_LOCK_WAIT`), then `brief.py` (§8.1) | failed unit; the previous read model keeps serving; a failed brief shows on Infra |
| `lifeos-weather.timer` | every 20 min | weather snapshot (§8.2) | failed unit; the last snapshot ages |

The mail fetch is the only step that reaches the network or reads a credential. It pins
its mailbox: `LIFEOS_GMAIL_PROFILE` (default `personal`, set it in `~/.config/lifeos/env`)
is resolved to that Hermes profile's `google_token.json` by `token_for()` in
`import_email_cache.py`. Measured 2026-11-13: only `personal` holds a live grant — `root`,
`finance` and `homelab` answer `invalid_grant` — so the profile is named, never guessed.
A wider one-off fetch is `python3 import_email_cache.py fetch --days 30 [--max-messages N]`
(one `gmail get` subprocess per message, ~0.5 s each; the default ceiling is 200).

**Everything below in §8 up to §8.1 is the 2026-11-03…13 record**, kept for its reasoning:
it describes mail as a step of `build.sh`, which it no longer is.

`import_email.py` is **not scheduled**. Nothing was installed into `~/.hermes/cron/jobs.json`, no
systemd unit, no hook: that file belongs to the user's Hermes and adding a job there is a user
decision, not a repo decision. Until someone schedules it, email rows only appear when a human or
an agent runs the command.

**DECIDED 2026-11-03 (owner): stays manual until the UI exists.** Re-running is free (idempotent:
run 2 inserted 0 / ignored 200), and scheduling something that feeds a screen nobody has looked at
yet is how a silent failure becomes invisible. When the overlay is in front of a person, the
sensible entry is `--days 2` next to `eventlog-ingest.sh` — and the pin matters: **only the
`personal` profile's grant works** (root, `finance` and `homelab` are all `invalid_grant`), so an
unscheduled `--token` pick could fail closed every night. A failure must surface as a failed job,
never as a quiet mail day. (`build.sh` has pinned the profile itself since 2026-11-13 — see the
token bullet below; a direct call like the one in this file still has to pass `--token`.)

The command, bounded exactly as it was first run and verified (last 30 days, 200-message page
ceiling — `google_api.py` exposes no page token, so `--max-messages` is also the most one run can
fetch):

```sh
cd readmodel && python3 import_email.py --days 30 --max-messages 200
# or write somewhere other than readmodel/lifeos.db (build.sh does this):
python3 import_email.py --db .verify_email.db --days 30 --max-messages 200
```

`--db PATH` (added 2026-11-03, matching `import_sms.py` / `import_notifications.py`) points the
importer at any existing file carrying the current schema. The default is unchanged. It exists
because four importers share one SQLite file and a concurrent rebuild-plus-verify is not safe
otherwise: a missing `--db` path fails in ~60 ms, before any Gmail call, naming the path you gave.

Widening it is a deliberate act, with a cost: every message costs one extra `gmail get` subprocess
(~0.5 s each — 200 messages took ~2m15s wall clock). To reach further back, move `--since` **and**
raise `--max-messages` together, and expect it to take proportionally longer; a full year of mail
in one go is tens of minutes and should be run once, unattended, then dropped back to the daily
window. The run prints `! the page was FULL` when the ceiling cut the window short, and
`source_health.rows_visible` / `coverage_start` record what actually landed.

Where an entry would go, if the user wants one — a Hermes cron job (`~/.hermes/cron/jobs.json`,
the same place `eventlog-ingest.sh` lives), running daily a little after the other collectors:

```jsonc
// NOT INSTALLED. Illustrative shape only; the user owns this file.
{ "name": "lifeos-email", "schedule": "0 7 * * *",
  "command": "cd /home/user/Documents/GitHub/lifeos/readmodel && python3 import_email.py --days 30 --max-messages 200" }
```

Three things to know before scheduling it:

- **A daily 30-day window keeps re-fetching the same ~200 messages.** That is harmless (the second
  run inserts 0 and ignores all 200 — the `dedupe_key` does its job) but it is 200 wasted API calls
  a day. If it becomes noisy, narrow the window to `--days 2` once the first backfill is done.
- **A failure must not look like a quiet mail day.** The script exits non-zero and writes nothing on
  a dead token (`3`), an upstream failure (`4`) or a locked schema (`5`); the cron runner must
  surface that, and the Infra screen reads the same `source_health` row that this would have
  refreshed. `visibility='partial'` on the `email` connection is the standing admission: no history
  before the first run, and no Outlook mailbox at all.
- **The token is the fragile part, not the code.** On 2026-11-03 the root, `finance` and `homelab`
  tokens all failed with `invalid_grant` while `personal` worked. Re-measured 2026-11-13 with
  `python3 import_email.py --token <path> --dry-run --db .verify_tokenprobe.db` against each of the
  four `TOKEN_CANDIDATES` (a dry-run fetches one small page and writes nothing anywhere):
  `personal` exits **0** (auth probe ok, 37 labels); `root`, `finance` and `homelab` each exit **3**
  with `RefreshError: invalid_grant: Bad Request`. Nothing has changed. A scheduled job that silently
  relies on the importer's candidate order breaks the day that grant is rotated, so **`build.sh` now
  pins it**: `LIFEOS_GMAIL_PROFILE` (default `personal`) is resolved to
  `~/.hermes/profiles/<profile>/google_token.json` and handed to `--token`, which takes a **path**,
  not a profile name. A profile whose token file is missing stops the build *before* the previous
  `lifeos.db` is removed; a token that exists but is dead stops it at step 4 with the importer's own
  exit code (`3` token · `4` upstream · `5` DB) and one last line naming profile, code and cause.
  A scheduled `build.sh` inherits that pin; a job that calls `import_email.py` directly still has to
  pass `--token` itself.

### 8.1 Brief generation cadence — INSTALLED 2026-11-13 (`lifeos-nightly.timer`, 05:30 local)

**What runs.** A systemd **user** timer from this repo (owner decision D-1: not a Hermes cron
job, nothing under `~/.hermes/`): [`../deploy/lifeos-nightly.timer`](../deploy/lifeos-nightly.timer)
fires [`../deploy/lifeos-nightly.service`](../deploy/lifeos-nightly.service) at 05:30
America/Chicago, `Persistent=true`. The service runs `build.sh`, then `brief.py`, and stops at
the first failure. Its sandbox mounts everything read-only except `readmodel/`, so no upstream
store can be written whatever the code does.

- Install / change: edit the files in `deploy/`, copy both to `~/.config/systemd/user/`,
  `systemctl --user daemon-reload`. Run once by hand: `systemctl --user start
  lifeos-nightly.service`. Read a run: `journalctl --user -u lifeos-nightly -n 80`.
- *Measured 2026-11-14, the first unattended run:* the build took 10 s (05:30:07 → 05:30:17)
  now that mail is copied from `email.db` (§8.0); the brief adds about 5 s per draft. On
  2026-11-13, with Gmail inside the build, build + brief was about 3 minutes. Inside the
  sandbox the notification store opens `mode=ro&immutable=1` (as it does outside); the others
  open plain `mode=ro`.
- A failed build leaves the previous read model serving (§1). A brief the verifier rejects is
  redrafted up to 3 times ([`../docs/17-brief-generation.md`](../docs/17-brief-generation.md)
  §8); if it still fails, a `failed` row and an `ok=0` run row are written, the unit fails, and
  the Infra tab says OUR RUN FAILED with the category. First run: draft 1 rejected
  (`name-not-in-candidates x1`), draft 2 published.

The rest of this section is the 2026-11-09 proposal the unit was built from, kept for its
reasoning (why 05:30, why this order). Where it says "not installed" or shows a Hermes cron
entry, the paragraph above is what is true now.

**Measured 2026-11-09 (re-measure; the numbers drift):**

- `meta.built_at = 2026-11-04T05:23:39Z`; the newest `ingest_run` is `lifeos` at
  `2026-11-04T05:28:47Z`; `readmodel/lifeos.db` mtime is `2026-11-04 15:26`. The API
  (`lifeos-api.service`) is active and serving that build: **the overlay is five days stale.**
- There is no lifeos timer (`systemctl --user list-unit-files | grep lifeos` is
  `lifeos-api.service` only) and no `lifeos`/`brief` job in any
  `~/.hermes/profiles/*/cron/jobs.json`. Nothing schedules a rebuild or a brief.
- In that build, brief id 5 is `published` (brief_date 2026-11-03, 368 words); ids 2 and 4 are
  `failed`. A failed brief is never served and does not advance the delta window.

**The job** — one Hermes `--no-agent` cron entry, daily at 05:30 America/Chicago:

```jsonc
// NOT INSTALLED. Illustrative shape only; the user owns this file.
{ "name": "lifeos-nightly",
  "schedule": "30 5 * * *",
  "command": "cd /home/user/Documents/GitHub/lifeos/readmodel && ./build.sh && python3 brief.py" }
```

**Why that order and that time:**

- Hermes' `Event Log + zkr Ingest` runs `20 */2 * * *` (the last overnight write is 04:20) and
  `SMS Sync Pull` runs every 15 minutes. 05:30 puts the rebuild after the 04:20 eventlog write and
  before a morning reader.
- `build.sh` **must precede** `brief.py`: the brief selects from the rows that were just rebuilt.
  The reverse order is not corrupting — `build.sh` exports and restores `brief` through
  `.lifeos.state.json` — but it spends a model call on data that is about to be replaced.
- `build.sh` reaches Gmail (step 4, ~2 minutes) and validates the schema last; the whole job is a
  few minutes, which is why a `--no-agent` job is the right shape, not an agent turn.
- `lifeos-api` opens one `mode=ro&immutable=1` connection **per request**, so requests after the
  rebuild see the new file. Since 2026-11-13 there is no gap: `build.sh` builds beside the served
  file and swaps it in with one `mv` (§1), so a request during the build is answered from the
  previous build, and a failed build leaves that build serving.

**Failure semantics, and why they surface:**

- `build.sh` is `set -euo pipefail`: a failed importer stops the chain and the job exits non-zero.
- `brief.py` exits 0 published · 1 a row written with `status='failed'` · 2 bad `--date`/`--now` ·
  3 window/read-model unusable (nothing written). Chained with `&&`, exit 1 still reaches the cron
  runner as a failure, which is intended: a failed brief must not look like a quiet night.
- **Open gap** ([`../docs/17-brief-generation.md`](../docs/17-brief-generation.md) §6.3): a failed
  brief is currently visible only as an absence, because no `ingest_run` row is written for it, so
  `/infra` cannot show the breakage. That is a separate change to `brief.py` and needs a `source`
  value that is not a lie — not part of this schedule.

**Two prerequisites before installing:**

1. **Pin the Gmail profile.** — **satisfied 2026-11-13 (W-4).** `build.sh` resolves
   `LIFEOS_GMAIL_PROFILE` (default `personal`) to that profile's `google_token.json` and passes the
   path as `--token`, and a missing token stops the build before the previous DB is removed while a
   dead one stops it at step 4 with the importer's exit code and a one-line reason naming the
   profile. Only the `personal` grant works (re-measured 2026-11-13 — see the token bullet in §8),
   so the job needs nothing in its environment; setting `LIFEOS_GMAIL_PROFILE` there is still the way
   to move it when that grant rotates.
2. **Do not run it during a manual verification.** `build.sh` replaces `readmodel/lifeos.db`
   (atomically since 2026-11-13, but the numbers under a running verification still change);
   agents must use `.verify_*.db`, each of which now has its own state file and lock.

### 8.2 Weather snapshot — INSTALLED 2026-11-11 (`lifeos-weather.timer`)

`weather.py` is the one inbound network source in the project, and unlike the brief it does not
need the read model: it writes its own `readmodel/weather.db`, which `GET /weather` opens
read-only (`docs/16` §1, `api/README.md` D3). So it is scheduled by a **systemd user timer**,
not a Hermes cron job — the unit lives in this repo (`deploy/lifeos-weather.{service,timer}`)
and nothing outside the repo is touched except the installed copy in
`~/.config/systemd/user/`.

```
cp deploy/lifeos-weather.service deploy/lifeos-weather.timer ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now lifeos-weather.timer
```

**Why 20 minutes, why monotonic:**

- open-meteo's `current` block advances on a ~15 min model step, so 20 min never skips a step
  and stays far inside the free tier.
- The API calls a snapshot stale after **3 h** (`WEATHER_STALE_AFTER_SECONDS`), so up to nine
  missed runs still render as a number with an honest `stale snapshot` caption instead of a
  blank card. Staleness is a caption, not an error.
- `OnUnitActiveSec` spaces runs from the end of the last one, so a slow fetch cannot stack
  executions; `Persistent=` is meaningless for a monotonic timer and is deliberately absent.

**Location and failure semantics:**

- `LIFEOS_LAT`/`LIFEOS_LON` come from `EnvironmentFile=-~/.config/lifeos/env` (mode 0600, not
  in the repo). Unset → exit 2, nothing written, `/weather` says `not_reported`. A temperature
  for a place nobody declared would be a fabricated fact.
- A network failure exits non-zero and systemd marks the unit failed
  (`systemctl --user status lifeos-weather`); the last row survives and ages out to `partial`,
  then `unusable_stamp` never appears from age alone.

**Measured 2026-11-11 (re-measure; it drifts):** first timer run at `12:55:11Z` wrote
`2026-11-11T12:45:00Z 8.1 °C overcast`; `/weather` answered `status: ok`,
`fetched_age_seconds: 5`, note `Open-meteo snapshot fetched just now`; the next run was
scheduled 20 min later (`list-timers`).
