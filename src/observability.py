"""Lightweight observability: durable event timeline plus in-memory counters/timings.

Durable history lives in the ``events`` table (see ``src.db.init_schema``). Counters and
latency summaries are intentionally ephemeral: they reset on server restart, while the
event timeline survives. Every record call is offloaded to a worker thread so it never
blocks Pipecat's audio loop.
"""

import asyncio
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from typing import Any

from loguru import logger

from src import db
from src.config import settings
from src.langfuse_utils import record_event as langfuse_record_event

_START_TIME = time.time()
_MAX_TIMINGS = 2000


class Observability:
    """Collects counters, latency samples, and a durable event timeline."""

    def __init__(self) -> None:
        self.counters: Counter[str] = Counter()
        self.timings: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def incr(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self.counters[name] += amount

    def observe(self, name: str, duration_ms: float) -> None:
        with self._lock:
            samples = self.timings[name]
            samples.append(duration_ms)
            if len(samples) > _MAX_TIMINGS:
                del samples[: len(samples) - _MAX_TIMINGS]

    async def emit(
        self,
        conn: sqlite3.Connection,
        session_id: str | None,
        kind: str,
        payload: dict[str, Any] | None = None,
        duration_ms: float | None = None,
        counter: str | None = None,
        timing: str | None = None,
    ) -> None:
        """Append an event, bump a counter, record a latency, and log with context."""
        if counter:
            self.incr(counter)
        if duration_ms is not None and timing:
            self.observe(timing, duration_ms)

        try:
            await asyncio.to_thread(
                db.record_event_sync, conn, session_id, kind, payload or {}, duration_ms
            )
        except Exception as exc:  # pragma: no cover - observability must never break a call
            logger.warning(f"Could not persist event '{kind}': {exc}")

        logger.bind(
            session_id=session_id,
            event=kind,
            duration_ms=duration_ms,
            **(payload or {}),
        ).debug(f"event:{kind}")

        # Mirror domain events into Langfuse when cloud tracing is enabled.
        try:
            await asyncio.to_thread(
                langfuse_record_event, kind, payload or {}, session_id
            )
        except Exception:  # pragma: no cover
            pass

    def _timing_stats(self, name: str) -> dict[str, float]:
        with self._lock:
            samples = list(self.timings.get(name, ()))
        if not samples:
            return {"count": 0, "avg_ms": 0.0, "p95_ms": 0.0}
        ordered = sorted(samples)
        return {
            "count": len(ordered),
            "avg_ms": round(sum(ordered) / len(ordered), 2),
            "p95_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 2),
        }

    def snapshot(self) -> dict[str, Any]:
        """In-memory counters and latency summaries for the current process."""
        with self._lock:
            counters = dict(self.counters)
            timing_names = list(self.timings)
        return {
            "uptime_seconds": round(time.time() - _START_TIME, 1),
            "counters": counters,
            "timings": {name: self._timing_stats(name) for name in timing_names},
        }

    def session_signals(self, conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
        """Derive RAG/ASR/grader signals for one session from its event timeline."""
        events = db.load_events_sync(conn, session_id, limit=500)
        rag = [e for e in events if e["kind"] == "tool_call.search_codebase"]
        asr = [e for e in events if e["kind"] == "asr_done"]
        advanced = [e for e in events if e["kind"] == "question_advanced"]
        graders = [e for e in events if e["kind"] == "grader_attempt"]
        rag_ms = [e["duration_ms"] for e in rag if e.get("duration_ms") is not None]
        asr_ms = [e["duration_ms"] for e in asr if e.get("duration_ms") is not None]

        def avg(values: list[float]) -> float:
            return round(sum(values) / len(values), 2) if values else 0.0

        total_questions = 0
        plan_row = conn.execute(
            "SELECT interview_plan_json FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if plan_row and plan_row[0]:
            from src.schemas import InterviewPlan

            try:
                total_questions = len(InterviewPlan.model_validate_json(plan_row[0]).questions)
            except Exception:
                total_questions = 0

        degraded = any(e["kind"] == "degraded_report" for e in events)
        followups = sum(
            1
            for e in events
            if e["kind"] == "graph_evaluation"
            and (e.get("payload") or {}).get("decision") == "followup"
        )
        barge_ins = sum(1 for e in events if e["kind"] == "barge_in")
        asr_failures = sum(1 for e in events if e["kind"] == "asr_failed")
        turn_latencies = [
            e["duration_ms"]
            for e in events
            if e["kind"] in ("asr_done", "graph_evaluation") and e.get("duration_ms") is not None
        ]
        return {
            "session_id": session_id,
            "questions_advanced": len(advanced),
            "rubric_coverage": round(len(advanced) / total_questions, 2) if total_questions else 0.0,
            "tool_calls": len(rag),
            "rag_hits": sum(int(e["payload"].get("hits", 0)) for e in rag),
            "rag_avg_ms": avg(rag_ms),
            "asr_turns": len(asr),
            "asr_avg_ms": avg(asr_ms),
            "grader_attempts": len(graders),
            "grader_fallbacks": sum(
                1
                for e in graders
                if (e.get("payload") or {}).get("model") == settings.grader_fallback_model
            ),
            "degraded": int(degraded),
            "followups_asked": followups,
            "barge_ins": barge_ins,
            "asr_failures": asr_failures,
            "avg_turn_e2e_ms": avg(turn_latencies),
            "evidence_grounded_rate": 0.0,
        }

    def system_summary(self, conn: sqlite3.Connection) -> dict[str, Any]:
        """Aggregate view for the /observe dashboard."""
        snapshot = self.snapshot()
        counters = snapshot["counters"]

        def scalar(name: str) -> int:
            value = counters.get(name, 0)
            return int(value) if isinstance(value, (int, float)) else 0

        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        completed = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE status = 'completed'"
        ).fetchone()[0]
        events_total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        evaluations = conn.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0]
        early_terminations = conn.execute(
            """
            SELECT COUNT(DISTINCT e.session_id) FROM events e
            JOIN sessions s ON s.session_id = e.session_id
            WHERE e.kind = 'call_closed' AND s.status != 'completed'
            """
        ).fetchone()[0]
        grader_attempts = scalar("grader_attempt.total") or scalar("grader_attempts_total")

        return {
            "uptime_seconds": snapshot["uptime_seconds"],
            "sessions_total": sessions,
            "sessions_completed": completed,
            "early_terminations": early_terminations,
            "calls_connected": scalar("call_connected.total"),
            "calls_closed": scalar("call_closed.total"),
            "events_total": events_total,
            "evaluations_total": evaluations,
            "tool_calls": scalar("tool_call.total"),
            "asr_turns": scalar("asr_done.total"),
            "grader_attempts": grader_attempts,
            "errors": scalar("error.total"),
            "barge_ins": scalar("barge_in.total"),
            "asr_failures": scalar("asr_failed.total"),
            "followups_asked": scalar("followup.total"),
            "timings": snapshot["timings"],
        }

    def metrics_text(self, conn: sqlite3.Connection) -> str:
        """Prometheus text exposition of counters and latency summaries."""
        snapshot = self.snapshot()
        lines = [
            "# HELP voxeval_uptime_seconds Time since server start.",
            "# TYPE voxeval_uptime_seconds gauge",
            f"voxeval_uptime_seconds {snapshot['uptime_seconds']}",
        ]
        for name, value in sorted(snapshot["counters"].items()):
            metric = f"voxeval_{name.replace('.', '_').replace('-', '_')}_total"
            lines.extend(
                [
                    f"# HELP {metric} VoxEval event counter.",
                    f"# TYPE {metric} counter",
                    f"{metric} {value}",
                ]
            )
        for name, stats in sorted(snapshot["timings"].items()):
            metric = f"voxeval_{name.replace('.', '_').replace('-', '_')}_ms"
            lines.extend(
                [
                    f"# HELP {metric} VoxEval latency samples in milliseconds.",
                    f"# TYPE {metric} summary",
                    f"{metric}_count {stats['count']}",
                    f"{metric}_sum {round(stats['avg_ms'] * stats['count'], 2)}",
                ]
            )
        for sql_label, metric_name in (
            ("SELECT COUNT(*) FROM sessions", "voxeval_sessions_total"),
            ("SELECT COUNT(*) FROM events", "voxeval_events_total"),
        ):
            value = conn.execute(sql_label).fetchone()[0]
            lines.extend(
                [
                    f"# HELP {metric_name} Durable database total.",
                    f"# TYPE {metric_name} gauge",
                    f"{metric_name} {value}",
                ]
            )
        return "\n".join(lines) + "\n"


observability = Observability()
