#!/usr/bin/env python3
"""Tests for readmodel/debrief_context.py (W-79, `debrief-context-bridge`).

Synthetic ALICE / BOB / CAROL fixtures only — zero personal data, zero network, zero LLM.
Every load-bearing guard has a Rule 10 plant that breaks production logic on a copy of the module
and proves the test suite catches it.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import debrief_context as dc  # noqa: E402

NOW = datetime(2026, 11, 23, 20, 0, 0, tzinfo=timezone.utc)   # 2026-11-23 14:00 CST
SENTINEL_BODY = "SENTINEL-PRIVATE-MESSAGE-BODY-98765"
SENTINEL_SUBJ = "SENTINEL-PRIVATE-EMAIL-SUBJECT-54321"
SENTINEL_LEDGER = "SENTINEL-PRIVATE-LEDGER-ITEM-11111"
SENTINEL_MEAL = "SENTINEL-MEAL-NOTE-77777"
SENTINEL_MSG_NOTIF = "SENTINEL-MSG-NOTIF-44444"


def synthetic_meals_payload(_start=None) -> dict:
    return {
        "start": "2026-11-23",
        "end": "2026-11-29",
        "title": "Nov 23 to 29",
        "today": "2026-11-23",
        "this_week": "2026-11-23",
        "planned": 3,
        "days": [
            {
                "date": "2026-11-23", "weekday": "Mon", "weekday_long": "Monday", "day": 23,
                "is_today": True, "is_past": False, "events": [],
                "load": {"level": "tight", "label": "Tight evening"},
                "meal": {"id": 1, "name": "Tacos", "sides": "rice, black beans",
                         "full": "Tacos with rice, black beans", "kind": "cook",
                         "effort": "easy", "minutes": 25},
                "text": "", "note": f"Use lime {SENTINEL_MEAL}", "source": "picked", "why": "", "warn": None,
            },
            {
                "date": "2026-11-24", "weekday": "Tue", "weekday_long": "Tuesday", "day": 24,
                "is_today": False, "is_past": False, "events": [],
                "load": {"level": "packed", "label": "Packed evening"},
                "meal": {"id": 2, "name": "Grilled cheese", "sides": "tomato soup",
                         "full": "Grilled cheese with tomato soup", "kind": "cook",
                         "effort": "easy", "minutes": 15},
                "text": "", "note": "", "source": "picked", "why": "", "warn": None,
            },
            {
                "date": "2026-11-25", "weekday": "Wed", "weekday_long": "Wednesday", "day": 25,
                "is_today": False, "is_past": False, "events": [],
                "load": {"level": "open", "label": "Open evening"},
                "meal": None, "text": "", "note": "", "source": "", "why": "", "warn": None,
            },
            {
                "date": "2026-11-26", "weekday": "Thu", "weekday_long": "Thursday", "day": 26,
                "is_today": False, "is_past": False, "events": [],
                "load": {"level": "open", "label": "Open evening"},
                "meal": None, "text": "Potluck dinner", "note": "", "source": "picked", "why": "", "warn": None,
            },
        ],
    }


def planted(old: str, new: str):
    """Load a copy of debrief_context.py with one exact replacement (Rule 10)."""
    src = (HERE / "debrief_context.py").read_text(encoding="utf-8")
    assert old in src, f"plant target not found: {old!r}"
    assert src.count(old) == 1, f"plant target not unique: {old!r}"
    mutated = src.replace(old, new, 1)
    spec = importlib.util.spec_from_loader("dc_planted", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(HERE / "debrief_context.py")
    exec(compile(mutated, "debrief_context_planted.py", "exec"), mod.__dict__)
    return mod


def build_synthetic_fixture(root: Path, *, notif_fresh: bool = False) -> dict[str, Path]:
    db = root / "lifeos.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE person (id INTEGER PRIMARY KEY, display_name TEXT);
        CREATE TABLE source_health (
            id INTEGER PRIMARY KEY, source TEXT, visibility TEXT, caveat TEXT,
            last_row_at TEXT, checked_at TEXT, staleness_seconds INTEGER
        );
        CREATE TABLE event (
            id INTEGER PRIMARY KEY, source TEXT, source_store TEXT, actor_id INTEGER,
            occurred_at_utc TEXT, window_start_at TEXT, window_end_at TEXT, all_day INTEGER,
            channel TEXT, direction TEXT, thread_key TEXT, title TEXT, summary TEXT,
            body TEXT, attachments TEXT, raw TEXT, tier TEXT, ignored_at TEXT
        );
        """
    )
    con.execute("INSERT INTO meta VALUES ('built_at', '2026-11-23T19:52:00Z'), ('schema_sha256', 'abc123')")
    con.executemany("INSERT INTO person VALUES (?, ?)", [(1, "ALICE"), (2, "BOB"), (3, "CAROL")])
    con.executemany(
        "INSERT INTO source_health VALUES (?,?,?,?,?,?,?)",
        [
            (1, "calendar", "partial", "Rolling window --back 2 --fwd 14", "2026-11-26T20:00:00Z", "2026-11-23T19:52:00Z", 0),
            (2, "email", "partial", "Gmail 2d cache", "2026-11-23T19:30:00Z", "2026-11-23T19:50:00Z", 600),
        ],
    )

    # Calendar: two overlapping timed events today (15:00-16:00 CST = 21:00-22:00Z and 15:30-16:30 CST = 21:30-22:30Z)
    # + one all-day event tomorrow + one event outside 3-day window
    con.executemany(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (10, "calendar", "events", 1, "2026-11-23T21:00:00Z", "2026-11-23T21:00:00Z", "2026-11-23T22:00:00Z",
             0, "calendar", None, None, "Dentist appointment", "Dentist", None, None,
             json.dumps({"meta": {"calendar": "primary"}}), None, None),
            (11, "calendar", "events", 2, "2026-11-23T21:30:00Z", "2026-11-23T21:30:00Z", "2026-11-23T22:30:00Z",
             0, "calendar", None, None, "School pickup handoff", "Pickup", None, None,
             json.dumps({"meta": {"calendar": "family"}}), None, None),
            (12, "calendar", "events", None, "2026-11-24T06:00:00Z", "2026-11-24", "2026-11-25",
             1, "calendar", None, None, "Field trip day", "Field trip", None, None,
             json.dumps({"meta": {"calendar": "family"}}), None, None),
            (13, "calendar", "events", None, "2026-12-05T21:00:00Z", "2026-12-05T21:00:00Z", "2026-12-05T22:00:00Z",
             0, "calendar", None, None, "Far future event", "Far", None, None, "{}", None, None),
        ],
    )

    # SMS:
    # - 101 & 102: konnectd duplicate of ALICE inbound message in thread t1 (awaiting reply)
    # - 103: duplicate twin in source_store='events' (must NEVER be read/counted!)
    # - 104 & 105: BOB inbound followed by outbound reply in thread t2 (NOT awaiting reply)
    # - 106: photo-only inbound in thread t3 (empty body + attachment_count=1)
    # - 107: OTP spam inbound in thread t4 (filtered)
    # - 108: reaction inbound in thread t5 (filtered)
    # - 109: automated financial notice in thread t6 (automated_notices)
    con.executemany(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (101, "sms", "sms", 1, "2026-11-23T18:30:00Z", None, None, 0, "1:1", "inbound", "sms:t1",
             None, None, f"Can you confirm Friday pickup? {SENTINEL_BODY}", None,
             json.dumps({"address": "+15550001111", "attachment_count": 0}), None, None),
            (102, "sms", "sms", 1, "2026-11-23T18:30:05Z", None, None, 0, "1:1", "inbound", "sms:t1",
             None, None, f"Can you confirm Friday pickup? {SENTINEL_BODY}", None,
             json.dumps({"address": "+15550001111", "attachment_count": 0}), None, None),
            (103, "sms", "events", 1, "2026-11-23T18:35:00Z", None, None, 0, "1:1", "inbound", "sms:t_events_only",
             None, None, "Events store twin should be ignored", None,
             json.dumps({"address": "+15550001111"}), None, None),
            (104, "sms", "sms", 2, "2026-11-23T17:00:00Z", None, None, 0, "1:1", "inbound", "sms:t2",
             None, None, "Are we still on for lunch?", None,
             json.dumps({"address": "+15550002222"}), None, None),
            (105, "sms", "sms", None, "2026-11-23T17:10:00Z", None, None, 0, "1:1", "outbound", "sms:t2",
             None, None, "Yes see you at noon", None,
             json.dumps({"address": "+15550002222"}), None, None),
            (106, "sms", "sms", 3, "2026-11-23T19:15:00Z", None, None, 0, "group", "inbound", "sms:t3",
             None, None, "", "photo.jpg",
             json.dumps({"address": "+15550003333", "attachment_count": 1}), None, None),
            (107, "sms", "sms", None, "2026-11-23T19:00:00Z", None, None, 0, "1:1", "inbound", "sms:t4",
             None, None, "Your verification code is 123456", None,
             json.dumps({"address": "88888"}), None, None),
            (108, "sms", "sms", 1, "2026-11-23T19:05:00Z", None, None, 0, "1:1", "inbound", "sms:t5",
             None, None, "Loved an image", None,
             json.dumps({"address": "+15550001111"}), None, None),
            (109, "sms", "sms", None, "2026-11-23T19:10:00Z", None, None, 0, "1:1", "inbound", "sms:t6",
             None, None, "BofA: Payment of $45 posted on your card", None,
             json.dumps({"address": "73373"}), None, None),
        ],
    )

    # Email:
    # - 201: school relay from noreply@school.example (MUST survive into school_newsletters!)
    # - 202: promo junk from noreply@store.example (MUST be filtered!)
    # - 203: actionable personal email from bob@example.com
    con.executemany(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (201, "email", "gmail", None, "2026-11-23T14:00:00Z", None, None, 0, "email", "inbound", "mail:1",
             "Week 12 Classroom Newsletter N205001", "Newsletter", "Permission slip due Friday.", None,
             json.dumps({"from": "School Relay <noreply@school.example>"}), None, None),
            (202, "email", "gmail", None, "2026-11-23T15:00:00Z", None, None, 0, "email", "inbound", "mail:2",
             "Huge holiday sale discount coupon!", "Sale", "Click here to unsubscribe", None,
             json.dumps({"from": "Store <noreply@store.example>"}), None, None),
            (203, "email", "gmail", None, "2026-11-23T16:00:00Z", None, None, 0, "email", "inbound", "mail:3",
             f"Garage door repair estimate {SENTINEL_SUBJ}", "Estimate", "Attached is the updated quote.", None,
             json.dumps({"from": "BOB <bob@example.com>"}), None, None),
        ],
    )

    # Ledger:
    # - recurring active loop (3 dates): garage roof gutter repair
    # - weekly-gated loop (3 dates): HealthPartners sleep study call
    # - recurring loop suppressed by answers_current.json `done` (2 dates): dentist permission form
    # - single-occurrence open item (not recurring, still counts in open_count)
    # - ledger_entry (not open_item, excluded from open_count)
    ledger_rows = [
        (301, "2026-11-01T06:00:00Z", f"Repair garage roof gutter {SENTINEL_LEDGER} (10 days open)", "ledger_open_item"),
        (302, "2026-11-10T06:00:00Z", f"Repair garage roof gutter {SENTINEL_LEDGER} (19 days open)", "ledger_open_item"),
        (303, "2026-11-22T06:00:00Z", f"Repair garage roof gutter {SENTINEL_LEDGER} (31 days open)", "ledger_open_item"),
        (304, "2026-11-02T06:00:00Z", "Call HealthPartners about sleep study follow-up", "ledger_open_item"),
        (305, "2026-11-12T06:00:00Z", "Call HealthPartners about sleep study follow-up", "ledger_open_item"),
        (306, "2026-11-20T06:00:00Z", "Call HealthPartners about sleep study follow-up", "ledger_open_item"),
        (307, "2026-11-14T06:00:00Z", "Send ALICE the signed dentist permission form", "ledger_open_item"),
        (308, "2026-11-19T06:00:00Z", "Send ALICE the signed dentist permission form", "ledger_open_item"),
        (309, "2026-11-23T06:00:00Z", "Buy winter mittens for sledding", "ledger_open_item"),
        (310, "2026-11-23T06:00:00Z", "Family dinner log note", "ledger_entry"),
    ]
    for eid, ts, body, ukind in ledger_rows:
        con.execute(
            "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, "ledger", "events", None, ts, None, None, 0, None, None, None,
             body[:60], body[:60], body, None, json.dumps({"upstream_kind": ukind}), None, None),
        )

    # Notification: stale (5 days old) vs fresh (30 min old)
    notif_ts = "2026-11-23T19:30:00Z" if notif_fresh else "2026-11-18T04:36:21Z"
    con.execute(
        "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (401, "notification", "funnel", None, notif_ts, None, None, 0, None, None, "notif:ring",
         "Front Door Motion", "Motion", "Package delivered at front porch", None,
         json.dumps({"app_name": "Ring", "package": "com.ringapp"}), "now", None),
    )
    if notif_fresh:
        con.executemany(
            "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                # Exact duplicate of SMS 101 within 180s -> must dedupe
                (402, "notification", "funnel", None, "2026-11-23T18:30:10Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE", "personal_comms",
                 f"Can you confirm Friday pickup? {SENTINEL_BODY}", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                # Truncated >=20-char prefix duplicate of SMS 101 within 180s -> must dedupe
                (403, "notification", "funnel", None, "2026-11-23T18:30:12Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE", "personal_comms",
                 "Can you confirm Friday pickup?\u2026", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                # 1:1 RCS/iMessage preview (daytime 'today' tier) -> must surface
                (404, "notification", "funnel", None, "2026-11-23T19:35:00Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE", "personal_comms",
                 f"Bring pack and play today {SENTINEL_MSG_NOTIF}", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                # Group Messages preview -> is_group=True, sender=None
                (405, "notification", "funnel", None, "2026-11-23T19:36:00Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE, CAROL", "personal_comms",
                 "Friday we host dinner at six", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                # GroupMe preview -> app='GroupMe'
                (406, "notification", "funnel", None, "2026-11-23T19:37:00Z", None, None, 0, None, "inbound",
                 "notif:com.groupme.android", "CAROL", "personal_comms",
                 "Car pool leaves at three", None,
                 json.dumps({"app_name": "GroupMe", "package": "com.groupme.android"}), "today", None),
                # Noise: shortcode, OTP, reaction, automated -> all filtered
                (407, "notification", "funnel", None, "2026-11-23T19:38:00Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "73373", "personal_comms",
                 "Your verification code is 482910", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                (408, "notification", "funnel", None, "2026-11-23T19:38:10Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE", "personal_comms",
                 "Your verification code is 991122", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                (409, "notification", "funnel", None, "2026-11-23T19:38:20Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "ALICE", "personal_comms",
                 "Loved an image", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                (410, "notification", "funnel", None, "2026-11-23T19:38:30Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "CAROL", "personal_comms",
                 "Service alert: Reply STOP to opt out", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                # High-tier ('now') Messages row -> stays in message_notifications, NOT in notifications.actionable
                (411, "notification", "funnel", None, "2026-11-23T19:39:00Z", None, None, 0, None, "inbound",
                 "notif:com.google.android.apps.messaging", "BOB", "personal_comms",
                 "Daytime high-tier ping", None,
                 json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "now", None),
            ],
        )
    con.commit()
    con.close()

    weather_db = root / "weather.db"
    wcon = sqlite3.connect(weather_db)
    wcon.executescript(
        """
        CREATE TABLE weather (
            occurred_at_utc TEXT, time_basis TEXT, tz_offset_minutes INTEGER,
            temperature_c REAL, weather_code INTEGER, summary TEXT, is_day INTEGER,
            source TEXT, fetched_at_utc TEXT
        );
        INSERT INTO weather VALUES (
            '2026-11-23T19:45:00Z', 'utc', 0, -1.7, 2, 'partly cloudy', 1,
            'open-meteo', '2026-11-23T19:48:00Z'
        );
        """
    )
    wcon.commit()
    wcon.close()

    answers_json = root / "answers_current.json"
    answers_json.write_text(json.dumps({
        "v": 1,
        "generated_at_utc": "2026-11-23T19:45:00Z",
        "count": 3,
        "answers": [
            {"ask_id": "ask_done_1", "state": "done", "prompt": "Send ALICE the signed dentist permission form",
             "quote": "signed dentist permission form for ALICE", "note": None,
             "answered_date": "2026-11-21", "suppress_until_date": None},
            {"ask_id": "ask_ny_active", "state": "not_yet", "prompt": "Renew library card",
             "quote": "Renew library card this week", "note": "Next weekend",
             "answered_date": "2026-11-22", "suppress_until_date": "2026-11-25"},
            {"ask_id": "ask_ny_expired", "state": "not_yet", "prompt": "Old expired hold",
             "quote": "Old expired hold item", "note": None,
             "answered_date": "2026-11-18", "suppress_until_date": "2026-11-21"},
        ],
    }), encoding="utf-8")

    return {"db": db, "weather": weather_db, "answers": answers_json, "out": root / "debrief_context.json"}


def scenario_problems(mod, *, notif_fresh: bool = False) -> list[str]:
    """Run one complete pass on synthetic fixtures and return every broken promise."""
    bad = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        f = build_synthetic_fixture(root, notif_fresh=notif_fresh)
        logs: list[str] = []
        rc = mod.run(f["db"], f["weather"], f["answers"], f["out"],
                     meals_fetcher=synthetic_meals_payload, now=lambda: NOW, log=logs.append)
        if rc != 0:
            return [f"run returned {rc}: {logs}"]
        if list(root.glob("*.partial")):
            bad.append("leftover .partial file")
        doc = json.loads(f["out"].read_text(encoding="utf-8"))
        st = json.loads((root / mod.STATUS_NAME).read_text(encoding="utf-8"))

        # Weather °C -> °F
        if doc["weather"]["status"] != "ok" or doc["weather"]["temperature_f"] != 28.9:
            bad.append(f"weather unexpected: {doc['weather']}")

        # Meals (W-100): meals.example.com
        meals = doc.get("meals") or {}
        if meals.get("status") != "ok" or meals.get("planned_count") != 3:
            bad.append(f"meals unexpected: {meals}")
        if (meals.get("today") or {}).get("dinner") != "Tacos with rice, black beans":
            bad.append(f"meals today wrong: {meals.get('today')}")
        if (meals.get("tomorrow") or {}).get("dinner") != "Grilled cheese with tomato soup":
            bad.append(f"meals tomorrow wrong: {meals.get('tomorrow')}")
        if meals.get("unpicked_days") != ["2026-11-25"]:
            bad.append(f"meals unpicked_days wrong: {meals.get('unpicked_days')}")
        if st["counts"].get("meals_planned") != 3 or st["counts"].get("meals_today_picked") is not True:
            bad.append(f"meals status counts wrong: {st['counts']}")

        # Calendar: 2 today, 1 upcoming, 1 overlap conflict, far-future excluded
        if len(doc["calendar"]["today"]) != 2:
            bad.append(f"calendar today want 2 got {len(doc['calendar']['today'])}")
        if len(doc["calendar"]["upcoming"]) != 1:
            bad.append(f"calendar upcoming want 1 got {len(doc['calendar']['upcoming'])}")
        if len(doc["calendar"]["conflicts"]) != 1:
            bad.append(f"calendar conflicts want 1 got {len(doc['calendar']['conflicts'])}")

        # SMS: canonical only, deduped (1 dropped), awaiting_reply = [t1], photo_threads = [t3], automated = [t6]
        sms = doc["sms"]
        if sms["deduped_dropped"] != 1:
            bad.append(f"sms deduped_dropped want 1 got {sms['deduped_dropped']}")
        if [x["thread_key"] for x in sms["awaiting_reply"]] != ["sms:t1"]:
            bad.append(f"sms awaiting_reply wrong: {[x['thread_key'] for x in sms['awaiting_reply']]}")
        if [x["thread_key"] for x in sms["photo_threads"]] != ["sms:t3"]:
            bad.append(f"sms photo_threads wrong: {sms['photo_threads']}")
        if len(sms["automated_notices"]) != 1:
            bad.append(f"sms automated_notices want 1 got {len(sms['automated_notices'])}")

        # Email: @school.example relay survives in school_newsletters, store noreply filtered as junk, bob actionable
        em = doc["email"]
        if len(em["school_newsletters"]) != 1 or not em["school_newsletters"][0]["is_school_relay"]:
            bad.append(f"email school_newsletters wrong: {em['school_newsletters']}")
        if len(em["actionable"]) != 1 or em["filtered_junk_count"] != 1:
            bad.append(f"email actionable/junk wrong: act={len(em['actionable'])} junk={em['filtered_junk_count']}")

        # Ledger: 9 open boxes, 1 recurring (gutter), 1 weekly-gated (sleep study), 1 suppressed (dentist form)
        led = doc["ledger"]
        if led["open_count"] != 9:
            bad.append(f"ledger open_count want 9 got {led['open_count']}")
        if len(led["recurring"]) != 1 or "gutter" not in led["recurring"][0]["signature"]:
            bad.append(f"ledger recurring wrong: {led['recurring']}")
        if len(led["gated_weekly"]) != 1 or "sleep study" not in led["gated_weekly"][0]["signature"]:
            bad.append(f"ledger gated_weekly wrong: {led['gated_weekly']}")
        if len(led["suppressed_by_answers"]) != 1 or "dentist" not in led["suppressed_by_answers"][0]["signature"]:
            bad.append(f"ledger suppressed wrong: {led['suppressed_by_answers']}")

        # Answers: active not_yet keeps only unexpired hold (1, not 2)
        if len(doc["answers"]["done"]) != 1 or len(doc["answers"]["not_yet_active"]) != 1:
            bad.append(f"answers buckets wrong: {doc['answers']}")

        # Notifications: stale gated when old; surfaced when fresh
        if notif_fresh:
            if doc["notifications"]["status"] != "ok" or len(doc["notifications"]["actionable"]) != 1:
                bad.append(f"fresh notif wrong (expected only Ring, not Messages): {doc['notifications']}")
            if "notification" in doc["coverage"]["stale_sources"]:
                bad.append("fresh notification flagged stale")
            # W-101: Messages & GroupMe notification previews inside sms.message_notifications
            mn = sms.get("message_notifications") or []
            if len(mn) != 4:
                bad.append(f"message_notifications want 4 got {len(mn)}: {mn}")
            if sms.get("message_notifications_deduped_against_sms") != 2:
                bad.append(f"message_notifications deduped want 2 got {sms.get('message_notifications_deduped_against_sms')}")
            if sms.get("message_notifications_filtered_noise") != 4:
                bad.append(f"message_notifications noise want 4 got {sms.get('message_notifications_filtered_noise')}")
            grp = next((x for x in mn if x.get("thread_label") == "ALICE, CAROL"), None)
            if not grp or grp.get("is_group") is not True or grp.get("sender") is not None:
                bad.append(f"group message_notification wrong: {grp}")
            if not all(x.get("reply_status") == "unknown_inbound_only" and x.get("source_class") == "notification_preview" for x in mn):
                bad.append(f"honesty tags wrong on message_notifications: {mn}")
            if not any(x.get("app") == "GroupMe" for x in mn):
                bad.append(f"GroupMe missing from message_notifications: {mn}")
        else:
            if doc["notifications"]["status"] != "stale" or doc["notifications"]["actionable"] != []:
                bad.append(f"stale notif leaked items: {doc['notifications']}")
            if sms.get("message_notifications") != [] or sms.get("message_notifications_status") != "stale":
                bad.append(f"stale message_notifications leaked items: {sms.get('message_notifications')}")
            if "notification" not in doc["coverage"]["stale_sources"]:
                bad.append("stale notification missing from coverage.stale_sources")

        # Privacy pin: zero sentinel text in logs or status JSON
        leaked_surface = "\n".join(logs) + "\n" + json.dumps(st)
        for s in (SENTINEL_BODY, SENTINEL_SUBJ, SENTINEL_LEDGER, SENTINEL_MEAL, SENTINEL_MSG_NOTIF):
            if s in leaked_surface:
                bad.append(f"privacy leak in log/status: {s}")
    return bad


class DebriefContextTests(unittest.TestCase):
    def test_clean_pass_stale_notifications(self):
        self.assertEqual(scenario_problems(dc, notif_fresh=False), [])

    def test_clean_pass_fresh_notifications(self):
        self.assertEqual(scenario_problems(dc, notif_fresh=True), [])

    def test_missing_read_model_exits_source_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs = []
            rc = dc.run(root / "absent.db", root / "w.db", root / "a.json", root / "out.json",
                        now=lambda: NOW, log=logs.append)
            self.assertEqual(rc, dc.EXIT_SOURCE)
            self.assertFalse((root / "out.json").exists())

    def test_missing_optional_weather_and_answers_degrade_honestly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = build_synthetic_fixture(root)
            f["weather"].unlink()
            f["answers"].unlink()
            rc = dc.run(f["db"], f["weather"], f["answers"], f["out"],
                        meals_url="none", now=lambda: NOW, log=lambda *_: None)
            self.assertEqual(rc, dc.EXIT_OK)
            doc = json.loads(f["out"].read_text(encoding="utf-8"))
            self.assertEqual(doc["weather"]["status"], "missing")
            self.assertEqual(doc["answers"]["status"], "missing")
            self.assertEqual(doc["meals"]["status"], "missing")
            self.assertIn("weather", doc["coverage"]["stale_sources"])
            self.assertIn("answers", doc["coverage"]["stale_sources"])
            self.assertIn("meals", doc["coverage"]["stale_sources"])

    def test_w100_meals_loopback_http_and_non_loopback_refused(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(synthetic_meals_payload()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                f = build_synthetic_fixture(Path(td), notif_fresh=True)
                rc = dc.run(f["db"], f["weather"], f["answers"], f["out"],
                            meals_url=f"http://127.0.0.1:{port}", now=lambda: NOW, log=lambda *_: None)
                self.assertEqual(rc, dc.EXIT_OK)
                doc = json.loads(f["out"].read_text(encoding="utf-8"))
                self.assertEqual(doc["meals"]["status"], "ok")
                self.assertEqual(doc["meals"]["today"]["dinner"], "Tacos with rice, black beans")
                self.assertNotIn("meals", doc["coverage"]["stale_sources"])

                # Non-loopback URL is strictly refused and degrades honestly to unreachable
                rc2 = dc.run(f["db"], f["weather"], f["answers"], f["out"],
                             meals_url="https://meals.example.com", now=lambda: NOW, log=lambda *_: None)
                self.assertEqual(rc2, dc.EXIT_OK)
                doc2 = json.loads(f["out"].read_text(encoding="utf-8"))
                self.assertEqual(doc2["meals"]["status"], "unreachable")
                self.assertIn("meals", doc2["coverage"]["stale_sources"])
        finally:
            srv.shutdown()
            srv.server_close()


class Plants(unittest.TestCase):
    """Rule 10: every load-bearing guard must fail when its logic is sabotaged."""

    def assertRed(self, mod, label: str, *, notif_fresh: bool = False):
        probs = scenario_problems(mod, notif_fresh=notif_fresh)
        self.assertTrue(probs, f"plant survived undetected: {label}")
        return probs

    def test_plant_sms_dedupe_disabled(self):
        m = planted("if dkey in seen_dedupe:", "if False and dkey in seen_dedupe:")
        self.assertTrue(any("deduped_dropped" in p for p in self.assertRed(m, "sms dedupe off")))

    def test_plant_sms_reads_events_store_too(self):
        m = planted("WHERE source = 'sms' AND source_store = 'sms' AND ignored_at IS NULL",
                    "WHERE source = 'sms' AND ignored_at IS NULL")
        self.assertTrue(any("awaiting_reply" in p for p in self.assertRed(m, "sms events twin included")))

    def test_plant_spps_relay_exemption_removed(self):
        m = planted("if not is_school_domain and EMAIL_NOREPLY_RE.search(sender or \"\"):",
                    "if EMAIL_NOREPLY_RE.search(sender or \"\"):")
        # Also bypass subject early-return so noreply hits first
        src = (HERE / "debrief_context.py").read_text(encoding="utf-8")
        old = (
            '    if is_school_subj or (is_school_domain and "newsletter" in (subject or "").lower()):\n'
            '        return "school_newsletter"\n'
            '    if not is_school_domain and EMAIL_NOREPLY_RE.search(sender or ""):\n'
            '        return "junk"'
        )
        new = (
            '    if EMAIL_NOREPLY_RE.search(sender or ""):\n'
            '        return "junk"\n'
            '    if is_school_subj or (is_school_domain and "newsletter" in (subject or "").lower()):\n'
            '        return "school_newsletter"'
        )
        assert old in src
        m2 = planted(old, new)
        self.assertTrue(any("school_newsletters" in p for p in self.assertRed(m2, "spps noreply dropped")))
        _ = m

    def test_plant_calendar_overlap_disabled(self):
        m = planted("if a_start < b_end and b_start < a_end:", "if False:")
        self.assertTrue(any("conflicts" in p for p in self.assertRed(m, "calendar overlap off")))

    def test_plant_ledger_answer_suppression_disabled(self):
        m = planted("hit = matches_answer(rec[\"sample\"], suppress_pool)", "hit = None")
        self.assertTrue(any("suppressed" in p for p in self.assertRed(m, "ledger answer suppression off")))

    def test_plant_ledger_weekly_gate_disabled(self):
        m = planted("elif is_weekly_only_loop(rec[\"sig\"]):", "elif False:")
        self.assertTrue(any("gated_weekly" in p for p in self.assertRed(m, "ledger weekly gate off")))

    def test_plant_stale_notifications_leaked(self):
        m = planted("if stale:\n        cov = {\"status\": \"stale\",",
                    "if False and stale:\n        cov = {\"status\": \"stale\",")
        self.assertTrue(any("stale notif" in p for p in self.assertRed(m, "stale notifications surfaced")))

    def test_plant_privacy_leak_into_status(self):
        m = planted('"local_date": doc["local_date"],',
                    '"local_date": doc["local_date"], "leak": doc["sms"]["awaiting_reply"][0]["body"],')
        self.assertTrue(any("privacy leak" in p for p in self.assertRed(m, "privacy leak in status")))

    def test_w96_pillar_tagging_rollup_and_plant(self):
        """W-96 (PRJ-16): debrief_context attaches canonical pillars to every source + top-level rollup."""
        with tempfile.TemporaryDirectory() as td:
            paths = build_synthetic_fixture(Path(td), notif_fresh=True)
            doc = dc.build_context(paths["db"], paths["weather"], paths["answers"], NOW)
            # Calendar: Dentist -> health; School pickup -> faith_people
            cal_pillars = {e["title"]: e["pillar"] for e in doc["calendar"]["today"]}
            self.assertEqual(cal_pillars["Dentist appointment"], "health")
            self.assertEqual(cal_pillars["School pickup handoff"], "faith_people")
            # Email: school newsletter -> faith_people
            self.assertTrue(all(m["pillar"] == "faith_people" for m in doc["email"]["school_newsletters"]))
            # Ledger: open_by_pillar sums to open_count
            self.assertEqual(sum(doc["ledger"]["open_by_pillar"].values()), doc["ledger"]["open_count"])
            # Top-level pillars rollup
            p_sec = doc["pillars"]
            self.assertEqual(p_sec["order"], ["faith_people", "health", "career", "creative_learning", "life_ops"])
            self.assertGreaterEqual(p_sec["counts"]["health"]["calendar_today"], 1)
            self.assertGreaterEqual(p_sec["counts"]["faith_people"]["calendar_today"], 1)
            self.assertGreaterEqual(p_sec["counts"]["faith_people"]["school_newsletters"], 1)
            self.assertIn("creative_learning", p_sec["quiet_pillars"])
            # Status carries counts-only by_pillar and zero sentinels
            st = dc.status_for(doc)
            self.assertIn("by_pillar", st)
            st_text = json.dumps(st)
            for s in (SENTINEL_BODY, SENTINEL_SUBJ, SENTINEL_LEDGER):
                self.assertNotIn(s, st_text)

            # Explicit stored pillar column is respected directly
            con = sqlite3.connect(paths["db"])
            con.execute("ALTER TABLE event ADD COLUMN pillar TEXT")
            con.execute("UPDATE event SET pillar = 'career' WHERE id = 10")
            con.commit()
            con.close()
            doc2 = dc.build_context(paths["db"], paths["weather"], paths["answers"], NOW)
            ev10 = next(e for e in doc2["calendar"]["today"] if e["event_id"] == 10)
            self.assertEqual(ev10["pillar"], "career")

            # Rule 10 plant: breaking build_pillars_rollup total count is caught
            m = planted('counts[k]["total"] += 1', 'counts[k]["total"] += 0')
            doc_bad = m.build_context(paths["db"], paths["weather"], paths["answers"], NOW)
            self.assertEqual(sum(v["total"] for v in doc_bad["pillars"]["counts"].values()), 0)
            self.assertGreater(sum(v["total"] for v in doc2["pillars"]["counts"].values()), 0)
            self.assertGreaterEqual(doc2["pillars"]["counts"]["faith_people"]["sms_message_notifications"], 1)

    def test_w101_short_reply_sender_guard_stale_window_and_plants(self):
        """W-101: short-body (<12c) cross-DB dedupe requires sender match, stale (>6h) gates 24h previews, and Rule 10 plants fail."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = build_synthetic_fixture(root, notif_fresh=True)
            con = sqlite3.connect(f["db"])
            # Short canonical SMS "Ok" from BOB at 19:40:00Z
            con.execute(
                "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (110, "sms", "sms", 2, "2026-11-23T19:40:00Z", None, None, 0, "1:1", "inbound", "sms:t2",
                 None, None, "Ok", None, json.dumps({"address": "+15550002222"}), None, None),
            )
            # Messages banner "Ok" from BOB at 19:40:20Z -> MUST dedupe; "Ok" from CAROL at 19:40:30Z -> MUST stay
            con.executemany(
                "INSERT INTO event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (412, "notification", "funnel", None, "2026-11-23T19:40:20Z", None, None, 0, None, "inbound",
                     "notif:com.google.android.apps.messaging", "BOB", "personal_comms", "Ok", None,
                     json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                    (413, "notification", "funnel", None, "2026-11-23T19:40:30Z", None, None, 0, None, "inbound",
                     "notif:com.google.android.apps.messaging", "CAROL", "personal_comms", "Ok", None,
                     json.dumps({"app_name": "Messages", "package": "com.google.android.apps.messaging"}), "today", None),
                ],
            )
            con.commit()
            con.close()

            doc = dc.build_context(f["db"], f["weather"], f["answers"], NOW)
            mn = doc["sms"]["message_notifications"]
            ok_senders = [x["sender"] for x in mn if x["body"] == "Ok"]
            self.assertEqual(ok_senders, ["CAROL"])
            self.assertEqual(doc["sms"]["message_notifications_deduped_against_sms"], 3)

            # Stale (>6h) funnel inside 24h window -> message_notifications gated to []
            later = datetime(2026, 11, 24, 3, 0, 0, tzinfo=timezone.utc)  # 7h20m after newest notif
            doc_stale = dc.build_context(f["db"], f["weather"], f["answers"], later)
            self.assertEqual(doc_stale["sms"]["message_notifications_status"], "stale")
            self.assertEqual(doc_stale["sms"]["message_notifications"], [])

            # Rule 10 plants
            m_no_dedupe = planted(
                'if pkg == "com.google.android.apps.messaging" and matches_canonical_sms(',
                'if False and pkg == "com.google.android.apps.messaging" and matches_canonical_sms(',
            )
            self.assertTrue(any("deduped" in p for p in self.assertRed(m_no_dedupe, "msg notif sms dedupe off", notif_fresh=True)))

            m_no_group = planted('is_group = "," in thread_label', 'is_group = False')
            self.assertTrue(any("group" in p for p in self.assertRed(m_no_group, "msg notif group parse off", notif_fresh=True)))

            m_no_noise = planted('if classify_messaging_notif_noise(raw_title, raw_body) is not None:', 'if False:')
            self.assertTrue(any("noise" in p for p in self.assertRed(m_no_noise, "msg notif noise filter off", notif_fresh=True)))

            m_double = planted(
                "AND COALESCE(json_extract(raw, '$.package'), '') NOT IN ('com.google.android.apps.messaging', 'com.groupme.android')",
                "",
            )
            self.assertTrue(any("fresh notif" in p for p in self.assertRed(m_double, "notif double-surfacing", notif_fresh=True)))

            m_stale_leak = planted('if age_s is None or age_s > STALE_NOTIF_S:\n        return [], "stale", 0, 0',
                                   'if False and (age_s is None or age_s > STALE_NOTIF_S):\n        return [], "stale", 0, 0')
            doc_bad_stale = m_stale_leak.build_context(f["db"], f["weather"], f["answers"], later)
            self.assertGreater(len(doc_bad_stale["sms"]["message_notifications"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
