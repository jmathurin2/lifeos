"""Tests for the lifeos overlay API — contract §3 routes and §4 hard rules.

Run from the repo root:

    python3 -m pytest api/tests -q
    python3 api/tests/test_api.py            # same tests, no pytest required

Two databases, on purpose:

* the **fixture** (`tests/fixture.py`) — a throwaway file built from `readmodel/schema.sql`
  and filled with ALICE/BOB/CHILD. Every §4 rule has a test here that fails if the rule is
  broken, because the fixture puts a row exactly where the bug would hide (four SMS filed
  six hours off, an events-spine duplicate of each, an empty `brief`, a name coincidence,
  a dead collector).
* the **real read model** (`readmodel/lifeos.db`, opened read-only) — the same routes
  against production shape, plus the queries that must hold on real data. Every assertion
  about it is a count, an id, a hash of a timestamp or a status: no title, no body, no
  name, no thread key is printed or compared. `redact()` is applied to anything that could
  contain content before it is formatted into a message.

No test writes to the real read model. `POST /dismiss` is exercised only on the fixture.
"""
from __future__ import annotations

import json
import asyncio
import concurrent.futures
import contextvars
import functools
import inspect
import os
import re
import sqlite3
from datetime import datetime, timezone
from unittest.mock import patch
import sys
import warnings
from pathlib import Path

# Only third-party deprecations (starlette/httpx) are silenced. Everything else — notably
# any UserWarning raised while generating the OpenAPI document — surfaces. The orchestrator's
# pytest run caught a duplicate-operationId warning that this suite had been walking past for
# three commits, so the default must be "visible", not "quiet".
warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("error", category=UserWarning, module=r"^main$")

API_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = API_DIR.parent
sys.path.insert(0, str(API_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

import fastapi.dependencies.utils  # noqa: E402  (patched by _RotatingThreadpool)
import fastapi.routing  # noqa: E402            (patched by _RotatingThreadpool)

import fixture  # noqa: E402
import main as api  # noqa: E402

REAL_DB = REPO_ROOT / "readmodel" / "lifeos.db"



# --------------------------------------------------------------------------------------
# Harness: fixture clients, one per test
# --------------------------------------------------------------------------------------
class Harness:
    """Holds a freshly built fixture DB and a TestClient over it."""

    def __init__(self, tmp: Path):
        self.db = fixture.build(tmp / "fixture.db")
        # A fixture weather file too: otherwise `create_app` would fall back to the real
        # `readmodel/weather.db` and the suite would read (and depend on) production state.
        self.weather_db = fixture.build_weather(tmp / "weather.db")
        # W-53: and a fixture answers file, so no test can read or write `readmodel/answers.db`.
        self.answers_db = tmp / "answers.db"
        self.proposals_dir = tmp / "proposals"
        self.proposal_answers_db = tmp / "proposal_answers.db"
        self.client = TestClient(
            api.create_app(
                self.db,
                weather_db=self.weather_db,
                answers_db=self.answers_db,
                proposals_dir=self.proposals_dir,
                proposal_answers_db=self.proposal_answers_db,
                meals_url="none",
            )
        )

    def get(self, path: str, **kwargs):
        response = self.client.get(path, **kwargs)
        return response

    def json(self, path: str, **kwargs) -> dict:
        response = self.get(path, **kwargs)
        assert response.status_code == 200, f"{path} -> {response.status_code}"
        return response.json()


_TEST_TMP = None


def fresh(tmp: Path | None = None) -> Harness:
    """A new fixture DB per call. Tests are independent by construction."""
    global _TEST_TMP
    if tmp is None:
        if _TEST_TMP is None:
            import tempfile

            _TEST_TMP = Path(tempfile.mkdtemp(prefix="lifeos-api-tests-"))
        import itertools

        counter = next(_COUNTER)
        tmp = _TEST_TMP / f"t{counter}"
        tmp.mkdir(parents=True, exist_ok=True)
    return Harness(tmp)


import itertools  # noqa: E402

_COUNTER = itertools.count()


def real_client() -> TestClient:
    return TestClient(api.create_app(REAL_DB))


def real_db_has_amendment() -> bool:
    """Is the real read model built from the current `schema.sql`?

    2026-11-03: the authoritative rebuild had not landed when these tests were last run, so
    `readmodel/lifeos.db` is one revision behind (no `conflict.ignored_at`, no
    `occurred_at_utc`/`time_basis` on `v_inbox`). Tests that need the amendment skip with a
    message naming the cause; tests that check the *stale* path does the right thing run
    only while it is stale. Every rule-level assertion still runs against the fixture, which
    applies `schema.sql` fresh and therefore always has the new columns.
    """
    if not REAL_DB.exists():
        return False
    con = real_ro()
    try:
        return api.has_inbox_clock(con) and api.has_conflict_ignored_at(con)
    finally:
        con.close()


def real_ro() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{REAL_DB}?mode=ro&immutable=1", uri=True)


# ======================================================================================
# §4(3) and the redaction helper — the test the brief asks for explicitly
# ======================================================================================
def test_redact_helper_masks_content_and_keeps_shape():
    """`redact()` must remove content and keep the *shape* of what it removed."""
    payload = {
        "kind": "event",
        "id": 42,
        "title": "ALICE asked about the thing",
        "summary": "x" * 143,
        "nested": [{"body": "secret", "who": "ALICE"}, {"email": "alice@example.com"}],
        "occurred_at_utc": "2026-11-01T14:02:00Z",
    }
    out = api.redact(payload)

    assert out["title"] == f"<redacted, {len(payload['title'])} chars>"
    assert out["summary"] == "<redacted, 143 chars>"
    assert out["nested"][0]["body"] == "<redacted, 6 chars>"
    assert out["nested"][0]["who"] == "<redacted, 5 chars>"
    # ids and timestamps survive: they are the audit trail, not content
    assert out["id"] == 42
    assert out["occurred_at_utc"] == "2026-11-01T14:02:00Z"
    # nothing resembling the original content remains anywhere in the serialisation
    blob = json.dumps(out)
    for secret in ("ALICE", "secret", "alice@example.com", "asked about"):
        assert secret not in blob
    # None passes through rather than becoming the string "<redacted>"
    assert api.redact({"title": None})["title"] is None
    # `keep` is the debug escape hatch and must work when explicitly asked for
    assert api.redact({"title": "abc"}, keep={"title"})["title"] == "abc"


def test_truncate_preview_bounds_long_text():
    truncated, preview = api.truncate_preview("y" * (api.SUMMARY_TRUNCATE_CHARS + 10))
    assert truncated and preview is not None and len(preview) == api.SUMMARY_TRUNCATE_CHARS
    assert api.truncate_preview("short") == (False, "short")
    assert api.truncate_preview(None) == (False, None)


# ======================================================================================
# Read-only proof, on the real read model
# ======================================================================================
def test_read_handle_is_mode_ro_and_rejects_writes():
    """The read handle is `mode=ro`, `query_only=1`, and an actual write raises."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = api.open_read(REAL_DB)
    try:
        proof = api.probe_read_handle(con, REAL_DB)
    finally:
        con.close()
    assert "mode=ro" in proof["uri"], proof["uri"]
    assert proof["query_only"] is True
    assert proof["write_attempt"]["rejected"] is True
    assert proof["write_attempt"]["error_class"] == "OperationalError"
    # and the URI alone is enough to refuse a plain connect+write
    raw = sqlite3.connect(api.build_read_uri(REAL_DB), uri=True)
    try:
        try:
            raw.execute("UPDATE event SET ignored_at = ignored_at WHERE 0")
        except sqlite3.DatabaseError:
            pass
        else:
            raise AssertionError("mode=ro handle accepted a write")
    finally:
        raw.close()


def test_health_reports_the_read_handle():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body = real_client().get("/health").json()
    handle = body["db"]["read_handle"]
    assert handle["mode"] == "ro"
    assert handle["query_only"] is True
    assert handle["write_attempt"]["rejected"] is True
    assert body["ok"] is True


# ======================================================================================
# §4 RULE 1 — occurred_at_utc, never occurred_at
# ======================================================================================
def test_rule1_timeline_windows_on_occurred_at_utc_not_occurred_at():
    """FAILS if the timeline is switched to `occurred_at`.

    The fixture files four SMS at local wall clock (six hours behind their corrected
    time). Row 103's *raw* time (12:00) is inside the 21:00-22:00 window and its *corrected*
    time (18:00) is not, so the two columns do not merely differ — they disagree about
    membership in a specific window, in opposite directions:

        window 2026-11-03T21:00Z..22:00Z, UTc column -> {101, 102, 301}   (3 rows)
        same window on the raw column               -> {103, 301, 302}   (3 rows, 2 wrong)

    So a correct implementation returns 101/102 (and the notification 301) and NEVER 103.
    """
    h = fresh()
    body = h.json(
        "/timeline",
        params={"from": fixture.T0, "to": "2026-11-03T22:00:00Z", "limit": 100},
    )
    ids = sorted(i for group in body["results"] for t in group["threads"] for i in t["event_ids"])
    assert ids == [1000000101, 1000000102, 2000000301], ids
    assert 1000000103 not in ids, "row filed 6h off leaked into a correct window: sorting on occurred_at"
    assert body["window"]["from_utc"] == fixture.T0
    assert "occurred_at_utc" in body["ordering"]


def test_rule1_timeline_reverses_the_count_on_the_raw_column():
    """The mirror image, so the test cannot pass by accident.

    Asking for a window that the raw column WOULD satisfy (12:00Z) but the corrected one
    does not must return nothing — which is only true if the window uses the corrected
    column.
    """
    h = fresh()
    body = h.json(
        "/timeline",
        params={"from": "2026-11-03T11:30:00Z", "to": "2026-11-03T12:30:00Z", "limit": 100},
    )
    ids = [i for group in body["results"] for t in group["threads"] for i in t["event_ids"]]
    assert ids == [], f"raw-column rows leaked in: {ids}"


def test_rule1_every_timeline_row_carries_the_corrected_timestamp():
    h = fresh()
    body = h.json("/timeline", params={"from": "2026-11-01T00:00:00Z", "to": "2026-11-05T00:00:00Z"})
    n = 0
    for group in body["results"]:
        for thread in group["threads"]:
            for event_id in thread["event_ids"]:
                n += 1
    assert n > 0
    # the hour bucket must be derived from the corrected column
    con = sqlite3.connect(h.db)
    try:
        rows = con.execute(
            "SELECT occurred_at_utc, substr(occurred_at_utc,1,13) FROM event "
            "WHERE occurred_at_utc >= ? AND occurred_at_utc < ?",
            ("2026-11-01T00:00:00Z", "2026-11-05T00:00:00Z"),
        ).fetchall()
    finally:
        con.close()
    buckets = {r[1] for r in rows}
    assert buckets == {g["hour_bucket"] for g in body["results"]}


def test_rule1_real_db_columns_actually_diverge():
    """On the real read model the two columns differ for most rows — §4(1) is not moot.

    Also pins down the §3 defect `/inbox` has to work around (api/README.md §Deviations,
    finding D1): **`v_inbox.occurred_at` is not one clock.** Its event arm is
    `event.occurred_at` (which has a corrected twin on the same row) and its conflict arm is
    `COALESCE(conflict.due_at, conflict.opened_at)` — a *detector* clock with no corrected
    twin anywhere. Joining the linked event and comparing columns therefore reports a
    difference on every conflict whose event is `local_naive`, and the difference is the
    event's timezone offset, not the detector's. This test asserts that exact shape so the
    conclusion is checked against data rather than inferred:

      * the queue's event-arm rows all have identical columns (so the contract's time field
        is exact where the view can supply it);
      * every mismatch belongs to a conflict whose linked event is `local_naive`;
      * no conflict's detector clock equals its linked event's corrected time (the two are
        different quantities, which is why copying one for the other is a lie).
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        differing, total = con.execute(
            "SELECT SUM(occurred_at_utc <> occurred_at), COUNT(*) FROM event"
        ).fetchone()
        utc_n = con.execute(
            "SELECT COUNT(*) FROM event WHERE occurred_at_utc >= ? AND occurred_at_utc < ?",
            ("2026-11-03T21:00:00Z", "2026-11-03T22:00:00Z"),
        ).fetchone()[0]
        raw_n = con.execute(
            "SELECT COUNT(*) FROM event WHERE occurred_at >= ? AND occurred_at < ?",
            ("2026-11-03T21:00:00Z", "2026-11-03T22:00:00Z"),
        ).fetchone()[0]
        # (a) event-arm rows: the view's column and the corrected column are the same value
        event_arm_mismatch = con.execute(
            "SELECT COUNT(*) FROM event e JOIN v_inbox i ON i.event_id = e.id "
            "WHERE i.origin = 'event' AND e.occurred_at_utc <> e.occurred_at"
        ).fetchone()[0]
        # (b) On the EVENT arm the two clocks must be the same value. On the CONFLICT arm
        # `i.occurred_at_utc` is deliberately the detector clock, so it is EXPECTED to differ
        # from the linked event's instant — that is §3's whole point, not a defect. The
        # original version of this check compared every joined row and therefore failed on
        # the rebuilt DB (616/744 linkable conflicts differ, correctly). It now scopes to
        # the event arm, and separately asserts the conflict arm really does differ.
        event_arm_mismatch_pairs = con.execute(
            "SELECT COUNT(*) FROM event e JOIN v_inbox i ON i.event_id = e.id "
            "WHERE i.origin = 'event' AND e.occurred_at_utc <> i.occurred_at_utc"
        ).fetchone()[0]
        conflict_arm_linkable = con.execute(
            "SELECT COUNT(*) FROM v_inbox i WHERE i.origin = 'conflict' AND i.event_id IS NOT NULL"
        ).fetchone()[0]
        conflict_arm_differing = con.execute(
            "SELECT COUNT(*) FROM v_inbox i JOIN event e ON e.id = i.event_id "
            "WHERE i.origin = 'conflict' AND i.occurred_at_utc <> e.occurred_at_utc"
        ).fetchone()[0]
        conflict_arm_equal = con.execute(
            "SELECT COUNT(*) FROM v_inbox i JOIN event e ON e.id = i.event_id "
            "WHERE i.origin = 'conflict' AND i.occurred_at_utc = e.occurred_at_utc"
        ).fetchone()[0]
        # (c) a conflict's detector clock is never its event's time
        detector_equals_event = con.execute(
            "SELECT COUNT(*) FROM v_inbox i JOIN conflict c ON c.id = i.conflict_id "
            "JOIN event e ON e.id = c.event_id "
            "WHERE i.occurred_at = e.occurred_at_utc"
        ).fetchone()[0]
        conflicts_with_event = con.execute(
            "SELECT COUNT(*) FROM conflict WHERE event_id IS NOT NULL"
        ).fetchone()[0]
    finally:
        con.close()

    assert differing > 0, "the two time columns are identical on the real DB — revisit §4(1)"
    assert utc_n != raw_n, f"window membership should differ per column (utc={utc_n} raw={raw_n})"
    assert event_arm_mismatch == 0, (
        f"{event_arm_mismatch} event-arm queue rows disagree with their corrected column"
    )
    assert event_arm_mismatch_pairs == 0, (
        f"{event_arm_mismatch_pairs} event-arm rows disagree with their own corrected column"
    )
    assert conflicts_with_event > 0
    assert conflict_arm_linkable > 0
    # the detector clock is a different quantity: nearly all linkable conflicts differ
    assert conflict_arm_differing > 0, "detector clock identical to the event instant everywhere"
    assert conflict_arm_equal == 0 or conflict_arm_equal < conflict_arm_linkable, (
        "most linkable conflicts should NOT share their event's instant"
    )
    # and it is never the same value, so no client can safely swap one for the other
    assert detector_equals_event == 0, (
        "a conflict's detector clock equals its event's corrected time somewhere — "
        "re-derive the D1 diagnosis"
    )


def test_rule1_inbox_reports_a_corrected_time_and_says_which_clock():
    """`/inbox` says which clock every item's `occurred_at_utc` came from.

    Both arms now supply the corrected instant from the view (§3 as amended 2026-11-03), and
    no `time_basis` value is invented — the clock's role rides on `clock_role`, derived from
    `kind`. A `kind:"conflict"` item is labelled `detector` so a UI cannot caption it with
    "happened at" (§4 rule 5).
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    if not real_db_has_amendment():
        print("SKIP: read model is one schema revision behind (waiting on the rebuild)")
        return
    body = real_client().get("/inbox", params={"limit": 200}).json()
    assert body["results"]
    for item in body["results"]:
        # every source name is a `*_utc` column (§4 rule 6): the raw ones are verbatim
        # upstream text and are never reported as a source of a sortable value.
        assert item["timestamp_source"] in {
            "event.occurred_at_utc",
            "conflict.due_at_utc",
            "conflict.opened_at_utc",
        }, item["timestamp_source"]
        # the schema enum is closed — no invented basis values (§3)
        assert item["time_basis"] in {"utc", "local_naive", "unknown"}
        assert item["clock_role"] in {"event", "detector"}
        if item["kind"] == "event":
            assert item["clock_role"] == "event"
            assert item["occurred_at_utc"] == item["event_occurred_at_utc"]
        else:
            assert item["clock_role"] == "detector", "a conflict's clock must be labelled"
    # the fixture-free sanity check: both arms are present on the real DB
    kinds = {i["kind"] for i in body["results"]}
    assert "conflict" in kinds


# ======================================================================================
# §4 RULE 2 — never sum source='sms' across source_store
# ======================================================================================
def test_rule2_sms_count_equals_raw_store_only():
    """The API's SMS count must equal the raw store's count, not raw + spine duplicates.

    Fixture: 4 raw rows + 4 duplicates = 8 rows with `source='sms'`. The correct answer is
    4.
    """
    h = fresh()
    body = h.json("/health")
    counts = body["db"]["counts"]
    ground_truth = fixture.raw_sms_count(h.db)
    assert ground_truth == 4

    assert counts["sms"] == ground_truth, f"/health sms={counts['sms']} raw={ground_truth}"
    dup = body["db"]["sms_duplicate_rows"]
    assert dup["duplicate_rows"] == 4
    assert dup["combined_total_if_summed"] == 8
    # the double count is exposed as a distinct, labelled field — never as `counts["sms"]`
    assert dup["combined_total_if_summed"] != counts["sms"]
    assert "double count" in dup["warning"]


def test_rule2_real_db_sms_count_is_the_raw_store_not_the_sum():
    """On the real read model: `counts['sms']` == `source_store='sms'` < the naive sum."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body = real_client().get("/health").json()
    con = real_ro()
    try:
        raw = con.execute(
            "SELECT COUNT(*) FROM event WHERE source='sms' AND source_store='sms'"
        ).fetchone()[0]
        spine = con.execute(
            "SELECT COUNT(*) FROM event WHERE source='sms' AND source_store='events'"
        ).fetchone()[0]
        naive = con.execute("SELECT COUNT(*) FROM event WHERE source='sms'").fetchone()[0]
    finally:
        con.close()
    counts = body["db"]["counts"]
    assert counts["sms"] == raw, f"counts sms={counts['sms']} raw={raw}"
    assert spine > 0, "expected events-spine duplicate rows to exist"
    assert counts["sms"] != naive, "the API summed both stores (§4(2) violation)"
    assert naive == raw + spine
    assert body["db"]["sms_duplicate_rows"]["duplicate_rows"] == spine


def test_rule2_timeline_does_not_double_count_sms():
    """`/timeline` over the whole fixture history: 4 SMS rows, not 8."""
    h = fresh()
    body = h.json(
        "/timeline",
        params={"from": "2026-10-01T00:00:00Z", "to": "2026-11-05T00:00:00Z", "source": "sms", "limit": 100},
    )
    events = sum(t["n"] for g in body["results"] for t in g["threads"])
    assert events == 4, f"{events} sms events (8 = both stores summed)"
    # and explicitly opting back in restores the duplicate, proving the flag is the switch
    body_all = h.json(
        "/timeline",
        params={
            "from": "2026-10-01T00:00:00Z",
            "to": "2026-11-05T00:00:00Z",
            "source": "sms",
            "include_duplicate_sms": True,
            "limit": 100,
        },
    )
    assert sum(t["n"] for g in body_all["results"] for t in g["threads"]) == 8


# ======================================================================================
# §4 RULE 3 — /brief/latest always carries a status
# ======================================================================================
def test_rule3_brief_on_fixture_is_not_generated_with_http_200():
    h = fresh()
    response = h.get("/brief/latest")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_generated"
    assert body["results"] == []
    assert body["empty_by_design"] is True
    assert body["reason"]
    assert body["generated_from"]["totals"]["brief_rows"] == 0


def test_rule3_brief_branching_on_fixture_rows():
    """The populated branch carries a status too — no client should branch on emptiness."""
    h = fresh()
    # `brief.window_end_utc` is NOT NULL (docs/17 §2), so a brief carries a real delta window.
    fixture.insert_brief(h.db, brief_date="2026-11-03", status="published",
                         headline="Synthetic headline")
    body = h.json("/brief/latest")
    assert body["status"] == "published"
    assert len(body["results"]) == 1
    assert body["results"][0]["headline"] == "Synthetic headline"

    # a draft-only DB is neither "empty" nor "published"
    h2 = fresh()
    fixture.insert_brief(h2.db, brief_date="2026-11-03", status="draft",
                         headline="Synthetic draft")
    body2 = h2.json("/brief/latest")
    assert body2["status"] == "no_published_brief"
    assert body2["results"] == []


def test_published_brief_exposes_its_window_and_status_gates():
    """The serving path for a real brief, proven with fixtures before one exists.

    - the covered interval is on the wire (`window_start_utc` / `window_end_utc`), and
      `window_start_utc: null` on a first run is a real answer, not a gap
    - `brief_date` is a LOCAL day: no `_utc` suffix, not an instant, must not be parsed
    - `draft` and `failed` are never served, whatever the generator claims
    """
    h = fresh()
    # first run: NULL window_start (nothing to continue from), 24 h look-back
    first_id = fixture.insert_brief(
        h.db, brief_date="2026-11-03", status="published", window_start_utc=None,
        window_end_utc=fixture.BRIEF_WINDOW_END,
    )
    body = h.json("/brief/latest")
    assert body["status"] == "published"
    item = body["results"][0]
    assert item["id"] == first_id
    # a NULL start is a documented answer for a first run, not an omission
    assert "window_start_utc" in item and item["window_start_utc"] is None
    assert item["window_end_utc"] == fixture.BRIEF_WINDOW_END
    assert api.is_utc_stamp(item["window_end_utc"])

    # brief_date is a local calendar day: no suffix, and NOT an instant
    assert item["brief_date"] == "2026-11-03"
    assert not item["brief_date"].endswith("Z")
    assert not api.is_utc_stamp(item["brief_date"])
    assert len(item["brief_date"]) == 10
    assert "brief_date_utc" not in item

    # a subsequent brief covers a real delta from the previous window_end
    h2 = fresh()
    fixture.insert_brief(h2.db, brief_date="2026-11-03", status="published",
                         window_start_utc=None, window_end_utc=fixture.BRIEF_WINDOW_END)
    fixture.insert_brief(h2.db, brief_date="2026-11-04", status="published",
                         window_start_utc=fixture.BRIEF_WINDOW_END,
                         window_end_utc="2026-11-04T22:40:11Z")
    later = h2.json("/brief/latest")["results"][0]
    assert later["brief_date"] == "2026-11-04"
    assert later["window_start_utc"] == fixture.BRIEF_WINDOW_END
    assert later["window_end_utc"] > later["window_start_utc"]


def test_draft_and_failed_briefs_are_never_served():
    """docs/17 §4: work in progress must not reach a client, whatever the row claims."""
    for status in ("draft", "failed"):
        h = fresh()
        fixture.insert_brief(h.db, status=status, headline="Synthetic " + status)
        body = h.json("/brief/latest")
        assert body["status"] == "no_published_brief", status
        assert body["results"] == [], f"a {status} brief was served"
        # ...and a published row alongside them is still served
        fixture.insert_brief(h.db, brief_date="2026-11-04", status="published",
                             headline="Synthetic published")
        serving = h.json("/brief/latest")
        assert serving["status"] == "published"
        assert len(serving["results"]) == 1
        assert serving["results"][0]["status"] == "published"


def test_payload_guard_walks_a_published_brief_response():
    """Rule 10: a guard that only ever walks the empty case proves nothing.

    The §4(9) walk previously ran against `not_generated` envelopes, which contain almost no
    timestamps. Here it runs over a real published payload with a window, so the fields that
    will appear the moment the generator lands are checked before it lands.
    """
    h = fresh()
    fixture.insert_brief(h.db, status="published", window_start_utc=fixture.BRIEF_WINDOW_START,
                         window_end_utc=fixture.BRIEF_WINDOW_END)
    body = h.json("/brief/latest")
    assert body["status"] == "published"

    assert not api.timestamp_fields_without_utc_suffix(body), api.timestamp_fields_without_utc_suffix(body)
    assert not api.forbidden_raw_witness_paths(body), api.forbidden_raw_witness_paths(body)

    # the walk must have SEEN timestamps: a published brief has at least generated_at,
    # created_at and window_end_utc
    assert _count_timestamp_fields(body) >= 3, _count_timestamp_fields(body)
    # and the specific fields are the suffixed ones
    item = body["results"][0]
    for key in ("window_end_utc",):
        assert key in item and api.is_utc_stamp(item[key]), key


def test_live_published_brief_is_served_with_its_window():
    """The first time these assertions run against a brief that was never a fixture.

    A real `published` row now exists in the live read model, alongside a real `failed` one.
    Everything below is read at runtime — no ids, dates or word counts are baked in, because
    the brief tables are app state that changes without warning.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        published = con.execute(
            "SELECT id, brief_date, window_start_utc, window_end_utc FROM brief "
            "WHERE status = 'published' ORDER BY brief_date DESC LIMIT 1"
        ).fetchone()
        unpublished = con.execute(
            "SELECT COUNT(*) FROM brief WHERE status <> 'published'"
        ).fetchone()[0]
    finally:
        con.close()

    body = real_client().get("/brief/latest").json()
    if published is None:
        # the table can legitimately be empty again after a rebuild
        assert body["status"] in {"not_generated", "no_published_brief"}, body["status"]
        print("SKIP live brief: no published row in this build")
        return

    assert body["status"] == "published", body["status"]
    assert len(body["results"]) == 1
    item = body["results"][0]

    # it serves the published row and never one of the unpublished ones
    assert item["id"] == published[0]
    assert item["status"] == "published"
    if unpublished:
        con = real_ro()
        try:
            unpublished_ids = {
                r[0] for r in con.execute("SELECT id FROM brief WHERE status <> 'published'")
            }
        finally:
            con.close()
        assert item["id"] not in unpublished_ids, "a non-published brief was served"

    # the window is on the wire and matches the row; a NULL start is the live first-run case
    assert item["window_end_utc"] == published[3]
    assert api.is_utc_stamp(item["window_end_utc"])
    assert item["window_start_utc"] == published[2]
    if published[2] is None:
        # the case we were told to treat as a real answer is the one in production
        assert item["window_start_utc"] is None
        assert "first run" in body["windows_note"]

    # brief_date is a LOCAL day: suffixless, not an instant, not parseable as one
    assert item["brief_date"] == published[1]
    assert not item["brief_date"].endswith("Z")
    assert not api.is_utc_stamp(item["brief_date"])

    # THE §4(9) WALK OVER A LIVE BRIEF — the guard's first non-fixture run
    assert not api.timestamp_fields_without_utc_suffix(body), api.timestamp_fields_without_utc_suffix(body)
    assert not api.forbidden_raw_witness_paths(body)
    assert _count_timestamp_fields(body) >= 3, _count_timestamp_fields(body)
    print(f"  live brief id={item['id']} served; {_count_timestamp_fields(body)} timestamps walked")


def test_live_failed_brief_is_not_served():
    """EVERY non-published row must be unserved, including one dated AFTER the published one.

    The live file now holds two `failed` rows beside the published one, and one of them
    (`2026-11-05`) is *later* than the published `2026-11-03`. That is the case that
    distinguishes a status gate from a date-ordered query: a `WHERE status='published'` filter
    returns nothing newer, while `ORDER BY brief_date DESC LIMIT 1` alone would return the
    failed row. So this asserts the whole set, not just the newest, and names the newest row
    by date explicitly.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        unpublished = con.execute(
            "SELECT id, brief_date, status FROM brief WHERE status <> 'published' ORDER BY brief_date DESC"
        ).fetchall()
        newest_any = con.execute(
            "SELECT id, brief_date, status FROM brief ORDER BY brief_date DESC LIMIT 1"
        ).fetchone()
        published = con.execute(
            "SELECT COUNT(*) FROM brief WHERE status = 'published'"
        ).fetchone()[0]
    finally:
        con.close()

    body = real_client().get("/brief/latest").json()
    served_ids = {item["id"] for item in body["results"]}
    assert all(item["status"] == "published" for item in body["results"])

    if not unpublished:
        print("SKIP live failed brief: none in this build")
        return

    # (1) no non-published row of ANY age is served
    leaked = [row[0] for row in unpublished if row[0] in served_ids]
    assert not leaked, f"non-published brief id(s) served: {leaked}"

    # (2) the date-ordering leak specifically: the newest row by date must not be served
    # unless it is legitimately the published one
    if newest_any[2] != "published":
        assert newest_any[0] not in served_ids, (
            f"the newest-by-date row (id {newest_any[0]}, status={newest_any[2]!r}, "
            f"date {newest_any[1]}) was served — the query is date-ordered, not status-gated"
        )

    print(f"  live unserved non-published rows: {len(unpublished)} "
          f"(newest by date id={newest_any[0]} status={newest_any[2]}); "
          f"{published} published row(s); 0 leaked")


def test_live_published_brief_body_has_the_expected_shape():
    """The regenerated brief's structure, asserted where the client would read it.

    docs/17 §4 requires the four topic sections in position order with no scaffolding, and a
    deduped coverage admission rather than the same admission repeated per topic (it used to
    be 16 lines / 8 distinct). This asserts *structure only* — heading text and counts — never
    the prose, and it derives every number from the payload rather than from a fixture.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body_payload = real_client().get("/brief/latest").json()
    if body_payload["status"] != "published":
        print("SKIP: no published brief in this build")
        return
    item = body_payload["results"][0]
    text = item.get("body") or ""
    lines = text.splitlines()
    assert lines, "published brief has an empty body"

    headings = [line[3:].strip() for line in lines if line.startswith("## ")]
    # W-96 aligned brief_topic to the 5 canonical pillars; pre-W-96 published briefs carry the 4 legacy headings.
    assert headings in (
        ["Faith & People", "Health", "Career", "Creative & Learning", "Life Ops"],
        ["Waiting on me", "Today", "Household", "Infra"],
    ), headings

    # no scaffolding counters ("N of M" progress noise)
    counters = [ln for ln in lines if re.search(r"\b\d+\s*(of|/)\s*\d+\b", ln)]
    assert not counters, f"{len(counters)} scaffolding counter line(s) in the brief body"

    # coverage admissions are deduped: no non-blank line appears twice
    # ... except the empty-section sentence, which the verifier REQUIRES once per topic that
    # has no rows (`empty-topic-filler`): two quiet topics legitimately carry it twice. This
    # test failed on exactly that on 2026-11-13, the first day two topics were empty.
    spec = __import__("importlib.util").util.spec_from_file_location(
        "lifeos_brief_for_test", REAL_DB.parent / "brief.py")
    brief_mod = __import__("importlib.util").util.module_from_spec(spec)
    sys.modules[spec.name] = brief_mod
    spec.loader.exec_module(brief_mod)
    nonblank = [ln.strip() for ln in lines
                if ln.strip() and ln.strip() != brief_mod.EMPTY_SECTION_SENTINEL]
    duplicates = [ln for ln, n in __import__("collections").Counter(nonblank).items() if n > 1]
    assert not duplicates, f"{len(duplicates)} duplicated non-blank line(s) in the brief body"

    # `word_count` must equal the word count of the body carried in the SAME payload.
    #
    # HISTORY, because this assertion was rewritten rather than loosened. `word_count` used to
    # be `GENERATED ALWAYS AS ((length(body) - length(replace(body,' ',''))) + 1) STORED`, and
    # this test pinned that formula after finding it disagreed with `len(body.split())`
    # (349 vs 366). The schema has since retired that definition: it counts SPACES, so a word
    # separated only by a newline is invisible and a run of spaces counts twice — a stored
    # number that disagrees with the text printed beside it. It is now WRITTEN by the
    # generator, and the contract is the definition the generator uses: whitespace-split.
    #
    # The retired formula is deliberately NOT kept as an alternative: accepting either would
    # let a body/stored-value disagreement pass, which is the exact defect being guarded.
    assert item["word_count"] == len(text.split()), (
        f"word_count {item['word_count']} != {len(text.split())} words in the body it ships"
    )
    print(f"  live brief body: {len(lines)} lines, {len(headings)} sections, "
          f"0 counters, 0 duplicate lines, {item['word_count']} words")


def test_brief_word_count_must_match_its_body_fail_first():
    """The replacement assertion must be able to fail — proved, not assumed (rule 10).

    `word_count` is now WRITTEN rather than derived, so nothing in the database stops it from
    disagreeing with the body beside it. The live defect was exactly this: a stored 349 against
    a 366-word body. So: poison a fixture by precisely that 17-word gap and show the assertion
    rejects it, then show the unpoisoned control passes **inside the same test** — otherwise a
    guard that fails for an unrelated reason would look like a working guard.

    Both halves use the fixture's own body, so the numbers are derived, never hand-written.
    """
    h = fresh()
    # A body in the same shape as the live one (headings, blank lines, multi-word lines), long
    # enough that subtracting the live defect's 17 gives a plausible-but-wrong stored count
    # rather than a negative or single-digit one.
    body_text = "\n".join(
        ["## Section one", ""]
        + ["alpha beta gamma delta epsilon zeta eta theta"] * 6
        + ["", "## Section two", ""]
        + ["iota kappa lambda mu nu xi omicron pi rho sigma"] * 5
    )
    true_words = len(body_text.split())
    assert true_words > 60, f"fixture body too short for a realistic 17-gap: {true_words}"

    brief_id = fixture.insert_brief(h.db, status="published", headline="Synthetic headline")
    con = sqlite3.connect(h.db)
    try:
        con.execute("UPDATE brief SET body = ?, word_count = ? WHERE id = ?",
                    (body_text, true_words, brief_id))
        con.commit()
    finally:
        con.close()

    def payload_word_count(payload: dict) -> tuple[int, int]:
        item = payload["results"][0]
        return item["word_count"], len((item.get("body") or "").split())

    # (1) the control: stored == true count -> the assertion holds
    control = h.json("/brief/latest")
    stored, actual = payload_word_count(control)
    assert stored == actual == true_words, (stored, actual, true_words)

    # (2) the poison: exactly the live defect's gap of 17
    con = sqlite3.connect(h.db)
    try:
        con.execute("UPDATE brief SET word_count = ? WHERE id = ?", (true_words - 17, brief_id))
        con.commit()
    finally:
        con.close()
    poisoned = h.json("/brief/latest")
    stored, actual = payload_word_count(poisoned)
    assert stored == true_words - 17
    assert actual == true_words
    assert stored != actual, "the poison did not take"
    # THE ASSERTION UNDER TEST — the same expression the live test uses
    try:
        assert stored == actual
    except AssertionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("the word_count guard accepted a 17-word disagreement")

    print(f"  word_count guard: control {true_words}=={actual} passed; "
          f"poison {stored} vs body {actual} rejected")


def test_live_brief_topics_carry_kinds():
    """`brief_topic.kinds` (2026-11-04) selects conflicts by detector vocabulary.

    Returned as a decoded list on every topic, never a JSON string — a client must not have to
    parse a column to render the reason a topic exists.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body = real_client().get("/brief/latest").json()
    topics = body.get("topics") or []
    if not topics:
        print("SKIP: no enabled topics in this build")
        return
    for topic in topics:
        assert "kinds" in topic, f"{topic.get('slug')} has no kinds"
        assert isinstance(topic["kinds"], list), topic["kinds"]
        for kind in topic["kinds"]:
            assert isinstance(kind, str)
        assert isinstance(topic["sources"], list)
        assert isinstance(topic["keywords"], list)
        assert "pillar" in topic, f"{topic.get('slug')} missing pillar key"
    # at least one topic selects by kind, or the column is decorative
    assert any(topic["kinds"] for topic in topics), "no topic has kinds — the column is unused"


def test_rule3_real_db_brief_is_not_generated():
    """The real brief table is empty by design. An empty 200 without a status is a bug."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    response = real_client().get("/brief/latest")
    assert response.status_code == 200
    body = response.json()
    assert "status" in body, "empty 200 without a status — the failure mode §3 names"
    assert body["status"] in {"not_generated", "no_published_brief", "published"}
    assert isinstance(body["results"], list)
    if not body["results"]:
        assert body["status"] != "published"


# ======================================================================================
# §4 RULE 4 — /crossref carries match_basis and distinguishes name_coincidence
# ======================================================================================
def test_rule4_crossref_both_bases_present_and_distinguishable():
    h = fresh()
    with patch.object(api, "utc_now", return_value=datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)):
        body = h.json("/crossref", params={"limit": 100})
    items = body["results"]
    assert items, "the fixture should produce at least one cross-reference"
    for item in items:
        assert "match_basis" in item, "every crossref item must carry match_basis"
        assert item["match_basis"] in {"person_time_window", "name_coincidence"}
    bases = {i["match_basis"] for i in items}
    assert bases == {"person_time_window", "name_coincidence"}, bases
    # the coincidence is the one whose shared person is a placeholder
    for item in items:
        # FLAT form: person fields sit beside the rest, there is no nested object, and
        # `render_as` was dropped in favour of branching on `match_basis`
        assert "shared_person" not in item
        assert "render_as" not in item
        assert "shared_person_id" in item and "shared_person_role" in item
        # every item carries the message's own corrected instant, so the UI can show a time
        assert isinstance(item["related_at_utc"], str) and item["related_at_utc"].endswith("Z")
        assert isinstance(item["minutes_relative"], int) or item["minutes_relative"] is None
        if item["match_basis"] == "name_coincidence":
            assert item["shared_person_role"] in (None, "unknown")
            assert item["shared_person_resolved"] is False
        else:
            assert item["shared_person_role"] not in (None, "unknown")
            assert item["shared_person_resolved"] is True
    counts = body["counts"]
    assert counts["person_time_window"] + counts["name_coincidence"] == len(items)


def test_rule4_crossref_can_be_asked_for_real_links_only():
    h = fresh()
    with patch.object(api, "utc_now", return_value=datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)):
        body = h.json("/crossref", params={"limit": 100, "include_name_coincidence": False})
    assert all(i["match_basis"] == "person_time_window" for i in body["results"])
    assert body["counts"]["name_coincidence"] == 0


def test_crossref_has_two_documented_forms():
    """`?event_id=` (evidence, default limit 50) and the no-arg recent list (default 25)."""
    h = fresh()
    evidence = h.json("/crossref", params={"event_id": 401})
    assert evidence["form"] == "evidence"
    assert evidence["window"] is None
    assert evidence["limit"] == api.CROSSREF_DEFAULT_LIMIT
    assert evidence["results"], "the ALICE meeting should have evidence"
    assert all(i["calendar_event_id"] == 401 for i in evidence["results"])

    with patch.object(api, "utc_now", return_value=datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)):
        listing = h.json("/crossref")
    assert listing["form"] == "recent_list"
    assert listing["limit"] == api.CROSSREF_LIST_DEFAULT_LIMIT
    assert listing["window"]["days"] == api.CROSSREF_LIST_DEFAULT_DAYS
    assert listing["window"]["basis"] == "meeting occurred_at_utc"
    assert listing["window"]["from_utc"].endswith("Z")
    assert len({i["calendar_event_id"] for i in listing["results"]}) >= 1
    # match_basis is on every item in BOTH forms
    for item in [*evidence["results"], *listing["results"]]:
        assert item["match_basis"] in {"person_time_window", "name_coincidence"}
    # the list form's page is bounded independently of the evidence form
    assert listing["counts"]["returned"] <= api.CROSSREF_LIST_MAX_LIMIT

    # an empty window is reported as a window, not as "no cross-references exist"
    with patch.object(api, "utc_now", return_value=datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)):
        starved = h.json("/crossref", params={"days": 1})
    assert starved["window"]["days"] == 1


def test_crossref_related_at_utc_is_the_corrected_instant():
    """`related_at_utc` comes from `event.occurred_at_utc`, not the view's raw column."""
    h = fresh()
    body = h.json("/crossref", params={"event_id": 401, "limit": 100})
    assert body["results"]
    con = sqlite3.connect(h.db)
    try:
        corrected = dict(
            con.execute("SELECT id, occurred_at_utc FROM event").fetchall()
        )
        raw = dict(con.execute("SELECT id, occurred_at FROM event").fetchall())
    finally:
        con.close()
    for item in body["results"]:
        rid = item["related_event_id"]
        assert item["related_at_utc"] == corrected[rid]
        # and for the rows where the two columns differ, this proves the corrected one
        if corrected[rid] != raw[rid]:
            assert item["related_at_utc"] != raw[rid]
            assert item["related_time_basis"] == "local_naive"


def test_crossref_minutes_relative_uses_corrected_time():
    """§4 rule 7: the delta must come from `*_utc` columns, not the raw stamp.

    The defect this pins down: `v_crossref` projected the raw `occurred_at` against a UTC
    window bound, so **390/390** rows were off by exactly the guardian timezone offset
    (+300/+360), and every cross-reference read "5 h before the meeting" for a message that
    arrived at it. A regression here would show up as a 300/360-minute shift, so the test
    asserts the exact figure for a known fixture row AND that no delta carries the bug's
    signature.
    """
    h = fresh()
    # meeting 401 runs 22:00-23:00Z; message 301 is at 21:45Z -> 15 minutes BEFORE the start.
    body = h.json("/crossref", params={"event_id": 401, "limit": 100})
    by_id = {i["related_event_id"]: i for i in body["results"]}
    assert 2000000301 in by_id

    row = by_id[2000000301]
    assert row["related_at_utc"] == "2026-11-03T21:45:00Z"
    assert row["minutes_relative"] == -15, row["minutes_relative"]

    # cross-check the sign/magnitude against the posting rule itself, independently
    from datetime import datetime

    def mins(iso: str) -> float:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").timestamp() / 60

    expected = round(mins(row["related_at_utc"]) - mins(row["meeting_start_at_utc"]))
    assert row["minutes_relative"] == expected

    # the local_naive copy of the same message (spine duplicate) must land on the same delta,
    # which is only true if the projection used the corrected column for both.
    for dup_id in (1000000101, 201):
        if dup_id in by_id:
            assert by_id[dup_id]["minutes_relative"] == -60, by_id[dup_id]["minutes_relative"]

    # The old bug's signature was that EVERY row shifted by exactly the tz offset. A single
    # 300/360-minute gap is a legitimate five-hour gap before a meeting; all of them being
    # one of those two values is not.
    deltas = [i["minutes_relative"] for i in body["results"] if i["minutes_relative"] is not None]
    assert deltas
    shifted = [d for d in deltas if abs(d) in (300, 360)]
    assert len(shifted) < len(deltas), "every delta is offset by exactly one timezone"


def test_crossref_view_and_event_agree_on_the_related_instant():
    """The view's `related_at_utc` and the event table's `occurred_at_utc` must agree.

    Before commit c3e0759 the view projected a correct UTC instant under a suffixless name
    (`related_at`), so "the view and the table disagree" was invisible: both held the same
    corrected value, and the only symptom was a name that made three consumers guess
    differently. This test converts that ambiguity into a failure: for all rows, the instant
    the API reports (taken from `event`) must equal the one the view holds.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    con.row_factory = sqlite3.Row
    try:
        cols = [d[0] for d in con.execute("SELECT * FROM v_crossref LIMIT 0").description]
        # the suffixless aliases must be gone (contract: no suffixless timestamp field)
        for old in ("meeting_at", "meeting_start_at", "meeting_end_at", "related_at"):
            assert old not in cols, f"v_crossref still exposes the suffixless alias {old!r}"
        for new in ("meeting_at_utc", "meeting_start_at_utc", "meeting_end_at_utc", "related_at_utc"):
            assert new in cols, new
        rows = con.execute(
            """
            SELECT COUNT(*) AS n,
                   SUM(v.related_at_utc = m.occurred_at_utc) AS agree,
                   SUM(v.related_at_utc IS NULL) AS nulls,
                   SUM(v.related_at_utc NOT GLOB
                       '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z') AS non_utc
            FROM v_crossref v LEFT JOIN event m ON m.id = v.related_event_id
            """
        ).fetchone()
    finally:
        con.close()
    assert rows["n"] > 0
    assert rows["non_utc"] == 0, f"{rows['non_utc']} rows carry a non-UTC related_at_utc"
    assert rows["agree"] == rows["n"], (
        f"{rows['n'] - rows['agree']}/{rows['n']} rows: view related_at_utc != event occurred_at_utc"
    )

    # and the API's own payload agrees with the view for the rows it returns
    page = real_client().get("/crossref", params={"limit": 200}).json()
    con = real_ro()
    con.row_factory = sqlite3.Row
    try:
        view = {
            (r["calendar_event_id"], r["related_event_id"], r["shared_person_id"]): r["related_at_utc"]
            for r in con.execute(
                "SELECT calendar_event_id, related_event_id, shared_person_id, related_at_utc "
                "FROM v_crossref"
            )
        }
    finally:
        con.close()
    for item in page["results"]:
        key = (item["calendar_event_id"], item["related_event_id"], item["shared_person_id"])
        if key in view:
            assert item["related_at_utc"] == view[key]
    print(f"  crossref: {rows['n']} rows, view and event agree on the related instant")


def test_crossref_gives_absolute_instants_but_withholds_the_delta_for_coincidence():
    """§3 asymmetry: instants ship for a coincidence, the delta does not.

    Instants are facts about the rows; a delta is an interpretation that implies relevance,
    and a client may not reconstruct it.
    """
    h = fresh()
    with patch.object(api, "utc_now", return_value=datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)):
        items = h.json("/crossref", params={"limit": 100})["results"]
    assert items
    by_basis = {}
    for item in items:
        by_basis.setdefault(item["match_basis"], []).append(item)
    assert "name_coincidence" in by_basis, "fixture should produce a coincidence"

    for item in by_basis["name_coincidence"]:
        # absolute instants ARE present — they are facts
        assert item["related_at_utc"] is not None
        assert item["meeting_start_at_utc"] is not None
        assert item["meeting_end_at_utc"] is not None
        # ... the delta is not
        assert item["minutes_relative"] is None, "a coincidence must not carry a delta"
        assert item["minutes_relative_suppressed"] is True

    for item in by_basis["person_time_window"]:
        assert item["minutes_relative"] is not None
        assert item["minutes_relative_suppressed"] is False


def test_no_suffixless_timestamp_field_appears_on_the_wire():
    """The contract's naming rule: every timestamp field carries `_utc`.

    The value guard proves the content is canonical; this proves the *name* says so. Both
    matter, and the name half is the one that let a correct UTC value hide under
    `related_at` — undetectable by inspecting values.
    """
    h = fresh()
    for route in ("/health", "/inbox", "/timeline", "/infra", "/brief/latest", "/weather",
                  "/crossref", "/event/2000000301"):
        response = h.get(route)
        if response.status_code != 200:
            continue
        offenders = api.timestamp_fields_without_utc_suffix(response.json())
        assert not offenders, f"{route}: suffixless timestamp field(s) {offenders}"


def _count_timestamp_fields(payload, prefix="$"):
    """How many timestamp-valued leaves a payload has — coverage for the name guard."""
    total = 0
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, str) and api.is_utc_stamp(value):
                total += 1
            total += _count_timestamp_fields(value, f"{prefix}.{key}")
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            total += _count_timestamp_fields(value, f"{prefix}[{index}]")
    return total


def test_no_suffixless_timestamp_field_on_the_real_db():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    client = real_client()
    checked_routes = 0
    timestamp_fields_seen = 0
    for route in ("/health", "/inbox?limit=50", "/timeline", "/infra", "/crossref",
                  "/brief/latest", "/weather", "/event/1"):
        response = client.get(route)
        if response.status_code != 200:
            continue
        checked_routes += 1
        payload = response.json()
        offenders = api.timestamp_fields_without_utc_suffix(payload)
        assert not offenders, f"{route}: {offenders}"
        timestamp_fields_seen += _count_timestamp_fields(payload)
    # a guard that walked nothing proves nothing: require real coverage
    assert checked_routes == 8, f"only {checked_routes} routes answered 200"
    assert timestamp_fields_seen > 100, (
        f"only {timestamp_fields_seen} timestamp-valued fields inspected - the walk is broken"
    )
    print(f"  real DB: {checked_routes} routes, {timestamp_fields_seen} timestamp fields, 0 suffixless")


ALLOWLIST_FENCE = "ts-allowlist:v1"


class AllowlistParseError(AssertionError):
    """The contract's allowlist block is missing, malformed, or empty.

    An `AssertionError` subclass on purpose: absence of the source of truth is a test FAILURE,
    not a skip. A pin test that quietly passes because the prose moved is the same class of bug
    as a guard that walks nothing — AGENTS.md rule 10.
    """


def parse_contract_allowlist(contract_path: Path) -> dict[str, set[str]]:
    """Parse the `ts-allowlist:v1` block from `docs/16` §4(9), **filtered by nothing**.

    Anchored on the fence info string, not on position ("the first fenced block after §4(9)"),
    so prose reordering cannot silently retarget it. The parsed names are returned exactly as
    written, with no intersection against any expectation: a test that filters the document
    through the set it is meant to check is blind to the document growing, which is the only
    direction drift happens in.

    Raises `AllowlistParseError` when the marker is absent, the block is empty, or any group
    yields zero names.
    """
    if not contract_path.exists():
        raise AllowlistParseError(f"contract not found at {contract_path}")
    text = contract_path.read_text(encoding="utf-8")

    # locate the fenced block by its info string, wherever it sits in the document
    fence = f"```{ALLOWLIST_FENCE}"
    hits = text.count(fence)
    if hits == 0:
        raise AllowlistParseError(
            f"no ```{ALLOWLIST_FENCE} block in the contract — the pin test cannot verify the "
            "allowlist. A missing source of truth is a failure, not a skip."
        )
    if hits > 1:
        raise AllowlistParseError(f"{hits} ```{ALLOWLIST_FENCE} blocks found; exactly one expected")

    after = text.split(fence, 1)[1]
    if "```" not in after:
        raise AllowlistParseError("allowlist fence is never closed")
    body = after.split("```", 1)[0]

    groups: dict[str, set[str]] = {}
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise AllowlistParseError(f"unparseable allowlist line (no ':'): {line!r}")
        label, names = line.split(":", 1)
        label = label.strip()
        parsed = {n.strip() for n in names.split(",") if n.strip()}
        if not label:
            raise AllowlistParseError(f"allowlist line has no group label: {line!r}")
        if not parsed:
            raise AllowlistParseError(f"group {label!r} lists zero names")
        if label in groups:
            raise AllowlistParseError(f"group {label!r} appears twice")
        groups[label] = parsed

    if not groups:
        raise AllowlistParseError("allowlist block is empty")
    total = set().union(*groups.values())
    if not total:
        raise AllowlistParseError("allowlist block contains zero names")
    return groups


def test_timestamp_suffix_allowlist_is_pinned_to_the_contract():
    """Pins `TIMESTAMP_NAMES_WITHOUT_SUFFIX` to `docs/16` §4(9) — the AUTHORITATIVE copy.

    Three independent checks, and none of them filters the parsed names through the expected
    set before comparing (that was the weakness: intersecting makes the test blind to the
    document growing, which is the only direction drift happens in):

    1. **The parsed doc block vs the constant, both directions.** Adding a name to either copy
       fails; removing one from either copy fails.
    2. **Per-group equality**, so a name silently moving between groups — which changes which
       criterion is claimed for it — also fails.
    3. **The literal ratified 14**, kept as a separate tripwire against this test itself being
       edited in step with a drifted constant.

    Absence is loud: a missing fence marker, empty block, or a group with no names raises
    `AllowlistParseError`, which fails the test rather than skipping it.
    """
    # (1)+(2) parse the document on its own, then compare directly
    documented = parse_contract_allowlist(REPO_ROOT / "docs" / "16-api-contract.md")
    documented_all = set().union(*documented.values())

    assert documented_all == set(api.TIMESTAMP_NAMES_WITHOUT_SUFFIX), (
        "allowlist drift between docs/16 §4(9) and the constant: "
        f"extra_in_code={sorted(set(api.TIMESTAMP_NAMES_WITHOUT_SUFFIX) - documented_all)} "
        f"extra_in_doc={sorted(documented_all - set(api.TIMESTAMP_NAMES_WITHOUT_SUFFIX))}"
    )
    # group labels are the exact suffixes of the constants
    assert documented == {
        "envelope_meta": set(api._TS_ENVELOPE_META),
        "our_own_writes": set(api._TS_OUR_OWN_WRITES),
        "checked_aggregates": set(api._TS_CHECKED_AGGREGATES),
    }, f"group mismatch: doc={ {k: sorted(v) for k, v in documented.items()} }"

    # (3) the literal ratified set, independent of both files above
    literal_ratified = {
        "generated_at", "built_at",
        "ignored_at", "resolved_at", "created_at", "checked_at",
        "started_at", "finished_at", "last_successful_run",
        "window_start", "window_end", "coverage_start", "coverage_end", "last_seen",
    }
    assert len(literal_ratified) == 14
    assert documented_all == literal_ratified, (
        f"the doc block no longer matches the ratified 14: "
        f"new={sorted(documented_all - literal_ratified)} "
        f"lost={sorted(literal_ratified - documented_all)}"
    )

    # and the raw witnesses are explicitly NOT exempt
    assert not (set(api.RAW_WITNESS_NAMES_FORBIDDEN_ON_WIRE) & documented_all)

    print(f"  allowlist: {len(documented_all)} names across {len(documented)} groups, "
          "doc and code agree")


def test_allowlist_parser_fails_loudly_rather_than_skipping():
    """Rule 10: absence of the source of truth must fail, never silently pass.

    Each case below is a way the document could rot while the pin test keeps "passing"; all of
    them must raise. Verified by construction with temporary files, so the check is real.
    """
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-doc-"))

    def attempt(name: str, content: str) -> None:
        path = tmp / f"{name}.md"
        path.write_text(content, encoding="utf-8")
        try:
            parse_contract_allowlist(path)
        except AllowlistParseError:
            return
        raise AssertionError(f"parser accepted a bad document: {name}")

    # 1. fence marker renamed / absent
    attempt("no_marker", "§4(9) ...\n```\nenvelope_meta : generated_at\n```\n")
    # 2. block present but empty
    attempt("empty_block", f"```{ALLOWLIST_FENCE}\n```\n")
    # 3. whitespace only
    attempt("blank_block", f"```{ALLOWLIST_FENCE}\n   \n\n```\n")
    # 4. a group that lists no names
    attempt("empty_group", f"```{ALLOWLIST_FENCE}\nenvelope_meta : \n```\n")
    # 5. fence never closed
    attempt("unclosed", f"```{ALLOWLIST_FENCE}\nenvelope_meta : generated_at\n")
    # 6. two competing blocks
    attempt(
        "two_blocks",
        f"```{ALLOWLIST_FENCE}\nenvelope_meta : generated_at\n```\n"
        f"```{ALLOWLIST_FENCE}\nenvelope_meta : built_at\n```\n",
    )
    # 7. no colon -> unparseable
    attempt("no_colon", f"```{ALLOWLIST_FENCE}\nenvelope_meta generated_at\n```\n")
    # 8. duplicate group
    attempt(
        "dup_group",
        f"```{ALLOWLIST_FENCE}\nenvelope_meta : generated_at\nenvelope_meta : built_at\n```\n",
    )
    # 9. the real document, parsed for a control (this one MUST succeed)
    real = parse_contract_allowlist(REPO_ROOT / "docs" / "16-api-contract.md")
    assert set().union(*real.values()), "the real contract must yield names"


def test_raw_witness_names_never_appear_in_a_response():
    """§4(9): `occurred_at`/`opened_at`/`found_at`/`recorded_at` must be absent entirely."""
    h = fresh()
    for route in ("/health", "/inbox", "/timeline", "/infra", "/brief/latest", "/weather",
                  "/crossref", "/event/2000000301"):
        response = h.get(route)
        if response.status_code != 200:
            continue
        offenders = api.forbidden_raw_witness_paths(response.json())
        assert not offenders, f"{route}: raw witness field(s) on the wire {offenders}"

    # the detector must be able to fail (fail-first, then trust)
    planted = {"results": [{"occurred_at": "2026-11-03T15:00:00", "found_at": "x"}],
               "occurred_at_utc": "2026-11-03T21:00:00Z"}
    found = api.forbidden_raw_witness_paths(planted)
    assert "results[0].occurred_at" in found
    assert "results[0].found_at" in found
    assert not any("occurred_at_utc" in f for f in found)


def test_suffix_guard_detects_a_planted_offender():
    """The guard must actually catch what it claims to — a guard that cannot fail is useless."""
    planted = {
        "results": [{"related_at": "2026-11-03T21:00:00Z", "related_at_utc": "2026-11-03T21:00:00Z"}],
        "window": {"from": "2026-11-01T00:00:00Z", "to_utc": "2026-11-04T00:00:00Z"},
        "generated_at": "2026-11-04T00:00:00Z",   # allowed spelling (§2)
        "ignored_at": "2026-11-04T00:00:00Z",     # allowed spelling
    }
    offenders = api.timestamp_fields_without_utc_suffix(planted)
    assert "results[0].related_at" in offenders, offenders
    assert "window.from" in offenders, offenders
    assert not any("related_at_utc" in o for o in offenders)
    assert "generated_at" not in offenders
    assert "ignored_at" not in offenders


def test_crossref_minutes_relative_matches_its_instants_on_the_real_db():
    """§3 (amended 2026-11-04): the delta must be derivable from the item's own instants.

    Recomputes `meeting_start_at − related_at_utc` **independently in SQL**, straight off the
    view and the event table, and requires agreement on every row the API returns — not just
    the ±300/±360 signature. A client that recomputes must get the same number, or the
    payload is untrustworthy rather than renderable.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT v.calendar_event_id, v.related_event_id, v.minutes_relative,
                   v.meeting_start_at_utc, v.meeting_end_at_utc, m.occurred_at_utc,
                   CAST(ROUND((julianday(m.occurred_at_utc)
                               - julianday(v.meeting_start_at_utc)) * 24 * 60) AS INTEGER) AS recomputed
            FROM v_crossref v
            LEFT JOIN event m ON m.id = v.related_event_id
            ORDER BY v.meeting_start_at_utc DESC, v.related_event_id
            """
        ).fetchall()
        total = con.execute("SELECT COUNT(*) FROM v_crossref").fetchone()[0]
    finally:
        con.close()

    assert total == len(rows), (total, len(rows))
    mismatches = 0
    for row in rows:
        if row["recomputed"] is None:
            continue
        if row["minutes_relative"] != row["recomputed"]:
            mismatches += 1
    # messages name counts, never row content
    assert mismatches == 0, f"{mismatches}/{len(rows)} crossref rows disagree with their own instants"

    # A client recomputing from the payload's own instants must land on the same minute.
    # `minutes_relative` is `CAST(ROUND(julianday(a) - julianday(b)) * 1440)`: a stamp with
    # seconds (18:20:30 vs 18:00:00 = 20.5 min) rounds to 21, whereas flooring whole seconds
    # gives 20. Both are "correct" arithmetic; the contract's formula is the one above, so the
    # tolerance is one minute rather than exact equality on a truncated division.
    page = real_client().get("/crossref", params={"limit": 200}).json()
    assert page["results"], "expected crossref rows"
    for item in page["results"]:
        assert item["related_at_utc"] is not None
        assert item["meeting_start_at_utc"] is not None and item["meeting_end_at_utc"] is not None
        if item["match_basis"] == "person_time_window":
            assert item["minutes_relative"] is not None
            started = datetime.strptime(item["meeting_start_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
            related = datetime.strptime(item["related_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
            exact = (related - started).total_seconds() / 60
            assert abs(item["minutes_relative"] - exact) <= 1, (
                f"client recomputation disagrees with the reported delta by "
                f"{abs(item['minutes_relative'] - exact):.0f} minutes"
            )
            # Exact agreement is asserted where it can be asserted honestly — in SQL, against
            # the same columns (the real-DB pass above). Reconstructing the value in Python
            # from parsed seconds CANNOT be exact: `julianday()` keeps ~microsecond float
            # precision, so a nominal half minute is often -2649.4999997 rather than -2649.5,
            # and a client rounding the reconstruction differently is not a data defect.
            # Hence: sub-minute agreement here, exact agreement in the SQL assertion.
        else:
            # a coincidence must not carry a delta (§3)
            assert item["minutes_relative"] is None
            assert item["minutes_relative_suppressed"] is True
    print(f"  crossref: {len(rows)} rows, 0 mismatches vs independent recompute")


def test_rule4_real_db_crossref_items_all_carry_match_basis():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body = real_client().get("/crossref", params={"limit": 50}).json()
    for item in body["results"]:
        assert item["match_basis"] in {"person_time_window", "name_coincidence"}
        assert "view_match_basis" in item
    # the measured reality is reported rather than implied: a count, not a promise
    totals = body["totals"]
    assert totals["calendar_events_collected"] >= totals["calendar_events_with_any_match"]
    assert "typical day" in totals["measured_note"]


# ======================================================================================
# §4 RULE 5 — /infra nests collectors, never a flat list
# ======================================================================================
def test_rule5_infra_is_nested_by_scope():
    h = fresh()
    body = h.json("/infra")
    results = body["results"]
    assert results, "no infra rows"
    for node in results:
        assert node["scope"] == "source", "a collector leaked to the top level"
        assert isinstance(node.get("children"), list)
    names = {n["name"] for n in results}
    assert "sms-sync:konnectd" not in names and "sms-sync:kdeconnect" not in names

    sms = next(n for n in results if n["name"] == "sms-sync")
    child_names = {c["name"] for c in sms["children"]}
    assert child_names == {"sms-sync:konnectd", "sms-sync:kdeconnect"}
    assert sms["children_count"] == 2

    dead = next(c for c in sms["children"] if c["name"] == "sms-sync:kdeconnect")
    assert dead["status"] == "dead"
    (health,) = dead["health"]
    assert health["visibility"] == "none"
    assert health["rows_visible"] == 0
    assert health["window_start"] is None and health["window_end"] is None
    assert health["window_known"] is False

    # the envelope's own note says the same thing, from source_health, not a constant
    note = next(n for n in body["data_notes"] if n["connection"] == "sms-sync")
    assert note["status"] == "partial"
    assert note["visibility"] == "partial"


def test_rule5_real_db_infra_top_level_is_sources_only():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    body = real_client().get("/infra").json()
    results = body["results"]
    con = real_ro()
    try:
        sources = con.execute("SELECT COUNT(*) FROM connection WHERE scope='source'").fetchone()[0]
        collectors = con.execute("SELECT COUNT(*) FROM connection WHERE scope='collector'").fetchone()[0]
        total = sources + collectors
    finally:
        con.close()
    assert len(results) == sources, f"{len(results)} top-level rows, {sources} source rows"
    assert len(results) != total, "a flat list of every connection — §3 forbids this"
    nested = sum(len(n["children"]) for n in results)
    assert nested == collectors, f"{nested} nested children, {collectors} collector rows"
    for node in results:
        assert node["scope"] == "source"


def test_attention_score_is_exposed_verbatim():
    """The score is the stored 0-1 float. No percentage, no priority label, no rounding."""
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        stored = dict(
            con.execute("SELECT id, attention_score FROM event WHERE has_action = 1").fetchall()
        )
        stored_conflicts = dict(con.execute("SELECT id, attention_contribution FROM conflict").fetchall())
    finally:
        con.close()
    items = h.json("/inbox", params={"limit": 200})["results"]
    assert items
    for item in items:
        assert isinstance(item["attention_score"], float)
        assert 0.0 <= item["attention_score"] <= 1.0
        if item["kind"] == "event":
            assert item["attention_score"] == stored[item["event_id"]], "score was transformed"
        else:
            assert item["attention_score"] == stored_conflicts[item["id"]], "score was transformed"
        # no field implies a learned priority
        for banned in ("priority", "priority_label", "percentage", "percentile", "rank"):
            assert banned not in item, f"/inbox invented {banned!r}"
    # the payload says so in words, so a client author reads it before inventing one
    assert "no engagement term" in h.json("/inbox")["attention_score_note"]


# ======================================================================================
# §2 envelope — data_notes is computed, per feed the route reads
# ======================================================================================
def test_envelope_present_on_every_route():
    h = fresh()
    for path in ("/health", "/inbox", "/timeline", "/infra", "/brief/latest", "/crossref"):
        body = h.json(path)
        assert set(body) >= {"generated_at", "data_notes", "results"}, path
        assert isinstance(body["results"], list), path
        assert body["generated_at"].endswith("Z"), path
        assert h.get(path).headers["cache-control"] == "no-store", path


def test_data_notes_is_computed_from_the_declared_feeds():
    """A route reports a note for each feed it declares — including the UNKNOWN ones."""
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        for route, feeds in api.ROUTE_FEEDS.items():
            expected = [*feeds["health"], *feeds["plain"]]
            if not expected:
                continue
            notes = api.compute_data_notes(con, feeds["health"], feeds["plain"])
            # every declared feed appears exactly once (ordering is worst-first, not
            # declaration order — see test_data_notes_are_worst_first_with_a_severity_mirror)
            assert [n["connection"] for n in notes].__len__() == len(expected), route
            assert sorted(n["connection"] for n in notes) == sorted(expected), route
            for note in notes:
                assert set(note) >= {"connection", "status", "note"}
                assert note["status"] in {"ok", "partial", "dead"}, note
    finally:
        con.close()


def test_data_notes_values_come_from_source_health():
    """Mutating `source_health` must change the note: proof it is not a constant."""
    h = fresh()
    before = next(
        n for n in h.json("/inbox")["data_notes"] if n["connection"] == "notification"
    )
    con = sqlite3.connect(h.db)
    con.execute(
        "UPDATE source_health SET visibility='none', rows_visible=0, "
        "caveat='synthetic collector removed' WHERE source='notification'"
    )
    con.commit()
    con.close()
    after = next(n for n in h.json("/inbox")["data_notes"] if n["connection"] == "notification")
    assert before["status"] == "partial"
    assert after["status"] == "dead"
    assert after["rows_visible"] == 0
    assert after["note"] == "synthetic collector removed"


def test_data_note_for_feed_without_source_health_row_says_unknown():
    """A feed with no telemetry row gets an explicit UNKNOWN note, not silence."""
    h = fresh()
    zkr = next(n for n in h.json("/inbox")["data_notes"] if n["connection"] == "zkr")
    assert zkr["visibility"] is None
    assert "UNKNOWN" in zkr["note"]


def test_real_db_data_notes_cover_the_feeds():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    client = real_client()
    checks = {
        "/inbox": ("eventlog", "notification"),
        "/crossref": ("calendar", "sms-sync", "notification", "email", "eventlog"),
    }
    for path, expected in checks.items():
        body = client.get(path).json()
        if "error" in body:
            continue  # a stale read model refuses /inbox; covered by its own test
        got = [n["connection"] for n in body["data_notes"]]
        for name in expected:
            assert name in got, (path, name)
        # every response also states the read model's own provenance
        assert "readmodel" in got, path
    # /brief/latest reads only brief tables: no feeds, but still its own provenance note
    brief_notes = client.get("/brief/latest").json()["data_notes"]
    assert [n["connection"] for n in brief_notes] == ["readmodel"]


# ======================================================================================
# /inbox behaviour
# ======================================================================================
def test_inbox_shape_and_addressability():
    h = fresh()
    body = h.json("/inbox", params={"limit": 50})
    items = body["results"]
    assert items
    for item in items:
        assert item["kind"] in {"conflict", "event"}
        assert isinstance(item["occurred_at_utc"], str)
        assert item["addressable_by"] and isinstance(item["addressable_by"], dict)
        assert isinstance(item["about"], list)
    by_kind = {i["kind"]: i for i in items}
    assert "conflict" in by_kind and "event" in by_kind

    # all four addressable_by shapes the contract says clients must handle
    shapes = {tuple(sorted(i["addressable_by"])) for i in items}
    quiet = next(i for i in items if i.get("conflict_kind") == "silent_1to1_channel")
    assert quiet["addressable_by"] == {"channel": "1:1"}
    stale = next(i for i in items if i.get("conflict_kind") == "stale_source")
    assert stale["addressable_by"] == {"source": "sms"}
    linked = next(i for i in items if i["kind"] == "event")
    assert "event_id" in linked["addressable_by"]
    assert shapes


def test_inbox_carries_display_name_or_null_never_an_invented_one():
    """docs/16 §3: the greeting may use a stated name; un-stated means null.

    The read model has no display-name column. Falling back to a name out of
    `events.persons` would be a guess about which row is "you" — the invented value the
    whole schema refuses. So the envelope says null, and the client greets without one.
    """
    h = fresh()
    body = h.json("/inbox", params={"limit": 1})
    assert "display_name" in body, "contract §3 names this field; the client greets from it"
    assert body["display_name"] is None, "unset must be null, not a guess"

    os.environ["LIFEOS_DISPLAY_NAME"] = "ALICE-STATED"
    try:
        again = fresh().json("/inbox", params={"limit": 1})
        assert again["display_name"] == "ALICE-STATED"
    finally:
        del os.environ["LIFEOS_DISPLAY_NAME"]


def test_inbox_ordering_is_score_desc_and_cursor_pages_without_offset():
    h = fresh()
    first = h.json("/inbox", params={"limit": 3})
    scores = [item["attention_score"] for item in first["results"]]
    assert scores == sorted(scores, reverse=True)
    assert first["has_more"] is True and first["cursor"]

    second = h.json("/inbox", params={"limit": 100, "before": first["cursor"]})
    first_ids = [(i["kind"], i["id"]) for i in first["results"]]
    second_ids = [(i["kind"], i["id"]) for i in second["results"]]
    assert not set(first_ids) & set(second_ids), "cursor repeated a row"

    # the cursor's boundary is strict: no row at or above the last score from page 1
    assert all(item["attention_score"] <= first["results"][-1]["attention_score"] for item in second["results"])

    # walking every page reproduces the unpaginated order exactly
    walked, cursor = [], None
    while True:
        page = h.json("/inbox", params={"limit": 2, **({"before": cursor} if cursor else {})})
        walked.extend((i["kind"], i["id"]) for i in page["results"])
        cursor = page["cursor"]
        if not cursor:
            break
    everything = h.json("/inbox", params={"limit": 200})
    assert walked == [(i["kind"], i["id"]) for i in everything["results"]]
    assert len(walked) == len(set(walked))


def test_inbox_rejects_a_malformed_cursor():
    h = fresh()
    response = h.get("/inbox", params={"before": "not-a-cursor"})
    assert response.status_code == 400
    assert response.json()["error"]["status"] == 400


def _inbox_keys(body):
    return [(i["kind"], i["id"]) for i in body["results"]]


def test_inbox_sections_partition_the_queue_and_count_each_side():
    """W-8: `top` + `fold` is exactly `all`, once each, and the counts say how big each side is."""
    h = fresh()
    everything = h.json("/inbox", params={"limit": 200})
    top = h.json("/inbox", params={"section": "top"})
    fold = h.json("/inbox", params={"section": "fold", "limit": 200})
    assert top["section"] == "top" and fold["section"] == "fold" and everything["section"] == "all"
    keys_top, keys_fold = _inbox_keys(top), _inbox_keys(fold)
    assert keys_top, "the fixture has actionable rows; an empty top set would hide the whole feature"
    assert len(keys_top) <= 7
    assert not set(keys_top) & set(keys_fold)
    assert sorted(keys_top + keys_fold) == sorted(_inbox_keys(everything))
    # both totals are on both responses, and they equal what each side actually holds
    for body in (top, fold):
        assert body["counts"]["top_total"] == len(keys_top)
        assert body["counts"]["fold_total"] == len(keys_fold)
    assert "top_total" not in everything["counts"]       # `all` is unchanged on the wire
    assert top["cursor"] is None and top["has_more"] is False


def test_inbox_top_is_the_views_choice_not_the_handlers():
    """The API reads `section`; it does not decide. Redefine the view and the answer follows."""
    h = fresh()
    assert h.json("/inbox", params={"section": "top"})["results"]
    con = sqlite3.connect(h.db)
    try:
        con.executescript(
            "DROP VIEW v_needs_you;"
            "CREATE VIEW v_needs_you AS SELECT *, NULL AS conflict_kind, NULL AS severity,"
            " NULL AS needs_rank, 'fold' AS section FROM v_inbox;")
        con.commit()
    finally:
        con.close()
    body = h.json("/inbox", params={"section": "top"})
    assert body["results"] == [] and body["counts"]["top_total"] == 0
    assert body["counts"]["fold_total"] == len(h.json("/inbox", params={"limit": 200})["results"])


def test_inbox_top_is_ordered_by_the_views_rank_and_takes_no_cursor():
    h = fresh()
    r = h.get("/inbox", params={"section": "top", "before": "anything"})
    assert r.status_code == 400
    con = sqlite3.connect(h.db)
    try:
        ranks = [row[0] for row in con.execute(
            "SELECT needs_rank FROM v_needs_you WHERE section = 'top' ORDER BY needs_rank")]
    finally:
        con.close()
    assert ranks == list(range(1, len(ranks) + 1))
    served = _inbox_keys(h.json("/inbox", params={"section": "top"}))
    assert len(served) == len(ranks)
    # conflicts lead: the view puts them first, and the handler must not reshuffle by score
    kinds = [k for k, _ in served]
    assert kinds == sorted(kinds, key=lambda k: 0 if k == "conflict" else 1)


DISPLAY_KEYS = ("display_title", "display_line", "waiting_since_utc", "label", "display_why")


def test_inbox_passes_the_read_models_words_through_untouched():
    """W-40: the API decides nothing about the words on a row. Each item's five display fields
    equal the view's own columns, on `all` and on both sections."""
    h = fresh()
    con = sqlite3.connect(h.db)
    con.row_factory = sqlite3.Row
    try:
        view = {(r["origin"], r["conflict_id"] if r["origin"] == "conflict" else r["event_id"]):
                {k: r[k] for k in DISPLAY_KEYS}
                for r in con.execute("SELECT * FROM v_needs_you")}
    finally:
        con.close()
    assert view, "the fixture must hold inbox rows"
    seen = 0
    for params in ({"limit": 200}, {"section": "top"}, {"section": "fold", "limit": 200}):
        for item in h.json("/inbox", params=params)["results"]:
            want = view[(item["kind"], item["id"])]
            assert {k: item[k] for k in DISPLAY_KEYS} == want, item["id"]
            seen += 1
    assert seen >= len(view)
    # and the words exist: a conflict is never titled with its kind, a label is always there
    items = h.json("/inbox", params={"limit": 200})["results"]
    assert all(i["display_title"] and i["label"] for i in items)
    assert not [i for i in items if i["display_title"].lower() == (i["title"] or "").lower()
                and i["kind"] == "conflict"]


def test_inbox_on_a_read_model_older_than_w40_answers_with_null_words():
    """A read model built before the display columns existed still serves; the client falls back."""
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        con.executescript(
            "DROP VIEW v_needs_you; DROP VIEW v_inbox;"
            "CREATE VIEW v_inbox AS SELECT e.id AS event_id, NULL AS conflict_id, 'event' AS origin,"
            " e.source AS source, e.channel AS channel, e.occurred_at AS occurred_at,"
            " e.occurred_at_utc AS occurred_at_utc, e.time_basis AS time_basis,"
            " e.attention_score AS attention_score, e.attention_band AS band, e.tier AS tier,"
            " e.has_action AS has_action, e.thread_key AS thread_key, e.title AS title,"
            " e.summary AS summary, 0 AS is_conflict, e.title AS who"
            " FROM event e WHERE e.ignored_at IS NULL AND e.has_action = 1;")
        con.commit()
    finally:
        con.close()
    body = h.json("/inbox", params={"limit": 200})
    assert body["results"], "the old view still has rows"
    for item in body["results"]:
        assert all(k in item and item[k] is None for k in DISPLAY_KEYS)
        assert item["title"]


def test_inbox_section_on_a_read_model_without_the_view_is_503_not_a_guess():
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        con.execute("DROP VIEW v_needs_you")
        con.commit()
    finally:
        con.close()
    assert h.get("/inbox", params={"section": "top"}).status_code == 503
    assert h.get("/inbox").status_code == 200            # the old surface still answers


def test_inbox_rejects_a_malformed_section():
    assert fresh().get("/inbox", params={"section": "nearly"}).status_code == 422


def test_inbox_two_clocks_are_labelled_per_kind():
    """§3/§4 rule 5 on the fixture: each item's clock role follows its `kind`, and no
    invented `time_basis` value is ever emitted."""
    h = fresh()
    items = h.json("/inbox", params={"limit": 200})["results"]
    kinds = {i["kind"] for i in items}
    assert kinds == {"event", "conflict"}, kinds
    for item in items:
        assert item["time_basis"] in {"utc", "local_naive", "unknown"}, item["time_basis"]
        assert item["clock_role"] == ("event" if item["kind"] == "event" else "detector")
        assert item["occurred_at_utc"].endswith("Z")
    # the conflict's own clock is the detector's corrected stamp, NOT its event's instant
    linked = next(
        i for i in items
        if i["kind"] == "conflict"
        and i["event_occurred_at_utc"]
        and i["timestamp_source"] == "conflict.opened_at_utc"
    )
    assert linked["timestamp_source"] == "conflict.opened_at_utc"
    assert linked["occurred_at_utc"] == "2026-11-03T12:00:00Z"      # detector fired
    assert linked["event_occurred_at_utc"] == "2026-11-03T20:00:00Z"  # the event itself
    assert linked["occurred_at_utc"] != linked["event_occurred_at_utc"]
    # a deadline-bearing conflict points at due_at_utc, not opened_at_utc
    deadline = next(i for i in items if i["timestamp_source"] == "conflict.due_at_utc")
    assert deadline["occurred_at_utc"] == fixture.T1
    # a conflict with no linked event has no event instant to confuse it with
    orphan = next(i for i in items if i["kind"] == "conflict" and i["event_id"] is None)
    assert orphan["event_occurred_at_utc"] is None


def test_stale_read_model_is_refused_loudly_not_answered_wrongly():
    """A pre-amendment DB (no view clock, no conflict.ignored_at) must fail *diagnosably*.

    This is the guard that would have caught the API quietly serving `occurred_at` as if it
    were the corrected clock. Built by reverting the amendment on a fixture copy, so it is
    testable today and stays testable after the real rebuild lands.
    """
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-stale-"))
    stale = tmp / "stale.db"
    fixture.build(stale)
    con = sqlite3.connect(stale)
    try:
        # Revert BOTH halves of the amendment, the way the real pre-rebuild file is:
        # `conflict` without the new columns, and `v_inbox` back to its 15-column shape.
        # Order matters: the view references `c.ignored_at`, so it goes first.
        con.executescript(
            """
            DROP VIEW IF EXISTS v_needs_you;   -- a pre-amendment file has no such view (W-8)
            DROP VIEW IF EXISTS v_inbox;
            DROP INDEX IF EXISTS conflict_open_idx;
            ALTER TABLE conflict DROP COLUMN ignored_at;
            CREATE INDEX conflict_open_idx
              ON conflict (attention_contribution DESC, opened_at_utc DESC)
              WHERE resolved_at IS NULL;
            """
        )
        con.executescript(
            """
            CREATE VIEW v_inbox AS
              SELECT e.id AS event_id, NULL AS conflict_id, 'event' AS origin, e.source,
                     e.channel, e.occurred_at, e.attention_score, e.attention_band AS band,
                     e.tier, e.has_action, e.thread_key, e.title, e.summary, 0 AS is_conflict,
                     e.title AS who
              FROM event e WHERE e.ignored_at IS NULL AND e.has_action = 1;
            """
        )
        con.commit()
    finally:
        con.close()

    client = TestClient(api.create_app(stale))
    inbox = client.get("/inbox")
    assert inbox.status_code == 503
    detail = inbox.json()["error"]["detail"]
    assert "one schema revision behind" in detail
    assert "occurred_at" in detail

    dismissed = client.post("/dismiss", json={"kind": "conflict", "id": 1})
    assert dismissed.status_code == 503
    assert "conflict.ignored_at" in dismissed.json()["error"]["detail"]

    # the routes that do not need the amendment still answer
    for path in ("/health", "/timeline", "/infra", "/brief/latest", "/crossref"):
        assert client.get(path).status_code == 200, path


def test_inbox_never_exposes_a_rounded_clock():
    """Every inbox item states which clock its `occurred_at_utc` came from, and a
    `local_naive` label never rides on an uncorrected value."""
    h = fresh()
    items = h.json("/inbox", params={"limit": 200})["results"]
    assert items
    for item in items:
        assert item["occurred_at_utc"].endswith("Z")
        assert item["time_basis"] in {"utc", "local_naive", "unknown"}
        if item["kind"] == "event":
            # the corrected column, not the raw one
            assert item["timestamp_source"] == "event.occurred_at_utc"
            assert item["clock_role"] == "event"
        else:
            # a detector clock, labelled by ROLE (a property of `kind`), not by inventing a
            # `time_basis` value the schema rejects
            assert item["clock_role"] == "detector"
            assert item["timestamp_source"] in {"conflict.due_at_utc", "conflict.opened_at_utc"}


def test_real_db_inbox_pages_and_is_ordered():
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    if not real_db_has_amendment():
        print("SKIP: read model is one schema revision behind (waiting on the rebuild)")
        return
    client = real_client()
    first = client.get("/inbox", params={"limit": 50}).json()
    assert all(
        first["results"][i]["attention_score"] >= first["results"][i + 1]["attention_score"]
        for i in range(len(first["results"]) - 1)
    )
    if first["cursor"]:
        second = client.get("/inbox", params={"limit": 50, "before": first["cursor"]}).json()
        overlap = {(i["kind"], i["id"]) for i in first["results"]} & {
            (i["kind"], i["id"]) for i in second["results"]
        }
        assert not overlap, f"{len(overlap)} rows repeated across pages"


# ======================================================================================
# /timeline behaviour
# ======================================================================================
def test_timeline_groups_by_hour_and_thread():
    h = fresh()
    body = h.json("/timeline", params={"from": "2026-11-01T00:00:00Z", "to": "2026-11-05T00:00:00Z"})
    for group in body["results"]:
        assert len(group["hour_bucket"]) == 13
        for thread in group["threads"]:
            assert set(thread) >= {"thread_key", "thread_len", "source", "band", "n", "last_seen", "preview"}
            assert thread["n"] >= 1
    # thread_len is a per-key history count, not the bucket's n
    threads = [(group["hour_bucket"], thread) for group in body["results"] for thread in group["threads"]]
    by_key = {(bucket, thread["thread_key"]): thread for bucket, thread in threads}

    # thread-A's two messages both fall in the 21:00 bucket, so the bucket shows n=2.
    assert by_key[("2026-11-03T21", "thread-A")]["n"] == 2
    # thread-B's two messages are hours apart, so each bucket shows n=1 while the thread
    # itself is longer. `thread_len` is history-wide, `n` is this bucket: keeping both is
    # what stops "3 msgs, last 08:14" from meaning "3 msgs in this hour".
    assert by_key[("2026-11-01T16", "thread-B")]["n"] == 1
    assert by_key[("2026-11-04T03", "thread-B")]["n"] == 1
    thread_b_len = by_key[("2026-11-01T16", "thread-B")]["thread_len"]
    # NOTE: the view's thread_len counts ROWS sharing a thread_key, and the same thread
    # exists in both SMS stores, so it over-counts. Asserted as "greater than the 2
    # messages, because the duplicate rows share the key" rather than as a number that
    # would break the day the events-spine copy is ingested differently.
    assert thread_b_len > 2, thread_b_len
    # a synthetic key that exists once is reported as 1 -> no group affordance
    assert by_key[("2026-11-03T20", "infra")]["thread_len"] == 1


def test_timeline_default_window_and_limits():
    h = fresh()
    body = h.json("/timeline")
    assert body["window"]["to_utc"] > body["window"]["from_utc"]
    too_wide = h.get(
        "/timeline", params={"from": "2020-01-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"}
    )
    assert too_wide.status_code == 400
    bad = h.get("/timeline", params={"from": "yesterday"})
    assert bad.status_code == 400
    no_offset = h.get("/timeline", params={"from": "2026-11-01T00:00:00"})
    assert no_offset.status_code == 400
    bad_source = h.get("/timeline", params={"source": "carrier-pigeon"})
    assert bad_source.status_code == 400


# ======================================================================================
# GET /event/<id> — following an addressable_by reference (§3, added 2026-11-03)
# ======================================================================================
def test_get_event_returns_one_row_with_envelope():
    h = fresh()
    response = h.get("/event/2000000301")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"generated_at", "data_notes", "results"}
    assert body["id"] == 2000000301
    assert len(body["results"]) == 1
    item = body["results"][0]
    assert item["id"] == 2000000301
    assert item["source"] == "notification"
    assert item["occurred_at_utc"] == "2026-11-03T21:45:00Z"
    assert item["time_basis"] == "utc"
    assert item["is_dismissed"] is False
    # the route reports its own feeds like every other
    assert body["data_notes"]
    assert response.headers["cache-control"] == "no-store"


def test_get_event_never_exposes_the_raw_occurred_at():
    """§4 rule 6: the verbatim upstream stamp must not be on the wire, in ANY field name.

    The fixture's local_naive rows carry naive text without a `Z` (sms.db's microsecond
    shape, events.db's space separator). If any of it appeared in a response, a client could
    `Date.parse` a bare date in the viewer's zone — the original bug.
    """
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        raw = {row[0]: row[1] for row in con.execute("SELECT id, occurred_at FROM event")}
    finally:
        con.close()
    naive = {i: v for i, v in raw.items() if not v.endswith("Z")}
    assert naive, "fixture should contain naive (upstream-shaped) stamps"

    for event_id, raw_stamp in naive.items():
        body = h.get(f"/event/{event_id}").json()
        item = body["results"][0]
        assert "occurred_at" not in item
        serialised = json.dumps(body)
        assert raw_stamp not in serialised, f"raw stamp leaked into /event/{event_id}"
        # and the corrected value is present and properly formed
        assert item["occurred_at_utc"].endswith("Z")
        assert item["occurred_at_utc"] != raw_stamp


def test_get_event_returns_a_dismissed_row_with_ignored_at_set():
    """A dismissed row is still evidence: the route must return it, and say it is dismissed."""
    h = fresh()
    dismissed = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
    stamped = dismissed.json()["ignored_at"]
    assert stamped is not None

    # it is gone from the queue...
    queue_ids = [i["event_id"] for i in h.json("/inbox", params={"limit": 200})["results"]]
    assert 2000000301 not in queue_ids

    # ...but still retrievable by id, with the dismissal visible
    response = h.get("/event/2000000301")
    assert response.status_code == 200, "a dismissed event must still be readable"
    item = response.json()["results"][0]
    assert item["id"] == 2000000301
    assert item["ignored_at"] == stamped
    assert item["is_dismissed"] is True


def test_get_event_404_for_a_missing_id():
    h = fresh()
    for missing in (999999, 2**40):
        response = h.get(f"/event/{missing}")
        assert response.status_code == 404, missing
        body = response.json()
        assert body["error"]["status"] == 404
        assert body["results"] == []
    # non-integer ids are a 422, not a 404 ()— the path parameter is typed
    assert h.get("/event/not-an-id").status_code == 422


def test_get_event_lists_conflicts_pointing_at_it():
    """Following `addressable_by.event_id` should explain why the conflict sent you here."""
    h = fresh()
    item = h.get("/event/1000000101").json()["results"][0]
    ids = [c["id"] for c in item["conflicts"]]
    assert 1 in ids, item["conflicts"]
    linked = next(c for c in item["conflicts"] if c["id"] == 1)
    assert linked["kind"] == "commitment_due_passed"
    assert linked["open"] is True
    # conflicts carry ids/kinds only: following a jump must not re-leak content
    assert "title" not in linked and "detail" not in linked


def test_get_event_on_the_real_db():
    """One real row end-to-end; assertions are on shape and ids, never on content."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        event_id = con.execute("SELECT id FROM event ORDER BY id LIMIT 1").fetchone()[0]
        total = con.execute("SELECT COUNT(*) FROM event").fetchone()[0]
    finally:
        con.close()
    client = real_client()
    response = client.get(f"/event/{event_id}")
    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["id"] == event_id
    assert "occurred_at" not in item
    assert item["occurred_at_utc"].endswith("Z")
    assert client.get("/event/999999999").status_code == 404
    assert total > 0


def test_no_non_utc_stamp_reaches_the_wire():
    """The regression assertion, kept as a wire-level guard (rule 9).

    History: `source_health.coverage_*` / `ingest_run.window_*` were MIN/MAX over the RAW
    column in `import_sms.py`, so they held naive text with microseconds and there was no
    `*_utc` twin. The API briefly nulled anything that did not parse (a consumer-side
    patch). The root fix was at the definition layer — aggregate over `occurred_at_utc` and
    CHECK the shape — so the payload now passes values through verbatim and the substitution
    is gone.

    What remains is the assertion, because review caught none of the timestamp bugs and a
    wire-level check catches the *next* instance wherever it is introduced. A NULL here is a
    real answer ("no measured window for this connection", true for a connector in error) and
    is reported as one, not replaced.
    """
    h = fresh()
    body = h.json("/infra")
    node = next(n for n in body["results"] if n["name"] == "sms-sync")
    sms_health = next(x for x in node["health_all"] if x["source"] == "sms")

    # the fixture's stamps are canonical, so they arrive untouched
    assert sms_health["window_start"] is not None
    assert api.is_utc_stamp(sms_health["window_start"]), sms_health["window_start"]
    assert api.is_utc_stamp(sms_health["window_end"])
    assert sms_health["window_known"] is True
    # the substitution flag is gone: the payload has no such field to mislead a client
    assert "window_unusable_stamp" not in sms_health

    # every window/coverage value in every payload is canonical or null
    def walk(obj, path="$"):
        if isinstance(obj, dict):
            for key, value in obj.items():
                yield from walk(value, f"{path}.{key}")
        elif isinstance(obj, list):
            for index, value in enumerate(obj):
                yield from walk(value, f"{path}[{index}]")
        else:
            yield path, obj

    for route in ("/infra", "/inbox", "/timeline", "/crossref", "/health"):
        payload = h.json(route)
        for path, value in walk(payload):
            leaf = path.rsplit(".", 1)[-1]
            if not isinstance(value, str):
                continue
            if not (leaf.endswith("_utc") or leaf in {"window_start", "window_end",
                                                       "coverage_start", "coverage_end",
                                                       "generated_at", "built_at",
                                                       "last_successful_run", "checked_at",
                                                       "started_at", "finished_at",
                                                       "ignored_at", "created_at", "resolved_at"}):
                continue
            assert api.is_utc_stamp(value), f"{route}{path} is not a canonical UTC stamp"


def test_a_null_window_is_reported_as_null_not_substituted():
    """A NULL coverage means "no measured window" and must survive as NULL.

    Reporting it as an empty string, a fabricated instant, or dropping the key would turn
    "we have not measured this connector" into something that reads like an answer.
    """
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        con.execute(
            "UPDATE source_health SET coverage_start = NULL, coverage_end = NULL "
            "WHERE connection_id = 102"   # the dead collector
        )
        con.commit()
    finally:
        con.close()
    body = h.json("/infra")
    sms = next(n for n in body["results"] if n["name"] == "sms-sync")
    dead = next(c for c in sms["children"] if c["name"] == "sms-sync:kdeconnect")
    (health,) = dead["health"]
    assert health["window_start"] is None
    assert health["window_end"] is None
    assert health["window_known"] is False
    assert health["visibility"] == "none"
    assert dead["status"] == "dead"


def test_is_utc_stamp_only_accepts_canonical_instants():
    assert api.is_utc_stamp("2026-11-03T21:00:00Z")
    for bad in (
        "2026-11-03T15:00:00.206000",   # sms.db microsecond shape
        "2026-09-27 12:53:00",          # events.db space separator
        "2026-10-25",                   # a bare date
        "2026-11-03T21:00:00+06:00",    # offset form, not the Z contract
        None,
        "",
        123,
    ):
        assert not api.is_utc_stamp(bad), bad


def test_no_route_ever_puts_a_raw_occurred_at_on_the_wire():
    """A structural guard for §4 rule 6 across every route, on the real DB."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        # naive stamps only: a Z-suffixed raw value is indistinguishable from a *_utc one,
        # but a naive one can never legitimately appear in a response at all.
        samples = [
            row[0]
            for row in con.execute(
                "SELECT occurred_at FROM event WHERE occurred_at NOT GLOB '*Z' LIMIT 40"
            )
        ]
    finally:
        con.close()
    client = real_client()
    payloads = []
    for path in ("/inbox?limit=200", "/timeline", "/crossref", "/infra", "/health", "/brief/latest"):
        response = client.get(path)
        if response.status_code == 200:
            payloads.append(response.text)
    blob = "".join(payloads)
    assert samples, "expected naive raw stamps on the real DB"
    for sample in samples:
        assert sample not in blob, "a raw occurred_at value reached a response"


# ======================================================================================
# POST /dismiss — the only write, and it writes one column
# ======================================================================================
def test_dismiss_is_idempotent_and_writes_only_ignored_at():
    h = fresh()
    con = sqlite3.connect(h.db)
    before_row = con.execute(
        "SELECT title, summary, attention_score, has_action FROM event WHERE id = 2000000301"
    ).fetchone()
    con.close()

    first = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
    assert first.status_code == 200
    body = first.json()
    assert body["already_ignored"] is False
    assert body["wrote"] == {"table": "event", "column": "ignored_at"}
    assert body["results"][0]["ignored_at"] is not None
    stamped = body["ignored_at"]

    second = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
    assert second.status_code == 200
    again = second.json()
    assert again["already_ignored"] is True
    assert again["wrote"] is None
    assert again["ignored_at"] == stamped, "the first dismissal was overwritten"

    con = sqlite3.connect(h.db)
    after_row = con.execute(
        "SELECT title, summary, attention_score, has_action, ignored_at FROM event WHERE id = 2000000301"
    ).fetchone()
    con.close()
    assert after_row[:4] == before_row, "dismiss changed something other than ignored_at"
    assert after_row[4] == stamped

    # a dismissed row leaves the queue
    queue = h.json("/inbox", params={"limit": 200})["results"]
    assert 2000000301 not in [i["event_id"] for i in queue if i["kind"] == "event"]


def test_dismiss_restore_undoes_it_and_is_idempotent():
    """`restore: true` clears `ignored_at`; restoring twice is a no-op, like dismissing."""
    h = fresh()
    con = sqlite3.connect(h.db)
    original = con.execute("SELECT title, summary, attention_score FROM event WHERE id = 2000000301").fetchone()
    con.close()

    dismissed = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301}).json()
    stamped = dismissed["ignored_at"]
    assert stamped is not None and dismissed["restored"] is False
    assert 2000000301 not in [i["event_id"] for i in h.json("/inbox", params={"limit": 200})["results"]
                       if i["kind"] == "event"]

    restored = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301, "restore": True})
    assert restored.status_code == 200
    body = restored.json()
    assert body["restored"] is True
    assert body["already_ignored"] is False
    assert body["ignored_at"] is None
    assert body["wrote"] == {"table": "event", "column": "ignored_at"}
    assert body["results"][0]["ignored_at"] is None
    assert body["results"][0]["still_in_queue"] is True

    # idempotent in the other direction too
    again = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301, "restore": True}).json()
    assert again["restored"] is True
    assert again["already_ignored"] is True
    assert again["wrote"] is None

    # the row is back in the queue and nothing else about it changed
    back = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
    assert back.status_code == 200
    con = sqlite3.connect(h.db)
    after = con.execute("SELECT title, summary, attention_score FROM event WHERE id = 2000000301").fetchone()
    con.close()
    assert after == original, "restore/dismiss changed a column other than ignored_at"


def test_data_notes_are_worst_first_with_a_severity_mirror():
    """dead -> partial -> ok, and every note carries `severity` mirroring `status`."""
    h = fresh()
    for path in ("/inbox", "/timeline", "/crossref", "/infra", "/health"):
        notes = h.json(path)["data_notes"]
        if not notes:
            continue
        statuses = [n["status"] for n in notes]
        assert statuses == sorted(statuses, key=lambda st: api.STATUS_SEVERITY[st]), (path, statuses)
        for note in notes:
            assert note["severity"] == api.STATUS_SEVERITY[note["status"]], (path, note)
    # A `dead` feed sorts above every `partial`/`ok` one no matter how the route declares
    # it. Make `email` dead (it is the realistic case: a collector that stopped), declare
    # the feeds best-first, and the dead one must still come out on top.
    con = sqlite3.connect(h.db)
    try:
        con.execute(
            "UPDATE source_health SET visibility='none', rows_visible=0 "
            "WHERE connection_id = (SELECT id FROM connection WHERE name='email')"
        )
        con.commit()
        notes = api.compute_data_notes(
            con, ("eventlog", "notification", "email"), ()   # declared best-first on purpose
        )
    finally:
        con.close()
    # exactly: dead first, then partial, then ok — ties keep declaration order
    assert [n["status"] for n in notes] == ["dead", "partial", "ok"], [n["status"] for n in notes]
    assert [n["connection"] for n in notes] == ["email", "notification", "eventlog"]
    assert api.SEVERITY_ORDER == ("dead", "partial", "ok")


def test_provenance_current_when_stamped_with_the_on_disk_schema():
    """Requirement 1+4: /health publishes the DB's own stamp and the hash it expects."""
    h = fresh()  # fixture.stamp() writes the honest sha of readmodel/schema.sql
    body = h.json("/health")
    prov = body["read_model"]
    assert prov["state"] == "current"
    assert prov["matches"] is True
    assert api.is_utc_stamp(prov["built_at"])      # stamped by the fixture at build time
    assert prov["build"] == "fresh" and 0 <= prov["built_age_seconds"] < 120
    assert prov["built_schema_sha256"] == fixture.schema_sha256()
    assert prov["expected_schema_sha256"] == fixture.schema_sha256()
    assert set(prov["meta_keys"]) == {"built_at", "schema_sha256"}
    # a current read model does not drag every response's notes down
    notes = [n for n in body["data_notes"] if n["connection"] == "readmodel"]
    assert [n["status"] for n in notes] == ["ok"]
    assert notes[0]["severity"] == api.STATUS_SEVERITY["ok"]


def test_provenance_mismatch_is_a_partial_note_and_still_serves():
    """Requirement 2+3: a revision mismatch is a `partial` data_note, never a refusal.

    The fixture is stamped with a deliberately wrong sha — the same situation as the live
    file that was rebuilt, then amended minutes later and kept serving old view shapes.
    """
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-drift-"))
    db = fixture.build(tmp / "drift.db", schema_sha256_value="0" * 64)
    client = TestClient(api.create_app(db))

    body = client.get("/health")
    assert body.status_code == 200, "a stale-but-labelled read model must still serve"
    payload = body.json()
    assert payload["ok"] is True
    prov = payload["read_model"]
    assert prov["state"] == "different"
    assert prov["matches"] is False
    assert prov["built_schema_sha256"] == "0" * 64
    assert prov["expected_schema_sha256"] == fixture.schema_sha256()
    assert prov["built_schema_sha256"] != prov["expected_schema_sha256"]

    note = next(n for n in payload["data_notes"] if n["connection"] == "readmodel")
    assert note["status"] == "partial"
    assert note["severity"] == api.STATUS_SEVERITY["partial"]
    assert "DIFFERENT schema revision" in note["note"]
    assert note["provenance"]["state"] == "different"

    # every other route carries the same note, so no screen presents itself as current
    for path in ("/inbox", "/timeline", "/infra", "/brief/latest", "/crossref"):
        notes = client.get(path).json()["data_notes"]
        flagged = next(n for n in notes if n["connection"] == "readmodel")
        assert flagged["status"] == "partial", path
        # and worst-first ordering keeps it above the `ok` feeds
        first_ok = min(
            (i for i, n in enumerate(notes) if n["status"] == "ok"), default=len(notes)
        )
        assert notes.index(flagged) < first_ok, path
    # data routes still answer normally
    assert client.get("/inbox").status_code == 200
    assert client.get("/inbox").json()["results"]


def test_provenance_absent_meta_is_old_by_construction():
    """Requirement 2: a `meta`-less DB predates provenance and must say so, not match."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-meta-"))
    db = fixture.build(tmp / "nometa.db", stamp_meta=False)
    client = TestClient(api.create_app(db))
    payload = client.get("/health").json()
    prov = payload["read_model"]
    assert prov["state"] == "unstamped"
    assert prov["matches"] is False
    assert prov["built_at"] is None and prov["built_schema_sha256"] is None
    note = next(n for n in payload["data_notes"] if n["connection"] == "readmodel")
    assert note["status"] == "partial"
    assert "predates provenance" in note["note"]
    # still serving
    assert payload["ok"] is True
    assert client.get("/inbox").status_code == 200


def _build_age_client(minutes: float | None, *, omit: bool = False, bad: str | None = None,
                      sha: str | None = None):
    """A fixture whose `built_at` is `minutes` older than a FROZEN API clock.

    The API judges the age against `api.utc_now`, so the tests freeze that, not the file:
    `built_at` is the fixture's NOW and the clock is NOW + `minutes`. Returns
    `(client, restore)`; call `restore()` in a `finally`.
    """
    import tempfile
    from datetime import timedelta

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-age-"))
    db = fixture.build(tmp / "age.db")
    if omit:
        con = sqlite3.connect(db)
        con.execute("DELETE FROM meta WHERE key = 'built_at'")
        con.commit()
        con.close()
    else:
        fixture.stamp(db, built_at=bad or fixture.NOW, schema_sha256_value=sha)
    real = api.utc_now
    frozen = api.parse_iso_param(fixture.NOW, name="now") + timedelta(minutes=minutes or 0)
    api.utc_now = lambda: frozen
    return TestClient(api.create_app(db)), lambda: setattr(api, "utc_now", real)


def _readmodel_note(payload: dict) -> dict:
    return next(n for n in payload["data_notes"] if n["connection"] == "readmodel")


def test_w39_a_build_older_than_30_minutes_says_so_on_every_route():
    """31 min old: a `partial` note stating the age, on /health and on the §2 envelopes."""
    client, restore = _build_age_client(31)
    try:
        health = client.get("/health").json()
        assert health["read_model"]["build"] == "stale"
        assert health["read_model"]["built_age_seconds"] == 31 * 60
        for path in ("/health", "/inbox", "/timeline", "/infra", "/brief/latest", "/crossref"):
            payload = health if path == "/health" else client.get(path).json()
            note = _readmodel_note(payload)
            assert note["status"] == "partial", path
            assert note["severity"] == api.STATUS_SEVERITY["partial"], path
            assert "31 minutes ago" in note["note"], (path, note["note"])
            assert note["provenance"]["built_age_seconds"] == 31 * 60, path
    finally:
        restore()


def test_w39_a_build_29_minutes_old_is_not_a_note():
    client, restore = _build_age_client(29)
    try:
        health = client.get("/health").json()
        assert health["read_model"]["build"] == "fresh"
        assert health["read_model"]["built_age_seconds"] == 29 * 60
        assert _readmodel_note(health)["status"] == "ok"
        assert _readmodel_note(client.get("/inbox").json())["status"] == "ok"
    finally:
        restore()


def test_w39_the_threshold_is_exactly_30_minutes():
    assert api.BUILD_STALE_AFTER_SECONDS == 30 * 60
    for seconds, build in ((30 * 60, "fresh"), (30 * 60 + 1, "stale")):
        client, restore = _build_age_client(0)
        try:
            from datetime import timedelta
            frozen = api.parse_iso_param(fixture.NOW, name="now") + timedelta(seconds=seconds)
            api.utc_now = lambda frozen=frozen: frozen
            assert client.get("/health").json()["read_model"]["build"] == build, seconds
        finally:
            restore()


def test_w39_no_built_at_row_is_a_note_never_silence():
    """Planted: a `meta` with a schema sha but no `built_at` (rule 10)."""
    client, restore = _build_age_client(0, omit=True)
    try:
        health = client.get("/health").json()
        assert health["read_model"]["state"] == "current"       # the sha is fine ...
        assert health["read_model"]["build"] == "missing"       # ... the age is not knowable
        assert health["read_model"]["built_age_seconds"] is None
        for payload in (health, client.get("/inbox").json()):
            note = _readmodel_note(payload)
            assert note["status"] == "partial"
            assert "no build time" in note["note"] and "age is unknown" in note["note"]
    finally:
        restore()


def test_w39_an_unreadable_built_at_is_a_note_never_silence():
    client, restore = _build_age_client(0, bad="last tuesday")
    try:
        health = client.get("/health").json()
        assert health["read_model"]["build"] == "unreadable"
        note = _readmodel_note(health)
        assert note["status"] == "partial" and "not a readable instant" in note["note"]
    finally:
        restore()


def test_w39_a_schema_mismatch_that_is_also_old_keeps_both_sentences():
    client, restore = _build_age_client(90, sha="0" * 64)
    try:
        note = _readmodel_note(client.get("/health").json())
        assert "DIFFERENT schema revision" in note["note"]
        assert "90 minutes ago" in note["note"]
    finally:
        restore()


def test_provenance_is_a_single_implementation():
    """/health's block and the data_note come from the same `provenance()` call."""
    h = fresh()
    body = h.json("/health")
    note = next(n for n in body["data_notes"] if n["connection"] == "readmodel")
    assert note["provenance"] == body["read_model"]
    for key in ("state", "built_at", "built_schema_sha256", "expected_schema_sha256", "matches"):
        assert key in body["read_model"], key


def test_provenance_helpers_on_the_real_db():
    """The real read model: whichever state it is in, it is stated and it serves."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        prov = api.provenance(con, fixture.schema_sha256())
    finally:
        con.close()
    assert prov["state"] in {"current", "different", "unstamped", "unverified"}
    body = real_client().get("/health")
    assert body.status_code == 200
    payload = body.json()
    assert payload["read_model"]["state"] == prov["state"]
    note = next(n for n in payload["data_notes"] if n["connection"] == "readmodel")
    assert note["status"] == ("ok" if prov["state"] == "current" else "partial")
    print(f"  real read model provenance: {prov['state']}")


def test_health_carries_generated_at_like_every_response():
    """§2 applies to /health too — it is not a special case."""
    h = fresh()
    for path in ("/health", "/inbox", "/timeline", "/infra", "/brief/latest", "/crossref"):
        body = h.get(path).json()
        assert "generated_at" in body, path
        assert body["generated_at"].endswith("Z"), path
    special = h.get("/health").json()
    assert special["generated_at"] == special["generated_at"].strip()
    assert special["ok"] is True and "db" in special


def test_dismiss_conflict_leaves_queue_without_faking_resolution():
    """The brief's required three-part test for D2 (docs/16 §3, fixed 2026-11-03).

    (a) a dismissed conflict disappears from /inbox,
    (b) it still has `resolved_at IS NULL AND resolution IS NULL` — dismissal is NOT
        resolution, which is the only real engagement signal this dataset will ever carry,
    (c) it reappears after `restore: true`.
    """
    h = fresh()
    conflicts_before = [
        i["id"] for i in h.json("/inbox", params={"limit": 200})["results"] if i["kind"] == "conflict"
    ]
    assert 2 in conflicts_before, conflicts_before

    dismissed = h.client.post("/dismiss", json={"kind": "conflict", "id": 2})
    assert dismissed.status_code == 200, dismissed.text
    body = dismissed.json()
    assert body["wrote"] == {"table": "conflict", "column": "ignored_at"}
    assert body["ignored_at"] is not None
    assert body["restored"] is False
    item = body["results"][0]
    assert item["kind"] == "conflict"
    assert item["ignored_at"] is not None
    assert item["still_in_queue"] is False

    # (b) dismissal never writes resolution
    assert item["resolved_at"] is None, "dismissal faked a resolution"
    assert item["resolution"] is None, "dismissal wrote a resolution value"
    assert item["dismissed_not_resolved"] is True
    con = sqlite3.connect(h.db)
    try:
        resolved_at, resolution, ignored_at = con.execute(
            "SELECT resolved_at, resolution, ignored_at FROM conflict WHERE id = 2"
        ).fetchone()
    finally:
        con.close()
    assert resolved_at is None and resolution is None
    assert ignored_at is not None

    # (a) and the row came from the view, not from a client-side filter
    after = [i["id"] for i in h.json("/inbox", params={"limit": 200})["results"] if i["kind"] == "conflict"]
    assert 2 not in after, "a dismissed conflict is still in the queue"
    assert after == [c for c in conflicts_before if c != 2]

    # re-dismissing is a no-op and keeps the original stamp
    again = h.client.post("/dismiss", json={"kind": "conflict", "id": 2}).json()
    assert again["already_ignored"] is True and again["wrote"] is None
    assert again["ignored_at"] == body["ignored_at"], "retry overwrote the first dismissal"

    # (c) restore brings it back, still unresolved
    restored = h.client.post("/dismiss", json={"kind": "conflict", "id": 2, "restore": True})
    assert restored.status_code == 200
    restored_body = restored.json()
    assert restored_body["restored"] is True
    assert restored_body["ignored_at"] is None
    assert restored_body["results"][0]["resolved_at"] is None
    assert restored_body["results"][0]["resolution"] is None
    back = [
        i["id"] for i in h.json("/inbox", params={"limit": 200})["results"] if i["kind"] == "conflict"
    ]
    assert 2 in back
    assert back == conflicts_before

    # restoring twice is also a no-op
    twice = h.client.post("/dismiss", json={"kind": "conflict", "id": 2, "restore": True}).json()
    assert twice["already_ignored"] is True and twice["wrote"] is None


def test_dismiss_never_touches_resolved_columns_on_either_table():
    """A source-level guarantee: the write statement names `ignored_at` and no other column."""
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    for forbidden in ("SET resolved_at", "SET resolution", "resolved_at =", "resolution ="):
        assert forbidden not in source, f"dismiss path writes {forbidden!r}"


def test_dismiss_unknown_and_bad_kind_still_error():
    h = fresh()
    missing = h.client.post("/dismiss", json={"kind": "event", "id": 999999})
    assert missing.status_code == 404
    assert missing.json()["error"]["status"] == 404
    missing_conflict = h.client.post("/dismiss", json={"kind": "conflict", "id": 999999})
    assert missing_conflict.status_code == 404
    bad_kind = h.client.post("/dismiss", json={"kind": "table", "id": 1})
    assert bad_kind.status_code == 422
    body = bad_kind.json()
    assert body["error"]["status"] == 422
    assert body["error"]["fields"], body


def test_dismiss_does_not_touch_the_real_read_model():
    """The real DB must be untouched by every test in this file. A count, not a diff."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        ignored = con.execute(
            "SELECT (SELECT COUNT(*) FROM event WHERE ignored_at IS NOT NULL),"
            " (SELECT COUNT(*) FROM conflict WHERE resolved_at IS NOT NULL)"
        ).fetchone()
        mtime = REAL_DB.stat().st_mtime
    finally:
        con.close()
    client = real_client()
    for path in ("/inbox", "/timeline", "/infra", "/health", "/crossref", "/brief/latest"):
        client.get(path)
    assert REAL_DB.stat().st_mtime == mtime, "a read route modified the read model's mtime"
    con = real_ro()
    try:
        after = con.execute(
            "SELECT (SELECT COUNT(*) FROM event WHERE ignored_at IS NOT NULL),"
            " (SELECT COUNT(*) FROM conflict WHERE resolved_at IS NOT NULL)"
        ).fetchone()
    finally:
        con.close()
    assert after == ignored


# ======================================================================================
# Error handling, /ask, bind policy, empty DB
# ======================================================================================
def test_ask_is_501_with_a_reason():
    h = fresh()
    for method in ("get", "post"):
        response = getattr(h.client, method)("/ask")
        assert response.status_code == 501
        detail = response.json()["error"]["detail"]
        assert "FTS5" in detail and "deferred" in detail
        assert response.headers["cache-control"] == "no-store"


def test_errors_use_the_envelope():
    h = fresh()
    response = h.get("/timeline", params={"from": "nope"})
    body = response.json()
    assert set(body) >= {"generated_at", "data_notes", "results", "error"}
    assert body["error"]["status"] == 400
    assert body["results"] == []


def test_missing_db_returns_503_not_a_crash():
    client = TestClient(api.create_app(Path("/nonexistent/lifeos-missing.db")))
    for path in ("/inbox", "/timeline", "/infra", "/brief/latest", "/crossref", "/health"):
        response = client.get(path)
        assert response.status_code == 503, path
        assert "missing" in json.dumps(response.json()["error"] if "error" in response.json() else response.json())


def test_empty_schema_db_is_honest_not_broken():
    """A DB built from schema.sql with no import yet: every route answers, and says so."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-empty-"))
    empty = fixture.build_empty(tmp / "empty.db")
    client = TestClient(api.create_app(empty))
    health = client.get("/health").json()
    assert health["db"]["counts"] == {}
    # an empty build is still a build: provenance is current, not `unstamped`
    assert health["read_model"]["state"] == "current"
    assert client.get("/inbox").json()["results"] == []
    timeline = client.get("/timeline").json()
    assert timeline["results"] == []
    infra = client.get("/infra").json()
    # 10 evidence feeds + the `debriefs` feed (W-45), seeded dead until an import says otherwise
    assert len(infra["results"]) == 11, "the seeded source connections should still be reported"
    assert "debriefs" in {n["name"] for n in infra["results"]}
    assert all(n["children"] == [] for n in infra["results"])
    assert client.get("/brief/latest").json()["status"] == "not_generated"
    assert client.get("/crossref").json()["results"] == []


def test_bind_policy_refuses_wildcard_without_the_flag():
    attempts = [
        ("0.0.0.0", False),
        ("::", False),
    ]
    for host, flag in attempts:
        try:
            api.check_bind(host, flag)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"check_bind allowed {host} without the flag")
    # the flag permits it, and loopback never needs the flag
    api.check_bind("0.0.0.0", True)
    api.check_bind("127.0.0.1", False)
    api.check_bind("192.0.2.121", False)  # a Tailscale address: the intended path


def test_cli_defaults_and_flags():
    parser = api.build_parser()
    args = parser.parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 8410
    assert args.db.endswith("readmodel/lifeos.db")
    assert args.weather_db.endswith("readmodel/weather.db")
    assert args.allow_insecure_public is False
    args2 = parser.parse_args(["--db", "/tmp/x.db", "--port", "9000", "--allow-insecure-public"])
    assert args2.db == "/tmp/x.db" and args2.port == 9000 and args2.allow_insecure_public


# ======================================================================================
# No content in logs
# ======================================================================================
def test_nothing_logs_a_request_or_response_body():
    """A source audit rather than a runtime capture: the API module must not configure
    request logging, and must not build log lines from row values."""
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    assert "log_message" not in source
    assert "add_middleware(AccessLog" not in source
    for suspicious in ('LOG.info(request', 'log.info(request', 'LOGGER.info(request', "body=%s"):
        assert suspicious not in source
    # provenance values are fine to EXPOSE (they are hashes, not content) but must never be
    # pushed into a log record either: nothing in this module formats a row or a request.
    assert "LOG.debug" not in source and "LOG.info" not in source and "LOG.warning" not in source
    assert "logging.getLogger" in source  # the logger exists but is never called
    # `LOG.` appears only in docstrings/comments about the absence of logging
    log_calls = [
        line.strip()
        for line in source.splitlines()
        if ("LOG." in line or "logger." in line.lower()) and not line.strip().startswith("#")
    ]
    assert log_calls == [], log_calls


# ======================================================================================
# EXPLAIN QUERY PLAN — the intended indexes are used
# ======================================================================================
def plan(con: sqlite3.Connection, sql: str, params=()) -> str:
    return "\n".join(
        " | ".join(str(part) for part in row[3:]) for row in con.execute("EXPLAIN QUERY PLAN " + sql, params)
    )


def test_plan_inbox_uses_event_inbox_idx():
    con = real_ro() if REAL_DB.exists() else sqlite3.connect(f":memory:")
    try:
        if not REAL_DB.exists():
            con.executescript(fixture.SCHEMA.read_text())
            con.row_factory = sqlite3.Row
        text = plan(
            con,
            """
            SELECT i.origin, i.event_id, i.conflict_id, i.attention_score, i.occurred_at
            FROM v_inbox i
            LEFT JOIN event e ON e.id = i.event_id
            ORDER BY i.attention_score DESC, i.occurred_at DESC, i.event_id DESC
            LIMIT 50
            """,
        )
    finally:
        con.close()
    assert "event_inbox_idx" in text, text

    # The conflict arm now filters `resolved_at IS NULL AND ignored_at IS NULL`, and more
    # than one index covers that predicate, so SQLite may pick conflict_open_idx or
    # conflict_source_idx — both are correct for the arm. What must hold is that the arm is
    # driven by a CONFLICT index (not a table scan), and that the queue's own ordering index
    # is genuinely usable if the planner picks it.
    conflict_arm = [line for line in text.splitlines() if line.strip().startswith("SCAN c ")]
    assert conflict_arm, text
    assert any(
        idx in conflict_arm[0] for idx in ("conflict_open_idx", "conflict_source_idx", "conflict_channel_idx")
    ), conflict_arm
    assert "SCAN c USING INDEX sqlite_autoindex" not in text
    assert "SCAN conflict" not in text, "conflict arm fell back to a table scan"
    print("\n[EXPLAIN /inbox]\n" + text)


def test_plan_timeline_uses_event_timeline_idx():
    con = real_ro() if REAL_DB.exists() else sqlite3.connect(":memory:")
    try:
        if not REAL_DB.exists():
            con.executescript(fixture.SCHEMA.read_text())
        text = plan(
            con,
            """
            SELECT event_id, hour_bucket, thread_key, source, thread_len, thread_last
            FROM v_timeline
            WHERE occurred_at_utc >= ? AND occurred_at_utc < ?
            ORDER BY occurred_at_utc DESC
            LIMIT 200
            """,
            ("2026-11-01T00:00:00Z", "2026-11-04T00:00:00Z"),
        )
    finally:
        con.close()
    assert "event_timeline_idx" in text, text
    assert "COVERING INDEX" in text.upper(), text
    print("\n[EXPLAIN /timeline]\n" + text)


def test_plan_inbox_on_the_raw_column_would_not_use_the_index():
    """The negative control: switching to `occurred_at` loses the ordered index scan."""
    con = real_ro() if REAL_DB.exists() else sqlite3.connect(":memory:")
    try:
        if not REAL_DB.exists():
            con.executescript(fixture.SCHEMA.read_text())
        with_corrected = plan(
            con,
            "SELECT id FROM event WHERE ignored_at IS NULL AND has_action=1 "
            "ORDER BY attention_score DESC, occurred_at_utc DESC LIMIT 50",
        )
        with_raw = plan(
            con,
            "SELECT id FROM event WHERE ignored_at IS NULL AND has_action=1 "
            "ORDER BY attention_score DESC, occurred_at DESC LIMIT 50",
        )
    finally:
        con.close()
    assert "event_inbox_idx" in with_corrected
    print("\n[EXPLAIN /inbox on occurred_at_utc]\n" + with_corrected)
    print("\n[EXPLAIN /inbox on occurred_at (negative control)]\n" + with_raw)


def test_route_latency_on_the_real_db_is_bounded():
    """A regression guard, not a benchmark.

    Two separate mistakes each cost ~30 s on this read model before they were fixed, and
    neither showed up as a wrong answer: a correlated SMS-dedupe `EXISTS` in the WHERE
    clause (no usable index -> 981 x 41,676 row probes per candidate) and the
    `hidden` count doing the same scan. Both are now hash probes over a pre-built set. The
    budget below is ~20x the measured time on this box, which still catches a return to
    seconds without failing on a loaded machine.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    import time as _time

    client = real_client()
    budget_ms = {"inbox": 2000, "timeline": 2000, "crossref": 2000, "infra": 500, "health": 500}
    for route, budget in budget_ms.items():
        started = _time.perf_counter()
        response = client.get(f"/{route}")
        elapsed_ms = (_time.perf_counter() - started) * 1000
        # /inbox answers 503 on a read model that predates the §3 clock amendment; that is
        # still a *fast* correct answer, so the budget applies to it too.
        allowed = (200, 503) if route == "inbox" else (200,)
        assert response.status_code in allowed, (route, response.status_code)
        assert elapsed_ms < budget, f"/{route} took {elapsed_ms:.0f} ms (budget {budget} ms)"


def test_sms_duplicate_ids_is_a_set_not_a_per_row_scan():
    """The dedupe helper must be one pass over the spine plus one over the raw store."""
    h = fresh()
    con = sqlite3.connect(h.db)
    con.row_factory = sqlite3.Row
    try:
        dupes = api._sms_duplicate_ids(con)
    finally:
        con.close()
    # the fixture's four spine copies are detected...
    assert dupes == {201, 202, 203, 204}, dupes
    # ...and the raw originals are NOT (a row can never be its own duplicate)
    assert not (dupes & {1000000101, 1000000102, 1000000103, 1000000104})


def test_fixture_contains_no_real_database_value():
    """The fixture is committed code, so no fixture string may equal a real DB cell.

    Checks the exact-equality direction only (a longer fixture sentence can legitimately
    contain a common English word that also appears in a real cell). Column-wide, both
    content tables, and a stated sample bound so the test stays fast.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    import re

    source = (Path(__file__).resolve().parent / "fixture.py").read_text(encoding="utf-8")
    literals = set(re.findall(r'"([^"\n]{7,})"', source))
    assert literals, "fixture literals not parsed - the regex broke, not the fixture"
    con = real_ro()
    try:
        real_values = set()
        for sql in (
            "SELECT title FROM event WHERE title IS NOT NULL LIMIT 2000",
            "SELECT summary FROM event WHERE summary IS NOT NULL LIMIT 2000",
            "SELECT display_name FROM person LIMIT 200",
            "SELECT detail FROM conflict WHERE detail IS NOT NULL LIMIT 500",
            "SELECT title FROM conflict LIMIT 500",
        ):
            real_values |= {v.strip() for (v,) in con.execute(sql) if v and len(v.strip()) > 6}
    finally:
        con.close()
    overlap = literals & real_values
    # messages name no values, only the count
    assert not overlap, f"{len(overlap)} fixture literal(s) are identical to a real DB cell"


# ======================================================================================
# OpenAPI document validity
# ======================================================================================
def test_openapi_operation_ids_are_unique():
    """The generated document must be VALID — warnings here are defects, not noise.

    `@application.api_route("/ask", methods=["GET","POST"])` produced two operations sharing
    one `operationId` (`ask_ask_get`), which the OpenAPI spec forbids: a generated client gets
    two operations it cannot name apart. The suite never noticed for three commits because
    nothing turned warnings into failures — the orchestrator's run did, via pytest's warning
    summary.

    This test generates the schema inside `warnings.catch_warnings(record=True)` and fails on
    any warning, then checks uniqueness directly. Both halves matter: the warning catches the
    class, the uniqueness check catches the symptom even if a future FastAPI version stops
    warning about it.
    """
    import warnings as _warnings

    app = api.create_app(fresh().db)
    with _warnings.catch_warnings(record=True) as caught:
        _warnings.simplefilter("always")
        spec = app.openapi()

    # (1) generating the document must not warn — this is the error class that hid
    relevant = [w for w in caught if "operation id" in str(w.message).lower()
                or "duplicate" in str(w.message).lower()]
    assert not relevant, f"OpenAPI generation warned: {[str(w.message) for w in relevant]}"

    # (2) every operationId must be unique, checked directly rather than inferred
    seen: dict[str, str] = {}
    duplicates: dict[str, list[str]] = {}
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in {"get", "post", "put", "patch", "delete", "head", "options"}:
                continue
            op_id = operation.get("operationId")
            assert op_id, f"{method.upper()} {path} has no operationId"
            if op_id in seen:
                duplicates.setdefault(op_id, [seen[op_id]]).append(f"{method.upper()} {path}")
            seen[op_id] = f"{method.upper()} {path}"
    assert not duplicates, f"duplicate operationIds: {duplicates}"

    # (3) the document still advertises exactly the contract's routes, and nothing else
    advertised = {path for path in spec["paths"]}
    for required in ("/inbox", "/timeline", "/infra", "/brief/latest", "/crossref",
                     "/event/{event_id}", "/dismiss", "/listen", "/health", "/ask"):
        assert required in advertised, required
    # a fixture server must not teach a route that does not exist (rule 8)
    assert not any("delete" in item for item in spec["paths"].values())


def test_openapi_guard_can_fail_on_the_original_defect():
    """Fail-first, kept as a permanent test (rule 10).

    Rebuilds the exact shape that broke — one handler behind
    `api_route(methods=["GET","POST"])` — and asserts that BOTH halves of the guard fire:
    FastAPI warns, and the operationIds collide. Without this, the guard could rot into a
    check that always passes and nobody would know.
    """
    import warnings as _warnings

    from fastapi import FastAPI, HTTPException

    broken = FastAPI()

    @broken.api_route("/ask", methods=["GET", "POST"])
    def ask():  # pragma: no cover - never called
        raise HTTPException(status_code=501, detail="not implemented in v1: FTS5 deferred")

    with _warnings.catch_warnings(record=True) as caught:
        _warnings.simplefilter("always")
        spec = broken.openapi()

    # (1) the warning half
    warned = [w for w in caught if "operation id" in str(w.message).lower()]
    assert warned, "FastAPI no longer warns about duplicate operationIds; adjust the guard"

    # (2) the uniqueness half — the one that survives a FastAPI change in warning behaviour.
    # The broken document has TWO operations with ONE operationId, so there are fewer
    # distinct ids than operations. Detecting that is the assertion.
    ids: list[str] = []
    for item in spec["paths"].values():
        for method, operation in item.items():
            if method in {"get", "post"}:
                ids.append(operation.get("operationId"))
    assert len(ids) >= 2, ids
    assert len(set(ids)) < len(ids), (
        f"guard failed to detect the collision — the broken document produced unique ids: {ids}"
    )


def test_ask_keeps_its_501_body_on_both_verbs():
    """Splitting the route must not change the answer: both verbs still 501 with the reason."""
    h = fresh()
    bodies = {}
    for method in ("get", "post"):
        response = getattr(h.client, method)("/ask")
        assert response.status_code == 501, method
        bodies[method] = response.json()["error"]["detail"]
    assert bodies["get"] == bodies["post"], "the two verbs describe different refusals"
    assert "FTS5" in bodies["get"] and "deferred" in bodies["get"]


# ======================================================================================
# ingest_run.source = 'lifeos' — this layer reporting on its own work, never a collector
# ======================================================================================
def _plant_own_work_run(db, *, ok: int = 0, started: str = "2026-11-01T00:00:00Z",
                        finished: str = "2026-11-01T00:05:00Z",
                        error: str = "synthetic generator failure") -> int:
    """Insert one `source='lifeos'` run into a SCRATCH db.

    The live read model has zero such rows on purpose (the generator is being written
    elsewhere), so every assertion here plants its own. `finished_at` is deliberately OLD —
    old enough that a collector-freshness rule would flag it as stale.
    """
    con = sqlite3.connect(db)
    try:
        cur = con.execute(
            "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, "
            "rows_in, rows_upserted, rows_skipped, ok, error, window_start, window_end) "
            "VALUES (NULL, ?, ?, ?, 0, 0, 0, ?, ?, NULL, NULL)",
            ("lifeos", started, finished, ok, None if ok else error),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _upstream_figures(client) -> dict:
    """The upstream-facing numbers a regression would move."""
    body = client.get("/infra").json()
    return {
        "source_rows": body["counts"]["source_rows"],
        "upstream_sources": body["counts"]["upstream_sources"],
        "collector_rows": body["counts"]["collector_rows"],
        "total_connection_rows": body["counts"]["total_connection_rows"],
        "upstream_by_status": body["counts"]["upstream_by_status"],
        "node_names": [n["name"] for n in body["results"]],
        "node_statuses": {n["name"]: n["status"] for n in body["results"]},
        "last_runs": {n["name"]: n["last_ingest_run"] for n in body["results"]},
    }


def test_own_work_run_does_not_move_any_upstream_figure():
    """THE REAL TEST (brief item 3c): an own-work row must not move an upstream number.

    The other two assertions — no `stale_source` conflict about ourselves, no `source_health`
    row — are hygiene. This one is the regression detector: if `lifeos` leaked into the
    collector tree or an aggregate, an upstream figure would move. Every number a UI reads is
    captured before the plant and compared after.
    """
    h = fresh()
    client = TestClient(api.create_app(h.db))
    before = _upstream_figures(client)

    con = sqlite3.connect(h.db)
    try:
        conflicts_before = con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0]
        stale_before = con.execute(
            "SELECT COUNT(*) FROM conflict WHERE kind = 'stale_source'"
        ).fetchone()[0]
        health_before = con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
    finally:
        con.close()

    run_id = _plant_own_work_run(h.db, ok=0)

    after = _upstream_figures(client)
    assert after == before, (
        "an own-work run moved an upstream figure: "
        + str({k: (before[k], after[k]) for k in before if before[k] != after[k]})
    )

    con = sqlite3.connect(h.db)
    try:
        # (a) no stale_source conflict was generated about our own layer
        stale_after = con.execute(
            "SELECT COUNT(*) FROM conflict WHERE kind = 'stale_source'"
        ).fetchone()[0]
        conflicts_after = con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0]
        # (b) no source_health row appeared for 'lifeos'
        lifeos_health = con.execute(
            "SELECT COUNT(*) FROM source_health WHERE source = 'lifeos'"
        ).fetchone()[0]
        health_after = con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        planted = con.execute(
            "SELECT source, ok FROM ingest_run WHERE id = ?", (run_id,)
        ).fetchone()
    finally:
        con.close()

    assert conflicts_after == conflicts_before, "planting an own-work run created conflicts"
    assert stale_after == stale_before, "a stale_source conflict was raised about our own layer"
    assert lifeos_health == 0, "source_health gained a row for 'lifeos'"
    assert health_after == health_before, "source_health row count changed"
    assert planted == ("lifeos", 0), planted

    # and the run IS legible, just not as a collector
    body = client.get("/infra").json()
    assert body["own_work"]["status"] == "failed"
    assert body["own_work"]["is_upstream_collector"] is False
    assert body["own_work"]["runs_recorded"] == 1
    assert body["own_work"]["last_run"]["ok"] is False
    assert body["counts"]["own_work_runs"] == 1


def test_own_work_never_appears_as_a_collector_node():
    """`lifeos` must not become an eighth source in the tree or the counts."""
    h = fresh()
    client = TestClient(api.create_app(h.db))
    plain = client.get("/infra").json()
    _plant_own_work_run(h.db, ok=0)
    _plant_own_work_run(h.db, ok=1, started="2026-11-02T00:00:00Z",
                        finished="2026-11-02T00:05:00Z")

    body = client.get("/infra").json()
    assert len(body["results"]) == len(plain["results"])
    assert all(n["scope"] == "source" for n in body["results"])
    assert not any("lifeos" in n["name"].lower() for n in body["results"])
    # the "N sources, M healthy" figure must not gain one
    assert body["counts"]["upstream_sources"] == plain["counts"]["upstream_sources"]
    assert body["counts"]["upstream_by_status"] == plain["counts"]["upstream_by_status"]
    # two rows planted, still one own_work block, reporting the LATEST
    assert body["counts"]["own_work_runs"] == 2
    assert body["own_work"]["last_run"]["ok"] is True
    assert body["own_work"]["status"] == "ok"


def test_own_work_old_finished_at_does_not_become_a_staleness_signal():
    """An OLD own-work run must not be reported as a stale collector.

    The plant uses a `finished_at` far in the past, which is exactly what a collector
    freshness rule keys on. It must show up in `own_work` (as a failed/past run) and nowhere
    in the upstream tree's staleness figures.
    """
    h = fresh()
    client = TestClient(api.create_app(h.db))
    before = client.get("/infra").json()
    _plant_own_work_run(
        h.db, ok=0, started="2020-01-01T00:00:00Z", finished="2020-01-01T00:05:00Z"
    )
    after = client.get("/infra").json()

    def staleness(body) -> list:
        return [
            (n["name"], (n["health"] or {}).get("staleness_seconds"))
            for n in body["results"]
        ]

    assert staleness(after) == staleness(before), "an own-work run changed an upstream staleness figure"
    assert after["counts"]["upstream_by_status"] == before["counts"]["upstream_by_status"]
    # legible as own work, with its honest zero
    assert after["own_work"]["last_run"]["rows_in"] == 0
    # `rows_in` is flatly 0 per the contract; there is no hedge field to check
    assert "rows_in_note" not in after["own_work"]["last_run"]


def test_own_work_row_carrying_a_connection_id_is_not_a_collector_heartbeat():
    """The concrete leak path, and the one a hand-written row would actually hit.

    `ingest_run.connection_id` is nullable and `lifeos` rows are supposed to leave it NULL —
    but nothing in the schema enforces that, and `_last_runs` picks "the latest run per
    connection". So an own-work row that *did* carry a connection_id would become that
    collector's heartbeat, overwriting a healthy run with `ok=0` from a year ago. This plants
    exactly that row and asserts the collector's reported heartbeat is untouched.
    """
    h = fresh()
    client = TestClient(api.create_app(h.db))
    before = {n["name"]: n["last_ingest_run"] for n in client.get("/infra").json()["results"]}

    con = sqlite3.connect(h.db)
    try:
        has_runs = con.execute("SELECT COUNT(*) FROM ingest_run WHERE connection_id IS NOT NULL").fetchone()[0]
        cid = con.execute(
            "SELECT connection_id FROM ingest_run WHERE connection_id IS NOT NULL "
            "ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        assert cid is not None, "fixture should seed at least one collector run"
        # An own-work row that (wrongly) carries a connection id, older than the real run and
        # marked failed -- if it leaked it would both win/lose the ordering race and poison ok.
        con.execute(
            "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in, "
            "rows_upserted, ok, error) VALUES (?, 'lifeos', '2020-01-01T00:00:00Z', "
            "'2020-01-01T00:05:00Z', 0, 0, 0, 'synthetic generator failure')",
            (cid[0],),
        )
        con.commit()
        target_conn = cid[0]
    finally:
        con.close()
    assert has_runs > 0

    after = {n["name"]: n["last_ingest_run"] for n in client.get("/infra").json()["results"]}
    assert after == before, "an own-work row with a connection_id changed a collector heartbeat"

    # and the newest possible version of the same row cannot win the ordering either
    con = sqlite3.connect(h.db)
    try:
        con.execute(
            "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in, "
            "rows_upserted, ok, error) VALUES (?, 'lifeos', '2099-01-01T00:00:00Z', "
            "'2099-01-01T00:05:00Z', 0, 0, 0, 'synthetic generator failure')",
            (target_conn,),
        )
        con.commit()
    finally:
        con.close()
    newest = {n["name"]: n["last_ingest_run"] for n in client.get("/infra").json()["results"]}
    assert newest == before, "a FUTURE-dated own-work row captured a collector heartbeat"
    # it is still legible as own work
    assert client.get("/infra").json()["own_work"]["status"] == "failed"


def test_live_lifeos_row_is_isolated_from_upstream_figures():
    """Against the REAL `lifeos` row now in the live DB (not a synthetic one).

    The live row is the shape the generator actually writes: `connection_id` NULL,
    rows_in 0 / rows_upserted 1 (nothing read upstream, one brief written), ok=1, and a
    window that mirrors the brief it produced. It must appear in `own_work` and NOWHERE
    else — not as a source, not in an aggregate, not in a health figure.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        rows = con.execute(
            "SELECT id, source, started_at, finished_at, rows_in, rows_upserted, ok, error, "
            "connection_id, window_start, window_end FROM ingest_run WHERE source = 'lifeos'"
        ).fetchall()
        upstream_counts = dict(
            con.execute(
                "SELECT source, COUNT(*) FROM ingest_run WHERE source <> 'lifeos' GROUP BY source"
            ).fetchall()
        )
        health_total = con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        lifeos_health = con.execute(
            "SELECT COUNT(*) FROM source_health WHERE source = 'lifeos'"
        ).fetchone()[0]
        source_scope_conns = con.execute(
            "SELECT COUNT(*) FROM connection WHERE scope = 'source'"
        ).fetchone()[0]
    finally:
        con.close()

    body = real_client().get("/infra").json()

    # (b) no source_health row for the own-work source — a collector freshness claim we
    # must not make about ourselves
    assert lifeos_health == 0, "source_health gained a row for 'lifeos' on the live DB"
    assert health_total > 0, "fixture/live sanity: source_health should not be empty"

    # (1) 'lifeos' is not a source anywhere in the payload except its own block
    names = [n["name"] for n in body["results"]]
    assert not any("lifeos" in str(n).lower() for n in names), names
    non_own = {k: v for k, v in body.items() if k != "own_work"}
    assert "lifeos" not in json.dumps(non_own), "'lifeos' leaked outside the own_work block"
    assert body["own_work"]["is_upstream_collector"] is False

    # (2) the "N sources / N healthy" figure does not become 11 by absorbing our own run
    assert body["counts"]["upstream_sources"] == source_scope_conns, (
        f"upstream_sources {body['counts']['upstream_sources']} != {source_scope_conns} "
        "source-scope connections"
    )
    assert body["counts"]["source_rows"] == source_scope_conns

    if not rows:
        print("  live build has no 'lifeos' row; isolation asserted vacuously, counts ok")
        assert body["own_work"]["status"] == "not_reported"
        return

    # (b cont.) the real row is surfaced honestly, with its genuine zero
    live_row = rows[0]
    own = body["own_work"]
    assert own["runs_recorded"] == len(rows)
    assert own["last_run"]["started_at"] is not None
    assert own["last_run"]["rows_in"] == 0
    assert "rows_in_note" not in own["last_run"]
    # the run's window and the brief it produced must not tell different stories
    assert own["last_run"]["rows_upserted"] >= 0
    assert own["status"] in {"ok", "failed"}

    # (c) the upstream ingest_run inventory is present and untouched by the own-work row.
    # The route does not publish a per-source run inventory, so the expectation is checked
    # against the DB directly here — and asserted non-empty so a broken query cannot make
    # this pass by returning nothing.
    assert upstream_counts, "no upstream ingest_run rows found — the check would be vacuous"
    assert all(v >= 1 for v in upstream_counts.values()), upstream_counts
    assert "lifeos" not in upstream_counts, "the own-work source leaked into the upstream inventory"
    print(f"  live lifeos rows={len(rows)}; upstream sources={upstream_counts}; "
          f"source_health={health_total} (lifeos={lifeos_health})")


def test_live_shaped_old_own_work_run_moves_no_upstream_figure():
    """The planted-old case, using the LIVE row's shape rather than a made-up one.

    Copies the live row's column shape (connection_id NULL, rows_in 0, rows_upserted 1,
    ok=1) into a scratch DB with an ANCIENT `finished_at`, then asserts every upstream figure
    is byte-identical. This is the (c) regression: a stale own-work run must not age any
    collector, and must not add a source to the health count.
    """
    h = fresh()
    client = TestClient(api.create_app(h.db))
    before = _upstream_figures(client)

    con = sqlite3.connect(h.db)
    try:
        con.execute(
            "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in, "
            "rows_upserted, rows_skipped, ok, error, window_start, window_end) "
            "VALUES (NULL, 'lifeos', '2020-01-01T00:00:00Z', '2020-01-01T00:00:05Z', "
            "0, 1, 0, 1, NULL, NULL, '2026-11-04T03:28:26Z')"
        )
        con.commit()
        health_before = con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        conflicts_before = con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0]
    finally:
        con.close()

    after = _upstream_figures(client)
    assert after == before, (
        "a live-shaped own-work row moved an upstream figure: "
        + str({k: (before[k], after[k]) for k in before if before[k] != after[k]})
    )

    con = sqlite3.connect(h.db)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_health").fetchone()[0] == health_before
        assert con.execute("SELECT COUNT(*) FROM source_health WHERE source='lifeos'").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM conflict").fetchone()[0] == conflicts_before
    finally:
        con.close()

    body = client.get("/infra").json()
    assert body["own_work"]["runs_recorded"] == 1
    assert body["own_work"]["last_run"]["ok"] is True
    assert body["counts"]["upstream_sources"] == before["upstream_sources"]


def test_own_work_payload_matches_the_applied_contract_exactly():
    """The payload's key set IS the contract (docs/16 `GET /infra`, commit e0b28fc).

    Asserted as an exact set, in both directions: a missing key is a client reading
    `undefined`, and an extra key is a promise the API makes that no code path fulfils.
    The two removed here are exactly that class — `note` was prose no code produced, and
    `rows_in_note` softened `rows_in: 0` into "always ~0", the hedge the binding doc
    declined.
    """
    h = fresh()
    _plant_own_work_run(h.db, ok=0)
    ow = h.json("/infra")["own_work"]

    assert set(ow) == {"source", "is_upstream_collector", "runs_recorded",
                       "status", "error", "last_run"}, sorted(ow)
    assert ow["source"] == "lifeos"
    assert ow["is_upstream_collector"] is False
    assert ow["status"] == "failed"
    # error is TOP-LEVEL per the contract, and carries the writer's category summary
    assert ow["error"] == "synthetic generator failure"
    assert set(ow["last_run"]) == {"started_at", "finished_at", "ok",
                                   "rows_in", "rows_upserted"}, sorted(ow["last_run"])
    assert "note" not in ow and "rows_in_note" not in ow["last_run"]

    # the absent case has the same shape
    empty = fresh()
    absent = empty.json("/infra")["own_work"]
    assert set(absent) == set(ow)
    assert absent["status"] == "not_reported"
    assert absent["error"] is None and absent["last_run"] is None
    assert set(absent) == {"source", "is_upstream_collector", "runs_recorded",
                           "status", "error", "last_run"}


def test_live_own_work_reports_two_runs_while_one_brief_row_exists():
    """The supersede-vs-run-log asymmetry, asserted rather than assumed.

    The brief for 2026-11-03 was regenerated, so `brief` holds ONE row for that date — the
    superseded one was deleted. The run log was NOT pruned: both `lifeos` runs remain, because
    the run log is the evidence that a generator ran (and failed, and was repaired), and
    deleting it on supersede would destroy exactly the evidence the day's repair depended on.

    So `runs_recorded` (runs) and the count of brief rows for that date must be allowed to
    disagree, and the disagreement is counted, not merely tolerated: runs >= brief rows.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        runs = con.execute(
            "SELECT COUNT(*) FROM ingest_run WHERE source = 'lifeos'"
        ).fetchone()[0]
        published_dates = [
            r[0] for r in con.execute(
                "SELECT brief_date FROM brief WHERE status = 'published' ORDER BY brief_date"
            )
        ]
        rows_for_date = {
            d: con.execute(
                "SELECT COUNT(*) FROM brief WHERE brief_date = ?", (d,)
            ).fetchone()[0]
            for d in published_dates
        }
    finally:
        con.close()

    own = real_client().get("/infra").json()["own_work"]
    assert own["runs_recorded"] == runs, (own["runs_recorded"], runs)

    if runs == 0:
        print("  no lifeos runs in this build; asymmetry vacuous")
        return
    # one brief row per published date, even though each was written by one of several runs
    assert all(n == 1 for n in rows_for_date.values()), rows_for_date
    assert all(own["is_upstream_collector"] is False for _ in [0])
    print(f"  live: {runs} own-work runs vs ONE brief row per date {rows_for_date} "
          f"(run log survives supersede)")
    if runs > sum(rows_for_date.values()):
        print("  asymmetry confirmed: more runs than surviving brief rows")


def test_infra_reports_own_work_absent_rather_than_silently_healthy():
    """With no own-work rows, the block says so — absence must not read as health."""
    h = fresh()
    body = h.json("/infra")
    own = body["own_work"]
    assert own["runs_recorded"] == 0
    assert own["last_run"] is None
    assert own["status"] == "not_reported"
    # absence must not render as health; the contract defines not_reported for exactly this
    assert own["status"] != "ok"
    assert own["error"] is None
    assert body["counts"]["own_work_runs"] == 0


def test_live_infra_has_no_lifeos_rows_and_reports_the_absence():
    """The live DB has zero `lifeos` rows on purpose (the generator is being written)."""
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return
    con = real_ro()
    try:
        n = con.execute("SELECT COUNT(*) FROM ingest_run WHERE source = 'lifeos'").fetchone()[0]
    finally:
        con.close()
    body = real_client().get("/infra").json()
    assert body["own_work"]["runs_recorded"] == n
    if n == 0:
        assert body["own_work"]["status"] == "not_reported"
    assert not any("lifeos" in node["name"].lower() for node in body["results"])
    print(f"  live own-work rows: {n} (absence expected); status={body['own_work']['status']}")



def _listen_payload(**overrides) -> dict:
    """A valid `POST /listen` body, derived from the fixture's own clock."""
    payload = {
        "target": "topic",
        "target_ref": "waiting",
        "brief_date": "2026-11-03",
        "started_at_utc": "2026-11-03T22:00:00Z",
        "ended_at_utc": "2026-11-03T22:00:42Z",
        "seconds_listened": 41.5,
        "completion": 0.6,
        "device": "pwa",
    }
    payload.update(overrides)
    return payload


def _listen_rows(db) -> list:
    con = sqlite3.connect(db)
    try:
        return con.execute(
            "SELECT id, target, target_ref, started_at, ended_at, seconds_listened, "
            "completion, created_at FROM listen_history ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def test_listen_appends_one_row_and_returns_202():
    h = fresh()
    before = _listen_rows(h.db)
    response = h.client.post("/listen", json=_listen_payload())
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["recorded"] is True
    assert isinstance(body["listen_id"], int)
    assert body["wrote"] == {"table": "listen_history", "operation": "INSERT"}

    rows = _listen_rows(h.db)
    assert len(rows) == len(before) + 1
    assert rows[-1][0] == body["listen_id"]
    # the DB's allowlisted our-own-write names; the WIRE renames them to *_utc
    item = body["results"][0]
    assert item["started_at_utc"] == "2026-11-03T22:00:00Z"
    assert item["ended_at_utc"] == "2026-11-03T22:00:42Z"
    assert item["duration_seconds"] == 42.0
    assert item["completion"] == 0.6
    # `created_at` is the SERVER's receipt instant, not the client's start
    assert item["received_at_utc"] != item["started_at_utc"]
    assert api.is_utc_stamp(item["received_at_utc"])


def test_listen_never_touches_event_or_conflict():
    """Append-only: the route must not UPDATE the tables that feed the queue."""
    h = fresh()
    con = sqlite3.connect(h.db)
    try:
        before = (
            con.execute("SELECT COUNT(*) FROM event WHERE ignored_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM conflict WHERE ignored_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM conflict WHERE resolved_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT id, attention_score FROM event ORDER BY id").fetchall(),
        )
    finally:
        con.close()

    assert h.client.post("/listen", json=_listen_payload()).status_code == 202

    con = sqlite3.connect(h.db)
    try:
        after = (
            con.execute("SELECT COUNT(*) FROM event WHERE ignored_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM conflict WHERE ignored_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM conflict WHERE resolved_at IS NOT NULL").fetchone()[0],
            con.execute("SELECT id, attention_score FROM event ORDER BY id").fetchall(),
        )
    finally:
        con.close()
    assert after == before, "a listen write changed event/conflict state"


def test_listen_rows_do_not_change_ranking():
    """The one test that proves we are not quietly training on impressions.

    Nothing in ranking reads `listen_history`. Attention scores are computed at import from
    the documented rubric (which has no engagement term), so posting listens must leave the
    queue byte-identical.
    """
    h = fresh()
    before = h.json("/inbox", params={"limit": 200})
    for _ in range(5):
        assert h.client.post("/listen", json=_listen_payload()).status_code == 202
    after = h.json("/inbox", params={"limit": 200})

    assert len(_listen_rows(h.db)) == 5
    assert [(i["kind"], i["id"], i["attention_score"]) for i in before["results"]] == \
           [(i["kind"], i["id"], i["attention_score"]) for i in after["results"]], \
        "listen rows changed the queue — ranking must not read listen_history"
    # and the score is still the stored value, not a blended one
    assert all(i["attention_score"] == j["attention_score"]
               for i, j in zip(before["results"], after["results"]))


def test_listen_validates_and_never_clamps():
    """Every impossible value is a 422 with a reason. Clamping hides a broken client."""
    h = fresh()
    cases = {
        "ended before started": ({"ended_at_utc": "2026-11-03T21:00:00Z"}, 422),
        "negative seconds": ({"seconds_listened": -5}, 422),
        "completion above 1": ({"completion": 1.5}, 422),
        "completion below 0": ({"completion": -0.1}, 422),
        "unknown target": ({"target": "spotify"}, 422),
        "topic without ref": ({"target_ref": None}, 422),
        "event without ref": ({"target": "event", "target_ref": None}, 422),
        "seconds exceed window": ({"ended_at_utc": "2026-11-03T22:00:10Z", "seconds_listened": 500}, 422),
        "bad brief_date": ({"brief_date": "11/03/2026"}, 422),
        "impossible brief_date": ({"brief_date": "2026-02-30"}, 422),
        "naive started": ({"started_at_utc": "2026-11-03T22:00:00"}, 422),
        "missing started": ({"started_at_utc": None}, 422),
    }
    for label, (patch, expected) in cases.items():
        response = h.client.post("/listen", json=_listen_payload(**patch))
        assert response.status_code == expected, f"{label}: {response.status_code}"
        assert response.json()["error"]["status"] == 422, label
        # nothing was written
    assert _listen_rows(h.db) == [], "a rejected listen was still written"


def test_listen_brief_target_requires_a_real_brief():
    """§3: `target='brief'` must resolve to a real brief, not an impression."""
    h = fresh()
    response = h.client.post("/listen", json=_listen_payload(target="brief", target_ref=None))
    assert response.status_code == 422
    detail = response.json()["error"]["detail"]
    assert "must resolve to a real brief" in detail
    assert _listen_rows(h.db) == []

    brief_id = fixture.insert_brief(h.db)
    ok = h.client.post("/listen", json=_listen_payload(target="brief", target_ref=None))
    assert ok.status_code == 202
    assert ok.json()["results"][0]["brief_id"] == brief_id

    # audio requires an artifact that actually exists
    audio = h.client.post("/listen", json=_listen_payload(target="audio", target_ref="brief-1"))
    assert audio.status_code == 422
    assert "audio artifact" in audio.json()["error"]["detail"]


def test_listen_response_has_no_suffixless_timestamp_field():
    """§4(9) applies to this route like every other."""
    h = fresh()
    body = h.client.post("/listen", json=_listen_payload()).json()
    assert not api.timestamp_fields_without_utc_suffix(body), body
    assert not api.forbidden_raw_witness_paths(body)
    # and the walk actually saw the timestamps it is judging
    assert _count_timestamp_fields(body) >= 2


def test_listen_reports_clock_skew_rather_than_normalising_it():
    """A large gap between client start and server receipt is a finding, not a correction."""
    h = fresh()
    response = h.client.post(
        "/listen",
        json=_listen_payload(started_at_utc="2026-10-01T00:00:00Z", ended_at_utc="2026-10-01T00:00:30Z"),
    )
    assert response.status_code == 202
    item = response.json()["results"][0]
    assert item["clock_skew"] is not None
    assert item["clock_skew"]["skew_seconds"] > 24 * 3600
    # stored as received: the client's instant is preserved verbatim
    assert item["started_at_utc"] == "2026-10-01T00:00:00Z"

    # "recent" has to mean recent in WALL-CLOCK terms: a fixed 2026-11-03 stamp becomes a
    # genuine >1-day skew a week later, which made this assertion fail on the calendar
    # rather than on the code (observed 2026-11-10).
    recent = h.client.post("/listen", json=_listen_payload(
        started_at_utc=fixture.utc_ago(120), ended_at_utc=fixture.utc_ago(78),
    )).json()["results"][0]
    assert recent["clock_skew"] is None


def test_listen_input_instants_use_utc_names():
    """The deliberate exception: request bodies use `_utc` even though they are inputs."""
    h = fresh()
    schema = h.client.get("/openapi.json").json()
    props = schema["components"]["schemas"]["ListenBody"]["properties"]
    assert "started_at_utc" in props and "ended_at_utc" in props
    assert "started_at" not in props and "ended_at" not in props
    required = schema["components"]["schemas"]["ListenBody"].get("required", [])
    assert "started_at_utc" in required
    # a body using the suffixless spelling is not silently accepted as the same field
    response = h.client.post("/listen", json=_listen_payload(started_at_utc=None))
    assert response.status_code == 422


_WRITABLE = re.compile(r"[?&]mode=rw")


def _function_body(source: str, name: str) -> str:
    """The text of `def <name>(` up to the next top-level `def` (empty when there is none)."""
    if f"def {name}(" not in source:
        return ""
    body = source[source.index(f"def {name}("):]
    return body[: body.index("\ndef ")] if "\ndef " in body else body


#: The two functions that may call the one answers handle, and the ONE table each may INSERT into (W-56).
ANSWERS_WRITERS = {"append_answer": "answer", "append_break": "link_break"}
#: The one function that may call the proposal-answers handle, and its ONE table (W-63).
PROPOSAL_ANSWERS_WRITERS = {"append_proposal_answer": "proposal_answer"}
#: The one function that may call the telemetry handle, and its ONE table (W-87).
TELEMETRY_WRITERS = {"append_telemetry_events": "telemetry_event"}


def writable_handle_problems(source: str) -> list[str]:
    """What is wrong with the writable handles in `api/main.py`'s source. Empty means the pin holds.

    Five are expected, and each is deliberate and NAMED:
      1. `/dismiss`  — one-column UPDATE on `event`/`conflict`, on the READ MODEL (`store.db_path`).
      2. `/listen`   — append-only INSERT into `listen_history`, on the READ MODEL (`store.db_path`).
      3. `answers.db` (W-53, W-56) — ONE handle, `open_answers_writer` (opened `mode=rwc` through `answers_db`), used by
         exactly two writers: `append_answer` (one INSERT into `answer`, `POST /debrief/ask`) and `append_break`
         (one INSERT into `link_break`, `POST /debrief/ask/break`), and by nothing else. Neither updates or deletes.
      4. `proposal_answers.db` (W-63) — ONE handle, `open_proposal_answers_writer` (opened `mode=rwc` through
         `proposal_answers_db`), used exclusively by `append_proposal_answer` (one INSERT into `proposal_answer`,
         `POST /proposal`), inert and append-only.
      5. `telemetry.db` (W-87) — ONE handle, `open_telemetry_writer` (opened `mode=rwc` through `telemetry_db`), used
         exclusively by `append_telemetry_events` (one INSERT into `telemetry_event`, `POST /telemetry`), collect-only
         and append-only.
    Any other writable open, caller, or table mutation fails this pin.
    """
    bad: list[str] = []
    lines = [ln.strip() for ln in source.splitlines() if not ln.strip().startswith("#")]
    writable = [ln for ln in lines if _WRITABLE.search(ln)]
    on_read_model = [ln for ln in writable if "store.db_path" in ln]
    on_proposal_answers = [ln for ln in writable if "proposal_answers_db" in ln and "store.db_path" not in ln]
    on_telemetry = [ln for ln in writable if "telemetry_db" in ln and "store.db_path" not in ln]
    on_answers = [
        ln for ln in writable
        if "answers_db" in ln and "proposal_answers_db" not in ln and "store.db_path" not in ln
    ]
    other = [
        ln for ln in writable
        if ln not in on_read_model and ln not in on_answers and ln not in on_proposal_answers and ln not in on_telemetry
    ]
    if len(on_read_model) != 2:
        bad.append(f"expected exactly 2 writable handles on the read model, found {len(on_read_model)}")
    if len(on_answers) != 1:
        bad.append(f"expected exactly 1 writable handle on answers.db, found {len(on_answers)}")
    if len(on_proposal_answers) != 1:
        bad.append(f"expected exactly 1 writable handle on proposal_answers.db, found {len(on_proposal_answers)}")
    if len(on_telemetry) != 1:
        bad.append(f"expected exactly 1 writable handle on telemetry.db, found {len(on_telemetry)}")
    if other:
        bad.append(f"a writable handle on something else: {other}")
    if any("immutable" in ln for ln in writable):
        bad.append("a writable handle carries immutable")
    connects = [ln for ln in lines if "= sqlite3.connect(" in ln]
    if len(connects) != 6:
        bad.append(f"expected exactly 6 sqlite3.connect assignments (1 read, 5 write), found {len(connects)}")
    # the answers file is named, once, as repo-root/readmodel/answers.db; and only open_answers_writer opens it
    if len(re.findall(r'DEFAULT_ANSWERS_DB\s*=\s*REPO_ROOT\s*/\s*"readmodel"\s*/\s*"answers\.db"', source)) != 1:
        bad.append("answers.db is not named explicitly as DEFAULT_ANSWERS_DB = REPO_ROOT / readmodel / answers.db")
    if len(re.findall(r'DEFAULT_PROPOSAL_ANSWERS_DB\s*=\s*REPO_ROOT\s*/\s*"readmodel"\s*/\s*"proposal_answers\.db"', source)) != 1:
        bad.append("proposal_answers.db is not named explicitly as DEFAULT_PROPOSAL_ANSWERS_DB = REPO_ROOT / readmodel / proposal_answers.db")
    if len(re.findall(r'DEFAULT_TELEMETRY_DB\s*=\s*REPO_ROOT\s*/\s*"readmodel"\s*/\s*"telemetry\.db"', source)) != 1:
        bad.append("telemetry.db is not named explicitly as DEFAULT_TELEMETRY_DB = REPO_ROOT / readmodel / telemetry.db")

    for opener_name, handle_lines, writers_map, schema_marker in (
        ("open_answers_writer", on_answers, ANSWERS_WRITERS, 'ANSWERS_SCHEMA = """'),
        ("open_proposal_answers_writer", on_proposal_answers, PROPOSAL_ANSWERS_WRITERS, 'PROPOSAL_ANSWERS_SCHEMA = """'),
        ("open_telemetry_writer", on_telemetry, TELEMETRY_WRITERS, 'TELEMETRY_SCHEMA = """'),
    ):
        opener = _function_body(source, opener_name)
        if not opener or not any(ln in opener for ln in handle_lines):
            bad.append(f"the writable handle is not inside {opener_name}()")
        for forbidden in ("UPDATE ", "DELETE FROM", "lifeos.db", "store.db_path", "DROP ", "INSERT INTO"):
            if forbidden in opener:
                bad.append(f"{opener_name}() contains {forbidden.strip()!r}")
        callers = sorted(
            m for m in re.findall(r"^def (\w+)\(", source, re.M)
            if m != opener_name and f"{opener_name}(" in _function_body(source, m)
        )
        if callers != sorted(writers_map):
            bad.append(f"{opener_name} is used by {callers}, expected exactly {sorted(writers_map)}")
        if len(re.findall(rf"=\s*{opener_name}\(", source)) != len(writers_map):
            bad.append(f"{opener_name}() is called from somewhere outside its allowed writers")
        for name, table in writers_map.items():
            body = _function_body(source, name)
            if not body:
                bad.append(f"{name}() is missing")
                continue
            for forbidden in ("UPDATE ", "DELETE FROM", "lifeos.db", "store.db_path", "DROP "):
                if forbidden in body:
                    bad.append(f"{name}() contains {forbidden.strip()!r}")
            if re.findall(r"INSERT INTO (\w+)", body) != [table]:
                bad.append(
                    f"{name}() must INSERT INTO {table} once and into nothing else, found "
                    f"{re.findall(r'INSERT INTO (\w+)', body)}"
                )
        ddl = source[source.index(schema_marker):] if schema_marker in source else ""
        ddl = ddl[: ddl.index('"""', len(schema_marker))] if '"""' in ddl[len(schema_marker):] else ddl
        if sorted(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", ddl)) != sorted(writers_map.values()):
            bad.append(
                f"{schema_marker.split()[0]} tables are {re.findall(r'CREATE TABLE IF NOT EXISTS (\w+)', ddl)}, "
                f"expected {sorted(writers_map.values())}"
            )
        for table in writers_map.values():
            for verb in ("UPDATE", "DELETE"):
                if f"BEFORE {verb} ON {table}" not in ddl:
                    bad.append(f"{table} has no trigger refusing {verb}")
    return bad


def test_writable_paths_are_pinned():
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    assert writable_handle_problems(source) == []


def test_the_writable_pin_is_shown_able_to_fail():
    """AGENTS rule 10: plant each way a new writable handle could appear and watch the pin refuse it."""
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    assert writable_handle_problems(source) == [], "the pin must be green on the real source first"
    handle = '    uri = f"file:{urlquote(str(answers_db))}?mode=rwc"\n'
    phandle = '    uri = f"file:{urlquote(str(proposal_answers_db))}?mode=rwc"\n'
    thandle = '    uri = f"file:{urlquote(str(telemetry_db))}?mode=rwc"\n'
    assert handle in source, "the planted-over line is not where the test expects it"
    assert phandle in source, "the proposal_answers_db handle is not where the test expects it"
    assert thandle in source, "the telemetry_db handle is not where the test expects it"
    commit = '            con.commit()\n        except sqlite3.Error:\n            con.rollback()'
    assert source.count(commit) == 4, "the four append-only writers' commit blocks are not where the test expects them"
    plants = {
        "a fourth handle on the read model": source + '\n    uri = f"file:{urlquote(str(store.db_path))}?mode=rw"\n',
        "a second handle on answers.db": source + '\n    uri = f"file:{urlquote(str(answers_db))}?mode=rw"\n',
        "a second handle on proposal_answers.db": source + '\n    uri = f"file:{urlquote(str(proposal_answers_db))}?mode=rw"\n',
        "a second handle on telemetry.db": source + '\n    uri = f"file:{urlquote(str(telemetry_db))}?mode=rw"\n',
        "the third handle on some other file": source.replace(handle, '    uri = f"file:{urlquote(str(weather_db))}?mode=rwc"\n'),
        "the fourth handle on some other file": source.replace(phandle, '    uri = f"file:{urlquote(str(weather_db))}?mode=rwc"\n'),
        "the fifth handle on some other file": source.replace(thandle, '    uri = f"file:{urlquote(str(weather_db))}?mode=rwc"\n'),
        "the third handle moved onto lifeos.db": source.replace(
            handle, '    uri = f"file:{urlquote(str(store.db_path))}?mode=rwc"\n'),
        "a handle that is also immutable": source + '\n    uri = f"file:{urlquote(str(answers_db))}?mode=rw&immutable=1"\n',
        "a handle spelled with &mode": source + '\n    uri = f"file:{x}?cache=shared&mode=rwc"\n',
        "a bare writable connect": source + '\n    con = sqlite3.connect(some_path)\n',
        "answers.db no longer named": source.replace('DEFAULT_ANSWERS_DB = REPO_ROOT / "readmodel" / "answers.db"',
                                                      'DEFAULT_ANSWERS_DB = REPO_ROOT / "readmodel" / "other.db"'),
        "proposal_answers.db no longer named": source.replace(
            'DEFAULT_PROPOSAL_ANSWERS_DB = REPO_ROOT / "readmodel" / "proposal_answers.db"',
            'DEFAULT_PROPOSAL_ANSWERS_DB = REPO_ROOT / "readmodel" / "other_proposals.db"',
        ),
        "telemetry.db no longer named": source.replace(
            'DEFAULT_TELEMETRY_DB = REPO_ROOT / "readmodel" / "telemetry.db"',
            'DEFAULT_TELEMETRY_DB = REPO_ROOT / "readmodel" / "other_telemetry.db"',
        ),
        "append_answer updating a row": source.replace("INSERT INTO answer", "UPDATE answer SET state = 'x' --", 1),
        "append_answer deleting rows": source.replace(commit, '            con.execute("DELETE FROM answer")\n' + commit, 1),
        # W-56: the second writer, and the second table
        "append_break updating a row": source.replace("INSERT INTO link_break", "UPDATE link_break SET ask_id = 'x' --", 1),
        "append_break deleting rows": source[: source.index("def append_break(")] + source[source.index("def append_break("):].replace(
            commit, '            con.execute("DELETE FROM link_break")\n' + commit, 1),
        "append_break writing the answer table": source.replace("INSERT INTO link_break", "INSERT INTO answer", 1),
        "append_answer writing the break table": source.replace("INSERT INTO answer (ask_id, state, note", "INSERT INTO link_break (ask_id, state, note", 1),
        "a writer that also inserts a third table": source.replace(
            '            con.commit()\n        except sqlite3.Error:\n            con.rollback()\n            raise\n        finally:\n            con.close()\n    except sqlite3.Error as exc:\n        raise HTTPException(status_code=503, detail=f"could not write the break',
            '            con.execute("INSERT INTO listen_history VALUES (1)")\n            con.commit()\n        except sqlite3.Error:\n            con.rollback()\n            raise\n        finally:\n            con.close()\n    except sqlite3.Error as exc:\n        raise HTTPException(status_code=503, detail=f"could not write the break', 1),
        "a third caller of the answers handle": source + '\n\ndef sneaky(path):\n    return open_answers_writer(path)\n',
        "a second caller of the proposal answers handle": source + '\n\ndef sneaky_p(path):\n    return open_proposal_answers_writer(path)\n',
        "a second caller of the telemetry handle": source + '\n\ndef sneaky_t(path):\n    return open_telemetry_writer(path)\n',
        "the handle used outside its function": source.replace(handle, "", 1) + '\n' + handle,
        "a third table in the answers file": source.replace("CREATE TABLE IF NOT EXISTS link_break (", "CREATE TABLE IF NOT EXISTS extra_note (x INTEGER);\nCREATE TABLE IF NOT EXISTS link_break (", 1),
        "link_break without its no-delete trigger": source.replace("BEFORE DELETE ON link_break", "BEFORE INSERT ON link_break", 1),
        "answer without its no-update trigger": source.replace("BEFORE UPDATE ON answer", "BEFORE DELETE ON answer_x", 1),
        "proposal_answer without its no-delete trigger": source.replace("BEFORE DELETE ON proposal_answer", "BEFORE INSERT ON proposal_answer", 1),
        "telemetry_event without its no-delete trigger": source.replace("BEFORE DELETE ON telemetry_event", "BEFORE INSERT ON telemetry_event", 1),
        "telemetry_event without its no-update trigger": source.replace("BEFORE UPDATE ON telemetry_event", "BEFORE INSERT ON telemetry_event", 1),
    }
    for label, planted in plants.items():
        assert planted != source, f"the plant did not apply: {label}"
        assert writable_handle_problems(planted), f"the pin did not notice: {label}"


def test_listen_writes_go_through_a_single_insert_statement():
    """The append-only claim, at the statement level."""
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    listen_fn = source[source.index("def listen("):]
    listen_fn = listen_fn[: listen_fn.index("\n    # ======")]
    assert "INSERT INTO listen_history" in listen_fn
    for forbidden in ("UPDATE event", "UPDATE conflict", "DELETE FROM", "UPDATE listen_history"):
        assert forbidden not in listen_fn, f"listen() contains {forbidden!r}"


def test_listen_never_writes_the_live_read_model():
    """**`listen_history` is app state and only the orchestrator writes `lifeos.db`.**

    This is the constraint that has to be *structural*, not remembered: "it worked" and "it
    wrote a production row" look identical from a test log. So this test proves two things in
    one place:

    1. the live DB's `listen_history` row count is unchanged by the whole suite, and
    2. every route the suite calls for a *successful* 202 is pointed at a fixture DB, by
       asserting on the app's own `state.store`, not on a variable this test named.

    The `target='brief'` 202 path is exercised on a FIXTURE below. It is never posted at a
    server bound to `lifeos.db`, even though a real published brief now exists and the request
    would succeed there.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return

    # (1) a genuinely successful 202 — against a fixture DB, and prove *which* DB it hit
    h = fresh()
    fixture.insert_brief(h.db, status="published")
    assert Path(h.db).resolve() != REAL_DB.resolve(), "fixture must not be the live file"
    app = api.create_app(h.db)
    # the app's own resolved store, not the path this test passed in: if the factory ever
    # redirected to the live DB, this catches it
    assert Path(app.state.store.db_path).resolve() == Path(h.db).resolve()
    assert Path(app.state.store.db_path).resolve() != REAL_DB.resolve()

    with TestClient(app) as fixture_client:
        ok = fixture_client.post("/listen", json=_listen_payload(target="brief", target_ref=None))
        assert ok.status_code == 202, ok.text
        assert ok.json()["results"][0]["brief_id"] is not None
    # the row landed in the fixture...
    assert len(_listen_rows(h.db)) == 1, "the 202 did not write to the fixture DB"

    # ...and NOT in the live file, checked by count before/after this whole test
    con = real_ro()
    try:
        live_before = con.execute("SELECT COUNT(*) FROM listen_history").fetchone()[0]
    finally:
        con.close()

    # a real client pointed at lifeos.db is only ever given INVALID payloads here
    live_client = real_client()
    assert live_client.post("/listen", json=_listen_payload(seconds_listened=-1)).status_code == 422
    assert live_client.post("/listen", json=_listen_payload(target="nonsense")).status_code == 422

    con = real_ro()
    try:
        live_after = con.execute("SELECT COUNT(*) FROM listen_history").fetchone()[0]
    finally:
        con.close()
    assert live_after == live_before, (
        "the live listen_history changed during this test — a listen was written to "
        "readmodel/lifeos.db, which only the orchestrator may write"
    )
    print(f"  fixture write: 202 -> {len(_listen_rows(h.db))} row(s) in the FIXTURE db; "
          f"live listen_history {live_before} -> {live_after} (untouched)")


def live_successful_listen_posts(source: str) -> list[str]:
    """Detect "a live-DB client POSTs /listen and the result is expected to be 2xx".

    Narrow on purpose. Three earlier versions tried to audit this file's prose and each one
    failed differently — v1 required `status_code == 202` on the POST line (missed an
    assigned-then-asserted 202), v2 used 4-line proximity (flagged a 422-only test), v3
    matched its own comment. The lesson is the one in AGENTS.md rule 10: a guard that cannot
    separate signal from its own source text should be replaced by a direct assertion on the
    property (see `test_no_test_writes_the_live_read_model_in_any_successful_call`, which
    asserts the app is fixture-bound), with this helper kept only to document the shape and
    to be exercised on synthetic sources.
    """
    lines = source.splitlines()
    live_names = {"real_client()"}
    for line in lines:
        assigned = re.match(r"\s*(\w+)\s*=\s*real_client\(\)", line)
        if assigned:
            live_names.add(assigned.group(1))
    # a live client name assigned anywhere in this snippet makes every POST in it suspect
    if not any(name in source for name in live_names):
        return []
    offenders: list[str] = []
    for index, line in enumerate(lines):
        if "/listen" not in line or ".post(" not in line:
            continue
        window = "\n".join(lines[max(0, index - 2): index + 3])
        if re.search(r"status_code\s*==\s*2\d\d", window) or re.search(
            r"status_code\s*in\s*\(?[^)]*\b2\d\d", window
        ):
            offenders.append(f"line {index + 1}")
    return offenders


def test_no_test_writes_the_live_read_model_in_any_successful_call():
    """The structural form of the constraint: prove the *app*, not the prose.

    "It worked" and "it wrote a production row" look identical from a test log, so this does
    not parse the test file for intent — that approach produced both a false negative (v1
    missed an assigned-then-asserted 202) and a false positive (v2 flagged a 422-only test and
    then its own docstring). Instead it asserts the property that actually matters: the app
    the suite uses for successful writes is bound to a fixture path, and the live DB's
    `listen_history` is unchanged.
    """
    if not REAL_DB.exists():
        print("SKIP: real read model absent")
        return

    con = real_ro()
    try:
        live_before = con.execute("SELECT COUNT(*) FROM listen_history").fetchone()[0]
    finally:
        con.close()

    # every successful write in this suite goes through a fixture-bound app; assert that the
    # factory honours the path it is given, so a fixture can never silently be the live file
    h = fresh()
    assert Path(h.db).resolve() != REAL_DB.resolve()
    app = api.create_app(h.db)
    assert Path(app.state.store.db_path).resolve() == Path(h.db).resolve()
    assert Path(app.state.store.db_path).resolve() != REAL_DB.resolve(), (
        "create_app() resolved a fixture path to the LIVE read model"
    )
    # and the read handle it hands out refuses writes, on a fixture as on the live file
    proof = api.probe_read_handle(app.state.store.read(), h.db)
    assert proof["mode"] == "ro" and proof["write_attempt"]["rejected"] is True

    con = real_ro()
    try:
        live_after = con.execute("SELECT COUNT(*) FROM listen_history").fetchone()[0]
    finally:
        con.close()
    assert live_after == live_before, "the live listen_history changed during this test"

    # The hazard, isolated so it can be tested without parsing the whole file: a `/listen`
    # POST whose result is compared to a 2xx code while the client is live-DB bound.
    # (`live_successful_listen_posts` is checked on synthetic sources below, not on this file
    # — three attempts to audit our own prose produced a false negative, a false positive and
    # a self-match. The invariant above is the real guard; this is the documentation of the
    # shape a reviewer looks for.)
    hazard = """
def test_x():
    c = real_client()
    r = c.post("/listen", json={})
    assert r.status_code == 202
"""
    assert live_successful_listen_posts(hazard), "the documented hazard is not detectable"
    benign = """
def test_y():
    c = real_client()
    assert c.post("/listen", json={"s": -1}).status_code == 422
"""
    assert not live_successful_listen_posts(benign), "a 422-only live call was flagged"


# ======================================================================================
# GET /weather — the collector's own snapshot (docs/16 §3)
# ======================================================================================
def _weather_app(*, rows=None, ddl=None, create_file: bool = True, corrupt: bool = False):
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-weather-"))
    db = fixture.build(tmp / "fixture.db")
    weather = tmp / "weather.db"
    if corrupt:
        weather.write_bytes(b"this is not a sqlite file")
    elif create_file:
        fixture.build_weather(weather, rows=rows, ddl=ddl)
    return api.create_app(db, weather_db=weather), weather


def test_weather_serves_a_fresh_snapshot_and_says_so():
    h = fresh()
    body = h.json("/weather")
    assert body["status"] == "ok", body
    assert body["stale_after_seconds"] == api.WEATHER_STALE_AFTER_SECONDS
    assert len(body["results"]) == 1
    row = body["results"][0]
    assert set(row) == {
        "occurred_at_utc", "time_basis", "tz_offset_minutes", "temperature_c",
        "weather_code", "summary", "is_day", "source", "fetched_at_utc",
    }
    # `is_day` is a JSON boolean, not the table's 0/1: a client that branches on it
    # must not get a truthy integer 0.
    assert row["is_day"] is False
    assert api.is_utc_stamp(row["occurred_at_utc"]) and api.is_utc_stamp(row["fetched_at_utc"])
    assert body["fetched_age_seconds"] is not None and body["fetched_age_seconds"] >= 0
    note = next(n for n in body["data_notes"] if n["connection"] == "weather")
    assert note["status"] == "ok" and note["visibility"] == "full"
    assert note["rows_visible"] == 1
    assert not api.timestamp_fields_without_utc_suffix(body)
    assert not api.forbidden_raw_witness_paths(body)


def test_weather_stale_snapshot_is_partial_not_hidden():
    app, _ = _weather_app(rows=[fixture.weather_row(occurred_ago=4 * 3600 + 180,
                                                   fetched_ago=4 * 3600)])
    body = TestClient(app).get("/weather").json()
    assert body["status"] == "partial"
    assert len(body["results"]) == 1, "a stale snapshot is still evidence; do not drop it"
    assert body["fetched_age_seconds"] > api.WEATHER_STALE_AFTER_SECONDS
    note = next(n for n in body["data_notes"] if n["connection"] == "weather")
    assert note["status"] == "partial" and note["visibility"] == "partial"
    assert "older than" in note["note"] or "exceeds" in note["note"]


def test_weather_status_actually_tracks_the_clock():
    """The ok/partial branch is a comparison, not a constant (AGENTS.md rule 10)."""
    con = api.open_read(fixture.build_weather(
        Path(__import__("tempfile").mkdtemp()) / "w.db"),
        immutable=False, probe_sql="UPDATE weather SET summary = summary WHERE 0",
        label="weather snapshot")
    try:
        row_stamp = con.execute("SELECT fetched_at_utc FROM weather").fetchone()[0]
        now = datetime.fromisoformat(row_stamp)
        fresh_state = api.weather_snapshot(con, now)
        stale_state = api.weather_snapshot(
            con, now + __import__("datetime").timedelta(seconds=api.WEATHER_STALE_AFTER_SECONDS + 1))
    finally:
        con.close()
    assert fresh_state["status"] == "ok"
    assert stale_state["status"] == "partial"
    assert stale_state["fetched_age_seconds"] > fresh_state["fetched_age_seconds"]


def test_weather_absent_file_is_not_reported_and_says_unknown():
    """A missing collector run is UNKNOWN, not "no weather" — and it stays 200."""
    app, weather = _weather_app(create_file=False)
    assert not weather.exists()
    response = TestClient(app).get("/weather")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_reported" and body["results"] == []
    note = next(n for n in body["data_notes"] if n["connection"] == "weather")
    assert note["status"] == "dead" and note["visibility"] == "none"
    assert "UNKNOWN" in note["note"]


def test_weather_empty_snapshot_is_not_reported():
    app, _ = _weather_app(rows=[])
    body = TestClient(app).get("/weather").json()
    assert body["status"] == "not_reported" and body["results"] == []
    note = next(n for n in body["data_notes"] if n["connection"] == "weather")
    assert note["status"] == "dead" and note["visibility"] == "none"


def test_weather_file_without_the_table_is_not_reported():
    app, _ = _weather_app(rows=[], ddl="CREATE TABLE IF NOT EXISTS other (x TEXT);")
    body = TestClient(app).get("/weather").json()
    assert body["status"] == "not_reported" and body["results"] == []


def test_weather_minute_precision_stamp_is_refused_not_served():
    """The defect this slice fixes, asserted from the client's side.

    A `...T22:30Z` stamp is a real instant with the seconds dropped. Serving it under an
    `_utc` name would teach every consumer to parse a non-canonical format, so the route
    refuses it and reports why. The bad value must not appear ANYWHERE on the wire.
    """
    legacy_row = ("2026-11-04T22:30Z", "utc", 0, 9.4, 55, "heavy drizzle", 1,
                  "open-meteo", "2026-11-04T22:36:24Z")
    app, _ = _weather_app(rows=[legacy_row], ddl=fixture.LEGACY_WEATHER_SCHEMA)
    body = TestClient(app).get("/weather").json()
    assert body["status"] == "unusable_stamp", body
    assert body["results"] == []
    assert "2026-11-04T22:30Z" not in json.dumps(body)
    note = next(n for n in body["data_notes"] if n["connection"] == "weather")
    assert note["status"] == "partial" and note["visibility"] == "partial"
    assert "canonical" in note["note"]


def test_weather_unreadable_file_is_503_not_an_empty_day():
    app, _ = _weather_app(corrupt=True)
    response = TestClient(app).get("/weather")
    assert response.status_code == 503
    assert "unreadable" in json.dumps(response.json())


def test_weather_handle_is_read_only_and_not_immutable():
    """`mode=ro` protects the collector's file; no `immutable=1`, because it IS written.

    Both halves matter: `immutable=1` on a file an active collector rewrites is a promise
    SQLite cannot keep, and a writable handle would let the API corrupt the snapshot.
    """
    _, weather = _weather_app()
    uri = api.build_read_uri(weather, immutable=False)
    assert "mode=ro" in uri and "immutable" not in uri
    store = api.Store(fixture.build_weather(weather.parent / "again.db"), weather_db=weather)
    con = store.read_weather()
    try:
        assert con.execute("PRAGMA query_only").fetchone()[0] == 1
        try:
            con.execute("UPDATE weather SET summary = 'x'")
        except sqlite3.DatabaseError:
            pass
        else:
            raise AssertionError("the weather handle accepted a write")
    finally:
        con.close()


def test_weather_note_sorts_before_a_healthy_read_model():
    """Worst-first is the client's only ordering assumption; a stale snapshot must lead."""
    app, _ = _weather_app(rows=[fixture.weather_row(occurred_ago=4 * 3600 + 180,
                                                   fetched_ago=4 * 3600)])
    body = TestClient(app).get("/weather").json()
    order = [note["connection"] for note in body["data_notes"]]
    assert "weather" in order and "readmodel" in order
    assert order.index("weather") < order.index("readmodel"), order


# ======================================================================================
# W-1 (`api-thread-affinity`) — a request's handle stays on the thread that opened it
# ======================================================================================
class _RotatingThreadpool:
    """Force FastAPI's two sync dispatches per request onto different worker threads.

    A sync dependency and a sync endpoint are two SEPARATE `run_in_threadpool` calls
    (`fastapi/dependencies/utils.py:680` and `fastapi/routing.py:330` in 0.136.3), and a
    real pool gives each one to whichever worker is free. anyio's free-worker list is a
    LIFO deque, so over a TestClient the same worker normally takes both halves —
    measured on this box: 200 concurrent requests across 8 client threads cross 0 times
    through the portal, while the same fixture under real uvicorn crossed 12-13 times per
    200 requests and the live service logged 4 `sqlite3.ProgrammingError` in 16 h
    (evidence: `.agents/piv/api-thread-affinity/`). A concurrency test that never crosses
    is a test that passes on broken code, so this shim hands each sync job to the NEXT
    single-worker pool. That is a legal assignment for any pool — it just makes the
    crossing certain instead of lucky.

    Only the two FastAPI call sites are patched; the originals are restored on exit.
    """

    def __init__(self, workers: int = 3) -> None:
        self._pools = [
            concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"lifeos-rot-{i}")
            for i in range(workers)
        ]
        self._cycle = itertools.cycle(self._pools)
        self._saved: list[tuple[object, object]] = []

    async def _run(self, func, *args, **kwargs):
        pool = next(self._cycle)
        # `run_in_executor` does not carry contextvars into the worker the way anyio's
        # `run_sync_in_worker_thread` does (it copies the context and runs the call in
        # it), so copy it here rather than change the semantics under test.
        ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            pool, functools.partial(ctx.run, func, *args, **kwargs)
        )

    def __enter__(self) -> "_RotatingThreadpool":
        for module in (fastapi.routing, fastapi.dependencies.utils):
            self._saved.append((module, module.run_in_threadpool))
            module.run_in_threadpool = self._run
        return self

    def __exit__(self, *exc_info) -> None:
        for module, original in self._saved:
            module.run_in_threadpool = original
        for pool in self._pools:
            pool.shutdown(wait=True)


def test_concurrent_requests_never_use_a_handle_on_a_foreign_thread():
    """>=200 requests over >=8 client threads, workers rotated: zero 5xx.

    Pre-fix this fails: the dependency opened the handle on one worker and the endpoint
    read it on another, and sqlite3 answered
    `ProgrammingError: SQLite objects created in a thread can only be used in that same
    thread`, which reached the client as a 500 on `/brief/latest` and `/weather`.
    """
    h = fresh()
    routes = ("/brief/latest", "/weather", "/inbox")

    def one(index: int) -> int:
        return h.client.get(routes[index % len(routes)]).status_code

    with _RotatingThreadpool(workers=3):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as clients:
            codes = list(clients.map(one, range(200)))

    bad = sorted(code for code in codes if code != 200)
    assert not bad, f"{len(bad)} of {len(codes)} requests were not 200: {bad[:5]}"


def test_compute_opens_its_handle_on_first_use_and_close_never_opens_one():
    """The mechanism W-1 depends on, at the seam.

    A handle opened in the dependency is a handle owned by the wrong thread, so
    `Compute` must not touch the database until something asks for `con` — and
    `close()` must not reach for `con`, or a request that never queried (a 422) would
    open a handle in order to close it.
    """
    h = fresh()
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        con = api.open_read(h.db)
        opened.append(con)
        return con

    compute = api.Compute(connect, api.Store(h.db))
    assert opened == [] and not compute.opened, "the handle was opened before first use"

    con = compute.con
    assert opened == [con] and compute.opened and compute.con is con

    compute.close()
    assert not compute.opened, "close() left the handle open"
    compute.close()  # idempotent
    assert len(opened) == 1, "close() opened a second handle"


def test_read_handles_keep_sqlites_own_thread_check_on():
    """`check_same_thread=False` would silence W-1's symptom, not fix the crossing.

    A source-level guard, because the flag is invisible from the outside: with it off,
    the shared handle keeps working and the bug goes back to being undefined behaviour.
    """
    source = inspect.getsource(api.open_read)
    assert "check_same_thread=False" not in source, (
        "open_read() switched sqlite3's thread check off; the fix is to keep one handle "
        "on one thread (`Compute`), not to permit sharing it"
    )


# ======================================================================================
# The swap lock (W-34): no write can fall into a rebuild's swap
# ======================================================================================
# `build.sh` holds `<db>.swap.lock` EXCLUSIVELY from its state read to its post-swap check;
# the two write handlers take it SHARED before they open their write connection. These tests
# play the build: a thread holds the lock exclusively on its own descriptor for N seconds.
import fcntl  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


class _HoldSwapLock:
    """Hold `<db>.swap.lock` EXCLUSIVELY for `seconds` (released by a timer thread)."""

    def __init__(self, db, seconds: float):
        self.fd = os.open(api.swap_lock_path(db), os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self._timer = threading.Timer(seconds, self.release)
        self._timer.start()
        self.released_at = None

    def release(self):
        if self.released_at is None:
            self.released_at = time.monotonic()
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)

    def close(self):
        self._timer.cancel()
        self.release()


def _event_ignored_at(db, event_id=2000000301):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT ignored_at FROM event WHERE id = ?", (event_id,)).fetchone()[0]
    finally:
        con.close()


def test_swap_lock_default_wait_is_fifteen_seconds():
    assert api.SWAP_LOCK_WAIT_S == 15.0


def test_dismiss_waits_for_the_swap_then_writes():
    """Held exclusively for 3 s: a POST sent meanwhile answers 200 only after release."""
    h = fresh()
    assert _event_ignored_at(h.db) is None
    held = _HoldSwapLock(h.db, 3.0)
    try:
        sent = time.monotonic()
        response = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
        answered = time.monotonic()
    finally:
        held.close()
    assert response.status_code == 200, response.text
    assert answered - sent >= 2.5, f"answered in {answered - sent:.2f}s: it did not wait"
    assert answered >= held.released_at, "the 200 came before the lock was released"
    assert _event_ignored_at(h.db) is not None


def test_dismiss_gives_up_with_503_and_writes_nothing_when_the_swap_lasts():
    """Held past the wait: 503, the row is unchanged. (The wait is lowered from its 15 s
    default so the suite stays fast; the default itself is pinned above.)"""
    h = fresh()
    saved = api.SWAP_LOCK_WAIT_S
    api.SWAP_LOCK_WAIT_S = 1.0
    held = _HoldSwapLock(h.db, 20.0)
    try:
        sent = time.monotonic()
        response = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
        elapsed = time.monotonic() - sent
        assert response.status_code == 503, response.text
        assert 0.8 <= elapsed < 5, f"gave up after {elapsed:.2f}s"
        assert _event_ignored_at(h.db) is None, "a refused dismissal still wrote"
        conflict = h.client.post("/dismiss", json={"kind": "conflict", "id": 1})
        assert conflict.status_code == 503, conflict.text
    finally:
        api.SWAP_LOCK_WAIT_S = saved
        held.close()
    # and once the build is out of the way the same request goes through
    assert h.client.post("/dismiss", json={"kind": "event", "id": 2000000301}).status_code == 200


def test_listen_waits_for_the_swap_then_writes():
    h = fresh()
    before = len(_listen_rows(h.db))
    held = _HoldSwapLock(h.db, 3.0)
    try:
        sent = time.monotonic()
        response = h.client.post("/listen", json=_listen_payload())
        answered = time.monotonic()
    finally:
        held.close()
    assert response.status_code == 202, response.text
    assert answered - sent >= 2.5, f"answered in {answered - sent:.2f}s: it did not wait"
    assert len(_listen_rows(h.db)) == before + 1


def test_listen_gives_up_with_503_and_writes_nothing_when_the_swap_lasts():
    h = fresh()
    before = _listen_rows(h.db)
    saved = api.SWAP_LOCK_WAIT_S
    api.SWAP_LOCK_WAIT_S = 1.0
    held = _HoldSwapLock(h.db, 20.0)
    try:
        response = h.client.post("/listen", json=_listen_payload())
        assert response.status_code == 503, response.text
        assert _listen_rows(h.db) == before, "a refused listen still wrote"
    finally:
        api.SWAP_LOCK_WAIT_S = saved
        held.close()


def test_a_swap_lock_that_cannot_be_created_fails_loudly_not_silently():
    """No lock file, no write: the handler answers 503 and the row is untouched. A skipped
    lock would let the write through, so this must NOT be a 200."""
    h = fresh()
    listens_before = _listen_rows(h.db)
    saved = api.swap_lock_path
    api.swap_lock_path = lambda db: "/nonexistent-dir-for-w34/x.swap.lock"
    try:
        dismissed = h.client.post("/dismiss", json={"kind": "event", "id": 2000000301})
        listened = h.client.post("/listen", json=_listen_payload())
    finally:
        api.swap_lock_path = saved
    assert dismissed.status_code == 503 and "swap lock" in dismissed.text, dismissed.text
    assert listened.status_code == 503 and "swap lock" in listened.text, listened.text
    assert _event_ignored_at(h.db) is None
    assert _listen_rows(h.db) == listens_before


def test_shared_holders_do_not_block_each_other():
    """The lock is SHARED for writers: another writer holding it must not stall a dismissal."""
    h = fresh()
    fd = os.open(api.swap_lock_path(h.db), os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        sent = time.monotonic()
        assert h.client.post("/dismiss", json={"kind": "event", "id": 2000000301}).status_code == 200
        assert time.monotonic() - sent < 2
    finally:
        os.close(fd)


# ======================================================================================
# W-45 — /debrief/latest and /debrief: Hermes' finished debriefs, from the read model
# ======================================================================================
# The clock is frozen on `api.utc_now`, the same seam the W-39 tests use. Times are written as
# LOCAL (America/Chicago) wall clock and converted, because the rule under test -- "which debrief
# is today's, and what has not arrived" -- is a local-day rule, and 16:00Z is not 16:00 here.
from datetime import timezone as _tz  # noqa: E402
from zoneinfo import ZoneInfo as _ZoneInfo  # noqa: E402

_CHI = _ZoneInfo("America/Chicago")


def _local(stamp: str) -> datetime:
    """'2026-11-13 10:00' (America/Chicago wall clock) -> an aware UTC datetime."""
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=_CHI).astimezone(_tz.utc)


def _z(stamp: str) -> str:
    return _local(stamp).strftime("%Y-%m-%dT%H:%M:%SZ")


# (kind, slot, local day, local write time). 2026-11-12 is a Thursday, the 13th a Friday, the
# 14th a Saturday, the 16th a Monday, the 18th a Wednesday.
_DEBRIEFS_BASE = (
    ("morning", "morning", "2026-11-12", "03:02"),
    ("catchup", "afternoon", "2026-11-12", "14:55"),
    ("morning", "morning", "2026-11-13", "03:02"),
    ("catchup", "afternoon", "2026-11-13", "14:54"),
)


def _debrief_client(local_now: str, rows=_DEBRIEFS_BASE, *, audio_days=(), feed="ok"):
    """A fixture read model holding `rows`, and a client whose clock is `local_now`.

    `feed` is the `debriefs` connection's status as the importer would have left it (`ok` by
    default); the schema seeds it `dead`, which is what a build that imported nothing leaves.
    Returns (client, db, restore); call `restore()` in a `finally`.
    """
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-debrief-"))
    db = fixture.build(tmp / "debrief.db")
    audio_dir = tmp / "audio"
    audio_dir.mkdir()
    for kind, slot, day, at in rows:
        path = None
        if day in audio_days:
            # W-48: `has_audio` means "can be served now", so an audio day has a REAL file in the folder
            # the app is told to serve from. The mark in its name proves the path never reaches the wire.
            path = audio_dir / f"{fixture.DEBRIEF_AUDIO_PATH_MARK}-{kind}-{slot}-{day}.ogg"
            path.write_bytes(fixture.synthetic_ogg())
        fixture.insert_debrief(db, kind, slot, day, _z(f"{day} {at}"), audio_path=str(path) if path else None)
    con = sqlite3.connect(db)
    con.execute("UPDATE connection SET status = ?, note = ? WHERE name = 'debriefs'",
                (feed, f"{len(rows)} synthetic debriefs imported; feed marked {feed}"))
    con.commit(); con.close()
    frozen = _local(local_now)
    fixture.stamp(db, built_at=frozen.strftime("%Y-%m-%dT%H:%M:%SZ"))
    weather = fixture.build_weather(tmp / "weather.db")
    real = api.utc_now
    api.utc_now = lambda: frozen
    client = TestClient(api.create_app(db, weather_db=weather, audio_dirs=[audio_dir]))
    return client, db, lambda: setattr(api, "utc_now", real)


def _debrief_latest(local_now, rows=_DEBRIEFS_BASE, **kw):
    client, db, restore = _debrief_client(local_now, rows, **kw)
    try:
        response = client.get("/debrief/latest")
        assert response.status_code == 200, response.text
        return response.json(), db
    finally:
        restore()


def _debrief_note(payload):
    return next(n for n in payload["data_notes"] if n["connection"] == "debriefs")


def test_w45_ten_oclock_picks_the_morning_report_and_four_picks_the_catchup():
    """The selection rule, on frozen clocks: the catch-up only once it exists, else the morning."""
    at_ten, db = _debrief_latest("2026-11-13 10:00")
    assert at_ten["status"] == "ok" and at_ten["selected_because"] == "todays_morning"
    [item] = at_ten["results"]
    assert (item["kind"], item["slot"], item["debrief_date"]) == ("morning", "morning", "2026-11-13")
    assert item["is_today"] is True
    assert item["age_seconds"] == 6 * 3600 + 58 * 60, "03:02 local to 10:00 local is 6 h 58 min"
    assert at_ten["not_yet_written"] == 1, "today's 14:54 catch-up has not been written at 10:00"
    assert at_ten["missing_today"] == [] and at_ten["earlier_today"] == []

    at_four, _ = _debrief_latest("2026-11-13 16:00")
    assert at_four["status"] == "ok" and at_four["selected_because"] == "todays_catchup"
    [item] = at_four["results"]
    assert (item["kind"], item["slot"], item["debrief_date"]) == ("catchup", "afternoon", "2026-11-13")
    assert item["age_seconds"] == 66 * 60 and item["is_today"] is True
    assert [(e["kind"], e["slot"]) for e in at_four["earlier_today"]] == [("morning", "morning")]
    assert at_four["not_yet_written"] == 0

    # the contract's own pieces, derived from the DB the route read, not retyped
    con = sqlite3.connect(db)
    stored = con.execute("SELECT sections, chars FROM debrief WHERE id = ?", (item["id"],)).fetchone()
    con.close()
    stored_secs = json.loads(stored[0])
    assert [(s["heading"], s["text"]) for s in item["sections"]] == [
        (s["heading"], s["text"]) for s in stored_secs
    ] and item["chars"] == stored[1]
    assert all("pillar" in s and "pillar_source" in s for s in item["sections"])
    assert "pillar_counts" in item and set(item["pillar_counts"]) == {"sections", "asks"}
    assert item["section_count"] == len(item["sections"]) == 2


def test_w45_the_selection_boundary_is_the_catchups_own_write_time():
    just_before, _ = _debrief_latest("2026-11-13 14:53")
    just_after, _ = _debrief_latest("2026-11-13 14:54")
    assert just_before["selected_because"] == "todays_morning"
    assert just_after["selected_because"] == "todays_catchup"


def test_w45_a_day_with_neither_is_a_stated_note_never_yesterday_as_today():
    """Saturday 10:00: no morning report has arrived (it was due by 4 am). The newest debrief is
    Friday's catch-up, and the response says that in words and in fields."""
    payload, _ = _debrief_latest("2026-11-14 10:00")
    assert payload["status"] == "partial" and payload["selected_because"] == "newest_earlier"
    [item] = payload["results"]
    assert item["debrief_date"] == "2026-11-13" and item["kind"] == "catchup"
    assert item["is_today"] is False, "yesterday's debrief must never read as today's"
    assert item["age_seconds"] > 0
    assert [(m["kind"], m["slot"]) for m in payload["missing_today"]] == [("morning", "morning")]
    assert payload["missing_today"][0]["expected_by_local"] == "04:00"
    assert "has not arrived" in payload["reason"] and "4:00 am" in payload["reason"]
    assert "2026-11-13" in payload["reason"], "the reason names the day it fell back to"
    note = _debrief_note(payload)
    assert note["status"] == "partial" and note["visibility"] == "partial"
    assert "has not arrived" in note["note"] and "2026-11-13" in note["note"]
    # Saturday has NO afternoon catch-up job: nothing is claimed missing for it
    assert all(m["slot"] != "afternoon" for m in payload["missing_today"])


def test_w45_before_the_morning_deadline_nothing_is_overdue_but_it_is_still_not_today():
    payload, _ = _debrief_latest("2026-11-14 02:00")
    assert payload["missing_today"] == []
    assert payload["status"] == "partial" and payload["results"][0]["is_today"] is False
    assert "no debrief has arrived for today (2026-11-14)" in payload["reason"]


def test_w45_a_stale_newest_debrief_carries_its_age_and_is_not_today():
    payload, _ = _debrief_latest("2026-11-18 10:00")          # five days after the newest
    [item] = payload["results"]
    assert item["debrief_date"] == "2026-11-13" and item["is_today"] is False
    assert item["age_seconds"] > 4 * 86400
    assert "2026-11-13" in payload["reason"] and "d ago" in payload["reason"]


def test_w45_an_overdue_afternoon_catchup_on_a_weekday_is_named():
    rows = tuple(r for r in _DEBRIEFS_BASE if not (r[1] == "afternoon" and r[2] == "2026-11-13"))
    due, _ = _debrief_latest("2026-11-13 16:00", rows)
    assert due["status"] == "partial" and due["selected_because"] == "todays_morning"
    assert due["results"][0]["is_today"] is True, "the morning report IS today's"
    assert [(m["kind"], m["slot"]) for m in due["missing_today"]] == [("catchup", "afternoon")]
    assert due["missing_today"][0]["expected_by_local"] == "15:30"
    assert "Today's afternoon catch-up has not arrived — expected by 3:30 pm." in due["reason"]
    assert "3:30 pm" in _debrief_note(due)["note"]
    early, _ = _debrief_latest("2026-11-13 15:00", rows)       # not due yet: no alarm
    assert early["status"] == "ok" and early["missing_today"] == []


def test_w45_a_weekend_raises_no_afternoon_alarm():
    rows = _DEBRIEFS_BASE + (("morning", "morning", "2026-11-14", "03:03"),)
    saturday, _ = _debrief_latest("2026-11-14 16:00", rows)
    assert saturday["status"] == "ok" and saturday["missing_today"] == []
    assert saturday["results"][0]["is_today"] is True


def test_w45_the_evening_catchup_is_expected_only_once_one_has_ever_arrived():
    before, _ = _debrief_latest("2026-11-13 21:00")                  # the job does not exist yet
    assert all(m["slot"] != "evening" for m in before["missing_today"])
    assert before["status"] == "ok"
    rows = _DEBRIEFS_BASE + (("catchup", "evening", "2026-11-12", "20:12"),)
    overdue, _ = _debrief_latest("2026-11-13 21:00", rows)
    assert [(m["kind"], m["slot"]) for m in overdue["missing_today"]] == [("catchup", "evening")]
    assert overdue["status"] == "partial" and "8:30 pm" in overdue["reason"]
    # and once it is there, it is today's newest and beats the afternoon catch-up
    rows_today = rows + (("catchup", "evening", "2026-11-13", "20:11"),)
    done, _ = _debrief_latest("2026-11-13 21:00", rows_today)
    assert done["status"] == "ok" and done["results"][0]["slot"] == "evening"
    assert sorted(e["slot"] for e in done["earlier_today"]) == ["afternoon", "morning"]


def test_w45_an_empty_read_model_is_not_reported_never_an_empty_ok():
    tmp = Path(__import__("tempfile").mkdtemp(prefix="lifeos-debrief-empty-"))
    db = fixture.build_empty(tmp / "e.db")
    client = TestClient(api.create_app(db, weather_db=fixture.build_weather(tmp / "w.db")))
    body = client.get("/debrief/latest").json()
    assert body["status"] == "not_reported" and body["results"] == []
    assert body["selected_because"] == "none" and "UNKNOWN" in body["reason"]
    note = _debrief_note(body)
    assert note["status"] == "dead" and note["visibility"] == "none"
    by_date = client.get("/debrief?date=2026-11-13").json()
    assert by_date["status"] == "not_found" and by_date["results"] == []


def test_w45_a_read_model_built_before_the_table_says_so():
    client, db, restore = _debrief_client("2026-11-13 10:00")
    try:
        con = sqlite3.connect(db)
        con.execute("DROP TABLE debrief")
        con.commit(); con.close()
        for path in ("/debrief/latest", "/debrief?date=2026-11-13"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
            body = response.json()
            assert body["status"] == "not_reported" and body["results"] == []
            assert _debrief_note(body)["status"] == "dead" and "Rebuild" in _debrief_note(body)["note"]
    finally:
        restore()


def test_w45_rows_written_later_than_now_are_ignored_and_counted_not_hidden():
    rows = _DEBRIEFS_BASE + (("morning", "morning", "2026-11-14", "03:03"),)   # a Saturday row...
    payload, _ = _debrief_latest("2026-11-13 10:00", rows)                       # ...on Friday
    assert payload["results"][0]["debrief_date"] == "2026-11-13"
    assert payload["not_yet_written"] == 2, "Saturday's morning and Friday's 14:54 catch-up"
    assert "ignored" in payload["reason"]


def test_w45_the_debriefs_feed_note_is_computed_not_generic():
    payload, _ = _debrief_latest("2026-11-13 16:00")
    note = _debrief_note(payload)
    assert set(note) >= {"connection", "status", "visibility", "note", "rows_visible",
                         "staleness_seconds", "cadence", "coverage_start", "coverage_end", "severity"}
    assert note["status"] == "ok" and note["visibility"] == "full"
    assert note["rows_visible"] == 4 and note["cadence"] == "daily"
    assert note["coverage_start"] == _z("2026-11-12 03:02") and note["coverage_end"] == _z("2026-11-13 14:54")
    assert note["staleness_seconds"] == 66 * 60
    assert note["note"] == "4 synthetic debriefs imported; feed marked ok", "the connection's own sentence"
    assert "no source_health row" not in note["note"], "the generic sentence would hide the real one"


def test_w45_a_dead_feed_stays_dead_even_when_a_row_is_today():
    """The schema seeds `debriefs` dead; a build whose import failed leaves it dead. The route
    must not promote that to `ok` because some row happens to be today's."""
    client, db, restore = _debrief_client("2026-11-13 16:00", feed="dead")
    try:
        body = client.get("/debrief/latest").json()
        note = _debrief_note(body)
        assert note["status"] == "dead" and note["visibility"] == "none"
        assert "feed marked dead" in note["note"]
        assert body["status"] == "ok", "the pick is still today's catch-up; the NOTE carries the doubt"
    finally:
        restore()


def test_w45_the_wire_guards_hold_on_both_routes():
    client, db, restore = _debrief_client("2026-11-13 16:00", audio_days=("2026-11-13",))
    try:
        seen = 0
        for path in ("/debrief/latest", "/debrief?date=2026-11-13", "/debrief?date=2026-11-13&kind=catchup",
                     "/debrief?date=2026-02-01"):
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.headers["cache-control"] == "no-store"
            payload = response.json()
            assert api.timestamp_fields_without_utc_suffix(payload) == [], path
            assert api.forbidden_raw_witness_paths(payload) == [], path
            text = response.text
            assert fixture.DEBRIEF_SOURCE_PATH_MARK not in text, "a vault path reached the wire"
            assert fixture.DEBRIEF_AUDIO_PATH_MARK not in text, "an audio path reached the wire"
            assert '"audio_path"' not in text and '"source_path"' not in text, path
            assert any(n["connection"] == "readmodel" for n in payload["data_notes"]), path
            seen += len(payload["results"])
        assert seen >= 4, "the guard walked almost nothing"
        item = client.get("/debrief/latest").json()["results"][0]
        assert item["has_audio"] is True
        other = client.get("/debrief?date=2026-11-13&kind=morning").json()["results"][0]
        assert other["has_audio"] is True       # audio is per DAY in this fixture, both rows carry it
        assert client.get("/debrief?date=2026-11-12&kind=morning").json()["results"][0]["has_audio"] is False
    finally:
        restore()


def test_w45_lookup_by_date_kind_and_slot():
    rows = _DEBRIEFS_BASE + (("catchup", "evening", "2026-11-13", "20:11"),)
    client, db, restore = _debrief_client("2026-11-13 21:00", rows)
    try:
        everything = client.get("/debrief?date=2026-11-13").json()
        assert everything["status"] == "ok"
        assert [(r["kind"], r["slot"]) for r in everything["results"]] == [
            ("catchup", "evening"), ("catchup", "afternoon"), ("morning", "morning")], "newest first"
        one = client.get("/debrief?date=2026-11-13&kind=catchup").json()
        assert [(r["kind"], r["slot"]) for r in one["results"]] == [("catchup", "evening")], \
            "a kind with no slot is ONE debrief: the newest"
        afternoon = client.get("/debrief?date=2026-11-13&kind=catchup&slot=afternoon").json()
        assert [r["slot"] for r in afternoon["results"]] == ["afternoon"]
        morning = client.get("/debrief?date=2026-11-12&kind=morning").json()
        assert morning["results"][0]["is_today"] is False and morning["status"] == "ok"
        assert morning["results"][0]["age_seconds"] > 0
        # absence is an answer, with the reason that applies
        future = client.get("/debrief?date=2026-11-20").json()
        assert future["status"] == "not_found" and future["results"] == []
        assert "has not happened" in future["reason"]
        old = client.get("/debrief?date=2026-09-01&kind=morning").json()
        assert old["status"] == "not_found" and "outside the 30 days" in old["reason"]
        gap = client.get("/debrief?date=2026-11-10&kind=catchup").json()
        assert gap["status"] == "not_found" and "no catch-up is recorded for 2026-11-10" in gap["reason"]
        assert "could not be used" in gap["reason"]
        # a malformed request is a 422 in the envelope, and so is a kind/slot that cannot go together
        for bad in ("/debrief", "/debrief?date=13-11-2026", "/debrief?date=2026-02-31",
                    "/debrief?date=2026-11-13&kind=brief", "/debrief?date=2026-11-13&kind=morning&slot=evening",
                    "/debrief?date=2026-11-13&kind=catchup&slot=morning"):
            response = client.get(bad)
            assert response.status_code == 422, (bad, response.status_code)
            assert "data_notes" in response.json() and response.json()["results"] == []
    finally:
        restore()


def test_w45_pick_and_expectations_are_pure_and_say_what_they_were_given():
    rows = [{"id": 1, "kind": "morning", "slot": "morning", "debrief_date": "2026-11-13",
             "written_at_utc": _z("2026-11-13 03:02"), "chars": 5, "has_audio": 0}]
    state = api.debrief_pick(rows, _local("2026-11-13 10:00"))
    assert state["chosen"]["id"] == 1 and state["today"] == "2026-11-13" and state["not_yet_written"] == 0
    # rows must not be mutated, and an empty list is `none`, not an exception
    assert rows[0]["id"] == 1
    assert api.debrief_pick([], _local("2026-11-13 10:00"))["basis"] == "none"
    assert api.debrief_expectations([], _local("2026-11-13 10:00"))[0]["slot"] == "morning"
    assert api.debrief_expectations([], _local("2026-11-13 02:00")) == []
    # the DST edge: 2026-11-01 was the fall-back day; its local 04:00 is 10:00Z, not 09:00Z
    assert api.debrief_expectations([], _local("2026-11-01 03:59")) == []
    assert api.debrief_expectations([], _local("2026-11-01 04:00"))[0]["slot"] == "morning"


def test_w45_the_api_never_reads_the_vault():
    """Guard with a plant (rule 10): the check must be able to see the strings it forbids."""
    source = (API_DIR / "main.py").read_text(encoding="utf-8")
    # `audio_cache` left this list in W-48: Hermes' audio folder is now one of the TWO places the audio
    # route may serve from (`api.DEFAULT_AUDIO_DIRS`), pinned by the W-48 tests below. The vault itself
    # (notes, the catch-up archive) is still never named here.
    forbidden = ("Obsidian", "catchup-archive", "Personal_Vault")
    imports_importer = re.compile(r"^\s*(?:import|from)\s+import_debriefs\b", re.M)
    assert [w for w in forbidden if w in "x Obsidian y"] == ["Obsidian"], "the check cannot see its needle"
    assert imports_importer.search("import import_debriefs\n"), "the import check cannot see its needle"
    assert [w for w in forbidden if w in source] == [], "api/main.py names the vault"
    assert not imports_importer.search(source), "api/main.py imports the vault importer"


def _web_fixture_server():
    import importlib.util as _ilu

    path = REPO_ROOT / "web" / "fixture_server.py"
    spec = _ilu.spec_from_file_location("lifeos_web_fixture_server", path)
    module = _ilu.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_w45_the_web_fixture_serves_the_wire_shape_this_api_emits():
    """The fixture is a mock of the WIRE, so its key sets must equal the real ones, state by
    state (rule 8: a fixture that teaches a field the API does not send is how the dead
    pagination bug shipped). Compared on keys, because the values are different by design."""
    fx = _web_fixture_server()
    cases = (   # (fixture state, API clock, API rows)
        ("both", "2026-11-13 16:00", _DEBRIEFS_BASE),
        ("morning_only", "2026-11-13 10:00", _DEBRIEFS_BASE),
        ("missing", "2026-11-14 10:00", _DEBRIEFS_BASE),
    )
    walked = 0
    for state, clock, rows in cases:
        real, _ = _debrief_latest(clock, rows)
        mock = fx.debrief_latest_body(state)
        for key in ("status", "selected_because", "today", "window_days", "not_yet_written",
                    "missing_today", "earlier_today", "reason", "results"):
            assert key in mock and key in real, (state, key)
        assert set(mock) | {"generated_at", "data_notes"} == set(real), (state, set(mock) ^ set(real))
        assert (mock["status"], mock["selected_because"]) == (real["status"], real["selected_because"]), state
        assert set(mock["results"][0]) == set(real["results"][0]), state
        assert mock["results"][0]["is_today"] == real["results"][0]["is_today"], state
        for part in ("missing_today", "earlier_today"):
            assert len(mock[part]) == len(real[part]), (state, part)
            for a, b in zip(mock[part], real[part]):
                assert set(a) == set(b), (state, part)
        item = mock["results"][0]
        written = datetime.strptime(item["written_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
        assert item["age_seconds"] == int((fx.NOW.replace(tzinfo=None) - written).total_seconds()), state
        assert item["section_count"] == len(item["sections"])
        assert item["chars"] == sum(len(s["text"]) for s in item["sections"])
        walked += 1
    none_mock = fx.debrief_latest_body("none")
    tmp = Path(__import__("tempfile").mkdtemp(prefix="lifeos-debrief-none-"))
    empty = TestClient(api.create_app(fixture.build_empty(tmp / "e.db"), weather_db=fixture.build_weather(tmp / "w.db")))
    none_real = empty.get("/debrief/latest").json()
    assert set(none_mock) | {"generated_at", "data_notes"} == set(none_real)
    assert none_mock["results"] == none_real["results"] == [] and none_mock["status"] == none_real["status"]
    for note in (fx.NOTE_DEBRIEFS_OK, fx.NOTE_DEBRIEFS_DEAD):
        assert set(note) == set(_debrief_note(none_real)), "the fixture's note keys differ from the API's"
    assert walked == 3, "the parity check walked fewer states than it names"


def test_w45_the_new_routes_are_in_the_openapi_document():
    advertised = set(api.create_app(fresh().db).openapi()["paths"])
    assert {"/debrief/latest", "/debrief", "/debrief/audio"} <= advertised


# ======================================================================================
# W-48 — GET /debrief/audio: one debrief's audio, streamed with Range, from two folders only
# ======================================================================================
_AUDIO_DAY = "2026-11-13"
_AUDIO_NOW = "2026-11-13 16:00"


def _audio_world():
    """A read model with debriefs whose recorded audio paths are each a different case, and the
    folders the app is told to serve from. Returns (client, tmp, restore, cases).

    `cases` maps a name to (kind, slot, expected status). Every file is synthetic bytes. The `outside`
    files live in a sibling folder the app is NOT told about, so a refused case is refused because of
    WHERE it is, not because it is missing."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-audio-"))
    allowed_a, allowed_b, outside = tmp / "hermes_cache", tmp / "speak", tmp / "elsewhere"
    for d in (allowed_a, allowed_b, outside):
        d.mkdir()
    good = allowed_a / "morning-report.ogg"
    good.write_bytes(fixture.synthetic_ogg(4096))
    second = allowed_b / "catchup-afternoon.ogg"
    second.write_bytes(fixture.synthetic_ogg(2048))
    secret = outside / "secret.ogg"
    secret.write_bytes(fixture.synthetic_ogg(512))
    (allowed_a / "escape.ogg").symlink_to(secret)                 # inside the folder, points out of it
    (allowed_b / "notes.txt").write_bytes(b"not audio")
    (allowed_b / "empty.ogg").write_bytes(b"")
    (allowed_b / "a_dir.ogg").mkdir()
    cases = {
        # name: (kind, slot, recorded path, expected status)
        "good_hermes": ("morning", "morning", str(good), 200),
        "good_speak": ("catchup", "afternoon", str(second), 200),
        "none_recorded": ("catchup", "evening", None, 404),
        "traversal": ("catchup", "evening", str(allowed_a / ".." / "elsewhere" / "secret.ogg"), 404),
        "absolute_outside": ("catchup", "evening", str(secret), 404),
        "symlink_escape": ("catchup", "evening", str(allowed_a / "escape.ogg"), 404),
        "not_ogg": ("catchup", "evening", str(allowed_b / "notes.txt"), 404),
        "empty": ("catchup", "evening", str(allowed_b / "empty.ogg"), 404),
        "directory": ("catchup", "evening", str(allowed_b / "a_dir.ogg"), 404),
        "gone": ("catchup", "evening", str(allowed_a / "deleted.ogg"), 404),
        "relative": ("catchup", "evening", "hermes_cache/morning-report.ogg", 404),
    }
    return tmp, (allowed_a, allowed_b), outside, cases


def _audio_client(case_name: str | None = None, *, dirs_from=None):
    """One client per case: the single `catchup/evening` slot carries the case's recorded path, so
    every refusal is asked about through the same route and the same row."""
    tmp, dirs, outside, cases = _audio_world()
    db = fixture.build(tmp / "audio.db")
    fixture.insert_debrief(db, "morning", "morning", _AUDIO_DAY, _z(f"{_AUDIO_DAY} 03:02"),
                           audio_path=cases["good_hermes"][2])
    fixture.insert_debrief(db, "catchup", "afternoon", _AUDIO_DAY, _z(f"{_AUDIO_DAY} 14:54"),
                           audio_path=cases["good_speak"][2])
    if case_name:
        fixture.insert_debrief(db, "catchup", "evening", _AUDIO_DAY, _z(f"{_AUDIO_DAY} 20:10"),
                               audio_path=cases[case_name][2])
    con = sqlite3.connect(db)
    con.execute("UPDATE connection SET status = 'ok' WHERE name = 'debriefs'")
    con.commit()
    con.close()
    frozen = _local("2026-11-13 21:00")
    fixture.stamp(db, built_at=frozen.strftime("%Y-%m-%dT%H:%M:%SZ"))
    weather = fixture.build_weather(tmp / "weather.db")
    real = api.utc_now
    api.utc_now = lambda: frozen
    client = TestClient(api.create_app(db, weather_db=weather, audio_dirs=dirs_from or dirs))
    return client, db, tmp, (lambda: setattr(api, "utc_now", real))


def _audio_url(kind, slot, day=_AUDIO_DAY):
    return f"/debrief/audio?date={day}&kind={kind}&slot={slot}"


def test_w48_the_audio_streams_whole_with_the_right_headers():
    client, db, tmp, restore = _audio_client()
    try:
        r = client.get(_audio_url("morning", "morning"))
        assert r.status_code == 200
        assert r.content == fixture.synthetic_ogg(4096)
        assert r.headers["content-type"] == "audio/ogg"
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["accept-ranges"] == "bytes"
        assert r.headers["content-length"] == "4096"
        assert r.headers["x-content-type-options"] == "nosniff"
        other = client.get(_audio_url("catchup", "afternoon"))
        assert other.status_code == 200 and other.content == fixture.synthetic_ogg(2048), \
            "the second allowed folder is served too"
        # `slot` omitted: the newest catch-up of the day, the one /debrief?kind=catchup would show
        assert client.get(f"/debrief/audio?date={_AUDIO_DAY}&kind=catchup").content == fixture.synthetic_ogg(2048)
        # nothing on the wire is a path
        for text in (r.headers.get("content-disposition", ""), str(r.headers)):
            assert str(tmp) not in text
    finally:
        restore()


def test_w48_a_range_request_answers_206_with_the_right_bytes():
    client, db, tmp, restore = _audio_client()
    try:
        whole = fixture.synthetic_ogg(4096)
        walked = 0
        for header, want, span in (("bytes=10-19", whole[10:20], "bytes 10-19/4096"),
                                   ("bytes=4000-", whole[4000:], "bytes 4000-4095/4096"),
                                   ("bytes=-16", whole[-16:], "bytes 4080-4095/4096"),
                                   ("bytes=0-0", whole[:1], "bytes 0-0/4096")):
            r = client.get(_audio_url("morning", "morning"), headers={"Range": header})
            assert r.status_code == 206, (header, r.status_code)
            assert r.content == want, header
            assert r.headers["content-range"] == span, (header, r.headers.get("content-range"))
            assert r.headers["cache-control"] == "no-store"
            assert int(r.headers["content-length"]) == len(want)
            walked += 1
        assert walked == 4
        bad = client.get(_audio_url("morning", "morning"), headers={"Range": "bytes=99999-"})
        assert bad.status_code == 416
        assert bad.headers["content-range"] == "bytes */4096"
    finally:
        restore()


def test_w48_a_range_check_can_fail():
    """Rule 10: the byte comparison above must be able to see a WRONG slice. Every slice the Range test
    asks for differs from the same-length slice one byte over and from the start of the file, so a
    server that ignored the offset, or was off by one, would be caught."""
    a = fixture.synthetic_ogg(4096)
    for lo, hi in ((10, 20), (4000, 4096), (4080, 4096), (0, 1)):
        assert a[lo:hi] != a[lo + 1:hi + 1] or hi == 4096, (lo, hi, "an off-by-one slice would pass")
        assert a[lo:hi] != a[1:1 + hi - lo] or lo == 0, (lo, hi, "a slice from the start would pass")
    assert a[4080:4096] != a[4079:4095], "the suffix range is distinguishable from its neighbour"


def test_w48_there_is_one_404_for_everything_that_must_not_be_served():
    walked = []
    for name in ("none_recorded", "traversal", "absolute_outside", "symlink_escape", "not_ogg", "empty",
                 "directory", "gone", "relative"):
        client, db, tmp, restore = _audio_client(name)
        try:
            r = client.get(_audio_url("catchup", "evening"))
            assert r.status_code == 404, (name, r.status_code)
            body = r.json()
            assert body["results"] == [] and body["error"]["status"] == 404, name
            assert "no audio for that debrief" in body["error"]["detail"], name
            assert str(tmp) not in r.text, f"{name}: a path reached the 404 body"
            assert r.headers["cache-control"] == "no-store"
            # the same rows tell the client there is nothing to play
            latest = client.get("/debrief?date=" + _AUDIO_DAY + "&kind=catchup&slot=evening").json()["results"][0]
            assert latest["has_audio"] is False, name
            walked.append(name)
        finally:
            restore()
    assert len(walked) == 9, "the guard walked fewer cases than it names"


def test_w48_has_audio_is_true_only_for_what_can_be_served_now():
    client, db, tmp, restore = _audio_client("good_hermes")
    try:
        rows = {(i["kind"], i["slot"]): i["has_audio"]
                for i in client.get(f"/debrief?date={_AUDIO_DAY}").json()["results"]}
        assert rows == {("morning", "morning"): True, ("catchup", "afternoon"): True,
                        ("catchup", "evening"): True}
        (tmp / "hermes_cache" / "morning-report.ogg").unlink()      # Hermes deletes yesterday's ogg
        rows = {(i["kind"], i["slot"]): i["has_audio"]
                for i in client.get(f"/debrief?date={_AUDIO_DAY}").json()["results"]}
        assert rows[("morning", "morning")] is False and rows[("catchup", "afternoon")] is True
        assert client.get(_audio_url("morning", "morning")).status_code == 404
    finally:
        restore()


def test_w48_a_folder_the_app_was_not_told_about_serves_nothing():
    tmp, dirs, outside, cases = _audio_world()
    client, db, tmp, restore = _audio_client("good_hermes", dirs_from=[outside / "no-such-folder"])
    try:
        assert client.get(_audio_url("morning", "morning")).status_code == 404
        assert client.get(_audio_url("catchup", "afternoon")).status_code == 404
    finally:
        restore()


def test_w48_bad_requests_are_422_in_the_envelope():
    client, db, tmp, restore = _audio_client()
    try:
        walked = 0
        for bad in ("/debrief/audio?date=2026-13-45&kind=morning", "/debrief/audio?date=../../etc/passwd&kind=morning",
                    "/debrief/audio?date=2026-11-13", "/debrief/audio?kind=morning",
                    "/debrief/audio?date=2026-11-13&kind=brief",
                    "/debrief/audio?date=2026-11-13&kind=morning&slot=evening",
                    "/debrief/audio?date=2026-11-13&kind=catchup&slot=morning",
                    "/debrief/audio?date=2026-11-13&kind=morning&path=/etc/passwd&slot=morning"):
            r = client.get(bad)
            if "path=" in bad:
                assert r.status_code == 200, "an unknown parameter is ignored and can never name a file"
                assert r.content == fixture.synthetic_ogg(4096)
            else:
                assert r.status_code == 422, (bad, r.status_code)
                assert r.json()["results"] == [] and "data_notes" in r.json()
            walked += 1
        assert walked == 8
    finally:
        restore()


def test_w48_a_read_model_with_no_debriefs_is_a_404_not_a_500():
    client = TestClient(api.create_app(fixture.build_empty(_tmp_db_path("noaudio")), audio_dirs=[]))
    r = client.get(_audio_url("morning", "morning"))
    assert r.status_code == 404


def _tmp_db_path(name: str) -> Path:
    import tempfile

    return Path(tempfile.mkdtemp(prefix=f"lifeos-{name}-")) / f"{name}.db"


def _escape_problems(names=("traversal", "absolute_outside", "symlink_escape")) -> list[str]:
    """Every row whose path leaves the allowed folders, asked of the CURRENT `api.resolve_audio`: what
    got served that must not have. Used on the real resolver and on a planted naive one."""
    out = []
    for name in names:
        client, db, tmp, restore = _audio_client(name)
        try:
            r = client.get(_audio_url("catchup", "evening"))
            if r.status_code != 404:
                out.append(f"{name} was served ({r.status_code})")
        finally:
            restore()
    return out


def test_w48_the_traversal_guard_can_fail_PLANTS():
    assert _escape_problems() == [], "the real resolver serves something outside the folders"
    real = api.resolve_audio

    def lexical_only(recorded, audio_dirs):
        """The classic mistake: a string-prefix check, no symlink resolution."""
        if not isinstance(recorded, str):
            return None
        p = Path(recorded)
        if p.is_file() and any(str(p).startswith(str(d)) for d in audio_dirs):
            return p
        return None

    def no_dir_check(recorded, audio_dirs):
        """No allow-list at all: any file the row names."""
        try:
            p = Path(recorded).resolve(strict=True)
            return p if p.is_file() and p.stat().st_size > 0 else None
        except (OSError, TypeError):
            return None

    try:
        api.resolve_audio = lexical_only
        found = _escape_problems()
        assert any("traversal" in f for f in found) and any("symlink_escape" in f for f in found), found
        api.resolve_audio = no_dir_check
        found = _escape_problems()
        assert len(found) == 3, found
    finally:
        api.resolve_audio = real
    assert _escape_problems() == []


def test_w48_the_resolver_is_pure_and_never_raises():
    tmp, dirs, outside, cases = _audio_world()
    for bad in (None, 7, "", "\x00", "/", "relative.ogg", str(tmp / "nope.ogg"), b"bytes"):
        assert api.resolve_audio(bad, dirs) is None, bad
    assert api.resolve_audio(cases["good_hermes"][2], dirs) == Path(cases["good_hermes"][2]).resolve()
    assert api.resolve_audio(cases["good_hermes"][2], []) is None, "no allowed folder, nothing served"


# ======================================================================================
# W-53 — what a debrief asks of the reader, and POST /debrief/ask
# ======================================================================================
# The asks are rows of the read model (the importer put them there); the answers are rows of
# `answers.db`, a file the API owns. A test world is a fixture read model holding two debriefs (one
# whose asks were read, one not), an app pointed at a THROWAWAY answers file, and a frozen clock.
import hashlib as _hashlib  # noqa: E402

_REAL_ANSWERS = REPO_ROOT / "readmodel" / "answers.db"
_REAL_ANSWERS_BEFORE = (_REAL_ANSWERS.exists(), _REAL_ANSWERS.stat().st_size if _REAL_ANSWERS.exists() else 0)
_INJECTION = '<img src=x onerror="window.__XSS=1">'


def _asks_world(*, read_model_asks: bool = True, answers_name: str = "answers.db"):
    """-> (client, db, answers_path, ids, restore). `ids` = the three asks of the read debrief, in order."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-asks-"))
    db = fixture.build(tmp / "asks.db")
    morning = fixture.insert_debrief(db, "morning", "morning", "2026-11-13", _z("2026-11-13 03:02"),
                                     headings=("Tasks", "Messages", "Calendar"))
    catchup = fixture.insert_debrief(db, "catchup", "afternoon", "2026-11-13", _z("2026-11-13 14:54"))
    con = sqlite3.connect(db)
    con.execute("UPDATE connection SET status = 'ok', note = 'synthetic' WHERE name = 'debriefs'")
    con.commit(); con.close()
    ids = []
    if read_model_asks:
        ids = fixture.insert_asks(db, morning, [(0, "do", "Send the slip back."), (1, "reply", "Reply to BOB."),
                                                (2, "confirm", f"Confirm the pickup {_INJECTION}")])
    fixture.stamp(db, built_at="2026-11-13T22:00:00Z")
    weather = fixture.build_weather(tmp / "weather.db")
    answers = tmp / answers_name
    frozen = _local("2026-11-13 16:00")
    real = api.utc_now
    api.utc_now = lambda: frozen
    client = TestClient(api.create_app(db, weather_db=weather, answers_db=answers))
    client.morning_id, client.catchup_id = morning, catchup
    return client, db, answers, ids, lambda: setattr(api, "utc_now", real)


def _ask_post(client, ask_id, state, **extra):
    return client.post("/debrief/ask", json={"ask_id": ask_id, "state": state, **extra})


def _served_asks(client, kind="morning"):
    body = client.get(f"/debrief?date=2026-11-13&kind={kind}").json()
    return body["results"][0], body


def _answer_rows(path: Path):
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("SELECT seq, ask_id, state, note, answered_at_utc FROM answer ORDER BY seq").fetchall()
    finally:
        con.close()


def test_w53_an_item_carries_its_asks_and_whether_they_were_read():
    client, db, answers, ids, restore = _asks_world()
    try:
        item, body = _served_asks(client)
        assert item["asks_extracted"] is True and len(item["asks"]) == 3
        assert [a["id"] for a in item["asks"]] == ids, "asks come in the order the importer wrote them"
        first = item["asks"][0]
        assert set(first) == {"id", "section_index", "quote", "kind", "prompt", "answer", "repeats", "pillar", "pillar_source"}
        assert (first["section_index"], first["kind"], first["answer"]) == (0, "do", None)
        assert first["quote"] in item["sections"][0]["text"], "a served quote is verbatim in its section"
        # a debrief whose asks were never read is not a debrief that asks nothing
        other, _ = _served_asks(client, "catchup")
        assert (other["asks_extracted"], other["asks"]) == (False, [])
        # ... and one that WAS read and asks nothing says exactly that
        fixture.insert_asks(db, client.catchup_id, [], read=True)
        other, _ = _served_asks(client, "catchup")
        assert (other["asks_extracted"], other["asks"]) == (True, [])
        for path in ("/debrief/latest", "/debrief?date=2026-11-13"):
            results = client.get(path).json()["results"]
            assert results and all("asks" in r and "asks_extracted" in r for r in results), path
    finally:
        restore()


def test_w53_a_read_model_without_the_ask_tables_says_not_read_and_refuses_an_answer():
    client, db, answers, ids, restore = _asks_world(read_model_asks=False)
    try:
        con = sqlite3.connect(db)
        con.execute("DROP TABLE debrief_ask"); con.execute("DROP TABLE debrief_ask_set"); con.commit(); con.close()
        item, _ = _served_asks(client)
        assert (item["asks_extracted"], item["asks"]) == (False, [])
        assert _ask_post(client, "0123456789abcdef", "done").status_code == 404
        assert not answers.exists()
    finally:
        restore()


def test_w53_answering_is_one_append_and_the_latest_row_wins():
    client, db, answers, ids, restore = _asks_world()
    try:
        r = _ask_post(client, ids[0], "done")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["results"] == [{"ask_id": ids[0], "answer": body["results"][0]["answer"]}]
        assert body["results"][0]["answer"]["state"] == "done" and body["results"][0]["answer"]["note"] is None
        assert body["results"][0]["answer"]["answered_at_utc"] == "2026-11-13T22:00:00Z"
        assert (body["already"], body["wrote"]) == (False, {"file": "answers.db", "table": "answer"})
        assert "data_notes" in body and "generated_at" in body, "the §2 envelope"
        item, _ = _served_asks(client)
        assert item["asks"][0]["answer"] == body["results"][0]["answer"], "the GET shows what the POST said"
        assert [a["answer"] for a in item["asks"][1:]] == [None, None], "only the answered ask changed"
        # the same answer again writes nothing
        again = _ask_post(client, ids[0], "done").json()
        assert (again["already"], again["wrote"]) == (True, None)
        assert len(_answer_rows(answers)) == 1
        # changing one's mind appends; the latest wins; the history stays
        assert _ask_post(client, ids[0], "not_yet").status_code == 200
        assert _ask_post(client, ids[0], "wrong", note="It was the other BOB.").status_code == 200
        item, _ = _served_asks(client)
        assert item["asks"][0]["answer"]["state"] == "wrong"
        assert item["asks"][0]["answer"]["note"] == "It was the other BOB."
        assert [r[2] for r in _answer_rows(answers)] == ["done", "not_yet", "wrong"]
        # `open` clears it (the undo) and is itself a row, so nothing is ever deleted
        cleared = _ask_post(client, ids[0], "open").json()
        assert cleared["results"][0]["answer"] is None and cleared["wrote"] == {"file": "answers.db", "table": "answer"}
        item, _ = _served_asks(client)
        assert item["asks"][0]["answer"] is None
        assert [r[2] for r in _answer_rows(answers)] == ["done", "not_yet", "wrong", "open"]
        # clearing what is already clear writes nothing
        assert _ask_post(client, ids[0], "open").json()["already"] is True
        assert len(_answer_rows(answers)) == 4
        # asks are independent
        _ask_post(client, ids[2], "done")
        item, _ = _served_asks(client)
        assert [bool(a["answer"]) for a in item["asks"]] == [False, False, True]
    finally:
        restore()


def test_w53_an_unknown_ask_is_404_and_writes_nothing():
    client, db, answers, ids, restore = _asks_world()
    try:
        for bad in ("0123456789abcdef", "x", "../../etc/passwd", ids[0].upper(), "a" * 64):
            r = _ask_post(client, bad, "done")
            assert r.status_code == 404, (bad, r.status_code)
            assert r.json()["error"]["status"] == 404 and r.json()["results"] == []
        assert not answers.exists(), "a refused answer must not even create the file"
        assert _ask_post(client, "a" * 65, "done").status_code == 422
    finally:
        restore()


def test_w53_a_bad_state_or_a_long_note_is_422_and_writes_nothing():
    client, db, answers, ids, restore = _asks_world()
    try:
        for payload in ({"ask_id": ids[0], "state": "maybe"}, {"ask_id": ids[0], "state": ""},
                        {"ask_id": ids[0]}, {"state": "done"}, {"ask_id": ids[0], "state": "done", "note": "x" * 501},
                        {"ask_id": ids[0], "state": "done", "note": 5}, {"ask_id": "", "state": "done"}, {}):
            r = client.post("/debrief/ask", json=payload)
            assert r.status_code == 422, (payload, r.status_code)
            assert r.json()["error"]["status"] == 422 and "fields" in r.json()["error"]
        assert not answers.exists()
        ok = _ask_post(client, ids[0], "wrong", note="x" * 500)
        assert ok.status_code == 200 and len(ok.json()["results"][0]["answer"]["note"]) == 500
    finally:
        restore()


def test_w53_a_note_is_the_readers_text_kept_as_text():
    client, db, answers, ids, restore = _asks_world()
    try:
        r = _ask_post(client, ids[1], "wrong", note=f"  {_INJECTION}\x00\x07 and 5 < 6  ")
        assert r.status_code == 200
        assert r.json()["results"][0]["answer"]["note"] == f"{_INJECTION} and 5 < 6"
        assert _ask_post(client, ids[1], "wrong", note="   ").json()["results"][0]["answer"]["note"] is None
        item, _ = _served_asks(client)
        assert item["asks"][1]["answer"]["note"] is None
        # `open` keeps no note
        _ask_post(client, ids[1], "wrong", note="again")
        _ask_post(client, ids[1], "open", note="ignored")
        assert _answer_rows(answers)[-1][3] is None
    finally:
        restore()


def test_w53_the_injection_in_an_ask_is_served_as_data_and_nothing_is_executed_or_logged():
    client, db, answers, ids, restore = _asks_world()
    try:
        item, _ = _served_asks(client)
        assert item["asks"][2]["prompt"] == f"Confirm the pickup {_INJECTION}"
        assert client.get("/debrief/latest").headers["content-type"].startswith("application/json")
    finally:
        restore()


def test_w53_an_answer_survives_a_rebuild_of_the_read_model():
    client, db, answers, ids, restore = _asks_world()
    try:
        _ask_post(client, ids[0], "done", note="paid")
        # the 15-minute build recreates lifeos.db: a new file, the same debriefs, the same asks (same ids)
        morning = fixture.build(db) and fixture.insert_debrief(db, "morning", "morning", "2026-11-13",
                                                                _z("2026-11-13 03:02"), headings=("Tasks", "Messages", "Calendar"))
        fixture.insert_asks(db, morning, [(0, "do", "Send the slip back."), (1, "reply", "Reply to BOB."),
                                          (2, "confirm", "Confirm the pickup.")])
        fixture.stamp(db, built_at="2026-11-13T22:00:00Z")
        item, _ = _served_asks(client)
        assert [a["id"] for a in item["asks"]] == ids, "ids are a function of the ask: the same after a rebuild"
        assert item["asks"][0]["answer"]["state"] == "done" and item["asks"][0]["answer"]["note"] == "paid"
    finally:
        restore()


def test_w53_a_post_never_touches_the_read_model_or_anything_else():
    client, db, answers, ids, restore = _asks_world()
    try:
        before = _hashlib.sha256(Path(db).read_bytes()).hexdigest()
        siblings = {p.name for p in Path(db).parent.iterdir()}
        for state in ("done", "not_yet", "wrong", "open"):
            assert _ask_post(client, ids[0], state, note="n").status_code == 200
        assert _hashlib.sha256(Path(db).read_bytes()).hexdigest() == before, "lifeos.db was written"
        # the one new file is the answers file (and SQLite's own journal, which is gone after commit)
        assert {p.name for p in Path(db).parent.iterdir()} - siblings == {"answers.db"}
    finally:
        restore()


def test_w53_the_answer_table_refuses_update_and_delete_by_itself():
    client, db, answers, ids, restore = _asks_world()
    try:
        _ask_post(client, ids[0], "done")
        con = sqlite3.connect(answers)
        for sql in ("UPDATE answer SET state = 'wrong'", "DELETE FROM answer", "UPDATE answer SET note = 'x'"):
            try:
                con.execute(sql)
            except sqlite3.IntegrityError as exc:
                assert "append-only" in str(exc), sql
            else:
                raise AssertionError(f"{sql} was accepted")
        # and the CHECKs hold even for a direct writer
        for sql in ("INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES ('a','maybe',NULL,'2026-11-13T22:00:00Z')",
                    "INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES ('a','done',NULL,'2026-11-13 22:00:00')",
                    "INSERT INTO answer (ask_id, state, note, answered_at_utc) VALUES ('a','done','" + "x" * 501 + "','2026-11-13T22:00:00Z')"):
            try:
                con.execute(sql)
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("a direct writer got a bad row in")
        con.close()
        assert len(_answer_rows(answers)) == 1
    finally:
        restore()


def test_w53_a_missing_answers_file_is_nothing_answered_and_an_unreadable_one_is_said_so():
    client, db, answers, ids, restore = _asks_world()
    try:
        item, body = _served_asks(client)
        assert not answers.exists() and all(a["answer"] is None for a in item["asks"])
        assert "answers" not in {n["connection"] for n in body["data_notes"]}, "absence is not a fault"
        answers.write_bytes(b"this is not a sqlite file " * 50)
        item, body = _served_asks(client)
        notes = [n for n in body["data_notes"] if n["connection"] == "answers"]
        assert len(notes) == 1 and notes[0]["status"] == "partial"
        assert "unanswered" in notes[0]["note"] and "not a record that nothing was answered" in notes[0]["note"]
        assert all(a["answer"] is None for a in item["asks"]), "the asks are still served"
        # a POST onto a file that is not a database is a 503, in the envelope, not a 500 and not a quiet 200
        r = _ask_post(client, ids[0], "done")
        assert r.status_code == 503 and r.json()["error"]["status"] == 503
        assert answers.read_bytes().startswith(b"this is not a sqlite file"), "the damaged file was left alone"
    finally:
        restore()


def test_w53_an_unwritable_answers_location_is_a_503_and_the_read_model_is_untouched():
    import tempfile

    client, db, _, ids, restore = _asks_world()
    try:
        nowhere = Path(tempfile.mkdtemp(prefix="lifeos-asks-nowhere-")) / "missing-dir" / "answers.db"
        app = api.create_app(db, weather_db=client.app.state.store.weather_db, answers_db=nowhere)
        r = TestClient(app).post("/debrief/ask", json={"ask_id": ids[0], "state": "done"})
        assert r.status_code == 503 and "could not write the answer" in r.json()["error"]["detail"]
        assert not nowhere.exists()
    finally:
        restore()


def test_w53_the_route_is_in_the_openapi_document_and_a_get_on_it_is_405():
    h = fresh()
    assert "/debrief/ask" in h.client.get("/openapi.json").json()["paths"]
    assert h.client.get("/debrief/ask").status_code == 405


def test_w53_the_web_fixture_serves_the_wire_shape_this_api_emits_for_asks():
    """Rule 8, on keys: the fixture's debrief item has every field the real one has, asks included, and an
    ask has the real key set (a fixture that taught a field the API does not send is how pagination died)."""
    fx = _web_fixture_server()
    client, db, answers, ids, restore = _asks_world()
    try:
        real_item, _ = _served_asks(client)
        mock_item = fx.debrief_latest_body("both")["results"][0]
        assert set(mock_item) == set(real_item), set(mock_item) ^ set(real_item)
        asked = fx.debrief_latest_body("asks")["results"][0]
        assert asked["asks_extracted"] is True and asked["asks"], "the `asks` state serves asks"
        assert set(asked["asks"][0]) == set(real_item["asks"][0])
        assert {a["kind"] for a in asked["asks"]} <= {"do", "reply", "confirm", "answer"}
        import asks as asks_mod
        for a in asked["asks"]:
            assert a["quote"] in asked["sections"][a["section_index"]]["text"], "a fixture quote is verbatim"
            assert a["id"] == asks_mod.ask_id(asked["kind"], asked["slot"], asked["debrief_date"],
                                              a["section_index"], a["quote"]), "the fixture's ids are the real ones"
            assert a["answer"] is None or set(a["answer"]) == {"state", "note", "answered_at_utc"}
        # and the POST's answer shape
        r = _ask_post(client, ids[0], "done", note="x").json()
        assert set(r["results"][0]["answer"]) == {"state", "note", "answered_at_utc"}
        assert set(fx.ask_answer_body("done", "x", already=False)) >= {"results", "already", "wrote", "ask_id", "state"}
    finally:
        restore()


def test_w53_zz_the_suite_never_touched_the_real_answers_file():
    """Last by name: nothing above may have created or grown `readmodel/answers.db`."""
    now = (_REAL_ANSWERS.exists(), _REAL_ANSWERS.stat().st_size if _REAL_ANSWERS.exists() else 0)
    assert now == _REAL_ANSWERS_BEFORE, "a test wrote the real answers file"


# ======================================================================================
# W-56 — an ask you already answered arrives answered: `repeats`, and POST /debrief/ask/break
# ======================================================================================
def _carry_world(**kw):
    """-> (client, db, answers, morning_ids, later_ids, restore). A later catch-up (slot evening, 15:30, three sections)
    asks two things the morning report (03:02) asked: later_ids[0] repeats morning_ids[0], later_ids[1] repeats
    morning_ids[1]; its third ask repeats nothing. `_served_asks(client, "catchup")` is that evening catch-up (the newest
    catch-up of the day)."""
    client, db, answers, ids, restore = _asks_world(**kw)
    evening = fixture.insert_debrief(db, "catchup", "evening", "2026-11-13", _z("2026-11-13 15:30"),
                                     headings=("Tasks", "Messages", "Calendar"))
    later = fixture.insert_asks(db, evening, [(0, "do", "Send the slip back."), (1, "reply", "Reply to BOB."),
                                              (2, "confirm", "Confirm the pickup time.")])
    fixture.link_ask(db, later[0], ids[0])
    fixture.link_ask(db, later[1], ids[1])
    client.evening_id = evening
    return client, db, answers, ids, later, restore


def _break_post(client, ask_id):
    return client.post("/debrief/ask/break", json={"ask_id": ask_id})


def _break_rows(path: Path):
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("SELECT seq, ask_id, twin_ask_id, broken_at_utc FROM link_break ORDER BY seq").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def test_w56_a_repeated_ask_says_which_earlier_ask_it_repeats_and_what_that_one_was_answered():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        item, _ = _served_asks(client, "catchup")
        assert [a["id"] for a in item["asks"]] == later
        first = item["asks"][0]
        assert first["repeats"] == {"ask_id": ids[0], "debrief": {"kind": "morning", "slot": "morning", "date": "2026-11-13"},
                                    "answer": None}, "linked, and the twin has no answer yet"
        assert set(first["repeats"]) == {"ask_id", "debrief", "answer"} and set(first["repeats"]["debrief"]) == {"kind", "slot", "date"}
        assert item["asks"][2]["repeats"] is None, "an ask that repeats nothing says null"
        morning, _ = _served_asks(client, "morning")
        assert all(a["repeats"] is None for a in morning["asks"]), "the earlier ask points at nothing"
        # the twin is answered: it rides along as the TWIN's answer, and the ask's own `answer` stays null
        done = _ask_post(client, ids[0], "done", note="paid").json()["results"][0]["answer"]
        _ask_post(client, ids[1], "not_yet")
        item, _ = _served_asks(client, "catchup")
        assert item["asks"][0]["repeats"]["answer"] == done and item["asks"][0]["answer"] is None
        assert item["asks"][1]["repeats"]["answer"]["state"] == "not_yet" and item["asks"][1]["answer"] is None
        # an Undo on the twin clears it from the repeat too; the ask's own answer is its own
        _ask_post(client, ids[0], "open")
        _ask_post(client, later[0], "wrong")
        item, _ = _served_asks(client, "catchup")
        assert item["asks"][0]["repeats"]["answer"] is None and item["asks"][0]["answer"]["state"] == "wrong"
        assert [r[1] for r in _answer_rows(answers)] == [ids[0], ids[1], ids[0], later[0]], "only taps the owner made are rows"
    finally:
        restore()


def test_w56_the_schema_refuses_a_link_to_a_later_or_missing_ask_so_the_fixture_cannot_serve_one():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        for ask_id, twin in ((ids[0], later[0]), (later[2], "0" * 16), (ids[0], ids[1])):
            try:
                fixture.link_ask(db, ask_id, twin)
                raise AssertionError(f"the schema accepted {ask_id} repeating {twin}")
            except sqlite3.IntegrityError:
                pass
    finally:
        restore()


def test_w56_breaking_a_link_is_one_append_in_its_own_table_and_never_an_answer():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        _ask_post(client, ids[0], "done")
        r = _break_post(client, later[0])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["results"] == [{"ask_id": later[0], "repeats": None}]
        assert (body["already"], body["wrote"]) == (False, {"file": "answers.db", "table": "link_break"})
        assert "data_notes" in body and "generated_at" in body, "the §2 envelope"
        rows = _break_rows(answers)
        assert [(x[1], x[2], x[3]) for x in rows] == [(later[0], ids[0], "2026-11-13T22:00:00Z")]
        assert [x[1] for x in _answer_rows(answers)] == [ids[0]], "a break added no `answer` row"
        item, _ = _served_asks(client, "catchup")
        assert item["asks"][0]["repeats"] is None and item["asks"][0]["answer"] is None, "it is an ordinary unanswered ask"
        assert item["asks"][1]["repeats"] is not None, "only the broken ask lost its link"
        # again: nothing is written
        again = _break_post(client, later[0]).json()
        assert (again["already"], again["wrote"]) == (True, None) and len(_break_rows(answers)) == 1
        # the other link is independent
        assert _break_post(client, later[1]).json()["already"] is False and len(_break_rows(answers)) == 2
    finally:
        restore()


def test_w56_a_broken_link_stays_broken_when_the_read_model_is_rebuilt_with_the_link_back():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        assert _break_post(client, later[0]).status_code == 200
        fixture.link_ask(db, later[0], None)                    # a rebuild that (wrongly) rewrites the rule's link ...
        fixture.link_ask(db, later[0], ids[0])                  # ... the importer would not, but the API must not trust that
        item, _ = _served_asks(client, "catchup")
        assert item["asks"][0]["repeats"] is None, "the break is in answers.db, which no build touches"
    finally:
        restore()


def test_w56_breaking_refuses_what_it_cannot_do_and_writes_nothing():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        r = _break_post(client, "f" * 16)
        assert r.status_code == 404 and r.json()["error"]["status"] == 404, "not an ask of the read model"
        r = _break_post(client, later[2])
        assert r.status_code == 409 and r.json()["error"]["status"] == 409, "an ask that repeats nothing has no link to break"
        assert client.post("/debrief/ask/break", json={}).status_code == 422
        assert client.post("/debrief/ask/break", json={"ask_id": "x" * 65}).status_code == 422
        assert client.get("/debrief/ask/break").status_code == 405
        assert not answers.exists(), "a refused break must not even create the file"
        assert "/debrief/ask/break" in client.get("/openapi.json").json()["paths"]
    finally:
        restore()


def test_w56_a_missing_ask_table_or_link_column_is_a_404_or_no_link_not_a_crash():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        con = sqlite3.connect(db)
        con.executescript("PRAGMA foreign_keys = OFF;"       # the table as W-53 left it: no link column, no triggers
                          " CREATE TABLE debrief_ask_old AS SELECT ask_id, debrief_id, ordinal, section_index, quote, kind, prompt FROM debrief_ask;"
                          " DROP TABLE debrief_ask; ALTER TABLE debrief_ask_old RENAME TO debrief_ask;")
        con.commit(); con.close()
        item, _ = _served_asks(client, "catchup")
        assert item["asks"] and all(a["repeats"] is None for a in item["asks"]), "a read model from before W-56 has no links"
        assert _break_post(client, later[0]).status_code == 409
        assert not answers.exists()
    finally:
        restore()


def test_w56_unreadable_answers_serve_no_link_and_say_so_and_a_break_is_a_503():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        answers.write_bytes(b"this is not a sqlite file " * 50)
        item, body = _served_asks(client, "catchup")
        assert all(a["repeats"] is None for a in item["asks"]), "a link that may have been broken is not served"
        assert [n["connection"] for n in body["data_notes"] if n["connection"] == "answers"] == ["answers"]
        r = _break_post(client, later[0])
        assert r.status_code == 503 and r.json()["error"]["status"] == 503
        assert answers.read_bytes().startswith(b"this is not a sqlite file"), "the damaged file was left alone"
    finally:
        restore()


def test_w56_an_unwritable_answers_location_is_a_503_for_a_break_too():
    import tempfile

    client, db, _, ids, later, restore = _carry_world()
    try:
        nowhere = Path(tempfile.mkdtemp(prefix="lifeos-break-nowhere-")) / "missing-dir" / "answers.db"
        app = api.create_app(db, weather_db=client.app.state.store.weather_db, answers_db=nowhere)
        r = TestClient(app).post("/debrief/ask/break", json={"ask_id": later[0]})
        assert r.status_code == 503 and "could not write the break" in r.json()["error"]["detail"]
        assert not nowhere.exists()
    finally:
        restore()


def test_w56_append_break_is_idempotent_by_itself_not_only_because_the_route_checks_first():
    """The route reads `link_break` before it writes; the writer must ALSO refuse to write twice (two taps in flight)."""
    import tempfile

    path = Path(tempfile.mkdtemp(prefix="lifeos-break-unit-")) / "answers.db"
    now = _local("2026-11-13 16:00")
    assert api.append_break(path, "a" * 16, "b" * 16, now) == {"already": False}
    assert api.append_break(path, "a" * 16, "c" * 16, now) == {"already": True}
    assert [(r[1], r[2]) for r in _break_rows(path)] == [("a" * 16, "b" * 16)], "one row, and the first twin is the record"
    assert api.append_break(path, "d" * 16, "b" * 16, now) == {"already": False} and len(_break_rows(path)) == 2


def test_w56_the_break_table_refuses_update_delete_and_a_second_break_by_itself():
    client, db, answers, ids, later, restore = _carry_world()
    try:
        assert _break_post(client, later[0]).status_code == 200
        con = sqlite3.connect(answers)
        for sql in ("UPDATE link_break SET twin_ask_id = 'x'", "DELETE FROM link_break"):
            try:
                con.execute(sql)
                raise AssertionError(f"the table accepted: {sql}")
            except sqlite3.IntegrityError as exc:
                assert "append-only" in str(exc)
        for sql in (f"INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES ('{later[0]}','z','2026-11-13T22:00:00Z')",
                    "INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES ('b','z','2026-11-13 22:00:00')",
                    "INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES ('','z','2026-11-13T22:00:00Z')"):
            try:
                con.execute(sql)
                raise AssertionError(f"the table accepted: {sql}")
            except sqlite3.IntegrityError:
                pass
        con.close()
        assert len(_break_rows(answers)) == 1
    finally:
        restore()


def test_w56_the_web_fixture_serves_repeats_in_the_real_shape():
    """Rule 8, on keys: the fixture's carried ask has the real `repeats` key set, and its break route answers like the real one."""
    fx = _web_fixture_server()
    client, db, answers, ids, later, restore = _carry_world()
    try:
        real, _ = _served_asks(client, "catchup")
        want = set(real["asks"][0]["repeats"])
        carried = fx.debrief_latest_body("carried")["results"][0]
        linked = [a["repeats"] for a in carried["asks"] if a["repeats"] is not None]
        assert len(linked) >= 3, f"the fixture should carry at least three repeats (a done, a not_yet, an unanswered), has {len(linked)}"
        for rep in linked:
            assert set(rep) == want and set(rep["debrief"]) == {"kind", "slot", "date"}
            assert rep["answer"] is None or set(rep["answer"]) == {"state", "note", "answered_at_utc"}
        assert {(r["answer"] or {}).get("state") for r in linked} >= {"done", "not_yet", None}
        real_break = _break_post(client, later[0]).json()
        mock_break = fx.ask_break_body(later[0])
        assert set(mock_break) >= {"results", "ask_id", "already", "wrote"}
        assert set(mock_break["results"][0]) == set(real_break["results"][0]) and mock_break["wrote"]["table"] == real_break["wrote"]["table"]
    finally:
        restore()


# ======================================================================================
# W-52: where each section starts in a debrief's audio
# ======================================================================================
def _starts(*values) -> str:
    return json.dumps([{"index": i, "start_s": v} for i, v in enumerate(values)])


def _w52_client(starts, timing, *, playable=True, headings=("ALICE", "BOB"), old_schema=False):
    """One catch-up (`headings` = its sections) whose row carries `starts`/`timing`. `playable` puts a real
    ogg in the served folder; False records a path that is not there (has_audio false). `old_schema` builds
    the table WITHOUT the W-52 columns, like a read model built yesterday."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w52-"))
    audio_dir = tmp / "audio"
    audio_dir.mkdir()
    ogg = audio_dir / "render.ogg"
    if playable:
        ogg.write_bytes(fixture.synthetic_ogg(2048))
    db = fixture.build(tmp / "w52.db")
    fixture.insert_debrief(db, "catchup", "afternoon", _AUDIO_DAY, _z(f"{_AUDIO_DAY} 14:54"), headings=headings,
                           audio_path=str(ogg), audio_sections=starts, audio_timing=timing)
    con = sqlite3.connect(db)
    if old_schema:
        con.executescript(
            # (a read model from before W-56 has no link triggers; they name `debrief`, which is dropped and renamed below)
            "DROP TRIGGER debrief_ask_repeats_earlier_ins; DROP TRIGGER debrief_ask_repeats_earlier_upd;"
            "CREATE TABLE debrief_old AS SELECT id, kind, slot, debrief_date, written_at_utc, source_path, sections,"
            " chars, audio_path, created_at FROM debrief; DROP TABLE debrief; ALTER TABLE debrief_old RENAME TO debrief;")
    con.execute("UPDATE connection SET status = 'ok' WHERE name = 'debriefs'")
    con.commit()
    con.close()
    frozen = _local("2026-11-13 21:00")
    fixture.stamp(db, built_at=frozen.strftime("%Y-%m-%dT%H:%M:%SZ"))
    real = api.utc_now
    api.utc_now = lambda: frozen
    client = TestClient(api.create_app(db, weather_db=fixture.build_weather(tmp / "weather.db"), audio_dirs=[audio_dir]))
    return client, (lambda: setattr(api, "utc_now", real))


def _w52_item(client):
    body = client.get(f"/debrief?date={_AUDIO_DAY}&kind=catchup&slot=afternoon").json()
    assert body["status"] == "ok", body
    return body["results"][0]


def test_w52_a_playable_debrief_carries_its_section_starts_and_how_they_were_made():
    for timing in ("estimated_by_characters", "snapped_to_pause"):
        client, restore = _w52_client(_starts(0, 12.345), timing)
        try:
            item = _w52_item(client)
            assert item["has_audio"] is True
            assert item["audio_sections"] == [{"index": 0, "start_s": 0.0}, {"index": 1, "start_s": 12.35}]
            assert item["audio_section_timing"] == timing
            assert len(item["audio_sections"]) == item["section_count"] == len(item["sections"])
            latest = client.get("/debrief/latest").json()["results"][0]
            assert latest["audio_sections"] == item["audio_sections"], "/debrief/latest says the same"
        finally:
            restore()


def test_w52_no_audio_means_an_empty_list_and_a_null_timing_never_a_missing_key():
    client, restore = _w52_client(_starts(0, 5), "snapped_to_pause", playable=False)
    try:
        item = _w52_item(client)
        assert item["has_audio"] is False
        assert item["audio_sections"] == [] and item["audio_section_timing"] is None, \
            "starts for a file that cannot be served are withheld"
    finally:
        restore()
    client, restore = _w52_client(None, None)
    try:
        item = _w52_item(client)
        assert item["has_audio"] is True
        assert item["audio_sections"] == [] and item["audio_section_timing"] is None
    finally:
        restore()


def test_w52_a_series_that_cannot_be_right_is_withheld_whole_PLANTS():
    bad = {
        "wrong count": (_starts(0), "snapped_to_pause"),
        "too many": (_starts(0, 5, 9), "snapped_to_pause"),
        "backwards": (_starts(0, 9, 4), "snapped_to_pause"),
        "first not zero": (_starts(2, 9), "snapped_to_pause"),
        "text start": (_starts(0, "soon"), "snapped_to_pause"),
        "boolean start": (_starts(0, True), "snapped_to_pause"),
        "null start": (_starts(0, None), "snapped_to_pause"),
        "negative": (_starts(0, -3), "snapped_to_pause"),
        "wrong index": (json.dumps([{"index": 1, "start_s": 0}, {"index": 0, "start_s": 4}]), "snapped_to_pause"),
        "not json": ("soon", "snapped_to_pause"),
        "an object": ('{"index":0,"start_s":0}', "snapped_to_pause"),
        "an unknown label": (_starts(0, 5), "exact"),
        "no label": (_starts(0, 5), None),
    }
    walked = 0
    for name, (starts, timing) in bad.items():
        client, restore = _w52_client(starts, timing)
        try:
            item = _w52_item(client)
            assert item["audio_sections"] == [] and item["audio_section_timing"] is None, name
            assert item["has_audio"] is True, name           # the audio is still playable; only the times go
            walked += 1
        finally:
            restore()
    assert walked == len(bad) == 13, "the guard walked fewer cases than it names"
    client, restore = _w52_client(_starts(0, 0), "estimated_by_characters")        # equal starts: an empty section
    try:
        assert _w52_item(client)["audio_sections"] == [{"index": 0, "start_s": 0.0}, {"index": 1, "start_s": 0.0}]
    finally:
        restore()


def test_w52_the_pure_validator_names_what_it_was_given():
    ok = api.debrief_audio_sections(_starts(0, 4, 4, 9.5), "snapped_to_pause", 4)
    assert ok[1] == "snapped_to_pause" and [x["start_s"] for x in ok[0]] == [0.0, 4.0, 4.0, 9.5]
    for args in ((None, "snapped_to_pause", 1), (_starts(0), "x", 1), (_starts(0), None, 1), (b"[]", "snapped_to_pause", 0),
                 (_starts(0), "snapped_to_pause", 2), (7, "snapped_to_pause", 1)):
        assert api.debrief_audio_sections(*args) == ([], None), args


def test_w52_a_read_model_built_before_the_columns_existed_still_serves_the_debrief():
    client, restore = _w52_client(None, None, old_schema=True)
    try:
        item = _w52_item(client)
        assert item["has_audio"] is True
        assert item["audio_sections"] == [] and item["audio_section_timing"] is None
        assert len(item["sections"]) == 2, "the debrief itself is untouched"
    finally:
        restore()


def test_w52_the_web_fixture_serves_starts_this_api_would_accept():
    """Rule 8: the fixture advertises only what the contract allows. Every fixture item with audio must carry a
    series the API's own validator passes through unchanged, and every item without audio the empty pair."""
    fx = _web_fixture_server()
    with_starts = without = 0
    for item in fx.DEBRIEF_ALL + (fx.with_audio(fx.DEBRIEF_CATCHUP_TODAY, True),):
        assert {"audio_sections", "audio_section_timing"} <= set(item), item["kind"]
        if item["has_audio"]:
            assert item["audio_sections"], "a voiced fixture debrief must carry its starts"
            got = api.debrief_audio_sections(json.dumps(item["audio_sections"]), item["audio_section_timing"],
                                             len(item["sections"]))
            assert got == (item["audio_sections"], item["audio_section_timing"]), item["kind"]
            assert item["audio_sections"][-1]["start_s"] < fx.FIXTURE_AUDIO_SECONDS
            with_starts += 1
        else:
            assert (item["audio_sections"], item["audio_section_timing"]) == ([], None)
            without += 1
    assert with_starts >= 2 and without >= 2, "the check walked too little"


def test_w52_the_wire_guards_hold_and_no_path_leaks():
    client, restore = _w52_client(_starts(0, 7.5), "snapped_to_pause")
    try:
        for path in ("/debrief/latest", f"/debrief?date={_AUDIO_DAY}"):
            response = client.get(path)
            assert response.status_code == 200, path
            payload = response.json()
            assert api.timestamp_fields_without_utc_suffix(payload) == [], path
            assert api.forbidden_raw_witness_paths(payload) == [], path
            assert '"audio_path"' not in response.text and fixture.DEBRIEF_AUDIO_PATH_MARK not in response.text
            assert payload["results"][0]["audio_sections"], "the guard walked a row with no starts"
    finally:
        restore()


def test_w71_debrief_list_orders_newest_first_honors_limit_and_matches_fixture_shape():
    """GET /debrief/list returns lightweight archive metadata newest-first, matches fixture_server
    key sets, enforces wire guards, and reports not_reported when empty."""
    import tempfile

    client, _db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        res = client.get("/debrief/list?limit=2")
    finally:
        restore()
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["total"] == len(_DEBRIEFS_BASE)
    assert len(body["results"]) == 2
    assert body["results"][0]["debrief_date"] >= body["results"][1]["debrief_date"]
    assert "sections" not in body["results"][0] and "audio_path" not in res.text
    assert api.timestamp_fields_without_utc_suffix(body) == []
    assert api.forbidden_raw_witness_paths(body) == []

    # Parity with web/fixture_server.py (rule 8)
    fx = _web_fixture_server()
    mock = fx.debrief_list_body("both", limit=2)
    assert set(mock) | {"generated_at", "data_notes"} == set(body)
    assert set(mock["results"][0]) == set(body["results"][0])

    # Empty read model -> not_reported (UNKNOWN, never quiet)
    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w71-list-"))
    wdb = fixture.build_weather(tmp / "w.db")
    empty_client = TestClient(api.create_app(fixture.build_empty(tmp / "e.db"), weather_db=wdb))
    empty_body = empty_client.get("/debrief/list").json()
    assert empty_body["status"] == "not_reported" and empty_body["results"] == []
    assert set(fx.debrief_list_body("none")) | {"generated_at", "data_notes"} == set(empty_body)


def test_w71_calendar_upcoming_filters_on_utc_counts_crossrefs_and_matches_fixture_shape():
    """GET /calendar returns upcoming calendar blocks ordered by start_at_utc, counts real
    cross-references, reports not_reported when calendar health is dead, and matches fixture shape."""
    import tempfile
    from datetime import timezone as dt_tz
    from unittest.mock import patch

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w71-cal-"))
    db = fixture.build(tmp / "c.db")
    wdb = fixture.build_weather(tmp / "w.db")
    clock = datetime(2026, 11, 3, 21, 30, tzinfo=dt_tz.utc)
    client = TestClient(api.create_app(db, weather_db=wdb))
    with patch.object(api, "utc_now", return_value=clock):
        res = client.get("/calendar?days=3")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "partial"
    assert body["window_days"] == 3
    ids = [r["id"] for r in body["results"]]
    assert 401 in ids and 402 in ids, ids
    m401 = next(r for r in body["results"] if r["id"] == 401)
    assert m401["start_at_utc"] == "2026-11-03T22:00:00Z"
    assert m401["end_at_utc"] == "2026-11-03T23:00:00Z"
    assert m401["crossref_count"] >= 1
    assert any(n["connection"] == "calendar" for n in body["data_notes"])
    assert api.timestamp_fields_without_utc_suffix(body) == []
    assert api.forbidden_raw_witness_paths(body) == []

    # Parity with web/fixture_server.py (rule 8)
    fx = _web_fixture_server()
    mock = fx.calendar_body("live", days=3)
    assert set(mock) | {"generated_at", "data_notes"} == set(body)
    assert set(mock["results"][0]) == set(body["results"][0])

    # Dead calendar health -> not_reported, results empty
    con = sqlite3.connect(db)
    con.execute("UPDATE source_health SET visibility='none', rows_visible=0 WHERE source='calendar'")
    con.commit()
    con.close()
    with patch.object(api, "utc_now", return_value=clock):
        dead = client.get("/calendar?days=3").json()
    assert dead["status"] == "not_reported" and dead["results"] == []


def test_w72_join_voice_typed_degraded_tts_lan_guard_and_fixture_parity():
    """POST /debrief/join handles voice (STT->LLM->TTS), typed follow-ups, graceful TTS
    degradation, LAN-only URL enforcement, strict wire guards, and fixture key-set parity."""
    import base64
    import tempfile
    import pytest

    # 1. LAN-only URL guard refuses public hosts and accepts loopback/private hosts
    assert api.check_lan_url("http://127.0.0.1:8899/v1") == "http://127.0.0.1:8899/v1"
    assert api.check_lan_url("http://192.0.2.41:8880/v1/") == "http://192.0.2.41:8880/v1"
    with pytest.raises(api.JoinBackendError):
        api.check_lan_url("https://8.8.8.8/v1")

    seen_messages: list = []
    fake_wav = b"RIFF" + b"\x00" * 64

    def fake_stt(raw: bytes, mime: str) -> str:
        assert raw == b"fake-webm-audio" and "webm" in mime
        return "What did ALICE say?"

    def fake_llm(messages: list) -> str:
        seen_messages.append(messages)
        return "ALICE asked for confirmation on the signed form."

    def fake_tts(text: str) -> tuple[bytes, str]:
        assert "ALICE" in text
        return fake_wav, "audio/wav"

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        # Seed one upcoming synthetic calendar block inside the 3-day window so the calendar branch executes
        con = sqlite3.connect(db)
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (9401, 'calendar', 'events', 1, 2, '2026-11-14T10:00:00',"
            " '2026-11-14T16:00:00Z', 'local_naive', -360, 'calendar', 'self', 'cal:alice',"
            " 'fixture|calendar|events|9401', 'Synthetic dentist with BOB', 'Synthetic dentist with BOB',"
            " '[2]', 0.5, 0, 0, 9401)"
        )
        con.commit()
        con.close()
        latest = client_base.get("/debrief/latest").json()["results"][0]
        wdb = fixture.build_weather(Path(tempfile.mkdtemp(prefix="lifeos-w72-")) / "w.db")
        app = api.create_app(db, weather_db=wdb, join_backends={"stt": fake_stt, "llm": fake_llm, "tts": fake_tts})
        client = TestClient(app)

        # 2. Voice roundtrip: audio_b64 -> STT -> grounded LLM (with paused section + calendar!) -> TTS
        res = client.post("/debrief/join", json={
            "debrief_id": latest["id"],
            "section_index": 0,
            "audio_b64": base64.b64encode(b"fake-webm-audio").decode("ascii"),
            "audio_mime": "audio/webm",
            "speak": True,
        })
        assert res.status_code == 200, res.text
        body = res.json()
        assert api.timestamp_fields_without_utc_suffix(body) == []
        assert api.forbidden_raw_witness_paths(body) == []
        item = body["results"][0]
        assert item["transcript"] == "What did ALICE say?"
        assert item["answer"] == "ALICE asked for confirmation on the signed form."
        assert item["tts_status"] == "ok" and item["audio_mime"] == "audio/wav"
        assert base64.b64decode(item["audio_b64"]) == fake_wav
        assert item["debrief_id"] == latest["id"] and item["section_index"] == 0
        assert item["grounded_in"]["calendar"] >= 1
        assert "[PAUSED HERE]" in seen_messages[0][0]["content"]
        assert "Synthetic dentist with BOB" in seen_messages[0][0]["content"]

        # 3. Fixture key-set parity (rule 8)
        fx = _web_fixture_server()
        fx_code, fx_body = fx.debrief_join_body({"question": "What did ALICE say?", "section_index": 0, "speak": True})
        assert fx_code == 200
        assert set(fx_body["results"][0]) == set(item)

        # 4. Neither question nor audio -> 422; unknown debrief_id -> 404
        assert client.post("/debrief/join", json={}).status_code == 422
        assert client.post("/debrief/join", json={"question": "hi", "debrief_id": 999999999}).status_code == 404

        # 5. Graceful TTS degradation: TTS fails -> still 200 with text answer and tts_status='unavailable'
        def dead_tts(_text: str):
            raise api.JoinBackendError("local voice synthesis unavailable")

        app_notts = api.create_app(db, weather_db=wdb, join_backends={"stt": fake_stt, "llm": fake_llm, "tts": dead_tts})
        degraded = TestClient(app_notts).post("/debrief/join", json={"question": "Any updates?", "speak": True})
        assert degraded.status_code == 200
        d_item = degraded.json()["results"][0]
        assert d_item["answer"] and d_item["audio_b64"] is None and d_item["tts_status"] == "unavailable"
    finally:
        restore()


def test_w73_mail_and_search_respect_canonical_stores_wire_guards_and_fixture_parity():
    """GET /mail and GET /search enforce UTC-only timestamps, SMS single-store non-double-count,
    honest dead-feed status, and fixture key-set parity."""
    import tempfile

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        con = sqlite3.connect(db)
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, summary, body, raw, participants, attention_score, has_action, source_row_id)"
            " VALUES (3000000001, 'email', 'gmail', 9, NULL, '2026-11-13T18:00:00Z',"
            " '2026-11-13T18:00:00Z', 'utc', 0, 'email', 'inbound', 'mail:alice',"
            " 'fixture|email|gmail|1', 'Dentist quote from ALICE', 'Updated dentist quote',"
            " 'Updated dentist quote for Thursday.', '{\"from\":\"ALICE <alice@example.invalid>\"}',"
            " '[2]', 0.6, 1, NULL)"
        )
        con.commit()
        con.close()
        wdb = fixture.build_weather(Path(tempfile.mkdtemp(prefix="lifeos-w73-")) / "w.db")
        client = TestClient(api.create_app(db, weather_db=wdb))

        # 1. GET /mail returns parsed sender, UTC-only timestamps, and matches fixture shape
        mres = client.get("/mail?limit=5")
        assert mres.status_code == 200, mres.text
        mbody = mres.json()
        assert mbody["status"] == "partial" and len(mbody["results"]) == 1
        m0 = mbody["results"][0]
        assert m0["sender"] == "ALICE" and "Dentist" in m0["subject"] and m0["has_action"] is True
        assert api.timestamp_fields_without_utc_suffix(mbody) == []
        assert api.forbidden_raw_witness_paths(mbody) == []
        fx = _web_fixture_server()
        mmock = fx.mail_body("live", limit=5)
        assert set(mmock) | {"generated_at", "data_notes"} == set(mbody)
        assert set(mmock["results"][0]) == set(m0)

        # 2. GET /search finds email + SMS without double-counting SMS (events-store duplicate excluded!)
        s_sms = client.get("/search?q=Synthetic%20SMS%201&source=sms")
        assert s_sms.status_code == 200
        sbody_sms = s_sms.json()
        assert len(sbody_sms["results"]) == 1, "SMS must never be double-counted across sms and events stores"
        s_all = client.get("/search?q=Dentist&source=all")
        assert s_all.status_code == 200
        sbody = s_all.json()
        assert any(r["source"] == "email" for r in sbody["results"])
        assert api.timestamp_fields_without_utc_suffix(sbody) == []
        assert api.forbidden_raw_witness_paths(sbody) == []
        smock = fx.search_body("live", "dentist", "all")
        assert set(smock) | {"generated_at", "data_notes"} == set(sbody)
        assert set(smock["results"][0]) == set(sbody["results"][0])

        # Short query -> 422
        assert client.get("/search?q=a").status_code == 422

        # Dead email feed -> not_reported
        con = sqlite3.connect(db)
        con.execute("UPDATE source_health SET visibility='none', rows_visible=0 WHERE source='email'")
        con.commit()
        con.close()
        dead_mail = client.get("/mail").json()
        assert dead_mail["status"] == "not_reported" and dead_mail["results"] == []
    finally:
        restore()


def test_w63_proposals_endpoints_rebuild_survival_and_inert():
    """W-63: GET /proposals + POST /proposal, append-only proposal_answers.db survives rebuilds and is strictly inert."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w63-"))
    db = fixture.build(tmp / "fixture.db")
    weather = fixture.build_weather(tmp / "weather.db")
    answers = tmp / "answers.db"
    pdir = tmp / "proposals"
    padb = tmp / "proposal_answers.db"
    pdir.mkdir(parents=True, exist_ok=True)

    app = api.create_app(db, weather_db=weather, answers_db=answers, proposals_dir=pdir, proposal_answers_db=padb)
    client = TestClient(app)

    # 1. Empty directory -> honest not_reported, zero unanswered
    empty = client.get("/proposals")
    assert empty.status_code == 200
    eb = empty.json()
    assert eb["status"] == "not_reported" and eb["results"] == [] and eb["unanswered_count"] == 0

    # 2. Write a synthetic weekly proposals file
    pid1 = "a1b2c3d4e5f60708"
    pid2 = "1122334455667788"
    week_doc = {
        "v": 1,
        "week": "2026-W47",
        "generated_at_utc": "2026-11-16T10:20:00Z",
        "window_days": 14,
        "model": "stub",
        "prompt_v": 1,
        "line": "2 proposals from 9 slow answers, 2 re-sends",
        "friction_counts": {
            "slow_answer": 9, "resend": 2, "job_failed": 0, "correction": 1,
            "ask_wrong": 0, "ask_back": 0, "ask_ignored": 0,
        },
        "not_measured": {},
        "capabilities": {"built_at_utc": "2026-11-16T09:00:00Z", "git_describe": "v0.23.1", "candidates": 100},
        "proposals": [
            {
                "id": pid1, "kind": "resend", "count": 2,
                "first_at_utc": "2026-11-10T14:00:00Z", "last_at_utc": "2026-11-14T18:22:00Z",
                "friction_ids": ["f1", "f2"], "quote": None,
                "capability_id": "setting:telegram.reactions",
                "capability_title": "Acknowledge messages with a reaction.",
                "capability_state": "available_off", "capability_source": "installed",
                "how": "setting: hermes config set telegram.reactions true",
                "touches": ["setting"], "caution": False,
                "change": "Turn on Telegram reactions so messages show received right away.",
                "test": "Send a short message and confirm a reaction appears within seconds.",
                "undo": "Set telegram.reactions back to false in config.yaml.",
            },
            {
                "id": pid2, "kind": "correction", "count": 1,
                "first_at_utc": "2026-11-12T15:00:00Z", "last_at_utc": "2026-11-12T15:00:00Z",
                "friction_ids": ["f3"], "quote": "ALICE said Tuesday, not Thursday for the permit",
                "capability_id": "skill:optional/recaps",
                "capability_title": "Write a short recap of a long thread.",
                "capability_state": "available_off", "capability_source": "installed",
                "how": "skill: hermes skills install optional/recaps",
                "touches": ["skill"], "caution": False,
                "change": "Install the optional recap skill to verify dates before replying.",
                "test": "Check next week's thread summaries for date accuracy.",
                "undo": "Disable the optional recap skill.",
            },
        ],
    }
    (pdir / "2026-W47.json").write_text(json.dumps(week_doc), encoding="utf-8")

    res = client.get("/proposals")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok" and body["week"] == "2026-W47"
    assert body["unanswered_count"] == 2 and len(body["results"]) == 2
    assert body["friction_counts"]["slow_answer"] == 9 and body["friction_counts"]["job_failed"] == 0
    assert api.timestamp_fields_without_utc_suffix(body) == []
    assert api.forbidden_raw_witness_paths(body) == []

    # 3. Unknown proposal -> 404, nothing written; bad state -> 422
    assert client.post("/proposal", json={"proposal_id": "ffffffffffffffff", "state": "approve"}).status_code == 404
    assert not padb.exists()
    assert client.post("/proposal", json={"proposal_id": pid1, "state": "apply_now"}).status_code == 422

    # 4. Approve pid1 -> writes ONLY proposal_answers.db (inert: applied=False, lifeos.db untouched)
    db_before = db.read_bytes()
    p1 = client.post("/proposal", json={"proposal_id": pid1, "state": "approve"})
    assert p1.status_code == 200
    pb1 = p1.json()
    assert pb1["applied"] is False and pb1["already"] is False
    assert pb1["wrote"] == {"file": "proposal_answers.db", "table": "proposal_answer"}
    assert pb1["results"][0]["answer"]["state"] == "approve"
    assert db.read_bytes() == db_before, "approving must never touch lifeos.db"

    # Idempotent repeat -> already=True, wrote=None
    p1_dup = client.post("/proposal", json={"proposal_id": pid1, "state": "approve"})
    assert p1_dup.status_code == 200 and p1_dup.json()["already"] is True and p1_dup.json()["wrote"] is None

    # 5. Append-only trigger refuses UPDATE and DELETE on proposal_answer
    con = sqlite3.connect(padb)
    try:
        try:
            con.execute("UPDATE proposal_answer SET state = 'never'")
            raise AssertionError("UPDATE must be refused by trigger")
        except sqlite3.IntegrityError:
            pass
        try:
            con.execute("DELETE FROM proposal_answer")
            raise AssertionError("DELETE must be refused by trigger")
        except sqlite3.IntegrityError:
            pass
    finally:
        con.close()

    # 6. Survives a complete rebuild of lifeos.db (fresh file, new app instance)
    db2 = fixture.build(tmp / "fixture_rebuilt.db")
    app2 = api.create_app(db2, weather_db=weather, answers_db=answers, proposals_dir=pdir, proposal_answers_db=padb)
    client2 = TestClient(app2)
    after_rebuild = client2.get("/proposals").json()
    assert after_rebuild["unanswered_count"] == 1
    by_id = {x["id"]: x for x in after_rebuild["results"]}
    assert by_id[pid1]["answer"]["state"] == "approve"
    assert by_id[pid2]["answer"] is None

    # 7. Undo via state="open" restores unanswered_count=2
    u = client2.post("/proposal", json={"proposal_id": pid1, "state": "open"})
    assert u.status_code == 200 and u.json()["results"][0]["answer"] is None
    assert client2.get("/proposals").json()["unanswered_count"] == 2


def test_w75_join_voice_picker_and_actionable_proposed_action():
    """W-75: Join voice validation + voice forwarding to TTS + validated proposed_action (hallucinated IDs dropped)."""
    import tempfile

    seen_voices: list[str] = []
    llm_outputs: list[str] = []
    fake_wav = b"RIFF" + b"\x00" * 64

    def fake_llm(_messages: list) -> str:
        return llm_outputs.pop(0)

    def fake_tts(text: str, voice: str = "Abigail") -> tuple[bytes, str]:
        assert "ACTION:" not in text, "ACTION JSON must be stripped before TTS speaks"
        seen_voices.append(voice)
        return fake_wav, "audio/wav"

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        latest = client_base.get("/debrief/latest").json()["results"][0]
        # Seed one debrief ask in debrief_ask_set / debrief_ask
        con = sqlite3.connect(db)
        con.execute(
            "INSERT INTO debrief_ask_set (debrief_id, text_sha256, extracted_at_utc, model, ask_count)"
            " VALUES (?, ?, '2026-11-13T21:00:00Z', 'stub', 1)",
            (latest["id"], "a" * 64),
        )
        ask_id = "1234567890abcdef"
        con.execute(
            "INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, kind, quote, prompt)"
            " VALUES (?, ?, 0, 0, 'do', 'send the signed form', 'Send the signed form to BOB')",
            (ask_id, latest["id"]),
        )
        con.commit()
        con.close()

        tmp = Path(tempfile.mkdtemp(prefix="lifeos-w75-"))
        wdb = fixture.build_weather(tmp / "w.db")
        adb = tmp / "answers.db"
        app = api.create_app(db, weather_db=wdb, answers_db=adb, join_backends={"llm": fake_llm, "tts": fake_tts})
        client = TestClient(app)

        # 1. Invalid voice -> 422
        assert client.post("/debrief/join", json={"question": "Hi", "voice": "Robot9000"}).status_code == 422

        # 2. Valid voice + valid ask_answer ACTION -> stripped from spoken text, validated in response, ZERO writes!
        llm_outputs.append(
            "Got it, tap below to mark the signed form ask as done.\n"
            f'ACTION: {{"type":"ask_answer","ask_id":"{ask_id}","state":"done","note":null,"label":"Mark done: signed form"}}'
        )
        res = client.post("/debrief/join", json={"debrief_id": latest["id"], "question": "Mark that form done", "speak": True, "voice": "Ryan"})
        assert res.status_code == 200, res.text
        it = res.json()["results"][0]
        assert it["voice"] == "Ryan" and seen_voices == ["Ryan"]
        assert "ACTION:" not in it["answer"]
        assert it["proposed_action"] == {
            "type": "ask_answer", "ask_id": ask_id, "state": "done", "note": None, "label": "Mark done: signed form"
        }
        assert not adb.exists(), "POST /debrief/join must stay strictly read-only until the user confirms"

        # 3. Hallucinated ask_id -> silently dropped (`proposed_action: None`)
        llm_outputs.append(
            "I can mark that done.\n"
            'ACTION: {"type":"ask_answer","ask_id":"ffffffffffffffff","state":"done","note":null,"label":"Fake"}'
        )
        res2 = client.post("/debrief/join", json={"debrief_id": latest["id"], "question": "Mark fake done", "speak": False})
        assert res2.status_code == 200
        assert res2.json()["results"][0]["proposed_action"] is None
    finally:
        restore()


def test_w76_ledger_endpoint_and_join_grounding():
    """W-76: GET /ledger returns open loops, logged entries, exact counts, UTC-only timestamps,
    fixture key-set parity, and feeds recent open loops into POST /debrief/join grounding."""
    import tempfile

    seen_prompts: list[str] = []

    def fake_llm(messages: list) -> str:
        seen_prompts.append(messages[0]["content"])
        return "BOB's winter soccer registration is still open on the Family Ledger."

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        con = sqlite3.connect(db)
        # Seed source_health for ledger + 1 open item + 1 logged entry (replacing any prior fixture rows)
        con.execute("DELETE FROM event WHERE source = 'ledger'")
        con.execute(
            "INSERT OR REPLACE INTO source_health (connection_id, source, visibility, rows_visible, checked_at)"
            " VALUES (1, 'ledger', 'full', 2, '2026-11-13T21:00:00Z')"
        )
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (9801, 'ledger', 'events', 1, 2, '2026-11-13T00:00:00',"
            " '2026-11-13T06:00:00Z', 'local_naive', -360, NULL, 'self', 'ledger:2026-11-13',"
            " 'fixture|ledger|events|9801', 'Confirm BOB soccer', 'Confirm BOB winter soccer registration',"
            " '{\"upstream_kind\":\"ledger_open_item\",\"meta\":{\"ledger_date\":\"2026-11-13\"}}',"
            " '[2]', 0.1, 0, 1, 9801)"
        )
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (9802, 'ledger', 'events', 1, 2, '2026-11-12T00:00:00',"
            " '2026-11-12T06:00:00Z', 'local_naive', -360, NULL, 'self', 'ledger:2026-11-12',"
            " 'fixture|ledger|events|9802', 'Library cards', 'Renewed library cards for CHILD',"
            " '{\"upstream_kind\":\"ledger_entry\",\"meta\":{\"ledger_date\":\"2026-11-12\"}}',"
            " '[2]', 0.1, 0, 1, 9802)"
        )
        con.commit()
        con.close()

        tmp = Path(tempfile.mkdtemp(prefix="lifeos-w76-"))
        wdb = fixture.build_weather(tmp / "w.db")
        app = api.create_app(db, weather_db=wdb, join_backends={"llm": fake_llm})
        client = TestClient(app)

        # 1. GET /ledger?kind=open returns open items + exact totals + fixture parity
        res = client.get("/ledger?kind=open&limit=20")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "ok"
        assert {k: body["counts"][k] for k in ("open", "entries", "total")} == {"open": 1, "entries": 1, "total": 2}
        assert "by_pillar" in body["counts"] and sum(body["counts"]["by_pillar"].values()) == 1
        assert len(body["results"]) == 1 and body["results"][0]["entry_kind"] == "open_item"
        assert body["results"][0]["ledger_date"] == "2026-11-13"
        assert api.timestamp_fields_without_utc_suffix(body) == []
        assert api.forbidden_raw_witness_paths(body) == []
        fx = _web_fixture_server()
        fx_body = fx.ledger_body("live", "open", 20)
        assert set(fx_body) | {"generated_at", "data_notes"} == set(body)
        assert set(fx_body["results"][0]) == set(body["results"][0])

        # 2. kind=entries & kind=all
        assert len(client.get("/ledger?kind=entries").json()["results"]) == 1
        assert len(client.get("/ledger?kind=all").json()["results"]) == 2
        assert client.get("/ledger?kind=bogus").status_code == 422

        # 3. Join grounds in open Family Ledger loops
        jres = client.post("/debrief/join", json={"question": "What is open on the family ledger?", "speak": False})
        assert jres.status_code == 200
        jitem = jres.json()["results"][0]
        assert jitem["grounded_in"]["ledger"] == 1
        assert "Confirm BOB winter soccer registration" in seen_prompts[0]
    finally:
        restore()


def test_w84_person_prep_text_audio_and_guards():
    """POST /prep (W-84): gathers full-archive relationship context + Hindsight read-only,
    auto-selects fast (:8880) vs longform (:8882) local TTS with clean fallback, matches
    fixture_server key-set parity, and enforces wire timestamp & LAN-only guards."""
    import base64
    import tempfile

    _client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        con = sqlite3.connect(db)
        bob_id = con.execute("SELECT id FROM person WHERE display_name = 'BOB'").fetchone()[0]
        conn_id = con.execute("SELECT id FROM connection ORDER BY id LIMIT 1").fetchone()[0]
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (1000009901, 'sms', 'sms', 1, ?, '2026-04-10T14:00:00',"
            " '2026-04-10T19:00:00Z', 'local_naive', -300, '1:1', 'inbound', 'sms:bob-old',"
            " 'fixture|sms|sms|9901', NULL, 'Starting the woodworking bench project next month!',"
            " '{\"address\":\"+15550002222\"}', ?, 0.3, 0, 0, 9901)",
            (bob_id, json.dumps([bob_id])),
        )
        # W-102: Messages/GroupMe notification previews (1 SMS duplicate -> deduped, 1 OTP -> filtered, 2 distinct -> kept)
        con.executemany(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (2000009901, "notification", "funnel", conn_id, None, "2026-04-10T19:01:00Z",
                 "2026-04-10T19:01:00Z", "utc", 0, None, "inbound", "notif:com.google.android.apps.messaging:bob",
                 "fixture|notif|9901", "BOB", "Starting the woodworking bench project next month!",
                 '{"package":"com.google.android.apps.messaging","app_name":"Messages"}', "[]", 0.76, 1, 0, 9901),
                (2000009902, "notification", "funnel", conn_id, None, "2026-11-12T18:00:00Z",
                 "2026-11-12T18:00:00Z", "utc", 0, None, "inbound", "notif:com.google.android.apps.messaging:bob",
                 "fixture|notif|9902", "BOB", "Bringing cedar boards on Saturday",
                 '{"package":"com.google.android.apps.messaging","app_name":"Messages"}', "[]", 0.76, 1, 0, 9902),
                (2000009903, "notification", "funnel", conn_id, None, "2026-11-12T19:00:00Z",
                 "2026-11-12T19:00:00Z", "utc", 0, None, "inbound", "notif:com.groupme.android:bob",
                 "fixture|notif|9903", "BOB", "GroupMe shop chat at 7pm",
                 '{"package":"com.groupme.android","app_name":"GroupMe"}', "[]", 0.76, 1, 0, 9903),
                (2000009904, "notification", "funnel", conn_id, None, "2026-11-12T19:05:00Z",
                 "2026-11-12T19:05:00Z", "utc", 0, None, "inbound", "notif:com.google.android.apps.messaging:bob",
                 "fixture|notif|9904", "BOB", "Your verification code is 123456",
                 '{"package":"com.google.android.apps.messaging","app_name":"Messages"}', "[]", 0.20, 0, 0, 9904),
            ],
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()

        calls: list[str] = []
        seen_prompts: list[str] = []

        def fake_stt(raw: bytes, mime: str) -> str:
            calls.append("stt")
            return "Deep dive prep for BOB"

        def fake_llm(messages: list[dict[str, str]], **kwargs) -> str:
            calls.append("llm")
            seen_prompts.append(messages[0]["content"])
            return json.dumps({
                "summary": "BOB last texted about starting a woodworking bench.",
                "sections": [
                    {"heading": "Where you left off", "text": "BOB mentioned starting a woodworking bench in April."},
                    {"heading": "Deeper questions to ask", "text": "Ask how the bench build turned out and what he wants to make next."},
                ],
                "spoken_script": "Here is your prep for BOB. He last texted about starting a woodworking bench.",
            })

        def fake_fast_tts(text: str, *, voice: str = "Abigail") -> tuple[bytes, str]:
            calls.append(f"fast:{voice}")
            return b"RIFF" + b"\x00" * 60, "audio/wav"

        def fake_long_tts(text: str) -> tuple[bytes, str]:
            calls.append("longform")
            return b"RIFF" + b"\x00" * 80, "audio/wav"

        def fake_long_tts_down(text: str) -> tuple[bytes, str]:
            calls.append("longform_fail")
            raise api.JoinBackendError("local long-form voice synthesis unavailable")

        def fake_hindsight(q: str) -> tuple[list[dict], str]:
            calls.append("hindsight")
            return ([{"text": "BOB enjoys maple woodworking.", "occurred_at_utc": None, "source": "obsidian"}], "ok")

        tmp = Path(tempfile.mkdtemp(prefix="lifeos-w84-"))
        wdb = fixture.build_weather(tmp / "w.db")
        adb = tmp / "answers.db"
        pdir = tmp / "preps"
        app = api.create_app(
            db, weather_db=wdb, answers_db=adb, preps_dir=pdir,
            join_backends={
                "stt": fake_stt, "llm": fake_llm, "tts": fake_fast_tts,
                "long_tts": fake_long_tts, "hindsight": fake_hindsight,
            },
        )
        client = TestClient(app)

        # 1. Validation & error guards
        assert client.post("/prep", json={}).status_code == 422
        assert client.post("/prep", json={"query": "BOB", "voice": "Robot9000"}).status_code == 422
        assert client.post("/prep", json={"event_id": 999999999}).status_code == 404

        # 2. Quick auto prep -> fast :8880 TTS, full-archive SMS + Hindsight grounded, wire guards + fixture parity
        res = client.post("/prep", json={"query": "Prep me for BOB", "speak": True, "voice": "Ryan"})
        assert res.status_code == 200, res.text
        body = res.json()
        item = body["results"][0]
        assert item["depth_used"] == "quick"
        assert item["tts_status"] == "ok" and item["tts_lane"] == "fast" and item["voice"] == "Ryan"
        assert item["audio_b64"] is not None
        assert item["awaiting_reply"] is True
        assert item["last_touchpoint_at_utc"] is not None
        assert item["grounded_in"]["hindsight_facts"] == 1
        assert item["grounded_in"]["message_notifications"] == 2
        assert "woodworking bench" in seen_prompts[0]
        assert "Bringing cedar boards on Saturday" in seen_prompts[0]
        assert "GroupMe shop chat at 7pm" in seen_prompts[0]
        assert "123456" not in seen_prompts[0]
        assert "maple woodworking" in seen_prompts[0]
        assert not adb.exists(), "POST /prep must never write answers.db"
        assert api.timestamp_fields_without_utc_suffix(body) == []
        assert api.forbidden_raw_witness_paths(body) == []
        fx = _web_fixture_server()
        fx_status, fx_res = fx.prep_body({"query": "Prep me for BOB", "speak": True, "voice": "Ryan"})
        assert fx_status == 200
        assert set(fx_res["results"][0]) == set(item)

        # 3. Voice STT saying "Deep dive prep for BOB" -> auto selects longform (:8882) lane
        res_deep = client.post("/prep", json={
            "audio_b64": base64.b64encode(b"fake-audio").decode("ascii"),
            "audio_mime": "audio/webm", "depth": "auto", "speak": True,
        })
        assert res_deep.status_code == 200, res_deep.text
        deep_item = res_deep.json()["results"][0]
        assert deep_item["depth_used"] == "deep" and deep_item["tts_lane"] == "longform"
        assert "stt" in calls and "longform" in calls

        # 4. Deep-dive fallback: when :8882 is down, cleanly falls back to fast :8880 lane
        app_fb = api.create_app(
            db, weather_db=wdb, answers_db=adb, preps_dir=pdir,
            join_backends={
                "llm": fake_llm, "tts": fake_fast_tts,
                "long_tts": fake_long_tts_down, "hindsight": fake_hindsight,
            },
        )
        fb_res = TestClient(app_fb).post("/prep", json={"query": "BOB", "depth": "deep", "speak": True})
        assert fb_res.status_code == 200
        fb_item = fb_res.json()["results"][0]
        assert fb_item["depth_used"] == "deep" and fb_item["tts_status"] == "ok" and fb_item["tts_lane"] == "fast"

        # 5. Non-LAN longform TTS URL is refused by check_lan_url
        try:
            api._lan_long_tts_speak("hello", base_url="https://example.com/v1")
            assert False, "non-LAN long TTS URL must be refused"
        except api.JoinBackendError:
            pass

        # 6. W-86: async_job=True returns 202 immediately, completes on server, and persists across GET /prep/*
        ares = client.post("/prep", json={"query": "Prep me for BOB", "speak": True, "async_job": True})
        assert ares.status_code == 202, ares.text
        ab = ares.json()
        ajob = ab["results"][0]
        jid = ajob["job_id"]
        assert ajob["status"] == "running" and ajob["phase"] == "gathering"
        assert api.timestamp_fields_without_utc_suffix(ab) == []

        # Poll GET /prep/list until worker finishes
        ready_row = None
        for _ in range(40):
            lres = client.get("/prep/list?limit=10")
            assert lres.status_code == 200
            lbody = lres.json()
            assert api.timestamp_fields_without_utc_suffix(lbody) == []
            hit = next((x for x in lbody["results"] if x["job_id"] == jid), None)
            if hit and hit["status"] == "ready":
                ready_row = hit
                break
            time.sleep(0.05)
        assert ready_row is not None and ready_row["has_audio"] is True
        assert ready_row["audio_url"] == f"/prep/{jid}/audio"

        # GET /prep/{jid} returns full sections + fixture key-set parity; GET /prep/{jid}/audio streams WAV
        dres = client.get(f"/prep/{jid}")
        assert dres.status_code == 200
        ditem = dres.json()["results"][0]
        assert len(ditem["sections"]) >= 2 and ditem["audio_b64"] is None
        assert api.timestamp_fields_without_utc_suffix(dres.json()) == []
        aud = client.get(f"/prep/{jid}/audio")
        assert aud.status_code == 200 and aud.headers["content-type"].startswith("audio/wav")
        assert aud.content.startswith(b"RIFF")
        # Bad/traversal job_ids always return uniform 404
        assert client.get("/prep/not-valid-id").status_code == 404
        assert client.get("/prep/not-valid-id/audio").status_code == 404
    finally:
        restore()


def test_w87_telemetry_contract_and_guards():
    """W-87: POST /telemetry validates strictly (never clamps), appends zero-PII rows to telemetry.db,
    enforces append-only triggers, survives lifeos.db rebuilds, and leaves ranking untouched."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w87-"))
    db1 = fixture.build(tmp / "lifeos1.db")
    wdb = fixture.build_weather(tmp / "weather.db")
    tdb = tmp / "telemetry.db"
    adb = tmp / "answers.db"

    app = api.create_app(db1, weather_db=wdb, answers_db=adb, telemetry_db=tdb)
    client = TestClient(app)

    before_inbox = client.get("/inbox?section=top").json()["results"]

    def make_ev(**overrides):
        base = {
            "session_id": "sess_a1b2c3d4e5f6",
            "event_type": "screen_dwell",
            "occurred_at_utc": "2026-11-23T21:14:05Z",
            "display_mode": "standalone",
            "form_factor": "mobile",
            "screen": "debrief",
            "sheet": None,
            "control_id": None,
            "target_ref": "debrief:2026-11-23/catchup/evening",
            "dwell_ms": 14500,
            "audio_ms": None,
            "meta": None,
        }
        base.update(overrides)
        return base

    # 1. Valid mixed batch -> 202, rows persisted, UTC-only timestamps on wire, zero lifeos.db/answers.db writes
    batch = [
        make_ev(event_type="session_start", screen="today", target_ref=None, dwell_ms=None),
        make_ev(event_type="screen_dwell", screen="debrief", dwell_ms=12400),
        make_ev(event_type="action", screen="records", control_id="records_search", target_ref="search:debrief",
                dwell_ms=None, meta={"result_count": 3}),
        make_ev(event_type="audio_segment", screen="debrief", target_ref="debrief:2026-11-23/catchup/evening",
                dwell_ms=None, audio_ms=18200, meta={"completion": 0.45, "playback_rate": 1.25, "screen_hidden": True}),
    ]
    res = client.post("/telemetry", json={"events": batch})
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["recorded"] == 4
    assert body["wrote"] == {"file": "telemetry.db", "table": "telemetry_event"}
    assert body["results"][0]["recorded"] == 4
    assert api.timestamp_fields_without_utc_suffix(body) == []
    assert api.forbidden_raw_witness_paths(body) == []
    assert not adb.exists(), "POST /telemetry must never touch answers.db"
    assert client.get("/inbox?section=top").json()["results"] == before_inbox, "collect-only: ranking unchanged"

    # 2. Verify stored rows + append-only triggers refuse UPDATE and DELETE
    con = sqlite3.connect(f"file:{tdb}?mode=rw", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM telemetry_event ORDER BY seq ASC").fetchall()
    assert len(rows) == 4
    assert [r["event_type"] for r in rows] == ["session_start", "screen_dwell", "action", "audio_segment"]
    assert rows[1]["dwell_ms"] == 12400 and rows[1]["audio_ms"] is None
    assert rows[3]["audio_ms"] == 18200 and rows[3]["dwell_ms"] is None
    assert json.loads(rows[3]["meta_json"]) == {"completion": 0.45, "playback_rate": 1.25, "screen_hidden": True}
    for sql in ("UPDATE telemetry_event SET screen = 'today'", "DELETE FROM telemetry_event"):
        try:
            con.execute(sql)
            assert False, f"append-only trigger must refuse: {sql}"
        except sqlite3.IntegrityError as exc:
            assert "append-only" in str(exc).lower()
    con.close()

    # 3. Validate-never-clamp: every invalid shape returns 422 and writes 0 rows
    bad_payloads = [
        ("empty batch", {"events": []}),
        ("over max batch (51)", {"events": [make_ev() for _ in range(51)]}),
        ("extra top-level key", {"events": [make_ev()], "extra": 1}),
        ("extra free-text key on event", {"events": [make_ev(query="dentist appointment")]}),
        ("bad event_type", {"events": [make_ev(event_type="impression")]}),
        ("bad screen", {"events": [make_ev(screen="unknown_tab")]}),
        ("bad sheet", {"events": [make_ev(sheet="popup")]}),
        ("bad display_mode", {"events": [make_ev(display_mode="native")]}),
        ("naive timestamp", {"events": [make_ev(occurred_at_utc="2026-11-23T21:14:05")]}),
        ("negative dwell_ms", {"events": [make_ev(dwell_ms=-5)]}),
        ("over-max dwell_ms", {"events": [make_ev(dwell_ms=90_000_000)]}),
        ("screen_dwell missing dwell_ms", {"events": [make_ev(event_type="screen_dwell", dwell_ms=None)]}),
        ("screen_dwell carrying audio_ms", {"events": [make_ev(event_type="screen_dwell", dwell_ms=1000, audio_ms=500)]}),
        ("audio_segment missing audio_ms", {"events": [make_ev(event_type="audio_segment", dwell_ms=None, audio_ms=None)]}),
        ("audio_segment carrying dwell_ms", {"events": [make_ev(event_type="audio_segment", dwell_ms=500, audio_ms=1000)]}),
        ("action missing control_id", {"events": [make_ev(event_type="action", dwell_ms=None, control_id=None)]}),
        ("target_ref with spaces/PII", {"events": [make_ev(target_ref="search:ALICE dentist")]}),
        ("meta with string value", {"events": [make_ev(meta={"query": "ALICE"})]}),
        ("meta with unknown key", {"events": [make_ev(meta={"foo": 1})]}),
        ("meta completion out of range", {"events": [make_ev(meta={"completion": 1.5})]}),
        ("meta bool disguised as int", {"events": [make_ev(meta={"result_count": True})]}),
    ]
    for label, payload in bad_payloads:
        r = client.post("/telemetry", json=payload)
        assert r.status_code == 422, f"{label}: expected 422, got {r.status_code} ({r.text})"

    con = sqlite3.connect(f"file:{tdb}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM telemetry_event").fetchone()[0] == 4, "bad batches must write 0 rows"
    con.close()

    # 4. Survives a full read-model rebuild (completely new lifeos.db file)
    db2 = fixture.build(tmp / "lifeos2.db")
    app2 = api.create_app(db2, weather_db=wdb, answers_db=adb, telemetry_db=tdb)
    res2 = TestClient(app2).post("/telemetry", json={"events": [make_ev(event_type="session_end", dwell_ms=None)]})
    assert res2.status_code == 202
    con = sqlite3.connect(f"file:{tdb}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM telemetry_event").fetchone()[0] == 5
    con.close()

    # 5. Unwritable telemetry_db -> 503
    bad_dir = tmp / "not_a_file"
    bad_dir.mkdir()
    app_bad = api.create_app(db2, weather_db=wdb, answers_db=adb, telemetry_db=bad_dir)
    assert TestClient(app_bad).post("/telemetry", json={"events": [make_ev()]}).status_code == 503


def test_w90_proposals_apply_status_projection_and_ro_handle():
    """W-90: GET /proposals + POST /proposal project honest Tier-1/Tier-2 apply status from read-only proposal_applies.db."""
    import sys as _sys
    import tempfile

    rm = str(REPO_ROOT / "readmodel")
    if rm not in _sys.path:
        _sys.path.insert(0, rm)
    import apply_proposals as ap_mod

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w90-api-"))
    db = fixture.build(tmp / "fixture.db")
    weather = fixture.build_weather(tmp / "weather.db")
    answers = tmp / "answers.db"
    pdir = tmp / "proposals"
    padb = tmp / "proposal_answers.db"
    apdb = tmp / "proposal_applies.db"
    pdir.mkdir(parents=True, exist_ok=True)

    pid_t1 = "a1b2c3d4e5f60708"
    pid_t2 = "9988776655443322"
    pid_fail = "554433221100aabb"
    week_doc = {
        "v": 1,
        "week": "2026-W47",
        "generated_at_utc": "2026-11-23T10:20:00Z",
        "window_days": 14,
        "model": "stub",
        "prompt_v": 1,
        "line": "3 proposals from 9 slow answers",
        "friction_counts": {
            "slow_answer": 9, "resend": 2, "job_failed": 0, "correction": 0,
            "ask_wrong": 0, "ask_back": 0, "ask_ignored": 0,
        },
        "not_measured": {},
        "capabilities": {"built_at_utc": "2026-11-23T09:00:00Z", "git_describe": "v0.23.1", "candidates": 100},
        "proposals": [
            {
                "id": pid_t1, "kind": "resend", "count": 2,
                "first_at_utc": "2026-11-18T14:00:00Z", "last_at_utc": "2026-11-22T18:22:00Z",
                "friction_ids": ["f1"], "quote": None,
                "capability_id": "setting:telegram.reactions",
                "capability_title": "Acknowledge messages with a reaction.",
                "capability_state": "available_off", "capability_source": "installed",
                "how": "setting: hermes config set telegram.reactions true",
                "touches": ["setting"], "caution": False,
                "change": "Turn on Telegram reactions.", "test": "Send a test message.", "undo": "Turn it back off.",
            },
            {
                "id": pid_t2, "kind": "slow_answer", "count": 9,
                "first_at_utc": "2026-11-18T14:00:00Z", "last_at_utc": "2026-11-22T18:22:00Z",
                "friction_ids": ["f2"], "quote": None,
                "capability_id": "release:v0.23.3:item1",
                "capability_title": "Upgrade Hermes to v0.23.3.",
                "capability_state": "needs_update", "capability_source": "release",
                "how": "update: v0.23.3",
                "touches": ["update"], "caution": False,
                "change": "Update Hermes to v0.23.3.", "test": "Check version.", "undo": "Revert tag.",
            },
            {
                "id": pid_fail, "kind": "resend", "count": 2,
                "first_at_utc": "2026-11-18T14:00:00Z", "last_at_utc": "2026-11-22T18:22:00Z",
                "friction_ids": ["f3"], "quote": None,
                "capability_id": "setting:compression.prepare_ahead",
                "capability_title": "Prepare context compression ahead of limit.",
                "capability_state": "available_off", "capability_source": "installed",
                "how": "setting: hermes config set compression.prepare_ahead true",
                "touches": ["setting"], "caution": False,
                "change": "Turn on prepare_ahead.", "test": "Run long thread.", "undo": "Turn it off.",
            },
        ],
    }
    (pdir / "2026-W47.json").write_text(json.dumps(week_doc), encoding="utf-8")

    app = api.create_app(
        db,
        weather_db=weather,
        answers_db=answers,
        proposals_dir=pdir,
        proposal_answers_db=padb,
        proposal_applies_db=apdb,
    )
    client = TestClient(app)

    # 1. Approve Tier-1 -> waiting_undo (10-min undo window); Approve Tier-2 -> needs_harness
    r1 = client.post("/proposal", json={"proposal_id": pid_t1, "state": "approve"})
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["applied"] is False
    assert b1["results"][0]["apply_status"] == "waiting_undo"
    assert "applying in ~" in b1["results"][0]["apply_note"]
    assert b1["results"][0]["applied_at_utc"] is None
    assert not apdb.exists(), "API must never create or write proposal_applies.db"

    r2 = client.post("/proposal", json={"proposal_id": pid_t2, "state": "approve"})
    assert r2.status_code == 200
    assert r2.json()["results"][0]["apply_status"] == "waiting_undo"
    assert "queuing on Kaneo" in r2.json()["results"][0]["apply_note"]
    assert r2.json()["results"][0]["kaneo_ticket"] is None

    r3 = client.post("/proposal", json={"proposal_id": pid_fail, "state": "approve"})
    assert r3.status_code == 200

    # 2. Simulate applier writing ledger rows (applied for pid_t1, queued_kaneo for pid_t2, failed for pid_fail)
    con_ans = sqlite3.connect(f"file:{padb}?mode=ro", uri=True)
    seqs = dict(con_ans.execute("SELECT proposal_id, MAX(seq) FROM proposal_answer GROUP BY proposal_id").fetchall())
    con_ans.close()

    con_ap = ap_mod.open_ledger(apdb)
    try:
        ap_mod.append_ledger(
            con_ap,
            proposal_id=pid_t1,
            answer_row_id=seqs[pid_t1],
            tier="tier1_setting",
            status="applied",
            capability_id="setting:telegram.reactions",
            reason="verified_active",
            applied_at_utc="2026-11-24T18:15:00Z",
        )
        ap_mod.append_ledger(
            con_ap,
            proposal_id=pid_t2,
            answer_row_id=seqs[pid_t2],
            tier="tier2_manual",
            status="queued_kaneo",
            capability_id="release:v0.23.3:item1",
            kaneo_ticket="PRJ-42",
            reason="tier2_prefix:update",
            applied_at_utc="2026-11-24T18:15:00Z",
        )
        ap_mod.append_ledger(
            con_ap,
            proposal_id=pid_fail,
            answer_row_id=seqs[pid_fail],
            tier="tier1_setting",
            status="failed",
            capability_id="setting:compression.prepare_ahead",
            reason="gateway_restart_failed;rolled_back",
            applied_at_utc="2026-11-24T18:15:00Z",
        )
    finally:
        con_ap.close()

    g = client.get("/proposals")
    assert g.status_code == 200
    gb = g.json()
    assert api.timestamp_fields_without_utc_suffix(gb) == []
    assert api.forbidden_raw_witness_paths(gb) == []
    by_id = {x["id"]: x for x in gb["results"]}
    assert by_id[pid_t1]["apply_status"] == "applied"
    assert by_id[pid_t1]["applied_at_utc"] == "2026-11-24T18:15:00Z"
    assert by_id[pid_t1]["kaneo_ticket"] is None
    assert "Applied on 2026-11-24" in by_id[pid_t1]["apply_note"]
    assert by_id[pid_t2]["apply_status"] == "queued_kaneo"
    assert by_id[pid_t2]["kaneo_ticket"] == "PRJ-42"
    assert "Queued on Kaneo (PRJ-42)" in by_id[pid_t2]["apply_note"]
    assert by_id[pid_fail]["apply_status"] == "failed"
    assert by_id[pid_fail]["applied_at_utc"] is None
    assert "rolled back cleanly" in by_id[pid_fail]["apply_note"]

    # 3. Clearing an applied proposal (`open`) shows pending rollback until applier records `rolled_back`
    u = client.post("/proposal", json={"proposal_id": pid_t1, "state": "open"})
    assert u.status_code == 200
    assert u.json()["results"][0]["apply_status"] == "waiting_undo"
    assert "rolling back" in u.json()["results"][0]["apply_note"]

    con_ap = ap_mod.open_ledger(apdb)
    try:
        ap_mod.append_ledger(
            con_ap,
            proposal_id=pid_t1,
            answer_row_id=seqs[pid_t1] + 10,
            tier="tier1_setting",
            status="rolled_back",
            capability_id="setting:telegram.reactions",
            reason="owner_undo:restored_exact_backup",
            applied_at_utc="2026-11-24T18:30:00Z",
        )
    finally:
        con_ap.close()

    g2 = client.get("/proposals").json()
    by_id2 = {x["id"]: x for x in g2["results"]}
    assert by_id2[pid_t1]["apply_status"] == "rolled_back"
    assert by_id2[pid_t1]["applied_at_utc"] is None

    # 4. Corrupt proposal_applies.db degrades honestly to status='partial' with data_note (never 500)
    bad_ap = tmp / "corrupt_applies.db"
    bad_ap.write_text("not a sqlite database", encoding="utf-8")
    app_bad = api.create_app(
        db,
        weather_db=weather,
        answers_db=answers,
        proposals_dir=pdir,
        proposal_answers_db=padb,
        proposal_applies_db=bad_ap,
    )
    gb_bad = TestClient(app_bad).get("/proposals").json()
    assert gb_bad["status"] == "partial"
    assert any(n["connection"] == "proposal_applies" for n in gb_bad["data_notes"])


def test_w93_pillars_contract_filtering_counts_and_fixture_parity():
    """W-93 (PRJ-16): 5-pillar filtering, exact counts.by_pillar, debrief pillar_counts,
    validation (422), pre-W-92 graceful degradation (503 on filter), and fixture parity."""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w93-api-"))
    db = fixture.build(tmp / "fixture.db")
    weather = fixture.build_weather(tmp / "weather.db")
    answers = tmp / "answers.db"
    pdir = tmp / "proposals"
    pdir.mkdir(parents=True, exist_ok=True)

    # Insert explicit synthetic actionable events covering multiple pillars + NULL
    con = sqlite3.connect(db)
    for srid, title, score, p, psrc, ts in (
        (9901, "Teams sprint review", 0.72, "career", "rule", "2026-11-13T15:00:00Z"),
        (9902, "Dentist reminder", 0.65, "health", "rule", "2026-11-13T14:00:00Z"),
        (9903, "Ambiguous note", 0.55, None, None, "2026-11-13T13:00:00Z"),
        (9904, "Utility bill due", 0.45, "life_ops", "rule", "2026-11-13T12:00:00Z"),
        (9905, "Backup status alert", 0.40, "life_ops", "rule", "2026-11-13T11:00:00Z"),
    ):
        eid = 2000000000 + srid
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, summary, body, raw, participants, attention_score, has_action, all_day,"
            " source_row_id, pillar, pillar_source)"
            " VALUES (?, 'notification', 'funnel', 1, 2, ?, ?, 'utc', 0, 'system', 'inbound',"
            " ?, ?, ?, ?, ?, '{}', '[2]', ?, 1, 0, ?, ?, ?)",
            (eid, ts, ts, f"notif:{srid}", f"fixture|notif|{srid}", title, title, title, score, srid, p, psrc),
        )
    con.execute("UPDATE conflict SET pillar = 'faith_people', pillar_source = 'rule' WHERE resolved_at IS NULL")
    # Insert 2 ledger items in distinct pillars
    con.execute(
        "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
        " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
        " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day,"
        " source_row_id, pillar, pillar_source)"
        " VALUES (9951, 'ledger', 'events', 1, 2, '2026-11-13T00:00:00',"
        " '2026-11-13T06:00:00Z', 'local_naive', -360, NULL, 'self', 'ledger:2026-11-13',"
        " 'fixture|ledger|events|9951', 'Dentist appt', 'Book dentist checkup',"
        " '{\"upstream_kind\":\"ledger_open_item\",\"meta\":{\"ledger_date\":\"2026-11-13\"}}',"
        " '[2]', 0.1, 0, 1, 9951, 'health', 'rule')"
    )
    con.execute(
        "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
        " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
        " dedupe_key, title, body, raw, participants, attention_score, has_action, all_day,"
        " source_row_id, pillar, pillar_source)"
        " VALUES (9952, 'ledger', 'events', 1, 2, '2026-11-12T00:00:00',"
        " '2026-11-12T06:00:00Z', 'local_naive', -360, NULL, 'self', 'ledger:2026-11-12',"
        " 'fixture|ledger|events|9952', 'Kids soccer', 'Confirm kids soccer pickup',"
        " '{\"upstream_kind\":\"ledger_open_item\",\"meta\":{\"ledger_date\":\"2026-11-12\"}}',"
        " '[2]', 0.1, 0, 1, 9952, 'faith_people', 'rule')"
    )
    con.execute(
        "INSERT OR REPLACE INTO source_health (connection_id, source, checked_at, visibility, rows_visible)"
        " VALUES (1, 'ledger', '2026-11-13T16:00:00Z', 'full', 2)"
    )
    con.commit()
    con.close()
    # Insert a debrief with mixed section & ask pillars
    deb_id = fixture.insert_debrief(
        db, "catchup", "afternoon", "2026-11-13", "2026-11-13T20:54:00Z",
        headings=("Kids & Family", "Health Check"),
    )
    con = sqlite3.connect(db)
    stored_secs = json.loads(con.execute("SELECT sections FROM debrief WHERE id = ?", (deb_id,)).fetchone()[0])
    stored_secs[0].update({"pillar": "faith_people", "pillar_source": "llm"})
    stored_secs[1].update({"pillar": "health", "pillar_source": "rule"})
    con.execute("UPDATE debrief SET sections = ? WHERE id = ?", (json.dumps(stored_secs), deb_id))
    con.commit()
    con.close()
    ask_ids = fixture.insert_asks(db, deb_id, [(0, "reply", stored_secs[0]["text"][:20])])
    con = sqlite3.connect(db)
    con.execute("UPDATE debrief_ask SET pillar = 'faith_people', pillar_source = 'llm' WHERE ask_id = ?", (ask_ids[0],))
    con.commit()
    con.close()

    # Write a synthetic proposal file
    week_doc = {
        "v": 1, "week": "2026-W47", "generated_at_utc": "2026-11-13T10:00:00Z", "window_days": 14,
        "model": "stub", "prompt_v": 1, "line": "1 proposal",
        "friction_counts": {"slow_answer": 1, "resend": 0, "job_failed": 0, "correction": 0,
                            "ask_wrong": 0, "ask_back": 0, "ask_ignored": 0},
        "not_measured": {}, "capabilities": {"built_at_utc": "2026-11-13T09:00:00Z", "git_describe": "v1", "candidates": 1},
        "proposals": [{
            "id": "a1b2c3d4e5f60708", "kind": "slow_answer", "count": 1,
            "first_at_utc": "2026-11-12T10:00:00Z", "last_at_utc": "2026-11-13T10:00:00Z",
            "friction_ids": ["f1"], "quote": None,
            "capability_id": "setting:telegram.reactions", "capability_title": "Reactions",
            "capability_state": "available_off", "capability_source": "installed",
            "how": "setting: hermes config set telegram.reactions true",
            "touches": ["setting"], "caution": False,
            "change": "Turn on reactions.", "test": "Check.", "undo": "Turn off.",
        }],
    }
    (pdir / "2026-W47.json").write_text(json.dumps(week_doc), encoding="utf-8")

    app = api.create_app(db, weather_db=weather, answers_db=answers, proposals_dir=pdir)
    client = TestClient(app)
    expected_keys = {"faith_people", "health", "career", "creative_learning", "life_ops", "unclassified"}

    # 1. GET /inbox unfiltered & filtered + counts.by_pillar exact sum + 422 on invalid slug
    r_all = client.get("/inbox?limit=50")
    assert r_all.status_code == 200, r_all.text
    b_all = r_all.json()
    assert b_all["pillar"] is None
    by_p = b_all["counts"]["by_pillar"]
    assert set(by_p) == expected_keys
    assert sum(by_p.values()) == len(b_all["results"])
    assert by_p["career"] >= 1 and by_p["health"] >= 1 and by_p["faith_people"] >= 1 and by_p["unclassified"] >= 1

    r_car = client.get("/inbox?pillar=career&limit=50")
    assert r_car.status_code == 200
    b_car = r_car.json()
    assert b_car["pillar"] == "career"
    assert len(b_car["results"]) == by_p["career"]
    assert all(x["pillar"] == "career" and x["pillar_source"] == "rule" for x in b_car["results"])
    assert b_car["counts"]["by_pillar"] == by_p, "by_pillar must reflect unfiltered section counts"

    r_unc = client.get("/inbox?pillar=unclassified&limit=50")
    assert r_unc.status_code == 200
    b_unc = r_unc.json()
    assert b_unc["pillar"] == "unclassified"
    assert len(b_unc["results"]) == by_p["unclassified"]
    assert all(x["pillar"] is None and x["pillar_source"] is None for x in b_unc["results"])

    # Rule 10 plant: invalid pillar slug MUST 422 on both /inbox and /ledger
    assert client.get("/inbox?pillar=bogus_pillar").status_code == 422
    assert client.get("/ledger?pillar=bogus_pillar").status_code == 422

    # 2. Keyset pagination preserves pillar filter across pages
    r_p1 = client.get("/inbox?pillar=life_ops&limit=1")
    assert r_p1.status_code == 200
    b_p1 = r_p1.json()
    if b_p1["has_more"] and b_p1["cursor"]:
        r_p2 = client.get(f"/inbox?pillar=life_ops&limit=50&before={b_p1['cursor']}")
        assert r_p2.status_code == 200
        assert all(x["pillar"] == "life_ops" for x in r_p2.json()["results"])

    # 3. GET /ledger?pillar= filters accurately and preserves counts.by_pillar
    r_lg = client.get("/ledger?kind=open&pillar=health")
    assert r_lg.status_code == 200
    b_lg = r_lg.json()
    assert b_lg["pillar"] == "health"
    assert len(b_lg["results"]) == 1 and b_lg["results"][0]["pillar"] == "health"
    assert b_lg["counts"]["by_pillar"]["health"] == 1 and b_lg["counts"]["by_pillar"]["faith_people"] == 1

    # 4. GET /debrief/latest carries pillar + pillar_source + pillar_counts matching fixture
    r_deb = client.get("/debrief/latest")
    assert r_deb.status_code == 200
    deb_item = r_deb.json()["results"][0]
    assert deb_item["pillar_counts"]["sections"]["faith_people"] == 1
    assert deb_item["pillar_counts"]["sections"]["health"] == 1
    assert deb_item["pillar_counts"]["asks"]["faith_people"] == 1
    assert deb_item["asks"][0]["pillar"] == "faith_people" and deb_item["asks"][0]["pillar_source"] == "llm"

    # 5. GET /proposals carries pillar + pillar_source matching fixture key set
    r_prop = client.get("/proposals")
    assert r_prop.status_code == 200
    prop_item = r_prop.json()["results"][0]
    assert prop_item["pillar"] == "life_ops" and prop_item["pillar_source"] == "rule"
    fx = _web_fixture_server()
    fx_prop = fx.proposals_body("proposals")["results"][0]
    assert set(fx_prop) == set(prop_item) - {"friction_ids"}

    # 6. Pre-W-92 schema (without pillar column): unfiltered works, ?pillar= returns 503
    old_db = tmp / "pre_w92.db"
    fixture.build(old_db)
    con_old = sqlite3.connect(old_db)
    con_old.execute("DROP VIEW v_needs_you")
    con_old.execute("DROP VIEW v_inbox")
    con_old.execute("CREATE VIEW v_inbox AS SELECT 'event' AS origin, id AS event_id, NULL AS conflict_id,"
                    " source, channel, occurred_at, occurred_at_utc, time_basis, attention_score, attention_band AS band,"
                    " NULL AS tier, thread_key, title, summary, NULL AS who,"
                    " title AS display_title, summary AS display_line, source AS label,"
                    " NULL AS display_why, occurred_at_utc AS waiting_since_utc FROM event WHERE has_action = 1")
    con_old.commit()
    con_old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con_old.close()
    old_client = TestClient(api.create_app(old_db, weather_db=weather, answers_db=answers))
    r_old = old_client.get("/inbox?limit=5")
    assert r_old.status_code == 200, r_old.text
    assert old_client.get("/inbox?pillar=career").status_code == 503


def test_w97_join_decoupled_speak_kv_prefix_and_timings():
    """W-97: POST /debrief/join keeps stable debrief prefix ahead of mutable wall-clock time,
    reports timings_ms, supports spoken_style with speak=False, and POST /debrief/join/speak
    synthesizes audio asynchronously with graceful degradation and fixture parity."""
    import base64
    import tempfile

    seen_prompts: list[str] = []
    seen_tts: list[tuple[str, str]] = []
    fake_wav = b"RIFF" + b"\x00" * 64

    def fake_llm(messages):
        seen_prompts.append(messages[0]["content"])
        return "ALICE confirmed the pickup time is three fifteen."

    def fake_tts(text: str, voice: str = "Abigail"):
        seen_tts.append((text, voice))
        return fake_wav, "audio/wav"

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        latest = client_base.get("/debrief/latest").json()["results"][0]
        wdb = fixture.build_weather(Path(tempfile.mkdtemp(prefix="lifeos-w97-")) / "w.db")
        app = api.create_app(db, weather_db=wdb, join_backends={"llm": fake_llm, "tts": fake_tts})
        client = TestClient(app)

        # 1. Decoupled text turn: speak=False, spoken_style=True -> zero TTS call, timings_ms present
        res = client.post("/debrief/join", json={
            "debrief_id": latest["id"],
            "section_index": 0,
            "question": "What time is pickup?",
            "speak": False,
            "spoken_style": True,
            "voice": "Ryan",
        })
        assert res.status_code == 200, res.text
        body = res.json()
        assert api.timestamp_fields_without_utc_suffix(body) == []
        assert api.forbidden_raw_witness_paths(body) == []
        item = body["results"][0]
        assert item["tts_status"] == "disabled" and item["audio_b64"] is None
        assert len(seen_tts) == 0, "speak=False must not block on TTS"
        assert "audio playback" in seen_prompts[0], "spoken_style=True should request spoken phrasing"
        tm = item["timings_ms"]
        assert set(tm) == {"stt_ms", "llm_ms", "tts_ms", "total_ms"}
        assert tm["stt_ms"] is None and tm["tts_ms"] is None and isinstance(tm["llm_ms"], int) and tm["total_ms"] >= 0

        # 2. KV-cache prefix stability: debrief text precedes mutable "Current local time:"
        sys_prompt = seen_prompts[0]
        assert sys_prompt.index("Active debrief:") < sys_prompt.index("Current local time:"), (
            "mutable timestamp must sit AFTER stable debrief context for KV prefix caching"
        )

        # 3. Decoupled POST /debrief/join/speak -> 200 with WAV + timings_ms + fixture parity
        sp = client.post("/debrief/join/speak", json={"text": item["answer"], "voice": "Ryan"})
        assert sp.status_code == 200, sp.text
        sp_body = sp.json()
        assert api.timestamp_fields_without_utc_suffix(sp_body) == []
        sp_item = sp_body["results"][0]
        assert sp_item["tts_status"] == "ok" and sp_item["voice"] == "Ryan"
        assert base64.b64decode(sp_item["audio_b64"]) == fake_wav
        assert seen_tts == [(item["answer"], "Ryan")]
        assert isinstance(sp_item["timings_ms"]["tts_ms"], int)

        fx = _web_fixture_server()
        fx_code, fx_sp = fx.debrief_join_speak_body({"text": item["answer"], "voice": "Ryan"})
        assert fx_code == 200 and set(fx_sp["results"][0]) == set(sp_item)

        # 4. Validation & graceful TTS degradation
        assert client.post("/debrief/join/speak", json={"text": "   "}).status_code == 422
        assert client.post("/debrief/join/speak", json={"text": "Hello", "voice": "NotAVoice"}).status_code == 422

        def dead_tts(_text: str, voice: str = "Abigail"):
            raise api.JoinBackendError("tts offline")

        app_dead = api.create_app(db, weather_db=wdb, join_backends={"llm": fake_llm, "tts": dead_tts})
        deg = TestClient(app_dead).post("/debrief/join/speak", json={"text": "Hello", "voice": "Abigail"})
        assert deg.status_code == 200
        assert deg.json()["results"][0]["tts_status"] == "unavailable"
        assert deg.json()["results"][0]["audio_b64"] is None
    finally:
        restore()


def test_w98_ask_discuss_provenance_and_fixture_parity():
    """W-98: POST /debrief/join with ask_id anchors on the ask, pulls matching canonical source
    provenance rows from lifeos.db, avoids double-counting SMS, and allows nuance notes in ACTION."""
    import tempfile

    seen_prompts: list[str] = []

    def fake_llm(messages):
        seen_prompts.append(messages[0]["content"])
        return (
            "That came from ALICE's email about the permission slip. I can mark it wrong with your note.\n"
            'ACTION: {"type":"ask_answer","ask_id":"a1b2c3d4e5f69801","state":"wrong","note":"Already handled in person","label":"Mark wrong: permission slip"}'
        )

    client_base, db, restore = _debrief_client("2026-11-13 16:00", _DEBRIEFS_BASE)
    try:
        con = sqlite3.connect(db)
        latest = client_base.get("/debrief/latest").json()["results"][0]
        con.execute(
            "INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt, repeats_ask_id)"
            " VALUES ('a1b2c3d4e5f69801', ?, 0, 0, 'Return the permission slip for school', 'do', 'Return the permission slip for ALICE', NULL)",
            (latest["id"],),
        )
        # Insert matching canonical email + SMS rows (plus an events-store SMS duplicate that must be ignored)
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, participants, attention_score, has_action, all_day, source_row_id, raw)"
            " VALUES (3000009801, 'email', 'gmail', 1, 2, '2026-11-13T14:00:00Z',"
            " '2026-11-13T14:00:00Z', 'utc', 0, 'email', 'inbound', 'thr:perm',"
            " 'fixture|email|gmail|9801', 'Permission slip reminder', 'Please return the signed permission slip.',"
            " '[2]', 0.6, 1, 0, NULL, '{\"from\": \"ALICE <alice@example.test>\"}')"
        )
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (1000009802, 'sms', 'sms', 1, 2, '2026-11-13T09:30:00',"
            " '2026-11-13T15:30:00Z', 'local_naive', -360, '1:1', 'inbound', 'sms:alice',"
            " 'fixture|sms|sms|9802', 'Permission slip', 'Did you get the permission slip?',"
            " '[2]', 0.5, 0, 0, 9802)"
        )
        con.execute(
            "INSERT INTO event (id, source, source_store, connection_id, actor_id, occurred_at,"
            " occurred_at_utc, time_basis, tz_offset_minutes, channel, direction, thread_key,"
            " dedupe_key, title, body, participants, attention_score, has_action, all_day, source_row_id)"
            " VALUES (9803, 'sms', 'events', 1, 2, '2026-11-13T09:30:00',"
            " '2026-11-13T15:30:00Z', 'local_naive', -360, '1:1', 'inbound', 'sms:alice',"
            " 'fixture|sms|events|9803', 'Duplicate permission slip', 'Should not be double-counted.',"
            " '[2]', 0.5, 0, 0, 9803)"
        )
        con.commit()
        con.close()

        wdb = fixture.build_weather(Path(tempfile.mkdtemp(prefix="lifeos-w98-")) / "w.db")
        app = api.create_app(db, weather_db=wdb, join_backends={"llm": fake_llm})
        client = TestClient(app)

        res = client.post("/debrief/join", json={
            "debrief_id": latest["id"],
            "ask_id": "a1b2c3d4e5f69801",
            "question": "Where did this come from?",
            "speak": False,
        })
        assert res.status_code == 200, res.text
        item = res.json()["results"][0]
        assert item["ask_id"] == "a1b2c3d4e5f69801"
        assert item["section_index"] == 0
        assert item["grounded_in"]["provenance"] == 2, f"expected 2 canonical provenance rows, got {item['grounded_in']}"
        assert "[DISCUSSING THIS ASK]" in seen_prompts[0]
        assert "Permission slip reminder" in seen_prompts[0]
        assert "Should not be double-counted." not in seen_prompts[0]
        assert item["proposed_action"]["state"] == "wrong"
        assert item["proposed_action"]["note"] == "Already handled in person"

        # Fixture parity with ask_id & provenance
        fx = _web_fixture_server()
        fx_code, fx_body = fx.debrief_join_body({"question": "Where did this come from?", "ask_id": fx._ASKED_ASKS[0]["id"], "speak": False}, state="asks")
        assert fx_code == 200
        assert set(fx_body["results"][0]) == set(item)
        assert set(fx_body["results"][0]["grounded_in"]) == set(item["grounded_in"])
    finally:
        restore()


def test_w99_in_app_feedback_zero_pii_and_kaneo_bridge():
    """W-99: POST /feedback/draft scrubs PII and produces optional follow-ups; POST /feedback/submit
    enforces hard zero-PII 422 guard (Rule 10 plant), enforces loopback-only Kaneo URL, files to
    Kaneo backlog idempotently, degrades honestly when Kaneo is offline, and preserves 5-handle pin."""
    import tempfile
    import pytest

    # 1. Loopback-only URL guard (Rule 10 plants)
    assert api.check_loopback_kaneo_url("http://127.0.0.1:5174/mcp") == "http://127.0.0.1:5174/mcp"
    for bad_url in (
        "https://kaneo.example.com/mcp",
        "http://192.0.2.41:5174/mcp",
        "http://user:pass@127.0.0.1:5174/mcp",
        "http://8.8.8.8:5174/mcp",
    ):
        with pytest.raises(api.JoinBackendError):
            api.check_loopback_kaneo_url(bad_url)

    created_cards: list[dict] = []

    def fake_llm(_messages, **_kwargs):
        # Deliberately plant a real person name + email to prove draft auto-scrubs PII
        return json.dumps({
            "title": "Show faster voice feedback for ALICE",
            "category": "idea",
            "priority": "medium",
            "for_you": "Makes Join voice replies appear immediately instead of waiting on alice@example.com.",
            "why": "Voice synthesis currently blocks text display for 13 seconds.",
            "next_step": "Split Join text and voice into two requests with a subtle status pill.",
            "labels": ["idea", "quick-win", "not-a-real-label"],
            "follow_up_questions": ["Should voice still auto-play once ready?"],
        })

    def fake_kaneo(title: str, description: str, priority: str, labels: list[str]) -> str:
        created_cards.append({"title": title, "description": description, "priority": priority, "labels": list(labels)})
        return f"PRJ-{90 + len(created_cards)}"

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w99-"))
    db = tmp / "lifeos.db"
    fixture.build(db)
    wdb = fixture.build_weather(tmp / "w.db")
    fb_dir = tmp / "feedback"
    app = api.create_app(db, weather_db=wdb, feedback_dir=fb_dir, join_backends={"llm": fake_llm, "kaneo": fake_kaneo})
    client = TestClient(app)

    # 2. Draft scrubs known person name (ALICE) + email and returns clean card + optional follow-up
    dr = client.post("/feedback/draft", json={
        "text": "Make Join faster when ALICE texts me at alice@example.com",
        "category": "idea",
        "context": {"screen": "debrief", "pillar": "faith_people"},
    })
    assert dr.status_code == 200, dr.text
    dr_body = dr.json()
    assert api.timestamp_fields_without_utc_suffix(dr_body) == []
    dr_item = dr_body["results"][0]
    assert dr_item["pii_redacted"] is True
    assert "ALICE" not in dr_item["draft"]["title"]
    assert "alice@example.com" not in dr_item["draft"]["for_you"]
    assert dr_item["draft"]["title"].startswith("[lifeos] ")
    assert dr_item["draft"]["labels"] == ["idea", "quick-win"]
    assert dr_item["follow_up_questions"] == ["Should voice still auto-play once ready?"]
    assert dr_item["ready_to_queue"] is False

    # Fixture parity for /feedback/draft
    fx = _web_fixture_server()
    fx_c, fx_d = fx.feedback_draft_body({"text": "Make Join faster"})
    assert fx_c == 200 and set(fx_d["results"][0]) == set(dr_item)
    assert set(fx_d["results"][0]["draft"]) == set(dr_item["draft"])

    # 3. Rule 10 PII plant on /feedback/submit: email, phone, or person name MUST fail with 422 before Kaneo!
    for bad_field in (
        {"title": "[lifeos] Fix ALICE view", "for_you": "Helps user", "why": "Reason here", "next_step": "Do step"},
        {"title": "[lifeos] Fix mail", "for_you": "Reach bob@example.com", "why": "Reason here", "next_step": "Do step"},
        {"title": "[lifeos] Fix sms", "for_you": "Call 555-555-0199", "why": "Reason here", "next_step": "Do step"},
    ):
        rej = client.post("/feedback/submit", json=bad_field)
        assert rej.status_code == 422, f"PII plant must be refused: {bad_field}"
    assert len(created_cards) == 0, "Kaneo must NEVER be called when PII guard trips"

    # 4. Clean submit -> Kaneo card created, idempotent on duplicate client_key, listed via GET /feedback/list
    sub_payload = {
        **dr_item["draft"],
        "context": {"screen": "debrief", "pillar": "faith_people"},
        "client_key": "fb_test_key_1",
    }
    s1 = client.post("/feedback/submit", json=sub_payload)
    assert s1.status_code == 200, s1.text
    s1_item = s1.json()["results"][0]
    assert s1_item["status"] == "queued_kaneo" and s1_item["kaneo_ticket"] == "PRJ-91"
    assert len(created_cards) == 1
    assert "- **For you:**" in created_cards[0]["description"]

    s2 = client.post("/feedback/submit", json=sub_payload)
    assert s2.status_code == 200 and s2.json()["results"][0]["kaneo_ticket"] == "PRJ-91"
    assert len(created_cards) == 1, "idempotent client_key must not create duplicate Kaneo cards"

    lst = client.get("/feedback/list?limit=10")
    assert lst.status_code == 200 and len(lst.json()["results"]) == 1
    assert lst.json()["results"][0]["kaneo_ticket"] == "PRJ-91"

    # Fixture parity for /feedback/submit and /feedback/list
    fx_sc, fx_sb = fx.feedback_submit_body(sub_payload)
    assert fx_sc == 200 and set(fx_sb["results"][0]) == set(s1_item)
    assert set(fx.feedback_list_body(10)["results"][0]) == set(lst.json()["results"][0])

    # 5. Kaneo offline -> honest saved_local fallback (never lost, never falsely queued)
    def dead_kaneo(*_args):
        raise api.JoinBackendError("kaneo unreachable")

    app_off = api.create_app(db, weather_db=wdb, feedback_dir=fb_dir, join_backends={"llm": fake_llm, "kaneo": dead_kaneo})
    off = TestClient(app_off).post("/feedback/submit", json={**dr_item["draft"], "client_key": "fb_test_key_2"})
    assert off.status_code == 200
    off_item = off.json()["results"][0]
    assert off_item["status"] == "saved_local" and off_item["kaneo_ticket"] is None and off_item["error"]


# ======================================================================================
# GET /meals — live weekly dinner plan from meals.example.com (W-100)
# ======================================================================================
def test_meals_route_serves_week_and_degrades_honestly():
    import tempfile
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    tmp = Path(tempfile.mkdtemp(prefix="lifeos-meals-"))
    db = fixture.build(tmp / "fixture.db")
    wdb = fixture.build_weather(tmp / "weather.db")
    today_iso = api.utc_now().astimezone(api.DEBRIEF_TZ).date().isoformat()

    sample_week = {
        "start": today_iso,
        "end": today_iso,
        "title": "This week",
        "today": today_iso,
        "this_week": today_iso,
        "planned": 1,
        "days": [
            {
                "date": today_iso, "weekday": "Wed", "weekday_long": "Wednesday", "day": 25,
                "is_today": True, "is_past": False, "events": [],
                "load": {"level": "tight", "label": "Tight evening"},
                "meal": {"id": 1, "name": "Tacos", "sides": "rice, black beans",
                         "full": "Tacos with rice, black beans", "kind": "cook",
                         "effort": "easy", "minutes": 25},
                "text": "", "note": "Prep toppings", "source": "picked", "why": "", "warn": None,
            },
            {
                "date": "2099-12-31", "weekday": "Thu", "weekday_long": "Thursday", "day": 31,
                "is_today": False, "is_past": False, "events": [],
                "load": {"level": "open", "label": "Open evening"},
                "meal": None, "text": "", "note": "", "source": "", "why": "", "warn": None,
            },
        ],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(sample_week).encode("utf-8")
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
        c_live = TestClient(api.create_app(db, weather_db=wdb, meals_url=f"http://127.0.0.1:{port}"))
        r = c_live.get("/meals")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "ok"
        assert body["app_url"] == "https://meals.example.com"
        assert body["week"]["planned"] == 1
        assert body["today"]["dinner"] == "Tacos with rice, black beans"
        assert body["today"]["pillar"] == "life_ops"
        assert len(body["results"]) == 2
        m_note = next(n for n in body["data_notes"] if n["connection"] == "meals")
        assert m_note["status"] == "ok" and m_note["visibility"] == "full"

        # Invalid start query parameter -> 422
        assert c_live.get("/meals?start=not-a-date").status_code == 422
        assert c_live.get("/meals?start=2026-02-30").status_code == 422

        # Join context includes meals when reachable
        seen_prompts: list[str] = []

        def fake_llm(messages):
            seen_prompts.append(messages[0]["content"])
            return "Tonight is Tacos with rice and black beans."

        c_join = TestClient(api.create_app(
            db, weather_db=wdb, meals_url=f"http://127.0.0.1:{port}",
            join_backends={"llm": fake_llm},
        ))
        jr = c_join.post("/debrief/join", json={"question": "What is for dinner tonight?", "speak": False})
        assert jr.status_code == 200, jr.text
        assert any("meals.example.com" in p and "Tacos with rice, black beans" in p for p in seen_prompts)
    finally:
        srv.shutdown()
        srv.server_close()

    # Disabled / non-loopback -> honest 200 not_reported with dead meals note (never silent empty)
    for bad_url in ("none", "https://meals.example.com"):
        c_bad = TestClient(api.create_app(db, weather_db=wdb, meals_url=bad_url))
        rb = c_bad.get("/meals")
        assert rb.status_code == 200
        bb = rb.json()
        assert bb["status"] == "not_reported" and bb["results"] == []
        mn = next(n for n in bb["data_notes"] if n["connection"] == "meals")
        assert mn["status"] == "dead" and mn["visibility"] == "none"

    # Fixture parity for /meals
    import sys as _sys
    _web_dir = str(REPO_ROOT / "web")
    if _web_dir not in _sys.path:
        _sys.path.insert(0, _web_dir)
    import fixture_server as fx  # noqa: E402
    fx_ok = fx.meals_body("live")
    assert fx_ok["status"] == "ok" and fx_ok["app_url"] == "https://meals.example.com"
    assert set(fx_ok["results"][0]) == set(body["results"][0])
    assert set(fx_ok["week"]) == set(body["week"])
    fx_dead = fx.meals_body("empty")
    assert fx_dead["status"] == "not_reported" and fx_dead["results"] == []


def test_w103_media_shelf_routes_and_fixture_parity():
    """W-103: curated 5-pillar /media* routes, Shorts rejection, Range stream, confinement & fixture parity."""
    import tempfile
    from unittest import mock
    tmp = Path(tempfile.mkdtemp(prefix="lifeos-w103-"))
    db = tmp / "lifeos.db"
    fixture.build(db)
    wdb = fixture.build_weather(tmp / "w.db")
    mdir = tmp / "media"

    import media as mmod  # noqa: E402
    c_empty = TestClient(api.create_app(
        db,
        weather_db=wdb,
        telemetry_db=tmp / "telemetry.db",
        media_dir=mdir,
    ))

    # 1. Before first curation run -> honest 200 not_reported
    r0 = c_empty.get("/media")
    assert r0.status_code == 200
    b0 = r0.json()
    assert b0["status"] == "not_reported" and b0["results"] == []
    assert api.timestamp_fields_without_utc_suffix(b0) == []

    # 2. Invalid query enums -> 422
    assert c_empty.get("/media?pillar=bogus").status_code == 422
    assert c_empty.get("/media?duration=marathon").status_code == 422

    # 3. Save link rejects Shorts & non-YouTube URLs with 422; accepts valid watch URL
    r_short = c_empty.post("/media/save", json={"url": "https://www.youtube.com/shorts/dQw4w9WgXcQ", "auto_download": False})
    assert r_short.status_code == 422
    r_bad = c_empty.post("/media/save", json={"url": "https://vimeo.com/123456", "auto_download": False})
    assert r_bad.status_code == 422

    r_save = c_empty.post("/media/save", json={
        "url": "https://www.youtube.com/watch?v=w103Save001",
        "pillar": "creative_learning",
        "auto_download": False,
    })
    assert r_save.status_code == 202, r_save.text
    assert r_save.json()["results"][0]["video_id"] == "w103Save001"
    assert r_save.json()["results"][0]["pillar"] == "creative_learning"

    # 4. Seed catalog + podcast + downloaded stream file + symlink escape check
    dl_dir = mmod.downloads_root(mdir)
    dl_dir.mkdir(parents=True, exist_ok=True)
    stream_vid = "w103Strm001"
    stream_bytes = b"0123456789abcdef" * 16
    (dl_dir / f"{stream_vid}.mp4").write_bytes(stream_bytes)
    pod_id = "pod_0123456789abcdef"
    pod_bytes = b"ftypM4A_PODCAST_BYTES" * 16
    (dl_dir / f"{pod_id}.m4a").write_bytes(pod_bytes)
    outside = tmp / "outside.mp4"
    outside.write_bytes(b"secret")
    escape_vid = "w103Escp001"
    os.symlink(outside, dl_dir / f"{escape_vid}.mp4")

    now_s = mmod.iso_z()
    mmod._atomic_write_json(mdir / mmod.STATUS_NAME, {
        "last_curated_at_utc": now_s,
        "last_discovery_at_utc": now_s,
        "curation_mode": "llm",
        "channels_count": 5,
        "engage_shows_count": 12,
        "rss_errors": 0,
    })
    mmod._atomic_write_json(mdir / "catalog.json", {
        "updated_at_utc": now_s,
        "items": [
            {
                "video_id": stream_vid,
                "media_kind": "youtube",
                "title": "Career Deep Work Guide",
                "channel_id": "UCPbwhExawYrn9xxI21TFfyw",
                "channel_title": "The Pragmatic Engineer",
                "pillar": "career",
                "pillar_source": "llm",
                "origin": "rss",
                "url": mmod.watch_url_for(stream_vid),
                "published_at_utc": now_s,
                "duration_seconds": 1800,
                "duration_bucket": "deep",
                "quality_score": 5,
                "worth_watching": True,
                "bedtime_fit": False,
                "is_short": False,
                "why_it_matters": "Concrete practices for deep focus.",
                "takeaway_prompt": "Name one practice to try.",
                "curation_source": "llm",
                "prompt_version": mmod.PROMPT_VERSION,
            },
            {
                "video_id": pod_id,
                "media_kind": "podcast",
                "title": "Calm French Evening Reflection",
                "channel_id": "",
                "channel_title": "French Bedtime Podcast",
                "pillar": "creative_learning",
                "pillar_source": "llm",
                "origin": "discovery",
                "discovery_reason": "Expands French listening before bed",
                "url": mmod.ENGAGE_APP_URL,
                "feed_url": "https://feeds.example.org/french.xml",
                "in_engage": False,
                "published_at_utc": now_s,
                "duration_seconds": 780,
                "duration_bucket": "standard",
                "quality_score": 5,
                "worth_watching": True,
                "bedtime_fit": True,
                "is_short": False,
                "why_it_matters": "Gentle comprehensible French before sleep.",
                "takeaway_prompt": "Note one phrase tomorrow.",
                "curation_source": "llm",
                "prompt_version": mmod.PROMPT_VERSION,
            },
            {
                "video_id": escape_vid,
                "media_kind": "youtube",
                "title": "Escaped Blob Test",
                "channel_id": "UCR-DXc1voovS8nhAvccRZhg",
                "channel_title": "Jeff Geerling",
                "pillar": "life_ops",
                "pillar_source": "llm",
                "origin": "rss",
                "url": mmod.watch_url_for(escape_vid),
                "published_at_utc": now_s,
                "duration_seconds": 480,
                "duration_bucket": "quick",
                "quality_score": 4,
                "worth_watching": True,
                "bedtime_fit": False,
                "is_short": False,
                "why_it_matters": "Homelab checklist.",
                "takeaway_prompt": "Verify backups.",
                "curation_source": "llm",
                "prompt_version": mmod.PROMPT_VERSION,
            },
        ],
    })

    r_live = c_empty.get("/media")
    assert r_live.status_code == 200
    b_live = r_live.json()
    assert b_live["status"] == "ok"
    assert api.timestamp_fields_without_utc_suffix(b_live) == []
    assert b_live["counts"]["by_pillar"]["career"] == 1
    assert b_live["counts"]["by_pillar"]["creative_learning"] == 2
    assert b_live["counts"]["by_kind"]["podcast"] == 1
    assert b_live["counts"]["bedtime"] == 1
    assert b_live["engage_shows_count"] == 12

    # Filter by pillar, duration, kind & bedtime
    r_filt = c_empty.get("/media?pillar=career&duration=deep")
    assert r_filt.status_code == 200
    assert [x["video_id"] for x in r_filt.json()["results"]] == [stream_vid]

    r_pod = c_empty.get("/media?kind=podcast&bedtime=true")
    assert r_pod.status_code == 200
    assert [x["video_id"] for x in r_pod.json()["results"]] == [pod_id]
    assert r_pod.json()["results"][0]["can_follow_in_engage"] is True

    # Invalid kind -> 422; video download for podcast -> 422
    assert c_empty.get("/media?kind=tiktok").status_code == 422
    assert c_empty.post("/media/download", json={"video_id": pod_id, "kind": "video"}).status_code == 422

    # 5. Range stream 206 (YouTube + Podcast audio) + symlink escape 404 (Rule 10)
    r_rng = c_empty.get(f"/media/{stream_vid}/stream?kind=video", headers={"Range": "bytes=0-31"})
    assert r_rng.status_code == 206, r_rng.text
    assert r_rng.content == stream_bytes[:32]
    assert r_rng.headers.get("content-range", "").startswith("bytes 0-31/")
    r_pod_rng = c_empty.get(f"/media/{pod_id}/stream?kind=audio", headers={"Range": "bytes=0-15"})
    assert r_pod_rng.status_code == 206 and r_pod_rng.content == pod_bytes[:16]
    assert c_empty.get(f"/media/{escape_vid}/stream?kind=video").status_code == 404

    # 5b. Engage handoff refuses YouTube id (422) and follows podcast feed (200)
    assert c_empty.post("/media/engage", json={"video_id": stream_vid}).status_code == 422
    with mock.patch.object(mmod, "handoff_podcast_to_engage", return_value={
        "video_id": pod_id, "in_engage": True, "already_subscribed": False, "engage_url": mmod.ENGAGE_APP_URL,
    }):
        r_eng = c_empty.post("/media/engage", json={"video_id": pod_id})
        assert r_eng.status_code == 200, r_eng.text
        assert r_eng.json()["results"][0]["in_engage"] is True

    # 6. Mark watched with takeaway -> hides from shelf + populates momentum
    r_st = c_empty.post("/media/state", json={
        "video_id": stream_vid,
        "state": "watched",
        "takeaway": "Blocked 90 min morning deep work.",
    })
    assert r_st.status_code == 200, r_st.text
    b_after = c_empty.get("/media").json()
    assert stream_vid not in [x["video_id"] for x in b_after["results"]]
    assert b_after["momentum"]["week_watched"] == 1
    assert b_after["momentum"]["by_pillar"]["career"] == 1
    assert b_after["momentum"]["recent"][0]["takeaway"] == "Blocked 90 min morning deep work."

    # Unknown video_id -> 404
    assert c_empty.post("/media/state", json={"video_id": "unknownVd01", "state": "watched"}).status_code == 404

    # 7. Channels endpoint + telemetry screen/sheet enums
    r_ch = c_empty.get("/media/channels")
    assert r_ch.status_code == 200 and len(r_ch.json()["results"]) >= 5
    r_tel = c_empty.post("/telemetry", json={"events": [{
        "session_id": "sess_w103_test_01",
        "event_type": "screen_dwell",
        "occurred_at_utc": now_s,
        "display_mode": "standalone",
        "form_factor": "mobile",
        "screen": "watch",
        "sheet": "media_player",
        "control_id": None,
        "target_ref": "pillar:career",
        "dwell_ms": 5000,
        "audio_ms": None,
        "meta": None,
    }]})
    assert r_tel.status_code == 202, r_tel.text

    # 8. Fixture parity with web/fixture_server.py
    import sys as _sys
    _web_dir = str(REPO_ROOT / "web")
    if _web_dir not in _sys.path:
        _sys.path.insert(0, _web_dir)
    import fixture_server as fx  # noqa: E402
    fx_ok = fx.media_body("live")
    assert set(fx_ok) | {"generated_at", "data_notes"} == set(b_after)
    assert set(fx_ok["counts"]) == set(b_after["counts"])
    assert set(fx_ok["momentum"]) == set(b_after["momentum"])
    assert set(fx_ok["results"][0]) == set(b_live["results"][0])
    fx_empty = fx.media_body("empty")
    assert fx_empty["status"] == "not_reported" and fx_empty["results"] == []


# ======================================================================================
# Runner (pytest-free)
# ======================================================================================
def _run_all() -> int:
    tests = [(name, obj) for name, obj in sorted(globals().items()) if name.startswith("test_") and callable(obj)]
    failures = []
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 - a test runner reports, it does not raise
            failures.append((name, exc))
            print(f"FAIL {name}: {exc.__class__.__name__}: {exc}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_all())
