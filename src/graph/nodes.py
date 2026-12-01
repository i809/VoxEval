"""Nodes of the LangGraph interview control plane.

Each node is deliberately short and LLM calls only happen on discrete turns (answer
evaluation, follow-up generation) — never in the real-time audio path.
"""

from langchain_google_genai import ChatGoogleGenerativeAI
from loguru import logger

from src import db
from src.config import settings
from src.schemas import AnswerEvaluation, InterviewPlan


def _load_plan(session_id: str) -> InterviewPlan | None:
    conn = db.get_db()
    try:
        raw = db.load_session_plan_json_sync(conn, session_id)
        return InterviewPlan.model_validate_json(raw) if raw else None
    except Exception as exc:
        logger.warning(f"Could not load plan for {session_id}: {exc}")
        return None
    finally:
        conn.close()


def _llm():
    if not settings.google_api_key:
        return None
    try:
        return ChatGoogleGenerativeAI(
            model=settings.planner_model,
            google_api_key=settings.google_api_key,
            temperature=0.2,
        )
    except Exception as exc:  # pragma: no cover - depends on external package
        logger.warning(f"LangGraph LLM init failed: {exc}")
        return None


def _heuristic_evaluation(answer: str, question) -> AnswerEvaluation:
    """Offline fallback: keyword overlap with the rubric's expected concepts."""
    lowered = answer.lower()
    concepts = getattr(question, "expected_concepts", []) if question else []
    covered = [c for c in concepts if any(token.lower() in lowered for token in c.split())]
    missing = [c for c in concepts if c not in covered]
    if len(answer.strip()) < 8:
        return AnswerEvaluation(score=0, off_topic=True, rationale="No substantive answer")
    score = round(5 * len(covered) / len(concepts)) if concepts else 3
    return AnswerEvaluation(
        concepts_covered=covered,
        concepts_missing=missing,
        score=max(0, min(5, score)),
        off_topic=False,
        rationale="Heuristic concept match (LLM unavailable)",
    )


def load_context(state: dict) -> dict:
    plan = _load_plan(state.get("session_id", ""))
    return {
        "plan": plan.model_dump() if plan else {},
        "profile": plan.profile.model_dump() if plan and plan.profile else {},
    }


def select_question(state: dict) -> dict:
    plan = _load_plan(state.get("session_id", ""))
    idx = state.get("question_idx", 0)
    if not plan or not plan.questions:
        return {"response": {"status": "NO_PLAN"}}
    question = plan.questions[min(idx, len(plan.questions) - 1)]
    return {
        "question_idx": idx,
        "response": {
            "status": "ASK_QUESTION",
            "question_number": f"{idx + 1} of {len(plan.questions)}",
            "question_id": question.question_id,
            "topic": question.topic,
            "core_question": question.core_question,
            "expected_concepts": question.expected_concepts,
            "opening_line": plan.opening_line if idx == 0 else "",
            "all_topics": [q.topic for q in plan.questions],
        },
    }


async def evaluate_answer(state: dict) -> dict:
    if state.get("phase") != "evaluate":
        return {}
    plan = _load_plan(state.get("session_id", ""))
    idx = state.get("question_idx", 0)
    question = plan.questions[min(idx, len(plan.questions) - 1)] if plan and plan.questions else None
    answer = (state.get("answer") or "").strip()

    evaluation = AnswerEvaluation(score=0, off_topic=True, rationale="No answer provided")
    if answer:
        llm = _llm()
        if llm is not None and question is not None:
            prompt = (
                "Score a spoken interview answer strictly against the expected concepts.\n"
                f"Topic: {question.topic}\n"
                f"Expected concepts: {', '.join(question.expected_concepts)}\n"
                f"Candidate answer: {answer}\n"
                "Mark off_topic=true if the answer is nonsense, unrelated, or non-technical. "
                "Return only the structured evaluation."
            )
            try:
                evaluation = await _structured_evaluate(llm, prompt, question, answer)
            except Exception as exc:
                logger.warning(f"LangGraph evaluation LLM failed: {exc}")
                evaluation = _heuristic_evaluation(answer, question)
        else:
            evaluation = _heuristic_evaluation(answer, question)

    return {
        "evaluation": evaluation.model_dump(),
        "transcript": [{"speaker": "candidate", "content": answer}],
    }


async def _structured_evaluate(llm, prompt: str, question, answer: str) -> AnswerEvaluation:
    result = await llm.with_structured_output(AnswerEvaluation).ainvoke(prompt)
    return result if isinstance(result, AnswerEvaluation) else AnswerEvaluation.model_validate(result)


async def generate_followup(state: dict) -> dict:
    if state.get("phase") != "evaluate":
        return {}
    evaluation = state.get("evaluation") or {}
    if evaluation.get("off_topic"):
        return {"followup": ""}
    missing = evaluation.get("concepts_missing") or []
    if not missing:
        return {"followup": ""}
    plan = _load_plan(state.get("session_id", ""))
    idx = state.get("question_idx", 0)
    question = plan.questions[min(idx, len(plan.questions) - 1)] if plan and plan.questions else None
    if question is None:
        return {"followup": ""}

    chunks = state.get("chunks") or []
    grounding = "\n".join(str(c.get("content", ""))[:400] for c in chunks[:3])
    answer = (state.get("answer") or "").strip()
    prompt = (
        "Ask exactly ONE short spoken follow-up question (max 2 sentences). "
        "Use the candidate's own words and the grounding material. Do not lecture or scold.\n"
        f"Topic: {question.topic}\n"
        f"Missing concepts: {', '.join(missing)}\n"
        f"Candidate answer: {answer}\n"
        f"Grounding: {grounding}\n"
        "Return only the question text."
    )
    llm = _llm()
    if llm is not None:
        try:
            response = await llm.ainvoke(prompt)
            content = getattr(response, "content", response)
            if isinstance(content, list):
                text = "".join(
                    part if isinstance(part, str) else str(part.get("text", ""))
                    for part in content
                ).strip()
            else:
                text = str(content).strip()
            if text:
                return {"followup": text}
        except Exception as exc:
            logger.warning(f"LangGraph follow-up LLM failed: {exc}")
    return {"followup": question.followup_probe}


def decide_transition(state: dict) -> dict:
    phase = state.get("phase", "")
    plan = _load_plan(state.get("session_id", ""))
    idx = state.get("question_idx", 0)
    total = len(plan.questions) if plan and plan.questions else 0

    if phase == "advance":
        next_idx = idx + 1
        if not plan or next_idx >= total:
            return {
                "decision": "conclude",
                "next_idx": next_idx,
                "response": {
                    "status": "INTERVIEW_COMPLETE",
                    "instruction": "Thank the candidate warmly in 2 sentences and say the report is being generated.",
                },
                "transcript": [{"speaker": "fsm_event", "content": "interview_complete"}],
            }
        next_q = plan.questions[next_idx]
        return {
            "decision": "advance",
            "next_idx": next_idx,
            "question_idx": next_idx,
            "response": {
                "status": "NEXT_QUESTION_READY",
                "question_number": f"{next_idx + 1} of {total}",
                "question_id": next_q.question_id,
                "topic": next_q.topic,
                "core_question": next_q.core_question,
                "expected_concepts": next_q.expected_concepts,
                "followup_probe": next_q.followup_probe,
            },
            "transcript": [
                {"speaker": "fsm_event", "content": f"{next_q.question_id} -> advanced"}
            ],
        }

    if phase == "redirect":
        count = state.get("redirect_count", 0) + 1
        topic = plan.questions[idx].topic if plan and idx < total else "the topic"
        if count >= 2:
            return {
                "redirect_count": count,
                "decision": "skip",
                "response": {
                    "status": "SKIP_QUESTION",
                    "instruction": f"Say a brief neutral bridge and move on from {topic} without lecturing.",
                },
            }
        return {
            "redirect_count": count,
            "decision": "redirect",
            "response": {
                "status": "REDIRECT",
                "instruction": (
                    f"Once, neutrally and without scolding, refocus on {topic}: "
                    f"'{plan.questions[idx].core_question if plan and idx < total else topic}'"
                ),
            },
        }

    if phase == "evaluate":
        evaluation = state.get("evaluation") or {}
        if evaluation.get("off_topic"):
            return decide_transition({**state, "phase": "redirect"})
        if evaluation.get("score", 0) >= 4 or not state.get("followup"):
            return {
                "decision": "advance_ready",
                "response": {
                    "status": "ADVANCE_READY",
                    "instruction": "Briefly acknowledge the answer, then call advance_question.",
                },
            }
        return {
            "decision": "followup",
            "response": {"status": "ASK_FOLLOWUP", "followup": state.get("followup", "")},
        }

    return select_question(state)


def route_phase(state: dict) -> str:
    phase = state.get("phase", "")
    if phase == "evaluate":
        return "evaluate_answer"
    if phase in {"advance", "redirect"}:
        return "decide_transition"
    return "select_question"


def route_after_decision(state: dict) -> str:
    if state.get("phase") == "advance" and state.get("decision") == "advance":
        return "select_question"
    return "__end__"
