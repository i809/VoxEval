"""TinyASR streaming speech-to-text for live interview turns.

Alternative to the Moonshine transcriber behind the same Pipecat STT
interface. All native calls happen on one dedicated worker thread (as with
Moonshine): the binding is synchronous, so it must never run on the event
loop. The Python binding exposes one named-language streaming session with
``Partial``/``Commit`` events; commits are final words and a partial replaces
the current draft. Session context/hotwords are not exposed by the binding
yet, so per-question keyterms are retained for a future context call and
currently do not bias decoding.
"""

import asyncio
import queue
import threading
from collections import deque

from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import STTService
from pipecat.utils.time import time_now_iso8601

_SAMPLE_RATE = 16_000
_PREROLL_BYTES = int(0.4 * _SAMPLE_RATE) * 2  # VAD onset is later than the first word
_JOIN_TIMEOUT = 10.0
_PUSH_CHUNK_BYTES = 8_000  # 250 ms of 16 kHz s16 PCM; binding accepts up to 1 s
# The Python binding caps one streaming session below five minutes. Roll to a
# fresh segment (keeping committed words) before it can reject audio.
_MAX_SEGMENT_SECONDS = 270.0


def _words_text(words) -> str:
    """Render engine words, honoring the ``join`` flag when present."""
    parts: list[str] = []
    for word in words or ():
        text = getattr(word, "text", word)
        if not isinstance(text, str):
            text = str(text)
        if parts and not getattr(word, "join", False):
            parts.append(" ")
        parts.append(text)
    return "".join(parts).strip()


class TinyASRStreamingSTTService(STTService):
    """One TinyASR model, one worker thread, one session per VAD turn."""

    def __init__(
        self,
        *,
        model_id: str = "en-ru-uk",
        language: str = "en",
        threads: int = 2,
        engine_factory=None,
        **kwargs,
    ):
        super().__init__(
            sample_rate=_SAMPLE_RATE,
            ttfs_p99_latency=0.3,
            settings=STTSettings(model=None, language=None),
            **kwargs,
        )
        self._model_id = model_id
        self._language = language
        self._threads = threads
        self._engine_factory = engine_factory

        self._model = None
        self._stream = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker: threading.Thread | None = None
        self._commands: queue.Queue[tuple[str, object]] = queue.Queue()
        self._closing = False

        self._preroll = bytearray()
        self._active = False
        # Only the worker thread touches these.
        self._committed: list[str] = []
        self._partial = ""
        self._pending = bytearray()
        self._samples = 0
        self._keyterms: list[str] = []

    # -------------------------------------------------------------- lifecycle

    async def start(self, frame):
        await super().start(frame)
        self._loop = asyncio.get_running_loop()
        self._model = await asyncio.to_thread(self._load_model)
        self._worker = threading.Thread(
            target=self._worker_main, name="tinyasr-stt", daemon=True
        )
        self._worker.start()

    async def stop(self, frame: EndFrame):
        await self._shutdown()
        await super().stop(frame)

    async def cancel(self, frame: CancelFrame):
        await self._shutdown()
        await super().cancel(frame)

    async def _shutdown(self) -> None:
        self._closing = True
        worker, self._worker = self._worker, None
        if worker is not None:
            self._commands.put(("shutdown", None))
            await asyncio.to_thread(worker.join, _JOIN_TIMEOUT)
        model, self._model = self._model, None
        if model is not None:
            await asyncio.to_thread(self._close_model, model)

    @staticmethod
    def _close_model(model) -> None:
        close = getattr(model, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"TinyASR model close failed: {exc}")

    def _load_model(self):
        if self._engine_factory is not None:
            return self._engine_factory()
        from tinyasr import Model

        return Model(self._model_id, offline=True, threads=self._threads)

    # ------------------------------------------------------------------ input

    def set_keyterms(self, keyterms: list[str]) -> None:
        """Retain the active question's concepts for future session context.

        The current Python binding has no hotword/context call, so terms are
        stored (and applied only if the stream object grows that interface)
        rather than silently dropped at this seam.
        """
        terms = [term.strip() for term in keyterms if term and term.strip()][:40]
        self._commands.put(("keyterms", terms))

    async def run_stt(self, audio: bytes):
        self._preroll.extend(audio)
        if len(self._preroll) > _PREROLL_BYTES:
            del self._preroll[: len(self._preroll) - _PREROLL_BYTES]
        if self._active:
            self._commands.put(("audio", audio))
        return
        yield  # pragma: no cover - makes this an async generator

    async def _handle_vad_user_started_speaking(self, frame: VADUserStartedSpeakingFrame):
        await super()._handle_vad_user_started_speaking(frame)
        self._active = True
        preroll = bytes(self._preroll)
        self._preroll.clear()
        self._commands.put(("start", preroll))

    async def _handle_vad_user_stopped_speaking(self, frame: VADUserStoppedSpeakingFrame):
        await super()._handle_vad_user_stopped_speaking(frame)
        self._active = False
        self._commands.put(("stop", None))

    # --------------------------------------------------------------- worker

    def _worker_main(self) -> None:
        while True:
            kind, payload = self._commands.get()
            if kind == "shutdown":
                self._close_stream()
                model, self._model = self._model, None
                if model is not None:
                    self._close_model(model)
                return
            if self._closing:
                continue
            try:
                if kind == "start":
                    self._open_stream(payload or b"")
                elif kind == "audio":
                    self._add_audio(payload or b"")
                elif kind == "stop":
                    self._finish_utterance()
                elif kind == "keyterms":
                    self._keyterms = list(payload or [])
                    self._apply_context()
            except Exception as exc:  # pragma: no cover - depends on native engine
                logger.error(f"TinyASR STT {kind} failed: {exc}")
                self._close_stream()
                self._committed.clear()
                self._partial = ""
                self._pending.clear()

    def _apply_context(self) -> None:
        stream = self._stream
        set_context = getattr(stream, "set_context", None) if stream is not None else None
        if callable(set_context) and self._keyterms:
            try:
                set_context(description=", ".join(self._keyterms))
            except TypeError:
                try:
                    set_context(", ".join(self._keyterms))
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug(f"TinyASR context ignored: {exc}")
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"TinyASR context ignored: {exc}")

    def _open_stream(self, preroll: bytes) -> None:
        self._close_stream()
        if self._model is None:
            raise RuntimeError("STT model is not loaded")
        self._committed.clear()
        self._partial = ""
        self._pending.clear()
        self._samples = 0
        self._stream = self._model.stream(language=self._language)
        self._stream.__enter__()
        self._apply_context()
        if preroll:
            self._add_audio(preroll)

    def _add_audio(self, audio: bytes) -> None:
        if self._stream is None:
            return
        self._pending.extend(audio)
        while len(self._pending) >= _PUSH_CHUNK_BYTES:
            chunk = bytes(self._pending[:_PUSH_CHUNK_BYTES])
            del self._pending[:_PUSH_CHUNK_BYTES]
            self._push_chunk(chunk)

    def _push_chunk(self, chunk: bytes) -> None:
        if self._stream is None:
            return
        self._samples += len(chunk) // 2
        events = self._stream.push(chunk)
        self._handle_events(events)
        self._push_interim()
        if self._samples >= _MAX_SEGMENT_SECONDS * _SAMPLE_RATE:
            self._roll_segment()

    def _roll_segment(self) -> None:
        """Finish the current engine segment and continue in a fresh one."""
        if self._stream is None:
            return
        self._handle_events(self._stream.finish())
        self._close_stream()
        committed = list(self._committed)
        self._stream = self._model.stream(language=self._language)
        self._stream.__enter__()
        self._apply_context()
        self._committed = committed
        self._partial = ""
        self._samples = 0

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.__exit__(None, None, None)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"TinyASR stream close failed: {exc}")

    def _handle_events(self, events) -> None:
        for event in events or ():
            kind = type(event).__name__
            if kind == "Commit" or hasattr(event, "words"):
                text = _words_text(getattr(event, "words", ()))
                if text:
                    self._committed.append(text)
                self._partial = ""
            elif kind == "Partial" or (hasattr(event, "open") and hasattr(event, "tail")):
                self._partial = _words_text(
                    tuple(getattr(event, "open", ())) + tuple(getattr(event, "tail", ()))
                )
            elif kind == "Language":
                logger.debug(f"TinyASR detected language: {getattr(event, 'code', '?')}")

    def _current_text(self) -> str:
        parts = [part for part in self._committed if part]
        if self._partial:
            parts.append(self._partial)
        return " ".join(parts).strip()

    # ---------------------------------------------------------------- output

    def _push_interim(self) -> None:
        text = self._current_text()
        if text:
            self._emit(
                InterimTranscriptionFrame(
                    text=text,
                    user_id=self._user_id,
                    timestamp=time_now_iso8601(),
                )
            )

    def _finish_utterance(self) -> None:
        if self._stream is not None:
            if self._pending:
                chunk = bytes(self._pending)
                self._pending.clear()
                self._samples += len(chunk) // 2
                self._handle_events(self._stream.push(chunk))
            self._handle_events(self._stream.finish())
        text = self._current_text()
        self._committed.clear()
        self._partial = ""
        self._close_stream()
        if text:
            self._emit(
                TranscriptionFrame(
                    text=text,
                    user_id=self._user_id,
                    timestamp=time_now_iso8601(),
                    finalized=True,
                )
            )

    async def _push(self, frame: Frame) -> None:
        await self.push_frame(frame)

    def _emit(self, frame: Frame) -> None:
        """Hand a frame to the event loop from the worker thread, in order."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._push(frame), loop)
        except RuntimeError:  # pragma: no cover - loop shutting down
            pass
