import asyncio
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient
from google.genai.errors import APIError
from moonshine_voice.moonshine_api import ModelArch
from moonshine_voice.transcriber import LineCompleted
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    StartFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.turns.user_turn_processor import UserTurnProcessor
from pipecat.utils.asyncio.task_manager import TaskManager

from src import bot, db, evaluator, main, preflight
from src.config import settings
from src.graph.build import run_graph
from src.langfuse_utils import get_client, tracing_enabled
from src.orchestrator import InterviewOrchestrator, _extract_keyterms
from src.schemas import AnswerEvaluation, CandidateProfile, EvaluationReport, InterviewPlan, InterviewQuestion, QuestionScore
from src.voice.stt import MoonshineStreamingSTTService
from src.voice.stt_tinyasr import TinyASRStreamingSTTService, _words_text
from src.voice.tts import MoonshineTTSService


def _sample_plan(chunk_id: int = 1) -> InterviewPlan:
    return InterviewPlan(
        candidate_name="Arka",
        role_title="AI Systems Engineer",
        context_summary="Built a Raft-backed distributed KV store in Python and Rust.",
        questions=[
            InterviewQuestion(
                question_id="q1_raft_election",
                topic="Raft Leader Election",
                core_question="How does your implementation prevent split votes during leader election?",
                expected_concepts=["randomized election timeout", "term monotonicity"],
                followup_probe="What happens if two candidates increment their term simultaneously?",
                source_chunk_id=chunk_id,
            ),
            InterviewQuestion(
                question_id="q2_wal_fsync",
                topic="Write-Ahead Log Durability",
                core_question="When do you fsync log entries relative to sending AppendEntries responses?",
                expected_concepts=["fsync before ack", "batching"],
                followup_probe="How do you bound tail latency under heavy write load?",
                source_chunk_id=chunk_id,
            ),
            InterviewQuestion(
                question_id="q3_snapshot_compaction",
                topic="Log Compaction",
                core_question="How do you coordinate log compaction with slow followers?",
                expected_concepts=["InstallSnapshot RPC", "lastIncludedIndex"],
                followup_probe="How do you avoid blocking client writes during snapshotting?",
                source_chunk_id=chunk_id,
            ),
        ],
    )


class _FrameCollector(FrameProcessor):
    """Keeps every frame it sees and passes it on."""

    def __init__(self):
        super().__init__()
        self.frames = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


class _FakeStream:
    """One fake Moonshine utterance stream."""

    def __init__(self, final_text: str):
        self.final_text = final_text
        self.audio: list[float] = []
        self.listeners = []
        self.started = False
        self.stopped = False
        self.closed = False

    def add_listener(self, listener):
        self.listeners.append(listener)

    def remove_all_listeners(self):
        self.listeners.clear()

    def start(self):
        self.started = True

    def add_audio(self, samples, sample_rate=16000):
        self.audio.extend(samples)

    def stop(self):
        self.stopped = True
        for listener in list(self.listeners):
            listener(
                LineCompleted(
                    line=SimpleNamespace(line_id=1, text=self.final_text),
                    stream_handle=1,
                )
            )

    def close(self):
        self.closed = True


class _FakeTranscriber:
    """Stands in for the native transcriber so tests never touch the model."""

    instances: list["_FakeTranscriber"] = []
    final_text = "We use randomized election timeouts."

    def __init__(self, model_path, model_arch, update_interval=0.5, options=None):
        self.model_path = model_path
        self.model_arch = model_arch
        self.update_interval = update_interval
        self.options = options or {}
        self.keyterms: list[str] = []
        self.streams: list[_FakeStream] = []
        self.closed = False
        _FakeTranscriber.instances.append(self)

    def create_stream(self, update_interval=0.5):
        stream = _FakeStream(self.final_text)
        self.streams.append(stream)
        return stream

    def set_keyterms(self, keyterms):
        self.keyterms = list(keyterms)

    def close(self):
        self.closed = True


class _FakeTinyWord:
    def __init__(self, text):
        self.text = text
        self.join = False


class _FakeTinyPartial:
    def __init__(self, words):
        self.open = tuple(words)
        self.tail = ()


class _FakeTinyCommit:
    def __init__(self, words):
        self.words = tuple(words)


class _FakeTinyStream:
    """Context-manager stream mirroring the tinyasr binding event shape."""

    def __init__(self):
        self.pushed = bytearray()
        self.entered = False
        self.closed = False
        self.finished = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def push(self, chunk):
        self.pushed.extend(chunk)
        return [_FakeTinyPartial([_FakeTinyWord("We"), _FakeTinyWord("use")])]

    def finish(self):
        self.finished = True
        return [
            _FakeTinyCommit(
                [
                    _FakeTinyWord("We"),
                    _FakeTinyWord("use"),
                    _FakeTinyWord("randomized"),
                    _FakeTinyWord("election"),
                    _FakeTinyWord("timeouts."),
                ]
            )
        ]


class _FakeTinyModel:
    instances: list["_FakeTinyModel"] = []

    def __init__(self):
        self.streams: list[_FakeTinyStream] = []
        self.closed = False
        _FakeTinyModel.instances.append(self)

    def stream(self, language=None):
        self.language = language
        stream = _FakeTinyStream()
        self.streams.append(stream)
        return stream

    def close(self):
        self.closed = True


class _FakeChunk:
    def __init__(self, samples, sample_rate=24000):
        self.samples = samples
        self.sample_rate = sample_rate
        self.text = ""
        self.utterance_id = 1
        self.is_final = False


class _FakeEngine:
    """Minimal stand-in for the native TTS engine."""

    def __init__(self, chunk_samples=240, chunks=200, chunk_delay=0.02):
        self.chunk_samples = chunk_samples
        self.chunks = chunks
        self.chunk_delay = chunk_delay
        self.cancelled = False
        self.closed = False
        self.spoken = []

    def load(self):
        return self

    def stream(self, text):
        self.spoken.append(text)
        for _ in range(self.chunks):
            if self.cancelled:
                return
            time.sleep(self.chunk_delay)
            yield _FakeChunk([0.25] * self.chunk_samples)

    def cancel_stream(self):
        self.cancelled = True

    def close(self):
        self.closed = True


class _SpeakSource(FrameProcessor):
    """Speaks one line as soon as the pipeline starts."""

    def __init__(self, text):
        super().__init__()
        self.text = text

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self.push_frame(TTSSpeakFrame(text=self.text, append_to_context=False))


class TestVoxEval(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.conn = db.get_db(self.db_path)
        db.init_schema(self.conn)
        # Tests must never emit traces to a real Langfuse project.
        self.tracing_patch = patch.object(settings, "enable_tracing", False)
        self.tracing_patch.start()
        # .env may carry a real Groq key; tests default to the Gemini/heuristic
        # paths unless they patch groq_api_key themselves.
        self.groq_patch = patch.object(settings, "groq_api_key", "")
        self.groq_patch.start()

    def tearDown(self):
        self.groq_patch.stop()
        self.tracing_patch.stop()
        self.conn.close()
        self.tmpdir.cleanup()

    def test_hybrid_rag_and_fts5_triggers(self):
        vec = [0.0] * 384
        vec[0] = 1.0
        with patch("src.db.embed_texts_sync", return_value=[vec]):
            blocks = db.store_indexed_chunks_sync(
                self.conn,
                "sess_1",
                [("raft.md", "[raft.md]\nRaft uses randomized election timeouts to prevent split votes.")],
                [vec],
            )
            self.assertEqual(len(blocks), 1)
            hits = db.hybrid_search_sync(self.conn, "sess_1", "split votes election", top_k=1)
            self.assertEqual(len(hits), 1)
            self.assertIn("Raft", hits[0]["content"])

            # Verify DELETE trigger cleans up FTS5
            self.conn.execute("DELETE FROM chunks WHERE session_id = ?", ("sess_1",))
            self.conn.commit()
            fts_left = self.conn.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH '\"Raft\"'"
            ).fetchall()
            self.assertEqual(fts_left, [])

    async def test_preflight_compile_plan(self):
        vec = [0.0] * 384
        vec[1] = 1.0
        sample_plan = _sample_plan(chunk_id=1)

        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(text=sample_plan.model_dump_json())
        )

        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec, vec]),
            patch("src.preflight._get_genai_client", return_value=mock_client),
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_pre",
                "Arka",
                "AI Systems Engineer",
                "Raft consensus module with randomized election timeouts and WAL fsync.\n" * 20,
            )

        self.assertEqual(plan.candidate_name, "Arka")
        self.assertEqual(len(plan.questions), 3)
        stored_json = db.load_session_plan_json_sync(self.conn, "sess_pre")
        self.assertIsNotNone(stored_json)

    async def test_preflight_falls_back_to_secondary_planner_model(self):
        """Primary model 503s must fall through to the fallback model, not fail prepare."""
        vec = [0.0] * 384
        vec[1] = 1.0
        sample_plan = _sample_plan(chunk_id=1)
        unavailable = APIError(503, {"error": {"message": "High demand"}})
        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            side_effect=[
                unavailable,
                unavailable,
                SimpleNamespace(text=sample_plan.model_dump_json()),
            ]
        )

        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec, vec]),
            patch("src.preflight._get_genai_client", return_value=mock_client),
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_fb",
                "Arka",
                "AI Systems Engineer",
                "Raft consensus module with randomized election timeouts and WAL fsync.\n" * 20,
            )

        self.assertEqual(plan.candidate_name, "Arka")
        models_used = [
            call.kwargs["model"] for call in mock_client.aio.models.generate_content.call_args_list
        ]
        self.assertEqual(
            models_used,
            [settings.planner_model, settings.planner_model, settings.grader_fallback_model],
        )

    async def test_preflight_local_plan_when_all_planner_models_fail(self):
        """Total planner outage still yields a usable plan from local chunks."""
        vec = [0.0] * 384
        vec[1] = 1.0
        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            side_effect=APIError(503, {"error": {"message": "High demand"}})
        )

        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec, vec]),
            patch("src.preflight._get_genai_client", return_value=mock_client),
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_local",
                "Arka",
                "AI Systems Engineer",
                "Built a Raft-backed KV store with WAL fsync batching and snapshot compaction.\n" * 20,
            )

        self.assertGreaterEqual(len(plan.questions), 3)
        self.assertLessEqual(len(plan.questions), 5)
        chunk_ids = {
            r[0]
            for r in self.conn.execute(
                "SELECT chunk_id FROM chunks WHERE session_id = ?", ("sess_local",)
            ).fetchall()
        }
        self.assertTrue(chunk_ids)
        for q in plan.questions:
            self.assertIn(q.source_chunk_id, chunk_ids)
            self.assertTrue(q.core_question.endswith("?"))

    async def test_preflight_groq_planner_when_gemini_unavailable(self):
        """Gemini outage falls through to the Groq JSON planner before local fallback."""
        vec = [0.0] * 384
        vec[1] = 1.0
        sample_plan = _sample_plan(chunk_id=1)
        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec]),
            patch("src.preflight._get_genai_client", side_effect=ValueError("no google key")),
            patch.object(settings, "groq_api_key", "test-key"),
            patch(
                "src.preflight._groq_planner",
                new=AsyncMock(return_value=sample_plan),
            ) as groq,
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_groq",
                "Arka",
                "AI Systems Engineer",
                "Built a Raft-backed KV store with WAL fsync batching.",
            )
        groq.assert_awaited_once()
        self.assertEqual(
            [q.question_id for q in plan.questions],
            [q.question_id for q in sample_plan.questions],
        )
        event = self.conn.execute(
            "SELECT payload FROM events WHERE session_id = ? AND kind = 'planner_fallback'",
            ("sess_groq",),
        ).fetchone()
        self.assertIsNotNone(event)
        self.assertIn(f'"groq:{settings.groq_model}"', event[0])

    async def test_compile_plan_opening_line_dedupes_topics(self):
        vec = [0.0] * 384
        vec[1] = 1.0
        sample_plan = _sample_plan(chunk_id=1)
        sample_plan.opening_line = ""
        for q in sample_plan.questions:
            q.topic = "Resume"
        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(text=sample_plan.model_dump_json())
        )
        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec]),
            patch("src.preflight._get_genai_client", return_value=mock_client),
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_dedupe",
                "Arka",
                "AI Systems Engineer",
                "Built a Raft-backed KV store with WAL fsync batching.",
            )
        self.assertEqual(plan.opening_line.count("Resume"), 1)

    def test_fallback_plan_sanitizes_resume_pii_and_skips_header(self):
        vec = [0.0] * 384
        vec[0] = 1.0
        chunks = [
            (
                "resume.txt",
                "[resume.txt]\nArmas Shaikh AI & Data Science Engineer "
                "armasarmas71263@proton.me +91-9136962022 linkedin.com/in/armas",
            ),
            (
                "resume.txt",
                "[resume.txt]\nBuilt a hybrid search service with ParadeDB, pgvector and "
                "SQLAlchemy. Ran evaluations on GPU workers.",
            ),
            (
                "resume.txt",
                "[resume.txt]\nImplemented voice turn detection with WebRTC and streaming "
                "speech recognition. Reduced latency by forty percent.",
            ),
            (
                "resume.txt",
                "[resume.txt]\nDesigned a Raft-backed key value store with write ahead log "
                "batching and snapshot compaction.",
            ),
        ]
        db.store_indexed_chunks_sync(
            self.conn, "sess_san", chunks, [vec] * len(chunks)
        )
        profile = CandidateProfile(name="armas", role_title="AI Engineer")
        plan = preflight._fallback_plan(self.conn, "sess_san", profile)
        joined = " ".join(q.core_question for q in plan.questions)
        for bad in ("[resume.txt]", "@", "proton.me", "9136962022", "linkedin", "Resume"):
            self.assertNotIn(bad, joined)
        self.assertEqual(len(plan.questions), 3)
        self.assertEqual(
            len({q.source_chunk_id for q in plan.questions}), 3
        )
        for q in plan.questions:
            self.assertTrue(q.core_question.endswith("?"))
            self.assertNotIn("Armas", q.core_question)
        self.assertNotIn("Resume, Resume", plan.opening_line)
        self.assertLessEqual(len(plan.opening_line.split()), 15)

    async def test_prepare_returns_503_json_when_planner_exhausted(self):
        """Exhausted planner failures surface as a clean 503, never a 500 traceback."""
        unavailable = APIError(503, {"error": {"message": "High demand"}})
        with (
            patch("src.main.get_embedder", return_value=MagicMock()),
            patch("src.main.compile_interview_plan", side_effect=unavailable),
            TestClient(main.app) as client,
        ):
            resp = client.post(
                "/api/prepare",
                json={
                    "candidate_name": "Arka",
                    "role_title": "Backend Engineer",
                    "resume_text": "Built a Raft-backed KV store in Rust.",
                },
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("busy", resp.json()["detail"])

    async def test_streaming_stt_keyterms_finalizes_and_closes(self):
        _FakeTranscriber.instances.clear()
        stt = MoonshineStreamingSTTService(
            model_path="/fake/model", model_arch=ModelArch.SMALL_STREAMING, keyterm_boost=3.0
        )
        stt.set_keyterms(["randomized election timeout"])
        collector = _FrameCollector()
        pipeline = Pipeline([stt, collector])
        task = PipelineTask(pipeline, params=PipelineParams(enable_metrics=False))

        # 20ms of 16kHz 16-bit mono = 640 bytes
        chunk_20ms = b"\x01\x00" * 320
        frames_to_send = [
            VADUserStartedSpeakingFrame(),
            *[
                InputAudioRawFrame(audio=chunk_20ms, sample_rate=16000, num_channels=1)
                for _ in range(5)
            ],
            VADUserStoppedSpeakingFrame(),
        ]

        async def feed_frames():
            await asyncio.sleep(0.05)
            await task.queue_frames(frames_to_send)
            await asyncio.sleep(0.3)
            await task.stop_when_done()

        with patch("src.voice.stt.Transcriber", _FakeTranscriber):
            await asyncio.gather(PipelineRunner().run(task), feed_frames())

        transcriber = _FakeTranscriber.instances[0]
        self.assertEqual(transcriber.options["keyterm_boost"], "3.0")
        self.assertEqual(transcriber.keyterms, ["randomized election timeout"])
        self.assertTrue(transcriber.closed)

        stream = transcriber.streams[0]
        self.assertTrue(stream.started)
        self.assertTrue(stream.stopped)
        self.assertTrue(stream.closed)
        self.assertGreater(len(stream.audio), 0)

        finals = [f for f in collector.frames if isinstance(f, TranscriptionFrame)]
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0].finalized)
        self.assertEqual(finals[0].text, _FakeTranscriber.final_text)

    async def test_tinyasr_adapter_streams_partial_and_finalizes(self):
        _FakeTinyModel.instances.clear()
        stt = TinyASRStreamingSTTService(
            model_id="en-ru-uk",
            language="en",
            threads=2,
            engine_factory=lambda: _FakeTinyModel(),
        )
        stt.set_keyterms(["randomized election timeout"])
        collector = _FrameCollector()
        pipeline = Pipeline([stt, collector])
        task = PipelineTask(pipeline, params=PipelineParams(enable_metrics=False))
        chunk_20ms = b"\x01\x00" * 1600  # 100 ms of 16 kHz s16 mono
        frames_to_send = [
            VADUserStartedSpeakingFrame(),
            *[InputAudioRawFrame(audio=chunk_20ms, sample_rate=16000, num_channels=1) for _ in range(5)],
            VADUserStoppedSpeakingFrame(),
        ]

        async def feed_frames():
            await asyncio.sleep(0.05)
            await task.queue_frames(frames_to_send)
            await asyncio.sleep(0.4)
            await task.stop_when_done()

        await asyncio.gather(PipelineRunner().run(task), feed_frames())

        model = _FakeTinyModel.instances[0]
        self.assertEqual(model.language, "en")
        self.assertTrue(model.streams[0].finished)
        self.assertTrue(model.streams[0].closed)
        self.assertEqual(stt._keyterms, ["randomized election timeout"])

        interims = [f for f in collector.frames if isinstance(f, InterimTranscriptionFrame)]
        self.assertTrue(any("We use" in f.text for f in interims))
        finals = [f for f in collector.frames if isinstance(f, TranscriptionFrame)]
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0].finalized)
        self.assertEqual(finals[0].text, "We use randomized election timeouts.")

    def test_tinyasr_words_text_joins_words(self):
        words = [_FakeTinyWord("Hello"), _FakeTinyWord("world.")]
        self.assertEqual(_words_text(words), "Hello world.")

    async def test_pipeline_selects_tinyasr_when_configured(self):
        transport = MagicMock()
        transport.input.return_value = FrameProcessor()
        transport.output.return_value = FrameProcessor()
        with (
            patch("src.bot.resolve_stt_model", return_value=("/models/stt", ModelArch.SMALL_STREAMING)),
            patch.object(settings, "stt_provider", "tinyasr"),
        ):
            pipeline, _orch = bot.build_pipeline(transport, "sess_tiny", _sample_plan(), self.conn)
        kinds = [type(p).__name__ for p in pipeline.processors]
        self.assertIn("TinyASRStreamingSTTService", kinds)
        with patch.object(settings, "stt_provider", "moonshine"):
            pipeline, _orch = bot.build_pipeline(transport, "sess_moon", _sample_plan(), self.conn)
        kinds = [type(p).__name__ for p in pipeline.processors]
        self.assertIn("MoonshineStreamingSTTService", kinds)

    async def test_tts_streams_24khz_audio_and_barge_in_cancels(self):
        engine = _FakeEngine()
        with patch("src.voice.tts.text_to_speech_engine", return_value=engine):
            tts = MoonshineTTSService()
            collector = _FrameCollector()
            source = _SpeakSource("This is a long question that keeps going for a while.")
            pipeline = Pipeline([source, tts, collector])
            task = PipelineTask(pipeline, params=PipelineParams(enable_metrics=False))
            at_interrupt = {}

            async def interrupt_mid_speech():
                while not any(isinstance(f, TTSAudioRawFrame) for f in collector.frames):
                    await asyncio.sleep(0.02)
                await task.queue_frames([InterruptionFrame()])
                while not engine.cancelled:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)  # let any in-flight frame land
                at_interrupt["frames"] = sum(
                    isinstance(f, TTSAudioRawFrame) for f in collector.frames
                )
                await task.stop_when_done()

            await asyncio.gather(PipelineRunner().run(task), interrupt_mid_speech())

        audio = [f for f in collector.frames if isinstance(f, TTSAudioRawFrame)]
        self.assertTrue(audio)
        self.assertTrue(all(f.sample_rate == 24000 for f in audio))
        self.assertTrue(all(f.num_channels == 1 for f in audio))
        self.assertEqual(len(audio[0].audio), 480)  # 240 samples of 16-bit PCM
        self.assertTrue(engine.cancelled)
        self.assertTrue(engine.closed)
        # Cancellation is final: no audio frame is emitted after it.
        self.assertEqual(len(audio), at_interrupt["frames"])

    async def test_orchestrator_speaks_graph_moves_and_records(self):
        plan = _sample_plan(chunk_id=1)
        keyterms = MagicMock()
        orch = InterviewOrchestrator(
            session_id="sess_orch", plan=plan, db_conn=self.conn, keyterms_sink=keyterms
        )
        spoken = []

        async def capture(frame, direction=FrameDirection.DOWNSTREAM):
            spoken.append(frame)

        orch.push_frame = capture

        async def fake_run_graph(session_id, phase, **payload):
            if phase == "select":
                return {
                    "question_idx": 0,
                    "response": {
                        "core_question": plan.questions[0].core_question,
                        "expected_concepts": plan.questions[0].expected_concepts,
                        "opening_line": "Hi Arka, thanks for joining.",
                    },
                }
            if phase == "evaluate":
                return {
                    "response": {"status": "ADVANCE_READY"},
                    "evaluation": {"score": 5, "off_topic": False},
                    "decision": "advance_ready",
                    "awaiting_followup": False,
                }
            if phase == "advance":
                return {
                    "question_idx": 1,
                    "response": {
                        "status": "NEXT_QUESTION_READY",
                        "core_question": plan.questions[1].core_question,
                        "expected_concepts": plan.questions[1].expected_concepts,
                    },
                }
            raise AssertionError(f"unexpected graph phase {phase}")

        with (
            patch("src.orchestrator.run_graph", side_effect=fake_run_graph),
            patch("src.orchestrator.hybrid_search", new=AsyncMock(return_value=[])),
        ):
            await orch.start_interview()
            await orch._handle_answer("We use randomized election timeouts.")
            orch._bot_speaking = True
            await orch._handle_barge_in()

        opening = (
            f"Hi Arka, thanks for joining. {plan.questions[0].core_question}"
        )
        next_question = (
            f"Great, that covers it. {plan.questions[1].core_question}"
        )
        # Speech is split into separate TTS utterances (ack, then question) so
        # the voice pauses naturally; the transcript records one combined turn.
        self.assertEqual(
            [f.text for f in spoken],
            [
                "Hi Arka, thanks for joining.",
                plan.questions[0].core_question,
                "Great, that covers it.",
                plan.questions[1].core_question,
            ],
        )
        self.assertEqual(orch._q_idx, 1)
        self.assertEqual(
            [call.args[0] for call in keyterms.set_keyterms.call_args_list],
            [
                _extract_keyterms(
                    plan.questions[0].core_question,
                    plan.questions[0].topic,
                    plan.questions[0].expected_concepts,
                ),
                _extract_keyterms(
                    plan.questions[1].core_question,
                    plan.questions[1].topic,
                    plan.questions[1].expected_concepts,
                ),
            ],
        )

        rows = self.conn.execute(
            "SELECT question_idx, speaker, content FROM turns WHERE session_id = ? ORDER BY turn_id",
            ("sess_orch",),
        ).fetchall()
        self.assertEqual(rows[0][:3], (0, "bot", opening))
        self.assertEqual(rows[1], (0, "candidate", "We use randomized election timeouts."))
        fsm_rows = [row for row in rows if row[1] == "fsm_event"]
        self.assertEqual(len(fsm_rows), 1)
        self.assertEqual(fsm_rows[0][0], 0)
        self.assertIn("q1_raft_election -> strong_pass", fsm_rows[0][2])
        self.assertEqual(rows[-1][:3], (1, "bot", next_question))

        kinds = [
            row[0]
            for row in self.conn.execute(
                "SELECT kind FROM events WHERE session_id = ?", ("sess_orch",)
            ).fetchall()
        ]
        self.assertIn("graph_evaluation", kinds)
        self.assertIn("question_advanced", kinds)
        self.assertIn("transcript_interruption", kinds)
        self.assertIn("barge_in", kinds)

    async def test_orchestrator_defers_turn_until_final_transcript(self):
        """A turn released before the STT final must wait instead of evaluating stale text."""
        orch = InterviewOrchestrator(
            session_id="sess_defer",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch._task_manager = TaskManager()
        orch.push_frame = AsyncMock()
        handled: list[str] = []

        coalesce = patch("src.orchestrator._COALESCE_SECS", 0.05)
        coalesce.start()
        self.addCleanup(coalesce.stop)

        async def fake_handle(answer):
            handled.append(answer)

        orch._handle_answer = fake_handle

        # Turn ends before its transcript: nothing is evaluated yet.
        await orch.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(UserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.3)
        self.assertEqual(handled, [])

        # The late final releases the deferred turn with the right text.
        await orch.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(
            TranscriptionFrame(text="late final answer", user_id="u", timestamp="t"),
            FrameDirection.DOWNSTREAM,
        )
        await asyncio.sleep(0.3)
        self.assertEqual(handled, ["late final answer"])

        # Normal order (final after VAD stop, before turn end) still evaluates immediately.
        await orch.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(
            TranscriptionFrame(text="in time answer", user_id="u", timestamp="t"),
            FrameDirection.DOWNSTREAM,
        )
        await orch.process_frame(UserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.3)
        self.assertEqual(handled, ["late final answer", "in time answer"])

        # Multiple VAD segments within one turn accumulate into one answer.
        await orch.process_frame(
            TranscriptionFrame(text="first part", user_id="u", timestamp="t"),
            FrameDirection.DOWNSTREAM,
        )
        await orch.process_frame(
            TranscriptionFrame(text="second part", user_id="u", timestamp="t"),
            FrameDirection.DOWNSTREAM,
        )
        await orch.process_frame(UserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.3)
        self.assertEqual(
            handled, ["late final answer", "in time answer", "first part second part"]
        )

    async def test_orchestrator_coalesces_fragmented_turn(self):
        """Fragments inside the quiet window become one answer; later speech is a new turn."""
        orch = InterviewOrchestrator(
            session_id="sess_coalesce",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch._task_manager = TaskManager()
        orch.push_frame = AsyncMock()
        handled: list[str] = []

        async def fake_handle(answer):
            handled.append(answer)

        orch._handle_answer = fake_handle
        coalesce = patch("src.orchestrator._COALESCE_SECS", 0.15)
        coalesce.start()
        self.addCleanup(coalesce.stop)

        async def frame(f):
            await orch.process_frame(f, FrameDirection.DOWNSTREAM)

        await frame(VADUserStartedSpeakingFrame())
        await frame(TranscriptionFrame(text="first fragment", user_id="u", timestamp="t"))
        await frame(VADUserStoppedSpeakingFrame())
        await frame(UserStoppedSpeakingFrame())
        await asyncio.sleep(0.05)
        # Candidate resumes inside the window: the pending flush is cancelled.
        await frame(VADUserStartedSpeakingFrame())
        await frame(TranscriptionFrame(text="second fragment", user_id="u", timestamp="t"))
        await frame(VADUserStoppedSpeakingFrame())
        await frame(UserStoppedSpeakingFrame())
        await asyncio.sleep(0.5)
        self.assertEqual(handled, ["first fragment second fragment"])

        # Speech after the window is a separate turn.
        await frame(VADUserStartedSpeakingFrame())
        await frame(TranscriptionFrame(text="later answer", user_id="u", timestamp="t"))
        await frame(VADUserStoppedSpeakingFrame())
        await frame(UserStoppedSpeakingFrame())
        await asyncio.sleep(0.5)
        self.assertEqual(handled, ["first fragment second fragment", "later answer"])

    async def test_orchestrator_answers_meta_questions_without_evaluating(self):
        """Repeat/identity requests are answered directly, never scored as answers."""
        plan = _sample_plan()
        orch = InterviewOrchestrator(
            session_id="sess_meta",
            plan=plan,
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch._task_manager = TaskManager()
        orch._question_text = plan.questions[0].core_question
        spoken = []

        async def capture(frame, direction=FrameDirection.DOWNSTREAM):
            spoken.append(frame)

        orch.push_frame = capture

        async def fake_run_graph(session_id, phase, **payload):
            self.assertEqual(phase, "meta")
            return {
                "response": {
                    "status": "META_ANSWER",
                    "text": "Sure. The question is about Raft leader election. Shall we try it?",
                }
            }

        with patch("src.orchestrator.run_graph", side_effect=fake_run_graph):
            await orch._handle_answer("Can you please repeat?")
            await orch._handle_answer("Sorry, what's your name?")
            await orch._handle_answer("What exactly do you mean?")

        texts = [f.text for f in spoken]
        self.assertEqual(texts[0], f"Of course — {plan.questions[0].core_question}")
        self.assertTrue(texts[1].startswith("I'm VoxEval"))
        self.assertTrue(texts[1].endswith(plan.questions[0].core_question))
        self.assertTrue(texts[2].startswith("Sure. The question is about Raft"))
        self.assertEqual(orch._q_idx, 0)

        rows = self.conn.execute(
            "SELECT speaker, content FROM turns WHERE session_id = ? ORDER BY turn_id",
            ("sess_meta",),
        ).fetchall()
        self.assertIn(("candidate", "Can you please repeat?"), rows)
        self.assertIn(("bot", texts[0]), rows)
        kinds = [
            r[0]
            for r in self.conn.execute(
                "SELECT kind FROM events WHERE session_id = ?", ("sess_meta",)
            ).fetchall()
        ]
        self.assertEqual(kinds.count("candidate_meta_question"), 3)

    def test_graph_llm_bounds_retries_for_turn_latency(self):
        """The interactive LLM must not retry 503s for seconds (default is 6)."""
        from src.graph import nodes

        with patch.object(settings, "google_api_key", "test-key"):
            llm = nodes._llm()
        self.assertIsNotNone(llm)
        self.assertEqual(llm.max_retries, 1)

    def test_heuristic_word_boundary_matching_removed(self):
        """The heuristic scorer is gone: degraded evaluations are explicit."""
        from src.graph import nodes

        self.assertFalse(hasattr(nodes, "_heuristic_evaluation"))
        self.assertFalse(hasattr(nodes, "_token_present"))

    async def test_evaluate_llm_primary_even_when_heuristic_perfect(self):
        """The LLM result wins even when the heuristic would score the same answer 5."""
        from src.graph import nodes

        class _Fast:
            async def ainvoke(self, prompt):
                return AnswerEvaluation(score=2, concepts_missing=["term monotonicity"])

        fake_llm = SimpleNamespace(with_structured_output=lambda _cls: _Fast())
        plan = _sample_plan()
        with patch.object(nodes, "_llm", return_value=fake_llm):
            result = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": plan.model_dump(),
                    "question_idx": 0,
                    "answer": "We use randomized election timeout and term monotonicity.",
                }
            )
        self.assertEqual(result["evaluation"]["score"], 2)

    async def test_evaluate_ambiguous_llm_deadline_degrades_without_scoring(self):
        """A slow LLM on an ambiguous answer misses the deadline: degraded, no invented score."""
        from src.graph import nodes

        class _Slow:
            async def ainvoke(self, prompt):
                await asyncio.sleep(5)
                return AnswerEvaluation(score=4, concepts_missing=[])

        fake_llm = SimpleNamespace(with_structured_output=lambda _cls: _Slow())
        plan = _sample_plan()
        started = time.perf_counter()
        with (
            patch.object(nodes, "_llm", return_value=fake_llm),
            patch.object(nodes, "EVAL_LLM_TIMEOUT_SECS", 0.2),
        ):
            result = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": plan.model_dump(),
                    "question_idx": 0,
                    "answer": "We use randomized timeouts sometimes.",
                }
            )
        self.assertLess(time.perf_counter() - started, 1.5)
        self.assertTrue(result["evaluation"]["degraded"])

    async def test_evaluate_ambiguous_fast_llm_wins(self):
        """A fast LLM still refines an ambiguous answer within the deadline."""
        from src.graph import nodes

        class _Fast:
            async def ainvoke(self, prompt):
                return AnswerEvaluation(score=4, concepts_missing=["term monotonicity"])

        fake_llm = SimpleNamespace(with_structured_output=lambda _cls: _Fast())
        plan = _sample_plan()
        with patch.object(nodes, "_llm", return_value=fake_llm):
            result = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": plan.model_dump(),
                    "question_idx": 0,
                    "answer": "We use randomized timeouts sometimes.",
                }
            )
        self.assertEqual(result["evaluation"]["score"], 4)

    async def test_followup_draft_reused_without_second_llm_call(self):
        """The evaluation call drafts the follow-up; generate_followup reuses it."""
        from src.graph import nodes

        prompts: list[str] = []

        class _Fast:
            async def ainvoke(self, prompt):
                prompts.append(prompt)
                return AnswerEvaluation(
                    score=2,
                    concepts_missing=["WAL fsync"],
                    followup_draft="How did you batch those fsyncs across replicas?",
                )

        async def _forbidden(prompt):  # second-call entry point must stay unused
            raise AssertionError("generate_followup made a second LLM call")

        fake_llm = SimpleNamespace(
            with_structured_output=lambda _cls: _Fast(), ainvoke=_forbidden
        )
        plan = _sample_plan()
        with patch.object(nodes, "_llm", return_value=fake_llm):
            evaluated = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": plan.model_dump(),
                    "question_idx": 0,
                    "answer": "We append to the WAL before acking writes.",
                }
            )
            followup = await nodes.generate_followup(
                {
                    "phase": "evaluate",
                    "plan": plan.model_dump(),
                    "question_idx": 0,
                    "answer": "We append to the WAL before acking writes.",
                    "evaluation": evaluated["evaluation"],
                }
            )
        self.assertIn("followup_draft", prompts[0])
        self.assertEqual(
            followup["followup"], "How did you batch those fsyncs across replicas?"
        )

    async def test_groq_evaluate_parses_json_response(self):
        from src.graph import nodes

        payload = json.dumps(
            {
                "score": 3,
                "off_topic": False,
                "concepts_covered": ["randomized election timeouts"],
                "concepts_missing": ["WAL fsync"],
                "rationale": "Partial answer",
                "followup_draft": "How did you batch the WAL fsyncs?",
            }
        )
        with patch.object(
            nodes, "_groq_chat", new=AsyncMock(return_value=payload)
        ) as chat:
            result = await nodes._groq_evaluate(
                _sample_plan().questions[0], "We use randomized election timeouts."
            )
        self.assertEqual(result.score, 3)
        self.assertEqual(result.followup_draft, "How did you batch the WAL fsyncs?")
        self.assertTrue(chat.await_args.kwargs["json_mode"])

    async def test_evaluate_groq_primary_skips_gemini(self):
        from src.graph import nodes

        groq_eval = AnswerEvaluation(
            score=3, concepts_missing=["WAL fsync"], followup_draft="How did you batch fsyncs?"
        )
        with (
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_evaluate", new=AsyncMock(return_value=groq_eval)),
            patch.object(nodes, "_llm") as llm_factory,
        ):
            result = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": _sample_plan().model_dump(),
                    "question_idx": 0,
                    "answer": "We use randomized election timeouts.",
                }
            )
        self.assertEqual(result["evaluation"]["score"], 3)
        self.assertEqual(result["evaluation"]["followup_draft"], "How did you batch fsyncs?")
        llm_factory.assert_not_called()

    async def test_evaluate_groq_failure_falls_back_to_gemini(self):
        from src.graph import nodes

        class _Fast:
            async def ainvoke(self, prompt):
                return AnswerEvaluation(score=4, concepts_missing=[])

        fake_llm = SimpleNamespace(with_structured_output=lambda _cls: _Fast())
        with (
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(
                nodes,
                "_groq_evaluate",
                new=AsyncMock(side_effect=RuntimeError("groq down")),
            ),
            patch.object(nodes, "_llm", return_value=fake_llm),
        ):
            result = await nodes.evaluate_answer(
                {
                    "phase": "evaluate",
                    "plan": _sample_plan().model_dump(),
                    "question_idx": 0,
                    "answer": "We use randomized election timeouts.",
                }
            )
        self.assertEqual(result["evaluation"]["score"], 4)

    async def test_orchestrator_clean_sentence_flushes_on_short_window(self):
        """A sentence-final answer waits the clean window, not the full fragment window."""
        orch = InterviewOrchestrator(
            session_id="sess_clean",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch._task_manager = TaskManager()
        orch.push_frame = AsyncMock()
        handled: list[str] = []

        async def fake_handle(answer):
            handled.append(answer)

        orch._handle_answer = fake_handle
        clean = patch("src.orchestrator._COALESCE_CLEAN_SECS", 0.05)
        clean.start()
        self.addCleanup(clean.stop)

        await orch.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(
            TranscriptionFrame(
                text="We batch fsyncs every ten milliseconds.",
                user_id="u",
                timestamp="t",
            ),
            FrameDirection.DOWNSTREAM,
        )
        await orch.process_frame(VADUserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(UserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.4)
        self.assertEqual(handled, ["We batch fsyncs every ten milliseconds."])

    async def test_evaluator_fallback_on_429(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_eval", "Arka", "AI Systems Engineer", "candidate_input.md", plan.model_dump_json()
        )
        self.conn.execute(
            "INSERT INTO chunks (session_id, source_file, content) VALUES (?, ?, ?)",
            ("sess_eval", "raft.md", "Raft uses randomized election timeouts."),
        )
        self.conn.commit()
        db.record_turn_sync(
            self.conn, "sess_eval", 0, "candidate", "We use randomized election timeouts."
        )

        expected_report = EvaluationReport(
            session_id="sess_eval",
            candidate_name="Arka",
            role_title="AI Systems Engineer",
            overall_score=4.5,
            hire_recommendation="STRONG_YES",
            executive_summary="Strong systems depth.",
            question_breakdown=[
                QuestionScore(
                    question_id="q1_raft_election",
                    topic="Raft Leader Election",
                    score=5,
                    evidence_quote="We use randomized election timeouts.",
                    grounded_chunk_id=1,
                    strengths=["Clear explanation of randomized timeouts"],
                    gaps=[],
                )
            ],
        )

        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            side_effect=[
                APIError(429, {"error": {"message": "Quota exceeded"}}),
                SimpleNamespace(text=expected_report.model_dump_json()),
            ]
        )

        reports_dir = os.path.join(self.tmpdir.name, "reports")
        with (
            patch("src.evaluator._get_genai_client", return_value=mock_client),
            patch.object(settings, "reports_dir", reports_dir),
        ):
            report = await evaluator.generate_final_report(self.conn, "sess_eval", plan)

        self.assertIsNotNone(report)
        self.assertEqual(mock_client.aio.models.generate_content.call_count, 2)
        self.assertTrue(os.path.exists(os.path.join(reports_dir, "sess_eval.json")))
        self.assertTrue(os.path.exists(os.path.join(reports_dir, "sess_eval.md")))
        status = self.conn.execute(
            "SELECT status FROM sessions WHERE session_id = ?", ("sess_eval",)
        ).fetchone()[0]
        self.assertEqual(status, "completed")

    async def test_fastapi_routes_and_ice_candidate_parsing(self):
        reports_dir = os.path.join(self.tmpdir.name, "reports")
        os.makedirs(reports_dir, exist_ok=True)
        with open(os.path.join(reports_dir, "done1234.json"), "w", encoding="utf-8") as f:
            json.dump({"session_id": "done1234", "overall_score": 4.2}, f)

        mock_pc = MagicMock()
        mock_pc.add_ice_candidate = AsyncMock()
        mock_pc.disconnect = AsyncMock()
        main.pcs_map["pc_test"] = mock_pc
        main.active_plans.clear()

        try:
            with (
                patch.object(settings, "reports_dir", reports_dir),
                patch("src.main.get_embedder", return_value=MagicMock()),
                TestClient(main.app) as client,
            ):
                root_resp = client.get("/", follow_redirects=False)
                self.assertEqual(root_resp.status_code, 307)
                self.assertEqual(root_resp.headers["location"], "/setup")

                # Even with a prepared-session cookie, / goes to preparation
                # (the cookie would otherwise bounce users to a stale session).
                client.cookies.set("voxeval_session_id", "prepared1")
                root_with_cookie = client.get("/", follow_redirects=False)
                self.assertEqual(root_with_cookie.status_code, 307)
                self.assertEqual(root_with_cookie.headers["location"], "/setup")

                prebuilt_resp = client.get("/prebuilt/")
                self.assertEqual(prebuilt_resp.status_code, 200)

                unprepared = client.post("/api/offer", json={"sdp": "v=0", "type": "offer"})
                self.assertEqual(unprepared.status_code, 400)

                patch_resp = client.patch(
                    "/api/offer",
                    json={
                        "pc_id": "pc_test",
                        "candidates": [
                            {
                                "candidate": "candidate:1 1 UDP 2122252543 192.168.1.2 50000 typ host",
                                "sdp_mid": "0",
                                "sdp_mline_index": 0,
                            },
                            {"candidate": "", "sdp_mid": "0", "sdp_mline_index": 0},
                        ],
                    },
                )
                self.assertEqual(patch_resp.status_code, 200)
                self.assertEqual(mock_pc.add_ice_candidate.call_count, 2)
                first_cand = mock_pc.add_ice_candidate.call_args_list[0].args[0]
                second_cand = mock_pc.add_ice_candidate.call_args_list[1].args[0]
                self.assertEqual(first_cand.sdpMid, "0")
                self.assertIsNone(second_cand)

                missing_rep = client.get("/api/report/unknown")
                self.assertEqual(missing_rep.status_code, 404)

                ok_rep = client.get("/api/report/done1234")
                self.assertEqual(ok_rep.status_code, 200)
                self.assertEqual(ok_rep.json()["session_id"], "done1234")
        finally:
            main.pcs_map.pop("pc_test", None)

    async def test_second_concurrent_interview_is_refused(self):
        """The laptop runs one interview at a time; a second session gets a 409."""
        main.active_calls.clear()
        main.active_calls["pc_running"] = "sess_running"
        try:
            with (
                patch(
                    "src.main._resolve_session_plan",
                    return_value=("sess_other", _sample_plan()),
                ),
                patch("src.main.SmallWebRTCConnection") as conn_cls,
            ):
                with self.assertRaises(HTTPException) as raised:
                    await main._create_webrtc_session(
                        {"sdp": "offer", "type": "offer"}, BackgroundTasks(), "sess_other"
                    )
            self.assertEqual(raised.exception.status_code, 409)
            conn_cls.assert_not_called()
        finally:
            main.active_calls.clear()
            main.superseded_calls.clear()

    async def test_build_pipeline_wires_local_voice_stack(self):
        plan = _sample_plan(chunk_id=1)
        transport = MagicMock()
        transport.input.return_value = FrameProcessor()
        transport.output.return_value = FrameProcessor()

        with patch(
            "src.bot.resolve_stt_model", return_value=("/models/stt", ModelArch.SMALL_STREAMING)
        ):
            pipeline, orchestrator = bot.build_pipeline(
                transport, "sess_wire", plan, self.conn
            )

        processors = pipeline.processors
        self.assertIs(processors[1], transport.input.return_value)
        self.assertIs(processors[-2], transport.output.return_value)
        self.assertIsInstance(processors[2], VADProcessor)
        self.assertIsInstance(processors[3], MoonshineStreamingSTTService)
        self.assertIsInstance(processors[4], UserTurnProcessor)
        self.assertIs(processors[5], orchestrator)
        self.assertIsInstance(processors[6], MoonshineTTSService)
        self.assertIs(orchestrator._keyterms_sink, processors[3])


    def test_zero_dot_zero_host_redirects_to_localhost(self):
        """0.0.0.0 is an insecure origin; the UI must be reached via localhost."""
        with (
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            resp = client.get(
                "/prebuilt/", headers={"host": "0.0.0.0:7860"}, follow_redirects=False
            )
            self.assertEqual(resp.status_code, 307)
            self.assertEqual(resp.headers["location"], "http://localhost:7860/prebuilt/")

    def test_start_handshake_for_prebuilt_client(self):
        """The prebuilt client calls POST /start and expects a sessionId back."""
        main.active_plans.clear()
        sample_plan = _sample_plan(chunk_id=1)
        main.active_plans["prepared1"] = sample_plan
        try:
            with (
                patch("src.main.get_embedder", return_value=MagicMock()),
                TestClient(main.app) as client,
            ):
                body = {
                    "createDailyRoom": False,
                    "enableDefaultIceServers": True,
                    "transport": "webrtc",
                }
                denied = client.post("/start", json=body)
                self.assertEqual(denied.status_code, 403)

                resp = client.post(
                    "/start",
                    json=body,
                    cookies={"voxeval_session_id": "prepared1"},
                )
                self.assertEqual(resp.status_code, 200)
                session_id = resp.json()["sessionId"]
                self.assertEqual(session_id, "prepared1")

                routes = {route.path for route in main.app.routes}
                self.assertIn("/sessions/{session_id}/api/offer", routes)
        finally:
            main.active_plans.clear()

    async def test_evaluator_degraded_report_when_all_models_unavailable(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_degraded",
            "Arka",
            "AI Systems Engineer",
            "candidate_input.md",
            plan.model_dump_json(),
        )
        db.record_turn_sync(
            self.conn,
            "sess_degraded",
            0,
            "fsm_event",
            "q1_raft_election -> strong_pass: Explained randomized election timeouts.",
        )

        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            side_effect=APIError(503, {"error": {"message": "High demand"}})
        )

        reports_dir = os.path.join(self.tmpdir.name, "reports")
        with (
            patch("src.evaluator._get_genai_client", return_value=mock_client),
            patch("src.evaluator.asyncio.sleep", new=AsyncMock()),
            patch.object(settings, "reports_dir", reports_dir),
        ):
            report = await evaluator.generate_final_report(self.conn, "sess_degraded", plan)

        self.assertIsNotNone(report)
        self.assertEqual(report.session_id, "sess_degraded")
        self.assertEqual(report.question_breakdown[0].score, 5)
        self.assertIn("Degraded scorecard", report.executive_summary)
        self.assertTrue(os.path.exists(os.path.join(reports_dir, "sess_degraded.md")))


    async def test_preflight_uses_structured_profile(self):
        vec = [0.0] * 384
        vec[1] = 1.0
        sample_plan = _sample_plan(chunk_id=1)
        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(text=sample_plan.model_dump_json())
        )
        with (
            patch("src.preflight.embed_texts_sync", return_value=[vec]),
            patch("src.preflight._get_genai_client", return_value=mock_client),
        ):
            plan = await preflight.compile_interview_plan(
                self.conn,
                "sess_profile",
                "Arka",
                "AI Systems Engineer",
                "Raft consensus implementation details.",
                seniority="Staff",
                company="Acme",
                resume_text="Built a Raft-backed KV store.",
                focus_topics=["Raft", "WAL"],
                persona="A friendly peer engineer",
            )
        self.assertIsNotNone(plan.profile)
        self.assertEqual(plan.profile.seniority, "Staff")
        self.assertEqual(plan.profile.company, "Acme")
        self.assertIn("Raft", plan.opening_line)
        self.assertEqual(plan.questions[0].source_chunk_ids, [1])
        planner_prompt = mock_client.aio.models.generate_content.call_args.kwargs["contents"]
        self.assertIn("directly needed to answer that exact `core_question`", planner_prompt)
        self.assertIn("Never write impossible or absolute claims", planner_prompt)

    async def test_graph_off_topic_redirect_and_grounded_followup(self):
        from src.graph import nodes

        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_graph", "Arka", "AI Systems Engineer", "raw text", plan.model_dump_json()
        )

        async def fake_groq(question, answer):
            if "meow" in answer:
                return AnswerEvaluation(score=0, off_topic=True)
            return AnswerEvaluation(
                score=2,
                concepts_missing=["term monotonicity"],
                followup_draft="How do you keep terms monotonic across elections?",
            )

        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_evaluate", side_effect=fake_groq),
        ):
            off_topic = await run_graph(
                "sess_graph", "evaluate", question_idx=0, answer="meow", chunks=[]
            )
            grounded = await run_graph(
                "sess_graph",
                "evaluate",
                question_idx=0,
                answer="We use randomized election timeouts to avoid split votes.",
                chunks=[{"content": "Raft uses randomized election timeouts."}],
            )
        self.assertEqual(off_topic["decision"], "redirect")
        self.assertIn("REDIRECT", off_topic["response"]["status"])
        self.assertGreaterEqual(grounded["evaluation"]["score"], 1)
        self.assertEqual(grounded["response"]["status"], "ASK_FOLLOWUP")

    async def test_graph_degrades_to_repeat_when_no_llm_available(self):
        """Engine down: ASK_REPEAT, never a fabricated score or a redirect."""
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_deg", "Arka", "AI Systems Engineer", "raw text", plan.model_dump_json()
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", ""),
        ):
            result = await run_graph(
                "sess_deg", "evaluate", question_idx=0, answer="some answer", chunks=[]
            )
        self.assertTrue(result["evaluation"]["degraded"])
        self.assertEqual(result["response"]["status"], "ASK_REPEAT")

    def test_setup_health_and_observe_endpoints(self):
        with (
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            self.assertEqual(client.get("/setup").status_code, 200)
            self.assertEqual(client.get("/observe").status_code, 200)
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertIn(health.json()["status"], ("ok", "degraded"))
            self.assertEqual(client.get("/api/metrics").status_code, 200)

    def test_langfuse_is_noop_when_tracing_disabled(self):
        with patch.object(settings, "enable_tracing", False):
            self.assertFalse(tracing_enabled())
            self.assertIsNone(get_client())


    async def test_graph_meta_clarify_returns_conversational_reply(self):
        from src.graph import nodes

        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_meta", "Arka", "AI Systems Engineer", "text", plan.model_dump_json()
        )
        reply = (
            "SSRF is when an attacker makes your server fetch a URL they control, "
            "including internal ones. So how did you block that in your ingestion pipeline?"
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_chat", new=AsyncMock(return_value=reply)),
        ):
            result = await run_graph(
                "sess_meta",
                "meta",
                question_idx=0,
                answer="what is SSRF?",
                meta_intent="clarify",
            )
        self.assertEqual(result["response"]["status"], "META_ANSWER")
        self.assertIn("SSRF", result["response"]["text"])

    async def test_graph_waits_for_followup_answer_before_advance(self):
        from src.graph import nodes

        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_pacing", "Arka", "AI Systems Engineer", "text", plan.model_dump_json()
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(
                nodes,
                "_groq_evaluate",
                new=AsyncMock(
                    return_value=AnswerEvaluation(
                        score=2,
                        concepts_missing=["term monotonicity"],
                        followup_draft="How do terms stay monotonic?",
                    )
                ),
            ),
        ):
            first = await run_graph(
                "sess_pacing",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                awaiting_followup=False,
                answer="I think we use timeouts.",
                chunks=[],
            )
            second = await run_graph(
                "sess_pacing",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                awaiting_followup=True,
                answer="Randomized election timeouts avoid split votes.",
                chunks=[],
            )
        self.assertEqual(first["decision"], "followup")
        self.assertTrue(first["awaiting_followup"])
        self.assertEqual(second["decision"], "advance_ready")
        self.assertFalse(second["awaiting_followup"])

    def test_pdf_upload_extracts_text(self):
        import fitz

        document = fitz.open()
        page = document.new_page()
        page.insert_text((72, 72), "Built a Raft KV store in Rust")
        pdf_bytes = document.tobytes()
        document.close()
        with (
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            resp = client.post(
                "/api/upload",
                files={"file": ("resume.pdf", pdf_bytes, "application/pdf")},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Raft", resp.json()["text"])
            bad = client.post(
                "/api/upload",
                files={"file": ("resume.txt", b"not a pdf", "text/plain")},
            )
            self.assertEqual(bad.status_code, 400)

    async def test_evaluation_signals_keep_session_id_and_metrics(self):
        from src.observability import observability

        db.save_session_sync(
            self.conn,
            "sess_sig",
            "Nina",
            "Backend Engineer",
            "text",
            _sample_plan().model_dump_json(),
        )
        await observability.emit(
            self.conn,
            "sess_sig",
            "graph_evaluation",
            {"decision": "followup"},
            duration_ms=42.0,
            counter="graph_evaluation.total",
            timing="graph_evaluation",
        )
        observability.incr("followup.total")

        await observability.emit(
            self.conn, "sess_sig", "call_connected", counter="call_connected.total"
        )
        await observability.emit(
            self.conn, "sess_sig", "call_closed", counter="call_closed.total"
        )

        signals = observability.session_signals(self.conn, "sess_sig")
        self.assertEqual(signals["session_id"], "sess_sig")
        self.assertEqual(signals["followups_asked"], 1)
        self.assertGreater(signals["avg_turn_e2e_ms"], 0)
        self.assertEqual(observability.system_summary(self.conn)["early_terminations"], 1)

        db.save_evaluation_sync(self.conn, {**signals, "overall_score": 4.0})
        loaded = db.load_evaluation_sync(self.conn, "sess_sig")
        self.assertEqual(loaded["session_id"], "sess_sig")
        self.assertEqual(loaded["overall_score"], 4.0)

    def test_offline_eval_rejects_fabricated_evidence_and_invalid_chunks(self):
        from src.evaluation import EvalCase, validate_report

        plan = _sample_plan()
        turns = [
            {
                "question_idx": 0,
                "speaker": "candidate",
                "content": "We use randomized election timeouts to prevent split votes.",
            }
        ]
        chunks = [
            {
                "chunk_id": 1,
                "source_file": "raft.md",
                "content": "Raft uses randomized election timeouts to avoid split votes.",
            }
        ]

        def report(quote: str, chunk_id: int) -> EvaluationReport:
            return EvaluationReport(
                session_id="eval",
                candidate_name=plan.candidate_name,
                role_title=plan.role_title,
                overall_score=5.0,
                hire_recommendation="STRONG_YES",
                executive_summary="Strong systems depth.",
                question_breakdown=[
                    QuestionScore(
                        question_id=plan.questions[0].question_id,
                        topic=plan.questions[0].topic,
                        score=5,
                        evidence_quote=quote,
                        grounded_chunk_id=chunk_id,
                        strengths=[],
                        gaps=[],
                    )
                ],
            )

        base = dict(
            plan=plan,
            turns=turns,
            chunks=chunks,
            expect_model_calls=1,
            expect_validation_failure=True,
        )
        fabricated = EvalCase(
            name="fabricated", expected_failure_contains="not verbatim", **base
        )
        self.assertTrue(
            validate_report(fabricated, report("invented quote", 1), 1).passed
        )

        invalid_chunk = EvalCase(
            name="invalid_chunk",
            expected_failure_contains="not in source material",
            **base,
        )
        self.assertTrue(
            validate_report(invalid_chunk, report("randomized election timeouts", 999), 1).passed
        )

        # A valid report must fail the negative fixture's expectation.
        self.assertFalse(
            validate_report(fabricated, report("randomized election timeouts", 1), 1).passed
        )

    # ------------------------------------------------ fix iteration T063-T070

    def test_keyterms_are_concise_technical_terms(self):
        terms = _extract_keyterms(
            "How does ParadeDB combine BM25 and pgvector HNSW search with RRF fusion?",
            "Hybrid Retrieval",
            [
                "BM25 lexical scoring",
                "pgvector HNSW index",
                "reciprocal rank fusion (RRF)",
                "This whole rubric sentence must never become a keyterm because it "
                "describes the architecture and its tradeoffs at length",
            ],
        )
        for expected in ("ParadeDB", "BM25", "pgvector", "HNSW", "RRF"):
            self.assertIn(expected, terms)
        self.assertLessEqual(len(terms), 20)
        self.assertTrue(all(len(term.split()) <= 4 for term in terms))
        self.assertNotIn("reciprocal rank fusion (RRF)", terms)

    async def test_graph_redirect_budget_resets_per_question(self):
        from src.graph import nodes

        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_budget",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        off_topic = AnswerEvaluation(score=0, off_topic=True)
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_evaluate", new=AsyncMock(return_value=off_topic)),
        ):
            first = await run_graph(
                "sess_budget",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                answer="meow",
                chunks=[],
            )
            second = await run_graph(
                "sess_budget",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                answer="meow again",
                chunks=[],
            )
            advanced = await run_graph(
                "sess_budget", "advance", plan=plan.model_dump(), question_idx=0
            )
            third = await run_graph(
                "sess_budget",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=1,
                answer="meow",
                chunks=[],
            )

        self.assertEqual(first["response"]["status"], "REDIRECT")
        self.assertEqual(second["response"]["status"], "SKIP_QUESTION")
        self.assertEqual(advanced["response"]["status"], "NEXT_QUESTION_READY")
        self.assertEqual(advanced["redirect_count"], 0)
        # A fresh question gets a fresh redirect budget: the first off-topic
        # answer redirects instead of skipping because of the previous count.
        self.assertEqual(third["response"]["status"], "REDIRECT")
        self.assertEqual(third["redirect_count"], 1)

    async def test_graph_completes_terminally_after_last_question(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_done",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        last_idx = len(plan.questions) - 1
        with patch.object(settings, "db_path", self.db_path):
            done = await run_graph(
                "sess_done", "advance", plan=plan.model_dump(), question_idx=last_idx
            )
            late = await run_graph(
                "sess_done",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=len(plan.questions),
                answer="School.",
                chunks=[],
            )

        self.assertEqual(done["response"]["status"], "INTERVIEW_COMPLETE")
        self.assertTrue(done["completed"])
        # A late candidate turn cannot re-open the interview.
        self.assertEqual(late["response"]["status"], "INTERVIEW_COMPLETE")
        self.assertTrue(late["completed"])

    async def test_orchestrator_ignores_turns_after_completion(self):
        orch = InterviewOrchestrator(
            session_id="sess_done_orch",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch.push_frame = AsyncMock()
        orch._completed = True
        graph = AsyncMock()
        with patch("src.orchestrator.run_graph", new=graph):
            await orch._handle_answer("School.")

        graph.assert_not_called()
        orch.push_frame.assert_not_called()
        turns = self.conn.execute(
            "SELECT COUNT(*) FROM turns WHERE session_id = ?", ("sess_done_orch",)
        ).fetchone()[0]
        self.assertEqual(turns, 0)

    async def test_orchestrator_speaks_closing_line_once(self):
        orch = InterviewOrchestrator(
            session_id="sess_close",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        spoken: list[str] = []

        async def capture(frame, direction=FrameDirection.DOWNSTREAM):
            spoken.append(frame.text)

        orch.push_frame = capture
        graph = AsyncMock(
            return_value={
                "question_idx": 3,
                "response": {"status": "INTERVIEW_COMPLETE"},
            }
        )
        with patch("src.orchestrator.run_graph", new=graph):
            await orch._advance("Nice work.", {"score": 5, "off_topic": False})
            await orch._advance("Nice work.", {"score": 5, "off_topic": False})

        self.assertEqual(graph.await_count, 1)
        closing = [text for text in spoken if "last question" in text]
        self.assertEqual(len(closing), 1)

    async def test_barge_in_recorded_once_per_bot_utterance(self):
        orch = InterviewOrchestrator(
            session_id="sess_barge",
            plan=_sample_plan(),
            db_conn=self.conn,
            keyterms_sink=MagicMock(),
        )
        orch._task_manager = TaskManager()
        orch.push_frame = AsyncMock()
        orch._last_spoken = "A question."

        await orch.process_frame(BotStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.05)
        await orch.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.05)  # same bot utterance: deduped
        await orch.process_frame(BotStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await orch.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.05)  # bot is silent: ignored

        def kinds() -> list[str]:
            return [
                row[0]
                for row in self.conn.execute(
                    "SELECT kind FROM events WHERE session_id = ?", ("sess_barge",)
                ).fetchall()
            ]

        self.assertEqual(kinds().count("barge_in"), 1)
        self.assertEqual(kinds().count("transcript_interruption"), 1)

        # A new bot utterance may record its own barge-in.
        await orch.process_frame(BotStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        orch._last_barge_in = 0.0
        await orch.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.05)
        self.assertEqual(kinds().count("barge_in"), 2)

    async def test_compound_followup_is_rejected_and_retried_single_focus(self):
        from src.graph import nodes

        plan = _sample_plan(chunk_id=1)
        compound = (
            "How do you ensure zero-latency barge-in handling while maintaining "
            "a durable audit trail?"
        )
        self.assertFalse(nodes._valid_followup(compound))
        self.assertFalse(nodes._valid_followup("What is A? And what is B?"))
        self.assertTrue(
            nodes._valid_followup("How do you keep terms monotonic across elections?")
        )
        db.save_session_sync(
            self.conn,
            "sess_focus",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        evaluation = AnswerEvaluation(
            score=2,
            concepts_missing=["barge-in", "audit trail"],
            followup_draft=compound,
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_evaluate", new=AsyncMock(return_value=evaluation)),
            patch.object(
                nodes,
                "_llm_text",
                new=AsyncMock(return_value="How do you keep the audit trail durable?"),
            ) as retry,
        ):
            result = await run_graph(
                "sess_focus",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                answer="I cancel TTS when the candidate speaks.",
                chunks=[],
            )
        self.assertEqual(retry.await_count, 1)
        self.assertEqual(result["followup"], "How do you keep the audit trail durable?")
        self.assertEqual(result["response"]["status"], "ASK_FOLLOWUP")

        # If the retry is still compound, advance instead of speaking it.
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(nodes, "_groq_evaluate", new=AsyncMock(return_value=evaluation)),
            patch.object(nodes, "_llm_text", new=AsyncMock(return_value=compound)),
        ):
            result = await run_graph(
                "sess_focus",
                "evaluate",
                plan=plan.model_dump(),
                question_idx=0,
                answer="Second attempt.",
                chunks=[],
            )
        self.assertEqual(result["followup"], "")
        self.assertEqual(result["response"]["status"], "ADVANCE_READY")

    async def test_evaluator_groq_fast_path_skips_gemini(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_groq_grade",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        db.record_turn_sync(
            self.conn, "sess_groq_grade", 0, "candidate", "We use randomized election timeouts."
        )
        expected = EvaluationReport(
            session_id="placeholder",
            candidate_name="Arka",
            role_title="AI Systems Engineer",
            overall_score=4.5,
            hire_recommendation="STRONG_YES",
            executive_summary="Strong systems depth.",
            question_breakdown=[
                QuestionScore(
                    question_id="q1_raft_election",
                    topic="Raft Leader Election",
                    score=5,
                    evidence_quote="We use randomized election timeouts.",
                    grounded_chunk_id=1,
                    strengths=["Clear explanation"],
                    gaps=[],
                )
            ],
        )
        reports_dir = os.path.join(self.tmpdir.name, "reports_groq")
        groq_grade = AsyncMock(return_value=expected)
        with (
            patch.object(settings, "groq_api_key", "test-key"),
            patch("src.evaluator._groq_grade", new=groq_grade),
            patch("src.evaluator._get_genai_client") as gemini,
            patch.object(settings, "reports_dir", reports_dir),
        ):
            report = await evaluator.generate_final_report(
                self.conn, "sess_groq_grade", plan
            )

        self.assertIsNotNone(report)
        self.assertEqual(report.session_id, "sess_groq_grade")
        gemini.assert_not_called()
        grader_prompt = groq_grade.await_args.args[0]
        self.assertIn("STRONGEST candidate line", grader_prompt)

    async def test_evaluator_groq_timeout_degrades_quickly(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_timeout",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        db.record_turn_sync(
            self.conn, "sess_timeout", 0, "candidate", "We use randomized election timeouts."
        )

        async def slow_grade(_prompt):
            await asyncio.sleep(10)

        reports_dir = os.path.join(self.tmpdir.name, "reports_timeout")
        started = time.monotonic()
        with (
            patch.object(settings, "groq_api_key", "test-key"),
            patch.object(settings, "google_api_key", ""),
            patch("src.evaluator._groq_grade", new=slow_grade),
            patch.object(evaluator, "GRADER_GROQ_TIMEOUT_SECS", 0.05),
            patch.object(settings, "reports_dir", reports_dir),
        ):
            report = await evaluator.generate_final_report(self.conn, "sess_timeout", plan)
        elapsed = time.monotonic() - started

        self.assertIsNotNone(report)
        self.assertIn("Degraded", report.executive_summary)
        self.assertLess(elapsed, 2.0)

    async def test_interview_report_and_sessions_pages_render(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_ui",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        reports_dir = os.path.join(self.tmpdir.name, "reports_ui")
        os.makedirs(reports_dir, exist_ok=True)
        report = EvaluationReport(
            session_id="sess_ui",
            candidate_name="Arka",
            role_title="AI Systems Engineer",
            overall_score=4.0,
            hire_recommendation="YES",
            executive_summary="Solid systems work.",
            question_breakdown=[
                QuestionScore(
                    question_id="q1_raft_election",
                    topic="Raft Leader Election",
                    score=4,
                    evidence_quote="We use randomized election timeouts.",
                    grounded_chunk_id=1,
                    strengths=["Clear"],
                    gaps=[],
                )
            ],
        )
        with open(os.path.join(reports_dir, "sess_ui.json"), "w", encoding="utf-8") as f:
            f.write(report.model_dump_json())
        with open(os.path.join(reports_dir, "sess_ui.md"), "w", encoding="utf-8") as f:
            f.write("# Scorecard for sess_ui\n")

        with (
            patch.object(main, "db_conn", self.conn),
            patch.object(settings, "reports_dir", reports_dir),
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            for path, marker in (
                ("/interview/sess_ui", "Interview room"),
                ("/report/sess_ui", "Scorecard"),
                ("/sessions", "Sessions"),
            ):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 200)
                self.assertIn(marker, resp.text)
            setup = client.get("/setup")
            self.assertIn("/static/setup.js", setup.text)
            with open(
                os.path.join(os.path.dirname(main.__file__), "static", "setup.js"),
                encoding="utf-8",
            ) as f:
                self.assertIn("/interview/", f.read())
            markdown = client.get("/api/report/sess_ui/markdown")
            self.assertEqual(markdown.status_code, 200)
            self.assertIn("# Scorecard for sess_ui", markdown.text)
            self.assertEqual(client.get("/api/report/missing/markdown").status_code, 404)

    async def test_session_detail_and_incremental_turns(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_detail",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        db.record_turn_sync(self.conn, "sess_detail", 0, "bot", "Welcome.")
        db.record_turn_sync(self.conn, "sess_detail", 0, "candidate", "Thanks.")

        with (
            patch.object(main, "db_conn", self.conn),
            patch.object(settings, "reports_dir", os.path.join(self.tmpdir.name, "none")),
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            detail = client.get("/api/sessions/sess_detail").json()
            self.assertEqual(detail["candidate_name"], "Arka")
            self.assertEqual(detail["question_count"], len(plan.questions))
            self.assertFalse(detail["report_ready"])
            self.assertFalse(detail["active_call"])

            turns = client.get("/api/sessions/sess_detail/turns?after=0").json()
            self.assertEqual([t["speaker"] for t in turns], ["bot", "candidate"])
            later = client.get(
                f"/api/sessions/sess_detail/turns?after={turns[0]['turn_id']}"
            ).json()
            self.assertEqual([t["content"] for t in later], ["Thanks."])
            self.assertEqual(client.get("/api/sessions/missing").status_code, 404)

    async def test_ui_review_retry_and_shared_design_contracts(self):
        with (
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            setup = client.get("/setup").text
            self.assertIn('id="rubric-list"', setup)
            self.assertIn('id="start-interview"', setup)
            self.assertIn('id="prepare-another"', setup)
            self.assertIn("/static/app.css", setup)
            self.assertIn("/static/setup.js", setup)

            interview = client.get("/interview/sess_ui").text
            self.assertIn('id="retry"', interview)
            self.assertIn('id="progress"', interview)
            self.assertIn('id="speaking-line"', interview)

            report = client.get("/report/sess_ui").text
            self.assertIn('id="retry"', report)
            self.assertIn("download=", report)

            observe = client.get("/observe").text
            self.assertIn("/static/app.css", observe)
            self.assertIn("/static/observe.js", observe)
            self.assertIn('aria-current="page"', observe)
            self.assertNotIn("--bg: #0b0f14", observe)

    async def test_retry_replaces_same_session_call_and_sets_status(self):
        plan = _sample_plan(chunk_id=1)
        counter = iter(range(1, 10))

        class FakeConnection:
            def __init__(self, **_kwargs):
                self.pc_id = f"new-pc-{next(counter)}"

            async def initialize(self, **_kwargs):
                return None

            def get_answer(self):
                return {"sdp": "v=0", "type": "answer", "pc_id": self.pc_id}

            def event_handler(self, _name):
                return lambda fn: fn

        with (
            patch.dict(main.active_plans, {"sess_retry": plan}, clear=True),
            patch.object(main, "active_calls", {"old-pc": "sess_retry"}),
            patch.object(main, "pcs_map", {}),
            patch.object(main, "bot_done_events", {}),
            patch.object(main, "superseded_calls", set()),
            patch.object(main, "SmallWebRTCConnection", FakeConnection),
            patch.object(main, "run_interview_bot", new=AsyncMock()),
            patch.object(main.observability, "emit", new=AsyncMock()),
            patch.object(main.db, "set_session_status_sync") as set_status,
        ):
            first = await main._create_webrtc_session(
                {"sdp": "v=0", "type": "offer"}, BackgroundTasks(), "sess_retry"
            )
            second = await main._create_webrtc_session(
                {"sdp": "v=0", "type": "offer"}, BackgroundTasks(), "sess_retry"
            )
            self.assertTrue(first["sdp"])
            self.assertTrue(second["sdp"])
            self.assertIn("old-pc", main.superseded_calls)
            self.assertEqual(set_status.call_count, 2)
            set_status.assert_called_with(main.db_conn, "sess_retry", "in_progress")

    async def test_session_detail_reports_unavailable_scorecard(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn,
            "sess_no_turns",
            "Arka",
            "AI Systems Engineer",
            "text",
            plan.model_dump_json(),
        )
        self.conn.execute(
            "INSERT INTO events (session_id, kind, payload) VALUES (?, ?, '{}')",
            ("sess_no_turns", "call_closed"),
        )
        self.conn.commit()

        with (
            patch.object(main, "db_conn", self.conn),
            patch.object(settings, "reports_dir", os.path.join(self.tmpdir.name, "none")),
            patch("src.main.get_embedder", return_value=MagicMock()),
            TestClient(main.app) as client,
        ):
            detail = client.get("/api/sessions/sess_no_turns").json()
            self.assertTrue(detail["report_unavailable"])
            db.record_turn_sync(self.conn, "sess_no_turns", 0, "bot", "Welcome.")
            detail = client.get("/api/sessions/sess_no_turns").json()
            self.assertFalse(detail["report_unavailable"])


if __name__ == "__main__":
    unittest.main()
