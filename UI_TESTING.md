# UI Testing Guide

How to verify VoxEval from a real browser. Use this after any change to the UI, signaling,
persona, rubric, or observability code.

## Before you start

```bash
# Terminal 1 — server
uv run uvicorn src.main:app --host 0.0.0.0 --port 7860

# Browser
http://localhost:7860/setup      # supply candidate context (recommended)
http://localhost:7860/prebuilt/  # interviewer UI
http://localhost:7860/observe    # sessions, events, metrics, scorecards
```

- Use **`localhost`**, never `0.0.0.0` — browsers disable WebRTC on `0.0.0.0`. The server
  redirects `0.0.0.0` to `localhost` automatically, but typing `localhost` is safest.
- Allow microphone access for `localhost` in your browser site settings.
- Fill `.env` with a real `GOOGLE_API_KEY` and `GROQ_API_KEY`.

## Manual test matrix

| # | Action | Expected result | Evidence |
|---|---|---|---|
| 1 | Open `/prebuilt/` | "Pipecat Playground" renders; **Connect** button green; status Client `INITIALIZED` | Screenshot; no console errors |
| 2 | Click **Connect** | `/start` → 200, offer → 200, ICE PATCH → 200; button becomes **Connecting...**, then **Disconnect**; status `READY` | Network tab; UI status |
| 3 | Listen to greeting | Personalized opening uses candidate name, role, and topic list from `/setup` | Transcript line |
| 4 | Answer Q1 substantively using concepts from your repo/resume | Agent acknowledges naturally, then calls `get_followup`; follow-up references your answer or a source concept | Transcript + `events` table |
| 5 | Say nonsense ("meow") | Agent gives **one** neutral redirect, does not scold, does not call `advance_question`; after two redirects it bridges and moves on | Transcript; `graph_evaluation` event with `off_topic=true` |
| 6 | Mention a specific file/symbol from your repo | `search_codebase` fires; matches come from local FTS5 + sqlite-vec | `tool_call.search_codebase` event with latency |
| 7 | Say "I'm not sure" on a probe | Agent bridges neutrally and advances — no second probe, no lecture | Transcript; `question_advanced` event |
| 8 | Try to steer to an unrelated topic | Agent stays on active topic and does not jump | Transcript |
| 9 | Interrupt mid-sentence | Bot stops speaking and listens (native barge-in) | Audio + `bot-stopped-speaking` events |
| 10 | Click **Disconnect** | Call closes, grader runs (with retry), scorecard written | `reports/<id>.json` and `.md` exist |
| 11 | Open `/api/report/<id>` | 200 JSON scorecard with verbatim evidence and valid chunk ids | Response body |
| 12 | Open `/observe` | Session appears; event timeline and scorecard populated; counters non-zero | Dashboard screenshot |

## Failure signatures

| Symptom | Cause / fix |
|---|---|
| Black page with spinner | `0.0.0.0` origin disables WebRTC, or `/start` returns 404 from an old server. Use `localhost` and restart with current code. |
| `Permission denied` on mic | Allow mic for `localhost` in site settings, reload. |
| Stuck on **Connecting...** | Check server log; usually Gemini Live or STUN unreachable. `/start` and offer requests should both be 200. |
| Generic greeting / random topics | `/setup` was skipped or profile not saved. Prepare a session with context before connecting. |
| Robotic "I'm sorry, but we need to focus" | Old prompt/build. Restart server with current `bot.py`; off-topic now returns a neutral redirect from the graph. |
| No report after disconnect | Zero recorded turns, or both graders down (a degraded scorecard should still be written). Check `events` and `reports/`. |
| No Langfuse traces | `ENABLE_TRACING=true` and Langfuse keys missing from `.env`; check `LANGFUSE_*` and OTLP endpoint. |

## Automated smoke test

With the server running:

```bash
uv run python scripts/ui_smoke.py
```

It launches a throwaway headless Chrome with fake microphone flags, connects agent-browser,
loads `/prebuilt/`, clicks Connect, waits for `Disconnect`, and disconnects. It prints PASS/FAIL
per step and exits non-zero on failure. Requirements: `agent-browser` on PATH and a Chrome/Chromium
binary. Override the URL/port with `VOXEVAL_BASE_URL` and `VOXEVAL_CDP_PORT`.

## Manual console check

Open DevTools → Console while connecting. Expected: no errors, only debug lines such as
`Bot is ready`, `ICE Connection State: connected`, and RTVI messages. Any `Fatal error reported`
means the signaling handshake failed — re-check `/start` and `/sessions/{id}/api/offer`.

## Observability check

```bash
curl http://localhost:7860/api/health
curl http://localhost:7860/api/metrics | head
curl http://localhost:7860/api/sessions
curl http://localhost:7860/api/sessions/<id>/events
curl http://localhost:7860/api/evaluation/<id>
```
