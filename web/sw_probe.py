#!/usr/bin/env python3
"""web/sw_probe.py — prove an installed client actually receives a CSS edit.

The bug this exists for (2026-11-05): `sw.js` was cache-first with a fixed cache key, so
the deployed sheet and the installed PWA could disagree indefinitely. A source read or a
fresh browser profile both looked fine; only an *already-controlled* client was stale.
The fixture gate cannot test this: service workers register only in a secure context and
the fixture runs on http://127.0.0.1. So this probe runs against the deployed origin, in
a throwaway browser profile, and routes the real `tokens.css` request to a marker sheet.

    python3 web/sw_probe.py
    python3 web/sw_probe.py --url https://lifeos.example.com/app/

What it asserts:
  1. a service worker controls the page and its active cache is the expected key;
  2. on reload, the SW performs a network fetch (the marker CSS replaces the real sheet);
  3. removing the route and reloading restores the real sheet (the marker was overwritten,
     not pinned in the cache).

This is a release/spot check, not a pre-commit: it needs the deployed origin and https.
It uses a temporary profile; it never touches the installed PWA's own cache.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile

MARKER = ":root{--sw-marker:42}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="https://lifeos.example.com/app/")
    ap.add_argument("--expect-cache", default="lifeos-shell-v2")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    profile = tempfile.mkdtemp(prefix="lifeos-sw-probe-")
    failures = []

    def check(name, ok, detail=""):
        print(f"  {'ok  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if not ok else ""))
        if not ok:
            failures.append(name)

    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                profile, viewport={"width": 390, "height": 844})
            page = ctx.pages[0]
            page.goto(args.url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(2500)

            info = page.evaluate("""async (expected) => {
              const reg = await navigator.serviceWorker.getRegistration();
              const keys = await caches.keys();
              return {
                controlled: !!navigator.serviceWorker.controller,
                cache: keys.includes(expected),
                keys,
                active: !!(reg && reg.active),
                script: reg && reg.active && reg.active.scriptURL,
              };
            }""", args.expect_cache)
            check("a service worker controls the page", info["controlled"], str(info))
            check(f"the active cache is {args.expect_cache}", info["cache"], str(info["keys"]))
            check("the worker is active", info["active"], str(info))
            check("the worker is sw.js from the app", (info["script"] or "").endswith("/sw.js"),
                  str(info["script"]))

            # The marker is intentionally invalid as a stylesheet: none of the real rules
            # apply, but the custom property proves which bytes the renderer used.
            ctx.route("**/tokens.css*", lambda route: route.fulfill(
                status=200, content_type="text/css", body=MARKER))
            page.reload(wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(1200)
            marker = page.evaluate(
                "getComputedStyle(document.documentElement).getPropertyValue('--sw-marker').trim()")
            check("a reload fetches the network copy, not the cached one", marker == "42",
                  f"--sw-marker={marker!r}")

            ctx.unroute("**/tokens.css*")
            page.reload(wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(1200)
            restored = page.evaluate(
                "getComputedStyle(document.documentElement).getPropertyValue('--sw-marker').trim()")
            check("the real sheet replaces the marker on the next load", restored == "",
                  f"--sw-marker={restored!r}")

            ctx.close()
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    print(f"\n{6 - len(failures)}/6 checks passed · {args.url}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
