#!/usr/bin/env python3
"""Canonical 5-pillar life-goal taxonomy & deterministic classifier (PRJ-16, W-92).

WHY THIS FILE EXISTS
====================
LifeOS used to organize almost everything by technical source (SMS, Gmail, Ledger, Infra),
which makes day-to-day triage feel noisy and disconnected from Jonathan's life goals.
This module is the single source of truth for the 5 confirmed ADHD-friendly life pillars:

  1. faith_people       — Faith & People (spiritual growth, spouse/family, encouraging others)
  2. health             — Health (physical habits, workouts, sleep, medical/dental, energy)
  3. career             — Career (work comms, professional growth, job search)
  4. creative_learning  — Creative & Learning (creative projects, music/writing, French)
  5. life_ops           — Life Ops (organization, bills, logistics, errands, homelab/infra)

HONESTY (G5)
============
* Every classifier returns `(pillar, pillar_source)` where `pillar` is one of the 5 closed
  slugs or `None`, and `pillar_source` is `'rule'`, `'llm'`, `'override'`, or `None`.
* `(None, None)` is a first-class, honest answer: when no rule matches an ambiguous row,
  this module returns `(None, None)` rather than silently dumping it into `life_ops`.
* Pure Python, zero network, zero LLM calls, zero personal text printed or logged.
"""
from __future__ import annotations

import json
import re
from typing import Any

PILLARS: tuple[dict[str, Any], ...] = (
    {"slug": "faith_people", "label": "Faith & People", "short_label": "Faith & People", "position": 0},
    {"slug": "health", "label": "Health", "short_label": "Health", "position": 1},
    {"slug": "career", "label": "Career", "short_label": "Career", "position": 2},
    {"slug": "creative_learning", "label": "Creative & Learning", "short_label": "Creative", "position": 3},
    {"slug": "life_ops", "label": "Life Ops", "short_label": "Life Ops", "position": 4},
)
PILLAR_ORDER: tuple[str, ...] = tuple(p["slug"] for p in PILLARS)
PILLAR_SLUGS: frozenset[str] = frozenset(PILLAR_ORDER)
PILLAR_BY_SLUG: dict[str, dict[str, Any]] = {p["slug"]: p for p in PILLARS}
PILLAR_SOURCES: frozenset[str] = frozenset({"rule", "llm", "override"})


def normalize_pillar(value: Any) -> str | None:
    """Return a canonical closed pillar slug, or None for anything outside the 5 pillars."""
    if not isinstance(value, str):
        return None
    slug = value.strip().lower().replace("-", "_").replace(" ", "_")
    return slug if slug in PILLAR_SLUGS else None


def normalize_pillar_pair(pillar: Any, source: Any) -> tuple[str | None, str | None]:
    """Enforce the schema invariant: both NULL or both valid."""
    p = normalize_pillar(pillar)
    if p is None:
        return None, None
    s = source if isinstance(source, str) and source in PILLAR_SOURCES else "rule"
    return p, s


# --------------------------------------------------------------------------- #
# Hard package rules for Android notifications (highest precision, zero text)
# --------------------------------------------------------------------------- #
WORK_PACKAGES = frozenset({
    "com.microsoft.teams",
    "com.slack",
    "com.microsoft.office.outlook",
    "com.servicenow.fulfiller",
    "com.azure.authenticator",
    "com.linkedin.android",
})

HEALTH_PACKAGES = frozenset({
    "com.sec.android.app.shealth",
    "com.samsung.android.waterplugin",
    "com.fitbit.FitbitMobile",
    "com.strava",
    "com.myfitnesspal.android",
    "com.garmin.android.apps.connectmobile",
    "com.mychart.android",
    "epic.mychart.android",
})

FAITH_PEOPLE_PACKAGES = frozenset({
    "seesaw.shadowpuppet.co.classroom",
    "com.sirma.mobile.bible.android",
    "com.churchcenter.android",
    "com.subsplash.thechurchapp",
})

CREATIVE_LEARNING_PACKAGES = frozenset({
    "com.duolingo",
    "com.ichi2.anki",
    "com.babbel.mobile.android.en",
    "com.yousician.yousician",
})

LIFE_OPS_PACKAGES = frozenset({
    "com.ringapp",
    "com.google.android.apps.walletnfcrel",
    "com.wf.wellsfargomobile",
    "com.baselane.landlord",
    "net.booksy.customer",
    "com.google.android.deskclock",
    "com.google.android.apps.tasks",
    "com.tailscale.ipn",
    "io.heckel.ntfy",
    "com.target.ui",
    "com.ubercab",
    "android",
    "com.android.systemui",
    "com.google.android.googlequicksearchbox",
    "com.google.android.apps.maps",
    "com.google.android.apps.photos",
    "com.google.android.projection.gearhead",
    "com.google.android.odad",
    "com.google.android.calendar",
    "com.android.chrome",
    "com.google.android.apps.weather",
    "com.google.android.gms",
    "com.android.vending",
    "com.google.android.apps.docs",
})

PERSONAL_DIRECT_PACKAGES = frozenset({
    "com.google.android.apps.messaging",
    "com.whatsapp",
    "com.groupme.android",
    "com.google.android.dialer",
    "com.android.dialer",
    "com.android.server.telecom",
    "com.samsung.android.dialer",
})

# --------------------------------------------------------------------------- #
# Word-boundary keyword & domain rules (ordered by specificity)
# --------------------------------------------------------------------------- #
_HEALTH_RE = re.compile(
    r"(?:"
    r"\b(?:doctor|dentist|dental|clinic|hospital|pharmacy|prescription|rx|medication|"
    r"medical|pediatric|pediatrician|orthodont|optometr|dermatolog|cardiolog|"
    r"therap(?:y|ist)|counseling|chiropract|physical\s+therapy|urgent\s+care|"
    r"healthpartners|mychart|allina|fairview|mayo\s+clinic|lab\s+results?|blood\s+work|"
    r"sleep\s+study|cpap|workout|workouts|gym|cardio|strength\s+training|running|jogging|"
    r"weightlifting|nutrition|calories|protein|steps|hydration|vitamins?|checkup|check-up|"
    r"vaccine|vaccination|immunization|flu\s+shot|allerg(?:y|ies)|sparkyfitness)\b"
    r")",
    re.I,
)

_CREATIVE_LEARNING_RE = re.compile(
    r"(?:"
    r"\b(?:french|fran[çc]ais|alliance\s+fran[çc]aise|duolingo|anki|vocab(?:ulary)?|"
    r"language\s+practice|song\s+practice|song-practice|guitar|piano|drums|ukulele|"
    r"melody|chord(?:s)?|lyric(?:s)?|music\s+practice|rehearsal|creative\s+writing|"
    r"short\s+story|novel|poetry|sketch(?:ing)?|drawing|painting|photography|"
    r"woodworking|songwriting|improv|creative\s+side|creative\s+project|journaling)\b"
    r")",
    re.I,
)

_CAREER_RE = re.compile(
    r"(?:"
    r"\b(?:servicenow|incident|p1|p2|jira|sprint|standup|stand-up|retrospective|"
    r"pull\s+request|code\s+review|deployment|on-?call|pagerduty|workday|"
    r"performance\s+review|promotion|salary|compensation|resume|cv|interview|"
    r"recruiter|job\s+search|job\s+role|job\s+posting|job\s+opening|linkedin|"
    r"glassdoor|hiring\s+manager|career|mentor(?:ship)?|1:1|one-on-one|"
    r"stakeholder|quarterly\s+review|timesheet|pto|out\s+of\s+office|coworker|colleague)\b"
    r")",
    re.I,
)

_FAITH_PEOPLE_RE = re.compile(
    r"(?:"
    r"@school\.example\b|@district\.example\b|"
    r"\b(?:church|bible|scripture|devotional|prayer|praying|sermon|worship|pastor|"
    r"ministry|small\s+group|fellowship|faith|spiritual|verse\s+of\s+the\s+day|"
    r"word\s+of\s+the\s+day|sunday\s+school|youth\s+group|baptism|communion|"
    r"classroom\s+newsletter|pre-?k\s+newsletter|immersion_school|academy|n205001|"
    r"permission\s+slip|field\s+trip|parent-teacher|school\s+pickup|school\s+drop-?off|"
    r"daycare|babysitter|date\s+night|anniversary|birthday|family\s+dinner|"
    r"playdate|soccer\s+registration|swim\s+lesson|recital|encourage|encouraging|"
    r"uplift(?:ing)?|thank-?you\s+note|check\s+in\s+on|husband|father|parenting)\b"
    r")",
    re.I,
)

_LIFE_OPS_RE = re.compile(
    r"(?:"
    r"\b(?:invoice|bill|bills|billing|payment|autopay|statement|bank\s+of\s+america|"
    r"wells\s+fargo|chase|mortgage|rent|lease|landlord|baselane|tax|taxes|irs|"
    r"insurance|policy\s+renewal|utilities|electric\s+bill|water\s+bill|gas\s+bill|"
    r"budget|receipt|refund|order\s+confirmed|shipped|shipping|tracking|delivery|"
    r"package\s+delivered|usps|ups|fedex|amazon|errand|errands|grocer(?:y|ies)|"
    r"costco|target|garage\s+door|plumber|electrician|hvac|furnace|roof|permit|"
    r"inspection|registration|dmv|oil\s+change|mechanic|car\s+service|warranty|"
    r"homelab|proxmox|docker|caddy|tailscale|wireguard|backup|backups|nas|zfs|"
    r"vllm|cron|systemd|hermes|kaneo|syncthing|disk\s+space|ssl|certificate|"
    r"weather|forecast|calendar\s+logistics|admin|housekeeping|to-?do|logistics)\b"
    r")",
    re.I,
)

# Section heading hints (checked BEFORE body text for debrief sections)
_HEADING_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("faith_people", re.compile(
        r"\b(?:faith|spiritual|verse|word\s+of\s+the\s+day|devotional|prayer|church|"
        r"family|kids?|children|spouse|marriage|parenting|school|classroom|people|"
        r"relationships?|friends?|encourag|uplift|community)\b", re.I)),
    ("health", re.compile(
        r"\b(?:health|fitness|workout|sleep|medical|doctor|dentist|wellness|energy|"
        r"nutrition|habits?|therapy)\b", re.I)),
    ("career", re.compile(
        r"\b(?:career|work|job\s+search|jobs?|interviews?|teams|outlook|office|"
        r"professional|servicenow)\b", re.I)),
    ("creative_learning", re.compile(
        r"\b(?:creative|learning|french|fran[çc]ais|music|song|writing|language|"
        r"practice|art|reading|study)\b", re.I)),
    ("life_ops", re.compile(
        r"\b(?:welcome|morning\s+report|overview|weather|calendar|schedule|today'?s\s+calendar|"
        r"quick\s+actions?|logistics|admin|ops|life\s+ops|finance|money|bills?|budget|"
        r"homelab|infra|system|cron|backups?|errands?|house|home\s+maintenance|news|"
        r"wrap-?up|closing|open\s+loops?|ledger|to-?dos?|reminders?)\b", re.I)),
)


def _parse_raw(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}
    return {}


def _match_text_rules(text: str) -> str | None:
    """Apply ordered keyword/domain rules to combined text. Returns slug or None."""
    if not text:
        return None
    if _HEALTH_RE.search(text):
        return "health"
    if _CREATIVE_LEARNING_RE.search(text):
        return "creative_learning"
    if _CAREER_RE.search(text):
        return "career"
    if _FAITH_PEOPLE_RE.search(text):
        return "faith_people"
    if _LIFE_OPS_RE.search(text):
        return "life_ops"
    return None


def classify_event(
    *,
    source: str,
    title: str | None = None,
    summary: str | None = None,
    body: str | None = None,
    raw: Any = None,
    channel: str | None = None,
    is_household: bool = False,
    person_role: str | None = None,
) -> tuple[str | None, str | None]:
    """Deterministically classify one read-model `event` row into a pillar.

    Returns `(pillar_slug, 'rule')` or `(None, None)`. Never logs or prints personal text.
    """
    src = (source or "").strip().lower()
    raw_d = _parse_raw(raw)

    if src == "infra":
        return "life_ops", "rule"

    # Combine searchable text (never printed, never stored)
    parts: list[str] = []
    for piece in (title, summary, body):
        if isinstance(piece, str) and piece.strip():
            parts.append(piece.strip())
    # Include email `from` / `labels` if present in raw
    if src == "email":
        for k in ("from", "sender", "subject"):
            v = raw_d.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
    combined = " \n ".join(parts)

    # 1. Notification hard package rules
    if src == "notification":
        pkg = str(raw_d.get("package") or "").strip()
        pkg_class = str(raw_d.get("package_class") or "").strip().lower()
        if pkg in WORK_PACKAGES or pkg_class == "work_comms":
            return "career", "rule"
        if pkg in HEALTH_PACKAGES:
            return "health", "rule"
        if pkg in FAITH_PEOPLE_PACKAGES:
            return "faith_people", "rule"
        if pkg in CREATIVE_LEARNING_PACKAGES:
            return "creative_learning", "rule"
        if pkg in LIFE_OPS_PACKAGES or pkg_class in ("door_money", "system_noise"):
            # Even in door_money/system_noise, let explicit health/faith/creative text win if present
            hit = _match_text_rules(combined)
            if hit in ("health", "faith_people", "creative_learning", "career"):
                return hit, "rule"
            return "life_ops", "rule"
        # Personal comms (SMS/RCS, WhatsApp, GroupMe, Dialer, Telegram, Gmail):
        # check specific domain text first so a dentist/work/French ping lands accurately.
        hit = _match_text_rules(combined)
        if hit is not None:
            return hit, "rule"
        if pkg in PERSONAL_DIRECT_PACKAGES:
            return "faith_people", "rule"
        return None, None

    # 2. Content/domain keyword rules across email, calendar, sms, ledger, eventlog
    hit = _match_text_rules(combined)
    if hit is not None:
        return hit, "rule"

    # 3. Relationship / channel fallbacks
    if is_household or person_role in ("adult", "child"):
        return "faith_people", "rule"
    if src == "sms" and channel in ("1:1", "group"):
        return "faith_people", "rule"
    if src == "ledger":
        return "life_ops", "rule"

    return None, None


def classify_conflict(
    *,
    kind: str,
    title: str | None = None,
    detail: str | None = None,
    linked_pillar: str | None = None,
    linked_pillar_source: str | None = None,
    is_household: bool = False,
) -> tuple[str | None, str | None]:
    """Deterministically classify one `conflict` row."""
    k = (kind or "").strip().lower()
    if k == "stale_source":
        return "life_ops", "rule"
    lp = normalize_pillar(linked_pillar)
    if lp is not None:
        return normalize_pillar_pair(lp, linked_pillar_source or "rule")
    combined = " ".join(p.strip() for p in (title, detail) if isinstance(p, str) and p.strip())
    hit = _match_text_rules(combined)
    if hit is not None:
        return hit, "rule"
    if k == "silent_1to1_channel" or is_household:
        return "faith_people", "rule"
    return None, None


def classify_section(heading: str | None, text: str | None = None) -> tuple[str | None, str | None]:
    """Deterministic fallback classifier for a debrief section (used when LLM tag is absent)."""
    h = (heading or "").strip()
    if h:
        for slug, pat in _HEADING_RULES:
            if pat.search(h):
                return slug, "rule"
    t = (text or "").strip()
    if t:
        hit = _match_text_rules(t)
        if hit is not None:
            return hit, "rule"
    return None, None


def classify_proposal(proposal: dict[str, Any]) -> tuple[str | None, str | None]:
    """Classify a weekly self-improvement proposal into a pillar."""
    if not isinstance(proposal, dict):
        return None, None
    existing = normalize_pillar(proposal.get("pillar"))
    if existing is not None:
        return normalize_pillar_pair(existing, proposal.get("pillar_source") or "rule")

    cap_id = str(proposal.get("capability_id") or "")
    cap_title = str(proposal.get("capability_title") or "")
    change = str(proposal.get("change") or "")
    how = str(proposal.get("how") or "")
    combined = f"{cap_id} {cap_title} {change} {how}"

    # Specific skill/content domain overrides before system/ops default
    if "humanizer" in cap_id.lower() or _CREATIVE_LEARNING_RE.search(combined):
        return "creative_learning", "rule"
    if _HEALTH_RE.search(combined):
        return "health", "rule"
    if _CAREER_RE.search(combined):
        return "career", "rule"
    if _FAITH_PEOPLE_RE.search(combined):
        return "faith_people", "rule"
    return "life_ops", "rule"
