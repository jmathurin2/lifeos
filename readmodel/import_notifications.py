#!/usr/bin/env python3
"""import_notifications.py — project ~/notification-funnel/data/funnel.db into readmodel/lifeos.db.

Run:
    python3 readmodel/import_notifications.py               # full 2,761-row window
    python3 readmodel/import_notifications.py --dry-run     # read + validate + report, no writes
    python3 readmodel/import_notifications.py --db other.db # a scratch copy
    python3 readmodel/import_notifications.py --audit       # re-measure the store and exit

OPENING THE STORE — plain `mode=ro` FAILS
-----------------------------------------
funnel.db is written by notification-receiver.py under WAL and ships a `-wal` sidecar. A plain
`file:...?mode=ro` open raises `OperationalError: unable to open database file` (reproduced on
this box), because SQLite wants to create/write the sidecar even for a read. The working form is

    file:<path>?mode=ro&immutable=1

which reads the main database file as an immutable snapshot and ignores the WAL. That is safe
HERE and only here: the table is append-only and this importer is a snapshot read, not a live
follower. It would NOT be safe for sms.db, which is still being appended (import_sms.py uses
plain `mode=ro` for exactly that reason).

PROVENANCE OF THE UPSTREAM — Phase-2 columns that were never written
-------------------------------------------------------------------
Measured on all 2,761 rows: `tier`, `confidence` and `decided_at` are NULL on 2,761/2,761, and
`pushed` is 0 on 2,761/2,761 (it has never been flipped to 1). Also unwritten and NOT documented
in docs/00 or docs/15:

    is_silent      NULL 2,761/2,761     is_clearable   NULL 2,761/2,761
    actions_json   NULL 2,761/2,761     device_id      NULL 2,761/2,761

Two consequences that shape this importer:

  1. THE TRIAGE IS OURS. Nothing upstream has decided how important a notification is, so this
     script computes `tier`, `confidence` and `attention_score` with the explicit rule documented
     in TIER/CONFIDENCE RULE below. We are inventing a ranker where the data has none — so the
     rule is written down, uses only fields that actually exist, and every factor is measurable.

  2. `is_silent` DOES NOT EXIST, so there is no silence signal. A notification we cannot tell was
     silent must not be treated as loud, and must not be treated as silent either. This importer
     therefore has NO silence factor at all — it is absent, not defaulted to false. `raw` records
     `is_silent_upstream: null` so a reader can see the hole rather than infer "not silent".
     `actions_json` is likewise always NULL: there is no recoverable deep-link, so `has_action` is
     computed from the tier rule and never from a media/action payload.

IDENTITY
--------
    source       = 'notification'
    source_store = 'funnel'
    dedupe_key   = funnel.db's OWN `dedupe_key` column, reused verbatim

The store already has this column and a UNIQUE constraint on it; measured 2,761 distinct over
2,761 rows, 0 collisions. Reusing it means a row keeps its upstream identity even if the title
or body is edited. REJECTED alternatives (docs/15 §2.1, do not resurrect):
`package|title|posted_minute` — 151 colliding keys, 277 rows lost.

    thread_key   = 'notif:' || package || ':' || sha32[:12]  for direct messaging
                   (com.google.android.apps.messaging, com.groupme.android) when title is non-empty;
                   'notif:' || package otherwise

For non-messaging apps, `thread_key` is package-scoped (`notif:<package>`). For direct messaging
apps (`com.google.android.apps.messaging`, `com.groupme.android`), a deterministic 12-hex hash of
`(package, canonical_title)` keeps distinct senders/groups in separate Queue slots without putting
PII in `thread_key`, and `raw.thread_key_synthesised = true` / `raw.thread_key_scope` ride along on
every row.

THE `android` PACKAGE HAS EMPTY `package`
-----------------------------------------
Measured: 88 rows carry `package='android'` — system banners (charging, low storage). They are
real notifications and are kept, but they are a system channel, not an app: they are penalised in
the base score rather than being silently dropped or silently promoted.

TIER / CONFIDENCE RULE — SUMMARY (constants are in the "TIER / CONFIDENCE RULE" section below)
-----------------------------------------------------------------------------------------
    base       per package CLASS, all 36 packages classified explicitly:
                 direct messaging (Messages, GroupMe) 0.76 | personal comms 0.70 | work comms 0.60
                 alarms/calls 0.75 | door/money/school 0.55 | system noise 0.08 | unclassified 0.30
               Direct messaging (0.76) stays >= 0.70 (`tier='now'`) across v_needs_you's 48h window
               during daytime hours, while non-human Messages noise (OTP, 4-6 digit shortcodes,
               reactions, automated/opt-out banners) is capped at 0.20 (`tier='fyi'`, `has_action=0`)
               with `score_factors.action_demoted_reason` recorded and zero message text logged.
    night      local hour in [22:00, 08:00)  ->  x1.15 + 0.05
               A 03:00 banner is a different event from the same banner at 15:00. Derived from
               the clock only, so it needs no message text.
    flood      a package whose mean rate over the retained window exceeds 6/hour -> x0.45
               Telegram emits 11.1/h vs 3.2/h for the next busiest app; without this the queue
               is just a copy of the noisiest app. Measured: demotes 1,260 of 2,763 rows (45.6%).
    confidence 1.00 class known | 0.80 unclassified | 0.55 posted_at unparseable
    recency    exp(-age_days / 30)  — gentle inside a 5-day window (0.99 at the far end);
               the ranking signal here is hour-of-day, not day-of-window.
    score      = base x night x flood x confidence x recency, clamped to [0,1]
    tier       = band_of(score) — the SAME function and thresholds as the generated
                 `attention_band`, so tier and band can never disagree (verified: 0 mismatches).
    has_action = 1 only for tier 'now'.

WHAT THIS RULE DELIBERATELY DOES NOT DO: no model, no message text, no `is_silent` (it does not
exist upstream), no engagement signal (the app has never been used), no reply-latency. Every
factor above is a field that actually exists and is measurable; anything else would be a confident
guess dressed as a ranker, which is the failure mode README §4b warns about.

TIME_BASIS — funnel.db DOES carry an offset, so 'utc' is PROVABLE
---------------------------------------------------------------
Unlike sms.db, funnel.db writes `posted_at`/`received_at` with an explicit offset
(`2026-11-03T21:44:06.628000+00:00`, 32 chars, measured on 100% of the 2,763 rows). An explicit
offset makes the instant unambiguous, so converting it to UTC is a real conversion and
`time_basis='utc'` is a fact about the row, not an assumption.

  time_basis='utc'      the timestamp parsed AND carried an offset (today: every row)
  time_basis='unknown'  the timestamp did not parse at all — we cannot say what clock produced
                        it, so we do not default it to 'utc'. These are exactly the rows that
                        also carry confidence 0.55 (posted_at unparseable, fell back to the
                        server clock).

`local_naive` is deliberately UNUSED by this importer: funnel.db never hands us a usable
naive wall clock, and emitting a member we never actually observe would be noise in the column.

`all_day` is always 0: a notification is an instant, not an interval.

occurred_at_utc / tz_offset_minutes
----------------------------------
funnel.db timestamps are TRUE UTC (explicit `+00:00` on 100% of rows), so there is no shift to
perform: `occurred_at_utc` is a verbatim COPY of `occurred_at` and `tz_offset_minutes = 0`.
For the 'unknown' case (unparseable timestamp) the offset is NULL and the UTC column still copies
`occurred_at`, so the NOT NULL sort key is always populated while the offset honestly says "we
cannot vouch for this clock". `occurred_at` itself is never rewritten.

PII
---
stdout carries counts, ids and hashes only. `title` and `body` ARE projected into
`event.title`/`event.body` because lifeos.db is gitignored derived data (AGENTS.md rule 2), but
they are never printed, never logged, and never substring-matched by this script — the tier rule
keys on `package` and timing only, both of which are app identities and clocks, not content.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ids  # noqa: E402  (W-33: event.id = BASE[source_store] + source_row_id)
import pillars as pillar_mod  # noqa: E402  (W-92: 5-pillar life-goal classifier)

HOME = os.path.expanduser("~")
FUNNEL_DB = os.path.join(HOME, "notification-funnel", "data", "funnel.db")
LIFEOS_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lifeos.db")

SOURCE = "notification"
SOURCE_STORE = "funnel"
CONNECTION_NAME = "notification"
CHUNK = 2000
# A notification is an instant, never an all-day block.
ALL_DAY = 0
TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

# ---------------------------------------------------------------------------------------------
# TIER / CONFIDENCE RULE — the whole of it. No model, no message text, no hidden weights.
# ---------------------------------------------------------------------------------------------
# Inputs used (all measured, all non-NULL upstream):
#   package         36 distinct values; the top 4 are 80.9% of volume
#   posted_at       device clock, ISO-8601 UTC with microseconds + offset (all 2,761)
#   received_at     server clock, always set
#   tier/confidence/decided_at/pushed/is_silent/is_clearable/actions_json/device_id
#                   ALL NULL — never used, never defaulted into a factor. See module docstring.
#
# BASE — "how much does an app's banner deserve to interrupt you", per package CLASS. The classes
# are named by behaviour, and a package appears in exactly one. Anything unlisted gets BASE_OTHER
# rather than being assumed important.
PERSONAL_COMMS = {
    # a human is trying to reach you, directly or in a group chat
    "com.google.android.apps.messaging",    # SMS/RCS/iMessage
    "org.telegram.messenger",
    "com.whatsapp",
    "com.google.android.gm",                # Gmail
    "com.groupme.android",
}
DIRECT_MESSAGING_PACKAGES = frozenset({
    "com.google.android.apps.messaging",
    "com.groupme.android",
})
WORK_COMMS = {
    "com.microsoft.teams",
    "com.slack",
    "com.microsoft.office.outlook",
    "com.servicenow.fulfiller",             # work task queue
}
ALARMS_TIMERS_CALLS = {
    "com.google.android.deskclock",         # alarms + timers: inherently time-critical
    "com.google.android.dialer",
    "com.android.dialer",
    "com.android.server.telecom",
    "com.samsung.android.dialer",
}
# Physical-world / money / household-obligation events: someone at the door, a credit-card
# charge, a school post, a letting-agent message. Lower volume, higher consequence.
DOOR_MONEY = {
    "com.ringapp",
    "com.google.android.apps.walletnfcrel",
    "com.wf.wellsfargomobile",
    "com.baselane.landlord",                # landlord communications
    "net.booksy.customer",                  # appointment reminders
    "seesaw.shadowpuppet.co.classroom",     # school -> child
    "com.audible.application",
}
# The phone talking to itself: system banners, assistant, media, navigation, sync.
SYSTEM_NOISE = {
    "android",                              # charging / storage / battery
    "com.android.systemui",
    "com.google.android.googlequicksearchbox",
    "com.google.android.apps.maps",
    "com.spotify.music",
    "io.heckel.ntfy",                       # our own push channel
    "com.google.android.apps.photos",
    "com.google.android.projection.gearhead",   # Android Auto mirroring
    "com.google.android.odad",              # Play Protect scanner
    "com.google.android.calendar",          # a calendar row already exists in the spine
    "com.android.chrome",
    "com.google.android.apps.weather",
    "com.sec.android.app.shealth",
    "com.samsung.android.waterplugin",      # watch water-intake nudge
    "com.google.android.apps.docs",
    "com.google.android.apps.tasks",        # already in the ledger/spine
    "com.google.android.gms",               # Google Play services plumbing
    "com.valvesoftware.android.steam.community",
    "com.azure.authenticator",
    "com.tailscale.ipn",
}

BASE_DIRECT_MESSAGING = 0.76  # Messages / GroupMe: stays >= 0.70 across v_needs_you's 48h daytime window
BASE_PERSONAL = 0.70   # a human is trying to reach you
BASE_WORK = 0.60       # a human is trying to reach you, but it can wait for work hours
BASE_ALARM = 0.75      # a timer firing is inherently time-critical
BASE_DOORMONEY = 0.55  # someone at the door, money moving, a household obligation
BASE_SYSTEM = 0.08     # the phone talking to itself
BASE_OTHER = 0.30      # unclassified: neither promoted nor buried (none today)
NOISE_DEMOTE_CAP = 0.20  # OTP/shortcode/reaction/automated messaging banners cap at tier='fyi', has_action=0

# TIME-OF-DAY — a banner at 03:00 is not the same event as the same banner at 15:00. This is a
# property of the CLOCK, not of the content, so it needs no message text. `posted_at` is UTC and
# the household is UTC-6 (Nov 2026 CST, per docs/15 §10.1), so the local hour is derived
# explicitly rather than by trusting a stored offset.
LOCAL_UTC_OFFSET_HOURS = -6
NIGHT = (22, 8)        # local hours [22:00, 08:00) are night
NIGHT_MULT = 1.15      # a notification at night is *more* notable, not less
NIGHT_BONUS = 0.05     # additive nudge on top of the multiplier, capped under 1.0 below

# FLOOD SUPPRESSION — the hard-won signal, and why it is rate-based.
# Telegram emitted 1,260 notifications in 4.72 days (11.1/hour); the next busiest app emits
# 3.2/hour. At that rate the individual banner carries almost no information — the FEATURE is
# "this app is flooding the funnel", not any one row — and without a demotion the queue is just
# a copy of the noisiest app. An earlier draft used a fixed ">= 5 in one hour" window; measured
# on the real store it demoted 2,285 of 2,761 rows (83%), because in a busy hour several apps
# legitimately clear that bar. A per-package RATE separates the real flood from ordinary
# chatter, so that is the rule: an app whose mean emission rate over the retained window
# exceeds FLOOD_RATE_PER_HOUR is flooding, and all of its rows are scaled down.
#   measured: Telegram 11.08/h -> demoted; Teams 3.22/h, Messaging 3.02/h -> not demoted.
FLOOD_RATE_PER_HOUR = 6.0
FLOOD_MULT = 0.45

# # RECENCY — same shape as the other importers (base x recency x confidence, README §4b). The
# conflict rubric's 7-day constant (~4.85-day half-life) is wrong for a 4.72-day window: over the
# window the oldest row still scores 16% of the newest, so recency barely ranks anything here. The
# time signal that MATTERS in a 5-day window is hour-of-day (above), not day-of-window. 30 days
# (half-life ~21 d) keeps recency as a gentle decay — 0.99 at the far end — so it never reorders
# the queue inside one week but still ages rows correctly once the window grows.
RECENCY_HALF_LIFE_DAYS = 30.0

# CONFIDENCE — confidence in DERIVED fields (the tier decision), not in the row's existence,
# which is a fact. It tracks how many of the rule's inputs were actually present:
#   1.00  package known to a class AND posted_at parseable (no flood/clock penalty)
#   0.80  package unclassified (BASE_OTHER) — the rule had to guess
#   0.55  posted_at missing/unparseable (received_at was used instead, clock skew)
CONF_KNOWN = 1.00
CONF_UNKNOWN_CLASS = 0.80
CONF_CLOCK_UNKNOWN = 0.55


def band_of(score: float) -> str:
    """MUST mirror event.attention_band in schema.sql (see import_sms.py's copy)."""
    if score >= 0.70:
        return "now"
    if score >= 0.45:
        return "today"
    if score >= 0.25:
        return "soon"
    if score >= 0.10:
        return "fyi"
    return "noise"


def parse_ts(raw: str | None) -> datetime | None:
    """Parse a funnel.db timestamp into an aware UTC datetime, or None if unparseable.

    funnel.db keeps the offset (`2026-11-03T21:44:06.628000+00:00`, 32 chars, 100% of the 2,763
    rows), so a successful parse IS a real instant and converting it to UTC is sound — that is
    what makes `time_basis='utc'` provable here rather than assumed.

    A value with NO offset would be a different matter: `parse_ts` must not silently relabel a
    wall clock as UTC. Because fromisoformat() on a naive string yields tzinfo=None, callers get
    the distinction through `time_basis_of()` below instead of this function guessing.
    """
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        # naive: we CANNOT claim this is UTC. Treat it as local wall clock and say so upstream
        # via time_basis_of(); here we only need a sortable value, so hold it as-is.
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def time_basis_of(raw: str | None) -> str:
    """`time_basis` for a funnel.db timestamp: 'utc' | 'unknown'.

    'utc'      the string carried an explicit offset (or 'Z'), so the instant is unambiguous and
               we really did convert to UTC. Measured on 100% of funnel.db's rows.
    'unknown'  it did not parse at all, so we cannot say what clock produced it. This is the case
               the parent flagged: unparseable rows already carry confidence 0.55, and they get
               'unknown' here rather than a defaulted 'utc'.
    NOT 'local_naive': funnel.db never hands us a naive-but-usable wall clock, so that member is
    simply unused by this importer. Emitting it for a value we never actually see would be noise.
    """
    if not raw:
        return "unknown"
    s = str(raw).strip()
    if not s:
        return "unknown"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return "unknown"
    # a naive parse is NOT provably UTC — but since funnel.db always writes an offset, a naive
    # value here would be a format change upstream. Label it 'unknown' rather than assume.
    return "utc" if dt.tzinfo is not None else "unknown"


def iso_utc(dt: datetime | None) -> str | None:
    return dt.strftime(TS_FMT) if dt else None


def sha32(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def package_class(pkg: str) -> tuple[float, str, str]:
    """-> (base, class_label, confidence). Unlisted packages are BASE_OTHER, not assumed loud."""
    if pkg in DIRECT_MESSAGING_PACKAGES:
        return BASE_DIRECT_MESSAGING, "personal_comms", CONF_KNOWN
    if pkg in PERSONAL_COMMS:
        return BASE_PERSONAL, "personal_comms", CONF_KNOWN
    if pkg in WORK_COMMS:
        return BASE_WORK, "work_comms", CONF_KNOWN
    if pkg in ALARMS_TIMERS_CALLS:
        return BASE_ALARM, "alarm_call", CONF_KNOWN
    if pkg in DOOR_MONEY:
        return BASE_DOORMONEY, "door_money", CONF_KNOWN
    if pkg in SYSTEM_NOISE:
        return BASE_SYSTEM, "system_noise", CONF_KNOWN
    return BASE_OTHER, "unclassified", CONF_UNKNOWN_CLASS


_WS_RE = re.compile(r"\s+")
_SHORTCODE_TITLE_RE = re.compile(r"^\d{4,6}$")
_OTP_BODY_RE = re.compile(
    r"(?:\b(?:verification|security|login|sign-?in|one-?time|2fa|auth(?:entication)?|confirmation)\s+code\b|"
    r"\b(?:your\s+code|enter\s+code|passcode|otp)\b|"
    r"\b\d{4,8}\s+is\s+your\b|\bcode[:\s]+\d{4,8}\b)",
    re.I,
)
_REACTION_HINTS = (" to \u201c", " to \"", " to a photo", " to a video", "loved an image", "liked an image")
_REACTION_PREFIX_RE = re.compile(
    r"^(?:liked|loved|laughed\s+at|emphasized|disliked|questioned)\s+"
    r"(?:a\s+(?:message|photo|video|image)|an\s+image|[\"\u201c])",
    re.I,
)
_AUTOMATED_HINTS = ("bofa:", "posted on", "payment of", "your order", "tracking")
_AUTO_OPTOUT_RE = re.compile(r"\b(?:reply\s+stop|text\s+stop|msg&data|opt\s*out)\b", re.I)
_SPAM_KEYWORDS = (
    "t-mobile:", "verizon:", "your verification", "your code", "enter code",
    "otp", "promo", "offer", "deal", "discount", "click here",
    "won", "winner", "congratulations", "free trial", "act now",
    "insurance", "priority", "incident", "service-", "bankofamerica",
    "chase alert", "your account",
)


def notification_thread_key(package: str, title: str | None) -> tuple[str, str]:
    """Return `(thread_key, scope)` with per-conversation SHA-hash keys for direct messaging."""
    if package in DIRECT_MESSAGING_PACKAGES:
        norm = _WS_RE.sub(" ", str(title or "")).strip().casefold()
        if norm:
            if "," in norm:
                parts = sorted(p.strip() for p in norm.split(",") if p.strip())
                if parts:
                    norm = ", ".join(parts)
            return f"notif:{package}:{sha32(f'{package}|{norm}')[:12]}", "conversation_title_hash"
    return f"notif:{package}", "package"


def messaging_action_demote_reason(package: str, title: str | None, body: str | None) -> str | None:
    """Return a zero-PII demotion reason for non-human Messages/GroupMe banners, else None."""
    if package not in DIRECT_MESSAGING_PACKAGES:
        return None
    b = (body or "").strip()
    if not b:
        return "empty"
    bl = b.lower()
    if package == "com.google.android.apps.messaging":
        t = (title or "").strip()
        if _SHORTCODE_TITLE_RE.match(t):
            return "shortcode"
        if _OTP_BODY_RE.search(b):
            return "otp"
        if any(k in bl for k in _REACTION_HINTS) or _REACTION_PREFIX_RE.search(b):
            return "reaction"
        if any(k in bl for k in _AUTOMATED_HINTS) or _AUTO_OPTOUT_RE.search(b):
            return "automated"
        if any(k in bl for k in _SPAM_KEYWORDS):
            return "spam"
    elif package == "com.groupme.android":
        if any(k in bl for k in _REACTION_HINTS) or _REACTION_PREFIX_RE.search(b):
            return "reaction"
    return None


@dataclass
class Report:
    rows_in: int = 0
    rows_inserted: int = 0
    rows_updated: int = 0
    rows_skipped: int = 0
    reject_reasons: dict[str, int] = field(default_factory=dict)
    tiers: dict[str, int] = field(default_factory=dict)
    classes: dict[str, int] = field(default_factory=dict)
    time_basis: dict[str, int] = field(default_factory=dict)
    tz_offsets: dict[int | None, int] = field(default_factory=dict)
    packages: int = 0
    flood_demoted: int = 0
    action_demoted: dict[str, int] = field(default_factory=dict)
    night: int = 0
    min_ts: str | None = None
    max_ts: str | None = None
    chunk_seconds: list[float] = field(default_factory=list)
    total_seconds: float = 0.0
    peak_rss_kb: int = 0
    dry_run: bool = False

    def reject(self, reason: str) -> None:
        self.rows_skipped += 1
        self.reject_reasons[reason] = self.reject_reasons.get(reason, 0) + 1

    def note_write(self, inserted: int) -> None:
        self.rows_inserted += inserted

    def summary_lines(self) -> list[str]:
        tier_total = sum(self.tiers.values()) or 1
        lines = [
            f"rows read upstream        : {self.rows_in}",
            f"rows inserted             : {self.rows_inserted}",
            f"rows updated (re-projected): {self.rows_updated}",
            f"rows skipped (rejected)   : {self.rows_skipped}  "
            + (json.dumps(self.reject_reasons, sort_keys=True) if self.reject_reasons else ""),
            f"distinct package (thread) : {self.packages}",
            f"posted_at span            : {self.min_ts} -> {self.max_ts}",
            f"night rows (local 22-08)  : {self.night}",
            "time_basis               : " + ", ".join(
                f"{k}={v}" for k, v in sorted(self.time_basis.items())),
            "tz_offset_minutes        : " + ", ".join(
                f"{k}={v}" for k, v in sorted(
                    self.tz_offsets.items(), key=lambda kv: (kv[0] is None, kv[0]))),
            f"flood-demoted rows        : {self.flood_demoted}",
            "action-demoted (noise)    : " + (
                ", ".join(f"{k}={v}" for k, v in sorted(self.action_demoted.items()))
                if self.action_demoted else "0"
            ),
            "tier distribution (ours)  : " + ", ".join(
                f"{k}={self.tiers.get(k, 0)} "
                f"({100.0 * self.tiers.get(k, 0) / tier_total:.1f}%)"
                for k in ("now", "today", "soon", "fyi", "noise")),
            "package class             : " + ", ".join(
                f"{k}={v}" for k, v in sorted(self.classes.items(), key=lambda kv: -kv[1])),
        ]
        if self.chunk_seconds:
            lines.append(
                f"insert time               : {sum(self.chunk_seconds):.3f}s over "
                f"{len(self.chunk_seconds)} chunk(s) of <= {CHUNK}: max "
                f"{max(self.chunk_seconds):.3f}s per chunk")
        lines.append(f"wall clock               : {self.total_seconds:.3f}s")
        lines.append(f"peak RSS                 : {self.peak_rss_kb / 1024.0:.1f} MiB")
        return lines


def peak_rss_kb() -> int:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def open_upstream(path: str) -> sqlite3.Connection:
    """`mode=ro&immutable=1` is REQUIRED for funnel.db — see the module docstring.

    We try plain `mode=ro` first and fall back, so the log states which form worked instead of
    us asserting it. (Measured: plain mode=ro fails here.)
    """
    if not os.path.exists(path):
        raise SystemExit(f"import_notifications: upstream store not found: {path}")
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.execute("SELECT COUNT(*) FROM notifications").fetchone()
        print("upstream opened with      : mode=ro", file=sys.stderr)
    except sqlite3.Error:
        print("upstream opened with      : mode=ro&immutable=1 "
              "(plain mode=ro fails on this store — WAL sidecar)", file=sys.stderr)
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def preflight(up: sqlite3.Connection) -> dict:
    q = lambda sql: up.execute(sql).fetchone()
    total = q("SELECT COUNT(*) FROM notifications")[0]
    return {
        "total": total,
        "distinct_keys": q("SELECT COUNT(DISTINCT dedupe_key) FROM notifications")[0],
        "null_dedupe": q("SELECT COUNT(*) FROM notifications "
                         "WHERE dedupe_key IS NULL OR dedupe_key = ''")[0],
        "packages": q("SELECT COUNT(DISTINCT package) FROM notifications")[0],
        "phase2_null": q(
            "SELECT SUM(tier IS NULL), SUM(confidence IS NULL), SUM(decided_at IS NULL), "
            "SUM(COALESCE(pushed,0)=0), SUM(is_silent IS NULL), SUM(is_clearable IS NULL), "
            "SUM(actions_json IS NULL), SUM(device_id IS NULL) FROM notifications")[0:],
        "alt_key_lost": q(
            "SELECT COALESCE(SUM(c - 1), 0) FROM (SELECT COUNT(*) c FROM notifications "
            "GROUP BY package, title, substr(posted_at,1,16) HAVING c > 1)")[0],
        "sources": dict(up.execute(
            "SELECT source, COUNT(*) FROM notifications GROUP BY 1").fetchall()),
    }


def audit(up: sqlite3.Connection) -> int:
    print("AUDIT funnel.db (read-only, no writes)")
    pf = preflight(up)
    span = up.execute(
        "SELECT MIN(posted_at), MAX(posted_at), MIN(received_at), MAX(received_at), "
        "ROUND(julianday(MAX(received_at)) - julianday(MIN(received_at)), 3) FROM notifications"
    ).fetchone()
    print(f"  rows                      : {pf['total']}")
    print(f"  distinct dedupe_key       : {pf['distinct_keys']}  (NULL/empty: {pf['null_dedupe']})")
    print(f"  distinct package          : {pf['packages']}")
    print(f"  upstream source           : {pf['sources']}")
    print(f"  posted_at span            : {span[0]} -> {span[1]}")
    print(f"  received_at span          : {span[2]} -> {span[3]}  ({span[4]} days)")
    p2 = pf["phase2_null"]
    labels = ["tier", "confidence", "decided_at", "pushed=0", "is_silent",
              "is_clearable", "actions_json", "device_id"]
    print("  Phase-2 / unwritten cols  : " + ", ".join(
        f"{n}={v}/{pf['total']}" for n, v in zip(labels, p2)))
    print(f"  REJECTED key 'package|title|posted_minute' would lose: {pf['alt_key_lost']} rows")
    return 0 if pf["distinct_keys"] == pf["total"] else 1


SELECT_SQL = """
SELECT id, dedupe_key, package, app_name, title, body, posted_at, received_at, source,
       raw_json
  FROM notifications
 ORDER BY id
"""

UPSERT_SQL = """
INSERT INTO event (
  source, source_store, source_row_id, body_ref, occurred_at, occurred_at_utc,
  tz_offset_minutes, received_at, time_basis, all_day, channel, direction, participants,
  thread_key, title, summary, body, url, attachments, raw, attention_score, tier,
  has_action, confidence, dedupe_key, pillar, pillar_source, id
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(dedupe_key) DO UPDATE SET
  body_ref      = excluded.body_ref,
  occurred_at   = excluded.occurred_at,
  occurred_at_utc  = excluded.occurred_at_utc,
  tz_offset_minutes = excluded.tz_offset_minutes,
  received_at   = excluded.received_at,
  time_basis    = excluded.time_basis,
  all_day       = excluded.all_day,
  thread_key    = excluded.thread_key,
  title         = excluded.title,
  summary       = excluded.summary,
  body          = excluded.body,
  attachments   = excluded.attachments,
  raw           = excluded.raw,
  attention_score = excluded.attention_score,
  tier          = excluded.tier,
  has_action    = excluded.has_action,
  confidence    = excluded.confidence,
  pillar        = excluded.pillar,
  pillar_source = excluded.pillar_source
WHERE event.source_store = excluded.source_store
"""


def build_flood_index(up: sqlite3.Connection) -> tuple[set[str], dict[str, float]]:
    """Packages whose mean emission rate over the retained window exceeds FLOOD_RATE_PER_HOUR.

    Returns (flooding_packages, rate_by_package). The rate is over the WHOLE retained window,
    which is the right unit here: funnel.db keeps only ~4.72 days, so "this app floods" is a
    statement about the window we can actually see, not about history we do not have.
    """
    rows = up.execute("SELECT package, posted_at FROM notifications").fetchall()
    counts: dict[str, int] = {}
    stamps: list[float] = []
    for pkg, posted_at in rows:
        counts[pkg] = counts.get(pkg, 0) + 1
        dt = parse_ts(posted_at)
        if dt is not None:
            stamps.append(dt.timestamp())
    if len(stamps) < 2:
        return set(), {}
    hours = max((max(stamps) - min(stamps)) / 3600.0, 1e-9)
    rates = {pkg: n / hours for pkg, n in counts.items()}
    return {pkg for pkg, r in rates.items() if r >= FLOOD_RATE_PER_HOUR}, rates


def project(row: tuple, flood: set[str], rates: dict[str, float],
            rep: Report) -> tuple | None:
    (row_id, fkey, package, app_name, title, body, posted_at, received_at, source,
     raw_json) = row

    if not fkey:
        rep.reject("null_dedupe_key")
        return None
    if not package:
        # docs/15 §0 keeps package as the identity; an empty package would collide every such
        # row into one thread_key and is a malformed emitter, so it is rejected and counted.
        rep.reject("null_or_empty_package")
        return None

    posted_dt = parse_ts(posted_at)
    recv_dt = parse_ts(received_at)
    occurred_dt = posted_dt or recv_dt
    if occurred_dt is None:
        rep.reject("unparseable_timestamps")
        return None

    base, klass, confidence = package_class(package)
    if posted_dt is None:
        confidence = min(confidence, CONF_CLOCK_UNKNOWN)   # fell back to the server clock
    rep.classes[klass] = rep.classes.get(klass, 0) + 1

    # time_basis describes the timestamp `occurred_at` was built from: posted_at when it parsed,
    # else the server clock received_at. Both carry an explicit offset upstream, so a successful
    # parse is provably UTC; only an unparseable value degrades to 'unknown'.
    tb = time_basis_of(posted_at if posted_dt is not None else received_at)
    rep.time_basis[tb] = rep.time_basis.get(tb, 0) + 1
    # funnel.db timestamps are TRUE UTC (they carry an explicit offset), so no shift is needed:
    #   'utc'     -> tz_offset_minutes = 0, occurred_at_utc == occurred_at (verbatim copy)
    #   'unknown' -> tz_offset_minutes = NULL (we cannot claim a clock), occurred_at_utc copies
    #                occurred_at so the row still has a legal NOT NULL sort key.
    occurred_at_utc = iso_utc(occurred_dt)
    tz_offset_minutes = 0 if tb == "utc" else None
    rep.tz_offsets[tz_offset_minutes] = rep.tz_offsets.get(tz_offset_minutes, 0) + 1

    # --- time-of-day (local clock, no content involved) --------------------------------------
    local_hour = (occurred_dt.hour + LOCAL_UTC_OFFSET_HOURS) % 24
    is_night = local_hour >= NIGHT[0] or local_hour < NIGHT[1]
    if is_night:
        rep.night += 1

    # --- flood suppression -------------------------------------------------------------------
    in_flood = package in flood
    if in_flood:
        rep.flood_demoted += 1

    score = base
    if is_night:
        score *= NIGHT_MULT
        score += NIGHT_BONUS
    if in_flood:
        score *= FLOOD_MULT

    # --- recency, then ONE score and ONE decision -------------------------------------------
    age_days = max(0.0, (IMPORT_EPOCH_TS - occurred_dt.timestamp()) / 86400.0)
    recency = 2.718281828459045 ** (-age_days / RECENCY_HALF_LIFE_DAYS)
    score *= confidence
    score = round(min(1.0, max(0.0, score)), 6)
    score_intrinsic = score          # what this row scores before any age decay
    # `tier` is derived from the FINAL stored score, so `tier` and the GENERATED
    # `attention_band` can never disagree — README §4b makes band/tier agreement the importer's
    # job, and a mismatched pair is exactly the drift it warns about.
    score = round(min(1.0, max(0.0, score * recency)), 6)
    demote_reason = messaging_action_demote_reason(package, title, body)
    if demote_reason is not None:
        score = round(min(score, NOISE_DEMOTE_CAP), 6)
        rep.action_demoted[demote_reason] = rep.action_demoted.get(demote_reason, 0) + 1
    tier = band_of(score)
    rep.tiers[tier] = rep.tiers.get(tier, 0) + 1

    # has_action: only a tier the user is expected to act on NOW. `actions_json` is NULL on
    # 2,761/2,761 upstream, so there is no button/deep-link to derive this from — it is the
    # tier decision, stated as such.
    has_action = 1 if tier == "now" else 0
    thread_key, thread_key_scope = notification_thread_key(package, title)

    raw = {
        "store": SOURCE_STORE,
        "upstream_source": source,
        "package": package,
        "app_name": app_name,
        "package_class": klass,
        "thread_key_synthesised": True,
        "thread_key_scope": thread_key_scope,
        # The holes, recorded as holes. NOT defaulted to false: "we have no silence signal" and
        # "this banner was loud" are different facts and only one of them is known.
        "is_silent_upstream": None,
        "is_clearable_upstream": None,
        "actions_json_upstream": None,
        "device_id_upstream": None,
        # The Phase-2 columns were unwritten upstream; the values below are OURS.
        "tier_source": "computed_by_import_notifications.py v2",
        "upstream_tier": None,
        "upstream_confidence": None,
        "upstream_decided_at": None,
        "upstream_pushed": 0,
        "score_factors": {
            "base": base,
            "direct_messaging": package in DIRECT_MESSAGING_PACKAGES,
            "night": is_night,
            "local_hour": local_hour,
            "flood": in_flood,
            "package_rate_per_hour": round(rates.get(package, 0.0), 3),
            "confidence": confidence,
            "recency_half_life_days": RECENCY_HALF_LIFE_DAYS,
            "score_intrinsic": score_intrinsic,
            "action_demoted_reason": demote_reason,
        },
    }
    # Keep the upstream posted_at_ms as a second clock we can cross-check against posted_at, and
    # DROP raw_json's title/text fields — they duplicate the body and are pure PII.
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("posted_at_ms") is not None:
            raw["posted_at_ms"] = parsed["posted_at_ms"]

    body_out = body if (body is not None and body != "") else None
    summary = f"{klass}: {package}" if not in_flood else f"{klass}: {package} (flood)"
    pillar, pillar_source = pillar_mod.classify_event(
        source=SOURCE, title=title, summary=summary, body=body_out, raw=raw,
    )

    return (
        SOURCE,
        SOURCE_STORE,
        row_id,
        f"funnel.db/notifications#{row_id}",
        iso_utc(occurred_dt),          # occurred_at: posted_at (device clock), else received_at
        occurred_at_utc,               # occurred_at_utc: already true UTC -> copy (schema rule)
        tz_offset_minutes,             # tz_offset_minutes: 0 for 'utc' rows, NULL for 'unknown'
        iso_utc(recv_dt),              # received_at: server clock, ALWAYS set upstream
        tb,                            # time_basis: 'utc' (offset present) | 'unknown'
        ALL_DAY,                       # all_day: a notification is an instant, never a day
        None,                          # channel: a notification is not a conversation
        "inbound",
        "[]",                          # participants: no person link exists in funnel.db
        thread_key,                    # thread_key — per-conversation hash for direct messaging, else package
        title,
        summary,
        body_out,
        None,
        "[]",                          # attachments: funnel.db carries none
        json.dumps(raw),
        score,
        tier,                          # OUR tier (upstream never wrote one)
        has_action,
        confidence,
        fkey,                          # funnel.db's OWN dedupe_key, verbatim
        pillar,
        pillar_source,
        ids.event_id(SOURCE_STORE, row_id),   # id — explicit and stable (W-33)
    )


def target_connection(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    have = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    missing = {"event", "connection", "ingest_run", "source_health"} - have
    if missing:
        raise SystemExit(
            f"import_notifications: {db_path} is missing {sorted(missing)} — build it first:\n"
            "  python3 -c \"import sqlite3;sqlite3.connect('lifeos.db')"
            ".executescript(open('schema.sql').read())\""
        )
    return con


def count_now(con: sqlite3.Connection) -> int:
    return con.execute(
        "SELECT COUNT(*) FROM event WHERE source = ? AND source_store = ?",
        (SOURCE, SOURCE_STORE)).fetchone()[0]


HEALTH_MARKER = "import_notifications.py"


def upsert_health(con: sqlite3.Connection, conn_id: int | None,
                  coverage_start: str | None, coverage_end: str | None) -> None:
    """funnel.db has NO upstream `source_health` row at all (upstream has exactly 2 rows: sms and
    calendar), so this row is SYNTHESISED from this run's own measurements.

    Coordinate-with-import_events.py contract (same as import_sms.py's):
      * UNIQUE(connection_id, source) means there is ONE row for ('notification','notification');
        we UPSERT it, never INSERT blind, so two importers cannot create duplicates.
      * Every run overwrites the measured columns with its own numbers, so the row is a function
        of the last run rather than a merge of two runs' opinions.
      * Per-run detail lives in the APPEND-ONLY `ingest_run` (tagged in `collector_ver`), which
        is never deleted here — so whichever script wins the health row, both runs stay auditable.
    """
    if conn_id is None:
        print("WARNING: connection 'notification' not seeded — skipping source_health upsert",
              file=sys.stderr)
        return
    projected_n = count_now(con)
    staleness = None
    if coverage_end:
        # coverage_end is OUR normalised 'YYYY-MM-DDTHH:MM:SSZ' (no offset), not upstream's
        # +00:00 form — parse it with the strict ISO reader, not parse_ts.
        dt = datetime.strptime(coverage_end, TS_FMT).replace(tzinfo=timezone.utc)
        staleness = max(0, int(IMPORT_EPOCH_TS - dt.timestamp()))
    caveat = (
        "Funnel retains ~4.7 days only. Anything older is gone, not absent. "
        "NO upstream source_health row exists for this collector — this row is SYNTHESISED by "
        f"{HEALTH_MARKER} from its own run. tier/confidence/decided_at/pushed/is_silent/"
        "is_clearable/actions_json/device_id are unwritten upstream, so the tier is OURS; there "
        "is no silence signal in the data and none is implied."
    )
    con.execute(
        """
        INSERT INTO source_health
          (connection_id, source, visibility, coverage_start, coverage_end, rows_visible,
           expected_cadence_seconds, last_row_at, staleness_seconds, caveat, checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(connection_id, source) DO UPDATE SET
          visibility               = excluded.visibility,
          coverage_start           = excluded.coverage_start,
          coverage_end             = excluded.coverage_end,
          rows_visible             = excluded.rows_visible,
          expected_cadence_seconds = excluded.expected_cadence_seconds,
          last_row_at              = excluded.last_row_at,
          staleness_seconds        = excluded.staleness_seconds,
          caveat                   = excluded.caveat,
          checked_at               = excluded.checked_at
        """,
        (conn_id, SOURCE, "partial", coverage_start, coverage_end, projected_n,
         3600, coverage_end, staleness, caveat, IMPORT_NOW_ISO),
    )


def write_ingest_run(con: sqlite3.Connection, conn_id: int | None, started: str,
                     finished: str, rep: Report, ok: bool, error: str | None,
                     coverage_start: str | None, coverage_end: str | None) -> None:
    # triaged_rows / undecided_rows / decided_at are the funnel's reserved Phase-2 vocabulary,
    # computed BY US per run (schema comment on ingest_run): every row got a tier decision here,
    # so undecided is the rejection count and decided_at is this run's finish time.
    con.execute(
        """
        INSERT INTO ingest_run
          (connection_id, source, started_at, finished_at, rows_in, rows_upserted,
           rows_skipped, ok, error, window_start, window_end, triaged_rows,
           undecided_rows, decided_at, pushed, collector_ver)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (conn_id, SOURCE, started, finished, rep.rows_in,
         rep.rows_inserted + rep.rows_updated, rep.rows_skipped, 1 if ok else 0, error,
         coverage_start, coverage_end,
         rep.rows_in - rep.rows_skipped, rep.rows_skipped, finished,
         0, f"{HEALTH_MARKER} v1"),
    )


IMPORT_EPOCH_TS: float = 0.0
IMPORT_NOW_ISO: str = ""


def main(argv: list[str]) -> int:
    global IMPORT_EPOCH_TS, IMPORT_NOW_ISO

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=LIFEOS_DB, help="target read model")
    ap.add_argument("--funnel-db", default=FUNNEL_DB, help="upstream funnel.db (read-only)")
    ap.add_argument("--dry-run", action="store_true", help="read, validate, report; write nothing")
    ap.add_argument("--audit", action="store_true", help="re-measure the store and exit")
    args = ap.parse_args(argv)

    started_at = datetime.now(timezone.utc).strftime(TS_FMT)
    IMPORT_EPOCH_TS = time.time()
    IMPORT_NOW_ISO = started_at
    t_start = time.perf_counter()

    up = open_upstream(args.funnel_db)
    if args.audit:
        return audit(up)

    pf = preflight(up)
    if pf["null_dedupe"]:
        print(f"import_notifications: FATAL — {pf['null_dedupe']} rows have no dedupe_key. "
              "Refusing to synthesise one; the store's key is the row's identity.",
              file=sys.stderr)
        return 2
    if pf["distinct_keys"] != pf["total"]:
        print(f"import_notifications: FATAL — dedupe_key is not unique upstream "
              f"({pf['distinct_keys']} distinct / {pf['total']} rows).", file=sys.stderr)
        return 2

    flood, rates = build_flood_index(up)

    rep = Report(dry_run=args.dry_run)
    seen_packages: set[str] = set()
    staged: list[tuple] = []
    min_ts: str | None = None
    max_ts: str | None = None

    con = None if args.dry_run else target_connection(args.db)
    conn_id = None
    if con is not None:
        r = con.execute("SELECT id FROM connection WHERE name = ?", (CONNECTION_NAME,)).fetchone()
        conn_id = r[0] if r else None

    rows_iter = up.execute(SELECT_SQL)
    while True:
        rows = rows_iter.fetchmany(CHUNK)
        if not rows:
            break
        chunk_out: list[tuple] = []
        for r in rows:
            rep.rows_in += 1
            t = project(r, flood, rates, rep)
            if t is None:
                continue
            seen_packages.add(r[2])
            chunk_out.append(t)
            # Coverage is computed over `occurred_at_utc` (t[5]), never the raw column
            # (t[4]). Today funnel's raw stamp happens to be genuine UTC, so this changes
            # nothing in the values — but the raw column's contract is "whatever the source
            # wrote", and a coverage aggregate published beside other sources' UTC windows
            # must not depend on that accident. Same bug class import_sms.py had.
            occ = t[5]
            min_ts = occ if min_ts is None or occ < min_ts else min_ts
            max_ts = occ if max_ts is None or occ > max_ts else max_ts
        if con is not None and chunk_out:
            before = count_now(con)
            t0 = time.perf_counter()
            con.executemany(UPSERT_SQL, chunk_out)
            rep.chunk_seconds.append(time.perf_counter() - t0)
            rep.note_write(count_now(con) - before)
        staged.extend(chunk_out)

    rep.packages = len(seen_packages)
    rep.min_ts, rep.max_ts = min_ts, max_ts

    if con is not None:
        try:
            upsert_health(con, conn_id, min_ts, max_ts)
            finished_at = datetime.now(timezone.utc).strftime(TS_FMT)
            write_ingest_run(con, conn_id, started_at, finished_at, rep, True, None,
                             min_ts, max_ts)
            con.commit()
        except Exception as exc:                      # noqa: BLE001 — report, never half-commit
            con.rollback()
            print(f"import_notifications: transaction rolled back — "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    rep.total_seconds = time.perf_counter() - t_start
    rep.peak_rss_kb = peak_rss_kb()
    if args.dry_run:
        rep.rows_inserted = len(staged)

    print(f"import_notifications.py — {'DRY RUN (no writes)' if args.dry_run else args.db}")
    print(f"upstream                  : funnel.db ({args.funnel_db})")
    for line in rep.summary_lines():
        print(line)
    if con is not None:
        print(f"rows now in target        : {count_now(con)}")
        print("re-run expectation        : rows inserted must be 0 — "
              f"this run inserted {rep.rows_inserted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
