# RCA 2026-11-19 — `~/.zkr/mathurin.db` lost with the old host; rebuild plan

## What happened (verified, not assumed)

The zkr evidence→claims store (`~/.zkr/mathurin.db`, ~3 MB, ~2.2k sources / 2.2k evidence / ~91 claims)
lived on the old home-server boot disk. That disk died during the Nov-18 rescue (SATA connector
failed; ddrescue rescued **0 bytes** — log at `/mnt/hdd8tb/rescue-oldhost-2026-11-18/ddrescue.log`,
image file `oldhost-boot-2026-11-18.img` is empty).

Exhaustive re-check (2026-11-19): the store is **not** in any rescue artifact.
- All 12 tarballs under `/mnt/hdd8tb/rescue-oldhost-2026-11-18/` searched for `zkr` → nothing.
- The home-directory grab (`rescue…/home/`) contains only named dirs (dsh-sync.git, engage, konnect,
  sms-sync, piclaw, openmemory-sync, src, emulator-archive) — dot-dirs like `.zkr` were never grabbed.
- `maintenance-backups.tar.gz` = immich/n8n/grafana/hindsight dumps only. No zkr backup ever existed.

**Extraction is final: the bytes are gone.** But per zkr's own principle ("sources/evidence are
authoritative; claims and indexes are rebuildable projections"), the *inputs* all survived:
`~/eventlog/events.db` (rebuilt spine, live), `~/sms-sync/data/sms.db`, `~/notification-funnel/data/funnel.db`.
So this is a **rebuild**, not a recovery.

## What the old chain was (from recovered session logs)

Nightly ingest: `sms.db + calendar + ledger → elog.py → events.db → zkr_export.py → zkr_claims.py`.
The wrapper script's full text survived in rescued dsh session logs at
`/mnt/hdd8tb/rescue-oldhost-2026-11-18/Documents/GitHub/.agents/tmp-sessionscan/raw/*.jsonl`
(grep `ZKR_DIR`). Key facts pinned by that text:

```sh
ZKR_DIR="$HOME/.zkr"
ZKR_DB="$ZKR_DIR/${ZKR_DB_NAME:-mathurin.db}"
export ZKR_DB
if [ -x "$HOME/.cargo/bin/zkr" ] && [ -f "$ZKR_DB" ]; then
  run_stage "zkr:evidence" python3 "$HOME/eventlog/zkr_export.py" \
      --db "$ZKR_DB" --since "$(date -d '7 days ago' +%F)" --limit 2000
  run_stage "zkr:claims" python3 "$HOME/eventlog/zkr_claims.py" \
      --db "$ZKR_DB" --since "$(date -d '45 days ago' +%F)" --limit 2000
else
  FAIL+=("zkr binary or db missing — claims are NOT being updated")
fi
```

- The `zkr` **binary** was a Rust CLI at `~/.cargo/bin/zkr` (crate `zkr` on crates.io/lib.rs:
  "Evidence-backed temporal memory for personal agents", `cargo install zkr`). JSON-in/JSON-out via stdin.
  Neither the binary nor its source is on this box; cargo/rustc are not installed here either.
- `zkr_export.py` (~4 KB) and `zkr_claims.py` (~13 KB) lived in `~/eventlog/` — **also lost** with the disk.
  Their file bodies were never dumped into the session logs (only their invocation), so they must be
  re-written against the zkr CLI contract + events.db schema, not restored verbatim.

## Old store's observed shape (from `lifeos/docs/00-hermes-data-inventory.md` §4)

Tables: `sources` → `evidence` (verbatim quotes) → `claims`, joined by `claim_evidence` with
`confidence_basis_points`; `corrections` tracks superseded claims; `daily_reviews` existed and was empty
(no writer); `embeddings`, `summary_nodes`, `profile_entries`, `evidence_locators` all present at 0 rows.
Counts to sanity-check a rebuild against: ~2,167–2,217 sources (captured over an 8-day window), 91 claims.

## Rebuild recipe (suggested order)

1. **Install the binary.** `cargo` isn't on LXC 110; either `apt install cargo rustc` (Debian 13: rust 1.85)
   then `cargo install zkr`, or check whether a prebuilt release exists on the crate's repo page first.
   Root via PVE host if apt is needed: `ssh root@192.0.2.40 'pct exec 110 -- …'` (docker/apt from the
   mathurin user needs sudo — see AGENTS.md).
2. **Init store** at exactly `~/.zkr/mathurin.db` (the lifeos hard-rules and import_events.py paths assume it).
3. **Re-write the two glue scripts** into `~/eventlog/`:
   - `zkr_export.py`: read events.db (`mode=ro`, WAL gotcha — try ro, fall back to `immutable=1`), project
     rows from a `--since` window into zkr `remember`-style JSON (tenant/person/kind/text/captured_at +
     optional claim), honoring UNIQUE-style idempotency so re-runs don't duplicate sources.
   - `zkr_claims.py`: bounded pass over recent evidence → extract claims via the **local LLM only**
     (`http://192.0.2.41:30000/v1`, bearer `local-model`; AGENTS rule 4).
   Keep the exact CLI contract above (`--db --since --limit`) so any surviving wrapper still works.
4. **Replay.** CORRECTED 2026-11-20 (verified live): events.db on LXC-110 holds only **31 rows, all calendar_event**
   — the ~3.5k spine and sms-sync history were never re-ingested here (elog.py's sms/ledger/conflicts stages are
   unrestored). Backfill therefore waits on that separate gap; zkr is live but calendar-only (31 sources/evidence).
   The 41k-message sms.db itself did survive at ~/sms-sync/data/sms.db for when those stages get rebuilt.
5. **Re-arm the nightly stage** — CORRECTED 2026-11-20: no calendar-ingest cron existed on LXC-110 at all
   (the Hindsight note referred to the old host). DONE by Claude: crontab line `50 4 * * *` chains
   elog.py ingest -> zkr_export.py -> zkr_claims.py, each gated on the previous, logs under ~/logs/.
6. **Verify**: row counts + timestamps in `~/.zkr/mathurin.db` (python3 sqlite3, `mode=ro`), then confirm the
   lifeos readmodel's `zkr:evidence`/`zkr:claims` collectors report fresh `ingest_run` rows again.

## Guardrails for whoever does it

- lifeos `AGENTS.md` rule 1 still applies from the *lifeos side*: lifeos must stay a reader of `~/.zkr`.
  The rebuild writes zkr only via its own scripts/cron, never from the lifeos repo.
- No personal data in the lifeos repo — scripts yes, sample payloads no.
- Local LLMs only for anything touching this data.
- Don't `git add -A` anywhere near these repos.

## Pointers (everything you need)

| what | where |
|---|---|
| Old ingest wrapper script text (invocation contract) | `/mnt/hdd8tb/rescue-oldhost-2026-11-18/Documents/GitHub/.agents/tmp-sessionscan/raw/` — grep `ZKR_DIR` in the `.jsonl` files |
| Store schema + counts | `~/Documents/GitHub/lifeos/docs/00-hermes-data-inventory.md` §4 |
| Collector rows lifeos expects | `~/Documents/GitHub/lifeos/readmodel/import_events.py` (rows `zkr:evidence`, `zkr:claims`) |
| Upstream spine (input data) | `~/eventlog/events.db` (+ `elog.py` header = its contract), `~/sms-sync/data/sms.db`, `~/notification-funnel/data/funnel.db` |
| zkr crate docs (CLI verbs, JSON shape, principles) | https://lib.rs/crates/zkr |
| Disk-death evidence | `/mnt/hdd8tb/rescue-oldhost-2026-11-18/ddrescue.log`, `sdd-partition-table.txt` |
| SQLite WAL gotcha (how to open upstreams read-only) | `~/Documents/GitHub/lifeos/AGENTS.md` "SQLite gotcha" section |

## Outcome (2026-11-20, verified by Homelab against the live box)

Rebuild DONE by Claude Code. Verified facts: zkr v0.5.1 binary at ~/.cargo/bin/zkr (rustup-built; apt rustc too
old); ~/.zkr/mathurin.db live with 31 sources / 31 evidence / 0 claims (calendar-only, per the corrected step 4);
zkr_export.py + zkr_claims.py rewritten under ~/eventlog/ with idempotency tested; crontab entry at 04:50 UTC
chaining ingest -> export -> claims. Two factual errors in this doc (steps 4-5) were caught by Claude and are
corrected inline above — the pre-migration counts must never be quoted as current state again.
