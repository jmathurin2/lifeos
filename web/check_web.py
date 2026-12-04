#!/usr/bin/env python3
"""web/check_web.py — drive the PWA in a headless browser against every fixture profile.

This is a development harness, not a test suite for the API: it asserts the *honesty
contract* on our side of the wire. Run it after touching app.js/tokens.css.

    python3 web/check_web.py            # all profiles, text assertions, exit 0 = pass
    python3 web/check_web.py --shots    # also write web/shots/*.png

Requires playwright + chromium (installed on this box). No network, no real DB: every
byte it renders comes from fixture_server.py.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = os.path.join(HERE, "shots")

# The fixture is a FROZEN world: every timestamp it serves is derived from
# `fixture_server.NOW`. The browser has to share that clock. Without this, relative
# times are computed against the real wall clock, so the fixture's data ages a day per
# real day and `--only live` failed on 2026-11-05 with no code change: a 210 h gap had
# drifted to 255 h and rendered "1.5w ago" where the guard expects ~1.3w. Importing the
# constant (rather than copying the date) keeps the fixture and the harness in lockstep.
sys.path.insert(0, HERE)
# `PROFILES` and `own_work_for` are imported rather than restated: the sweep list and the
# planted payloads must come from the same source the fixture serves, or `--only` can name a
# profile that was never registered and the run passes on one profile (trap, W-27).
from fixture_server import (  # noqa: E402
    NOW as FIXTURE_NOW,
    PROFILES as FIXTURE_PROFILES,
    INBOX as FIXTURE_INBOX,
    STALE_BRIEF_DAYS,
    own_work_for,
)

FROZEN_CLOCK_JS = """
(() => {
  const FIXED = Date.parse(%r);
  const RealDate = Date;
  function FrozenDate(...args) {
    if (!(this instanceof FrozenDate)) return new RealDate(FIXED).toString();
    if (args.length === 0) return new RealDate(FIXED);
    return new RealDate(...args);
  }
  FrozenDate.prototype = RealDate.prototype;
  FrozenDate.now = () => FIXED;
  FrozenDate.parse = RealDate.parse;
  FrozenDate.UTC = RealDate.UTC;
  Object.setPrototypeOf(FrozenDate, RealDate);
  globalThis.Date = FrozenDate;
})();
""" % FIXTURE_NOW.strftime("%Y-%m-%dT%H:%M:%SZ")

# The device pixel ratio the browser context is created with. Screenshots come back in
# device pixels, so every pixel assertion has to divide by this.
DSF = 2

#: The brief's age as the BROWSER computes it from the served payload (W-6): the row's own
#: `brief_date` (a LOCAL calendar day) against the viewer's local today. Independent of the
#: client's `briefAge`, so a shared mistake would have to be made twice.
EXPECT_BRIEF_AGE_JS = """async () => {
  const r = await (await fetch('/brief/latest')).json();
  const row = (r.results || []).find(x => x && (x.status === undefined || x.status === 'published'));
  if (!row) return null;
  const [y, m, d] = row.brief_date.split('-').map(Number);
  const now = new Date();
  const days = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate())
                           - new Date(y, m - 1, d)) / 86400000);
  const opts = { month: 'short', day: 'numeric' };
  if (y !== now.getFullYear()) opts.year = 'numeric';
  return { brief_date: row.brief_date, days,
           when: new Date(y, m - 1, d).toLocaleDateString(undefined, opts) };
}"""


def stale_note_ok(text: str, exp: dict) -> bool:
    """The old-brief sentence W-6 asks for, judged against the independently computed age: it names the
    brief's own date, says how old it is in words, and says no brief was published for today."""
    ago_words = "yesterday" if exp["days"] == 1 else f"{exp['days']} days ago"
    return (exp["when"] in text and ago_words in text
            and "No brief has been published for today" in text)

FAILS: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(f"{name}{(' — ' + detail) if detail else ''}")
        print(f"  FAIL {name}{(' — ' + detail) if detail else ''}")
    else:
        print(f"  ok   {name}")


def surface_sig(page, sel: str):
    """The transparency recipe a surface actually renders with: fill + backdrop blur.

    Compared as a pair because either half alone is a lie: a tint without the blur reads
    as a sticker over the field, and a blur without the fill has nothing to blur.
    """
    return page.evaluate("""(s) => {
      const e = document.querySelector(s);
      if (!e) return null;
      const c = getComputedStyle(e);
      return [c.backgroundColor, c.backdropFilter || c.webkitBackdropFilter];
    }""", sel)


# W-40 rule 5, client side: what no row's face may say. The same patterns as validate_schema.py §11,
# plus the two phrases the detector's kind names turned into on the old screen. A guard that has
# never failed is not trusted (rule 10): `check_row_words` plants the old strings and must see them.
_RULE5 = (
    ("#<digits>", re.compile(r"#\d+")),
    ("ISO date or stamp", re.compile(r"\d{4}-\d{2}-\d{2}")),
    ("hex hash", re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{6,}\b")),
    ("the word conflict", re.compile(r"conflict", re.I)),
    ("snake_case", re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")),
    ("a kind name with spaces", re.compile(r"commitment due passed|silent 1to1 channel|unexplained event|"
                                           r"correction on record|stale source", re.I)),
    ("the detector's clock", re.compile(r"\bflagged\b", re.I)),
)


def rule5_offenders(texts):
    return [(t[:50], name) for t in texts for name, rx in _RULE5 if rx.search(t)]


def age_words(since_utc, now=None):
    """The age a row must read, DERIVED from its own `waiting_since_utc` and the frozen clock."""
    now = now or FIXTURE_NOW
    ms = (now - datetime.strptime(since_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds() * 1000
    if ms < 0:
        return None
    plural = lambda n, u: f"{n} {u}{'' if n == 1 else 's'}"
    if ms < 60_000: return "just now"
    if ms < 3_600_000: return plural(round(ms / 60_000), "minute")
    if ms < 2 * 86_400_000: return plural(round(ms / 3_600_000), "hour")
    if ms < 60 * 86_400_000: return plural(int(ms // 86_400_000), "day")
    return plural(int(ms // (30 * 86_400_000)), "month")


def rel_agrees(n, unit, age_hours, tol=0.05):
    """Does a rendered relative time ("1.3w ago") agree with the row's own instant?

    Derived rather than compared to a literal. A hand-written "1.3w" expectation is a
    second clock, and it drifted: on 2026-11-05 the frozen fixture said 210 h while the
    real browser clock said 255 h, so `--only live` went red with no code change. The
    tolerance is max(2 h, 5%) because the formatter rounds to one decimal.
    """
    if n is None or unit not in ("d", "w"):
        return False
    # The formatter's band contract: a week or more must be stated in weeks. Without
    # this, "9d ago" for a 210 h gap is numerically close enough to pass a 5% tolerance,
    # which is precisely the "reads as days at the far end" defect this guard exists for.
    if age_hours >= 7 * 24 and unit != "w":
        return False
    shown = n * (24 if unit == "d" else 168)
    return abs(shown - age_hours) <= max(2.0, age_hours * tol)


# ---------------------------------------------------------------------------
# Pixel helpers — for the claims that are about appearance, not geometry
# ---------------------------------------------------------------------------

NEAR_WHITE = 150        # 0-255 luma; below this nothing reads as "type" on #17181C
# What "a formed line of type" measures like, in pixels.
#
# The obvious criterion — a contiguous run of near-white >= 40px — does not fire on
# this typeface: anti-aliased stems are separated by inter-letter gaps, so a real line
# of 13-20px body copy has a longest unbroken run of only 10-14px (measured across 460
# rows of known text; the widest single run anywhere was 14px). A checker built on it
# would pass on a half-faded line and prove nothing.
#
# So the criterion is COVERAGE, not runs: a row carrying a line of type has many
# near-white pixels spread across a wide horizontal span, while a background row has
# essentially none. Measured on known body copy: 26-123 bright px, span ~315px. Measured
# on a half-faded line inside the old 28px scrim: 28-63 bright px, span ~250px. Both
# clear these thresholds comfortably; empty background rows score 0 px / 0 span.
TEXT_MIN_PIXELS = 15    # more near-white pixels than any background row produces
TEXT_MIN_SPAN = 100     # spread wider than a stray copy, tick or border could manage


def decode_png(path):
    """Minimal PNG reader (8-bit RGB/RGBA, filter types 0-4). No PIL on this box."""
    d = open(path, "rb").read()
    pos, idat, ctype = 8, b"", None
    while pos < len(d):
        ln = struct.unpack(">I", d[pos:pos + 4])[0]
        tag = d[pos + 4:pos + 8]
        data = d[pos + 8:pos + 8 + ln]
        if tag == b"IHDR":
            w, h, _bd, ctype = struct.unpack(">IIBB", data[:10])
        elif tag == b"IDAT":
            idat += data
        pos += 12 + ln
    raw = zlib.decompress(idat)
    bpp = 4 if ctype == 6 else 3
    stride = w * bpp
    rows, prev, p = [], bytearray(stride), 0
    for _y in range(h):
        f = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        rows.append(bytes(line))
        prev = line
    return w, h, bpp, rows


def scan_fade_strip(path, band_top, strip=40, dsf=None):
    """Look for a formed line of type inside the fade above the tab bar.

    For each row in [band_top-strip, band_top): count near-white pixels and their
    horizontal span. A row with enough of both is a formed line of glyphs sitting
    half-visible in the mask — the defect this checks for. (See TEXT_MIN_PIXELS for
    why this is coverage rather than run-length.)

    `band_top` and `strip` are CSS pixels; the screenshot is in DEVICE pixels. `dsf`
    must be the context's device_scale_factor. This matters more than it looks: passing
    a CSS-pixel y into a 2x image samples the middle of the page rather than the bottom
    of it, where there is no tab bar and no text — the check then reports "clean" for
    every screen and asserts nothing at all. (That is exactly how this check first
    passed on broken CSS.)

    Returns (near_white_total, worst_run, offending_rows).
    """
    w, h, bpp, rows = decode_png(path)
    if dsf is None:
        dsf = 1
    band_top = int(round(band_top * dsf))
    strip = int(round(strip * dsf))
    y0 = max(0, band_top - strip)
    total = worst_run = 0
    offending = []
    for y in range(y0, min(band_top, h)):
        line = rows[y]
        bright = run = best = 0
        lo = hi = None
        for x in range(w):
            o = x * bpp
            luma = (line[o] * 299 + line[o + 1] * 587 + line[o + 2] * 114) // 1000
            if luma >= NEAR_WHITE:
                total += 1
                bright += 1
                run += 1
                if run > best:
                    best = run
                if lo is None:
                    lo = x
                hi = x
            else:
                run = 0
        if best > worst_run:
            worst_run = best
        span = (hi - lo + 1) if lo is not None else 0
        if bright >= TEXT_MIN_PIXELS and span >= TEXT_MIN_SPAN:
            offending.append((y, bright, span))
    return total, worst_run, offending


def assert_no_text_in_fade(page, label, strip=40, dsf=1):
    """The stored screenshot must show no full line of type in the fade zone."""
    shot = os.path.join(tempfile.gettempdir(), "lifeos_fade_probe.png")
    band_top = page.evaluate(
        "()=>Math.round(document.querySelector('.tabbar').getBoundingClientRect().top)")
    page.screenshot(path=shot)
    total, worst, offending = scan_fade_strip(shot, band_top, strip, dsf=dsf)
    check(f"{label}: no formed line of type in the {strip}px fade above the tab bar",
          not offending,
          f"{len(offending)} row(s) with >={TEXT_MIN_PIXELS} bright px over >={TEXT_MIN_SPAN}px span, "
          f"e.g. {offending[:3]}; total near-white px={total}, worst run={worst}px")
    return total, worst


CONTRACT_DOC = os.path.join(os.path.dirname(HERE), "docs", "16-api-contract.md")


def _wcag(a, b):
    """WCAG 2.x contrast ratio between two (r,g,b) triples."""
    def L(c):
        c = [v / 255.0 for v in c]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    la, lb = L(a), L(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


BASE_RGB = (21, 22, 26)          # --surface, the flat colour a painted-over field shows
FIELD_MIN_LIT = 0.40             # fraction of sampled px that must differ from BASE_RGB
FIELD_MIN_DELTA = 12             # "differs" — larger than any JPEG/antialiasing wobble


# Only points where the topmost element is a TRANSPARENT container are bare field. A
# first version of this guard sampled a plain grid and still measured 49% lit with an
# opaque slab planted, because tinted module panels differ from the base too — the guard
# was counting frosting and calling it light. Ask the page where the field is exposed,
# then look at exactly those pixels.
FIELD_POINTS = """
() => {
  const bare = new Set(['app-root', 'app-main']);
  const pts = [];
  for (let y = 90; y < innerHeight - 90; y += 9) {
    for (let x = 6; x < innerWidth - 6; x += 9) {
      const e = document.elementFromPoint(x, y);
      if (!e) continue;
      const top = document.elementsFromPoint(x, y)[0];
      if (top !== e) continue;                       // something else is on top
      if (getComputedStyle(e).backgroundColor !== 'rgba(0, 0, 0, 0)') continue;
      if (bare.has(e.id)) pts.push([x, y]);           // the shell and the scroller only
    }
  }
  return pts;
}
"""


def _lit_fraction(page, shot):
    """Sample only the pixels where the field is actually exposed."""
    pts = page.evaluate(FIELD_POINTS)
    page.screenshot(path=shot)
    w, h, bpp, rows = decode_png(shot)
    lit = tot = 0
    for x, y in pts:
        if x >= w or y >= h:
            continue
        i = x * bpp
        r, g, b = rows[y][i], rows[y][i + 1], rows[y][i + 2]
        tot += 1
        if max(abs(r - BASE_RGB[0]), abs(g - BASE_RGB[1]), abs(b - BASE_RGB[2])) >= FIELD_MIN_DELTA:
            lit += 1
    return lit, tot


def _ground_under(page, shot, box):
    """The dominant colour inside an element's box is the ground its glyphs sit on."""
    w, h, bpp, rows = decode_png(shot)
    tally = {}
    x0, y0 = int(box["x"]), int(box["y"])
    x1, y1 = x0 + int(box["width"]), y0 + int(box["height"])
    for y in range(max(0, y0), min(h, y1)):
        row = rows[y]
        for x in range(max(0, x0), min(w, x1)):
            i = x * bpp
            key = (row[i] // 8 * 8, row[i + 1] // 8 * 8, row[i + 2] // 8 * 8)
            tally[key] = tally.get(key, 0) + 1
    return max(tally, key=tally.get) if tally else BASE_RGB


def assert_visual_reality(page, label):
    """Pixels, not styles: the field must reach the surface and type must clear its ground.

    Why this exists (2026-11-04): `.app-shell` is `position: relative` and exactly one
    screen tall. An opaque `background: var(--surface)` on it paints AFTER the field on
    html/body and after body::before, so the hero field and the sun disc were specified
    correctly in CSS and invisible on screen — and all 547 checks stayed green, because
    every text check reads text, not the page behind it. It took a human saying "looks
    faded" to find it. A style assertion would not have caught it either: the style was
    valid, the COMPOSITION was wrong.
    """
    shot = os.path.join(SHOTS, f"{label}-field.png")
    lit, tot = _lit_fraction(page, shot)
    frac = lit / tot if tot else 0.0
    check(f"{label}: the lit field reaches the surface", frac > FIELD_MIN_LIT,
          f"{lit}/{tot} sampled px differ from base by >={FIELD_MIN_DELTA}")

    # PLANTED OFFENDER (rule 10). The historical offender was the shell's own opaque
    # fill; injecting that class measures a collapse whose size depends on how much bare
    # field the profile happens to expose (live: 219/222 -> 28/222; the sparse profiles
    # only fell 797 -> 553), which makes the guard flaky. What this guard must prove is
    # that the SAMPLER can see the light go out, so the planted offender is a guaranteed
    # opaque full-viewport plate. Same defect class, unambiguous magnitude.
    tag = page.add_style_tag(content=(
        "#field-slab{position:fixed;inset:0;background:#15161A;z-index:9999}"))
    page.evaluate("() => { const d = document.createElement('div'); d.id = 'field-slab';"
                  " document.body.append(d); }")
    lit2, tot2 = _lit_fraction(page, shot)
    page.evaluate("() => { const d = document.getElementById('field-slab'); if (d) d.remove(); }")
    if tag is not None:
        page.evaluate("el => el.remove()", tag)
    check(f"{label}: the field guard can fail (planted dark plate caught)",
          lit2 * 5 < max(1, lit), f"clean {lit}/{tot} lit -> planted {lit2}/{tot2} lit")

    for sel, need in ((".today__greeting", 3.0), (".debrief__title", 3.0)):
        loc = page.locator(sel).first
        if loc.count() == 0:
            continue
        box = loc.bounding_box()
        if not box:
            continue
        col = page.evaluate(
            f"getComputedStyle(document.querySelector('{sel}')).color")
        rgb = tuple(int(v) for v in re.findall(r"[\d.]+", col)[:3])
        page.screenshot(path=shot)
        ground = _ground_under(page, shot, box)
        ratio = _wcag(rgb, ground)
        check(f"{label}: {sel} clears its own ground", ratio >= need,
              f"{ratio:.2f}:1 (text #{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X} "
              f"on ground #{ground[0]:02X}{ground[1]:02X}{ground[2]:02X})")

    # PLANTED OFFENDER: dim type must fail the same guard, not just the bright case.
    loc = page.locator(".today__greeting").first
    if loc.count():
        tag = page.add_style_tag(content=".today__greeting{color:#4A4F55 !important}")
        box = loc.bounding_box()
        page.screenshot(path=shot)
        col = (0x4A, 0x4F, 0x55)
        ratio = _wcag(col, _ground_under(page, shot, box))
        if tag is not None:
            page.evaluate("el => el.remove()", tag)
        check(f"{label}: the contrast guard can fail (planted dim type caught)",
              ratio < 3.0, f"dimmed greeting measures {ratio:.2f}:1")


def parse_contract_allowlist() -> set[str]:
    """Read the exemption list out of the contract itself — never a hand-copy.

    docs/16 §4(9) carries the authoritative block, marked `ts-allowlist:v1` precisely so it
    can be parsed rather than paraphrased. AGENTS.md rule 10: a pin test that filters the
    source of truth through its own expectation is blind to the document *growing*, which is
    the only direction drift happens in. So this parses the block and returns it unfiltered;
    a missing or empty block is a hard failure, not a skip.
    """
    try:
        text = open(CONTRACT_DOC, encoding="utf-8").read()
    except OSError as exc:
        check("contract allowlist block is readable", False, str(exc))
        return set()
    m = re.search(r"```ts-allowlist:v1\n(.*?)```", text, re.S)
    names: set[str] = set()
    if m:
        for line in m.group(1).strip().splitlines():
            if ":" not in line:
                continue
            _, rhs = line.split(":", 1)
            names |= {n.strip() for n in rhs.split(",") if n.strip()}
    check("contract §4(9) allowlist block parsed and non-empty", len(names) >= 14,
          f"parsed {len(names)} names")
    return names


# ---------------------------------------------------------------------------
# The own-work block on Infra — the only place this layer speaks for itself (W-27)
# ---------------------------------------------------------------------------
#
# docs/16 §`GET /infra` gives `own_work` three states and says outright that "absence must not
# render as health". W-3 measured on 2026-11-13 that the client rendered all three IDENTICALLY
# and took its only variable text from a `note` field the contract does not define and
# `api/tests/test_api.py:3204` pins absent — so the gate had never *seen* the shape, because no
# fixture profile served one and no check named `own_work` at all (AGENTS rule 10: a guard that
# has never been shown a case is not a guard). Everything below derives its expectations from
# the payload actually served and from the contract's own example block; there is no
# hand-written sentence here to drift (rule 9: the display is derived from the field the client
# reads).

OWNWORK_FACTS_JS = r"""
() => {
  const box = document.querySelector('.ownwork');
  const chip = box ? box.querySelector('.chip') : null;
  const err = box ? box.querySelector('.ownwork__error') : null;
  return {
    blocks: box ? 1 : 0,
    chipClass: chip ? chip.className : '',
    text: box ? box.textContent.replace(/\s+/g, ' ').trim() : '',
    errorText: err ? err.textContent.trim() : null,
  };
}
"""

INFRA_OWN_PAYLOAD_JS = r"""
async () => {
  const r = await fetch('/infra');
  if (!r.ok) return null;                    // the `error` profile answers 500; that is the point
  try {
    const body = await r.json();
    return body && body.own_work ? body.own_work : null;
  } catch (e) {
    return null;
  }
}
"""

#: Profiles whose entire purpose is one own-work state. The render guard derives its
#: expectation from the payload, so if a fixture silently regressed to `ok` the guard would
#: still be self-consistent; this pins each profile to the state it exists to test.
EXPECTED_OWNWORK_STATE = {"ownwork-failed": "failed", "ownwork-none": "not_reported"}

#: How many profiles the own-work guard actually ran against. A guard that checked nothing
#: prints the same green as one that checked everything (rule 10).
OWNWORK_WALKED = 0


def parse_contract_own_work_keys() -> dict:
    """The `own_work` key set, read out of docs/16 — never a hand-copy.

    Same reasoning as `parse_contract_allowlist`: filtering the source of truth through the
    expectation makes the check blind to the document *growing*, which is the only direction
    drift happens in. A missing or unparseable block is a hard failure, not a skip. This is
    the check that would have refused `note` while it was still a fixture field, instead of
    letting it become the only text the deployed block ever showed.
    """
    out: dict = {"top": set(), "last_run": set()}
    try:
        text = open(CONTRACT_DOC, encoding="utf-8").read()
    except OSError as exc:
        check("contract own_work block is readable", False, str(exc))
        return out
    m = re.search(r'"own_work":\s*\{', text)
    if not m:
        check('contract §GET /infra carries an "own_work" example block', False,
              'no `"own_work": {` in docs/16-api-contract.md')
        return out
    start = text.index("{", m.start())
    depth, blob = 0, ""
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                blob = text[start:i + 1]
                break
    try:
        parsed = json.loads('{"own_work": %s}' % blob)
    except json.JSONDecodeError as exc:
        check("contract own_work example parses as JSON", False, f"{exc} — {blob[:70]}")
        return out
    own = parsed.get("own_work") or {}
    out["top"] = set(own)
    if isinstance(own.get("last_run"), dict):
        out["last_run"] = set(own["last_run"])
    check("contract §GET /infra own_work keys parsed and non-empty",
          len(out["top"]) >= 6 and len(out["last_run"]) >= 5,
          f"parsed top={sorted(out['top'])} last_run={sorted(out['last_run'])}")
    return out


_CONTRACT_OWN_KEYS: dict | None = None


def contract_own_work_keys() -> dict:
    """Parse once per run; every profile and the plant compare against the same parse."""
    global _CONTRACT_OWN_KEYS
    if _CONTRACT_OWN_KEYS is None:
        _CONTRACT_OWN_KEYS = parse_contract_own_work_keys()
    return _CONTRACT_OWN_KEYS


def ownwork_age_problems(text: str, started: str) -> list[str]:
    """Does the age on screen agree with the run's own instant? (AGENTS rule 9.)"""
    if not started:
        return []
    shown = re.search(r"(\d+(?:\.\d+)?)\s*(m|h|d|w|y)\b", text)
    if not shown:
        return [f"started_at {started!r} but no age is stated on screen"]
    if not re.search(r"\d{1,2}:\d{2}", text):
        return [f"started_at {started!r} but no time of day is stated on screen"]
    try:
        then = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        return [f"started_at {started!r} is not an instant this guard can read"]
    age_h = (FIXTURE_NOW - then).total_seconds() / 3600.0
    if age_h < 0:
        return []  # a future-dated run has its own sentence; the clock guards own that
    n, unit = float(shown.group(1)), shown.group(2)
    if unit in ("d", "w"):
        agrees = rel_agrees(n, unit, age_h)
    elif unit == "h":
        agrees = abs(n - age_h) <= max(1.0, age_h * 0.05)
    elif unit == "m":
        agrees = abs(n - age_h * 60.0) <= 1.0
    else:
        agrees = abs(n - age_h / (24 * 365)) <= 0.5
    if not agrees:
        return [f"stated age {n:g}{unit} does not agree with started_at {started} "
                f"(fixture age {age_h:.1f} h)"]
    return []


def ownwork_problems(facts: dict, served: dict, contract_keys: dict,
                     expect_status: str) -> list[str]:
    """Every way one rendered own-work block breaks the honesty contract. **Pure.**

    It returns the problem list instead of calling `check`, so `run_ownwork_plant()` can aim
    it at a deliberately wrong payload and report the failure without turning the gate red —
    the `run_leak_plant` precedent.

    `expect_status` (what the *screen* is about) and `served` (what the wire said) are separate
    arguments on purpose: the plant splits them — the `ok` copy served on the profile whose
    subject is a failure — and that mismatch is the demonstration that this guard can fail.
    """
    problems: list[str] = []
    if facts["blocks"] != 1:
        return [f"expected exactly one .ownwork block, found {facts['blocks']}"]

    # The wire: exactly the contract's keys. This is where an invented field dies — `note`
    # reached the deployed page precisely because nothing compared fixture to contract.
    extra = sorted(set(served) - set(contract_keys["top"]))
    if extra:
        problems.append(f"payload carries key(s) docs/16 does not define: {extra}")
    absent = sorted(set(contract_keys["top"]) - set(served))
    if absent:
        problems.append(f"payload is missing contract key(s): {absent}")
    run = served.get("last_run")
    if isinstance(run, dict):
        extra_run = sorted(set(run) - set(contract_keys["last_run"]))
        if extra_run:
            problems.append(f"last_run carries key(s) docs/16 does not define: {extra_run}")

    text, chip = facts["text"], facts["chipClass"]
    if expect_status not in ("ok", "failed", "not_reported"):
        return problems + [f"this guard has no expectation for status {expect_status!r}"]

    if expect_status == "failed":
        if "chip--broke" not in chip:
            problems.append(f"the failed state must wear chip--broke, got {chip!r}")
        if "chip--ok" in chip or "chip--partial" in chip:
            problems.append(f"the failed state must not wear a health chip, got {chip!r}")
        if "failed" not in text.lower():
            problems.append("the block never says the run failed")
        served_error = served.get("error")
        if isinstance(served_error, str) and served_error.strip():
            if facts["errorText"] != served_error.strip():
                problems.append("own_work.error is not on screen verbatim: "
                                f"screen={facts['errorText']!r} wire={served_error.strip()!r}")
        elif facts["errorText"] is None:
            problems.append("the failure carries no error category and says nothing about that")
        started = run.get("started_at") if isinstance(run, dict) else None
        problems += ownwork_age_problems(text, started or "")
    elif expect_status == "ok":
        if "chip--ok" not in chip:
            problems.append(f"the ok state must wear chip--ok, got {chip!r}")
        if "chip--broke" in chip:
            problems.append(f"an ok run must not wear the broken chip, got {chip!r}")
        if "succeed" not in text.lower():
            problems.append("the block never says the run succeeded")
        started = run.get("started_at") if isinstance(run, dict) else None
        problems += ownwork_age_problems(text, started or "")
    else:  # not_reported — absence, and absence must not read as health (docs/16).
        if "chip--ok" in chip or "chip--partial" in chip or "chip--broke" in chip:
            problems.append(f"not_reported must not wear a health or failure chip, got {chip!r}")
        if "chip--unknown" not in chip:
            problems.append(f"not_reported must wear the UNKNOWN chip, got {chip!r}")
        if "no run" not in text.lower():
            problems.append("not_reported never states that no run has been recorded")
        # No invented date, age, or count: the row does not exist. The deployed page answering
        # `runs_recorded: 0` used to read "OUR OWN RUN · own-work run · 4m ago".
        digits = sorted({c for c in text if c.isdigit()})
        if digits:
            problems.append(f"not_reported invented digits {digits} — there is no run to date")
    return problems


def assert_ownwork_honesty(page, profile: str) -> None:
    """Run the guard for this profile's own-work block, and say how much it walked."""
    global OWNWORK_WALKED
    served = page.evaluate(INFRA_OWN_PAYLOAD_JS)
    facts = page.evaluate(OWNWORK_FACTS_JS)
    if not served and not facts["blocks"]:
        return
    OWNWORK_WALKED += 1
    contract_keys = contract_own_work_keys()
    want = EXPECTED_OWNWORK_STATE.get(profile)
    if want:
        check(f"{profile}: the fixture still serves the own-work state it exists to test",
              bool(served) and served.get("status") == want,
              f"served status={served.get('status') if served else None!r}")
    expect = served.get("status") if served else ""
    problems = ownwork_problems(facts, served or {}, contract_keys, expect)
    check(f"{profile}: the own-work block matches the wire it was served",
          not problems, "; ".join(problems[:4]))


def assert_no_undefined_helpers() -> None:
    """Every function `app.js` calls is defined in it.

    Added after a careless block replacement silently deleted `matchKind` and
    `sharedPersonLabel`: the browser reported "is not defined" only on the screen that
    happened to use them, and every other profile still passed. A static scan catches the
    whole class at once.

    Strings and comments are stripped first — a naive scan matches English prose inside
    literal copy ("...built (from...", "they disagree (one of...)") and reports a probe
    bug, not a code bug.
    """
    import re
    src = open(os.path.join(HERE, "app.js"), encoding="utf-8").read()
    # drop block comments, line comments, then string bodies (order matters: a // inside
    # a string is not a comment, so strings go last but comments-first is still safe here
    # because our copy contains no `//`).
    src = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    src = re.sub(r"(?m)^\s*//.*$", " ", src)
    src = re.sub(r"`(?:[^`\\]|\\.)*`", "``", src)
    src = re.sub(r"'(?:[^'\\\n]|\\.)*'", "''", src)
    src = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', src)

    defined = set(re.findall(r"function\s+([A-Za-z_$][\w$]*)", src))
    defined |= set(re.findall(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", src))
    # destructured / plain parameters: f(msg, { undo: undoFn = null, tone }) — a binding
    # in its own right, which a const-only scan reports as undefined.
    for params in re.findall(r"(?:function\s*[A-Za-z0-9_$]*\s*|\()\s*,?([^()]*)\)", src):
        defined |= set(re.findall(r"([A-Za-z_$][\w$]*)\s*(?==|,|\)|$)", params))
    for params in re.findall(r"(?:function\s*[A-Za-z0-9_$]*\s*)?\(([^()]*)\)\s*\{", src):
        defined |= set(re.findall(r"([A-Za-z_$][\w$]*)\s*(?==|,|$)", params))
    # keyword-ish constructs that look like calls
    defined |= {"constructor", "super", "this", "new", "delete", "in", "of", "instanceof"}
    # properties/methods called on an object are not our concern
    called = set(re.findall(r"(?<![.\w$])([a-z][A-Za-z0-9_$]*)\s*\(", src))
    builtins = {
        "if", "for", "while", "switch", "catch", "return", "function", "typeof",
        "parseInt", "parseFloat", "isNaN", "setTimeout", "clearTimeout", "setInterval",
        "fetch", "requestAnimationFrame", "encodeURIComponent", "decodeURIComponent",
        "String", "Number", "Object", "Array", "JSON", "Date", "Intl", "Map", "Set",
        "Promise", "console", "getComputedStyle", "Boolean", "Error",
    }
    missing = sorted(called - defined - builtins)
    check("every helper app.js calls is defined in app.js", not missing, str(missing[:6]))


# ---------------------------------------------------------------------------
# Rendered-text honesty: a missing value may never reach the screen as a word.
# ---------------------------------------------------------------------------

RENDERED_UNKNOWN_JS = r"""
() => {
  const BAD = /\b(null|undefined|NaN)\b|\[object /;
  const out = [];
  let walked = 0;
  const root = document.getElementById('app-root') || document.body;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walker.nextNode())) {
    const t = n.nodeValue || '';
    if (!t.trim()) continue;
    const p = n.parentElement;
    if (!p || p.tagName === 'SCRIPT' || p.tagName === 'STYLE') continue;
    walked += 1;
    if (BAD.test(t)) {
      const chain = [];
      for (let e = p; e && chain.length < 4; e = e.parentElement) {
        chain.push(e.tagName.toLowerCase()
                   + (e.className ? '.' + String(e.className).trim().split(/\s+/).join('.') : ''));
      }
      out.push(`${t.trim().slice(0, 90)}  [${chain.join(' < ')}]`);
    }
  }
  return { walked, offenders: out };
}
"""


def assert_no_literal_unknowns(page, label: str, min_nodes: int = 40) -> int:
    """Every text node this screen rendered, scanned for the words a bug leaves behind.

    A formatter that answers `null` plus a template that interpolates it puts the literal
    word on the screen. That is what the deployed page did on 2026-11-12 — "newest event
    **null** old" on Infra and "· stale **null**" on every collector tile — while the whole
    suite stayed green, because no fixture profile carried the shape that triggers it (a
    *negative* `staleness_seconds`: the newest stored event is a calendar row six days in
    the future). AGENTS rule 9: the guard goes where the value leaves the system, and this
    value leaves the system as rendered text.

    `walked` is returned so each caller can pin how much of the page the scan actually
    covered: a scan that walked 3 nodes and found nothing is not a pass (rule 10).
    """
    res = page.evaluate(RENDERED_UNKNOWN_JS)
    walked = res["walked"]
    check(f"{label}: unknown-word scan covered the rendered text",
          walked >= min_nodes, f"only {walked} text nodes walked")
    check(f"{label}: no rendered text says null / undefined / NaN / [object …]",
          not res["offenders"], "; ".join(res["offenders"][:5]))
    return walked


NOTES_FIT_JS = r"""
() => {
  const sec = document.querySelector('.notes');
  if (!sec) return null;
  const det = sec.querySelector('.notes__details');
  const head = sec.querySelector('.notes__head');
  if (!det || !head || det.open) return null;      // only the collapsed case is under test
  const cs = getComputedStyle(sec);
  const sr = sec.getBoundingClientRect(), dr = det.getBoundingClientRect(),
        hr = head.getBoundingClientRect();
  const flag = sec.querySelector('.notes__flag');
  const fr = flag ? flag.getBoundingClientRect() : null;
  const fcs = flag ? getComputedStyle(flag) : null;
  const padTop = parseFloat(cs.paddingTop) || 0;
  const padBottom = parseFloat(cs.paddingBottom) || 0;
  const border = (parseFloat(cs.borderTopWidth) || 0) + (parseFloat(cs.borderBottomWidth) || 0);
  const flagBlock = fr
    ? Math.round(fr.height + (parseFloat(fcs.marginTop) || 0) + (parseFloat(fcs.paddingTop) || 0))
    : 0;
  return {
    gapUnderHead: Math.round(dr.bottom - hr.bottom),
    sectionH: Math.round(sr.height),
    fitsH: Math.round(padTop + hr.height + padBottom + border + flagBlock),
    head: head.textContent.trim().slice(0, 30),
    flag: !!flag,
  };
}
"""


def assert_notes_collapsed_fits(page, label: str) -> None:
    """A collapsed Coverage panel is as tall as the words it shows.

    Measured on the deployed page 2026-11-12, on all three Records tabs: a 68px plate for a
    32px header, because `.notes__head` carries `margin-bottom: var(--sp-1)` — a gap meant
    for the list that a collapsed panel does not have. Dead space inside an honesty layer is
    how the layer stops being read.
    """
    m = page.evaluate(NOTES_FIT_JS)
    if m is None:
        return
    check(f"{label}: collapsed Coverage panel has no dead band under its header",
          m["gapUnderHead"] <= 2, str(m))
    check(f"{label}: collapsed Coverage panel height fits its content",
          m["sectionH"] <= m["fitsH"] + 2, str(m))


THREAD_NOUN_JS = r"""
() => {
  const bad = [];
  let rows = 0;
  document.querySelectorAll('.thread').forEach(row => {
    const bar = row.querySelector('.thread__bar');
    const source = ((bar && bar.dataset.source) || '').toLowerCase();
    const meta = [...row.querySelectorAll('.meta')].map(e => e.textContent).join(' | ');
    if (!/\b\d+\b/.test(meta)) return;          // no count rendered on this row
    rows += 1;
    if (source === 'sms' || source === 'email') return;   // real conversation keys
    if (/\b(messages?|thread)\b/i.test(meta)) bad.push(`${source}: ${meta.slice(0, 70)}`);
  });
  // The screen-level window note is held to the same standard: this window mixes calendar,
  // ledger and notification rows, so calling the whole window "messages" overstates it.
  const note = document.querySelector('.window-note');
  if (note && /\bmessages?\b/i.test(note.textContent)) {
    bad.push(`window note: ${note.textContent.trim().slice(0, 70)}`);
  }
  return { rows, bad };
}
"""


def assert_thread_nouns_honest(page, label: str, min_rows: int = 1) -> None:
    """A grouping the importer invented never reads as a conversation.

    `event.thread_key` is a real thread id only for sms and email; `cal:<hash>`, `ledger`,
    `notif:<package>` are synthesised by `readmodel/import_events.py:896-911`, and
    `readmodel/schema.sql` calls the column "A grouping convenience, NOT a conversation
    object". The row count is asserted so a screen that rendered no counted rows cannot pass
    by being empty (AGENTS rule 10).
    """
    res = page.evaluate(THREAD_NOUN_JS)
    check(f"{label}: counted thread rows were inspected",
          res["rows"] >= min_rows, f"{res['rows']} rows with a count")
    check(f"{label}: a synthesised grouping is never called messages or a thread",
          not res["bad"], "; ".join(res["bad"][:4]))


PREVIEW_SHAPE_JS = r"""
() => {
  const COORD = /^[a-z_]+\/[a-z_]+$/;
  const bad = [];
  let rows = 0;
  document.querySelectorAll('.thread__preview').forEach(node => {
    const text = (node.textContent || '').trim();
    if (!text) return;                      // an empty element is a different defect
    rows += 1;
    if (COORD.test(text)) bad.push(text.slice(0, 40));
  });
  return { rows, bad };
}
"""


def assert_previews_name_a_thing(page, label: str, min_rows: int = 1) -> None:
    """A Timeline one-liner names the thing; it is never a `source/kind` coordinate.

    `preview` is the only text a Timeline thread row shows (docs/16 §GET /timeline), and on
    the 2026-11-04 build it was the row's database coordinate for every row imported from
    events.db — **3,677 rows**, including 41/41 calendar rows reading
    `calendar/calendar_event` on the deployed page, while `event.title` on the same row held
    the thing's name (docs/50-backlog.md W-26). The payload is fixed at the write site (the
    `summary` CHECK in `readmodel/schema.sql`); this is the render-side net for the same
    value, placed here because that defect reached a screen with the whole suite green.

    The pattern is anchored and deliberately narrow. Measured: an unanchored shape test
    (`[a-z_]*/[a-z_]*`) also hits **16 legitimate rows** on the deployed build — all `email`,
    one-liners that are body snippets beginning `https://` — and 16 more on the 2026-11-12
    scratch build, there all `sms` rows whose whole body is a URL. The anchored
    `^[a-z_]+/[a-z_]+$` flags **0 of 4,643** of those while flagging **3,677/3,677**
    placeholders on the old build. Widening it to "any slash" would turn real data into
    offenders, which is the trap AGENTS rule 10 names.

    `rows` is returned so a screen that rendered no previews cannot pass by being empty.
    """
    res = page.evaluate(PREVIEW_SHAPE_JS)
    check(f"{label}: timeline one-liners were inspected",
          res["rows"] >= min_rows, f"{res['rows']} previews rendered")
    check(f"{label}: no timeline one-liner is a `source/kind` coordinate",
          not res["bad"], "; ".join(res["bad"][:4]))


#: profiles whose fixture `/infra` rows all carry a non-negative `staleness_seconds` and a
#: bounded window, so every tile owes an age clause (`future-event` deliberately does not —
#: its whole point is a negative age and a tile that reports none). The `ownwork-*` profiles
#: are `live` everywhere except `own_work`, so they owe the collector age clauses too.
POSITIVE_AGE_PROFILES = ("live", "noisy", "live-brief", "stale-brief", "scoped", "apishape", "blank",
                         "ownwork-failed", "ownwork-none", "stale-build")

#: W-39. The read model's build age is read from the payload's own fields, then compared with
#: what the screen says. Everything is derived in the browser from what the page was served:
#: `/health` for the age and the verdict, the page's own `.notes` and `.heartbeat` for the words.
BUILD_AGE_JS = r"""
async () => {
  const api = new URLSearchParams(location.search).get('api');
  const h = await (await fetch(api + '/health')).json();
  const rm = h.read_model || {};
  const clock = Date.now();                                   // the frozen fixture clock
  const derived = rm.built_at ? Math.round((clock - Date.parse(rm.built_at)) / 1000) : null;
  const notes = [...document.querySelectorAll('.notes .note')].map(li => ({
    conn: (li.querySelector('.note__conn') || {}).textContent || '',
    status: li.dataset.status,
    text: li.textContent,
  }));
  const hb = document.querySelector('.heartbeat');
  const summary = document.querySelector('.notes__summary');
  return {
    build: rm.build, age: rm.built_age_seconds, derived,
    notes, heartbeat: hb ? hb.textContent : null,
    summary: summary ? summary.textContent : null,
    hasStrip: !!document.querySelector('.notes'),
  };
}
"""


def assert_build_age(page, profile: str, port: int, goto_tab) -> int:
    """W-39: a stopped refresh is stated on every screen with a coverage strip, and the Infra
    heartbeat names the build age. Returns how many screens it walked (rule 10: the caller
    asserts that it walked them, so an empty walk cannot pass)."""
    stale = profile == "stale-build"
    walked = 0
    for tab in ("queue", "timeline", "infra", "brief"):
        goto_tab(tab)
        if tab == "infra":
            page.wait_for_selector(".heartbeat", timeout=8000)
        got = page.evaluate(BUILD_AGE_JS)
        label = f"{profile}: {tab}"
        walked += 1
        check(f"{label}: the page has a coverage strip to carry the note", got["hasStrip"])
        check(f"{label}: the served build age equals now minus built_at (rule 9)",
              got["age"] is not None and got["age"] == got["derived"], json.dumps(got)[:300])
        rm_notes = [n for n in got["notes"] if n["conn"].strip() == "readmodel"]
        if stale:
            minutes = round(got["age"] / 60)
            check(f"{label}: build is stale in the payload", got["build"] == "stale", str(got["build"]))
            check(f"{label}: the strip carries one partial `readmodel` note",
                  len(rm_notes) == 1 and rm_notes[0]["status"] == "partial", str(rm_notes))
            check(f"{label}: the note states the age in words, derived from the payload",
                  len(rm_notes) == 1 and f"last built {minutes} minutes ago" in rm_notes[0]["text"],
                  str(rm_notes))
            check(f"{label}: the strip's summary counts it as partial",
                  got["summary"] is not None and "partial" in got["summary"], str(got["summary"]))
        else:
            check(f"{label}: a fresh build adds no `readmodel` note", not rm_notes, str(rm_notes))
        if tab == "infra":
            hb = got["heartbeat"] or ""
            minutes = round(got["age"] / 60)
            want = f"build {minutes}m old" + (" — stale" if stale else "")
            check(f"{label}: the heartbeat names the build age ({want!r})",
                  want in hb and ("newest event" in hb), hb)
            check(f"{label}: the heartbeat says stale only when the API did",
                  ("— stale" in hb) == stale, hb)
    return walked


def open_rows(page) -> None:
    """Open every queue row's disclosure (W-8). Content the compact face hides — the
    description, the event-time jump, "why this row" — is only visible once a row is open,
    so checks that read it open the rows first. A re-render closes them again."""
    page.evaluate("document.querySelectorAll('.card__row').forEach(d => { d.open = true; })")
    page.wait_for_timeout(60)


def expand_fold(page) -> None:
    """Open the labelled fold under the short list and wait for its rows (W-8)."""
    t = page.locator(".fold__toggle")
    if t.count() and t.first.get_attribute("aria-expanded") == "false":
        n = int(t.first.get_attribute("data-fold-count") or "0")
        t.first.click()
        if n:                       # an empty fold has no rows to wait for
            page.wait_for_selector(".fold .card--queue", timeout=8000)
        page.wait_for_timeout(120)


def collapse_fold(page) -> None:
    """Close the fold again, so later row counts are the short list's own (W-8)."""
    t = page.locator(".fold__toggle")
    if t.count() and t.first.get_attribute("aria-expanded") == "true":
        t.first.click()
        page.wait_for_timeout(120)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_fixture(profile: str, port: int) -> subprocess.Popen:
    p = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "fixture_server.py"),
         "--port", str(port), "--profile", profile],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(80):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return p
        except OSError:
            time.sleep(0.05)
    p.kill()
    raise RuntimeError("fixture did not start")


def url(port: int, tab: str = "today") -> str:
    return f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab={tab}"


PROBE = 'onerror'

#: The HTML-injection string the debrief fixture carries (fixture_server.PROBES["img"]); the reading view must
#: show it as characters. Kept in step by the walked-nothing guard in `format_problems`, which fails if the
#: payload does not contain it.
PROBES = {"img": '<img src=x onerror="window.__XSS=1">'}

#: The queue payload exactly as the page holds it, reduced to what W-41's checks compare. The
#: expectation is read from the served payload, never typed in (rule 9).
QUEUE_SERVED_JS = """() => {
  const v = (window.__lifeos_views || {}).queue || {};
  const rows = Array.isArray(v.results) ? v.results : [];
  return {keys: rows.map(r => r.kind + ':' + r.id), n: rows.length, section: v.section,
          top_total: (v.counts || {}).top_total, fold_total: (v.counts || {}).fold_total};
}"""

#: Where the Today list sits, in the page's own coordinates.
TODAY_LIST_GEOM_JS = """() => {
  const g = document.querySelector('.today__greeting'), l = document.querySelector('.today__list');
  const c = document.querySelector('.debrief');
  const d = document.querySelector('.deck'), f = document.querySelector('.today__list .card--queue');
  const after = (a, b) => !!(a && b && (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING));
  const top = (e) => e ? e.getBoundingClientRect().top : null;
  return {vw: window.innerWidth, vh: window.innerHeight,
          firstTop: top(f),
          debriefUnderGreeting: !!g && !!c && g.nextElementSibling === c,
          // W-46: the debrief card leads and the list is the very next block under it; before W-46
          // the list sat directly under the greeting with its first row above y = 520.
          directlyUnderDebrief: !!c && !!l && c.nextElementSibling === l,
          gapBelowDebrief: (c && l) ? l.getBoundingClientRect().top - c.getBoundingClientRect().bottom : null,
          beforeDeck: after(l, d), listBottom: l ? l.getBoundingClientRect().bottom : null,
          deckTop: top(d)};
}"""


def seen(page, sel: str, timeout: int = 8000) -> bool:
    """True when `sel` shows up. A planted defect must be a FAIL line, not a harness crash:
    `wait_for_selector` raises, which would end the run before the guards after it are shown."""
    try:
        page.wait_for_selector(sel, timeout=timeout)
        return True
    except Exception:  # playwright TimeoutError
        return False


def today_keys(page) -> list:
    return page.evaluate("() => [...document.querySelectorAll('.today__list .card--queue')]"
                         ".map(c => c.dataset.key)")


def assert_today_waiting(page, profile: str, goto) -> None:
    """W-41: the first screen shows what is waiting, and every item opens.

    The expectations come from the payload the page was served (rule 9) and from the Queue
    screen itself: the point of the item is that Today uses the Queue's rows, so the strongest
    check is that Today and Records > Queue show the same keys in the same order. Leaves the
    fixture's dismissal state as it found it (the dismiss is undone), because the `noisy`
    profile's later checks depend on the short list being whole."""
    label = f"W-41 {profile}"
    goto("today")
    if not seen(page, ".today__list .card--queue"):
        check(f"{label}: the short list renders on Today from the server's `top` section", False,
              "no row appeared in .today__list")
        return
    served = page.evaluate(QUEUE_SERVED_JS)
    keys = today_keys(page)

    check(f"{label}: the short list renders on Today from the server's `top` section",
          served["section"] == "top" and len(keys) >= 5 and keys == served["keys"],
          f"served {served['keys']} vs on screen {keys}")
    classes = page.evaluate("() => [...document.querySelectorAll('.today__list .card--queue')]"
                            ".map(c => c.className)")
    check(f"{label}: Today's rows are the Queue's own component, one dismiss control each",
          all("card--compact" in c for c in classes)
          and page.locator(".today__list button.btn--dismiss").count() == len(keys),
          str(classes[:2]))
    db = page.locator(".today__list button.btn--dismiss").first.bounding_box()
    check(f"{label}: the dismiss control on Today is >=44 px",
          db is not None and db["width"] >= 44 and db["height"] >= 44, str(db))

    geom = page.evaluate(TODAY_LIST_GEOM_JS)
    check(f"{label}: the viewport really is 390x844 (so the y below means something)",
          geom["vw"] == 390 and geom["vh"] == 844, json.dumps(geom))
    # W-46 moved this on purpose: the debrief is the first thing on Today, so the list's first row is
    # no longer above y = 520 (it was, through W-41). What is kept is "directly below the debrief, ahead
    # of the deck"; the order itself is asserted in `assert_debrief_home`.
    check(f"{label}: the first waiting row starts above y = {FIRST_ROW_MAX_Y} (W-41's clause, restored by W-49; "
          f"measured y = {geom['firstTop']})", not first_row_problem(geom["firstTop"]),
          first_row_problem(geom["firstTop"]))
    page.evaluate("() => { document.querySelector('.today__list').style.marginTop = '330px'; }")
    pushed = page.evaluate(TODAY_LIST_GEOM_JS)
    page.evaluate("() => { document.querySelector('.today__list').style.marginTop = ''; }")
    check("PLANT: the list pushed 330 px down the page (what a tall debrief card does) fails the first-row predicate",
          first_row_problem(pushed["firstTop"]) != "", f"y = {pushed['firstTop']}")
    check(f"{label}: the list is the next block under the debrief card, a stack-gap below it",
          geom["debriefUnderGreeting"] and geom["directlyUnderDebrief"]
          and geom["gapBelowDebrief"] is not None and 0 <= geom["gapBelowDebrief"] <= 40
          and geom["firstTop"] is not None, json.dumps(geom))
    check(f"{label}: the list sits ahead of the deck",
          geom["beforeDeck"] and geom["listBottom"] <= geom["deckTop"] + 1, json.dumps(geom))
    check(f"{label}: no second poller (the one 60 s timer still drives the queue)",
          open(os.path.join(HERE, "app.js"), encoding="utf-8").read().count("setInterval(") == 1)

    # a row opens
    page.locator(".today__list .card--queue .card__face").first.click()
    page.wait_for_timeout(120)
    opened = page.evaluate("""() => {
      const d = document.querySelector('.today__list .card__row[open]');
      if (!d) return null;
      const m = d.querySelector('.card__more');
      const b = m && m.getBoundingClientRect();
      return {visible: !!b && b.height > 0, text: m ? m.textContent : ''};
    }""")
    check(f"{label}: tapping a row on Today opens its detail",
          opened is not None and opened["visible"] and "why this row" in opened["text"],
          json.dumps(opened))

    # the same rows, same order, as Records > Queue
    goto("today")
    seen(page, ".today__list .card--queue")
    today = today_keys(page)
    goto("records")
    seen(page, ".queue .card--queue")
    queue = page.evaluate("() => [...document.querySelectorAll('.queue .card--queue')]"
                          ".filter(c => !c.closest('.fold')).map(c => c.dataset.key)")
    check(f"{label}: Today and Records > Queue show the same rows in the same order",
          len(today) >= 5 and today == queue, f"today {today} vs queue {queue}")

    # the tile is a way in
    goto("today")
    seen(page, ".today__list .card--queue")
    tile = page.locator(".count--link")
    tb = tile.first.bounding_box() if tile.count() else None
    name = tile.first.get_attribute("aria-label") if tile.count() else None
    n_shown = page.locator(".count__n").first.inner_text().strip()
    check(f"{label}: the waiting count is a button with a name that says where it goes",
          tile.count() == 1 and tile.first.evaluate("e => e.tagName") == "BUTTON"
          and name is not None and name.startswith(f"{served['n']} ")
          and "queue" in name.lower() and n_shown == str(served["n"]),
          f"{name!r} shows {n_shown!r} for {served['n']} served")
    check(f"{label}: the tile's target is at least 44 px each way",
          tb is not None and tb["width"] >= 44 and tb["height"] >= 44, str(tb))
    if tile.count():
        tile.first.click()
    seen(page, ".segmented--records")
    page.wait_for_timeout(200)
    landed = page.evaluate("""() => ({
      tab: (document.querySelector('.tab[aria-selected="true"]') || {dataset: {}}).dataset.tab,
      seg: (document.querySelector('.seg.is-on') || {dataset: {}}).dataset.recordsTab,
      cards: document.querySelectorAll('.queue .card--queue').length,
      fold: (document.querySelector('.fold__toggle') || {getAttribute: () => null}).getAttribute('aria-expanded')})""")
    check(f"{label}: tapping the tile lands on Records > Queue, fold closed",
          landed["tab"] == "records" and landed["seg"] == "queue" and landed["cards"] >= 5
          and landed["fold"] == "false", json.dumps(landed))

    # "+ N more": N is the server's, and it opens the fold
    goto("today")
    seen(page, ".today__list .card--queue")
    more = page.locator(".today__more")
    mb = more.first.bounding_box() if more.count() else None
    check(f"{label}: '+ N more' states the server's fold_total, not a page length",
          more.count() == 1 and served["fold_total"] and more.first.inner_text().strip()
          == f"+ {served['fold_total']} more"
          and more.first.get_attribute("data-more-count") == str(served["fold_total"]),
          f"{more.first.inner_text() if more.count() else None!r} vs fold_total {served['fold_total']}")
    check(f"{label}: '+ N more' is at least 44 px tall",
          mb is not None and mb["height"] >= 44, str(mb))
    if more.count():
        more.first.click()
    seen(page, ".fold .card--queue")
    page.wait_for_timeout(250)
    at_fold = page.evaluate("""() => {
      const t = document.querySelector('.fold__toggle'), h = document.querySelector('.app-header');
      const b = t ? t.getBoundingClientRect() : null;
      return {seg: (document.querySelector('.seg.is-on') || {dataset: {}}).dataset.recordsTab,
              expanded: t ? t.getAttribute('aria-expanded') : null,
              foldRows: document.querySelectorAll('.fold .card--queue').length,
              top: b ? b.top : null, headerBottom: h.getBoundingClientRect().bottom,
              scrolled: document.querySelector('#app-main').scrollTop, vh: window.innerHeight};
    }""")
    # "At the fold": the page was scrolled to it (the short list alone is taller than the
    # screen's top half) and its toggle is on screen, clear of the header above and the 170 px
    # tab bar and fade below. A page that stayed at the top has the toggle ~700 px down.
    check(f"{label}: '+ N more' opens Records > Queue at the fold, open, rows loaded",
          at_fold["seg"] == "queue" and at_fold["expanded"] == "true" and at_fold["foldRows"] >= 1
          and at_fold["scrolled"] > 0 and at_fold["top"] is not None
          and at_fold["headerBottom"] - 2 <= at_fold["top"] < at_fold["vh"] - 170,
          json.dumps(at_fold))

    # dismiss on Today: the row goes, the server is asked again, the list is the server's
    goto("today")
    seen(page, ".today__list .card--queue")
    before = today_keys(page)
    more_of = lambda: (page.locator(".today__more").first.get_attribute("data-more-count")
                       if page.locator(".today__more").count() else None)
    before_more = more_of()
    first = before[0]
    asked_again = True
    try:
        with page.expect_response(lambda r: "/inbox?section=top" in r.url and r.request.method == "GET",
                                  timeout=4000):
            page.locator(".today__list .card--queue .btn--dismiss").first.click()
    except Exception:  # playwright TimeoutError: the client never asked the server again
        asked_again = False
    page.wait_for_timeout(350)
    check(f"{label}: after a dismissal Today asks the server for the short list again",
          asked_again)
    after = today_keys(page)
    served2 = page.evaluate(QUEUE_SERVED_JS)
    check(f"{label}: dismissing on Today removes that row",
          first not in after, f"{first} still in {after}")
    check(f"{label}: the list is then the server's own (refilled, not hand-edited)",
          after == served2["keys"] and first not in served2["keys"],
          f"on screen {after} vs served {served2['keys']}")
    if profile == "noisy":
        # `noisy` has a full short list and 66 rows under the fold, so a freed slot must be
        # taken by the next row the SERVER ranks: a key that was not there before, and a fold
        # count one lower. A client that merely deleted the row would show 6 and 66.
        new_keys = [k for k in after if k not in before]
        check("W-41 noisy: the freed slot is refilled by the next row the server ranks",
              len(after) == len(before) and len(new_keys) == 1
              and more_of() == str(served2["fold_total"]) and str(served2["fold_total"]) != before_more,
              f"before {before} ({before_more} more) after {after} ({served2['fold_total']} more)")
    check(f"{label}: the 'dismissed · Undo' row is on Today too",
          page.locator(".today__list .undo").count() == 1)
    page.locator("#toast .btn--undo").click()
    page.wait_for_timeout(600)
    check(f"{label}: undo on Today puts the row back, from the server",
          today_keys(page) == before, f"{today_keys(page)} vs {before}")


#: W-44. What can sit on top of Today's content, and whether the waiting list can be read. Measured
#: in the page, not reasoned about: the scroller (`#app-main`) is swept top to bottom, and at each
#: offset every row of the list is tested against every visible `position: fixed|sticky` element
#: (tab bar, header, toast, the player, anything a later change adds). A row is reachable if at
#: SOME offset it lies wholly inside the scroller and no such element touches it. `inject` plants a
#: defect (a fixed element) so the guard can be shown to fail (AGENTS.md rule 10).
TODAY_COVER_JS = """(inject) => {
  const main = document.querySelector('#app-main');
  const rows = [...document.querySelectorAll('.today__list .card--queue')];
  let planted = null;
  if (inject) {
    planted = document.createElement('div');
    planted.setAttribute('data-planted', '1');
    planted.style.cssText = 'position:fixed;left:0;right:0;z-index:99;background:rgba(255,0,0,.5);'
      + (inject.cover === 'rows'
          ? 'top:' + (main.getBoundingClientRect().top) + 'px;bottom:0'
          : 'bottom:0;height:' + inject.height + 'px');
    document.body.append(planted);
  }
  const visible = el => {
    const cs = getComputedStyle(el), r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0.05;
  };
  const floaters = () => [...document.querySelectorAll('body *')].filter(el => {
    const p = getComputedStyle(el).position;
    return (p === 'fixed' || p === 'sticky') && visible(el) && !el.contains(main);
  });
  const hit = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
  const name = el => el.tagName.toLowerCase() + (el.className && typeof el.className === 'string'
                                                  ? '.' + el.className.trim().split(/\\s+/)[0] : '');
  const max = main.scrollHeight - main.clientHeight;
  const offsets = [];
  for (let y = 0; y < max; y += 24) offsets.push(y);
  offsets.push(max);
  const reachable = new Set(), seenFloaters = new Set();
  const saved = main.scrollTop;
  for (const y of offsets) {
    main.scrollTo({top: y, behavior: 'instant'});
    const mr = main.getBoundingClientRect();
    const fl = floaters().map(el => [name(el), el.getBoundingClientRect()]);
    fl.forEach(f => seenFloaters.add(f[0]));
    rows.forEach((row, i) => {
      const r = row.getBoundingClientRect();
      if (r.top >= mr.top && r.bottom <= mr.bottom && !fl.some(f => hit(r, f[1]))) reachable.add(i);
    });
  }
  // the end of the scroll: the last thing on Today must clear every floating element
  main.scrollTo({top: max, behavior: 'instant'});
  const today = document.querySelector('.today');
  const last = today ? [...today.children].filter(visible).pop() : null;
  // only the last 24 px of it: the brief's prose makes the deck taller than the screen, and its top
  // is meant to be under the header by then; what must clear every floating element is its END
  const lr0 = last ? last.getBoundingClientRect() : null;
  const lr = lr0 ? {left: lr0.left, right: lr0.right, bottom: lr0.bottom, top: Math.max(lr0.top, lr0.bottom - 24)} : null;
  const endFl = floaters().map(el => [name(el), el.getBoundingClientRect()]);
  const endCovered = lr ? endFl.filter(f => hit(lr, f[1])).map(f => f[0]) : ['no last element'];
  const out = {rows: rows.length, offsets: offsets.length, floaters: [...seenFloaters],
               unreachable: rows.map((_, i) => i).filter(i => !reachable.has(i)),
               last: last ? name(last) : null, endCovered};
  main.scrollTo({top: saved, behavior: 'instant'});
  if (planted) planted.remove();
  return out;
}"""

#: What is in the deck: the titles of Today's modules, with an optional planted extra one so the predicate
#: that reads them can be shown to see a stranger.
DECK_TITLES_JS = """(plant) => {
  const deck = document.querySelector('.deck');
  let m = null;
  if (plant) {
    m = document.createElement('section'); m.className = 'module';
    m.innerHTML = '<h3 class="module__title">Daily Brief</h3>'; deck.append(m);
  }
  const t = [...document.querySelectorAll('.today .module__title')].map(h => h.textContent.trim());
  if (m) m.remove();
  return t;
}"""

#: W-46: the brief is no longer on Today, so neither are its floating audio bar and its "not spoken yet"
#: pill. The counted things are the ones that used to exist (`.player`, `.hero__play`, `.today--player`)
#: and the brief's own prose (`.brief__body`, `.reading`). `plant` adds one of each kind so the count can
#: be shown to move.
TODAY_BRIEF_REMNANTS_JS = """(plant) => {
  const t = document.querySelector('.today');
  const added = [];
  if (plant) {
    for (const c of ['player', 'hero__play', 'brief__body', 'reading']) {
      const n = document.createElement('div'); n.className = c; t.append(n); added.push(n);
    }
  }
  const q = (s) => t ? t.querySelectorAll(s).length : -1;
  const out = {player: q('.player'), pill: q('.hero__play'), reading: q('.reading'), briefBody: q('.brief__body'),
               padded: t ? t.classList.contains('today--player') : null,
               deckTitles: [...document.querySelectorAll('.today .module__title')].map(h => h.textContent.trim())};
  added.forEach(n => n.remove());
  return out;
}"""


def brief_remnants(m: dict) -> list:
    """What of the app's own brief is still on Today: [] when nothing is."""
    out = []
    if m["player"] != 0 or m["pill"] != 0 or m["padded"]:
        out.append(f"a brief audio bar or 'not spoken yet' pill is on Today ({m['player']} bars, {m['pill']} pills)")
    if m["reading"] != 0 or m["briefBody"] != 0:
        out.append(f"the brief's prose is on Today ({m['reading']} .reading, {m['briefBody']} .brief__body)")
    if "Daily Brief" in m["deckTitles"]:
        out.append("a 'Daily Brief' module is in the deck")
    return out


def cover_problems(m: dict, *, min_rows: int = 5) -> list:
    out = []
    if m["rows"] < min_rows or m["offsets"] < 10 or not m["floaters"]:
        out.append(f"the guard walked too little: {m['rows']} rows, {m['offsets']} offsets, "
                   f"floaters {m['floaters']}")
    if m["unreachable"]:
        out.append(f"rows {m['unreachable']} can never be read: a fixed or sticky element is always on them")
    if m["endCovered"]:
        out.append(f"at the end of the scroll {m['last']} is covered by {m['endCovered']}")
    return out


def assert_today_uncovered(page, profile: str, goto) -> None:
    """W-44: nothing fixed or sticky may hide the waiting list or the end of Today. W-46 added the other
    half: the brief's own audio bar, pill and module are GONE from Today, so nothing of them can cover
    anything. Each half is planted so it is shown able to fail."""
    label = f"W-44 {profile}"
    goto("today")
    if not seen(page, ".today__list .card--queue"):
        check(f"{label}: the list rendered, so there is something to cover", False, "no row")
        return
    seen(page, ".today .module")
    page.wait_for_timeout(300)
    m = page.evaluate(TODAY_COVER_JS, None)
    probs = cover_problems(m)
    check(f"{label}: every waiting row can be read, and the end of Today clears every floating element "
          f"(walked {m['rows']} rows x {m['offsets']} offsets, floaters {m['floaters']})",
          not probs, "; ".join(probs))
    rem = page.evaluate(TODAY_BRIEF_REMNANTS_JS, False)
    check(f"W-46 {profile}: Today carries none of the app's own brief (no audio bar, no 'not spoken yet' pill, "
          "no prose, no Daily Brief module)", not brief_remnants(rem), json.dumps(rem))
    if profile == "live":
        # rule 10: plant the defects and watch the guards fail
        full = page.evaluate(TODAY_COVER_JS, {"cover": "rows"})
        check("PLANT: a fixed layer over the whole scroller makes every row unreachable",
              len(full["unreachable"]) == full["rows"] and full["rows"] >= 5, json.dumps(full))
        low = page.evaluate(TODAY_COVER_JS, {"cover": "end", "height": 400})
        check("PLANT: a fixed 400 px bar at the bottom covers the end of Today",
              bool(low["endCovered"]), json.dumps(low))
        check("PLANT: a guard that walked nothing is itself a failure",
              bool(cover_problems({"rows": 0, "offsets": 0, "floaters": [], "unreachable": [],
                                   "endCovered": [], "last": None})))
        planted = page.evaluate(TODAY_BRIEF_REMNANTS_JS, True)
        check("PLANT: a player bar, a pill and brief prose planted into Today are all counted as remnants",
              len(brief_remnants(planted)) >= 2, json.dumps(planted))
        check("PLANT: a 'Daily Brief' deck module is seen by the deck predicate",
              "Daily Brief" in page.evaluate(DECK_TITLES_JS, True))
        deck = page.evaluate(DECK_TITLES_JS, False)
        check("W-103 live: the deck holds Weather, Up next, Mail, Meals, and Watch (no Daily Brief module)",
              deck == ["Weather", "Up next", "Mail", "Meals", "Watch"], str(deck))


def assert_today_empty(page, profile: str, goto) -> None:
    """W-41: what Today says when the short list is empty, per coverage state. The calm
    sentence is only for a list we know to be empty; a dead feed, a declared hole or no
    statement at all each keep their own, louder, wording."""
    label = f"W-41 {profile}"
    goto("today")
    if not seen(page, ".today__list"):
        check(f"{label}: Today has a waiting-list block at all", False, "no .today__list")
        return
    txt = page.locator(".today__list").inner_text()
    if profile in ("empty", "notgen"):
        check(f"{label}: an empty list reads 'Nothing needs you right now'",
              "Nothing needs you right now" in txt and page.locator(".today__list .card--queue").count() == 0,
              txt[:120])
        check(f"{label}: ...and, with a dead feed, it is the UNKNOWN treatment, never the calm one",
              page.locator(".today__list .empty--unknown").count() == 1
              and page.locator(".today__list .empty--quiet").count() == 0)
        check(f"{label}: the tile still says 0, and is still a way in",
              page.locator(".count__n").first.inner_text().strip() == "0"
              and "0 things" in (page.locator(".count--link").get_attribute("aria-label") or ""))
    elif profile == "blank":
        # `blank` serves rows with no `data_notes`: the rows still show (they are the server's),
        # but nothing on Today may call the screen calm, and the feeds tile keeps saying why.
        check(f"{label}: with no statement about coverage, Today never says the list is calmly empty",
              page.locator(".today__list .empty--quiet").count() == 0
              and "Nothing needs you right now" not in txt
              and "holes declared" in page.locator(".today__counts").inner_text(),
              txt[:120])
    elif profile == "error":
        check(f"{label}: a failed fetch is loud on Today, not an empty list",
              "NO ANSWER" in txt and page.locator(".today__list .empty--quiet").count() == 0
              and "Nothing needs you right now" not in txt, txt[:120])


def assert_today_quiet(page, profile: str, goto) -> None:
    """W-41: the calm empty list, in the one state that earns it — every feed reporting and the
    short list empty. The fixture has no such profile, so the answer is rewritten in flight; the
    fold count in it is what '+ N more' must then show."""
    served = {"fold": 3}

    def quiet(route):
        resp = route.fetch()
        body = resp.json()
        body["results"] = []
        body["counts"] = {"top_total": 0, "fold_total": served["fold"]}
        body["data_notes"] = [{"connection": "sms-sync", "status": "ok", "note": "collecting"}]
        route.fulfill(status=200, content_type="application/json; charset=utf-8",
                      body=json.dumps(body))

    page.route(re.compile(r".*/inbox\?section=top"), quiet)
    try:
        goto("today")
        title = (page.locator(".today__list .empty .t3").first.inner_text().strip()
                 if seen(page, ".today__list .empty") else None)
        check(f"W-41 {profile}: with every feed reporting, an empty list reads exactly 'Nothing needs you right now'",
              title == "Nothing needs you right now"
              and page.locator(".today__list .empty--quiet").count() == 1, repr(title))
        check(f"W-41 {profile}: an empty short list still offers the fold's count, from the server",
              page.locator(".today__more").count() == 1
              and page.locator(".today__more").first.inner_text().strip() == f"+ {served['fold']} more")
    finally:
        page.unroute(re.compile(r".*/inbox\?section=top"), quiet)


# ---------------------------------------------------------------------------
# W-46 — Today leads with the latest debrief
# ---------------------------------------------------------------------------
#
# Every expectation below is derived from the payload the PAGE was served (rule 9), by code that is
# not app.js's: the header from `kind`/`slot`/`debrief_date`/`written_at_utc` in Python (zoneinfo), the
# sections from `results[0].sections`, the missing-note from `missing_today[].note`, the link from
# `earlier_today`. Each guard is planted (rule 10): a defect is made on purpose and must be seen.

from zoneinfo import ZoneInfo  # noqa: E402

CHICAGO_TZ = ZoneInfo("America/Chicago")

#: What Today's column must hold, in order: the greeting, the debrief, what is waiting, the counts, the deck.
TODAY_ORDER = ["today__greeting", "debrief", "today__list", "today__counts", "deck"]

#: Our own words must not carry the plumbing: the importer, the model, the box it runs on, the agent.
PLUMBING_RE = re.compile(r"\b(read[- ]model|hermes|vault|import(?:ed|s|ing|er)?)\b", re.I)

DEBRIEF_DOM_JS = """() => {
  const t = document.querySelector('.today'), c = document.querySelector('.debrief');
  const f = document.querySelector('.today__list .card--queue');
  // W-49: one entry per section ROW the card lists. A row is one line: the heading element is a single
  // text line (nowrap + ellipsis), the button around it is the 44 px target.
  const secs = [...document.querySelectorAll('.debrief__section')].map(li => {
    const b = li.querySelector('.debrief__row'), h = li.querySelector('.debrief__heading');
    const cs = h ? getComputedStyle(h) : null;
    return {h: b ? Math.round(b.getBoundingClientRect().height) : 0,
            headingH: h ? Math.round(h.getBoundingClientRect().height) : 0,
            truncates: !!cs && cs.textOverflow === 'ellipsis' && cs.whiteSpace === 'nowrap' && cs.overflow === 'hidden',
            clipped: !!h && h.scrollWidth > h.clientWidth + 1,
            hasHeading: !!h};
  });
  const more = document.querySelector('[data-debrief-more]');
  const arrived = document.querySelector('.debrief__arrived');
  return {
    order: t ? [...t.children].map(e => e.className.split(' ')[0]) : [],
    title: c && c.querySelector('.debrief__title') ? c.querySelector('.debrief__title').textContent : null,
    headings: [...document.querySelectorAll('.debrief__section .debrief__heading')].map(e => e.textContent),
    headingStrong: [...document.querySelectorAll('.debrief__section .debrief__heading')]
                     .map(e => [...e.querySelectorAll('strong')].map(s => s.textContent)),
    sections: secs,
    cardH: c ? c.getBoundingClientRect().height : null,
    firstRowTop: f ? f.getBoundingClientRect().top : null,
    cardText: c ? c.innerText : '',
    bodies: c ? c.querySelectorAll('.debrief__text, .debrief__list, .debrief__sub').length : 0,
    more: more ? {text: more.textContent, h: more.getBoundingClientRect().height} : null,
    arrived: arrived ? arrived.textContent : null,
    isToday: c ? c.dataset.isToday : null, kind: c ? c.dataset.debriefKind : null,
    notes: [...document.querySelectorAll('.debrief__note')].map(e => ({kind: e.dataset.debriefNote, text: e.textContent})),
    earlier: [...document.querySelectorAll('.debrief__earlier')].map(e => ({text: e.textContent, h: e.getBoundingClientRect().height})),
    controls: c ? [...c.querySelectorAll('button, audio, video, [role="button"]')]
                    .map(e => (e.getAttribute('aria-label') || '') + '|' + e.textContent) : [],
    mediaEls: c ? c.querySelectorAll('audio, video').length : 0,
    readAll: (() => { const b = document.querySelector('[data-debrief-read-all]');
                      const r = b ? b.getBoundingClientRect() : null; return r ? {w: r.width, h: r.height} : null; })(),
    served: (window.__lifeos_views || {}).debrief || null,
  };
}"""

#: Where the reading view sits after a tap: the page's one scroller, and section `i` inside it (W-49).
DEBRIEF_FOCUS_JS = """(i) => {
  const main = document.querySelector('#app-main'), r = document.querySelector('.debrief-read');
  if (!main || !r) return null;
  const sec = r.querySelector('.debrief-read__section[data-debrief-section="' + i + '"]');
  if (!sec) return {found: false};
  const btn = sec.querySelector('button'), body = sec.querySelector('.debrief__text');
  const mr = main.getBoundingClientRect(), sr = sec.getBoundingClientRect();
  const bb = body.getBoundingClientRect();
  return {found: true, scrollTop: main.scrollTop, top: sr.top - mr.top, mainH: main.clientHeight,
          atEnd: main.scrollTop + main.clientHeight >= main.scrollHeight - 1,
          expanded: btn.getAttribute('aria-expanded'), open: sec.dataset.open,
          textVisible: bb.height > 0 && bb.width > 0 && getComputedStyle(body).display !== 'none',
          allOpen: [...r.querySelectorAll('.debrief-read__section')].every(x => x.dataset.open === 'true'),
          tab: (document.querySelector('.tab[aria-selected="true"]') || {dataset: {}}).dataset.tab,
          screenTitle: document.querySelector('#screen-title').textContent};
}"""

#: The reading view as the page renders it. `plant` makes one of two defects on purpose.
DEBRIEF_READ_JS = """(plant) => {
  const r = document.querySelector('.debrief-read'), plate = document.querySelector('.debrief-read__plate');
  const main = document.querySelector('#app-main');
  if (!r || !plate) return null;
  if (plant === 'cap') { plate.style.maxHeight = '200px'; plate.style.overflowY = 'auto'; }
  const hidden = [];
  if (plant === 'hide') { const x = r.querySelector('.debrief-read__section .debrief__text'); x.hidden = true; hidden.push(x); }
  const vis = (e) => { const b = e.getBoundingClientRect(); return b.height > 0 && b.width > 0 && getComputedStyle(e).display !== 'none'; };
  // a scroll-in-a-scroll: anything inside the view that scrolls on its own, or clips what it holds
  const scrollers = [r, ...r.querySelectorAll('*')].filter(e => {
    const cs = getComputedStyle(e);
    return /(auto|scroll)/.test(cs.overflowY) || cs.maxHeight !== 'none'
        || (/(hidden|clip)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 1);
  }).map(e => e.tagName.toLowerCase() + '.' + String(e.className).split(' ')[0]);
  const out = {
    scrollers, plateH: plate.getBoundingClientRect().height, plateScrollH: plate.scrollHeight, vh: window.innerHeight,
    mainScrolls: main.scrollHeight > main.clientHeight + 1,
    title: (plate.querySelector('.debrief__title') || {}).textContent || null,
    sections: [...r.querySelectorAll('.debrief-read__section')].map(s => ({
      heading: s.querySelector('.reading__section').textContent,
      visible: vis(s.querySelector('.debrief__text')),
      text: s.querySelector('.debrief__text').innerText.replace(/\\s+/g, ' ').trim()})),
    screenTitle: document.querySelector('#screen-title').textContent,
    tab: (document.querySelector('.tab[aria-selected="true"]') || {dataset: {}}).dataset.tab,
    id: plate.dataset.debriefReading,
  };
  if (plant === 'cap') { plate.style.maxHeight = ''; plate.style.overflowY = ''; }
  hidden.forEach(x => { x.hidden = false; });
  return out;
}"""

#: W-50: the SHAPE of every section in the reading view — its text, its spans, its lists, its paragraphs as
#: lines, and anything in it that is not one of the elements the renderer is allowed to make. It works on a
#: COPY of the plate, so `plant` can break the copy on purpose (raw asterisks, a span for bold, a flat list,
#: a joined verse, an <img>, an anchor) without touching what the page shows.
DEBRIEF_FORMAT_JS = """(plant) => {
  const live = document.querySelector('.debrief-read__plate');
  if (!live) return null;
  const plate = live.cloneNode(true);
  const squash = (s) => s.replace(/\\s+/g, ' ').trim();
  const plain = (n) => {
    if (n.nodeType === 3) return n.data;
    if (n.nodeName === 'BR') return ' ';
    const kids = [...n.childNodes].map(plain).join('');
    return /^(P|LI|UL|OL|H4|DIV)$/.test(n.nodeName) ? ' ' + kids + ' ' : kids;
  };
  const swap = (e, node) => e.replaceWith(node);
  const PLANTS = {
    raw: (p) => { const s = p.querySelector('.debrief__text strong'); swap(s, document.createTextNode('**' + s.textContent + '**')); },
    spanbold: (p) => { const s = p.querySelector('.debrief__text strong'); const x = document.createElement('span'); x.textContent = s.textContent; swap(s, x); },
    noem: (p) => { const s = p.querySelector('.debrief__text em'); const x = document.createElement('span'); x.textContent = s.textContent; swap(s, x); },
    flatol: (p) => { const o = p.querySelector('.debrief__text > ol'); const q = document.createElement('p'); q.textContent = o.textContent; swap(o, q); },
    flatnest: (p) => { const n = p.querySelector('.debrief__list--nested'); const top = n.parentElement.parentElement;
                       [...n.children].forEach(li => top.append(li)); n.remove(); },
    joinverse: (p) => { for (const b of [...p.querySelectorAll('.debrief__text p br')]) b.replaceWith(document.createTextNode(' ')); },
    injected: (p) => { p.querySelector('.debrief__text p').append(document.createElement('img')); },
    boldtag: (p) => { const b = document.createElement('b'); b.textContent = 'not bold'; p.querySelector('.debrief__text p').append(b); },
    anchor: (p) => { const a = document.createElement('a'); a.setAttribute('href', 'https://example.invalid/'); a.textContent = 'link';
                     p.querySelector('.debrief__text p').append(a); },
    onattr: (p) => { p.querySelector('.debrief__text p').setAttribute('onclick', 'window.__XSS=1'); },
    headraw: (p) => { const s = p.querySelector('.debrief-read__heading strong'); swap(s, document.createTextNode('**' + s.textContent + '**')); },
  };
  if (plant) PLANTS[plant](plate);
  const pair = /\\*\\*(?=\\S)[\\s\\S]*?(?<=\\S)\\*\\*/;
  const stars = (root) => { const out = [], w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT); let n;
                            while ((n = w.nextNode())) if (pair.test(n.data)) out.push(n.data.slice(0, 60)); return out; };
  const ALLOWED = /^(P|UL|OL|LI|H4|STRONG|EM|CODE|BR)$/;
  const sections = [...plate.querySelectorAll('.debrief-read__section')].map(sec => {
    const body = sec.querySelector('.debrief__text'), head = sec.querySelector('.debrief-read__heading');
    const nested = [...body.querySelectorAll('.debrief__list--nested')];
    return {
      heading: {text: head.textContent, strong: [...head.querySelectorAll('strong')].map(e => e.textContent), stars: stars(head)},
      shape: {
        text: squash(plain(body)),
        strong: [...body.querySelectorAll('strong')].map(e => e.textContent),
        em: [...body.querySelectorAll('em')].map(e => e.textContent),
        code: [...body.querySelectorAll('code')].map(e => e.textContent),
        lists: [...body.querySelectorAll(':scope > ol, :scope > ul')]
                 .map(l => [l.tagName.toLowerCase(), l.querySelectorAll(':scope > li').length]),
        nestedLists: nested.length,
        nestedItems: body.querySelectorAll('.debrief__list--nested > li').length,
        nestedBad: nested.filter(l => !(l.parentElement && l.parentElement.tagName === 'LI'
                     && l.parentElement.parentElement.parentElement === body)).length,
        itemBreaks: body.querySelectorAll('li > br').length,
        lines: [...body.querySelectorAll(':scope > p')].map(p => { const segs = [''];
                 for (const c of p.childNodes) { if (c.nodeName === 'BR') segs.push(''); else segs[segs.length - 1] += c.textContent; }
                 return segs.map(s => s.trim()); }),
        subs: [...body.querySelectorAll(':scope > h4')].map(h => h.textContent),
        sentences: [...body.querySelectorAll(':scope > ul.debrief__list--sentences')]
                     .map(u => [...u.querySelectorAll(':scope > li')].map(li => squash(plain(li)))),
        alien: [...body.querySelectorAll('*')].filter(e => !ALLOWED.test(e.tagName)).map(e => e.tagName.toLowerCase()),
        attrs: [...body.querySelectorAll('*')].filter(e => [...e.attributes].some(a => !['class', 'start'].includes(a.name)))
                 .map(e => e.tagName.toLowerCase()),
        stars: stars(body),
      },
    };
  });
  return {sections, xss: !!window.__XSS,
          liveInjected: live.querySelectorAll('.debrief__text img, .debrief__text script, .debrief__text svg, .debrief__text iframe').length};
}"""

#: W-50: the Today card's bar row — the two text controls must each stay on ONE line. `plant` puts the
#: pre-W-50 layout back (12 px gap, 10 px side padding, wrapping allowed, shrinkable), which is the defect.
DEBRIEF_BAR_JS = """(plant) => {
  const bar = document.querySelector('.debrief .debrief__bar');
  if (!bar) return null;
  const more = bar.querySelector('[data-debrief-more]'), all = bar.querySelector('[data-debrief-read-all]');
  const play = bar.querySelector('.debrief-audio__btn');
  if (plant === 'old') {
    bar.style.gap = '12px';
    for (const b of [more, all]) if (b) { b.style.whiteSpace = 'normal'; b.style.flex = '0 1 auto'; b.style.padding = '0 10px'; }
  }
  const was = more ? more.textContent : null;
  if (plant === 'twodigits' && more) more.textContent = '+ 12 more sections';
  if (plant === 'narrow') { bar.style.width = '200px'; }
  const lines = (e) => { const r = document.createRange(); r.selectNodeContents(e);
                          return new Set([...r.getClientRects()].map(x => Math.round(x.top))).size; };
  const box = (e) => { if (!e) return null; const b = e.getBoundingClientRect();
                        return {x: b.left, r: b.right, w: b.width, h: b.height, lines: lines(e), text: e.textContent}; };
  const out = {bar: box(bar), more: box(more), all: box(all), play: box(play),
               scrollW: bar.scrollWidth, clientW: bar.clientWidth,
               card: box(document.querySelector('.debrief')),
               needs: (() => { const h = [...document.querySelectorAll('.today h2, .today h3')].find(x => /needs you/i.test(x.textContent));
                               return h ? h.getBoundingClientRect().top : null; })()};
  if (plant === 'old' || plant === 'twodigits' || plant === 'narrow') {
    bar.style.gap = ''; bar.style.width = '';
    if (more && was !== null) more.textContent = was;
    for (const b of [more, all]) if (b) { b.style.whiteSpace = ''; b.style.flex = ''; b.style.padding = ''; }
  }
  return out;
}"""

#: Our own words on Today / the reading view: the VISIBLE text with what the debrief PAYLOAD owns left out
#: (its headings and prose, its missing-notes). Everything else a reader sees on Today is scanned, queue
#: rows and weather included. `plant` adds a plumbing sentence.
CHROME_TEXT_JS = """([root, plant]) => {
  const live = document.querySelector(root);
  if (!live) return null;
  let p = null;
  if (plant) { p = document.createElement('p'); p.textContent = plant; live.append(p); }
  const owned = '.debrief__text, .debrief__heading, .reading__section, [data-debrief-note="missing"], .debrief__sub';
  const out = [], w = document.createTreeWalker(live, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const e = n.parentElement;
    if (!e || e.closest(owned)) continue;
    // what a reader can SEE: a closed disclosure (the Queue rows' "why this row" drawer, which is the
    // rows' own deliberate internals, W-8/W-40) is not on the screen until it is opened
    if (!e.checkVisibility({visibilityProperty: true, contentVisibilityAuto: true})) continue;
    out.push(n.nodeValue);
  }
  if (p) p.remove();
  return out.join(' ').replace(/\\s+/g, ' ').trim();
}"""


def expected_debrief_title(item: dict, today_day: str) -> str:
    """The header the payload's own fields spell out — written independently of app.js."""
    label = ("Morning report" if item["kind"] == "morning"
             else "Evening catch-up" if item.get("slot") == "evening" else "Catch-up")
    d = datetime.strptime(item["debrief_date"], "%Y-%m-%d")
    if item.get("is_today") is True:
        day = d.strftime("%A")
    else:
        day = f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"
        if d.year != int(today_day[:4]):
            day += f", {d.year}"
    clock = None
    if item["kind"] == "catchup":
        w = (datetime.strptime(item["written_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
             .replace(tzinfo=timezone.utc).astimezone(CHICAGO_TZ))
        clock = f"{w.hour % 12 or 12}:{w.minute:02d} {'am' if w.hour < 12 else 'pm'}"
    when = ", ".join(x for x in (day, clock) if x)
    return f"{label} · {when}" if when else label


def old_date(item: dict) -> str:
    """'Mon, Nov 2' — the date an old debrief must show, from its own `debrief_date`."""
    d = datetime.strptime(item["debrief_date"], "%Y-%m-%d")
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"


def order_problem(order: list) -> str:
    return "" if order == TODAY_ORDER else f"Today's column is {order}, expected {TODAY_ORDER}"


#: W-49: what the Today card may cost, in CSS pixels at 390x844.
CARD_MAX_H = 360
FIRST_ROW_MAX_Y = 640
TODAY_ROWS_MAX = 4


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def index_card_problems(dom: dict, item: dict) -> list:
    """What is wrong with Today's debrief card as an INDEX (W-49), judged against the payload's own
    sections: at most 4 one-line rows with the payload's headings verbatim (emoji kept), "+ N more
    sections" exactly when there are more, and not one word of any section's text. Written without
    app.js. A walk over fewer than 3 payload sections is itself a problem (rule 10)."""
    secs = item["sections"]
    n = len(secs)
    out = []
    if n < 3:
        out.append(f"the guard walked only {n} payload sections")
    # W-50: a heading is shown as the Markdown it is ('**one**' is bold, not asterisks); everything else verbatim
    want = [plain_heading(s["heading"]) for s in secs[:TODAY_ROWS_MAX]]
    want_strong = [md_inline(s["heading"])["strong"] for s in secs[:TODAY_ROWS_MAX]]
    if len(dom["sections"]) > TODAY_ROWS_MAX:
        out.append(f"{len(dom['sections'])} section rows listed, at most {TODAY_ROWS_MAX}")
    if dom["headings"] != want:
        out.append(f"rows {dom['headings']} are not the first {len(want)} payload headings {want}")
    if dom.get("headingStrong") != want_strong:
        out.append(f"bold in the rows' headings is {dom.get('headingStrong')}, the payload's Markdown says {want_strong}")
    if dom["bodies"]:
        out.append(f"{dom['bodies']} section text element(s) rendered on Today")
    text = squash(dom["cardText"])
    for s in secs:
        # the body's own words (a stretch that cannot be in a heading); an empty body proves nothing
        body = payload_text_words(s["text"])
        if len(body) >= 30 and body[:30] in text:
            out.append(f"the text of section {s['heading']!r} is on Today")
    for i, r in enumerate(dom["sections"]):
        if r["h"] < 44:
            out.append(f"row {i} is {r['h']} px, under the 44 px target")
        if r["headingH"] > 26:
            out.append(f"row {i}'s heading wraps ({r['headingH']} px tall): not one line")
        if not r["truncates"]:
            out.append(f"row {i}'s heading does not truncate with an ellipsis")
    more = n - TODAY_ROWS_MAX
    want_more = f"+ {more} more {'section' if more == 1 else 'sections'}"
    if more > 0 and (dom["more"] is None or dom["more"]["text"] != want_more or dom["more"]["h"] < 44):
        out.append(f"expected a 44 px {want_more!r}, got {dom['more']}")
    if more <= 0 and dom["more"] is not None:
        out.append(f"'+ N more' shown with only {n} sections")
    return out


def card_height_problem(dom: dict) -> str:
    h = dom["cardH"]
    return "" if h is not None and h <= CARD_MAX_H else f"the card is {h} px tall, over {CARD_MAX_H}"


def first_row_problem(y) -> str:
    return "" if y is not None and y < FIRST_ROW_MAX_Y else f"the first waiting row starts at y = {y}, not above {FIRST_ROW_MAX_Y}"


def expected_arrived(item: dict) -> str:
    """'Arrived 2:54 pm · 5 sections', from the payload's own instant (Chicago), independent of app.js."""
    w = (datetime.strptime(item["written_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
         .replace(tzinfo=timezone.utc).astimezone(CHICAGO_TZ))
    n = len(item["sections"])
    return f"Arrived {w.hour % 12 or 12}:{w.minute:02d} {'am' if w.hour < 12 else 'pm'} · {n} {'section' if n == 1 else 'sections'}"


def focus_problems(m: dict, i: int) -> list:
    """After a row tap the reading view must be scrolled TO section `i`, expanded and readable. A
    section that cannot scroll to the top because the page ends first is allowed to sit at the end."""
    if m is None:
        return ["no reading view rendered"]
    if not m.get("found"):
        return [f"no section {i} in the reading view"]
    out = []
    if m["screenTitle"] != "Debrief" or m["tab"] != "today":
        out.append(f"not the reading view: {m['screenTitle']!r} / tab {m['tab']!r}")
    if m["expanded"] != "true" or m["open"] != "true" or not m["textVisible"]:
        out.append(f"section {i} is not expanded: {json.dumps(m)}")
    if m["scrollTop"] <= 0:
        out.append("the view is at the top, not scrolled to the section")
    elif not (-1 <= m["top"] <= 60 or (m["atEnd"] and 0 <= m["top"] < m["mainH"])):
        out.append(f"section {i} sits {m['top']:.0f} px from the top of the view, not at it")
    return out


# --- W-50: what a section's Markdown must look like once rendered ------------------------------
# A second, independent reading of the SAME payload text (rule 9): regex-based and written without
# app.js, so a defect in one parser is not hidden by the same defect in the other. It knows exactly
# the constructs the fixture uses (DEBRIEF_RICH in fixture_server.py) and states what each must become.
_MD_ESC = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~>|])")
_MD_CODE = re.compile(r"`([^`\n]+)`")
_MD_LINK = re.compile(r"!?\[([^\]\n]*)\]\(\s*[^)\s]*(?:\s+\"[^\"\n]*\")?\s*\)")
_MD_STRONG = (re.compile(r"\*\*(?=[^\s*])(.+?)(?<=[^\s*])\*\*"),
              re.compile(r"(?<!\w)__(?=[^\s_])(.+?)(?<=[^\s_])__(?!\w)"))
_MD_EM = (re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])"),
          re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)"))
_MD_ITEM = re.compile(r" *([-*•]|\d{1,3}[.)])\s+(\S.*)$")
_MD_HEAD = re.compile(r" {0,3}#{1,6}\s+(.*)$")


def md_inline(s: str) -> dict:
    """One line of Markdown as {plain, strong, em, code}: the text a reader sees and the spans that are
    emphasised. A marker with no partner stays in `plain` as typed."""
    stash: list = []

    def put(kind):
        def f(m):
            stash.append((kind, m.group(1)))
            return f"\x00{len(stash) - 1}\x00"
        return f

    def unstash(x: str) -> str:
        return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))][1], x)

    s = _MD_ESC.sub(put("esc"), s)
    s = _MD_CODE.sub(put("code"), s)
    s = _MD_LINK.sub(lambda m: m.group(1), s)
    found = {"strong": [], "em": []}
    for kind, pats in (("strong", _MD_STRONG), ("em", _MD_EM)):
        for pat in pats:
            def take(m, kind=kind):
                found[kind].append(m.group(1))
                return m.group(1)
            s = pat.sub(take, s)
    return {"plain": unstash(s), "strong": [unstash(x) for x in found["strong"]],
            "em": [unstash(x) for x in found["em"]], "code": [t for k, t in stash if k == "code"]}


# --- W-51: a catch-up's prose as sentences ------------------------------------------------------
# The reference reading, written apart from app.js (regexes over spans, not a scanner), and judged against
# the hand-written expectations of SENTENCE_CASES below -- not against app.js and not against itself.
_REF_STOP = re.compile(r"[.!?…]+[)\]\"'”’*_`]*(?=\s)")
_REF_ABBR = {"mr", "mrs", "ms", "dr", "st", "vs", "e.g", "i.e", "a.m", "p.m"}


def ref_sentences(block: str) -> list:
    """One block of plain prose as its sentences (W-51). A cut needs a stop followed by something that is not a
    lower-case letter, outside a Markdown span, and not after an abbreviation, an initial or 'No.' + digit."""
    protected = [m.span() for pat in (_MD_CODE, _MD_LINK, *_MD_STRONG, *_MD_EM) for m in pat.finditer(block)]
    cuts = []
    for m in _REF_STOP.finditer(block):
        rest = block[m.end():].lstrip()
        if not rest or rest[0].islower() or any(a < m.end() < b for a, b in protected):
            continue
        if re.match(r"[.!?…]+", m.group(0)).group(0) == ".":
            w = re.search(r"[A-Za-z](?:\.?[A-Za-z])*$", block[:m.start()])
            word = w.group(0) if w else ""
            if word.lower() in _REF_ABBR or (len(word) == 1 and word.isupper()):
                continue
            if word.lower() == "no" and rest[0].isdigit():
                continue
        cuts.append(m.end())
    return [x.strip() for x in (block[a:b] for a, b in zip([0] + cuts, cuts + [len(block)])) if x.strip()]


def md_ref(text: str, sentences: bool = False) -> dict:
    """A section's text as the reading view must show it, from the payload's own Markdown: the plain
    text, the strong/emphasis/code spans, the lists (tag and item count), one level of nesting, the
    paragraphs as lists of lines (a single newline is a line break), and the sub-headings.
    `sentences` (W-51, a catch-up): a blank-line block with no list or heading line and two or more
    sentences is a bullet list of them (`sentences` holds each one's plain text; it is also one `ul`)."""
    out = {"strong": [], "em": [], "code": [], "lists": [], "nestedLists": 0, "nestedItems": 0,
           "itemBreaks": 0, "lines": [], "subs": [], "sentences": []}
    pieces: list = []
    para: list = []
    state = {"list": None, "item": False, "sub": None, "gap": False, "prose": False}
    rows = text.replace("\t", "    ").split("\n")
    prose = [False] * len(rows)
    i = 0
    while sentences and i < len(rows):
        j = i
        while j < len(rows) and rows[j].strip():
            j += 1
        if j > i and not any(_MD_ITEM.match(r.rstrip()) or _MD_HEAD.match(r.rstrip()) for r in rows[i:j]):
            prose[i:j] = [True] * (j - i)
        i = j + 1

    def inl(s: str) -> str:
        r = md_inline(s)
        for k in ("strong", "em", "code"):
            out[k] += r[k]
        return r["plain"]

    def flush():
        if para:
            bits = ref_sentences("\n".join(para)) if state["prose"] else []
            if len(bits) >= 2:
                whole = inl("\n".join(para))                    # the block's own text: nothing may be lost
                out["lists"].append(["ul", len(bits)])
                out["sentences"].append([squash(md_inline(b)["plain"]) for b in bits])
                pieces.append(squash(whole))
            else:
                ls = [inl(x) for x in para]
                out["lines"].append(ls)
                pieces.append(" ".join(ls))
            para.clear()
            state["prose"] = False

    for n, raw in enumerate(rows):
        line = raw.rstrip()
        if not line.strip():
            flush()
            state["gap"] = True
            continue
        was_gap, state["gap"] = state["gap"], False
        indent = len(line) - len(line.lstrip(" "))
        m = _MD_ITEM.match(line)
        if m:
            flush()
            tag = "ol" if m.group(1)[0].isdigit() else "ul"
            pieces.append(inl(m.group(2)))
            if indent >= 2 and state["list"] is not None and state["item"]:
                if state["sub"] != tag:
                    out["nestedLists"] += 1
                    state["sub"] = tag
                out["nestedItems"] += 1
                continue
            if state["list"] is None or out["lists"][state["list"]][0] != tag:
                out["lists"].append([tag, 0])
                state["list"] = len(out["lists"]) - 1
            out["lists"][state["list"]][1] += 1
            state["item"], state["sub"] = True, None
            continue
        h = _MD_HEAD.match(line)
        if h:
            flush()
            state["list"], state["item"] = None, False
            out["subs"].append(inl(h.group(1).strip()))
            pieces.append(out["subs"][-1])
            continue
        if indent >= 2 and state["item"] and not para and not was_gap:
            out["itemBreaks"] += 1
            pieces.append(inl(line.strip()))
            continue
        if not para:
            state["list"], state["item"] = None, False
            state["prose"] = prose[n]
        para.append(line.strip())
    flush()
    out["text"] = squash(" ".join(pieces))
    return out


def plain_heading(h: str) -> str:
    """A heading as a reader sees it: its Markdown spans rendered (a `**` pair is bold, not asterisks)."""
    return md_inline(str(h))["plain"]


def payload_text_words(text: str) -> str:
    """A section's text as the reader should see it: markers drawn as formatting, list numbers and
    bullets dropped (they are drawn, not typed)."""
    return md_ref(text)["text"]


def read_problems(m: dict, sections: list, *, min_sections: int = 3) -> list:
    """What is wrong with a reading view, judged against the payload's own sections. A walk that saw
    fewer than `min_sections` is itself a problem (rule 10)."""
    out = []
    if m is None:
        return ["no reading view rendered"]
    if len(sections) < min_sections:
        out.append(f"the guard walked only {len(sections)} payload sections")
    if m["scrollers"]:
        out.append(f"a scroll-in-a-scroll: {m['scrollers']}")
    if m["plateH"] < m["plateScrollH"] - 1:
        out.append(f"the plate clips its content ({m['plateH']:.0f} < {m['plateScrollH']})")
    if [s["heading"] for s in m["sections"]] != [plain_heading(s["heading"]) for s in sections]:
        out.append("headings differ from the payload's")
    for got, want in zip(m["sections"], sections):
        if not got["visible"]:
            out.append(f"section {want['heading']!r} is not visible")
        elif got["text"] != payload_text_words(want["text"]):
            out.append(f"section {want['heading']!r} is not the payload's whole text")
    if not m["mainScrolls"]:
        out.append("the page itself does not scroll, so the view is not taller than the screen")
    return out


#: The fields of a section's shape that the rendered DOM must agree with `md_ref` on, with what each one means.
FORMAT_FIELDS = (("text", "the words"), ("strong", "bold spans (<strong>)"), ("em", "italic spans (<em>)"),
                 ("code", "code spans"), ("lists", "lists and their item counts"),
                 ("nestedLists", "nested lists"), ("nestedItems", "nested items"),
                 ("itemBreaks", "line breaks inside a list item"), ("lines", "the lines of each paragraph"),
                 ("subs", "sub-headings"), ("sentences", "a catch-up paragraph's sentences (one bullet each)"))


def format_problems(m, sections: list, *, min_sections: int = 3, sentences: bool = False) -> list:
    """What is wrong with the FORMATTING of a reading view (W-50), judged against `md_ref` of the payload's own
    text. Rule 10: it also fails when the payload does not exercise a construct at all, so a guard that walked
    nothing cannot go green. `sentences` is W-51: the debrief is a catch-up, whose prose is bullets."""
    if m is None:
        return ["no reading view rendered"]
    out = []
    if len(sections) < min_sections or len(m["sections"]) != len(sections):
        out.append(f"the guard walked {len(m['sections'])} rendered sections against {len(sections)} payload sections")
    refs = [md_ref(s["text"], sentences) for s in sections]
    if sentences:
        nlists = sum(len(r["sentences"]) for r in refs)
        mixed = sum(1 for r in refs if r["sentences"] and any(len(ln) == 1 for ln in r["lines"]))
        if nlists < 2 or mixed < 1:
            out.append(f"the catch-up payload has {nlists} sentence lists and {mixed} sections that also keep a "
                       "one-sentence paragraph: it must have two or more lists and a paragraph that stays a paragraph")
    elif any(len(x["shape"]["sentences"]) for x in m["sections"]):
        out.append("a debrief that is not a catch-up got sentence bullets")
    heads = [md_inline(s["heading"]) for s in sections]
    for k, ref, hd, got, sec in zip(range(len(sections)), refs, heads, m["sections"], sections):
        g = got["shape"]
        for key, what in FORMAT_FIELDS:
            want = ref[key]
            have = g[key]
            if key == "lists":
                have = [list(x) for x in have]
            if have != want:
                out.append(f"section {k} {sec['heading']!r}: {what} are {have!r}, the payload's Markdown says {want!r}")
        if g["nestedBad"]:
            out.append(f"section {k}: {g['nestedBad']} nested list(s) are not inside a list item of a top-level list")
        if g["alien"]:
            out.append(f"section {k}: elements the payload's text made that are not formatting: {g['alien']}")
        if g["attrs"]:
            out.append(f"section {k}: attributes (a link, a handler) made from the payload's text on {g['attrs']}")
        if g["stars"]:
            out.append(f"section {k}: a matched ** pair is still on the screen as asterisks: {g['stars']}")
        if got["heading"]["text"] != hd["plain"] or got["heading"]["strong"] != hd["strong"]:
            out.append(f"section {k} heading {got['heading']['text']!r} / bold {got['heading']['strong']!r} "
                       f"is not {hd['plain']!r} / {hd['strong']!r}")
        if got["heading"]["stars"]:
            out.append(f"section {k}: a matched ** pair is still in the heading: {got['heading']['stars']}")
    if m["xss"]:
        out.append("window.__XSS was set: the payload's text ran")
    if m["liveInjected"]:
        out.append(f"{m['liveInjected']} <img>/<script>/<svg>/<iframe> in the page's section text")
    # what was walked (rule 10): the fixture must exercise every construct, or the guard proves nothing
    allref = {k: sum((r[k] if isinstance(r[k], list) else [r[k]] for r in refs), []) for k in
              ("strong", "em", "code", "lists", "subs", "lines", "nestedLists", "nestedItems", "itemBreaks")}
    if not allref["strong"] or not allref["em"] or not allref["code"] or not allref["subs"]:
        counts = {k: len(v) for k, v in allref.items()}
        out.append(f"the payload has no bold/italic/code/sub-heading to check: {counts}")
    if not any(t == "ol" and n >= 3 for t, n in allref["lists"]) or not any(t == "ul" for t, n in allref["lists"]):
        out.append(f"the payload has no ordered list of 3+ items and bullet list: {allref['lists']}")
    if sum(allref["nestedLists"]) < 1 or sum(allref["nestedItems"]) < 2:
        out.append("the payload has no nested list")
    if not any(len(p) >= 3 for p in allref["lines"]):
        out.append("the payload has no multi-line paragraph (verse)")
    if sum(allref["itemBreaks"]) < 1:
        out.append("the payload has no wrapped list item")
    if not any(PROBES["img"] in s for r in refs for s in r["strong"] + [r["text"]]):
        out.append("the payload has no HTML-injection string in its Markdown")
    elif not any(PROBES["img"] in got["shape"]["text"] for got in m["sections"]):
        out.append("the injection string is not on the screen as visible text")
    return out


def bar_problems(m, *, want_more: bool, want_play: bool) -> list:
    """The Today card's bar row (W-50): "+ N more sections" and "Read it all" are each ONE line, a 44 px
    target, inside the row; the 44 px play button is not shrunk; the row is one control tall."""
    if m is None:
        return ["no bar row on the card"]
    out = []
    parts = [("more", m["more"]), ("all", m["all"])]
    if want_more != (m["more"] is not None):
        out.append(f"'+ N more' present={m['more'] is not None}, expected {want_more}")
    if m["all"] is None:
        out.append("no 'Read it all'")
    if want_play != (m["play"] is not None):
        out.append(f"play button present={m['play'] is not None}, expected {want_play}")
    walked = 0
    for name, b in parts:
        if b is None:
            continue
        walked += 1
        if b["lines"] != 1:
            out.append(f"{name} {b['text']!r} is on {b['lines']} lines")
        if b["h"] < 44 or b["w"] < 44:
            out.append(f"{name} is {b['w']:.0f}x{b['h']:.0f}, under the 44 px target")
        if b["r"] > m["bar"]["r"] + 0.5:
            out.append(f"{name} runs past the row ({b['r']:.0f} > {m['bar']['r']:.0f})")
    if walked < 1:
        out.append("the guard measured no text control")
    if m["play"] is not None and (round(m["play"]["w"]) != 44 or round(m["play"]["h"]) != 44):
        out.append(f"the play button is {m['play']['w']:.0f}x{m['play']['h']:.0f}, not 44x44")
    if m["bar"]["h"] > 44.5:
        out.append(f"the row is {m['bar']['h']:.0f} px tall, more than one 44 px control")
    if m["scrollW"] > m["clientW"] + 1:
        out.append(f"the row overflows ({m['scrollW']} > {m['clientW']})")
    return out


def earlier_text_ok(text: str, e: dict) -> bool:
    """The link says what the payload's `earlier_today` entry is: 'Earlier today: Morning report'."""
    label = ("Morning report" if e["kind"] == "morning"
             else "Evening catch-up" if e.get("slot") == "evening" else "Catch-up")
    return text == f"Earlier today: {label}"


def absent_problem(text: str) -> str:
    """When nothing was ever imported the card must say so as UNKNOWN, never as a quiet day."""
    low = (text or "").lower()
    return "" if "no debrief yet" in low and "unknown" in low else f"not an honest absence: {text[:80]!r}"


def plumbing_hits(text: str) -> list:
    return PLUMBING_RE.findall(text or "")


def dressed_as_today(title: str) -> bool:
    """True for a header that reads as today's: a bare long weekday, no date."""
    return re.search(r"· (Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day(,|$)", title or "") is not None


# --- W-48: the play control -------------------------------------------------------------------
#: The play controls inside one surface (`.debrief` = the Today card, `.debrief-read` = the reading view),
#: measured in the page. Written without app.js: it reads the DOM a reader gets and the one <audio> element
#: the app keeps for the harness (`window.__lifeos_audio`).
AUDIO_DOM_JS = """(rootSel) => {
  const root = document.querySelector(rootSel);
  const ctl = root ? [...root.querySelectorAll('[data-debrief-audio]')] : [];
  const box = (e) => { const b = e.getBoundingClientRect(); return {w: b.width, h: b.height}; };
  const a = window.__lifeos_audio || null;
  return {
    found: !!root, n: ctl.length,
    variants: ctl.map(c => c.dataset.debriefAudio), states: ctl.map(c => c.dataset.state),
    btn: ctl.map(c => box(c.querySelector('button'))),
    seek: ctl.map(c => { const s = c.querySelector('input[type=range]'); return s ? {...box(s), disabled: s.disabled, value: s.value} : null; }),
    ring: ctl.map(c => !!c.querySelector('svg.debrief-audio__ring')),
    labels: ctl.map(c => c.querySelector('button').getAttribute('aria-label')),
    pressed: ctl.map(c => c.querySelector('button').getAttribute('aria-pressed')),
    time: ctl.map(c => (c.querySelector('[data-debrief-audio-time]') || {}).textContent || null),
    progress: ctl.map(c => c.querySelector('button').dataset.progress || null),
    position: ctl.map(c => getComputedStyle(c).position),
    mediaInDom: document.querySelectorAll('audio, video').length,
    media: a ? {t: a.currentTime, paused: a.paused, src: a.src, dur: a.duration} : null,
  };
}"""

AUDIO_MIN_PX = 44


def audio_control_problems(dom: dict, item, variant: str) -> list:
    """What is wrong with the play control(s) on one surface, judged against the payload's own `has_audio`.
    Present exactly when the payload says audio exists; at least 44 px (the seek bar too, on the reading
    view); a labelled button; a progress rim (card) or a seek bar with a time (reading view); never a media
    element in the DOM; never fixed or sticky. A walk over no item is itself a problem (rule 10)."""
    if item is None or not dom.get("found"):
        return ["the guard walked no debrief (nothing to judge the control against)"]
    want = item.get("has_audio") is True
    out = []
    if dom["n"] != (1 if want else 0):
        out.append(f"{dom['n']} play control(s) where has_audio is {item.get('has_audio')!r} (expected {1 if want else 0})")
        return out
    if dom["mediaInDom"]:
        out.append(f"{dom['mediaInDom']} <audio>/<video> element(s) in the DOM")
    if not want:
        return out
    b = dom["btn"][0]
    if b["w"] < AUDIO_MIN_PX or b["h"] < AUDIO_MIN_PX:
        out.append(f"the play button is {b['w']:.0f}x{b['h']:.0f} px, under {AUDIO_MIN_PX}")
    if dom["variants"][0] != variant:
        out.append(f"variant {dom['variants'][0]!r}, expected {variant!r}")
    if not re.fullmatch(r"(Play|Pause) the .+|Play the .+ again", dom["labels"][0] or ""):
        out.append(f"the button's name is {dom['labels'][0]!r}")
    if dom["position"][0] in ("fixed", "sticky"):
        out.append(f"the control is position: {dom['position'][0]}")
    if variant == "card":
        if not dom["ring"][0] or dom["seek"][0] is not None or dom["progress"][0] is None:
            out.append("the card's control has no progress rim (or has a bar it has no room for)")
    else:
        s = dom["seek"][0]
        if s is None:
            out.append("the reading view's control has no seek bar")
        elif s["h"] < AUDIO_MIN_PX:
            out.append(f"the seek bar is {s['h']:.0f} px tall, under {AUDIO_MIN_PX}")
        if not re.fullmatch(r"\d+:\d\d( / \d+:\d\d)?", dom["time"][0] or ""):
            out.append(f"the time reads {dom['time'][0]!r}")
    return out


def playback_problems(t1, t2, gap_s: float, item, media) -> list:
    """`audio.currentTime` must advance while it plays: at least half the wall time between two reads, and
    from the debrief's OWN route (`/debrief/audio?date=&kind=&slot=` from the item's fields)."""
    out = []
    if t1 is None or t2 is None or media is None:
        return ["no audio element was ever made by pressing play"]
    if t2 - t1 < gap_s * 0.5:
        out.append(f"currentTime went {t1:.2f} -> {t2:.2f} over {gap_s:.1f} s: it is not playing")
    if media["paused"]:
        out.append("the element reports paused while the control says playing")
    want = f"/debrief/audio?date={item['debrief_date']}&kind={item['kind']}&slot={item['slot']}"
    if want not in media["src"]:
        out.append(f"it plays {media['src']!r}, not the debrief's own {want!r}")
    return out


#: Is anything over the waiting list while the control is on screen (W-44's concern, for the control)?
#: The first waiting row, and its dismiss button, must be what `elementFromPoint` finds at their centres,
#: and the row must not have moved (W-49's y limit). `plant` makes the control fixed over the list.
AUDIO_COVER_JS = """(plant) => {
  const row = document.querySelector('.today__list .card--queue');
  const ctl = document.querySelector('.debrief [data-debrief-audio]');
  if (!row) return {row: false};
  if (plant && ctl) {
    ctl.style.cssText = 'position:fixed;left:0;right:0;z-index:60;height:300px;background:rgba(255,0,0,.4);top:'
      + (row.getBoundingClientRect().top - 40) + 'px';
  }
  const at = (e) => { const r = e.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !!hit && (e === hit || e.contains(hit)); };
  const dismiss = row.querySelector('button.btn--dismiss');
  const out = {row: true, top: row.getBoundingClientRect().top, rowHit: at(row), dismissHit: dismiss ? at(dismiss) : null,
               fixedControls: [...document.querySelectorAll('[data-debrief-audio]')].filter(
                 c => ['fixed', 'sticky'].includes(getComputedStyle(c).position)).length};
  if (plant && ctl) ctl.style.cssText = '';
  return out;
}"""


def audio_cover_problems(m: dict) -> list:
    if not m.get("row"):
        return ["the guard walked no waiting row"]
    out = []
    if not m["rowHit"]:
        out.append("the first waiting row's centre is covered by something else")
    if m["dismissHit"] is not True:
        out.append("the first waiting row's dismiss button is covered (or missing)")
    if m["fixedControls"]:
        out.append(f"{m['fixedControls']} play control(s) are fixed or sticky")
    if m["top"] >= FIRST_ROW_MAX_Y:
        out.append(f"the first waiting row is at y = {m['top']:.0f}, not above {FIRST_ROW_MAX_Y}")
    return out


#: Does sw.js touch a spoken debrief? Run inside the page: sw.js's source is evaluated against a fake
#: `self`/`caches`/`fetch`, its `fetch` listener is handed requests, and we record which ones it
#: `respondWith`s (the only way a worker can serve or cache one). Shell assets are the control: they
#: must be answered, or the harness could not see an answer at all.
SW_AUDIO_JS = """([src, requests]) => {
  const listeners = {};
  const fakeSelf = {location: new URL('https://lifeos.example.test/app/sw.js'),
                    addEventListener: (t, fn) => { listeners[t] = fn; }, skipWaiting() {}, clients: {claim() {}}};
  const fakeCaches = {open: async () => ({addAll: async () => {}, put: async () => {}, match: async () => undefined}),
                      keys: async () => [], delete: async () => true};
  new Function('self', 'caches', 'fetch', src)(fakeSelf, fakeCaches, async () => new Response('x'));
  return requests.map(([url, headers]) => {
    let responded = false;
    listeners.fetch({request: {method: 'GET', url, mode: 'cors', headers: new Headers(headers || {})},
                     respondWith: () => { responded = true; }});
    return [url, responded];
  });
}"""
SW_AUDIO_REQUESTS = [
    ["https://lifeos.example.test/debrief/audio?date=2026-11-03&kind=catchup&slot=afternoon", {}],
    ["https://lifeos.example.test/debrief/audio?date=2026-11-03&kind=morning&slot=morning", {"Range": "bytes=0-"}],
    ["https://lifeos.example.test/api/debrief/audio?date=2026-11-03&kind=catchup&slot=afternoon", {}],
    ["https://api.example.test/debrief/audio?date=2026-11-03&kind=catchup&slot=evening", {}],
]
SW_SHELL_REQUEST = ["https://lifeos.example.test/app/app.js", {}]


def sw_audio_problems(result: list) -> list:
    """[(url, responded)] from SW_AUDIO_JS: every audio request must be left alone, the shell control
    answered. Both halves are required: without the control a worker that never answers anything passes."""
    out = []
    by = {u: r for u, r in result}
    if SW_SHELL_REQUEST[0] not in by:
        return ["the harness did not ask about the shell control"]
    if by[SW_SHELL_REQUEST[0]] is not True:
        out.append("the shell control was not answered: the harness cannot see a worker answer at all")
    audio = [(u, r) for u, r in result if "/debrief/audio" in u]
    if len(audio) != len(SW_AUDIO_REQUESTS):
        out.append(f"walked {len(audio)} audio requests, expected {len(SW_AUDIO_REQUESTS)}")
    out += [f"sw.js answers {u}" for u, r in audio if r]
    return out


def rewrite_latest(page, fn):
    """Serve `/debrief/latest` rewritten by `fn(body) -> body`, to make a payload the fixture has no
    profile for. Returns the handler so the caller can unroute it."""
    def handler(route):
        body = route.fetch().json()
        route.fulfill(status=200, content_type="application/json; charset=utf-8", body=json.dumps(fn(body)))
    page.route(re.compile(r".*/debrief/latest"), handler)
    return handler


def drop_rewrite(page, handler) -> None:
    page.unroute(re.compile(r".*/debrief/latest"), handler)


def assert_debrief_card(page, profile: str, goto, *, want: str) -> dict:
    """The parts of W-46 every state owes: the card is under the greeting, in order; its header is the
    payload's own words; its sections are the payload's headings verbatim, first open and the rest shut.
    `want` is the state: `both` (catch-up after the morning report), `morning_only` or `missing`."""
    label = f"W-46 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.wait_for_timeout(250)
    dom = page.evaluate(DEBRIEF_DOM_JS)
    served = dom["served"] or {}
    item = (served.get("results") or [None])[0]
    check(f"{label}: the page was served a debrief to check (not an empty walk)",
          item is not None and len(item.get("sections") or []) >= 3,
          json.dumps(served)[:200])
    if item is None:
        return dom

    check(f"{label}: Today's column is greeting, debrief, waiting list, counts, deck - in that order",
          not order_problem(dom["order"]), order_problem(dom["order"]))
    want_title = expected_debrief_title(item, served["today"])
    check(f"{label}: the header is spelled out by the payload's own fields ({want_title!r})",
          dom["title"] == want_title, f"{dom['title']!r} vs {want_title!r}")
    n = len(item["sections"])
    probs = index_card_problems(dom, item)
    check(f"W-49 {profile}: the card is an index: {min(n, TODAY_ROWS_MAX)} one-line section rows in the payload's own "
          f"headings (walked {n} sections)" + (f", then '+ {n - TODAY_ROWS_MAX} more {'section' if n - TODAY_ROWS_MAX == 1 else 'sections'}'"
                                                      if n > TODAY_ROWS_MAX else "")
          + ", and no section text", not probs, "; ".join(probs))
    check(f"W-49 {profile}: the card is at most {CARD_MAX_H} px tall at 390x844 ({dom['cardH']} px)",
          not card_height_problem(dom), card_height_problem(dom))
    if want == "missing":
        check(f"W-49 {profile}: not today's, so no 'Arrived' line claims it (the payload's notes say what is old)",
              dom["arrived"] is None, str(dom["arrived"]))
    else:
        check(f"W-49 {profile}: one line says when it arrived, from written_at_utc ({expected_arrived(item)!r})",
              dom["arrived"] == expected_arrived(item), str(dom["arrived"]))
    check(f"{label}: 'Read it all' is a 44 px target",
          dom["readAll"] is not None and dom["readAll"]["h"] >= 44 and dom["readAll"]["w"] >= 44,
          str(dom["readAll"]))
    check(f"{label}: the card says whether it is today's ({'true' if want != 'missing' else 'false'})",
          dom["isToday"] == ("false" if want == "missing" else "true"), str(dom["isToday"]))

    chrome = page.evaluate(CHROME_TEXT_JS, [".today", None])
    check(f"{label}: no plumbing words in Today's own text (read model / Hermes / vault / import)",
          chrome is not None and len(chrome) > 20 and not plumbing_hits(chrome),
          f"{plumbing_hits(chrome)} in {(chrome or '')[:120]!r}")
    return dom


def assert_debrief_home(page, profile: str, goto) -> None:
    """The `live` profile is "catch-up after the morning report, both today": the order, a section
    opening, the full-height reading view, and the 'earlier today' link, each planted."""
    label = f"W-46 {profile}"
    dom = assert_debrief_card(page, profile, goto, want="both")
    served = dom["served"] or {}
    if not served.get("results"):
        return
    item = served["results"][0]
    check(f"{label}: this is the catch-up, and the morning report is listed as earlier today",
          item["kind"] == "catchup" and item["is_today"] is True
          and [e["kind"] for e in served["earlier_today"]] == ["morning"], json.dumps(served)[:200])
    check(f"{label}: the header has the spec's shape ('Catch-up · <weekday>, <h:mm am|pm>')",
          re.fullmatch(r"Catch-up · [A-Z][a-z]+day, \d{1,2}:\d{2} (am|pm)", dom["title"] or "") is not None,
          str(dom["title"]))

    # --- 1. the order ------------------------------------------------------
    check("PLANT: the list ahead of the debrief fails the order predicate",
          order_problem(["today__greeting", "today__list", "debrief", "today__counts", "deck"]) != "")
    check("PLANT: a missing debrief card fails the order predicate",
          order_problem(["today__greeting", "today__list", "today__counts", "deck"]) != "")
    check("PLANT: the deck ahead of the counts fails the order predicate",
          order_problem(["today__greeting", "debrief", "today__list", "deck", "today__counts"]) != "")
    moved = page.evaluate("""() => { const t = document.querySelector('.today');
      const d = t.querySelector('.debrief'), l = t.querySelector('.today__list'); t.insertBefore(l, d);
      const o = [...t.children].map(e => e.className.split(' ')[0]); t.insertBefore(d, l); return o; }""")
    check("PLANT: moving the list above the debrief in the live DOM is caught by the page measurement",
          order_problem(moved) != "", str(moved))

    # --- 2. the card is an index (W-49): its plants --------------------------------
    # Each defect is made in the live DOM on purpose, measured by the same page measurement, and must
    # be named by the predicate. The nodes are removed again, so the run goes on from a clean Today.
    def card():
        return page.evaluate(DEBRIEF_DOM_JS)

    base = card()
    check("PLANT precondition: the unplanted card passes all three index predicates (so a plant means something)",
          not index_card_problems(base, item) and not card_height_problem(base)
          and not first_row_problem(base["firstRowTop"]), json.dumps(index_card_problems(base, item)))
    assert_bar_one_line(page, label, want_more=True, want_play=False)
    # W-50: a heading is rendered Markdown on the card too: the bold one has a <strong> and no asterisks
    check("W-50 live: the card's second row is the payload's '**one**' heading drawn bold, with no asterisks",
          base["headings"][1] == "The one that needs you tonight" and base["headingStrong"][1] == ["one"],
          json.dumps([base["headings"][1], base["headingStrong"][1]]))
    check("PLANT: a row heading that still shows its ** asterisks is caught by the card predicate",
          any("payload headings" in p for p in index_card_problems(
              {**base, "headings": ["The **one** that needs you tonight" if i == 1 else h for i, h in enumerate(base["headings"])]}, item)))
    check("PLANT: a row heading whose bold is not a <strong> is caught by the card predicate",
          any("bold in the rows" in p for p in index_card_problems({**base, "headingStrong": [[] for _ in base["headingStrong"]]}, item)))
    page.evaluate("""(txt) => { const li = document.querySelector('.debrief__section');
      const d = document.createElement('div'); d.className = 'debrief__text'; d.dataset.plant = '1';
      d.textContent = txt; li.append(d); }""", item["sections"][0]["text"])
    opened = card()
    page.evaluate("() => document.querySelectorAll('[data-plant]').forEach(e => e.remove())")
    check("PLANT: the first section rendered open on Today (its text in the card) is caught",
          any("section text element" in p or "is on Today" in p for p in index_card_problems(opened, item)),
          "; ".join(index_card_problems(opened, item)))
    page.evaluate("""() => { const ul = document.querySelector('.debrief__sections');
      const c = ul.lastElementChild.cloneNode(true); c.dataset.plant = '1'; ul.append(c); }""")
    fifth = card()
    page.evaluate("() => document.querySelectorAll('[data-plant]').forEach(e => e.remove())")
    check("PLANT: a fifth section row on Today is caught",
          any("at most" in p for p in index_card_problems(fifth, item)), "; ".join(index_card_problems(fifth, item)))
    page.evaluate("() => { document.querySelector('.debrief').style.paddingBottom = '90px'; }")
    tall = card()
    page.evaluate("() => { document.querySelector('.debrief').style.paddingBottom = ''; }")
    check("PLANT: a card taller than 360 px is caught", card_height_problem(tall) != "", card_height_problem(tall))
    page.evaluate("() => { document.querySelector('.debrief__heading').style.whiteSpace = 'normal';"
                  " document.querySelector('.debrief__heading').textContent += ' ' + 'wrapped words '.repeat(12); }")
    wrapped = card()
    check("PLANT: a section title that wraps to two lines (no ellipsis) is caught",
          any("not one line" in p or "ellipsis" in p for p in index_card_problems(wrapped, item)),
          "; ".join(index_card_problems(wrapped, item)))
    check("PLANT: a first waiting row at y = 700 fails the first-screen predicate",
          first_row_problem(700) != "" and first_row_problem(None) != "" and first_row_problem(639) == "")

    # a long heading really truncates: served rewritten in flight, the row stays one line, nothing overflows
    long_heading = "\U0001F4D6 " + "A very long heading that cannot fit on one line of a phone " * 3
    h = rewrite_latest(page, lambda b: {**b, "results": [{**b["results"][0], "sections": [
        {**b["results"][0]["sections"][0], "heading": long_heading}, *b["results"][0]["sections"][1:]]}]})
    goto("today")
    seen(page, ".debrief__row")
    page.wait_for_timeout(250)
    lg = card()
    docw = page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
    check("W-49: a 170-character heading with an emoji truncates to one 44 px row, and the page does not widen",
          lg["headings"][0] == long_heading and lg["sections"][0]["clipped"] and lg["sections"][0]["h"] == 44
          and lg["sections"][0]["headingH"] <= 26 and docw and not card_height_problem(lg),
          json.dumps({**lg["sections"][0], "docw": docw}))
    drop_rewrite(page, h)
    goto("today")
    seen(page, ".debrief__row")

    # --- 3. a row opens the reading view AT its section -----------------------------
    page.wait_for_timeout(250)
    page.locator(".debrief__row").nth(2).click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(500)      # the view's own refetch repaints it; the scroll must survive that
    tapped = page.evaluate(DEBRIEF_FOCUS_JS, 2)
    check(f"W-49 {profile}: tapping the third row opens the reading view scrolled to that section, expanded "
          f"(scrollTop {tapped['scrollTop'] if tapped else None}, top {tapped['top'] if tapped else None})",
          not focus_problems(tapped, 2), "; ".join(focus_problems(tapped, 2)))
    page.evaluate("() => { document.querySelector('#app-main').scrollTop = 0; }")
    check("PLANT: a row-tap that opens the reading view at the top instead of the section is caught",
          any("at the top" in p for p in focus_problems(page.evaluate(DEBRIEF_FOCUS_JS, 2), 2)),
          "; ".join(focus_problems(page.evaluate(DEBRIEF_FOCUS_JS, 2), 2)))
    page.locator('.debrief-read__section[data-debrief-section="2"] button').click()
    page.wait_for_timeout(120)
    page.evaluate("() => { const m = document.querySelector('#app-main'); m.scrollTop = m.scrollTop + 1; }")
    shut = page.evaluate(DEBRIEF_FOCUS_JS, 2)
    check("PLANT: a tapped section that is not expanded is caught",
          any("not expanded" in p for p in focus_problems(shut, 2)), "; ".join(focus_problems(shut, 2)))
    page.locator('.debrief-read__section[data-debrief-section="2"] button').click()
    check("PLANT: a reading view that does not exist (the row did nothing) is caught",
          focus_problems(None, 2) != [] and focus_problems({"found": False}, 2) != [])

    # --- 3b. the opened state lives in the reading view, and survives its repaint ----
    page.locator('.debrief-read__section[data-debrief-section="1"] button').click()
    page.wait_for_timeout(120)
    page.evaluate("() => { window.__readNode = document.querySelector('.debrief-read'); }")
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(500)
    kept = page.evaluate("""() => ({
      repainted: window.__readNode !== document.querySelector('.debrief-read'),
      open: [...document.querySelectorAll('.debrief-read__section')].map(x => x.dataset.open),
      expanded: [...document.querySelectorAll('.debrief-read__section button')].map(b => b.getAttribute('aria-expanded'))})""")
    check(f"W-49 {profile}: a section the reader shut in the reading view stays shut across its repaint "
          f"(the view really was redrawn; {kept['open']})",
          kept["repainted"] and kept["open"] == ["true", "false", "true", "true", "true"]
          and kept["expanded"] == kept["open"], json.dumps(kept))

    # --- 3c. "+ N more sections" opens at the first section the card did not list ------
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__row")
    page.locator("[data-debrief-more]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(500)
    more = page.evaluate(DEBRIEF_FOCUS_JS, TODAY_ROWS_MAX)
    check(f"W-49 {profile}: '+ 1 more section' opens the reading view at the fifth section, and every section is open again",
          not focus_problems(more, TODAY_ROWS_MAX) and more["allOpen"], "; ".join(focus_problems(more, TODAY_ROWS_MAX)))
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__row")

    # --- 4. the reading view ----------------------------------------------------
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(250)
    top = page.evaluate(DEBRIEF_FOCUS_JS, 0)
    check(f"W-49 {profile}: 'Read it all' opens the reading view at the top (scrollTop {top['scrollTop'] if top else None})",
          top is not None and top["scrollTop"] == 0 and top["allOpen"], json.dumps(top))
    sections = item["sections"]
    m = page.evaluate(DEBRIEF_READ_JS, None)
    probs = read_problems(m, sections)
    check(f"{label}: 'Read it all' opens the whole debrief, every section open, in the page's one scroll "
          f"(walked {len(sections)} sections)", not probs, "; ".join(probs))
    check(f"{label}: the reading view carries the same header, and Today stays the selected tab",
          m is not None and m["title"] == expected_debrief_title(item, served["today"]) and m["tab"] == "today"
          and m["screenTitle"] == "Debrief", json.dumps(m)[:200] if m else "none")
    check(f"{label}: the reading view is taller than the screen (so 'no inner scroll' means something)",
          m is not None and m["plateH"] > m["vh"] * 0.8, f"{m['plateH'] if m else None} vs {m['vh'] if m else None}")
    capped = page.evaluate(DEBRIEF_READ_JS, "cap")
    check("PLANT: a 200 px cap with its own scrollbar on the plate is caught as a scroll-in-a-scroll",
          bool(read_problems(capped, sections)) and bool(capped["scrollers"]), json.dumps(capped)[:200])
    hidden = page.evaluate(DEBRIEF_READ_JS, "hide")
    check("PLANT: a section whose text is hidden is caught as not the payload's whole text",
          any("not visible" in p for p in read_problems(hidden, sections)), json.dumps(hidden)[:120])
    check("PLANT: a reading view that saw fewer than 3 sections is itself a failure",
          any("walked only" in p for p in read_problems(m, sections[:1])))
    assert_debrief_format(page, label, sections, sentences=item["kind"] == "catchup")
    chrome = page.evaluate(CHROME_TEXT_JS, [".debrief-read", None])
    check(f"{label}: no plumbing words in the reading view's own text",
          chrome is not None and not plumbing_hits(chrome), f"{plumbing_hits(chrome)}")
    check("PLANT: a plumbing sentence planted into the reading view is caught",
          bool(plumbing_hits(page.evaluate(CHROME_TEXT_JS, [".debrief-read", "Imported from the vault by Hermes: read model rebuilt"]))))
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief")
    check(f"{label}: Back returns to Today with the debrief card",
          page.locator(".debrief").count() == 1 and page.locator(".today").count() == 1
          and page.evaluate("() => document.querySelector('.tab[aria-selected=\"true\"]').dataset.tab") == "today")

    # --- 4. earlier today -------------------------------------------------------
    goto("today")
    seen(page, ".debrief__earlier")
    earlier_item = served["earlier_today"][0]
    dom = page.evaluate(DEBRIEF_DOM_JS)
    check(f"{label}: the link reads 'Earlier today: Morning report', from earlier_today[0], and is a 44 px target",
          len(dom["earlier"]) == 1 and earlier_text_ok(dom["earlier"][0]["text"], earlier_item)
          and dom["earlier"][0]["text"] == "Earlier today: Morning report" and dom["earlier"][0]["h"] >= 44,
          str(dom["earlier"]))
    api = f"http://127.0.0.1:{page.url.split(':')[2].split('/')[0]}"
    expected = page.evaluate("""async ([api, today, kind]) => (await (await fetch(
        api + '/debrief?date=' + today + '&kind=' + kind)).json()).results[0]""",
                             [api, served["today"], earlier_item["kind"]])
    with page.expect_request(lambda r: "/debrief?" in r.url) as req:
        page.locator(".debrief__earlier").click()
    q = dict(x.split("=") for x in req.value.url.split("?", 1)[1].split("&"))
    check(f"{label}: the link asks GET /debrief?date=&kind= for today's date and that kind",
          q.get("date") == served["today"] and q.get("kind") == earlier_item["kind"], req.value.url)
    seen(page, f'[data-debrief-reading="{expected["id"]}"]')
    page.wait_for_timeout(250)
    m2 = page.evaluate(DEBRIEF_READ_JS, None)
    probs2 = read_problems(m2, expected["sections"])
    check(f"{label}: tapping it opens the morning report in the same full-height view",
          not probs2 and m2["title"] == expected_debrief_title(expected, served["today"]), "; ".join(probs2))
    n_bul, n_par = (page.locator(".debrief-read ul.debrief__list--sentences").count(),
                    page.locator(".debrief-read .debrief__text > p").count())
    check(f"W-51 {profile}: the morning report is not bulleted by sentence (the kind decides): "
          f"{n_bul} sentence lists, {n_par} paragraphs left as they were", n_bul == 0 and n_par >= 3, f"{n_bul}/{n_par}")
    check(f"{label}: and it is the morning report's own sections, not the catch-up's",
          m2 is not None and [s["heading"] for s in m2["sections"]] == [s["heading"] for s in expected["sections"]]
          and [s["heading"] for s in m2["sections"]] != [s["heading"] for s in sections], "")
    goto("today")
    h = rewrite_latest(page, lambda b: {**b, "earlier_today": []})
    goto("today")
    seen(page, ".debrief__section")
    check("PLANT: with earlier_today emptied in flight there is no 'earlier today' link (it is the payload's)",
          page.locator(".debrief__earlier").count() == 0)
    drop_rewrite(page, h)
    h = rewrite_latest(page, lambda b: {**b, "earlier_today": [
        {**b["earlier_today"][0], "kind": "catchup", "slot": "evening"}]})
    goto("today")
    seen(page, ".debrief__earlier")
    check("PLANT: with earlier_today rewritten to an evening catch-up the link says so (not a hard-coded label)",
          page.locator(".debrief__earlier").inner_text().strip() == "Earlier today: Evening catch-up",
          page.locator(".debrief__earlier").inner_text())
    drop_rewrite(page, h)
    check("PLANT: a label that is not the payload's fails the link predicate",
          not earlier_text_ok("Earlier: Morning", earlier_item)
          and not earlier_text_ok("Earlier today: Catch-up", earlier_item))

    # --- 4b. W-51: the morning report is NOT bulleted (kind decides), the catch-up's sentences are ---------
    assert_sentence_bullets(page, goto)

    # --- 5. no plumbing words --------------------------------------------------------
    goto("today")
    hit = page.evaluate(CHROME_TEXT_JS, [".today", "Imported from the vault by Hermes"])
    check("PLANT: a plumbing sentence planted into Today is caught by the same scan",
          len(plumbing_hits(hit)) >= 3, str(plumbing_hits(hit)))
    check("PLANT: 'important' is not mistaken for 'import'", plumbing_hits("an important note") == [])

    # --- 6. the audio hook (W-48 filled it): none on a catch-up with no audio, one on the earlier morning ----
    assert_no_audio_and_earlier(page, profile, goto)


def assert_debrief_format(page, label: str, sections: list, *, sentences: bool = False) -> None:
    """W-50, in the reading view: the payload's Markdown is shown as formatted text. Judged against `md_ref` of
    the payload's own text. Each guard is planted red once on a copy of the plate (rule 10)."""
    w = f"W-50 {label.split(' ', 1)[1]}"
    base = page.evaluate(DEBRIEF_FORMAT_JS, None)
    probs = format_problems(base, sections, sentences=sentences)
    nstrong = sum(len(s["shape"]["strong"]) for s in base["sections"]) if base else 0
    nem = sum(len(s["shape"]["em"]) for s in base["sections"]) if base else 0
    check(f"{w}: the reading view shows the Markdown as formatted text, not as typed (walked {len(sections)} sections: "
          f"{nstrong} bold, {nem} italic spans, lists {[x for s in base['sections'] for x in s['shape']['lists']]})",
          not probs, "; ".join(probs)[:700])
    check(f"{w}: (a) no matched ** pair is left on the screen as asterisks, in the text or in a heading",
          base is not None and not any(s["shape"]["stars"] or s["heading"]["stars"] for s in base["sections"]),
          json.dumps([s["shape"]["stars"] for s in base["sections"]])[:200])
    check(f"{w}: (a') the unmatched ** the payload carries IS still shown (it has no partner, so it is plain text)",
          any("A stray ** marker" in s["shape"]["text"] for s in base["sections"]))
    check(f"{w}: (b) bold is <strong> and italic is <em> (the payload's own spans)",
          nstrong >= 4 and nem >= 3
          and any("Send the signed document back to BOB." in x for s in base["sections"] for x in s["shape"]["strong"])
          and any("Sunday" in x for s in base["sections"] for x in s["shape"]["em"]), f"{nstrong} / {nem}")
    check(f"{w}: (c) the numbered section is an <ol> with its three items, and the bullets after it are a <ul>",
          any(s["shape"]["lists"][:2] == [["ol", 3], ["ul", 2]] for s in base["sections"]),
          json.dumps([s["shape"]["lists"] for s in base["sections"]]))
    check(f"{w}: (d) the nested bullets are a list inside the second item, not flattened",
          any(s["shape"]["nestedLists"] == 1 and s["shape"]["nestedItems"] == 2 and not s["shape"]["nestedBad"]
              for s in base["sections"]), json.dumps([(s["shape"]["nestedLists"], s["shape"]["nestedItems"]) for s in base["sections"]]))
    check(f"{w}: (e) a stack of lines keeps its line breaks: 'Pickup / Activity / Note' are three lines of one paragraph",
          any(["Pickup: 3:15", "Activity: swimming", "Note: bring the goggles"] in s["shape"]["lines"] for s in base["sections"]),
          json.dumps([s["shape"]["lines"] for s in base["sections"]])[:300])
    check(f"{w}: (f) the injection string is visible text and made no element and no handler",
          any(PROBES["img"] in s["shape"]["text"] for s in base["sections"]) and not base["xss"]
          and not base["liveInjected"] and not any(s["shape"]["alien"] or s["shape"]["attrs"] for s in base["sections"]),
          json.dumps([(s["shape"]["alien"], s["shape"]["attrs"]) for s in base["sections"]]))
    check(f"{w}: a link shows its text only, no anchor", not any("a" in s["shape"]["alien"] for s in base["sections"])
          and any("the shared folder" in s["shape"]["text"] and "example.invalid" not in s["shape"]["text"] for s in base["sections"]))
    # --- plants: break a COPY of the plate, and the predicate must say which defect it is ---------------
    def planted(name: str, needle: str, what: str):
        m = page.evaluate(DEBRIEF_FORMAT_JS, name)
        found = format_problems(m, sections, sentences=sentences)
        check(f"PLANT {w}: {what} is caught", any(needle in p for p in found), "; ".join(found)[:300] or "no problem raised")
    planted("raw", "matched ** pair", "a bold span left as literal **asterisks**")
    planted("spanbold", "bold spans", "bold drawn as a plain <span> (no <strong>)")
    planted("noem", "italic spans", "italic drawn as a plain <span> (no <em>)")
    planted("flatol", "lists and their item counts", "the numbered list flattened into one paragraph")
    planted("flatnest", "nested", "the nested bullets flattened into the parent list")
    planted("joinverse", "the lines of each paragraph", "a verse / label stack joined into one line (no <br>)")
    planted("injected", "not formatting", "an <img> made from the payload's text")
    planted("boldtag", "not formatting", "a raw <b> made from the payload's text")
    planted("anchor", "not formatting", "a link made into an <a>")
    planted("onattr", "attributes", "an onclick handler made from the payload's text")
    planted("headraw", "matched ** pair is still in the heading", "a heading's bold left as literal asterisks")
    check("PLANT: a payload with no bold, no list and no verse fails the walked-nothing guard (rule 10)",
          any("has no" in p for p in format_problems(base, [{"heading": "Plain", "text": "Just words."}] * 3)))
    check("PLANT: window.__XSS set by the payload is caught",
          any("__XSS" in p for p in format_problems({**base, "xss": True}, sections, sentences=sentences)))
    check("W-50: the reference reads the fixture's Markdown the way the spec says (independent of app.js)",
          md_ref("1. **a**\n   - x\n   - y\n2. b")["lists"] == [["ol", 2]]
          and md_ref("1. **a**\n   - x\n   - y\n2. b")["nestedItems"] == 2
          and md_ref("v1\nv2\nv3")["lines"] == [["v1", "v2", "v3"]]
          and md_ref("a ** b *c* \\*d\\*")["text"] == "a ** b c *d*"
          and md_ref("[t](http://x.invalid) `c_d` snake_case")["text"] == "t c_d snake_case")


# --- W-51: the sentence splitter, on 32 hand-written strings ------------------------------------------------
#: (source text, expected). `expected` is the list of bullets (their plain text) the reading view must show, a
#: one-element list when the paragraph must STAY a paragraph, or None when the text has Markdown structure
#: (a list, a heading) and must be shown as W-50 shows it, with no sentence bullets. Written by hand, apart from
#: both splitters (app.js `sentences`, and `ref_sentences` above): neither is judged against itself.
SENTENCE_CASES = [
    ("One. Two. Three.", ["One.", "Two.", "Three."]),
    ("It costs 3.5 dollars. Then it is paid.", ["It costs 3.5 dollars.", "Then it is paid."]),
    ("Pickup is at 7:30 a.m. in the lobby. Bring the forms.", ["Pickup is at 7:30 a.m. in the lobby.", "Bring the forms."]),
    ("Dinner is at 6 p.m. and then bed. Good night.", ["Dinner is at 6 p.m. and then bed.", "Good night."]),
    ("Dr. Reyes called. Mr. Hale did not.", ["Dr. Reyes called.", "Mr. Hale did not."]),
    ("Mrs. Hale and Ms. Park met. They talked.", ["Mrs. Hale and Ms. Park met.", "They talked."]),
    ("Ask St. Mary's about it. Then wait.", ["Ask St. Mary's about it.", "Then wait."]),
    ("Dr. Reyes vs. Mr. Hale. Done.", ["Dr. Reyes vs. Mr. Hale.", "Done."]),
    ("Bring snacks, e.g. Apples or pears. Thanks.", ["Bring snacks, e.g. Apples or pears.", "Thanks."]),
    ("That is the i.e. Alice plan. Fine.", ["That is the i.e. Alice plan.", "Fine."]),
    ("Room No. 5 is open. Use it.", ["Room No. 5 is open.", "Use it."]),
    ("Is the answer no? No. It is yes.", ["Is the answer no?", "No.", "It is yes."]),
    ("Ask J. R. Smith about it. He knows.", ["Ask J. R. Smith about it.", "He knows."]),
    ("Wait... maybe tomorrow. Okay.", ["Wait... maybe tomorrow.", "Okay."]),
    ("Hmm... Okay then. Sure.", ["Hmm...", "Okay then.", "Sure."]),
    ("BOB said, \"It is fine.\" Then he left.", ["BOB said, \"It is fine.\"", "Then he left."]),
    ("He asked (is it done?) She nodded.", ["He asked (is it done?)", "She nodded."]),
    ("What? Really! Yes.", ["What?", "Really!", "Yes."]),
    ("Just one sentence here.", ["Just one sentence here."]),
    ("One sentence with no stop at all", ["One sentence with no stop at all"]),
    ("**One. Two.** Three.", ["One. Two.", "Three."]),
    ("First. **Second one.** Third.", ["First.", "Second one.", "Third."]),
    ("See `a. B` now. Then go.", ["See a. B now.", "Then go."]),
    ("Read [the guide. Part two](https://example.invalid/x) today. Then rest.", ["Read the guide. Part two today.", "Then rest."]),
    ("*Careful. Very.* Next one.", ["Careful. Very.", "Next one."]),
    ("It is 5 * 3 = 15. Then 7 * 2.", ["It is 5 * 3 = 15.", "Then 7 * 2."]),
    ("snake_case_word is fine. Another one.", ["snake_case_word is fine.", "Another one."]),
    ("Line one. Line two\nstill line two. Line three.", ["Line one.", "Line two still line two.", "Line three."]),
    ("Quarter past 3.\nThen 4. Then 5.", ["Quarter past 3.", "Then 4.", "Then 5."]),
    ("Version 2.0 is out. Version 2.1 next.", ["Version 2.0 is out.", "Version 2.1 next."]),
    ("- one. Two.\n- three. Four.", None),
    ("### Heading. Two.\nLine one. Line two.", None),
]
#: bold/italic/code that must come out as ONE node holding the whole span (never cut at an inner stop)
SENTENCE_SPANS = {"**One. Two.** Three.": ["One. Two."], "First. **Second one.** Third.": ["Second one."],
                  "See `a. B` now. Then go.": ["a. B"], "*Careful. Very.* Next one.": ["Careful. Very."]}

SENTENCES_JS = """() => [...document.querySelectorAll('.debrief-read__section')].map(sec => {
  const body = sec.querySelector('.debrief__text');
  const squash = (s) => s.replace(/\\s+/g, ' ').trim();
  const plain = (n) => n.nodeType === 3 ? n.data : n.nodeName === 'BR' ? ' ' : [...n.childNodes].map(plain).join('');
  const li = [...body.querySelectorAll(':scope > ul.debrief__list--sentences > li')];
  return {
    lis: li.map(x => squash(plain(x))),
    ps: [...body.querySelectorAll(':scope > p')].map(x => squash(plain(x))),
    structure: body.querySelectorAll(':scope > ul:not(.debrief__list--sentences), :scope > ol, :scope > h4').length,
    spans: [...body.querySelectorAll('strong, em, code')].map(e => e.textContent),
    spanCut: [...body.querySelectorAll('strong, em, code')].filter(e => !e.closest('li, p')).length,
    alien: [...body.querySelectorAll('li > ul, li > ol, p > ul, p > p, li > p')].length,
  };
})"""


def sentence_sweep_problems(rendered, cases=SENTENCE_CASES, spans=SENTENCE_SPANS) -> list:
    """What is wrong with the sentence bullets of the sweep. Counts what it walked (rule 10): fewer than 30 rendered
    sections, or a sweep with no list case and no single-sentence case, is itself a problem."""
    out = []
    if rendered is None or len(rendered) != len(cases) or len(cases) < 30:
        return [f"the sweep walked {None if rendered is None else len(rendered)} rendered sections of {len(cases)} cases"]
    if not any(e and len(e) >= 2 for _, e in cases) or not any(e and len(e) == 1 for _, e in cases) \
            or not any(e is None for _, e in cases):
        out.append("the sweep's cases lack a list case, a one-sentence case or a structure case")
    for k, ((src, want), got) in enumerate(zip(cases, rendered)):
        if want is None:
            if got["lis"] or not got["structure"]:
                out.append(f"case {k}: Markdown structure must be shown as W-50 shows it (no sentence bullets); got {got['lis']!r}")
            continue
        if len(want) >= 2:
            if got["lis"] != want or got["ps"]:
                out.append(f"case {k}: bullets {got['lis']!r} (paragraphs {got['ps']!r}), expected {want!r}")
        elif got["lis"] or got["ps"] != want:
            out.append(f"case {k}: a one-sentence paragraph must stay a paragraph: bullets {got['lis']!r}, paragraphs {got['ps']!r}")
        if squash(" ".join(got["lis"] or got["ps"])) != squash(md_inline(src)["plain"]):
            out.append(f"case {k}: the shown text is not the paragraph's text (lost or added words)")
        if src in spans and got["spans"] != spans[src]:
            out.append(f"case {k}: a Markdown span was cut or lost: {got['spans']!r}, expected {spans[src]!r}")
        if got["spanCut"] or got["alien"]:
            out.append(f"case {k}: a span or a list sits outside its bullet ({got['spanCut']}/{got['alien']})")
    return out


def assert_sentence_bullets(page, goto) -> None:
    """W-51: a catch-up's prose is bullets, one per sentence, and nothing but that. Sweeps SENTENCE_CASES through a
    rewritten payload (so the strings are served by the real route and drawn by the real renderer), then proves the
    guard can fail with planted renderings."""
    w = "W-51 live"
    check(f"{w}: the sweep's own expectations lose no text (the hand-written bullets, joined, are the paragraph)",
          all(want is None or squash(" ".join(want)) == squash(md_inline(src)["plain"]) for src, want in SENTENCE_CASES)
          and len(SENTENCE_CASES) >= 30, f"{len(SENTENCE_CASES)} cases")
    check(f"{w}: the reference splitter (ref_sentences) agrees with every hand-written case, independent of app.js",
          all(want is None or [squash(md_inline(x)["plain"]) for x in ref_sentences(src)] == want
              for src, want in SENTENCE_CASES),
          str([s for s, e in SENTENCE_CASES if e and [squash(md_inline(x)["plain"]) for x in ref_sentences(s)] != e][:3]))
    cases = [{"heading": f"Case {i}", "text": src} for i, (src, _) in enumerate(SENTENCE_CASES)]
    h = rewrite_latest(page, lambda b: {**b, "results": [{**b["results"][0], "kind": "catchup",
                                                           "sections": cases, "section_count": len(cases)}]})
    try:
        goto("today")
        seen(page, "[data-debrief-read-all]")
        page.locator("[data-debrief-read-all]").click()
        seen(page, ".debrief-read__plate")
        page.wait_for_timeout(250)
        got = page.evaluate(SENTENCES_JS)
    finally:
        drop_rewrite(page, h)
    probs = sentence_sweep_problems(got)
    nl = sum(1 for g in (got or []) if g["lis"])
    check(f"{w}: {len(SENTENCE_CASES)}-string edge sweep: decimals, times, a.m./p.m., Dr./Mr./Mrs./Ms./St./vs./e.g./i.e./No., "
          f"initials, ellipses, closing quotes and brackets, spans across a stop, structure left alone "
          f"(walked {len(got or [])} sections, {nl} bulleted)", not probs, "; ".join(probs)[:700])
    # --- plants: break a rendering on paper and the predicate must name it (rule 10) ---------------------------
    import copy

    def planted(name, mutate, needle):
        bad = copy.deepcopy(got)
        mutate(bad)
        found = sentence_sweep_problems(bad)
        check(f"PLANT {w}: {name} is caught", any(needle in x for x in found), "; ".join(found)[:240] or "no problem raised")
    planted("a decimal split in two ('3.' / '5')", lambda b: b[1].update(lis=["It costs 3.", "5 dollars.", "Then it is paid."]), "case 1")
    planted("a.m. taken for a sentence end", lambda b: b[2].update(lis=["Pickup is at 7:30 a.m.", "in the lobby.", "Bring the forms."]), "case 2")
    planted("'Dr.' taken for a sentence end", lambda b: b[4].update(lis=["Dr.", "Reyes called.", "Mr. Hale did not."]), "case 4")
    planted("initials split", lambda b: b[12].update(lis=["Ask J.", "R.", "Smith about it.", "He knows."]), "case 12")
    planted("a closing quote cut off its sentence", lambda b: b[15].update(lis=["BOB said, \"It is fine.", "\" Then he left."]), "case 15")
    planted("a bullet dropped (text lost)", lambda b: b[0].update(lis=["One.", "Two."]), "lost or added")
    planted("a one-sentence paragraph turned into a one-bullet list", lambda b: b[18].update(lis=["Just one sentence here."], ps=[]), "stay a paragraph")
    planted("a bold span cut at its inner stop", lambda b: b[20].update(spans=["One.", "Two."], lis=["One.", "Two.", "Three."]), "case 20")
    planted("a list shown as sentence bullets", lambda b: b[30].update(lis=["one.", "Two."], structure=0), "structure")
    planted("a span left outside its bullet", lambda b: b[21].update(spanCut=1), "outside its bullet")
    check("PLANT: a sweep that walked 3 sections is itself a failure",
          any("walked" in x for x in sentence_sweep_problems(got[:3])))
    check(f"{w}: the guard is clean on the real rendering again after the plants (they were made on copies)",
          not sentence_sweep_problems(got), "")
    goto("today")


def assert_bar_one_line(page, label: str, *, want_more: bool, want_play: bool, plant: bool = False) -> None:
    """W-50: the Today card's bar row. Measured on the page: each text control is one line, 44 px, inside the
    row, and the card keeps its height (so 'Needs you today' sits where it did)."""
    m = page.evaluate(DEBRIEF_BAR_JS, None)
    probs = bar_problems(m, want_more=want_more, want_play=want_play)
    check(f"W-50 {label}: (g) the card's bar row keeps each text control on one line, 44 px tall, inside the row "
          f"(more {m['more']['w']:.0f}px/{m['more']['lines']} line, all {m['all']['w']:.0f}px/{m['all']['lines']} line)"
          if m and m["more"] else f"W-50 {label}: (g) the card's bar row keeps 'Read it all' on one line, 44 px tall, inside the row",
          not probs, "; ".join(probs))
    if not plant:
        return
    old = page.evaluate(DEBRIEF_BAR_JS, "old")
    found = bar_problems(old, want_more=want_more, want_play=want_play)
    check(f"PLANT W-50 {label}: the pre-W-50 layout (12 px gap, 10 px padding, wrapping allowed) is caught as a wrapped control",
          any("lines" in p for p in found), "; ".join(found) or f"no problem: {json.dumps(old)[:300]}")
    two = page.evaluate(DEBRIEF_BAR_JS, "twodigits")
    check(f"W-50 {label}: room for a two-digit count: '+ 12 more sections' is still one line, inside the row",
          not bar_problems(two, want_more=want_more, want_play=want_play), "; ".join(bar_problems(two, want_more=want_more, want_play=want_play)))
    narrow = page.evaluate(DEBRIEF_BAR_JS, "narrow")
    check(f"PLANT W-50 {label}: a 200 px row that cannot hold both controls is caught (overflow)",
          bool(bar_problems(narrow, want_more=want_more, want_play=want_play)),
          json.dumps(narrow)[:200])
    check(f"W-50 {label}: the plants left the row as they found it",
          not bar_problems(page.evaluate(DEBRIEF_BAR_JS, None), want_more=want_more, want_play=want_play))


def assert_debrief_absent(page, profile: str, goto) -> None:
    """The debrief card when there is no debrief to show, per profile: nothing ever imported (`empty`,
    `notgen`), a failed fetch (`error`), and the no-notes envelope (`blank`, which still carries one)."""
    label = f"W-46 {profile}"
    goto("today")
    seen(page, ".debrief")
    page.wait_for_timeout(250)
    box = page.locator(".debrief")
    txt = box.inner_text() if box.count() else ""
    dom = page.evaluate(DEBRIEF_DOM_JS)
    check(f"{label}: Today still leads with a debrief card, directly under the greeting",
          box.count() == 1 and dom["order"][:2] == ["today__greeting", "debrief"], str(dom["order"]))
    chrome = page.evaluate(CHROME_TEXT_JS, [".today", None])
    check(f"{label}: no plumbing words in Today's own text",
          chrome is not None and not plumbing_hits(chrome), f"{plumbing_hits(chrome)}")
    if profile in ("empty", "notgen"):
        check(f"{label}: no debrief ever is said in words, as unknown, never as a quiet day",
              page.locator('[data-debrief-state="none"]').count() == 1 and not absent_problem(txt)
              and not dom["sections"], txt[:140])
        check("PLANT: a calm 'all quiet' line fails the absent predicate",
              absent_problem("All quiet today. Nothing to read.") != "")
    elif profile == "error":
        check(f"{label}: a failed fetch is a gap in words, with a retry, never a quiet day",
              page.locator('[data-debrief-state="error"]').count() == 1 and "could not be loaded" in txt
              and "not a quiet day" in txt and page.locator(".debrief .btn--retry").count() == 1, txt[:140])
    elif profile == "blank":
        check(f"{label}: the envelope without notes still shows the debrief it carries",
              len(dom["sections"]) >= 3 and dom["title"], str(dom["title"]))


def clock_seconds(text: str) -> int:
    """'1:05' or '1:05 / 0:40' -> 65 (the elapsed part)."""
    m = re.match(r"(\d+):(\d\d)", text or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else -1


def assert_sw_never_caches_audio(page) -> None:
    """W-48: sw.js must not cache, replay or answer a spoken debrief. Behaviour first (its fetch handler is
    run against audio requests and the shell), then the plant: the same source with its guards cut out DOES
    answer them, so the check can see a worker that caches."""
    src = open(os.path.join(HERE, "sw.js"), encoding="utf-8").read()
    reqs = SW_AUDIO_REQUESTS + [SW_SHELL_REQUEST]
    real = page.evaluate(SW_AUDIO_JS, [src, reqs])
    check(f"W-48: sw.js leaves every spoken-debrief request to the network, and still answers the shell "
          f"(walked {len(real)} requests)", not sw_audio_problems(real), "; ".join(sw_audio_problems(real)))
    stripped = re.sub(r"\n\s*if \(url\.pathname\.endsWith\('/debrief/audio'\)[^\n]*", "", src)
    stripped = stripped.replace("if (!isShell) return;", "")
    check("PLANT: the source with the audio guard and the shell filter cut out is a real change", stripped != src
          and "/debrief/audio" not in stripped.split("addEventListener('fetch'")[1])
    planted = page.evaluate(SW_AUDIO_JS, [stripped, reqs])
    check("PLANT: a worker that answers every GET is caught answering the spoken debrief",
          any("sw.js answers" in p for p in sw_audio_problems(planted)), "; ".join(sw_audio_problems(planted)))
    check("PLANT: a harness that never saw the shell answered is itself a failure",
          bool(sw_audio_problems([[u, False] for u, _ in real])))


def assert_debrief_audio(page, profile: str, goto) -> None:
    """The `debrief-audio` profile: today's catch-up has_audio true. The control is drawn on the card and in
    the reading view, only because the payload says so; it is at least 44 px; pressing it makes
    `audio.currentTime` advance from the debrief's own route; the reading view shares the one player; the
    seek bar seeks; pause stops it; nothing covers the waiting list while it plays; a failed load says so
    and leaves the text. Every guard is planted."""
    label = f"W-48 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.wait_for_timeout(250)
    served = page.evaluate("() => (window.__lifeos_views || {}).debrief || null") or {}
    item = (served.get("results") or [None])[0]
    check(f"{label}: today's catch-up is served with has_audio true (the case under test)",
          item is not None and item["kind"] == "catchup" and item.get("has_audio") is True, json.dumps(served)[:160])
    if item is None:
        return

    card = page.evaluate(AUDIO_DOM_JS, ".debrief")
    probs = audio_control_problems(card, item, "card")
    check(f"{label}: the card draws ONE play control: >= {AUDIO_MIN_PX} px, a named button, a progress rim, "
          "never fixed, no media element in the DOM", not probs, "; ".join(probs))
    check(f"{label}: drawing the control fetches and makes nothing (no audio element until it is pressed)",
          card["media"] is None and card["states"] == ["idle"], json.dumps(card["media"]))
    assert_bar_one_line(page, label, want_more=True, want_play=True)
    cover = page.evaluate(AUDIO_COVER_JS, False)
    check(f"{label}: at rest nothing covers the waiting list: first row y = {cover.get('top', 0):.0f} "
          f"(< {FIRST_ROW_MAX_Y}), the row and its dismiss button are what the point at their centres hits",
          not audio_cover_problems(cover), "; ".join(audio_cover_problems(cover)))

    # --- the control is drawn only when the payload says so -------------------------------------
    for label_v, val in (("false", False), ("the string 'true'", "true"), ("1", 1), ("missing", None)):
        h = rewrite_latest(page, lambda b, v=val: {**b, "results": [
            ({k: x for k, x in {**b["results"][0], "has_audio": v}.items() if not (v is None and k == "has_audio")})]})
        goto("today")
        seen(page, ".debrief__section")
        off = page.evaluate(AUDIO_DOM_JS, ".debrief")
        check(f"{label}: with has_audio {label_v} in flight the card draws no play control",
              off["n"] == 0 and off["mediaInDom"] == 0, json.dumps({k: off[k] for k in ("n", "mediaInDom")}))
        drop_rewrite(page, h)
    goto("today")
    seen(page, ".debrief__section")
    page.wait_for_timeout(250)
    check("PLANT: a control present where has_audio is false fails the predicate",
          any("play control(s) where has_audio" in p for p in audio_control_problems(
              {**card, "n": 1}, {**item, "has_audio": False}, "card")))
    check("PLANT: no control where has_audio is true fails the predicate",
          any("play control(s) where has_audio" in p for p in audio_control_problems({**card, "n": 0}, item, "card")))
    check("PLANT: a guard that walked no debrief is itself a failure",
          bool(audio_control_problems(card, None, "card")) and bool(audio_control_problems({**card, "found": False}, item, "card")))

    # --- the size guard, planted in the live DOM -----------------------------------------------
    page.evaluate("() => { const b = document.querySelector('.debrief [data-debrief-audio] button');"
                  " b.style.width = '30px'; b.style.height = '30px'; b.style.minWidth = '0'; b.style.minHeight = '0'; }")
    small = page.evaluate(AUDIO_DOM_JS, ".debrief")
    page.evaluate("() => { const b = document.querySelector('.debrief [data-debrief-audio] button'); b.removeAttribute('style'); }")
    check("PLANT: a 30 px play button is caught by the 44 px guard",
          any("under 44" in p for p in audio_control_problems(small, item, "card")), json.dumps(small["btn"]))
    page.evaluate("() => { const a = document.createElement('audio'); a.dataset.plant = '1'; document.querySelector('.debrief').append(a); }")
    with_media = page.evaluate(AUDIO_DOM_JS, ".debrief")
    page.evaluate("() => document.querySelectorAll('[data-plant]').forEach(e => e.remove())")
    check("PLANT: an <audio> element planted into the card is caught",
          any("<audio>" in p for p in audio_control_problems(with_media, item, "card")))
    page.evaluate("() => { document.querySelector('.debrief [data-debrief-audio]').style.position = 'fixed'; }")
    fixed = page.evaluate(AUDIO_DOM_JS, ".debrief")
    page.evaluate("() => { document.querySelector('.debrief [data-debrief-audio]').style.position = ''; }")
    check("PLANT: a fixed play control is caught", any("position: fixed" in p for p in audio_control_problems(fixed, item, "card")))
    planted_cover = page.evaluate(AUDIO_COVER_JS, True)
    check("PLANT: the control stretched fixed over the list covers the waiting row, and the cover guard sees it",
          bool(audio_cover_problems(planted_cover)), json.dumps(planted_cover))
    check("PLANT: a guard that found no waiting row is itself a failure", bool(audio_cover_problems({"row": False})))
    check("PLANT: a first row at y = 700 fails the cover guard's first-screen clause",
          any("not above" in p for p in audio_cover_problems({**cover, "top": 700.0})))

    # --- pressing play: currentTime advances, from the debrief's own route ---------------------
    # A press that a real thumb could not make (something else is on top of the button) is a FAIL line,
    # not a harness crash: Playwright waits for the target to be hittable and times out when it is not.
    try:
        page.locator(".debrief [data-debrief-audio] button").click(timeout=4000)
    except Exception as exc:                          # noqa: BLE001 -- the failure is the finding
        check(f"{label}: the play button can be pressed (nothing else is on top of it)", False,
              type(exc).__name__ + ": " + str(exc).splitlines()[0][:120])
        return
    page.wait_for_timeout(1500)
    first = page.evaluate(AUDIO_DOM_JS, ".debrief")
    page.wait_for_timeout(1200)
    second = page.evaluate(AUDIO_DOM_JS, ".debrief")
    t1, t2 = (first["media"] or {}).get("t"), (second["media"] or {}).get("t")
    pp = playback_problems(t1, t2, 1.2, item, second["media"])
    check(f"{label}: pressing play makes audio.currentTime advance ({t1} -> {t2} s) from the debrief's own route",
          not pp and t1 is not None and t1 > 0.2, "; ".join(pp))
    check(f"{label}: the control says it is playing (state, pressed, 'Pause the catch-up') and the rim moved",
          second["states"] == ["playing"] and second["pressed"] == ["true"] and second["labels"] == ["Pause the catch-up"]
          and int(second["progress"][0] or 0) >= 1, json.dumps({k: second[k] for k in ("states", "pressed", "labels", "progress")}))
    check("PLANT: a currentTime that did not move is caught (the same read twice)",
          any("not playing" in p for p in playback_problems(t2, t2, 1.2, item, second["media"])))
    check("PLANT: a paused element is caught", any("paused" in p for p in playback_problems(
        t1, t2, 1.2, item, {**second["media"], "paused": True})))
    check("PLANT: audio from somewhere other than the debrief's own route is caught", any(
        "not the debrief's own" in p for p in playback_problems(t1, t2, 1.2, item, {**second["media"], "src": "http://x/other.ogg"})))
    check("PLANT: no element at all (nothing was pressed) is caught", bool(playback_problems(None, None, 1.2, item, None)))
    cover_playing = page.evaluate(AUDIO_COVER_JS, False)
    check(f"{label}: while it plays nothing covers the waiting list either (first row y = {cover_playing.get('top', 0):.0f})",
          not audio_cover_problems(cover_playing), "; ".join(audio_cover_problems(cover_playing)))
    height = page.evaluate("() => document.querySelector('.debrief').getBoundingClientRect().height")
    check(f"{label}: playing does not grow the card ({height:.0f} px, limit {CARD_MAX_H})", height <= CARD_MAX_H, str(height))

    # --- the reading view shares the one player ------------------------------------------------
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(500)
    read = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    rp = audio_control_problems(read, item, "read")
    check(f"{label}: the reading view draws the full control (button + seek bar + time, each >= {AUDIO_MIN_PX} px)",
          not rp, "; ".join(rp))
    check(f"{label}: opening the reading view did not stop or restart it: still playing, elapsed >= what the card had ({int(t2)} s)",
          read["states"] == ["playing"] and clock_seconds(read["time"][0]) >= int(t2) - 1 and not read["media"]["paused"],
          json.dumps({k: read[k] for k in ("states", "time")}))
    check(f"{label}: the seek bar is live and the time shows elapsed / total ('{read['time'][0]}')",
          read["seek"][0] is not None and not read["seek"][0]["disabled"] and " / " in (read["time"][0] or ""))
    page.evaluate("() => { const s = document.querySelector('.debrief-read [data-debrief-audio-seek]'); s.style.height = '20px'; }")
    thin = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    page.evaluate("() => { document.querySelector('.debrief-read [data-debrief-audio-seek]').style.height = ''; }")
    check("PLANT: a 20 px seek bar is caught by the 44 px guard",
          any("seek bar is 20" in p for p in audio_control_problems(thin, item, "read")), json.dumps(thin["seek"]))
    page.locator(".debrief-read [data-debrief-audio-seek]").fill("500")
    page.wait_for_timeout(400)
    seeked = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    dur = seeked["media"]["dur"]
    check(f"{label}: dragging the seek bar to the middle moves currentTime there ({seeked['media']['t']:.1f} of {dur:.1f} s)",
          abs(seeked["media"]["t"] - dur / 2) < 2.0, json.dumps(seeked["media"]))
    # pause from the reading view
    page.locator(".debrief-read [data-debrief-audio-toggle]").click()
    page.wait_for_timeout(400)
    stopped = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    page.wait_for_timeout(900)
    later = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    check(f"{label}: pause stops it and the control says paused ({stopped['media']['t']:.2f} -> {later['media']['t']:.2f} s)",
          stopped["media"]["paused"] and later["states"] == ["paused"] and later["labels"] == ["Play the catch-up"]
          and abs(later["media"]["t"] - stopped["media"]["t"]) < 0.05, json.dumps(later["states"]))
    check("PLANT: the playback predicate calls a paused, still element 'not playing'",
          any("not playing" in p for p in playback_problems(stopped["media"]["t"], later["media"]["t"], 0.9, item, later["media"])))
    # back on Today the card shows the same place in the same player
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__section")
    page.wait_for_timeout(300)
    card2 = page.evaluate(AUDIO_DOM_JS, ".debrief")
    check(f"{label}: back on Today the card shows it paused part-way, from the same player (rim {card2['progress'][0]}%)",
          card2["states"] == ["paused"] and 40 <= int(card2["progress"][0] or 0) <= 65, json.dumps(card2["progress"]))
    page.locator(".debrief [data-debrief-audio] button").click()
    page.wait_for_timeout(1300)
    resumed = page.evaluate(AUDIO_DOM_JS, ".debrief")
    check(f"{label}: pressing play on the card RESUMES from where it stopped ({later['media']['t']:.1f} -> {resumed['media']['t']:.1f} s)",
          resumed["media"]["t"] > later["media"]["t"] + 0.5 and resumed["states"] == ["playing"], json.dumps(resumed["media"]))
    page.locator(".debrief [data-debrief-audio] button").click()      # leave it quiet

    # --- a failed load says so, keeps the text and does not crash ---------------------------------
    page.route(re.compile(r".*/debrief/audio.*"), lambda route: route.fulfill(status=404, content_type="application/json", body="{}"))
    goto("today")
    seen(page, ".debrief__section")
    page.locator(".debrief [data-debrief-audio] button").click()
    page.wait_for_timeout(1200)
    failed = page.evaluate(AUDIO_DOM_JS, ".debrief")
    toast = page.evaluate("() => { const t = document.querySelector('#toast'); return t && !t.hidden ? t.textContent : null; }")
    still = page.evaluate("() => document.querySelectorAll('.debrief__section').length")
    check(f"{label}: when the audio cannot be fetched the control says so (state error, 'Play the catch-up again'), "
          "a sentence tells the reader, and the card's text is all still there",
          failed["states"] == ["error"] and failed["labels"] == ["Play the catch-up again"]
          and toast is not None and "could not be played" in toast and still >= 3, json.dumps([failed["states"], toast, still]))
    page.unroute(re.compile(r".*/debrief/audio.*"))
    assert_sw_never_caches_audio(page)
    assert_audio_chapters(page, profile, goto, page.context)
    src = open(os.path.join(HERE, "app.js"), encoding="utf-8").read()
    check("W-48: the hook draws nothing unless the payload says has_audio === true (and the item names its route)",
          hook_guard_ok(src))
    check("PLANT: a hook with the has_audio guard removed fails the source predicate",
          not hook_guard_ok(src.replace("item.has_audio !== true", "false")))
    check("PLANT: source with no hook at all fails the source predicate", not hook_guard_ok("function other() {}"))


# --- W-52: the player remembers where you were, and jumps by section --------------------------------------------
#: Records what the page hands the browser (rule 10: a measurement needs a witness). `__ms` keeps the lock-screen
#: action handlers `app.js` registers, so a test can press "next track" the way a headset would; `__pos_writes`
#: logs every write of a saved position (time, seconds) so "at most every 5 s" is counted, not assumed.
AUDIO_HOOKS_JS = """
(() => {
  window.__ms = {};
  try {
    const ms = navigator.mediaSession;
    const real = ms.setActionHandler.bind(ms);
    ms.setActionHandler = (name, fn) => { window.__ms[name] = fn; try { real(name, fn); } catch (e) { /* unsupported */ } };
  } catch (e) { /* no mediaSession */ }
  window.__pos_writes = [];
  try {
    const set = Storage.prototype.setItem;
    Storage.prototype.setItem = function (k, v) {
      if (String(k).indexOf('lifeos.audio.pos.') === 0) {
        let t = null;
        try { t = JSON.parse(v).t; } catch (e) { /* a damaged value is planted on purpose */ }
        window.__pos_writes.push([performance.now(), t]);
      }
      return set.call(this, k, v);
    };
  } catch (e) { /* no Storage */ }
})();
"""

AUDIO_POS_KEY = "lifeos.audio.pos."
CHAPTER_LABELS = ("estimated_by_characters", "snapped_to_pause")

#: The section controls of the reading view, and the player's state, as the page has them.
CHAPTERS_DOM_JS = """() => {
  const plate = document.querySelector('.debrief-read__plate');
  if (!plate) return null;
  const pr = plate.getBoundingClientRect();
  const a = window.__lifeos_audio || null;
  const md = (navigator.mediaSession && navigator.mediaSession.metadata) || null;
  const rs = document.querySelector('[data-debrief-audio-resumed]');
  const so = document.querySelector('[data-debrief-audio-start-over]');
  const now = document.querySelector('[data-debrief-audio-now]');
  const vis = (e) => { if (!e) return false; const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0 && getComputedStyle(e).display !== 'none'; };
  return {
    plateRight: pr.right, plateLeft: pr.left,
    sections: [...plate.querySelectorAll('.debrief-read__section')].map(sec => {
      const j = sec.querySelector('[data-debrief-jump]'), t = sec.querySelector('.debrief-read__toggle');
      const jb = j ? j.getBoundingClientRect() : null, tb = t.getBoundingClientRect();
      return {i: Number(sec.dataset.debriefSection), current: sec.getAttribute('aria-current'),
              jump: j ? {w: jb.width, h: jb.height, right: jb.right, left: jb.left, top: jb.top, label: j.getAttribute('aria-label'),
                         tag: j.tagName} : null,
              toggle: {right: tb.right, left: tb.left, w: tb.width, h: tb.height}};
    }),
    t: a ? a.currentTime : null, paused: a ? a.paused : null, dur: a ? a.duration : null, src: a ? a.src : null,
    title: md ? md.title : null, artist: md ? md.artist : null,
    handlers: Object.fromEntries(Object.entries(window.__ms || {}).map(([k, v]) => [k, typeof v])),
    now: now && vis(now) ? now.textContent : null,
    resumed: rs && vis(rs) ? {text: rs.textContent, btnH: so ? so.getBoundingClientRect().height : null,
                             btnW: so ? so.getBoundingClientRect().width : null} : null,
    mediaInDom: document.querySelectorAll('audio, video').length,
    stored: Object.fromEntries(Object.entries(localStorage).filter(([k]) => k.startsWith('lifeos.audio.pos.'))),
  };
}"""


def plain_md(s: str) -> str:
    return md_inline(str(s))["plain"]


def chapters_problems(item, seconds: float) -> list:
    """What is wrong with a payload's `audio_sections` against the contract (docs/16): one entry per section,
    index = position, the first 0, never backwards, all inside the audio, a timing label from the two. An item
    with nothing to judge is itself a problem (rule 10)."""
    if not item or not item.get("sections"):
        return ["the guard walked no debrief"]
    secs, n = item.get("audio_sections"), len(item["sections"])
    out = []
    if item.get("audio_section_timing") not in CHAPTER_LABELS:
        out.append(f"timing {item.get('audio_section_timing')!r} is not one of {CHAPTER_LABELS}")
    if not isinstance(secs, list) or len(secs) != n:
        return out + [f"{None if secs is None else len(secs)} starts for {n} sections"]
    prev = 0.0
    for i, e in enumerate(secs):
        v = e.get("start_s") if isinstance(e, dict) else None
        if not isinstance(e, dict) or e.get("index") != i or isinstance(v, bool) or not isinstance(v, (int, float)):
            out.append(f"entry {i} is not {{index, start_s}}")
            continue
        if (i == 0 and v != 0) or v < prev or v >= seconds:
            out.append(f"start {i} = {v} is not from 0, rising, inside {seconds:.0f} s")
        prev = max(prev, v)
    return out


def jump_problems(dom, item) -> list:
    """The 'Play from here' controls: one per section, 44 px, named, on the heading's row inside the plate."""
    if dom is None or not item:
        return ["the guard walked no reading view"]
    out = []
    secs = dom["sections"]
    if len(secs) != len(item["sections"]):
        out.append(f"{len(secs)} sections drawn for {len(item['sections'])}")
    for sec, payload in zip(secs, item["sections"]):
        j = sec["jump"]
        if j is None:
            out.append(f"section {sec['i']} has no 'Play from here'")
            continue
        if j["w"] < AUDIO_MIN_PX or j["h"] < AUDIO_MIN_PX:
            out.append(f"section {sec['i']}: the control is {j['w']:.0f}x{j['h']:.0f} px, under {AUDIO_MIN_PX}")
        if j["label"] != f"Play from here: {plain_md(payload['heading'])}":
            out.append(f"section {sec['i']}: the control is named {j['label']!r}")
        if j["tag"] != "BUTTON":
            out.append(f"section {sec['i']}: the control is a <{j['tag'].lower()}>")
        if j["right"] > dom["plateRight"] + 0.5 or j["left"] < sec["toggle"]["right"] - 1:
            out.append(f"section {sec['i']}: the control is not on the heading's row inside the plate")
    return out


def save_cadence_problems(writes, played_s: float, last_saved_s: float) -> list:
    """Position saves while playing (`writes` = [[ms, seconds], ...]): none closer than 4.5 s of wall time (the
    contract is "at most every 5 s"), at least two over this much audio, and the stored position never more than
    5.6 s behind the playhead (so a killed page loses little)."""
    out = []
    if len(writes) < 2:
        out.append(f"only {len(writes)} save(s) in {played_s:.1f} s of audio")
    gaps = [b[0] - a[0] for a, b in zip(writes, writes[1:])]
    if any(g < 4500 for g in gaps):
        out.append(f"saved too often: gaps {[round(g) for g in gaps]} ms")
    if played_s - last_saved_s > 5.6:
        out.append(f"the stored position is {played_s - last_saved_s:.1f} s behind the playhead")
    return out


def at_problems(t, want: float, *, slack=(-0.5, 2.5)) -> list:
    """The playhead is where it was told to be, to within what a seek and a short wait allow."""
    if t is None:
        return ["no audio element"]
    if not (want + slack[0] <= t <= want + slack[1]):
        return [f"the playhead is at {t:.2f} s, expected {want:.2f} s (allowed {want + slack[0]:.2f}..{want + slack[1]:.2f})"]
    return []


def current_problems(dom, want) -> list:
    """Exactly one section is marked aria-current and it is `want` (None: none is)."""
    marked = [s["i"] for s in dom["sections"] if s["current"] == "true"]
    if want is None:
        return [f"sections {marked} are marked current with nothing playing"] if marked else []
    return [] if marked == [want] else [f"sections {marked} are marked current, expected [{want}]"]


def assert_audio_chapters(page, profile: str, goto, ctx_browser) -> None:
    """W-52 on the `debrief-audio` profile: the payload's section starts, the 'Play from here' controls, what is
    marked and shown while playing, the lock-screen controls, and resuming after a reload. Every claim is a
    measurement of the page against the payload; each guard is planted (rule 10)."""
    label = f"W-52 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.evaluate("() => localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    seen(page, ".debrief__section")
    page.wait_for_timeout(300)
    served = page.evaluate("() => (window.__lifeos_views || {}).debrief || null") or {}
    item = (served.get("results") or [None])[0]
    secs = item["sections"] if item else []
    starts = [e["start_s"] for e in (item or {}).get("audio_sections", [])]
    bad = chapters_problems(item, float(40))
    check(f"{label}: the payload carries one start per section from 0, rising, inside the audio, and says how "
          f"it made them ({len(starts)} starts, {item.get('audio_section_timing') if item else None})", not bad, "; ".join(bad))
    check("PLANT: a series that goes backwards, one entry short, with a bad label, or past the end is caught", all(
        chapters_problems({**item, **mut}, 40.0) for mut in (
            {"audio_sections": [{"index": i, "start_s": v} for i, v in enumerate(reversed(starts))]},
            {"audio_sections": item["audio_sections"][:-1]}, {"audio_section_timing": "exact"},
            {"audio_section_timing": None}, {"audio_sections": item["audio_sections"][:-1] + [{"index": len(starts) - 1, "start_s": 99}]},
            {"audio_sections": [{"index": 1, "start_s": 0}] + item["audio_sections"][1:]}))
          and chapters_problems(None, 40.0))

    # --- the reading view: one "Play from here" per section, 44 px, named ---------------------------
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(300)
    dom = page.evaluate(CHAPTERS_DOM_JS)
    probs = jump_problems(dom, item)
    check(f"{label}: every section heading has a 'Play from here' control, >= {AUDIO_MIN_PX} px, named for its section, "
          f"on the heading's row inside the plate (walked {len(secs)} sections)", not probs, "; ".join(probs))
    check(f"{label}: nothing is playing, nothing is marked current, no audio element exists yet, and no media element is in the DOM",
          dom["t"] is None and not current_problems(dom, None) and dom["mediaInDom"] == 0 and dom["now"] is None)
    plant = [{**s, "jump": {**s["jump"], "h": 30}} if k == 2 else s for k, s in enumerate(dom["sections"])]
    check("PLANT: a 30 px 'Play from here' is caught", any("under 44" in x for x in jump_problems({**dom, "sections": plant}, item)))
    plant = [{**s, "jump": None} if k == 1 else s for k, s in enumerate(dom["sections"])]
    check("PLANT: a section with no control is caught", any("has no 'Play from here'" in x for x in jump_problems({**dom, "sections": plant}, item)))
    plant = [{**s, "jump": {**s["jump"], "right": dom["plateRight"] + 20}} if k == 0 else s for k, s in enumerate(dom["sections"])]
    check("PLANT: a control hanging outside the plate is caught", any("inside the plate" in x for x in jump_problems({**dom, "sections": plant}, item)))
    plant = [{**s, "jump": {**s["jump"], "label": "Play"}} if k == 0 else s for k, s in enumerate(dom["sections"])]
    check("PLANT: a control that does not name its section is caught", any("is named" in x for x in jump_problems({**dom, "sections": plant}, item)))
    check("PLANT: a guard that walked no reading view is itself a failure", bool(jump_problems(None, item)))

    # --- only when the payload says so ------------------------------------------------------------
    cases = (("has_audio false", lambda r: {**r, "has_audio": False}),
             ("audio_sections empty", lambda r: {**r, "audio_sections": [], "audio_section_timing": None}),
             ("one start short", lambda r: {**r, "audio_sections": r["audio_sections"][:-1]}),
             ("a start going backwards", lambda r: {**r, "audio_sections": r["audio_sections"][:2] + [
                 {"index": 2, "start_s": 1.0}] + r["audio_sections"][3:]}),
             ("audio_sections missing", lambda r: {k: v for k, v in r.items() if k != "audio_sections"}))
    for name, fn in cases:
        h = rewrite_latest(page, lambda b, fn=fn: {**b, "results": [fn(b["results"][0])]})
        goto("today")
        seen(page, ".debrief__section")
        page.locator("[data-debrief-read-all]").click()
        seen(page, ".debrief-read__plate")
        page.wait_for_timeout(200)
        d = page.evaluate(CHAPTERS_DOM_JS)
        check(f"{label}: with {name} in flight no section draws a 'Play from here'",
              d is not None and all(s["jump"] is None for s in d["sections"]) and len(d["sections"]) == len(secs),
              json.dumps([s["jump"] for s in d["sections"]])[:160] if d else "no view")
        drop_rewrite(page, h)
    goto("today")
    seen(page, ".debrief__section")
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(200)

    # --- jump: press a section's control and the audio starts THERE ------------------------------------
    reads: list = []
    for k in (2, 3):
        page.locator(f'[data-debrief-jump="{k}"]').click()
        page.wait_for_timeout(900)
        d = page.evaluate(CHAPTERS_DOM_JS)
        reads.append(d)
        want = starts[k]
        pr = at_problems(d["t"], want)
        check(f"{label}: 'Play from here' on section {k + 1} starts the audio at its start ({want:.2f} s; the playhead is "
              f"{d['t']:.2f} s, playing: {not d['paused']})", not pr and d["paused"] is False and d["src"].find("/debrief/audio?") > 0,
              "; ".join(pr) + f" paused={d['paused']} src={d['src']}")
        cp = current_problems(d, k)
        check(f"{label}: while it plays, section {k + 1} alone is marked aria-current", not cp, "; ".join(cp))
        want_now = f"Section {k + 1} of {len(secs)} · {plain_md(secs[k]['heading'])}"
        check(f"{label}: the player names the section being heard ('{want_now}'), and the lock screen carries its heading",
              d["now"] is not None and re.sub(r"\s+", " ", d["now"]).strip() == want_now and d["title"] == plain_md(secs[k]["heading"]),
              json.dumps([d["now"], d["title"]]))
    same = page.evaluate("() => window.__lifeos_audio && window.__lifeos_audio.src")
    check(f"{label}: the second jump moved the SAME player (one voice, one element), it did not start another",
          same == reads[0]["src"] and reads[1]["t"] > starts[3] - 0.5 and reads[1]["mediaInDom"] == 0)
    check("PLANT: a playhead at the wrong second is caught", bool(at_problems(starts[2] + 6.0, starts[2]))
          and bool(at_problems(None, 1.0)))
    check("PLANT: two sections marked current, or the wrong one, or none is caught",
          bool(current_problems({"sections": [{"i": 0, "current": "true"}, {"i": 1, "current": "true"}]}, 0))
          and bool(current_problems({"sections": [{"i": 0, "current": "true"}, {"i": 1, "current": None}]}, 1))
          and bool(current_problems({"sections": [{"i": 0, "current": None}]}, 0))
          and bool(current_problems({"sections": [{"i": 0, "current": "true"}]}, None)))
    # pause, then jump: it plays from there
    page.locator("[data-debrief-audio-toggle]").click()
    page.wait_for_timeout(300)
    paused = page.evaluate(CHAPTERS_DOM_JS)
    page.locator('[data-debrief-jump="1"]').click()
    page.wait_for_timeout(900)
    d = page.evaluate(CHAPTERS_DOM_JS)
    check(f"{label}: a jump while paused plays from that section ({starts[1]:.2f} s; the playhead is {d['t']:.2f} s)",
          paused["paused"] is True and d["paused"] is False and not at_problems(d["t"], starts[1]), json.dumps([paused["paused"], d["paused"], d["t"]]))
    # the mark follows the playhead when the reader drags the seek bar
    dur = d["dur"]
    page.locator(".debrief-read [data-debrief-audio-seek]").fill(str(int(1000 * (starts[4] + 0.6) / dur)))
    page.wait_for_timeout(500)
    d = page.evaluate(CHAPTERS_DOM_JS)
    check(f"{label}: dragging the seek bar into the last section moves the mark to it (section 5, playhead {d['t']:.1f} s)",
          not current_problems(d, 4), "; ".join(current_problems(d, 4)))

    # --- lock screen / headset: previous and next are SECTIONS ---------------------------------------
    need = {"play", "pause", "seekto", "seekbackward", "seekforward", "previoustrack", "nexttrack"}
    have = {k for k, v in d["handlers"].items() if v == "function"}
    check(f"{label}: the lock-screen actions are registered: {sorted(need)}", need <= have, str(sorted(have)))
    check(f"{label}: the lock screen carries metadata: the section's heading as the title and the debrief's as the artist",
          d["title"] == plain_md(secs[4]["heading"]) and bool(d["artist"]) and "Catch-up" in d["artist"], json.dumps([d["title"], d["artist"]]))

    def press(name: str, arg=None):
        page.evaluate("([n, a]) => window.__ms[n](a)", [name, arg])
        page.wait_for_timeout(250)
        return page.evaluate(CHAPTERS_DOM_JS)

    page.evaluate("(t) => { window.__lifeos_audio.currentTime = t; }", starts[2] + 0.5)
    page.wait_for_timeout(300)
    n1 = press("nexttrack")
    check(f"{label}: 'next track' from section 3 goes to section 4 ({starts[3]:.2f} s; at {n1['t']:.2f} s)",
          not at_problems(n1["t"], starts[3], slack=(-0.5, 1.5)), json.dumps(n1["t"]))
    p1 = press("previoustrack")
    check(f"{label}: 'previous track' within 3 s of a section's start goes to the section before it ({starts[2]:.2f} s; at {p1['t']:.2f} s)",
          not at_problems(p1["t"], starts[2], slack=(-0.5, 1.5)), json.dumps(p1["t"]))
    page.evaluate("(t) => { window.__lifeos_audio.currentTime = t; }", starts[2] + 4.0)
    page.wait_for_timeout(300)
    p2 = press("previoustrack")
    check(f"{label}: 'previous track' more than 3 s into a section restarts that section ({starts[2]:.2f} s; at {p2['t']:.2f} s)",
          not at_problems(p2["t"], starts[2], slack=(-0.5, 1.5)), json.dumps(p2["t"]))
    page.evaluate("(t) => { window.__lifeos_audio.currentTime = t; }", starts[4] + 0.5)
    page.wait_for_timeout(300)
    n2 = press("nexttrack")
    check(f"{label}: 'next track' in the last section stays where it is (no section after it)",
          n2["t"] >= starts[4] - 0.5 and n2["t"] < starts[4] + 3.0, json.dumps(n2["t"]))
    s1 = press("seekto", {"seekTime": 6.0})
    check(f"{label}: 'seek to' goes to the second it names (6.0 s; at {s1['t']:.2f} s)", not at_problems(s1["t"], 6.0, slack=(-0.5, 1.5)))
    s2 = press("seekforward", {"seekOffset": 12})
    check(f"{label}: 'seek forward 12 s' moves it ~12 s on ({s1['t']:.2f} -> {s2['t']:.2f} s)",
          11.0 <= s2["t"] - s1["t"] <= 14.0, json.dumps([s1["t"], s2["t"]]))
    s3 = press("seekbackward", {"seekOffset": 5})
    check(f"{label}: 'seek back 5 s' moves it ~5 s back ({s2['t']:.2f} -> {s3['t']:.2f} s)",
          3.5 <= s2["t"] - s3["t"] <= 6.5, json.dumps([s2["t"], s3["t"]]))
    page.locator("[data-debrief-audio-toggle]").click()                # leave it quiet
    page.wait_for_timeout(200)

    # --- resume: position kept, saved at most every 5 s, resumed 3 s before ---------------------------
    key = AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}"

    def fresh(pos=None, raw=None) -> None:
        """Load Today with `pos` (or `raw`, or nothing) saved for the catch-up. The page being LEFT saves its own
        position as it goes (pagehide), so the value is set after arriving and the page reloaded: a page with no
        audio element saves nothing, so nothing overwrites it."""
        goto("today")
        seen(page, ".debrief__section")
        page.evaluate("([k, v, r]) => { localStorage.clear(); if (r) localStorage.setItem(k, r);"
                      " else if (v) localStorage.setItem(k, JSON.stringify(v)); }", [key, pos, raw])
        page.reload(wait_until="domcontentloaded")
        seen(page, ".debrief__section")
        page.wait_for_timeout(250)

    fresh()
    requests: list = []
    page.on("request", lambda r: requests.append(r.url) if "/debrief/audio" in r.url else None)
    check(f"{label}: a page that loads with no saved position fetches no audio and plays nothing (until it is pressed)",
          requests == [] and page.evaluate("() => window.__lifeos_audio || null") is None)
    page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    page.wait_for_function("() => window.__lifeos_audio && window.__lifeos_audio.currentTime > 12.5", timeout=20000)
    writes = page.evaluate("() => window.__pos_writes")
    t_now = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999")
    stored = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}"))
    gaps = [b[0] - a[0] for a, b in zip(writes, writes[1:])]
    cadence = save_cadence_problems(writes, t_now, stored["t"])
    check(f"{label}: while it plays the position is saved at most every 5 s and at least that often "
          f"({len(writes)} writes in {t_now:.1f} s of audio, gaps {[round(g / 1000, 1) for g in gaps]} s, last saved {stored['t']:.1f} s)",
          not cadence, "; ".join(cadence))
    check("PLANT: a save every 0.8 s, a single save, and a stored position 9 s behind the playhead are each caught by the same predicate",
          any("too often" in x for x in save_cadence_problems([[0, 1], [800, 2], [1600, 3]], 12.6, 2.0))
          and any("only 1" in x for x in save_cadence_problems([[0, 1]], 12.6, 1.0))
          and any("behind" in x for x in save_cadence_problems([[0, 1], [5100, 6]], 15.0, 6.0)))
    # pause saves at once (so the stored value is the playhead, not the last 5 s tick), pagehide and visibilitychange too
    page.locator("[data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    page.wait_for_timeout(300)
    t_paused = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999")
    st = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}"))
    check(f"{label}: pausing saves the playhead at once ({t_paused:.1f} s paused; saved {st['t']:.1f} s)", abs(st["t"] - t_paused) <= 0.2, json.dumps(st))
    page.evaluate("() => { window.__lifeos_audio.currentTime = 31.3; }")
    page.wait_for_timeout(300)
    page.evaluate("() => { localStorage.clear(); window.dispatchEvent(new Event('pagehide')); }")
    st = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}") or "null")
    check(f"{label}: 'pagehide' saves the playhead (31.3 s)", st is not None and abs(st["t"] - 31.3) <= 0.3, json.dumps(st))
    page.evaluate("() => { window.__lifeos_audio.currentTime = 33.1; localStorage.clear(); }")
    page.wait_for_timeout(300)
    page.evaluate("""() => { Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});
                              document.dispatchEvent(new Event('visibilitychange')); }""")
    st = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}") or "null")
    check(f"{label}: the page being hidden ('visibilitychange') saves the playhead (33.1 s)", st is not None and abs(st["t"] - 33.1) <= 0.3, json.dumps(st))

    # reload mid-play, then press play: it resumes 3 s before where it was and says so
    page.evaluate("() => { delete document.visibilityState; }")
    fresh()
    page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    page.wait_for_function("() => window.__lifeos_audio && window.__lifeos_audio.currentTime > 9", timeout=20000)
    pre = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}"))
    requests.clear()
    page.reload(wait_until="domcontentloaded")
    seen(page, ".debrief__section")
    page.wait_for_timeout(500)
    saved = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}"))
    check(f"{label}: the position survived a reload in the middle of playing ({saved['t']:.1f} s saved; {pre['t']:.1f} s at the last tick before it)",
          saved["t"] >= pre["t"] - 0.1 and saved["t"] > 8, json.dumps([pre, saved]))
    check(f"{label}: after the reload nothing plays and nothing is fetched until play is pressed",
          page.evaluate("() => window.__lifeos_audio || null") is None and requests == [], json.dumps(requests))
    page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    page.wait_for_timeout(700)
    t_res = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999")
    want_res = saved["t"] - 3.0
    check(f"{label}: pressing play after the reload resumes 3 s BEFORE the saved position ({saved['t']:.1f} s saved -> "
          f"started at {t_res:.1f} s, expected ~{want_res:.1f} s)", -0.3 <= t_res - want_res <= 2.5, f"{t_res} vs {want_res}")
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(300)
    r = page.evaluate(CHAPTERS_DOM_JS)
    want_txt = f"Resumed at {int(saved['t']) // 60}:{int(saved['t']) % 60:02d}"
    check(f"{label}: the player says so ('{want_txt} · Start over'), and 'Start over' is a real 44 px button",
          r["resumed"] is not None and re.sub(r"\s+", " ", r["resumed"]["text"]).startswith(want_txt)
          and "Start over" in r["resumed"]["text"] and r["resumed"]["btnH"] >= AUDIO_MIN_PX and r["resumed"]["btnW"] >= AUDIO_MIN_PX,
          json.dumps(r["resumed"]))
    page.screenshot(path=os.path.join(SHOTS, "w52-read-resumed.png"))
    page.locator("[data-debrief-audio-start-over]").click()
    page.wait_for_timeout(500)
    r = page.evaluate(CHAPTERS_DOM_JS)
    st = json.loads(page.evaluate("(k) => localStorage.getItem(k)", AUDIO_POS_KEY + f"{item['debrief_date']}|{item['kind']}|{item['slot']}") or "null")
    check(f"{label}: 'Start over' goes back to the top ({r['t']:.1f} s), the 'Resumed' line goes, and the old position is forgotten "
          f"(saved now: {st['t'] if st else None} s)", r["t"] < 3.0 and r["resumed"] is None and (st is None or st["t"] < 3.0), json.dumps([r["t"], r["resumed"], st]))
    page.locator("[data-debrief-audio-toggle]").click()
    page.wait_for_timeout(200)

    # --- positions that must be ignored (each beside a control that is NOT ignored) ----------------------
    now_ms = int(FIXTURE_NOW.timestamp() * 1000)

    def start_with(pos: dict | None) -> tuple:
        fresh(pos)
        page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
        page.wait_for_timeout(700)
        t = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999")
        page.locator("[data-debrief-read-all]").click()
        seen(page, ".debrief-read__plate")
        page.wait_for_timeout(200)
        res = page.evaluate(CHAPTERS_DOM_JS)["resumed"]
        page.locator("[data-debrief-audio-toggle]").click()
        page.locator("[data-debrief-back]").click()
        seen(page, ".debrief__section")
        return t, res

    t, res = start_with({"t": 20.0, "at": now_ms - 1000, "dur": 40})
    check(f"{label}: control: a fresh position of 20.0 s is resumed (started at {t:.1f} s, 'Resumed' shown: {res is not None})",
          -0.3 <= t - 17.0 <= 2.5 and res is not None, f"{t} {res}")
    for name, pos in (("older than 7 days", {"t": 20.0, "at": now_ms - 8 * 86400 * 1000, "dur": 40}),
                      ("within 15 s of the end (30 of 40 s)", {"t": 30.0, "at": now_ms - 1000, "dur": 40}),
                      ("under 5 s in", {"t": 3.0, "at": now_ms - 1000, "dur": 40}),
                      ("dated in the future", {"t": 20.0, "at": now_ms + 3 * 86400 * 1000, "dur": 40}),
                      ("not a number", {"t": "soon", "at": now_ms, "dur": 40})):
        t, res = start_with(pos)
        check(f"{label}: a saved position {name} is ignored: it starts from the top (at {t:.1f} s), with no 'Resumed' line",
              t < 2.5 and res is None, f"{t} {res}")
    t, res = start_with(None)
    check(f"{label}: with nothing saved it starts from the top (at {t:.1f} s)", t < 2.5 and res is None)
    fresh(raw="{broken")
    page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    page.wait_for_timeout(600)
    check(f"{label}: a damaged saved value is ignored (it starts from the top and nothing breaks)",
          page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999") < 2.5)
    page.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()

    # --- another debrief's position is its own ----------------------------------------------------------
    fresh({"t": 20, "at": now_ms - 1000, "dur": 40})
    seen(page, ".debrief__earlier")
    page.locator(".debrief__earlier").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(300)
    page.locator("[data-debrief-audio-toggle]").click()
    page.wait_for_timeout(700)
    t_other = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : 9999")
    check(f"{label}: the morning report does not inherit the catch-up's saved position (it starts at {t_other:.1f} s, not ~17)",
          t_other < 2.5, str(t_other))
    page.locator("[data-debrief-audio-toggle]").click()

    # --- without localStorage the player still works -------------------------------------------------
    blocked = ctx_browser.new_page()
    errors: list = []
    blocked.on("pageerror", lambda e: errors.append(str(e)))
    blocked.add_init_script("Object.defineProperty(window, 'localStorage', {get() { throw new Error('storage is blocked'); }});")
    port = page.url.split(":")[2].split("/")[0]
    blocked.goto(url(int(port), "today"), wait_until="domcontentloaded")
    blocked.wait_for_selector(".debrief__section", timeout=8000)
    blocked.wait_for_timeout(300)
    blocked.locator(".debrief [data-debrief-audio-toggle], .debrief [data-debrief-audio] button").first.click()
    blocked.wait_for_timeout(1500)
    tb = blocked.evaluate("() => window.__lifeos_audio ? [window.__lifeos_audio.currentTime, window.__lifeos_audio.paused] : null")
    check(f"{label}: with localStorage blocked the player still plays ({tb}) and nothing throws ({errors})",
          tb is not None and tb[0] > 0.3 and tb[1] is False and not errors, json.dumps([tb, errors]))
    blocked.close()
    page.screenshot(path=os.path.join(SHOTS, "w52-today-card.png"))


def assert_w70_audio_polish(page, profile: str, goto) -> None:
    """W-70: Audio transport (-15s / +15s / speed), Listen focus mode,
    persistent floating mini-player, and floating glass dock."""
    label = f"W-70 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.wait_for_timeout(250)

    # Floating glass dock geometry: pill-shaped capsule, clear of viewport edges
    dock = page.evaluate("""() => {
      const b = document.querySelector('.tabbar');
      if (!b) return null;
      const r = b.getBoundingClientRect(), cs = getComputedStyle(b);
      return {w: r.width, h: r.height, left: r.left, right: innerWidth - r.right,
              radius: parseFloat(cs.borderTopLeftRadius) || 0, blur: cs.backdropFilter || cs.webkitBackdropFilter};
    }""")
    check(f"{label}: bottom navigation is a floating frosted-glass pill dock",
          dock is not None and dock["radius"] >= 24 and dock["left"] >= 16 and dock["right"] >= 16
          and "blur" in (dock["blur"] or ""), json.dumps(dock))

    # Mini-player stays hidden when idle
    mini_idle = page.evaluate("() => document.querySelector('#mini-player')?.hidden === true")
    check(f"{label}: floating mini-player is hidden while idle", mini_idle)

    # Open Debrief reading view and verify transport tools
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(300)

    tools = page.evaluate("""() => {
      const q = (s) => { const e = document.querySelector(s); if (!e) return null;
        const r = e.getBoundingClientRect(); return {w: r.width, h: r.height, text: e.textContent.trim()}; };
      return {back: q('[data-debrief-audio-back]'), fwd: q('[data-debrief-audio-fwd]'),
              rate: q('[data-debrief-audio-rate]'), read: q('[data-debrief-mode="read"]'),
              listen: q('[data-debrief-mode="listen"]')};
    }""")
    check(f"{label}: audio transport offers 44px -15s, +15s and speed controls plus Read/Listen switch",
          all(tools[k] and tools[k]["w"] >= 44 and tools[k]["h"] >= 44 for k in ("back", "fwd", "rate"))
          and tools["read"] is not None and tools["listen"] is not None, json.dumps(tools))

    # Start playback, test +15s / -15s skip and playback speed cycling + persistence
    page.locator(".debrief-read [data-debrief-audio-toggle]").click()
    page.wait_for_timeout(700)
    t0 = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : null")
    page.locator("[data-debrief-audio-fwd]").click()
    page.wait_for_timeout(200)
    t1 = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : null")
    page.locator("[data-debrief-audio-back]").click()
    page.wait_for_timeout(200)
    t2 = page.evaluate("() => window.__lifeos_audio ? window.__lifeos_audio.currentTime : null")
    check(f"{label}: +15s and -15s skip controls move audio.currentTime ({t0:.1f} -> {t1:.1f} -> {t2:.1f})",
          t0 is not None and t1 is not None and t2 is not None and (t1 - t0) >= 12.0 and (t1 - t2) >= 12.0,
          f"{t0} -> {t1} -> {t2}")

    # Speed cycle: 1x -> 1.25x -> 1.5x, applied to audio.playbackRate and persisted
    page.locator("[data-debrief-audio-rate]").click()
    page.wait_for_timeout(120)
    r1 = page.evaluate("() => ({rate: window.__lifeos_audio?.playbackRate, label: document.querySelector('[data-debrief-audio-rate]')?.textContent, saved: localStorage.getItem('lifeos.audio.rate')})")
    check(f"{label}: speed pill cycles to 1.25x, updates playbackRate and persists",
          r1["rate"] == 1.25 and r1["label"] == "1.25×" and r1["saved"] == "1.25", json.dumps(r1))
    # Reset back to 1x via Settings sheet to verify Settings sync
    page.locator("#settings-open").click()
    page.wait_for_timeout(250)
    page.locator('[data-settings-rate="1"]').click()
    page.wait_for_timeout(120)
    r2 = page.evaluate("() => ({rate: window.__lifeos_audio?.playbackRate, saved: localStorage.getItem('lifeos.audio.rate')})")
    check(f"{label}: Settings playback speed syncs directly with the active player",
          r2["rate"] == 1.0 and r2["saved"] == "1", json.dumps(r2))
    page.keyboard.press("Escape")
    page.wait_for_timeout(220)

    # Listen focus mode: active section full opacity, inactive sections dimmed, asks hidden
    page.locator('[data-debrief-mode="listen"]').click()
    page.wait_for_timeout(350)
    lm = page.evaluate("""() => {
      const p = document.querySelector('.debrief-read__plate');
      const secs = [...document.querySelectorAll('.debrief-read__section')].map(s => ({
        cur: s.getAttribute('aria-current') === 'true',
        op: parseFloat(getComputedStyle(s).opacity),
      }));
      return {mode: p?.dataset.mode, playing: p?.dataset.playing, secs};
    }""")
    check(f"{label}: Listen mode highlights the playing section at opacity 1 and softly dims others",
          lm["mode"] == "listen" and lm["playing"] == "true"
          and any(s["cur"] and s["op"] >= 0.95 for s in lm["secs"])
          and any((not s["cur"]) and s["op"] < 0.65 for s in lm["secs"]), json.dumps(lm))
    page.screenshot(path=os.path.join(SHOTS, "w70-listen-mode.png"))

    # Persistent floating mini-player when navigating away from Debrief while playing
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__section")
    page.wait_for_timeout(300)
    mp = page.evaluate("""() => {
      const m = document.querySelector('#mini-player');
      if (!m) return null;
      const b = m.querySelector('[data-mini-toggle]');
      const c = m.querySelector('[data-mini-stop]');
      return {hidden: m.hidden, state: m.dataset.state,
              title: m.querySelector('.mini-player__title')?.textContent || '',
              btnH: b ? b.getBoundingClientRect().height : 0,
              closeH: c ? c.getBoundingClientRect().height : 0};
    }""")
    check(f"{label}: floating mini-player appears on Today while playing with 44px controls",
          mp is not None and mp["hidden"] is False and mp["state"] == "playing"
          and bool(mp["title"]) and mp["btnH"] >= 44 and mp["closeH"] >= 44, json.dumps(mp))
    page.screenshot(path=os.path.join(SHOTS, "w70-today-miniplayer.png"))

    # Tapping mini-player title returns to Debrief and hides mini-player
    page.locator("[data-mini-open]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(200)
    check(f"{label}: tapping mini-player returns to Debrief and hides the mini-player",
          page.evaluate("() => document.querySelector('#mini-player')?.hidden === true"))

    # Navigate back to Today and Stop via mini-player
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__section")
    page.wait_for_timeout(200)
    page.locator("[data-mini-stop]").click()
    page.wait_for_timeout(200)
    stopped = page.evaluate("() => ({hidden: document.querySelector('#mini-player')?.hidden, audio: window.__lifeos_audio})")
    check(f"{label}: mini-player stop closes playback and hides the bar",
          stopped["hidden"] is True and stopped["audio"] is None, json.dumps(stopped))


def assert_w71_archive_calendar(page, profile: str, goto) -> None:
    """W-71: 30-day Debrief Archive drawer (GET /debrief/list) and swipeable
    'Up next' Calendar module (GET /calendar) with inline cross-reference jump."""
    label = f"W-71 {profile}"
    goto("today")
    seen(page, ".cal-list")
    page.wait_for_timeout(250)

    # Scroll the Today deck to bring 'Up next' into view and capture pixels
    page.evaluate("""() => {
      const m = document.querySelector('#app-main');
      const d = document.querySelector('.deck');
      if (m && d) { m.scrollTop = d.offsetTop - 80; d.scrollLeft = d.scrollWidth; }
    }""")
    page.wait_for_timeout(300)
    page.screenshot(path=os.path.join(SHOTS, "w71-today-deck.png"))

    # Tapping a calendar block with crossref_count > 0 opens the /crossref bottom sheet
    xref_btn = page.locator("[data-cal-crossref='9102']")
    check(f"{label}: Up next calendar module renders linked block with 44px touch target",
          xref_btn.count() == 1 and (xref_btn.bounding_box() or {}).get("height", 0) >= 44)
    xref_btn.click()
    page.wait_for_timeout(450)
    sheet_txt = page.locator("#settings-sheet").inner_text()
    check(f"{label}: tapping linked calendar event opens Cross-references sheet for Block with ALICE",
          page.locator("#settings-sheet").is_visible()
          and "Cross-references" in sheet_txt and "Block with ALICE" in sheet_txt
          and "EXPERIMENTAL" in sheet_txt, sheet_txt[:200])
    page.keyboard.press("Escape")
    page.wait_for_timeout(250)

    # Open Debrief reading view -> open 30-day History drawer
    page.evaluate("() => { const m = document.querySelector('#app-main'); if (m) m.scrollTop = 0; }")
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(250)
    hbtn = page.locator("[data-debrief-history]")
    check(f"{label}: Debrief reading view offers a 44px History button",
          hbtn.count() == 1 and (hbtn.bounding_box() or {}).get("height", 0) >= 44)
    hbtn.click()
    page.wait_for_selector("[data-history-item]", timeout=8000)
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w71-debrief-history.png"))
    hist_info = page.evaluate("""() => ({
      title: document.querySelector('#sheet-title')?.textContent?.trim(),
      days: document.querySelectorAll('[data-history-day]').length,
      items: document.querySelectorAll('[data-history-item]').length,
      audioBadges: document.querySelectorAll('.history-item__audio').length,
      yesterday: document.querySelector('[data-history-date="2026-11-02"]')?.dataset?.historyItem || null,
    })""")
    check(f"{label}: History sheet groups archived debriefs by day with audio badges",
          hist_info["title"] == "Past debriefs" and hist_info["days"] >= 2
          and hist_info["items"] >= 4 and hist_info["audioBadges"] >= 1
          and hist_info["yesterday"] is not None, json.dumps(hist_info))

    # Tapping yesterday's debrief in History loads it into the reading view
    page.locator('[data-history-date="2026-11-02"]').first.click()
    page.wait_for_timeout(500)
    loaded = page.evaluate("""() => ({
      sheetOpen: document.querySelector('#settings-sheet')?.classList.contains('is-open'),
      title: document.querySelector('.debrief-read .debrief__title')?.textContent?.trim(),
      served: (window.__lifeos_views || {}).debrief_earlier?.results?.[0]?.debrief_date || null,
    })""")
    check(f"{label}: selecting an archived debrief closes the sheet and opens that day's debrief",
          not loaded["sheetOpen"] and loaded["served"] == "2026-11-02"
          and "Nov 2" in (loaded["title"] or ""), json.dumps(loaded))

    # Also verify Settings -> Past debriefs entry point
    page.locator("#settings-open").click()
    page.wait_for_timeout(250)
    page.locator("[data-settings-history]").click()
    page.wait_for_selector("[data-history-item]", timeout=8000)
    check(f"{label}: Settings -> Past debriefs opens the archive drawer",
          page.locator("#sheet-title").inner_text().strip() == "Past debriefs")
    page.keyboard.press("Escape")
    page.wait_for_timeout(220)


def assert_w72_join_voice(page, profile: str, goto) -> None:
    """W-72: Conversational 'Join' button & push-to-talk / typed Q&A sheet (POST /debrief/join)."""
    label = f"W-72 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.locator("[data-debrief-read-all]").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(250)

    # Start playback so we prove Join pauses it and captures the paused section context
    page.locator(".debrief-read [data-debrief-audio-toggle]").click()
    page.wait_for_timeout(500)
    playing_before = page.evaluate("() => !!(window.__lifeos_audio && !window.__lifeos_audio.paused)")

    jbtn = page.locator("[data-debrief-join]")
    check(f"{label}: Debrief view offers a 44px Join button",
          jbtn.count() == 1 and (jbtn.bounding_box() or {}).get("height", 0) >= 44)
    jbtn.click()
    page.wait_for_selector("[data-join-mic]", timeout=8000)
    page.wait_for_timeout(250)

    paused_on_join = page.evaluate("() => !!(window.__lifeos_audio && window.__lifeos_audio.paused)")
    ctx_txt = page.locator("[data-join-context]").inner_text().strip()
    check(f"{label}: tapping Join pauses debrief playback and shows the paused section context",
          playing_before and paused_on_join and "Paused at" in ctx_txt
          and page.locator("#sheet-title").inner_text().strip() == "Join briefing",
          f"before={playing_before} paused={paused_on_join} ctx={ctx_txt!r}")

    # Submit a grounded follow-up question via the Join sheet (W-97: text renders BEFORE decoupled TTS finishes)
    seen_join_req = []
    def spy_join(route):
        try:
            seen_join_req.append(json.loads(route.request.post_data or "{}"))
        except Exception:
            pass
        route.continue_()
    page.route("**/debrief/join", spy_join)
    page.locator("[data-join-input]").fill("What needs my attention tonight?")
    page.locator("[data-join-send]").click()
    page.wait_for_selector('[data-join-turn="assistant"]', timeout=8000)
    page.wait_for_selector('[data-join-replay]', timeout=8000)
    page.unroute("**/debrief/join", spy_join)
    page.wait_for_timeout(200)
    page.screenshot(path=os.path.join(SHOTS, "w72-join-sheet.png"))

    check(f"W-97 {profile}: Join decouples text (speak=false, spoken_style=true) from voice synthesis",
          bool(seen_join_req) and seen_join_req[-1].get("speak") is False and seen_join_req[-1].get("spoken_style") is True,
          json.dumps(seen_join_req[-1] if seen_join_req else {}))

    reply = page.evaluate("""() => ({
      user: document.querySelector('[data-join-turn="user"]')?.textContent?.trim() || '',
      assistant: document.querySelector('[data-join-turn="assistant"] .join-msg__text')?.textContent?.trim() || '',
      replay: document.querySelectorAll('[data-join-replay]').length,
      resume: document.querySelectorAll('[data-join-resume]').length,
      micH: document.querySelector('[data-join-mic]')?.getBoundingClientRect()?.height || 0,
    })""")
    check(f"{label}: Join returns grounded reply with Replay and Resume controls and >=44px mic button",
          reply["user"] == "What needs my attention tonight?"
          and "BOB" in reply["assistant"] and reply["replay"] == 1
          and reply["resume"] == 1 and reply["micH"] >= 44, json.dumps(reply))

    # Tapping Resume debrief closes Join and resumes debrief audio
    page.locator("[data-join-resume]").click()
    page.wait_for_timeout(350)
    resumed = page.evaluate("""() => ({
      sheetOpen: document.querySelector('#settings-sheet')?.classList.contains('is-open'),
      playing: !!(window.__lifeos_audio && !window.__lifeos_audio.paused),
    })""")
    check(f"{label}: Resume debrief closes Join and resumes playback cleanly",
          not resumed["sheetOpen"] and resumed["playing"], json.dumps(resumed))
    page.locator(".debrief-read [data-debrief-audio-toggle]").click()
    page.wait_for_timeout(150)

    # W-75: Join voice picker in Settings + 1-tap confirmed action inside Join
    page.locator("#settings-open").click()
    page.wait_for_selector('[data-settings-voice="Ryan"]', timeout=4000)
    voice_count = page.locator("[data-settings-voice]").count()
    page.locator('[data-settings-voice="Ryan"]').click()
    page.wait_for_timeout(180)
    page.screenshot(path=os.path.join(SHOTS, "w75-settings-voice.png"))
    saved_voice = page.evaluate("() => localStorage.getItem('lifeos.join.voice')")
    check(f"W-75 {profile}: Settings Join voice picker offers 6 voices and persists selection ('Ryan')",
          voice_count == 6 and saved_voice == "Ryan", f"count={voice_count} saved={saved_voice!r}")
    page.locator(".btn--close").click()
    page.wait_for_timeout(200)

    page.locator("[data-debrief-join]").click()
    page.wait_for_selector("[data-join-input]", timeout=4000)
    voice_lbl = page.locator("[data-join-speak]").inner_text().strip()
    page.locator("[data-join-input]").fill("Please dismiss that waiting item")
    page.locator("[data-join-send]").click()
    page.wait_for_selector('[data-join-action="dismiss"]', timeout=8000)
    page.wait_for_timeout(220)
    page.screenshot(path=os.path.join(SHOTS, "w75-join-action.png"))
    act_h = (page.locator('[data-join-action="dismiss"]').bounding_box() or {}).get("height", 0)
    page.locator('[data-join-action="dismiss"]').click()
    page.wait_for_selector('[data-join-action="dismiss"][data-join-action-done="true"]', timeout=4000)
    done_txt = page.locator('[data-join-action="dismiss"]').inner_text().strip()
    check(f"W-75 {profile}: Join uses selected voice ('Voice: Ryan') and confirms 44px proposed action in one tap",
          voice_lbl == "Voice: Ryan" and act_h >= 44 and "Confirmed" in done_txt,
          f"voice={voice_lbl!r} h={act_h} done={done_txt!r}")
    page.locator(".join-done").click()
    page.wait_for_timeout(180)
    page.evaluate("() => localStorage.removeItem('lifeos.join.voice')")

    # W-99: In-app Feedback -> zero-PII draft (with optional follow-up) -> Kaneo backlog queue
    page.locator("#settings-open").click()
    page.wait_for_selector("[data-settings-feedback]", timeout=4000)
    fb_row_h = (page.locator("[data-settings-feedback]").bounding_box() or {}).get("height", 0)
    page.locator("[data-settings-feedback]").click()
    page.wait_for_selector("[data-fb-input]", timeout=4000)
    check(f"W-99 {profile}: Settings offers >=44px Send feedback row opening the Feedback sheet",
          fb_row_h >= 44 and page.locator("#sheet-title").inner_text().strip() == "Send feedback",
          f"h={fb_row_h}")
    page.locator('[data-fb-cat="idea"]').click()
    page.locator("[data-fb-input]").fill("Make a vague quick action for alice@example.com")
    page.locator("[data-fb-draft-btn]").click()
    page.wait_for_selector("[data-fb-draft-card]", timeout=6000)
    page.wait_for_timeout(200)
    page.screenshot(path=os.path.join(SHOTS, "w99-feedback-draft.png"))
    draft_title = page.locator("[data-fb-draft-title]").input_value()
    has_pii_note = page.locator("[data-fb-pii-note]").count() == 1
    has_followups = page.locator("[data-fb-followups]").count() == 1
    submit_h = (page.locator("[data-fb-submit-btn]").bounding_box() or {}).get("height", 0)
    check(f"W-99 {profile}: Draft scrubs email, shows optional follow-up + >=44px Queue anyway button",
          draft_title.startswith("[lifeos] ") and "alice@example.com" not in draft_title
          and has_pii_note and has_followups and submit_h >= 44,
          f"title={draft_title!r} pii={has_pii_note} fu={has_followups} h={submit_h}")
    page.locator("[data-fb-submit-btn]").click()
    page.wait_for_selector("[data-fb-submitted]", timeout=6000)
    page.wait_for_timeout(200)
    page.screenshot(path=os.path.join(SHOTS, "w99-feedback-queued.png"))
    sub_txt = page.locator("[data-fb-submitted]").inner_text()
    check(f"W-99 {profile}: Queueing feedback shows Queued PRJ ticket badge and recent list",
          "Queued · PRJ-" in sub_txt and page.locator("[data-fb-recent-item]").count() >= 1, sub_txt[:160])
    page.locator(".join-done").click()
    page.wait_for_timeout(180)


def assert_w73_mail_search_mini_join(page, profile: str, goto) -> None:
    """W-73: 3rd Mail module + Email detail sheet with Join handoff, 1-tap Join mic on
    floating mini-player, and local Search across Records."""
    label = f"W-73 {profile}"
    goto("today")
    seen(page, ".mail-row")
    page.wait_for_timeout(250)

    # Scroll deck to Mail module and tap first email to open Email detail sheet
    page.evaluate("""() => {
      const m = document.querySelector('#app-main');
      const d = document.querySelector('.deck');
      if (m && d) { m.scrollTop = d.offsetTop - 80; d.scrollLeft = d.scrollWidth; }
    }""")
    page.wait_for_timeout(250)
    mail_btn = page.locator("[data-mail-item]").first
    check(f"{label}: Mail module renders tappable 44px email rows",
          mail_btn.count() == 1 and (mail_btn.bounding_box() or {}).get("height", 0) >= 44)
    mail_btn.click()
    page.wait_for_selector("[data-mail-detail]", timeout=8000)
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w73-mail-sheet.png"))
    ms_txt = page.locator("#settings-sheet").inner_text()
    check(f"{label}: Email detail sheet shows sender, subject, body, and Ask Join handoff",
          page.locator("#sheet-title").inner_text().strip() == "Email"
          and "ALICE" in ms_txt and "Ask Join about this" in ms_txt, ms_txt[:200])

    # Tapping Ask Join about this hands off into Join briefing with pre-filled prompt
    page.locator("[data-mail-ask-join]").click()
    page.wait_for_selector("[data-join-input]", timeout=8000)
    draft = page.locator("[data-join-input]").input_value()
    check(f"{label}: Ask Join about this opens Join briefing with email prompt pre-filled",
          page.locator("#sheet-title").inner_text().strip() == "Join briefing"
          and "ALICE" in draft, repr(draft))
    page.keyboard.press("Escape")
    page.wait_for_timeout(220)

    # Floating mini-player carries 1-tap Join mic button when listening away from Debrief
    page.evaluate("() => { const m = document.querySelector('#app-main'); if (m) m.scrollTop = 0; }")
    page.locator(".debrief [data-debrief-audio-toggle]").click()
    page.wait_for_timeout(450)
    page.locator("[data-tab='records']").click()
    page.wait_for_selector("[data-records-search]", timeout=8000)
    page.wait_for_timeout(250)
    mjoin = page.locator("[data-mini-join]")
    check(f"{label}: floating mini-player exposes a 44px 1-tap Join mic button on Records",
          mjoin.count() == 1 and mjoin.is_visible()
          and (mjoin.bounding_box() or {}).get("height", 0) >= 44)
    mjoin.click()
    page.wait_for_selector("[data-join-mic]", timeout=8000)
    check(f"{label}: tapping mini-player Join mic pauses audio and opens Join briefing",
          page.locator("#sheet-title").inner_text().strip() == "Join briefing")
    page.keyboard.press("Escape")
    page.wait_for_timeout(220)
    page.locator("[data-mini-stop]").click()
    page.wait_for_timeout(150)

    # Local search inside Records across debriefs, mail, and calendar
    page.locator("[data-records-search]").fill("dentist")
    page.locator("[data-records-search-go]").click()
    page.wait_for_selector("[data-search-hit]", timeout=8000)
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w73-records-search.png"))
    s_info = page.evaluate("""() => ({
      hits: document.querySelectorAll('[data-search-hit]').length,
      debriefHits: document.querySelectorAll('[data-search-kind="debrief"]').length,
      filters: document.querySelectorAll('[data-search-source]').length,
      text: document.querySelector('[data-search-results]')?.innerText || '',
    })""")
    check(f"{label}: Records search returns grounded debrief & event hits with source filters",
          s_info["hits"] >= 2 and s_info["debriefHits"] >= 1 and s_info["filters"] >= 5
          and "dentist" in s_info["text"].lower(), json.dumps(s_info)[:220])
    page.locator("[data-records-search-clear]").click()
    page.wait_for_timeout(200)
    check(f"{label}: clearing search restores the Records tabs cleanly",
          page.locator(".segmented--records").count() == 1)

    # W-76: Family Ledger & Household Hub sub-tab inside Records
    page.locator('[data-records-tab="ledger"]').click()
    page.wait_for_selector(".ledger-card", timeout=8000)
    page.wait_for_timeout(250)
    open_cards = page.locator(".ledger-card").count()
    page.screenshot(path=os.path.join(SHOTS, "w76-records-ledger.png"))
    page.locator('[data-ledger-kind="all"]').click()
    page.wait_for_timeout(300)
    all_cards = page.locator(".ledger-card").count()
    page.locator('[data-ledger-ask="9801"]').click()
    page.wait_for_selector("[data-join-input]", timeout=4000)
    prefill = page.locator("[data-join-input]").input_value()
    page.locator(".join-done").click()
    page.wait_for_timeout(200)
    check(f"W-76 {profile}: Records Ledger sub-tab shows open loops (2), All filter (3), and Ask Join handoff",
          open_cards == 2 and all_cards == 3 and "soccer" in prefill.lower(),
          f"open={open_cards} all={all_cards} prefill={prefill!r}")
    page.locator('[data-records-tab="queue"]').click()
    page.wait_for_timeout(180)

    # W-74: Weather displays °F by default (4.1°C -> 39°F), switches cleanly to °C in Settings,
    # and Mail module wraps long subjects cleanly with zero horizontal overflow.
    goto("today")
    seen(page, ".mail-row")
    page.wait_for_timeout(200)
    t_f = page.locator(".weather__temp").first.inner_text().strip()
    check(f"{label}: W-74 Weather converts 4.1°C to 39°F by default", t_f == "39°F", repr(t_f))
    page.locator("#settings-open").click()
    page.wait_for_timeout(220)
    page.locator('[data-settings-temp="C"]').click()
    page.wait_for_timeout(150)
    t_c = page.locator(".weather__temp").first.inner_text().strip()
    check(f"{label}: W-74 Settings °C toggle switches Weather to 4°C", t_c == "4°C", repr(t_c))
    page.locator('[data-settings-temp="F"]').click()
    page.wait_for_timeout(150)
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)

    page.evaluate("""() => {
      const m = document.querySelector('#app-main');
      const d = document.querySelector('.deck');
      if (m && d) { m.scrollTop = d.offsetTop - 80; d.scrollLeft = d.scrollWidth; }
    }""")
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w74-mail-wrapped.png"))
    wrap_info = page.evaluate("""() => {
      const mod = document.querySelectorAll('.today .module')[2];
      const t = mod && mod.querySelector('.mail-row .cal-row__title');
      if (!mod || !t) return null;
      const cs = getComputedStyle(t);
      return {ws: cs.whiteSpace, ow: cs.overflowWrap, lines: Math.round(t.getBoundingClientRect().height / (parseFloat(cs.lineHeight) || 18)),
              modOverflow: mod.scrollWidth - mod.clientWidth, text: t.textContent.trim()};
    }""")
    check(f"{label}: W-74 Mail card wraps long subjects cleanly with zero module overflow",
          wrap_info is not None and wrap_info["ws"] == "normal" and wrap_info["ow"] == "anywhere"
          and wrap_info["lines"] >= 2 and wrap_info["modOverflow"] <= 1, json.dumps(wrap_info))


def assert_w84_person_prep(page, profile: str, goto) -> None:
    """W-84: Relationship & event prep sheet in text + local audio, accessible from Settings and Calendar."""
    label = f"W-84 {profile}"
    goto("today")
    page.wait_for_timeout(200)

    # 1. Open Settings -> "Prep for someone"
    page.locator("#settings-open").click()
    page.wait_for_selector("[data-settings-prep]", timeout=8000)
    prep_row = page.locator("[data-settings-prep]")
    check(f"{label}: Settings offers 44px 'Prep for someone' entry",
          prep_row.count() == 1 and (prep_row.bounding_box() or {}).get("height", 0) >= 44)
    prep_row.click()
    page.wait_for_selector("[data-prep-input]", timeout=8000)
    check(f"{label}: Prep sheet opens with input, depth selector, and voice trigger",
          page.locator("#sheet-title").inner_text().strip() == "Prep brief"
          and page.locator("[data-prep-depth]").count() == 3
          and page.locator("[data-prep-mic]").count() == 1)

    # 2. Submit typed query "Prep me for ALICE" while holding the /prep route to prove:
    #    (a) top progress card with safe-to-close reassurance appears immediately,
    #    (b) closing sheet keeps prepping in background and shows floating #prep-dock ("Prepping"),
    #    (c) releasing /prep flips #prep-dock to "Prep ready" with a 44px Open button.
    held_prep = []
    def hold_prep(route):
        held_prep.append(route)
    page.route("**/prep", hold_prep)
    page.locator("[data-prep-input]").fill("Prep me for ALICE")
    page.locator("[data-prep-submit]").click()
    page.wait_for_selector("[data-prep-progress]", timeout=8000)
    page.wait_for_timeout(150)
    page.screenshot(path=os.path.join(SHOTS, "w85-prep-progress.png"))
    prog_txt = page.locator("[data-prep-progress]").inner_text()
    check(f"{label}: in-flight Prep shows top progress card with safe-to-close reassurance and 44px hide button",
          "safe to close" in prog_txt.lower() and (page.locator("[data-prep-hide-bg]").bounding_box() or {}).get("height", 0) >= 44,
          prog_txt[:180])

    # Close sheet while running -> floating #prep-dock shows live "Prepping..." status
    page.locator("[data-prep-hide-bg]").click()
    page.wait_for_selector("[data-prep-dock-view]", timeout=8000)
    page.wait_for_timeout(150)
    busy_dock_txt = page.locator("#prep-dock").inner_text()
    check(f"{label}: closing sheet keeps prepping in background with floating 'Prepping' dock",
          "Prepping" in busy_dock_txt and "ALICE" in busy_dock_txt, busy_dock_txt[:140])

    # Release the held /prep request -> dock flips to "Prep ready" with 44px Open button
    for r in held_prep:
        r.continue_()
    page.unroute("**/prep", hold_prep)
    page.wait_for_selector("[data-prep-dock-ready-open]", timeout=8000)
    page.wait_for_timeout(200)
    page.screenshot(path=os.path.join(SHOTS, "w85-prep-dock.png"))
    dock_txt = page.locator("#prep-dock").inner_text()
    check(f"{label}: completing in background flips floating dock to 'Prep ready' with 44px Open",
          "Prep ready" in dock_txt and "ALICE" in dock_txt
          and (page.locator("[data-prep-dock-ready-open]").bounding_box() or {}).get("height", 0) >= 44,
          dock_txt[:160])

    # Tap Open on the floating dock -> finished brief appears right at top of sheet with Play brief + New prep
    page.locator("[data-prep-dock-ready-open]").click()
    page.wait_for_selector("[data-prep-result]", timeout=8000)
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w84-prep-sheet.png"))
    info = page.evaluate("""() => {
      const sheet = document.querySelector('#settings-sheet');
      const play = document.querySelector('[data-prep-play]');
      const secs = document.querySelectorAll('.prep-card');
      return {
        target: document.querySelector('[data-prep-target]')?.textContent || '',
        secCount: secs.length,
        hasAudio: !!document.querySelector('[data-prep-audio]'),
        playH: play ? play.getBoundingClientRect().height : 0,
        overflowX: sheet ? (sheet.scrollWidth > sheet.clientWidth + 2) : true,
        text: document.querySelector('[data-prep-result]')?.innerText || '',
      };
    }""")
    check(f"{label}: Prep brief renders ALICE relationship sections, audio controls (>=44px), and no horizontal overflow",
          "ALICE" in info["target"] and info["secCount"] >= 4 and info["hasAudio"]
          and info["playH"] >= 44 and not info["overflowX"]
          and "Deeper questions to ask" in info["text"], json.dumps(info)[:240])

    # 3. Tap "New prep", switch to Deep dive, and re-run to verify long-form audio metadata renders cleanly
    page.locator("[data-prep-new-toggle]").click()
    page.wait_for_selector('[data-prep-depth="deep"]', timeout=8000)
    page.locator('[data-prep-depth="deep"]').click()
    page.locator("[data-prep-submit]").click()
    page.wait_for_selector("[data-prep-result]", timeout=8000)
    page.wait_for_timeout(300)
    deep_txt = page.locator("[data-prep-result]").inner_text()
    check(f"{label}: Deep dive mode switches prep to Deep dive + long-form audio",
          "Deep dive" in deep_txt and "long-form" in deep_txt, deep_txt[:220])
    page.keyboard.press("Escape")
    page.wait_for_timeout(220)

    # 4. W-86: Records -> Prep sub-tab shows saved server-side prep briefs with Audio badge + zero overflow
    page.locator("[data-tab='records']").click()
    page.wait_for_selector('[data-records-tab="prep"]', timeout=8000)
    page.locator('[data-records-tab="prep"]').click()
    page.wait_for_selector("[data-prep-hub-job]", timeout=8000)
    page.wait_for_timeout(250)
    page.screenshot(path=os.path.join(SHOTS, "w86-records-prep.png"))
    hub_info = page.evaluate("""() => ({
      cards: document.querySelectorAll('[data-prep-hub-job]').length,
      overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      text: document.querySelector('[data-screen="prep"]')?.innerText || '',
    })""")
    check(f"{label}: W-86 Records -> Prep hub lists saved server-side prep briefs with Audio badge and no overflow",
          hub_info["cards"] >= 1 and not hub_info["overflowX"]
          and "ALICE" in hub_info["text"] and "Audio" in hub_info["text"], json.dumps(hub_info)[:220])
    goto("today")
    page.wait_for_timeout(200)

    # 5. Calendar -> Crossref -> "Prep for this" handoff works cleanly
    page.evaluate("""() => {
      const m = document.querySelector('#app-main');
      const d = document.querySelector('.deck');
      if (m && d) { m.scrollTop = d.offsetTop - 80; d.scrollLeft = 280; }
    }""")
    page.wait_for_timeout(200)
    cal_btn = page.locator("[data-cal-crossref]").first
    if cal_btn.count() == 1:
        cal_btn.click()
        page.wait_for_selector("[data-crossref-prep]", timeout=8000)
        page.locator("[data-crossref-prep]").click()
        page.wait_for_selector("[data-prep-result]", timeout=8000)
        check(f"{label}: Calendar crossref 'Prep for this' hands off directly to Prep brief",
              page.locator("#sheet-title").inner_text().strip() == "Prep brief"
              and page.locator("[data-prep-result]").count() == 1)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)


def hook_guard_ok(src: str) -> bool:
    m = re.search(r"function debriefAudioControl\(([^)]*)\)\s*\{\s*if \(([^)]*)\) return null;", src)
    return bool(m) and "item.has_audio !== true" in m.group(2)


def assert_no_audio_and_earlier(page, profile: str, goto) -> None:
    """The `live` profile: today's catch-up has NO audio (Hermes deleted it, nothing rendered yet), so the
    card draws no control and makes no media element; the earlier-today morning report DOES, and its
    reading view shows the full control."""
    label = f"W-48 {profile}"
    goto("today")
    seen(page, ".debrief__section")
    page.wait_for_timeout(250)
    served = page.evaluate("() => (window.__lifeos_views || {}).debrief || null") or {}
    item = (served.get("results") or [None])[0]
    card = page.evaluate(AUDIO_DOM_JS, ".debrief")
    check(f"{label}: a catch-up with no audio (has_audio {item.get('has_audio') if item else None!r}) has NO play control "
          "on the card and no media element anywhere",
          item is not None and item.get("has_audio") is False and not audio_control_problems(card, item, "card")
          and card["n"] == 0 and card["media"] is None, "; ".join(audio_control_problems(card, item, "card")))
    page.locator(".debrief__earlier").click()
    seen(page, ".debrief-read__plate")
    page.wait_for_timeout(500)
    early = (page.evaluate("() => (window.__lifeos_views || {}).debrief_earlier || null") or {})
    e_item = (early.get("results") or [None])[0]
    read = page.evaluate(AUDIO_DOM_JS, ".debrief-read")
    probs = audio_control_problems(read, e_item, "read")
    check(f"{label}: the earlier-today morning report (has_audio true) shows the full control in the reading view",
          e_item is not None and e_item["kind"] == "morning" and e_item.get("has_audio") is True and not probs
          and read["n"] == 1, "; ".join(probs))
    page.locator("[data-debrief-back]").click()
    seen(page, ".debrief__section")


def run_debrief_states() -> None:
    """The two states the `live` profile is not: only the morning report (`debrief-morning`) and none of
    today's (`debrief-missing`, which serves yesterday's with the payload's own note). Each runs on its
    own fixture, so the sweep does not pay for two more full profiles."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                  is_mobile=True, has_touch=True)
        ctx.add_init_script(FROZEN_CLOCK_JS)
        ctx.add_init_script(AUDIO_HOOKS_JS)
        for prof in ("debrief-morning", "debrief-missing", "debrief-audio"):
            port = free_port()
            srv = start_fixture(prof, port)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def goto(tab, wait=".app-main > *", _page=page, _port=port):
                _page.goto(url(_port, tab), wait_until="domcontentloaded")
                _page.wait_for_selector(wait, timeout=8000)
                _page.wait_for_timeout(320)

            try:
                print(f"\n=== W-46 state: {prof} ===")
                label = f"W-46 {prof}"
                if prof == "debrief-morning":
                    dom = assert_debrief_card(page, prof, goto, want="morning_only")
                    served = dom["served"] or {}
                    item = (served.get("results") or [{}])[0]
                    check(f"{label}: the morning report leads (the catch-up has not arrived, and is not overdue)",
                          item.get("kind") == "morning" and item.get("is_today") is True
                          and served.get("missing_today") == [], json.dumps(served)[:160])
                    check(f"{label}: header is 'Morning report · <weekday>' (no time of day)",
                          re.fullmatch(r"Morning report · [A-Z][a-z]+day", dom["title"] or "") is not None, str(dom["title"]))
                    check(f"{label}: 9 sections, Hermes' own headings as given - the card keeps the emoji; the payload keeps 'MIssion'",
                          len(item["sections"]) == 9 and any("MIssion" in x["heading"] for x in item["sections"])
                          and dom["headings"][2].startswith("\U0001F4C5") and dom["headings"][0].startswith("\U0001F4D6"),
                          str(dom["headings"]))
                    check(f"{label}: nothing earlier today, so no 'earlier today' link",
                          dom["earlier"] == [] and served.get("earlier_today") == [])
                    check(f"{label}: no notes on a clean day", dom["notes"] == [], str(dom["notes"]))
                    audio = page.evaluate(AUDIO_DOM_JS, ".debrief")
                    check(f"W-48 {prof}: has_audio is on the wire, so the card draws its one play control (the morning report's "
                          f"own ogg), and the card is still under {CARD_MAX_H} px ({dom['cardH']})",
                          item.get("has_audio") is True and not audio_control_problems(audio, item, "card")
                          and not card_height_problem(dom),
                          f"{audio_control_problems(audio, item, 'card')}")
                    # W-50: with the 44 px play button in the row, "+ 5 more sections" and "Read it all" stay one line
                    assert_bar_one_line(page, label, want_more=True, want_play=True, plant=True)
                    # the long unbroken token lives in the reading view now (W-49: Today shows no section text):
                    # shown whole, wrapped, never widening the view
                    page.locator("[data-debrief-read-all]").click()
                    seen(page, ".debrief-read__plate")
                    page.wait_for_timeout(250)
                    wrap = page.evaluate("""(tok) => { const r = document.querySelector('.debrief-read'), m = document.querySelector('#app-main');
                      const bad = [r, ...r.querySelectorAll('*')].filter(e => e.scrollWidth > e.clientWidth + 1)
                        .map(e => e.tagName + '.' + String(e.className).split(' ')[0]);
                      return {bad, viewW: r.getBoundingClientRect().width, mainW: m.clientWidth,
                              hasToken: r.textContent.includes(tok), docOverflow: document.documentElement.scrollWidth > innerWidth}; }""",
                                         "tier/confidence/decided_at/pushed/is_silent/is_clearable/actions_json/device_id")
                    check(f"{label}: an unbroken 79-character token in the reading view wraps inside it",
                          wrap["hasToken"] and not wrap["bad"] and wrap["viewW"] <= wrap["mainW"] and not wrap["docOverflow"],
                          json.dumps(wrap))
                    # nine sections: the fourth row must bring ITS section to the top of the view, not just near it
                    page.locator("[data-debrief-back]").click()
                    seen(page, ".debrief__row")
                    page.wait_for_timeout(200)
                    page.locator(".debrief__row").nth(3).click()
                    seen(page, ".debrief-read__plate")
                    page.wait_for_timeout(500)
                    m9 = page.evaluate(DEBRIEF_FOCUS_JS, 3)
                    check(f"W-49 {prof}: with nine sections the fourth row puts its section at the top of the reading view "
                          f"(top {m9['top'] if m9 else None} px, not at the page's end)",
                          not focus_problems(m9, 3) and m9 is not None and not m9["atEnd"] and -1 <= m9["top"] <= 20,
                          json.dumps(m9))
                elif prof == "debrief-audio":
                    assert_debrief_audio(page, prof, goto)
                    assert_w70_audio_polish(page, prof, goto)
                    assert_w71_archive_calendar(page, prof, goto)
                    assert_w72_join_voice(page, prof, goto)
                    assert_w73_mail_search_mini_join(page, prof, goto)
                    assert_w84_person_prep(page, prof, goto)
                else:
                    dom = assert_debrief_card(page, prof, goto, want="missing")
                    served = dom["served"] or {}
                    item = (served.get("results") or [{}])[0]
                    notes = {n["kind"]: n["text"] for n in dom["notes"]}
                    check(f"{label}: what is served is NOT today's ({item.get('debrief_date')} vs {served.get('today')})",
                          item.get("is_today") is False and item.get("debrief_date") != served.get("today")
                          and served.get("status") == "partial", json.dumps(served)[:160])
                    check(f"{label}: the header carries the old debrief's own date, not a bare weekday",
                          old_date(item) in (dom["title"] or "") and not dressed_as_today(dom["title"]),
                          str(dom["title"]))
                    check("PLANT: a header that shows only a weekday over an old debrief fails the 'dressed as today' predicate",
                          dressed_as_today("Catch-up · Monday, 2:55 pm") and not dressed_as_today(dom["title"]))
                    check(f"{label}: a sentence says it is the last debrief and from when (from debrief_date)",
                          old_date(item) in notes.get("old", "") and "last debrief" in notes.get("old", ""),
                          str(dom["notes"]))
                    want_notes = [m["note"] for m in served["missing_today"]]
                    got_missing = [n["text"] for n in dom["notes"] if n["kind"] == "missing"]
                    check(f"{label}: the payload's own missing-note shows, verbatim: {want_notes}",
                          len(want_notes) >= 1 and got_missing == want_notes, str(got_missing))
                    h = rewrite_latest(page, lambda b: {**b, "missing_today": []})
                    goto("today")
                    seen(page, ".debrief__section")
                    check("PLANT: with missing_today emptied in flight the missing-note is gone (it is the payload's, not ours)",
                          [n for n in page.evaluate(DEBRIEF_DOM_JS)["notes"] if n["kind"] == "missing"] == [])
                    drop_rewrite(page, h)
                    h = rewrite_latest(page, lambda b: {**b, "results": [{**b["results"][0], "is_today": True}]})
                    goto("today")
                    seen(page, ".debrief__section")
                    lied = page.evaluate(DEBRIEF_DOM_JS)
                    check("PLANT: a payload that lies is_today: true makes the client show a bare weekday, and the guard sees it",
                          dressed_as_today(lied["title"]) and lied["isToday"] == "true", str(lied["title"]))
                    drop_rewrite(page, h)
                    check(f"{label}: nothing earlier today to link to", dom["earlier"] == [])
                    # the reading view says the same words
                    goto("today")
                    seen(page, ".debrief__section")
                    page.locator("[data-debrief-read-all]").click()
                    seen(page, ".debrief-read__plate")
                    page.wait_for_timeout(200)
                    read = page.evaluate(DEBRIEF_READ_JS, None)
                    rdom = page.evaluate("() => [...document.querySelectorAll('.debrief__note')].map(e => e.textContent)")
                    check(f"{label}: the reading view also shows the old date and the missing-note",
                          read is not None and old_date(item) in (read["title"] or "")
                          and any(n in rdom for n in want_notes), f"{read['title'] if read else None} {rdom}")
                check(f"{label}: no script error", errors == [], str(errors[:2]))
            finally:
                page.close()
                srv.kill()
        browser.close()


# ---------------------------------------------------------------------------
# W-53 — what a debrief asks of the reader: "Asked of you (n)", answers, marks in the text
# ---------------------------------------------------------------------------
#
# The expectation is the payload the SERVER holds (`GET /debrief/latest` fetched by the harness, never the
# client's local state) read by code that is not app.js's: the list from `asks[]`, the state of each ask from
# its `answer`, each mark from the ask's `quote` (md_inline of it, Python), the text of every section from
# md_ref of the payload's own Markdown. So a click is judged by what the server then says, and a mark by the
# words it should cover. Each predicate is shown able to fail (rule 10): a broken COPY of the measurement
# must be named by it.

ASK_LABELS = ["Done", "Not yet", "Discuss"]
ASK_STATE_WORDS = {"done": "Done", "not_yet": "Not yet", "wrong": "Marked wrong"}
BASELINE_JSON = os.path.join(HERE, "baseline.json")

ASKS_DOM_JS = """() => {
  const plate = document.querySelector('.debrief-read__plate'), main = document.querySelector('#app-main');
  const btn = (b) => ({label: b.textContent, h: Math.round(b.getBoundingClientRect().height),
                       w: Math.round(b.getBoundingClientRect().width), disabled: b.disabled,
                       kind: b.dataset.askAction || (b.dataset.askUndo !== undefined ? 'undo'
                             : b.dataset.askNoteSave !== undefined ? 'save'
                             : b.dataset.askNoteCancel !== undefined ? 'cancel' : '?')});
  const items = [...document.querySelectorAll('.debrief-ask')].map(li => ({
    id: li.dataset.askId, state: li.dataset.askState,
    prompt: li.querySelector('.debrief-ask__prompt').textContent,
    quote: li.querySelector('.debrief-ask__quote') ? li.querySelector('.debrief-ask__quote').textContent : null,
    quoteH: li.querySelector('.debrief-ask__quote') ? Math.round(li.querySelector('.debrief-ask__quote').getBoundingClientRect().height) : null,
    quoteLH: li.querySelector('.debrief-ask__quote') ? parseFloat(getComputedStyle(li.querySelector('.debrief-ask__quote')).lineHeight) : null,
    quoteClamp: li.querySelector('.debrief-ask__quote') ? getComputedStyle(li.querySelector('.debrief-ask__quote')).webkitLineClamp : null,
    quoteCut: li.querySelector('.debrief-ask__quote') ? li.querySelector('.debrief-ask__quote').scrollHeight > li.querySelector('.debrief-ask__quote').clientHeight + 1 : null,
    buttons: [...li.querySelectorAll('button')].map(btn),
    chip: (li.querySelector('.debrief-ask__chip') || {}).textContent || null,
    noteText: (li.querySelector('.debrief-ask__notetext') || {}).textContent || null,
    error: (li.querySelector('[data-ask-error]') || {}).textContent || null,
    field: li.querySelector('textarea') ? {max: li.querySelector('textarea').getAttribute('maxlength'),
                                           h: Math.round(li.querySelector('textarea').getBoundingClientRect().height)} : null,
    top: li.getBoundingClientRect().top - main.getBoundingClientRect().top,
  }));
  const sections = [...document.querySelectorAll('.debrief-read__section')].map(s => {
    const body = s.querySelector('.debrief__text');
    return {i: Number(s.dataset.debriefSection), text: body.textContent, unmarked: Number(body.dataset.askUnmarked || 0)};
  });
  const tg = document.querySelector('[data-asks-toggle]');
  return {
    toggle: tg ? {tag: tg.tagName, text: tg.textContent, expanded: tg.getAttribute('aria-expanded'),
                  h: Math.round(tg.getBoundingClientRect().height), w: Math.round(tg.getBoundingClientRect().width),
                  controls: tg.getAttribute('aria-controls'), listId: (document.querySelector('[data-asks-list]') || {}).id || null} : null,
    title: (document.querySelector('[data-asks-title]') || {}).textContent || null,
    answered: (document.querySelector('[data-asks-answered]') || {}).textContent || '',
    answeredHidden: !!(document.querySelector('[data-asks-answered]') || {}).hidden,
    order: plate ? [...plate.children].map(e => e.className.split(' ')[0]) : [],
    items, sections,
    marks: [...document.querySelectorAll('.ask-mark')].map(a => ({
      id: a.dataset.askMark, text: a.textContent, href: a.getAttribute('href'), tag: a.tagName, state: a.dataset.askState,
      section: Number((a.closest('.debrief-read__section') || {dataset: {debriefSection: -1}}).dataset.debriefSection)})),
    none: (document.querySelector('[data-asks-none]') || {}).dataset ? document.querySelector('[data-asks-none]').dataset.asksNone : null,
    noneText: (document.querySelector('[data-asks-none]') || {}).textContent || null,
    imgs: document.querySelectorAll('.debrief-read img, .debrief-read script').length,
    xss: !!window.__XSS,
    active: document.activeElement ? document.activeElement.id : null,
    scrollTop: main.scrollTop,
  };
}"""


def ws(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


ASK_SHOWN_FIRST = 3
_ASK_EDGE = " \t\n\"'“”‘’.,;:!?…—–-"


def ask_same(a: str, b: str) -> bool:
    """Prompt and quote are one thing when they match ignoring case, whitespace, Markdown marks, quote marks and
    the punctuation round the ends. Written here, apart from app.js's `askSameText`."""
    def key(x):
        x = re.sub(r"[*_`]", "", str(x))
        return re.sub(r"\s+", " ", x).strip().lower().strip(_ASK_EDGE)
    return key(a) == key(b)


def asks_order(asks: list) -> list:
    """The asks as the list orders them: unanswered first, then answered, each in the debrief's own order."""
    return [a["id"] for a in asks if not a.get("answer")] + [a["id"] for a in asks if a.get("answer")]


def asks_list_problems(m: dict, item: dict, *, min_asks: int = 3, expanded: bool = False, order=None, shown=None) -> list:
    """What is wrong with the 'Asked of you' list, judged against the SERVER's asks (docs/16). `order` is the
    frozen order the page drew (default: the served asks sorted unanswered-first); `shown` the ids that should be
    listed (default: the first three of `order`, or all of it when `expanded`)."""
    asks = item.get("asks") or []
    out = []
    if len(asks) < min_asks:
        out.append(f"the guard walked only {len(asks)} asks")
    want_answered = sum(1 for a in asks if a.get("answer"))
    if m["title"] != f"Asked of you ({len(asks)})":
        out.append(f"title {m['title']!r}, expected 'Asked of you ({len(asks)})'")
    first = [c for c in m["order"] if c not in ("debrief-read__head", "state")]
    if first[:1] != ["debrief-asks"]:
        out.append(f"the list is not the first block under the header: {m['order']}")
    order = order or asks_order(asks)
    want_ids = shown if shown is not None else (order if expanded else order[:ASK_SHOWN_FIRST])
    want_ids = [i for i in order if i in set(want_ids)]
    if [i["id"] for i in m["items"]] != want_ids:
        out.append(f"items {[i['id'] for i in m['items']]} are not the {len(want_ids)} the list should show {want_ids}"
                   f" (unanswered before answered, {'all' if expanded else 'the first three'})")
        return out
    tg = m["toggle"]
    if len(asks) > ASK_SHOWN_FIRST:
        want_label = "Show fewer" if expanded else f"Show all {len(asks)}"
        if tg is None:
            out.append("no 'Show all' toggle for a list longer than three")
        else:
            if tg["tag"] != "BUTTON" or tg["h"] < 44 or tg["w"] < 44:
                out.append(f"the toggle is <{tg['tag']}> {tg['w']}x{tg['h']}, not a 44 px button")
            if tg["text"] != want_label or tg["expanded"] != str(expanded).lower():
                out.append(f"the toggle says {tg['text']!r} / aria-expanded {tg['expanded']!r}, expected {want_label!r} / {str(expanded).lower()!r}")
            if not tg["controls"] or tg["controls"] != tg["listId"]:
                out.append("the toggle's aria-controls is not the list")
    elif tg is not None:
        out.append(f"a toggle on a list of only {len(asks)}")
    want_text = f"{want_answered} of {len(asks)} answered" if want_answered else ""
    if m["answered"] != want_text or m["answeredHidden"] != (not want_answered):
        out.append(f"answered count shows {m['answered']!r} (hidden {m['answeredHidden']}), expected {want_text!r}")
    by_id = {a["id"]: a for a in asks}
    for it in m["items"]:
        a = by_id[it["id"]]
        tag = a["id"]
        if it["prompt"] != a["prompt"]:
            out.append(f"{tag}: prompt {it['prompt']!r} is not the payload's")
        same = ask_same(a["prompt"], a["quote"])
        if same and it["quote"] is not None:
            out.append(f"{tag}: the quote is shown under a prompt that says the same thing")
        if not same:
            if it["quote"] != "“" + md_inline(a["quote"])["plain"] + "”":
                out.append(f"{tag}: the quoted sentence {it['quote']!r} is not the payload's quote")
            elif it["quoteH"] > it["quoteLH"] * 1.4 or it["quoteClamp"] != "1":
                out.append(f"{tag}: the quote is {it['quoteH']} px tall for a {it['quoteLH']:.0f} px line (clamp {it['quoteClamp']}), not one line")
        ans = a.get("answer")
        want_state = ans["state"] if ans else "open"
        if it["state"] != want_state:
            out.append(f"{tag}: state {it['state']!r}, the server says {want_state!r}")
        kinds = [b["kind"] for b in it["buttons"]]
        if ans:
            if it["chip"] != ASK_STATE_WORDS[ans["state"]]:
                out.append(f"{tag}: answered state shows {it['chip']!r}")
            if (ans.get("note") or None) != (it["noteText"] or None):
                out.append(f"{tag}: the note shows {it['noteText']!r}, the server holds {ans.get('note')!r}")
            if kinds != ["undo"]:
                out.append(f"{tag}: an answered ask should offer exactly Undo, has {kinds}")
        elif it["field"] is None:
            if [b["label"] for b in it["buttons"]] != ASK_LABELS or kinds != ["done", "not_yet", "discuss"]:
                out.append(f"{tag}: controls {[b['label'] for b in it['buttons']]} are not {ASK_LABELS}")
        for b in it["buttons"]:
            if b["h"] < 44 or b["w"] < 44:
                out.append(f"{tag}: the {b['kind']} control is {b['w']}x{b['h']} px, under 44")
    return out


def asks_mark_problems(m: dict, item: dict, sections: list) -> list:
    """Each served quote is marked in ITS section, as a link to its list item, covering exactly its words;
    and the marks changed no text anywhere (every section reads as md_ref says)."""
    out = []
    asks = item.get("asks") or []
    if not m["marks"]:
        out.append("walked no marks at all")
    for a in asks:
        mine = [x for x in m["marks"] if x["id"] == a["id"]]
        if not mine:
            out.append(f"{a['id']}: the quote is not marked in the text")
            continue
        covered = squash("".join(x["text"] for x in mine))
        if covered != squash(md_inline(a["quote"])["plain"]):
            out.append(f"{a['id']}: the mark covers {covered!r}, not the quote's words")
        for x in mine:
            if x["tag"] != "A" or x["href"] != f"#ask-{a['id']}":
                out.append(f"{a['id']}: a mark is <{x['tag']}> to {x['href']!r}, not a link to its list item")
            if x["section"] != a["section_index"]:
                out.append(f"{a['id']}: marked in section {x['section']}, its quote is in {a['section_index']}")
            want = (a.get("answer") or {}).get("state", "open")
            if x["state"] != want:
                out.append(f"{a['id']}: the mark says {x['state']!r}, the server says {want!r}")
    if len(m["sections"]) != len(sections):
        out.append(f"{len(m['sections'])} sections drawn for {len(sections)} served")
    for s in m["sections"]:
        if s["i"] < len(sections) and ws(s["text"]) != ws(md_ref(sections[s["i"]]["text"])["text"]):
            out.append(f"section {s['i']}: the marks changed its text")
        if s["unmarked"]:
            out.append(f"section {s['i']}: {s['unmarked']} quote(s) could not be found in the rendered text")
    if m["imgs"] or m["xss"]:
        out.append(f"markup from the payload became an element ({m['imgs']}) or ran (xss={m['xss']})")
    return out


def asks_card_problems(dom: dict, item: dict, answered=None) -> list:
    """Today's card says '<n> asks · <m> answered' on the SAME line as when it arrived, and keeps its
    measured height (baseline.json) -- so nothing below it moves. `answered` overrides the count taken from each
    ask's own `answer` (W-56: an ask answered by its earlier twin counts too, and the caller says how many)."""
    asks = item.get("asks") or []
    n = len(asks)
    answered = sum(1 for a in asks if a.get("answer")) if answered is None else answered
    out = []
    if n < 3:
        out.append(f"the guard walked only {n} asks")
    clock = expected_arrived(item).split(" · ")[0]
    want = f"{clock} · {n} {'ask' if n == 1 else 'asks'} · {answered} answered"
    if dom["arrived"] != want:
        out.append(f"the line says {dom['arrived']!r}, expected {want!r}")
    with open(BASELINE_JSON, encoding="utf-8") as fh:
        base_h = json.load(fh)["layout"]["debriefHeight"]
    if dom["cardH"] is None or abs(dom["cardH"] - base_h) > 0.5:
        out.append(f"the card is {dom['cardH']} px tall, baseline.json measured {base_h}")
    if card_height_problem(dom):
        out.append(card_height_problem(dom))
    return out


def asks_block_source(src: str) -> str:
    """The text of app.js between the W-53 banner and the reading view's own comment."""
    a = src.index("8c. Asked of you (W-53)")
    return src[a:src.index("The reading view (`?tab=debrief`)", a)]


def asks_source_problems(block: str) -> list:
    out = []
    if len(block) < 3000:
        out.append(f"the guard read only {len(block)} characters of the W-53 block")
    for bad in (".innerHTML", "insertAdjacentHTML", "outerHTML", "html:", "document.write", "eval(", "new Function"):
        if bad in block:
            out.append(f"the W-53 block uses {bad!r}: wire text must never be parsed as markup")
    return out


def fetch_latest(page) -> dict:
    """The server's own current answer, as the harness sees it (not the page's local state)."""
    return page.evaluate("async () => (await (await fetch('/debrief/latest')).json()).results[0]")


def ask_button_grounds(page) -> list:
    """For the first unanswered ask: each answer's label colour (computed) and the ground it sits on (the dominant
    colour of the button's own pixels), with the label's WCAG contrast and how much lighter the ground is than the
    old opaque `.btn` near-black (#1B1D22)."""
    out = []
    loc = page.locator('.debrief-ask[data-ask-state="open"]').first.locator("button[data-ask-action]")
    for i in range(loc.count()):
        b = loc.nth(i)
        path = os.path.join(SHOTS, ".ask-btn.png")
        b.screenshot(path=path)
        w, h, bpp, rows = decode_png(path)
        tally: dict = {}
        for row in rows:
            for x in range(w):
                k = (row[x * bpp] // 4 * 4, row[x * bpp + 1] // 4 * 4, row[x * bpp + 2] // 4 * 4)
                tally[k] = tally.get(k, 0) + 1
        bg = max(tally, key=tally.get)
        fg = tuple(int(v) for v in re.findall(r"\d+", b.evaluate("e => getComputedStyle(e).color"))[:3])
        out.append({"label": b.text_content(), "fg": fg, "bg": bg, "ratio": _wcag(fg, bg), "vs_black": _wcag(bg, (27, 29, 34))})
    return out


def ask_button_contrast_problems(grounds: list) -> list:
    out = []
    if len(grounds) < 3:
        out.append(f"the guard measured only {len(grounds)} answer buttons")
    for g in grounds:
        if g["ratio"] < 4.5:
            out.append(f"{g['label']}: the label is {g['ratio']:.2f}:1 on rgb{g['bg']}, under 4.5:1")
        if g["vs_black"] < 1.5:
            out.append(f"{g['label']}: rgb{g['bg']} is not lighter than the old near-black #1B1D22 ({g['vs_black']:.2f}x)")
    return out


def twelve_asks(item: dict, answers: dict) -> list:
    """Twelve synthetic asks over the fixture catch-up's own plain sentences (every quote verbatim in its section,
    one a whole paragraph so it must be clipped to a line), a third of them with a prompt that only repeats the
    quote in other case, spacing and punctuation. `answers` is id -> answer, so a stubbed POST can change it."""
    secs = item["sections"]
    long0 = re.search(r"A second paragraph, .*? is real\.", secs[0]["text"]).group(0)
    long4 = re.search(r"A second paragraph, .*? is real\.", secs[4]["text"]).group(0)
    plan = [(0, "Synthetic text for Welcome."), (0, "ALICE and BOB appear here,"), (0, "and only here."), (0, long0),
            (4, "Synthetic text for Recap."), (4, "ALICE and BOB appear here,"), (4, "and only here."), (4, long4),
            (3, "Pickup: 3:15"), (3, "Activity: swimming"), (3, "Note: _bring the goggles_"), (3, "Pickup: 4:00")]
    out = []
    for i, (si, quote) in enumerate(plan):
        assert quote in secs[si]["text"], (si, quote)
        prompt = ("“" + re.sub(r"[*_]", "", quote).upper().replace(" ", "  ").rstrip(".,:;") + "”") if i % 4 == 0 else f"Handle item {i}"
        aid = f"{0xa0 + i:016x}"
        out.append({"id": aid, "section_index": si, "quote": quote, "kind": "do", "prompt": prompt, "answer": answers.get(aid)})
    return out


def run_twelve_asks(page, goto, open_read, measure, errors) -> None:
    """A debrief with twelve asks (real ones average ten): three shown, 'Show all 12', unanswered before
    answered; answering never collapses the list or moves anything above it; a quote that only repeats the prompt
    is not shown; a longer quote is one line with an ellipsis."""
    answers = {f"{0xa0 + i:016x}": {"state": "done", "note": None, "answered_at_utc": "2026-11-03T21:00:00Z"} for i in (1, 5, 9)}
    handler = rewrite_latest(page, lambda b: {**b, "results": [{**b["results"][0], "asks_extracted": True,
                                                                "asks": twelve_asks(b["results"][0], answers)}]})

    def stub(route):
        body = json.loads(route.request.post_data)
        ans = None if body["state"] == "open" else {"state": body["state"], "note": body.get("note"),
                                                    "answered_at_utc": "2026-11-03T22:00:00Z"}
        if ans:
            answers[body["ask_id"]] = ans
        else:
            answers.pop(body["ask_id"], None)
        route.fulfill(status=200, content_type="application/json; charset=utf-8", body=json.dumps({
            "generated_at": "2026-11-03T22:40:11Z", "data_notes": [], "results": [{"ask_id": body["ask_id"], "answer": ans}],
            "ask_id": body["ask_id"], "state": body["state"], "already": False, "wrote": {"file": "answers.db", "table": "answer"}}))
    page.route(re.compile(r".*/debrief/ask"), stub)
    try:
        errors.clear()
        open_read()
        item = fetch_latest(page)
        order = asks_order(item["asks"])
        first_unanswered = [f"{0xa0 + i:016x}" for i in (0, 2, 3, 4, 6, 7, 8, 10, 11)]
        check("W-53 12 asks: unanswered before answered, each group in the debrief's own order",
              order == first_unanswered + [f"{0xa0 + i:016x}" for i in (1, 5, 9)], json.dumps(order)[:200])

        def judge12(label, m=None, **kw):
            m = m or measure()
            cur = fetch_latest(page)
            a, b = asks_list_problems(m, cur, **kw), asks_mark_problems(m, cur, cur["sections"])
            check(f"W-53 12 asks, {label}: the list, the toggle and the marks are the served asks'", not (a or b), "; ".join(a + b)[:500])
            return m

        m = judge12("collapsed", order=order)
        check("W-53 12 asks, collapsed: three asks and 'Show all 12'; the other nine are still marked in the text",
              len(m["items"]) == 3 and m["toggle"]["text"] == "Show all 12" and len({x["id"] for x in m["marks"]}) == 12,
              json.dumps(m["toggle"]))
        shown_quotes = [it for it in m["items"] if it["quote"] is not None]
        check("W-53 12 asks: a prompt that only repeats its quote (other case, spacing, stops, quote marks) shows no quote; "
              "a quote that adds something is one line, and a whole paragraph is clipped to it with an ellipsis",
              any(it["quote"] is None for it in m["items"]) and shown_quotes and all(it["quoteH"] <= it["quoteLH"] * 1.4 for it in shown_quotes)
              and any(it["quoteCut"] for it in shown_quotes), json.dumps([(it["quote"] is None, it["quoteH"], it["quoteCut"]) for it in m["items"]]))
        page.screenshot(path=os.path.join(SHOTS, "w53-read-12-collapsed.png"))
        # the list is short enough that the debrief's own text is near: the first section starts within the first screens
        geo = page.evaluate("""() => { const m = document.querySelector('#app-main'), s = document.querySelector('.debrief-read__section');
          return {sectionTop: s.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop}; }""")
        check(f"W-53 12 asks, collapsed: the debrief's own text starts {geo['sectionTop']:.0f} px down, not ~2,000 px (3 asks + the toggle)",
              geo["sectionTop"] < 1100, str(geo))

        def tops():
            return page.evaluate("""() => { const m = document.querySelector('#app-main');
              return {scroll: m.scrollTop, items: Object.fromEntries([...document.querySelectorAll('.debrief-ask')].map(e =>
                [e.dataset.askId, e.getBoundingClientRect().top]))}; }""")

        # answer the second shown ask without losing the place
        second = m["items"][1]["id"]
        page.locator(f'.debrief-ask[data-ask-id="{second}"]').scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        t0 = tops()
        page.locator(f'.debrief-ask[data-ask-id="{second}"] [data-ask-action="done"]').click()
        page.wait_for_selector(f'.debrief-ask[data-ask-id="{second}"][data-ask-state="done"]', timeout=4000)
        page.wait_for_timeout(200)
        t1 = tops()
        m2 = measure()
        kept = [i for i in t0["items"] if i in t1["items"] and t0["items"][i] <= t0["items"][second] + 1]
        check("W-53 12 asks: answering a shown ask does not collapse the list or move the page (same scroll, nothing above it moved), "
              "and the next unanswered ask the list was hiding appears BELOW the others",
              abs(t1["scroll"] - t0["scroll"]) <= 1 and all(abs(t1["items"][i] - t0["items"][i]) <= 1 for i in kept) and len(kept) >= 2
              and [i["id"] for i in m2["items"]] == order[:4] and m2["toggle"]["expanded"] == "false" and m2["toggle"]["text"] == "Show all 12",
              f"scroll {t0['scroll']}->{t1['scroll']} kept {len(kept)} items {[i['id'][-2:] for i in m2['items']]}")
        judge12("after answering one while collapsed", m2, order=order, shown=order[:4])

        # Show all 12 / Show fewer
        page.locator("[data-asks-toggle]").click()
        page.wait_for_function("() => document.querySelector('[data-asks-toggle]').getAttribute('aria-expanded') === 'true'")
        page.wait_for_timeout(200)
        m3 = judge12("expanded", expanded=True, order=order)
        check("W-53 12 asks, expanded: all twelve, in the frozen order (the answered one stays where it was), 'Show fewer'",
              len(m3["items"]) == 12 and m3["toggle"]["text"] == "Show fewer", json.dumps(m3["toggle"]))
        page.evaluate("() => { document.querySelector('#app-main').scrollTop = document.querySelector('[data-asks-list]').getBoundingClientRect().top "
                      "- document.querySelector('#app-main').getBoundingClientRect().top + document.querySelector('#app-main').scrollTop - 8; }")
        page.wait_for_timeout(250)
        page.screenshot(path=os.path.join(SHOTS, "w53-read-12-expanded.png"))
        # answering while expanded: still expanded, still twelve, nothing above moved
        far = m3["items"][6]["id"]
        page.locator(f'.debrief-ask[data-ask-id="{far}"]').scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        t0 = tops()
        page.locator(f'.debrief-ask[data-ask-id="{far}"] [data-ask-action="not_yet"]').click()
        page.wait_for_selector(f'.debrief-ask[data-ask-id="{far}"][data-ask-state="not_yet"]', timeout=4000)
        page.wait_for_timeout(200)
        t1 = tops()
        m4 = measure()
        kept = [i for i in t0["items"] if i in t1["items"] and t0["items"][i] <= t0["items"][far] + 1]
        check("W-53 12 asks: answering while expanded keeps all twelve, stays expanded and moves nothing above it",
              abs(t1["scroll"] - t0["scroll"]) <= 1 and all(abs(t1["items"][i] - t0["items"][i]) <= 1 for i in kept)
              and len(m4["items"]) == 12 and m4["toggle"]["expanded"] == "true", f"scroll {t0['scroll']}->{t1['scroll']}, {len(m4['items'])} items")
        judge12("after answering while expanded", m4, expanded=True, order=order)
        page.locator("[data-asks-toggle]").click()
        page.wait_for_function("() => document.querySelector('[data-asks-toggle]').getAttribute('aria-expanded') === 'false'")
        m5 = measure()
        check("W-53 12 asks: 'Show fewer' goes back to the three plus the one revealed, and the toggle says 'Show all 12'",
              [i["id"] for i in m5["items"]] == order[:4] and m5["toggle"]["text"] == "Show all 12", json.dumps(m5["toggle"]))
        # PLANT: the predicate for the new state is shown able to fail on this very measurement
        for what, needle, bad, kw in (
                ("a collapse that forgot the revealed ask", "should show", {**m5, "items": m5["items"][:3]}, {"order": order, "shown": order[:4]}),
                ("an expanded list with a stale 'Show all 12' label", "Show fewer", {**m3, "toggle": {**m3["toggle"], "text": "Show all 12"}}, {"expanded": True, "order": order}),
                ("an expanded list whose toggle says it is collapsed", "aria-expanded", {**m3, "toggle": {**m3["toggle"], "expanded": "false"}}, {"expanded": True, "order": order}),
                ("a toggle that does not control the list", "aria-controls", {**m3, "toggle": {**m3["toggle"], "controls": "other"}}, {"expanded": True, "order": order}),
                ("an answered ask moved to the end after answering (re-sorted under the thumb)", "should show",
                 {**m3, "items": m3["items"][:1] + m3["items"][2:] + m3["items"][1:2]}, {"expanded": True, "order": order}),
                ("a duplicate quote shown under a repeating prompt", "says the same",
                 {**m3, "items": [{**m3["items"][0], "quote": "“Synthetic text for Welcome.”"}] + m3["items"][1:]}, {"expanded": True, "order": order})):
            cur = fetch_latest(page)
            found = asks_list_problems(bad, cur, **kw)
            check(f"PLANT W-53 12 asks: {what} is caught", any(needle in x for x in found), "; ".join(found)[:200] or "no problem")
        check("W-53 12 asks: no script error", errors == [], str(errors[:2]))
    finally:
        page.unroute(re.compile(r".*/debrief/ask"), stub)
        drop_rewrite(page, handler)


ASKS_AUDIO_JS = """() => {
  const plate = document.querySelector('.debrief-read__plate');
  if (!plate) return null;
  const a = window.__lifeos_audio || null;
  const squash = (t) => t.replace(/\\s+/g, ' ').trim();
  const marks = [...plate.querySelectorAll('.ask-mark')].map(m => ({
    id: m.dataset.askMark, text: squash(m.textContent), inBullet: !!m.closest('ul.debrief__list--sentences > li'),
    section: Number((m.closest('.debrief-read__section') || {dataset: {}}).dataset.debriefSection),
    tag: m.tagName, href: m.getAttribute('href')}));
  return {
    marks, asks: [...plate.querySelectorAll('.debrief-ask')].map(e => e.dataset.askId),
    unmarked: [...plate.querySelectorAll('.debrief__text')].map(b => Number(b.dataset.askUnmarked || 0)).reduce((x, y) => x + y, 0),
    bulletLists: plate.querySelectorAll('ul.debrief__list--sentences').length,
    bulletItems: plate.querySelectorAll('ul.debrief__list--sentences > li').length,
    jumps: [...plate.querySelectorAll('[data-debrief-jump]')].map(j => { const b = j.getBoundingClientRect(); return {w: b.width, h: b.height, label: j.getAttribute('aria-label')}; }),
    current: [...plate.querySelectorAll('.debrief-read__section')].map(s => s.getAttribute('aria-current')),
    t: a ? a.currentTime : null, paused: a ? a.paused : null,
    overflow: plate.scrollWidth > plate.clientWidth + 1 || document.documentElement.scrollWidth > innerWidth,
    askListTop: (plate.querySelector('.debrief-asks') || plate.querySelector('.debrief-ask') || {getBoundingClientRect: () => ({top: -1})}).getBoundingClientRect().top,
    firstSectionTop: plate.querySelector('.debrief-read__section').getBoundingClientRect().top,
    text: squash([...plate.querySelectorAll('.debrief-read__section .debrief__text')].map(e => e.innerText).join(' ')),
  };
}"""


def run_asks_with_audio() -> None:
    """W-52 + W-53 in ONE reading view (profile `debrief-asks-audio`): today's catch-up is voiced, asks five things
    and is shown as sentence bullets. The asks' quotes must still be found and marked INSIDE a bullet, the marks must
    change no word, and the section controls, the playhead and `aria-current` must not disturb them (or the reverse)."""
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("debrief-asks-audio", port)
    print("\n=== W-52 + W-53: debrief-asks-audio ===")
    label = "W-52+W-53 debrief-asks-audio"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector(".debrief__row", timeout=8000)
            page.wait_for_timeout(300)
            served = page.evaluate("() => (window.__lifeos_views || {}).debrief || null") or {}
            item = (served.get("results") or [None])[0]
            check(f"{label}: the case under test is served: a catch-up with audio, five asks and starts per section",
                  item is not None and item["kind"] == "catchup" and item.get("has_audio") is True
                  and len(item.get("asks") or []) == 5 and not chapters_problems(item, 40.0), json.dumps(served)[:120])
            if item is None:
                return
            page.locator("[data-debrief-read-all]").click()
            seen(page, ".debrief-read__plate")
            page.wait_for_timeout(400)
            d = page.evaluate(ASKS_AUDIO_JS)
            ask_ids = [a["id"] for a in item["asks"]]
            check(f"{label}: every ask is listed and every quote is found and marked in its section's rendered text "
                  f"({len(d['marks'])} marks for {len(ask_ids)} asks; unmarked {d['unmarked']})",
                  len(d["asks"]) == 3 and set(d["asks"]) <= set(ask_ids) and sorted({m["id"] for m in d["marks"]}) == sorted(ask_ids)
                  and d["unmarked"] == 0, json.dumps(d["marks"])[:300])
            in_bullets = [m for m in d["marks"] if m["inBullet"]]
            check(f"{label}: a quote inside a sentence that is now a bullet is found and marked there "
                  f"({len(in_bullets)} marks sit in a catch-up bullet: sections {sorted({m['section'] for m in in_bullets})})",
                  len(in_bullets) >= 2 and d["bulletLists"] >= 3, json.dumps([m for m in d["marks"]])[:300])
            by_id = {a["id"]: a for a in item["asks"]}
            joined = {i: squash(" ".join(m["text"] for m in d["marks"] if m["id"] == i)) for i in by_id}
            quote_ok = (all(m["tag"] == "A" and m["href"] == f"#ask-{m['id']}" for m in d["marks"])
                        and all(joined[i] == squash(plain_md(a["quote"])) for i, a in by_id.items()))
            check(f"{label}: each mark shows exactly its quote's words (and links to its ask), not a fragment of them", quote_ok,
                  json.dumps(d["marks"])[:300])
            want_text = squash(" ".join(md_ref(sec["text"], True)["text"] for sec in item["sections"]))
            check(f"{label}: marking and bullets together change no word: the sections' text is the payload's, as the bullets show it",
                  d["text"] == want_text, f"{d['text'][:120]!r} vs {want_text[:120]!r}")
            plan = [md_ref(sec["text"], True)["sentences"] for sec in item["sections"]]
            check(f"{label}: the bullets are still there: {d['bulletLists']} lists, {d['bulletItems']} items "
                  f"(the reference says {sum(len(x) for x in plan)} lists, {sum(len(l) for x in plan for l in x)} items)",
                  d["bulletLists"] == sum(len(x) for x in plan) and d["bulletItems"] == sum(len(l) for x in plan for l in x))
            check(f"{label}: one 'Play from here' per section, each 44 px, and no horizontal overflow",
                  len(d["jumps"]) == len(item["sections"]) and all(j["w"] >= 44 and j["h"] >= 44 for j in d["jumps"]) and not d["overflow"],
                  json.dumps([d["jumps"], d["overflow"]])[:200])
            check(f"{label}: the asks list opens the view, above the first section",
                  0 < d["askListTop"] < d["firstSectionTop"], f"{d['askListTop']} / {d['firstSectionTop']}")
            # --- play from section 2, with its ask marked in the bullets ----------------------------------
            starts = [e["start_s"] for e in item["audio_sections"]]
            page.locator('[data-debrief-jump="1"]').click()
            page.wait_for_timeout(900)
            d2 = page.evaluate(ASKS_AUDIO_JS)
            check(f"{label}: 'Play from here' on section 2 starts the audio there ({starts[1]:.2f} s; at {d2['t']:.2f} s), section 2 alone is aria-current",
                  not at_problems(d2["t"], starts[1]) and d2["paused"] is False and d2["current"] == [None, "true", None, None, None],
                  json.dumps([d2["t"], d2["paused"], d2["current"]]))
            check(f"{label}: while it plays the asks' marks and bullets are untouched (same {len(d2['marks'])} marks, {d2['bulletItems']} bullets)",
                  d2["marks"] == d["marks"] and d2["bulletItems"] == d["bulletItems"] and d2["text"] == d["text"])
            # --- a tap on a mark goes to its ask and leaves the audio playing -----------------------------
            mark_id = in_bullets[0]["id"]
            page.locator(f'.ask-mark[data-ask-mark="{mark_id}"]').first.scroll_into_view_if_needed()
            page.locator(f'.ask-mark[data-ask-mark="{mark_id}"]').first.click()
            page.wait_for_timeout(500)
            d3 = page.evaluate(ASKS_AUDIO_JS)
            check(f"{label}: tapping a mark inside a bullet goes to its ask and does not stop or move the audio "
                  f"(still playing: {d3['paused'] is False}, playhead {d3['t']:.1f} s)",
                  d3["paused"] is False and d3["t"] >= d2["t"] and d3["current"] == [None, "true", None, None, None],
                  json.dumps([d3["paused"], d3["t"], d3["current"]]))
            # --- answering an ask while it plays does not disturb the section marks ------------------------
            open_id = page.locator('.debrief-ask[data-ask-state="open"]').first.get_attribute("data-ask-id")
            page.locator(f'.debrief-ask[data-ask-id="{open_id}"]').scroll_into_view_if_needed()
            page.locator(f'.debrief-ask[data-ask-id="{open_id}"] [data-ask-action="done"]').click()
            page.wait_for_selector(f'.debrief-ask[data-ask-id="{open_id}"][data-ask-state="done"]', timeout=4000)
            page.wait_for_timeout(300)
            d4 = page.evaluate(ASKS_AUDIO_JS)
            check(f"{label}: after answering an ask the view still has its marks, bullets and the playing section ({len(d4['marks'])} marks)",
                  len(d4["marks"]) == len(d["marks"]) and d4["bulletItems"] == d["bulletItems"] and d4["paused"] is False
                  and d4["current"] == [None, "true", None, None, None], json.dumps([len(d4["marks"]), d4["paused"], d4["current"]]))
            # --- the pixel: the section with bullets, a marked quote inside one, the control and the bar ----
            page.evaluate("""() => { const m = document.querySelector('#app-main');
              const t = document.querySelector('.debrief-read__section[data-debrief-section="0"]');
              m.scrollTop = t.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop - 12; }""")
            page.wait_for_timeout(300)
            page.screenshot(path=os.path.join(SHOTS, "w52-w53-welcome-bullets-marks.png"))
            page.evaluate("""() => { const m = document.querySelector('#app-main');
              const t = document.querySelector('.debrief-read__section[data-debrief-section="1"]');
              m.scrollTop = t.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop - 12; }""")
            page.wait_for_timeout(300)
            page.screenshot(path=os.path.join(SHOTS, "w52-w53-playing-section-mark.png"))
            check(f"{label}: no script error on the page", not errors, "; ".join(errors)[:200])
    finally:
        srv.kill()


def run_debrief_asks() -> None:
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("debrief-asks", port)
    print("\n=== W-53: debrief-asks ===")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            posts: list = []
            page.on("request", lambda r: posts.append(r.post_data_json) if r.method == "POST" and not r.url.endswith("/telemetry") else None)

            def goto(tab, wait=".app-main > *"):
                page.goto(url(port, tab), wait_until="domcontentloaded")
                page.wait_for_selector(wait, timeout=8000)
                page.wait_for_timeout(320)

            def open_read():
                goto("debrief", ".debrief-ask")
                page.wait_for_timeout(250)

            frozen = {"o": []}

            def expand():
                """'Show all n' if the list is collapsed; remembers the frozen order the page drew."""
                if page.locator("[data-asks-toggle]").get_attribute("aria-expanded") == "false":
                    page.locator("[data-asks-toggle]").click()
                    page.wait_for_function("() => document.querySelector('[data-asks-toggle]').getAttribute('aria-expanded') === 'true'")
                    page.wait_for_timeout(150)
                frozen["o"] = asks_order(fetch_latest(page)["asks"])

            def ask_sel(i, extra=""):
                return f'.debrief-ask[data-ask-id="{i}"]{extra}'

            def measure():
                return page.evaluate(ASKS_DOM_JS)

            def judge(label, m=None, item=None, **kw):
                m = m or measure()
                item = item or fetch_latest(page)
                a, b = asks_list_problems(m, item, **kw), asks_mark_problems(m, item, item["sections"])
                check(f"W-53 {label}: the list is the server's asks (unanswered first, three shown unless expanded), with the server's answers, each control 44 px",
                      not a, "; ".join(a)[:500])
                check(f"W-53 {label}: each quote is marked in its section as a link to its list item, and no text changed",
                      not b, "; ".join(b)[:500])

            # ---- Today: the summary, in the card's own line, at the card's own height -----------------------
            goto("today", ".debrief__section")
            item = fetch_latest(page)
            dom = page.evaluate(DEBRIEF_DOM_JS)
            asks = item["asks"]
            check(f"W-53: the fixture serves five asks, one answered, every quote verbatim in its section "
                  f"(walked {len(asks)})", len(asks) == 5 and sum(1 for a in asks if a["answer"]) == 1
                  and all(a["quote"] in item["sections"][a["section_index"]]["text"] for a in asks)
                  and item["asks_extracted"] is True, json.dumps(asks)[:200])
            probs = asks_card_problems(dom, item)
            check(f"W-53 Today: the card says {expected_arrived(item).split(' · ')[0]} · 5 asks · 1 answered on its one "
                  f"'arrived' line, and is still {dom['cardH']} px tall (baseline.json)", not probs, "; ".join(probs))
            check("W-53 Today: the card is still an index (4 one-line rows, no section text) and under the height cap",
                  not index_card_problems(dom, item), "; ".join(index_card_problems(dom, item))[:300])
            check("PLANT W-53 Today: a line that still counts sections is caught",
                  bool(asks_card_problems({**dom, "arrived": expected_arrived(item)}, item)))
            check("PLANT W-53 Today: a card two lines taller is caught",
                  bool(asks_card_problems({**dom, "cardH": dom["cardH"] + 20}, item)))
            check("PLANT W-53 Today: '0 answered' when one is answered is caught",
                  bool(asks_card_problems({**dom, "arrived": dom["arrived"].replace("1 answered", "0 answered")}, item)))
            page.screenshot(path=os.path.join(SHOTS, "w53-today.png"))

            # ---- the reading view opens with the list ----------------------------------------------------------
            open_read()
            m0 = measure()
            judge("reading view, as served")
            check("W-53 collapsed: three asks and a 'Show all 5' button (44 px, aria-expanded false, controls the list); the two answered/unshown "
                  "asks are still marked in the text",
                  [i["id"] for i in m0["items"]] == asks_order(fetch_latest(page)["asks"])[:3] and m0["toggle"]["text"] == "Show all 5"
                  and len({x["id"] for x in m0["marks"]}) == 5, json.dumps(m0["toggle"]))
            page.screenshot(path=os.path.join(SHOTS, "w53-read-collapsed.png"))
            grounds = ask_button_grounds(page)
            gp = ask_button_contrast_problems(grounds)
            check("W-53 the three answers are lighter than the old opaque near-black and keep a label contrast of at least 4.5:1 "
                  f"(measured {', '.join(f'{g['label']} {g['ratio']:.2f}:1 on rgb{g['bg']}' for g in grounds)}; "
                  f"{min(g['vs_black'] for g in grounds):.2f}x the old black)", not gp, "; ".join(gp))
            old_black = [{**g, "bg": (27, 29, 34), "ratio": _wcag(g["fg"], (27, 29, 34)), "vs_black": 1.0} for g in grounds]
            check("PLANT W-53: the old #1B1D22 answers (a wall of black buttons) are caught",
                  any("lighter" in x for x in ask_button_contrast_problems(old_black)))
            check("PLANT W-53: a label under 4.5:1 is caught",
                  any("4.5" in x for x in ask_button_contrast_problems([{**grounds[0], "ratio": 3.0}])))
            check("PLANT W-53: a walk over no buttons fails the walked-nothing guard",
                  bool(ask_button_contrast_problems([])))
            for what, pair, same in (("case, whitespace and a trailing stop", ("Send it  NOW.", "send it now"), True),
                                     ("Markdown marks and quote marks", ("“Send it”", "**Send it**"), True),
                                     ("a question mark and an ellipsis at the ends", ("Is it on?", "is it on…"), True),
                                     ("a different word", ("Send it now", "Send it later"), False),
                                     ("a prompt that only starts like the quote", ("Send it", "Send it now"), False)):
                check(f"W-53 same-text reference: {what} -> {'one thing' if same else 'two things'}", ask_same(*pair) is same)
            check("PLANT W-53: a collapsed list judged against an expanded page is caught (three items, 'Show all 5')",
                  any("should show" in x or "Show fewer" in x for x in asks_list_problems(m0, fetch_latest(page), expanded=True)))
            check("W-53 the injection string in a prompt and a quote is shown as text: no element made, nothing ran",
                  m0["imgs"] == 0 and not m0["xss"] and any(PROBES["img"] in i["prompt"] for i in m0["items"])
                  and any(PROBES["img"] in i["quote"] for i in m0["items"]), json.dumps(m0["items"][0])[:200])
            injection_probe(page, port, "W-53 reading view")
            page.screenshot(path=os.path.join(SHOTS, "w53-read-top.png"))
            # predicates shown able to fail, on a broken copy of the measurement
            base = fetch_latest(page)
            for what, needle, bad in (
                ("a 36 px control", "under 44", {**m0, "items": [{**m0["items"][0], "buttons": [{**b, "h": 36} for b in m0["items"][0]["buttons"]]}] + m0["items"][1:]}),
                ("a missing ask", "should show", {**m0, "items": m0["items"][1:]}),
                ("a wrong prompt", "is not the payload's", {**m0, "items": [{**m0["items"][0], "prompt": "Something else."}] + m0["items"][1:]}),
                ("an unanswered ask that offers no answers", "controls",
                 {**m0, "items": [{**m0["items"][0], "buttons": []}] + m0["items"][1:]}),
                ("the wrong title count", "title", {**m0, "title": "Asked of you (4)"}),
                ("the list below the first section", "not the first block", {**m0, "order": ["debrief-read__head", "debrief-read__section", "debrief-asks"]}),
                ("an answered ask listed before the unanswered", "should show", {**m0, "items": [m0["items"][2], m0["items"][0], m0["items"][1]]}),
                ("every ask listed with no collapse", "should show", {**m0, "items": m0["items"] * 2}),
                ("no 'Show all' toggle on a list of five", "no 'Show all'", {**m0, "toggle": None}),
                ("a 30 px toggle", "44 px button", {**m0, "toggle": {**m0["toggle"], "h": 30}}),
                ("a toggle that is a link", "44 px button", {**m0, "toggle": {**m0["toggle"], "tag": "A"}}),
                ("a quote shown under a prompt that says the same", "says the same", {**m0, "items": [m0["items"][0], {**m0["items"][1], "quote": "“Send the signed document back to BOB.”"}] + m0["items"][2:]}),
                ("a two-line quote", "not one line", {**m0, "items": [{**m0["items"][0], "quoteH": 3 * m0["items"][0]["quoteLH"]}] + m0["items"][1:]}),
            ):
                found = asks_list_problems(bad, base)
                check(f"PLANT W-53: {what} is caught", any(needle in p for p in found), "; ".join(found)[:200] or "no problem")
            for what, needle, bad in (
                ("a mark that is not a link", "not a link", {**m0, "marks": [{**m0["marks"][0], "tag": "SPAN"}] + m0["marks"][1:]}),
                ("a missing mark", "not marked", {**m0, "marks": m0["marks"][1:]}),
                ("a mark over the wrong words", "not the quote's words", {**m0, "marks": [{**m0["marks"][0], "text": "other"}] + m0["marks"][1:]}),
                ("a mark in the wrong section", "marked in section", {**m0, "marks": [{**m0["marks"][0], "section": 9}] + m0["marks"][1:]}),
                ("a mark that changed a section's text", "changed its text", {**m0, "sections": [{**m0["sections"][0], "text": m0["sections"][0]["text"] + "x"}] + m0["sections"][1:]}),
                ("a quote the client could not find", "could not be found", {**m0, "sections": [{**m0["sections"][0], "unmarked": 1}] + m0["sections"][1:]}),
                ("an <img> made from the payload", "became an element", {**m0, "imgs": 1}),
            ):
                found = asks_mark_problems(bad, base, base["sections"])
                check(f"PLANT W-53: {what} is caught", any(needle in p for p in found), "; ".join(found)[:200] or "no problem")
            check("PLANT W-53: a list with fewer than three asks fails the walked-nothing guard (rule 10)",
                  any("walked only" in p for p in asks_list_problems(m0, {**base, "asks": base["asks"][:1]})))
            src = open(os.path.join(HERE, "app.js"), encoding="utf-8").read()
            block = asks_block_source(src)
            check(f"W-53: the client's asks code never parses wire text as markup (read {len(block)} characters; no innerHTML, no html:)",
                  not asks_source_problems(block), "; ".join(asks_source_problems(block)))
            check("PLANT W-53: a block that used innerHTML is caught",
                  bool(asks_source_problems(block + "\n el.innerHTML = a.prompt;")))

            # ---- Done: one POST, then the server and the page agree --------------------------------------------
            expand()
            judge("expanded ('Show all 5'): all five, unanswered first, 'Show fewer'", expanded=True, order=frozen["o"])
            page.screenshot(path=os.path.join(SHOTS, "w53-read-expanded.png"))
            mx = measure()
            ans_item = next(i for i in mx["items"] if i["state"] != "open")
            check("PLANT W-53: an answered ask still offering the three answers is caught",
                  any("offer exactly Undo" in x for x in asks_list_problems(
                      {**mx, "items": [{**i, "buttons": mx["items"][0]["buttons"]} if i is ans_item else i for i in mx["items"]]},
                      fetch_latest(page), expanded=True, order=frozen["o"])))
            target = next(a for a in base["asks"] if not a["answer"])
            before = len(posts)
            page.locator(ask_sel(target["id"], ' [data-ask-action="done"]')).click()
            page.wait_for_selector(ask_sel(target["id"], '[data-ask-state="done"]'), timeout=4000)
            page.wait_for_timeout(200)
            check("W-53 Done: exactly one POST /debrief/ask with the ask id and the state, and no note",
                  posts[before:] == [{"ask_id": target["id"], "state": "done"}], json.dumps(posts[before:]))
            now = fetch_latest(page)
            check("W-53 Done: the server now holds that answer", next(a for a in now["asks"] if a["id"] == target["id"])["answer"]["state"] == "done")
            judge("after Done", expanded=True, order=frozen["o"])
            page.screenshot(path=os.path.join(SHOTS, "w53-read-answered.png"))
            # it survives a full reload (the server's, not the page's)
            open_read()
            judge("after a reload")
            # Today counts it
            page.locator("[data-debrief-back]").click()
            seen(page, ".debrief__arrived")
            dom2 = page.evaluate(DEBRIEF_DOM_JS)
            check("W-53 Today after answering: the summary counts the new answer (2 answered), the card keeps its height",
                  "2 answered" in (dom2["arrived"] or "") and not asks_card_problems(dom2, fetch_latest(page)),
                  f"{dom2['arrived']!r} {asks_card_problems(dom2, fetch_latest(page))}")
            page.locator("[data-debrief-read-all]").click()
            seen(page, ".debrief-ask")
            expand()

            # ---- Undo ---------------------------------------------------------------------------------------------
            before = len(posts)
            page.locator(f'[data-ask-undo="{target["id"]}"]').click()
            page.wait_for_selector(ask_sel(target["id"], '[data-ask-state="open"]'), timeout=4000)
            page.wait_for_timeout(200)
            check("W-53 Undo: one POST with state open, the three answers are back, and the server holds no answer",
                  posts[before:] == [{"ask_id": target["id"], "state": "open"}]
                  and next(a for a in fetch_latest(page)["asks"] if a["id"] == target["id"])["answer"] is None,
                  json.dumps(posts[before:]))
            judge("after Undo", expanded=True, order=frozen["o"])

            # ---- W-98 Discuss: anchored Join sheet with provenance starter + middle-ground Mark wrong / clarify ----
            wrong = next(a for a in fetch_latest(page)["asks"] if not a["answer"] and a["id"] != target["id"])
            before = len(posts)
            page.locator(ask_sel(wrong["id"], ' [data-ask-action="discuss"]')).click()
            page.wait_for_selector(f'[data-join-ask-card="{wrong["id"]}"]', timeout=4000)
            page.wait_for_timeout(220)
            check("W-98 Discuss: opens Discuss item sheet anchored to this ask with >=44px provenance starter and Mark wrong toggle, posting nothing yet",
                  page.locator("#sheet-title").inner_text().strip() == "Discuss item"
                  and len(posts) == before
                  and (page.locator('[data-join-starter="provenance"]').bounding_box() or {}).get("height", 0) >= 44
                  and (page.locator(f'[data-join-wrong-open="{wrong["id"]}"]').bounding_box() or {}).get("height", 0) >= 44)
            page.screenshot(path=os.path.join(SHOTS, "w98-discuss-sheet.png"))

            # 1-tap provenance starter queries Join with ask_id and cites source provenance
            page.locator('[data-join-starter="provenance"]').click()
            page.wait_for_selector('[data-join-turn="assistant"]', timeout=8000)
            page.wait_for_timeout(200)
            prov_txt = page.locator('[data-join-turn="assistant"] .join-msg__text').first.inner_text().strip()
            check("W-98 Discuss provenance starter: Join explains where the item came from",
                  "ALICE" in prov_txt and "email" in prov_txt.lower(), prov_txt[:200])

            # Middle-ground Mark wrong / clarify... inside Discuss: 500-char note, Cancel, then Save
            before = len(posts)
            page.locator(f'[data-join-wrong-open="{wrong["id"]}"]').click()
            page.wait_for_selector(f'[data-ask-note="{wrong["id"]}"]', timeout=3000)
            wrong_meta = page.evaluate("""(id) => {
              const box = document.querySelector('[data-join-wrong-box="' + id + '"]');
              if (!box) return null;
              const ta = box.querySelector('textarea');
              const btns = [...box.querySelectorAll('button')].map(b => ({
                kind: b.dataset.askNoteSave !== undefined ? 'save' : (b.dataset.askNoteCancel !== undefined ? 'cancel' : '?'),
                h: Math.round(b.getBoundingClientRect().height),
              }));
              return { max: ta ? ta.getAttribute('maxlength') : null, buttons: btns };
            }""", wrong["id"])
            check("W-98 Mark wrong inside Discuss: opens a 500-char note field with >=44px Save and Cancel, posting nothing yet",
                  wrong_meta is not None and wrong_meta["max"] == "500" and len(posts) == before
                  and {b["kind"] for b in wrong_meta["buttons"]} == {"save", "cancel"}
                  and all(b["h"] >= 44 for b in wrong_meta["buttons"]),
                  json.dumps(wrong_meta))
            page.locator(f'[data-ask-note="{wrong["id"]}"]').fill("x" * 600)
            check("W-98 Mark wrong note field holds 500 characters of 600 typed",
                  page.evaluate("(i) => document.querySelector('[data-ask-note=\"' + i + '\"]').value.length", wrong["id"]) == 500)
            page.locator(f'[data-ask-note-cancel="{wrong["id"]}"]').click()
            page.wait_for_selector(f'[data-join-wrong-open="{wrong["id"]}"]', timeout=3000)
            check("W-98 Cancel: closes note box cleanly and posts nothing", len(posts) == before)

            page.locator(f'[data-join-wrong-open="{wrong["id"]}"]').click()
            page.wait_for_selector(f'[data-ask-note="{wrong["id"]}"]', timeout=3000)
            note = "It was the other BOB. " + PROBES["img"]
            page.locator(f'[data-ask-note="{wrong["id"]}"]').fill("  " + note + "  ")
            page.screenshot(path=os.path.join(SHOTS, "w53-read-note.png"))
            page.locator(f'[data-ask-note-save="{wrong["id"]}"]').click()
            page.wait_for_selector(ask_sel(wrong["id"], '[data-ask-state="wrong"]'), timeout=4000)
            page.wait_for_timeout(200)
            check("W-53/W-98 Save: one POST with state wrong and the note trimmed",
                  posts[before:] == [{"ask_id": wrong["id"], "state": "wrong", "note": note}], json.dumps(posts[before:])[:300])
            judge("after Discuss -> Mark wrong + note", expanded=True, order=frozen["o"])
            check("W-53 the note with markup in it is shown as the characters it is (no <img>, nothing ran)",
                  measure()["imgs"] == 0 and not measure()["xss"])
            # the marks' state follows the answer
            check("W-53 the quoted sentence in the text now shows the wrong state",
                  all(x["state"] == "wrong" for x in measure()["marks"] if x["id"] == wrong["id"]))

            # ---- a failed POST says so and keeps the old state -------------------------------------------------------
            open_read()
            expand()
            cur = fetch_latest(page)
            open_ask = next(a for a in cur["asks"] if not a["answer"])
            answered_ask = next(a for a in cur["asks"] if a["answer"])
            holder = {"mode": "503"}

            def fail(route):
                if holder["mode"] == "abort":
                    return route.abort()
                route.fulfill(status=503, content_type="application/json",
                              body=json.dumps({"generated_at": "2026-11-03T22:40:11Z", "data_notes": [], "results": [],
                                               "error": {"status": 503, "detail": "could not write the answer: OperationalError"}}))
            page.route(re.compile(r".*/debrief/ask"), fail)
            before = len(posts)
            page.locator(ask_sel(open_ask["id"], ' [data-ask-action="done"]')).click()
            page.wait_for_selector(f'[data-ask-error="{open_ask["id"]}"]', timeout=4000)
            m1 = measure()
            it = next(i for i in m1["items"] if i["id"] == open_ask["id"])
            check("W-53 a failed save (503) says so in words and keeps the old state: still unanswered, the three answers still offered, enabled",
                  len(posts) == before + 1 and it["state"] == "open" and "could not be saved" in (it["error"] or "")
                  and "still shows what it showed before" in (it["error"] or "")
                  and [b["label"] for b in it["buttons"]] == ASK_LABELS and not any(b["disabled"] for b in it["buttons"]),
                  json.dumps(it)[:300])
            check("W-53 ...and the server really holds no answer for it, and the marks and counts did not move",
                  next(a for a in fetch_latest(page)["asks"] if a["id"] == open_ask["id"])["answer"] is None
                  and not asks_list_problems({**m1, "items": [{**i, "error": None} for i in m1["items"]]}, fetch_latest(page), expanded=True, order=frozen["o"]),
                  "; ".join(asks_list_problems({**m1, "items": [{**i, "error": None} for i in m1["items"]]}, fetch_latest(page), expanded=True, order=frozen["o"]))[:300])
            holder["mode"] = "abort"
            page.locator(ask_sel(open_ask["id"], ' [data-ask-action="not_yet"]')).click()
            page.wait_for_function("(i) => /no connection/.test((document.querySelector('[data-ask-error=\"' + i + '\"]') || {}).textContent || '')",
                                   arg=open_ask["id"], timeout=4000)
            check("W-53 a dropped connection says there was no connection and keeps the old state",
                  next(i for i in measure()["items"] if i["id"] == open_ask["id"])["state"] == "open")
            holder["mode"] = "503"
            page.locator(f'[data-ask-undo="{answered_ask["id"]}"]').click()
            page.wait_for_selector(f'[data-ask-error="{answered_ask["id"]}"]', timeout=4000)
            ia = next(i for i in measure()["items"] if i["id"] == answered_ask["id"])
            check("W-53 a failed Undo leaves the ask answered, as it was",
                  ia["state"] == answered_ask["answer"]["state"] and ia["chip"] == ASK_STATE_WORDS[answered_ask["answer"]["state"]]
                  and next(a for a in fetch_latest(page)["asks"] if a["id"] == answered_ask["id"])["answer"] is not None,
                  json.dumps(ia)[:300])
            page.screenshot(path=os.path.join(SHOTS, "w53-read-failed.png"))
            page.unroute(re.compile(r".*/debrief/ask"), fail)
            page.locator(ask_sel(open_ask["id"], ' [data-ask-action="not_yet"]')).click()
            page.wait_for_selector(ask_sel(open_ask["id"], '[data-ask-state="not_yet"]'), timeout=4000)
            check("W-53 with the connection back, the same tap saves (and the error is gone)",
                  next(i for i in measure()["items"] if i["id"] == open_ask["id"])["error"] is None)

            # ---- a mark is a link to its list item (and opens the list when that item is not shown) -------------------
            open_read()
            cur = fetch_latest(page)
            far_id = asks_order(cur["asks"])[ASK_SHOWN_FIRST]            # the first ask the collapsed list hides
            far = next(a for a in cur["asks"] if a["id"] == far_id)
            hidden_before = far_id not in [i["id"] for i in measure()["items"]]
            page.evaluate("(i) => { const s = document.querySelector('.debrief-read__section[data-debrief-section=\"' + i + '\"]');"
                          " const m = document.querySelector('#app-main'); m.scrollTop = s.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop - 8; }",
                          far["section_index"])
            page.wait_for_timeout(250)
            scrolled = measure()["scrollTop"]
            page.locator(f'.ask-mark[data-ask-mark="{far["id"]}"]').first.click()
            page.wait_for_timeout(300)
            after = measure()
            it = next((i for i in after["items"] if i["id"] == far["id"]), None)
            check("W-53 tapping a marked sentence whose ask the collapsed list is hiding opens the list and takes you to its item "
                  "(it lands at the top of the page and takes focus)",
                  hidden_before and it is not None and -2 <= it["top"] <= 40 and after["active"] == f"ask-{far['id']}"
                  and scrolled > 300 and after["toggle"]["expanded"] == "true",
                  f"hidden before {hidden_before}, item {it and round(it['top'])}, active {after['active']!r}, scrolled {scrolled}")
            open_read()
            shown_ask = asks_order(fetch_latest(page)["asks"])[0]
            page.evaluate("(i) => { const s = document.querySelector('.debrief-read__section[data-debrief-section=\"' + i + '\"]');"
                          " const m = document.querySelector('#app-main'); m.scrollTop = s.getBoundingClientRect().top - m.getBoundingClientRect().top + m.scrollTop - 8; }",
                          next(a for a in fetch_latest(page)["asks"] if a["id"] == shown_ask)["section_index"])
            page.wait_for_timeout(250)
            page.locator(f'.ask-mark[data-ask-mark="{shown_ask}"]').first.click()
            page.wait_for_timeout(250)
            after = measure()
            check("W-53 tapping the mark of an ask the list IS showing takes you to it without opening the rest of the list",
                  after["active"] == f"ask-{shown_ask}" and after["toggle"]["expanded"] == "false" and len(after["items"]) == 3,
                  f"{after['active']!r} {after['toggle']} {len(after['items'])} items")

            # ---- twelve asks: collapsed, expanded, answering without a jump, one line quotes, no duplicate text ------------
            run_twelve_asks(page, goto, open_read, measure, errors)

            # ---- hostile and partial payloads --------------------------------------------------------------------------
            good = fetch_latest(page)["asks"][0]

            def with_asks(asks, extracted=True, is_today=True):
                return lambda b: {**b, "results": [{**b["results"][0], "asks": asks, "asks_extracted": extracted, "is_today": is_today}]}
            hostile = [
                good,
                {"id": "x", "prompt": "no section"},
                {**good, "id": "badkind1", "kind": "remind"},
                {**good, "id": "badsec01", "section_index": "a"},
                {**good, "id": "negsec01", "section_index": -1},
                {**good, "id": "noprompt", "prompt": ""},
                {**good, "id": "elsewhere", "quote": "A sentence that is in no section at all.", "section_index": 0, "prompt": "Unmarkable."},
                None, 7, "text",
            ]
            h = rewrite_latest(page, with_asks(hostile))
            errors.clear()
            open_read()
            mh = measure()
            check("W-53 hostile asks (no id, a bad kind, a bad section index, an empty prompt, junk members): only the two well-formed ones are listed, "
                  "the one whose words are nowhere is listed without a mark and counted, and nothing throws",
                  [i["id"] for i in mh["items"]] == [good["id"], "elsewhere"] and sum(s["unmarked"] for s in mh["sections"]) == 1
                  and errors == [] and mh["title"] == "Asked of you (2)", f"{[i['id'] for i in mh['items']]} {mh['title']} {errors[:1]}")
            drop_rewrite(page, h)
            for extracted, asks_, today, want_kind, want_text in (
                    (True, [], True, "read", "Nothing in this debrief asks anything of you."),
                    (False, [], True, "unread", "What this debrief asks of you has not been read yet."),
                    (False, [], False, None, None)):
                h = rewrite_latest(page, with_asks(asks_, extracted, today))
                open_read() if asks_ else goto("debrief", ".debrief-read__plate")
                mm = measure()
                check(f"W-53 a debrief with no asks (extracted {extracted}, today {today}): "
                      + (f"the one honest line {want_text!r}, no list" if want_kind else "no line at all, no list"),
                      mm["none"] == want_kind and (mm["noneText"] or "") == (want_text or "") and not mm["items"] and mm["title"] is None,
                      f"{mm['none']!r} {mm['noneText']!r} items {len(mm['items'])}")
                drop_rewrite(page, h)
            check("W-53: no script error through any of it", errors == [], str(errors[:2]))
            browser.close()
    finally:
        srv.kill()


def injection_probe(page, port: int, label: str) -> None:
    """The invariant: API strings are text, never markup.

    The fixture serves strings like `<img src=x onerror="window.__XSS=1">` in a queue
    title and summary, and `"><img …>` in a crossref title. If any of those reached an
    innerHTML sink they would execute. This asserts, from the rendered DOM:

      * zero `img` elements whose src is "x"      (the payload's fingerprint)
      * zero `svg`/`script` elements added by data
      * `window.__XSS` never set                  (the payload's own side effect)
      * the probe text is present VERBATIM in textContent (so it was rendered, not
        sanitised away — a quiet strip-html would hide the fact that it was parsed)
    """
    snap = page.evaluate("""() => {
      const imgs = [...document.images];
      return {
        xss: !!window.__XSS,
        imgCount: imgs.length,
        injectedImgs: imgs.filter(i => (i.getAttribute('src') || '') === 'x').length,
        imgSrcs: imgs.map(i => i.getAttribute('src')),
        scripts: document.querySelectorAll('main script, .app-main script, #sheet-body script').length,
        straySvg: [...document.querySelectorAll('.app-main svg, #sheet-body svg')]
                    .filter(s => !s.closest('.tab') && !s.closest('button')).length,
        text: document.body.textContent,
      };
    }""")
    check(f"{label}: payload never executed (window.__XSS unset)", not snap["xss"])
    check(f"{label}: zero injected <img src=x> elements", snap["injectedImgs"] == 0,
          f"{snap['injectedImgs']} of {snap['imgCount']}: {snap['imgSrcs'][:3]}")
    check(f"{label}: zero injected <script> in content", snap["scripts"] == 0)
    check(f"{label}: no stray svg from data", snap["straySvg"] == 0, str(snap["straySvg"]))


def run(page, profile: str, port: int, shots: bool) -> None:
    console_errors: list[str] = []
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))

    # Coverage floor, not a content assertion: the scan walks every text node under
    # #app-root, and the floor only trips if the walk itself came back nearly empty.
    # Measured 2026-11-12 across the eleven sweep profiles: a populated Today 30, a brief
    # panel 34, Timeline 58-76, Records/Queue 120-160, Records/Infra 90-130. The sparse
    # families legitimately render less — Today on `empty`/`notgen` is an empty panel at 18
    # nodes, and a 500 page (`error`) about 14 — so the floor follows the family.
    MIN_TEXT = {"error": 10, "blank": 10, "empty": 15, "notgen": 15}.get(profile, 25)
    # W-44 took the deck's "Waiting on you" module off Today (the list above it is the same rows),
    # which removed ~7 text nodes: a populated Today on `live` now walks 23 (measured 2026-11-14).
    # The floor for that one screen follows the content it really has.
    TODAY_FLOOR = min(MIN_TEXT, 20)

    def goto(tab: str, wait: str = ".app-main > *"):
        page.goto(url(port, tab), wait_until="domcontentloaded")
        page.wait_for_selector(wait, timeout=8000)
        page.wait_for_timeout(320)
        assert_no_literal_unknowns(page, f"{profile}: {tab}",
                                   min_nodes=TODAY_FLOOR if tab == "today" else MIN_TEXT)

    def text() -> str:
        return page.inner_text("#app-root")

    print(f"\n=== profile: {profile} ===")

    # ---------------------------------------------------------------- Queue
    goto("queue")
    body = text()
    check("queue renders a coverage strip", page.locator(".notes").count() > 0)
    notes_vis = page.locator(".notes").first.is_visible()
    check("coverage strip is visible (not display:none)", notes_vis)

    if profile in ("live", "live-brief"):
        # Notes are collapsed by default (measured: expanded cost the queue 611px on a
        # 320px phone). The check therefore asserts the summary line carries the status,
        # then expands and asserts the actual note text is there and visible.
        check("collapsed notes still state the worst status",
              page.locator(".notes__summary").count() == 1
              and "not collecting" in page.locator(".notes__summary").inner_text())
        check("collapsed notes still flag UNKNOWN in place",
              page.locator(".notes__flag .unknown-word").count() == 1)
        # W-8: the first screen is a short, compact list. Measured with the coverage strip
        # collapsed, exactly as a reader first meets it; "visible" means clear of the tab bar.
        geo = page.evaluate("""() => {
          const vh = window.innerHeight, bar = document.querySelector('.tabbar, .tabs, nav');
          const barTop = bar ? bar.getBoundingClientRect().top : vh;
          const cards = [...document.querySelectorAll('.card--queue')];
          return {vh, barTop, n: cards.length,
                  fully: cards.filter(c => c.getBoundingClientRect().bottom <= barTop).length,
                  heights: cards.map(c => Math.round(c.getBoundingClientRect().height)),
                  head: (document.querySelector('.section-head h2') || {}).textContent};
        }""")
        check("W-8: at least 5 queue rows are fully visible at 390x844 (no scrolling)",
              geo["fully"] >= 5, json.dumps(geo))
        # W-40: a row now carries a title (two lines at most), one line under it and its meta row,
        # so the bound moved 84 -> 112 px (a title + line + meta at 390 px measured 103). Still not
        # the ~250 px of the pre-W-8 card, and >= 5 rows stay on screen (checked above).
        check("W-8/W-40: a queue row is compact (<= 112 px, was ~250 px)",
              geo["heights"] and max(geo["heights"]) <= 112, json.dumps(geo["heights"]))
        check("W-8: the list is headed as today's short list",
              geo["head"] == "Needs you today", str(geo["head"]))
        face = page.locator(".card--queue .card__face").all_inner_texts()
        check("W-8: no filler line on a row's face when upstream has no description",
              not any("no description upstream" in t for t in face), str(face[:3]))
        fold = page.evaluate("""() => {
          const t = document.querySelector('.fold__toggle');
          const v = (window.__lifeos_views || {}).queue || {};
          return {text: t ? t.textContent : null, attr: t ? t.dataset.foldCount : null,
                  total: (v.counts || {}).fold_total, topTotal: (v.counts || {}).top_total,
                  shown: document.querySelectorAll('.queue .card--queue').length,
                  section: v.section};
        }""")
        check("W-8: the first screen is the server's `top` section, not a page of everything",
              fold["section"] == "top" and fold["shown"] == fold["topTotal"] and fold["shown"] <= 7,
              json.dumps(fold))
        check("W-8: the fold states the server's exact count, not a page length",
              fold["total"] is not None and fold["attr"] == str(fold["total"])
              and str(fold["total"]) in (fold["text"] or ""), json.dumps(fold))
        check("PLANT: the fold-label predicate rejects a count the server did not send",
              "999" not in (fold["text"] or "") and str(fold["total"]) != "999")
        page.locator(".notes__head").click()
        page.wait_for_timeout(160)
        check("expanding notes reveals every feed", page.locator(".note").count() >= 4)
        body = text()
        check("partial note shows the RCS hole", "RCS 1:1 threads never arrive" in body)
        check("expanded notes still name the dead collector",
              page.locator(".note--dead .note__conn").first.inner_text() == "sms-sync:kdeconnect")
        check("dead note renders the word UNKNOWN", "UNKNOWN" in body)
        check("dead note names the collector", "sms-sync:kdeconnect" in body)
        check("queue cards rendered", page.locator(".card--queue").count() >= 5)
        open_rows(page)
        # A chip must not set the card's min-content width: the conflict-kind phrase is
        # free text from upstream and was 167px inside a 144px column on 2026-11-05.
        over_kind = page.evaluate("""() => [...document.querySelectorAll('.card__sub')]
          .filter(e => e.scrollWidth > e.clientWidth + 1)
          .map(e => ({text: e.textContent.trim(), sw: e.scrollWidth, cw: e.clientWidth}))""")
        check("queue: conflict-kind labels were actually rendered",
              page.locator(".card--conflict .card__kindlabel").count() > 0)
        check("queue: a long meta line wraps inside its column",
              not over_kind, str(over_kind))
        notes_sig, card_sig = surface_sig(page, ".notes"), surface_sig(page, ".card")
        check("queue: coverage strip and cards share one transparency recipe",
              notes_sig is not None and notes_sig == card_sig
              and "blur" in (notes_sig[1] or ""),
              f"notes {notes_sig} vs card {card_sig}")
        check("dismiss buttons present per card",
              page.locator("button.btn--dismiss").count() == page.locator(".card--queue").count())
        bb_ = page.locator("button.btn--dismiss").first.bounding_box()
        check("W-8: dismiss is a 44 px icon (>=44 wide and tall), reached in one tap",
              bb_["height"] >= 44 and bb_["width"] >= 44
              and page.locator("button.btn--dismiss").first.inner_text().strip() == "",
              str(bb_))
        cards_x = page.locator(".card--queue").first.bounding_box()
        check("W-8: the dismiss icon sits at the row's right edge, in the thumb zone",
              bb_["x"] + bb_["width"] >= cards_x["x"] + cards_x["width"] - 12, f"{bb_} vs {cards_x}")
    # --- fix #4b: no full line of type may sit in the fade above the tab bar.
    # Sampled at three scroll rests, because a line can land anywhere in the fade.
    for _pos in ("top", "mid", "bottom"):
        page.evaluate("""(pos) => { const m = document.querySelector('.app-main');
          m.scrollTop = pos === 'top' ? 0 : pos === 'mid' ? m.scrollHeight / 2 : m.scrollHeight; }""", _pos)
        page.wait_for_timeout(220)
        assert_no_text_in_fade(page, f"{profile}/queue@{_pos}", dsf=DSF)
    page.evaluate("()=>{document.querySelector('.app-main').scrollTop = 0}")
    page.wait_for_timeout(150)

    if shots:
        page.screenshot(path=os.path.join(SHOTS, f"{profile}-queue.png"), full_page=True)

    # ------------------------------------------- §4 rule 6: no raw occurred_at
    raw = page.evaluate("""() => {
      const bad = [];
      const walk = (o, path) => {
        if (!o || typeof o !== 'object') return;
        for (const [k, v] of Object.entries(o)) {
          if (k === 'occurred_at' || k === 'related_at' || k === 'meeting_at')
            bad.push(path + '.' + k + '=' + String(v));
          if (v && typeof v === 'object') walk(v, path + '.' + k);
        }
      };
      for (const key of Object.keys(window.__lifeos_views || {})) walk(window.__lifeos_views[key], key);
      return bad;
    }""")
    check(f"{profile}: no payload exposes a raw occurred_at/related_at field",
          not raw, str(raw[:3]))

    # ---------------------------------------- §4 rule 9: timestamp naming on the wire
    #
    # The rule (docs/16 §4(9)): a timestamp field on the wire carries the `_utc` suffix
    # UNLESS it is on the contract's enumerated exemption list. Values being correct is not
    # enough — `v_crossref` shipped corrected UTC under the name `related_at`, and a client
    # decides whether to parse a field from its NAME, not its content.
    #
    # This list is a COPY of the contract's, not an invention of ours. The contract says a
    # change to either copy is a contract change, so it is quoted verbatim and dated below;
    # `check_web.py` pinning it is precisely the assertion §4(9) records as missing on the
    # server side ("as of this writing the constant has no assertion").
    #
    # A name is exempt only when ALL THREE hold (docs/16 §4(9)):
    #   (a) written by this system (iso_z()/our own clock) or a derived aggregate the
    #       schema CHECKs into canonical UTC — never incidental;
    #   (b) no raw twin anywhere in the read model;
    #   (c) never sourced from a column carrying `time_basis`.
    # `window_end` failed all three before 2026-11-04 (MIN/MAX of a raw column).
    EXEMPT_TIMESTAMP_NAMES = parse_contract_allowlist()

    # The hard red line: NOT exempt, must never appear in a response at all. These are
    # upstream witnesses — the raw column is verbatim upstream text (§4 rule 6).
    FORBIDDEN_NAMES = {"occurred_at", "opened_at", "found_at", "recorded_at",
                       "related_at", "meeting_at"}

    naming = page.evaluate(r"""(cfg) => {
      const EXEMPT = new Set(cfg.exempt);
      const FORBIDDEN = new Set(cfg.forbidden);
      const bad = [], forbidden = [];
      let walked = 0;

      const looksLikeTimestamp = (v) =>
        typeof v === 'string' &&
        /^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?/.test(v);

      const walk = (o, path) => {
        if (!o || typeof o !== 'object') return;
        if (Array.isArray(o)) { o.forEach((v, i) => walk(v, path + '[' + i + ']')); return; }
        for (const [k, v] of Object.entries(o)) {
          walked++;
          if (FORBIDDEN.has(k)) forbidden.push(path + '.' + k + '=' + String(v));
          const temporal = /(^|_)(at|utc|time|date|until|since)($|_)/i.test(k)
            || /_(at|utc)$/.test(k);
          // a forbidden name is reported once, on the harder list, not twice
          if (!FORBIDDEN.has(k) && temporal && looksLikeTimestamp(v)
              && !/_utc$/.test(k) && !EXEMPT.has(k)) {
            bad.push(path + '.' + k + '=' + v);
          }
          walk(v, path + '.' + k);
        }
      };

      for (const key of Object.keys(window.__lifeos_views || {})) {
        walk(window.__lifeos_views[key], key);
      }

      // Self-test: plant one offender of each kind into the same walker. A guard that
      // visits nothing passes forever (G's first version printed "checked 0"); this one
      // fails loudly if the machinery stops working.
      // The planted set covers both halves of the rule: two names that must be caught,
      // two that must not be (one exempt, one correctly suffixed).
      const planted = {
        occurred_at: '2026-10-25',              // forbidden raw witness
        found_at: '2026-11-01T00:00:00Z',       // forbidden raw witness
        meeting_start_at: '2026-11-04T23:40:11Z',  // a corrected instant, wrong name
        generated_at: '2026-11-04T01:00:00Z',   // exempt: envelope
        ignored_at: '2026-11-01T00:00:00Z',     // exempt: our own write
        checked_at_utc: '2026-11-01T00:00:00Z', // correct spelling
      };
      const plantedBad = [], plantedForbidden = [];
      for (const [k, v] of Object.entries(planted)) {
        if (FORBIDDEN.has(k)) plantedForbidden.push(k);
        const temporal = /(^|_)(at|utc|time|date)($|_)/i.test(k);
        if (!FORBIDDEN.has(k) && temporal && looksLikeTimestamp(v)
            && !/_utc$/.test(k) && !EXEMPT.has(k)) {
          plantedBad.push(k);
        }
      }
      return {bad, forbidden, walked,
              plantedCaughtBad: plantedBad, plantedCaughtForbidden: plantedForbidden};
    }""", {"exempt": sorted(EXEMPT_TIMESTAMP_NAMES),
           "forbidden": sorted(FORBIDDEN_NAMES)})

    # A guard that walked nothing proves nothing (AGENTS.md rule 10: G's first version
    # printed "checked 0" and passed forever). So the count is asserted — but honestly:
    # the `error` profile serves no contract payload at all (every route 500s), and the
    # `empty`/`notgen` ones serve envelopes with zero rows. A flat ">= 100" is a probe bug
    # on those, and fabricating a count is worse than saying "nothing to walk here".
    walked = naming["walked"]
    if profile == "error":
        check(f"{profile}: nothing contract-shaped to walk (expected: every route 500s)",
              walked == 0, f"walked {walked} keys — a payload appeared where none should")
    else:
        rows_served = page.evaluate("""() => {
          const v = window.__lifeos_views || {};
          let n = 0;
          for (const k of Object.keys(v)) {
            const r = v[k] && v[k].results;
            if (Array.isArray(r)) n += r.length;
          }
          return n;
        }""")
        # Rows mean hundreds of fields; an envelope alone is still ~19 and must be walked.
        min_walked = 100 if rows_served > 0 else 12
        check(f"{profile}: the naming guard actually walked the payloads",
              walked >= min_walked,
              f"walked {walked} keys, {rows_served} rows served, need >={min_walked}")
    check(f"{profile}: the naming guard's own self-test fires",
          set(naming["plantedCaughtBad"]) == {"meeting_start_at"}
          and "generated_at" not in naming["plantedCaughtBad"]
          and "ignored_at" not in naming["plantedCaughtBad"]
          and set(naming["plantedCaughtForbidden"]) == {"occurred_at", "found_at"},
          f"bad={naming['plantedCaughtBad']} forbidden={naming['plantedCaughtForbidden']}")
    check(f"{profile}: every timestamp key ends in _utc, or is contract-exempt",
          not naming["bad"], str(naming["bad"][:4]))
    check(f"{profile}: no forbidden raw-witness key appears in any payload",
          not naming["forbidden"], str(naming["forbidden"][:4]))

    # ---------------------------------------------------------- injection probe
    expand_fold(page)          # the probe row may sit under the fold (W-8); the probe walks it too
    injection_probe(page, port, f"{profile}/queue")
    probed = page.evaluate("""() => {
      const cards = [...document.querySelectorAll('.card--queue')];
      const hit = cards.find(c => (c.textContent || '').includes('onerror'));
      return hit ? hit.textContent : null;
    }""")
    collapse_fold(page)
    # Only meaningful where the payload is actually served. The safety invariants above
    # run on every profile regardless; this one asserts that a payload which WAS served
    # survived as literal text rather than being silently stripped (a strip-html pass
    # would hide the fact that it had been parsed at all).
    if profile not in ("empty", "notgen", "blank", "error"):
        check(f"{profile}: probe payload is present as literal text (not stripped)",
              probed is not None and '<img src=x onerror="window.__XSS=1">' in probed,
              repr((probed or '')[:80]))

    # never render occurred_at: no naive-only row text should appear. We assert the
    # machine-readable rule instead: every <time> datetime attr ends in 'Z'.
    dts = page.eval_on_selector_all("time[datetime]", "els => els.map(e => e.getAttribute('datetime'))")
    # An UNKNOWN/empty screen legitimately renders zero instants; the invariant is that
    # no instant, when present, is anything other than the UTC one.
    check("every rendered instant is a UTC timestamp",
          all(d.endswith("Z") for d in dts))
    check("no occurred_at (naive) value reaches the DOM",
          page.evaluate(r"()=>!/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?!Z)/.test(document.body.innerHTML)"))

    # local_naive rows must carry no badge — the correction is already applied
    check("no time_basis badge on queue rows",
          "LOCAL_NAIVE" not in body and "local_naive" not in body)
    if dts:
        titles = page.eval_on_selector_all("time[title]", "els => els.map(e => e.title)")
        check("local_naive correction is in the tooltip, not a badge",
              any("corrected from naive" in t for t in titles))

    # ------------------------------------------------------- dismiss + undo
    if profile in ("live", "live-brief"):
        before = page.locator(".card--queue").count()
        first_is_conflict = page.evaluate(
            "()=>document.querySelector('.card--queue').dataset.kind")
        check("the queue's top row is a conflict (the dominant row type)",
              first_is_conflict == "conflict", str(first_is_conflict))

        page.locator("button.btn--dismiss").first.click()
        page.wait_for_timeout(500)          # let the optimistic POST + refetch settle
        after = page.locator(".card--queue").count()
        check("optimistic dismiss removes the card at once", after == before - 1,
              f"{before} -> {after}")
        check("undo is visible after dismiss", page.locator("#toast .btn--undo").is_visible())
        check("dismiss copy never claims resolution",
              "resolved" not in page.locator("#toast").inner_text().lower()
              and "done" not in page.locator("#toast").inner_text().lower())
        if shots:
            page.screenshot(path=os.path.join(SHOTS, "dismiss-undo.png"))

        # Undo is a real re-POST with restore:true (§3) — the row must come back from
        # the SERVER, so assert it survives a reload rather than trusting the DOM.
        page.locator("#toast .btn--undo").click()
        page.wait_for_timeout(600)
        check("undo restores the card", page.locator(".card--queue").count() == before,
              f"{page.locator('.card--queue').count()} vs {before}")
        check("undo no longer claims the server disagrees",
              "server still records" not in text())
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector(".card--queue")
        page.wait_for_timeout(500)
        check("a restored CONFLICT stays restored across a reload (real restore, not a pin)",
              page.locator(".card--queue").count() == before,
              f"{page.locator('.card--queue').count()} vs {before}")
        check("the restored conflict is still a conflict",
              page.evaluate("()=>document.querySelector('.card--queue').dataset.kind")
              == "conflict")

        # Idempotency and the response's own account of what happened (§3).
        js = """async (body) => {
          const r = await fetch('/dismiss', {method:'POST',
            headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
          const j = await r.json();
          return {status: r.status, restored: j.restored, already: j.already_ignored};
        }"""
        a = page.evaluate(js, {"kind": "conflict", "id": 412, "restore": False})
        b = page.evaluate(js, {"kind": "conflict", "id": 412, "restore": False})
        check("POST /dismiss is idempotent on a conflict (200 both times)",
              a["status"] == 200 and b["status"] == 200, f"{a} {b}")
        check("a repeat dismissal reports already_ignored, not restored",
              a["restored"] is False and b["already"] is True, f"{a} {b}")
        c = page.evaluate(js, {"kind": "conflict", "id": 412, "restore": True})
        d = page.evaluate(js, {"kind": "conflict", "id": 412, "restore": True})
        check("restore:true is idempotent and reports restored",
              c["status"] == 200 and c["restored"] is True
              and d["already"] is True, f"{c} {d}")

    # ------------------------------------------- conflict -> event jump (§3)
    if profile in ("live", "live-brief"):
        # The short list holds 6 rows here; the two `unexplained_event` conflicts this section
        # also exercises are under the fold (W-8), so open it, then every row.
        expand_fold(page)
        open_rows(page)
        jumps = page.evaluate("""() => [...document.querySelectorAll('.card--queue')]
          .map(c => ({id: c.dataset.id, kind: c.dataset.kind, jump: !!c.querySelector('.jump')}))""")
        conflict_jumps = [j for j in jumps if j["kind"] == "conflict" and j["jump"]]
        conflict_no_jump = [j for j in jumps if j["kind"] == "conflict" and not j["jump"]]
        check("conflicts addressable by event get a jump to that row", bool(conflict_jumps),
              str(conflict_jumps[:3]))
        check("conflicts addressable by channel/source get no jump (not every conflict has one)",
              bool(conflict_no_jump), str([j["id"] for j in conflict_no_jump]))
        check("event cards themselves get no jump", all(not j["jump"] for j in jumps
              if j["kind"] == "event"))

        target = next((j for j in conflict_jumps if j["id"] == "418"), conflict_jumps[0])
        sel = '.card--queue[data-id="%s"]' % target["id"]
        page.locator(sel + " .jump").click()
        page.wait_for_timeout(700)
        open_rows(page)                     # the repaint after the fetch closes the rows again
        body = page.locator(sel + " .jump__body")
        check("the jump fetches the event and renders its own clock", body.count() == 1)
        txt = body.inner_text() if body.count() else ""
        # the event's instant must NOT be labelled "flagged": that verb belongs to the
        # conflict's detector clock, and mixing the two is the §4 rule 5 violation.
        check("the event's clock is bare, never 'flagged'",
              "flagged" not in txt.lower(), txt.replace("\n", " | ")[:90])
        check("the jump shows which row it is about",
              "BOB sent a document" in txt or "Block with BOB" in txt, txt[:80])

        # A dismissed linked event is still returned (§3) and must read "dismissed",
        # never "resolved"/"handled"/"done".
        dis = next((j for j in conflict_jumps if j["id"] == "419"), None)
        if dis:
            sel2 = '.card--queue[data-id="419"]'
            open_rows(page)
            page.locator(sel2 + " .jump").click()
            page.wait_for_timeout(700)
            open_rows(page)
            d2 = page.locator(sel2 + " .jump__body").inner_text()
            check("a dismissed linked event is labelled DISMISSED",
                  "DISMISSED" in d2, d2.replace("\n", " | ")[:90])
            check("a dismissed linked event is never called resolved or handled",
                  not any(w in d2.lower() for w in ("resolved", "handled", "completed")), d2[:80])

        # A conflict whose event_id no longer resolves renders WITHOUT a jump, and
        # without an error state.
        miss = page.locator('.card--queue[data-id="440"]')
        open_rows(page)
        if miss.count() and miss.locator(".jump").count():
            miss.locator(".jump").click()
            page.wait_for_timeout(700)
            open_rows(page)
            m = miss.locator(".jump__body").inner_text()
            check("a 404'd event renders the conflict without a jump, not an error",
                  "no longer exists" in m.lower()
                  and not any(w in m.lower() for w in ("failed", "could not read")), m[:90])
            check("the conflict itself still renders after a 404",
                  miss.locator(".card__title").count() == 1)

    # ------------------------------------------------- the words on a row (W-40)
    if profile in ("live", "live-brief"):
        cards = page.evaluate("""() => [...document.querySelectorAll('.card--queue')].map(c => ({
          kind: c.dataset.kind, id: Number(c.dataset.id),
          title: (c.querySelector('.card__title') || {}).textContent || '',
          line: (c.querySelector('.card__lede') || {}).textContent || '',
          label: (c.querySelector('.card__kindlabel') || {}).textContent || '',
          age: (c.querySelector('time.card__age') || {}).textContent || null,
          ageAt: (c.querySelector('time.card__age') || {}).getAttribute ? c.querySelector('time.card__age')?.getAttribute('datetime') : null,
          ageTip: (c.querySelector('time.card__age') || {}).title || null,
          lead: (c.querySelector('.card__more > .card__lead') || {}).textContent || null,
          orig: (c.querySelector('.card__orig-text') || {}).textContent || null,
          origLabel: (c.querySelector('.card__orig > summary') || {}).textContent || null,
          chips: [...c.querySelectorAll('.card__meta .chip')].map(x => x.textContent.trim()),
          all: c.textContent}))""")
        words = {w["id"]: w for w in FIXTURE_INBOX}
        face_texts = [t for c in cards for t in (c["title"], c["line"], c["label"]) if t]
        offenders = rule5_offenders(face_texts)
        check(f"W-40 rule 5: walked {len(face_texts)} face texts on {len(cards)} rows, "
              f"{len(offenders)} offenders (no #123, stamp, hash, 'conflict', kind name or detector clock)",
              len(cards) >= 5 and len(face_texts) >= len(cards) and not offenders, str(offenders[:3]))
        planted = rule5_offenders(["commitment #1156 due 2026-10-28T19:30:00", "silent 1to1 channel",
                                   "commitment due passed", "flagged 6m ago", "conflict",
                                   "thread 3f9a1c77b2", "silent_1to1_channel"])
        check("PLANT: the rule-5 guard catches the old live rows, one offender each",
              len(planted) >= 7 and rule5_offenders(["Send the signed form back to BOB"]) == [], str(planted))
        check("no row says 'flagged' anywhere, opened or not (the detector's clock is not shown)",
              not any("flagged" in c["all"].lower() for c in cards))
        check("every row shows the read model's own title, line and label",
              all(c["title"] == words[c["id"]]["display_title"]
                  and c["line"] == (words[c["id"]]["display_line"] or "")
                  and c["label"] == words[c["id"]]["label"] for c in cards if c["id"] in words),
              str([c["title"] for c in cards][:3]))
        overdue = [c for c in cards if c["label"] == "Overdue"]
        check("a commitment reads as the thing itself: its spoken due date on the line, its age on the chip",
              any(c["line"].startswith("Was due ") and re.fullmatch(r"\d+ (days?|hours?)", c["age"] or "")
                  for c in overdue), str([(c["line"], c["age"]) for c in overdue]))
        # W-44: the age is said once. "Was due Wed Oct 28, 7:30 pm · 16 days overdue" over a chip
        # reading "Overdue · 16 days" said it twice, in two wordings.
        said_twice = lambda c: bool(re.search(r"overdue", c["line"], re.I))
        check(f"W-44: no overdue row repeats its age in the line (walked {len(overdue)} overdue rows)",
              len(overdue) >= 1 and not any(said_twice(c) for c in overdue),
              str([c["line"] for c in overdue if said_twice(c)]))
        # W-44: `system` is the detector's channel name, not a word a reader knows; it was the bare
        # first thing in an opened row. The channels a person recognises still show.
        system_rows = [c for c in cards if next((w for w in FIXTURE_INBOX if w["id"] == c["id"]
                                                  and w["kind"] == c["kind"]), {}).get("channel") == "system"]
        show_system = lambda c: any(t.lower() == "system" for t in c["chips"])
        check(f"W-44: an opened row never shows the bare word 'system' (walked {len(system_rows)} rows "
              f"whose channel IS system, {sum(len(c['chips']) for c in cards)} chips)",
              len(system_rows) >= 1 and not any(show_system(c) for c in cards),
              str([c["chips"] for c in system_rows]))
        check("W-44: ...while a recognisable channel (1:1, email, calendar) still shows",
              any(set(c["chips"]) & {"1:1", "email", "calendar"} for c in cards), str([c["chips"] for c in cards][:4]))
        check("PLANT: a 'system' chip is caught by the same predicate", show_system({"chips": ["system"]}))
        check("PLANT: the old line '... · 16 days overdue' is caught by the same predicate",
              said_twice({"line": "Was due Wed Oct 28, 7:30 pm · 16 days overdue"})
              and not said_twice({"line": "Was due Wed Oct 28, 7:30 pm"}))
        aged = [c for c in cards if c["age"]]
        check("the age is counted from waiting_since_utc and agrees with it (derived, not typed)",
              aged and all(c["ageAt"] == words[c["id"]]["waiting_since_utc"]
                           and c["age"] == age_words(c["ageAt"]) for c in aged if c["id"] in words),
              str([(c["id"], c["age"], c["ageAt"]) for c in aged][:3]))
        check("a row with no waiting_since_utc shows no age at all (not a guessed one)",
              all(c["age"] is None for c in cards if c["id"] in words and not words[c["id"]]["waiting_since_utc"])
              and any(not words[c["id"]]["waiting_since_utc"] for c in cards if c["id"] in words))
        check("the age's tooltip speaks the local time", all(
              (c["ageTip"] or "").startswith("Waiting since ") and ("am" in c["ageTip"] or "pm" in c["ageTip"])
              for c in aged))
        check("the 9-day silent thread reads '9 days', from its own waiting_since_utc",
              any(c["id"] == 412 and c["age"] == "9 days" for c in cards),
              str([(c["id"], c["age"]) for c in cards if c["id"] == 412]))
        check("W-40: an opened row leads with one plain sentence of why it is here",
              all(c["lead"] == words[c["id"]]["display_why"] for c in cards if c["id"] in words),
              str([(c["id"], c["lead"]) for c in cards][:2]))
        conflicts = [c for c in cards if c["kind"] == "conflict" and c["id"] in words]
        check("the detector's original note is kept verbatim behind 'Show the original note'",
              conflicts and all(
                  c["origLabel"] == "Show the original note" and c["orig"] ==
                  next(w for w in FIXTURE_INBOX if w["id"] == c["id"] and w["kind"] == "conflict")["summary"]
                  for c in conflicts), str([(c["id"], c["origLabel"]) for c in conflicts][:3]))
        check("no snake_case kind is on screen as a row's title, line or label",
              not any(re.search(r"[a-z]+_[a-z]+", c["title"] + c["line"] + c["label"]) for c in cards))

    # -------------------------------------------------------- workspace nav
    goto("timeline")
    page.wait_for_selector(".app-main > *")
    page.wait_for_timeout(300)
    tb = text()
    check("timeline shows coverage notes", page.locator(".notes").count() > 0)
    if profile in ("live", "live-brief"):
        notes_sig, thread_sig = surface_sig(page, ".notes"), surface_sig(page, ".thread")
        check("timeline: coverage strip and threads share one transparency recipe",
              notes_sig is not None and notes_sig == thread_sig
              and "blur" in (notes_sig[1] or ""),
              f"notes {notes_sig} vs thread {thread_sig}")
        check("timeline rendered hour groups", page.locator(".hour").count() >= 1)
        check("timeline explains its clock in plain language",
              "corrected clock" in tb and "wall-clock" in tb)
        check("timeline does not print SQL identifiers",
              "occurred_at" not in tb and "time_basis" not in tb and "v_timeline" not in tb)
        check("timeline offers bounded windows", "Last 3 days" in tb or "3 days" in tb)
    for _pos in ("top", "mid", "bottom"):
        page.evaluate("""(pos) => { const m = document.querySelector('.app-main');
          m.scrollTop = pos === 'top' ? 0 : pos === 'mid' ? m.scrollHeight / 2 : m.scrollHeight; }""", _pos)
        page.wait_for_timeout(220)
        assert_no_text_in_fade(page, f"{profile}/timeline@{_pos}", dsf=DSF)
    page.evaluate("()=>{document.querySelector('.app-main').scrollTop = 0}")
    page.wait_for_timeout(150)

    if shots:
        page.screenshot(path=os.path.join(SHOTS, f"{profile}-timeline.png"), full_page=True)

    goto("infra")
    page.wait_for_selector(".app-main > *")
    page.wait_for_timeout(300)
    ib = text()
    check("infra shows coverage notes", page.locator(".notes").count() > 0)
    if profile in ("live", "live-brief"):
        notes_sig, tile_sig = surface_sig(page, ".notes"), surface_sig(page, ".tile")
        check("infra: coverage strip and collector tiles share one transparency recipe",
              notes_sig is not None and notes_sig == tile_sig
              and "blur" in (notes_sig[1] or ""),
              f"notes {notes_sig} vs tile {tile_sig}")

    # Our own ingest run (`source: 'lifeos'`) must never be presented as one of the upstream
    # collectors: it writes this read model, it does not read anyone else's store.
    own = page.evaluate("""() => {
      const has = !!document.querySelector('.ownwork');
      const tileNames = [...document.querySelectorAll('.tile__name')].map(n => n.textContent);
      return {block: has,
              asCollector: tileNames.some(n => /lifeos/i.test(n)),
              tiles: tileNames.length};
    }""")
    if page.locator(".ownwork").count() or profile not in ("empty", "notgen", "error"):
        check("our own ingest run is not presented as an upstream collector",
              not own["asCollector"], str(own))
        check("our own ingest run is shown as our own work",
              page.locator(".ownwork").count() == 1, str(own))
    # ...and it must say which of the contract's three states it is, in words and in colour
    # (W-27; the shape W-3 could not close). Runs on every profile that serves one.
    assert_ownwork_honesty(page, profile)
    if profile in ("live", "live-brief"):
        check("infra nests collectors under their source", page.locator(".kids").count() >= 1)
        check("infra renders an UNKNOWN window for the dead collector",
              "UNKNOWN" in ib)
        check("infra does not print a row count for the dead collector",
              "rows visible to us" in ib)
        # UNKNOWN and empty must be different objects
        check("UNKNOWN window is its own element",
              page.locator(".window--unknown").count() >= 1)
        check("UNKNOWN window carries no digits",
              all(not any(c.isdigit() for c in (e.text_content() or ""))
                  for e in page.locator(".window--unknown").all()))
    for _pos in ("top", "mid", "bottom"):
        page.evaluate("""(pos) => { const m = document.querySelector('.app-main');
          m.scrollTop = pos === 'top' ? 0 : pos === 'mid' ? m.scrollHeight / 2 : m.scrollHeight; }""", _pos)
        page.wait_for_timeout(220)
        assert_no_text_in_fade(page, f"{profile}/infra@{_pos}", dsf=DSF)
    page.evaluate("()=>{document.querySelector('.app-main').scrollTop = 0}")
    page.wait_for_timeout(150)

    if shots:
        page.screenshot(path=os.path.join(SHOTS, f"{profile}-infra.png"), full_page=True)

    # ------------------------------------------------------------- brief
    page.goto(f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab=brief",
              wait_until="domcontentloaded")
    page.wait_for_selector(".app-main > *")
    page.wait_for_timeout(300)
    bb = text()
    if profile in ("live", "empty", "notgen"):
        check("brief renders a first-run state, not a blank card",
              "no brief yet" in bb.lower() or "NOT GENERATED" in bb)
        check("brief explains WHY it is empty in plain language",
              "never built" in bb.lower() or "nothing writes a brief" in bb.lower())
        check("brief does not name tables in the panel a person reads",
              "brief_topic" not in bb and "app-written" not in bb)
    if profile == "live-brief":
        check("published brief renders its headline", page.locator(".brief__headline").count() == 1)

        # ---- 1. window_start_utc: null is the FIRST-RUN answer --------------
        wl = page.locator(".brief__window")
        wtxt = wl.inner_text() if wl.count() else ""
        check("a null window_start_utc renders a real first-run sentence",
              wl.count() == 1 and "first brief" in wtxt.lower(), repr(wtxt[:90]))
        check("the first-run window says 24 hours", "24 hours" in wtxt.lower(), repr(wtxt[:90]))
        check("no empty/NaN/undefined/null leaks into the window line",
              not any(t in wtxt for t in ("NaN", "undefined", "null"))
              and wtxt.strip() != "", repr(wtxt[:90]))
        check("the window line carries a real UTC instant for its cut-off",
              wl.locator("time[datetime]").count() >= 1
              and all((wl.locator("time[datetime]").nth(i).get_attribute("datetime") or "").endswith("Z")
                      for i in range(wl.locator("time[datetime]").count())))

        # ---- live-shape assertions: the 2026-11-04 published brief -------------
        # These describe the CURRENT generator output and are asserted on the rendered
        # DOM. They are pinned to the fixture (which serves the same shape); the live
        # equivalents are asserted by `run_live_brief_shape()` when a real API is up.
        heads = page.evaluate(
            "()=>[...document.querySelectorAll('.brief__section')].map(h=>h.textContent)")
        check("exactly four sections in position order, no duplicates",
              heads == ["Waiting on me", "Today", "Household", "Infra"], str(heads))
        btext = page.locator(".brief__body").inner_text()
        check("no heading renders as literal markdown", "##" not in btext)
        check("no bare counter line leaks into prose",
              not re.search(r"(?m)^\s*\d+\s+item\(s\)\s*:?\s*$", btext),
              "found an 'N item(s)' scaffolding line")
        # Coverage admissions must be distinct, visible elements — not merged into whatever
        # sentence preceded them. Measured on the live brief: all four were in the DOM but
        # two were buried mid-paragraph, so counting `> p` found zero of them.
        cav_rendered = page.evaluate(r"""() => {
          const els = [...document.querySelectorAll('.brief__caveat')].map(e => e.textContent.trim());
          const v = window.__lifeos_views.brief || {};
          const src = ((v.results || [])[0] || {}).body || '';
          const payload = src.split('\n').map(l => l.trim())
            .filter(l => /^CAVEAT:/i.test(l)).length;
          return {els: els.length, distinct: new Set(els).size, payload};
        }""")
        check("every coverage admission renders as its own distinct element",
              cav_rendered["els"] == cav_rendered["payload"]
              and cav_rendered["distinct"] == cav_rendered["payload"]
              and cav_rendered["payload"] > 0, str(cav_rendered))

        # The generator is fixing the sentinel's DEFINITION on its own side; the client
        # translation is now defence in depth, and this asserts it as a CLIENT PROPERTY:
        # whatever the stored body contains, the token must never reach the screen. The
        # fixture deliberately still serves the token, so this fails if the client
        # translation is ever removed on the grounds that "the generator fixed it".
        sentinel_src = page.evaluate(
            "()=>{const v=window.__lifeos_views.brief||{};"
            "return ((v.results||[])[0]||{}).body || '';}")
        check("the fixture body still carries the raw token (so the guard is exercised)",
              "NOTHING_NEEDS_YOU_TODAY" in sentinel_src)
        check("CLIENT PROPERTY: the sentinel token never reaches the screen",
              "NOTHING_NEEDS_YOU_TODAY" not in btext, "token leaked into rendered prose")
        check("the empty section reads as a sentence",
              page.locator(".brief__empty-section").count() == 1
              and "needs you today" in page.locator(".brief__empty-section").inner_text(),
              page.locator(".brief__empty-section").inner_text()
              if page.locator(".brief__empty-section").count() else "no sentinel rendered")

        # Same class, second marker. The generator no longer stores `[event:N]` / `[conflict:N]`
        # traceability tags (docs/17 decision 9), but a body written by an older build still
        # contains them, and ids already travel in event_ids/conflict_ids. A raw tag printed to
        # a reader is machine vocabulary in prose — exactly the token defect one line above.
        # The fixture still serves tags so this stays exercised either way.
        check("the fixture body still carries traceability tags (so the guard is exercised)",
              "[event:" in sentinel_src and "[conflict:" in sentinel_src,
              "fixture lost its tags; this check would pass vacuously")
        leaked = re.findall(r"\[(?:event|conflict):\d+\]", btext)
        check("CLIENT PROPERTY: no traceability tag reaches the screen",
              not leaked, f"rendered tags: {leaked[:4]}")

        # ---- 3. a `failed` brief in the data must not change the screen ----
        # The route serves only status='published'; this asserts the rendering side: the
        # failed row's own text must not appear, and the published one must.
        check("the failed brief's text never reaches the screen",
              "rejected" not in bb.lower() and "FAILED" not in bb,
              "failed-brief copy found in the brief panel")
        check("a published brief shows the published one", "PUBLISHED" in bb)

        # ---- length: the real brief is ~340 words --------------------------
        # Derived from the payload, not a hardcoded 340: the body length is the fixture's
        # (rule 9 — a hand-written expectation can encode the very drift it should catch).
        body = page.locator(".brief__body")
        payload_words = page.evaluate(
            "()=>{const v=window.__lifeos_views.brief||{};"
            "const b=(v.results||[])[0]||{};return (b.body||'').split(/\\s+/).length;}")
        rendered_words = len(body.inner_text().split()) if body.count() else 0
        check("the whole body renders (no truncation)",
              body.count() == 1 and rendered_words >= payload_words * 0.95,
              f"{rendered_words} rendered vs {payload_words} in the payload")

        # `word_count` must AGREE with the body it labels. The column used to be a GENERATED
        # column that counted SPACES, so it read 349 beside a 366-word body; it is now written
        # by the generator. Asserting agreement (not a literal) is what survives the number
        # moving — and it catches the reverse drift too.
        wc = page.evaluate(
            "()=>{const v=window.__lifeos_views.brief||{};"
            "const b=(v.results||[])[0]||{};return {count:b.word_count,"
            "body:(b.body||'').split(/\\s+/).filter(Boolean).length};}")
        if isinstance(wc.get("count"), int):
            check("the printed word_count agrees with the body it labels",
                  abs(wc["count"] - wc["body"]) <= max(2, wc["body"] * 0.02),
                  f"word_count={wc['count']} vs body words={wc['body']}")
            chip_txt = page.locator(".brief__foot").inner_text()
            check("the screen prints the payload's count, not one it computed itself",
                  f"{wc['count']} words" in chip_txt, chip_txt.replace("\n", " | "))
        geom = page.evaluate("""() => {
          const m = document.querySelector('.app-main');
          const b = document.querySelector('.brief__body');
          return {overflowX: document.documentElement.scrollWidth > innerWidth,
                  bodyH: b ? Math.round(b.getBoundingClientRect().height) : null,
                  mainScrolls: m.scrollHeight > m.clientHeight};
        }""")
        check("a long brief does not overflow horizontally", not geom["overflowX"], str(geom))
        check("a long brief scrolls the pane rather than spilling",
              geom["mainScrolls"] and geom["bodyH"] and geom["bodyH"] > 300, str(geom))
        # the live 2026-11-04 brief measured 368 rendered words / 1248px body — assert the
        # order of magnitude so a silent layout collapse is caught, without pinning a
        # number that legitimately changes with every regenerated brief
        check("body height is in the hundreds of px, not collapsed or runaway",
              geom["bodyH"] and 400 <= geom["bodyH"] <= 4000, f"bodyH={geom['bodyH']}")

        # ---- two clocks must never be ordered together ---------------------
        # The brief cites conflict ids (detector clock) and an event id (event clock).
        # The client must not put them in one sortable list; it shows counts only.
        clocks = page.evaluate("""() => {
          const times = [...document.querySelectorAll('#app-main time[datetime]')]
            .map(t => t.getAttribute('datetime'));
          return {count: times.length, unique: [...new Set(times)].length};
        }""")
        check("the brief screen renders no mixed-clock row list",
              page.locator(".brief__foot .meta").count() >= 1
              and clocks["count"] <= 2,
              f"{clocks['count']} instants on screen: {clocks}")
        # ---- 2. brief_date is never turned into an instant -----------------
        # `brief_date` is a LOCAL calendar day, deliberately unsuffixed and not a
        # timestamp (§3). Parsing it makes a local day into a UTC instant, which is the
        # original bug in a new place. The guard has two halves: no rendered <time> may
        # carry the bare date, and no rendered instant may have been derived from it.
        date_leak = page.evaluate(r"""() => {
          const bad = [];
          for (const t of document.querySelectorAll('#app-main time[datetime]')) {
            const d = t.getAttribute('datetime') || '';
            if (/^\d{4}-\d{2}-\d{2}$/.test(d)) bad.push(d);
          }
          return bad;
        }""")
        check("no <time datetime> is a bare brief_date (it is a day, not an instant)",
              not date_leak, str(date_leak[:3]))
        parsed_date = page.evaluate("""() => {
          const d = window.__lifeos_briefDateParsed || null;
          return d;
        }""")
        check("the client never Date.parse'd brief_date",
              parsed_date is None, repr(parsed_date))

        check("provenance counts come from the top-level arrays (1 event, 3 conflicts)",
              "1 event" in page.locator(".brief__foot").inner_text()
              and "3 conflicts" in page.locator(".brief__foot").inner_text(),
              page.locator(".brief__foot").inner_text())
        # topics describe what the FIRST brief would be made of; beside a published brief
        # they would be noise, so the block must be absent. (The 2026-11-04 `infra` topic
        # grew to 7 sources / kinds=["stale_source"]; the client renders `sources`
        # generically, so that change needs no client work -- asserted rather than assumed.)
        check("topic scaffolding does not appear beside a published brief",
              page.locator(".topiclist").count() == 0)
    if profile in ("empty", "notgen"):
        # the first-run panel IS where topics render; assert the block agrees with its
        # payload rather than the text being hardcoded
        tl = page.locator(".topiclist")
        check("first-run panel lists the configured topics", tl.count() == 1)
        if tl.count():
            shown = page.evaluate("""() => {
              const v = window.__lifeos_views.brief || {};
              return {payloadTopics: (v.topics || []).length,
                      renderedTopics: document.querySelectorAll('.topiclist li').length};
            }""")
            check("rendered topic count agrees with the payload",
                  shown["payloadTopics"] == shown["renderedTopics"], str(shown))
    if profile == "blank":
        check("brief with no status is a loud defect",
              "NO STATUS" in bb and "failure mode" in bb)
    if shots:
        page.screenshot(path=os.path.join(SHOTS, f"{profile}-brief.png"), full_page=True)

    # --------------------------------------------------------------- ask
    page.goto(f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab=ask",
              wait_until="domcontentloaded")
    page.wait_for_selector(".app-main > *")
    ab = text()
    check("ask is a stated placeholder, not a dead link",
          "NOT IN V1" in ab and "not built" in ab.lower())

    # ---------------------------------------------------------- settings
    goto("queue")
    page.locator("#settings-open").click()
    page.wait_for_timeout(300)
    sb = text()
    check("settings is a bottom sheet, not a page",
          page.locator("#settings-sheet").is_visible()
          and page.evaluate("location.pathname") == "/")
    check("settings is honest about brief/ask", "not generated" in sb and "not in v1" in sb)
    if shots:
        page.screenshot(path=os.path.join(SHOTS, f"{profile}-settings.png"))
    page.keyboard.press("Escape")
    page.wait_for_timeout(260)
    check("settings closes on Escape", not page.locator("#settings-sheet").is_visible())

    # ------------------------------------------------- crossref via the UI
    if profile in ("live", "live-brief", "apishape"):
        goto("brief")
        btn = page.locator("button:has-text('Cross-references')").first
        if btn.count():
            btn.click()
            page.wait_for_timeout(500)
            cb = page.locator("#sheet-body").inner_text()
            check("crossref says it is experimental", "EXPERIMENTAL" in cb)
            check("name_coincidence is rendered as 'possibly related'",
                  "Possibly related" in cb or "POSSIBLY RELATED" in cb)
            check("name_coincidence is visually distinct (own class)",
                  page.locator(".xref--coincidence").count() >= 1)
            check("real crossref is visually distinct (own class)",
                  page.locator(".xref--real").count() >= 1)
            check("the coincidence caveat is stated",
                  "nothing here says this message is" in cb)
            # §4 rule 7: the delta must be computed from `*_utc` columns. The old view
            # joined on the corrected instant but PROJECTED the raw one, so all 390 real
            # rows read "5 h before the meeting" for a message that arrived at it. Pin a
            # fixture row's sign AND magnitude so a regression is caught by a test rather
            # than by a reader thinking the time looks odd.
            delta = page.evaluate(r"""() => {
              const out = [];
              for (const a of document.querySelectorAll('.xref')) {
                const m = /(\d+(?:\.\d+)?)\s*(m|h|d|w)\s+(before|after)/i.exec(a.textContent || '');
                if (m) {
                  const unit = m[2].toLowerCase();
                  const mult = unit === 'h' ? 60 : unit === 'd' ? 1440 : unit === 'w' ? 10080 : 1;
                  out.push({minutes: (m[3].toLowerCase() === 'before' ? -1 : 1) * (+m[1] * mult),
                            basis: a.dataset.basis, text: m[0]});
                }
              }
              return out;
            }""")
            real = [d for d in delta if d["basis"] == "person_time_window"]
            check("crossref shows a real delta for the real cross-reference", bool(real), str(delta))
            if real:
                # Fixture: the agenda mail is 1620 min (27 h) before the block. The
                # bug being guarded against shifted every row by the timezone offset
                # (300-360 min), which would land this row at ~-1290 or ~-1320, i.e. a
                # DIFFERENT unit ("21h") -- so the rendered bucket itself is the signal.
                # Assert on the RENDERED text: the display rounds, so comparing its
                # minute value to the exact field would test rounding, not correctness.
                got = abs(real[0]["minutes"])
                check("crossref delta has the right sign (message before the block)",
                      real[0]["minutes"] < 0, str(real[0]))
                check("crossref delta renders 27h as '1.1d before' (days keep a decimal)",
                      real[0].get("text", "").strip().lower() == "1.1d before",
                      str(real[0].get("text")))
                # A +-300..360 min shift is the exact signature of the fixed bug: it
                # would render this 27h gap as '21h' or '22h before' instead.
                coin = [d for d in delta if d["basis"] == "name_coincidence"]
                check("a name-coincidence shows NO delta (it asserts no temporal link)",
                      not coin, str(coin))
                check("crossref delta is not off by the timezone offset",
                      "1.1d" in (real[0].get("text") or "")
                      and abs(got - 1620) < 0.6 * 1440, str(real[0]))

            # ---- amended §3: every item carries its own instants --------------
            items = page.evaluate("""() => [...document.querySelectorAll('.xref')].map(a => {
              const t = a.querySelector('time[datetime]');
              return {
                hasInstant: !!t,
                datetime: t ? t.getAttribute('datetime') : null,
                trustworthy: a.dataset.trustworthy,
                relatedAtUtc: a.dataset.relatedAtUtc,
                basis: a.dataset.basis};
            })""")
            check("every crossref row shows an absolute instant, not only a delta",
                  items and all(i["hasInstant"] for i in items),
                  str([(i["basis"], i["hasInstant"]) for i in items]))
            check("the instant rendered is the item's own related_at_utc",
                  items and all(i["datetime"] == i["relatedAtUtc"] for i in items),
                  str([(i["datetime"], i["relatedAtUtc"]) for i in items]))
            check("a checked row is marked trustworthy",
                  items and all(i["trustworthy"] == "yes" for i in items))

            check("crossref admits an empty result is typical",
                  "0–1 real matches" in cb or "usual result" in cb)
            check("shared person renders as a name, never [object Object]",
                  "[object Object]" not in page.inner_text("#sheet-body"))
            injection_probe(page, port, f"{profile}/crossref")
            check(f"{profile}: crossref quote-probe rendered as literal text",
                  '"><img src=x onerror=' in page.inner_text("#sheet-body"),
                  repr(page.inner_text("#sheet-body")[:80]))
            if profile == "apishape":
                check("API-SHAPE: nested shared_person.name is used",
                      "shared person · ALICE" in cb)

            # §3: if recomputed != reported, the payload is untrustworthy and the delta
            # must not be rendered. Drive it through the app's own openCrossref path.
            page.evaluate("()=>window.__lifeos_openXref(9104)")
            page.wait_for_timeout(800)
            sus = page.evaluate(r"""() => {
              const a = document.querySelector('.xref');
              if (!a) return null;
              return {trustworthy: a.dataset.trustworthy,
                      text: a.innerText,
                      hasDelta: /\d+\s*(m|h|d|w)\s+(before|after)/i.test(a.innerText)};
            }""")
            check("a row whose delta contradicts its instants is marked untrustworthy",
                  sus and sus["trustworthy"] == "no", str(sus and sus["trustworthy"]))
            check("an untrustworthy row does NOT render the unverifiable delta",
                  sus and not sus["hasDelta"], str(sus and sus["text"][:90]))
            check("an untrustworthy row says why, in words",
                  sus and "disagree" in sus["text"].lower(), str(sus and sus["text"][:110]))
            check("an untrustworthy row still shows its own instant",
                  sus and "UNVERIFIED" in sus["text"])

            if shots:
                page.screenshot(path=os.path.join(SHOTS, "crossref-sheet.png"))

    # ------------------------------------------------------- degradation
    if profile == "empty":
        check("EMPTY: queue explains itself instead of going blank",
              page.locator(".empty").count() >= 1 and page.locator(".empty--quiet, .empty--partial, .empty--unknown").count() >= 1)
        check("EMPTY: notes strip still present", page.locator(".notes").count() > 0)
        # A dead feed is present, so the empty box must be the UNKNOWN one, never the
        # calm one. Asserting on the class is the reliable form of this.
        check("EMPTY: uses the UNKNOWN treatment, not the quiet one",
              page.locator(".empty--unknown").count() >= 1
              and page.locator(".empty--quiet").count() == 0)
        check("EMPTY: names the collector responsible",
              "kdeconnect" in page.locator(".empty--unknown").first.inner_text())
    if profile == "blank":
        check("BLANK: missing data_notes is called out", "COVERAGE UNKNOWN" in body)
        check("BLANK: never renders a calm empty panel",
              page.locator(".empty--quiet").count() == 0)
    if profile == "error":
        check("ERROR: failure is loud, not an empty list",
              "NO ANSWER" in body and page.locator(".empty--quiet").count() == 0)

    if profile == "scoped":
        goto("infra")
        page.wait_for_selector(".tile")
        page.wait_for_timeout(350)
        check("SCOPED: source rows stay at the top level, not flattened",
              page.locator(".tile").count() == 7)
        check("SCOPED: a parentless collector is listed, not dropped",
              "orphan:macrodroid" in text() and "without a parent feed" in text())

    # ------------------------------------------------- composition (recovered 2026-11-04)
    # The header is the reference edge for the first section and for `.hour__head`'s
    # sticky top. It was 60px tall while its own content was 66px, so the flex item
    # shrank and the subtitle's last 6px were covered by the first section (measured
    # 2026-11-05). Assert the box contains its content, on the screen with a subtitle.
    goto("queue")
    hdr = page.evaluate("""() => {
      const h = document.querySelector('.app-header');
      return {h: h.getBoundingClientRect().height, ch: h.clientHeight, sh: h.scrollHeight};
    }""")
    check(f"{profile}: the header contains its own content", hdr["sh"] <= hdr["ch"] + 1,
          str(hdr))

    goto("today")
    assert_visual_reality(page, profile)
    # W-71: The deck now holds two honest modules (Weather + Up next calendar), so it scrolls
    # horizontally with an 86% peek while Today itself never overflows.
    check(f"{profile}: Today still has its deck", page.locator(".today .deck").count() == 1)
    deck_fit = page.evaluate(
        "() => { const d = document.querySelector('.deck'), m = d && d.querySelector('.module');"
        " return d && m ? {sw: d.scrollWidth, cw: d.clientWidth, mw: m.getBoundingClientRect().width,"
        " pad: parseFloat(getComputedStyle(d).paddingLeft) + parseFloat(getComputedStyle(d).paddingRight)} : null; }")
    check(f"{profile}: two-module deck peeks horizontally (86% width, deck scrolls inside column)",
          deck_fit is not None and deck_fit["mw"] < deck_fit["cw"] - deck_fit["pad"] - 8
          and deck_fit["sw"] > deck_fit["cw"] + 20, json.dumps(deck_fit))
    check(f"{profile}: every module names itself", page.evaluate(
        "() => [...document.querySelectorAll('.module')].every("
        " m => (m.querySelector('.module__title') || {}).textContent)"))
    # A module with no data behind it is the failure mode of a deck: the card stays and
    # the content goes. Assert each card carries a body, or the stated empty sentence.
    check(f"{profile}: no module is an empty shell", page.evaluate(
        "() => [...document.querySelectorAll('.module')].every(m =>"
        " m.innerText.trim().length > (m.querySelector('.module__title')||{textContent:''}).textContent.length + 8)"))
    # Five honest modules since W-103: Weather (open-meteo), Up next (GET /calendar), Mail (GET /mail), Meals (GET /meals), and Watch (GET /media).
    page.wait_for_selector(".today .module", timeout=8000)
    check(f"{profile}: Today carries its five honest overlay modules (Weather, Up next, Mail, Meals, Watch)",
          page.locator(".today .module").count() == 5,
          str(page.locator(".today .module").count()))
    mod_titles = [t.strip() for t in page.locator(".today .module .module__title").all_inner_texts()]
    check(f"{profile}: Weather leads the deck, followed by Up next, Mail, Meals, and Watch",
          mod_titles == ["Weather", "Up next", "Mail", "Meals", "Watch"], str(mod_titles))
    cal_text = page.locator(".today .module").nth(1).inner_text()
    check(f"{profile}: Up next calendar module never prints a raw UTC stamp",
          re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", cal_text) is None, cal_text[:120])
    if profile in ("empty", "notgen", "error"):
        low_cal = cal_text.lower()
        check(f"{profile}: Up next states the gap when calendar is missing or failing",
              any(w in low_cal for w in ("unknown", "could not", "not reporting", "nothing scheduled")),
              cal_text[:120])
    else:
        check(f"{profile}: Up next lists upcoming calendar events",
              page.locator(".today .cal-row:not(.mail-row):not(.meal-row)").count() >= 2 and "Block with ALICE" in cal_text,
              cal_text[:140])
    mail_text = page.locator(".today .module").nth(2).inner_text()
    check(f"{profile}: Mail module never prints a raw UTC stamp",
          re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", mail_text) is None, mail_text[:120])
    if profile in ("empty", "notgen", "error"):
        low_mail = mail_text.lower()
        check(f"{profile}: Mail states the gap when email feed is missing or failing",
              any(w in low_mail for w in ("unknown", "could not", "not reporting")),
              mail_text[:120])
    else:
        check(f"{profile}: Mail lists recent emails",
              page.locator(".today .mail-row").count() >= 2 and "ALICE" in mail_text,
              mail_text[:140])
    meals_text = page.locator(".today .module").nth(3).inner_text()
    check(f"{profile}: Meals module never prints a raw UTC stamp",
          re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", meals_text) is None, meals_text[:120])
    if profile in ("empty", "notgen", "error"):
        low_meals = meals_text.lower()
        check(f"{profile}: Meals states the gap when meal app is missing or failing",
              any(w in low_meals for w in ("unknown", "could not", "not reporting")),
              meals_text[:120])
    else:
        check(f"{profile}: Meals lists dinners from meals.example.com",
              page.locator(".today .meal-row").count() >= 2 and "meals.example.com" in meals_text,
              meals_text[:160])
    watch_text = page.locator(".today .module").nth(4).inner_text()
    check(f"{profile}: Watch module never prints a raw UTC stamp",
          re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", watch_text) is None, watch_text[:120])
    if profile in ("empty", "notgen", "error"):
        low_watch = watch_text.lower()
        check(f"{profile}: Watch module states the gap when media curator is missing or failing",
              any(w in low_watch for w in ("unknown", "could not", "not run yet")),
              watch_text[:120])
    else:
        check(f"{profile}: Watch module lists curated picks and link to Watch shelf",
              page.locator(".today .watch-mod-row").count() >= 2 and "Open Watch shelf" in watch_text,
              watch_text[:160])
    weather_text = page.locator(".today .module").first.inner_text()
    if page.locator(".weather__temp").count():
        temp = page.locator(".weather__temp").first.inner_text().strip()
        # Derived from the row the client read (rule 9): a number plus a caption, never a
        # raw UTC stamp on screen.
        check(f"{profile}: Weather shows a temperature and an observation age",
              re.fullmatch(r"-?\d+°[FC]", temp) is not None and "observed" in weather_text,
              f"{temp!r} / {weather_text[:100]!r}")
        check(f"{profile}: Weather never prints a raw UTC stamp",
              re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", weather_text) is None,
              weather_text[:120])
        if profile == "weather-stale":
            check("WEATHER: a stale snapshot keeps its number and says it is stale",
                  "stale snapshot" in weather_text, weather_text[:120])
    else:
        # No number is a stated reason: absent ("unknown"), unreadable ("could not"),
        # or malformed ("malformed"). A blank card, or the word "clear", fails here.
        low = weather_text.lower()
        check(f"{profile}: no weather number comes with a stated reason",
              any(word in low for word in ("unknown", "could not", "malformed")),
              weather_text[:120])
    # The deck is a scroll axis, but it must not be WIDER than the column it sits in.
    # Measured 2026-11-05: `.today` padding was --sp-3 while the deck's negative margin
    # was --sp-4, so the deck poked 2px past each edge and the first module began at
    # x=24 while the counts began at x=30. Both are one-token alignment defects and both
    # read as "the card is not lined up with the screen". The split is asserted because
    # either half alone would still look wrong.
    deck_geom = page.evaluate("""() => {
      const t = document.querySelector('.today');
      const d = document.querySelector('.deck');
      const m = document.querySelector('.module');
      const c = document.querySelector('.count');
      if (!t || !d || !m || !c) return null;
      const mr = m.getBoundingClientRect(), cr = c.getBoundingClientRect();
      return {
        todayOverflow: t.scrollWidth - t.clientWidth,
        moduleLeft: Math.round(mr.left), countLeft: Math.round(cr.left),
      };
    }""")
    check(f"{profile}: the deck stays inside Today's column",
          deck_geom is not None and deck_geom["todayOverflow"] <= 1, str(deck_geom))
    check(f"{profile}: the first module shares the content gutter",
          deck_geom is not None and abs(deck_geom["moduleLeft"] - deck_geom["countLeft"]) <= 1,
          str(deck_geom))
    # These exist because the suite verified correctness for weeks and never once asked
    # whether the thing LOOKED like the product. Each was planted before it was made.
    if profile in ("live", "live-brief", "noisy"):
        goto("today")
        page.wait_for_selector(".today__greeting", timeout=8000)
        fam = page.locator(".today__greeting").evaluate("e => getComputedStyle(e).fontFamily")
        size = page.locator(".today__greeting").evaluate("e => parseFloat(getComputedStyle(e).fontSize)")
        check("HOME: the greeting is the largest text on the surface", size >= 28, f"{size}px")
        check("HOME: it is set in the serif the app itself ships", "Hedvig" in fam, fam[:60])
        check("HOME: body copy is Inter, the app's own UI face",
              "Inter" in page.evaluate("getComputedStyle(document.body).fontFamily"))
        # W-46: the line that used to sit above the greeting ("Daily Brief · <date>") named the app's own
        # brief, which has left Today. Nothing replaces it: the greeting is the first thing in the column
        # and the debrief card is the second (the order itself is asserted in `assert_debrief_home`).
        first_child = page.evaluate("() => { const t = document.querySelector('.today');"
                                    " return t && t.firstElementChild ? t.firstElementChild.className : null; }")
        check("HOME: the greeting is the first thing on Today; no brief line sits above it",
              first_child == "today__greeting" and page.locator(".today__meta").count() == 0,
              str(first_child))
        check("HOME: Today carries the wordmark, not a dashboard title",
              page.locator("#screen-title").inner_text().strip() == "lifeos",
              page.locator("#screen-title").inner_text())
        check("HOME: the wash is keyed to a STATED time of day, never an assumed sky",
              page.evaluate("document.documentElement.dataset.tod")
              in ("morning", "day", "evening", "night"))
        capped = page.locator(".count__n").first.inner_text().strip()
        check("HOME: a capped page reads as capped, never as a total",
              capped.isdigit() or capped.endswith("+"), capped)
        feeds = page.locator(".count__n").nth(1).inner_text().strip()
        check("HOME: the feeds count is derived from data_notes, not invented",
              re.fullmatch(r"\d+/\d+", feeds) is not None and feeds != "0/0", feeds)

        goto("records")
        check("RECORDS: the working surfaces and the app's own brief sit behind one control",
              [t.inner_text().strip() for t in page.locator(".segmented--records .seg").all()]
              == ["Queue", "Timeline", "Ledger", "Prep", "Infra", "Brief"],
              str([t.inner_text().strip() for t in page.locator(".segmented--records .seg").all()]))
        page.locator('.seg[data-records-tab="infra"]').click()
        page.wait_for_selector(".tile", timeout=8000)
        check("RECORDS: Infra renders inside Records, unchanged",
              page.locator(".tile").count() >= 1)
        # W-46: the brief left Today, and its reading view must still be reachable (it is retired later).
        page.locator('.seg[data-records-tab="brief"]').click()
        brief_view = seen(page, ".brief, .firstrun")
        check("RECORDS: the app's own brief is still reachable under Records > Brief",
              brief_view and page.locator(".seg.is-on").inner_text().strip() == "Brief",
              page.locator(".app-main").inner_text()[:80])

    # W-41. Before the dismissals further down: `noisy` retires an alarm thread for good.
    if profile in ("live", "noisy"):
        assert_today_waiting(page, profile, goto)
    if profile == "live":
        assert_today_quiet(page, profile, goto)
        assert_debrief_home(page, profile, goto)
    if profile in ("empty", "notgen", "blank", "error"):
        assert_today_empty(page, profile, goto)
        assert_debrief_absent(page, profile, goto)
    if profile in ("live", "noisy", "live-audio"):
        assert_today_uncovered(page, profile, goto)
    if profile in ("live-brief", "stale-brief", "live-audio", "empty", "notgen", "blank", "error"):
        # The profiles that DO have a brief (published, stale, with audio) are the ones that prove it is
        # gone from Today; the others prove nothing of it is left behind either.
        goto("today")
        rem = page.evaluate(TODAY_BRIEF_REMNANTS_JS, False)
        check(f"W-46 {profile}: Today carries none of the app's own brief", not brief_remnants(rem), json.dumps(rem))

    if profile == "live-brief":
        # The published brief (brief.id=5, 2026-11-05) carried a 79-char slash-joined
        # column list inside a CAVEAT. It set the module's min-content width to 618px on
        # a 390px viewport, so the card ran off-screen instead of wrapping. `anywhere`
        # is the fix; this plants the same class of token so a regression cannot pass. W-46 moved the
        # brief from Today's deck to its own screen (Records > Brief), so the card is the `.brief` article.
        page.goto(f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab=brief",
                  wait_until="domcontentloaded")
        page.wait_for_selector(".brief__body", timeout=8000)
        long_token = "tier/confidence/decided_at/pushed/is_silent/is_clearable/actions_json/device_id"
        over = page.evaluate("""(tok) => {
          const body = document.querySelector('.brief__body');
          const art = document.querySelector('.brief');
          if (!body || !art) return {found: false};
          const p = document.createElement('p');
          p.className = 'brief__caveat';
          p.textContent = 'CAVEAT: ' + tok + ' are unwritten upstream.';
          body.prepend(p);
          const bad = [body, ...body.querySelectorAll('*')]
            .filter(e => e.scrollWidth > e.clientWidth + 1)
            .map(e => ({tag: e.tagName, cls: e.className,
                        sw: e.scrollWidth, cw: e.clientWidth}));
          const main = document.querySelector('.app-main');
          const out = {found: true, bad, artW: art.getBoundingClientRect().width,
                       mainCW: main.clientWidth};
          p.remove();
          return out;
        }""", long_token)
        check("HOME: an unbroken 79-char token cannot stretch the brief card",
              over["found"] and not over["bad"] and over["artW"] <= over["mainCW"] + 1,
              json.dumps(over))

    if profile == "stale-brief":
        # W-6, moved with the brief (W-46): the expectation is computed in the BROWSER from the payload the
        # page was served (rule 9): the brief's own `brief_date` against the viewer's local today. Today no
        # longer shows the brief at all, so the old-brief sentence lives on the Brief screen.
        page.goto(f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab=brief",
                  wait_until="domcontentloaded")
        page.wait_for_selector(".brief", timeout=8000)
        page.wait_for_timeout(250)
        exp = page.evaluate(EXPECT_BRIEF_AGE_JS)
        check("W-6: the fixture really serves a brief %d local days old" % STALE_BRIEF_DAYS,
              exp is not None and exp["days"] == STALE_BRIEF_DAYS, json.dumps(exp))
        note = page.locator(".brief__stale")
        note_text = note.first.inner_text() if note.count() else ""
        check("W-6: the Brief screen says the brief is not today's, in words, derived from brief_date",
              note.count() == 1 and exp is not None and stale_note_ok(note_text, exp), note_text or "(no note)")
        check("PLANT: a note that names no date, or says the brief is today's, fails the predicate",
              exp is not None and not stale_note_ok("No brief has been published for today.", exp)
              and not stale_note_ok("This is the last brief, from Oct 26 (yesterday).", {**exp, "when": "Nov 3"}))
        if shots:
            page.screenshot(path=os.path.join(SHOTS, "w6-stale-brief-screen.png"), full_page=True)
        goto("today")
        check("W-6: Today shows nothing of the old brief (no sentence about it, no date for it)",
              "last brief" not in page.locator(".today").inner_text().lower()
              and page.locator(".brief__stale").count() == 0)

    if profile == "noisy":
        # Today previews only the first five of the short list, and the conflicts lead it, so
        # the rows are read where the whole short list is: Records > Queue (W-8).
        # W-42: the three identical alarm rows are the Clock app. The read model keeps them OFF
        # the short list (a notification with buttons is not an action), so they are read under
        # the fold, where the identical rows still collapse into one.
        goto("records")
        page.wait_for_selector(".queue .card--queue", timeout=8000)
        top_only = [t.inner_text() for t in page.locator(".queue .card__title").all()]
        check("W-42: the Clock app's alarms are not on the short list",
              not any("alarm" in t.lower() for t in top_only), str(top_only))
        expand_fold(page)
        titles = [t.inner_text() for t in page.locator(".queue .card__title").all()]
        check("NOISE: three identical alarms collapse to one row (under the fold)",
              titles.count("Clock: Upcoming alarm") == 1, str(titles))
        check("NOISE: distinct rows are NOT swallowed by the grouping",
              sum(1 for t in titles if t.startswith("Book the garage") or t.startswith("Return the school")) == 2,
              str(titles))
        # The card face is for a person; the internals go one level down, labelled.
        # The fixture's alarm rows carry raw upstream text, exactly as live does.
        face = [b.inner_text() for b in page.locator(".card__face").all()]
        on_face = [x for x in face if re.search(r"(^|\n)[a-z][a-z0-9_]*\s*:", x) or "com." in x]
        check("PLANT: raw upstream payload text never sits on a card face",
              not on_face, str(on_face[:2]))
        # The disclosures are CLOSED by default — that is the point of demoting them — so
        # inner_text sees only the label. Open the rows and both, then assert the contents.
        open_rows(page)
        alarm = page.locator('.fold .card--queue[data-id="900"]')
        alarm.locator(".card__why").click()
        alarm.locator(".card__orig > summary").click()
        page.wait_for_timeout(200)
        why = alarm.locator(".card__why").inner_text()
        orig = alarm.locator(".card__orig").inner_text()
        check("RAW: the original upstream text stays reachable, verbatim, behind 'Show the original note'",
              "alarm_call: com.google.android.deskclock" in orig, orig[:120].replace("\n", " | "))
        check("RAW: the internals stay reachable, labelled, and demoted not hidden",
              "attention 0.89" in why and "occurred_at_utc" in why, why[:160].replace("\n", " | "))
        check("NOISE: the fold collapses the identical alarms into one card",
              page.locator('.card--queue[data-id="900"]').count() == 1
              and page.locator('.card--queue[data-id="901"]').count() == 0
              and page.locator('.card--queue[data-id="902"]').count() == 0
              and "3 times" in alarm.inner_text(),
              f"900:{page.locator('.card--queue[data-id=\"900\"]').count()}")
        fold_n = int(page.locator(".fold__toggle").get_attribute("data-fold-count"))
        check("NOISE: the alarms are counted in the fold, not dropped", fold_n >= 3, f"fold_total {fold_n}")
        collapse_fold(page)
        before = page.locator(".queue .card--queue").count()      # the short list, fold closed
        # Two conflicts with the same KIND, as the detector names it, are two rows: one per
        # subject. Each says what it is about on its face, and the kind is never said (W-8, W-40).
        kt = page.evaluate("""() => ['905', '906'].map(id => {
          const c = document.querySelector(`.card--conflict[data-id="${id}"]`);
          if (!c) return {id, missing: true};
          return {id, title: c.querySelector('.card__title').textContent,
                  line: (c.querySelector('.card__lede') || {}).textContent || '',
                  label: (c.querySelector('.card__kindlabel') || {}).textContent || '',
                  times: /\\d times/.test(c.textContent)};
        })""")
        check("W-8: two conflicts of the same kind stay two rows", not any(r.get("missing") for r in kt), json.dumps(kt))
        check("W-40: each carries its own subject as its title and its due time as its line, labelled Overdue",
              all(r["title"].strip() and r["line"].startswith("Was due ") and r["label"] == "Overdue"
                  and not r["times"] for r in kt if not r.get("missing"))
              and len({r["title"] for r in kt}) == len(kt), json.dumps(kt))
        # No "NOW" chip on anything older than a day (W-8). The fixture's alarms are band
        # `now` and 26-28 h old, so this is not vacuous: the offenders exist, and none may
        # wear the chip. Age is read from each row's own <time datetime>, against the frozen NOW.
        expand_fold(page)
        now_rows = page.evaluate("""() => [...document.querySelectorAll('.card--queue')]
          .filter(c => c.dataset.band === 'now')
          .map(c => ({id: c.dataset.id, chip: !!c.querySelector('.band--now'),
                      at: (c.querySelector('time') || {}).getAttribute('datetime')}))""")
        old_now = [r for r in now_rows if r["at"] and
                   (FIXTURE_NOW - datetime.strptime(r["at"], "%Y-%m-%dT%H:%M:%SZ")
                    .replace(tzinfo=timezone.utc)).total_seconds() > 86400]
        check("W-8: the fixture has band-now rows older than a day (the chip guard is not vacuous)",
              len(old_now) >= 1, json.dumps(now_rows[:4]))
        check("W-8: no NOW chip on a row older than a day",
              all(not r["chip"] for r in old_now), json.dumps(old_now[:3]))
        collapse_fold(page)
        # Dismissal has to STICK for a thread: dismissing the newest row of a thread on the short
        # list must not promote the thread's next-older row into the slot just cleared
        # (v_needs_you's `thread_newest`). Reload, and the courier thread is not on the short list.
        check("the courier thread has exactly one row on the short list (the newest)",
              [t.inner_text() for t in page.locator(".queue .card__title").all()].count(
                  "Courier app: Package arriving") == 1)
        page.locator('.card--queue[data-id="910"] .btn--dismiss').click()
        page.wait_for_timeout(700)
        page.reload()
        page.wait_for_selector(".card--queue", timeout=8000)
        page.wait_for_timeout(300)
        top_titles = [t.inner_text() for t in page.locator(".queue .card__title").all()]
        check("NOISE: dismissing a thread's newest row retires it from the short list",
              "Courier app: Package arriving" not in top_titles, str(top_titles[:8]))
        check("NOISE: ... and the short list refilled from the read model's next row",
              page.locator(".card--queue").count() >= before - 1,
              f"{before} -> {page.locator('.card--queue').count()}")

        # Pagination as the deployed API shapes it: cursor + has_more, not next_before.
        # W-8: it belongs to the FOLD now (the short list has no cursor), so open it first.
        goto("records")
        expand_fold(page)
        page.wait_for_selector(".btn--load", timeout=8000)
        cur = page.locator(".btn--load").get_attribute("data-load-older") or ""
        check("PAGINATION: a page with a next page offers it, naming the cursor",
              cur.startswith("inbox:"), cur)
        before_href = []
        page.on("request", lambda r: before_href.append(r.url) if "before=" in r.url else None)
        page.locator(".btn--load").click()
        page.wait_for_timeout(900)
        check("PAGINATION: clicking asks for before=<cursor>, the API's input name",
              any("before=inbox%3A" in u or "before=inbox:" in u for u in before_href),
              str(before_href[:2]))
        check("PAGINATION: the next page appends instead of evicting what is on screen",
              page.locator(".card").count() > 50, f"{page.locator('.card').count()} cards")

    # ------------------------------------------------- the unconditional sweep (W-22)
    # Every profile visits every surface and is scanned for the words a missing value
    # leaves behind. The bespoke blocks above are per-profile by construction; this one is
    # not, because the defect it catches reached the deployed page with every bespoke
    # check green. Records' sub-tabs are swept too — they are clicks, not navigations, so
    # `goto` alone would never see the Infra screen under Records.
    # Profiles with no timeline rows at all may skip the row-count floor; they still get the
    # noun check.
    MIN_THREADED_ROWS = 0 if profile in ("empty", "notgen", "error") else 1
    for tab in ("today", "records", "queue", "timeline", "infra"):
        goto(tab)
        if tab == "timeline":
            assert_thread_nouns_honest(page, f"{profile}: {tab}",
                                       min_rows=MIN_THREADED_ROWS)
            assert_previews_name_a_thing(page, f"{profile}: {tab}",
                                         min_rows=MIN_THREADED_ROWS)
    goto("records")
    assert_notes_collapsed_fits(page, f"{profile}: records/queue")
    for sub in ("queue", "timeline", "infra"):
        seg = page.locator(f'.seg[data-records-tab="{sub}"]')
        check(f"{profile}: Records offers the {sub} surface", seg.count() == 1)
        if seg.count() == 1:
            seg.click()
            page.wait_for_timeout(420)
            assert_no_literal_unknowns(page, f"{profile}: records/{sub}",
                                       min_nodes=MIN_TEXT)
            assert_notes_collapsed_fits(page, f"{profile}: records/{sub}")
            if sub == "timeline":
                assert_thread_nouns_honest(page, f"{profile}: records/{sub}",
                                           min_rows=MIN_THREADED_ROWS)
                assert_previews_name_a_thing(page, f"{profile}: records/{sub}",
                                             min_rows=MIN_THREADED_ROWS)
            if sub == "infra" and profile in POSITIVE_AGE_PROFILES:
                # The other half of the staleness fix: dropping the clause for an age that
                # does not exist must not drop it for an age that does. On these profiles
                # every fixture `staleness_seconds` is non-negative and every tile window is
                # bounded, so every known window owes its "· stale …" clause.
                ages = page.evaluate("""() => {
                  const tiles = [...document.querySelectorAll('.tile')];
                  const known = tiles.filter(e => e.querySelector('.window:not(.window--unknown)'));
                  const stale = known.filter(e => [...e.querySelectorAll('.meta')]
                    .some(s => /·\\s*stale\\s+\\S/.test(s.textContent)));
                  return { known: known.length, stale: stale.length,
                           sample: (stale[0]?.querySelector('.meta')?.textContent || '').trim() };
                }""")
                check(f"{profile}: records/infra: a known age still states how old it is",
                      ages["known"] >= 3 and ages["stale"] == ages["known"], str(ages))

    if profile in ("live", "stale-build"):
        def _tab(tab):
            page.goto(url(port, tab), wait_until="domcontentloaded")
            page.wait_for_selector(".app-main > *", timeout=8000)
            page.wait_for_timeout(320)
            if tab == "infra":      # Infra lives under Records
                page.goto(url(port, "records"), wait_until="domcontentloaded")
                page.wait_for_selector(".app-main > *", timeout=8000)
                page.locator('.seg[data-records-tab="infra"]').click()
                page.wait_for_timeout(420)
            elif tab in ("queue", "timeline"):
                page.goto(url(port, "records"), wait_until="domcontentloaded")
                page.wait_for_selector(".app-main > *", timeout=8000)
                page.locator(f'.seg[data-records-tab="{tab}"]').click()
                page.wait_for_timeout(420)
        walked = assert_build_age(page, profile, port, _tab)
        check(f"{profile}: the build-age guard walked all four screens", walked == 4, str(walked))
        if shots or profile == "stale-build":
            _tab("infra")
            page.screenshot(path=os.path.join(SHOTS, f"{profile}-w39-infra.png"), full_page=True)

    # In the 'error' profile a 500 is the point of the test, not a JS fault.
    real_errors = [e for e in console_errors
                   if not any(t in e.lower() for t in
                              ("favicon", "manifest", "404",
                               "failed to load resource"))]
    check("no uncaught JS errors", not real_errors, "; ".join(real_errors[:3]))


def run_leak_plant() -> None:
    """Rule 10: show the `failed`-brief rejection can fail.

    The `leakbrief` fixture profile serves a `failed` row under `status: "published"` —
    the exact leak path a client that trusts the envelope instead of the row would follow.
    The client must refuse it. This is asserted in its own profile so the plant can never
    look like a pass.
    """
    from playwright.sync_api import sync_playwright
    port = free_port()
    srv = start_fixture("leakbrief", port)
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            p = b.new_page(viewport={"width": 390, "height": 844})
            p.add_init_script(FROZEN_CLOCK_JS)
            p.goto(f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}&tab=brief")
            p.wait_for_selector(".app-main > *")
            p.wait_for_timeout(900)
            body = p.locator("#app-main").inner_text()
            check("PLANT: a failed brief served as published is refused",
                  "REJECTED BRIEF BODY" not in body and "REJECTED" not in body,
                  body[:120].replace("\n", " | "))
            # The published row (id 5) must render WITH its PUBLISHED chip; the failed row
            # (id 4) must not render at all. Earlier this check asserted "PUBLISHED" was
            # absent, which was wrong once a legitimate published row accompanies the
            # rejected one — the expectation was stale, not the code.
            check("PLANT: only the published row renders, and it says so",
                  "PUBLISHED" in body and "REJECTED" not in body,
                  body[:120].replace("\n", " | "))
            # The row that failed is dated LATER than the published one (2026-11-05 vs
            # 2026-11-03) — the live hazard. A date-based "newest brief" shortcut picks
            # the rejected row, so this asserts the published body still wins.
            check("PLANT: a NEWER failed brief does not win over an older published one",
                  "should render" in body and "REJECTED" not in body,
                  body[:140].replace("\n", " | "))
            b.close()
    finally:
        srv.kill()


def run_preview_plant() -> None:
    """Rule 10: show the Timeline one-liner guard can fail.

    The `placeholder` fixture profile sends, as `preview`, the value the deployed Timeline
    actually carried: the row's own `source/kind` coordinate — `calendar/calendar_event` on
    41/41 calendar rows, `ledger/ledger_entry` on 2,632/2,632 ledger rows
    (docs/50-backlog.md W-26, measured on the 2026-11-04T05:23:39Z build). The payload is
    now refused where it is written (the `summary` CHECK in `readmodel/schema.sql`), which
    `validate_schema.py` proves; what THIS proves is that the render-side net would have
    caught the defect that reached a screen with the whole suite green — and that it walks
    every preview rather than stopping at the first offender.
    """
    from playwright.sync_api import sync_playwright
    port = free_port()
    srv = start_fixture("placeholder", port)
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            p = b.new_page(viewport={"width": 390, "height": 844})
            p.add_init_script(FROZEN_CLOCK_JS)
            p.goto(url(port, "timeline"))
            p.wait_for_selector(".thread__preview")
            p.wait_for_timeout(700)
            walked = p.evaluate(PREVIEW_SHAPE_JS)
            # Coverage, not just the offender: a guard that counts only offenders reports
            # success on a screen it never looked at (AGENTS rule 10). This plant has four
            # threads, so exactly four one-liners must have been walked.
            check("PLANT: the preview guard walked every rendered one-liner",
                  walked["rows"] == 4, f"walked={walked['rows']}")
            # Asserted here rather than by calling the guard, so the plant's expected FAIL
            # does not land in FAILS and turn a passing gate red (`run_leak_plant` precedent).
            check("PLANT: a `source/kind` preview is refused, by name",
                  sorted(walked["bad"]) == ["calendar/calendar_event", "ledger/ledger_entry"],
                  f"flagged={walked['bad']} of {walked['rows']}")
            b.close()
    finally:
        srv.kill()


#: The exact sentence the fixture used to invent for `own_work.note` (W-3 measured it as the
#: only variable text the deployed block ever had). Named once, used by the plant twice.
INVENTED_NOTE_TEXT = "own-work run succeeded"


def run_ownwork_plant() -> None:
    """Rule 10: show the own-work state guard can fail, on each half it guards.

    The gate's check derives its expectation from the payload it was served — correct for a
    screen, useless as a demonstration, because a wrong payload stays self-consistent. So the
    plant deliberately splits the two things the guard compares:

      * **the ok copy swapped in over the failure** — the profile is `ownwork-failed` and the
        screen is about a failure, while the payload now says `ok`. This is the swap
        `Done means:` asks for; the failure-state assertion must go red.
      * **the invented `note` key comes back** — the field W-27 deleted, served again on an
        otherwise honest payload. Only a comparison against the contract can catch this one,
        which is why the guard parses docs/16 rather than restating its keys.
      * **three honest shapes** — proof the three states render as three *different* blocks,
        the claim `Done means:` makes and W-3 measured false with pixels.

    Every payload comes from `fixture_server.own_work_for`, the function the fixture itself
    serves, so the plant cannot drift from the fixture the way a hand-copied body would.
    """
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("ownwork-failed", port)
    # Intercept only `own_work`; the rest of the envelope is what the fixture really serves.
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/infra", timeout=5) as resp:
        envelope = json.loads(resp.read().decode())

    shapes = [
        ("honest failed run", "failed", own_work_for("ownwork-failed")),
        ("the ok copy swapped in over the failure", "failed", own_work_for("live")),
        ("honest ok run", "ok", own_work_for("live")),
        ("honest absence", "not_reported", own_work_for("ownwork-none")),
        ("the invented `note` key comes back", "ok",
         {**own_work_for("live"), "note": INVENTED_NOTE_TEXT}),
    ]

    verdicts: dict[str, list[str]] = {}
    rendered: dict[str, str] = {}
    current: dict = {"own_work": None}

    def serve(route) -> None:
        body = dict(envelope)
        body["own_work"] = current["own_work"]
        route.fulfill(status=200, content_type="application/json; charset=utf-8",
                      body=json.dumps(body))

    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            p = b.new_page(viewport={"width": 390, "height": 844},
                           device_scale_factor=DSF, is_mobile=True, has_touch=True)
            p.add_init_script(FROZEN_CLOCK_JS)
            p.route("**/infra", serve)
            for label, expect, payload in shapes:
                current["own_work"] = payload
                p.goto(url(port, "infra"))
                p.wait_for_selector(".app-main > *")
                p.wait_for_timeout(500)
                facts = p.evaluate(OWNWORK_FACTS_JS)
                served = p.evaluate(INFRA_OWN_PAYLOAD_JS)
                rendered[label] = f"{facts['chipClass']} | {facts['text']}"
                verdicts[label] = ownwork_problems(facts, served or {},
                                                   contract_own_work_keys(), expect)
            b.close()
    finally:
        srv.kill()

    check("PLANT: the own-work guard walked every planted shape",
          len(verdicts) == len(shapes), f"walked {len(verdicts)} of {len(shapes)}")
    honest = {k: v for k, v in verdicts.items() if k.startswith("honest")}
    check("PLANT: the honest shapes pass, so a red plant means the payload and not the guard",
          all(v == [] for v in honest.values()),
          str({k: v for k, v in honest.items() if v})[:300])
    swap = verdicts.get("the ok copy swapped in over the failure") or []
    check("PLANT: swapping the `ok` copy over the failure fails the failure-state assertion",
          any("chip--broke" in p for p in swap) and any("run failed" in p for p in swap),
          str(swap)[:300])
    note = verdicts.get("the invented `note` key comes back") or []
    check("PLANT: an invented `note` key is refused, by name",
          any("note" in p for p in note), str(note)[:300])
    check("PLANT: the invented `note` text never reaches the screen",
          INVENTED_NOTE_TEXT not in rendered.get("the invented `note` key comes back", ""),
          rendered.get("the invented `note` key comes back", "")[:160])
    three = {k: rendered[k] for k, _, _ in shapes if k.startswith("honest")}
    check("PLANT: ok / failed / not_reported render as three visibly different blocks",
          len(set(three.values())) == 3, str(three)[:400])


def run_stale_brief_plant() -> None:
    """W-6, rule 10: show the stale-brief guards can fail, and that the client keys on the DATE.

    W-46 took the brief off Today, so the old-brief sentence lives on the Brief screen
    (Records > Brief, `?tab=brief`). Three things, each against the same `stale-brief` fixture the
    sweep walks:

      * **no flash** — `/brief/latest` is held open. While it is held the screen names no date and
        carries no old-brief sentence (the pre-W-6 line printed *today's* date first and then
        retracted it). Released, it says the brief is old.
      * **the date decides, not the profile** — the same payload is re-served with `brief_date`
        rewritten to today, then to yesterday. The note must follow: none for today, "yesterday"
        for the day before. A client that hard-coded the fixture's age would pass the sweep and
        fail here.
      * **the predicates can fail** — a note with no date, and one that names the wrong date, are run
        through the same predicate the sweep uses, and both must say no.
    """
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("stale-brief", port)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/brief/latest", timeout=5) as resp:
        envelope = json.loads(resp.read().decode())

    def with_date(day: str) -> str:
        body = json.loads(json.dumps(envelope))
        body["results"][0]["brief_date"] = day
        return json.dumps(body)

    today = FIXTURE_NOW.astimezone().strftime("%Y-%m-%d")
    yesterday = (FIXTURE_NOW.astimezone() - timedelta(days=1)).strftime("%Y-%m-%d")
    held: list = []
    mode = {"serve": "hold"}

    def serve(route) -> None:
        if mode["serve"] == "hold":
            held.append(route)
            return
        route.fulfill(status=200, content_type="application/json; charset=utf-8",
                      body=mode["serve"])

    note = {}
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            p = b.new_page(viewport={"width": 390, "height": 844},
                           device_scale_factor=DSF, is_mobile=True, has_touch=True)
            p.add_init_script(FROZEN_CLOCK_JS)
            p.route("**/brief/latest", serve)

            p.goto(url(port, "brief"), wait_until="domcontentloaded")
            p.wait_for_selector(".app-main > *", timeout=8000)
            p.wait_for_timeout(500)
            note["held_notes"] = p.locator(".brief__stale").count()
            note["held_text"] = p.locator(".app-main").inner_text()
            held_n = len(held)
            mode["serve"] = json.dumps(envelope)
            for r in held:
                r.fulfill(status=200, content_type="application/json; charset=utf-8",
                          body=mode["serve"])
            p.wait_for_selector(".brief", timeout=8000)
            p.wait_for_timeout(300)
            note["released"] = p.locator(".brief__stale").first.inner_text() if p.locator(".brief__stale").count() else ""
            exp_old = p.evaluate(EXPECT_BRIEF_AGE_JS)

            for label, day in (("today", today), ("yesterday", yesterday)):
                mode["serve"] = with_date(day)
                p.goto(url(port, "brief"), wait_until="domcontentloaded")
                p.wait_for_selector(".brief", timeout=8000)
                p.wait_for_timeout(300)
                note[label] = p.locator(".brief__stale").count()
                note[label + "_text"] = p.locator(".brief__stale").first.inner_text() if note[label] else ""
            b.close()
    finally:
        srv.kill()

    check("PLANT: the held brief request was actually intercepted", held_n >= 1, f"held {held_n}")
    check("PLANT: while the brief is loading the screen carries no old-brief sentence and no date",
          note["held_notes"] == 0 and "last brief" not in note["held_text"].lower(),
          repr(note["held_text"][:80]))
    check("PLANT: released, the same page says the brief is old, with its own date",
          exp_old is not None and stale_note_ok(note["released"], exp_old), repr(note["released"]))
    check("PLANT: a brief re-dated to today has no old-brief note", note["today"] == 0, str(note["today"]))
    check("PLANT: a brief re-dated to yesterday says yesterday",
          note["yesterday"] == 1 and "yesterday" in note["yesterday_text"], repr(note["yesterday_text"]))
    check("PLANT: a note with no date fails the old-brief predicate",
          exp_old is not None and not stale_note_ok("This brief is old.", exp_old))
    check("PLANT: a note that names another day's date fails the old-brief predicate",
          exp_old is not None and not stale_note_ok(note["released"].replace(exp_old["when"], "Jan 1"), exp_old))


# ---------------------------------------------------------------------------
# W-56 — an ask you already answered arrives answered (profile `debrief-carried`)
# ---------------------------------------------------------------------------
#
# The expectation is the payload the SERVER holds (`GET /debrief/latest`), read by code that is not app.js's:
# each ask's own `answer` and its `repeats` (the earlier ask's own latest answer). An ask with an answer of its own
# shows that one; else a twin that is `done` / `wrong` makes it show as answered ("You said done on Mon 2 Nov"); else
# a twin that is `not_yet` leaves it unanswered with "Asked before - you said not yet on ...". The one control that
# is new is "Not the same thing", a 44 px button. Each predicate is shown able to fail (rule 10): a broken COPY of
# the measurement must be named by it.

CARRIED_DOM_JS = """() => {
  const main = document.querySelector('#app-main');
  const items = [...document.querySelectorAll('.debrief-ask')].map(li => {
    const r = li.getBoundingClientRect();
    const btn = (b) => ({label: b.textContent, h: Math.round(b.getBoundingClientRect().height),
                         w: Math.round(b.getBoundingClientRect().width),
                         kind: b.dataset.askAction || (b.dataset.askUndo !== undefined ? 'undo'
                               : b.dataset.askBreak !== undefined ? 'break'
                               : b.dataset.askNoteSave !== undefined ? 'save'
                               : b.dataset.askNoteCancel !== undefined ? 'cancel' : '?')});
    return {id: li.dataset.askId, state: li.dataset.askState, carried: li.dataset.askCarried || null,
            buttons: [...li.querySelectorAll('button')].map(btn),
            words: [...li.querySelectorAll('[data-ask-carried-words]')].map(e => e.textContent),
            chip: (li.querySelector('.debrief-ask__chip') || {}).textContent || null,
            undo: li.querySelectorAll('[data-ask-undo]').length,
            w: Math.round(r.width), h: Math.round(r.height), overflowX: li.scrollWidth > li.clientWidth + 1,
            top: r.top - main.getBoundingClientRect().top};
  });
  return {items, title: (document.querySelector('[data-asks-title]') || {}).textContent || null,
          answered: (document.querySelector('[data-asks-answered]') || {}).textContent || '',
          pageOverflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1 || main.scrollWidth > main.clientWidth + 1,
          marks: [...document.querySelectorAll('.ask-mark')].map(a => ({id: a.dataset.askMark, state: a.dataset.askState})),
          errors: [...document.querySelectorAll('[data-ask-error]')].map(e => e.textContent)};
}"""

CARRY_STATE_WORDS = {"done": "You said done on {day}", "wrong": "You said that was wrong on {day}",
                     "not_yet": "Asked before — you said not yet on {day}"}


def carry_day(iso_utc: str) -> str:
    """'Mon 2 Nov': the day an answer was given, in America/Chicago. Written here, apart from app.js's `askDayWords`."""
    d = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(CHICAGO_TZ)
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def carry_expect(ask: dict, broken: bool = False) -> dict:
    """What the page must show for one served ask: {state, carried, chip, words, buttons, settled}."""
    own, rep = ask.get("answer"), (None if broken else ask.get("repeats"))
    if own:
        return {"state": own["state"], "carried": None, "chip": ASK_STATE_WORDS[own["state"]], "words": [],
                "buttons": ["undo"], "settled": True}
    if rep and rep.get("answer"):
        st = rep["answer"]["state"]
        words = CARRY_STATE_WORDS[st].format(day=carry_day(rep["answer"]["answered_at_utc"]))
        if st in ("done", "wrong"):
            return {"state": st, "carried": st, "chip": ASK_STATE_WORDS[st], "words": [words], "buttons": ["break"], "settled": True}
        return {"state": "open", "carried": st, "chip": None, "words": [words],
                "buttons": ["done", "not_yet", "discuss", "break"], "settled": False}
    return {"state": "open", "carried": None, "chip": None, "words": [], "buttons": ["done", "not_yet", "discuss"], "settled": False}


def carry_order(asks: list, broken=()) -> list:
    """The list's order: asks not settled first, then settled, each in the debrief's own order."""
    ex = {a["id"]: carry_expect(a, a["id"] in broken)["settled"] for a in asks}
    return [a["id"] for a in asks if not ex[a["id"]]] + [a["id"] for a in asks if ex[a["id"]]]


def carried_list_problems(m: dict, item: dict, broken=(), min_asks: int = 5, order=None) -> list:
    """What is wrong with the EXPANDED 'Asked of you' list, judged against the server's asks (and `broken`, the asks the
    harness has just broken). Every ask once, in the frozen order; each shows what `carry_expect` says; the answered
    count counts a carried Done / Wrong; every control is 44 px; nothing overflows sideways."""
    asks = item.get("asks") or []
    out = []
    if len(asks) < min_asks:
        out.append(f"the guard walked only {len(asks)} asks")
    if sum(1 for a in asks if a.get("repeats") or a["id"] in broken) < 4:
        out.append("the guard walked fewer than four linked asks")
    want_order = order or carry_order(asks, broken)
    got = [i["id"] for i in m["items"]]
    if got != want_order:
        out.append(f"items {got} are not {want_order} (unanswered before answered, the debrief's own order within each)")
        return out
    by = {a["id"]: a for a in asks}
    settled = 0
    for it in m["items"]:
        a = by[it["id"]]
        want = carry_expect(a, a["id"] in broken)
        settled += want["settled"]
        tag = it["id"]
        if it["state"] != want["state"]:
            out.append(f"{tag}: state {it['state']!r}, expected {want['state']!r}")
        if it["carried"] != want["carried"]:
            out.append(f"{tag}: carried marker {it['carried']!r}, expected {want['carried']!r}")
        if it["words"] != want["words"]:
            out.append(f"{tag}: the words {it['words']!r}, expected {want['words']!r}")
        kinds = [b["kind"] for b in it["buttons"]]
        if kinds != want["buttons"]:
            out.append(f"{tag}: controls {kinds}, expected {want['buttons']}")
        if (it["chip"] or None) != want["chip"]:
            out.append(f"{tag}: the chip says {it['chip']!r}, expected {want['chip']!r}")
        for b in it["buttons"]:
            if b["h"] < 44 or b["w"] < 44:
                out.append(f"{tag}: the {b['kind']} control is {b['w']}x{b['h']} px, under 44")
            if b["kind"] == "break" and b["label"] != "Not the same thing":
                out.append(f"{tag}: the break control says {b['label']!r}, not 'Not the same thing'")
        if it["overflowX"]:
            out.append(f"{tag}: the card scrolls sideways")
    if m["pageOverflowX"]:
        out.append("the page scrolls sideways")
    want_text = f"{settled} of {len(asks)} answered" if settled else ""
    if m["answered"] != want_text:
        out.append(f"the list says {m['answered']!r} answered, expected {want_text!r}")
    if m["title"] != f"Asked of you ({len(asks)})":
        out.append(f"title {m['title']!r}")
    for mk in m["marks"]:
        w = carry_expect(by[mk["id"]], mk["id"] in broken)["state"]
        if mk["state"] != w:
            out.append(f"{mk['id']}: the mark says {mk['state']!r}, expected {w!r}")
    if m["errors"]:
        out.append(f"an error is showing: {m['errors']}")
    return out


def run_debrief_carried() -> None:
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("debrief-carried", port)
    print("\n=== W-56: debrief-carried ===")
    outdir = os.path.join(HERE, "shots")
    pix = os.path.join(HERE, "..", ".agents", "piv", "answer-carry-forward", "pixels")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            posts: list = []
            page.on("request", lambda r: posts.append((r.url.rsplit("/debrief", 1)[-1], r.post_data_json)) if r.method == "POST" and not r.url.endswith("/telemetry") else None)

            def goto(tab, wait=".app-main > *"):
                page.goto(url(port, tab), wait_until="domcontentloaded")
                page.wait_for_selector(wait, timeout=8000)
                page.wait_for_timeout(320)

            def open_read():
                goto("debrief", ".debrief-ask")
                page.wait_for_timeout(250)
                if page.locator("[data-asks-toggle]").get_attribute("aria-expanded") == "false":
                    page.locator("[data-asks-toggle]").click()
                    page.wait_for_timeout(200)

            def measure():
                return page.evaluate(CARRIED_DOM_JS)

            def shot(name, sel=None):
                os.makedirs(pix, exist_ok=True)
                path = os.path.join(pix, name)
                (page.locator(sel).first.screenshot(path=path) if sel else page.screenshot(path=path))
                return path

            # ---- the served payload: five asks, five links, one answer of the reader's own ------------------------------
            goto("today", ".debrief__section")
            item = fetch_latest(page)
            asks = item["asks"]
            states = [((a.get("repeats") or {}).get("answer") or {}).get("state") for a in asks]
            check("W-56 the fixture serves five asks, each with a `repeats` key; four carry a twin answer (not_yet, done, done, wrong), "
                  "one a twin with no answer, and one ask has an answer of its own",
                  len(asks) == 5 and all("repeats" in a for a in asks) and states == ["not_yet", "done", "done", "wrong", None]
                  and [bool(a["answer"]) for a in asks] == [False, False, True, False, False],
                  json.dumps([(a["id"][:4], a["answer"] and a["answer"]["state"], states[i]) for i, a in enumerate(asks)]))
            check("W-56 the fixture's carried asks carry no answer of their own (a carried answer is never written as the ask's own)",
                  all(a["answer"] is None for i, a in enumerate(asks) if i != 2))

            # ---- Today: the card counts the carried answers, and stays the height baseline.json measured ------------
            dom = page.evaluate(DEBRIEF_DOM_JS)
            want_n = sum(1 for a in asks if carry_expect(a)["settled"])
            probs = asks_card_problems(dom, item, answered=want_n)
            check(f"W-56 Today: the card says '5 asks · {want_n} answered' (two carried, one the reader's own) on its one 'arrived' line, "
                  f"and is still {dom['cardH']} px tall (baseline.json: 353)", want_n == 3 and not probs, "; ".join(probs) or f"expected 3, got {want_n}")
            check("PLANT W-56 Today: a card that ignores carried answers ('1 answered') is caught",
                  bool(asks_card_problems({**dom, "arrived": dom["arrived"].replace("3 answered", "1 answered")}, item, answered=want_n)))
            check("PLANT W-56 Today: a card two lines taller is caught",
                  bool(asks_card_problems({**dom, "cardH": dom["cardH"] + 20}, item, answered=want_n)))
            shot("today-3-answered.png")

            # ---- the reading view, expanded: the list as the server says ------------------------------------------------
            open_read()
            m0 = measure()
            frozen = [i["id"] for i in m0["items"]]
            found = carried_list_problems(m0, item)
            check("W-56 reading view: unanswered first (not_yet twin, unanswered twin), then the carried Done, the reader's own Done and the carried Wrong; "
                  "each says what the server says, every control is 44 px, the count is '3 of 5 answered'", not found, "; ".join(found)[:600])
            check("W-56 the order is the two open asks then the three settled ones",
                  frozen == [asks[0]["id"], asks[4]["id"], asks[1]["id"], asks[2]["id"], asks[3]["id"]], json.dumps([f[:4] for f in frozen]))
            by = {i["id"]: i for i in m0["items"]}
            nyet, done_c, own, wrong_c, plain = (by[asks[0]["id"]], by[asks[1]["id"]], by[asks[2]["id"]], by[asks[3]["id"]], by[asks[4]["id"]])
            check("W-56 the carried Done offers ONE control, 'Not the same thing' (44 px), and no Undo; its words are the twin's day",
                  [b["kind"] for b in done_c["buttons"]] == ["break"] and done_c["undo"] == 0 and done_c["words"] == [f"You said done on {carry_day(asks[1]['repeats']['answer']['answered_at_utc'])}"],
                  json.dumps(done_c))
            check("W-56 the carried Not yet stays unanswered: Done / Not yet / Discuss and 'Not the same thing', and says 'Asked before'",
                  [b["kind"] for b in nyet["buttons"]] == ["done", "not_yet", "discuss", "break"] and nyet["state"] == "open"
                  and nyet["words"][0].startswith("Asked before — you said not yet on "), json.dumps(nyet))
            check("W-56 an ask with an answer of its own shows that one with Undo, even though its twin is also answered (nothing is carried)",
                  own["carried"] is None and [b["kind"] for b in own["buttons"]] == ["undo"] and own["words"] == [], json.dumps(own))
            check("W-56 a twin with no answer changes nothing: an ordinary unanswered ask, no 'asked before', no break control",
                  plain["carried"] is None and plain["words"] == [] and [b["kind"] for b in plain["buttons"]] == ["done", "not_yet", "discuss"], json.dumps(plain))
            check("W-56 the carried Wrong reads 'You said that was wrong on ...' with the 'Marked wrong' chip",
                  wrong_c["chip"] == "Marked wrong" and wrong_c["words"][0].startswith("You said that was wrong on "), json.dumps(wrong_c))
            page.evaluate("(i) => document.getElementById('ask-' + i).scrollIntoView({block: 'start'})", asks[0]["id"])
            page.wait_for_timeout(200)
            shot("carried-not-yet.png", f'.debrief-ask[data-ask-id="{asks[0]["id"]}"]')
            shot("carried-done.png", f'.debrief-ask[data-ask-id="{asks[1]["id"]}"]')
            shot("carried-wrong.png", f'.debrief-ask[data-ask-id="{asks[3]["id"]}"]')
            shot("list-expanded-before.png")
            # predicates shown able to fail, on a broken COPY of the measurement
            def swap(i, **kw):
                return {**m0, "items": [({**x, **kw} if x["id"] == i else x) for x in m0["items"]]}
            for what, needle, bad in (
                ("a carried Done that offers Undo (as if it were the reader's own answer)", "controls",
                 swap(asks[1]["id"], buttons=[{"label": "Undo", "h": 44, "w": 60, "kind": "undo"}])),
                ("a carried Done with no words", "the words",
                 swap(asks[1]["id"], words=[])),
                ("a carried Done that says the wrong day", "the words",
                 swap(asks[1]["id"], words=["You said done on Sun 1 Jan"])),
                ("a carried Not yet shown as answered", "state",
                 swap(asks[0]["id"], state="not_yet")),
                ("a carried Not yet that lost its break control", "controls",
                 swap(asks[0]["id"], buttons=[b for b in nyet["buttons"] if b["kind"] != "break"])),
                ("a 36 px 'Not the same thing'", "under 44",
                 swap(asks[1]["id"], buttons=[{**done_c["buttons"][0], "h": 36}])),
                ("a break control with another label", "not 'Not the same thing'",
                 swap(asks[1]["id"], buttons=[{**done_c["buttons"][0], "label": "Break"}])),
                ("an ask that offers a break with no link behind it", "controls",
                 swap(asks[4]["id"], buttons=plain["buttons"] + [done_c["buttons"][0]])),
                ("an own answer overwritten by the twin's", "carried marker",
                 swap(asks[2]["id"], carried="done", buttons=[done_c["buttons"][0]], undo=0)),
                ("a count that ignores carried answers", "answered",
                 {**m0, "answered": "1 of 5 answered"}),
                ("a card that scrolls sideways", "sideways",
                 swap(asks[1]["id"], overflowX=True)),
                ("a mark that still says open for a carried Done", "mark",
                 {**m0, "marks": [{**mk, "state": "open"} if mk["id"] == asks[1]["id"] else mk for mk in m0["marks"]]}),
                ("a settled ask listed before the open ones", "are not",
                 {**m0, "items": [m0["items"][2], m0["items"][0], m0["items"][1]] + m0["items"][3:]}),
            ):
                f = carried_list_problems(bad, item)
                check(f"PLANT W-56: {what} is caught", any(needle in p for p in f), "; ".join(f)[:200] or "no problem")
            check("PLANT W-56: a walk over fewer than four links fails the walked-nothing guard",
                  any("fewer than four" in p for p in carried_list_problems(m0, {**item, "asks": [{**a, "repeats": None} for a in asks]})))
            src = open(os.path.join(HERE, "app.js"), encoding="utf-8").read()
            block = asks_block_source(src)
            check("W-56: the carried-answer code lives inside the asks block that never parses wire text as markup "
                  f"(read {len(block)} characters; contains askCarried and breakAskLink; no innerHTML)",
                  "function askCarried(" in block and "function breakAskLink(" in block and not asks_source_problems(block))
            check("PLANT W-56: carried code that used innerHTML is caught",
                  bool(asks_source_problems(block + "\n el.innerHTML = askCarriedWords(a);")))

            # ---- Not the same thing, on a carried Done -----------------------------------------------------------------
            before = len(posts)
            tid = asks[1]["id"]
            page.locator(f'[data-ask-break="{tid}"]').click()
            page.wait_for_selector(f'.debrief-ask[data-ask-id="{tid}"][data-ask-state="open"]', timeout=4000)
            page.wait_for_timeout(250)
            check("W-56 Not the same thing: exactly one POST /debrief/ask/break with the ask id and nothing else, and no POST to /debrief/ask",
                  posts[before:] == [("/ask/break", {"ask_id": tid})], json.dumps(posts[before:]))
            now = fetch_latest(page)
            check("W-56 Not the same thing: the server now serves that ask with `repeats: null` and no answer of its own, and the others unchanged",
                  next(a for a in now["asks"] if a["id"] == tid)["repeats"] is None and next(a for a in now["asks"] if a["id"] == tid)["answer"] is None
                  and sum(1 for a in now["asks"] if a["repeats"]) == 4)
            m1 = measure()
            found = carried_list_problems(m1, now, order=frozen)
            check("W-56 after the break: it is an ordinary unanswered ask (the three answers, no words, no break control) in the same place, "
                  "and the count falls to '2 of 5 answered'", not found and m1["answered"] == "2 of 5 answered", "; ".join(found)[:400] or m1["answered"])
            page.evaluate("(i) => document.getElementById('ask-' + i).scrollIntoView({block: 'center'})", tid)
            page.wait_for_timeout(200)
            shot("broken-link.png", f'.debrief-ask[data-ask-id="{tid}"]')
            shot("list-expanded-after-break.png")
            # it survives a full reload, and Today now counts two
            open_read()
            again = fetch_latest(page)
            check("W-56 after a reload the broken link stays broken (the server's, not the page's)",
                  not carried_list_problems(measure(), again, order=carry_order(again["asks"])) and next(a for a in again["asks"] if a["id"] == tid)["repeats"] is None)
            page.locator("[data-debrief-back]").click()
            seen(page, ".debrief__arrived")
            dom2 = page.evaluate(DEBRIEF_DOM_JS)
            check("W-56 Today after the break: '5 asks · 2 answered', the card keeps its 353 px",
                  not asks_card_problems(dom2, fetch_latest(page), answered=2), "; ".join(asks_card_problems(dom2, fetch_latest(page), answered=2)))
            shot("today-2-answered.png")

            # ---- Not the same thing, on a carried Not yet; then answering it is the reader's own answer -----------------
            page.locator("[data-debrief-read-all]").click()
            seen(page, ".debrief-ask")
            if page.locator("[data-asks-toggle]").get_attribute("aria-expanded") == "false":
                page.locator("[data-asks-toggle]").click()
                page.wait_for_timeout(200)
            nid = asks[0]["id"]
            before = len(posts)
            page.locator(f'[data-ask-break="{nid}"]').click()
            page.wait_for_selector(f'.debrief-ask[data-ask-id="{nid}"]:not([data-ask-carried])', timeout=4000)
            page.wait_for_timeout(250)
            check("W-56 Not the same thing on a carried Not yet: one POST, and the ask is a plain unanswered ask (three answers, no 'asked before')",
                  posts[before:] == [("/ask/break", {"ask_id": nid})]
                  and [b["kind"] for b in next(i for i in measure()["items"] if i["id"] == nid)["buttons"]] == ["done", "not_yet", "discuss"])
            before = len(posts)
            page.locator(f'.debrief-ask[data-ask-id="{nid}"] [data-ask-action="done"]').click()
            page.wait_for_selector(f'.debrief-ask[data-ask-id="{nid}"][data-ask-state="done"]', timeout=4000)
            page.wait_for_timeout(200)
            final = fetch_latest(page)
            check("W-56 answering that ask is the reader's own answer: one POST /debrief/ask, and the server holds it as the ask's own `answer`",
                  posts[before:] == [("/ask", {"ask_id": nid, "state": "done"})]
                  and next(a for a in final["asks"] if a["id"] == nid)["answer"]["state"] == "done")
            check("W-56: no script error through any of it", errors == [], str(errors[:2]))
            browser.close()
    finally:
        srv.kill()


# ---------------------------------------------------------------------------
# W-63 / W-90 — Proposals surface: Today line, Approve / Not now / Never, Tier-1/Tier-2 apply status, empty week
# ---------------------------------------------------------------------------
def proposal_card_problems(cards: list[dict], expected_ids: list[str]) -> list[str]:
    out = []
    if [c["id"] for c in cards] != expected_ids:
        out.append(f"card ids {[c['id'] for c in cards]} != {expected_ids}")
    for c in cards:
        if c["overflowX"]:
            out.append(f"{c['id']}: card overflows sideways")
        for b in c["buttons"]:
            if b["h"] < 44 or b["w"] < 44:
                out.append(f"{c['id']}: button {b['label']!r} is {b['w']}x{b['h']} px, under 44")
        if c["state"] == "approve":
            st = c.get("applyStatus") or "none"
            note = (c["inert"] or "").lower()
            chip = (c.get("chip") or "").strip()
            if st == "applied":
                if chip != "Applied" or "applied on" not in note or "verified active" not in note:
                    out.append(f"{c['id']}: applied proposal missing 'Applied' chip/verified note ({chip!r}, {c['inert']!r})")
            elif st == "waiting_undo":
                if "applying in" not in note and "queuing on kaneo" not in note and "queued" not in note and "rolling back" not in note:
                    out.append(f"{c['id']}: waiting proposal missing undo/apply status ({c['inert']!r})")
            elif st == "queued_kaneo":
                if "queued" not in chip.lower() or "queued on kaneo" not in note or "prj-" not in note:
                    out.append(f"{c['id']}: queued_kaneo proposal missing PRJ ticket/note ({chip!r}, {c['inert']!r})")
            elif st == "failed":
                if "failed" not in note or "rolled back" not in note:
                    out.append(f"{c['id']}: failed proposal missing rollback note ({c['inert']!r})")
            else:
                if "not applied" not in note and "awaiting kaneo" not in note:
                    out.append(f"{c['id']}: approved Tier-2/fallback proposal missing honest unapplied/awaiting notice ({c['inert']!r})")
    return out


def run_proposals() -> None:
    from playwright.sync_api import sync_playwright

    print("\n=== W-63 / W-90: proposals ===")
    port = free_port()
    srv = start_fixture("proposals", port)
    pix = os.path.join(HERE, "..", ".agents", "piv", "proposals-surface", "pixels")
    pix90 = os.path.join(HERE, "..", ".agents", "piv", "proposal-apply-tier1", "pixels")
    os.makedirs(pix, exist_ok=True)
    os.makedirs(pix90, exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            posts: list = []
            page.on("request", lambda r: posts.append((r.url.rsplit("/", 1)[-1], r.post_data_json)) if r.method == "POST" and not r.url.endswith("/telemetry") else None)

            # 1. Today with 2 unanswered proposals: single 44 px line, first waiting row stays < 640 px
            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector("[data-today-proposals]", timeout=8000)
            page.wait_for_selector(".today__list .card--queue", timeout=8000)
            page.wait_for_timeout(300)
            today_m = page.evaluate("""() => {
              const p = document.querySelector('[data-today-proposals]');
              const f = document.querySelector('.today__list .card--queue');
              return {
                text: p ? p.innerText.trim() : null,
                h: p ? Math.round(p.getBoundingClientRect().height) : 0,
                firstRowTop: f ? Math.round(f.getBoundingClientRect().top) : 9999,
                overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
              };
            }""")
            check("W-63 Today: shows '2 ways the agent could work better' (>=44 px) and keeps waiting list on first screen (<640 px)",
                  today_m["text"] and "2 ways the agent could work better" in today_m["text"]
                  and today_m["h"] >= 44 and today_m["firstRowTop"] < 640 and not today_m["overflowX"],
                  json.dumps(today_m))
            page.screenshot(path=os.path.join(pix, "w63-today-proposals.png"))

            # 2. Tap the Today line -> Proposals view lists both cards + friction counts
            page.locator("[data-today-proposals]").click()
            page.wait_for_selector(".proposal-card", timeout=8000)
            page.wait_for_timeout(250)
            measure_cards = """() => [...document.querySelectorAll('.proposal-card')].map(li => ({
              id: li.dataset.proposalId,
              state: li.dataset.proposalState,
              applyStatus: li.dataset.applyStatus || 'none',
              chip: (li.querySelector('.proposal-card__chip') || {}).textContent || '',
              inert: (li.querySelector('[data-proposal-inert]') || {}).textContent || '',
              buttons: [...li.querySelectorAll('button')].map(b => ({
                label: b.textContent.trim(),
                h: Math.round(b.getBoundingClientRect().height),
                w: Math.round(b.getBoundingClientRect().width),
              })),
              overflowX: li.scrollWidth > li.clientWidth + 1,
            }))"""
            cards0 = page.evaluate(measure_cards)
            counts_n = page.locator(".proposals__count-chip").count()
            expected_ids = ["a1b2c3d4e5f60708", "1122334455667788"]
            probs0 = proposal_card_problems(cards0, expected_ids)
            check("W-63 Proposals list: 2 cards with 44 px Approve/Not now/Never controls and friction counts",
                  not probs0 and counts_n >= 7
                  and [b["label"] for b in cards0[0]["buttons"]] == ["Approve", "Not now", "Never"],
                  "; ".join(probs0) or f"counts={counts_n}")
            page.screenshot(path=os.path.join(pix, "w63-proposals-list.png"))

            # 3. Tap Approve on Tier-1 setting -> POST /proposal, renders honest 10-min undo waiting notice
            before = len(posts)
            page.locator('[data-proposal-action="approve"][data-proposal-target="a1b2c3d4e5f60708"]').click()
            page.wait_for_selector('.proposal-card[data-proposal-id="a1b2c3d4e5f60708"][data-proposal-state="approve"]', timeout=4000)
            page.wait_for_timeout(250)
            cards1 = page.evaluate(measure_cards)
            probs1 = proposal_card_problems(cards1, expected_ids)
            check("W-90 Approve Tier-1: sends POST /proposal, shows waiting_undo (~10 min) notice and 44 px Undo",
                  not probs1 and posts[before:] == [("proposal", {"proposal_id": "a1b2c3d4e5f60708", "state": "approve"})]
                  and cards1[0]["applyStatus"] == "waiting_undo"
                  and "applying in ~10 min" in cards1[0]["inert"],
                  "; ".join(probs1) or json.dumps(cards1[0]))
            page.screenshot(path=os.path.join(pix, "w63-proposals-approved.png"))

            # Rule 10 plants: 36 px control, waiting without notice, and Tier-2 without 'not applied' all caught
            bad_h = [{**cards0[0], "buttons": [{**cards0[0]["buttons"][0], "h": 36}]}, cards0[1]]
            bad_wait = [{**cards1[0], "inert": "Approved"}, cards1[1]]
            bad_tier2 = [{**cards1[0], "applyStatus": "needs_harness", "inert": "Applied!"}, cards1[1]]
            check("PLANT W-63: a 36 px proposal button is caught",
                  any("under 44" in p for p in proposal_card_problems(bad_h, expected_ids)))
            check("PLANT W-90: a waiting Tier-1 proposal missing its apply window notice is caught",
                  any("apply status" in p for p in proposal_card_problems(bad_wait, expected_ids)))
            check("PLANT W-90: a Tier-2 proposal missing 'not applied' is caught",
                  any("not applied" in p or "awaiting" in p for p in proposal_card_problems(bad_tier2, expected_ids)))
            bad_kaneo = [{**cards1[0], "applyStatus": "queued_kaneo", "chip": "Applied", "inert": "Applied!"}, cards1[1]]
            check("PLANT W-91: a queued_kaneo proposal missing its PRJ ticket is caught",
                  any("PRJ ticket" in p for p in proposal_card_problems(bad_kaneo, expected_ids)))

            # 4. Reload keeps saved approval; answering second removes Today's line completely
            page.goto(url(port, "proposals"), wait_until="domcontentloaded")
            page.wait_for_selector('.proposal-card[data-proposal-id="a1b2c3d4e5f60708"][data-proposal-state="approve"]', timeout=8000)
            page.locator('[data-proposal-action="never"][data-proposal-target="1122334455667788"]').click()
            page.wait_for_selector('.proposal-card[data-proposal-id="1122334455667788"][data-proposal-state="never"]', timeout=4000)
            page.locator("[data-proposals-back]").click()
            page.wait_for_selector(".today__list", timeout=8000)
            page.wait_for_timeout(250)
            check("W-63 Today: line disappears once all proposals are answered",
                  page.locator("[data-today-proposals]").count() == 0)
            check("W-63 proposals: no script errors", errors == [], str(errors[:2]))
            browser.close()
    finally:
        srv.kill()

    # 5. W-90 / W-91 Applied + Waiting + Tier-2 Queued on Kaneo profile (`proposals-apply`)
    port3 = free_port()
    srv3 = start_fixture("proposals-apply", port3)
    pix91 = os.path.join(HERE, "..", ".agents", "piv", "proposal-apply-tier2-kaneo", "pixels")
    os.makedirs(pix91, exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors3: list = []
            page.on("pageerror", lambda e: errors3.append(str(e)))
            page.goto(url(port3, "proposals"), wait_until="domcontentloaded")
            page.wait_for_selector('.proposal-card[data-apply-status="applied"]', timeout=8000)
            page.wait_for_timeout(250)
            cards_ap = page.evaluate("""() => [...document.querySelectorAll('.proposal-card')].map(li => ({
              id: li.dataset.proposalId,
              state: li.dataset.proposalState,
              applyStatus: li.dataset.applyStatus || 'none',
              chip: (li.querySelector('.proposal-card__chip') || {}).textContent || '',
              inert: (li.querySelector('[data-proposal-inert]') || {}).textContent || '',
              buttons: [...li.querySelectorAll('button')].map(b => ({
                label: b.textContent.trim(),
                h: Math.round(b.getBoundingClientRect().height),
                w: Math.round(b.getBoundingClientRect().width),
              })),
              overflowX: li.scrollWidth > li.clientWidth + 1,
            }))""")
            exp3 = ["a1b2c3d4e5f60708", "1122334455667788", "9988776655443322"]
            probs3 = proposal_card_problems(cards_ap, exp3)
            check("W-90/W-91 Proposals apply states: Applied + Waiting (~6 min) + Queued on Kaneo (PRJ-42) render honestly with 44 px Undo",
                  not probs3 and errors3 == []
                  and [c["applyStatus"] for c in cards_ap] == ["applied", "waiting_undo", "queued_kaneo"]
                  and cards_ap[0]["chip"] == "Applied"
                  and "applying in ~6 min" in cards_ap[1]["inert"]
                  and cards_ap[2]["chip"] == "Queued · PRJ-42"
                  and "Queued on Kaneo (PRJ-42)" in cards_ap[2]["inert"],
                  "; ".join(probs3) or json.dumps(cards_ap))
            page.screenshot(path=os.path.join(pix90, "w90-proposals-apply.png"), full_page=True)
            page.screenshot(path=os.path.join(pix90, "w90-proposals-apply-fold.png"))
            page.locator('.proposal-card[data-apply-status="queued_kaneo"]').scroll_into_view_if_needed()
            page.wait_for_timeout(150)
            page.screenshot(path=os.path.join(pix91, "w91-proposals-queued-kaneo.png"))
            browser.close()
    finally:
        srv3.kill()

    # 6. Empty week profile (`proposals-empty`)
    port2 = free_port()
    srv2 = start_fixture("proposals-empty", port2)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors2: list = []
            page.on("pageerror", lambda e: errors2.append(str(e)))
            page.goto(url(port2, "today"), wait_until="domcontentloaded")
            page.wait_for_selector(".today__list", timeout=8000)
            page.wait_for_timeout(250)
            check("W-63 empty week: Today shows no proposals line",
                  page.locator("[data-today-proposals]").count() == 0)
            page.goto(url(port2, "proposals"), wait_until="domcontentloaded")
            page.wait_for_selector("[data-proposals-empty]", timeout=8000)
            page.wait_for_timeout(250)
            txt = page.locator(".proposals").inner_text()
            check("W-63 empty week: Proposals screen shows '9 slow answers, nothing that fits' and friction counts",
                  "9 slow answers, nothing that fits" in txt and page.locator(".proposals__count-chip").count() >= 7
                  and errors2 == [], txt[:200])
            page.screenshot(path=os.path.join(pix, "w63-proposals-empty.png"))
            browser.close()
    finally:
        srv2.kill()


def telemetry_batch_problems(events: list[dict], forbidden_text: tuple[str, ...] = ()) -> list[str]:
    """Validate captured POST /telemetry events against the W-87 contract & zero-PII rules."""
    probs: list[str] = []
    if not events:
        return ["no telemetry events captured"]
    raw = json.dumps(events).lower()
    for token in forbidden_text:
        if token.lower() in raw:
            probs.append(f"PII/query token leaked into telemetry payload: {token!r}")
    for i, ev in enumerate(events):
        et = ev.get("event_type")
        if et == "screen_dwell":
            if not isinstance(ev.get("dwell_ms"), int) or ev["dwell_ms"] < 0:
                probs.append(f"event[{i}] screen_dwell missing valid dwell_ms")
            if ev.get("audio_ms") is not None:
                probs.append(f"event[{i}] screen_dwell must not carry audio_ms")
        elif et == "audio_segment":
            if not isinstance(ev.get("audio_ms"), int) or ev["audio_ms"] < 0:
                probs.append(f"event[{i}] audio_segment missing valid audio_ms")
            if ev.get("dwell_ms") is not None:
                probs.append(f"event[{i}] audio_segment must not carry dwell_ms")
        elif et == "action":
            if not ev.get("control_id"):
                probs.append(f"event[{i}] action missing control_id")
    return probs


def run_pwa_telemetry() -> None:
    """W-87: first-party PWA telemetry — dwell pause when hidden, zero-PII search, audio segment,
    and 44 px Settings pause toggle that persists and suppresses all posts."""
    from playwright.sync_api import sync_playwright

    print("\n=== W-87: pwa telemetry ===")
    pix = os.path.join(HERE, "..", ".agents", "piv", "pwa-telemetry", "pixels")
    os.makedirs(pix, exist_ok=True)

    # 1. Live profile: session, dwell, actions, zero-PII search, hidden-tab dwell pause, Settings toggle
    port = free_port()
    srv = start_fixture("live", port)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            batches: list = []
            statuses: list = []
            page.on("request", lambda r: batches.append(r.post_data_json) if r.method == "POST" and r.url.endswith("/telemetry") else None)
            page.on("response", lambda r: statuses.append(r.status) if r.request.method == "POST" and r.url.endswith("/telemetry") else None)

            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector(".today__list", timeout=8000)
            page.wait_for_timeout(450)

            # Switch to Records -> Ledger -> run search with sensitive synthetic query
            page.locator('.tab[data-tab="records"]').click()
            page.wait_for_selector('[data-records-tab="ledger"]', timeout=5000)
            page.wait_for_timeout(150)
            page.locator('[data-records-tab="ledger"]').click()
            page.wait_for_timeout(150)
            page.locator('[data-records-search]').fill("dentist appointment ALICE")
            page.locator('[data-records-search-go]').click()
            page.wait_for_selector('[data-search-results]', timeout=5000)
            page.wait_for_timeout(200)

            # Simulate hiding tab -> must flush dwell + queued events immediately and pause dwell
            page.evaluate("""() => {
              Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
              Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_timeout(700)

            # Restore visible briefly and flush dwell: hidden 700ms must NOT inflate dwell
            before_unhide = len(batches)
            page.evaluate("""() => {
              Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
              Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_timeout(80)
            page.evaluate("() => { window.__lifeos_telemetry.flushDwell(); return window.__lifeos_telemetry.flush(); }")
            page.wait_for_timeout(150)

            all_events = [ev for b in batches if isinstance(b, dict) for ev in b.get("events", [])]
            types = {ev.get("event_type") for ev in all_events}
            controls = {ev.get("control_id") for ev in all_events if ev.get("event_type") == "action"}
            probs = telemetry_batch_problems(all_events, forbidden_text=("dentist", "appointment", "alice"))
            post_unhide = [ev for b in batches[before_unhide:] if isinstance(b, dict) for ev in b.get("events", [])]
            hidden_dwell_leak = [ev for ev in post_unhide if ev.get("event_type") == "screen_dwell" and (ev.get("dwell_ms") or 0) >= 400]

            check("W-87 telemetry: visibilitychange flushes 202 batch with session_start, screen_dwell, actions, and zero PII",
                  not probs and statuses and all(s == 202 for s in statuses)
                  and {"session_start", "screen_dwell", "action"} <= types
                  and {"tab_switch", "records_tab", "records_search"} <= controls,
                  "; ".join(probs) or f"types={sorted(types)} controls={sorted(controls)} statuses={statuses}")
            check("W-87 telemetry: hidden tab pauses screen dwell (700 ms hidden does not leak into dwell_ms)",
                  not hidden_dwell_leak, json.dumps(hidden_dwell_leak))

            # Open Settings -> verify 44 px Pause usage telemetry toggle, capture pixel
            page.locator("#settings-open").click()
            page.wait_for_selector("[data-settings-telemetry-pause]", timeout=5000)
            page.wait_for_timeout(200)
            tog = page.locator("[data-settings-telemetry-pause]")
            tog.scroll_into_view_if_needed()
            page.wait_for_timeout(150)
            tog_geo = tog.evaluate("""(el) => {
              const r = el.getBoundingClientRect();
              return { h: Math.round(r.height), text: el.innerText.trim(), pressed: el.getAttribute('aria-pressed') };
            }""")
            check("W-87 Settings: 'Usage telemetry' pause toggle is >= 44 px and defaults to On",
                  tog_geo["h"] >= 44 and "Usage telemetry" in tog_geo["text"] and "On" in tog_geo["text"] and tog_geo["pressed"] == "false",
                  json.dumps(tog_geo))
            page.screenshot(path=os.path.join(pix, "w87-settings-telemetry.png"))
            page.screenshot(path=os.path.join(SHOTS, "w87-settings-telemetry.png"))

            # Toggle pause ON -> suppresses all recording & posting, persists across reload
            tog.click()
            page.wait_for_timeout(150)
            paused_now = page.evaluate("() => window.__lifeos_telemetry.isPaused()")
            count_at_pause = len(batches)
            page.locator("#settings-sheet .btn--close").click()
            page.wait_for_timeout(200)
            page.locator('.tab[data-tab="today"]').click()
            page.wait_for_timeout(350)
            page.evaluate("""() => {
              Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
              document.dispatchEvent(new Event('visibilitychange'));
              return window.__lifeos_telemetry.flush();
            }""")
            page.wait_for_timeout(200)
            q_len_paused = page.evaluate("() => window.__lifeos_telemetry.queueLen()")
            check("W-87 Pause toggle: suppresses all telemetry events & posts immediately",
                  paused_now is True and len(batches) == count_at_pause and q_len_paused == 0,
                  f"paused={paused_now} delta_posts={len(batches) - count_at_pause} q={q_len_paused}")

            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector(".today__list", timeout=8000)
            page.wait_for_timeout(300)
            persisted = page.evaluate("() => ({ paused: window.__lifeos_telemetry.isPaused(), q: window.__lifeos_telemetry.queueLen() })")
            check("W-87 Pause toggle: persists across reload with zero events queued or posted",
                  persisted["paused"] is True and persisted["q"] == 0 and len(batches) == count_at_pause,
                  json.dumps(persisted))
            check("W-87 telemetry live: no script errors", errors == [], str(errors[:2]))
            browser.close()
    finally:
        srv.kill()

    # 2. Debrief-audio profile: audio_segment tracked separately while screen is hidden
    port_a = free_port()
    srv_a = start_fixture("debrief-audio", port_a)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            a_batches: list = []
            page.on("request", lambda r: a_batches.append(r.post_data_json) if r.method == "POST" and r.url.endswith("/telemetry") else None)
            page.goto(url(port_a, "debrief"), wait_until="domcontentloaded")
            page.wait_for_selector("[data-debrief-audio-toggle]", timeout=8000)
            page.locator("[data-debrief-audio-toggle]").first.click()
            page.wait_for_function(
                "() => window.__lifeos_audio && !window.__lifeos_audio.paused && window.__lifeos_audio.currentTime > 0",
                timeout=6000,
            )
            page.evaluate("""() => {
              Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
              Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_timeout(500)
            page.locator("[data-debrief-audio-toggle]").first.click()
            page.wait_for_timeout(120)
            page.evaluate("() => window.__lifeos_telemetry.flush()")
            page.wait_for_timeout(250)
            a_events = [ev for b in a_batches if isinstance(b, dict) for ev in b.get("events", [])]
            audio_segs = [ev for ev in a_events if ev.get("event_type") == "audio_segment"]
            a_probs = telemetry_batch_problems(a_events)
            check("W-87 audio_segment: tracks screen-off audio separately from dwell (audio_ms>=250, dwell_ms=null, screen_hidden=true)",
                  not a_probs and any(
                      (ev.get("audio_ms") or 0) >= 250 and ev.get("dwell_ms") is None
                      and (ev.get("meta") or {}).get("screen_hidden") is True
                      and str(ev.get("target_ref") or "").startswith("debrief:")
                      for ev in audio_segs
                  ),
                  "; ".join(a_probs) or json.dumps(audio_segs))
            browser.close()
    finally:
        srv_a.kill()

    # 3. Rule 10 plants on telemetry_batch_problems
    check("PLANT W-87: query/PII leak in telemetry payload is caught",
          bool(telemetry_batch_problems([{"event_type": "action", "control_id": "records_search", "target_ref": "search:alice"}],
                                        forbidden_text=("alice",))))
    check("PLANT W-87: screen_dwell carrying audio_ms is caught",
          bool(telemetry_batch_problems([{"event_type": "screen_dwell", "dwell_ms": 500, "audio_ms": 500}])))
    check("PLANT W-87: audio_segment carrying dwell_ms is caught",
          bool(telemetry_batch_problems([{"event_type": "audio_segment", "dwell_ms": 500, "audio_ms": 500}])))


def pillar_ui_problems(*, listen_indices: list[int], total_sections: int,
                       empty_text: str, other_open: int) -> list[str]:
    """Pure W-94 (PRJ-16) honesty & audio-order guard, verified with Rule 10 plants."""
    probs: list[str] = []
    expected = list(range(total_sections))
    if listen_indices != expected:
        probs.append(f"Listen mode altered spoken section order: got {listen_indices}, expected {expected}")
    if other_open > 0 and f"{other_open}" not in empty_text:
        probs.append(f"filtered empty state hid {other_open} open item(s) in other pillars: {empty_text!r}")
    return probs


def run_pillar_grouping() -> None:
    """W-94 (PRJ-16): Today pillar lens, Debrief Read/Listen order, Queue Priority/By-pillar, Ledger filter, and Rule 10 plants."""
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("debrief-asks-audio", port)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector("[data-pillar-lens]", timeout=8000)
            page.wait_for_timeout(250)

            # 1. Today lens pill is 44px+, zero horizontal overflow, first waiting row < 640px
            m0 = page.evaluate("""() => {
              const btn = document.querySelector('[data-pillar-lens]');
              const f = document.querySelector('.today__list .card--queue');
              return {
                h: btn ? Math.round(btn.getBoundingClientRect().height) : 0,
                firstRowTop: f ? Math.round(f.getBoundingClientRect().top) : 9999,
                overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
                lens: btn ? btn.dataset.pillarLens : null,
              };
            }""")
            check("W-94 Today lens: 44px target, default all, firstRowTop < 640, zero overflow",
                  m0["h"] >= 44 and m0["lens"] == "all" and m0["firstRowTop"] < 640 and not m0["overflowX"],
                  json.dumps(m0))

            # 2. Focus sheet opens with all 5 canonical pillars + All pillars
            page.click("[data-pillar-lens]")
            page.wait_for_selector("[data-pillar-sheet-list]", timeout=5000)
            picks = page.evaluate("() => [...document.querySelectorAll('[data-pillar-pick]')].map(e => e.dataset.pillarPick)")
            check("W-94 Focus sheet: lists All + 5 canonical pillars in order",
                  picks[:6] == ["all", "faith_people", "health", "career", "creative_learning", "life_ops"],
                  str(picks))

            # 3. Picking an empty pillar (career) shows honest G5 empty state naming other open items
            page.click('[data-pillar-pick="career"]')
            page.wait_for_timeout(300)
            empty_box = page.locator(".today__list [data-pillar-empty='career']").first
            empty_txt = empty_box.inner_text() if empty_box.count() else ""
            check("W-94 Today empty pillar: honest G5 state names other pillars' open items",
                  empty_box.count() == 1 and "other pillars" in empty_txt and "5" in empty_txt,
                  repr(empty_txt))

            # 4. Switch to Faith & People -> filters Today debrief & waiting list, preserves true section index in Debrief Read
            page.click("[data-pillar-lens]")
            page.wait_for_selector('[data-pillar-pick="faith_people"]', timeout=5000)
            page.click('[data-pillar-pick="faith_people"]')
            page.wait_for_timeout(300)
            page.click("[data-debrief-read-all]")
            page.wait_for_selector("[data-pillar-bar]", timeout=5000)
            page.wait_for_timeout(200)
            read_secs = page.evaluate("""() => [...document.querySelectorAll('.debrief-read__section')]
              .map(e => ({ idx: Number(e.dataset.debriefSection), pillar: e.dataset.pillar,
                           jump: e.querySelector('[data-debrief-jump]')?.dataset.debriefJump || null }))""")
            check("W-94 Debrief Read: filters sections to Faith & People while keeping true audio jump index",
                  len(read_secs) == 1 and read_secs[0]["idx"] == 3 and read_secs[0]["jump"] == "3",
                  json.dumps(read_secs))

            # 5. Switch to Listen mode -> ALWAYS renders all 5 sections in original spoken order 0..4
            page.click('[data-debrief-mode="listen"]')
            page.wait_for_timeout(250)
            listen_idxs = page.evaluate("() => [...document.querySelectorAll('.debrief-read__section')].map(e => Number(e.dataset.debriefSection))")
            listen_note = page.locator("[data-listen-order-note]").count()
            probs = pillar_ui_problems(listen_indices=listen_idxs, total_sections=5, empty_text=empty_txt, other_open=5)
            check("W-94 Debrief Listen: preserves all 5 sections in spoken order even when a pillar is focused",
                  not probs and listen_note == 1, "; ".join(probs) or f"note={listen_note}")

            # 6. Clear filter -> Records -> Queue: Priority default, By pillar groups non-empty pillars, sub-tab bar stays full height
            page.click('.tab[data-tab="records"]')
            page.wait_for_selector("[data-pillar-bar]", timeout=5000)
            page.click('[data-pillar-filter="all"]')
            page.wait_for_timeout(250)
            rec_bar_h = page.evaluate("() => Math.round(document.querySelector('.segmented--records')?.getBoundingClientRect().height || 0)")
            check("W-94 Records sub-tab bar: stays full height (>= 36px) with pillar bar present",
                  rec_bar_h >= 36, f"h={rec_bar_h}")
            page.click('[data-queue-mode="pillar"]')
            page.wait_for_timeout(250)
            groups = page.evaluate("() => [...document.querySelectorAll('[data-pillar-group]')].map(e => e.dataset.pillarGroup)")
            check("W-94 Queue By pillar: groups open items under non-empty canonical pillar headings",
                  len(groups) >= 2 and "faith_people" in groups and "life_ops" in groups and "career" not in groups,
                  str(groups))

            # 7. Records -> Ledger: shows pillar bar and filters via ?pillar=
            page.click('[data-records-tab="ledger"]')
            page.wait_for_selector(".ledger [data-pillar-bar]", timeout=5000)
            page.click('.ledger [data-pillar-filter="faith_people"]')
            page.wait_for_timeout(250)
            lg_pillars = page.evaluate("() => [...document.querySelectorAll('.ledger-card')].map(e => e.dataset.pillar)")
            check("W-94 Ledger: 1-tap pillar pill filters ledger items cleanly",
                  lg_pillars == ["faith_people"], str(lg_pillars))

            # 8. Session-only reset: reloading resets pillar focus to All
            page.goto(url(port, "today"), wait_until="domcontentloaded")
            page.wait_for_selector("[data-pillar-lens]", timeout=8000)
            lens_after = page.locator("[data-pillar-lens]").first.get_attribute("data-pillar-lens")
            check("W-94 Session-only: reload resets focus to all pillars so nothing stays silently hidden",
                  lens_after == "all", str(lens_after))
            check("W-94 Pillar UI: no script errors", errors == [], str(errors[:2]))
            browser.close()
    finally:
        srv.kill()

    # 9. Rule 10 plants: prove pillar_ui_problems can fail on real regressions
    check("PLANT W-94: Listen mode dropping sections when filtered is caught",
          bool(pillar_ui_problems(listen_indices=[3], total_sections=5, empty_text="5 open in other pillars", other_open=5)))
    check("PLANT W-94: filtered empty state hiding other pillars' open count is caught",
          bool(pillar_ui_problems(listen_indices=[0, 1, 2, 3, 4], total_sections=5, empty_text="Quiet right now", other_open=5)))


def media_ui_problems(*, body_text: str, img_srcs: list[str], hrefs: list[str]) -> list[str]:
    """Pure W-103 anti-doomscroll & timestamp/clickbait guard, verified with Rule 10 plants."""
    probs: list[str] = []
    if re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", body_text or ""):
        probs.append("Watch surface printed a raw ISO UTC timestamp")
    bad_imgs = [s for s in img_srcs if "ytimg.com" in s or s.startswith("http")]
    if bad_imgs:
        probs.append(f"Watch surface loaded external clickbait image(s): {bad_imgs[:2]}")
    bad_hrefs = [h for h in hrefs if "/shorts/" in h.lower()]
    if bad_hrefs:
        probs.append(f"Watch surface exposed Shorts link(s): {bad_hrefs[:2]}")
    return probs


def run_w103_media_shelf(shots: bool = False) -> None:
    """W-103: 3-tab dock, Watch shelf, pillar/duration filtering, hybrid player, Shorts refusal & progression."""
    from playwright.sync_api import sync_playwright

    port = free_port()
    srv = start_fixture("live", port)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF,
                                      is_mobile=True, has_touch=True)
            ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            page_errors: list[str] = []
            console_errors: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

            page.goto(url(port, "today"), wait_until="networkidle")
            page.wait_for_selector(".today .watch-mod-row", timeout=8000)

            # 1. 3-tab dock geometry (Today, Watch, Records >= 44px)
            tabs = page.evaluate("""() => [...document.querySelectorAll('.tabbar .tab')].map(b => {
              const r = b.getBoundingClientRect();
              return { id: b.dataset.tab, w: Math.round(r.width), h: Math.round(r.height) };
            })""")
            check("W-103 Dock: 3 tabs (Today, Watch, Records) all >= 44px",
                  [t["id"] for t in tabs] == ["today", "watch", "records"]
                  and all(t["w"] >= 44 and t["h"] >= 44 for t in tabs), json.dumps(tabs))

            if shots:
                page.locator(".today .module").nth(4).scroll_into_view_if_needed()
                page.wait_for_timeout(150)
                page.screenshot(path=os.path.join(SHOTS, "w103-today-watch-module.png"))

            # 2. Switch to Watch tab and inspect finite 5-pillar shelf + Before-bed card + Engage podcast badges
            page.click('.tab[data-tab="watch"]')
            page.wait_for_selector("[data-watch-card]", timeout=8000)
            page.wait_for_selector("[data-watch-bedtime-card]", timeout=5000)
            page.wait_for_timeout(200)
            if shots:
                page.screenshot(path=os.path.join(SHOTS, "w103-watch-shelf.png"))

            snap = page.evaluate("""() => ({
              cards: document.querySelectorAll('[data-watch-card]').length,
              podCards: document.querySelectorAll('[data-watch-kind="podcast"]').length,
              engageLinks: [...document.querySelectorAll('[data-watch-engage-link]')].map(a => a.getAttribute('href') || ''),
              bedtimeCard: !!document.querySelector('[data-watch-bedtime-card]'),
              boundary: document.querySelector('[data-watch-boundary]')?.textContent || '',
              overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
              bodyText: document.querySelector('.watch')?.innerText || '',
              imgSrcs: [...document.images].map(i => i.getAttribute('src') || ''),
              hrefs: [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href') || ''),
            })""")
            probs = media_ui_problems(body_text=snap["bodyText"], img_srcs=snap["imgSrcs"], hrefs=snap["hrefs"])
            check("W-103 Watch shelf: finite 6-item 5-pillar YouTube+Podcast shelf, Before-bed card, Engage link, zero overflow/images/Shorts/UTC",
                  snap["cards"] == 6 and snap["podCards"] == 2 and snap["bedtimeCard"]
                  and "https://engage.example.com/" in snap["engageLinks"]
                  and "finite shelf" in snap["boundary"] and not snap["overflowX"] and not probs,
                  f"cards={snap['cards']} pod={snap['podCards']} overflow={snap['overflowX']} probs={probs}")

            # 2b. Mode filters (Before bed, Podcasts) + Follow & open Engage on discovered podcast
            page.click('[data-watch-mode="bedtime"]')
            page.wait_for_timeout(150)
            bed_count = page.locator("[data-watch-card]").count()
            check("W-103 Mode filter: Before bed narrows shelf to calm bedtime picks",
                  bed_count == 3 and page.locator('[data-watch-card="pod_e11a9e0000000001"]').count() == 1,
                  f"bed_count={bed_count}")
            page.click('[data-watch-mode="podcast"]')
            page.wait_for_timeout(150)
            check("W-103 Mode filter: Podcasts shows 2 podcast cards",
                  page.locator("[data-watch-card]").count() == 2)
            page.click('[data-watch-engage-follow="pod_d15c0f0000000002"]')
            page.wait_for_selector('[data-watch-engage-link="pod_d15c0f0000000002"]', timeout=5000)
            check("W-103 Engage handoff: discovered podcast flips to Open in Engage link",
                  page.locator('[data-watch-engage-link="pod_d15c0f0000000002"]').count() == 1)
            page.click('[data-watch-mode="all"]')
            page.wait_for_timeout(150)

            # 3. Pillar + duration filters and honest empty state
            page.click('.watch [data-pillar-filter="career"]')
            page.wait_for_timeout(150)
            check("W-103 Filter: pillar filter narrows shelf to career card",
                  page.locator("[data-watch-card]").count() == 1
                  and page.locator('[data-watch-card="w103VidCr01"]').count() == 1)
            page.click('[data-watch-dur="quick"]')
            page.wait_for_timeout(150)
            empty_txt = page.locator(".watch [data-pillar-empty]").inner_text() if page.locator(".watch [data-pillar-empty]").count() else ""
            check("W-103 Filter empty: honest count of other picks + Show all picks button",
                  "other filters" in empty_txt and page.locator("[data-watch-clear-filters]").count() == 1, repr(empty_txt))
            page.click("[data-watch-clear-filters]")
            page.wait_for_selector("[data-watch-card]", timeout=5000)

            # 3b. Open 1-tap Before-bed audio player + test Sleep timer & Engage link
            page.click('[data-watch-bedtime-listen]')
            page.wait_for_selector('[data-watch-audio]', timeout=8000)
            page.click('[data-watch-sleep="15"]')
            page.wait_for_timeout(100)
            check("W-103 Bedtime audio player: audio stage, Sleep timer 15m, and Engage notes link render",
                  page.locator('[data-watch-sleep="15"].is-on').count() == 1
                  and page.locator('[data-watch-player-engage] a[href="https://engage.example.com/"]').count() == 1)
            if shots:
                page.evaluate("() => { const sb = document.getElementById('sheet-body'); if (sb) sb.scrollTop = 0; }")
                page.wait_for_timeout(100)
                page.screenshot(path=os.path.join(SHOTS, "w103-watch-player.png"))
            page.click('[data-watch-sleep="0"]')
            page.click("#settings-sheet .btn--close")
            page.wait_for_timeout(200)

            # 4. Open ad-free cached Career item -> local <video>, switch Audio, mark watched
            page.click('[data-watch-play="w103VidCr01"]')
            page.wait_for_selector('[data-watch-video="w103VidCr01"]', timeout=8000)
            page.wait_for_timeout(200)
            page.click('[data-player-mode="audio"]')
            page.wait_for_selector('[data-watch-audio="w103VidCr01"]', timeout=5000)
            page.fill("[data-watch-takeaway-input]", "Applied deterministic verification guard.")
            page.click('[data-watch-mark-watched="w103VidCr01"]')
            page.wait_for_selector("[data-watch-momentum]", timeout=8000)
            page.wait_for_timeout(200)
            mom_txt = page.locator("[data-watch-momentum]").inner_text()
            check("W-103 Progression: watched video leaves shelf and updates 7-day momentum",
                  page.locator('[data-watch-card="w103VidCr01"]').count() == 0 and "1 completed" in mom_txt,
                  repr(mom_txt))
            page.click("[data-watch-recent-toggle]")
            page.wait_for_selector("[data-watch-recent-list]", timeout=5000)
            check("W-103 Progression: takeaway is preserved in recent momentum list",
                  "Applied deterministic verification guard." in page.locator("[data-watch-recent-list]").inner_text())

            # 5. Inline privacy facade on uncached item -> click-to-load youtube-nocookie.com?rel=0
            page.click('[data-watch-play="w103VidFt01"]')
            page.wait_for_selector('[data-watch-load-inline="w103VidFt01"]', timeout=5000)
            check("W-103 Inline facade: no iframe mounted before explicit tap",
                  page.locator("[data-watch-iframe]").count() == 0)
            # Verify embed attributes without letting Chromium fail offline iframe DNS in sandbox: inspect after click
            page.click('[data-watch-load-inline="w103VidFt01"]')
            page.wait_for_selector('[data-watch-iframe="w103VidFt01"]', timeout=5000)
            iframe_meta = page.evaluate("""() => {
              const f = document.querySelector('[data-watch-iframe="w103VidFt01"]');
              return f ? { src: f.getAttribute('src') || '', rp: f.getAttribute('referrerpolicy') || '' } : null;
            }""")
            check("W-103 Inline embed: uses youtube-nocookie.com with rel=0 and strict referrerpolicy",
                  iframe_meta is not None
                  and "https://www.youtube-nocookie.com/embed/w103VidFt01" in iframe_meta["src"]
                  and "rel=0" in iframe_meta["src"]
                  and iframe_meta["rp"] == "strict-origin-when-cross-origin",
                  json.dumps(iframe_meta))
            page.click("#settings-sheet .btn--close")
            page.wait_for_timeout(200)
            check("W-103 Watch UI: zero console errors before deliberate 422 Shorts test",
                  console_errors == [], str(console_errors[:3]))

            # 6. Save link refuses Shorts with 422, accepts standard YouTube URL
            page.click("[data-watch-save-open]")
            page.wait_for_selector("[data-watch-save-url]", timeout=5000)
            page.fill("[data-watch-save-url]", "https://www.youtube.com/shorts/abc12345678")
            page.click("[data-watch-save-submit]")
            page.wait_for_selector("[data-watch-save-error]", timeout=5000)
            err_txt = page.locator("[data-watch-save-error]").inner_text()
            check("W-103 Save link: Shorts URL refused loudly", "Shorts" in err_txt, repr(err_txt))
            page.fill("[data-watch-save-url]", "https://www.youtube.com/watch?v=w103Save999")
            page.click('[data-watch-save-pillar="creative_learning"]')
            page.click("[data-watch-save-submit]")
            page.wait_for_selector('[data-watch-card="w103Save999"]', timeout=8000)
            check("W-103 Save link: valid URL saved and appears on Watch shelf",
                  page.locator('[data-watch-card="w103Save999"]').count() == 1)

            # 7. Channels sheet lists trusted channels
            page.click("[data-watch-channels-open]")
            page.wait_for_selector("[data-watch-chan-list]", timeout=5000)
            check("W-103 Channels sheet: lists trusted channels",
                  page.locator("[data-watch-chan-list] .watch-chan-row").count() >= 5)
            page.click("#settings-sheet .btn--close")

            check("W-103 Watch UI: zero uncaught JS errors", page_errors == [], str(page_errors[:3]))
            browser.close()
    finally:
        srv.kill()

    # Rule 10 plants: prove media_ui_problems catches clickbait images, raw UTC, and Shorts
    check("PLANT W-103: external ytimg thumbnail is caught",
          bool(media_ui_problems(body_text="ok", img_srcs=["https://i.ytimg.com/vi/abc/hqdefault.jpg"], hrefs=[])))
    check("PLANT W-103: raw UTC timestamp on Watch surface is caught",
          bool(media_ui_problems(body_text="published 2026-11-28T04:00:00Z", img_srcs=[], hrefs=[])))
    check("PLANT W-103: /shorts/ link on Watch surface is caught",
          bool(media_ui_problems(body_text="ok", img_srcs=[], hrefs=["https://www.youtube.com/shorts/abc"])))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", action="store_true")
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    os.makedirs(SHOTS, exist_ok=True)
    assert_no_undefined_helpers()
    from playwright.sync_api import sync_playwright

    sweep_all = ["live", "noisy", "empty", "notgen", "blank", "error", "live-brief", "live-audio", "stale-brief",
                 "future-event", "scoped", "apishape", "weather-stale",
                 "ownwork-failed", "ownwork-none", "stale-build"]
    #: Profiles that run inside their own plant check rather than the sweep, so they are
    #: absent from the list above on purpose. Named, so the coverage check below can tell
    #: "excluded deliberately" from "forgotten" — an unnamed exception is how the placeholder
    #: profile went unwalked while its own plant went unmentioned.
    plant_only = {"leakbrief", "legacybody", "placeholder", "debrief-morning", "debrief-missing", "debrief-audio"}
    plant_only |= {"debrief-asks", "debrief-asks-audio"}   # W-53: run_debrief_asks(); W-52 + W-53: run_asks_with_audio()
    plant_only |= {"debrief-carried"}                      # W-56: run_debrief_carried()
    plant_only |= {"proposals", "proposals-apply", "proposals-empty"}  # W-63/W-90: run_proposals()

    # Coverage is asserted against the full list, not the `--only` slice: a profile dropped
    # from the list is invisible to every later check, and `--only` is a legitimate narrowing.
    check("the sweep list covers every fixture profile, or names why it does not",
          not (set(FIXTURE_PROFILES) - set(sweep_all) - plant_only),
          f"never swept: {sorted(set(FIXTURE_PROFILES) - set(sweep_all) - plant_only)}")
    profiles = list(sweep_all)

    # W-27's named trap: `--only` filters the list above, so a profile that is not IN it is
    # silently dropped and `--only live,ownwork-failed` would run one profile and print the
    # same green. An unknown name is now a hard error, and coverage is asserted, not assumed.
    if args.only:
        wanted = [p.strip() for p in args.only.split(",") if p.strip()]
        unknown = [p for p in wanted if p not in FIXTURE_PROFILES]
        if unknown:
            print(f"--only names profile(s) the fixture does not serve: {unknown}\n"
                  f"fixture_server.PROFILES = {list(FIXTURE_PROFILES)}")
            return 2
        profiles = [p for p in profiles if p in wanted]

    check("every profile swept in this run is one the fixture actually serves",
          set(profiles) <= set(FIXTURE_PROFILES),
          f"not in fixture_server.PROFILES: {sorted(set(profiles) - set(FIXTURE_PROFILES))}")
    print(f"sweeping {len(profiles)} profiles: {', '.join(profiles)}")

    run_leak_plant()
    run_preview_plant()
    run_ownwork_plant()
    run_stale_brief_plant()
    run_debrief_states()
    run_debrief_asks()                     # W-53: its own function and profile, kept apart from the W-46 states
    run_debrief_carried()                  # W-56: an ask whose earlier twin was answered arrives answered
    run_asks_with_audio()                  # W-52 + W-53 in one reading view
    run_proposals()                        # W-63: weekly proposals Today line, Approve/Not now/Never, empty week
    run_pwa_telemetry()                    # W-87: first-party PWA telemetry, hidden-dwell pause, zero-PII, Settings pause toggle
    run_pillar_grouping()                  # W-94: 5-pillar focus lens, Debrief Read/Listen order, Queue By-pillar, Ledger filter
    run_w103_media_shelf(args.shots)       # W-103: curated 5-pillar Watch shelf, hybrid player, Shorts block & progression

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # a phone: the app is a portrait-locked overlay
        ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                  device_scale_factor=DSF, is_mobile=True,
                                  has_touch=True)
        # Every page in this context evaluates relative time at the fixture's own NOW,
        # so the frozen data and the rendered ages agree no matter what day it is.
        ctx.add_init_script(FROZEN_CLOCK_JS)
        for prof in profiles:
            port = free_port()
            srv = start_fixture(prof, port)
            page = ctx.new_page()
            try:
                run(page, prof, port, args.shots)
            finally:
                page.close()
                srv.kill()
        browser.close()

    # Rule 10: say how much the newest guard actually walked. Every profile that serves an
    # `own_work` object owes one pass of the state guard; `empty`/`notgen` serve no infra rows
    # and `error` serves a 500, so they owe nothing — and that exemption is named, not tacit.
    owes = sum(1 for p in profiles if p not in ("empty", "notgen", "error"))
    check("the own-work state guard ran on every profile that serves one",
          OWNWORK_WALKED >= owes, f"walked {OWNWORK_WALKED} of {owes} profiles")

    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} checks passed")
    if FAILS:
        print("\nfailures:")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
