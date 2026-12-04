# 22 — Tier-2 Proposal Harness Runbook (`dsh` / Interactive Coding Harnesses)

**Status:** active 2026-11-25 (W-91, ADR 0003 D-14/D-15/D-16).
**Related:** [`decisions/0003-proposal-apply-loop.md`](decisions/0003-proposal-apply-loop.md),
[`50-backlog.md`](50-backlog.md) (W-90, W-91), `readmodel/apply_proposals.py`.

## Purpose

When Jonathan taps **Approve** on a weekly LifeOS proposal that is **too complex or sensitive for
Tier-1 deterministic automation** (`update:`, `plugin:`, `frontier:` / `access`, `caution` or
`secret_named` settings, or custom code/skill edits), `readmodel/apply_proposals.py` waits out the
10-minute undo window and files a **zero-PII card** on the shared Kaneo board (`Projects` / `PRJ`,
`backlog` column) prefixed with `[lifeos]` and tagged `deep-work` (plus `needs-human` when
sensitive).

This runbook defines the exact lifecycle for any capable coding harness (`dsh`, Antigravity, or
Claude Code) executing one of those `PRJ-N` cards.

## Hard Boundaries

1. **Zero PII on Kaneo or in Git (`AGENTS.md` Hard Rules 2–3):** Never copy verbatim friction
   quotes, message bodies, owner notes, or real person names from `readmodel/proposals/*.json` or
   `readmodel/friction.db` into Kaneo comments, commit messages, tests, or docs. Use `proposal_id`,
   `capability_id`, counts, and synthetic `ALICE`/`BOB` fixtures only.
2. **Never edit the live production tree directly (`AGENTS.md` Rule 11):** Always branch an isolated
   `git worktree` off `master`, run every gate inside the worktree, and merge `--ff-only` only
   after all gates are green.
3. **Never write upstream stores (`AGENTS.md` Hard Rule 1):** Open `events.db`, `sms.db`,
   `funnel.db`, `mathurin.db`, and Hermes `state.db` strictly `mode=ro`.
4. **Scoped Hermes edits only (`ADR 0003 D-16`):** Any change under `~/.hermes/profiles/personal/`
   must be backed up first and reloaded strictly via
   `systemctl --user restart hermes-gateway-personal.service` (never `hermes gateway restart`),
   verified `is-active`, and rolled back automatically if unhealthy.
5. **Respect `needs-human`:** If a card carries the `needs-human` label (e.g., `secret_named`,
   `caution`, or `frontier:`/`access`), stop and ask Jonathan for explicit confirmation on the exact
   change or secret/credential boundary before modifying anything outside git.

## Step-by-Step Execution Loop

### 1. Claim the card on Kaneo
- Load the `kaneo-backlog` skill.
- Move `PRJ-N` to `in-progress` (respect WIP cap 1–2) and post a signed claim comment
  (`— dsh`, `— antigravity`, or `— claude-code`).

### 2. Inspect local metadata safely
- Read the `proposal_id` from the card's **Refs** bullet.
- Inspect the matching capability in `readmodel/capabilities.json` (read-only) and the Hermes
  installed tree (`~/.hermes/hermes-agent`, read-only).
- Confirm the proposal's latest answer in `readmodel/proposal_answers.db` (`mode=ro`) is still
  `approve` (if Jonathan tapped Undo after the card was filed, stop, comment on `PRJ-N`, and do
  not apply).

### 3. Branch a clean worktree & implement
- `git worktree add -b prj-<N>-<slug> .verify_wt_prj<N> master`
- Implement the change cleanly following `AGENTS.md` and `docs/16-api-contract.md` (contract first
  for any wire change).
- Add synthetic unit tests and **Rule 10 plants** proving every new guard can fail.
- Update `CHANGELOG.md` and `docs/50-backlog.md` in the same commit.

### 4. Run full verification gates inside the worktree
- Schema: `python3 readmodel/validate_schema.py` → `ALL CHECKS PASSED`
- Readmodel tests: `python3 -m pytest readmodel -q`
- API tests: `python3 -m pytest api/tests -q` (writable-handle pin intact)
- UI baseline (if any `web/` file changed): `python3 web/baseline_probe.py` → `19/19 invariants`
- Full web gate (if any `web/` file changed, **run alone**): `cd web && python3 check_web.py` +
  capture and visually inspect 390×844 screenshots with the image tool.

### 5. Land & deploy
- Commit explicit paths only (`-c user.name=lifeos -c user.email=local@lifeos`, Conventional
  Commits + `PIV:` and `Verified:` trailers).
- Fast-forward to `master` (`git merge --ff-only`), remove the temporary worktree and branch.
- Restart `lifeos-api` if `api/` changed (`systemctl --user restart lifeos-api`); restart
  `hermes-gateway-personal.service` if `~/.hermes/profiles/personal/` changed and verify
  `systemctl --user is-active hermes-gateway-personal.service` + `capabilities.py --check`.

### 6. Hand off for review on Kaneo (`in-review`)
- Move `PRJ-N` to `in-review`.
- Post the mandatory `kaneo-backlog` §5 **"Ready for your review"** signed comment:
  - **What changed for you** (plain-English user value, zero internal jargon, zero PII)
  - **How to verify** (1–3 concrete steps or explicit "No manual test needed")
  - **Technical notes** (commit hash, key files, exact gate counts)
  - Signature (`— dsh` / `— antigravity` / `— claude-code`).
