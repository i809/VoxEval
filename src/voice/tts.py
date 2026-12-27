"""Local streaming text-to-speech for interview turns.

The Moonshine engine synthesizes sentence by sentence and hands back audio as it
is produced, so the first clause of a question plays while the rest is still
being generated. Barge-in cancels the native stream, which stops playback at the
next chunk instead of finishing the sentence.
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
import threading

import numpy as np
from loguru import logger
from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.utils.tracing.service_decorators import traced_tts

from src.config import settings
from src.voice.assets import text_to_speech_engine


def _pcm16(samples) -> bytes:
    audio = np.asarray(samples, dtype=np.float32)
    np.clip(audio, -1.0, 1.0, out=audio)
    return (audio * 32767.0).astype(np.int16).tobytes()


class MoonshineTTSService(TTSService):
    """Streams Piper voices through the Moonshine engine, one reply at a time."""

    def __init__(self, **kwargs):
        super().__init__(
            sample_rate=24_000,
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model=None, voice=None, language=None),
            **kwargs,
        )
        self._engine = None
        self._reply_lock = threading.Lock()
        self._active_context: str | None = None
        self._current_stop: threading.Event | None = None

    async def start(self, frame):
        await super().start(frame)
        self._engine = await asyncio.to_thread(self._load_engine)

    @staticmethod
    def _load_engine():
        return text_to_speech_engine(settings.tts_speed).load()

    async def stop(self, frame):
        self._cancel_reply()
        engine, self._engine = self._engine, None
        if engine is not None:
            await asyncio.to_thread(engine.close)
        await super().stop(frame)

    async def cancel(self, frame):
        self._cancel_reply()
        await super().cancel(frame)

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        if self._engine is None:
            yield ErrorFrame(error="Moonshine TTS engine is not loaded")
            return

        await self.start_tts_usage_metrics(text)
        # Each reply owns its stop event: a new reply must not un-cancel the
        # previous producer while it still holds the reply lock.
        stop_reply = threading.Event()
        self._current_stop = stop_reply
        self._active_context = context_id
        loop = asyncio.get_running_loop()
        chunks: asyncio.Queue = asyncio.Queue()

        def produce() -> None:
            # The engine speaks one reply at a time; a new reply waits for any
            # interrupted one to unwind before it pushes its own text.
            with self._reply_lock:
                try:
                    for chunk in self._engine.stream(text):
                        if stop_reply.is_set():
                            break
                        loop.call_soon_threadsafe(chunks.put_nowait, chunk)
                except Exception as exc:  # pragma: no cover - depends on native engine
                    loop.call_soon_threadsafe(chunks.put_nowait, exc)
                finally:
                    loop.call_soon_threadsafe(chunks.put_nowait, None)

        threading.Thread(target=produce, name="moonshine-tts", daemon=True).start()
        try:
            async for frame in self._audio_frames(chunks, context_id, stop_reply):
                yield frame
        finally:
            if self._active_context == context_id:
                self._active_context = None
            if self._current_stop is stop_reply:
                self._current_stop = None
            await self.stop_ttfb_metrics()

    async def _audio_frames(
        self, chunks: asyncio.Queue, context_id: str, stop_reply: threading.Event
    ) -> AsyncIterator[Frame]:
        while True:
            item = await chunks.get()
            if item is None:
                return
            if isinstance(item, Exception):
                logger.error(f"Moonshine TTS synthesis failed: {item}")
                yield ErrorFrame(error=f"Moonshine TTS synthesis failed: {item}")
                return
            if stop_reply.is_set():
                return
            await self.stop_ttfb_metrics()
            yield TTSAudioRawFrame(
                audio=_pcm16(item.samples),
                sample_rate=item.sample_rate,
                num_channels=1,
                context_id=context_id,
            )

    def _cancel_reply(self) -> None:
        current = self._current_stop
        if current is not None:
            current.set()
        engine = self._engine
        if engine is None:
            return
        try:
            engine.cancel_stream()
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Moonshine TTS cancel failed: {exc}")

    async def on_audio_context_interrupted(self, context_id: str):
        """Barge-in: drop the rest of this reply immediately."""
        await super().on_audio_context_interrupted(context_id)
        self._cancel_reply()
