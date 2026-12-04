"""
hr_voice_agent/asterisk/voice_session.py

Active Call Session Orchestrator for Asterisk Telephony
======================================================
Manages full lifecycle of one live phone call:
  - AudioSocket bidirectional streaming (8kHz PCM)
  - Deepgram streaming STT + VAD barge-in detection
  - Streaming TTS with sentence pipelining
  - VoiceController 12-state FSM transitions & GlobalMonitor telemetry
  - Domain Goal execution (g01-g13), Employee Verification, DTMF fallback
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
    DEEPGRAM_LANGUAGE,
    INDIC_CONFORMER_DIR,
    LOCAL_STT_LANGUAGE,
    LOCAL_STT_DECODER,
    LOCAL_TTS_URL,
    LOCAL_TTS_SPEAKER,
    EDGE_TTS_VOICE,
    EDGE_TTS_RATE,
    INDIC_TRANS_ENABLED,
    INDIC_TRANS_EN_INDIC_DIR,
    INDIC_TRANS_INDIC_EN_DIR,
    OLLAMA_MODEL,
    OLLAMA_BASE_URL,
    RAG_TIMEOUT,
    RAG_FILLER_DELAY,
    RAG_MAX_CONTEXT_CHARS,
    RAG_FILLER_MODE,
    ARI_URL,
)
from prompts import (
    INBOUND_INSTRUCTIONS,
    INBOUND_INSTRUCTIONS_LOCAL,
    OUTBOUND_LEAVE_VERIFICATION_INSTRUCTIONS,
    OUTBOUND_REMINDER_INSTRUCTIONS,
)
COORDINATOR_PHONE_NUMBER = os.environ.get("COORDINATOR_PHONE_NUMBER", "+918925355704")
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
from pipeline.indic_stt import IndicConformerSTT
from models.llm_selector import build_llm, get_llm_choice
from pipeline.tts_client import StreamingTTSClient
from services.indic_translator import IndicTrans2Translator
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
    """Buffers DTMF digits and triggers completion on 4-digit employee IDs."""

    def __init__(self, on_id_complete: Optional[Callable[[str], Any]] = None):
        self.buffer: list[str] = []
        self.on_id_complete = on_id_complete
        self._completion_event = asyncio.Event()
        self._collected_id: Optional[str] = None

    def on_digit(self, digit: str) -> None:
        if digit in "0123456789":
            self.buffer.append(digit)
            logger.info(f"🔢 [DTMF Collector] Digit '{digit}' recorded. Buffer: {''.join(self.buffer)}")
            if len(self.buffer) == 4:
                emp_id = "".join(self.buffer)
                self._collected_id = emp_id
                self._completion_event.set()
                if self.on_id_complete:
                    res = self.on_id_complete(emp_id)
                    if asyncio.iscoroutine(res):
                        asyncio.create_task(res)
        elif digit == "*":
            self.clear()
            logger.info("🔢 [DTMF Collector] Buffer cleared via '*'")

    async def wait_for_id(self, timeout: float = 25.0) -> Optional[str]:
        """Awaits collection of 4-digit employee ID from keypad."""
        if len(self.buffer) == 4:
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
        self.call_metadata = dict(call_metadata or {})    # outbound: employee_id, employee_name, reminder_prompt, to_number

        self.room_name = f"ast-{self.call_uuid[:8]}"
        self.running = True
        self.agent_state = "initializing"

        # Session attributes required by tools & helpers
        self.verified_employee_id: Optional[str] = None
        self.verified_employee_name: Optional[str] = None
        self._candidate_employee_id: Optional[str] = None
        self._candidate_employee_name: Optional[str] = None
        self.coordinator_connected: bool = False
        self.is_transferring: bool = False
        self.call_session = CallSession(room_name=self.room_name, call_type=self.call_type)

        # Telephony / Audio queues
        self.audio_queue = AudioSocketWriterQueue(writer, sample_rate=self.sample_rate)
        self._agent_audio_buffer: deque[bytes] = deque(maxlen=500)
        self.audio_queue.on_frame_sent = self._on_agent_frame_sent
        self._speaking_start_time: float = 0.0
        self.tts = StreamingTTSClient(
            api_key=TTS_API_KEY or "",
            audio_queue=self.audio_queue,
            sample_rate=self.sample_rate,
            model=TTS_MODEL,
            provider=TTS_PROVIDER,
            voice=TTS_VOICE,
            local_tts_url=LOCAL_TTS_URL,
            local_tts_speaker=LOCAL_TTS_SPEAKER,
            edge_voice=EDGE_TTS_VOICE,
            edge_rate=EDGE_TTS_RATE,
        )
        self.translator = IndicTrans2Translator(
            en_indic_dir=INDIC_TRANS_EN_INDIC_DIR,
            indic_en_dir=INDIC_TRANS_INDIC_EN_DIR,
            target_lang=LOCAL_STT_LANGUAGE if STT_PROVIDER in ("indic", "indic_conformer", "local") else "en",
            enabled=INDIC_TRANS_ENABLED,
        )
        self.stt: Optional[Any] = None
        self.dtmf_detector = InBandDtmfDetector8k(sample_rate=self.sample_rate)
        self.dtmf_collector = AsteriskDtmfCollector(on_id_complete=self._on_dtmf_id_collected)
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
        self.all_tools = self.voice_controller.session_all_tools()
        self.active_tools = self.all_tools
        self.verified_employee_id: Optional[str] = None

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
        prompt = self._build_system_prompt(today_str)
        self.chat_ctx = ChatContext()
        self.chat_ctx.add_message(role="system", content=prompt)

        # RAG Pipeline initialization
        self._retriever: Optional[HttpRetriever] = None
        self._rag_filler: Optional[RagFiller] = None
        self._rag_config = RagConfig()
        self._init_rag()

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
        """Use the LLM chosen once at startup by llm_selector (local Ollama unless a cloud key is configured)."""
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
        if STT_PROVIDER in ("indic", "indic_conformer", "local"):
            logger.info(
                f"🎙️ [VoiceSession] Using IndicConformerSTT (lang={LOCAL_STT_LANGUAGE}, decoder={LOCAL_STT_DECODER})"
            )
            self.stt = IndicConformerSTT(
                model_dir=INDIC_CONFORMER_DIR,
                sample_rate=self.sample_rate,
                language=LOCAL_STT_LANGUAGE or STT_LANGUAGE or "hi",
                decoder=LOCAL_STT_DECODER or "ctc",
                on_speech_started=self._on_user_speech_started,
                on_interim=self._on_user_interim_transcript,
                on_speech_final=self._on_user_speech_final,
            )
            asyncio.create_task(self.stt.start(), name="IndicConformerSTTConnect")
        else:
            self.stt = StreamingSTTClient(
                api_key=STT_API_KEY or "",
                sample_rate=self.sample_rate,
                model=STT_MODEL or "nova-3",
                language=STT_LANGUAGE or "en",
                on_speech_started=self._on_user_speech_started,
                on_interim=self._on_user_interim_transcript,
                on_speech_final=self._on_user_speech_final,
            )
            asyncio.create_task(self.stt.start(), name="DeepgramSTTConnect")

        # Start background inbound audio loop (Asterisk AudioSocket -> STT + DTMF)
        self._inbound_audio_task = asyncio.create_task(self._inbound_audio_loop(), name="AsteriskInboundAudio")

        # Play initial agent greeting — fires immediately after the ARI bridge settles
        asyncio.create_task(self._play_greeting())

    def _active_indic_lang(self) -> str:
        if STT_PROVIDER not in ("indic", "indic_conformer", "local"):
            return "en"
        return (LOCAL_STT_LANGUAGE or "en").split("-", 1)[0].strip().lower()

    def _build_system_prompt(self, today_str: str) -> str:
        """Inbound prompt for inbound/assistant calls; the matching outbound prompt for employee outbound calls."""
        m = self.call_metadata
        name = m.get("employee_name") or "the employee"
        emp_id = m.get("employee_id") or ""
        if self.call_type == "leave_verification":
            prompt = OUTBOUND_LEAVE_VERIFICATION_INSTRUCTIONS.format(
                employee_name=name, employee_id=emp_id, today_str=today_str)
        elif self.call_type in ("scheduled_reminder", "policy_acknowledgement"):
            prompt = OUTBOUND_REMINDER_INSTRUCTIONS.format(
                employee_name=name, employee_id=emp_id, today_str=today_str,
                reminder_prompt=m.get("reminder_prompt") or "A general reminder from HR.")
        else:
            llm = getattr(self, "llm", None)
            is_local_only = getattr(llm, "provider", "") == "ollama" or isinstance(llm, OllamaLLM)
            if is_local_only:
                prompt = INBOUND_INSTRUCTIONS_LOCAL.format(today_str=today_str)
            else:
                prompt = INBOUND_INSTRUCTIONS.format(today_str=today_str)

        lang_names = {
            "kn": "Kannada",
            "hi": "Hindi",
            "ta": "Tamil",
            "te": "Telugu",
            "ml": "Malayalam",
        }
        lang_code = self._active_indic_lang()
        translator_active = getattr(self, "translator", None) and self.translator.is_active
        if lang_code in lang_names and not translator_active:
            lang_name = lang_names[lang_code]
            prompt += (
                f"\n\nLANGUAGE REQUIREMENT: Always respond naturally in {lang_name} "
                f"(using {lang_name} script), keeping responses concise for voice. "
                f"Keep tool names and JSON arguments in English."
            )
        return prompt

    def _opening_line(self) -> str:
        """First thing the agent says: a welcome for inbound calls, an introduction for outbound calls."""
        name = self.call_metadata.get("employee_name") or "the employee"
        if self.call_type == "leave_verification":
            return f"Hello, is this {name}? I'm calling from HR regarding your leave request."
        if self.call_type in ("scheduled_reminder", "policy_acknowledgement"):
            return f"Hello, is this {name}? I'm calling from HR with a scheduled notification."
        if self.call_type == "assistant":
            return "Hello! This is the Eoxys HR voice assistant calling. How can I help you today?"
        return "Hello! Welcome to Eoxys HR voice assistant. Please say or enter your employee ID to get started."

    def _localize_verify_prompt(self, verify_speech: str) -> str:
        """Formats 'This is employee ID X, Name — is that correct?' in the active Indic language."""
        if getattr(self, "translator", None) and self.translator.is_active:
            # IndicTrans2 will translate the English prompt cleanly in _speak_translated()
            return verify_speech
        lang_code = self._active_indic_lang()
        m = re.search(r"ID\s+(\d+),\s*([^—\-\?]+)", verify_speech)
        if not m or lang_code == "en":
            return verify_speech
        emp_id, name = m.group(1).strip(), m.group(2).strip()
        templates = {
            "kn": f"ಇದು ಉದ್ಯೋಗಿ ಐಡಿ {emp_id}, {name} — ಇದು ಸರಿಯೇ?",
            "hi": f"यह कर्मचारी आईडी {emp_id}, {name} है — क्या यह सही है?",
            "ta": f"இது பணியாளர் ஐடி {emp_id}, {name} — இது சரியா?",
            "te": f"ఇది ఉద్యోగి ఐడి {emp_id}, {name} — ఇది సరైనదేనా?",
            "ml": f"ഇത് ജീവനക്കാരന്റെ ഐഡി {emp_id}, {name} ആണ് — ഇത് ശരിയാണോ?",
        }
        return templates.get(lang_code, verify_speech)

    async def _speak_translated(self, english_text: str) -> None:
        """Translates English text to target language when translator is active, then speaks it."""
        to_speak = english_text
        if getattr(self, "translator", None) and self.translator.is_active:
            to_speak = await self.translator.to_target(english_text)
        await self.tts.speak_text(to_speak)
        await self.tts.wait_for_playout()

    async def _play_greeting(self) -> None:
        """Plays the opening HR assistant greeting."""
        # Wait long enough for the ARI mixing bridge to be fully established
        # before streaming audio — 0.3s was too short; Asterisk would drop frames
        # that arrived before the bridge channels were joined.
        await asyncio.sleep(1.5)
        local_greetings = {
            "kn": (
                "ನಮಸ್ಕಾರ! ಇಆಕ್ಸಿಸ್ ಎಚ್‌ಆರ್ ವಾಯ್ಸ್ ಅಸಿಸ್ಟೆಂಟ್‌ಗೆ ಸ್ವಾಗತ. "
                "ಮುಂದುವರೆಯಲು ದಯವಿಟ್ಟು ನಿಮ್ಮ ನಾಲ್ಕು ಅಂಕಿಯ ಉದ್ಯೋಗಿ ಐಡಿಯನ್ನು ಹೇಳಿ ಅಥವಾ ನಮೂದಿಸಿ."
            ),
            "hi": (
                "नमस्ते! ईऑक्सिस एचआर वॉयस असिस्टेंट में आपका स्वागत है। "
                "आगे बढ़ने के लिए कृपया अपना चार अंकों का कर्मचारी आईडी बताएं या दर्ज करें।"
            ),
            "ta": (
                "வணக்கம்! ஈயாக்சிஸ் மனிதவள குரல் உதவியாளருக்கு நல்வரவு. "
                "தொடர உங்கள் நான்கு இலக்க பணியாளர் அடையாள எண்ணைக் கூறவும்."
            ),
            "te": (
                "నమస్కారం! ఈఆక్సిస్ హెచ్ఆర్ వాయిస్ అసిస్టెంట్‌కు స్వాగతం. "
                "కొనసాగడానికి దయచేసి మీ నాలుగు అంకెల ఉద్యోగి ఐడిని చెప్పండి లేదా నమోదు చేయండి."
            ),
            "ml": (
                "നമസ്കാരം! ഇഓക്സിസ് എച്ച്ആർ വോയ്സ് അസിസ്റ്റന്റിലേക്ക് സ്വാഗതം. "
                "തുടരുന്നതിന് ദയവായി നിങ്ങളുടെ നാലക്ക ജീവനക്കാരന്റെ ഐഡി പറയുക അല്ലെങ്കിൽ നൽകുക."
            ),
        }
        lang_code = self._active_indic_lang()
        if self.call_type == "inbound" and lang_code in local_greetings:
            greeting = local_greetings[lang_code]
        else:
            greeting = self._opening_line()

        self.chat_ctx.add_message(role="assistant", content=greeting)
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
        prev_state = getattr(self, "agent_state", "")
        self.agent_state = new_state
        if new_state == "speaking":
            self._speaking_start_time = time.monotonic()
        elif prev_state == "speaking":
            self._speaking_ended_at = time.monotonic()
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
            if elapsed_speaking < 1.5:
                logger.debug(f"⚡ [Barge-In] Ignored onset acoustic reflection ({elapsed_speaking:.2f}s)")
                return
            if STT_PROVIDER in ("indic", "indic_conformer", "local"):
                logger.info("⚡ [Barge-In] Caller spoke over agent -> interrupting agent speech.")
                self.interrupt()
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

    async def _on_dtmf_id_collected(self, emp_id: str) -> None:
        """Handles 4 digits collected from phone keypad."""
        logger.info(f"🔐 [DTMF Keypad] 4-digit employee ID entered: {emp_id}")
        # Execute turn directly (fast-path verifies ID in ~50ms without duplicate "Let me verify" speech)
        await self._process_user_turn(f"My employee ID is {emp_id}")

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
                    # 1. Forward raw PCM to STT.
                    # While agent is speaking, suppress quiet acoustic echo (first 1.5s) and
                    # require a higher RMS threshold (1200) afterward so real caller barge-in works.
                    if self.stt:
                        if self.agent_state == "speaking":
                            elapsed_speaking = time.monotonic() - getattr(self, "_speaking_start_time", 0.0)
                            if elapsed_speaking < 1.5:
                                if hasattr(self.stt, "reset"):
                                    self.stt.reset()
                            elif STT_PROVIDER in ("indic", "indic_conformer", "local"):
                                await self.stt.send_audio(payload, threshold_override=1200.0)
                            else:
                                await self.stt.send_audio(payload)
                        elif (time.monotonic() - getattr(self, "_speaking_ended_at", 0.0)) < 0.35:
                            if hasattr(self.stt, "reset"):
                                self.stt.reset()
                        else:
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
        Consumes streaming LLM tokens. If IndicTrans2 is active, translates each
        sentence to the target Indic language before speaking.
        """
        reply_chunks: list[str] = []

        if not (getattr(self, "translator", None) and self.translator.is_active):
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
                        logger.info(f"🌐 [IndicTrans2 LLM -> TTS]: '{complete_sentence}' => '{target_sentence}'")
                        await self.tts.speak_text(target_sentence)
                else:
                    break

        if buffer.strip() and self.running:
            target_trailing = await self.translator.to_target(buffer.strip())
            logger.info(f"🌐 [IndicTrans2 LLM -> TTS Trailing]: '{buffer.strip()}' => '{target_trailing}'")
            await self.tts.speak_text(target_trailing)

        await self.tts.wait_for_playout()
        return "".join(reply_chunks).strip()

    async def _process_user_turn(self, user_text: str) -> None:
        """Orchestrates translation, RAG check, LLM generation, tool execution, and TTS."""
        logger.info(f"🗣️ [Caller Turn]: '{user_text}'")
        self._update_state("thinking")

        english_user_text = user_text
        if getattr(self, "translator", None) and self.translator.is_active and not user_text.isascii():
            english_user_text = await self.translator.to_english(user_text)
            logger.info(f"🌐 [IndicTrans2 STT -> LLM]: '{user_text}' => '{english_user_text}'")

        # 0a. Instant Spoken Employee ID Fast-Path (eliminates LLM delay for 4-digit ID)
        if not self.verified_employee_id and not getattr(self, "_candidate_employee_id", None):
            WORD_TO_DIGIT = {
                "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3",
                "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"
            }
            words = re.findall(r"\b[a-zA-Z0-9]+\b", (english_user_text or "").lower())
            extracted_digits = "".join(WORD_TO_DIGIT.get(w, w if w.isdigit() else "") for w in words)
            id_match = re.search(r"\b(10[0-1][0-9])\b", extracted_digits) or re.search(r"\b(10[0-1][0-9])\b", english_user_text or "")
            if id_match:
                candidate_id = id_match.group(1)
                logger.info(f"⚡ [Fast-Path] Extracted spoken employee ID: {candidate_id}")
                tool_fn = self._find_tool_by_name("get_employee_by_id")
                exec_result = await default_tool_guardrail.execute_tool(
                    tool_callable=tool_fn,
                    tool_name="get_employee_by_id",
                    tool_args={"employee_id": candidate_id},
                    caller_employee_id=self.verified_employee_id,
                    context=self.run_ctx,
                    timeout_seconds=3.5,
                ) if tool_fn else {"success": False}
                if exec_result.get("success"):
                    res_content = str(exec_result.get("data", ""))
                    logger.info(f"✅ [Fast-Path Tool Result] get_employee_by_id -> {res_content[:100]}")
                    verify_match = re.search(r"VERIFY WITH CALLER:\s*([^?]+\?)", res_content)
                    if verify_match:
                        verify_speech = self._localize_verify_prompt(verify_match.group(1).strip())
                        self._candidate_employee_id = candidate_id
                        name_match = re.search(r"ID \d+,\s*([^—\-\?]+)", verify_speech)
                        if name_match:
                            self._candidate_employee_name = name_match.group(1).strip()
                        self.chat_ctx.add_message(role="user", content=english_user_text)
                        self.chat_ctx.add_message(role="assistant", content=verify_speech)
                        self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User]: {user_text}")
                        self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {verify_speech}")
                        self._update_state("speaking")
                        await self._speak_translated(verify_speech)
                        if self.running:
                            self._update_state("listening")
                        return

        # 0. Caller Identity Confirmation Guard (Instant readback affirmation handling)
        if not self.verified_employee_id and getattr(self, "_candidate_employee_id", None):
            cleaned_user = re.sub(r"[^\w\s]", "", (english_user_text or "").lower()).strip()
            affirmations = {
                "yes", "yeah", "yep", "ok", "okay", "thats me", "that is me",
                "correct", "thats correct", "that is correct", "yes correct",
                "right", "thats right", "that is right",
                "sure", "it is me", "yes that is me", "yes thats me", "yes it is", "i am", "yes i am",
                "ಎಸ್", "ಯಸ್", "ಹೌದು", "ಸರಿ", "ಹೌದು ನಾನೇ",
                "हां", "हाँ", "जी", "जी हां", "सही है",
                "ஆம்", "ஆமா", "சரி",
                "అవును", "సరే",
            }
            denials = {
                "no", "nope", "not me", "wrong", "thats not me", "that is not me", "incorrect",
                "ಇಲ್ಲ", "ನಾನಲ್ಲ", "ತಪ್ಪು",
                "नहीं", "नही", "गलत",
                "இல்லை", "தவறு",
                "కాదు", "తప్పు",
            }

            is_affirmation = any(aff == cleaned_user or cleaned_user.startswith(aff + " ") for aff in affirmations)
            is_denial = any(den == cleaned_user or cleaned_user.startswith(den + " ") for den in denials)
            has_other_intent = any(
                kw in cleaned_user
                for kw in ("leave", "salary", "pay", "attend", "punch", "wfh", "policy", "ticket", "benefit", "holiday", "calendar", "coordinator")
            )

            if is_affirmation and not has_other_intent:
                self.verified_employee_id = self._candidate_employee_id
                setattr(self.run_ctx.session, "verified_employee_id", self._candidate_employee_id)
                emp_name = getattr(self, "_candidate_employee_name", None) or "there"
                self._candidate_employee_id = None
                logger.info(f"🔒 [Identity Verified] Confirmed employee {self.verified_employee_id} ({emp_name})")

                confirm_speech = f"Thank you, {emp_name}! Your identity is confirmed. How can I assist you with HR today?"
                self.chat_ctx.add_message(role="user", content=english_user_text)
                self.chat_ctx.add_message(role="assistant", content=confirm_speech)
                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User]: {user_text}")
                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {confirm_speech}")

                self._update_state("speaking")
                await self._speak_translated(confirm_speech)
                if self.running:
                    self._update_state("listening")
                return

            elif is_affirmation and has_other_intent:
                self.verified_employee_id = self._candidate_employee_id
                setattr(self.run_ctx.session, "verified_employee_id", self._candidate_employee_id)
                emp_name = getattr(self, "_candidate_employee_name", None) or "there"
                self._candidate_employee_id = None
                logger.info(f"🔒 [Identity Verified] Confirmed employee {self.verified_employee_id} ({emp_name}) with intent")
                self.chat_ctx.add_message(
                    role="system",
                    content=f"[System Note]: Caller identity confirmed as employee {self.verified_employee_id} ({emp_name}). Proceed to answer their request directly."
                )

            elif is_denial:
                self._candidate_employee_id = None
                self._candidate_employee_name = None
                logger.info("⚠️ [Identity Denied] Caller indicated ID was incorrect.")
                denial_speech = "I apologize. Please state your 4-digit employee ID again, or enter it using your phone keypad."
                self.chat_ctx.add_message(role="user", content=english_user_text)
                self.chat_ctx.add_message(role="assistant", content=denial_speech)
                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [User]: {user_text}")
                self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {denial_speech}")

                self._update_state("speaking")
                await self._speak_translated(denial_speech)
                if self.running:
                    self._update_state("listening")
                return

        # 1. Check RAG Retrieval
        rag_context_msg = await self._handle_rag(english_user_text)

        # 2. Append User Message
        self.chat_ctx.add_message(role="user", content=english_user_text)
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
                        # Check both translated English text and original caller text
                        caller_words = re.sub(r'[^\w\s]', '', (english_user_text or "").lower()).strip()
                        orig_words = re.sub(r'[^\w\s]', '', (user_text or "").lower()).strip()
                        combined_words = f"{caller_words} {orig_words}".strip()
                        explicit_end = any(
                            k in combined_words
                            for k in (
                                "bye", "goodbye", "end call", "hang up", "disconnect",
                                "that's all", "thats all", "no thank you", "no thanks",
                                "nothing else", "i'm done", "im done", "no more questions",
                                "that is all", "thats enough", "that is enough", "enough is enough",
                                "ಇಷ್ಟ ಸಾಕು", "ಇಷ್ಟೇ ಸಾಕು", "ಸಾಕು", "ಇಲ್ಲ ಬೇಡ",
                                "ಏನೂ ಇಲ್ಲ", "ಏನು ಇಲ್ಲ", "ಬೇರೆ ಏನೂ ಇಲ್ಲ", "ಇಲ್ಲ ಏನೂ ಇಲ್ಲ", "ಇಲ್ಲ ಏನು ಇಲ್ಲ",
                                "ಬೇಡ", "ಧನ್ಯವಾದಗಳು", "ಬೈ",
                                "कुछ नहीं", "और कुछ नहीं", "धन्यवाद", "अलविदा",
                                "வேறொன்றுமில்லை", "வேண்டாம்", "நன்றி",
                                "ఏమీ లేదు", "వద్దు", "ధన్యవాదాలు",
                            )
                        )
                        last_assistant_msg = ""
                        for msg in reversed(self.chat_ctx.items):
                            if getattr(msg, "role", None) == "assistant":
                                last_assistant_msg = (getattr(msg, "content", "") or "").lower()
                                break
                        asked_anything_else = any(
                            phrase in last_assistant_msg
                            for phrase in (
                                "anything else", "any other", "further help", "else i can", "assist you with",
                                "ಸಹಾಯ", "ತಿಳಿಯಲು", "ಮತ್ತೇನಾದರೂ", "ಇನ್ನೇನು", "ಇನ್ನೇನಾದರೂ",
                                "और कुछ", "सहायता", "मदद",
                                "வேறு ஏதாவது", "உதவி",
                                "ఇంకేమైనా", "సహాయం",
                            )
                        )
                        declined_set = (
                            "no", "no no", "nope", "nah", "nothing", "not really", "no all good", "all good",
                            "thank you", "thanks", "thanks a lot", "im good", "i am good", "no im good", "no i am good",
                            "enough", "no thanks", "not needed",
                            "ಇಲ್ಲ", "ಇಲ್ಲ ಬೇಡ", "ಏನೂ ಇಲ್ಲ", "ಏನು ಇಲ್ಲ", "ಬೇಡ", "ಧನ್ಯವಾದ", "ಧನ್ಯವಾದಗಳು", "ಸಾಕು",
                            "नहीं", "कुछ नहीं", "ನಹಿ",
                            "இல்லை", "வேண்டாம்",
                            "లేదు", "వద్దు",
                        )
                        declined_further_help = caller_words in declined_set or orig_words in declined_set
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
                            # 1 & 2 & 4. Execute through ToolExecutionGuardrail (least-privilege, timeout, breaker, sanitization)
                            verified_id = self.verified_employee_id or getattr(self.run_ctx.session, "verified_employee_id", None)
                            if fn_name == "transfer_to_coordinator":
                                # hold message (<=8s) + ring time + 5s grace + join; never cut the transfer short
                                tool_timeout = float(os.environ.get("COORDINATOR_DIAL_TIMEOUT_SECONDS", "30")) + 25.0
                            elif fn_name == "collect_employee_id_via_keypad":
                                tool_timeout = 45.0
                            else:
                                tool_timeout = 3.5
                            exec_result = await default_tool_guardrail.execute_tool(
                                tool_callable=tool_fn,
                                tool_name=fn_name,
                                tool_args=args,
                                caller_employee_id=verified_id,
                                context=self.run_ctx,
                                timeout_seconds=tool_timeout,
                            )

                            # Sync verified employee ID if identity tool just succeeded
                            if fn_name in ("get_employee_by_id", "collect_employee_id_via_keypad"):
                                emp_id_arg = args.get("employee_id")
                                if emp_id_arg:
                                    self._candidate_employee_id = str(emp_id_arg).strip()
                                if exec_result.get("success") and "VERIFY WITH CALLER:" in str(exec_result.get("data", "")):
                                    name_match = re.search(r"This is employee ID \d+,\s*([^—?]+)", str(exec_result["data"]))
                                    if name_match:
                                        self._candidate_employee_name = name_match.group(1).strip()
                                        self.verified_employee_name = self._candidate_employee_name

                            new_verified = getattr(self.run_ctx.session, "verified_employee_id", None)
                            if new_verified and new_verified != self.verified_employee_id:
                                self.verified_employee_id = new_verified
                                logger.info(f"🔒 [Identity Locked] Session verified for employee {self.verified_employee_id}")

                            if exec_result["success"]:
                                res_content = exec_result["data"]
                                logger.info(f"✅ [Tool Result] {fn_name} -> {str(res_content)[:100]}")

                                # Fast-path verification prompt to eliminate 7-8s secondary LLM inference delay
                                if fn_name in ("get_employee_by_id", "collect_employee_id_via_keypad") and "VERIFY WITH CALLER:" in str(res_content):
                                    verify_match = re.search(r"VERIFY WITH CALLER:\s*([^?]+\?)", str(res_content))
                                    if verify_match:
                                        verify_speech = self._localize_verify_prompt(verify_match.group(1).strip())
                                        await self._speak_translated(verify_speech)
                                        self.chat_ctx.add_message(role="assistant", content=verify_speech)
                                        self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {verify_speech}")
                                        continue

                                # ── Template Fast-Path: skip second LLM call for known data tools ──
                                # For structured data tools we can format a natural spoken reply
                                # directly from the raw result, saving 15-35s of Ollama inference.
                                template_reply = self._format_tool_result_as_speech(fn_name, res_content)
                                if template_reply:
                                    logger.info(f"⚡ [Template Fast-Path] {fn_name} → skipping LLM summary call")
                                    await self._speak_translated(template_reply)
                                    self.chat_ctx.add_message(role="assistant", content=template_reply)
                                    self._append_transcript_log(f"[{datetime.now().strftime('%H:%M:%S')}] [Assistant]: {template_reply}")
                                    if self.running:
                                        self._update_state("listening")
                                    continue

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
        """
        Dynamically selects only the relevant tools for this specific conversation turn.
        Prevents exhausting LLM rate limits (e.g. Groq 7,000 ITPM) by pruning
        the prompt tool schema from 44 tools (~5,400 tokens) down to 2-5 tools (~400 tokens).
        """
        is_verified = bool(self.verified_employee_id)
        if not is_verified:
            msgs = self.chat_ctx.messages() if callable(self.chat_ctx.messages) else self.chat_ctx.messages
            for msg in msgs:
                content = str(getattr(msg, "content", "") or "").lower()
                if (
                    "identity locked to employee" in content
                    or "your identity is confirmed" in content
                    or "confirmed your identity" in content
                    or "identity confirmed" in content
                ):
                    is_verified = True
                    break

        # Dynamic Tool Discovery & Pruning via VoiceController
        matched_tools = self.voice_controller.session_relevant_tools(user_text, is_verified=is_verified)
        logger.info(f"🎯 [Dynamic Tools] Intent-routed {len(matched_tools)} tools for turn (verified={is_verified}, saving ~5,000 tokens)")
        return matched_tools

    def _format_tool_result_as_speech(self, tool_name: str, result: Any) -> Optional[str]:
        """
        Template-based fast-path: convert structured tool results into a natural
        spoken reply WITHOUT calling the LLM. Returns None if the tool is not
        handled here (falls back to LLM summarization).

        Saves 15-35s of Ollama inference per tool turn for common data queries.
        """
        name = getattr(self, "verified_employee_name", None) or "there"
        res = str(result)

        try:
            # ── Leave balance (all types) ──────────────────────────────────────
            if tool_name == "get_all_leave_balances":
                # Parse "Casual Leave: 4 available; Sick/Medical Leave: 5 available; ..."
                pairs = re.findall(r"([A-Za-z /]+(?:Leave|LWP|LOP|Comp Off)[A-Za-z /]*?):\s*(\d+|unlimited)\s*available", res)
                if pairs:
                    parts = []
                    for leave_type, count in pairs:
                        parts.append(f"{leave_type.strip()} {count}")
                    return f"Your leave balances are: {', '.join(parts)}. Is there anything else I can help you with?"

            # ── Single leave type balance ──────────────────────────────────────
            if tool_name == "get_leave_balance":
                # Do not short-circuit if the caller is in the middle of applying for leave
                recent_user = " ".join(
                    (getattr(m, "content", "") or "").lower()
                    for m in self.chat_ctx.items[-6:]
                    if getattr(m, "role", None) == "user"
                )
                if any(w in recent_user for w in ("apply", "need", "want", "take", "request", "off", "tomorrow")):
                    return None
                m = re.search(r"(\d+)\s+(?:days?\s+)?(?:of\s+)?(.+?)(?:\s+leave)?\s+(?:available|remaining|left)", res, re.I)
                if m:
                    return f"You have {m.group(1)} days of {m.group(2).strip()} leave available. Anything else?"
                # Fallback: speak the raw result if short enough
                if len(res) < 120:
                    return f"{res.strip()} Is there anything else?"

            # ── Attendance summary ─────────────────────────────────────────────
            if tool_name in ("get_attendance_summary", "get_attendance"):
                if len(res) < 200:
                    # Strip internal labels and speak directly
                    clean = re.sub(r"\[.*?\]", "", res).strip()
                    return f"Here's your attendance summary: {clean}. Anything else I can help with?"

            # ── Leave application result ───────────────────────────────────────
            if tool_name in ("apply_leave", "submit_leave_request"):
                if "success" in res.lower() or "applied" in res.lower() or "submitted" in res.lower():
                    return f"Your leave request has been submitted successfully. You'll receive a confirmation email shortly. Is there anything else?"
                if "error" in res.lower() or "fail" in res.lower():
                    return f"I'm sorry, there was an issue submitting your leave request. {res[:80].strip()}. Please try again or contact HR."

            # ── Holiday list ───────────────────────────────────────────────────
            if tool_name in ("get_holidays", "list_holidays"):
                if len(res) < 300:
                    clean = re.sub(r"\[.*?\]", "", res).strip()
                    return f"Here are the upcoming holidays: {clean}. Is there anything else?"

            # ── Policy / RAG result ────────────────────────────────────────────
            if tool_name in ("search_policy", "get_policy"):
                if len(res) < 250:
                    return f"{res.strip()} Is there anything else I can help you with?"

        except Exception:
            pass  # Any parsing error → fall back to LLM

        return None  # Not handled → use LLM summarization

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
        """Performs RAG search and returns context grounding message if needed."""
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

        # Cancel in-flight turn and inbound audio tasks (avoid cancelling ourselves)
        current_task = asyncio.current_task()
        for task_attr in ("_current_turn_task", "_inbound_audio_task"):
            task = getattr(self, task_attr, None)
            if task and task is not current_task and not task.done():
                task.cancel()
            setattr(self, task_attr, None)

        # Close STT, TTS, and RAG HTTP session
        if self.stt:
            await self.stt.close()
        await self.tts.close()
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

        # Close Asterisk ARI channel if active (NOT after a transfer: the caller is now talking to the coordinator)
        if self.ari_http and self.channel_id and not self.transferred:
            try:
                del_url = f"{ARI_URL}/channels/{self.channel_id}"
                async with self.ari_http.delete(del_url) as resp:
                    logger.info(f"📴 [ARI] Channel {self.channel_id} hangup requested: {resp.status}")
            except Exception as e:
                logger.debug(f"ARI hangup notice: {e}")

        logger.info(f"✅ [Session {self.call_uuid}] Call session closed cleanly.")
