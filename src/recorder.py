"""The single authoritative transcript for a cascade interview.

Both sides are recorded as they happen: the candidate's final STT ticket when the
turn ends, the bot's exact spoken text when it is queued, and a marker whenever
the candidate talks over the bot. Grading and the transcript view read only this.
"""

import sqlite3

from src.db import record_event_sync, record_turn_sync

CANDIDATE = "candidate"
BOT = "bot"


def record_candidate_turn(
    conn: sqlite3.Connection, session_id: str, question_idx: int, text: str
) -> None:
    text = text.strip()
    if text:
        record_turn_sync(conn, session_id, question_idx, CANDIDATE, text)


def record_bot_turn(
    conn: sqlite3.Connection, session_id: str, question_idx: int, text: str
) -> None:
    text = text.strip()
    if text:
        record_turn_sync(conn, session_id, question_idx, BOT, text)


def record_interruption(
    conn: sqlite3.Connection, session_id: str, question_idx: int, spoken_text: str
) -> None:
    record_event_sync(
        conn,
        session_id,
        "transcript_interruption",
        {"question_idx": question_idx, "interrupted_speech": spoken_text[:300]},
    )
