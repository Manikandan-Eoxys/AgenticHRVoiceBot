"""
hr_voice_agent_asterisk_pipeline/services/indic_translator.py

Local IndicTrans2 Bidirectional Translator (200M Distilled)
===========================================================
Uses:
  - ai4bharat/indictrans2-indic-en-dist-200M  (Indic -> English)
  - ai4bharat/indictrans2-en-indic-dist-200M  (English -> Indic)

Runs in-process via asyncio.to_thread with cached model singletons so
Asterisk's real-time audio loop is never blocked.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional, Tuple, cast

logger = logging.getLogger("services.indic_translator")

FLORES_LANG_MAP: Dict[str, str] = {
    "en": "eng_Latn",
    "kn": "kan_Knda",
    "hi": "hin_Deva",
    "ta": "tam_Taml",
    "te": "tel_Telu",
    "ml": "mal_Mlym",
    "mr": "mar_Deva",
    "bn": "ben_Beng",
    "gu": "guj_Gujr",
    "pa": "pan_Guru",
    "or": "ory_Orya",
    "od": "ory_Orya",
    "as": "asm_Beng",
    "ur": "urd_Arab",
}

_LOAD_LOCK = threading.Lock()
_INFER_LOCK = asyncio.Lock()
_LOADED_MODELS: Dict[str, Tuple[Any, Any]] = {}
_PROCESSOR: Any = None


PHONETIC_DIGIT_MAP: Dict[str, str] = {
    # Tamil phonetic English digits
    "ஜீரோ": "0", "சீரோ": "0", "ஸீரோ": "0",
    "ஒன்": "1", "வன்": "1",
    "டூ": "2", "டு": "2",
    "த்ரீ": "3", "திரீ": "3",
    "ஃபோர்": "4", "போர்": "4",
    "ஃபைவ்": "5", "பைவ்": "5",
    "சிக்ஸ்": "6",
    "செவன்": "7",
    "எய்ட்": "8",
    "நைன்": "9",
    # Kannada phonetic English digits
    "ಜೀರೋ": "0", "ಜಝೀರೋ": "0", "ಜೀೋ": "0",
    "ಒನ್": "1", "ವನ್": "1",
    "ಟೂ": "2",
    "ತ್ರೀ": "3",
    "ಫೋರ್": "4",
    "ಫೈವ್": "5",
    "ಸಿಕ್ಸ್": "6",
    "ಸೆವೆನ್": "7",
    "ಎಯ್ಟ್": "8",
    "ನೈನ್": "9",
    # Hindi phonetic English digits
    "जीरो": "0", "ज़ीरो": "0",
    "वन": "1",
    "टू": "2",
    "थ्री": "3",
    "फोर": "4",
    "फाइव": "5",
    "सिक्स": "6",
    "सेवन": "7",
    "एट": "8",
    "नाइन": "9",
}


def _normalize_phonetic_digits(text: str) -> str:
    """Replaces phonetic Indic transcriptions of English digit words with ASCII digits."""
    if not text:
        return text
    tokens = text.split()
    changed = False
    out = []
    for tok in tokens:
        stripped = tok.strip(".,!?;:")
        if stripped in PHONETIC_DIGIT_MAP:
            out.append(PHONETIC_DIGIT_MAP[stripped])
            changed = True
        else:
            out.append(tok)
    return " ".join(out) if changed else text


def to_flores_code(lang: str) -> str:
    cleaned = (lang or "en").strip()
    if "_" in cleaned:
        return cleaned
    short = cleaned.split("-", 1)[0].lower()
    return FLORES_LANG_MAP.get(short, "eng_Latn")


def _get_processor() -> Any:
    global _PROCESSOR
    if _PROCESSOR is None:
        from IndicTransToolkit.processor import IndicProcessor
        _PROCESSOR = IndicProcessor(inference=True)
    return _PROCESSOR


def load_indictrans2_model(model_dir: str) -> Tuple[Any, Any]:
    """Loads and caches (tokenizer, model) for an IndicTrans2 directory."""
    resolved = os.path.abspath(model_dir)
    if resolved in _LOADED_MODELS:
        return _LOADED_MODELS[resolved]

    with _LOAD_LOCK:
        if resolved in _LOADED_MODELS:
            return _LOADED_MODELS[resolved]

        import torch
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

        device = "cuda" if torch.cuda.is_available() else "cpu"
        t0 = time.perf_counter()
        logger.info(f"🌐 [IndicTrans2] Loading model from {resolved} on {device}...")

        local_only = os.path.isdir(model_dir)
        tokenizer = AutoTokenizer.from_pretrained(
            model_dir,
            trust_remote_code=True,
            local_files_only=local_only,
        )
        model = cast(Any, AutoModelForSeq2SeqLM).from_pretrained(
            model_dir,
            trust_remote_code=True,
            local_files_only=local_only,
        ).to(device)
        model.eval()
        _get_processor()

        _LOADED_MODELS[resolved] = (tokenizer, model)
        logger.info(f"✅ [IndicTrans2] Loaded in {time.perf_counter() - t0:.2f}s")
        return tokenizer, model


def _translate_sync(model_dir: str, text: str, src_tag: str, tgt_tag: str) -> str:
    import torch

    if not text or not text.strip() or src_tag == tgt_tag:
        return text

    tokenizer, model = load_indictrans2_model(model_dir)
    ip = _get_processor()
    device = next(model.parameters()).device

    batch = ip.preprocess_batch([text.strip()], src_lang=src_tag, tgt_lang=tgt_tag)
    inputs = tokenizer(
        batch,
        truncation=True,
        padding="longest",
        return_tensors="pt",
        return_attention_mask=True,
    ).to(device)

    with torch.no_grad():
        generated_tokens = model.generate(
            **inputs,
            use_cache=False,
            min_length=0,
            max_length=256,
            num_beams=1,
            do_sample=False,
        )

    decoded = tokenizer.batch_decode(
        generated_tokens.detach().cpu().tolist(),
        skip_special_tokens=True,
        clean_up_tokenization_spaces=True,
    )
    translations = ip.postprocess_batch(decoded, lang=tgt_tag)
    return (translations[0] if translations else text).strip()


class IndicTrans2Translator:
    """
    Bidirectional translator using local IndicTrans2-200M models.
    """

    def __init__(
        self,
        en_indic_dir: str = "/home/eoxys/Downloads/indictrans2-en-indic-dist-200M",
        indic_en_dir: str = "/home/eoxys/Downloads/indictrans2-indic-en-dist-200M",
        target_lang: str = "kn",
        enabled: bool = True,
    ) -> None:
        self.en_indic_dir = en_indic_dir
        self.indic_en_dir = indic_en_dir
        self.target_lang = to_flores_code(target_lang)
        self.source_lang = "eng_Latn"
        self.enabled = enabled and self.target_lang != self.source_lang

    @property
    def is_active(self) -> bool:
        return self.enabled and self.target_lang != self.source_lang

    async def to_english(self, text: str) -> str:
        if not self.is_active or not text or not text.strip():
            return text
        normalized = _normalize_phonetic_digits(text)
        # If normalization already yielded pure ASCII digits/words, skip model call
        if normalized != text and normalized.isascii():
            return normalized
        t0 = time.perf_counter()
        try:
            async with _INFER_LOCK:
                out = await asyncio.to_thread(
                    _translate_sync, self.indic_en_dir, normalized, self.target_lang, self.source_lang
                )
            logger.debug(
                f"🌐 [IndicTrans2 {self.target_lang}->en ({(time.perf_counter()-t0)*1000:.0f}ms)]: '{text}' => '{out}'"
            )
            return out or normalized
        except Exception as exc:
            logger.warning(f"⚠️ [IndicTrans2 to_english error]: {exc}")
            return text

    async def to_target(self, text: str) -> str:
        if not self.is_active or not text or not text.strip():
            return text
        t0 = time.perf_counter()
        try:
            async with _INFER_LOCK:
                out = await asyncio.to_thread(
                    _translate_sync, self.en_indic_dir, text, self.source_lang, self.target_lang
                )
            logger.debug(
                f"🌐 [IndicTrans2 en->{self.target_lang} ({(time.perf_counter()-t0)*1000:.0f}ms)]: '{text}' => '{out}'"
            )
            return out or text
        except Exception as exc:
            logger.warning(f"⚠️ [IndicTrans2 to_target error]: {exc}")
            return text

    async def close(self) -> None:
        return None

