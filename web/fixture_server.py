#!/usr/bin/env python3
"""fixture_server.py — a stdlib-only stand-in for the lifeos API, for developing `web/`.

Why this exists: `api/main.py` is being written concurrently against
[`docs/16-api-contract.md`](../docs/16-api-contract.md). The UI must not be developed against a
moving target, and it must not reach a real read model (that file is full of personal data —
`AGENTS.md` rule 2). So this serves the **contract shapes** from a small **synthetic** fixture and
nothing else.

  * Every person is `ALICE`, `BOB`, `CHILD`, `ME`; every address is `@example.test`; every
    timestamp is invented. There is **no** real content here and none may be added — see
    `readmodel/README.md` §0 (a real `persons.role` cell embedding a child's date of birth was
    already redacted from this repo once).
  * It is not a mock of the API's *internals*. It is a mock of its *wire shape*, so that if the
    contract changes, this file changes with it and the UI is forced to notice.

Usage
-----
    python3 web/fixture_server.py                # http://127.0.0.1:8411
    python3 web/fixture_server.py --port 8412 --profile empty
    python3 web/fixture_server.py --profiles     # list them

Routes (contract §3 + §2)
-------------------------
    GET  /health                 GET  /inbox?limit=&before=
    GET  /timeline?from=&to=     GET  /infra
    GET  /brief/latest           GET  /crossref?event_id=
    GET  /debrief/latest         GET  /debrief?date=&kind=&slot=
    GET  /debrief/audio?date=&kind=&slot=   (Range; a small ogg made by ffmpeg at first request)
    POST /dismiss                {"kind": "conflict"|"event", "id": N}
    POST /debrief/ask            {"ask_id": "...", "state": "done"|"not_yet"|"wrong"|"open", "note": "..."}
    POST /debrief/ask/break      {"ask_id": "..."}   (W-56: "Not the same thing"; profile `debrief-carried` only)

Plus `GET /` and `GET /web/*` — the directory next to this file, served as plain static files, so
one command gives you the whole app:

    python3 web/fixture_server.py        # then open http://127.0.0.1:8411/

Profiles
--------
    live       the full honest case: partial/dead notes, a `none` collector, mixed crossrefs,
               mixed `time_basis`.  (default)
    empty      every route answers 200 with `results: []` and the same `data_notes`, and
               `/brief/latest` answers `status: "not_generated"`. This is the "quiet day that is
               still honest" case — the one the UI must not render as a blank panel.
    notgen     `empty`, plus `/brief/latest` returns `status: "not_generated"` with a `brief_topic`
               list (first-run, topics exist, no brief yet).
    blank      nothing but the envelope. No `data_notes` at all, and no `status` on the brief.
               **This is the failure mode**, not a supported state: the UI must visibly complain
               rather than look quiet. Deliberately served so the defence can be tested.
    error      500 on every data route, with a body.

Nothing is persisted: `/dismiss` mutates an in-memory dict that resets when the process restarts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
_RM_DIR = os.path.abspath(os.path.join(HERE, "..", "readmodel"))
if _RM_DIR not in sys.path:
    sys.path.insert(0, _RM_DIR)
import pillars as _pillars  # noqa: E402

PILLAR_ORDER = _pillars.PILLAR_ORDER
PILLAR_SLUGS = _pillars.PILLAR_SLUGS
PILLAR_FILTER_VALUES = frozenset(PILLAR_SLUGS) | frozenset({"unclassified"})


def _empty_pillar_counts() -> dict[str, int]:
    return {slug: 0 for slug in _pillars.PILLAR_ORDER} | {"unclassified": 0}


def _tally_pillars(values) -> dict[str, int]:
    counts = _empty_pillar_counts()
    for v in values:
        k = v if v in PILLAR_SLUGS else "unclassified"
        counts[k] += 1
    return counts


def _tag_inbox_row(row: dict) -> dict:
    if row["kind"] == "conflict":
        p, psrc = _pillars.classify_conflict(
            kind=row.get("conflict_kind") or "",
            title=row.get("display_title") or row.get("title"),
            detail=row.get("summary"),
        )
    else:
        p, psrc = _pillars.classify_event(
            source=row.get("source") or "",
            title=row.get("display_title") or row.get("title"),
            summary=row.get("summary"),
            channel=row.get("channel"),
        )
    row["pillar"] = p
    row["pillar_source"] = psrc
    return row

# ---------------------------------------------------------------------------
# Synthetic fixture. Names, addresses, titles — all invented.
# ---------------------------------------------------------------------------

# A fixed "now" keeps the fixture deterministic across runs. Everything is derived
# from it, so ages/stalenesses are stable and screenshots are reproducible.
NOW = datetime(2026, 11, 3, 22, 40, 11, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**kw) -> str:
    return iso(NOW - timedelta(**kw))


def ahead(**kw) -> str:
    return iso(NOW + timedelta(**kw))


# ---------------------------------------------------------------------------
# Injection probes
#
# Every user-visible string below arrives over HTTP like real data does. If any of it
# ever reached a DOM sink as markup, the page would execute it. The fixture carries it
# in the default profile on purpose: an injection test that only runs in a special mode
# is a test that stops running.
# ---------------------------------------------------------------------------

PROBES = {
    "img":        '<img src=x onerror="window.__XSS=1">',
    "script":     '<script>window.__XSS=1</scr' + 'ipt>',
    "svg":        '<svg onload="window.__XSS=1">',
    "quote":      '"><img src=x onerror="window.__XSS=1">',
    "entity":     '&lt;img src=x onerror=alert(1)&gt;',
    "javascript": 'javascript:window.__XSS=1',
}

#: the needle every probe contains, so a test can assert the text survived verbatim
PROBE_NEEDLE = "onerror"

# --- §2 data_notes: computed per-route in the real API; here, one honest set per route. ---
#
# These carry the two facts the whole UI exists to surface:
#   * `partial` — the feed arrives, but with a declared hole (RCS 1:1 never arrives).
#   * `dead`    — the collector is not collecting; its window is UNKNOWN, not empty.
# A `dead` note changes how an empty result is rendered. `partial` changes it too, less loudly.

NOTE_SMS_PARTIAL = {
    "connection": "sms-sync",
    "status": "partial",
    "note": "RCS 1:1 threads never arrive. The channel that goes quiet is the one you would "
            "most want to see, so a lack of messages here is not evidence that there was "
            "nothing to see.",
}
NOTE_KDE_DEAD = {
    "connection": "sms-sync:kdeconnect",
    "status": "dead",
    "note": "In error since 2026-04-19. Its window is UNKNOWN, not empty.",
}
NOTE_FUNNEL_PARTIAL = {
    "connection": "notification",
    "status": "partial",
    "note": "The funnel retains roughly 3 days. Notifications older than that are gone, not absent.",
}
NOTE_CALENDAR_PARTIAL = {
    "connection": "calendar",
    "status": "partial",
    "note": "Rolling window only (2 days back, 14 forward). Calendar history is not backfillable.",
}
NOTE_EMAIL_PARTIAL = {
    "connection": "email",
    "status": "partial",
    "note": "On-demand importer, not scheduled. No history before its first run, and one "
            "mailbox is not connected at all.",
}
NOTE_EVENTLOG_OK = {
    "connection": "eventlog",   # note: no probe here on purpose — see below
    "status": "ok",
    "note": "Bootstrapped 2026-10-27. Nothing in it predates that.",
}
# `/weather` has no `connection` row: the note is computed from the snapshot file's own
# `fetched_at_utc` (docs/16 §3). These two are the only states the client must distinguish
# from "calm": stale (real, old) and dead (not collected).
NOTE_WEATHER_OK = {
    "connection": "weather", "status": "ok", "visibility": "full",
    "rows_visible": 1, "staleness_seconds": 120,
    "coverage_start": None, "coverage_end": None, "cadence": None,
    "note": "Open-meteo snapshot fetched 2 min ago",
}
NOTE_WEATHER_STALE = {
    "connection": "weather", "status": "partial", "visibility": "partial",
    "rows_visible": 1, "staleness_seconds": 4 * 3600,
    "coverage_start": None, "coverage_end": None, "cadence": None,
    "note": "Open-meteo snapshot fetched 4 h ago; collector staleness exceeds 3 h",
}
NOTE_WEATHER_DEAD = {
    "connection": "weather", "status": "dead", "visibility": "none",
    "rows_visible": 0, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": None,
    "note": "No weather snapshot: readmodel/weather.py has not run, or ran after the file "
            "was removed. Its window is UNKNOWN, not 'no weather'.",
}

# --- W-39: the read model's own build age (contract §2 `readmodel` note, §3 /health). ---
#
# `read_model` is what /health publishes (api/main.py `provenance()`). The age is derived here
# from `built_at` against the frozen NOW, exactly as the API derives it against its clock, so
# the stamp, the age and the sentence cannot disagree (contract rule 9). `live` is built 4
# minutes ago; `stale-build` is 47 minutes — past the API's 30-minute line
# (`BUILD_STALE_AFTER_SECONDS`), i.e. the refresh timer has missed three ticks.
BUILD_AGE_FRESH_S = 4 * 60
BUILD_AGE_STALE_S = 47 * 60
BUILD_STALE_AFTER_S = 30 * 60       # mirrors api/main.py; the fixture only needs the verdict


def read_model_block(age_s: int) -> dict:
    return {
        "state": "current",
        "built_at": iso(NOW - timedelta(seconds=age_s)),
        "built_age_seconds": age_s,
        "build": "stale" if age_s > BUILD_STALE_AFTER_S else "fresh",
        "built_schema_sha256": "f" * 64,
        "expected_schema_sha256": "f" * 64,
        "matches": True,
        "meta_keys": ["built_at", "schema_sha256"],
    }


def note_readmodel_stale() -> dict:
    """The API's `readmodel` note for a build older than 30 minutes, same wording and shape."""
    prov = read_model_block(BUILD_AGE_STALE_S)
    return {
        "connection": "readmodel",
        "status": "partial",
        "severity": 1,
        "visibility": "partial",
        "note": "read model was last built %d minutes ago — the refresh timer has stopped or "
                "its builds are failing, so everything on this screen is at least that old "
                "(see `systemctl --user status lifeos-refresh`)" % (BUILD_AGE_STALE_S // 60),
        "rows_visible": None, "staleness_seconds": None, "cadence": None,
        "coverage_start": None, "coverage_end": None,
        "provenance": prov,
    }


NOTE_MEALS_OK = {
    "connection": "meals", "status": "ok", "visibility": "full",
    "rows_visible": 4, "staleness_seconds": 0,
    "coverage_start": None, "coverage_end": None, "cadence": "live",
    "note": "4/7 dinners planned (this week) from meals.example.com.",
}
NOTE_MEALS_DEAD = {
    "connection": "meals", "status": "dead", "visibility": "none",
    "rows_visible": 0, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": "live",
    "note": "Meal app (meals.example.com) could not be reached. Dinner plan is UNKNOWN, not empty.",
}
NOTE_MEDIA_OK = {
    "connection": "media", "status": "ok", "visibility": "full",
    "rows_visible": 5, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": "2h",
    "note": "5 curated pick(s) across 5 trusted channel(s)",
}
NOTE_MEDIA_DEAD = {
    "connection": "media", "status": "dead", "visibility": "none",
    "rows_visible": 0, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": "2h",
    "note": "media curator has not run yet — Watch shelf is unknown, not empty",
}

NOTES = {
    "inbox": [NOTE_SMS_PARTIAL, NOTE_KDE_DEAD, NOTE_FUNNEL_PARTIAL, NOTE_CALENDAR_PARTIAL,
              NOTE_EMAIL_PARTIAL],
    "timeline": [NOTE_SMS_PARTIAL, NOTE_KDE_DEAD, NOTE_FUNNEL_PARTIAL, NOTE_EVENTLOG_OK],
    "infra": [NOTE_SMS_PARTIAL, NOTE_KDE_DEAD, NOTE_FUNNEL_PARTIAL, NOTE_CALENDAR_PARTIAL],
    "brief": [NOTE_SMS_PARTIAL, NOTE_KDE_DEAD],
    "weather": [NOTE_WEATHER_OK],
    "meals": [NOTE_MEALS_OK],
    "media": [NOTE_MEDIA_OK],
    "calendar": [NOTE_CALENDAR_PARTIAL],
    "mail": [NOTE_EMAIL_PARTIAL],
    "search": [NOTE_SMS_PARTIAL, NOTE_KDE_DEAD, NOTE_FUNNEL_PARTIAL, NOTE_CALENDAR_PARTIAL, NOTE_EMAIL_PARTIAL],
    "crossref": [NOTE_CALENDAR_PARTIAL, NOTE_EMAIL_PARTIAL, NOTE_SMS_PARTIAL],
    "dismiss": [NOTE_SMS_PARTIAL],
    "proposals": [],
    "ledger": [NOTE_EVENTLOG_OK],
}


# --- W-40: the words on a row. ---------------------------------------------------------
# On the wire these five fields are CHOSEN BY THE READ MODEL (`v_inbox`, readmodel/schema.sql)
# and only passed through by the API (docs/16 §3). A fixture cannot run that SQL, so each row's
# words are written out here in the same shape and wording, and every number in a sentence is
# DERIVED from the row's own `waiting_since_utc` (never typed) — a hand-written "16 days" next
# to a date a day away would encode the bug the guard exists to catch (AGENTS.md rule 9).
CHICAGO = ZoneInfo("America/Chicago")


def _spoken(stamp: str) -> str:
    """'Wed Oct 28, 2:30 pm' — the read model's spoken local time (America/Chicago)."""
    d = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(CHICAGO)
    return f"{d.strftime('%a %b')} {d.day}, {d.hour % 12 or 12}:{d.strftime('%M')} {'am' if d.hour < 12 else 'pm'}"


def _quiet_for(days: int) -> str:
    return f"Nothing on your usual thread for {days} day{'' if days == 1 else 's'} — they may have moved to RCS or iMessage"


WHY = {
    "commitment_due_passed": "You committed to this, and nothing on record shows it was done.",
    "silent_1to1_channel": "Your usual one-to-one text thread has gone quiet, so the conversation has probably "
                           "moved to another app and what you can see of it may be incomplete.",
    "unexplained_event": "This calendar event has no message or mail around it that mentions it, so the plan "
                         "behind it may be somewhere this system cannot see.",
    "stale_source": "This feed has stopped reporting, so what you see from it may be out of date.",
    "notification": "This notification came with buttons such as Reply, and it has not been dismissed.",
    "event": "This asks something of you and has not been dismissed.",
}


def _words(title, line, since, label, why) -> dict:
    return {"display_title": title, "display_line": line, "waiting_since_utc": since,
            "label": label, "display_why": why}

# --- §3 /inbox — v_inbox rows. Ordering: conflicts first, then events by score. ---

INBOX = [
    {
        "kind": "conflict",
        "id": 412,
        "conflict_kind": "silent_1to1_channel",
        "title": "The 1:1 thread with ALICE has been silent for 9 days",
        "summary": "Last message 9 days ago on a channel that usually carries several a day. "
                   "RCS threads never arrive, so this may be a collection gap rather than silence.",
        "source": "sms",
        "source_store": "sms",
        "channel": "1:1",
        "occurred_at_utc": ago(days=9, hours=2),
        "time_basis": "local_naive",
        "attention_score": 0.471,
        "band": "today",
        "about": [{"person_id": 1004, "role": "adult"}],
        "addressable_by": {"channel": "1:1"},
    },
    {
        "kind": "conflict",
        "id": 418,
        "conflict_kind": "commitment_due_passed",
        "title": "A commitment from the BOB thread passed its due date",
        "summary": "Due yesterday, nothing sent since. The upstream row is never resolved, so this "
                   "stays open until dismissed here.",
        "source": "sms",
        "source_store": "sms",
        "channel": "1:1",
        # THE DETECTOR'S CLOCK, not the event's (contract §3, §4 rule 5).
        #
        # Measured 2026-11-03 on the live DB, 616 linkable open conflicts: 0 equal to
        # their event's instant, only 6/616 inside a 5-7 h band, MEDIAN 77 h, max 210 h.
        # So the realistic gap is DAYS, not minutes — an earlier fixture gap of ~18 h
        # happened to sit in the misleading 5-7 h band and made the copy look like an
        # edge case. This one is 77 h, i.e. "flagged 3d ago", the common case.
        "occurred_at_utc": ago(days=3, hours=5),
        "time_basis": "local_naive",
        "attention_score": 0.402,
        "band": "today",
        "about": [{"person_id": 1002, "role": "adult"}],
        "addressable_by": {"event_id": 8807},
    },
    {
        "kind": "conflict",
        # the measured maximum gap: 210 h. Exists so the relative-time formatter is
        # exercised at the far end -- a 210 h gap must read as "9d ago", not something
        # absurd, and the detector-vs-event difference is largest here.
        "id": 419,
        "conflict_kind": "unexplained_event",
        "title": "A calendar block from last week still has no matching message",
        "summary": "Detected nine days after the block. The gap between the detector "
                   "and the underlying event is the normal case, not an anomaly.",
        "source": "calendar",
        "source_store": "events",
        "channel": "calendar",
        "occurred_at_utc": ago(days=8, hours=18),
        "time_basis": "utc",
        "attention_score": 0.288,
        "band": "soon",
        "about": [{"person_id": 1003, "role": "child"}],
        "addressable_by": {"event_id": 9103},
    },
    {
        "kind": "conflict",
        "id": 431,
        "conflict_kind": "stale_source",
        "title": "The kdeconnect SMS collector has not reported since 2026-04-19",
        "summary": "A stale SMS connector is the default state of this stack, not an incident. "
                   "Listed because it explains holes elsewhere.",
        "source": "sms",
        "source_store": "sms",
        "channel": None,
        "occurred_at_utc": ago(days=198),
        "time_basis": "utc",
        "attention_score": 0.058,
        "band": "noise",
        "about": [],
        "addressable_by": {"connection_id": 3},
    },
    {
        "kind": "conflict",
        "id": 440,
        "conflict_kind": "unexplained_event",
        "title": "A calendar block on <YYYY-MM-DD> has no matching message",
        "summary": "A 45-minute block with CHILD on the label, no message in the 3-day lead-up. "
                   "Calendar is a rolling window, so older blocks cannot be checked.",
        "source": "calendar",
        "source_store": "events",
        "channel": "calendar",
        "occurred_at_utc": ahead(days=1),
        "time_basis": "utc",
        "attention_score": 0.221,
        "band": "soon",
        "about": [{"person_id": 1003, "role": "child"}],
        "addressable_by": {"event_id": 9102},
    },
    {
        "kind": "event",
        "id": 8807,
        "conflict_kind": None,
        "title": "BOB sent a document that asks you to sign",
        "summary": "A one-page document. The body is not quoted here — this fixture carries "
                   "synthetic titles only.",
        "source": "sms",
        "source_store": "sms",
        "channel": "1:1",
        "occurred_at_utc": ago(hours=5, minutes=12),
        "time_basis": "local_naive",
        "attention_score": 0.335,
        "band": "soon",
        "about": [{"person_id": 1002, "role": "adult"}],
        "addressable_by": {"event_id": 8807},
    },
    {
        "kind": "event",
        "id": 8821,
        "conflict_kind": None,
        "title": "Email from ALICE asking for a confirmation by <YYYY-MM-DD>",
        "summary": "Inbound mail, classified as asking something of you.",
        "source": "email",
        "source_store": "gmail",
        "channel": "email",
        "occurred_at_utc": ago(hours=3),
        "time_basis": "utc",
        "attention_score": 0.281,
        "band": "soon",
        "about": [{"person_id": 1004, "role": "adult"}],
        "addressable_by": {"event_id": 8821},
    },
    {
        "kind": "event",
        "id": 8830,
        "conflict_kind": None,
        # probe: a payload that would execute if any string reached innerHTML
        "title": "Notification: a delivery window was moved <img src=x onerror=\"window.__XSS=1\">",
        "summary": "From the notification funnel. Probe payload follows: "
                   + PROBES["img"] + " end.",
        "source": "notification",
        "source_store": "funnel",
        "channel": "system",
        "occurred_at_utc": ago(hours=1, minutes=40),
        "time_basis": "utc",
        "attention_score": 0.194,
        "band": "fyi",
        "about": [],
        "addressable_by": {"event_id": 8830},
    },
]

# The words each fixture row carries, keyed by id (see the block above). The silent thread's
# "9 days" is the same figure the row's own detail text states, and its waiting_since_utc is that
# many days before the detector's instant — as the read model derives it.
_DUE_418 = ago(days=2, hours=3)
SILENT_DAYS = 9
INBOX_WORDS = {
    412: _words("ALICE: your texts have gone quiet", _quiet_for(SILENT_DAYS), ago(days=SILENT_DAYS),
                "Gone quiet", WHY["silent_1to1_channel"]),
    418: _words("Send the signed document back to BOB", f"Was due {_spoken(_DUE_418)}",
                _DUE_418, "Overdue", WHY["commitment_due_passed"]),
    419: _words("Dentist follow-up block", "Nothing in your messages mentions it — the plan may live somewhere else",
                None, "Unexplained", WHY["unexplained_event"]),
    431: _words("Your texts may be out of date", "It has stopped reporting, so recent items may be missing",
                None, "Out of date", WHY["stale_source"]),
    440: _words("A calendar block with CHILD", "Nothing in your messages mentions it — the plan may live somewhere else",
                None, "Unexplained", WHY["unexplained_event"]),
    8807: _words("Text from BOB", None, None, "Text", WHY["event"]),
    8821: _words("Email from ALICE asking for a confirmation", "Inbound mail, classified as asking something of you.",
                 None, "Email", WHY["event"]),
    # probe: a payload that would execute if any string reached innerHTML
    8830: _words("Delivery app: a delivery window was moved <img src=x onerror=\"window.__XSS=1\">",
                 "Probe payload follows: " + PROBES["img"] + " end.", None, "Delivery app", WHY["notification"]),
}
for _row in INBOX:
    _w = dict(INBOX_WORDS[_row["id"]])
    if _row["kind"] == "event":
        _w["waiting_since_utc"] = _row["occurred_at_utc"]      # an event waits from its own time
    _row.update(_w)
    _tag_inbox_row(_row)


# --- §3 /timeline — grouped by hour_bucket, threads inside. ---


def _thread(key, source, band, n, last_seen, preview, thread_len):
    return {"thread_key": key, "thread_len": thread_len, "source": source, "band": band,
            "n": n, "last_seen": last_seen, "preview": preview}


TIMELINE_GROUPS = [
    {"hour_bucket": iso(NOW)[:13], "threads": [
        _thread("sms:1:1:ALICE", "sms", "now", 3, ago(minutes=12),
                "ALICE — two messages, both truncated in this fixture", 14),
        _thread("notification:delivery", "notification", "fyi", 2, ago(minutes=40),
                "A delivery window was moved", 1),
    ]},
    {"hour_bucket": iso(NOW - timedelta(hours=1))[:13], "threads": [
        _thread("email:ALICE", "email", "soon", 1, ago(hours=1, minutes=5),
                "Confirmation requested by <YYYY-MM-DD>", 1),
        _thread("sms:group:household", "sms", "today", 5, ago(hours=1, minutes=30),
                "Household group — 5 messages", 9),
    ]},
    {"hour_bucket": iso(NOW - timedelta(hours=3))[:13], "threads": [
        _thread("eventlog:infra:disk", "infra", "noise", 1, ago(hours=3, minutes=2),
                "Disk usage crossed the warning threshold", 1),
        _thread("ledger:spend", "ledger", "noise", 4, ago(hours=3, minutes=20),
                "Four ledger entries", 1),
        # A calendar row, with the one-liner the FIXED importer writes: `event.summary` is the
        # thing's own text ("ALICE dentist follow-up"), not the row's `source/kind` coordinate.
        # This row exists so the live profile carries the W-26 shape at all — before it, no
        # profile in the suite had a calendar thread on /timeline, which is how
        # `calendar/calendar_event` reached a deployed screen with the suite green.
        _thread("cal:9f2c1a", "calendar", "soon", 2, ago(hours=3, minutes=40),
                "ALICE dentist follow-up", 2),
    ]},
    {"hour_bucket": iso(NOW - timedelta(days=1))[:13], "threads": [
        _thread("sms:1:1:BOB", "sms", "today", 7, ago(days=1, hours=2),
                "BOB — document thread", 3),
    ]},
]

# --- the `future-event` profile: the shape the LIVE API actually had on 2026-11-12 ---
#
# Why this profile exists: the live read model's newest event is a calendar row dated six
# days ahead of the collector run (`newest_event_utc` = 2026-11-18 while the build ran
# 2026-11-04), so `staleness_seconds` on both /health and /infra tiles is **negative**
# (measured: -494443 and -1192115). No other profile carried a negative age, so the client
# printed the literal words "newest event null old" and "stale null" on the deployed page
# while the whole suite stayed green. A fixture whose invented value is the *convenient*
# one is how a defect survives review, which is the failure mode AGENTS rule 10 names.
#
# The calendar and ledger previews used to be the live importer's placeholder strings,
# reproduced here **verbatim and unfixed**: `readmodel/import_events.py` wrote
# `summary = f"{source}/{kind}"` for every events.db row, so 41/41 calendar rows and
# 2,632/2,632 ledger rows carried `calendar/calendar_event` / `ledger/ledger_entry` as their
# one-liner and `/timeline` sent it as `preview` (measured on the deployed API 2026-11-12).
# That was a payload defect and the client was right not to paper over it. **W-26 fixed it
# where it was written** — the `summary` CHECK in `readmodel/schema.sql` plus the one-liner
# written by `import_events.py` — so these rows now carry the shape the FIXED importer
# produces: the row's own text, collapsed to one line.
#
# The `None` preview stays deliberately: it is the stated-unknown branch, and docs/16 §GET
# /timeline says NULL means *this source withholds a headline* (import_sms.py writes NULL on
# purpose). A committed fixture no longer carries the coordinate at all — `check_web.py`
# asserts the shape on **every** profile, and the planted copy that proves that guard can
# fail lives under `.agents/piv/timeline-row-title/` rather than in shipped fixture data.

TIMELINE_GROUPS_FUTURE = [
    {"hour_bucket": iso(NOW)[:13], "threads": [
        _thread("cal:9f2c1a", "calendar", "fyi", 2, ahead(days=6, hours=2),
                "School open evening", 29),
        _thread("sms:1:1:ALICE", "sms", "now", 3, ago(minutes=12),
                "ALICE — two messages, both truncated in this fixture", 14),
    ]},
    {"hour_bucket": iso(NOW - timedelta(hours=2))[:13], "threads": [
        _thread("notif:calendar", "notification", "fyi", 1, ago(hours=2, minutes=8),
                None, 6),
        _thread("ledger", "ledger", "noise", 4, ago(hours=2, minutes=30),
                "Groceries: receipt to file", 2632),
    ]},
]

# --- the `placeholder` profile: a PLANT, not a shape the fixed importer can produce ---
#
# AGENTS rule 10: a guard must be shown able to fail. `check_web.py` refuses a Timeline
# one-liner that is a `source/kind` coordinate (`assert_previews_name_a_thing`), and this
# profile serves two of them so the guard is exercised against the exact value that reached
# the deployed page: `calendar/calendar_event` on 41/41 calendar rows and
# `ledger/ledger_entry` on 2,632/2,632 ledger rows (docs/50-backlog.md W-26, measured on the
# 2026-11-04T05:23:39Z build, query 2026-11-12). That is what `readmodel/import_events.py`
# used to write; after W-26 the `summary` CHECK in `readmodel/schema.sql` makes it
# unwritable, so the value exists **only here** — as the plant that proves the net catches
# it. No honest profile may carry it.

TIMELINE_GROUPS_PLACEHOLDER = [
    {"hour_bucket": iso(NOW)[:13], "threads": [
        _thread("cal:9f2c1a", "calendar", "soon", 2, ago(hours=1, minutes=20),
                "calendar/calendar_event", 2),
        _thread("ledger:spend", "ledger", "noise", 4, ago(hours=1, minutes=35),
                "ledger/ledger_entry", 1),
        _thread("sms:1:1:ALICE", "sms", "now", 3, ago(minutes=12),
                "ALICE — two messages, both truncated in this fixture", 14),
    ]},
    {"hour_bucket": iso(NOW - timedelta(hours=3))[:13], "threads": [
        _thread("eventlog:infra:disk", "infra", "noise", 1, ago(hours=3, minutes=2),
                "Disk usage crossed the warning threshold", 1),
    ]},
]

#: /health for `future-event`: a future newest event, hence a NEGATIVE age.
HEALTH_FUTURE = {
    "ok": True,
    "db": {"event": len(INBOX), "conflict": 4, "person": 4, "fixture": True},
    # the live /health answers with `generated_at` too; omitting it here would exercise a
    # different client branch and hide the one the deployed page actually took.
    "generated_at": iso(NOW),
    "newest_event_utc": ahead(days=6, hours=2),
    "staleness_seconds": -int(6 * 86400 + 2 * 3600),
    "read_model": read_model_block(BUILD_AGE_FRESH_S),
}


def infra_future() -> list:
    """/infra for `future-event`: two honest-but-unformattable health rows.

    The calendar tile carries the live negative age (its newest row is 14 days forward),
    and one tile omits `staleness_seconds` entirely. Both are values the client must render
    as a stated unknown rather than as the word "null".
    """
    rows = json.loads(json.dumps(INFRA))
    for row in rows:
        if row["name"] == "calendar":
            row["health"]["staleness_seconds"] = -int(14 * 86400)
            row["health"]["window_end"] = ahead(days=14)
        if row["name"] == "eventlog":
            row["health"].pop("staleness_seconds", None)
    return rows


# --- §3 /infra — scope='source' rows, collectors nested under children. ---

INFRA = [
    {
        "name": "sms-sync", "display_name": "SMS / MMS sync", "status": "partial",
        "cadence": "15min", "last_successful_run": ago(minutes=9),
        "note": "RCS 1:1 threads never arrive. The declared hole, not an inference.",
        "health": {"visibility": "partial", "rows_visible": 41676,
                   "window_start": "2022-03-01T00:00:00Z", "window_end": ago(minutes=14),
                   "staleness_seconds": 540},
        "children": [
            {"name": "sms-sync:kdeconnect", "status": "dead", "note": "since 2026-04-19",
             "health": {"visibility": "none", "rows_visible": 0,
                        "window_start": None, "window_end": None,
                        "staleness_seconds": 16992000}},
            {"name": "sms-sync:kon", "status": "ok", "note": None,
             "health": {"visibility": "full", "rows_visible": 41500,
                        "window_start": "2022-03-01T00:00:00Z",
                        "window_end": ago(minutes=14), "staleness_seconds": 540}},
        ],
    },
    {
        "name": "notification", "display_name": "Notification funnel", "status": "partial",
        "cadence": "on-demand", "last_successful_run": ago(minutes=3),
        "note": "Retains roughly 3 days. posted_at is the device clock, received_at the server's.",
        # A PARTIAL window: bounded, known, but short.
        "health": {"visibility": "partial", "rows_visible": 2131,
                   "window_start": ago(days=4, hours=17), "window_end": ago(minutes=3),
                   "staleness_seconds": 180},
        "children": [],
    },
    {
        "name": "calendar", "display_name": "Calendar (Google Workspace)", "status": "partial",
        "cadence": "hourly", "last_successful_run": ago(minutes=37),
        "note": "Rolling window only: 2 days back, 14 forward. Nothing older exists anywhere.",
        "health": {"visibility": "partial", "rows_visible": 41,
                   "window_start": ago(days=2), "window_end": ahead(days=14),
                   "staleness_seconds": 2220},
        "children": [],
    },
    {
        "name": "email", "display_name": "Email (mailbox)", "status": "partial",
        "cadence": "on-demand", "last_successful_run": ago(hours=6),
        "note": "Not scheduled. One mailbox connected; no history before the first run.",
        "health": {"visibility": "partial", "rows_visible": 200,
                   "window_start": ago(days=30), "window_end": ago(hours=6),
                   "staleness_seconds": 21600},
        "children": [],
    },
    {
        "name": "zkr", "display_name": "Evidence → claims memory", "status": "ok",
        "cadence": "daily", "last_successful_run": ago(hours=2),
        "note": "daily_reviews exists but is empty — upstream designed the brief and never built it.",
        # A KNOWN, FULL window: bounded and complete. This is what "empty" is allowed to look like.
        "health": {"visibility": "full", "rows_visible": 0,
                   "window_start": ago(days=1), "window_end": ago(days=1),
                   "staleness_seconds": 7200},
        "children": [],
    },
    {
        "name": "eventlog", "display_name": "Event log (spine)", "status": "ok",
        "cadence": "daily", "last_successful_run": ago(hours=1),
        "note": "Bootstrapped 2026-10-27; nothing in it predates that.",
        "health": {"visibility": "full", "rows_visible": 3563,
                   "window_start": "2026-10-27T00:00:00Z", "window_end": ago(minutes=50),
                   "staleness_seconds": 3600},
        "children": [],
    },
]

# --- §3 /brief/latest — the tables are empty by design. ---

BRIEF_TOPICS = [
    {"slug": "waiting", "label": "Waiting on me", "weight": 0.5, "max_items": 3,
     "sources": ["sms", "email"], "pillar": None},
    {"slug": "today", "label": "Today", "weight": 0.3, "max_items": 3,
     "sources": ["calendar", "eventlog"], "pillar": None},
    {"slug": "infra", "label": "Infra", "weight": 0.2, "max_items": 2,
     "sources": ["infra"], "pillar": None},
]

BRIEF_NOT_GENERATED = {
    "status": "not_generated",
    "generated_at": None,
    "brief_date": None,
    "headline": None,
    "body": None,
    "word_count": 0,
    "model": None,
    "provenance": {"event_ids": [], "conflict_ids": []},
    "topics": BRIEF_TOPICS,
    # user-facing prose: what we know and do not know, never how it is stored
    "reason": "Nothing writes a brief yet. The feature was designed and never built, and no "
              "generator is scheduled here — so there is nothing to load, and this is the "
              "expected state rather than a quiet day.",
    # the machine detail, for whoever is debugging. The UI keeps this in settings, not
    # in the panel a person reads.
    "diagnostic": {"tables": ["brief", "brief_topic"], "rows": 0,
                   "writer": None, "scheduled": False},
    "results": [],
}

# A published brief, used only by `--profile live-brief` so the positive path can be seen too.
# A published brief, matching the REAL payload shape observed at 2026-11-04T04:19:51Z on
# the live API (one published brief, 340 words, window_start_utc null on the first run):
#
#   id, brief_date, generated_at, model, headline, body, event_ids, conflict_ids,
#   audio_path, audio_seconds, status, created_at, word_count,
#   window_start_utc, window_end_utc
#
# Two corrections this fixture now encodes, both of which were invisible at 32 words:
#   * `event_ids`/`conflict_ids` are TOP-LEVEL. The old fixture nested them under
#     `provenance`, so the renderer read a path the wire never has and printed
#     "0 events, 0 conflicts" for a brief citing one event and three conflicts.
#   * `window_start_utc: null` is a real first-run answer, not a missing value.
# The body is ~340 words like the real one: a card that looked fine at 32 words was never
# exercised at the length the generator actually produces.
# The brief body, in the SHAPE the current generator emits (measured 2026-11-04 on live
# brief id 5): four `##` sections in position order with no duplicates, one CAVEAT line per
# partial feed deduplicated across sections (four distinct), no bare "N item(s)" counter
# scaffolding, and the fixed empty-section sentinel where a topic produced no candidates.
#
# Built as LINES, not one paragraph, because the real body puts a heading and its prose on
# adjacent lines — the property that made a blank-line block splitter render `##` literally.
_BRIEF_SECTIONS = [
    ("Waiting on me", [
        "A long-running thread with ALICE has been silent for nine days, which on this "
        "account is unusual enough that it is worth one line rather than a list.",
        "Two commitments from the BOB thread have passed their dates without a reply, and "
        "the same thread asked for a signature that has not arrived.",
        "Neither is urgent in the way a fire is urgent, and both are the kind of thing that "
        "quietly becomes a problem at the third week rather than the third day.",
        "CAVEAT: sms-sync (sms) is only partially covered: RCS 1:1 threads never arrive.",
    ]),
    ("Today", [
        # Legacy shape: a body written before docs/17 decision 9 still carries the model's
        # `[event:N]` / `[conflict:N]` traceability tags. The ids travel in event_ids /
        # conflict_ids, so the client must not render them; keeping them here means the
        # client property stays exercised even though the generator no longer emits them.
        "The calendar block with ALICE tomorrow has one message within its lead-up window "
        "[event:45355], an agenda-shaped message that arrived the day before it rather than "
        "the morning of it.",
        "That is the median result for this join and the screen says so, because a "
        "cross-reference presented as a full feed would overstate what the data can support.",
        "CAVEAT: eventlog (calendar) is only partially covered: rolling window only.",
    ]),
    # no candidates at all: the generator emits the fixed sentinel, and the UI owes the
    # reader a sentence rather than the token
    ("Household", ["NOTHING_NEEDS_YOU_TODAY"]),
    ("Infra", [
        "A notification from the mail client arrived while the collector was healthy [conflict:749], "
        "and nothing about it asks for an answer.",
        "CAVEAT: notification (notification) is only partially covered: the funnel retains "
        "about three days.",
        "CAVEAT: email (email) is only partially covered: read-only import, nothing before "
        "its first run.",
    ]),
]


def _brief_body() -> str:
    """Assemble the body the way the generator does: heading, then prose, single newlines."""
    out = []
    for title, lines in _BRIEF_SECTIONS:
        out.append("## " + title)
        out.extend(lines)
        out.append("")
    out.append("_Coverage:_ first brief, so it looks back 24 hours.")
    return "\n".join(out)


BRIEF_PUBLISHED = {
    "status": "published",
    "generated_at": ago(hours=8),
    "brief_date": "2026-11-03",          # a LOCAL calendar day, never an instant
    "headline": "One thread with ALICE has gone quiet, and BOB is waiting on a signature.",
    "body": _brief_body(),
    "word_count": len(_brief_body().split()),
    "model": "local-model",
    # TOP-LEVEL, as the wire carries them
    "event_ids": [45355],
    "conflict_ids": [749, 750, 751],
    # first run: no previous brief, so the generator looked back 24 hours
    "window_start_utc": None,
    "window_end_utc": ago(hours=1),
    "audio_path": None,
    "audio_seconds": None,
    "created_at": ago(hours=8),
    "topics": BRIEF_TOPICS,
    "results": [{
        "id": 1, "brief_date": "2026-11-03", "generated_at": ago(hours=8),
        "model": "local-model",
        "headline": "One thread with ALICE has gone quiet, and BOB is waiting on a signature.",
        "body": _brief_body(),
        "event_ids": [45355], "conflict_ids": [749, 750, 751],
        "audio_path": None, "audio_seconds": None, "status": "published",
        "created_at": ago(hours=8),
        "word_count": len(_brief_body().split()),
        "window_start_utc": None, "window_end_utc": ago(hours=1),
    }],
}

# W-6: the newest PUBLISHED brief is eight local days old (a failed night borrows no date).
# Derived from NOW so the age cannot drift from the frozen clock; `brief_date` stays a LOCAL
# calendar day string, exactly as the wire carries it.
STALE_BRIEF_DAYS = 8


def _stale_brief() -> dict:
    day = (NOW - timedelta(days=STALE_BRIEF_DAYS)).strftime("%Y-%m-%d")
    out = {k: v for k, v in BRIEF_PUBLISHED.items() if k != "results"}
    out.update(brief_date=day, generated_at=ago(days=STALE_BRIEF_DAYS),
               created_at=ago(days=STALE_BRIEF_DAYS), window_end_utc=ago(days=STALE_BRIEF_DAYS))
    row = dict(BRIEF_PUBLISHED["results"][0])
    row.update(brief_date=day, generated_at=ago(days=STALE_BRIEF_DAYS),
               created_at=ago(days=STALE_BRIEF_DAYS), window_end_utc=ago(days=STALE_BRIEF_DAYS))
    out["results"] = [row]
    return out


# --- §3 /crossref — every item carries match_basis. EXPERIMENTAL. ---

# Contract §4 rule 6/7: every field a client subtracts must come from a `*_utc`
# column, and every delta the API reports must be computed from one. The old view
# projected the RAW stamp while joining on the corrected one, so all 390 real rows read
# "5 h before the meeting" for a message that arrived at it. This fixture therefore
# carries no raw `related_at` at all, and its `minutes_relative` values are DERIVED from
# the same `*_utc` instants the row carries — so a client that trusts the delta and a
# client that recomputes it agree by construction. If they ever disagree, the fixture is
# wrong, and `check_web.py` now pins one row's sign and magnitude to catch exactly that.
_MEETING_START = ahead(days=1, hours=1)
_MEETING_END = ahead(days=1, hours=2)


def _minutes_rel(start_iso: str, msg_iso: str) -> int:
    """Signed minutes from the meeting start to the message, from `*_utc` values only."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = datetime.strptime(start_iso, fmt)
    msg = datetime.strptime(msg_iso, fmt)
    return int(round((msg - start).total_seconds() / 60.0))


# Messages that genuinely landed *around* the meeting: the fixed bug's signature was
# that these all read roughly -300 min off. One arrives before, one just after it starts.
_REL_EMAIL_UTC = ago(hours=2)          # 25 h before the block — an agenda-type message
_REL_SMS_UTC = ahead(days=1)           # 1 h after the block ends: minutes_relative > 0

# Contract §3, amended 2026-11-04: every crossref item carries its OWN absolute instants —
# `related_at_utc` (the message) and `meeting_start_at`/`meeting_end_at` (the calendar row) —
# and `minutes_relative` must be DERIVABLE from them. A client that recomputes
# `meeting_start_at - related_at_utc` must get the number the API reported.
#
# Per AGENTS.md rule 9, every number below is derived from the same instants the client
# reads. There is no hand-written delta here: an earlier version carried `-1740` written
# by hand, which was wrong in exactly the way the code was wrong and certified it.
_MEETING_START = ahead(days=1, hours=1)
_MEETING_END = ahead(days=1, hours=2)

# One message ~27 h BEFORE the block (an agenda-type mail); one ~1 h before it starts.
_REL_EMAIL_UTC = ago(hours=2)
_REL_SMS_UTC = ahead(days=1)


def _minutes_rel(start_iso: str, msg_iso: str) -> int:
    """Signed minutes from the meeting start to the message, from `*_utc` values only."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = datetime.strptime(start_iso, fmt)
    msg = datetime.strptime(msg_iso, fmt)
    return int(round((msg - start).total_seconds() / 60.0))


def _xref_item(*, cal_id, related_id, source, channel, title, related_utc,
               person_id, person_name, basis, start=_MEETING_START, end=_MEETING_END,
               delta_offset=0):
    """One item: every instant present, every delta derived from those instants.

    Two contract rules are encoded here rather than left to the renderer:

    * **every timestamp key ends in `_utc`** (§3 naming rule, 2026-11-04). The meeting
      instants are `meeting_start_at_utc` / `meeting_end_at_utc`; the view used to project
      corrected UTC under suffixless names, which three consumers read three ways.
    * **the delta is suppressed AT THE API for a name-coincidence** — `minutes_relative`
      is null with `minutes_relative_suppressed: true`. A number that must never be
      displayed should not be on the wire. The absolute instants still travel, because
      they are facts about the rows; the delta is an interpretation.
    """
    suppressed = basis == "name_coincidence"
    return {
        "calendar_event_id": cal_id,
        "related_event_id": related_id,
        "related_source": source,
        "related_channel": channel,
        "related_title": title,
        "related_at_utc": related_utc,
        "meeting_start_at_utc": start,
        "meeting_end_at_utc": end,
        "minutes_relative": None if suppressed else _minutes_rel(start, related_utc) + delta_offset,
        "minutes_relative_suppressed": suppressed,
        "shared_person_id": person_id,
        "shared_person": {"person_id": person_id, "name": person_name},
        "match_basis": basis,
    }


CROSSREF = {
    9102: {
        "calendar_event_id": 9102,
        "meeting_title": "Block with ALICE",
        "meeting_start_at_utc": _MEETING_START,
        "meeting_end_at_utc": _MEETING_END,
        "results": [
            _xref_item(
                cal_id=9102, related_id=8821, source="email", channel="email",
                title="Email from ALICE asking for a confirmation by <YYYY-MM-DD>",
                related_utc=_REL_EMAIL_UTC, person_id=1004, person_name="ALICE",
                basis="person_time_window",
            ),
            _xref_item(
                cal_id=9102, related_id=8807, source="sms", channel="1:1",
                title="BOB sent a document " + PROBES["quote"],
                related_utc=_REL_SMS_UTC, person_id=9999, person_name="ALICE",
                # The only link is that a calendar LABEL happens to equal a person's
                # name. Not evidence about the meeting — so no delta is rendered for it.
                basis="name_coincidence",
            ),
        ],
    },
    # A calendar event inside the window that genuinely matched nothing: median 0 is the
    # common case, not the exception, and the UI must say so rather than look broken.
    9103: {
        "calendar_event_id": 9103,
        "meeting_title": "Block with BOB",
        "meeting_start_at_utc": ahead(days=2, hours=3),
        "meeting_end_at_utc": ahead(days=2, hours=4),
        "results": [],
    },
    9104: {
        # A payload whose REPORTED delta disagrees with its own instants. §3 says to treat
        # such a payload as untrustworthy rather than render it, so this exists to prove the
        # client notices instead of displaying a number it cannot verify.
        "calendar_event_id": 9104,
        "meeting_title": "Block with a broken projection",
        "meeting_start_at_utc": _MEETING_START,
        "meeting_end_at_utc": _MEETING_END,
        "results": [
            _xref_item(
                cal_id=9104, related_id=8821, source="email", channel="email",
                title="A row whose delta disagrees with its own instants",
                related_utc=_REL_EMAIL_UTC, person_id=1004, person_name="ALICE",
                basis="person_time_window",
                delta_offset=300,      # the exact signature of the §4 rule 7 bug
            ),
        ],
    },
}

# ---------------------------------------------------------------------------
# GET /event/<id> — one event row, for following a conflict's `addressable_by.event_id`
# ---------------------------------------------------------------------------
# Added to the contract 2026-11-03 because §3 told clients to "follow addressable_by.
# event_id and re-read that row" while providing no route to re-read it with.
#
# Only `*_utc` columns are exposed (§4 rule 6). `occurred_at` is deliberately ABSENT:
# it is verbatim upstream prose now — `2026-10-25`, `2026-11-03T17:47:59.206000` — and a
# JSON field named `*_at` holding a bare date invites a client to Date.parse it in the
# viewer's zone, which is the original timezone bug wearing a new hat.
EVENTS = {
    8807: {
        "id": 8807, "source": "sms", "source_store": "sms", "channel": "1:1",
        "direction": "in", "title": "BOB sent a document that asks you to sign",
        "summary": "Synthetic body. The event's OWN corrected instant.",
        "occurred_at_utc": ago(hours=5, minutes=12), "time_basis": "local_naive",
        "has_action": 1, "band": "soon", "attention_score": 0.335,
        "ignored_at": None,
    },
    9103: {
        "id": 9103, "source": "calendar", "source_store": "events", "channel": "calendar",
        "direction": None, "title": "Block with BOB",
        "summary": "The event behind conflict 419.",
        "occurred_at_utc": ago(days=9), "time_basis": "utc",
        "has_action": 0, "band": "noise", "attention_score": 0.05,
        # a DISMISSED row: /event returns it with ignored_at set, because a dismissed
        # row is still evidence and a conflict pointing at it must explain itself.
        "ignored_at": ago(days=2),
    },
    8830: {
        "id": 8830, "source": "notification", "source_store": "funnel", "channel": "system",
        "direction": None, "title": "Notification: a delivery window was moved",
        "summary": "From the notification funnel.",
        "occurred_at_utc": ago(hours=1, minutes=40), "time_basis": "utc",
        "has_action": 1, "band": "fyi", "attention_score": 0.194,
        "ignored_at": None,
    },
}


def find_event(event_id: int) -> dict:
    """404 when the id does not exist — the client renders the conflict without a jump."""
    row = EVENTS.get(event_id)
    if row is None:
        raise KeyError(event_id)
    return dict(row)


# ---------------------------------------------------------------------------
# /dismiss bookkeeping (in-memory; resets on restart)
# ---------------------------------------------------------------------------

# Two sets on purpose:
# Contract §3 (settled 2026-11-03, D2): `POST /dismiss` sets `ignored_at`; `restore: true`
# clears it again. BOTH DIRECTIONS ARE IDEMPOTENT, and `kind` covers conflicts as well as
# events. This fixture models exactly that — it is the documented shape, not a local
# workaround. (An earlier version had no inverse and needed a `restore` hint the real API
# did not define; that is gone now that the contract has one.)
#   IGNORED — kind -> {row_id: ignored_at} for rows currently dismissed
#   named   — shadow of the FIRST dismissal timestamp, so a repeat POST is a no-op that
#             keeps the original stamp, exactly like the API's `already_ignored`.
IGNORED: dict[str, dict] = {}
DISMISS_LOCK = threading.Lock()


def apply_dismissal(kind: str, row_id: int, restore: bool = False) -> dict:
    """Return the dismissal outcome in the shape api/main.py documents.

    {"restored": bool, "already_ignored": bool, "ignored_at": str|None, "noop": bool}
    """
    stamp = iso(NOW)
    bucket = IGNORED.setdefault(kind, {})
    with DISMISS_LOCK:
        was_ignored = row_id in bucket
        if restore:
            noop = not was_ignored
            if not noop:
                bucket.pop(row_id, None)
            return {"restored": True, "already_ignored": noop,
                    "ignored_at": None, "noop": noop}
        noop = was_ignored
        if not noop:
            bucket[row_id] = stamp
        # a repeat dismissal keeps the ORIGINAL timestamp: the first is the signal
        return {"restored": False, "already_ignored": noop,
                "ignored_at": bucket.get(row_id), "noop": noop}


def inbox_pool(prof: str) -> list:
    """Every inbox row this profile can serve, in feed order, unfiltered.

    One pool, so `/inbox` and `/dismiss` cannot disagree about which rows exist. They
    used to: the noisy plant's rows were served by `/inbox` but unknown to `/dismiss`,
    which answered 404 — and the client, correctly, said "that row no longer exists"
    and kept it on screen. The fixture was the liar, not the client.
    """
    if prof == "noisy":
        return NOISY_ROWS[:3] + INBOX + NOISY_ROWS[3:]
    return INBOX


def find_row(kind: str, row_id: int, prof: str = "live") -> dict:
    for item in inbox_pool(prof):
        if item["kind"] == kind and item["id"] == row_id:
            return dict(item)
    if kind == "event":
        for litem in LEDGER_ITEMS:
            if litem["id"] == row_id:
                return {"kind": "event", "id": litem["id"], "source": "ledger", "title": litem["text"]}
    raise KeyError(row_id)


# ---------------------------------------------------------------------------
# W-8: the "needs you today" split, emulated for the fixture
# ---------------------------------------------------------------------------
# The REAL rule is `v_needs_you` in readmodel/schema.sql (README §4b-ii); the API only reads
# its `section` column. A fixture cannot run that view, so this restates it over the fixture
# pool, clause for clause: conflicts unless `unexplained_event`/`correction_on_record`
# (a `silent_1to1_channel` folds, D-10), then the longest-waiting;
# events: one per thread, newest within 48 h of the frozen NOW, by score; cap 7.
NEEDS_YOU_CAP = 7
NEEDS_YOU_WINDOW = timedelta(hours=48)
# D-10 (2026-11-14): a silent 1:1 channel is a coverage gap, not a to-do, so it folds too.
FOLDED_KINDS = ("unexplained_event", "correction_on_record", "silent_1to1_channel")
# W-42: notifications that carry buttons but ask nothing. The read model keys this on the
# notification's package (`quiet_rule` in schema.sql); a fixture row has no package, so its label —
# which IS the app's name — stands in. Same effect: the row never reaches `top`, it folds.
QUIET_LABELS = ("Clock",)


def _thread_of(row: dict) -> tuple:
    return (row.get("source"), row.get("channel"), row.get("title"))


def split_needs_you(rows: list, universe: list | None = None) -> tuple:
    """(top, fold) for a list of inbox items. `top` is ordered by needs_rank; `fold` keeps feed order.

    `universe` is every row of the pool INCLUDING dismissed ones: a thread whose newest row was
    dismissed is retired from the top, exactly as `v_needs_you` does (its `thread_newest` CTE).
    """
    cutoff = iso(NOW - NEEDS_YOU_WINDOW)
    newest_any: dict = {}
    for r in (universe if universe is not None else rows):
        if r["kind"] == "event" and r.get("label") not in QUIET_LABELS:
            k = _thread_of(r)
            if k not in newest_any or (r["occurred_at_utc"], r["id"]) > newest_any[k]:
                newest_any[k] = (r["occurred_at_utc"], r["id"])
    conflicts = [r for r in rows if r["kind"] == "conflict" and r.get("conflict_kind") not in FOLDED_KINDS]
    conflicts.sort(key=lambda r: (r["occurred_at_utc"], r["id"]))
    newest: dict = {}
    for r in rows:
        if r["kind"] != "event" or r.get("label") in QUIET_LABELS:
            continue                                   # a quiet row never takes a thread's top slot
        k = _thread_of(r)
        if k not in newest or (r["occurred_at_utc"], r["id"]) > (newest[k]["occurred_at_utc"], newest[k]["id"]):
            newest[k] = r
    events = [r for k, r in newest.items()
              if r["occurred_at_utc"] >= cutoff and r["occurred_at_utc"] >= newest_any[k][0]]
    events.sort(key=lambda r: (-r["attention_score"], _neg(r["occurred_at_utc"]), -r["id"]))
    top = (conflicts + events)[:NEEDS_YOU_CAP]
    taken = {(r["kind"], r["id"]) for r in top}
    return top, [r for r in rows if (r["kind"], r["id"]) not in taken]


def _neg(stamp: str) -> tuple:
    """Sort key that reverses a string ascending sort (newest first)."""
    return tuple(-ord(c) for c in stamp)



def visible_inbox(prof: str = "live") -> list:
    with DISMISS_LOCK:
        return [dict(i) for i in inbox_pool(prof)
                if i["id"] not in IGNORED.get(i["kind"], {})]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

# --- PLANT: repeated low-value rows (see the `noisy` profile) ---------------
# Three identical titles with distinct ids and scores, modelled on the live
# "Upcoming alarm" rows measured 2026-11-04. Field-for-field the same shape as
# INBOX rows so the client cannot tell them apart from real ones.
NOISY_ROWS = [
    {**INBOX[-1], "kind": "event", "id": 900 + i, "conflict_id": None,
     "conflict_kind": None, "title": "Upcoming alarm",
     # Verbatim shape of what the live feed actually carries for these rows — raw
     # upstream payload text, not a sentence. PLANT for the card-face guard.
     "summary": "alarm_call: com.google.android.deskclock",
     "source": "notification", "source_store": "funnel", "channel": "notification",
     "attention_score": 0.89 - 0.01 * i, "band": "now",
     "occurred_at_utc": ago(hours=26 + i),
     **_words("Clock: Upcoming alarm", None, ago(hours=26 + i), "Clock", WHY["notification"])}
    for i in range(3)
] + [
    # W-42: the alarms above are the Clock app, which the read model keeps off the short list, so
    # they cannot show "a thread's newest row was dismissed, its older rows stay folded". This
    # thread can: three rows of one notification thread, fresh and not quiet. Only the newest is on
    # top; dismissing it must retire the thread, not promote the next-older row into its slot.
    {**INBOX[-1], "kind": "event", "id": 910 + i, "conflict_id": None,
     "conflict_kind": None, "title": "Package arriving", "summary": "work_comms: com.example.courier",
     "source": "notification", "source_store": "funnel", "channel": "notification",
     "attention_score": 0.60 - 0.01 * i, "band": "today",
     "occurred_at_utc": ago(hours=3 + i),
     **_words("Courier app: Package arriving", "Driver is two stops away", ago(hours=3 + i), "Courier app",
              WHY["notification"])}
    for i in range(3)
] + [
    # W-8: two conflicts as the DETECTOR titles them — the kind's own name — with the subject
    # only in `summary`. Same kind, same title, two different things: the client must not merge
    # them, and the face must carry the subject instead of saying the kind twice.
    {**INBOX[1], "kind": "conflict", "id": 905 + i, "conflict_kind": "commitment_due_passed",
     "title": "commitment due passed", "summary": subject,
     "occurred_at_utc": ago(hours=2 + i), "attention_score": 0.48 - i / 100, "band": "today",
     **_words(what, f"Was due {_spoken(due)}", due, "Overdue", WHY["commitment_due_passed"])}
    for i, (subject, what, due) in enumerate((
        ("A commitment about the garage door has no closure recorded.",
         "Book the garage door repair", ago(days=4, hours=1)),
        ("A commitment about the school form has no closure recorded.",
         "Return the school form", ago(days=6, hours=2))))
] + [
    # Filler past the client's page size so `has_more` and `cursor` are real for this
    # profile: the page genuinely has a next page, instead of the fixture lying about it.
    {**INBOX[-1], "kind": "event", "id": 1000 + i, "conflict_id": None,
     "conflict_kind": None, "title": f"Routine notification {i + 1}",
     "summary": "Filler row to make the queue longer than one page.",
     "source": "notification", "source_store": "funnel", "channel": "notification",
     "attention_score": 0.20 - i / 10000, "band": "later",
     "occurred_at_utc": ago(days=1 + i // 10),
     **_words(f"Shop app: routine notification {i + 1}", "Filler row to make the queue longer than one page.",
              ago(days=1 + i // 10), "Shop app", WHY["notification"])}
    for i in range(60)
]
for _nr in NOISY_ROWS:
    _tag_inbox_row(_nr)

def own_work_for(prof: str) -> dict:
    """This layer's own run, in **exactly** the keys docs/16 §`GET /infra` defines.

    The contract's `own_work` set is `source`, `is_upstream_collector`,
    `runs_recorded`, `status`, `error`, `last_run`, and `last_run` holds exactly
    `started_at`/`finished_at`/`ok`/`rows_in`/`rows_upserted` — that is how
    `api/main.py:_own_work_runs` builds it and what `api/tests/test_api.py` pins
    ("note" not in ow). The fixture used to add a `note` sentence and two extra
    `last_run` keys that **no code path produces**; `web/app.js` then read
    `own.note`, so the suite stayed green over copy production can never send —
    the W-22 `next_before` class, reversed (AGENTS rule 8, UI rule 3). Key sets are
    now derived from this one dict and asserted against the contract in
    `check_web.py`, so a new invented key fails the gate rather than the eye.

    Three states because the contract has three (`status`), and W-3 measured with
    pixels on 2026-11-13 that the client rendered all of them identically:
    `ownwork-failed` is the shape that has never been served to a gate before, and
    `ownwork-none` is what the deployed origin answers today (`runs_recorded: 0`,
    `status: "not_reported"`, `last_run: null`).
    """
    if prof == "ownwork-failed":
        # `error` is the category-level summary the generator itself writes into
        # `ingest_run.error` (docs/16, and the string W-2 measured on a planted
        # failing run). It never carries model prose or a name.
        return {
            "source": "lifeos",
            "is_upstream_collector": False,
            "runs_recorded": 3,
            "status": "failed",
            "error": "brief verification failed: 6 problems "
                     "(empty-topic-filler x1, name-not-in-candidates x5)",
            "last_run": {"started_at": ago(hours=9), "finished_at": ago(hours=9),
                         "ok": False, "rows_in": 0, "rows_upserted": 0},
        }
    if prof == "ownwork-none":
        # No `ingest_run` row for `source='lifeos'` at all. Absence is the answer, and
        # docs/16 says it "must not render as health" — so no date, no note, no count.
        return {
            "source": "lifeos",
            "is_upstream_collector": False,
            "runs_recorded": 0,
            "status": "not_reported",
            "error": None,
            "last_run": None,
        }
    return {
        "source": "lifeos",
        "is_upstream_collector": False,
        "runs_recorded": 1,
        "status": "ok",
        "error": None,
        "last_run": {"started_at": ago(minutes=4), "finished_at": ago(minutes=4),
                     "ok": True, "rows_in": 0, "rows_upserted": 1},
    }


# --- §3 /debrief/latest and /debrief — Hermes' finished debriefs (W-45). ---------------
# Fixture data only: ALICE/BOB placeholders and the injection probe, nothing from the vault.
# Every instant and every age is DERIVED from NOW and a local wall-clock time, never typed
# (AGENTS.md rule 9): the fixture's `age_seconds` must agree with its own `written_at_utc`.
# NOW is Tuesday 2026-11-03 16:40 in America/Chicago, so "today" is the 3rd.
DEBRIEF_TODAY = NOW.astimezone(CHICAGO).date()


def _local_z(day, hh: int, mm: int) -> str:
    return iso(datetime(day.year, day.month, day.day, hh, mm, tzinfo=CHICAGO).astimezone(timezone.utc))


DEBRIEF_LONG_TOKEN = "tier/confidence/decided_at/pushed/is_silent/is_clearable/actions_json/device_id"


# W-50: Hermes writes Markdown, so the fixture does too. Each entry is the SHAPE of a real section and
# nothing else: bold and italic, an ordered list with a nested bullet, a verse (one clause per line), a
# "###" sub-heading with a label stack, a link, a lone "**" and "5 * 3" that have no partner, a
# snake_case word, and markup that is only ever text (HTML, `onerror`). Synthetic: ALICE and BOB.
DEBRIEF_RICH = {
    "\U0001F4D6 Word of the Day": (
        "**Today's word: patience.** It is *not* waiting; it is staying steady.\n\n"
        "A verse, made up for this fixture:\n"
        "The lamp is small, and the road is long;\n"
        "the morning comes slowly over the hill;\n"
        "and a small light is enough for the next step."),
    "✅ Tasks": (
        "Three things, in order:\n\n"
        "1. **ALICE:** send the permission slip back by *Friday*\n"
        "   (the form is on the fridge)\n"
        "2. **BOB:** call the dentist to move the 4:00 slot\n"
        "   - ask about the `ref 1138` quote\n"
        "   - bring the forms\n"
        "3. Pick up the parcel at the front desk"),
    "The **one** that needs you tonight": (
        "**Send the signed document back to BOB.** It was due *Sunday*; the file is in "
        "[the shared folder](https://example.invalid/folder), and `ref 1138` is its label.\n\n"
        "A stray ** marker, a sum like 5 * 3 = 15 and a snake_case_word have no partner, so they stay as typed; "
        "an escaped \\*star\\* stays a star."),
    "Quick actions": (
        "1. **ALICE:** confirm the pickup\n"
        "   at the side door, not the front\n"
        "2. **BOB:** bring the forms\n"
        "   - the *blue* folder\n"
        "   - the **signed** one\n"
        "3. Markup is only text: **" + PROBES["img"] + "** and <b>not bold</b>\n"
        "- Then a bullet list: first\n"
        "- and second"),
    "The kids": (
        "### \U0001F49B ALICE\n"
        "Pickup: 3:15\n"
        "Activity: swimming\n"
        "Note: _bring the goggles_\n\n"
        "### \U0001F499 **BOB**\n"
        "Pickup: 4:00\n"
        "Activity: the `dentist`"),
}


# W-51: a catch-up is a script to be SPOKEN, so its sections are plain sentences (the reading view shows each as
# a bullet). Synthetic prose with the traps a sentence splitter meets: a title ("Dr."), a decimal, a time with
# "a.m.", "e.g." and a quoted sentence ending in a closing quote, an ellipsis, initials, "St.", "No. 5".
DEBRIEF_PROSE = {
    "Welcome": (
        "Good afternoon, ALICE. Here is the short version of today. Dr. Reyes called at 7:30 a.m. about the "
        "2.5 mg dose, e.g. the new one. BOB said, \"It is fine.\" Nothing else came in!"),
    "Recap": (
        "Three loose ends remain. Mrs. J. R. Smith left a note at St. Mary's about room No. 5. Wait... maybe "
        "tomorrow. Is that all? Yes. That is all."),
}


def _debrief_sections(*headings: str, probe: bool = False, prose: bool = False) -> list:
    """Synthetic sections with the shapes the real ones have: one paragraph, several, a short
    bullet list, and one unbroken 79-character token (the thing that once stretched a card). The
    sections named in DEBRIEF_RICH carry Markdown instead (W-50)."""
    out = []
    for i, h in enumerate(headings):
        paras = [f"Synthetic text for {h}. ALICE and BOB appear here, and only here."]
        if i % 2 == 0:
            paras.append("A second paragraph, so a section has some length: ALICE has the school pickup "
                         "at 3:15, BOB has the dentist at 4:00, and nothing in this paragraph is real.")
        if i % 3 == 1:
            paras.append("- ALICE: confirm the pickup\n- BOB: bring the forms")
        if h in DEBRIEF_RICH:
            paras = [DEBRIEF_RICH[h]]
        if prose and h in DEBRIEF_PROSE:
            paras = paras[:1] + [DEBRIEF_PROSE[h]] + paras[1:]      # after the plain first paragraph W-53 quotes from
        if i == 2:
            paras.append(f"Columns named in the note: {DEBRIEF_LONG_TOKEN}.")
        text = "\n\n".join(paras)
        if probe and i == 0:
            text += " " + PROBES["img"]          # the live wire carries markup; the client must not run it
        p, psrc = _pillars.classify_section(h, text)
        out.append({"heading": h, "text": text, "pillar": p, "pillar_source": psrc})
    return out


FIXTURE_AUDIO_SECONDS = 40        # the synthetic ogg's length (see fixture_ogg below); the section starts derive from it


def audio_section_fields(kind: str, sections: list, on: bool) -> dict:
    """`audio_sections` / `audio_section_timing` (docs/16, W-52) for a debrief whose audio is `on`: one start per
    section, from 0, proportional to the characters each section holds over the synthetic ogg's length -- the same
    rule `speak.estimate_section_starts` uses, DERIVED from the sections here, never typed. A morning report
    (Hermes' own ogg) is `estimated_by_characters`; a catch-up `speak.py` rendered is `snapped_to_pause`. With no
    audio the keys are still there, `[]` and null (the contract never omits them)."""
    if not on:
        return {"audio_sections": [], "audio_section_timing": None}
    total = sum(len(s["text"]) for s in sections) or 1
    starts, spent = [], 0
    for s in sections:
        starts.append({"index": len(starts), "start_s": round(FIXTURE_AUDIO_SECONDS * spent / total, 2)})
        spent += len(s["text"])
    return {"audio_sections": starts,
            "audio_section_timing": "estimated_by_characters" if kind == "morning" else "snapped_to_pause"}


def _debrief_item(kind: str, slot: str, day, hh: int, mm: int, headings, *, audio=False, probe=False) -> dict:
    written = _local_z(day, hh, mm)
    sections = _debrief_sections(*headings, probe=probe, prose=(kind == "catchup"))
    return {
        "id": int(day.strftime("%Y%m%d")) * 10 + {"morning": 1, "afternoon": 2, "evening": 3}[slot],
        "kind": kind, "slot": slot, "debrief_date": day.isoformat(),
        "written_at_utc": written,
        "age_seconds": int((NOW - datetime.strptime(written, "%Y-%m-%dT%H:%M:%SZ")
                            .replace(tzinfo=timezone.utc)).total_seconds()),
        "is_today": day == DEBRIEF_TODAY,
        "chars": sum(len(s["text"]) for s in sections), "section_count": len(sections),
        "has_audio": audio, **audio_section_fields(kind, sections, audio), "sections": sections,
        # W-53: not read yet (never "asks nothing"); the `asks` state below replaces these on one debrief
        "asks_extracted": False, "asks": [],
        "pillar_counts": {
            "sections": _tally_pillars(s["pillar"] for s in sections),
            "asks": _empty_pillar_counts(),
        },
    }


_YESTERDAY = DEBRIEF_TODAY - timedelta(days=1)
# Hermes' own headings, as the live wire carries them: emoji included, and one source misspelling
# ("MIssion") that the client must show as given.
_MORNING_HEADINGS = ("\U0001F4D6 Word of the Day", "\U0001F324 Weather", "\U0001F4C5 Today's Calendar",
                     "\U0001F4AC SMS Highlights", "\U0001F4F0 Newsletters", "✅ Tasks",
                     "\U0001F4CC Follow-Up", "\U0001F3AF MIssion", "\U0001F4A1 Daily Prompts")
_CATCHUP_HEADINGS = ("Welcome", "The **one** that needs you tonight", "Quick actions", "The kids", "Recap")
DEBRIEF_MORNING_TODAY = _debrief_item("morning", "morning", DEBRIEF_TODAY, 3, 2, _MORNING_HEADINGS, audio=True)
DEBRIEF_CATCHUP_TODAY = _debrief_item("catchup", "afternoon", DEBRIEF_TODAY, 14, 54, _CATCHUP_HEADINGS, probe=True)
DEBRIEF_MORNING_YESTERDAY = _debrief_item("morning", "morning", _YESTERDAY, 3, 2, _MORNING_HEADINGS)
DEBRIEF_CATCHUP_YESTERDAY = _debrief_item("catchup", "afternoon", _YESTERDAY, 14, 55, _CATCHUP_HEADINGS)
DEBRIEF_ALL = (DEBRIEF_CATCHUP_TODAY, DEBRIEF_MORNING_TODAY, DEBRIEF_CATCHUP_YESTERDAY, DEBRIEF_MORNING_YESTERDAY)

NOTE_DEBRIEFS_OK = {
    "connection": "debriefs", "status": "ok", "visibility": "full",
    "note": "4 debriefs for yesterday to today. Read from the vault's files; a file's modification "
            "time is its written time.",
    "rows_visible": 4, "staleness_seconds": DEBRIEF_CATCHUP_TODAY["age_seconds"], "cadence": "daily",
    "coverage_start": DEBRIEF_MORNING_YESTERDAY["written_at_utc"],
    "coverage_end": DEBRIEF_CATCHUP_TODAY["written_at_utc"], "severity": 2,
}
NOTE_DEBRIEFS_DEAD = {**NOTE_DEBRIEFS_OK, "status": "dead", "visibility": "none", "severity": 0,
                      "note": "No debriefs have been imported into this build yet. That is a missing "
                              "feed, not a day without one.",
                      "rows_visible": 0, "staleness_seconds": None, "coverage_start": None,
                      "coverage_end": None}


# --- W-53: what a debrief ASKS of the reader, and the reader's answers. -----------------------------------------
# Synthetic, in the profile `debrief-asks` only. Each quote is a verbatim substring of its section's text
# (asserted at import, so a fixture that invented a sentence cannot be served -- the real importer refuses the
# same thing); an id is the real one's formula, sha256(kind/slot/date NUL section NUL quote)[:16], and the API
# suite proves the two agree. The asks cover the shapes the client has to find in rendered text: a quote that
# carries Markdown (`**..**`), one that starts mid-line, one that is a label line inside a `<br>` stack, and one
# that is the injection string itself (markup-looking text that must stay text). ANSWERS is in memory and
# resets with the process; one ask starts answered so the answered state is on screen from the first paint.
import hashlib  # noqa: E402

ASK_KINDS = ("do", "reply", "confirm", "answer")
ASK_NOTE_MAX = 500
ASKS_SPEC = (   # (section_index, kind, quote, prompt) -- in document order, as the importer writes them
    (0, "reply", PROBES["img"], "Reply to BOB about the strange note " + PROBES["img"]),
    (1, "do", "**Send the signed document back to BOB.**", "Send the signed document back to BOB."),
    (2, "do", "**BOB:** bring the forms", "Bring the forms for BOB."),
    (3, "answer", "Activity: swimming", "Is swimming still on for ALICE?"),
    (4, "confirm", "BOB has the dentist at 4:00", "Confirm the dentist at 4:00."),
)


def fixture_ask_id(item: dict, section_index: int, quote: str) -> str:
    h = hashlib.sha256()
    h.update(f"{item['kind']}/{item['slot']}/{item['debrief_date']}".encode("utf-8"))
    h.update(b"\x00" + str(section_index).encode("ascii") + b"\x00" + quote.encode("utf-8"))
    return h.hexdigest()[:16]


def _asks_for(item: dict) -> list:
    out = []
    for idx, kind, quote, prompt in ASKS_SPEC:
        sec = item["sections"][idx]
        assert quote in sec["text"], f"fixture ask {idx} is not verbatim in its section"
        ap, apsrc = _pillars.classify_section(sec["heading"], f"{prompt}\n{quote}")
        if ap is None:
            ap, apsrc = sec.get("pillar"), sec.get("pillar_source")
        out.append({"id": fixture_ask_id(item, idx, quote), "section_index": idx, "quote": quote,
                    "kind": kind, "prompt": prompt, "repeats": None,
                    "pillar": ap, "pillar_source": apsrc})
    return out


_ASKED_ASKS = _asks_for(DEBRIEF_CATCHUP_TODAY)
ASKED_CATCHUP_TODAY = {
    **DEBRIEF_CATCHUP_TODAY,
    "asks_extracted": True,
    "asks": _ASKED_ASKS,
    "pillar_counts": {
        "sections": dict(DEBRIEF_CATCHUP_TODAY["pillar_counts"]["sections"]),
        "asks": _tally_pillars(a["pillar"] for a in _ASKED_ASKS),
    },
}
ANSWERS: dict = {
    # one answered from the start: the first paint shows "answered" and the Today card counts it
    ASKED_CATCHUP_TODAY["asks"][2]["id"]: {"state": "done", "note": None,
                                           "answered_at_utc": iso(NOW - timedelta(hours=2))},
}


# --- W-56: asks that REPEAT an earlier ask. Profile `debrief-carried` only. -----------------------------------------
# Today's catch-up asks the same five things, and each links to an ask of an earlier debrief whose own answer is shown
# beside it (the twin's, never the ask's own). The cases the client must tell apart:
#   0  twin `not_yet`        -> unanswered, "asked before - you said not yet on ..."
#   1  twin `done`           -> shown answered ("You said done on ..."), sits with the answered asks
#   2  twin `done` AND the reader's own `done` -> the reader's own is shown, nothing is carried
#   3  twin `wrong`          -> shown answered ("You said that was wrong on ...")
#   4  twin with NO answer   -> an ordinary unanswered ask (the link is there, nothing to carry)
# A twin is an ask of an earlier debrief that is not served here, so it has an id and a debrief key and no controls.
# BREAKS (in memory, reset with the process) is what `POST /debrief/ask/break` appends to; a broken ask reads back
# `repeats: null`, like the real API.
CARRY_SPEC = (   # (ask index, the twin's debrief (kind, slot, days before today), the twin's answer or None)
    (0, ("catchup", "afternoon", 1), {"state": "not_yet", "note": "after the 15th", "answered_at_utc": iso(NOW - timedelta(days=1, hours=1))}),
    (1, ("morning", "morning", 1), {"state": "done", "note": None, "answered_at_utc": iso(NOW - timedelta(days=1, hours=2))}),
    (2, ("morning", "morning", 2), {"state": "done", "note": None, "answered_at_utc": iso(NOW - timedelta(days=2, hours=2))}),
    (3, ("catchup", "afternoon", 2), {"state": "wrong", "note": "it was the other ALICE", "answered_at_utc": iso(NOW - timedelta(days=2, hours=5))}),
    (4, ("catchup", "afternoon", 1), None),
)


def _carried_asks(asks: list) -> list:
    out = [dict(a) for a in asks]
    for n, (idx, (kind, slot, back), answer) in enumerate(CARRY_SPEC):
        day = (DEBRIEF_TODAY - timedelta(days=back)).isoformat()
        out[idx]["repeats"] = {"ask_id": hashlib.sha256(f"twin-{n}".encode()).hexdigest()[:16],
                               "debrief": {"kind": kind, "slot": slot, "date": day}, "answer": answer}
    return out


CARRIED_CATCHUP_TODAY = {**ASKED_CATCHUP_TODAY, "asks": _carried_asks(ASKED_CATCHUP_TODAY["asks"])}
BREAKS: set = set()


def asked_item(state: str) -> dict:
    return CARRIED_CATCHUP_TODAY if state == "carried" else ASKED_CATCHUP_TODAY


def with_answers(item: dict) -> dict:
    """The item with each ask's CURRENT answer (null, or what the reader last POSTed) -- the GET side of the
    contract: the latest row per ask wins, `open` reads back as null -- and each ask's `repeats` (null once the
    reader broke the link)."""
    if not item.get("asks"):
        return item
    return {**item, "asks": [{**a, "answer": ANSWERS.get(a["id"]),
                              "repeats": None if a["id"] in BREAKS else a.get("repeats")} for a in item["asks"]]}


def ask_break_body(ask_id: str, already: bool = False) -> dict:
    """`POST /debrief/ask/break`'s 200 body (minus the §2 envelope)."""
    return {"results": [{"ask_id": ask_id, "repeats": None}], "ask_id": ask_id, "already": already,
            "wrote": None if already else {"file": "answers.db", "table": "link_break"}}


def apply_break(ask_id: str):
    """-> (status, body or None): 404 for an ask no debrief served, 409 for one that repeats nothing."""
    ask = next((a for a in CARRIED_CATCHUP_TODAY["asks"] if a["id"] == ask_id), None)
    if ask is None:
        return 404, None
    if ask_id in BREAKS:
        return 200, ask_break_body(ask_id, already=True)
    if ask.get("repeats") is None:
        return 409, None
    BREAKS.add(ask_id)
    return 200, ask_break_body(ask_id)


def ask_answer_body(state: str, note, already: bool = False, ask_id: str = "x") -> dict:
    """`POST /debrief/ask`'s 200 body (minus the §2 envelope): what the answer now is, and whether it wrote."""
    answer = None if state == "open" else {"state": state, "note": note, "answered_at_utc": iso(NOW)}
    return {"results": [{"ask_id": ask_id, "answer": answer}], "ask_id": ask_id, "state": state,
            "already": already, "wrote": None if already else {"file": "answers.db", "table": "answer"}}


def apply_answer(ask_id: str, state: str, note):
    """-> (status, body or None). 404 for an id no served ask has, 422 for a bad state or note."""
    known = {a["id"] for a in ASKED_CATCHUP_TODAY["asks"]}
    if ask_id not in known:
        return 404, None
    if state not in ("done", "not_yet", "wrong", "open") or (note is not None and (
            not isinstance(note, str) or len(note) > ASK_NOTE_MAX)):
        return 422, None
    note = (note or "").strip() or None if state != "open" else None
    current = ANSWERS.get(ask_id)
    already = (current is None and state == "open") or (
        current is not None and current["state"] == state and current["note"] == note)
    if not already:
        if state == "open":
            ANSWERS.pop(ask_id, None)
        else:
            ANSWERS[ask_id] = {"state": state, "note": note, "answered_at_utc": iso(NOW)}
    return 200, ask_answer_body(state, note, already, ask_id) | {
        "results": [{"ask_id": ask_id, "answer": ANSWERS.get(ask_id)}]}


def with_audio(item: dict, on: bool = True) -> dict:
    return {**item, "has_audio": on, **audio_section_fields(item["kind"], item["sections"], on)}


def debrief_latest_body(state: str) -> dict:
    """`/debrief/latest` for one of five states: `both`, `both_audio`, `morning_only`, `missing`, `none`.

    `both_audio` is `both` with TODAY'S CATCH-UP voiced (W-48: `speak.py` rendered it); in `both`
    only the morning report has audio, which is the live state before the first render.

    `missing` is the day neither has arrived: yesterday's catch-up, `is_today: false`, and the
    sentence that says today's morning report is overdue. Shapes match api/main.py exactly (a
    test in api/tests compares the key sets), so a client built here reads the real wire.
    """
    base = {"today": DEBRIEF_TODAY.isoformat(), "window_days": 30, "not_yet_written": 0,
            "missing_today": [], "earlier_today": []}
    if state == "none":
        return {**base, "status": "not_reported", "selected_because": "none",
                "reason": "no debrief has been imported, so what Hermes wrote today is UNKNOWN — "
                          "this is a missing feed, not 'nothing today'", "results": []}
    if state in ("both", "both_audio", "asks", "asks_audio", "carried"):
        catchup = with_answers(asked_item(state)) if state in ("asks", "asks_audio", "carried") else DEBRIEF_CATCHUP_TODAY
        return {**base, "status": "ok", "selected_because": "todays_catchup",
                "reason": "today's afternoon catch-up is the newest debrief",
                "earlier_today": [{k: DEBRIEF_MORNING_TODAY[k] for k in ("id", "kind", "slot", "written_at_utc")}],
                "results": [with_audio(catchup, state in ("both_audio", "asks_audio"))]}
    if state == "morning_only":
        return {**base, "status": "ok", "selected_because": "todays_morning",
                "reason": "today's morning report is the newest debrief",
                "results": [DEBRIEF_MORNING_TODAY]}
    missing = [{"kind": "morning", "slot": "morning", "expected_by_local": "04:00",
                "note": "Today's morning report has not arrived — expected by 4:00 am."}]
    return {**base, "status": "partial", "selected_because": "newest_earlier",
            "reason": f"no debrief has arrived for today ({DEBRIEF_TODAY.isoformat()}); the newest is from "
                      f"{_YESTERDAY.isoformat()}, written {DEBRIEF_CATCHUP_YESTERDAY['age_seconds'] // 3600} h ago. "
                      + missing[0]["note"],
            "missing_today": missing, "results": [DEBRIEF_CATCHUP_YESTERDAY]}


def debrief_lookup(day: str, kind, slot, state: str = "both") -> list:
    # What has arrived in each state: `morning_only` has not got today's catch-up, `missing` has
    # neither of today's debriefs (so a lookup for today answers `not_found`, like the real route).
    arrived = [d for d in DEBRIEF_ALL if not (
        (state == "morning_only" and d is DEBRIEF_CATCHUP_TODAY)
        or (state == "missing" and d["is_today"]))]
    match = [d for d in arrived if d["debrief_date"] == day
             and (kind is None or d["kind"] == kind) and (slot is None or d["slot"] == slot)]
    match.sort(key=lambda d: d["written_at_utc"], reverse=True)
    match = match[:1] if kind is not None and slot is None else match
    return [with_audio(d, True) if (state == "both_audio" and d is DEBRIEF_CATCHUP_TODAY)
            else with_audio(with_answers(ASKED_CATCHUP_TODAY), True) if (state == "asks_audio" and d is DEBRIEF_CATCHUP_TODAY)
            else with_answers(asked_item(state)) if (state in ("asks", "carried") and d is DEBRIEF_CATCHUP_TODAY) else d
            for d in match]


def debrief_list_body(state: str = "both", limit: int = 30) -> dict:
    """`/debrief/list` for the 30-day archive drawer (W-71). Key set matches api/main.py exactly."""
    base = {"today": DEBRIEF_TODAY.isoformat(), "window_days": 30}
    if state == "none":
        return {**base, "total": 0, "status": "not_reported",
                "reason": "no debrief has been imported, so the archive is UNKNOWN — "
                          "this is a missing feed, not 'nothing written'",
                "results": []}
    arrived = [d for d in DEBRIEF_ALL if not (
        (state == "morning_only" and d is DEBRIEF_CATCHUP_TODAY)
        or (state == "missing" and d["is_today"]))]
    arrived.sort(key=lambda d: (d["debrief_date"], d["written_at_utc"], d["id"]), reverse=True)
    items = []
    for raw in arrived[:limit]:
        d = (with_audio(raw, True) if (state == "both_audio" and raw is DEBRIEF_CATCHUP_TODAY)
             else with_audio(with_answers(ASKED_CATCHUP_TODAY), True) if (state == "asks_audio" and raw is DEBRIEF_CATCHUP_TODAY)
             else with_answers(ASKED_CATCHUP_TODAY) if (state == "asks" and raw is DEBRIEF_CATCHUP_TODAY) else raw)
        asks = d.get("asks") or []
        items.append({
            "id": d["id"],
            "kind": d["kind"],
            "slot": d["slot"],
            "debrief_date": d["debrief_date"],
            "written_at_utc": d["written_at_utc"],
            "age_seconds": d["age_seconds"],
            "is_today": d["is_today"],
            "chars": d["chars"],
            "section_count": d["section_count"],
            "has_audio": bool(d["has_audio"]),
            "asks_extracted": bool(d.get("asks_extracted")),
            "ask_count": len(asks),
            "answered_count": sum(1 for a in asks if a.get("answer") is not None),
        })
    return {**base, "total": len(arrived), "status": "ok",
            "reason": f"{len(arrived)} debrief(s) in archive", "results": items}


# --- §3 /calendar — upcoming calendar blocks for Today's deck (W-71). ------------------
# Synthetic only (ALICE / BOB); timestamps derived from NOW and matching CROSSREF ids so
# tapping a row with crossref_count > 0 opens the real /crossref sheet cleanly.
CALENDAR_UPCOMING = (
    {
        "id": 9102,
        "title": "Block with ALICE",
        "start_at_utc": _MEETING_START,
        "end_at_utc": _MEETING_END,
        "time_basis": "local_naive",
        "all_day": False,
        "channel": "calendar",
        "crossref_count": 1,
    },
    {
        "id": 9105,
        "title": "ALICE school holiday",
        "start_at_utc": _local_z(DEBRIEF_TODAY + timedelta(days=1), 0, 0),
        "end_at_utc": _local_z(DEBRIEF_TODAY + timedelta(days=1), 23, 59),
        "time_basis": "local_naive",
        "all_day": True,
        "channel": "calendar",
        "crossref_count": 0,
    },
    {
        "id": 9103,
        "title": "Block with BOB",
        "start_at_utc": ahead(days=2, hours=3),
        "end_at_utc": ahead(days=2, hours=4),
        "time_basis": "local_naive",
        "all_day": False,
        "channel": "calendar",
        "crossref_count": 0,
    },
)
for _cal in CALENDAR_UPCOMING:
    _cp, _cpsrc = _pillars.classify_event(source="calendar", title=_cal["title"], channel=_cal["channel"])
    _cal["pillar"] = _cp
    _cal["pillar_source"] = _cpsrc

NOTE_CALENDAR_DEAD = {
    "connection": "calendar", "status": "dead", "visibility": "none",
    "rows_visible": 0, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": "hourly",
    "note": "Calendar feed is not reporting. Its window is UNKNOWN, not a free day.",
}


def calendar_body(prof: str, days: int = 3) -> dict:
    """`/calendar` payload matching api/main.py key set exactly."""
    base = {"today": DEBRIEF_TODAY.isoformat(), "window_days": days}
    if prof in ("empty", "notgen"):
        return {**base, "status": "not_reported",
                "reason": "calendar feed is not reporting — upcoming schedule is UNKNOWN, not free",
                "results": []}
    return {**base, "status": "partial",
            "reason": f"{len(CALENDAR_UPCOMING)} upcoming calendar block(s) in the next {days} day(s)",
            "results": [dict(r) for r in CALENDAR_UPCOMING]}


# --- §3 /meals — weekly dinner plan from meals.example.com (W-100) --------------------
# Synthetic dinners only; dates derived from DEBRIEF_TODAY's Monday so the week matches NOW.
def meals_body(prof: str) -> dict:
    """`/meals` payload matching api/main.py key set exactly."""
    if prof in ("empty", "notgen"):
        return {
            "status": "not_reported",
            "reason": "meal app (meals.example.com) could not be reached",
            "app_url": "https://meals.example.com",
            "week": None,
            "today": None,
            "results": [],
        }
    mon = DEBRIEF_TODAY - timedelta(days=DEBRIEF_TODAY.weekday())
    sun = mon + timedelta(days=6)
    samples = [
        ("Tacos", "rice, black beans", "cook", "easy", 25, "tight", None),
        ("Sheet-pan salmon", "roasted green beans", "cook", "medium", 35, "open", None),
        ("Grilled cheese", "tomato soup", "cook", "easy", 15, "packed", None),
        ("Pasta primavera", "garlic bread", "cook", "easy", 25, "open", None),
        (None, "", None, None, None, "open", None),
        (None, "", None, None, None, "open", None),
        ("Leftovers", "", "leftovers", "easy", 10, "packed", None),
    ]
    items = []
    for i, (name, sides, kind, effort, mins, load_lvl, warn) in enumerate(samples):
        d = mon + timedelta(days=i)
        d_iso = d.isoformat()
        full = f"{name} with {sides}" if (name and sides) else name
        items.append({
            "date": d_iso,
            "weekday": d.strftime("%a"),
            "weekday_long": d.strftime("%A"),
            "is_today": d == DEBRIEF_TODAY,
            "is_past": d < DEBRIEF_TODAY,
            "picked": bool(full),
            "dinner": full,
            "name": name,
            "sides": sides,
            "kind": kind,
            "effort": effort,
            "minutes": mins,
            "note": "",
            "evening_load": load_lvl,
            "warn": warn,
            "pillar": "life_ops",
            "pillar_source": "rule",
        })
    planned = sum(1 for it in items if it["picked"])
    today_item = next((it for it in items if it["is_today"]), None)
    title = (f"{mon.strftime('%b')} {mon.day} to {sun.day}"
             if mon.month == sun.month
             else f"{mon.strftime('%b')} {mon.day} to {sun.strftime('%b')} {sun.day}")
    return {
        "status": "ok",
        "reason": f"{planned} of {len(items)} dinners planned for {title}",
        "app_url": "https://meals.example.com",
        "week": {
            "start": mon.isoformat(),
            "end": sun.isoformat(),
            "title": title,
            "today": DEBRIEF_TODAY.isoformat(),
            "planned": planned,
            "total_days": len(items),
        },
        "today": today_item,
        "results": items,
    }


# --- §3 /media* — curated 5-pillar Watch shelf & hybrid player (W-103) ---------------------
_MEDIA_LOCK = threading.Lock()
_MEDIA_CHANNELS = [
    {"channel_id": "UCVfwlh9XpX2Y_tQfjeln9QA", "handle": "@bibleproject", "title": "BibleProject", "pillar": "faith_people", "note": "Scripture study"},
    {"channel_id": "UC68TLK0mAEzUyHx5x5k-S1Q", "handle": "@JeffNippard", "title": "Jeff Nippard", "pillar": "health", "note": "Strength training"},
    {"channel_id": "UCPbwhExawYrn9xxI21TFfyw", "handle": "@pragmaticengineer", "title": "The Pragmatic Engineer", "pillar": "career", "note": "Engineering craft"},
    {"channel_id": "UCI4xp8qHD1MDErkqxb1dPbA", "handle": "@innerFrench", "title": "innerFrench", "pillar": "creative_learning", "note": "French listening"},
    {"channel_id": "UCR-DXc1voovS8nhAvccRZhg", "handle": "@JeffGeerling", "title": "Jeff Geerling", "pillar": "life_ops", "note": "Homelab & Linux"},
]
MEDIA_ITEMS = [
    {
        "video_id": "w103VidFt01",
        "media_kind": "youtube",
        "title": "How Covenant Design Shapes Biblical Narrative",
        "channel_id": "UCVfwlh9XpX2Y_tQfjeln9QA",
        "channel_title": "BibleProject",
        "pillar": "faith_people",
        "pillar_source": "llm",
        "origin": "rss",
        "url": "https://www.youtube.com/watch?v=w103VidFt01",
        "embed_url": "https://www.youtube-nocookie.com/embed/w103VidFt01?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3",
        "engage_url": None,
        "in_engage": False,
        "can_follow_in_engage": False,
        "discovery_reason": None,
        "bedtime_fit": True,
        "published_at_utc": ago(hours=5),
        "duration_seconds": 480,
        "duration_bucket": "quick",
        "quality_score": 5,
        "why_it_matters": "Connects scripture study to everyday relational faithfulness.",
        "takeaway_prompt": "What one encouragement can you share at dinner tonight?",
        "ad_free_video_ready": False,
        "ad_free_audio_ready": False,
        "download_status": "none",
        "download_kind": None,
    },
    {
        "video_id": "pod_e11a9e0000000001",
        "media_kind": "podcast",
        "title": "Psalm 23 & Rest in an Anxious Week",
        "channel_id": "",
        "channel_title": "BibleProject Podcast",
        "pillar": "faith_people",
        "pillar_source": "llm",
        "origin": "engage",
        "url": "https://engage.example.com/",
        "embed_url": None,
        "engage_url": "https://engage.example.com/",
        "in_engage": True,
        "can_follow_in_engage": False,
        "discovery_reason": None,
        "bedtime_fit": True,
        "published_at_utc": ago(hours=7),
        "duration_seconds": 900,
        "duration_bucket": "standard",
        "quality_score": 5,
        "why_it_matters": "Calm evening audio meditation grounding trust before rest.",
        "takeaway_prompt": "Save a timestamped note in Engage on one verse to revisit.",
        "ad_free_video_ready": False,
        "ad_free_audio_ready": True,
        "download_status": "ready",
        "download_kind": "audio",
    },
    {
        "video_id": "w103VidHl01",
        "media_kind": "youtube",
        "title": "12-Minute Daily Mobility Flow for Desk Posture",
        "channel_id": "UC68TLK0mAEzUyHx5x5k-S1Q",
        "channel_title": "Jeff Nippard",
        "pillar": "health",
        "pillar_source": "llm",
        "origin": "rss",
        "url": "https://www.youtube.com/watch?v=w103VidHl01",
        "embed_url": "https://www.youtube-nocookie.com/embed/w103VidHl01?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3",
        "engage_url": None,
        "in_engage": False,
        "can_follow_in_engage": False,
        "discovery_reason": None,
        "bedtime_fit": False,
        "published_at_utc": ago(hours=9),
        "duration_seconds": 720,
        "duration_bucket": "standard",
        "quality_score": 5,
        "why_it_matters": "Short repeatable mobility sequence to protect energy and joints.",
        "takeaway_prompt": "Which 2 stretches felt tightest to repeat tomorrow?",
        "ad_free_video_ready": False,
        "ad_free_audio_ready": False,
        "download_status": "none",
        "download_kind": None,
    },
    {
        "video_id": "w103VidCr01",
        "media_kind": "youtube",
        "title": "Local Tool-Calling Architectures That Stay Reliable",
        "channel_id": "UCPbwhExawYrn9xxI21TFfyw",
        "channel_title": "The Pragmatic Engineer",
        "pillar": "career",
        "pillar_source": "llm",
        "origin": "frontier",
        "url": "https://www.youtube.com/watch?v=w103VidCr01",
        "embed_url": "https://www.youtube-nocookie.com/embed/w103VidCr01?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3",
        "engage_url": None,
        "in_engage": False,
        "can_follow_in_engage": False,
        "discovery_reason": None,
        "bedtime_fit": False,
        "published_at_utc": ago(hours=14),
        "duration_seconds": 1800,
        "duration_bucket": "deep",
        "quality_score": 5,
        "why_it_matters": "Concrete production patterns for deterministic agent workflows.",
        "takeaway_prompt": "Which verification guard applies to your current project?",
        "ad_free_video_ready": True,
        "ad_free_audio_ready": True,
        "download_status": "ready",
        "download_kind": "video",
    },
    {
        "video_id": "pod_d15c0f0000000002",
        "media_kind": "podcast",
        "title": "Une Soirée Calme en Provence (Intermediate French)",
        "channel_id": "",
        "channel_title": "innerFrench Audio",
        "pillar": "creative_learning",
        "pillar_source": "llm",
        "origin": "discovery",
        "url": "https://engage.example.com/",
        "embed_url": None,
        "engage_url": "https://engage.example.com/",
        "in_engage": False,
        "can_follow_in_engage": True,
        "discovery_reason": "Expands French listening before bed",
        "bedtime_fit": True,
        "published_at_utc": ago(hours=18),
        "duration_seconds": 600,
        "duration_bucket": "quick",
        "quality_score": 5,
        "why_it_matters": "Natural intermediate French listening practice at a calm evening pace.",
        "takeaway_prompt": "Write down 2 French phrases you understood without effort.",
        "ad_free_video_ready": False,
        "ad_free_audio_ready": True,
        "download_status": "ready",
        "download_kind": "audio",
    },
    {
        "video_id": "w103VidOp01",
        "media_kind": "youtube",
        "title": "Zero-Drama UPS & Power Failover Testing for Homelab",
        "channel_id": "UCR-DXc1voovS8nhAvccRZhg",
        "channel_title": "Jeff Geerling",
        "pillar": "life_ops",
        "pillar_source": "llm",
        "origin": "rss",
        "url": "https://www.youtube.com/watch?v=w103VidOp01",
        "embed_url": "https://www.youtube-nocookie.com/embed/w103VidOp01?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3",
        "engage_url": None,
        "in_engage": False,
        "can_follow_in_engage": False,
        "discovery_reason": None,
        "bedtime_fit": False,
        "published_at_utc": ago(days=1),
        "duration_seconds": 540,
        "duration_bucket": "quick",
        "quality_score": 4,
        "why_it_matters": "Practical checklist to verify graceful shutdown before a real outage.",
        "takeaway_prompt": "Check one UPS battery status item this weekend.",
        "ad_free_video_ready": False,
        "ad_free_audio_ready": False,
        "download_status": "none",
        "download_kind": None,
    },
]
_MEDIA_INBOX: list[dict] = []
_MEDIA_HISTORY: dict[str, dict] = {}
_MEDIA_DOWNLOADS: dict[str, dict] = {}
_MEDIA_ENGAGED: set[str] = set()
_media_bytes_lock = threading.Lock()
_media_bytes_cache: dict[str, bytes] = {}


def fixture_media_bytes(kind: str) -> bytes:
    import shutil
    import subprocess
    import tempfile
    with _media_bytes_lock:
        if kind in _media_bytes_cache:
            return _media_bytes_cache[kind]
        exe = shutil.which("ffmpeg")
        if not exe:
            raise RuntimeError("ffmpeg is not installed: the fixture cannot make synthetic mp4/m4a")
        with tempfile.TemporaryDirectory(prefix="lifeos-fixture-media-") as d:
            if kind == "video":
                out = os.path.join(d, "sample.mp4")
                subprocess.run([
                    exe, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=0x15161a:s=160x90:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=220:duration=1:sample_rate=24000",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "32k",
                    "-movflags", "+faststart", "-shortest", out,
                ], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                out = os.path.join(d, "sample.m4a")
                subprocess.run([
                    exe, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=220:duration=1:sample_rate=24000",
                    "-c:a", "aac", "-b:a", "32k", "-f", "ipod", out,
                ], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(out, "rb") as fh:
                _media_bytes_cache[kind] = fh.read()
        return _media_bytes_cache[kind]


def media_body(prof: str, pillar: str | None = None, duration: str | None = None, kind: str | None = None, bedtime: bool = False) -> dict:
    if prof in ("empty", "notgen"):
        return {
            "status": "not_reported",
            "reason": "media curator has not run yet — Watch shelf is unknown, not empty",
            "curation_mode": "not_reported",
            "last_curated_at_utc": None,
            "last_discovery_at_utc": None,
            "channels_count": len(_MEDIA_CHANNELS),
            "engage_shows_count": 0,
            "engage_url": "https://engage.example.com/",
            "counts": {
                "total": 0,
                "by_pillar": _empty_pillar_counts(),
                "by_kind": {"youtube": 0, "podcast": 0},
                "bedtime": 0,
                "bedtime_ready": 0,
                "discovered": 0,
                "inbox": 0,
            },
            "momentum": {
                "week_watched": 0,
                "week_minutes": 0,
                "by_pillar": {p: 0 for p in PILLAR_ORDER},
                "recent": [],
            },
            "results": [],
        }
    with _MEDIA_LOCK:
        merged = [dict(r) for r in _MEDIA_INBOX] + [dict(r) for r in MEDIA_ITEMS]
        active = []
        seen = set()
        for r in merged:
            vid = r["video_id"]
            if vid in seen:
                continue
            seen.add(vid)
            h = _MEDIA_HISTORY.get(vid)
            if h and h.get("state") in ("watched", "dismissed"):
                continue
            dl = _MEDIA_DOWNLOADS.get(vid) or {}
            if dl.get("video"):
                r["ad_free_video_ready"] = True
                r["download_status"] = "ready"
                r["download_kind"] = "video"
            if dl.get("audio"):
                r["ad_free_audio_ready"] = True
                if not r["ad_free_video_ready"]:
                    r["download_status"] = "ready"
                    r["download_kind"] = "audio"
            if vid in _MEDIA_ENGAGED:
                r["in_engage"] = True
                r["can_follow_in_engage"] = False
            active.append(r)
        by_pillar = _tally_pillars(r.get("pillar") for r in active)
        by_kind = {
            "youtube": sum(1 for r in active if r.get("media_kind") == "youtube"),
            "podcast": sum(1 for r in active if r.get("media_kind") == "podcast"),
        }
        bedtime_n = sum(1 for r in active if r.get("bedtime_fit"))
        bedtime_ready_n = sum(1 for r in active if r.get("bedtime_fit") and r.get("ad_free_audio_ready"))
        discovered_n = sum(1 for r in active if r.get("origin") == "discovery")

        filtered = active
        if pillar == "unclassified":
            filtered = [r for r in filtered if r.get("pillar") is None]
        elif pillar is not None:
            filtered = [r for r in filtered if r.get("pillar") == pillar]
        if duration is not None:
            filtered = [r for r in filtered if r.get("duration_bucket") == duration]
        if kind is not None:
            filtered = [r for r in filtered if r.get("media_kind") == kind]
        if bedtime:
            filtered = [r for r in filtered if r.get("bedtime_fit") is True]
            filtered.sort(
                key=lambda it: (1 if it.get("ad_free_audio_ready") else 0, -(int(it.get("duration_seconds") or 9999)), int(it.get("quality_score") or 0)),
                reverse=True,
            )

        mom_by_p = {p: 0 for p in PILLAR_ORDER}
        recent = []
        week_s = 0
        for vid, h in _MEDIA_HISTORY.items():
            if h.get("state") != "watched":
                continue
            p = h.get("pillar")
            if p in mom_by_p:
                mom_by_p[p] += 1
            week_s += int(h.get("duration_seconds") or 0)
            recent.append({
                "video_id": vid,
                "media_kind": "podcast" if vid.startswith("pod_") else "youtube",
                "title": h.get("title") or vid,
                "pillar": p,
                "takeaway": h.get("takeaway") or "",
                "watched_at_utc": h.get("watched_at_utc") or ago(minutes=1),
                "duration_seconds": h.get("duration_seconds"),
            })
        recent.sort(key=lambda x: x["watched_at_utc"], reverse=True)
        return {
            "status": "ok",
            "reason": f"{len(active)} curated pick(s) ({by_kind['youtube']} video, {by_kind['podcast']} podcast)",
            "curation_mode": "llm",
            "last_curated_at_utc": ago(minutes=25),
            "last_discovery_at_utc": ago(hours=3),
            "channels_count": len(_MEDIA_CHANNELS),
            "engage_shows_count": 16,
            "engage_url": "https://engage.example.com/",
            "counts": {
                "total": len(active),
                "by_pillar": by_pillar,
                "by_kind": by_kind,
                "bedtime": bedtime_n,
                "bedtime_ready": bedtime_ready_n,
                "discovered": discovered_n,
                "inbox": len(_MEDIA_INBOX),
            },
            "momentum": {
                "week_watched": len(recent),
                "week_minutes": round(week_s / 60),
                "by_pillar": mom_by_p,
                "recent": recent[:5],
            },
            "results": filtered,
        }


# --- §3 /mail and /search (W-73) — synthetic ALICE / BOB only ----------------------------
MAIL_RECENT = (
    {
        "id": 3000000001,
        "sender": "ALICE",
        "subject": "Signed permission slip needed by Friday",
        "preview": "Could you send back the signed permission slip for swimming before Friday afternoon?",
        "body": "Hi, could you send back the signed permission slip for ALICE's swimming before Friday afternoon? The form is on the fridge.",
        "occurred_at_utc": ago(hours=2, minutes=15),
        "time_basis": "utc",
        "has_action": True,
    },
    {
        "id": 3000000002,
        "sender": "BOB",
        "subject": "Dentist quote ref 1138",
        "preview": "Sharing the updated quote for Thursday's 4:00 pm dentist slot.",
        "body": "Sharing the updated quote for Thursday's 4:00 pm dentist slot. Let me know if you want to move it.",
        "occurred_at_utc": ago(hours=6, minutes=40),
        "time_basis": "utc",
        "has_action": False,
    },
    {
        "id": 3000000003,
        "sender": "Front Desk",
        "subject": "Parcel ready for pickup",
        "preview": "Your package arrived at the front desk this morning.",
        "body": "Your package arrived at the front desk this morning and is available for pickup until 6 pm.",
        "occurred_at_utc": ago(days=1, hours=3),
        "time_basis": "utc",
        "has_action": False,
    },
)
for _ml in MAIL_RECENT:
    _mp, _mpsrc = _pillars.classify_event(
        source="email", title=_ml["subject"], summary=_ml["preview"], body=_ml["body"], channel="email"
    )
    _ml["pillar"] = _mp
    _ml["pillar_source"] = _mpsrc

NOTE_EMAIL_DEAD = {
    "connection": "email", "status": "dead", "visibility": "none",
    "rows_visible": 0, "staleness_seconds": None,
    "coverage_start": None, "coverage_end": None, "cadence": "on-demand",
    "note": "Email feed is not reporting. Its window is UNKNOWN, not an empty inbox.",
}


def mail_body(prof: str, limit: int = 6) -> dict:
    """`/mail` payload matching api/main.py key set exactly."""
    if prof in ("empty", "notgen"):
        return {"status": "not_reported", "limit": limit,
                "reason": "email feed is not reporting — recent mail is UNKNOWN, not empty",
                "results": []}
    rows = [dict(r) for r in MAIL_RECENT[:limit]]
    return {"status": "partial", "limit": limit, "reason": f"{len(rows)} recent email(s)", "results": rows}


def search_body(prof: str, query: str, source: str = "all", limit: int = 25) -> dict:
    """`/search` synthetic handler matching api/main.py key set exactly."""
    term = query.strip()
    if prof in ("empty", "notgen"):
        return {"query": term, "source": source, "total_returned": 0, "results": []}
    low = term.lower()
    hits = []
    if source in ("all", "debrief"):
        for d in DEBRIEF_ALL:
            for s in d["sections"]:
                if low in s["heading"].lower() or low in s["text"].lower():
                    kind_lbl = "Morning report" if d["kind"] == "morning" else "Catch-up"
                    hits.append({
                        "kind": "debrief", "id": d["id"], "source": "debrief", "channel": d["slot"],
                        "title": f"{kind_lbl} · {d['debrief_date']} ({s['heading']})",
                        "snippet": s["text"][:160], "occurred_at_utc": d["written_at_utc"],
                        "time_basis": "utc", "debrief_date": d["debrief_date"],
                        "debrief_kind": d["kind"], "debrief_slot": d["slot"],
                    })
                    break
    if source in ("all", "email"):
        for m in MAIL_RECENT:
            if low in m["subject"].lower() or low in m["body"].lower() or low in (m["sender"] or "").lower():
                hits.append({
                    "kind": "event", "id": m["id"], "source": "email", "channel": "email",
                    "title": m["subject"], "snippet": m["preview"],
                    "occurred_at_utc": m["occurred_at_utc"], "time_basis": m["time_basis"],
                    "debrief_date": None, "debrief_kind": None, "debrief_slot": None,
                })
    if source in ("all", "calendar"):
        for c in CALENDAR_UPCOMING:
            if low in c["title"].lower():
                hits.append({
                    "kind": "event", "id": c["id"], "source": "calendar", "channel": "calendar",
                    "title": c["title"], "snippet": c["title"],
                    "occurred_at_utc": c["start_at_utc"], "time_basis": c["time_basis"],
                    "debrief_date": None, "debrief_kind": None, "debrief_slot": None,
                })
    hits.sort(key=lambda h: (h["occurred_at_utc"], h["id"]), reverse=True)
    sliced = hits[:limit]
    return {"query": term, "source": source, "total_returned": len(sliced), "results": sliced}


def _fixture_wav_b64() -> str:
    """Tiny valid 0.15s PCM WAV encoded as base64 for synthetic Join TTS replies."""
    import base64
    import io
    import math
    import struct
    import wave

    sr = 16000
    n = int(sr * 0.15)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = b"".join(struct.pack("<h", int(3000 * math.sin(2 * math.pi * 440 * i / sr))) for i in range(n))
        wf.writeframes(frames)
    return base64.b64encode(buf.getvalue()).decode("ascii")


JOIN_VOICES = ("Abigail", "Ryan", "Serena", "Vivian", "onyx", "nova")


def debrief_join_body(req: dict, state: str = "both") -> tuple[int, dict]:
    """`POST /debrief/join` synthetic handler matching api/main.py key set exactly (W-72, W-75)."""
    q = str(req.get("question") or "").strip()
    audio_in = req.get("audio_b64")
    if not q and not audio_in:
        return 422, {"error": {"status": 422, "detail": "provide a question or an audio recording"}, "results": []}
    voice = str(req.get("voice") or "Abigail").strip()
    if voice not in JOIN_VOICES:
        return 422, {"error": {"status": 422, "detail": f"voice must be one of {', '.join(JOIN_VOICES)}"}, "results": []}
    if not q:
        q = "What needs my attention tonight?"
    debrief_id = req.get("debrief_id")
    sec_idx = req.get("section_index")
    ask_id = str(req.get("ask_id") or "").strip() or None
    item = None
    if debrief_id is not None:
        item = next((d for d in DEBRIEF_ALL if d["id"] == debrief_id), None)
        if item is None:
            return 404, {"error": {"status": 404, "detail": "no debrief with that id"}, "results": []}
    else:
        item = DEBRIEF_CATCHUP_TODAY if state != "none" else None
    focused_ask = None
    if ask_id and state in ("asks", "asks_audio", "carried"):
        focused_ask = next((a for a in _ASKED_ASKS if a["id"] == ask_id), None)
        if focused_ask and sec_idx is None:
            sec_idx = focused_ask.get("section_index")
    sec_heading = None
    if item and isinstance(sec_idx, int) and 0 <= sec_idx < len(item["sections"]):
        sec_heading = item["sections"][sec_idx]["heading"]
    where = f"In section {sec_idx + 1} ({sec_heading}), " if sec_heading else "In today's catch-up, "
    ql = q.lower()
    proposed_action = None
    if focused_ask and ("wrong" in ql or "mistake" in ql or "actually" in ql):
        answer = f"Got it — I can mark '{focused_ask['prompt']}' as wrong with that note. Tap below to confirm."
        proposed_action = {
            "type": "ask_answer",
            "ask_id": focused_ask["id"],
            "state": "wrong",
            "note": "Clarified in Discuss.",
            "label": f"Mark wrong: {focused_ask['prompt'][:50]}",
        }
    elif ("mark" in ql or "done" in ql) and state in ("asks", "asks_audio", "carried"):
        target_ask = focused_ask or _ASKED_ASKS[1]
        answer = "I can mark the signed document ask for BOB as done — tap below to confirm."
        proposed_action = {
            "type": "ask_answer",
            "ask_id": target_ask["id"],
            "state": "done",
            "note": None,
            "label": "Mark done: Send the signed document back to BOB.",
        }
    elif "dismiss" in ql:
        answer = "I can dismiss that waiting item — tap below to confirm."
        proposed_action = {
            "type": "dismiss",
            "kind": "conflict",
            "id": 412,
            "label": "Dismiss: Send the signed document back to BOB",
        }
    elif focused_ask:
        answer = (
            f"That item came from an email from ALICE and your {sec_heading or 'briefing'} section: "
            f"{focused_ask['quote']}"
        )
    else:
        answer = (
            f"{where}the top item is sending the signed document back to BOB, and ALICE has school pickup at 3:15."
        )
    speak = req.get("speak", True) is not False
    stt_ms = 180 if audio_in else None
    llm_ms = 420
    tts_ms = 640 if speak else None
    total_ms = (stt_ms or 0) + llm_ms + (tts_ms or 0)
    result = {
        "transcript": q,
        "answer": answer,
        "audio_b64": _fixture_wav_b64() if speak else None,
        "audio_mime": "audio/wav" if speak else None,
        "tts_status": "ok" if speak else "disabled",
        "voice": voice,
        "proposed_action": proposed_action,
        "debrief_id": item["id"] if item else None,
        "section_index": sec_idx if isinstance(sec_idx, int) else None,
        "section_heading": sec_heading,
        "ask_id": focused_ask["id"] if focused_ask else None,
        "grounded_in": {
            "debrief": item is not None, "asks": 5 if "asks" in state else 0,
            "calendar": len(CALENDAR_UPCOMING), "queue": 5, "ledger": 2,
            "provenance": 2 if focused_ask else 0,
        },
        "timings_ms": {
            "stt_ms": stt_ms,
            "llm_ms": llm_ms,
            "tts_ms": tts_ms,
            "total_ms": total_ms,
        },
    }
    return 200, {"results": [result]}


def debrief_join_speak_body(req: dict) -> tuple[int, dict]:
    """`POST /debrief/join/speak` synthetic handler matching api/main.py key set exactly (W-97)."""
    txt = str(req.get("text") or "").strip()
    if not txt or len(txt) > 1600:
        return 422, {"error": {"status": 422, "detail": "provide text between 1 and 1600 characters"}, "results": []}
    voice = str(req.get("voice") or "Abigail").strip()
    if voice not in JOIN_VOICES:
        return 422, {"error": {"status": 422, "detail": f"voice must be one of {', '.join(JOIN_VOICES)}"}, "results": []}
    return 200, {"results": [{
        "audio_b64": _fixture_wav_b64(),
        "audio_mime": "audio/wav",
        "tts_status": "ok",
        "voice": voice,
        "timings_ms": {"tts_ms": 220},
    }]}


_FEEDBACK_STORE: list[dict] = []
_FEEDBACK_SEQ = 80


def feedback_draft_body(req: dict) -> tuple[int, dict]:
    """`POST /feedback/draft` synthetic handler matching api/main.py key set exactly (W-99)."""
    txt = str(req.get("text") or "").strip()
    audio_in = req.get("audio_b64")
    if not txt and not audio_in:
        return 422, {"error": {"status": 422, "detail": "provide feedback text or an audio recording"}, "results": []}
    if not txt:
        txt = "Make the Join sheet faster when speaking"
    req_cat = str(req.get("category") or "auto").strip().lower()
    if req_cat not in ("auto", "bug", "idea", "ux"):
        return 422, {"error": {"status": 422, "detail": "invalid category"}, "results": []}
    cat = "bug" if (req_cat == "bug" or "bug" in txt.lower() or "broken" in txt.lower()) else ("chore" if req_cat == "ux" else "idea")
    ctx_in = req.get("context") if isinstance(req.get("context"), dict) else {}
    ctx = {
        "screen": ctx_in.get("screen"),
        "sheet": ctx_in.get("sheet"),
        "pillar": ctx_in.get("pillar"),
        "display_mode": ctx_in.get("display_mode"),
        "form_factor": ctx_in.get("form_factor"),
    }
    clar = req.get("clarifications") if isinstance(req.get("clarifications"), list) else []
    ambiguous = ("vague" in txt.lower() or "clarify" in txt.lower()) and not clar
    qs = ["Which screen or button should this appear on?"] if ambiguous else []
    pii_redacted = "@" in txt
    clean_txt = txt.replace("alice@example.com", "an email address")
    title = f"[lifeos] {clean_txt[:72]}"
    draft = {
        "title": title,
        "category": cat,
        "priority": "high" if cat == "bug" else "medium",
        "for_you": f"Delivers the improvement requested in LifeOS: {clean_txt[:140]}",
        "why": "Captured directly in-app so it lands in the backlog with clear context.",
        "next_step": "Implement in a worktree with unit tests, pixel checks, and review handoff.",
        "labels": [cat, "quick-win"],
    }
    return 200, {"results": [{
        "transcript": txt,
        "draft": draft,
        "follow_up_questions": qs,
        "ready_to_queue": len(qs) == 0,
        "pii_redacted": pii_redacted,
        "context": ctx,
    }]}


def feedback_submit_body(req: dict) -> tuple[int, dict]:
    """`POST /feedback/submit` synthetic handler matching api/main.py key set exactly (W-99)."""
    global _FEEDBACK_SEQ
    title = str(req.get("title") or "").strip()
    for_you = str(req.get("for_you") or "").strip()
    why = str(req.get("why") or "").strip()
    next_step = str(req.get("next_step") or "").strip()
    if len(title) < 4 or len(for_you) < 4 or len(why) < 4 or len(next_step) < 4:
        return 422, {"error": {"status": 422, "detail": "request validation failed"}, "results": []}
    if "@" in f"{title} {for_you} {why} {next_step}":
        return 422, {"error": {"status": 422, "detail": "feedback card still contains personal data (email_address)"}, "results": []}
    cat = str(req.get("category") or "idea").strip().lower()
    prio = str(req.get("priority") or "medium").strip().lower()
    if cat not in ("bug", "idea", "chore") or prio not in ("low", "medium", "high"):
        return 422, {"error": {"status": 422, "detail": "request validation failed"}, "results": []}
    labels = [str(x) for x in (req.get("labels") or [cat])][:4]
    if not title.lower().startswith("[lifeos]"):
        title = f"[lifeos] {title}"
    _FEEDBACK_SEQ += 1
    rec = {
        "feedback_id": f"fb0000000000{_FEEDBACK_SEQ:04d}",
        "status": "queued_kaneo",
        "kaneo_ticket": f"PRJ-{_FEEDBACK_SEQ}",
        "title": title[:120],
        "category": cat,
        "priority": prio,
        "labels": labels,
        "created_at_utc": "2026-11-25T05:30:00Z",
        "error": None,
    }
    _FEEDBACK_STORE.insert(0, rec)
    del _FEEDBACK_STORE[50:]
    return 200, {"results": [dict(rec)]}


def feedback_list_body(limit: int = 20) -> dict:
    return {"results": [dict(r) for r in _FEEDBACK_STORE[:limit]]}


_PREP_STORE: dict[str, dict] = {}
_PREP_ORDER: list[str] = []


def _prep_summary_item(full: dict) -> dict:
    return {
        "job_id": full["job_id"],
        "status": full["status"],
        "phase": full["phase"],
        "target": full["target"],
        "transcript": full["transcript"],
        "event_id": full["event_id"],
        "depth_used": full["depth_used"],
        "summary": full["summary"],
        "has_audio": full["has_audio"],
        "audio_url": full["audio_url"],
        "tts_status": full["tts_status"],
        "tts_lane": full["tts_lane"],
        "voice": full["voice"],
        "started_at_utc": full["started_at_utc"],
        "finished_at_utc": full["finished_at_utc"],
        "last_touchpoint_at_utc": full["last_touchpoint_at_utc"],
        "awaiting_reply": full["awaiting_reply"],
        "error": full["error"],
    }


def prep_body(req: dict) -> tuple[int, dict]:
    """`POST /prep` synthetic handler matching api/main.py key set exactly (W-84, W-86)."""
    import re
    import uuid

    q = str(req.get("query") or "").strip()
    event_id = req.get("event_id")
    audio_in = req.get("audio_b64")
    if not q and event_id is None and not audio_in:
        return 422, {"error": {"status": 422, "detail": "provide a person/topic query, an event_id, or an audio recording"}, "results": []}
    voice = str(req.get("voice") or "Abigail").strip()
    if voice not in JOIN_VOICES:
        return 422, {"error": {"status": 422, "detail": f"voice must be one of {', '.join(JOIN_VOICES)}"}, "results": []}
    depth = str(req.get("depth") or "auto").strip()
    if depth not in ("auto", "quick", "deep"):
        return 422, {"error": {"status": 422, "detail": "depth must be auto, quick, or deep"}, "results": []}

    target = "ALICE"
    cal_ev = None
    if event_id is not None:
        cal_ev = next((c for c in CALENDAR_UPCOMING if c["id"] == event_id), None)
        if cal_ev is None:
            return 404, {"error": {"status": 404, "detail": f"calendar event {event_id} not found"}, "results": []}
        target = cal_ev["title"]
    elif q:
        cleaned = re.sub(r"^\s*(?:prep(?:\s+me)?\s+for|brief\s+me\s+on|deep\s+dive\s+on)\s+", "", q, flags=re.I).strip()
        target = cleaned or q
    elif audio_in:
        q = "Prep me for ALICE"
        target = "ALICE"

    ql = q.lower()
    depth_used = "deep" if (depth == "deep" or (depth == "auto" and ("deep dive" in ql or "detailed" in ql))) else "quick"
    speak = req.get("speak", True) is not False
    tts_lane = ("longform" if depth_used == "deep" else "fast") if speak else "none"
    job_id = uuid.uuid4().hex[:16]
    sections = [
        {
            "heading": "Where you left off",
            "text": f"Your last exchange with {target} was about rescheduling Tuesday and coordinating the school form.",
        },
        {
            "heading": "Threads to pick back up",
            "text": f"{target} mentioned looking forward to the weekend cabin plans and wrapping up a big project at work.",
        },
        {
            "heading": "Open commitments",
            "text": f"Return the signed permission slip before Friday; {target} sent the last text and is waiting on a reply.",
        },
        {
            "heading": "Deeper questions to ask",
            "text": f"Ask how the big work project actually feels now that it is wrapping up, and what {target} hopes the weekend cabin trip feels like.",
        },
        {
            "heading": "Coming up & blind spots",
            "text": "One upcoming calendar block in the next 3 days. Note: 1:1 RCS messages are not captured, so very recent RCS texts may be missing.",
        },
    ]
    spoken = (
        f"Here is your prep for {target}. You last exchanged messages about Tuesday's schedule and the school form, "
        f"and {target} sent the latest message. Good threads to pick back up are how their big work project is wrapping up "
        f"and what they are hoping for from the weekend cabin trip. Keep in mind 1-to-1 RCS texts are not captured."
    )
    full = {
        "job_id": job_id,
        "status": "ready",
        "phase": "ready",
        "target": target,
        "transcript": q or f"Prep me for {target}",
        "event_id": event_id,
        "depth_used": depth_used,
        "summary": f"Last spoke with {target} about Tuesday and the school form; open cabin & work threads worth asking about.",
        "sections": sections,
        "spoken_script": spoken,
        "has_audio": speak,
        "audio_url": f"/prep/{job_id}/audio" if speak else None,
        "audio_b64": _fixture_wav_b64() if speak else None,
        "audio_mime": "audio/wav" if speak else None,
        "tts_status": "ok" if speak else "disabled",
        "tts_lane": tts_lane,
        "voice": voice,
        "started_at_utc": "2026-11-03T22:40:00Z",
        "finished_at_utc": "2026-11-03T22:40:12Z",
        "last_touchpoint_at_utc": "2026-11-03T21:41:07Z",
        "awaiting_reply": True,
        "coverage_gaps": [
            "SMS 1:1 RCS threads are not captured — recent RCS texts with this person may be missing.",
            "Calendar covers a rolling window (-2 days to +14 days) only.",
        ],
        "grounded_in": {
            "people": 1, "sms": 4, "sms_archive_matches": 14, "message_notifications": 2,
            "email": 1, "calendar": 1 if cal_ev else 0, "crossref": 1 if cal_ev else 0,
            "ledger_open": 1, "ledger_entries": 1,
            "debrief_mentions": 1, "debrief_asks": 1, "hindsight_facts": 2,
        },
        "error": None,
    }
    _PREP_STORE[job_id] = full
    _PREP_ORDER.insert(0, job_id)
    if req.get("async_job") is True:
        return 202, {"results": [_prep_summary_item(full)]}
    return 200, {"results": [full]}


def prep_list_body(limit: int = 20) -> dict:
    items = [_prep_summary_item(_PREP_STORE[jid]) for jid in _PREP_ORDER[:limit] if jid in _PREP_STORE]
    running = sum(1 for it in items if it["status"] == "running")
    ready = sum(1 for it in items if it["status"] == "ready")
    return {"running_count": running, "ready_count": ready, "results": items}


def prep_detail_body(job_id: str) -> tuple[int, dict]:
    full = _PREP_STORE.get(job_id)
    if full is None:
        return 404, {"error": {"status": 404, "detail": "no prep brief with that id"}, "results": []}
    out = dict(full)
    out["audio_b64"] = None
    return 200, {"results": [out]}


# --- W-48: the audio route's stand-in. NEVER real audio: a sine tone made by ffmpeg, once. -----------
_audio_lock = threading.Lock()
_audio_bytes: list = []


def fixture_ogg() -> bytes:
    """A small synthetic Ogg/Opus (a quiet 220 Hz tone, mono, 24 kb/s). Built at first request with ffmpeg
    and kept in memory. If ffmpeg is missing the route answers 500 and the audio checks FAIL -- they do not
    skip (AGENTS.md rule 10)."""
    import shutil
    import subprocess
    import tempfile
    with _audio_lock:
        if _audio_bytes:
            return _audio_bytes[0]
        exe = shutil.which("ffmpeg")
        if not exe:
            raise RuntimeError("ffmpeg is not installed: the fixture cannot make its synthetic ogg")
        with tempfile.TemporaryDirectory(prefix="lifeos-fixture-audio-") as d:
            out = os.path.join(d, "tone.ogg")
            subprocess.run([exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency=220:duration={FIXTURE_AUDIO_SECONDS}:sample_rate=24000",
                            "-af", "volume=0.2", "-c:a", "libopus", "-b:a", "24k", "-ac", "1", "-f", "ogg", out],
                           check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(out, "rb") as fh:
                _audio_bytes.append(fh.read())
        return _audio_bytes[0]


def parse_range(header, size: int):
    """`bytes=a-b` | `a-` | `-n` -> (start, end) inclusive; None for no Range; False when unsatisfiable."""
    import re
    if not header:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":
        n = int(m.group(2))
        return (max(0, size - n), size - 1) if n > 0 else False
    start = int(m.group(1))
    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    return (start, end) if start < size and start <= end else False


PROFILES = ("live", "noisy", "leakbrief", "legacybody", "live-brief", "live-audio", "stale-brief", "future-event", "empty", "notgen", "blank",
            "error", "scoped", "apishape", "weather-stale", "placeholder",
            "ownwork-failed", "ownwork-none", "stale-build",
            # W-46: the debrief on Today in its two other states (the default is "both today";
            # `empty`/`notgen` are "nothing ever"). Everything else in them is the `live` profile.
            "debrief-morning", "debrief-missing",
            # W-48: the same day with today's CATCH-UP voiced (has_audio true, so the play control draws)
            "debrief-audio",
            # W-53: today's catch-up ASKS things (five, one answered); POST /debrief/ask is live and in memory
            "debrief-asks",
            # W-52 + W-53 together: today's catch-up is voiced AND asks things (audio + asks + catch-up bullets)
            "debrief-asks-audio",
            # W-56: the same five asks, each linked to an earlier ask the reader may already have answered
            "debrief-carried",
            # W-63 / W-90: weekly self-improvement proposals (two unanswered, apply states, and empty week)
            "proposals", "proposals-apply", "proposals-empty")


# --- W-63: synthetic weekly proposals & in-memory answers -----------------------------------------------
PROPOSAL_ITEMS = [
    {
        "id": "a1b2c3d4e5f60708",
        "kind": "resend",
        "count": 2,
        "first_at_utc": ago(days=5),
        "last_at_utc": ago(days=1),
        "quote": None,
        "capability_id": "setting:telegram.reactions",
        "capability_title": "Acknowledge messages with a Telegram reaction while thinking.",
        "capability_state": "available_off",
        "capability_source": "installed",
        "how": "setting: hermes config set telegram.reactions true",
        "touches": ["setting"],
        "caution": False,
        "change": "Turn on Telegram reactions so messages show received right away.",
        "test": "Send a short message and confirm a reaction appears within a few seconds.",
        "undo": "Set telegram.reactions back to false in config.yaml.",
    },
    {
        "id": "1122334455667788",
        "kind": "correction",
        "count": 1,
        "first_at_utc": ago(days=3),
        "last_at_utc": ago(days=3),
        "quote": "ALICE said Tuesday, not Thursday for the permit",
        "capability_id": "skill:optional/recaps",
        "capability_title": "Write a short recap of a long thread.",
        "capability_state": "available_off",
        "capability_source": "installed",
        "how": "skill: hermes skills install optional/recaps",
        "touches": ["skill"],
        "caution": False,
        "change": "Enable the optional recap skill to verify dates before replying.",
        "test": "Check next week's summaries for exact day-of-week accuracy.",
        "undo": "Disable the optional recap skill.",
    },
]
_PROPOSAL_LOCK = threading.Lock()
_PROPOSAL_ANSWERS: dict[str, dict] = {}


LEDGER_ITEMS = [
    {
        "id": 9801,
        "ledger_date": "2026-11-03",
        "entry_kind": "open_item",
        "text": "Confirm BOB's winter soccer registration before Friday",
        "occurred_at_utc": ago(hours=16),
        "time_basis": "local_naive",
    },
    {
        "id": 9802,
        "ledger_date": "2026-11-02",
        "entry_kind": "open_item",
        "text": "Schedule annual furnace filter check with ALICE",
        "occurred_at_utc": ago(days=1, hours=16),
        "time_basis": "local_naive",
    },
    {
        "id": 9803,
        "ledger_date": "2026-11-01",
        "entry_kind": "entry",
        "text": "Renewed library cards for CHILD and BOB",
        "occurred_at_utc": ago(days=2, hours=16),
        "time_basis": "local_naive",
    },
]
for _lg in LEDGER_ITEMS:
    _lp, _lpsrc = _pillars.classify_event(source="ledger", title=_lg["text"], body=_lg["text"], channel="ledger")
    _lg["pillar"] = _lp
    _lg["pillar_source"] = _lpsrc


def ledger_body(prof: str, kind: str = "open", limit: int = 40, pillar: str | None = None) -> dict:
    if prof in ("empty", "notgen"):
        return {
            "status": "not_reported",
            "reason": "ledger feed is not reporting — household loops are UNKNOWN, not empty",
            "kind": kind, "limit": limit, "pillar": pillar,
            "counts": {"open": 0, "entries": 0, "total": 0, "by_pillar": _empty_pillar_counts()},
            "results": [],
        }
    with DISMISS_LOCK:
        ignored_events = set(IGNORED.get("event", ()))
    active = [r for r in LEDGER_ITEMS if r["id"] not in ignored_events]
    n_open = sum(1 for r in active if r["entry_kind"] == "open_item")
    n_entries = sum(1 for r in active if r["entry_kind"] == "entry")
    if kind == "open":
        filtered = [r for r in active if r["entry_kind"] == "open_item"]
    elif kind == "entries":
        filtered = [r for r in active if r["entry_kind"] == "entry"]
    else:
        filtered = active
    by_pillar = _tally_pillars(r.get("pillar") for r in filtered)
    if pillar == "unclassified":
        filtered = [r for r in filtered if r.get("pillar") is None]
    elif pillar is not None:
        filtered = [r for r in filtered if r.get("pillar") == pillar]
    sliced = filtered[:limit]
    return {
        "status": "ok",
        "reason": f"{len(sliced)} ledger item(s)",
        "kind": kind, "limit": limit, "pillar": pillar,
        "counts": {"open": n_open, "entries": n_entries, "total": len(active), "by_pillar": by_pillar},
        "results": sliced,
    }


def _proposal_apply_fields(item: dict, ans: dict | None) -> dict:
    if not ans or ans.get("state") != "approve":
        return {"apply_status": None, "apply_note": None, "applied_at_utc": None, "kaneo_ticket": None}
    how = str(item.get("how") or "")
    touches = item.get("touches") if isinstance(item.get("touches"), list) else []
    tier1 = (how.startswith("setting:") or how.startswith("skill:")) and not item.get("caution") and "access" not in touches
    if tier1:
        return {
            "apply_status": "waiting_undo",
            "apply_note": "Approved — applying in ~10 min (tap Undo to cancel)",
            "applied_at_utc": None,
            "kaneo_ticket": None,
        }
    return {
        "apply_status": "waiting_undo",
        "apply_note": "Approved — queuing on Kaneo in ~10 min (tap Undo to cancel)",
        "applied_at_utc": None,
        "kaneo_ticket": None,
    }


def proposals_body(prof: str) -> dict:
    counts_base = {
        "slow_answer": 9, "resend": 2, "job_failed": 1, "correction": 1,
        "ask_wrong": 0, "ask_back": 0, "ask_ignored": 4,
    }
    if prof == "proposals":
        with _PROPOSAL_LOCK:
            items = []
            for p in PROPOSAL_ITEMS:
                ans = _PROPOSAL_ANSWERS.get(p["id"])
                pp, ppsrc = _pillars.classify_proposal(p)
                items.append({**p, "answer": ans, **_proposal_apply_fields(p, ans), "pillar": pp, "pillar_source": ppsrc})
        unanswered = sum(1 for p in items if p["answer"] is None)
        return {
            "status": "ok",
            "week": "2026-W45",
            "generated_at_utc": ago(hours=12),
            "window_days": 14,
            "line": "2 proposals from 9 slow answers, 4 ignored asks, 2 re-sends",
            "friction_counts": counts_base,
            "not_measured": {},
            "unanswered_count": unanswered,
            "results": items,
        }
    if prof == "proposals-apply":
        tier2_item = {
            "id": "9988776655443322",
            "kind": "slow_answer",
            "count": 9,
            "first_at_utc": ago(days=6),
            "last_at_utc": ago(days=1),
            "quote": None,
            "capability_id": "release:v0.23.3:item1",
            "capability_title": "Upgrade Hermes to v0.23.3 for faster tool streaming.",
            "capability_state": "needs_update",
            "capability_source": "release",
            "how": "update: v0.23.3",
            "touches": ["update"],
            "caution": False,
            "change": "Upgrade Hermes to v0.23.3 to cut reply latency on long turns.",
            "test": "Run three long queries and check response duration stays under 2 minutes.",
            "undo": "Roll back the Hermes git checkout to the prior tag and restart the gateway.",
        }
        items = [
            {
                **PROPOSAL_ITEMS[0],
                "answer": {"state": "approve", "note": None, "answered_at_utc": ago(hours=3)},
                "apply_status": "applied",
                "apply_note": "Applied on 2026-11-03 · verified active (tap Undo to roll back)",
                "applied_at_utc": ago(hours=2),
                "kaneo_ticket": None,
                **dict(zip(("pillar", "pillar_source"), _pillars.classify_proposal(PROPOSAL_ITEMS[0]))),
            },
            {
                **PROPOSAL_ITEMS[1],
                "answer": {"state": "approve", "note": None, "answered_at_utc": ago(minutes=4)},
                "apply_status": "waiting_undo",
                "apply_note": "Approved — applying in ~6 min (tap Undo to cancel)",
                "applied_at_utc": None,
                "kaneo_ticket": None,
                **dict(zip(("pillar", "pillar_source"), _pillars.classify_proposal(PROPOSAL_ITEMS[1]))),
            },
            {
                **tier2_item,
                "answer": {"state": "approve", "note": None, "answered_at_utc": ago(hours=1)},
                "apply_status": "queued_kaneo",
                "apply_note": "Queued on Kaneo (PRJ-42) for harness execution",
                "applied_at_utc": None,
                "kaneo_ticket": "PRJ-42",
                **dict(zip(("pillar", "pillar_source"), _pillars.classify_proposal(tier2_item))),
            },
        ]
        return {
            "status": "ok",
            "week": "2026-W45",
            "generated_at_utc": ago(hours=12),
            "window_days": 14,
            "line": "3 proposals from 9 slow answers, 4 ignored asks, 2 re-sends",
            "friction_counts": counts_base,
            "not_measured": {},
            "unanswered_count": 0,
            "results": items,
        }
    if prof == "proposals-empty":
        return {
            "status": "ok",
            "week": "2026-W45",
            "generated_at_utc": ago(hours=12),
            "window_days": 14,
            "line": "9 slow answers, nothing that fits",
            "friction_counts": {**counts_base, "resend": 0, "correction": 0, "job_failed": 0, "ask_ignored": 0},
            "not_measured": {},
            "unanswered_count": 0,
            "results": [],
        }
    return {
        "status": "not_reported",
        "week": None,
        "generated_at_utc": None,
        "window_days": 14,
        "line": "No weekly proposals run yet.",
        "friction_counts": {k: 0 for k in counts_base},
        "not_measured": {},
        "unanswered_count": 0,
        "results": [],
    }


def apply_proposal_answer(pid: str, state: str, note: str | None) -> tuple[int, dict]:
    item = next((p for p in PROPOSAL_ITEMS if p["id"] == pid), None)
    if item is None:
        return 404, {}
    clean = (note or "").strip() or None
    if state == "open":
        clean = None
    with _PROPOSAL_LOCK:
        cur = _PROPOSAL_ANSWERS.get(pid)
        cur_pair = (cur["state"], cur["note"]) if cur else ("open", None)
        already = cur_pair == (state, clean)
        if not already:
            if state == "open":
                _PROPOSAL_ANSWERS.pop(pid, None)
            else:
                _PROPOSAL_ANSWERS[pid] = {"state": state, "note": clean, "answered_at_utc": iso(NOW)}
        ans = _PROPOSAL_ANSWERS.get(pid)
    proj = _proposal_apply_fields(item, ans)
    return 200, {
        "results": [{"proposal_id": pid, "answer": ans, **proj}],
        "proposal_id": pid,
        "state": state,
        "already": already,
        "applied": False,
        "wrote": None if already else {"file": "proposal_answers.db", "table": "proposal_answer"},
    }


class Handler(SimpleHTTPRequestHandler):
    server_version = "lifeos-fixture/1"
    protocol_version = "HTTP/1.1"

    # -- plumbing ----------------------------------------------------------
    def _send(self, status: int, payload, ctype="application/json; charset=utf-8"):
        if not isinstance(payload, (bytes, bytearray)):
            payload = json.dumps(payload, ensure_ascii=False, indent=None).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")   # contract §1
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def envelope(self, route: str, results, **extra):
        """Contract §2. `blank` profile omits data_notes on purpose — to prove the UI complains."""
        body = {"generated_at": iso(NOW)}
        if self.server.profile != "blank":
            body["data_notes"] = list(NOTES.get(route, []))
            if self.server.profile == "stale-build":
                body["data_notes"].append(note_readmodel_stale())
        body["results"] = results
        body.update(extra)
        return body

    def log_message(self, fmt, *args):   # quieter, and no query strings in the log
        sys.stderr.write("[fixture] %s %s\n" % (self.command, urlparse(self.path).path))

    def _proxy(self, path):
        """Forward a data route to a REAL API and relay its body verbatim.

        `--proxy <origin>` turns this server into a same-origin façade for the live API:
        the browser talks to one origin (this one, which also serves the static files), so
        no CORS is needed — the real API deliberately sends none, and production is
        same-origin behind Tailscale anyway. **Nothing is rewritten**: the body is relayed
        byte-for-byte, so what the client sees here is what the API sent. This is for
        verifying the renderer against real data; the fixture profiles below stay
        synthetic and are what the committed checks run against by default.
        """
        import urllib.error
        import urllib.request
        url = self.server.proxy_origin.rstrip("/") + path
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                body = r.read()
                status = r.status
                ctype = r.headers.get("Content-Type", "application/json; charset=utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            status = exc.code
            ctype = exc.headers.get("Content-Type", "application/json; charset=utf-8")
        except Exception as exc:                      # network level
            return self._send(502, {"detail": "proxy to %s failed: %s" % (url, exc)})
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        return self._end_headers(body)

    def _end_headers(self, body):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _static(self):
        """Serve this directory (web/) as plain files, so one process runs the whole app."""
        path = urlparse(self.path).path
        if path == "/web" or path.startswith("/web/"):
            self.path = path[4:] or "/"
        return SimpleHTTPRequestHandler.do_GET(self)

    # -- verbs -------------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)

        if path in ("/", "/web/") or path.startswith("/web/"):
            return self._static()
        if not path.startswith(tuple(Route.paths)) and path != "/health":
            return SimpleHTTPRequestHandler.do_GET(self)   # favicon, manifest, whatever

        # --proxy: relay every contract route to the real API, byte-for-byte. The static
        # files this server also owns must be excluded FIRST — `str.startswith("/")`
        # matches every path, so a naive prefix check proxied index.html and 404'd it.
        proxy = getattr(self.server, "proxy_origin", None)
        is_asset = path in ("/", "/web/") or path.startswith("/web/")
        if proxy and not is_asset and (
                path.startswith(tuple(Route.paths)) or path == "/health"):
            return self._proxy(self.path)

        if self.server.profile == "error":
            return self._send(500, {"detail": "fixture profile 'error'"})
        try:
            return self.route_get(path, qs)
        except Exception as exc:                     # never leak a traceback to the page
            return self._send(500, {"detail": "%s: %s" % (type(exc).__name__, exc)})

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if self.server.profile == "error":
            return self._send(500, {"detail": "fixture profile 'error'"})
        if parsed.path == "/debrief/ask/break":
            return self._debrief_break(raw)
        if parsed.path == "/debrief/ask":
            return self._debrief_ask(raw)
        if parsed.path == "/debrief/join/speak":
            return self._debrief_join_speak(raw)
        if parsed.path == "/debrief/join":
            return self._debrief_join(raw)
        if parsed.path == "/feedback/draft":
            return self._feedback_draft(raw)
        if parsed.path == "/feedback/submit":
            return self._feedback_submit(raw)
        if parsed.path == "/prep":
            return self._prep_brief(raw)
        if parsed.path == "/proposal":
            return self._proposal_answer(raw)
        if parsed.path == "/telemetry":
            return self._telemetry(raw)
        if parsed.path == "/media/save":
            return self._media_save(raw)
        if parsed.path == "/media/state":
            return self._media_state(raw)
        if parsed.path == "/media/download":
            return self._media_download(raw)
        if parsed.path == "/media/engage":
            return self._media_engage(raw)
        if parsed.path == "/media/channel":
            return self._media_channel(raw)
        if parsed.path != "/dismiss":
            return self._send(404, {"detail": "no such route"})
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"detail": "body is not JSON"})
        kind, row_id = body.get("kind"), body.get("id")
        restore = body.get("restore", False)
        if kind not in ("conflict", "event") or not isinstance(row_id, int):
            return self._send(400, {"detail": 'body must be {"kind":"conflict"|"event","id":int}'})
        if not isinstance(restore, bool):
            return self._send(400, {"detail": '"restore" must be a boolean'})
        try:
            row = find_row(kind, row_id, self.server.profile)   # 404 before any state change
        except KeyError:
            return self._send(404, {"detail": "no such row"})
        outcome = apply_dismissal(kind, row_id, restore=restore)
        row.pop("ignored_at", None)
        if not outcome["restored"]:
            row["ignored_at"] = outcome["ignored_at"]
        # contract §3: the response says which direction happened
        return self._send(200, self.envelope("dismiss", [row],
                                             **{k: outcome[k] for k in
                                                ("restored", "already_ignored", "ignored_at")}))

    # -- routes ------------------------------------------------------------
    def _debrief_ask(self, raw):
        """`POST /debrief/ask` (contract §3, W-53) in memory: 404 for an ask no debrief served, 422 for a bad
        body, the §2 envelope for both. Only the `debrief-asks` profile has asks, so every other profile 404s."""
        def refuse(status, detail):
            return self._send(status, self.envelope("debrief_ask", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        ask_id, state, note = body.get("ask_id"), body.get("state"), body.get("note")
        if (not isinstance(ask_id, str) or not 1 <= len(ask_id) <= 64 or state not in ("done", "not_yet", "wrong", "open")
                or (note is not None and (not isinstance(note, str) or len(note) > ASK_NOTE_MAX))):
            return refuse(422, "request validation failed")
        if self.server.profile not in ("debrief-asks", "debrief-asks-audio", "debrief-carried"):
            return refuse(404, "no such ask")
        status, result = apply_answer(ask_id, state, note)
        if status == 404:
            return refuse(404, "no such ask")
        return self._send(200, self.envelope("debrief_ask", result.pop("results"), **result))

    def _feedback_draft(self, raw):
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(422, self.envelope("proposals", [], error={"status": 422, "detail": "body is not JSON"}))
        if not isinstance(body, dict):
            return self._send(422, self.envelope("proposals", [], error={"status": 422, "detail": "request validation failed"}))
        status, res = feedback_draft_body(body)
        results = res.pop("results", [])
        return self._send(status, self.envelope("proposals", results, **res))

    def _feedback_submit(self, raw):
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(422, self.envelope("proposals", [], error={"status": 422, "detail": "body is not JSON"}))
        if not isinstance(body, dict):
            return self._send(422, self.envelope("proposals", [], error={"status": 422, "detail": "request validation failed"}))
        status, res = feedback_submit_body(body)
        results = res.pop("results", [])
        return self._send(status, self.envelope("proposals", results, **res))

    def _debrief_join_speak(self, raw):
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(422, self.envelope("debrief", [], error={"status": 422, "detail": "body is not JSON"}))
        if not isinstance(body, dict):
            return self._send(422, self.envelope("debrief", [], error={"status": 422, "detail": "request validation failed"}))
        status, res = debrief_join_speak_body(body)
        results = res.pop("results", [])
        return self._send(status, self.envelope("debrief", results, **res))

    def _debrief_join(self, raw):
        prof = self.server.profile
        state = {"empty": "none", "notgen": "none", "debrief-morning": "morning_only",
                 "debrief-missing": "missing", "debrief-audio": "both_audio",
                 "debrief-asks": "asks", "debrief-asks-audio": "asks_audio",
                 "debrief-carried": "carried"}.get(prof, "both")
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(422, self.envelope("debrief", [], error={"status": 422, "detail": "body is not JSON"}))
        if not isinstance(body, dict):
            return self._send(422, self.envelope("debrief", [], error={"status": 422, "detail": "request validation failed"}))
        status, res = debrief_join_body(body, state)
        results = res.pop("results", [])
        return self._send(status, self.envelope("debrief", results, **res))

    def _prep_brief(self, raw):
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(422, self.envelope("timeline", [], error={"status": 422, "detail": "body is not JSON"}))
        if not isinstance(body, dict):
            return self._send(422, self.envelope("timeline", [], error={"status": 422, "detail": "request validation failed"}))
        status, res = prep_body(body)
        results = res.pop("results", [])
        return self._send(status, self.envelope("timeline", results, **res))

    def _proposal_answer(self, raw):
        """`POST /proposal` (contract §3, W-63) in memory: 404 for unknown id, 422 for bad body."""
        def refuse(status, detail):
            return self._send(status, self.envelope("proposals", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        if not isinstance(body, dict):
            return refuse(422, "request validation failed")
        pid, st, note = body.get("proposal_id"), body.get("state"), body.get("note")
        if (not isinstance(pid, str) or not 1 <= len(pid) <= 64
                or st not in ("approve", "not_now", "never", "open")
                or (note is not None and (not isinstance(note, str) or len(note) > ASK_NOTE_MAX))):
            return refuse(422, "request validation failed")
        if self.server.profile != "proposals":
            return refuse(404, "no such proposal")
        status, result = apply_proposal_answer(pid, st, note)
        if status == 404:
            return refuse(404, "no such proposal")
        return self._send(200, self.envelope("proposals", result.pop("results"), **result))

    def _telemetry(self, raw):
        """`POST /telemetry` (contract §3, W-87) in memory: strict validation, 202 Accepted."""
        import re
        def refuse(status, detail):
            return self._send(status, self.envelope("debrief", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        if not isinstance(body, dict) or set(body) != {"events"}:
            return refuse(422, "request validation failed")
        events = body.get("events")
        if not isinstance(events, list) or not (1 <= len(events) <= 50):
            return refuse(422, "request validation failed")
        allowed_ev_keys = {
            "session_id", "event_type", "occurred_at_utc", "display_mode", "form_factor",
            "screen", "sheet", "control_id", "target_ref", "dwell_ms", "audio_ms", "meta",
        }
        allowed_types = {"session_start", "session_end", "screen_dwell", "action", "audio_segment"}
        allowed_screens = {"today", "watch", "debrief", "proposals", "records", "queue", "timeline", "ledger", "prep", "infra", "brief", "ask"}
        allowed_sheets = {None, "settings", "debrief_history", "mail_detail", "join", "prep", "crossref", "media_player", "media_channels", "media_save"}
        allowed_meta = {"completion", "playback_rate", "result_count", "section_index", "screen_hidden", "queued_offline"}
        for ev in events:
            if not isinstance(ev, dict) or not (set(ev) <= allowed_ev_keys):
                return refuse(422, "request validation failed")
            if (ev.get("event_type") not in allowed_types
                    or ev.get("display_mode") not in ("standalone", "browser")
                    or ev.get("form_factor") not in ("mobile", "desktop")
                    or ev.get("screen") not in allowed_screens
                    or ev.get("sheet") not in allowed_sheets):
                return refuse(422, "request validation failed")
            sid = ev.get("session_id")
            if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", sid):
                return refuse(422, "request validation failed")
            occ = ev.get("occurred_at_utc")
            if not isinstance(occ, str) or not re.search(r"(Z|[+-]\d{2}:\d{2})$", occ):
                return refuse(422, "request validation failed")
            if ev.get("event_type") == "action" and not isinstance(ev.get("control_id"), str):
                return refuse(422, "request validation failed")
            if ev.get("control_id") is not None and (not isinstance(ev["control_id"], str) or not re.fullmatch(r"[a-z0-9_.-]{1,64}", ev["control_id"])):
                return refuse(422, "request validation failed")
            if ev.get("target_ref") is not None and (not isinstance(ev["target_ref"], str) or not re.fullmatch(r"[a-z0-9:_./-]{1,96}", ev["target_ref"])):
                return refuse(422, "request validation failed")
            for dur_k in ("dwell_ms", "audio_ms"):
                dv = ev.get(dur_k)
                if dv is not None and (isinstance(dv, bool) or not isinstance(dv, int) or not (0 <= dv <= 86_400_000)):
                    return refuse(422, "request validation failed")
            if ev.get("event_type") == "screen_dwell" and (ev.get("dwell_ms") is None or ev.get("audio_ms") is not None):
                return refuse(422, "request validation failed")
            if ev.get("event_type") == "audio_segment" and (ev.get("audio_ms") is None or ev.get("dwell_ms") is not None):
                return refuse(422, "request validation failed")
            meta = ev.get("meta")
            if meta is not None:
                if not isinstance(meta, dict) or not (set(meta) <= allowed_meta):
                    return refuse(422, "request validation failed")
                for mv in meta.values():
                    if isinstance(mv, str):
                        return refuse(422, "request validation failed")
        received_utc = iso(NOW)
        return self._send(202, self.envelope(
            "debrief",
            [{"recorded": len(events), "received_at_utc": received_utc}],
            recorded=len(events),
            received_at_utc=received_utc,
            wrote={"file": "telemetry.db", "table": "telemetry_event"},
            no_learning_note="Collect-only telemetry. Nothing in ranking or proposals reads telemetry.db yet.",
        ))

    def _media_save(self, raw):
        import re
        from urllib.parse import parse_qs as _pqs
        def refuse(status, detail):
            return self._send(status, self.envelope("media", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        if not isinstance(body, dict) or not isinstance(body.get("url"), str):
            return refuse(422, "request validation failed")
        url_s = body["url"].strip()
        if "/shorts/" in url_s.lower():
            return refuse(422, "YouTube Shorts are blocked from the Watch shelf.")
        p_up = urlparse(url_s)
        host = (p_up.hostname or "").lower().replace("www.", "")
        if host not in ("youtube.com", "m.youtube.com", "youtu.be"):
            return refuse(422, "URL host is not YouTube.")
        vid = p_up.path.strip("/").split("/")[0] if host == "youtu.be" else (_pqs(p_up.query).get("v") or [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return refuse(422, "Could not extract a valid 11-character YouTube video id.")
        pil = body.get("pillar") or "life_ops"
        if pil not in PILLAR_ORDER:
            return refuse(422, "Unknown pillar slug.")
        auto_dl = bool(body.get("auto_download", True))
        with _MEDIA_LOCK:
            if not any(x["video_id"] == vid for x in _MEDIA_INBOX):
                _MEDIA_INBOX.insert(0, {
                    "video_id": vid,
                    "media_kind": "youtube",
                    "title": f"Saved YouTube Lesson ({vid})",
                    "channel_id": "",
                    "channel_title": "Saved link",
                    "pillar": pil,
                    "pillar_source": "override" if body.get("pillar") else "rule",
                    "origin": "inbox",
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "embed_url": f"https://www.youtube-nocookie.com/embed/{vid}?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3",
                    "engage_url": None,
                    "in_engage": False,
                    "can_follow_in_engage": False,
                    "discovery_reason": None,
                    "bedtime_fit": False,
                    "published_at_utc": ago(minutes=1),
                    "duration_seconds": 660,
                    "duration_bucket": "standard",
                    "quality_score": 5,
                    "why_it_matters": "Saved directly to your Watch inbox for intentional playback.",
                    "takeaway_prompt": "What is your key takeaway or next action from this video?",
                    "ad_free_video_ready": auto_dl,
                    "ad_free_audio_ready": False,
                    "download_status": "ready" if auto_dl else "none",
                    "download_kind": "video" if auto_dl else None,
                })
                if auto_dl:
                    _MEDIA_DOWNLOADS[vid] = {"video": True, "audio": False}
        return self._send(202, self.envelope("media", [{
            "video_id": vid, "pillar": pil, "origin": "inbox",
            "download_status": "downloading" if auto_dl else "none",
        }]))

    def _media_state(self, raw):
        import re
        def refuse(status, detail):
            return self._send(status, self.envelope("media", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        if not isinstance(body, dict):
            return refuse(422, "request validation failed")
        vid, st, take = body.get("video_id"), body.get("state"), body.get("takeaway")
        if (not isinstance(vid, str) or not re.fullmatch(r"(?:[A-Za-z0-9_-]{11}|pod_[0-9a-f]{16})", vid)
                or st not in ("watched", "dismissed", "unwatched")
                or (take is not None and (not isinstance(take, str) or len(take) > 280))):
            return refuse(422, "request validation failed")
        with _MEDIA_LOCK:
            src = next((r for r in (_MEDIA_INBOX + MEDIA_ITEMS) if r["video_id"] == vid), None)
            if src is None:
                return refuse(404, "No curated or saved media item has that video_id.")
            now_s = ago(seconds=1)
            entry = {
                "video_id": vid, "media_kind": "podcast" if vid.startswith("pod_") else "youtube",
                "state": st, "pillar": src.get("pillar") or "life_ops",
                "title": src.get("title") or vid, "channel_title": src.get("channel_title") or "",
                "duration_seconds": src.get("duration_seconds"),
                "takeaway": (take or "").strip() if st == "watched" else "",
                "watched_at_utc": now_s if st == "watched" else None,
                "updated_at_utc": now_s,
            }
            _MEDIA_HISTORY[vid] = entry
        return self._send(200, self.envelope("media", [entry]))

    def _media_download(self, raw):
        import re
        def refuse(status, detail):
            return self._send(status, self.envelope("media", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        vid = body.get("video_id") if isinstance(body, dict) else None
        kind = body.get("kind", "video") if isinstance(body, dict) else None
        if not isinstance(vid, str) or not re.fullmatch(r"(?:[A-Za-z0-9_-]{11}|pod_[0-9a-f]{16})", vid) or kind not in ("video", "audio"):
            return refuse(422, "request validation failed")
        if vid.startswith("pod_") and kind != "audio":
            return refuse(422, "Podcast episodes support audio download only.")
        with _MEDIA_LOCK:
            if not any(r["video_id"] == vid for r in (_MEDIA_INBOX + MEDIA_ITEMS)):
                return refuse(404, "no curated or saved media item with that video_id")
            cur = _MEDIA_DOWNLOADS.setdefault(vid, {"video": False, "audio": False})
            cur[kind] = True
        return self._send(202, self.envelope("media", [{"video_id": vid, "kind": kind, "download_status": "ready"}]))

    def _media_engage(self, raw):
        import re
        def refuse(status, detail):
            return self._send(status, self.envelope("media", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        vid = body.get("video_id") if isinstance(body, dict) else None
        if not isinstance(vid, str) or not re.fullmatch(r"(?:[A-Za-z0-9_-]{11}|pod_[0-9a-f]{16})", vid):
            return refuse(422, "request validation failed")
        if not vid.startswith("pod_"):
            return refuse(422, "Only podcast episodes can be opened/followed in Engage.")
        with _MEDIA_LOCK:
            src = next((r for r in (_MEDIA_INBOX + MEDIA_ITEMS) if r["video_id"] == vid), None)
            if src is None:
                return refuse(404, "No curated podcast item has that video_id.")
            already = bool(src.get("in_engage")) or (vid in _MEDIA_ENGAGED)
            _MEDIA_ENGAGED.add(vid)
        return self._send(200, self.envelope("media", [{
            "video_id": vid,
            "in_engage": True,
            "already_subscribed": already,
            "engage_url": "https://engage.example.com/",
        }]))

    def _media_channel(self, raw):
        def refuse(status, detail):
            return self._send(status, self.envelope("media", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        if not isinstance(body, dict) or body.get("action") not in ("add", "remove"):
            return refuse(422, "request validation failed")
        with _MEDIA_LOCK:
            if body["action"] == "remove":
                cid = str(body.get("channel_id") or "").strip()
                before = len(_MEDIA_CHANNELS)
                _MEDIA_CHANNELS[:] = [c for c in _MEDIA_CHANNELS if c["channel_id"] != cid]
                if len(_MEDIA_CHANNELS) == before:
                    return refuse(404, "No trusted channel with that id.")
            else:
                pil = body.get("pillar")
                if pil not in PILLAR_ORDER:
                    return refuse(422, "Valid pillar required.")
                cid = str(body.get("channel_id") or f"UC{'x' * 22}").strip()
                inp = str(body.get("input") or cid).strip()
                _MEDIA_CHANNELS[:] = [c for c in _MEDIA_CHANNELS if c["channel_id"] != cid]
                _MEDIA_CHANNELS.append({
                    "channel_id": cid, "handle": inp if inp.startswith("@") else "",
                    "title": str(body.get("title") or inp), "pillar": pil, "note": "",
                })
            out = [dict(c) for c in _MEDIA_CHANNELS]
        return self._send(200, self.envelope("media", out, count=len(out)))

    def _debrief_break(self, raw):
        """`POST /debrief/ask/break` (contract §3, W-56) in memory: 404 for an ask no debrief served, 409 for one that
        repeats nothing, 422 for a bad body; the §2 envelope for each. Only `debrief-carried` has links."""
        def refuse(status, detail):
            return self._send(status, self.envelope("debrief_ask", [], error={"status": status, "detail": detail}))
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return refuse(422, "request validation failed")
        ask_id = body.get("ask_id") if isinstance(body, dict) else None
        if not isinstance(ask_id, str) or not 1 <= len(ask_id) <= 64:
            return refuse(422, "request validation failed")
        if self.server.profile != "debrief-carried":
            return refuse(404, "no such ask")
        status, result = apply_break(ask_id)
        if status == 404:
            return refuse(404, "no such ask")
        if status == 409:
            return refuse(409, "this ask repeats nothing, so there is no link to break")
        return self._send(200, self.envelope("debrief_ask", result.pop("results"), **result))

    def _debrief_audio(self, qs, state, with_notes):
        """`GET /debrief/audio` (contract §3, W-48): the synthetic ogg for a debrief the fixture says has
        audio, with Range; the §2 404 for everything else, the §2 422 for a bad request."""
        day = qs.get("date", [None])[0]
        kind, slot = qs.get("kind", [None])[0], qs.get("slot", [None])[0]
        try:
            datetime.strptime(day or "", "%Y-%m-%d")
            ok = kind in ("morning", "catchup") and slot in (None, "morning", "afternoon", "evening") and not (
                (kind == "morning" and slot not in (None, "morning")) or (kind == "catchup" and slot == "morning"))
        except ValueError:
            ok = False
        if not ok:
            return self._send(422, with_notes(self.envelope(
                "debrief", [], error={"status": 422, "detail": "request validation failed"})))
        found = [] if state == "none" else debrief_lookup(day, kind, slot, state)
        if not found or not found[0].get("has_audio"):
            return self._send(404, with_notes(self.envelope(
                "debrief", [], error={"status": 404, "detail": "no audio for that debrief"})))
        data = fixture_ogg()
        rng = parse_range(self.headers.get("Range"), len(data))
        if rng is False:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(data)}")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            return self._end_headers(b"")
        status, body = (200, data) if rng is None else (206, data[rng[0]:rng[1] + 1])
        self.send_response(status)
        self.send_header("Content-Type", "audio/ogg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        if rng is not None:
            self.send_header("Content-Range", f"bytes {rng[0]}-{rng[1]}/{len(data)}")
        self.send_header("Cache-Control", "no-store")
        return self._end_headers(body)

    def route_get(self, path, qs):
        prof = self.server.profile
        if path == "/health":
            if prof == "future-event":
                return self._send(200, HEALTH_FUTURE)
            return self._send(200, {
                "ok": True,
                "db": {"event": len(INBOX), "conflict": 4, "person": 4,
                       "fixture": True},
                "newest_event_utc": ago(minutes=12),
                "staleness_seconds": 720,
                "read_model": read_model_block(BUILD_AGE_STALE_S if prof == "stale-build"
                                               else BUILD_AGE_FRESH_S),
            })

        if path == "/inbox":
            rows = [] if prof in ("empty", "notgen") else visible_inbox(prof)
            limit = int(qs.get("limit", ["50"])[0])
            before = qs.get("before", [None])[0]
            section = qs.get("section", ["all"])[0]
            pillar = qs.get("pillar", [None])[0]
            if section not in ("all", "top", "fold"):
                return self._send(422, {"detail": "section must be all, top or fold"})
            if pillar is not None and pillar not in PILLAR_FILTER_VALUES:
                return self._send(422, {"detail": "pillar must be a valid pillar slug or unclassified"})
            section_counts = {}
            if section != "all":
                if section == "top" and before is not None:
                    return self._send(400, {"detail": "section=top is one bounded set and has no cursor"})
                top_rows, fold_rows = split_needs_you(rows, inbox_pool(prof) if rows else None)
                rows = top_rows if section == "top" else fold_rows
                section_counts = {"top_total": len(top_rows), "fold_total": len(fold_rows)}
            by_pillar = _tally_pillars(r.get("pillar") for r in rows)
            if pillar == "unclassified":
                rows = [r for r in rows if r.get("pillar") is None]
            elif pillar is not None:
                rows = [r for r in rows if r.get("pillar") == pillar]
            if before is not None:
                # `before` carries the opaque `cursor` of the last item seen, not a bare id —
                # matching api/main.py. The fixture used to hand back `next_before`, a field
                # the real API never emits; the client obeyed it, and "Load older" was dead
                # in production while green in the suite.
                key = str(before).rsplit(":", 1)[-1]
                seen = False
                kept = []
                for r in rows:
                    if seen:
                        kept.append(r)
                    elif str(r["id"]) == key:
                        seen = True
                rows = kept
            page = rows[:limit]
            has_more = len(rows) > len(page)
            cursor = f"inbox:{page[-1]['id']}" if has_more and page else None
            extra = {
                "section": section,
                "pillar": pillar,
                "counts": {**section_counts, "by_pillar": by_pillar},
            }
            return self._send(200, self.envelope(
                "inbox", page, cursor=cursor, has_more=has_more, limit=limit, **extra))

        if path == "/timeline":
            if prof == "future-event":
                groups = TIMELINE_GROUPS_FUTURE
            elif prof == "placeholder":
                groups = TIMELINE_GROUPS_PLACEHOLDER
            else:
                groups = [] if prof in ("empty", "notgen") else TIMELINE_GROUPS
            # Query parameters stay `from`/`to` (inputs carry an explicit offset); the
            # ECHOED window is a response field and so carries `_utc` (§4 rule 9 renamed
            # these after G's wire guard found /timeline's suffixless from/to).
            frm = qs.get("from", [None])[0]
            to = qs.get("to", [None])[0]
            return self._send(200, self.envelope(
                "timeline", groups, window={"from_utc": frm, "to_utc": to,
                                            "default": "last 3 days"}))

        if path.startswith("/event/"):
            raw = path[len("/event/"):]
            try:
                event_id = int(raw)
            except ValueError:
                return self._send(400, {"detail": "event id must be an integer"})
            try:
                row = find_event(event_id)
            except KeyError:
                return self._send(404, {"detail": "no such event"})
            if prof in ("empty", "notgen"):
                return self._send(200, self.envelope("event", []))
            return self._send(200, self.envelope("event", [row]))

        if path == "/infra":
            if prof in ("empty", "notgen"):
                return self._send(200, self.envelope("infra", []))
            rows = [dict(r, scope="source")
                    for r in (infra_future() if prof == "future-event" else INFRA)]
            if prof == "scoped":
                # A collector whose parent feed did not come back. The UI must list it
                # under a standing notice rather than silently drop it.
                rows.append({
                    "name": "orphan:macrodroid", "scope": "collector",
                    "display_name": "MacroDroid bridge", "status": "partial",
                    "cadence": "on-demand", "last_successful_run": ago(hours=3),
                    "note": "Parent feed did not return. Kept visible rather than dropped.",
                    "health": {"visibility": "partial", "rows_visible": 40,
                               "window_start": ago(days=3), "window_end": ago(hours=3),
                               "staleness_seconds": 10800},
                    "children": [],
                })
            # A run recorded by THIS system: not an upstream collector. The API marks it
            # `is_upstream_collector: false`; the UI must show it as our own work and never
            # as a feed. Served on every profile so the client's handling is always exercised,
            # and in one of the contract's three states per profile — see `own_work_for`.
            return self._send(200, self.envelope(
                "infra", rows, own_work=own_work_for(prof)))

        if path == "/weather":
            # `empty`/`notgen` model a collector that has never run: an explicit
            # `not_reported`, never an empty 200. `weather-stale` models a real snapshot
            # older than the 3 h window, so the client's stale caption is exercised.
            if prof in ("empty", "notgen"):
                body = self.envelope(
                    "weather", [], status="not_reported",
                    reason="no snapshot file at readmodel/weather.db",
                    stale_after_seconds=10800,
                    fetched_age_seconds=None, observation_age_seconds=None,
                    windows_note="occurred_at_utc and fetched_at_utc are different clocks.",
                )
                body["data_notes"] = [NOTE_WEATHER_DEAD]
                return self._send(200, body)
            stale = prof == "weather-stale"
            fetched_ago = 4 * 3600 if stale else 120
            observed_ago = fetched_ago + 120
            row = {
                "occurred_at_utc": ago(seconds=observed_ago),
                "time_basis": "utc",
                "tz_offset_minutes": 0,
                "temperature_c": 4.1,
                "weather_code": 61,
                "summary": "light rain",
                "is_day": True,
                "source": "open-meteo",
                "fetched_at_utc": ago(seconds=fetched_ago),
            }
            body = self.envelope(
                "weather", [row],
                status="partial" if stale else "ok",
                reason=("the snapshot is older than 3 h" if stale
                        else "the snapshot is inside the freshness window"),
                stale_after_seconds=10800,
                fetched_age_seconds=fetched_ago,
                observation_age_seconds=observed_ago,
                windows_note="occurred_at_utc is the observation; fetched_at_utc is when we asked.",
            )
            if stale:
                body["data_notes"] = [NOTE_WEATHER_STALE]
            return self._send(200, body)

        if path == "/brief/latest":
            if prof == "legacybody":
                # A stored body from an OLDER build: it still carries the machine token and
                # the [event:N]/[conflict:N] traceability tags the generator has since
                # stripped. Both are machine vocabulary in an artifact meant to be read, so
                # the client must render neither. A row like this is a realistic state.
                legacy = (
                    "## Waiting on me\n"
                    "We noticed that commitment #1156 has no closure recorded [conflict:746].\n"
                    "CAVEAT: sms-sync (sms) is only partially covered: RCS never arrives.\n"
                    "\n## Today\n"
                    "An SMS was received at 2026-11-03 17:47 [event:45355].\n"
                    "\n## Household\n"
                    "NOTHING_NEEDS_YOU_TODAY\n"
                    "\n## Infra\n"
                    "A notification arrived [event:47718] [conflict:749].\n"
                )
                return self._send(200, self.envelope("brief", [{
                    "id": 9, "brief_date": "2026-11-02", "status": "published",
                    "headline": "Legacy body with machine vocabulary",
                    "body": legacy,
                    "word_count": len(legacy.split()),
                    "window_start_utc": None, "window_end_utc": ago(days=2),
                    "event_ids": [45355, 47718], "conflict_ids": [746, 749],
                }], status="published"))
            if prof == "leakbrief":
                # The live hazard, reproduced: a FAILED row whose brief_date is LATER than
                # the published one. A client that picks "the newest brief" by date picks
                # the rejected one — this is the payload that catches that shortcut.
                return self._send(200, self.envelope("brief", [
                    {"id": 4, "brief_date": "2026-11-05", "status": "failed",
                     "headline": "REJECTED BRIEF BODY — this must never render",
                     "body": "REJECTED: verification failed on this brief.",
                     "word_count": 383, "window_start_utc": None,
                     "window_end_utc": ago(hours=2),
                     "event_ids": [45355], "conflict_ids": [746]},
                    {"id": 5, "brief_date": "2026-11-03", "status": "published",
                     "headline": "The published one, which is a day OLDER",
                     "body": "This is the brief that should render.",
                     "word_count": 349, "window_start_utc": None,
                     "window_end_utc": ago(days=1),
                     "event_ids": [45355], "conflict_ids": [749]},
                ], status="published"))
            if prof == "stale-brief":
                stale = _stale_brief()
                return self._send(200, self.envelope("brief", stale["results"],
                                                     **{k: v for k, v in stale.items()
                                                        if k != "results"}))
            if prof == "live-audio":
                # W-44: the brief HAS audio, so the floating player renders. Every other profile has
                # `audio_path: null` (the live wire, until W-10/W-11), and there the bar must not exist.
                audio = {**BRIEF_PUBLISHED, "audio_path": "audio/brief-2026-11-03.mp3", "audio_seconds": 214}
                audio["results"] = [{**BRIEF_PUBLISHED["results"][0],
                                     "audio_path": "audio/brief-2026-11-03.mp3", "audio_seconds": 214}]
                return self._send(200, self.envelope("brief", audio["results"],
                                                     **{k: v for k, v in audio.items() if k != "results"}))
            if prof == "live-brief":
                return self._send(200, self.envelope("brief", BRIEF_PUBLISHED["results"],
                                                     **{k: v for k, v in BRIEF_PUBLISHED.items()
                                                        if k != "results"}))
            if prof == "blank":
                # The failure mode: HTTP 200, no status, no results. The UI must complain.
                return self._send(200, {"generated_at": iso(NOW)})
            return self._send(200, self.envelope("brief", BRIEF_NOT_GENERATED["results"],
                                                 **{k: v for k, v in BRIEF_NOT_GENERATED.items()
                                                    if k != "results"}))

        if path == "/calendar":
            days_raw = qs.get("days", ["3"])[0]
            try:
                days = max(1, min(14, int(days_raw)))
            except ValueError:
                return self._send(422, self.envelope(
                    "calendar", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = calendar_body(prof, days)
            results = body_parts.pop("results")
            env = self.envelope("calendar", results, **body_parts)
            if prof in ("empty", "notgen"):
                env["data_notes"] = [NOTE_CALENDAR_DEAD]
            return self._send(200, env)

        if path == "/meals":
            body_parts = meals_body(prof)
            results = body_parts.pop("results")
            env = self.envelope("meals", results, **body_parts)
            if prof in ("empty", "notgen"):
                env["data_notes"] = [NOTE_MEALS_DEAD]
            return self._send(200, env)

        if path == "/media":
            pillar = qs.get("pillar", [None])[0]
            duration = qs.get("duration", [None])[0]
            kind = qs.get("kind", [None])[0]
            bedtime_raw = (qs.get("bedtime", ["false"])[0] or "false").lower()
            if pillar is not None and pillar not in PILLAR_FILTER_VALUES:
                return self._send(422, self.envelope("media", [], error={"status": 422, "detail": "request validation failed"}))
            if duration is not None and duration not in ("quick", "standard", "deep"):
                return self._send(422, self.envelope("media", [], error={"status": 422, "detail": "request validation failed"}))
            if kind is not None and kind not in ("youtube", "podcast"):
                return self._send(422, self.envelope("media", [], error={"status": 422, "detail": "request validation failed"}))
            bedtime = bedtime_raw in ("1", "true", "yes")
            body_parts = media_body(prof, pillar=pillar, duration=duration, kind=kind, bedtime=bedtime)
            results = body_parts.pop("results")
            env = self.envelope("media", results, **body_parts)
            if prof in ("empty", "notgen"):
                env["data_notes"] = [NOTE_MEDIA_DEAD]
            return self._send(200, env)

        if path == "/media/channels":
            with _MEDIA_LOCK:
                ch = [dict(c) for c in _MEDIA_CHANNELS]
            return self._send(200, self.envelope("media", ch, count=len(ch)))

        if path.startswith("/media/") and path.endswith("/stream"):
            vid = path[len("/media/"):-len("/stream")]
            kind = qs.get("kind", ["video"])[0]
            if kind not in ("video", "audio"):
                return self._send(422, self.envelope("media", [], error={"status": 422, "detail": "invalid kind"}))
            with _MEDIA_LOCK:
                dl = _MEDIA_DOWNLOADS.get(vid) or {}
                item = next((r for r in (_MEDIA_INBOX + MEDIA_ITEMS) if r["video_id"] == vid), None)
                ready = bool(dl.get(kind)) or bool(item and item.get("ad_free_video_ready" if kind == "video" else "ad_free_audio_ready"))
            if not ready:
                return self._send(404, self.envelope("media", [], error={"status": 404, "detail": "no local ad-free stream for that video"}))
            data = fixture_media_bytes(kind)
            rng = parse_range(self.headers.get("Range"), len(data))
            if rng is False:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                return self._end_headers(b"")
            status, body = (200, data) if rng is None else (206, data[rng[0]:rng[1] + 1])
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4" if kind == "video" else "audio/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            if rng is not None:
                self.send_header("Content-Range", f"bytes {rng[0]}-{rng[1]}/{len(data)}")
            self.send_header("Cache-Control", "no-store")
            return self._end_headers(body)

        if path == "/mail":
            lim_raw = qs.get("limit", ["6"])[0]
            try:
                lim = max(1, min(20, int(lim_raw)))
            except ValueError:
                return self._send(422, self.envelope(
                    "mail", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = mail_body(prof, lim)
            results = body_parts.pop("results")
            env = self.envelope("mail", results, **body_parts)
            if prof in ("empty", "notgen"):
                env["data_notes"] = [NOTE_EMAIL_DEAD]
            return self._send(200, env)

        if path == "/ledger":
            kind = qs.get("kind", ["open"])[0]
            lim_raw = qs.get("limit", ["40"])[0]
            pillar = qs.get("pillar", [None])[0]
            if kind not in ("open", "entries", "all"):
                return self._send(422, self.envelope("ledger", [], error={"status": 422, "detail": "request validation failed"}))
            if pillar is not None and pillar not in PILLAR_FILTER_VALUES:
                return self._send(422, self.envelope("ledger", [], error={"status": 422, "detail": "request validation failed"}))
            try:
                lim = max(1, min(100, int(lim_raw)))
            except ValueError:
                return self._send(422, self.envelope("ledger", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = ledger_body(prof, kind, lim, pillar)
            results = body_parts.pop("results")
            return self._send(200, self.envelope("ledger", results, **body_parts))

        if path == "/feedback/list":
            lim_raw = qs.get("limit", ["20"])[0]
            try:
                lim = max(1, min(50, int(lim_raw)))
            except ValueError:
                return self._send(422, self.envelope("proposals", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = feedback_list_body(lim)
            results = body_parts.pop("results")
            return self._send(200, self.envelope("proposals", results, **body_parts))

        if path == "/prep/list":
            lim_raw = qs.get("limit", ["20"])[0]
            try:
                lim = max(1, min(50, int(lim_raw)))
            except ValueError:
                return self._send(422, self.envelope("timeline", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = prep_list_body(lim)
            results = body_parts.pop("results")
            return self._send(200, self.envelope("timeline", results, **body_parts))

        if path.startswith("/prep/") and path.endswith("/audio"):
            jid = path[len("/prep/"):-len("/audio")]
            full = _PREP_STORE.get(jid)
            if not full or not full.get("has_audio"):
                return self._send(404, self.envelope("timeline", [], error={"status": 404, "detail": "no audio for that prep brief"}))
            wav = base64.b64decode(_fixture_wav_b64())
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(wav)
            return

        if path.startswith("/prep/"):
            jid = path[len("/prep/"):]
            status, body_parts = prep_detail_body(jid)
            results = body_parts.pop("results", [])
            return self._send(status, self.envelope("timeline", results, **body_parts))

        if path == "/proposals":
            body_parts = proposals_body(prof)
            results = body_parts.pop("results")
            return self._send(200, self.envelope("proposals", results, **body_parts))

        if path == "/search":
            q = (qs.get("q", [""])[0] or "").strip()
            src = qs.get("source", ["all"])[0]
            lim_raw = qs.get("limit", ["25"])[0]
            if len(q) < 2 or src not in ("all", "debrief", "email", "calendar", "ledger", "sms", "notification"):
                return self._send(422, self.envelope(
                    "search", [], error={"status": 422, "detail": "request validation failed"}))
            try:
                lim = max(1, min(50, int(lim_raw)))
            except ValueError:
                return self._send(422, self.envelope(
                    "search", [], error={"status": 422, "detail": "request validation failed"}))
            body_parts = search_body(prof, q, src, lim)
            results = body_parts.pop("results")
            return self._send(200, self.envelope("search", results, **body_parts))

        if path in ("/debrief/latest", "/debrief", "/debrief/list", "/debrief/audio"):
            # `empty`/`notgen` model a read model with no debriefs imported (`not_reported`, a dead
            # note); every other profile has today's catch-up AND morning report, plus yesterday's.
            state = {"empty": "none", "notgen": "none", "debrief-morning": "morning_only",
                     "debrief-missing": "missing", "debrief-audio": "both_audio",
                     "debrief-asks": "asks", "debrief-asks-audio": "asks_audio",
                     "debrief-carried": "carried"}.get(prof, "both")
            note = NOTE_DEBRIEFS_DEAD if state == "none" else NOTE_DEBRIEFS_OK

            def with_notes(env):
                if prof != "blank":
                    env["data_notes"] = [note] + [n for n in env.get("data_notes", [])
                                                  if n.get("connection") == "readmodel"]
                return env

            if path == "/debrief/audio":
                return self._debrief_audio(qs, state, with_notes)
            if path == "/debrief/list":
                lim_raw = qs.get("limit", ["30"])[0]
                try:
                    lim = max(1, min(90, int(lim_raw)))
                except ValueError:
                    return self._send(422, with_notes(self.envelope(
                        "debrief", [], error={"status": 422, "detail": "request validation failed"})))
                body = debrief_list_body(state, lim)
                results = body.pop("results")
                return self._send(200, with_notes(self.envelope("debrief", results, **body)))
            if path == "/debrief/latest":
                body = debrief_latest_body(state)
                results = body.pop("results")
                return self._send(200, with_notes(self.envelope("debrief", results, **body)))
            day = qs.get("date", [None])[0]
            kind, slot = qs.get("kind", [None])[0], qs.get("slot", [None])[0]
            try:
                datetime.strptime(day or "", "%Y-%m-%d")
            except ValueError:
                return self._send(422, with_notes(self.envelope(
                    "debrief", [], error={"status": 422, "detail": "request validation failed"})))
            found = [] if state == "none" else debrief_lookup(day, kind, slot, state)
            return self._send(200, with_notes(self.envelope(
                "debrief", found, date=day, kind=kind, slot=slot, today=DEBRIEF_TODAY.isoformat(),
                window_days=30, status="ok" if found else "not_found",
                reason=(f"{len(found)} debrief(s) for {day}" if found else
                        f"no debrief is recorded for {day}"))))

        if path == "/crossref":
            raw = qs.get("event_id", [None])[0]
            if raw is None:
                # No event_id: list the calendar events the view knows about, so the UI has
                # something to ask about. (The contract only documents the keyed form.)
                rows = [] if prof in ("empty", "notgen") else [
                    {"calendar_event_id": k, "meeting_title": v["meeting_title"],
                     "meeting_start_at_utc": v["meeting_start_at_utc"], "n": len(v["results"])}
                    for k, v in CROSSREF.items()]
                return self._send(200, self.envelope("crossref", rows))
            try:
                key = int(raw)
            except ValueError:
                return self._send(400, {"detail": "event_id must be an integer"})
            item = CROSSREF.get(key)
            if prof == "apishape" and item is not None:
                # What api/main.py actually emits: the shared person flattened into a
                # nested object with `resolved`, plus `render_as` and `view_match_basis`.
                # Kept here so the client's tolerance for both shapes is exercised rather
                # than assumed.
                item = dict(item)
                item["results"] = [{
                    **{k: v for k, v in r.items() if k != "shared_person_name"},
                    "shared_person": {
                        "person_id": r.get("shared_person_id"),
                        # `_xref_item` already nests the person, so read the name from
                        # there; the flat `shared_person_name` is the older view shape.
                        "name": (r.get("shared_person") or {}).get("name")
                                or r.get("shared_person_name"),
                        "role": "adult" if r.get("match_basis") == "person_time_window" else "unknown",
                        "resolved": r.get("match_basis") == "person_time_window",
                    },
                    "view_match_basis": "person_time_window",
                    "render_as": "connection" if r.get("match_basis") == "person_time_window"
                                 else "possibly_related",
                } for r in item["results"]]
            if item is None:
                return self._send(200, self.envelope("crossref", [],
                                                     calendar_event_id=key,
                                                     meeting=None,
                                                     experimental=True))
            return self._send(200, self.envelope(
                "crossref", item["results"],
                calendar_event_id=key,
                meeting={"title": item["meeting_title"],
                         "start_at_utc": item["meeting_start_at_utc"],
                         "end_at_utc": item["meeting_end_at_utc"]},
                experimental=True))

        return self._send(404, {"detail": "no such route"})


class Route:
    """Just the set of paths this server owns, for the static-file fallback check."""

    paths = ("/health", "/inbox", "/timeline", "/infra", "/brief", "/crossref", "/dismiss",
             "/weather", "/meals", "/media", "/calendar", "/mail", "/search", "/event/", "/debrief", "/proposals", "/proposal", "/ledger", "/prep", "/telemetry", "/feedback")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8411)
    ap.add_argument("--profile", default="live", choices=PROFILES)
    ap.add_argument("--profiles", action="store_true", help="list profiles and exit")
    ap.add_argument("--proxy", default=None, metavar="ORIGIN",
                    help="relay contract routes to a real API at ORIGIN (e.g. "
                         "http://127.0.0.1:8410); bodies are not rewritten")
    args = ap.parse_args(argv)

    if args.profiles:
        print("profiles:")
        for p in PROFILES:
            print("  %-11s %s" % (p, PROFILE_DOC[p]))
        return 0

    os.chdir(HERE)
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.profile = args.profile
    httpd.proxy_origin = args.proxy
    url = "http://%s:%d/" % (args.host, args.port)
    print("lifeos fixture  profile=%s" % args.profile)
    print("  app    %s" % url)
    print("  api    %s/inbox" % url)
    print("  ctrl-c to stop; nothing is persisted")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        httpd.server_close()
    return 0


PROFILE_DOC = {
    "live": "full honest case — partial/dead notes, a none-visibility collector, mixed crossrefs",
    "live-brief": "as live, but /brief/latest returns a published brief",
    "live-audio": "as live-brief, but the brief has audio, so the floating player bar renders (W-44)",
    "stale-brief": "as live-brief, but the newest published brief is 8 local days old (W-6)",
    "leakbrief": "PLANT: a failed brief served as if published, to test the rejection guard",
    "legacybody": "PLANT: a stored body still carrying the sentiment token and [event:N] tags",
    "noisy": "as live, plus three identical alarm rows — the plant for feed-noise grouping",
  "empty": "every route 200 with results: [] plus real data_notes; brief not_generated",
    "notgen": "as empty (brief is not_generated with topics — the first-run state)",
    "weather-stale": "as live, but /weather is a real snapshot older than the 3 h window",
    "future-event": "the live 2026-11-12 shape: newest event and a window end in the future, "
                    "so staleness_seconds is NEGATIVE; one tile omits it; calendar/ledger "
                    "threads carry the importer's fixed one-liner and one thread carries none",
    "blank": "envelope only: NO data_notes and no brief status. The failure mode; UI must complain",
    "error": "500 on every data route",
    "scoped": "as live, with scope on /infra rows and one orphan collector to keep visible",
    "apishape": "as live, but /crossref uses the nested shared_person + render_as shape api/main.py emits",
    "debrief-asks-audio": "as debrief-asks, and the catch-up is also voiced: asks + section audio + sentence bullets in one reading view (W-52 + W-53)",
    "debrief-asks": "as live, but today's catch-up asks five things (one answered) and POST /debrief/ask works (W-53)",
    "debrief-carried": "as debrief-asks, and each ask repeats an earlier one: a twin done, not_yet, wrong, unanswered, and one the reader "
                       "answered himself; POST /debrief/ask/break works (W-56)",
    "proposals": "as live, plus two weekly agent-improvement proposals (resend + correction with quote) and POST /proposal in memory (W-63/W-90)",
    "proposals-apply": "as live, with Applied (Tier-1 setting), Waiting (Tier-1 undo window), and Tier-2 queued_kaneo (PRJ-42) proposals (W-90/W-91)",
    "proposals-empty": "as live, with a zero-proposal week ('9 slow answers, nothing that fits') and friction counts (W-63)",
    "placeholder": "PLANT: two /timeline previews are the importer's `source/kind` coordinate, "
                   "the W-26 defect; the guard must refuse them",
}


if __name__ == "__main__":
    sys.exit(main())
