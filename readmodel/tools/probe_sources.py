#!/usr/bin/env python3
"""probe_sources.py — read-only profiler for the lifeos upstream stores.

Prints AGGREGATES AND STRUCTURE ONLY: row counts, distinct values, min/max
timestamps, null rates, top-N grouping keys as hashes. It never prints message
bodies, notification text, calendar titles, contact names or phone numbers.
See docs/15-source-field-mapping.md for how to read the output.

Safety rules enforced here (AGENTS.md rule 1 & 2):
  * Every connection is opened read-only. Nothing is ever written upstream.
  * ``funnel.db`` and Hermes ``state.db`` need ``immutable=1`` (WAL sidecar).
  * Text-shaped columns are only ever measured (length, hash), never echoed.

Usage:
    python3 readmodel/tools/probe_sources.py            # all stores
    python3 readmodel/tools/probe_sources.py --store events
    python3 readmodel/tools/probe_sources.py --json     # machine-readable

Exit code 0 = probe ran; 1 = a store was missing/unreadable (others still ran).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict

HOME = os.path.expanduser("~")
STORES = {
    "events": os.path.join(HOME, "eventlog", "events.db"),
    "sms": os.path.join(HOME, "sms-sync", "data", "sms.db"),
    "funnel": os.path.join(HOME, "notification-funnel", "data", "funnel.db"),
    "zkr": os.path.join(HOME, ".zkr", "mathurin.db"),
}

# Stores known to fail with plain mode=ro because of a WAL sidecar (AGENTS.md).
# This is NOT a whitelist of who may be read immutably — it is a note on who usually
# needs it. Every store now tries mode=ro first, because immutable=1 cannot see
# uncheckpointed WAL frames and would understate a live collector. events.db belongs
# here too: it is WAL-mode and its sidecars disappear whenever Hermes checkpoints,
# at which point a plain mode=ro open fails outright on a perfectly readable file.
IMMUTABLE = {"funnel", "hermes_state", "events"}

# Phone-ish shapes we may need to *count* but never print.
_PHONE_RE = re.compile(r"\+?\d[\d\- ().]{6,}\d")
_HEX8_RE = re.compile(r"^[0-9a-f]{8}:")
_HEX_RE = re.compile(r"^[0-9a-f]{8,}")


# --------------------------------------------------------------------------
# connection helpers
# --------------------------------------------------------------------------
class ProbeConnection(sqlite3.Connection):
    """sqlite3.Connection rejects arbitrary attributes on instances, so the open
    mode has to live on a subclass. A profile that reports a row count without
    saying *how* the file was opened is reporting an unqualified number."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.open_mode = "ro"
        self.wal_note = None


def connect(name: str, path: str) -> sqlite3.Connection:
    """Open read-only, degrading only as far as AGENTS.md allows.

    mode=ro is tried first for *every* store, because immutable=1 cannot see
    uncheckpointed WAL frames and would quietly undercount a live collector. It is
    relaxed to mode=ro&immutable=1 only when the plain open fails outright — which
    happens to WAL-mode stores whose -shm/-wal were just checkpointed away. Both
    attempts are read-only; a writable handle is never attempted. The mode used is
    recorded on the connection so a report can say whether its counts are complete.
    """
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    last = None
    for mode, uri in (("ro", f"file:{path}?mode=ro"),
                      ("ro_immutable", f"file:{path}?mode=ro&immutable=1")):
        con = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5.0, factory=ProbeConnection)
            con.row_factory = sqlite3.Row
            # Defensive: this connection must never write.
            con.execute("PRAGMA query_only = ON")
            # A WAL store with its sidecars missing does NOT fail in connect(), and
            # `PRAGMA query_only` never touches the file either — both leave a handle
            # that looks open and fails on the first real query. Force one read here,
            # inside the try, or the immutable fallback below is unreachable.
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error as exc:            # noqa: PERF203 - two attempts by design
            last = exc
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            continue
        con.open_mode = mode
        if mode == "ro_immutable":
            con.wal_note = ("immutable=1: uncheckpointed WAL frames are invisible; "
                            "counts may lag the newest transactions")
        return con
    raise last if last else sqlite3.Error(f"cannot open {path}")


def h(value, n: int = 12) -> str:
    """Stable short hash of a sensitive value (thread ids, addresses, names)."""
    return hashlib.sha256(str(value).encode()).hexdigest()[:n]


def mask(value: str) -> str:
    """Shape-only rendering of a phone-like string: '+1555…' style."""
    if value is None:
        return "<null>"
    s = str(value)
    if _PHONE_RE.match(s):
        return "+1555…"
    return f"<{len(s)} chars>"


def scalar(con, sql, params=()):
    try:
        row = con.execute(sql, params).fetchone()
        return row[0] if row is not None else None
    except sqlite3.Error:
        return None


def table_names(con) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def columns(con, table: str) -> list[tuple]:
    return [(r["name"], r["type"], r["notnull"], r["dflt_value"])
            for r in con.execute(f'PRAGMA table_info("{table}")')]


def row_count(con, table: str) -> int:
    return int(scalar(con, f'SELECT COUNT(*) FROM "{table}"') or 0)


# --------------------------------------------------------------------------
# generic per-table structure report
# --------------------------------------------------------------------------
def structure(con, store: str) -> dict:
    out = {"store": store, "tables": {}}
    for t in table_names(con):
        n = row_count(con, t)
        cols = columns(con, t)
        info = {"rows": n, "columns": [c[0] for c in cols], "null_rate": {}}
        if n:
            for cname, _ctype, _nn, _dflt in cols:
                nulls = scalar(con, f'SELECT SUM("{cname}" IS NULL) FROM "{t}"')
                info["null_rate"][cname] = round((nulls or 0) / n, 4)
        # empty tables are a finding (doc 00 calls these out)
        if n == 0:
            info["empty"] = True
        out["tables"][t] = info
    return out


# --------------------------------------------------------------------------
# events.db
# --------------------------------------------------------------------------
def probe_events(con) -> dict:
    out = {}
    out["counts"] = {t: row_count(con, t) for t in table_names(con)}

    out["source_counts"] = [
        dict(r) for r in con.execute(
            "SELECT source, COUNT(*) n FROM events GROUP BY 1 ORDER BY n DESC")
    ]
    out["source_x_kind"] = [
        dict(r) for r in con.execute(
            "SELECT source, kind, COUNT(*) n FROM events GROUP BY 1,2 ORDER BY 1,3 DESC")
    ]
    out["coverage"] = [
        dict(r) for r in con.execute(
            """SELECT source, MIN(occurred_at) occ_min, MAX(occurred_at) occ_max,
                      MIN(recorded_at) rec_min, MAX(recorded_at) rec_max, COUNT(*) n
               FROM events GROUP BY 1 ORDER BY n DESC""")
    ]
    out["null_rates"] = [
        dict(r) for r in con.execute(
            """SELECT source,
                      ROUND(SUM(thread IS NULL)*1.0/COUNT(*),4)      thread_null,
                      ROUND(SUM(text IS NULL)*1.0/COUNT(*),4)        text_null,
                      ROUND(SUM(subject_ids IS NULL)*1.0/COUNT(*),4) subject_null,
                      ROUND(SUM(actor_raw IS NULL)*1.0/COUNT(*),4)   actor_raw_null,
                      ROUND(SUM(meta IS NULL)*1.0/COUNT(*),4)        meta_null,
                      COUNT(*) n
               FROM events GROUP BY 1 ORDER BY n DESC""")
    ]
    # actor resolution: never print the id itself
    out["actor_resolution"] = [
        dict(r) for r in con.execute(
            """SELECT source,
                      CASE WHEN actor_id='unknown' THEN 'unknown'
                           WHEN actor_id LIKE 'unknown:%' THEN 'unknown:<digits>'
                           ELSE 'resolved_person' END cls,
                      COUNT(*) n
               FROM events GROUP BY 1,2 ORDER BY 1,3 DESC""")
    ]
    out["supersedes_confidence"] = [
        dict(r) for r in con.execute(
            """SELECT source, SUM(supersedes IS NOT NULL) superseded,
                      MIN(confidence) cmin, MAX(confidence) cmax,
                      COUNT(DISTINCT confidence) cdistinct
               FROM events GROUP BY 1""")
    ]
    # meta JSON key sets per source (keys only, never values)
    meta_keys = defaultdict(Counter)
    for r in con.execute("SELECT source, meta FROM events WHERE meta IS NOT NULL"):
        try:
            d = json.loads(r["meta"])
            meta_keys[r["source"]]["+".join(sorted(d))] += 1
        except Exception:
            meta_keys[r["source"]]["<unparseable>"] += 1
    out["meta_key_sets"] = {s: dict(c) for s, c in meta_keys.items()}

    # source_ref *shape* per source — digits masked, never a raw ref
    shapes = defaultdict(Counter)
    for r in con.execute("SELECT source, source_ref FROM events"):
        sr = r["source_ref"] or ""
        if ":" in sr:
            prefix = sr.split(":", 1)[0]
            shape = (prefix if not re.fullmatch(r"[0-9a-f]{8,}", prefix)
                     else "<hex8>") + ":<masked>"
        else:
            shape = "<no-colon>"
        shapes[r["source"]][shape] += 1
    out["source_ref_shapes"] = {s: dict(c) for s, c in shapes.items()}

    # conflicts
    out["conflicts"] = {
        "total": row_count(con, "conflicts"),
        "by_kind_severity": [
            dict(r) for r in con.execute(
                """SELECT kind, severity, COUNT(*) n,
                          SUM(event_ids IS NULL) event_ids_null,
                          MIN(found_at) found_min, MAX(found_at) found_max
                   FROM conflicts GROUP BY 1,2 ORDER BY n DESC""")
        ],
        "resolved": dict(con.execute(
            "SELECT SUM(resolved_by IS NOT NULL) resolved, COUNT(*) n FROM conflicts"
        ).fetchone()),
    }

    out["source_health"] = [
        dict(r) for r in con.execute(
            "SELECT source, last_seen, checked_at, visibility, LENGTH(note) note_len "
            "FROM source_health")
    ]
    out["persons"] = dict(con.execute(
        """SELECT COUNT(*) n,
                  SUM(display_name IS NULL) name_null,
                  SUM(role IS NULL) role_null,
                  SUM(numbers IS NULL) numbers_null,
                  SUM(emails IS NULL) emails_null
           FROM persons""").fetchone())
    return out


# --------------------------------------------------------------------------
# sms.db
# --------------------------------------------------------------------------
def probe_sms(con) -> dict:
    out = {}
    out["counts"] = {t: row_count(con, t) for t in table_names(con)}
    out["messages_source"] = [
        dict(r) for r in con.execute(
            "SELECT source, COUNT(*) n FROM messages GROUP BY 1 ORDER BY n DESC")
    ]
    out["direction"] = [
        dict(r) for r in con.execute(
            "SELECT direction, COUNT(*) n FROM messages GROUP BY 1 ORDER BY n DESC")
    ]
    out["coverage"] = dict(con.execute(
        """SELECT MIN(timestamp) ts_min, MAX(timestamp) ts_max,
                  MIN(date_sent) ds_min, MAX(date_sent) ds_max, COUNT(*) n
           FROM messages""").fetchone())
    out["null_rates"] = dict(con.execute(
        """SELECT ROUND(SUM(internal_id IS NULL)*1.0/COUNT(*),4) internal_id,
                  ROUND(SUM(address IS NULL)*1.0/COUNT(*),4)     address,
                  ROUND(SUM(body IS NULL)*1.0/COUNT(*),4)        body,
                  ROUND(SUM(date_sent IS NULL)*1.0/COUNT(*),4)   date_sent,
                  ROUND(SUM(attachments IS NULL)*1.0/COUNT(*),4) attachments,
                  COUNT(*) n
           FROM messages""").fetchone())

    # thread_id shape (masked) — tells you whether the key is a thread or an address
    def tid_shape(t: str) -> str:
        t = t or ""
        if re.fullmatch(r"\d+", t):
            return "<digits>"
        if _HEX8_RE.match(t):
            return "<hex8>:<digits>"
        if _HEX_RE.match(t):
            return "<hex>:…"
        if ":" in t:
            return "<other>:…"
        return "<other>"

    shape_counts = Counter()
    for r in con.execute("SELECT thread_id FROM messages"):
        shape_counts[tid_shape(r["thread_id"])] += 1
    out["thread_id_shapes"] = dict(shape_counts)

    out["source_x_thread_shape"] = [
        dict(r) for r in con.execute(
            "SELECT source, "
            "  CASE WHEN thread_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f]"
            "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]:*' "
            "       THEN '<hex8>:<digits>' ELSE '<other>' END shape, "
            "  COUNT(*) n "
            "FROM messages GROUP BY 1,2 ORDER BY 1,3 DESC")
    ]

    # messages per thread_id — how many messages share a key
    sizes = [r[0] for r in con.execute(
        "SELECT COUNT(*) c FROM messages GROUP BY thread_id")]
    out["thread_grouping"] = {
        "threads": len(sizes),
        "messages": sum(sizes),
        "threads_with_1_msg": sum(1 for c in sizes if c == 1),
        "threads_2_9": sum(1 for c in sizes if 2 <= c <= 9),
        "threads_10_49": sum(1 for c in sizes if 10 <= c <= 49),
        "threads_50_plus": sum(1 for c in sizes if c >= 50),
        "max_messages_in_one_thread": max(sizes) if sizes else 0,
    }
    # top-N threads by size, as hashes (never the real id)
    out["top_threads_hashed"] = [
        {"thread_hash": h(r[0]), "shape": tid_shape(r[0]), "messages": r[1]}
        for r in con.execute(
            "SELECT thread_id, COUNT(*) c FROM messages GROUP BY 1 ORDER BY c DESC LIMIT 10")
    ]
    # distinct addresses per thread — 0 means the thread carries no address
    out["addresses_per_thread"] = [
        dict(r) for r in con.execute(
            """SELECT n, COUNT(*) threads FROM
                 (SELECT thread_id, COUNT(DISTINCT address) n FROM messages GROUP BY 1)
               GROUP BY 1 ORDER BY 1""")
    ]
    out["fk_integrity"] = {
        "messages_without_thread_row": scalar(con,
            "SELECT COUNT(*) FROM messages m LEFT JOIN threads t "
            "ON m.thread_id=t.thread_id WHERE t.thread_id IS NULL"),
        "threads_without_contact": scalar(con,
            "SELECT COUNT(*) FROM threads WHERE contact_id IS NULL"),
    }
    out["sync_state"] = [
        dict(r) for r in con.execute(
            "SELECT source, last_sync_at, total_messages, status, "
            "LENGTH(error_message) err_len FROM sync_state ORDER BY source")
    ]
    out["contacts"] = dict(con.execute(
        """SELECT COUNT(*) n,
                  SUM(name IS NULL) name_null,
                  SUM(canonical_number IS NULL) canonical_null,
                  SUM(relationship_type IS NULL) relationship_null
           FROM contacts""").fetchone())
    out["metadata"] = {r[0]: r[1] for r in con.execute(
        "SELECT key, value FROM metadata WHERE key <> 'schema_version'")}
    return out


# --------------------------------------------------------------------------
# funnel.db
# --------------------------------------------------------------------------
def probe_funnel(con) -> dict:
    out = {}
    out["counts"] = {t: row_count(con, t) for t in table_names(con)}
    out["coverage"] = dict(con.execute(
        """SELECT MIN(posted_at) posted_min, MAX(posted_at) posted_max,
                  MIN(received_at) received_min, MAX(received_at) received_max,
                  COUNT(*) n FROM notifications""").fetchone())
    out["source"] = [dict(r) for r in con.execute(
        "SELECT source, COUNT(*) n FROM notifications GROUP BY 1")]
    out["device_id"] = [dict(r) for r in con.execute(
        "SELECT COALESCE(device_id,'<null>') device, COUNT(*) n "
        "FROM notifications GROUP BY 1")]
    # top-N emitters as package names — package ids are app identities, not PII
    out["top_packages"] = [dict(r) for r in con.execute(
        "SELECT package, COUNT(*) n FROM notifications GROUP BY 1 "
        "ORDER BY n DESC LIMIT 15")]
    out["phase2_columns"] = dict(con.execute(
        """SELECT SUM(tier IS NULL) tier_null,
                  SUM(confidence IS NULL) confidence_null,
                  SUM(decided_at IS NULL) decided_at_null,
                  SUM(pushed IS NULL) pushed_null,
                  SUM(pushed) pushed_true,
                  SUM(is_silent IS NULL) is_silent_null,
                  SUM(is_clearable IS NULL) is_clearable_null,
                  SUM(actions_json IS NULL) actions_json_null,
                  COUNT(*) n
           FROM notifications""").fetchone())
    out["null_rates"] = dict(con.execute(
        """SELECT ROUND(SUM(package IS NULL OR package='')*1.0/COUNT(*),4) package,
                  ROUND(SUM(title IS NULL)*1.0/COUNT(*),4) body_ok,
                  ROUND(SUM(body IS NULL)*1.0/COUNT(*),4)  body_null,
                  ROUND(SUM(posted_at IS NULL)*1.0/COUNT(*),4) posted_null,
                  COUNT(*) n FROM notifications""").fetchone())
    # dedupe_key: length shape + uniqueness (the key itself is a hash, safe to shape-count)
    out["dedupe_key"] = dict(con.execute(
        """SELECT COUNT(*) n, COUNT(DISTINCT dedupe_key) distinct_keys,
                  MIN(LENGTH(dedupe_key)) len_min, MAX(LENGTH(dedupe_key)) len_max
           FROM notifications""").fetchone())
    out["app_name_vs_package"] = dict(con.execute(
        """SELECT COUNT(DISTINCT package) packages,
                  COUNT(DISTINCT app_name) app_names FROM notifications""").fetchone())
    return out


# --------------------------------------------------------------------------
# ~/.zkr/mathurin.db
# --------------------------------------------------------------------------
def probe_zkr(con) -> dict:
    out = {}
    out["counts"] = {t: row_count(con, t) for t in table_names(con)}
    out["sources_kind"] = [
        dict(r) for r in con.execute(
            "SELECT kind, COUNT(*) n FROM sources GROUP BY 1 ORDER BY n DESC")
    ]
    out["coverage"] = dict(con.execute(
        """SELECT MIN(captured_at) cap_min, MAX(captured_at) cap_max,
                  MIN(recorded_at) rec_min, MAX(recorded_at) rec_max,
                  COUNT(*) n FROM sources""").fetchone())
    out["ingestion_key"] = dict(con.execute(
        """SELECT SUM(ingestion_key IS NULL) null_keys,
                  COUNT(DISTINCT ingestion_key) distinct_keys, COUNT(*) n
           FROM sources""").fetchone())
    out["claims"] = [
        dict(r) for r in con.execute(
            "SELECT status, tier, kind, COUNT(*) n FROM claims GROUP BY 1,2,3 "
            "ORDER BY n DESC")
    ]
    out["empty_tables"] = [t for t in table_names(con) if row_count(con, t) == 0]
    # content is never read; only lengths
    out["content_shape"] = dict(con.execute(
        """SELECT ROUND(AVG(LENGTH(content)),1) avg_len,
                  MAX(LENGTH(content)) max_len, COUNT(*) n
           FROM sources""").fetchone())
    return out


PROBES = {
    "events": probe_events,
    "sms": probe_sms,
    "funnel": probe_funnel,
    "zkr": probe_zkr,
}


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------
def _fmt_table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "    (no rows)"
    widths = {c: max(len(c), *(len(str(r.get(c))) for r in rows)) for c in cols}
    head = "  ".join(c.ljust(widths[c]) for c in cols)
    out = ["    " + head, "    " + "-" * len(head)]
    for r in rows:
        out.append("    " + "  ".join(str(r.get(c)).ljust(widths[c]) for c in cols))
    return "\n".join(out)


def report(store: str, data: dict) -> None:
    print(f"\n{'=' * 72}\n{store}.db\n{'=' * 72}")
    for section, payload in data.items():
        print(f"\n-- {section} --")
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            cols = list(payload[0].keys())
            print(_fmt_table(payload, cols))
        elif isinstance(payload, list):
            print("    " + ", ".join(map(str, payload)) or "    (empty)")
        elif isinstance(payload, dict):
            if payload and all(isinstance(v, dict) for v in payload.values()):
                for k, v in payload.items():
                    print(f"    {k}: {v}")
            else:
                for k, v in payload.items():
                    print(f"    {k}: {v}")
        else:
            print(f"    {payload}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", choices=sorted(STORES), action="append",
                    help="probe only this store (repeatable); default: all")
    ap.add_argument("--structure", action="store_true",
                    help="also dump per-table column lists and null rates")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of tables")
    ap.add_argument("--allow-missing", action="store_true",
                    help="exit 0 even if a store is absent")
    args = ap.parse_args(argv)

    wanted = args.store or sorted(STORES)
    result, failed, modes = {}, [], {}
    for name in wanted:
        path = STORES[name]
        try:
            con = connect(name, path)
        except (FileNotFoundError, sqlite3.Error) as exc:
            print(f"!! {name}: cannot open {path}: {exc}", file=sys.stderr)
            failed.append(name)
            continue
        modes[name] = getattr(con, "open_mode", "ro")
        try:
            data = PROBES[name](con)
            if args.structure:
                data["structure"] = structure(con, name)["tables"]
            result[name] = data
        except sqlite3.Error as exc:
            print(f"!! {name}: query error: {exc}", file=sys.stderr)
            failed.append(name)
        finally:
            con.close()

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print("lifeos source probe — aggregates only, no message bodies or names")
        print("(open modes: " + ", ".join(f"{k}={v}" for k, v in sorted(modes.items())) + ")")
        _imm = sorted(k for k, v in modes.items() if v == "ro_immutable")
        if _imm:
            print(" NOTE: " + ", ".join(_imm) + " fell back to immutable=1; uncheckpointed "
                  "WAL frames are invisible there, so those counts may lag the newest writes")
        for name in wanted:
            if name in result:
                report(name, result[name])

    if failed:
        print(f"\n!! failed stores: {', '.join(failed)}", file=sys.stderr)
        return 0 if args.allow_missing else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
