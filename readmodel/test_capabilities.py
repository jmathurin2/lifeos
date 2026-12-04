"""Tests for capabilities.py -- what the installed Hermes can do that the profile does not use (W-59).

The local model is STUBBED and the "installed tree" and "profile" are SYNTHETIC: a throwaway directory with a
tiny `config_defaults.py`, example config, docs, plugins and skills, and a profile whose `.env` holds an invented
sentinel that must never be opened. No network beyond a refused loopback port; nothing under ~/.hermes is read.

    python3 readmodel/test_capabilities.py

Each guard is shown able to fail (AGENTS.md rule 10): `Plants` corrupts a built file four ways -- evidence that
does not resolve, a title with no verbatim source, a secret's value written, a setting that is on reported as off
-- and asserts `verify_record` names the item, then restores it and asserts the file is clean again. The
walk-counts are asserted too, so a check that looks at nothing cannot pass.

`Frontier` (W-61) does the same for Homelab's findings, from a SYNTHETIC frontier-watch folder: a passed finding is
not added, a finding without an id is dropped, and `FrontierPlants` plants each offender (a passed finding added, a
dropped finding, evidence that does not resolve, a title that is not the finding's own, a wrong state) and watches
`verify_record` name it.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asks  # noqa: E402
import capabilities as cap  # noqa: E402
import releases as rel  # noqa: E402

# W-60: a default release cache must never be the real one (a test never reads this box's state), and no test may
# reach the network: only the loopback refusal the model-outage tests use is let through.
cap.DEFAULT_RELEASES = Path("/nonexistent-lifeos-test/releases.json")
_REAL_CONNECT = socket.socket.connect


def _loopback_only(self, address, *a, **kw):
    if not (isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")):
        raise AssertionError(f"a test tried to reach {address[0] if isinstance(address, tuple) else address}")
    return _REAL_CONNECT(self, address, *a, **kw)


def setUpModule():
    socket.socket.connect = _loopback_only


def tearDownModule():
    socket.socket.connect = _REAL_CONNECT

SENTINEL_SECRET = "SENTINEL-SECRET-VALUE-9f3a1c"
SENTINEL_ENV = "SENTINEL-ENV-FILE-CONTENT-77b2"
BASE = "http://127.0.0.1:30000/v1"

DEFAULTS_SRC = '''"""synthetic"""
DEFAULT_CONFIG = {
    "model": "",
    "timeout": 30,
    "telegram": {
        "reactions": False,  # add eyes/check reactions to messages during processing
        "allowed_chats": "",
    },
    "discord": {
        # Reply inside a thread instead of the channel.
        "auto_thread": True,
        "reactions": True,  # discord reactions, on by default
    },
    "display": {
        "compact": False,
        "quiet": False,
    },
    "gateway": {
        "allow_all_users": False,  # let anybody talk to the bot
    },
    "legacy": {
        "disable_widgets": False,  # inverted: true means OFF
    },
    "api": {
        "token_echo": False,  # a secret-named switch
    },
    "mystery": {"flag": False},
    "weird": {"mode": None},
    "odd": {"setting": False},
    **{},
}
'''

EXAMPLE_SRC = """# Settings
#
# telegram:
#   reactions: true      # React to every message you send
#
# discord:
#   reactions: true      # Show processing reactions (default: true)
"""

DOCS_SRC = "# Config\n\n```yaml\ndisplay:\n  compact: false   # Print tool output on one line\n```\n"

PLUGIN_ALPHA = 'name: alpha\nversion: 1\ndescription: "Cleans up temporary files after a session ends."\nkind: standalone\n'
PLUGIN_BETA = 'name: beta\ndescription: "A backend."\nkind: backend\n'
PLUGIN_DELTA = 'name: delta\ndescription: "Mac only."\nplatforms:\n  - macos\n'


def skill(name, desc, platforms="[linux, macos]"):
    return f"---\nname: {name}\ndescription: {desc}\nplatforms: {platforms}\n---\n\nbody\n"


CONFIG = {"plugins": {"enabled": ["alpha", "hindsight"], "disabled": []},
          "skills": {"disabled": ["four"]},
          "telegram": {"reactions": False, "bot_token": SENTINEL_SECRET},
          "display": {"compact": True},
          "api": {"token_echo": False},
          "weird": {"mode": "x"},
          "odd": {"setting": "yes"}}


def make_world(root: Path, config=None):
    """(tree, profile) under root."""
    tree, prof = root / "tree", root / "profile"
    (tree / "hermes_cli").mkdir(parents=True)
    (tree / "hermes_cli" / "config_defaults.py").write_text(DEFAULTS_SRC)
    (tree / "cli-config.yaml.example").write_text(EXAMPLE_SRC)
    (tree / "website/docs/user-guide").mkdir(parents=True)
    (tree / "website/docs/user-guide/configuration.md").write_text(DOCS_SRC)
    for name, body in (("alpha", PLUGIN_ALPHA), ("beta", PLUGIN_BETA), ("delta", PLUGIN_DELTA)):
        (tree / "plugins" / name).mkdir(parents=True)
        (tree / "plugins" / name / "plugin.yaml").write_text(body)
    (tree / "plugins" / "gamma").mkdir()
    for rel, name, desc, plat in (("skills/cat/one", "one", "Plans the week from your calendar.", "[linux]"),
                                  ("skills/cat/two", "two", "Mac only skill.", "[macos]"),
                                  ("skills/cat/four", "four", "Tracks packages you are waiting for.", "[linux]"),
                                  ("optional-skills/cat/three", "three", "Reads your newsletters aloud.", "[linux, macos]")):
        (tree / rel).mkdir(parents=True)
        (tree / rel / "SKILL.md").write_text(skill(name, desc, plat))
    (prof / "skills/cat/one").mkdir(parents=True)
    (prof / "skills/cat/one/SKILL.md").write_text(skill("one", "SENTINEL profile skill body is never needed"))
    (prof / "skills/cat/four").mkdir(parents=True)
    (prof / "skills/cat/four/SKILL.md").write_text(skill("four", "installed but disabled"))
    (prof / "skills/.archive/old").mkdir(parents=True)
    (prof / "skills/.archive/old/SKILL.md").write_text(skill("archived", "x"))
    (prof / ".env").write_text(f"TELEGRAM_BOT_TOKEN={SENTINEL_ENV}\n")
    import yaml
    (prof / "config.yaml").write_text(yaml.safe_dump(config if config is not None else CONFIG))
    return tree, prof


def stub_chat(mode="good", calls=None):
    """A model that answers from the option text it is given."""
    def chat(base, key, model, messages):
        if calls is not None:
            calls.append(1)
        if mode == "outage":
            raise asks.AsksError("the model could not be reached (URLError)")
        user = messages[-1]["content"]
        out = []
        for m in re.finditer(r"=== OPTION (\d+) ===\n(.*?)(?=\n=== OPTION |\n</options>)", user, re.S):
            n, desc = int(m.group(1)), m.group(2).strip()
            first = desc.splitlines()[0] if desc else ""
            if mode == "bad_quote":
                out.append({"n": n, "title": "Something the owner would notice.", "quote": "this sentence is nowhere in the source"})
            elif mode == "empty":
                out.append({"n": n, "title": "", "quote": ""})
            elif mode == "junk":
                return "not json at all"
            else:
                out.append({"n": n, "title": f"You would notice: {first[:30]}.", "quote": first[:40]})
        return json.dumps({"items": out})
    return chat


def describe_stub(tree):
    return "v9.9.9-1-gabc123"


def healthy_yes(base, key):
    return True


def build_world(tree, prof, **kw):
    kw.setdefault("chat", stub_chat())
    kw.setdefault("healthy", healthy_yes)
    kw.setdefault("describe", describe_stub)
    return cap.build(tree, prof, base=BASE, key="k", model="local-model", **kw)


def by_id(rec):
    return {i["id"]: i for i in rec["items"]}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.tree, self.prof = make_world(self.root)

    def tearDown(self):
        self._tmp.cleanup()


class Parsing(Base):
    def test_defaults_boolean_leaves_with_their_comments(self):
        settings, stats = cap.parse_defaults(DEFAULTS_SRC)
        by = {s.path: s for s in settings}
        self.assertEqual(by["telegram.reactions"].default, False)
        self.assertIn("eyes/check reactions", by["telegram.reactions"].comment)
        self.assertEqual(by["discord.auto_thread"].comment, "Reply inside a thread instead of the channel.")
        self.assertEqual(by["discord.reactions"].default, True)
        self.assertEqual(by["display.compact"].comment, "")
        self.assertNotIn("model", by)                     # a string
        self.assertNotIn("timeout", by)                   # an int
        self.assertNotIn("weird.mode", by)                # None
        self.assertEqual(stats["splat"], 1)
        self.assertEqual(stats["not_boolean"], 4)         # model, timeout, allowed_chats, weird.mode
        self.assertEqual(by["telegram.reactions"].line, DEFAULTS_SRC.splitlines().index(
            '        "reactions": False,  # add eyes/check reactions to messages during processing') + 1)

    def test_a_description_follows_the_full_path_not_the_leaf(self):
        settings, _ = cap.parse_defaults(DEFAULTS_SRC)
        d = cap.setting_descriptions(self.tree, settings)
        self.assertIn("React to every message you send", d["telegram.reactions"])
        self.assertNotIn("Show processing reactions", d["telegram.reactions"])
        self.assertIn("Show processing reactions", d["discord.reactions"])
        self.assertNotIn("React to every message", d["discord.reactions"])
        self.assertIn("Print tool output on one line", d["display.compact"])     # from the docs' yaml block
        self.assertEqual(d["mystery.flag"], "")                                  # described nowhere

    def test_yaml_descriptions_prose_above_and_inline(self):
        got = cap.yaml_descriptions(["# Note about the thing", "thing:", "  on: true   # switches it", "", "other:", "  x: 1"])
        self.assertEqual(got["thing"], "Note about the thing")
        self.assertEqual(got["thing.on"], "switches it")
        self.assertNotIn("other.x", got)

    def test_markdown_only_reads_yaml_fences(self):
        got = cap.markdown_yaml_descriptions("a:\n  b: true # not in a fence\n```bash\nc:\n  d: 1 # shell\n```\n"
                                             "```yaml\ne:\n  f: true # in a fence\n```\n")
        self.assertEqual(list(got), ["e", "e.f"] if "e" in got else ["e.f"])
        self.assertEqual(got["e.f"], "in a fence")


class Building(Base):
    def test_states_sorts_and_how(self):
        rec, stats = build_world(self.tree, self.prof)
        it = by_id(rec)
        self.assertEqual(it["setting:telegram.reactions"]["state"], "available_off")     # off in the profile
        self.assertEqual(it["setting:discord.reactions"]["state"], "in_use")             # default on
        self.assertEqual(it["setting:display.compact"]["state"], "in_use")               # the profile turned it on
        self.assertEqual(it["setting:display.quiet"]["state"], "available_off")
        self.assertEqual(it["plugin:alpha"]["state"], "in_use")
        self.assertEqual(it["skill:one"]["state"], "in_use")
        self.assertEqual(it["skill:four"]["state"], "available_off")                      # installed but disabled
        self.assertIn("skills.disabled", it["skill:four"]["how"])
        self.assertEqual(it["skill:official/cat/three"]["state"], "available_off")
        self.assertEqual(it["skill:official/cat/three"]["how"], "skill: hermes skills install official/cat/three")
        self.assertEqual(it["setting:telegram.reactions"]["how"], "setting: hermes config set telegram.reactions true")
        self.assertEqual(it["plugin:alpha"]["how"], "plugin: hermes plugins enable alpha")
        for i in rec["items"]:
            self.assertEqual(i["source"], "installed")
            self.assertIn(i["state"], cap.STATES)
            self.assertEqual(i["how"].split(":")[0], i["sort"])      # W-62 maps `touches` from this prefix
        self.assertEqual(rec["counts"]["items"], len(rec["items"]))
        self.assertEqual(sum(rec["counts"]["by_state"].values()), len(rec["items"]))

    def test_what_is_left_out_is_counted(self):
        rec, stats = build_world(self.tree, self.prof)
        ids = set(by_id(rec))
        self.assertNotIn("plugin:beta", ids)                  # a backend is selected, not turned on
        self.assertNotIn("plugin:delta", ids)                 # macOS only
        self.assertNotIn("skill:two", ids)                    # macOS only
        self.assertNotIn("setting:legacy.disable_widgets", ids)   # on/off is inverted: ambiguous, so not claimed
        self.assertNotIn("setting:odd.setting", ids)          # the profile holds a string there: state unknown
        self.assertEqual(stats["settings_inverted"], 1)
        self.assertEqual(stats["settings_state_unknown"], 1)
        self.assertEqual(stats["plugins_not_opt_in"], 1)
        self.assertEqual(stats["plugins_not_linux"], 1)
        self.assertEqual(stats["plugin_dirs_without_manifest"], 1)
        self.assertEqual(stats["skills_not_linux"], 1)
        self.assertEqual(stats["dropped_evidence"], 0)

    def test_caution_and_secret_named_settings(self):
        rec, _ = build_world(self.tree, self.prof)
        it = by_id(rec)
        self.assertTrue(it["setting:gateway.allow_all_users"]["caution"])
        self.assertFalse(it["setting:telegram.reactions"]["caution"])
        tok = it["setting:api.token_echo"]
        self.assertTrue(tok["secret_named"])
        self.assertEqual(tok["state"], "available_off")                        # by name and state ...
        self.assertNotRegex(tok["how"], r"\btrue\b|\bfalse\b")                  # ... never by value
        self.assertFalse(it["setting:telegram.reactions"]["secret_named"])

    def test_clause_4_shape_the_file_records_what_it_came_from(self):
        rec, _ = build_world(self.tree, self.prof)
        self.assertEqual(rec["built_from"]["git_describe"], "v9.9.9-1-gabc123")
        cfg_bytes = (self.prof / "config.yaml").read_bytes()
        self.assertEqual(rec["built_from"]["config_sha256"], hashlib.sha256(cfg_bytes).hexdigest())
        self.assertEqual(by_id(rec)["setting:telegram.reactions"]["state"], "available_off")

    def test_an_empty_source_of_truth_fails_rather_than_passing(self):
        (self.tree / "hermes_cli" / "config_defaults.py").write_text("DEFAULT_CONFIG = {'a': 'b'}\n")
        with self.assertRaises(cap.CapError):
            cap.build_items(self.tree, self.prof)
        (self.tree / "hermes_cli" / "config_defaults.py").write_text("X = 1\n")
        with self.assertRaises(cap.CapError):
            cap.build_items(self.tree, self.prof)

    def test_an_item_whose_evidence_does_not_resolve_is_dropped(self):
        """The planted offender (W-59 clause 1): a path that is not there, a line that is not it, a key that is not on it."""
        items, stats, descs = cap.build_items(self.tree, self.prof)
        good = copy.deepcopy(items[0])
        plants = []
        for label, mutate in (("path", lambda e: e.update(path="nope/missing.py")),
                              ("line", lambda e: e.update(line=2)),
                              ("far line", lambda e: e.update(line=99999)),
                              ("key", lambda e: e.update(key="telegram.nothing_like_it")),
                              ("traversal", lambda e: e.update(path="../profile/config.yaml")),
                              ("env", lambda e: e.update(path="../profile/.env"))):
            bad = copy.deepcopy(good)
            bad["id"] = f"setting:plant-{label}"
            mutate(bad["evidence"])
            plants.append(bad)
        st = {"dropped_evidence": 0}
        index = {x.path: x.line for x in cap.parse_defaults(DEFAULTS_SRC)[0]}
        kept = cap.drop_unresolved([good] + plants, self.tree, index, st, {})
        self.assertEqual([i["id"] for i in kept], [good["id"]])
        self.assertEqual(st["dropped_evidence"], len(plants))

    def test_evidence_must_name_the_key_at_the_line_it_cites(self):
        settings, _ = cap.parse_defaults(DEFAULTS_SRC)
        line = {s.path: s.line for s in settings}
        ev = {"path": cap.DEFAULTS_PATH, "key": "telegram.reactions", "line": line["telegram.reactions"]}
        self.assertTrue(cap.evidence_resolves(self.tree, ev))
        self.assertFalse(cap.evidence_resolves(self.tree, {**ev, "line": line["discord.reactions"]}))   # same leaf, other path
        self.assertFalse(cap.evidence_resolves(self.tree, {**ev, "line": True}))
        self.assertFalse(cap.evidence_resolves(self.tree, None))

    def test_plugin_and_skill_evidence_that_names_the_wrong_line_is_dropped(self):
        """Only the leaf-on-the-line check guards a plugin or a skill (no defaults index covers them)."""
        items, _, _ = cap.build_items(self.tree, self.prof)
        by = {i["id"]: i for i in items}
        plug, sk = by["plugin:alpha"], by["skill:one"]
        self.assertTrue(cap.evidence_resolves(self.tree, plug["evidence"]))
        self.assertTrue(cap.evidence_resolves(self.tree, sk["evidence"]))
        for it in (plug, sk):
            ev = it["evidence"]
            self.assertFalse(cap.evidence_resolves(self.tree, {**ev, "line": ev["line"] + 1}), it["id"])   # a line without the key
            self.assertFalse(cap.evidence_resolves(self.tree, {**ev, "line": 99999}), it["id"])
            self.assertFalse(cap.evidence_resolves(self.tree, {**ev, "key": "nothing_like_it"}), it["id"])
        bad_plug, bad_sk = copy.deepcopy(plug), copy.deepcopy(sk)
        bad_plug["id"], bad_sk["id"] = "plugin:plant", "skill:plant"
        bad_plug["evidence"]["line"] += 1
        bad_sk["evidence"]["line"] += 1
        st = {"dropped_evidence": 0}
        kept = cap.drop_unresolved([plug, sk, bad_plug, bad_sk], self.tree, {}, st, {})
        self.assertEqual([i["id"] for i in kept], ["plugin:alpha", "skill:one"])
        self.assertEqual(st["dropped_evidence"], 2)

    def test_a_missing_source_folder_fails_rather_than_building_without_it(self):
        """Rule 10: a tree with no plugins/, skills/ or optional-skills/ must not exit 0 with those sorts silently absent."""
        import shutil
        for sub in ("plugins", "skills", "optional-skills"):
            tree, prof = make_world(self.root / f"no-{sub}")
            shutil.rmtree(tree / sub)
            with self.assertRaises(cap.CapError) as cm:
                cap.build_items(tree, prof)
            self.assertEqual(cm.exception.code, cap.EXIT_TREE, sub)
            self.assertIn(sub, cm.exception.reason)
            with self.assertRaises(cap.CapError):
                build_world(tree, prof)


class Titles(Base):
    def test_a_title_is_kept_only_with_a_verbatim_quote(self):
        rec, stats = build_world(self.tree, self.prof)
        it = by_id(rec)
        t = it["setting:telegram.reactions"]
        self.assertEqual(t["titled"], "model")
        self.assertTrue(t["title"].startswith("You would notice"))
        _, _, descs = cap.build_items(self.tree, self.prof)
        self.assertIn(t["quote"], descs["setting:telegram.reactions"])               # a verbatim span of the source
        self.assertEqual(stats["titled_by_model"] + stats["titled_by_name"], len(rec["items"]))

    def test_a_title_with_no_verbatim_source_is_not_kept(self):
        rec, stats = build_world(self.tree, self.prof, chat=stub_chat("bad_quote"))
        it = by_id(rec)
        self.assertEqual(it["setting:telegram.reactions"]["titled"], "name")
        self.assertEqual(it["setting:telegram.reactions"]["title"], "telegram.reactions")
        self.assertEqual(it["setting:telegram.reactions"]["quote"], "")
        self.assertGreater(stats["title_rejected"], 0)
        self.assertEqual(stats["titled_by_model"], 0)

    def test_an_undescribed_setting_keeps_its_name_and_is_never_asked_about(self):
        calls = []
        rec, stats = build_world(self.tree, self.prof, chat=stub_chat("good", calls))
        m = by_id(rec)["setting:mystery.flag"]
        self.assertTrue(m["undescribed"])
        self.assertEqual((m["title"], m["titled"], m["quote"]), ("mystery.flag", "name", ""))
        sent = []

        def spy(base, key, model, messages):
            sent.append(messages[-1]["content"])
            return stub_chat()(base, key, model, messages)
        build_world(self.tree, self.prof, chat=spy)
        self.assertNotIn("mystery", " ".join(sent))
        self.assertGreater(stats["undescribed"], 0)

    def test_an_empty_title_is_not_invented(self):
        rec, stats = build_world(self.tree, self.prof, chat=stub_chat("empty"))
        self.assertEqual(stats["titled_by_model"], 0)
        self.assertGreater(stats["title_empty"], 0)
        self.assertFalse(by_id(rec)["setting:telegram.reactions"]["undescribed"])      # described, just not titled

    def test_cached_titles_are_reused_only_while_the_description_is_unchanged(self):
        rec, _ = build_world(self.tree, self.prof)
        prev = by_id(rec)
        calls = []
        rec2, st2 = build_world(self.tree, self.prof, previous=prev, chat=stub_chat("good", calls))
        self.assertEqual(calls, [])
        self.assertEqual(st2["reused"], st2["titled_by_model"])
        (self.tree / "hermes_cli" / "config_defaults.py").write_text(
            DEFAULTS_SRC.replace("add eyes/check reactions to messages", "tell you at once that it is on it, with a mark on your message"))
        calls.clear()
        rec3, st3 = build_world(self.tree, self.prof, previous=prev, chat=stub_chat("good", calls))
        self.assertTrue(calls)
        self.assertLess(st3["reused"], st2["reused"])

    def test_an_outage_raises_and_a_junk_reply_falls_back_to_names(self):
        with self.assertRaises(cap.CapError) as ctx:
            build_world(self.tree, self.prof, healthy=lambda b, k: False)
        self.assertEqual(ctx.exception.code, cap.EXIT_LLM)
        with self.assertRaises(cap.CapError) as ctx:
            build_world(self.tree, self.prof, chat=stub_chat("outage"))
        self.assertEqual(ctx.exception.code, cap.EXIT_LLM)
        with self.assertRaises(cap.CapError):
            build_world(self.tree, self.prof, chat=stub_chat("junk"))

    def test_the_model_url_must_be_on_the_lan(self):
        with self.assertRaises(asks.AsksError):
            asks.check_llm_url("http://8.8.8.8:30000/v1")
        self.assertEqual(cap.asks.check_llm_url("http://127.0.0.1:30000/v1"), BASE)
        self.assertIs(cap.asks.llm_chat, asks.llm_chat)            # the client is asks.py's own, not a second one

    def test_the_prompt_carries_the_tree_text_and_nothing_about_the_owner(self):
        sent = []

        def spy(base, key, model, messages):
            sent.append(json.dumps(messages))
            return stub_chat()(base, key, model, messages)
        build_world(self.tree, self.prof, chat=spy)
        blob = " ".join(sent)
        self.assertIn("eyes/check reactions", blob)
        for forbidden in (SENTINEL_SECRET, SENTINEL_ENV, "SENTINEL profile skill body"):
            self.assertNotIn(forbidden, blob)


class NoSecrets(Base):
    def test_no_env_file_is_ever_opened_and_no_secret_reaches_the_file(self):
        opened = []

        def hook(event, args):
            if event == "open" and args and isinstance(args[0], str):
                opened.append(args[0])
        sys.addaudithook(hook)
        rec, _ = build_world(self.tree, self.prof)
        cap.verify_record(rec, self.tree, self.prof)
        self.assertTrue(any(p.endswith("config.yaml") for p in opened), "the audit hook saw nothing: the check is blind")
        self.assertEqual([p for p in opened if Path(p).name.startswith(".env") and str(self.root) in p], [])
        blob = json.dumps(rec)
        self.assertNotIn(SENTINEL_SECRET, blob)
        self.assertNotIn(SENTINEL_ENV, blob)
        self.assertNotIn("SENTINEL profile skill body", blob)

    def test_safe_read_refuses_an_env_file(self):
        for name in (".env", ".env.local", "prod.env"):
            (self.root / name).write_text(SENTINEL_ENV)
            with self.assertRaises(cap.CapError):
                cap.safe_read(self.root / name)
        self.assertFalse(cap.is_env_file(self.root / "config.yaml"))

    def test_secret_names(self):
        for n in ("api.token_echo", "x.apiKey", "a.secret", "b.password_hint"):
            self.assertTrue(cap.is_secret_name(n), n)
        self.assertFalse(cap.is_secret_name("telegram.reactions"))


class Currency(Base):
    def test_is_current_until_the_version_the_config_or_the_skills_move(self):
        rec, _ = build_world(self.tree, self.prof)
        out = self.root / "caps.json"
        cap.write_atomic(out, rec)
        self.assertEqual(cap.is_current(out, self.tree, self.prof, describe_stub), (True, ""))
        self.assertFalse(cap.is_current(out, self.tree, self.prof, lambda t: "v9.9.9-2-gfff")[0])
        (self.prof / "skills/cat/five").mkdir()
        (self.prof / "skills/cat/five/SKILL.md").write_text(skill("five", "x"))
        self.assertEqual(cap.is_current(out, self.tree, self.prof, describe_stub)[1], "skills_sha256 changed")
        (self.prof / "skills/cat/five/SKILL.md").unlink()
        self.assertTrue(cap.is_current(out, self.tree, self.prof, describe_stub)[0])
        with open(self.prof / "config.yaml", "a") as fh:
            fh.write("extra: 1\n")
        self.assertEqual(cap.is_current(out, self.tree, self.prof, describe_stub)[1], "config_sha256 changed")
        self.assertEqual(cap.is_current(self.root / "missing.json", self.tree, self.prof)[0], False)


class Plants(Base):
    """A guard must be shown able to fail (rule 10): corrupt a clean file, see `verify_record` name it, restore."""

    def setUp(self):
        super().setUp()
        self.rec, _ = build_world(self.tree, self.prof)

    def problems(self, rec):
        return cap.verify_record(rec, self.tree, self.prof)

    def test_the_clean_file_is_clean_and_the_walk_is_not_empty(self):
        problems, walked = self.problems(self.rec)
        self.assertEqual(problems, [])
        self.assertEqual(walked["items"], len(self.rec["items"]))
        for k in ("items", "evidence", "titles", "states", "secret_values"):
            self.assertGreater(walked[k], 0, k)

    def plant(self, mutate, expect):
        bad = copy.deepcopy(self.rec)
        mutate(by_id(bad))
        problems, _ = self.problems(bad)
        self.assertTrue(any(expect in p for p in problems), f"planted offender not noticed: {problems}")
        self.assertEqual(self.problems(self.rec)[0], [], "the original must stay clean (restore)")

    def test_plant_1_evidence_that_does_not_resolve(self):
        self.plant(lambda it: it["setting:telegram.reactions"]["evidence"].update(path="hermes_cli/gone.py"),
                   "setting:telegram.reactions: evidence does not resolve")
        self.plant(lambda it: it["setting:telegram.reactions"]["evidence"].update(line=3),
                   "setting:telegram.reactions: evidence does not resolve")

    def test_plant_2_a_title_with_no_verbatim_source(self):
        self.plant(lambda it: it["setting:telegram.reactions"].update(quote="a sentence the authors never wrote"),
                   "setting:telegram.reactions: title has no verbatim source")
        self.plant(lambda it: it["setting:telegram.reactions"].update(quote=""),
                   "setting:telegram.reactions: title has no verbatim source")
        self.plant(lambda it: it["setting:mystery.flag"].update(undescribed=False, titled="model", quote="invented meaning of it"),
                   "setting:mystery.flag")

    def test_plant_3_a_secrets_value_written(self):
        self.plant(lambda it: it["setting:api.token_echo"].update(how=f"setting: set it to {SENTINEL_SECRET}"),
                   "a value of a secret-named setting is in the file")
        self.plant(lambda it: it["setting:api.token_echo"].update(how="setting: hermes config set api.token_echo true"),
                   "a secret-named setting carries a value")

    def test_plant_4_a_setting_that_is_on_reported_as_off(self):
        self.plant(lambda it: it["setting:display.compact"].update(state="available_off"),
                   "setting:display.compact: state does not match the profile")
        self.plant(lambda it: it["setting:telegram.reactions"].update(state="in_use"),
                   "setting:telegram.reactions: state does not match the profile")
        self.plant(lambda it: it["plugin:alpha"].update(state="available_off"), "plugin:alpha: state does not match")

    def test_an_empty_or_blank_file_fails_rather_than_passing(self):
        self.assertTrue(self.problems({"items": []})[0])
        self.assertTrue(self.problems({})[0])
        rec = copy.deepcopy(self.rec)
        rec["built_from"] = {}
        self.assertTrue(any("built_from" in p for p in self.problems(rec)[0]))


class CommandLine(Base):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            extra = [] if "--frontier" in argv else ["--no-frontier"]      # a test never reads the real vault
            code = cap.main(["--tree", str(self.tree), "--profile", str(self.prof), *extra, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_no_titles_run_writes_checks_and_verifies(self):
        out = self.root / "caps.json"
        code, so, _ = self.run_main("--out", str(out), "--no-titles")
        self.assertEqual(code, 0, so)
        rec = json.loads(out.read_text())
        self.assertEqual({i["titled"] for i in rec["items"]}, {"name"})
        self.assertEqual(self.run_main("--out", str(out), "--check")[0], 0)
        self.assertEqual(self.run_main("--out", str(out), "--verify")[0], 0)
        self.assertIn("nothing to do", self.run_main("--out", str(out), "--no-titles")[1])
        with open(self.prof / "config.yaml", "a") as fh:
            fh.write("extra: 1\n")
        self.assertEqual(self.run_main("--out", str(out), "--check")[0], 1)
        self.assertEqual(self.run_main("--out", str(self.root / "none.json"), "--check")[0], 1)

    def test_an_outage_exits_3_and_leaves_an_existing_file_untouched(self):
        out = self.root / "caps.json"
        out.write_text(json.dumps({"items": [{"id": "keep-me"}], "v": 0}))
        before = out.read_bytes()
        code, _, err = self.run_main("--out", str(out), "--llm", "http://127.0.0.1:9/v1", "--force")
        self.assertEqual(code, cap.EXIT_LLM, err)
        self.assertEqual(out.read_bytes(), before)
        code, _, err = self.run_main("--out", str(self.root / "fresh.json"), "--llm", "http://127.0.0.1:9/v1")
        self.assertEqual(code, cap.EXIT_LLM)
        self.assertFalse((self.root / "fresh.json").exists())

    def test_a_tree_missing_a_source_folder_exits_4_and_writes_nothing(self):
        import shutil
        for sub in ("plugins", "skills", "optional-skills"):
            tree, prof = make_world(self.root / f"cli-no-{sub}")
            shutil.rmtree(tree / sub)
            out = self.root / f"{sub}.json"
            err, so = io.StringIO(), io.StringIO()
            with redirect_stdout(so), redirect_stderr(err):
                code = cap.main(["--tree", str(tree), "--profile", str(prof), "--out", str(out), "--no-frontier", "--no-titles"])
            self.assertEqual(code, cap.EXIT_TREE, sub)
            self.assertFalse(out.exists(), sub)

    def test_an_off_lan_model_is_refused(self):
        code, _, err = self.run_main("--out", str(self.root / "x.json"), "--llm", "http://8.8.8.8:30000/v1")
        self.assertEqual(code, cap.EXIT_ARGS)
        self.assertIn("LAN", err)

    def test_it_never_writes_inside_the_tree_or_the_profile(self):
        for target in (self.tree / "caps.json", self.prof / "caps.json", Path("~/.hermes/capabilities-test.json").expanduser()):
            code, _, _ = self.run_main("--out", str(target), "--no-titles")
            self.assertEqual(code, cap.EXIT_ARGS, target)
            self.assertFalse(target.exists())

    def test_the_command_prints_counts_and_ids_never_text(self):
        out = self.root / "caps.json"
        code, so, se = self.run_main("--out", str(out), "--no-titles")
        for forbidden in ("eyes/check", "Cleans up temporary", SENTINEL_SECRET, SENTINEL_ENV, "Plans the week"):
            self.assertNotIn(forbidden, so + se)


# --------------------------------------------------------------------------- #
# W-61: the frontier findings (a SYNTHETIC frontier-watch folder)
# --------------------------------------------------------------------------- #
U = "https://example.test/watch?v="
FINDINGS = {
    "scan_date": "2026-01-01", "status": "success", "items": [
        {"title": "Synthetic memory trick", "source": "youtube:synthetic_a", "url": U + "aaa1", "classification": "INFORMATIONAL",
         "cross_reference": {"tracked": False, "where": None, "classification": "POTENTIALLY_NEW"}},
        {"title": "Synthetic passed by title", "source": "blog:synthetic_b", "url": U + "bbb2",
         "cross_reference": {"tracked": False, "where": None}},
        {"title": "Synthetic passed by url", "source": "blog:synthetic_b", "url": U + "ccc3",
         "cross_reference": {"tracked": False, "where": None}},
        {"title": "Synthetic with no id at all", "source": "blog:synthetic_b",
         "cross_reference": {"tracked": False, "where": None}},
        {"title": "Synthetic with a blank id", "source": "blog:synthetic_b", "url": "   "},
        {"source": "blog:synthetic_b", "url": U + "ddd4"},
        {"title": "Synthetic queued by Homelab", "source": "youtube:synthetic_a", "url": U + "eee5",
         "cross_reference": {"tracked": True, "where": "queue", "match_type": "substring"}},
        {"title": "Synthetic memory trick again", "source": "youtube:synthetic_a", "url": U + "aaa1"},
        {"title": "Short", "source": "blog:synthetic_b", "url": U + "fff6"},
        {"title": "Synthetic marked passed by the scan", "source": "blog:synthetic_b", "url": U + "ggg7",
         "cross_reference": {"tracked": False, "where": "passed"}},
        {"title": "  Synthetic   spaced\ttitle ", "source": "x" * 200, "url": U + "hhh8"},
    ]}
PASSED = """---
tags: [synthetic]
---
# Passed

| Item | Reason | Date |
|------|--------|------|
| "Synthetic passed by title" (a synthetic video) | not relevant | 2026-01-01 |
| Some other thing: %sccc3 | url only | 2026-01-02 |
| Shortcut notes | the word Short sits inside this row | 2026-01-03 |
""" % U

FRONTIER_ADDED = {"frontier:" + U + k for k in ("aaa1", "eee5", "fff6", "hhh8")}


def make_frontier(root: Path, findings=None, passed=None) -> Path:
    d = root / "frontier-watch"
    d.mkdir(parents=True, exist_ok=True)
    (d / cap.FINDINGS_FILE).write_text(json.dumps(FINDINGS if findings is None else findings))
    (d / cap.PASSED_FILE).write_text(PASSED if passed is None else passed)
    return d


class Frontier(Base):
    def setUp(self):
        super().setUp()
        self.fr = make_frontier(self.root)

    def build(self, **kw):
        return build_world(self.tree, self.prof, frontier=self.fr, **kw)

    def test_a_passed_finding_is_not_added_and_the_url_is_the_id(self):
        rec, stats = self.build()
        got = {i["id"] for i in rec["items"] if i["source"] == "frontier"}
        self.assertEqual(got, FRONTIER_ADDED)
        self.assertNotIn("frontier:" + U + "bbb2", got)         # passed on: its title is a row of the passed list
        self.assertNotIn("frontier:" + U + "ccc3", got)         # passed on: its url is in the passed list
        self.assertNotIn("frontier:" + U + "ggg7", got)         # passed on: the scan itself says so
        self.assertIn("frontier:" + U + "fff6", got)            # "Short" is not inside "Shortcut notes"
        self.assertEqual(stats["frontier_passed"], 3)

    def test_a_finding_without_an_id_is_dropped_and_counted(self):
        rec, stats = self.build()
        titles = {i["title"] for i in rec["items"]}
        self.assertNotIn("Synthetic with no id at all", titles)
        self.assertNotIn("Synthetic with a blank id", titles)
        self.assertEqual(stats["frontier_no_id"], 2)
        self.assertEqual(stats["frontier_no_title"], 1)
        self.assertEqual(stats["frontier_duplicate"], 1)
        self.assertEqual(stats["frontier_read"], len(FINDINGS["items"]))
        self.assertEqual(stats["frontier_added"], len(FRONTIER_ADDED))
        self.assertEqual(stats["frontier_read"], stats["frontier_added"] + stats["frontier_passed"] + stats["frontier_no_id"]
                         + stats["frontier_no_title"] + stats["frontier_duplicate"])

    def test_shape_state_evidence_and_the_findings_own_title(self):
        rec, _ = self.build()
        both = {i["id"]: i for i in rec["items"]}
        it = both["frontier:" + U + "aaa1"]
        self.assertEqual((it["source"], it["state"], it["sort"]), ("frontier", "not_installed", "frontier"))
        self.assertEqual(it["title"], "Synthetic memory trick")                     # the finding's own title, no model
        self.assertEqual((it["titled"], it["quote"]), ("finding", ""))
        self.assertEqual(it["evidence"], {"path": cap.FRONTIER_FINDINGS_REL, "key": U + "aaa1", "row": 0})
        self.assertEqual(it["how"].split(":")[0], it["sort"])                       # W-62 maps `touches` from this prefix
        self.assertEqual(it["found_via"], "youtube:synthetic_a")
        self.assertEqual(both["frontier:" + U + "eee5"]["tracked_by"], "queue")
        self.assertEqual(both["frontier:" + U + "aaa1"]["tracked_by"], "")
        self.assertEqual(both["frontier:" + U + "hhh8"]["title"], "Synthetic spaced title")
        self.assertEqual(len(both["frontier:" + U + "hhh8"]["found_via"]), 80)
        self.assertEqual(rec["counts"]["by_state"]["not_installed"], len(FRONTIER_ADDED))
        self.assertEqual(rec["counts"]["by_sort"]["frontier"], len(FRONTIER_ADDED))
        self.assertEqual(sum(rec["counts"]["by_state"].values()), len(rec["items"]))

    def test_installed_items_are_untouched_and_no_model_is_asked_for_a_frontier_title(self):
        plain_calls, calls = [], []
        plain, _ = build_world(self.tree, self.prof, chat=stub_chat(calls=plain_calls))
        rec, _ = self.build(chat=stub_chat(calls=calls))
        self.assertEqual([i for i in rec["items"] if i["source"] == "installed"], plain["items"])
        self.assertGreater(len(plain_calls), 0)
        self.assertEqual(len(calls), len(plain_calls))                               # the frontier added no model call

    def test_no_frontier_means_none_added(self):
        rec, stats = build_world(self.tree, self.prof)
        self.assertEqual([i for i in rec["items"] if i["source"] == "frontier"], [])
        self.assertNotIn("frontier_read", stats)

    def test_an_empty_or_unreadable_source_fails_rather_than_adding_nothing_quietly(self):
        for findings in ({"items": []}, {"items": "x"}, []):
            d = make_frontier(self.root, findings=findings)
            with self.assertRaises(cap.CapError):
                build_world(self.tree, self.prof, frontier=d)
        d = make_frontier(self.root)
        (d / cap.FINDINGS_FILE).write_text("{not json")
        with self.assertRaises(cap.CapError):
            build_world(self.tree, self.prof, frontier=d)
        d = make_frontier(self.root)
        (d / cap.PASSED_FILE).unlink()                      # cannot tell what was passed on: must not add everything
        with self.assertRaises(cap.CapError):
            build_world(self.tree, self.prof, frontier=d)
        with self.assertRaises(cap.CapError):
            build_world(self.tree, self.prof, frontier=self.root / "nowhere")

    def test_currency_moves_with_the_frontier_notes(self):
        rec, _ = self.build()
        out = self.root / "caps.json"
        cap.write_atomic(out, rec)
        self.assertEqual(cap.is_current(out, self.tree, self.prof, describe_stub, self.fr), (True, ""))
        with open(self.fr / cap.PASSED_FILE, "a") as fh:
            fh.write("| Another synthetic row | x | 2026-01-04 |\n")
        self.assertEqual(cap.is_current(out, self.tree, self.prof, describe_stub, self.fr)[1], "frontier_sha256 changed")
        # a file built without the frontier is current while it is not asked for, and stale once it is
        plain, _ = build_world(self.tree, self.prof)
        cap.write_atomic(out, plain)
        self.assertTrue(cap.is_current(out, self.tree, self.prof, describe_stub)[0])
        self.assertFalse(cap.is_current(out, self.tree, self.prof, describe_stub, self.fr)[0])


class FrontierPlants(Base):
    """Each guard is shown able to fail (rule 10): plant the offender in a clean file, see it named, restore."""

    def setUp(self):
        super().setUp()
        self.fr = make_frontier(self.root)
        self.rec, _ = build_world(self.tree, self.prof, frontier=self.fr)

    def problems(self, rec, frontier="default"):
        return cap.verify_record(rec, self.tree, self.prof, self.fr if frontier == "default" else frontier)

    def plant(self, mutate, expect, rec_mutate=None):
        bad = copy.deepcopy(self.rec)
        mutate(by_id(bad))
        if rec_mutate:
            rec_mutate(bad)
        problems, _ = self.problems(bad)
        self.assertTrue(any(expect in p for p in problems), f"planted offender not noticed: {problems}")
        self.assertEqual(self.problems(self.rec)[0], [], "the original must stay clean (restore)")

    def test_the_clean_file_is_clean_and_the_frontier_walk_is_not_empty(self):
        problems, walked = self.problems(self.rec)
        self.assertEqual(problems, [])
        self.assertEqual(walked["frontier"], len(FRONTIER_ADDED))

    def test_plant_a_passed_finding_added(self):
        def add(rec):
            extra = copy.deepcopy(by_id(rec)["frontier:" + U + "aaa1"])
            extra.update(id="frontier:" + U + "bbb2", title="Synthetic passed by title",
                         evidence={"path": cap.FRONTIER_FINDINGS_REL, "key": U + "bbb2", "row": 1})
            rec["items"].append(extra)
        self.plant(lambda it: None, "frontier:" + U + "bbb2: Homelab passed on this finding", add)
        # the passed list itself grows: a finding that was fine becomes a problem, with no change to the file
        with open(self.fr / cap.PASSED_FILE, "a") as fh:
            fh.write("| Synthetic memory trick | now passed | 2026-02-01 |\n")
        self.assertTrue(any("aaa1: Homelab passed on this finding" in p for p in self.problems(self.rec)[0]))

    def test_plant_a_finding_dropped(self):
        self.plant(lambda it: None, "frontier:" + U + "eee5: a finding that was not passed on is missing",
                   lambda rec: rec.update(items=[i for i in rec["items"] if i["id"] != "frontier:" + U + "eee5"]))

    def test_plant_evidence_that_does_not_resolve(self):
        self.plant(lambda it: it["frontier:" + U + "aaa1"]["evidence"].update(row=5), "aaa1: evidence does not resolve")
        self.plant(lambda it: it["frontier:" + U + "aaa1"]["evidence"].update(path="elsewhere.json"), "aaa1: evidence does not resolve")
        self.plant(lambda it: it["frontier:" + U + "aaa1"]["evidence"].update(key=U + "zzz"), "aaa1: evidence does not resolve")
        self.plant(lambda it: it["frontier:" + U + "aaa1"]["evidence"].pop("row"), "aaa1: evidence does not resolve")

    def test_plant_a_title_that_is_not_the_findings_own(self):
        self.plant(lambda it: it["frontier:" + U + "aaa1"].update(title="A sentence somebody wrote"), "aaa1: title is not the finding's own")
        self.plant(lambda it: it["frontier:" + U + "aaa1"].update(titled="model", quote="x"), "aaa1: title is not the finding's own")

    def test_plant_the_wrong_state_or_source(self):
        self.plant(lambda it: it["frontier:" + U + "aaa1"].update(state="in_use"), "aaa1: bad source/state/sort")
        self.plant(lambda it: it["setting:telegram.reactions"].update(state="not_installed"),
                   "setting:telegram.reactions: bad source/state/sort")
        self.plant(lambda it: it["frontier:" + U + "aaa1"].update(source="installed"), "aaa1: bad source/state/sort")

    def test_frontier_items_without_a_source_to_check_them_against_is_a_problem_not_a_pass(self):
        problems, _ = self.problems(self.rec, frontier=None)
        self.assertTrue(any("no frontier source" in p for p in problems), problems)
        plain, _ = build_world(self.tree, self.prof)
        self.assertEqual(cap.verify_record(plain, self.tree, self.prof)[0], [])


class FrontierCommandLine(Base):
    def setUp(self):
        super().setUp()
        self.fr = make_frontier(self.root)
        self.out = self.root / "caps.json"

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cap.main(["--tree", str(self.tree), "--profile", str(self.prof), "--out", str(self.out), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_a_run_writes_checks_verifies_and_goes_stale_when_the_notes_move(self):
        code, so, se = self.run_main("--frontier", str(self.fr), "--no-titles")
        self.assertEqual(code, 0, so + se)
        rec = json.loads(self.out.read_text())
        self.assertEqual({i["id"] for i in rec["items"] if i["source"] == "frontier"}, FRONTIER_ADDED)
        self.assertIn("frontier_added=4", so)
        self.assertEqual(self.run_main("--frontier", str(self.fr), "--check")[0], 0)
        code, so, _ = self.run_main("--frontier", str(self.fr), "--verify")
        self.assertEqual(code, 0, so)
        self.assertIn(f"frontier {len(FRONTIER_ADDED)}", so)
        with open(self.fr / cap.PASSED_FILE, "a") as fh:
            fh.write("| Synthetic memory trick | x | 2026-02-01 |\n")
        self.assertEqual(self.run_main("--frontier", str(self.fr), "--check")[0], 1)
        self.assertEqual(self.run_main("--frontier", str(self.fr), "--verify")[0], 1)

    def test_a_named_frontier_that_is_missing_is_an_error_and_writes_nothing(self):
        code, _, err = self.run_main("--frontier", str(self.root / "nowhere"), "--no-titles")
        self.assertEqual(code, cap.EXIT_TREE, err)
        self.assertFalse(self.out.exists())

    def test_the_default_folder_missing_is_a_stated_status_and_present_but_empty_is_a_failure(self):
        saved = cap.DEFAULT_FRONTIER
        try:
            cap.DEFAULT_FRONTIER = self.root / "no-vault"
            code, so, se = self.run_main("--no-titles")                       # no --frontier, no --no-frontier
            self.assertEqual(code, 0, se)
            self.assertIn("STATUS", se)
            self.assertIn("not found", se)
            self.assertEqual([i for i in json.loads(self.out.read_text())["items"] if i["source"] == "frontier"], [])
            self.out.unlink()
            cap.DEFAULT_FRONTIER = self.root / "empty-folder"
            cap.DEFAULT_FRONTIER.mkdir()
            code, _, se = self.run_main("--no-titles")
            self.assertEqual(code, cap.EXIT_TREE, se)
            self.assertFalse(self.out.exists())
        finally:
            cap.DEFAULT_FRONTIER = saved

    def test_it_never_writes_inside_the_frontier_notes(self):
        self.out = self.fr / "caps.json"
        code, _, _ = self.run_main("--frontier", str(self.fr), "--no-titles")
        self.assertEqual(code, cap.EXIT_ARGS)
        self.assertFalse(self.out.exists())
        self.assertEqual(sorted(p.name for p in self.fr.iterdir()), sorted([cap.FINDINGS_FILE, cap.PASSED_FILE]))

    def test_the_command_prints_counts_and_ids_never_a_finding(self):
        _, so, se = self.run_main("--frontier", str(self.fr), "--no-titles")
        for forbidden in ("Synthetic memory trick", "Synthetic queued", "synthetic_a", "example.test", "Shortcut notes"):
            self.assertNotIn(forbidden, so + se)
        _, so, se = self.run_main("--frontier", str(self.fr), "--verify")
        for forbidden in ("Synthetic memory trick", "example.test"):
            self.assertNotIn(forbidden, so + se)


# --------------------------------------------------------------------------- #
# W-60: the release notes (a RECORDED answer of the public endpoint; the model is a stub)
# --------------------------------------------------------------------------- #
RECORDED = HERE / "fixtures" / "hermes_releases_recorded.json"
RNOW = datetime(2026, 11, 16, 22, 0, 0, tzinfo=timezone.utc)
INSTALLED = "v0.23.1-1-g61fa2277a6d"
Q_FALLBACK = "`hermes fallback check` for fallback-chain readiness"
Q_FORCE = "`hermes update --force` to stop gateways at once instead of draining"
Q_THREADS = "opt-in shared Telegram DM threads"
GOOD_QUOTES = (Q_FALLBACK, Q_FORCE, Q_THREADS)


def describe_installed(tree):
    return INSTALLED


def recorded_cache(installed="v0.23.1", extra=()):
    rows = json.loads(RECORDED.read_text(encoding="utf-8")) + list(extra)
    inst = rel.installed_version(installed)
    stable, seen = rel.fetch_releases("NousResearch", "hermes-agent", inst, get=lambda req: json.dumps(rows).encode())
    return rel.make_cache("NousResearch", "hermes-agent", inst, stable, seen, RNOW)


def release_chat(mode="good", calls=None, only_first_fails=False):
    """A model that splits release notes. It answers the options prompt too, so one stub serves a whole build."""
    plain = stub_chat("good")
    state = {"n": 0}

    def chat(base, key, model, messages):
        user = messages[-1]["content"]
        if "<notes>" not in user:
            return plain(base, key, model, messages)
        state["n"] += 1
        if calls is not None:
            calls.append(user)
        if mode == "outage" or (only_first_fails and state["n"] <= asks.ATTEMPTS):
            raise asks.AsksError("the model could not be reached (URLError)")
        if mode == "junk":
            return "not json at all"
        items = [{"title": f"You could use {q[:30]}.", "quote": q} for q in GOOD_QUOTES if q in user]
        if mode == "bad_quote":
            items.append({"title": "Something invented.", "quote": "this sentence is nowhere in the notes"})
            items.append({"title": "A paraphrase.", "quote": "adds a command that checks whether the fallback chain is ready"})
            items.append("not an object")
            items.append({"title": "", "quote": Q_FORCE})
        if mode == "dupes":
            items = items + items
        if mode == "snapped" and Q_FALLBACK in user:
            items = [{"title": "Snapped.", "quote": "**hermes fallback check** for fallback-chain readiness"}]
        return json.dumps({"items": items})
    return chat


def build_rel(tree, prof, cache, **kw):
    kw.setdefault("chat", release_chat())
    kw.setdefault("healthy", healthy_yes)
    kw.setdefault("describe", describe_installed)
    return cap.build(tree, prof, base=BASE, key="k", model="local-model", releases=cache, **kw)


def release_items_of(rec):
    return [i for i in rec["items"] if i["source"] == "release"]


class Releases(Base):
    def test_the_newer_stable_release_adds_items_with_a_verbatim_quote(self):
        cache = recorded_cache()
        calls = []
        rec, stats = build_rel(self.tree, self.prof, cache, chat=release_chat(calls=calls))
        items = release_items_of(rec)
        self.assertEqual(len(items), 3)
        body = cache["releases"][0]["body"]
        for it in items:
            self.assertEqual((it["source"], it["state"], it["sort"], it["how"]),
                             ("release", "needs_update", "release", "update: v0.23.2"))
            self.assertEqual(it["evidence"]["tag"], "v0.23.2")
            self.assertEqual(it["evidence"]["url"], "https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.2")
            self.assertIn(it["evidence"]["quote"], body)                             # verbatim
            self.assertEqual(it["quote"], it["evidence"]["quote"])
            self.assertEqual(it["titled"], "model")
            self.assertTrue(it["title"])
        self.assertEqual({i["evidence"]["quote"] for i in items}, set(GOOD_QUOTES))
        self.assertEqual((stats["release_seen"], stats["release_items_kept"], stats["release_items_dropped"]), (1, 3, 0))
        self.assertEqual(rec["counts"]["by_sort"]["release"], 3)
        self.assertEqual(rec["counts"]["by_state"]["needs_update"], 3)
        self.assertEqual(rec["releases"]["notes"][0]["tag"], "v0.23.2")
        self.assertTrue(rec["built_from"]["releases_sha256"])
        self.assertEqual(rec["releases"]["latest_stable"], "v0.23.2")
        self.assertTrue(calls and all("<notes>" in c for c in calls))
        self.assertEqual(cap.verify_record(rec, self.tree, self.prof, None, cache)[0], [])

    def test_the_installed_items_are_the_same_with_and_without_releases(self):
        plain, _ = build_world(self.tree, self.prof, describe=describe_installed)
        withrel, _ = build_rel(self.tree, self.prof, recorded_cache())
        self.assertEqual([i for i in withrel["items"] if i["source"] != "release"], plain["items"])

    def test_an_item_without_a_verbatim_quote_is_dropped_and_counted(self):
        cache = recorded_cache()
        rec, stats = build_rel(self.tree, self.prof, cache, chat=release_chat("bad_quote"))
        quotes = {i["evidence"]["quote"] for i in release_items_of(rec)}
        self.assertEqual(quotes, set(GOOD_QUOTES))                                   # none of the invented ones
        self.assertEqual(stats["release_rejected"], 2)                              # invented + paraphrase
        self.assertEqual(stats["release_invalid"], 2)                               # not an object, empty title
        self.assertEqual(stats["release_items_dropped"], 4)
        self.assertEqual(stats["release_items_kept"], 3)
        self.assertEqual(cap.verify_record(rec, self.tree, self.prof, None, cache)[0], [])

    def test_a_window_with_no_items_is_read_and_adds_nothing(self):
        def chat(b, k, m, msgs):
            if "<notes>" in msgs[-1]["content"]:
                return json.dumps({"items": []})
            return stub_chat()(b, k, m, msgs)
        rec, _ = build_rel(self.tree, self.prof, recorded_cache(), chat=chat)
        self.assertEqual(release_items_of(rec), [])
        self.assertEqual(rec["releases"]["notes"][0]["items"], 0)
        self.assertTrue(rec["releases"]["notes"][0]["complete"])

    def test_a_quote_that_differs_only_by_markdown_emphasis_is_stored_as_the_notes_own_text(self):
        cache = recorded_cache()
        rec, _ = build_rel(self.tree, self.prof, cache, chat=release_chat("snapped"))
        (it,) = release_items_of(rec)
        self.assertIn(it["evidence"]["quote"], cache["releases"][0]["body"])
        self.assertNotIn("**", it["evidence"]["quote"])

    def test_the_same_passage_is_not_listed_twice(self):
        rec, stats = build_rel(self.tree, self.prof, recorded_cache(), chat=release_chat("dupes"))
        self.assertEqual(len(release_items_of(rec)), 3)
        self.assertEqual(stats["release_duplicate"], 3)

    def test_a_release_candidate_in_the_cache_is_never_read_or_listed(self):
        cache = recorded_cache()
        cache["releases"] += [{"tag": "v0.24.0-rc1", "url": "u", "body": f"candidate notes {Q_FORCE}", "published_at": ""},
                              {"tag": "v0.24.0-beta.2", "url": "u", "body": Q_FORCE, "published_at": ""},
                              {"tag": "v0.23.3+canary.20261116T070005Z", "url": "u", "body": Q_FORCE, "published_at": ""}]
        calls = []
        rec, stats = build_rel(self.tree, self.prof, cache, chat=release_chat(calls=calls))
        self.assertEqual({i["evidence"]["tag"] for i in release_items_of(rec)}, {"v0.23.2"})
        self.assertEqual(stats["release_seen"], 1)
        self.assertFalse(any("candidate notes" in c for c in calls))
        self.assertEqual([n["tag"] for n in rec["releases"]["notes"]], ["v0.23.2"])

    def test_with_no_newer_stable_release_the_list_gains_nothing_and_the_model_is_not_asked(self):
        for installed in ("v0.23.2", "v0.23.2-3-gabc", "v0.24.0"):
            calls = []
            rec, stats = build_rel(self.tree, self.prof, recorded_cache("v0.23.1"), chat=release_chat(calls=calls),
                                   describe=lambda t, i=installed: i)
            self.assertEqual(release_items_of(rec), [], installed)
            self.assertEqual(stats["release_seen"], 0)
            self.assertEqual(calls, [], installed)
            self.assertEqual(rec["releases"]["notes"], [])

    def test_a_calendar_tagged_release_older_than_the_installed_one_is_not_newer(self):
        """v2026.9.24 > v0.23.1 as numbers, and it is two months OLDER: 12 such releases were 'newer' on 2026-11-16."""
        cache = recorded_cache()
        cache["installed_at"] = "2026-11-09T19:00:00-06:00"
        cache["releases"].append({"tag": "v2026.9.24", "url": "u", "published_at": "2026-09-24T10:09:38Z",
                                  "body": f"old calendar notes {Q_FORCE}"})
        calls = []
        rec, stats = build_rel(self.tree, self.prof, cache, chat=release_chat(calls=calls))
        self.assertEqual({i["evidence"]["tag"] for i in release_items_of(rec)}, {"v0.23.2"})
        self.assertFalse(any("old calendar notes" in c for c in calls))
        self.assertEqual(cap.verify_record(rec, self.tree, self.prof, None, cache)[0], [])

    def test_a_plain_release_is_newer_than_an_installed_calendar_tag(self):
        cache = recorded_cache()
        cache["installed_at"] = "2026-09-21T13:00:00-05:00"
        rec, _ = build_rel(self.tree, self.prof, cache, describe=lambda t: "v2026.9.21-1-gabc")
        self.assertEqual({i["evidence"]["tag"] for i in release_items_of(rec)}, {"v0.23.2"})

    def test_an_installed_version_that_cannot_be_read_adds_nothing(self):
        rec, stats = build_rel(self.tree, self.prof, recorded_cache(), describe=lambda t: "unknown")
        self.assertEqual(release_items_of(rec), [])
        self.assertEqual(rec["built_from"]["releases_sha256"], "")

    def test_no_cache_means_no_release_section_at_all(self):
        rec, _ = build_world(self.tree, self.prof, describe=describe_installed)
        self.assertNotIn("releases", rec)
        self.assertEqual(rec["built_from"]["releases_sha256"], "")
        self.assertEqual(rec["counts"]["by_sort"]["release"], 0)

    def test_the_model_being_down_writes_nothing(self):
        with self.assertRaises(cap.CapError) as cm:
            build_rel(self.tree, self.prof, recorded_cache(), healthy=lambda b, k: False)
        self.assertEqual(cm.exception.code, cap.EXIT_LLM)
        with self.assertRaises(cap.CapError) as cm:
            build_rel(self.tree, self.prof, recorded_cache(), chat=release_chat("outage"))
        self.assertEqual(cm.exception.code, cap.EXIT_LLM)
        with self.assertRaises(cap.CapError):
            build_rel(self.tree, self.prof, recorded_cache(), chat=release_chat("junk"))

    def test_notes_are_read_in_windows_and_a_window_that_fails_leaves_the_release_marked_partial(self):
        body = "\n".join(f"- line {i} " + "x" * 60 for i in range(400)) + f"\n{Q_FORCE}\n"
        cache = recorded_cache(extra=[{"tag_name": "v0.23.9", "name": "v0.23.9", "draft": False, "prerelease": False,
                                       "published_at": "2026-11-16T00:00:00Z", "body": body}])
        chunks = cap.split_notes(body)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= cap.RELEASE_CHUNK for c in chunks))
        self.assertEqual("\n".join(chunks).count("line 399"), 1)                    # nothing lost at the seams
        calls = []
        rec, stats = build_rel(self.tree, self.prof, cache, chat=release_chat(calls=calls, only_first_fails=True))
        self.assertEqual(stats["release_chunks_failed"], 1)
        note = {n["tag"]: n for n in rec["releases"]["notes"]}["v0.23.9"]
        self.assertFalse(note["complete"])
        path = self.root / "caps.json"
        cap.write_atomic(path, rec)
        ok, why = cap.is_current(path, self.tree, self.prof, describe=describe_installed, releases=cache)
        self.assertFalse(ok)
        self.assertIn("partly read", why)

    def test_a_release_already_read_is_not_asked_again(self):
        cache = recorded_cache()
        rec, _ = build_rel(self.tree, self.prof, cache)
        calls = []
        rec2, stats = build_rel(self.tree, self.prof, cache, chat=release_chat(calls=calls),
                                previous=by_id(rec), previous_notes=rec["releases"]["notes"])
        self.assertEqual(calls, [])
        self.assertEqual(stats["release_reused"], 3)
        self.assertEqual(release_items_of(rec2), release_items_of(rec))
        cache2 = recorded_cache()                                                    # the notes moved: asked again
        cache2["releases"][0]["body"] += "\n- one more line of notes"
        calls = []
        build_rel(self.tree, self.prof, cache2, chat=release_chat(calls=calls), previous=by_id(rec),
                  previous_notes=rec["releases"]["notes"])
        self.assertTrue(calls)

    def test_it_goes_stale_when_the_notes_or_the_installed_version_move(self):
        cache = recorded_cache()
        rec, _ = build_rel(self.tree, self.prof, cache)
        path = self.root / "caps.json"
        cap.write_atomic(path, rec)
        self.assertEqual(cap.is_current(path, self.tree, self.prof, describe=describe_installed, releases=cache), (True, ""))
        moved = copy.deepcopy(cache)
        moved["releases"][0]["body"] += " edited"
        self.assertEqual(cap.is_current(path, self.tree, self.prof, describe=describe_installed, releases=moved),
                         (False, "releases_sha256 changed"))
        again = copy.deepcopy(cache)
        again["fetched_at_utc"] = "2026-11-17T22:00:00Z"                            # only the check time moved
        self.assertTrue(cap.is_current(path, self.tree, self.prof, describe=describe_installed, releases=again)[0])
        self.assertFalse(cap.is_current(path, self.tree, self.prof, describe=lambda t: "v0.23.2", releases=cache)[0])
        self.assertFalse(cap.is_current(path, self.tree, self.prof, describe=describe_installed, releases=None)[0])

    def test_a_long_title_is_shortened(self):
        def chat(b, k, m, msgs):
            if "<notes>" in msgs[-1]["content"]:
                return json.dumps({"items": [{"title": "word " * 100, "quote": Q_FORCE}]})
            return stub_chat()(b, k, m, msgs)
        rec, _ = build_rel(self.tree, self.prof, recorded_cache(), chat=chat)
        (it,) = release_items_of(rec)
        self.assertLessEqual(len(it["title"]), asks.MAX_PROMPT)


class ReleasePlants(Base):
    """A built file is corrupted one way at a time; `verify_record` must name the item, and be clean again once restored."""

    def setUp(self):
        super().setUp()
        self.cache = recorded_cache()
        self.rec, _ = build_rel(self.tree, self.prof, self.cache)
        self.clean = copy.deepcopy(self.rec)

    def verify(self, cache="__own__"):
        return cap.verify_record(self.rec, self.tree, self.prof, None, self.cache if cache == "__own__" else cache)

    def first(self):
        return release_items_of(self.rec)[0]

    def plant(self, mutate, expect):
        probs, walked = self.verify()
        self.assertEqual(probs, [])
        self.assertEqual(walked["releases"], 3)                                     # the check looked at something
        mutate()
        probs, _ = self.verify()
        self.assertTrue(any(expect in p for p in probs), (expect, probs))
        self.rec = copy.deepcopy(self.clean)                                        # restored
        self.assertEqual(self.verify()[0], [])

    def test_a_quote_that_is_not_in_the_notes(self):
        def m():
            it = self.first()
            it["evidence"]["quote"] = it["quote"] = "this sentence is nowhere in the notes"
        self.plant(m, "quote is not verbatim")

    def test_a_quote_that_is_only_nearly_in_the_notes(self):
        def m():
            it = next(i for i in release_items_of(self.rec) if "`" in i["quote"])       # one with backticks to lose
            it["evidence"]["quote"] = it["quote"] = it["quote"].replace("`", "")
        self.plant(m, "quote is not verbatim")

    def test_a_release_that_is_not_in_the_cache(self):
        self.plant(lambda: self.first()["evidence"].__setitem__("tag", "v9.9.9"), "not a stable release newer")

    def test_a_release_candidate_counted_as_stable(self):
        def m():
            it = self.first()
            it["evidence"]["tag"] = "v0.24.0-rc1"
            it["how"] = "update: v0.24.0-rc1"
        self.plant(m, "not a stable release newer")
        # and a cache that itself holds the candidate does not make it one
        self.cache["releases"].append({"tag": "v0.24.0-rc1", "url": "u", "body": "x " + Q_FORCE, "published_at": ""})
        it = self.first()
        it["evidence"]["tag"] = "v0.24.0-rc1"
        self.assertTrue(any("not a stable release newer" in p for p in self.verify()[0]))

    def test_a_url_that_is_not_the_releases(self):
        self.plant(lambda: self.first()["evidence"].__setitem__("url", "https://example.invalid/x"), "evidence url")

    def test_a_wrong_state_or_how_or_sort(self):
        self.plant(lambda: self.first().__setitem__("state", "in_use"), "bad source/state/sort")
        self.plant(lambda: self.first().__setitem__("how", "hermes update"), "how is not update:")
        self.plant(lambda: self.first().__setitem__("sort", "setting"), "bad source/state/sort")

    def test_a_title_not_tied_to_its_quote(self):
        self.plant(lambda: self.first().__setitem__("titled", "name"), "title is not tied")
        self.plant(lambda: self.first().__setitem__("quote", "something else"), "title is not tied")

    def test_a_release_that_was_skipped_or_miscounted(self):
        def skipped():
            self.rec["releases"]["notes"] = []
            self.rec["items"] = [i for i in self.rec["items"] if i["source"] != "release"]
        self.plant(skipped, "not accounted for")
        self.plant(lambda: self.rec["releases"]["notes"][0].__setitem__("items", 7), "count of items is wrong")
        self.plant(lambda: self.rec["releases"]["notes"][0].__setitem__("body_sha256", "0" * 64), "not accounted for")

    def test_items_with_no_cache_to_check_against_are_a_problem(self):
        self.assertTrue(any("no release cache" in p for p in self.verify(cache=None)[0]))


class ReleaseCommandLine(Base):
    def setUp(self):
        super().setUp()
        self.out = self.root / "caps.json"
        self.cache_path = self.root / "releases.json"
        self.cache_path.write_text(json.dumps(recorded_cache()))

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cap.main(["--tree", str(self.tree), "--profile", str(self.prof), "--no-frontier", "--out", str(self.out), *argv])
        return code, out.getvalue(), err.getvalue()

    def git_tag(self, tag):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_SYSTEM": "/dev/null"}
        for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"], ["tag", tag]):
            subprocess.run(["git", "-C", str(self.tree), *args], check=True, capture_output=True, env=env)

    def test_a_rebuild_never_touches_the_network(self):
        saved = rel.http_get, rel._OPENER, rel.fetch_releases, rel.run

        def boom(*a, **kw):
            raise AssertionError("a rebuild reached for the network")
        cache = recorded_cache()                                                     # (built by the fetcher's own code)
        rel.http_get = rel.fetch_releases = rel.run = boom
        rel._OPENER = type("O", (), {"open": boom})()
        try:
            self.git_tag("v0.23.1")
            code, so, se = self.run_main("--releases", str(self.cache_path), "--no-titles")
            self.assertEqual(code, 0, so + se)
            rec, _ = build_rel(self.tree, self.prof, cache)
            self.assertTrue(release_items_of(rec))
        finally:
            rel.http_get, rel._OPENER, rel.fetch_releases, rel.run = saved

    def test_a_rebuild_with_no_cache_never_touches_the_network_either(self):
        """The no-cache path is the one that would be tempted to 'fetch it now': pin it too (validator, 2026-11-16)."""
        saved = rel.http_get, rel._OPENER, rel.fetch_releases, rel.run
        calls = []

        def boom(*a, **kw):
            calls.append(1)
            raise AssertionError("a rebuild with no release cache reached for the network")
        rel.http_get = rel.fetch_releases = rel.run = boom
        rel._OPENER = type("O", (), {"open": boom})()
        try:
            self.git_tag("v0.23.1")
            self.assertFalse(cap.DEFAULT_RELEASES.exists())                          # the default path really is absent
            for argv in ([], ["--check"], ["--verify"]):
                self.run_main(*argv, "--no-titles")
            code, so, se = self.run_main("--no-titles", "--force")
            self.assertEqual(code, 0, so + se)
            self.assertIn("STATUS no release cache yet", se)
            self.assertEqual(release_items_of(json.loads(self.out.read_text())), [])
        finally:
            rel.http_get, rel._OPENER, rel.fetch_releases, rel.run = saved
        self.assertEqual(calls, [])

    def test_installed_is_the_latest_is_stated_and_nothing_is_added(self):
        self.git_tag("v0.23.2")
        code, so, se = self.run_main("--releases", str(self.cache_path), "--no-titles")
        self.assertEqual(code, 0, so + se)
        self.assertIn("STATUS installed is the latest (v0.23.2, checked 2026-11-16T22:00:00Z)", se)
        self.assertEqual(release_items_of(json.loads(self.out.read_text())), [])

    def test_a_newer_release_with_the_model_unreachable_exits_3_and_leaves_the_file(self):
        self.git_tag("v0.23.1")
        self.out.write_text(json.dumps({"items": [{"id": "keep-me"}], "v": 0}))
        before = self.out.read_bytes()
        code, _, se = self.run_main("--releases", str(self.cache_path), "--llm", "http://127.0.0.1:9/v1", "--force")
        self.assertEqual(code, cap.EXIT_LLM, se)
        self.assertEqual(self.out.read_bytes(), before)

    def test_the_cache_is_checked_for_currency(self):
        self.git_tag("v0.23.1")
        self.assertEqual(self.run_main("--releases", str(self.cache_path), "--no-titles")[0], 0)
        self.assertEqual(self.run_main("--releases", str(self.cache_path), "--check")[0], 0)
        moved = json.loads(self.cache_path.read_text())
        moved["releases"][0]["body"] += " edited"
        self.cache_path.write_text(json.dumps(moved))
        self.assertEqual(self.run_main("--releases", str(self.cache_path), "--check")[0], 1)

    def test_a_missing_default_cache_is_a_stated_status_and_a_named_one_that_is_missing_is_an_error(self):
        code, so, se = self.run_main("--no-titles")
        self.assertEqual(code, 0, se)
        self.assertIn("STATUS no release cache yet", se)
        self.out.unlink()
        code, _, se = self.run_main("--releases", str(self.root / "nowhere.json"), "--no-titles")
        self.assertEqual(code, cap.EXIT_TREE, se)
        self.assertFalse(self.out.exists())

    def test_a_cache_that_is_not_a_cache_is_exit_4_and_writes_nothing(self):
        self.cache_path.write_text("[1, 2]")
        code, _, se = self.run_main("--releases", str(self.cache_path), "--no-titles")
        self.assertEqual(code, cap.EXIT_TREE, se)
        self.assertFalse(self.out.exists())

    def test_out_may_not_be_the_cache_and_no_releases_adds_none(self):
        self.out = self.cache_path
        before = self.cache_path.read_bytes()
        self.assertEqual(self.run_main("--releases", str(self.cache_path), "--no-titles")[0], cap.EXIT_ARGS)
        self.assertEqual(self.cache_path.read_bytes(), before)
        self.out = self.root / "caps.json"
        self.assertEqual(self.run_main("--no-releases", "--no-titles")[0], 0)
        self.assertNotIn("releases", json.loads(self.out.read_text()))

    def test_the_command_prints_counts_and_tags_never_notes(self):
        self.git_tag("v0.23.1")
        _, so, se = self.run_main("--releases", str(self.cache_path), "--no-titles")
        for forbidden in ("fallback check", "durable subagents", "update --force", "Patch release"):
            self.assertNotIn(forbidden, so + se)


if __name__ == "__main__":
    unittest.main(verbosity=1)
