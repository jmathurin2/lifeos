# 18 — UI baseline & change contract

**Status:** measured 2026-11-05 against the `live-brief` fixture and the deployed origin.
**Purpose:** a future change must be able to answer "did I break the surface?" without
re-deriving the numbers or trusting a screenshot nobody looked at.

There are four layers, and they are not substitutes:

| layer | file | answers |
|---|---|---|
| values | `web/tokens.css` | what the surface is made of |
| contract | `web/check_web.py` | what must never be true (overflow, two recipes, dead wrap) |
| snapshot | `web/baseline.json` + `web/baseline_probe.py` | what it measured last time, and what moved |
| delivery | `web/sw.js` + `web/sw_probe.py` | does an already-installed client get the edit |

The wire contract is separate and binding: [`16-api-contract.md`](16-api-contract.md).
The design tokens live in [`../web/tokens.css`](../web/tokens.css).

## 1. Viewport contract — measured 390 × 844

| quantity | value | selector / source | why it matters |
|---|---|---|---|
| viewport | 390 × 844 | test context | portrait-locked overlay |
| document | client 390 / scroll 390 | `documentElement` | never a horizontal page scroll |
| header | 78 px | `.app-header` | same reference edge on every tab |
| Today column | client 358 / scroll 358 | `.today` | 16 px page gutter + 14 px inset |
| Today inset | 14 px (`--sp-3`) | `.today` padding-left | the content gutter |
| content left | 30 px | `.module`, `.count` | 16 + 14; both must agree |
| Today column order | greeting → `.debrief` → `.today__list` → `.today__counts` → `.deck` | children of `.today` | **W-46 (deliberate move):** the latest debrief is the first thing under the greeting (y 160 at 390×844, 330 px wide, x 30, a plate of its own); the waiting list is the very next block under it. Through W-41 the list sat under the greeting with its first row above y = 520; it no longer did under W-46 (measured on the fixture 2026-11-14: the list started at y ≈ 812, below a debrief card 632 px tall with its first section open — and on the deployed page the card was 1,866 px and the first row at y = 2,124). **W-49 (deliberate move, 2026-11-14):** the card is an index, not the text — the header, one line on when it arrived, at most 4 one-line section rows, "+ N more sections" with "Read it all", and "Earlier today" — so it is **353 px** on the fixture (≤ 360 is the contract) and the first waiting row is at **y = 565** (< 640 is the contract; W-41's 520 is not restored, the debrief still leads). Nothing else sits above the debrief: the "Daily Brief · date" line and the "not spoken yet" pill are gone |
| Today list | x 30, w 330; directly under the debrief card; first row y < 640 | `.today__list`, `.today__list .card--queue` | W-41's short list, now below the debrief (W-46); the counts and the deck follow it. The first row's y is guarded in `check_web.py` (W-41's clause, restored by W-49 at 640) and in `baseline_probe.py` (`firstRowTop`) |
| debrief card | ≤ 360 px tall (353 on `live`, 304 on the 9-section morning report); rows ≥ 44 px, one line | `.debrief`, `.debrief__row` | W-49: no section text on Today (`.debrief__text` is not rendered there); a row opens the reading view at its section |
| debrief play control | drawn only when the payload says `has_audio: true`; button 44×44 px (the reading view's seek bar 44 px tall); the card stays 353 px with it (304 on the morning report); never `fixed`/`sticky`; no `<audio>` in the DOM | `.debrief-audio`, `[data-debrief-audio]` | W-48 (a new element, not a moved value — `baseline.json` did not change): on Today a round button whose rim is the progress (a bar would cost a row W-49 cannot spare), in the reading view button + seek bar + elapsed/total. Guarded in `check_web.py` (`assert_debrief_audio`, profile `debrief-audio`). `sw.js` never answers `/debrief/audio` |
| debrief sections + resume | in the reading view, with audio and one rising start per section (`audio_sections`, docs/16): a 44×44 round "Play from here" (`[data-debrief-jump]`) at the right of every heading row, the section being heard `aria-current="true"` (a 3 px bar in the plate's 14 px gutter, no layout shift), "Section n of N · heading" under the seek row; after a resume "Resumed at m:ss · Start over", the button 44 px tall. **W-70:** adds 44 px `-15s` / `+15s` skip controls, a persisted playback speed cycle pill (`1×–2×`, `lifeos.audio.rate`), a `Read | Listen` lyrics-focus toggle (dims non-active sections while keeping the spoken section luminous), a persistent floating mini-player (`#mini-player`) when listening away from Debrief, and a floating frosted-glass capsule nav dock (`.tabbar`). Today's card stays 353 / 304 px; deliberate `baseline.json` update for refined `.debrief` warm glass, `.module` blue Weather glass, and `24 px` card radius | `audioChapters`, `audioPlayFrom`, `audioStep`, `audioSkip`, `audioRateCycle`, `syncMiniPlayer`, `audioMediaSession`, `audioResumePoint`, `audioSavePos` in `web/app.js`; `.debrief-read__jump`, `.debrief-audio__tools`, `.mini-player`, `.debrief-read__plate[data-mode="listen"]` | W-52 + W-70. `display: flex` beats `hidden` here too (`.debrief-audio__resumed[hidden]` says so). Position is `localStorage` key `lifeos.audio.pos.<date>\|<kind>\|<slot>`, speed is `lifeos.audio.rate`, auto-follow is `lifeos.audio.follow`, every access in try/catch. No audio caching in `sw.js`. Guarded in `check_web.py` (`assert_audio_chapters`, `assert_w70_audio_polish`, profile `debrief-audio`) |
| debrief bar row | one 44 px row; "+ N more sections" and "Read it all" each ONE line, ≥ 44 px, inside the row; gap 10 px (`--sp-1`), the two text buttons 6 px side padding, `white-space: nowrap; flex: none` | `.debrief__bar`, `[data-debrief-more]`, `[data-debrief-read-all]` | W-50: with the 44 px play button (W-48) the row had 5 px too little at 390 px (play 44 + gap 12 + "+ 5 more sections" 143 + gap 12 + "Read it all" 87 = 298 = the row) and both wrapped to two lines; the buttons are 44 px tall, so their box did not show it — the guard counts line boxes (`Range.getClientRects`), not height. Now 44 + 10 + 139 + 10 + 81 on the 9-section morning report, 14 px spare (room for "+ 12 more sections", planted). Card height unchanged (353 / 304), so "Needs you today" did not move (y 532 / 483 on the fixtures). `baseline.json` did not change |
| debrief text | Hermes' Markdown shown as formatted text: `<strong>`, `<em>`, `<code>`, `<ol>`/`<ul>` + one nested level, `<br>` for a single newline, `<h4>` for `#`; a link is its text only; a lone `**`, `5 * 3`, `snake_case` stay as typed; headings (the row on Today, the reading toggle) render the same inline spans | `debriefText`, `mdInline` in `web/app.js`; `.debrief__text strong/em/code`, `.debrief__list--nested` | W-50 (no measured value moved). Built only from `createElement`/`createTextNode` — the wire text is data. The serif ships in one weight and one style, so bold and italic are the browser's synthesis. Guarded in `check_web.py` (`format_problems`, `assert_debrief_format`) against an independent regex reading of the same payload text (`md_ref`) |
| catch-up bullets | in the reading view a `catchup` section's prose paragraph (no list or heading line in it, 2+ sentences) is `<ul class="debrief__list debrief__list--sentences">`, one `<li>` per sentence; a one-sentence paragraph stays a `<p>`; the morning report never gets one | `sentences`, `debriefText(src, {sentences})` in `web/app.js`; `.debrief__list--sentences` | W-51 (no measured value moved; Today card 353 / 304, `baseline.json` unchanged). A stop ends a sentence only before a non-lower-case character, outside a Markdown span, and not after an abbreviation, an initial or `No.` + digit; the decimal/time case never arises (no space after the dot). Under-splitting is the safe error. Guarded in `check_web.py` by a 32-string sweep (`SENTENCE_CASES`, hand-written expectations) and by `md_ref(sentences=True)` (`assert_sentence_bullets`, `format_problems(sentences=…)`) |
| deck | client 358 / scroll 907 | `.deck` | W-73 (deliberate move): three honest modules (`Weather` + `Up next` calendar + `Mail` via `GET /mail`) keep an 86% horizontal peek (`moduleWidth: 283.8`, `deckScrollWidth: 907`) while Today itself never overflows (`todayScrollWidth: 358`) |
| deck margin | −14 px (`--sp-3`) | `.deck` | equals Today's padding, so content lands on 30 |
| module | 283.8 px (86 %, 3 modules; 100 % via `.module:only-child` if alone) | `.module` | Weather (sky-blue) + Up next calendar (sage-green) + Mail (warm slate-indigo); tapping a linked calendar row opens `/crossref`, tapping a mail row opens the Email detail sheet with `"Ask Join about this"` handoff |
| module overflow | 0 | `.module` | a card never bleeds out of itself |
| debrief asks (W-53) | the reading view opens with "Asked of you (n)": **the three first unanswered asks** (unanswered before answered; the rest behind a 44 px "Show all n" / "Show fewer" button with `aria-expanded`; answering never collapses or re-sorts the list), each with its prompt (and its quote on ONE ellipsised line, dropped when it only repeats the prompt), then Done · Not yet · That's wrong as three 44 px controls in one row, drawn in the accent wash (`--accent-ghost`; label contrast measured 5.8-6.6:1, the ground 2.3x lighter than the old opaque `.btn` near-black) (the third opens a ≤ 500-character note field with Save / Cancel, 44 px); an answered ask shows its state and a 44 px Undo; each quoted sentence is a link (`a.ask-mark`) in its section back to its item. **On Today the card says "Arrived 2:54 pm · 5 asks · 1 answered" on its one arrived line in place of the section count, so the card keeps its measured height (353 / 304 in `baseline.json`, unchanged)** | `debriefAsksSection`, `debriefAsksMark`, `askControls` in `web/app.js`; `.debrief-asks`, `.debrief-ask`, `.ask-mark` in `web/tokens.css` | W-53 (a new element, no measured value moved; only tokens already in the sheet). Every node is `createElement`/`createTextNode`/`textContent` — a prompt, a quote or a note that looks like markup is shown as characters. A mark wraps text nodes that are already there (it never changes `textContent`); a quote the client cannot find in the rendered text stays in the list, unmarked, and is counted on the section (`data-ask-unmarked`). A failed save says so and keeps the old state (no optimistic write). Guarded in `check_web.py` (`run_debrief_asks`, profile `debrief-asks`) against the SERVER's own asks and answers fetched by the harness; production plants in the backlog entry |
| carried answers (W-56) | an ask whose **earlier twin** (`asks[].repeats`) was answered arrives answered: a twin `done` / `wrong` draws the ask as answered — the state chip and "You said done on Mon 2 Nov" (the twin's day, America/Chicago), sorted with the answered asks and counted in "n of m answered" and in Today's "5 asks · 3 answered"; a twin `not_yet` leaves it unanswered with "Asked before — you said not yet on Mon 2 Nov" above the three answers. An answer of the ask's own always wins (Undo, nothing carried). The one new control is **"Not the same thing"**, a 44 px ghost button (under the words on a carried answer, under the three answers on a `not_yet`), which POSTs `/debrief/ask/break` and leaves a plain unanswered ask in the same place. **The Today card stays 353 px (`baseline.json`, unchanged): only the count in its one arrived line moves** | `askCarried`, `askSettled`, `askCarriedDone`, `askBreakButton`, `breakAskLink` in `web/app.js`; `.debrief-ask__done--carried`, `.debrief-ask__carried`, `.debrief-ask__break` in `web/tokens.css` | W-56 (no measured value moved; tokens already in the sheet). A carried answer is never copied into the ask's own answer: it is read from `repeats` on every draw, and the words are built from a state and a date only (no wire text). Guarded in `check_web.py` (`run_debrief_carried`, profile `debrief-carried`) against the server's own payload, with 13 plants on the measurement; pixels in the item's `.agents/piv/answer-carry-forward/pixels/` |
| long token | 0 offenders | planted 79-char token in the debrief's text, in the reading view (`?tab=debrief`) since W-49 | `overflow-wrap:anywhere` must exist; the reading plate (358 px) stays inside the page's column (390 px) |
| wrap | `anywhere` / `anywhere` | `.brief`, `.brief__body` (Records > Brief), `.debrief` (Today), `.debrief__text` (reading view; + `min-width: 0` on the text) | `break-word` is not enough |

**The gutter is one token.** `.deck` uses the same `--sp-3` for its padding and its
negative margin. On 2026-11-05 they were `--sp-1`/`--sp-4`, so the deck was 2 px wider
than its parent on each side and the first module began at x=24 while the counts began
at x=30. Changing one of those two values reintroduces the defect; keep them paired.

**Wrap needs both halves.** `overflow-wrap:anywhere` *and* `min-width:0` on the prose
container. `overflow-wrap:break-word` does not shrink the min-content width a flex item
reports, so an unbroken identifier still sets the card's intrinsic width. The published
brief (id 5) contained a 79-char slash-joined column list; on a 390 px screen it made the
module 618 px wide. Any new prose container inside a flex/grid plate needs the same pair.

**The brief is not on Today any more (W-46).** Until W-46 Today embedded
`.reading > .brief__body`; now the app's own brief is `Records > Brief` (`?tab=brief`) and
Today's long text was the debrief (`.debrief__text`); since W-49 Today has no long text at all —
the debrief's prose is only in its reading view (`?tab=debrief`). A probe that looks for `.brief`
or `.debrief__text` on Today reports `wrap:null` — that is a probe bug, not a CSS regression.
`baseline_probe.py` measures the brief's article on `tab=brief`, the debrief's text and the
long-token plant on `tab=debrief`, and the card's own wrap rule on Today.

## 2. Transparency contract

One recipe for **working surfaces**, defined once:

```css
--surface-raised: rgba(255, 255, 255, 0.065);
--blur-surface:   blur(18px) saturate(120%);
```

Chromium reports the fill as `rgba(255, 255, 255, 0.067)` (8-bit rounding) and the filter
as `blur(18px) saturate(1.2)`. Both are fine; the pair is the contract.

| surface | fill | blur | notes |
|---|---|---|---|
| `.notes` | `--surface-raised` | `--blur-surface` | shared coverage strip on the working screens |
| `.card` | same | same | Queue/Records |
| `.thread` | same | same | Timeline; 8 px radius, recipe unchanged |
| `.tile` | same | same | Infra |
| `.heartbeat`, `.firstrun`, `.crossref-meeting`, `.xref`, `.experimental`, `.sheet`, `.empty` | same | same | status variants change hue, never depth |
| `.module` (Today) | tinted `color-mix` | `--blur-surface` | deliberate tinted Today modules; Weather (sky-blue) + Up next calendar (sage-green) + Mail (slate-indigo) since W-73 |
| `.debrief` (Today) | warm `color-mix` (`rgba(123, 90, 58, 0.54)` over `--surface-raised`, the plate the brief wore on Today until W-46), 32 px radius | `--blur-surface` | W-46: the first thing under the greeting. A tinted Today plate, like `.module` |
| `.debrief__section` | transparent | **none** | no second blur inside the plate (the rows are rules on the plate, not cards) |
| `.reading` (the debrief's reading view, `?tab=debrief`) | `--surface-raised` | `--blur-surface` | a working surface on the shared recipe, not a tinted Today plate; it is the page's one scroll (no max-height, no `overflow`) |
| `.count` | own recipe | own blur where applicable | Today-only; `.count--link` (the waiting tile, a button since W-41) is the same plate. The floating `.player` bar and the `.hero__play` "not spoken yet" pill are **gone** (W-46: they belonged to the app's own brief, which left Today); the deck's `.waiting` module went in W-44 |
| `.today__list .card--queue` (W-41) | `.card` recipe, unchanged | same | the Queue's own rows on Today; nothing restyles them, so they stay on the working-surface recipe, not the tinted module one |

**Deliberate exceptions — do not "unify" these:**

- **Today modules are tinted.** Weather/Email/Calendar use distinct tinted glass plates
  on Today; the neutral cards on Queue/Timeline/Infra are a different surface. Tinting is not
  an inconsistency.
- **`.notes` is neutral everywhere.** It used to be in the Today module group, so a 32 px
  blue plate followed it onto Queue/Timeline/Infra and Brief while those cards had no tint.
  That was the two-language bug fixed in the 2026-11-04 slice. Do not put
  `.notes` back in the module tint selector.
- **Chrome is opaque on purpose.** `.app-header`, `.tabbar`, `.hour__head` have content
  scrolling under them; making them translucent would make text illegible. `.toast` and
  `.seg.is-on` are opaque for the same reason.
- **Controls are small and unblurred.** Chips, buttons, segmented controls, `.icon-btn`
  sit on top of an already-blurred plate or the field. Blurring each one is expensive and
  visually wrong (it blurs the plate a second time).
- **The 86 % peek is intentional.** The module is not supposed to be full-width; that is
  how the deck advertises the next card. Overflow is the bug, not the peek.

## 3. Delivery contract (PWA)

`web/sw.js` is **network-first, cache as fallback** for a fixed shell list. It caches
**no API response**, ever — a cached queue is a stale queue, and that is the thing this
client exists to prevent.

- `SHELL = 'lifeos-shell-v2'`; `activate` deletes every other cache.
- `ASSETS` are resolved to absolute hrefs with `new URL(path, self.location).href`.
  The first version compared `url.pathname` (`/app/tokens.css`) to literal `./tokens.css`
  entries, so it never matched and the offline shell could not be served either.
- On fetch: try the network, `cache.put` the fresh response, fall back to the cache with
  `ignoreSearch: true`, and a navigation falls back to `./`.
- Bump `SHELL` only when the fallback asset set changes. Network-first already makes
  deploys visible; bumping on every deploy just discards the offline cache for nothing.

Why this is in the baseline: on 2026-11-05 the CSS fix was live on the origin while the
installed PWA kept painting the old sheet. A fresh profile and a `curl` both looked
correct. `web/sw_probe.py` reproduces the installed-client path against the deployed
origin: it routes `tokens.css` to a marker sheet, reloads, and asserts the marker wins;
then removes the route and asserts the real sheet returns. It uses a throwaway profile,
so it never touches the user's installed cache.

**Client registration is https-only** (`app.js`). The fixture gate runs on
`http://127.0.0.1`, so it cannot test the worker; `sw_probe.py` is the separate check.

## 4. Commands

```bash
# the gate — invariants that can fail (fixture data, frozen clock)
python3 web/check_web.py --only live-brief   # 151 checks, the brief/Home slice
python3 web/check_web.py                     # 675 checks, all 9 profiles, ~9 min

# the snapshot — one deterministic profile, 15 invariants + exact drift
python3 web/baseline_probe.py                # compare fixture to web/baseline.json
python3 web/baseline_probe.py --json         # print the current snapshot
python3 web/baseline_probe.py --update       # deliberate change; refuses if an invariant fails
python3 web/baseline_probe.py --url https://lifeos.example.com/app/
                                             # spot-check the deployed origin (not for --update)

# the delivery path — needs the deployed origin and https
python3 web/sw_probe.py                      # 6 checks, throwaway profile

# the opt-in fast gate (validate_schema + live checks + baseline)
git config core.hooksPath deploy             # install
SKIP_FAST_GATE=1 git commit ...              # bypass one commit deliberately
```

`--url` expects a published brief on that origin (Today's `.brief__body`); with none, the
probe exits with a message rather than measuring a different surface. Use the default
fixture for the deterministic comparison.

The probe measures **geometry, wrapping, and the transparency recipe**, not contrast or
the lit-field fraction. Those are pixel claims and stay in `check_web.py`; screenshots
are gitignored and are never the baseline.

## 5. What enforces what

| invariant | guard |
|---|---|
| header owns its content on every tab | `{profile}: the header contains its own content` |
| deck stays inside Today's column | `{profile}: the deck stays inside Today's column` |
| first module shares the content gutter | `{profile}: the first module shares the content gutter` |
| Queue/Timeline/Infra share one recipe | `queue/timeline/infra: … share one transparency recipe` |
| module and debrief are the plates; a debrief section adds no blur | `baseline_probe.py` (`the module is a frosted plate`, `the debrief card is a frosted plate`, `a debrief section inside the card adds no second blur`) |
| 79-char token cannot stretch the brief (Records > Brief) or the debrief's reading view | `HOME: an unbroken 79-char token cannot stretch the brief card`; `W-49 debrief-morning: an unbroken 79-character token in the reading view …` |
| Today's column is greeting → debrief → list → counts → deck; the header is the payload's own words | `W-46 {live,debrief-morning,debrief-missing}: …` (`assert_debrief_card`, `order_problem`) |
| the debrief card is an index (W-49): ≤ 4 one-line rows in the payload's headings, "+ N more sections" exactly when there are more, no section text, ≤ 360 px; one "Arrived …" line from `written_at_utc` | `W-49 {live,debrief-morning,debrief-missing}: the card is an index …`, `… at most 360 px tall …` (`index_card_problems`, `card_height_problem`); plants in `assert_debrief_home` |
| the first waiting row starts above y = 640 (W-41's clause, restored by W-49) | `W-41 {live,noisy}: the first waiting row starts above y = 640` (`first_row_problem`); `baseline_probe.py` `firstRowTop` |
| a row opens the reading view scrolled to that section, expanded; "+ N more sections" at the first unlisted one; "Read it all" at the top; the reader's shut sections survive the view's repaint; the reading view is the whole debrief in the page's one scroll (no scroll-in-a-scroll) | `W-49 live: …` and `W-49 debrief-morning: with nine sections …` (`assert_debrief_home`, `focus_problems`, `read_problems`) |
| "Earlier today: …" asks `GET /debrief?date=&kind=` and opens that debrief; it exists only when `earlier_today` does | same group |
| an old debrief shows its own date and the payload's missing-note, never a bare weekday; no play control draws while `has_audio` has no route (W-48); no plumbing words | `W-46 debrief-missing / debrief-morning: …` (`run_debrief_states`), `plumbing_hits` |
| the debrief's Markdown renders as formatting (bold/italic/code, `<ol>` with its item count, one nested level, verse lines kept, a link as text, an unmatched `**` left alone, headings too), and an HTML string in it is text and makes no element, attribute or handler | `W-50 live: …` (`assert_debrief_format`, `format_problems`, `md_ref`); eleven DOM plants on a copy of the plate, and real-code plants listed in W-50's validation |
| a catch-up's prose is one bullet per sentence (decimals, times, abbreviations, initials, `No.` + number, ellipses, closing quotes and spans kept whole; Markdown structure left to W-50; one sentence stays a paragraph); the morning report is not bulleted | `W-51 live: …` (`assert_sentence_bullets`, `sentence_sweep_problems`, `SENTENCE_CASES`); ten plants on a rendering, seven in `app.js` (W-51's validation) |
| the player resumes 3 s before a saved position after a reload (saved at most every 5 s, on pause, pagehide and hidden; ignored when too old, too near the end, too early, from the future or damaged; never another debrief's; works with `localStorage` blocked), and every section heading has a 44 px "Play from here" that seeks the playhead to its start, marks the section, names it in the player and on the lock screen, whose previous / next track are the previous / next section | `W-52 debrief-audio: …` (`assert_audio_chapters`, `chapters_problems`, `jump_problems`, `save_cadence_problems`, `AUDIO_HOOKS_JS` records the lock-screen handlers and every position write); plants in W-52's validation |
| the card's "+ N more sections" and "Read it all" are one line each, 44 px, inside the row, with the 44 px play button not shrunk | `W-50 {debrief-morning,debrief-audio,live}: (g) …` (`assert_bar_one_line`, `bar_problems`); plants: the pre-W-50 layout, a 200 px row |
| Today carries none of the app's own brief (no audio bar, no pill, no prose, no Daily Brief module) | `W-46 {live,…}: Today carries none of the app's own brief` (`brief_remnants`) |
| Today shows the short list, same rows as Queue (the "first row above y = 520" clause was retired by W-46; W-49 restored a first-row y guard at 640) | `W-41 {live,noisy}: …` in `check_web.py` (`assert_today_waiting`) |
| the waiting tile and "+ N more" are 44 px targets that land on Records > Queue (at the fold) | same group |
| an empty Today list reads "Nothing needs you right now", and only when coverage allows it | `W-41 {live,empty,notgen,blank,error}: …` (`assert_today_quiet`, `assert_today_empty`) |
| no horizontal page scroll | `baseline_probe.py` + `check_web.py` geometry |
| installed client receives an edit | `sw_probe.py` (deployed origin) |
| nothing contract-shaped is invented | `check_web.py` payload/naming guards + `docs/16` |

`check_web.py` checks are the **gate**. The snapshot is a diff tool. Do not weaken a gate
check to make a snapshot pass; fix the code or make the design change deliberately.

## 6. Change protocol (the checklist)

1. Read [`16-api-contract.md`](16-api-contract.md) and this file.
2. Change the **token**, not a literal in `app.js`. A colour you did not measure is a
   colour you invented; cite the source in a comment.
3. If the client reads a new field or route, change [`16`](16-api-contract.md),
   `web/fixture_server.py`, and `web/app.js` in the same commit (rule 8).
4. Add or tighten a check; **plant an offender and watch it fail** (rule 10). A guard that
   cannot be shown to fail is not a guard.
5. Run `--only live-brief`, then the full suite. Fix red; do not skip.
6. Run `baseline_probe.py`. If the move is intentional, `--update`, commit
   `web/baseline.json`, and record the change in [`../CHANGELOG.md`](../CHANGELOG.md).
   If it is not intentional, fix the code.
7. If the change touches delivery (`sw.js`, asset list, registration), run
   `python3 web/sw_probe.py` against the deployed origin and bump `SHELL` only if the
   fallback set changed.
8. Update [`50-backlog.md`](50-backlog.md) §2 and the changelog **in the same commit**.
9. Serving: CSS/JS are live on save; an API change needs
   `systemctl --user restart lifeos-api`. An installed PWA needs one reload to activate a
   new worker.
10. A visual claim still needs a captured pixel (AGENTS.md UI rule 2). The probe's numbers
    do not replace the gate's pixel checks, and neither replaces looking at the page.

## 7. Known traps from this slice

- **`100%` is not the sum of failures.** A probe that prints "0 checked" or counts only
  offenders can look green. Assert how much was walked.
- **A cache-first worker hides source truth.** `curl` and a fresh profile are not the
  installed client. Test the controlled path.
- **`overflow-wrap:break-word` is not `anywhere`.** The first does not shrink min-content.
- **A flex item shrinks by default.** The header was 60 px while its content was 66 px
  until `flex: 0 0 auto` and a reserved subtitle line were added.
- **The deck's negative margin is not free.** It is the inverse of Today's padding, not a
  second spacing scale.
- **A plate's contents must not blur it twice.** `.debrief` is the plate and `.debrief__section`
  inside it stays transparent with `backdrop-filter: none` (it was `.reading` inside `.module`
  before W-46; the rule is the same).
- **`display: flex` beats the `hidden` attribute.** `.debrief__text` is a flex column, so a closed
  section stays shut only because `.debrief__text[hidden] { display: none }` says so; the check
  measures that the shut text has no box, not that the attribute is set.
- **The comment stripper in `assert_no_undefined_helpers` only strips whole-line comments.** A
  trailing `// … sections (the first…)` reads as a call to a helper named `sections`/`position`.
  Keep prose with a parenthesis off the end of a code line.
