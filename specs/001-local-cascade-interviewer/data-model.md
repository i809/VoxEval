# Data Model: Local Cascade Voice Interviewer

Entities as they exist in the running system (`src/schemas.py` contracts, `src/db.py` SQLite
schema). Field names are canonical; validation rules come from the Pydantic fields or the schema.

## Session

One prepared interview. Table `sessions`.

| Field | Type | Rules |
|-------|------|-------|
| `session_id` | TEXT | PK, 8-character UUID prefix |
| `candidate_name` | TEXT | NOT NULL |
| `role_title` | TEXT | NOT NULL |
| `source_uri` | TEXT | NOT NULL; origin of the material |
| `interview_plan_json` | TEXT | NOT NULL; serialized InterviewPlan |
| `status` | TEXT | default `ready` |
| `created_at` | TIMESTAMP | default current time |

## InterviewPlan

Compiled rubric, stored in the session row and in `active_plans` during a call.

| Field | Type | Rules |
|-------|------|-------|
| `candidate_name` | str | required |
| `role_title` | str | required |
| `context_summary` | str | required |
| `questions` | list[InterviewQuestion] | 3–5 items |
| `profile` | CandidateProfile or null | optional |
| `opening_line` | str | default `""` |

## InterviewQuestion

| Field | Type | Rules |
|-------|------|-------|
| `question_id` | str | short slug |
| `topic` | str | required |
| `core_question` | str | spoken verbatim |
| `expected_concepts` | list[str] | 2–4 concepts; also the STT keyterms |
| `followup_probe` | str | one follow-up, max |
| `source_chunk_id` | int | grounding chunk |
| `evidence_signals` | list[str] | default empty |
| `followup_strategy` | str | default empty |
| `question_intent` | str | default empty |
| `source_chunk_ids` | list[int] | default empty |

## CandidateProfile

| Field | Type | Rules |
|-------|------|-------|
| `name`, `role_title`, `seniority`, `company` | str | default `""` |
| `resume_text`, `jd_text` | str | default `""` |
| `focus_topics`, `avoid_topics` | list[str] | default empty |
| `persona` | str | default: warm senior staff engineer |

## Chunk

Retrieved source material. Table `chunks` plus `chunks_fts` (FTS5) and `chunks_vec` (sqlite-vec).

| Field | Type | Rules |
|-------|------|-------|
| `chunk_id` | INTEGER | PK autoincrement |
| `session_id` | TEXT | FK → sessions |
| `source_file` | TEXT | NOT NULL |
| `content` | TEXT | NOT NULL |
| embedding | float[384] | cosine distance, partitioned by session |

## Turn

Authoritative transcript row. Table `turns`; write-only in normal operation.

| Field | Type | Rules |
|-------|------|-------|
| `turn_id` | INTEGER | PK autoincrement |
| `session_id` | TEXT | NOT NULL |
| `question_idx` | INTEGER | NOT NULL |
| `speaker` | TEXT | `candidate`, `bot`, or `fsm_event` |
| `content` | TEXT | NOT NULL; bot text is exactly what was spoken |
| `created_at` | TIMESTAMP | default current time |

## Event

Durable operational timeline. Table `events`.

| Field | Type | Rules |
|-------|------|-------|
| `event_id` | INTEGER | PK autoincrement |
| `session_id` | TEXT | nullable |
| `kind` | TEXT | e.g. `graph_evaluation`, `question_advanced`, `barge_in`, `transcript_interruption`, `handshake` |
| `payload` | TEXT | JSON object, default `{}` |
| `duration_ms` | REAL | nullable |
| `created_at` | TIMESTAMP | default current time |

## Evaluation

Per-session quality signals. Table `evaluations`, keyed by `session_id`.

| Field | Type | Rules |
|-------|------|-------|
| `session_id` | TEXT | PK |
| `rubric_coverage` | REAL | 0.0–1.0 |
| `questions_advanced`, `tool_calls`, `rag_hits`, `asr_turns` | INTEGER | counts, default 0 |
| `rag_avg_ms`, `asr_avg_ms`, `avg_turn_e2e_ms` | REAL | milliseconds |
| `grader_attempts`, `grader_fallbacks` | INTEGER | counts |
| `degraded` | INTEGER | 0/1 |
| `overall_score` | REAL | nullable |
| `hire_recommendation` | TEXT | nullable |
| `followups_asked`, `barge_ins`, `asr_failures` | INTEGER | default 0 |
| `evidence_grounded_rate` | REAL | fraction of citations verbatim in the transcript |

## AnswerEvaluation

Structured per-answer result from the graph.

| Field | Type | Rules |
|-------|------|-------|
| `concepts_covered`, `concepts_missing` | list[str] | default empty |
| `score` | int | 0–5 inclusive |
| `off_topic` | bool | default false |
| `rationale` | str | default `""` |

## QuestionScore

| Field | Type | Rules |
|-------|------|-------|
| `question_id` | str | must match a plan question |
| `topic` | str | required |
| `score` | int | 0–5 inclusive |
| `evidence_quote` | str | MUST be an exact substring of a candidate turn (or the explicit no-response marker) |
| `grounded_chunk_id` | int | must reference an ingested chunk |
| `strengths`, `gaps` | list[str] | required |

## EvaluationReport

| Field | Type | Rules |
|-------|------|-------|
| `session_id` | str | required |
| `candidate_name`, `role_title` | str | required |
| `overall_score` | float | 0.0–5.0 |
| `hire_recommendation` | enum | `STRONG_YES`, `YES`, `LEAN_NO`, `NO` |
| `executive_summary` | str | required |
| `question_breakdown` | list[QuestionScore] | one per graded question |

## Relationships and invariants

- Session 1–N Chunks, 1–N Turns, 1–N Events, 0–1 Evaluation, 0–1 Report.
- Turns are append-only; corrections are overlays, never edits (spec FR-009/FR-013).
- `question_idx` on a turn matches the question being discussed when it was recorded.
- A follow-up is terminal for its question: the next `fsm_event` only appears after it is answered
  or skipped (spec FR-007).
- Report citations must resolve in `turns` where `speaker='candidate'` (spec FR-013).
