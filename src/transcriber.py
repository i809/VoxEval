import asyncio
from collections import deque
import io
import sqlite3
import wave
from groq import AsyncGroq
from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from src.config import settings
from src.db import record_turn_sync


class VADTurnTranscriber(FrameProcessor):
    """Buffers PCM audio strictly between VAD speech start/stop events and transcribes via Groq Whisper."""

    def __init__(self, session_id: str, db_conn: sqlite3.Connection, state_ref: dict):
        super().__init__()
        self.session_id = session_id
        self.db_conn = db_conn
        self.state_ref = state_ref
        self.groq = AsyncGroq(api_key=settings.groq_api_key) if settings.groq_api_key else None

        self.is_speaking = False
        self.preroll: deque[bytes] = deque(maxlen=15)  # ~300 ms pre-speech buffer (20 ms frames)
        self.turn_buffer = bytearray()
        self._sample_rate: int = 16000
        self._num_channels: int = 1
        self._pending_tasks: set[asyncio.Task] = set()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            if not self.is_speaking:
                self.is_speaking = True
                self.turn_buffer.clear()
                for pre_chunk in self.preroll:
                    self.turn_buffer.extend(pre_chunk)

        elif isinstance(frame, InputAudioRawFrame):
            self._sample_rate = frame.sample_rate or self._sample_rate
            self._num_channels = frame.num_channels or self._num_channels
            if self.is_speaking:
                self.turn_buffer.extend(frame.audio)
            else:
                self.preroll.append(frame.audio)

        elif isinstance(frame, (VADUserStoppedSpeakingFrame, UserStoppedSpeakingFrame)):
            if self.is_speaking:
                self.is_speaking = False
                # Minimum 0.4s of 16-bit PCM audio avoids Whisper hallucinations on noise clicks
                min_bytes = int(self._sample_rate * self._num_channels * 2 * 0.4)
                if len(self.turn_buffer) >= min_bytes:
                    audio_snapshot = bytes(self.turn_buffer)
                    sample_rate = self._sample_rate
                    num_channels = self._num_channels
                    q_idx = self.state_ref.get("current_q_idx", 0)
                    task = asyncio.create_task(
                        self._transcribe_and_store(
                            audio_snapshot, q_idx, sample_rate, num_channels
                        )
                    )
                    self._pending_tasks.add(task)
                    task.add_done_callback(self._pending_tasks.discard)
                self.turn_buffer.clear()

        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self.flush()

        await self.push_frame(frame, direction)

    async def flush(self) -> None:
        """Wait for any in-flight Whisper transcription tasks to finish storing."""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

    @staticmethod
    def _pcm_to_wav(
        pcm_bytes: bytes, sample_rate: int = 16000, num_channels: int = 1
    ) -> io.BytesIO:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(num_channels)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        buf.seek(0)
        buf.name = "candidate_turn.wav"
        return buf

    async def _transcribe_and_store(
        self,
        pcm_bytes: bytes,
        question_idx: int,
        sample_rate: int = 16000,
        num_channels: int = 1,
    ) -> None:
        if self.groq is None:
            logger.warning("Shadow ASR skipped: GROQ_API_KEY is not configured.")
            return
        try:
            wav_io = self._pcm_to_wav(pcm_bytes, sample_rate=sample_rate, num_channels=num_channels)
            transcript = await self.groq.audio.transcriptions.create(
                file=wav_io,
                model=settings.shadow_asr_model,
                response_format="text",
            )
            cleaned = transcript.strip()
            if cleaned:
                logger.info(f"[Shadow ASR | Q{question_idx + 1}]: {cleaned}")
                await asyncio.to_thread(
                    record_turn_sync,
                    self.db_conn,
                    self.session_id,
                    question_idx,
                    "candidate",
                    cleaned,
                )
        except Exception as exc:
            logger.warning(f"Shadow ASR turn skipped: {exc}")
