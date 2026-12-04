"""Tests for releases.py -- the daily fetch of the upstream Hermes release notes (W-60).

NO NETWORK IN ANY TEST. `setUpModule` makes every socket connect raise, so a test that reached GitHub would fail
loudly instead of passing quietly. The pages are served by a stub `get` (or a stub opener) from a RECORDED response:
`fixtures/hermes_releases_recorded.json` is the real answer of the public releases endpoint on 2026-11-16, four
releases, only the fields the fetcher reads. The git functions run against a throwaway repository, never ~/.hermes.

    python3 readmodel/test_releases.py

Each guard is shown able to fail (AGENTS.md rule 10; the plants are run by hand, see the backlog record):
a release candidate counted as stable, an outage that empties the cache, a request that carries something from this
box, a "latest" claimed while a newer stable release exists.
"""
from __future__ import annotations

import copy
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import releases as rel  # noqa: E402

FIXTURE = HERE / "fixtures" / "hermes_releases_recorded.json"
NOW = datetime(2026, 11, 16, 22, 0, 0, tzinfo=timezone.utc)
STAMP = "2026-11-16T22:00:00Z"
_REAL_CONNECT = socket.socket.connect
_REAL_GETADDRINFO = socket.getaddrinfo


ATTEMPTS: list = []


def _no_network(self, *a, **kw):
    """Refuse and RECORD. The refusal is an OSError (what a dead network looks like to the code), and `Base.tearDown`
    asserts how many were attempted: 0 everywhere except the one test that means to hit the real opener."""
    ATTEMPTS.append(a)
    raise ConnectionRefusedError("blocked: a test must not use the network")


def _no_resolution(host, *a, **kw):
    """Name resolution is a network access too (a DNS query leaves the box): refuse and record it the same way."""
    ATTEMPTS.append(("resolve", host))
    raise socket.gaierror(socket.EAI_NONAME, "blocked: a test must not resolve names")


def setUpModule():
    socket.socket.connect = _no_network
    socket.getaddrinfo = _no_resolution


def tearDownModule():
    socket.socket.connect = _REAL_CONNECT
    socket.getaddrinfo = _REAL_GETADDRINFO


def recorded() -> list:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def entry(tag, *, prerelease=False, draft=False, body="notes", published="2026-11-16T00:00:00Z"):
    return {"tag_name": tag, "name": tag, "draft": draft, "prerelease": prerelease, "published_at": published,
            "html_url": f"https://example.invalid/{tag}", "body": body}


def pages_get(pages):
    """A `get` that serves the given pages (lists) in order and records the requests it was asked for."""
    seen = []

    def get(req):
        seen.append(req)
        n = len(seen)
        return json.dumps(pages[n - 1] if n <= len(pages) else []).encode()
    get.requests = seen
    return get


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, status=200, body=b"[]", raises=None):
        self.requests, self.status, self.body, self.raises = [], status, body, raises

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.raises:
            raise self.raises
        return FakeResponse(self.status, self.body)


class Base(unittest.TestCase):
    expected_attempts = 0

    def setUp(self):
        ATTEMPTS.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cache, self.status = self.root / "releases.json", self.root / "releases.status"

    def tearDown(self):
        self._tmp.cleanup()
        self.assertEqual(len(ATTEMPTS), self.expected_attempts, "a test reached for the network")

    def go(self, get, installed="v0.23.1", **kw):
        return rel.run(self.root / "no-tree", self.cache, self.status, repo=("NousResearch", "hermes-agent"),
                       installed_override=installed, get=get, now=lambda: NOW, **kw)

    def read_status(self):
        return json.loads(self.status.read_text())


class Versions(unittest.TestCase):
    def test_only_a_bare_version_is_stable(self):
        good = ["v0.23.2", "0.23.2", "v1.0.0", "v10.20.30", "v2026.9.24", "v2026.7.7.2"]
        bad = ["v0.24.0-rc1", "v0.24.0-rc.1", "v0.24.0rc1", "v0.24.0-beta.2", "v0.24.0-alpha", "v0.23.1+canary.20261116T070005Z",
               "v0.24", "v0.24.0.1.1", "v2026.7.7-rc2", "latest", "", None, 7]
        for t in good:
            self.assertIsNotNone(rel.tag_version(t), t)
        for t in bad:
            self.assertIsNone(rel.tag_version(t), t)
        self.assertEqual(rel.tag_version("v0.23.2"), (0, 23, 2, 0))
        self.assertEqual(rel.tag_version("v2026.7.7.2"), (2026, 7, 7, 2))
        self.assertEqual(rel.tag_text((0, 23, 2, 0)), "v0.23.2")
        self.assertEqual(rel.tag_text((2026, 7, 7, 2)), "v2026.7.7.2")

    def test_a_release_object_needs_the_flags_and_the_tag_to_agree(self):
        rows = recorded()
        by = {r["tag_name"]: r for r in rows}
        self.assertTrue(rel.is_stable(by["v0.23.2"]))
        self.assertTrue(rel.is_stable(by["v0.23.1"]))
        self.assertFalse(rel.is_stable(by["v0.23.1+canary.20261114T064334Z"]))       # prerelease and a suffixed tag
        self.assertFalse(rel.is_stable(entry("v0.24.0-rc1")))                        # flags say stable, the tag says candidate
        self.assertFalse(rel.is_stable(entry("v0.24.0-beta.1")))
        self.assertFalse(rel.is_stable(entry("v0.24.0-alpha")))
        self.assertFalse(rel.is_stable(entry("v0.24.0", prerelease=True)))           # clean tag, flagged prerelease
        self.assertFalse(rel.is_stable(entry("v0.24.0", draft=True)))
        self.assertFalse(rel.is_stable({"tag_name": "v0.24.0"}))                     # flags missing: not proven stable
        self.assertFalse(rel.is_stable("v0.24.0"))

    def test_the_installed_version_comes_from_git_describe(self):
        self.assertEqual(rel.installed_version("v0.23.1-1-g61fa2277a6d"), rel.Installed((0, 23, 1, 0), False, None))
        self.assertEqual(rel.installed_version("v0.23.1"), rel.Installed((0, 23, 1, 0), False, None))
        self.assertEqual(rel.installed_version("v0.23.1+canary.20261116T070005Z-3-gabc"), rel.Installed((0, 23, 1, 0), False, None))
        self.assertEqual(rel.installed_version("v0.24.0-rc1-2-gabc"), rel.Installed((0, 24, 0, 0), True, None))
        self.assertEqual(rel.installed_version("v2026.9.24-2-gabc", "2026-09-24T05:00:00-05:00").at, "2026-09-24T05:00:00-05:00")
        self.assertIsNone(rel.installed_version("v0.23.1", "not a date").at)
        self.assertEqual(rel.installed_tag("v0.23.1-1-g61fa2277a6d"), "v0.23.1")
        self.assertEqual(rel.installed_tag("v0.23.1"), "v0.23.1")
        self.assertEqual(rel.installed_tag("v0.23.1+canary.20261116T070005Z-3-gabc"), "v0.23.1+canary.20261116T070005Z")
        self.assertIsNone(rel.installed_tag("61fa2277a6d"))
        self.assertIsNone(rel.installed_version("61fa2277a6d"))                      # --always on an untagged tree
        self.assertIsNone(rel.installed_version("unknown"))
        self.assertIsNone(rel.installed_version(None))

    def test_newer_means_strictly_newer_except_after_a_candidate_of_the_same_version(self):
        inst = rel.installed_version("v0.23.1-1-g61fa")
        self.assertTrue(rel.is_newer("v0.23.2", inst))
        self.assertTrue(rel.is_newer("v0.24.0", inst))
        self.assertFalse(rel.is_newer("v0.23.1", inst))
        self.assertFalse(rel.is_newer("v0.23.0", inst))
        self.assertFalse(rel.is_newer("v0.24.0-rc1", inst))
        self.assertTrue(rel.is_newer("v0.24.0", rel.installed_version("v0.24.0-rc1")))   # the final of the candidate we run
        self.assertFalse(rel.is_newer("v0.24.0", None))

    def test_the_two_tag_schemes_are_ordered_by_date_not_by_number(self):
        """The upstream moved from calendar tags (v2026.9.24) to plain versions (v0.21 ... v0.23.2). 2026 > 0, so a
        number-only comparison called 12 old calendar releases 'newer' than v0.23.1 on 2026-11-16."""
        self.assertEqual(rel.scheme((2026, 9, 24, 0)), "calver")
        self.assertEqual(rel.scheme((0, 23, 1, 0)), "semver")
        semver = rel.installed_version("v0.23.1-1-gabc", "2026-11-09T19:00:00-06:00")
        self.assertFalse(rel.is_newer("v2026.9.24", semver, "2026-09-24T10:09:38Z"))     # a calendar tag, published earlier
        self.assertFalse(rel.is_newer("v2026.9.24", semver, None))                       # no dates: the known order decides
        self.assertTrue(rel.is_newer("v0.23.2", semver, "2026-11-16T20:59:18Z"))
        cal = rel.installed_version("v2026.9.21-2-gabc", "2026-09-21T13:00:00-05:00")
        self.assertTrue(rel.is_newer("v2026.9.24", cal, "2026-09-24T10:09:38Z"))         # same scheme: the numbers
        self.assertFalse(rel.is_newer("v2026.9.14", cal, "2026-09-14T16:04:14Z"))
        self.assertTrue(rel.is_newer("v0.23.2", cal, "2026-11-16T20:59:18Z"))            # across: the dates
        self.assertTrue(rel.is_newer("v0.23.2", rel.installed_version("v2026.9.21"), None))
        self.assertFalse(rel.is_newer("v2026.9.24", rel.installed_version("v0.23.1"), "2026-09-24T10:09:38Z"))
        # a future calendar tag after the plain ones is newer when its date says so, whatever the numbers say
        self.assertTrue(rel.is_newer("v2027.1.5", semver, "2027-01-05T00:00:00Z"))
        self.assertFalse(rel.is_newer("v0.22.9", semver, "2026-11-20T00:00:00Z"))        # a backport of an older line


class Fetching(Base):
    def test_the_recorded_answer_yields_the_one_newer_stable_release(self):
        get = pages_get([recorded()])
        code, line = self.go(get)
        self.assertEqual(code, 0, line)
        cache = json.loads(self.cache.read_text())
        self.assertEqual([r["tag"] for r in cache["releases"]], ["v0.23.2"])
        by = {r["tag_name"]: r for r in recorded()}
        self.assertEqual(cache["releases"][0]["body"], by["v0.23.2"]["body"])
        self.assertEqual(cache["releases"][0]["url"], "https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.2")
        self.assertEqual((cache["seen"], cache["stable_seen"], cache["latest_stable"], cache["installed"]), (5, 4, "v0.23.2", "v0.23.1"))
        self.assertNotIn("v2026.9.24", [r["tag"] for r in cache["releases"]])              # a calendar tag of Sept, not newer
        st = self.read_status()
        self.assertTrue(st["ok"])
        self.assertEqual((st["newer"], st["seen"], st["checked_at_utc"]), (1, 5, STAMP))
        self.assertEqual(st["line"], f"1 newer stable release than v0.23.1 (latest v0.23.2), checked {STAMP}")
        self.assertNotIn("installed is the latest", st["line"] + line)
        self.assertEqual(len(get.requests), 1)                                      # a short page ends the walk

    def test_a_release_candidate_is_never_counted_as_stable(self):
        rows = recorded() + [entry("v0.24.0-rc1", body="candidate notes"), entry("v0.24.0-beta.1"), entry("v0.24.0-alpha"),
                             entry("v0.24.0", prerelease=True, body="flagged"), entry("v0.25.0", draft=True),
                             entry("v0.23.3+canary.20261116T070005Z", prerelease=True)]
        code, line = self.go(pages_get([rows]))
        self.assertEqual(code, 0, line)
        cache = json.loads(self.cache.read_text())
        self.assertEqual([r["tag"] for r in cache["releases"]], ["v0.23.2"])
        self.assertEqual(cache["latest_stable"], "v0.23.2")
        self.assertNotIn("candidate notes", self.cache.read_text())
        self.assertEqual(cache["stable_seen"], 4)

    def test_installed_is_the_latest_gains_nothing_and_says_so(self):
        code, line = self.go(pages_get([recorded()]), installed="v0.23.2")
        self.assertEqual(code, 0, line)
        cache = json.loads(self.cache.read_text())
        self.assertEqual(cache["releases"], [])
        st = self.read_status()
        self.assertEqual(st["line"], f"installed is the latest (v0.23.2, checked {STAMP})")
        self.assertEqual(st["newer"], 0)
        self.assertIn("installed is the latest", line)

    def test_an_installed_version_ahead_of_every_stable_release_is_still_the_latest(self):
        self.go(pages_get([recorded()]), installed="v0.23.1")
        code, _ = self.go(pages_get([[entry("v0.23.0"), entry("v0.22.0")]]), installed="v0.23.1")
        self.assertEqual(json.loads(self.cache.read_text())["releases"], [])
        self.assertTrue(self.read_status()["line"].startswith("installed is the latest (v0.23.1"))

    def test_pages_are_read_until_the_installed_version_is_reached(self):
        newer = [entry(f"v0.30.{i}") for i in range(rel.PER_PAGE)]
        older = [entry("v0.23.1"), entry("v0.23.0")]
        get = pages_get([newer, older, [entry("v0.1.0")]])
        code, line = self.go(get)
        self.assertEqual(code, 0, line)
        self.assertEqual(len(get.requests), 2)                                       # the third page is never asked for
        cache = json.loads(self.cache.read_text())
        self.assertEqual(len(cache["releases"]), rel.PER_PAGE)
        self.assertEqual(cache["releases"][0]["tag"], "v0.30.29")                    # newest first
        self.assertEqual(cache["seen"], rel.PER_PAGE + 2)

    def test_the_walk_stops_at_the_page_limit(self):
        full = [[entry(f"v1.{p}.{i}") for i in range(rel.PER_PAGE)] for p in range(10)]
        get = pages_get(full)
        self.go(get)
        self.assertEqual(len(get.requests), rel.MAX_PAGES)

    def test_a_huge_body_is_capped(self):
        self.go(pages_get([[entry("v9.9.9", body="x" * (rel.MAX_BODY + 5000))]]))
        self.assertEqual(len(json.loads(self.cache.read_text())["releases"][0]["body"]), rel.MAX_BODY)

    def test_the_output_prints_counts_and_tags_never_notes(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            _, line = self.go(pages_get([recorded()]))
            print(line)
        for forbidden in ("fallback check", "durable subagents", "Patch release", "Desktop chats"):
            self.assertNotIn(forbidden, out.getvalue() + err.getvalue() + self.status.read_text())


class Outage(Base):
    """An outage leaves the cache as it was, and the status says so."""

    def seed(self):
        self.go(pages_get([recorded()]))
        self.before = self.cache.read_bytes()
        self.assertTrue(json.loads(self.before)["releases"])

    def assert_kept(self, code, reason_part):
        self.assertEqual(code, rel.EXIT_NET)
        self.assertEqual(self.cache.read_bytes(), self.before)                       # byte for byte
        st = self.read_status()
        self.assertFalse(st["ok"])
        self.assertIn(reason_part, st["reason"])
        self.assertIn("kept", st["line"])
        self.assertEqual(st["cache_fetched_at_utc"], STAMP)
        self.assertEqual(st["installed"], "v0.23.1")

    def test_every_kind_of_outage_keeps_the_cache(self):
        self.seed()

        def raising(exc):
            def get(req):
                raise exc
            return get
        cases = [
            (raising(rel.ReleaseError("GitHub could not be reached (URLError)")), "could not be reached"),
            (lambda req: b"<html>not json</html>", "not JSON"),
            (lambda req: json.dumps({"message": "API rate limit exceeded"}).encode(), "not a release list"),
            (lambda req: b"[]", "no releases at all"),
            (lambda req: b"null", "not a release list"),
        ]
        for get, part in cases:
            code, line = self.go(get)
            self.assert_kept(code, part)
            self.assertNotIn("rate limit exceeded", line)

    def test_an_http_error_and_a_timeout_through_the_real_opener_keep_the_cache(self):
        self.seed()
        cases = [(urllib.error.HTTPError("u", 403, "forbidden", {}, io.BytesIO(b"limit")), "HTTP 403 (rate limit?)"),
                 (urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO(b"x")), "HTTP 500"),
                 (urllib.error.URLError("no route"), "could not be reached"),
                 (socket.timeout("t"), "could not be reached")]
        for exc, part in cases:
            op = FakeOpener(raises=exc)
            code, _ = self.go(lambda req, op=op: rel.http_get(req, op))
            self.assert_kept(code, part)
        for status in (204, 301):
            op = FakeOpener(status=status)
            code, _ = self.go(lambda req, op=op: rel.http_get(req, op))
            self.assert_kept(code, f"HTTP {status}")

    def test_an_outage_with_no_cache_writes_no_cache(self):
        code, line = self.go(lambda req: b"[]")
        self.assertEqual(code, rel.EXIT_NET)
        self.assertFalse(self.cache.exists())
        st = self.read_status()
        self.assertFalse(st["ok"])
        self.assertIn("no cache yet", st["line"])
        self.assertIsNone(st["cache_fetched_at_utc"])

    def test_a_good_fetch_after_an_outage_replaces_the_cache_and_clears_the_status(self):
        self.seed()
        self.go(lambda req: b"[]")
        code, _ = self.go(pages_get([recorded()]))
        self.assertEqual(code, 0)
        self.assertTrue(self.read_status()["ok"])

    def test_a_broken_cache_is_replaced_by_the_next_good_fetch(self):
        self.cache.write_text("{not json")
        code, _ = self.go(pages_get([recorded()]))
        self.assertEqual(code, 0)
        self.assertEqual(rel.load_cache(self.cache)["latest_stable"], "v0.23.2")

    def test_an_unreadable_installed_version_is_exit_4_and_keeps_the_cache(self):
        self.seed()
        code, _ = self.go(pages_get([recorded()]), installed="61fa2277a6d")
        self.assertEqual(code, rel.EXIT_TREE)
        self.assertEqual(self.cache.read_bytes(), self.before)
        self.assertFalse(self.read_status()["ok"])


class Privacy(Base):
    """The request carries the repository's name and nothing from this box."""

    def test_the_request_is_the_repository_and_two_generic_headers(self):
        req = rel.request_for("NousResearch", "hermes-agent", 2)
        self.assertEqual(req.full_url, "https://api.github.com/repos/NousResearch/hermes-agent/releases?per_page=30&page=2")
        self.assertEqual(dict(req.header_items()), {"User-agent": "lifeos-release-check", "Accept": "application/vnd.github+json"})
        self.assertIsNone(req.data)
        self.assertEqual(req.get_method(), "GET")

    def test_nothing_of_this_box_is_in_any_request_of_a_whole_run(self):
        op = FakeOpener(body=json.dumps(recorded()).encode())
        code, _ = self.go(lambda req: rel.http_get(req, op))
        self.assertEqual(code, 0)
        self.assertTrue(op.requests)
        mine = {os.environ.get("USER"), os.environ.get("LOGNAME"), socket.gethostname(), os.path.expanduser("~"),
                os.environ.get("HOME"), os.environ.get("GITHUB_TOKEN"), os.environ.get("GH_TOKEN")} - {None, ""}
        for req in op.requests:
            blob = req.full_url + json.dumps(dict(req.header_items()))
            for m in mine:
                self.assertNotIn(m, blob)
            self.assertNotIn("uthorization", blob)
            self.assertNotIn("ookie", blob)
            self.assertEqual(set(dict(req.header_items())), {"User-agent", "Accept"})

    def test_a_remote_with_credentials_gives_the_name_and_the_credentials_go_nowhere(self):
        got = rel.parse_remote("https://someuser:SENTINEL-TOKEN-1234:git@github.com/NousResearch/hermes-agent.git")
        self.assertEqual(got, ("NousResearch", "hermes-agent"))
        req = rel.request_for(*got, 1)
        self.assertNotIn("SENTINEL", req.full_url + json.dumps(dict(req.header_items())))
        self.assertNotIn("someuser", req.full_url)

    def test_only_github_remotes_and_plain_names_are_accepted(self):
        self.assertEqual(rel.parse_remote("https://github.com/NousResearch/hermes-agent.git"), ("NousResearch", "hermes-agent"))
        self.assertEqual(rel.parse_remote("git@github.com:NousResearch/hermes-agent.git"), ("NousResearch", "hermes-agent"))
        self.assertEqual(rel.parse_remote("https://github.com/NousResearch/hermes-agent"), ("NousResearch", "hermes-agent"))
        for bad in ("https://gitlab.com/a/b.git", "https://github.com.evil.test/a/b", "file:///home/x/repo", "/home/x/repo",
                    "https://github.com/a", "https://github.com/a/b/c", "https://github.com/a b/c", "", None):
            self.assertIsNone(rel.parse_remote(bad), bad)
        with self.assertRaises(rel.ReleaseError):
            rel.request_for("a/b", "c", 1)
        with self.assertRaises(rel.ReleaseError):
            rel.request_for("a", "c?x=1", 1)

    def test_a_redirect_off_the_api_host_is_not_followed(self):
        h = rel._SameHostRedirect()
        req = rel.request_for("a", "b", 1)
        self.assertIsNone(h.redirect_request(req, None, 301, "m", {}, "https://evil.test/steal"))
        self.assertIsNone(h.redirect_request(req, None, 301, "m", {}, "http://api.github.com/x"))
        ok = h.redirect_request(req, io.BytesIO(b""), 301, "m", {}, "https://api.github.com/repositories/1/releases")
        self.assertIsNotNone(ok)
        self.assertEqual(ok.get_header("User-agent"), "lifeos-release-check")


class Git(Base):
    """The repository and version come from the installed tree's own git: a throwaway repository stands in for it."""

    def git(self, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t.invalid", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=env)

    def test_the_remote_and_the_describe_of_a_tree(self):
        self.repo = self.root / "tree"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://github.com/ExampleOrg/example-agent.git")
        (self.repo / "f").write_text("1")
        self.git("add", "f")
        self.git("commit", "-q", "-m", "one")
        self.git("tag", "v1.2.3")
        (self.repo / "f").write_text("2")
        self.git("commit", "-q", "-am", "two")
        self.assertEqual(rel.installed_repo(self.repo), ("ExampleOrg", "example-agent"))
        d = rel.installed_describe(self.repo)
        self.assertRegex(d, r"^v1\.2\.3-1-g[0-9a-f]+$")
        self.assertEqual(rel.installed_version(d), rel.Installed((1, 2, 3, 0), False, None))
        self.assertEqual(rel.installed_tag(d), "v1.2.3")
        self.assertIsNotNone(rel.parse_ts(rel.installed_commit_date(self.repo, "v1.2.3")))     # the tag's own commit date
        self.assertIsNone(rel.installed_commit_date(self.repo, "v9.9.9"))                      # a tag the tree lacks
        self.assertIsNone(rel.installed_commit_date(self.repo, "--output=x"))                  # never an option
        get = pages_get([[entry("v1.2.4"), entry("v1.2.3")]])
        code, _ = rel.run(self.repo, self.cache, self.status, get=get, now=lambda: NOW)
        self.assertEqual(code, 0)
        self.assertIn("/repos/ExampleOrg/example-agent/releases", get.requests[0].full_url)
        self.assertEqual([r["tag"] for r in json.loads(self.cache.read_text())["releases"]], ["v1.2.4"])

    def test_a_tree_that_is_not_a_github_checkout_is_exit_4_with_no_request(self):
        self.repo = self.root / "plain"
        self.repo.mkdir()
        get = pages_get([recorded()])
        code, _ = rel.run(self.repo, self.cache, self.status, get=get, now=lambda: NOW)
        self.assertEqual(code, rel.EXIT_TREE)
        self.assertEqual(get.requests, [])
        self.assertFalse(self.cache.exists())


class CommandLine(Base):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = rel.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_it_never_writes_inside_the_hermes_home_or_tree(self):
        for target in (Path("~/.hermes/releases-test.json").expanduser(), self.root / "t" / "releases.json"):
            (self.root / "t").mkdir(exist_ok=True)
            args = ["--tree", str(self.root / "t"), "--cache", str(target), "--status", str(self.root / "s")]
            code, _, err = self.run_main(*args)
            self.assertEqual(code, rel.EXIT_ARGS, target)
            self.assertFalse(target.exists())

    def test_a_bad_repo_argument_is_refused_before_any_request(self):
        code, _, err = self.run_main("--repo", "not a repo", "--cache", str(self.cache), "--status", str(self.status))
        self.assertEqual(code, rel.EXIT_ARGS)
        code, _, _ = self.run_main("--repo", "a/b/c", "--cache", str(self.cache), "--status", str(self.status))
        self.assertEqual(code, rel.EXIT_ARGS)

    def test_a_blocked_network_is_an_outage_not_a_crash(self):
        # the module-wide socket block makes the real opener fail: the run must report it as an outage and keep the cache
        self.cache.write_text(json.dumps({"v": 1, "repo": "a/b", "fetched_at_utc": "2026-11-15T00:00:00Z", "installed": "v1.0.0",
                                          "latest_stable": "v1.0.0", "releases": []}))
        before = self.cache.read_bytes()
        self.expected_attempts = 1                                                  # exactly one: the lookup, refused
        code, _, err = self.run_main("--repo", "NousResearch/hermes-agent", "--installed", "v0.23.1",
                                     "--cache", str(self.cache), "--status", str(self.status))
        self.assertEqual(ATTEMPTS, [("resolve", "api.github.com")])                 # nothing got as far as a connect
        self.assertEqual(code, rel.EXIT_NET, err)
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertFalse(json.loads(self.status.read_text())["ok"])


class Cache(Base):
    def test_load_cache_requires_the_shape_and_absent_is_none(self):
        self.assertIsNone(rel.load_cache(self.cache))
        self.cache.write_text("[]")
        with self.assertRaises(rel.ReleaseError):
            rel.load_cache(self.cache)
        self.cache.write_text(json.dumps({"v": 1, "repo": "a/b", "fetched_at_utc": "x", "installed": "v1.0.0",
                                          "latest_stable": "", "releases": [{"tag": "v1.0.1"}]}))
        with self.assertRaises(rel.ReleaseError):                                    # an entry with no url or body
            rel.load_cache(self.cache)

    def test_newer_stable_rechecks_stability_whatever_the_file_says(self):
        inst = rel.installed_version("v0.23.1")
        entries = [{"tag": "v0.24.0-rc1", "url": "u", "body": "b"}, {"tag": "v0.23.2", "url": "u", "body": "b"},
                   {"tag": "v0.24.0+canary.1", "url": "u", "body": "b"}, {"tag": "v0.23.1", "url": "u", "body": "b"}]
        self.assertEqual([r["tag"] for r in rel.newer_stable(entries, inst)], ["v0.23.2"])

    def test_the_digest_moves_with_the_notes_and_not_with_the_check_time(self):
        a = [{"tag": "v1.0.1", "url": "u", "body": "one"}]
        b = copy.deepcopy(a)
        b[0]["body"] = "two"
        self.assertEqual(rel.digest(a), rel.digest(copy.deepcopy(a)))
        self.assertNotEqual(rel.digest(a), rel.digest(b))


class NetworkFreeRebuild(unittest.TestCase):
    """W-32's rule, pinned statically: the rebuild path never fetches. `build.sh` and the refresh unit must not
    mention the fetcher, the host, or curl; only `lifeos-releases.service` runs `releases.py`."""

    FILES = (HERE / "build.sh", HERE.parent / "deploy" / "lifeos-refresh.service")
    FORBIDDEN = ("releases.py", "api.github.com", "curl")

    @staticmethod
    def network_refs(text: str) -> list:
        low = text.lower()
        return [w for w in NetworkFreeRebuild.FORBIDDEN if w in low]

    def test_the_rebuild_files_exist_and_do_not_reach_for_the_network(self):
        for f in self.FILES:
            text = f.read_text(encoding="utf-8")
            self.assertGreater(len(text), 200, f"{f.name} read as nearly empty: the pin would look at nothing")
            self.assertEqual(self.network_refs(text), [], f.name)

    def test_the_pin_can_fail(self):
        for text in ("python3 releases.py\n", "curl -s https://example.test/x", "x https://API.GitHub.com/repos", "ok\n"):
            self.assertEqual(bool(self.network_refs(text)), text != "ok\n", text)

    def test_the_fetcher_runs_only_from_its_own_unit(self):
        unit = (HERE.parent / "deploy" / "lifeos-releases.service").read_text(encoding="utf-8")
        self.assertIn("releases.py", unit)
        others = [p for p in (HERE.parent / "deploy").iterdir()
                  if p.suffix in (".service", ".timer") and p.name not in ("lifeos-releases.service", "lifeos-releases.timer")]
        self.assertTrue(others)
        for p in others:
            self.assertNotIn("releases.py", p.read_text(encoding="utf-8"), p.name)


if __name__ == "__main__":
    unittest.main(verbosity=1)
