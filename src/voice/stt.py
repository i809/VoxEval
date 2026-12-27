"""Streaming Moonshine speech-to-text for live interview turns.

The model is fed continuously while the candidate speaks, so partials can be
shown and the final transcript is ready a few tens of milliseconds after VAD
reports silence. Keyterms (the current question's expected concepts) bias the
decoder toward the terms being discussed.

All native calls happen on one dedicated worker thread. The native library is
not safe to call from several threads at once, and a ``close()`` racing an
in-flight decode aborts the process; a single thread with an ordered command
queue removes that class of failure entirely.
"""

import asyncio
from collections import deque
import queue
import threading

import numpy as np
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

from moonshine_voice.moonshine_api import ModelArch
from moonshine_voice.transcriber import (
    LineCompleted,
    LineStarted,
    LineTextChanged,
    Transcriber,
)

_SAMPLE_RATE = 16_000
_PREROLL_BYTES = int(0.4 * _SAMPLE_RATE) * 2  # VAD onset is later than the first word
_JOIN_TIMEOUT = 10.0


def _pcm_to_floats(audio: bytes) -> list[float]:
    samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32)
    return (samples / 32768.0).tolist()


class MoonshineStreamingSTTService(STTService):
    """One Moonshine transcriber, one worker thread, one stream per VAD turn."""

    def __init__(
        self,
        *,
        model_path: str,
        model_arch: ModelArch,
        update_interval: float = 0.5,
        keyterm_boost: float = 3.0,
        **kwargs,
    ):
        super().__init__(
            sample_rate=_SAMPLE_RATE,
            ttfs_p99_latency=0.3,
            settings=STTSettings(model=None, language=None),
            **kwargs,
        )
        self._model_path = model_path
        self._model_arch = model_arch
        self._update_interval = update_interval
        self._keyterm_boost = keyterm_boost

        self._transcriber: Transcriber | None = None
        self._stream = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker: threading.Thread | None = None
        self._commands: queue.Queue[tuple[str, object]] = queue.Queue()
        self._closing = False

        self._preroll = bytearray()
        self._active = False
        # Only the worker thread touches these.
        self._lines: dict[int, str] = {}
        self._events: deque = deque()

    # -------------------------------------------------------------- lifecycle

    async def start(self, frame):
        await super().start(frame)
        self._loop = asyncio.get_running_loop()
        self._transcriber = await asyncio.to_thread(self._load_transcriber)
        self._worker = threading.Thread(
            target=self._worker_main, name="moonshine-stt", daemon=True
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
        # The worker closes the stream and the transcriber; only close here if
        # it never started (e.g. start() failed after loading the model).
        transcriber, self._transcriber = self._transcriber, None
        if transcriber is not None:
            await asyncio.to_thread(transcriber.close)

    def _load_transcriber(self) -> Transcriber:
        return Transcriber(
            self._model_path,
            self._model_arch,
            update_interval=self._update_interval,
            options={"keyterm_boost": str(self._keyterm_boost)},
        )

    # ------------------------------------------------------------------ input

    def set_keyterms(self, keyterms: list[str]) -> None:
        """Bias the decoder toward the active question's expected concepts."""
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
                transcriber, self._transcriber = self._transcriber, None
                if transcriber is not None:
                    try:
                        transcriber.close()
                    except Exception as exc:  # pragma: no cover - defensive
                        logger.debug(f"Moonshine transcriber close failed: {exc}")
                return
            if self._closing:
                continue
            try:
                if kind == "start":
                    self._open_stream(payload or b"")
                    self._push_interim()
                elif kind == "audio":
                    self._add_audio(payload or b"")
                    self._push_interim()
                elif kind == "stop":
                    self._finish_utterance()
                elif kind == "keyterms":
                    self._apply_keyterms(payload or [])
            except Exception as exc:  # pragma: no cover - depends on native engine
                logger.error(f"Moonshine STT {kind} failed: {exc}")
                self._close_stream()
                self._lines.clear()
                self._events.clear()

    def _apply_keyterms(self, terms: list[str]) -> None:
        if self._transcriber is not None:
            self._transcriber.set_keyterms(terms)

    def _open_stream(self, preroll: bytes) -> None:
        self._close_stream()
        if self._transcriber is None:
            raise RuntimeError("STT transcriber is not loaded")
        self._lines.clear()
        self._events.clear()
        stream = self._transcriber.create_stream(update_interval=self._update_interval)
        stream.add_listener(self._on_event)
        stream.start()
        self._stream = stream
        if preroll:
            stream.add_audio(_pcm_to_floats(preroll), _SAMPLE_RATE)

    def _add_audio(self, audio: bytes) -> None:
        if self._stream is not None:
            self._stream.add_audio(_pcm_to_floats(audio), _SAMPLE_RATE)

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.remove_all_listeners()
            stream.close()
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Moonshine stream close failed: {exc}")

    def _flush_stream(self) -> None:
        if self._stream is not None:
            self._stream.stop()  # decodes the buffered tail and emits final events

    def _on_event(self, event) -> None:
        if isinstance(event, (LineStarted, LineTextChanged, LineCompleted)):
            self._events.append((event.line.line_id, event.line.text))

    def _drain_events(self) -> None:
        while self._events:
            line_id, text = self._events.popleft()
            text = (text or "").strip()
            if text:
                self._lines[line_id] = text
            else:
                self._lines.pop(line_id, None)

    def _current_text(self) -> str:
        return " ".join(self._lines.values()).strip()

    # ---------------------------------------------------------------- output

    def _push_interim(self) -> None:
        self._drain_events()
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
        self._flush_stream()
        self._drain_events()
        text = self._current_text()
        self._lines.clear()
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
