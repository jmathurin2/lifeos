#!/usr/bin/env python3
"""Hermes' finished debriefs, copied from the vault into the read model (W-45, ADR 0001).

WHY THIS FILE EXISTS
====================
The owner's favourite thing Hermes makes is the debrief: the 03:00 morning report and the
14:45 "Catch Me Up". Both already land as files in the Obsidian vault. lifeos replaces Hermes
by taking over its SURFACES first (docs/decisions/0001), so the first job is to hold those
finished files where the API can serve them. Hermes keeps composing; this reads.

  morning   <vault>/Daily/YYYY-MM-DD.md                         -> kind 'morning', slot 'morning'
            `## ` sections (the emoji-prefixed headings); text before the first one, if any, is a
            leading section called "Morning report"; the day's `# ` title and any YAML
            front-matter are dropped.
  catch-up  <vault>/Agents/Tiddles/memory/catchup-archive/
                YYYY-MM-DD-script.txt          -> kind 'catchup', slot 'afternoon'  (the 14:45 job)
                YYYY-MM-DD-evening-script.txt  -> kind 'catchup', slot 'evening'    (W-47, not yet)
            plain spoken text; every blank-line-separated paragraph is a section, and its heading
            is derived from the paragraph's lead phrase ("Quick actions, one breath each." ->
            "Quick actions"; "Job search: ..." -> "Job search"). A paragraph with no usable lead
            phrase gets its first six words and an ellipsis, so a heading is never invented.
  audio     Hermes' audio cache (<audio-dir>/) is checked first when a non-empty .ogg exists:
                morning/morning   -> morning-report-YYYY-MM-DD.ogg
                catchup/afternoon -> catchup-YYYY-MM-DD.ogg, catchup-YYYY-MM-DD-breeze.ogg
                catchup/evening   -> catchup-YYYY-MM-DD-evening.ogg, catchup-evening-YYYY-MM-DD.ogg
            (W-83: Hermes now retains catch-up OGGs on disk; picking them up directly avoids a
            ~17 min wait and duplicate GPU TTS rendering, with distinct afternoon/evening stems so
            slots can never cross-wire.)
            Otherwise (W-48) the file `speak.py` rendered: <speak-dir>/<kind>-<slot>-<date>.ogg
            beside its `.json` manifest. THE FILES ARE THE RECORD, not this table: the read model is
            recreated every 15 minutes, so the render is found again by name each time. It counts only
            when the manifest agrees with the file (same byte size) AND with the debrief's CURRENT
            text (same digest) -- a catch-up Hermes rewrote after it was voiced is never played over
            its old words.
  sections  (W-52) `audio_sections` / `audio_section_timing`: where each section starts in that audio.
            A render's own manifest says (`estimated_by_characters`, or `snapped_to_pause` once
            `speak.py` has moved each start to the nearest silence). Hermes' own morning ogg has no
            manifest, so its length is read from the Ogg itself (the last page's granule position;
            pure Python, no dependency) and the starts are estimated by characters, labelled so.
            Both are estimates, and say so; a file whose length cannot be read gets NULL, never a guess.

THE RULES IT KEEPS
==================
  * READ-ONLY. Nothing under the vault or ~/.hermes is opened for writing, and the only file
    written is the read model being built (`--db`, a `build.sh` scratch file).
  * LAST 30 DAYS of local days, today included (`--days`). Older files are counted, not read.
  * `debrief_date` is the LOCAL day in the file's own name. `written_at_utc` is the file's mtime.
    They are different quantities and neither is derived from the other (AGENTS rule 2).
  * IDEMPOTENT, STABLE IDS. The key is (kind, date, slot); `id` is a function of it, so a second
    run over the same files writes the same rows and an id never moves. A row whose file has gone
    (or left the window) is deleted, so the table is always exactly the files in the window.
  * NOTHING IS SKIPPED IN SILENCE. A file that cannot be used is COUNTED by reason: `no_sections`
    (nothing to show), `future_dated` (its day has not happened), `bad_date` (the name looks like
    a date and is not one), `unrecognised_name` (a sync-conflict copy, a stray note), `undecodable`,
    `too_large`, `unreadable`. The counts land in the `debriefs` connection's note, which Infra
    shows. Any skip but an unrecognised name makes the feed `partial`.
  * A FAILURE IS NOT A FAILED BUILD. A missing vault, or a crash here, marks the `debriefs`
    connection `dead` (and writes a failed `ingest_run`) and the build carries on; the API then
    says debriefs are missing, never that there were none.

PRIVACY
=======
This module prints counts, dates and exception CLASS names. It never prints a heading or any
text from a debrief, and the tests use invented ALICE/BOB placeholders only.

Exit codes: 0 ok (including a build with skipped files or no vault) · 2 bad arguments ·
5 database problem · 6 unexpected failure (the connection has been marked dead).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import reasks
import pillars as pillar_mod

HERE = Path(__file__).resolve().parent

DEFAULT_VAULT = ("/srv/data/AppData/syncthing/media/data/syncthing/"
                 "Obsidian/Personal_Vault")
DEFAULT_AUDIO_DIR = "~/.hermes/profiles/personal/audio_cache"
DEFAULT_SPEAK_DIR = str(HERE / "audio")          # gitignored; speak.py (W-48) writes it
DEFAULT_ASKS_DIR = str(HERE / "asks")            # gitignored; asks.py (W-53) writes it
DEFAULT_HERMES_STATUS = str(HERE / "answers_sent.status")   # gitignored; answers_to_hermes.py (W-54) writes it
DEFAULT_ANSWERS_DB = str(HERE / "answers.db")    # gitignored; the API writes it (W-53). Opened READ-ONLY here (W-55)
CATCHUP_DIR = "Agents/Tiddles/memory/catchup-archive"
DAILY_DIR = "Daily"

CONNECTION = "debriefs"           # connection.name, and the source of this importer's ingest_run
COLLECTOR_VER = "import_debriefs.py/1"
LOCAL_TZ = ZoneInfo("America/Chicago")   # the day a debrief is FOR (same as brief.brief_date)
WINDOW_DAYS = 30
MAX_BYTES = 2_000_000             # a debrief is ~10 KB; anything this large is not one

SLOT_CODE = {"morning": 1, "afternoon": 2, "evening": 3}   # mirrored in schema.sql's id CHECK
MORNING_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
CATCHUP_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})(-evening)?-script\.txt$")

# Skip reasons. Everything but `unrecognised_name` makes the feed `partial`: we SAW a file that
# should have been a debrief and could not use it. A sync-conflict copy is noise, not a hole.
R_NO_SECTIONS, R_FUTURE, R_BAD_DATE = "no_sections", "future_dated", "bad_date"
R_NAME, R_UNDECODABLE, R_TOO_LARGE, R_UNREADABLE = (
    "unrecognised_name", "undecodable", "too_large", "unreadable")
REASON_WORDS = {
    R_NO_SECTIONS: "had no sections", R_FUTURE: "were dated in the future",
    R_BAD_DATE: "had an impossible date in the name", R_NAME: "had a name this importer does not recognise",
    R_UNDECODABLE: "were not readable text", R_TOO_LARGE: "were too large to be a debrief",
    R_UNREADABLE: "could not be opened",
}

EXIT_OK, EXIT_ARGS, EXIT_DB, EXIT_FAILED = 0, 2, 5, 6


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_today(now: datetime) -> date:
    return now.astimezone(LOCAL_TZ).date()


def debrief_id(debrief_date: str, slot: str) -> int:
    """YYYYMMDD * 10 + slot code. The schema's `debrief_id_ck` repeats this arithmetic."""
    return int(debrief_date.replace("-", "")) * 10 + SLOT_CODE[slot]


# --------------------------------------------------------------------------- #
# parsing — pure functions, tested on invented text
# --------------------------------------------------------------------------- #
def _normalise(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return text[1:] if text.startswith("﻿") else text


def _strip_frontmatter(text: str) -> str:
    """Drop a leading `---` ... `---` block. An unclosed one is text, not front-matter."""
    m = re.match(r"^---[ \t]*\n.*?\n---[ \t]*(?:\n|$)", text, re.S)
    return text[m.end():] if m else text


def _squeeze(body: str) -> str:
    """Trim, and collapse runs of blank lines to one — the text keeps its line structure."""
    return re.sub(r"\n{3,}", "\n\n", body.strip("\n ")).strip()


def clean_heading(raw: str) -> str:
    """'📅 Today's Calendar (all 4 calendars)' -> "Today's Calendar".

    Drops the emoji / punctuation prefix and any trailing parenthetical (they carry counts and
    caveats that read as plumbing on a heading); everything else is the file's own wording.
    """
    s = re.sub(r"^[^\w'\"]+", "", raw.strip())
    while True:
        t = re.sub(r"\s*\([^()]*\)\s*$", "", s)
        if t == s:
            break
        s = t
    return re.sub(r"\s+", " ", s).strip(" -—:")[:80]


RULES_ONLY = re.compile(r"(?:\s*(?:-{3,}|\*{3,}|_{3,})\s*)+")


def parse_morning(text: str) -> tuple[list[dict], int]:
    """A morning report -> ([{"heading", "text"}], number of empty sections dropped).

    `## ` starts a section; `### ` and deeper stay inside it; headings inside a code fence are
    text. The day's `# ` title and any front-matter are not content.
    """
    text = _strip_frontmatter(_normalise(text))
    sections: list[dict] = []
    dropped = 0
    head: str | None = None
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        nonlocal dropped
        body = _squeeze("\n".join(buf))
        if body and RULES_ONLY.fullmatch(body):
            body = ""                     # a lone `---` is a divider, not text
        if body:
            sections.append({"heading": head or "Morning report", "text": body})
        elif head is not None:
            dropped += 1                  # a heading with nothing under it
        buf.clear()

    for line in text.split("\n"):
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
        if not in_fence:
            if line.startswith("## "):
                flush()
                head = clean_heading(line[3:]) or "Untitled"
                continue
            if line.startswith("# "):
                continue
        buf.append(line)
    flush()
    return sections, dropped


GREETING = re.compile(r"^(hey|hi|hello|good (morning|afternoon|evening))\b", re.I)
_LEAD = re.compile(r"^(.{3,90}?)(:|…|\.\.\.|[.!?])(?=\s|$)", re.S)
_PREFIX = re.compile(r"^(?:now|next|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|"
                     r"tenth|last|lastly|finally|then|and|so|okay|ok|alright)\b[,:]?\s+", re.I)
_PACE_TAIL = re.compile(r",\s*(?:one|two|three|four|five|six|a few|each|short|quick|brief|very short)\b.*$",
                        re.I)
ABBREVIATIONS = frozenset({"mr", "mrs", "ms", "dr", "st", "vs", "etc", "e.g", "i.e"})
MAX_LEAD_WORDS = 7
EXCERPT_WORDS = 6


def _tidy_lead(lead: str) -> str:
    """'Now the shift' -> 'The shift'; 'Quick actions, one breath each' -> 'Quick actions'."""
    s = lead.strip(" \t\"'“”‘’—-–,;")
    stripped = _PREFIX.sub("", s, count=1)
    s = stripped if stripped.strip() else s
    s = _PACE_TAIL.sub("", s).strip(" ,;")
    return (s[0].upper() + s[1:]) if len(s) >= 2 else ""


def derive_heading(paragraph: str, index: int) -> tuple[str, str]:
    """(heading, basis) for one catch-up paragraph. basis: 'opening' | 'lead' | 'excerpt'.

    The lead phrase is the paragraph's first clause when it is short (<= 7 words) and ends in a
    colon, a full stop or an ellipsis. A greeting first paragraph is "Welcome". Anything else is
    an EXCERPT — the first six words — because an invented heading would be a claim about text
    we did not write.
    """
    par = paragraph.strip()
    m = _LEAD.match(par)
    if m:
        lead = m.group(1).strip()
        words = lead.split()
        if index == 0 and GREETING.match(lead) and len(words) <= 8:
            return "Welcome", "opening"
        if (words and len(words) <= MAX_LEAD_WORDS and len(lead) <= 60
                and words[0].lower().rstrip(".") not in ABBREVIATIONS):
            tidy = _tidy_lead(lead)
            if tidy:
                return tidy, "lead"
    words = par.split()
    head = " ".join(words[:EXCERPT_WORDS]).rstrip(" ,;:-—.!?…")
    if len(words) > EXCERPT_WORDS:
        head += "…"
    return head or "Untitled", "excerpt"


def parse_catchup(text: str) -> tuple[list[dict], Counter]:
    """A catch-up script -> ([{"heading", "text"}], Counter of heading bases)."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", _normalise(text)) if p.strip()]
    sections: list[dict] = []
    basis: Counter = Counter()
    for index, par in enumerate(paragraphs):
        heading, how = derive_heading(par, index)
        sections.append({"heading": heading, "text": par})
        basis[how] += 1
    return sections, basis



# --------------------------------------------------------------------------- #
# rendered audio (W-48): where speak.py leaves it, and when it still counts
# --------------------------------------------------------------------------- #
def sections_digest(sections: list) -> str:
    """sha256 of a debrief's section texts -- what a render was made FROM.

    `speak.py` writes it into the manifest; the importer recomputes it from the vault's current
    text. They agree only while the words are the ones that were voiced.
    """
    h = hashlib.sha256()
    for sec in sections:
        h.update(str(sec["text"]).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


AUDIO_WINDOW_DAYS = 3             # how far back `speak.py` voices, and what the note counts
STATUS_NAME = "speak.status"      # speak.py's last-run line, beside the renders


def read_speak_status(speak_dir: Path | None) -> dict | None:
    """speak.py's last-run outcome ({"ok", "reason", "pending", "at_utc"}) or None. Never raises. The
    reason is one of speak.py's own category sentences; it is cut to a safe alphabet before it can
    reach a note."""
    if speak_dir is None:
        return None
    try:
        raw = json.loads((speak_dir / STATUS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    reason = raw.get("reason")
    reason = re.sub(r"[^\w .,'()/-]", "", reason)[:120].strip() if isinstance(reason, str) else None
    return {"ok": raw["ok"], "reason": reason or None}


def audio_sentence(recent: int, playable: int, status: dict | None) -> str:
    """One sentence for the `debriefs` note, so Infra says WHY a debrief cannot be played yet. Counts and
    speak.py's own category words only."""
    if recent <= 0:
        return ""
    out = f" Audio: {playable} of {recent} debriefs from the last {AUDIO_WINDOW_DAYS} days can be played."
    waiting = recent - playable
    if waiting <= 0:
        return out
    out += f" {waiting} still waiting to be voiced"
    if status is None:
        return out + " (no voicing run has been recorded)."
    if status["ok"] is False:
        return out + f" (the last voicing run failed: {status['reason'] or 'no reason was recorded'})."
    return out + " (the last voicing run was fine; the next build picks up what it made)."


def render_names(kind: str, slot: str, day: str) -> tuple[str, str]:
    """(ogg name, manifest name) for one debrief -- the one naming rule `speak.py` shares."""
    stem = f"{kind}-{slot}-{day}"
    return f"{stem}.ogg", f"{stem}.json"


# --------------------------------------------------------------------------- #
# where each section starts in the audio (W-52)
# --------------------------------------------------------------------------- #
SECTION_TIMINGS = ("estimated_by_characters", "snapped_to_pause")
OGG_TAIL_BYTES = 65536            # the last page of an Ogg is always within the last 64 KB (a page is <= ~65 KB)
MAX_AUDIO_SECONDS = 12 * 3600     # longer than this is not a debrief: refuse the number rather than serve it


def _ogg_page(buf: bytes, pos: int):
    """(granule position, whole page length) of the Ogg page at buf[pos:], or None when what is there is
    not a complete, well-formed page. A page is 27 header bytes, a segment table of N lacing bytes, and the
    sum of those bytes of body."""
    if buf[pos:pos + 4] != b"OggS" or len(buf) < pos + 27 or buf[pos + 4] != 0:
        return None
    nseg = buf[pos + 26]
    if len(buf) < pos + 27 + nseg:
        return None
    total = 27 + nseg + sum(buf[pos + 27:pos + 27 + nseg])
    if pos + total > len(buf):
        return None
    return int.from_bytes(buf[pos + 6:pos + 14], "little", signed=True), total


def ogg_duration_seconds(path: Path) -> float | None:
    """The length in seconds of an Ogg Opus (or Vorbis) file, from the file alone, or None.

    The last page's granule position is the number of samples in the whole stream: Opus counts 48 kHz
    samples from the start of the file INCLUDING the encoder's pre-skip (read from the OpusHead packet on
    the first page, and subtracted); Vorbis counts at its own sample rate. The last page is found in the
    final 64 KB and must END exactly at the end of the file: a copy still being written, a damaged tail,
    or an "OggS" that happens to sit inside a payload gives None, not a plausible wrong length. Never
    raises. No ffmpeg, no dependency.
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(4096)
            fh.seek(max(0, size - OGG_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    first = _ogg_page(head, 0) if head[:4] == b"OggS" else None
    if first is None:
        return None
    data = head[27 + head[26]:first[1]]
    if data[:8] == b"OpusHead" and len(data) >= 12:
        rate, skip = 48000, int.from_bytes(data[10:12], "little")
    elif data[:7] == b"\x01vorbis" and len(data) >= 16:
        rate, skip = int.from_bytes(data[12:16], "little"), 0
    else:
        return None
    if rate <= 0:
        return None
    pos = tail.rfind(b"OggS")
    for _ in range(64):
        if pos < 0:
            return None
        page = _ogg_page(tail, pos)
        if page is not None and pos + page[1] == len(tail):
            granule = page[0]
            if granule < 0:
                return None              # the last page finished no packet: no length to read
            seconds = (granule - skip) / rate
            return round(seconds, 3) if 0 < seconds <= MAX_AUDIO_SECONDS else None
        pos = tail.rfind(b"OggS", 0, pos)
    return None


def starts_problem(starts, count: int, seconds: float | None = None) -> str | None:
    """Why `starts` cannot be a debrief's section start times, or None when it can: one finite number per
    section, the first 0, never going backwards, and (when the length is known) inside it."""
    if not isinstance(starts, list) or len(starts) != count:
        return "not one start per section"
    prev = 0.0
    for i, v in enumerate(starts):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return "a start that is not a finite number"
        if i == 0 and v != 0:
            return "the first section does not start at 0"
        if v < prev:
            return "starts go backwards"
        if seconds is not None and v > seconds:
            return "a start after the end of the audio"
        prev = v
    return None


def render_manifest(speak_dir: Path | None, kind: str, slot: str, day: str) -> dict | None:
    """The parsed manifest beside a render, or None. Never raises."""
    if speak_dir is None:
        return None
    try:
        meta = json.loads((speak_dir / render_names(kind, slot, day)[1]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def audio_timing(sections: list, kind: str, slot: str, day: str, audio_path: str | None, rendered: bool,
                 speak_dir: Path | None) -> tuple[list | None, str | None]:
    """([{"index", "start_s"}], timing) for one debrief's audio, or (None, None).

    A render's manifest is trusted when it is well-formed (right count, rising, inside its own length) and
    its `section_timing` is one of the two honest labels; otherwise the starts are estimated again from the
    ogg's own length. Hermes' own morning ogg has no manifest: length from the Ogg, estimate by characters.
    The estimate is `speak.estimate_section_starts` over `speak.speech_parts` -- the one definition of
    "what is spoken", shared with the renderer. Imported here, not at module level: `speak` imports this file.
    """
    if not audio_path:
        return None, None
    count = len(sections)
    if rendered:
        meta = render_manifest(speak_dir, kind, slot, day) or {}
        raw = meta.get("sections")
        starts = ([s.get("start_s") for s in raw] if isinstance(raw, list)
                  and all(isinstance(s, dict) and s.get("index") == i for i, s in enumerate(raw)) else None)
        seconds = meta.get("seconds") if isinstance(meta.get("seconds"), (int, float)) else None
        if (meta.get("section_timing") in SECTION_TIMINGS and starts is not None
                and starts_problem(starts, count, seconds) is None):
            return [{"index": i, "start_s": round(float(v), 2)} for i, v in enumerate(starts)], meta["section_timing"]
    seconds = ogg_duration_seconds(Path(audio_path))
    if seconds is None:
        return None, None
    import speak                                           # noqa: PLC0415 (circular at module level)
    from types import SimpleNamespace
    parts = speak.speech_parts(SimpleNamespace(kind=kind, sections=sections))
    if not any(p.strip() for p in parts):
        return None, None
    starts = speak.estimate_section_starts(parts, seconds)
    if starts_problem(starts, count, seconds) is not None:
        return None, None
    return [{"index": i, "start_s": round(float(v), 2)} for i, v in enumerate(starts)], "estimated_by_characters"


def rendered_audio(speak_dir: Path | None, kind: str, slot: str, day: str, sections: list) -> tuple[str | None, str | None]:
    """(path, why-not): the render for this debrief when it is whole and current, else (None, reason).

    `reason` is None when there is simply no render; `stale` / `damaged` mean one exists that must
    not be played. Never raises for a bad file.
    """
    if speak_dir is None:
        return None, None
    ogg_name, man_name = render_names(kind, slot, day)
    ogg, man = speak_dir / ogg_name, speak_dir / man_name
    try:
        if not ogg.is_file() and not man.is_file():
            return None, None
        if not (ogg.is_file() and man.is_file()):
            return None, "damaged"
        meta = json.loads(man.read_text(encoding="utf-8"))
        size = ogg.stat().st_size
        if (not isinstance(meta, dict) or size <= 0 or meta.get("bytes") != size
                or meta.get("kind") != kind or meta.get("slot") != slot or meta.get("date") != day):
            return None, "damaged"
        if meta.get("text_sha256") != sections_digest(sections):
            return None, "stale"
        return str(ogg), None
    except (OSError, ValueError):
        return None, "damaged"

# --------------------------------------------------------------------------- #
# what each debrief ASKS of the reader (W-53): asks.py's files, loaded and re-checked
# --------------------------------------------------------------------------- #
ASKS_STATUS_NAME = "asks.status"     # asks.py's last-run line, beside its per-debrief files


def read_asks_status(asks_dir: Path | None) -> dict | None:
    """asks.py's last-run outcome ({"ok", "reason"}) or None. Never raises; the reason is cut to a safe
    alphabet before it can reach a note (the same rule as `read_speak_status`)."""
    if asks_dir is None:
        return None
    try:
        raw = json.loads((asks_dir / ASKS_STATUS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    reason = raw.get("reason")
    reason = re.sub(r"[^\w .,'()/-]", "", reason)[:120].strip() if isinstance(reason, str) else None
    return {"ok": raw["ok"], "reason": reason or None}


def asks_sentence(recent: int, read: int, asks_n: int, status: dict | None, stale: int, invalid: int) -> str:
    """One sentence for the `debriefs` note, so Infra says WHY a debrief's asks are missing. Counts and
    asks.py's own category words only -- never an ask, a quote or a prompt."""
    if recent <= 0:
        return ""
    out = (f" Asks: {read} of {recent} debriefs from the last {AUDIO_WINDOW_DAYS} days have been read "
           f"for what they ask of you ({asks_n} asks).")
    if invalid:
        out += f" {invalid} ask(s) failed the importer's re-check and were dropped."
    waiting = recent - read
    if waiting <= 0:
        return out
    out += f" {waiting} not read yet"
    if stale:
        out += f" ({stale} changed since it was read)"
    if status is None:
        return out + " (no reading run has been recorded)."
    if status["ok"] is False:
        return out + f" (the last reading run failed: {status['reason'] or 'no reason was recorded'})."
    return out + " (the last reading run was fine; the next build picks up what it made)."


HERMES_STALE = timedelta(minutes=45)   # the answers timer runs every 15 minutes: three missed ticks is "stopped"


def read_hermes_status(path: Path | None, now: datetime) -> dict | None:
    """answers_to_hermes.py's last-run line, cut to what the note may say: counts, ok, a category reason and whether it is
    stale. Never raises; a missing file is None (the job has not run)."""
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    num = lambda k: raw[k] if isinstance(raw.get(k), int) and not isinstance(raw.get(k), bool) and raw[k] >= 0 else 0   # noqa: E731
    reason = raw.get("reason")
    reason = re.sub(r"[^\w .,'()/-]", "", reason)[:120].strip() if isinstance(reason, str) else None
    try:
        at = datetime.strptime(str(raw.get("at_utc")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        stale = now - at > HERMES_STALE
    except ValueError:
        stale = True
    return {"ok": raw["ok"], "reason": reason or None, "waiting": num("waiting"), "sent": num("sent"),
            "failing": num("failing"), "stale": stale}


def hermes_sentence(st: dict | None) -> str:
    """One sentence for the `debriefs` note: how many of your answers have reached Hermes' memory, are waiting, or are
    failing, and why. Counts and the job's own category words only; empty when it has never run and nothing waits."""
    if st is None:
        return ""
    out = (f" Answers to Hermes: {st['sent']} sent, {st['waiting']} waiting, {st['failing']} failing")
    if st["ok"] is False:
        out += f" (the last run failed: {st['reason'] or 'no reason was recorded'})"
    if st["stale"]:
        out += " (the sender has not run for over 45 minutes)"
    return out + "."


def default_reasks_log(db: Path) -> Path:
    """Where the per-day re-ask counts go (W-55): beside the db being built, named after it, so a scratch build
    never writes the live log. `lifeos.db` (built as `lifeos.db.next`) -> `reasks.log`; any other db ->
    `<db>.reasks.log` -- the same split `build.sh` makes for its state file."""
    base = db.with_name(db.name[:-len(".next")]) if db.name.endswith(".next") else db
    if base.name == "lifeos.db":
        return base.with_name("reasks.log")
    return base.with_name(base.name + ".reasks.log")


def attach_reasks(scan: "Scan", answers_db: Path | None, log_path: Path | None, now: datetime, today: date) -> None:
    """W-55: count how often an ask comes back (reasks.py, the rule is written there), say it in the `debriefs` note,
    and keep one line per local day in the log. The asks are the ones THIS scan is about to write, so the counts
    are over exactly what the read model will hold. Answers are read from answers.db read-only. Counts only: no
    ask, quote or answer text reaches the note, the log or stdout. A log that cannot be written never fails the
    import."""
    asks = [reasks.Ask(a["id"], debrief_id(e.debrief_date, e.slot), e.written_at_utc, n, a["prompt"], a["quote"])
            for e in scan.entries if e.asks is not None for n, a in enumerate(e.asks)]
    answers, how = reasks.load_answers(answers_db)
    scan.reasks_answers_how = how
    breaks, bhow = reasks.load_breaks(answers_db)         # W-56: links the owner broke; read-only, like the answers
    scan.reasks_breaks_how = bhow
    res = reasks.analyse(asks, answers or {}, broken=breaks)
    scan.reasks_counts = res.counts
    # A link the owner broke must stay broken across rebuilds. If the breaks cannot be READ, no link is written
    # this build (the asks simply show unlinked), because writing the rule's links would bring a broken one back.
    scan.ask_links = {} if breaks is None else {k: v for k, v in res.links.items() if v}
    scan.reasks_note = reasks.sentence(res.counts, answers_ok=answers is not None)
    if breaks is None and asks:
        scan.reasks_note += " No repeats are marked in this build: your broken links were unreadable."
    if log_path is not None and answers is not None and res.counts["asks"] > 0:
        try:
            reasks.append_log(log_path, today.isoformat(), res.counts, iso(now))
        except OSError:
            scan.reasks_note += " (the day's counts could not be logged)"


def attach_pillars(scan: "Scan") -> None:
    """Stamp `pillar` + `pillar_source` onto every section and ask (LLM primary, rule fallback; W-92)."""
    for e in scan.entries:
        llm_secs = e.section_pillars or {}
        for idx, sec in enumerate(e.sections):
            lp = pillar_mod.normalize_pillar(llm_secs.get(idx))
            if lp is not None:
                sec["pillar"], sec["pillar_source"] = lp, "llm"
            elif "pillar" not in sec:
                rp, rsrc = pillar_mod.classify_section(sec.get("heading"), sec.get("text"))
                sec["pillar"], sec["pillar_source"] = rp, rsrc
        if e.asks is not None:
            for a in e.asks:
                ap = pillar_mod.normalize_pillar(a.get("pillar"))
                if ap is not None and a.get("pillar_source") in (None, "llm"):
                    a["pillar"], a["pillar_source"] = ap, "llm"
                elif "pillar_source" not in a:
                    sec = e.sections[a["section_index"]] if 0 <= a["section_index"] < len(e.sections) else {}
                    sp = pillar_mod.normalize_pillar(sec.get("pillar"))
                    if sp is not None:
                        a["pillar"], a["pillar_source"] = sp, sec.get("pillar_source") or "rule"
                    else:
                        rp, rsrc = pillar_mod.classify_section(a.get("prompt"), a.get("quote"))
                        a["pillar"], a["pillar_source"] = rp, rsrc


def attach_asks(scan: "Scan", asks_dir: Path | None, today: date) -> None:
    """Load asks.py's file for every entry whose CURRENT text it was made from (W-53).

    Everything is re-derived by `asks.verify_record`: the digest must match the text, and every ask is
    checked again (quote verbatim in its section, kind, id) -- a hand-edited or damaged file cannot put a
    sentence nobody wrote in front of the reader. A file for OTHER text is `stale` and contributes nothing
    (the debrief reads as "not read yet", never as "asks nothing"). Never raises for a bad file.
    """
    if asks_dir is None:
        attach_pillars(scan)
        return
    import asks as asks_mod            # lazily: asks.py imports this module, so not at the top
    stale_keys = set()
    for e in scan.entries:
        rec = asks_mod.read_record(asks_dir / asks_mod.record_name(e.kind, e.slot, e.debrief_date))
        if rec is None:
            continue
        got, counts = asks_mod.verify_record(rec, e.kind, e.slot, e.debrief_date, e.sections)
        if got is None:
            scan.asks_stale += 1
            stale_keys.add(e.key)
            continue
        e.asks = got
        e.asks_meta = {"model": counts["model"], "extracted_at_utc": counts["extracted_at_utc"]}
        e.section_pillars = counts.get("section_pillars") or {}
        scan.asks_read += 1
        scan.asks_invalid += counts["invalid"]
    attach_pillars(scan)
    recent_from = (today - timedelta(days=AUDIO_WINDOW_DAYS - 1)).isoformat()
    recent = [e for e in scan.entries if e.debrief_date >= recent_from]
    scan.asks_note = asks_sentence(len(recent), sum(1 for e in recent if e.asks is not None),
                                   sum(len(e.asks) for e in recent if e.asks is not None),
                                   read_asks_status(asks_dir),
                                   sum(1 for e in recent if e.key in stale_keys), scan.asks_invalid)


# --------------------------------------------------------------------------- #
# scanning the vault
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    kind: str
    slot: str
    debrief_date: str
    written_at_utc: str
    source_path: str
    sections: list
    audio_path: str | None
    asks: list | None = None          # W-53: the asks read from THIS text (None = not read; [] = read, none found)
    asks_meta: dict | None = None     # W-53: {'model', 'extracted_at_utc'} of the file the asks came from
    section_pillars: dict | None = None      # W-92: {section_index: pillar_slug} from asks.py LLM pass
    audio_sections: list | None = None       # W-52: [{"index", "start_s"}] or None
    audio_timing: str | None = None          # W-52: one of SECTION_TIMINGS, None exactly when the above is

    @property
    def chars(self) -> int:
        return sum(len(s["text"]) for s in self.sections)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.debrief_date, self.slot)


@dataclass
class Scan:
    vault_ok: bool = True
    missing_dirs: list = field(default_factory=list)
    entries: list = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    out_of_window: int = 0
    files_seen: int = 0
    empty_sections_dropped: int = 0
    heading_basis: Counter = field(default_factory=Counter)
    rendered: int = 0                 # entries whose audio is a speak.py render (W-48)
    untimed: int = 0                  # entries with audio whose section starts could not be made (W-52)
    unusable_renders: Counter = field(default_factory=Counter)   # 'stale' | 'damaged' -> n
    audio_note: str = ""              # the audio sentence for the `debriefs` note ('' when speak.py is not in play)
    asks_note: str = ""               # W-53: the asks sentence for the `debriefs` note
    hermes_note: str = ""             # W-54: the 'answers sent to Hermes' sentence for the `debriefs` note
    reasks_note: str = ""             # W-55: the 're-ask' sentence for the `debriefs` note
    reasks_counts: dict | None = None # W-55: reasks.analyse's counts (None = not computed)
    reasks_answers_how: str = ""      # W-55: how answers.db was opened: ro | immutable | absent | unreadable
    ask_links: dict = field(default_factory=dict)   # W-56: {ask_id: the EARLIER ask_id it repeats}, broken links removed
    reasks_breaks_how: str = ""       # W-56: how the owner's broken links were read: ro | immutable | absent | unreadable
    asks_read: int = 0                # W-53: entries whose asks were loaded (a file for the CURRENT text)
    asks_stale: int = 0               # W-53: entries with a file for OTHER text (the words changed since)
    asks_invalid: int = 0             # W-53: asks dropped because they failed the importer's re-check


def _classify(name: str, kind: str):
    """(date_str, slot) or None for a file name in the directory of `kind`."""
    if kind == "morning":
        m = MORNING_NAME.match(name)
        return (m.group(1), "morning") if m else None
    m = CATCHUP_NAME.match(name)
    return (m.group(1), "evening" if m.group(2) else "afternoon") if m else None


def hermes_audio_candidates(kind: str, slot: str, day_str: str) -> tuple[str, ...]:
    """Ordered Hermes `audio_cache/` filenames for one debrief slot (W-83).

    Afternoon and evening catch-ups use distinct stems so an afternoon OGG can never cross-wire
    onto an evening slot (or vice versa).
    """
    if kind == "morning" and slot == "morning":
        return (f"morning-report-{day_str}.ogg",)
    if kind == "catchup" and slot == "afternoon":
        return (f"catchup-{day_str}.ogg", f"catchup-{day_str}-breeze.ogg")
    if kind == "catchup" and slot == "evening":
        return (f"catchup-{day_str}-evening.ogg", f"catchup-evening-{day_str}.ogg")
    return ()


def hermes_audio_path(audio_dir: Path | None, kind: str, slot: str, day_str: str) -> str | None:
    """First non-empty Hermes `audio_cache/` OGG matching (kind, slot, day_str), or None."""
    if audio_dir is None:
        return None
    for name in hermes_audio_candidates(kind, slot, day_str):
        cand = audio_dir / name
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return str(cand)
        except OSError:
            continue
    return None


def scan_vault(vault: Path, audio_dir: Path | None, today: date, *,
               days: int = WINDOW_DAYS, speak_dir: Path | None = None) -> Scan:
    """Read every debrief file in the window. Never writes; never raises for a bad FILE."""
    out = Scan()
    if not vault.is_dir():
        out.vault_ok = False
        return out
    cutoff = today - timedelta(days=days - 1)
    for kind, sub in (("morning", DAILY_DIR), ("catchup", CATCHUP_DIR)):
        folder = vault / sub
        if not folder.is_dir():
            out.missing_dirs.append(sub)
            continue
        for path in sorted(folder.iterdir()):
            name = path.name
            if name.startswith(".") or not path.is_file():
                continue                  # syncthing's own markers, sub-folders
            out.files_seen += 1
            parsed = _classify(name, kind)
            if parsed is None:
                out.skipped[R_NAME] += 1
                continue
            day_str, slot = parsed
            try:
                day = date.fromisoformat(day_str)
            except ValueError:
                out.skipped[R_BAD_DATE] += 1
                continue
            if day > today:
                out.skipped[R_FUTURE] += 1
                continue
            if day < cutoff:
                out.out_of_window += 1
                continue
            try:
                st = path.stat()
                if st.st_size > MAX_BYTES:
                    out.skipped[R_TOO_LARGE] += 1
                    continue
                text = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                out.skipped[R_UNDECODABLE] += 1
                continue
            except OSError:
                out.skipped[R_UNREADABLE] += 1
                continue
            if kind == "morning":
                sections, dropped = parse_morning(text)
                out.empty_sections_dropped += dropped
            else:
                sections, basis = parse_catchup(text)
                out.heading_basis.update(basis)
            if not sections:
                out.skipped[R_NO_SECTIONS] += 1
                continue
            audio = hermes_audio_path(audio_dir, kind, slot, day_str)
            from_render = False
            if audio is None:
                audio, why = rendered_audio(speak_dir, kind, slot, day_str, sections)
                if audio:
                    out.rendered += 1
                    from_render = True
                elif why:
                    out.unusable_renders[why] += 1
            timed, timing = audio_timing(sections, kind, slot, day_str, audio, from_render, speak_dir)
            if audio and timed is None:
                out.untimed += 1
            out.entries.append(Entry(
                kind=kind, slot=slot, debrief_date=day_str,
                written_at_utc=iso(datetime.fromtimestamp(st.st_mtime, timezone.utc)),
                source_path=f"{sub}/{name}", sections=sections, audio_path=audio,
                audio_sections=timed, audio_timing=timing))
    out.entries.sort(key=lambda e: (e.debrief_date, SLOT_CODE[e.slot]))
    if speak_dir is not None:
        recent_from = (today - timedelta(days=AUDIO_WINDOW_DAYS - 1)).isoformat()
        recent = [e for e in out.entries if e.debrief_date >= recent_from]
        out.audio_note = audio_sentence(len(recent), sum(1 for e in recent if e.audio_path),
                                        read_speak_status(speak_dir))
    return out


# --------------------------------------------------------------------------- #
# what the feed says about itself
# --------------------------------------------------------------------------- #
def summarise(scan: Scan) -> tuple[str, str]:
    """(connection status, note). Counts and dates only — never a heading or a word of text."""
    if not scan.vault_ok:
        return ("dead", "The vault directory could not be read, so no debriefs were imported. "
                        "That is a missing feed, not a day without one.")
    skips = {k: n for k, n in scan.skipped.items() if n}
    unusable = sum(n for k, n in skips.items() if k != R_NAME)
    by_slot = Counter(e.slot for e in scan.entries)
    if not scan.entries:
        why = ("; ".join(f"{n} file(s) {REASON_WORDS[k]}" for k, n in sorted(skips.items()))
               or "no debrief files were found")
        gone = f" (missing folder: {', '.join(scan.missing_dirs)})" if scan.missing_dirs else ""
        return ("dead", f"No usable debriefs in the last {WINDOW_DAYS} days{gone}: {why}. "
                        "That is a missing feed, not a day without one.")
    dates = [e.debrief_date for e in scan.entries]
    note = (f"{len(scan.entries)} debriefs for {min(dates)} to {max(dates)}: "
            f"{by_slot['morning']} morning, {by_slot['afternoon']} afternoon catch-up, "
            f"{by_slot['evening']} evening catch-up. Read from the vault's files; a file's "
            "modification time is its written time.")
    status = "ok"
    if skips:
        note += " Not used: " + "; ".join(
            f"{n} file(s) {REASON_WORDS[k]}" for k, n in sorted(skips.items())) + "."
    if unusable or scan.missing_dirs:
        status = "partial"
    if scan.missing_dirs:
        note += f" Missing folder: {', '.join(scan.missing_dirs)}."
    note += scan.audio_note
    note += scan.asks_note
    note += scan.reasks_note
    note += scan.hermes_note
    return (status, note)


# --------------------------------------------------------------------------- #
# writing the read model
# --------------------------------------------------------------------------- #
def _open(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{quote(str(db))}?mode=rw", uri=True, timeout=30)
    con.execute("PRAGMA foreign_keys = ON")
    return con


def _connection_id(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT id FROM connection WHERE name = ?", (CONNECTION,)).fetchone()
    if row:
        return row[0]
    con.execute(
        "INSERT INTO connection (name, display_name, upstream_path, kind, cadence, cadence_seconds,"
        " status, note) VALUES (?, 'Hermes debriefs (vault)',"
        " 'Obsidian vault: Agents/Tiddles/memory/catchup-archive/ and Daily/', 'file',"
        " 'daily', 86400, 'dead', 'not yet imported')", (CONNECTION,))
    return con.execute("SELECT id FROM connection WHERE name = ?", (CONNECTION,)).fetchone()[0]


def write_scan(db: Path, scan: Scan, now: datetime) -> dict:
    """Upsert every entry, delete every row whose file is gone, then say how it went."""
    attach_pillars(scan)
    stats = {"upserted": 0, "deleted": 0}
    con = _open(db)
    try:
        with con:
            conn_id = _connection_id(con)
            keep = set()
            for e in scan.entries:
                keep.add(e.key)
                con.execute(
                    "INSERT INTO debrief (id, kind, slot, debrief_date, written_at_utc, source_path,"
                    " sections, chars, audio_path, audio_sections, audio_section_timing)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT (kind, debrief_date, slot) DO UPDATE SET"
                    "   written_at_utc = excluded.written_at_utc, source_path = excluded.source_path,"
                    "   sections = excluded.sections, chars = excluded.chars,"
                    "   audio_path = excluded.audio_path, audio_sections = excluded.audio_sections,"
                    "   audio_section_timing = excluded.audio_section_timing",
                    (debrief_id(e.debrief_date, e.slot), e.kind, e.slot, e.debrief_date,
                     e.written_at_utc, e.source_path,
                     json.dumps(e.sections, ensure_ascii=False, separators=(",", ":")),
                     e.chars, e.audio_path,
                     json.dumps(e.audio_sections, separators=(",", ":")) if e.audio_sections else None,
                     e.audio_timing if e.audio_sections else None))
                stats["upserted"] += 1
                _write_asks(con, debrief_id(e.debrief_date, e.slot), e)
            _write_links(con, scan.ask_links)
            # An unreadable vault says nothing about which debriefs exist, so it deletes nothing.
            existing = con.execute("SELECT kind, debrief_date, slot FROM debrief").fetchall() \
                if scan.vault_ok else []
            for kind, day, slot in existing:
                if (kind, day, slot) not in keep:
                    con.execute("DELETE FROM debrief WHERE kind = ? AND debrief_date = ? AND slot = ?",
                                (kind, day, slot))
                    stats["deleted"] += 1
            status, note = summarise(scan)
            stamps = [e.written_at_utc for e in scan.entries]
            skipped = sum(scan.skipped.values())
            con.execute(
                "UPDATE connection SET status = ?, note = ?, cadence = 'daily', cadence_seconds = 86400,"
                " last_successful_run = COALESCE(?, last_successful_run), updated_at = ?"
                " WHERE id = ?",
                (status, note, iso(now) if scan.vault_ok else None, iso(now), conn_id))
            _run_row(con, conn_id, now, ok=scan.vault_ok,
                     error=None if scan.vault_ok else "vault directory could not be read",
                     rows_in=len(scan.entries) + skipped, rows_upserted=stats["upserted"],
                     rows_skipped=skipped, start=min(stamps) if stamps else None,
                     end=max(stamps) if stamps else None)
    finally:
        con.close()
    stats["status"] = status
    return stats


def _write_asks(con: sqlite3.Connection, did: int, e: "Entry") -> None:
    """The debrief's ask set and asks, replacing any earlier ones (the cascade clears the asks). A debrief
    whose asks have not been read gets NO set row: absence is what says "not read"."""
    con.execute("DELETE FROM debrief_ask_set WHERE debrief_id = ?", (did,))
    if e.asks is None:
        return
    meta = e.asks_meta or {}
    stamp = meta.get("extracted_at_utc") or ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp):
        stamp = iso(utc_now())          # a file with an unreadable stamp is still a read; say when WE saw it
    con.execute(
        "INSERT INTO debrief_ask_set (debrief_id, text_sha256, model, extracted_at_utc, ask_count)"
        " VALUES (?,?,?,?,?)", (did, sections_digest(e.sections), meta.get("model") or "unknown", stamp, len(e.asks)))
    for n, a in enumerate(e.asks):
        p, psrc = pillar_mod.normalize_pillar_pair(a.get("pillar"), a.get("pillar_source"))
        con.execute(
            "INSERT INTO debrief_ask (ask_id, debrief_id, ordinal, section_index, quote, kind, prompt,"
            " pillar, pillar_source)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (a["id"], did, n, a["section_index"], a["quote"], a["kind"], a["prompt"], p, psrc))


def _run_row(con, conn_id, now, *, ok, error, rows_in, rows_upserted, rows_skipped, start, end):
    con.execute(
        "INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in,"
        " rows_upserted, rows_skipped, ok, error, window_start, window_end, collector_ver)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conn_id, CONNECTION, iso(now), iso(now), rows_in, rows_upserted, rows_skipped,
         1 if ok else 0, error, start, end, COLLECTOR_VER))


def mark_failed(db: Path, reason: str, now: datetime) -> None:
    """The import crashed (or never ran): say so on the feed and keep the build going.

    `reason` is a CATEGORY ('importer exited 1', an exception class) — never a path or text.
    """
    con = _open(db)
    try:
        with con:
            conn_id = _connection_id(con)
            con.execute(
                "UPDATE connection SET status = 'dead', note = ?, updated_at = ? WHERE id = ?",
                (f"The debrief import failed ({reason}), so debriefs are missing from this build. "
                 "That is a missing feed, not a day without one.", iso(now), conn_id))
            _run_row(con, conn_id, now, ok=False, error=reason[:200], rows_in=0, rows_upserted=0,
                     rows_skipped=0, start=None, end=None)
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", required=True, metavar="PATH", help="the read model being built")
    p.add_argument("--vault", default=os.environ.get("LIFEOS_VAULT", DEFAULT_VAULT), metavar="PATH")
    p.add_argument("--audio-dir", default=os.environ.get("LIFEOS_DEBRIEF_AUDIO", DEFAULT_AUDIO_DIR),
                   metavar="PATH")
    p.add_argument("--speak-dir", default=os.environ.get("LIFEOS_SPEAK_DIR", DEFAULT_SPEAK_DIR),
                   metavar="PATH", help="where speak.py leaves its renders (W-48)")
    p.add_argument("--asks-dir", default=os.environ.get("LIFEOS_ASKS_DIR", DEFAULT_ASKS_DIR),
                   metavar="PATH", help="where asks.py leaves what each debrief asks of the reader (W-53)")
    p.add_argument("--hermes-status", default=os.environ.get("LIFEOS_HERMES_STATUS", DEFAULT_HERMES_STATUS),
                   metavar="PATH", help="answers_to_hermes.py's last-run line (W-54)")
    p.add_argument("--answers-db", default=os.environ.get("LIFEOS_ANSWERS_DB", DEFAULT_ANSWERS_DB),
                   metavar="PATH", help="the reader's answers, opened read-only for the re-ask counts (W-55)")
    p.add_argument("--reasks-log", default=os.environ.get("LIFEOS_REASKS_LOG"), metavar="PATH",
                   help="where the one-line-per-day re-ask counts go (default: beside --db, named after it; '' = none)")
    p.add_argument("--days", type=int, default=WINDOW_DAYS)
    p.add_argument("--today", default=None, metavar="YYYY-MM-DD",
                   help="pin the local day (tests); default is today in America/Chicago")
    p.add_argument("--mark-failed", default=None, metavar="REASON",
                   help="write nothing but a `dead` feed + a failed run (build.sh's fallback)")
    p.add_argument("--per-day", action="store_true",
                   help="also print one line per imported debrief: counts only")
    return p


def _write_links(con: sqlite3.Connection, links: dict) -> None:
    """W-56: `debrief_ask.repeats_ask_id` for every ask of this build, once ALL the asks are in (a link points at an
    ask another debrief wrote, in either order). Every link is cleared first, so a link the owner has since broken, or
    one the rule no longer makes, does not survive a re-run. The schema refuses a link to an ask that is not in an
    earlier debrief; a pair it refuses is skipped (the ask shows unlinked), never allowed to fail the import."""
    con.execute("UPDATE debrief_ask SET repeats_ask_id = NULL WHERE repeats_ask_id IS NOT NULL")
    for ask_id, twin in links.items():
        try:
            con.execute("UPDATE debrief_ask SET repeats_ask_id = ? WHERE ask_id = ?", (twin, ask_id))
        except sqlite3.IntegrityError:
            continue


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.days < 1:
        print("--days must be >= 1", file=sys.stderr)
        return EXIT_ARGS
    db = Path(os.path.expanduser(args.db)).resolve()
    if not db.is_file():
        print(f"!! {db} does not exist — nothing to import into", file=sys.stderr)
        return EXIT_DB
    now = utc_now()
    try:
        if args.mark_failed:
            mark_failed(db, args.mark_failed, now)
            print(f"    debriefs marked dead: {args.mark_failed}")
            return EXIT_OK
        try:
            today = date.fromisoformat(args.today) if args.today else local_today(now)
        except ValueError:
            print("--today must be YYYY-MM-DD", file=sys.stderr)
            return EXIT_ARGS
        audio = Path(os.path.expanduser(args.audio_dir)) if args.audio_dir else None
        speak = Path(os.path.expanduser(args.speak_dir)) if args.speak_dir else None
        scan = scan_vault(Path(os.path.expanduser(args.vault)), audio, today, days=args.days,
                          speak_dir=speak)
        attach_asks(scan, Path(os.path.expanduser(args.asks_dir)) if args.asks_dir else None, today)
        log = default_reasks_log(db) if args.reasks_log is None else (
            Path(os.path.expanduser(args.reasks_log)) if args.reasks_log else None)
        attach_reasks(scan, Path(os.path.expanduser(args.answers_db)) if args.answers_db else None,
                      log, now, today)
        scan.hermes_note = hermes_sentence(read_hermes_status(
            Path(os.path.expanduser(args.hermes_status)) if args.hermes_status else None, now))
        stats = write_scan(db, scan, now)
    except sqlite3.Error as exc:
        print(f"!! debrief import: {exc.__class__.__name__}: {str(exc).splitlines()[0][:160]}",
              file=sys.stderr)
        return EXIT_DB
    except Exception as exc:      # noqa: BLE001 — the build must carry on; the class is the report
        print(f"!! debrief import crashed: {type(exc).__name__}", file=sys.stderr)
        try:
            mark_failed(db, f"importer raised {type(exc).__name__}", now)
        except sqlite3.Error:
            pass
        return EXIT_FAILED

    if not scan.vault_ok:
        print("    NO DEBRIEFS IN THIS BUILD: the vault directory could not be read; the "
              "`debriefs` feed is marked dead, not empty")
        return EXIT_OK
    by = Counter((e.kind, e.slot) for e in scan.entries)
    print(f"    debriefs: {len(scan.entries)} imported "
          f"(morning {by[('morning', 'morning')]}, catch-up afternoon {by[('catchup', 'afternoon')]}, "
          f"catch-up evening {by[('catchup', 'evening')]}); {scan.files_seen} file(s) seen, "
          f"{scan.out_of_window} older than {args.days} days; "
          f"upserted={stats['upserted']} deleted={stats['deleted']} feed={stats['status']}")
    if scan.entries:
        dates = [e.debrief_date for e in scan.entries]
        print(f"    date range {min(dates)} .. {max(dates)}; audio on "
              f"{sum(1 for e in scan.entries if e.audio_path)} debrief(s) "
              f"({scan.rendered} rendered by speak.py)")
    if scan.asks_read or scan.asks_stale or scan.asks_invalid:
        print(f"    asks: {sum(len(e.asks) for e in scan.entries if e.asks is not None)} ask(s) on "
              f"{scan.asks_read} debrief(s); {scan.asks_stale} file(s) for changed text, "
              f"{scan.asks_invalid} ask(s) dropped by the re-check")
    if scan.reasks_counts and scan.reasks_counts["asks"]:
        c = scan.reasks_counts
        print(f"    re-asks: {c['repeats']} of {c['comparable']} comparable ask(s) repeat an earlier one; "
              f"answered {c['answered']}, came back {c['answered_then_back']}, "
              f"exposed to a later debrief {c['answered_exposed']}; answers.db opened {scan.reasks_answers_how}")
        print(f"    links: {len(scan.ask_links)} written; "
              f"{c.get('broken_links', 'unknown')} of the rule's {c['repeats']} broken by the owner "
              f"(read {scan.reasks_breaks_how})")
    if scan.untimed:
        print(f"    audio without section times (length unreadable): {scan.untimed}")
    if scan.unusable_renders:
        print("    renders not offered: " + ", ".join(f"{k}={n}" for k, n in sorted(scan.unusable_renders.items())))
    if scan.skipped:
        print("    not used: " + ", ".join(f"{k}={n}" for k, n in sorted(scan.skipped.items())))
    if scan.heading_basis:
        print("    catch-up headings by basis: " +
              ", ".join(f"{k}={n}" for k, n in sorted(scan.heading_basis.items())))
    if scan.empty_sections_dropped:
        print(f"    {scan.empty_sections_dropped} empty section(s) dropped from morning reports")
    if args.per_day:
        for e in scan.entries:
            print(f"    {e.debrief_date} {e.kind}/{e.slot} sections={len(e.sections)} chars={e.chars}"
                  f" audio={'yes' if e.audio_path else 'no'}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
