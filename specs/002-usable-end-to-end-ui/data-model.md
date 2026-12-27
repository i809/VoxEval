# Data Model: Usable End-to-End Interview UI

No new tables, columns, indexes or migrations. This feature reuses existing entities.

## Existing Entities

- **Session** (`sessions`): `session_id`, `candidate_name`, `role_title`, `source_uri`, `interview_plan_json`, `status`, `created_at`. The stored `interview_plan_json` is the source for rubric review and `question_count`.
- **Turn** (`turns`): `turn_id`, `session_id`, `question_idx`, `speaker`, `content`, `created_at`. `turn_id` is the incremental cursor for live transcript polling and bot-turn progress.
- **Scorecard** (`reports/<session_id>.json` and `.md`): overall score, recommendation, executive summary and per-question evidence. File presence is the `report_ready` signal.
- **Event** (`events`): timestamped operational log read by `/observe`.

## State Transitions (UI view only)

- `prepared` → rubric review → `joined` (WebRTC connected) → `ended` (call closed, grading in progress) → `scorecard ready`.
- Failure branches: `mic denied`, `connection failed/dropped` (retry back to `joined` without creating a new session), `grading pending` (manual retry).

All interview state transitions remain owned by the LangGraph FSM; the UI never writes state directly.
