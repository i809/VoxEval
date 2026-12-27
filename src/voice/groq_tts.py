"""Groq Orpheus cloud voice with automatic local Piper fallback.

Only the interviewer's own speech is synthesized here; candidate audio never
leaves the machine through this path. If Groq is unavailable (no key, terms not
accepted, network error), the reply falls back to the local Moonshine engine so
a call never goes silent.
"""

import io
import threading
import wave

import httpx
import numpy as np
from loguru import logger
from pipecat.frames.frames import TTSAudioRawFrame
from pipecat.utils.tracing.service_decorators import traced_tts

from src.config import settings
from src.voice.tts import MoonshineTTSService, _pcm16

_TARGET_RATE = 24_000
_CHUNK_SAMPLES = 4096


def _wav_to_float(data: bytes) -> tuple[np.ndarray, int]:
    """Decode a WAV payload to mono float32 at the transport rate."""
    with wave.open(io.BytesIO(data)) as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if width == 2:
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    else:
        audio = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if sr != _TARGET_RATE and len(audio):
        n = int(len(audio) * _TARGET_RATE / sr)
        audio = np.interp(
            np.linspace(0, len(audio), n), np.arange(len(audio)), audio
        ).astype(np.float32)
    return audio, _TARGET_RATE


class GroqOrpheusTTSService(MoonshineTTSService):
    """Streams Orpheus audio from Groq, falling back to the local engine."""

    @traced_tts
    async def run_tts(self, text: str, context_id: str):
        if settings.groq_api_key:
            try:
                async for frame in self._groq_frames(text, context_id):
                    yield frame
                return
            except Exception as exc:
                logger.warning(f"Groq TTS failed ({exc}); falling back to local Piper")
        async for frame in super().run_tts(text, context_id):
            yield frame

    async def _groq_frames(self, text: str, context_id: str):
        await self.start_tts_usage_metrics(text)
        stop_reply = threading.Event()
        self._current_stop = stop_reply
        self._active_context = context_id
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    "https://api.groq.com/openai/v1/audio/speech",
                    headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                    json={
                        "model": settings.orpheus_model,
                        "input": text,
                        "voice": settings.orpheus_voice,
                        "response_format": "wav",
                    },
                )
                resp.raise_for_status()
            audio, sr = _wav_to_float(resp.content)
            for i in range(0, len(audio), _CHUNK_SAMPLES):
                if stop_reply.is_set():
                    return
                await self.stop_ttfb_metrics()
                yield TTSAudioRawFrame(
                    audio=_pcm16(audio[i : i + _CHUNK_SAMPLES]),
                    sample_rate=sr,
                    num_channels=1,
                    context_id=context_id,
                )
        finally:
            if self._active_context == context_id:
                self._active_context = None
            if self._current_stop is stop_reply:
                self._current_stop = None
            await self.stop_ttfb_metrics()
