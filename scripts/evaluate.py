"""Offline evaluation harness for the grader.

Runs fixture transcripts through `generate_final_report` with mocked model responses,
then validates schema, verbatim evidence, chunk citations, and fallback behavior.
No API keys required. Writes reports/eval_<timestamp>.json.
"""

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.genai.errors import APIError  # noqa: E402

from src import db  # noqa: E402
from src.config import settings  # noqa: E402
from src.evaluation import EvalCase, validate_report  # noqa: E402
from src.evaluator import generate_final_report  # noqa: E402
from src.schemas import EvaluationReport, QuestionScore  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "eval_cases.json"


def _mock_report(case: EvalCase) -> EvaluationReport:
    question = case.plan.questions[0]
    candidate_lines = [
        str(t["content"]) for t in case.turns if t.get("speaker") == "candidate"
    ]
    quote = "randomized election timeouts"
    if not any(quote in line for line in candidate_lines):
        quote = "No technical response provided"
    grounded_chunk_id = case.chunks[0]["chunk_id"]
    if case.grader_behavior == "fabricated_evidence":
        quote = "I invented a quote the candidate never said"
    elif case.grader_behavior == "invalid_chunk":
        grounded_chunk_id = 999999
    return EvaluationReport(
        session_id="eval",
        candidate_name=case.plan.candidate_name,
        role_title=case.plan.role_title,
        overall_score=5.0,
        hire_recommendation="STRONG_YES",
        executive_summary="Strong systems depth.",
        question_breakdown=[
            QuestionScore(
                question_id=question.question_id,
                topic=question.topic,
                score=5,
                evidence_quote=quote,
                grounded_chunk_id=grounded_chunk_id,
                strengths=["Clear explanation"],
                gaps=[],
            )
        ],
    )


def _mock_client(case: EvalCase):
    client = MagicMock()
    text = _mock_report(case).model_dump_json()
    success = SimpleNamespace(text=text)
    if case.grader_behavior == "all_models_down":
        client.aio.models.generate_content = AsyncMock(
            side_effect=APIError(503, {"error": {"message": "High demand"}})
        )
    elif case.grader_behavior == "quota_fallback":
        client.aio.models.generate_content = AsyncMock(
            side_effect=[APIError(429, {"error": {"message": "Quota exceeded"}}), success]
        )
    else:
        client.aio.models.generate_content = AsyncMock(return_value=success)
    return client


async def run_case(case: EvalCase, reports_dir: str, index: int) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        conn = db.get_db(os.path.join(tmp, f"eval_{index}.db"))
        db.init_schema(conn)
        session_id = f"eval_{index}"
        db.save_session_sync(
            conn,
            session_id,
            case.plan.candidate_name,
            case.plan.role_title,
            "eval://fixture",
            case.plan.model_dump_json(),
        )
        for chunk in case.chunks:
            conn.execute(
                "INSERT INTO chunks (chunk_id, session_id, source_file, content) VALUES (?, ?, ?, ?)",
                (chunk["chunk_id"], session_id, chunk["source_file"], chunk["content"]),
            )
        for turn in case.turns:
            conn.execute(
                "INSERT INTO turns (session_id, question_idx, speaker, content) VALUES (?, ?, ?, ?)",
                (
                    session_id,
                    turn["question_idx"],
                    turn["speaker"],
                    turn["content"],
                ),
            )
        conn.commit()

        client = _mock_client(case)
        with (
            patch("src.evaluator._get_genai_client", return_value=client),
            patch("src.evaluator.asyncio.sleep", new=AsyncMock()),
            patch.object(settings, "reports_dir", reports_dir),
        ):
            report = await generate_final_report(conn, session_id, case.plan)

        calls = client.aio.models.generate_content.call_count
        if report is None:
            result = validate_report(
                case,
                EvaluationReport(
                    session_id=session_id,
                    candidate_name=case.plan.candidate_name,
                    role_title=case.plan.role_title,
                    overall_score=0.0,
                    hire_recommendation="NO",
                    executive_summary="No report produced (expected degraded).",
                    question_breakdown=[],
                ),
                calls,
            )
            result.failures.append("generate_final_report returned None")
            result.passed = False
        else:
            result = validate_report(case, report, calls)
        conn.close()
        return result.model_dump()


async def main() -> None:
    cases = [EvalCase.model_validate(raw) for raw in json.loads(FIXTURES.read_text())]
    os.makedirs(settings.reports_dir, exist_ok=True)
    results = []
    for index, case in enumerate(cases):
        results.append(await run_case(case, settings.reports_dir, index))

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(settings.reports_dir, f"eval_{timestamp}.json")
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump({"results": results}, handle, indent=2)

    passed = sum(1 for result in results if result["passed"])
    print(f"Grader eval: {passed}/{len(results)} cases passed")
    for result in results:
        status = "PASS" if result["passed"] else "FAIL"
        print(f"  [{status}] {result['name']} (model calls: {result['model_calls']})")
        for failure in result["failures"]:
            print(f"         - {failure}")
    print(f"Details: {out_path}")
    if passed != len(results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
