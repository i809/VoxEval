from typing import Literal

from pydantic import BaseModel, Field


class CandidateProfile(BaseModel):
    """Structured candidate context supplied before the interview."""

    name: str = ""
    role_title: str = ""
    seniority: str = ""
    company: str = ""
    resume_text: str = ""
    jd_text: str = ""
    focus_topics: list[str] = Field(default_factory=list)
    avoid_topics: list[str] = Field(default_factory=list)
    persona: str = "A warm, senior staff engineer who keeps questions concise and grounded"


class InterviewQuestion(BaseModel):
    """Single grounded technical interview question with a single allowed probe."""

    question_id: str = Field(description="Short slug, e.g., q1_raft_consensus")
    topic: str
    core_question: str = Field(description="Concise spoken technical question (1-2 sentences)")
    expected_concepts: list[str] = Field(
        description="2-4 concrete technical concepts expected in a strong answer"
    )
    followup_probe: str = Field(
        description="Single targeted follow-up if candidate misses a key concept"
    )
    source_chunk_id: int = Field(description="Primary chunk_id grounding this question")
    evidence_signals: list[str] = Field(default_factory=list)
    followup_strategy: str = ""
    question_intent: str = ""
    source_chunk_ids: list[int] = Field(default_factory=list)


class InterviewPlan(BaseModel):
    """Structured interview rubric compiled during pre-flight ingestion."""

    candidate_name: str
    role_title: str
    context_summary: str
    questions: list[InterviewQuestion] = Field(min_length=3, max_length=5)
    profile: CandidateProfile | None = None
    opening_line: str = ""


class PrepareRequest(BaseModel):
    """JSON body accepted by POST /api/prepare (query params remain supported)."""

    candidate_name: str | None = None
    role_title: str | None = None
    source_input: str | None = None
    profile: CandidateProfile | None = None
    seniority: str | None = None
    company: str | None = None
    resume_text: str | None = None
    jd_text: str | None = None
    focus_topics: list[str] | None = None
    avoid_topics: list[str] | None = None
    persona: str | None = None


class AnswerEvaluation(BaseModel):
    """Structured answer-level evaluation produced by the LangGraph control plane."""

    concepts_covered: list[str] = Field(default_factory=list)
    concepts_missing: list[str] = Field(default_factory=list)
    score: int = Field(ge=0, le=5)
    off_topic: bool = False
    rationale: str = ""
    # True when no LLM produced this evaluation: never treat it as a real
    # score (the orchestrator asks the candidate to repeat instead).
    degraded: bool = False
    # Drafted in the same structured call as the evaluation so the follow-up
    # node needs no second LLM round-trip. Empty when no probe is warranted.
    followup_draft: str = ""


class QuestionScore(BaseModel):
    """Evidence-cited per-question evaluation score."""

    question_id: str
    topic: str
    score: int = Field(ge=0, le=5)
    evidence_quote: str = Field(
        description="Verbatim quote from candidate transcript supporting the score"
    )
    grounded_chunk_id: int = Field(
        description="Chunk ID from ingested material used as ground truth"
    )
    strengths: list[str]
    gaps: list[str]


class EvaluationReport(BaseModel):
    """Final post-call evaluation scorecard."""

    session_id: str
    candidate_name: str
    role_title: str
    overall_score: float = Field(ge=0.0, le=5.0)
    hire_recommendation: Literal["STRONG_YES", "YES", "LEAN_NO", "NO"]
    executive_summary: str
    question_breakdown: list[QuestionScore]
