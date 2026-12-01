# VoxEval — Full-Duplex AI Technical Interviewer

VoxEval is a low-latency, full-duplex AI technical interviewer for Linux. It replaces the slow
`STT → RAG → LLM → TTS` cascade with a native speech-to-speech voice actor (`Gemini Live`) that
calls local, non-blocking tools for codebase retrieval and interview state transitions. A shadow
ASR path transcribes candidate turns for evidence-cited post-call grading — without introducing
a supervisor HTTP race condition into the real-time audio loop.

## Architecture

Execution is split into three decoupled planes:

1. **Pre-Flight Context Plane (0–4 s before the call)** — fetch a GitHub repo, web URL, or raw
   resume/JD text; chunk it; compute 384-d ONNX embeddings locally (`fastembed`, CPU); store
   lexical (`FTS5`) and vector (`sqlite-vec`) indexes in one SQLite WAL database; compile a
   structured 4-question rubric with a small planner model.
2. **Fast Audio & Tool-Driven FSM Plane (real-time WebRTC)** — stream bidirectional Opus/PCM
   audio between the browser and `Gemini Live` over Pipecat's `SmallWebRTCTransport`. `Gemini Live`
   handles prosody, backchanneling, and barge-in natively and drives the FSM through two local
   tools: `search_codebase` (hybrid RAG, <25 ms) and `advance_question` (in-memory state + next
   question rubric).
3. **VAD-Aligned Shadow ASR & Post-Call Evaluation Plane (async)** — buffer candidate audio only
   between Silero VAD turn boundaries (with a ~300 ms pre-speech ring buffer), transcribe each
   turn with Groq `whisper-large-v3-turbo`, and on disconnect grade the full transcript against
   the rubric and retrieved chunks into a JSON + Markdown scorecard.

```
Browser ──WebRTC/Opus──▶ SmallWebRTCTransport ──▶ VADProcessor
                                                   ├─▶ [ Gemini Live + tools ] ──▶ speech
                                                   └─▶ [ VADTurnTranscriber ] ──▶ Groq Whisper
                                                                                      │
     pre-flight ingest ─▶ SQLite (FTS5 + sqlite-vec) ◀── search_codebase()           │
                                                                                      ▼
                                                                    evaluator ──▶ reports/<id>.{json,md}
```

The real-time voice actor is still Gemini Live over Pipecat, but interview state, answer
evaluation, and grounded follow-up generation now run in a **LangGraph** control plane with a
durable SQLite checkpointer. **Langfuse** Cloud receives Pipecat turn traces (OTEL) and graph
node spans (LangChain callback), with PII redacted by default.

See [`RUNBOOK.md`](RUNBOOK.md) for step-by-step run instructions, [`UI_TESTING.md`](UI_TESTING.md)
for the browser test matrix, and [`project_details.txt`](project_details.txt) for the full design
document, schemas, and the updated architecture section.

## Tech stack

| Layer | Component |
| --- | --- |
| Runtime / server | Python 3.12, FastAPI, Uvicorn, `uv` |
| Voice pipeline | Pipecat 1.17 (`webrtc`, `google`, `silero`) |
| Browser client | `pipecat-ai-small-webrtc-prebuilt` (`/prebuilt/`) |
| Voice actor | `models/gemini-3.8-live` (speech-to-speech + native tools) |
| Local embeddings | `BAAI/bge-small-en-v1.5` via `fastembed` ONNX (CPU, 384-d) |
| Hybrid retrieval | SQLite 3 (WAL + FTS5 + sqlite-vec), Reciprocal Rank Fusion |
| Shadow ASR | Groq `whisper-large-v3-turbo` |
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
GROQ_API_KEY="gsk_..."
```

Model names and paths default to the values in `.env.example`; override them there if needed.
The local ONNX embedding model (~130 MB) is downloaded once into `~/.cache/fastembed` on first
use. `data/` and `reports/` are created automatically and are git-ignored.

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
uv run uvicorn src.main:app --host 0.0.0.0 --port 7860
```

Terminal 2 — prepare a session from a GitHub repo, web URL, or raw text:

```bash
curl -X POST "http://localhost:7860/api/prepare" \
  -G \
  --data-urlencode "candidate_name=Arka" \
  --data-urlencode "role_title=AI Systems Engineer" \
  --data-urlencode "source_input=https://github.com/owner/repo"
```

Then open <http://localhost:7860/prebuilt/> in Chrome/Firefox, grant microphone access, and click
**Connect**. `localhost` is a secure WebRTC origin, so no TLS is required locally.

Test barge-in by interrupting the interviewer mid-sentence, test grounding by mentioning a
specific file from the repo, and test the max-1-follow-up rule by answering *"I'm not sure"* to a
probe. Click **Disconnect** when finished; the scorecard is generated within a few seconds.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Redirect to `/prebuilt/` |
| `POST` | `/api/prepare` | Ingest `candidate_name`, `role_title`, `source_input`; returns `session_id` + rubric |
| `POST` | `/start` | Prebuilt-client handshake; returns `{"sessionId": "..."}` |
| `POST` | `/sessions/{session_id}/api/offer` | WebRTC SDP offer used by the prebuilt client |
| `PATCH` | `/sessions/{session_id}/api/offer` | Trickle ICE candidates used by the prebuilt client |
| `POST` | `/api/offer` | Legacy signaling route (renegotiate with `pc_id`) |
| `PATCH` | `/api/offer` | Legacy trickle-ICE route |
| `GET` | `/api/report/{session_id}` | Generated JSON scorecard (404 until ready) |

The bundled prebuilt UI uses the modern `/start` → `/sessions/{sessionId}/api/offer` handshake.
If you click **Connect** without calling `/api/prepare` first, `/start` compiles a small built-in
demo session automatically, so the browser flow works out of the box. For a real interview, call
`/api/prepare` first so the rubric is grounded in your own repository, JD, or resume.

On disconnect the grader retries transient 5xx responses (429 falls straight through to the
fallback model). If both grader models are unavailable, a clearly-labelled degraded scorecard is
generated locally from the recorded FSM outcomes so a report is always produced. Scores are
written to `reports/<session_id>.json` and `reports/<session_id>.md`.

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
  transcriber.py   VAD-bounded shadow ASR buffer
  bot.py           Pipecat WebRTC + Gemini Live + FSM tools
  evaluator.py     evidence-cited grader with model fallback
  main.py          FastAPI signaling server
scripts/verify.py  offline end-to-end stack check
tests/             unit & integration tests
```
