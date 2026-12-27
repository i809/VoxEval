import asyncio
import os
import sqlite3

import httpx
from google import genai
from google.genai.errors import APIError
from loguru import logger

from src.config import settings
from src.db import _db_lock
from src.schemas import EvaluationReport, InterviewPlan, QuestionScore

# The report must never block the post-call path for minutes: every provider
# attempt is deadline-bounded, and the whole grading phase has one budget.
GRADER_GROQ_TIMEOUT_SECS = 20.0
GRADER_MODEL_TIMEOUT_SECS = 20.0
GRADER_TOTAL_BUDGET_SECS = 45.0


def _get_genai_client() -> genai.Client:
    if not settings.google_api_key:
        raise ValueError("GOOGLE_API_KEY is not configured in the environment or .env")
    return genai.Client(api_key=settings.google_api_key)


_REPORT_JSON_CONTRACT = (
    "Return only a JSON object with keys: session_id (string), candidate_name (string), "
    "role_title (string), overall_score (number 0-5), hire_recommendation (one of "
    "STRONG_YES, YES, LEAN_NO, NO), executive_summary (string), question_breakdown "
    "(list of objects with question_id, topic, score (integer 0-5), evidence_quote, "
    "grounded_chunk_id (integer), strengths (list of strings), gaps (list of strings))."
)


async def _groq_grade(prompt: str) -> EvaluationReport:
    """Fast JSON-mode grader on Groq; validated before it is trusted."""
    body = {
        "model": settings.groq_model,
        "messages": [
            {"role": "user", "content": f"{prompt}\n\n{_REPORT_JSON_CONTRACT}"}
        ],
        "temperature": 0.2,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
    }
    async with httpx.AsyncClient(timeout=GRADER_GROQ_TIMEOUT_SECS) as client:
        resp = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
    return EvaluationReport.model_validate_json(content)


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
2. Every `evidence_quote` MUST be an exact verbatim substring from a CANDIDATE line in the transcript above (or "No technical response provided" if unanswered). Choose the STRONGEST candidate line that supports that question's score and strengths: when a substantive attempt exists, never cite a later "I'm not sure" / "I don't know" line as the evidence.
3. Cite the valid integer `grounded_chunk_id` from the source chunks above.
"""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + GRADER_TOTAL_BUDGET_SECS

    def remaining() -> float:
        return deadline - loop.time()

    report: EvaluationReport | None = None

    # Fast path first: Groq JSON mode measured much faster than Gemini here.
    if settings.groq_api_key and remaining() > 0:
        try:
            report = await asyncio.wait_for(
                _groq_grade(prompt),
                timeout=min(GRADER_GROQ_TIMEOUT_SECS, remaining()),
            )
            report.session_id = session_id
            logger.info(f"[{session_id}] Grader fast path (Groq) succeeded.")
        except Exception as exc:
            logger.warning(f"Groq grader failed ({exc}); trying Gemini.")
            report = None

    if report is None and settings.google_api_key:
        client = _get_genai_client()
        for model_name in (settings.grader_model, settings.grader_fallback_model):
            for attempt in range(2):
                budget = remaining()
                if budget <= 0:
                    break
                try:
                    resp = await asyncio.wait_for(
                        client.aio.models.generate_content(
                            model=model_name,
                            contents=prompt,
                            config={
                                "response_mime_type": "application/json",
                                "response_schema": EvaluationReport,
                            },
                        ),
                        timeout=min(GRADER_MODEL_TIMEOUT_SECS, budget),
                    )
                    report = EvaluationReport.model_validate_json(resp.text)
                    report.session_id = session_id
                    break
                except TimeoutError:
                    logger.warning(
                        f"Grader model {model_name} hit its deadline; trying next model."
                    )
                    break
                except APIError as exc:
                    # 429 falls through to the next model; 5xx gets one short retry
                    # only while the overall budget allows it.
                    transient = exc.code in (500, 502, 503, 504)
                    if transient and attempt == 0 and remaining() > 2:
                        logger.warning(
                            f"Grader model {model_name} returned {exc.code}; retrying once."
                        )
                        await asyncio.sleep(1)
                        continue
                    logger.warning(
                        f"Grader model {model_name} failed ({exc}); trying next model."
                    )
                    break
                except Exception as exc:
                    logger.warning(
                        f"Grader model {model_name} returned an invalid report ({exc}); "
                        "trying next model."
                    )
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
