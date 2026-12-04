#!/usr/bin/env python3
"""web/baseline_probe.py — measure the rendered UI and diff it against baseline.json.

This is the snapshot, not the gate. `check_web.py` is the gate: it asserts invariants
(does the card overflow? do the surfaces share a recipe?) and must be shown able to fail.
This probe answers a different question: "what did the surface measure last time, and did
this change move it?" It is deterministic by default because it uses the `live-brief`
fixture, not production data.

    python3 web/baseline_probe.py                 # compare fixture to baseline.json
    python3 web/baseline_probe.py --json          # print the snapshot, no comparison
    python3 web/baseline_probe.py --update        # deliberate change: rewrite baseline
    python3 web/baseline_probe.py --url https://lifeos.example.com/app/
                                                  # spot-check the deployed origin
    python3 web/baseline_probe.py --baseline /tmp/planted.json
                                                  # prove the diff can fail

Exit 0 = every invariant holds and every measured value still matches (within 1px/1ms).
Exit 1 = an invariant failed or a value drifted. An intentional drift is not "fixed" by
editing the number in a test; change the token, then `--update`, then record it in
CHANGELOG.md.

The baseline deliberately covers only the *contract* surface: geometry, wrapping, and the
transparency recipe. Contrast and the lit-field fraction are pixel claims and stay in
`check_web.py`; screenshots are gitignored and are not a baseline.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from check_web import FROZEN_CLOCK_JS, free_port, start_fixture  # noqa: E402

BASELINE = os.path.join(HERE, "baseline.json")
VIEWPORT = {"width": 390, "height": 844}
TOL = 1.0

# The same token that broke the published brief (brief.id=5). Injected at measure time so
# the fixture does not have to carry a pathological string permanently.
LONG_TOKEN = "tier/confidence/decided_at/pushed/is_silent/is_clearable/actions_json/device_id"

# selectors measured on each tab. `.notes` is the shared coverage strip and appears on all
# three working surfaces, so its signature is collected repeatedly and compared for drift.
SURFACE_TABS = [
    # W-46: Today's plates are the weather module and the debrief card (its sections add no second
    # blur); the debrief's reading view is a working surface on the shared recipe (`.reading`).
    ("today", ".module", [".module", ".debrief", ".debrief__section"]),
    ("debrief", ".reading", [".reading"]),
    ("queue", ".card", [".notes", ".card"]),
    ("timeline", ".thread", [".notes", ".thread"]),
    ("infra", ".tile", [".notes", ".tile"]),
]

GEO_JS = """() => {
  const q = (s) => document.querySelector(s);
  const t = q('.today'), d = q('.deck'), m = q('.module'), c = q('.count'), h = q('.app-header');
  const g = q('.today__greeting'), deb = q('.debrief'), l = q('.today__list');
  if (!t || !d || !m || !c || !h || !g || !deb || !l) return null;
  const cs = (e) => getComputedStyle(e);
  const mr = m.getBoundingClientRect(), cr = c.getBoundingClientRect();
  return {
    docClientWidth: document.documentElement.clientWidth,
    docScrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    headerHeight: h.getBoundingClientRect().height,
    todayClientWidth: t.clientWidth,
    todayScrollWidth: t.scrollWidth,
    todayPaddingLeft: cs(t).paddingLeft,
    deckClientWidth: d.clientWidth,
    deckScrollWidth: d.scrollWidth,
    deckMarginLeft: cs(d).marginLeft,
    moduleLeft: mr.left,
    moduleWidth: mr.width,
    moduleOverflow: m.scrollWidth - m.clientWidth,
    countLeft: cr.left,
    // W-46: where the first screen's blocks sit. The debrief is the second thing in the column (under
    // the greeting) and the waiting list the third; their tops are the "how far down is it" numbers.
    greetingTop: g.getBoundingClientRect().top,
    debriefTop: deb.getBoundingClientRect().top,
    debriefLeft: deb.getBoundingClientRect().left,
    debriefWidth: deb.getBoundingClientRect().width,
    debriefHeight: deb.getBoundingClientRect().height,
    listTop: l.getBoundingClientRect().top,
    // W-49: the debrief card is an index, so the first waiting row stays on the first screen.
    firstRowTop: (() => { const f = q('.today__list .card--queue'); return f ? f.getBoundingClientRect().top : null; })(),
  };
}"""

WRAP_JS = """() => {
  const b = document.querySelector('.brief'), bb = document.querySelector('.brief__body');
  if (!b || !bb) return null;
  return {
    '.brief': getComputedStyle(b).overflowWrap,
    '.brief__body': getComputedStyle(bb).overflowWrap,
  };
}"""

# W-46/W-49: the debrief's prose is the long text, and since W-49 it renders only in the reading view
# (`?tab=debrief`); Today's card is an index of one-line rows. Both halves of the wrap rule (docs/18 §1):
# `overflow-wrap: anywhere` and `min-width: 0`, on the card (Today) and on the text (reading view).
DEBRIEF_CARD_WRAP_JS = """() => {
  const c = document.querySelector('.debrief');
  if (!c) return null;
  return { '.debrief': getComputedStyle(c).overflowWrap };
}"""

DEBRIEF_TEXT_WRAP_JS = """() => {
  const t = document.querySelector('.debrief__text');
  if (!t) return null;
  return {
    '.debrief__text': getComputedStyle(t).overflowWrap,
    '.debrief__text min-width': getComputedStyle(t).minWidth,
  };
}"""

# The 79-char token goes into the reading view's text; the plate must stay inside the page's one column.
LONG_TOKEN_JS = """(tok) => {
  const text = document.querySelector('.debrief__text');
  const card = document.querySelector('.debrief-read__plate');
  const col = document.querySelector('#app-main');
  if (!text || !card || !col) return null;
  const p = document.createElement('p');
  p.textContent = 'Columns named in the note: ' + tok + '.';
  text.prepend(p);
  const bad = [card, ...card.querySelectorAll('*')]
    .filter((e) => e.scrollWidth > e.clientWidth + 1).length;
  const out = { bad, cardWidth: card.getBoundingClientRect().width,
                todayClientWidth: col.clientWidth };
  p.remove();
  return out;
}"""

SIG_JS = """(sel) => {
  const e = document.querySelector(sel);
  if (!e) return null;
  const c = getComputedStyle(e);
  return {
    background: c.backgroundColor,
    blur: c.backdropFilter || c.webkitBackdropFilter || 'none',
    radius: c.borderRadius,
  };
}"""


def tab_url(base: str, tab: str) -> str:
    s = urlsplit(base)
    q = dict(parse_qsl(s.query, keep_blank_values=True))
    q["tab"] = tab
    return urlunsplit((s.scheme, s.netloc, s.path, urlencode(q), s.fragment))


def rounded(obj):
    if isinstance(obj, dict):
        return {k: rounded(v) for k, v in obj.items()}
    if isinstance(obj, float):
        return round(obj, 1)
    return obj


def require(page, sel: str, where: str) -> None:
    try:
        page.wait_for_selector(sel, timeout=8000)
    except Exception:
        raise SystemExit(f"{where}: no {sel} — the baseline expects a published brief; "
                         "run the fixture (default) or check that the origin has one")


def measure(page, base: str) -> dict:
    page.goto(tab_url(base, "today"), wait_until="networkidle", timeout=30000)
    require(page, ".module", "today")
    # The debrief card renders after the deck exists (its own request). Waiting for `.module` alone
    # measured wrap:null on 2026-11-05 — the module was there, the prose inside it was not yet. Wait
    # for the element the wrap contract is about.
    require(page, ".debrief__row", "today")
    require(page, ".today__list .card--queue", "today")
    geo = page.evaluate(GEO_JS)
    if geo is None:
        raise SystemExit("today did not render .today/.deck/.module/.count/.app-header/.debrief/.today__list")
    card_wrap = page.evaluate(DEBRIEF_CARD_WRAP_JS)

    # W-49: the debrief's text is in the reading view, not on Today.
    page.goto(tab_url(base, "debrief"), wait_until="networkidle", timeout=30000)
    require(page, ".debrief__text", "debrief")
    long_token = page.evaluate(LONG_TOKEN_JS, LONG_TOKEN)
    text_wrap = page.evaluate(DEBRIEF_TEXT_WRAP_JS)
    debrief_wrap = None if card_wrap is None or text_wrap is None else {**card_wrap, **text_wrap}

    # The app's own brief left Today (W-46); its `.brief` article is under Records > Brief
    # (`?tab=brief`). Measure its wrap contract there, otherwise a probe can report `wrap:null`
    # while the rule is live — which happened on 2026-11-05 and is exactly the "probe bug looks
    # like a code defect" trap.
    page.goto(tab_url(base, "brief"), wait_until="networkidle", timeout=30000)
    require(page, ".brief", "brief")
    wrap = page.evaluate(WRAP_JS)
    wrap = None if wrap is None or debrief_wrap is None else {**wrap, **debrief_wrap}

    surfaces, notes_seen = {}, []
    for tab, wait, sels in SURFACE_TABS:
        page.goto(tab_url(base, tab), wait_until="networkidle", timeout=30000)
        require(page, wait, tab)
        for sel in sels:
            sig = page.evaluate(SIG_JS, sel)
            surfaces[sel] = sig
            if sel == ".notes":
                notes_seen.append(sig)

    geo["longTokenBad"] = None if long_token is None else long_token["bad"]
    geo["longTokenCardWidth"] = None if long_token is None else long_token["cardWidth"]
    geo["longTokenTodayWidth"] = None if long_token is None else long_token["todayClientWidth"]
    geo["notesConsistent"] = bool(notes_seen) and all(s == notes_seen[0] for s in notes_seen)

    return {
        "schema": 1,
        "measured_at": date.today().isoformat(),
        "source": base,
        "viewport": dict(VIEWPORT),
        "layout": rounded(geo),
        "wrap": wrap,
        "surfaces": surfaces,
    }


def invariants(snap: dict) -> list[tuple[str, bool, str]]:
    out = []
    L, S = snap.get("layout") or {}, snap.get("surfaces") or {}

    def add(name, ok, detail=""):
        out.append((name, bool(ok), detail))

    add("the page never scrolls horizontally",
        L.get("docScrollWidth", 0) <= L.get("innerWidth", 0) + 1,
        f"{L.get('docScrollWidth')} <= {L.get('innerWidth')}")
    add("the Today column does not overflow",
        L.get("todayScrollWidth", 0) <= L.get("todayClientWidth", 0) + 1,
        f"{L.get('todayScrollWidth')} <= {L.get('todayClientWidth')}")
    add("the deck fits Today's column",
        L.get("deckClientWidth", 0) <= L.get("todayClientWidth", 0) + 1,
        f"{L.get('deckClientWidth')} <= {L.get('todayClientWidth')}")
    add("the first module shares the content gutter",
        abs((L.get("moduleLeft") or 0) - (L.get("countLeft") or 0)) <= 1,
        f"{L.get('moduleLeft')} vs {L.get('countLeft')}")
    add("a module never exceeds the deck width",
        (L.get("moduleWidth") or 0) <= (L.get("deckClientWidth") or 0) + 1,
        f"{L.get('moduleWidth')} <= {L.get('deckClientWidth')}")
    add("a module never overflows itself", L.get("moduleOverflow", 1) <= 1,
        str(L.get("moduleOverflow")))
    add("the 79-char token does not stretch the debrief reading view",
        L.get("longTokenBad") == 0
        and (L.get("longTokenCardWidth") or 0) <= (L.get("longTokenTodayWidth") or 0) + 1,
        f"bad={L.get('longTokenBad')} width={L.get('longTokenCardWidth')} "
        f"column={L.get('longTokenTodayWidth')}")
    add("the debrief card is an index: at most 360 px tall, the first waiting row above y = 640 (W-49)",
        (L.get("debriefHeight") or 1e9) <= 360 and (L.get("firstRowTop") or 1e9) < 640,
        f"card {L.get('debriefHeight')} px, first row y {L.get('firstRowTop')}")
    add("the debrief leads Today: under the greeting, the waiting list under it",
        L.get("greetingTop", 1e9) < L.get("debriefTop", 0) < L.get("listTop", 0)
        and abs((L.get("debriefLeft") or 0) - (L.get("countLeft") or 0)) <= 1,
        f"greeting {L.get('greetingTop')} < debrief {L.get('debriefTop')} < list {L.get('listTop')}")

    w = snap.get("wrap") or {}
    add("long prose is allowed to wrap anywhere",
        w.get(".brief") == "anywhere" and w.get(".brief__body") == "anywhere"
        and w.get(".debrief") == "anywhere" and w.get(".debrief__text") == "anywhere"
        and w.get(".debrief__text min-width") == "0px",
        str(w))

    notes = S.get(".notes") or {}

    def recipe(sig):
        # Fill + blur is the transparency recipe. Radius is a separate shape token
        # (threads are 8px, cards/notes/tiles are 12px) and must not make a surface
        # look "inconsistent" when its depth is identical.
        return ((sig or {}).get("background"), (sig or {}).get("blur"))

    for sel in (".card", ".thread", ".tile"):
        add(f"{sel} shares the notes transparency recipe",
            recipe(S.get(sel)) == recipe(notes), f"{S.get(sel)} vs {notes}")
    add("the shared working surfaces are actually blurred",
        bool(notes) and notes.get("blur", "none") != "none", str(notes))
    add("notes is identical on every working tab", bool(L.get("notesConsistent")),
        str(L.get("notesConsistent")))

    mod, deb, sec = S.get(".module") or {}, S.get(".debrief") or {}, S.get(".debrief__section") or {}
    add("the module is a frosted plate", mod.get("blur", "none") != "none", str(mod))
    add("the debrief card is a frosted plate", deb.get("blur", "none") != "none", str(deb))
    add("a debrief section inside the card adds no second blur",
        sec.get("blur", "none") == "none"
        and sec.get("background") in ("rgba(0, 0, 0, 0)", "transparent"),
        str(sec))
    add("the debrief's reading view is on the working-surface recipe",
        recipe(S.get(".reading")) == recipe(notes), f"{S.get('.reading')} vs {notes}")
    return out


def diff(expected, actual, path="", out=None) -> list[str]:
    if out is None:
        out = []
    skip = {"schema", "measured_at", "source"}
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in expected:
            if not path and key in skip:
                continue
            diff(expected[key], actual.get(key), f"{path}.{key}" if path else key, out)
        for key in actual:
            if key not in expected and not (not path and key in skip):
                out.append(f"{path}.{key}: missing from baseline")
    elif isinstance(expected, (int, float)) and not isinstance(expected, bool) \
            and isinstance(actual, (int, float)) and not isinstance(actual, bool):
        if abs(expected - actual) > TOL:
            out.append(f"{path}: {expected} -> {actual}")
    elif expected != actual:
        out.append(f"{path}: {expected!r} -> {actual!r}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true",
                    help="rewrite baseline.json from the local fixture (deliberate changes only)")
    ap.add_argument("--json", action="store_true", help="print the snapshot and exit")
    ap.add_argument("--url", default="", help="measure a deployed origin instead of the fixture")
    ap.add_argument("--baseline", default=BASELINE, help="baseline JSON to compare against")
    args = ap.parse_args()

    if args.update and args.url:
        raise SystemExit("--update is fixture-only: a production snapshot is data-dependent")

    from playwright.sync_api import sync_playwright

    srv = None
    port = 0
    if args.url:
        base = args.url
        label = args.url
    else:
        port = free_port()
        srv = start_fixture("live-brief", port)
        base = f"http://127.0.0.1:{port}/?api=http://127.0.0.1:{port}"
        label = "fixture:live-brief"

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport=dict(VIEWPORT), device_scale_factor=2,
                                      is_mobile=True, has_touch=True)
            if not args.url:
                ctx.add_init_script(FROZEN_CLOCK_JS)
            page = ctx.new_page()
            snap = measure(page, base)
            browser.close()
    finally:
        if srv:
            srv.kill()

    # The fixture's port is ephemeral; the baseline must not record it or every run diffs.
    snap["source"] = label

    if args.json:
        print(json.dumps(snap, indent=2, sort_keys=True))
        return 0

    failures = []
    inv = invariants(snap)
    for name, ok, detail in inv:
        print(f"  {'ok  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if not ok else ""))
        if not ok:
            failures.append(name)

    if args.update:
        if failures:
            print("\nrefusing to write a baseline that violates an invariant", file=sys.stderr)
            return 1
        with open(args.baseline, "w") as f:
            json.dump(snap, f, indent=2, sort_keys=True)
            f.write("\n")
        print(f"\nwrote {args.baseline} ({label})")
        return 0

    try:
        with open(args.baseline) as f:
            expected = json.load(f)
    except FileNotFoundError:
        print(f"\nno baseline at {args.baseline}; run --update", file=sys.stderr)
        return 1

    drift = diff(expected, snap)
    for d in drift:
        print(f"  DIFF {d}")
    if drift:
        failures.extend(drift)

    print(f"\n{len(inv) - len([i for i in inv if not i[1]])}/{len(inv)} invariants · "
          f"{len(drift)} drift{'s' if len(drift) != 1 else ''} · {label}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
