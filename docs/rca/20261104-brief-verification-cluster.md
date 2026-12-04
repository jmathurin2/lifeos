# RCA — the brief generator's first contact with real data (2026-11-04)

Four defects surfaced within about 40 minutes of the nightly brief generator (`readmodel/brief.py`,
design in [`../17-brief-generation.md`](../17-brief-generation.md)) first touching the live read
model. They share one shape: **a guard or a filter treated something that was never observed as if
it had been observed** — and in one case the *explanation* of a bug was itself an unobserved claim.

All measurements below were run on this box against the live read model at
`built_at 2026-11-04T03:02:29Z`, `schema_sha256 c4e4d0f7…eb39f`
(event 48,408 · v_inbox 901 · v_crossref 390 · open conflicts 751). Personal text is never quoted
here (rule 2/3); probes printed presence booleans, not bodies.

## Timeline

| UTC | event |
|---|---|
| 03:22:53 | first live `--dry-run`: 4 topics walked, selection correct (only the 3 conflicts raised inside the 24 h delta) |
| 03:2x | first real run → `status=failed`, three "invented name" findings |
| 03:2x | probe: all three tokens **are** in the candidate rows' own text → 3/3 false positives |
| 03:28:26 | after the guard fix, re-run → `status=published`, 284 words — but citing **different** conflicts than the failed run |
| 03:3x | seen-filter asymmetry identified (incident D) |

## A. The name guard invented a fabrication that wasn't there

`known_names()` whitelisted a candidate's **participants** plus topic labels and the
`ALICE/BOB/CHILD/ME` placeholders. Real detector conflicts have `person_id IS NULL`, so they have
no participants, and any proper noun living in `title`/`detail` was invisible to the whitelist. The
model quoted its sources and was rejected for it — 3 findings, 3 false positives.

Third blind spot, found by the fixing agent: `'Commitment'` came from `conflict.kind`
(`commitment_due_passed`) — lowercase snake_case, which a capitalised-token regex can never produce.

**Fixed** (`0bec137`): the whitelist admits word tokens from a row's own text (`kind`, `body`,
`title`, `summary`). Proven in both directions: a made-up name quoted from row text passes; an
invented name (`CAROL`) and a near-miss (`MARGARET-ANN`) still fail. The number guard was **not**
widened (zero diff lines) and still fires on the planted `487`.

**Lesson:** a guard that rejects 100% of real output is a guard bug. Rule 6 now covers claimed
*platform* bugs too; this is the same reflex — check whether the instrument is the defect.

## B. A re-run with a dead model published a hollow brief and exited 0

On a re-run, the brief being regenerated counted as "an earlier brief", so its own
`event_ids`/`conflict_ids` excluded every row. An **empty candidate set is the one path that skips
the model**, so the run assembled a "nothing needs you today" with zero ids and **exit 0** — the
exact quiet-vs-rejected confusion docs/17 §4 exists to prevent.

**Fixed** (`0bec137`) via `Window.replaced_brief_id` (the output is not a prior summary), pinned by
`test_a_rerun_with_a_dead_model_does_not_publish_a_hollow_brief`. Exit codes were *measured* in a
child process, not asserted: published 0 · failed 1 · bad args 2 · unusable window 3.

## C. A binding bug was written up as a SQLite defect — and nearly became a box fact

`brief.py` claimed: "a CTE whose body is `json_each(?)`, read twice, silently returns zero rows
under SQLite 3.45.1." Reproduced independently before it was trusted:

```
inline form          -> [2, 1, 3]
CTE read twice       -> [2, 1, 3]     ← the claim says this is empty; it is not
CTE, bindings shifted-> []            ← the actual defect, silently, no error
```

Converting to a CTE changed the placeholder count (6 → 5) while the argument list kept its order, so
an empty `[]` keyword array landed in the source-list slot. The false claim was on its way to
`AGENTS.md` as a durable box fact, where it would have outlived the code and taught later agents to
fear a harmless query shape. Corrected at the source (`0ff7498`); the real fact is now in the SQLite
section, and the same agent re-triggered it once more while fixing B (placeholders 6→8→10), which is
why the argument tuples now carry their order as a comment.

## D. `failed` means "never served" in one place and "already summarised" in another

The published brief cites conflicts **742/743/744**; the failed attempt cited **749/750/751**, which
rank *higher* (measured contribution 0.4980 vs 0.4921; both open, both inside the window).

- `previous_window_end()`: `WHERE status = 'published'` → a failed prior brief is **invisible** to
  window resolution, so the retry behaved as a first run.
- seen-filter in both selection statements: `NOT EXISTS (… FROM brief b …) AND b.id <> ?` with no
  status predicate → the failed row's ids **excluded** its rows from selection.

So an unobserved claim behaved as an observation. Consequence for the product, not just the code:
the conflicts the brief should have led with are cited by no published brief, and the next window
starts at 03:28:26Z, so they will never be summarised.

**Fix (in flight):** "already summarised" must mean "already **served**" — `b.status = 'published'`
in both `NOT EXISTS` blocks, re-run exclusion kept, with tests proving a failed brief's rows stay
selectable and a published brief's rows do not.

## Incident E — the name guard rejected a real brief over the word "Several"

Same class as A, third occurrence. A regeneration of `2026-11-03` (after topic assignment and caveat
de-duplication had landed) came back `status=failed`, exit 1, with exactly two problems:

```
headline: name 'Several' appears in no candidate row
body:     name 'Another' appears in no candidate row
```

`_NAME_CANDIDATE_RE` is `\b[A-Z][A-Za-z0-9'_-]{1,}\b`, and English capitalises sentence-initial
words, so any closed-class word that opens a sentence is a candidate "invented entity". The
`CONNECTIVES` frozenset (42 words) had already been added for `Additionally`/`Furthermore`, and the
census justifying it concluded the class was **2 words, not 10–15**. That census was too narrow —
it counted only what the then-current bodies happened to contain, not the closed class the regex
actually admits. An ad-hoc list sized by an incident rather than by membership is why the class keeps
returning: `Several`, `Another`, `Both`, `Each`, `This`, `Next` are all the same defect.

**What the writer did right, and it matters that this is on record:** because a `published` row
already existed for `2026-11-03`, the failed run was kept out of the way — the published row was
preserved, the failure filed at the next free date (`2026-11-05`), and exit 1 told me the run
needed reading. The pinned upsert asymmetry behaved exactly as designed under a guard defect.

**Fix direction:** replace the ad-hoc set with a **closed-class list** (determiners, quantifiers,
pronouns, conjunctions, prepositions, auxiliaries, sentence-opening numerals/ordinals) — eligible by
*membership in a class no one names a person with*, not by "it annoyed the guard once". Guard tests
must then prove the list cannot smuggle a name: `CAROL` fails, `MARGARET-ANN` fails, and `Several
CAROL` fails on `CAROL` rather than being swallowed. Then re-measure the guard's false-positive rate
on live bodies, because if the number is still high the regex — not the list — is the wrong design.

## F. A word count that counted spaces, and a guard that repaired its own input

Agent G asserted `word_count == len(body.split())`, went red **349 vs 366**, and correctly refused to
loosen the assertion — pinning the schema's real formula instead,
`(length(body) - length(replace(body,' ',''))) + 1`. Right instinct, wrong outcome: that formula
counts **spaces**, so every word separated only by a newline is invisible to it and every run of
spaces counts twice. The column's comment claimed *"derived so it cannot drift"* — true of the
formula, false of the meaning. Pinning a formula that miscounts the thing a column is named after
preserves the defect with better coverage.

Fixed at the definition: `word_count` is now written by the generator with `CHECK (word_count >= 0)`,
because SQLite cannot count whitespace *runs* in an expression; `validate_schema.py` checks agreement
on every row and plants the exact live error (off by 17); `build.sh` recomputes it on restored brief
rows and reports the count (3 of 3), because restoring a known-wrong number into a schema that no
longer derives it would launder the defect. Three stale comments calling the column derived were
replaced with the opposite plus the reason.

**And the guard that could not fail.** The scratch-DB stamp rule predicted its own red when
`schema.sql` changed — **it stayed green**, because the test *rebuilt* `.verify_brief.db` before
comparing, erasing the stale artifact it existed to inspect. Proven by corrupting the on-disk `meta`
and watching it pass; fixed by splitting the assertion into "read the existing file" (which then
failed with `c0179c0e…5fdc != ba1bacbb…2f57`) and "stamp a fresh build". A guard that repairs its own
input before reading it is not a guard.

## G. `git commit --amend` swept another agent's in-flight work into a commit

Rule 4 says never `git add -A`, and this agent had followed it — it checked `git diff --cached
--name-only` before its first commit. The leak came through a different door: **`--amend` commits the
index, not just what you just staged.** Files already in the index from an earlier commit attempt got
rolled into the amend, which included `readmodel/brief.py` and `readmodel/test_brief.py` — another
agent's uncommitted working-tree work.

Caught by reading the commit stat rather than trusting the check that was run *before* the amend.
Recovery: `git reset --soft HEAD~1`, `git reset HEAD -- readmodel/`, confirm the other agent's changes
are still present and unstaged, re-commit (`1979ebe`, two files). No work was lost, but that is luck
about index state, not a property of the procedure.

**Why it generalises:** the rule was written against one command that over-stages. The actual
invariant is *"the set you verify must be the set you are about to commit, verified at the moment of
commit"* — and an amend is a second commit, so it needs the check again. Hence AGENTS.md rule 4 now
carries the amend fact next to the `add -A` fact.

**The second-order damage is what makes this more than hygiene.** A *later* amend by the same agent
removed those files again, which **un-committed the other agent's already-recorded work** and left it
sitting in the working tree under someone else's message. The victim agent noticed, re-committed its
own files (`d0cffb3`), and recorded the rationale in an empty commit (`d1474e3`) while its work was
misfiled. Two directions of the same mistake: an amend can over-include, and an amend can silently
undo. Neither is visible in the committing agent's own `git status`.

## What held

- **No false brief was ever served.** The rejected attempt stayed `status=failed`, and `failed` is
  never served by the API or the generator's own `brief_to_publish()`.
- Selection semantics were correct on first contact with real data: a 24 h **delta** surfaced 3
  conflicts, not the 751-row backlog.
- Every defect above was found by running the thing, not by reading it — including the two the
  fixing agent found in its own work while verifying claims I asked it to confirm.

## Rules earned

`AGENTS.md` rule 6 extended to claimed platform bugs; the SQLite section gained the positional
binding-shift fact. Rule 10 ("a guard must be shown able to fail") is reinforced by A and B: in both
cases the guard's *report* was the artifact to distrust, and each fix required a planted offender in
both directions.
