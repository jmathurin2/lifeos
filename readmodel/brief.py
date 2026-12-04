#!/usr/bin/env python3
"""brief.py — the nightly brief: deterministic selection, then prose, then verification.

WHAT THIS IS
============
docs/17 is the design and it is binding. The one decision everything else follows:

    SELECTION IS DETERMINISTIC. GENERATION IS PROSE OVER A FIXED CANDIDATE SET.

A SQL pass picks the rows. The local model is never allowed to decide *what
happened*; it only phrases rows it was handed, and every row it is handed carries
the `event.id` / `conflict.id` it came from. Then the generated text is verified
against that candidate set before anything is published. A brief that can reach
beyond its inputs is a paraphrase of data nobody believes, and `brief.event_ids`
exists precisely so that a brief you cannot trace never becomes one you serve.

    brief_topic rows (enabled, ordered by position)
       -> candidate rows per topic  (SQL: sources ∩ keywords ∩ window, ranked by attention_score)
       -> max_items per topic
       -> prompt: candidate rows only, each tagged with its event.id / conflict.id
       -> model writes headline + one section per topic
       -> VERIFY  (verify_brief below)
       -> status = 'published'  … or status = 'failed'. Never published-but-unverified.

PIPELINE, AS FUNCTIONS (so each can be tested without a GPU or a network)
========================================================================
    load_topics(con)                  -> [Topic]            enabled only, position ASC
    previous_window_end(con)          -> str | None         last PUBLISHED brief's window_end_utc
    resolve_window(con, now)          -> Window             the delta this brief covers
    select_candidates(con, topics, window)
                                      -> [TopicCandidates]    the only rows prose may mention
    build_prompt(...)                 -> Prompt
    call_local_model(...)             -> str                THE ONLY networked function
    render_sections(...)              -> Section(text, event_ids, conflict_ids)
    build_brief(...)                  -> BriefRow           selection -> prompt -> verify
    verify_brief(candidate_set, row)  -> [Problem]          empty == publishable
    save_brief(con, row)              -> int               status is set by verification alone
    latest_published_brief(con) / brief_to_publish(con)
                                      -> dict | None        status='published' ONLY

Nothing here ever writes `readmodel/lifeos.db` on its own: `--db` defaults to it
(the documented nightly invocation), but every call takes an explicit path and the
test suite only ever opens `readmodel/.verify_brief.db` (AGENTS rule 4).

THE CLOCK RULES, AND WHY THEY LOOK LIKE BUGS (docs/17 §3)
========================================================
1. THE WINDOW IS A DELTA, NOT THE BACKLOG. `[previous published brief's
   window_end_utc, this run's now]`. Measured at build 2026-11-04T01:54:58Z: 897
   queue rows, 744 of them open conflicts. A brief that opens "you have 744 open
   conflicts" is a guilt counter. The first run looks back 24 h and its prose says
   so; `brief.window_start_utc` stays NULL for exactly that case, because "there
   was no previous brief" is a real answer and `now - 24h` is our guess at where
   to start reading, not a fact about the data.
2. EVERY INSTANT COMPARISON HERE IS ON `occurred_at_utc` / `opened_at_utc`, NEVER
   ON THE RAW COLUMNS. The raw `occurred_at` mixes clocks across sources (SMS and
   eventlog rows are naive local wall clock; funnel/Gmail are real UTC). Measured in
   this repo: a 2-hour window returns 72 rows on the raw column with ZERO SMS, but
   104 rows including all 32 SMS on the corrected column. The SQL below says
   `occurred_at_utc`/`opened_at_utc` in every predicate, and `_assert_utc` refuses a
   bound that is not canonical UTC, so a naive bound cannot be passed in.
3. `brief_date` IS A LOCAL CALENDAR DAY (America/Chicago). THIS IS NOT A BUG AND
   MUST NOT BE "FIXED" TO UTC. It is what day it is *for the human reading the
   brief*, and it is derived with `zoneinfo.ZoneInfo` from the run instant — never
   by truncating a UTC string. A 01:00Z row belongs to yesterday evening in
   Chicago: `2026-11-05T01:00:00Z` is brief_date `2026-11-04`, and a
   `[:10]` on the UTC string would file it under tomorrow. See `local_brief_date`.
4. CONFLICTS CARRY THE DETECTOR'S CLOCK. `conflict.opened_at_utc` is when the
   detector *noticed*, a different quantity from the linked event's instant —
   measured 616/616 linkable open conflicts differ, median 77 h. So a conflict's
   candidate row exposes `noticed_at_utc` plus a word describing it ("noticed three
   days ago"), and the prompt forbids phrasing it as when the thing happened.

THE MODEL CALL (AGENTS rule 4: local only, nothing personal leaves the box)
==========================================================================
vLLM SuperNode, model id `local-model`, and the endpoint REQUIRES
`Authorization: Bearer vllm` — without it you get a 401 that looks exactly like
"the AI is broken" (it has already fooled this box once). Thinking is switched with
`chat_template_kwargs: {"enable_thinking": false}`; `reasoning_effort` is NOT a
valid parameter on this endpoint. All of it is confined to `call_local_model`, which
is the single function the test suite replaces.

USAGE
=====
    python3 readmodel/brief.py                       # tonight's brief, into lifeos.db
    python3 readmodel/brief.py --date 2026-11-04     # pin brief_date (America/Chicago day)
    python3 readmodel/brief.py --dry-run             # select + prompt, print shapes, call nothing
    python3 readmodel/brief.py --db .verify_brief.db  # scratch DB (tests, verification)

Exit codes: 0 published · 1 a row was written with status='failed' (the local model
was unreachable, or verification rejected the text — it stays in the table for
debugging and is never served) · 2 bad --date/--now · 3 the read model or the window
is unusable; nothing was written.

NO PII IN THIS FILE OR ITS OUTPUT: fixtures and examples use ALICE/BOB/CHILD/ME.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "lifeos.db"

# The ONE place a local date is correct in this system (docs/17 §3). See
# local_brief_date() for the comment that has to survive refactoring.
BRIEF_TZ = ZoneInfo("America/Chicago")

# Our own clock, canonical UTC, fixed width — the same contract schema.sql enforces
# with GLOB on every derived stamp.
UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# The local model. Local only (AGENTS rule 4). The bearer token is required by the
# endpoint — omitting it produces a 401 that reads like a model outage.
LOCAL_MODEL_URL = "http://192.0.2.41:30000/v1/chat/completions"
LOCAL_MODEL_ID = "local-model"
LOCAL_MODEL_API_KEY = "vllm"
LOCAL_MODEL_TIMEOUT_S = 180.0

# First run: look back one day, not to the beginning of history. docs/17 §2.
FIRST_RUN_LOOKBACK = timedelta(hours=24)

# A cap large enough to mean "uncut" in the selection statements. The per-topic max_items
# is applied in Python, AFTER global assignment; passing it to SQL instead would drop rows
# before their assignment could be decided.
UNCAPPED = 1_000_000

# THE EMPTINESS SENTENCE — what an empty section SAYS in the body.
#
# This used to be the raw token "NOTHING_NEEDS_YOU_TODAY", written straight into the
# stored body. That was wrong: the body is the artifact of record, read by the API, by
# a human over SQL, and by whatever is written next, and an artifact that needs a decoder
# to be read aloud is broken (measured live 2026-11-04: the published body literally
# contained the token). The body now carries a human sentence; the EXACT-MATCH check
# verification needs is still exact, just pointed at the sentence.
EMPTY_SECTION_SENTENCE = "Nothing in this section needs you today."

# What the MODEL may emit to mark an empty section. The model is told a sentinel because
# exactness is easier for it than tone, but that token never reaches the body: the
# composer translates it to EMPTY_SECTION_SENTENCE. Kept as a separate name so "what the
# model writes" and "what the reader sees" cannot be confused for one another.
EMPTY_SECTION_TOKEN = "NOTHING_NEEDS_YOU_TODAY"
# Any legacy/planted token is treated as the sentence wherever a body is checked, so an
# old row or a misbehaving model cannot smuggle the decoder word into a published body.
EMPTY_SECTION_SENTINEL = EMPTY_SECTION_TOKEN

CAVEAT_SENTINEL_PREFIX = "CAVEAT:"

# Lines that belong to the MACHINE, not the prose, and must never reach a published body.
# Each is something this module hands the model or writes itself; a model echoing one is
# narrating our plumbing at the reader ("3 item(s)"). Defined once so the stripper and the
# verification guard cannot drift apart.
PROMPT_SCAFFOLD_RE = re.compile(r"^\s*\d+\s+item\(s\)\s*:?\s*$", re.IGNORECASE)

EXIT_OK = 0        # a brief was written with status='published'
EXIT_FAILED = 1    # a brief was written with status='failed' (never served; see --help)
EXIT_ARGS = 2      # bad --date/--now
EXIT_WINDOW = 3    # the read model or the window is unusable; NOTHING was written
EXIT_LOCKED = 4    # the swap lock could not be had within 15 s (or created); NOTHING was written


class BriefError(RuntimeError):
    """Something in the pipeline is unusable; the caller decides how to exit."""


class SwapLockError(BriefError):
    """`<db>.swap.lock` could not be created or taken in time; nothing was written."""


class WindowError(BriefError):
    """The window is inverted, naive, or otherwise not a real delta."""


# --------------------------------------------------------------------------- #
# small clock/number helpers — the only sanctioned ways to move between clocks
# --------------------------------------------------------------------------- #
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    """Canonical UTC text. A naive datetime is an ERROR, not something to assume
    local or assume UTC about: guessing here is exactly how a 5-6 h clock error
    gets published (RCA I1/I4)."""
    if dt.tzinfo is None:
        raise WindowError("naive datetime cannot be rendered as UTC — pass a tz-aware instant")
    return dt.astimezone(timezone.utc).strftime(UTC_FMT)


def _assert_utc(stamp: str, what: str) -> str:
    """Refuse anything that is not fixed-width canonical UTC. The fixed width is what
    makes text comparison chronological, which is what the window predicates rely
    on — so this is a correctness check, not formatting."""
    if not isinstance(stamp, str) or not _UTC_RE.match(stamp):
        raise WindowError(
            f"{what} is not canonical UTC 'YYYY-MM-DDTHH:MM:SSZ': {stamp!r}. "
            "A naive or space-separated bound silently returns the wrong rows "
            "(72 plausible rows hiding all 32 SMS); never coerce one here."
        )
    return stamp


def parse_utc(stamp: str) -> datetime:
    return datetime.strptime(_assert_utc(stamp, "timestamp"), UTC_FMT).replace(tzinfo=timezone.utc)


def local_brief_date(instant: datetime) -> str:
    """The brief's calendar day, in America/Chicago. LOCAL ON PURPOSE.

    This is the one place in the system where a local date is correct: "today" means
    the day the human is living in, not the UTC day. Derive it with ZoneInfo from the
    run instant — NEVER by truncating a UTC string. `2026-11-05T01:00:00Z` truncates
    to '2026-11-05' but is 20:00 on 2026-11-04 in Chicago, and filing a brief under a
    day that has not happened yet locally is the bug this function exists to prevent.
    A naive datetime is rejected rather than assumed to be UTC.
    """
    if instant.tzinfo is None:
        raise WindowError("brief_date needs a tz-aware run instant, not a naive one")
    return instant.astimezone(BRIEF_TZ).date().isoformat()


def local_clock(instant_utc: str) -> str:
    """'2026-11-04 21:07' in Chicago, from a canonical UTC stamp. Display only — every
    stored value stays UTC."""
    return parse_utc(instant_utc).astimezone(BRIEF_TZ).strftime("%Y-%m-%d %H:%M")


def human_age(older_utc: str, newer_utc: str) -> str:
    """Relative age in words ('2 days ago'). Used for the detector clock, where the
    quantity is "how long ago we noticed", never "when it happened"."""
    delta = parse_utc(newer_utc) - parse_utc(older_utc)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hours ago"
    return f"{hours // 24} days ago"


def human_duration(start_utc: str, end_utc: str) -> str:
    """'24 hours', '1 day' — for the first-run prose that must say how far back it looked."""
    delta = parse_utc(end_utc) - parse_utc(start_utc)
    hours = delta.total_seconds() / 3600
    if abs(hours - 24) < 0.5:
        return "24 hours"
    if hours % 24 == 0:
        days = int(hours // 24)
        return f"{days} day" + ("" if days == 1 else "s")
    return f"{int(round(hours))} hours"


# --------------------------------------------------------------------------- #
# shapes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Topic:
    id: int
    slug: str
    label: str
    description: str | None
    sources: tuple[str, ...]
    keywords: tuple[str, ...]
    # conflict.kind values this topic covers (brief_topic.kinds). The detector's OWN
    # vocabulary — a stable, enumerable identifier space — as opposed to `keywords`,
    # which are substring guesses at English. See CONFLICT_CANDIDATES_SQL for the rule.
    kinds: tuple[str, ...]
    weight: float
    max_items: int
    position: int
    pillar: str | None = None


@dataclass(frozen=True)
class Window:
    """The delta a brief covers. `start_utc` is None only on the first run, where the
    24 h look-back is our choice rather than a recorded fact (brief.window_start_utc
    is NULL for that case, docs/17 §2 + validate_schema.py fixture)."""

    end_utc: str
    start_utc: str | None
    first_run: bool
    previous_brief_id: int | None = None
    # True when this run regenerates the current brief_date's own window (a re-run of
    # tonight's job). The window is the one already recorded, so "now" is not its end.
    rerun: bool = False
    # The brief row this re-run REPLACES. Its event_ids/conflict_ids must not be used to
    # exclude candidates: it is the output being regenerated, not an earlier summary, and
    # excluding it made a re-run select nothing (see select_candidates).
    replaced_brief_id: int | None = None
    def __post_init__(self) -> None:
        _assert_utc(self.end_utc, "window end")
        if self.first_run:
            if self.start_utc is not None:
                raise WindowError("a first-run window has no recorded start (window_start_utc IS NULL)")
        elif self.start_utc is None:
            raise WindowError("a delta window needs the previous brief's window_end_utc")
        if self.start_utc is not None:
            _assert_utc(self.start_utc, "window start")
            if not self.end_utc > self.start_utc:
                raise WindowError(
                    f"inverted window: end {self.end_utc} is not after start {self.start_utc}. "
                    "schema.sql has a CHECK for this; this is the same guard one layer earlier."
                )

    @property
    def effective_start_utc(self) -> str:
        """The lower bound actually fed to SQL. First run = now - 24 h."""
        if self.start_utc is not None:
            return self.start_utc
        return iso_utc(parse_utc(self.end_utc) - FIRST_RUN_LOOKBACK)

    def describe(self) -> str:
        if self.first_run:
            return (
                f"this is the first brief, so it covers {human_duration(self.effective_start_utc, self.end_utc)} "
                f"before {iso_utc(parse_utc(self.end_utc))} and nothing earlier"
            )
        return f"since the previous brief ({human_duration(self.start_utc, self.end_utc)}, ending {self.end_utc})"


@dataclass(frozen=True)
class PartialVisibility:
    """A declared hole (source_health.visibility='partial'). Verbatim caveat text plus
    the connection it belongs to; nothing derived."""

    source: str
    connection: str
    caveat: str
    coverage_end: str | None


@dataclass(frozen=True)
class Candidate:
    """One row the model is allowed to talk about. `key` is the tag the model must
    echo back: 'event:12' or 'conflict:7'."""

    key: str
    kind: str  # 'event' | 'conflict'
    id: int
    occurred_at_utc: str
    clock_phrase: str  # "at 2026-11-04 08:00" or "noticed 3 days ago"
    source: str
    channel: str | None
    attention_score: float
    title: str
    summary: str | None
    participants: tuple[str, ...]
    # The row's OWN text that the prompt shows the model. Carried on the candidate, not
    # looked up later, because the name guard must check the model against exactly the
    # text it was handed. `kind_text` is conflict.kind ('commitment_due_passed');
    # `body` is event.body. Both were missing at first, which is what made the guard
    # blind to names that live in a conflict's title/detail on real data.
    kind_text: str = ""
    body: str = ""

    def searchable_text(self) -> str:
        """Everything a number/name in the generated prose may legitimately be copied
        from. Built from the row's own fields, never from a hand-written value."""
        parts = [self.title, self.summary or "", self.body, self.kind_text,
                 self.source, self.channel or "",
                 self.occurred_at_utc, self.clock_phrase, " ".join(self.participants),
                 self.key, str(self.id)]
        return " ".join(parts)


@dataclass
class TopicCandidates:
    topic: Topic
    candidates: list[Candidate]
    partial: list[PartialVisibility]
    # how many rows this topic was ELIGIBLE for, and how many it was ASSIGNED after the
    # global one-topic-per-row pass. `len(candidates)` is what survived the max_items cap.
    # All three are reported by --dry-run so the pipeline is observable, not inferred.
    eligible_count: int = 0
    assigned_count: int = 0

    @property
    def keys(self) -> set[str]:
        return {c.key for c in self.candidates}


@dataclass
class CandidateSet:
    topics: list[TopicCandidates]
    window: Window
    run_now: str
    # how many enabled topics were walked (evidence the walk ran)
    topic_count: int = 0
    # the keys the PROMPT actually carried. Verification compares what it walked against
    # this, not against a recomputation of `topics` — a guard that re-derives its own
    # expectation can only agree with itself (AGENTS rule 10).
    prompt_keys: list[str] = field(default_factory=list)

    def all_candidates(self) -> list[Candidate]:
        return [c for t in self.topics for c in t.candidates]

    def all_keys(self) -> set[str]:
        return {c.key for c in self.all_candidates()}

    def by_key(self) -> dict[str, Candidate]:
        return {c.key: c for c in self.all_candidates()}

    def partial_sources(self) -> list[PartialVisibility]:
        seen: dict[str, PartialVisibility] = {}
        for t in self.topics:
            for p in t.partial:
                seen.setdefault(p.source, p)
        return list(seen.values())


@dataclass
class Section:
    slug: str
    label: str
    text: str
    event_ids: list[int] = field(default_factory=list)
    conflict_ids: list[int] = field(default_factory=list)


# PROBLEM CATEGORIES: a sanitised, closed vocabulary. Every verification failure is
# CLASSIFIED WHERE IT IS PRODUCED — never by re-parsing the message afterwards. The
# reason is not tidiness: the messages embed quoted tokens from the model's prose (an
# invented name, a fabricated number), and ingest_run.error is a DURABLE table. Pasting
# those strings there is how a fabricated person's name becomes infrastructure. The
# category is what may leave the process; the free text stays in `brief` (which is not
# served unless published) and on stdout.
PROBLEM_CATEGORIES = (
    "window-stamp",        # naive/inverted/mismatched window or generated_at
    "brief-date",          # brief_date not a local calendar day
    "traceability",        # ids empty or outside the candidate set
    "body-structure",      # headings not one-per-topic in order
    "caveat-exactly-once", # a distinct caveat repeated or dropped
    "prompt-scaffolding",  # machine bookkeeping reached the prose
    "coverage-honesty",    # a partial source's hole is not stated
    "empty-topic-filler",  # a topic with no rows did not say nothing-needs-you
    "name-not-in-candidates",
    "number-not-in-candidates",
    "guard-walk",          # a guard that inspected nothing (a bug in US)
    "model-call",          # the local model could not be reached / returned junk
)


class Problems(list):
    """Verification problems as TEXT, with the matching CATEGORY recorded per entry.

    Subclasses list so every existing caller and test keeps working with plain strings,
    while `categories()` returns the sanitised vocabulary that is safe to persist.
    """

    def __init__(self) -> None:
        super().__init__()
        self._categories: list[str] = []

    def add(self, category: str, message: str) -> None:
        """Record a problem AND its category at the point it is produced."""
        if category not in PROBLEM_CATEGORIES:      # a new category must be declared
            raise AssertionError(f"undeclared problem category {category!r}")
        self.append(message)
        self._categories.append(category)

    def categories(self) -> list[str]:
        return list(self._categories)

    def summary(self) -> str:
        """Sanitised: counts by category. Contains NO prose, names or numbers from the
        body — safe to store in ingest_run.error."""
        from collections import Counter
        counts = Counter(self._categories)
        total = len(self._categories)
        detail = ", ".join(f"{cat} x{n}" for cat, n in sorted(counts.items()))
        return f"{total} problem{'s' if total != 1 else ''} ({detail})"


@dataclass
class BriefRow:
    brief_date: str
    generated_at: str
    headline: str
    body: str
    model: str | None
    window_start_utc: str | None
    window_end_utc: str
    event_ids: list[int]
    conflict_ids: list[int]
    status: str = "draft"
    problems: Problems = field(default_factory=Problems)


@dataclass
class Prompt:
    system: str
    user: str
    candidate_keys: list[str]

    def as_messages(self) -> list[dict]:
        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": self.user},
        ]


# --------------------------------------------------------------------------- #
# 1. topics
# --------------------------------------------------------------------------- #
def _json_list(raw: str | None) -> tuple:
    if not raw:
        return ()
    try:
        value = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(value, list):
        return ()
    # Elements keep their PARSED type (2026-11-25 RCA): str()-ing a dict element
    # into "{'person_id': 3}" was the poison that crashed the nightly brief in
    # person_names(). sources/keywords/kinds hold only strings, so this changes
    # nothing for them; participants may hold ints and contract dicts.
    return tuple(value)


def load_topics(con: sqlite3.Connection) -> list[Topic]:
    """Enabled topics, ordered by `position` (docs/17: the order is the brief's order)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(brief_topic)").fetchall()}
    p_sel = ", pillar" if "pillar" in cols else ", NULL AS pillar"
    rows = con.execute(
        "SELECT id, slug, label, description, sources, keywords, kinds, weight,"
        f"       max_items, position{p_sel}"
        "  FROM brief_topic"
        " WHERE enabled = 1"
        " ORDER BY position ASC, id ASC"
    ).fetchall()
    return [
        Topic(
            id=r[0], slug=r[1], label=r[2], description=r[3],
            sources=_json_list(r[4]), keywords=_json_list(r[5]), kinds=_json_list(r[6]),
            weight=float(r[7]), max_items=int(r[8]), position=int(r[9]),
            pillar=r[10],
        )
        for r in rows
    ]


def previous_window_end(con: sqlite3.Connection) -> tuple[str | None, int | None]:
    """The previous PUBLISHED brief's window_end_utc and id. A `failed` brief does not
    advance the window: it was never served, so the next run must cover its rows
    again — otherwise a model outage silently swallows a day of signal."""
    row = con.execute(
        "SELECT id, window_end_utc FROM brief"
        " WHERE status = 'published'"
        " ORDER BY brief_date DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None, None
    return _assert_utc(row[1], "previous brief window_end_utc"), int(row[0])


def resolve_window(con: sqlite3.Connection, run_instant: datetime) -> Window:
    """The delta this run covers: [previous published window_end_utc, now].

    First run: `start_utc` is None (window_start_utc IS NULL) and SQL filters on
    now - 24 h — our choice of where to start reading, not a fact about the data.

    A RE-RUN AT OR BEFORE THE PREVIOUS BRIEF'S END is not a window: schema.sql's
    `CHECK (window_end_utc > window_start_utc)` forbids it, and an empty window would
    be a brief asserting nothing happened while claiming to have looked. There is
    exactly one legitimate instance — tonight's job run twice for the same brief_date
    — and it is answered explicitly: the delta is reused (the same recorded window, a
    full regeneration and a fresh verification of it) rather than crashing or
    silently recording a window that never existed. Anything further back than the
    current brief_date is a real error: that day's rows are already summarised.
    """
    end = iso_utc(run_instant)
    start, prev_id = previous_window_end(con)
    if start is None:
        return Window(end_utc=end, start_utc=None, first_run=True)
    # A LATER RE-RUN ON THE SAME brief_date REWRITES THE DAY, it does not append to it.
    # save_brief() replaces the day's row, so the new row must cover what the old one
    # covered. Taking the old row's END as the new START made each re-run a brief about
    # the minutes since the previous one and then overwrote the full brief with it —
    # measured 2026-11-13: the third run of the day recorded a 7-minute window
    # (23:15:46Z..23:22:52Z), selected 0 events and 0 conflicts, and published "nothing
    # needs you" over a brief that had cited five rows. So the delta is measured from the
    # last published brief of an EARLIER date; today's own row is the output being
    # replaced (its ids are not excluded — see replaced_brief_id).
    today = local_brief_date(run_instant)
    todays = con.execute(
        "SELECT id, window_end_utc FROM brief WHERE status = 'published' AND brief_date = ?"
        " ORDER BY id DESC LIMIT 1", (today,)).fetchone()
    if todays is not None and end > _assert_utc(todays[1], "today's brief window_end_utc"):
        earlier = con.execute(
            "SELECT id, window_end_utc FROM brief WHERE status = 'published' AND brief_date < ?"
            " ORDER BY brief_date DESC, id DESC LIMIT 1", (today,)).fetchone()
        if earlier is None:
            return Window(end_utc=end, start_utc=None, first_run=True,
                          replaced_brief_id=int(todays[0]))
        return Window(end_utc=end,
                      start_utc=_assert_utc(earlier[1], "previous brief window_end_utc"),
                      first_run=False, previous_brief_id=int(earlier[0]),
                      replaced_brief_id=int(todays[0]))
    if end <= start:
        row = con.execute(
            "SELECT id, brief_date, window_start_utc, window_end_utc FROM brief"
            " WHERE status = 'published' ORDER BY brief_date DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is not None and row[1] == local_brief_date(run_instant):
            return Window(end_utc=row[3], start_utc=row[2], first_run=row[2] is None,
                          previous_brief_id=prev_id, rerun=True,
                          replaced_brief_id=int(row[0]))
        raise WindowError(
            f"run instant {end} is not after the previous brief's window end {start}, "
            f"and today ({local_brief_date(run_instant)}) is not that brief's date — "
            "the rows for this window are already summarised; a second brief for the "
            "same delta would assert a quiet period that was never observed"
        )
    return Window(end_utc=end, start_utc=start, first_run=False, previous_brief_id=prev_id)


# --------------------------------------------------------------------------- #
# 2. deterministic selection — the whole of docs/17 §1's first half
# --------------------------------------------------------------------------- #
def partial_visibility(con: sqlite3.Connection, sources: Sequence[str]) -> list[PartialVisibility]:
    """Declared holes for the sources a topic reads (docs/17 §4.3).

    Only `visibility='partial'` is returned: `full` has no hole to admit, and `none`
    means the collector is absent rather than incomplete — a different sentence. The
    caveat text is carried verbatim and never paraphrased: a paraphrase of an
    admission is an edit of it.
    """
    out: list[PartialVisibility] = []
    for source in dict.fromkeys(sources):
        row = con.execute(
            "SELECT sh.source, c.name, COALESCE(sh.caveat, ''), sh.coverage_end"
            "  FROM source_health sh JOIN connection c ON c.id = sh.connection_id"
            " WHERE sh.source = ? AND sh.visibility = 'partial'"
            " ORDER BY sh.id LIMIT 1",
            (source,),
        ).fetchone()
        if row is not None:
            out.append(PartialVisibility(source=row[0], connection=row[1],
                                         caveat=row[2], coverage_end=row[3]))
    return out


# THE SELECTION SQL. Kept as one string so it can be read (and reviewed) as one
# statement against the contract: sources ∩ keywords ∩ window, ranked by
# attention_score, capped by max_items.
#
# Contract points that are load-bearing:
#   * `occurred_at_utc` / `opened_at_utc` in every predicate and in every ORDER BY.
#     The raw `occurred_at` column mixes clocks (SMS/eventlog are naive local wall
#     clock); using it here returns "72 plausible rows hiding all 32 SMS".
#   * ranking is `attention_score` (events) and `attention_contribution` (conflicts)
#     — both computed at import and stored, never at query time.
#   * the keyword match is case-insensitive LOWER(...) against title/summary/body, and
#     a topic with an EMPTY keyword list matches on source+window alone (the table
#     says `keywords` is a match-term list; an empty one is "no term filter", not
#     "match nothing" — which would make the topic permanently silent for no reason
#     recorded anywhere).
#   * events already summarised by an earlier brief are excluded through
#     `brief.event_ids` / `brief.conflict_ids`, so the delta cannot re-report a row.
# NOTE ON SHAPE (corrected 2026-11-04 — the original note here was WRONG and is worth
# keeping as a warning). The first version of this file claimed: "a CTE whose body is
# `json_each(?)` and which is read twice silently returns zero rows under SQLite 3.45.1."
# That was never a SQLite bug. Reproduced independently against this file's own statement
# shape on the same box: a double-read CTE returns the correct rows ([2, 1, 3]), while the
# SAME statement with its positional `?` bindings shifted by one returns an **empty set with
# no error** — because the empty `[]` keyword array got bound where the source list belonged.
# Converting to a CTE changed the placeholder count (6 → 5), and the old argument list kept
# its order. So the failure was a binding-order bug in the query, misdiagnosed as a defect
# in the platform.
#
# Why that matters more than the bug itself: an empty candidate set is indistinguishable
# from a quiet day, which is the exact failure class docs/17 exists to prevent — and the
# false version of this story was on its way into AGENTS.md as a durable "box fact", where
# it would have taught every later agent to fear a query shape that is fine.
#
# What is actually true here: these statements keep the **inline** `json_each(?)` shape
# because it is clearer about which placeholder belongs to which list, and because every
# bound list is then visibly adjacent to the predicate it filters. If you restructure one,
# count your bindings (or switch to named `:parameters`) and assert the candidate set is
# non-empty when the fixtures say it must be.
EVENT_CANDIDATES_SQL = """
SELECT e.id,
       e.occurred_at_utc,
       e.source,
       e.channel,
       e.attention_score,
       e.title,
       e.summary,
       e.participants,
       COALESCE(e.body, '')
  FROM event e
 WHERE e.source IN (SELECT CAST(js.value AS TEXT) FROM json_each(?) js)
   -- THE CORRECTED COLUMN. Half-open [start, end): a row exactly at the previous
   -- brief's end belongs to exactly one brief.
   AND e.occurred_at_utc >= ?
   AND e.occurred_at_utc <  ?
   -- ALREADY SUMMARISED means ALREADY SERVED, so `status = 'published'` belongs in
   -- the predicate and is not incidental. A rejected brief was never read by anyone, so
   -- its ids summarise nothing; counting them makes their rows invisible to EVERY future
   -- brief. Measured on the live read model 2026-11-04: a failed attempt cited conflicts
   -- 749/750/751, the retry therefore reported 742/743/744 (the next-best set), and
   -- because only a published brief advances the window those three rows could never be
   -- summarised again. `failed` means "never served" in previous_window_end() and
   -- "already summarised" here — that asymmetry was the bug.
   -- the bound id is the brief being REPLACED by a re-run (0 when none); it is the
   -- output, not a prior summary, so it must not exclude its own rows even when
   -- published. (Phrased without a literal placeholder mark, so that counting the
   -- placeholder marks in this statement stays an honest audit: a mark inside a
   -- comment still binds, and would silently shift every argument after it.)
   AND NOT EXISTS (
         SELECT 1 FROM brief b, json_each(b.event_ids) je
          WHERE CAST(je.value AS INTEGER) = e.id
            AND b.status = 'published'
            AND b.id <> ?
       )
   -- W-96 (PRJ-16): optional life-goal pillar gate (NULL matches any pillar)
   AND (? IS NULL OR e.pillar = ?)
   -- keyword match: an EMPTY keyword list matches on source+window alone
   AND (
         (SELECT json_array_length(?) = 0)
         OR EXISTS (
              SELECT 1 FROM json_each(?) ke
               WHERE instr(
                       lower(' ' || COALESCE(e.title, '') || ' ' || COALESCE(e.summary, '')
                             || ' ' || COALESCE(e.body, '') || ' '),
                       lower(CAST(ke.value AS TEXT))) > 0
            )
       )
 ORDER BY e.attention_score DESC, e.occurred_at_utc DESC, e.id DESC
 LIMIT ?
"""

CONFLICT_CANDIDATES_SQL = """
SELECT c.id,
       c.opened_at_utc,
       CASE
         WHEN c.source IS NOT NULL AND c.source IN (SELECT CAST(js.value AS TEXT) FROM json_each(?) js)
           THEN c.source
         ELSE 'eventlog'
       END AS source,
       c.channel,
       c.attention_contribution,
       c.title,
       c.detail,
       c.person_id,
       c.kind
  FROM conflict c
 WHERE c.resolved_at IS NULL
   AND c.ignored_at  IS NULL
   -- THE DETECTOR'S CLOCK. A conflict is in this brief because the detector NOTICED
   -- it in the window — not because the linked event happened in it. Using the
   -- event's occurred_at_utc here would re-date every conflict by the 77 h median.
   AND c.opened_at_utc >= ?
   AND c.opened_at_utc <  ?
   -- the conflict is about a source the topic reads, either directly (silent channel,
   -- stale source) or through the event it is linked to
   AND (
         (c.source IS NOT NULL
          AND c.source IN (SELECT CAST(js.value AS TEXT) FROM json_each(?) js))
         OR (c.event_id IS NOT NULL AND EXISTS (
               SELECT 1 FROM event e2
                WHERE e2.id = c.event_id
                  AND e2.source IN (SELECT CAST(js.value AS TEXT) FROM json_each(?) js)))
       )
   -- ALREADY SUMMARISED means ALREADY SERVED: `status = 'published'` is load-bearing
   -- here for the same reason as in EVENT_CANDIDATES_SQL — a rejected brief's ids must
   -- not make rows invisible to every future brief.
   -- the bound id is the brief being REPLACED by a re-run (0 when none); see
   -- EVENT_CANDIDATES_SQL
   AND NOT EXISTS (
         SELECT 1 FROM brief b, json_each(b.conflict_ids) jc
          WHERE CAST(jc.value AS INTEGER) = c.id
            AND b.status = 'published'
            AND b.id <> ?
       )
   -- W-96 (PRJ-16): optional life-goal pillar gate (NULL matches any pillar)
   AND (? IS NULL OR c.pillar = ?)
   -- ELIGIBILITY, binding per schema.sql's brief_topic.kinds comment:
   --   source-eligible AND ANY of
   --     (a) kinds non-empty AND kind IN kinds      <- the detector's own vocabulary
   --     (b) keywords non-empty AND a keyword matches the row text
   --     (c) BOTH lists empty                       <- no term filter at all
   -- This is ADDITIVE: kinds opens a route, keywords keeps one. Keywords are NOT a gate
   -- that kinds must also pass, and an empty list is "no term filter", never "match
   -- nothing" — `[]` on either column must not silently silence a topic.
   --
   -- Why kinds exists (schema.sql, measured 2026-11-04): in the live 24 h window
   -- `waiting` was source-eligible for 61 conflicts and its keywords let through 36.
   -- The invisible ones included EVERY silent_1to1_channel — someone went quiet — because
   -- `reply`/`commitment`/`overdue` appear nowhere in that row. Phrasing was doing the
   -- job of vocabulary, and silently.
   AND (
         (SELECT json_array_length(?) = 0 AND json_array_length(?) = 0)   -- (c) both empty
         OR (SELECT json_array_length(?) > 0)                             -- (a) kinds route
            AND (SELECT COUNT(*) FROM json_each(?) ks
                  WHERE CAST(ks.value AS TEXT) = c.kind) > 0
         OR (SELECT json_array_length(?) > 0)                             -- (b) keyword route
            AND EXISTS (
                 SELECT 1 FROM json_each(?) ke
                  WHERE instr(
                          lower(' ' || c.title || ' ' || COALESCE(c.detail, '') || ' '
                                || lower(c.kind) || ' '),
                          lower(CAST(ke.value AS TEXT))) > 0
               )
       )
 ORDER BY c.attention_contribution DESC, c.opened_at_utc DESC, c.id DESC
 LIMIT ?
"""


def _rank_key(row: dict) -> tuple:
    """The single ranking rule, applied after the two statement arms are merged:
    attention_score DESC, then newest first, then id DESC (stable and total, so two
    runs over the same rows produce the same brief)."""
    return (-float(row["attention_score"]), *_desc_text(row["occurred_at_utc"]), -int(row["id"]))


def _desc_text(text: str) -> tuple:
    """Invert a string for ascending sort: compare reversed code points."""
    return tuple(-ord(ch) for ch in text)


def _participant_pid(p) -> int | None:
    """The person id of ONE event.participants element, or None. Schema contract
    (schema.sql:487): bare person ids, with `{'handle': ...}` dicts only for
    genuinely unresolved actors. The email importer also used to emit
    `{'person_id': N}` dicts for the owner — that shape crashed the 2026-11-25
    nightly brief inside a bare int() cast. Unwrap idiomatically; never raise."""
    if isinstance(p, dict):
        pid = p.get("person_id")
        if pid is None:
            return None
        try:
            return int(pid)
        except (TypeError, ValueError):
            return None
    if p is None:
        return None
    try:
        return int(p)
    except (TypeError, ValueError):
        return None


def _participant_label(p, names: dict[int, str]) -> str:
    """Render ONE event.participants element for the brief: the resolved display
    name if the id is in the person table, else an unresolved actor's handle,
    else an honest stub. Rendering must never be able to crash the brief."""
    pid = _participant_pid(p)
    if pid is not None and pid in names:
        return names[pid]
    if isinstance(p, dict):
        return (p.get("handle") or p.get("email")
                or (f"person:{pid}" if pid is not None else "person:unknown"))
    return f"person:{p}"


def person_names(con: sqlite3.Connection, person_ids) -> dict[int, str]:
    ids = [pid for p in person_ids if (pid := _participant_pid(p)) is not None]
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    rows = con.execute(f"SELECT id, display_name FROM person WHERE id IN ({q})", ids).fetchall()
    return {int(r[0]): r[1] for r in rows}


def conflict_binding_args(*, sources_json: str, start: str, end: str,
                          keywords_json: str, kinds_json: str,
                          cap: int, except_brief_id: int = 0,
                          pillar: str | None = None) -> tuple:
    """The CONFLICT_CANDIDATES_SQL bindings, in placeholder order. ONE definition.

    Kept here (not inline at the call site) so that a test running a VARIANT of the
    statement — the pre-change shape, for instance — can build matching arguments
    instead of hand-copying a tuple that goes stale the moment a placeholder is added.
    That staleness is how this file got an empty result set that looked like a quiet day.
    """
    return (sources_json, start, end, sources_json, sources_json,
            except_brief_id,
            pillar, pillar,                     # W-96 optional pillar gate
            keywords_json, kinds_json,          # (c) both-empty test
            kinds_json, kinds_json,             # (a) kinds route
            keywords_json, keywords_json,       # (b) keyword route
            cap)


def event_binding_args(*, sources_json: str, start: str, end: str,
                       keywords_json: str, cap: int,
                       except_brief_id: int = 0,
                       pillar: str | None = None) -> tuple:
    """The EVENT_CANDIDATES_SQL bindings, in placeholder order. See the note above."""
    return (sources_json, start, end, except_brief_id, pillar, pillar, keywords_json, keywords_json, cap)


def _eligible_rows(con: sqlite3.Connection, topic: Topic, window: Window, *,
                   run_instant: datetime) -> list[dict]:
    """Every row the topic is ELIGIBLE for, uncut, in rank order.

    Deliberately does NOT apply max_items: assignment across topics has to happen before
    any per-topic cut (see assign_topics), or a topic keeps slots reserved for rows it
    is about to lose and its neighbours never get a chance at them.
    """
    if not topic.sources:
        # No sources declared = nowhere to pull from. A config fact, not a coverage
        # hole, so it contributes nothing and says nothing.
        return []
    start = window.effective_start_utc
    end = window.end_utc
    except_brief_id = window.replaced_brief_id or 0
    sources_json = json.dumps(list(topic.sources))
    keywords_json = json.dumps(list(topic.keywords))
    kinds_json = json.dumps(list(topic.kinds))

    merged: list[dict] = []
    for r in con.execute(
        EVENT_CANDIDATES_SQL,
        event_binding_args(sources_json=sources_json, start=start, end=end,
                           keywords_json=keywords_json,
                           # uncut: the cap is applied once, after assignment
                           cap=UNCAPPED, except_brief_id=except_brief_id,
                           pillar=topic.pillar),
    ).fetchall():
        merged.append({
            "key": f"event:{r[0]}", "kind": "event", "id": int(r[0]),
            "occurred_at_utc": r[1], "source": r[2], "channel": r[3],
            "attention_score": float(r[4]), "title": r[5] or "",
            "summary": r[6], "participants": _json_list(r[7]),
            "body": r[8] or "", "kind_text": "",
        })
    for r in con.execute(
        CONFLICT_CANDIDATES_SQL,
        # ONE definition of the order lives in conflict_binding_args(); see its docstring.
        conflict_binding_args(sources_json=sources_json, start=start, end=end,
                              keywords_json=keywords_json, kinds_json=kinds_json,
                              cap=UNCAPPED, except_brief_id=except_brief_id,
                              pillar=topic.pillar),
    ).fetchall():
        merged.append({
            "key": f"conflict:{r[0]}", "kind": "conflict", "id": int(r[0]),
            "occurred_at_utc": r[1], "source": r[2], "channel": r[3],
            "attention_score": float(r[4]), "title": r[5] or "",
            "summary": r[6],
            "participants": (() if r[7] is None else (int(r[7]),)),
            "body": "", "kind_text": r[8] or "",
        })
    merged.sort(key=_rank_key)
    return merged


# LIVE MEASUREMENT of the assignment pipeline (read-only, pinned
# --date 2026-11-03 --now 2026-11-04T03:28:26Z, build 2026-11-04T04:22:25Z), counts only:
#   waiting  w=1.0 pos=0  eligible 60  assigned 3  selected 3  conflicts 745/744/743
#   today    w=0.9 pos=1  eligible 56  assigned 3  selected 3  conflicts 747/746/742
#   household w=0.6 pos=2 eligible  0  assigned 0  selected 0
#   infra    w=0.5 pos=3  eligible 46  assigned 2  selected 2  events 47720/47718
#   cross-topic overlap: 0
# `today` surfaces DIFFERENT rows from `waiting` — the duplicate-render this assignment
# exists to prevent. Separate question, measured and NOT changed: among those 8 rendered
# rows, 0 pairs are the same underlying thing twice (5 rendered conflicts carry an
# event_id, and every one of those linked events sits OUTSIDE the window — the detector
# clock is days behind the event instant), so conflicts-with-their-own-event is not
# currently realisable in a 24 h brief.


def assignment_order(topic: Topic) -> tuple:
    """THE DETERMINISTIC WINNER ORDER, used only to decide which topic OWNS a row that
    two topics are both eligible for.

    highest weight, then lowest position, then slug ascending. The slug tiebreak is not
    for looks: without it, two topics with identical weight and position would be
    separated by whatever order the rows came out of SQL, making the brief depend on
    query plan / insert order rather than on its inputs. Reproducible output is the
    whole point of deterministic selection, so the tie must be total.
    """
    return (-float(topic.weight), int(topic.position), topic.slug)


def assign_topics(topics: Sequence[Topic], eligible: dict[int, list[dict]]) -> dict[int, list[dict]]:
    """GIVE EACH ROW TO EXACTLY ONE TOPIC: eligibility first, then a global assignment.

    Walk the topics in winner order (assignment_order) and let each CLAIM up to its own
    max_items from what is still unclaimed, in its own rank order. Then apply the cap.

    Two requirements decide that shape, and they pull in opposite directions:

    * Assignment must happen BEFORE the per-topic cut, or a topic keeps slots reserved for
      rows it is about to lose and its neighbours never get a chance at them.
    * A row the winner was eligible for but did NOT TAKE (because max_items stopped it)
      must REMAIN AVAILABLE to a lower-weight topic — otherwise a strong topic's cap
      silently deletes rows from the brief, which is the "quietly shrinks" failure.

    So the claim happens in winner order, bounded by the winner's cap, rather than
    "highest-weight topic owns everything it could ever see". A row is owned by exactly
    one topic; whether that topic then renders it depends only on its own cap and rank.
    """
    unclaimed: dict[str, None] = {}
    for topic in sorted(topics, key=assignment_order):
        for row in eligible.get(topic.id, []):
            unclaimed.setdefault(row["key"], None)

    claimed_by: dict[str, int] = {}
    for topic in sorted(topics, key=assignment_order):
        cap = max(int(topic.max_items), 0)
        taken = 0
        for row in eligible.get(topic.id, []):
            if taken >= cap:
                break
            if row["key"] in claimed_by:
                continue          # a stronger topic already owns it
            claimed_by[row["key"]] = topic.id
            taken += 1

    return {
        topic.id: [r for r in eligible.get(topic.id, []) if claimed_by.get(r["key"]) == topic.id]
        for topic in topics
    }


def select_candidates(con: sqlite3.Connection, topics: Sequence[Topic], window: Window,
                      run_instant: datetime) -> CandidateSet:
    """The deterministic half of the brief. Pure function of DB + window: no model, no
    clock reads other than the `run_instant` handed in.

    Pipeline: eligibility (per topic, uncut) -> GLOBAL ASSIGNMENT (one topic per row) ->
    per-topic `max_items` cut. Assignment before the cut is not cosmetic: cutting first
    would let a topic hold slots for rows another topic is about to take.

    ALREADY-SUMMARISED EXCLUSION, and one exception that is not optional: rows cited by an
    earlier PUBLISHED brief are excluded, so the brief is a delta. A re-run's own brief is
    the output being rewritten, so it is never excluded against (see replaced_brief_id).
    """
    run_now = iso_utc(run_instant)
    eligible = {t.id: _eligible_rows(con, t, window, run_instant=run_instant) for t in topics}
    assigned = assign_topics(topics, eligible)

    out: list[TopicCandidates] = []
    for topic in topics:
        cap = max(int(topic.max_items), 0)
        capped = assigned.get(topic.id, [])[:cap]
        names = person_names(con, [p for m in capped for p in m["participants"]])
        candidates: list[Candidate] = []
        for m in capped:
            people = tuple(_participant_label(p, names) for p in m["participants"])
            if m["kind"] == "event":
                phrase = f"at {local_clock(m['occurred_at_utc'])}"
            else:
                # Detector clock: when we NOTICED, and how long ago. Never presented as
                # when the underlying thing happened (docs/17 §3, RCA I5).
                phrase = f"noticed {human_age(m['occurred_at_utc'], run_now)}"
            candidates.append(Candidate(
                key=m["key"], kind=m["kind"], id=m["id"],
                occurred_at_utc=m["occurred_at_utc"], clock_phrase=phrase,
                source=m["source"], channel=m["channel"],
                attention_score=m["attention_score"], title=m["title"],
                summary=m["summary"], participants=people,
                kind_text=m["kind_text"], body=m["body"],
            ))
        out.append(TopicCandidates(
            topic=topic,
            candidates=candidates,
            partial=partial_visibility(con, topic.sources),
            eligible_count=len(eligible.get(topic.id, [])),
            assigned_count=len(assigned.get(topic.id, [])),
        ))

    return CandidateSet(topics=out, window=window, run_now=run_now, topic_count=len(topics))


# --------------------------------------------------------------------------- #
# 3. prompt
# --------------------------------------------------------------------------- #
PROMPT_SYSTEM = """You are writing one short nightly briefing for a household, in English.
You are given a fixed list of candidate rows. You may mention ONLY those rows.

RULES — every one is checked before the brief is published, and a failure discards it:
1. Use only facts that appear in the candidate rows. Do not add names, amounts, places,
   causes or times that are not in them.
2. Every digit you write must appear verbatim in a candidate row, EXCEPT counts that
   appear inside a coverage note you are given.
3. Tag every sentence that describes a row with that row's key in square brackets, e.g.
   [event:12] or [conflict:7]. Do not tag anything else.
4. A row whose clock phrase says 'noticed ...' is when the detector NOTICED the problem,
   not when the underlying thing happened. Write 'we noticed' / 'flagged', never 'happened'.
5. A topic with no candidate rows must contain exactly the line NOTHING_NEEDS_YOU_TODAY
   and nothing else. Do not invent interest.
6. If coverage notes are given for a topic, you MUST include every one of them in that
   section, each on its own line starting with CAVEAT:
7. Output markdown. First line: 'HEADLINE: ' followed by one sentence.
   Then, for EACH topic in the given order, one section: the heading line, then its text.
   Write the heading line EXACTLY once per topic; do not repeat it.
8. Do not state how many items a section has, do not print counters, and do not narrate
   this list. The reader sees the items themselves.

There is no other output. No preamble, no explanation, no closing remarks."""


def build_prompt(candidate_set: CandidateSet) -> Prompt:
    """The model sees the candidate set and nothing else — no backlog counts, no
    coverage text it could mis-quote, no free rein."""
    tcs = candidate_set.topics
    first = tcs[0].topic if tcs else None
    weighting = ", ".join(f"{t.topic.slug} {t.topic.weight:g}" for t in tcs) or "none"

    lines: list[str] = []
    w = candidate_set.window
    lines.append(f"DATE (local, America/Chicago): {local_brief_date(parse_utc(candidate_set.run_now))}")
    lines.append(f"WINDOW: {w.describe()}")
    lines.append(f"TOPIC WEIGHTS (share of the brief): {weighting}")
    lines.append("")
    for tc in tcs:
        lines.append(f"TOPIC {tc.topic.position + 1}: {tc.topic.slug} — {tc.topic.label}")
        if tc.topic.description:
            lines.append(f"  instruction: {tc.topic.description}")
        if tc.candidates:
            for c in tc.candidates:
                who = ", ".join(c.participants) if c.participants else "-"
                summary = (c.summary or "").strip()
                lines.append(
                    f"  [{c.key}] {c.source}/{c.channel or '-'} | {c.clock_phrase}"
                    f" | score {c.attention_score:.2f} | {c.title}"
                    + (f" | {summary}" if summary else "")
                    + f" | people: {who}"
                )
        else:
            lines.append("  (no candidate rows)")
        for p in tc.partial:
            lines.append(
                f"  COVERAGE NOTE ({p.source} via {p.connection}, visibility=partial): {p.caveat}"
            )
        lines.append("")
    if first is not None:
        lines.append("Write the headline and one section per topic, in the order above.")
    return Prompt(system=PROMPT_SYSTEM, user="\n".join(lines),
                  candidate_keys=[c.key for c in candidate_set.all_candidates()])


# --------------------------------------------------------------------------- #
# 4. the model call — the only function that touches the network
# --------------------------------------------------------------------------- #
def call_local_model(messages: Sequence[Mapping[str, str]], *,
                     url: str = LOCAL_MODEL_URL,
                     model: str = LOCAL_MODEL_ID,
                     api_key: str = LOCAL_MODEL_API_KEY,
                     timeout: float = LOCAL_MODEL_TIMEOUT_S,
                     enable_thinking: bool = False,
                     temperature: float = 0.2,
                     max_tokens: int = 1200) -> str:
    """One completion from the local vLLM endpoint. Returns the assistant text.

    Kept as a single small function so tests can inject a stub: the suite must not
    need a GPU or a network (docs/17 §7.2). If it had been inlined into the pipeline,
    every verification test would have needed a live model to test around its output.

    `Authorization: Bearer <key>` is REQUIRED. Without it the endpoint answers 401
    'missing or wrong API key', which reads as "the AI is broken" — it has already
    fooled this box once. Thinking is toggled with chat_template_kwargs
    (enable_thinking); `reasoning_effort` is not a valid parameter on this endpoint.
    """
    import httpx  # imported here so --dry-run and the test suite need no httpx

    payload = {
        "model": model,
        "messages": [dict(m) for m in messages],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:  # network/transport only — not a verification failure
        raise BriefError(f"local model unreachable at {url}: {exc}") from exc
    if resp.status_code == 401:
        raise BriefError(
            "local model answered 401 — the endpoint requires 'Authorization: Bearer vllm'. "
            "A 401 here looks like a broken model and is not one."
        )
    if resp.status_code >= 400:
        raise BriefError(f"local model answered HTTP {resp.status_code}: {resp.text[:400]}")
    try:
        data = resp.json()
        return data["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise BriefError(f"local model returned an unusable body: {exc}") from exc


# --------------------------------------------------------------------------- #
# 5. parse the model's markdown into sections
# --------------------------------------------------------------------------- #
HEADLINE_RE = re.compile(r"^\s*HEADLINE\s*:\s*(.+?)\s*$", re.MULTILINE)
KEY_RE = re.compile(r"\[(event|conflict):(\d+)\]")
# The literal a traceability tag is made of, so the body guard can look for it by name.
KEY_TAG_MARKER = "[event:"
HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")


def parse_model_output(text: str, candidate_set: CandidateSet) -> tuple[str, list[Section]]:
    """Split the model's answer into a headline plus one section per topic, in topic
    order. A missing heading yields an empty section rather than raising: the verifier
    is what decides whether the result is publishable, and "the section the model
    forgot" must be visible in the failure list, not a stack trace."""
    if not isinstance(text, str):
        raise BriefError("model returned no text")

    headline = ""
    m = HEADLINE_RE.search(text)
    if m:
        headline = m.group(1).strip()

    body_text = HEADLINE_RE.sub("", text, count=1)

    blocks: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []
    preamble: list[str] = []
    for line in body_text.splitlines():
        h = HEADING_RE.match(line)
        if h:
            if current is not None:
                blocks[current] = blocks.get(current, "") + "\n".join(buffer).strip()
            elif line.strip():
                preamble.append(line)
            heading = h.group(1)
            current = _match_heading(heading, candidate_set)
            buffer = []
        else:
            (buffer if current is not None else preamble).append(line)
    if current is not None:
        blocks[current] = blocks.get(current, "") + "\n".join(buffer).strip()

    preamble_text = "\n".join(preamble).strip()
    sections: list[Section] = []
    for index, tc in enumerate(candidate_set.topics):
        slug = tc.topic.slug
        text_out = blocks.get(slug, "").strip()
        if index == 0 and preamble_text:
            # A model that wrote prose before any heading still produced text for the
            # FIRST topic; attribute it there (and only there) rather than dropping it.
            text_out = (preamble_text + "\n" + text_out).strip()
        event_ids, conflict_ids = _tagged_ids(text_out, tc)
        sections.append(Section(slug=slug, label=tc.topic.label, text=text_out,
                                event_ids=event_ids, conflict_ids=conflict_ids))
    return headline.strip(), sections


def _match_heading(heading: str, candidate_set: CandidateSet) -> str:
    low = heading.strip().lower()
    for tc in candidate_set.topics:
        if low in (tc.topic.slug.lower(), tc.topic.label.lower()):
            return tc.topic.slug
    for tc in candidate_set.topics:
        if tc.topic.slug.lower() in low or tc.topic.label.lower() in low:
            return tc.topic.slug
    return heading.strip()


def _tagged_ids(text: str, tc: TopicCandidates) -> tuple[list[int], list[int]]:
    """ids are taken from the model's explicit [event:12] tags, restricted later by the
    verifier. A tag outside the topic's candidate set is kept here ON PURPOSE so the
    verifier can report it (a tag the model invented is the failure this guard exists
    for; dropping it here would make the guard inspect nothing — rule 10)."""
    event_ids: list[int] = []
    conflict_ids: list[int] = []
    for kind, raw in KEY_RE.findall(text):
        i = int(raw)
        if kind == "event" and i not in event_ids:
            event_ids.append(i)
        elif kind == "conflict" and i not in conflict_ids:
            conflict_ids.append(i)
    return event_ids, conflict_ids


def caveat_lines(candidate_set: CandidateSet, slug: str | None = None) -> list[str]:
    """Verbatim caveats for the partial sources a topic reads (`slug=None`: all topics).
    Quoted from source_health, never paraphrased: a paraphrase of an admission is an
    edit of it."""
    out: list[str] = []
    for tc in candidate_set.topics:
        if slug is not None and tc.topic.slug != slug:
            continue
        for p in tc.partial:
            line = f"{CAVEAT_SENTINEL_PREFIX} {p.connection} ({p.source}) is only partially covered: {p.caveat}"
            if line not in out:
                out.append(line)
    return out


def claim_caveats(candidate_set: CandidateSet) -> tuple[dict[str, list[str]], list[str]]:
    """ASSIGN each distinct caveat to at most one section; return (by_slug, unclaimed).

    THE RULE (ruling 2026-11-04): a distinct caveat line may appear at most once in the
    whole body. Walk the topics in `position` order; the first section that HAS a given
    caveat claims it and renders it in place. The body-wide tail then lists only the
    distinct caveats no section claimed — a safety net for ownerless holes, not a copy of
    what was already said. Measured motivation: of 851 published words only ~123 were
    model prose and 709 were our own caveat text, repeated because every topic that read
    a partial source re-rendered the same admission and the tail repeated it again.

    DEDUPLICATION IS BY THE LINE'S ACTUAL TEXT, never by similarity. Two sources whose
    holes *look* alike remain two caveats: a merge that loses which source is stale is a
    lie, and coverage honesty outranks brevity. Nothing is dropped to fit — every distinct
    caveat in the candidate set comes back either claimed or in `unclaimed`.
    """
    by_slug: dict[str, list[str]] = {tc.topic.slug: [] for tc in candidate_set.topics}
    claimed: dict[str, str] = {}
    # ordered by position so the earliest section claims first (deterministic)
    for tc in sorted(candidate_set.topics, key=lambda t: (t.topic.position, t.topic.slug)):
        for line in caveat_lines(candidate_set, slug=tc.topic.slug):
            if line in claimed:
                continue                      # an earlier section already said it
            claimed[line] = tc.topic.slug
            by_slug[tc.topic.slug].append(line)
    # the tail: distinct caveats NO section claimed. Order follows the topics so it is
    # reproducible; text identity, not similarity.
    unclaimed = [line for line in caveat_lines(candidate_set) if line not in claimed]
    return by_slug, unclaimed


# The model is shown coverage notes and (per prompt rule 6) repeats them as CAVEAT: lines.
# Ours are the verbatim source_health text; the model's echo is the SAME admission in a
# different wording, which is exactly the duplication the exactly-once rule forbids.
MODEL_CAVEAT_RE = re.compile(r"^\s*" + re.escape(CAVEAT_SENTINEL_PREFIX), re.IGNORECASE)


def strip_traceability_tags(text: str) -> str:
    """Remove [event:N] / [conflict:N] from MODEL PROSE — after the ids have been read.

    The tags serve traceability (prompt rule 3 asks the model to tag every sentence), and
    `_tagged_ids` runs in parse_model_output BEFORE composition, so the ids are already in
    Section.event_ids/conflict_ids and from there into brief.event_ids/conflict_ids. The
    tag itself is our bookkeeping, not the reader's: it must not sit in the body of record.
    Ordering is the whole safety argument — strip first and the ids are lost.
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        stripped = KEY_RE.sub("", line)
        # tidy the spacing the removal leaves behind, without touching the words
        stripped = re.sub(r"[ \t]{2,}", " ", stripped).rstrip()
        out.append(stripped)
    return "\n".join(out)


def clean_section_text(text: str) -> str:
    """Strip from MODEL OUTPUT the two things that are ours, not the model's.

    1. Leading '## ...' heading lines. `_prose_regions()` already states the rule —
       "headings are ours (topic labels), not the model's prose" — but the composer used
       to append the model's text verbatim after writing its own heading, so a model that
       (correctly, per prompt rule 7) wrote its own heading produced the section twice.
       Measured live 2026-11-04: the published body began
       '## Waiting on me / ## Waiting on me / 3 item(s) / ...'.
    3. CAVEAT: lines the MODEL wrote. The model is given coverage notes and repeats them
       as its own CAVEAT: lines; ours are the verbatim source_health text and are the
       authoritative copy. Keeping both is the same admission stated twice in two
       wordings — the duplication the exactly-once rule exists to remove. Ours is
       re-emitted by the composer, in the section that claims it.
    2. PROMPT_SCAFFOLD_RE lines — bare counters echoed from the prompt's old
       '  N item(s): <n>' scaffolding line. A brief that prints '3 item(s)' is the
       machine narrating its own plumbing at the user.

    Both are removed HERE, at the definition, so no downstream renderer has to cope.
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if HEADING_RE.match(line):
            continue                      # ours by definition; we write the heading
        if PROMPT_SCAFFOLD_RE.match(stripped):
            continue                      # machine bookkeeping, never prose
        if MODEL_CAVEAT_RE.match(line):
            continue                      # ours is verbatim; this is a second copy
        out.append(line)
    cleaned = strip_traceability_tags("\n".join(out).strip())
    # The MODEL's emptiness token never reaches the body: translate it to the sentence.
    # An empty section still says it is empty — it just says it in words.
    if EMPTY_SECTION_TOKEN in cleaned:
        cleaned = cleaned.replace(EMPTY_SECTION_TOKEN, EMPTY_SECTION_SENTENCE)
        if cleaned.strip() == EMPTY_SECTION_SENTENCE:
            return cleaned
    # a section that was nothing but scaffolding becomes empty, which render_body turns
    # into the emptiness sentence rather than a blank panel
    return cleaned


def render_body(candidate_set: CandidateSet, sections: Sequence[Section],
                window_line: str) -> str:
    """Assemble the markdown that gets stored. Generated content is verbatim from the
    sections — minus anything that is structurally ours (see clean_section_text); the
    window line and the caveats are OURS and are appended after the prose.

    The caveats are computed HERE rather than passed in, because every call site must
    carry them — including the empty day, which has no prose to attach them to
    (docs/17 §4.4: "nothing needs you today", PLUS the coverage caveats). An argument
    a caller can forget is a hole a caller can forget.
    """
    claims, unclaimed = claim_caveats(candidate_set)
    rendered = set()
    chunks: list[str] = []
    for section in sections:
        chunks.append(f"## {section.label}")
        body = clean_section_text(section.text)
        chunks.append(body if body else EMPTY_SECTION_SENTENCE)
        # the hole is rendered by the FIRST section that has it, in that section's own
        # place; the tail below carries only what no section claimed. A distinct caveat
        # therefore appears at most once in the body.
        for caveat in claims.get(section.slug, []):
            chunks.append(caveat)
            rendered.add(caveat)
        chunks.append("")
    chunks.append(COVERAGE_LINE_PREFIX + " " + window_line)
    for caveat in unclaimed:
        chunks.append(caveat)
        rendered.add(caveat)
    # Belt and braces: if a section is missing from `sections` (a model that omitted a
    # topic), its claimed holes would not be rendered at all. Never drop an admission
    # because the prose is malformed — the tail carries them instead.
    for line in caveat_lines(candidate_set):
        if line not in rendered:
            chunks.append(line)
    return "\n".join(chunks).strip() + "\n"


# --------------------------------------------------------------------------- #
# 6. VERIFICATION — this is the guard, and it decides `status`
# --------------------------------------------------------------------------- #
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_NAME_CANDIDATE_RE = re.compile(r"\b[A-Z][A-Za-z0-9'_-]{1,}\b")
# Words that look like names because they are capitalised. Only a hardcoded handful:
# every other capitalised token must exist in a candidate row (rule: no invented names).
NON_NAME_WORDS = frozenset({
    "a", "an", "the", "and", "but", "or", "so", "if", "no", "not", "is", "are", "was",
    "were", "be", "been", "has", "have", "had", "do", "does", "did", "will", "would",
    "can", "could", "may", "might", "must", "should", "you", "your", "yours", "we", "us",
    "our", "ours", "they", "them", "their", "it", "its", "he", "she", "him", "her", "his",
    "hers", "i", "me", "my", "mine", "this", "that", "these", "those", "there", "here",
    "when", "while", "after", "before", "since", "until", "today", "tonight", "tomorrow",
    "yesterday", "now", "then", "also", "only", "still", "already", "again", "just",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
    "sep", "sept", "oct", "nov", "dec", "am", "pm", "ok", "okay", "please", "nothing",
    "needs", "need", "waiting", "on", "in", "at", "of", "to", "for", "from", "with",
    "by", "as", "up", "out", "off", "over", "under", "about", "into", "than", "more",
    "most", "less", "least", "all", "any", "some", "each", "every", "both", "other",
    "new", "old", "first", "last", "next", "later", "early", "late", "high", "low",
    "headline", "caveat", "nothing_needs_you_today", "coverage", "note", "event",
    "conflict", "sms", "calendar", "eventlog", "notification", "infra", "ledger",
    "email", "score", "items", "item", "people",
    # topic labels/instructions are ours; a section may echo its own label verbatim
})


# CLOSED-CLASS WORDS — matched case-insensitively, never treated as entity claims.
#
# WHY THIS EXISTS, and why it is ONE list instead of a growing pile.
# `names_in()` treats a capitalised token as a claim about an entity, but English
# capitalises the FIRST word of every sentence. So a model writing "Additionally, ..."
# or "Several items need you" is making a grammatical choice, not naming anyone. This
# guard has now failed live briefs three times on exactly this: 'Additionally' and
# 'Furthermore' (2026-11-04), then 'Several' and 'Another' (2026-11-05) — and each time
# the fix was to add two words. That whack-a-mole shape was the bug; the class, not the
# occurrences, is what has to be closed.
#
# WHAT MAKES A WORD ELIGIBLE FOR THIS LIST: it belongs to a CLOSED WORD CLASS — a
# grammatical category English does not add new members to — and it is not something a
# reasonable person could name a person. That is the whole test. Categories below, and a
# word is listed because it is in one of them, NOT because it once annoyed the guard.
#
# DELIBERATELY NOT ALLOWED TO GROW TO COVER NOUNS OR NAMES. Adding "bill", "case",
# "support" — or a real first name — because it showed up capitalised in one brief is how
# this guard gets quietly switched off while still looking strict. This is the same shape
# as the two earlier failures of this guard (person_id IS NULL hiding row text; snake_case
# `kind` invisible to a capitalised-token regex): the fix belongs in the DEFINITION, not
# in the allowlist. test_the_closed_class_list_contains_no_nouns pins it.
#
# If this list is ever still not enough, the answer is NOT more words — it is to stop
# treating sentence-initial capitals as entities at all (only flag capitalised tokens that
# are NOT sentence-initial). That is a rule change and needs a decision, not a patch.
_CLOSED_CLASS_CATEGORIES = (
    ("determiners",
     "a an the this that these those each every either neither some any no none both all "
     "another other others such whatever whichever whose"),
    ("quantifiers",
     "one two three four five six seven eight nine ten eleven twelve twenty thirty forty "
     "fifty hundred thousand million several many much more most less least few fewer "
     "enough plenty half dozen couple"),
    ("pronouns",
     "i me my mine myself you your yours yourself he him his himself she her hers herself "
     "it its itself we us our ours ourselves they them their theirs themselves who whom "
     "someone somebody something anyone anybody anything everyone everybody everything "
     "nobody nothing"),
    ("conjunctions",
     "and but or nor so yet because although though while whereas if unless until since "
     "whether where whenever wherever how why"),
    ("prepositions",
     "about above across after against along among around at before behind below beneath "
     "beside between beyond by despite down during except for from in inside into near of "
     "off on onto out outside over past per through throughout to toward towards under "
     "underneath up upon via with within without"),
    ("auxiliaries",
     "am is are was were be been being do does did doing have has had having can could may "
     "might must shall should will would"),
    ("sentence-adverbs",
     "additionally afterwards again ago almost also alternatively always anyway anymore "
     "besides certainly consequently conversely either else equally especially eventually "
     "ever finally first firstly furthermore hence here however instead lastly later "
     "likewise maybe meanwhile moreover namely naturally nearly never nevertheless next "
     "nonetheless not now notably obviously often once only otherwise overall perhaps "
     "previously probably quite rather rarely really secondly separately similarly simply "
     "sometimes soon specifically still subsequently then thereafter therefore thus today "
     "tomorrow tonight too ultimately unfortunately usually very well yesterday yet"),
)

CLOSED_CLASS_WORDS = frozenset(
    word for _category, _words in _CLOSED_CLASS_CATEGORIES for word in _words.split()
)

# Backwards-compatible alias: earlier tests and comments call this CONNECTIVES. It is now
# the closed-class list (a superset), kept as ONE definition rather than a second set so
# there is exactly one answer to "what may escape the name guard".
CONNECTIVES = CLOSED_CLASS_WORDS


def numbers_in(text: str) -> list[str]:
    return _NUMBER_RE.findall(text or "")


_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'_-]*")


def row_vocabulary(text: str) -> set[str]:
    """Every word token a candidate row's OWN text contains, lowercase.

    Deliberately a different question from `names_in()`: that one extracts what the
    *prose claims* is an entity (capitalised tokens), so it must stay narrow. This one
    is the set of words the rows actually contain, so it must be generous — including
    snake_case identifiers like `commitment_due_passed`, which are lowercase and would
    never be picked up by a capitalised-token regex.
    """
    out: set[str] = set()
    for tok in _WORD_RE.findall(text or ""):
        low = tok.lower()
        out.add(low)
        # `_WORD_RE` keeps a trailing apostrophe, so a name a row writes as 'Name' or
        # Name's would only ever enter as `name'` / `name's`, and the model's plain
        # `Name` was then "in no candidate row" (the 2026-11-14 failed brief, W-37).
        # Also admit the token with edge apostrophes and a possessive 's removed.
        bare = low.strip("'")
        if bare.endswith("'s"):
            bare = bare[:-2].strip("'")
        if bare:
            out.add(bare)
        for part in low.replace("-", "_").split("_"):
            if part:
                out.add(part)
    return out


def names_in(text: str) -> list[str]:
    out: list[str] = []
    for m in _NAME_CANDIDATE_RE.finditer(text or ""):
        tok = m.group(0)
        low = tok.lower()
        # TWO gates, both closed: the ad-hoc vocabulary list (ours) and the CLOSED WORD
        # CLASSES. The second is the principled one — a determiner, pronoun, preposition
        # or sentence adverb cannot be an entity claim however it is capitalised.
        if low in NON_NAME_WORDS or low in CLOSED_CLASS_WORDS:
            continue
        if tok not in out:
            out.append(tok)
    return out


def derived_numbers(candidate_set: CandidateSet) -> set[str]:
    """Numbers the generator itself is permitted to state.

    Only the bookkeeping the generator writes itself: each topic's item count, the
    total, and every digit string in the window line / caveat lines it will append.
    Those are DERIVED from the candidate set and the run instant (AGENTS rule 9), so
    reading them back out of `window_prose`/`caveat_lines` is the honest source — the
    number checked is the number written.
    """
    allowed: set[str] = {str(len(tc.candidates)) for tc in candidate_set.topics}
    allowed.add(str(len(candidate_set.all_candidates())))
    allowed.update(numbers_in(window_prose(candidate_set.window)))
    for line in caveat_lines(candidate_set):
        allowed.update(numbers_in(line))
    # the window bounds themselves are quoted verbatim on the window line
    for bound in (candidate_set.window.start_utc, candidate_set.window.effective_start_utc,
                  candidate_set.window.end_utc):
        if bound:
            allowed.update(numbers_in(bound))
    return allowed


def known_names(candidate_set: CandidateSet) -> set[str]:
    """Every entity token the generated prose is allowed to use.

    WHAT THIS CHECK IS FOR (docs/17 §4.2): the model must not introduce an entity the
    candidate rows never mention. It is NOT "nothing proper-noun-ish outside the person
    table" — that was the first version of this function and it was WRONG ON REAL DATA.

    Why the person-table-only version was wrong: it whitelisted `c.participants`, the
    topic labels and the ALICE/BOB/CHILD/ME placeholders. But a conflict raised by the
    detector routinely has `person_id IS NULL` — measured on the live read model
    2026-11-04: the three conflicts in the first real brief all had no resolved person,
    so they had NO participants at all, and every proper noun sitting in their
    title/detail (`<name>`, `Commitment`, ...) was invisible here while being plainly
    visible to the model in the prompt. The model quoted the rows it was handed and the
    guard called that an invention — three false positives in the first live run. A
    guard that cannot see the input it is meant to check is not strict, it is blind.

    So a name is known when it appears in ANY candidate row's own text (title, summary,
    body, kind, participants), in the METADATA the prompt shows verbatim (source,
    channel — the 2026-11-25 nightly: the model's faithful "Notifications arrived …"
    on a notification/email-only day), or is ours (topic labels). Nothing else changed:
    a name in NO candidate row still fails, which the suite re-plants after this
    widening.
    """
    names: set[str] = {"ALICE", "BOB", "CHILD", "ME"}
    for c in candidate_set.all_candidates():
        for p in c.participants:
            names.add(p)
            names.update(p.split())
        # the row's own text: every word it contains, including snake_case identifiers
        # (conflict.kind) and lowercase words a capitalised-token regex would miss
        names.update(row_vocabulary(c.searchable_text()))
        # The METADATA the prompt shows verbatim (build_prompt: `{c.source}/{c.channel}`)
        # is grounded input the same way row text is. This is the 2026-11-11 lesson again
        # (see the docstring below): on the 2026-11-25 nightly the model's honest
        # "Notifications arrived from contacts, alarms, and promotional emails" was
        # rejected because none of those words sit in row text — the candidates were 12
        # `source=notification` + 2 `source=email` rows, and the words describe exactly
        # what the prompt showed. `source` is a closed enum (schema CHECK), so this
        # vocabulary is contract-pinned, not hand-curated: no whack-a-mole.
        names.update(row_vocabulary(f"{c.source} {c.channel or ''}"))
    for tc in candidate_set.topics:
        names.add(tc.topic.label)
        names.add(tc.topic.slug)
        names.update(tc.topic.label.split())
    # The set is compared case-insensitively by the caller; store lowercase so the
    # comparison is one rule rather than two.
    return {n.lower() for n in names}


def _name_grounded(low: str, names: set[str]) -> bool:
    """Is a lower-cased capitalised token grounded in the candidate vocabulary?

    The exact form first; then its two morphological twins, because the model writes
    ENGLISH INFLECTIONS of grounded words — 'Notifications' for the enumerated
    'notification', 'Reminder' for a body that said 'reminders'. Both twins stem from
    a word that is ITSELF grounded, so a fabricated name gains no reach from this rule
    (nothing grounds 'Zorblax' because 'Zorblaxs' or 'Zorblax' would also have to exist).
    One comparison rule for the whole bag; no per-word lists anywhere.
    """
    if low in names:
        return True
    if low.endswith("s") and low[:-1] in names:
        return True
    return low + "s" in names


# The generator-authored blocks of `body`. Their numbers are ours and are checked
# against `derived_numbers` instead of against the candidate rows.
COVERAGE_LINE_PREFIX = "_Coverage:_"


def _region_label(kind: str) -> str:
    """Label used in verification messages for a body region."""
    return "body" if kind == "prose" else "body (generator-written)"


def _prose_regions(body: str) -> list[tuple[str, str]]:
    """Body split into (kind, text) where kind is 'prose' (model-written) or
    'generator' (the window line and the caveat lines we append ourselves). The
    headline is always prose. Splitting here is what keeps "the model may only repeat
    candidate numbers" from being diluted by our own bookkeeping numbers."""
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    kind = "prose"

    def flush():
        nonlocal buf
        if buf:
            out.append((kind, "\n".join(buf)))
            buf = []

    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(COVERAGE_LINE_PREFIX) or stripped.startswith(CAVEAT_SENTINEL_PREFIX):
            flush()
            out.append(("generator", stripped))
            continue
        if stripped.startswith("## "):
            # headings are ours (topic labels), not the model's prose
            flush()
            out.append(("generator", stripped))
            continue
        buf.append(line)
    flush()
    return out


def verify_brief(candidate_set: CandidateSet, row: BriefRow) -> list[str]:
    """docs/17 §4, literally. Returns problems; empty means publishable.

      1. TRACEABILITY — event_ids/conflict_ids non-empty and inside the candidate set.
      2. NO INVENTED QUANTITIES — every digit-string and person-name in headline/body
         occurs in a candidate row or is a count derived from that set.
      3. COVERAGE HONESTY — a topic whose candidates came from a partial source states
         the hole.
      4. EMPTY IS A REAL ANSWER — a topic with no candidates says
         NOTHING_NEEDS_YOU_TODAY and nothing else.
      5. word_count is WRITTEN by save_brief, not derived by the schema — so it IS a
         writer-side value and is checked at write time, not here. (It used to say the
         opposite; that comment outlived the column it described.)

    Plus the window/stamp guards, because a brief is *served* with its window, and a
    naive or inverted stamp on a published row is the same defect class.
    """
    problems = Problems()

    # --- window and stamps: the row's own contract -------------------------------
    try:
        _assert_utc(row.window_end_utc, "window_end_utc")
        if row.window_end_utc != candidate_set.window.end_utc:
            problems.add(
                "window-stamp",
                f"window_end_utc {row.window_end_utc} is not the run instant "
                f"{candidate_set.window.end_utc} the candidates were selected against",
            )
    except WindowError as exc:
        problems.add("window-stamp", str(exc))
    if row.window_start_utc is not None:
        try:
            _assert_utc(row.window_start_utc, "window_start_utc")
            if not row.window_end_utc > row.window_start_utc:
                problems.add(
                    "window-stamp",
                    f"inverted window: window_end_utc {row.window_end_utc} is not after "
                    f"window_start_utc {row.window_start_utc}",
                )
        except WindowError as exc:
            problems.add("window-stamp", str(exc))
    try:
        _assert_utc(row.generated_at, "generated_at")
    except WindowError as exc:
        problems.add("window-stamp", str(exc))
    if not _is_iso_day(row.brief_date):
        problems.add("brief-date",
                     f"brief_date {row.brief_date!r} is not a 'YYYY-MM-DD' local calendar day")

    # --- 1. traceability ----------------------------------------------------------
    set_event_ids = {c.id for c in candidate_set.all_candidates() if c.kind == "event"}
    set_conflict_ids = {c.id for c in candidate_set.all_candidates() if c.kind == "conflict"}
    if not row.event_ids and not row.conflict_ids and candidate_set.all_candidates():
        problems.add(
            "traceability",
            "event_ids and conflict_ids are both empty, but the candidate set had rows — "
            "a brief you cannot trace is a decorative paraphrase",
        )
    for i in row.event_ids:
        if i not in set_event_ids:
            problems.add("traceability",
                         f"event id {i} is not in the candidate set the prompt was built from")
    for i in row.conflict_ids:
        if i not in set_conflict_ids:
            problems.add("traceability",
                         f"conflict id {i} is not in the candidate set the prompt was built from")

    # --- STRUCTURE: exactly one heading per enabled section, in `position` order -----
    # The class of defect the verification layer exists to catch. A duplicated heading or
    # a missing one is a structural lie: the reader sees a section twice, or a topic the
    # brief claims to cover with no place for it. Measured live 2026-11-04 the published
    # body began '## Waiting on me / ## Waiting on me' and NOTHING flagged it, because a
    # heading line is classified generator-owned and names are unchecked there.
    headings: list[str] = []
    for line in (row.body or "").splitlines():
        m = HEADING_RE.match(line)
        if m:
            headings.append(m.group(1).strip())
    expected = [tc.topic.label for tc in candidate_set.topics]
    if headings != expected:
        dupes = sorted({h for h in headings if headings.count(h) > 1})
        detail = f"duplicate heading(s) {dupes}" if dupes else "headings out of order or missing"
        problems.add(
            "body-structure",
            f"body structure: expected exactly one heading per topic in position order "
            f"{expected}, found {headings} ({detail})",
        )

    # --- CAVEAT EXACTLY-ONCE: admitted, and not said twice --------------------------
    # Both directions matter. A MISSING caveat is a coverage lie (silence about a hole);
    # a DUPLICATED one is the boilerplate problem that made 709 of 851 published words our
    # own admissions. Deduplication is by the line's actual text — never a similarity
    # merge, which could lose which source is stale.
    body_lines = [line.strip() for line in (row.body or "").splitlines()]
    caveat_texts = [line for line in body_lines
                    if line.startswith(CAVEAT_SENTINEL_PREFIX)]
    counts: dict[str, int] = {}
    for line in caveat_texts:
        counts[line] = counts.get(line, 0) + 1
    duplicated = sorted(t for t, n in counts.items() if n > 1)
    if duplicated:
        problems.add(
            "caveat-exactly-once",
            f"body repeats {len(duplicated)} distinct caveat(s) — each appears "
            f"{sorted({counts[t] for t in duplicated})} time(s); a distinct admission "
            "belongs in the body exactly once, claimed by the first section that has it: "
            f"{[t[:60] for t in duplicated[:2]]}",
        )
    required = caveat_lines(candidate_set)
    missing = [line for line in required if line not in counts]
    if missing:
        problems.add(
            "caveat-exactly-once",
            f"body drops {len(missing)} caveat(s) the candidate set requires — every "
            f"distinct hole must be admitted at least once, coverage honesty outranks "
            f"brevity: {[t[:60] for t in missing[:2]]}",
        )

    # --- NO DECODER WORDS IN THE BODY: the audit, as a guard -------------------------
    # The body is the artifact of record — read by the API, by a human over SQL, and by
    # whatever is written next. Anything that reads as MACHINE CONFIGURATION rather than
    # prose must not be published: a reader should not need a key to read it aloud.
    # Audit of the live published body (2026-11-04) found three such markers, and they get
    # three different answers:
    #   NOTHING_NEEDS_YOU_TODAY : GONE — translated to EMPTY_SECTION_SENTENCE.
    #   [event:N] / [conflict:N] : GONE — the ids are extracted for traceability BEFORE
    #                              composition, then the tags are stripped from the prose.
    #   CAVEAT:                 : KEPT, deliberately — see below.
    for marker, why in ((EMPTY_SECTION_TOKEN,
                         "an emptiness token is machine vocabulary; the body says the "
                         "sentence instead"),
                        (KEY_TAG_MARKER, "a traceability tag is our bookkeeping; the ids "
                                         "are recorded in event_ids/conflict_ids")):
        if marker in (row.body or ""):
            problems.add(
                "body-structure",
                f"body contains {marker!r} — {why}",
            )
    # CAVEAT: is load-bearing, so it stays: the exactly-once guard and the coverage-honesty
    # check both locate admissions by this prefix, and it is the one marker a reader can
    # still parse as a label ("CAVEAT: ..."). Removing it would mean re-identifying
    # caveat lines by shape, which is how a source_health caveat containing a colon or a
    # numbering would be misread. Flagged for the record, not changed.

    # --- NO PROMPT SCAFFOLDING in the prose ------------------------------------------
    # Anything this module hands the model (or writes as bookkeeping) must never appear in
    # a published body. Generator-owned lines are exempt by SHAPE below: the coverage line
    # and the CAVEAT lines are ours and are required.
    scaffold = [line.strip() for line in (row.body or "").splitlines()
                if PROMPT_SCAFFOLD_RE.match(line.strip())]
    if scaffold:
        problems.add(
            "prompt-scaffolding",
            f"body leaks prompt scaffolding: {scaffold[:3]} — lines like these are the "
            "machine narrating its own plumbing, not prose",
        )

    # --- 3 + 4, per topic ---------------------------------------------------------
    sections_seen = 0
    candidates_walked = 0
    for tc in candidate_set.topics:
        slug = tc.topic.slug
        candidates_walked += len(tc.candidates)
        section_text = _section_text(row.body, tc.topic.label)
        if section_text:
            sections_seen += 1
        if not tc.candidates:
            if EMPTY_SECTION_SENTENCE not in section_text:
                problems.add(
                    "empty-topic-filler",
                    f"topic {slug}: no candidate rows, so the section must say "
                    f"\"{EMPTY_SECTION_SENTENCE}\" and nothing else — fabricating interest is "
                    "the same defect class as inventing a due date",
                )
        for p in tc.partial:
            # THE HOLE IS ADMITTED ONCE, SOMEWHERE IN THE BODY, not once per reader.
            # Under the exactly-once ruling the first section in position order claims a
            # caveat; a later section that reads the same partial source has nothing of
            # its own to say about it, and demanding it repeat the admission is exactly
            # the duplication that made 709 of 851 published words our own caveat text.
            # So the brief must carry the admission (per section, or anywhere in the
            # body) — the separately-asserted exactly-once check then prevents the same
            # admission from appearing twice.
            if not (_section_states_hole(section_text, p)
                    or _body_states_hole(row.body, p)):
                problems.add(
                    "coverage-honesty",
                    f"topic {slug}: candidates came from {p.source} (visibility=partial, "
                    f"connection {p.connection}) and the brief does not state that coverage hole",
                )
    # How much was actually walked is asserted, not assumed (rule 10): a guard that
    # inspected nothing must say so rather than report a clean brief.
    if candidate_set.topic_count and sections_seen == 0:
        problems.add(
            "guard-walk",
            f"verification found no section for any of the {candidate_set.topic_count} "
            "topics — the body is not the shape verification knows how to check",
        )
    if candidate_set.prompt_keys and candidates_walked < len(candidate_set.prompt_keys):
        problems.add(
            "guard-walk",
            f"verification walked {candidates_walked} candidate row(s) but the prompt "
            f"carried {len(candidate_set.prompt_keys)} — sections went unchecked",
        )

    # --- 2. no invented quantities, no invented names -------------------------------
    allowed_numbers = derived_numbers(candidate_set)
    candidate_text = " ".join(c.searchable_text() for c in candidate_set.all_candidates())
    candidate_numbers = set(numbers_in(candidate_text))
    # known_names() already returns lowercase (see its docstring); one comparison rule
    names = known_names(candidate_set)

    regions = [("headline", row.headline, "prose")] + [
        (label, text, kind) for kind, text in _prose_regions(row.body) for label in [_region_label(kind)]
    ]
    walked = 0
    for label, text, kind in regions:
        walked += 1
        for n in numbers_in(text):
            if n in candidate_numbers or n in allowed_numbers:
                continue
            problems.add(
                "number-not-in-candidates",
                f"{label}: number {n!r} appears in no candidate row and is not a count "
                "derived from the candidate set",
            )
        # Names are checked in MODEL-WRITTEN prose only. The generator block is our own
        # text: the topic labels and the verbatim source_health caveat (which names
        # collectors and says things like "RCS ... never arrive"). Checking our own
        # vocabulary against the candidate rows would reject an honest brief for
        # reproducing an admission it is required to reproduce — and widening the
        # allowed-names set to swallow arbitrary caveat words would gut the guard.
        if kind != "prose":
            continue
        for name in names_in(text):
            if _name_grounded(name.lower(), names):
                continue
            problems.add("name-not-in-candidates",
                         f"{label}: name {name!r} appears in no candidate row")

    # A walk that inspected no region is a guard bug, not a clean brief (rule 10).
    if walked < 2 * max(len(candidate_set.topics), 1):
        problems.add("guard-walk",
                     f"quantity check walked only {walked} region(s) — the headline/body split failed")

    return problems


def _is_iso_day(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _section_text(body: str, label: str) -> str:
    """The body slice belonging to one heading ('## <label>'). Absent heading => ''."""
    out: list[str] = []
    active = False
    for line in (body or "").splitlines():
        m = HEADING_RE.match(line)
        if m:
            active = m.group(1).strip().lower() == label.strip().lower()
            continue
        if active:
            out.append(line)
    return "\n".join(out).strip()


def _body_states_hole(body: str, p: PartialVisibility) -> bool:
    """Is the hole admitted ANYWHERE in the brief? Under exactly-once a caveat is claimed
    by one section and may be rendered by whichever section or by the tail."""
    return _section_states_hole(body or "", p)


def _section_states_hole(section_text: str, p: PartialVisibility) -> bool:
    """Does the prose carry the hole? Either our verbatim caveat line (connection or
    source named), or the brief's own words: the source named AND a coverage word."""
    if CAVEAT_SENTINEL_PREFIX in section_text and (p.connection in section_text or p.source in section_text):
        return True
    low = section_text.lower()
    mentions_source = p.source.lower() in low or p.connection.lower() in low
    coverage_word = any(word in low for word in (
        "partial", "incomplete", "only", "never", "hole", "gap", "not backfillable",
        "rolling window", "missing", "absent", "cannot", "can't",
    ))
    return mentions_source and coverage_word


# --------------------------------------------------------------------------- #
# 7. orchestration: selection -> prompt -> model -> parse -> verify -> status
# --------------------------------------------------------------------------- #
@dataclass
class BuiltBrief:
    """Everything the run produced, kept together so the caller can log/inspect the
    candidate set that verification ran against rather than re-deriving it."""

    row: BriefRow
    candidate_set: CandidateSet
    prompt: Prompt
    sections: list[Section] = field(default_factory=list)
    raw_output: str = ""

    @property
    def status(self) -> str:
        return self.row.status


def window_prose(window: Window) -> str:
    """One sentence about what this brief covers. The first run must SAY it looked back
    24 h and no further (docs/17 §2); later runs say when the previous one ended."""
    if window.first_run:
        return (
            f"First brief: this is the first one, so it looks back "
            f"{human_duration(window.effective_start_utc, window.end_utc)} to "
            f"{window.end_utc} and no earlier."
        )
    return (
        f"This brief covers the {human_duration(window.start_utc, window.end_utc)} since the "
        f"previous brief ended ({window.start_utc}); earlier rows were already summarised."
    )


def build_brief(con: sqlite3.Connection, *,
                run_instant: datetime | None = None,
                model_call: Callable[[Sequence[Mapping[str, str]]], str] | None = None,
                model_id: str = LOCAL_MODEL_ID,
                dry_run: bool = False) -> BuiltBrief:
    """Everything except the save. `model_call` is injected so the suite never needs a
    GPU or a network (docs/17 §7.2); the default is `call_local_model`.

    `status` is decided by `verify_brief` and by nothing else:
      * model unreachable -> status='failed'. Nothing is served, and the window does
                             NOT advance (only a published brief moves it), so the
                             next run covers these rows again.
      * verification red  -> status='failed', every problem recorded on the row.
      * verification clean-> status='published'.
    """
    run_instant = run_instant or now_utc()
    window = resolve_window(con, run_instant)
    topics = load_topics(con)
    candidate_set = select_candidates(con, topics, window, run_instant)
    prompt = build_prompt(candidate_set)
    candidate_set.prompt_keys = list(prompt.candidate_keys)
    coverage_line = COVERAGE_LINE_PREFIX + " " + window_prose(window)

    row = BriefRow(
        brief_date=local_brief_date(run_instant),   # LOCAL day, ZoneInfo-derived — see local_brief_date
        generated_at=iso_utc(run_instant),
        headline="",
        body="",
        model=model_id,
        window_start_utc=window.start_utc,
        window_end_utc=window.end_utc,
        event_ids=[c.id for c in candidate_set.all_candidates() if c.kind == "event"],
        conflict_ids=[c.id for c in candidate_set.all_candidates() if c.kind == "conflict"],
    )

    if dry_run:
        row.status = "draft"
        return BuiltBrief(row=row, candidate_set=candidate_set, prompt=prompt)

    # ---- empty day: "nothing needs you today", assembled from the candidate set
    # alone. Calling a model to say nothing happened is how filler gets generated.
    if not candidate_set.all_candidates():
        sections = [
            Section(slug=tc.topic.slug, label=tc.topic.label, text=EMPTY_SECTION_SENTENCE)
            for tc in candidate_set.topics
        ]
        row.headline = "Nothing needs you today."
        row.body = render_body(candidate_set, sections, window_prose(window))
        _finish(candidate_set, row, sections)
        return BuiltBrief(row=row, candidate_set=candidate_set, prompt=prompt, sections=sections)

    call = model_call or call_local_model
    try:
        raw = call(prompt.as_messages())
    except BriefError as exc:
        return _failed(candidate_set, row, prompt, f"local model call failed: {exc}")
    except Exception as exc:  # a stub raising anything is still a failed brief
        return _failed(candidate_set, row, prompt, f"local model call failed: {type(exc).__name__}: {exc}")

    headline, sections = parse_model_output(raw, candidate_set)
    row.headline = headline or f"Brief for {row.brief_date}"
    row.body = render_body(candidate_set, sections, window_prose(window))

    # The row's ids are the prompt's candidate ids UNION whatever the prose tagged — so
    # a tag the model invented reaches the verifier instead of being filtered away.
    row.event_ids = sorted(set(row.event_ids) | {i for s in sections for i in s.event_ids})
    row.conflict_ids = sorted(set(row.conflict_ids) | {i for s in sections for i in s.conflict_ids})

    _finish(candidate_set, row, sections)
    return BuiltBrief(row=row, candidate_set=candidate_set, prompt=prompt,
                      sections=sections, raw_output=raw)


def _finish(candidate_set: CandidateSet, row: BriefRow, sections: Sequence[Section]) -> None:
    problems = verify_brief(candidate_set, row)
    row.problems = problems
    if problems:
        row.status = "failed"
        # The failure is recorded ON the row (it stays in the table for debugging, it is
        # never served) so a reader of the table can see why it was rejected.
        row.body = (
            row.body
            + "\n_VERIFICATION FAILED — this brief was not published_\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\n"
        )
    else:
        row.status = "published"


def _failed(candidate_set: CandidateSet, row: BriefRow, prompt: Prompt, why: str) -> BuiltBrief:
    row.status = "failed"
    _p = Problems()
    _p.add("model-call", why)
    row.problems = _p
    row.headline = "Brief not generated (local model unavailable)."
    row.body = (
        "## Generation failed\n\n"
        f"{why}\n\n"
        + COVERAGE_LINE_PREFIX + " " + window_prose(candidate_set.window) + "\n"
    )
    return BuiltBrief(row=row, candidate_set=candidate_set, prompt=prompt)


# The value that identifies THIS generator in ingest_run.collector_ver. A version number
# that does not exist would be a fabrication; what is honest is the script plus the model
# id it drove, because that is what a reader needs to tell runs apart.
COLLECTOR_VER_PREFIX = "brief.py"


def collector_version(model_id: str | None) -> str:
    return f"{COLLECTOR_VER_PREFIX}/{model_id or 'unknown-model'}"


def record_ingest_run(con: sqlite3.Connection, *, started_at: str, finished_at: str,
                      ok: bool, rows_upserted: int, window_start: str | None,
                      window_end: str | None, model_id: str | None,
                      error: str | None = None) -> int:
    """Write ONE ingest_run row for this generator run. Published and failed BOTH.

    Why both, rather than only failures: "the job ran and worked" and "the job ran and
    failed" are the same fact type, and recording only failures makes a MISSING run
    indistinguishable from a run that crashed before it could write anything. A broken
    generator must not look like a quiet day.

    APPEND-ONLY, unlike `brief`. Two runs on the same date produce TWO rows: the brief
    table supersedes (one row per brief_date, guarded by brief_day_uniq), but a run log
    that superseded would erase the evidence that a day failed once and was then repaired.
    So there is deliberately no upsert and no delete here.

    source='lifeos' — this layer reporting on its own scheduled work. That is a statement
    about run OUTCOMES, not about collector freshness, so source_health is deliberately NOT
    written for it (see this function's sibling note and schema.sql): a self-reported
    "freshness" for our own layer would be a number with no witness.

    `rows_upserted` is OBSERVED — what this run actually wrote to `brief` — not a constant.
    `rows_in` is honestly 0: nothing was read upstream.
    """
    cur = con.execute(
        "INSERT INTO ingest_run (source, started_at, finished_at, rows_in, rows_upserted,"
        "                        ok, error, window_start, window_end, collector_ver)"
        " VALUES ('lifeos',?,?,0,?,?,?,?,?,?)",
        (started_at, finished_at, int(rows_upserted), 1 if ok else 0, error,
         window_start, window_end, collector_version(model_id)),
    )
    return int(cur.lastrowid)


def sanitised_error(row: BriefRow) -> str | None:
    """The `error` text for ingest_run: a CATEGORY SUMMARY, never the verifier's prose.

    A verification message embeds quoted tokens from the model's output — the invented
    name, the fabricated number. Those are exactly what the guard exists to catch, and
    ingest_run.error is a durable table: pasting them there is how a fabricated person's
    name becomes infrastructure. So this reads the categories recorded at the point each
    problem was produced (see Problems.add) and never the text.
    """
    if row.status == "published":
        return None
    problems = row.problems
    summary = problems.summary() if isinstance(problems, Problems) else f"{len(problems)} problem(s)"
    which = "verification failed" if row.status == "failed" else row.status
    return f"brief {which}: {summary}"


def save_brief(con: sqlite3.Connection, row: BriefRow) -> int:
    """Insert the brief. `brief_day_uniq` allows one row per brief_date:
      * a previous PUBLISHED brief for the same day is replaced (a re-run of tonight's
        job supersedes it — docs/17: superseded by a new brief_date rather than
        updated in place);
      * a previous failed/draft row for the same day is replaced too;
      * an existing PUBLISHED brief is NEVER destroyed by a failed run: the failed row
        is filed under the next free date slot and the problem is noted on it.
    `word_count` is WRITTEN here, not derived. It used to be a STORED generated column
    whose formula counted SPACES — so no word separated only by a newline was counted and
    every run of spaces counted twice. On the live published row it stored 349 beside a
    366-word body. SQLite cannot count whitespace runs in an expression, so the only
    honest source of an exact word count is the code that wrote the body: this function.

    THE INVARIANT, and why it is computed ONCE:

        body_text = row.body
        stored    = len(body_text.split())
        written   = stored          # the same variable, not a second computation

    Two computations can disagree, and the disagreement IS the bug — a number stored
    beside text it does not describe is the same defect class as a UI printing "0 events,
    0 conflicts". So the count is derived from the exact string handed to INSERT, in the
    same statement. After the insert, the row is then READ BACK and compared to the count
    we meant to write — that is a guard on the WRITE (wrong column order, a trigger, a
    future migration), not a second computation of the value.
    """
    # ONE body string, ONE count, in this order, used for both the INSERT and the check.
    body_text = row.body
    stored_word_count = len(body_text.split())
    existing = con.execute(
        "SELECT id, status FROM brief WHERE brief_date = ?", (row.brief_date,)
    ).fetchone()
    target_date = row.brief_date
    if existing is not None:
        if existing[1] == "published" and row.status == "failed":
            target_date = _next_free_date(con, row.brief_date)
            # keep the existing categories, and record this note under one of them so
            # summary() stays a closed vocabulary (it is not a verification failure; it is
            # the writer's own bookkeeping and is filed as a window note)
            note = (f"a published brief already exists for {row.brief_date}: kept it and "
                    f"filed this failed run under {target_date}")
            existing_cats = (row.problems.categories()
                             if isinstance(row.problems, Problems) else [])
            combined = Problems()
            for _cat, _msg in zip(existing_cats or ["window-stamp"] * len(row.problems),
                                  row.problems):
                combined.add(_cat, _msg)
            combined.add("window-stamp", note)
            row.problems = combined
        else:
            con.execute("DELETE FROM brief WHERE id = ?", (existing[0],))
    cur = con.execute(
        "INSERT INTO brief (brief_date, generated_at, model, headline, body,"
        "                   event_ids, conflict_ids, window_start_utc, window_end_utc,"
        "                   status, word_count)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (target_date, row.generated_at, row.model, row.headline, body_text,
         json.dumps(row.event_ids), json.dumps(row.conflict_ids),
         row.window_start_utc, row.window_end_utc, row.status, stored_word_count),
    )
    row.brief_date = target_date
    brief_id = int(cur.lastrowid)
    # WRITE-TIME INVARIANT: re-read what actually landed and compare it to the count we
    # meant to write. This is not the "two computations" the docstring warns about — the
    # value is not recomputed, it is READ BACK, so any disagreement means the write itself
    # was wrong (a wrong column order, a trigger, a future migration) and the brief must
    # not be served.
    landed = con.execute("SELECT body, word_count FROM brief WHERE id = ?",
                         (brief_id,)).fetchone()
    if landed is None:
        raise BriefError(f"brief {brief_id} vanished immediately after insert")
    if landed[1] != stored_word_count:
        raise BriefError(
            f"word_count invariant violated: wrote {stored_word_count} for a "
            f"{len(body_text.split())}-word body but the row holds {landed[1]}"
        )
    return brief_id


def _next_free_date(con: sqlite3.Connection, day: str) -> str:
    taken = {r[0] for r in con.execute("SELECT brief_date FROM brief")}
    d = date.fromisoformat(day)
    for _ in range(400):
        d = d + timedelta(days=1)
        if d.isoformat() not in taken:
            return d.isoformat()
    raise BriefError("no free brief_date within 400 days")


# --------------------------------------------------------------------------- #
# 8. the read side: what the API is allowed to serve
# --------------------------------------------------------------------------- #
def _row_to_dict(con: sqlite3.Connection, r: sqlite3.Row) -> dict:
    return {
        "id": r["id"],
        "brief_date": r["brief_date"],
        "generated_at": r["generated_at"],
        "model": r["model"],
        "headline": r["headline"],
        "body": r["body"],
        # written by save_brief as len(body.split()) and re-read; never recomputed here,
        # so the payload and the body it describes cannot drift apart
        "word_count": r["word_count"],
        "event_ids": json.loads(r["event_ids"]),
        "conflict_ids": json.loads(r["conflict_ids"]),
        "window_start_utc": r["window_start_utc"],
        "window_end_utc": r["window_end_utc"],
        "status": r["status"],
    }


def brief_to_publish(con: sqlite3.Connection) -> dict | None:
    """THE question the API asks (docs/16 `GET /brief/latest`): which brief is served?

    Returns a `published` row or None — never a draft, never a failed one. This is the
    single function that decides serveability; everything else in this module only
    writes rows. `None` is answered by the API as `not_generated`, not as an empty 200.
    """
    con.row_factory = sqlite3.Row
    r = con.execute(
        "SELECT id, brief_date, generated_at, model, headline, body, word_count,"
        "       event_ids, conflict_ids, window_start_utc, window_end_utc, status"
        "  FROM brief WHERE status = 'published'"
        " ORDER BY brief_date DESC, id DESC LIMIT 1"
    ).fetchone()
    return None if r is None else _row_to_dict(con, r)


def latest_published_brief(con: sqlite3.Connection) -> dict | None:
    """Alias kept so callers read naturally; identical guarantee (published only)."""
    return brief_to_publish(con)


def brief_for_date(con: sqlite3.Connection, brief_date: str) -> dict | None:
    """A specific day's brief — published only, same guarantee as brief_to_publish."""
    con.row_factory = sqlite3.Row
    r = con.execute(
        "SELECT id, brief_date, generated_at, model, headline, body, word_count,"
        "       event_ids, conflict_ids, window_start_utc, window_end_utc, status"
        "  FROM brief WHERE status = 'published' AND brief_date = ? LIMIT 1",
        (brief_date,),
    ).fetchone()
    return None if r is None else _row_to_dict(con, r)


# --------------------------------------------------------------------------- #
# 9. CLI
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# The swap lock (W-34, 2026-11-14)
# --------------------------------------------------------------------------- #
# build.sh replaces the served file with `mv`, holding `<db>.swap.lock` EXCLUSIVELY from its
# state read to its post-swap check. A write connection opened before that `mv` points at the
# replaced file, and what it writes is lost with it. So the write path takes the same lock
# SHARED, THEN opens its write connection (never the other way round), and releases it after
# closing. Not obtainable within SWAP_LOCK_WAIT_S -> SwapLockError, nothing written.
SWAP_LOCK_WAIT_S = 15.0
SWAP_LOCK_POLL_S = 0.05


def swap_lock_path(db_path: Path | str) -> str:
    return f"{db_path}.swap.lock"


@contextlib.contextmanager
def swap_lock_shared(db_path: Path | str, *, timeout: float | None = None):
    wait = SWAP_LOCK_WAIT_S if timeout is None else timeout
    path = swap_lock_path(db_path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC, 0o644)
    except OSError as exc:
        # A lock that cannot be made is never skipped: an unlocked write is the bug.
        raise SwapLockError(f"cannot open the swap lock {path}: {exc.__class__.__name__}")
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SwapLockError(
                        f"{path} stayed held for {wait:g} s (a rebuild is swapping the file)")
                time.sleep(SWAP_LOCK_POLL_S)
        yield
    finally:
        os.close(fd)     # closing the descriptor releases the lock


def open_db(path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a read model. `path` defaults to DB_PATH; every caller in the test suite
    passes the scratch DB explicitly (AGENTS rule 4)."""
    target = Path(path) if path is not None else DB_PATH
    if not target.is_file():
        raise SystemExit(
            f"{target} does not exist. Create it first:\n"
            "  python3 -c \"import sqlite3;"
            f"sqlite3.connect({str(target)!r}).executescript(open('schema.sql').read())\""
        )
    if readonly:
        # mode=ro AND query_only: a read-only run must be unable to write even if a
        # caller forgets to commit. (A dry run writes nothing, and this proves it.)
        con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        con.execute("PRAGMA query_only = ON")
        con.row_factory = sqlite3.Row
        return con
    con = sqlite3.connect(target, timeout=30)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    con.row_factory = sqlite3.Row
    return con


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Generate one nightly brief (docs/17).")
    p.add_argument("--db", default=None, help="read model path (default readmodel/lifeos.db)")
    p.add_argument("--date", default=None,
                   help="pin brief_date as a LOCAL (America/Chicago) calendar day, YYYY-MM-DD")
    p.add_argument("--now", default=None,
                   help="run instant, canonical UTC (default: now). Replays and tests.")
    p.add_argument("--dry-run", action="store_true",
                   help="select + prompt only: print shapes, call no model, write nothing")
    p.add_argument("--print-prompt", action="store_true", help="print the prompt (dry runs)")
    p.add_argument("--model-url", default=LOCAL_MODEL_URL, help="local vLLM chat completions URL")
    p.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS,
                   help="drafts the model may write before the run is recorded as failed "
                        f"(default {DEFAULT_ATTEMPTS}); every draft passes the same verifier")
    return p


# REDRAFTING — the verifier's verdict is fed back, the verifier itself is not relaxed.
#
# Why this exists (2026-11-13): the first unattended-shaped run on a fresh build wrote an
# honest brief and was rejected for ONE token — a sentence that began with the plural of
# one of our own source names, which the name guard read as an entity nobody had
# mentioned. That is the same family as the three failures recorded above
# CLOSED_CLASS_WORDS, and that comment is right that growing an allowlist is how a guard
# gets switched off quietly. So nothing is added to any list here. Instead the model is
# told exactly what the checker refused and writes the brief again; the new draft goes
# through the SAME checks, and only a draft that passes all of them is published. A real
# invention is handled the same way — the model has to drop it or the run fails.
#
# Only problems the prose can fix are worth a second draft. A model that cannot be
# reached, a bad window stamp or a guard that walked nothing are OUR faults: redrafting
# would spend model calls and change nothing, so those fail on the first attempt.
DEFAULT_ATTEMPTS = 3
REDRAFTABLE_CATEGORIES = frozenset({
    "traceability", "body-structure", "caveat-exactly-once", "prompt-scaffolding",
    "coverage-honesty", "empty-topic-filler", "name-not-in-candidates",
    "number-not-in-candidates",
})
REDRAFT_NOTE = (
    "\n\nREDRAFT. An automatic checker rejected your previous draft of this brief for the "
    "reasons listed below. Write the whole brief again, following every rule above. Do not "
    "use the rejected words or numbers at all — rephrase the sentence so it does not need "
    "them, and state nothing that is not in the rows above.\n"
)


def is_redraftable(row: "BriefRow") -> bool:
    problems = row.problems
    if not isinstance(problems, Problems) or not problems:
        return False
    return set(problems.categories()) <= REDRAFTABLE_CATEGORIES


def redrafting(call: Callable[[Sequence[Mapping[str, str]]], str],
               problems: Sequence[str]) -> Callable[[Sequence[Mapping[str, str]]], str]:
    """Wrap a model call so the LAST message also carries the checker's verdict.

    The note is appended to the existing user message rather than sent as a new turn: the
    prompt stays one instruction block, and the rows the model must stay inside are still
    directly above the thing it is being told to fix."""
    note = REDRAFT_NOTE + "\n".join(f"- {p}" for p in problems)

    def wrapped(messages: Sequence[Mapping[str, str]]) -> str:
        msgs = [dict(m) for m in messages]
        msgs[-1]["content"] = msgs[-1]["content"] + note
        return call(msgs)
    return wrapped


def resolve_run_instant(*, now: str | None, day: str | None) -> datetime:
    """--now wins; --date pins a LOCAL calendar day (noon local, which is unambiguous and
    never round-trips a UTC truncation); otherwise the wall clock."""
    if now:
        return parse_utc(now)
    if day:
        d = date.fromisoformat(day)              # ValueError handled by the caller
        instant = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BRIEF_TZ)
        if local_brief_date(instant) != day:
            raise WindowError(f"--date {day} does not survive ZoneInfo: {local_brief_date(instant)}")
        return instant
    return now_utc()


def run(args, *, model_call: Callable[[Sequence[Mapping[str, str]]], str] | None = None) -> int:
    target = Path(args.db).expanduser() if args.db else DB_PATH
    try:
        run_instant = resolve_run_instant(now=args.now, day=args.date)
    except ValueError as exc:
        print(f"bad --date/--now: {exc}", file=sys.stderr)
        return EXIT_ARGS
    except WindowError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ARGS

    # The run's own clock, taken before any work so started_at <= finished_at and the
    # ingest_run row describes the whole attempt rather than its tail.
    started_at = now_utc().strftime(UTC_FMT)
    attempts = 1 if args.dry_run else max(1, getattr(args, "attempts", DEFAULT_ATTEMPTS))
    try:
        # Selection reads through a READ-ONLY handle even on a real run. The write connection is
        # opened later, fresh, under the swap lock: a handle opened here, before the model
        # call, would point at the replaced file if a rebuild swapped in meanwhile.
        con = open_db(target, readonly=True)
        call = model_call
        for attempt in range(1, attempts + 1):
            built = build_brief(con, run_instant=run_instant, model_call=call,
                                dry_run=args.dry_run)
            if (args.dry_run or built.row.status == "published" or attempt == attempts
                    or not is_redraftable(built.row)):
                break
            # Categories only on this line: the journal is durable too. The problem text
            # itself goes back to the local model and nowhere else.
            print(f"draft {attempt} of {attempts} rejected "
                  f"({built.row.problems.summary()}); asking the model to redraft")
            call = redrafting(model_call or call_local_model, list(built.row.problems))
    except sqlite3.Error as exc:
        print(f"cannot read the read model at {target}: {exc}", file=sys.stderr)
        return EXIT_WINDOW
    except BriefError as exc:
        print(f"brief not written: {exc}", file=sys.stderr)
        return EXIT_WINDOW

    row, cset = built.row, built.candidate_set
    if not args.dry_run:
        con.close()
    if args.dry_run:
        print(f"db: {target}")
        print(f"brief_date (local America/Chicago): {row.brief_date}")
        print(f"window: start={row.window_start_utc} end={row.window_end_utc} "
              f"first_run={cset.window.first_run}")
        print(f"topics walked: {cset.topic_count}")
        for tc in cset.topics:
            print(f"  {tc.topic.position} {tc.topic.slug}: {len(tc.candidates)} candidate(s)"
                  f" of max {tc.topic.max_items}, partial sources:"
                  f" {[p.source for p in tc.partial] or 'none'}")
            for c in tc.candidates:
                print(f"    [{c.key}] {c.source:<12} {c.clock_phrase:<24} score={c.attention_score:.2f}")
        # deduped: a conflict linked to a topic's source appears once per topic, and
        # printing [1, 2, 2] reads like a defect when it is the same row twice
        print(f"candidate ids: event={sorted(set(row.event_ids))}"
              f" conflict={sorted(set(row.conflict_ids))}")
        if args.print_prompt:
            print("--- prompt (system) ---")
            print(built.prompt.system)
            print("--- prompt (user) ---")
            print(built.prompt.user)
        # A DRY RUN WRITES NOTHING — no brief row AND no ingest_run row. A dry run is not
        # an execution: logging it as one would let a preflight inflate the run log and
        # make "the job last ran at" a lie. Enforced structurally too: open_db(readonly)
        # sets PRAGMA query_only, so a write would raise rather than succeed quietly.
        print("dry run: no brief row and no ingest_run row written")
        return EXIT_OK

    try:
        with swap_lock_shared(target):
            con = open_db(target)       # fresh, AFTER the lock: see the swap-lock note above
            try:
                try:
                    brief_id = save_brief(con, row)
                    con.commit()
                except sqlite3.IntegrityError as exc:
                    con.rollback()
                    print(f"database rejected the brief, nothing written: {exc}", file=sys.stderr)
                    return EXIT_FAILED
                except BriefError as exc:
                    # a writer bug (e.g. the word_count invariant). Roll back and record the RUN
                    # as failed -- the job did run, and it must not vanish from the run log just
                    # because it wrote no brief row.
                    con.rollback()
                    print(f"writer refused the brief: {exc}", file=sys.stderr)
                    record_ingest_run(con, started_at=started_at,
                                      finished_at=now_utc().strftime(UTC_FMT),
                                      ok=False, rows_upserted=0,
                                      window_start=row.window_start_utc,
                                      window_end=row.window_end_utc, model_id=row.model,
                                      error="brief writer refused the row: writer-invariant")
                    con.commit()
                    return EXIT_FAILED
                # ONE ingest_run row per run, published or failed, written in the same
                # transaction scope as the brief so the two cannot disagree about whether this
                # run happened.
                record_ingest_run(con, started_at=started_at,
                                  finished_at=now_utc().strftime(UTC_FMT),
                                  ok=row.status == "published", rows_upserted=1,
                                  window_start=row.window_start_utc,
                                  window_end=row.window_end_utc,
                                  model_id=row.model, error=sanitised_error(row))
                con.commit()
            finally:
                con.close()
    except SwapLockError as exc:
        print(f"brief not written: {exc}", file=sys.stderr)
        return EXIT_LOCKED

    print(f"brief id={brief_id} date={row.brief_date} status={row.status} "
          f"events={len(row.event_ids)} conflicts={len(row.conflict_ids)}")
    for problem in row.problems:
        print(f"  problem: {problem}")
    return EXIT_OK if row.status == "published" else EXIT_FAILED


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
