# Fix Plan: Interview Reliability & Voice Quality

**Feature**: `001-local-cascade-interviewer` · **Date**: 2026-12-15 · **Status**: IMPLEMENTED 2026-12-16 (T063–T070) — user confirmed; verification recorded in `tasks.md`

**Evidence**: `data/voxeval.db` session `16c22f62`, `reports/16c22f62.md`

**Spec Kit workflow**: Plan/tasks artifacts updated for this iteration (T063–T070); implementation and proof are recorded in `tasks.md`.

## Summary

The live run produced a usable rubric but exposed lifecycle, state-reset, barge-in, STT, follow-up, and report-generation gaps. This fix iteration is split into:

- **P0 / correctness**: reset redirect state per question; stop evaluating turns and repeating the closing line after completion.
- **P1 / interaction & speed**: accurate barge-in counting; concise technical keyterms for STT; single-focus follow-ups; Groq first + deadline-bounded final report.
- **P2 / report & rubric quality**: evidence selection in the final report and rubric/concept alignment in the planner.

No new runtime dependencies or database migrations. Voice remains local (only text calls use cloud keys).

## Technical Context

- **Language/Stack**: Python 3.12, FastAPI, Pipecat 1.17, LangGraph SQLite checkpointer, SQLite WAL, Pydantic 2.
- **Voice path**: unchanged — local VAD/STT/TTS; candidate audio never leaves the host.
- **Text reasoning**: existing Groq (`GROQ_API_KEY`, `qwen/qwen3.8-27b`) and Gemini fallback paths.
- **Affected files**: `src/graph/state.py`, `src/graph/nodes.py`, `src/orchestrator.py`, `src/evaluator.py`, `src/preflight.py`, `tests/test_voxeval.py`, plus spec plan/task notes.
- **No external contract changes**: HTTP routes, JSON report shape, and DB tables stay unchanged. Internal graph state gains a terminal marker (`completed`), and `events` will show fewer duplicate barge-in rows.

## Constitution Check

| Principle | Gate | Impact | Status |
|---|---|---|---|
| I. Local-First Voice | No audio leaves host; models load once | No change to voice path; keyterms only improve local decoding | PASS |
| II. One Source of Truth | Transcript/FSM evidence stays authoritative | Post-completion guard preserves final transcript; no shadow state | PASS |
| III. Orchestrator Owns Every Utterance | No duplicate/mis-timed bot turns | Stops repeated closing line; tracks bot playback state | PASS |
| IV. Evidence-Grounded, Citation-Verified | Rubric and report quotes remain grounded | Planner rubric alignment + grader evidence-selection instructions | PASS |
| V. Measured on Our Hardware | Decisions verified with tests and event timing | Regression tests + report deadline target | PASS |

## Work Packages

### WP1 (P0) — Reset redirect budget per question and add terminal state
**Files**: `src/graph/state.py`, `src/graph/nodes.py`

**Observed**: `redirect_count` persisted from Q2 (`13:09:10`) into Q3/Q4, causing Q3 (`13:10:40`) and Q4 (`13:10:43`) to skip on their first off-topic answer and escalating the count into a terminal skip.

**Design**:
- Add `completed: bool` to `InterviewState`.
- In `decide_transition`'s `advance` branch, return `redirect_count: 0` for the next question and `completed: True` + `question_idx: total` on conclusion.
- Reset `redirect_count: 0` in `select_question` as well.
- Short-circuit evaluation/transition paths when `state.get("completed")` is true (defense in depth).

**Acceptance / proof**:
- Graph test: off-topic answer on Q1 → `REDIRECT`; off-topic on Q2 → `REDIRECT` again (not `SKIP_QUESTION`); second off-topic on same question → `SKIP_QUESTION`.
- Concluding the last question sets `completed=True`; another evaluate call does not emit a new question.

### WP2 (P0) — Ignore candidate turns after interview completion
**Files**: `src/orchestrator.py`

**Observed**: After the closing line at `13:10:43`, candidate `"School."` at `13:11:06` was evaluated and the closing line was spoken a second time.

**Design**:
- Add `self._completed = False`; set it when `INTERVIEW_COMPLETE` is spoken.
- At the start of `_handle_answer`, if completed: record/stop processing without evaluating or speaking (clear pending buffers and ignore late turns).
- Guard `_advance` so a second `INTERVIEW_COMPLETE` cannot be emitted for the same session.

**Acceptance / proof**:
- Orchestrator test: after last-question skip/completion, a further candidate answer produces no extra bot turn, graph evaluation, or closing line.

### WP3 (P1) — Record barge-ins only while the bot is speaking, once per utterance
**Files**: `src/orchestrator.py`

**Observed**: 12 `barge_in`/`transcript_interruption` events in session `16c22f62`; repeated identical interrupted speech on Q1/Q2, and one barge-in at `13:11:02` after the closing speech had already ended.

**Design**:
- Listen for `BotStartedSpeakingFrame` / `BotStoppedSpeakingFrame` in `process_frame` to track an actual bot-speech window.
- Maintain `self._barge_in_recorded`; reset it in `_say_parts` / on a new bot start frame.
- In `_handle_barge_in`, ignore `InterruptionFrame` when the bot is not speaking or when this bot utterance already recorded an interruption; keep the 1.2s safety debounce as a secondary guard.
- Preserve TTS cancellation behavior; only recording/counting semantics change.

**Acceptance / proof**:
- Test sends repeated interruption frames during one bot utterance: exactly one `barge_in` + `transcript_interruption` recorded.
- Interruption frame after `BotStoppedSpeakingFrame` records nothing.
- Existing barge-in cancellation test remains green.

### WP4 (P1) — Send concise technical keyterms to STT
**Files**: `src/orchestrator.py` (helper), `src/voice/stt.py` (only if normalization belongs there)

**Observed**: Full rubric phrases were sent via `set_keyterms`; transcripts corrupted `ParadeDB`/`RRF` → `"25 He would search… rr f fallback"`, `VAD` → `"intern Vad"`, `LangGraph` → `"G, d, s.."`.

**Design**:
- Add a deterministic keyterm extractor over `core_question + expected_concepts + topic`:
  - acronyms (`BM25`, `HNSW`, `RRF`, `VAD`, `GPU`, `SQL`, `HMAC`), CamelCase/mixed product terms (`ParadeDB`, `pgvector`, `LangGraph`, `ComfyUI`, `Qwen3`, `A10G`, `Modal`, `SQLite`), and short parenthetical glossary terms;
  - dedupe, drop filler/stopwords, cap the list (e.g., ≤20 terms).
- `_set_keyterms` receives this concise list instead of raw concept sentences in `start_interview` and `_advance`.
- Keep `SttService.set_keyterms` limit/behavior unchanged unless tests show it needs normalization.

**Acceptance / proof**:
- Unit test for Q1 terms contains `ParadeDB`, `BM25`, `pgvector`, `HNSW`, `RRF`; Q3 terms contain `LangGraph`, `SQLite`, `VAD`, `ComfyUI`/`HMAC` from the plan/concepts.
- Orchestrator keyterm test updated to assert derived terms; no full sentence phrases sent.

### WP5 (P1) — Enforce single-focus follow-up questions
**Files**: `src/graph/nodes.py`

**Observed**: Q3 follow-up was `"How do you ensure zero-latency barge-in handling while maintaining a durable audit trail?"` — compound and unrealistic.

**Design**:
- Share one follow-up rule block across `_groq_evaluate`, the Gemini evaluate prompt, and `generate_followup`.
- Rules: exactly one question mark, ≤20–25 words, one missing concept only, no compound joins (`while`, `also`, “and …?”), no lecturing, answerable from the candidate’s experience.
- Validate drafted follow-ups before speaking: reject invalid/compound/too-long drafts; retry once with only `missing[0]`; if still invalid, return `""` and advance rather than fabricate a template.

**Acceptance / proof**:
- Test that a compound draft is rejected/regenerated from the single missing concept.
- Existing follow-up grounding / single-probe tests remain green.

### WP6 (P1) — Fast, deadline-bounded final report
**Files**: `src/evaluator.py`

**Observed**: `call_closed` at `13:11:15`; `evaluation_saved` at `13:13:21` (~2m06s), because `generate_final_report` is Gemini-only with SDK retries and no explicit timeout.

**Design**:
- Add a Groq JSON-mode grader path (`GROQ_API_KEY`, existing model) that validates `EvaluationReport` with schema instructions, mirroring `_groq_planner`.
- Wrap each provider attempt in `asyncio.wait_for` with a strict per-provider/total budget; fall through Groq → Gemini models → degraded local scorecard.
- Do not retry transient failures past the deadline; preserve exact-degraded-report behavior on total failure.

**Acceptance / proof**:
- Test Groq grader success (Gemini not called) and timeout → degraded report within bounded time.
- All grader-unavailable tests remain green; live report target under ~30s after call close.

### WP7 (P2) — Report evidence selection and planner rubric alignment
**Files**: `src/evaluator.py`, `src/preflight.py`

**Observed**:
- Q3 report strengths were based on the VAD answer but `evidence_quote` was `"I'm not sure how to answer that."`.
- Planner rubric had Q2 concepts (15.1 GB memory peak) not asked by the cold-start question, and Q3 concepts (SQLite/barge-in) not aligned with the LangGraph state-transition question.

**Design**:
- Grader prompt: include candidate turns grouped by question; require each `evidence_quote` to be the strongest candidate line supporting the score/strengths (not a later “I don’t know” when a substantive attempt exists), while keeping exact-substring requirement.
- Planner prompt: require each `expected_concepts` item to be directly needed to answer its `core_question`, concrete, concise, and include valid alternative mechanisms; no impossible phrases like “zero audio latency”; follow-up probes must target one concept.
- Keep schema unchanged.

**Acceptance / proof**:
- Prompt-rule tests (string contract) + existing evaluator/planner tests; manual re-run of one prepared session to inspect plan rubric and report quote consistency.

## Validation Plan (after confirmation)

```bash
cd /home/armas/Desktop/projects/duplex_interviewer
PYTHONPATH=. .venv/bin/python -m pytest tests/test_voxeval.py -q
```

Focused regression tests to add in `tests/test_voxeval.py`:
1. Redirect budget resets per question + terminal state.
2. No duplicate closing / no evaluation after completion.
3. One barge-in per bot utterance; none when bot is silent.
4. Concise keyterms derived from question + concepts.
5. Compound follow-up rejection + single-concept retry.
6. Groq grader success and timeout-bounded degraded fallback.

Live check after tests:
- Prepare a fresh session, complete/exit a short call, verify `/api/report/<session_id>` is ready quickly, and inspect `events` for barge-in counts and no post-completion `graph_evaluation` rows.

## Task Breakdown (unchecked in `tasks.md`; implement only after confirmation)

| Task | Work | Files | Depends |
|---|---|---|---|
| T063 | WP1 graph redirect reset + completed state | `src/graph/state.py`, `src/graph/nodes.py` | — |
| T064 | WP2 orchestrator post-completion guard | `src/orchestrator.py` | T063 |
| T065 | WP3 barge-in speaking-window dedupe | `src/orchestrator.py` | T064 |
| T066 | WP4 concise STT keyterm extraction | `src/orchestrator.py` | — |
| T067 | WP5 single-focus follow-up guard | `src/graph/nodes.py` | — |
| T068 | WP6 Groq grader fast path + deadlines | `src/evaluator.py` | — |
| T069 | WP7 report evidence + planner rubric prompts | `src/evaluator.py`, `src/preflight.py` | — |
| T070 | Regression tests, full suite, live smoke verification | `tests/test_voxeval.py` | T063–T069 |

## Risks / Notes

- `BotStarted/StoppedSpeakingFrame` are transport-emitted upstream frames; tests must drive them around interruption frames to avoid timing assumptions.
- Groq grader schema validation must fall back cleanly on malformed JSON; no invented scores.
- Prompt tweaks are probabilistic; tests assert contracts/guards, and live smoke checks report quality.
- All changes stay in the existing feature; re-run full suite and live smoke before marking any task done.
