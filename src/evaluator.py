import asyncio
import os
import sqlite3
from google import genai
from google.genai.errors import APIError
from loguru import logger

from src.config import settings
from src.db import _db_lock
from src.schemas import EvaluationReport, InterviewPlan, QuestionScore


def _get_genai_client() -> genai.Client:
    if not settings.google_api_key:
        raise ValueError("GOOGLE_API_KEY is not configured in the environment or .env")
    return genai.Client(api_key=settings.google_api_key)


def _load_grading_context_sync(
    db_conn: sqlite3.Connection, session_id: str
) -> tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]:
    with _db_lock:
        rows = db_conn.execute(
            "SELECT question_idx, speaker, content FROM turns WHERE session_id = ? ORDER BY turn_id ASC",
            (session_id,),
        ).fetchall()
        chunk_rows = db_conn.execute(
            "SELECT chunk_id, source_file, content FROM chunks WHERE session_id = ? LIMIT 30",
            (session_id,),
        ).fetchall()
    return rows, chunk_rows


def _mark_session_completed_sync(db_conn: sqlite3.Connection, session_id: str) -> None:
    with _db_lock:
        db_conn.execute(
            "UPDATE sessions SET status = 'completed' WHERE session_id = ?",
            (session_id,),
        )
        db_conn.commit()


def _build_degraded_report(
    session_id: str,
    plan: InterviewPlan,
    rows: list[tuple[int, str, str]],
) -> EvaluationReport:
    """Build a deterministic scorecard when both grader models are unavailable.

    FSM events recorded by `advance_question` carry the outcome chosen by the live
    interviewer, so they provide a usable (if coarse) signal without another API call.
    """
    outcomes: dict[str, tuple[int, str]] = {}
    for _q_idx, speaker, content in rows:
        if speaker != "fsm_event" or " -> " not in content:
            continue
        question_id, remainder = content.split(" -> ", 1)
        outcome = remainder.split(":", 1)[0].strip()
        note = remainder.split(":", 1)[1].strip() if ":" in remainder else ""
        score = {"strong_pass": 5, "partial_pass": 3, "gap_confirmed": 1}.get(outcome, 2)
        outcomes[question_id] = (score, note)

    breakdown: list[QuestionScore] = []
    for question in plan.questions:
        score, note = outcomes.get(question.question_id, (0, "No technical response provided"))
        breakdown.append(
            QuestionScore(
                question_id=question.question_id,
                topic=question.topic,
                score=score,
                evidence_quote=note or "No technical response provided",
                grounded_chunk_id=question.source_chunk_id,
                strengths=[note] if score >= 3 else [],
                gaps=[] if score >= 3 else [note or "No substantive answer recorded"],
            )
        )

    overall = sum(item.score for item in breakdown) / len(breakdown) if breakdown else 0.0
    if overall >= 4.0:
        recommendation = "YES"
    elif overall >= 2.5:
        recommendation = "LEAN_NO"
    else:
        recommendation = "NO"

    return EvaluationReport(
        session_id=session_id,
        candidate_name=plan.candidate_name,
        role_title=plan.role_title,
        overall_score=overall,
        hire_recommendation=recommendation,  # type: ignore[arg-type]
        executive_summary=(
            "Degraded scorecard generated locally because the grader API was unavailable. "
            "Scores are derived from recorded interview FSM outcomes and should be reviewed "
            "against the verbatim transcript before any hiring decision."
        ),
        question_breakdown=breakdown,
    )


async def generate_final_report(
    db_conn: sqlite3.Connection,
    session_id: str,
    plan: InterviewPlan,
) -> EvaluationReport | None:
    """Evaluate recorded interview turns against the rubric and emit JSON + Markdown scorecards."""
    rows, chunk_rows = await asyncio.to_thread(_load_grading_context_sync, db_conn, session_id)

    if not rows:
        logger.warning(f"[{session_id}] No transcript turns recorded; skipping evaluation.")
        return None

    transcript_text = "\n".join(
        f"[Q{q_idx + 1} | {speaker.upper()}]: {content}" for q_idx, speaker, content in rows
    )
    grounding_corpus = "\n\n".join(
        f"[chunk_id={cid} | {src}]\n{content}" for cid, src, content in chunk_rows
    )

    prompt = f"""You are a calibrated hiring committee evaluator scoring a technical interview.

INTERVIEW PLAN & RUBRIC:
{plan.model_dump_json(indent=2)}

GROUNDING SOURCE CHUNKS:
{grounding_corpus}

VERBATIM INTERVIEW TRANSCRIPT & FSM EVENTS:
{transcript_text}

SCORING RULES:
1. Score each question from 0 to 5 strictly against `expected_concepts`.
2. Every `evidence_quote` MUST be an exact verbatim substring from a CANDIDATE line in the transcript above (or "No technical response provided" if unanswered).
3. Cite the valid integer `grounded_chunk_id` from the source chunks above.
"""

    client = _get_genai_client()
    report: EvaluationReport | None = None
    for model_name in (settings.grader_model, settings.grader_fallback_model):
        for attempt in range(3):
            try:
                resp = await client.aio.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config={
                        "response_mime_type": "application/json",
                        "response_schema": EvaluationReport,
                    },
                )
                report = EvaluationReport.model_validate_json(resp.text)
                report.session_id = session_id
                break
            except APIError as exc:
                # 429 is handled by immediate model fallback (per the design); 5xx is transient.
                transient = exc.code in (500, 502, 503, 504)
                if transient and attempt < 2:
                    delay = 2 ** attempt
                    logger.warning(
                        f"Grader model {model_name} returned {exc.code}; retrying in {delay}s "
                        f"(attempt {attempt + 1}/3)."
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.warning(f"Grader model {model_name} failed ({exc}); trying next model.")
                break
        if report is not None:
            break

    if report is None:
        logger.warning(
            f"[{session_id}] All grader models unavailable; emitting a degraded local scorecard."
        )
        report = _build_degraded_report(session_id, plan, rows)

    os.makedirs(settings.reports_dir, exist_ok=True)
    json_path = os.path.join(settings.reports_dir, f"{session_id}.json")
    md_path = os.path.join(settings.reports_dir, f"{session_id}.md")

    with open(json_path, "w", encoding="utf-8") as f:
        f.write(report.model_dump_json(indent=2))

    md_lines = [
        f"# Technical Interview Scorecard — {report.candidate_name}",
        f"- **Role:** {report.role_title}",
        f"- **Session ID:** `{report.session_id}`",
        f"- **Overall Score:** **{report.overall_score:.1f} / 5.0** (`{report.hire_recommendation}`)",
        "",
        "## Executive Summary",
        report.executive_summary,
        "",
        "## Question-by-Question Breakdown",
    ]
    for q in report.question_breakdown:
        md_lines.extend([
            f"### {q.topic} (`{q.question_id}`) — {q.score}/5",
            f"- **Verbatim Evidence:** *\"{q.evidence_quote}\"*",
            f"- **Grounded Source Chunk:** `chunk_id={q.grounded_chunk_id}`",
            f"- **Strengths:** {', '.join(q.strengths) or 'None noted'}",
            f"- **Gaps:** {', '.join(q.gaps) or 'None noted'}",
            "",
        ])

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines))

    await asyncio.to_thread(_mark_session_completed_sync, db_conn, session_id)
    logger.info(f"[{session_id}] Scorecard saved to {md_path}")
    return report
