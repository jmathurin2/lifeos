#!/usr/bin/env python3
"""Synthetic & Rule-10 tests for readmodel/apply_proposals.py (W-90, ADR 0003)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import apply_proposals as ap  # noqa: E402
import capabilities as cap_mod  # noqa: E402

NOW = datetime(2026, 11, 24, 18, 0, 0, tzinfo=timezone.utc)
SETTLED_AT = ap.iso_z(NOW - timedelta(minutes=15))
FRESH_AT = ap.iso_z(NOW - timedelta(minutes=5))

PROPOSAL_ANSWERS_DDL = """
CREATE TABLE IF NOT EXISTS proposal_answer (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  proposal_id     TEXT    NOT NULL,
  state           TEXT    NOT NULL,
  note            TEXT,
  answered_at_utc TEXT    NOT NULL
) STRICT;
"""

SAMPLE_DEFAULTS_PY = '''"""Synthetic DEFAULT_CONFIG for W-90 tests."""

DEFAULT_CONFIG = {
    "telegram": {
        # Acknowledge messages with a reaction
        "reactions": False,
    },
    "compression": {
        # Prepare context summary ahead of limit
        "prepare_ahead": False,
    },
    "terminal": {
        # Auto approve commands without asking
        "auto_approve": False,
    },
    "api": {
        # Toggle secret token forwarding
        "secret_token_enabled": False,
    },
    "ui": {
        # Inverted boolean flag
        "disable_hints": False,
    },
    "model": {
        "name": "local-model",
    },
}
'''

INITIAL_CONFIG_YAML = """# Synthetic personal profile config (comment preserved on exact backup restore)
model:
  name: local-model
telegram:
  reactions: false
"""

SECRET_QUOTE = "ALICE_PRIVATE_QUOTE_MUST_NEVER_LEAK_INTO_LOGS_OR_LEDGER"


class StubSystemctl:
    def __init__(self, *, fail_restart_on: set[int] | None = None, fail_active_on: set[int] | None = None):
        self.calls: list[tuple[str, str]] = []
        self.restart_count = 0
        self.active_count = 0
        self.fail_restart_on = set(fail_restart_on or ())
        self.fail_active_on = set(fail_active_on or ())

    def __call__(self, action: str, unit: str) -> tuple[int, str]:
        self.calls.append((action, unit))
        if action == "restart":
            self.restart_count += 1
            if self.restart_count in self.fail_restart_on:
                return 1, "stub_restart_error"
            return 0, "ok"
        if action == "is-active":
            self.active_count += 1
            if self.active_count in self.fail_active_on:
                return 3, "stub_inactive"
            return 0, "ok"
        return 2, "bad_action"


def make_env(tmp: Path) -> dict[str, Path]:
    tree = tmp / "hermes-agent"
    (tree / "hermes_cli").mkdir(parents=True)
    (tree / "hermes_cli" / "config_defaults.py").write_text(SAMPLE_DEFAULTS_PY, encoding="utf-8")
    (tree / "plugins" / "sample").mkdir(parents=True)
    (tree / "plugins" / "sample" / "plugin.yaml").write_text(
        "name: sample\ndescription: Sample standalone plugin\n", encoding="utf-8"
    )
    (tree / "skills" / "creative" / "humanizer").mkdir(parents=True)
    (tree / "skills" / "creative" / "humanizer" / "SKILL.md").write_text(
        "---\nname: humanizer\ndescription: Remove AI prose patterns\n---\nBody text.\n",
        encoding="utf-8",
    )
    (tree / "skills" / "creative" / "humanizer" / "notes.txt").write_text("helper file\n", encoding="utf-8")
    (tree / "optional-skills" / "recaps").mkdir(parents=True)
    (tree / "optional-skills" / "recaps" / "SKILL.md").write_text(
        "---\nname: recaps\ndescription: Thread recap skill\n---\nRecap body.\n",
        encoding="utf-8",
    )

    profile = tmp / "profile-personal"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(INITIAL_CONFIG_YAML, encoding="utf-8")
    (profile / ".env").write_text("FAKE_SECRET=do_not_touch\n", encoding="utf-8")
    (profile / "SOUL.md").write_text("Synthetic soul file.\n", encoding="utf-8")

    # Build real capabilities.json via capabilities.build_items (pure read-only, zero LLM)
    items, _, _ = cap_mod.build_items(tree, profile)
    for it in items:
        it["title"] = it["name"]
    caps_path = tmp / "capabilities.json"
    caps_path.write_text(json.dumps({"v": 1, "items": items}, indent=1), encoding="utf-8")

    proposals_dir = tmp / "proposals"
    proposals_dir.mkdir(parents=True)
    answers_db = tmp / "proposal_answers.db"
    ledger_db = tmp / "proposal_applies.db"
    return {
        "tree": tree,
        "profile": profile,
        "caps": caps_path,
        "proposals_dir": proposals_dir,
        "answers_db": answers_db,
        "ledger_db": ledger_db,
    }


def write_week(proposals_dir: Path, proposals: list[dict], week: str = "2026-W47") -> None:
    doc = {
        "v": 1,
        "week": week,
        "generated_at_utc": "2026-11-23T10:20:00Z",
        "window_days": 14,
        "model": "stub",
        "prompt_v": 1,
        "line": f"{len(proposals)} proposals",
        "friction_counts": {"resend": 2},
        "not_measured": {},
        "capabilities": {},
        "proposals": proposals,
    }
    (proposals_dir / f"{week}.json").write_text(json.dumps(doc), encoding="utf-8")


def add_answer(answers_db: Path, proposal_id: str, state: str, answered_at_utc: str, note: str | None = None) -> int:
    con = sqlite3.connect(answers_db)
    try:
        con.executescript(PROPOSAL_ANSWERS_DDL)
        cur = con.execute(
            "INSERT INTO proposal_answer (proposal_id, state, note, answered_at_utc) VALUES (?,?,?,?)",
            (proposal_id, state, note, answered_at_utc),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def read_ledger_rows(ledger_db: Path) -> list[dict]:
    con = sqlite3.connect(ledger_db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM proposal_apply ORDER BY seq ASC").fetchall()]
    finally:
        con.close()


def mk_proposal(pid: str, cid: str, how: str, touches: list[str], *, caution: bool = False, quote: str | None = None) -> dict:
    return {
        "id": pid,
        "kind": "correction" if quote else "resend",
        "count": 2,
        "first_at_utc": "2026-11-18T10:00:00Z",
        "last_at_utc": "2026-11-22T10:00:00Z",
        "friction_ids": ["f1"],
        "quote": quote,
        "capability_id": cid,
        "capability_title": f"Synthetic {cid}",
        "capability_state": "available_off",
        "capability_source": "installed",
        "how": how,
        "touches": touches,
        "caution": caution,
        "change": "Synthetic change description.",
        "test": "Synthetic test description.",
        "undo": "Synthetic undo description.",
    }


class TestApplyProposals(unittest.TestCase):
    def _cfg(self, env: dict[str, Path], **kw) -> ap.Config:
        params = {
            "answers_db": env["answers_db"],
            "proposals_dir": env["proposals_dir"],
            "capabilities": env["caps"],
            "ledger_db": env["ledger_db"],
            "tree": env["tree"],
            "profile": env["profile"],
            "kaneo_url": None,
            **kw,
        }
        return ap.Config(**params)

    def test_tier1_setting_apply_verify_idempotent_and_undo_rollback(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            cfg_path = env["profile"] / "config.yaml"
            env_before = (env["profile"] / ".env").read_bytes()
            soul_before = (env["profile"] / "SOUL.md").read_bytes()
            orig_bytes = cfg_path.read_bytes()

            pid = "1111222233334444"
            write_week(env["proposals_dir"], [
                mk_proposal(pid, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"],
                            quote=SECRET_QUOTE),
            ])
            add_answer(env["answers_db"], pid, "approve", SETTLED_AT)

            stub = StubSystemctl()
            logs: list[str] = []
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=logs.append)
            self.assertEqual(rc, ap.EXIT_OK)

            # Verified in_use, exact gateway unit restarted + checked, backup created
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "in_use"))
            self.assertEqual(stub.calls, [
                ("restart", ap.GATEWAY_UNIT),
                ("is-active", ap.GATEWAY_UNIT),
            ])
            backups = list(env["profile"].glob("config.yaml.bak.*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), orig_bytes)
            self.assertEqual((env["profile"] / ".env").read_bytes(), env_before)
            self.assertEqual((env["profile"] / "SOUL.md").read_bytes(), soul_before)

            rows = read_ledger_rows(env["ledger_db"])
            self.assertEqual([r["status"] for r in rows], ["applying", "applied"])
            self.assertEqual(rows[-1]["tier"], "tier1_setting")

            # Zero-PII check across logs, status sidecar, and ledger
            status_text = ap.sidecar(env["ledger_db"], "status").read_text(encoding="utf-8")
            self.assertNotIn(SECRET_QUOTE, "\n".join(logs))
            self.assertNotIn(SECRET_QUOTE, status_text)
            self.assertNotIn(SECRET_QUOTE, json.dumps(rows))

            # Second run is strictly idempotent (no additional systemctl calls, no new ledger rows)
            rc2 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=15), systemctl=stub, log=logs.append)
            self.assertEqual(rc2, ap.EXIT_OK)
            self.assertEqual(len(stub.calls), 2)
            self.assertEqual(len(read_ledger_rows(env["ledger_db"])), 2)

            # Clearing via `state="open"` rolls back byte-identically and verifies available_off
            add_answer(env["answers_db"], pid, "open", ap.iso_z(NOW + timedelta(minutes=20)))
            rc3 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=21), systemctl=stub, log=logs.append)
            self.assertEqual(rc3, ap.EXIT_OK)
            self.assertEqual(cfg_path.read_bytes(), orig_bytes)
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "available_off"))
            rows3 = read_ledger_rows(env["ledger_db"])
            self.assertEqual(rows3[-1]["status"], "rolled_back")
            self.assertIn("restored_exact_backup", rows3[-1]["reason"])

    def test_surgical_rollback_preserves_subsequent_setting(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            p1, p2 = "aaaa111122223333", "bbbb111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(p1, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"]),
                mk_proposal(p2, "setting:compression.prepare_ahead",
                            "setting: hermes config set compression.prepare_ahead true", ["setting"]),
            ])
            add_answer(env["answers_db"], p1, "approve", SETTLED_AT)
            stub = StubSystemctl()
            self.assertEqual(ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None), ap.EXIT_OK)

            add_answer(env["answers_db"], p2, "approve", ap.iso_z(NOW + timedelta(minutes=1)))
            self.assertEqual(ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=15), systemctl=stub, log=lambda _: None), ap.EXIT_OK)
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "in_use"))
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:compression.prepare_ahead", "in_use"))

            # Undo p1 AFTER p2 landed -> p1 reverts to false, p2 stays true!
            add_answer(env["answers_db"], p1, "open", ap.iso_z(NOW + timedelta(minutes=20)))
            self.assertEqual(ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=21), systemctl=stub, log=lambda _: None), ap.EXIT_OK)
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "available_off"))
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:compression.prepare_ahead", "in_use"))
            rows = read_ledger_rows(env["ledger_db"])
            self.assertEqual(rows[-1]["status"], "rolled_back")
            self.assertIn("reverted_key_surgically", rows[-1]["reason"])

    def test_undo_window_under_10_minutes_is_held(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            cfg_before = (env["profile"] / "config.yaml").read_bytes()
            pid = "cccc111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(pid, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"]),
            ])
            add_answer(env["answers_db"], pid, "approve", FRESH_AT)  # only 5 min old
            stub = StubSystemctl()
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_OK)
            self.assertEqual((env["profile"] / "config.yaml").read_bytes(), cfg_before)
            self.assertEqual(stub.calls, [])
            self.assertEqual(read_ledger_rows(env["ledger_db"]), [])
            st = json.loads(ap.sidecar(env["ledger_db"], "status").read_text(encoding="utf-8"))
            self.assertEqual(st["counts"]["waiting_undo"], 1)

            # 5 minutes later (now 10 minutes old) -> applies cleanly
            rc2 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=5), systemctl=stub, log=lambda _: None)
            self.assertEqual(rc2, ap.EXIT_OK)
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "in_use"))

    def test_failed_gateway_restart_auto_rolls_back_byte_identically(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            cfg_path = env["profile"] / "config.yaml"
            orig_bytes = cfg_path.read_bytes()
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            pid = "dddd111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(pid, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"]),
            ])
            add_answer(env["answers_db"], pid, "approve", SETTLED_AT)

            # Fail the FIRST restart; allow the rollback restart to succeed
            stub = StubSystemctl(fail_restart_on={1})
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_APPLY)
            self.assertEqual(cfg_path.read_bytes(), orig_bytes)
            self.assertEqual(ap.sha256_file(cfg_path), orig_sha)
            self.assertEqual(stub.calls, [
                ("restart", ap.GATEWAY_UNIT),
                ("restart", ap.GATEWAY_UNIT),
            ])
            rows = read_ledger_rows(env["ledger_db"])
            self.assertEqual(rows[-1]["status"], "failed")
            self.assertIn("gateway_restart_failed", rows[-1]["reason"])
            self.assertIn("rolled_back", rows[-1]["reason"])

    def test_tier1_skill_apply_refuse_overwrite_and_undo_rollback(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            pid = "eeee111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(pid, "skill:humanizer",
                            "skill: install the bundled skill 'humanizer' (skills/creative/humanizer/SKILL.md) into the profile's skills/",
                            ["skill"]),
            ])
            add_answer(env["answers_db"], pid, "approve", SETTLED_AT)
            stub = StubSystemctl()
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_OK)

            dest = env["profile"] / "skills" / "humanizer"
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertTrue((dest / "notes.txt").is_file())
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "skill:humanizer", "in_use"))

            # Undo removes installed skill directory
            add_answer(env["answers_db"], pid, "open", ap.iso_z(NOW + timedelta(minutes=5)))
            rc2 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=6), systemctl=stub, log=lambda _: None)
            self.assertEqual(rc2, ap.EXIT_OK)
            self.assertFalse(dest.exists())
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "skill:humanizer", "available_off"))

            # Refuses overwrite if destination already exists
            dest.mkdir(parents=True)
            sentinel = dest / "existing.txt"
            sentinel.write_text("keep me\n", encoding="utf-8")
            add_answer(env["answers_db"], pid, "approve", ap.iso_z(NOW + timedelta(minutes=10)))
            rc3 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=25), systemctl=stub, log=lambda _: None)
            self.assertEqual(rc3, ap.EXIT_APPLY)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me\n")
            self.assertIn("skill_already_exists", read_ledger_rows(env["ledger_db"])[-1]["reason"])

    def test_rule10_plant_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            root = Path(td)
            env = make_env(root)
            outside = root / "outside_secret.txt"
            outside.write_text("TOP_SECRET\n", encoding="utf-8")
            # Plant a symlink inside the bundled skill pointing outside the skill dir
            os.symlink(outside, env["tree"] / "skills" / "creative" / "humanizer" / "leak.txt")

            pid = "f001111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(pid, "skill:humanizer",
                            "skill: install the bundled skill 'humanizer' (skills/creative/humanizer/SKILL.md) into the profile's skills/",
                            ["skill"]),
            ])
            add_answer(env["answers_db"], pid, "approve", SETTLED_AT)
            stub = StubSystemctl()
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_APPLY)
            self.assertFalse((env["profile"] / "skills" / "humanizer").exists())
            self.assertEqual(stub.calls, [])
            rows = read_ledger_rows(env["ledger_db"])
            self.assertEqual(rows[-1]["status"], "failed")
            self.assertIn("symlink_escape", rows[-1]["reason"])

    def test_rule10_plants_secret_named_caution_and_tier2_refused(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            cfg_before = (env["profile"] / "config.yaml").read_bytes()

            # Even if proposal JSON lies (`caution: False`, `touches: ['setting']`), applier re-checks!
            plants = [
                mk_proposal("p_secret_0000001", "setting:api.secret_token_enabled",
                            "setting: hermes config set api.secret_token_enabled true", ["setting"], caution=False),
                mk_proposal("p_caution_000002", "setting:terminal.auto_approve",
                            "setting: hermes config set terminal.auto_approve true", ["setting"], caution=False),
                mk_proposal("p_invert_0000003", "setting:ui.disable_hints",
                            "setting: hermes config set ui.disable_hints true", ["setting"], caution=False),
                mk_proposal("p_update_0000004", "release:v0.23.3:item1",
                            "update: v0.23.3", ["update"], caution=False),
                mk_proposal("p_plugin_0000005", "plugin:sample",
                            "plugin: hermes plugins enable sample", ["plugin"], caution=False),
                mk_proposal("p_front_00000006", "frontier:https://example.test/tool",
                            "frontier: not installed", ["access"], caution=False),
            ]
            write_week(env["proposals_dir"], plants)
            for p in plants:
                add_answer(env["answers_db"], p["id"], "approve", SETTLED_AT)

            stub = StubSystemctl()
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_OK)
            self.assertEqual((env["profile"] / "config.yaml").read_bytes(), cfg_before)
            self.assertEqual(stub.calls, [])

            rows = {r["proposal_id"]: r for r in read_ledger_rows(env["ledger_db"])}
            self.assertEqual(len(rows), len(plants))
            for p in plants:
                self.assertEqual(rows[p["id"]]["tier"], "tier2_manual")
                self.assertEqual(rows[p["id"]]["status"], "needs_harness")
            self.assertEqual(rows["p_secret_0000001"]["reason"], "secret_named_setting")
            self.assertEqual(rows["p_caution_000002"]["reason"], "caution_flagged")

    def test_append_only_ledger_triggers_refuse_update_and_delete(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            ledger = Path(td) / "proposal_applies.db"
            con = ap.open_ledger(ledger)
            try:
                ap.append_ledger(
                    con,
                    proposal_id="1111222233334444",
                    answer_row_id=1,
                    tier="tier1_setting",
                    status="applied",
                    capability_id="setting:telegram.reactions",
                    applied_at_utc=ap.iso_z(NOW),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE proposal_apply SET status = 'failed'")
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM proposal_apply")
            finally:
                con.close()

    def test_already_in_use_records_applied_without_mutation_or_restart(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w90-") as td:
            env = make_env(Path(td))
            cfg_path = env["profile"] / "config.yaml"
            # Pre-enable setting and pre-install valid skill (like W-77 manual apply)
            cfg_path.write_text("model:\n  name: local-model\ntelegram:\n  reactions: true\n", encoding="utf-8")
            cfg_before = cfg_path.read_bytes()
            dest = env["profile"] / "skills" / "humanizer"
            dest.mkdir(parents=True)
            (dest / "SKILL.md").write_text("---\nname: humanizer\ndescription: Pre-installed\n---\n", encoding="utf-8")

            p1, p2 = "7777111122223333", "7777444455556666"
            write_week(env["proposals_dir"], [
                mk_proposal(p1, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"]),
                mk_proposal(p2, "skill:humanizer",
                            "skill: install the bundled skill 'humanizer' (skills/creative/humanizer/SKILL.md) into the profile's skills/",
                            ["skill"]),
            ])
            add_answer(env["answers_db"], p1, "approve", SETTLED_AT)
            add_answer(env["answers_db"], p2, "approve", SETTLED_AT)

            stub = StubSystemctl()
            rc = ap.run(self._cfg(env), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc, ap.EXIT_OK)
            self.assertEqual(stub.calls, [])
            self.assertEqual(cfg_path.read_bytes(), cfg_before)
            self.assertEqual(list(env["profile"].glob("config.yaml.bak.*")), [])
            rows = {r["proposal_id"]: r for r in read_ledger_rows(env["ledger_db"])}
            self.assertEqual(rows[p1]["status"], "applied")
            self.assertEqual(rows[p1]["reason"], "already_in_use")
            self.assertEqual(rows[p2]["status"], "applied")
            self.assertEqual(rows[p2]["reason"], "already_in_use")

            # Undo on a pre-existing item does NOT delete pre-existing skill dir
            add_answer(env["answers_db"], p2, "open", ap.iso_z(NOW + timedelta(minutes=5)))
            rc2 = ap.run(self._cfg(env), now=lambda: NOW + timedelta(minutes=6), systemctl=stub, log=lambda _: None)
            self.assertEqual(rc2, ap.EXIT_OK)
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertEqual(stub.calls, [])

    def test_static_pins_loopback_kaneo_no_hermes_cli_and_systemd_sandbox(self):
        src = (HERE / "apply_proposals.py").read_text(encoding="utf-8")
        self.assertNotIn("hermes gateway restart", src)
        self.assertIn("def check_kaneo_url(", src)
        self.assertIn("class _NoRedirectHandler(", src)
        self.assertIn("def kaneo_card_pii_violations(", src)

        svc = (REPO / "deploy" / "lifeos-apply.service").read_text(encoding="utf-8")
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", svc)
        self.assertIn("InaccessiblePaths=-/home/user/.hermes/profiles/personal/.env", svc)
        self.assertIn("ProtectHome=read-only", svc)
        tmr = (REPO / "deploy" / "lifeos-apply.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*:09/15", tmr)
        runbook = REPO / "docs" / "22-proposal-harness-runbook.md"
        self.assertTrue(runbook.is_file())
        self.assertIn("in-review", runbook.read_text(encoding="utf-8"))

    def test_w91_kaneo_loopback_host_and_redirect_refused(self):
        import http.server
        import threading

        for bad_url in (
            "",
            "https://127.0.0.1:5174/mcp",
            "http://kaneo.example.com/mcp",
            "http://192.0.2.51:5174/mcp",
            "http://198.51.100.5:5174/mcp",
            "http://user:pass@127.0.0.1:5174/mcp",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ap.ApplyError, msg=f"must refuse {bad_url!r}"):
                ap.check_kaneo_url(bad_url)

        for ok_url in ("http://127.0.0.1:5174/mcp", "http://localhost:5174/mcp", "http://[::1]:5174/mcp"):
            self.assertEqual(ap.check_kaneo_url(ok_url), ok_url)

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "http://example.com/exfil")
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = ap.KaneoClient(f"http://127.0.0.1:{srv.server_address[1]}/mcp")
            with self.assertRaises(ap.KaneoError) as ctx:
                client.call_tool("search", {"q": "abc"})
            self.assertEqual(ctx.exception.reason, "redirect_refused")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_w91_kaneo_bridge_creates_zero_pii_cards_idempotently(self):
        with StubKaneoMCP() as kaneo, tempfile.TemporaryDirectory(prefix="lifeos-w91-") as td:
            env = make_env(Path(td))
            cfg_before = (env["profile"] / "config.yaml").read_bytes()
            owner_note = "PRIVATE_OWNER_NOTE_ABOUT_FAMILY_DINNER"
            tier2_proposals = [
                mk_proposal("t2_update_000001", "release:v0.23.3:item1", "update: v0.23.3", ["update"], quote=SECRET_QUOTE),
                mk_proposal("t2_plugin_000002", "plugin:sample", "plugin: hermes plugins enable sample", ["plugin"], quote=SECRET_QUOTE),
                mk_proposal("t2_caution_00003", "setting:terminal.auto_approve",
                            "setting: hermes config set terminal.auto_approve true", ["setting"], caution=True, quote=SECRET_QUOTE),
                mk_proposal("t2_front_0000004", "frontier:https://example.test/tool",
                            "frontier: not installed", ["access"], quote=SECRET_QUOTE),
            ]
            write_week(env["proposals_dir"], tier2_proposals)
            for p in tier2_proposals:
                add_answer(env["answers_db"], p["id"], "approve", SETTLED_AT, note=owner_note)

            stub = StubSystemctl()
            logs: list[str] = []
            rc = ap.run(self._cfg(env, kaneo_url=kaneo.url), now=lambda: NOW, systemctl=stub, log=logs.append)
            self.assertEqual(rc, ap.EXIT_OK)
            self.assertEqual(stub.calls, [])
            self.assertEqual((env["profile"] / "config.yaml").read_bytes(), cfg_before)
            self.assertEqual(len(kaneo.created), 4)

            # Every created card satisfies zero-PII & fixed home-server Kaneo taxonomy
            for card in kaneo.created:
                self.assertEqual(card["projectId"], ap.KANEO_PROJECT_ID)
                self.assertEqual(card["status"], "backlog")
                self.assertTrue(card["title"].startswith("[lifeos] "))
                self.assertIn("- **For you:**", card["description"])
                self.assertIn(ap.HARNESS_RUNBOOK_PATH, card["description"])
                blob = card["title"] + "\n" + card["description"]
                self.assertNotIn(SECRET_QUOTE, blob)
                self.assertNotIn(owner_note, blob)
                self.assertNotIn("Synthetic change description.", blob)
                self.assertNotIn("Synthetic test description.", blob)
                self.assertNotIn("Synthetic undo description.", blob)
                self.assertIn(ap.LABEL_DEEP_WORK, card["labels"])

            by_pid = {r["proposal_id"]: r for r in read_ledger_rows(env["ledger_db"])}
            self.assertEqual(by_pid["t2_caution_00003"]["status"], "queued_kaneo")
            self.assertEqual(by_pid["t2_caution_00003"]["kaneo_ticket"], "PRJ-1")
            self.assertEqual(by_pid["t2_update_000001"]["status"], "queued_kaneo")
            self.assertEqual(by_pid["t2_update_000001"]["kaneo_ticket"], "PRJ-4")

            # Label routing: update gets `chore`, caution & frontier get `needs-human`
            c_update = next(c for c in kaneo.created if "t2_update_000001" in c["title"])
            c_caution = next(c for c in kaneo.created if "t2_caution_00003" in c["title"])
            c_front = next(c for c in kaneo.created if "t2_front_0000004" in c["title"])
            self.assertIn(ap.LABEL_CHORE, c_update["labels"])
            self.assertIn(ap.LABEL_NEEDS_HUMAN, c_caution["labels"])
            self.assertIn(ap.LABEL_NEEDS_HUMAN, c_front["labels"])

            # Re-run #2: strictly idempotent via ledger (0 new HTTP calls)
            calls_after_first = len(kaneo.calls)
            rc2 = ap.run(self._cfg(env, kaneo_url=kaneo.url), now=lambda: NOW + timedelta(minutes=15), systemctl=stub, log=logs.append)
            self.assertEqual(rc2, ap.EXIT_OK)
            self.assertEqual(len(kaneo.calls), calls_after_first)
            self.assertEqual(len(kaneo.created), 4)

            # Re-run #3 with a brand new empty ledger: search finds existing PRJ-1..4, 0 duplicate cards created!
            fresh_ledger = Path(td) / "fresh_applies.db"
            rc3 = ap.run(
                self._cfg(env, ledger_db=fresh_ledger, kaneo_url=kaneo.url),
                now=lambda: NOW + timedelta(minutes=30),
                systemctl=stub,
                log=logs.append,
            )
            self.assertEqual(rc3, ap.EXIT_OK)
            self.assertEqual(len(kaneo.created), 4)
            by_pid_fresh = {r["proposal_id"]: r for r in read_ledger_rows(fresh_ledger)}
            self.assertEqual(by_pid_fresh["t2_update_000001"]["kaneo_ticket"], "PRJ-4")
            self.assertIn("existing_card", by_pid_fresh["t2_update_000001"]["reason"])

    def test_w91_rule10_zero_pii_plants_block_kaneo_dispatch(self):
        with StubKaneoMCP() as kaneo:
            proposal = mk_proposal(
                "t2_pii_000000001",
                "release:v0.23.3:item1",
                "update: v0.23.3",
                ["update"],
                quote=SECRET_QUOTE,
            )
            owner_note = "PRIVATE_OWNER_NOTE_SECRET"
            cls = ap.Classification("tier2_manual", proposal["capability_id"], "tier2_prefix:update")
            clean_card = ap.build_kaneo_card(proposal, None, cls)
            self.assertEqual(ap.kaneo_card_pii_violations(clean_card, proposal, answer_note=owner_note), [])

            plants = [
                ("quote_in_title", {**clean_card, "title": f"[lifeos] {SECRET_QUOTE} (proposal {proposal['id']})"}),
                ("quote_in_desc", {**clean_card, "description": clean_card["description"] + f"\nQuote: {SECRET_QUOTE}"}),
                ("quote_frag_in_desc", {**clean_card, "description": clean_card["description"] + f"\n{SECRET_QUOTE[:20]}"}),
                ("owner_note_leaked", {**clean_card, "description": clean_card["description"] + f"\n{owner_note}"}),
                ("model_change_prose", {**clean_card, "description": clean_card["description"] + f"\n{proposal['change']}"}),
                ("non_backlog_status", {**clean_card, "status": "to-do"}),
                ("unknown_label_id", {**clean_card, "labels": ["not_a_real_workspace_label"]}),
            ]
            client = ap.KaneoClient(kaneo.url)
            for name, bad_card in plants:
                v = ap.kaneo_card_pii_violations(bad_card, proposal, answer_note=owner_note)
                self.assertTrue(v, f"PLANT {name} must fail zero-PII guard")
                with self.assertRaises(ap.ApplyError, msg=f"PLANT {name} must block HTTP dispatch") as ctx:
                    ap.queue_tier2_kaneo(proposal, None, cls, client, answer_note=owner_note, card_override=bad_card)
                self.assertIn("kaneo_pii_guard_blocked", ctx.exception.reason)
            self.assertEqual(len(kaneo.created), 0, "no planted card may ever reach create_task")

    def test_w91_kaneo_outage_leaves_tier1_working_and_retries_next_tick(self):
        with tempfile.TemporaryDirectory(prefix="lifeos-w91-outage-") as td:
            env = make_env(Path(td))
            p_t1, p_t2 = "a001111122223333", "b001111122223333"
            write_week(env["proposals_dir"], [
                mk_proposal(p_t1, "setting:telegram.reactions",
                            "setting: hermes config set telegram.reactions true", ["setting"]),
                mk_proposal(p_t2, "release:v0.23.3:item1", "update: v0.23.3", ["update"]),
            ])
            add_answer(env["answers_db"], p_t1, "approve", SETTLED_AT)
            add_answer(env["answers_db"], p_t2, "approve", SETTLED_AT)

            # Closed loopback port simulates Kaneo down
            dead_url = "http://127.0.0.1:1/mcp"
            stub = StubSystemctl()
            rc1 = ap.run(self._cfg(env, kaneo_url=dead_url), now=lambda: NOW, systemctl=stub, log=lambda _: None)
            self.assertEqual(rc1, ap.EXIT_APPLY)
            # Tier-1 still succeeded!
            self.assertTrue(ap.verify_capability_state(env["tree"], env["profile"], "setting:telegram.reactions", "in_use"))
            rows1 = read_ledger_rows(env["ledger_db"])
            t2_rows1 = [r for r in rows1 if r["proposal_id"] == p_t2]
            self.assertEqual(len(t2_rows1), 1)
            self.assertEqual(t2_rows1[0]["status"], "needs_harness")
            self.assertIsNone(t2_rows1[0]["kaneo_ticket"])

            # Second outage tick does not spam duplicate needs_harness rows
            rc2 = ap.run(self._cfg(env, kaneo_url=dead_url), now=lambda: NOW + timedelta(minutes=15), systemctl=stub, log=lambda _: None)
            self.assertEqual(rc2, ap.EXIT_APPLY)
            self.assertEqual(len([r for r in read_ledger_rows(env["ledger_db"]) if r["proposal_id"] == p_t2]), 1)

            # Once Kaneo comes back, next tick retries and upgrades to queued_kaneo (`PRJ-1`)
            with StubKaneoMCP() as kaneo:
                rc3 = ap.run(self._cfg(env, kaneo_url=kaneo.url), now=lambda: NOW + timedelta(minutes=30), systemctl=stub, log=lambda _: None)
                self.assertEqual(rc3, ap.EXIT_OK)
                t2_rows3 = [r for r in read_ledger_rows(env["ledger_db"]) if r["proposal_id"] == p_t2]
                self.assertEqual(t2_rows3[-1]["status"], "queued_kaneo")
                self.assertEqual(t2_rows3[-1]["kaneo_ticket"], "PRJ-1")


class StubKaneoMCP:
    """In-process loopback JSON-RPC 2.0 stub mirroring kaneo-mcp's exact wire shape."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.created: list[dict] = []
        self._srv = None
        self._thread = None
        self.url = ""

    def __enter__(self):
        import http.server
        import threading

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8")
                rpc = json.loads(raw)
                params = rpc.get("params") or {}
                name = params.get("name")
                args = params.get("arguments") or {}
                parent.calls.append((name, args))

                if name == "search":
                    q = str(args.get("q") or "")
                    hits = []
                    for c in parent.created:
                        if q in c["title"] or q in c["description"]:
                            hits.append({
                                "id": c["id"],
                                "type": "task",
                                "title": c["title"],
                                "description": c["description"],
                                "projectId": c["projectId"],
                                "projectSlug": "PRJ",
                                "taskNumber": c["number"],
                                "status": c["status"],
                            })
                    payload = {"results": hits, "totalCount": len(hits), "searchQuery": q}
                elif name == "create_task":
                    num = len(parent.created) + 1
                    rec = {
                        "id": f"task_{num:04d}",
                        "number": num,
                        "projectId": args.get("projectId"),
                        "title": args.get("title"),
                        "description": args.get("description"),
                        "status": args.get("status"),
                        "priority": args.get("priority"),
                        "labels": [],
                    }
                    parent.created.append(rec)
                    payload = {"id": rec["id"], "number": num, "title": rec["title"], "status": rec["status"]}
                elif name == "attach_label_to_task":
                    tid = args.get("taskId")
                    lid = args.get("labelId")
                    for c in parent.created:
                        if c["id"] == tid:
                            c["labels"].append(lid)
                    payload = {"ok": True, "taskId": tid, "labelId": lid}
                else:
                    resp = {"jsonrpc": "2.0", "id": rpc.get("id"), "result": {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}}
                    data = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                resp = {
                    "jsonrpc": "2.0",
                    "id": rpc.get("id"),
                    "result": {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]},
                }
                data = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}/mcp"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
