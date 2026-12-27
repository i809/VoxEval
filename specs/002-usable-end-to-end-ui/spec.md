# Feature Specification: Usable End-to-End Interview UI

**Feature Branch**: `002-usable-end-to-end-ui`

**Created**: 2026-12-27

**Status**: Implemented 2026-12-27 — awaiting user confirmation before commit/push.

**Input**: User description: "Make the existing VoxEval browser UI usable end to end; add rubric review before joining, a consistent operations view, call recovery, progress indicators, report retry, and full browser flow verification."

The previous iteration (`001-local-cascade-interviewer`) shipped the core loop: `/setup` → `/interview/{id}` → `/report/{id}` → `/sessions`, with browser smoke proof. This feature hardens that loop so an operator can actually run a real interview without guesswork or dead ends.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Review the rubric before starting a call (Priority: P1)

An operator prepares an interview from candidate details and source material, reviews the generated questions and expected concepts, and only then opens the interview room for the candidate. If the rubric is wrong, they can go back and prepare again rather than discovering it during a live call.

**Why this priority**: The rubric determines the whole interview; starting a call with a bad rubric wastes the candidate's time and cannot be corrected mid-call.

**Independent Test**: Submit the preparation form, confirm the generated question list is displayed before any call starts, then proceed to the interview room from that review step.

**Acceptance Scenarios**:

1. **Given** a completed preparation form, **When** preparation succeeds, **Then** the operator sees the candidate name, role, question count and each question with its expected concepts before entering the interview room.
2. **Given** the rubric review, **When** the operator chooses to start, **Then** the interview room opens for that exact session.
3. **Given** preparation fails (planner busy, upload error, missing required fields), **When** the error is shown, **Then** the form remains usable and the operator can correct and resubmit without losing their input.

---

### User Story 2 - Run a call with clear state and recovery (Priority: P1)

A candidate or operator in the interview room sees whether the microphone is available, whether the call is connected, how far through the interview they are, and what the interviewer has said. If the connection drops or the microphone is blocked, they get an explicit recovery action instead of a dead page.

**Why this priority**: A live call with no status or recovery path is unusable on real hardware and networks.

**Independent Test**: Join a call with a test microphone, observe connection and progress indicators, then force a disconnect and verify a retry action is offered and works.

**Acceptance Scenarios**:

1. **Given** a prepared session, **When** the room opens, **Then** it shows the session identity, a clear "Join interview" action, and a specific message if the microphone cannot be accessed.
2. **Given** a joined call, **When** the interviewer and candidate speak, **Then** the live transcript updates and the current question progress is visible.
3. **Given** a dropped or failed connection, **When** the state changes, **Then** the UI offers a retry action that re-establishes the call for the same session without creating a new session.
4. **Given** the operator ends the interview, **When** the call closes, **Then** the UI shows that grading is in progress and links to the scorecard once ready.

---

### User Story 3 - Read and obtain the scorecard reliably (Priority: P2)

After a call, an operator reads the evidence-cited scorecard, downloads it in both formats, and can retry if grading is still running when the first wait expires.

**Why this priority**: The scorecard is the deliverable; an unrecoverable "not ready" state loses the interview result.

**Independent Test**: Open a scorecard for a graded session, verify scores and evidence quotes render and downloads work; open one for a pending session and verify the manual retry action.

**Acceptance Scenarios**:

1. **Given** a generated report, **When** the scorecard page opens, **Then** overall score, recommendation, summary and per-question evidence quotes, strengths and gaps are displayed.
2. **Given** a generated report, **When** the operator requests download, **Then** the JSON and Markdown files are downloaded rather than replacing the current page.
3. **Given** grading has not finished after the automatic wait, **When** the timeout expires, **Then** a manual "Check again" action is available and loads the report once it exists.

---

### User Story 4 - Operate and observe in one consistent interface (Priority: P2)

An operator moves between preparation, sessions, the scorecard and the live operations view without encountering a second visual language or broken navigation, and can list past sessions after a restart.

**Why this priority**: Mixed styling and inconsistent navigation make the tool feel unfinished and slow down operation.

**Independent Test**: Navigate through every page and confirm consistent styling, working navigation links, and that the sessions ledger lists prepared and completed sessions with correct links.

**Acceptance Scenarios**:

1. **Given** any page in the app, **When** it loads, **Then** the shared navigation and visual style are present and every link reaches its target.
2. **Given** a completed session, **When** the operator opens the sessions ledger, **Then** the session appears with its candidate, role, status, score when graded, and a working scorecard link.

---

### User Story 5 - Verify the complete flow end to end (Priority: P1)

A maintainer can prove the entire user journey — from filling the preparation form to seeing the generated scorecard — with a single automated browser check, and launch the app with a single documented command.

**Why this priority**: HTTP-level preparation bypasses real form errors; without a true browser flow check, UI regressions go unnoticed.

**Independent Test**: Run the browser smoke against a running server and confirm every step passes, then run the unit/route suite.

**Acceptance Scenarios**:

1. **Given** a running server, **When** the browser smoke runs, **Then** it submits the real preparation form, reviews the rubric, joins the call, observes a transcript turn, ends the call and reaches a rendered scorecard.
2. **Given** a fresh checkout, **When** the documented launch command is run, **Then** the app is reachable and ready to prepare an interview.

---

### Edge Cases

- Microphone permission denied or no input device: show a specific instruction and do not start a half-open call.
- Another interview already in progress: show the busy condition clearly instead of failing silently.
- Browser lacks WebRTC support: show a clear unsupported-browser message.
- Connection drops while grading is pending: retry action must not create a duplicate session or duplicate report.
- Report not ready after the automatic wait: manual retry remains available indefinitely; no false "failed" state.
- Preparation fails after PDF upload: preserve typed form inputs so the operator can retry.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST show the generated rubric (candidate name, role, question count, each question and expected concepts) before the interview room is entered.
- **FR-002**: System MUST let the operator proceed from the rubric review to the interview room for the same session, and return to preparation if the rubric is unsuitable.
- **FR-003**: System MUST display preparation failures inline and preserve form inputs for correction.
- **FR-004**: System MUST show connection state, question progress and a live transcript in the interview room.
- **FR-005**: System MUST provide a specific recovery message and a retry action when the microphone is unavailable or the call connection drops or fails.
- **FR-006**: System MUST allow the operator to end the call and show a grading-in-progress state until the scorecard is ready.
- **FR-007**: System MUST render overall score, recommendation, summary and every per-question evidence quote, strength and gap on the scorecard page.
- **FR-008**: System MUST offer JSON and Markdown downloads that save files rather than replacing the page.
- **FR-009**: System MUST provide a manual retry when the scorecard is not ready after automatic polling ends.
- **FR-010**: System MUST use one shared navigation and visual style across all first-party pages.
- **FR-011**: System MUST list prepared and completed sessions with working links in a read-only ledger.
- **FR-012**: System MUST provide a single-command launch that validates required configuration before starting.
- **FR-013**: System MUST verify the complete browser flow (form submission, rubric review, call, transcript, end, scorecard) in the automated smoke test.
- **FR-014**: System MUST keep keyboard access, visible focus, labelled controls and reduced-motion support on all first-party pages.

### Key Entities *(include if feature involves data)*

- **Session**: prepared interview identified by its session ID; holds candidate name, role, status, generated rubric and timestamps. No new database tables are required by this feature.
- **Transcript turn**: one recorded line of the authoritative transcript with speaker and order, used for live progress and the report evidence check.
- **Scorecard**: generated JSON and Markdown artifacts for a finished session, with overall score, recommendation, summary and per-question evidence.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: An operator can move from a blank preparation form to a rendered scorecard in one continuous browser session with no manual URL entry.
- **SC-002**: 100% of first-party pages share the same navigation and design tokens; no placeholder links remain.
- **SC-003**: The automated browser smoke passes the full form-to-scorecard path on every run.
- **SC-004**: Every existing automated test continues to pass; new route and UI contract tests cover the added endpoints and states.
- **SC-005**: A failed or dropped call offers a working recovery action without creating duplicate sessions or reports.
- **SC-006**: All first-party pages pass WCAG 2.2 AA checks for labels, focus visibility, contrast, target size and reduced motion.

## Assumptions

- Deployment remains single-node, one interview at a time; this feature does not add authentication, multi-tenancy, TURN or horizontal scaling.
- The existing local voice path and the LangGraph interview state machine are unchanged.
- The sessions ledger remains read-only for this iteration.
- Browser calls happen on `localhost` or an HTTPS origin so WebRTC microphone access is permitted.
