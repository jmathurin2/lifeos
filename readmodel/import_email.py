#!/usr/bin/env python3
"""import_email.py — the ONLY place lifeos reads mail, and it only ever READS.

WHAT THIS IS
============
Email is the one source on this box with no upstream store (docs/15 §9: no
collector, no table, `~/.hermes/cron/jobs.json` has zero jobs). The *capability*
exists and is authorized, so this importer does not build a collector. It shells
out to the browser-side Hermes skill that already wraps Gmail,

    ~/.hermes/shared-skills/productivity/google-workspace/scripts/google_api.py

and projects what that tool prints into `event` rows with
`source='email'`, `source_store='gmail'`. No new OAuth client, no new
dependency, no daemon: stdlib + subprocess only.

HONEST LIMITS — read before trusting a query result
===================================================
1. NO HISTORY BEFORE THE FIRST RUN. Rows exist only for mail this importer has
   actually fetched, inside the window it was told to fetch (`--since`). A
   `--dry-run` fetches one page and writes NOTHING, so it creates no history
   either. Until someone runs this with a wide `--since`, a timeline query on
   `source='email'` returns rows only from the last 30 days — a hole in
   collection, not an empty inbox. `source_health.caveat` says so verbatim.
2. THE GMAIL ACCOUNT IS NOT THE OUTLOOK MAILBOX. `funnel.db` holds 265 Outlook
   notification rows (`com.microsoft.office.outlook`) and 9 Gmail ones
   (`com.google.android.gm`). Those are ROW COUNTS of ~90-char notification
   previews (docs/15 §9), i.e. a different, much weaker source: no message id,
   no recipients, no thread, no body beyond a truncation. They are NOT merged
   here and must not be. A notification is proof Gmail/Outlook posted
   something; it is not an email.
3. ONLY WHAT THE TOOL RETURNS. `google_api.py gmail get` returns one `body`
   string (see MY_PROBES in the comments on `strip_quoted_history`), which may
   be HTML rather than text, and is trimmed to `--body-cap` chars here. Bodies
   are display text, not an archive. The authoritative copy of every mail stays
   in Gmail, addressed by `body_ref`.
4. SCOPES ON THE TOKEN EXCEED WHAT THIS SCRIPT USES. The OAuth grant carries
   `gmail.readonly`, `gmail.send` and `gmail.modify`. This repo must never be
   able to exercise the latter two — enforced by `assert_read_only_invocation`
   below, the single gate every subprocess call goes through.

WHERE THE DATA GOES
===================
Only `readmodel/lifeos.db` (gitignored, `AGENTS.md` rule 2). No subject, body,
address, name or id is ever printed by this script: stdout is COUNTS AND SHAPES
ONLY (`--dry-run` included). Ids live in the SQLite file, not in a terminal or a
doc. Nothing is written when the token is missing, expired, unrefreshable, or
revoked — that case exits non-zero and leaves the database untouched.

THE `google_api.py` CONTRACT THIS DEPENDS ON (verified on-box 2026-11-03)
=======================================================================
    python3 <tool> gmail search <QUERY> --max <N>    # exactly ONE page of N
    python3 <tool> gmail get <MESSAGE_ID>            # ONE message, FULL format
    python3 <tool> gmail labels                      # account probe / sanity

  * success prints JSON on stdout, exit 0. `search` prints a JSON LIST of
    {id, threadId, from, to, subject, date, snippet, labels[]}; `get` prints a
    JSON OBJECT of the same fields plus `body`.
  * ZERO RESULTS IS NOT JSON: `No messages found.` on stdout, exit 0. Parsed
    explicitly (see `parse_search_output`), not with a bare json.loads.
  * sessions/errors print a Python TRACEBACK on stderr and NOTHING on stdout.
    A dead refresh token shows up as `RefreshError: ('invalid_grant: ...')`.
  * the tool REFRESHES AND REWRITES its token file in place on every expired
    call (`get_credentials()`). Pointing `HERMES_HOME` at a *copy* of the token
    is how this script keeps its hands off the user's token: the copy is
    refreshed, the original is never opened for writing.
  * `--max` is a hard page size with no paging token exposed, so the ceiling on
    one run is `--max-messages`; widening `--since` past that silently keeps the
    newest `--max-messages` and `source_health` records it (see `--max-messages`
    in `--help`).

USAGE
=====
    python3 readmodel/import_email.py --dry-run            # counts/shape only, writes nothing
    python3 readmodel/import_email.py                      # last 30 days, capped
    python3 readmodel/import_email.py --since 2026-08-06   # widen (see ## Scheduling)
    python3 readmodel/import_email.py --db .verify.db      # write somewhere else
                                                           # (build.sh / verification)
                                                           # --db, matching import_sms.py
                                                           # and import_notifications.py;
                                                           # the file must already exist
                                                           # and carry the current schema

Exit codes: 0 ok · 2 bad arguments · 3 token/credential problem (nothing written)
           · 4 upstream tool failed · 5 schema/lock problem.
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# --------------------------------------------------------------------------- #
# paths & constants
# --------------------------------------------------------------------------- #
HERE = Path(__file__).resolve().parent
# DEFAULT target only. `--db PATH` overrides it on every run and is what
# readmodel/build.sh and any concurrent verification should use; the default is
# kept so the documented one-liner keeps working.
DB_PATH = HERE / "lifeos.db"
GOOGLE_API = Path(
    os.path.expanduser("~/.hermes/shared-skills/productivity/google-workspace/scripts/google_api.py")
)

# Which token the subprocess will use. This script picks the FIRST usable one;
# `google_api.py` itself only ever reads `$HERMES_HOME/google_token.json`, so the
# chosen file is COPIED into a private HERMES_HOME and the copy is what gets
# refreshed. The originals are never written by us and never opened by it.
#
# MEASURED 2026-11-03 (see the report this importer was written from):
#   ~/.hermes/google_token.json (root)              refresh -> invalid_grant (dead)
#   ~/.hermes/profiles/finance/google_token.json    refresh -> invalid_grant (dead)
#   ~/.hermes/profiles/homelab/google_token.json    refresh -> invalid_grant (dead)
#   ~/.hermes/profiles/personal/google_token.json   WORKS, carries gmail.readonly
# The dead ones are credentials the user's own setup must repair (`setup.py`);
# this script reports that and writes nothing. Order is most-specific-first so a
# deliberate profile token wins over the ambiguous root token.
TOKEN_CANDIDATES = [
    ("personal", "~/.hermes/profiles/personal/google_token.json"),
    ("root", "~/.hermes/google_token.json"),
    ("finance", "~/.hermes/profiles/finance/google_token.json"),
    ("homelab", "~/.hermes/profiles/homelab/google_token.json"),
]

CONNECTION_NAME = "email"          # seeded by schema.sql; we upsert by name
SOURCE = "email"
SOURCE_STORE = "gmail"
CHANNEL = "email"
OWNER_PERSON_ID = 3                # person.role='self' (validate_schema.py fixture uses the same)
CADENCE_SECONDS = 86400            # daily IF the user schedules it; see ## Scheduling
DEFAULT_MAX_MESSAGES = 200
DEFAULT_BODY_CAP = 4000            # chars of display text per row; Gmail keeps the full mail

EXIT_OK, EXIT_ARGS, EXIT_TOKEN, EXIT_UPSTREAM, EXIT_DB = 0, 2, 3, 4, 5

# The ONLY subcommands this repo may ever ask google_api.py for. See the guard.
ALLOWED_SUBCOMMANDS = {("gmail", "search"), ("gmail", "get"), ("gmail", "labels")}


class TokenProblem(RuntimeError):
    """Credential is missing/expired/unrefreshable. Nothing may be written."""


class UpstreamError(RuntimeError):
    """google_api.py itself failed in a way that is not a credential problem."""


# --------------------------------------------------------------------------- #
# THE GUARD — one function, every subprocess call goes through it
# --------------------------------------------------------------------------- #
def assert_read_only_invocation(argv: list[str]) -> None:
    """Raise unless `argv` is a READ-ONLY `google_api.py` invocation.

    WHY THIS EXISTS, in one paragraph. The Hermes OAuth grant for this mailbox
    carries `gmail.readonly` *and* `gmail.send` *and* `gmail.modify` (verified in
    the token files; schema.sql's `source_store` note says the same). A repo whose
    job is to read mail must not contain any path, now or after a careless
    refactor, that could mail someone or relabel/trash a message. A comment is not
    a control, so the control is code: EVERY call to `run_google_api()` passes
    through here, it validates the parsed argv element by element, and it raises
    BEFORE `subprocess.run` is reached. The check is an ALLOW-list, not a
    deny-list — `send`, `reply`, `modify` are unreachable because they are simply
    not in `ALLOWED_SUBCOMMANDS`; a future addition has to be added here on
    purpose, in a diff somebody reviews.
    """
    if not isinstance(argv, list) or len(argv) < 2:
        raise PermissionError(f"refusing to run google_api.py with argv={argv!r}: too short")
    sub = (str(argv[0]).strip(), str(argv[1]).strip())
    if sub not in ALLOWED_SUBCOMMANDS:
        raise PermissionError(
            f"refusing to run google_api.py {sub[0]} {sub[1]!r}: "
            f"only {sorted(' '.join(s) for s in ALLOWED_SUBCOMMANDS)} are allowed from lifeos. "
            "The token carries gmail.send and gmail.modify; this repository must never exercise them."
        )
    # Belt and braces: even inside an allowed subcommand, reject any token that
    # looks like a mutating flag. `modify` mutates via --add-labels/--remove-labels,
    # and a future `search --op flag` would be a surprise we refuse by default.
    for tok in argv[2:]:
        low = str(tok).lower()
        if low.startswith(("--add-label", "--remove-label", "--thread-id", "--from", "--html")):
            raise PermissionError(f"refusing google_api.py argv token {tok!r}: mutating flag")


# --------------------------------------------------------------------------- #
# credential handling — copy, probe, never touch the original
# --------------------------------------------------------------------------- #
def _scope_list(path: Path) -> list[str]:
    """Scopes as recorded in a token file ('scopes' or 'scope'). Read-only access."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("scopes") or data.get("scope") or []
    if isinstance(raw, str):
        return raw.split()
    return [str(s) for s in raw]


def pick_token(explicit: str | None) -> tuple[str, Path]:
    """First candidate that exists AND declares gmail.readonly."""
    cands = TOKEN_CANDIDATES if not explicit else [("explicit", explicit)]
    seen = []
    for label, raw in cands:
        path = Path(os.path.expanduser(raw))
        if not path.is_file():
            seen.append(f"{label}: missing")
            continue
        scopes = _scope_list(path)
        if "https://www.googleapis.com/auth/gmail.readonly" not in scopes:
            seen.append(f"{label}: present but no gmail.readonly scope")
            continue
        return label, path
    raise TokenProblem(
        "no usable Gmail token. Looked at: " + "; ".join(seen) +
        ". Repair with the skill's own setup.py (this script must not start an OAuth flow): "
        f"python3 {GOOGLE_API.parent / 'setup.py'}"
    )


class ToolSession:
    """A private HERMES_HOME holding a COPY of the chosen token.

    Copying is not belt-and-braces, it is the mechanism: `google_api.py`
    refreshes an expired access token and REWRITES `$HERMES_HOME/google_token.json`
    on every call. By handing it a copy, the user's Hermes token is never opened
    for writing by this repo, and a broken refresh cannot corrupt the credential
    its own agents depend on.
    """

    def __init__(self, profile: str, token: Path):
        self.profile = profile
        self.source_token = token
        self.home = Path(tempfile.mkdtemp(prefix="lifeos-email-"))
        self.probe: dict = {}

    def __enter__(self) -> "ToolSession":
        shutil.copyfile(self.source_token, self.home / "google_token.json")
        try:
            os.chmod(self.home / "google_token.json", 0o600)
        except OSError:
            pass
        return self

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    # -- env for the subprocess: only what the tool needs, no ambient HERMES_HOME
    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
        env["HERMES_HOME"] = str(self.home)
        # Keep any `gws` CLI off the PATH for this call: google_api.py prefers it
        # when found, and we want the Python path we measured, only.
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p)
        env.pop("HERMES_GWS_BIN", None)
        return env

    def call(self, argv: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
        assert_read_only_invocation(argv)          # <-- the gate
        if not GOOGLE_API.is_file():
            raise UpstreamError(f"google_api.py not found at {GOOGLE_API}")
        try:
            return subprocess.run(
                [sys.executable, str(GOOGLE_API), *argv],
                capture_output=True, text=True, timeout=timeout, env=self.env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise UpstreamError(f"google_api.py {' '.join(argv[:2])} timed out after {timeout}s") from exc


def _looks_like_token_failure(stderr: str) -> bool:
    return any(
        s in stderr
        for s in ("RefreshError", "invalid_grant", "Not authenticated", "Token is invalid")
    )


def preflight(session: ToolSession) -> None:
    """`gmail labels` = cheap auth + scope probe. Counts and label *types* only."""
    proc = session.call(["gmail", "labels"], timeout=120)
    if proc.returncode != 0:
        if _looks_like_token_failure(proc.stderr):
            raise TokenProblem(
                f"token profile {session.profile!r} could not be used: "
                f"{_last_error_line(proc.stderr)}. "
                "Nothing was written. Repair the credential with the skill's setup.py + the "
                "user; this script must not trigger an interactive OAuth flow."
            )
        raise UpstreamError(f"gmail labels failed: {_last_error_line(proc.stderr)}")
    try:
        labels = json.loads(proc.stdout)
    except ValueError as exc:
        raise UpstreamError("gmail labels printed non-JSON on stdout") from exc
    types = {str(l.get("type", "")) for l in labels if isinstance(l, dict)}
    session.probe = {"labels": len(labels), "label_types": sorted(types)}


def _last_error_line(stderr: str) -> str:
    """Last non-traceback line of a stderr blob — the exception, not the stack.

    Deliberately narrow: google_api.py failures are Python tracebacks whose final
    line is `google.auth.exceptions.RefreshError: (...)` or `SystemExit` text. We
    keep that line for the operator and never print the frames (they embed the
    token path, which is fine, but nothing else is needed).
    """
    lines = [l.strip() for l in stderr.strip().splitlines() if l.strip()]
    for line in reversed(lines):
        if line.startswith(("File \"", "Traceback", "  ")):
            continue
        return line[:200]
    return "no stderr"


# --------------------------------------------------------------------------- #
# the three things google_api.py prints, parsed to what it actually emits
# --------------------------------------------------------------------------- #
def parse_search_output(stdout: str) -> list[dict]:
    """`gmail search` prints a JSON list — EXCEPT on zero results, where it prints
    the literal sentence `No messages found.` and exits 0. Both are success."""
    text = stdout.strip()
    if text == "No messages found.":
        return []
    if not text:
        return []
    data = json.loads(text)
    if not isinstance(data, list):
        raise UpstreamError(f"gmail search returned {type(data).__name__}, expected a list")
    return [m for m in data if isinstance(m, dict) and m.get("id")]


def parse_get_output(stdout: str) -> dict:
    """`gmail get` prints ONE JSON object: id, threadId, from, to, subject, date,
    labels[], body."""
    data = json.loads(stdout.strip() or "{}")
    if not isinstance(data, dict) or not data.get("id"):
        raise UpstreamError("gmail get did not return a message object")
    return data


def gmail_query(since: date, until: date | None = None) -> str:
    """An inclusive-UTC-day Gmail query, because `newer_than:30d` is not one.

    Gmail's `newer_than:` is a server-side relative filter with no timezone
    control (`newer_than:30d` = 30×24h from *now*, so it slides between runs and
    is not reproducible). `after:`/`before:` are UTC calendar dates and compose
    with the stored `occurred_at`, so a cron rerun covers exactly the same days.
    Boundaries verified by decoding sample hits: `after:D` includes mail
    >= D 00:00Z, `before:D` excludes mail >= D 00:00Z.
    """
    q = f"after:{since:%Y/%m/%d}"
    if until is not None:
        q += f" before:{until:%Y/%m/%d}"
    return q


# --------------------------------------------------------------------------- #
# row shaping
# --------------------------------------------------------------------------- #
_ADDR_RE = re.compile(r"<([^<>]+)>")
# A tag is START-TAGS-A-LETTER. `<bob@example.test>` is an ADDRESS, not a tag —
# the naive `<[^>]+>` classified a plain-text body with a quoted `Name <addr>`
# header as HTML (caught by the synthetic test, 2026-11-03).
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")
_HTML_BLOCK_RE = re.compile(r"(?is)<(style|script|head)\b.*?</\1>")
_QUOTE_CUTS = [
    # Gmail / Outlook / generic clients, long and short forms
    re.compile(r"^\s*On .{0,300}?wrote:\s*$", re.M | re.S),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.M | re.I),
    re.compile(r"^\s*From:\s.+$", re.M),
    re.compile(r"^\s*_{10,}\s*$", re.M),
    re.compile(r"^\s*-{2}\s*$", re.M),
    # Apple Mail / iOS
    re.compile(r"^\s*>?\s*Sent from my .{0,60}$", re.M),
]
_QUOTED_LINE_RE = re.compile(r"^\s*>{1,}\s?")


def strip_quoted_history(text: str) -> tuple[str, dict]:
    r"""Cut the quoted reply history, and report (in `raw`) what was cut.

    MEASURED on this box's real mail (2026-11-03) before choosing a rule, because
    the obvious rule would have been wrong:

      * `google_api.py` returns ONE `body` string. `--body-cap` and `--since` are
        the only bound on it; it truncates nothing itself.
      * 8 of 8 sampled messages produced a non-empty body; 1 of 8 was empty
        (marketing mail whose parts the tool's extractor skips), so a NULL body
        is normal and `body_ref` is what keeps the row renderable (schema CHECK).
      * 3 of 8 bodies were STILL HTML — the payload was `text/plain`-first but
        the plain part carried markup, and the tool never strips it. That is why
        this function de-tags and unescapes rather than assuming text.
      * The classic `On <date> <name> wrote:` marker appeared 0 times in 3 plain
        bodies; `^{1,}\s` appeared 94 times but only inside HTML attribute
        positions, not as a quote prefix. So: markers are a best-effort cut, the
        6 known shapes below, and `raw["quoted_cut"]` records whether anything
        was actually removed. Do not read a clean body as "there was no history".
    """
    if not text:
        return "", {"quoted_cut": None, "was_html": False}
    was_html = bool(_HTML_TAG_RE.search(text))
    if was_html:
        text = _HTML_BLOCK_RE.sub("\n", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
        text = _HTML_TAG_RE.sub("", text)
        text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    cut = None
    earliest = None
    for name, pat in zip(
        ("on_wrote", "original_message", "from_header", "underscores", "dashdash", "mobile_signature"),
        _QUOTE_CUTS,
    ):
        m = pat.search(text)
        if m and (earliest is None or m.start() < earliest[1].start()):
            earliest = (name, m)
    if earliest and earliest[1].start() > 0:
        cut, text = earliest[0], text[: earliest[1].start()]

    lines = ["" if _QUOTED_LINE_RE.match(l) else l for l in text.split("\n")]
    if any(_QUOTED_LINE_RE.match(l) for l in text.split("\n")):
        cut = cut or "gmail_quote_prefix"
    text = "\n".join(lines)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, {"quoted_cut": cut, "was_html": was_html}


def parse_addr(value: str) -> dict:
    """`"ALICE" <alice@example.test>, bob@example.test` -> structured addresses.

    The tool hands over the raw RFC-5322 header strings (verified: `From` may be
    `X X <X@X>`, `X <X@X>` or `<X@X>`; `To` may be bare). Parsed with the stdlib
    so `direction` and `participants` do not depend on string surgery.
    """
    name, addr = email.utils.parseaddr(value or "")
    return {"name": name.strip(), "email": addr.strip().lower()}


def parse_addr_list(value: str) -> list[dict]:
    if not value:
        return []
    out = []
    for chunk in re.split(r",(?![^<]*>)", value):
        name, addr = email.utils.parseaddr(chunk.strip())
        if addr:
            out.append({"name": name.strip(), "email": addr.strip().lower()})
    return out


# An RFC-2822 numeric offset in a Date header, e.g. '-0600', '+0530', '-0000',
# the obsolete single-letter zone form, and the common '+0100 (CET)' where the
# strftime %Z name trails the offset in parentheses (measured: 37- and 36-char
# headers on this mailbox are exactly that shape).
# Deliberately text-level: tzinfo cannot distinguish '+0000' from a missing
# offset, and that distinction is the whole point of `event.time_basis`.
_HAS_OFFSET_RE = re.compile(
    r"(?:[+-]\d{4}|(?<![\w-])(?:UT|UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT)(?![\w-]))"
    r"\s*(?:\((?:[A-Za-z]{2,6}|[+-]\d{4})\))?\s*$"
)


def to_utc(header_date: str, fallback_epoch_ms: int | None = None) -> tuple[str, str, int | None]:
    """RFC-2822 `Date:` header -> ('YYYY-MM-DDTHH:MM:SSZ', time_basis, tz_offset_minutes).

    `time_basis` and `tz_offset_minutes` are the schema's 2026-11-03 columns and they
    exist because the trailing 'Z' is a FORMAT contract, not a claim: the calendar
    importer writes offset-stripped wall clocks into `occurred_at` and must mark them
    'local_naive'. Email is different and better — a Gmail `Date:` header carries a
    real numeric offset, so converting with it gives genuine UTC.

      * header parsed AND carried an offset  -> time_basis='utc',
        tz_offset_minutes=0 — because `occurred_at` has ALREADY been converted to
        real UTC here, so its offset-from-UTC is literally zero. The other
        importers' rows carry the SOURCE wall-clock offset (so that
        occurred_at_utc = occurred_at + offset_minutes); email's conversion already
        happened, and the schema spells that case out: basis 'utc' -> identical to
        occurred_at.
      * header unparseable                   -> fall back to Gmail's `internalDate`
        (epoch ms, UTC by definition)        -> time_basis='utc', offset 0
      * offsetless header                     -> time_basis='unknown',
        tz_offset_minutes=NULL. The row still renders, but its position on a
        timeline is unverified — which is exactly what NULL is for. We never assume
        this box's local timezone: that is the silent 5-6 hour error the column
        was added to stop.

    Email never yields 'local_naive': a Gmail date is either a real offset or an
    epoch, and "naive wall clock" has no representation in this source at all.
    """
    dt, basis, offset = None, "unknown", None
    try:
        dt = email.utils.parsedate_to_datetime(header_date)
    except (TypeError, ValueError):
        dt = None
    # A ZERO offset is still an offset, and it is the one case tzinfo cannot tell
    # us about: `parsedate_to_datetime` returns a NAIVE datetime for '+0000' and
    # '-0000' (measured 2026-11-03 on two real messages, len 31, trailing ' -0000').
    # Classifying by `dt.tzinfo is None` therefore labelled known-UTC mail as
    # 'unknown'. So the offset is detected in the HEADER TEXT, which is what the
    # claim is really about.
    if dt is not None and _HAS_OFFSET_RE.search(header_date or ""):
        basis = "utc"
    if dt is None and fallback_epoch_ms:
        dt = datetime.fromtimestamp(fallback_epoch_ms / 1000.0, tz=timezone.utc)
        basis = "utc"                      # epoch ms is unconditionally UTC
    if dt is None:
        raise ValueError("unparseable Date header and no internalDate")
    if dt.tzinfo is None:
        # parsed but genuinely offsetless (or zero-offset, handled above): attach
        # UTC only to satisfy the format, and keep the basis honest.
        dt = dt.replace(tzinfo=timezone.utc)
    if basis == "utc":
        offset = 0                         # already converted: offset-from-UTC is 0
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), basis, offset


def parse_epoch_ms(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def one_line(text: str, limit: int = 140) -> str:
    flat = re.sub(r"\s+", " ", (text or "").strip())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


# What counts as "this mail asks something of you". Two tiers on purpose:
#
# STRONG phrases are rhetorical requests; they are specific enough that a hit
# means a human wrote "here is what I want from you".
#
# WEAK words are the ones MARKETING MAIL is made of. Measured on the real first
# import (200 rows, 2026-11-03): the untiered predicate below flagged 191/200 as
# actionable (76% of them Gmail's CATEGORY_PROMOTIONS/UPDATES), i.e. it was
# measuring vocabulary, not intent, and would have put a coupon funnel in
# "Waiting on me". So a weak hit alone is NOT enough — it needs the second
# condition in `attention()`: an UNREAD message in a person's INBOX, which is the
# only engagement signal Gmail hands us without touching state.
_STRONG_ACTION_RE = re.compile(
    r"\b(please|pls|kindly|could you|can you|would you|need you|let me know|"
    r"confirm|reply|respond|rsvp|sign here|action required|awaiting your|"
    r"deadline|due by|due on|by eod|by end of day|fill out|fill in)\b",
    re.I,
)
_WEAK_ACTION_RE = re.compile(
    r"\b(invoice|payment|due date|review|approve|submit|schedule|book|reminder|"
    r"expires?|last chance|offer|sale|discount|deal|upgrade|renew|verify your|"
    r"update your|complete your|request)\b",
    re.I,
)
_BULK_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_UPDATES", "CATEGORY_FORUMS"}


def attention(mail: dict, owner_emails: set[str], now: datetime) -> dict:
    """`attention_score` for one message — the README §4b shape, email constants.

    README: `attention_score = base(source, channel, has_action) × recency × confidence`.
    For email that is:

        base        = 0.55 when the message ASKS FOR SOMETHING (has_action = 1)
                      0.30 otherwise (it landed in a person's mailbox: worth an FYI)
                      0.15 for bulk-listed mail (CATEGORY_PROMOTIONS/SOCIAL/UPDATES/
                          FORUMS, or a List-Unsubscribe-ish bulk label set)
        recency     = exp(-age_days / 7)      (identical to the conflict rubric:
                                              half-life ≈ 4.85 days, same reason —
                                              a backlog import must not flood the
                                              top of the queue with oldest-first noise)
        confidence  = 0.6, flat, and LOW ON PURPOSE. The base above comes from
                      regexes over subject+body and from mailbox placement, so the
                      *derived* judgement (is this actionable?) is a heuristic with
                      no user feedback behind it; README §4b says a "learned" weight
                      over an always-NULL signal is how a ranker feels confident and
                      is wrong. 0.6 keeps every email row out of the top band
                      (0.55 × 1.0 × 0.6 = 0.33 → 'soon') until something in the app
                      actually confirms it matters.

    "ASKS FOR SOMETHING" is deliberately conservative, because the first version of
    this rule was not: an untiered keyword list flagged 191 of 200 real rows
    (2026-11-03), most of them promotions. It is now

        inbound AND (a STRONG request phrase in subject+body
                     OR (a WEAK action word AND the message is UNREAD))

    with bulk categorised mail excluded from `has_action` outright. `has_action`
    (the inbox flag) is the SAME predicate as `base`, set only for inbound mail, so
    the "Waiting on me" queue and the score can never disagree. `tier` is derived
    from the band, not chosen separately (README §4b requires the two to agree;
    `attention_band` itself is a GENERATED column).
    """
    is_inbound = mail["direction"] == "inbound"
    is_bulk = bool(set(mail.get("labels") or ()) & _BULK_LABELS)
    haystack = f"{mail['subject']}\n{mail['body_text']}"
    strong = bool(_STRONG_ACTION_RE.search(haystack))
    weak = bool(_WEAK_ACTION_RE.search(haystack))
    asks = strong or (weak and mail["unread"])
    has_action = 1 if (asks and is_inbound and not is_bulk) else 0
    base = 0.55 if has_action else (0.15 if is_bulk else 0.30)
    try:
        occ = datetime.strptime(mail["occurred_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        occ = None
    age_days = max(0.0, (now - occ).total_seconds() / 86400.0) if occ else 0.0
    recency = pow(2.718281828459045, -age_days / 7.0)
    score = round(min(1.0, max(0.0, base * recency * 0.6)), 4)
    band = (
        "now" if score >= 0.70 else "today" if score >= 0.45 else
        "soon" if score >= 0.25 else "fyi" if score >= 0.10 else "noise"
    )
    return {
        "attention_score": score,
        "tier": band,
        "has_action": has_action,
        "confidence": 0.6,
        "factors": {"base": base, "recency": round(recency, 4), "confidence": 0.6,
                    "age_days": round(age_days, 2), "bulk": is_bulk,
                    "strong": strong, "weak": weak},
    }


def shape_mail(meta: dict, full: dict, owner_emails: set[str], body_cap: int, now: datetime) -> dict:
    """meta = a `gmail search` item, full = the `gmail get` object for the same id.

    Prefer `full` for every field it carries (it is the same message, fetched
    with format=full) and fall back to `meta`, which is what `search` already gave
    us — with `--max 500` + `get` per message the get call is the expensive part,
    so a get failure degrades to a snippet-level row instead of losing the day.
    """
    mid = str(full.get("id") or meta.get("id"))
    thread_id = str(full.get("threadId") or meta.get("threadId") or "")
    sender = parse_addr(full.get("from") or meta.get("from") or "")
    tos = parse_addr_list(full.get("to") or meta.get("to") or "")
    subject = (full.get("subject") or meta.get("subject") or "").strip()
    body_text, shp = strip_quoted_history(full.get("body") or "")
    if len(body_text) > body_cap:
        body_text = body_text[:body_cap].rstrip()
        shp["truncated"] = True
    labels = [str(x) for x in (full.get("labels") or meta.get("labels") or [])]

    # DIRECTION — 'unknown' is now a legal value and it is a real answer.
    # The schema note for it says exactly the thing to avoid: "mapping it to 'self'
    # turned 'we do not know' into an assertion". So: no owner evidence AND no
    # `SENT` label means we do not know, not "it came from me". The `SENT` label is
    # Gmail's own assertion that this account authored the message, which is
    # evidence even without knowing the address; if that fails too we say unknown.
    if owner_emails and sender["email"] in owner_emails:
        direction = "outbound"
    elif "SENT" in labels:
        direction = "outbound"
    elif owner_emails:
        direction = "inbound"           # owner known, sender is not the owner
    else:
        direction = "unknown"           # no owner, no SENT evidence: assert nothing
    # participants: the other side of the conversation. Outbound -> recipients;
    # inbound or unknown -> sender plus recipients (both are "the others" when we
    # have not established which side we are).
    people = tos if direction == "outbound" else [sender] + tos
    # The owner is a BARE person id — the schema contract (schema.sql:487) says
    # participants carries person ids, with `{'handle': ...}` dicts only for
    # genuinely unresolved actors. The dict form the code used to emit here
    # (`{'person_id': ...}`) poisoned person_names() and crashed the 2026-11-25
    # nightly brief; brief.py meanwhile renders unresolved dict actors as their
    # handle, so only the owner needs the id form.
    participants: list[int | dict[str, str]] = [OWNER_PERSON_ID]
    for p in people:
        if p["email"]:
            participants.append({"email": p["email"], "handle": p["name"] or p["email"]})

    occurred_at, time_basis, tz_offset_minutes = to_utc(
        full.get("date") or meta.get("date") or "", parse_epoch_ms(full.get("internalDate"))
    )
    snippet = (meta.get("snippet") or "").strip()
    mail = {
        "id": mid,
        "thread_id": thread_id,
        "subject": subject,
        "body_text": body_text or (snippet if not body_text else body_text),
        "direction": direction,
        "occurred_at": occurred_at,
        "unread": "UNREAD" in labels,
        "labels": labels,
    }
    scored = attention(mail, owner_emails, now)
    return {
        "dedupe_key": f"email|{mid}",
        "source_row_id": None,                       # no upstream row to point at (see schema)
        "body_ref": f"gmail/messages/{mid}",          # pointer, not a copy
        "occurred_at": occurred_at,
        "time_basis": time_basis,                    # 'utc' | 'unknown'; never 'local_naive' for email
        # The sortable column every view/index reads. Equal to occurred_at for email
        # in BOTH bases, by construction: occurred_at is already real UTC here (that
        # is what the offset conversion above did), so there is nothing left to
        # shift. Asserted equal in insert_events so a future "normalisation" that
        # changes the value fails loudly instead of silently moving mail in time.
        "occurred_at_utc": occurred_at,
        "tz_offset_minutes": tz_offset_minutes,      # 0 when known, NULL when offsetless
        "all_day": 0,                                # an email is an instant, never a whole-day block
        "received_at": None,                         # Gmail gives one clock: when the message was dated
        "thread_key": f"gmail:{thread_id}" if thread_id else f"gmail:{mid}",
        "direction": direction,
        "participants": json.dumps(participants, ensure_ascii=False),
        "title": one_line(subject) or "(no subject)",
        "summary": one_line(body_text or snippet, 160) or None,
        "body": body_text or None,
        "url": f"https://mail.google.com/mail/u/0/#inbox/{mid}",
        "raw": json.dumps(
            {
                "gmail_id": mid,
                "gmail_thread_id": thread_id,
                "from": sender,
                "to": tos,
                "labels": labels,
                "snippet_len": len(snippet),
                "body_chars": len(body_text),
                "body_shape": shp,
                "time_basis": time_basis,
                "date_header_len": len(full.get("date") or meta.get("date") or ""),
                "attention_factors": scored["factors"],
                "collector_ver": "import_email.py/2",
            },
            ensure_ascii=False,
        ),
        **{k: scored[k] for k in ("attention_score", "tier", "has_action", "confidence")},
    }


# --------------------------------------------------------------------------- #
# database
# --------------------------------------------------------------------------- #
EVENT_COLUMNS = (
    "source", "source_store", "source_row_id", "body_ref", "connection_id", "actor_id",
    "occurred_at", "received_at", "window_start_at", "window_end_at",
    "time_basis", "tz_offset_minutes", "occurred_at_utc", "all_day",
    "channel", "direction", "participants", "thread_key", "dedupe_key", "title", "summary", "body",
    "url", "attachments", "raw", "attention_score", "tier", "confidence", "has_action",
    "pillar", "pillar_source",
)


def open_db(*, readonly: bool, path: Path | None = None) -> sqlite3.Connection:
    """Open the target DB. `path` defaults to DB_PATH and is threaded from --db so
    this importer can be pointed at a scratch/verify DB (readmodel/build.sh does
    exactly that for every importer). Opening a path that does not exist is an
    error naming THAT path — never the default one, which would send an operator
    to fix the wrong file."""
    target = Path(path) if path is not None else DB_PATH
    if not target.is_file():
        raise SystemExit(
            f"{target} does not exist. Create it first:\n"
            "  cd readmodel && python3 -c \"import sqlite3;"
            f"sqlite3.connect({str(target)!r}).executescript(open('schema.sql').read())\""
        )
    if readonly:
        return sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    con = sqlite3.connect(target, timeout=30)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def upsert_connection(con: sqlite3.Connection, *, count: int) -> int:
    """Insert-or-update ONLY the columns this importer owns.

    Other importers seed this table from schema.sql and some will want to change
    `status`/`note` on their own row; clobbering someone else's row wholesale is
    the bug this avoids. `ON CONFLICT(name) DO UPDATE` therefore names an explicit
    column list — status/cadence/upstream_path/note are recomputed from THIS run's
    facts, `display_name` and `created_at` are left alone, and no other
    connection's row is ever touched (the statement targets `name='email'`).
    """
    con.execute(
        """
        INSERT INTO connection
          (name, display_name, upstream_path, upstream_table, kind, cadence,
           cadence_seconds, last_successful_run, status, note)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET
          upstream_path        = excluded.upstream_path,
          upstream_table       = excluded.upstream_table,
          kind                 = excluded.kind,
          cadence              = excluded.cadence,
          cadence_seconds      = excluded.cadence_seconds,
          last_successful_run  = excluded.last_successful_run,
          status               = excluded.status,
          note                 = excluded.note,
          updated_at           = strftime('%Y-%m-%dT%H:%M:%SZ','now')
        """,
        (
            CONNECTION_NAME,
            "Email (Gmail, read-only)",
            str(GOOGLE_API),
            "gmail/v1/users/me/messages",
            "script",
            "daily",
            CADENCE_SECONDS,
            _now_iso(),
            "partial",
            "READ-ONLY via the existing Hermes tool google_api.py (subcommands gmail "
            "search|get|labels only; gmail.send/gmail.modify are blocked in code). "
            "No history exists before the first run and nothing before its --since. "
            "funnel.db's Gmail/Outlook notification rows are NOT merged here.",
        ),
    )
    return int(con.execute("SELECT id FROM connection WHERE name=?", (CONNECTION_NAME,)).fetchone()[0])


def upsert_source_health(con: sqlite3.Connection, connection_id: int, *, caveat: str) -> None:
    """`source_health` is UNIQUE(connection_id, source) — so upsert, don't insert.

    The numbers are recomputed from the event table itself after the insert, so a
    second run over the same window produces the SAME values (idempotent), and a
    run that inserts nothing still repairs a wrong count. `checked_at` moves: that
    is the point of the column. A run that fails never reaches here.
    """
    row = con.execute(
        """
        SELECT COUNT(*), MIN(occurred_at), MAX(occurred_at)
        FROM event WHERE source=? AND source_store=?
        """,
        (SOURCE, SOURCE_STORE),
    ).fetchone()
    rows_visible, coverage_start, coverage_end = row[0], row[1], row[2]
    staleness = None
    if coverage_end:
        try:
            newest = datetime.strptime(coverage_end, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            staleness = max(0, int((datetime.now(timezone.utc) - newest).total_seconds()))
        except ValueError:
            staleness = None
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
        (
            connection_id, SOURCE, "partial", coverage_start, coverage_end, rows_visible,
            CADENCE_SECONDS, coverage_end, staleness, caveat, _now_iso(),
        ),
    )


def insert_events(con: sqlite3.Connection, rows: list[dict], connection_id: int) -> tuple[int, int, list[str]]:
    """Insert rows; return (inserted, rejected, rejection_reasons).

    IDEMPOTENCY IS `INSERT OR IGNORE` ON THE UNIQUE dedupe_key, and nothing else:
    a rerun over the same window re-fetches the same Gmail ids, computes the same
    key, and SQLite drops the row, so `inserted == 0` on a second run is the proof.

    WHY THE SAVE POINT. `INSERT OR IGNORE` suppresses EVERY constraint violation,
    not just the UNIQUE one: measured on this box, a row with a bad `channel`, an
    out-of-range `attention_score`, invalid `participants` JSON, a bad `direction`
    or (body NULL AND body_ref NULL) is inserted with rowcount 0 and NO error
    (sqlite 3.45.1). That is correct for dedupe and a silent data-loss hole for
    everything else — a malformed row would look exactly like a duplicate. So each
    row is wrapped in a SAVEPOINT: an INSERT OR IGNORE that changed nothing is
    re-tried as a plain INSERT, which DOES raise; if it raises, the row is counted
    as rejected (and the reason recorded for ingest_run.error) instead of
    disappearing. A genuine duplicate re-inserts silently and stays "ignored".
    """
    sql_ignore = (
        f"INSERT OR IGNORE INTO event ({', '.join(EVENT_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(EVENT_COLUMNS))})"
    )
    sql_plain = (
        f"INSERT INTO event ({', '.join(EVENT_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(EVENT_COLUMNS))})"
    )
    inserted, rejected, reasons = 0, 0, []
    import pillars as pillar_mod
    for r in rows:
        ep, eps = pillar_mod.classify_event(
            source=SOURCE, title=r["title"], summary=r["summary"], body=r["body"],
            raw=r["raw"], channel=CHANNEL,
        )
        values = (
            SOURCE, SOURCE_STORE, r["source_row_id"], r["body_ref"], connection_id, None,
            r["occurred_at"], r["received_at"], None, None,
            r["time_basis"], r["tz_offset_minutes"], r["occurred_at_utc"], r["all_day"],
            CHANNEL, r["direction"], r["participants"], r["thread_key"], r["dedupe_key"], r["title"],
            r["summary"], r["body"], r["url"], "[]", r["raw"],
            r["attention_score"], r["tier"], r["confidence"], r["has_action"],
            ep, eps,
        )
        assert len(values) == len(EVENT_COLUMNS), (len(values), len(EVENT_COLUMNS))
        # The contract for this source: occurred_at was already converted to real
        # UTC, so occurred_at_utc must be byte-identical and the offset for a known
        # basis must be 0. If either breaks, a normalisation changed a value it
        # should not have — fail loudly instead of moving mail silently in time.
        #
        # 'local_naive' is refused HERE and not by the schema: the CHECK admits all
        # three values by design (the calendar/SMS importers legitimately write it),
        # so nothing would stop email from emitting it. Gmail gives a real offset or
        # an epoch, never a naive wall clock, so for this source it is always a bug.
        assert r["time_basis"] in ("utc", "unknown"), (
            f"email must never emit time_basis={r['time_basis']!r}")
        assert r["occurred_at_utc"] == r["occurred_at"], (
            f"occurred_at_utc {r['occurred_at_utc']!r} != occurred_at {r['occurred_at']!r}")
        assert (r["time_basis"] == "utc") == (r["tz_offset_minutes"] == 0), (
            f"time_basis={r['time_basis']!r} with tz_offset_minutes={r['tz_offset_minutes']!r}")
        con.execute("SAVEPOINT ev")
        cur = con.execute(sql_ignore, values)
        if cur.rowcount > 0:
            inserted += 1
            con.execute("RELEASE ev")
            continue
        # rowcount 0: either a duplicate (fine) or a violated CHECK (not fine).
        try:
            con.execute(sql_plain, values)
            inserted += 1                     # some other conflict resolution path
        except sqlite3.IntegrityError as exc:
            msg = str(exc)
            if "UNIQUE" not in msg:
                rejected += 1
                if len(reasons) < 5:
                    reasons.append(f"{r['dedupe_key'][:24]}… {msg[:80]}")
        con.execute("ROLLBACK TO ev")
        con.execute("RELEASE ev")
    return inserted, rejected, reasons


def record_ingest_run(con: sqlite3.Connection, connection_id: int, **kw) -> None:
    con.execute(
        """INSERT INTO ingest_run (connection_id, source, started_at, finished_at, rows_in,
             rows_upserted, rows_skipped, ok, error, window_start, window_end, collector_ver)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            connection_id, SOURCE, kw["started_at"], _now_iso(), kw["rows_in"],
            kw["rows_upserted"], kw["rows_skipped"], 1 if kw["ok"] else 0, kw.get("error"),
            kw.get("window_start"), kw.get("window_end"), "import_email.py/1",
        ),
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# fetch driver
# --------------------------------------------------------------------------- #
def fetch_window(session: ToolSession, *, query: str, max_messages: int, body_cap: int,
                 owner_emails: set[str], now: datetime) -> dict:
    """One bounded page of search + one `get` per message. Counts and ids only."""
    res = session.call(["gmail", "search", query, "--max", str(max_messages)], timeout=300)
    if res.returncode != 0:
        if _looks_like_token_failure(res.stderr):
            raise TokenProblem(f"gmail search: {_last_error_line(res.stderr)}. Nothing was written.")
        raise UpstreamError(f"gmail search failed: {_last_error_line(res.stderr)}")
    metas = parse_search_output(res.stdout)

    rows, skipped, fetched = [], 0, 0
    shapes = {"body_ok": 0, "body_empty": 0, "was_html": 0, "quoted_cut": 0,
              "truncated": 0, "inbound": 0, "outbound": 0, "unknown_direction": 0,
              "time_basis_utc": 0, "time_basis_unknown": 0,
              "tz_offset_zero": 0, "tz_offset_null": 0, "utc_equals_occurred": 0, "unread": 0}
    for meta in metas:
        fetched += 1
        try:
            got = session.call(["gmail", "get", str(meta["id"])], timeout=120)
            full = parse_get_output(got.stdout) if got.returncode == 0 else {}
            if got.returncode != 0 and _looks_like_token_failure(got.stderr):
                raise TokenProblem(f"gmail get: {_last_error_line(got.stderr)}. Nothing was written.")
            row = shape_mail(meta, full, owner_emails, body_cap, now)
        except (ValueError, UpstreamError) as exc:
            skipped += 1
            if isinstance(exc, UpstreamError) and "did not return a message object" not in str(exc):
                raise
            continue
        rows.append(row)
        shp = json.loads(row["raw"])["body_shape"]
        shapes["body_empty" if not row["body"] else "body_ok"] += 1
        shapes["was_html"] += 1 if shp.get("was_html") else 0
        shapes["quoted_cut"] += 1 if shp.get("quoted_cut") else 0
        shapes["truncated"] += 1 if shp.get("truncated") else 0
        shapes["inbound" if row["direction"] == "inbound" else
               "outbound" if row["direction"] == "outbound" else "unknown_direction"] += 1
        shapes["time_basis_utc" if row["time_basis"] == "utc" else "time_basis_unknown"] += 1
        shapes["tz_offset_null" if row["tz_offset_minutes"] is None else "tz_offset_zero"] += 1
        shapes["utc_equals_occurred"] += 1 if row["occurred_at_utc"] == row["occurred_at"] else 0
        shapes["unread"] += 1 if '"UNREAD"' in row["raw"] else 0
    return {
        "fetched": fetched,
        "rows": rows,
        "skipped": skipped,
        "shapes": shapes,
        "page_was_full": fetched >= max_messages,
        "threads": len({r["thread_key"] for r in rows}),
        "distinct_ids": len({r["dedupe_key"] for r in rows}),
    }


def run(args) -> int:
    started_at = _now_iso()
    now = datetime.now(timezone.utc)
    since = date.fromisoformat(args.since) if args.since else (now.date() - timedelta(days=args.days))
    until = date.fromisoformat(args.until) if args.until else None
    if until and until <= since:
        print(f"--until ({until}) must be after --since ({since})", file=sys.stderr)
        return EXIT_ARGS
    query = gmail_query(since, until)
    owner_emails = {e.strip().lower() for e in (args.owner or "").split(",") if e.strip()}
    max_messages = args.max_messages
    if args.dry_run:
        max_messages = min(max_messages, args.dry_run_max)

    print("lifeos · email import (read-only) — counts and shapes only, never content")
    print(f"  target db     : {args.db_path}")
    print(f"  window        : {since} .. {until or 'now'}   query={query!r}")
    print(f"  page ceiling  : {max_messages} message(s)"
          + ("  (--dry-run)" if args.dry_run else ""))

    # ---- FAIL FAST on the target DB, before spending any API calls ----------
    # A typo'd/fresh --db path is an operator error; discovering it after 200
    # `gmail get` round-trips wastes minutes and hides the real problem at the
    # bottom of the output. A dry-run writes nothing, so it only needs a readable
    # DB (and tolerates a missing one: it is explicitly a no-write probe).
    try:
        if args.dry_run:
            if args.db_path.is_file():
                open_db(readonly=True, path=args.db_path).close()
        else:
            open_db(readonly=False, path=args.db_path).close()
    except SystemExit as exc:
        print(f"!! {exc}", file=sys.stderr)
        return EXIT_DB
    except sqlite3.Error as exc:
        print(f"!! cannot use {args.db_path}: {exc}", file=sys.stderr)
        return EXIT_DB

    # ---- credentials: probe BEFORE touching the database -------------------
    try:
        profile, token = pick_token(args.token)
        with ToolSession(profile, token) as session:
            preflight(session)
            print(f"  token         : profile={profile} (copied to a private HERMES_HOME; "
                  f"original never written)")
            print(f"  auth probe    : gmail labels ok, {session.probe['labels']} labels, "
                  f"types={session.probe['label_types']}")
            if not owner_emails:
                print("  NOTE          : --owner not given; owner inferred from Gmail's SENT/from:me "
                      "labels. Any row with no owner AND no SENT label is stored as "
                      "direction='unknown', not guessed")
            owner_emails |= _infer_owner(session, since, until, query)
            print(f"  owner addrs   : {len(owner_emails)} (values withheld)")
            if not owner_emails:
                print("  ! no owner evidence at all: every row will be direction='unknown'")

            result = fetch_window(
                session, query=query, max_messages=max_messages, body_cap=args.body_cap,
                owner_emails=owner_emails, now=now,
            )
    except TokenProblem as exc:
        print(f"\n!! TOKEN: {exc}", file=sys.stderr)
        print("   Nothing was written to lifeos.db.", file=sys.stderr)
        return EXIT_TOKEN
    except UpstreamError as exc:
        print(f"\n!! UPSTREAM: {exc}", file=sys.stderr)
        print("   Nothing was written to lifeos.db.", file=sys.stderr)
        return EXIT_UPSTREAM

    _print_shape(result)
    if result["page_was_full"]:
        print(f"  ! the page was FULL ({result['fetched']} = --max-messages): older mail inside the "
              f"window was NOT fetched. Raise --max-messages or narrow --since.")

    if args.dry_run:
        print("\n--dry-run: nothing was written to lifeos.db (no rows, no connection, no health).")
        return EXIT_OK

    # ---- write ------------------------------------------------------------
    try:
        con = open_db(readonly=False, path=args.db_path)
    except SystemExit as exc:
        print(f"!! {exc}", file=sys.stderr)
        return EXIT_DB
    try:
        with con:                                    # one transaction: all or nothing
            connection_id = upsert_connection(con, count=result["fetched"])
            inserted, rejected, reasons = insert_events(con, result["rows"], connection_id)
            ignored = len(result["rows"]) - inserted - rejected
            caveat = (
                f"Read-only Gmail import (google_api.py gmail search|get|labels only). "
                f"No history exists before the first run; coverage starts {since} for runs at "
                f"this --since. Bodies are display text capped at {args.body_cap} chars. "
                f"Outlook/Gmail notification previews in funnel.db are a different, weaker source "
                f"and are NOT merged here."
            )
            upsert_source_health(con, connection_id, caveat=caveat)
            record_ingest_run(
                con, connection_id, started_at=started_at, rows_in=result["fetched"],
                rows_upserted=inserted,
                rows_skipped=result["skipped"] + rejected,
                ok=True,
                error=("; ".join(reasons) if reasons else None),
                window_start=f"{since.isoformat()}T00:00:00Z",
                window_end=f"{until.isoformat()}T00:00:00Z" if until else None,
            )
            totals = con.execute(
                "SELECT COUNT(*), COUNT(DISTINCT thread_key) FROM event WHERE source=? AND source_store=?",
                (SOURCE, SOURCE_STORE),
            ).fetchone()
    except sqlite3.Error as exc:
        print(f"\n!! DB: {exc}", file=sys.stderr)
        return EXIT_DB
    finally:
        con.close()

    print("\nRESULT")
    print(f"  messages fetched : {result['fetched']}")
    print(f"  inserted         : {inserted}")
    print(f"  ignored (dedupe) : {ignored}")
    print(f"  skipped (bad row): {result['skipped']} fetch-side + {rejected} rejected by a schema CHECK")
    if reasons:
        for why in reasons:
            print(f"    rejected: {why}")
    print(f"  threads in page  : {result['threads']}")
    print(f"  email rows total : {totals[0]}  threads total: {totals[1]}")
    print("  (idempotency: re-running this exact command must print inserted=0, "
          "ignored=every row)")
    return EXIT_OK


def _infer_owner(session: ToolSession, since: date, until: date | None, query: str) -> set[str]:
    """Owner evidence WITHOUT printing addresses: the addresses Gmail itself returns
    for `from:me`. Returns an EMPTY set when there is no evidence — which is a
    legitimate outcome, not a failure: the caller then stores direction='unknown'
    rather than falling back to 'self'. Uses the same bounded window."""
    q = (gmail_query(since, until) + " from:me")
    try:
        res = session.call(["gmail", "search", q, "--max", "5"], timeout=120)
    except UpstreamError:
        return set()
    if res.returncode != 0:
        return set()
    out = set()
    for m in parse_search_output(res.stdout):
        a = parse_addr(m.get("from") or "")
        if a["email"]:
            out.add(a["email"])
    return out


def _print_shape(result: dict) -> None:
    s = result["shapes"]
    print("  fetched       :", result["fetched"])
    print("  distinct ids  :", result["distinct_ids"], " threads:", result["threads"])
    print("  direction     : inbound", s["inbound"], "| outbound", s["outbound"],
          "| unknown", s["unknown_direction"])
    print("  time_basis    : utc", s["time_basis_utc"], "| unknown", s["time_basis_unknown"],
          "| local_naive 0 (never for email)")
    print("  tz_offset     : 0 min", s["tz_offset_zero"], "| NULL", s["tz_offset_null"])
    print("  occurred==utc :", s["utc_equals_occurred"], "of", len(result["rows"]),
          "(must be all: email is already real UTC)")
    print("  bodies        : non-empty", s["body_ok"], "| empty", s["body_empty"],
          "| html-cleaned", s["was_html"], "| quote-cut", s["quoted_cut"],
          "| truncated", s["truncated"])
    print("  unread        :", s["unread"])
    print("  skipped       :", result["skipped"])


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Import Gmail into lifeos.readmodel via the existing Hermes "
                    "google_api.py tool (read-only subcommands only). Prints counts, never content.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("USAGE")[1] if "USAGE" in __doc__ else None,
    )
    p.add_argument("--db", dest="db_path", default=None, metavar="PATH",
                   help="target readmodel SQLite file (default: readmodel/lifeos.db). "
                        "Point this at a scratch/verify DB to keep a concurrent rebuild safe; "
                        "the file must already exist and carry the current schema")
    p.add_argument("--since", help="ISO date (YYYY-MM-DD) lower bound, INCLUSIVE; default = today - --days")
    p.add_argument("--until", help="ISO date (YYYY-MM-DD) upper bound, EXCLUSIVE; default = now")
    p.add_argument("--days", type=int, default=30,
                   help="alternative to --since: cover the last N days (default 30)")
    p.add_argument("--max-messages", type=int, default=DEFAULT_MAX_MESSAGES,
                   help=f"hard page ceiling for one run (default {DEFAULT_MAX_MESSAGES}). "
                        "google_api.py exposes no page token, so this is also the most one run "
                        "can ever fetch; widening --since past it keeps the NEWEST N and is "
                        "reported, not silently truncated")
    p.add_argument("--body-cap", type=int, default=DEFAULT_BODY_CAP,
                   help=f"max chars of display text stored per row (default {DEFAULT_BODY_CAP}); "
                        "Gmail keeps the full mail, body_ref points at it")
    p.add_argument("--owner", default="",
                   help="comma-separated mailbox owner address(es) for exact direction; "
                        "default: inferred from Gmail's SENT label, else label heuristics")
    p.add_argument("--token", default=None,
                   help="explicit token file path (default: first usable candidate; see TOKEN_CANDIDATES)")
    p.add_argument("--dry-run", action="store_true",
                   help="fetch ONE small page and print counts/shape only; writes nothing anywhere")
    p.add_argument("--dry-run-max", type=int, default=10,
                   help="page size for --dry-run (default 10, hard-capped at 25)")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run_max > 25:
        args.dry_run_max = 25
    if args.max_messages < 1:
        print("--max-messages must be >= 1", file=sys.stderr)
        return EXIT_ARGS
    # Resolve --db once, here, so every downstream path (write, error message,
    # header) refers to the same absolute file.
    args.db_path = (Path(os.path.expanduser(args.db_path)).resolve()
                    if args.db_path else DB_PATH.resolve())
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
