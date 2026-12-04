# 0002 — the ledger stage keys its events by date + normalized text, not by line number

**Status:** accepted 2026-11-19 — W-64's first real ingest ran and the counts below are measured.
Reversible only by the owner wiping `source='ledger'` rows in `events.db` (see Consequences).
**Related:** [`../50-backlog.md`](../50-backlog.md) W-64, D-17;
[`../15-source-field-mapping.md`](../15-source-field-mapping.md) §2.2 (the contract table this
records the decision *behind*); [`../rca/20261119-zkr-store-lost-migration.md`](../rca/20261119-zkr-store-lost-migration.md).

## Context

`~/eventlog/events.db` lost its ledger stage with the 2026-11-18 disk failure. Measured
2026-11-19T22:35 local: the spine holds 32 rows, all `calendar`, and the served read model
(`meta.built_at 2026-11-20T04:22:12Z`) has **0 `ledger` rows and 0 conflicts**, where §7 recorded
ledger ~3.2k and 17 open conflicts on 2026-11-13. The source survived: the vault note
`Agents/Tiddles/People/Family Ledger.md` is 3,452 lines with 225 date headings from 2026-06-14 to
2026-11-20 and 1,120 bullets. So restoring the stage is a re-parse, not a rescue.

The spine enforces `UNIQUE(source, source_ref)` with `INSERT OR IGNORE`, and lifeos derives
`dedupe_key = sha256(source + '|' + source_ref)` (docs/15 §2.2). So `source_ref` **is** the
identity of a ledger item, and the choice of recipe decides whether a re-run adds rows or not.

The old recipe is known: `meta = {ledger_date, line}` — the item's **line number** in the note
(docs/15 §11.1 region). Line numbers move whenever anything above is appended. Measured evidence
of the damage (docs/15 §1.1, 2026-11-03): 2,563 ledger rows — 1,848 `ledger_open_item` + 715
`ledger_entry` — against roughly 800 bullet lines scanned per run. Docs/15 §2.1 also records that
a timestamp-shaped key (`source|occurred_at|actor_id`) collapses 3,563 rows into 935 keys, because
every ledger row is date-only at `00:00:00` with one actor. That key is rejected there, not here.

## Options considered

| option | outcome |
|---|---|
| keep `{ledger_date, line}` | rejected: re-emits **every** item on every append; the inflation is already measured in the old data |
| `occurred_at` + actor | rejected in docs/15 §2.1: 74% of rows collapse |
| content hash `sha256('ledger|' + ledger_date + '|' + normalized-item-text)` | **chosen** |
| stable id minted at first sight, stored in the note | rejected: that writes to the vault, which is Hermes' and read-only to us (hard rule 1) |
| no key — truncate + re-insert the whole `ledger` population each run | rejected: it destroys the append-only character of the spine and any lifeos-side dismissal keyed on the row id |

`normalized-item-text` is exact, and pinned by fixtures before any real ingest: strip the leading
list marker only (`- `, `* `, `- [ ] `, `- [x] `), collapse internal whitespace runs to one space,
trim the ends, no case folding, no punctuation stripping, NFC only. A bullet and a checkbox holding
the same text hash the same, which is intended.

The implemented regex is a deliberate **superset** of that list: it also accepts a `+ ` marker and
an uppercase `[X]` box. Measured on the live note 2026-11-20T05:14Z the marker census is
`- [ ] ` 836, `- [x] ` 102, `- ` 182 — no `+`, no uppercase box — so the superset changes no key
today. It is there so a future `+ ` bullet is read as a bullet rather than silently dropped as
prose, and it is stated here because a superset that is not written down is a drift risk: adding a
marker later re-hashes nothing, removing one would.

## Decision

Key ledger events by **`sha256('ledger|' + ledger_date + '|' + normalized-item-text)`**, keep the
old row shape (`occurred_at` date-only at `00:00:00`, `thread` NULL, `subject_ids` NULL, kinds
`ledger_entry` / `ledger_open_item`) so lifeos's existing handling stays valid, and keep
`meta = {ledger_date, line}` as *descriptive* metadata only — never as identity.

## Consequences

- **Stable across appends and reordering. Not stable across in-place edits.** Editing an item's
  text emits a new row and leaves the old one; deleting an item leaves its row forever, because
  `INSERT OR IGNORE` never deletes. This is stated rather than hidden — the review of this plan
  caught an earlier draft claiming otherwise. A per-run inserted-row count is printed so the
  drift is visible, and correcting a wrong recipe is the owner wiping `source='ledger'` rows,
  which an executor must never do (hard rule 1).
- Duplicate-looking rows for edited items are **accepted**. The alternative measured here was
  worse on every axis.
- Idempotency becomes testable: a second consecutive ingest must insert 0 rows. Under the old
  recipe that test could never pass.
- **Reversibility has a cliff.** While `events.db` holds no ledger rows, the recipe is free to
  change. After a few weeks of nightly runs, changing it again means wiping the population and
  losing any lifeos dismissal keyed to those rows. Hence the ADR.
- Not a lifeos schema change and not an API change: `import_events.py` reads all of `events`
  already, so the rows arrive through the 15-min timer. The two collector notes in
  `import_events.py:220-233` that assert "953 rows" / "2,563 rows" go stale and must be re-measured
  in the same change (rule 3).
- **Measured on the first run, 2026-11-20T05:18Z** (`elog.py ingest`, `events.db` opened `mode=ro`):
  1,115 dated bullets scanned → **1,095** distinct refs stored, 5 bullets skipped as undated,
  20 duplicate `(ledger_date, normalized-text)` pairs collapsed by the recipe. Kinds:
  **816 `ledger_open_item` + 279 `ledger_entry`** across 101 days, `2026-06-14` … `2026-11-20`.
  A second consecutive run inserted **0** rows, so the idempotency clause passes — which the old
  line-number recipe could never have done.
- **Every guard around this recipe is shown able to fail, not trusted.**
  `python3 ~/eventlog/.verify_w64_mutants.py` mutates the installed stage four ways — coerce
  `unknown` into a known direction, key the ledger by its **line number** (the recipe rejected
  here), "normalize" by casefolding and stripping punctuation, guard the sms timestamp after the
  slice — and the suite must refuse each: **4/4 caught**, 2026-11-20T05:31Z
  (`.agents/piv/elog-stage-restore/w64-mutants.log`). A mutation whose patch does not apply aborts
  the run, so a no-op cannot fake a pass.
- **The in-place-edit limit is demonstrated, not assumed.** The fixture suite plants an appended
  day (1 row, no orphan) and an in-place edit of an existing bullet (1 new row, 1 orphan reported),
  and asserts both. Run it with `python3 ~/eventlog/.verify_stages.py ~/eventlog/elog.py`. The live
  number is `orphan_rows=`, printed on the ingest line every run — **0** measured 05:31Z, which is
  what a store whose recipe has not drifted since it was created looks like.
- **The ledger actor is `tiddles`, reconstructed rather than invented.** The old spine's ledger
  rows all carried one 7-character `actor_id` with no `persons` row, whose `sha256(...)[:8]` the
  read model pins as `LEDGER_ACTOR_SHA = "471614e5"` (`readmodel/import_events.py:130`);
  `sha256("tiddles")[:8]` is that value, and the note lives under `Agents/Tiddles/People/`, the
  household agent that writes it. The read model maps it to its own sentinel
  (`LEDGER_ORPHAN_PERSON_ID = -1`), never to a human. A NULL here is not neutral: the events
  importer hashes every distinct actor and raised `TypeError` on a NULL one (measured on the first
  1,095-row run, which would have failed `build.sh` step 1 and the refresh timer), so "unknown"
  must be an explicit value in this column, not an absence.
