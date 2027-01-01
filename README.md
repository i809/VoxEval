# VoxEval — Cascade Voice AI Technical Interviewer

VoxEval is a low-latency AI technical interviewer for Linux. The voice layer is a fully local
cascade: streaming STT (`Moonshine`) → Smart Turn end-of-turn detection → a `LangGraph` interview
FSM → local TTS (`Piper` voices through the Moonshine engine). The graph owns every transition,
retrieves grounding from a local hybrid RAG index, and the same final transcripts that drive the
conversation are recorded as the single authoritative transcript for post-call grading.

## Architecture

Execution is split into three decoupled planes:

1. **Pre-Flight Context Plane (0–4 s before the call)** — fetch a GitHub repo, web URL, or raw
   resume/JD text; chunk it; compute 384-d ONNX embeddings locally (`fastembed`, CPU); store
   lexical (`FTS5`) and vector (`sqlite-vec`) indexes in one SQLite WAL database; compile a
   structured 4-question rubric with a small planner model.
2. **Fast Audio & FSM Plane (real-time WebRTC)** — stream bidirectional Opus/PCM audio between
   the browser and the server over Pipecat's `SmallWebRTCTransport`. Silero VAD segments speech,
   Moonshine streaming STT produces partials and a finalized transcript, Smart Turn decides when
   the candidate is done, and the orchestrator sends the answer to the LangGraph FSM. The graph
   either asks a generated follow-up, redirects, or advances; the next question is spoken
   verbatim through local TTS. Barge-in cancels the TTS stream immediately.
3. **Single-Transcript Evaluation Plane (on disconnect)** — the candidate's finalized STT turns,
   the bot's exact spoken text, and interruption markers are the only transcript; grade it
   against the rubric and retrieved chunks into a JSON + Markdown scorecard.

```
Browser ──WebRTC/Opus──▶ SmallWebRTCTransport ──▶ VADProcessor ──▶ Moonshine streaming STT
                                                                          │
   pre-flight ingest ─▶ SQLite (FTS5 + sqlite-vec) ◀── hybrid_search() ◀──┤
                                                                          ▼
                                                        UserTurnProcessor (Smart Turn)
                                                                          │
                                                     InterviewOrchestrator ◀──▶ LangGraph FSM
                                                                          │
                                                     local TTS (Piper via Moonshine) ──▶ speech
                                                                          │
                                                     evaluator ──▶ reports/<id>.{json,md}
```

The voice stack is local: Pipecat drives the pipeline, Moonshine does streaming STT, and Piper
voices are synthesized through the Moonshine TTS engine. Interview state, answer evaluation, and
grounded follow-up generation run in a **LangGraph** control plane with a durable SQLite
checkpointer. The graph is the **sole owner of the FSM**: the orchestrator mirrors the current
question index, but every transition is committed by the graph. A follow-up is terminal for its
question — the candidate is never advanced before answering it. **Langfuse** Cloud receives
Pipecat turn traces (OTEL/HTTP) and graph node spans (LangChain callback), with PII redacted by
default.

See [`RUNBOOK.md`](RUNBOOK.md) for step-by-step run instructions, [`UI_TESTING.md`](UI_TESTING.md)
for the browser test matrix, and
[`VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1).md`](VoxEval%20%E2%80%94%20Architecture%2C%20Stack%20and%20Build%20Plan%20(Cascade%2C%20Local%20v1).md)
for the current design. `project_details.txt` is kept as the pre-cascade historical design.

## Tech stack

| Layer | Component |
| --- | --- |
| Runtime / server | Python 3.12, FastAPI, Uvicorn, `uv` |
| Voice pipeline | Pipecat 1.17 (`webrtc`, `silero`) |
| Browser client | `pipecat-ai-small-webrtc-prebuilt` (`/prebuilt/`) |
| Streaming STT | Moonshine `small-streaming` (`moonshine-voice`), keyterm-biased (default); TinyASR `en-ru-uk` local pilot (`STT_PROVIDER=tinyasr`, `uv sync --extra tinyasr`) |
| Turn detection | Silero VAD + Pipecat Smart Turn v3 |
| TTS | Piper `en_US-lessac-medium` through the Moonshine TTS engine |
| Local embeddings | `BAAI/bge-small-en-v1.5` via `fastembed` ONNX (CPU, 384-d) |
| Hybrid retrieval | SQLite 3 (WAL + FTS5 + sqlite-vec), Reciprocal Rank Fusion |
| Planner / grader | `gemini-3.5-flash-lite` / `gemini-3.8-flash` (fallback `gemma-4-31b-it`) |

## Prerequisites (Linux / Debian / Kali)

```bash
sudo apt update && sudo apt install -y libopus-dev ffmpeg sqlite3 build-essential curl
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"
```

## Setup

```bash
uv sync                       # creates .venv and installs all dependencies
cp .env.example .env          # then fill in your API keys
```

`.env` must contain at least:

```env
GOOGLE_API_KEY="AIza..."
```

Model names and paths default to the values in `.env.example`; override them there if needed.
The local ONNX embedding model (~130 MB) is downloaded once into `~/.cache/fastembed` on first
use. The Moonshine STT model and Piper voice are provisioned once into `~/.cache/moonshine_voice`
at startup (never during a call). `data/` and `reports/` are created automatically and are
git-ignored.

## Verify the stack

Run the offline verification (real local ONNX embeddings + FTS5 triggers + sqlite-vec RRF):

```bash
uv run python scripts/verify.py
```

Run the unit/integration test suite (mocked external APIs):

```bash
uv run pytest -q
```

## Run an interview

Terminal 1 — start the server:

```bash
./run.sh
```

Open <http://localhost:7860/setup> and fill in the candidate, role, resume (paste text or upload a
PDF), optional JD/GitHub URL, and interviewer persona. Submitting compiles the rubric, shows it for
review, and opens the interview room once you choose **Start interview**.

You can also prepare a session from the command line:

```bash
curl -X POST "http://localhost:7860/api/prepare" \
  -H "Content-Type: application/json" \
  -d '{
    "candidate_name": "Nina Patel",
    "role_title": "Senior Backend Engineer",
    "resume_text": "Built a Raft-backed KV store in Rust..."
  }'
```

Then open <http://localhost:7860/prebuilt/> in Chrome/Firefox, grant microphone access, and click
**Connect**. An interview cannot start without a prepared session; `/start` returns `403` and `/`
redirects to `/setup`. `localhost` is a secure WebRTC origin, so no TLS is required locally.

Test barge-in by interrupting the interviewer mid-sentence, test grounding by mentioning a
specific file from the repo, and test the max-1-follow-up rule by answering *"I'm not sure"* to a
probe. Click **Disconnect** when finished; the scorecard is generated within a few seconds.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Redirect to `/setup` (preparation screen) |
| `GET` | `/setup` | Candidate/job/voice form with PDF resume upload |
| `POST` | `/api/upload` | Extract text from a PDF resume (≤10 MB, selectable text) |
| `POST` | `/api/prepare` | Ingest candidate/role/resume/JD/repo; returns `session_id` + rubric |
| `POST` | `/start` | Prebuilt-client handshake; requires a prepared session, returns `{"sessionId": "..."}` |
| `POST` | `/sessions/{session_id}/api/offer` | WebRTC SDP offer used by the prebuilt client |
| `PATCH` | `/sessions/{session_id}/api/offer` | Trickle ICE candidates used by the prebuilt client |
| `POST` | `/api/offer` | Legacy signaling route (renegotiate with `pc_id`) |
| `PATCH` | `/api/offer` | Legacy trickle-ICE route |
| `GET` | `/api/report/{session_id}` | Generated JSON scorecard (404 until ready) |

The bundled prebuilt UI uses the modern `/start` → `/sessions/{sessionId}/api/offer` handshake.
`/start` requires a session prepared through `/setup` or `/api/prepare`; it never fabricates a
demo candidate. This keeps every interview grounded in real candidate material.

On disconnect the grader retries transient 5xx responses (429 falls straight through to the
fallback model). If both grader models are unavailable, a clearly-labelled degraded scorecard is
generated locally from the recorded FSM outcomes so a report is always produced. Scores are
written to `reports/<session_id>.json` and `reports/<session_id>.md`.

## Voice and language

The interviewer speaks English only. Speech recognition is Moonshine streaming STT
(`STT_MODEL_ARCH`, default `small_streaming`) and speech synthesis is a Piper voice
(`TTS_VOICE`, default `piper_en_US-lessac-medium`) rendered by the Moonshine TTS engine; both are
configured in `.env` and warmed at startup. Barge-in is detected by VAD and cancels the current
reply at the next audio chunk.

## Observability

`GET /observe` shows live process counters and per-session quality signals. Per-session metrics
include turn end-to-end latency (STT final + graph evaluation + TTS first audio), barge-in count,
early terminations, follow-up rate, ASR failures, rubric coverage, grader fallbacks,
degraded-report rate, and the fraction of
scorecard evidence quotes that appear verbatim in the candidate transcript. Events are persisted
in SQLite and mirrored to Langfuse when tracing is enabled.

To enable tracing, set `ENABLE_TRACING=true` and either `LANGFUSE_PUBLIC_KEY` /
`LANGFUSE_SECRET_KEY` (or the git-ignored key files). Pipecat spans are exported over OTLP/HTTP to
`<LANGFUSE_HOST>/api/public/otel/v1/traces`; the Langfuse SDK handles graph spans. A per-session
root observation stamps `session.id`, so voice and graph spans share one trace and can be filtered
by session in Langfuse. Verify export by checking that a test span appears within ~30 s.

## Deployment

Browsers block `getUserMedia` over plain HTTP on non-localhost origins. For remote access use a
secure tunnel or reverse proxy:

```bash
tailscale funnel 7860
# or
sudo apt install -y caddy
caddy reverse-proxy --from interviewer.example.com --to localhost:7860
```

## Project layout

```
src/
  config.py        settings & model constants
  schemas.py       Pydantic contracts (plan, FSM, report)
  db.py            WAL/fts5/vec schema, ONNX embeddings, hybrid RRF search
  preflight.py     source ingestion + rubric planner
  voice/           local streaming STT, TTS, model cache/provisioning
  orchestrator.py  FSM bridge: speaks graph moves verbatim, barge-in, turns
  recorder.py      single authoritative transcript (candidate, bot, interruptions)
  bot.py           Pipecat WebRTC pipeline wiring
  graph/           LangGraph control plane (sole FSM owner)
  observability.py counters, timing percentiles, session signals
  evaluator.py     evidence-cited grader with model fallback
  main.py          FastAPI signaling server + /setup + /observe
scripts/verify.py  offline end-to-end stack check
tests/             unit & integration tests
```
