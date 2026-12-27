# Research: Local Cascade Voice Interviewer

Phase 0 resolves the technical unknowns for a fully local voice path on a 2-core laptop. All
numbers below were measured on the target machine with real audio.

## R1. Streaming speech recognition engine and model

- **Decision**: Moonshine streaming STT through `moonshine-voice==0.1.6`, model
  `small_streaming` by default (`stt_model_arch`), `tiny_streaming` as the low-memory fallback.
- **Rationale**: it is the only evaluated engine that runs fully local, streams partials while the
  candidate speaks, and exposes keyterm biasing. Measured on the local audio set:
  SMALL 9.16% WER / RTF 0.74 / ~490 MB; TINY 11.07% / 0.25 / ~233 MB; MEDIUM 9.56% / 0.96 /
  ~798 MB. SMALL is the accuracy/latency sweet spot; MEDIUM costs 300 MB and does not decode faster
  than real time.
- **Alternatives considered**: cloud Whisper (Groq) — rejected: violates the local-voice principle;
  Pipecat's segmented Moonshine service — rejected: it waits for a full utterance instead of
  streaming; MEDIUM streaming — rejected: slower than real time on this CPU.

## R2. Local text-to-speech

- **Decision**: Piper `en_US-lessac-medium` synthesized by the Moonshine TTS engine
  (`src/voice/tts.py`), 24 kHz mono 16-bit, speed via engine options.
- **Rationale**: measured warm time-to-first-audio 0.30 s end-to-end in the pipeline (0.110 s for
  the first native chunk), ~309 MB, and `cancel_stream` returns immediately, so barge-in stops
  audio at the next chunk. The voice sounds like an interviewer, not a toy.
- **Alternatives considered**: Pipecat's stock `PiperTTSService` — rejected: one blocking chunk,
  1.6 s to first audio; PocketTTS — rejected: RTF 0.82–0.91 and 1131 MB; Kokoro and the higher
  Piper voices — rejected on size/speed. A robotic voice is the accepted tradeoff if nothing else
  fits; here Piper-medium fits.

## R3. End-of-turn detection

- **Decision**: Silero VAD + Pipecat `UserTurnProcessor` with the default Smart Turn v3 analyzer
  (`LocalSmartTurnAnalyzerV3`, bundled int8 ONNX, ~8.7 MB), interruptions enabled.
- **Rationale**: candidates think aloud; VAD alone cuts them off, and Smart Turn predicts
  semantic completion after a pause. The strategy also has an STT safety-net timeout based on the
  STT's declared `ttfs_p99_latency`.
- **Open issue**: the service currently declares 0.3 s while finalization measured 0.8–3.2 s under
  load, so a turn can be released before its final transcript and the orchestrator can evaluate the
  previous utterance. The declared p99 must be honest (or the turn gated on the final) before
  SC-002 is accepted.
- **Alternatives considered**: fixed silence window only — rejected: cuts off thinking candidates;
  LLM-based turn completion — rejected: adds a cloud round trip to every turn.

## R4. Keyterm biasing

- **Decision**: send each question's `expected_concepts` as STT keyterms with boost 3.0.
- **Rationale**: measured 8.19% WER with keyterms vs 9.16% without; boosts of 8 and above made the
  decoder loop, so 3.0 is the operating point.
- **Alternatives considered**: no biasing (worse on technical terms); contextual prompt (not
  supported by this engine).

## D5. Transport

- **Decision**: Pipecat `SmallWebRTCTransport` with the prebuilt browser client.
- **Rationale**: peer-to-peer WebRTC works on localhost without TLS or a media server, and the
  prebuilt client gives a working mic/speaker UI. Daily/LiveKit are the production options later.

## R6. Interview control plane

- **Decision**: LangGraph `StateGraph` with `AsyncSqliteSaver`; `run_graph(session_id, phase,
  **payload)` with phases `select`, `evaluate`, `advance`, `redirect`.
- **Rationale**: the graph is the sole FSM owner, transitions are durable and replayable, and the
  nodes can be tested independently of the voice pipeline. The orchestrator only mirrors
  `question_idx` for display.

## R7. Transcript authority

- **Decision**: `src/recorder.py` writes the only transcript: candidate final STT text, the bot's
  exact spoken text, and interruption markers. The grader reads those rows.
- **Rationale**: the previous shadow-ASR branch duplicated transcription, diverged from the live
  view, and added a second failure mode. Removing it satisfies the single-source-of-truth
  principle and T2.5.

## R8. Retrieval and embeddings

- **Decision**: FastEmbed `BAAI/bge-small-en-v1.5` ONNX (384-d) + SQLite FTS5 + sqlite-vec,
  fused with Reciprocal Rank Fusion.
- **Rationale**: fully local, ~130 MB, fast enough for per-turn retrieval; one SQLite file holds
  lexical and vector indexes with triggers keeping FTS in sync.

## R9. Grading and fallback

- **Decision**: `gemini-3.8-flash` primary, `gemma-4-31b-it` fallback; if both fail, a labelled
  degraded report derived from recorded FSM outcomes. Citations are verified as exact substrings.
- **Rationale**: a report must always exist; an unlabelled or fabricated one would be worse than a
  degraded one. 429 falls straight through to the fallback.

## R10. Model provisioning

- **Decision**: `prepare_voice_assets()` provisions and warms both engines once at startup;
  `resolve_stt_model()` and `text_to_speech_engine()` only read the cache.
- **Rationale**: no interview may wait on a download, and a missing cache must be a startup error,
  not a call-time surprise.

## R11. STT threading

- **Decision**: one dedicated worker thread with an ordered command queue for every native call
  (load, create, add_audio, stop, close, set_keyterms).
- **Rationale**: the native library is not thread-safe; a `close()` racing an in-flight decode
  aborted the process with `free(): invalid pointer`. A single thread removes the race class.
