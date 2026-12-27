# Contracts: Local Cascade Voice Interviewer

Interface contracts the implementation must keep. HTTP routes are declared in `src/main.py`;
internal contracts are the seams between the voice pipeline, the orchestrator and the graph.

## HTTP API

All JSON unless noted. The prebuilt client uses `/start` → `/sessions/{sessionId}/api/offer`.

| Method | Path | Request | Response |
|--------|------|---------|----------|
| GET | `/` | — | Redirect to `/setup` (preparation screen) |
| GET | `/setup` | — | HTML setup form |
| GET | `/observe` | — | HTML observability dashboard |
| POST | `/api/upload` | multipart PDF | `{"text": "<extracted text, max 20000 chars>"}` |
| POST | `/api/prepare` | `PrepareRequest` JSON (all fields optional) or query params `candidate_name`, `role_title`, `source_input` | `{"session_id", "candidate_name", "role_title", "questions": [InterviewQuestion]}`; 400 if candidate name or role is missing |
| POST | `/start` | JSON object with `transport` and optional `session_id`/`sessionId`; cookie `voxeval_session_id` is the fallback | `{"sessionId": "<id>"}`; 403 when no prepared session exists |
| POST | `/api/offer` | WebRTC SDP offer JSON | SDP answer JSON |
| POST | `/sessions/{session_id}/api/offer` | WebRTC SDP offer JSON | SDP answer JSON |
| PATCH | `/api/offer` | trickle-ICE JSON | `{"status": "ok"}` |
| PATCH | `/sessions/{session_id}/api/offer` | trickle-ICE JSON | `{"status": "ok"}` |
| GET | `/api/report/{session_id}` | — | Report JSON; 404 until generated |
| GET | `/api/health` | — | `{"status": "ok"\|"degraded", "database", "embedding_model_loaded", "google_api_key_configured", "local_voice", "uptime_seconds"}` |
| GET | `/api/metrics` | — | Prometheus text exposition |
| GET | `/api/observability/summary` | — | JSON summary |
| GET | `/api/events` | query `session_id?`, `limit=200` | JSON event rows |
| GET | `/api/sessions` | — | JSON session rows |
| GET | `/api/sessions/{session_id}/events` | query `limit=200` | JSON event rows |
| GET | `/api/evaluation/{session_id}` | — | JSON evaluation row |

`/prebuilt/` serves the bundled SmallWebRTC client. `PrepareRequest` fields: `candidate_name`,
`role_title`, `source_input`, `profile`, `seniority`, `company`, `resume_text`, `jd_text`,
`focus_topics`, `avoid_topics`, `persona`.

## Graph ↔ Orchestrator

Entry point: `run_graph(session_id, phase, **payload)` in `src/graph/build.py`, with phases
`select`, `evaluate`, `advance`, `redirect`. Payload includes `plan`, `question_idx`,
`awaiting_followup`, and `answer`/`chunks` for evaluate.

`response.status` values the orchestrator must handle:

| Status | Meaning | Orchestrator action |
|--------|---------|---------------------|
| `ASK_FOLLOWUP` | Probe needed | Speak `response.followup` verbatim |
| `REDIRECT` | Answer off topic | Speak a neutral bridge + repeat the question |
| `SKIP_QUESTION` | Give up on this question | Acknowledge, then advance |
| `ADVANCE_READY` | Answer evaluated | Acknowledge, then advance |
| `NEXT_QUESTION_READY` | Advance returned the next question | Speak `core_question` verbatim |
| `INTERVIEW_COMPLETE` | No questions left | Speak the closing line |

Invariants: the orchestrator never chooses the next question; a follow-up is terminal for its
question; `question_idx` in the returned state is authoritative.

## Voice Services

**STT** (`MoonshineStreamingSTTService`): consumes `InputAudioRawFrame` (16 kHz, mono, s16le) and
VAD frames; emits `InterimTranscriptionFrame` while speaking and exactly one
`TranscriptionFrame(finalized=True)` per VAD turn. `set_keyterms(list[str])` biases the next
decodes and is safe to call between turns.

**TTS** (`MoonshineTTSService`): consumes `TTSSpeakFrame`/text frames; emits
`TTSAudioRawFrame` (24 kHz, mono, 16-bit PCM) with `push_start_frame`/`push_stop_frames`. An
`InterruptionFrame` cancels the active reply: no audio frame for that context is emitted after it.

## Transcript

`turns.speaker` is one of `candidate`, `bot`, `fsm_event`. The candidate rows are the final STT
text, the bot rows are exactly what was spoken, and `fsm_event` rows describe transitions. The
grader reads only these rows; report `evidence_quote` values must be exact substrings of a
candidate row, except the explicit no-response marker.
