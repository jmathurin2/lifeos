# 0001 — lifeos replaces Hermes by taking over its surfaces first, then its jobs one at a time

**Status:** accepted 2026-11-14 (owner: *"life os is suppose to replace hermes … so maybe option 1"*).
**Supersedes:** D-6 / W-21 ("separate for now, converge once this app is good enough").

## Context

The owner piloted lifeos for a day and pointed at Hermes' **Catch Me Up** (weekdays 14:45) as
"the sort of thing I am looking for on a consistent basis". Measured 2026-11-14:

- Catch Me Up: 10/10 weekday runs since 2026-11-02, 7,000–9,000 characters each, spoken
  (Chatterbox long-form), delivered as a Telegram voice bubble. Its quality comes from an
  **agent with tools** following a 69 KB skill: it reads the funnel (incl. RCS), sms.db, Gmail,
  both calendars, the daily note, the Family Ledger, therapist insights and cron outcomes;
  reads *yesterday's* debrief to avoid repeats; runs a five-gate claim check; writes back to the
  Ledger and Hindsight.
- Morning report: 190 runs; writes `Daily/<date>.md` in the vault and a Telegram message.
- Hermes overall: 8 profiles, ~85 cron jobs, 48 personal skills, Hindsight memory, a Telegram
  gateway, the collectors (SMS sync, eventlog ingest) on its scheduler.
- lifeos' own brief: SQL picks ≤ 12 rows from its read model, the model phrases ~350 words. It
  cannot see the Ledger, the household partner's calendar, the daily note or yesterday's debrief.

## Decision

1. **Do not start something new, and do not rebuild the catch-up inside lifeos now.** A big-bang
   rewrite of a system that works daily is the classic way to end up with two half-systems. The
   proven route is the *strangler fig*: put the new thing in front, route the old system's outputs
   through it, then replace the old system's parts behind it one by one, retiring each only when
   its replacement is measured to be at least as good.
2. **Phase 1 — lifeos becomes the surface.** The app reads Hermes' finished debriefs from the vault
   (read-only, like every other upstream) and leads Today with the latest one: the morning report
   before the afternoon catch-up, the catch-up after it — readable by section, playable, always
   there to replay. The live "needs you" list sits beside it. lifeos' own 05:30 brief stops being
   the hero.
3. **Phase 2 — cadence.** A second catch-up later in the day (owner: "more than once a day"); the
   owner approved adding that Hermes job. Hermes still does the composing.
4. **Phase 3 — move the engine, piece by piece.** Each Hermes job is replaced only with an
   equal-or-better lifeos one, judged on the owner's own acceptance bar ("make sure that I have not
   missed anything"). Mechanical jobs first (collectors → systemd timers, as lifeos already does for
   mail and weather); agentic jobs last, because they need an agent runtime lifeos does not have.
   Skills are markdown and travel with them.

## What the current architecture can and cannot carry

| Part of Hermes | lifeos today | Verdict |
|---|---|---|
| Collectors + scheduler | systemd timers, a read model rebuilt every 15 min | **Carries it.** Move them over, one per item. |
| The place you read/listen | PWA, served from this repo, live in seconds | **Carries it.** This is Phase 1. |
| Delivery / nudges (Telegram today) | nothing pushes yet | Needs a push channel (ntfy or Web Push) — small. |
| Agentic composing (catch-up, morning report, ~40 LLM jobs) | one constrained generator; no tool-using agent loop | **Does not carry it yet.** Needs an agent runtime with tools (vault, calendars, Gmail, Ledger writes). Keep Hermes as the engine until one exists. |
| Memory (Hindsight, Ledger) | reads only | Stays external; lifeos reads it. |

## Consequences

- `docs/50-backlog.md` gains milestone **MH** (Phase 1 + 2). W-21 is superseded by it.
- The hard rule "no agent edits anything under `~/.hermes/`" stands, with one owner-approved
  exception: adding the evening Catch Me Up job (W-47).
- lifeos' own brief work (W-25, W-10…W-12, W-30's brief clause) is parked: it was the thin
  version of what Phase 1 shows. The 05:30 generator keeps running until Phase 1 is live.
- Coverage honesty (G5) applies to the debriefs too: the app says when the latest debrief is
  older than expected or missing, never shows yesterday's as today's.
