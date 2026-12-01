"""
hr_voice_agent/asterisk/hf_engines.py

Process-wide Hugging Face model holders (AI4Bharat Indic STT + Indic Parler-TTS)
================================================================================
These models are large, so they are loaded ONCE per process (not once per call)
and shared by every VoiceSession. Models are pulled straight from the Hugging Face
Hub with ``from_pretrained`` and cached in ~/.cache/huggingface - no manual download.

Inference is serialized through a small semaphore so 30 simultaneous calls do not
all hit the GPU at once (tune with HF_MAX_CONCURRENT_STT / HF_MAX_CONCURRENT_TTS).

Heavy imports (torch / nemo / parler_tts) happen lazily inside the loaders so that
importing this module is free when the provider is not "hf_indic".
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import threading
from typing import Any, Dict, Optional, Tuple

import numpy as np

logger = logging.getLogger("asterisk.hf_engines")

HF_PROVIDER_NAMES = ("hf", "hf_indic", "huggingface")

# IndicConformer: one hybrid CTC/RNNT checkpoint per language.
STT_MODEL_TEMPLATE = "ai4bharat/indicconformer_stt_{lang}_hybrid_ctc_rnnt_large"
TTS_MODEL_ID = "ai4bharat/indic-parler-tts"

# STT backends:
#   "multilingual" (default) - ai4bharat/indic-conformer-600m-multilingual via transformers
#                              (trust_remote_code + onnxruntime). One model for all 22 languages,
#                              works with stock pip packages, NO NeMo fork needed.
#   "nemo"                   - per-language ai4bharat/indicconformer_stt_<lang>_hybrid_ctc_rnnt_large.
#                              These checkpoints only load with AI4Bharat's NeMo fork
#                              (github.com/AI4Bharat/NeMo, branch nemo-v2); stock nemo_toolkit fails
#                              with "KeyError: 'dir'".
STT_BACKEND_DEFAULT = "multilingual"
STT_MULTILINGUAL_MODEL_ID = "ai4bharat/indic-conformer-600m-multilingual"

# Default Indic Parler-TTS speakers per language (check the model card for the full list).
DEFAULT_SPEAKERS = {
    "ta": "Jaya",
    "kn": "Anu",
    "ml": "Anjali",
    "hi": "Rohit",
    "te": "Lalitha",
    "mr": "Sanjay",
    "bn": "Aditi",
    "gu": "Neha",
    "en": "Mary",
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
_tts_bundle: Optional[Tuple[Any, Any, Any]] = None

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


# --------------------------------------------------------------------- STT
def stt_backend() -> str:
    return os.getenv("HF_STT_BACKEND", STT_BACKEND_DEFAULT).strip().lower()


def _load_nemo_model(model_id: str):
    """
    Restore the .nemo checkpoint from a Hub repo (backend "nemo").

    NeMo's own from_pretrained("<repo>") only works when the repo holds "<repo-name>.nemo";
    AI4Bharat names the file differently, so we locate the .nemo file ourselves.
    NOTE: these checkpoints need AI4Bharat's NeMo fork - with stock nemo_toolkit the
    restore fails with "KeyError: 'dir'". The real error is always re-raised (never masked).
    """
    import torch
    import nemo.collections.asr as nemo_asr  # heavy import
    from huggingface_hub import snapshot_download

    local_dir = snapshot_download(repo_id=model_id, token=os.getenv("HF_TOKEN") or None)
    nemo_files = sorted(glob.glob(os.path.join(local_dir, "**", "*.nemo"), recursive=True))
    if not nemo_files:
        raise FileNotFoundError(f"No .nemo file found in {local_dir}")
    logger.info(f"[HF STT] Restoring {os.path.basename(nemo_files[0])}")
    try:
        return nemo_asr.models.ASRModel.restore_from(
            restore_path=nemo_files[0], map_location=torch.device(get_device())
        )
    except Exception as e:
        raise RuntimeError(
            f"Could not load {model_id} with the installed NeMo ({e}). These per-language checkpoints "
            "need AI4Bharat's NeMo fork (github.com/AI4Bharat/NeMo, branch nemo-v2). "
            "Use HF_STT_BACKEND=multilingual instead (no fork needed)."
        ) from e


def get_stt_model(lang: str):
    """Load (once) and return the STT model. Backend 'multilingual' shares ONE model for all languages."""
    backend = stt_backend()
    key = "multi" if backend == "multilingual" else short_lang(lang)
    with _lock:
        if key in _stt_models:
            return _stt_models[key]

        device = get_device()
        decoder = os.getenv("HF_STT_DECODER", "ctc").strip().lower()  # "ctc" (fast) | "rnnt" (more accurate)

        if backend == "multilingual":
            from transformers import AutoModel

            model_id = os.getenv("HF_STT_MODEL") or STT_MULTILINGUAL_MODEL_ID
            logger.info(f"⏳ [HF STT] Loading {model_id} on {device} (multilingual, remote code) ...")
            model = AutoModel.from_pretrained(model_id, trust_remote_code=True)
            try:
                model = model.to(device)
            except Exception:
                pass  # ONNX-backed wrapper may not implement .to()
            try:
                model.eval()
            except Exception:
                pass
        else:
            model_id = os.getenv("HF_STT_MODEL") or STT_MODEL_TEMPLATE.format(lang=short_lang(lang))
            logger.info(f"⏳ [HF STT] Loading {model_id} on {device} (NeMo) ...")
            model = _load_nemo_model(model_id).to(device).eval()
            try:
                model.cur_decoder = decoder
            except Exception:
                pass
            try:
                model.change_decoding_strategy(decoder_type=decoder)
            except Exception as e:
                logger.debug(f"[HF STT] change_decoding_strategy skipped: {e}")

        _stt_models[key] = model
        logger.info(f"✅ [HF STT] {model_id} ready (backend={backend}, decoder={decoder}).")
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
    model = get_stt_model(lang)

    if stt_backend() == "multilingual":
        import torch

        decoder = os.getenv("HF_STT_DECODER", "ctc").strip().lower()
        wav = _read_wav_16k(path)
        with torch.inference_mode():
            out = model(wav, short_lang(lang), decoder)
        if isinstance(out, (list, tuple)):
            out = out[0] if out else ""
        return str(out or "").strip()

    out = model.transcribe([path], batch_size=1)
    # NeMo versions differ: list[str] | list[Hypothesis] | (best, all) tuple
    if isinstance(out, tuple):
        out = out[0]
    first = out[0] if out else ""
    if isinstance(first, (list, tuple)):
        first = first[0] if first else ""
    return (getattr(first, "text", first) or "").strip()


# --------------------------------------------------------------------- TTS
def get_tts_bundle():
    """Load (once) Indic Parler-TTS. Returns (model, prompt_tokenizer, description_tokenizer)."""
    global _tts_bundle
    with _lock:
        if _tts_bundle is not None:
            return _tts_bundle

        import torch
        from parler_tts import ParlerTTSForConditionalGeneration
        from transformers import AutoTokenizer

        device = get_device()
        dtype_name = os.getenv("HF_TTS_DTYPE", "auto").strip().lower()
        if dtype_name == "auto":
            dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
        else:
            dtype = {"fp32": torch.float32, "float32": torch.float32,
                     "fp16": torch.float16, "float16": torch.float16,
                     "bf16": torch.bfloat16, "bfloat16": torch.bfloat16}.get(dtype_name, torch.float32)

        model_id = os.getenv("HF_TTS_MODEL", TTS_MODEL_ID)
        logger.info(f"⏳ [HF TTS] Loading {model_id} on {device} ({dtype}) ...")
        model = ParlerTTSForConditionalGeneration.from_pretrained(model_id, torch_dtype=dtype).to(device)
        model.eval()
        # Indic Parler-TTS uses TWO tokenizers: one for the prompt, one for the description.
        prompt_tok = AutoTokenizer.from_pretrained(model_id)
        desc_tok = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)

        _tts_bundle = (model, prompt_tok, desc_tok)
        logger.info(f"✅ [HF TTS] {model_id} ready (sampling_rate={model.config.sampling_rate}).")
        return _tts_bundle


def build_description(speaker: str, pace: str = "moderate") -> str:
    return (
        f"{speaker}'s voice is clear and natural with a {pace} speed and pitch, "
        f"slightly expressive. The recording is of very high quality, very close up, "
        f"with almost no background noise."
    )


def synthesize_blocking(text: str, speaker: str, pace: str = "moderate") -> Tuple[np.ndarray, int]:
    """Blocking synthesis. Returns (float32 mono audio, model sampling rate). Run in an executor."""
    import torch

    model, prompt_tok, desc_tok = get_tts_bundle()
    device = get_device()
    desc = desc_tok(build_description(speaker, pace), return_tensors="pt").to(device)
    prompt = prompt_tok(text, return_tensors="pt").to(device)

    # Fixed seed -> the same speaker sounds the same from sentence to sentence.
    seed = int(os.getenv("HF_TTS_SEED", "0"))
    torch.manual_seed(seed)
    with torch.inference_mode():
        gen = model.generate(
            input_ids=desc.input_ids,
            attention_mask=desc.attention_mask,
            prompt_input_ids=prompt.input_ids,
            prompt_attention_mask=prompt.attention_mask,
        )
    audio = gen.float().cpu().numpy().squeeze()
    return audio.astype(np.float32), int(model.config.sampling_rate)


# ------------------------------------------------------------------ warmup
def warmup(lang: str = "ta", stt: bool = True, tts: bool = True) -> None:
    """Blocking. Call once at process start so the first caller doesn't pay the load time."""
    if stt:
        get_stt_model(lang)
    if tts:
        get_tts_bundle()
        try:  # one tiny generation warms CUDA kernels
            synthesize_blocking("ok", DEFAULT_SPEAKERS.get(short_lang(lang), "Jaya"))
        except Exception as e:
            logger.warning(f"[HF TTS] warm-up synthesis skipped: {e}")

