"""
hr_voice_agent/asterisk/hf_stt.py

Local AI4Bharat IndicConformer STT (Hugging Face / NeMo)
========================================================
Drop-in replacement for SarvamStreamingSTT: same constructor callbacks, same
start() / send_audio() / close() interface, same client-side energy VAD and
endpointing. The difference is that a finished utterance is transcribed locally
by IndicConformer instead of being sent to a cloud WebSocket.

IndicConformer is an offline (non-streaming) model, so we decode one utterance at a
time after the caller pauses - exactly like the Sarvam client above did.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
import wave
from typing import Callable, Optional, Set

import numpy as np

from asterisk import hf_engines
from audio.resample import resample_pcm

logger = logging.getLogger("asterisk.hf_stt")


class HFIndicConformerSTT:
    def __init__(
        self,
        sample_rate: int = 8000,
        language: str = "ta-IN",
        endpointing_ms: Optional[int] = None,
        on_speech_started: Optional[Callable[[], None]] = None,
        on_speech_final: Optional[Callable[[str], None]] = None,
        on_interim: Optional[Callable[[str], None]] = None,
        **_ignored,  # api_key / model kwargs are accepted and ignored for call-site parity
    ) -> None:
        self.sample_rate = sample_rate
        self.lang = hf_engines.short_lang(language)
        self.endpointing_ms = endpointing_ms or int(os.getenv("HF_STT_ENDPOINT_MS", "500"))
        # Offline model => decode whole utterances. Hard cap protects against endless speech/noise.
        self.max_utterance_s = float(os.getenv("HF_STT_MAX_UTTERANCE_S", "12"))
        self.vad_threshold = float(os.getenv("HF_STT_VAD_RMS", "500"))
        self.min_utterance_s = 0.25

        self.on_speech_started = on_speech_started
        self.on_speech_final = on_speech_final
        self.on_interim = on_interim

        self._running = False
        self._audio_buffer = bytearray()
        self._is_speaking = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._tasks: Set[asyncio.Task] = set()
        self.last_stt_latency_ms: float = 0.0

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Normally already loaded by warm-up at process start; this is a safety net.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, hf_engines.get_stt_model, self.lang)
        logger.info(f"🎙️ [HF STT] Ready (lang={self.lang}, endpointing={self.endpointing_ms}ms)")

    async def close(self) -> None:
        self._running = False
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
        self._tasks.clear()
        logger.info("🔌 [HF STT] Closed.")

    # ------------------------------------------------------------ audio in
    async def send_audio(self, pcm_bytes: bytes) -> None:
        """Receives a 20 ms 8 kHz slin frame from Asterisk; tracks VAD; flushes finished utterances."""
        if not self._running or len(pcm_bytes) < 2:
            return

        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
        rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if len(samples) else 0.0
        frame_ms = len(samples) * 1000.0 / self.sample_rate

        if rms > self.vad_threshold:
            self._speech_frames += 1
            self._silence_frames = 0
            if not self._is_speaking and self._speech_frames >= 2:
                self._is_speaking = True
                self._fire(self.on_speech_started)
        elif self._is_speaking:
            self._silence_frames += 1
        else:
            # rolling 300 ms pre-roll while idle (keeps the first syllable, avoids buffering silence)
            max_pre_roll = int(self.sample_rate * 2 * 0.3)
            if len(self._audio_buffer) > max_pre_roll:
                self._audio_buffer = bytearray(self._audio_buffer[-max_pre_roll:])
            self._speech_frames = 0

        self._audio_buffer.extend(pcm_bytes)

        dur_s = len(self._audio_buffer) / (self.sample_rate * 2)
        silence_ms = self._silence_frames * frame_ms
        should_flush = self._is_speaking and (
            silence_ms >= self.endpointing_ms or dur_s >= self.max_utterance_s
        )
        if should_flush and dur_s >= self.min_utterance_s:
            buf = bytes(self._audio_buffer)
            self._audio_buffer.clear()
            self._is_speaking = False
            self._speech_frames = 0
            self._silence_frames = 0
            task = asyncio.create_task(self._transcribe_chunk(buf), name="HFSTTDecode")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ decode
    async def _transcribe_chunk(self, pcm_8k: bytes) -> None:
        t0 = time.perf_counter()
        dur_s = len(pcm_8k) / (self.sample_rate * 2)
        logger.info(f"🎙️ [HF STT Decoding] {dur_s:.2f}s of audio...")
        try:
            pcm_16k = resample_pcm(pcm_8k, self.sample_rate, 16000)
            async with hf_engines.stt_semaphore():
                loop = asyncio.get_running_loop()
                text = await loop.run_in_executor(None, self._decode_blocking, pcm_16k)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"❌ [HF STT] Decode failed: {e}", exc_info=True)
            return

        if not self._running or not text:
            return
        self.last_stt_latency_ms = (time.perf_counter() - t0) * 1000
        logger.info(f"🎯 [HF STT Final]: '{text}' (stt_latency={self.last_stt_latency_ms:.1f}ms)")
        self._fire(self.on_speech_final, text)

    def _decode_blocking(self, pcm_16k: bytes) -> str:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            with wave.open(f.name, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_16k)
            return hf_engines.transcribe_wav_file(f.name, self.lang)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _fire(cb, *args) -> None:
        if not cb:
            return
        try:
            res = cb(*args)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception as ex:
            logger.warning(f"HF STT callback error: {ex}")
