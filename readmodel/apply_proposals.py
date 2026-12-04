#!/usr/bin/env python3
"""Tier-1 deterministic applier for approved weekly proposals (W-90, ADR 0003 D-14/D-15/D-16).

WHY THIS FILE EXISTS
====================
Weekly proposals (W-62/W-63) let the owner approve a Hermes improvement with one tap, but routine
approvals are deterministic, mechanically reversible changes — flipping a verified boolean leaf in
`~/.hermes/profiles/personal/config.yaml` or installing a bundled skill directory from
`~/.hermes/hermes-agent/{skills,optional-skills}/`. Running an LLM to edit YAML introduces
hallucination risk for zero gain.

This job runs with ZERO LLM calls and ZERO network calls:

    readmodel/proposal_answers.db    (read-only: latest answer per proposal_id)
    readmodel/proposals/<week>.json  (read-only: proposal metadata)
    readmodel/capabilities.json      (read-only: capability metadata)
    ~/.hermes/hermes-agent           (read-only: AST-parsed DEFAULT_CONFIG + bundled skills)
          |  settled >= 10 minutes (undo window) AND Tier-1 eligible only
          v
    backup -> atomic write -> systemctl --user restart hermes-gateway-personal.service
           -> verify is-active + capabilities.build_items() flips target to `in_use`
           -> automatic rollback + gateway restart on ANY failure
          v
    readmodel/proposal_applies.db    (append-only ledger; gitignored)
    readmodel/proposal_applies.status (counts-only JSON status; gitignored)

THE RULES IT KEEPS (ADR 0003 D-14, D-15, D-16)
==============================================
  * ZERO LLM, ZERO NETWORK. Pure deterministic Python.
  * STRICT SCOPE: may write ONLY:
      1. `<profile>/config.yaml` (+ timestamped `<profile>/config.yaml.bak.<ts>` backup) for
         verified boolean leaves in `DEFAULT_CONFIG` where `secret_named=False`, `caution=False`,
         and not inverted;
      2. `<profile>/skills/<name>/` (symlink-confined copy from `<tree>/{skills,optional-skills}/`,
         refusing overwrite of any existing directory);
      3. `readmodel/proposal_applies.db`, `readmodel/proposal_applies.status`, and its lock file.
    NEVER opens or writes `.env`, `cron/jobs.json`, `SOUL.md`, `state.db`, `lifeos.db`, or any
    other Hermes profile.
  * 10-MINUTE UNDO WINDOW (D-15): an `approve` younger than 10 minutes is held (`waiting_undo`).
  * AUTOMATIC ROLLBACK ON FAILURE: a failed gateway restart, inactive gateway, or failed
    `capabilities.py` verification restores the byte-identical backup (or removes the newly copied
    skill directory) and restarts the gateway again.
  * 1-TAP UNDO ROLLBACK: if an already-applied proposal is later cleared (`state: "open"`),
    deterministically reverts the setting / removes the installed skill directory, reloads the
    gateway, and records `rolled_back`.
  * TIER-2 UNTOUCHED: `update:`, `plugin:`, `frontier:`, `caution`, `secret_named`, or unknown
    proposals are classified `tier2_manual` and recorded `needs_harness` (handled by W-91).
  * COUNTS & IDS ONLY: nothing printed or written to status/ledger contains personal text or
    config values.

Exit codes: 0 ok (including nothing to do) · 2 bad arguments · 3 apply/rollback failure ·
4 source unreadable · 5 filesystem problem.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote as urlquote, urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import capabilities as cap_mod  # noqa: E402
import proposals as prop_mod  # noqa: E402

try:
    import yaml  # noqa: E402
except ImportError:  # pragma: no cover
    yaml = None

SETTLE = timedelta(minutes=10)
GATEWAY_UNIT = "hermes-gateway-personal.service"
STATUS_NAME = "proposal_applies.status"
LOCK_NAME = ".proposal_applies.lock"
DEFAULT_LEDGER = HERE / "proposal_applies.db"
DEFAULT_PROPOSALS_DIR = prop_mod.DEFAULT_OUT_DIR
DEFAULT_ANSWERS_DB = prop_mod.DEFAULT_PROPOSAL_ANSWERS
DEFAULT_CAPABILITIES = cap_mod.DEFAULT_OUT
DEFAULT_TREE = cap_mod.DEFAULT_TREE
DEFAULT_PROFILE = cap_mod.DEFAULT_PROFILE

# W-91: Tier-2 Kaneo queue bridge (strictly loopback MCP, fixed home-server taxonomy, zero PII).
DEFAULT_KANEO_URL = "http://127.0.0.1:5174/mcp"
KANEO_TIMEOUT = 15
KANEO_WORKSPACE_ID = "example-workspace-id"
KANEO_PROJECT_ID = "example-project-id"
KANEO_PROJECT_KEY = "PRJ"
KANEO_STATUS_BACKLOG = "backlog"
LABEL_DEEP_WORK = "example-label-deep-work"
LABEL_NEEDS_HUMAN = "example-label-needs-human"
LABEL_CHORE = "example-label-chore"
ALLOWED_KANEO_LABELS = frozenset({LABEL_DEEP_WORK, LABEL_NEEDS_HUMAN, LABEL_CHORE})
HARNESS_RUNBOOK_PATH = "docs/22-proposal-harness-runbook.md"
ADR_0003_PATH = "docs/decisions/0003-proposal-apply-loop.md"

EXIT_OK, EXIT_ARGS, EXIT_APPLY, EXIT_SOURCE, EXIT_FS = 0, 2, 3, 4, 5

SAFE_SEGMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
SAFE_SKILL_DIR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposal_apply (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  proposal_id     TEXT    NOT NULL CHECK (length(proposal_id) BETWEEN 1 AND 64),
  answer_row_id   INTEGER NOT NULL CHECK (answer_row_id >= 0),
  tier            TEXT    NOT NULL CHECK (tier IN ('tier1_setting','tier1_skill','tier2_manual')),
  status          TEXT    NOT NULL CHECK (status IN ('queued','applying','applied','rolled_back','failed','queued_kaneo','needs_harness')),
  capability_id   TEXT    NOT NULL DEFAULT '',
  target_path     TEXT,
  backup_path     TEXT,
  before_sha256   TEXT,
  after_sha256    TEXT,
  prev_value_json TEXT,
  kaneo_ticket    TEXT,
  reason          TEXT,
  applied_at_utc  TEXT    NOT NULL CHECK (applied_at_utc GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z')
) STRICT;
CREATE INDEX IF NOT EXISTS proposal_apply_latest_idx ON proposal_apply (proposal_id, seq DESC);
CREATE TRIGGER IF NOT EXISTS proposal_apply_no_update BEFORE UPDATE ON proposal_apply
  BEGIN SELECT RAISE(ABORT, 'proposal_apply is append-only'); END;
CREATE TRIGGER IF NOT EXISTS proposal_apply_no_delete BEFORE DELETE ON proposal_apply
  BEGIN SELECT RAISE(ABORT, 'proposal_apply is append-only'); END;
"""


class ApplyError(Exception):
    def __init__(self, reason: str, code: int = EXIT_APPLY):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sidecar(ledger: Path, what: str) -> Path:
    name = STATUS_NAME if what == "status" else LOCK_NAME
    return ledger.parent / name if ledger.name == DEFAULT_LEDGER.name else ledger.with_name(f"{ledger.stem}.{name}")


def write_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Atomically replace `path` inside its own directory; refuses `.env` or non-config targets."""
    if cap_mod.is_env_file(path):
        raise ApplyError("refusing_env_write", EXIT_ARGS)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if path.exists():
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# read-only inputs
# --------------------------------------------------------------------------- #
def _open_ro(path: Path) -> sqlite3.Connection:
    last_exc: Exception | None = None
    for params in ("mode=ro", "mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(f"file:{urlquote(str(path))}?{params}", uri=True, timeout=5.0)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            return con
        except sqlite3.OperationalError as exc:
            if con is not None:
                con.close()
            last_exc = exc
            if params.endswith("immutable=1"):
                raise
    raise ApplyError(f"cannot_open_ro ({type(last_exc).__name__})", EXIT_SOURCE)


def read_latest_answers(answers_db: Path) -> dict[str, dict[str, Any]]:
    """Latest row per `proposal_id` from `proposal_answers.db` (strictly read-only).

    Includes `open` rows so a cleared approval triggers rollback if it was previously applied.
    """
    path = Path(answers_db).expanduser()
    if not path.exists():
        return {}
    con = None
    try:
        con = _open_ro(path)
        rows = con.execute(
            "SELECT seq, proposal_id, state, note, answered_at_utc FROM proposal_answer ORDER BY seq ASC"
        ).fetchall()
    except sqlite3.Error as exc:
        raise ApplyError(f"proposal_answers_unreadable ({type(exc).__name__})", EXIT_SOURCE) from None
    finally:
        if con is not None:
            con.close()
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        latest[str(r["proposal_id"])] = {
            "seq": int(r["seq"]),
            "proposal_id": str(r["proposal_id"]),
            "state": str(r["state"]),
            "note": r["note"],
            "answered_at_utc": str(r["answered_at_utc"] or ""),
        }
    return latest


def read_proposals_index(proposals_dir: Path) -> dict[str, dict[str, Any]]:
    """Map `proposal_id` -> proposal record across all weekly JSON files (newest week wins)."""
    base = Path(proposals_dir).expanduser()
    if not base.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(base.glob("[0-9][0-9][0-9][0-9]-W[0-9][0-9].json")):
        rec = prop_mod.load_week(p)
        if not rec:
            continue
        for item in rec.get("proposals") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                out[item["id"]] = item
    return out


def read_capabilities_index(capabilities_path: Path) -> dict[str, dict[str, Any]]:
    """Map `capability_id` -> capability item from `capabilities.json` (read-only; empty if absent)."""
    path = Path(capabilities_path).expanduser()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApplyError(f"capabilities_unreadable ({type(exc).__name__})", EXIT_SOURCE) from None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ApplyError("capabilities_invalid_shape", EXIT_SOURCE)
    return {
        str(it["id"]): it
        for it in items
        if isinstance(it, dict) and isinstance(it.get("id"), str) and it["id"]
    }


def load_tree_authorities(tree: Path) -> tuple[dict[str, bool], dict[str, dict[str, Any]]]:
    """Read-only authority from the installed Hermes tree:
      - `defaults_map`: `{dotted_path: default_bool}` from AST-parsed `DEFAULT_CONFIG`
      - `skills_by_id`: `{capability_id: skill_info}` from `skills/` and `optional-skills/`
    """
    tree_path = Path(tree).expanduser()
    try:
        settings, _ = cap_mod.parse_defaults(cap_mod.safe_read(tree_path / cap_mod.DEFAULTS_PATH))
        skills, _ = cap_mod.scan_skills(tree_path)
    except cap_mod.CapError as exc:
        raise ApplyError(f"tree_unreadable ({exc.reason})", EXIT_SOURCE) from None
    if not settings:
        raise ApplyError("tree_defaults_empty", EXIT_SOURCE)
    defaults_map = {s.path: s.default for s in settings}
    skills_by_id: dict[str, dict[str, Any]] = {}
    for sk in skills:
        iid = f"skill:{sk['name']}" if sk["label"] == "bundled" else f"skill:official/{sk['id_path']}"
        skills_by_id[iid] = sk
    return defaults_map, skills_by_id


# --------------------------------------------------------------------------- #
# ledger (`readmodel/proposal_applies.db`, append-only)
# --------------------------------------------------------------------------- #
def open_ledger(ledger_path: Path) -> sqlite3.Connection:
    path = Path(ledger_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(f"file:{urlquote(str(path))}?mode=rwc", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(LEDGER_SCHEMA)
    except sqlite3.Error:
        con.close()
        raise
    return con


def append_ledger(
    con: sqlite3.Connection,
    *,
    proposal_id: str,
    answer_row_id: int,
    tier: str,
    status: str,
    capability_id: str,
    applied_at_utc: str,
    target_path: str | None = None,
    backup_path: str | None = None,
    before_sha256: str | None = None,
    after_sha256: str | None = None,
    prev_value_json: str | None = None,
    kaneo_ticket: str | None = None,
    reason: str | None = None,
) -> int:
    cur = con.execute(
        "INSERT INTO proposal_apply "
        "(proposal_id, answer_row_id, tier, status, capability_id, target_path, backup_path, "
        " before_sha256, after_sha256, prev_value_json, kaneo_ticket, reason, applied_at_utc) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            proposal_id,
            int(answer_row_id),
            tier,
            status,
            capability_id,
            target_path,
            backup_path,
            before_sha256,
            after_sha256,
            prev_value_json,
            kaneo_ticket,
            reason,
            applied_at_utc,
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def ledger_history(con: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    rows = con.execute("SELECT * FROM proposal_apply ORDER BY seq ASC").fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        out.setdefault(str(d["proposal_id"]), []).append(d)
    return out


# --------------------------------------------------------------------------- #
# classification: Tier 1 vs Tier 2 (pure, fail-closed)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Classification:
    tier: str            # 'tier1_setting' | 'tier1_skill' | 'tier2_manual'
    capability_id: str
    reason: str
    setting_path: str | None = None
    skill_info: dict[str, Any] | None = None


def is_static_tier1_candidate(proposal: dict[str, Any]) -> tuple[bool, str]:
    """Fast static check (used by API projection too) without needing the Hermes tree."""
    how = str(proposal.get("how") or "").strip()
    cid = str(proposal.get("capability_id") or "").strip()
    touches = proposal.get("touches") if isinstance(proposal.get("touches"), list) else []
    if proposal.get("caution") is True:
        return False, "caution_flagged"
    if "access" in touches:
        return False, "touches_access"
    if how.startswith("setting:") and cid.startswith("setting:"):
        dotted = cid.split(":", 1)[1].strip()
        segs = dotted.split(".")
        if not dotted or not all(SAFE_SEGMENT.match(s) for s in segs):
            return False, "invalid_setting_path"
        if cap_mod.is_secret_name(dotted):
            return False, "secret_named_setting"
        if cap_mod.CAUTION.search(dotted.lower()):
            return False, "caution_setting"
        if cap_mod.INVERTED.search(segs[-1].lower()):
            return False, "inverted_setting"
        return True, "tier1_setting"
    if how.startswith("skill:") and cid.startswith("skill:"):
        return True, "tier1_skill"
    prefix = how.split(":", 1)[0].strip() if ":" in how else "unknown"
    return False, f"tier2_prefix:{prefix or 'unknown'}"


def classify_proposal(
    proposal: dict[str, Any],
    cap_item: dict[str, Any] | None,
    defaults_map: dict[str, bool],
    skills_by_id: dict[str, dict[str, Any]],
) -> Classification:
    """Strictly classify a proposal into Tier 1 (`tier1_setting` / `tier1_skill`) or `tier2_manual`."""
    cid = str(proposal.get("capability_id") or "").strip()
    if cap_item is not None:
        if cap_item.get("caution") is True:
            return Classification("tier2_manual", cid, "caution_flagged")
        if cap_item.get("secret_named") is True:
            return Classification("tier2_manual", cid, "secret_named_setting")

    ok, why = is_static_tier1_candidate(proposal)
    if not ok:
        return Classification("tier2_manual", cid, why)

    if why == "tier1_setting":
        dotted = cid.split(":", 1)[1].strip()
        if dotted not in defaults_map:
            return Classification("tier2_manual", cid, "setting_not_in_default_config")
        if not isinstance(defaults_map[dotted], bool):
            return Classification("tier2_manual", cid, "setting_not_boolean")
        return Classification("tier1_setting", cid, "eligible_setting", setting_path=dotted)

    if why == "tier1_skill":
        sk = skills_by_id.get(cid)
        if sk is None:
            return Classification("tier2_manual", cid, "skill_not_in_installed_tree")
        if not SAFE_SKILL_DIR.match(str(sk.get("name") or "")):
            return Classification("tier2_manual", cid, "unsafe_skill_name")
        return Classification("tier1_skill", cid, "eligible_skill", skill_info=sk)

    return Classification("tier2_manual", cid, "unclassified")


# --------------------------------------------------------------------------- #
# filesystem operations: strictly scoped, atomic, symlink-confined
# --------------------------------------------------------------------------- #
def _assert_inside(child: Path, parent: Path, label: str) -> Path:
    parent_res = parent.resolve()
    child_res = Path(os.path.realpath(str(child)))
    try:
        child_res.relative_to(parent_res)
    except ValueError:
        raise ApplyError(f"path_escape:{label}", EXIT_APPLY) from None
    return child_res


def _get_nested(cfg: dict[str, Any], dotted: str) -> tuple[bool, Any]:
    cur: Any = cfg
    for seg in dotted.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def _set_nested(cfg: dict[str, Any], dotted: str, value: bool) -> None:
    parts = dotted.split(".")
    cur: Any = cfg
    for seg in parts[:-1]:
        nxt = cur.get(seg)
        if nxt is None:
            nxt = {}
            cur[seg] = nxt
        elif not isinstance(nxt, dict):
            raise ApplyError("config_parent_not_mapping", EXIT_APPLY)
        cur = nxt
    cur[parts[-1]] = bool(value)


def _delete_nested(cfg: dict[str, Any], dotted: str) -> None:
    parts = dotted.split(".")
    chain: list[tuple[dict[str, Any], str]] = []
    cur: Any = cfg
    for seg in parts[:-1]:
        if not isinstance(cur, dict) or seg not in cur:
            return
        chain.append((cur, seg))
        cur = cur[seg]
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)
    for parent, seg in reversed(chain):
        if isinstance(parent.get(seg), dict) and not parent[seg]:
            parent.pop(seg, None)


def _strip_key(cfg: dict[str, Any], dotted: str) -> dict[str, Any]:
    cloned = copy.deepcopy(cfg)
    _delete_nested(cloned, dotted)
    return cloned


def make_config_backup(config_path: Path, now: datetime) -> tuple[Path, str]:
    """Snapshot `<profile>/config.yaml` to `<profile>/config.yaml.bak.<YYYYMMDDTHHMMSSZ>`."""
    raw = config_path.read_bytes()
    before_sha = hashlib.sha256(raw).hexdigest()
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = config_path.with_name(f"config.yaml.bak.{stamp}")
    n = 1
    while backup.exists():
        backup = config_path.with_name(f"config.yaml.bak.{stamp}.{n}")
        n += 1
    write_bytes_atomic(backup, raw)
    return backup, before_sha


def apply_setting_file(profile: Path, dotted: str, now: datetime) -> dict[str, Any]:
    """Backup `config.yaml` and atomically set `dotted` = True. Validates round-trip integrity."""
    if yaml is None:
        raise ApplyError("pyyaml_unavailable", EXIT_SOURCE)
    config_path = profile / "config.yaml"
    _assert_inside(config_path, profile, "config_yaml")
    if config_path.is_symlink():
        raise ApplyError("config_yaml_is_symlink", EXIT_APPLY)
    if not config_path.is_file():
        raise ApplyError("config_yaml_missing", EXIT_SOURCE)
    try:
        orig_cfg = yaml.safe_load(cap_mod.safe_read(config_path))
    except (cap_mod.CapError, yaml.YAMLError):
        raise ApplyError("config_yaml_unparseable", EXIT_SOURCE) from None
    if not isinstance(orig_cfg, dict):
        raise ApplyError("config_yaml_not_mapping", EXIT_SOURCE)

    prev_present, prev_value = _get_nested(orig_cfg, dotted)
    if prev_present and prev_value is not None and not isinstance(prev_value, bool):
        raise ApplyError("existing_value_not_boolean", EXIT_APPLY)

    backup_path, before_sha = make_config_backup(config_path, now)
    new_cfg = copy.deepcopy(orig_cfg)
    _set_nested(new_cfg, dotted, True)
    dumped = yaml.safe_dump(new_cfg, sort_keys=False, default_flow_style=False, allow_unicode=True)
    reparsed = yaml.safe_load(dumped)
    if not isinstance(reparsed, dict):
        raise ApplyError("yaml_roundtrip_failed", EXIT_APPLY)
    if _strip_key(reparsed, dotted) != _strip_key(orig_cfg, dotted):
        raise ApplyError("yaml_roundtrip_mutation", EXIT_APPLY)
    present_after, val_after = _get_nested(reparsed, dotted)
    if not (present_after and val_after is True):
        raise ApplyError("yaml_roundtrip_value_mismatch", EXIT_APPLY)

    write_bytes_atomic(config_path, dumped.encode("utf-8"))
    after_sha = sha256_file(config_path)
    return {
        "target_path": str(config_path),
        "backup_path": str(backup_path),
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "prev_value_json": json.dumps({"present": prev_present, "value": prev_value}),
    }


def rollback_setting_file(
    profile: Path,
    dotted: str,
    *,
    backup_path: str | None,
    before_sha256: str | None,
    after_sha256: str | None,
    prev_value_json: str | None,
    now: datetime,
    prefer_exact_backup: bool = False,
) -> str:
    """Restore `config.yaml` byte-identically from backup when safe, else revert only `dotted`."""
    config_path = profile / "config.yaml"
    _assert_inside(config_path, profile, "config_yaml")
    if config_path.is_symlink():
        raise ApplyError("config_yaml_is_symlink", EXIT_APPLY)
    cur_sha = sha256_file(config_path) if config_path.is_file() else None
    bpath = Path(backup_path) if backup_path else None
    if bpath is not None and bpath.is_file():
        _assert_inside(bpath, profile, "backup_path")
        bak_bytes = bpath.read_bytes()
        bak_sha = hashlib.sha256(bak_bytes).hexdigest()
        if (prefer_exact_backup or cur_sha == after_sha256) and (before_sha256 is None or bak_sha == before_sha256):
            write_bytes_atomic(config_path, bak_bytes)
            return "restored_exact_backup"

    # Config moved after this apply (e.g. a second proposal applied later): revert ONLY `dotted`.
    if yaml is None:
        raise ApplyError("pyyaml_unavailable", EXIT_SOURCE)
    try:
        orig_cfg = yaml.safe_load(cap_mod.safe_read(config_path))
    except (cap_mod.CapError, yaml.YAMLError):
        raise ApplyError("config_yaml_unparseable", EXIT_SOURCE) from None
    if not isinstance(orig_cfg, dict):
        raise ApplyError("config_yaml_not_mapping", EXIT_SOURCE)

    prev = json.loads(prev_value_json) if prev_value_json else {"present": False, "value": None}
    make_config_backup(config_path, now)
    new_cfg = copy.deepcopy(orig_cfg)
    if prev.get("present") and isinstance(prev.get("value"), bool):
        _set_nested(new_cfg, dotted, bool(prev["value"]))
    else:
        _delete_nested(new_cfg, dotted)
    dumped = yaml.safe_dump(new_cfg, sort_keys=False, default_flow_style=False, allow_unicode=True)
    reparsed = yaml.safe_load(dumped)
    if not isinstance(reparsed, dict) or _strip_key(reparsed, dotted) != _strip_key(orig_cfg, dotted):
        raise ApplyError("yaml_rollback_roundtrip_failed", EXIT_APPLY)
    write_bytes_atomic(config_path, dumped.encode("utf-8"))
    return "reverted_key_surgically"


def _check_skill_source_confined(tree: Path, sk: dict[str, Any]) -> Path:
    """Resolve and verify that the skill source dir and EVERY file inside stay strictly confined."""
    sub = "skills" if sk["label"] == "bundled" else "optional-skills"
    allowed_root = (tree / sub).resolve()
    rel_skill_md = Path(str(sk["path"]))
    if rel_skill_md.is_absolute() or ".." in rel_skill_md.parts:
        raise ApplyError("symlink_escape", EXIT_APPLY)
    src_dir = tree / rel_skill_md.parent
    if src_dir.is_symlink():
        real_src = Path(os.path.realpath(str(src_dir)))
        try:
            real_src.relative_to(allowed_root)
        except ValueError:
            raise ApplyError("symlink_escape", EXIT_APPLY) from None
    src_res = Path(os.path.realpath(str(src_dir)))
    try:
        src_res.relative_to(allowed_root)
    except ValueError:
        raise ApplyError("symlink_escape", EXIT_APPLY) from None
    if not src_res.is_dir() or not (src_res / "SKILL.md").is_file():
        raise ApplyError("skill_source_missing", EXIT_SOURCE)

    # Walk the entire source tree with followlinks=False and reject ANY symlink escaping `src_res`.
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        root_p = Path(root)
        for name in dirs + files:
            entry = root_p / name
            if cap_mod.is_env_file(entry):
                raise ApplyError("skill_contains_env_file", EXIT_APPLY)
            if entry.is_symlink():
                real_target = Path(os.path.realpath(str(entry)))
                try:
                    real_target.relative_to(src_res)
                except ValueError:
                    raise ApplyError("symlink_escape", EXIT_APPLY) from None
                if not real_target.exists():
                    raise ApplyError("symlink_escape", EXIT_APPLY)
    return src_res


def apply_skill_dir(tree: Path, profile: Path, sk: dict[str, Any]) -> dict[str, Any]:
    """Copy a symlink-confined bundled/optional skill into `<profile>/skills/<name>/` without overwrite."""
    src_res = _check_skill_source_confined(tree, sk)
    name = str(sk["name"])
    if not SAFE_SKILL_DIR.match(name):
        raise ApplyError("unsafe_skill_name", EXIT_APPLY)

    # Do not copy if the profile explicitly lists the skill under `skills.disabled`.
    try:
        cfg = cap_mod.load_config(profile)
    except cap_mod.CapError:
        raise ApplyError("config_yaml_unparseable", EXIT_SOURCE) from None
    skills_cfg = cfg.get("skills") if isinstance(cfg.get("skills"), dict) else {}
    disabled = cap_mod._names(skills_cfg.get("disabled"))
    if name in disabled:
        raise ApplyError("skill_explicitly_disabled", EXIT_APPLY)

    skills_root = profile / "skills"
    if skills_root.is_symlink():
        _assert_inside(skills_root, profile, "profile_skills")
    skills_root.mkdir(parents=True, exist_ok=True)
    skills_root_res = _assert_inside(skills_root, profile, "profile_skills")

    dest_dir = skills_root / name
    if dest_dir.exists() or dest_dir.is_symlink():
        raise ApplyError("skill_already_exists", EXIT_APPLY)
    if Path(os.path.realpath(str(dest_dir.parent))) != skills_root_res:
        raise ApplyError("path_escape:skill_dest", EXIT_APPLY)

    staging = skills_root / f".staging-{os.getpid()}-{name}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(src_res, staging, symlinks=False)
        os.rename(staging, dest_dir)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise ApplyError(f"skill_copy_failed ({type(exc).__name__})", EXIT_FS) from None

    return {
        "target_path": str(dest_dir),
        "backup_path": str(dest_dir),
        "before_sha256": None,
        "after_sha256": None,
        "prev_value_json": json.dumps({"installed_skill_name": name, "source_rel": sk["path"]}),
    }


def rollback_skill_dir(profile: Path, target_path: str | None) -> str:
    """Remove a skill directory that Tier 1 installed inside `<profile>/skills/`."""
    if not target_path:
        raise ApplyError("missing_skill_target_path", EXIT_APPLY)
    skills_root = (profile / "skills").resolve()
    dest = Path(target_path)
    if dest.is_symlink():
        raise ApplyError("skill_target_is_symlink", EXIT_APPLY)
    dest_res = Path(os.path.realpath(str(dest)))
    try:
        rel = dest_res.relative_to(skills_root)
    except ValueError:
        raise ApplyError("path_escape:skill_rollback", EXIT_APPLY) from None
    if len(rel.parts) != 1 or not SAFE_SKILL_DIR.match(rel.parts[0]):
        raise ApplyError("unsafe_skill_rollback_path", EXIT_APPLY)
    if not dest.exists():
        return "already_absent"
    shutil.rmtree(dest)
    return "removed_skill_dir"


# --------------------------------------------------------------------------- #
# systemctl + capabilities verification
# --------------------------------------------------------------------------- #
def default_systemctl(action: str, unit: str = GATEWAY_UNIT, timeout: int = 30) -> tuple[int, str]:
    """Reload or check `hermes-gateway-personal.service` via systemd user bus only."""
    if action not in ("restart", "is-active"):
        return 2, "unsupported_systemctl_action"
    if unit != GATEWAY_UNIT:
        return 2, "unexpected_gateway_unit"
    cmd = ["systemctl", "--user", action]
    if action == "is-active":
        cmd.append("--quiet")
    cmd.append(unit)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, "ok" if proc.returncode == 0 else f"exit_{proc.returncode}"
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 127, type(exc).__name__


def verify_capability_state(tree: Path, profile: Path, capability_id: str, expected_state: str) -> bool:
    """Verify via `capabilities.build_items` (pure read-only, zero LLM) that `capability_id` has `expected_state`."""
    try:
        items, _, _ = cap_mod.build_items(tree, profile)
    except cap_mod.CapError:
        return False
    for it in items:
        if it.get("id") == capability_id:
            return it.get("state") == expected_state
    return False


# --------------------------------------------------------------------------- #
# W-91: Tier-2 Kaneo loopback MCP bridge + zero-PII guard
# --------------------------------------------------------------------------- #
class KaneoError(Exception):
    """A loopback Kaneo MCP request failure. `.reason` is a category code, never personal text."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise KaneoError("redirect_refused")


def check_kaneo_url(raw: str) -> str:
    """Allow strictly loopback HTTP endpoints (`127.0.0.1`, `::1`, `localhost`), no credentials."""
    if not isinstance(raw, str) or not raw.strip():
        raise ApplyError("kaneo_url_empty", EXIT_ARGS)
    parsed = urlparse(raw.strip())
    if parsed.scheme != "http":
        raise ApplyError("kaneo_non_http_scheme", EXIT_ARGS)
    if parsed.username is not None or parsed.password is not None:
        raise ApplyError("kaneo_credentials_disallowed", EXIT_ARGS)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ApplyError("kaneo_missing_host", EXIT_ARGS)
    if host != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ApplyError("kaneo_non_loopback_host", EXIT_ARGS) from None
        if not ip.is_loopback:
            raise ApplyError("kaneo_non_loopback_host", EXIT_ARGS)
    return raw.strip()


class KaneoClient:
    """Minimal stateless JSON-RPC 2.0 client for the loopback Kaneo MCP server."""

    def __init__(self, url: str = DEFAULT_KANEO_URL, *, timeout: int = KANEO_TIMEOUT):
        self.url = check_kaneo_url(url)
        self.timeout = timeout
        self._req_id = 0
        self._session_id: str | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    def _post_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                if getattr(resp, "status", 200) >= 300:
                    raise KaneoError(f"http_{resp.status}")
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid
                ct = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", errors="replace")
        except KaneoError:
            raise
        except urllib.error.HTTPError as exc:
            raise KaneoError(f"http_{exc.code}") from None
        except urllib.error.URLError:
            raise KaneoError("unreachable") from None
        except (TimeoutError, OSError):
            raise KaneoError("io_timeout") from None

        if "text/event-stream" in ct:
            data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
            raw = data_lines[-1] if data_lines else ""
        try:
            doc = json.loads(raw)
        except ValueError:
            raise KaneoError("invalid_json") from None
        if not isinstance(doc, dict):
            raise KaneoError("invalid_rpc_shape")
        if doc.get("error"):
            raise KaneoError("rpc_error")
        result = doc.get("result")
        if not isinstance(result, dict):
            raise KaneoError("missing_rpc_result")
        return result

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self._req_id += 1
        result = self._post_rpc({
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        if result.get("isError") is True:
            raise KaneoError(f"tool_error:{name}")
        content = result.get("content")
        if not isinstance(content, list) or not content:
            raise KaneoError(f"empty_tool_content:{name}")
        text = content[0].get("text") if isinstance(content[0], dict) else None
        if not isinstance(text, str):
            raise KaneoError(f"non_text_tool_content:{name}")
        try:
            return json.loads(text)
        except ValueError:
            raise KaneoError(f"non_json_tool_result:{name}") from None

    def find_existing_ticket(self, proposal_id: str) -> str | None:
        data = self.call_tool(
            "search",
            {
                "workspaceId": KANEO_WORKSPACE_ID,
                "projectId": KANEO_PROJECT_ID,
                "q": proposal_id,
                "type": "tasks",
                "limit": 20,
            },
        )
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return None
        for r in rows:
            if not isinstance(r, dict):
                continue
            same_proj = (
                r.get("projectId") == KANEO_PROJECT_ID
                or r.get("projectSlug") == KANEO_PROJECT_KEY
            )
            if not same_proj:
                continue
            blob = f"{r.get('title') or ''}\n{r.get('description') or ''}"
            if proposal_id not in blob:
                continue
            num = r.get("taskNumber") if r.get("taskNumber") is not None else r.get("number")
            if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                return f"{KANEO_PROJECT_KEY}-{num}"
        return None

    def create_proposal_card(self, card: dict[str, Any]) -> str:
        created = self.call_tool(
            "create_task",
            {
                "projectId": KANEO_PROJECT_ID,
                "title": card["title"],
                "description": card["description"],
                "status": card["status"],
                "priority": card["priority"],
            },
        )
        if not isinstance(created, dict):
            raise KaneoError("invalid_create_response")
        task_id = created.get("id")
        num = created.get("number")
        if not (isinstance(task_id, str) and task_id and isinstance(num, int) and not isinstance(num, bool) and num > 0):
            raise KaneoError("missing_ticket_number")
        for label_id in card["labels"]:
            self.call_tool("attach_label_to_task", {"taskId": task_id, "labelId": label_id})
        return f"{KANEO_PROJECT_KEY}-{num}"


def _clean_ref_token(raw: Any, limit: int = 80) -> str:
    s = re.sub(r"[\x00-\x1f\x7f\s]+", " ", str(raw or "")).strip()
    return s[:limit]


def build_kaneo_card(
    proposal: dict[str, Any],
    cap_item: dict[str, Any] | None,
    cls: Classification,
) -> dict[str, Any]:
    """Build a strictly zero-PII, human-first Kaneo card (`kaneo-backlog` v1.1.0) from structural metadata ONLY."""
    pid = _clean_ref_token(proposal.get("id"), 32)
    cid = _clean_ref_token(proposal.get("capability_id") or cls.capability_id, 100)
    how = _clean_ref_token(proposal.get("how"), 120)
    touches = [
        t for t in (proposal.get("touches") if isinstance(proposal.get("touches"), list) else [])
        if t in prop_mod.TOUCHES
    ]
    kind = str(proposal.get("kind") or "friction")
    if kind not in prop_mod.KIND_LABELS:
        kind = "friction"
    count = int(proposal.get("count") or 0)
    caution = bool(proposal.get("caution")) or bool((cap_item or {}).get("caution"))

    if how.startswith("update:"):
        tag = _clean_ref_token(how.split(":", 1)[1], 40) or "latest"
        title = f"[lifeos] Apply approved Hermes upgrade {tag} (proposal {pid})"
        for_you = f"Upgrades Hermes to `{tag}` after your approval in LifeOS, verified in a worktree with full gates."
    elif how.startswith("plugin:"):
        pname = _clean_ref_token(cid.split(":", 1)[1] if ":" in cid else cid, 48) or "plugin"
        title = f"[lifeos] Enable approved Hermes plugin `{pname}` (proposal {pid})"
        for_you = f"Enables the `{pname}` Hermes plugin you approved in LifeOS, with tests and rollback safety."
    elif how.startswith("frontier:"):
        title = f"[lifeos] Evaluate approved frontier capability (proposal {pid})"
        for_you = "Evaluates and scopes the frontier capability you approved in LifeOS before touching credentials or services."
    elif cid.startswith("setting:"):
        sname = _clean_ref_token(cid.split(":", 1)[1], 64) or "setting"
        title = f"[lifeos] Review approved sensitive setting `{sname}` (proposal {pid})"
        for_you = f"Reviews and safely applies the sensitive setting `{sname}` you approved in LifeOS after confirmation."
    else:
        title = f"[lifeos] Apply approved Tier-2 capability `{cid[:48]}` (proposal {pid})"
        for_you = f"Safely executes your approved LifeOS improvement (`{cid}`) under full worktree and test-gate discipline."

    touches_str = ", ".join(touches) if touches else "unspecified"
    ev_path = None
    if isinstance((cap_item or {}).get("evidence"), dict):
        ep = cap_item["evidence"].get("path")
        if isinstance(ep, str) and ep and not ep.startswith("/") and ".." not in Path(ep).parts and not cap_mod.is_env_file(ep):
            ev_path = _clean_ref_token(ep, 120)

    refs = [f"proposal `{pid}`", f"capability `{cid}`", f"`{ADR_0003_PATH}`", f"`{HARNESS_RUNBOOK_PATH}`"]
    if ev_path:
        refs.append(f"`{ev_path}`")

    description = "\n".join([
        f"- **For you:** {for_you}",
        f"- **Why:** Approved in LifeOS after `{count}` `{kind}` friction event(s) (touches: `{touches_str}`; Tier-2 reason: `{cls.reason}`).",
        f"- **Next step:** Claim this card, follow `{HARNESS_RUNBOOK_PATH}` in a clean worktree (`how`: `{how}`), run all gates, and move to `in-review`.",
        f"- **Refs:** {', '.join(refs)}.",
    ])

    labels = [LABEL_DEEP_WORK]
    needs_human = (
        caution
        or "access" in touches
        or cls.reason in ("caution_flagged", "secret_named_setting", "touches_access", "tier2_prefix:frontier")
    )
    if needs_human:
        labels.append(LABEL_NEEDS_HUMAN)
    if "update" in touches:
        labels.append(LABEL_CHORE)

    return {
        "title": title,
        "description": description,
        "labels": labels,
        "status": KANEO_STATUS_BACKLOG,
        "priority": "medium",
    }


def _norm_pii(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def kaneo_card_pii_violations(
    card: dict[str, Any],
    proposal: dict[str, Any],
    *,
    answer_note: str | None = None,
) -> list[str]:
    """Return any zero-PII or Kaneo taxonomy violations on `card` BEFORE any HTTP call is sent."""
    violations: list[str] = []
    title = str(card.get("title") or "")
    desc = str(card.get("description") or "")
    pid = str(proposal.get("id") or "")
    if not title.startswith("[lifeos] "):
        violations.append("missing_lifeos_prefix")
    if pid and pid not in title:
        violations.append("missing_proposal_id_in_title")
    if card.get("status") != KANEO_STATUS_BACKLOG:
        violations.append("non_backlog_status")
    labels = card.get("labels") if isinstance(card.get("labels"), list) else []
    if not labels or any(lbl not in ALLOWED_KANEO_LABELS for lbl in labels):
        violations.append("invalid_label_id")

    combined = _norm_pii(f"{title}\n{desc}")
    quote = proposal.get("quote")
    if isinstance(quote, str) and len(quote.strip()) >= 4:
        qnorm = _norm_pii(quote)
        if qnorm in combined:
            violations.append("quote_leaked")
        elif len(qnorm) >= 16:
            # Also catch partial verbatim leak (>= 16-char slice of the quote)
            for start in (0, len(qnorm) // 2):
                frag = qnorm[start:start + 16].strip()
                if len(frag) >= 12 and frag in combined:
                    violations.append("quote_fragment_leaked")
                    break
    if isinstance(answer_note, str) and len(answer_note.strip()) >= 6:
        if _norm_pii(answer_note) in combined:
            violations.append("answer_note_leaked")
    for field in ("change", "test", "undo"):
        val = proposal.get(field)
        if isinstance(val, str) and len(val.strip()) >= 16:
            if _norm_pii(val) in combined:
                violations.append(f"model_prose_{field}_leaked")
    return violations


def queue_tier2_kaneo(
    proposal: dict[str, Any],
    cap_item: dict[str, Any] | None,
    cls: Classification,
    client: KaneoClient,
    *,
    answer_note: str | None = None,
    card_override: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Idempotently find or create a zero-PII Tier-2 card on loopback Kaneo. Returns `(ticket, created)`."""
    pid = str(proposal.get("id") or "")
    existing = client.find_existing_ticket(pid)
    if existing:
        return existing, False
    card = card_override if card_override is not None else build_kaneo_card(proposal, cap_item, cls)
    violations = kaneo_card_pii_violations(card, proposal, answer_note=answer_note)
    if violations:
        raise ApplyError("kaneo_pii_guard_blocked:" + ",".join(violations), EXIT_APPLY)
    ticket = client.create_proposal_card(card)
    return ticket, True


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    answers_db: Path = DEFAULT_ANSWERS_DB
    proposals_dir: Path = DEFAULT_PROPOSALS_DIR
    capabilities: Path = DEFAULT_CAPABILITIES
    ledger_db: Path = DEFAULT_LEDGER
    tree: Path = DEFAULT_TREE
    profile: Path = DEFAULT_PROFILE
    settle: timedelta = SETTLE
    dry_run: bool = False
    kaneo_url: str | None = DEFAULT_KANEO_URL


def _latest_active_applied(history: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the newest `applied` row if not followed by a newer `rolled_back` row."""
    for row in reversed(history):
        if row["status"] == "rolled_back":
            return None
        if row["status"] == "applied":
            return row
    return None


def _reload_and_verify(
    tree: Path,
    profile: Path,
    capability_id: str,
    expected_state: str,
    systemctl: Callable[[str, str], tuple[int, str]],
) -> tuple[bool, str]:
    rc, detail = systemctl("restart", GATEWAY_UNIT)
    if rc != 0:
        return False, f"gateway_restart_failed:{detail}"
    rc2, detail2 = systemctl("is-active", GATEWAY_UNIT)
    if rc2 != 0:
        return False, f"gateway_not_active:{detail2}"
    if not verify_capability_state(tree, profile, capability_id, expected_state):
        return False, f"verify_state_not_{expected_state}"
    return True, "verified_active" if expected_state == "in_use" else "verified_reverted"


def _write_status(cfg: Config, now: datetime, ok: bool, reason: str | None, counts: dict[str, int]) -> None:
    status = {
        "v": 1,
        "at_utc": iso_z(now),
        "ok": ok,
        "reason": reason,
        "counts": counts,
    }
    write_json_atomic(sidecar(cfg.ledger_db, "status"), status)


def run(
    cfg: Config,
    *,
    now: Callable[[], datetime] = utc_now,
    systemctl: Callable[[str, str], tuple[int, str]] = default_systemctl,
    log: Callable[[str], None] = print,
) -> int:
    """Execute one deterministic Tier-1 apply/rollback pass. Prints counts & ids only."""
    t = now()
    counts = {
        "answers_seen": 0,
        "waiting_undo": 0,
        "applied": 0,
        "rolled_back": 0,
        "failed": 0,
        "queued_kaneo": 0,
        "kaneo_failed": 0,
        "needs_harness": 0,
        "already_handled": 0,
    }
    kaneo_client: KaneoClient | None = None
    try:
        if cfg.kaneo_url:
            kaneo_client = KaneoClient(cfg.kaneo_url)
        answers = read_latest_answers(cfg.answers_db)
        proposals_by_id = read_proposals_index(cfg.proposals_dir)
        caps_by_id = read_capabilities_index(cfg.capabilities)
        defaults_map, skills_by_id = load_tree_authorities(cfg.tree)
    except ApplyError as exc:
        log(f"apply_proposals: not ok: {exc.reason}")
        try:
            _write_status(cfg, t, False, exc.reason, counts)
        except OSError:
            return EXIT_FS
        return exc.code

    counts["answers_seen"] = len(answers)
    try:
        con = open_ledger(cfg.ledger_db)
    except sqlite3.Error as exc:
        reason = f"ledger_unwritable ({type(exc).__name__})"
        log(f"apply_proposals: not ok: {reason}")
        return EXIT_FS

    any_failed = False
    try:
        hist_by_pid = ledger_history(con)
        for pid in sorted(answers):
            ans = answers[pid]
            seq = ans["seq"]
            state = ans["state"]
            history = hist_by_pid.get(pid, [])
            last = history[-1] if history else None

            # ---- Case A: cleared (`open`) after an earlier Tier-1 apply -> rollback ----
            if state == "open":
                applied_row = _latest_active_applied(history)
                if applied_row is None:
                    continue
                if last and last["answer_row_id"] == seq and last["status"] in ("rolled_back", "failed"):
                    counts["already_handled"] += 1
                    continue
                if cfg.dry_run:
                    log(f"apply_proposals: dry-run rollback {pid} ({applied_row['capability_id']})")
                    continue
                tier = applied_row["tier"]
                cid = applied_row["capability_id"]
                if applied_row.get("reason") == "already_in_use" and not applied_row.get("target_path"):
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier=tier,
                        status="rolled_back",
                        capability_id=cid,
                        reason="preexisting_not_reverted",
                        applied_at_utc=iso_z(t),
                    )
                    counts["rolled_back"] += 1
                    log(f"apply_proposals: preexisting_not_reverted {pid} ({cid})")
                    continue
                try:
                    if tier == "tier1_setting":
                        dotted = cid.split(":", 1)[1]
                        note = rollback_setting_file(
                            cfg.profile,
                            dotted,
                            backup_path=applied_row.get("backup_path"),
                            before_sha256=applied_row.get("before_sha256"),
                            after_sha256=applied_row.get("after_sha256"),
                            prev_value_json=applied_row.get("prev_value_json"),
                            now=t,
                            prefer_exact_backup=False,
                        )
                    elif tier == "tier1_skill":
                        note = rollback_skill_dir(cfg.profile, applied_row.get("target_path"))
                    else:
                        continue
                    ok_rel, rel_reason = _reload_and_verify(cfg.tree, cfg.profile, cid, "available_off", systemctl)
                    if ok_rel:
                        append_ledger(
                            con,
                            proposal_id=pid,
                            answer_row_id=seq,
                            tier=tier,
                            status="rolled_back",
                            capability_id=cid,
                            target_path=applied_row.get("target_path"),
                            backup_path=applied_row.get("backup_path"),
                            reason=f"owner_undo:{note}",
                            applied_at_utc=iso_z(t),
                        )
                        counts["rolled_back"] += 1
                        log(f"apply_proposals: rolled_back {pid} ({cid})")
                    else:
                        any_failed = True
                        append_ledger(
                            con,
                            proposal_id=pid,
                            answer_row_id=seq,
                            tier=tier,
                            status="failed",
                            capability_id=cid,
                            target_path=applied_row.get("target_path"),
                            backup_path=applied_row.get("backup_path"),
                            reason=f"undo_verify_failed:{rel_reason}",
                            applied_at_utc=iso_z(t),
                        )
                        counts["failed"] += 1
                        log(f"apply_proposals: rollback failed {pid} ({rel_reason})")
                except (ApplyError, OSError) as exc:
                    any_failed = True
                    why = exc.reason if isinstance(exc, ApplyError) else type(exc).__name__
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier=tier,
                        status="failed",
                        capability_id=cid,
                        target_path=applied_row.get("target_path"),
                        backup_path=applied_row.get("backup_path"),
                        reason=f"undo_error:{why}",
                        applied_at_utc=iso_z(t),
                    )
                    counts["failed"] += 1
                    log(f"apply_proposals: rollback error {pid} ({why})")
                continue

            # ---- Case B: `not_now` / `never` -> never apply ----
            if state != "approve":
                continue

            # ---- Case C: `approve` ----
            if last and last["answer_row_id"] == seq:
                if last["status"] in ("applied", "failed", "queued_kaneo"):
                    counts["already_handled"] += 1
                    continue
                if last["status"] == "needs_harness" and kaneo_client is None:
                    counts["already_handled"] += 1
                    continue

            # Undo window (10 minutes)
            try:
                answered_at = parse_utc(ans["answered_at_utc"])
            except ValueError:
                counts["waiting_undo"] += 1
                continue
            if (t - answered_at) < cfg.settle:
                counts["waiting_undo"] += 1
                continue

            proposal = proposals_by_id.get(pid)
            if proposal is None:
                if not cfg.dry_run and not (last and last["answer_row_id"] == seq and last["status"] == "needs_harness"):
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier="tier2_manual",
                        status="needs_harness",
                        capability_id="",
                        reason="proposal_record_not_found",
                        applied_at_utc=iso_z(t),
                    )
                counts["needs_harness"] += 1
                continue

            cid = str(proposal.get("capability_id") or "")
            cls = classify_proposal(proposal, caps_by_id.get(cid), defaults_map, skills_by_id)
            if cls.tier == "tier2_manual":
                if kaneo_client is None:
                    if not cfg.dry_run:
                        append_ledger(
                            con,
                            proposal_id=pid,
                            answer_row_id=seq,
                            tier="tier2_manual",
                            status="needs_harness",
                            capability_id=cid,
                            reason=cls.reason,
                            applied_at_utc=iso_z(t),
                        )
                    counts["needs_harness"] += 1
                    log(f"apply_proposals: tier2_manual {pid} ({cid}; {cls.reason})")
                    continue
                if cfg.dry_run:
                    log(f"apply_proposals: dry-run queue_kaneo {pid} ({cid}; {cls.reason})")
                    continue
                try:
                    ticket, created = queue_tier2_kaneo(
                        proposal,
                        caps_by_id.get(cid),
                        cls,
                        kaneo_client,
                        answer_note=ans.get("note"),
                    )
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier="tier2_manual",
                        status="queued_kaneo",
                        capability_id=cid,
                        kaneo_ticket=ticket,
                        reason=cls.reason if created else f"{cls.reason};existing_card",
                        applied_at_utc=iso_z(t),
                    )
                    counts["queued_kaneo"] += 1
                    log(f"apply_proposals: queued_kaneo {pid} -> {ticket} ({cid})")
                except KaneoError as exc:
                    any_failed = True
                    counts["kaneo_failed"] += 1
                    if not (last and last["answer_row_id"] == seq and last["status"] == "needs_harness"):
                        append_ledger(
                            con,
                            proposal_id=pid,
                            answer_row_id=seq,
                            tier="tier2_manual",
                            status="needs_harness",
                            capability_id=cid,
                            reason=f"{cls.reason};kaneo_error:{exc.reason}",
                            applied_at_utc=iso_z(t),
                        )
                    log(f"apply_proposals: kaneo_failed {pid} ({exc.reason})")
                except ApplyError as exc:
                    any_failed = True
                    counts["failed"] += 1
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier="tier2_manual",
                        status="failed",
                        capability_id=cid,
                        reason=exc.reason,
                        applied_at_utc=iso_z(t),
                    )
                    log(f"apply_proposals: failed {pid} ({exc.reason})")
                continue

            if verify_capability_state(cfg.tree, cfg.profile, cid, "in_use"):
                if cfg.dry_run:
                    log(f"apply_proposals: dry-run already_in_use {pid} ({cls.tier} {cid})")
                    continue
                append_ledger(
                    con,
                    proposal_id=pid,
                    answer_row_id=seq,
                    tier=cls.tier,
                    status="applied",
                    capability_id=cid,
                    reason="already_in_use",
                    applied_at_utc=iso_z(t),
                )
                counts["applied"] += 1
                log(f"apply_proposals: already_in_use {pid} ({cid})")
                continue

            if cfg.dry_run:
                log(f"apply_proposals: dry-run apply {pid} ({cls.tier} {cid})")
                continue

            # Tier-1 apply: record `applying`, mutate atomically, reload + verify, auto-rollback on ANY error
            append_ledger(
                con,
                proposal_id=pid,
                answer_row_id=seq,
                tier=cls.tier,
                status="applying",
                capability_id=cid,
                reason=cls.reason,
                applied_at_utc=iso_z(t),
            )
            meta: dict[str, Any] | None = None
            try:
                if cls.tier == "tier1_setting":
                    assert cls.setting_path is not None
                    meta = apply_setting_file(cfg.profile, cls.setting_path, t)
                else:
                    assert cls.skill_info is not None
                    meta = apply_skill_dir(cfg.tree, cfg.profile, cls.skill_info)
                ok_rel, rel_reason = _reload_and_verify(cfg.tree, cfg.profile, cid, "in_use", systemctl)
                if ok_rel:
                    append_ledger(
                        con,
                        proposal_id=pid,
                        answer_row_id=seq,
                        tier=cls.tier,
                        status="applied",
                        capability_id=cid,
                        target_path=meta["target_path"],
                        backup_path=meta["backup_path"],
                        before_sha256=meta["before_sha256"],
                        after_sha256=meta["after_sha256"],
                        prev_value_json=meta["prev_value_json"],
                        reason=rel_reason,
                        applied_at_utc=iso_z(t),
                    )
                    counts["applied"] += 1
                    log(f"apply_proposals: applied {pid} ({cid})")
                    continue
                raise ApplyError(rel_reason, EXIT_APPLY)
            except (ApplyError, OSError) as exc:
                any_failed = True
                err_code = exc.reason if isinstance(exc, ApplyError) else type(exc).__name__
                rb_note = "no_mutation"
                if meta is not None:
                    try:
                        if cls.tier == "tier1_setting":
                            assert cls.setting_path is not None
                            rollback_setting_file(
                                cfg.profile,
                                cls.setting_path,
                                backup_path=meta["backup_path"],
                                before_sha256=meta["before_sha256"],
                                after_sha256=meta["after_sha256"],
                                prev_value_json=meta["prev_value_json"],
                                now=t,
                                prefer_exact_backup=True,
                            )
                        else:
                            rollback_skill_dir(cfg.profile, meta["target_path"])
                        rb_rc, _ = systemctl("restart", GATEWAY_UNIT)
                        rb_note = "rolled_back" if rb_rc == 0 else "rolled_back_restart_warn"
                    except (ApplyError, OSError) as rb_exc:
                        rb_why = rb_exc.reason if isinstance(rb_exc, ApplyError) else type(rb_exc).__name__
                        rb_note = f"rollback_failed:{rb_why}"
                append_ledger(
                    con,
                    proposal_id=pid,
                    answer_row_id=seq,
                    tier=cls.tier,
                    status="failed",
                    capability_id=cid,
                    target_path=meta["target_path"] if meta else None,
                    backup_path=meta["backup_path"] if meta else None,
                    before_sha256=meta["before_sha256"] if meta else None,
                    after_sha256=meta["after_sha256"] if meta else None,
                    prev_value_json=meta["prev_value_json"] if meta else None,
                    reason=f"{err_code};{rb_note}",
                    applied_at_utc=iso_z(t),
                )
                counts["failed"] += 1
                log(f"apply_proposals: failed {pid} ({err_code}; {rb_note})")
    finally:
        con.close()

    try:
        _write_status(cfg, t, not any_failed, "one_or_more_apply_failures" if any_failed else None, counts)
    except OSError as exc:
        log(f"apply_proposals: cannot write {STATUS_NAME} ({type(exc).__name__})")
        return EXIT_FS
    log(
        "apply_proposals: "
        + ", ".join(f"{k}={v}" for k, v in counts.items())
    )
    return EXIT_APPLY if any_failed else EXIT_OK


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--answers", default=os.environ.get("LIFEOS_PROPOSAL_ANSWERS_DB", str(DEFAULT_ANSWERS_DB)),
                   metavar="PATH", help="proposal_answers.db (read-only)")
    p.add_argument("--proposals-dir", default=os.environ.get("LIFEOS_PROPOSALS_DIR", str(DEFAULT_PROPOSALS_DIR)),
                   metavar="DIR", help="directory of <YYYY>-W<NN>.json weekly proposal files (read-only)")
    p.add_argument("--capabilities", default=os.environ.get("LIFEOS_CAPABILITIES", str(DEFAULT_CAPABILITIES)),
                   metavar="PATH", help="capabilities.json (read-only)")
    p.add_argument("--ledger", default=os.environ.get("LIFEOS_PROPOSAL_APPLIES_DB", str(DEFAULT_LEDGER)),
                   metavar="PATH", help="append-only proposal_applies.db ledger")
    p.add_argument("--tree", default=os.environ.get("LIFEOS_HERMES_TREE", str(DEFAULT_TREE)),
                   metavar="DIR", help="installed Hermes tree (read-only)")
    p.add_argument("--profile", default=os.environ.get("LIFEOS_HERMES_PROFILE", str(DEFAULT_PROFILE)),
                   metavar="DIR", help="Hermes personal profile dir (config.yaml + skills/ only)")
    p.add_argument("--settle-minutes", type=int, default=int(SETTLE.total_seconds() // 60),
                   help="undo window in minutes before applying (default 10)")
    p.add_argument("--kaneo-url", default=os.environ.get("LIFEOS_KANEO_MCP_URL", DEFAULT_KANEO_URL),
                   metavar="URL", help="loopback Kaneo MCP URL for Tier-2 queueing (default http://127.0.0.1:5174/mcp)")
    p.add_argument("--no-kaneo", action="store_true", help="disable Tier-2 Kaneo queueing (Tier-1 only)")
    p.add_argument("--dry-run", action="store_true", help="classify and report counts without modifying anything")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.settle_minutes < 0:
        print("apply_proposals: --settle-minutes must be >= 0", file=sys.stderr)
        return EXIT_ARGS
    kaneo_url: str | None = None if args.no_kaneo else args.kaneo_url
    if kaneo_url is not None:
        try:
            kaneo_url = check_kaneo_url(kaneo_url)
        except ApplyError as exc:
            print(f"apply_proposals: {exc.reason}", file=sys.stderr)
            return EXIT_ARGS
    ledger = Path(args.ledger).expanduser().resolve()
    hermes_home = Path("~/.hermes").expanduser().resolve()
    if ledger == hermes_home or hermes_home in ledger.parents:
        print("apply_proposals: refusing to place ledger inside ~/.hermes", file=sys.stderr)
        return EXIT_ARGS
    cfg = Config(
        answers_db=Path(args.answers).expanduser(),
        proposals_dir=Path(args.proposals_dir).expanduser(),
        capabilities=Path(args.capabilities).expanduser(),
        ledger_db=ledger,
        tree=Path(args.tree).expanduser(),
        profile=Path(args.profile).expanduser(),
        settle=timedelta(minutes=args.settle_minutes),
        dry_run=args.dry_run,
        kaneo_url=kaneo_url,
    )
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        lock = open(sidecar(ledger, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            print("apply_proposals: another pass is running; leaving it to finish")
            return EXIT_OK
    except OSError as exc:
        print(f"apply_proposals: cannot lock ({type(exc).__name__})", file=sys.stderr)
        return EXIT_FS
    try:
        return run(cfg)
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
