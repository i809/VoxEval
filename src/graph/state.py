"""State contract for the interview control graph."""

import operator
from typing import Annotated, TypedDict


class InterviewState(TypedDict):
    phase: str
    session_id: str
    plan: dict
    profile: dict
    question_idx: int
    answer: str
    chunks: list[dict]
    transcript: Annotated[list[dict], operator.add]
    evaluation: dict
    followup: str
    decision: str
    redirect_count: int
    completed: bool
    awaiting_followup: bool
    next_idx: int
    response: dict
