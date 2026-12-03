"""Optional Langfuse Cloud integration for traces, events, and scores.

All functions are no-ops unless ``ENABLE_TRACING=true`` and Langfuse credentials are
configured, so local development and tests never need a Langfuse account.
"""

import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from loguru import logger

from src.config import settings

_client: Any = None
_lock = threading.Lock()
_KEY_FILE = Path(__file__).resolve().parent / "keys" / "langfuse_api_keys.txt"
_file_credentials: tuple[str, str] | None = None


def _credentials() -> tuple[str, str]:
    """Prefer .env; fall back to the git-ignored local key file."""
    global _file_credentials
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public and secret:
        return public, secret
    if _file_credentials is None:
        _file_credentials = ("", "")
        if _KEY_FILE.exists():
            try:
                for line in _KEY_FILE.read_text().splitlines():
                    lowered = line.lower().strip()
                    if lowered.startswith("public key"):
                        _file_credentials = (line.strip().split()[-1], _file_credentials[1])
                    elif lowered.startswith("private key"):
                        _file_credentials = (_file_credentials[0], line.strip().split()[-1])
            except Exception as exc:  # pragma: no cover
                logger.debug(f"Could not read local Langfuse key file: {exc}")
    return _file_credentials


def get_credentials() -> tuple[str, str]:
    """Public accessor for the resolved Langfuse public/secret key pair."""
    return _credentials()


def tracing_enabled() -> bool:
    public, secret = _credentials()
    return bool(settings.enable_tracing and public and secret)


def get_client():
    """Return a lazily-created Langfuse client, or None when tracing is disabled."""
    global _client
    if not tracing_enabled():
        return None
    if _client is None:
        with _lock:
            if _client is None:
                try:
                    from langfuse import Langfuse

                    public, secret = _credentials()
                    _client = Langfuse(
                        public_key=public,
                        secret_key=secret,
                        host=settings.langfuse_host,
                    )
                except Exception as exc:  # pragma: no cover - depends on external package
                    logger.warning(f"Langfuse client init failed: {exc}")
                    return None
    return _client


@contextmanager
def trace_context(session_id: str, tags: list[str] | None = None):
    """Group every span created inside the context under one Langfuse session trace.

    A root observation is opened first so sibling spans from Pipecat, LangGraph, and
    the callback handler all share one trace; ``propagate_attributes`` then stamps the
    session id (and tags) onto that root so Langfuse's session filter finds them.
    """
    client = get_client()
    if client is None:
        yield
        return
    label = tags[0] if tags else "session"
    with ExitStack() as stack:
        try:
            stack.enter_context(
                client.start_as_current_observation(
                    name=f"voxeval.{label}", as_type="span"
                )
            )
            from langfuse import propagate_attributes

            stack.enter_context(
                propagate_attributes(session_id=session_id, tags=tags or [])
            )
        except Exception as exc:  # pragma: no cover - depends on external package
            logger.debug(f"Langfuse trace context skipped: {exc}")
        yield


def get_callback_handler():
    """CallbackHandler for LangGraph runs; None when tracing is disabled."""
    if not tracing_enabled():
        return None
    try:
        from langfuse.langchain import CallbackHandler

        return CallbackHandler()
    except Exception as exc:  # pragma: no cover
        logger.warning(f"Langfuse CallbackHandler init failed: {exc}")
        return None


def _safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not settings.langfuse_redact_pii:
        return payload
    sensitive = {
        "resume_text",
        "jd_text",
        "candidate_answer",
        "answer",
        "content",
        "transcript",
    }
    return {
        key: ("[redacted]" if key in sensitive else value)
        for key, value in payload.items()
    }


def record_event(name: str, payload: dict[str, Any] | None = None, session_id: str | None = None):
    """Send a domain event to Langfuse (best effort, never raises)."""
    client = get_client()
    if client is None:
        return
    try:
        client.create_event(
            name=name,
            metadata=_safe_payload(
                {
                    **(payload or {}),
                    "session_id": session_id or "",
                }
            ),
        )
    except Exception as exc:  # pragma: no cover
        logger.debug(f"Langfuse event skipped: {exc}")


def record_score(
    name: str,
    value: float,
    session_id: str | None = None,
    comment: str | None = None,
):
    """Attach a numeric score to a Langfuse session (best effort)."""
    client = get_client()
    if client is None:
        return
    try:
        client.create_score(
            name=name,
            value=value,
            session_id=session_id,
            comment=comment,
            data_type="NUMERIC",
        )
    except Exception as exc:  # pragma: no cover
        logger.debug(f"Langfuse score skipped: {exc}")


def flush():
    """Flush buffered Langfuse observations (call on shutdown)."""
    client = get_client()
    if client is not None:
        try:
            client.flush()
        except Exception:  # pragma: no cover
            pass
