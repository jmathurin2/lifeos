# web/ — the overlay PWA

A dependency-free client for the overlay API described in
[`docs/16-api-contract.md`](../docs/16-api-contract.md). Plain HTML, CSS and ES2020 — **no
framework, no build step, no CDN, no package manager**. It runs over Tailscale, where a CDN may
simply be unreachable, so every byte it needs is served from this directory.

A calm dark-glass mobile-first layout built with clean CSS custom properties and vanilla ES2020 — no third-party assets or external frameworks.

```
web/
├── index.html            the shell: header, <main>, tab bar, sheet, toast
├── tokens.css            every colour, size and space. The only file with literals.
├── app.js                all behaviour. ~1.8k lines, no dependencies.
├── manifest.webmanifest  installable PWA, portrait, #15161A
├── icon-192.png          generated from scratch (no third-party assets)
├── icon-512.png
├── sw.js                 network-first SHELL cache — never an API response (see below)
├── fixture_server.py     stdlib API stand-in + static file server (dev only)
├── check_web.py          headless-browser honesty checks (dev only)
├── baseline_probe.py     measures the rendered UI and diffs web/baseline.json (dev only)
├── baseline.json         the measured UI baseline; only baseline_probe.py writes it
├── sw_probe.py           proves the deployed worker receives an edit (dev only, https)
└── shots/                screenshots from check_web.py --shots (dev only)
```

---

## 1. Run it

```sh
python3 web/fixture_server.py            # profile "live", port 8411
# → open http://127.0.0.1:8411/         (serves both the app and the API)
```

To point the app at a **real** API instead (once `api/main.py` exists):

```sh
python3 web/fixture_server.py --port 8411          # serves only the files
# open http://127.0.0.1:8411/?api=http://127.0.0.1:8410
```

`?api=<origin>` (or `#api=<origin>`) overrides the base URL; with no parameter the app is
same-origin, which is how it should be deployed behind Tailscale Serve. `?tab=timeline|infra|
brief|ask` deep-links a screen, and `?strict` turns on a guard that throws if a naive-time field
ever enters the renderer's allow-list (see §7).

Nothing is persisted outside one in-memory dictionary in the fixture, so **there is no state to
clear between runs**. `Ctrl-C` and start again.

---

## 2. Screens

Two primary tabs (**Today** and **Records**, where Records holds `Queue | Timeline | Ledger | Prep | Infra | Brief` behind one segmented control), full-height **Debrief** and **Proposals** views, a `/ask` placeholder state (`D-4`), and bottom sheets (**Settings**, **Prep**, **Join**, **Discuss**, **Focus lens**). Settings is a **sheet, not a page** — the recovered route tree put it under `(main)/(bottom-sheets)/`.

### Today — latest debrief + what is waiting (W-41, W-46, W-49, W-71, W-73, W-100)

Under the greeting (with its `All pillars` focus lens pill), Today leads with the latest Hermes debrief card (`Morning report` or `Catch-up`, compact index + play control), followed directly by the short waiting list (`/inbox?section=top` rendered by Queue's `queueList` → `queueCard`), the two day-count tiles, and the 4-module horizontal peek deck (`Weather`, `Up next` Calendar, `Mail`, `Meals`). There is no second card renderer, so a waiting row opens on tap, dismisses with the same optimistic one tap and Undo (§3), and the 60 s queue poll refreshes it — there is no second poller.
`dismiss()` re-reads the section afterwards, so a freed slot is refilled by the server's next ranked row; the client never promotes one.

- **"+ N more"** is shown when the payload's `counts.fold_total` is a positive number, and N is that number, never a page length. It calls `openQueue({fold: true})`: Records > Queue, fold open, scrolled to it.
- **The "things waiting on you" tile** is a `button.count--link` with an `aria-label` that says where it goes ("6 things waiting on you. Open the queue."), and opens Records > Queue.
- **An empty list** reads "Nothing needs you right now". The calm form is only for a list we know to be empty: a dead feed, a declared hole, or no `data_notes` at all keep `emptyPanel`'s own louder wording (prefixed with the same sentence where one exists), and a failed fetch is the `NO ANSWER` panel.

### Records → Queue — `/inbox`

The action inbox, backed by `v_inbox` (conflicts first), with `Priority | By pillar` grouping and a single-row 5-pillar filter bar.

Each card renders, in order: `kind` (`CONFLICT` when it is one), `conflict_kind` with
underscores turned back into words, `band`, the `occurred_at_utc`-derived time, the title, the
summary, then `channel` / the `addressable_by` chip / who it is about / `attention_score` as
`rank 0.47`, then the action row.

`addressable_by` is rendered for **all four shapes** the contract says a client must handle
(§3): `{"event_id"}`, `{"channel"}`, `{"source"}`, `{"connection_id"}`. A conflict addressable
only by `connection_id` says so in its chip title, because there is no single row to open — the
read model makes 99/99 `silent_1to1_channel` and 27/27 `stale_source` conflicts addressable that
way.

Ordering is the server's; the client never re-sorts. `next_before` renders a "Load older" button
(keyset pagination, never `OFFSET`).

### Timeline — `/timeline`

Grouped by `hour_bucket`, ordered on `occurred_at_utc`, bounded window (24h / 3d / 7d; default 3
days). Threads show source, `thread_len` and band. Per §3, **`thread_len == 1` gets no group
affordance** — it renders as a plain row, because a thread of one is not a thread.

The hour label is converted from the UTC bucket into the viewer's zone, so the heading and the
times beneath it are in the same timezone.

### Infra — `/infra`

`scope='source'` rows at the top, collectors nested under a `<details>` child list — never a flat
list of 21 (§3). Each tile shows status, rows visible to us, last run, cadence, the coverage
window, a `visibility` badge and the note verbatim. A "Why UNKNOWN is not empty" disclosure
explains the three visibilities and the `time_basis` window shift.

This is the one screen where `time_basis` is mentioned at all (§5), because this is where a
collector's window looking shifted needs explaining.

### Brief — `/brief/latest` (reachable, not a tab)

`status: "not_generated"` renders a **first-run state**: what the brief is, why it does not exist
("upstream designed the brief and never built it"), the `brief_topic` list that is configured,
and a pointer to the queue as the thing it would summarise. It is not a blank card and not a
spinner. A payload with **no** `status` renders a loud defect instead (§3 calls that out as the
failure mode).

It is not a tab on purpose: a brief is read once a day, a queue twenty times (`docs/20`).

### Ask — `/ask` (reachable, not a tab)

A stated placeholder — "NOT IN V1", with an explanation that FTS5 is deferred and that a disabled
input box would suggest a broken feature rather than an absent one. There is no endpoint behind
it, and it does not pretend to call one.

### Settings — bottom sheet

Swipe-down or `Esc` to close, focus trapped while open, scrim. Contains: the read-model heartbeat
from `/health`, newest event age, dismissed-this-session count, the API base, and links to Brief
and Ask. It also states plainly that `occurred_at` is never rendered and that `local_naive` rows
are already corrected — with no badge, because a badge would imply the displayed value is suspect.

---

## 3. The only write: `POST /dismiss`, optimistic, with real undo

`{"kind": "conflict"|"event", "id": N, "restore": false}` → sets `ignored_at`.
`restore: true` clears it. **Both directions are idempotent**, and the response says which
happened (`restored`, `already_ignored`). §3 is explicit that **dismissal is not resolution**.

`kind: "conflict"` matters here: conflicts are 737 of the 904 queue rows, so the affordance is
wired on **conflict cards**, not just events — otherwise the app's only write would be inert on
four fifths of the queue.

1. **Optimistic.** The card is removed and remembered before the request is sent, so the tap
   feels instant on a phone.
2. **Visible undo.** A toast appears with an **Undo** button for 7 seconds, and a persistent
   "N dismissed · Undo dismissal" row stays at the bottom of the queue while anything is
   dismissed. Two ways back, because a 7-second window is not an undo affordance for someone who
   tapped by accident while walking.
3. **Undo is a real write.** It re-POSTs with `restore: true`. The row comes back because the
   *server* put it back, so it survives a reload — asserted. There is no longer any client-side
   pin or "the server still records this" caveat; that text was true when undo could not write and
   would be a lie now.
4. **Honest rollback, both ways.** A failed dismissal puts the card back and says why (`Could not
   dismiss (…)`); a failed *undo* says the item is still hidden on the server rather than leaving
   the two silently disagreeing. A `404` says the row no longer exists; a `501` says this item
   cannot be dismissed yet.
5. **Dismissed ≠ resolved.** Nothing is ever struck through, ticked, or called "handled", "done"
   or "completed" — not in the toast, not in the queue, not after dismissal. A dismissed row simply
   leaves; the only trace is the undo affordance. `resolved_at`/`resolution` are the one real
   engagement signal and the UI never implies otherwise.
6. **No implied learning.** The UI never says the queue will improve, rank better, or learn — the
   rubric has no engagement term, and dismissal is stored, never fed back into ranking.

A one-in-flight-per-key guard on GETs stops a re-fetch started by a dismissal from landing after
an undo and silently re-hiding the row.

**A conflict's timestamp is a detector clock.** `occurred_at_utc` is one column name over two
quantities (§3, §4 rule 5). Measured 2026-11-03 on the live DB, 616 linkable open conflicts: **0**
equal to their linked event's instant, only 6/616 inside a 5–7 h band, **median 77 h, max 210 h**.
So the common case is *days*, not minutes, and conflict cards read **`flagged 3.3d ago`** — never
"happened", never a bare clock with no verb. Event cards keep an unverbed time. No new
`time_basis` is invented: the enum is closed and the clock's role is a property of `kind`.

**Crossref items carry their own instants, and the delta is suppressed at the API.** Every item
carries `related_at_utc` and `meeting_start_at_utc`/`meeting_end_at_utc`, so a row says *when* as
well as "1.1d before". For `name_coincidence`, `minutes_relative` is `null` with
`minutes_relative_suppressed: true` — suppressed at the API, not merely un-rendered here — and the
client **never reconstructs it** from the instants it was given. The instants are facts about the
rows; the delta is an interpretation. Where a delta *is* reported, the client verifies it against
those instants (±1 min, per the contract's `julianday()` note) and marks a row **UNVERIFIED** with
the reason if they disagree, rather than showing a number it cannot check.

**Following the jump to the event.** The only way to get the event's own instant is to re-read that
row, so a conflict addressable by `event_id` gets an **Event time** disclosure that fetches
`GET /event/<id>` on demand — never denormalised onto the conflict, because two copies of one
instant can disagree. It renders the event's clock **bare, with no `flagged`**, beneath the
conflict's detector clock, so the two quantities are always labelled differently. `/event` returns
dismissed rows too, and those are labelled **DISMISSED** (neutral, dotted — never green, never a
tick). A `404` renders the conflict **without** the jump in plain words ("that event no longer
exists, so only the detection time is known"), not as an error state.

**Relative time is one formatter.** `relOf()` serves every duration in the app — `5m`, `18h`,
`3.3d` below a week, `1.3w` up to a year (`28.3w` for the stale-source row). It was briefly two
functions with different breakpoints, so a 210 h gap read `9d ago` on a card and `1.3w` in a
crossref; the week band matters precisely because multi-day detector gaps are the common case.

---

## 4. The four honesty requirements, and how each renders

The contract's §0 is the product: *every screen must distinguish "nothing happened" from "we are
not collecting" from "we collected it but the shape is lossy".* A quiet empty panel is a bug.

### (1) `data_notes` on every screen; partial says why; dead says UNKNOWN

`notesStrip()` renders on **every** screen — Queue, Timeline, Infra, Brief, and the crossref
sheet — from that route's own `data_notes`, which §2 says is computed per route (a route reading
three feeds reports three notes).

It is **collapsed by default**, with the worst status always on the summary line
(`1 not collecting · 4 partial`) and a permanent `UNKNOWN` flag row naming the dead collector.

Collapsing alone was not enough: expanded, the panel still filled the phone (**709px** of 844,
**zero** queue cards visible). So the expanded **list** is capped at `40vh` and scrolls
internally — summary and flag stay fixed above it — and the first queue card always survives.
Measured with the cap: list 338px at 390×844, 227px at 320×568, 320px at 1280×800, each
scrolling its full content (549/633/489px), with card 1 visible at y=606 / y=495 / y=570.
An honesty layer that eats the queue is not honest, it is a wall.

Status is **not** repeated as a pill on every row. One `PARTIAL` pill per screen; the repeats
carry the dashed edge and a lowercase `partial` wordmark, which is the shape the pill was
standing in for. (Measured: five equal-weight pills on the queue read as five alarms.) On
Infra, each card carries **one** marker: the header pill, or the visibility chip when that says
something the pill does not (a `dead` feed whose health row still claims visibility).

The three statuses are distinguished by **shape, not just colour**, so they survive greyscale and
colour-blindness (verified by reading computed styles, not by eye):

| status | left edge | background | chip |
|---|---|---|---|
| `ok` | solid 2px | none | `OK`, no fill, dimmed row |
| `partial` | **dashed** 2px | warning wash | `PARTIAL` + the declared hole in prose |
| `dead` | **dotted** 2px | none | `DEAD` + a hatched **UNKNOWN** wordmark |

Copy on these screens describes **what we know and do not know**, never how it is stored. Column
and table names are kept in the settings sheet ("Field names this screen reads") where they are
useful for reporting a problem and are not clutter. For example the timeline says "Times are shown
on the corrected clock. Older messages were recorded in local wall-clock time and have been
adjusted…" rather than naming `occurred_at_utc`; the brief panel says "Nothing writes a brief yet.
The feature was designed and never built" rather than naming `brief` / `brief_topic`, whose
identifiers now travel in a separate `diagnostic` field that only settings renders.

Missing values never leave a separator stranded in prose. The infra heartbeat used to print
`Read model answered — · newest event 12m old` when the answer time was absent; the sentence is
now built from the clauses that exist (`Read model answered, but without a timestamp · newest
event 12m old · newest at 16:28`), and `stamp()` returns `''` rather than a glyph so a dash can
never travel into a sentence.

Fixture payload that demonstrates it (`GET /inbox`, profile `live`):

```json
"data_notes": [
  {"connection": "sms-sync", "status": "partial",
   "note": "RCS 1:1 threads never arrive. The channel that goes quiet is the one you would most
            want to see, so a lack of messages here is not evidence that there was nothing to see."},
  {"connection": "sms-sync:kdeconnect", "status": "dead",
   "note": "In error since 2026-04-19. Its window is UNKNOWN, not empty."}
]
```

**Missing `data_notes` is a defect, not an all-clear.** If the key is absent the strip becomes a
red "COVERAGE UNKNOWN" panel that says we cannot tell a quiet screen from an uncollected one
(profile `blank`). Contract §2 says the key is always present; its absence means the API is
broken, and rendering that as "nothing to report" would be the exact lie this product exists to
prevent.

### (2) The brief: first run, a real 340-word body, and a rejected row that must not render

Verified against the **live API** (`built_at 2026-11-04T04:22:25Z`, schema
`c0179c0e…5fdc`), not only against fixtures:

- **`window_start_utc: null`** renders a sentence, not a blank: *"First brief — it looks back
  24 hours; cut-off 2026-11-04 03:28 UTC."* A brief covers a **window**, not the open backlog, and
  the first run has no previous window to start from. Null is a real answer here.
- **The body is markdown** (`brief.body`, schema comment). Rendering it as one `textContent` blob
  showed literal `## Waiting on me` headings and destroyed the section structure. It is now
  parsed line-by-line into headings/paragraphs/list items — as **elements, never HTML**, so the
  injection invariant is untouched — because the real generator puts a heading and its prose on
  adjacent lines with no blank line between them.
- **`event_ids`/`conflict_ids` are top-level.** The renderer read `b.provenance?.event_ids`, a path
  no payload has, so a brief citing one event and three conflicts printed **"0 events, 0
  conflicts"** — a fabricated count. Now read from the top-level arrays, and a missing array reads
  "provenance not recorded" rather than 0.
- **`word_count` is the payload's, once.** The client has exactly **one** definition of "words
  in this brief": it prints `b.word_count` and never computes its own. (The column used to be
  GENERATED over spaces and read 349 beside a 366-word body; it is now written by the generator,
  and the live rows agree with `body.split()` exactly — 366/396/403.) The check asserts the
  printed count *agrees with the body it labels* rather than matching a literal, so a future
  drift in either direction is caught; planting a −17 drift turned it red.
- **Coverage admissions are their own elements.** `CAVEAT:` lines are our statements about what we
  could not see, not part of the preceding sentence. Merged into a shared paragraph — which is
  what a naive line-accumulator does — all four survived in the DOM but two were buried
  mid-sentence, so `> p` counting found none of them. Each now renders as `.brief__caveat`.
- **A `failed` brief is never rendered.** §3 is explicit that only `status='published'` is served
  and that a `failed` row "is never rendered" because it failed the generator's own verification.
  Since a client can be handed a rejected row anyway, the renderer filters on the **row's** status,
  not the envelope's, and shows a rejection panel if nothing published remains. Found by the
  planted `leakbrief` fixture, which still failed after the first fix attempt.

**Two clocks, and what this client actually does with them.** The live brief cites three conflicts
(detector clock) and one event (event clock). §4 rule 2 forbids sorting those as one series, so the
client renders the cited ids as **counts only** (`provenance: 1 event, 3 conflicts`) — never as a
row list — and it contains **zero `.sort()` calls** anywhere; ordering is always the server's.
Measured on the live brief: exactly **one** `<time>` on screen (the window cut-off), zero cited-id
rows, `anyListOfCitedRows: false`. The two clocks never meet.

### (2b) `status: "not_generated"` is a real first-run state

Three brief states, and only the third is a card: `not_generated` → first-run panel;
`published` → the brief; **status absent** → "NO STATUS" defect panel quoting §3 at the reader.
See §2 above. Profiles `live`/`empty`/`notgen` serve the first, `live-brief` the second, `blank`
the third.

### (3) `name_coincidence` is visibly not a cross-reference; the view is experimental

`/crossref` renders in the bottom sheet. Every opening carries an **EXPERIMENTAL** banner that
states the measured reality — a typical day yields 0–1 real matches and an empty result is the
usual result, not a fault.

Results are split into two structurally separate groups, with a divider:

- **Cross-references** (`match_basis: "person_time_window"`) — solid accent left edge, full-weight
  title, chip labelled "Cross-reference".
- **Possibly related** (`match_basis: "name_coincidence"`) — *below the divider*, dotted edge,
  hatched background, muted body-weight title, chip labelled "POSSIBLY RELATED", and a standing
  caveat: "Not shown as a connection: nothing here says this message is about the block."
  A "match by name only" tag appears in its meta row.
- A third group catches an **unrecognised** `match_basis` and says it cannot classify it, rather
  than guessing.

Fixture: `GET /crossref?event_id=9102` returns one of each, so the difference is demonstrable:

```json
[{"related_source":"email","shared_person_name":"ALICE","match_basis":"person_time_window",
  "minutes_relative":-1740, …},
 {"related_source":"sms","shared_person_name":"ALICE","match_basis":"name_coincidence",
  "minutes_relative":-1860, …}]
```

The entry point is deliberately narrow: the "Possibly related" button appears only on conflicts
whose `source` is `calendar`, because `/crossref` is keyed on a **calendar** event id. Offering it
on everything produced "no cross-reference" for the common case, which reads as a broken feature
rather than an experimental one. From the Brief screen there is a "Cross-references" button that
opens the sheet on the listing the API offers.

### (4) Never `occurred_at`; `local_naive` shown corrected, no scary badge

**`occurred_at` is not a value this client can touch.** It stopped being a timestamp on
2026-11-03 (§4 rule 6): the read model stores it verbatim from upstream — `2026-10-25`,
`2026-11-03T17:47:59.206000`, `2026-09-27 12:53:00` — with no invented `Z`. So the fixture serves
**no** `occurred_at` / `related_at` at all, and a check walks every payload the app has fetched
(`window.__lifeos_views`) to assert none of those fields ever reaches the client.

**Timestamp naming is guarded on the wire (§4 rule 9).** Every timestamp field must end in `_utc`
unless it is on the contract's enumerated exemption list. That list is **parsed out of
`docs/16` §4(9)** — the contract carries it in a `ts-allowlist:v1` block precisely so it can be
read rather than paraphrased — and never hand-copied. The guard walks every fetched payload, is
required to prove it walked something (threshold scaled to what the profile serves, and the `error`
profile — which serves no contract payload at all — asserts *nothing* was walked rather than
passing vacuously), plants a known offender to prove it can fail, and keeps a harder second list
(`occurred_at`, `opened_at`, `found_at`, `recorded_at`) that must never appear at all.

`utcInstant()` reads only from an allow-list (`occurred_at_utc`, `last_seen`, `thread_last`,
`generated_at`, `meeting_start_at`, …). Both caveats do different jobs: the allow-list stops us
reading a naive field, the payload walk proves the server never sends one. The allow-list is asserted against a
`FORBIDDEN_TIME_FIELDS` blacklist under `?strict`. Every rendered `<time>` carries the UTC value in
its `datetime` attribute — the checker asserts that no instant in the DOM is anything but a
`…Z` value, and separately that no non-`Z` `YYYY-MM-DDTHH:MM:SS` string appears in the body HTML.

A `time_basis: "local_naive"` row gets **no badge**. §5 is explicit that the correction is per-row
and already applied, and that a badge is only useful on `/infra`, where it explains a window that
looks shifted. So the basis is a `title` on the timestamp ("corrected from naive local wall
clock, per row") and prose on the Infra screen. The queue never says `local_naive` anywhere a
user would read it.

Hour buckets, timeline windows and "last 3 days" are all computed and displayed in the viewer's
zone from UTC values.

---

## 5. Empty-state vs UNKNOWN — four treatments, one rule

`emptyPanel()` picks its treatment from `data_notes`, so "nothing here" is never rendered the same
way twice:

| case | class | reads as |
|---|---|---|
| results empty, a feed is **`dead`** | `.empty--unknown` | hatched panel, `WINDOW UNKNOWN`, "Nothing here — and we may not have been looking", naming the dead collector |
| results empty, feeds are **`partial`** | `.empty--partial` | dashed panel, "PARTIAL", each declared hole listed |
| results empty, all feeds `ok` | `.empty--quiet` | calm solid panel: "Every feed for this view reports it was collecting, so this is an observation, not a gap" |
| no `data_notes` at all / no `status` / not JSON | `.empty--broken` | red border, "COVERAGE UNKNOWN" or "NO STATUS"; never a calm empty |

On `/infra` the same distinction is per-tile. `window_start`/`window_end` are `NULL` for a dead
collector, so `windowBlock()` renders a **dotted, hatched block containing the word UNKNOWN and no
digits at all** instead of a window. `rows_visible: 0` is rendered as the word `UNKNOWN` for a
dead feed, with the tooltip "reports rows_visible: 0 with visibility none — that is about our
collector, not about the day". The checker asserts the UNKNOWN block contains **no digits**, so a
future edit cannot quietly put "0 rows" back in it.

A `partial` collector keeps its real, bounded window and says what the hole is. A `full` one
prints the window plainly. Only `full` lets a quiet morning be called quiet.

Network failure and HTTP errors are the loudest state of all ("NO ANSWER", with the reason and a
retry button) — a fetch that never arrived is the strongest form of "we are not collecting".

---

## 6. One-handed use, on a phone

The recovered manifest locks the original client to `screenOrientation="portrait"`, so this is a
phone column at every width: `max-width: 520px`, centred, with a border on desktop. Layout is a
fixed `100dvh` shell with the content scrolling inside it — **measured defect: with `min-height`
the page grew to 2993px and the first queue card started at y=742, below the fold.**

- Tab bar is pinned at the thumb's rest position, 64px + safe-area, three tabs, 44px targets.
- Every action is ≥44px tall. The **Dismiss** button sits at the bottom-right of each card, inside
  the reachable band; the undo toast is pinned above the tab bar.
- `env(safe-area-inset-*)` is honoured for notch and home indicator.
- `prefers-reduced-motion` zeroes the duration tokens.
- No horizontal overflow at 320px, 390px or 1280px wide (asserted).
- The tab bar is **fully opaque** with safe-area padding. It was `rgba(23,24,28,0.94)` +
  backdrop blur, which let scrolled text ghost through (measured 5–8 text nodes painting inside
  the tab band). Verified by **sampling pixels**, not geometry: gap columns inside the band are a
  single uniform `#17181C` with content scrolled behind them, identical to the same columns with
  nothing behind.
- **No text rests half-faded in the scrim above the bar.** An opaque bar was only half the fix: a
  28px scrim is shorter than a line of body copy, so a full line came to rest in the middle of the
  gradient at ~60% strength — legible enough to read as broken. Now `--scrim-h: 72px` (opaque for
  its bottom 40%) **and** the scroll container reserves bar + scrim in both `padding-bottom` and
  `scroll-padding-bottom`, so content ends above the fade rather than inside it. It is a real
  mask, not just empty space: text still crosses the strip (5 nodes on queue, 3 on infra) but its
  maximum luminance there measures **27–39** against 150 for the near-white threshold, where it
  used to be 179–244.
  Measured near-white pixels in the 40px strip above the bar, same rig, before → after:
  queue@top 995→0, queue@mid 463→0, timeline@top 1481→0, infra@top 1880→0, infra@mid 2150→0,
  and 0→0 at the positions where nothing crossed anyway.
- No unexplained indicators. Only Queue badges, and it counts open items; settings says so. (Two
  empty badge spans were painting 18×18 teal dots on Timeline and Infra — an empty span still
  paints its background. Now `hidden` up front plus a `:empty` guard.)

Contrast was measured, not eyeballed: a scripted audit of every text node on all five screens
found **0 nodes below WCAG AA**. Two recovered values needed adjusting to get there, and both are
commented in `tokens.css`:
`#B9B9B9` (UNKNOWN) → `#C9C9C9` (3.6:1 → 10.9:1), and the accent `#0a7ea4` is kept for fills and
edges but a lifted `#4FB3D4` is used wherever the accent is *read* (3.83:1 → ~5.9:1).

---

## 7. `fixture_server.py`

Stdlib only (`http.server`, `ThreadingHTTPServer`). Serves contract-shaped JSON from a synthetic
fixture **and** the static files in this directory, so one command runs the whole app.

Profiles (`--profile`):

| profile | what it proves |
|---|---|
| `live` (default) | the full honest case: partial + dead notes, a `visibility: none` collector, both crossref bases, mixed `time_basis` |
| `live-brief` | as `live`, but `/brief/latest` returns a published brief (the positive path) |
| `noisy` | as `live`, plus three identical alarm rows — the feed-noise grouping plant |
| `empty` | every route 200 with `results: []` **plus real `data_notes`** — the honest quiet day |
| `notgen` | as `empty`; `/brief/latest` is `not_generated` with topics (first run) |
| `blank` | envelope only: **no `data_notes`**, no brief `status`. The failure mode |
| `error` | 500 on every data route |
| `scoped` | as `live`, with scope on `/infra` rows and one orphan collector kept visible |
| `apishape` | as `live`, but `/crossref` uses the nested `shared_person` + `render_as` shape the real API emits |
| `weather-stale` | as `live`, but `/weather` is a 4-hour-old snapshot: the module must keep its number and gain a `stale snapshot` caption |
| `future-event` | the deployed 2026-11-12 shape: `staleness_seconds` **negative** on `/health` and the calendar tile, one tile omitting it, and a window end 14 days ahead |
| `ownwork-failed` | as `live`, but `own_work.status` is `failed` with the generator's category string in `own_work.error` — the Infra screen must say the brief generation failed, not that it ran |
| `ownwork-none` | as `live`, but `own_work` is `not_reported` (`runs_recorded: 0`, `last_run: null`): the stated absence the deployed origin actually answers, which must not render as health |
| `debrief-morning` | as `live`, but only today's morning report has arrived (9 sections, emoji headings as Hermes writes them, one source misspelling, `has_audio: true`): Today leads with it, no "earlier today" link, no notes, and still no play control (W-46). Runs in its own checks (`run_debrief_states`), not the sweep |
| `debrief-missing` | as `live`, but neither of today's debriefs has arrived: `/debrief/latest` serves yesterday's catch-up (`is_today: false`) with the payload's own missing-note — Today must show its date and the note, never dress it as today's (W-46). Own checks, not the sweep |
| (`live`, `empty`, `notgen`) | the debrief's other two states: "catch-up after the morning report, both today" (`live`, with an "Earlier today: Morning report" link) and "nothing ever imported" (`empty`/`notgen`, `not_reported`) |
| `placeholder` | **plant**: both `source/kind` coordinates served as a thread `preview`, to test the one-liner guard |
| `leakbrief` | **plant**: a `failed` brief served as if published, to test the rejection guard |
| `legacybody` | **plant**: a stored body still carrying the sentiment token and `[event:N]` tags |

`blank` and `error` exist so the defence against the failure modes can be *tested*, not just
claimed. `leakbrief`, `legacybody` and `placeholder` run in their own checks, not the
thirteen-profile sweep — and `check_web.py` now asserts that coverage against
`fixture_server.PROFILES` instead of trusting either list, because `--only` filters a
hard-coded list and a forgotten name runs one profile while printing a full-looking green.

Fixture data rules: people are `ALICE`, `BOB`, `CHILD`, `ME`; addresses are `@example.test`;
dates are `<YYYY-MM-DD>` placeholders or invented; every timestamp derives from a fixed `NOW`, so
runs and screenshots are reproducible. **No upstream value, message body, contact, number or DB
snapshot appears here** — `AGENTS.md` rule 2 and `readmodel/README.md` §0. The fixture carries
synthetic titles like "BOB sent a document that asks you to sign" precisely so nobody is tempted
to paste a real one in.

---

## 8. `check_web.py` — the honesty checks

```sh
python3 web/check_web.py            # all thirteen profiles, exit 0 = green
python3 web/check_web.py --shots    # + web/shots/*.png
python3 web/check_web.py --only live,empty
python3 web/check_web.py --only live-brief   # the brief/Home slice
python3 web/check_web.py --only live,nonexistent   # exits 2: the name is not a profile
```

1594 assertions across all thirteen profiles (measured 2026-11-12; 117 of them pixel-level
fade checks): the notes
strip exists and is visible on every screen; partial
text appears only after expanding; UNKNOWN renders and contains no digits; every `<time>` is UTC;
no naive value reaches the DOM; dismiss is optimistic, ≥44px, in the thumb band, undo restores, a
re-dismiss after undo lands, dismissal survives a reload, `POST /dismiss` is idempotent; crossref
is labelled experimental and the two bases get different classes; brief/ask are stated
placeholders; settings is a sheet closed by `Esc`; Infra states which of the three `own_work`
states it is, in words and in colour, against the payload that profile was served; and each
degradation profile fails loudly
rather than quietly.

### The fade assertion (pixels, not geometry)

`assert_no_text_in_fade()` decodes the real screenshot and scans the 40px strip above the tab bar
for a formed line of type. The criterion is **coverage**, not run-length: a contiguous run of
near-white ≥40px never occurs here, because anti-aliased stems are separated by inter-letter gaps
— measured across 460 rows of known text, the longest unbroken run of a real line was **14px**. A
checker built on runs would pass on a half-faded line and prove nothing. So a row counts as a line
of type when it carries ≥15 near-white pixels spread over ≥100px. Calibration: ordinary body copy
scores 26–123 px over ~315px; a half-faded line in the old scrim scored 28–63 over ~250px;
background rows score 0/0.

Two traps this check had to be rescued from, both of which made it pass vacuously:
1. the run-length criterion above, which could not fire on any real line;
2. `device_scale_factor=2` — the screenshot is in *device* pixels, so a CSS-pixel `band_top`
   sampled the middle of the page, where there is no tab bar. `scan_fade_strip()` now takes `dsf`
   and the context's ratio is a single `DSF` constant.

Verified discriminating: on the old 28px scrim it fails **5 of 9** positions (queue@top,
queue@mid, timeline@top, infra@top, infra@mid) and on the current one passes 9/9.

### The baseline probe — a snapshot, not a gate

`check_web.py` proves invariants; `baseline_probe.py` records what the invariant surface
actually measured. It drives the deterministic `live-brief` fixture at 390×844 and diffs
geometry, wrapping, and transparency against `web/baseline.json`:

```sh
python3 web/baseline_probe.py            # 15 invariants + drift diff, exit 0 = unchanged
python3 web/baseline_probe.py --json     # print the current snapshot
python3 web/baseline_probe.py --update   # deliberate move; refuses if an invariant fails
python3 web/baseline_probe.py --url https://lifeos.example.com/app/
```

`--update` is the only writer. Do not hand-edit `baseline.json`: a hand-edited number is
a second source of truth. An intentional visual change updates the baseline **and**
`CHANGELOG.md`; an unintentional one is a bug. The full contract and the change checklist
are in [`docs/18-ui-baseline.md`](../docs/18-ui-baseline.md).

`sw_probe.py` is separate because a service worker registers only in a secure context:
the fixture is `http://127.0.0.1`, so the gate cannot test delivery. The probe uses a
throwaway profile against the deployed origin, routes `tokens.css` to a marker sheet, and
asserts the marker wins on reload — then that the real sheet returns. It never touches the
user's installed cache.

```sh
python3 web/sw_probe.py                  # 6 checks, deployed origin, https
```

### Proving a guard can fail (AGENTS.md rule 10)

Six guards in this file are paired with a plant that makes them fail, or they are not trusted:

| guard | plant | effect |
|---|---|---|
| brief must not render a `failed` row | fixture profile `leakbrief` serves `status:"failed"` under an envelope that says `published` | renders the rejection panel; ran red before the fix |
| `brief_date` is never an instant | `Date.parse(brief_date)` inserted in `app.js` | red — recorded `1793664000000` |
| crossref delta matches its instants | `minutes_relative` shifted by +300 min | red — rendered `22h before` instead of `1.1d before` |
| every helper `app.js` calls is defined | `matchKind` deleted | red — `['matchKind']` |
| `word_count` agrees with its body | fixture count drifted −17 | red — `212 vs 229` |
| coverage admissions stay distinct | CAVEAT handling disabled | red — `els: 0, payload: 4` |

### The injection probe

Every API string is treated as text, never markup: both `innerHTML` sites in `app.js` are literal
markup constants (the `html:` prop and the inline tab icons), and every data string goes through
`textContent`. That invariant is now **enforced by a test**, not by reading the source.

The fixture serves adversarial strings through ordinary fields — `<img src=x onerror=…>` in a queue
title and summary, `"><img src=x onerror=…>` in a crossref title — and the probe asserts, from the
rendered DOM: `window.__XSS` never set, **zero** `<img src=x>`, zero injected `<script>`, no stray
`svg`, *and* the payload present **verbatim** in `textContent` (a strip-html pass would hide that it
had been parsed at all). It runs on every screen of every profile.

Verified to fail when it should: routing one title through `html:` instead of `text:` turned the
probe red (`window.__XSS` fired, `1 of 1: ['x']`), and reverting it went green again.

It is a development harness for `web/`, not a test of the API.

**What the harness needs, measured 2026-11-20 on `mathurin-infra`.** The gate and these scripts call
bare `python3` = `/usr/bin/python3` (Debian trixie, Python 3.13, PEP 668 marker present), so the
install is:

```bash
python3 -m pip install --user --break-system-packages playwright   # 1.65.2 → ~/.local
python3 -m playwright install chromium                             # 700 MB → ~/.cache/ms-playwright
sudo apt-get install -y libnss3 libnspr4                          # needs root: 3 missing .so files
```

Without the third line the browser downloads, launches, and dies at once —
`chrome-headless-shell: error while loading shared libraries: libnspr4.so` — which inside the gate
looks like a harness crash, not a missing package. This line used to read "playwright + chromium
(present on this box)", and that assumption is exactly how the harness was found dead rather than
red: since the 2026-11-18 migration, **2 of the 3 fast-gate checks could not run at all** (item W-67).
A harness that cannot run is not a passing gate; `SKIP_FAST_GATE=1` is an escape hatch for the commit
it names, never a state to settle into.

**All three lines are satisfied as of 2026-11-20** (`libnss3` 2:3.110-1+deb13u4 and `libnspr4`
2:4.36-1 report "already the newest version"). Verified with no `LD_LIBRARY_PATH` stopgap:
`p.chromium.launch()` → **159.0.8154.6**, `python3 web/check_web.py --only live` → **668/669**,
`python3 web/baseline_probe.py` → **19/19 invariants, 0 drifts**. The harness is no longer the
blocker; the one remaining `check_web` failure is the answer-chip contrast pin (item `W-68`).

---

## 9. Deviations from the contract — reported, not fixed

The contract is binding and I did not edit it. These are the places where building the client
against it produced a question it does not answer.

**Settled by the contract (2026-11-03, `docs/16` `8688d21`) and now encoded in the client.** The
first two items that used to live here were real defects, and the fixes changed the UI:

- **`POST /dismiss` takes `restore`.** Undo is a re-POST with `{"kind","id","restore":true}`, not a
  separate endpoint, and both directions are idempotent. The client's earlier approximation —
  restore on this device only, pinned for the session, with a toast admitting the server still
  held the dismissal — is **deleted**, along with the `held`/`restored` state that existed to keep
  the row visible. Undo now writes; a check asserts a restored conflict is still restored *after a
  reload*.
- **`kind: "conflict"` is dismissible.** `conflict.ignored_at` now exists, so the queue's dominant
  row type is actionable. The dismiss affordance is wired on conflict cards and the tests drive a
  full dismiss → repeat → restore → re-restore cycle against a **conflict**, asserting
  `restored` / `already_ignored` in the response rather than trusting the DOM.
- **A conflict's clock is the detector's.** `occurred_at_utc` is one column name over two
  quantities, so conflict cards are captioned `flagged …` and event cards keep a bare clock; the
  tooltip says "when this conflict was detected, not when the underlying thing happened". No new
  `time_basis` value is invented — the enum is closed and the role is a property of `kind`.
- **Dismissal is not resolution.** No dismissed row renders as handled, done or complete; there is
  no struck-through "resolved" state anywhere, only the undo toast. Checked on every screen.

**Also settled:** the missing `GET /event/<id>` route. §3 told clients to follow
`addressable_by.event_id` with no route to re-read that row; the contract now provides it and the
client uses it (see §3 above). No deviation remains on that point.

Still open:

1. **`/crossref` still exposes no absolute UTC instant, only a delta.** The projected `related_at`
   is gone (§4 rule 6) and the delta is now computed correctly (§4 rule 7), so what the screen
   shows is true — but a row can only say "1.1d before the block", not the message's own clock
   time. The client prefers an explicit `related_at_utc` when the API supplies one and falls back
   to the delta. **Suggested contract addition**, and the last piece needed for a crossref row to
   read like a queue row.
2. **`match_basis` is a literal in the view** (`'person_time_window'` for every row); the
   `name_coincidence` value §3 specifies has to be derived on the consumer side from the shared
   person's `role = 'unknown'`. The client renders whatever arrives, defaults an unrecognised
   value to "unclassified", and never upgrades it to a connection. *`api/main.py` does the right
   thing here — it derives the split and preserves the view's own value as `view_match_basis`.
   The contract should state that derivation, since every consumer otherwise reinvents it.*
3. **`/crossref` is only documented keyed by `event_id`, but §3's signature makes the id
   optional.** There is no documented way to *list* the calendar events that have
   cross-references, which the Brief screen needs to offer the view at all. The client calls the
   **unkeyed** `GET /crossref` and reads `calendar_event_id` off the first row; requiring the
   unkeyed form to return at least `{calendar_event_id, meeting_title, meeting_start_at}` is the
   only added expectation. If the API serves rows only when keyed, the Brief screen's button
   opens an honest "no crossreferences available" panel instead of a link. *`api/main.py` declares
   `event_id: int | None`, so the unkeyed form exists; it returns full items, which also
   satisfies this.* **Worth writing into the contract.**

4. **`/crossref` items: two person shapes in play.** `v_crossref` yields `shared_person_id` +
   `shared_person_name`; `api/main.py` flattens them into
   `shared_person: {person_id, name, role, resolved}` and adds `render_as`. The client accepts
   **either** (`sharedPersonLabel()`), and honours `render_as` when `match_basis` is absent, with
   the fixture profile `apishape` exercising the nested form. Worth fixing in the contract rather
   than leaving to client tolerance.
5. **`data_notes` has no severity/ordering rule.** Two `partial` notes and one `dead` note have no
   stated priority. The client derives a worst-status ordering (ok < partial < dead/none) for its
   collapsed summary, which is an assumption, not a contract term.
6. **`/health` returns no `generated_at`** in §3's sketch, but the envelope (§2) says every
   response carries one. The client accepts either.
7. **`attention_score` has no stated display rule.** The card shows it as `rank 0.47`. It is
   deliberately not called a score, confidence or priority ordering, because §3 says the rubric
   has no engagement term and users will read any adjective as a claim.

---

## 10. Deliberate non-features

- **No caching of API data.** `Cache-Control: no-store` (§1) is respected via `cache: 'no-store'`,
  and `sw.js` caches **only** the shell. A cached queue is a stale queue, which is the thing this
  UI exists to prevent. The shell itself is **network-first**: the cache is the offline fallback,
  not the source of truth, so a CSS/JS edit reaches an already-installed PWA on its next load.
- **No analytics, no telemetry, no external request of any kind.** No fonts, no sprites, no CDN.
  The icons are inline SVG; the app icons are generated PNGs.
- **No client-side ranking, filtering by "importance", or reordering.** The server's queue order
  is the panel's order.
- **No search box.** `/search` and `/ask` are "not in v1" (§3); a disabled input would suggest
  breakage rather than absence.
- **No dark/light toggle.** One surface, the recovered one.

---

## 11. Known limits

- The layout is verified by measurement (bounding boxes, computed styles, contrast) at 320/390/1280
  wide; `web/baseline.json` is a DOM-measurement baseline, not a pixel-diff snapshot, and there is
  no real-device run. `web/shots/` holds screenshots from a headless 390×844 phone.
- iOS Safari's dynamic toolbars are handled with `100dvh` and safe-area insets but have not been
  exercised on hardware.
- The queue polls every 60s and on tab focus; there is no push. Adding push would mean a network
  listener outside the tailnet, which this deployment deliberately does not have.
