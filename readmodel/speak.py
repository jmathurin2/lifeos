#!/usr/bin/env python3
"""Give every recent debrief a voice: render its text with the local long-form lane (W-48).

WHY THIS FILE EXISTS
====================
The catch-up is a spoken product, and Hermes deletes its audio the moment Telegram has it
(measured 2026-11-14: only the morning report's ogg stays on disk). The app has to be able to play
EVERY debrief, so this renders the ones that have no playable audio, into a gitignored folder, and
leaves the record of having done so BESIDE the audio (ADR 0001, docs/50-backlog.md W-48).

  for each debrief of the last 3 local days that has no playable audio
      (neither Hermes' own ogg nor a current render of ours):
    text  -> a speech-normalised script (no markdown, no emoji, no URLs)
          -> ONE request to the lane  (whole script in one request: no seams, one voice)
          -> a WAV  -> ffmpeg -> Opus in Ogg  -> readmodel/audio/<kind>-<slot>-<date>.ogg
          -> readmodel/audio/<kind>-<slot>-<date>.json   (the manifest, written LAST)

THE LANE (read from Hermes' own wrapper, `~/.hermes/bin/longform-tts`, and probed live 2026-11-15)
  POST http://192.0.2.41:8882/v1/audio/speech
       {"model": "tts-long", "input": "<the whole script>", "response_format": "wav"}   -> a WAV body
  GET  http://192.0.2.41:8882/health  -> a body containing "ok"
  The engine honours no voice or format choice (the one built-in voice; always WAV). The server
  ABORTS at CUDA teardown after every completed request and systemd brings it back in ~40-50 s,
  so this waits for /health before each render and retries a dropped connection.

THE RECORD
==========
`readmodel/lifeos.db` is recreated every 15 minutes, so a path stored only there would be lost at
the next build. The FILES are the record: `import_debriefs.py` looks for
`<kind>-<slot>-<date>.ogg` + `.json` on every build and counts a render only when the manifest agrees
with the file (byte size) and with the debrief's CURRENT text (`text_sha256`). The ogg is moved into
place first and the manifest last, so a crash leaves either nothing or a pair -- never a manifest
for a file that is not there. A render becomes visible at the next 15-minute build, not at once.

SECTION TIMES (W-48, W-52; what W-20 will need)
===============================================
The manifest carries `sections[].start_s`. They are ESTIMATES, proportional to the characters each
section contributes to the script over the measured total duration, and the manifest says so
(`section_timing: "estimated_by_characters"`). Exact times would take one request per section: the
lane's server restarts after every request (~45 s each) and a request per section would break the
single-voice, no-seams property that is the reason this lane was chosen. So: one request, a measured
total, an estimated split, and an honest label.

W-52 then SNAPS each estimated start (the first stays at 0) to the nearest pause: `ffmpeg silencedetect`
(-35 dB, at least 0.35 s) on the render, each start moved to the MIDPOINT of the closest silence within
+/-12 s, never out of order (each stays after the one before and before the next section's estimate) and
left alone when no silence is that close. The label becomes `snapped_to_pause` only when at least one
start moved. What this buys, measured on the five real renders (docs/50-backlog.md W-52): a start lands in
a silence instead of mid-word. What it does NOT buy: this lane does not mark a paragraph break with a
longer pause than a sentence break (the longest silences are not near the section estimates more often than
chance), so a snapped start is the nearest SENTENCE boundary, not provably the section's. The label says
"pause", never "exact". `--resnap` does the same to manifests already on disk, from their own ogg, without
rendering (the ogg and the manifest's size and text digest are untouched, so the pair stays valid).

THE RULES IT KEEPS
==================
  * The only network call goes to the LAN TTS host (a private or loopback address; anything else is
    refused, and redirects are not followed). It reads the vault, never writes it, and writes only
    inside `readmodel/audio/`.
  * A TTS OUTAGE LEAVES EVERYTHING UNTOUCHED and exits 3: the lane is checked before anything is
    written, a failed render leaves no partial file, and an existing good render is never replaced
    by a failed one.
  * NOTHING IS PRINTED THAT IS A DEBRIEF'S TEXT: only kinds, slots, dates, counts and seconds. An
    HTTP error body is not echoed either (an engine can quote its input).
  * `lifeos.db` is never opened; `build.sh` never calls this. It runs from its own timer.

Exit codes: 0 ok (including "nothing to do") · 2 bad arguments · 3 the lane is unreachable or a
render failed · 4 the vault could not be read · 5 a filesystem problem · 6 `--resnap` could not scan a render.
"""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import wave
from array import array
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import import_debriefs as idb  # noqa: E402

DEFAULT_LANE = "http://192.0.2.41:8882"
LANE_MODEL = "tts-long"
DEFAULT_SPEAK_DIR = HERE / "audio"
DEFAULT_DAYS = idb.AUDIO_WINDOW_DAYS   # "recent": today and the two local days before it
WAIT_SECONDS = 180                  # how long to wait for the lane's /health (it restarts after each render)
REQUEST_TIMEOUT = 1800              # a 9,000-character script takes ~1 minute on the GPU; this is "hung"
ATTEMPTS = 3
MAX_SPOKEN_CHARS = 40_000           # ~45 minutes of speech: more than this is not a debrief
MIN_CHARS_PER_SECOND = 30.0         # speech runs ~15 chars/s; audio far shorter than this was cut short
MAX_SILENT_FRACTION = 0.15          # Hermes' own cut-short test: >15% of 5 s windows silent
OGG_BITRATE = "48k"                 # Hermes' own setting for its debrief ogg: mono Opus

EXIT_OK, EXIT_ARGS, EXIT_TTS, EXIT_VAULT, EXIT_FS = 0, 2, 3, 4, 5
EXIT_SNAP = 6

SNAP_WINDOW_S = 12.0                # a start moves at most this far to reach a pause (W-52)
SNAP_MIN_SECTION_S = 1.0            # a snapped start stays at least this far after the one before
SILENCE_NOISE = "-35dB"             # ffmpeg silencedetect: below this is silence ...
SILENCE_MIN_S = 0.35                # ... when it lasts at least this long
SILENCE_SCAN_TIMEOUT = 600


class SpeakError(Exception):
    """A render that did not happen. `.reason` is a CATEGORY, never text from a debrief."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- #
# speech normalisation -- pure functions, tested on invented text
# --------------------------------------------------------------------------- #
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_WIKILINK = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]")
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_FENCE = re.compile(r"^\s*(```|~~~)")
_RULE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?")
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_QUOTE = re.compile(r"^\s*>+\s?")
_EMOJI_JOINERS = {0x200D, 0xFE0E, 0xFE0F, 0x20E3}


def strip_emoji(text: str) -> str:
    """Drop pictographs, symbols and variation selectors: a TTS engine reads them aloud or stumbles.

    Keeps letters, digits, punctuation and spacing; the other symbol categories go (`So`, `Sk`, and
    the private-use / unassigned / format ones), `Sm` and `Sc` stay so "5 > 3" and "$20" read.
    """
    out = []
    for ch in text:
        cp = ord(ch)
        if cp in _EMOJI_JOINERS:
            continue
        cat = unicodedata.category(ch)
        if cat in ("So", "Sk", "Cs", "Co", "Cn"):
            continue
        if cat == "Cf" and cp not in (0x00AD,):
            continue
        out.append(ch)
    return "".join(out)


def _strip_inline(line: str) -> str:
    line = _MD_LINK.sub(lambda m: m.group(1), line)
    line = _WIKILINK.sub(lambda m: m.group(1), line)
    line = _URL.sub("", line)
    line = _HTML_TAG.sub("", line)
    line = re.sub(r"`+([^`]*)`+", r"\1", line)
    line = re.sub(r"(\*\*|__)(.+?)\1", r"\2", line)
    line = re.sub(r"(?<![\w*])[*_]([^*_\n]+)[*_](?![\w*])", r"\1", line)
    line = re.sub(r"~~(.+?)~~", r"\1", line)
    line = line.replace("*", " ").replace("`", " ").replace("|", ", ").replace("\\", " ")
    return line


def _line_to_speech(raw: str) -> str:
    line = _QUOTE.sub("", raw)
    line = _HEADING.sub("", line)
    bullet = bool(_BULLET.match(line))
    line = _BULLET.sub("", line)
    line = strip_emoji(_strip_inline(line))
    line = re.sub(r"\s+", " ", line).strip(" ,;:-—–")
    if line and bullet and line[-1] not in ".!?…":
        line += "."                  # a list item is a sentence: the engine needs the stop to breathe
    return line


def normalise_markdown(text: str) -> str:
    """Markdown -> plain speech text. Paragraph breaks (blank lines) survive; nothing else does.

    No markup characters, no emoji, no URLs, no table scaffolding. Code fences contribute their
    contents as plain lines (a debrief has none worth skipping, and dropping text is the worse error).
    """
    paragraphs: list[str] = []
    cur: list[str] = []

    def flush() -> None:
        if cur:
            paragraphs.append(" ".join(cur))
            cur.clear()

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _FENCE.match(raw) or _RULE.match(raw) or _TABLE_SEP.match(raw):
            flush()
            continue
        if not raw.strip():
            flush()
            continue
        line = _line_to_speech(raw)
        if not line:
            continue
        if _BULLET.match(raw) or _HEADING.match(raw):
            flush()                  # bullets and sub-headings stand alone as short beats
            paragraphs.append(line)
            continue
        cur.append(line)
    flush()
    return "\n\n".join(p for p in paragraphs if p.strip())


def _heading_for_speech(heading: str) -> str:
    h = re.sub(r"\s+", " ", strip_emoji(heading)).strip(" .:-—–")
    return (h + ".") if h else ""


def speech_parts(entry) -> list[str]:
    """One spoken block per section, in order -- the unit the section-time estimate is made over.

    A catch-up script is plain spoken text written for TTS: its paragraphs are spoken as they are
    (the same normaliser removes only stray markup). A morning report is markdown with emoji: each
    section is introduced by its heading, then its text, normalised.
    """
    parts: list[str] = []
    for sec in entry.sections:
        body = normalise_markdown(str(sec["text"]))
        if entry.kind == "morning":
            head = _heading_for_speech(str(sec["heading"]))
            body = (head + "\n\n" + body).strip() if body else ""
        parts.append(body)
    return parts


def build_script(parts: list[str]) -> str:
    return "\n\n".join(p for p in parts if p.strip())


def estimate_section_starts(parts: list[str], seconds: float) -> list[float]:
    """Start second of each section, spread over the MEASURED duration by characters spoken.

    An estimate, labelled as one in the manifest. Sections with no spoken text start where the
    previous ended (they have no duration of their own).
    """
    total = sum(len(p) for p in parts if p.strip())
    if total <= 0 or seconds <= 0:
        return [0.0 for _ in parts]
    starts, spent = [], 0
    for p in parts:
        starts.append(round(seconds * spent / total, 2))
        if p.strip():
            spent += len(p)
    return starts


def parse_silences(stderr: str) -> list[tuple[float, float]]:
    """(start, end) of every silence in `ffmpeg -af silencedetect` output. A silence still open at the end
    of the file (a start with no end) is dropped: it is the tail, not a pause between sections."""
    out: list[tuple[float, float]] = []
    start = None
    for line in stderr.splitlines():
        m = re.search(r"silence_start:\s*(-?[\d.]+)", line)
        if m:
            start = float(m.group(1))
            continue
        m = re.search(r"silence_end:\s*(-?[\d.]+)", line)
        if m and start is not None:
            end = float(m.group(1))
            if end > start:
                out.append((start, end))
            start = None
    return out


def detect_pauses(ogg: Path, *, run=subprocess.run) -> list[tuple[float, float]]:
    """The silences in a render, as (start, end) seconds. Raises SpeakError when they cannot be measured."""
    exe = shutil.which("ffmpeg")
    if not exe:
        raise SpeakError("ffmpeg is not installed")
    try:
        proc = run([exe, "-nostats", "-hide_banner", "-i", str(ogg), "-af",
                    f"silencedetect=noise={SILENCE_NOISE}:d={SILENCE_MIN_S}", "-f", "null", "-"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   text=True, errors="replace", timeout=SILENCE_SCAN_TIMEOUT, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SpeakError(f"the pause scan did not finish ({type(exc).__name__})") from None
    if proc.returncode != 0:
        raise SpeakError(f"ffmpeg could not scan the render for pauses (exit {proc.returncode})")
    return parse_silences(proc.stderr or "")


def snap_section_starts(starts: list[float], pauses: list[tuple[float, float]], seconds: float,
                        window: float = SNAP_WINDOW_S) -> tuple[list[float], int]:
    """(starts, how many moved): each estimated start but the first moved to the midpoint of the nearest
    pause within `window` seconds, otherwise left as estimated.

    The order is kept by construction: a section's start must stay after the one before it (by at least
    SNAP_MIN_SECTION_S) and before the NEXT section's estimate, so the next one can always keep its own
    estimate and nothing can cross. A section with nothing to speak shares the previous start (its estimate
    already does), so equal starts stay equal.
    """
    mids = sorted((a + b) / 2 for a, b in pauses if b > a)
    out = list(starts)
    moved = 0
    for i in range(1, len(starts)):
        if starts[i] <= starts[i - 1]:
            out[i] = out[i - 1]
            continue
        upper = next((x for x in starts[i + 1:] if x > starts[i]), seconds)
        lower = out[i - 1] + SNAP_MIN_SECTION_S
        near = [c for c in mids if abs(c - starts[i]) <= window and lower < c < upper]
        if not near:
            continue
        best = round(min(near, key=lambda c: (abs(c - starts[i]), c)), 2)
        if abs(best - starts[i]) > 0.005:
            out[i] = best
            moved += 1
    return out, moved


def snap_ogg(ogg: Path, starts: list[float], seconds: float, *, pauses=detect_pauses) -> tuple[list[float], str]:
    """(starts, timing label) for a finished ogg: snapped when it could be and at least one start moved, else
    the estimate with its own label. A pause scan that fails is NOT a failed render: the estimate stands."""
    try:
        found = pauses(ogg)
    except SpeakError:
        return list(starts), "estimated_by_characters"
    snapped, moved = snap_section_starts(starts, found, seconds)
    return (snapped, "snapped_to_pause") if moved else (list(starts), "estimated_by_characters")


# --------------------------------------------------------------------------- #
# the lane
# --------------------------------------------------------------------------- #
def check_lane_url(lane: str) -> str:
    """The base URL, or SpeakError: the only host this module will talk to is on the LAN.

    A hostname is resolved and every address it gives must be private, loopback or link-local, so a
    DNS name cannot be a way out of the house.
    """
    parts = urlparse(lane)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SpeakError("the lane URL is not an http(s) URL")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80, proto=socket.IPPROTO_TCP)
    except OSError:
        raise SpeakError("the lane host did not resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not (ip.is_private or ip.is_loopback or ip.is_link_local):
            raise SpeakError("the lane host is not a LAN address: refusing to send a debrief off the network")
    return lane.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):        # a redirect could point off the LAN
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def lane_healthy(base: str, timeout: float = 5.0) -> bool:
    try:
        with _OPENER.open(base + "/health", timeout=timeout) as r:
            return b'"ok"' in r.read(4096)
    except Exception:                            # noqa: BLE001 -- any failure is "not healthy"
        return False


def wait_for_lane(base: str, seconds: float = WAIT_SECONDS, *, healthy=lane_healthy, sleep=time.sleep,
                  clock=time.monotonic) -> bool:
    deadline = clock() + seconds
    while True:
        if healthy(base):
            return True
        if clock() >= deadline:
            return False
        sleep(3)


def lane_post(base: str, text: str, timeout: float = REQUEST_TIMEOUT) -> bytes:
    """One request, one WAV. Raises SpeakError('http NNN') for an engine error: the body is not read."""
    payload = json.dumps({"model": LANE_MODEL, "input": text, "response_format": "wav"}).encode("utf-8")
    req = urllib.request.Request(base + "/v1/audio/speech", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as exc:
        raise SpeakError(f"the lane answered HTTP {exc.code}") from None


def render_wav(base: str, text: str, *, post=lane_post, healthy=lane_healthy, sleep=time.sleep,
               wait: float = WAIT_SECONDS, attempts: int = ATTEMPTS) -> bytes:
    """Wait for the lane, then request; if the connection drops (the server restarts after each
    render, and a request landing mid-restart is dropped, not answered), wait for the next process
    and try again. An engine error is not retried blindly."""
    last = "the lane did not answer"
    for _ in range(attempts):
        if not wait_for_lane(base, wait, healthy=healthy, sleep=sleep):
            last = "the lane never became healthy"
            continue
        try:
            data = post(base, text)
        except SpeakError:
            raise
        except Exception as exc:                 # noqa: BLE001 -- transport failure: category only
            last = f"the connection failed ({type(exc).__name__})"
            sleep(10)
            continue
        return data
    raise SpeakError(last)


# --------------------------------------------------------------------------- #
# audio handling
# --------------------------------------------------------------------------- #
def wav_stats(path: Path) -> tuple[float, float]:
    """(seconds, fraction of 5-second windows that are silent), from the WAV itself."""
    try:
        with wave.open(str(path), "rb") as w:
            rate, frames, width, chans = w.getframerate(), w.getnframes(), w.getsampwidth(), w.getnchannels()
            raw = w.readframes(frames)
    except (wave.Error, EOFError):
        raise SpeakError("the lane's answer was not a WAV") from None
    if rate <= 0 or frames <= 0:
        raise SpeakError("the lane's answer was an empty WAV")
    seconds = frames / rate
    if width != 2:
        return seconds, 0.0                      # only 16-bit is measured; duration still is
    samples = array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    step = max(1, chans)
    window = max(1, rate * 5) * step
    silent = total = 0
    for i in range(0, len(samples) - window + 1, window):
        chunk = samples[i:i + window:step * 8]   # a sparse sample is plenty for "is anything there"
        if not chunk:
            continue
        rms = (sum((v / 32768.0) ** 2 for v in chunk) / len(chunk)) ** 0.5
        total += 1
        silent += rms < 0.005
    return seconds, (silent / total if total else 0.0)


def convert_to_ogg(wav: Path, ogg: Path) -> None:
    """WAV -> mono Opus in Ogg, exactly as Hermes does for its own debrief audio."""
    exe = shutil.which("ffmpeg")
    if not exe:
        raise SpeakError("ffmpeg is not installed")
    proc = subprocess.run(
        [exe, "-y", "-loglevel", "error", "-i", str(wav), "-c:a", "libopus", "-b:a", OGG_BITRATE,
         "-ac", "1", "-f", "ogg", str(ogg)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if proc.returncode != 0 or not ogg.is_file() or ogg.stat().st_size == 0:
        raise SpeakError(f"ffmpeg could not make the ogg (exit {proc.returncode})")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def write_manifest(path: Path, meta: dict) -> None:
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(meta, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def render_entry(entry, speak_dir: Path, base: str, *, post=lane_post, healthy=lane_healthy,
                 sleep=time.sleep, convert=convert_to_ogg, wait: float = WAIT_SECONDS,
                 now=utc_now, pauses=detect_pauses) -> dict:
    """Render one debrief into `speak_dir`; return what the manifest says. Raises SpeakError.

    Nothing is left behind on failure: the temp files are removed, an existing render is untouched,
    and the manifest -- the thing that makes the ogg count -- is only written after the ogg is in place.
    """
    parts = speech_parts(entry)
    script = build_script(parts)
    if not script.strip():
        raise SpeakError("the debrief has no speakable text")
    if len(script) > MAX_SPOKEN_CHARS:
        raise SpeakError("the script is longer than the lane is asked to speak")
    ogg_name, man_name = idb.render_names(entry.kind, entry.slot, entry.debrief_date)
    wav_bytes = render_wav(base, script, post=post, healthy=healthy, sleep=sleep, wait=wait)

    with tempfile.TemporaryDirectory(prefix=".speak-", dir=speak_dir) as work:
        wav = Path(work) / "render.wav"
        wav.write_bytes(wav_bytes)
        seconds, silent = wav_stats(wav)
        if seconds < len(script) / MIN_CHARS_PER_SECOND:
            raise SpeakError("the render is far shorter than the script: it was cut short")
        if silent > MAX_SILENT_FRACTION:
            raise SpeakError("the render is mostly silence")
        partial = Path(work) / "render.ogg"
        convert(wav, partial)
        size = partial.stat().st_size
        if size < 1000:
            raise SpeakError("the ogg is too small to be speech")
        starts, timing = snap_ogg(partial, estimate_section_starts(parts, seconds), seconds, pauses=pauses)
        os.replace(partial, speak_dir / ogg_name)
    meta = {
        "v": 1, "kind": entry.kind, "slot": entry.slot, "date": entry.debrief_date,
        "text_sha256": idb.sections_digest(entry.sections),
        "bytes": size, "seconds": round(seconds, 2), "spoken_chars": len(script),
        "lane_model": LANE_MODEL, "rendered_at_utc": idb.iso(now()),
        "section_timing": timing,
        "sections": [{"index": i, "start_s": round(float(v), 2)} for i, v in enumerate(starts)],
    }
    write_manifest(speak_dir / man_name, meta)
    return meta


# --------------------------------------------------------------------------- #
# what needs voicing
# --------------------------------------------------------------------------- #
def pending(scan) -> list:
    """The debriefs of the window with no playable audio, newest first (the one you want now first)."""
    todo = [e for e in scan.entries if e.audio_path is None]
    todo.sort(key=lambda e: (e.debrief_date, idb.SLOT_CODE[e.slot]), reverse=True)
    return todo


def write_status(speak_dir: Path, ok: bool, reason: str | None, pending_n: int, now) -> None:
    """The last run's outcome, for the importer to put in the `debriefs` note (so Infra can say WHY a
    debrief has no audio). A category sentence and a count: never a word of a debrief. Best effort: a
    failure to write it must not turn a good run into a bad one. It is not a render, so an outage that
    "touches nothing" still touches this one small file."""
    try:
        speak_dir.mkdir(parents=True, exist_ok=True)
        path = speak_dir / idb.STATUS_NAME
        tmp = path.with_name(path.name + ".partial")
        tmp.write_text(json.dumps({"v": 1, "at_utc": idb.iso(now()), "ok": ok, "reason": reason,
                                   "pending": pending_n}) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def sweep(vault: Path, hermes_audio: Path | None, speak_dir: Path, today: date, *, days: int,
          base: str, post=lane_post, healthy=lane_healthy, sleep=time.sleep, convert=convert_to_ogg,
          wait: float = WAIT_SECONDS, log=print, now=utc_now) -> int:
    """One pass. Returns an exit code. Prints counts and keys, never text."""
    scan = idb.scan_vault(vault, hermes_audio, today, days=days, speak_dir=speak_dir)
    if not scan.vault_ok:
        log("the vault directory could not be read: nothing to voice (and nothing changed)")
        return EXIT_VAULT
    todo = pending(scan)
    have = len(scan.entries) - len(todo)
    log(f"speak: {len(scan.entries)} debrief(s) in the last {days} day(s); {have} already playable; "
        f"{len(todo)} to voice")
    if scan.unusable_renders:
        log("speak: renders that no longer match their debrief will be replaced: "
            + ", ".join(f"{k}={n}" for k, n in sorted(scan.unusable_renders.items())))
    if not todo:
        write_status(speak_dir, True, None, 0, now)
        return EXIT_OK
    # The lane is checked BEFORE anything is written: an outage touches no audio (only the status line).
    if not wait_for_lane(base, wait, healthy=healthy, sleep=sleep):
        log("speak: the TTS lane is not answering; nothing was written")
        write_status(speak_dir, False, "the TTS lane is not answering", len(todo), now)
        return EXIT_TTS
    speak_dir.mkdir(parents=True, exist_ok=True)
    failed, reasons = 0, []
    for e in todo:
        key = f"{e.kind}/{e.slot}/{e.debrief_date}"
        try:
            meta = render_entry(e, speak_dir, base, post=post, healthy=healthy, sleep=sleep,
                                convert=convert, wait=wait, now=now)
        except SpeakError as exc:
            failed += 1
            reasons.append(exc.reason)
            log(f"speak: {key} FAILED: {exc.reason}")
            continue
        except OSError as exc:
            failed += 1
            reasons.append(f"filesystem problem ({type(exc).__name__})")
            log(f"speak: {key} FAILED: filesystem problem ({type(exc).__name__})")
            continue
        log(f"speak: {key} voiced: {meta['spoken_chars']} chars -> {meta['seconds']} s, {meta['bytes']} bytes")
    if failed:
        log(f"speak: {failed} of {len(todo)} could not be voiced")
        write_status(speak_dir, False, reasons[0], failed, now)
        return EXIT_TTS
    write_status(speak_dir, True, None, 0, now)
    return EXIT_OK


def resnap(speak_dir: Path, *, pauses=detect_pauses, log=print) -> int:
    """Snap every manifest still labelled `estimated_by_characters` to the pauses in its own ogg, without
    rendering and without the lane. Only the manifest changes (its `sections` and `section_timing`): the ogg is
    not touched, and `bytes` and `text_sha256` stay as they were, so the pair is as valid as before (the importer
    checks exactly those two). Prints keys, counts and seconds, never text. Returns an exit code."""
    done = skipped = failed = 0
    shifts: list[float] = []
    for man in sorted(speak_dir.glob("*.json")):
        if man.name.startswith("."):
            continue
        key = man.stem
        ogg = man.with_suffix(".ogg")
        try:
            meta = json.loads(man.read_text(encoding="utf-8"))
            raw = meta["sections"]
            starts = [float(x["start_s"]) for x in raw]
            seconds = float(meta["seconds"])
            ok = (isinstance(meta, dict) and meta.get("v") == 1 and ogg.is_file()
                  and ogg.stat().st_size == meta.get("bytes")
                  and idb.starts_problem(starts, len(starts), seconds) is None)
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        if not ok:
            skipped += 1
            log(f"resnap: {key} skipped (not a whole, current manifest + ogg pair)")
            continue
        if meta.get("section_timing") != "estimated_by_characters":
            skipped += 1
            log(f"resnap: {key} skipped (already {meta.get('section_timing')})")
            continue
        try:
            found = pauses(ogg)
        except SpeakError as exc:
            failed += 1
            log(f"resnap: {key} FAILED: {exc.reason}")
            continue
        snapped, moved = snap_section_starts(starts, found, seconds)
        delta = [abs(a - b) for a, b in zip(snapped, starts) if abs(a - b) > 0.005]
        if not moved:
            skipped += 1
            log(f"resnap: {key}: no pause within {SNAP_WINDOW_S:.0f} s of any start; left as estimated")
            continue
        meta["sections"] = [{"index": i, "start_s": round(float(v), 2)} for i, v in enumerate(snapped)]
        meta["section_timing"] = "snapped_to_pause"
        write_manifest(man, meta)
        done += 1
        shifts += delta
        log(f"resnap: {key}: {moved} of {len(starts) - 1} starts moved, median {sorted(delta)[len(delta) // 2]:.2f} s, "
            f"max {max(delta):.2f} s ({len(found)} pauses)")
    log(f"resnap: {done} manifest(s) snapped, {skipped} left as they were, {failed} failed")
    return EXIT_SNAP if failed else EXIT_OK


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--vault", default=os.environ.get("LIFEOS_VAULT", idb.DEFAULT_VAULT), metavar="PATH")
    p.add_argument("--audio-dir", default=os.environ.get("LIFEOS_DEBRIEF_AUDIO", idb.DEFAULT_AUDIO_DIR),
                   metavar="PATH", help="Hermes' own audio cache (read-only): a morning ogg there is used as is")
    p.add_argument("--speak-dir", default=os.environ.get("LIFEOS_SPEAK_DIR", str(DEFAULT_SPEAK_DIR)),
                   metavar="PATH", help="where renders go (gitignored)")
    p.add_argument("--lane", default=os.environ.get("LIFEOS_TTS_LANE", DEFAULT_LANE), metavar="URL")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p.add_argument("--today", default=None, metavar="YYYY-MM-DD", help="pin the local day (tests)")
    p.add_argument("--wait", type=int, default=WAIT_SECONDS, metavar="SECONDS",
                   help="how long to wait for the lane's /health")
    p.add_argument("--resnap", action="store_true",
                   help="W-52: snap the section times of the manifests already in --speak-dir to the pauses in "
                        "their own ogg, without rendering (no lane, no vault); run once after upgrading")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.days < 1:
        print("--days must be >= 1", file=sys.stderr)
        return EXIT_ARGS
    try:
        today = date.fromisoformat(args.today) if args.today else idb.local_today(utc_now())
    except ValueError:
        print("--today must be YYYY-MM-DD", file=sys.stderr)
        return EXIT_ARGS
    try:
        base = None if args.resnap else check_lane_url(args.lane)     # a re-snap never talks to the lane
    except SpeakError as exc:
        print(f"speak: {exc.reason}", file=sys.stderr)
        return EXIT_ARGS
    speak_dir = Path(os.path.expanduser(args.speak_dir)).resolve()
    hermes = Path(os.path.expanduser(args.audio_dir)) if args.audio_dir else None
    vault = Path(os.path.expanduser(args.vault))
    try:
        speak_dir.mkdir(parents=True, exist_ok=True)
        lock = open(speak_dir / ".speak.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            print("speak: another render is running; leaving it to finish")
            return EXIT_OK
    except OSError as exc:
        print(f"speak: cannot use {speak_dir.name}/ ({type(exc).__name__})", file=sys.stderr)
        return EXIT_FS
    try:
        if args.resnap:
            return resnap(speak_dir)
        return sweep(vault, hermes, speak_dir, today, days=args.days, base=base, wait=args.wait)
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
