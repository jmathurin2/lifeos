#!/usr/bin/env python3
"""Unified Debrief Context Bridge — deterministic local context bundle (W-79, ADR 0001 Phase 2.5).

WHY THIS FILE EXISTS
====================
Hermes' `morning-report` and `daily-catchup-audio` skills used to run fragile, ad-hoc gather snippets
across multiple stores (with a UTC-vs-CST cutoff bug in `fetch_sms_today.py`, hardcoded `-05:00`
calendar offsets, and broken `noreply@school.example` school newsletter filters). Meanwhile, `lifeos`
already normalizes SMS, Email, Calendar, Family Ledger, Notifications, Weather, and settled Answers
every 15 minutes with strict clock contracts (`occurred_at_utc`) and honesty metadata.

This module assembles ONE pre-verified, pre-deduplicated local JSON bundle (`debrief_context.json`,
gitignored — personal text) purely in Python with ZERO LLM calls and ZERO network calls:

  readmodel/lifeos.db             (opened mode=ro — canonical SMS/Email/Calendar/Ledger/Notifications)
  readmodel/weather.db            (opened mode=ro — Open-Meteo snapshot, converted to °F)
  readmodel/answers_current.json  (read-only — W-57 14-day settled answers)
        |
        v
  readmodel/debrief_context.json     atomic write (.partial -> os.replace); gitignored personal data
  readmodel/debrief_context.status   atomic write; counts & freshness statuses ONLY (zero PII)

THE RULES IT KEEPS
==================
  * READ-ONLY UPSTREAMS. `lifeos.db` and `weather.db` are opened `mode=ro` (never writable).
    Nothing outside `readmodel/` is touched. Zero network, zero LLM calls.
  * CANONICAL STORES ONLY. SMS is read exclusively from `source='sms' AND source_store='sms'`
    (never summed with `events.db`'s 3-day projection, per docs/00 §2).
  * CANONICAL CLOCK ONLY. Every window filter and sort uses `occurred_at_utc` (never raw
    `occurred_at`), converting to `America/Chicago` only for human-readable local display strings.
  * NO PERSONAL TEXT ON STDOUT/STDERR OR IN STATUS. Logs and `debrief_context.status` carry counts,
    timestamps, and freshness categories only.
  * HONEST COVERAGE (G5). A stale or missing source reports `status: "stale" | "missing"` and is
    listed in `coverage.stale_sources`; stale notifications (> 6h old) are never surfaced as current.

Exit codes: 0 ok · 2 bad arguments · 4 read model missing/unreadable · 5 filesystem error.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote as urlquote, urlparse
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pillars as pillar_mod  # noqa: E402
import reasks  # noqa: E402

RECORD_VERSION = 1


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return any(r[1] == column for r in con.execute(f"PRAGMA table_info({table})").fetchall())
    except sqlite3.Error:
        return False


def _resolve_event_pillar(row, *, source: str, title: str | None = None, summary: str | None = None,
                          body: str | None = None, raw=None, channel: str | None = None,
                          default_if_none: str | None = None) -> str | None:
    """Read canonical stored event.pillar when present, else classify deterministically via pillars.py."""
    stored = row["pillar"] if "pillar" in row.keys() else None
    p = pillar_mod.normalize_pillar(stored)
    if p is not None:
        return p
    # If the schema carries a pillar column and explicitly stored NULL (honest unclassified), keep None unless overridden by a high-precision rule below.
    if "pillar" not in row.keys():
        p, _ = pillar_mod.classify_event(
            source=source, title=title, summary=summary, body=body, raw=raw, channel=channel,
        )
    if p is None and default_if_none is not None:
        p = pillar_mod.normalize_pillar(default_if_none)
    return p
LOCAL_TZ = ZoneInfo("America/Chicago")
UTC = timezone.utc

DEFAULT_DB = HERE / "lifeos.db"
DEFAULT_WEATHER_DB = HERE / "weather.db"
DEFAULT_ANSWERS = HERE / "answers_current.json"
DEFAULT_OUT = HERE / "debrief_context.json"
STATUS_NAME = "debrief_context.status"
DEFAULT_MEALS_URL = os.environ.get("LIFEOS_MEALS_URL", "http://127.0.0.1:8720")
MEALS_PUBLIC_URL = "https://meals.example.com"
MEALS_HTTP_TIMEOUT_S = 3.0

SMS_WINDOW_HOURS = 24
EMAIL_WINDOW_HOURS = 48
CALENDAR_WINDOW_DAYS = 3
NOTIF_WINDOW_HOURS = 12

# Staleness thresholds (seconds) for honest coverage flags.
STALE_WEATHER_S = 2 * 3600
STALE_SMS_S = 2 * 3600
STALE_EMAIL_S = 3 * 3600
STALE_LEDGER_S = 36 * 3600
STALE_NOTIF_S = 6 * 3600

MAX_AWAITING_SMS = 12
MAX_PHOTO_THREADS = 8
MAX_AUTO_NOTICES = 6
MAX_ACTIONABLE_EMAIL = 10
MAX_SCHOOL_NEWSLETTERS = 6
MAX_RECURRING_LOOPS = 12
MAX_NOTIFICATIONS = 10
MAX_MESSAGE_NOTIFS = 15
MSG_NOTIF_SMS_DEDUPE_WINDOW_S = 180

MESSAGING_NOTIF_PACKAGES = frozenset({
    "com.google.android.apps.messaging",
    "com.groupme.android",
})

EXIT_OK, EXIT_ARGS, EXIT_SOURCE, EXIT_FS = 0, 2, 4, 5

# SMS classification rules (aligned with morning-report/scripts/fetch_sms_today.py)
SMS_SPAM_KEYWORDS = (
    "t-mobile:", "verizon:", "your verification", "your code", "enter code",
    "otp", "promo", "offer", "deal", "discount", "click here",
    "won", "winner", "congratulations", "free trial", "act now",
    "insurance", "priority", "incident", "service-", "bankofamerica",
    "chase alert", "your account",
)
SMS_AUTOMATED_HINTS = ("bofa:", "posted on", "payment of", "your order", "tracking")
SMS_REACTION_HINTS = (" to \u201c", " to \"", " to a photo", " to a video", "loved an image", "liked an image")

_SHORTCODE_TITLE_RE = re.compile(r"^\d{4,6}$")
_OTP_BODY_RE = re.compile(
    r"(?:\b(?:verification|security|login|sign-?in|one-?time|2fa|auth(?:entication)?|confirmation)\s+code\b|"
    r"\b(?:your\s+code|enter\s+code|passcode|otp)\b|"
    r"\b\d{4,8}\s+is\s+your\b|\bcode[:\s]+\d{4,8}\b)",
    re.I,
)
_REACTION_PREFIX_RE = re.compile(
    r"^(?:liked|loved|laughed\s+at|emphasized|disliked|questioned)\s+"
    r"(?:a\s+(?:message|photo|video|image)|an\s+image|[\"\u201c])",
    re.I,
)
_AUTO_OPTOUT_RE = re.compile(r"\b(?:reply\s+stop|text\s+stop|msg&data|opt\s*out)\b", re.I)
_WORD_TOK_RE = re.compile(r"[a-z0-9]{3,}")

# Email junk rules (aligned with morning-report Step 1c + Step 1e @school.example relay exemption)
EMAIL_NOREPLY_RE = re.compile(r"\b(no-reply|noreply|do-not-reply|donotreply)\b", re.I)
EMAIL_JUNK_RE = re.compile(
    r"(unsubscribe|promo|sale|offer|discount|coupon|deal|limited time|act now|won|winner|"
    r"congratulations|click here|free trial|marketing|announcement|update from|weekly digest|"
    r"daily digest|monthly digest|receipt|order confirmed|your order|shipping|tracking|"
    r"glassdoor|nextdoor|redfin|classmates|linkedin|substack|hilton|irobot|rocket money|"
    r"bank of america)",
    re.I,
)
SCHOOL_DOMAIN_RE = re.compile(r"@school\.example\b|@district\.example\b", re.I)
SCHOOL_SUBJECT_RE = re.compile(
    r"(classroom newsletter|prek newsletter|pre-k newsletter|immersion_school|academy|n205001)",
    re.I,
)

# Family Ledger loop normalization (aligned with morning-report/scripts/fetch_open_loops.py)
LEDGER_WEEKLY_ONLY = ("sleep study", "healthpartners")
_LEDGER_NOISE = (
    re.compile(r"\(?\b\d+\s*(?:days?|weeks?|months?)\b[^)]*\)?", re.I),
    re.compile(r"\bsince\s+\d{1,2}/\d{1,2}\b", re.I),
    re.compile(r"\bdue\s+\d{1,2}/\d{1,2}\b", re.I),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d+(?:\.\d+)?\s*(?:days?|weeks?)\s*(?:overdue|open|stale|blank)\b", re.I),
    re.compile(r"\*\*"),
    re.compile(r"\b\d+/\d+\b"),
)
_LEDGER_OWNER_PREFIX = re.compile(r"^[A-Za-z]{2,20}\s*:\s*")
_WS_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(stamp: str | None) -> datetime | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    s = stamp.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def fmt_local_time(dt: datetime) -> str:
    loc = dt.astimezone(LOCAL_TZ)
    hour = loc.hour % 12 or 12
    ampm = "am" if loc.hour < 12 else "pm"
    return f"{loc.strftime('%a %b')} {loc.day}, {hour}:{loc.minute:02d} {ampm} {loc.tzname()}"


def clean_line(text: str | None, limit: int = 240) -> str:
    if not text:
        return ""
    s = _WS_RE.sub(" ", str(text)).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "\u2026"


def open_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{urlquote(str(Path(path).resolve()))}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("SELECT 1").fetchone()
    return con


def parse_raw(raw: str | None) -> dict:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def norm_sms_body(body: str | None) -> str:
    return _WS_RE.sub(" ", (body or "")).strip().casefold()


def is_sms_spam(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in SMS_SPAM_KEYWORDS)


def is_sms_automated(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in SMS_AUTOMATED_HINTS)


def is_sms_reaction(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in SMS_REACTION_HINTS)


def classify_messaging_notif_noise(title: str | None, body: str | None) -> str | None:
    """Classify non-conversational messaging banners ('empty'|'shortcode'|'otp'|'reaction'|'automated'|'spam'|None)."""
    b = (body or "").strip()
    if not b:
        return "empty"
    t = (title or "").strip()
    if _SHORTCODE_TITLE_RE.match(t):
        return "shortcode"
    if _OTP_BODY_RE.search(b):
        return "otp"
    if is_sms_reaction(b) or _REACTION_PREFIX_RE.search(b):
        return "reaction"
    if is_sms_automated(b) or _AUTO_OPTOUT_RE.search(b):
        return "automated"
    if is_sms_spam(b):
        return "spam"
    return None


def norm_notif_preview(body: str | None) -> str:
    return norm_sms_body(body).rstrip(".\u2026").strip()


def senders_match(notif_title: str | None, sms_who: str | None) -> bool:
    """Match short-text senders conservatively without collapsing distinct people."""
    a = _WS_RE.sub(" ", (notif_title or "")).strip().casefold()
    b = _WS_RE.sub(" ", (sms_who or "")).strip().casefold()
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) >= 3 and (a in b or b in a):
        return True
    toks_a = set(_WORD_TOK_RE.findall(a))
    toks_b = set(_WORD_TOK_RE.findall(b))
    return bool(toks_a & toks_b)


def matches_canonical_sms(
    notif_dt: datetime,
    notif_title: str,
    notif_body: str,
    sms_index: list[tuple[datetime, str, str]],
) -> bool:
    """Return True if a Messages banner duplicates a canonical sms.db row within +/-180s."""
    notif_norm = norm_notif_preview(notif_body)
    if not notif_norm:
        return False
    for sms_dt, sms_who, sms_norm in sms_index:
        if not sms_norm:
            continue
        if abs((notif_dt - sms_dt).total_seconds()) > MSG_NOTIF_SMS_DEDUPE_WINDOW_S:
            continue
        if len(notif_norm) < 12:
            if notif_norm == sms_norm and senders_match(notif_title, sms_who):
                return True
        else:
            if notif_norm == sms_norm or (len(notif_norm) >= 20 and sms_norm.startswith(notif_norm)):
                return True
    return False


def classify_email(sender: str, subject: str) -> str:
    """Return 'school_newsletter' | 'junk' | 'actionable'.

    Enforces the @school.example relay exemption (morning-report Step 1e): a message from
    noreply@school.example is judged by subject/domain, never discarded by the generic noreply pattern.
    """
    is_school_domain = bool(SCHOOL_DOMAIN_RE.search(sender or ""))
    is_school_subj = bool(SCHOOL_SUBJECT_RE.search(subject or ""))
    if is_school_subj or (is_school_domain and "newsletter" in (subject or "").lower()):
        return "school_newsletter"
    if not is_school_domain and EMAIL_NOREPLY_RE.search(sender or ""):
        return "junk"
    if EMAIL_JUNK_RE.search(f"{sender or ''} {subject or ''}"):
        return "junk"
    return "actionable"


def norm_ledger_sig(text: str) -> str:
    s = (text or "").lower().strip()
    for pat in _LEDGER_NOISE:
        s = pat.sub(" ", s)
    s = _LEDGER_OWNER_PREFIX.sub("", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return _WS_RE.sub(" ", s).strip()[:80]


def is_weekly_only_loop(sig: str) -> bool:
    return any(k in sig for k in LEDGER_WEEKLY_ONLY)


def matches_answer(text: str, answer_wordsets: list[tuple[dict, frozenset[str]]]) -> dict | None:
    """Match a ledger item against an active settled answer using W-55's word-containment rule."""
    w = reasks.words(text, "")
    if not w:
        return None
    for ans, aw in answer_wordsets:
        if reasks.same_ask(w, aw):
            return ans
    return None


def detect_calendar_conflicts(events: list[dict]) -> list[dict]:
    """Find overlapping timed calendar events (all-day blocks are excluded from hard slot collisions)."""
    timed = [e for e in events if not e.get("all_day") and e.get("start_utc") and e.get("end_utc")]
    timed.sort(key=lambda e: (e["start_utc"], e["end_utc"], e["event_id"]))
    out = []
    for i, a in enumerate(timed):
        a_start, a_end = parse_utc(a["start_utc"]), parse_utc(a["end_utc"])
        if not a_start or not a_end or a_end <= a_start:
            continue
        for b in timed[i + 1:]:
            b_start, b_end = parse_utc(b["start_utc"]), parse_utc(b["end_utc"])
            if not b_start or not b_end or b_end <= b_start:
                continue
            if b_start >= a_end:
                break
            if a_start < b_end and b_start < a_end:
                out.append({
                    "a_id": a["event_id"],
                    "b_id": b["event_id"],
                    "a_title": a["title"],
                    "b_title": b["title"],
                    "start_utc": max(a["start_utc"], b["start_utc"]),
                    "end_utc": min(a["end_utc"], b["end_utc"]),
                    "local_date": a["local_date"],
                })
    return out


# --------------------------------------------------------------------------- #
# section builders (strictly read-only over connections / files)
# --------------------------------------------------------------------------- #
def load_answers_section(path: Path, local_today: date) -> tuple[dict, dict]:
    if not path.is_file():
        cov = {"status": "missing", "last_at_utc": None, "age_minutes": None,
               "note": "answers_current.json not found"}
        return {"status": "missing", "generated_at_utc": None, "done": [], "wrong": [], "not_yet_active": []}, cov
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cov = {"status": "unreadable", "last_at_utc": None, "age_minutes": None,
               "note": "answers_current.json unreadable"}
        return {"status": "unreadable", "generated_at_utc": None, "done": [], "wrong": [], "not_yet_active": []}, cov

    today_str = local_today.isoformat()
    done, wrong, not_yet = [], [], []
    for a in data.get("answers") or []:
        if not isinstance(a, dict):
            continue
        st = a.get("state")
        entry = {
            "ask_id": a.get("ask_id"),
            "state": st,
            "prompt": clean_line(a.get("prompt"), 200),
            "quote": clean_line(a.get("quote"), 240),
            "note": clean_line(a.get("note"), 240) or None,
            "answered_date": a.get("answered_date"),
            "suppress_until_date": a.get("suppress_until_date"),
        }
        if st == "done":
            done.append(entry)
        elif st == "wrong":
            wrong.append(entry)
        elif st == "not_yet":
            until = a.get("suppress_until_date")
            if isinstance(until, str) and today_str < until:
                not_yet.append(entry)

    gen = data.get("generated_at_utc")
    cov = {"status": "ok", "last_at_utc": gen, "age_minutes": None,
           "note": f"{len(done)} done, {len(wrong)} wrong, {len(not_yet)} active not_yet holds"}
    sec = {"status": "ok", "generated_at_utc": gen, "done": done, "wrong": wrong, "not_yet_active": not_yet}
    return sec, cov


def load_weather_section(path: Path, now: datetime) -> tuple[dict, dict]:
    if not path.is_file():
        cov = {"status": "missing", "last_at_utc": None, "age_minutes": None, "note": "weather.db absent"}
        return {"status": "missing", "stale": True}, cov
    try:
        con = open_ro(path)
        try:
            row = con.execute(
                "SELECT occurred_at_utc, fetched_at_utc, temperature_c, weather_code, summary, is_day "
                "FROM weather ORDER BY fetched_at_utc DESC LIMIT 1"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        cov = {"status": "unreadable", "last_at_utc": None, "age_minutes": None, "note": "weather.db unreadable"}
        return {"status": "unreadable", "stale": True}, cov
    if row is None:
        cov = {"status": "empty", "last_at_utc": None, "age_minutes": None, "note": "weather.db empty"}
        return {"status": "empty", "stale": True}, cov

    fetched = parse_utc(row["fetched_at_utc"])
    age_s = int((now - fetched).total_seconds()) if fetched else None
    stale = age_s is None or age_s > STALE_WEATHER_S
    temp_c = float(row["temperature_c"])
    temp_f = round(temp_c * 9.0 / 5.0 + 32.0, 1)
    status = "stale" if stale else "ok"
    cov = {"status": status, "last_at_utc": row["fetched_at_utc"],
           "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
           "note": "open-meteo snapshot"}
    sec = {
        "status": status,
        "temperature_f": temp_f,
        "temperature_c": round(temp_c, 1),
        "summary": row["summary"],
        "weather_code": int(row["weather_code"]),
        "is_day": bool(row["is_day"]),
        "occurred_at_utc": row["occurred_at_utc"],
        "fetched_at_utc": row["fetched_at_utc"],
        "stale": stale,
    }
    return sec, cov


def load_calendar_section(con: sqlite3.Connection, now: datetime, local_today: date,
                          days: int = CALENDAR_WINDOW_DAYS) -> tuple[dict, dict]:
    end_day = local_today + timedelta(days=days)
    start_utc = datetime(local_today.year, local_today.month, local_today.day, tzinfo=LOCAL_TZ).astimezone(UTC)
    end_utc = datetime(end_day.year, end_day.month, end_day.day, tzinfo=LOCAL_TZ).astimezone(UTC) + timedelta(days=1)

    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    rows = con.execute(
        f"""SELECT id, occurred_at_utc, window_start_at, window_end_at, all_day, title, summary, raw{p_sel}
           FROM event
           WHERE source = 'calendar' AND ignored_at IS NULL
             AND occurred_at_utc >= ? AND occurred_at_utc < ?
           ORDER BY occurred_at_utc ASC, id ASC""",
        (iso_utc(start_utc - timedelta(days=1)), iso_utc(end_utc)),
    ).fetchall()

    sh = con.execute(
        "SELECT visibility, caveat, last_row_at FROM source_health WHERE source = 'calendar' ORDER BY id LIMIT 1"
    ).fetchone()

    today_str = local_today.isoformat()
    last_day_str = (local_today + timedelta(days=days)).isoformat()
    today_ev, upcoming_ev = [], []

    for r in rows:
        raw = parse_raw(r["raw"])
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        start_dt = parse_utc(r["occurred_at_utc"])
        if start_dt is None:
            continue
        all_day = bool(r["all_day"])
        if all_day:
            # All-day events store local date on occurred_at_utc[:10] or window_start_at[:10]
            ev_day = (r["window_start_at"] or r["occurred_at_utc"])[:10]
            end_utc_str = None
            local_time_str = "all day"
        else:
            loc_start = start_dt.astimezone(LOCAL_TZ)
            ev_day = loc_start.date().isoformat()
            end_dt = parse_utc(r["window_end_at"])
            # Some calendar rows carry naive local window_end_at; parse with LOCAL_TZ if naive
            if end_dt is None and isinstance(r["window_end_at"], str) and r["window_end_at"].strip():
                try:
                    raw_end = datetime.fromisoformat(r["window_end_at"].strip())
                    if raw_end.tzinfo is None:
                        end_dt = raw_end.replace(tzinfo=LOCAL_TZ).astimezone(UTC)
                    else:
                        end_dt = raw_end.astimezone(UTC)
                except ValueError:
                    end_dt = None
            end_utc_str = iso_utc(end_dt) if end_dt else None
            local_time_str = fmt_local_time(start_dt)

        if ev_day < today_str or ev_day > last_day_str:
            continue

        item = {
            "event_id": int(r["id"]),
            "local_date": ev_day,
            "local_time": local_time_str,
            "all_day": all_day,
            "start_utc": r["occurred_at_utc"],
            "end_utc": end_utc_str,
            "title": clean_line(r["title"] or r["summary"], 180),
            "calendar": clean_line(meta.get("calendar") or meta.get("calendar_id") or "", 80) or None,
            "pillar": _resolve_event_pillar(
                r, source="calendar", title=r["title"], summary=r["summary"], raw=raw, channel="calendar",
            ),
        }
        if ev_day == today_str:
            today_ev.append(item)
        else:
            upcoming_ev.append(item)

    all_in_window = today_ev + upcoming_ev
    conflicts = detect_calendar_conflicts(all_in_window)
    caveat = sh["caveat"] if sh else "Rolling window only"
    status = "ok" if sh else "missing"
    cov = {"status": status, "last_at_utc": sh["last_row_at"] if sh else None, "age_minutes": None,
           "note": f"{len(today_ev)} today, {len(upcoming_ev)} upcoming ({days}d), {len(conflicts)} overlap(s)"}
    sec = {
        "status": status,
        "window_days": days,
        "today": today_ev,
        "upcoming": upcoming_ev,
        "conflicts": conflicts,
        "caveat": caveat,
    }
    return sec, cov


def load_sms_section(con: sqlite3.Connection, now: datetime,
                     window_hours: int = SMS_WINDOW_HOURS) -> tuple[dict, dict]:
    persons = {
        int(r["id"]): r["display_name"]
        for r in con.execute("SELECT id, display_name FROM person").fetchall()
    }
    newest_row = con.execute(
        "SELECT MAX(occurred_at_utc) FROM event WHERE source = 'sms' AND source_store = 'sms'"
    ).fetchone()[0]
    newest_dt = parse_utc(newest_row)
    age_s = max(0, int((now - newest_dt).total_seconds())) if newest_dt else None
    stale = age_s is None or age_s > STALE_SMS_S

    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    cutoff_utc = iso_utc(now - timedelta(hours=window_hours))
    rows = con.execute(
        f"""SELECT id, actor_id, occurred_at_utc, channel, direction, thread_key, body, attachments, raw{p_sel}
           FROM event
           WHERE source = 'sms' AND source_store = 'sms' AND ignored_at IS NULL
             AND occurred_at_utc >= ?
           ORDER BY occurred_at_utc ASC, id ASC""",
        (cutoff_utc,),
    ).fetchall()

    # Latest message per thread across canonical SMS store (so a thread you already replied to is NOT awaiting_reply)
    thread_keys = sorted({r["thread_key"] for r in rows if r["thread_key"]})
    latest_dir_by_thread: dict[str, tuple[str, int]] = {}
    if thread_keys:
        placeholders = ",".join("?" for _ in thread_keys)
        for lr in con.execute(
            f"""SELECT e.thread_key, e.direction, e.id
                FROM event e
                JOIN (
                    SELECT thread_key, MAX(occurred_at_utc) AS max_ts
                    FROM event
                    WHERE source = 'sms' AND source_store = 'sms' AND thread_key IN ({placeholders})
                    GROUP BY thread_key
                ) m ON e.thread_key = m.thread_key AND e.occurred_at_utc = m.max_ts
                WHERE e.source = 'sms' AND e.source_store = 'sms'
                ORDER BY e.id ASC""",
            thread_keys,
        ):
            latest_dir_by_thread[lr["thread_key"]] = (lr["direction"] or "unknown", int(lr["id"]))

    seen_dedupe: set[tuple[str, str]] = set()
    deduped_dropped = 0
    awaiting_by_thread: dict[str, dict] = {}
    photo_by_thread: dict[str, dict] = {}
    auto_notices: list[dict] = []

    for r in rows:
        raw = parse_raw(r["raw"])
        tk = r["thread_key"] or f"row:{r['id']}"
        body = (r["body"] or "").strip()
        att_count = int(raw.get("attachment_count") or 0)
        if not att_count and r["attachments"]:
            att_count = 1

        who = persons.get(r["actor_id"]) if r["actor_id"] is not None else None
        if not who:
            addr = raw.get("address")
            who = str(addr) if addr else "Unknown sender"
        occ_dt = parse_utc(r["occurred_at_utc"])
        loc_str = fmt_local_time(occ_dt) if occ_dt else r["occurred_at_utc"]

        if not body:
            if att_count > 0 and r["direction"] == "inbound":
                pt_pillar = _resolve_event_pillar(
                    r, source="sms", body="", raw=raw, channel=r["channel"], default_if_none="faith_people",
                )
                pt = photo_by_thread.get(tk)
                if pt is None:
                    photo_by_thread[tk] = {
                        "thread_key": tk,
                        "channel": r["channel"] or "unknown",
                        "who": who,
                        "count": 1,
                        "latest_at_utc": r["occurred_at_utc"],
                        "local_time": loc_str,
                        "pillar": pt_pillar,
                    }
                else:
                    pt["count"] += 1
                    pt["latest_at_utc"] = r["occurred_at_utc"]
                    pt["local_time"] = loc_str
                    if pt.get("pillar") is None and pt_pillar is not None:
                        pt["pillar"] = pt_pillar
            continue

        # Konnectd re-inserts the same message with different internal_ids -> dedupe on (thread_key, norm_body)
        dkey = (tk, norm_sms_body(body))
        if dkey in seen_dedupe:
            deduped_dropped += 1
            continue
        seen_dedupe.add(dkey)

        if r["direction"] != "inbound":
            continue
        if is_sms_reaction(body):
            continue
        if is_sms_automated(body):
            auto_notices.append({
                "event_id": int(r["id"]),
                "who": who,
                "occurred_at_utc": r["occurred_at_utc"],
                "local_time": loc_str,
                "body": clean_line(body, 180),
                "pillar": _resolve_event_pillar(
                    r, source="sms", body=body, raw=raw, channel=r["channel"], default_if_none="life_ops",
                ),
            })
            continue
        if is_sms_spam(body):
            continue

        last_dir, _ = latest_dir_by_thread.get(tk, ("inbound", int(r["id"])))
        if last_dir == "inbound":
            age_h = round(max(0.0, (now - occ_dt).total_seconds() / 3600.0), 1) if occ_dt else None
            awaiting_by_thread[tk] = {
                "event_id": int(r["id"]),
                "thread_key": tk,
                "channel": r["channel"] or "unknown",
                "who": who,
                "occurred_at_utc": r["occurred_at_utc"],
                "local_time": loc_str,
                "body": clean_line(body, 220),
                "age_hours": age_h,
                "pillar": _resolve_event_pillar(
                    r, source="sms", body=body, raw=raw, channel=r["channel"],
                ),
            }

    awaiting = sorted(awaiting_by_thread.values(), key=lambda x: x["occurred_at_utc"], reverse=True)[:MAX_AWAITING_SMS]
    photos = sorted(photo_by_thread.values(), key=lambda x: x["latest_at_utc"], reverse=True)[:MAX_PHOTO_THREADS]
    notices = sorted(auto_notices, key=lambda x: x["occurred_at_utc"], reverse=True)[:MAX_AUTO_NOTICES]
    msg_notifs, msg_status, msg_deduped, msg_noise = load_message_notifications(
        con, now, persons, window_hours=window_hours,
    )

    status = "missing" if newest_row is None else ("stale" if stale else "ok")
    cov = {"status": status, "last_at_utc": newest_row,
           "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
           "note": (
               f"canonical sms.db ({len(awaiting)} awaiting reply, {len(photos)} photo thread(s), "
               f"{deduped_dropped} dupes dropped); RCS 1:1 via notification_preview "
               f"({len(msg_notifs)} shown, {msg_deduped} deduped vs sms.db, status={msg_status})"
           )}
    sec = {
        "status": status,
        "window_hours": window_hours,
        "newest_at_utc": newest_row,
        "stale": stale,
        "awaiting_reply": awaiting,
        "photo_threads": photos,
        "automated_notices": notices,
        "deduped_dropped": deduped_dropped,
        "message_notifications": msg_notifs,
        "message_notifications_status": msg_status,
        "message_notifications_deduped_against_sms": msg_deduped,
        "message_notifications_filtered_noise": msg_noise,
    }
    return sec, cov


def load_message_notifications(
    con: sqlite3.Connection,
    now: datetime,
    persons: dict[int, str],
    window_hours: int = SMS_WINDOW_HOURS,
) -> tuple[list[dict], str, int, int]:
    """24h Messages (RCS/iMessage) + GroupMe inbound notification previews, deduped against canonical SMS (W-101)."""
    newest_row = con.execute(
        "SELECT MAX(occurred_at_utc) FROM event WHERE source = 'notification' AND source_store = 'funnel'"
    ).fetchone()[0]
    if newest_row is None:
        return [], "missing", 0, 0
    newest_dt = parse_utc(newest_row)
    age_s = max(0, int((now - newest_dt).total_seconds())) if newest_dt else None
    if age_s is None or age_s > STALE_NOTIF_S:
        return [], "stale", 0, 0

    sms_lo = iso_utc(now - timedelta(hours=window_hours + 1))
    sms_hi = iso_utc(now + timedelta(hours=1))
    sms_rows = con.execute(
        """SELECT actor_id, occurred_at_utc, body, raw
           FROM event
           WHERE source_store = 'sms' AND source = 'sms' AND ignored_at IS NULL
             AND occurred_at_utc >= ? AND occurred_at_utc <= ?
             AND body IS NOT NULL AND trim(body) <> ''""",
        (sms_lo, sms_hi),
    ).fetchall()
    sms_index: list[tuple[datetime, str, str]] = []
    for sr in sms_rows:
        sdt = parse_utc(sr["occurred_at_utc"])
        if sdt is None:
            continue
        sraw = parse_raw(sr["raw"])
        who = persons.get(sr["actor_id"]) if sr["actor_id"] is not None else None
        if not who:
            who = str(sraw.get("address") or sraw.get("contact_name") or "")
        sms_index.append((sdt, who, norm_sms_body(sr["body"])))

    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    cutoff_utc = iso_utc(now - timedelta(hours=window_hours))
    rows = con.execute(
        f"""SELECT id, occurred_at_utc, title, body, raw{p_sel}
           FROM event
           WHERE source = 'notification' AND source_store = 'funnel' AND ignored_at IS NULL
             AND occurred_at_utc >= ?
             AND json_extract(raw, '$.package') IN ('com.google.android.apps.messaging', 'com.groupme.android')
           ORDER BY occurred_at_utc DESC, id DESC""",
        (cutoff_utc,),
    ).fetchall()

    items: list[dict] = []
    seen_funnel: set[tuple[str, str, str]] = set()
    deduped_vs_sms = 0
    noise_filtered = 0

    for r in rows:
        raw = parse_raw(r["raw"])
        pkg = str(raw.get("package") or "")
        raw_title = (r["title"] or "").strip()
        raw_body = (r["body"] or "").strip()
        if classify_messaging_notif_noise(raw_title, raw_body) is not None:
            noise_filtered += 1
            continue
        occ_dt = parse_utc(r["occurred_at_utc"])
        if occ_dt is None:
            continue
        if pkg == "com.google.android.apps.messaging" and matches_canonical_sms(
            occ_dt, raw_title, raw_body, sms_index,
        ):
            deduped_vs_sms += 1
            continue

        thread_label = clean_line(raw_title, 140) or ("GroupMe" if pkg == "com.groupme.android" else "Unknown thread")
        notif_norm = norm_notif_preview(raw_body)
        fkey = (pkg, thread_label.casefold(), notif_norm)
        if fkey in seen_funnel:
            continue
        seen_funnel.add(fkey)

        is_group = "," in thread_label
        items.append({
            "event_id": int(r["id"]),
            "app": "GroupMe" if pkg == "com.groupme.android" else "Messages",
            "package": pkg,
            "thread_label": thread_label,
            "sender": None if is_group else thread_label,
            "is_group": is_group,
            "occurred_at_utc": r["occurred_at_utc"],
            "local_time": fmt_local_time(occ_dt),
            "body": clean_line(raw_body, 260),
            "source_class": "notification_preview",
            "reply_status": "unknown_inbound_only",
            "pillar": _resolve_event_pillar(
                r, source="notification", title=r["title"], body=raw_body, raw=raw,
                channel="notification", default_if_none="faith_people",
            ),
        })
        if len(items) >= MAX_MESSAGE_NOTIFS:
            break

    return items, "ok", deduped_vs_sms, noise_filtered


def load_email_section(con: sqlite3.Connection, now: datetime,
                       window_hours: int = EMAIL_WINDOW_HOURS) -> tuple[dict, dict]:
    newest_row = con.execute(
        "SELECT MAX(occurred_at_utc) FROM event WHERE source = 'email' AND source_store = 'gmail'"
    ).fetchone()[0]
    sh = con.execute(
        "SELECT checked_at, staleness_seconds FROM source_health WHERE source = 'email' ORDER BY id LIMIT 1"
    ).fetchone()
    checked_dt = parse_utc(sh["checked_at"]) if sh else None
    age_s = max(0, int((now - checked_dt).total_seconds())) if checked_dt else None
    stale = age_s is None or age_s > STALE_EMAIL_S

    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    cutoff_utc = iso_utc(now - timedelta(hours=window_hours))
    rows = con.execute(
        f"""SELECT id, occurred_at_utc, title, summary, body, raw{p_sel}
           FROM event
           WHERE source = 'email' AND source_store = 'gmail' AND ignored_at IS NULL
             AND occurred_at_utc >= ?
           ORDER BY occurred_at_utc DESC, id DESC""",
        (cutoff_utc,),
    ).fetchall()

    actionable, newsletters = [], []
    junk_count = 0
    for r in rows:
        raw = parse_raw(r["raw"])
        sender = clean_line(raw.get("from") or "", 140)
        subject = clean_line(r["title"] or r["summary"] or "", 180)
        cls = classify_email(sender, subject)
        if cls == "junk":
            junk_count += 1
            continue
        occ_dt = parse_utc(r["occurred_at_utc"])
        item = {
            "event_id": int(r["id"]),
            "from": sender,
            "subject": subject,
            "occurred_at_utc": r["occurred_at_utc"],
            "local_time": fmt_local_time(occ_dt) if occ_dt else r["occurred_at_utc"],
            "snippet": clean_line(r["body"] or r["summary"], 260),
            "is_school_relay": bool(SCHOOL_DOMAIN_RE.search(sender)),
            "pillar": _resolve_event_pillar(
                r, source="email", title=r["title"], summary=r["summary"], body=r["body"], raw=raw, channel="email",
                default_if_none="faith_people" if cls == "school_newsletter" else None,
            ),
        }
        if cls == "school_newsletter":
            if len(newsletters) < MAX_SCHOOL_NEWSLETTERS:
                newsletters.append(item)
        else:
            if len(actionable) < MAX_ACTIONABLE_EMAIL:
                actionable.append(item)

    status = "missing" if newest_row is None else ("stale" if stale else "ok")
    cov = {"status": status, "last_at_utc": sh["checked_at"] if sh else newest_row,
           "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
           "note": f"{len(actionable)} actionable, {len(newsletters)} school newsletter(s), {junk_count} junk filtered"}
    sec = {
        "status": status,
        "window_hours": window_hours,
        "newest_at_utc": newest_row,
        "stale": stale,
        "actionable": actionable,
        "school_newsletters": newsletters,
        "filtered_junk_count": junk_count,
    }
    return sec, cov


def load_ledger_section(con: sqlite3.Connection, now: datetime, local_today: date,
                        answers_sec: dict) -> tuple[dict, dict]:
    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    rows = con.execute(
        f"""SELECT id, occurred_at_utc, title, summary, body, raw{p_sel}
           FROM event
           WHERE source = 'ledger' AND ignored_at IS NULL
           ORDER BY occurred_at_utc ASC, id ASC"""
    ).fetchall()

    newest_row = con.execute("SELECT MAX(occurred_at_utc) FROM event WHERE source = 'ledger'").fetchone()[0]
    newest_dt = parse_utc(newest_row)
    age_s = max(0, int((now - newest_dt).total_seconds())) if newest_dt else None
    stale = age_s is None or age_s > STALE_LEDGER_S

    # Pre-index active suppression answers (`done`, `wrong`, active `not_yet`)
    suppress_pool: list[tuple[dict, frozenset[str]]] = []
    for bucket in ("done", "wrong", "not_yet_active"):
        for a in answers_sec.get(bucket) or []:
            ws = reasks.words(a.get("prompt") or "", a.get("quote") or "")
            if ws:
                suppress_pool.append((a, ws))

    open_count = 0
    open_by_pillar = {slug: 0 for slug in pillar_mod.PILLAR_ORDER} | {"unclassified": 0}
    grouped: dict[str, dict] = {}
    for r in rows:
        raw = parse_raw(r["raw"])
        if raw.get("upstream_kind") != "ledger_open_item":
            continue
        open_count += 1
        text = clean_line(r["body"] or r["title"] or r["summary"], 240)
        lp = _resolve_event_pillar(r, source="ledger", title=r["title"], summary=r["summary"], body=r["body"], raw=raw)
        open_by_pillar[lp if lp in pillar_mod.PILLAR_SLUGS else "unclassified"] += 1
        sig = norm_ledger_sig(text)
        if not sig:
            continue
        day_str = (r["occurred_at_utc"] or "")[:10]
        rec = grouped.get(sig)
        if rec is None:
            grouped[sig] = {"sig": sig, "dates": {day_str}, "first_seen": day_str,
                            "last_seen": day_str, "sample": text, "pillar": lp}
        else:
            rec["dates"].add(day_str)
            if day_str < rec["first_seen"]:
                rec["first_seen"] = day_str
            if day_str >= rec["last_seen"]:
                rec["last_seen"] = day_str
                rec["sample"] = text
                if lp is not None:
                    rec["pillar"] = lp

    recurring, gated_weekly, suppressed = [], [], []
    for rec in grouped.values():
        times = len(rec["dates"])
        if times < 2:
            continue
        try:
            age_days = (local_today - date.fromisoformat(rec["first_seen"])).days
        except ValueError:
            age_days = 0
        entry = {
            "signature": rec["sig"],
            "sample": rec["sample"],
            "times_surfaced": times,
            "first_seen": rec["first_seen"],
            "last_seen": rec["last_seen"],
            "age_days": max(0, age_days),
            "pillar": rec.get("pillar"),
        }
        hit = matches_answer(rec["sample"], suppress_pool)
        if hit is not None:
            entry["suppressed_by"] = {"ask_id": hit.get("ask_id"), "state": hit.get("state"),
                                      "answered_date": hit.get("answered_date")}
            suppressed.append(entry)
        elif is_weekly_only_loop(rec["sig"]):
            gated_weekly.append(entry)
        else:
            recurring.append(entry)

    sort_key = lambda x: (-x["times_surfaced"], -x["age_days"], x["signature"])
    recurring.sort(key=sort_key)
    gated_weekly.sort(key=sort_key)
    suppressed.sort(key=sort_key)

    status = "missing" if newest_row is None else ("stale" if stale else "ok")
    cov = {"status": status, "last_at_utc": newest_row,
           "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
           "note": f"{open_count} open boxes, {len(recurring)} recurring loops, {len(suppressed)} suppressed by answers"}
    sec = {
        "status": status,
        "open_count": open_count,
        "open_by_pillar": open_by_pillar,
        "recurring": recurring[:MAX_RECURRING_LOOPS],
        "gated_weekly": gated_weekly[:6],
        "suppressed_by_answers": suppressed[:12],
    }
    return sec, cov


def load_notifications_section(con: sqlite3.Connection, now: datetime,
                               window_hours: int = NOTIF_WINDOW_HOURS) -> tuple[dict, dict]:
    newest_row = con.execute(
        "SELECT MAX(occurred_at_utc) FROM event WHERE source = 'notification' AND source_store = 'funnel'"
    ).fetchone()[0]
    newest_dt = parse_utc(newest_row)
    age_s = max(0, int((now - newest_dt).total_seconds())) if newest_dt else None
    stale = age_s is None or age_s > STALE_NOTIF_S

    if newest_row is None:
        cov = {"status": "missing", "last_at_utc": None, "age_minutes": None, "note": "no notification rows"}
        return {"status": "missing", "newest_at_utc": None, "stale": True, "actionable": []}, cov
    if stale:
        cov = {"status": "stale", "last_at_utc": newest_row,
               "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
               "note": "notification funnel stale (>6h); omitted from current actionable items"}
        return {"status": "stale", "newest_at_utc": newest_row, "stale": True, "actionable": []}, cov

    has_p = _has_column(con, "event", "pillar")
    p_sel = ", pillar" if has_p else ""
    cutoff_utc = iso_utc(now - timedelta(hours=window_hours))
    rows = con.execute(
        f"""SELECT id, occurred_at_utc, title, body, tier, raw{p_sel}
           FROM event
           WHERE source = 'notification' AND source_store = 'funnel' AND ignored_at IS NULL
             AND tier = 'now' AND occurred_at_utc >= ?
             AND COALESCE(json_extract(raw, '$.package'), '') NOT IN ('com.google.android.apps.messaging', 'com.groupme.android')
           ORDER BY occurred_at_utc DESC, id DESC
           LIMIT ?""",
        (cutoff_utc, MAX_NOTIFICATIONS),
    ).fetchall()
    items = []
    for r in rows:
        raw = parse_raw(r["raw"])
        occ_dt = parse_utc(r["occurred_at_utc"])
        items.append({
            "event_id": int(r["id"]),
            "app": clean_line(raw.get("app_name") or raw.get("package") or "", 60),
            "title": clean_line(r["title"], 140),
            "body": clean_line(r["body"], 200),
            "occurred_at_utc": r["occurred_at_utc"],
            "local_time": fmt_local_time(occ_dt) if occ_dt else r["occurred_at_utc"],
            "pillar": _resolve_event_pillar(
                r, source="notification", title=r["title"], body=r["body"], raw=raw, channel="system",
            ),
        })
    cov = {"status": "ok", "last_at_utc": newest_row,
           "age_minutes": round(age_s / 60, 1) if age_s is not None else None,
           "note": f"{len(items)} high-tier notification(s) in last {window_hours}h"}
    return {"status": "ok", "newest_at_utc": newest_row, "stale": False, "actionable": items}, cov


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_loopback_meals_url(raw: str | None) -> str:
    """Allow strictly loopback http:// URLs for the local meal-manager API (W-100)."""
    s = str(raw or "").strip().rstrip("/")
    if not s:
        raise ValueError("meals URL is empty")
    parsed = urlparse(s)
    if parsed.scheme != "http" or not parsed.hostname:
        raise ValueError("meals URL must be loopback http://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("meals URL must not carry credentials")
    host = parsed.hostname.strip().lower()
    if host != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("meals URL host is not loopback") from None
        if not ip.is_loopback:
            raise ValueError("meals URL host is not loopback")
    return s


def fetch_meals_week(meals_url: str, start: str | None = None,
                     timeout: float = MEALS_HTTP_TIMEOUT_S) -> dict:
    """Fetch GET /api/week from the local meal-manager server (loopback only, no redirects/proxies)."""
    base = check_loopback_meals_url(meals_url)
    url = f"{base}/api/week" + (f"?start={urlquote(start)}" if start else "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        if getattr(resp, "status", 200) != 200:
            raise ValueError(f"meal app returned HTTP {getattr(resp, 'status', '?')}")
        data = json.loads(resp.read(1_000_000).decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("days"), list):
        raise ValueError("meal app returned unexpected JSON shape")
    return data


def load_meals_section(meals_url: str | None, now: datetime, local_today: date,
                       *, fetcher=None) -> tuple[dict, dict]:
    """Read this week's dinner plan from meals.example.com (loopback HTTP, read-only, W-100)."""
    empty_sec = {
        "status": "unreachable",
        "source": "meals.example.com",
        "app_url": MEALS_PUBLIC_URL,
        "week_start": None,
        "week_end": None,
        "title": None,
        "planned_count": 0,
        "total_days": 0,
        "today": None,
        "tomorrow": None,
        "days": [],
        "unpicked_days": [],
    }
    if fetcher is None and (not meals_url or str(meals_url).strip().lower() in ("none", "off")):
        cov = {"status": "missing", "last_at_utc": None, "age_minutes": None,
               "note": "meals.example.com disabled or unset"}
        return {**empty_sec, "status": "missing"}, cov
    try:
        raw = fetcher(local_today.isoformat()) if fetcher is not None else fetch_meals_week(str(meals_url))
    except (ValueError, OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        cov = {"status": "unreachable", "last_at_utc": None, "age_minutes": None,
               "note": f"meals.example.com unreachable ({type(exc).__name__})"}
        return empty_sec, cov

    today_str = local_today.isoformat()
    tomorrow_str = (local_today + timedelta(days=1)).isoformat()
    norm_days: list[dict] = []
    for d in raw.get("days") or []:
        if not isinstance(d, dict) or not isinstance(d.get("date"), str):
            continue
        day_str = d["date"]
        meal = d.get("meal") if isinstance(d.get("meal"), dict) else None
        free_text = clean_line(d.get("text"), 120)
        dinner = clean_line(meal.get("full") if meal else free_text, 160)
        load_obj = d.get("load") if isinstance(d.get("load"), dict) else {}
        norm_days.append({
            "date": day_str,
            "weekday": clean_line(d.get("weekday"), 12),
            "weekday_long": clean_line(d.get("weekday_long"), 24),
            "is_today": day_str == today_str,
            "is_past": day_str < today_str,
            "picked": bool(dinner),
            "dinner": dinner or None,
            "name": clean_line((meal.get("name") if meal else None) or free_text, 120) or None,
            "sides": clean_line(meal.get("sides") if meal else "", 120),
            "kind": meal.get("kind") if meal else None,
            "effort": meal.get("effort") if meal else None,
            "minutes": meal.get("minutes") if meal else None,
            "note": clean_line(d.get("note"), 160),
            "evening_load": str(load_obj.get("level") or "open"),
            "warn": clean_line(d.get("warn"), 160) or None,
            "pillar": "life_ops",
        })

    planned_count = sum(1 for d in norm_days if d["picked"])
    today_item = next((d for d in norm_days if d["date"] == today_str), None)
    tomorrow_item = next((d for d in norm_days if d["date"] == tomorrow_str), None)
    unpicked_days = [d["date"] for d in norm_days if not d["picked"] and not d["is_past"]]
    title = clean_line(raw.get("title"), 60) or None
    cov = {
        "status": "ok",
        "last_at_utc": iso_utc(now),
        "age_minutes": 0.0,
        "note": f"{planned_count}/{len(norm_days)} dinners planned for {title or 'current week'} (meals.example.com)",
    }
    sec = {
        "status": "ok",
        "source": "meals.example.com",
        "app_url": MEALS_PUBLIC_URL,
        "week_start": raw.get("start"),
        "week_end": raw.get("end"),
        "title": title,
        "planned_count": planned_count,
        "total_days": len(norm_days),
        "today": today_item,
        "tomorrow": tomorrow_item,
        "days": norm_days,
        "unpicked_days": unpicked_days,
    }
    return sec, cov


# --------------------------------------------------------------------------- #
# assembly & atomic write
# --------------------------------------------------------------------------- #
def build_pillars_rollup(cal_sec: dict, sms_sec: dict, email_sec: dict,
                         ledger_sec: dict, notif_sec: dict) -> dict:
    """Aggregate deterministic 5-pillar counts across every source in the bundle (W-96)."""
    keys = [*pillar_mod.PILLAR_ORDER, "unclassified"]
    counts = {
        k: {
            "calendar_today": 0,
            "calendar_upcoming": 0,
            "sms_awaiting": 0,
            "sms_photos": 0,
            "sms_message_notifications": 0,
            "email_actionable": 0,
            "school_newsletters": 0,
            "ledger_recurring": 0,
            "notifications": 0,
            "total": 0,
        }
        for k in keys
    }

    def bump(items: list[dict], field: str) -> None:
        for it in items:
            p = it.get("pillar")
            k = p if p in pillar_mod.PILLAR_SLUGS else "unclassified"
            counts[k][field] += 1
            counts[k]["total"] += 1

    bump(cal_sec.get("today") or [], "calendar_today")
    bump(cal_sec.get("upcoming") or [], "calendar_upcoming")
    bump(sms_sec.get("awaiting_reply") or [], "sms_awaiting")
    bump(sms_sec.get("photo_threads") or [], "sms_photos")
    bump(sms_sec.get("message_notifications") or [], "sms_message_notifications")
    bump(email_sec.get("actionable") or [], "email_actionable")
    bump(email_sec.get("school_newsletters") or [], "school_newsletters")
    bump(ledger_sec.get("recurring") or [], "ledger_recurring")
    bump(notif_sec.get("actionable") or [], "notifications")

    quiet = [slug for slug in pillar_mod.PILLAR_ORDER if counts[slug]["total"] == 0]
    return {
        "order": list(pillar_mod.PILLAR_ORDER),
        "labels": {p["slug"]: p["label"] for p in pillar_mod.PILLARS},
        "counts": counts,
        "quiet_pillars": quiet,
    }


def build_context(db_path: Path, weather_path: Path, answers_path: Path, now: datetime,
                  meals_url: str | None = DEFAULT_MEALS_URL, *, meals_fetcher=None) -> dict:
    con = open_ro(db_path)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        loc_now = now.astimezone(LOCAL_TZ)
        local_today = loc_now.date()

        answers_sec, answers_cov = load_answers_section(answers_path, local_today)
        weather_sec, weather_cov = load_weather_section(weather_path, now)
        meals_sec, meals_cov = load_meals_section(meals_url, now, local_today, fetcher=meals_fetcher)
        cal_sec, cal_cov = load_calendar_section(con, now, local_today)
        sms_sec, sms_cov = load_sms_section(con, now)
        email_sec, email_cov = load_email_section(con, now)
        ledger_sec, ledger_cov = load_ledger_section(con, now, local_today, answers_sec)
        notif_sec, notif_cov = load_notifications_section(con, now)
    finally:
        con.close()

    sources_cov = {
        "weather": weather_cov,
        "meals": meals_cov,
        "calendar": cal_cov,
        "sms": sms_cov,
        "email": email_cov,
        "ledger": ledger_cov,
        "notification": notif_cov,
        "answers": answers_cov,
    }
    stale_sources = sorted(k for k, v in sources_cov.items() if v.get("status") != "ok")
    pillars_rollup = build_pillars_rollup(cal_sec, sms_sec, email_sec, ledger_sec, notif_sec)

    return {
        "v": RECORD_VERSION,
        "generated_at_utc": iso_utc(now),
        "local_date": local_today.isoformat(),
        "local_time": fmt_local_time(now),
        "timezone": "America/Chicago",
        "read_model": {
            "built_at_utc": meta.get("built_at"),
            "schema_sha256": meta.get("schema_sha256"),
        },
        "coverage": {
            "stale_sources": stale_sources,
            "sources": sources_cov,
        },
        "pillars": pillars_rollup,
        "weather": weather_sec,
        "meals": meals_sec,
        "calendar": cal_sec,
        "sms": sms_sec,
        "email": email_sec,
        "ledger": ledger_sec,
        "notifications": notif_sec,
        "answers": answers_sec,
    }


def status_for(doc: dict) -> dict:
    """Counts-only status summary (ZERO personal text, subjects, bodies, or names)."""
    p_totals = {
        k: int(v.get("total") or 0)
        for k, v in ((doc.get("pillars") or {}).get("counts") or {}).items()
    }
    meals = doc.get("meals") or {}
    today_meal = meals.get("today") if isinstance(meals.get("today"), dict) else None
    return {
        "v": RECORD_VERSION,
        "generated_at_utc": doc["generated_at_utc"],
        "local_date": doc["local_date"],
        "read_model_built_at_utc": doc["read_model"].get("built_at_utc"),
        "stale_sources": doc["coverage"]["stale_sources"],
        "by_pillar": p_totals,
        "counts": {
            "calendar_today": len(doc["calendar"]["today"]),
            "calendar_upcoming": len(doc["calendar"]["upcoming"]),
            "calendar_conflicts": len(doc["calendar"]["conflicts"]),
            "sms_awaiting_reply": len(doc["sms"]["awaiting_reply"]),
            "sms_photo_threads": len(doc["sms"]["photo_threads"]),
            "sms_automated_notices": len(doc["sms"]["automated_notices"]),
            "sms_deduped_dropped": doc["sms"]["deduped_dropped"],
            "sms_message_notifications": len(doc["sms"].get("message_notifications") or []),
            "sms_message_notifications_deduped": int(doc["sms"].get("message_notifications_deduped_against_sms") or 0),
            "sms_message_notifications_noise": int(doc["sms"].get("message_notifications_filtered_noise") or 0),
            "email_actionable": len(doc["email"]["actionable"]),
            "email_school_newsletters": len(doc["email"]["school_newsletters"]),
            "email_junk_filtered": doc["email"]["filtered_junk_count"],
            "ledger_open": doc["ledger"]["open_count"],
            "ledger_recurring": len(doc["ledger"]["recurring"]),
            "ledger_gated_weekly": len(doc["ledger"]["gated_weekly"]),
            "ledger_suppressed_by_answers": len(doc["ledger"]["suppressed_by_answers"]),
            "notifications_actionable": len(doc["notifications"]["actionable"]),
            "answers_done": len(doc["answers"]["done"]),
            "answers_wrong": len(doc["answers"]["wrong"]),
            "answers_not_yet_active": len(doc["answers"]["not_yet_active"]),
            "meals_planned": int(meals.get("planned_count") or 0),
            "meals_today_picked": bool(today_meal and today_meal.get("picked")),
        },
    }


def status_path_for(out_path: Path) -> Path:
    if out_path.name == DEFAULT_OUT.name:
        return out_path.with_name(STATUS_NAME)
    return out_path.with_name(out_path.name + ".status")


def write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run(db_path: Path = DEFAULT_DB, weather_path: Path = DEFAULT_WEATHER_DB,
        answers_path: Path = DEFAULT_ANSWERS, out_path: Path = DEFAULT_OUT,
        *, meals_url: str | None = DEFAULT_MEALS_URL, meals_fetcher=None,
        now=utc_now, log=print) -> int:
    if not Path(db_path).is_file():
        log(f"debrief_context: read model missing ({Path(db_path).name})")
        return EXIT_SOURCE
    try:
        doc = build_context(
            Path(db_path), Path(weather_path), Path(answers_path), now(),
            meals_url=meals_url, meals_fetcher=meals_fetcher,
        )
    except sqlite3.Error as exc:
        log(f"debrief_context: read model error ({type(exc).__name__})")
        return EXIT_SOURCE
    st = status_for(doc)
    try:
        write_atomic(Path(out_path), doc)
        write_atomic(status_path_for(Path(out_path)), st)
    except OSError as exc:
        log(f"debrief_context: write failed ({type(exc).__name__})")
        return EXIT_FS
    c = st["counts"]
    log(
        f"debrief_context: ok date={st['local_date']} stale={st['stale_sources']} "
        f"cal={c['calendar_today']}+{c['calendar_upcoming']}(conflicts={c['calendar_conflicts']}) "
        f"sms={c['sms_awaiting_reply']}(photos={c['sms_photo_threads']},dupes={c['sms_deduped_dropped']}) "
        f"msg_notifs={c['sms_message_notifications']}(deduped={c['sms_message_notifications_deduped']},noise={c['sms_message_notifications_noise']}) "
        f"mail={c['email_actionable']}(school={c['email_school_newsletters']},junk={c['email_junk_filtered']}) "
        f"ledger={c['ledger_open']}(rec={c['ledger_recurring']},suppressed={c['ledger_suppressed_by_answers']}) "
        f"notif={c['notifications_actionable']} meals={c['meals_planned']}(today={int(c['meals_today_picked'])})"
    )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=str(DEFAULT_DB), help="readmodel/lifeos.db (read-only)")
    p.add_argument("--weather-db", default=str(DEFAULT_WEATHER_DB), help="readmodel/weather.db (read-only)")
    p.add_argument("--answers", default=str(DEFAULT_ANSWERS), help="readmodel/answers_current.json (read-only)")
    p.add_argument("--meals-url", default=DEFAULT_MEALS_URL,
                   help="loopback URL for meals.example.com API (default: http://127.0.0.1:8720; 'none' to disable)")
    p.add_argument("--out", default=str(DEFAULT_OUT), help="output JSON path (gitignored)")
    args = p.parse_args(argv)
    return run(Path(args.db), Path(args.weather_db), Path(args.answers), Path(args.out),
               meals_url=args.meals_url)


if __name__ == "__main__":
    raise SystemExit(main())
