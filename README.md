# LifeOS — Personal AI Life Overlay

A local-first, read-only SQLite readmodel and calm dark-glass PWA that unifies messages, calendar events, notifications, daily debriefs, and long-term claims memory into a single queryable surface — without mutating upstream append-only evidence logs.

---

## Architecture

```mermaid
flowchart LR
  U["Upstream Append-Only Stores<br/>(Events, SMS, Notifications, Email, Calendar)"] -->|read-only import| RM["readmodel/<br/>(SQLite + 5-Pillar Classifier + Proposal Loop)"]
  RM -->|"mode=ro&immutable=1<br/>PRAGMA query_only=1"| API["api/main.py<br/>(FastAPI Read Surface)"]
  API --> UI["web/<br/>(Calm Dark-Glass PWA)"]
  FX["web/fixture_server.py<br/>(1-Command Synthetic Demo)"] --> UI
```

---

## Core Architectural Properties

- **Strict Read-Only Boundary:** Every read route opens SQLite via `file:...?mode=ro&immutable=1` with `PRAGMA query_only=1`, and `open_read()` plus `/health` explicitly assert read-only enforcement by attempting a write and confirming failure. Only dedicated, isolated sidecar ledgers (`answers.db`, `proposal_answers.db`, `telemetry.db`) accept user responses.
- **Honest Coverage & Timestamp Contracts:**
  - Enforces canonical UTC (`occurred_at_utc`) over raw naive upstream wall-clock stamps across sorting, filtering, and timeline bucketing.
  - Prevents cross-store SMS double-counting via canonical source-store rules (`CANONICAL_STORE`).
  - Surfaces collector staleness, partial visibility, and dead collectors directly in `data_notes` on every payload so quiet screens never lie by omission.
- **5-Pillar Goal Classification (`readmodel/pillars.py`):** Deterministic + local-LLM classification across 5 life pillars (`faith_people`, `health`, `career`, `creative_learning`, `life_ops`) where `(None, None)` is a first-class honest outcome when an item is ambiguous.
- **Two-Tier Self-Evolution Loop:** Pairs a deterministic proposal applier (`readmodel/apply_proposals.py`) with a zero-PII backlog bridge and interactive weekly proposal review (`proposals.py`).
- **Verification-First Harness:** Contract tests (`api/tests/test_api.py`) and readmodel unit suites (`readmodel/test_*.py`) include **Rule-10 mutation-plant checks** — injecting fabricated numbers, dropped caveats, inverted windows, and near-miss names to prove every guard fails loudly.

---

## 1-Command Live Demo & Test Quickstart (Zero Personal Data, Zero GPU)

```bash
# 1. Start the standalone synthetic demo server (ALICE / BOB / CHILD / ME household)
python3 web/fixture_server.py
# Open http://127.0.0.1:8411/
# Try honest edge-case profiles: --profile empty | notgen | blank | error

# 2. Run the FastAPI contract & invariant test suite (synthetic fixture DB)
python3 -m pytest api/tests/test_api.py -q

# 3. Run the readmodel unit & mutation-plant test suites
python3 -m unittest discover -s readmodel -p "test_*.py"
```

---

## Repository Layout

| Path | Purpose |
|---|---|
| [`api/main.py`](api/main.py) | Read-only FastAPI overlay server (`mode=ro&immutable=1`), `/inbox`, `/timeline`, `/crossref`, `/debrief`, `/proposals`, `/infra`, `/health` |
| [`api/tests/fixture.py`](api/tests/fixture.py), [`test_api.py`](api/tests/test_api.py) | Synthetic `ALICE / BOB / CHILD / ME` readmodel builder and API contract test suite |
| [`readmodel/schema.sql`](readmodel/schema.sql), [`pillars.py`](readmodel/pillars.py) | SQLite schema (`12` tables + views), 5-pillar deterministic classifier, importers, debrief/brief/proposal pipelines, and unit tests |
| [`web/`](web/index.html) | Zero-build static dark-glass PWA (`index.html`, `app.js`, `tokens.css`, `sw.js`) |
| [`web/fixture_server.py`](web/fixture_server.py) | Stdlib-only synthetic API mock + static server for instant local UI review |
| [`docs/`](docs/16-api-contract.md) | Binding API contract, SQLite traps, UI baseline, ADRs, and root-cause analyses |
| [`deploy/`](deploy/lifeos-api.service) | `systemd` service/timer templates and reverse-proxy snippet |

## License

[MIT](LICENSE)
