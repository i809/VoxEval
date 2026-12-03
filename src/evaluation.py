"""Reusable validation logic for the offline grader evaluation harness."""

from typing import Any

from pydantic import BaseModel, Field

from src.schemas import EvaluationReport, InterviewPlan


class EvalCase(BaseModel):
    """One fixture: a transcript, source chunks, and expectations for the grader."""

    name: str
    plan: InterviewPlan
    turns: list[dict[str, Any]] = Field(default_factory=list)
    chunks: list[dict[str, Any]] = Field(default_factory=list)
    grader_behavior: str = "success"  # success | quota_fallback | all_models_down
    # | fabricated_evidence | invalid_chunk
    expect_degraded: bool = False
    expect_model_calls: int = 1
    min_overall_score: float = 0.0
    # Negative fixtures assert that the validator rejects an invalid report.
    expect_validation_failure: bool = False
    expected_failure_contains: str | None = None


class EvalResult(BaseModel):
    name: str
    passed: bool
    failures: list[str] = Field(default_factory=list)
    model_calls: int = 0
    overall_score: float | None = None


def validate_report(case: EvalCase, report: EvaluationReport, model_calls: int) -> EvalResult:
    """Check schema-derived invariants, citations, and expected grader behavior."""
    failures: list[str] = []

    if model_calls != case.expect_model_calls:
        failures.append(
            f"expected {case.expect_model_calls} grader call(s), got {model_calls}"
        )

    if case.expect_degraded:
        if "Degraded" not in report.executive_summary:
            failures.append("expected a degraded scorecard")
    elif "Degraded" in report.executive_summary:
        failures.append("unexpected degraded scorecard")

    if report.overall_score < case.min_overall_score:
        failures.append(
            f"overall score {report.overall_score} below minimum {case.min_overall_score}"
        )

    candidate_lines = [
        str(turn.get("content", ""))
        for turn in case.turns
        if turn.get("speaker") == "candidate"
    ]
    chunk_ids = {int(chunk["chunk_id"]) for chunk in case.chunks}

    for item in report.question_breakdown:
        if not 0 <= item.score <= 5:
            failures.append(f"{item.question_id}: score {item.score} out of range")
        if (
            not case.expect_degraded
            and item.evidence_quote != "No technical response provided"
            and not any(item.evidence_quote in line for line in candidate_lines)
        ):
            failures.append(
                f"{item.question_id}: evidence quote is not verbatim from a candidate turn"
            )
        if item.grounded_chunk_id not in chunk_ids:
            failures.append(
                f"{item.question_id}: grounded chunk {item.grounded_chunk_id} not in source material"
            )

    if case.expect_validation_failure:
        expected = case.expected_failure_contains
        caught = bool(failures) and (
            expected is None or any(expected in failure for failure in failures)
        )
        return EvalResult(
            name=case.name,
            passed=caught,
            failures=[] if caught else failures or ["validator accepted an invalid report"],
            model_calls=model_calls,
            overall_score=report.overall_score,
        )

    return EvalResult(
        name=case.name,
        passed=not failures,
        failures=failures,
        model_calls=model_calls,
        overall_score=report.overall_score,
    )
