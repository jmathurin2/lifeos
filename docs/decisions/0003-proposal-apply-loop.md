# 0003 — Approved weekly proposals apply via a deterministic Tier-1 applier and a Kaneo-queued Tier-2 harness

**Status:** accepted 2026-11-24 (owner decisions D-14, D-15, D-16 in session).
**Related:** [`../50-backlog.md`](../50-backlog.md) §0 G7, §5 D-14/D-15/D-16, W-62, W-63, W-77, W-90, W-91;
[`0001-replace-hermes-by-strangling-it.md`](0001-replace-hermes-by-strangling-it.md).

## Context

Milestone **MG** (W-58 → W-63) delivers the sensing, capability-matching, and one-tap approval half
of goal property **G7** (*self-improving*). On `2026-11-23`, the first live run (`2026-W48`)
produced 3 proposals (0 dropped across 12 guards), all 3 approved by the owner in the app:

- `setting:compression.prepare_ahead` (boolean leaf in `config.yaml`)
- `setting:cron.require_restart_safe_scope` (boolean leaf in `config.yaml`)
- `skill:humanizer` (bundled skill under `~/.hermes/hermes-agent/skills/creative/humanizer/`)

All 3 were applied manually in W-77, proving two things:

1. **Most routine approvals need no LLM at all.** Flipping a verified boolean leaf in
   `config.yaml` or copying a bundled skill directory is deterministic, atomic, and mechanically
   reversible — running a model to edit YAML introduces hallucination risk for zero gain.
2. **Complex approvals (`update:`, `plugin:`, `frontier:`/`access`, `caution`/`secret_named`
   settings, or custom code/skill changes) need a strong coding harness and visibility.** Running a
   weak local model blindly over arbitrary repo/infra edits risks silent breakage; routing them
   through the shared **Kaneo** board (`Projects` / `PRJ`) makes every pending change visible and
   lets a capable harness (local `dsh` when model/harness quality clears the bar, or an
   owner-started coding session) execute it under full worktree + gate discipline.

## Decisions (2026-11-24)

- **D-14 (Execution engine — two-tier):**
  1. **Tier 1 (Deterministic Python applier, zero LLM — W-90):** Executes safe, mechanically
     reversible approvals (`setting:` boolean leaves excluding `caution` and `secret_named`;
     bundled `skill:` installs from `~/.hermes/hermes-agent/{skills,optional-skills}/`) directly
     on the box after a 10-minute undo window.
  2. **Tier 2 (Kaneo-queued harness handoff — W-91):** Routes every approved proposal outside
     Tier 1 (`update:`, `plugin:`, `frontier:`/`access`, `caution`/`secret_named` settings, or
     anything touching code/jobs/spend) into a **zero-PII card on Kaneo** (`Projects` / `PRJ`,
     `backlog` column) so a sufficiently capable harness (`dsh` or interactive coding harness)
     executes it with worktrees, tests, and Rule 10 plants, moving the card to `in-review`.
- **D-15 (Auto-apply without a tap):** **No for v1.** Every change waits for an explicit
  **Approve** tap in LifeOS (plus the 10-minute undo window before Tier-1 execution). Auto-apply for
  tiny reversible settings may be revisited only after v1 earns trust over real weeks.
- **D-16 (Writes under `~/.hermes/profiles/personal/`):** **Yes, strictly scoped per approved
  proposal** (the third narrow exception to ADR 0001's no-Hermes-edits rule, after W-47 and W-57):
  - Tier 1 may write **only** `~/.hermes/profiles/personal/config.yaml` (verified boolean leaves
    present in `DEFAULT_CONFIG`, never `secret_named`, never `caution`) and
    `~/.hermes/profiles/personal/skills/<name>/` (symlink-confined copy from the installed tree,
    refusing overwrite of an existing directory).
  - Tier 1 **never** opens or writes `.env`, `cron/jobs.json`, `SOUL.md`, `state.db`, or any other
    profile.
  - Every Tier-1 apply takes a timestamped backup before writing, reloads strictly via
    `systemctl --user restart hermes-gateway-personal.service` (never `hermes gateway restart`),
    verifies `is-active` + `capabilities.py` flips the target to `in_use`, and **automatically
    rolls back** to the backup and restarts the gateway on any failure.

## Safety, Privacy, and Ledger Contract

1. **Append-only apply ledger (`readmodel/proposal_applies.db`, gitignored):** Records every
   transition (`queued` → `applying` → `applied` | `rolled_back` | `failed` | `queued_kaneo`) with
   `proposal_id`, `answer_row_id`, `tier`, `backup_path`, `kaneo_ticket`, `result_code`, and
   UTC timestamps. Never opens `lifeos.db` writable. The FastAPI app reads `proposal_applies.db`
   **read-only** (`mode=ro`) to project `apply_status` on `GET /proposals` — the API itself never
   applies changes (keeping the writable-handle pin unchanged).
2. **Undo window & 1-tap rollback:** Matches W-54's 10-minute settle window. Clearing an approval
   (`state: "open"`) within 10 minutes prevents execution; clearing an already-applied Tier-1
   proposal triggers a deterministic rollback from its recorded backup and restores the previous
   `config.yaml` / removes the installed skill directory.
3. **Zero PII on Kaneo (Hard Rules 2–4):** Tier-2 Kaneo cards carry only `proposal_id`,
   capability `id` / `how` / `touches`, friction kind + aggregate counts, and the file-path
   references — **never** verbatim personal quotes, message text, or names from `friction.db` or
   `proposals/<week>.json`.
4. **Honest UI states (G5):** `GET /proposals` replaces the static `"not applied: not built yet"`
   string with each proposal's measured state:
   - Tier-1 approved, `< 10 min`: `"Approved — applying in ~N min (tap Undo to cancel)"`
   - Tier-1 applied: `"Applied on <date> · verified active (tap Undo to roll back)"`
   - Tier-1 failed / rolled back: `"Apply failed — rolled back cleanly (<reason>)"`
   - Tier-2 queued: `"Queued on Kaneo (<PRJ-N>) for harness execution"`

## Consequences

- `docs/50-backlog.md` §5 closes D-14, D-15, and D-16 and adds **W-90** (Tier-1 deterministic
  applier + UI status) and **W-91** (Tier-2 Kaneo bridge + harness handoff).
- `deploy/lifeos-apply.{service,timer}` runs every 15 minutes with a sandbox strictly limited to
  `readmodel/` + `~/.hermes/profiles/personal/config.yaml` + `~/.hermes/profiles/personal/skills/`
  + D-Bus user systemd reload (no network access in Tier 1; Tier 2 calls loopback
  `http://127.0.0.1:5174/mcp` only).
- Complex changes (`update:`, `plugin:`, `frontier:`, custom skill/code edits) never execute
  unattended under an underpowered model; they surface on Kaneo where the harness quality bar
  (`dsh` / Antigravity / Claude Code) is enforced before anything merges.
