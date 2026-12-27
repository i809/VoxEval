# Implementation Plan: Usable End-to-End Interview UI

**Branch**: `002-usable-end-to-end-ui` | **Date**: 2026-12-27 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `specs/002-usable-end-to-end-ui/spec.md`

**Status**: IMPLEMENTED 2026-12-27 — awaiting user confirmation before commit/push. No product code changed by this plan; implementation proof is recorded in `tasks.md`.

## Summary

The first-party UI already exists (`/setup`, `/interview/{id}`, `/report/{id}`, `/sessions`) and passed a browser smoke test. This iteration closes the gaps that keep it from being reliably usable: rubric review before joining, consistent operations styling, call-state and progress feedback, explicit recovery for mic/connection failures, reliable report downloads and retry, and a browser smoke that drives the real form. All work extends the existing FastAPI + static-HTML/JS app; no new services, frameworks or database tables.

## Technical Context

**Language/Version**: Python 3.12 (managed by `uv`)

**Primary Dependencies**: FastAPI + Uvicorn, Pydantic 2, Pipecat 1.17 (`webrtc`, `silero`), LangGraph + `langgraph-checkpoint-sqlite`, SQLite WAL/FTS5/sqlite-vec, vanilla HTML/CSS/JS, `agent-browser` + Chrome for smoke

**Storage**: SQLite WAL at `data/voxeval.db`, JSON/Markdown reports under `reports/` — no schema migration required

**Testing**: `pytest` (`tests/test_voxeval.py`), `scripts/ui_smoke.py` browser flow, `scripts/verify.py` offline stack check

**Target Platform**: Linux laptop (Kali), x86_64 CPU only; Chrome or Firefox on `localhost`/HTTPS

**Project Type**: web service + server-rendered static UI (single Python package)

**Performance Goals**: unchanged — response gap p50 ≤ 1.5 s, barge-in silences TTS within 1 s; UI polling does not add measurable call latency

**Constraints**: entire voice path remains local; one interview at a time; no model download during a call; no Node build chain or frontend framework

**Scale/Scope**: one operator, one candidate, five first-party pages plus `/observe` and `/prebuilt/`

## Constitution Check

| Principle | Gate | Impact | Status |
|---|---|---|---|
| I. Local-First Voice | No audio leaves host; models load once | UI only; signalling and transcript polling stay local | PASS |
| II. One Source of Truth | Transcript/FSM evidence stays authoritative | Live progress reads recorded turns; no parallel UI state | PASS |
| III. Orchestrator Owns Every Utterance | No duplicate/mis-timed bot turns | No voice/FSM changes | PASS |
| IV. Evidence-Grounded, Citation-Verified | Rubric and report quotes remain grounded | Rubric review displays the stored plan; report page unchanged in semantics | PASS |
| V. Measured on Our Hardware | Decisions verified with tests and browser proof | Route tests, full suite, browser smoke driving the real form | PASS |

No violations require justification; Complexity Tracking stays empty.

## Project Structure

### Documentation (this feature)

```text
specs/002-usable-end-to-end-ui/
├── spec.md              # Feature specification
├── plan.md              # This file
├── research.md          # Phase 0 decisions
├── data-model.md        # Phase 1 entities (no new tables)
├── quickstart.md        # Phase 1 validation guide
├── checklists/
│   └── requirements.md  # Spec quality checklist
└── tasks.md             # Unchecked tasks (created after confirmation)
```

### Source Code (repository root)

```text
src/
├── main.py              # HTML routes + /api/sessions/{id} detail, turns, markdown report
├── db.py                # load_turns_sync, record_turn_sync
└── static/
    ├── app.css          # Shared ledger design system (all first-party pages)
    ├── setup.html       # Preparation form → rubric review handoff
    ├── interview.html   # Interview room markup
    ├── interview.js     # WebRTC, retry, progress, transcript polling, report handoff
    ├── report.html      # Scorecard markup
    ├── report.js        # Report render, downloads, manual retry
    ├── sessions.html    # Session ledger markup
    ├── sessions.js      # Session ledger rendering
    └── observe.html     # Operations dashboard (unify onto app.css)
run.sh                   # Single-command launch + env validation
scripts/ui_smoke.py      # Browser smoke driving the real setup form → scorecard
tests/test_voxeval.py    # Route + UI contract tests
```

**Structure Decision**: keep the existing single Python package and server-served static assets. A frontend framework or build step is rejected: the UI is five pages of DOM work and already passes a real browser smoke.

## Phase 0 — Research & Decisions

See [research.md](./research.md). Key decisions: keep vanilla HTML/JS/CSS; add a rubric review step without changing `/api/prepare` or the DB; reuse `/api/sessions/{id}` for progress and report readiness; add retry/reconnect at the browser client seam; install `frontend-ui-engineering` skill for implementation guidance.

## Phase 1 — Design & Contracts

See [data-model.md](./data-model.md) and [quickstart.md](./quickstart.md). No new tables, no HTTP contract breaks; existing routes are extended only additively.

## Complexity Tracking

> No Constitution Check violations.
