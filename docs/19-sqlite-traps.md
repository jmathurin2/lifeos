# 19 — SQLite traps on this box

**Status:** Binding — SQLite traps moved out of AGENTS.md for byte budget; read before opening any store or writing a selector.

Moved out of [`AGENTS.md`](../AGENTS.md) on 2026-11-20 for the instruction byte budget
(`~/.dsh/process/README.md` §2: ≤150 lines / ≤12 KB, shared with the global instructions).
Nothing was dropped, and all of it is still binding.

What stayed in `AGENTS.md` is the one rule whose cost is irreversible — **open the upstream stores
`mode=ro` and never fall back to a writable handle**. Everything here fails *loudly* when you miss
it (a refused open, a parse error, a 100%-failure guard), so a pointer is enough: you will see the
error and arrive here. That is the tiering rule for this repo's instruction files — inline what
causes silent damage, link what announces itself.

Each trap is measured on this box. Do not re-derive them, and do not "fix" one from reasoning — if
one looks wrong, reproduce it first (`AGENTS.md` earned rule 6).

## Opening a store

**There is no `sqlite3` CLI on this box.** Use Python:

```python
sqlite3.connect(f'file:{path}?mode=ro', uri=True)
```

- `~/.hermes/state.db` and `~/notification-funnel/data/funnel.db` **fail** with plain `mode=ro`: the
  open wants to write a WAL sidecar. Use `?mode=ro&immutable=1`, which is safe for a snapshot read
  and ignores the WAL. Hermes' per-profile `~/.hermes/profiles/*/state.db` open fine with `mode=ro`.
- **`~/eventlog/events.db` is conditional, not exempt** (observed 2026-11-03). It is WAL-mode, and
  SQLite tries to *create* `-shm`/`-wal` even for a read-only open. When its sidecars have just been
  checkpointed away — which happens whenever Hermes' own ingest runs — a plain `mode=ro` open fails
  with `unable to open database file` on a perfectly readable file.

  The correct pattern is: **try `mode=ro` first, fall back to `?mode=ro&immutable=1`, and report
  which one you used.** Never fall back to a writable handle. Know the cost: `immutable=1` cannot
  see uncheckpointed WAL frames, so a count taken that way can lag the newest transactions.

## A table-level `CHECK` goes after all column definitions

Placed among the columns, the parse error names the **next column**, not the constraint — so
`near "all_day": syntax error` can point three lines below the actual mistake. Observed while
tightening `readmodel/schema.sql`.

Related: tighten a `CHECK` and its fixtures in one change, then run
`python3 readmodel/validate_schema.py` immediately. It is the schema's own test suite and it fails
on the first run by design (`AGENTS.md` earned rule 7).

## `LIKE` has no character classes

SQLite's `LIKE` understands only `%` and `_`. A format check written as

```sql
x LIKE '[0-9][0-9][0-9][0-9]-…'
```

compares those brackets **literally** and therefore fails on **every** row — which reads exactly
like a data defect rather than a guard defect. Use `GLOB` for the timestamp patterns this schema
enforces.

Observed 2026-11-04: a brand-new view guard reported 100% failure and the guard was the bug. This is
the incident behind earned rule 6 ("a probe that reports 100% failure is a probe bug until proven
otherwise") and rule 10 ("a guard must be shown able to fail before it is trusted").

## A `?` inside an SQL comment is still a bind marker

SQLite parses it as a parameter, so any audit that counts `sql.count("?")` against an argument tuple
is silently off by one. Found 2026-11-04 in `readmodel/brief.py`: a comment's question mark made the
event selector look like it had eight placeholders when it had seven.

Keep placeholder marks out of SQL comments, and derive the argument list from **one function used by
both the code and its tests**, so a stale hand-copied tuple cannot exist.

## Positional `?` bindings shift silently when you restructure a query

Adding or removing a placeholder — a CTE, a subquery, an extra predicate — changes the *count*, and
an argument list that keeps its old order binds the wrong values **with no error**.

Reproduced 2026-11-04 on this box: the brief selector bound an empty `[]` keyword array into the
source-list slot and returned an **empty result set that looked like a quiet day**.

Combined with the comment trap above, that is how a binding bug hides: the placeholder count *looks*
wrong for a reason you can talk yourself out of.

So:

- Count your bindings after any rewrite, or use named `:parameters`.
- Where an empty result would be indistinguishable from "nothing happened", assert **non-emptiness**
  in a test whose fixtures guarantee rows.

Full incident set: [`rca/20261104-brief-verification-cluster.md`](rca/20261104-brief-verification-cluster.md).
