# Quickstart Validation: Local Cascade Voice Interviewer

How to prove the feature works end to end on the target laptop. Each scenario names the success
criteria it validates.

## Prerequisites

```bash
sudo apt update && sudo apt install -y libopus-dev ffmpeg sqlite3 build-essential
uv sync
cp .env.example .env        # set GOOGLE_API_KEY
```

First start with network access provisions the Moonshine STT model and Piper voice into
`~/.cache/moonshine_voice`; later starts are offline for the voice path.

## 1. Automated suite (FR-001…FR-018 regression)

```bash
uv run pytest -q
```

Expected: `21 passed`. Covers preparation, hybrid retrieval, graph routing, orchestrator turn flow,
turn deferral until the final transcript, concurrency refusal,
STT finalization/shutdown, TTS streaming/cancel, pipeline wiring, API routes and degraded grading.

## 2. Offline stack check

```bash
uv run python scripts/verify.py
```

Expected: embeddings, FTS5 triggers, sqlite-vec RRF and the local voice assets resolve without
network calls.

## 3. Health and local voice readiness (FR-016, SC-008)

```bash
uv run uvicorn src.main:app --host 0.0.0.0 --port 7860
curl -s localhost:7860/api/health
```

Expected: `"status": "ok"`, `"database": "ok"`, `"local_voice": "ok: .../small-streaming-en/..."`.
Open `/observe` for live counters.

## 4. One spoken interview (SC-001, SC-003, SC-005, SC-006)

1. Open `http://localhost:7860/setup`, paste a resume and a role, submit.
2. Open `http://localhost:7860/prebuilt/`, grant the microphone, click **Connect**.
3. Answer the first question; mid-way through the next question, talk over the bot.
4. Answer two more questions, then disconnect.

Expected:
- The bot asks each question, waits through pauses, asks at most one follow-up per question.
- Barge-in silences the bot within 1 s and the interruption is recorded.
- A report exists at `/api/report/{session_id}` after disconnect.

## 5. Transcript authority (SC-004, SC-006)

```bash
sqlite3 data/voxeval.db \
  "select question_idx, speaker, substr(content,1,60) from turns where session_id='<id>' order by turn_id;"
```

Expected: `candidate`, `bot` and `fsm_event` rows interleaved in order; no separate shadow-ASR
turns. Compare each report `evidence_quote` to the candidate rows:

```bash
python - <<'PY'
import json, sqlite3
sid = "<id>"
rows = [r[0] for r in sqlite3.connect("data/voxeval.db").execute(
    "select content from turns where session_id=? and speaker='candidate'", (sid,))]
report = json.load(open(f"reports/{sid}.json"))
for q in report["question_breakdown"]:
    print(q["question_id"], any(q["evidence_quote"] in row for row in rows))
PY
```

Expected: every line `True` (SC-004).

## 6. Response gap (SC-002, measured — NOT met)

Measured 2026-12-10 over 20 turns with the real graph (see `tasks.md` T035, T045–T047): total
gap p50 3.63 s / p95 6.74 s with 1 s LLM deadlines, and p50 3.78 s / p95 7.29 s with 0.3 s
deadlines — no significant change (was p50 7.08 s / p95 11.82 s with unbounded calls). Targets
are 1.5 s / 2.5 s. The local voice segments measure p50 0.52 s (STT final) and p50 0.22 s
(TTS TTFA); the remaining gap sits in STT finalization under load, hybrid search, the advance
graph invoke, and occasional uncancellable client waits. After user UI feedback the deadlines were raised to 10 s safety bounds with LLM-primary evaluation restored (T048): grounded follow-ups returned, gap back to ~8.7 s p50 on a 3-turn spot-check. SC-002 remains not met by explicit tradeoff.
The stale-turn ordering issue is fixed (T015), so this is a genuine latency result, not a bug.
Meeting SC-002 on the free tier needs a faster evaluation path or a revised target.

## 7. Memory (SC-008, open)

Run a full mock interview and sample `ps -o rss` for the server process. Expected: no sustained
swapping on 7.4 GB, voice models around 800 MB total. Record the peak in the plan document.
