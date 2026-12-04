#!/usr/bin/env python3
"""Mail lives in its own file; a build copies from it and never touches the network (W-32).

WHY THIS FILE EXISTS
====================
Until 2026-11-14 `build.sh` step 4 ran `import_email.py` straight into the file being
built: ~120 of a build's ~140 s was 200 `gmail get` subprocesses re-fetching the same 200
messages, a dead token failed the whole rebuild, and because the build starts from an empty
file, mail was only ever the newest 200. A build that is meant to run every 15 minutes
(W-35) can do none of that. So the two jobs are separated:

  fetch   `import_email_cache.py fetch`  — the ONLY network step. Runs `import_email.py`
          (its fetch path is unchanged) against `readmodel/email.db`, the mail importer's
          own file. That file is never rebuilt, so mail accumulates across fetches.
          Scheduled by `deploy/lifeos-email.timer`.
  copy    `import_email_cache.py copy --db <build>`  — what `build.sh` step 4 runs. Local
          only: it ATTACHes the cache read-only and copies the mail rows into the build.

WHAT THE COPY CARRIES, AND UNDER WHICH IDS
==========================================
  connection     the `email` row, matched by NAME. A connection id is a surrogate of the
                 file it lives in; the cache's and the build's need not agree, so nothing
                 is ever joined on it across the two files.
  event          every `source='email'` row, written with an EXPLICIT
                 `id = EMAIL_ID_BASE + <the cache row's own id>`. The cache is never
                 rebuilt, so that id is the same in every build — a client holding a list
                 across a rebuild still addresses the same mail (W-33 does the same for the
                 other stores; the base keeps mail clear of their ranges).
  source_health  recomputed from the rows that actually landed, with the cache's caveat
                 and `checked_at` (when the fetch really ran).
  ingest_run     the newest mail run, so Infra shows the last real fetch.

HONESTY (G5)
============
  * No cache file is not a failed build. The build finishes without mail, the `email`
    connection is marked `dead` / visibility `none`, and one line says so.
  * A fetch that has not succeeded for more than twice the timer's period marks the
    connection `dead`, with the stamp of the last good fetch in its note. Older mail is
    still shown; what is missing is everything after that stamp, and the screen must say so.
  * A row the current schema refuses is counted and named in the caveat — never dropped
    in silence (`INSERT OR IGNORE` would do exactly that, which is why it is not used here).

SCHEMA CHANGES
==============
The cache is stamped with the sha256 of the `schema.sql` it was created from. When that no
longer matches, `fetch` first rebuilds the cache under the new schema: new file, rows
copied by shared column names KEEPING THEIR IDS, swapped in with `os.replace`.

This module prints counts, stamps and constraint names. It never prints mail content.

Exit codes: 0 ok · 1 no token for the profile · 2 bad arguments · 5 database problem ·
anything else from `fetch` is `import_email.py`'s own code (3 token · 4 upstream · 5 DB).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ids import EMAIL_ID_BASE  # noqa: E402  (the one definition; re-exported for callers)
import pillars as pillar_mod   # noqa: E402  (W-92: 5-pillar life-goal classifier)

SCHEMA = HERE / "schema.sql"
DEFAULT_CACHE = HERE / "email.db"

CONNECTION = "email"          # connection.name — the only key shared by both files
SOURCE = "email"              # event.source
# Mail ids live above every other store's range; the bases are defined once, in ids.py (W-33).
# The period of deploy/lifeos-email.timer. A fetch is OVERDUE at twice this.
FETCH_PERIOD_SECONDS = 3600
FETCH_CADENCE = "hourly"

EXIT_OK, EXIT_NO_TOKEN, EXIT_ARGS, EXIT_DB = 0, 1, 2, 5

NO_CACHE_NOTE = ("No mail has been fetched into this layer's own mail file yet, so no mail "
                 "is shown. That is a missing feed, not a quiet inbox.")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def schema_sha(path: Path = SCHEMA) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def q(name: str) -> str:
    """Quote an identifier that came out of PRAGMA table_info."""
    return '"' + name.replace('"', '""') + '"'


# --------------------------------------------------------------------------- #
# the cache file
# --------------------------------------------------------------------------- #
def create_cache(path: Path, *, schema: Path = SCHEMA) -> None:
    """A new, empty cache carrying `schema`, stamped with that file's sha."""
    con = sqlite3.connect(path)
    try:
        con.executescript(schema.read_text(encoding="utf-8"))
        con.execute("PRAGMA journal_mode = WAL")
        stamp_cache(con, schema_sha(schema))
        con.commit()
    finally:
        con.close()


def stamp_cache(con: sqlite3.Connection, sha: str) -> None:
    for key, value in (("schema_sha256", sha), ("cache_created_at", iso(utc_now()))):
        con.execute("INSERT INTO meta(key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def cache_sha(path: Path) -> str | None:
    """The schema sha the cache was created from; None when it carries no stamp."""
    con = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM meta WHERE key = 'schema_sha256'").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _checkpoint(path: Path) -> None:
    con = sqlite3.connect(path, timeout=30)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        con.close()


def _drop_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def migrate_cache(path: Path, *, schema: Path = SCHEMA) -> dict:
    """Rebuild the cache under the current schema, keeping every row's id.

    New file beside the old one, rows copied by shared column names, then one
    `os.replace`. The order is build.sh's swap order and for the same reason: a new file
    moved over one whose old `-wal` still holds frames breaks the write path.
    """
    nxt = Path(str(path) + ".next")
    nxt.unlink(missing_ok=True)
    _drop_sidecars(nxt)
    create_cache(nxt, schema=schema)
    con = sqlite3.connect(f"file:{quote(str(nxt))}?mode=rw", uri=True, timeout=30)
    try:
        con.execute("PRAGMA foreign_keys = ON")
        _attach(con, path)
        with con:
            stats = _copy(con, id_base=0, mode="migrate", now=utc_now())
            created = con.execute(
                "SELECT value FROM cache.meta WHERE key = 'cache_created_at'").fetchone()
            if created:   # the cache's age is a fact about the cache, not about this rebuild
                con.execute("UPDATE meta SET value = ? WHERE key = 'cache_created_at'", created)
        con.execute("DETACH DATABASE cache")
    finally:
        con.close()
    _checkpoint(nxt)
    _drop_sidecars(nxt)
    _checkpoint(path)
    os.replace(nxt, path)
    _drop_sidecars(path)
    return stats


def ensure_cache(path: Path, *, schema: Path = SCHEMA) -> str:
    """Make sure `path` exists and carries the current schema. Returns what was done."""
    if not path.exists():
        create_cache(path, schema=schema)
        return "created"
    if cache_sha(path) == schema_sha(schema):
        return "current"
    stats = migrate_cache(path, schema=schema)
    return (f"rebuilt under the new schema: {stats['copied']} mail row(s) kept with their ids, "
            f"{stats['refused']} refused" + _reasons(stats))


# --------------------------------------------------------------------------- #
# the copy (cache -> build, and old cache -> new cache)
# --------------------------------------------------------------------------- #
def _attach(con: sqlite3.Connection, cache: Path) -> None:
    """ATTACH the cache READ-ONLY (plain `mode=ro`, not `immutable`: a fetch may be writing
    it, and a WAL reader then sees a consistent snapshot rather than half a checkpoint)."""
    con.execute("ATTACH DATABASE ? AS cache", (f"file:{quote(str(cache))}?mode=ro",))


def _columns(con: sqlite3.Connection, db: str, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA {db}.table_info({table})")]


def _shared(con: sqlite3.Connection, table: str, skip: tuple[str, ...] = ()) -> list[str]:
    """Columns present in BOTH files, in the destination's order. Copying by shared name is
    what lets a cache created under an older schema feed a build made from a newer one."""
    theirs = set(_columns(con, "cache", table))
    return [c for c in _columns(con, "main", table) if c in theirs and c not in skip]


def _reasons(stats: dict) -> str:
    if not stats.get("reasons"):
        return ""
    return " (" + "; ".join(f"{n}× {why}" for why, n in sorted(stats["reasons"].items())) + ")"


def _copy(con: sqlite3.Connection, *, id_base: int, mode: str, now: datetime) -> dict:
    """Copy the mail rows from the ATTACHed `cache` into `main`. Caller owns the transaction.

    mode='build'    the destination is a read model being built: ids are based, health is
                    recomputed, only the newest run travels, an overdue fetch is declared.
    mode='migrate'  the destination is the cache's own successor: everything verbatim.
    """
    stats = {"cache_rows": 0, "copied": 0, "already": 0, "refused": 0, "reasons": {},
             "runs": 0, "overdue": False, "last_good_fetch": None}

    src = con.execute("SELECT id FROM cache.connection WHERE name = ?", (CONNECTION,)).fetchone()
    if src is None:
        # A cache that has never been fetched into carries only the schema's seed rows —
        # and a hand-made one may not even carry those. Nothing to copy either way.
        if mode == "build":
            _mark_no_mail(con)
        return stats
    src_conn_id = src[0]

    # ---- connection, by name ------------------------------------------------
    cols = _shared(con, "connection", skip=("id", "parent_id", "name"))
    assign = ", ".join(f"{q(c)} = (SELECT c.{q(c)} FROM cache.connection c WHERE c.name = :n)"
                       for c in cols)
    exists = con.execute("SELECT 1 FROM main.connection WHERE name = ?", (CONNECTION,)).fetchone()
    if exists:
        con.execute(f"UPDATE main.connection SET {assign} WHERE name = :n", {"n": CONNECTION})
    else:
        names = ", ".join(q(c) for c in ["name", *cols])
        picks = ", ".join(f"c.{q(c)}" for c in ["name", *cols])
        con.execute(f"INSERT INTO main.connection ({names}) SELECT {picks}"
                    " FROM cache.connection c WHERE c.name = ?", (CONNECTION,))
    conn_id = con.execute("SELECT id FROM main.connection WHERE name = ?",
                          (CONNECTION,)).fetchone()[0]

    # ---- events: one INSERT per row, so a refusal is counted and named -------
    cols = _shared(con, "event", skip=("id", "connection_id"))
    dest_cols = set(_columns(con, "main", "event"))
    need_pillar = ("pillar" in dest_cols and "pillar_source" in dest_cols)
    append_pillar = need_pillar and ("pillar" not in cols or "pillar_source" not in cols)
    if append_pillar:
        cols = [c for c in cols if c not in ("pillar", "pillar_source")]
    insert_cols = [*cols, "pillar", "pillar_source"] if append_pillar else cols
    insert = (f"INSERT INTO main.event (id, connection_id, {', '.join(q(c) for c in insert_cols)})"
              f" VALUES ({', '.join('?' * (len(insert_cols) + 2))})")
    key_at = cols.index("dedupe_key")
    title_at = cols.index("title") if "title" in cols else None
    summary_at = cols.index("summary") if "summary" in cols else None
    body_at = cols.index("body") if "body" in cols else None
    raw_at = cols.index("raw") if "raw" in cols else None
    pillar_at = cols.index("pillar") if "pillar" in cols else None
    pillar_src_at = cols.index("pillar_source") if "pillar_source" in cols else None
    select = (f"SELECT c.id, {', '.join('c.' + q(c) for c in cols)} FROM cache.event c"
              " WHERE c.source = ? ORDER BY c.id")
    for row in con.execute(select, (SOURCE,)).fetchall():
        stats["cache_rows"] += 1
        new_id, values = id_base + row[0], list(row[1:])
        there = con.execute("SELECT dedupe_key FROM main.event WHERE id = ?", (new_id,)).fetchone()
        if there is not None:
            if there[0] == values[key_at]:
                stats["already"] += 1          # the same mail, copied before
            else:                              # an id naming a DIFFERENT row is never papered over
                _refuse(stats, "id already names a different row")
            continue
        if need_pillar:
            has_p = (not append_pillar) and pillar_at is not None and values[pillar_at] is not None
            if not has_p:
                p, ps = pillar_mod.classify_event(
                    source=SOURCE,
                    title=values[title_at] if title_at is not None else None,
                    summary=values[summary_at] if summary_at is not None else None,
                    body=values[body_at] if body_at is not None else None,
                    raw=values[raw_at] if raw_at is not None else None,
                    channel="email",
                )
                if append_pillar:
                    values.extend((p, ps))
                elif pillar_at is not None and pillar_src_at is not None:
                    values[pillar_at] = p
                    values[pillar_src_at] = ps
        try:
            con.execute("SAVEPOINT mail_row")
            con.execute(insert, (new_id, conn_id, *values))
            con.execute("RELEASE mail_row")
            stats["copied"] += 1
        except sqlite3.IntegrityError as exc:
            con.execute("ROLLBACK TO mail_row")
            con.execute("RELEASE mail_row")
            # SQLite names the constraint, never the row's values: safe to print.
            _refuse(stats, str(exc).splitlines()[0][:120])

    # ---- runs -----------------------------------------------------------------
    cols = _shared(con, "ingest_run", skip=("id", "connection_id"))
    names, picks = ", ".join(q(c) for c in cols), ", ".join("r." + q(c) for c in cols)
    # A build shows the last real fetch; the cache's successor keeps its whole history.
    which = ("ORDER BY r.started_at, r.id" if mode == "migrate"
             else "ORDER BY r.started_at DESC, r.id DESC LIMIT 1")
    cur = con.execute(
        f"INSERT INTO main.ingest_run (connection_id, {names}) SELECT ?, {picks}"
        f" FROM cache.ingest_run r WHERE r.source = ? {which}", (conn_id, SOURCE))
    stats["runs"] = cur.rowcount

    # ---- health ---------------------------------------------------------------
    health = con.execute(
        "SELECT visibility, caveat, checked_at, expected_cadence_seconds, coverage_start,"
        "       coverage_end, rows_visible, last_row_at, staleness_seconds"
        "  FROM cache.source_health WHERE connection_id = ? AND source = ?",
        (src_conn_id, SOURCE)).fetchone()
    last_good = con.execute("SELECT last_successful_run FROM cache.connection WHERE name = ?",
                            (CONNECTION,)).fetchone()[0]
    stats["last_good_fetch"] = last_good
    if mode == "migrate":
        if health:
            _upsert_health(con, conn_id, visibility=health[0], caveat=health[1],
                           checked_at=health[2], cadence=health[3], start=health[4],
                           end=health[5], rows=health[6], last_row=health[7], stale=health[8])
        return stats

    rows, start, end = con.execute(
        "SELECT COUNT(*), MIN(occurred_at_utc), MAX(occurred_at_utc) FROM main.event"
        " WHERE source = ?", (SOURCE,)).fetchone()
    newest = parse_iso(end)
    stale = max(0, int((now - newest).total_seconds())) if newest else None
    caveat = (health[1] if health else None) or ""
    if stats["refused"]:
        caveat = (f"{stats['refused']} mail row(s) were refused by the current schema and are "
                  f"missing here{_reasons(stats)}. " + caveat)

    fetched = parse_iso(last_good)
    overdue = fetched is None or (now - fetched).total_seconds() > 2 * FETCH_PERIOD_SECONDS
    stats["overdue"] = overdue
    con.execute("UPDATE main.connection SET cadence = ?, cadence_seconds = ? WHERE id = ?",
                (FETCH_CADENCE, FETCH_PERIOD_SECONDS, conn_id))
    if overdue:
        said = (f"Mail has not been fetched since {last_good}. Nothing newer than that is "
                "here, and that is a stalled fetch, not a quiet inbox. "
                if last_good else
                "Mail has never been fetched successfully. ")
        caveat = said + caveat
        con.execute("UPDATE main.connection SET status = 'dead',"
                    " note = ? || COALESCE(note, '') WHERE id = ?", (said, conn_id))
    _upsert_health(con, conn_id, visibility=(health[0] if health else "partial"),
                   caveat=caveat.strip() or None,
                   checked_at=(health[2] if health else iso(now)),
                   cadence=FETCH_PERIOD_SECONDS, start=start, end=end, rows=rows,
                   last_row=end, stale=stale)
    return stats


def _refuse(stats: dict, why: str) -> None:
    stats["refused"] += 1
    stats["reasons"][why] = stats["reasons"].get(why, 0) + 1


def _upsert_health(con, conn_id, *, visibility, caveat, checked_at, cadence, start, end,
                   rows, last_row, stale) -> None:
    con.execute(
        """
        INSERT INTO main.source_health
          (connection_id, source, visibility, coverage_start, coverage_end, rows_visible,
           expected_cadence_seconds, last_row_at, staleness_seconds, caveat, checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(connection_id, source) DO UPDATE SET
          visibility = excluded.visibility, coverage_start = excluded.coverage_start,
          coverage_end = excluded.coverage_end, rows_visible = excluded.rows_visible,
          expected_cadence_seconds = excluded.expected_cadence_seconds,
          last_row_at = excluded.last_row_at, staleness_seconds = excluded.staleness_seconds,
          caveat = excluded.caveat, checked_at = excluded.checked_at
        """,
        (conn_id, SOURCE, visibility, start, end, rows, cadence, last_row, stale, caveat,
         checked_at))


def _mark_no_mail(con: sqlite3.Connection) -> None:
    """The build has no mail and must say so: `dead` + visibility `none`, never a default
    that reads as healthy. Only rows that exist are touched — a schema that seeds no
    `email` connection simply has nothing claiming to be a mail feed."""
    row = con.execute("SELECT id FROM main.connection WHERE name = ?", (CONNECTION,)).fetchone()
    if row is None:
        return
    con.execute("UPDATE main.connection SET status = 'dead', note = ? WHERE id = ?",
                (NO_CACHE_NOTE, row[0]))
    _upsert_health(con, row[0], visibility="none", caveat=NO_CACHE_NOTE,
                   checked_at=iso(utc_now()), cadence=FETCH_PERIOD_SECONDS, start=None,
                   end=None, rows=0, last_row=None, stale=None)


def copy_into_build(build: Path, cache: Path, *, now: datetime | None = None,
                    id_base: int = EMAIL_ID_BASE) -> dict:
    """`build.sh` step 4. Local only. Returns the counts it also prints."""
    now = now or utc_now()
    con = sqlite3.connect(f"file:{quote(str(build))}?mode=rw", uri=True, timeout=30)
    try:
        con.execute("PRAGMA foreign_keys = ON")
        if not cache.is_file():
            with con:
                _mark_no_mail(con)
            return {"cache_present": False, "cache_rows": 0, "copied": 0, "already": 0,
                    "refused": 0, "reasons": {}, "runs": 0, "overdue": True,
                    "last_good_fetch": None}
        _attach(con, cache)
        with con:                                    # one transaction: all or nothing
            stats = _copy(con, id_base=id_base, mode="build", now=now)
        con.execute("DETACH DATABASE cache")
        stats["cache_present"] = True
        return stats
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# the fetch (the only network step in this layer)
# --------------------------------------------------------------------------- #
def token_for(profile: str) -> Path:
    """Profile name -> token path. `import_email.py --token` takes a PATH, and it still
    verifies the file it is given (exists, declares gmail.readonly, refused outright if it
    carries gmail.send/gmail.modify) — this mapping chooses a credential, it does not vouch
    for one. `root` is the importer's own word for ~/.hermes/google_token.json.
    Measured 2026-11-13: only `personal` holds a live grant; `root`, `finance` and
    `homelab` all answer `invalid_grant`, which is why the profile is pinned, not guessed."""
    home = Path(os.path.expanduser("~")) / ".hermes"
    return home / "google_token.json" if profile == "root" else \
        home / "profiles" / profile / "google_token.json"


def fetch(cache: Path, *, profile: str, days: int, max_messages: int | None = None) -> int:
    token = token_for(profile)
    if not token.is_file():
        print(f"!! mail fetch: Gmail profile '{profile}' has no token at {token} — set "
              "LIFEOS_GMAIL_PROFILE to a profile whose google_token.json exists; nothing "
              "was written", file=sys.stderr)
        return EXIT_NO_TOKEN
    lock = open(str(cache) + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"!! mail fetch: another fetch holds {lock.name} — nothing was written",
              file=sys.stderr)
        return EXIT_DB
    try:
        print(f"==> mail cache {cache}: {ensure_cache(cache)}")
        cmd = [sys.executable, str(HERE / "import_email.py"), "--db", str(cache),
               "--token", str(token), "--days", str(days)]
        if max_messages:
            cmd += ["--max-messages", str(max_messages)]
        cause = ""
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            if line.startswith("!! "):
                cause = line[3:].strip()
        rc = proc.wait()
        sys.stdout.flush()      # so the reason below really is the LAST line of a log file
        if rc != 0:
            # The LAST line names profile, code and cause: it is what a journal entry has
            # to be readable by, 200 `gmail get` calls below the start of the output.
            print(f"!! mail fetch FAILED profile={profile} exit={rc} — the cache is as it "
                  f"was; {cause or 'import_email.py printed no reason line of its own'}",
                  file=sys.stderr)
        return rc
    finally:
        lock.close()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("copy", help="copy cached mail into a build (local; build.sh step 4)")
    c.add_argument("--db", required=True, metavar="PATH", help="the read model being built")
    c.add_argument("--cache", default=str(DEFAULT_CACHE), metavar="PATH")
    f = sub.add_parser("fetch", help="fetch mail from Gmail into the cache (network)")
    f.add_argument("--cache", default=str(DEFAULT_CACHE), metavar="PATH")
    f.add_argument("--profile", default=os.environ.get("LIFEOS_GMAIL_PROFILE", "personal"))
    f.add_argument("--days", type=int, default=int(os.environ.get("LIFEOS_EMAIL_DAYS", "2")))
    f.add_argument("--max-messages", type=int, default=None)
    e = sub.add_parser("ensure", help="create the cache, or rebuild it under a changed schema")
    e.add_argument("--cache", default=str(DEFAULT_CACHE), metavar="PATH")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cache = Path(os.path.expanduser(args.cache)).resolve()
    try:
        if args.cmd == "fetch":
            if args.days < 1:
                print("--days must be >= 1", file=sys.stderr)
                return EXIT_ARGS
            return fetch(cache, profile=args.profile, days=args.days,
                         max_messages=args.max_messages)
        if args.cmd == "ensure":
            print(f"mail cache {cache}: {ensure_cache(cache)}")
            return EXIT_OK
        build = Path(os.path.expanduser(args.db)).resolve()
        if not build.is_file():
            print(f"!! {build} does not exist — nothing to copy mail into", file=sys.stderr)
            return EXIT_DB
        stats = copy_into_build(build, cache)
    except sqlite3.Error as exc:
        print(f"!! mail cache: {exc.__class__.__name__}: {str(exc).splitlines()[0][:160]}",
              file=sys.stderr)
        return EXIT_DB
    if not stats["cache_present"]:
        print(f"    NO MAIL IN THIS BUILD: no mail cache at {cache} (run "
              "`import_email_cache.py fetch`); the email feed is marked dead, not empty")
        return EXIT_OK
    print(f"    mail copied from {cache.name}: cached={stats['cache_rows']} "
          f"copied={stats['copied']} already={stats['already']} refused={stats['refused']}"
          f"{_reasons(stats)} runs={stats['runs']} last_good_fetch={stats['last_good_fetch']}")
    if stats["refused"]:
        print(f"    WARNING: {stats['refused']} mail row(s) refused by the current schema — "
              "named in the email feed's caveat, not dropped in silence")
    if stats["overdue"]:
        print("    WARNING: the mail fetch is OVERDUE (more than twice its period) — the "
              "email feed is marked dead until a fetch succeeds")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
