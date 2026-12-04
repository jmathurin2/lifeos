"""Deployment smoke test against the LIVE origin (scratch file, not committed).

Fixtures prove the renderer. They cannot prove the deployment: Caddy's
handle_path stripping, the client's same-origin API_BASE, and the real payload
only meet at https://lifeos.example.com/app/. This asserts that seam.
"""
import json
import subprocess
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = "https://lifeos.example.com"
fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        fails.append(name)


# --- wire, through the real DNS + TLS path, no --resolve -----------------------
with urllib.request.urlopen(f"{BASE}/brief/latest", timeout=10) as r:
    payload = json.load(r)
row = payload["results"][0]
check("GET /brief/latest over the real origin is published", row["status"] == "published", row["status"])
check("the stored body carries no traceability tags", "[event:" not in row["body"] and "[conflict:" not in row["body"])

# --- the client, in a real browser, from its own origin ------------------------
errors = []
with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 390, "height": 780})
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(f"{BASE}/app/", wait_until="networkidle")

    check("the client document loaded from /app/", "lifeos" in (page.title() or "").lower(), page.title())
    check("app.js executed without JS errors", not errors, "; ".join(errors[:3]))

    # Same-origin means the client's own fetches hit the API at the site root.
    reqs = []
    page.on("requestfinished", lambda r: reqs.append(r.url))
    api_hits = page.evaluate(
        "async ()=>{const r=await fetch('/brief/latest');return {status:r.status,"
        "type:r.headers.get('content-type')||''};}")
    check("same-origin /brief/latest from inside the page reaches the API, not file_server",
          api_hits["status"] == 200 and "json" in api_hits["type"], json.dumps(api_hits))

    # Assets under /app/ resolve relatively, which is why the client lives there.
    # Asserted by the stylesheet actually parsing, not by a guessed custom
    # property: the first version checked `--bg` on body, which tokens.css does
    # not define, and reported a broken deploy that was a broken probe.
    css = page.evaluate(
        "()=>[...document.styleSheets].find(s=>(s.href||'').endsWith('/app/tokens.css'))"
        "?.cssRules?.length || 0")
    check("tokens.css loaded and parsed relative to /app/", css > 100, f"{css} rules")

    # Dev tooling mounted alongside the client must not be reachable.
    blocked = page.evaluate(
        "async ()=>({py: (await fetch('/app/check_web.py')).status,"
        " pyc: (await fetch('/app/__pycache__/')).status})")
    check("repo dev tooling is not served", blocked["py"] == 404 and blocked["pyc"] == 404, json.dumps(blocked))

    # Each tab's own content class, read off the live DOM. The first version used
    # a guessed list (.card/.queue__item/.conflict/.infra__node) and "proved" two
    # of three tabs were empty; they render .thread and .stat.
    for tab, sel in (("queue", ".card"), ("timeline", ".thread"), ("infra", ".stat")):
        page.click(f'#app-tabs button[data-tab="{tab}"]')
        page.wait_for_timeout(1200)
        n = page.locator(sel).count()
        check(f"the {tab} tab renders live content ({sel})", n > 0, f"{n} elements")

    page.click('#app-tabs button[data-tab="queue"]')
    page.wait_for_timeout(1200)
    # The brief is deliberately NOT a tab (it is not a place you go 20 times a
    # day), so it is reached by URL. Verified live: /app/?tab=brief renders one
    # .brief__body with four .brief__section headings.
    page.goto(f"{BASE}/app/?tab=brief", wait_until="networkidle")
    page.wait_for_timeout(1200)
    check("the brief screen renders from the live API at /app/?tab=brief",
          page.locator(".brief__body").count() == 1 and page.locator(".brief__section").count() >= 3,
          f"{page.locator('.brief__body').count()} bodies, {page.locator('.brief__section').count()} headings")
    text = page.evaluate("()=>document.querySelector('.brief__body')?.innerText || ''")
    check("rendered brief contains no machine vocabulary",
          "NOTHING_NEEDS_YOU_TODAY" not in text and "[event:" not in text and "[conflict:" not in text,
          text[:80])
    if not text:
        print("  note  no .brief__body — nothing to assert on the wire check alone")
    browser.close()

print("\n" + (f"{len(fails)} FAILURES: {fails}" if fails else "deployment smoke: all checks passed"))
sys.exit(1 if fails else 0)
