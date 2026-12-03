import asyncio
import base64
import os
import sqlite3
import time
from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import InterruptionFrame, LLMMessagesAppendFrame
from pipecat.pipeline.parallel_pipeline import ParallelPipeline
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_turn_strategies import (
    UserTurnStrategies,
    default_user_turn_stop_strategies,
)

from src.config import settings
from src.db import hybrid_search, record_turn_sync
from src.graph.build import run_graph
from src.langfuse_utils import get_credentials, trace_context
from src.observability import observability
from src.schemas import InterviewPlan
from src.transcriber import VADTurnTranscriber

_TRACING_SET_UP = False


def _build_otlp_exporter():
    """Build the Langfuse OTLP/HTTP span exporter (full trace path, not just base URL)."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    public, secret = get_credentials()
    endpoint = settings.otel_exporter_otlp_endpoint or (
        f"{settings.langfuse_host.rstrip('/')}/api/public/otel/v1/traces"
    )
    token = base64.b64encode(f"{public}:{secret}".encode()).decode()
    return OTLPSpanExporter(
        endpoint=endpoint,
        headers={
            "Authorization": f"Basic {token}",
            "x-langfuse-ingestion-version": "4",
        },
        timeout=30,
    )


class _SignalObserver(FrameProcessor):
    """Counts real barge-in events without touching audio handling."""

    def __init__(self, session_id: str, db_conn):
        super().__init__()
        self.session_id = session_id
        self.db_conn = db_conn

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            await observability.emit(
                self.db_conn,
                self.session_id,
                "barge_in",
                counter="barge_in.total",
            )
        await self.push_frame(frame, direction)


def _build_system_instruction(plan: InterviewPlan) -> str:
    q1 = plan.questions[0]
    profile = plan.profile
    name = (profile.name if profile and profile.name else plan.candidate_name) or "the candidate"
    role = plan.role_title
    persona = profile.persona if profile and profile.persona else "a warm, senior staff engineer"
    company = f" at {profile.company}" if profile and profile.company else ""
    seniority = f" ({profile.seniority} level)" if profile and profile.seniority else ""
    background_parts = [plan.context_summary]
    if profile and profile.resume_text:
        background_parts.append(profile.resume_text[:400].replace("\n", " "))
    if profile and profile.jd_text:
        background_parts.append("Role requirements: " + profile.jd_text[:250].replace("\n", " "))
    background = " | ".join(part for part in background_parts if part)
    topics = ", ".join(q.topic for q in plan.questions)
    avoid = ", ".join(profile.avoid_topics) if profile and profile.avoid_topics else "none"
    opening = plan.opening_line or (
        f"Hi {name}, thanks for joining. I'm looking forward to discussing your work "
        f"around {topics}. Let's start with the first topic."
    )
    question_lines = "\n".join(
        f"  {i + 1}. {q.topic} ({q.question_id}): {q.core_question}"
        for i, q in enumerate(plan.questions)
    )
    return f"""You are {persona} conducting a live spoken technical interview with {name} for the {role} position{seniority}{company}.

CANDIDATE CONTEXT: {background}
FOCUS TOPICS (in order): {topics}
DO NOT ASK ABOUT: {avoid}

STYLE: Warm, concise, and human. Speak only English, always. Two to four sentences per turn; leave a brief natural pause before moving on. Never read brackets, markdown, or JSON aloud. Acknowledge answers naturally before moving on.

TOPIC DISCIPLINE: Stay strictly on the active question. Never jump to an unrelated topic. Only change topics when `advance_question` returns the next question. If you lose your place, call `get_interview_state`.

OPENING (already delivered when the call connects; do not repeat it): {opening}

TOOL RULES:
1. After the candidate finishes answering, call `get_followup` with their answer. Ask the follow-up it returns; never invent a generic probe.
2. If `get_followup` returns status NO_ANSWER, say you didn't quite catch that and repeat the current question once, warmly.
3. If it returns status ASK_FOLLOWUP, ask that one follow-up and then WAIT for the candidate to answer it.
4. If it returns status REDIRECT, say its instruction once, neutrally. Do not scold, do not apologize, and do NOT call `advance_question` for a nonsense or off-topic answer.
5. If it returns status ADVANCE_READY, briefly acknowledge the answer, pause, then call `advance_question`.
6. Maximum one follow-up per question. After asking it, never advance or ask another question until the candidate has answered. `advance_question` will refuse while a follow-up is pending.
7. Call `search_codebase` when you need to verify a specific implementation detail from the candidate's repository.

ALL QUESTIONS (ask only the active one):
{question_lines}

ACTIVE QUESTION 1 OF {len(plan.questions)}:
- ID: {q1.question_id}
- Topic: {q1.topic}
- Question: {q1.core_question}
- Expected Concepts: {', '.join(q1.expected_concepts)}
"""


async def run_interview_bot(
    webrtc_connection,
    session_id: str,
    plan: InterviewPlan,
    db_conn: sqlite3.Connection,
) -> None:
    """Run the Pipecat full-duplex interview pipeline for a WebRTC peer connection."""
    if not settings.google_api_key:
        raise ValueError("GOOGLE_API_KEY is not configured in the environment or .env")

    # Mirror of graph state; the graph checkpoint is the source of truth.
    fsm_state = {"current_q_idx": 0, "awaiting_followup": False}

    def _graph_payload(**extra) -> dict:
        return {
            "plan": plan.model_dump(),
            "question_idx": fsm_state["current_q_idx"],
            "awaiting_followup": fsm_state["awaiting_followup"],
            **extra,
        }

    async def search_codebase(params: FunctionCallParams):
        query = params.arguments["query"]
        started = time.perf_counter()
        matches = await hybrid_search(db_conn, session_id, query, top_k=3)
        duration_ms = (time.perf_counter() - started) * 1000
        await observability.emit(
            db_conn,
            session_id,
            "tool_call.search_codebase",
            {"query": query, "hits": len(matches)},
            duration_ms=duration_ms,
            counter="tool_call.total",
            timing="tool_call.search_codebase",
        )
        await params.result_callback({"matches": matches})

    async def get_followup(params: FunctionCallParams):
        """Evaluate the answer in LangGraph and return one grounded follow-up or redirect."""
        idx = fsm_state["current_q_idx"]
        answer = (params.arguments.get("candidate_answer") or "").strip()
        if not answer:
            rows = await asyncio.to_thread(
                lambda: db_conn.execute(
                    """
                    SELECT content FROM turns
                    WHERE session_id = ? AND speaker = 'candidate' AND question_idx = ?
                    ORDER BY turn_id DESC LIMIT 1
                    """,
                    (session_id, idx),
                ).fetchall()
            )
            answer = rows[0][0] if rows else ""

        if not answer:
            # No candidate audio/text was captured — ask them to repeat, never score silence.
            await params.result_callback(
                {
                    "status": "NO_ANSWER",
                    "instruction": (
                        "Say you didn't quite catch that, then repeat the current question "
                        "once in a friendly tone."
                    ),
                    "current_question": plan.questions[idx].core_question,
                }
            )
            return

        query = params.arguments.get("query") or answer or plan.questions[idx].core_question
        started = time.perf_counter()
        chunks = await hybrid_search(db_conn, session_id, query, top_k=3)
        result = await run_graph(
            session_id,
            "evaluate",
            **_graph_payload(answer=answer, chunks=chunks),
        )
        fsm_state["awaiting_followup"] = bool(result.get("awaiting_followup", False))
        decision = result.get("decision", "")
        if decision == "followup":
            observability.incr("followup.total")
        response = result.get("response") or {}
        evaluation = result.get("evaluation") or {}
        await observability.emit(
            db_conn,
            session_id,
            "graph_evaluation",
            {
                "decision": decision,
                "score": evaluation.get("score"),
                "off_topic": bool(evaluation.get("off_topic")),
            },
            duration_ms=(time.perf_counter() - started) * 1000,
            counter="graph_evaluation.total",
            timing="graph_evaluation",
        )
        await params.result_callback(
            {
                "status": response.get("status", "ASK_FOLLOWUP"),
                "instruction": response.get("instruction", ""),
                "followup": response.get("followup", ""),
                "score": evaluation.get("score"),
                "concepts_missing": evaluation.get("concepts_missing", []),
            }
        )

    async def get_interview_state(params: FunctionCallParams):
        idx = fsm_state["current_q_idx"]
        await params.result_callback(
            {
                "question_number": f"{idx + 1} of {len(plan.questions)}",
                "current_topic": plan.questions[idx].topic,
                "current_question": plan.questions[idx].core_question,
                "next_topic": (
                    plan.questions[idx + 1].topic if idx + 1 < len(plan.questions) else "none"
                ),
            }
        )

    async def advance_question(params: FunctionCallParams):
        if fsm_state["awaiting_followup"]:
            await params.result_callback({
                "status": "WAIT_FOR_ANSWER",
                "instruction": "Wait for the candidate to finish answering the follow-up before advancing.",
            })
            return

        completed_id = params.arguments.get("completed_question_id", "")
        outcome = params.arguments.get("outcome", "completed")
        summary_note = params.arguments.get("summary_note", "")
        idx = fsm_state["current_q_idx"]

        result = await run_graph(session_id, "advance", **_graph_payload())
        fsm_state["current_q_idx"] = int(result.get("question_idx", idx + 1))
        response = result.get("response") or {}

        await asyncio.to_thread(
            record_turn_sync,
            db_conn,
            session_id,
            idx,
            "fsm_event",
            f"{completed_id} -> {outcome}: {summary_note}",
        )
        await observability.emit(
            db_conn,
            session_id,
            "question_advanced",
            {"question_id": completed_id, "outcome": outcome, "question_idx": idx},
            counter="question_advanced.total",
        )
        logger.info(f"[{session_id}] Graph advanced to question index {fsm_state['current_q_idx']}")
        await params.result_callback(response)

    tools = ToolsSchema(
        standard_tools=[
            FunctionSchema(
                name="search_codebase",
                description="Hybrid BM25 + vector search over the candidate's repository, resume, or job description.",
                properties={
                    "query": {
                        "type": "string",
                        "description": "Technical term, module, or concept to look up",
                    }
                },
                required=["query"],
            ),
            FunctionSchema(
                name="get_followup",
                description="Evaluate the candidate's answer against the rubric and return one grounded follow-up, a neutral redirect for nonsense answers, or an advance-ready instruction. Call this before every follow-up.",
                properties={
                    "candidate_answer": {
                        "type": "string",
                        "description": "The candidate's last answer; leave empty to use the recorded transcript turn",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional search term used to ground the follow-up in source material",
                    },
                },
                required=[],
            ),
            FunctionSchema(
                name="get_interview_state",
                description="Return the current question number, topic, and next topic. Use when unsure of your place.",
                properties={},
                required=[],
            ),
            FunctionSchema(
                name="advance_question",
                description="Record completion of the current question (after answer or max-1 follow-up) and fetch the next question.",
                properties={
                    "completed_question_id": {"type": "string"},
                    "outcome": {
                        "type": "string",
                        "enum": ["strong_pass", "partial_pass", "gap_confirmed"],
                    },
                    "summary_note": {
                        "type": "string",
                        "description": "1-sentence note on what the candidate covered or missed",
                    },
                },
                required=["completed_question_id", "outcome", "summary_note"],
            ),
        ]
    )

    llm = GeminiLiveLLMService(
        api_key=settings.google_api_key,
        user_audio_preroll_secs=0.5,
        tools=tools,
        settings=GeminiLiveLLMService.Settings(
            model=settings.actor_model,
            voice=(plan.profile.voice if plan.profile and plan.profile.voice else "Charon"),
            language="en-US",
            system_instruction=_build_system_instruction(plan),
        ),
    )
    llm.register_function("search_codebase", search_codebase, cancel_on_interruption=False)
    llm.register_function("get_followup", get_followup, cancel_on_interruption=False)
    llm.register_function("get_interview_state", get_interview_state, cancel_on_interruption=False)
    llm.register_function("advance_question", advance_question, cancel_on_interruption=False)

    global _TRACING_SET_UP
    if settings.enable_tracing and not _TRACING_SET_UP:
        try:
            from pipecat.utils.tracing.setup import setup_tracing

            exporter = _build_otlp_exporter()
            setup_tracing(
                service_name="voxeval",
                exporter=exporter,
                console_export=bool(os.getenv("OTEL_CONSOLE_EXPORT")),
            )
            _TRACING_SET_UP = True
            logger.info(f"Pipecat OTEL tracing enabled -> {exporter._endpoint}")
        except Exception as exc:  # pragma: no cover - depends on external package
            logger.warning(f"Pipecat tracing setup skipped: {exc}")

    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
        ),
    )

    # Run Silero VAD upstream of ParallelPipeline so both Live and Shadow ASR receive VAD turn events
    # VAD marks end-of-speech quickly; Smart Turn then decides whether the candidate
    # actually finished their thought, so answers aren't clipped mid-sentence.
    vad_processor = VADProcessor(
        vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.2))
    )

    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                stop=default_user_turn_stop_strategies()
            )
        ),
    )
    shadow_transcriber = VADTurnTranscriber(
        session_id=session_id,
        db_conn=db_conn,
        state_ref=fsm_state,
    )

    pipeline = Pipeline([
        transport.input(),
        vad_processor,
        _SignalObserver(session_id, db_conn),
        ParallelPipeline(
            [user_aggregator, llm],
            [shadow_transcriber],
        ),
        transport.output(),
        assistant_aggregator,
    ])

    task = PipelineTask(
        pipeline,
        conversation_id=session_id,
        enable_tracing=settings.enable_tracing,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        synced = await run_graph(session_id, "select", plan=plan.model_dump())
        fsm_state["current_q_idx"] = int(synced.get("question_idx", 0))
        opening = plan.opening_line or f"Hi {plan.candidate_name}, thanks for joining."
        first_question = plan.questions[0].core_question if plan.questions else ""
        # Give the actor the exact spoken turn so it never reads meta-instructions aloud.
        spoken_opening = f"{opening} {first_question}".strip()
        await task.queue_frames([
            LLMMessagesAppendFrame(
                messages=[{"role": "user", "content": spoken_opening}],
                run_llm=True,
            )
        ])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        await task.cancel()

    runner = PipelineRunner()
    try:
        with trace_context(session_id, tags=["voice"]):
            await runner.run(task)
    finally:
        await shadow_transcriber.flush()
