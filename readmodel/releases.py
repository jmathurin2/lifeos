#!/usr/bin/env python3
"""Fetch the public release notes of the upstream Hermes repository into a local cache (W-60).

WHY THIS FILE EXISTS
====================
The owner's question (2026-11-16): "there's these new features in the new Hermes update, can that be
something good to apply to our existing flow?" Today a release reaches him only if he reads its notes.
`capabilities.py` turns the notes into items on the weekly list; THIS file only fetches them, once a day:

    https://api.github.com/repos/<owner>/<repo>/releases   (public, unauthenticated)
          -> readmodel/releases.json     the STABLE releases newer than the installed tag, with their notes
          -> readmodel/releases.status   one JSON line: ok / reason / checked time / what it found

The repository is not configured: it is read from the installed tree's own git remote
(`git -C ~/.hermes/hermes-agent remote get-url origin`), and the installed version from `git describe`.

THE RULES IT KEEPS
==================
  * THE REQUEST CARRIES THE REPOSITORY'S NAME AND NOTHING FROM THIS BOX. The URL is
    `https://api.github.com/repos/<owner>/<repo>/releases?per_page=N&page=P`; the only headers are
    `User-Agent: lifeos-release-check` and `Accept`. No user name, no email, no hostname, no token, no
    cookie. No credential is read: this file never opens an `.env`, and the unit does not load one.
  * STABLE RELEASES ONLY. A release counts when it is neither a draft nor a prerelease AND its tag is
    exactly `vMAJOR.MINOR.PATCH` -- anything carrying rc, beta, alpha, canary or any other suffix is out,
    whatever its flags say.
  * A REBUILD NEVER TOUCHES THE NETWORK (W-32's rule). Only this file does, and only from its own timer.
    `capabilities.py` reads the cache.
  * AN OUTAGE LEAVES THE CACHE AS IT WAS. A network error, an HTTP error (rate limit included), an answer
    that is not the release list, or an empty list writes NOTHING to the cache, writes a status that says
    so (with the age of the cache it kept) and exits 3.
  * NOTHING PRINTED IS NOTE TEXT: counts and tags only.

Nothing under ~/.hermes is written; an --cache/--status inside it is refused.

Exit codes: 0 ok (including "installed is the latest") - 2 bad arguments or a path inside ~/.hermes - 3 the
fetch failed (cache untouched) - 4 the installed version or repository could not be determined - 5 a
filesystem problem.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
DEFAULT_TREE = Path("~/.hermes/hermes-agent").expanduser()
DEFAULT_CACHE = HERE / "releases.json"
DEFAULT_STATUS = HERE / "releases.status"

RECORD_VERSION = 1
API_HOST = "api.github.com"
USER_AGENT = "lifeos-release-check"           # generic on purpose: nothing about this box or its owner
ACCEPT = "application/vnd.github+json"
PER_PAGE = 30
MAX_PAGES = 4                                  # a page holds ~a month of releases (canaries are daily)
MAX_RESPONSE_BYTES = 8_000_000
MAX_BODY = 120_000                             # one release's notes; the biggest seen was 80 KB
REQUEST_TIMEOUT = 20

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
# exactly a bare version: any suffix (rc, beta, alpha, canary, a build) is a pre-release or a build. Four parts are
# allowed because the upstream's CALENDAR tags have a re-spin number (`v2026.7.7.2`).
STABLE_TAG = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$")
PRE_WORDS = re.compile(r"(rc|alpha|beta|canary|nightly|dev|pre|snapshot)", re.I)
INSTALLED_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?(?P<rest>.*)$")
CALVER_FIRST = 2000                            # `v2026.9.24`: a first number this large is a year, not a major version

EXIT_OK, EXIT_ARGS, EXIT_NET, EXIT_TREE, EXIT_FS = 0, 2, 3, 4, 5



class ReleaseError(Exception):
    """A pass that did not happen. `.reason` is a category sentence, never text from the notes."""

    def __init__(self, reason: str, code: int = EXIT_NET):
        super().__init__(reason)
        self.reason = reason
        self.code = code


# --------------------------------------------------------------------------- #
# versions: what is stable, what is installed, what is newer
# --------------------------------------------------------------------------- #
def tag_version(tag) -> tuple[int, int, int, int] | None:
    """(a, b, c, d) of a STABLE tag, None for anything else (rc, beta, alpha, canary, junk)."""
    m = STABLE_TAG.match(tag) if isinstance(tag, str) else None
    return tuple(int(m.group(i) or 0) for i in (1, 2, 3, 4)) if m else None


def scheme(version) -> str:
    """The upstream has used TWO tag schemes: calendar tags (`v2026.9.24`, until Sept 2026) and then plain versions
    (`v0.21.0` ... `v0.23.2`). 2026 > 0, so comparing the numbers across the two would call every calendar release
    newer than the installed plain one (measured 2026-11-16: 12 of 13 'newer' releases were that)."""
    return "calver" if version[0] >= CALVER_FIRST else "semver"


def tag_text(version) -> str:
    return "v" + ".".join(str(n) for n in (version[:4] if version[3] else version[:3]))


def parse_ts(text):
    """A timezone-aware datetime from an ISO stamp (`...Z` or `+hh:mm`), None when it is not one."""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")) if isinstance(text, str) else None
    except ValueError:
        return None
    return dt if dt is not None and dt.tzinfo is not None else None


def is_stable(rel) -> bool:
    """A release object of the API is stable when it is no draft, no prerelease, and its tag is a bare version."""
    if not isinstance(rel, dict):
        return False
    if rel.get("draft") is not False or rel.get("prerelease") is not False:
        return False
    tag = rel.get("tag_name", rel.get("tag"))
    return tag_version(tag) is not None


class Installed(NamedTuple):
    version: tuple          # (a, b, c, d) of the installed tag
    pre: bool               # the installed tag is itself a pre-release OF that version
    at: str | None = None   # when that tag's commit was made (ISO), if known: it orders the two tag schemes


def installed_version(describe, at=None) -> Installed | None:
    """The installed version from `git describe` text, None when it has no version.

    `v0.23.1-1-g61fa2277a6d` (one commit after the tag) is 0.23.1. `v0.24.0-rc1` is a pre-release OF 0.24.0, so
    0.24.0 itself is newer than it; `v0.23.1+canary.2026...` is a build after 0.23.1, so it is not. `at` is the
    tagged commit's date, used only to order releases of the OTHER tag scheme.
    """
    m = INSTALLED_RE.match(describe.strip()) if isinstance(describe, str) else None
    if not m:
        return None
    rest = m.group("rest")
    pre = bool(re.match(r"^[-.]?" + PRE_WORDS.pattern, rest, re.I)) and not rest.startswith("+")
    return Installed(tuple(int(m.group(i) or 0) for i in (1, 2, 3, 4)), pre, at if parse_ts(at) else None)


def installed_tag(describe) -> str | None:
    """The tag part of `git describe` text (`v0.23.1-1-g61fa2277a6d` -> `v0.23.1`)."""
    if not isinstance(describe, str) or installed_version(describe) is None:
        return None
    return re.sub(r"-\d+-g[0-9a-f]+$", "", describe.strip())


def is_newer(tag, installed, published=None) -> bool:
    """Is the stable release `tag` (published at `published`) newer than the installed version?

    Same tag scheme: the version numbers decide (a backport of an older line is not newer). Different schemes: the
    dates decide when both are known, else the known order (calendar tags came first).
    """
    v = tag_version(tag)
    if v is None or installed is None:
        return False
    if scheme(v) == scheme(installed.version):
        return v > installed.version or (v == installed.version and installed.pre)
    got, base = parse_ts(published), parse_ts(installed.at)
    if got is not None and base is not None:
        return got > base
    return scheme(v) == "semver"


def sort_key(tag):
    v = tag_version(tag)
    return (scheme(v) == "semver", v)


def newer_stable(releases, installed) -> list[dict]:
    """The stable entries of `releases` (cache entries `{tag, published_at, ...}`) newer than `installed`, newest first.

    The stability test is applied again here, whatever the file says: a cache that somehow holds a candidate
    still yields none.
    """
    out = [r for r in releases if isinstance(r, dict) and tag_version(r.get("tag")) is not None
           and is_newer(r.get("tag"), installed, r.get("published_at"))]
    out.sort(key=lambda r: sort_key(r["tag"]), reverse=True)
    return out


def release_url(owner: str, repo: str, tag: str) -> str:
    return f"https://github.com/{owner}/{repo}/releases/tag/{tag}"


# --------------------------------------------------------------------------- #
# the installed tree: repository and version (read-only)
# --------------------------------------------------------------------------- #
def parse_remote(url) -> tuple[str, str] | None:
    """(owner, repo) of a github.com remote URL; None for any other host or shape. Credentials in the URL are ignored."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    m = re.match(r"^git@github\.com:(?P<o>[^/]+)/(?P<r>[^/]+?)(?:\.git)?/?$", url)
    if m:
        owner, repo = m.group("o"), m.group("r")
    else:
        p = urlparse(url)
        if p.scheme not in ("https", "http", "ssh", "git") or (p.hostname or "").lower() != "github.com":
            return None
        parts = [s for s in p.path.split("/") if s]
        if len(parts) != 2:
            return None
        owner, repo = parts[0], re.sub(r"\.git$", "", parts[1])
    return (owner, repo) if NAME_RE.match(owner) and NAME_RE.match(repo) else None


def _git(tree: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(tree), *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def installed_repo(tree: Path) -> tuple[str, str]:
    got = parse_remote(_git(tree, "remote", "get-url", "origin"))
    if got is None:
        raise ReleaseError("the installed tree's git remote is not a github.com repository", EXIT_TREE)
    return got


def installed_describe(tree: Path) -> str:
    return _git(tree, "describe", "--tags", "--always")


def installed_commit_date(tree: Path, tag) -> str | None:
    """When the installed tag's commit was made (ISO), '' -> None if the tree does not have that tag. Read-only."""
    if not isinstance(tag, str) or not re.match(r"^[A-Za-z0-9._+-]{1,100}$", tag):
        return None
    out = _git(tree, "log", "-1", "--format=%cI", f"refs/tags/{tag}")
    return out if parse_ts(out) else None


# --------------------------------------------------------------------------- #
# the request: the repository's name and nothing else
# --------------------------------------------------------------------------- #
def request_for(owner: str, repo: str, page: int) -> urllib.request.Request:
    if not (NAME_RE.match(owner) and NAME_RE.match(repo)):
        raise ReleaseError("the repository name is not a plain owner/name", EXIT_ARGS)
    url = f"https://{API_HOST}/repos/{owner}/{repo}/releases?per_page={PER_PAGE}&page={page}"
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": ACCEPT})


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """A renamed repository redirects to api.github.com/repositories/<id>/...; follow that and nothing off it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlparse(newurl)
        if p.scheme != "https" or (p.hostname or "").lower() != API_HOST:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHostRedirect)


def http_get(req: urllib.request.Request, opener=None) -> bytes:
    """The body of one page. Raises ReleaseError('<category>'), never a body."""
    try:
        with (opener or _OPENER).open(req, timeout=REQUEST_TIMEOUT) as r:
            if r.status != 200:
                raise ReleaseError(f"GitHub answered HTTP {r.status}")
            return r.read(MAX_RESPONSE_BYTES + 1)[:MAX_RESPONSE_BYTES]
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        hint = " (rate limit?)" if code in (403, 429) else ""
        raise ReleaseError(f"GitHub answered HTTP {code}{hint}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ReleaseError(f"GitHub could not be reached ({type(exc).__name__})") from None


def fetch_releases(owner: str, repo: str, installed, get=http_get) -> tuple[list[dict], int]:
    """(the stable releases of the pages read, how many releases were seen). Raises ReleaseError.

    Pages are read until one holds a stable release that is not newer than the installed one (everything
    after it is older), or the list ends, or MAX_PAGES. An answer that is not a list, or no release at all,
    is a failure: the repository has releases, so an empty answer is not "nothing new".
    """
    stable: list[dict] = []
    seen = 0
    for page in range(1, MAX_PAGES + 1):
        raw = get(request_for(owner, repo, page))
        try:
            data = json.loads(raw)
        except ValueError:
            raise ReleaseError("GitHub's answer was not JSON") from None
        if not isinstance(data, list):
            raise ReleaseError("GitHub's answer was not a release list")
        if not data:
            break
        seen += len(data)
        reached_installed = False
        for rel in data:
            if is_stable(rel):
                stable.append(rel)
                if not is_newer(rel.get("tag_name"), installed, rel.get("published_at")):
                    reached_installed = True
        if reached_installed or len(data) < PER_PAGE:
            break
    if seen == 0:
        raise ReleaseError("GitHub listed no releases at all")
    return stable, seen


# --------------------------------------------------------------------------- #
# the cache and the status
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_cache(owner: str, repo: str, installed, stable: list[dict], seen: int, now: datetime) -> dict:
    """The cache record: the stable releases newer than the installed one, newest first, with their notes."""
    entries = []
    for rel in stable:
        tag = rel["tag_name"]
        if not is_newer(tag, installed, rel.get("published_at")):
            continue
        body = rel.get("body") if isinstance(rel.get("body"), str) else ""
        entries.append({"tag": tag, "url": release_url(owner, repo, tag),
                        "published_at": rel.get("published_at") if isinstance(rel.get("published_at"), str) else "",
                        "body": body[:MAX_BODY]})
    entries = newer_stable(entries, installed)
    latest = max((r["tag_name"] for r in stable), key=sort_key, default=None)
    return {"v": RECORD_VERSION, "repo": f"{owner}/{repo}", "fetched_at_utc": stamp(now),
            "installed": tag_text(installed.version), "installed_at": installed.at,
            "latest_stable": tag_text(tag_version(latest)) if latest else "",
            "seen": seen, "stable_seen": len(stable), "releases": entries}


def status_line(cache: dict) -> str:
    """The sentence the owner could be shown; counts and tags only."""
    at, inst = cache["fetched_at_utc"], cache["installed"]
    n = len(cache["releases"])
    if n:
        return f"{n} newer stable release{'s' if n != 1 else ''} than {inst} (latest {cache['latest_stable']}), checked {at}"
    if not cache["latest_stable"]:
        return f"no stable release was listed, checked {at}"
    return f"installed is the latest ({inst}, checked {at})"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_cache(path: Path, cache: dict) -> None:
    _atomic_write(path, json.dumps(cache, ensure_ascii=False, indent=1) + "\n")


def write_status(path: Path, doc: dict) -> None:
    _atomic_write(path, json.dumps(doc, ensure_ascii=False) + "\n")


def load_cache(path: Path):
    """The cache record, None when the file is absent. Raises ReleaseError(…, EXIT_TREE) when it is not a cache."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        raise ReleaseError("the release cache cannot be read", EXIT_TREE) from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ReleaseError("the release cache is not JSON", EXIT_TREE) from None
    ok = (isinstance(data, dict) and data.get("v") == RECORD_VERSION and isinstance(data.get("releases"), list)
          and isinstance(data.get("repo"), str) and isinstance(data.get("fetched_at_utc"), str)
          and isinstance(data.get("installed"), str) and isinstance(data.get("latest_stable"), str)
          and all(isinstance(r, dict) and isinstance(r.get("tag"), str) and isinstance(r.get("url"), str)
                  and isinstance(r.get("body"), str) for r in data["releases"]))
    if not ok:
        raise ReleaseError("the release cache is not in the shape this code writes", EXIT_TREE)
    return data


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def digest(releases: list[dict]) -> str:
    """A digest of (tag, notes) of the given cache entries, for `capabilities.py --check`."""
    return sha256_text(json.dumps([(r["tag"], sha256_text(r["body"])) for r in releases], sort_keys=True))


# --------------------------------------------------------------------------- #
# one run
# --------------------------------------------------------------------------- #
def run(tree: Path, cache_path: Path, status_path: Path, *, repo=None, installed_override=None,
        get=http_get, now=utc_now, describe=installed_describe, remote=installed_repo,
        commit_date=installed_commit_date) -> tuple[int, str]:
    """(exit code, one printable line). The cache is written only after a complete, valid fetch."""
    at = now()
    prior = None
    try:
        prior = load_cache(cache_path)
    except ReleaseError:
        prior = None                                  # a broken cache is replaced by the next good fetch
    kept = f"; the cache from {prior['fetched_at_utc']} is kept" if prior else "; there is no cache yet"
    installed = None
    try:
        owner, name = repo if repo else remote(tree)
        text = installed_override or describe(tree)
        installed = installed_version(text)
        if installed is None:
            raise ReleaseError("the installed version could not be read from `git describe`", EXIT_TREE)
        installed = installed._replace(at=commit_date(tree, installed_tag(text)))
        stable, seen = fetch_releases(owner, name, installed, get)
        cache = make_cache(owner, name, installed, stable, seen, at)
    except ReleaseError as exc:
        doc = {"v": 1, "ok": False, "reason": exc.reason, "checked_at_utc": stamp(at),
               "installed": tag_text(installed.version) if installed else None,
               "cache_fetched_at_utc": prior["fetched_at_utc"] if prior else None,
               "line": f"could not check: {exc.reason}{kept}"}
        try:
            write_status(status_path, doc)
        except OSError:
            pass
        return exc.code, f"releases: {doc['line']}"
    try:
        write_cache(cache_path, cache)
        write_status(status_path, {"v": 1, "ok": True, "reason": None, "checked_at_utc": stamp(at),
                                   "installed": cache["installed"], "latest_stable": cache["latest_stable"],
                                   "newer": len(cache["releases"]), "seen": seen, "stable_seen": len(stable),
                                   "line": status_line(cache)})
    except OSError as exc:
        return EXIT_FS, f"releases: cannot write the cache or status ({type(exc).__name__})"
    return EXIT_OK, (f"releases: {status_line(cache)} - seen {seen}, stable {len(stable)}, "
                     f"newer {len(cache['releases'])}")


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--tree", default=os.environ.get("LIFEOS_HERMES_TREE", str(DEFAULT_TREE)), metavar="PATH",
                   help="the installed Hermes tree: its git remote names the repository, `git describe` the version")
    p.add_argument("--cache", default=os.environ.get("LIFEOS_RELEASES", str(DEFAULT_CACHE)), metavar="PATH")
    p.add_argument("--status", default=os.environ.get("LIFEOS_RELEASES_STATUS", str(DEFAULT_STATUS)), metavar="PATH")
    p.add_argument("--repo", metavar="OWNER/NAME", help="override the repository (testing); default: the tree's remote")
    p.add_argument("--installed", metavar="TAG", help="override the installed version (testing, e.g. to see the "
                   "'installed is the latest' line); default: `git describe` of the tree")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    tree = Path(os.path.expanduser(args.tree))
    cache, status = Path(os.path.expanduser(args.cache)), Path(os.path.expanduser(args.status))
    home = Path("~/.hermes").expanduser()
    if any(_inside(p, home) or _inside(p, tree) for p in (cache, status)):
        print("releases: refusing to write inside the Hermes tree or home", file=sys.stderr)
        return EXIT_ARGS
    repo = None
    if args.repo:
        m = re.match(r"^([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})$", args.repo)
        if not m:
            print("releases: --repo must be OWNER/NAME", file=sys.stderr)
            return EXIT_ARGS
        repo = (m.group(1), m.group(2))
    code, line = run(tree, cache, status, repo=repo, installed_override=args.installed)
    print(line, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
