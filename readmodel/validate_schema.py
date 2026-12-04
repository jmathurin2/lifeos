#!/usr/bin/env python3
"""Validate readmodel/schema.sql — applies it, exercises every access pattern and
view, and asserts the constraints actually bite.

Runs entirely IN MEMORY against a synthetic fixture. No upstream store is ever
opened, and every name in the fixture is ALICE / BOB / ME (readmodel/AGENTS.md
rule 2/3: no PII, no real names).

    python3 readmodel/validate_schema.py

Exit code 0 = all checks passed.
"""
import json
import sqlite3
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ids as idmap  # the one definition of the id bases (W-33)

SCHEMA = str(Path(__file__).resolve().parent / "schema.sql")

FAILURES = []


def check(label, ok, detail=""):
    print(f"   {'PASS' if ok else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(label)


# --------------------------------------------------------------------------- #
# part 1 — the schema applies to an empty database, and the five patterns parse
# --------------------------------------------------------------------------- #
def validate_empty_db(con):
    print("\n[1] schema applies to empty DB")
    con.executescript(open(SCHEMA, encoding="utf-8").read())
    objs = con.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type DESC, name"
    ).fetchall()
    for kind in ("table", "index", "view"):
        names = [n for t, n in objs if t == kind]
        print(f"    {kind:6} ({len(names):2}): {', '.join(names)}")
    _tables = [n for t, n in objs if t == "table"]
    check("13 tables (W-53 added debrief_ask_set and debrief_ask)", len(_tables) == 13, str(len(_tables)))
    # `meta` is what makes a stale build detectable rather than anecdotal, so its
    # absence is a schema failure, not a missing nicety.
    check("meta table exists (build provenance)", "meta" in _tables)
    check("4 views", len([n for t, n in objs if t == "view"]) == 4)

    params = {"from": "2026-10-25T00:00:00Z", "to": "2026-11-20T00:00:00Z", "conn": "sms-sync"}
    patterns = [
        ("P1 inbox by attention_score", "event_inbox_idx", """
            SELECT id, source, attention_score, attention_band, occurred_at, title
            FROM event WHERE ignored_at IS NULL AND has_action = 1
            ORDER BY attention_score DESC, occurred_at DESC LIMIT 50"""),
        ("P2 timeline by occurred_at + thread grouping", "event_timeline_idx", """
            SELECT hour_bucket, thread_key, source, COUNT(*) AS n
            FROM v_timeline WHERE occurred_at >= :from AND occurred_at < :to
            GROUP BY hour_bucket, thread_key, source ORDER BY hour_bucket DESC"""),
        ("P3 crossref window join", "event_crossref_idx", """
            SELECT cal.id, msg.id
            FROM event cal
            JOIN (SELECT id,
                         CASE WHEN length(COALESCE(window_start_at,occurred_at))=10
                              THEN COALESCE(window_start_at,occurred_at)||'T00:00:00Z'
                              ELSE COALESCE(window_start_at,occurred_at) END AS s,
                         CASE WHEN length(COALESCE(window_end_at,occurred_at))=10
                              THEN COALESCE(window_end_at,occurred_at)||'T23:59:59Z'
                              ELSE COALESCE(window_end_at,occurred_at) END AS e
                  FROM event WHERE source='calendar') w ON w.id = cal.id
            JOIN event msg
              ON msg.source IN ('sms','notification','email','eventlog')
             AND msg.occurred_at >= strftime('%Y-%m-%dT%H:%M:%SZ', w.s, '-3 days')
             AND msg.occurred_at <= strftime('%Y-%m-%dT%H:%M:%SZ', w.e, '+1 hour')
             AND EXISTS (SELECT 1 FROM json_each(cal.participants) c
                         JOIN json_each(msg.participants) m
                           ON CAST(m.value AS TEXT) = CAST(c.value AS TEXT))
            WHERE cal.source = 'calendar' LIMIT 100"""),
        ("P4 infra by connection", "event_connection_idx", """
            SELECT c.name, e.occurred_at, e.title FROM event e
            JOIN connection c ON c.id = e.connection_id
            WHERE c.name = :conn ORDER BY e.occurred_at DESC LIMIT 100"""),
        ("P5 brief latest", "brief_latest_idx", """
            SELECT brief_date, headline FROM brief WHERE status = 'published'
            ORDER BY brief_date DESC LIMIT 1"""),
    ]
    print("\n[2] five access patterns (parse + return 0 rows on empty DB)")
    for label, want_idx, sql in patterns:
        q = textwrap.dedent(sql)
        n = len(con.execute(q, params).fetchall())
        plan = " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q, params))
        print(f"    {label}\n      plan: {plan}")
        check(f"{label}: 0 rows", n == 0, f"{n} rows")
        if "USING" in plan:  # a full SCAN of `event` would mean the index is unused
            check(f"{label}: uses {want_idx}", want_idx in plan, plan.split("|")[0])
        else:
            print(f"      (no index needed on an empty table)")

    print("\n[3] four views (parse + return 0 rows on empty DB)")
    for v in ("v_inbox", "v_needs_you", "v_timeline", "v_crossref"):
        cols = [d[0] for d in con.execute(f"SELECT * FROM {v} LIMIT 0").description]
        n = len(con.execute(f"SELECT * FROM {v}").fetchall())
        print(f"    {v}: {len(cols)} cols, {n} rows")
        check(f"{v} parses and returns 0 rows", n == 0)


# --------------------------------------------------------------------------- #
# part 2 — synthetic fixture: do the views actually compute the right answer?
# --------------------------------------------------------------------------- #
def build_fixture(con):
    ALICE, BOB, ME = 1, 2, 3
    con.executemany(
        "INSERT INTO person (id,display_name,alias,role,is_household,upstream_actor,upstream_connection)"
        " VALUES (?,?,?,?,?,?,?)",
        [(ALICE, "ALICE", "ALICE", "adult", 1, "ALICE", 2),
         (BOB, "BOB", "BOB", "adult", 0, "BOB", 2),
         (ME, "ME", "ME", "self", 1, "ME", 2)])

    def ev(source, rowid, occ, title, parts, *, win=(None, None), ch=None,
           direction="inbound", score=0.1, tier="fyi", action=0, ignored=None,
           summary=None, body="x", basis="utc"):
        # Fixtures are all true UTC, so occurred_at_utc == occurred_at here.
        # The local_naive path is exercised in the constraint section instead.
        con.execute(
            """INSERT INTO event (source,source_row_id,body_ref,connection_id,occurred_at,
                 occurred_at_utc,time_basis,
                 window_start_at,window_end_at,channel,direction,participants,thread_key,
                 dedupe_key,title,summary,body,attention_score,tier,confidence,has_action,ignored_at,
                 id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source, rowid, f"{source}.db#row{rowid}", 1, occ, occ, basis, win[0], win[1], ch, direction,
             "[" + ",".join(str(p) for p in parts) + "]",
             f"thread-{parts[0] if parts else 'x'}", f"{source}:{rowid}", title, summary, body,
             score, tier, 0.9, action, ignored,
             idmap.event_id("events", rowid)))   # source_store defaults to 'events'
        return con.execute("SELECT last_insert_rowid()").fetchone()[0]

    cal = ev("calendar", 5001, "2026-11-17T10:00:00Z", "Dentist", [ME, BOB],
             win=("2026-11-17T10:00:00Z", "2026-11-17T11:00:00Z"), ch="calendar",
             direction="self", score=0.5, tier="today", summary="Dentist with BOB")
    sms_ok = ev("sms", 7001, "2026-11-16T09:15:00Z", "BOB", [BOB], ch="1:1",
                score=0.62, tier="today", action=1, summary="BOB: bring your insurance card")
    sms_old = ev("sms", 7002, "2026-11-10T09:15:00Z", "BOB", [BOB], ch="1:1", score=0.2, tier="soon")
    sms_other = ev("sms", 7003, "2026-11-16T12:00:00Z", "ALICE", [ALICE], ch="1:1", score=0.3, tier="soon")
    notif_cal = ev("notification", 9001, "2026-11-17T09:00:00Z", "Dentist in 1h", [BOB],
                   ch="system", score=0.4, tier="today", action=1)
    noise = ev("notification", 9002, "2026-11-16T08:00:00Z", "Weather", [], ch="system",
               score=0.02, tier="noise", ignored="2026-11-16T09:00:00Z")
    infra = ev("infra", 3001, "2026-11-16T07:00:00Z", "vllm endpoint 401", [], ch="infra",
               direction="self", score=0.8, tier="now", body=None)

    # conflicts: one open with no owning event, one resolved, one attached to a message
    con.execute(
        """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,attention_contribution,
             event_id,person_id,connection_id,title,detail,opened_at,opened_at_utc,
             time_basis,tz_offset_minutes,due_at,due_at_utc)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (88, "conflict:88", "silent_1to1_channel", "high", 0.95, None, ALICE, 2,
         "ALICE has not replied in 9 days",
         "RCS 1:1 threads never arrive; this may be a collector gap, not silence.",
         "2026-11-16T06:00:00", "2026-11-16T12:00:00Z",
         "local_naive", -360, None, None))
    resolved = con.execute(
        """INSERT INTO conflict (dedupe_key,kind,severity,attention_contribution,event_id,title,
             opened_at,opened_at_utc,time_basis,resolved_at,resolution)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("conflict:91", "commitment_due_passed", "medium", 0.5, sms_ok, "Water the plants",
         "2026-11-15T06:00:00", "2026-11-15T12:00:00Z", "local_naive",
         "2026-11-15T20:00:00Z", "acknowledged")).lastrowid
    # dismissed-but-not-resolved: must leave the queue WITHOUT being called resolved
    dismissed = con.execute(
        """INSERT INTO conflict (dedupe_key,kind,severity,attention_contribution,source,title,
             opened_at,opened_at_utc,time_basis,ignored_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("conflict:93", "stale_source", "low", 0.3, "sms", "collector quiet 3 days",
         "2026-11-16T05:00:00", "2026-11-16T11:00:00Z", "local_naive",
         "2026-11-16T09:00:00Z")).lastrowid

    # all-day (bare YYYY-MM-DD) calendar row: window normalisation must handle it
    allday = ev("calendar", 5002, "2026-11-18T00:00:00Z", "ALL-DAY: birthday (CHILD)", [ME, ALICE],
                win=("2026-11-18", "2026-11-18"), ch="calendar", direction="self",
                score=0.3, tier="soon")
    sms_allday = ev("sms", 7004, "2026-11-17T20:00:00Z", "ALICE", [ALICE], ch="1:1",
                    score=0.4, tier="today")

    con.execute(
        "INSERT INTO brief (brief_date,generated_at,headline,body,status,"
        "                  window_start_utc,window_end_utc,word_count)"
        " VALUES ('2026-11-16','2026-11-16T06:00:00Z','ALICE silent, dentist at 10',"
        # Deliberately split across lines with a blank one and a double space: the body is
        # markdown, and the OLD word_count formula counted spaces, which read 3 here.
        "         'one two' || char(10) || char(10) || 'three  four','published',"
        # Recorded window, so the fixture brief looks like the thing docs/17 §2 actually produces:
        # a delta from the previous brief, not 'everything currently open'.
        "         '2026-11-15T06:00:00Z','2026-11-16T06:00:00Z',4)")
    return dict(cal=cal, sms_ok=sms_ok, sms_old=sms_old, sms_other=sms_other,
                allday=allday, sms_allday=sms_allday,
                notif_cal=notif_cal, noise=noise, infra=infra, resolved_conflict=resolved,
                dismissed_conflict=dismissed)


def validate_views(con, f):
    print("\n[4] v_crossref — interval overlap + participant match")
    rows = con.execute(
        "SELECT meeting_title, meeting_start_at_utc, meeting_at_utc, related_at_utc,"
        "       related_event_id, related_source,"
        "       related_title, minutes_relative, shared_person_name, match_basis"
        " FROM v_crossref ORDER BY related_event_id").fetchall()
    for r in rows:
        print("    ", r)
    # Every timestamp this view projects is corrected UTC, and its alias says so. The alias
    # rename (meeting_at -> meeting_at_utc, related_at -> related_at_utc, 2026-11-04) is only
    # worth having if the values agree with the names, so assert that here: a view column named
    # `*_utc` holding anything else is the same defect class as the projection bug that put
    # 390/390 deltas off by the timezone offset.
    utc = '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'
    check("v_crossref projects ONLY canonical-UTC instants under its *_utc aliases",
          all(con.execute("SELECT ? GLOB ?", (v, utc)).fetchone()[0]
              for r in rows for v in (r[1], r[2], r[3]) if v is not None))
    ids = {r[4] for r in rows}
    check("joins the in-window message", f["sms_ok"] in ids)
    check("joins the calendar-derived notification (weak signal)", f["notif_cal"] in ids)
    check("excludes message outside the -3d lookahead", f["sms_old"] not in ids)
    # sms_other (ALICE) must not attach to the BOB meeting; it legitimately
    # attaches to the ALL-DAY event, which also involves ALICE.
    check("excludes message with a non-overlapping participant (for THIS meeting)",
          con.execute("SELECT COUNT(*) FROM v_crossref WHERE calendar_event_id=? AND related_event_id=?",
                      (f["cal"], f["sms_other"])).fetchone()[0] == 0)
    check("...while correctly attaching it to the ALICE all-day event",
          con.execute("SELECT COUNT(*) FROM v_crossref WHERE calendar_event_id=? AND related_event_id=?",
                      (f["allday"], f["sms_other"])).fetchone()[0] == 1)
    check("excludes the calendar row itself", f["cal"] not in ids)
    check("all-day (bare YYYY-MM-DD) window is joined", f["sms_allday"] in ids)
    check("match_basis is always populated",
          all(r[9] == "person_time_window" for r in rows))
    # column order: 0 meeting_title 1 meeting_start_at_utc 2 meeting_at_utc 3 related_at_utc
    #               4 related_event_id 5 related_source 6 related_title 7 minutes_relative
    #               8 shared_person_name 9 match_basis
    mi = [r for r in rows if r[4] == f["sms_ok"]]
    if mi:
        check("minutes_relative is negative for pre-meeting mail", mi[0][7] < 0, str(mi[0][7]))
        check("shared participant resolved through person", mi[0][8] == "BOB", str(mi[0][8]))

    print("\n[5] v_inbox — action events UNION open conflicts")
    rows = con.execute(
        "SELECT event_id, conflict_id, origin, source, band, attention_score, who, title,"
        " occurred_at, occurred_at_utc, time_basis"
        " FROM v_inbox ORDER BY attention_score DESC").fetchall()
    for r in rows:
        print("    ", r)
    origins = [r[2] for r in rows]
    check("contains action-flagged events", f["sms_ok"] in {r[0] for r in rows if r[2] == "event"})
    check("contains the open no-event conflict",
          any(r[2] == "conflict" and r[0] is None for r in rows))
    check("contains exactly one conflict-origin row", origins.count("conflict") == 1,
          str(origins.count("conflict")))
    check("excludes resolved conflict", f["resolved_conflict"] is not None and
          con.execute("SELECT COUNT(*) FROM v_inbox WHERE conflict_id=?", (f["resolved_conflict"],)
                      ).fetchone()[0] == 0)
    # Dismissal must remove a conflict from the queue WITHOUT marking it resolved.
    # Before conflict.ignored_at existed, docs/16 §3 promised POST /dismiss for
    # conflicts and the write had no visible effect on 737 of 904 queue rows.
    check("excludes dismissed-but-unresolved conflict",
          f["dismissed_conflict"] is not None and
          con.execute("SELECT COUNT(*) FROM v_inbox WHERE conflict_id=?",
                      (f["dismissed_conflict"],)).fetchone()[0] == 0)
    check("dismissal did not fake a resolution", con.execute(
        "SELECT resolved_at IS NULL AND resolution IS NULL FROM conflict WHERE id=?",
        (f["dismissed_conflict"],)).fetchone()[0] == 1)
    check("excludes ignored/action=0 rows", con.execute(
        "SELECT COUNT(*) FROM v_inbox WHERE event_id=? AND origin='event'", (f["noise"],)
    ).fetchone()[0] == 0)
    check("bands are consistent with attention_score", all(
        r[4] == ("now" if r[5] >= .70 else "today" if r[5] >= .45 else "soon" if r[5] >= .25
                 else "fyi" if r[5] >= .10 else "noise") for r in rows))
    # The clock contract, view edition: both arms expose a corrected instant and say
    # which clock it is. The conflict arm's value is the DETECTOR's, not the event's.
    check("v_inbox carries occurred_at_utc + time_basis on both arms", all(
        r[9] is not None and r[10] in ("utc", "local_naive", "unknown") for r in rows))
    _cf = [r for r in rows if r[2] == "conflict"]
    check("conflict arm exposes the detector clock, corrected",
          len(_cf) == 1 and _cf[0][9] == "2026-11-16T12:00:00Z"
          and _cf[0][10] == "local_naive" and _cf[0][8] != _cf[0][9],
          str(_cf[0][8:]) if _cf else "no conflict row")
    # negative: a conflict with no corrected instant, or a malformed one, is refused
    for label, sql, params in (
        ("conflict opened_at_utc NOT NULL",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at)"
         " VALUES ('cx:nn','stale_source',0.1,'infra','t','2026-11-16T06:00:00Z')", ()),
        ("conflict opened_at_utc must be a real ISO instant",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at,"
         "opened_at_utc) VALUES ('cx:bad','stale_source',0.1,'infra','t',"
         "'2026-11-16T06:00:00Z','not-a-time')", ()),
        ("conflict due_at_utc must be a real ISO instant",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at,"
         "opened_at_utc,due_at_utc) VALUES ('cx:badd','stale_source',0.1,'infra','t',"
         "'2026-11-16T06:00:00Z','2026-11-16T12:00:00Z','tomorrow')", ()),
        ("conflict time_basis is a closed set",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at,"
         "opened_at_utc,time_basis) VALUES ('cx:tb','stale_source',0.1,'infra','t',"
         "'2026-11-16T06:00:00Z','2026-11-16T12:00:00Z','detector_naive')", ()),
        ("conflict tz offset must be a real offset",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at,"
         "opened_at_utc,tz_offset_minutes) VALUES ('cx:tz','stale_source',0.1,'infra','t',"
         "'2026-11-16T06:00:00Z','2026-11-16T12:00:00Z',1234)", ()),
    ):
        try:
            con.execute(sql, params)
            ok = False        # statement should never have succeeded
        except sqlite3.IntegrityError:
            ok = True
        check(f"rejects: {label}", ok)

    print("\n[6] v_timeline — unfiltered truth, grouped by thread")
    rows = con.execute("SELECT event_id, hour_bucket, source, thread_len, who, band"
                       " FROM v_timeline ORDER BY occurred_at DESC").fetchall()
    for r in rows:
        print("    ", r)
    check("timeline shows every event, ignored noise included",
          con.execute("SELECT COUNT(*) FROM v_timeline WHERE event_id=?", (f["noise"],)
                      ).fetchone()[0] == 1)
    check("hour_bucket is 13 chars of YYYY-MM-DDTHH", all(len(r[1]) == 13 for r in rows))
    check("thread_len is per-thread, not global", all(isinstance(r[3], int) and r[3] >= 1 for r in rows))
    check("unresolved participant renders as UNRESOLVED",
          con.execute("SELECT who FROM v_timeline WHERE event_id=?", (f["noise"],)).fetchone()[0]
          == "UNRESOLVED")

    print("\n[7] born-empty tables degrade gracefully")
    for t in ("brief", "brief_topic", "listen_history"):
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"     {t}: {n} rows")
    check("all four views still answer with only seeded rows", all(
        con.execute(f"SELECT COUNT(*) FROM {v}").fetchone()[0] >= 0
        for v in ("v_inbox", "v_needs_you", "v_timeline", "v_crossref")))

    # A topic whose `kinds` value is a typo is a topic that is blind forever, with no
    # error anywhere — the 2026-11-04 keyword-blindness bug was exactly this shape (61
    # source-eligible conflicts, 36 visible, because the filter was phrasing instead of
    # vocabulary). This cannot be a table CHECK: SQLite raises `subqueries prohibited in
    # CHECK constraints`, so a JSON-array vocabulary rule lives here, in the validator.
    DETECTOR_KINDS = {"unexplained_event", "commitment_due_passed", "silent_1to1_channel",
                      "correction_on_record", "stale_source"}

    def blind_topics():
        bad = []
        for slug, kinds in con.execute("SELECT slug, kinds FROM brief_topic"):
            unknown = [k for k in json.loads(kinds) if k not in DETECTOR_KINDS]
            if unknown:
                bad.append(f"{slug}:{unknown}")
        return bad

    check("seeded brief_topic.kinds are kinds the detector actually emits",
          not blind_topics(), "; ".join(blind_topics()) or "all seeds in vocabulary")
    # Rule 10: show the guard able to fail before trusting it.
    con.execute("INSERT INTO brief_topic (slug, label, kinds) VALUES ('typo', 'Typo',"
                " '[\"commitment_due_pased\"]')")
    planted = blind_topics()
    check("a mistyped kind in brief_topic.kinds IS detected (planted offender)",
          planted == ["typo:['commitment_due_pased']"], str(planted))
    con.execute("DELETE FROM brief_topic WHERE slug = 'typo'")
    check("and the planted offender is not left in the fixture", not blind_topics())

    print("\n[8] generated columns cannot drift")
    band = con.execute("SELECT attention_band FROM event WHERE id=?", (f["infra"],)).fetchone()[0]
    check("attention_band derived from attention_score (0.8 -> now)", band == "now", band)
    # word_count is WRITTEN by the generator, not derived. The old column was
    # `GENERATED ALWAYS AS ((length(body) - length(replace(body,' ',''))) + 1) STORED`,
    # commented "derived so it cannot drift" — true of the formula, false of the meaning:
    # it counts spaces, so a newline-separated word is invisible and a double space counts
    # twice. On the live published body it stored 349 beside a 366-word body. SQLite cannot
    # count whitespace *runs* in an expression, so the guard lives here and in the generator.
    def word_count_lies():
        return [(row_id, stored, len((body or "").split()))
                for row_id, stored, body in con.execute("SELECT id, word_count, body FROM brief")
                if stored != len((body or "").split())]

    check("brief.word_count equals len(body.split()) for every row",
          not word_count_lies(),
          str(word_count_lies()) or "fixture body is 4 words across a blank line and a double space")
    con.execute("UPDATE brief SET word_count = word_count + 17")   # the live error, planted
    planted_wc = word_count_lies()
    check("a word_count off by 17 IS detected (planted offender)",
          len(planted_wc) == 1 and planted_wc[0][1:] == (21, 4), str(planted_wc))
    con.execute("UPDATE brief SET word_count = 4")
    check("and the planted offender is not left in the fixture", not word_count_lies())


def validate_constraints(con, f):
    print("\n[9] constraints (each of these must be REJECTED)")
    cases = [
        ("unknown source", "INSERT INTO event (source,occurred_at,dedupe_key,attention_score,body)"
                           " VALUES ('twitter','2026-01-01T00:00:00Z','x',0.1,'t')"),
        ("unknown direction", "INSERT INTO event (source,direction,occurred_at,dedupe_key,attention_score,body)"
                              " VALUES ('sms','sideways','2026-01-01T00:00:00Z','y',0.1,'t')"),
        ("duplicate dedupe_key", "INSERT INTO event (source,occurred_at,dedupe_key,attention_score,body)"
                                 " VALUES ('sms','2026-01-01T00:00:00Z','sms:7001',0.1,'t')"),
        ("attention_score > 1", "INSERT INTO event (source,occurred_at,dedupe_key,attention_score,body)"
                                " VALUES ('sms','2026-01-01T00:00:00Z','z',1.5,'t')"),
        ("half a window", "INSERT INTO event (source,occurred_at,window_start_at,dedupe_key,attention_score,body)"
                          " VALUES ('calendar','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','w',0.1,'t')"),
        ("window on a non-calendar row",
         "INSERT INTO event (source,occurred_at,window_start_at,window_end_at,dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','2026-01-01T01:00:00Z','v',0.1,'t')"),
        ("negative window", "INSERT INTO event (source,occurred_at,window_start_at,window_end_at,dedupe_key,attention_score,body)"
                            " VALUES ('calendar','2026-01-01T00:00:00Z','2026-01-01T02:00:00Z',"
                            "        '2026-01-01T01:00:00Z','u',0.1,'t')"),
        ("no body and no body_ref (unauditable)",
         "INSERT INTO event (source,occurred_at,dedupe_key,attention_score)"
         " VALUES ('sms','2026-01-01T00:00:00Z','q',0.1)"),
        ("unknown conflict kind", "INSERT INTO conflict (dedupe_key,kind,title,opened_at)"
                                  " VALUES ('c9','made_up','x','2026-01-01T00:00:00Z')"),
        ("unknown connection status", "INSERT INTO connection (name,display_name,upstream_path,kind,status)"
                                      " VALUES ('n','N','/x','sqlite','zombie')"),
        ("unknown brief status", "INSERT INTO brief (brief_date,generated_at,headline,status)"
                                 " VALUES ('2026-11-16','x','h','ready')"),
        ("bad JSON in participants", "INSERT INTO event (source,occurred_at,dedupe_key,attention_score,body,participants)"
                                     " VALUES ('sms','2026-01-01T00:00:00Z','t2',0.1,'b','not json')"),
        ("bad source_store", "INSERT INTO event (source,source_store,occurred_at,dedupe_key,attention_score,body)"
                             " VALUES ('sms','postgres','2026-01-01T00:00:00Z','g',0.1,'t')"),
        ("conflict about nothing",
         "INSERT INTO conflict (dedupe_key,kind,title,opened_at) VALUES ('c-null','stale_source','x','2026-01-01T00:00:00Z')"),
        ("upstream-style DOB role leaked into person",
         "INSERT INTO person (display_name,role) VALUES ('CHILD','dob 2015-01-01')"),
        ("STRICT type check on connection", "INSERT INTO connection (name,display_name,upstream_path,kind,cadence_seconds)"
                                           " VALUES ('m','M','/x','sqlite','soon')"),
        # 2026-11-03: the new columns must reject the wrong value...
        ("bad time_basis", "INSERT INTO event (source,time_basis,occurred_at,dedupe_key,attention_score,body)"
                           " VALUES ('sms','local','2026-01-01T00:00:00Z','tb-bad',0.1,'t')"),
        ("all_day not 0/1", "INSERT INTO event (source,all_day,occurred_at,dedupe_key,attention_score,body)"
                            " VALUES ('calendar',2,'2026-01-01T00:00:00Z','ad-bad',0.1,'t')"),
        ("bad connection scope", "INSERT INTO connection (name,display_name,upstream_path,kind,scope)"
                                 " VALUES ('n2','N','/x','sqlite','feed')"),
        # occurred_at_utc is the sortable column every view reads; it cannot be absent
        # and it cannot be a loose string, because the whole design is string==chronological.
        ("occurred_at_utc missing (NOT NULL)",
         "INSERT INTO event (source,occurred_at,dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01T00:00:00Z','ua-1',0.1,'t')"),
        ("occurred_at_utc without trailing Z",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01T00:00:00Z','2026-01-01 00:00:00','ua-2',0.1,'t')"),
        ("tz_offset_minutes out of range",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,tz_offset_minutes,dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01T00:00:00Z','2026-01-01T06:00:00Z',1234,'ua-3',0.1,'t')"),
    ]
    for label, sql in cases:
        try:
            con.execute(sql)
            check(label, False, "ACCEPTED")
        except sqlite3.IntegrityError as e:
            check(label, True, str(e).split("(")[0].strip())
        except sqlite3.OperationalError as e:
            check(label, True, f"strict: {e}")

    # ...and accept the HONEST value. These four exist because importers measured real
    # upstream states the CHECKs previously could not express (a third sms direction,
    # naive-local timestamps, all-day events, per-collector connections).
    positives = [
        ("direction 'unknown' accepted (288 sms rows really are unknown)",
         "INSERT INTO event (source,direction,occurred_at,occurred_at_utc,dedupe_key,attention_score,body)"
         " VALUES ('sms','unknown','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','dir-unknown',0.1,'t')"),
        ("time_basis 'local_naive' accepted (events.db strips the offset)",
         "INSERT INTO event (source,time_basis,occurred_at,occurred_at_utc,dedupe_key,attention_score,body)"
         " VALUES ('calendar','local_naive','2026-01-01 09:00:00','2026-01-01T15:00:00Z','tb-ok',0.1,'t')"),
        ("all_day=1 with a clamped one-day window",
         "INSERT INTO event (source,all_day,occurred_at,occurred_at_utc,window_start_at,window_end_at,"
         "        dedupe_key,attention_score,body)"
         " VALUES ('calendar',1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',"
         "        '2026-01-01T23:59:59Z','ad-ok',0.1,'t')"),
        ("collector connection carrying a parent_id",
         "INSERT INTO connection (name,display_name,upstream_path,kind,scope,parent_id)"
         " VALUES ('sms-sync:kdeconnect','KDE Connect','~/sms-sync/data/sms.db','script','collector',"
         "        (SELECT id FROM connection WHERE name='sms-sync'))"),
        ("local_naive row carrying its DST-specific offset, shifted into real UTC",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,time_basis,tz_offset_minutes,"
         "        dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01 00:00:00','2026-01-01T06:00:00Z','local_naive',-360,'ua-ok',0.1,'t')"),
         # The brief's window is a RECORDED delta, not a re-derivable query (docs/17 §2): the open
         # backlog is 897 queue rows / 744 conflicts, so "what this brief covered" must be auditable
         # after the fact rather than re-run against data that has since moved. These stamps are our
         # own clock, so the same UTC format enforcement applies — and the ordering CHECK below only
         # means anything because the format is fixed-width.
         ("brief with a recorded UTC window",
          "INSERT INTO brief (brief_date,generated_at,headline,window_start_utc,window_end_utc)"
          " VALUES ('2026-11-03','2026-11-04T05:00:00Z','h',"
          "        '2026-11-02T05:00:00Z','2026-11-03T05:00:00Z')"),
         ("brief first run: NULL window_start is a real answer (24 h look-back is stated in prose)",
          "INSERT INTO brief (brief_date,generated_at,headline,window_end_utc)"
          " VALUES ('2026-11-04','2026-11-04T05:00:00Z','h','2026-11-04T05:00:00Z')"),
          # 'lifeos' is this layer reporting on its OWN scheduled work, so a failed brief stops
          # being indistinguishable from a quiet day. rows_in/rows_upserted stay honestly 0 —
          # the generator read nothing upstream; the signal is ok=0 plus the error text.
          ("ingest_run accepts source 'lifeos' for a failed generator run",
           "INSERT INTO ingest_run (source,started_at,finished_at,rows_in,rows_upserted,ok,error)"
           " VALUES ('lifeos','2026-11-04T03:28:26Z','2026-11-04T03:29:02Z',0,0,0,"
           "        'brief verification failed: 2 problems')"),
        # W-26: the `summary` CHECK refuses ONE thing — a row's own `source/kind` coordinate —
        # and must keep accepting everything that merely looks like it. These three are the
        # measured line: the live build's 3,677 placeholders are all of the two rejected
        # shapes below, and 16 real rows are of the first shape here.
        ("event: a calendar summary that names the event is accepted (what import_events.py "
         "writes since W-26)",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,"
         "        title,body,summary,raw)"
         " VALUES ('calendar','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','sum-title',0.1,"
         "        'ALICE dentist','ALICE dentist','ALICE dentist',"
         "        '{\"upstream_source\":\"calendar\",\"upstream_kind\":\"calendar_event\"}')"),
        ("event: a summary containing a slash is legitimate (16 real rows are email body "
         "snippets beginning 'https://')",
         # No `?` in this literal: sqlite3 would read it as a bind marker and fail on the
         # binding count, not the CHECK (AGENTS.md, 2026-11-04).
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,"
         "        body,summary,raw)"
         " VALUES ('email','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','sum-url',0.1,"
         "        'b','https://example.com/orders/9','{\"subject\":\"Order\"}')"),
        ("event: NULL summary accepted (import_sms.py writes it deliberately, so a missing "
         "one-liner is a stated unknown, not a defect)",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,"
         "        body,summary,raw)"
         " VALUES ('sms','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','sum-null',0.1,"
         "        'b',NULL,'{\"upstream_source\":\"sms\",\"upstream_kind\":\"sms_message\"}')"),
    ]
    negatives = [
        # The invented-suffix rule: a raw stamp must not claim UTC on a row we have
        # labelled naive-local. Importers used to append 'Z' to 45,330 such rows.
        ("event: local_naive raw stamp must NOT end in 'Z'",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,time_basis,tz_offset_minutes,"
         "        dedupe_key,attention_score,body)"
         " VALUES ('sms','2026-01-01T00:00:00Z','2026-01-01T06:00:00Z','local_naive',-360,'tz-bad',0.1,'t')"),
        ("conflict: local_naive opened_at must NOT end in 'Z'",
         "INSERT INTO conflict (dedupe_key,kind,attention_contribution,channel,title,opened_at,"
         "        opened_at_utc,time_basis,tz_offset_minutes)"
         " VALUES ('cx:z','stale_source',0.1,'infra','t','2026-11-16T06:00:00Z',"
         "        '2026-11-16T12:00:00Z','local_naive',-360)"),
        # Coverage/window stamps are DERIVED aggregates over occurred_at_utc, not upstream
        # witnesses. import_sms.py took MIN/MAX of the RAW column and published a local wall
        # clock into source_health for the SMS connection; GET /infra then forwarded it in a
        # field named `window_end`, sitting beside real UTC windows.
        ("source_health.coverage_end rejects a naive stamp",
         "INSERT INTO source_health (connection_id,source,visibility,coverage_start,coverage_end)"
         " VALUES ((SELECT id FROM connection WHERE name='sms-sync'),'sms','partial',"
         "        '2022-03-07T22:12:13Z','2026-11-03T17:47:59.206000')"),
        ("ingest_run.window_end rejects a naive stamp",
         "INSERT INTO ingest_run (source,started_at,window_start,window_end)"
         " VALUES ('sms','2026-11-04T00:58:42Z','2022-03-07T22:12:13Z','2026-11-03T17:47:59.206000')"),
         # Same rule, new table. A naive window here would be invisible in the UI and would make a
         # DST day read an hour longer or shorter than the day the user experienced.
         ("brief.window_end_utc rejects a naive stamp",
          "INSERT INTO brief (brief_date,generated_at,headline,window_start_utc,window_end_utc)"
          " VALUES ('2026-11-05','2026-11-06T05:00:00Z','h',"
          "        '2026-11-05T05:00:00Z','2026-11-05T23:00:00')"),
         ("brief rejects a window that ends before it starts",
          "INSERT INTO brief (brief_date,generated_at,headline,window_start_utc,window_end_utc)"
          " VALUES ('2026-11-06','2026-11-07T05:00:00Z','h',"
          "        '2026-11-06T05:00:00Z','2026-11-05T05:00:00Z')"),
        # The new 'lifeos' value must not become a catch-all: a near-miss spelling proves the
        # CHECK still enumerates instead of having been widened into something permissive.
        ("ingest_run rejects a misspelt self-reporting source 'brife'",
         "INSERT INTO ingest_run (source,started_at,ok)"
         " VALUES ('brife','2026-11-04T03:28:26Z',0)"),
        # W-26 — the headline column may never hold the row's own coordinate. Both shapes
        # were live: 3,677 rows of the 2026-11-04 build rendered `calendar/calendar_event`
        # or `ledger/ledger_entry` on the Timeline while `event.title` held the real text.
        ("event: summary may NOT be the row's own `source/kind` coordinate",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,"
         "        title,body,summary,raw)"
         " VALUES ('calendar','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','sum-coord',0.1,"
         "        'ALICE dentist','ALICE dentist','calendar/calendar_event',"
         "        '{\"upstream_source\":\"calendar\",\"upstream_kind\":\"calendar_event\"}')"),
        # The predicate reads raw.upstream_source, NOT `source`: SOURCE_MAP lands upstream
        # `chat`/`report` rows as source='eventlog', so a `source`-based CHECK would pass
        # these 6 rows straight through. This case is what keeps the predicate honest.
        ("event: the coordinate is refused under the UPSTREAM name too "
         "(raw.upstream_source='chat', source='eventlog')",
         "INSERT INTO event (source,occurred_at,occurred_at_utc,dedupe_key,attention_score,"
         "        body,summary,raw)"
         " VALUES ('eventlog','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','sum-coord2',0.1,"
         "        't','chat/telegram',"
         "        '{\"upstream_source\":\"chat\",\"upstream_kind\":\"telegram\"}')"),
    ]
    for label, sql in positives:
        try:
            con.execute(sql)
            check(label, True, "accepted")
        except sqlite3.Error as e:
            check(label, False, str(e))

    for label, sql in negatives:
        try:
            con.execute(sql)
            check(label, False, "was ACCEPTED — the schema is not enforcing this")
        except sqlite3.IntegrityError as e:
            check(label, True, str(e)[:60])


# --------------------------------------------------------------------------- #
# part 3 — v_needs_you (W-8): the "needs you today" rule, enforced in SQL
# --------------------------------------------------------------------------- #
BUILT_AT = "2026-11-13T12:00:00Z"


def needs_you_fixture(schema_sql, *, built_at=BUILT_AT):
    """A throwaway DB with every shape the rule has to separate. Names are synthetic."""
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(schema_sql)
    if built_at:
        con.execute("INSERT INTO meta (key, value) VALUES ('built_at', ?)", (built_at,))
    ids = {}

    def hours_before(h):
        # an instant `h` hours before the build, in canonical UTC
        return con.execute("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ?, ?)",
                           (BUILT_AT, f"-{h} hours")).fetchone()[0]

    def notif(key, thread, age_h, score, name, *, package=None, title=None):
        # `name` is the fixture's handle for the row; `title` (default: the same) is what the
        # notification itself says, and `package` lands in raw.package as the importer writes it.
        occ = hours_before(age_h)
        raw = json.dumps({"package": package}) if package else None
        con.execute(
            """INSERT INTO event (source,source_store,source_row_id,body_ref,connection_id,occurred_at,
                 occurred_at_utc,time_basis,channel,direction,participants,thread_key,
                 dedupe_key,title,summary,body,attention_score,tier,confidence,has_action,id,raw)
               VALUES ('notification','funnel',?,?,1,?,?,'utc','system','inbound','[]',?,?,?,NULL,'x',?,
                       'today',0.9,1,?,?)""",
            (key, f"n.db#{key}", occ, occ, thread, f"notification:{key}", title or name, score,
             idmap.event_id("funnel", key), raw))
        ids[name] = con.execute("SELECT last_insert_rowid()").fetchone()[0]

    # twelve distinct fresh threads: more than the cap, so the cap has to bite
    for k in range(12):
        notif(100 + k, f"app-{k}", 2 + k, 0.60 + k * 0.01, f"fresh-{k}")
    notif(200, "app-0", 3, 0.99, "same-thread-newer-score-older-row")   # same thread as fresh-0, older row
    notif(201, "app-old", 60, 0.95, "old-thread")                       # 60 h: outside the window
    notif(202, "app-edge", 47, 0.55, "inside-window-edge")              # 47 h: inside
    notif(203, "app-dismissed", 5, 0.70, "dismissed-newest")            # newest of its thread ...
    notif(204, "app-dismissed", 9, 0.70, "older-after-dismissal")       # ... and an older active row
    con.execute("UPDATE event SET ignored_at = ? WHERE id = ?",
                (hours_before(4), ids["dismissed-newest"]))
    notif(205, "app-tie", 6, 0.30, "tie-a")                             # two rows, one instant:
    notif(206, "app-tie", 6, 0.30, "tie-b")                             # only one may be eligible
    # W-42: notifications that carry buttons but ask nothing. Scored above every fresh row, so
    # that only the quiet_rule keeps them off the top.
    clock, gm = "com.google.android.deskclock", "com.google.android.gm"
    notif(210, "notif:clock", 1, 0.99, "quiet-clock", package=clock, title="Alarm silenced")
    notif(211, "notif:gm", 2, 0.98, "quiet-own-mail", package=gm, title="me")        # the owner's own mail
    notif(212, "notif:gm", 20, 0.52, "real-mail-under-quiet", package=gm,
          title="Alice")                                 # real mail; an older row of the SAME thread
    notif(213, "notif:gm", 1, 0.97, "quiet-own-mail-caps", package=gm, title=" Me ")  # case/space
    notif(214, "notif:other", 3, 0.51, "me-from-another-app", package="com.example.chat",
          title="me")                                    # "me" is only meaningful for Gmail
    # W-44: the Phone app's post-call survey is quiet; a missed call and a voicemail from the same
    # package are real and must stay eligible. Synthetic titles; the survey one is the app's own.
    dialer = "com.google.android.dialer"
    notif(215, "notif:dialer-survey", 1, 0.99, "quiet-call-survey", package=dialer, title="Help us improve")
    notif(216, "notif:dialer-missed", 4, 0.53, "dialer-missed-call", package=dialer, title="Missed call")
    notif(217, "notif:dialer-vm", 5, 0.54, "dialer-voicemail", package=dialer, title="Voicemail")
    notif(218, "notif:other-survey", 2, 0.55, "survey-title-from-another-app", package="com.example.chat",
          title="Help us improve")                       # the title alone is not enough: Phone app only

    def conflict(key, kind, sev, title, *, event_title=None, order=0):
        evid = ids.get(event_title) if event_title else None
        con.execute(
            """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,attention_contribution,
                 event_id,connection_id,title,detail,opened_at,opened_at_utc,time_basis)
               VALUES (?,?,?,?,?,?,2,?,?,?,?, 'utc')""",
            (key, f"conflict:{key}", kind, sev, 0.5, evid, title, f"detail {key}",
             hours_before(1), hours_before(1)))
        ids[title] = con.execute("SELECT last_insert_rowid()").fetchone()[0]

    conflict(1, "commitment_due_passed", "medium", "overdue-newer", event_title="fresh-1")
    conflict(2, "commitment_due_passed", "medium", "overdue-older", event_title="old-thread")
    conflict(3, "silent_1to1_channel", "high", "silent-channel")   # D-10: a coverage gap, folds
    conflict(4, "unexplained_event", "medium", "unexplained-1")
    conflict(5, "correction_on_record", "info", "correction-1")
    conflict(6, "commitment_due_passed", "high", "overdue-high", event_title="fresh-2")
    return con, ids


def needs_you_problems(schema_sql):
    """Every way the rule can be wrong, as a list of sentences. Empty = the rule holds."""
    out = []
    con, ids = needs_you_fixture(schema_sql)
    rows = con.execute(
        "SELECT origin, event_id, conflict_id, section, needs_rank FROM v_needs_you").fetchall()
    inbox = con.execute("SELECT COUNT(*) FROM v_inbox").fetchone()[0]
    if len(rows) != inbox or inbox < 20:
        out.append(f"every inbox row must appear exactly once ({len(rows)} rows vs {inbox}; "
                   "the fixture must hold >= 20)")
    top = sorted((r for r in rows if r[3] == "top"), key=lambda r: r[4])
    if len(top) != 7:
        out.append(f"the top set is capped at 7, got {len(top)}")
    if [r[4] for r in top] != list(range(1, len(top) + 1)):
        out.append(f"needs_rank over the top set must be 1..n, got {[r[4] for r in top]}")
    first = top[0] if top else None
    if not first or first[2] != ids["overdue-high"]:
        out.append("the high-severity (actionable) conflict must be rank 1")
    ranked_conflicts = [r[2] for r in top if r[0] == "conflict"]
    if ranked_conflicts != [ids["overdue-high"], ids["overdue-older"], ids["overdue-newer"]]:
        out.append("conflicts: high first, then the one waiting longest, got "
                   f"{ranked_conflicts}")
    by_id = {r[2]: r for r in rows if r[0] == "conflict"}
    for name in ("unexplained-1", "correction-1", "silent-channel"):
        if by_id[ids[name]][3] != "fold" or by_id[ids[name]][4] is not None:
            out.append(f"conflict {name} must be under the fold with no rank")
    ev = {r[1]: r for r in rows if r[0] == "event"}
    if ev[ids["old-thread"]][3] != "fold":
        out.append("an event 60 h before the build must be under the fold")
    if ev[ids["same-thread-newer-score-older-row"]][3] != "fold":
        out.append("only the newest actionable row of a thread may be on top")
    twice = con.execute(
        "SELECT thread_key FROM v_needs_you WHERE origin = 'event' AND needs_rank IS NOT NULL"
        " GROUP BY thread_key HAVING COUNT(*) > 1").fetchall()
    if twice:
        out.append(f"a thread may have one eligible row, got two for {twice}")
    in_top_threads = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT thread_key) FROM v_needs_you"
        " WHERE origin='event' AND section='top'").fetchone()
    if in_top_threads[0] != in_top_threads[1]:
        out.append("one row per thread_key on top")
    if ev[ids["older-after-dismissal"]][3] != "fold":
        out.append("a thread whose newest row was dismissed must not promote its older row")
    if ev[ids["fresh-0"]][4] is None:
        out.append("the newest row of a fresh thread must be eligible")
    # W-42: things that are not actions stay off the short list, but remain in the view (fold)
    for name in ("quiet-clock", "quiet-own-mail", "quiet-own-mail-caps"):
        r = ev[ids[name]]
        if r[3] != "fold" or r[4] is not None:
            out.append(f"{name} is not an action: it must be under the fold with no rank")
    if ev[ids["quiet-call-survey"]][3] != "fold" or ev[ids["quiet-call-survey"]][4] is not None:
        out.append("the Phone app's post-call survey is not an action: fold, no rank")
    for name in ("dialer-missed-call", "dialer-voicemail", "survey-title-from-another-app"):
        if ev[ids[name]][4] is None:
            out.append(f"{name} must stay eligible: only the Phone app's survey title is quiet")
    if ev[ids["real-mail-under-quiet"]][4] is None:
        out.append("a quiet row must not retire its thread: the real mail under a newer "
                   "'me' row has to stay eligible")
    if ev[ids["me-from-another-app"]][4] is None:
        out.append("a title of 'me' is only quiet for Gmail; another app's row stays eligible")
    # no built_at -> no anchor -> events must fold rather than pass everything
    con2, _ = needs_you_fixture(schema_sql, built_at=None)
    n = con2.execute("SELECT COUNT(*) FROM v_needs_you WHERE origin='event' AND section='top'"
                     ).fetchone()[0]
    if n:
        out.append(f"with no meta.built_at no event may be on top, got {n}")
    return out


def validate_needs_you():
    print("\n[8] v_needs_you — the short list, chosen in SQL (W-8)")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    problems = needs_you_problems(schema_sql)
    check("the needs-you rule holds on the fixture", not problems, "; ".join(problems))
    # Rule 10 of AGENTS.md: a guard must be shown able to fail. Each mutation breaks one
    # clause of the rule in the view's own text, and the same assertions must notice.
    mutations = (
        ("cap raised 7 -> 9", "rk <= 7", "rk <= 9"),
        ("window widened 48 h -> 480 h", "'-48 hours'", "'-480 hours'"),
        ("unexplained_event no longer folds",
         "AND conflict_kind NOT IN ('unexplained_event', 'silent_1to1_channel')",
         "AND conflict_kind NOT IN ('silent_1to1_channel')"),
        ("silent_1to1_channel no longer folds (D-10)",
         "AND conflict_kind NOT IN ('unexplained_event', 'silent_1to1_channel')",
         "AND conflict_kind NOT IN ('unexplained_event')"),
        ("every row of a thread is eligible", "AND thread_pos = 1\n", "AND 1\n"),
        ("a dismissed newest row no longer retires its thread",
         "AND occurred_at_utc >= COALESCE(thread_newest_utc, occurred_at_utc)", ""),
        ("high no longer first", "WHEN severity IN ('critical', 'high') THEN 0 ELSE 1",
         "WHEN severity IN ('critical', 'high') THEN 1 ELSE 1"),
        # W-42: each clause of the quiet rule, broken in the view's own text
        ("the Clock app is no longer quiet", "('com.google.android.deskclock', NULL,",
         "('com.example.none', NULL,"),
        ("Gmail 'me' is no longer quiet", "('com.google.android.gm', 'me',",
         "('com.google.android.gm', 'nobody',"),
        ("a quiet row is no longer filtered from eligibility", "ELSE is_quiet = 0\n", "ELSE 1\n"),
        ("a quiet row retires its thread again",
         "AND id NOT IN (SELECT id FROM quiet_event)", ""),
        ("the Phone-app survey is no longer quiet", "('com.google.android.dialer', 'help us improve',",
         "('com.google.android.dialer', 'help us improved',"),
        ("the whole Phone app is quiet (missed calls too)",
         "('com.google.android.dialer', 'help us improve',", "('com.google.android.dialer', NULL,"),
        ("'me' is quiet in every app", "q.title_lower = lower(trim(e.title)))",
         "1)"),
    )
    for label, old, new in mutations:
        mutated = schema_sql.replace(old, new, 1)
        check(f"PLANT: {label} is caught",
              mutated != schema_sql and bool(needs_you_problems(mutated)))


# --------------------------------------------------------------------------- #
# part 4 — a row keeps its id across rebuilds (W-33): the id CHECK, by name
# --------------------------------------------------------------------------- #
ID_CONSTRAINT = "event_id_is_source_pointer"


def _id_row(store, source_row_id, row_id, tag):
    """Every NOT NULL column supplied (W-36), so a refusal can only be the id CHECK."""
    return ("INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,"
            "occurred_at_utc,dedupe_key,attention_score) VALUES (?,?,?,?,?,?,?,?,?)",
            (row_id, "sms" if store == "sms" else "eventlog", store, source_row_id,
             "x#1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", f"id-{tag}", 0.1))


def id_check_outcomes(schema_sql):
    """-> (accepted_labels_that_failed, refused_labels_that_were_not_refused_by_name)."""
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    bad_accept, bad_refuse = [], []
    for store, base in idmap.BASE.items():
        label = f"{store}: id = BASE + source_row_id"
        sql, args = _id_row(store, None if store == "gmail" else 41, base + 41, f"ok-{store}")
        try:
            con.execute(sql, args)
        except sqlite3.Error as e:
            bad_accept.append(f"{label} ({str(e)[:50]})")
        if store == "gmail":
            continue
        for delta in (-1, 1):
            label = f"{store}: id off by {delta:+d}"
            sql, args = _id_row(store, 7, base + 7 + delta, f"bad-{store}{delta}")
            try:
                con.execute(sql, args)
                bad_refuse.append(f"{label} was ACCEPTED")
            except sqlite3.IntegrityError as e:
                if ID_CONSTRAINT not in str(e):
                    bad_refuse.append(f"{label} refused by something else: {str(e)[:60]}")
    # a row in another store's range, and a gmail row that claims an upstream pointer
    sql, args = _id_row("sms", 7, idmap.BASE["funnel"] + 7, "bad-cross")
    try:
        con.execute(sql, args)
        bad_refuse.append("sms row in the funnel range was ACCEPTED")
    except sqlite3.IntegrityError as e:
        if ID_CONSTRAINT not in str(e):
            bad_refuse.append(f"cross-range refused by something else: {str(e)[:60]}")
    sql, args = _id_row("gmail", 7, idmap.BASE["gmail"] + 7, "bad-gmail-ptr")
    try:
        con.execute(sql, args)
        bad_refuse.append("gmail row with a source_row_id was ACCEPTED")
    except sqlite3.IntegrityError as e:
        if ID_CONSTRAINT not in str(e):
            bad_refuse.append(f"gmail pointer refused by something else: {str(e)[:60]}")
    con.close()
    return bad_accept, bad_refuse


def validate_ids():
    print("\n[10] a row keeps its id across rebuilds (W-33)")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    bad_accept, bad_refuse = id_check_outcomes(schema_sql)
    check("ids.BASE agrees with the schema: every store's BASE+row accepted", not bad_accept,
          "; ".join(bad_accept))
    check(f"off-by-one / cross-range / gmail-pointer rows refused BY NAME ({ID_CONSTRAINT})",
          not bad_refuse, "; ".join(bad_refuse))
    # the guard shown able to fail (rule 10): without the constraint the planted rows get in
    start = schema_sql.index("CONSTRAINT " + ID_CONSTRAINT)
    head = "CHECK (source_row_id IS NULL"
    at = schema_sql.index(head, start)
    cut = schema_sql[:at] + "CHECK (1 OR source_row_id IS NULL" + schema_sql[at + len(head):]
    _, refuse_without = id_check_outcomes(cut)
    check("PLANT: with the id CHECK deleted the off-by-one rows are not refused",
          len(refuse_without) >= 5, f"{len(refuse_without)} planted rows got through")
    # a different base on the Python side must be caught too
    saved = dict(idmap.BASE)
    try:
        idmap.BASE["sms"] += 1
        bad_accept2, _ = id_check_outcomes(schema_sql)
    finally:
        idmap.BASE.clear()
        idmap.BASE.update(saved)
    check("PLANT: a base changed in ids.py but not in schema.sql is caught", bool(bad_accept2),
          f"{len(bad_accept2)} row(s) refused")


# --------------------------------------------------------------------------- #
# part 12 — Hermes' finished debriefs (W-45): the `debrief` table, constraint by constraint
# --------------------------------------------------------------------------- #
import import_debriefs as idb  # noqa: E402  (the one definition of the id arithmetic)

DEBRIEF_COLUMNS = ("id", "kind", "slot", "debrief_date", "written_at_utc", "source_path",
                   "sections", "chars", "audio_path", "audio_sections", "audio_section_timing")
GOOD_SECTIONS = '[{"heading":"ALICE","text":"Synthetic text for BOB."}]'
GOOD_STARTS = '[{"index":0,"start_s":0.0}]'              # one section, so one start (W-52)


def debrief_row(**over):
    """A valid row with EVERY NOT NULL column supplied (W-36): whatever refuses a case built
    from this can only be the one field the case overrides."""
    row = {"kind": "catchup", "slot": "afternoon", "debrief_date": "2026-11-13",
           "written_at_utc": "2026-11-13T20:54:00Z", "source_path": "Daily/synthetic.txt",
           "sections": GOOD_SECTIONS, "chars": 23, "audio_path": None,
           "audio_sections": None, "audio_section_timing": None}
    row.update(over)
    if "id" not in over:
        row["id"] = idb.debrief_id(row["debrief_date"], row["slot"]) \
            if row["slot"] in idb.SLOT_CODE and len(row["debrief_date"]) == 10 else None
    return row


def debrief_insert(con, row):
    con.execute(f"INSERT INTO debrief ({', '.join(DEBRIEF_COLUMNS)})"
                f" VALUES ({', '.join('?' * len(DEBRIEF_COLUMNS))})",
                [row[c] for c in DEBRIEF_COLUMNS])


# (label, the field(s) that are wrong, the NAMED constraint that must refuse it)
DEBRIEF_NEGATIVES = [
    ("kind outside the enum", dict(kind="brief"), "debrief_kind_ck"),
    ("slot outside the enum", dict(slot="noon", id=20261113 * 10 + 3), "debrief_slot_ck"),
    ("a morning report in an afternoon slot",
     dict(kind="morning", slot="afternoon"), "debrief_kind_slot_ck"),
    ("a catch-up in the morning slot", dict(kind="catchup", slot="morning"), "debrief_kind_slot_ck"),
    ("a date that is not YYYY-MM-DD", dict(debrief_date="2026-11-3", id=2026113 * 10 + 2),
     "debrief_date_ck"),
    ("a day that rolls over (2026-02-30 is Mar 2 to date())", dict(debrief_date="2026-02-30"),
     "debrief_date_ck"),
    ("a month that does not exist (date() says NULL, and NULL passes a CHECK)",
     dict(debrief_date="2026-13-45"), "debrief_date_ck"),
    ("written_at_utc naive (no Z, a space)", dict(written_at_utc="2026-11-13 14:54:00"),
     "debrief_written_utc_ck"),
    ("written_at_utc at minute precision", dict(written_at_utc="2026-11-13T20:54Z"),
     "debrief_written_utc_ck"),
    ("sections that are not JSON", dict(sections="not json"), "debrief_sections_json_ck"),
    ("sections that are a JSON object, not an array", dict(sections='{"heading":"x"}'),
     "debrief_sections_json_ck"),
    ("sections that are an empty array", dict(sections="[]"), "debrief_sections_json_ck"),
    ("zero characters", dict(chars=0), "debrief_chars_ck"),
    ("an empty source_path", dict(source_path=""), "debrief_source_path_ck"),
    ("an id off by one from its key", dict(id=202611132 + 1), "debrief_id_ck"),
    ("an id built from another slot's code", dict(id=202611131), "debrief_id_ck"),
    # W-52: where each section starts in the audio
    ("a timing label the schema has not heard of",
     dict(audio_path="/a/x.ogg", audio_sections=GOOD_STARTS, audio_section_timing="exact"),
     "debrief_audio_timing_ck"),
    ("section starts with no timing label",
     dict(audio_path="/a/x.ogg", audio_sections=GOOD_STARTS), "debrief_audio_pair_ck"),
    ("a timing label with no section starts",
     dict(audio_path="/a/x.ogg", audio_section_timing="estimated_by_characters"), "debrief_audio_pair_ck"),
    ("section starts for a debrief with no audio",
     dict(audio_sections=GOOD_STARTS, audio_section_timing="estimated_by_characters"),
     "debrief_audio_sections_ck"),
    ("section starts that are not JSON",
     dict(audio_path="/a/x.ogg", audio_sections="soon", audio_section_timing="snapped_to_pause"),
     "debrief_audio_sections_ck"),
    ("section starts that are an object, not an array",
     dict(audio_path="/a/x.ogg", audio_sections='{"index":0,"start_s":0}', audio_section_timing="snapped_to_pause"),
     "debrief_audio_sections_ck"),
    ("one more start than there are sections",
     dict(audio_path="/a/x.ogg", audio_sections='[{"index":0,"start_s":0},{"index":1,"start_s":4}]',
          audio_section_timing="snapped_to_pause"), "debrief_audio_sections_ck"),
    ("no starts for sections that exist",
     dict(audio_path="/a/x.ogg", audio_sections="[]", audio_section_timing="snapped_to_pause"),
     "debrief_audio_sections_ck"),
    ("a first start that is not 0",
     dict(audio_path="/a/x.ogg", audio_sections='[{"index":0,"start_s":3.5}]', audio_section_timing="snapped_to_pause"),
     "debrief_audio_sections_ck"),
    ("a first start that is text, not a number",
     dict(audio_path="/a/x.ogg", audio_sections='[{"index":0,"start_s":"0"}]', audio_section_timing="snapped_to_pause"),
     "debrief_audio_sections_ck"),
]


def debrief_outcomes(schema_sql):
    """-> (positives refused, negatives {label: refusal message or None if ACCEPTED})."""
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    refused, outcome = [], {}
    for slot, kind in (("morning", "morning"), ("afternoon", "catchup"), ("evening", "catchup")):
        try:
            debrief_insert(con, debrief_row(kind=kind, slot=slot))
        except sqlite3.Error as e:
            refused.append(f"{kind}/{slot}: {str(e)[:60]}")
    for label, over, _ in DEBRIEF_NEGATIVES:
        # a fresh DB per case: a refusal must come from THIS row, not from an earlier one
        case = sqlite3.connect(":memory:")
        case.executescript(schema_sql)
        try:
            debrief_insert(case, debrief_row(**over))
            outcome[label] = None
        except sqlite3.IntegrityError as e:
            outcome[label] = str(e)
        finally:
            case.close()
    con.close()
    return refused, outcome


def validate_debrief():
    print("\n[12] Hermes' finished debriefs (W-45): each constraint refused BY NAME")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    refused, outcome = debrief_outcomes(schema_sql)
    check("an honest morning, afternoon and evening row are each accepted", not refused,
          "; ".join(refused))
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    try:
        debrief_insert(con, debrief_row(audio_path="/a/x.ogg", audio_sections=GOOD_STARTS,
                                        audio_section_timing="snapped_to_pause"))
        check("a row with audio, one start per section and a stated timing is accepted (W-52)", True)
    except sqlite3.Error as e:
        check("a row with audio, one start per section and a stated timing is accepted (W-52)", False, str(e)[:80])
    con.close()
    for label, _, name in DEBRIEF_NEGATIVES:
        msg = outcome[label]
        check(f"refused by {name}: {label}", msg is not None and name in msg,
              "was ACCEPTED" if msg is None else msg[:70])
    # the key is unique, and the importer's ON CONFLICT needs it to be
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    debrief_insert(con, debrief_row())
    try:
        debrief_insert(con, debrief_row(sections='[{"heading":"BOB","text":"other"}]'))
        check("a second row for the same (kind, date, slot) is refused", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("a second row for the same (kind, date, slot) is refused", "UNIQUE" in str(e), str(e)[:60])
    con.close()
    # date() of month 13 is NULL, and a CHECK that is NULL PASSES: why the schema says IS, not =
    probe = sqlite3.connect(":memory:")
    check("date() of an impossible month is NULL (so the CHECK must compare with IS, not =)",
          probe.execute("SELECT date('2026-13-45')").fetchone()[0] is None)
    check("...and `NULL = text` is NULL, which a CHECK lets through",
          probe.execute("SELECT date('2026-13-45') = '2026-13-45'").fetchone()[0] is None)
    check("...while Feb 30 is not NULL but a different day, which only a comparison catches",
          probe.execute("SELECT date('2026-02-30')").fetchone()[0] == "2026-03-02")
    probe.close()
    # rule 10: every case shown able to fail. Neutralise ONE named constraint at a time and the
    # row it exists to refuse must get in -- which also proves nothing else was refusing it.
    for label, _, name in DEBRIEF_NEGATIVES:
        marker = f"CONSTRAINT {name} CHECK ("
        if marker not in schema_sql:
            check(f"PLANT: {name} exists in schema.sql", False, "named constraint missing")
            continue
        cut = schema_sql.replace(marker, marker + "1 OR ", 1)
        _, planted = debrief_outcomes(cut)
        check(f"PLANT: without {name} this row gets in: {label}", planted[label] is None,
              "accepted" if planted[label] is None else "still refused by: " + planted[label][:60])
    # the seeded feed and the heartbeat's source name
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    seeded = con.execute("SELECT status, kind, scope FROM connection WHERE name='debriefs'").fetchone()
    check("the `debriefs` connection is seeded dead (not imported yet), as a file feed",
          seeded == ("dead", "file", "source"), str(seeded))
    con.execute("INSERT INTO ingest_run (source, started_at) VALUES ('debriefs','2026-11-14T03:05:00Z')")
    check("ingest_run accepts source 'debriefs' (the importer's heartbeat)", True)
    try:
        con.execute("INSERT INTO ingest_run (source, started_at) VALUES ('debrief','2026-11-14T03:05:00Z')")
        check("ingest_run refuses the near-miss 'debrief'", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("ingest_run refuses the near-miss 'debrief'", "source IN" in str(e), str(e)[:60])
    con.close()


# --------------------------------------------------------------------------- #
# part 12b — what a debrief asks of the reader (W-53): `debrief_ask_set` / `debrief_ask`
# --------------------------------------------------------------------------- #
ASK_SET_COLS = ("debrief_id", "text_sha256", "model", "extracted_at_utc", "ask_count")
ASK_COLS = ("ask_id", "debrief_id", "ordinal", "section_index", "quote", "kind", "prompt")
SHA = "a" * 64


def ask_set_row(**over):
    row = {"debrief_id": 202611132, "text_sha256": SHA, "model": "local-model",
           "extracted_at_utc": "2026-11-13T21:00:00Z", "ask_count": 1}
    row.update(over)
    return row


def ask_row(**over):
    row = {"ask_id": "0123456789abcdef", "debrief_id": 202611132, "ordinal": 0, "section_index": 0,
           "quote": "Synthetic question for BOB?", "kind": "reply", "prompt": "Answer BOB?"}
    row.update(over)
    return row


def _ins(con, table, cols, row):
    con.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [row[c] for c in cols])


# (label, table, the wrong field(s), the NAMED constraint that must refuse it)
ASK_NEGATIVES = [
    ("a text digest that is not 64 characters", "set", dict(text_sha256="abc"), "debrief_ask_set_sha_ck"),
    ("a text digest with a non-hex character", "set", dict(text_sha256="g" * 64), "debrief_ask_set_sha_ck"),
    ("an extraction time without the Z", "set", dict(extracted_at_utc="2026-11-13 21:00:00"),
     "debrief_ask_set_utc_ck"),
    ("a negative ask count", "set", dict(ask_count=-1), "debrief_ask_set_count_ck"),
    ("an ask id that is not 16 characters", "ask", dict(ask_id="abc"), "debrief_ask_id_ck"),
    ("an ask id with an upper-case digit", "ask", dict(ask_id="0123456789ABCDEF"), "debrief_ask_id_ck"),
    ("a kind outside the four", "ask", dict(kind="remind"), "debrief_ask_kind_ck"),
    ("a negative section index", "ask", dict(section_index=-1), "debrief_ask_section_ck"),
    ("a negative ordinal", "ask", dict(ordinal=-1), "debrief_ask_ordinal_ck"),
    ("an empty quote", "ask", dict(quote=""), "debrief_ask_quote_ck"),
    ("an empty prompt", "ask", dict(prompt=""), "debrief_ask_prompt_ck"),
]


def ask_outcomes(schema_sql):
    """-> (refusals of the good rows, {label: refusal message or None if ACCEPTED})."""
    def world():
        con = sqlite3.connect(":memory:")
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(schema_sql)
        debrief_insert(con, debrief_row())
        return con
    bad, outcome = [], {}
    con = world()
    try:
        _ins(con, "debrief_ask_set", ASK_SET_COLS, ask_set_row())
        _ins(con, "debrief_ask", ASK_COLS, ask_row())
    except sqlite3.Error as e:
        bad.append(str(e)[:60])
    con.close()
    for label, which, over, _ in ASK_NEGATIVES:
        case = world()
        try:
            if which == "ask":
                _ins(case, "debrief_ask_set", ASK_SET_COLS, ask_set_row())
                _ins(case, "debrief_ask", ASK_COLS, ask_row(**over))
            else:
                _ins(case, "debrief_ask_set", ASK_SET_COLS, ask_set_row(**over))
            outcome[label] = None
        except sqlite3.IntegrityError as e:
            outcome[label] = str(e)
        finally:
            case.close()
    return bad, outcome


def validate_debrief_asks():
    print("\n[12b] What a debrief asks of the reader (W-53): each constraint refused BY NAME")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    bad, outcome = ask_outcomes(schema_sql)
    check("an honest ask set and ask are accepted", not bad, "; ".join(bad))
    for label, _, _, name in ASK_NEGATIVES:
        msg = outcome[label]
        check(f"refused by {name}: {label}", msg is not None and name in msg,
              "was ACCEPTED" if msg is None else msg[:70])
    for label, _, _, name in ASK_NEGATIVES:
        marker = f"CONSTRAINT {name} CHECK ("
        if marker not in schema_sql:
            check(f"PLANT: {name} exists in schema.sql", False, "named constraint missing")
            continue
        _, planted = ask_outcomes(schema_sql.replace(marker, marker + "1 OR ", 1))
        check(f"PLANT: without {name} this row gets in: {label}", planted[label] is None,
              "accepted" if planted[label] is None else "still refused by: " + planted[label][:60])
    # the relationships: an ask needs its set, a set needs its debrief, and both go when the debrief goes
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(schema_sql)
    try:
        _ins(con, "debrief_ask_set", ASK_SET_COLS, ask_set_row())
        check("an ask set for a debrief that does not exist is refused", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("an ask set for a debrief that does not exist is refused", "FOREIGN KEY" in str(e), str(e)[:60])
    debrief_insert(con, debrief_row())
    _ins(con, "debrief_ask_set", ASK_SET_COLS, ask_set_row(ask_count=2))
    _ins(con, "debrief_ask", ASK_COLS, ask_row())
    try:
        _ins(con, "debrief_ask", ASK_COLS, ask_row(ordinal=1, ask_id="fedcba9876543210", debrief_id=1))
        check("an ask under a set that does not exist is refused", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("an ask under a set that does not exist is refused", "FOREIGN KEY" in str(e), str(e)[:60])
    try:
        _ins(con, "debrief_ask", ASK_COLS, ask_row(ask_id="fedcba9876543210"))
        check("two asks at one ordinal of one debrief are refused", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("two asks at one ordinal of one debrief are refused", "UNIQUE" in str(e), str(e)[:60])
    try:
        _ins(con, "debrief_ask", ASK_COLS, ask_row(ordinal=1))
        check("a repeated ask id is refused", False, "ACCEPTED")
    except sqlite3.IntegrityError as e:
        check("a repeated ask id is refused", "UNIQUE" in str(e) or "PRIMARY" in str(e), str(e)[:60])
    con.execute("DELETE FROM debrief WHERE id = 202611132")
    left = con.execute("SELECT (SELECT COUNT(*) FROM debrief_ask_set), (SELECT COUNT(*) FROM debrief_ask)").fetchone()
    check("deleting a debrief deletes its ask set and its asks (the importer relies on the cascade)",
          tuple(left) == (0, 0), str(tuple(left)))
    con.close()


# --------------------------------------------------------------------------- #
# part 12c — a repeated ask points at an EARLIER ask (W-56): `debrief_ask.repeats_ask_id`
# --------------------------------------------------------------------------- #
LINK_NAMES = ("debrief_ask_repeats_ck", "debrief_ask_repeats_earlier_ins", "debrief_ask_repeats_earlier_upd")
EARLY, LATE = "2026-11-13T09:00:00Z", "2026-11-14T09:00:00Z"
T_ID, L_ID, X_ID = "aaaaaaaaaaaaaaa1", "bbbbbbbbbbbbbbb2", "ccccccccccccccc3"


def link_world(schema_sql):
    """Two debriefs, the earlier (id from 2026-11-13) holding T_ID and the later holding L_ID and a second ask
    in the SAME later debrief. -> (con, early_id, late_id)."""
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(schema_sql)
    early = debrief_row(kind="morning", slot="morning", debrief_date="2026-11-13", written_at_utc=EARLY)
    late = debrief_row(kind="morning", slot="morning", debrief_date="2026-11-14", written_at_utc=LATE)
    for d in (early, late):
        debrief_insert(con, d)
        _ins(con, "debrief_ask_set", ASK_SET_COLS, ask_set_row(debrief_id=d["id"], ask_count=2))
    _ins(con, "debrief_ask", ASK_COLS, ask_row(ask_id=T_ID, debrief_id=early["id"]))
    _ins(con, "debrief_ask", ASK_COLS, ask_row(ask_id=X_ID, debrief_id=late["id"], ordinal=1))
    return con, early["id"], late["id"]


def link_outcomes(schema_sql):
    """-> {label: refusal message or None if ACCEPTED} for each link a repeated ask must NOT be allowed."""
    cases = {}

    def attempt(label, how):
        con, early, late = link_world(schema_sql)
        try:
            how(con, early, late)
            cases[label] = None
        except sqlite3.IntegrityError as e:
            cases[label] = str(e)
        finally:
            con.close()

    def ins(over_ask, **kw):
        return lambda con, early, late: _ins(con, "debrief_ask", ASK_COLS + ("repeats_ask_id",),
                                             {**ask_row(ask_id=L_ID, debrief_id=late), **over_ask(early, late), **kw})
    attempt("a link to an ask of the SAME debrief", ins(lambda e, l: {"repeats_ask_id": X_ID, "ordinal": 2}))
    attempt("a link to an ask of a LATER debrief",
            lambda con, early, late: _ins(con, "debrief_ask", ASK_COLS + ("repeats_ask_id",),
                                          {**ask_row(ask_id=L_ID, debrief_id=early, ordinal=1), "repeats_ask_id": X_ID}))
    attempt("a link to an ask that does not exist", ins(lambda e, l: {"repeats_ask_id": "dddddddddddddddd", "ordinal": 2}))
    attempt("a link to itself", ins(lambda e, l: {"repeats_ask_id": L_ID, "ordinal": 2}))
    attempt("a link that is not an ask id", ins(lambda e, l: {"repeats_ask_id": "T", "ordinal": 2}))
    attempt("a link UPDATEd onto a later ask",
            lambda con, early, late: con.execute("UPDATE debrief_ask SET repeats_ask_id = ? WHERE ask_id = ?", (X_ID, T_ID)))
    return cases


LINK_NEGATIVES = [
    ("a link to an ask of the SAME debrief", "debrief_ask_repeats_earlier"),
    ("a link to an ask of a LATER debrief", "debrief_ask_repeats_earlier"),
    ("a link to an ask that does not exist", "FOREIGN KEY"),
    ("a link to itself", "debrief_ask_repeats_ck"),
    ("a link that is not an ask id", "debrief_ask_repeats_ck"),
    ("a link UPDATEd onto a later ask", "debrief_ask_repeats_earlier"),
]


def validate_ask_links():
    print("\n[12c] A repeated ask points at an EARLIER ask (W-56): refused BY NAME, dropped when the twin goes")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    con, early, late = link_world(schema_sql)
    try:
        _ins(con, "debrief_ask", ASK_COLS + ("repeats_ask_id",), {**ask_row(ask_id=L_ID, debrief_id=late), "repeats_ask_id": T_ID})
        check("a link to an ask of an earlier debrief is accepted", True)
        _ins(con, "debrief_ask", ASK_COLS, ask_row(ask_id="eeeeeeeeeeeeeee5", debrief_id=late, ordinal=2))
        check("an ask with no link is accepted (NULL is the usual case)", True)
    except sqlite3.Error as e:
        check("an honest link is accepted", False, str(e)[:80])
    got = con.execute("SELECT repeats_ask_id FROM debrief_ask WHERE ask_id = ?", (L_ID,)).fetchone()
    check("the link reads back", got is not None and got[0] == T_ID, str(got))
    con.execute("DELETE FROM debrief WHERE id = ?", (early,))
    got = con.execute("SELECT repeats_ask_id FROM debrief_ask WHERE ask_id = ?", (L_ID,)).fetchone()
    check("when the twin's debrief leaves the read model the link is NULL, not dangling (ON DELETE SET NULL)",
          got is not None and got[0] is None, str(got))
    check("and the ask itself stays", con.execute("SELECT COUNT(*) FROM debrief_ask WHERE ask_id = ?", (L_ID,)).fetchone()[0] == 1)
    con.close()
    refused = link_outcomes(schema_sql)
    for label, name in LINK_NEGATIVES:
        msg = refused[label]
        check(f"refused ({name}): {label}", msg is not None and name in msg, "was ACCEPTED" if msg is None else msg[:80])
    check("every link case was walked", len(refused) == len(LINK_NEGATIVES), f"{len(refused)} of {len(LINK_NEGATIVES)}")
    # rule 10: take each guard away and the matching bad row gets in
    def without_trigger(sql, name):
        i = sql.index("CREATE TRIGGER " + name)
        j = sql.index("WHEN ", i)
        return sql[:j] + "WHEN 0 AND " + sql[j + len("WHEN "):]
    planted = {
        "debrief_ask_repeats_ck": schema_sql.replace("CONSTRAINT debrief_ask_repeats_ck CHECK (", "CONSTRAINT debrief_ask_repeats_ck CHECK (1 OR ", 1),
        "debrief_ask_repeats_earlier_ins": without_trigger(schema_sql, "debrief_ask_repeats_earlier_ins"),
        "debrief_ask_repeats_earlier_upd": without_trigger(schema_sql, "debrief_ask_repeats_earlier_upd"),
    }
    checks = {
        "debrief_ask_repeats_ck": ("a link to itself",),   # (the id-shape clause is also covered by the FOREIGN KEY: no ask can have such an id)
        "debrief_ask_repeats_earlier_ins": ("a link to an ask of the SAME debrief", "a link to an ask of a LATER debrief"),
        "debrief_ask_repeats_earlier_upd": ("a link UPDATEd onto a later ask",),
    }
    for name, sql in planted.items():
        check(f"PLANT: {name} exists in schema.sql and the plant changed it", name in schema_sql and sql != schema_sql)
        got = link_outcomes(sql)
        for label in checks[name]:
            check(f"PLANT: without {name} this gets in: {label}", got[label] is None,
                  "accepted" if got[label] is None else "still refused by: " + got[label][:60])


# --------------------------------------------------------------------------- #
# part 5 — the words on a row (W-40): display_title / display_line / label / waiting_since_utc
# --------------------------------------------------------------------------- #
import re  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

DISPLAY_BUILT_AT = "2026-11-14T18:00:00Z"
# Rule 5 of W-40 — what must never reach a person's eyes in a row's words.
#   #123 (a record number), an ISO date/stamp, a hex hash of 6+ chars that mixes digits and
#   letters (pure-letter words such as "decade" are English), the word "conflict", and a
#   snake_case identifier (the detector's kind names are the case that mattered).
OFFENDERS = (
    ("#<digits>", re.compile(r"#\d+")),
    ("ISO date or stamp", re.compile(r"\d{4}-\d{2}-\d{2}")),
    ("hex hash", re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{6,}\b")),
    ("the word conflict", re.compile(r"conflict", re.I)),
    ("snake_case", re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")),
)
TEXT_COLUMNS = ("display_title", "display_line", "label", "display_why")


def display_offenders(con, view="v_inbox"):
    """-> (rows_walked, [(row_key, column, offender_name)]). Every row, every text column.

    Counts what it WALKED, not only what it flagged (AGENTS.md rule 10: a guard that prints
    "checked 0" is a guard that is blind), and an empty view is a failure of the caller.
    """
    rows = con.execute(f"SELECT COALESCE(conflict_id, event_id) || origin, {', '.join(TEXT_COLUMNS)} "
                       f"FROM {view}").fetchall()
    bad = []
    for key, *texts in rows:
        for col, text in zip(TEXT_COLUMNS, texts):
            for name, rx in OFFENDERS:
                if text and rx.search(text):
                    bad.append((key, col, name))
    return len(rows), bad


def display_fixture(schema_sql, *, built_at=DISPLAY_BUILT_AT):
    """Every shape a row's words are chosen from. Synthetic names only."""
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(schema_sql)
    if built_at:
        con.execute("INSERT INTO meta (key, value) VALUES ('built_at', ?)", (built_at,))
    ids = {}

    def event(handle, key, source, store, title, summary, *, raw=None, utc="2026-11-14T12:00:00Z",
              thread=None, action=1, body="x"):
        rid = (idmap.event_id(store, key) if store != "gmail" else idmap.BASE["gmail"] + key)
        con.execute(
            """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
                 time_basis,channel,direction,participants,thread_key,dedupe_key,title,summary,body,raw,
                 attention_score,tier,confidence,has_action)
               VALUES (?,?,?,?,?,?,?,'utc',?,'inbound','[]',?,?,?,?,?,?,0.8,'today',0.9,?)""",
            (rid, source, store, None if store == "gmail" else key, f"x#{key}", utc, utc,
             "system" if source == "notification" else None, thread or f"th-{key}", f"d:{handle}",
             title, summary, body, json.dumps(raw) if raw is not None else None, action))
        ids[handle] = rid

    def conflict(handle, kind, detail, *, ev=None, channel=None, source=None, opened="2026-11-14T17:55:00Z"):
        con.execute(
            """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,attention_contribution,event_id,
                 connection_id,channel,source,title,detail,opened_at,opened_at_utc,time_basis)
               VALUES (?,?,?,'medium',0.5,?,2,?,?,?,?,?,?,'utc')""",
            (len(ids) + 1, f"cf:{handle}", kind, ids.get(ev) if ev else None, channel, source,
             kind.replace("_", " "), detail, opened, opened))
        ids[handle] = con.execute("SELECT last_insert_rowid()").fetchone()[0]

    # commitments: the deadline is raw.meta.due (naive America/Chicago), on the linked event
    event("c-event-1", 1001, "eventlog", "events", "Send the signed form to the school", "Send the signed form to the school",
          raw={"upstream_kind": "commitment", "meta": {"due": "2026-10-28T14:30:00"}})   # CDT -> 19:30Z
    conflict("commit-meta", "commitment_due_passed",
             "commitment #1001 due 2026-10-28T14:30:00 with no closure recorded: Send the signed form", ev="c-event-1")
    event("c-event-2", 1002, "eventlog", "events", "Call the plumber back\nabout the quote", "x",
          raw={"upstream_kind": "commitment", "meta": {}})                                 # no structured due
    conflict("commit-text", "commitment_due_passed",
             "commitment #1002 due 2026-11-12T09:05:00 with no closure recorded: Call the plumber", ev="c-event-2")
    event("c-event-3", 1003, "eventlog", "events", "Return the library book", "x",
          raw={"upstream_kind": "commitment", "meta": {"due": "2026-11-14T09:00:00"}})   # CST, 3 h before the build
    conflict("commit-hours", "commitment_due_passed", "commitment #1003 due 2026-11-14T09:00:00 with no closure recorded: x", ev="c-event-3")
    conflict("commit-bare", "commitment_due_passed", "commitment #1004 is overdue, no date given", channel="1:1")
    # the silent 1:1 channel: no person_id; the name is the text before " ("
    tail = ("(alice): active in group thread Family:1234 3d ago, but their 1:1 thread Family:99 (99 msgs) "
            "has been silent {n} — conversation almost certainly moved off SMS (RCS/iMessage). "
            "Treat their 1:1 plans as UNKNOWN, not absent.")
    conflict("silent-name", "silent_1to1_channel", "Alice Example " + tail.format(n="33d"), channel="1:1")
    conflict("silent-lower", "silent_1to1_channel", "alice example " + tail.format(n="1d"), channel="1:1")
    conflict("silent-digit", "silent_1to1_channel", "Alice 2nd " + tail.format(n="9d"), channel="1:1")
    conflict("silent-nodays", "silent_1to1_channel", "Bob Example " + tail.format(n="a while"), channel="1:1")
    conflict("silent-hash", "silent_1to1_channel", "Alice 3f9a1c77 " + tail.format(n="4d"), channel="1:1")
    # the rest of the kinds
    event("cal-1", 1005, "calendar", "events", "Dentist", "Dentist", utc="2026-11-20T15:00:00Z", action=0)
    conflict("unexplained", "unexplained_event", "calendar 'Dentist' on 2026-11-20 (one-off) with no traffic", ev="cal-1")
    conflict("correction", "correction_on_record", "#1153 corrects #1152: it was not from her", channel="1:1")
    conflict("stale", "stale_source", "sms has not reported", source="sms")
    # notifications
    app = lambda name, extra=None: {"package": "com.example.app", **({"app_name": name} if name else {}), **(extra or {})}
    # a notification's summary is the importer's "<class>: <package>" coordinate; the message is `body`
    dump = "work_comms: com.example.app"
    event("n-long", 2001, "notification", "funnel", "Alice: hello there", dump, body="See you at three",
          raw=app("Teams"), utc="2026-11-14T16:00:00Z")
    event("n-short", 2002, "notification", "funnel", "me", dump, body="Re: lunch plans\nsecond line",
          raw=app("Gmail"), utc="2026-11-14T15:00:00Z")
    event("n-noapp", 2003, "notification", "funnel", "Ping", dump, body="Body text", raw=app(None),
          utc="2026-11-14T14:00:00Z")
    event("n-empty", 2004, "notification", "funnel", "", dump, body="", raw=app("Gmail"), utc="2026-11-14T13:00:00Z")
    event("n-dump", 2005, "notification", "funnel", "Alarm", dump, body="", raw=app("Clock"), utc="2026-11-14T12:30:00Z")
    event("mail-dump", 8, "email", "gmail", "Re: the plan", "work_comms: com.example.app", utc="2026-11-13T09:00:00Z")
    event("mail", 7, "email", "gmail", "Invoice due Friday", "Please pay by Friday", utc="2026-11-13T10:00:00Z")
    event("text", 3001, "sms", "sms", "Alice Example", None, utc="2026-11-14T11:00:00Z")
    return con, ids


# (handle) -> (display_title, display_line, waiting_since_utc, label), every value spelled out
DISPLAY_EXPECT = {
    "commit-meta": ("Send the signed form to the school",
                    "Was due Wed Oct 28, 2:30 pm", "2026-10-28T19:30:00Z", "Overdue"),
    "commit-text": ("Call the plumber back about the quote",
                    "Was due Thu Nov 12, 9:05 am", "2026-11-12T15:05:00Z", "Overdue"),
    "commit-hours": ("Return the library book",
                     "Was due Sat Nov 14, 9:00 am", "2026-11-14T15:00:00Z", "Overdue"),
    "commit-bare": ("A commitment is past its due time", "Past its due time", None, "Overdue"),
    "silent-name": ("Alice Example: your texts have gone quiet",
                    "Nothing on your usual thread for 33 days — they may have moved to RCS or iMessage",
                    "2026-10-12T17:55:00Z", "Gone quiet"),
    "silent-lower": ("A text thread has gone quiet",
                     "Nothing on your usual thread for 1 day — they may have moved to RCS or iMessage",
                     "2026-11-13T17:55:00Z", "Gone quiet"),
    "silent-digit": ("A text thread has gone quiet",
                     "Nothing on your usual thread for 9 days — they may have moved to RCS or iMessage",
                     "2026-11-05T17:55:00Z", "Gone quiet"),
    "silent-nodays": ("Bob Example: your texts have gone quiet",
                      "Nothing on your usual thread for a while — they may have moved to RCS or iMessage",
                      None, "Gone quiet"),
    "silent-hash": ("A text thread has gone quiet",
                    "Nothing on your usual thread for 4 days — they may have moved to RCS or iMessage",
                    "2026-11-10T17:55:00Z", "Gone quiet"),
    "unexplained": ("Dentist", "Nothing in your messages mentions it — the plan may live somewhere else",
                    None, "Unexplained"),
    "correction": ("An earlier record was corrected", "A later note on record corrects it", None, "Correction"),
    "stale": ("Your texts may be out of date", "It has stopped reporting, so recent items may be missing",
              None, "Out of date"),
    "n-long": ("Teams: Alice: hello there", "See you at three", "2026-11-14T16:00:00Z", "Teams"),
    "n-short": ("Gmail: Re: lunch plans second line", None, "2026-11-14T15:00:00Z", "Gmail"),
    "n-noapp": ("Notification: Ping", "Body text", "2026-11-14T14:00:00Z", "Notification"),
    "n-empty": ("Gmail: new notification", None, "2026-11-14T13:00:00Z", "Gmail"),
    "n-dump": ("Clock: Alarm", None, "2026-11-14T12:30:00Z", "Clock"),
    "mail-dump": ("Re: the plan", None, "2026-11-13T09:00:00Z", "Email"),
    "mail": ("Invoice due Friday", "Please pay by Friday", "2026-11-13T10:00:00Z", "Email"),
    "text": ("Text from Alice Example", None, "2026-11-14T11:00:00Z", "Text"),
}


def display_problems(schema_sql):
    """Every way the words on a row can be wrong, as sentences. Empty = they hold."""
    out = []
    con, ids = display_fixture(schema_sql)
    by_key = {}
    for r in con.execute("SELECT conflict_id, event_id, origin, display_title, display_line, waiting_since_utc, label "
                         "FROM v_inbox"):
        by_key[(r[0] if r[2] == "conflict" else r[1], r[2])] = r[3:]
    for handle, want in DISPLAY_EXPECT.items():
        origin = "conflict" if handle.split("-")[0] in ("commit", "silent") or handle in (
            "unexplained", "correction", "stale") else "event"
        got = by_key.get((ids[handle], origin))
        if got != want:
            out.append(f"{handle}: want {want!r}, got {got!r}")
    walked, bad = display_offenders(con)
    if walked < len(DISPLAY_EXPECT) or bad:
        out.append(f"rule 5 on the fixture: walked {walked}, offenders {bad[:3]}")
    # v_needs_you carries the same words, unchanged
    same = con.execute(
        "SELECT COUNT(*) FROM v_needs_you n JOIN v_inbox i ON i.origin = n.origin "
        "AND COALESCE(i.conflict_id, i.event_id) = COALESCE(n.conflict_id, n.event_id) "
        "WHERE n.display_title IS i.display_title AND n.display_line IS i.display_line "
        "AND n.waiting_since_utc IS i.waiting_since_utc AND n.label IS i.label "
        "AND n.display_why IS i.display_why").fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM v_needs_you").fetchone()[0]
    if same != total or total < len(DISPLAY_EXPECT):
        out.append(f"v_needs_you must carry v_inbox's words: {same} of {total} rows agree")
    # W-44: the age is said once, by the row's chip (from waiting_since_utc). No line may count it,
    # with or without a build time; the same clock-free words either way.
    for built in (DISPLAY_BUILT_AT, None):
        con2, ids2 = display_fixture(schema_sql, built_at=built)
        lines = [r[0] for r in con2.execute(
            "SELECT display_line FROM v_inbox WHERE origin = 'conflict' AND label = 'Overdue'")]
        if len(lines) < 4 or any("overdue" in (ln or "").lower() for ln in lines):
            out.append(f"an overdue row's line must not repeat the age (built_at={built}): {lines}")
    return out


def dst_problems(schema_sql):
    """The SQL zone rule against zoneinfo: every 30 minutes across both transitions, 2025-2030."""
    out = []
    chicago, utc = ZoneInfo("America/Chicago"), ZoneInfo("UTC")
    con = sqlite3.connect(":memory:")
    con.executescript(schema_sql)
    con.execute("INSERT INTO meta (key, value) VALUES ('built_at', ?)", (DISPLAY_BUILT_AT,))
    want = {}
    n = 0
    for year in range(2025, 2031):
        # the second Sunday of March and the first Sunday of November
        mar = datetime(year, 3, 1)
        mar += timedelta(days=(6 - mar.weekday()) % 7 + 7)
        nov = datetime(year, 11, 1)
        nov += timedelta(days=(6 - nov.weekday()) % 7)
        stamps = []
        for base in (mar, nov):
            stamps += [base + timedelta(minutes=30 * k) for k in range(-6, 14)]   # 23:00 the day before .. 08:30
        stamps += [datetime(year, 1, 15, 12), datetime(year, 7, 15, 12)]
        for naive in stamps:
            aware = naive.replace(tzinfo=chicago)
            if aware.astimezone(utc).astimezone(chicago).replace(tzinfo=None) != naive:
                continue      # a wall-clock time that does not exist (the spring gap)
            n += 1
            local = naive.strftime("%Y-%m-%dT%H:%M:%S")
            rid = 5_000_000 + n
            con.execute(
                """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
                     time_basis,direction,participants,dedupe_key,title,body,raw,attention_score,has_action)
                   VALUES (?,'eventlog','events',?,'x#1','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','utc',
                     'inbound','[]',?,'t','b',?,0.5,0)""",
                (rid, rid, f"dst:{n}", json.dumps({"meta": {"due": local}})))
            con.execute(
                """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,event_id,title,detail,
                     opened_at,opened_at_utc,time_basis)
                   VALUES (?,?,'commitment_due_passed','medium',?,'t','d','2026-11-14T17:00:00Z','2026-11-14T17:00:00Z','utc')""",
                (n, f"dst-c:{n}", rid))
            want[con.execute("SELECT last_insert_rowid()").fetchone()[0]] = \
                aware.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    got = dict(con.execute("SELECT conflict_id, waiting_since_utc FROM v_inbox WHERE origin = 'conflict'"))
    wrong = [(k, got.get(k), w) for k, w in want.items() if got.get(k) != w]
    if len(want) < 200:
        out.append(f"the sweep must walk >= 200 instants, walked {len(want)}")
    if wrong:
        out.append(f"{len(wrong)} of {len(want)} instants differ from zoneinfo, e.g. {wrong[:2]}")
    return out, len(want)


def gate_problems(schema_sql):
    """Other people's words that trip rule 5 are withheld, not shown and not rewritten."""
    out = []
    con, ids = display_fixture(schema_sql)
    con.execute("UPDATE event SET title = 'Order #48213 shipped', summary = 'see 2026-10-28 list' WHERE id = ?",
                (ids["mail"],))                                         # title and summary both trip
    con.execute("UPDATE event SET body = 'ticket foo_bar open' WHERE id = ?", (ids["n-short"],))   # short title -> body trips
    con.execute("UPDATE event SET title = 'Pay the conflict fee' WHERE id = ?", (ids["c-event-1"],))
    walked, bad = display_offenders(con)
    if bad or walked < len(DISPLAY_EXPECT):
        out.append(f"withheld text still reached a row: walked {walked}, offenders {bad[:3]}")
    got = {r[0]: r[1:] for r in con.execute(
        "SELECT COALESCE(conflict_id, event_id) || origin, display_title, display_line FROM v_inbox")}
    want = {f"{ids['mail']}event": ("Something is waiting", None),
            f"{ids['n-short']}event": ("Gmail: new notification", None),
            f"{ids['commit-meta']}conflict": ("A commitment is past its due time",
                                               "Was due Wed Oct 28, 2:30 pm")}
    for k, w in want.items():
        if got.get(k) != w:
            out.append(f"{k}: want {w!r}, got {got.get(k)!r}")
    return out


def validate_display():
    print("\n[11] the words on a row (W-40): chosen in SQL, guarded on every row")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    problems = display_problems(schema_sql)
    check("every kind's title, line, label and waiting_since_utc are as specified", not problems, "; ".join(problems))
    con, _ = display_fixture(schema_sql)
    walked, bad = display_offenders(con)
    check(f"rule 5 guard: walked {walked} v_inbox rows x {len(TEXT_COLUMNS)} text columns, offenders {len(bad)}",
          walked >= len(DISPLAY_EXPECT) and not bad, str(bad[:3]))
    nwalked, nbad = display_offenders(needs_you_fixture(schema_sql)[0], "v_needs_you")
    check(f"rule 5 guard on the needs-you fixture: walked {nwalked} rows, offenders {len(nbad)}",
          nwalked >= 20 and not nbad, str(nbad[:3]))
    # the guard must be shown able to fail (rule 10): plant one offender of each kind in DATA ...
    # (the view itself withholds such text from email/notification/commitment rows, so the guard is
    #  also planted where the view does not gate: a text's sender name goes straight into the title)
    for label, name in (("a record number", "Order #48213"), ("an ISO stamp", "Due 2026-10-28T19:30:00"),
                        ("a hex hash", "Thread 3f9a1c77b2"), ("the word conflict", "Calendar conflict"),
                        ("a snake_case kind", "silent_1to1_channel")):
        c4, i4 = display_fixture(schema_sql)
        c4.execute("UPDATE event SET title = ? WHERE id = ?", (name, i4["text"]))
        check(f"PLANT: {label} in a text's sender is caught by the guard", bool(display_offenders(c4)[1]))
    gp = gate_problems(schema_sql)
    check("other people's words that trip rule 5 are withheld by the view, not rewritten", not gp, "; ".join(gp))
    # ... and a pure-letter English word that looks like hex is NOT an offender
    c3, i3 = display_fixture(schema_sql)
    c3.execute("UPDATE event SET title = 'A decade of facade work' WHERE id = ?", (i3["text"],))
    check("a word made only of hex letters (decade, facade) is not a hash", not display_offenders(c3)[1])
    # ... and in the VIEW's own text: each mutation leaks one forbidden thing through the words
    mutations = (
        ("a conflict's title shows its kind name", "WHEN 'correction_on_record' THEN 'An earlier record was corrected'",
         "WHEN 'correction_on_record' THEN x_kind"),
        ("a commitment line shows the raw ISO deadline",
         "CASE WHEN due_local IS NULL THEN 'Past its due time'\n          ELSE 'Was due ' ||",
         "CASE WHEN due_local IS NULL THEN 'Past its due time'\n          ELSE 'Was due ' || due_local || ' ' ||"),
        ("a commitment line counts the age again",
         "CASE WHEN due_local IS NULL THEN 'Past its due time'\n          ELSE 'Was due ' ||",
         "CASE WHEN due_local IS NULL THEN 'Past its due time'\n          ELSE '2 days overdue · Was due ' ||"),
        ("the silent title says the word conflict", "ELSE 'A text thread has gone quiet' END",
         "ELSE 'A text thread conflict' END"),
        ("a name is accepted without the strict pattern",
         "AND substr(base.x_detail, 1, instr(base.x_detail, ' (') - 1) GLOB '[A-Z]*'", ""),
        ("a short notification title is used as is", "CASE WHEN length(t1) >= 3 AND t_bad = 0 THEN t1 END,", "t1,"),
        ("a notification's line is its summary (the importer's coordinate)",
         "CASE WHEN length(t1) >= 3 AND t_bad = 0 AND length(b1) >= 1 AND b_bad = 0 THEN b1 END", "NULLIF(s1, '')"),
        ("a raw-dump summary is shown on an email", "WHEN s_is_dump = 1 OR s_bad = 1 THEN NULL", ""),
        ("the detector's clock is the silent row's waiting time",
         "THEN strftime('%Y-%m-%dT%H:%M:%SZ', x_opened_utc, '-' || silent_days || ' days') END",
         "THEN x_opened_utc END"),
    )
    for label, old, new in mutations:
        mutated = schema_sql.replace(old, new, 1)
        check(f"PLANT: {label} is caught", mutated != schema_sql and bool(display_problems(mutated)))
    for label, old, new in (
            ("a title that trips the rule is shown", "CASE WHEN t_bad = 0 THEN NULLIF(t1, '') END", "NULLIF(t1, '')"),
            ("a summary that trips the rule is shown", "WHEN s_is_dump = 1 OR s_bad = 1 THEN NULL",
             "WHEN s_is_dump = 1 THEN NULL"),
            ("a notification body that trips the rule is shown", "CASE WHEN length(b1) >= 1 AND b_bad = 0 THEN b1 END",
             "CASE WHEN length(b1) >= 1 THEN b1 END"),
            ("a linked commitment title that trips the rule is shown",
             "COALESCE(CASE WHEN evt_bad = 0 THEN NULLIF(evt1, '') END, 'A commitment is past its due time')",
             "COALESCE(NULLIF(evt1, ''), 'A commitment is past its due time')")):
        mutated = schema_sql.replace(old, new, 1)
        check(f"PLANT: {label} (the withholding gate) is caught", mutated != schema_sql and bool(gate_problems(mutated)))
    dprob, dn = dst_problems(schema_sql)
    check(f"the Chicago offset rule agrees with zoneinfo at {dn} instants around both transitions, 2025-2030",
          not dprob, "; ".join(dprob))
    for label, old, new in (("DST starts a week late", "'weekday 0', '+7 days'", "'weekday 0', '+14 days'"),
                            ("DST never ends", "'-11-01',\n                                                    'weekday 0')",
                             "'-12-31',\n                                                    'weekday 0')"),
                            ("summer offset is winter's", "THEN '+5 hours' ELSE '+6 hours'", "THEN '+6 hours' ELSE '+6 hours'")):
        mutated = schema_sql.replace(old, new, 1)
        check(f"PLANT: {label} is caught by the zoneinfo sweep",
              mutated != schema_sql and bool(dst_problems(mutated)[0]))


def guard_real_db(path):
    """W-40 rule 5 over every row of a REAL read model (a scratch build). Counts only: it never
    prints a title, a name or a body. Opened read-only. Exit 0 = no offenders over a non-empty set."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    bad_total = 0
    for view in ("v_inbox", "v_needs_you"):
        walked, bad = display_offenders(con, view)
        kinds = {}
        for _, col, name in bad:
            kinds[f"{col}/{name}"] = kinds.get(f"{col}/{name}", 0) + 1
        print(f"{view}: walked {walked} rows x {len(TEXT_COLUMNS)} text columns, offenders {len(bad)} {kinds or ''}")
        bad_total += len(bad) + (1 if walked == 0 else 0)
    return 1 if bad_total else 0


def validate_pillars():
    print("\n[12] 5-pillar life-goal constraints & projection (W-92)")
    schema_sql = open(SCHEMA, encoding="utf-8").read()
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(schema_sql)
    con.execute("INSERT INTO meta (key, value) VALUES ('built_at', '2026-11-24T20:00:00Z')")

    # Valid rows across all 5 closed pillars + honest NULL
    valid_pillars = ("faith_people", "health", "career", "creative_learning", "life_ops", None)
    for i, p in enumerate(valid_pillars, start=1):
        ps = "rule" if p is not None else None
        rid = 700_000 + i
        con.execute(
            """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
                 time_basis,direction,participants,dedupe_key,title,body,attention_score,has_action,pillar,pillar_source)
               VALUES (?,'eventlog','events',?,'x#1','2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc',
                 'inbound','[]',?,'Task','Body',0.8,1,?,?)""",
            (rid, rid, f"pil:{i}", p, ps))
    got = dict(con.execute("SELECT event_id, pillar FROM v_inbox WHERE origin = 'event'"))
    check("v_inbox projects event.pillar for all 5 pillars + NULL",
          len(got) == 6 and set(got.values()) == set(valid_pillars), str(got))
    got_ny = dict(con.execute("SELECT event_id, pillar FROM v_needs_you WHERE origin = 'event'"))
    check("v_needs_you projects event.pillar for all 5 pillars + NULL",
          got_ny == got, str(got_ny))

    # Conflict projection
    con.execute(
        """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,source,title,detail,
             opened_at,opened_at_utc,time_basis,pillar,pillar_source)
           VALUES (1,'pil-c:1','stale_source','medium','sms','stale source','sms stale',
             '2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc','life_ops','rule')""")
    cp = con.execute("SELECT pillar, pillar_source FROM v_inbox WHERE origin = 'conflict'").fetchone()
    check("v_inbox projects conflict.pillar and pillar_source", cp == ("life_ops", "rule"), str(cp))

    # Negative constraint checks (Rule 10: assert refusal by constraint name)
    neg_cases = [
        ("event_pillar_ck",
         """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
              time_basis,direction,participants,dedupe_key,title,body,attention_score,has_action,pillar,pillar_source)
            VALUES (700101,'eventlog','events',700101,'x#1','2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc',
              'inbound','[]','pil-bad:1','t','b',0.5,0,'bogus_pillar','rule')"""),
        ("event_pillar_source_ck",
         """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
              time_basis,direction,participants,dedupe_key,title,body,attention_score,has_action,pillar,pillar_source)
            VALUES (700102,'eventlog','events',700102,'x#1','2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc',
              'inbound','[]','pil-bad:2','t','b',0.5,0,'health','guessed')"""),
        ("event_pillar_pair_ck",
         """INSERT INTO event (id,source,source_store,source_row_id,body_ref,occurred_at,occurred_at_utc,
              time_basis,direction,participants,dedupe_key,title,body,attention_score,has_action,pillar,pillar_source)
            VALUES (700103,'eventlog','events',700103,'x#1','2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc',
              'inbound','[]','pil-bad:3','t','b',0.5,0,'health',NULL)"""),
        ("conflict_pillar_ck",
         """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,source,title,detail,
              opened_at,opened_at_utc,time_basis,pillar,pillar_source)
            VALUES (2,'pil-c:bad','stale_source','medium','sms','t','d',
              '2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc','other','rule')"""),
        ("conflict_pillar_pair_ck",
         """INSERT INTO conflict (upstream_row_id,dedupe_key,kind,severity,source,title,detail,
              opened_at,opened_at_utc,time_basis,pillar,pillar_source)
            VALUES (3,'pil-c:pair','stale_source','medium','sms','t','d',
              '2026-11-24T19:00:00Z','2026-11-24T19:00:00Z','utc',NULL,'rule')"""),
    ]
    for name, sql in neg_cases:
        err = ""
        try:
            con.execute(sql)
        except sqlite3.IntegrityError as exc:
            err = str(exc)
        check(f"refused by name: {name}", name in err, err[:120])

    # Debrief ask constraint check
    con.execute(
        """INSERT INTO debrief (id,kind,slot,debrief_date,written_at_utc,source_path,sections,chars)
           VALUES (202611241,'morning','morning','2026-11-24','2026-11-24T09:00:00Z','Daily/2026-11-24.md',
             '[{"heading":"Test","text":"Hello world"}]',11)""")
    con.execute(
        """INSERT INTO debrief_ask_set (debrief_id,text_sha256,model,extracted_at_utc,ask_count)
           VALUES (202611241,'0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef','m',
             '2026-11-24T09:05:00Z',1)""")
    err_ask = ""
    try:
        con.execute(
            """INSERT INTO debrief_ask (ask_id,debrief_id,ordinal,section_index,quote,kind,prompt,pillar,pillar_source)
               VALUES ('0123456789abcdef',202611241,0,0,'Hello world','do','Do hello','invalid','llm')""")
    except sqlite3.IntegrityError as exc:
        err_ask = str(exc)
    check("refused by name: debrief_ask_pillar_ck", "debrief_ask_pillar_ck" in err_ask, err_ask[:120])

    # W-96: brief_topic seeds the 5 canonical pillars in order + brief_topic_pillar_ck refuses bogus slug
    seeded_topics = con.execute(
        "SELECT slug, pillar FROM brief_topic WHERE enabled = 1 ORDER BY position ASC"
    ).fetchall()
    expected_topics = [
        ("faith_people", "faith_people"),
        ("health", "health"),
        ("career", "career"),
        ("creative_learning", "creative_learning"),
        ("life_ops", "life_ops"),
    ]
    check("brief_topic seeds the 5 canonical life-goal pillars in order (W-96)",
          seeded_topics == expected_topics, str(seeded_topics))
    err_bt = ""
    try:
        con.execute("INSERT INTO brief_topic (slug, label, pillar) VALUES ('bad_p', 'Bad', 'bogus_pillar')")
    except sqlite3.IntegrityError as exc:
        err_bt = str(exc)
    check("refused by name: brief_topic_pillar_ck", "brief_topic_pillar_ck" in err_bt, err_bt[:120])

    # Rule 10 plant: deleting event_pillar_ck lets the invalid pillar slip through
    mutated = schema_sql.replace(
        "CONSTRAINT event_pillar_ck\n    CHECK (pillar IS NULL OR pillar IN ('faith_people','health','career','creative_learning','life_ops')),",
        "")
    con_m = sqlite3.connect(":memory:")
    con_m.executescript(mutated)
    slipped = False
    try:
        con_m.execute(neg_cases[0][1])
        slipped = True
    except sqlite3.IntegrityError:
        slipped = False
    check("PLANT: deleting event_pillar_ck lets bogus pillar slip in (guard has teeth)", slipped)


def main():
    print("=" * 78)
    print("lifeos readmodel/schema.sql validation  (in-memory, synthetic ALICE/BOB only)")
    print("=" * 78)
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    validate_empty_db(con)

    con2 = sqlite3.connect(":memory:")
    con2.execute("PRAGMA foreign_keys = ON")
    con2.executescript(open(SCHEMA, encoding="utf-8").read())
    f = build_fixture(con2)
    validate_views(con2, f)
    validate_constraints(con2, f)
    validate_needs_you()
    validate_ids()
    validate_debrief()
    validate_debrief_asks()
    validate_ask_links()
    validate_display()
    validate_pillars()

    print("\n" + "=" * 78)
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s)")
        for x in FAILURES:
            print("  -", x)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--guard-db":
        sys.exit(guard_real_db(sys.argv[2]))
    sys.exit(main())
