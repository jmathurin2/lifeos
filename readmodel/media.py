#!/usr/bin/env python3
"""Curated 5-pillar Watch & Listen shelf (YouTube + Podcasts + Nightly Discovery + Engage, W-103).

WHY THIS FILE EXISTS
====================
YouTube's home feed, Shorts shelf, and autoplay turn intentional learning and bedtime
listening into doomscrolling. This module curates a finite, calm shelf aligned to Jonathan's
5 canonical life pillars (`faith_people`, `health`, `career`, `creative_learning`, `life_ops`)
from:
  1. Trusted YouTube channels (public Atom RSS feeds)
  2. Manually saved YouTube links ("Save link" inbox)
  3. Homelab frontier-watch YouTube findings already cached in `readmodel/capabilities.json`
  4. Engage podcast episodes (`http://127.0.0.1:8899/api/podcasts` + `/api/timeline`, read-only)
  5. Nightly interest + goal-expounding discovery across YouTube & Podcasts (local LLM generates
     zero-PII topic queries from existing interests & underserved pillars; strips Shorts/clickbait;
     tags calm `bedtime_fit` items; pre-warms `.m4a` audio overnight)

THE RULES IT KEEPS
==================
  * LOCAL MODEL ONLY: LLM curation & discovery query synthesis reuse `asks.check_llm_url`,
    `asks.llm_healthy`, and `asks.llm_chat` (never cloud, never modifying `asks.py`).
  * ZERO PERSONAL DATA OFF-BOX: Reads only media state under `readmodel/media/`, `capabilities.json`,
    and loopback Engage show/episode metadata (never opens `lifeos.db`, `.env`, `~/.hermes/`,
    or `/vault`). Every outbound search query is scrubbed through `sanitize_discovery_query()`.
  * NO SHORTS, NO AUTOPLAY, NO CLICKBAIT THUMBNAILS: `/shorts/`, `#shorts`, and items
    under `MIN_DURATION_SECONDS` (120 s) are stripped hard. Active picks are capped at
    `PER_PILLAR_LIMIT` (4) per pillar.
  * ALL STATE UNDER `readmodel/media/` (gitignored): Atomic temp-file + `os.replace` writes
    under `.media.lock`, leaving `api/main.py`'s 5-writable-SQLite-handle pin intact.
  * CANONICAL UTC STAMPS: Every stored/emitted timestamp is `YYYY-MM-DDTHH:MM:SSZ`.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import asks  # noqa: E402
import pillars as pillar_mod  # noqa: E402

DEFAULT_MEDIA_DIR = HERE / "media"
SEED_CHANNELS_PATH = HERE / "media_seed_channels.json"
DEFAULT_CAPABILITIES_PATH = HERE / "capabilities.json"
LOCK_NAME = ".media.lock"
STATUS_NAME = "media.status"

DEFAULT_YTDLP = os.environ.get("LIFEOS_YTDLP_BIN", "/home/user/.local/bin/yt-dlp")
DEFAULT_FFMPEG = os.environ.get("LIFEOS_FFMPEG_BIN", "/usr/bin/ffmpeg")
DEFAULT_ENGAGE_API = os.environ.get("LIFEOS_ENGAGE_API", "http://127.0.0.1:8899")
ENGAGE_APP_URL = "https://engage.example.com/"

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PODCAST_ID_RE = re.compile(r"^pod_[0-9a-f]{16}$")
MEDIA_ID_RE = re.compile(r"^(?:[A-Za-z0-9_-]{11}|pod_[0-9a-f]{16})$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

MIN_DURATION_SECONDS = 120
MAX_DISCOVERY_DURATION_SECONDS = 5400
BEDTIME_MIN_SECONDS = 180
BEDTIME_MAX_SECONDS = 2400
PER_PILLAR_LIMIT = 4
MAX_INBOX_ITEMS = 12
MAX_DOWNLOAD_CACHE_BYTES = 1_500_000_000
MAX_PODCAST_BYTES = 150_000_000
WATCHED_BLOB_TTL_SECONDS = 24 * 3600
MAX_BLOB_AGE_SECONDS = 7 * 24 * 3600
MEDIA_STALE_SECONDS = 14 * 3600
DISCOVERY_INTERVAL_SECONDS = 10 * 3600
MAX_BEDTIME_PREWARM = 4
MAX_PROBES_PER_RUN = 25
MAX_TAKEAWAY_CHARS = 280
MAX_WHY_CHARS = 140
MAX_PROMPT_CHARS = 110
MAX_TITLE_CHARS = 160
MAX_REASON_CHARS = 90
PROMPT_VERSION = 2

DURATION_BUCKETS = ("quick", "standard", "deep")
MEDIA_STATES = ("watched", "dismissed", "unwatched")
DOWNLOAD_KINDS = ("video", "audio")
MEDIA_KINDS = ("youtube", "podcast")
ALLOWED_RSS_HOSTS = frozenset({"www.youtube.com", "youtube.com", "m.youtube.com"})
ALLOWED_ITUNES_HOSTS = frozenset({"itunes.apple.com"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

PILLAR_GOAL_AREAS: dict[str, dict[str, Any]] = {
    "faith_people": {
        "label": "Faith & People",
        "goals": ["Spiritual growth & Scripture study", "Intentional marriage & fatherhood", "Encouraging & uplifting others"],
    },
    "health": {
        "label": "Health",
        "goals": ["Strength training & ortho mobility", "Sleep quality & nervous-system recovery", "Sustainable nutrition & energy"],
    },
    "career": {
        "label": "Career",
        "goals": ["Software & platform engineering", "ServiceNow & enterprise architecture", "Reliable local AI agents & leadership"],
    },
    "creative_learning": {
        "label": "Creative & Learning",
        "goals": ["Comprehensible French (français) listening", "Guitar, songwriting, rhythm & music theory", "Creative craft & curiosity"],
    },
    "life_ops": {
        "label": "Life Ops",
        "goals": ["Self-hosted homelab (Linux, Docker, Caddy, Tailscale, backups)", "Calm household organization", "Personal finance & stewardship"],
    },
}

DEFAULT_DISCOVERY_QUERIES: tuple[dict[str, str], ...] = (
    {"pillar": "faith_people", "kind": "youtube", "query": "bibleproject wisdom reflection", "rationale": "Grounded scripture reflection for quiet study"},
    {"pillar": "faith_people", "kind": "podcast", "query": "christian marriage fatherhood encouragement podcast", "rationale": "Practical spiritual and family encouragement before bed"},
    {"pillar": "health", "kind": "youtube", "query": "joint mobility longevity daily routine", "rationale": "Practical strength and ortho-friendly movement"},
    {"pillar": "health", "kind": "podcast", "query": "sleep recovery parasympathetic evening habits", "rationale": "Calm sleep hygiene and recovery science for evening listening"},
    {"pillar": "career", "kind": "youtube", "query": "software architecture distributed systems trade offs", "rationale": "Deepens core systems engineering judgment"},
    {"pillar": "career", "kind": "podcast", "query": "staff software engineer leadership calm architecture", "rationale": "Audio reflection on engineering leadership"},
    {"pillar": "creative_learning", "kind": "youtube", "query": "acoustic guitar chord progressions explained", "rationale": "Builds harmonic ear for songwriting practice"},
    {"pillar": "creative_learning", "kind": "podcast", "query": "comprehensible french evening story intermediate", "rationale": "Gentle French listening before sleep"},
    {"pillar": "life_ops", "kind": "youtube", "query": "homelab backup strategy simple linux", "rationale": "Strengthens resilient self-hosting habits"},
    {"pillar": "life_ops", "kind": "podcast", "query": "personal finance calm stewardship index investing", "rationale": "Steady financial clarity without hype"},
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
_SHORTS_HINT_RE = re.compile(r"(?:#shorts?\b|/shorts/)", re.I)
_CLICKBAIT_RE = re.compile(
    r"(?:\byou won'?t believe\b|\bgone wrong\b|\bmust watch\b|\bshocking\b|"
    r"\bbreaking news\b|\breacts to\b|\b1000x\b|\bexposed!\b)",
    re.I,
)
_LOW_SIGNAL_DARK_RE = re.compile(
    r"(?:\bcreepypasta\b|\bhorror stor(?:y|ies)\b|\bscary stor(?:y|ies)\b|\bgore\b|"
    r"\btrue crime murder\b|\brage\s*bait\b)",
    re.I,
)
_WORKOUT_VISUAL_RE = re.compile(
    r"(?:\bworkout\b|\bhiit\b|\bdeadlift\b|\bsquat\b|\bstretch(?:ing)?\s+routine\b|"
    r"\bmobility\s+flow\b|\bcode\s+along\b|\btutorial\b|\bstep-by-step\s+setup\b)",
    re.I,
)
_BEDTIME_POSITIVE_RE = re.compile(
    r"(?:\bsleep\b|\bevening\b|\brest\b|\bcalm\b|\breflection\b|\bdevotional\b|\bscripture\b|"
    r"\bfrench\b|\bfran[çc]ais\b|\bstory\b|\bmusic\s+theory\b|\bharmony\b|\bwisdom\b|\bpsalm\b|"
    r"\bstewardship\b|\bphilosophy\b|\bleadership\b|\barchitecture\b)",
    re.I,
)
_PII_QUERY_RE = re.compile(
    r"(?:@|https?://|[/\\]|[\"']|\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b|"
    r"\d{4,}|\b(?:ssn|password|secret|token|address|street|phone|email|zip\s*code)\b)",
    re.I,
)
_SAFE_QUERY_CHARS_RE = re.compile(r"[^A-Za-z0-9À-ÿ '+-]")

CURATION_SYSTEM_PROMPT = """You are curating a calm, anti-doomscroll Watch & Listen shelf for one user's 5 life-goal pillars.
Evaluate each candidate YouTube video or Podcast episode from its metadata ONLY.

Closed pillar slugs (use ONLY one of these 5 strings):
  "faith_people"       spiritual growth, Bible/theology, marriage, parenting, encouragement, uplifting others
  "health"             strength training, ortho/joint mobility, sleep, nutrition, physical energy
  "career"             software engineering, ServiceNow/enterprise architecture, AI tooling, engineering leadership
  "creative_learning"  learning French, guitar/songwriting/music theory, creative craft, deliberate learning
  "life_ops"           homelab, Linux/self-hosting, personal finance, household organization & maintenance

Anti-doomscroll & Before-Bed rules:
  - Set "worth_watching": false for Shorts, hype/clickbait, drama/rage-bait, horror/creepypasta, or pure time-wasting fluff.
  - Set "worth_watching": true for genuinely educational, actionable, skill-building, or spiritually/relationally grounding content.
  - Set "bedtime_fit": true ONLY when duration is calm/wind-down length (roughly 3 to 40 minutes) AND it works eyes-closed / audio-first before sleep (podcasts, Scripture/wisdom reflections, gentle French stories, calm music/architecture/stewardship reflections). Set "bedtime_fit": false for intense workouts, stressful news, or screen-dependent coding/hardware tutorials.
  - "quality_score": integer 1..5 (5 = deeply actionable or timeless; 1 = low signal).
  - "why_it_matters": 1 concise, calm sentence (<= 130 chars) explaining what the viewer/listener gets.
  - "takeaway_prompt": 1 short reflection or action prompt (<= 100 chars) for afterwards.

Return JSON ONLY in this exact shape:
{"items":[{"video_id":"...","worth_watching":true,"bedtime_fit":false,"pillar":"health","quality_score":4,"why_it_matters":"...","takeaway_prompt":"..."}]}"""

DISCOVERY_SYSTEM_PROMPT = """You generate safe, non-personal search queries to expound on a listener's existing interests across their 5 life pillars and before-bed wind-down listening.

Rules (STRICT):
  - Output ONLY generic educational/topic search phrases (2 to 7 words each).
  - NEVER include any personal name, handle (@...), URL, phone number, address, email, or year/number sequence.
  - Produce up to 10 queries (up to 2 per pillar: mix of "youtube" and "podcast"), explicitly expounding on existing shows/topics AND strengthening any underserved pillars, including calm 5-35 min evening listening ideas.

Return JSON ONLY in this exact shape:
{"queries":[{"pillar":"creative_learning","kind":"podcast","query":"comprehensible french short stories","rationale":"Expands daily French listening for calm evenings"}]}"""


class MediaError(Exception):
    """Domain error with a safe category code and message (never personal text)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class MediaInputError(MediaError):
    pass


class MediaNotFoundError(MediaError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime | None = None) -> str:
    val = (dt or utc_now()).astimezone(timezone.utc)
    return val.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(stamp: Any) -> datetime | None:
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
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_utc(stamp: Any, fallback: datetime | None = None) -> str:
    dt = parse_utc(stamp)
    if dt is None:
        dt = fallback or utc_now()
    return iso_z(dt)


def clean_text(raw: Any, max_len: int) -> str:
    if not isinstance(raw, str):
        return ""
    s = _CTRL_RE.sub(" ", raw)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def duration_bucket_of(seconds: Any) -> str | None:
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
        return None
    if seconds <= 600:
        return "quick"
    if seconds <= 1500:
        return "standard"
    return "deep"


def media_kind_of(video_id: str) -> str:
    return "podcast" if PODCAST_ID_RE.fullmatch(video_id or "") else "youtube"


def make_podcast_id(source: str, unique_key: str) -> str:
    digest = hashlib.sha256(f"{source}:{unique_key}".encode("utf-8")).hexdigest()[:16]
    return f"pod_{digest}"


def sanitize_discovery_query(raw: Any) -> str | None:
    """Enforce strictly non-PII generic topic keywords (2..8 words, 4..60 chars)."""
    if not isinstance(raw, str):
        return None
    s = _CTRL_RE.sub(" ", raw).strip()
    if not s or _PII_QUERY_RE.search(s):
        return None
    s = _SAFE_QUERY_CHARS_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not (4 <= len(s) <= 60):
        return None
    words = s.split(" ")
    if not (2 <= len(words) <= 8):
        return None
    return s


def check_loopback_url(url: str) -> str:
    """Validate that an internal service URL (e.g., Engage) targets loopback only."""
    raw = (url or "").strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise MediaInputError("non_loopback_service", "Internal service URL must be loopback http://127.0.0.1 or localhost.")
    return raw


def _validate_podcast_audio_url(url: str, engage_api: str = DEFAULT_ENGAGE_API) -> str:
    """SSRF-safe validation for podcast audio URLs: loopback Engage `/api/audio/...` OR public HTTPS."""
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        raise MediaInputError("unsafe_audio_url", "Invalid podcast audio URL.")
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        raise MediaInputError("unsafe_audio_url", "Audio URL is missing a hostname.")

    engage_parsed = urlparse(check_loopback_url(engage_api))
    if (
        parsed.scheme == "http"
        and host == (engage_parsed.hostname or "").lower()
        and parsed.port == engage_parsed.port
        and parsed.path.startswith("/api/audio/")
    ):
        return raw

    if parsed.scheme != "https":
        raise MediaInputError("unsafe_audio_url", "External podcast audio URL must use HTTPS.")
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if not ip_literal.is_global:
            raise MediaInputError("unsafe_audio_url", "Blocked non-global IP podcast audio URL.")
        return raw

    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise MediaInputError("unsafe_audio_url", "Could not resolve podcast audio hostname.") from None
    if not infos:
        raise MediaInputError("unsafe_audio_url", "Podcast audio hostname resolved to no addresses.")
    for info in infos:
        addr_raw = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr_raw)
        except ValueError:
            raise MediaInputError("unsafe_audio_url", "Invalid resolved IP for podcast audio URL.") from None
        if not ip.is_global:
            raise MediaInputError("unsafe_audio_url", "Blocked private/loopback/non-global podcast audio destination.")
    return raw


def parse_youtube_video_url(raw: str) -> str:
    """Extract an 11-char YouTube video_id, explicitly rejecting Shorts and non-YouTube URLs."""
    s = (raw or "").strip()
    if not s:
        raise MediaInputError("invalid_youtube_url", "Provide a YouTube video URL.")
    if VIDEO_ID_RE.fullmatch(s):
        return s
    if "://" not in s and any(d in s.lower() for d in ("youtube.com", "youtu.be")):
        s = "https://" + s
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise MediaInputError("invalid_youtube_url", "Only http(s) YouTube URLs are accepted.")
    host = parsed.hostname.lower().strip(".")
    host_norm = host[4:] if host.startswith("www.") else host
    if host_norm not in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "youtube-nocookie.com"):
        raise MediaInputError("invalid_youtube_url", "URL host is not YouTube.")
    path = parsed.path or ""
    if "/shorts/" in path.lower() or path.lower().endswith("/shorts"):
        raise MediaInputError("shorts_blocked", "YouTube Shorts are blocked from the Watch shelf.")

    vid = ""
    if host_norm == "youtu.be":
        seg = path.strip("/").split("/")[0] if path.strip("/") else ""
        vid = seg
    elif path == "/watch" or path.startswith("/watch/"):
        qs = parse_qs(parsed.query)
        vid = (qs.get("v") or [""])[0]
    else:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("live", "embed", "v"):
            vid = parts[1]

    vid = vid.strip()
    if not VIDEO_ID_RE.fullmatch(vid):
        raise MediaInputError("invalid_youtube_url", "Could not extract a valid 11-character YouTube video id.")
    return vid


def embed_url_for(video_id: str) -> str:
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise MediaInputError("invalid_video_id", "Invalid video id.")
    return f"https://www.youtube-nocookie.com/embed/{video_id}?rel=0&modestbranding=1&playsinline=1&iv_load_policy=3"


def watch_url_for(video_id: str) -> str:
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise MediaInputError("invalid_video_id", "Invalid video id.")
    return f"https://www.youtube.com/watch?v={video_id}"


# --------------------------------------------------------------------------- #
# Atomic JSON storage & locking under readmodel/media/
# --------------------------------------------------------------------------- #
def _lock_path(media_dir: Path) -> Path:
    if media_dir.name == "media":
        return media_dir.parent / LOCK_NAME
    return media_dir / LOCK_NAME


@contextmanager
def media_lock(media_dir: Path):
    media_dir.mkdir(parents=True, exist_ok=True)
    lp = _lock_path(media_dir)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def ensure_channels(media_dir: Path, seed_path: Path = SEED_CHANNELS_PATH) -> list[dict[str, Any]]:
    """Return validated trusted channel list; initializes `channels.json` from seed if absent."""
    channels_path = media_dir / "channels.json"
    raw = _read_json(channels_path, None)
    if raw is None and seed_path.exists():
        raw = _read_json(seed_path, [])
        if isinstance(raw, list) and raw:
            valid_seed = _validate_channels_list(raw)
            _atomic_write_json(channels_path, valid_seed)
            return valid_seed
    if not isinstance(raw, list):
        return []
    return _validate_channels_list(raw)


def _validate_channels_list(raw: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("channel_id") or "").strip()
        pillar = pillar_mod.normalize_pillar(row.get("pillar"))
        if not CHANNEL_ID_RE.fullmatch(cid) or pillar is None or cid in seen:
            continue
        seen.add(cid)
        out.append({
            "channel_id": cid,
            "handle": clean_text(row.get("handle") or "", 64),
            "title": clean_text(row.get("title") or cid, 80) or cid,
            "pillar": pillar,
            "note": clean_text(row.get("note") or "", 120),
        })
    return out


# --------------------------------------------------------------------------- #
# HTTP openers (redirect-safe)
# --------------------------------------------------------------------------- #
class _YoutubeNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = (urlparse(newurl).hostname or "").lower().strip(".")
        if host not in ALLOWED_RSS_HOSTS:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _ItunesNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = (urlparse(newurl).hostname or "").lower().strip(".")
        if host not in ALLOWED_ITUNES_HOSTS:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_RSS_OPENER = urllib.request.build_opener(_YoutubeNoRedirect)
_ITUNES_OPENER = urllib.request.build_opener(_ItunesNoRedirect)
_LOOPBACK_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------------- #
# Channel resolution, RSS fetch, Engage read-only bridge & frontier YouTube
# --------------------------------------------------------------------------- #
def fetch_channel_rss(
    channel_id: str,
    *,
    opener: Any = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch and parse one YouTube channel's public Atom RSS feed, filtering out Shorts."""
    if not CHANNEL_ID_RE.fullmatch(channel_id):
        raise MediaInputError("invalid_channel_id", "Channel id must match UC... (24 chars).")
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "lifeos-media-curator/1.0", "Accept": "application/atom+xml,application/xml"},
    )
    use_opener = opener or _RSS_OPENER
    try:
        with use_opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                raise MediaError("rss_http_error", f"RSS returned HTTP {getattr(resp, 'status', 0)}")
            xml_bytes = resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise MediaError("rss_http_error", f"RSS returned HTTP {code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise MediaError("rss_network_error", f"RSS fetch failed ({type(exc).__name__})") from None

    return parse_atom_feed(xml_bytes, channel_id=channel_id)


def parse_atom_feed(xml_bytes: bytes, *, channel_id: str = "") -> list[dict[str, Any]]:
    """Parse YouTube Atom XML safely, stripping any Shorts links or titles."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise MediaError("rss_parse_error", "Malformed Atom RSS XML.") from None

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    feed_title = clean_text(root.findtext("atom:title", default="", namespaces=ns), 80)
    out: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns):
        vid = (entry.findtext("yt:videoId", default="", namespaces=ns) or "").strip()
        if not VIDEO_ID_RE.fullmatch(vid):
            continue
        link_el = entry.find("atom:link[@rel='alternate']", ns)
        href = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        if "/shorts/" in href.lower():
            continue
        title = clean_text(entry.findtext("atom:title", default="", namespaces=ns), MAX_TITLE_CHARS)
        if not title or _SHORTS_HINT_RE.search(title):
            continue
        author = clean_text(entry.findtext("atom:author/atom:name", default=feed_title, namespaces=ns), 80)
        cid = (entry.findtext("yt:channelId", default=channel_id, namespaces=ns) or channel_id).strip()
        pub = normalize_utc(entry.findtext("atom:published", default="", namespaces=ns))
        desc = clean_text(
            entry.findtext("media:group/media:description", default="", namespaces=ns),
            400,
        )
        out.append({
            "video_id": vid,
            "media_kind": "youtube",
            "title": title,
            "channel_id": cid if CHANNEL_ID_RE.fullmatch(cid) else channel_id,
            "channel_title": author or feed_title or cid,
            "published_at_utc": pub,
            "description": desc,
            "url": watch_url_for(vid),
            "origin": "rss",
        })
    return out


def load_frontier_youtube(capabilities_path: Path = DEFAULT_CAPABILITIES_PATH) -> list[dict[str, Any]]:
    """Read Homelab frontier-watch YouTube picks from `capabilities.json` (read-only, career pillar)."""
    raw = _read_json(capabilities_path, None)
    if isinstance(raw, dict):
        items = raw.get("items") or []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in items:
        if not isinstance(row, dict) or row.get("source") != "frontier":
            continue
        ev = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        url = str(ev.get("key") or row.get("id") or "").replace("frontier:", "", 1).strip()
        if "youtube.com" not in url.lower() and "youtu.be" not in url.lower():
            continue
        try:
            vid = parse_youtube_video_url(url)
        except MediaInputError:
            continue
        if vid in seen:
            continue
        seen.add(vid)
        title = clean_text(row.get("title") or row.get("name") or "", MAX_TITLE_CHARS)
        if not title or _SHORTS_HINT_RE.search(title):
            continue
        via = str(row.get("found_via") or "").strip()
        ch_title = via.split(":", 1)[1].strip() if via.lower().startswith("youtube:") else (via or "Frontier Watch")
        out.append({
            "video_id": vid,
            "media_kind": "youtube",
            "title": title,
            "channel_id": "",
            "channel_title": clean_text(ch_title, 80) or "Frontier Watch",
            "published_at_utc": "",
            "description": clean_text(row.get("how") or "", 200),
            "url": watch_url_for(vid),
            "origin": "frontier",
            "default_pillar": "career",
        })
    return out


def fetch_engage_podcasts(
    engage_api: str = DEFAULT_ENGAGE_API,
    *,
    opener: Any = None,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    """Read subscribed podcast shows from Engage (`GET /api/podcasts`), gracefully returning [] offline."""
    try:
        base = check_loopback_url(engage_api)
    except MediaInputError:
        return []
    req = urllib.request.Request(f"{base}/api/podcasts", headers={"Accept": "application/json"})
    use_opener = opener or _LOOPBACK_OPENER
    try:
        with use_opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return []
            raw = resp.read(2_000_000)
        data = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "").strip()
        name = clean_text(row.get("name") or "", 80)
        if not name:
            continue
        out.append({
            "id": pid,
            "name": name,
            "author": clean_text(row.get("author") or "", 80),
            "feed_url": str(row.get("feedUrl") or "").strip(),
        })
    return out


def _guess_podcast_pillar(show: str, title: str, desc: str) -> str:
    combined = f"{show} {title} {desc}"
    matched = pillar_mod._match_text_rules(combined)
    if matched:
        return matched
    low = combined.lower()
    if any(k in low for k in ("bible", "gospel", "theology", "spirit", "jesus", "church", "voxology", "eikon", "christ", "men")):
        return "faith_people"
    if any(k in low for k in ("ortho", "sleep", "health", "mobility", "fitness", "wellness")):
        return "health"
    if any(k in low for k in ("software", "engineer", "ai", "tech", "architect", "code")):
        return "career"
    if any(k in low for k in ("french", "music", "guitar", "creative", "song", "write")):
        return "creative_learning"
    return "life_ops"


def fetch_engage_timeline(
    engage_api: str = DEFAULT_ENGAGE_API,
    *,
    shows: list[dict[str, Any]] | None = None,
    opener: Any = None,
    timeout: float = 6.0,
) -> list[dict[str, Any]]:
    """Read recent unlistened Engage episodes (`GET /api/timeline`), max 2 per show / 12 total."""
    try:
        base = check_loopback_url(engage_api)
    except MediaInputError:
        return []
    url = f"{base}/api/timeline?notListened=true&favoredEpisodes=false"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    use_opener = opener or _LOOPBACK_OPENER
    try:
        with use_opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return []
            raw = resp.read(4_000_000)
        payload = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return []

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []

    feed_by_pid = {s["id"]: s.get("feed_url", "") for s in (shows or []) if s.get("id")}
    feed_by_name = {s["name"].lower(): s.get("feed_url", "") for s in (shows or []) if s.get("name")}
    per_show: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for ep in rows:
        if not isinstance(ep, dict):
            continue
        audio_key = str(ep.get("audioKey") or ep.get("id") or "").strip()
        if not audio_key:
            continue
        title = clean_text(ep.get("title") or "", MAX_TITLE_CHARS)
        show = clean_text(ep.get("show") or "Engage Podcast", 80) or "Engage Podcast"
        if not title or _SHORTS_HINT_RE.search(title) or _LOW_SIGNAL_DARK_RE.search(f"{show} {title}"):
            continue
        dur_raw = ep.get("durationSec")
        dur = int(dur_raw) if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw > 0 else None
        if dur is not None and dur < MIN_DURATION_SECONDS:
            continue
        show_key = show.lower()
        if per_show.get(show_key, 0) >= 2:
            continue
        pod_id = make_podcast_id("engage", audio_key)
        if pod_id in seen_ids:
            continue
        seen_ids.add(pod_id)
        per_show[show_key] = per_show.get(show_key, 0) + 1

        desc = clean_text(ep.get("description") or "", 400)
        pid_raw = str(ep.get("podcastId") or "").strip()
        feed_url = feed_by_pid.get(pid_raw) or feed_by_name.get(show_key) or ""
        audio_path = str(ep.get("audioUrl") or f"/api/audio/{audio_key}").strip()
        if audio_path.startswith("/"):
            audio_source_url = f"{base}{audio_path}"
        elif audio_path.startswith("http"):
            audio_source_url = audio_path
        else:
            audio_source_url = f"{base}/api/audio/{audio_key}"

        out.append({
            "video_id": pod_id,
            "media_kind": "podcast",
            "title": title,
            "channel_id": "",
            "channel_title": show,
            "published_at_utc": normalize_utc(ep.get("publishedAt")),
            "description": desc,
            "url": ENGAGE_APP_URL,
            "feed_url": feed_url,
            "audio_source_url": audio_source_url,
            "in_engage": True,
            "origin": "engage",
            "default_pillar": _guess_podcast_pillar(show, title, desc),
            "duration_seconds": dur,
            "is_short": False,
        })
        if len(out) >= 12:
            break
    return out


# --------------------------------------------------------------------------- #
# Nightly local LLM discovery synthesis + YouTube & Podcast discovery search
# --------------------------------------------------------------------------- #
def _parse_llm_discovery_queries(raw: str) -> list[dict[str, str]]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s).strip()
    try:
        data = json.loads(s)
    except ValueError:
        return []
    rows = data.get("queries") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict[str, str]] = []
    seen_q: set[str] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        p = pillar_mod.normalize_pillar(r.get("pillar"))
        kind = str(r.get("kind") or "youtube").strip().lower()
        q = sanitize_discovery_query(r.get("query"))
        if p is None or kind not in MEDIA_KINDS or not q:
            continue
        qk = f"{kind}:{q.lower()}"
        if qk in seen_q:
            continue
        seen_q.add(qk)
        out.append({
            "pillar": p,
            "kind": kind,
            "query": q,
            "rationale": clean_text(r.get("rationale") or f"Expands {PILLAR_GOAL_AREAS[p]['label']} exploration.", MAX_REASON_CHARS),
        })
        if len(out) >= 10:
            break
    return out


def synthesize_discovery_queries(
    *,
    channels: list[dict[str, Any]],
    engage_shows: list[dict[str, Any]],
    hist_map: dict[str, Any],
    inbox_items: list[dict[str, Any]],
    frontier_items: list[dict[str, Any]],
    now: datetime,
    llm_url: str = asks.DEFAULT_LLM,
    llm_key: str = asks.DEFAULT_KEY,
    llm_model: str = asks.DEFAULT_MODEL,
) -> list[dict[str, str]]:
    """Build up to 10 zero-PII discovery queries from existing interests & underserved pillars."""
    base = asks.check_llm_url(llm_url)
    if not asks.llm_healthy(base, llm_key):
        return [dict(q) for q in DEFAULT_DISCOVERY_QUERIES]

    week_cutoff = now - timedelta(days=7)
    week_counts = {p: 0 for p in pillar_mod.PILLAR_ORDER}
    recent_titles: list[str] = []
    for h in hist_map.values():
        if not isinstance(h, dict) or h.get("state") != "watched":
            continue
        w_dt = parse_utc(h.get("watched_at_utc") or h.get("updated_at_utc"))
        if w_dt and w_dt >= week_cutoff:
            p = pillar_mod.normalize_pillar(h.get("pillar"))
            if p in week_counts:
                week_counts[p] += 1
        t = clean_text(h.get("title") or "", 80)
        if t and len(recent_titles) < 8:
            recent_titles.append(t)

    summary_context = {
        "pillars_and_goals": PILLAR_GOAL_AREAS,
        "week_watched_by_pillar": week_counts,
        "underserved_pillars": [p for p, c in week_counts.items() if c == 0],
        "trusted_youtube_channels": [
            {"title": c.get("title"), "pillar": c.get("pillar"), "note": c.get("note")}
            for c in channels[:12]
        ],
        "engage_podcast_shows": [s.get("name") for s in engage_shows[:16]],
        "recent_saved_or_watched_topics": (
            recent_titles + [clean_text(x.get("title") or "", 80) for x in inbox_items[:5]]
            + [clean_text(x.get("title") or "", 80) for x in frontier_items[:5]]
        )[:12],
    }
    messages = [
        {"role": "system", "content": DISCOVERY_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(summary_context)},
    ]
    try:
        reply = asks.llm_chat(base, llm_key, llm_model, messages, timeout=60)
        parsed = _parse_llm_discovery_queries(reply)
    except asks.AsksError:
        parsed = []
    return parsed or [dict(q) for q in DEFAULT_DISCOVERY_QUERIES]


def discover_youtube_candidates(
    queries: list[dict[str, str]],
    *,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    max_per_query: int = 3,
    timeout: float = 25.0,
) -> list[dict[str, Any]]:
    """Run zero-PII `yt-dlp ytsearchN:<query>` for YouTube discovery, stripping Shorts/clickbait."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for spec in queries:
        if spec.get("kind") != "youtube":
            continue
        q = sanitize_discovery_query(spec.get("query"))
        pillar = pillar_mod.normalize_pillar(spec.get("pillar")) or "life_ops"
        if not q:
            continue
        cmd = [
            yt_dlp_bin,
            "--flat-playlist",
            "--no-warnings",
            "--dump-json",
            f"ytsearch{max_per_query}:{q}",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0 or not proc.stdout:
            continue
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                info = json.loads(line)
            except ValueError:
                continue
            vid = str(info.get("id") or "").strip()
            if not VIDEO_ID_RE.fullmatch(vid) or vid in seen:
                continue
            raw_url = str(info.get("url") or info.get("webpage_url") or "")
            if "/shorts/" in raw_url.lower():
                continue
            title = clean_text(info.get("title") or "", MAX_TITLE_CHARS)
            if not title or _SHORTS_HINT_RE.search(title) or _is_clickbait_title(title):
                continue
            dur_raw = info.get("duration")
            dur = int(dur_raw) if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw >= 0 else None
            if dur is not None and (dur < MIN_DURATION_SECONDS or dur > MAX_DISCOVERY_DURATION_SECONDS):
                continue
            seen.add(vid)
            out.append({
                "video_id": vid,
                "media_kind": "youtube",
                "title": title,
                "channel_id": str(info.get("channel_id") or "") if CHANNEL_ID_RE.fullmatch(str(info.get("channel_id") or "")) else "",
                "channel_title": clean_text(info.get("channel") or info.get("uploader") or "Discovered YouTube", 80) or "Discovered YouTube",
                "published_at_utc": "",
                "description": clean_text(info.get("description") or spec.get("rationale") or "", 320),
                "url": watch_url_for(vid),
                "origin": "discovery",
                "discovery_reason": clean_text(spec.get("rationale") or "", MAX_REASON_CHARS),
                "default_pillar": pillar,
                "duration_seconds": dur,
                "is_short": False,
            })
    return out


def discover_podcast_candidates(
    queries: list[dict[str, str]],
    *,
    engage_feeds: set[str] | None = None,
    opener: Any = None,
    max_per_query: int = 3,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    """Discover podcast episodes from public iTunes episode search for zero-PII topic queries."""
    use_opener = opener or _ITUNES_OPENER
    known_feeds = {f.strip() for f in (engage_feeds or set()) if f and f.strip()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for spec in queries:
        if spec.get("kind") != "podcast":
            continue
        q = sanitize_discovery_query(spec.get("query"))
        pillar = pillar_mod.normalize_pillar(spec.get("pillar")) or "life_ops"
        if not q:
            continue
        url = (
            "https://itunes.apple.com/search?media=podcast&entity=podcastEpisode"
            f"&limit={max(1, min(10, max_per_query))}&term={quote_plus(q)}"
        )
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "lifeos-media-curator/1.0", "Accept": "application/json"},
        )
        try:
            with use_opener.open(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    continue
                data = json.loads(resp.read(2_000_000).decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
            continue

        for row in (data.get("results") or []) if isinstance(data, dict) else []:
            if not isinstance(row, dict):
                continue
            ep_url = str(row.get("episodeUrl") or "").strip()
            if not ep_url.startswith("https://"):
                continue
            dur_ms = row.get("trackTimeMillis")
            dur = int(dur_ms // 1000) if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool) and dur_ms > 0 else None
            if dur is not None and (dur < MIN_DURATION_SECONDS or dur > MAX_DISCOVERY_DURATION_SECONDS):
                continue
            title = clean_text(row.get("trackName") or "", MAX_TITLE_CHARS)
            show = clean_text(row.get("collectionName") or row.get("artistName") or "Podcast", 80) or "Podcast"
            if not title or _SHORTS_HINT_RE.search(title) or _is_clickbait_title(title):
                continue
            unique_key = str(row.get("episodeGuid") or row.get("trackId") or ep_url).strip()
            pod_id = make_podcast_id("itunes", unique_key)
            if pod_id in seen:
                continue
            seen.add(pod_id)
            feed_url = str(row.get("feedUrl") or "").strip()
            out.append({
                "video_id": pod_id,
                "media_kind": "podcast",
                "title": title,
                "channel_id": "",
                "channel_title": show,
                "published_at_utc": normalize_utc(row.get("releaseDate")),
                "description": clean_text(row.get("description") or row.get("shortDescription") or spec.get("rationale") or "", 360),
                "url": str(row.get("trackViewUrl") or feed_url or ENGAGE_APP_URL),
                "feed_url": feed_url,
                "audio_source_url": ep_url,
                "in_engage": bool(feed_url and feed_url in known_feeds),
                "origin": "discovery",
                "discovery_reason": clean_text(spec.get("rationale") or "", MAX_REASON_CHARS),
                "default_pillar": pillar,
                "duration_seconds": dur,
                "is_short": False,
            })
    return out


def probe_video_meta(
    video_id: str,
    *,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Probe public YouTube metadata without downloading the video (`yt-dlp --dump-json`)."""
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise MediaInputError("invalid_video_id", "Invalid YouTube video id.")
    cmd = [
        yt_dlp_bin,
        "--no-playlist",
        "--skip-download",
        "--no-warnings",
        "--dump-json",
        watch_url_for(video_id),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError("probe_failed", f"Metadata probe failed ({type(exc).__name__})") from None
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MediaError("probe_failed", f"Metadata probe returned exit {proc.returncode}")
    try:
        info = json.loads(proc.stdout.splitlines()[0])
    except (ValueError, IndexError):
        raise MediaError("probe_failed", "Metadata probe output was not valid JSON") from None

    duration_raw = info.get("duration")
    duration = int(duration_raw) if isinstance(duration_raw, (int, float)) and duration_raw >= 0 else None
    webpage_url = str(info.get("webpage_url") or "")
    title = clean_text(info.get("title") or "", MAX_TITLE_CHARS)
    live_status = str(info.get("live_status") or "")
    is_short = (
        "/shorts/" in webpage_url.lower()
        or bool(_SHORTS_HINT_RE.search(title))
        or (duration is not None and duration < MIN_DURATION_SECONDS)
    )
    upload_date = str(info.get("upload_date") or "").strip()
    published_at_utc = ""
    if re.fullmatch(r"\d{8}", upload_date):
        published_at_utc = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}T12:00:00Z"
    elif info.get("timestamp"):
        try:
            published_at_utc = iso_z(datetime.fromtimestamp(float(info["timestamp"]), tz=timezone.utc))
        except (TypeError, ValueError, OSError):
            published_at_utc = ""

    cid = str(info.get("channel_id") or "").strip()
    return {
        "video_id": video_id,
        "title": title,
        "channel_id": cid if CHANNEL_ID_RE.fullmatch(cid) else "",
        "channel_title": clean_text(info.get("channel") or info.get("uploader") or "", 80),
        "duration_seconds": duration,
        "is_short": is_short,
        "is_upcoming": live_status == "is_upcoming",
        "published_at_utc": published_at_utc,
        "description": clean_text(info.get("description") or "", 600),
    }


def resolve_channel_input(
    raw: str,
    pillar: str,
    *,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Resolve a UC... id, @handle, or YouTube channel/video URL to `{channel_id, handle, title, pillar}`."""
    norm_pillar = pillar_mod.normalize_pillar(pillar)
    if norm_pillar is None:
        raise MediaInputError("invalid_pillar", "Pillar must be one of the 5 canonical pillars.")
    s = (raw or "").strip()
    if not s:
        raise MediaInputError("invalid_channel_input", "Provide a YouTube channel URL, @handle, or UC... id.")

    if CHANNEL_ID_RE.fullmatch(s):
        return {"channel_id": s, "handle": "", "title": s, "pillar": norm_pillar, "note": ""}

    if s.startswith("@"):
        target = f"https://www.youtube.com/{s}"
        handle = s
    elif "://" in s or "youtube.com" in s.lower() or "youtu.be" in s.lower():
        target = s if "://" in s else f"https://{s}"
        parsed = urlparse(target)
        host = (parsed.hostname or "").lower().strip(".")
        if host.startswith("www."):
            host = host[4:]
        if host not in ("youtube.com", "m.youtube.com", "youtu.be"):
            raise MediaInputError("invalid_channel_input", "Channel URL must be on youtube.com.")
        handle = parsed.path.strip("/").split("/")[0] if parsed.path.strip("/").startswith("@") else ""
    else:
        raise MediaInputError("invalid_channel_input", "Enter a @handle, youtube.com channel URL, or UC... id.")

    cmd = [
        yt_dlp_bin,
        "--playlist-items", "1",
        "--skip-download",
        "--no-warnings",
        "--dump-json",
        target,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError("channel_resolve_failed", f"Could not resolve channel ({type(exc).__name__})") from None
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MediaError("channel_resolve_failed", "Channel metadata could not be resolved.")
    try:
        info = json.loads(proc.stdout.splitlines()[0])
    except (ValueError, IndexError):
        raise MediaError("channel_resolve_failed", "Channel metadata was not JSON.") from None
    cid = str(info.get("channel_id") or "").strip()
    if not CHANNEL_ID_RE.fullmatch(cid):
        raise MediaError("channel_resolve_failed", "Resolved metadata had no valid channel_id.")
    title = clean_text(info.get("channel") or info.get("uploader") or cid, 80) or cid
    return {"channel_id": cid, "handle": handle, "title": title, "pillar": norm_pillar, "note": ""}


# --------------------------------------------------------------------------- #
# Local-only LLM curation + deterministic rule fallback
# --------------------------------------------------------------------------- #
def _is_clickbait_title(title: str) -> bool:
    if not title:
        return True
    if _SHORTS_HINT_RE.search(title) or _CLICKBAIT_RE.search(title) or _LOW_SIGNAL_DARK_RE.search(title):
        return True
    alpha = [c for c in title if c.isalpha()]
    if len(alpha) >= 20 and sum(1 for c in alpha if c.isupper()) / len(alpha) > 0.65:
        return True
    return False


def _bedtime_eligible(cand: dict[str, Any], worth: bool, requested: bool) -> bool:
    """Enforce deterministic safety & wind-down length guard around `bedtime_fit`."""
    if not worth or not requested:
        return False
    title = str(cand.get("title") or "")
    show = str(cand.get("channel_title") or "")
    if _LOW_SIGNAL_DARK_RE.search(f"{show} {title}"):
        return False
    dur = cand.get("duration_seconds")
    if isinstance(dur, int) and not isinstance(dur, bool):
        if dur < BEDTIME_MIN_SECONDS or dur > BEDTIME_MAX_SECONDS:
            return False
    if media_kind_of(str(cand.get("video_id") or "")) == "youtube" and _WORKOUT_VISUAL_RE.search(title):
        return False
    return True


def rule_fallback_curate(item: dict[str, Any]) -> dict[str, Any]:
    """Deterministic metadata-only curation when the local LAN LLM is unreachable."""
    title = clean_text(item.get("title") or "", MAX_TITLE_CHARS)
    show = clean_text(item.get("channel_title") or "Trusted source", 60)
    dur = item.get("duration_seconds")
    is_short = bool(item.get("is_short")) or (isinstance(dur, int) and dur < MIN_DURATION_SECONDS)
    dark = bool(_LOW_SIGNAL_DARK_RE.search(f"{show} {title}"))
    worth = (not is_short) and (not dark) and (not _is_clickbait_title(title))
    pillar = pillar_mod.normalize_pillar(item.get("default_pillar")) or "life_ops"
    label = pillar_mod.PILLAR_BY_SLUG[pillar]["label"]
    mkind = item.get("media_kind") or media_kind_of(str(item.get("video_id") or ""))
    want_bed = (
        mkind == "podcast"
        or (bool(_BEDTIME_POSITIVE_RE.search(f"{show} {title}")) and not _WORKOUT_VISUAL_RE.search(title))
    )
    return {
        "worth_watching": worth,
        "bedtime_fit": _bedtime_eligible(item, worth, want_bed),
        "pillar": pillar,
        "pillar_source": "rule",
        "quality_score": 4 if item.get("origin") == "inbox" else 3,
        "why_it_matters": clean_text(f"From {show} in {label}.", MAX_WHY_CHARS),
        "takeaway_prompt": clean_text(f"What is one idea here to apply in {label}?", MAX_PROMPT_CHARS),
        "curation_source": "rule_fallback",
    }


def _parse_llm_curation(raw: str) -> list[dict[str, Any]]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s).strip()
    try:
        data = json.loads(s)
    except ValueError:
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict)]


def curate_with_llm(
    candidates: list[dict[str, Any]],
    *,
    llm_url: str = asks.DEFAULT_LLM,
    llm_key: str = asks.DEFAULT_KEY,
    llm_model: str = asks.DEFAULT_MODEL,
    batch_size: int = 8,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Curate YouTube + Podcast candidates via LAN vLLM (`asks.py` client). Falls back cleanly on outage."""
    if not candidates:
        return {}, "llm"
    base = asks.check_llm_url(llm_url)
    if not asks.llm_healthy(base, llm_key):
        return {c["video_id"]: rule_fallback_curate(c) for c in candidates}, "rule_fallback"

    results: dict[str, dict[str, Any]] = {}
    had_fallback = False
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        compact = []
        by_id: dict[str, dict[str, Any]] = {}
        for c in batch:
            vid = c["video_id"]
            by_id[vid] = c
            dur = c.get("duration_seconds")
            compact.append({
                "video_id": vid,
                "media_kind": c.get("media_kind") or media_kind_of(vid),
                "origin": c.get("origin") or "rss",
                "title": clean_text(c.get("title") or "", MAX_TITLE_CHARS),
                "channel_title": clean_text(c.get("channel_title") or "", 60),
                "default_pillar": c.get("default_pillar") or "life_ops",
                "duration_min": round(dur / 60, 1) if isinstance(dur, int) and dur > 0 else None,
                "snippet": clean_text(c.get("description") or "", 240),
            })
        messages = [
            {"role": "system", "content": CURATION_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({"candidates": compact})},
        ]
        try:
            reply = asks.llm_chat(base, llm_key, llm_model, messages, timeout=60)
            parsed = _parse_llm_curation(reply)
        except asks.AsksError:
            parsed = []

        if not parsed:
            had_fallback = True
            for vid, orig in by_id.items():
                results[vid] = rule_fallback_curate(orig)
            continue

        for entry in parsed:
            vid = str(entry.get("video_id") or "").strip()
            orig = by_id.get(vid)
            if orig is None:
                continue
            default_p = pillar_mod.normalize_pillar(orig.get("default_pillar")) or "life_ops"
            llm_p = pillar_mod.normalize_pillar(entry.get("pillar"))
            pillar = llm_p or default_p
            p_source = "llm" if llm_p is not None else "rule"
            worth = bool(entry.get("worth_watching", True))
            if orig.get("is_short") or (isinstance(orig.get("duration_seconds"), int) and orig["duration_seconds"] < MIN_DURATION_SECONDS):
                worth = False
            if _LOW_SIGNAL_DARK_RE.search(f"{orig.get('channel_title', '')} {orig.get('title', '')}"):
                worth = False
            q_raw = entry.get("quality_score", 3)
            try:
                q_score = max(1, min(5, int(q_raw)))
            except (TypeError, ValueError):
                q_score = 3
            why = clean_text(entry.get("why_it_matters") or "", MAX_WHY_CHARS)
            if not why:
                why = rule_fallback_curate(orig)["why_it_matters"]
            prompt = clean_text(entry.get("takeaway_prompt") or "", MAX_PROMPT_CHARS)
            if not prompt:
                prompt = rule_fallback_curate(orig)["takeaway_prompt"]
            bed = _bedtime_eligible(orig, worth, bool(entry.get("bedtime_fit", False)))
            results[vid] = {
                "worth_watching": worth,
                "bedtime_fit": bed,
                "pillar": pillar,
                "pillar_source": p_source,
                "quality_score": q_score,
                "why_it_matters": why,
                "takeaway_prompt": prompt,
                "curation_source": "llm",
            }

        for vid, orig in by_id.items():
            if vid not in results:
                had_fallback = True
                results[vid] = rule_fallback_curate(orig)

    return results, ("rule_fallback" if had_fallback else "llm")


# --------------------------------------------------------------------------- #
# Full curation pass, nightly discovery & saved-link inbox
# --------------------------------------------------------------------------- #
def _is_short_record(rec: dict[str, Any]) -> bool:
    if rec.get("is_short"):
        return True
    dur = rec.get("duration_seconds")
    if isinstance(dur, int) and not isinstance(dur, bool) and dur < MIN_DURATION_SECONDS:
        return True
    title = str(rec.get("title") or "")
    url = str(rec.get("url") or "")
    return bool(_SHORTS_HINT_RE.search(title) or "/shorts/" in url.lower())


def _prewarm_bedtime_audio(
    media_dir: Path,
    items: list[dict[str, Any]],
    hist_map: dict[str, Any],
    *,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
    engage_api: str = DEFAULT_ENGAGE_API,
    podcast_opener: Any = None,
    max_items: int = MAX_BEDTIME_PREWARM,
) -> int:
    """Pre-download `.m4a` audio for top unwind/bedtime picks across pillars."""
    candidates = []
    for it in items:
        vid = str(it.get("video_id") or "")
        if not MEDIA_ID_RE.fullmatch(vid) or not it.get("worth_watching") or not it.get("bedtime_fit"):
            continue
        h = hist_map.get(vid) if isinstance(hist_map.get(vid), dict) else None
        if h and h.get("state") in ("watched", "dismissed"):
            continue
        if resolve_stream_file(media_dir, vid, "audio") is not None:
            continue
        candidates.append(it)

    candidates.sort(
        key=lambda x: (
            1 if media_kind_of(str(x.get("video_id") or "")) == "podcast" else 0,
            int(x.get("quality_score") or 0),
            -(int(x.get("duration_seconds") or 9999)),
        ),
        reverse=True,
    )
    warmed = 0
    used_pillars: set[str] = set()
    ordered: list[dict[str, Any]] = []
    # Spread pre-warm across distinct pillars first, then top score
    for it in candidates:
        p = str(it.get("pillar") or "")
        if p and p not in used_pillars:
            ordered.append(it)
            used_pillars.add(p)
    for it in candidates:
        if it not in ordered:
            ordered.append(it)

    for it in ordered[:max_items]:
        try:
            job = download_media(
                media_dir,
                it["video_id"],
                kind="audio",
                yt_dlp_bin=yt_dlp_bin,
                ffmpeg_bin=ffmpeg_bin,
                engage_api=engage_api,
                podcast_opener=podcast_opener,
            )
            if job.get("status") == "ready":
                warmed += 1
        except MediaError:
            continue
    return warmed


def curate_shelf(
    media_dir: Path = DEFAULT_MEDIA_DIR,
    *,
    seed_path: Path = SEED_CHANNELS_PATH,
    capabilities_path: Path = DEFAULT_CAPABILITIES_PATH,
    engage_api: str = DEFAULT_ENGAGE_API,
    discover: bool = False,
    auto_discover: bool = False,
    prewarm_bedtime: bool | None = None,
    llm_url: str = asks.DEFAULT_LLM,
    llm_key: str = asks.DEFAULT_KEY,
    llm_model: str = asks.DEFAULT_MODEL,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
    rss_opener: Any = None,
    engage_opener: Any = None,
    itunes_opener: Any = None,
    podcast_opener: Any = None,
    probe_fn: Any = None,
    yt_discover_fn: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Refresh YouTube RSS, frontier & Engage podcasts; optionally run nightly discovery & bedtime pre-warm."""
    cur_now = now or utc_now()
    now_str = iso_z(cur_now)
    probe = probe_fn or (lambda vid: probe_video_meta(vid, yt_dlp_bin=yt_dlp_bin))
    hist_map: dict[str, Any] = {}
    final_items: list[dict[str, Any]] = []
    run_prewarm = False

    with media_lock(media_dir):
        channels = ensure_channels(media_dir, seed_path=seed_path)
        prev_status = _read_json(media_dir / STATUS_NAME, {})
        existing_catalog = _read_json(media_dir / "catalog.json", {"items": []})
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        hist_doc = _read_json(media_dir / "history.json", {"items": {}})
        inbox_items = [x for x in (inbox_doc.get("items") or []) if isinstance(x, dict)]
        hist_map = hist_doc.get("items") if isinstance(hist_doc.get("items"), dict) else {}

        prev_by_id = {
            r["video_id"]: r
            for r in (existing_catalog.get("items") or [])
            if isinstance(r, dict) and MEDIA_ID_RE.fullmatch(str(r.get("video_id") or ""))
        }

        last_disc_str = prev_status.get("last_discovery_at_utc") if isinstance(prev_status, dict) else None
        last_disc_dt = parse_utc(last_disc_str)
        run_discovery = bool(discover) or (
            bool(auto_discover)
            and (last_disc_dt is None or (cur_now - last_disc_dt).total_seconds() >= DISCOVERY_INTERVAL_SECONDS)
        )
        run_prewarm = run_discovery if prewarm_bedtime is None else bool(prewarm_bedtime)

        candidates_by_id: dict[str, dict[str, Any]] = {}
        rss_errors = 0
        rss_fetched = 0

        for ch in channels:
            try:
                entries = fetch_channel_rss(ch["channel_id"], opener=rss_opener)
                rss_fetched += 1
            except MediaError:
                rss_errors += 1
                continue
            for e in entries[:5]:
                vid = e["video_id"]
                if vid not in candidates_by_id:
                    candidates_by_id[vid] = {**e, "default_pillar": ch["pillar"]}

        frontier_items = load_frontier_youtube(capabilities_path)
        for f in frontier_items[:15]:
            vid = f["video_id"]
            if vid not in candidates_by_id:
                candidates_by_id[vid] = f

        engage_shows = fetch_engage_podcasts(engage_api, opener=engage_opener)
        engage_feeds = {s["feed_url"] for s in engage_shows if s.get("feed_url")}
        engage_episodes = fetch_engage_timeline(engage_api, shows=engage_shows, opener=engage_opener)
        for ep in engage_episodes:
            vid = ep["video_id"]
            if vid not in candidates_by_id:
                candidates_by_id[vid] = ep

        discovered_count = 0
        if run_discovery:
            queries = synthesize_discovery_queries(
                channels=channels,
                engage_shows=engage_shows,
                hist_map=hist_map,
                inbox_items=inbox_items,
                frontier_items=frontier_items,
                now=cur_now,
                llm_url=llm_url,
                llm_key=llm_key,
                llm_model=llm_model,
            )
            yt_disc = (
                yt_discover_fn(queries)
                if yt_discover_fn is not None
                else discover_youtube_candidates(queries, yt_dlp_bin=yt_dlp_bin)
            )
            pod_disc = discover_podcast_candidates(queries, engage_feeds=engage_feeds, opener=itunes_opener)
            for item in yt_disc + pod_disc:
                vid = item["video_id"]
                if vid not in candidates_by_id:
                    candidates_by_id[vid] = item
                    discovered_count += 1
            last_disc_str = now_str

        # Carry over recent non-short catalog entries (kept capped & fresh)
        tracked_cids = {c["channel_id"] for c in channels}
        cutoff_carry = cur_now - timedelta(days=30)
        carried = 0
        for vid, prev in prev_by_id.items():
            if vid in candidates_by_id or _is_short_record(prev):
                continue
            origin = prev.get("origin")
            if origin in ("frontier", "engage", "discovery") or prev.get("channel_id") in tracked_cids:
                p_dt = parse_utc(prev.get("published_at_utc") or prev.get("curated_at_utc"))
                if p_dt and p_dt < cutoff_carry:
                    continue
                if prev.get("feed_url") and prev.get("feed_url") in engage_feeds:
                    prev = {**prev, "in_engage": True}
                candidates_by_id[vid] = dict(prev)
                carried += 1
                if carried >= 60:
                    break

        # Probe metadata for YouTube candidates missing duration (bounded per run)
        probes_done = 0
        probe_errors = 0
        for vid, cand in list(candidates_by_id.items()):
            prev = prev_by_id.get(vid) or {}
            if cand.get("duration_seconds") is None and prev.get("duration_seconds") is not None:
                cand["duration_seconds"] = prev["duration_seconds"]
                cand["is_short"] = bool(prev.get("is_short"))
            if not cand.get("published_at_utc") and prev.get("published_at_utc"):
                cand["published_at_utc"] = prev["published_at_utc"]
            if (
                VIDEO_ID_RE.fullmatch(vid)
                and cand.get("duration_seconds") is None
                and probes_done < MAX_PROBES_PER_RUN
            ):
                probes_done += 1
                try:
                    meta = probe(vid)
                    cand["duration_seconds"] = meta.get("duration_seconds")
                    cand["is_short"] = bool(meta.get("is_short"))
                    if meta.get("is_upcoming"):
                        cand["is_short"] = True
                    if meta.get("title"):
                        cand["title"] = meta["title"]
                    if meta.get("channel_title") and not cand.get("channel_title"):
                        cand["channel_title"] = meta["channel_title"]
                    if meta.get("channel_id") and not cand.get("channel_id"):
                        cand["channel_id"] = meta["channel_id"]
                    if meta.get("published_at_utc") and not cand.get("published_at_utc"):
                        cand["published_at_utc"] = meta["published_at_utc"]
                    if meta.get("description") and not cand.get("description"):
                        cand["description"] = meta["description"]
                except MediaError:
                    probe_errors += 1

        # Filter Shorts & dark/clickbait hard
        clean_candidates: list[dict[str, Any]] = []
        shorts_stripped = 0
        for cand in candidates_by_id.values():
            if _is_short_record(cand):
                shorts_stripped += 1
                continue
            cand["media_kind"] = cand.get("media_kind") or media_kind_of(cand["video_id"])
            cand["published_at_utc"] = normalize_utc(cand.get("published_at_utc"), cur_now)
            cand["duration_bucket"] = duration_bucket_of(cand.get("duration_seconds"))
            clean_candidates.append(cand)

        # Reuse prior LLM v2 verdicts; ask LLM only for new/upgraded items
        to_curate: list[dict[str, Any]] = []
        for cand in clean_candidates:
            prev = prev_by_id.get(cand["video_id"])
            if (
                prev
                and prev.get("curation_source") == "llm"
                and prev.get("prompt_version") == PROMPT_VERSION
                and prev.get("why_it_matters")
            ):
                worth = bool(prev.get("worth_watching", True))
                bed = _bedtime_eligible(cand, worth, bool(prev.get("bedtime_fit", False)))
                merged = {
                    **cand,
                    "worth_watching": worth,
                    "bedtime_fit": bed,
                    "pillar": pillar_mod.normalize_pillar(prev.get("pillar")) or cand.get("default_pillar") or "life_ops",
                    "pillar_source": prev.get("pillar_source") or "llm",
                    "quality_score": int(prev.get("quality_score") or 3),
                    "why_it_matters": prev["why_it_matters"],
                    "takeaway_prompt": prev.get("takeaway_prompt") or "",
                    "curation_source": "llm",
                    "prompt_version": PROMPT_VERSION,
                    "curated_at_utc": prev.get("curated_at_utc") or now_str,
                }
                merged.pop("description", None)
                merged.pop("default_pillar", None)
                final_items.append(merged)
            else:
                to_curate.append(cand)

        curated_map, llm_mode = curate_with_llm(
            to_curate,
            llm_url=llm_url,
            llm_key=llm_key,
            llm_model=llm_model,
        )
        for cand in to_curate:
            verdict = curated_map.get(cand["video_id"]) or rule_fallback_curate(cand)
            merged = {
                **cand,
                "worth_watching": bool(verdict["worth_watching"]),
                "bedtime_fit": bool(verdict.get("bedtime_fit", False)),
                "pillar": verdict["pillar"],
                "pillar_source": verdict["pillar_source"],
                "quality_score": int(verdict["quality_score"]),
                "why_it_matters": verdict["why_it_matters"],
                "takeaway_prompt": verdict["takeaway_prompt"],
                "curation_source": verdict["curation_source"],
                "prompt_version": PROMPT_VERSION,
                "curated_at_utc": now_str,
            }
            merged.pop("description", None)
            merged.pop("default_pillar", None)
            final_items.append(merged)

        final_items.sort(
            key=lambda x: (int(x.get("quality_score") or 0), str(x.get("published_at_utc") or "")),
            reverse=True,
        )
        _atomic_write_json(media_dir / "catalog.json", {"updated_at_utc": now_str, "items": final_items[:120]})

        curation_mode = "rule_fallback" if llm_mode == "rule_fallback" and to_curate else "llm"
        status_doc = {
            "last_curated_at_utc": now_str,
            "last_discovery_at_utc": last_disc_str,
            "curation_mode": curation_mode,
            "channels_count": len(channels),
            "engage_shows_count": len(engage_shows) if engage_shows else int(prev_status.get("engage_shows_count") or 0),
            "engage_episodes_count": len(engage_episodes),
            "discovered_count": discovered_count,
            "prewarmed_count": 0,
            "rss_fetched": rss_fetched,
            "rss_errors": rss_errors,
            "frontier_count": len(frontier_items),
            "probes_done": probes_done,
            "probe_errors": probe_errors,
            "shorts_stripped": shorts_stripped,
            "catalog_count": len(final_items[:120]),
            "worth_count": sum(1 for x in final_items[:120] if x.get("worth_watching")),
            "bedtime_count": sum(1 for x in final_items[:120] if x.get("worth_watching") and x.get("bedtime_fit")),
        }
        _atomic_write_json(media_dir / STATUS_NAME, status_doc)
        prune_downloads(media_dir, now=cur_now)

    if run_prewarm:
        prewarmed = _prewarm_bedtime_audio(
            media_dir,
            final_items[:120],
            hist_map,
            yt_dlp_bin=yt_dlp_bin,
            ffmpeg_bin=ffmpeg_bin,
            engage_api=engage_api,
            podcast_opener=podcast_opener,
        )
        if prewarmed:
            with media_lock(media_dir):
                status_doc["prewarmed_count"] = prewarmed
                _atomic_write_json(media_dir / STATUS_NAME, status_doc)
    return status_doc


def save_media_link(
    media_dir: Path,
    url: str,
    *,
    pillar: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate and queue a manually saved YouTube link in `inbox.json` immediately."""
    vid = parse_youtube_video_url(url)
    norm_p = None
    if pillar is not None and str(pillar).strip():
        norm_p = pillar_mod.normalize_pillar(pillar)
        if norm_p is None:
            raise MediaInputError("invalid_pillar", "Unknown pillar slug.")
    cur_now = now or utc_now()
    now_str = iso_z(cur_now)

    with media_lock(media_dir):
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        items = [x for x in (inbox_doc.get("items") or []) if isinstance(x, dict)]
        existing = next((x for x in items if x.get("video_id") == vid), None)
        if existing is not None:
            if norm_p is not None:
                existing["pillar"] = norm_p
                existing["pillar_source"] = "override"
            existing["saved_at_utc"] = existing.get("saved_at_utc") or now_str
            _atomic_write_json(media_dir / "inbox.json", {"updated_at_utc": now_str, "items": items})
            return existing

        entry = {
            "video_id": vid,
            "media_kind": "youtube",
            "title": f"Saved YouTube video ({vid})",
            "channel_id": "",
            "channel_title": "Saved link",
            "pillar": norm_p or "life_ops",
            "pillar_source": "override" if norm_p else "rule",
            "origin": "inbox",
            "url": watch_url_for(vid),
            "published_at_utc": now_str,
            "saved_at_utc": now_str,
            "duration_seconds": None,
            "duration_bucket": None,
            "quality_score": 5,
            "worth_watching": True,
            "bedtime_fit": False,
            "is_short": False,
            "why_it_matters": "Saved directly to your Watch inbox for intentional playback.",
            "takeaway_prompt": "What is your key takeaway or next action from this video?",
            "curation_source": "inbox",
            "meta_ready": False,
        }
        items.insert(0, entry)
        _atomic_write_json(media_dir / "inbox.json", {"updated_at_utc": now_str, "items": items[:100]})

        # Un-dismiss if the user explicitly re-saves a previously dismissed link
        hist_doc = _read_json(media_dir / "history.json", {"items": {}})
        hist_map = hist_doc.get("items") if isinstance(hist_doc.get("items"), dict) else {}
        if vid in hist_map and hist_map[vid].get("state") == "dismissed":
            hist_map[vid]["state"] = "unwatched"
            hist_map[vid]["updated_at_utc"] = now_str
            _atomic_write_json(media_dir / "history.json", {"updated_at_utc": now_str, "items": hist_map})

        return entry


def enrich_saved_link(
    media_dir: Path,
    video_id: str,
    *,
    llm_url: str = asks.DEFAULT_LLM,
    llm_key: str = asks.DEFAULT_KEY,
    llm_model: str = asks.DEFAULT_MODEL,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    probe_fn: Any = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Enrich one saved inbox video with yt-dlp metadata + local LLM summary (runs in background)."""
    cur_now = now or utc_now()
    now_str = iso_z(cur_now)
    probe = probe_fn or (lambda v: probe_video_meta(v, yt_dlp_bin=yt_dlp_bin))
    try:
        meta = probe(video_id)
    except MediaError:
        return None

    with media_lock(media_dir):
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        items = [x for x in (inbox_doc.get("items") or []) if isinstance(x, dict)]
        target = next((x for x in items if x.get("video_id") == video_id), None)
        if target is None:
            return None
        target["title"] = meta.get("title") or target.get("title") or f"Saved video ({video_id})"
        target["channel_id"] = meta.get("channel_id") or ""
        target["channel_title"] = meta.get("channel_title") or "Saved link"
        target["duration_seconds"] = meta.get("duration_seconds")
        target["duration_bucket"] = duration_bucket_of(meta.get("duration_seconds"))
        if meta.get("published_at_utc"):
            target["published_at_utc"] = meta["published_at_utc"]
        target["is_short"] = bool(meta.get("is_short"))
        target["meta_ready"] = True
        if _is_short_record(target):
            target["worth_watching"] = False
            _atomic_write_json(media_dir / "inbox.json", {"updated_at_utc": now_str, "items": items})
            return target
        cand = {**target, "default_pillar": target.get("pillar") or "life_ops", "description": meta.get("description") or ""}

    verdict_map, _ = curate_with_llm([cand], llm_url=llm_url, llm_key=llm_key, llm_model=llm_model)
    verdict = verdict_map.get(video_id)
    if verdict:
        with media_lock(media_dir):
            inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
            items = [x for x in (inbox_doc.get("items") or []) if isinstance(x, dict)]
            target = next((x for x in items if x.get("video_id") == video_id), None)
            if target is not None:
                if target.get("pillar_source") != "override":
                    target["pillar"] = verdict["pillar"]
                    target["pillar_source"] = verdict["pillar_source"]
                target["bedtime_fit"] = bool(verdict.get("bedtime_fit", False))
                target["why_it_matters"] = verdict["why_it_matters"]
                target["takeaway_prompt"] = verdict["takeaway_prompt"]
                target["curation_source"] = verdict["curation_source"]
                _atomic_write_json(media_dir / "inbox.json", {"updated_at_utc": now_str, "items": items})
                return target
    return cand


def record_media_state(
    media_dir: Path,
    video_id: str,
    state: str,
    takeaway: str | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record watched/dismissed/unwatched progression state + optional takeaway."""
    if not MEDIA_ID_RE.fullmatch(video_id):
        raise MediaInputError("invalid_video_id", "Invalid media id.")
    if state not in MEDIA_STATES:
        raise MediaInputError("invalid_state", f"State must be one of {MEDIA_STATES}.")
    clean_takeaway = clean_text(takeaway or "", MAX_TAKEAWAY_CHARS)
    if isinstance(takeaway, str) and len(takeaway.strip()) > MAX_TAKEAWAY_CHARS:
        raise MediaInputError("takeaway_too_long", f"Takeaway must be at most {MAX_TAKEAWAY_CHARS} characters.")
    cur_now = now or utc_now()
    now_str = iso_z(cur_now)

    with media_lock(media_dir):
        catalog_doc = _read_json(media_dir / "catalog.json", {"items": []})
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        hist_doc = _read_json(media_dir / "history.json", {"items": {}})
        hist_map = hist_doc.get("items") if isinstance(hist_doc.get("items"), dict) else {}

        known = None
        for row in (inbox_doc.get("items") or []) + (catalog_doc.get("items") or []):
            if isinstance(row, dict) and row.get("video_id") == video_id:
                known = row
                break
        if known is None and video_id not in hist_map:
            raise MediaNotFoundError("unknown_video_id", "No curated or saved media item has that video_id.")

        prev = hist_map.get(video_id) if isinstance(hist_map.get(video_id), dict) else {}
        src = known or prev
        entry = {
            "video_id": video_id,
            "media_kind": src.get("media_kind") or media_kind_of(video_id),
            "state": state,
            "pillar": pillar_mod.normalize_pillar(src.get("pillar")) or "life_ops",
            "title": clean_text(src.get("title") or video_id, MAX_TITLE_CHARS),
            "channel_title": clean_text(src.get("channel_title") or "", 80),
            "duration_seconds": src.get("duration_seconds"),
            "takeaway": clean_takeaway if state == "watched" else (prev.get("takeaway") or ""),
            "watched_at_utc": now_str if state == "watched" else prev.get("watched_at_utc"),
            "updated_at_utc": now_str,
        }
        hist_map[video_id] = entry
        _atomic_write_json(media_dir / "history.json", {"updated_at_utc": now_str, "items": hist_map})

        if state == "dismissed":
            _remove_video_blobs(media_dir, video_id)
        return entry


def handoff_podcast_to_engage(
    media_dir: Path,
    video_id: str,
    *,
    engage_api: str = DEFAULT_ENGAGE_API,
    opener: Any = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Ensure a curated podcast's show is followed in Engage (`POST /api/subscriptions`) so notes & Q&A open there."""
    if not PODCAST_ID_RE.fullmatch(video_id or ""):
        raise MediaInputError("not_a_podcast", "Only podcast episodes can be opened/followed in Engage.")
    base = check_loopback_url(engage_api)

    with media_lock(media_dir):
        catalog_doc = _read_json(media_dir / "catalog.json", {"items": []})
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        all_rows = (inbox_doc.get("items") or []) + (catalog_doc.get("items") or [])
        item = next((r for r in all_rows if isinstance(r, dict) and r.get("video_id") == video_id), None)
        if item is None:
            raise MediaNotFoundError("unknown_video_id", "No curated podcast item has that video_id.")
        if item.get("in_engage"):
            return {
                "video_id": video_id,
                "in_engage": True,
                "already_subscribed": True,
                "engage_url": ENGAGE_APP_URL,
            }
        feed_url = str(item.get("feed_url") or "").strip()

    parsed = urlparse(feed_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise MediaInputError("missing_feed_url", "This podcast episode has no RSS feed URL to add to Engage.")

    req = urllib.request.Request(
        f"{base}/api/subscriptions",
        data=json.dumps({"rssFeedUrl": feed_url}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    use_opener = opener or _LOOPBACK_OPENER
    try:
        with use_opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) >= 300:
                raise MediaError("engage_http_error", f"Engage returned HTTP {getattr(resp, 'status', 0)}")
            raw = resp.read(200_000)
        res_doc = json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise MediaError("engage_http_error", f"Engage returned HTTP {code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise MediaError("engage_unreachable", f"Engage app unreachable ({type(exc).__name__})") from None

    with media_lock(media_dir):
        catalog_doc = _read_json(media_dir / "catalog.json", {"items": []})
        changed = False
        for r in catalog_doc.get("items") or []:
            if not isinstance(r, dict):
                continue
            if r.get("video_id") == video_id or (feed_url and r.get("feed_url") == feed_url):
                r["in_engage"] = True
                changed = True
        if changed:
            _atomic_write_json(media_dir / "catalog.json", catalog_doc)

    return {
        "video_id": video_id,
        "in_engage": True,
        "already_subscribed": bool(res_doc.get("alreadySubscribed")) if isinstance(res_doc, dict) else False,
        "engage_url": ENGAGE_APP_URL,
    }


def mutate_channel(
    media_dir: Path,
    *,
    action: str,
    input_value: str | None = None,
    channel_id: str | None = None,
    pillar: str | None = None,
    title: str | None = None,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    seed_path: Path = SEED_CHANNELS_PATH,
) -> list[dict[str, Any]]:
    """Add or remove a trusted channel in `channels.json`."""
    if action not in ("add", "remove"):
        raise MediaInputError("invalid_action", "Action must be add or remove.")
    with media_lock(media_dir):
        channels = ensure_channels(media_dir, seed_path=seed_path)
        if action == "remove":
            cid = str(channel_id or input_value or "").strip()
            if not CHANNEL_ID_RE.fullmatch(cid):
                raise MediaInputError("invalid_channel_id", "Valid UC... channel_id required to remove.")
            next_list = [c for c in channels if c["channel_id"] != cid]
            if len(next_list) == len(channels):
                raise MediaNotFoundError("unknown_channel_id", "No trusted channel with that id.")
            _atomic_write_json(media_dir / "channels.json", next_list)
            return next_list

        norm_p = pillar_mod.normalize_pillar(pillar)
        if norm_p is None:
            raise MediaInputError("invalid_pillar", "Valid pillar slug required when adding a channel.")
        if channel_id and CHANNEL_ID_RE.fullmatch(channel_id.strip()):
            cid = channel_id.strip()
            resolved = {
                "channel_id": cid,
                "handle": "",
                "title": clean_text(title or cid, 80) or cid,
                "pillar": norm_p,
                "note": "",
            }
        else:
            resolved = resolve_channel_input(str(input_value or ""), norm_p, yt_dlp_bin=yt_dlp_bin)
            if title:
                resolved["title"] = clean_text(title, 80) or resolved["title"]

        updated = [c for c in channels if c["channel_id"] != resolved["channel_id"]]
        updated.append(resolved)
        _atomic_write_json(media_dir / "channels.json", updated)
        return updated


# --------------------------------------------------------------------------- #
# Hybrid yt-dlp SponsorBlock & podcast audio downloads, confinement & pruning
# --------------------------------------------------------------------------- #
def downloads_root(media_dir: Path) -> Path:
    return media_dir / "downloads"


def _remove_video_blobs(media_dir: Path, video_id: str) -> int:
    root = downloads_root(media_dir)
    removed = 0
    for name in (f"{video_id}.mp4", f"{video_id}.m4a", f"{video_id}.video.job.json", f"{video_id}.audio.job.json"):
        p = root / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def resolve_stream_file(media_dir: Path, video_id: str, kind: str = "video") -> tuple[Path, str] | None:
    """Resolve a symlink-confined `.mp4` or `.m4a` download inside `downloads/`."""
    if not MEDIA_ID_RE.fullmatch(video_id) or kind not in DOWNLOAD_KINDS:
        return None
    root = downloads_root(media_dir)
    if not root.exists():
        return None
    try:
        root_real = root.resolve(strict=True)
    except OSError:
        return None
    ext = "mp4" if kind == "video" else "m4a"
    media_type = "video/mp4" if kind == "video" else "audio/mp4"
    cand = root / f"{video_id}.{ext}"
    if not cand.exists():
        return None
    try:
        real = cand.resolve(strict=True)
    except OSError:
        return None
    if not real.is_relative_to(root_real) or not real.is_file():
        return None
    if real.stat().st_size <= 0:
        return None
    return real, media_type


def prune_downloads(
    media_dir: Path,
    *,
    now: datetime | None = None,
    max_bytes: int = MAX_DOWNLOAD_CACHE_BYTES,
) -> dict[str, int]:
    """Prune dismissed/expired downloads and enforce `max_bytes` LRU ceiling."""
    cur_now = now or utc_now()
    root = downloads_root(media_dir)
    if not root.exists():
        return {"removed": 0, "kept_bytes": 0}
    hist_doc = _read_json(media_dir / "history.json", {"items": {}})
    hist_map = hist_doc.get("items") if isinstance(hist_doc.get("items"), dict) else {}

    removed = 0
    blobs: list[tuple[float, int, Path]] = []
    for p in list(root.iterdir()):
        if not p.is_file() or p.is_symlink():
            continue
        if p.name.endswith(".job.json"):
            age_s = cur_now.timestamp() - p.stat().st_mtime
            if age_s > MAX_BLOB_AGE_SECONDS:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
            continue
        if not (p.name.endswith(".mp4") or p.name.endswith(".m4a")):
            continue
        vid = p.stem
        h = hist_map.get(vid) if isinstance(hist_map.get(vid), dict) else None
        delete_now = False
        if h and h.get("state") == "dismissed":
            delete_now = True
        elif h and h.get("state") == "watched":
            w_dt = parse_utc(h.get("watched_at_utc") or h.get("updated_at_utc"))
            if w_dt and (cur_now - w_dt).total_seconds() > WATCHED_BLOB_TTL_SECONDS:
                delete_now = True
        st = p.stat()
        if (cur_now.timestamp() - st.st_mtime) > MAX_BLOB_AGE_SECONDS:
            delete_now = True
        if delete_now:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        else:
            blobs.append((st.st_mtime, st.st_size, p))

    total_bytes = sum(b[1] for b in blobs)
    blobs.sort(key=lambda b: b[0])  # oldest first
    for _mtime, size, p in blobs:
        if total_bytes <= max_bytes:
            break
        try:
            p.unlink()
            total_bytes -= size
            removed += 1
        except OSError:
            pass
    return {"removed": removed, "kept_bytes": max(0, total_bytes)}


def _download_podcast_audio(
    media_dir: Path,
    video_id: str,
    *,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
    engage_api: str = DEFAULT_ENGAGE_API,
    podcast_opener: Any = None,
    timeout: float = 240.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    with media_lock(media_dir):
        catalog_doc = _read_json(media_dir / "catalog.json", {"items": []})
        inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
        all_rows = (inbox_doc.get("items") or []) + (catalog_doc.get("items") or [])
        item = next((r for r in all_rows if isinstance(r, dict) and r.get("video_id") == video_id), None)
        if item is None:
            raise MediaNotFoundError("unknown_video_id", "No curated podcast item has that video_id.")
        audio_url = str(item.get("audio_source_url") or "").strip()

    safe_url = _validate_podcast_audio_url(audio_url, engage_api=engage_api)
    root = downloads_root(media_dir)
    root.mkdir(parents=True, exist_ok=True)
    final_path = root / f"{video_id}.m4a"
    job_path = root / f"{video_id}.audio.job.json"
    cur_now = now or utc_now()

    if final_path.exists() and final_path.stat().st_size > 0:
        job = {"video_id": video_id, "kind": "audio", "status": "ready", "reason": None, "updated_at_utc": iso_z(cur_now)}
        _atomic_write_json(job_path, job)
        return job

    _atomic_write_json(job_path, {
        "video_id": video_id,
        "kind": "audio",
        "status": "downloading",
        "reason": None,
        "updated_at_utc": iso_z(cur_now),
    })

    class _SafePodcastRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _validate_podcast_audio_url(newurl, engage_api=engage_api)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    use_opener = podcast_opener or urllib.request.build_opener(_SafePodcastRedirect)
    tmp_raw = root / f".tmp_{video_id}_raw_{os.getpid()}"
    tmp_out = root / f".tmp_{video_id}_out_{os.getpid()}.m4a"

    try:
        req = urllib.request.Request(safe_url, headers={"User-Agent": "lifeos-media-curator/1.0"})
        total = 0
        with use_opener.open(req, timeout=min(timeout, 60.0)) as resp, open(tmp_raw, "wb") as fh:
            if getattr(resp, "status", 200) >= 300:
                raise MediaError("podcast_download_failed", f"Podcast audio returned HTTP {getattr(resp, 'status', 0)}")
            while True:
                chunk = resp.read(65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_PODCAST_BYTES:
                    raise MediaError("podcast_too_large", "Podcast audio exceeds maximum size cap.")
                fh.write(chunk)
        if total <= 0:
            raise MediaError("podcast_download_failed", "Downloaded podcast audio was empty.")

        proc = subprocess.run(
            [
                ffmpeg_bin, "-y", "-loglevel", "error",
                "-i", str(tmp_raw),
                "-vn", "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart",
                str(tmp_out),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size <= 0:
            job = {
                "video_id": video_id, "kind": "audio", "status": "failed",
                "reason": f"ffmpeg exited {proc.returncode}", "updated_at_utc": iso_z(),
            }
            _atomic_write_json(job_path, job)
            return job
        os.replace(tmp_out, final_path)
    except (MediaError, urllib.error.URLError, urllib.error.HTTPError, OSError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, MediaInputError):
            raise
        job = {
            "video_id": video_id, "kind": "audio", "status": "failed",
            "reason": f"podcast fetch failed ({type(exc).__name__})", "updated_at_utc": iso_z(),
        }
        _atomic_write_json(job_path, job)
        return job
    finally:
        for p in (tmp_raw, tmp_out):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    job = {"video_id": video_id, "kind": "audio", "status": "ready", "reason": None, "updated_at_utc": iso_z()}
    _atomic_write_json(job_path, job)
    prune_downloads(media_dir)
    return job


def download_media(
    media_dir: Path,
    video_id: str,
    kind: str = "video",
    *,
    yt_dlp_bin: str = DEFAULT_YTDLP,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
    engage_api: str = DEFAULT_ENGAGE_API,
    podcast_opener: Any = None,
    timeout: float = 420.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Download ad-free SponsorBlock video (`720p` MP4) or audio (`m4a`), or podcast `m4a` audio."""
    if not MEDIA_ID_RE.fullmatch(video_id):
        raise MediaInputError("invalid_video_id", "Invalid media id.")
    if kind not in DOWNLOAD_KINDS:
        raise MediaInputError("invalid_kind", "Kind must be video or audio.")
    if PODCAST_ID_RE.fullmatch(video_id):
        if kind != "audio":
            raise MediaInputError("podcast_audio_only", "Podcast episodes support audio download only.")
        return _download_podcast_audio(
            media_dir,
            video_id,
            ffmpeg_bin=ffmpeg_bin,
            engage_api=engage_api,
            podcast_opener=podcast_opener,
            timeout=timeout,
            now=now,
        )

    root = downloads_root(media_dir)
    root.mkdir(parents=True, exist_ok=True)
    ext = "mp4" if kind == "video" else "m4a"
    final_path = root / f"{video_id}.{ext}"
    job_path = root / f"{video_id}.{kind}.job.json"
    cur_now = now or utc_now()

    if final_path.exists() and final_path.stat().st_size > 0:
        job = {"video_id": video_id, "kind": kind, "status": "ready", "reason": None, "updated_at_utc": iso_z(cur_now)}
        _atomic_write_json(job_path, job)
        return job

    _atomic_write_json(job_path, {
        "video_id": video_id,
        "kind": kind,
        "status": "downloading",
        "reason": None,
        "updated_at_utc": iso_z(cur_now),
    })

    tmp_stem = root / f".tmp_{video_id}_{kind}_{os.getpid()}"
    url = watch_url_for(video_id)
    common = [
        yt_dlp_bin,
        "--no-playlist",
        "--no-warnings",
        "--ffmpeg-location", ffmpeg_bin,
        "--sponsorblock-remove", "sponsor,selfpromo,interaction",
    ]
    if kind == "video":
        cmd = common + [
            "-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]",
            "--merge-output-format", "mp4",
            "-o", f"{tmp_stem}.%(ext)s",
            url,
        ]
    else:
        cmd = common + [
            "-f", "bestaudio[ext=m4a]/bestaudio",
            "-x", "--audio-format", "m4a",
            "-o", f"{tmp_stem}.%(ext)s",
            url,
        ]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _cleanup_tmp_stem(root, tmp_stem.name)
        job = {
            "video_id": video_id,
            "kind": kind,
            "status": "failed",
            "reason": f"download failed ({type(exc).__name__})",
            "updated_at_utc": iso_z(),
        }
        _atomic_write_json(job_path, job)
        return job

    produced = root / f"{tmp_stem.name}.{ext}"
    if proc.returncode != 0 or not produced.exists() or produced.stat().st_size <= 0:
        _cleanup_tmp_stem(root, tmp_stem.name)
        job = {
            "video_id": video_id,
            "kind": kind,
            "status": "failed",
            "reason": f"yt-dlp exited {proc.returncode}",
            "updated_at_utc": iso_z(),
        }
        _atomic_write_json(job_path, job)
        return job

    os.replace(produced, final_path)
    _cleanup_tmp_stem(root, tmp_stem.name)
    job = {
        "video_id": video_id,
        "kind": kind,
        "status": "ready",
        "reason": None,
        "updated_at_utc": iso_z(),
    }
    _atomic_write_json(job_path, job)
    prune_downloads(media_dir)
    return job


def _cleanup_tmp_stem(root: Path, prefix: str) -> None:
    for p in root.iterdir():
        if p.name.startswith(prefix):
            try:
                p.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Read-only shelf snapshot (used by GET /media)
# --------------------------------------------------------------------------- #
def _download_state_for(media_dir: Path, video_id: str) -> tuple[bool, bool, str, str | None]:
    vid_ready = resolve_stream_file(media_dir, video_id, "video") is not None
    aud_ready = resolve_stream_file(media_dir, video_id, "audio") is not None
    root = downloads_root(media_dir)
    v_job = _read_json(root / f"{video_id}.video.job.json", {})
    a_job = _read_json(root / f"{video_id}.audio.job.json", {})
    if vid_ready and aud_ready:
        return True, True, "ready", None
    if v_job.get("status") == "downloading":
        return vid_ready, aud_ready, "downloading", "video"
    if a_job.get("status") == "downloading":
        return vid_ready, aud_ready, "downloading", "audio"
    if vid_ready:
        return True, False, "ready", "video"
    if aud_ready:
        return False, True, "ready", "audio"
    if v_job.get("status") == "failed":
        return False, False, "failed", "video"
    if a_job.get("status") == "failed":
        return False, False, "failed", "audio"
    return False, False, "none", None


def shelf_snapshot(
    media_dir: Path = DEFAULT_MEDIA_DIR,
    *,
    now: datetime | None = None,
    pillar: str | None = None,
    duration: str | None = None,
    kind: str | None = None,
    bedtime: bool = False,
) -> dict[str, Any]:
    """Read-only snapshot of the curated 5-pillar Watch & Listen shelf + 7-day momentum."""
    cur_now = now or utc_now()
    filter_pillar = None
    if pillar is not None:
        if pillar == "unclassified":
            filter_pillar = "unclassified"
        else:
            filter_pillar = pillar_mod.normalize_pillar(pillar)
            if filter_pillar is None:
                raise MediaInputError("invalid_pillar", "Unknown pillar filter.")
    filter_dur = None
    if duration is not None:
        if duration not in DURATION_BUCKETS:
            raise MediaInputError("invalid_duration", f"Duration must be one of {DURATION_BUCKETS}.")
        filter_dur = duration
    filter_kind = None
    if kind is not None:
        if kind not in MEDIA_KINDS:
            raise MediaInputError("invalid_kind", f"Kind must be one of {MEDIA_KINDS}.")
        filter_kind = kind

    channels = ensure_channels(media_dir)
    status_doc = _read_json(media_dir / STATUS_NAME, None)
    catalog_doc = _read_json(media_dir / "catalog.json", {"items": []})
    inbox_doc = _read_json(media_dir / "inbox.json", {"items": []})
    hist_doc = _read_json(media_dir / "history.json", {"items": {}})
    hist_map = hist_doc.get("items") if isinstance(hist_doc.get("items"), dict) else {}

    active_by_id: dict[str, dict[str, Any]] = {}
    inbox_ids: set[str] = set()

    for raw in inbox_doc.get("items") or []:
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("video_id") or "").strip()
        if not MEDIA_ID_RE.fullmatch(vid) or _is_short_record(raw):
            continue
        h = hist_map.get(vid) if isinstance(hist_map.get(vid), dict) else None
        if h and h.get("state") in ("watched", "dismissed"):
            continue
        if raw.get("worth_watching") is False:
            continue
        inbox_ids.add(vid)
        active_by_id[vid] = dict(raw)

    for raw in catalog_doc.get("items") or []:
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("video_id") or "").strip()
        if not MEDIA_ID_RE.fullmatch(vid) or vid in active_by_id or _is_short_record(raw):
            continue
        if raw.get("worth_watching") is False:
            continue
        h = hist_map.get(vid) if isinstance(hist_map.get(vid), dict) else None
        if h and h.get("state") in ("watched", "dismissed"):
            continue
        active_by_id[vid] = dict(raw)

    per_pillar_curated: dict[str, int] = {p: 0 for p in pillar_mod.PILLAR_ORDER}
    inbox_count = 0
    finite_items: list[dict[str, Any]] = []

    ordered_raw = sorted(
        active_by_id.values(),
        key=lambda r: (
            1 if r.get("origin") == "inbox" else 0,
            int(r.get("quality_score") or 0),
            1 if (r.get("media_kind") or media_kind_of(str(r.get("video_id") or ""))) == "podcast" else 0,
            1 if r.get("origin") == "discovery" else 0,
            str(r.get("published_at_utc") or ""),
        ),
        reverse=True,
    )
    for r in ordered_raw:
        p_slug = pillar_mod.normalize_pillar(r.get("pillar"))
        is_inbox = r.get("origin") == "inbox"
        if is_inbox:
            if inbox_count >= MAX_INBOX_ITEMS:
                continue
            inbox_count += 1
        elif p_slug in per_pillar_curated:
            if per_pillar_curated[p_slug] >= PER_PILLAR_LIMIT:
                continue
            per_pillar_curated[p_slug] += 1

        vid = r["video_id"]
        mkind = r.get("media_kind") or media_kind_of(vid)
        dur_s = r.get("duration_seconds")
        dur_int = int(dur_s) if isinstance(dur_s, (int, float)) and not isinstance(dur_s, bool) and dur_s > 0 else None
        v_ready, a_ready, dl_status, dl_kind = _download_state_for(media_dir, vid)
        in_engage = bool(r.get("in_engage")) if mkind == "podcast" else False
        can_follow = mkind == "podcast" and (not in_engage) and bool(str(r.get("feed_url") or "").strip())
        bed_fit = bool(r.get("bedtime_fit", False))
        finite_items.append({
            "video_id": vid,
            "media_kind": mkind,
            "title": clean_text(r.get("title") or vid, MAX_TITLE_CHARS),
            "channel_id": str(r.get("channel_id") or ""),
            "channel_title": clean_text(r.get("channel_title") or "", 80),
            "pillar": p_slug,
            "pillar_source": r.get("pillar_source") if p_slug else None,
            "origin": r.get("origin") or "rss",
            "url": watch_url_for(vid) if mkind == "youtube" else str(r.get("url") or ENGAGE_APP_URL),
            "embed_url": embed_url_for(vid) if mkind == "youtube" else None,
            "engage_url": ENGAGE_APP_URL if mkind == "podcast" else None,
            "in_engage": in_engage,
            "can_follow_in_engage": can_follow,
            "discovery_reason": clean_text(r.get("discovery_reason") or "", MAX_REASON_CHARS) or None,
            "bedtime_fit": bed_fit,
            "published_at_utc": normalize_utc(r.get("published_at_utc"), cur_now),
            "duration_seconds": dur_int,
            "duration_bucket": duration_bucket_of(dur_int),
            "quality_score": int(r.get("quality_score") or 3),
            "why_it_matters": clean_text(r.get("why_it_matters") or "", MAX_WHY_CHARS),
            "takeaway_prompt": clean_text(r.get("takeaway_prompt") or "", MAX_PROMPT_CHARS),
            "ad_free_video_ready": v_ready if mkind == "youtube" else False,
            "ad_free_audio_ready": a_ready,
            "download_status": dl_status,
            "download_kind": dl_kind,
        })

    by_pillar = {p: 0 for p in pillar_mod.PILLAR_ORDER}
    by_pillar["unclassified"] = 0
    by_kind = {k: 0 for k in MEDIA_KINDS}
    bedtime_n = 0
    bedtime_ready_n = 0
    discovered_n = 0
    for item in finite_items:
        key = item["pillar"] or "unclassified"
        by_pillar[key] = by_pillar.get(key, 0) + 1
        by_kind[item["media_kind"]] = by_kind.get(item["media_kind"], 0) + 1
        if item["bedtime_fit"]:
            bedtime_n += 1
            if item["ad_free_audio_ready"]:
                bedtime_ready_n += 1
        if item["origin"] == "discovery":
            discovered_n += 1

    filtered = finite_items
    if filter_pillar is not None:
        filtered = [it for it in filtered if (it["pillar"] or "unclassified") == filter_pillar]
    if filter_dur is not None:
        filtered = [it for it in filtered if it["duration_bucket"] == filter_dur]
    if filter_kind is not None:
        filtered = [it for it in filtered if it["media_kind"] == filter_kind]
    if bedtime:
        filtered = [it for it in filtered if it["bedtime_fit"] is True]
        filtered.sort(
            key=lambda it: (
                1 if it["ad_free_audio_ready"] else 0,
                -(it["duration_seconds"] or 9999),
                it["quality_score"],
            ),
            reverse=True,
        )

    week_cutoff = cur_now - timedelta(days=7)
    mom_by_pillar = {p: 0 for p in pillar_mod.PILLAR_ORDER}
    recent_watched: list[dict[str, Any]] = []
    week_seconds = 0
    for vid, h in hist_map.items():
        if not isinstance(h, dict) or h.get("state") != "watched":
            continue
        w_dt = parse_utc(h.get("watched_at_utc") or h.get("updated_at_utc"))
        if w_dt is None or w_dt < week_cutoff:
            continue
        p_slug = pillar_mod.normalize_pillar(h.get("pillar"))
        if p_slug in mom_by_pillar:
            mom_by_pillar[p_slug] += 1
        d_s = h.get("duration_seconds")
        if isinstance(d_s, int) and d_s > 0:
            week_seconds += d_s
        recent_watched.append({
            "video_id": vid,
            "media_kind": h.get("media_kind") or media_kind_of(vid),
            "title": clean_text(h.get("title") or vid, MAX_TITLE_CHARS),
            "pillar": p_slug,
            "takeaway": clean_text(h.get("takeaway") or "", MAX_TAKEAWAY_CHARS),
            "watched_at_utc": iso_z(w_dt),
            "duration_seconds": d_s if isinstance(d_s, int) and d_s > 0 else None,
        })
    recent_watched.sort(key=lambda r: r["watched_at_utc"], reverse=True)

    last_curated_at_utc = None
    last_discovery_at_utc = None
    engage_shows_count = 0
    curation_mode = "not_reported"
    if isinstance(status_doc, dict):
        last_curated_at_utc = status_doc.get("last_curated_at_utc")
        last_discovery_at_utc = status_doc.get("last_discovery_at_utc")
        engage_shows_count = int(status_doc.get("engage_shows_count") or 0)
        curation_mode = str(status_doc.get("curation_mode") or "llm")

    last_dt = parse_utc(last_curated_at_utc)
    disc_dt = parse_utc(last_discovery_at_utc)
    if status_doc is None and not finite_items:
        status = "not_reported"
        reason = "media curator has not run yet — Watch shelf is unknown, not empty"
    elif status_doc is None and finite_items:
        status = "partial"
        reason = "showing saved links only; scheduled channel curation has not run yet"
    elif last_dt is None or (cur_now - last_dt).total_seconds() > MEDIA_STALE_SECONDS:
        status = "partial"
        reason = "curated shelf is stale; awaiting next scheduled refresh"
    elif curation_mode == "rule_fallback" or (isinstance(status_doc, dict) and status_doc.get("rss_errors", 0) > 0):
        status = "partial"
        reason = "some feeds or local LLM curation used rule fallback on the last run"
    else:
        status = "ok"
        reason = f"{len(finite_items)} curated pick(s) ({by_kind['youtube']} video, {by_kind['podcast']} podcast)"

    return {
        "status": status,
        "reason": reason,
        "curation_mode": curation_mode,
        "last_curated_at_utc": iso_z(last_dt) if last_dt else None,
        "last_discovery_at_utc": iso_z(disc_dt) if disc_dt else None,
        "channels_count": len(channels),
        "engage_shows_count": engage_shows_count,
        "engage_url": ENGAGE_APP_URL,
        "counts": {
            "total": len(finite_items),
            "by_pillar": by_pillar,
            "by_kind": by_kind,
            "bedtime": bedtime_n,
            "bedtime_ready": bedtime_ready_n,
            "discovered": discovered_n,
            "inbox": len(inbox_ids),
        },
        "momentum": {
            "week_watched": len(recent_watched),
            "week_minutes": round(week_seconds / 60),
            "by_pillar": mom_by_pillar,
            "recent": recent_watched[:5],
        },
        "results": filtered,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Curated 5-pillar Watch & Listen media shelf (W-103)")
    ap.add_argument("--media-dir", default=str(DEFAULT_MEDIA_DIR), help="Directory for media state & downloads")
    ap.add_argument("--curate", action="store_true", help="Fetch RSS + frontier + Engage and curate with LAN LLM")
    ap.add_argument("--discover", action="store_true", help="Force nightly interest + goal discovery across YouTube & Podcasts")
    ap.add_argument("--auto-discover", action="store_true", help="Run discovery if overdue (>=10h)")
    ap.add_argument("--prewarm-bedtime", action="store_true", help="Pre-download m4a audio for top before-bed picks")
    ap.add_argument("--save", default="", help="Save a YouTube video URL to inbox")
    ap.add_argument("--pillar", default="", help="Optional pillar slug for --save")
    ap.add_argument("--download", default="", help="Download ad-free video/audio for one media id")
    ap.add_argument("--kind", default="video", choices=DOWNLOAD_KINDS)
    ap.add_argument("--status", action="store_true", help="Print counts-only shelf summary")
    args = ap.parse_args(argv)

    mdir = Path(args.media_dir).expanduser().resolve()
    if args.save:
        item = save_media_link(mdir, args.save, pillar=args.pillar or None)
        enrich_saved_link(mdir, item["video_id"])
        print(f"saved video_id={item['video_id']} pillar={item['pillar']}")
        return 0
    if args.download:
        job = download_media(mdir, args.download, kind=args.kind)
        print(f"download video_id={job['video_id']} kind={job['kind']} status={job['status']}")
        return 0 if job["status"] == "ready" else 1
    if args.curate or args.discover or args.auto_discover or args.prewarm_bedtime:
        st = curate_shelf(
            mdir,
            discover=args.discover,
            auto_discover=args.auto_discover,
            prewarm_bedtime=args.prewarm_bedtime,
        )
        print(
            f"curated channels={st['channels_count']} engage_shows={st['engage_shows_count']} "
            f"catalog={st['catalog_count']} worth={st['worth_count']} bedtime={st['bedtime_count']} "
            f"discovered={st['discovered_count']} prewarmed={st['prewarmed_count']} "
            f"shorts_stripped={st['shorts_stripped']} mode={st['curation_mode']}"
        )
        return 0
    snap = shelf_snapshot(mdir)
    print(json.dumps({
        "status": snap["status"],
        "counts": snap["counts"],
        "momentum": {"week_watched": snap["momentum"]["week_watched"], "by_pillar": snap["momentum"]["by_pillar"]},
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
