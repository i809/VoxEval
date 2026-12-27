# Implementation Plan: Local Cascade Voice Interviewer

**Branch**: `001-local-cascade-interviewer` | **Date**: 2026-12-08 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `specs/001-local-cascade-interviewer/spec.md`

## Summary

Deliver the complete VoxEval interview loop: a browser client streams audio over SmallWebRTC;
Silero VAD and Smart Turn segment candidate speech; Moonshine streaming STT (local) emits
partials and a finalized transcript with per-question keyterm biasing; the `InterviewOrchestrator`
bridges that transcript to a LangGraph interview FSM that owns every transition; Piper voices are
synthesized by the Moonshine TTS engine (local) and cancelled on barge-in; one recorder is the
authoritative transcript; on disconnect the evaluator grades it against the rubric with exact
substring citation checks and a degraded fallback. The repository already contains most of this
stack; the plan closes the remaining acceptance gaps (turn/transcript ordering, end-to-end latency
proof, documentation consistency) and defines the contracts the implementation must keep.

## Technical Context

**Language/Version**: Python 3.12 (managed by `uv`)

**Primary Dependencies**: Pipecat 1.17 (`webrtc`, `silero`), `moonshine-voice` 0.1.6, LangGraph +
`langgraph-checkpoint-sqlite`, FastAPI + Uvicorn, FastEmbed (`BAAI/bge-small-en-v1.5` ONNX),
SQLite (WAL, FTS5, sqlite-vec), `google-genai` / `langchain-google-genai`, Langfuse + OTLP,
Pydantic 2

**Storage**: SQLite WAL at `data/voxeval.db` (sessions, chunks, turns, events, evaluations);
JSON/Markdown reports under `reports/`; Moonshine models and Piper voices under
`~/.cache/moonshine_voice`

**Testing**: `pytest` (`tests/test_voxeval.py`), offline stack check `scripts/verify.py`, real-audio
smoke harness (WAV → VAD → STT → orchestrator → TTS)

**Target Platform**: Linux laptop (Kali), x86_64 CPU only: i3-10110U (2 cores / 4 threads),
7.4 GB RAM; Chrome or Firefox on the same machine

**Project Type**: web service + browser client (single Python project)

**Performance Goals**: response gap p50 ≤ 1.5 s, p95 ≤ 2.5 s; barge-in silences TTS within 1 s;
warm TTS time-to-first-audio ≈ 0.3 s; technical-term WER ≤ 12%; one interview at a time

**Constraints**: the entire voice path is local (no candidate audio to the cloud); no model
download during a call; ~800 MB voice models; free-tier text APIs only; English only

**Scale/Scope**: one concurrent interview, 3–5 questions, 15–25 minutes, one operator

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Gate | Status |
|-----------|------|--------|
| I. Local-First Voice | Voice models run on the host; no download during a call | **PASS** — Moonshine STT/TTS local, assets provisioned at startup |
| II. One Source of Truth | Single transcript; graph owns transitions | **PASS** — `src/recorder.py`, `src/graph/`; shadow ASR deleted |
| III. Orchestrator Owns Every Utterance | Verbatim questions; advance only after answer/probe | **PASS** — `src/orchestrator.py` |
| IV. Evidence-Grounded, Citation-Verified | Grounded questions; exact-substring citations; degraded report | **PASS** — hybrid RAG, evaluator verification |
| V. Measured on Our Hardware | Decisions backed by measurements; acceptance is observable | **CONDITIONAL** — voice measurements complete (STT/TTS/barge-in local gap ~1.2 s p50); SC-002 measured and **not met** end-to-end (total p50 7.08 s via free-tier LLM, T035), SC-008 full-interview memory still open, so the gate is not PASS |

No violations require justification; Complexity Tracking stays empty.

## Project Structure

### Documentation (this feature)

```text
specs/001-local-cascade-interviewer/
├── plan.md              # This file
├── fix-plan.md          # Proposed fix iteration (session 16c22f62)
├── research.md          # Phase 0 decisions
├── data-model.md        # Phase 1 entities and constraints
├── quickstart.md        # Phase 1 validation guide
├── contracts/           # Phase 1 interface contracts
│   └── http-api.md
├── checklists/
│   └── requirements.md
├── spec.md
└── tasks.md             # Created by /speckit.tasks
```

### Source Code (repository root)

```text
src/
├── main.py              # FastAPI signaling server, /setup, /observe, report + health APIs
├── bot.py               # Pipecat pipeline wiring: transport → VAD → STT → turn → orchestrator → TTS
├── orchestrator.py      # FSM bridge, verbatim speech, barge-in, advance/follow-up decisions
├── recorder.py          # single authoritative transcript writer
├── config.py            # settings, local voice configuration
├── schemas.py           # Pydantic contracts (plan, FSM response, report)
├── preflight.py         # source ingestion + rubric planner
├── evaluator.py         # evidence-cited grader with model fallback
├── evaluation.py        # offline evaluation helpers
├── observability.py     # counters, latency percentiles, durable event timeline
├── langfuse_utils.py    # optional tracing
├── db.py                # SQLite schema, embeddings, hybrid RRF search
├── graph/
│   ├── build.py         # run_graph(session_id, phase, **payload)
│   ├── nodes.py         # select / evaluate / advance / redirect nodes
│   └── state.py         # InterviewState
├── voice/
│   ├── assets.py        # cache resolution, provisioning, warm-up
│   ├── stt.py           # Moonshine streaming STT on one worker thread
│   └── tts.py           # Moonshine TTS engine streaming + barge-in cancel
└── static/setup.html    # interview setup UI

tests/test_voxeval.py    # unit + integration suite
scripts/verify.py        # offline end-to-end stack verification
data/                    # local SQLite database (git-ignored)
reports/                 # generated scorecards (git-ignored)
```

**Structure Decision**: single Python package (`src/`) served by FastAPI, with the browser client
served from `src/static/` and the prebuilt Pipecat WebRTC client mounted at `/prebuilt/`. Tests
live in one integration-oriented module because the interview spans DB, graph, voice services and
HTTP routes.

## Complexity Tracking

> No constitution violations. Empty by design.
