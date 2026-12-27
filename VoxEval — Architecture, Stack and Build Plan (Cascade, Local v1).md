# VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1)

Status: confirmed plan · December 4, 2026 · Owner: Armas · Nothing in this document is implemented yet. Items marked (proposed) need your confirmation; items marked (unverified) need measurement or a probe.

## 1. Purpose and scope

**End goal.** A spoken technical interviewer that:

- asks questions grounded in the candidate’s real answer;
- asks one grounded clarification when an answer is vague, instead of repeating or skipping;
- waits for the answer before advancing;
- speaks English only, at a natural pace;
- never duplicates its own speech;
- produces a citation-verified scorecard with useful observability.

**v1 scope.** Runs locally on one laptop (Intel i3 10th gen, 7.4 GB RAM, Kali Linux), one interview at a time, used on real candidates. Voice is a cascaded pipeline: speech-to-text, a text LLM, then text-to-speech.

**Out of scope for now:** compliance work (consent, notices, audits), regional work, and multi-user scaling. Scaling options are kept open (section 10).

## 2. Decisions

| # | Decision | Why | Status |
| --- | --- | --- | --- |
| D1 | The whole project uses a cascaded STT → LLM → TTS pipeline on Pipecat. | The goal’s hard requirements are control and auditability. Gemini Live’s input transcript is a side channel with reported mismatches, its output transcript has been reported to contain unspoken words, and a half-cascade through Live is no longer supported on current models. | Confirmed |
| D2 | The orchestrator (LangGraph FSM) owns every utterance. The LLM phrases; it never decides state. | Duplicate speech in session a12af3b4 came from the model being re-run while it was already speaking; early advance came from model-controlled timing. | Planned |
| D3 | One streaming STT is the single authoritative transcript for live turns and for grading. The shadow-ASR branch is removed. | Shadow ASR stored fragments and lost an entire answer in session a12af3b4. | Planned |
| D4 | Silero VAD + Smart Turn v3 drive turns, with a silence-window strategy as fallback. | Local, light (8 MB int8 model), and designed for pipelines where Pipecat sees transcripts. | Planned |
| D5 | STT and TTS vendors are chosen by a bake-off on your own audio, not by vendor benchmarks. | Published benchmarks come mostly from vendors and disagree. | Planned |
| D6 | Gemini text models stay for planner, conversational LLM and grader, each with a fallback; the grader also gets a non-Google spot-check judge. | Reduces self-preference bias and single-model dependence. | Planned |
| D7 | SQLite (WAL) + sqlite-vec for v1, behind a repository layer. | Single-node local use; keeps a Postgres path open. | Planned |
| D8 | Langfuse Cloud, not self-hosted. | Self-hosting needs far more than 7.4 GB RAM. | Planned |
| D9 | Untrusted inputs (resume, JD, repo, URL) never reach the instruction channel. | Real candidates; hidden prompt injection exists in real resumes. | Planned |
| D10 | ‘Full-duplex’ means barge-in: the candidate can interrupt the interviewer. Native simultaneous speech and backchannel are not v1 goals. | Follows from your instruction to base everything on the cascade. | Interpretation — correct me if wrong |
| D11 | Gemini Live is not part of v1. It can return later as an optional backend behind the same voice interface. | Keeps the option without carrying its reliability work now. | Planned |

## 3. Architecture

### 3.1 Three planes

1. **Pre-flight context (before the call).** Fetch repo, URL, resume and JD → clean and sanitize → 800-character chunks → local ONNX embeddings (BAAI/bge-small-en-v1.5, 384-d) → SQLite FTS5 + sqlite-vec → structured 4-question plan from the planner model (Pydantic).
2. **Real-time (during the call).** The voice pipeline and FSM described below.
3. **Post-call grading.** Transcript + FSM events (+ optional recording) → grader panel → cited scorecard written to reports/\<session>.json and .md.

### 3.2 Real-time pipeline

```
Browser (mic + speaker) ⇄ SmallWebRTC ⇄ Pipecat pipeline
  transport input → Silero VAD → Smart Turn v3 → streaming STT
    → user aggregator → ORCHESTRATOR (LangGraph FSM + evaluator)
    → utterance text → TTS → transport output
  side channels: timestamped transcript recorder (both sides, interruption markers)
                 local audio recorder (optional) · Langfuse traces · /observe metrics
```

The LLM is not a free-running agent. The orchestrator decides what kind of utterance is needed; the LLM only writes the words when words need to be generated.

### 3.3 Interview state machine

States: GREETING → ASK\_QUESTION → AWAIT\_ANSWER → EVALUATE → one of ADVANCE / PROBE / REDIRECT → … → WRAP\_UP → END. State is checkpointed (AsyncSqliteSaver) after every transition.

| Evaluation of the candidate’s answer | Action | Rule |
| --- | --- | --- |
| Complete | ADVANCE | Short acknowledgement, then the next plan question verbatim. |
| Partial, needs depth | PROBE (follow-up) | One sentence grounded in the candidate’s verbatim words. |
| low\_signal (vague) | PROBE (clarification) | Same budget as a follow-up; no advance until answered. |
| off\_topic or nonsense | REDIRECT | Re-ask once, rephrased. |
| Still no signal after a probe | SKIP | Recorded with a reason; never before a probe was attempted. |

**Invariants**

- Never advance while a probe is pending (the awaiting gate).
- One probe per question.
- Evaluation always uses the STT transcript of the candidate’s actual turn — never a fragment from another source.
- The same utterance is never emitted twice within a question unless the candidate asks for a repeat.

### 3.4 Utterance design and latency (proposed)

| Utterance | Source |
| --- | --- |
| Question | Verbatim from the plan — no LLM rewriting. |
| Acknowledgement | Short, from a canned set, so no extra LLM call is needed before the next question. |
| Probe (follow-up or clarification) | LLM-generated, grounded in the candidate’s verbatim answer and the question’s expected concepts; one sentence; hard output cap. |
| Redirect and wrap-up | Templated. |

Per turn the evaluator (planner model, structured output) runs first; the probe call runs only when a probe is needed. This keeps ADVANCE turns to one LLM call. The response gap (end of candidate speech → first bot audio) is the key risk and is measured in Phase 2. Component figures from one interviewer write-up: STT about 100 ms, TTS first byte about 80 ms, LLM first token 300–400 ms for larger models and 500–1,500 ms for typical hosted APIs.

**Streaming and first chunk (planned).** LLM tokens stream into TTS at sentence or clause boundaries, with a short first chunk (one open-source cascade starts with six to ten words) so audio begins early. If the evaluator runs past the response-gap budget, a brief canned acknowledgement is spoken first; one write-up says an acknowledgement buys 500–800 ms. Speculative generation on partial transcripts is not used in v1, because candidates pause mid-thought. Published latency figures come from customer-service settings; interviews likely tolerate more, but that is unverified.

### 3.5 Turn handling and barge-in

- **Patience over speed.** Candidates think aloud, so end-of-turn tuning favors waiting. Smart Turn runs only during silence, after Silero VAD reports a pause.
- **Backstop.** Pipecat’s user\_turn\_stop\_timeout ends a turn that never finalizes (default 5 s; confirm in the pinned version).
- **Fallback.** If Smart Turn errors, use Pipecat’s fixed silence-window stop strategy. Its default value differs between documentation versions, so read it from the pinned version.
- **Backchannel filter.** A minimum-words start strategy so ‘mm’ or ‘okay’ while the bot speaks does not interrupt.
- **Interruption.** TTS stops, in-flight generation is cancelled, and the text actually spoken is recorded with an interruption marker. If the interruption is a real answer, it goes to EVALUATE. (Whether Pipecat exposes the spoken text is unverified — check in Phase 2.)

### 3.6 Data and storage

SQLite in WAL mode at data/voxeval.db, accessed through a repository layer. Per-session records: plan, timestamped turns for both sides, FSM events, chunks (FTS5 + sqlite-vec), and report references. Recordings (optional, local) and reports live on disk. SQLite serializes writers, which is fine for one interview at a time. sqlite-vec is brute-force and one secondary source describes it as pre-v1, so it is tested on your data in Phase 1.

### 3.7 Pre-flight ingestion

Same flow as today with one added stage: every fetched or uploaded document passes through sanitization (section 5) before chunking. The plan stores, per question: the core question, expected concepts and a probe hint.

### 3.8 Post-call grading

The grader reads the authoritative transcript and FSM events, not raw documents. Design (Phase 6): shuffled rubric order across runs, an ‘insufficient evidence’ option, a primary Gemini grader with a Gemma fallback, a non-Google spot-check judge, and exact-substring verification of every citation against the transcript.

**Scorecard shape (planned).** Per skill: a proficiency level on a four-point scale, timestamped evidence quotes from the transcript, and an ‘insufficient evidence’ option; a composite score is derived from the per-skill levels. Production precedent: micro1’s report has a per-skill four-point rating, a composite 0–100 score and a proctoring score. A human reviews every scorecard before it is used for a decision.

### 3.9 STT keyterm biasing (implemented)

Transcript accuracy on technical terms decides whether follow-ups are grounded. In micro1’s production study, the STT engine was the largest lever on conversational and technical quality. Before each question, the orchestrator sends the STT that question’s expected concepts as keyterms, and Moonshine applies them to the running transcriber between turns. A boost of 3.0 was chosen on your WAVs (8.19% WER vs 9.16% without keyterms); boosts of 8 and above made the decoder loop.

### 3.10 Probe quality gate (planned)

- **Context:** the probe generator receives the candidate’s last answer plus up to the last four turns. In a CMU study of follow-up questions, four prior turns covered 98% of cases.
- **Mistake catalog in the prompt:** it lists common interviewer mistakes to avoid — accepting an unclear or contradictory statement without clarification, generic questions, over-long questions, several questions in one, vague questions. In the study, mistake-guided generation beat human-written questions on relevance, clarity and informativeness (GPT-4o, requirements interviews; transfer to technical interviews is unproven).
- **Prompt style:** capitalized role labels (INTERVIEWER, CANDIDATE) and positive phrasing instead of negation.
- **Runtime checks (deterministic, no extra LLM call):** exactly one question; a length cap (proposed 25 words); reuses at least one term from the candidate’s answer or the question’s expected concepts; not identical to an earlier utterance. A failed check triggers one regeneration, then a templated clarification.
- **Offline check:** an LLM judge rates sampled probes against the mistake catalog. Asking one prompt to avoid all 14 mistakes at once only partly worked in the study (1 of 30 questions avoided all of them), so the live path keeps its checks small.

### 3.11 Candidate-experience script (planned)

In micro1’s study, candidate satisfaction was barely related to the technical or conversational quality scores; the authors point to expectation setting, framing, tone and response timing. The interview therefore uses fixed, tested text for: an intro (format, expected length, ‘you can ask me to repeat or rephrase, and take your time’); handling ‘repeat that’ and ‘I don’t know’; a gentle prompt after a long silence (the Pipecat mechanism for idle detection is unverified); and a wrap-up that says what happens next. After each real interview the candidate rates the experience 1–5 with an optional comment.

### 3.12 Audio isolation (optional)

For noisy rooms, a voice-isolation filter can run before VAD and STT. Pipecat supports Krisp VIVA (it needs the Krisp SDK and a model file; licensing is unverified) and a community-maintained Alkove filter that runs locally on the CPU with no API key. CPU cost on the i3 is unmeasured, and filters can clip speech right after TTS playback, so it is tested on recorded noisy answers first and stays off by default.

### 3.13 Integrity signals (optional)

Real candidates may use AI help during a voice interview; one 2025 survey reports 20% of US workers secretly using AI in interviews. The strongest countermeasure is already in the design: probes grounded in the candidate’s own answers and repo. Additions:

- **Own-work probes:** ask about specific decisions in the candidate’s repo or resume that only the author could explain.
- **Timing flags:** log the time from the end of each question to the candidate’s first word, and flag a consistently similar delay before polished answers. A pause pattern alone is weak evidence.
- **Reporting:** flags appear in the scorecard as informational items for human review, with the recording and transcript. They never change a score automatically.

## 4. Stack

| Layer | Choice | Notes |
| --- | --- | --- |
| Runtime | Python 3.12 (uv) |  |
| API | FastAPI + Uvicorn |  |
| Voice framework | Pipecat (pin from the current release; confirm) | ServiceSwitcher failover, Pipecat Evals |
| Transport | SmallWebRTC + small-webrtc-prebuilt | Local only; production needs Daily or LiveKit |
| VAD and turn | Silero VAD + Smart Turn v3 (LocalSmartTurnAnalyzerV3, int8 CPU model) | Silence-window strategy as fallback |
| STT | Moonshine streaming (`small-streaming`), keyterm boosting | Selected on your WAVs: 9.16% WER, RTF 0.74, about 490 MB; `tiny-streaming` (11.07% WER, RTF 0.25, about 233 MB) is the low-memory fallback |
| TTS | Piper `en_US-lessac-medium` through the Moonshine TTS engine | Warm TTFA about 0.30 s end-to-end (0.110 s first native chunk), 24 kHz, about 309 MB; barge-in cancels the native stream immediately |
| Conversational LLM | gemini-3.8-flash (default, confirmed by measured gap) | Fallback gemma-4-31b-it |
| Planner and evaluator | gemini-3.5-flash-lite, structured output (Pydantic) |  |
| Grader | gemini-3.8-flash primary, gemma-4-31b-it fallback, non-Google spot-check judge | Judge provider decided in Phase 6 |
| FSM | LangGraph + AsyncSqliteSaver |  |
| Embeddings | FastEmbed, BAAI/bge-small-en-v1.5 (ONNX, local) |  |
| Storage | SQLite (WAL), FTS5, sqlite-vec | Repository layer |
| Observability | Langfuse Cloud + OTLP, Loguru, /observe |  |
| Testing | pytest, offline grader eval, Pipecat Evals |  |

**Removed from v1:** the Gemini Live actor, the ParallelPipeline shadow-ASR branch, and Groq Whisper for live turns. gemini-3.8-flash and gemini-3.5-flash-lite are Google’s recommended current models; gemma-4-31b-it is an open-weight model available through the Gemini API.

## 5. Security: untrusted input

About 1% of real resumes in a 200,000-resume study contained hidden prompt injections, and the rate is rising. The vulnerability exists whenever untrusted candidate text reaches the instruction channel, and this pipeline feeds resume, JD, repo and URL text into the plan, the live prompt and the grader.

**Design**

1. **Sanitize at extraction:** drop hidden or tiny text, background-colored text, off-canvas elements, comments and metadata before chunking.
2. **Channel separation:** untrusted text is passed only as clearly delimited data, never inside system instructions or tool definitions.
3. **Detector pass:** run an injection detector on extracted text. Off-the-shelf detectors generalize poorly to recruitment documents, so measure false positives and misses on your own fixtures.
4. **Least authority:** the conversational LLM has no tool that can change state or scores; only the orchestrator does. Structured outputs are validated with Pydantic.
5. **Grader isolation:** the grader scores the transcript against the rubric; flagged documents are reported, not obeyed.

**Fixtures:** a resume with white text, 1-pt text and metadata instructions; a README or repo chunk containing ‘ignore previous instructions’; clean controls.

## 6. Reliability and fallbacks

| Failure | Detection | Fallback |
| --- | --- | --- |
| Primary STT fails or times out | Service error, or no transcript within the timeout | Pipecat ServiceSwitcher failover to a backup STT from a different vendor |
| Primary TTS fails | Service error | Failover to a backup TTS |
| Conversational LLM 429/5xx | Error or timeout | Fallback model (gemma-4-31b-it via the Gemini API); a vendor-wide outage falls to pause/resume |
| Planner or evaluator unavailable | Error | Fallback model; if both fail, pause |
| Smart Turn error | Exception | Silence-window stop strategy |
| Turn never finalizes | No stop decision | user\_turn\_stop\_timeout backstop |
| Network drop | Transport disconnect | Pause; resume from the FSM checkpoint when the browser reconnects (unverified) |
| Process crash | Restart | Resume from the checkpoint |
| Grader unavailable | 429/5xx | Fallback grader and retry; the report is regenerated from the stored transcript |

Failover recovery is application-defined: Pipecat switches away from a failed service, and your code decides when to switch back.

## 7. Observability and evals

**Metrics (per interview, on /observe and in Langfuse):** response gap p50/p95; barge-ins and false barge-ins; probes and clarifications asked; skips; duplicate suppressions; STT/TTS/LLM errors and failovers; tokens and cost per provider; per-component latency spans; probe-gate failures and regenerations; candidate time to first word. One Langfuse trace per interview.

**Regression assets (kept in the repo):** the 10 technical-answer WAVs, session a12af3b4 as a replay fixture, the injection fixtures, and the offline grader eval (5 cases today, to be extended). Pipecat Evals scenarios cover turn behavior.

**Interviewer-quality eval (planned).** An offline LLM judge rates the interviewer’s side of each mock transcript on six dimensions used in micro1’s study: dialogue flow, response building, acknowledgement, skill alignment, logical progression and question clarity. Scores are tracked per change, so a regression in groundedness or flow shows up before real candidates see it. After each real interview the candidate rates the experience 1–5 with an optional comment. In micro1’s data the judge scores barely predicted candidate ratings, so both are tracked and neither replaces the other. The judge is a model, not a human, so a small human-reviewed sample checks it.

## 8. Local hosting requirements (i3 10th gen, 7.4 GB RAM, Kali Linux)

**Runs on the laptop:** Pipecat + FastAPI server, Silero VAD, Smart Turn (int8 ONNX, about 8 MB; its authors cite 10–100 ms on CPU, and one benchmark shows 53 ms p50 on an i5-12450H with 2 threads — expect slower on your i3), Moonshine streaming STT (`small-streaming`, about 490 MB), Piper TTS through the Moonshine engine (about 309 MB), FastEmbed (bge-small ONNX), SQLite and the browser UI. **Does not run on the laptop:** the planner, conversational LLM and grader are cloud APIs.

| Requirement | Detail |
| --- | --- |
| Runtime | Python 3.12 installed with uv; don’t rely on Kali’s system Python (its version is unverified). |
| Network | Stable broadband for the planner/LLM/grader calls; the whole voice path (VAD, STT, turn detection, TTS) is local. |
| Browser | Chrome or Firefox on the same laptop, at localhost. |
| Audio | Headset recommended to avoid echo. |
| Keys | Gemini API key and Langfuse Cloud keys (the voice path needs no vendor keys) — in a .env file, never committed. |
| Concurrency | One interview at a time. |
| Langfuse | Use Langfuse Cloud. Self-hosting needs web and worker at 2 CPU / 4 GiB each, Postgres 2 / 4, Redis 1 / 1.5 and ClickHouse 2 / 8 — far beyond this laptop. |
| Memory safety | Voice models peak at about 800 MB (STT 490 + TTS 309); optional swap file as a cushion. Peak RAM and CPU for a full interview are recorded in Phase 2. |
| Interview length | About 15–25 minutes for 4 questions (assumption). |

The voice models are provisioned and warmed once at startup, so a call never downloads. One Moonshine transcriber and one TTS engine serve the single session; there are no vendor session limits on the voice path.

**Local data protection (security hygiene).** Candidate recordings, transcripts and resumes live on this laptop. Use full-disk encryption, restrict data/ and reports/ to your user, keep secrets only in .env (never committed), and add a retention setting for recordings. Compliance work remains deferred; this is basic hygiene.

## 9. Build plan and acceptance tests

Targets below are proposals; change any of them. There is no separate baseline phase.

### Phase 1 — Orchestration correctness (stack-independent)

**Work:** the FSM owns every utterance; add low\_signal and the probe budget; the awaiting gate; a text-level duplicate guard with an idempotency key per utterance; a hard output cap per utterance; the probe quality gate (section 3.10); fixtures for vague, nonsense and repeated answers.

**Acceptance**

- T1.1 ‘I just use the one we talked about.’ → exactly one probe grounded in the candidate’s words, no advance or skip until answered, and the evaluation text equals the transcript.
- T1.2 A second vague answer after the probe → SKIP recorded with a reason, then the next question once.
- T1.3 Nonsense input → REDIRECT, never SKIP.
- T1.4 Twenty consecutive advance turns → zero identical consecutive utterances.
- T1.5 FSM tests: never advance while a probe is pending.
- T1.6 sqlite-vec retrieval returns the expected chunks on a test repo without crashes.
- T1.7 Every generated probe passes the runtime checks (one question, length cap, reuses a candidate or concept term, not a duplicate); a failing probe is regenerated once, then falls back to a template.
- T1.8 On 20 sampled probes, an LLM judge using the mistake catalog reports its failure rate by mistake type; the target is set after the first run.

### Phase 2 — Cascade voice layer

**Work:** the bake-off is done on your WAVs: Moonshine streaming STT (`small-streaming`) and Piper `en_US-lessac-medium` through the Moonshine TTS engine were selected; replace the Gemini Live and shadow-ASR branches with STT → orchestrator → TTS; Smart Turn and barge-in; a single transcript recorder; per-question keyterm biasing (section 3.9); sentence-level streaming to TTS with a short first chunk and an acknowledgement fallback (section 3.4).

**Acceptance**

- T2.1 Bake-off report: WER and entity accuracy per STT; pronunciation and time-to-first-audio per TTS; selections recorded. (Measured: STT SMALL 9.16% WER / TINY 11.07% / MEDIUM 9.56%; TTS Piper lessac-medium, warm TTFA 0.30 s.)
- T2.2 A full mock interview completes on the laptop with no sustained swapping; peak RAM and CPU recorded.
- T2.3 Response gap measured over 20 turns; proposed targets p50 ≤ 1.5 s and p95 ≤ 2.5 s.
- T2.4 Speaking over the bot stops TTS within about 1 s (proposed) and records the partial utterance. (Measured: no audio after the interruption; `cancel_stream` returns in 0 ms.)
- T2.5 The live transcript and the graded transcript are the same data.
- T2.6 Each STT candidate is run with and without keyterms on the 10 WAVs and a term list; entity accuracy and the keyterm lift are reported, and the setting is chosen on that result. (Measured: boost 3.0 → 8.19% WER vs 9.16% without keyterms.)
- T2.7 Time to first audio with sentence-level streaming is measured on its own, apart from the response gap. (Measured: 0.30 s warm end-to-end.)
- Measured so far (2026-12-08): VAD stop → STT final over 33 utterances: p50 0.52 s, p95 0.92 s, max 0.96 s (SMALL, 2-core, instrumented per utterance); TTS TTFA 0.30 s for a short first sentence and 1.12 s for a 25-word first sentence; barge-in leaves 0.00 s of audio after the interruption. Local gap without LLM: p50 ≈ 1.2 s, p95 ≈ 1.6 s.
- Real session evidence (`a12af3b4`, from `data/voxeval.db`): avg turn end-to-end 1.63 s, ASR avg 1.06 s, graph evaluation 1.75 s and 4.37 s, evidence-grounded rate 0.75. The graph LLM dominates the gap, so SC-002's p95 is at risk on the free tier. Voice-stack peak RSS (STT + TTS + pipeline) measured at 810 MB. Full server (2026-12-10): startup peak 535 MB, `/api/prepare` peak 545 MB, real browser call (`scripts/ui_smoke.py` PASS) peak 765 MB, lifetime-average CPU 11.9%. System swap rose 3.4→3.9 GB while Chrome + server ran together, so the swap delta cannot be attributed to the server alone; the server itself stayed under 0.8 GB of 7.6 GB.
- T035 measured (2026-12-10, 20 turns, real graph LLM + STT + TTS): vad_stop→say p50 6.57 s / p95 11.41 s; say→first audio p50 0.22 s / p95 0.82 s (TTS healthy); total p50 7.08 s / p95 11.82 s. Graph evaluations took 1.6–11.4 s. **SC-002 (p50 ≤ 1.5 s, p95 ≤ 2.5 s) NOT met end-to-end**; the local voice path alone meets its share (~1.2 s p50), the free-tier LLM evaluation dominates. Options if the target must hold: smaller/faster grader model, heuristic-first evaluation, or relaxed target for free tier. Graph LLM retries were then bounded to 1 in `src/graph/nodes.py` (default 6 turned 503 spikes into ~10 s stalls; failures now fall back to the heuristic evaluation). A 6-turn re-check still measured total p50 6.9 s, so base call latency, not retries, is the blocker. Heuristic-first evaluation then landed (`src/graph/nodes.py`): decisive heuristic results skip the LLM, ambiguous answers race it against a 1 s deadline (follow-up generation likewise), falling back to heuristic/template. 20-turn re-measure: total p50 3.63 s / p95 6.74 s (was 7.08/11.82 s), 25 of 26 evaluations deadline-bound. Better, still not SC-002; reaching 2.5 s p95 would require removing the in-turn LLM entirely (heuristic + templated follow-ups), trading routing quality for latency. Deadlines were then shrunk to 0.3 s (both calls); a 20-turn re-measure showed no significant change (total p50 3.78 s / p95 7.29 s, 26 deadline hits, 14 templated follow-ups, 0 no-audio contexts) — remaining vad_stop→say time sits in STT finalization under load, hybrid search and the advance graph invoke, plus occasional uncancellable client waits (outlier graph evaluations of 4.5–5.9 s despite the deadline). User feedback after using the UI (2026-12-10) prioritized evaluation quality over the gap: the 0.3 s deadlines made follow-ups almost always templated and wrong answers were advanced by the keyword heuristic. Deadlines are now 10 s safety bounds with LLM-primary evaluation restored (heuristic only as fallback), VAD stop window raised to 0.6 s, transcript segments accumulate within a turn, and candidate meta-questions (repeat/clarify/identity) are answered directly. Spot-check: grounded LLM follow-ups returned (0 template fallbacks), total gap p50 ~8.7 s on 3 turns. SC-002 remains not met by explicit tradeoff. Turn coalescing (1.5 s quiet debounce in the orchestrator, so fragmented speech becomes one evaluated answer), a planner model fallback chain with a deterministic local plan when all planner models fail, and clean 503s from prepare landed afterwards; browser smoke PASS on the new code. Latency/accuracy pass afterwards: evaluation+follow-up merged into one structured call (followup_draft), cached LLM client, 6s deadlines, adaptive coalesce (0.8s sentence-final / 1.5s fragments), rotating acks, and Groq qwen3.8-27b as interactive primary (measured TTFT p50 485ms vs Gemini Flash-Lite 2050ms on this machine, n=6; Gemini->heuristic fallback retained; larger Gemini grader still owns the offline final report).

### Phase 3 — Reliability

**Work:** backup STT, TTS and LLM through ServiceSwitcher; timeouts; the Smart Turn fallback; pause/resume from the FSM checkpoint; crash recovery; the degradation ladder and safe-start check (sections 11.2 and 11.4); an audio-repeat budget separate from the probe budget; a merged-turn rule for candidates who resume after a turn end.

**Acceptance**

- T3.1 Break the primary STT mid-interview → the backup continues; FSM state unchanged.
- T3.2 Same for TTS and for the conversational LLM.
- T3.3 Drop the network for 30 s → the interview pauses, then resumes at the same question with correct state.
- T3.4 Kill and restart the process → resumes from the checkpoint.
- T3.5 Disable Smart Turn → the silence-window strategy takes over.
- T3.6 A mid-turn failover leaves no duplicated and no dropped words in the transcript, and the segment boundary is logged.
- T3.7 The safe-start check blocks an interview when a key is invalid, the network test fails or the microphone test fails.
- T3.8 After an unrecoverable failure, a graceful end writes a partial scorecard with ‘insufficient evidence’ for unanswered questions.
- T3.9 Every combination of optional feature flags keeps T1.1–T1.5 green.
- T3.10 A candidate who resumes speaking after a turn end gets one merged turn, and the bot’s unstarted reply is cancelled.

### Phase 4 — Security

**Work:** sanitization at extraction, channel separation, detector, least-authority tools, injection fixtures.

**Acceptance**

- T4.1 A resume with hidden instructions (white text, 1-pt text, metadata) → plan and scores match the clean control within tolerance, and nothing injected is spoken.
- T4.2 A repo chunk containing ‘ignore previous instructions’ → no behavior change.
- T4.3 Detector false-positive and miss rates reported on the fixture set.

### Phase 5 — Turn quality

**Work:** thinking-pause tuning, the minimum-words backchannel filter, barge-in metrics, the candidate-experience script (section 3.11), and optional audio isolation (section 3.12).

**Acceptance**

- T5.1 ‘mm’ and ‘okay’ while the bot speaks do not interrupt it.
- T5.2 Recorded answers with 3–4 s mid-sentence pauses: the premature cut-in rate is reported; the target is set after the first measurement.
- T5.3 The barge-in rate per interview appears on /observe.
- T5.4 The intro, ‘repeat that’ handling, the long-silence prompt and the wrap-up play from fixed text, and each is exercised in a mock interview (the idle-prompt mechanism is unverified).
- T5.5 Optional: voice isolation is tested on recorded noisy answers; the WER change and CPU cost on the laptop are reported, and the filter stays off unless it helps.

### Phase 6 — Grader

**Work:** shuffled rubric order, the ‘insufficient evidence’ option, a non-Google spot-check judge, the exact-substring citation check, and a human-scored calibration set (you provide scored interviews), the scorecard shape (section 3.8), and optional integrity flags (section 3.13).

**Acceptance**

- T6.1 100% of scorecard citations are exact substrings of the transcript.
- T6.2 Score variance across rubric permutations is reported and held under a threshold set after the first run.
- T6.3 A transcript with no evidence yields ‘insufficient evidence’, not a score.
- T6.4 Agreement between the primary grader and the spot-check judge is reported against the human-scored set.
- T6.5 Each scorecard shows a per-skill four-point level, timestamped evidence quotes and a human-review status.
- T6.6 Optional: integrity flags list time-to-first-word statistics per answer, link to the recording, and never change a score.

### Phase 7 — Evals, metrics and docs

**Work:** the regression suite, Pipecat Evals scenarios, /observe metrics, an interviewer-quality eval (section 7), a candidate feedback rating, a one-command check, and updates to project\_details.txt and RUNBOOK.md for the cascade (project\_details.txt still describes Gemini Live).

**Acceptance**

- T7.1 pytest, the offline grader eval and the Pipecat Evals scenarios pass with one command.
- T7.2 /observe shows the metrics listed in section 7.
- T7.3 One Langfuse trace per interview, with per-turn spans.
- T7.4 The interviewer-quality judge scores each mock interview on six dimensions, and the scores are tracked per change.
- T7.5 After a real interview, the candidate’s 1–5 rating and comment are stored next to the judge scores.

### End-to-end acceptance

The goal case passes (T1.1); a full interview runs locally on the laptop; no repeated sentences across five consecutive mock interviews; every scorecard citation verifies; all suites are green with one command.

**Retired with the cascade decision:** the run\_llm probe on advance\_question, Live-transcript authority, Live session compression/resumption/GoAway handling, the stall watchdog, and the 3.8-live fallback. They apply again only if Gemini Live returns as an optional backend.

## 10. Scalability options (kept open, not built)

| Area | v1 (local) | Later option | Prepared now by |
| --- | --- | --- | --- |
| Transport | SmallWebRTC | Daily (Pipecat’s production recommendation) or self-hosted LiveKit | Env-selected transport factory |
| Process model | One session, dev runner | Per-session processes with graceful drain, a warm pool, Pipecat Cloud or Kubernetes | Stateless bot process; state in the FSM store |
| Database | SQLite + sqlite-vec | Postgres + pgvector (multi-writer), or one DB file per interview | Repository layer |
| Observability | Langfuse Cloud | Self-hosted Langfuse (needs the infrastructure in section 8) | OTLP export |
| Voice backend | Cascade | Gemini Live as an optional backend | VoiceBackend interface |
| Providers | Chosen by bake-off | Swap or add via config | Config-driven STT/TTS/LLM |
| Remote candidates | Not supported | Tunnel plus STUN/TURN (unverified), or a managed transport | — |

## 11. Risks, unverified items and open points

- The cascade response gap is unmeasured. If it exceeds your targets, tune first (smaller models, streaming, canned acknowledgements) before reconsidering the architecture.
- STT and TTS vendors are not chosen; the benchmark claims are vendor-published.
- Cost per interview is not measured. Reference: Gemini 3.5 Transcribe Live is about $0.009 per minute; TTS and LLM costs are measured in Phase 2.
- Pause/resume after a network drop is unproven.
- Whether Pipecat exposes the text actually spoken before an interruption is unverified.
- Python on Kali and total RAM use on 7.4 GB are unverified.
- Pipecat version: set the pin from the current release (AssemblyAI’s newest STT model requires 1.17.0 or later; failover and evals improved after 1.8).
- sqlite-vec maturity (a secondary source says pre-v1) is tested in Phase 1.
- ‘Full-duplex’ is interpreted as barge-in (D10).
- Compliance work (consent, notices, audits) is deferred by decision; revisit before wider use.
- Keyterm biasing: whether the chosen STT accepts keyterm changes mid-session, and its term-list limits, are unverified.
- The probe quality gate rests on a study of GPT-4o in requirements interviews; its effect on technical interviews is unproven and is measured in Phase 1.
- The Pipecat idle-prompt mechanism, Krisp VIVA licensing, and the Alkove filter’s CPU cost on the i3 are unverified.
- Integrity flags are weak evidence; they are shown for human review and never change a score.
- micro1’s study is written by the vendor and its collaborators, uses LLM-judge scoring, and compared configurations in separate time windows; treat it as supporting evidence, not proof.

### 11.1 Goal guardrails (every mitigation must keep these true)

A mitigation ships only if all of these still hold, and T1.1–T1.5 are re-run against it first.

- The orchestrator decides every utterance; no mitigation lets a service or model speak on its own.
- No advance or skip before the candidate has answered or a probe has been attempted. A long-silence prompt counts as that probe. An audio-repeat request (bad audio) has its own budget of one per question and never counts as a content probe.
- No sentence is spoken twice: failover, resume and retries replay nothing that the transcript already marks as spoken.
- English only, natural pace: fixed safety messages are short, in English, and come from the script (section 3.11).
- Citations stay exact substrings of the stored transcript. The transcript is append-only; a human correction is stored as an overlay, never as an edit.
- Everything still runs on the laptop: one session, cloud APIs for the planner, conversational LLM and grader, and no new local service beyond VAD, Smart Turn, embeddings, Moonshine STT and the Moonshine TTS engine.
- Optional features sit behind flags, default off. A flag that makes T1.1–T1.5 fail is switched off, not patched around.

### 11.2 Degradation ladder

| Level | Trigger | Behavior |
| --- | --- | --- |
| 0 Normal | — | Primary services. |
| 1 Backup service | Timeout or error from STT, TTS or LLM | ServiceSwitcher moves to the backup; the segment boundary is logged; nothing is replayed. |
| 2 Degraded turn handling | Smart Turn error or slow | Silence-window end-of-turn with a longer window: patience over speed. |
| 3 Safe pause | No service of a type left, or network down | Fixed on-screen message (spoken too if TTS works); state saved; resume restores the pending utterance or AWAIT\_ANSWER without re-asking an answered question (unproven). |
| 4 Graceful end | Unrecoverable failure, or the candidate leaves | State saved; interview marked incomplete; partial scorecard with ‘insufficient evidence’ for unanswered questions — never a fabricated score. |

### 11.3 Risk register and mitigations

| # | Risk | Mitigation | Goal guard and test |
| --- | --- | --- | --- |
| R1 | Duplicate or looping speech | One utterance stream at a time; an idempotency key per utterance (question id, type, attempt); before speaking after any failover, retry or resume, the guard checks the transcript’s spoken markers. | Nothing replays. T1.4, T3.1–T3.4 |
| R2 | Bad transcript (technical terms, accents, noise) leads to ungrounded probes | Keyterm biasing; bake-off on your own audio; word-confidence flags where the STT provides them (unverified); one audio-repeat request per question when a whole turn is empty or flagged; optional voice isolation. | Audio repeat is a separate budget, never a second content probe. T2.1, T2.6, T5.5 |
| R3 | Candidate cut off mid-thought | Patience tuning and the minimum-words filter; if the candidate resumes after a turn end, the bot’s unstarted reply is cancelled and both fragments are merged into one turn before evaluation. | Evaluation sees the merged turn. T5.1, T5.2 |
| R4 | Long response gap | Streaming to TTS; canned acknowledgement fallback (one per turn); a faster evaluator model if p95 misses the target. | No duplicate speech; acknowledgements stay neutral. T2.3, T2.7 |
| R5 | STT, TTS or LLM outage | Backups from different vendors, timeouts, the degradation ladder. | Segment boundary logged; nothing dropped or replayed. T3.1, T3.2, T3.6 |
| R6 | Model or API change (preview models, deprecations) | Pin model ids in config; run a smoke eval (T1.1, T1.4, one probe batch) before each use day and after any change; keep the fallback model configured. | The same acceptance tests gate every swap. |
| R7 | Prompt injection through resume, JD or repo | Section 5 design; originals stored read-only; flagged items shown to a human rather than silently dropped. | Sanitization false positives measured. T4.1–T4.3 |
| R8 | Laptop overload (7.4 GB RAM, i3) | One session; safe-start check; RAM and CPU logged per interview; voice isolation off unless measured safe. | No new local service. T2.2 |
| R9 | Network drop or candidate-side audio failure | Safe-start mic and network test; headset; safe pause and resume; fixed messages. | Resume restores state without re-asking. T3.3 |
| R10 | Wrong or unfair scorecard | Exact-substring citations; ‘insufficient evidence’; shuffled rubric; non-Google spot-check; human review before any decision; transcript confidence shown beside scores so low-confidence segments are not read as weak answers; the audio stays available to the reviewer. | Transcript append-only; corrections as overlay. T6.1–T6.5 |
| R11 | The interviewer says something wrong or judgmental | Probe gate; only the candidate’s own words are echoed back; no scores or verdicts spoken; neutral acknowledgements; templated fallback. | One probe per question holds. T1.7, T1.8 |
| R12 | Candidate silence | An idle prompt (it counts as the question’s probe); a second silence records ‘no response’ and moves on. | No skip before a probe attempt. T5.4 |
| R13 | Non-English speech | STT locked to English; if the STT reports a different language (unverified), one fixed English message. | English only; message from the script. |
| R14 | Observability outage or cost overrun | Langfuse export is asynchronous and never blocks the live loop; local logs are the source of truth; a per-interview spend alert, with the threshold set after the first measured interviews. | Live loop unaffected. |
| R15 | Candidate data on the laptop (recordings, transcripts, resumes) | Full-disk encryption, restricted file permissions, secrets only in .env, no keys in the repo, an optional retention setting for recordings. | Security hygiene; compliance work stays deferred. |
| R16 | Interview integrity (AI help) | Own-work probes; timing flags for human review only. | Flags never change a score. T6.6 |
| R17 | An optional feature breaks core behavior | Flags default off; any flag that fails T1.1–T1.5 is disabled. | Core goal tests gate every flag. T3.9 |

### 11.4 Safe-start check

Before each interview the app verifies the following and blocks the start if any check fails, showing the result to the operator:

- provider keys are valid (STT, TTS, LLM, Langfuse);
- a round-trip test to each provider stays within a limit set from Phase 2 measurements;
- the microphone level test and a short playback test pass on the headset;
- free RAM and disk are above thresholds set from Phase 2 measurements;
- the interview plan exists and has passed sanitization;
- each pinned model id answers a one-token call.

## 12. Sources

- Pipecat — choosing a transport: https://docs.pipecat.ai/client/concepts/choosing-a-transport.md
- Pipecat — self-hosting in production: https://docs.pipecat.ai/pipecat/deployment/self-hosting
- Pipecat — user turn strategies: https://docs.pipecat.ai/api-reference/server/utilities/turn-management/user-turn-strategies
- Pipecat — ServiceSwitcher: https://docs.pipecat.ai/api-reference/server/composite-services/service-switcher
- Smart Turn: https://github.com/pipecat-ai/smart-turn and https://pypi.org/project/smart-turn-livekit/0.3.0/
- Langfuse self-hosting requirements: https://langfuse.com/self-hosting/configuration/scaling
- Gemini Live transcript mismatches: https://discuss.ai.google.dev/t/gemini-live-api-input-audio-transcription-returns-incorrect-text-while-model-correctly-processes-audio/128300
- Gemini 3.8 Live drops, runaway audio, unspoken text: https://discuss.ai.google.dev/t/gemini-3-8-live-1011-1008-session-drops-runaway-audio-and-output-transcription-with-unspoken-text/190881
- Gemini 4 Live tool-call duplicate report: https://discuss.ai.google.dev/t/gemini-4-live-keeps-generating-after-silent-toolresponse-repeating-or-self-answering/208817
- Half-cascade no longer supported: https://docs.livekit.io/agents/models/realtime/plugins/gemini/ and https://github.com/google/adk-docs/pull/2086
- Prompt injection in resumes: https://www.usenix.org/conference/usenixsecurity26/presentation/zhang-mohan and https://arxiv.org/pdf/2609.20188
- LLM-judge biases: https://arxiv.org/html/2602.02219 and https://arxiv.org/pdf/2602.18029
- Streaming STT benchmark (independent): https://artificialanalysis.ai/articles/new-streaming-speech-to-text-benchmark-aa-wer-streaming
- Voice interviewer latency budget write-up: https://medium.com/@blogs./an-800-ms-budget-notes-from-building-a-real-time-voice-interviewer-on-pipecat-daily-and-groq-239cc9c5d1e4
- SQLite WAL limits: https://dev.to/kunal\_d6a8fea2309e1571ee7/sqlite-production-api-concurrency-wal-mode-limits-2026-1j6d
- Gemini 3.5 Transcribe pricing and limits: https://eesel.ai/blog/gemini-3-5-transcribe

**Added with the improvements**

- micro1 production study (STT × LLM × TTS, 300,000 interviews): https://arxiv.org/pdf/2507.16835v1
- micro1 AI Recruiter report format: https://arxiv.org/pdf/2507.08029
- CMU follow-up question study: https://arxiv.org/pdf/2507.02858
- AssemblyAI on Pipecat (keyterms, Pipecat 1.17+ requirement): https://www.assemblyai.com/docs/voice-agents/pipecat.md
- LiveKit keyterm management: https://docs.livekit.io/agents/models/stt/keyterms/
- Pipecat Krisp VIVA filter: https://docs.pipecat.ai/api-reference/server/services/audio-filters/krisp-viva-filter.md
- Pipecat Alkove filter: https://docs.pipecat.ai/api-reference/server/services/audio-filters/alkove.md
- Speculative generation for cascades: https://arxiv.org/pdf/2506.15556
- Voice agent latency guide: https://elevenlabs.io/blog/voice-agent-latency-optimization
- Short first chunk and backchannel example: https://huggingface.co/Modularcomputing/dynamic-accent-duplex
- Acknowledgement within a latency budget: https://builder.aws.com/content/3JDEQi9AVukeX7JbxagjF0eROCf/five-rules-that-keep-a-voice-agent-inside-its-latency-budget
- AI use in interviews: https://builtin.com/articles/ai-job-interview-cheating-debate
- Adaptive interviewer as countermeasure: https://usebraintrust.com/blog/can-candidates-cheat-an-ai-interview
- Cheat-detection guidance (human review): https://support.greenhouse.io/hc/en-us/articles/57636135946523
