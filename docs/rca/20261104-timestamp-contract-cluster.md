# RCA — the timestamp-contract cluster (2026-11-03 → 2026-11-04)

One slice, four days, eleven incidents. Written up because the failures were **not** mostly
code bugs — most were properties of the *loop*: where a value was fixed, who was allowed to
touch a file, and which checks actually run where the value leaves the system.

Commits: `8688d21 3b26cda 199a734 e363754 1a5d485 6a08c72 104255f` (plus `api/**`, `web/**`
by the implementing agents).

---

## 1. Symptom → root cause → fix

| # | symptom (what a reader would have seen) | real root cause | fix + guard |
|---|---|---|---|
| I1 | 45,330 rows where `event.occurred_at` read `…T16:20:30Z` for a source that wrote `…16:20:30` — a local wall clock claiming UTC in the column whose whole job is to be the upstream witness | a normaliser (`iso()`) was written when sortability was the goal, then stayed after `occurred_at_utc` took over that job. Obsolete code that still *looked* like normalisation | copy raw verbatim; table CHECK rejects `local_naive` + `Z`; validator negatives |
| I2 | same bug in `conflict.opened_at` | fixed the table I was staring at, not the sibling table with the same field | same CHECK on `conflict` |
| I3 | every `/crossref` row said "5 h before the meeting" for a message that arrived *at* it — `minutes_relative` off by exactly the tz offset on **390/390** rows | the view **joined** on `occurred_at_utc` and **projected** `occurred_at`. Row counts were correct, so nothing looked wrong | view reads `occurred_at_utc` on both sides; docs/16 §4 rule 7; H pins a rendered delta and proves it bites by re-injecting the +300 min shift |
| I4 | `/infra` published `window_end = 2026-11-03T17:47:59.206000` (naive, microsecond) next to other connections' genuine UTC windows | coverage is a **derived aggregate** (MIN/MAX of our rows), but was computed over the raw column. Also: MIN/MAX over mixed-format TEXT is *lexicographic*, so it mis-picks across DST | aggregate reads `occurred_at_utc`; CHECK on `source_health`/`ingest_run`; found by **G's wire-level guard**, not by review |
| I5 | two implementers reconciled `v_inbox` ordering differently; my own doc claimed "497 rows / 5–6 h apart" | one name pattern, **two different clocks**: event instant vs detector instant. Measured: 616/616 linkable conflicts differ, 0 equal, median **77 h**, max 210 h — my number was wrong by ~two orders of magnitude | two-clock paragraph in docs/16 §3 with the measurement; H renders both clocks labelled differently; G asserts the structural fact, not my number |
| I6 | 244 conflicts rendered as overdue by exactly their own age | upstream `conflicts` has **no deadline column**; the importer invented `due_at = opened_at` | NULL; docs/15 §11.4 states the absence explicitly so nobody re-invents it |
| I7 | API 503'd `/inbox` and conflict dismiss for reasons neither implementer could see; a DB one schema revision behind was served as if current | derived artifact carried **no provenance**, so staleness was undetectable and could only be argued about | `meta(schema_sha256, built_at)` stamped by `build.sh`; `/health` reports `current`/`unstamped`/`stale`; verified byte-identical to the current `schema.sql` hash |

## 2. Process incidents — the same slice, about the loop

| # | what happened | cost |
|---|---|---|
| P1 | `git add -A` swept another agent's in-flight `api/**` into my `web/**` commit | had to unstage mid-review |
| P2 | my probe reported `0/737` matches and I concluded **agent C's importer mirror was broken**; the probe compared tz-aware against naive datetimes and mismatched a `Z` | a wasted cycle and a near-false defect filed against correct work |
| P3 | a probe failed three times in a row on mechanics: `sqlite3.Connection` rejects attribute assignment → subclass; lazy connect meant it read nothing; `PRAGMA query_only` performs no I/O so the rollback test proved nothing → had to force `SELECT count(*) FROM sqlite_master` | 3 rounds on one probe |
| P4 | validator fixtures broke three separate times as the schema tightened (`NOT NULL: opened_at_utc` → addressable CHECK → table count) | 3 round-trips; each was *correct*, but fixtures and schema were edited in different steps |
| P5 | table-level `CHECK` placed among column definitions → `sqlite3.OperationalError: near "all_day": syntax error`, then `near "resolved_at"` — the error names the **next** column, not the CHECK | ~30 min, twice |
| P6 | commit failed: repo-local git identity unset (`mathurin@home-server.(none)`) while every prior commit was `lifeos <local@lifeos>` | one retry |
| P7 | I told H to build the conflict→event jump; docs/16 §3 told clients to follow `addressable_by.event_id`; **no route existed** for that fetch. H implemented against a route that wasn't in the binding contract | route added after the fact, by a third agent |
| P8 | fixture server advertised `DELETE /dismiss` (not in the contract); fixture `minutes_relative` values were internally inconsistent with their own timestamps — they **encoded I3's bug** | fixture as oracle became a fixture as lie |
| P9 | two relative-time formatters with different breakpoints: a 210 h gap read `9d ago` on a card, `1.3w` in a crossref | surfaced *only* because the corrected 210 h measurement existed |
| P10 | `edit` failed twice with "file has not been read" on files I had inspected with `sed`/`cat -A` — read-before-edit bookkeeping does not survive compaction, and shell inspection does not count | 2 retries |
| P11 | I queried `lifeos.db` while `build.sh` was still running and inferred "the build failed, email rows missing" | nearly published a half-written DB as canonical numbers |

---

## 3. The recurring shape

Three things repeat, and none of them is "someone wrote a bug":

1. **Fixes landed where the symptom was visible, not where the value was defined.** I1 normalised
   at import for a sortability need that had moved; I3 projected the wrong column while joining the
   right one; I4 aggregated the wrong column into a differently-named table. Each fix would have
   been one line in the right place, and each took the longest route because the *visible* layer was
   the one I looked at. (I1/I3/I4 → 3 incidents)
2. **A name that promises a semantic the data doesn't guarantee.** `occurred_at_utc` used for two
   different clocks (I5), `event_ids` plural holding a scalar, `window_end` holding naive text (I4),
   `due_at` holding a fabrication (I6). Every one of these produced a wrong downstream
   *inference*, not a crash. (≥4 incidents)
3. **Review did not catch any of the time bugs; guards placed where the value *leaves* the system
   caught three of them.** G's assertion that no raw stamp ever appears in a serialised response
   found I4. H's assertion that the rendered text and the row's own instants agree found P8 and
   P9. Reading the diff found none of them. Guard placement is a design decision, and unit tests on
   the producer were the wrong place. (≥3 incidents)

## 4. Candidate rules (promoted where ≥2 incidents)

| rule | incidents | status |
|---|---|---|
| **R1** Fix at the definition layer. When a value is wrong, find the column/expression that produced it; then write a `CHECK` so the wrong value cannot be re-inserted. Never patch it at the consumer. | I1 I3 I4 | **promoted** → `lifeos/AGENTS.md` |
| **R2** One column, one clock, one meaning. If two quantities share a name pattern, both get renamed and the contract says which is which. A NULL is a real answer; a plausible fabrication is a defect. | I4 I5 I6 | **promoted** |
| **R3** A number entering a binding doc is one I ran, with its query and timestamp. Another agent's framing is a hypothesis to measure, not a citation. | I5, and an agent's dedupe claim earlier in the session that measured 0 on live data | **promoted** |
| **R4** Ownership and staging hygiene: never `git add -A`; each agent commits its own paths; exactly one writer per generated artifact (the DB, the contract doc). | P1 P11 | **promoted** |
| **R5** Every derived artifact carries provenance (definition sha + built_at); consumers compare it and say so loudly; after a rebuild the orchestrator gives an explicit GO before agents re-run against it. | I7 P11 | **promoted** |
| **R6** A probe reporting 100% failure is a probe bug until proven otherwise. Write probes to a `.verify_*.py` file, not nested heredocs. | P2 P3 | **promoted** |
| **R7** Tighten a constraint and its fixtures in one change; run the validator immediately. | P4 (+ P5 twice) | **promoted** |
| **R8** Every pointer a contract tells a client to follow must resolve to a route in the same doc; fixture servers advertise only contract routes. | P7 P8 | **promoted** |
| **R9** Fixtures derive displayed values from the same fields the client reads; never hand-write the number a feature will show. Assert on rendered text. | P8 P9 | **promoted** |
| **R10** SQLite grammar: a table constraint goes after all column definitions; the parse error names the *next* column. | P5 ×2 | **promoted** (box fact, one line) |
| **R11** Never read a generated artifact while its build job is running — wait for the job. | P11 | **promoted** |
| R12 | After compaction, `read` the file before `edit`, even if you inspected it with `sed`. Read-before-edit state does not survive compaction. | P10 ×2 | machine convention (`../AGENTS.md`), not project-specific |

## 5. What I would do differently next slice

- Put the **wire-level guard** (nothing raw on the response, no hand-derived numbers in fixtures)
  in the *first* plan for any surface, before the routes exist. It found more than review did.
- Name the clocks before writing the view, not after two agents build against it.
- Stamp provenance in the same commit that creates the artifact, not four commits later.
- Tell the children "stale until I say GO" the moment a shared artifact starts rebuilding.
