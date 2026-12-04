"""Tests for import_debriefs.py — the vault's finished debriefs, copied into the read model (W-45).

Synthetic files only: ALICE / BOB placeholders and an invented SENTINEL string, written into a
throwaway vault in a temp dir. No real vault, no ~/.hermes, no personal text, ever.

    python3 readmodel/test_import_debriefs.py

Each claim is checked by a function that reports BROKEN PROMISES (`table_problems`,
`scan_problems`), and each clause is shown able to fail by a planted defect (AGENTS.md rule 10):
the `Plants` class corrupts a row, a file name or a build step and asserts the check notices.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import import_debriefs as idb  # noqa: E402

SCHEMA = HERE / "schema.sql"
TODAY = date(2026, 1, 14)                       # a Wednesday; the frozen local day
NOW = datetime(2026, 1, 14, 21, 0, 0, tzinfo=timezone.utc)   # 15:00 in America/Chicago
SENTINEL = "SENTINEL-NOT-A-REAL-DEBRIEF"        # must never reach a note, a log line or stdout
MTIME = datetime(2026, 1, 13, 9, 2, 3, tzinfo=timezone.utc).timestamp()

MORNING = (
    "# Daily — Tuesday\n\n"
    "## ☀️ Weather\nSynthetic: clear and cold for ALICE.\n\n"
    "## 📅 Today's Calendar (all 4 calendars)\n- ALICE dentist\n- BOB soccer\n\n"
    "## 🔁 Follow-Up (open loops: 12)\nBOB owes ALICE a form.\n"
)
CATCHUP = (
    "Hey ALICE, welcome home.\n\n"
    "The one that needs you tonight: BOB asked about the form.\n\n"
    "Quick actions, one breath each. Reply to ALICE. Sign the form.\n\n"
    "Recap, one breath.\n"
)


def vault_layout(root: Path) -> tuple[Path, Path, Path]:
    daily = root / "Daily"
    catch = root / "Agents" / "Tiddles" / "memory" / "catchup-archive"
    audio = root / "audio"
    for d in (daily, catch, audio):
        d.mkdir(parents=True)
    return daily, catch, audio


def put(path: Path, text: str | bytes, mtime: float = MTIME) -> Path:
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    os.utime(path, (mtime, mtime))
    return path


def ogg_page(serial: int, seq: int, granule: int, payload: bytes, htype: int = 0) -> bytes:
    """One Ogg page holding one packet. The CRC is left zero: the reader under test never checks it."""
    lacing, n = [], len(payload)
    while n >= 255:
        lacing.append(255)
        n -= 255
    lacing.append(n)
    assert len(lacing) <= 255, "one packet per page in this builder"
    return (b"OggS" + bytes([0, htype]) + granule.to_bytes(8, "little", signed=True)
            + serial.to_bytes(4, "little") + seq.to_bytes(4, "little") + b"\x00\x00\x00\x00"
            + bytes([len(lacing)]) + bytes(lacing) + payload)


def make_opus(seconds: float, *, pre_skip: int = 312, pages: int = 6, page_bytes: int = 4000,
              trap: bool = False, last_granule: int | None = None) -> bytes:
    """A structurally valid Ogg Opus file `seconds` long (by its granule positions), no real audio.
    `trap` puts an 'OggS' that is NOT a page into the last page's payload (a naive scan for the last
    capture pattern lands on it)."""
    rnd = random.Random(7)
    head = b"OpusHead" + bytes([1, 1]) + pre_skip.to_bytes(2, "little") + (48000).to_bytes(4, "little") + b"\x00\x00\x00"
    out = [ogg_page(1, 0, 0, head, 2), ogg_page(1, 1, 0, b"OpusTags" + b"\x00" * 8)]
    total = int(round(seconds * 48000)) + pre_skip
    for i in range(pages):
        payload = bytearray(rnd.randbytes(page_bytes))
        for k in range(len(payload) - 4):
            if payload[k:k + 4] == b"OggS":
                payload[k] = 0                         # the filler must not contain a fake capture pattern
        if trap and i == pages - 1:
            payload[page_bytes // 2:page_bytes // 2 + 8] = b"OggS\x00\x04\xff\xff"
        granule = total if i == pages - 1 else total * (i + 1) // pages
        if i == pages - 1 and last_granule is not None:
            granule = last_granule
        out.append(ogg_page(1, 2 + i, granule, bytes(payload), 4 if i == pages - 1 else 0))
    return b"".join(out)


def make_vorbis(seconds: float, rate: int = 22050) -> bytes:
    ident = b"\x01vorbis" + (0).to_bytes(4, "little") + bytes([1]) + rate.to_bytes(4, "little") + b"\x00" * 12
    return (ogg_page(2, 0, 0, ident, 2) + ogg_page(2, 1, int(seconds * rate), b"x" * 500, 4))


def make_db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    con.commit(); con.close()
    return path


def dump(db: Path) -> list[tuple]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT * FROM debrief ORDER BY id").fetchall()
    finally:
        con.close()


def table_problems(db: Path, entries: list) -> list[str]:
    """Everything W-45 promises about the `debrief` table, as a list of broken promises."""
    out: list[str] = []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT id, kind, slot, debrief_date, written_at_utc, source_path,"
                           " sections, chars, audio_path, audio_sections, audio_section_timing"
                           " FROM debrief ORDER BY id").fetchall()
        if not entries:
            out.append("no expected entries: a check that walks nothing proves nothing")
        if len(rows) != len(entries):
            out.append(f"{len(rows)} rows for {len(entries)} files")
        want = {e.key: e for e in entries}
        for rid, kind, slot, day, written, path, sections, chars, audio, timed, timing in rows:
            e = want.get((kind, day, slot))
            if e is None:
                out.append(f"row {rid} names no file in the window")
                continue
            if rid != idb.debrief_id(day, slot):
                out.append(f"{day}/{slot}: id {rid} is not a function of its key")
            if written != e.written_at_utc:
                out.append(f"{day}/{slot}: written_at_utc is not the file's mtime")
            body = json.loads(sections)
            if not isinstance(body, list) or not body:
                out.append(f"{day}/{slot}: sections is not a non-empty array")
                continue
            import pillars as pillar_mod
            malformed = [
                s for s in body
                if not isinstance(s, dict)
                or set(s) != {"heading", "text", "pillar", "pillar_source"}
                or not all(isinstance(s[k], str) and s[k].strip() for k in ("heading", "text"))
                or ((s["pillar"] is None) != (s["pillar_source"] is None))
                or (s["pillar"] is not None and (s["pillar"] not in pillar_mod.PILLAR_SLUGS
                                                 or s["pillar_source"] not in pillar_mod.PILLAR_SOURCES))
            ]
            if malformed:
                out.append(f"{day}/{slot}: a section is not {{heading, text, pillar, pillar_source}} with valid values")
                continue
            if chars != sum(len(s["text"]) for s in body):
                out.append(f"{day}/{slot}: chars {chars} is not the sum of the section texts")
            if len(body) != len(e.sections):
                out.append(f"{day}/{slot}: {len(body)} sections, the parser found {len(e.sections)}")
            if (audio is not None) != (e.audio_path is not None):
                out.append(f"{day}/{slot}: audio_path disagrees with the file on disk")
            if path != e.source_path or path.startswith("/"):
                out.append(f"{day}/{slot}: source_path is not the vault-relative path")
            # W-52: where each section starts in the audio
            if (timed is None) != (timing is None):
                out.append(f"{day}/{slot}: audio_sections and audio_section_timing are not both set or both null")
            if timed is not None:
                if audio is None:
                    out.append(f"{day}/{slot}: section starts for a debrief with no audio")
                if timing not in idb.SECTION_TIMINGS:
                    out.append(f"{day}/{slot}: audio_section_timing {timing!r} is not an honest label")
                body_t = json.loads(timed)
                if (not isinstance(body_t, list) or [x.get("index") for x in body_t] != list(range(len(body))) or
                        idb.starts_problem([x.get("start_s") for x in body_t], len(body)) is not None):
                    out.append(f"{day}/{slot}: audio_sections is not one rising start per section, from 0")
    finally:
        con.close()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.daily, self.catch, self.audio = vault_layout(self.vault)
        self.db = make_db(self.root / "build.db")

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, **kw):
        return idb.scan_vault(self.vault, self.audio, TODAY, **kw)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = idb.main(["--db", str(self.db), "--vault", str(self.vault),
                           "--audio-dir", str(self.audio), "--speak-dir", str(self.root / "no-renders"),
                           "--asks-dir", str(self.root / "no-asks"), "--hermes-status", str(self.root / "no-hermes.status"),
                           "--answers-db", str(self.root / "no-answers.db"), "--today", TODAY.isoformat(), *argv])
        return rc, out.getvalue(), err.getvalue()

    def feed(self):
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            return con.execute("SELECT status, note, last_successful_run FROM connection"
                               " WHERE name = 'debriefs'").fetchone()
        finally:
            con.close()


# --------------------------------------------------------------------------- #
# the parsers
# --------------------------------------------------------------------------- #
class Parsing(unittest.TestCase):
    def test_morning_sections_headings_and_what_is_dropped(self):
        sections, dropped = idb.parse_morning(MORNING)
        self.assertEqual([s["heading"] for s in sections],
                         ["Weather", "Today's Calendar", "Follow-Up"])
        self.assertEqual(dropped, 0)
        self.assertEqual(sections[1]["text"], "- ALICE dentist\n- BOB soccer")
        self.assertFalse(any(s["text"].startswith("#") for s in sections), "the H1 is not content")

    def test_frontmatter_is_not_content_and_an_unclosed_one_is_text(self):
        framed = "---\ntags: [x]\ndate: 2026-01-13\n---\n# Title\n\n## Weather\nSynthetic ALICE text.\n"
        self.assertEqual(idb.parse_morning(framed)[0],
                         [{"heading": "Weather", "text": "Synthetic ALICE text."}])
        unclosed = "---\n## Weather\nSynthetic.\n"     # the lone rule is a divider, not a section
        self.assertEqual([s["heading"] for s in idb.parse_morning(unclosed)[0]], ["Weather"])

    def test_text_before_the_first_section_is_one_called_morning_report(self):
        sections, _ = idb.parse_morning("# Title\n\nA line for ALICE.\n\n## Weather\nCold.\n")
        self.assertEqual([s["heading"] for s in sections], ["Morning report", "Weather"])
        flat, _ = idb.parse_morning("# Title\n\nJust prose for BOB.\n- a bullet\n")
        self.assertEqual([s["heading"] for s in flat], ["Morning report"])

    def test_deeper_headings_and_fenced_headings_stay_inside_their_section(self):
        text = "## Mission\nIntro.\n### ALICE\nA note.\n```\n## not a heading\n```\n"
        sections, _ = idb.parse_morning(text)
        self.assertEqual(len(sections), 1)
        self.assertIn("### ALICE", sections[0]["text"])
        self.assertIn("## not a heading", sections[0]["text"])

    def test_PLANT_no_sections(self):
        for text in ("", "\n\n", "# Title only\n", "---\nx: 1\n---\n", "## Heading with nothing\n"):
            sections, _ = idb.parse_morning(text)
            self.assertEqual(sections, [], repr(text))
        self.assertEqual(idb.parse_morning("## Empty\n\n## Real\nBOB.\n")[1], 1,
                         "an empty heading is dropped AND counted")
        self.assertEqual(idb.parse_catchup("\n\n  \n")[0], [])

    def test_clean_heading(self):
        for raw, want in (
            ("☀️ Weather", "Weather"),
            ("📅 Today's Calendar (all 4 calendars)", "Today's Calendar"),
            ("📋 Tasks (Google + Obsidian merged) (top open)", "Tasks"),
            ("🔁 Follow-Up (open loops: 12)", "Follow-Up"),
            ("  🎯 Mission — ONE  ", "Mission — ONE"),
            ("Plain", "Plain"),
        ):
            self.assertEqual(idb.clean_heading(raw), want, raw)

    def test_catchup_lead_phrases_become_short_headings(self):
        cases = (   # (paragraph, heading, basis) — the generic lead shapes, invented content
            ("The one that needs you tonight: BOB asked about the form.", "The one that needs you tonight", "lead"),
            ("Quick actions, one breath each. Reply to ALICE.", "Quick actions", "lead"),
            ("Closed loops… ALICE and BOB finished the form.", "Closed loops", "lead"),
            ("Next, the weekend… ALICE has soccer.", "The weekend", "lead"),
            ("Work, short version. BOB shipped it.", "Work", "lead"),
            ("Cron outcomes… all green.", "Cron outcomes", "lead"),
            ("Standing block… nothing new.", "Standing block", "lead"),
            ("Now the shift. ALICE is on at six.", "The shift", "lead"),
            ("The kids, three beats. One, two, three.", "The kids", "lead"),
            ("Recap, one breath.", "Recap", "lead"),
            ("Job search: ALICE sent two notes.", "Job search", "lead"),
            ("Next, quick actions, one line each. Sign it.", "Quick actions", "lead"),
        )
        for paragraph, heading, basis in cases:
            self.assertEqual(idb.derive_heading(paragraph, 3), (heading, basis), paragraph)

    def test_a_greeting_opener_is_welcome_only_in_first_place(self):
        self.assertEqual(idb.derive_heading("Hey ALICE, welcome home.", 0), ("Welcome", "opening"))
        self.assertNotEqual(idb.derive_heading("Hey ALICE, welcome home.", 2)[0], "Welcome")

    def test_no_lead_phrase_gets_an_excerpt_never_an_invented_heading(self):
        head, basis = idb.derive_heading(
            "ALICE has the dentist at three and BOB has soccer right after school today.", 4)
        self.assertEqual((head, basis), ("ALICE has the dentist at three…", "excerpt"))
        self.assertEqual(idb.derive_heading("ALICE says hello", 4), ("ALICE says hello", "excerpt"))
        # an abbreviation is not a lead phrase
        self.assertEqual(idb.derive_heading("Dr. ALICE called about the form on Tuesday.", 4)[1], "excerpt")
        # a clause longer than seven words is a sentence, not a label
        self.assertEqual(
            idb.derive_heading("ALICE and BOB both said yes to the plan for the weekend. More.", 4)[1], "excerpt")

    def test_catchup_paragraphs_are_the_sections_and_keep_their_text(self):
        sections, basis = idb.parse_catchup(CATCHUP)
        self.assertEqual([s["heading"] for s in sections],
                         ["Welcome", "The one that needs you tonight", "Quick actions", "Recap"])
        self.assertEqual(sections[1]["text"], "The one that needs you tonight: BOB asked about the form.")
        self.assertEqual(dict(basis), {"opening": 1, "lead": 3})


# --------------------------------------------------------------------------- #
# the scan — planted cases: a missing day, a future date, a malformed name, no sections
# --------------------------------------------------------------------------- #
def scan_problems(scan: idb.Scan, *, expect_keys: set, expect_skips: dict) -> list[str]:
    out: list[str] = []
    got = {e.key for e in scan.entries}
    if got != expect_keys:
        out.append(f"entries {sorted(got ^ expect_keys)} differ from the expected set")
    skips = {k: n for k, n in scan.skipped.items() if n}
    if skips != expect_skips:
        out.append(f"skips {skips} != {expect_skips}")
    if not expect_keys:
        out.append("an empty expectation walks nothing")
    return out


class Laid(Base):
    def lay_out(self):
        put(self.daily / "2026-01-14.md", MORNING)                    # today
        put(self.daily / "2026-01-13.md", MORNING)                    # yesterday
        # 2026-01-12 is MISSING on purpose: nothing may be invented for it
        put(self.daily / "2026-01-11.md", MORNING)
        put(self.daily / "2025-11-01.md", MORNING)                    # outside the 30-day window
        put(self.daily / "2026-01-15.md", MORNING)                    # FUTURE-dated
        put(self.daily / "2026-13-45.md", MORNING)                    # name looks like a date, is not
        put(self.daily / "notes.md", MORNING)                         # malformed names
        put(self.daily / "2026-1-9.md", MORNING)
        put(self.daily / "2026-01-10.sync-conflict-20260110-AAAA.md", MORNING)
        put(self.daily / "2026-01-09.md", "# Title only, no sections\n")                # NO SECTIONS
        put(self.daily / "2026-01-08.md", b"\xff\xfe\x00 not text")                    # undecodable
        put(self.daily / "2026-01-07.md", b"x" * (idb.MAX_BYTES + 1))                  # too large
        (self.daily / ".stfolder").mkdir()                                              # syncthing markers
        put(self.daily / ".syncthing.tmp", "hidden")
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        put(self.catch / "2026-01-13-evening-script.txt", CATCHUP)
        put(self.catch / "2026-01-16-script.txt", CATCHUP)                              # FUTURE-dated
        put(self.catch / "catchup-latest.txt", CATCHUP)
        put(self.audio / "morning-report-2026-01-13.ogg", b"OggS-synthetic")
        put(self.audio / "morning-report-2026-01-11.ogg", b"")                          # empty: no audio


class Scanning(Laid):
    def test_the_planted_cases_are_each_counted_under_their_own_reason(self):
        self.lay_out()
        scan = self.scan()
        self.assertEqual(scan_problems(
            scan,
            expect_keys={("morning", "2026-01-14", "morning"), ("morning", "2026-01-13", "morning"),
                         ("morning", "2026-01-11", "morning"),
                         ("catchup", "2026-01-13", "afternoon"), ("catchup", "2026-01-13", "evening")},
            expect_skips={idb.R_FUTURE: 2, idb.R_BAD_DATE: 1, idb.R_NAME: 4, idb.R_NO_SECTIONS: 1,
                          idb.R_UNDECODABLE: 1, idb.R_TOO_LARGE: 1}), [])
        self.assertEqual(scan.out_of_window, 1)
        self.assertTrue(scan.vault_ok and not scan.missing_dirs)

    def test_a_missing_day_is_absent_not_invented(self):
        self.lay_out()
        days = {e.debrief_date for e in self.scan().entries if e.kind == "morning"}
        self.assertNotIn("2026-01-12", days)
        self.assertEqual(days, {"2026-01-14", "2026-01-13", "2026-01-11"})

    def test_the_window_is_thirty_local_days_today_included(self):
        put(self.daily / "2025-12-16.md", MORNING)    # today - 29 days: in
        put(self.daily / "2025-12-15.md", MORNING)    # today - 30 days: out
        scan = self.scan()
        self.assertEqual([e.debrief_date for e in scan.entries], ["2025-12-16"])
        self.assertEqual(scan.out_of_window, 1)
        self.assertEqual(len(self.scan(days=31).entries), 2)

    def test_slots_and_mtime_and_audio(self):
        self.lay_out()
        entries = {e.key: e for e in self.scan().entries}
        self.assertEqual(entries[("catchup", "2026-01-13", "evening")].slot, "evening")
        self.assertEqual(entries[("catchup", "2026-01-13", "afternoon")].source_path,
                         "Agents/Tiddles/memory/catchup-archive/2026-01-13-script.txt")
        self.assertEqual(entries[("morning", "2026-01-13", "morning")].written_at_utc, "2026-01-13T09:02:03Z")
        self.assertTrue(entries[("morning", "2026-01-13", "morning")].audio_path.endswith(
            "morning-report-2026-01-13.ogg"))
        self.assertIsNone(entries[("morning", "2026-01-11", "morning")].audio_path, "an empty file is not audio")
        self.assertIsNone(entries[("catchup", "2026-01-13", "afternoon")].audio_path)

    def test_w83_catchup_audio_cache_pickup_and_slot_isolation(self):
        self.lay_out()
        # Afternoon catch-up audio attaches ONLY to afternoon, never evening; valid Opus gets section timing
        put(self.audio / "catchup-2026-01-13.ogg", make_opus(180.0))
        entries = {e.key: e for e in self.scan().entries}
        aft = entries[("catchup", "2026-01-13", "afternoon")]
        eve = entries[("catchup", "2026-01-13", "evening")]
        self.assertTrue((aft.audio_path or "").endswith("catchup-2026-01-13.ogg"))
        self.assertEqual(aft.audio_timing, "estimated_by_characters")
        self.assertEqual(len(aft.audio_sections or []), len(aft.sections))
        self.assertIsNone(eve.audio_path, "afternoon audio must never cross-wire onto evening slot")

        # Evening audio attaches ONLY to evening; empty afternoon OGG falls through to -breeze variant
        put(self.audio / "catchup-2026-01-13.ogg", b"")
        put(self.audio / "catchup-2026-01-13-breeze.ogg", b"OggS-breeze")
        put(self.audio / "catchup-2026-01-13-evening.ogg", b"OggS-evening")
        entries2 = {e.key: e for e in self.scan().entries}
        self.assertTrue((entries2[("catchup", "2026-01-13", "afternoon")].audio_path or "").endswith(
            "catchup-2026-01-13-breeze.ogg"))
        self.assertTrue((entries2[("catchup", "2026-01-13", "evening")].audio_path or "").endswith(
            "catchup-2026-01-13-evening.ogg"))

        # Alternate evening naming (`catchup-evening-YYYY-MM-DD.ogg`) also attaches to evening only
        (self.audio / "catchup-2026-01-13-evening.ogg").unlink()
        (self.audio / "catchup-2026-01-13-breeze.ogg").unlink()
        put(self.audio / "catchup-evening-2026-01-13.ogg", b"OggS-evening-alt")
        entries3 = {e.key: e for e in self.scan().entries}
        self.assertIsNone(entries3[("catchup", "2026-01-13", "afternoon")].audio_path)
        self.assertTrue((entries3[("catchup", "2026-01-13", "evening")].audio_path or "").endswith(
            "catchup-evening-2026-01-13.ogg"))

    def test_a_missing_vault_or_folder_is_reported_not_raised(self):
        gone = idb.scan_vault(self.root / "nope", self.audio, TODAY)
        self.assertFalse(gone.vault_ok)
        (self.vault / "Daily" / "2026-01-14.md").write_text(MORNING)
        for p in self.catch.iterdir():
            p.unlink()
        self.catch.rmdir(); self.catch.parent.rmdir(); self.catch.parent.parent.rmdir()
        scan = self.scan()
        self.assertEqual(scan.missing_dirs, [idb.CATCHUP_DIR])
        self.assertEqual(idb.summarise(scan)[0], "partial")

    def test_the_vault_is_never_written(self):
        self.lay_out()
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.vault.rglob("*") if p.is_file()}
        names = {p for p in self.vault.rglob("*")}
        self.scan()
        self.run_main()
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.stat().st_size)
                                  for p in self.vault.rglob("*") if p.is_file()})
        self.assertEqual(names, {p for p in self.vault.rglob("*")}, "a file appeared or went")


# --------------------------------------------------------------------------- #
# the table
# --------------------------------------------------------------------------- #
class Writing(Laid):
    def test_rows_ids_json_and_every_promise(self):
        self.lay_out()
        rc, out, err = self.run_main()
        self.assertEqual(rc, 0, err)
        self.assertEqual(table_problems(self.db, self.scan().entries), [])
        ids = [r[0] for r in dump(self.db)]
        self.assertEqual(ids, sorted(ids))
        self.assertIn(20260113 * 10 + 2, ids)       # the 2026-01-13 afternoon catch-up
        self.assertIn(20260113 * 10 + 3, ids)       # its evening one
        self.assertIn(20260114 * 10 + 1, ids)       # today's morning report

    def test_idempotent_and_ids_never_move(self):
        self.lay_out()
        self.run_main(); first = dump(self.db)
        self.run_main(); second = dump(self.db)
        self.assertEqual(first, second)
        self.assertEqual(len(second), 5)
        # an EDITED file updates the row in place; its id is the same
        put(self.daily / "2026-01-14.md", MORNING + "\n## Extra\nBOB.\n", mtime=MTIME + 3600)
        self.run_main(); third = dump(self.db)
        before = {r[0]: r for r in second}
        after = {r[0]: r for r in third}
        self.assertEqual(set(before), set(after))
        changed = [i for i in after if before[i] != after[i]]
        self.assertEqual(changed, [20260114 * 10 + 1])

    def test_a_row_whose_file_has_gone_is_deleted(self):
        self.lay_out()
        self.run_main()
        (self.daily / "2026-01-11.md").unlink()
        rc, out, _ = self.run_main()
        self.assertEqual(rc, 0)
        self.assertNotIn("2026-01-11", [r[3] for r in dump(self.db)])
        self.assertIn("deleted=1", out)

    def test_the_feed_is_ok_partial_or_dead_and_says_why_in_counts(self):
        put(self.daily / "2026-01-14.md", MORNING)
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        self.run_main()
        status, note, ran = self.feed()
        self.assertEqual(status, "ok")
        self.assertIn("2 debriefs for 2026-01-13 to 2026-01-14", note)
        self.assertEqual(ran[:10], datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        # a sync-conflict copy is noise: still ok, but named
        put(self.daily / "2026-01-10.sync-conflict-20260110-AAAA.md", MORNING)
        self.run_main()
        status, note, _ = self.feed()
        self.assertEqual(status, "ok")
        self.assertIn("1 file(s) had a name this importer does not recognise", note)
        # a file we SAW and could not use makes it partial
        put(self.daily / "2026-01-09.md", "# only a title\n")
        self.run_main()
        status, note, _ = self.feed()
        self.assertEqual(status, "partial")
        self.assertIn("1 file(s) had no sections", note)

    def test_a_vault_that_cannot_be_read_marks_dead_and_deletes_nothing(self):
        put(self.daily / "2026-01-14.md", MORNING)
        self.run_main()
        rows = dump(self.db)
        rc, out, err = self.run_main("--vault", str(self.root / "unmounted"))
        self.assertEqual(rc, 0, "an unmounted vault is not a failed build")
        status, note, ran = self.feed()
        self.assertEqual(status, "dead")
        self.assertIn("missing feed, not a day without one", note)
        self.assertEqual(dump(self.db), rows, "an unreadable vault says nothing about what exists")
        self.assertIsNotNone(ran, "the last good run stays on record")
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        ok = con.execute("SELECT ok, error FROM ingest_run WHERE source='debriefs' ORDER BY id DESC"
                         ).fetchone()
        con.close()
        self.assertEqual(ok[0], 0)
        self.assertIn("could not be read", ok[1])

    def test_an_empty_vault_is_dead_not_a_quiet_day(self):
        self.run_main()
        status, note, _ = self.feed()
        self.assertEqual(status, "dead")
        self.assertIn("No usable debriefs in the last 30 days", note)

    def test_a_run_row_is_recorded_without_a_source_health_row(self):
        put(self.daily / "2026-01-14.md", MORNING)
        self.run_main()
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            run = con.execute("SELECT r.rows_upserted, r.ok, r.window_start, c.name FROM ingest_run r"
                              " JOIN connection c ON c.id = r.connection_id"
                              " WHERE r.source = 'debriefs'").fetchone()
            health = con.execute("SELECT COUNT(*) FROM source_health s JOIN connection c"
                                 " ON c.id = s.connection_id WHERE c.name = 'debriefs'").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(run, (1, 1, "2026-01-13T09:02:03Z", "debriefs"))
        self.assertEqual(health, 0)


class Privacy(Base):
    def test_no_heading_or_text_reaches_stdout_stderr_or_the_feed_note(self):
        put(self.daily / "2026-01-14.md", f"## {SENTINEL} heading\n{SENTINEL} body\n")
        put(self.catch / "2026-01-13-script.txt", f"{SENTINEL}: {SENTINEL} {SENTINEL}\n")
        put(self.catch / "2026-01-12-script.txt", "\n\n")
        rc, out, err = self.run_main("--per-day")
        self.assertEqual(rc, 0)
        for stream in (out, err, self.feed()[1]):
            self.assertNotIn(SENTINEL, stream)
        self.assertTrue(out.strip(), "the guard walked nothing: there was no output to inspect")
        # the sentinel IS in the table (the debrief is the product) — proving the check can see it
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM debrief WHERE sections LIKE ?",
                                     (f"%{SENTINEL}%",)).fetchone()[0], 2)
        con.close()

    def test_a_crash_reports_the_exception_class_only_and_marks_the_feed_dead(self):
        put(self.daily / "2026-01-14.md", MORNING)

        def boom(*a, **k):
            raise RuntimeError(SENTINEL)

        real, idb.scan_vault = idb.scan_vault, boom
        try:
            rc, out, err = self.run_main()
        finally:
            idb.scan_vault = real
        self.assertEqual(rc, idb.EXIT_FAILED)
        self.assertIn("RuntimeError", err)
        for stream in (out, err, self.feed()[1]):
            self.assertNotIn(SENTINEL, stream)
        self.assertEqual(self.feed()[0], "dead")


class Cli(Base):
    def test_exit_codes(self):
        self.assertEqual(self.run_main("--days", "0")[0], idb.EXIT_ARGS)
        self.assertEqual(self.run_main("--today", "not-a-date")[0], idb.EXIT_ARGS)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = idb.main(["--db", str(self.root / "absent.db")])
        self.assertEqual(rc, idb.EXIT_DB)

    def test_mark_failed_is_the_builds_fallback(self):
        rc, out, _ = self.run_main("--mark-failed", "importer exited 3")
        self.assertEqual(rc, 0)
        status, note, _ = self.feed()
        self.assertEqual(status, "dead")
        self.assertIn("importer exited 3", note)
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        self.assertEqual(con.execute("SELECT ok, error FROM ingest_run WHERE source='debriefs'").fetchone(),
                         (0, "importer exited 3"))
        con.close()


class BuildShStep(Base):
    """`build.sh` step 5 must survive the importer's failure (W-45), and must say so."""

    def step_block(self) -> str:
        text = (HERE / "build.sh").read_text(encoding="utf-8")
        m = re.search(r'echo "==> 5/5 debriefs.*?\n(python3 import_debriefs\.py --db "\$NEXT" \|\| \{.*?\n\})\n',
                      text, re.S)
        self.assertIsNotNone(m, "build.sh no longer has a step 5 in the expected shape")
        return m.group(1)

    def run_block(self, block: str):
        script = f'set -euo pipefail\nNEXT="{self.db}"\n{block}\necho REACHED-AFTER-STEP-5\n'
        return subprocess.run(["bash", "-c", script], cwd=HERE, capture_output=True, text=True,
                              env={**os.environ, "LIFEOS_VAULT": str(self.vault),
                                   "LIFEOS_DEBRIEF_AUDIO": str(self.audio),
                                   "LIFEOS_ASKS_DIR": str(self.root / "no-asks"),
                                   "LIFEOS_HERMES_STATUS": str(self.root / "no-hermes.status"),
                                   "LIFEOS_ANSWERS_DB": str(self.root / "no-answers.db"),
                                   "LIFEOS_REASKS_LOG": str(self.root / "build.reasks.log")})

    def test_it_runs_after_the_mail_copy(self):
        text = (HERE / "build.sh").read_text(encoding="utf-8")
        self.assertLess(text.index("import_email_cache.py copy"), text.index("import_debriefs.py --db"))
        self.assertLess(text.index("import_debriefs.py --db"), text.index("==> taking the swap lock"))

    def test_a_failing_importer_marks_the_feed_dead_and_the_build_carries_on(self):
        failing = self.step_block().replace('python3 import_debriefs.py --db "$NEXT" ||', "(exit 3) ||", 1)
        self.assertIn("(exit 3)", failing, "the plant did not apply")
        proc = self.run_block(failing)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-AFTER-STEP-5", proc.stdout)
        self.assertIn("exited 3", proc.stderr)
        self.assertEqual(self.feed()[0], "dead")
        self.assertIn("importer exited 3", self.feed()[1])

    def test_PLANT_without_the_catch_the_same_failure_would_stop_the_build(self):
        """The guard can fail: strip the `|| { ... }` and `set -e` ends the script."""
        bare = '(exit 3)'
        proc = self.run_block(bare)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("REACHED-AFTER-STEP-5", proc.stdout)

    def test_a_healthy_importer_passes_through(self):
        put(self.daily / "2026-01-14.md", MORNING)
        proc = self.run_block(self.step_block())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-AFTER-STEP-5", proc.stdout)
        self.assertIn("debriefs:", proc.stdout)


# --------------------------------------------------------------------------- #
# W-53: what each debrief asks of the reader, loaded from asks.py's files
# --------------------------------------------------------------------------- #
import asks as asks_mod  # noqa: E402


def asks_rows(db: Path):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        sets = con.execute("SELECT debrief_id, text_sha256, model, extracted_at_utc, ask_count"
                           " FROM debrief_ask_set ORDER BY debrief_id").fetchall()
        rows = con.execute("SELECT ask_id, debrief_id, ordinal, section_index, quote, kind, prompt"
                           " FROM debrief_ask ORDER BY debrief_id, ordinal").fetchall()
        return sets, rows
    finally:
        con.close()


def asks_table_problems(db: Path) -> list[str]:
    """What is wrong with the ask tables: a count that disagrees with its rows, an ask whose quote is not
    verbatim in its section of its debrief, an id that is not the hash of its content."""
    bad = []
    sets, rows = asks_rows(db)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for did, sha, model, at, count in sets:
            mine = [r for r in rows if r[1] == did]
            if len(mine) != count:
                bad.append(f"debrief {did}: ask_count {count} but {len(mine)} rows")
            kind, slot, day, sections = con.execute(
                "SELECT kind, slot, debrief_date, sections FROM debrief WHERE id = ?", (did,)).fetchone()
            secs = json.loads(sections)
            if sha != idb.sections_digest(secs):
                bad.append(f"debrief {did}: the digest is not the text's")
            for ask_id, _, ordinal, idx, quote, k, prompt in mine:
                if not (0 <= idx < len(secs)) or quote not in secs[idx]["text"]:
                    bad.append(f"{ask_id}: quote is not verbatim in its section")
                if ask_id != asks_mod.ask_id(kind, slot, day, idx, quote):
                    bad.append(f"{ask_id}: id is not the hash of the ask")
        if any(r[1] not in {s[0] for s in sets} for r in rows):
            bad.append("an ask with no set")
    finally:
        con.close()
    return bad


class AsksLoading(Laid):
    KEY = ("catchup", "afternoon", "2026-01-13")

    def setUp(self):
        super().setUp()
        self.asks_dir = self.root / "asks"
        self.asks_dir.mkdir()

    def run_with_asks(self):
        return self.run_main("--asks-dir", str(self.asks_dir))

    def sections(self):
        return idb.parse_catchup(CATCHUP)[0]

    def record(self, picks, key=None, sections=None, **over):
        kind, slot, day = key or self.KEY
        secs = sections or self.sections()
        items = [{"id": asks_mod.ask_id(kind, slot, day, i, q), "section_index": i, "quote": q, "kind": k,
                  "prompt": f"Handle: {k}"} for i, q, k in picks]
        rec = {"v": 1, "prompt_v": asks_mod.PROMPT_VERSION, "kind": kind, "slot": slot, "date": day,
               "text_sha256": idb.sections_digest(secs), "model": "local-model",
               "extracted_at_utc": "2026-01-13T21:30:00Z", "asks": items}
        rec.update(over)
        return rec

    PICKS = [(1, "BOB asked about the form.", "answer"), (2, "Reply to ALICE.", "reply"),
             (2, "Sign the form.", "do")]

    def put_record(self, rec):
        asks_mod.write_record(self.asks_dir, rec)

    def test_a_file_for_the_current_text_becomes_rows_and_every_promise_holds(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS))
        rc, out, err = self.run_with_asks()
        self.assertEqual(rc, 0, err)
        sets, rows = asks_rows(self.db)
        self.assertEqual([(s[0], s[4]) for s in sets], [(20260113 * 10 + 2, 3)])
        self.assertEqual([(r[2], r[3], r[4], r[5]) for r in rows],
                         [(0, 1, "BOB asked about the form.", "answer"), (1, 2, "Reply to ALICE.", "reply"),
                          (2, 2, "Sign the form.", "do")])
        self.assertEqual(asks_table_problems(self.db), [])
        self.assertIn("asks: 3 ask(s) on 1 debrief(s)", out)

    def test_a_debrief_read_with_no_asks_has_a_set_and_one_not_read_has_none(self):
        self.lay_out()
        self.put_record(self.record([]))
        self.run_with_asks()
        sets, rows = asks_rows(self.db)
        self.assertEqual([(s[0], s[4]) for s in sets], [(20260113 * 10 + 2, 0)])     # read: asks nothing
        self.assertEqual(rows, [])
        # every other debrief has NO set row: "not read" is not "asks nothing"
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        n_debriefs = con.execute("SELECT COUNT(*) FROM debrief").fetchone()[0]
        con.close()
        self.assertGreater(n_debriefs, len(sets))

    def test_a_file_for_other_text_contributes_nothing_and_the_note_says_it_changed(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS, text_sha256="0" * 64))
        self.run_with_asks()
        self.assertEqual(asks_rows(self.db), ([], []))
        self.assertIn("1 changed since it was read", self.feed()[1])

    def test_a_file_that_is_wrong_in_a_way_the_importer_can_see_is_dropped_ask_by_ask(self):
        self.lay_out()
        rec = self.record(self.PICKS)
        rec["asks"][0]["quote"] = "A sentence nobody wrote."
        rec["asks"][1]["kind"] = "remind"
        self.put_record(rec)
        rc, out, _ = self.run_with_asks()
        self.assertEqual(rc, 0)
        sets, rows = asks_rows(self.db)
        self.assertEqual(([s[4] for s in sets], [r[4] for r in rows]), ([1], ["Sign the form."]))
        self.assertEqual(asks_table_problems(self.db), [])
        self.assertIn("2 ask(s) failed the importer's re-check", self.feed()[1])
        self.assertNotIn("nobody wrote", self.feed()[1] + out)

    def test_an_unreadable_file_is_ignored_and_each_file_is_used_only_for_its_own_debrief(self):
        self.lay_out()
        (self.asks_dir / "catchup-afternoon-2026-01-13.json").write_text("{not json")
        self.put_record(self.record(self.PICKS, key=("catchup", "evening", "2026-01-13")))
        self.run_with_asks()
        sets, _ = asks_rows(self.db)
        self.assertEqual([s[0] for s in sets], [20260113 * 10 + 3])

    def test_a_rebuild_replaces_the_asks_and_a_removed_file_removes_them(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS))
        self.run_with_asks()
        first = asks_rows(self.db)
        self.run_with_asks()
        self.assertEqual(asks_rows(self.db), first, "a second build must be row-identical")
        self.put_record(self.record(self.PICKS[:1]))
        self.run_with_asks()
        self.assertEqual([r[4] for r in asks_rows(self.db)[1]], ["BOB asked about the form."])
        (self.asks_dir / "catchup-afternoon-2026-01-13.json").unlink()
        self.run_with_asks()
        self.assertEqual(asks_rows(self.db), ([], []))

    def test_a_debrief_whose_file_has_gone_takes_its_asks_with_it(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS))
        self.run_with_asks()
        (self.catch / "2026-01-13-script.txt").unlink()
        self.run_with_asks()
        self.assertEqual(asks_rows(self.db), ([], []))

    def test_the_note_carries_counts_and_the_runs_category_never_a_word_of_an_ask(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS))
        (self.asks_dir / asks_mod.STATUS_NAME).write_text(json.dumps(
            {"v": 1, "ok": False, "reason": "the local model is not answering <b>SENTINEL</b>\n", "pending": 2}))
        rc, out, err = self.run_with_asks()
        note = self.feed()[1]
        self.assertIn("Asks: 1 of 4 debriefs from the last 3 days", note)
        self.assertIn("the last reading run failed: the local model is not answering", note)
        for needle in (SENTINEL, "BOB", "ALICE", "Reply to", "<b>", "Handle:"):
            self.assertNotIn(needle, note + out + err)

    def test_no_status_means_the_note_says_no_run_has_been_recorded(self):
        self.lay_out()
        self.run_with_asks()
        self.assertIn("no reading run has been recorded", self.feed()[1])

    def test_a_missing_directory_is_no_asks_and_no_error(self):
        self.lay_out()
        rc, out, err = self.run_main("--asks-dir", str(self.root / "never-made"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(asks_rows(self.db), ([], []))

    def test_asks_table_problems_notices_each_corruption(self):
        self.lay_out()
        self.put_record(self.record(self.PICKS))
        self.run_with_asks()
        self.assertEqual(asks_table_problems(self.db), [])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE debrief_ask SET quote = 'A sentence nobody wrote.' WHERE ordinal = 0")
        con.execute("UPDATE debrief_ask SET section_index = 3 WHERE ordinal = 1")
        con.execute("UPDATE debrief_ask_set SET ask_count = 9")
        con.execute("UPDATE debrief_ask_set SET text_sha256 = ?", ("a" * 64,))
        con.commit(); con.close()
        found = " | ".join(asks_table_problems(self.db))
        for needle in ("not verbatim", "not the hash", "ask_count", "digest"):
            self.assertIn(needle, found)


# --------------------------------------------------------------------------- #
# W-54: how many of your answers have reached Hermes, in the `debriefs` note
# --------------------------------------------------------------------------- #
class HermesNote(Laid):
    def put_status(self, **over):
        st = {"v": 1, "at_utc": idb.iso(idb.utc_now()), "ok": True, "reason": None, "waiting": 2, "sent": 7, "failing": 0, "orphans": 0}
        st.update(over)
        path = self.root / "answers_sent.status"
        path.write_text(json.dumps(st))
        return path

    def note(self, path):
        self.lay_out()
        rc, out, err = self.run_main("--hermes-status", str(path))
        self.assertEqual(rc, 0, err)
        return self.feed()[1], out + err

    def test_the_note_says_sent_waiting_failing(self):
        note, _ = self.note(self.put_status())
        self.assertIn(" Answers to Hermes: 7 sent, 2 waiting, 0 failing.", note)

    def test_a_failed_run_says_why_in_the_jobs_own_category_words(self):
        note, out = self.note(self.put_status(ok=False, reason="Hindsight is not answering <b>SENTINEL</b>\n", failing=1))
        self.assertIn("1 failing (the last run failed: Hindsight is not answering", note)
        self.assertNotIn("<b>", note)

    def test_a_status_that_is_old_says_the_sender_has_stopped(self):
        note, _ = self.note(self.put_status(at_utc="2026-01-14T10:00:00Z"))
        self.assertIn("the sender has not run for over 45 minutes", note)

    def test_no_status_file_means_no_sentence_and_junk_is_ignored(self):
        self.lay_out()
        self.run_main()
        self.assertNotIn("Answers to Hermes", self.feed()[1])
        bad = self.root / "junk.status"
        bad.write_text("{not json")
        self.assertEqual(idb.hermes_sentence(idb.read_hermes_status(bad, NOW)), "")
        bad.write_text(json.dumps({"ok": "yes"}))
        self.assertIsNone(idb.read_hermes_status(bad, NOW))
        bad.write_text(json.dumps({"ok": True, "waiting": -3, "sent": "many", "at_utc": "nope"}))
        st = idb.read_hermes_status(bad, NOW)
        self.assertEqual((st["waiting"], st["sent"], st["stale"]), (0, 0, True))

    def test_the_note_never_carries_a_word_of_an_answer(self):
        note, out = self.note(self.put_status(reason="the sender saw SENTINEL"))
        self.assertNotIn("BOB", note + out)


# --------------------------------------------------------------------------- #
# W-55: how often an ask comes back, in the `debriefs` note and in a per-day log
# --------------------------------------------------------------------------- #
import reasks  # noqa: E402

ANSWERS_DDL = """
CREATE TABLE answer (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL, state TEXT NOT NULL,
  note TEXT, answered_at_utc TEXT NOT NULL) STRICT;
"""


class ReaskNote(AsksLoading):
    """Two debriefs a day apart ask the same thing in different words; the importer counts and says so."""
    FIRST = ("catchup", "afternoon", "2026-01-13")
    SECOND = ("catchup", "evening", "2026-01-13")
    EARLY = "2026-01-13T09:02:03Z"            # MTIME: the afternoon debrief's written_at_utc
    LATE = "2026-01-13T11:02:03Z"             # MTIME + 2 h: the evening debrief's

    def setUp(self):
        super().setUp()
        self.answers = self.root / "answers.db"
        self.log = self.root / "reasks.test.log"

    def lay_two(self, second_prompt="Get the dentist form signed and sent to ALICE"):
        self.lay_out()
        put(self.catch / "2026-01-13-evening-script.txt", CATCHUP, MTIME + 7200)
        first = self.record([(1, "BOB asked about the form.", "answer")], key=self.FIRST)
        first["asks"][0]["prompt"] = "Send ALICE the signed dentist form"
        second = self.record([(1, "BOB asked about the form.", "answer")], key=self.SECOND)
        second["asks"][0]["prompt"] = second_prompt
        self.put_record(first)
        self.put_record(second)
        return first["asks"][0]["id"], second["asks"][0]["id"]

    def answer(self, ask_id, state, at):
        con = sqlite3.connect(self.answers)
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='answer'").fetchone():
            con.executescript(ANSWERS_DDL)
        con.execute("INSERT INTO answer (ask_id, state, answered_at_utc) VALUES (?,?,?)", (ask_id, state, at))
        con.commit()
        con.close()

    def build(self, *extra):
        rc, out, err = self.run_main("--asks-dir", str(self.asks_dir), "--answers-db", str(self.answers),
                                     "--reasks-log", str(self.log), *extra)
        self.assertEqual(rc, 0, err)
        return self.feed()[1], out + err

    def test_a_reworded_repeat_is_counted_and_no_answer_says_not_measurable_never_zero(self):
        self.lay_two()
        note, _ = self.build()
        self.assertIn(" Repeats: 1 of 1 asks repeat an earlier one; whether an answered ask comes back is not measurable yet", note)
        self.assertNotIn("0 of", note.split("Repeats:")[1].split(" Links you broke")[0])   # (W-56's own sentence says "0 of 1")

    def test_an_answer_then_a_later_repeat_is_counted_as_back(self):
        first, _ = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")          # between the two debriefs
        note, out = self.build()
        self.assertIn("Repeats: 1 of 1 asks repeat an earlier one; 1 of 1 answered asks came back.", note)
        self.assertIn("answers.db opened ro", out)

    def test_an_answer_after_the_last_debrief_is_not_measurable_yet_never_0(self):
        first, _ = self.lay_two()
        self.answer(first, "wrong", "2026-01-13T12:00:00Z")         # after both
        note, _ = self.build()
        self.assertIn("is not measurable yet (no debrief has been written since an answer)", note)
        self.assertNotIn("answered asks came back", note)

    def test_different_asks_are_not_counted(self):
        self.lay_two(second_prompt="Pay the plumber for the kitchen tap")
        note, _ = self.build()
        self.assertIn("Repeats: 0 of 1 asks repeat an earlier one", note)    # a measured 0: there WAS something to compare

    def test_a_debrief_with_no_asks_read_adds_no_sentence_and_no_log(self):
        self.lay_out()
        note, _ = self.build()
        self.assertNotIn("Repeats:", note)
        self.assertFalse(self.log.exists())

    def test_the_log_has_one_counts_only_line_per_local_day(self):
        first, _ = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        self.build()
        self.build()
        recs = reasks.read_log(self.log)
        self.assertEqual(len(recs), 1)
        self.assertEqual({k: recs[0][k] for k in reasks.LOG_KEYS},
                         {"asks": 2, "comparable": 1, "repeats": 1, "answered": 1, "answered_then_back": 1, "answered_exposed": 1})
        self.assertEqual(recs[0]["day"], TODAY.isoformat())
        raw = self.log.read_text()
        for word in ("dentist", "ALICE", "BOB", "form", "Send"):
            self.assertNotIn(word, raw)

    def test_the_counts_equal_what_the_read_model_holds(self):
        first, _ = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        self.build()
        held = reasks.analyse(reasks.asks_from_db(self.db), reasks.load_answers(self.answers)[0]).counts
        self.assertEqual(held, {k: reasks.read_log(self.log)[0][k] for k in reasks.LOG_KEYS})

    def test_unreadable_answers_are_said_not_guessed_and_nothing_is_logged(self):
        self.lay_two()
        self.answers.write_bytes(b"not a database" * 40)
        note, _ = self.build()
        self.assertIn("your answers could not be read just now", note)
        self.assertNotIn("came back", note)
        self.assertFalse(self.log.exists())

    def test_a_log_that_cannot_be_written_never_fails_the_import(self):
        self.lay_two()
        (self.root / "nodir").write_text("a file, not a folder")
        rc, out, err = self.run_main("--asks-dir", str(self.asks_dir), "--reasks-log", str(self.root / "nodir" / "x.log"))
        self.assertEqual(rc, 0, err)
        self.assertIn("could not be logged", self.feed()[1])

    def test_answers_db_is_opened_read_only_and_no_text_reaches_the_note_or_stdout(self):
        first, _ = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        before = (self.answers.read_bytes(), sorted(p.name for p in self.root.iterdir() if p.name.startswith("answers")))
        note, out = self.build()
        self.assertEqual((self.answers.read_bytes(), sorted(p.name for p in self.root.iterdir() if p.name.startswith("answers"))), before)
        for word in ("dentist", "ALICE", "BOB asked", "Send ALICE"):
            self.assertNotIn(word, note + out)

    def test_the_default_log_follows_the_db_never_the_live_log(self):
        d = Path("/x/readmodel")
        self.assertEqual(idb.default_reasks_log(d / "lifeos.db.next"), d / "reasks.log")
        self.assertEqual(idb.default_reasks_log(d / "lifeos.db"), d / "reasks.log")
        self.assertEqual(idb.default_reasks_log(d / ".verify_x.db.next"), d / ".verify_x.db.reasks.log")
        self.assertEqual(idb.default_reasks_log(d / "build.db"), d / "build.db.reasks.log")

    def test_without_a_flag_a_run_writes_its_log_beside_the_db(self):
        self.lay_two()
        rc, _, err = self.run_main("--asks-dir", str(self.asks_dir))
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.root / "build.db.reasks.log").is_file())


def reask_problems(mod, root: Path) -> list[str]:
    """The importer-side promises of W-55 on `mod` (import_debriefs or a planted copy of it): where the log goes, and
    that unreadable answers write nothing. Reported as broken promises so a plant can be seen to turn it red."""
    out = []
    d = Path("/x/readmodel")
    for given, want in ((d / "lifeos.db.next", d / "reasks.log"), (d / ".verify_x.db.next", d / ".verify_x.db.reasks.log")):
        if mod.default_reasks_log(given) != want:
            out.append(f"log path: {given.name} -> {mod.default_reasks_log(given).name}, wanted {want.name}")
    junk = root / "junk-answers.db"
    junk.write_bytes(b"not a database" * 40)
    log = root / "plant.log"
    sc = mod.Scan()
    e = idb.Entry("catchup", "afternoon", "2026-01-13", "2026-01-13T09:00:00Z", "x", [], None,
                  asks=[{"id": "a" * 16, "prompt": "Send ALICE the dentist form", "quote": "the form", "section_index": 0, "kind": "do"}])
    sc.entries.append(e)
    mod.attach_reasks(sc, junk, log, NOW, TODAY)
    if log.exists():
        out.append("log: a line was written although the answers could not be read")
    if "could not be read" not in sc.reasks_note:
        out.append("note: unreadable answers were not said")
    return out


class ReaskPlants(Base):
    SOURCE = (HERE / "import_debriefs.py").read_text(encoding="utf-8")

    def planted(self, old, new):
        assert self.SOURCE.count(old) == 1, f"plant {old!r} matched {self.SOURCE.count(old)} times"
        import types
        mod = types.ModuleType("import_debriefs_planted")
        mod.__file__ = str(HERE / "import_debriefs.py")
        sys.modules["import_debriefs_planted"] = mod
        exec(compile(self.SOURCE.replace(old, new), "import_debriefs_planted.py", "exec"), mod.__dict__)
        return mod

    def test_unplanted_is_green(self):
        self.assertEqual(reask_problems(idb, self.root), [])

    def test_a_log_path_that_ignores_the_db_name_is_caught(self):
        mod = self.planted('return base.with_name(base.name + ".reasks.log")', 'return base.with_name("reasks.log")')
        self.assertTrue(any("log path" in p for p in reask_problems(mod, self.root)))

    def test_a_next_suffix_left_on_is_caught(self):
        mod = self.planted('base = db.with_name(db.name[:-len(".next")]) if db.name.endswith(".next") else db', "base = db")
        self.assertTrue(any("log path" in p for p in reask_problems(mod, self.root)))

    def test_logging_when_the_answers_could_not_be_read_is_caught(self):
        mod = self.planted("if log_path is not None and answers is not None and", "if log_path is not None and")
        self.assertTrue(any("log:" in p for p in reask_problems(mod, self.root)))

    def test_claiming_a_count_when_the_answers_could_not_be_read_is_caught(self):
        mod = self.planted("answers_ok=answers is not None", "answers_ok=True")
        self.assertTrue(any("note:" in p for p in reask_problems(mod, self.root)))

    def test_the_sentence_left_out_of_the_note_is_caught_by_the_cli_tests(self):
        mod = self.planted("    note += scan.reasks_note\n", "")
        sc = mod.Scan()
        sc.entries.append(idb.Entry("morning", "morning", "2026-01-13", "2026-01-13T09:00:00Z", "x", [{"heading": "h", "text": "t"}], None))
        sc.reasks_note = " Repeats: 1 of 1 asks repeat an earlier one."
        self.assertNotIn("Repeats:", mod.summarise(sc)[1])
        sc2 = idb.Scan()
        sc2.entries = sc.entries
        sc2.reasks_note = sc.reasks_note
        self.assertIn("Repeats:", idb.summarise(sc2)[1])


# --------------------------------------------------------------------------- #
# W-56: the importer stores the earlier ask a repeated ask repeats; a link the owner broke stays broken
# --------------------------------------------------------------------------- #
BREAK_DDL = """
CREATE TABLE link_break (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT NOT NULL UNIQUE,
  twin_ask_id TEXT NOT NULL, broken_at_utc TEXT NOT NULL) STRICT;
"""


def links_of(db: Path) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return dict(con.execute("SELECT ask_id, repeats_ask_id FROM debrief_ask").fetchall())
    finally:
        con.close()


def break_problems(mod, root: Path) -> list[str]:
    """The W-56 promises on `mod` (import_debriefs or a planted copy): a link the owner broke is not written, one the
    owner left alone is, and a break file that cannot be read writes no link at all. Broken promises, so a plant can
    be seen to turn it red."""
    out = []
    first, second = "1" * 16, "2" * 16

    def scan_with(answers):
        sc = mod.Scan()
        for slot, stamp, ask_id, prompt in (("afternoon", "2026-01-13T09:00:00Z", first, "Send ALICE the signed dentist form"),
                                            ("evening", "2026-01-13T11:00:00Z", second, "Get the dentist form signed and sent to ALICE")):
            sc.entries.append(idb.Entry("catchup", slot, "2026-01-13", stamp, "x", [], None,
                                        asks=[{"id": ask_id, "prompt": prompt, "quote": "the dentist form for ALICE",
                                               "section_index": 0, "kind": "do"}]))
        mod.attach_reasks(sc, answers, None, NOW, TODAY)
        return sc

    plain = root / "plain-answers.db"
    con = sqlite3.connect(plain)
    con.executescript(ANSWERS_DDL + BREAK_DDL)
    con.commit(); con.close()
    if scan_with(plain).ask_links != {second: first}:
        out.append(f"link: an unbroken repeat was not linked: {scan_with(plain).ask_links}")
    broke = root / "broke-answers.db"
    con = sqlite3.connect(broke)
    con.executescript(ANSWERS_DDL + BREAK_DDL)
    con.execute("INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES (?,?,?)", (second, first, "2026-01-13T12:00:00Z"))
    con.commit(); con.close()
    sc = scan_with(broke)
    if sc.ask_links:
        out.append(f"break: a link the owner broke was written anyway: {sc.ask_links}")
    if "Links you broke: 1 of 1." not in sc.reasks_note:
        out.append(f"count: the broken link was not counted in the note: {sc.reasks_note!r}")
    junk = root / "junk-answers.db"
    junk.write_bytes(b"not a database" * 40)
    sc = scan_with(junk)
    if sc.ask_links:
        out.append(f"unreadable: links were written although the breaks could not be read: {sc.ask_links}")
    return out


class AskLinks(ReaskNote):
    """W-56. `lay_two` writes two debriefs a few hours apart that ask the same thing in different words."""

    def build_with(self, *extra):
        rc, out, err = self.run_main("--asks-dir", str(self.asks_dir), "--answers-db", str(self.answers),
                                     "--reasks-log", str(self.log), *extra)
        self.assertEqual(rc, 0, err)
        return out + err

    def break_it(self, ask_id, twin):
        con = sqlite3.connect(self.answers)
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='link_break'").fetchone():
            con.executescript(BREAK_DDL)
        con.execute("INSERT INTO link_break (ask_id, twin_ask_id, broken_at_utc) VALUES (?,?,?)", (ask_id, twin, "2026-01-13T12:00:00Z"))
        con.commit()
        con.close()

    def test_the_later_ask_points_at_the_earlier_one_and_the_earlier_points_at_nothing(self):
        first, second = self.lay_two()
        self.build_with()
        self.assertEqual(links_of(self.db), {first: None, second: first})

    def test_a_different_ask_is_not_linked(self):
        first, second = self.lay_two(second_prompt="Pay the plumber for the kitchen tap")
        self.build_with()
        self.assertEqual(links_of(self.db), {first: None, second: None})

    def test_a_broken_link_stays_unlinked_across_rebuilds_and_is_counted(self):
        first, second = self.lay_two()
        self.build_with()
        self.assertEqual(links_of(self.db)[second], first)
        self.break_it(second, first)
        for _ in range(2):                                          # and again: a rebuild must not bring it back
            self.build_with()
            self.assertEqual(links_of(self.db), {first: None, second: None})
        note = self.feed()[1]
        self.assertIn("Repeats: 1 of 1 asks repeat an earlier one", note)
        self.assertIn("Links you broke: 1 of 1.", note)

    def test_with_no_break_the_count_says_zero_of_what_there_was(self):
        self.lay_two()
        self.build_with()
        self.assertIn("Links you broke: 0 of 1.", self.feed()[1])

    def test_the_break_file_is_opened_read_only(self):
        first, second = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        self.break_it(second, first)
        before = (self.answers.read_bytes(), sorted(p.name for p in self.root.iterdir() if p.name.startswith("answers")))
        self.build_with()
        self.assertEqual((self.answers.read_bytes(), sorted(p.name for p in self.root.iterdir() if p.name.startswith("answers"))), before)

    def test_a_break_file_that_cannot_be_read_writes_no_link_and_says_so(self):
        first, second = self.lay_two()
        self.answers.write_bytes(b"not a database" * 40)
        self.build_with()
        self.assertEqual(links_of(self.db), {first: None, second: None})
        note = self.feed()[1]
        self.assertIn("your broken links were unreadable", note)
        self.assertNotIn("Links you broke", note)                   # never a 0 that means "unknown"

    def test_a_break_is_not_an_answer_and_an_answer_is_not_a_break(self):
        first, second = self.lay_two()
        self.break_it(second, first)
        self.assertEqual(reasks.load_answers(self.answers)[0], {})   # no `answer` table rows: a break is no answer
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        self.assertEqual(reasks.load_breaks(self.answers)[0], {second})

    def test_a_broken_repeat_does_not_count_as_the_answered_ask_coming_back(self):
        first, second = self.lay_two()
        self.answer(first, "done", "2026-01-13T10:00:00Z")
        self.break_it(second, first)
        self.build_with()
        self.assertIn("0 of 1 answered asks came back", self.feed()[1])

    def test_when_the_twin_leaves_the_read_model_the_link_is_dropped_not_dangling(self):
        first, second = self.lay_two()
        self.build_with()
        self.assertEqual(links_of(self.db)[second], first)
        (self.asks_dir / asks_mod.record_name(*self.FIRST)).unlink()     # the first debrief's asks are gone
        self.build_with()
        self.assertEqual(links_of(self.db), {second: None})
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA foreign_keys = ON")
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        con.close()

    def test_the_importer_survives_a_pair_the_schema_refuses(self):
        first, second = self.lay_two()
        self.build_with()
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA foreign_keys = ON")
        idb._write_links(con, {first: second})                      # an earlier ask "repeating" a later one: refused, skipped
        con.commit()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM debrief_ask WHERE repeats_ask_id IS NOT NULL").fetchone()[0], 0)
        con.close()


class AskLinkPlants(Base):
    SOURCE = (HERE / "import_debriefs.py").read_text(encoding="utf-8")

    def planted(self, old, new):
        assert self.SOURCE.count(old) == 1, f"plant {old!r} matched {self.SOURCE.count(old)} times"
        import types
        mod = types.ModuleType("import_debriefs_planted_links")
        mod.__file__ = str(HERE / "import_debriefs.py")
        sys.modules["import_debriefs_planted_links"] = mod
        exec(compile(self.SOURCE.replace(old, new), "import_debriefs_planted_links.py", "exec"), mod.__dict__)
        return mod

    def test_unplanted_is_green(self):
        self.assertEqual(break_problems(idb, self.root), [])

    def test_an_importer_that_ignores_the_breaks_is_caught(self):
        mod = self.planted("breaks, bhow = reasks.load_breaks(answers_db)", "breaks, bhow = set(), 'absent'")
        self.assertTrue(any("break:" in p for p in break_problems(mod, self.root)))

    def test_an_importer_that_writes_the_rules_links_when_the_breaks_are_unreadable_is_caught(self):
        mod = self.planted("scan.ask_links = {} if breaks is None else {k: v for k, v in res.links.items() if v}",
                           "scan.ask_links = {k: v for k, v in res.links.items() if v}")
        self.assertTrue(any("unreadable:" in p for p in break_problems(mod, self.root)))

    def test_a_note_that_forgets_the_broken_count_is_caught(self):
        mod = self.planted("broken=breaks)", "broken=None)")
        self.assertTrue(any("count:" in p for p in break_problems(mod, self.root)))

    def test_links_that_are_never_cleared_survive_a_new_break(self):
        """`_write_links` clears first: without that a link broken since the last build would stay in the table."""
        mod = self.planted('con.execute("UPDATE debrief_ask SET repeats_ask_id = NULL WHERE repeats_ask_id IS NOT NULL")', "pass")
        first, second = "3" * 16, "4" * 16
        con = sqlite3.connect(":memory:")
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(SCHEMA.read_text(encoding="utf-8"))
        for did, stamp, ask_id in ((idb.debrief_id("2026-01-13", "afternoon"), "2026-01-13T09:00:00Z", first),
                                   (idb.debrief_id("2026-01-13", "evening"), "2026-01-13T11:00:00Z", second)):
            con.execute("INSERT INTO debrief (id, kind, slot, debrief_date, written_at_utc, source_path, sections, chars)"
                        " VALUES (?, 'catchup', ?, '2026-01-13', ?, 'x', ?, 1)",
                        (did, "afternoon" if ask_id == first else "evening", stamp, '[{"heading":"h","text":"t"}]'))
            con.execute("INSERT INTO debrief_ask_set (debrief_id, text_sha256, model, extracted_at_utc, ask_count) VALUES (?,?,?,?,1)",
                        (did, "a" * 64, "m", "2026-01-13T12:00:00Z"))
            con.execute("INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt) VALUES (?,?,0,0,'q','do','p')", (ask_id, did))
        for m, label in ((idb, "real"), (mod, "planted")):
            m._write_links(con, {second: first})
            m._write_links(con, {})                                    # the owner broke it: the next build has no link
            left = con.execute("SELECT repeats_ask_id FROM debrief_ask WHERE ask_id = ?", (second,)).fetchone()[0]
            if label == "real":
                self.assertIsNone(left)
            else:
                self.assertEqual(left, first, "the plant should leave the stale link in place")
        con.close()


# --------------------------------------------------------------------------- #
# rule 10: show each check able to fail
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# W-52: the length of an ogg, and where each section starts in it
# --------------------------------------------------------------------------- #
class OggDuration(Base):
    def at(self, data: bytes, name: str = "x.ogg") -> Path:
        return put(self.root / name, data)

    def test_the_last_pages_granule_minus_the_pre_skip_over_48000(self):
        for seconds in (0.5, 12.0, 199.25, 548.0):
            got = idb.ogg_duration_seconds(self.at(make_opus(seconds)))
            self.assertAlmostEqual(got, seconds, delta=0.001, msg=f"{seconds}")

    def test_the_pre_skip_is_read_from_the_file_not_assumed(self):
        a = idb.ogg_duration_seconds(self.at(make_opus(10.0, pre_skip=0)))
        b = idb.ogg_duration_seconds(self.at(make_opus(10.0, pre_skip=3840)))
        self.assertAlmostEqual(a, 10.0, delta=0.001)
        self.assertAlmostEqual(b, 10.0, delta=0.001)
        # the same granule with a different pre-skip is a different length: 3840 samples = 80 ms
        raw = make_opus(10.0, pre_skip=312, last_granule=480000 + 312)
        self.assertAlmostEqual(idb.ogg_duration_seconds(self.at(raw)), 10.0, delta=0.001)

    def test_a_file_longer_than_the_tail_it_reads_still_has_its_length(self):
        big = make_opus(321.0, pages=40, page_bytes=9000)
        self.assertGreater(len(big), idb.OGG_TAIL_BYTES * 3)
        self.assertAlmostEqual(idb.ogg_duration_seconds(self.at(big)), 321.0, delta=0.001)

    def test_an_OggS_inside_a_payload_is_not_taken_for_the_last_page(self):
        self.assertAlmostEqual(idb.ogg_duration_seconds(self.at(make_opus(77.0, trap=True))), 77.0, delta=0.001)

    def test_vorbis_counts_at_its_own_sample_rate(self):
        self.assertAlmostEqual(idb.ogg_duration_seconds(self.at(make_vorbis(33.0, 22050))), 33.0, delta=0.001)

    def test_a_real_ogg_made_by_ffmpeg_agrees_with_ffprobe(self):
        self.assertTrue(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                        "ffmpeg/ffprobe are required to run this test: a missing tool fails, it does not skip")
        out = self.root / "tone.ogg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=37.3:sample_rate=24000",
                        "-c:a", "libopus", "-b:a", "48k", "-ac", "1", "-f", "ogg", str(out)],
                       check=True, stdin=subprocess.DEVNULL)
        probed = float(json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(out)],
            capture_output=True, text=True, check=True).stdout)["format"]["duration"])
        got = idb.ogg_duration_seconds(out)
        self.assertAlmostEqual(got, probed, delta=0.05)
        self.assertAlmostEqual(got, 37.3, delta=0.05)

    def test_what_has_no_readable_length_is_none_never_a_guess(self):
        good = make_opus(30.0)
        cases = {
            "empty": b"",
            "not an ogg": b"OggS-synthetic",
            "truncated tail": good[:-100],
            "trailing bytes after the last page": good + b"\x00" * 50,
            "no capture pattern": b"\x00" * 5000,
            "last page finished no packet (granule -1)": make_opus(30.0, last_granule=-1),
            "an absurd length": make_opus(13 * 3600.0),
            "not Opus or Vorbis": ogg_page(1, 0, 0, b"fLaC" + b"\x00" * 40, 2) + ogg_page(1, 1, 480000, b"x" * 100, 4),
            "granule before the pre-skip": make_opus(30.0, last_granule=100),
        }
        for name, data in cases.items():
            self.assertIsNone(idb.ogg_duration_seconds(self.at(data, "c.ogg")), name)
        self.assertIsNone(idb.ogg_duration_seconds(self.root / "missing.ogg"))

    def test_PLANT_a_naive_last_OggS_scan_would_be_fooled_by_the_trap(self):
        data = make_opus(77.0, trap=True)
        true_granule = int(round(77.0 * 48000)) + 312
        naive = int.from_bytes(data[data.rfind(b"OggS") + 6:data.rfind(b"OggS") + 14], "little", signed=True)
        self.assertNotEqual(naive, true_granule, "the trap must be the LAST capture pattern, or it traps nothing")
        self.assertAlmostEqual(idb.ogg_duration_seconds(self.at(data)), 77.0, delta=0.001)


class SectionStarts(Base):
    def test_starts_problem_names_each_way_a_series_can_be_wrong(self):
        ok = [0.0, 4.0, 4.0, 10.5]
        self.assertIsNone(idb.starts_problem(ok, 4, 30.0))
        for bad, why in (([0.0, 4.0], "not one start"), ("x", "not one start"), ([1.0, 2.0, 3.0, 4.0], "does not start at 0"),
                         ([0.0, 5.0, 4.0, 6.0], "backwards"), ([0.0, 1.0, 2.0, 99.0], "after the end"),
                         ([0.0, float("nan"), 2.0, 3.0], "finite"), ([0.0, True, 2.0, 3.0], "finite"),
                         ([0.0, None, 2.0, 3.0], "finite"), ([0.0, "1", 2.0, 3.0], "finite")):
            self.assertIn(why, idb.starts_problem(bad, 4, 30.0) or "", repr(bad))


class AudioSections(Laid):
    """The importer's own claim: every debrief with audio has one start per section, or NULL and a count."""

    def lay_audio(self):
        put(self.daily / "2026-01-14.md", MORNING)
        put(self.daily / "2026-01-13.md", MORNING)
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        put(self.audio / "morning-report-2026-01-14.ogg", make_opus(120.0))          # Hermes' own: no manifest
        put(self.audio / "morning-report-2026-01-13.ogg", b"OggS-synthetic")         # audio, but no readable length

    def entries(self):
        return {e.key: e for e in self.scan().entries}

    def test_hermes_own_morning_ogg_gets_an_estimate_from_its_own_length(self):
        import speak
        self.lay_audio()
        e = self.entries()[("morning", "2026-01-14", "morning")]
        self.assertEqual(e.audio_timing, "estimated_by_characters")
        starts = [x["start_s"] for x in e.audio_sections]
        self.assertEqual([x["index"] for x in e.audio_sections], list(range(len(e.sections))))
        self.assertIsNone(idb.starts_problem(starts, len(e.sections), 120.0))
        want = speak.estimate_section_starts(speak.speech_parts(e), 120.0)
        self.assertEqual(starts, [round(v, 2) for v in want])

    def test_audio_whose_length_cannot_be_read_has_no_section_starts_and_is_counted(self):
        self.lay_audio()
        scan = self.scan()
        e = {x.key: x for x in scan.entries}[("morning", "2026-01-13", "morning")]
        self.assertTrue(e.audio_path)
        self.assertIsNone(e.audio_sections)
        self.assertIsNone(e.audio_timing)
        self.assertEqual(scan.untimed, 1)

    def test_no_audio_no_starts(self):
        self.lay_audio()
        e = self.entries()[("catchup", "2026-01-13", "afternoon")]
        self.assertIsNone(e.audio_path)
        self.assertEqual((e.audio_sections, e.audio_timing), (None, None))

    def render(self, *, sections_override=None, timing="snapped_to_pause", seconds=200.0, kind="catchup",
               slot="afternoon", day="2026-01-13", ogg=None):
        """Lay down a speak.py-shaped pair (a structurally valid ogg + a manifest agreeing with it)."""
        speak_dir = self.root / "renders"
        speak_dir.mkdir(exist_ok=True)
        entry = {e.key: e for e in self.scan().entries}[(kind, day, slot)]
        n = len(entry.sections)
        starts = [round(seconds * i / (n + 1), 2) for i in range(n)]
        data = ogg if ogg is not None else make_opus(seconds)
        ogg_name, man_name = idb.render_names(kind, slot, day)
        (speak_dir / ogg_name).write_bytes(data)
        meta = {"v": 1, "kind": kind, "slot": slot, "date": day, "bytes": len(data), "seconds": seconds,
                "text_sha256": idb.sections_digest(entry.sections), "section_timing": timing,
                "sections": sections_override if sections_override is not None
                else [{"index": i, "start_s": v} for i, v in enumerate(starts)]}
        (speak_dir / man_name).write_text(json.dumps(meta))
        return speak_dir, starts, n

    def timed(self, speak_dir):
        scan = idb.scan_vault(self.vault, self.audio, TODAY, speak_dir=speak_dir)
        return {e.key: e for e in scan.entries}[("catchup", "2026-01-13", "afternoon")]

    def test_a_renders_own_manifest_starts_and_label_are_served_as_they_are(self):
        self.lay_audio()
        speak_dir, starts, n = self.render()
        e = self.timed(speak_dir)
        self.assertEqual(e.audio_timing, "snapped_to_pause")
        self.assertEqual([x["start_s"] for x in e.audio_sections], starts)
        speak_dir, starts, n = self.render(timing="estimated_by_characters")
        self.assertEqual(self.timed(speak_dir).audio_timing, "estimated_by_characters")

    def test_a_manifest_with_unusable_starts_falls_back_to_an_estimate_from_the_ogg(self):
        self.lay_audio()
        n = len(self.entries()[("catchup", "2026-01-13", "afternoon")].sections)
        bad = {
            "backwards": [{"index": i, "start_s": float(n - i)} for i in range(n)],
            "wrong count": [{"index": 0, "start_s": 0.0}],
            "off the end": [{"index": i, "start_s": 0.0 if i == 0 else 999.0 + i} for i in range(n)],
            "wrong indexes": [{"index": i + 1, "start_s": float(i)} for i in range(n)],
            "not numbers": [{"index": i, "start_s": "soon"} for i in range(n)],
        }
        for name, override in bad.items():
            speak_dir, _, _ = self.render(sections_override=override)
            e = self.timed(speak_dir)
            self.assertEqual(e.audio_timing, "estimated_by_characters", name)
            self.assertIsNone(idb.starts_problem([x["start_s"] for x in e.audio_sections], n, 200.0), name)
        speak_dir, _, _ = self.render(timing="exact")           # a label this importer has never heard of
        self.assertEqual(self.timed(speak_dir).audio_timing, "estimated_by_characters")

    def test_a_render_with_a_bad_manifest_AND_an_unreadable_ogg_has_audio_but_no_starts(self):
        self.lay_audio()
        speak_dir, _, _ = self.render(sections_override=[], ogg=b"OggS" + b"\x00" * 3000)
        e = self.timed(speak_dir)
        self.assertTrue(e.audio_path)
        self.assertEqual((e.audio_sections, e.audio_timing), (None, None))

    def test_the_row_carries_both_columns_and_the_table_promises_hold(self):
        self.lay_audio()
        rc, out, err = self.run_main()
        self.assertEqual(rc, 0, err)
        self.assertEqual(table_problems(self.db, self.scan().entries), [])
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            rows = {r[0]: r[1:] for r in con.execute(
                "SELECT id, audio_path IS NOT NULL, audio_sections, audio_section_timing FROM debrief")}
        finally:
            con.close()
        morning = rows[20260114 * 10 + 1]
        self.assertEqual(morning[0], 1)
        self.assertEqual(morning[2], "estimated_by_characters")
        self.assertEqual([x["index"] for x in json.loads(morning[1])], list(range(3)))
        self.assertEqual(rows[20260113 * 10 + 1][1:], (None, None))     # audio whose length is unreadable
        self.assertEqual(rows[20260113 * 10 + 2][1:], (None, None))     # no audio at all
        self.assertIn("1", out)                                           # the unreadable one is counted aloud
        self.assertIn("without section times", out)

    def test_a_second_build_writes_the_same_rows(self):
        self.lay_audio()
        self.run_main(); first = dump(self.db)
        self.run_main(); self.assertEqual(first, dump(self.db))

    def test_PLANT_table_problems_notices_each_way_the_starts_can_be_wrong(self):
        self.lay_audio()
        self.run_main()
        entries = self.scan().entries
        self.assertEqual(table_problems(self.db, entries), [])
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA ignore_check_constraints = ON")
        con.execute("UPDATE debrief SET audio_sections = '[{\"index\":0,\"start_s\":0},{\"index\":1,\"start_s\":9},"
                    "{\"index\":2,\"start_s\":3}]' WHERE id = ?", (20260114 * 10 + 1,))                 # backwards
        con.execute("UPDATE debrief SET audio_section_timing = 'exact' WHERE id = ?", (20260114 * 10 + 1,))
        con.execute("UPDATE debrief SET audio_sections = '[{\"index\":0,\"start_s\":0}]', audio_section_timing = 'snapped_to_pause'"
                    " WHERE id = ?", (20260113 * 10 + 2,))                                                       # no audio
        con.commit(); con.close()
        found = " | ".join(table_problems(self.db, entries))
        for needle in ("honest label", "not one rising start", "no audio"):
            self.assertIn(needle, found)


class Plants(Laid):
    def test_table_problems_notices_a_corrupted_row(self):
        self.lay_out()
        self.run_main()
        entries = self.scan().entries
        self.assertEqual(table_problems(self.db, entries), [])
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA ignore_check_constraints = ON")      # plant what the CHECKs would refuse
        con.execute("UPDATE debrief SET chars = chars + 1 WHERE id = ?", (20260114 * 10 + 1,))
        con.execute("UPDATE debrief SET sections = '[{\"heading\":\"x\"}]' WHERE id = ?", (20260113 * 10 + 2,))
        con.execute("UPDATE debrief SET written_at_utc = '2026-01-01T00:00:00Z' WHERE id = ?",
                    (20260113 * 10 + 3,))
        con.execute("UPDATE debrief SET source_path = '/abs/path.md' WHERE id = ?", (20260113 * 10 + 1,))
        con.commit(); con.close()
        found = " | ".join(table_problems(self.db, entries))
        for needle in ("chars", "{heading, text, pillar, pillar_source}", "mtime", "vault-relative"):
            self.assertIn(needle, found)

    def test_scan_problems_notices_a_wrong_expectation(self):
        self.lay_out()
        wrong = scan_problems(self.scan(), expect_keys=set(), expect_skips={})
        self.assertTrue(wrong)
        self.assertTrue(scan_problems(self.scan(), expect_keys={("morning", "2026-01-14", "morning")},
                                      expect_skips={}))


if __name__ == "__main__":
    unittest.main(verbosity=1)
