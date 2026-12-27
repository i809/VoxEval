# VoxEval Constitution
<!-- Local-first, graph-owned technical interview system. -->

## Core Principles

### I. Local-First Voice (NON-NEGOTIABLE)
Every audio model MUST run on the host machine: VAD, turn detection, speech-to-text
and text-to-speech. Cloud services are allowed only for text reasoning (planner,
conversational LLM, grader) and observability. No interview may depend on a cloud
voice API, and a call MUST NOT download a model: provisioning happens once at
startup, never while a candidate is waiting.

Rationale: candidate audio is sensitive, and local synthesis/recognition is the
only way to keep the voice loop under our latency control.

### II. One Source of Truth
The recorded transcript MUST be the only transcript used for conversation
history, grading and citations. There MUST be no parallel shadow-ASR path. The
LangGraph control plane MUST be the sole owner of interview state transitions;
processors may mirror the current question index for display, but MUST NOT commit
a transition on their own.

Rationale: duplicated state and duplicated transcripts drift, and drifted
state produces ungrounded questions and unverifiable scorecards.

### III. The Orchestrator Owns Every Utterance
No service or model may speak on its own. Core questions and follow-ups are
spoken verbatim from the graph's response, never rephrased by a model. Every
advance or skip MUST wait for the candidate to answer or for a probe to be
attempted.

Rationale: the interviewer's behaviour must be auditable and reproducible.

### IV. Evidence-Grounded, Citation-Verified
Questions MUST be grounded in retrieved context, and every scorecard citation
MUST be an exact substring of the stored transcript. When the primary grader is
unavailable, a clearly labelled degraded report MUST still be produced from
recorded FSM outcomes.

Rationale: an interview result that cannot be traced to evidence is worthless.

### V. Measured on Our Hardware, Not Vendor Claims
Every voice or latency decision MUST be justified by measurements on the target
laptop (i3, 2 cores/4 threads, 7.4 GB RAM) with our own audio. Published vendor
benchmarks alone are not sufficient evidence. Acceptance criteria MUST be
observable numbers, and a feature is not done until the smallest sufficient proof
(tests plus a measured run) passes.

Rationale: the target machine is the constraint; benchmarks from vendor GPUs do
not predict it.

## Additional Constraints

- Stack: Python 3.12 managed by `uv`; Pipecat 1.17; Moonshine streaming STT and
  Moonshine TTS engine with cached Piper voices; Silero VAD + Smart Turn v3;
  LangGraph with the async SQLite checkpointer; SQLite (WAL, FTS5, sqlite-vec);
  FastAPI + Uvicorn; SmallWebRTC transport.
- Deployment target: one interview at a time on a single Linux laptop (Kali
  Linux), CPU only. GPU hosting is a later option, never a v1 requirement.
- Free-tier services only: no paid cloud keys may be introduced when the local
  stack can meet the requirement.
- Secrets live in `.env` only and are never committed. Candidate recordings,
  transcripts and resumes are local data: restrict permissions and add retention
  controls before storing recordings.
- New local services, dependencies or configuration surfaces are allowed only
  when a lifecycle or acceptance need justifies them; state the tradeoff.

## Development Workflow

- Specs and plans live under `specs/`; the active design document is
  `VoxEval — Architecture, Stack and Build Plan (Cascade, Local v1).md`.
- Workflow: `/speckit.specify` → `/speckit.plan` → `/speckit.tasks` →
  `/speckit.analyze` → implement. Analysis is read-only; fixes are proposed and
  approved before editing.
- Every change to the voice path MUST pass the unit suite and a real-audio smoke
  run; latency and barge-in numbers are recorded in the plan document.
- No sentence is spoken twice: failover, resume and retries replay nothing the
  transcript already marks as spoken.
- English only, natural pace; fixed safety messages are short and scripted.
- `project_details.txt` is historical (pre-cascade); it MUST NOT be treated as
  the current design.

## Governance

This constitution supersedes ad-hoc practice. Amendments require a written
proposal, a version bump and a migration note for affected specs and code.
Versioning is semantic: MAJOR for removed or redefined principles, MINOR for a
new principle or materially expanded guidance, PATCH for clarifications.
Every spec, plan and review MUST verify compliance with the principles above; a
violation blocks completion unless the constitution itself is amended first.
Complexity must be justified against Principle V's measurement rule.

**Version**: 1.0.0 | **Ratified**: 2026-12-08 | **Last Amended**: 2026-12-08
