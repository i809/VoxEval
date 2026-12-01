import asyncio
import os
import sqlite3
import time
from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import LLMMessagesAppendFrame
from pipecat.pipeline.parallel_pipeline import ParallelPipeline
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from src.config import settings
from src.db import hybrid_search, record_turn_sync
from src.graph.build import run_graph
from src.observability import observability
from src.schemas import InterviewPlan
from src.transcriber import VADTurnTranscriber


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

STYLE: Warm, concise, and human. One to three sentences per turn. Never read brackets, markdown, or JSON aloud. Acknowledge answers naturally before moving on.

TOPIC DISCIPLINE: Stay strictly on the active question. Never jump to an unrelated topic. Only change topics when `advance_question` returns the next question. If you lose your place, call `get_interview_state`.

OPENING — use this once, verbatim, as your greeting: {opening}

TOOL RULES:
1. Before asking any follow-up, call `get_followup` with the candidate's answer. Ask the follow-up it returns; do not invent generic probes.
2. If `get_followup` returns status REDIRECT, say its instruction once, neutrally. Do not scold, do not apologize, and do NOT call `advance_question` for a nonsense or off-topic answer.
3. Maximum one follow-up per question. After it, call `advance_question`.
4. Call `search_codebase` when you need to verify a specific implementation detail from the candidate's repository.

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

    fsm_state = {"current_q_idx": 0}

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

        query = params.arguments.get("query") or plan.questions[idx].core_question
        chunks = await hybrid_search(db_conn, session_id, query, top_k=3)
        result = await run_graph(
            session_id,
            "evaluate",
            question_idx=idx,
            answer=answer,
            chunks=chunks,
        )
        decision = result.get("decision", "")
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
            counter="graph_evaluation.total",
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
        completed_id = params.arguments.get("completed_question_id", "")
        outcome = params.arguments.get("outcome", "completed")
        summary_note = params.arguments.get("summary_note", "")

        idx = fsm_state["current_q_idx"]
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

        next_idx = idx + 1
        fsm_state["current_q_idx"] = next_idx

        if next_idx >= len(plan.questions):
            logger.info(f"[{session_id}] All questions completed. Concluding interview.")
            await params.result_callback({
                "status": "INTERVIEW_COMPLETE",
                "instruction": "Thank the candidate warmly in 2 sentences and let them know their feedback report is being generated.",
            })
            return

        next_q = plan.questions[next_idx]
        logger.info(f"[{session_id}] Advancing to Q{next_idx + 1}: {next_q.question_id}")
        await params.result_callback({
            "status": "NEXT_QUESTION_READY",
            "question_number": f"{next_idx + 1} of {len(plan.questions)}",
            "question_id": next_q.question_id,
            "topic": next_q.topic,
            "core_question": next_q.core_question,
            "expected_concepts": next_q.expected_concepts,
            "followup_probe": next_q.followup_probe,
        })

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
            voice="Charon",
            system_instruction=_build_system_instruction(plan),
        ),
    )
    llm.register_function("search_codebase", search_codebase, cancel_on_interruption=False)
    llm.register_function("get_followup", get_followup, cancel_on_interruption=False)
    llm.register_function("get_interview_state", get_interview_state, cancel_on_interruption=False)
    llm.register_function("advance_question", advance_question, cancel_on_interruption=False)

    if settings.enable_tracing:
        try:
            from pipecat.utils.tracing.setup import setup_tracing

            setup_tracing(service_name="voxeval", console_export=bool(os.getenv("OTEL_CONSOLE_EXPORT")))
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
    vad_processor = VADProcessor(
        vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.6))
    )

    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)
    shadow_transcriber = VADTurnTranscriber(
        session_id=session_id,
        db_conn=db_conn,
        state_ref=fsm_state,
    )

    pipeline = Pipeline([
        transport.input(),
        vad_processor,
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
        opening = plan.opening_line or "Greet the candidate warmly by name and ask Question 1."
        await task.queue_frames([
            LLMMessagesAppendFrame(
                messages=[{"role": "user", "content": f"{opening} Then ask Question 1."}],
                run_llm=True,
            )
        ])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        await task.cancel()

    runner = PipelineRunner()
    try:
        await runner.run(task)
    finally:
        await shadow_transcriber.flush()
