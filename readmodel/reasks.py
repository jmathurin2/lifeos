"""reasks.py -- how often an ask comes back (W-55, `reask-counter`).

Pure Python: no model, no network, and it never prints text. It reads only what it is handed (ask
records) or, in `load_answers`, `answers.db` opened read-only. It is imported by `import_debriefs.py`
(the Infra sentence and the per-day log) and is the module W-56 (carry an answer forward) and W-58
(`friction.py`) call.

THE RULE -- does ask B repeat ask A?  (read this before changing a number)
----------------------------------------------------------------------------------------------------
1. Take each ask's prompt and its quote. Lower-case them and cut them into WORDS: runs of three or
   more letters (`[^\\W\\d_]{3,}`). Digits are not letters, so a date ("14"), a year or a phone-length
   number never becomes a word. Drop the STOPWORDS (function words, month and weekday names, "today"
   and its kin: they appear in every debrief and say nothing about the topic) and the generic ASK
   VERBS ("reply", "confirm", "call", "send", "sign", ...: the four ask kinds are made of them, so
   two different asks to one person would otherwise "share" the verb and the name). Fold a plural or an
   -ed/-ing ending ("forms" -> "form", "scheduled" -> "schedul") so a reworded ask still lines up.
2. The two asks' word sets are A and B. `shared = |A & B|`, `containment = shared / min(|A|, |B|)`:
   the share of the SHORTER ask's words that the other one also has (a reworded repeat is usually
   the same words plus a few).
3. B repeats A when `containment >= THRESHOLD` (0.6) AND `shared >= MIN_SHARED` (3).
   The second clause is the guard against short asks: two different asks that are both "Reply to
   <person>" share two words and would have containment 1.0.
4. "Earlier" means the ask's debrief has a strictly smaller `written_at_utc`. Same-debrief asks and
   asks written at the very same instant never repeat each other. The EARLIEST earlier ask that B
   repeats (ties: the lower ordinal) is the one returned.

It is a starting point, crude on purpose: nobody has checked it against a person's reading. Its false
links can only be judged by the owner (W-56's "Not the same thing" tap is that measure). A word
change here moves the Infra sentence, so `test_reasks.py` pins both knobs with cases that go red
when either is loosened or tightened.

THE COUNTS (`analyse`) -- the four W-55 numbers, plus two the sentence needs
----------------------------------------------------------------------------------------------------
  asks                every ask the read model holds
  comparable          the asks in a debrief that has an earlier debrief to repeat (the very first
                      debrief's asks cannot repeat anything, so a rate over `asks` understates it)
  repeats             asks that repeat an earlier ask (`earliest_repeat` is not None)
  answered            held asks whose LATEST answer is `done` or `wrong` (`open` / `not_yet` are not)
  answered_then_back  answered asks that some ask in a debrief written AFTER `answered_at_utc` repeats
  answered_exposed    answered asks that have such a later debrief at all: the ones that COULD have come
                      back. 0 means "not measurable yet" -- never a 0 for `answered_then_back` (G5).

WHAT OTHER CODE CALLS
----------------------------------------------------------------------------------------------------
  Ask(ask_id, debrief_id, written_at_utc, ordinal, prompt, quote)    one ask, any source
  asks_from_db(path)            -> [Ask]     the asks a read model holds (read-only)
  earliest_repeat(ask, asks)    -> ask_id | None      W-56: the earlier ask this one repeats
  link_all(asks)                -> {ask_id: ask_id | None}
  load_breaks(path)             -> (set of ask_id | None, how)   the links the OWNER broke (W-56), read-only
  load_answers(path)            -> (answers | None, how)   latest answer per ask, read-only
  analyse(asks, answers)        -> Result(counts, links, back_ids)    W-58: `back_ids` are ids only
  sentence(counts, answers_ok)  -> str        the Infra note's sentence
  append_log(path, day, counts) / read_log(path) -> the one-line-per-local-day log
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote as urlquote

THRESHOLD = 0.6      # containment of the shorter ask's words in the longer's
MIN_SHARED = 3       # and at least this many words in common

WORD = re.compile(r"[^\W\d_]{3,}")
STOPWORDS = frozenset("""
the and for you your yours with that this these those have has had was were are been being not but can
will would should could shall may might must from about into onto out any all one two get got gets just
also please there their they them then than what when where which who whom whose why how its our ours
his her him she  his hers too very much more most some such only own same other over under again once
here off yet per via off still ask asks asked need needs needed want wants like
jan feb mar apr jun jul aug sep sept oct nov dec january february march april june july august
september october november december
mon tue tues wed thu thur thurs fri sat sun monday tuesday wednesday thursday friday saturday sunday
today tonight tomorrow yesterday morning afternoon evening week weekend
reply replies respond answer confirm call phone text email mail message send sent sending sign signed
check review pay paid book schedule remind reminder follow tell let know see make take give put set add
update decide tell ready
""".split())

ANSWERED = ("done", "wrong")     # the latest states that count as "answered"


@dataclass(frozen=True)
class Ask:
    ask_id: str
    debrief_id: int
    written_at_utc: str          # the debrief's `written_at_utc`
    ordinal: int
    prompt: str
    quote: str


def _fold(word: str) -> str:
    if len(word) > 6 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 5 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(prompt: str, quote: str) -> frozenset[str]:
    """The word set of an ask (rule step 1)."""
    out = set()
    for w in WORD.findall(f"{prompt} {quote}".lower()):
        if w not in STOPWORDS:
            out.add(_fold(w))
    return frozenset(out)


def same_ask(a: frozenset[str], b: frozenset[str]) -> bool:
    """Rule steps 2-3 on two word sets. THRESHOLD and MIN_SHARED are read at call time (a test plants them)."""
    if not a or not b:
        return False
    shared = len(a & b)
    return shared >= MIN_SHARED and shared / min(len(a), len(b)) >= THRESHOLD


def _index(asks) -> list[tuple[Ask, frozenset[str]]]:
    return [(a, words(a.prompt, a.quote)) for a in asks]


def _earliest(ask: Ask, ask_words: frozenset[str], pool: list[tuple[Ask, frozenset[str]]]) -> str | None:
    best = None                                   # (written_at_utc, ordinal, ask_id)
    for other, ow in pool:
        if other.written_at_utc >= ask.written_at_utc:      # also excludes the ask's own debrief
            continue
        if same_ask(ask_words, ow):
            key = (other.written_at_utc, other.ordinal, other.ask_id)
            if best is None or key < best:
                best = key
    return best[2] if best else None


def earliest_repeat(ask: Ask, asks) -> str | None:
    """W-56's call: the ask_id of the EARLIEST ask, in a strictly earlier debrief, that `ask` repeats, or None.
    `asks` is every ask to compare against (a list of `Ask`; `ask` itself may be in it)."""
    return _earliest(ask, words(ask.prompt, ask.quote), _index(asks))


def link_all(asks) -> dict[str, str | None]:
    """{ask_id: earliest ask_id it repeats, or None} for every ask."""
    idx = _index(asks)
    return {a.ask_id: _earliest(a, w, idx) for a, w in idx}


@dataclass
class Result:
    counts: dict
    links: dict = field(default_factory=dict)      # ask_id -> earliest earlier ask_id (or None)
    back_ids: list = field(default_factory=list)   # answered ask_ids that came back (ids only)


def analyse(asks, answers: dict, broken=None) -> Result:
    """The counts. `answers` is `{ask_id: {"state", "at"}}` (the latest answer per ask; `at` is
    answered_at_utc). Answers for asks the read model does not hold are ignored.

    `broken` (W-56) is the set of ask_ids whose link the owner broke ("Not the same thing"), or None when it
    could not be read. A broken ask has NO link in `links` (so none is written), is not counted as having come
    back, and is counted in `broken_links` -- but still in `repeats`: `repeats` is what the RULE says, so
    `broken_links / repeats` is the rule's false-link rate as the owner judged it. With `broken` None the
    counts carry no `broken_links` key at all (never a 0 that means "unknown")."""
    asks = list(asks)
    idx = _index(asks)
    words_of = {a.ask_id: w for a, w in idx}
    rule_links = {a.ask_id: _earliest(a, w, idx) for a, w in idx}
    cut = set(broken or ())
    links = {k: (None if k in cut else v) for k, v in rule_links.items()}
    first = min((a.written_at_utc for a in asks), default=None)
    comparable = sum(1 for a in asks if first is not None and a.written_at_utc > first)
    answered = [a for a in asks if (answers.get(a.ask_id) or {}).get("state") in ANSWERED]
    back, exposed = [], 0
    for x in answered:
        at = answers[x.ask_id]["at"]
        later = [(o, ow) for o, ow in idx if o.written_at_utc > at and o.debrief_id != x.debrief_id]
        if not later:
            continue
        exposed += 1
        if any(same_ask(words_of[x.ask_id], ow) for o, ow in later if o.ask_id not in cut):
            back.append(x.ask_id)
    counts = {"asks": len(asks), "comparable": comparable,
              "repeats": sum(1 for v in rule_links.values() if v is not None),
              "answered": len(answered), "answered_then_back": len(back), "answered_exposed": exposed}
    if broken is not None:
        counts["broken_links"] = sum(1 for k, v in rule_links.items() if v is not None and k in cut)
    return Result(counts=counts, links=links, back_ids=back)


def measurable(counts: dict) -> bool:
    """True when at least one answered ask has had a debrief written after its answer."""
    return counts.get("answered_exposed", 0) > 0


def sentence(counts: dict | None, answers_ok: bool = True) -> str:
    """One sentence for the Infra `debriefs` note. Counts only. Empty when no ask has been read.
    With no debrief written since an answer it says "not measurable yet", never 0 (G5)."""
    if not counts or counts["asks"] <= 0:
        return ""
    if counts["comparable"] <= 0:
        head = f" Repeats: {counts['asks']} asks so far, all from one debrief, so none can repeat an earlier one yet"
    else:
        head = f" Repeats: {counts['repeats']} of {counts['comparable']} asks repeat an earlier one"
    if not answers_ok:
        return head + "; your answers could not be read just now."
    broke = ""            # W-56: a second sentence, so the W-55 one above is unchanged. No key = not read = not said.
    if counts.get("broken_links") is not None and counts["repeats"] > 0:
        broke = f" Links you broke: {counts['broken_links']} of {counts['repeats']}."
    if not measurable(counts):
        return head + "; whether an answered ask comes back is not measurable yet (no debrief has been written since an answer)." + broke
    tail = f"; {counts['answered_then_back']} of {counts['answered']} answered asks came back"
    if counts["answered_exposed"] < counts["answered"]:
        tail += f" (only {counts['answered_exposed']} have had a debrief written since)"
    return head + tail + "." + broke


# --------------------------------------------------------------------------- #
# reading (read-only) -- the read model's asks and answers.db
# --------------------------------------------------------------------------- #
def _ro_connect(path: Path, how: str) -> sqlite3.Connection:
    flag = "mode=ro" if how == "ro" else "mode=ro&immutable=1"
    return sqlite3.connect(f"file:{urlquote(str(Path(path).resolve()))}?{flag}", uri=True, timeout=10)


def asks_from_db(path: Path) -> list[Ask]:
    """Every ask a read model holds, read-only (immutable fallback: the file may be mid-swap or WAL-less)."""
    last = None
    for how in ("ro", "immutable"):
        try:
            con = _ro_connect(path, how)
            try:
                rows = con.execute(
                    "SELECT a.ask_id, a.debrief_id, d.written_at_utc, a.ordinal, a.prompt, a.quote"
                    " FROM debrief_ask a JOIN debrief d ON d.id = a.debrief_id").fetchall()
            finally:
                con.close()
            return [Ask(*r) for r in rows]
        except sqlite3.Error as exc:
            last = exc
    raise last                                              # pragma: no cover


def load_answers(path: Path | None) -> tuple[dict | None, str]:
    """({ask_id: {"state", "at"}}, how) -- the LATEST answer per ask, opened read-only.

    `how` is "ro", "immutable" (the plain open failed, usually WAL sidecars; this cannot see
    uncheckpointed frames, so a count taken so can lag the newest answers), "absent" (no file: no
    answers yet) or "unreadable" (None: the file is there and could not be read)."""
    if path is None or not Path(path).is_file():
        return {}, "absent"
    for how in ("ro", "immutable"):
        try:
            con = _ro_connect(Path(path), how)
            try:
                rows = con.execute(
                    "SELECT a.ask_id, a.state, a.answered_at_utc FROM answer a WHERE a.seq ="
                    " (SELECT MAX(b.seq) FROM answer b WHERE b.ask_id = a.ask_id)").fetchall()
            finally:
                con.close()
            return {r[0]: {"state": r[1], "at": r[2]} for r in rows}, how
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return {}, how                              # a file with no answers table yet
        except sqlite3.Error:
            pass
    return None, "unreadable"


def load_breaks(path: Path | None) -> tuple[set | None, str]:
    """({ask_id, ...}, how) -- the asks whose repeat link the OWNER broke (W-56: `link_break` in answers.db),
    opened read-only exactly like `load_answers`. `how` is "ro", "immutable", "absent" (no file: nothing broken) or
    "unreadable" (None: the file is there and could not be read -- the caller then writes NO links, because
    a broken link must never come back just because a read failed)."""
    if path is None or not Path(path).is_file():
        return set(), "absent"
    for how in ("ro", "immutable"):
        try:
            con = _ro_connect(Path(path), how)
            try:
                rows = con.execute("SELECT ask_id FROM link_break").fetchall()
            finally:
                con.close()
            return {r[0] for r in rows}, how
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return set(), how                           # an answers.db from before W-56: nothing broken
        except sqlite3.Error:
            pass
    return None, "unreadable"


# --------------------------------------------------------------------------- #
# the log: one line per local day, counts only
# --------------------------------------------------------------------------- #
LOG_KEYS = ("asks", "comparable", "repeats", "answered", "answered_then_back", "answered_exposed")


def log_line(day: str, counts: dict, at_utc: str) -> str:
    rec = {"day": day, **{k: int(counts[k]) for k in LOG_KEYS}, "measurable": measurable(counts), "at_utc": at_utc}
    return json.dumps(rec, separators=(",", ":"))


def read_log(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("day"), str):
            out.append(rec)
    return out


def append_log(path: Path, day: str, counts: dict, at_utc: str) -> None:
    """Keep ONE line per local day: a later rebuild the same day replaces that day's line (the day's
    last counts are the baseline), every other line stays. Written whole to a temp file then renamed,
    so a reader never sees half a line. Raises OSError; the caller decides it must not fail a build."""
    path = Path(path)
    kept = [json.dumps(r, separators=(",", ":")) for r in read_log(path) if r.get("day") != day]
    lines = sorted(kept + [log_line(day, counts, at_utc)], key=lambda s: json.loads(s)["day"])
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
