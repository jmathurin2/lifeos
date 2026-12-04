"""Tests for speak.py -- every recent debrief gets a voice (W-48). TTS is STUBBED: no GPU, no network.

Synthetic text only: ALICE / BOB placeholders and an invented SENTINEL, in a throwaway vault in a temp
dir. The lane is a function that returns a generated sine-tone WAV; ffmpeg (a local binary) is used for
the real WAV -> Ogg step in one test and faked in the rest.

    python3 readmodel/test_speak.py

Each clause that guards a promise is shown able to fail (AGENTS.md rule 10): `dir_problems` is the
check on what is left on disk, `speak_problems` the check on what is sent to the engine, and the
`Plants` / `test_the_normaliser_check_can_fail` cases corrupt something and assert they notice.
"""
from __future__ import annotations

import fcntl
import io
import json
import math
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import wave
from array import array
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import import_debriefs as idb  # noqa: E402
import speak  # noqa: E402

TODAY = date(2026, 1, 14)
NOW = datetime(2026, 1, 14, 21, 0, 0, tzinfo=timezone.utc)
SENTINEL = "SENTINEL-NOT-A-REAL-DEBRIEF"
MTIME = datetime(2026, 1, 13, 9, 2, 3, tzinfo=timezone.utc).timestamp()
LANE = "http://127.0.0.1:8882"

MORNING = (
    "# Daily\n\n"
    "## ☀️ Weather\n**Clear** and cold for ALICE. See [the forecast](https://example.test/wx?q=1) "
    f"or https://example.test/raw. {SENTINEL}\n\n"
    "## 📅 Today's Calendar (all 4 calendars)\n- ALICE dentist\n- [ ] BOB soccer\n\n"
    "| who | what |\n|---|---|\n| ALICE | form |\n\n"
    "## 🔁 Follow-Up\nBOB owes ALICE a `form`. ✅\n"
)
CATCHUP = (
    "Hey ALICE, welcome home.\n\n"
    f"The one that needs you tonight: BOB asked about the form. {SENTINEL}\n\n"
    "Quick actions, one breath each. Reply to ALICE. Sign the form.\n\n"
    "Recap, one breath.\n"
)


def put(path: Path, text: str | bytes, mtime: float = MTIME) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    os.utime(path, (mtime, mtime))
    return path


def tone_wav(seconds: float, rate: int = 24000, amp: float = 0.3) -> bytes:
    """A mono 16-bit sine: audible (RMS well above the silence floor), so a render of it passes."""
    n = int(seconds * rate)
    samples = array("h", (int(amp * 32767 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(n)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def silent_wav(seconds: float, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def fake_convert(wav: Path, ogg: Path) -> None:
    ogg.write_bytes(b"OggS" + b"\x00" * 3000)


def speak_problems(script: str) -> list[str]:
    """What must not reach the engine: URLs, markup, emoji, bullets."""
    out = []
    if re.search(r"https?://|www\.", script):
        out.append("a URL")
    if re.search(r"[*_`#|]", script):
        out.append("markup characters")
    if any(unicodedata.category(c) in ("So", "Sk", "Cf") for c in script):
        out.append("an emoji or symbol")
    if re.search(r"^\s*[-+]\s", script, re.M):
        out.append("a bullet")
    return out


def dir_problems(d: Path) -> list[str]:
    """What must be true of a speak dir at rest: every ogg has a manifest that agrees with it, every
    manifest has its ogg, section starts increase inside the duration, nothing partial is left."""
    out: list[str] = []
    oggs = {p.stem for p in d.glob("*.ogg")}
    mans = {p.stem for p in d.glob("*.json")}
    if not oggs and not mans:
        out.append("walked nothing: no render in the directory")
    for stem in sorted(oggs - mans):
        out.append(f"{stem}: an ogg with no manifest")
    for stem in sorted(mans - oggs):
        out.append(f"{stem}: a manifest with no ogg")
    for stem in sorted(oggs & mans):
        meta = json.loads((d / f"{stem}.json").read_text())
        if meta.get("bytes") != (d / f"{stem}.ogg").stat().st_size:
            out.append(f"{stem}: manifest bytes disagree with the file")
        starts = [s["start_s"] for s in meta.get("sections", [])]
        if not starts or starts[0] != 0 or starts != sorted(starts) or starts[-1] >= meta.get("seconds", 0):
            out.append(f"{stem}: section starts are not an increasing series inside the duration")
    for p in d.iterdir():
        if p.name.endswith(".partial") or p.name.startswith(".speak-"):
            out.append(f"{p.name}: left behind")
    return out


class Lane:
    """A stand-in for the TTS lane: records what it was asked, never touches the network."""

    def __init__(self, seconds_per_char: float = 0.07, *, healthy=True, fail=None, wav=None):
        self.calls: list[str] = []
        self.healthy_calls = 0
        self.up = healthy
        self.fail = fail
        self.spc = seconds_per_char
        self.wav = wav

    def healthy(self, base, timeout=5.0):
        self.healthy_calls += 1
        return self.up

    def post(self, base, text, timeout=0):
        self.calls.append(text)
        if self.fail:
            raise self.fail
        return self.wav if self.wav is not None else tone_wav(max(8.0, len(text) * self.spc))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.daily = self.vault / "Daily"
        self.catch = self.vault / "Agents" / "Tiddles" / "memory" / "catchup-archive"
        self.hermes = self.root / "hermes_audio"
        self.out = self.root / "speak"
        for d in (self.daily, self.catch, self.hermes):
            d.mkdir(parents=True)
        self.logs: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, days=3):
        return idb.scan_vault(self.vault, self.hermes, TODAY, days=days, speak_dir=self.out)

    def entry(self, kind, slot, day):
        return next(e for e in self.scan(days=30).entries if e.key == (kind, day, slot))

    def sweep(self, lane: Lane, **kw):
        self.logs.clear()
        return speak.sweep(self.vault, self.hermes, self.out, TODAY, days=kw.pop("days", 3), base=LANE,
                           post=lane.post, healthy=lane.healthy, sleep=lambda s: None,
                           convert=kw.pop("convert", fake_convert), wait=kw.pop("wait", 0),
                           log=self.logs.append, now=lambda: NOW, **kw)

    def lay_out(self):
        put(self.daily / "2026-01-14.md", MORNING)                    # today
        put(self.daily / "2026-01-13.md", MORNING)
        put(self.daily / "2026-01-10.md", MORNING)                    # outside the 3-day window
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        put(self.catch / "2026-01-13-evening-script.txt", CATCHUP)
        put(self.hermes / "morning-report-2026-01-14.ogg", b"OggS-hermes-own")   # Hermes' own: used as is


# --------------------------------------------------------------------------- #
# speech normalisation
# --------------------------------------------------------------------------- #
class Normalising(unittest.TestCase):
    def test_markdown_emoji_urls_and_tables_do_not_reach_the_engine(self):
        sections, _ = idb.parse_morning(MORNING)
        e = idb.Entry("morning", "morning", "2026-01-13", "x", "Daily/x.md", sections, None)
        script = speak.build_script(speak.speech_parts(e))
        self.assertIn("ALICE", script)
        self.assertEqual(speak_problems(script), [])
        self.assertIn("the forecast", script, "a link keeps its words")
        self.assertIn("BOB soccer.", script, "a list item becomes a sentence")
        self.assertIn("Weather.", script, "a section is introduced by its (emoji-free) heading")

    def test_a_catchup_script_is_spoken_as_written(self):
        sections, _ = idb.parse_catchup(CATCHUP)
        e = idb.Entry("catchup", "afternoon", "2026-01-13", "x", "x.txt", sections, None)
        parts = speak.speech_parts(e)
        self.assertEqual(len(parts), len(sections))
        self.assertEqual(parts[1], sections[1]["text"], "plain spoken text is not rewritten")

    def test_estimated_section_starts(self):
        starts = speak.estimate_section_starts(["a" * 100, "b" * 300, "", "c" * 100], 50.0)
        self.assertEqual(starts, [0.0, 10.0, 40.0, 40.0])
        self.assertEqual(speak.estimate_section_starts(["x"], 0), [0.0])

    def test_the_normaliser_check_can_fail(self):
        for dirty in ("**bold**", "a [x](http://e.test)", "go to https://e.test", "party \U0001F389",
                      "# heading", "| a | b |", "use `code`", "- item"):
            self.assertTrue(speak_problems(dirty), dirty)


# --------------------------------------------------------------------------- #
# the lane address
# --------------------------------------------------------------------------- #
class LaneAddress(unittest.TestCase):
    def test_lan_and_loopback_are_allowed(self):
        for ok in ("http://192.0.2.41:8882", "http://127.0.0.1:8882/", "http://198.51.100.3"):
            self.assertEqual(speak.check_lane_url(ok), ok.rstrip("/"))

    def test_anything_else_is_refused(self):
        for bad in ("http://8.8.8.8:8882", "https://1.1.1.1", "ftp://192.0.2.41", "192.0.2.41", "http://"):
            with self.assertRaises(speak.SpeakError, msg=bad):
                speak.check_lane_url(bad)

    def test_a_redirect_is_not_followed(self):
        h = speak._NoRedirect()
        self.assertIsNone(h.redirect_request(None, None, 302, "Found", {}, "http://8.8.8.8/"))

    def test_main_refuses_a_public_lane_before_reading_anything(self):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            rc = speak.main(["--lane", "http://8.8.8.8:8882", "--vault", "/nonexistent"])
        self.assertEqual(rc, speak.EXIT_ARGS)


# --------------------------------------------------------------------------- #
# the sweep
# --------------------------------------------------------------------------- #
class Sweeping(Base):
    def test_voices_only_what_has_no_audio_inside_the_window(self):
        self.lay_out()
        lane = Lane()
        self.assertEqual(self.sweep(lane), speak.EXIT_OK, self.logs)
        names = sorted(p.name for p in self.out.glob("*.ogg"))
        # today's morning has Hermes' own ogg; 2026-01-10 is outside 3 days; the rest are voiced
        self.assertEqual(names, ["catchup-afternoon-2026-01-13.ogg", "catchup-evening-2026-01-13.ogg",
                                 "morning-morning-2026-01-13.ogg"])
        self.assertEqual(len(lane.calls), 3)
        self.assertEqual(dir_problems(self.out), [])
        # a second pass finds everything playable and asks the lane for nothing
        before = len(lane.calls)
        self.assertEqual(self.sweep(lane), speak.EXIT_OK)
        self.assertEqual(len(lane.calls), before)
        self.assertIn("0 to voice", " ".join(self.logs))

    def test_hermes_own_morning_ogg_is_preferred_and_never_re_rendered(self):
        self.lay_out()
        self.sweep(Lane())
        e = self.entry("morning", "morning", "2026-01-14")
        self.assertTrue(e.audio_path.startswith(str(self.hermes)))
        self.assertFalse((self.out / "morning-morning-2026-01-14.ogg").exists())

    def test_the_lane_gets_the_normalised_script_in_one_request_per_debrief(self):
        self.lay_out()
        lane = Lane()
        self.sweep(lane)
        morning = next(c for c in lane.calls if "Weather." in c)
        self.assertEqual(speak_problems(morning), [])
        self.assertEqual(sum(1 for c in lane.calls if "Recap, one breath." in c), 2)

    def test_a_tts_outage_touches_nothing_and_exits_nonzero(self):
        self.lay_out()
        lane = Lane(healthy=False)
        rc = self.sweep(lane)
        self.assertEqual(rc, speak.EXIT_TTS)
        self.assertEqual(lane.calls, [], "no request is sent to a lane that is not healthy")
        left = sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []
        self.assertEqual(left, [idb.STATUS_NAME], "an outage writes no audio and no manifest, only the status line")
        status = json.loads((self.out / idb.STATUS_NAME).read_text())
        self.assertEqual((status["ok"], status["pending"]), (False, 3))

    def test_a_dropped_connection_is_retried_then_fails_clean(self):
        self.lay_out()
        lane = Lane(fail=ConnectionResetError("reset"))
        self.assertEqual(self.sweep(lane), speak.EXIT_TTS)
        self.assertEqual(len(lane.calls), 3 * speak.ATTEMPTS, "each of 3 debriefs got its attempts")
        self.assertFalse(list(self.out.glob("*.ogg")) + list(self.out.glob("*.json")))
        self.assertFalse([p for p in self.out.iterdir() if p.name.startswith(".speak-")])

    def test_an_engine_error_is_not_retried_and_is_named_by_status_only(self):
        self.lay_out()
        lane = Lane(fail=speak.SpeakError("the lane answered HTTP 500"))
        self.assertEqual(self.sweep(lane), speak.EXIT_TTS)
        self.assertEqual(len(lane.calls), 3)
        self.assertIn("HTTP 500", " ".join(self.logs))

    def test_a_failed_render_never_replaces_a_good_one(self):
        self.lay_out()
        self.sweep(Lane())
        good = (self.out / "catchup-afternoon-2026-01-13.ogg").read_bytes()
        meta = (self.out / "catchup-afternoon-2026-01-13.json").read_bytes()
        put(self.catch / "2026-01-13-script.txt", CATCHUP + "\nA new closing line for ALICE.\n")  # now stale
        self.assertEqual(self.scan().unusable_renders["stale"], 1)
        self.assertEqual(self.sweep(Lane(fail=ConnectionResetError())), speak.EXIT_TTS)
        self.assertEqual((self.out / "catchup-afternoon-2026-01-13.ogg").read_bytes(), good)
        self.assertEqual((self.out / "catchup-afternoon-2026-01-13.json").read_bytes(), meta)

    def test_a_rewritten_script_is_voiced_again(self):
        self.lay_out()
        self.sweep(Lane())
        put(self.catch / "2026-01-13-script.txt", CATCHUP + "\nA new closing line for ALICE.\n")
        lane = Lane()
        self.assertEqual(self.sweep(lane), speak.EXIT_OK)
        self.assertEqual(len(lane.calls), 1)
        self.assertEqual(self.scan().unusable_renders["stale"], 0)
        self.assertTrue(self.entry("catchup", "afternoon", "2026-01-13").audio_path)

    def test_a_cut_short_or_silent_render_is_refused(self):
        self.lay_out()
        self.assertEqual(self.sweep(Lane(wav=tone_wav(1.0))), speak.EXIT_TTS)
        self.assertIn("cut short", " ".join(self.logs))
        self.assertEqual(self.sweep(Lane(wav=silent_wav(60.0))), speak.EXIT_TTS)
        self.assertIn("silence", " ".join(self.logs))
        self.assertEqual(self.sweep(Lane(wav=b"not a wav")), speak.EXIT_TTS)
        self.assertIn("not a WAV", " ".join(self.logs))
        self.assertFalse(list(self.out.glob("*.ogg")))

    def test_an_unreadable_vault_changes_nothing(self):
        lane = Lane()
        rc = speak.sweep(self.root / "nope", self.hermes, self.out, TODAY, days=3, base=LANE,
                         post=lane.post, healthy=lane.healthy, sleep=lambda s: None, wait=0,
                         log=self.logs.append)
        self.assertEqual(rc, speak.EXIT_VAULT)
        self.assertFalse(self.out.exists())

    def test_nothing_to_do_does_not_call_the_lane_at_all(self):
        put(self.hermes / "morning-report-2026-01-14.ogg", b"OggS-hermes-own")
        put(self.daily / "2026-01-14.md", MORNING)
        lane = Lane()
        self.assertEqual(self.sweep(lane), speak.EXIT_OK)
        self.assertEqual((lane.calls, lane.healthy_calls), ([], 0))

    def test_w83_hermes_catchup_audio_skips_duplicate_tts_render(self):
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        put(self.catch / "2026-01-13-evening-script.txt", CATCHUP)
        put(self.hermes / "catchup-2026-01-13.ogg", b"OggS-hermes-afternoon")
        put(self.hermes / "catchup-2026-01-13-evening.ogg", b"OggS-hermes-evening")
        lane = Lane()
        self.assertEqual(self.sweep(lane), speak.EXIT_OK)
        self.assertEqual((lane.calls, lane.healthy_calls), ([], 0))

    def test_no_debrief_text_is_ever_logged(self):
        self.lay_out()
        self.sweep(Lane())
        blob = "\n".join(self.logs)
        self.sweep(Lane(fail=speak.SpeakError("the lane answered HTTP 500")))
        blob += "\n".join(self.logs)
        shutil.rmtree(self.out)
        self.sweep(Lane(healthy=False))
        blob += "\n".join(self.logs)
        self.assertIn("voiced", blob)                 # the check read real log lines, not nothing
        for word in (SENTINEL, "ALICE", "BOB", "welcome home"):
            self.assertNotIn(word, blob)

    def test_the_vault_and_hermes_audio_are_never_written(self):
        self.lay_out()

        def snap():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size)
                    for d in (self.vault, self.hermes) for p in d.rglob("*") if p.is_file()}

        before = snap()
        self.sweep(Lane())
        self.assertTrue(before)
        self.assertEqual(before, snap())


class RealConversion(Base):
    def test_a_real_ogg_is_made_by_ffmpeg_and_counts_for_the_importer(self):
        self.assertTrue(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                        "ffmpeg/ffprobe are required to run this test: a missing tool fails, it does not skip")
        put(self.catch / "2026-01-13-script.txt", CATCHUP)
        self.assertEqual(self.sweep(Lane(), convert=speak.convert_to_ogg), speak.EXIT_OK, self.logs)
        ogg = self.out / "catchup-afternoon-2026-01-13.ogg"
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels:format=duration",
             "-of", "json", str(ogg)], capture_output=True, text=True, check=True)
        info = json.loads(probe.stdout)
        self.assertEqual(info["streams"][0]["codec_name"], "opus")
        self.assertEqual(info["streams"][0]["channels"], 1)
        meta = json.loads((self.out / "catchup-afternoon-2026-01-13.json").read_text())
        self.assertAlmostEqual(float(info["format"]["duration"]), meta["seconds"], delta=0.5)
        self.assertTrue(self.entry("catchup", "afternoon", "2026-01-13").audio_path)


# --------------------------------------------------------------------------- #
# W-52: snapping each section's estimated start to the nearest pause
# --------------------------------------------------------------------------- #
SILENCE_LOG = """
[silencedetect @ 0x55] silence_start: 4.2
[silencedetect @ 0x55] silence_end: 4.9 | silence_duration: 0.7
[silencedetect @ 0x55] silence_start: -0.001
[silencedetect @ 0x55] silence_end: 0.5 | silence_duration: 0.501
size=N/A time=00:00:30.00 bitrate=N/A speed= 250x
[silencedetect @ 0x55] silence_start: 20.0
[silencedetect @ 0x55] silence_end: 20.4 | silence_duration: 0.4
[silencedetect @ 0x55] silence_start: 29.5
"""


def rising_problems(starts, estimates, seconds) -> list[str]:
    """What must hold of snapped starts: from 0, never backwards, equal only where the estimates were equal,
    strictly inside the audio, and no start more than the window from its estimate."""
    out = []
    if not starts or starts[0] != 0:
        out.append("the first start is not 0")
    for i in range(1, len(starts)):
        if starts[i] < starts[i - 1]:
            out.append(f"start {i} goes backwards")
        if starts[i] == starts[i - 1] and estimates[i] != estimates[i - 1]:
            out.append(f"start {i} collapsed onto the one before")
        if abs(starts[i] - estimates[i]) > speak.SNAP_WINDOW_S + 0.01:
            out.append(f"start {i} moved more than the window")
    if starts and starts[-1] >= seconds:
        out.append("the last start is not inside the audio")
    return out


class Snapping(unittest.TestCase):
    def test_silencedetect_output_is_read_as_pairs_and_an_open_tail_is_dropped(self):
        got = speak.parse_silences(SILENCE_LOG)
        self.assertEqual(got, [(4.2, 4.9), (-0.001, 0.5), (20.0, 20.4)])        # the last start has no end: dropped
        self.assertEqual(speak.parse_silences(""), [])

    def test_a_start_moves_to_the_midpoint_of_the_nearest_pause_within_the_window(self):
        out, moved = speak.snap_section_starts([0.0, 10.0, 20.0], [(11.0, 12.0), (20.5, 21.5)], 40.0)
        self.assertEqual(out, [0.0, 11.5, 21.0])
        self.assertEqual(moved, 2)

    def test_the_nearest_wins_and_a_pause_beyond_the_window_is_ignored(self):
        out, _ = speak.snap_section_starts([0.0, 30.0], [(25.0, 25.5), (34.0, 34.5), (60.0, 61.0)], 90.0)
        self.assertEqual(out[1], 34.25)                                          # 4.25 s away beats 25.25 at 4.75 s
        out, moved = speak.snap_section_starts([0.0, 30.0], [(5.0, 6.0), (50.0, 51.0)], 90.0)
        self.assertEqual((out, moved), ([0.0, 30.0], 0))                         # both further than 12 s

    def test_the_first_start_never_moves_and_no_pauses_changes_nothing(self):
        est = [0.0, 8.0, 19.0, 33.0]
        self.assertEqual(speak.snap_section_starts(est, [(0.2, 1.4)], 50.0)[0][0], 0.0)
        self.assertEqual(speak.snap_section_starts(est, [], 50.0), (est, 0))

    def test_order_is_kept_even_when_the_nearest_pause_belongs_to_the_next_section(self):
        # one pause serves two estimates: only the first may take it, the second keeps its estimate
        out, moved = speak.snap_section_starts([0.0, 10.0, 12.0, 30.0], [(11.0, 11.4)], 50.0)
        self.assertEqual(rising_problems(out, [0.0, 10.0, 12.0, 30.0], 50.0), [])
        self.assertEqual(out.count(11.2), 1)
        self.assertEqual(moved, 1)

    def test_a_pause_past_the_next_estimate_is_not_a_candidate(self):
        out, _ = speak.snap_section_starts([0.0, 10.0, 14.0], [(15.0, 16.0)], 50.0)
        self.assertEqual(out[1], 10.0)                       # 15.5 is beyond the next section's own estimate
        self.assertEqual(out[2], 15.5)

    def test_sections_with_nothing_to_speak_stay_tied_to_the_one_before(self):
        out, _ = speak.snap_section_starts([0.0, 10.0, 10.0, 25.0], [(11.0, 12.0), (24.0, 25.0)], 40.0)
        self.assertEqual(out[1], out[2])
        self.assertEqual(rising_problems(out, [0.0, 10.0, 10.0, 25.0], 40.0), [])

    def test_whatever_the_pauses_the_order_holds(self):
        rnd = random.Random(11)
        walked = 0
        for _ in range(400):
            n = rnd.randint(2, 14)
            seconds = rnd.uniform(60, 600)
            est = sorted([0.0] + [round(rnd.uniform(1, seconds - 1), 2) for _ in range(n - 1)])
            if rnd.random() < 0.3 and n > 3:
                est[2] = est[1]                                                  # an empty section ties
                est.sort()
            pauses = [(a, a + rnd.uniform(0.35, 1.0)) for a in (rnd.uniform(0, seconds) for _ in range(rnd.randint(0, 60)))]
            out, _ = speak.snap_section_starts(est, pauses, seconds)
            self.assertEqual(rising_problems(out, est, seconds), [], (est, out))
            walked += 1
        self.assertEqual(walked, 400)

    def test_PLANT_rising_problems_notices_each_defect(self):
        est = [0.0, 10.0, 20.0]
        self.assertIn("backwards", " ".join(rising_problems([0.0, 15.0, 12.0], est, 40.0)))
        self.assertIn("collapsed", " ".join(rising_problems([0.0, 10.0, 10.0], est, 40.0)))
        self.assertIn("window", " ".join(rising_problems([0.0, 30.0, 40.5], est, 60.0)))
        self.assertIn("first start", " ".join(rising_problems([1.0, 10.0, 20.0], est, 40.0)))
        self.assertIn("inside", " ".join(rising_problems([0.0, 10.0, 20.0], est, 20.0)))

    def test_a_real_silencedetect_finds_the_pauses_in_a_real_ogg(self):
        self.assertTrue(shutil.which("ffmpeg"), "ffmpeg is required to run this test: a missing tool fails, it does not skip")
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            # 12 s of tone, 1 s of silence, 12 s of tone, 1 s of silence, 12 s of tone: pauses centred at 12.5 and 25.5
            rate = 24000
            tone = array("h", (int(0.3 * 32767 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(12 * rate)))
            quiet = array("h", [0] * rate)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
                w.writeframes((tone + quiet + tone + quiet + tone).tobytes())
            (d / "x.wav").write_bytes(buf.getvalue())
            speak.convert_to_ogg(d / "x.wav", d / "x.ogg")
            found = speak.detect_pauses(d / "x.ogg")
            mids = [round((a + b) / 2, 1) for a, b in found]
            self.assertEqual(len(mids), 2, found)
            self.assertAlmostEqual(mids[0], 12.5, delta=0.3)
            self.assertAlmostEqual(mids[1], 25.5, delta=0.3)
            out, label = speak.snap_ogg(d / "x.ogg", [0.0, 9.0, 28.0], 37.0)
            self.assertEqual(label, "snapped_to_pause")
            self.assertAlmostEqual(out[1], 12.5, delta=0.3)            # 3.5 s away: moved to the first pause
            self.assertAlmostEqual(out[2], 25.5, delta=0.3)            # 2.5 s away: moved to the second

    def test_a_failed_pause_scan_leaves_the_estimate_and_its_honest_label(self):
        def boom(ogg):
            raise speak.SpeakError("ffmpeg could not scan the render for pauses (exit 1)")
        out, label = speak.snap_ogg(Path("x.ogg"), [0.0, 10.0], 30.0, pauses=boom)
        self.assertEqual((out, label), ([0.0, 10.0], "estimated_by_characters"))
        out, label = speak.snap_ogg(Path("x.ogg"), [0.0, 10.0], 30.0, pauses=lambda o: [(90.0, 91.0)])
        self.assertEqual(label, "estimated_by_characters")               # nothing within the window: nothing moved, no claim


class SnappedRenders(Base):
    def test_a_new_render_is_snapped_and_labelled_when_a_start_moved(self):
        self.lay_out()
        lane = Lane()

        def pauses(ogg):
            return [(s + 1.0, s + 1.6) for s in range(0, 400, 7)]          # a pause every 7 s: something is always near

        self.logs.clear()
        rc = speak.sweep(self.vault, self.hermes, self.out, TODAY, days=3, base=LANE, post=lane.post, healthy=lane.healthy,
                         sleep=lambda s: None, convert=fake_convert, wait=0, log=self.logs.append, now=lambda: NOW)
        self.assertEqual(rc, speak.EXIT_OK, self.logs)
        meta = json.loads((self.out / "catchup-afternoon-2026-01-13.json").read_text())
        self.assertEqual(meta["section_timing"], "estimated_by_characters")   # fake ogg: ffmpeg cannot scan it, estimate stands
        self.assertEqual(dir_problems(self.out), [])
        e = self.entry("catchup", "afternoon", "2026-01-13")
        speak.render_entry(e, self.out, LANE, post=lane.post, healthy=lane.healthy, sleep=lambda s: None,
                           convert=fake_convert, wait=0, now=lambda: NOW, pauses=pauses)
        meta = json.loads((self.out / "catchup-afternoon-2026-01-13.json").read_text())
        self.assertEqual(meta["section_timing"], "snapped_to_pause")
        starts = [x["start_s"] for x in meta["sections"]]
        self.assertEqual(dir_problems(self.out), [])
        self.assertEqual(starts[0], 0)
        self.assertEqual(self.entry("catchup", "afternoon", "2026-01-13").audio_sections[1]["start_s"], starts[1])

    def test_a_render_is_not_failed_by_a_pause_scan_that_cannot_run(self):
        self.lay_out()

        def boom(ogg):
            raise speak.SpeakError("ffmpeg is not installed")
        e = self.entry("catchup", "afternoon", "2026-01-13")
        self.out.mkdir(exist_ok=True)
        lane = Lane()
        meta = speak.render_entry(e, self.out, LANE, post=lane.post, healthy=lane.healthy, sleep=lambda s: None,
                                  convert=fake_convert, wait=0, now=lambda: NOW, pauses=boom)
        self.assertEqual(meta["section_timing"], "estimated_by_characters")
        self.assertTrue((self.out / "catchup-afternoon-2026-01-13.ogg").is_file())


class Resnapping(Base):
    """`--resnap`: manifests already on disk, from their own ogg, with no lane and no rendering."""

    def laid(self):
        self.lay_out()
        self.assertEqual(self.sweep(Lane()), speak.EXIT_OK, self.logs)
        self.assertEqual(dir_problems(self.out), [])
        self.before = {p.name: p.read_bytes() for p in self.out.glob("*.ogg")}

    def pauses_every(self, step=5.0, off=2.0):
        return lambda ogg: [(t, t + 0.5) for t in [off + k * step for k in range(200)]]

    def test_every_estimated_manifest_is_snapped_and_nothing_else_changes(self):
        self.laid()
        manifests = {p.name: json.loads(p.read_text()) for p in self.out.glob("*.json")}
        self.assertTrue(all(m["section_timing"] == "estimated_by_characters" for m in manifests.values()))
        rc = speak.resnap(self.out, pauses=self.pauses_every(), log=self.logs.append)
        self.assertEqual(rc, speak.EXIT_OK, self.logs)
        for p in self.out.glob("*.json"):
            old, new = manifests[p.name], json.loads(p.read_text())
            self.assertEqual(new["section_timing"], "snapped_to_pause", p.name)
            for key in ("bytes", "text_sha256", "seconds", "kind", "slot", "date", "v", "spoken_chars"):
                self.assertEqual(new[key], old[key], f"{p.name}: {key} must not change")
            self.assertEqual(rising_problems([x["start_s"] for x in new["sections"]],
                                             [x["start_s"] for x in old["sections"]], new["seconds"]), [])
        for p in self.out.glob("*.ogg"):
            self.assertEqual(p.read_bytes(), self.before[p.name], "the ogg itself is never touched")
        self.assertEqual(dir_problems(self.out), [])

    def test_the_pair_stays_valid_for_the_importer_and_serves_the_new_starts(self):
        self.laid()
        speak.resnap(self.out, pauses=self.pauses_every(), log=self.logs.append)
        scan = self.scan()
        for e in scan.entries:
            if e.audio_path and e.audio_path.startswith(str(self.out)):
                self.assertEqual(e.audio_timing, "snapped_to_pause")
        self.assertEqual(scan.unusable_renders, {})
        self.assertGreaterEqual(scan.rendered, 3)

    def test_a_second_run_leaves_a_snapped_manifest_alone(self):
        self.laid()
        speak.resnap(self.out, pauses=self.pauses_every(), log=self.logs.append)
        snap1 = {p.name: p.read_bytes() for p in self.out.glob("*.json")}
        self.logs.clear()
        speak.resnap(self.out, pauses=self.pauses_every(7.0, 1.0), log=self.logs.append)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.glob("*.json")}, snap1)
        self.assertIn("already snapped_to_pause", " ".join(self.logs))

    def test_a_pair_that_no_longer_matches_is_skipped_not_snapped(self):
        self.laid()
        ogg = self.out / "catchup-afternoon-2026-01-13.ogg"
        ogg.write_bytes(ogg.read_bytes() + b"\x00")                      # the size no longer agrees with the manifest
        man = self.out / "morning-morning-2026-01-13.json"
        man.write_text("not json")
        (self.out / "catchup-evening-2026-01-13.ogg").unlink()          # a manifest with no ogg
        calls = []
        rc = speak.resnap(self.out, pauses=lambda o: calls.append(o) or [], log=self.logs.append)
        self.assertEqual(rc, speak.EXIT_OK)
        self.assertEqual(calls, [], "all three renders were damaged: none may be scanned")
        self.assertEqual(man.read_text(), "not json")
        self.assertEqual(sum("skipped" in l for l in self.logs), 3)

    def test_a_pause_scan_that_fails_is_reported_exits_6_and_changes_no_manifest(self):
        self.laid()
        before = {p.name: p.read_bytes() for p in self.out.glob("*.json")}

        def boom(ogg):
            raise speak.SpeakError("ffmpeg could not scan the render for pauses (exit 1)")
        rc = speak.resnap(self.out, pauses=boom, log=self.logs.append)
        self.assertEqual(rc, speak.EXIT_SNAP)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.glob("*.json")}, before)

    def test_no_text_reaches_the_log(self):
        self.laid()
        speak.resnap(self.out, pauses=self.pauses_every(), log=self.logs.append)
        joined = "\n".join(self.logs)
        for word in (SENTINEL, "ALICE", "BOB", "Quick actions"):
            self.assertNotIn(word, joined)

    def test_the_cli_needs_neither_the_lane_nor_the_vault(self):
        self.laid()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = speak.main(["--resnap", "--speak-dir", str(self.out), "--lane", "http://example.invalid:1",
                             "--vault", str(self.root / "no-vault")])
        self.assertEqual(rc, speak.EXIT_SNAP if "FAILED" in out.getvalue() else speak.EXIT_OK, err.getvalue())
        self.assertIn("resnap:", out.getvalue())

    def test_PLANT_a_resnap_that_rewrote_the_ogg_or_the_digest_would_be_caught(self):
        self.laid()
        man = self.out / "catchup-afternoon-2026-01-13.json"
        meta = json.loads(man.read_text())
        meta["text_sha256"] = "0" * 64                                    # what a careless re-snap might do
        man.write_text(json.dumps(meta))
        self.assertEqual(idb.rendered_audio(self.out, "catchup", "afternoon", "2026-01-13",
                                            self.entry("catchup", "afternoon", "2026-01-13").sections)[1], "stale")


# --------------------------------------------------------------------------- #
# the record survives the rebuild
# --------------------------------------------------------------------------- #
class Recording(Base):
    def build(self):
        db = self.root / "build.db"
        if db.exists():
            db.unlink()
        con = sqlite3.connect(db)
        con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        con.commit()
        con.close()
        with redirect_stdout(io.StringIO()):
            rc = idb.main(["--db", str(db), "--vault", str(self.vault), "--audio-dir", str(self.hermes),
                           "--speak-dir", str(self.out), "--today", TODAY.isoformat()])
        self.assertEqual(rc, 0)
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return dict(con.execute("SELECT kind || '/' || slot || '/' || debrief_date, audio_path FROM debrief"))
        finally:
            con.close()

    def test_audio_path_is_found_again_after_the_read_model_is_recreated(self):
        self.lay_out()
        self.assertIsNone(self.build()["catchup/afternoon/2026-01-13"])
        self.sweep(Lane())
        want = str(self.out / "catchup-afternoon-2026-01-13.ogg")
        for _ in range(2):                                  # two fresh builds from nothing
            rows = self.build()
            self.assertEqual(rows["catchup/afternoon/2026-01-13"], want)
            self.assertEqual(rows["morning/morning/2026-01-13"], str(self.out / "morning-morning-2026-01-13.ogg"))
            self.assertTrue(rows["morning/morning/2026-01-14"].startswith(str(self.hermes)))

    def test_a_damaged_or_stale_render_is_not_offered(self):
        self.lay_out()
        self.sweep(Lane())
        ogg = self.out / "catchup-afternoon-2026-01-13.ogg"
        man = self.out / "catchup-afternoon-2026-01-13.json"
        sections = self.entry("catchup", "afternoon", "2026-01-13").sections

        def got():
            return idb.rendered_audio(self.out, "catchup", "afternoon", "2026-01-13", sections)

        self.assertEqual(got(), (str(ogg), None))
        good = man.read_text()
        ogg.write_bytes(b"OggS" + b"\x00" * 10)                       # truncated file
        self.assertEqual(got(), (None, "damaged"))
        fake_convert(Path(), ogg)
        self.assertEqual(got(), (str(ogg), None))
        man.write_text("{not json")
        self.assertEqual(got(), (None, "damaged"))
        man.unlink()
        self.assertEqual(got(), (None, "damaged"), "an ogg with no manifest is not a record")
        man.write_text(good)
        ogg.unlink()
        self.assertEqual(got(), (None, "damaged"))
        fake_convert(Path(), ogg)
        meta = json.loads(good)
        meta["text_sha256"] = "0" * 64
        man.write_text(json.dumps(meta))
        self.assertEqual(got(), (None, "stale"))
        self.assertEqual(idb.rendered_audio(None, "catchup", "afternoon", "2026-01-13", sections), (None, None))
        self.assertEqual(idb.rendered_audio(self.root / "gone", "catchup", "afternoon", "2026-01-13", sections),
                         (None, None))


class Noting(Base):
    """Infra says WHY a debrief has no audio: the `debriefs` note carries counts and speak.py's own
    category words, never a word of a debrief."""

    def note(self):
        db = self.root / "note.db"
        if db.exists():
            db.unlink()
        # W-69: the note is the join of several features' sentences. `--hermes-status` is pinned here
        # instead of left to its default `readmodel/answers_sent.status`, a gitignored file that
        # exists only in the production tree: with the default, this same class passed in a fresh
        # worktree and failed in the build tree, because the real W-54 clause ("20 sent, 0 waiting,
        # 0 failing") was only present in one of them. Synthetic counts, so the sibling clause the
        # guard must survive is now always in the fixture.
        status_file = self.root / "answers_sent.status"
        status_file.write_text(json.dumps(
            {"v": 1, "at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "ok": True, "reason": None, "waiting": 0, "sent": 20, "failing": 0}))
        con = sqlite3.connect(db)
        con.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        con.commit()
        con.close()
        with redirect_stdout(io.StringIO()):
            idb.main(["--db", str(db), "--vault", str(self.vault), "--audio-dir", str(self.hermes),
                      "--speak-dir", str(self.out), "--hermes-status", str(status_file),
                      "--today", TODAY.isoformat()])
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return con.execute("SELECT status, note FROM connection WHERE name = 'debriefs'").fetchone()
        finally:
            con.close()

    def test_the_note_says_how_many_can_be_played_and_why_the_rest_cannot(self):
        self.lay_out()
        status, text = self.note()
        self.assertIn("Audio: 1 of 4 debriefs from the last 3 days can be played. 3 still waiting to be voiced "
                      "(no voicing run has been recorded).", text)
        self.sweep(Lane(healthy=False))
        self.assertIn("(the last voicing run failed: the TTS lane is not answering).", self.note()[1])
        self.assertEqual(self.note()[0], status, "an audio outage does not make the text feed partial or dead")
        self.sweep(Lane())
        text = self.note()[1]
        self.assertIn("Audio: 4 of 4 debriefs from the last 3 days can be played.", text)
        # W-69: the guard is on the audio clause, not on the whole note. The W-54 clause above
        # legitimately says "0 waiting", and a whole-string assertNotIn broke on it (rule 1: scope the
        # assertion to the expression that produced the value). `scan_vault(...).audio_note` is the
        # field `summarise()` appends, called exactly as `main()` does it -- days default, not the
        # class helper's days=3. The assertIn above keeps the join honest -- a planted clause that
        # disappears fails there -- and the next line stops the last two guards from walking an
        # empty string, which would pass vacuously (rule 10).
        audio = idb.scan_vault(self.vault, self.hermes, TODAY, speak_dir=self.out).audio_note
        self.assertTrue(audio.startswith(" Audio:"), "no audio clause at all: this guard walked nothing")
        self.assertIn(audio, text, "the note must still carry the importer's own audio clause")
        self.assertNotIn("waiting", audio, "all four are playable, so the audio clause may not speak of waiting")

    def test_the_note_never_carries_debrief_text_or_a_hostile_reason(self):
        self.lay_out()
        self.out.mkdir()
        (self.out / idb.STATUS_NAME).write_text(json.dumps(
            {"ok": False, "reason": f"{SENTINEL} <script>alert(1)</script> \x00 {'x' * 400}"}))
        text = self.note()[1]
        self.assertNotIn("<", text)
        self.assertNotIn("\x00", text)
        self.assertLess(len(text), 900)
        (self.out / idb.STATUS_NAME).write_text("{not json")
        self.assertIn("no voicing run has been recorded", self.note()[1])
        (self.out / idb.STATUS_NAME).write_text(json.dumps({"ok": "yes"}))
        self.assertIn("no voicing run has been recorded", self.note()[1])
        self.sweep(Lane())
        for word in ("ALICE", "BOB", "welcome home"):
            self.assertNotIn(word, self.note()[1])

    def test_no_sentence_when_no_speak_dir_is_in_play(self):
        self.lay_out()
        self.assertEqual(idb.scan_vault(self.vault, self.hermes, TODAY).audio_note, "")
        self.assertEqual(idb.audio_sentence(0, 0, None), "")


class Locking(Base):
    def test_a_second_run_while_one_is_rendering_leaves_it_alone(self):
        self.out.mkdir()
        held = open(self.out / ".speak.lock", "w")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = speak.main(["--speak-dir", str(self.out), "--vault", str(self.vault),
                                 "--audio-dir", str(self.hermes), "--lane", LANE, "--today", "2026-01-14"])
            self.assertEqual(rc, 0)
            self.assertIn("another render is running", out.getvalue())
        finally:
            held.close()

    def test_main_runs_end_to_end_with_the_lane_down(self):
        self.lay_out()
        real = speak.lane_healthy
        speak.lane_healthy = lambda base, timeout=5.0: False
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = speak.main(["--speak-dir", str(self.out), "--vault", str(self.vault),
                                 "--audio-dir", str(self.hermes), "--lane", LANE, "--today", "2026-01-14",
                                 "--wait", "0"])
        finally:
            speak.lane_healthy = real
        self.assertEqual(rc, speak.EXIT_TTS)
        self.assertEqual([p.name for p in self.out.glob("*.ogg")], [])


# --------------------------------------------------------------------------- #
# rule 10: show each check able to fail
# --------------------------------------------------------------------------- #
class Plants(Base):
    def rendered(self):
        self.lay_out()
        self.sweep(Lane())
        self.assertEqual(dir_problems(self.out), [])

    def test_dir_problems_notices_each_corruption(self):
        self.rendered()
        (self.out / "morning-morning-2026-01-13.json").unlink()
        (self.out / "catchup-evening-2026-01-13.ogg").unlink()
        (self.out / "x.json.partial").write_text("x")
        (self.out / ".speak-leftover").mkdir()
        meta = json.loads((self.out / "catchup-afternoon-2026-01-13.json").read_text())
        meta["bytes"] += 1
        (self.out / "catchup-afternoon-2026-01-13.json").write_text(json.dumps(meta))
        found = " | ".join(dir_problems(self.out))
        for needle in ("an ogg with no manifest", "a manifest with no ogg", "left behind", "disagree"):
            self.assertIn(needle, found)

    def test_dir_problems_refuses_an_empty_walk(self):
        self.out.mkdir()
        self.assertTrue(dir_problems(self.out))

    def test_section_starts_must_increase(self):
        self.rendered()
        p = self.out / "catchup-afternoon-2026-01-13.json"
        meta = json.loads(p.read_text())
        meta["sections"][1]["start_s"] = 9999
        p.write_text(json.dumps(meta))
        self.assertIn("section starts", " | ".join(dir_problems(self.out)))


if __name__ == "__main__":
    unittest.main(verbosity=1)
