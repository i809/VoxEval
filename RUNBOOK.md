# How to Run VoxEval

Step-by-step guide to get from a fresh checkout to a completed interview with a scorecard.

---

## 1. Prerequisites (Linux / Debian / Kali)

```bash
sudo apt update && sudo apt install -y \
    libopus-dev \
    ffmpeg \
    sqlite3 \
    build-essential \
    curl

# Install uv (Python package/project manager) if not already present
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"
```

You need Python 3.12 (the repo pins it in `.python-version`), a Google AI Studio API key, and a
Groq API key. `uv` downloads the correct interpreter automatically.

---

## 2. Install dependencies

From the project root:

```bash
cd /path/to/duplex_interviewer
uv sync
```

This creates `.venv/` and installs everything, including the `pytest` dev dependency.

---

## 3. Configure API keys

```bash
cp .env.example .env
```

Edit `.env` and fill in at minimum:

```env
GOOGLE_API_KEY="AIza..."
GROQ_API_KEY="gsk_..."
```

The other model names and paths already have working defaults. `.env` is git-ignored — never
commit it.

---

## 4. Verify the stack before opening a browser

```bash
# Unit / integration tests (external APIs are mocked)
uv run pytest -q
# Expected: 8 passed

# Real local ONNX embeddings + FTS5 triggers + sqlite-vec hybrid RAG
uv run python scripts/verify.py
# Expected: OK: local ONNX embeddings + FTS5 triggers + sqlite-vec hybrid RAG verified
```

On the very first run the embedding model (`BAAI/bge-small-en-v1.5`, ~130 MB) downloads into
`~/.cache/fastembed`, then is cached permanently.

---

## 5. Start the server

```bash
uv run uvicorn src.main:app --host 0.0.0.0 --port 7860
```

Wait for:

```
INFO:     Application startup complete.
INFO:     Uvicorn running on http://0.0.0.0:7860
```

Keep this terminal open. The server auto-creates `data/` and `reports/`.

---

## 6. Prepare an interview (optional but recommended)

In a second terminal, ground the interview in a real GitHub repo, web URL, or raw text:

```bash
curl -X POST "http://localhost:7860/api/prepare" \
  -G \
  --data-urlencode "candidate_name=Arka" \
  --data-urlencode "role_title=AI Systems Engineer" \
  --data-urlencode "source_input=https://github.com/owner/repo"
```

The response contains a `session_id` and the four generated questions. Save the `session_id` —
you will need it to fetch the scorecard.

If you skip this step and click **Connect** directly, VoxEval compiles a small built-in demo
session automatically, so the UI still works end to end.

---

## 7. Conduct the interview in the browser

1. Open **http://localhost:7860/prebuilt/** in Chrome or Firefox — use `localhost`, **not**
   `0.0.0.0`. Browsers treat `http://0.0.0.0` as insecure and disable WebRTC there, which shows
   a black page with a spinner. The server now redirects `0.0.0.0` to `localhost` automatically,
   but typing `localhost` directly is the most reliable path. `localhost` is a secure WebRTC
   origin, so no HTTPS is needed locally.
2. Allow microphone access when prompted.
3. Click **Connect**. The button changes to **Connecting...** while WebRTC and Gemini Live
   negotiate, then to **Disconnect**, and the interviewer greets you and asks Question 1.
4. Answer out loud. To test specific behaviours:
   - **Barge-in:** interrupt the interviewer mid-sentence.
   - **Codebase grounding:** mention a specific file/concept from your repo; the interviewer
     calls `search_codebase` (local hybrid RAG, <25 ms).
   - **Max-1 follow-up:** answer a probe with *"I'm not sure"* — the interviewer bridges and
     advances without lecturing.
5. Click **Disconnect** when finished. Post-call grading starts automatically.

---

## 8. Read the scorecard

```bash
# Wait a few seconds, then:
ls -lh reports/
cat reports/<session_id>.md
```

Or fetch it over HTTP:

```bash
curl "http://localhost:7860/api/report/<session_id>"
```

`reports/<session_id>.json` is the machine-readable version; `.md` is the human-readable
citation-verified scorecard. The grader retries transient `503/5xx` errors and falls back to
`gemma-4-31b-it`. If both grader models are unavailable, a clearly-labelled degraded scorecard is
generated locally from the recorded FSM outcomes so a report is always produced.

---

## API reference

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Redirect to `/prebuilt/` |
| `POST` | `/api/prepare` | Ingest `candidate_name`, `role_title`, `source_input` |
| `POST` | `/start` | Prebuilt-client handshake → `{"sessionId": "..."}` |
| `POST` | `/sessions/{session_id}/api/offer` | Prebuilt WebRTC SDP offer |
| `PATCH` | `/sessions/{session_id}/api/offer` | Prebuilt trickle ICE |
| `POST` | `/api/offer` | Legacy signaling route |
| `PATCH` | `/api/offer` | Legacy trickle ICE |
| `GET` | `/api/report/{session_id}` | Generated JSON scorecard |

Interactive API docs: **http://localhost:7860/docs**

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Black page with a spinner at `0.0.0.0:7860/prebuilt/` | `0.0.0.0` is an insecure origin, so the browser disables WebRTC and the UI cannot initialize. Use `http://localhost:7860/prebuilt/`; the server also redirects `0.0.0.0` requests to `localhost` automatically. |
| Browser stuck on **Connecting...** and console shows `POST /start 404` | You are running an outdated backend. Restart the server with the current code; `/start` and `/sessions/{id}/api/offer` are required by the prebuilt UI. |
| `NotAllowedError: Permission denied` on the microphone | Allow microphone access for `localhost` in your browser's site settings, then reload. |
| `No module named src` when running a script directly | Run from the project root, or use `uv run python scripts/verify.py` (the script fixes its own `sys.path`). |
| `GOOGLE_API_KEY is not configured` | Fill in `.env` and restart the server. |
| Grader logs `503 UNAVAILABLE` | Temporary Google capacity issue. The grader retries automatically; a degraded scorecard is written if both models stay unavailable. |
| No report after disconnect | Check that at least one turn was recorded (`data/voxeval.db`, `turns` table). An interview with zero candidate/FSM turns is intentionally not graded. |
| WebRTC fails from a remote IP | Browsers block `getUserMedia` over plain HTTP off localhost. Use `tailscale funnel 7860` or a Caddy HTTPS reverse proxy. |
| Port 7860 already in use | `uv run uvicorn src.main:app --host 0.0.0.0 --port 7861` and adjust the URLs above. |

---

## Quick reference

```bash
uv sync                          # install
cp .env.example .env             # add API keys
uv run pytest -q                  # tests
uv run python scripts/verify.py   # local RAG check
uv run python scripts/evaluate.py # offline grader eval
uv run uvicorn src.main:app --host 0.0.0.0 --port 7860
# browser → http://localhost:7860/setup  (candidate context)
#           http://localhost:7860/prebuilt/ (interview)
#           http://localhost:7860/observe  (metrics + scorecards)
# scorecard → reports/<session_id>.md
```

## Langfuse (optional)

Add to `.env`:

```env
ENABLE_TRACING="true"
LANGFUSE_PUBLIC_KEY="pk-lf-..."
LANGFUSE_SECRET_KEY="sk-lf-..."
LANGFUSE_HOST="https://cloud.langfuse.com"
```

Graph runs are traced with the Langfuse callback; Pipecat turn spans use OTEL. Set
`OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` per Langfuse's Pipecat guide for
full voice traces. `LANGFUSE_REDACT_PII=true` (default) keeps resume/JD and answers out of traces.
