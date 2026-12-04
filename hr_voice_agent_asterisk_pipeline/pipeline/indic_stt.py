"""
hr_voice_agent_asterisk_pipeline/pipeline/indic_stt.py

In-Process Local IndicConformer Speech-to-Text (STT) Client
===========================================================
Buffers 8 kHz PCM audio from Asterisk AudioSocket, performs client-side RMS VAD
and silence endpointing, resamples utterances to 16 kHz, and runs
IndicConformer-600M inference directly in-process (via asyncio.to_thread).
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Optional, cast

import numpy as np

from audio.resample import resample_pcm

logger = logging.getLogger("pipeline.indic_stt")

LANG_MAP = {
    "en-US": "en",
    "en-IN": "en",
    "hi-IN": "hi",
    "ta-IN": "ta",
    "kn-IN": "kn",
    "te-IN": "te",
    "ml-IN": "ml",
    "mr-IN": "mr",
    "bn-IN": "bn",
    "gu-IN": "gu",
    "pa-IN": "pa",
    "or-IN": "or",
    "od-IN": "or",
}

_LOAD_LOCK = threading.Lock()
_INFER_LOCK = asyncio.Lock()
_LOADED_MODELS: Dict[str, Any] = {}


def normalize_indic_lang(code: str) -> str:
    cleaned = (code or "hi").strip()
    if cleaned in LANG_MAP:
        return LANG_MAP[cleaned]
    if "-" in cleaned:
        return cleaned.split("-", 1)[0].lower()
    return cleaned.lower()


def load_indic_conformer(model_dir: str) -> Any:
    """Loads and caches IndicConformer-600M once per process."""
    resolved = os.path.abspath(model_dir)
    if resolved in _LOADED_MODELS:
        return _LOADED_MODELS[resolved]

    with _LOAD_LOCK:
        if resolved in _LOADED_MODELS:
            return _LOADED_MODELS[resolved]

        import torch
        from transformers import AutoModel

        device = "cuda" if torch.cuda.is_available() else "cpu"
        t0 = time.perf_counter()
        logger.info(f"🎙️ [IndicConformer STT] Loading model from {resolved} on {device}...")

        if os.path.isdir(model_dir):
            onnx_mod_path = os.path.join(model_dir, "model_onnx.py")
            spec = importlib.util.spec_from_file_location("indic_conformer_onnx", onnx_mod_path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Could not load {onnx_mod_path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            model = mod.IndicASRModel(mod.IndicASRConfig(ts_folder=model_dir))
        else:
            model = cast(Any, AutoModel).from_pretrained(model_dir, trust_remote_code=True)

        model.eval()
        model.to(device)
        _LOADED_MODELS[resolved] = model
        logger.info(f"✅ [IndicConformer STT] Model loaded in {time.perf_counter() - t0:.2f}s")
        return model


def _transcribe_sync(model: Any, pcm_16k: bytes, lang: str, decoder: str) -> str:
    import torch

    samples = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        return ""
    device = next(model.parameters(), torch.empty(0)).device if any(True for _ in model.parameters()) else "cpu"
    wav = torch.from_numpy(samples).unsqueeze(0).to(device)
    with torch.no_grad():
        result = model(wav, lang, decoder)
    if isinstance(result, (list, tuple)):
        return str(result[0] if result else "").strip()
    return str(result or "").strip()


class IndicConformerSTT:
    """
    Drop-in replacement for StreamingSTTClient backed by in-process IndicConformer-600M.
    """

    def __init__(
        self,
        model_dir: str = "/home/eoxys/Downloads/indic-conformer-600m-multilingual",
        sample_rate: int = 8000,
        language: str = "hi",
        decoder: str = "ctc",
        endpointing_ms: int = 450,
        vad_threshold: float = 400.0,
        min_speech_frames: int = 5,
        min_utterance_bytes: int = 4800,
        on_speech_started: Optional[Callable[[], Any]] = None,
        on_interim: Optional[Callable[[str], Any]] = None,
        on_final: Optional[Callable[[str, bool], Any]] = None,
        on_speech_final: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.model_dir = model_dir
        self.sample_rate = sample_rate
        self.language = normalize_indic_lang(language)
        self.decoder = (decoder or "ctc").strip().lower()
        self.endpointing_ms = endpointing_ms
        self._vad_threshold = vad_threshold
        self._min_speech_frames = min_speech_frames
        self._min_utterance_bytes = min_utterance_bytes

        self.on_speech_started = on_speech_started
        self.on_interim = on_interim
        self.on_final = on_final
        self.on_speech_final = on_speech_final

        self._model: Any = None
        self._running = False

        self._audio_buffer = bytearray()
        self._is_speaking = False
        self._speech_frames_count = 0
        self._silence_frames_count = 0
        self._flush_timer_task: Optional[asyncio.Task] = None
        self.last_stt_latency_ms: float = 0.0

    def _dispatch(self, callback: Optional[Callable[..., Any]], *args: Any, label: str = "") -> None:
        if not callback:
            return
        try:
            res = callback(*args)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception as exc:
            logger.warning(f"Error in {label or 'IndicSTT'} callback: {exc}")

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._model = await asyncio.to_thread(load_indic_conformer, self.model_dir)
        logger.info(
            f"🎙️ [IndicConformer STT] Ready in-process (lang={self.language}, decoder={self.decoder})"
        )

    async def send_audio(
        self,
        pcm_bytes: bytes,
        threshold_override: Optional[float] = None,
    ) -> None:
        if not self._running or not pcm_bytes:
            return

        if len(pcm_bytes) >= 2:
            samples = np.frombuffer(pcm_bytes, dtype=np.int16)
            rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if len(samples) > 0 else 0.0
        else:
            rms = 0.0

        threshold = threshold_override if threshold_override is not None else self._vad_threshold
        if rms > threshold:
            self._speech_frames_count += 1
            self._silence_frames_count = 0
            if self._flush_timer_task and not self._flush_timer_task.done():
                self._flush_timer_task.cancel()
                self._flush_timer_task = None

            if not self._is_speaking and self._speech_frames_count >= self._min_speech_frames:
                self._is_speaking = True
                self._dispatch(self.on_speech_started, label="on_speech_started")

            self._audio_buffer.extend(pcm_bytes)
        elif self._is_speaking:
            self._silence_frames_count += 1
            self._audio_buffer.extend(pcm_bytes)

            silence_ms = self._silence_frames_count * 20
            if silence_ms >= self.endpointing_ms and (
                self._flush_timer_task is None or self._flush_timer_task.done()
            ):
                self._flush_timer_task = asyncio.create_task(self._flush_utterance())
        else:
            self._speech_frames_count = 0

    async def _flush_utterance(self) -> None:
        pcm_8k = bytes(self._audio_buffer)
        self._audio_buffer.clear()
        self._is_speaking = False
        self._speech_frames_count = 0
        self._silence_frames_count = 0

        if len(pcm_8k) < self._min_utterance_bytes or self._model is None:
            return

        pcm_16k = resample_pcm(pcm_8k, in_rate=self.sample_rate, out_rate=16000)
        t0 = time.perf_counter()
        try:
            async with _INFER_LOCK:
                transcript = await asyncio.to_thread(
                    _transcribe_sync, self._model, pcm_16k, self.language, self.decoder
                )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error(f"❌ [IndicConformer STT] Inference failed: {exc}")
            return

        self.last_stt_latency_ms = (time.perf_counter() - t0) * 1000.0
        noise_tokens = {"ಹ", "ಹಾ", "ಹ್", "ಹ್ಞ", "ಹ್ಞೂ", "ಹಂ", "ಆ", "ಅ", "ಉ", "ம்", "அ", "ஆ", "uh", "um", "hm", "hmm"}
        if transcript and len(transcript) >= 2 and transcript.lower() not in noise_tokens:
            logger.info(f"📝 [IndicConformer STT ({self.last_stt_latency_ms:.0f}ms)]: '{transcript}'")
            self._dispatch(self.on_final, transcript, True, label="on_final")
            self._dispatch(self.on_speech_final, transcript, label="on_speech_final")
        elif transcript:
            logger.debug(f"🔇 [IndicConformer STT] Ignored short/noise transcript: '{transcript}'")

    def reset(self) -> None:
        """Clears any buffered audio and resets VAD state (e.g. while agent is speaking)."""
        self._audio_buffer.clear()
        self._is_speaking = False
        self._speech_frames_count = 0
        self._silence_frames_count = 0
        if self._flush_timer_task and not self._flush_timer_task.done():
            self._flush_timer_task.cancel()
            self._flush_timer_task = None

    async def close(self) -> None:
        self._running = False
        if self._flush_timer_task and not self._flush_timer_task.done():
            self._flush_timer_task.cancel()
