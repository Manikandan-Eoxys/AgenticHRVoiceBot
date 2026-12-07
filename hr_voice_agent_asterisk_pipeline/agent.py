"""
hr_voice_agent_asterisk_pipeline/agent.py

Asterisk ARI + AudioSocket Telephony Daemon Entrypoint
======================================================
Dedicated service daemon for Asterisk-based telephony backend.
Supports:
  1. Configuration validation on startup
  2. Single-instance initialization of GlobalMonitorFSM, DB prewarming, and background daemons
  3. Real-time bidirectional audio transport via AudioSocket TCP server
  4. ARI Stasis event listener and call orchestration (bridge + externalMedia)
  5. Multi-call isolation with CallContext
  6. DTMF keypad collection, employee verification, RAG, and coordinator transfer
  7. Graceful shutdown on SIGINT and SIGTERM
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# Ensure hr_voice_agent directory is on sys.path
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Load .env
env_file = BASE_DIR / ".env"
if env_file.exists():
    load_dotenv(env_file, override=True)
else:
    load_dotenv(override=True)

from config import (
    ARI_URL,
    ARI_WS_URL,
    ARI_USER,
    ARI_PASSWORD,
    ARI_APP_NAME,
    AST_BRIDGE_HOST,
    AST_BRIDGE_ADVERTISE_HOST,
    AST_BRIDGE_PORT,
    AST_SAMPLE_RATE,
    STT_API_KEY,
    STT_MODEL,
    STT_LANGUAGE,
    STT_PROVIDER,
    TTS_API_KEY,
    TTS_MODEL,
    TTS_PROVIDER,
    DEEPGRAM_API_KEY,
    MULTI_STT_API_KEY,
    MULTI_TTS_API_KEY,
    MULTI_TTS_SPEAKER,
    MULTI_TTS_PACE,
    SARVAM_API_KEY,
    TRANSLATOR_API_KEY,
    TRANSLATOR_MODEL,
    TRANSLATION_MODE,
    TRANSLATION_NUMERALS_FORMAT,
    TRANSLATION_ENABLED,
    PRIMARY_LANGUAGE,
    OLLAMA_MODEL,
    OLLAMA_BASE_URL,
    LLM_PROVIDER,
    GROQ_MODEL,
    OPENROUTER_MODEL,
)
from controllers.agentVoiceController import prewarm_worker_resources
from asterisk.hf_engines import is_hf_provider
from controllers.global_monitor_fsm import start_global_monitor, global_monitor_running
from database.db import run_startup_check
from goals.email_approval import start_email_approval_daemon
from services.monitoring_handler import install_monitoring_handler
from asterisk.server import AsteriskServer

logger = logging.getLogger("agent")


def validate_config() -> bool:
    """Validates required telephony and model settings before starting."""
    missing = []
    if not ARI_URL:
        missing.append("ARI_URL")
    if not ARI_USER:
        missing.append("ARI_USER")
    if not ARI_PASSWORD:
        missing.append("ARI_PASSWORD")
    if not is_hf_provider(STT_PROVIDER) and not (MULTI_STT_API_KEY or STT_API_KEY or DEEPGRAM_API_KEY):
        missing.append("MULTI_STT_API_KEY (or STT_API_KEY / DEEPGRAM_API_KEY)")

    if is_hf_provider(TTS_PROVIDER):
        pass  # local Hugging Face bodhan-ai/indic-speak: no Sarvam/Deepgram API key required
    elif TTS_PROVIDER in ("sarvam", "multi", "multilingual"):
        if not (MULTI_TTS_API_KEY or SARVAM_API_KEY):
            missing.append("MULTI_TTS_API_KEY (or SARVAM_API_KEY)")
    else:
        if not (TTS_API_KEY or DEEPGRAM_API_KEY):
            missing.append("TTS_API_KEY (or DEEPGRAM_API_KEY)")

    if missing:
        logger.error(f"❌ Missing required environment configuration: {', '.join(missing)}")
        return False

    llm_info = LLM_PROVIDER
    if LLM_PROVIDER in ("gemini", "google"):
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
        llm_info = f"gemini ({gemini_model})"
    elif LLM_PROVIDER == "groq":
        llm_info = f"groq ({GROQ_MODEL})"
    elif LLM_PROVIDER == "openrouter":
        llm_info = f"openrouter ({OPENROUTER_MODEL})"
    elif LLM_PROVIDER == "local":
        llm_info = f"local ollama ({OLLAMA_MODEL})"

    stt_model_info = (
        os.getenv("HF_STT_MODEL") or "ai4bharat/indic-conformer-600m-multilingual"
        if is_hf_provider(STT_PROVIDER)
        else STT_MODEL
    )
    tts_model_info = (
        os.getenv("HF_TTS_MODEL") or "bodhan-ai/indic-speak"
        if is_hf_provider(TTS_PROVIDER)
        else TTS_MODEL
    )
    if is_hf_provider(TTS_PROVIDER):
        speaker_info = f" | Speaker={os.getenv('HF_TTS_SPEAKER', 'Anitha')}"
    elif TTS_PROVIDER in ("sarvam", "multi", "multilingual"):
        speaker_info = f" | Speaker={MULTI_TTS_SPEAKER} | Pace={MULTI_TTS_PACE}"
    else:
        speaker_info = ""
    logger.info("⚙️ Telephony Configuration Validated:")
    logger.info(f"   • ARI URL:        {ARI_URL} (App: {ARI_APP_NAME})")
    logger.info(f"   • AudioSocket:    {AST_BRIDGE_HOST}:{AST_BRIDGE_PORT} (Advertised: {AST_BRIDGE_ADVERTISE_HOST})")
    logger.info(f"   • Audio Format:   8000 Hz Linear 16-bit PCM (slin)")
    logger.info(f"   • STT Engine:     Provider={STT_PROVIDER} | Model={stt_model_info} ({STT_LANGUAGE})")
    logger.info(f"   • TTS Engine:     Provider={TTS_PROVIDER} | Model={tts_model_info}{speaker_info}")
    if TRANSLATION_ENABLED:
        logger.info(f"   • Translation:    Sarvam {TRANSLATOR_MODEL} ({PRIMARY_LANGUAGE} <-> en-IN | Mode={TRANSLATION_MODE} | Numerals={TRANSLATION_NUMERALS_FORMAT})")
    logger.info(f"   • LLM:            {llm_info} with local Ollama ({OLLAMA_MODEL}) as outage fallback - LLM_PROVIDER={LLM_PROVIDER}")
    return True


async def main() -> None:
    # 1. Logging and Monitoring
    try:
        install_monitoring_handler()
    except Exception:
        pass

    logger.info("=" * 70)
    logger.info("🤖 Starting Agentic HR VoiceBot (Asterisk ARI + AudioSocket Telephony)")
    logger.info("=" * 70)

    # 2. Validate configuration
    if not validate_config():
        logger.warning("Continuing with default configuration values.")

    # 3. Start Global Monitor FSM once (shared across all concurrent calls)
    if not global_monitor_running():
        start_global_monitor()
        logger.info("📊 GlobalMonitorFSM started in background thread.")

    # 4. Prewarm shared worker resources (DB and local LLM)
    try:
        prewarm_worker_resources(run_startup_check)
    except Exception as e:
        logger.warning(f"Startup prewarm notice: {e}")

    # 5. Start email approval polling daemon
    try:
        start_email_approval_daemon(poll_interval=15)
        logger.info("📧 Email approval daemon running (interval=15s).")
    except Exception as e:
        logger.warning(f"Email approval daemon notice: {e}")

    # 6. Initialize and run Asterisk Telephony Server
    server = AsteriskServer()

    # 7. Setup signal handling for graceful shutdown
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _sig_handler():
        logger.info("🛑 Received termination signal (SIGINT/SIGTERM). Initiating shutdown...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _sig_handler)
        except NotImplementedError:
            pass

    server_task = asyncio.create_task(server.start(), name="AsteriskTelephonyServer")

    # Wait until shutdown signal or server error
    try:
        done, pending = await asyncio.wait(
            [server_task, asyncio.create_task(stop_event.wait())],
            return_when=asyncio.FIRST_COMPLETED,
        )

        if stop_event.is_set():
            logger.info("🛑 Gracefully shutting down active telephony sessions...")
            server._running = False

            # Hangup all active sessions
            for chan_id, session in list(server.active_sessions.items()):
                try:
                    await session.hangup()
                except Exception as he:
                    logger.debug(f"Hangup notice for {chan_id}: {he}")

            # Cancel main server task
            server_task.cancel()
            try:
                await server_task
            except asyncio.CancelledError:
                pass

    except Exception as e:
        logger.error(f"❌ Server error: {e}", exc_info=True)
    finally:
        if server.http_session and not server.http_session.closed:
            await server.http_session.close()
        logger.info("✅ Asterisk Telephony Daemon stopped cleanly.")


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        force=True,
    )
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Server exiting.")


if __name__ == "__main__":
    run()
