"""The cascade interview call: local streaming voices around the LangGraph FSM."""

import asyncio
import base64
import os
import sqlite3

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_turn_processor import UserTurnProcessor

from src.config import settings
from src.langfuse_utils import get_credentials, trace_context
from src.orchestrator import InterviewOrchestrator
from src.schemas import InterviewPlan
from src.voice.assets import resolve_stt_model
from src.voice.groq_tts import GroqOrpheusTTSService
from src.voice.stt import MoonshineStreamingSTTService
from src.voice.stt_tinyasr import TinyASRStreamingSTTService
from src.voice.tts import MoonshineTTSService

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


def _setup_tracing() -> None:
    global _TRACING_SET_UP
    if not settings.enable_tracing or _TRACING_SET_UP:
        return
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


def build_pipeline(transport, session_id: str, plan: InterviewPlan, db_conn) -> tuple[Pipeline, InterviewOrchestrator]:
    """Wire STT -> turn detection -> orchestrator -> TTS. Pure construction, no I/O."""
    if settings.stt_provider == "tinyasr":
        stt = TinyASRStreamingSTTService(
            model_id=settings.tinyasr_model,
            language=settings.tinyasr_language,
            threads=settings.tinyasr_threads,
        )
    else:
        model_path, model_arch = resolve_stt_model()
        stt = MoonshineStreamingSTTService(
            model_path=model_path,
            model_arch=model_arch,
            update_interval=settings.stt_update_interval,
            keyterm_boost=settings.stt_keyterm_boost,
        )
    orchestrator = InterviewOrchestrator(
        session_id=session_id,
        plan=plan,
        db_conn=db_conn,
        keyterms_sink=stt,
    )
    tts = (
        GroqOrpheusTTSService()
        if settings.tts_provider == "groq"
        else MoonshineTTSService()
    )
    pipeline = Pipeline(
        [
            transport.input(),
            VADProcessor(vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.6))),
            stt,
            UserTurnProcessor(),
            orchestrator,
            tts,
            transport.output(),
        ]
    )
    return pipeline, orchestrator


async def run_interview_bot(
    webrtc_connection,
    session_id: str,
    plan: InterviewPlan,
    db_conn: sqlite3.Connection,
) -> None:
    """Run one interview over a WebRTC peer connection."""
    if not settings.google_api_key:
        raise ValueError("GOOGLE_API_KEY is not configured in the environment or .env")

    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
        ),
    )
    _setup_tracing()
    pipeline, orchestrator = build_pipeline(transport, session_id, plan, db_conn)

    task = PipelineTask(
        pipeline,
        conversation_id=session_id,
        enable_tracing=settings.enable_tracing,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        await orchestrator.start_interview()

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        await task.cancel()

    runner = PipelineRunner()
    with trace_context(session_id, tags=["voice"]):
        await runner.run(task)
