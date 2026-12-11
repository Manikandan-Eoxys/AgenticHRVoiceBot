"""
hr_voice_agent/asterisk/voice_session.py

Active Call Session Orchestrator for Asterisk Telephony
======================================================
Manages full lifecycle of one live phone call:
  - AudioSocket bidirectional streaming (8kHz PCM)
  - Deepgram streaming STT + VAD barge-in detection
  - Streaming TTS with sentence pipelining
  - VoiceController 12-state FSM transitions & GlobalMonitor telemetry
  - Domain Goal execution, Caller Verification, DTMF fallback
  - External RAG retrieval + latency filler audio
  - Fallback LLM / local Ollama chat stream
  - Local call recording & clean session teardown
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import wave
from collections import deque
from datetime import date, datetime
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

import numpy as np

# Asterisk LLM types used by tools and FallbackLLM
from models.llm_types import ChatContext, ChatMessage

from config import (
    STT_API_KEY,
    STT_MODEL,
    STT_LANGUAGE,
    STT_PROVIDER,
    TTS_API_KEY,
    TTS_PROVIDER,
    TTS_MODEL,
    TTS_VOICE,
    MULTI_STT_API_KEY,
    MULTI_STT_MODEL,
    MULTI_STT_LANGUAGE,
    MULTI_TTS_API_KEY,
    MULTI_TTS_MODEL,
    MULTI_TTS_SPEAKER,
    MULTI_TTS_LANGUAGE_CODE,
    MULTI_TTS_PACE,
    TRANSLATOR_API_KEY,
    TRANSLATOR_MODEL,
    TRANSLATION_MODE,
    TRANSLATION_NUMERALS_FORMAT,
    TRANSLATION_ENABLED,
    PRIMARY_LANGUAGE,
    DEEPGRAM_LANGUAGE,
    SARVAM_LANGUAGE_CODE,
    OLLAMA_MODEL,
    OLLAMA_BASE_URL,
    RAG_TIMEOUT,
    RAG_FILLER_DELAY,
    RAG_MAX_CONTEXT_CHARS,
    RAG_FILLER_MODE,
    ARI_URL,
)
from controllers.agentVoiceController import AsteriskVoiceController, ControllerState
from controllers.global_monitor_fsm import report_agent_event
from models.ollama_llm import OllamaLLM, FallbackLLM
from services.rag_retriever_service import (
    RagConfig,
    HttpRetriever,
    validate_rag_url,
    load_knowledge_base_config,
    needs_rag,
    clean_snippets,
    build_context_message,
    RagFiller,
    load_clips,
)
from session.call_session import CallSession
from audio.audiosocket import (
    AudioSocketWriterQueue,
    read_packet,
    TYPE_AUDIO,
    TYPE_HANGUP,
    TYPE_UUID,
)
from pipeline.stt_client import StreamingSTTClient
from pipeline.sarvam_stt import SarvamStreamingSTT
from models.llm_selector import build_llm, build_llm_from_config, get_llm_choice
from pipeline.tts_client import StreamingTTSClient
from services.translator import SarvamTranslator
from session.context import (
    AsteriskJobContext,
    AsteriskRunContext,
    PlayoutHandle,
)
from session.base import BaseTelephonySession
from security.tool_guardrails import default_tool_guardrail

logger = logging.getLogger("asterisk.voice_session")

# DTMF frequencies for in-band detector
DTMF_FREQS_ROW = [697, 770, 852, 941]
DTMF_FREQS_COL = [1209, 1336, 1477, 1633]
DTMF_GRID = [
    ["1", "2", "3", "A"],
    ["4", "5", "6", "B"],
    ["7", "8", "9", "C"],
    ["*", "0", "#", "D"],
]


class InBandDtmfDetector8k:
    """Goertzel algorithm DTMF detector tuned for 8kHz telephony PCM."""

    def __init__(self, sample_rate: int = 8000, block_size: int = 160):
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.all_freqs = DTMF_FREQS_ROW + DTMF_FREQS_COL
        self.coeffs = {}
        for f in self.all_freqs:
            k = int(0.5 + (block_size * f) / sample_rate)
            omega = (2.0 * np.pi * k) / block_size
            self.coeffs[f] = 2.0 * np.cos(omega)
        self.last_detected: str | None = None
        self.hit_count = 0
        self.silence_count = 0

    def process_block(self, samples: np.ndarray) -> str | None:
        if len(samples) < self.block_size:
            return None
        s = samples.astype(np.float32)
        rms = np.sqrt(np.mean(s**2))

        # Gate 1: RMS floor.  Real DTMF tones are loud full-power sinusoids.
        if rms < 1800:
            self.silence_count += 1
            if self.silence_count >= 2:
                self.last_detected = None
                self.hit_count = 0
            return None
        self.silence_count = 0

        # Compute Goertzel power for each of the 8 DTMF frequencies.
        powers = {}
        for f in self.all_freqs:
            coeff = self.coeffs[f]
            sp, sp2 = 0.0, 0.0
            for val in s:
                sc = val + coeff * sp - sp2
                sp2, sp = sp, sc
            powers[f] = sp2 * sp2 + sp * sp - coeff * sp * sp2

        best_row_f = max(DTMF_FREQS_ROW, key=lambda f: powers[f])
        best_col_f = max(DTMF_FREQS_COL, key=lambda f: powers[f])
        p_row = powers[best_row_f]
        p_col = powers[best_col_f]

        # Gate 2: row/col balance — both tones must be comparably strong.
        if not (0.15 < p_row / (p_col + 1e-6) < 6.5):
            self.hit_count = 0
            return None

        # Gate 3: adjacent-frequency suppression.
        # DTMF tones are nearly pure sinusoids; speech harmonics spread power across
        # neighbouring bins.  Raised from 2.5x → 8x to reject speech false-positives.
        other_row_powers = [powers[f] for f in DTMF_FREQS_ROW if f != best_row_f]
        other_col_powers = [powers[f] for f in DTMF_FREQS_COL if f != best_col_f]
        if other_row_powers and p_row < 8.0 * max(other_row_powers):
            self.hit_count = 0
            return None
        if other_col_powers and p_col < 8.0 * max(other_col_powers):
            self.hit_count = 0
            return None

        # Gate 4: spectral purity.
        # At least 70% of the total power across all 8 DTMF frequencies must be
        # concentrated in exactly the two winning frequencies.  Speech energy is
        # spread across many frequencies so this check reliably rejects it.
        total_power = sum(powers.values()) + 1e-6
        if (p_row + p_col) / total_power < 0.70:
            self.hit_count = 0
            return None

        r_idx = DTMF_FREQS_ROW.index(best_row_f)
        c_idx = DTMF_FREQS_COL.index(best_col_f)
        digit = DTMF_GRID[r_idx][c_idx]

        if digit == self.last_detected:
            return None

        self.hit_count += 1
        # Require 4 consecutive blocks (≈80ms) of the same digit to fire.
        # This prevents speech transients that briefly look like DTMF from registering.
        if self.hit_count >= 4:
            self.last_detected = digit
            self.hit_count = 0
            return digit
        return None


class AsteriskDtmfCollector:
    """Buffers DTMF digits and triggers completion on N-digit IDs."""

    def __init__(
        self,
        on_id_complete: Optional[Callable[[str], Any]] = None,
        digit_length: int = 4,
        enabled: bool = True,
    ):
        self.buffer: list[str] = []
        self.on_id_complete = on_id_complete
        self.digit_length = max(1, int(digit_length or 4))
        self.enabled = enabled
        self._completion_event = asyncio.Event()
        self._collected_id: Optional[str] = None

    def on_digit(self, digit: str) -> None:
        if not self.enabled:
            return
        if digit in "0123456789":
            self.buffer.append(digit)
            logger.info(f"🔢 [DTMF Collector] Digit '{digit}' recorded. Buffer: {''.join(self.buffer)}")
            if len(self.buffer) == self.digit_length:
                collected = "".join(self.buffer)
                self._collected_id = collected
                self._completion_event.set()
                if self.on_id_complete:
                    res = self.on_id_complete(collected)
                    if asyncio.iscoroutine(res):
                        asyncio.create_task(res)
        elif digit == "*":
            self.clear()
            logger.info("🔢 [DTMF Collector] Buffer cleared via '*'")

    async def wait_for_id(self, timeout: float = 25.0) -> Optional[str]:
        """Awaits collection of N-digit ID from keypad."""
        if not self.enabled:
            return None
        if len(self.buffer) == self.digit_length:
            return "".join(self.buffer)
        self._completion_event.clear()
        try:
            await asyncio.wait_for(self._completion_event.wait(), timeout=timeout)
            return self._collected_id
        except asyncio.TimeoutError:
            return None

    def clear(self) -> None:
        self.buffer.clear()
        self._completion_event.clear()
        self._collected_id = None


class AsteriskVoiceSession(BaseTelephonySession):
    """
    Manages one active telephone call bridged via Asterisk AudioSocket and ARI.
    Inherits from BaseTelephonySession so it satisfies the CallContext.session type.
    """

    def __init__(
        self,
        call_uuid: str,
        channel_id: str,
        caller_id: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        sample_rate: int = 8000,
        ari_client_session: Optional[Any] = None,
        call_type: str = "inbound",
        call_metadata: Optional[Dict[str, Any]] = None,
        transfer_handler: Optional[Any] = None,
    ) -> None:
        # BaseTelephonySession requires call_id and caller_number in __init__
        super().__init__(call_id=call_uuid, caller_number=caller_id or "unknown")

        self.call_uuid = call_uuid
        self.channel_id = channel_id
        self.caller_id = caller_id or "unknown"
        self.reader = reader
        self.writer = writer
        self.sample_rate = sample_rate
        self.ari_http = ari_client_session
        self.transfer_handler = transfer_handler          # async (target) -> bool, supplied by AsteriskServer
        self.transferred = False                          # True once the caller was handed to the coordinator
        self.call_type = call_type or "inbound"          # inbound | assistant | leave_verification | scheduled_reminder | policy_acknowledgement
        self.call_metadata = dict(call_metadata or {})    # outbound: caller_id, caller_name, reminder_prompt, to_number

        self.room_name = f"ast-{self.call_uuid[:8]}"
        self.running = True
        self.agent_state = "initializing"

        # Session attributes required by tools & helpers
        self.verified_caller_id: Optional[str] = None
        self.verified_caller_name: Optional[str] = None
        self._candidate_caller_id: Optional[str] = None
        self._candidate_caller_name: Optional[str] = None
        self.coordinator_connected: bool = False
        self.is_transferring: bool = False
        self.call_session = CallSession(room_name=self.room_name, call_type=self.call_type)

        # Hydrate per-tenant runtime if tenant_key is present in call_metadata;
        # otherwise hydrate platform voice/LLM from ReplicaStore (no .env keys).
        self._runtime = None
        self._headless_voice: Optional[Dict[str, Any]] = None
        self._headless_llm: Any = None
        self._headless_llm_desc: str = ""
        self._credit_timer_task: Optional[asyncio.Task] = None
        self._call_completed_dispatched: bool = False
        tenant_key = self.call_metadata.get("tenant_key")
        if tenant_key:
            from runtime.call_hydrator import hydrate_call_runtime
            from runtime.replica_store import get_replica_store
            from runtime.vector_store import get_vector_store
            from runtime.webhooks import get_webhook_dispatcher

            self._runtime = hydrate_call_runtime(
                store=get_replica_store(),
                vector_store=get_vector_store(),
                webhooks=get_webhook_dispatcher(),
                tenant_key=str(tenant_key),
                caller_handle=str(self.call_metadata.get("caller_handle") or self.caller_id),
                channel_type=str(self.call_metadata.get("channel_type") or "TELEPHONE_CALL"),
                external_call_id=str(self.call_metadata.get("external_call_id") or self.call_uuid),
                preferred_language=self.call_metadata.get("preferred_language"),
                session_ref=self,
                max_duration_override=self.call_metadata.get("max_call_duration_seconds"),
            )
        else:
            from runtime.call_hydrator import resolve_voice_settings
            from runtime.replica_store import get_replica_store

            plat = get_replica_store().get_platform_config() or {}
            configured = plat.get("configured_providers") or {}
            self._headless_llm, choice = build_llm_from_config(
                plat.get("llm_config"),
                configured_llm_providers=configured.get("llm"),
                allow_env_fallback=False,
            )
            self._headless_llm_desc = choice.describe()
            self._headless_voice = resolve_voice_settings(
                plat,
                None,
                preferred_language=self.call_metadata.get("preferred_language"),
                allow_env_fallback=False,
            )

        # Telephony / Audio queues
        self.audio_queue = AudioSocketWriterQueue(writer, sample_rate=self.sample_rate)
        self._agent_audio_buffer: deque[bytes] = deque(maxlen=500)
        self.audio_queue.on_frame_sent = self._on_agent_frame_sent
        self._speaking_start_time: float = 0.0
        active_vs = self._runtime.voice_settings if self._runtime is not None else self._headless_voice
        if active_vs is not None:
            vs = active_vs
            self.tts = StreamingTTSClient(
                api_key=vs["tts_api_key"] or "",
                audio_queue=self.audio_queue,
                sample_rate=self.sample_rate,
                model=vs["tts_model"],
                provider=vs["tts_provider"],
                voice=vs["tts_voice"],
                multi_tts_api_key=vs["tts_api_key"] if vs["tts_provider"] == "sarvam" else "",
                multi_tts_speaker=vs["sarvam_speaker"],
                multi_tts_model=vs["tts_model"] if vs["tts_provider"] == "sarvam" else MULTI_TTS_MODEL,
                multi_tts_language_code=vs["sarvam_language_code"],
                multi_tts_pace=MULTI_TTS_PACE,
            )
            self.translator = SarvamTranslator(
                api_key=vs["translator_api_key"],
                target_lang=vs["sarvam_language_code"],
                source_lang="en-IN",
                enabled=vs["translator_enabled"],
                speaker_gender=vs.get("translator_speaker_gender", "Female"),
                mode=vs.get("translator_mode", TRANSLATION_MODE),
                numerals_format=vs.get("translator_numerals_format", TRANSLATION_NUMERALS_FORMAT),
                model=vs.get("translator_model", TRANSLATOR_MODEL),
                base_url=vs.get("translator_base_url") or None,
                fallback=vs.get("translator_fallback"),
                allow_env_fallback=False,
            )
        else:
            self.tts = StreamingTTSClient(
                api_key=TTS_API_KEY or "",
                audio_queue=self.audio_queue,
                sample_rate=self.sample_rate,
                model=TTS_MODEL,
                provider=TTS_PROVIDER,
                voice=TTS_VOICE,
                multi_tts_api_key=MULTI_TTS_API_KEY,
                multi_tts_speaker=MULTI_TTS_SPEAKER,
                multi_tts_model=MULTI_TTS_MODEL,
                multi_tts_language_code=MULTI_TTS_LANGUAGE_CODE,
                multi_tts_pace=MULTI_TTS_PACE,
            )
            # Cascaded Multilingual Translation (Approach 2)
            multilingual_target = (
                MULTI_TTS_LANGUAGE_CODE
                if TTS_PROVIDER in ("sarvam", "multi", "multilingual")
                else (PRIMARY_LANGUAGE or "en")
            )
            self.translator = SarvamTranslator(
                api_key=TRANSLATOR_API_KEY,
                target_lang=multilingual_target,
                source_lang="en-IN",
                enabled=TRANSLATION_ENABLED,
                mode=TRANSLATION_MODE,
                numerals_format=TRANSLATION_NUMERALS_FORMAT,
                model=TRANSLATOR_MODEL,
            )
        self.stt: Optional[Any] = None
        self.dtmf_detector = InBandDtmfDetector8k(sample_rate=self.sample_rate)
        _telephony_cfg = (self._runtime.org.get("telephony_config") or {}) if self._runtime else {}
        _dtmf_enabled = bool(_telephony_cfg.get("dtmf_fallback_enabled", True))
        try:
            _dtmf_len = int(_telephony_cfg.get("dtmf_digit_length") or 4)
        except (TypeError, ValueError):
            _dtmf_len = 4
        self._dtmf_label = str(
            _telephony_cfg.get("dtmf_label") or "reference ID"
        ).strip()
        self._dtmf_ack_template = str(
            _telephony_cfg.get("dtmf_ack_message")
            or "Thank you, I received {label} {code}. Let me verify your details."
        )
        self._dtmf_turn_template = str(
            _telephony_cfg.get("dtmf_turn_template")
            or "My {label} is {code}"
        )
        self.dtmf_collector = AsteriskDtmfCollector(
            on_id_complete=self._on_dtmf_id_collected,
            digit_length=_dtmf_len,
            enabled=_dtmf_enabled,
        )
        self._turn_lock = asyncio.Lock()
        self._current_turn_task: Optional[asyncio.Task] = None

        # STT debounce: prevent duplicate processing when Deepgram fires
        # multiple speech_final events for the same utterance
        self._last_stt_text: str = ""
        self._last_stt_time: float = 0.0
        self._stt_debounce_window: float = 2.0  # seconds

        # Context compatibility layers
        self.job_ctx = AsteriskJobContext(room_name=self.room_name, caller_id=self.caller_id, on_disconnect=self.hangup)
        self.run_ctx = AsteriskRunContext(session=self)

        # Domain Voice Controller & FSM (Dedicated Asterisk pipeline)
        self.voice_controller = AsteriskVoiceController(
            caller_id=self.caller_id,
            channel_id=self.channel_id,
            call_uuid=self.call_uuid,
            room_name=self.room_name,
            call_type=self.call_type,
            job_ctx=self.job_ctx,
            collector=self.dtmf_collector,
            call_metadata={**self.call_metadata, "caller_id": self.caller_id, "channel_id": self.channel_id},
        )
        if self._runtime is not None:
            self.all_tools = list(self._runtime.tool_registry.tools)
        else:
            self.all_tools = self.voice_controller.session_all_tools()
        self.active_tools = self.all_tools
        self.verified_caller_id: Optional[str] = None

        # Call-specific isolated context
        from session.context import CallContext
        self.call_context = CallContext(
            call_id=self.call_uuid,
            caller_number=self.caller_id,
            channel_id=self.channel_id,
            room_name=self.room_name,
            session=self,
            voice_controller=self.voice_controller,
        )

        # Fallback LLM / Ollama configuration
        self._setup_llm()

        # Conversation History
        today_str = date.today().strftime("%A, %B %-d, %Y")
        prompt = self._runtime.system_prompt if self._runtime is not None else self._build_system_prompt(today_str)
        self.chat_ctx = ChatContext()
        self.chat_ctx.add_message(role="system", content=prompt)

        # RAG Pipeline initialization
        self._retriever: Optional[HttpRetriever] = None
        self._rag_filler: Optional[RagFiller] = None
        self._rag_config = RagConfig()
        if self._runtime is None:
            self._init_rag()
        else:
            self._rag_filler = RagFiller(RAG_FILLER_MODE, load_clips("rag_fillers"))

        # Call Audio Recording
        self._recordings_dir = Path(__file__).resolve().parent.parent / "Recordings"
        self._wav_writer: Optional[wave.Wave_write] = None
        self._recording_wav_path: Optional[Path] = None
        self._log_path: Optional[Path] = None
        self._init_recording()

        # Background tasks
        self._stt_send_task: Optional[asyncio.Task] = None
        self._inbound_audio_task: Optional[asyncio.Task] = None

    def _setup_llm(self) -> None:
        """Use hydrated per-call LLM when running multi-tenant/headless, else env selector."""
        if self._runtime is not None:
            logger.info(f"🚀 [LLM Setup (Tenant {self._runtime.tenant_key})] {self._runtime.llm_choice_desc}")
            self.llm = self._runtime.llm
            return
        if self._headless_llm is not None:
            logger.info(f"🚀 [LLM Setup (Headless Platform)] {self._headless_llm_desc}")
            self.llm = self._headless_llm
            return
        choice = get_llm_choice()
        logger.info(f"🚀 [LLM Setup] {choice.describe()}")
        self.llm = build_llm(choice)

    def _init_rag(self) -> None:
        try:
            self._rag_filler = RagFiller(RAG_FILLER_MODE, load_clips("rag_fillers"))
            kb = load_knowledge_base_config({"caller_id": self.caller_id})
            self._rag_config = RagConfig.from_knowledge_base(kb)
            if self._rag_config.enabled and self._rag_config.url:
                validate_rag_url(self._rag_config.url)
                self._retriever = HttpRetriever(config=self._rag_config, timeout=RAG_TIMEOUT)
                logger.info(f"📚 [RAG] Initialized with endpoint: {self._rag_config.url}")
        except Exception as e:
            logger.warning(f"⚠️ RAG initialization skipped: {e}")
            self._retriever = None

    def _init_recording(self) -> None:
        try:
            today_folder = self._recordings_dir / datetime.now().strftime("%d-%m-%Y")
            time_folder = today_folder / f"User-{self.room_name}-{datetime.now().strftime('%H.%M')}"
            time_folder.mkdir(parents=True, exist_ok=True)
            self._recording_wav_path = time_folder / "Conversation_Audio.wav"
            self._log_path = time_folder / "Conversation_log"
            self._wav_writer = wave.open(str(self._recording_wav_path), "wb")
            self._wav_writer.setnchannels(1)
            self._wav_writer.setsampwidth(2)
            self._wav_writer.setframerate(self.sample_rate)
            logger.info(f"🎙️ [Recording] Local audio recording started at: {self._recording_wav_path}")
            self._emit_session_event("RECORDING_STARTED")
        except Exception as e:
            logger.warning(f"Could not initialize local audio recording: {e}")

    def _append_transcript_log(self, text: str) -> None:
        """Appends a turn line to Conversation_log in the recordings folder."""
        if self._log_path:
            try:
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(text.strip() + "\n")
            except Exception:
                pass

    async def start(self) -> None:
        """Starts call session, audio streams, and greeting."""
        logger.info(f"🚀 [Asterisk Session {self.call_uuid}] Starting active call session for caller {self.caller_id}")

        # Start Asterisk FSM loop and attach telephony session
        self.voice_controller.ensure_fsm_running()
        self.voice_controller.attach_session(self, on_hangup=self.hangup)
        self.voice_controller.on_call_start(
            room_name=self.room_name,
            caller_id=self.caller_id,
            channel_id=self.channel_id,
        )

        # Start AudioSocket paced playback
        self.audio_queue.start()

        # Start streaming STT — launched as a background task so its TLS/WebSocket
        # handshake (which can take 5-15s from India to Deepgram) does NOT block the
        # greeting. The AudioSocket audio loop and TTS are independent of STT readiness;
        # send_audio() silently no-ops until the WebSocket is live.
        active_vs = self._runtime.voice_settings if self._runtime is not None else self._headless_voice
        if active_vs is not None:
            vs = active_vs
            stt_prov = vs["stt_provider"]
            stt_key = vs["stt_api_key"]
            stt_mod = vs["stt_model"]
            stt_lng = vs["stt_language"]
        else:
            stt_prov = STT_PROVIDER
            stt_key = (MULTI_STT_API_KEY or STT_API_KEY or "") if stt_prov in ("sarvam", "multi", "multilingual") else (STT_API_KEY or "")
            stt_mod = (MULTI_STT_MODEL or "saaras:v3") if stt_prov in ("sarvam", "multi", "multilingual") else (STT_MODEL or "nova-3")
            stt_lng = (MULTI_STT_LANGUAGE or STT_LANGUAGE or "hi-IN") if stt_prov in ("sarvam", "multi", "multilingual") else (STT_LANGUAGE or "en")

        if stt_prov in ("sarvam", "multi", "multilingual") and stt_key:
            logger.info(f"🎙️ [VoiceSession] Using SarvamStreamingSTT (model={stt_mod}, lang={stt_lng})")
            self.stt = SarvamStreamingSTT(
                api_key=stt_key,
                sample_rate=self.sample_rate,
                model=stt_mod,
                language=stt_lng,
                on_speech_started=self._on_user_speech_started,
                on_interim=self._on_user_interim_transcript,
                on_speech_final=self._on_user_speech_final,
            )
            asyncio.create_task(self.stt.start(), name="SarvamSTTConnect")
        else:
            self.stt = StreamingSTTClient(
                api_key=stt_key,
                sample_rate=self.sample_rate,
                model=stt_mod,
                language=stt_lng,
                on_speech_started=self._on_user_speech_started,
                on_interim=self._on_user_interim_transcript,
                on_speech_final=self._on_user_speech_final,
            )
            asyncio.create_task(self.stt.start(), name="DeepgramSTTConnect")

        # Start credit limit watchdog if running in multi-tenant mode
        if self._runtime is not None:
            self._credit_timer_task = asyncio.create_task(self._credit_enforcement_loop(), name="CreditTimer")

        # Start background inbound audio loop (Asterisk AudioSocket -> STT + DTMF)
        self._inbound_audio_task = asyncio.create_task(self._inbound_audio_loop(), name="AsteriskInboundAudio")

        # Play initial agent greeting — fires immediately after the ARI/WebRTC bridge settles
        asyncio.create_task(self._play_greeting())

    async def _credit_enforcement_loop(self) -> None:
        if self._runtime is None:
            return
        max_sec = self._runtime.max_call_duration_seconds
        warn_sec = self._runtime.warn_before_cutoff_seconds
        try:
            if warn_sec > 0 and max_sec > warn_sec + 5:
                await asyncio.sleep(max_sec - warn_sec)
                if not self.running:
                    return
                warn_msg = f"Just a heads up, we have about {warn_sec} seconds remaining on this call."
                self._runtime.state.add_message("AI", warn_msg)
                await self._speak_translated(warn_msg)
                await asyncio.sleep(warn_sec)
            else:
                await asyncio.sleep(max_sec)

            if self.running:
                self._runtime.state.termination_reason = "CREDIT_LIMIT_REACHED"
                bye = "Your organization's voice minutes have reached the limit. Thank you for calling. Goodbye."
                self._runtime.state.add_message("AI", bye)
                await self._speak_translated(bye)
                await self.hangup()
        except asyncio.CancelledError:
            pass

    def _build_system_prompt(self, today_str: str) -> str:
        """Generic domain-agnostic fallback prompt when no tenant runtime is hydrated."""
        return (
            f"You are a helpful AI voice support assistant. Today is {today_str}.\n"
            "Speak in short, natural spoken sentences (1-3 sentences).\n"
            "Never use markdown formatting, bullet points, asterisks, or emojis.\n"
            "Only call end_call when the caller explicitly says goodbye."
        )

    def _opening_line(self) -> str:
        """Generic domain-agnostic greeting when no tenant runtime is hydrated."""
        return "Hello! How can I assist you today?"

    async def _speak_translated(self, english_text: str) -> None:
        """Translates English text to target language when translator is active, then speaks it."""
        to_speak = english_text
        if self.translator and self.translator.is_active:
            to_speak = await self.translator.to_target(english_text)
        await self.tts.speak_text(to_speak)
        await self.tts.wait_for_playout()

    async def _play_greeting(self) -> None:
        """Plays the opening assistant greeting (or after-hours message)."""
        is_web = self.call_metadata.get("channel_type") == "WEB_VOICE_CHAT"
        await asyncio.sleep(0.3 if is_web else 1.5)

        after_hours = self.call_metadata.get("after_hours_message")
        if after_hours:
            if self._runtime is not None:
                self._runtime.state.termination_reason = "AFTER_HOURS_DISCONNECT"
                self._runtime.state.add_message("AI", str(after_hours))
            self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {after_hours}")
            self._update_state("speaking")
            await self._speak_translated(str(after_hours))
            await self.hangup()
            return

        if self._runtime is not None:
            english_context = self._runtime.greeting
            greeting = english_context
            if self.translator and self.translator.is_active:
                greeting = await self.translator.to_target(english_context)
            self._runtime.state.add_message("AI", greeting)
            self.chat_ctx.add_message(role="assistant", content=english_context)
            self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {greeting}")
            self._update_state("speaking")
            await self.tts.speak_text(greeting)
            await self.tts.wait_for_playout()
            if self.agent_state == "speaking":
                self._update_state("listening")
            return

        english_context = self._opening_line()
        active_lang = (
            MULTI_STT_LANGUAGE
            or STT_LANGUAGE
            or DEEPGRAM_LANGUAGE
            or MULTI_TTS_LANGUAGE_CODE
            or SARVAM_LANGUAGE_CODE
            or PRIMARY_LANGUAGE
            or ""
        ).lower()
        is_multilingual_tts = TTS_PROVIDER in ("sarvam", "multi", "multilingual")

        if self.call_type == "inbound" and is_multilingual_tts:
            if active_lang.startswith("ta"):
                greeting = (
                    "வணக்கம்! ஈயாக்சிஸ் மனிதவள குரல் உதவியாளருக்கு நல்வரவு. "
                    "தொடர உங்கள் நான்கு இலக்க பணியாளர் அடையாள எண்ணைக் கூறவும்."
                )
            elif active_lang.startswith("kn"):
                greeting = (
                    "ನಮಸ್ಕಾರ! ಇಆಕ್ಸಿಸ್ ಎಚ್ಆರ್ ವಾಯ್ಸ್ ಅಸಿಸ್ಟೆಂಟ್‌ಗೆ ಸುಸ್ವಾಗತ. "
                    "ದಯವಿಟ್ಟು ನಿಮ್ಮ ನಾಲ್ಕು ಅಂಕಿಯ ಉದ್ಯೋಗಿ ಐಡಿಯನ್ನು ತಿಳಿಸಿ."
                )
            elif active_lang.startswith("hi"):
                greeting = (
                    "नमस्ते! ईऑक्सिस एचआर वॉयस असिस्टेंट में आपका स्वागत है। "
                    "आगे बढ़ने के लिए कृपया अपना 4-अंकों का कर्मचारी आईडी बताएं या दर्ज करें।"
                )
            elif active_lang.startswith("te"):
                greeting = (
                    "నమస్కారం! ఈఆక్సిస్ హెచ్ఆర్ వాయిస్ అసిస్టెంట్‌కు స్వాగతం. "
                    "దయచేసి కొనసాగడానికి మీ నాలుగు అంకెల ఉద్యోగి ఐడిని చెప్పండి లేదా నమోదు చేయండి."
                )
            elif self.translator and self.translator.is_active:
                greeting = await self.translator.to_target(english_context)
            else:
                greeting = english_context
        elif is_multilingual_tts and self.translator and self.translator.is_active:
            greeting = await self.translator.to_target(english_context)
        else:
            greeting = english_context

        # In Approach 2, store the English context in chat_ctx so LLM reasoning remains 100% English
        self.chat_ctx.add_message(role="assistant", content=english_context)
        self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {greeting}")
        self._update_state("speaking")   # set state + speaking_start_time before TTS starts
        await self.tts.speak_text(greeting)
        await self.tts.wait_for_playout()
        if self.agent_state == "speaking":
            self._update_state("listening")

    def say(self, text: str, allow_interruptions: bool = True) -> PlayoutHandle:
        """Speaks a text announcement into the phone line with playout handle."""
        self._update_state("speaking")

        async def _speak_and_wait():
            await self._speak_translated(text)
            if self.agent_state == "speaking":
                self._update_state("listening")
            return True

        task = asyncio.create_task(_speak_and_wait())
        return PlayoutHandle(wait_fn=lambda: task)

    def interrupt(self) -> None:
        """Barge-in: Immediately stops agent speech and clears audio buffers."""
        if self.is_transferring:
            return
        if self.agent_state == "speaking":
            logger.info("⚡ [Barge-In] Interrupting agent speech.")
            self.tts.interrupt()
            if self._current_turn_task and not self._current_turn_task.done():
                self._current_turn_task.cancel()
            self._update_state("listening")

    def _on_agent_frame_sent(self, frame: bytes) -> None:
        """Buffers 20ms outbound agent audio frame for synchronized call recording."""
        if hasattr(self, "_agent_audio_buffer"):
            self._agent_audio_buffer.append(frame)

    def _update_state(self, new_state: str) -> None:
        self.agent_state = new_state
        if new_state == "speaking":
            self._speaking_start_time = time.monotonic()
        self.voice_controller.on_agent_substate_changed(new_state)

    # ── BaseTelephonySession abstract method implementations ─────────────────

    async def audio_frames(self):  # type: ignore[override]
        """Yields inbound PCM audio frames from the AudioSocket stream."""
        while self.running:
            try:
                msg_type, payload = await read_packet(self.reader)
                if msg_type == TYPE_HANGUP:
                    break
                if msg_type == TYPE_AUDIO and payload:
                    yield payload
            except Exception:
                break

    async def send_audio(self, pcm: bytes) -> None:
        """Enqueues outbound PCM audio to the Asterisk AudioSocket writer."""
        self.audio_queue.enqueue_pcm(pcm)

    def interrupt_speech(self) -> None:
        """Barge-in: instantly purges the outbound audio queue."""
        self.interrupt()

    async def wait_for_playout(self, timeout: Optional[float] = None) -> bool:
        """Waits until all queued audio frames have been sent to Asterisk."""
        return await self.tts.wait_for_playout(timeout=timeout)

    async def send_dtmf(self, digits: str) -> bool:
        """Asterisk AudioSocket does not support outbound DTMF — always False."""
        logger.debug(f"send_dtmf({digits!r}) not supported on AudioSocket transport.")
        return False

    async def transfer_call(self, target: str) -> bool:  # type: ignore[override]
        """Transfers the caller channel via ARI redirect (delegates to existing impl)."""
        endpoint = target if "/" in target else f"PJSIP/{target}"
        self.interrupt()
        if not self.ari_http or not self.channel_id:
            return False
        try:
            url = f"{ARI_URL}/channels/{self.channel_id}/redirect"
            async with self.ari_http.post(url, params={"endpoint": endpoint}) as resp:
                return resp.status in (200, 204)
        except Exception as e:
            logger.error(f"ARI transfer exception: {e}")
            return False

    def _on_user_speech_started(self) -> None:
        """
        Fired by Deepgram VAD when sound activity is detected.
        We do NOT instantly dump seconds of buffered audio on raw VAD trigger alone
        because speaker echo / acoustic reflection into mic easily trips Deepgram VAD.
        Instead, we note speech activity and only interrupt if:
        1. Caller explicitly speaks confirmed words (_on_user_interim_transcript), or
        2. High audio amplitude occurs consistently.
        """
        if self.agent_state == "speaking":
            elapsed_speaking = time.monotonic() - getattr(self, "_speaking_start_time", 0.0)
            if elapsed_speaking < 2.0:
                logger.debug(f"⚡ [Barge-In] Ignored onset acoustic reflection ({elapsed_speaking:.2f}s)")
                return
            # Mark candidate interruption time; will trigger interrupt if confirmed by words or DTMF
            self._vad_candidate_at = time.monotonic()

    def _on_user_interim_transcript(self, interim_text: str) -> None:
        """
        Fired when Deepgram transcribes interim words while caller is talking.
        This provides verified speech verification for barge-in interruptions.
        Only trigger barge-in after a 2-second grace window so the opening greeting
        and short confirmation phrases ("is that correct?") are not cut off by
        near-field echo or the caller's first reflex syllable.
        """
        words = [w for w in interim_text.strip().split() if w]
        if self.agent_state == "speaking" and words:
            elapsed_speaking = time.monotonic() - getattr(self, "_speaking_start_time", 0.0)
            if elapsed_speaking < 2.0:
                logger.debug(f"⚡ [Barge-In] Grace period active ({elapsed_speaking:.2f}s) — ignoring '{interim_text}'")
                return
            # Genuine words spoken by user while agent is talking -> trigger instant barge-in!
            logger.info(f"⚡ [Barge-In] Caller interrupted with words: '{interim_text}' -> interrupting agent speech.")
            self.interrupt()

    def on_dtmf_digit(self, digit: str) -> None:
        """Called by ARI ChannelDtmfReceived event."""
        logger.info(f"🔢 [ARI DTMF Event] Digit received: {digit}")
        if self.agent_state == "speaking":
            self.interrupt()
        self.dtmf_collector.on_digit(digit)

    async def _on_dtmf_id_collected(self, collected_code: str) -> None:
        """Handles N digits collected from phone keypad using tenant-configured label/prompts."""
        logger.info(f"🔐 [DTMF Keypad] {self._dtmf_label} entered: {collected_code}")
        ack = self._dtmf_ack_template.format(label=self._dtmf_label, code=collected_code)
        turn_text = self._dtmf_turn_template.format(label=self._dtmf_label, code=collected_code)
        self.say(ack, allow_interruptions=False)
        await self._process_user_turn(turn_text)

    async def _inbound_audio_loop(self) -> None:
        """Reads PCM audio frames from Asterisk AudioSocket TCP stream."""
        logger.info("🔄 [Asterisk AudioSocket] Inbound audio loop started.")
        while self.running:
            try:
                msg_type, payload = await read_packet(self.reader)

                if msg_type == TYPE_HANGUP:
                    logger.info("📴 [Asterisk AudioSocket] Received HANGUP packet from Asterisk.")
                    await self.hangup()
                    break

                elif msg_type == TYPE_AUDIO and payload:
                    # 1. Forward raw PCM to Deepgram STT
                    if self.stt:
                        await self.stt.send_audio(payload)

                    # 2. In-band Goertzel DTMF detection & audio level diagnostics
                    samples = np.frombuffer(payload, dtype=np.int16)
                    self._audio_frames_received = getattr(self, "_audio_frames_received", 0) + 1

                    # Track last time we saw genuine speech (RMS > 30 ≈ background noise level).
                    # Asterisk's DTX/comfort-noise sends near-zero silence frames interspersed
                    # with voice — sample every 100 frames but only warn after ≥5s of true silence.
                    frame_rms = float(np.sqrt(np.mean(samples.astype(np.float32)**2)))
                    if frame_rms > 30.0:
                        self._last_speech_at = getattr(self, "_last_speech_at", 0.0)
                        import time as _time
                        self._last_speech_at = _time.monotonic()

                    if self._audio_frames_received % 100 == 0:  # Every ~2 seconds
                        max_val = int(np.max(np.abs(samples)))
                        import time as _time
                        silence_for = _time.monotonic() - getattr(self, "_last_speech_at", _time.monotonic())
                        if frame_rms < 10.0 and silence_for >= 5.0:
                            # Only warn if we have been in true silence for ≥5 consecutive seconds
                            logger.warning(
                                f"⚠️ [Caller Audio] No voice detected for {silence_for:.0f}s "
                                f"(RMS={frame_rms:.1f}, Peak={max_val}). "
                                "Verify MicroSIP microphone is not muted."
                            )
                        elif frame_rms >= 30.0:
                            logger.info(f"🎙️ [Caller Audio] Sound detected (RMS={frame_rms:.1f}, Peak={max_val}).")

                    # Gate DTMF in-band detection: skip when agent is speaking to prevent
                    # TTS audio echoing through the microphone from registering false digits.
                    if self.agent_state != "speaking":
                        digit = self.dtmf_detector.process_block(samples)
                        if digit:
                            logger.info(f"🎶 [In-Band DTMF Audio] Detected digit '{digit}' from audio stream")
                            self.on_dtmf_digit(digit)

                    # 3. Write to local WAV recording file (clean multi-track mix)
                    if self._wav_writer:
                        try:
                            if self._agent_audio_buffer:
                                agent_frame = self._agent_audio_buffer.popleft()
                                if len(agent_frame) == len(payload):
                                    # If agent is speaking: write agent speech directly to avoid acoustic echo comb-filtering.
                                    # If caller speaks simultaneously (barge-in overlap, frame_rms > 1200), mix both with headroom.
                                    if self.agent_state == "speaking" and frame_rms <= 1200.0:
                                        self._wav_writer.writeframes(agent_frame)
                                    else:
                                        u = np.frombuffer(payload, dtype=np.int16).astype(np.float32)
                                        a = np.frombuffer(agent_frame, dtype=np.int16).astype(np.float32)
                                        mixed = np.clip(0.7 * u + 0.7 * a, -32768, 32767).astype(np.int16).tobytes()
                                        self._wav_writer.writeframes(mixed)
                                else:
                                    self._wav_writer.writeframes(payload)
                            else:
                                self._wav_writer.writeframes(payload)
                        except Exception:
                            pass

            except asyncio.IncompleteReadError:
                logger.info("🔌 [Asterisk AudioSocket] Socket closed by peer.")
                await self.hangup()
                break
            except Exception as e:
                logger.warning(f"⚠️ [Asterisk AudioSocket] Audio read error: {e}")
                break

    def _on_user_speech_final(self, user_transcript: str) -> None:
        """Fired by Deepgram STT when caller finishes speaking (end-of-turn)."""
        text = user_transcript.strip()
        if not text or not self.running:
            return

        # ── STT Debounce ────────────────────────────────────────────────
        # Deepgram sometimes fires two speech_final events for a single
        # utterance (echo, VAD re-trigger, etc.).  If the identical text
        # arrives within the debounce window, skip the duplicate.
        now = time.time()
        if (
            text == self._last_stt_text
            and (now - self._last_stt_time) < self._stt_debounce_window
        ):
            logger.info(
                f"⏩ [STT Debounce] Skipping duplicate speech_final '{text}' "
                f"({now - self._last_stt_time:.2f}s since last)"
            )
            return
        self._last_stt_text = text
        self._last_stt_time = now

        # If a live transfer to the coordinator is in progress, do not cancel or start a new turn
        if self.is_transferring:
            logger.info(f"⏳ [Transfer in progress] Ignoring user speech while waiting for coordinator: '{text}'")
            return

        # Cancel any previous turn task still processing to avoid duplicate overlapping responses
        if self._current_turn_task and not self._current_turn_task.done():
            logger.info(f"⚡ [Turn Supervisor] Cancelling prior turn task for new speech input: '{text}'")
            self._current_turn_task.cancel()

        self._current_turn_task = asyncio.create_task(self._safe_process_user_turn(text))

    async def _safe_process_user_turn(self, user_text: str) -> None:
        async with self._turn_lock:
            try:
                await self._process_user_turn(user_text)
            except asyncio.CancelledError:
                logger.debug(f"Turn '{user_text[:30]}' was cancelled.")
            except Exception as e:
                logger.error(f"❌ Error during conversation turn: {e}", exc_info=True)

    async def _speak_agent_stream(self, token_generator: AsyncGenerator[str, None]) -> str:
        """
        Consumes streaming LLM tokens. If translation is active (Approach 2),
        buffers tokens into sentences, translates each sentence to target language
        via Sarvam Mayura, and speaks it via Sarvam Bulbul TTS.
        Otherwise speaks raw English tokens directly via speak_stream.
        Returns the complete generated English text.
        """
        reply_chunks: list[str] = []

        if not (self.translator and self.translator.is_active):
            async def _forwarder():
                async for tok in token_generator:
                    reply_chunks.append(tok)
                    yield tok
            await self.tts.speak_stream(_forwarder())
            await self.tts.wait_for_playout()
            return "".join(reply_chunks).strip()

        sentence_regex = re.compile(r"([.!?\n|।])")
        buffer = ""

        async for tok in token_generator:
            if not self.running:
                break
            reply_chunks.append(tok)
            buffer += tok

            while True:
                parts = sentence_regex.split(buffer, maxsplit=1)
                if len(parts) >= 3:
                    complete_sentence = (parts[0] + parts[1]).strip()
                    buffer = parts[2]
                    if complete_sentence:
                        target_sentence = await self.translator.to_target(complete_sentence)
                        logger.info(f"🌐 [Translator LLM -> TTS]: '{complete_sentence}' => '{target_sentence}'")
                        await self.tts.speak_text(target_sentence)
                else:
                    break

        if buffer.strip() and self.running:
            target_trailing = await self.translator.to_target(buffer.strip())
            logger.info(f"🌐 [Translator LLM -> TTS Trailing]: '{buffer.strip()}' => '{target_trailing}'")
            await self.tts.speak_text(target_trailing)

        await self.tts.wait_for_playout()
        return "".join(reply_chunks).strip()

    async def _process_user_turn(self, user_text: str) -> None:
        """Orchestrates translation, RAG check, LLM generation, tool execution, and TTS."""
        logger.info(f"🗣️ [Caller Turn]: '{user_text}'")
        self._update_state("thinking")

        # ── Step A: Multilingual Input Translation (Caller Speech -> English) ──
        english_user_text = user_text
        if self.translator and self.translator.is_active:
            english_user_text = await self.translator.to_english(user_text)
            logger.info(f"🌐 [Translator STT -> LLM]: '{user_text}' => '{english_user_text}'")

        # 1. Check RAG Retrieval
        rag_context_msg = await self._handle_rag(english_user_text)

        # 2. Append User Message
        self.chat_ctx.add_message(role="user", content=english_user_text)
        if self._runtime is not None:
            self._runtime.state.add_message("CUSTOMER", user_text)
        if english_user_text != user_text:
            self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User ({self.translator.target_lang})]: {user_text}")
            self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User (EN)]: {english_user_text}")
        else:
            self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User]: {user_text}")
        if rag_context_msg:
            # Inject as "user" system note — NOT "assistant" (which causes LLM to speak it aloud)
            self.chat_ctx.add_message(role="user", content=rag_context_msg)

        # 3. Dynamic Goal-Based Tool Filtering (Reduces prompt token count from ~5,500 to ~400)
        turn_tools = self._get_relevant_tools_for_turn(english_user_text)

        # When RAG context was injected, strip tools entirely — the answer is in the context,
        # no tool call is needed. This cuts 18 tool schemas (~1,400 tokens) from the prompt.
        if rag_context_msg:
            turn_tools = []

        # 4. Call LLM with Pruned Tool Set
        try:
            stream = self.llm.chat(chat_ctx=self.chat_ctx, tools=turn_tools)
            self._update_state("speaking")

            tool_calls_to_run: list[Any] = []

            async def _token_generator():
                async for chunk in stream:
                    if not self.running:
                        break
                    # LiveKit ChatChunk exposes .delta directly (not .choices[0].delta)
                    delta = getattr(chunk, "delta", None)
                    if delta is None:
                        continue
                    content = getattr(delta, "content", None)
                    if content:
                        yield content
                    tool_calls = getattr(delta, "tool_calls", None)
                    if tool_calls:
                        tool_calls_to_run.extend(tool_calls)

            # Stream speech directly to Asterisk (with translation if enabled)
            full_reply_text = await self._speak_agent_stream(_token_generator())

            # Record assistant message into history
            if full_reply_text:
                self.chat_ctx.add_message(role="assistant", content=full_reply_text)
                if self._runtime is not None:
                    self._runtime.state.add_message("AI", full_reply_text)
                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {full_reply_text}")

            # 4. Execute any requested Function Tools
            if tool_calls_to_run:
                for tc in tool_calls_to_run:
                    fn_name = ""
                    raw_args: Any = {}

                    # Safely extract function name and arguments regardless of whether
                    # tc is LiveKit FunctionToolCall, OpenAI tool call, or a dictionary.
                    func = getattr(tc, "function", None) if not isinstance(tc, dict) else tc.get("function")
                    if func is not None:
                        if isinstance(func, dict):
                            fn_name = func.get("name", "")
                            raw_args = func.get("arguments", {})
                        else:
                            fn_name = getattr(func, "name", "")
                            raw_args = getattr(func, "arguments", {})
                    elif isinstance(tc, dict):
                        fn_name = tc.get("name", "")
                        raw_args = tc.get("arguments", {})
                    else:
                        fn_name = getattr(tc, "name", "")
                        raw_args = getattr(tc, "arguments", {})

                    if isinstance(raw_args, str):
                        try:
                            args = json.loads(raw_args) if raw_args.strip() else {}
                        except Exception as e:
                            logger.warning(f"Failed to parse tool call arguments '{raw_args}': {e}")
                            args = {}
                    elif isinstance(raw_args, dict):
                        args = raw_args
                    else:
                        args = {}

                    logger.info(f"🛠️ [Tool Invoking] {fn_name}({args})")

                    # Premature Hangup Guard: Prevent model from calling end_call when caller just declined a proposal
                    if fn_name == "end_call":
                        # Strip punctuation so "No. Thank you." matches "no thank you"
                        caller_words = re.sub(r'[^\w\s]', '', (english_user_text or user_text or "").lower()).strip()
                        explicit_end = any(
                            k in caller_words
                            for k in (
                                "bye", "goodbye", "end call", "hang up", "disconnect",
                                "that's all", "thats all", "no thank you", "no thanks",
                                "nothing else", "i'm done", "im done", "no more questions",
                                "that is all"
                            )
                        )
                        last_assistant_msg = ""
                        for msg in reversed(self.chat_ctx.items):
                            if getattr(msg, "role", None) == "assistant":
                                last_assistant_msg = (getattr(msg, "content", "") or "").lower()
                                break
                        asked_anything_else = any(
                            phrase in last_assistant_msg
                            for phrase in ("anything else", "any other", "further help", "else i can")
                        )
                        declined_further_help = caller_words in (
                            "no", "nope", "nah", "nothing", "not really", "no all good", "all good",
                            "thank you", "thanks", "thanks a lot", "im good", "i am good", "no im good", "no i am good",
                        )
                        if not explicit_end and not (asked_anything_else and declined_further_help):
                            logger.info(f"🛡️ [Guardrail] Blocked unprompted end_call (caller said '{user_text}'). Guiding agent to offer further help.")
                            self.chat_ctx.add_message(
                                role="user",
                                content=(
                                    "[System Instruction]: The caller declined an option but did NOT ask to end the call or say goodbye. "
                                    "Do NOT hang up and do NOT say goodbye. Instead say: 'Understood. Is there anything else I can assist you with today?' "
                                    "and wait for the caller's response."
                                ),
                            )
                            followup_stream = self.llm.chat(chat_ctx=self.chat_ctx, tools=[])
                            followup_chunks: list[str] = []
                            in_think_block = False

                            async def _followup_end_guard_gen():
                                nonlocal in_think_block
                                async for chunk in followup_stream:
                                    if not self.running:
                                        break
                                    delta = getattr(chunk, "delta", None)
                                    if delta is None:
                                        continue
                                    c = getattr(delta, "content", None)
                                    if not c:
                                        continue
                                    followup_chunks.append(c)
                                    if "<think>" in c:
                                        in_think_block = True
                                        c = c.split("<think>")[0]
                                    if "</think>" in c:
                                        in_think_block = False
                                        c = c.split("</think>")[-1]
                                    if not in_think_block and c:
                                        if not c.startswith("[System"):
                                            yield c

                            followup_reply = await self._speak_agent_stream(_followup_end_guard_gen())
                            if followup_reply:
                                self.chat_ctx.add_message(role="assistant", content=followup_reply)
                                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {followup_reply}")
                            continue

                    tool_fn = self._find_tool_by_name(fn_name)
                    if tool_fn:
                        try:
                            tool_timeout = 12.0 if self._runtime is not None else 3.5
                            if fn_name == "transfer_to_coordinator":
                                _tele_cfg = (self._runtime.org.get("telephony_config") or {}) if self._runtime else {}
                                _dial_timeout = _tele_cfg.get("coordinator_dial_timeout_seconds") or os.environ.get("COORDINATOR_DIAL_TIMEOUT_SECONDS", "30")
                                tool_timeout = float(_dial_timeout) + 25.0
                            _verified_id = (
                                (self._runtime.state.customer_id if self._runtime else None)
                                or self.verified_caller_id
                            )
                            if self._runtime is not None and not _verified_id:
                                _verified_id = self._runtime.state.caller_handle or "tenant_caller"
                            exec_result = await default_tool_guardrail.execute_tool(
                                tool_callable=tool_fn,
                                tool_name=fn_name,
                                tool_args=args,
                                caller_id=_verified_id,
                                context=self.run_ctx,
                                timeout_seconds=tool_timeout,
                                skip_permission_guard=(self._runtime is not None),
                            )

                            if exec_result["success"]:
                                res_content = exec_result["data"]
                                if fn_name in ("verify_identity", "verify_caller", "confirm_identity", "get_caller_by_id"):
                                    _cid = args.get("customer_id") or args.get("caller_id") or args.get("id")
                                    if _cid:
                                        self.verified_caller_id = str(_cid).strip()
                                        if self._runtime is not None and not self._runtime.state.customer_id:
                                            self._runtime.state.customer_id = self.verified_caller_id
                                logger.info(f"✅ [Tool Result] {fn_name} -> {str(res_content)[:100]}")

                                # Inject as user role instruction so the LLM immediately speaks the result to caller
                                self.chat_ctx.add_message(
                                    role="user",
                                    content=(
                                        f"[System Note]: Action '{fn_name}' completed. Result: {res_content}. "
                                        "Deliver your concise, natural spoken reply to the caller now without any markdown, asterisks, or internal labels."
                                    ),
                                )
                            else:
                                err_msg = exec_result["message"]
                                logger.warning(f"⚠️ [Tool Blocked/Failed] {fn_name} ({exec_result.get('error_code')}): {err_msg}")
                                self.chat_ctx.add_message(
                                    role="user",
                                    content=(
                                        f"[System Note]: Action '{fn_name}' failed: {err_msg}. "
                                        "Inform the caller calmly in 1-2 spoken sentences."
                                    ),
                                )

                            # Trigger follow-up reply from model explaining result (or error)
                            followup_stream = self.llm.chat(chat_ctx=self.chat_ctx, tools=[])
                            followup_chunks: list[str] = []
                            in_think_block = False

                            async def _followup_gen():
                                nonlocal in_think_block
                                async for chunk in followup_stream:
                                    if not self.running:
                                        break
                                    delta = getattr(chunk, "delta", None)
                                    if delta is None:
                                        continue
                                    c = getattr(delta, "content", None)
                                    if not c:
                                        continue
                                    followup_chunks.append(c)

                                    # Filter out internal <think>...</think> reasoning tags
                                    if "<think>" in c:
                                        in_think_block = True
                                        c = c.split("<think>")[0]
                                    if "</think>" in c:
                                        in_think_block = False
                                        c = c.split("</think>")[-1]

                                    if not in_think_block and c:
                                        # Filter out accidental tool result / system echoes
                                        if not c.startswith("[Tool Result:") and not c.startswith("[System Note"):
                                            yield c

                            followup_reply = await self._speak_agent_stream(_followup_gen())
                            if followup_reply:
                                self.chat_ctx.add_message(role="assistant", content=followup_reply)
                                if self._runtime is not None:
                                    self._runtime.state.add_message("AI", followup_reply)
                                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {followup_reply}")

                        except Exception as e:
                            logger.error(f"❌ Tool execution failed for {fn_name}: {e}", exc_info=True)
                    else:
                        logger.warning(f"⚠️ Tool '{fn_name}' requested by LLM but not found in active tools.")

        except Exception as exc:
            logger.error(f"❌ Error during conversation turn: {exc}", exc_info=True)

        finally:
            if self.running:
                self._update_state("listening")

    def _get_relevant_tools_for_turn(self, user_text: str) -> list[Callable]:
        """Dynamically selects only the relevant tools for this specific conversation turn."""
        if self._runtime is not None:
            matched = self._runtime.tool_registry.select_tools_for_turn(user_text)
            logger.info(f"🎯 [Dynamic Tools] Selected {len(matched)} synced tools for turn")
            return matched

        # Dynamic Tool Discovery & Pruning via VoiceController
        matched_tools = self.voice_controller.session_relevant_tools(user_text, is_verified=False)
        logger.info(f"🎯 [Dynamic Tools] Intent-routed {len(matched_tools)} tools for turn")
        return matched_tools

    def _find_tool_by_name(self, name: str) -> Optional[Callable]:
        """Matches tool name to tool in full registry."""
        tools_pool = getattr(self, "all_tools", self.active_tools)
        for tool in tools_pool:
            info = getattr(tool, "info", None)
            tool_name = (
                getattr(info, "name", None)
                or getattr(tool, "__name__", "")
                or getattr(getattr(tool, "_func", None), "__name__", "")
            )
            if tool_name == name:
                return tool
        return None

    async def _handle_rag(self, text: str) -> Optional[str]:
        """Performs RAG search (tenant vector DB when multi-tenant, else HttpRetriever)."""
        if self._runtime is not None:
            if not needs_rag(text):
                return None
            rag_cfg = self._runtime.org.get("rag_config") or {}
            emb_cfg = self._runtime.platform_config.get("embedding_config")
            top_k = int(rag_cfg.get("top_k") or 5)
            threshold = float(rag_cfg.get("similarity_threshold") or 0.0)
            scope = str(rag_cfg.get("visibility_scope") or "PUBLIC_CUSTOMER")
            self.voice_controller.rag_status = "retrieving"
            try:
                from runtime.vector_store import get_vector_store
                hits = await get_vector_store().search(
                    tenant_key=self._runtime.tenant_key,
                    query=text,
                    top_k=top_k,
                    similarity_threshold=threshold,
                    visibility_scope=scope,
                    embedding_config=emb_cfg,
                )
                if not hits:
                    return None
                snippets = []
                for h in hits:
                    self._runtime.state.add_document_citation(h["document_id"])
                    title = h.get("title") or "KB"
                    snippets.append(f"[{title}]: {h['content']}")
                joined = "\n\n".join(snippets)[:RAG_MAX_CONTEXT_CHARS]
                logger.info(f"📚 [Tenant RAG] Grounded {len(snippets)} snippet(s) for tenant={self._runtime.tenant_key}")
                return (
                    "[Knowledge Base Context — answer accurately using ONLY these verified excerpts]:\n"
                    f"{joined}"
                )
            except Exception as e:
                logger.warning(f"Tenant RAG search error: {e}")
                return None
            finally:
                self.voice_controller.rag_status = "idle"

        if self._retriever is None or not needs_rag(text):
            return None

        self.voice_controller.rag_status = "retrieving"
        try:
            logger.info(f"📚 [RAG Triggered] Searching Knowledge Base for query: '{text}'")
            search_task = asyncio.create_task(self._retriever.search(text, self._rag_config.top_k))
            done, _ = await asyncio.wait({search_task}, timeout=RAG_FILLER_DELAY)
            filler_handle = None
            if not done:
                # Play latency filler audio clip so user is not left in dead silence
                filler_handle = self.say("Let me check that policy for you real quick...", allow_interruptions=False)

            result = await asyncio.wait_for(asyncio.shield(search_task), timeout=RAG_TIMEOUT)
            if filler_handle:
                try:
                    await filler_handle.wait_for_playout(timeout=3.0)
                except Exception:
                    pass
            snippets = clean_snippets(result, top_k=self._rag_config.top_k, max_chars=RAG_MAX_CONTEXT_CHARS)
            msg = build_context_message(snippets, mode=self._rag_config.grounding_mode)
            if msg:
                logger.info(f"📚 [RAG Grounded] Injected {len(snippets)} knowledge snippet(s) into context")
            return msg
        except Exception as e:
            logger.warning(f"RAG search error: {e}")
            return None
        finally:
            self.voice_controller.rag_status = "idle"

    async def transfer_call(self, target: str) -> bool:
        """Connect the caller to `target` (the HR coordinator) through the SIP trunk, then release this AI session.

        While the coordinator's phone rings the caller hears a ring tone (played by the transfer manager through
        this session's audio queue). Returns False - and the AI carries on with the caller - if nobody picks up or
        the call has no Asterisk leg to hand over.
        """
        if self.transfer_handler is None:
            logger.warning(f"🔀 [Session {self.call_uuid}] transfer is not available on this call type")
            return False
        if self.tts:
            self.tts.interrupt()
        self.is_transferring = True
        ok = False
        try:
            ok = await self.transfer_handler(target, session=self)
        except Exception as e:
            logger.error(f"🔀 [Session {self.call_uuid}] transfer failed: {e}", exc_info=True)
            return False
        finally:
            if not ok:
                self.is_transferring = False
                self.transferred = False
                self.coordinator_connected = False
        if ok:
            self.transferred = True
            self.coordinator_connected = True
            self._emit_session_event("TRANSFERRED", call_state="TRANSFERRED", metadata={"target": target})
            # Release the AI session shortly after the tool returns. It must NOT hang up the caller:
            # hangup() skips the ARI channel delete once `transferred` is set.
            asyncio.get_running_loop().call_later(1.0, lambda: asyncio.ensure_future(self.hangup()))
        return ok

    async def hangup(self) -> None:
        """Ends the call cleanly across Asterisk ARI and AudioSocket."""
        if not self.running:
            return
        self.running = False
        logger.info(f"📴 [Session {self.call_uuid}] Hanging up call...")

        # Update FSM state to ENDING -> READY
        self.voice_controller.on_call_end(self.room_name)

        # Cancel in-flight turn, credit timer, and inbound audio tasks (avoid cancelling ourselves)
        current_task = asyncio.current_task()
        for task_attr in ("_current_turn_task", "_inbound_audio_task", "_credit_timer_task"):
            task = getattr(self, task_attr, None)
            if task and task is not current_task and not task.done():
                task.cancel()
            setattr(self, task_attr, None)

        # Close STT, TTS, Translator, and RAG HTTP session
        if self.stt:
            await self.stt.close()
        await self.tts.close()
        if hasattr(self, "translator") and self.translator:
            await self.translator.close()
        if self._retriever is not None:
            try:
                await self._retriever.close()
            except Exception as e:
                logger.debug(f"RAG retriever close notice: {e}")

        # Close AudioSocket writer
        await self.audio_queue.close()

        # Flush any remaining agent speech into recording, then release buffer
        if hasattr(self, "_agent_audio_buffer"):
            if self._wav_writer:
                while self._agent_audio_buffer:
                    try:
                        self._wav_writer.writeframes(self._agent_audio_buffer.popleft())
                    except Exception:
                        break
            self._agent_audio_buffer.clear()

        # Close local WAV recording
        if self._wav_writer:
            try:
                self._wav_writer.close()
                self._wav_writer = None
                if self._recording_wav_path:
                    logger.info(f"💾 [Recording] Audio recording saved: {self._recording_wav_path}")
            except Exception:
                pass

        # Upload recording & dispatch merged /call-completed webhook in multi-tenant mode
        if self._runtime is not None and not self._call_completed_dispatched:
            self._call_completed_dispatched = True
            await self._dispatch_call_completed()

        # Close Asterisk ARI channel if active (NOT after a transfer: the caller is now talking to the coordinator)
        if self.ari_http and self.channel_id and not self.transferred:
            try:
                del_url = f"{ARI_URL}/channels/{self.channel_id}"
                async with self.ari_http.delete(del_url) as resp:
                    logger.info(f"📴 [ARI] Channel {self.channel_id} hangup requested: {resp.status}")
            except Exception as e:
                logger.debug(f"ARI hangup notice: {e}")

        logger.info(f"✅ [Session {self.call_uuid}] Call session closed cleanly.")

    def _emit_session_event(
        self,
        event_type: str,
        *,
        call_state: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self._runtime is None:
            return
        from runtime.webhooks import get_webhook_dispatcher

        st = self._runtime.state
        coro = get_webhook_dispatcher().dispatch_session_event(
            tenant_key=st.tenant_key,
            external_call_id=st.external_call_id,
            event_type=event_type,
            asterisk_channel_id=self.channel_id or None,
            customer_phone_e164=st.caller_handle or None,
            call_state=call_state,
            metadata=metadata,
        )
        try:
            asyncio.create_task(coro)
        except RuntimeError:
            pass

    async def _dispatch_call_completed(self) -> None:
        if self._runtime is None:
            return
        from datetime import timezone
        from runtime.s3_uploader import upload_recording_to_s3
        from runtime.webhooks import get_webhook_dispatcher

        st = self._runtime.state
        if self.transferred:
            st.termination_reason = "TRANSFERRED_TO_HUMAN"

        duration_sec = max(1, int(round(time.monotonic() - st.started_monotonic)))
        billable_minutes = round(duration_sec / 60.0, 2)
        ended_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        rec_storage = self._runtime.platform_config.get("recording_storage")
        recording_url = await upload_recording_to_s3(
            self._recording_wav_path,
            st.tenant_key,
            st.external_call_id,
            rec_storage,
        )

        last_ai = next((m["content"] for m in reversed(st.messages) if m["sender_type"] == "AI"), "")
        summary = (
            f"{st.channel_type} session ({duration_sec}s, {len(st.messages)} message(s)). "
            + (f"Last response: {last_ai[:180]}" if last_ai else "")
        ).strip()

        payload = {
            "tenant_key": st.tenant_key,
            "external_call_id": st.external_call_id,
            "channel_type": st.channel_type,
            "caller_handle": st.caller_handle,
            "status": "ESCALATED" if self.transferred else "RESOLVED",
            "termination_reason": st.termination_reason,
            "error_code": st.error_code,
            "error_detail": st.error_detail,
            "ai_handled": not self.transferred,
            "detected_intent": st.detected_intent,
            "sentiment": "NEUTRAL",
            "resolution_type": "TRANSFERRED" if self.transferred else "AI_RESOLVED",
            "summary": summary,
            "recording_url": recording_url,
            "referenced_document_ids": st.referenced_document_ids,
            "created_ticket_numbers": st.created_ticket_numbers,
            "captured_customer_fields": {
                "name": st.captured_name or self.call_metadata.get("caller_name"),
                "email": st.captured_email,
                "phone": st.captured_phone,
                "verified": st.otp_verified,
            },
            "timing": {
                "started_at": st.started_at,
                "ended_at": ended_at,
                "duration_seconds": duration_sec,
                "billable_minutes": billable_minutes,
            },
            "provider_metrics": st.provider_metrics,
            "messages": st.messages,
            "tool_calls": st.tool_calls,
        }
        try:
            await get_webhook_dispatcher().dispatch_call_completed(payload)
        except Exception as exc:
            logger.warning("Could not dispatch /call-completed for %s: %s", st.external_call_id, exc)
