# RCA 2026-11-24 — `zkr_claims.py` status-path leak (W-66) and nightly re-claim loop

**Status:** RCA (W-66 closed 2026-11-24; live script bugs tracked as W-89).
**Related:** [`../50-backlog.md`](../50-backlog.md) W-66, W-89;
[`20261119-zkr-store-lost-migration.md`](20261119-zkr-store-lost-migration.md).

---

## 1. Original symptom (W-66, 2026-11-20)

On `2026-11-20T00:11:40Z`, `~/eventlog/.zkr_claims.status` reported:

```json
{"ok": true, "considered": 1, "proposed": 1, "sent": 1}
```

while `~/.zkr/mathurin.db` (opened `mode=ro`) held **31 `sources`, 31 `evidence`, 31 `memory_commits`,
and 0 rows in `claims` / `claim_evidence`**. Two things were unexplained: why `sent: 1` did not
produce a 32nd commit or a `claims` row, and why `considered` was `1` when `31` evidence rows
existed.

---

## 2. Root cause of the 2026-11-20 contradiction

**`zkr remember` did not drop the claim. `zkr_claims.py` overwrote the production status file
during a scratch-DB smoke test.**

1. `~/eventlog/zkr_claims.py` (mtime `2026-11-20T00:09Z`) accepts `--zkr-db` (so smoke tests pass
   a throwaway DB with `--limit 1`), **but hardcodes the status file path** at line 54 and writes
   it unconditionally at line 218:
   ```python
   STATUS_PATH = HOME / "eventlog" / ".zkr_claims.status"
   ```
2. At `2026-11-20T00:11:40Z` — two minutes after the script was written — a 1-row smoke test
   (`--limit 1` against a scratch DB) persisted 1 claim into the scratch DB and wrote
   `{"ok": true, "considered": 1, "proposed": 1, "sent": 1}` to the **production**
   `~/eventlog/.zkr_claims.status`, leaving `~/.zkr/mathurin.db` untouched at 31/31/0.
3. The first real nightly cron ran at `2026-11-20T04:50Z` (`~/logs/zkr-claims.log` lines 1–8),
   scanned 32 calendar-only rows, and proposed `0` claims. Once W-64 restored the `sms` and
   `ledger` stages later on `2026-11-20`, subsequent nightly runs persisted real claims cleanly.

---

## 3. Re-measured store proof (`2026-11-24T20:25:22Z`, `mode=ro`, counts only)

```python
sqlite3.connect("file:/home/user/.zkr/mathurin.db?mode=ro", uri=True)
```

| table / query | count | notes |
|---|---:|---|
| `sources` | **344** | `258` `eventlog:` + `86` `eventlog-claim:` (`kind='"integration"'`) |
| `evidence` | **344** | 1:1 with `sources` |
| `claims` | **86** | persisted across 3 successful nightly runs |
| `claim_evidence` | **86** | **86/86** point to `eventlog-claim:` evidence; **0/86** to `eventlog:` |
| `memory_commits` | **344** | 1:1 with `sources` |
| `pending_evidence(45d)` (current SQL) | **258** | returns **all 258** `eventlog:` rows |
| `eventlog:` rows with matching `eventlog-claim:<e.id>` | **86** | already claimed, yet still returned by `pending_evidence()` |

Nightly reconciliation (`~/logs/zkr-claims.log` vs `sources` by UTC date, counts only):

| UTC date | `considered` | `proposed` | `sent` | `conflicted` | `failed` | `eventlog-claim:` rows stored |
|---|---:|---:|---:|---:|---:|---:|
| 2026-11-20 | 32 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-21 | 171 | 29 | 29 | 0 | 0 | **29** |
| 2026-11-22 | 181 | 0 | 0 | 0 | 1 (`URLError`) | 0 |
| 2026-11-23 | 209 | 37 | 13 | 23 | 0 | **13** |
| 2026-11-24 | 258 | 84 | 44 | 40 | 0 | **44** |
| **Total** | — | — | **86** | **63** | — | **86** |

`29 + 13 + 44 = 86` matches `claims = 86` and `claim_evidence = 86` exactly.

---

## 4. Three live defects uncovered in `~/eventlog/zkr_claims.py` (→ W-89)

While proving W-66, the read-only audit plus a synthetic scratch-DB probe against `zkr v0.5.1`
(`2026-11-24T20:24Z`) uncovered three real bugs in `~/eventlog/zkr_claims.py`:

1. **Every `eventlog:` row is re-sent to the LLM every night (`zkr_claims.py:202-209`).**
   `pending_evidence()` excludes `e.id IN (SELECT evidence_id FROM claim_evidence)`. Because
   `remember_claim()` calls `zkr remember` with a **new** source/evidence row (`eventlog-claim:<e.id>`),
   `claim_evidence` links only to the new evidence row (86/86) and **never** to the original
   `eventlog:` row (0/86). All 258 `eventlog:` rows stay "unclaimed" for the entire 45-day window
   and are re-judged every night, driving `conflicted` up (`0 → 23 → 40`).
2. **`recorded_at = now` breaks `zkr remember` idempotent replay (`zkr_claims.py:172, 175`).**
   The script docstring promises an identical rerun is a no-op. Probed on a throwaway DB with
   synthetic text (`zkr v0.5.1`): replaying the exact same `ingestion_key`, `text`, and `claim`
   with `recorded_at` advanced by 1 day fails (`rc=1`,
   `{"error":"ingestion_key conflicts with different memory payload"}`). Setting `recorded_at` to
   wall-clock `now` makes every replay conflict.
3. **Hardcoded `STATUS_PATH` + unverified `sent` counter (`zkr_claims.py:54, 182-192, 218`).**
   Scratch-DB runs overwrite production `.zkr_claims.status`, and `remember_claim()` ignores
   `proc.returncode` and never checks `claim_id` or `claims` count delta before/after.

All three are scoped as follow-up item **W-89** (not edited inside W-66, whose `Access:` is
read-only).
