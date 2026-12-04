"""Tests for reasks.py -- how often an ask comes back (W-55).

Synthetic asks only: ALICE / BOB placeholders, invented topics, no real text, ever.

    python3 readmodel/test_reasks.py

The rule is judged BOTH WAYS (AGENTS.md rule 10): `rule_problems` lists every case where the rule
disagrees with what the case says it must do -- a reworded repeat must be found, and two different
asks about one person, or two that share only a date or a phone-length number, must not be merged.
Then every knob and clause is PLANTED: `Plants` loads a copy of reasks.py with ONE line changed
(a threshold, the digit rule, the word list, the time gate...) and asserts `all_problems` turns red.
A guard that has never been seen to fail is not trusted.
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
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import reasks  # noqa: E402

SOURCE = (HERE / "reasks.py").read_text(encoding="utf-8")

# --------------------------------------------------------------------------- #
# rule cases: (label, ask A (prompt, quote), ask B (prompt, quote), must be the same ask?)
# --------------------------------------------------------------------------- #
RULE_CASES = [
    ("reworded repeat is found",
     ("Send ALICE the signed dentist form", "BOB owes ALICE the signed dentist form before Friday"),
     ("Get the dentist form signed and sent to ALICE", "The dentist form still needs signing and ALICE is waiting on it from BOB"),
     True),
    ("a repeat with a plural and an -ing ending is found",
     ("Renew the library cards", "ALICE and BOB have library cards expiring soon"),
     ("Renewing a library card", "the library card for BOB expires and ALICE wants it renewed"),
     True),
    ("a repeat that differs only by a plural and an -ing ending is found",
     ("Renew the library cards", "cards"),
     ("Renewing library card", "card"),
     True),
    ("same words, different case and punctuation, is found",
     ("REPLY TO ALICE ABOUT THE SOCCER LEAGUE!", "ALICE asked: is BOB joining the spring soccer league?"),
     ("reply to alice about the soccer league", "alice asked is bob joining the spring soccer league"),
     True),
    ("two different asks about the same two people are not merged",
     ("Reply to ALICE about the soccer sign-up", "ALICE asked whether BOB is joining the spring soccer league"),
     ("Reply to ALICE about the dentist form", "ALICE asked who will sign the dentist form for BOB"),
     False),
    ("two short asks about one person are not merged (shared words below the minimum)",
     ("Soccer ALICE", "ALICE soccer"),
     ("ALICE soccer league spring", "league spring"),
     False),
    ("three shared words in a long ask are not enough (containment below the threshold)",
     ("Insurance claim for the dentist visit",
      "ALICE and BOB owe an insurance claim form for the dentist, with the policy number, the receipt, the referral and the bill"),
     ("Book the hygienist cleaning next month",
      "ALICE and BOB should book the dentist hygienist for a cleaning visit next month and ask about the schedule"),
     False),
    ("only a date in common is not merged (month and weekday names are not words)",
     ("Renew the passport by November 14 Tuesday morning", ""),
     ("Pay the invoice by November 14 Tuesday morning", ""),
     False),
    ("only a phone-length number in common is not merged (digits are not words)",
     ("Passport renewal 5551234567 2026 0114", ""),
     ("Invoice payment 5551234567 2026 0114", ""),
     False),
    ("an ask with no words repeats nothing",
     ("", ""), ("", ""), False),
]


def rule_problems(mod) -> list[str]:
    """Every rule case on which `mod` (reasks.py or a planted copy of it) disagrees with the case."""
    out = []
    for label, a, b, want in RULE_CASES:
        wa, wb = mod.words(*a), mod.words(*b)
        got = mod.same_ask(wa, wb)
        if got is not want or mod.same_ask(wb, wa) is not want:
            out.append(f"rule: {label}: wanted {want}, got {got}")
    return out


def ask(mod, ask_id, debrief_id, written, ordinal, prompt, quote):
    return mod.Ask(ask_id, debrief_id, written, ordinal, prompt, quote)


T1, T2, T3 = "2026-01-10T10:00:00Z", "2026-01-11T10:00:00Z", "2026-01-12T10:00:00Z"
FORM = ("Send ALICE the signed dentist form", "BOB owes ALICE the signed dentist form before Friday")
FORM2 = ("Get the dentist form signed and sent to ALICE", "The dentist form still needs signing and ALICE is waiting on it from BOB")
FORM3 = ("Dentist form for ALICE still unsigned", "BOB and ALICE: the dentist form needs a signature before Friday")
LEAGUE = ("Reply to ALICE about the soccer league", "ALICE asked whether BOB is joining the spring soccer league")
LEAGUE2 = ("Is BOB joining the spring soccer league?", "ALICE is waiting to hear about the spring soccer league for BOB")
PLUMBER = ("Pay the plumber", "The plumber's invoice for the kitchen tap is overdue")


def world(mod):
    """Three debriefs (T1 < T2 < T3). a1/a3/a5 are one question asked three times; a2/a6 another; a4 is alone."""
    return [
        ask(mod, "a1", 1, T1, 0, *FORM), ask(mod, "a2", 1, T1, 1, *LEAGUE),
        ask(mod, "a3", 2, T2, 0, *FORM2), ask(mod, "a4", 2, T2, 1, *PLUMBER),
        ask(mod, "a5", 3, T3, 0, *FORM3), ask(mod, "a6", 3, T3, 1, *LEAGUE2),
    ]


ANSWERS = {
    "a1": {"state": "done", "at": "2026-01-11T12:00:00Z"},      # after T2, before T3: a5 (T3) is the one that came back
    "a4": {"state": "wrong", "at": "2026-01-13T00:00:00Z"},     # after every debrief: cannot have come back yet
    "a2": {"state": "not_yet", "at": "2026-01-10T12:00:00Z"},   # not answered
    "a6": {"state": "open", "at": "2026-01-12T12:00:00Z"},      # not answered
    "zz": {"state": "done", "at": "2026-01-10T12:00:00Z"},      # an ask the read model does not hold
}


def count_problems(mod) -> list[str]:
    out = []
    asks = world(mod)
    r = mod.analyse(asks, ANSWERS)
    want = {"asks": 6, "comparable": 4, "repeats": 3, "answered": 2, "answered_then_back": 1, "answered_exposed": 1}
    if r.counts != want:
        out.append(f"counts: wanted {want}, got {r.counts}")
    if r.back_ids != ["a1"]:
        out.append(f"counts: back_ids wanted ['a1'], got {r.back_ids}")
    by = {a.ask_id: a for a in asks}
    # earliest, not nearest: a5 repeats a1 AND a3, and a1 is the earlier one
    if mod.earliest_repeat(by["a5"], asks) != "a1":
        out.append("earliest: a5 must link to a1, the earliest of the two asks it repeats")
    if mod.earliest_repeat(by["a1"], asks) is not None:
        out.append("earliest: the first ask of a question links to nothing")
    if mod.earliest_repeat(by["a4"], asks) is not None:
        out.append("earliest: an ask nobody repeats links to nothing")
    if mod.link_all(asks) != {"a1": None, "a2": None, "a3": "a1", "a4": None, "a5": "a1", "a6": "a2"}:
        out.append(f"earliest: link_all is {mod.link_all(asks)}")
    # a twin in the SAME debrief, or written at the same instant, is not an earlier ask
    same = [ask(mod, "s1", 9, T1, 0, *FORM), ask(mod, "s2", 9, T1, 1, *FORM2)]
    if any(v is not None for v in mod.link_all(same).values()):
        out.append("earlier: two asks of one debrief linked to each other")
    tie = [ask(mod, "t1", 8, T1, 0, *FORM), ask(mod, "t2", 9, T1, 0, *FORM2)]
    if any(v is not None for v in mod.link_all(tie).values()):
        out.append("earlier: two debriefs written at the same instant linked to each other")
    # an answer is "back" only through a debrief written AFTER the answer
    early = {"a1": {"state": "done", "at": "2026-01-12T23:00:00Z"}}
    r2 = mod.analyse(asks, early)
    if (r2.counts["answered_then_back"], r2.counts["answered_exposed"]) != (0, 0):
        out.append(f"back: an answer given after the last debrief is already 'back': {r2.counts}")
    # `wrong` counts as answered, `done` too, and a later `open` clears it
    r3 = mod.analyse(asks, {"a2": {"state": "wrong", "at": "2026-01-10T12:00:00Z"}})
    if (r3.counts["answered"], r3.counts["answered_then_back"], r3.counts["answered_exposed"]) != (1, 1, 1):
        out.append(f"back: a `wrong` answer to a2 (asked again in a6): {r3.counts}")
    # an answered ask is not 'back' because of its own debrief, even if that debrief was rewritten later
    own = [ask(mod, "o1", 5, T3, 0, *FORM), ask(mod, "o2", 5, T3, 1, *FORM2)]
    r4 = mod.analyse(own, {"o1": {"state": "done", "at": T1}})
    if r4.counts["answered_then_back"] != 0:
        out.append("back: an ask counted as 'back' because of its own debrief")
    # sentences: G5 -- "not measurable yet", never 0
    s = mod.sentence(r.counts)
    wantS = (" Repeats: 3 of 4 asks repeat an earlier one; 1 of 2 answered asks came back"
             " (only 1 have had a debrief written since).")
    if s != wantS:
        out.append(f"sentence: wanted {wantS!r}, got {s!r}")
    only = mod.analyse(asks, {"a4": ANSWERS["a4"]})
    s2 = mod.sentence(only.counts)
    if "not measurable yet" not in s2 or "0 of" in s2 or "came back" in s2:
        out.append(f"sentence: no debrief since the answer must say 'not measurable yet', never 0: {s2!r}")
    s3 = mod.sentence(mod.analyse(asks, {}).counts)
    if "not measurable yet" not in s3 or "0 of" in s3:
        out.append(f"sentence: with no answers it must say 'not measurable yet': {s3!r}")
    s4 = mod.sentence(mod.analyse(asks, {"a1": {"state": "done", "at": T1}}).counts)
    if "1 of 1 answered asks came back" not in s4 or "only" in s4:
        out.append(f"sentence: one answer, fully exposed: {s4!r}")
    s5 = mod.sentence(mod.analyse(asks, {"a2": {"state": "done", "at": T1}, "a3": {"state": "done", "at": T1}}).counts)
    if "2 of 2 answered asks came back" not in s5 and "1 of 2 answered asks came back" not in s5:
        out.append(f"sentence: two exposed answers: {s5!r}")
    if mod.sentence({"asks": 0, "comparable": 0, "repeats": 0, "answered": 0, "answered_then_back": 0, "answered_exposed": 0}) != "":
        out.append("sentence: no asks read must say nothing")
    s6 = mod.sentence(r.counts, answers_ok=False)
    if "could not be read" not in s6 or "came back" in s6:
        out.append(f"sentence: unreadable answers must say so and claim no count: {s6!r}")
    return out


def broken_problems(mod) -> list[str]:
    """W-56: a link the owner broke. `repeats` stays what the RULE says (so broken/repeats is the false-link rate),
    the broken ask has no link to write and is not an answered ask 'coming back'; unknown breaks claim no count."""
    out = []
    asks = world(mod)
    r = mod.analyse(asks, ANSWERS, broken={"a5"})
    if r.links["a5"] is not None or r.links["a3"] != "a1":
        out.append(f"broken: a5's link must go and a3's stay: {r.links}")
    if r.counts["repeats"] != 3 or r.counts.get("broken_links") != 1:
        out.append(f"broken: repeats must stay the rule's 3 and broken_links be 1: {r.counts}")
    if (r.counts["answered_then_back"], r.counts["answered_exposed"], r.back_ids) != (0, 1, []):
        out.append(f"broken: an answered ask must not 'come back' through a link the owner broke: {r.counts}")
    r0 = mod.analyse(asks, ANSWERS, broken=set())
    if r0.counts.get("broken_links") != 0 or r0.counts["answered_then_back"] != 1:
        out.append(f"broken: with nothing broken the count is a real 0 and a1 still came back: {r0.counts}")
    if "broken_links" in mod.analyse(asks, ANSWERS, broken=None).counts or "broken_links" in mod.analyse(asks, ANSWERS).counts:
        out.append("broken: an unread break list must carry no count (a 0 would claim it was read)")
    if mod.analyse(asks, ANSWERS, broken={"a4", "nobody"}).counts["broken_links"] != 0:
        out.append("broken: a break for an ask the rule never linked, or one not held, counts as a broken link")
    s = mod.sentence(r.counts)
    if not s.endswith(" Links you broke: 1 of 3."):
        out.append(f"broken: the sentence must end 'Links you broke: 1 of 3.': {s!r}")
    s2 = mod.sentence(mod.analyse(asks, {}, broken=set()).counts)
    if not s2.endswith(" Links you broke: 0 of 3."):
        out.append(f"broken: nothing broken is said as 0 of 3, not left out: {s2!r}")
    if "Links you broke" in mod.sentence(mod.analyse(asks, ANSWERS).counts) or "Links you broke" in mod.sentence(r.counts, answers_ok=False):
        out.append("broken: the count was claimed when it was not read")
    return out


def all_problems(mod) -> list[str]:
    return rule_problems(mod) + count_problems(mod) + broken_problems(mod)


def planted(old: str, new: str, count: int = 1) -> types.ModuleType:
    """A copy of reasks.py with exactly one fragment changed. Refuses a plant that matched nothing (a plant that
    changes nothing would 'prove' a guard that never ran)."""
    assert SOURCE.count(old) == count, f"plant {old!r} matched {SOURCE.count(old)} times, wanted {count}"
    mod = types.ModuleType("reasks_planted")
    mod.__file__ = str(HERE / "reasks.py")
    sys.modules["reasks_planted"] = mod          # dataclasses look the module up by name
    exec(compile(SOURCE.replace(old, new), "reasks_planted.py", "exec"), mod.__dict__)
    return mod


class Rule(unittest.TestCase):
    def test_every_rule_case_goes_the_right_way(self):
        self.assertEqual(rule_problems(reasks), [])

    def test_the_rule_cases_cover_both_ways(self):
        wants = [c[3] for c in RULE_CASES]
        self.assertGreaterEqual(wants.count(True), 3)
        self.assertGreaterEqual(wants.count(False), 5)

    def test_digits_dates_and_ask_verbs_are_not_words(self):
        self.assertEqual(reasks.words("Call 5551234567 on 14 Nov 2026", ""), frozenset())
        self.assertEqual(reasks.words("Reply to ALICE", "Please confirm"), frozenset({"alice"}))

    def test_words_fold_plurals_and_endings(self):
        self.assertEqual(reasks.words("forms", ""), reasks.words("form", ""))
        self.assertEqual(reasks.words("renewing", ""), reasks.words("renewed", ""))


class Counting(unittest.TestCase):
    def test_counts_links_and_sentences(self):
        self.assertEqual(count_problems(reasks), [])

    def test_an_empty_read_model_counts_zero_and_says_nothing(self):
        r = reasks.analyse([], {})
        self.assertEqual(r.counts["asks"], 0)
        self.assertEqual(reasks.sentence(r.counts), "")

    def test_one_debrief_only_says_so_and_never_claims_a_rate(self):
        asks = [ask(reasks, "x1", 1, T1, 0, *FORM), ask(reasks, "x2", 1, T1, 1, *LEAGUE)]
        s = reasks.sentence(reasks.analyse(asks, {}).counts)
        self.assertIn("none can repeat an earlier one yet", s)
        self.assertNotIn("0 of", s)

    def test_nothing_is_printed(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            reasks.analyse(world(reasks), ANSWERS)
            reasks.sentence(reasks.analyse(world(reasks), ANSWERS).counts)
        self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_the_module_imports_no_network_or_model_client(self):
        for banned in ("urllib.request", "http.client", "socket", "requests", "asks", "import_debriefs"):
            self.assertNotIn(f"import {banned}", SOURCE)
            self.assertNotIn(f"from {banned} import", SOURCE)


ANSWERS_SCHEMA = """
CREATE TABLE answer (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL, state TEXT NOT NULL,
  note TEXT, answered_at_utc TEXT NOT NULL) STRICT;
"""


def make_answers(path: Path, rows) -> Path:
    con = sqlite3.connect(path)
    con.executescript(ANSWERS_SCHEMA)
    con.executemany("INSERT INTO answer (ask_id, state, answered_at_utc) VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return path


class Reading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        os.chmod(self.root, 0o755)
        self.tmp.cleanup()

    def test_the_latest_answer_per_ask_wins(self):
        p = make_answers(self.root / "a.db", [("a1", "done", T1), ("a1", "open", T2), ("a2", "wrong", T1), ("a2", "done", T2)])
        got, how = reasks.load_answers(p)
        self.assertEqual(how, "ro")
        self.assertEqual(got, {"a1": {"state": "open", "at": T2}, "a2": {"state": "done", "at": T2}})
        self.assertEqual(reasks.analyse(world(reasks), got).counts["answered"], 1)   # a1 reopened, a2 done

    def test_a_missing_file_is_no_answers_not_an_error(self):
        self.assertEqual(reasks.load_answers(self.root / "none.db"), ({}, "absent"))
        self.assertEqual(reasks.load_answers(None), ({}, "absent"))

    def test_a_file_with_no_answer_table_is_no_answers(self):
        p = self.root / "empty.db"
        sqlite3.connect(p).close()
        got, how = reasks.load_answers(p)
        self.assertEqual(got, {})
        self.assertNotEqual(how, "unreadable")

    def test_junk_is_unreadable_and_says_so(self):
        p = self.root / "junk.db"
        p.write_bytes(b"this is not a database" * 50)
        self.assertEqual(reasks.load_answers(p), (None, "unreadable"))
        self.assertIn("could not be read", reasks.sentence(reasks.analyse(world(reasks), {}).counts, answers_ok=False))

    def test_it_never_writes_the_answers_file(self):
        p = make_answers(self.root / "a.db", [("a1", "done", T1)])
        before = (p.read_bytes(), sorted(x.name for x in self.root.iterdir()))
        reasks.load_answers(p)
        self.assertEqual((p.read_bytes(), sorted(x.name for x in self.root.iterdir())), before)
        os.chmod(p, 0o444)
        self.assertEqual(reasks.load_answers(p)[0], {"a1": {"state": "done", "at": T1}})

    def test_a_wal_file_in_a_read_only_folder_falls_back_to_immutable_and_says_so(self):
        p = make_answers(self.root / "w.db", [("a1", "done", T1)])
        con = sqlite3.connect(p)
        con.execute("PRAGMA journal_mode=WAL")
        con.close()                                            # the sidecars are checkpointed away
        for x in self.root.iterdir():
            if x.name.endswith(("-wal", "-shm")):
                x.unlink()
        os.chmod(self.root, 0o555)
        got, how = reasks.load_answers(p)
        self.assertEqual(got, {"a1": {"state": "done", "at": T1}})
        self.assertIn(how, ("ro", "immutable"))                # "immutable" where the OS refuses the -shm; never a failure

    def test_asks_from_db_reads_a_read_model(self):
        p = self.root / "m.db"
        con = sqlite3.connect(p)
        con.executescript(
            "CREATE TABLE debrief (id INTEGER PRIMARY KEY, written_at_utc TEXT);"
            "CREATE TABLE debrief_ask (ask_id TEXT, debrief_id INTEGER, ordinal INTEGER, prompt TEXT, quote TEXT);"
            f"INSERT INTO debrief VALUES (1, '{T1}'), (2, '{T2}');")
        con.execute("INSERT INTO debrief_ask VALUES ('b1', 1, 0, ?, ?)", FORM)
        con.execute("INSERT INTO debrief_ask VALUES ('b2', 2, 0, ?, ?)", FORM2)
        con.commit()
        con.close()
        asks = reasks.asks_from_db(p)
        self.assertEqual({a.ask_id for a in asks}, {"b1", "b2"})
        self.assertEqual(reasks.link_all(asks), {"b1": None, "b2": "b1"})


BREAK_SCHEMA = """
CREATE TABLE link_break (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL UNIQUE,
  twin_ask_id TEXT NOT NULL, broken_at_utc TEXT NOT NULL) STRICT;
"""


class Breaks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_break_arithmetic(self):
        self.assertEqual(broken_problems(reasks), [])

    def test_the_ask_ids_the_owner_broke_are_read(self):
        p = make_answers(self.root / "a.db", [("a1", "done", T1)])
        con = sqlite3.connect(p)
        con.executescript(BREAK_SCHEMA)
        con.executemany("INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES (?,?,?)", [("a5", "a1", T2), ("a6", "a2", T2)])
        con.commit(); con.close()
        self.assertEqual(reasks.load_breaks(p), ({"a5", "a6"}, "ro"))
        self.assertEqual(reasks.load_answers(p)[0], {"a1": {"state": "done", "at": T1}}, "a break is not an answer")

    def test_missing_file_or_a_file_from_before_w56_is_nothing_broken(self):
        self.assertEqual(reasks.load_breaks(self.root / "none.db"), (set(), "absent"))
        self.assertEqual(reasks.load_breaks(None), (set(), "absent"))
        p = make_answers(self.root / "old.db", [("a1", "done", T1)])
        self.assertEqual(reasks.load_breaks(p)[0], set())

    def test_junk_is_unreadable_never_nothing_broken(self):
        p = self.root / "junk.db"
        p.write_bytes(b"this is not a database" * 50)
        self.assertEqual(reasks.load_breaks(p), (None, "unreadable"))

    def test_it_never_writes_the_file(self):
        p = make_answers(self.root / "a.db", [("a1", "done", T1)])
        con = sqlite3.connect(p)
        con.executescript(BREAK_SCHEMA)
        con.commit(); con.close()
        before = (p.read_bytes(), sorted(x.name for x in self.root.iterdir()))
        reasks.load_breaks(p)
        self.assertEqual((p.read_bytes(), sorted(x.name for x in self.root.iterdir())), before)


class Log(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "reasks.log"

    def tearDown(self):
        self.tmp.cleanup()

    def counts(self, **over):
        c = {"asks": 6, "comparable": 4, "repeats": 3, "answered": 2, "answered_then_back": 1, "answered_exposed": 1}
        c.update(over)
        return c

    def test_one_line_per_local_day_and_the_last_write_of_a_day_wins(self):
        reasks.append_log(self.path, "2026-01-11", self.counts(), "2026-01-11T10:00:00Z")
        reasks.append_log(self.path, "2026-01-12", self.counts(repeats=4), "2026-01-12T10:00:00Z")
        reasks.append_log(self.path, "2026-01-12", self.counts(repeats=5), "2026-01-12T20:00:00Z")
        recs = reasks.read_log(self.path)
        self.assertEqual([r["day"] for r in recs], ["2026-01-11", "2026-01-12"])
        self.assertEqual([r["repeats"] for r in recs], [3, 5])
        self.assertEqual(len(self.path.read_text().splitlines()), 2)

    def test_the_line_carries_the_four_counts_and_whether_they_are_measurable_and_nothing_else(self):
        reasks.append_log(self.path, "2026-01-12", self.counts(answered=0, answered_then_back=0, answered_exposed=0), "2026-01-12T10:00:00Z")
        rec = json.loads(self.path.read_text())
        self.assertEqual(set(rec), {"day", "asks", "comparable", "repeats", "answered", "answered_then_back",
                                    "answered_exposed", "measurable", "at_utc"})
        self.assertIs(rec["measurable"], False)       # 0 answered_then_back is not a measurement when nothing was exposed
        self.assertTrue(all(isinstance(v, (int, bool, str)) for v in rec.values()))

    def test_days_stay_in_order_and_junk_lines_are_dropped(self):
        self.path.write_text('{"day":"2026-01-13","asks":1}\nnot json\n')
        reasks.append_log(self.path, "2026-01-12", self.counts(), "2026-01-12T10:00:00Z")
        self.assertEqual([r["day"] for r in reasks.read_log(self.path)], ["2026-01-12", "2026-01-13"])

    def test_a_missing_log_reads_as_empty(self):
        self.assertEqual(reasks.read_log(self.path), [])

    def test_no_temp_file_is_left_behind(self):
        reasks.append_log(self.path, "2026-01-12", self.counts(), "2026-01-12T10:00:00Z")
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["reasks.log"])


class Plants(unittest.TestCase):
    """Rule 10: each plant changes ONE thing in a copy of reasks.py; the checks must go red."""

    def assertRed(self, mod, what):
        found = all_problems(mod)
        self.assertTrue(found, f"{what}: the checks stayed green -- the guard cannot fail")
        return found

    def test_the_unplanted_module_is_green(self):
        self.assertEqual(all_problems(reasks), [])
        self.assertEqual(all_problems(planted("THRESHOLD = 0.6", "THRESHOLD = 0.6")), [])

    def test_a_higher_threshold_misses_the_reworded_repeat(self):
        found = self.assertRed(planted("THRESHOLD = 0.6", "THRESHOLD = 0.9"), "threshold 0.9")
        self.assertTrue(any("reworded repeat" in f for f in found))

    def test_a_lower_threshold_merges_different_asks(self):
        found = self.assertRed(planted("THRESHOLD = 0.6", "THRESHOLD = 0.3"), "threshold 0.3")
        self.assertTrue(any("containment below the threshold" in f for f in found))

    def test_a_lower_minimum_merges_short_asks(self):
        found = self.assertRed(planted("MIN_SHARED = 3", "MIN_SHARED = 2"), "min shared 2")
        self.assertTrue(any("shared words below the minimum" in f for f in found))

    def test_a_higher_minimum_misses_repeats(self):
        self.assertRed(planted("MIN_SHARED = 3", "MIN_SHARED = 6"), "min shared 6")

    def test_counting_digits_as_words_merges_the_phone_number_case(self):
        found = self.assertRed(planted('WORD = re.compile(r"[^\\W\\d_]{3,}")', 'WORD = re.compile(r"[^\\W_]{3,}")'), "digits as words")
        self.assertTrue(any("phone-length" in f for f in found))

    def test_an_empty_stoplist_merges_the_date_case(self):
        found = self.assertRed(planted('STOPWORDS = frozenset("""', 'STOPWORDS = frozenset("" and """'), "no stop-list")
        self.assertTrue(any("date in common" in f or "same two people" in f for f in found))

    def test_not_folding_plurals_misses_a_repeat(self):
        self.assertRed(planted("    if len(word) > 3 and word.endswith(\"s\") and not word.endswith(\"ss\"):\n        return word[:-1]\n",
                               ""), "no plural folding")

    def test_an_earlier_debrief_that_is_not_strictly_earlier_is_caught(self):
        found = self.assertRed(planted("other.written_at_utc >= ask.written_at_utc", "other.written_at_utc > ask.written_at_utc"), "tie counts as earlier")
        self.assertTrue(any("same instant" in f for f in found))

    def test_the_latest_repeat_instead_of_the_earliest_is_caught(self):
        found = self.assertRed(planted("if best is None or key < best:", "if best is None or key > best:"), "latest not earliest")
        self.assertTrue(any("earliest" in f for f in found))

    def test_ignoring_the_answer_time_is_caught(self):
        found = self.assertRed(planted("o.written_at_utc > at and", "True and"), "answer time ignored")
        self.assertTrue(any("back" in f or "counts" in f for f in found))

    def test_counting_not_yet_as_answered_is_caught(self):
        found = self.assertRed(planted('ANSWERED = ("done", "wrong")', 'ANSWERED = ("done", "wrong", "not_yet", "open")'), "not_yet answered")
        self.assertTrue(any("counts" in f for f in found))

    def test_counting_an_answered_ask_as_back_because_of_its_own_debrief_is_caught(self):
        found = self.assertRed(planted(" and o.debrief_id != x.debrief_id", ""), "own debrief")
        self.assertTrue(any("own debrief" in f for f in found))

    def test_saying_zero_when_nothing_is_measurable_is_caught(self):
        found = self.assertRed(planted("    if not measurable(counts):", "    if False:"), "zero instead of not measurable")
        self.assertTrue(any("not measurable" in f for f in found))

    def test_a_measurable_that_ignores_exposure_is_caught(self):
        found = self.assertRed(planted('return counts.get("answered_exposed", 0) > 0', 'return counts.get("answered", 0) > 0'), "measurable by answered")
        self.assertTrue(any("not measurable" in f or "counts" in f for f in found))

    def test_a_count_that_ignores_the_owners_breaks_is_caught(self):
        found = self.assertRed(planted("    cut = set(broken or ())", "    cut = set()"), "breaks ignored")
        self.assertTrue(any("broken:" in f for f in found))

    def test_an_answered_ask_that_comes_back_through_a_broken_link_is_caught(self):
        found = self.assertRed(planted(" for o, ow in later if o.ask_id not in cut)", " for o, ow in later)"), "broken link still counts as back")
        self.assertTrue(any("come back" in f for f in found))

    def test_repeats_that_drops_the_broken_ones_is_caught(self):
        found = self.assertRed(planted("for v in rule_links.values() if v is not None)", "for v in links.values() if v is not None)"), "repeats after breaks")
        self.assertTrue(any("repeats must stay" in f for f in found))

    def test_a_zero_that_claims_an_unread_list_was_read_is_caught(self):
        found = self.assertRed(planted("    if broken is not None:\n        counts", "    if True:\n        counts"), "0 for unread")
        self.assertTrue(any("unread" in f for f in found))

    def test_a_missing_broken_sentence_is_caught(self):
        found = self.assertRed(planted('if counts.get("broken_links") is not None and counts["repeats"] > 0:', "if False:"), "no sentence")
        self.assertTrue(any("sentence" in f for f in found))

    def test_a_plant_that_matches_nothing_is_refused(self):
        with self.assertRaises(AssertionError):
            planted("THIS TEXT IS NOT IN reasks.py", "x")


if __name__ == "__main__":
    unittest.main(verbosity=1)
