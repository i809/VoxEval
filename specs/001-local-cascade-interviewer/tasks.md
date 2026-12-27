# Tasks: Local Cascade Voice Interviewer

**Input**: Design documents from `/specs/001-local-cascade-interviewer/`

**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/

**Tests**: Included — the spec's success criteria are measured acceptance conditions.

**Organization**: Tasks are grouped by user story so each story stays independently testable.

**Status note (2026-12-08)**: most tasks below are already satisfied by the existing tree; each one
says what to verify. Tasks marked **[OPEN]** are not done yet.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies)
- **[Story]**: Which user story this task belongs to (e.g., US1, US2, US3)
- Every task names the exact file path it touches.

## Path Conventions

Single project: `src/`, `tests/`, `scripts/`, `specs/` at the repository root.

## Phase 1: Setup

- [x] T001 Verify the toolchain and dependency set with `uv sync` against `pyproject.toml` (Python 3.12, Pipecat 1.17, moonshine-voice 0.1.6, LangGraph, FastAPI).
- [x] T002 Configure the environment from `.env.example` into `.env` (`GOOGLE_API_KEY`, voice settings); confirm no voice vendor key is required.
- [x] T003 Provision and warm the local voice models once at startup in `src/voice/assets.py` (`prepare_voice_assets`) and wire it into the `src/main.py` lifespan; verify a missing cache is a startup error, not a call-time download.
- [x] T004 Initialize the SQLite schema and data directories in `src/db.py` (`init_schema`) and verify `data/` and `reports/` are git-ignored.

## Phase 2: Foundational (blocking prerequisites for all stories)

- [x] T005 Implement the streaming STT service in `src/voice/stt.py`: Moonshine streaming on one worker thread, partials, `TranscriptionFrame(finalized=True)`, `set_keyterms`, ordered shutdown.
- [x] T006 Implement the local TTS service in `src/voice/tts.py`: 24 kHz mono PCM frames from the Moonshine engine and immediate cancellation via `cancel_stream`.
- [x] T007 Wire the Pipecat pipeline in `src/bot.py` (`build_pipeline`): transport input → VAD → STT → UserTurnProcessor → orchestrator → TTS → transport output.
- [x] T008 [P] Implement the LangGraph control plane in `src/graph/build.py`, `src/graph/nodes.py` and `src/graph/state.py` (`run_graph(session_id, phase, **payload)`, phases `select`/`evaluate`/`advance`/`redirect`, `AsyncSqliteSaver`).
- [x] T009 [P] Implement the authoritative transcript writer in `src/recorder.py` and the event timeline in `src/observability.py`.
- [x] T010 [P] Implement the `InterviewOrchestrator` bridge in `src/orchestrator.py` (frame handling, `_say`, keyterms sink, barge-in hook).
- [x] T011 Implement the FastAPI server and session store in `src/main.py` (`active_plans`, `/api/prepare`, signaling, pages).
- [x] T012 [P] Build the test harness in `tests/test_voxeval.py`: fake transcriber/stream/engine, frame collector, real `Pipeline` for STT/TTS, and orchestrator fakes for the graph.

## Phase 3: User Story 1 - Complete a spoken technical interview (P1) 🎯 MVP

**Goal**: a prepared candidate talks through every rubric question and the interview closes itself.

**Independent Test**: run a prepared session with a headset; every question is asked, answers are waited for, at most one follow-up per question, closing line at the end.

- [x] T013 [US1] Compile the interview plan in `src/preflight.py` with 3–5 grounded questions; constraints from `data-model.md`: `InterviewPlan.questions` (3–5 items) and `InterviewQuestion.expected_concepts` (2–4 concepts, also the STT keyterms).
- [x] T014 [US1] Speak the opening line and first question verbatim from the graph in `src/orchestrator.py` (`start_interview`); never rephrase `response.core_question`.
- [x] T015 [US1] End the candidate turn only after the final transcript: the orchestrator now defers `UserStoppedSpeakingFrame` handling until a final transcript arrives in `src/orchestrator.py`; covered by `tests/test_voxeval.py::test_orchestrator_defers_turn_until_final_transcript`.
- [x] T016 [US1] Handle every graph status (`ASK_FOLLOWUP`, `REDIRECT`, `SKIP_QUESTION`, `ADVANCE_READY`) and the advance result (`NEXT_QUESTION_READY`, `INTERVIEW_COMPLETE`) in `src/orchestrator.py` (`_handle_answer`, `_advance`), speaking each move verbatim.
- [x] T017 [US1] Record every turn through `src/recorder.py` (`record_candidate_turn`, `record_bot_turn`, `record_interruption`); `data-model.md` `Turn.speaker` is only `candidate`, `bot` or `fsm_event`.
- [x] T018 [US1] Speak the closing line and end the session on `INTERVIEW_COMPLETE` in `src/orchestrator.py` (`_advance`).
- [x] T019 [US1] Cover the turn flow in `tests/test_voxeval.py::test_orchestrator_speaks_graph_moves_and_records` (verbatim opening/ack+question, keyterms, `_q_idx`, turns incl. `fsm_event`).

## Phase 4: User Story 2 - Interrupt the interviewer naturally (P2)

**Goal**: talking over the bot stops audio promptly and records the interruption.

**Independent Test**: speak over a long question; audio stops within 1 s and a `transcript_interruption` event exists.

- [x] T020 [US2] Cancel the active TTS reply on interruption in `src/voice/tts.py` (`_cancel_reply`, `on_audio_context_interrupted`) and emit no further audio for that context.
- [x] T021 [US2] Record the barge-in in `src/orchestrator.py` (`_handle_barge_in`) via `src/recorder.py` (`record_interruption`) plus the `barge_in` observability counter.
- [x] T022 [US2] Cover it in `tests/test_voxeval.py::test_tts_streams_24khz_audio_and_barge_in_cancels`: 24 kHz mono frames, `cancel_stream` called, at most one in-flight frame after interruption.

## Phase 5: User Story 3 - Prepare a grounded interview (P3)

**Goal**: operator material becomes a session with a grounded rubric, and an unprepared start is refused.

**Independent Test**: submit resume text on `/setup`; a session with 3–5 questions opens, and `/start` without a session returns 403.

- [x] T023 [US3] Build the setup form and prepare endpoint in `src/static/setup.html` and `src/main.py` (`/api/prepare`, `PrepareRequest`); return `session_id`, candidate, role and questions.
- [x] T024 [US3] Ingest and index material in `src/preflight.py` + `src/db.py` (chunk → 384-d local embeddings → FTS5 + sqlite-vec, RRF); every question's `source_chunk_id` must resolve to a real chunk.
- [x] T025 [US3] Refuse starts without a prepared session in `src/main.py` (`/start` → 403, `/` → `/setup`).
- [x] T026 [P] [US3] Extract text from uploaded PDF resumes in `src/main.py` (`/api/upload`, max 20,000 chars returned) and cover it in `tests/test_voxeval.py::test_pdf_upload_extracts_text`.

## Phase 6: User Story 4 - Read an evidence-cited scorecard (P4)

**Goal**: after the call, a report scores the candidate with verbatim quotes, or a labelled degraded one.

**Independent Test**: finish a short interview and verify every quote against the transcript.

- [x] T027 [US4] Implement the grader in `src/evaluator.py` with primary → fallback → degraded order; `data-model.md` `EvaluationReport.overall_score` (0.0–5.0), `EvaluationReport.hire_recommendation` (`STRONG_YES`/`YES`/`LEAN_NO`/`NO`), `AnswerEvaluation.score` (0–5) and `QuestionScore.score` (0–5).
- [x] T028 [US4] Verify every citation against the transcript in `src/evaluator.py`; `data-model.md` `QuestionScore.evidence_quote` MUST be an exact substring of a candidate turn (or the explicit no-response marker).
- [x] T029 [US4] Persist JSON and Markdown reports under `reports/` and serve them in `src/main.py` (`GET /api/report/{session_id}`, 404 until ready).
- [x] T030 [P] [US4] Cover the fallback paths in `tests/test_voxeval.py::test_evaluator_fallback_on_429` and `test_evaluator_degraded_report_when_all_models_unavailable`.

## Phase 7: User Story 5 - Operate locally and observe the call (P5)

**Goal**: the operator can see health and quality, and no audio leaves the laptop.

**Independent Test**: run an interview with `ss -tup` open; only text endpoints are contacted and `/observe` shows counters.

- [x] T031 [US5] Keep the voice path local in `src/voice/` and prove it: no audio endpoint, no model download during a call, `local_voice` readiness reported by `src/main.py` (`/api/health`).
- [x] T032 [US5] Expose live signals in `src/main.py` (`/observe`, `/api/metrics`, `/api/observability/summary`, `/api/events`, `/api/sessions`, `/api/evaluation/{session_id}`) backed by `src/observability.py`.
- [x] T033 [US5] Persist the event timeline through `src/observability.py` (`emit`) into the `events` table; `data-model.md` `Event.payload` is a JSON object.
- [x] T034 [US5] Enforce one interview at a time: `src/main.py` reserves `active_calls[pc_id]` before the WebRTC offer await and returns `409` when an interview is already running (`MAX_CONCURRENT_INTERVIEWS`), releasing on bot exit or connection close; covered by `tests/test_voxeval.py::test_second_concurrent_interview_is_refused`.

## Phase 8: Polish & Cross-Cutting Concerns

- [x] T035 Measure the response gap over 20 turns and record p50/p95 in `VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1).md` (SC-002). Measured 2026-12-10 (real graph, n=20): vad_stop→say p50 6.57 s / p95 11.41 s, say→audio p50 0.22 s / p95 0.82 s, total p50 7.08 s / p95 11.82 s. **SC-002 NOT met** (targets 1.5/2.5 s); graph LLM evaluations (1.6–11.4 s) dominate. Local voice alone measures ~1.2 s p50.
- [x] T036 Run a full mock interview and record peak RSS/swap and CPU in `VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1).md` (SC-008). Measured 2026-12-10 on the real server: startup peak 535 MB, prepare peak 545 MB, real browser call (`scripts/ui_smoke.py` PASS, bot audio active) peak 765 MB, avg CPU 11.9%. System swap rose 3.4→3.9 GB including Chrome, so it is not attributable to the server; the server stayed under 0.8 GB of 7.6 GB with available RAM positive throughout.
- [x] T037 Refresh stale docs: `RUNBOOK.md` and `UI_TESTING.md` now describe the local cascade; `project_details.txt` is marked historical and the README points at the current design.
- [x] T038 Remove the legacy `CandidateProfile.voice` field from `src/schemas.py` (and its last sender in `scripts/ui_smoke.py`); the local TTS voice comes from settings.
- [x] T039 Drop the unused Pipecat `google` extra in `pyproject.toml` (`pipecat-ai[silero,webrtc]`), re-ran `uv lock`/`uv sync` (removed 6 unused packages).
- [x] T040 Verify SC-006: the live transcript and the graded transcript are identical. Verified by inspection: `src/evaluator.py` builds its transcript only from the `turns` table (`SELECT question_idx, speaker, content FROM turns WHERE session_id = ?`), the same rows the live view reads; no second transcript exists.
- [ ] T041 [BLOCKED] Measure SC-007: technical-term WER ≤ 12% on the local audio set; record it in `VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1).md`. The labelled WAV set was in `/tmp` and is gone; re-run needs the original audio + references.
- [x] T042 Verify SC-009: at least 90% of prepared sessions produce a rubric whose `source_chunk_id` values resolve to real ingested chunks in `src/preflight.py`. Measured on `data/voxeval.db`: 12/12 sessions and 48/48 questions resolve to ingested chunks (100%, target 90%).
- [x] T043 Run the full proof: `pytest` 21 passed, `scripts/verify.py` OK, and the real-audio smoke (WAV → VAD → STT → turn → orchestrator → TTS; spoke only after a final, TTS first audio 257 ms after the say) plus the separate TTS barge-in probe (0.00 s audio after interruption).
- [x] T044 Fix TTS reply race in `src/voice/tts.py`: each reply now owns its stop event (previously a new reply cleared the shared flag and un-cancelled the previous producer, causing 24 no-audio contexts and 3.4–4.8 s TTFA outliers in the T035 harness). Verified: 0 no-audio contexts and 20/20 paired turns in the full T035 run; `test_tts_streams_24khz_audio_and_barge_in_cancels` still passes.
- [x] T045 Bound interactive LLM retries in `src/graph/nodes.py` (`max_retries=1`, was client default 6): 503 spikes now fall back to heuristic/template evaluation instead of stalling the turn. Covered by `tests/test_voxeval.py::test_graph_llm_bounds_retries_for_turn_latency`; 6-turn re-check still p50 6.9 s total, so SC-002 remains not met on base LLM latency.
- [x] T046 Heuristic-first evaluation in `src/graph/nodes.py`: decisive heuristic results skip the LLM; ambiguous answers race it against `EVAL_LLM_TIMEOUT_SECS=1.0` with heuristic fallback, follow-up generation against `FOLLOWUP_LLM_TIMEOUT_SECS=1.0` with template fallback. Covered by decisive/deadline/fast-LLM tests; 20-turn re-measure total p50 3.63 s / p95 6.74 s (was 7.08/11.82 s). SC-002 still not met; meeting p95 2.5 s needs the in-turn LLM removed entirely.
- [x] T047 Shrink in-turn LLM deadlines to 0.3 s (`EVAL_LLM_TIMEOUT_SECS`/`FOLLOWUP_LLM_TIMEOUT_SECS` in `src/graph/nodes.py`). 20-turn re-measure: total p50 3.78 s / p95 7.29 s, statistically unchanged from the 1 s deadlines (3.63/6.74 s); 26 deadline hits, 14 templated follow-ups, 0 no-audio contexts. Run-to-run variance and non-LLM segments dominate; SC-002 still not met.
- [x] T048 Restore LLM-primary evaluation in `src/graph/nodes.py` after user UI feedback: remove heuristic-decisive skip, raise both LLM deadlines to 10 s safety bounds (`EVAL_LLM_TIMEOUT_SECS`/`FOLLOWUP_LLM_TIMEOUT_SECS`); heuristic/template remain fallbacks on timeout/error. Grounded LLM follow-ups verified in harness (0 template fallbacks). SC-002 deprioritized by explicit user decision.
- [x] T049 Fix fragmented answers and ignored candidate questions: accumulate STT finals across VAD segments within a turn in `src/orchestrator.py` (deferred-turn handling preserved), raise VAD `stop_secs` to 0.6 in `src/bot.py`, and answer repeat/clarify/identity meta-questions directly (`candidate_meta_question` event) without evaluating them. Covered by accumulation and meta-question tests.
- [x] T050 Turn coalescing in `src/orchestrator.py`: finals accumulate and evaluation is debounced by `_COALESCE_SECS=1.5` of quiet (new speech cancels the flush), so fragmented answers become one evaluated turn instead of back-to-back bot replies. Planner prompt now requires one focused question (≤30 words, no compound/preamble asks) and follow-up prompt paraphrases instead of quoting possibly-garbled transcript. Covered by coalescing test.
- [x] T051 Planner resilience in `src/preflight.py`/`src/main.py`: model fallback chain (planner → grader fallback model, 2 attempts each), deterministic local plan from indexed chunks when all models fail (`planner_fallback` event), and prepare returns clean 503 JSON instead of a 500 traceback on exhausted planner errors. Covered by fallback-chain, local-plan and endpoint tests; live browser smoke PASS.
- [x] T052 Single-call turn evaluation in `src/graph/nodes.py`/`src/schemas.py`: one structured call returns score + concepts + `followup_draft` (reused by `generate_followup`, no second round-trip on the LLM path); LLM client cached per (model,key) with `max_output_tokens=256`; deadlines 10s->6s; per-call `llm_ms`/`groq_ms` timing logs. Adaptive coalesce in `src/orchestrator.py` (0.8s clean sentence-final vs 1.5s fragments) and rotating ack variants. Covered by draft-reuse, clean-flush and existing graph tests.
- [x] T053 Fast interactive LLM via Groq (`qwen/qwen3.8-27b`, `src/graph/nodes.py`): measured on this machine n=6 TTFT p50 485ms total 489ms JSON 6/6 vs Gemini Flash-Lite 2050ms/2220ms (2/6 calls 503); gpt-oss-20b rejected (JSON 3/6). Chain: Groq -> Gemini -> heuristic; `GROQ_API_KEY` in .env enables, empty disables. Real-node integration + parse/primary/fallback tests; suite 35 passed; browser smoke PASS.
- [x] T054 Accuracy measurements: Groq-vs-Gemini eval agreement 7/9 exact (mean |diff| 0.22, max 1; Gemini 503 on 3/12 despite retry) — Groq primary stands, Gemini grader remains report of record. Word-boundary token matching in `_heuristic_evaluation` (kills substring false positives like 'term' in 'determine'); direct heuristic tests added.
- [x] T055 Voice + WER spikes (scripts in /tmp/opencode): Kokoro af_heart and Piper-high provisioned/measured via the Moonshine engine but RTF ~3x slower than real-time on this CPU (first chunk ~1.9s) — disqualified for live turns; cached medium voices (amy/ryan/joe) RTF 0.4-0.6, A/B wavs saved for listening choice, default left unchanged. Synthetic-speech WER: small_streaming 0.176, +keyterms 0.162, medium_streaming+keyterms 0.162 (n=68 words, Piper TTS refs; jargon errors persist e.g. 'WAL fsyncs'->'Wolf sinks') — keep small_streaming; real-audio WER (T041) still blocked on labelled real recordings.
- [x] T056 Default TTS voice switched to `piper_en_US-amy-medium` in `src/config.py` (already cached; `prepare_voice_assets()` verified loadable). Picked on measured pace/pauses/dynamics among the speed-safe medium voices; high/kokoro remain disqualified on this CPU (T055). Revert is one config line.
- [x] T057 Remove heuristic/template evaluation (user request): `_heuristic_evaluation`/`_token_present` deleted from `src/graph/nodes.py`; LLM failure now yields an explicit `degraded` evaluation and the graph returns `ASK_REPEAT` (candidate asked to repeat; second failure skips neutrally) instead of inventing a score. Templated follow-up fallback removed too.
- [x] T058 Meta-intent handling from the 2026-12-15 live session: definition/clarify requests ("what is SSRF", "elaborate", "what exactly do you mean") and "I don't know" route to a new graph `meta` phase (`answer_meta`, Groq→Gemini→template) that explains in plain words and re-asks, or gives one hint and offers to move on; two consecutive dont-knows advance. Redirect/skip bridges rotate and never speak raw planner topics (typos like 'secutiy' were read aloud). Verified by graph meta test + orchestrator meta test.
- [x] T059 Delivery naturalness: ack and question are spoken as separate TTS utterances (`_say_parts`) with one combined transcript turn; `tts_speed` 0.95; planner prompt now demands a ≤15-word opener without 'dive into', expanded acronyms, no raw code identifiers in spoken text.
- [x] T060 Barge-in hygiene: `_handle_barge_in` debounces to one recorded interruption per 1.2s (the 2026-12-15 session logged 8 barge_ins, several in bursts during bot speech).
- [x] T061 Groq Orpheus cloud voice wired as `tts_provider=groq` (`src/voice/groq_tts.py`, `GroqOrpheusTTSService`): WAV from Groq decoded/resampled to 24kHz, chunked with cancellation, automatic fallback to local Piper on any failure. Activates once the Orpheus terms are accepted at console.groq.com (currently still required, so the local voice serves).
- [x] T062 Planner-outage safety (2026-12-15 session `729ba2be`): `compile_interview_plan` now falls through to Groq JSON planner (`_groq_planner`, validated `InterviewPlan`) when Gemini is missing/down, before the local fallback; `_fallback_plan` strips `[file]` tags, emails, URLs and phone numbers, prefers substantive chunks over resume header chunks, builds verb-based questions from sanitized concepts, and opening lines never repeat topics. Verified live Groq planner output + sanitized fallback on the broken session chunks (0 PII leaks) + 3 regression tests (41 total pass).

### Fix Iteration — session `16c22f62` (IMPLEMENTED 2026-12-16)

Plan: `specs/001-local-cascade-interviewer/fix-plan.md`. Confirmed by the user and implemented; proof below each task.

- [x] T063 [P0] Reset `redirect_count` per question and add `completed` terminal state in `src/graph/state.py` + `src/graph/nodes.py`; regression test off-topic Q1/Q2 both redirect, second off-topic skips. Test: `test_graph_redirect_budget_resets_per_question`, `test_graph_completes_terminally_after_last_question`.
- [x] T064 [P0] Add post-completion guard in `src/orchestrator.py` so late candidate turns never re-evaluate or repeat the closing line; regression test. Tests: `test_orchestrator_ignores_turns_after_completion`, `test_orchestrator_speaks_closing_line_once`.
- [x] T065 [P1] Track `BotStartedSpeakingFrame`/`BotStoppedSpeakingFrame` in `src/orchestrator.py`; record at most one `barge_in` + `transcript_interruption` per bot utterance and none when bot is silent; test. Test: `test_barge_in_recorded_once_per_bot_utterance`.
- [x] T066 [P1] Extract concise technical keyterms from question/concepts/topic in `src/orchestrator.py` and pass those to STT `set_keyterms` (keep short product/acronym terms); test. `_extract_keyterms` + `test_keyterms_are_concise_technical_terms`.
- [x] T067 [P1] Add single-focus follow-up rules + validation/retry in `src/graph/nodes.py` (one question, ≤25 words, one missing concept, reject compound drafts); test. `FOLLOWUP_RULES`, `_valid_followup`, retry narrowed to `missing[0]`; test `test_compound_followup_is_rejected_and_retried_single_focus`.
- [x] T068 [P1] Add Groq JSON grader fast path + strict deadlines/bounded retries before degraded report in `src/evaluator.py`; tests for Groq success and timeout fallback. `_groq_grade`, 45 s total budget; tests `test_evaluator_groq_fast_path_skips_gemini`, `test_evaluator_groq_timeout_degrades_quickly`.
- [x] T069 [P2] Grader prompt: strongest evidence quote per question; planner prompt: align `expected_concepts` with `core_question` and avoid impossible claims; tests/manual check. Prompt contracts updated in `src/evaluator.py` and `src/preflight.py`; covered by existing prompt-path tests, live quality still needs a session.
- [x] T070 [P1] Add regression tests, run full pytest suite, prepare/finish a short live smoke and inspect events/report latency; record results. 9 new regression tests; full suite `50 passed`; offline stack check `scripts/verify.py` OK. Live call smoke not run in this session (no candidate audio); to be done on the next prepared call.

## Dependencies

- T001–T004 → T005–T012 → T013–T019 (US1) → T020–T022 (US2) → T023–T026 (US3) → T027–T030 (US4) → T031–T034 (US5) → T035–T070.
- US3 and US4 can be worked in parallel with US2 once the foundational phase is done (different files).
- T015 is a prerequisite for accepting T035 (latency cannot be trusted while a turn may use stale text).

## Parallel Execution Examples

- Foundational: T005 (`src/voice/stt.py`) and T006 (`src/voice/tts.py`) in parallel; T012 after both.
- US3: T026 (`/api/upload` in `src/main.py`) in parallel with T024 (`src/db.py` indexing) once T023 lands.
- US4: T030 (test file) in parallel with T029 (report serving) after T027/T028.

## Implementation Strategy

MVP = US1 (a complete spoken interview with the local voice stack). Then US2 (barge-in) makes it
usable, US3 prepares real sessions, US4 produces the scorecard, US5 makes it operable. Polish closes
the measured acceptance gaps before the feature is declared done.
