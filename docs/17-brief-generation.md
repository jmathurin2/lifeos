# 17 — Nightly brief: how it is generated, and what it is forbidden to invent

**Status:** Current reference — implemented (`readmodel/brief.py`, 5 canonical pillar topics per W-96); served under Records → Brief while Hermes debriefs lead Today (ADR 0001).

This is the last piece of the opening screen. Everything before it was plumbing for it.

## 1. The one decision that decides everything else

**Selection is deterministic. Generation is prose over a fixed candidate set.**

A SQL pass picks the rows; the local model is never allowed to decide *what happened* — it only
orders and phrases rows it was handed. This is not a style preference. A brief that can reach
beyond its inputs is a paraphrase of data nobody believes, and the schema already says so in the
comment above `brief.event_ids` ("a brief you cannot trace is a decorative paraphrase").

So the pipeline is:

```
brief_topic rows (enabled, ordered by position)
   → candidate rows per topic  (SQL: sources ∩ keywords ∩ window, ranked by attention_score)
   → max_items per topic, weight = share of the word budget
   → prompt: candidate rows only, each tagged with its event.id / conflict.id
   → model writes headline + one section per topic
   → VERIFY  (below)
   → status = 'published'  … or 'failed', never 'published-but-unverified'
```

`GET /brief/latest` serves **`status = 'published'` only**. A draft or failed row is never rendered.

## 2. The window is a delta, not the backlog

Measured at build `2026-11-04T01:54:58Z`: **897** queue rows, of which **744** are open conflicts.
A brief that opens "you have 744 open conflicts" is not a brief, it is a guilt counter, and it is
the fastest way to stop the user opening the app — the prior-art doc is explicit that a daily brief
is read once and a queue is what gets revisited (docs/20 §2).

So each brief covers **[previous brief's window_end_utc, this run's now]**, and rows already
summarised are excluded. First run looks back 24 h, no further, and says so.

**Schema, added 2026-11-04** (it was a gap before — `brief` had `brief_date` and `generated_at`
only, so "which rows did this brief cover" was answerable only by re-running the query and hoping
the data hadn't moved):

```sql
window_start_utc TEXT   CHECK (window_start_utc IS NULL OR window_start_utc GLOB '<utc>'),
window_end_utc   TEXT   NOT NULL CHECK (window_end_utc GLOB '<utc>'),
CHECK (window_start_utc IS NULL OR window_end_utc > window_start_utc)
```

`validate_schema.py` grew two fixtures (a normal window; a first run with `NULL window_start`) and
two negatives (a naive `window_end_utc`; a window that ends before it starts). Ordering is compared
as text, which is only sound because the format is fixed-width — one more reason the CHECK is not
decoration.

## 3. Clock rules, applied to the new path

Everything learned in the timestamp cluster applies here and none of it is optional:

- The window predicate filters and ranks on **`occurred_at_utc`**, never `occurred_at` (§4.1). A
  space-separated or naive bound returns 0 rows or the wrong 72; the window proof in the README
  (72 plausible rows hiding all 32 SMS vs 104 corrected) is the cautionary tale.
- `brief_date` is a **local** calendar day (`America/Chicago`), because that is what "today" means
  to a human, and it is *not* a UTC date. Convert with `ZoneInfo`, never by truncating a UTC string.
  This is the one place in the system where a local date is correct, and it needs a comment saying
  so before someone "fixes" it.
- `generated_at`, `created_at`, `window_end_utc` are our clock → canonical UTC, and `generated_at`
  is already on the §4(9) allowlist as our-own-write.
- Conflict items are dated by the **detector's** clock (`opened_at_utc`), not the event's — measured
  616/616 differ, median 77 h. A brief sentence like "the Smith thread went quiet 3 days ago" uses
  the detector clock and must be phrased as *when we noticed*, not *when it happened*. Mixing those
  two in one paragraph is the two-clock defect wearing a cardigan.
- **Consequence, measured 2026-11-04:** in a daily delta the two clocks are further apart than the
  window itself. All five rendered conflicts that carry an `event_id` (744/743/747/746/742 on the
  pinned `2026-11-03` run) link to events sitting **outside** the 24 h window — each one looked up
  by id and checked against the bounds, not inferred. So a brief cannot currently render a conflict
  next to its own event, which is why "does a conflict duplicate its event?" has no answer yet: the
  answer is 0 by arithmetic, not by design. It becomes realisable when a brief spans longer than the
  detector's lag, and the count should be re-measured then rather than a fix being built for a case
  that cannot occur.

## 4. Verification before publish (this is the guard, and it decides `status`)

Run against the generated text, in the same process that generated it:

1. **Traceability.** `event_ids` and `conflict_ids` are non-empty and every id belongs to the
   candidate set the prompt was built from. An id outside the set = the model reached for something
   it wasn't given.
2. **No invented quantities.** Every digit-string, name, and relative-amount in `headline`/`body`
   must occur in a candidate row (or be a count derived from that set). A number that appears in no
   candidate row ⇒ `status='failed'`, not a warning. A row's words are tokenised keeping
   apostrophes, and each token is also admitted with edge apostrophes and a possessive `'s`
   removed, so a row's `'Name'` or `Name's` lets the prose say `Name` (W-37, 2026-11-14).
3. **Coverage honesty.** If a topic's candidates came from a `visibility='partial'` connection —
   calendar is, its collector only keeps `--back 2 --fwd 14` and history is not backfillable — the
   section must carry the hole, in the brief's own words. Silence about a hole is how an overlay
   becomes a confident liar.
4. **Empty is a real answer.** A day with no signal publishes "nothing needs you today" (plus the
   coverage caveats), not filler. Fabricating interest is the same defect class as inventing a
   `due_at`, which we deleted from 244 conflict rows this week.
5. `word_count` is a STORED generated column, so it cannot drift; nothing needs to verify it.

A `failed` brief stays in the table for debugging with its ids, is never served, and shows in
`/infra` as a failed run — the brief generator is a *connection* in the trust sense and should get
an `ingest_run` row (source `eventlog` is wrong for it; it needs its own label or a dedicated
status row — open question §6).

## 5. Model and cost

Local only (AGENTS rule 4 — nothing personal leaves the box; no cloud API in this repo, ever).

- vLLM SuperNode `http://192.0.2.41:30000/v1`, **requires `Authorization: Bearer vllm`** — a 401
  here looks exactly like "the AI is broken" and has already fooled this box once
  (`../../AGENTS.md`). Model id `local-model`, reported **loaded**, context **262 144** as measured
  at 2026-11-04T03:04Z from `/v1/models` → `data[0].meta.n_ctx` (the box notes tell you to read
  `max_model_len`; this endpoint answers with `meta.n_ctx` instead, so check which one is present
  rather than assuming). The earlier "160 k" in this file was a remembered figure, not a measurement
  — which is the failure mode AGENTS rule 3 exists for, caught inside an hour of writing the rule.
  Vision modality is advertised; the brief generator does not use it.
- Thinking on/off is `chat_template_kwargs: {enable_thinking: bool}` for this endpoint —
  `reasoning_effort` is not a valid parameter on it.
- The candidate set is small (4 topics × ≤3 items = ≤12 rows), so this is a few hundred tokens of
  input. The expensive thing is not inference, it is *trust*, which is why §4 exists.
- **Audio stays deferred.** `audio_path`/`audio_seconds` exist; `~/.hermes/scripts/chatterbox_tts.py`
  exists and `VibeVoice` is the expressive option (docs/20 §"audio"). Ship the text brief first —
  audio that reads out an unverified sentence is a faster way to lose trust than text is.

## 6. Decisions taken (2026-11-04, by Jonathan)

1. **Manual first, cron later.** `python3 readmodel/brief.py --date YYYY-MM-DD` until the output has
   been read and trusted on real days; then a one-line Hermes `--no-agent` cron install, proposed
   for approval rather than done unilaterally — Hermes' config is not this repo's to edit, and this
   matches how the email importer was kept manual. The concrete proposal (command, 05:30 ordering
   against Hermes' collectors, failure codes, open gap) is in
   [`../readmodel/README.md` §8.1](../readmodel/README.md); it is not installed.
2. **`POST /listen` is contract + API first, client after.** It is now specified in
   `docs/16` §3 with its rules (a render is not a listen; validate, never clamp; no learning yet).
   The front-end sends nothing until that route exists and is tested. `listen_history` stays empty
   until then, which is the honest state, not a missing feature.
3. **Does a brief get an `ingest_run` row?** Still open. `/infra` is the only place a user learns a
   generator broke; without a row there, a `failed` brief is visible only as an absence. Leaning
   yes, with `source` needing a value that isn't a lie — `eventlog` would be wrong for it.
4. **Topics select by the detector's own vocabulary, not by keyword phrasing** (`brief_topic.kinds`,
   primary; `keywords` demoted to a secondary route). Chosen on measurement, over the live 24 h
   window: `waiting` was source-eligible for 61 conflicts and its keywords let through 36, the
   casualties including every `silent_1to1_channel` — someone went quiet on you, one of the highest-signal proactive
   alerts in the system — because none of `reply`/`commitment`/`overdue` appears in it.
   Measured after: `waiting` 33 → 57 visible, `today` 33 → 56. One corollary worth keeping visible:
   a topic's `sources` is where it may **read**, not what it is about. `infra` was restricted to
   `source='infra'` and could therefore never report a stale collector, because a `stale_source`
   conflict's `source` names *the collector that went stale* (the subject), so `infra` reads every
   source and is scoped by `kinds` alone — 0 candidates → 2 in the pinned 2026-11-03 window.
5. **One item, one topic per brief.** Once selection used vocabulary, `waiting` and `today` both
   surfaced conflicts 749/750/751 and one brief said the same thing twice. Assignment is global and
   happens **before** the per-topic `max_items` cut, winner = highest `weight`, then lowest
   `position`, then `slug` — the final tiebreak exists so the output is reproducible, not because it
   looks nice. **The claim is bounded by the winner's `max_items`:** a strong topic takes only its
   best N, and the rows it was eligible for but did not take flow **down** to weaker topics instead
   of vanishing (measured in-suite: `alpha` eligible 5, took 1 → `beta` assigned 4). The other
   reading — the strongest topic sequesters everything it could see — was rejected: it starves lower
   topics for no user-visible gain, and it makes `max_items` a hoarding limit rather than a display
   limit. A weaker topic coming back short or empty is allowed; the partial-visibility rule
   covers it and the section may not invent filler to look full.
6. **`2026-11-03` was superseded rather than appended** (re-run of the same `brief_date`, so the   writer replaces its own defective output in place): live id 3, 340 words, citing `event 45355` +
   conflicts 749/750/751 — the correctly-ranked rows, where the earlier attempt had cited
   742/743/744. The `failed` row for `2026-11-04` is deliberately kept as evidence and is asserted
   unserved.
7. **Coverage admissions appear exactly once per brief.** `claim_caveats()` walks topics in
   `position` order; the first section that has a caveat claims it and renders it in place, and the
   body-wide tail lists only distinct caveats no section claimed. Deduplication is by the line's
   **literal text** — two sources whose holes look alike stay two admissions, because a merged
   caveat that loses *which* source is stale is a lie, and coverage honesty outranks brevity.
   Measured on live data: our own boilerplate went from **709 words across 16 rendered lines to 193
   words across 4 lines** (0 duplicates, 0 dropped), i.e. caveats had become the largest single
   consumer of a brief's words — 709 of 851 — which is how this became a layout question rather than
   a wording one.
8. **No protection against the "infra goes quiet" asymmetry, because it does not occur.** Under the
   exactly-once rule, a topic reading every source could in principle have every hole claimed by an
   earlier section, leaving the homelab section with nothing to admit while being the section a
   reader trusts for homelab health. Measured on current seeds: `waiting` claims 1, `today` 1,
   `household` 0, `infra` **2** — `waiting` reads only sms and `today` only calendar, so `infra` owns
   the notification and email holes outright. The proposed safeguards (claim holes for sources only
   that topic reads; a floor forcing at least one admission for a topic reading many partial
   sources) were **rejected as speculative**: a floor in particular manufactures an admission for
   optics, which is the failure mode this whole section exists to avoid. Re-measure the claim
   distribution if topic seeds change, rather than trusting this finding to survive them.
9. **The stored body is prose, not a wire format.** Audited on the live published row before the
   change: `NOTHING_NEEDS_YOU_TODAY` ×1, `[event:N]`/`[conflict:N]` traceability tags ×8, `CAVEAT:`
   ×4, `_Coverage:_` ×1. The emptiness token became a sentence — *"Nothing in this section needs you
   today."* — because the body is the artifact of record, read by the API, over SQL, and by whatever
   is written later, and an artifact that needs a decoder to be read aloud is wrong. The tags are
   stripped before the body is stored, and that is safe **only** because `parse_model_output`
   extracts the ids before the composer runs; strip in the other order and traceability dies
   silently, so a test asserts the ids survive the strip. `CAVEAT:` and `_Coverage:_` are **kept
   deliberately**: they are labels a reader can parse, and the exactly-once and coverage-honesty
   guards locate admissions by that prefix — re-identifying an admission by shape is how a
   `source_health` caveat containing a colon gets misread as a boundary. Snake_case tokens in the
   body (`import_sms`, `source_health`, `decided_at`) are **data**, verbatim from `source_health`
   caveat text, and must stay verbatim.

## 8. Redrafting (2026-11-13)

The first run on a fresh build was rejected for one token: a sentence that began with the
plural of one of our own source names, which the name guard read as an entity no row mentions.
That is the family §4's guard has failed on before, and the standing rule holds — the allowlist
does not grow to cover nouns. So nothing in the verifier changed. Instead `brief.py` gives the
model up to **3 drafts** (`--attempts`, default 3): a rejected draft's problem lines are appended
to the prompt under a `REDRAFT` note, the model writes the whole brief again, and the new draft
goes through the **same** checks. Only a draft that passes all of them is published; nothing is
saved for a rejected draft, and a run that exhausts its drafts is recorded exactly as before
(`failed` row, `ok=0` run row with the categories).

- Only problems the prose can fix are redrafted (`REDRAFTABLE_CATEGORIES`). An unreachable
  model, a bad window stamp or a guard that walked nothing fail on the first attempt.
- The journal line for a rejected draft carries categories only; the problem text — which
  quotes the model's own tokens — goes back to the local model and nowhere durable.
- Tests: `test_a_rejected_draft_is_redrafted_and_only_the_clean_one_is_published`,
  `test_redrafting_stops_at_the_limit_and_the_run_still_fails`,
  `test_an_unreachable_model_is_not_redrafted`.

## 9. A same-day re-run rewrites the day (2026-11-13)

`save_brief` replaces the row for a `brief_date`, so a later run on the same local day must
cover what the replaced row covered. `resolve_window` therefore measures the delta from the
last published brief of an **earlier** `brief_date`; today's own row is the output being
replaced and its ids are not excluded. (It used to start at today's previous run's end: three
hand-started runs on 2026-11-13 ended with a 7-minute window and an empty brief published over
a full one.) `test_a_later_rerun_on_the_same_day_covers_the_whole_day_again` pins it. Two older
fixtures had labelled a brief generated at 23:00 local on 11-03 as `brief_date` 11-04 — the
run's own day — and were corrected.

## 7. Order of work

1. ~~`window_start_utc`/`window_end_utc` on `brief`~~ — **done 2026-11-04**, with fixtures and
   negatives in the same change (rule 7).
2. `readmodel/brief.py`: selection SQL → prompt → local call → verify → publish. Deterministic
   selection gets its own test with fixture rows; the model call gets a stub in tests (a test suite
   must not depend on a GPU being up).
3. `GET /brief/latest` fills in against a published row; `/brief/<date>` for history.
4. Then, and only then, `POST /listen`.
5. Audio: separate slice, still deferred.
