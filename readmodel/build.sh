#!/usr/bin/env bash
# Authoritative rebuild of readmodel/lifeos.db.
#
# Why this file exists: four importers write into ONE SQLite file. During the first
# build, three agents ran them concurrently and one watched another agent rebuild the
# DB from bare schema.sql mid-verification and briefly see 0 events. SQLite does not
# make that safe to guess at, so the order below is the contract:
#
#   1. import_events.py         — seeds `connection` (scope='source') and `person`;
#                                 everything else resolves parents/actors against it.
#   2. import_sms.py            — 41k+ rows; needs the sms-sync source row to exist.
#   3. import_notifications.py  — same, for the funnel source row.
#   4. import_email_cache.py    — copies mail from this layer's own mail file (email.db)
#                                 and upserts the `email` connection row in place.
#   5. import_debriefs.py       — copies Hermes' finished debriefs (morning report, catch-up)
#                                 from the Obsidian vault into `debrief`, read-only (W-45).
#                                 Its failure NEVER fails the build: it marks the `debriefs`
#                                 connection dead and the API says debriefs are missing.
#                                 It also FINDS, by file name, the audio `speak.py` rendered
#                                 into readmodel/audio/ (W-48) -- it never calls TTS: a build
#                                 stays fast and the renders outlive every rebuild.
#
# `conflict.event_id` resolves through (source_store, source_row_id) into OUR event.id,
# so `event` and `conflict` are always rebuilt together — never one alone.
#
# Upstream stores are only ever opened mode=ro by the importers; nothing here touches them.
#
# THE BUILD NEVER WORKS ON THE FILE THAT IS BEING SERVED (2026-11-13, W-29). Everything
# below is written into "$DB.next"; "$DB" is replaced in the very last step, by one `mv`,
# and only after the new file validated. A build that fails anywhere before that leaves
# "$DB", its sidecars and its state file exactly as they were — yesterday's read model
# keeps serving. Before this, the script removed "$DB" first: the API had no file for two
# minutes, and a build that died at the email step left a brief-less file whose next
# rebuild exported that emptiness over the saved briefs (it fired twice on scratch copies).
#
# NOTHING HERE REACHES THE NETWORK (2026-11-14, W-32). Until then step 4 fetched mail from
# Gmail into the file being built: ~120 of a build's ~140 s, one `gmail get` subprocess per
# message, and a dead token failed the whole rebuild. The fetch is now its own job
# (`import_email_cache.py fetch`, deploy/lifeos-email.timer) writing its own file,
# `email.db`, which is never rebuilt; step 4 only copies from it. So this script reads no
# credential, a mail outage cannot fail a build, and the whole build is a few seconds
# (measured 2026-11-14: 7.9 s for the three local importers over 54,448 rows).
# `LIFEOS_EMAIL_CACHE` names another cache file — scratch builds use it to test the copy.
# The flag names differ per importer because they were written by different agents.
set -euo pipefail
cd "$(dirname "$0")"

DB="${1:-lifeos.db}"
NEXT="$DB.next"
EMAIL_CACHE="${LIFEOS_EMAIL_CACHE:-email.db}"

# One state file PER DATABASE. `lifeos.db` keeps the name it always had; any other path
# (every agent's `.verify_*.db`) gets its own, so a scratch build can never read or
# replace the live app's saved briefs and dismissals.
if [ "$(basename "$DB")" = "lifeos.db" ]; then
    STATE="$(dirname "$DB")/.lifeos.state.json"
else
    STATE="$DB.state.json"
fi

# Two builds of the same path must not interleave: both would write "$NEXT".
# `LIFEOS_BUILD_LOCK_WAIT=<seconds>` (W-35, 2026-11-14) is how long to wait for the other
# build before giving up: 0 (the default) is the old immediate exit 7, which is what a
# refresh tick wants -- a skipped tick is cheap, the next one is 15 minutes away. The
# nightly unit sets 300 so a tick that happens to be running at 05:30 delays the morning
# run by seconds instead of making it skip (a build is ~12 s).
LOCK_WAIT="${LIFEOS_BUILD_LOCK_WAIT:-0}"
case "$LOCK_WAIT" in
    ''|*[!0-9]*) echo "!! build.sh: LIFEOS_BUILD_LOCK_WAIT must be a whole number of seconds, got '$LOCK_WAIT' -- nothing was written" >&2; exit 2 ;;
esac
exec 9>"$DB.lock"
if ! flock -w "$LOCK_WAIT" 9; then
    echo "!! build.sh: another build of $DB is already running (lock $DB.lock; waited ${LOCK_WAIT}s, LIFEOS_BUILD_LOCK_WAIT) — nothing was written" >&2
    exit 7
fi

# The SWAP lock is a different file with a different job (W-34, 2026-11-14): `<db>.lock` above
# is build-vs-build; `<db>.swap.lock` is build-vs-WRITER (POST /dismiss, POST /listen,
# brief.py). It is created here, before any work, so a directory that cannot hold it fails
# the build at once and loudly -- a lock that could not be made must never be skipped.
SWAP_LOCK="$DB.swap.lock"
if ! : >>"$SWAP_LOCK"; then
    echo "!! build.sh: cannot create the swap lock $SWAP_LOCK -- nothing was written; writers could not be kept out of the swap" >&2
    exit 8
fi
exec 8>>"$SWAP_LOCK"

# (Which Gmail profile is used, and the pin that makes an unattended fetch safe, moved
# with the fetch: `token_for()` in import_email_cache.py, README §8.)

# -----------------------------------------------------------------------------
# App-written state survives the rebuild. Read this before changing anything here.
#
# `lifeos.db` is disposable; what the USER and this layer wrote into it is not. Five
# kinds of fact live in tables that the importers never repopulate:
#   brief            — the nightly briefs (published and failed attempts alike)
#   listen_history   — what the user actually consumed
#   conflict.ignored_at / resolved_at — dismissals and resolutions, written by POST /dismiss
#   ingest_run WHERE source='lifeos' — this layer's record of its own runs; without it
#                      /infra answers "not reported" for a generator that has published (W-28)
#   event.ignored_at — event dismissals, written by POST /dismiss (W-34)
#   (and by extension anything a future screen writes back)
# They are read from "$DB" AFTER the importers have finished — not before — so a
# dismissal made during the two-minute email fetch is carried too.
#
# Dismissals are keyed by `dedupe_key` (`conflict.dedupe_key` and `event.dedupe_key`, the
# row's SUBJECT -- both globally UNIQUE), NOT by
# `conflict.id` and no longer by `upstream_row_id`. Our `id` is assigned in build order;
# the upstream row id is the detector's latest re-raise and changes every two hours. A
# dismissal stored against either is a dismissal stored against a row number.
#
# The state file is the durable record if "$DB" itself is ever lost. It is replaced
# only after a successful swap. It contains personal text (brief bodies), so it is
# gitignored and lives only on this disk.

# Briefs, listens and run rows are never deleted by anything. So a "$DB" holding FEWER
# of them than its own state file is not a quiet day, it is a damaged or half-built
# file, and exporting from it would erase the difference for good. Refuse here, before
# a single network call.
python3 - "$DB" "$STATE" <<'PY'
import json, pathlib, sqlite3, sys
db, state = sys.argv[1], sys.argv[2]
if not (pathlib.Path(db).exists() and pathlib.Path(state).exists()):
    raise SystemExit(0)
saved = json.loads(pathlib.Path(state).read_text())
try:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    have = {
        "brief": con.execute("SELECT COUNT(*) FROM brief").fetchone()[0],
        "listen_history": con.execute("SELECT COUNT(*) FROM listen_history").fetchone()[0],
        "own_runs": con.execute("SELECT COUNT(*) FROM ingest_run WHERE source='lifeos'").fetchone()[0],
    }
except sqlite3.Error as exc:
    raise SystemExit(f"!! build.sh: refusing to rebuild — {db} exists but cannot be read ({exc}); "
                     f"if it is beyond repair, move it away and {state} becomes the source "
                     "(nothing was written)")
short = [f"{k} {have[k]} < {len(saved.get(k, []))}" for k in have if have[k] < len(saved.get(k, []))]
if short:
    raise SystemExit(f"!! build.sh: refusing to rebuild — {db} holds fewer rows than its state file "
                     f"{state} ({'; '.join(short)}). These rows are never deleted, so the file is "
                     f"damaged or half-built: move it away and the state file becomes the source "
                     "(nothing was written)")
PY

cleanup() { rm -f "$NEXT" "$NEXT-wal" "$NEXT-shm" "$STATE.tmp"; }
trap cleanup EXIT
cleanup    # a killed earlier run may have left these behind

echo "==> applying schema.sql to $NEXT (the served file is not touched until the swap)"
python3 - "$NEXT" <<'PY'
import sqlite3, sys
db = sys.argv[1]
sqlite3.connect(db).executescript(open('schema.sql').read())
print(f"    {db} created")
PY

echo "==> 1/5 events"   && python3 import_events.py         --target "$NEXT"
echo "==> 2/5 sms"      && python3 import_sms.py            --db "$NEXT"
echo "==> 3/5 notifs"   && python3 import_notifications.py  --db "$NEXT"

# Step 4 is a LOCAL copy from the mail cache — no network, no credential (see the header).
# Three outcomes, and none of them is a silent one:
#   * the cache is there and fresh        -> its mail is copied, under ids that never change;
#   * the cache is there but the fetch has been failing for more than twice its period
#                                          -> the mail it has is copied AND the email feed
#                                             is marked dead, with the last good stamp;
#   * there is no cache file              -> the build finishes without mail and the email
#                                             feed is marked dead ("not fetched", not "quiet").
# A database error in the copy still stops the build (exit 5): nothing is swapped.
echo "==> 4/5 email   (local copy from $EMAIL_CACHE — no network)"
python3 import_email_cache.py copy --db "$NEXT" --cache "$EMAIL_CACHE"

# Step 5 reads the vault's finished debrief files (read-only, local, no network) and is the one
# step that is allowed to FAIL without failing the build (W-45): a debrief is a surface the owner
# wants, not evidence the rest of the read model depends on, and an unmounted vault or a file that
# confuses the parser must not take the 15-minute refresh down with it. So a non-zero exit is
# caught here, reported, and turned into a `dead` `debriefs` feed plus a failed run row by the
# importer's own fallback -- never a silent skip. `LIFEOS_VAULT` points a scratch build at
# another vault directory.
echo "==> 5/5 debriefs (read-only copy of the vault's finished debriefs; a failure here does not fail the build)"
python3 import_debriefs.py --db "$NEXT" || {
    rc=$?
    echo "    WARNING: import_debriefs.py exited $rc -- the debriefs feed is marked dead; the build continues" >&2
    python3 import_debriefs.py --db "$NEXT" --mark-failed "importer exited $rc" \
        || echo "    WARNING: could not even mark the debriefs feed dead" >&2
}

# From here to the end of the swap NOTHING may write into "$DB": a dismissal, a listen or a
# brief landing between the state read below and the `mv` would go into the old file and be
# lost with it (the "residual" this script used to state, now closed -- see the swap section).
# Writers hold this lock SHARED while their connection is open and give up after 15 s with a
# refusal (API 503, brief.py exit 4), so waiting here is short; if it cannot be had in 30 s
# the build stops BEFORE reading anything, and the served file is untouched.
echo "==> taking the swap lock ($SWAP_LOCK)"
if ! flock -w 30 8; then
    echo "!! build.sh: could not take $SWAP_LOCK in 30 s (a writer is holding it) -- nothing was swapped" >&2
    exit 8
fi

echo "==> reading app-written state from the build being replaced"
python3 - "$DB" "$STATE" <<'PY'
import json, pathlib, shutil, sqlite3, sys
db, state = sys.argv[1], sys.argv[2]
tmp = state + ".tmp"
if not pathlib.Path(db).exists():
    if pathlib.Path(state).exists():
        shutil.copyfile(state, tmp)
        print(f"    no previous build; {state} is the source")
    else:
        print("    no previous build and no state file; starting from empty")
    raise SystemExit(0)
# Plain mode=ro, NOT immutable: a dismissal still sitting in the WAL must be seen.
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
def rows(sql):
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]
out = {
    "brief": rows("SELECT * FROM brief ORDER BY id"),
    "listen_history": rows("SELECT * FROM listen_history ORDER BY id"),
    "conflict_state": rows(
        "SELECT dedupe_key, upstream_row_id, kind, ignored_at, resolved_at, resolution"
        "  FROM conflict WHERE ignored_at IS NOT NULL OR resolved_at IS NOT NULL"),
    # Event dismissals (W-34): keyed by the event's SUBJECT (`dedupe_key`, globally UNIQUE),
    # never by `id`. Until 2026-11-14 nothing carried them, so a dismissed notification came
    # back with the next build.
    "event_state": rows(
        "SELECT dedupe_key, ignored_at FROM event WHERE ignored_at IS NOT NULL"),
    "own_runs": rows("SELECT * FROM ingest_run WHERE source='lifeos' ORDER BY id"),
}

# A carried dismissal that matched no row in the build it was applied to is NOT in the
# export above (the export only sees rows that exist). Without this merge it survived one
# rebuild and was lost on the next (W-29 measured it). So: a previous-state entry whose
# subject is absent from the build being replaced is carried forward unchanged, for as long
# as it takes the evidence to come back. An entry whose subject IS present is dropped here
# on purpose -- the database is then the authority, and a dismissal the user has since
# restored must not be resurrected from a stale file.
carried = {"event_state": 0, "conflict_state": 0}
prev = {}
if pathlib.Path(state).exists():
    prev = json.loads(pathlib.Path(state).read_text())
def present(sql, arg):
    return con.execute(sql, (arg,)).fetchone() is not None
for r in prev.get("event_state", []):
    key = r.get("dedupe_key")
    if key and not present("SELECT 1 FROM event WHERE dedupe_key=?", key):
        out["event_state"].append(r)
        carried["event_state"] += 1
for r in prev.get("conflict_state", []):
    if r.get("dedupe_key"):
        sql, arg = "SELECT 1 FROM conflict WHERE dedupe_key=?", r["dedupe_key"]
    else:   # written before 2026-11-13: only the upstream row id was kept
        sql, arg = "SELECT 1 FROM conflict WHERE upstream_row_id=?", r.get("upstream_row_id")
    if not present(sql, arg):
        out["conflict_state"].append(r)
        carried["conflict_state"] += 1
pathlib.Path(tmp).write_text(json.dumps(out, indent=1))
print(f"    brief={len(out['brief'])} listen={len(out['listen_history'])}"
      f" dismiss/resolved={len(out['conflict_state'])} event_dismissed={len(out['event_state'])}"
      f" own_runs={len(out['own_runs'])}"
      f" (carried over unmatched: events={carried['event_state']} conflicts={carried['conflict_state']})")
PY

echo "==> restoring app-written state into the new build"
python3 - "$NEXT" "$STATE.tmp" <<'PY'
import json, pathlib, sqlite3, sys
db, state = sys.argv[1], sys.argv[2]
if not pathlib.Path(state).exists():
    print("    no state to restore (first build, or the state file was removed)")
    raise SystemExit(0)
data = json.loads(pathlib.Path(state).read_text())
con = sqlite3.connect(db)
def columns(table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
def restore(table, key=None, drop=()):
    cols = columns(table) - set(drop)
    rows = data.get(key or table, [])
    unknown = {k for r in rows for k in r} - cols - set(drop)
    if unknown:
        # Loud, not silent: a column that vanished between schema revisions means part of
        # the user's history had nowhere to go, and that must be visible at build time.
        print(f"    WARNING {table}: dropping keys with no column in this schema: {sorted(unknown)}")
    n = 0
    for r in rows:
        keep = {k: v for k, v in r.items() if k in cols}
        con.execute(f"INSERT OR REPLACE INTO {table} ({','.join(keep)}) "
                    f"VALUES ({','.join('?' * len(keep))})", list(keep.values()))
        n += 1
    return n
briefs = restore("brief")
# A state file written before 2026-11-04 carries brief rows whose word_count came from the old
# GENERATED column that counted SPACES (schema.sql explains the defect: 349 stored beside a
# 366-word body). Restoring it verbatim would launder a known-wrong number into a schema that no
# longer derives it, so it is recomputed here from the body that was written. Counted and
# reported, because a silent repair of someone's visible data is its own kind of lie.
recomputed = 0
for brief_id, body, stored in con.execute("SELECT id, body, word_count FROM brief").fetchall():
    want = len((body or "").split())
    if stored != want:
        con.execute("UPDATE brief SET word_count=? WHERE id=?", (want, brief_id))
        recomputed += 1
if recomputed:
    print(f"    word_count recomputed on {recomputed} restored brief row(s) — state file "
          "predates the space-counting-column fix")
listens = restore("listen_history")
# This layer's own run log. Restored WITHOUT `id`: the importers have already taken
# ids 1..n in this file, and INSERT OR REPLACE on a carried id would overwrite an
# importer's own run row. `connection_id` is a surrogate of the previous build, so it
# does not travel either (brief.py never sets it). A state file written before
# 2026-11-13 has no such key, and then nothing is restored.
own_runs = restore("ingest_run", key="own_runs", drop=("id", "connection_id"))
# Dismissals and resolutions travel on the conflict's SUBJECT key (`dedupe_key`), then
# land on whatever our own id that subject has in this build. Since 2026-11-13 a conflict
# row is one subject, and its upstream row id is the LATEST re-raise — it changes every
# detector run — so the subject is the only identity that lets a dismissal outlive the
# next run. A state file written before that has no `dedupe_key`; its entries fall back
# to the upstream row id, which matches nothing once the detector has run again.
applied = lost = 0
for r in data.get("conflict_state", []):
    if r.get("dedupe_key"):
        where, key = "dedupe_key=?", r["dedupe_key"]
    else:
        where, key = "upstream_row_id=?", r["upstream_row_id"]
    cur = con.execute(
        f"UPDATE conflict SET ignored_at=?, resolved_at=?, resolution=? WHERE {where}",
        (r["ignored_at"], r["resolved_at"], r["resolution"], key))
    applied += cur.rowcount
    lost += 1 - cur.rowcount
# Event dismissals, same rule: land on whatever id this subject has in THIS build.
ev_applied = ev_lost = 0
for r in data.get("event_state", []):
    cur = con.execute("UPDATE event SET ignored_at=? WHERE dedupe_key=?",
                      (r["ignored_at"], r["dedupe_key"]))
    ev_applied += cur.rowcount
    ev_lost += 1 - cur.rowcount
con.commit()
per_day = con.execute("SELECT brief_date, COUNT(*) FROM brief GROUP BY 1 HAVING COUNT(*) > 1").fetchall()
print(f"    brief={briefs} listen={listens} dismiss/resolved applied={applied}"
      f" event dismissals applied={ev_applied} own_runs={own_runs}")
if lost or ev_lost:
    print(f"    WARNING: {lost} conflict and {ev_lost} event dismissal(s) match no row in this "
          "build — the evidence is not (yet) upstream; each is kept in the state file, not "
          "dropped, and is tried again on every build.")
if per_day:
    raise SystemExit(f"    brief_day_uniq violated after restore: {per_day}")
PY

echo "==> stamping build provenance"
# Which schema revision produced this file. Without this, a DB built from an older
# schema.sql serves the old view shapes and still looks healthy — that happened on
# 2026-11-03 and was only discoverable by PRAGMA-ing it by hand.
python3 - "$NEXT" <<'PY'
import datetime, hashlib, pathlib, sqlite3, sys
db = sys.argv[1]
sha = hashlib.sha256(pathlib.Path('schema.sql').read_bytes()).hexdigest()
con = sqlite3.connect(db)
con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT")
for key, val in (("schema_sha256", sha),
                 ("built_at", datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))):
    con.execute("INSERT INTO meta(key,value) VALUES(?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))
con.commit()
print(f"    schema_sha256={sha[:16]}…")
PY

echo "==> validator"
python3 validate_schema.py > /dev/null && echo "    schema checks passed"

# -----------------------------------------------------------------------------
# The swap. The ORDER is the mechanism, not a preference. Measured 2026-11-13 on
# synthetic files (.agents/piv/build-beside-swap/swap_probe.py): a plain `mv` of a new
# file over one whose old `-wal` still holds frames leaves the read path fine
# (mode=ro&immutable=1) and the WRITE path broken — mode=rw raises "database disk image
# is malformed", and mode=rw is what POST /dismiss opens. So: both files are
# checkpointed down to an empty WAL, the new one is moved over the old, and the old
# sidecars are removed in the same breath. `mv` rather than a copy in place because a
# reader that opened the old file before the swap keeps a consistent old snapshot.
# Nothing can land in the gap between the checkpoint and the `mv` any more (W-34): the
# whole stretch from the state read to the post-swap check runs under `<db>.swap.lock`,
# held EXCLUSIVELY here (fd 8, taken before the state was read). POST /dismiss, POST /listen
# and brief.py take the same file SHARED before they open a write connection and release it
# after closing, so a writer is either finished before the state read -- and its row is in
# the export -- or waits for the swap and then opens the NEW file. A writer that cannot get
# the lock within 15 s writes nothing and fails (503 / exit 4). A write handle opened
# before a swap would point at the replaced file, which is why they open after the lock.
# The post-swap check still proves the write path opens on what was swapped in.
echo "==> swapping the new build in"
python3 - "$DB" "$NEXT" <<'PY'
import os, pathlib, sqlite3, sys, time
db, nxt = sys.argv[1], sys.argv[2]

def checkpoint(path):
    """TRUNCATE-checkpoint `path` and close; retry while a writer holds it (up to 30 s)."""
    deadline = time.monotonic() + 30
    while True:
        con = sqlite3.connect(path, timeout=5.0)
        try:
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            con.close()
        if not busy:
            return
        if time.monotonic() > deadline:
            raise SystemExit(f"!! build.sh: {path} stayed busy for 30 s — not swapping; "
                             "the served file is untouched")
        time.sleep(1)

con = sqlite3.connect(f"file:{nxt}?mode=ro", uri=True)
verdict = con.execute("PRAGMA integrity_check").fetchone()[0]
con.close()
if verdict != "ok":
    raise SystemExit(f"!! build.sh: integrity_check on {nxt} said {verdict!r} — not swapping; "
                     "the served file is untouched")
checkpoint(nxt)
for suffix in ("-wal", "-shm"):
    pathlib.Path(nxt + suffix).unlink(missing_ok=True)
if pathlib.Path(db).exists():
    checkpoint(db)
os.replace(nxt, db)
for suffix in ("-wal", "-shm"):
    pathlib.Path(db + suffix).unlink(missing_ok=True)

# The write path must open on what was just swapped in (the probe's failure mode).
con = sqlite3.connect(f"file:{db}?mode=rw", uri=True)
verdict = con.execute("PRAGMA quick_check").fetchone()[0]
con.close()
if verdict != "ok":
    raise SystemExit(f"!! build.sh: {db} was swapped in but its write path reports {verdict!r}")
print(f"    {db} replaced; write path opens; quick_check ok")
PY
if [ -f "$STATE.tmp" ]; then
    mv -f "$STATE.tmp" "$STATE"
    echo "    state file $STATE updated"
fi
flock -u 8    # writers may proceed; the new file and its state file are both in place

echo "==> contents"
python3 - "$DB" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
for label, sql in [
    ("event by source",      "SELECT source||'/'||source_store, COUNT(*) FROM event GROUP BY 1 ORDER BY 2 DESC"),
    ("attention bands",      "SELECT attention_band, COUNT(*) FROM event GROUP BY 1 ORDER BY 2 DESC"),
    ("time_basis",           "SELECT time_basis, COUNT(*) FROM event GROUP BY 1 ORDER BY 2 DESC"),
    ("direction",            "SELECT direction, COUNT(*) FROM event GROUP BY 1 ORDER BY 2 DESC"),
    ("all_day",              "SELECT 'all_day=1', COUNT(*) FROM event WHERE all_day=1"),
    ("connection scope",     "SELECT scope, COUNT(*) FROM connection GROUP BY 1"),
    ("other tables",         "SELECT 'conflict', COUNT(*) FROM conflict UNION ALL SELECT 'person', COUNT(*) FROM person UNION ALL SELECT 'source_health', COUNT(*) FROM source_health UNION ALL SELECT 'ingest_run', COUNT(*) FROM ingest_run UNION ALL SELECT 'debrief', COUNT(*) FROM debrief"),
    ("views",                "SELECT 'v_inbox', COUNT(*) FROM v_inbox UNION ALL SELECT 'v_timeline', COUNT(*) FROM v_timeline UNION ALL SELECT 'v_crossref', COUNT(*) FROM v_crossref"),
    ("build meta",           "SELECT key, substr(value,1,24) FROM meta ORDER BY key"),
]:
    print(f"  {label}:")
    for k, v in con.execute(sql):
        print(f"    {k}: {v}")
PY
