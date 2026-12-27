# Tasks: Usable End-to-End Interview UI

**Feature**: `002-usable-end-to-end-ui` · **Status**: IMPLEMENTED 2026-12-27 (awaiting user confirmation before commit/push).

Proof: 53 pytest tests pass; `scripts/verify.py` OK; `scripts/ui_smoke.py` PASS (real form → rubric review → call → transcript → end → scorecard); JS syntax check OK; structural a11y check PASS on all 5 pages.

## Phase 1: Setup

- [x] T071 Install `addyosmani/agent-skills@frontend-ui-engineering` into `.agents/skills/` (via `npx skills add`) and update `skills-lock.json`; no product code changes.

## Phase 2: Operator Flow (US1)

- [x] T072 Add a rubric review step in `src/static/setup.html` + `src/static/setup.js`: after `/api/prepare` succeeds, show candidate name, role, question count, each `core_question` and `expected_concepts`, with "Start interview" → `/interview/{id}` and "Prepare another" back to the form; keep inline error messages and preserve inputs on failure. Uses the existing `/api/prepare` response; no new endpoint or table.
- [x] T073 Add route/contract test in `tests/test_voxeval.py` asserting the setup page includes the rubric review elements and that `/interview/{id}` and `/api/sessions/{id}` remain reachable for a prepared session. `test_ui_review_retry_and_shared_design_contracts`.

## Phase 3: Interview Room (US2)

- [x] T074 Extend `src/static/interview.html` + `src/static/interview.js`: show current question progress (from `/api/sessions/{id}` `question_count` and recorded bot turns), show a live speaking indicator, handle `disconnected`/`failed` with a working "Retry connection" button for the same session, and show a specific mic-permission/device-unavailable message. Do not create a new session on retry.
- [x] T075 Add test coverage in `tests/test_voxeval.py` for `/api/sessions/{id}` fields (`question_count`, `active_call`, `report_ready`) and incremental `/turns?after=` used by progress, plus a JS syntax check. `test_session_detail_and_incremental_turns`, `test_ui_review_retry_and_shared_design_contracts`, `node --check` on all JS.

## Phase 4: Scorecard & Consistency (US3, US4)

- [x] T076 Update `src/static/report.html` + `src/static/report.js`: add `download` attributes to JSON/Markdown links and a manual "Check again" retry button after the automatic poll window; remove any `href="#"` placeholders.
- [x] T077 Unify `src/static/observe.html` (+ `observe.js`) onto `/static/app.css` and the shared navigation/wordmark while preserving its live metrics, events and scorecard sections; verify no inline conflicting theme remains.

## Phase 5: Launch & End-to-End Proof (US5)

- [x] T078 Add `run.sh` (env validation via `.env`, `uvicorn src.main:app`, clear host/port/error messages) and update `quickstart.md`/`README.md` launch instructions. `run.sh` created; `quickstart.md` uses `./run.sh`.
- [x] T079 Update `scripts/ui_smoke.py` to drive the real `/setup` form → rubric review → `/interview/{id}` → Join → transcript → End → scorecard; run full pytest suite, `scripts/verify.py`, browser smoke, and an accessibility/keyboard pass (labels, focus, contrast, reduced motion). Proof: pytest 53 passed; `verify.py` OK; `ui_smoke.py` PASS; JS syntax OK; structural a11y check PASS on all 5 pages.

## Dependencies

- T071 → T072–T079 (skill guidance).
- T072, T074, T076, T077 are independent UI slices; T079 depends on all of them.

## Acceptance

All acceptance scenarios and success criteria in `spec.md` (SC-001…SC-006) verified before marking any task done.
