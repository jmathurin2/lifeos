#!/usr/bin/env python3
"""Weather snapshot for the overlay's Weather module.

This is the ONE inbound network source in a project that is otherwise a read-only overlay
(AGENTS.md: "not a new ingestion pipeline"). It exists because the source was measured as
absent on 2026-11-04 — 14 funnel rows *mention* weather but
are chat notifications, no fetcher runs on the box, and open-meteo answers 200 from here.

Location is not guessed. It comes from LIFEOS_LAT/LIFEOS_LON in ~/.config/lifeos/env,
supplied by the user (St. Paul, Minnesota). With those unset the collector refuses and
writes nothing: a temperature over a coordinate nobody declared is a fabricated fact.

Clock contract (docs/16 §4): the fetch asks open-meteo with timezone=UTC, so
`current.time` is UTC wall clock and is stored with time_basis='utc'. `fetched_at_utc` is
a separate clock — when WE asked — and the two are never sorted as one series.
"""
import json
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone

ENDPOINT = "https://api.open-meteo.com/v1/forecast"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "weather.db")

# WMO 4671 interpretation codes, the subset open-meteo reports for this latitude.
WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "freezing fog", 51: "light drizzle", 53: "drizzle",
    55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain",
    67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "light showers", 81: "showers", 82: "heavy showers",
    85: "snow showers", 86: "snow showers", 95: "thunderstorm",
    96: "thunderstorm with hail", 99: "thunderstorm with hail",
}

#: Canonical fixed-width UTC, the same GLOB every `_utc` column in `schema.sql` uses. String
#: order is chronological order, and a client may parse it. open-meteo returns MINUTE
#: precision (`2026-11-04T22:30`); the first build stored that as `2026-11-04T22:30Z`,
#: which is not canonical and would be rejected by the API's stamp guard. Normalise before
#: writing, and let the table refuse a re-insert (AGENTS.md rule 1: fix the definition).
_UTC_GLOB = ("GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
             "T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS weather (
  occurred_at_utc   TEXT NOT NULL    -- the instant the observation describes
                      CHECK (occurred_at_utc {_UTC_GLOB}),
  time_basis        TEXT NOT NULL CHECK (time_basis IN ('utc')),
  tz_offset_minutes INTEGER NOT NULL CHECK (tz_offset_minutes = 0),
  temperature_c     REAL NOT NULL,
  weather_code      INTEGER NOT NULL CHECK (weather_code BETWEEN 0 AND 99),
  summary           TEXT NOT NULL CHECK (length(summary) > 0),
  is_day            INTEGER NOT NULL CHECK (is_day IN (0, 1)),
  source            TEXT NOT NULL CHECK (source = 'open-meteo'),
  fetched_at_utc    TEXT NOT NULL    -- our own clock: when we asked. NOT sortable with
                      CHECK (fetched_at_utc {_UTC_GLOB}),  -- occurred_at_utc (rule 2).
  PRIMARY KEY (occurred_at_utc, fetched_at_utc)
) STRICT;
"""


def canonical(stamp: str) -> str:
    """`2026-11-04T22:30` / `2026-11-04 22:30:00` / `...Z` -> `2026-11-04T22:30:00Z`.

    A minute-precision instant is not truncated to a different instant: the seconds are
    filled with `:00`. Raising is correct here — an unparseable stamp must not be written
    as a plausible one.
    """
    text = (stamp or "").strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1]
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def migrate(con: sqlite3.Connection) -> None:
    """Bring an older `weather` table under the canonical CHECKs, keeping its rows.

    The first build created the table without `STRICT`/GLOB, so `CREATE TABLE IF NOT
    EXISTS` would leave the weak definition in place forever. A snapshot is disposable,
    but silently dropping it is not necessary: rebuild the table and normalise each stamp
    on the way in. No-op on a table that already carries the constraint.
    """
    ddl = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='weather'"
    ).fetchone()
    if ddl is None or "STRICT" in (ddl[0] or ""):
        return
    rows = con.execute("SELECT * FROM weather").fetchall()
    con.execute("ALTER TABLE weather RENAME TO weather_precanon")
    con.executescript(SCHEMA)
    for row in rows:
        row = list(row)
        row[0] = canonical(row[0])
        row[8] = canonical(row[8])
        con.execute("INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?,?,?,?,?)", row)
    con.execute("DROP TABLE weather_precanon")


def fetch(lat, lon):
    url = (f"{ENDPOINT}?latitude={lat}&longitude={lon}&timezone=UTC"
           "&current=temperature_2m,weather_code,is_day")
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.load(r)


def main():
    lat = os.environ.get("LIFEOS_LAT")
    lon = os.environ.get("LIFEOS_LON")
    if not lat or not lon:
        # Deliberate refusal: the number a module would display needs a declared place.
        print("LIFEOS_LAT/LIFEOS_LON unset — refusing to fetch weather for an "
              "undeclared location", file=sys.stderr)
        return 2
    data = fetch(lat, lon)
    cur = data.get("current") or {}
    # open-meteo answers MINUTE precision; store canonical seconds (see SCHEMA).
    stamp = canonical(cur.get("time") or "")
    code = int(cur.get("weather_code", -1))
    row = (stamp, "utc", 0, float(cur["temperature_2m"]), code,
           WMO.get(code, f"wmo {code}"), int(cur.get("is_day", 0)), "open-meteo",
           datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    migrate(con)
    # Both sides are canonical fixed-width UTC, so string compare is chronological.
    con.execute("DELETE FROM weather WHERE fetched_at_utc < "
                "strftime('%Y-%m-%dT%H:%M:%SZ','now','-3 days')")
    con.execute("INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?,?,?,?,?)", row)
    con.commit()
    con.close()
    print(f"wrote {DB}: {row[0]} {row[3]}C {row[5]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
