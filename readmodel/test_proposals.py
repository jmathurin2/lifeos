"""Tests for proposals.py -- each week, at most three proposals, each tied to something that got in the way (W-62).

SYNTHETIC only. The friction.db is built here with friction.py's own schema and invented rows (slow answers, a
re-send, a failed job and corrections about a garden permit and a ferns watering); capabilities.json is an invented
list in the shape capabilities.py writes; the local model is a STUB. Nothing under ~/.hermes, no real friction row and
no real capability is read, and no network is touched.

    python3 readmodel/test_proposals.py

Each guard is shown able to fail (AGENTS.md rule 10). `scenario(mod)` runs whole weekly passes against the synthetic
world and returns a list of problems; `Plants` loads a copy of proposals.py with ONE fragment changed (an invented
friction id accepted, a non-verbatim quote kept, an in-use capability proposed, a fourth proposal, a padded empty
week, `touches` taken from the model, text printed) and asserts `scenario` turns red. `scenario` counts what it
walked, so a check that looked at nothing cannot pass.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asks  # noqa: E402
import friction  # noqa: E402
import proposals  # noqa: E402

SOURCE = (HERE / "proposals.py").read_text(encoding="utf-8")

NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)      # a Monday: ISO week 2026-W47


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def days_ago(d: float) -> str:
    return iso(NOW - timedelta(days=d))


# --------------------------------------------------------------------------- #
# the synthetic friction.db and capabilities.json
# --------------------------------------------------------------------------- #
Q1 = "No, I said Tuesday, not Thursday for the permit"
Q2 = "Water the ferns before noon, not after"
Q3 = "That used to work: the filter reminder"
SLOW_DAYS = [1, 2, 3, 3.5, 5, 6, 8, 9, 12]                        # nine, all inside 14 days
FRICTION = (
    [("slow_answer", f"telegram:{100 + i}", days_ago(d), None) for i, d in enumerate(SLOW_DAYS)]
    + [("slow_answer", "telegram:999", days_ago(20), None)]       # OLD: outside the 14-day window
    + [("resend", "telegram:200<-telegram:199", days_ago(1.2), None), ("resend", "telegram:210<-telegram:209", days_ago(6), None)]
    + [("job_failed", "job:fern-report@2026-11-15", days_ago(1), None)]
    + [("correction", "telegram:301", days_ago(2), Q1), ("correction", "telegram:302", days_ago(4), Q2),
       ("correction", "telegram:303", days_ago(7), Q3)]
)
SLOW = [friction.row_id(k, r) for k, r, _, _ in FRICTION if k == "slow_answer" and r != "telegram:999"]
OLD_ID = friction.row_id("slow_answer", "telegram:999")
RESEND = [friction.row_id(k, r) for k, r, _, _ in FRICTION if k == "resend"]
CORR = [friction.row_id(k, r) for k, r, _, _ in FRICTION if k == "correction"]
JOB = [friction.row_id(k, r) for k, r, _, _ in FRICTION if k == "job_failed"]

REACTIONS = "setting:telegram.reactions"
IN_USE = "setting:display.streaming"
PLUGIN = "plugin:quiet-notifier"
SKILL = "skill:optional/recaps"
FRONTIER = "frontier:https://example.invalid/some-tool"
UPDATE = "update:v9.9.9#1"
SECRET = "setting:telegram.bot_token_check"
UNDESCRIBED = "setting:ui.tint"
MYSTERY = "mystery:thing"


def cap(cid, title, state, how, **kw):
    sort = cid.split(":", 1)[0]
    it = {"id": cid, "title": title, "source": {"frontier": "frontier", "update": "release"}.get(sort, "installed"),
          "evidence": {"path": "x", "key": cid}, "state": state, "how": how, "sort": sort, "name": cid,
          "undescribed": False, "secret_named": False, "caution": False}
    it.update(kw)
    return it


CAPS = {
    "v": 1, "prompt_v": 1, "built_at_utc": "2026-11-16T09:00:00Z",
    "built_from": {"git_describe": "v9.9.0-1-gabcdef"},
    "items": [
        cap(REACTIONS, "Acknowledges a message with a reaction the moment it arrives.", "available_off",
            "setting: hermes config set telegram.reactions true"),
        cap(IN_USE, "Shows an answer as it is written.", "in_use", "setting: hermes config set display.streaming true"),
        cap(PLUGIN, "Holds back notices while a long answer is being written.", "available_off",
            "plugin: hermes plugins enable quiet-notifier"),
        cap(SKILL, "Writes a short recap of a long thread.", "available_off", "skill: hermes skills install official/optional/recaps"),
        cap(FRONTIER, "A tool that drafts replies from a voice note.", "not_installed",
            "frontier: not installed; a finding from Homelab's scan, see evidence", tracked_by=[]),
        cap(UPDATE, "Retries a failed scheduled job once by itself.", "needs_update", "update: v9.9.9"),
        cap(SECRET, "Lets the bot check its own sign-in.", "available_off", "setting: hermes config set telegram.bot_token_check true",
            secret_named=True, caution=True),
        cap(UNDESCRIBED, "ui.tint", "available_off", "setting: hermes config set ui.tint true", undescribed=True),
        cap(MYSTERY, "Does something nobody classified.", "available_off", "mystery: do something"),
    ],
}


def build_world(root: Path, *, with_friction: bool = True, caps: dict | None = None) -> proposals.Config:
    root.mkdir(parents=True, exist_ok=True)
    db = root / "friction.db"
    con = friction.open_store(db)
    if with_friction:
        friction.insert_rows(con, [friction.Row(k, r, o, q) for k, r, o, q in FRICTION], NOW)
    con.close()
    (root / "friction.status").write_text(json.dumps({"v": 1, "at_utc": iso(NOW - timedelta(hours=9)),
                                                      "skipped": {"ask_wrong": "answers.db: unreadable"}}), encoding="utf-8")
    cpath = root / "capabilities.json"
    cpath.write_text(json.dumps(caps or CAPS), encoding="utf-8")
    return proposals.Config(friction_db=db, capabilities=cpath, out_dir=root / "out" / "proposals",
                            llm="http://127.0.0.1:1/v1", model="stub", key="k")


GOOD_CHANGE = "Turn on message reactions so each message is acknowledged at once."
GOOD_TEST = "Next week, count how often a message is sent twice within two minutes."
GOOD_UNDO = "Set telegram.reactions back to false."


def prop(ids, cid=REACTIONS, quote=None, **kw):
    p = {"friction_ids": ids, "quote": quote, "capability_id": cid,
         "change": GOOD_CHANGE, "test": GOOD_TEST, "undo": GOOD_UNDO}
    p.update(kw)
    return p


class Stub:
    """The local model: returns `reply` (a list, or a callable of the messages) and counts its calls."""

    def __init__(self, reply):
        self.reply, self.calls, self.last = reply, 0, None

    def __call__(self, base, key, model, messages):
        self.calls += 1
        self.last = messages
        r = self.reply(messages) if callable(self.reply) else self.reply
        return r if isinstance(r, str) else json.dumps({"proposals": r})


def go(mod, reply, *, root: Path, with_friction=True, caps=None, suppressed=frozenset(), healthy=True, check=lambda p: 0,
       build=lambda p: 0):
    cfg = build_world(root, with_friction=with_friction, caps=caps)
    stub = reply if isinstance(reply, Stub) else Stub(reply)
    lines: list[str] = []
    code = mod.run(cfg, chat=stub, healthy=lambda *a: healthy, log=lines.append, now=lambda: NOW, check=check,
                   build=build, suppressed=suppressed)
    wf = mod.week_file(cfg.out_dir, NOW)
    week = json.loads(wf.read_text(encoding="utf-8")) if wf.exists() else None
    st_path = mod.sidecar(cfg.out_dir, "status")
    status = json.loads(st_path.read_text(encoding="utf-8")) if st_path.exists() else None
    return code, week, status, lines, stub, cfg


# --------------------------------------------------------------------------- #
# the whole-pass scenario every plant is run against
# --------------------------------------------------------------------------- #
WALKED: dict = {}


def scenario(mod) -> list[str]:
    """Run the weekly pass over the synthetic world; return a list of problems (empty = every guard held)."""
    problems: list[str] = []
    walked = {"passes": 0, "survivors": 0, "drops": 0}

    def one(reply, **kw):
        with tempfile.TemporaryDirectory() as td:
            res = go(mod, reply, root=Path(td), **kw)
        walked["passes"] += 1
        return res

    def props(res):
        return (res[1] or {}).get("proposals", [])

    # 1. the expected proposal survives, with everything set by code
    code, week, status, lines, stub, _ = one([prop(SLOW[:3])])
    ps = props((code, week))
    walked["survivors"] += len(ps)
    if code != 0 or len(ps) != 1:
        problems.append(f"good proposal: exit {code}, {len(ps)} survivors")
    else:
        p = ps[0]
        want = {"id": mod.proposal_id("slow_answer", REACTIONS), "kind": "slow_answer", "count": 9, "quote": None,
                "capability_id": REACTIONS, "touches": ["setting"], "caution": False, "friction_ids": SLOW[:3],
                "capability_state": "available_off", "first_at_utc": days_ago(12), "last_at_utc": days_ago(1),
                "change": GOOD_CHANGE, "test": GOOD_TEST, "undo": GOOD_UNDO}
        for k, v in want.items():
            if p.get(k) != v:
                problems.append(f"good proposal: {k} is {p.get(k)!r}, wanted {v!r}")
    if status is not None and (status.get("produced") != 1 or status["dropped"].get("friction_id_unknown")):
        problems.append("good proposal: the status counts are off")

    # 2. an invented friction id, and an id older than 14 days: dropped, counted
    for label, ids in (("invented id", ["deadbeefdeadbeef", SLOW[0]]), ("id older than 14 days", [OLD_ID])):
        res = one([prop(ids)])
        walked["drops"] += 1
        if props(res):
            problems.append(f"{label}: a proposal survived")
        if (res[2] or {}).get("dropped", {}).get("friction_id_unknown") != 1:
            problems.append(f"{label}: not counted as friction_id_unknown")

    # 3. quotes: non-verbatim dropped; verbatim kept; none on a correction is filled by code; any on a rule kind dropped
    res = one([prop(CORR[:1], quote="Nothing like this was ever written by him")])
    walked["drops"] += 1
    if props(res) or (res[2] or {}).get("dropped", {}).get("quote_not_verbatim") != 1:
        problems.append("non-verbatim quote: kept or not counted")
    res = one([prop(CORR[:1], quote="said Tuesday, not Thursday")])
    walked["survivors"] += len(props(res))
    if len(props(res)) != 1 or props(res)[0]["quote"] != "said Tuesday, not Thursday" or props(res)[0]["quote"] not in Q1:
        problems.append("verbatim quote: dropped or changed")
    res = one([prop(CORR[1:2], quote=None)])
    walked["survivors"] += len(props(res))
    if len(props(res)) != 1 or props(res)[0]["quote"] != Q2:
        problems.append("correction without a quote: not filled from the cited row")
    res = one([prop(SLOW[:2], quote="the answer was slow again")])
    walked["drops"] += 1
    if props(res) or (res[2] or {}).get("dropped", {}).get("quote_not_verbatim") != 1:
        problems.append("a quote on a rule-found kind: kept")

    # 4. a capability already in use
    res = one([prop(SLOW[:2], cid=IN_USE)])
    walked["drops"] += 1
    if props(res) or (res[2] or {}).get("dropped", {}).get("capability_in_use") != 1:
        problems.append("capability in use: proposed or not counted")

    # 5. a fourth proposal: four valid, three kept, in the model's order
    four = [prop(SLOW[:2], REACTIONS), prop(SLOW[:2], PLUGIN), prop(RESEND, REACTIONS), prop(JOB, UPDATE)]
    res = one(four)
    ps = props(res)
    walked["survivors"] += len(ps)
    if len(ps) != 3:
        problems.append(f"fourth proposal: {len(ps)} survived, wanted exactly 3")
    elif [p["capability_id"] for p in ps] != [REACTIONS, PLUGIN, REACTIONS] or (res[2] or {}).get("dropped", {}).get("over_limit") != 1:
        problems.append("fourth proposal: the wrong three kept or the fourth not counted")
    if (res[1] or {}).get("proposals") is not None and len(props(res)) > proposals.MAX_PROPOSALS:
        problems.append("fourth proposal: more than MAX_PROPOSALS written")

    # 6. an empty week is not padded
    stub = Stub([prop(SLOW[:2]), prop(RESEND, PLUGIN), prop(JOB, UPDATE)])        # a model that would happily fill it
    res = one(stub, with_friction=False)
    if props(res) or stub.calls != 0:
        problems.append(f"empty week: {len(props(res))} proposals, model asked {stub.calls} time(s)")
    if "nothing got in the way" not in ((res[1] or {}).get("line") or ""):
        problems.append("empty week: the line does not say nothing got in the way")
    res = one([])                                                                   # friction, nothing fits
    if props(res):
        problems.append(f"week with friction and no fitting capability: {len(props(res))} proposals (padded)")
    if "9 slow answers" not in ((res[1] or {}).get("line") or "") or "nothing that fits" not in ((res[1] or {}).get("line") or ""):
        problems.append(f"no fitting capability: the line says {(res[1] or {}).get('line')!r}")
    res = one([prop(["0000000000000001"]), prop(["0000000000000002"]), prop(["0000000000000003"])])
    if props(res):
        problems.append("a model answer that is all invented: padded")

    # 7. `touches` comes from the table by `how`, never from the model
    res = one([prop(SLOW[:2], touches=["spend", "job"], touch="spend")])
    ps = props(res)
    if len(ps) != 1 or ps[0]["touches"] != ["setting"]:
        problems.append(f"touches from the model: got {ps[0]['touches'] if ps else 'no proposal'}")
    res = one([prop(SLOW[:2], FRONTIER, touches=["setting"])])
    if len(props(res)) != 1 or props(res)[0]["touches"] != ["access"]:
        problems.append("a frontier capability does not touch `access`")

    # 8. nothing printed or written to the status is text
    with tempfile.TemporaryDirectory() as td:
        code, week, status, lines, _, _ = go(mod, [prop(CORR[:1], quote="said Tuesday, not Thursday"), prop(SLOW[:3])], root=Path(td))
    walked["passes"] += 1
    blob = "\n".join(lines) + json.dumps(status)
    for needle in (Q1, Q2, Q3, "said Tuesday", GOOD_CHANGE, GOOD_TEST, GOOD_UNDO, "acknowledged"):
        if needle in blob:
            problems.append(f"text leaked to the log or the status: {needle[:20]!r}")
    WALKED.update(walked)
    if walked["survivors"] < 5 or walked["drops"] < 5:
        problems.append(f"the scenario walked too little: {walked}")
    return problems


def planted(*pairs: tuple[str, str]) -> types.ModuleType:
    src = SOURCE
    for old, new in pairs:
        assert src.count(old) == 1, f"plant {old!r} matched {src.count(old)} times, wanted 1"
        src = src.replace(old, new)
    mod = types.ModuleType("proposals_planted")
    mod.__file__ = str(HERE / "proposals.py")
    sys.modules["proposals_planted"] = mod
    exec(compile(src, "proposals_planted.py", "exec"), mod.__dict__)
    return mod


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
class Baseline(unittest.TestCase):
    def test_the_scenario_is_green_on_the_real_code(self):
        self.assertEqual(scenario(proposals), [])
        self.assertGreaterEqual(WALKED["passes"], 12)                      # it walked something

    def test_the_prompt_offers_only_what_could_be_proposed(self):
        stub = Stub([])
        with tempfile.TemporaryDirectory() as td:
            go(proposals, stub, root=Path(td))
        body = stub.last[1]["content"]
        self.assertIn(REACTIONS, body)
        self.assertNotIn(IN_USE, body)                                      # in use: nothing to propose
        self.assertNotIn(UNDESCRIBED, body)                                 # the tree says nothing about it
        self.assertIn(SLOW[0], body)
        self.assertNotIn(OLD_ID, body)                                      # outside the window
        self.assertIn(Q1, body)                                             # the owner's words go to the LOCAL model only
        self.assertIn("ask_wrong", body.split("<not_measured>")[1])         # the friction log said it did not measure it

    def test_the_file_shape_w63_reads(self):
        with tempfile.TemporaryDirectory() as td:
            code, week, status, _, _, cfg = go(proposals, [prop(CORR[:1], quote="said Tuesday, not Thursday")], root=Path(td))
            self.assertEqual(code, 0)
            self.assertEqual(week["v"], 1)
            self.assertEqual(week["week"], "2026-W47")
            self.assertEqual(cfg.out_dir.joinpath("2026-W47.json").name, "2026-W47.json")
            self.assertEqual(set(week["friction_counts"]), set(friction.KINDS))
            self.assertEqual(week["friction_counts"]["slow_answer"], 9)       # the 20-day-old row is not counted
            self.assertEqual(week["friction_counts"]["ask_back"], 0)          # a kind with no rows is 0
            self.assertEqual(week["not_measured"], {"ask_wrong": "answers.db: unreadable"})
            self.assertEqual(week["capabilities"]["git_describe"], "v9.9.0-1-gabcdef")
            self.assertEqual(sorted(week["proposals"][0]), sorted([
                "id", "kind", "count", "first_at_utc", "last_at_utc", "friction_ids", "quote", "capability_id",
                "capability_title", "capability_state", "capability_source", "how", "touches", "caution", "change",
                "test", "undo"]))
            self.assertEqual(proposals.load_week(proposals.week_file(cfg.out_dir, NOW)), week)
            self.assertEqual(proposals.latest_week(cfg.out_dir), cfg.out_dir / "2026-W47.json")
            self.assertEqual(proposals.read_status(proposals.sidecar(cfg.out_dir, "status"))["produced"], 1)
            self.assertTrue(proposals.sidecar(cfg.out_dir, "status").parent == cfg.out_dir.parent)

    def test_the_id_is_stable_across_weeks_and_wording(self):
        a = proposals.proposal_id("slow_answer", REACTIONS)
        self.assertEqual(a, proposals.proposal_id("slow_answer", REACTIONS))
        self.assertNotEqual(a, proposals.proposal_id("resend", REACTIONS))
        self.assertNotEqual(a, proposals.proposal_id("slow_answer", PLUGIN))
        with tempfile.TemporaryDirectory() as td:
            r1 = go(proposals, [prop(SLOW[:2])], root=Path(td))
            r2 = go(proposals, [prop(SLOW[2:5], change="Switch on the acknowledgement reaction for every message.")],
                    root=Path(td) / "again")
        self.assertEqual(r1[1]["proposals"][0]["id"], r2[1]["proposals"][0]["id"])

    def test_the_touches_table(self):
        for cid, want in ((REACTIONS, ["setting"]), (PLUGIN, ["plugin"]), (SKILL, ["skill"]), (UPDATE, ["update"]),
                          (FRONTIER, ["access"]), (SECRET, ["setting", "access"]), (MYSTERY, None)):
            item = next(i for i in CAPS["items"] if i["id"] == cid)
            self.assertEqual(proposals.touches_for(item), want, cid)
        self.assertEqual(proposals.touches_for({"how": "nothing here"}), None)
        self.assertTrue(set(proposals.TOUCHES_BY_PREFIX.values()) <= set(proposals.TOUCHES))

    def test_each_other_guard_counts_what_it_drops(self):
        rows = friction.recent(self._db(), 14, NOW)
        items = CAPS["items"]

        def chk(p, **kw):
            return proposals.check_proposals([p], rows, items, **kw)

        for label, p, guard in (
            ("not an object", "a string", "not_object"),
            ("no ids", prop([]), "friction_id_unknown"),
            ("ids not a list", prop(SLOW[0]), "friction_id_unknown"),
            ("two kinds", prop([SLOW[0], CORR[0]]), "mixed_kinds"),
            ("unknown capability", prop(SLOW[:1], "setting:no.such.thing"), "capability_unknown"),
            ("undescribed", prop(SLOW[:1], UNDESCRIBED), "capability_not_offered"),
            ("unknown `how` prefix", prop(SLOW[:1], MYSTERY), "unknown_how"),
            ("change not a string", prop(SLOW[:1], change=7), "bad_text"),
            ("test too short", prop(SLOW[:1], test="ok"), "bad_text"),
            ("undo too long", prop(SLOW[:1], undo="x" * 400), "bad_text"),
        ):
            kept, dropped = chk(p)
            self.assertEqual(kept, [], label)
            self.assertEqual(dropped[guard], 1, label)
            self.assertEqual(sum(dropped.values()), 1, label)
        kept, dropped = proposals.check_proposals([prop(SLOW[:1]), prop(SLOW[1:3])], rows, items)
        self.assertEqual((len(kept), dropped["duplicate"]), (1, 1))             # same (kind, capability) twice
        pid = proposals.proposal_id("slow_answer", REACTIONS)
        kept, dropped = chk(prop(SLOW[:1]), suppressed={pid})
        self.assertEqual((kept, dropped["answered"]), ([], 1))                  # W-63's respect rules plug in here
        kept, _ = chk(prop(SLOW[:1], SECRET))
        self.assertEqual(kept[0]["touches"], ["setting", "access"])
        self.assertTrue(kept[0]["caution"])
        kept, _ = chk(prop(SLOW[:1], change="  Turn   on\nreactions\tnow.  "))
        self.assertEqual(kept[0]["change"], "Turn on reactions now.")           # one plain sentence, whitespace collapsed
        kept, _ = chk(prop(SLOW + SLOW))
        self.assertEqual(len(kept[0]["friction_ids"]), len(SLOW))               # repeated ids once, at most MAX_CITED

    def _db(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        return build_world(Path(self._td.name)).friction_db

    def test_a_model_that_returns_the_wrong_shape(self):
        for reply in ("not json", '{"proposals": "x"}', '{"other": []}', "```json\n{\"proposals\": []}\n```"):
            with tempfile.TemporaryDirectory() as td:
                code, week, status, *_ = go(proposals, Stub(reply), root=Path(td))
            if reply.startswith("```"):
                self.assertEqual(code, 0)                                       # a fenced answer is read
            else:
                self.assertEqual(code, proposals.EXIT_MODEL, reply)
                self.assertIsNone(week)
                self.assertFalse(status["ok"])


class Failures(unittest.TestCase):
    def test_a_model_outage_writes_only_the_status_and_keeps_the_last_good_week(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code, week, *_ = go(proposals, [prop(SLOW[:2])], root=root)
            self.assertEqual(code, 0)
            cfg = proposals.Config(friction_db=root / "friction.db", capabilities=root / "capabilities.json", out_dir=root / "out" / "proposals")
            before = proposals.week_file(cfg.out_dir, NOW).read_text(encoding="utf-8")
            for how in ("down", "raises"):
                def chat(*a):
                    raise asks.AsksError("the model could not be reached (URLError)")
                lines: list[str] = []
                code = proposals.run(cfg, chat=chat, healthy=lambda *a: how != "down", log=lines.append, now=lambda: NOW,
                                     check=lambda p: 0, build=lambda p: 0)
                self.assertEqual(code, proposals.EXIT_MODEL, how)
                st = proposals.read_status(proposals.sidecar(cfg.out_dir, "status"))
                self.assertFalse(st["ok"])
                self.assertEqual(proposals.week_file(cfg.out_dir, NOW).read_text(encoding="utf-8"), before)

    def test_an_unreadable_friction_db_exits_4(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = build_world(Path(td))
            cfg.friction_db = Path(td) / "absent.db"
            lines: list[str] = []
            code = proposals.run(cfg, chat=Stub([]), healthy=lambda *a: True, log=lines.append, now=lambda: NOW,
                                 check=lambda p: 0, build=lambda p: 0)
            self.assertEqual(code, proposals.EXIT_SOURCE)
            self.assertFalse(proposals.week_file(cfg.out_dir, NOW).exists())
            Path(td, "garbage.db").write_bytes(b"this is not a database at all" * 50)
            cfg.friction_db = Path(td) / "garbage.db"
            self.assertEqual(proposals.run(cfg, chat=Stub([]), healthy=lambda *a: True, log=lines.append, now=lambda: NOW,
                                           check=lambda p: 0, build=lambda p: 0), proposals.EXIT_SOURCE)

    def test_stale_capabilities_are_rebuilt_first_and_a_failed_rebuild_stops(self):
        calls = []

        def check(p):
            calls.append("check")
            return 1

        def build(p):
            calls.append("build")
            return 0

        with tempfile.TemporaryDirectory() as td:
            code, week, status, *_ = go(proposals, [], root=Path(td), check=check, build=build)
        self.assertEqual((code, calls, status["capabilities"]["state"]), (0, ["check", "build"], "rebuilt"))
        calls.clear()
        with tempfile.TemporaryDirectory() as td:
            code, week, status, _, stub, _ = go(proposals, [prop(SLOW[:2])], root=Path(td), check=lambda p: 1, build=lambda p: 3)
        self.assertEqual(code, proposals.EXIT_SOURCE)                        # stale and not rebuilt: the wrong things are "off"
        self.assertIsNone(week)
        self.assertEqual(stub.calls, 0)
        with tempfile.TemporaryDirectory() as td:
            code, week, status, *_ = go(proposals, [], root=Path(td), check=lambda p: 0)
        self.assertEqual(status["capabilities"]["state"], "current")

    def test_a_missing_capabilities_file_exits_4(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = build_world(Path(td))
            cfg.capabilities.unlink()
            code = proposals.run(cfg, chat=Stub([]), healthy=lambda *a: True, log=lambda s: None, now=lambda: NOW,
                                 check=lambda p: 0, build=lambda p: 0)
            self.assertEqual(code, proposals.EXIT_SOURCE)

    def test_nothing_to_offer_is_a_zero_week_without_asking(self):
        only_in_use = {**CAPS, "items": [i for i in CAPS["items"] if i["state"] == "in_use"]}
        with tempfile.TemporaryDirectory() as td:
            code, week, status, _, stub, _ = go(proposals, [prop(SLOW[:2])], root=Path(td), caps=only_in_use)
        self.assertEqual((code, week["proposals"], stub.calls), (0, [], 0))
        self.assertIn("nothing that fits", week["line"])

    def test_the_status_line(self):
        z = {k: 0 for k in friction.KINDS}
        self.assertIn("nothing got in the way", proposals.status_line(z, 0, {}))
        self.assertEqual(proposals.status_line({**z, "slow_answer": 9}, 0, {}), "9 slow answers, nothing that fits")
        self.assertEqual(proposals.status_line({**z, "slow_answer": 1}, 0, {}), "1 slow answer, nothing that fits")
        self.assertEqual(proposals.status_line({**z, "slow_answer": 9, "correction": 3}, 2, {}),
                         "2 proposals from 9 slow answers, 3 corrections")
        self.assertIn("not measured: correction", proposals.status_line({**z, "resend": 2}, 0, {"correction": "model down"}))

    def test_only_the_expected_files_are_written_and_a_rerun_overwrites_the_week(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            go(proposals, [prop(SLOW[:2])], root=root)
            go(proposals, [], root=root)                                   # same ISO week: replaced, not accumulated
            wrote = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
            self.assertEqual(wrote, ["capabilities.json", "friction.db", "friction.status", "out/proposals.status",
                                     "out/proposals/2026-W47.json"])
            self.assertEqual(json.loads((root / "out/proposals/2026-W47.json").read_text())["proposals"], [])

    def test_main_refuses_a_non_lan_model_and_the_hermes_home_and_holds_the_lock(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(proposals.main(["--llm", "http://8.8.8.8:30000/v1"]), proposals.EXIT_ARGS)
            self.assertEqual(proposals.main(["--llm", "http://127.0.0.1:9/v1", "--out-dir",
                                             str(Path("~/.hermes/profiles/x/proposals").expanduser())]), proposals.EXIT_ARGS)
        import fcntl
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "proposals"
            out.mkdir()
            lock = open(proposals.sidecar(out, "lock"), "w")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = proposals.main(["--llm", "http://127.0.0.1:9/v1", "--out-dir", str(out), "--no-rebuild"])
            lock.close()
            self.assertEqual(code, 0)
            self.assertIn("another pass is running", buf.getvalue())
            self.assertEqual(list(out.glob("*.json")), [])

    def test_this_module_opens_nothing_for_writing_but_its_lock(self):
        import ast
        tree = ast.parse(SOURCE)
        opens = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open"]
        self.assertEqual(len(opens), 1)                                      # the lock file, beside the output
        writers = [n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr in ("write_text", "write_bytes", "rmdir", "rename", "touch")]
        self.assertEqual(writers, [])                                        # files go through write_json_atomic only


# --------------------------------------------------------------------------- #
# plants: one changed fragment each; `scenario` must turn red (rule 10)
# --------------------------------------------------------------------------- #
class Plants(unittest.TestCase):
    def assertRed(self, mod, what, tag):
        found = scenario(mod)
        self.assertTrue(found, f"{what}: the checks stayed green -- the guard cannot fail")
        self.assertTrue(any(tag in f for f in found), f"{what}: red, but not where expected: {found}")

    def test_an_invented_friction_id(self):
        lenient = ('by_id = type("L", (dict,), {"__missing__": lambda s, k: {"id": k, "kind": "slow_answer", '
                   '"occurred_at_utc": "2026-11-15T00:00:00Z", "quote": None}})({r["id"]: r for r in rows})')
        mod = planted(('by_id = {r["id"]: r for r in rows}', lenient),
                      ("all(isinstance(i, str) and i in by_id for i in ids)", "all(isinstance(i, str) for i in ids)"))
        self.assertRed(mod, "invented id accepted", "invented id")

    def test_an_id_older_than_14_days(self):
        self.assertRed(planted(("WINDOW_DAYS = 14 ", "WINDOW_DAYS = 60 ")), "window of 60 days", "older than 14 days")

    def test_a_non_verbatim_quote(self):
        mod = planted(("quote = verbatim_quote(quote, cited)\n            if quote is None:",
                       "quote = quote\n            if quote is None:"))
        self.assertRed(mod, "any quote kept", "quote")

    def test_a_capability_already_in_use(self):
        self.assertRed(planted(('if cap.get("state") == "in_use":', "if False:")), "in-use capability proposed", "capability in use")

    def test_a_fourth_proposal(self):
        self.assertRed(planted(("MAX_PROPOSALS = 3 ", "MAX_PROPOSALS = 4 ")), "four kept", "fourth proposal")

    def test_a_padded_empty_week(self):
        pad = ('    if not kept and cands and rows:\n'
               '        kept = check_proposals([{"friction_ids": [rows[0]["id"]], "quote": None, "capability_id": cands[0]["id"],\n'
               '                                 "change": "Turn it on please.", "test": "Watch the week.", "undo": "Turn it off again."}],\n'
               '                               rows, cap_rec["items"])[0]\n'
               '    line = status_line(counts, len(kept), not_measured)')
        mod = planted(("    line = status_line(counts, len(kept), not_measured)", pad))
        self.assertRed(mod, "padded week", "no fitting capability")

    def test_touches_taken_from_the_model(self):
        self.assertRed(planted(("touches = touches_for(cap)", 'touches = p.get("touches") or touches_for(cap)')),
                       "touches from the model", "touches from the model")

    def test_text_printed(self):
        mod = planted(('log(f"proposals: {line}")', 'log(f"proposals: {line} {kept[0][\'change\'] if kept else \'\'}")'))
        self.assertRed(mod, "proposal text logged", "leaked")

    def test_a_status_with_a_quote_in_it(self):
        mod = planted(('"model_asked": bool(rows and cands)}', '"model_asked": bool(rows and cands), "first": [r["quote"] for r in rows if r.get("quote")][:1]}'))
        self.assertRed(mod, "a quote in the status", "leaked")

    def test_a_plant_that_matches_nothing_is_refused(self):
        with self.assertRaises(AssertionError):
            planted(("this fragment is nowhere in proposals.py", "x"))


class W63RespectRules(unittest.TestCase):
    """W-63 clause 3: never stays suppressed forever, approve stays suppressed, not_now holds 30 days, open clears."""

    def _make_answers_db(self, path: Path, rows: list[tuple[str, str, str | None, str]]) -> Path:
        con = sqlite3.connect(str(path))
        con.executescript(
            "CREATE TABLE proposal_answer ("
            "  seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  proposal_id TEXT NOT NULL,"
            "  state TEXT NOT NULL,"
            "  note TEXT,"
            "  answered_at_utc TEXT NOT NULL"
            ");"
        )
        con.executemany(
            "INSERT INTO proposal_answer (proposal_id, state, note, answered_at_utc) VALUES (?,?,?,?)",
            rows,
        )
        con.commit()
        con.close()
        return path

    def test_respect_rules_and_30_day_hold(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "proposal_answers.db"
            pid_never = proposals.proposal_id("resend", "setting:telegram.reactions")
            pid_approve = proposals.proposal_id("correction", "skill:concise-replies")
            pid_not_now_recent = proposals.proposal_id("slow_answer", "plugin:fast-lane")
            pid_not_now_expired = proposals.proposal_id("job_failed", "update:v0.23.2")
            pid_undone = proposals.proposal_id("ask_back", "setting:memory.recall")
            self._make_answers_db(p, [
                (pid_never, "never", None, "2025-01-01T00:00:00Z"),
                (pid_approve, "approve", None, "2026-10-01T00:00:00Z"),
                (pid_not_now_recent, "not_now", None, "2026-10-20T00:00:00Z"),   # 27 days before 2026-11-16
                (pid_not_now_expired, "not_now", None, "2026-10-16T00:00:00Z"),  # 31 days before 2026-11-16
                (pid_undone, "never", None, "2026-11-10T00:00:00Z"),
                (pid_undone, "open", None, "2026-11-11T00:00:00Z"),              # latest row clears never
            ])
            now = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)
            sup = proposals.suppressed_proposal_ids(p, now)
            self.assertIn(pid_never, sup)
            self.assertIn(pid_approve, sup)
            self.assertIn(pid_not_now_recent, sup)
            self.assertNotIn(pid_not_now_expired, sup)
            self.assertNotIn(pid_undone, sup)

    def test_run_respects_answers_db_and_plant_catches_returning_never(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            base = build_world(d)
            adb = self._make_answers_db(
                d / "proposal_answers.db",
                [(proposals.proposal_id("resend", REACTIONS), "never", None, "2026-11-01T00:00:00Z")],
            )
            reply = [prop(RESEND, REACTIONS), prop(CORR, SKILL, quote=Q1)]
            cfg = proposals.Config(
                friction_db=base.friction_db, capabilities=base.capabilities, out_dir=d / "out1" / "proposals",
                rebuild=False, proposal_answers_db=adb,
            )
            rc = proposals.run(cfg, chat=Stub(reply), healthy=lambda *_: True, log=lambda *_: None, now=lambda: NOW)
            self.assertEqual(rc, 0)
            rec = proposals.load_week(proposals.latest_week(cfg.out_dir))
            self.assertEqual([p["kind"] for p in rec["proposals"]], ["correction"])
            status = proposals.read_status(proposals.sidecar(cfg.out_dir, "status"))
            self.assertEqual(status["dropped"]["answered"], 1)

            # PLANT (rule 10): if `never` is not suppressed, the never-answered proposal returns!
            mod = planted(('if state in ("never", "approve"):', 'if state in ("approve",):'))
            cfg2 = mod.Config(
                friction_db=base.friction_db, capabilities=base.capabilities, out_dir=d / "out2" / "proposals",
                rebuild=False, proposal_answers_db=adb,
            )
            mod.run(cfg2, chat=Stub(reply), healthy=lambda *_: True, log=lambda *_: None, now=lambda: NOW)
            rec2 = mod.load_week(mod.latest_week(cfg2.out_dir))
            self.assertEqual(len(rec2["proposals"]), 2, "plant must let the never-answered proposal slip through")


if __name__ == "__main__":
    unittest.main(verbosity=1)
