"""
hr_voice_agent/asterisk/hf_engines.py

Process-wide Hugging Face / Local Model Holders
===============================================
- STT: AI4Bharat IndicConformer 600M Multilingual (ONNX) — ``ai4bharat/indic-conformer-600m-multilingual``
- TTS: Bodhan AI Indic-Speak (3B Orpheus + SNAC + Vocos @ 24 kHz) — ``bodhan-ai/indic-speak``

Models are loaded ONCE per process (never per call) and shared across every VoiceSession.
When ``HF_STT_MODEL`` / ``HF_TTS_MODEL`` (or the default ``<repo>/models/indic-conformer-600m-multilingual``
and ``<repo>/models/indic-speak`` directories) point to local folders, loading is 100% offline
with zero Hugging Face Hub network requests.

Inference is serialized through async semaphores (``HF_MAX_CONCURRENT_STT`` / ``HF_MAX_CONCURRENT_TTS``).
Heavy imports (torch / transformers / snac / onnxruntime) happen lazily inside loaders so importing
this module is free when ``STT_PROVIDER`` and ``TTS_PROVIDER`` are not ``hf_indic``.
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np

logger = logging.getLogger("asterisk.hf_engines")

HF_PROVIDER_NAMES = ("hf", "hf_indic", "huggingface")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
LOCAL_STT_DEFAULT_DIR = REPO_ROOT / "models" / "indic-conformer-600m-multilingual"
LOCAL_TTS_DEFAULT_DIR = REPO_ROOT / "models" / "indic-speak"
LOCAL_SNAC_DEFAULT_DIR = REPO_ROOT / "models" / "snac_24khz"

STT_MULTILINGUAL_MODEL_ID = "ai4bharat/indic-conformer-600m-multilingual"
TTS_MODEL_ID = "bodhan-ai/indic-speak"
SNAC_MODEL_ID = "hubertsiuzdak/snac_24khz"

# Default bodhan-ai/indic-speak voices per language (from voices.md).
DEFAULT_SPEAKERS = {
    "ta": "Anitha",   # Female (Arun = Male)
    "kn": "Deepika",  # Female (Adarsh = Male)
    "ml": "Lakshmi",  # Female (Kiran = Male)
    "hi": "Kavya",    # Female (Amit = Male)
    "te": "Sravani",  # Female (Vamsi = Male)
    "mr": "Anagha",   # Female (Chinmay = Male)
    "bn": "Ishita",   # Female (Sourav = Male)
    "gu": "Dhara",    # Female (Parth = Male)
    "or": "Itishree",
    "pa": "Kaur",
    "as": "Prastuti",
    "ur": "Saba",
    "en": "Anitha",
}


def is_hf_provider(name: Optional[str]) -> bool:
    return (name or "").strip().lower() in HF_PROVIDER_NAMES


def short_lang(code: Optional[str]) -> str:
    """'ta-IN' / 'ta' / 'TA' -> 'ta'."""
    return (code or "ta").strip().lower().split("-")[0].split("_")[0] or "ta"


def _pick_device() -> str:
    forced = os.getenv("HF_DEVICE", "").strip()
    if forced:
        return forced
    try:
        import torch
        return "cuda:0" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


DEVICE = None  # resolved lazily so torch isn't imported at module import time

_lock = threading.Lock()
_stt_models: Dict[str, Any] = {}
_tts_engine: Optional[Any] = None

# asyncio semaphores must be created inside a running loop -> lazy
_stt_sem: Optional[asyncio.Semaphore] = None
_tts_sem: Optional[asyncio.Semaphore] = None


def get_device() -> str:
    global DEVICE
    if DEVICE is None:
        DEVICE = _pick_device()
    return DEVICE


def stt_semaphore() -> asyncio.Semaphore:
    global _stt_sem
    if _stt_sem is None:
        _stt_sem = asyncio.Semaphore(int(os.getenv("HF_MAX_CONCURRENT_STT", "2")))
    return _stt_sem


def tts_semaphore() -> asyncio.Semaphore:
    global _tts_sem
    if _tts_sem is None:
        _tts_sem = asyncio.Semaphore(int(os.getenv("HF_MAX_CONCURRENT_TTS", "1")))
    return _tts_sem


def _resolve_stt_target() -> str:
    configured = os.getenv("HF_STT_MODEL", "").strip()
    if configured:
        return configured
    if LOCAL_STT_DEFAULT_DIR.is_dir():
        return str(LOCAL_STT_DEFAULT_DIR)
    return STT_MULTILINGUAL_MODEL_ID


def _resolve_tts_target() -> str:
    configured = os.getenv("HF_TTS_MODEL", "").strip()
    if configured:
        return configured
    if LOCAL_TTS_DEFAULT_DIR.is_dir():
        return str(LOCAL_TTS_DEFAULT_DIR)
    return TTS_MODEL_ID


def _resolve_snac_target() -> str:
    configured = os.getenv("HF_TTS_SNAC_MODEL", "").strip()
    if configured:
        return configured
    if LOCAL_SNAC_DEFAULT_DIR.is_dir():
        return str(LOCAL_SNAC_DEFAULT_DIR)
    return SNAC_MODEL_ID


def _load_module_from_file(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec from {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------- STT
def stt_backend() -> str:
    return os.getenv("HF_STT_BACKEND", "multilingual").strip().lower()


def get_stt_model(lang: str = "ta"):
    """Load (once) and return ai4bharat/indic-conformer-600m-multilingual ONNX model."""
    key = "multi"
    with _lock:
        if key in _stt_models:
            return _stt_models[key]

        device = get_device()
        decoder = os.getenv("HF_STT_DECODER", "ctc").strip().lower()
        target = _resolve_stt_target()
        local_onnx_py = Path(target) / "model_onnx.py"

        if os.path.isdir(target) and local_onnx_py.is_file():
            # Bypass model_onnx.from_pretrained() which calls snapshot_download() even offline
            logger.info(f"⏳ [HF STT] Loading local IndicConformer ONNX from {target} on {device} ...")
            mod = _load_module_from_file("indic_conformer_local_onnx", local_onnx_py)
            cfg = mod.IndicASRConfig(ts_folder=target)
            model = mod.IndicASRModel(cfg)
        else:
            from transformers import AutoModel

            token = os.getenv("HF_TOKEN") or None
            logger.info(f"⏳ [HF STT] Loading {target} on {device} (Hugging Face) ...")
            model = AutoModel.from_pretrained(target, trust_remote_code=True, token=token)

        try:
            model = model.to(device)
        except Exception:
            pass  # ONNX wrapper runs via onnxruntime InferenceSession
        try:
            model.eval()
        except Exception:
            pass

        _stt_models[key] = model
        logger.info(f"✅ [HF STT] {target} ready (decoder={decoder}).")
        return model


def _read_wav_16k(path: str):
    """16 kHz mono int16 wav -> float32 torch tensor of shape (1, samples)."""
    import wave
    import torch

    with wave.open(path, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return torch.from_numpy(arr).unsqueeze(0)


def transcribe_wav_file(path: str, lang: str) -> str:
    """Blocking transcription of a 16 kHz mono wav file. Run in an executor."""
    import torch

    model = get_stt_model(lang)
    decoder = os.getenv("HF_STT_DECODER", "ctc").strip().lower()
    wav = _read_wav_16k(path)
    with torch.inference_mode():
        out = model(wav, short_lang(lang), decoder)
    if isinstance(out, (list, tuple)):
        out = out[0] if out else ""
    return str(out or "").strip()


# --------------------------------------------------------------------- TTS (bodhan-ai/indic-speak)
def get_tts_engine():
    """Load (once) bodhan-ai/indic-speak TTS (Llama-3.2 3B + SNAC + Vocos @ 24 kHz)."""
    global _tts_engine
    with _lock:
        if _tts_engine is not None:
            return _tts_engine

        target = _resolve_tts_target()
        snac_target = _resolve_snac_target()
        device = get_device()
        token = os.getenv("HF_TOKEN") or None

        model_dir = Path(target)
        if not model_dir.is_dir():
            from huggingface_hub import snapshot_download

            logger.info(f"⏳ [HF TTS] Downloading {target} via Hugging Face Hub ...")
            downloaded = snapshot_download(repo_id=target, token=token)
            model_dir = Path(downloaded)

        inference_py = model_dir / "inference.py"
        if not inference_py.is_file():
            raise FileNotFoundError(
                f"Expected bodhan-ai/indic-speak inference.py in {model_dir}, but it was not found."
            )

        if str(model_dir) not in sys.path:
            sys.path.insert(0, str(model_dir))

        logger.info(f"⏳ [HF TTS] Loading bodhan-ai/indic-speak from {model_dir} on {device} ...")
        mod = _load_module_from_file("bodhan_indic_speak_inference", inference_py)
        mod.SNAC_REPO = snac_target
        tts = mod.TTS(model=str(model_dir), device=device)

        _tts_engine = tts
        logger.info(f"✅ [HF TTS] bodhan-ai/indic-speak ready (sample_rate={tts.sample_rate}).")
        return _tts_engine


# Alias kept for compatibility with callers/tests referencing the older helper name
def get_tts_bundle():
    return get_tts_engine()


def synthesize_blocking(
    text: str,
    speaker: str = "Anitha",
    pace: str = "moderate",  # accepted for interface parity with callers/tests
    style: Optional[str] = None,
) -> Tuple[np.ndarray, int]:
    """Blocking synthesis. Returns (float32 mono audio, 24000 Hz sample rate). Run in an executor."""
    tts = get_tts_engine()
    resolved_style = os.getenv("HF_TTS_STYLE", "").strip() if style is None else style.strip()
    temperature = float(os.getenv("HF_TTS_TEMPERATURE", "0.6"))
    top_p = float(os.getenv("HF_TTS_TOP_P", "0.9"))
    top_k = int(os.getenv("HF_TTS_TOP_K", "50"))
    max_new_tokens = int(os.getenv("HF_TTS_MAX_NEW_TOKENS", "2520"))
    seed_raw = os.getenv("HF_TTS_SEED", "1234").strip()
    seed = int(seed_raw) if seed_raw else None

    audio = tts(
        text,
        speaker=speaker,
        style=resolved_style,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        max_new_tokens=max_new_tokens,
        seed=seed,
    )
    return np.asarray(audio, dtype=np.float32), int(getattr(tts, "sample_rate", 24000))


# ------------------------------------------------------------------ warmup
def warmup(lang: str = "ta", stt: bool = True, tts: bool = True) -> None:
    """Blocking. Call once at process start so the first caller doesn't pay the load time."""
    if stt:
        get_stt_model(lang)
    if tts:
        get_tts_engine()
        try:
            speaker = os.getenv("HF_TTS_SPEAKER") or DEFAULT_SPEAKERS.get(short_lang(lang), "Anitha")
            synthesize_blocking("வணக்கம்", speaker=speaker)
        except Exception as e:
            logger.warning(f"[HF TTS] warm-up synthesis skipped: {e}")
