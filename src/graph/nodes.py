"""Nodes of the LangGraph interview control plane.

Each node is deliberately short and LLM calls only happen on discrete turns (answer
evaluation, follow-up generation) — never in the real-time audio path.
"""

import asyncio
import json
import re
import time

import httpx
from langchain_google_genai import ChatGoogleGenerativeAI
from loguru import logger

from src import db
from src.config import settings
from src.schemas import AnswerEvaluation, InterviewPlan

# Interactive-path LLM deadlines are safety bounds only (normal calls return
# in seconds). Evaluation and its follow-up draft arrive in ONE structured
# call; the heuristic evaluation and templated follow-up remain as fallbacks
# when the LLM times out or errors (max_retries=1, see _llm).
EVAL_LLM_TIMEOUT_SECS = 6.0
FOLLOWUP_LLM_TIMEOUT_SECS = 6.0

# One rule block shared by every place that drafts a follow-up, so the
# evaluation fast path, the Gemini path and the retry cannot drift apart.
FOLLOWUP_RULES = (
    "Follow-up rules: ask exactly ONE question (one question mark) about exactly ONE "
    "missing concept, at most 25 words. No compound asks (no 'and also', 'while', "
    "'as well as'), no preamble, no lecturing; it must be answerable from the "
    "candidate's own experience."
)
_COMPOUND_FOLLOWUP_RE = re.compile(
    r"\b(?:and|also|while|plus|additionally|as well as)\b[^?]*\?", re.I
)


def _clean_followup(text) -> str:
    return " ".join(str(text or "").split()).strip(" \t\"'")


def _valid_followup(text: str) -> bool:
    """True only for one short, single-focus question."""
    text = _clean_followup(text)
    if not text or len(text.split()) > 25:
        return False
    if text.count("?") != 1 or not text.endswith("?"):
        return False
    return _COMPOUND_FOLLOWUP_RE.search(text) is None


def _load_plan(state: dict) -> InterviewPlan | None:
    """Prefer the plan supplied by the caller; fall back to the session row."""
    supplied = state.get("plan")
    if supplied:
        try:
            return InterviewPlan.model_validate(supplied)
        except Exception as exc:
            logger.warning(f"Invalid supplied plan: {exc}")
    session_id = state.get("session_id", "")
    conn = db.get_db()
    try:
        raw = db.load_session_plan_json_sync(conn, session_id)
        return InterviewPlan.model_validate_json(raw) if raw else None
    except Exception as exc:
        logger.warning(f"Could not load plan for {session_id}: {exc}")
        return None
    finally:
        conn.close()


_LLM_CACHE: dict[tuple[str, str], ChatGoogleGenerativeAI] = {}


def _llm():
    if not settings.google_api_key:
        return None
    key = (settings.planner_model, settings.google_api_key)
    cached = _LLM_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        llm = ChatGoogleGenerativeAI(
            model=settings.planner_model,
            google_api_key=settings.google_api_key,
            temperature=0.2,
            # Structured evaluation + one follow-up draft needs few tokens;
            # capping stops a rambling completion from stalling the turn.
            max_output_tokens=256,
            # Interactive path: one retry at most. The default (6) turns a 503
            # spike into a ~10 s stall; the heuristic/template fallbacks in
            # evaluate_answer/generate_followup engage instead.
            max_retries=1,
        )
    except Exception as exc:  # pragma: no cover - depends on external package
        logger.warning(f"LangGraph LLM init failed: {exc}")
        return None
    _LLM_CACHE[key] = llm
    return llm


_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP_LOOP: asyncio.AbstractEventLoop | None = None


def _http_client() -> httpx.AsyncClient:
    """One shared client per event loop (tests run fresh loops per case)."""
    global _HTTP_CLIENT, _HTTP_LOOP
    loop = asyncio.get_running_loop()
    if _HTTP_CLIENT is None or _HTTP_LOOP is not loop:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=30.0)
        _HTTP_LOOP = loop
    return _HTTP_CLIENT


async def _groq_chat(prompt: str, *, json_mode: bool = False) -> str:
    """One Groq chat completion. Raises on transport/HTTP failure (caller falls back)."""
    body: dict = {
        "model": settings.groq_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 256,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    resp = await _http_client().post(
        "https://api.groq.com/openai/v1/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {settings.groq_api_key}"},
    )
    resp.raise_for_status()
    return str(resp.json()["choices"][0]["message"]["content"] or "")


async def _groq_evaluate(question, answer: str) -> AnswerEvaluation:
    """Structured evaluation via Groq (JSON mode + pydantic validation)."""
    prompt = (
        "Score a spoken interview answer strictly against the expected concepts.\n"
        f"Topic: {question.topic}\n"
        f"Expected concepts: {', '.join(question.expected_concepts)}\n"
        f"Candidate answer: {answer}\n"
        "Mark off_topic=true if the answer is nonsense, unrelated, or non-technical. "
        "Also draft followup_draft: only when the answer is on-topic, scores below 4, "
        "and concepts are missing, write exactly ONE spoken follow-up question about "
        "the single most important missing concept. "
        f"{FOLLOWUP_RULES} "
        "Paraphrase the candidate's main point in your own words; never quote the "
        "transcript verbatim, as it may contain recognition errors. Otherwise set "
        "followup_draft to \"\".\n"
        "Return only a JSON object with keys: score (integer 0-5), off_topic (bool), "
        "concepts_covered (list of strings), concepts_missing (list of strings), "
        "rationale (string), followup_draft (string)."
    )
    raw = await _groq_chat(prompt, json_mode=True)
    return AnswerEvaluation.model_validate(json.loads(raw))


def load_context(state: dict) -> dict:
    plan = _load_plan(state)
    return {
        "plan": plan.model_dump() if plan else {},
        "profile": plan.profile.model_dump() if plan and plan.profile else {},
    }


def select_question(state: dict) -> dict:
    plan = _load_plan(state)
    idx = state.get("question_idx", 0)
    if not plan or not plan.questions:
        return {"response": {"status": "NO_PLAN"}}
    question = plan.questions[min(idx, len(plan.questions) - 1)]
    return {
        "question_idx": idx,
        # Each question gets its own redirect budget.
        "redirect_count": 0,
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
    if state.get("phase") != "evaluate" or state.get("completed"):
        return {}
    plan = _load_plan(state)
    idx = state.get("question_idx", 0)
    question = plan.questions[min(idx, len(plan.questions) - 1)] if plan and plan.questions else None
    answer = (state.get("answer") or "").strip()

    evaluation = AnswerEvaluation(score=0, off_topic=True, rationale="No answer provided")
    if answer:
        evaluation = None
        # Fast path first (Groq): measured ~4x lower TTFT than the Gemini
        # interactive path on this machine. Any failure falls through.
        if settings.groq_api_key and question is not None:
            started = time.perf_counter()
            try:
                evaluation = await asyncio.wait_for(
                    _groq_evaluate(question, answer),
                    timeout=EVAL_LLM_TIMEOUT_SECS,
                )
                logger.info(
                    f"evaluate groq_ms={(time.perf_counter() - started) * 1000:.0f} "
                    f"score={evaluation.score}"
                )
            except Exception as exc:
                logger.warning(f"Groq evaluation failed ({exc}); trying Gemini")
                evaluation = None
        if evaluation is None:
            llm = _llm()
            if llm is not None and question is not None:
                prompt = (
                    "Score a spoken interview answer strictly against the expected concepts.\n"
                    f"Topic: {question.topic}\n"
                    f"Expected concepts: {', '.join(question.expected_concepts)}\n"
                    f"Candidate answer: {answer}\n"
                    "Mark off_topic=true if the answer is nonsense, unrelated, or non-technical. "
                    "Also draft followup_draft: only when the answer is on-topic, scores below 4, "
                    "and concepts are missing, write exactly ONE spoken follow-up question about "
                    "the single most important missing concept. "
                    f"{FOLLOWUP_RULES} "
                    "Paraphrase the candidate's main point in your own words; never quote the "
                    "transcript verbatim, as it may contain recognition errors. Otherwise leave "
                    "followup_draft empty. Return only the structured evaluation."
                )
                started = time.perf_counter()
                try:
                    evaluation = await asyncio.wait_for(
                        _structured_evaluate(llm, prompt, question, answer),
                        timeout=EVAL_LLM_TIMEOUT_SECS,
                    )
                    logger.info(
                        f"evaluate llm_ms={(time.perf_counter() - started) * 1000:.0f} "
                        f"score={evaluation.score}"
                    )
                except TimeoutError:
                    logger.info(
                        f"evaluate llm_ms={(time.perf_counter() - started) * 1000:.0f} deadline hit; "
                        "degraded (no LLM evaluation)"
                    )
                except Exception as exc:
                    logger.warning(f"LangGraph evaluation LLM failed: {exc}")
        if evaluation is None:
            # No provider produced an evaluation. Never invent a score: the
            # orchestrator asks the candidate to repeat instead.
            evaluation = AnswerEvaluation(
                score=0,
                off_topic=False,
                degraded=True,
                rationale="degraded: no LLM evaluation available",
            )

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
    # No probe when the answer already suffices or a probe was just answered.
    if state.get("awaiting_followup") or evaluation.get("score", 0) >= 4:
        return {"followup": ""}
    if evaluation.get("off_topic"):
        return {"followup": ""}
    missing = evaluation.get("concepts_missing") or []
    if not missing:
        return {"followup": ""}
    plan = _load_plan(state)
    idx = state.get("question_idx", 0)
    question = plan.questions[min(idx, len(plan.questions) - 1)] if plan and plan.questions else None
    if question is None:
        return {"followup": ""}

    # Fast path: the evaluation call already drafted this follow-up, so the
    # common case costs one LLM round-trip per turn, not two.
    draft = _clean_followup(evaluation.get("followup_draft"))
    if draft and _valid_followup(draft):
        return {"followup": draft}

    chunks = state.get("chunks") or []
    grounding = "\n".join(str(c.get("content", ""))[:400] for c in chunks[:3])
    answer = (state.get("answer") or "").strip()
    last_sentence = answer.rstrip(".!?").split(". ")[-1].strip() if answer else ""
    # Retry once, narrowed to the single most important missing concept.
    prompt = (
        "In English only, ask exactly ONE spoken follow-up question about this one "
        f"missing concept: {missing[0]}. {FOLLOWUP_RULES} "
        "Paraphrase the candidate's main point in your own words so the question "
        "clearly follows what they said; do NOT quote the transcript verbatim, as it "
        "may contain recognition errors. Be specific and practical; never lecture, "
        "scold, or change topic. Return only the question text.\n"
        f"Topic: {question.topic}\n"
        f"Missing concept: {missing[0]}\n"
        f"Candidate's last sentence: {last_sentence}\n"
        f"Candidate answer: {answer}\n"
        f"Grounding from their material: {grounding}\n"
    )
    text = _clean_followup(await _llm_text(prompt, FOLLOWUP_LLM_TIMEOUT_SECS))
    if _valid_followup(text):
        return {"followup": text}
    # Better to advance than to speak a compound or multi-question probe.
    return {"followup": ""}


async def _llm_text(prompt: str, timeout: float) -> str:
    """Plain-text completion with the Groq → Gemini chain; '' when both fail."""
    if settings.groq_api_key:
        started = time.perf_counter()
        try:
            text = (
                await asyncio.wait_for(_groq_chat(prompt), timeout=timeout)
            ).strip()
            logger.info(f"llm_text groq_ms={(time.perf_counter() - started) * 1000:.0f}")
            if text:
                return text
        except Exception as exc:
            logger.warning(f"Groq text call failed ({exc}); trying Gemini")
    llm = _llm()
    if llm is not None:
        started = time.perf_counter()
        try:
            response = await asyncio.wait_for(llm.ainvoke(prompt), timeout=timeout)
            logger.info(f"llm_text llm_ms={(time.perf_counter() - started) * 1000:.0f}")
            content = getattr(response, "content", response)
            if isinstance(content, list):
                return "".join(
                    part if isinstance(part, str) else str(part.get("text", ""))
                    for part in content
                ).strip()
            return str(content).strip()
        except Exception as exc:
            logger.warning(f"LangGraph text LLM failed: {exc}")
    return ""


_META_PROMPTS = {
    "clarify": (
        "During a spoken technical interview the candidate asked for clarification: \"{text}\"\n"
        "Current question: {question}\n"
        "Reply in ONE or TWO short spoken sentences: explain the key term or idea in plain "
        "words (expand every acronym), then gently re-ask the question. Never read code "
        "identifiers raw and never lecture."
    ),
    "dont_know": (
        "During a spoken technical interview the candidate said they don't know: \"{text}\"\n"
        "Current question: {question}\n"
        "Reply in ONE or TWO short spoken sentences: give one small concrete hint toward "
        "the answer, invite them to think out loud, and offer to move on. Never repeat the "
        "question verbatim."
    ),
}


async def answer_meta(state: dict) -> dict:
    """Answer a candidate's clarification / 'I don't know' conversationally."""
    if state.get("phase") != "meta":
        return {}
    intent = state.get("meta_intent") or "clarify"
    text = (state.get("answer") or "").strip()
    plan = _load_plan(state)
    idx = state.get("question_idx", 0)
    question = (
        plan.questions[min(idx, len(plan.questions) - 1)].core_question
        if plan and plan.questions
        else ""
    )
    prompt = _META_PROMPTS.get(intent, _META_PROMPTS["clarify"]).format(
        text=text[:400], question=question
    )
    reply = await _llm_text(prompt, timeout=EVAL_LLM_TIMEOUT_SECS)
    if not reply:
        reply = (
            f"Good question. Let me rephrase: {question}"
            if question
            else "Good question. Could you say a bit more?"
        )
    return {"response": {"status": "META_ANSWER", "text": reply}}


def decide_transition(state: dict) -> dict:
    phase = state.get("phase", "")
    plan = _load_plan(state)
    idx = state.get("question_idx", 0)
    total = len(plan.questions) if plan and plan.questions else 0

    # Terminal state: once the interview is complete, no later turn may
    # evaluate an answer or speak a second closing line.
    if state.get("completed"):
        return {}

    if phase == "advance":
        next_idx = idx + 1
        if not plan or next_idx >= total:
            return {
                "decision": "conclude",
                "next_idx": next_idx,
                "question_idx": next_idx,
                "completed": True,
                "response": {
                    "status": "INTERVIEW_COMPLETE",
                    "instruction": "Thank the candidate warmly in 2 sentences and say the report is being generated.",
                },
            }
        next_q = plan.questions[next_idx]
        return {
            "decision": "advance",
            "next_idx": next_idx,
            "question_idx": next_idx,
            # A new question starts with a fresh redirect budget.
            "redirect_count": 0,
            "response": {
                "status": "NEXT_QUESTION_READY",
                "question_number": f"{next_idx + 1} of {total}",
                "question_id": next_q.question_id,
                "topic": next_q.topic,
                "core_question": next_q.core_question,
                "expected_concepts": next_q.expected_concepts,
                "followup_probe": next_q.followup_probe,
            },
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
        if evaluation.get("degraded"):
            # No LLM evaluation: never score the candidate on a guess.
            return {
                "decision": "repeat",
                "response": {
                    "status": "ASK_REPEAT",
                    "instruction": "Ask the candidate to repeat, without advancing.",
                },
            }
        if evaluation.get("off_topic"):
            return decide_transition({**state, "phase": "redirect"})

        # A follow-up answer is terminal for this question — never ask a second probe.
        if state.get("awaiting_followup"):
            return {
                "awaiting_followup": False,
                "decision": "advance_ready",
                "response": {
                    "status": "ADVANCE_READY",
                    "instruction": "Acknowledge the follow-up answer naturally, then call advance_question.",
                },
            }
        if evaluation.get("score", 0) >= 4 or not state.get("followup"):
            return {
                "decision": "advance_ready",
                "response": {
                    "status": "ADVANCE_READY",
                    "instruction": "Briefly acknowledge the answer, pause, then call advance_question.",
                },
            }
        return {
            "awaiting_followup": True,
            "decision": "followup",
            "response": {"status": "ASK_FOLLOWUP", "followup": state.get("followup", "")},
        }

    return select_question(state)


def route_phase(state: dict) -> str:
    phase = state.get("phase", "")
    if phase == "evaluate":
        return "evaluate_answer"
    if phase == "meta":
        return "answer_meta"
    if phase in {"advance", "redirect"}:
        return "decide_transition"
    return "select_question"


def route_after_decision(state: dict) -> str:
    # decide_transition already carries the next question in its response.
    return "__end__"
