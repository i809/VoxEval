"""The orchestrator: the only component that decides what the interviewer says.

A final candidate transcript (released by Smart Turn at end of turn) goes into the
LangGraph control plane, which returns the next move: ask the generated
follow-up, redirect, or advance. This processor turns that move into spoken text
verbatim; no model is allowed to rephrase the question or choose the order.
"""

import asyncio
import re
import sqlite3
import time

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from src.db import hybrid_search, record_turn_sync
from src.graph.build import run_graph
from src.observability import observability
from src import recorder
from src.schemas import InterviewPlan

_ACKS: dict[str, list[str]] = {
    "strong_pass": [
        "Great, that covers it.",
        "Excellent — thanks, that's clear.",
        "Perfect, I appreciate the detail.",
    ],
    "partial_pass": [
        "Got it, thanks.",
        "Thanks, that's helpful context.",
        "Okay, I see — thanks.",
    ],
    "gap_confirmed": [
        "Thanks, that's helpful.",
        "Got it, thanks for sharing that.",
        "Okay, thanks — I have a sense of it now.",
    ],
}

# Candidate-to-interviewer requests are conversation management, not answers:
# answer them directly instead of evaluating them against the rubric.
_IDENTITY_RE = re.compile(r"your name|who are you", re.I)
_REPEAT_RE = re.compile(
    r"repeat (that|it|the question)|say (that|it) again|did ?n[o']t hear|did not hear"
    r"|can you repeat|could you repeat|please repeat",
    re.I,
)
# Requests that deserve a conversational reply, not a rubric score.
_DEFINE_RE = re.compile(
    r"\bwhat(?:'s| is| are| does)\b.*\b(mean|ssrf|hmac|wal|raft|fsync|skipped locked|idempoten)"
    r"|\bwhat (exactly )?(do you|did you) mean\b|\bmean by that\b|\bwhat does that mean\b"
    r"|\belaborate\b|\bexplain (that|it|more)\b|\bclarify\b|\bcan you (explain|clarify)\b"
    r"|\bi'?m not sure (what|how)\b",
    re.I,
)
_DONT_KNOW_RE = re.compile(
    r"\b(i (really )?(don'?t|do not) know|no idea|not sure|i have no clue|skip (this|that))\b",
    re.I,
)

# Bridges rotate per question so the same line never repeats back-to-back.
_BRIDGES = {
    "skip": [
        "No worries, let's move on.",
        "Okay, let's switch gears.",
        "Alright, onto the next one.",
    ],
    "redirect": [
        "Let's stay with this one for a moment.",
        "Hmm, let me re-ask that.",
        "Let me put that a different way.",
    ],
}

# Quiet window before a candidate turn is evaluated. Candidates pause
# mid-answer; evaluating each fragment separately makes the bot fire several
# replies back-to-back. New speech within the window keeps accumulating.
# A turn whose joined text ends a sentence waits only the shorter clean
# window; mid-thought fragments get the full window.
_COALESCE_SECS = 1.5
_COALESCE_CLEAN_SECS = 0.8


class InterviewOrchestrator(FrameProcessor):
    """Frame processor that owns the interview FSM bridge and every spoken turn."""

    def __init__(
        self,
        *,
        session_id: str,
        plan: InterviewPlan,
        db_conn: sqlite3.Connection,
        keyterms_sink=None,
    ):
        super().__init__()
        self._session_id = session_id
        self._plan = plan
        self._db = db_conn
        self._keyterms_sink = keyterms_sink

        self._q_idx = 0
        self._awaiting_followup = False
        self._question_text = ""
        self._last_spoken = ""
        # Finals accumulate across VAD segments within one turn (candidates
        # pause mid-answer); a turn is evaluated once, with the joined text.
        # A turn released before its final arrives is deferred, never dropped.
        self._pending_parts: list[str] = []
        self._has_final = False
        self._deferred_answer = False
        self._speaking = False
        self._flush_task: asyncio.Task | None = None
        self._eval_lock = asyncio.Lock()
        self._repeat_count = 0
        self._dont_know_count = 0
        self._last_barge_in = 0.0
        self._bot_speaking = False
        self._barge_in_recorded = False
        self._completed = False

    # ------------------------------------------------------------------ frames

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._speaking = True
            self._cancel_flush()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._speaking = False
            if self._has_final and self._pending_parts:
                self._schedule_flush()
        elif isinstance(frame, TranscriptionFrame):
            answer = (frame.text or "").strip()
            if answer:
                self._pending_parts.append(answer)
                self._has_final = True
                self._deferred_answer = False
                self._schedule_flush()
        elif isinstance(frame, UserStoppedSpeakingFrame):
            if self._has_final and self._pending_parts:
                self._schedule_flush()
            else:
                # The turn ended before its transcript: wait for the final
                # instead of evaluating whatever was said last time.
                self._deferred_answer = True
        elif isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
            self._barge_in_recorded = False
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
        elif isinstance(frame, InterruptionFrame):
            # Decide synchronously: this very interruption may stop the bot
            # before the task gets to run, so the speaking window and the
            # one-per-utterance dedupe must be checked at frame time.
            if self._bot_speaking and not self._barge_in_recorded:
                self._barge_in_recorded = True
                self.create_task(self._handle_barge_in(), "orchestrator-barge-in")

        await self.push_frame(frame, direction)

    def _take_pending(self) -> str:
        text = " ".join(self._pending_parts)
        self._pending_parts.clear()
        self._has_final = False
        return text

    def _schedule_flush(self) -> None:
        self._cancel_flush()
        self._flush_task = self.create_task(self._flush_later(), "orchestrator-coalesce")

    def _cancel_flush(self) -> None:
        task, self._flush_task = self._flush_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _flush_later(self) -> None:
        text = " ".join(self._pending_parts).rstrip()
        wait = (
            min(_COALESCE_SECS, _COALESCE_CLEAN_SECS)
            if text.endswith((".", "!", "?"))
            else _COALESCE_SECS
        )
        try:
            await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return
        self._flush_task = None
        if self._speaking or not self._has_final or not self._pending_parts:
            return
        await self._handle_answer(self._take_pending())

    # --------------------------------------------------------------- interview

    async def start_interview(self) -> None:
        synced = await run_graph(self._session_id, "select", plan=self._plan.model_dump())
        self._q_idx = int(synced.get("question_idx", 0))
        response = synced.get("response") or {}
        self._question_text = response.get("core_question") or _current_question(
            self._plan, self._q_idx
        )
        self._set_keyterms(
            _extract_keyterms(
                self._question_text,
                response.get("topic") or "",
                response.get("expected_concepts") or [],
            )
        )
        opening = response.get("opening_line") or (
            f"Hi {self._plan.candidate_name}, thanks for joining."
        )
        await self._say_parts(opening, self._question_text)

    async def _handle_answer(self, answer: str) -> None:
        async with self._eval_lock:
            if self._completed:
                # Late turn after the closing line: never re-evaluate or
                # speak a second closing line.
                self._pending_parts.clear()
                self._has_final = False
                return
            recorder.record_candidate_turn(self._db, self._session_id, self._q_idx, answer)
            meta = _meta_response(
                answer, self._question_text, _current_probe(self._plan, self._q_idx)
            )
            if meta is not None:
                await observability.emit(
                    self._db,
                    self._session_id,
                    "candidate_meta_question",
                    {"question_idx": self._q_idx, "intent": "repeat_or_identity"},
                    counter="candidate_meta_question.total",
                )
                await self._say(meta)
                return
            meta_intent = (
                "dont_know"
                if _DONT_KNOW_RE.search(answer)
                else "clarify"
                if _DEFINE_RE.search(answer)
                else None
            )
            if meta_intent is not None:
                await observability.emit(
                    self._db,
                    self._session_id,
                    "candidate_meta_question",
                    {"question_idx": self._q_idx, "intent": meta_intent},
                    counter="candidate_meta_question.total",
                )
                reply = ""
                try:
                    meta_result = await run_graph(
                        self._session_id,
                        "meta",
                        **self._graph_payload(answer=answer, meta_intent=meta_intent),
                    )
                    reply = (meta_result.get("response") or {}).get("text") or ""
                except Exception as exc:  # pragma: no cover - depends on external services
                    logger.warning(f"Meta answer failed: {exc}")
                if meta_intent == "dont_know":
                    self._dont_know_count += 1
                if reply:
                    await self._say(reply)
                if meta_intent == "dont_know" and self._dont_know_count >= 2:
                    self._dont_know_count = 0
                    await self._advance(
                        _bridge("skip", self._q_idx), {"score": 0, "off_topic": True}
                    )
                return
            self._dont_know_count = 0
            started = time.perf_counter()
            try:
                chunks = await hybrid_search(self._db, self._session_id, answer, top_k=3)
                result = await run_graph(
                    self._session_id,
                    "evaluate",
                    **self._graph_payload(answer=answer, chunks=chunks),
                )
            except Exception as exc:  # pragma: no cover - depends on external services
                logger.error(f"Graph evaluation failed: {exc}")
                await self._say("Sorry, I lost my notes for a second. Could you say that again?")
                return

            response = result.get("response") or {}
            evaluation = result.get("evaluation") or {}
            self._awaiting_followup = bool(result.get("awaiting_followup", False))
            await observability.emit(
                self._db,
                self._session_id,
                "graph_evaluation",
                {
                    "decision": result.get("decision", ""),
                    "score": evaluation.get("score"),
                    "off_topic": bool(evaluation.get("off_topic")),
                },
                duration_ms=(time.perf_counter() - started) * 1000,
                counter="graph_evaluation.total",
                timing="graph_evaluation",
            )

            status = response.get("status", "")
            if status == "ASK_FOLLOWUP" and response.get("followup"):
                observability.incr("followup.total")
                await self._say(response["followup"])
            elif status == "ASK_REPEAT":
                self._repeat_count += 1
                if self._repeat_count >= 2:
                    self._repeat_count = 0
                    await self._advance(
                        _bridge("skip", self._q_idx), {"score": 0, "off_topic": True}
                    )
                else:
                    await self._say(
                        "Sorry, I didn't catch that. Could you say it once more?"
                    )
            elif status == "REDIRECT":
                await self._say_parts(
                    _bridge("redirect", self._q_idx), self._question_text
                )
            elif status == "SKIP_QUESTION":
                await self._advance(_bridge("skip", self._q_idx), evaluation)
            elif status == "ADVANCE_READY":
                await self._advance(_ack(evaluation, variant=self._q_idx), evaluation)
            else:
                logger.warning(f"Unexpected graph response status: {status!r}")

    async def _advance(self, ack: str, evaluation: dict) -> None:
        if self._completed:
            return
        idx = self._q_idx
        question_id = _current_question_id(self._plan, idx)
        outcome = _outcome(evaluation)
        note = f"score {evaluation.get('score', 0)}/5"

        result = await run_graph(self._session_id, "advance", **self._graph_payload())
        self._q_idx = int(result.get("question_idx", idx + 1))
        self._awaiting_followup = False
        self._repeat_count = 0
        self._dont_know_count = 0
        response = result.get("response") or {}

        await observability.emit(
            self._db,
            self._session_id,
            "question_advanced",
            {"question_id": question_id, "outcome": outcome, "question_idx": idx},
            counter="question_advanced.total",
        )
        await asyncio.to_thread(
            record_turn_sync,
            self._db,
            self._session_id,
            idx,
            "fsm_event",
            f"{question_id} -> {outcome}: {note}",
        )

        status = response.get("status")
        if status == "NEXT_QUESTION_READY":
            self._question_text = response.get("core_question") or _current_question(
                self._plan, self._q_idx
            )
            self._set_keyterms(
                _extract_keyterms(
                    self._question_text,
                    response.get("topic") or "",
                    response.get("expected_concepts") or [],
                )
            )
            await self._say_parts(ack, self._question_text)
        elif status == "INTERVIEW_COMPLETE":
            if self._completed:
                return
            self._completed = True
            self._question_text = ""
            self._set_keyterms([])
            await self._say_parts(
                ack,
                "That was my last question. Thank you for walking me through your work; "
                "I'll write up the feedback now.",
            )
        else:
            logger.warning(f"Unexpected advance response status: {status!r}")

    async def _handle_barge_in(self) -> None:
        # Called only for an interruption inside a bot utterance (see
        # process_frame). The debounce is a secondary guard for bursts.
        now = time.monotonic()
        if now - self._last_barge_in < 1.2:
            return
        self._last_barge_in = now
        recorder.record_interruption(
            self._db, self._session_id, self._q_idx, self._last_spoken
        )
        await observability.emit(
            self._db,
            self._session_id,
            "barge_in",
            {"question_idx": self._q_idx},
            counter="barge_in.total",
        )

    # -------------------------------------------------------------------- speech

    async def _say(self, text: str) -> None:
        await self._say_parts(text)

    async def _say_parts(self, *parts: str) -> None:
        """Speak each part as its own TTS utterance (natural pause between ack and question).

        The combined text is recorded as one bot turn so the transcript stays
        authoritative and readable.
        """
        cleaned = [" ".join((p or "").split()) for p in parts]
        cleaned = [p for p in cleaned if p]
        if not cleaned:
            return
        self._last_spoken = " ".join(cleaned)
        recorder.record_bot_turn(
            self._db, self._session_id, self._q_idx, self._last_spoken
        )
        for part in cleaned:
            await self.push_frame(TTSSpeakFrame(text=part, append_to_context=False))

    def _set_keyterms(self, concepts) -> None:
        if self._keyterms_sink is not None:
            self._keyterms_sink.set_keyterms(list(concepts or []))

    def _graph_payload(self, **extra) -> dict:
        return {
            "plan": self._plan.model_dump(),
            "question_idx": self._q_idx,
            "awaiting_followup": self._awaiting_followup,
            **extra,
        }


# STT keyterms bias the decoder. Full rubric sentences bias it toward
# function words and corrupt technical terms, so only term-shaped tokens
# (acronyms, product names, lowercase tech compounds) are sent.
_KEYTERM_MAX = 20
_KEYTERM_TOKEN_RE = re.compile(
    r"""
    \b(
        [A-Z]{2,}[A-Z0-9]*                    # VAD, RRF, BM25, SQL
      | [A-Za-z]+[a-z][A-Z][A-Za-z0-9]*       # ParadeDB, LangGraph, ComfyUI
      | [A-Z]{2,}[a-z][A-Za-z0-9]*            # SQLite, PostgreSQL
      | [A-Za-z]+\d+[A-Za-z0-9]*              # Qwen3, A10G
      | [a-z]+(?:db|sql|vector|graph|js|py)   # pgvector, paradedb, langgraph
    )\b
    """,
    re.X,
)
_KEYTERM_STOPWORDS = {
    "a", "an", "and", "answer", "are", "be", "build", "can", "compare", "could",
    "design", "describe", "did", "do", "does", "explain", "for", "hey", "hi", "how",
    "i", "in", "is", "it", "no", "of", "oh", "ok", "on", "question", "should", "so",
    "tell", "that", "the", "these", "this", "those", "to", "use", "used", "using",
    "walk", "we", "what", "when", "which", "who", "why", "with", "would", "yes", "you",
}


def _extract_keyterms(question: str, topic: str, concepts) -> list[str]:
    """Concise decoder-biasing terms from question, topic and concepts."""
    seen: set[str] = set()
    terms: list[str] = []

    def add(term: str) -> bool:
        term = term.strip(" -_.")
        key = term.lower()
        if len(term) < 2 or key in seen or key in _KEYTERM_STOPWORDS:
            return False
        seen.add(key)
        terms.append(term)
        return len(terms) >= _KEYTERM_MAX

    for source in (question, topic):
        for match in _KEYTERM_TOKEN_RE.findall(source or ""):
            if add(match):
                return terms
    for concept in concepts or []:
        concept = " ".join(str(concept).split()).strip(" .:!?\"'")
        for match in _KEYTERM_TOKEN_RE.findall(concept):
            if add(match):
                return terms
        # Short technical phrases are useful keyterms; rubric sentences are not.
        phrase = " ".join(re.sub(r"\([^)]*\)", " ", concept).split()).strip(" .:!?\"'")
        words = phrase.split()
        if (
            1 <= len(words) <= 4
            and len(phrase) <= 40
            and words[0].lower() not in _KEYTERM_STOPWORDS
        ):
            if add(phrase):
                return terms
    return terms


def _current_question(plan: InterviewPlan, idx: int) -> str:
    if not plan.questions:
        return ""
    return plan.questions[min(idx, len(plan.questions) - 1)].core_question


def _current_probe(plan: InterviewPlan, idx: int) -> str:
    if not plan.questions:
        return ""
    return plan.questions[min(idx, len(plan.questions) - 1)].followup_probe or ""


def _meta_response(answer: str, question_text: str, probe_text: str) -> str | None:
    """Spoken reply for candidate-to-interviewer requests, or None for answers."""
    if _IDENTITY_RE.search(answer):
        return f"I'm VoxEval, your AI interviewer. {question_text}".strip()
    if _REPEAT_RE.search(answer):
        return f"Of course — {question_text}".strip() if question_text else "Of course."
    return None


def _bridge(kind: str, variant: int) -> str:
    options = _BRIDGES[kind]
    return options[variant % len(options)]


def _current_topic(plan: InterviewPlan, idx: int) -> str:
    if not plan.questions:
        return "the topic"
    return plan.questions[min(idx, len(plan.questions) - 1)].topic


def _current_question_id(plan: InterviewPlan, idx: int) -> str:
    if not plan.questions:
        return "unknown"
    return plan.questions[min(idx, len(plan.questions) - 1)].question_id


def _ack(evaluation: dict, variant: int = 0) -> str:
    options = _ACKS[_outcome(evaluation)]
    return options[variant % len(options)]


def _outcome(evaluation: dict) -> str:
    if evaluation.get("off_topic"):
        return "gap_confirmed"
    score = evaluation.get("score", 0) or 0
    if score >= 4:
        return "strong_pass"
    if score >= 2:
        return "partial_pass"
    return "gap_confirmed"
