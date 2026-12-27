# Research: Usable End-to-End Interview UI

## R1. UI stack
- **Decision**: keep server-served HTML + vanilla JS/CSS on the shared `app.css` design system.
- **Rationale**: five first-party pages already exist and passed a real browser smoke; adding React/Vite would introduce a Node build chain and new deploy surface for no acceptance gain.
- **Alternatives considered**: React SPA (rejected — build chain, no state complexity to justify it), HTMX (rejected — one extra dependency for WebRTC-driven JS that already exists).

## R2. Rubric review seam
- **Decision**: show the rubric from the existing `/api/prepare` response (candidate, role, questions with `core_question` and `expected_concepts`) on a review view before entering `/interview/{id}`; no server-side draft state.
- **Rationale**: the stored plan in `sessions.interview_plan_json` is authoritative and already returned by `/api/prepare`; a draft table or extra API would duplicate state.
- **Alternatives considered**: editable rubric (rejected — mid-iteration scope expansion and would create a second source of truth).

## R3. Call state, progress and recovery
- **Decision**: extend `/api/sessions/{id}` with `question_count` and `report_ready` (already implemented), poll `/api/sessions/{id}/turns?after=` for live transcript and bot-turn progress, and drive reconnect/retry from `interview.js`.
- **Rationale**: one authoritative transcript recorder and one FSM already own state; the browser stays a thin view with an explicit retry action on `disconnected`/`failed`/mic errors.
- **Alternatives considered**: WebSocket push for transcript (rejected — extra protocol and server state for a 1.5 s poll that already works).

## R4. Report downloads and retry
- **Decision**: add `download` attributes for JSON/Markdown links and a manual "Check again" action when automatic polling expires.
- **Rationale**: `/api/report/{id}` serves JSON inline and `/api/report/{id}/markdown` serves a downloadable file; adding the attribute fixes UX without changing HTTP semantics. Manual retry avoids a false permanent failure if grading takes longer than the poll window.

## R5. Verification
- **Decision**: update `scripts/ui_smoke.py` to submit the real `/setup` form (agent-browser + fake mic), review the rubric, join, observe transcript, end, and reach the scorecard; keep pytest for route contracts.
- **Rationale**: the current smoke calls `/api/prepare` over HTTP, so form and review regressions are invisible to it.

## R6. Skills used
- **Installed earlier**: `frontend-design` (visual direction), `accessibility` (WCAG 2.2), `webapp-testing` (browser testing), `codebase-design` (seam discipline).
- **To install on implementation**: `addyosmani/agent-skills@frontend-ui-engineering` (104.5K installs) for forms, states and responsive behavior.
- **Rejected**: WebRTC/dashboard skills with 1–100 installs from unverified authors.
