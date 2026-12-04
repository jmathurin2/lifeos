"""Event ids: one place that says where each store's rows live (W-33).

`event.id` used to be assigned in insertion order, so one new upstream row renumbered every
row imported after it, and a client holding an id across a rebuild named a different row.
Now an id is a function of where the row came from:

    event.id = BASE[source_store] + source_row_id

`source_row_id` is an integer, unique within its store (measured 2026-11-14: max 220,973
events · 80,340 sms · 11,899 funnel), so the ranges cannot meet and every id stays far below
2**53 (JSON numbers in the API and the client stay exact).

Mail has no upstream store. Its id is `BASE['gmail'] + <row id in readmodel/email.db>`
(import_email_cache.py); the cache is never rebuilt, so that id is stable too.

`schema.sql` repeats these numbers inside a CHECK (SQL cannot import Python);
validate_schema.py proves the two agree by inserting a row built from this table for every
store, and an off-by-one row for each, so a change here that is not made there fails.
"""
from __future__ import annotations

BASE: dict[str, int] = {
    "events": 0,
    "sms": 1_000_000_000,
    "funnel": 2_000_000_000,
    "gmail": 3_000_000_000,
}

EMAIL_ID_BASE: int = BASE["gmail"]


def event_id(source_store: str, source_row_id: int) -> int:
    """The id of the read-model row for `source_row_id` in `source_store`.

    Raises rather than guess: an unknown store, a gmail row (no upstream row to point at —
    use EMAIL_ID_BASE + the cache id), or a non-integer / non-positive row id would produce
    an id the schema's CHECK refuses, and refusing here names the cause.
    """
    if source_store not in BASE or source_store == "gmail":
        raise ValueError(f"no upstream row id for source_store {source_store!r}")
    if isinstance(source_row_id, bool) or not isinstance(source_row_id, int) or source_row_id < 1:
        raise ValueError(f"source_row_id must be a positive integer, got {source_row_id!r}")
    return BASE[source_store] + source_row_id
