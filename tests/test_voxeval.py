import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from google.genai.errors import APIError
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService

from src import bot, db, evaluator, main, preflight
from src.config import settings
from src.graph.build import run_graph
from src.langfuse_utils import get_client, tracing_enabled
from src.schemas import EvaluationReport, InterviewPlan, InterviewQuestion, QuestionScore
from src.transcriber import VADTurnTranscriber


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


class TestVoxEval(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.conn = db.get_db(self.db_path)
        db.init_schema(self.conn)
        # Tests must never emit traces to a real Langfuse project.
        self.tracing_patch = patch.object(settings, "enable_tracing", False)
        self.tracing_patch.start()

    def tearDown(self):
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

    async def test_transcriber_preroll_and_noise_filter(self):
        state_ref = {"current_q_idx": 1}
        transcriber = VADTurnTranscriber("sess_asr", self.conn, state_ref)
        transcriber.groq = MagicMock()
        transcriber.groq.audio.transcriptions.create = AsyncMock(
            return_value="We use randomized timeouts to avoid split votes."
        )

        pipeline = Pipeline([transcriber])
        task = PipelineTask(pipeline)
        runner = PipelineRunner()

        # 20ms of 16kHz 16-bit mono = 640 bytes
        chunk_20ms = b"\x01\x00" * 320

        frames_to_send = [
            # 1. Short noise click (< 0.4s) should NOT invoke Groq
            VADUserStartedSpeakingFrame(),
            *[InputAudioRawFrame(audio=chunk_20ms, sample_rate=16000, num_channels=1) for _ in range(5)],
            VADUserStoppedSpeakingFrame(),
            # 2. Pre-roll (100ms) + 0.5s speech should invoke Groq with combined audio
            *[InputAudioRawFrame(audio=chunk_20ms, sample_rate=16000, num_channels=1) for _ in range(5)],
            VADUserStartedSpeakingFrame(),
            *[InputAudioRawFrame(audio=chunk_20ms, sample_rate=16000, num_channels=1) for _ in range(25)],
            VADUserStoppedSpeakingFrame(),
            EndFrame(),
        ]

        async def feed_frames():
            await asyncio.sleep(0.05)
            await task.queue_frames(frames_to_send)

        await asyncio.gather(runner.run(task), feed_frames())
        await transcriber.flush()

        transcriber.groq.audio.transcriptions.create.assert_called_once()
        rows = self.conn.execute(
            "SELECT question_idx, speaker, content FROM turns WHERE session_id = ?",
            ("sess_asr",),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], 1)
        self.assertEqual(rows[0][1], "candidate")
        self.assertIn("randomized timeouts", rows[0][2])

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

    async def test_bot_pipeline_construction_and_tools(self):
        plan = _sample_plan(chunk_id=1)
        vec = [0.0] * 384
        vec[0] = 1.0
        with patch("src.db.embed_texts_sync", return_value=[vec]):
            db.store_indexed_chunks_sync(
                self.conn,
                "sess_bot",
                [("raft.md", "[raft.md]\nRaft uses randomized election timeouts.")],
                [vec],
            )

        registered_tools: dict = {}
        orig_register = GeminiLiveLLMService.register_function

        def spy_register(self_llm, function_name, handler, **kwargs):
            registered_tools[function_name] = handler
            return orig_register(self_llm, function_name, handler, **kwargs)

        fake_runner_instance = MagicMock()
        fake_runner_instance.run = AsyncMock()
        mock_webrtc_conn = MagicMock()
        mock_webrtc_conn.event_handler.return_value = lambda fn: fn

        with (
            patch.object(settings, "google_api_key", "test-key"),
            patch.object(GeminiLiveLLMService, "register_function", spy_register),
            patch("src.bot.PipelineRunner", return_value=fake_runner_instance),
            patch("src.db.embed_texts_sync", return_value=[vec]),
        ):
            await bot.run_interview_bot(mock_webrtc_conn, "sess_bot", plan, self.conn)

            self.assertIn("search_codebase", registered_tools)
            self.assertIn("advance_question", registered_tools)

            search_cb = AsyncMock()
            await registered_tools["search_codebase"](
                SimpleNamespace(arguments={"query": "randomized election"}, result_callback=search_cb)
            )
            search_result = search_cb.call_args.args[0]
            self.assertEqual(len(search_result["matches"]), 1)
            self.assertIn("Raft", search_result["matches"][0]["content"])

            adv_cb = AsyncMock()
            for q in plan.questions:
                await registered_tools["advance_question"](
                    SimpleNamespace(
                        arguments={
                            "completed_question_id": q.question_id,
                            "outcome": "strong_pass",
                            "summary_note": "Covered core concepts.",
                        },
                        result_callback=adv_cb,
                    )
                )

            self.assertEqual(adv_cb.call_args_list[0].args[0]["status"], "NEXT_QUESTION_READY")
            self.assertEqual(adv_cb.call_args_list[-1].args[0]["status"], "INTERVIEW_COMPLETE")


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

    async def test_graph_off_topic_redirect_and_grounded_followup(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_graph", "Arka", "AI Systems Engineer", "raw text", plan.model_dump_json()
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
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


    async def test_graph_waits_for_followup_answer_before_advance(self):
        plan = _sample_plan(chunk_id=1)
        db.save_session_sync(
            self.conn, "sess_pacing", "Arka", "AI Systems Engineer", "text", plan.model_dump_json()
        )
        with (
            patch.object(settings, "db_path", self.db_path),
            patch.object(settings, "google_api_key", ""),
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


if __name__ == "__main__":
    unittest.main()
