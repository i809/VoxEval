# Feature Specification: Local Cascade Voice Interviewer

**Feature Branch**: `001-local-cascade-interviewer`

**Created**: 2026-12-08

**Status**: Draft

**Input**: User description: "VoxEval end goal: a fully local cascade voice AI technical interviewer. A candidate talks to an AI interviewer in the browser; the interviewer asks questions grounded in the candidate's resume/repo, listens with local streaming speech recognition, runs a graph-owned interview state machine, speaks with local text-to-speech, handles barge-in, records one authoritative transcript, and grades the interview afterwards."

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Complete a spoken technical interview (Priority: P1)

A candidate opens the interview page, grants microphone access, and talks with an AI interviewer. The interviewer speaks a grounded question, listens to the answer, may ask one follow-up, acknowledges, and moves to the next question until the closing line.

**Why this priority**: This is the product. Without a complete spoken interview loop nothing else has value.

**Independent Test**: Run a prepared session end to end with a headset; verify the interviewer asks every rubric question, waits for answers, asks at most one follow-up per question, and closes the interview.

**Acceptance Scenarios**:

1. **Given** a prepared session, **When** the candidate connects and speaks an answer, **Then** the interviewer responds and eventually asks the next question without the candidate touching the UI.
2. **Given** the last question was answered, **When** the interviewer finishes, **Then** it speaks a closing line and the session ends.
3. **Given** the candidate is still thinking, **When** they pause mid-answer, **Then** the interviewer does not cut them off or advance.

---

### User Story 2 - Interrupt the interviewer naturally (Priority: P2)

The candidate can start talking while the interviewer is speaking; the interviewer stops promptly and the interrupted text is recorded as interrupted, not as completed.

**Why this priority**: Barge-in is what makes the conversation feel human; without it the interview is a walkie-talkie.

**Independent Test**: Speak over a long question; measure that audio stops within one second and an interruption marker appears in the transcript.

**Acceptance Scenarios**:

1. **Given** the interviewer is speaking, **When** the candidate talks over it, **Then** playback stops within one second.
2. **Given** an interruption happened, **When** the transcript is inspected, **Then** it contains the interruption marker and the text actually spoken.

---

### User Story 3 - Prepare a grounded interview (Priority: P3)

An operator provides the candidate's resume, an optional job description, and an optional repo or web page; the system compiles a 3-5 question rubric with expected concepts and opens a session.

**Why this priority**: Grounding is what separates this from a generic chatbot, but a session can be demonstrated with pasted material.

**Independent Test**: Submit resume text through the setup page and verify a session with a rubric and questions is created and the interview page opens.

**Acceptance Scenarios**:

1. **Given** resume text and a role, **When** the operator submits the setup form, **Then** a session is created with 3-5 questions grounded in that material.
2. **Given** no prepared session, **When** someone tries to start an interview, **Then** the request is refused instead of inventing a demo candidate.

---

### User Story 4 - Read an evidence-cited scorecard (Priority: P4)

After the call, the operator reads a report scoring the candidate against the rubric, with quotes that appear verbatim in the transcript and a clear fallback when the grader is unavailable.

**Why this priority**: The interview result is the product's output, but it depends on the transcript recorded during the call.

**Independent Test**: Finish a short interview, open the report, and check every cited quote against the stored transcript.

**Acceptance Scenarios**:

1. **Given** a finished interview, **When** the report is requested, **Then** it contains per-question scores, evidence quotes and a hire recommendation.
2. **Given** both grader models are unavailable, **When** the report is requested, **Then** a clearly labelled degraded report is still produced from recorded outcomes.
3. **Given** a citation in the report, **When** it is compared to the transcript, **Then** it is an exact substring.

---

### User Story 5 - Operate locally and observe the call (Priority: P5)

The operator runs the interview on one laptop, sees live health and quality counters, and is confident that candidate audio never leaves the machine.

**Why this priority**: Local operation is a hard product constraint (privacy and cost), and observability makes failures diagnosable, but neither is the conversation itself.

**Independent Test**: Run an interview with the network monitor open; confirm no audio is uploaded and `/observe` reports counters.

**Acceptance Scenarios**:

1. **Given** a running server, **When** an interview is in progress, **Then** all speech recognition and synthesis happen on the host and only text requests reach cloud services.
2. **Given** a completed interview, **When** `/observe` is read, **Then** it shows per-session latency, barge-in and follow-up signals.

---

### Edge Cases

- The candidate is silent after a question: the interviewer must prompt or move on within a bounded time instead of hanging.
- The candidate answers the follow-up: the interviewer must not ask a second follow-up for the same question.
- The candidate goes off topic: the interviewer redirects to the current topic and repeats the question.
- The candidate disconnects mid-interview: the report is generated from what was recorded.
- Speech recognition is slow or noisy: the interviewer must not act on a stale answer from an earlier turn.
- The model cache is missing: startup reports the problem; a call never downloads.
- Two people try to interview at once: the second is refused (one interview at a time).
- A barge-in is just "mm-hm" backchannel: it should not count as an answer.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The system MUST prepare an interview session from candidate material (resume text or PDF, optional job description, optional repo or web page) and compile a rubric of 3-5 questions with expected concepts.
- **FR-002**: The system MUST refuse to start an interview without a prepared session.
- **FR-003**: The interviewer MUST speak the rubric question verbatim and MUST NOT let a model rephrase it or choose the order.
- **FR-004**: The system MUST recognize candidate speech locally, in streaming fashion, while the candidate is speaking.
- **FR-005**: The system MUST synthesize interviewer speech locally.
- **FR-006**: The system MUST end the candidate's turn only when they are done, tolerating thinking pauses, and MUST NOT evaluate an answer that has not been fully transcribed.
- **FR-007**: The system MUST ask at most one follow-up per question and MUST NOT advance before the candidate answered or the follow-up was attempted.
- **FR-008**: The system MUST stop speaking within one second when the candidate barges in, and MUST record the interruption with the text actually spoken.
- **FR-009**: The system MUST keep one authoritative transcript of both speakers and use it for grading; no parallel shadow transcript may exist.
- **FR-010**: The system MUST make interview state the single authority for every question transition and MUST persist it durably.
- **FR-011**: The system MUST speak a closing line after the last question.
- **FR-012**: The system MUST grade the finished interview against the rubric and retrieved context, emitting per-question scores, evidence quotes and a hire recommendation.
- **FR-013**: Every evidence quote in the report MUST be an exact substring of the stored transcript.
- **FR-014**: The system MUST produce a clearly labelled degraded report when the primary and fallback graders are unavailable.
- **FR-015**: The system MUST expose the report and live health/quality signals to the operator.
- **FR-016**: The voice path MUST be fully local: no candidate audio may be sent to a cloud service, and no model may be downloaded during a call (provisioning happens once at startup).
- **FR-017**: The system MUST support exactly one interview at a time and MUST reject a second concurrent interview with a clear message.
- **FR-018**: The system MUST persist sessions, turns, FSM events and reports locally, and MUST NOT commit secrets.

### Key Entities

- **Session**: one prepared interview; attributes: candidate name, role, source material reference, plan, status.
- **Interview Plan**: the compiled rubric; contains 3-5 Questions, an opening line, a context summary and an optional candidate profile.
- **Question**: topic, verbatim core question, expected concepts, one follow-up probe, grounding source.
- **Turn**: one recorded utterance; attributes: question index, speaker (candidate, bot, FSM event), content, timestamp.
- **Event**: an operational record; kinds include graph evaluation, question advanced, barge-in, transcript interruption.
- **Report**: post-call scorecard; attributes: per-question scores, evidence quotes, overall score, hire recommendation, degraded flag.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: A candidate can complete a 4-question spoken interview in one session, without touching the UI, within 25 minutes.
- **SC-002**: Median time from end of candidate speech to first interviewer audio is at most 1.5 s, and the 95th percentile at most 2.5 s, measured over 20 turns on the target laptop.
- **SC-003**: Speaking over the interviewer stops audio within 1 s in 100% of 10 barge-in trials.
- **SC-004**: 100% of scorecard citations are exact substrings of the stored transcript.
- **SC-005**: A report is produced for 100% of sessions that reach the first question, including when all graders are unavailable.
- **SC-006**: The live transcript and the graded transcript are byte-identical for 100% of sessions.
- **SC-007**: Technical-term word error rate on the local evaluation audio set is at most 12%.
- **SC-008**: A full interview runs on the target laptop (2 cores/4 threads, 7.4 GB) without sustained swapping, and 0 audio bytes leave the machine.
- **SC-009**: 90% of prepared sessions produce a rubric whose questions cite real source material (no fabricated chunks).

## Assumptions

- The candidate has a headset and a Chrome/Firefox browser on the same laptop; English only for v1.
- One interview runs at a time; there is no multi-tenant authentication in v1.
- Text reasoning (planner, conversational LLM, grader) may use cloud APIs on free-tier keys; the voice path may not.
- The operator supplies candidate material; no scraping of private sources without consent.
- GPU hosting is a later option, not a v1 requirement.
- `project_details.txt`, where it describes Gemini Live or shadow ASR, is historical and not a requirement source.
