"""
config.py
 
Loads all application configuration from the .env file.
All integration keys (IFS Cloud, SQL Server, SMTP, Teams) are defined here
so getattr() calls in service layers resolve correctly.
"""
 
import os
from pathlib import Path
from dotenv import load_dotenv
 
BASE_DIR = Path(__file__).resolve().parent.parent
_env_path = BASE_DIR / ".env"
if _env_path.exists():
    load_dotenv(_env_path, override=True)
else:
    load_dotenv(override=True)
 
 
class Config:
 
    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------
    MYSQL_HOST     = os.getenv("MYSQL_HOST", "localhost")
    MYSQL_USER     = os.getenv("MYSQL_USER", "hrbot")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "Eoxys@110")
    MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "hr_voicebot")
    DATABASE_PATH  = os.getenv("DATABASE_PATH", "database/hr.db")
 
    # ------------------------------------------------------------------
    # LLM / Voice
    # ------------------------------------------------------------------
    OLLAMA_BASE_URL = os.getenv(
        "OLLAMA_BASE_URL",
        "http://localhost:11434/v1"
    )
 
    OLLAMA_MODEL = os.getenv(
        "OLLAMA_MODEL",
        "qwen3:8b"
    ).strip()
 
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", None)
    OPENAI_MODEL   = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
 
    OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", None)
    OPENROUTER_MODEL   = os.getenv("OPENROUTER_MODEL", "qwen/qwen-2.5-72b-instruct")

    GROQ_API_KEY   = os.getenv("GROQ_API_KEY", None)
    GROQ_MODEL     = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
 
    # Speech services (provider-neutral names)
    STT_API_KEY  = os.getenv("STT_API_KEY") or os.getenv("DEEPGRAM_API_KEY")
    STT_MODEL    = os.getenv("STT_MODEL", "nova-3")
    STT_LANGUAGE = os.getenv("STT_LANGUAGE", "en")
    TTS_API_KEY  = os.getenv("TTS_API_KEY") or os.getenv("DEEPGRAM_API_KEY")
    TTS_PROVIDER = os.getenv("TTS_PROVIDER", "deepgram").strip().lower()
    TTS_MODEL    = os.getenv("TTS_MODEL", "aura-2-thalia-en")
    TTS_VOICE    = os.getenv("TTS_VOICE", "")

    # Multi-language (Sarvam STT / Translator / TTS)
    MULTI_STT_API_KEY       = os.getenv("MULTI_STT_API_KEY") or STT_API_KEY
    MULTI_STT_MODEL         = os.getenv("MULTI_STT_MODEL") or STT_MODEL or ("saaras:v3" if (os.getenv("MULTI_STT_API_KEY") or "").startswith("sk_") else "nova-3")
    MULTI_STT_LANGUAGE      = os.getenv("MULTI_STT_LANGUAGE") or os.getenv("DEEPGRAM_LANGUAGE") or STT_LANGUAGE
    STT_PROVIDER            = os.getenv("STT_PROVIDER", "sarvam" if (MULTI_STT_API_KEY or "").startswith("sk_") else "deepgram").strip().lower()

    MULTI_TTS_API_KEY       = os.getenv("MULTI_TTS_API_KEY") or os.getenv("SARVAM_API_KEY") or TTS_API_KEY
    MULTI_TTS_MODEL         = os.getenv("MULTI_TTS_MODEL") or os.getenv("SARVAM_MODEL", "bulbul:v4-flash")
    MULTI_TTS_SPEAKER       = os.getenv("MULTI_TTS_SPEAKER") or os.getenv("SARVAM_SPEAKER") or TTS_VOICE or "ritu_hi_customer"
    MULTI_TTS_LANGUAGE_CODE = os.getenv("MULTI_TTS_LANGUAGE_CODE") or os.getenv("SARVAM_LANGUAGE_CODE", "hi-IN")
    MULTI_TTS_PACE          = float(os.getenv("MULTI_TTS_PACE", "1.0"))

    TRANSLATOR_API_KEY          = os.getenv("TRANSLATOR_API_KEY") or os.getenv("SARVAM_TRANSLATOR_API_KEY") or MULTI_TTS_API_KEY
    TRANSLATOR_MODEL            = os.getenv("TRANSLATOR_MODEL", "mayura:v1")
    TRANSLATION_MODE            = os.getenv("TRANSLATION_MODE", "modern-colloquial")
    TRANSLATION_NUMERALS_FORMAT = os.getenv("TRANSLATION_NUMERALS_FORMAT", "international")
    TRANSLATION_ENABLED         = os.getenv("TRANSLATION_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    PRIMARY_LANGUAGE            = (os.getenv("PRIMARY_LANGUAGE") or (MULTI_STT_LANGUAGE[:2] if MULTI_STT_LANGUAGE else "en")).strip().lower()

    DEEPGRAM_API_KEY     = STT_API_KEY
    DEEPGRAM_MODEL       = STT_MODEL
    DEEPGRAM_LANGUAGE    = STT_LANGUAGE
    SARVAM_API_KEY       = MULTI_TTS_API_KEY
    SARVAM_SPEAKER       = MULTI_TTS_SPEAKER
    SARVAM_MODEL         = MULTI_TTS_MODEL
    SARVAM_LANGUAGE_CODE = MULTI_TTS_LANGUAGE_CODE

    # LLM selection: auto | local | openrouter | groq  (see llm_selector.py)
    LLM_PROVIDER = os.getenv("LLM_PROVIDER", "auto").strip().lower()
 

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
 
    # ------------------------------------------------------------------
    # Attendance / Coverage Threshold
    # Business requirement: minimum operational coverage = 8%
    # Override via .env:  COVERAGE_THRESHOLD=0.08
    # ------------------------------------------------------------------
    COVERAGE_THRESHOLD = float(os.getenv("COVERAGE_THRESHOLD", "0.08"))
 
    # ------------------------------------------------------------------
    # IFS Cloud Integration
    # Set these in .env when real credentials are available.
    # Without them the client operates in STUB MODE (safe for dev/test).
    # ------------------------------------------------------------------
    IFS_CLOUD_BASE_URL     = os.getenv("IFS_CLOUD_BASE_URL",     None)
    IFS_CLOUD_CLIENT_ID    = os.getenv("IFS_CLOUD_CLIENT_ID",    None)
    IFS_CLOUD_CLIENT_SECRET = os.getenv("IFS_CLOUD_CLIENT_SECRET", None)
    IFS_CLOUD_TENANT       = os.getenv("IFS_CLOUD_TENANT",       None)
 
    # ------------------------------------------------------------------
    # Microsoft SQL Server Integration
    # Example conn strings documented in integrations/sql_server_client.py
    # Without this, the client operates in STUB MODE.
    # ------------------------------------------------------------------
    SQL_SERVER_CONN_STR = os.getenv("SQL_SERVER_CONN_STR", None)
 
    # ------------------------------------------------------------------
    # Sync Scheduler
    # How often (minutes) the background job syncs pending records
    # to IFS Cloud and SQL Server.
    # ------------------------------------------------------------------
    SYNC_INTERVAL_MINUTES = int(os.getenv("SYNC_INTERVAL_MINUTES", "15"))
 
    # ------------------------------------------------------------------
    # Notification Channels
    # Leave blank to run in demo/log-only mode.
    # SMTP: set SMTP_HOST + SMTP_USER + SMTP_PASS to send real emails.
    # Teams: set TEAMS_WEBHOOK_URL to post to a Teams channel.
    # ------------------------------------------------------------------
    SMTP_HOST = os.getenv("SMTP_HOST", None)
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER = os.getenv("SMTP_USER", None)
    SMTP_PASS = os.getenv("SMTP_PASS", None)
 
    # HR inbox — receives every leave request submitted via the voice bot
    HR_EMAIL  = os.getenv("HR_EMAIL", None)
 
    TEAMS_WEBHOOK_URL = os.getenv("TEAMS_WEBHOOK_URL", None)
 
    # ------------------------------------------------------------------
    # Plivo / SIP Trunk
    # Must match the credentials you entered when creating the
    # LiveKit Cloud SIP URI (Authentication needed toggle).
    # ------------------------------------------------------------------
    SIP_TRUNK_USERNAME = os.getenv("SIP_TRUNK_USERNAME", "AgenticHRVoicebot")
    SIP_TRUNK_PASSWORD = os.getenv("SIP_TRUNK_PASSWORD", "Agent@110")
    SIP_ROOM_PREFIX    = os.getenv("SIP_ROOM_PREFIX",    "plivo-hr-call")
 
    # ------------------------------------------------------------------
    # Worker / Agent dispatch identity
    # Each machine running this worker should set its own unique value
    # in .env so LiveKit Cloud can route jobs to a specific machine
    # instead of load-balancing across every running worker.
    # ------------------------------------------------------------------
    WORKER_AGENT_NAME = os.getenv("WORKER_AGENT_NAME", "hr-voice-agent")

    # ------------------------------------------------------------------
    # Call recording behavior during coordinator transfer
    # Options: "record_all" (default, Approach 2) or "cutoff" (Approach 1)
    # ------------------------------------------------------------------
    RECORDING_COORDINATOR_MODE = os.getenv("RECORDING_COORDINATOR_MODE", "record_all")
 
    # ------------------------------------------------------------------
    # Asterisk AudioBridge & ARI Settings
    # ------------------------------------------------------------------
    AST_BRIDGE_HOST           = os.getenv("AST_BRIDGE_HOST", "0.0.0.0")           # bind address
    AST_BRIDGE_ADVERTISE_HOST = os.getenv("AST_BRIDGE_ADVERTISE_HOST", "127.0.0.1") # advertised address for Asterisk
    AST_BRIDGE_PORT           = int(os.getenv("AST_BRIDGE_PORT", "9090"))
    AST_SAMPLE_RATE           = int(os.getenv("AST_SAMPLE_RATE", "8000"))
    AST_ROOM_PREFIX           = os.getenv("AST_ROOM_PREFIX", "asterisk-hr")
 
    # ARI (Asterisk REST Interface) Configuration
    ARI_URL      = os.getenv("ARI_URL", "http://127.0.0.1:8088/ari")
    ARI_WS_URL   = os.getenv("ARI_WS_URL", "ws://127.0.0.1:8088/ari/events")
    ARI_USER     = os.getenv("ARI_USER", "asterisk")
    ARI_PASSWORD = os.getenv("ARI_PASSWORD", "asterisk")
    ARI_APP_NAME = os.getenv("ARI_APP_NAME", "hr_voicebot")

    # ------------------------------------------------------------------
    # Outbound Calling
    # ------------------------------------------------------------------
    OUTBOUND_ENABLED              = os.getenv("OUTBOUND_ENABLED", "0")
    OUTBOUND_CALLER_ID            = os.getenv("OUTBOUND_CALLER_ID", "")
    OUTBOUND_TRUNK_ENDPOINT       = os.getenv("OUTBOUND_TRUNK_ENDPOINT", "plivo-outbound")
    OUTBOUND_DEFAULT_COUNTRY_CODE = os.getenv("OUTBOUND_DEFAULT_COUNTRY_CODE", "91")
    OUTBOUND_ALLOWED_PREFIXES     = os.getenv("OUTBOUND_ALLOWED_PREFIXES", "91")
    OUTBOUND_MAX_CALLS            = int(os.getenv("OUTBOUND_MAX_CALLS", "10"))
    OUTBOUND_RING_TIMEOUT         = int(os.getenv("OUTBOUND_RING_TIMEOUT", "30"))
    OUTBOUND_DIAL_PLUS            = os.getenv("OUTBOUND_DIAL_PLUS", "true").lower() in ("1", "true", "yes")
    OUTBOUND_API_HOST             = os.getenv("OUTBOUND_API_HOST", "127.0.0.1")
    OUTBOUND_API_PORT             = int(os.getenv("OUTBOUND_API_PORT", "8090"))
    OUTBOUND_API_KEY              = os.getenv("OUTBOUND_API_KEY", "")
    COORDINATOR_PHONE_NUMBER      = os.getenv("COORDINATOR_PHONE_NUMBER", "+918861760716")
    COORDINATOR_DIAL_TIMEOUT_SECONDS = int(os.getenv("COORDINATOR_DIAL_TIMEOUT_SECONDS", "30"))

    # ------------------------------------------------------------------
    # RAG Retrieval Pipeline
    # ------------------------------------------------------------------
    RAG_TIMEOUT            = float(os.getenv("RAG_TIMEOUT", "2.0"))
    RAG_FILLER_DELAY       = float(os.getenv("RAG_FILLER_DELAY", "0.45"))
    RAG_FILLER_MODE        = os.getenv("RAG_FILLER_MODE", "text")
    RAG_MAX_CONTEXT_CHARS  = int(os.getenv("RAG_MAX_CONTEXT_CHARS", "1500"))
    RAG_ALLOWED_HOSTS      = os.getenv("RAG_ALLOWED_HOSTS", "")
    RAG_ALLOW_INSECURE_DEV = os.getenv("RAG_ALLOW_INSECURE_DEV", "false")
    RAG_ALLOW_METADATA_CONFIG = os.getenv("RAG_ALLOW_METADATA_CONFIG", "false")
    RAG_SECRET_KEY         = os.getenv("RAG_SECRET_KEY", None)

 
 
# ---------------------------------------------------------
# Module-level aliases (imported directly by main.py etc.)
# ---------------------------------------------------------
PROMPT_FILE = BASE_DIR / "config" / "system_prompt.txt"
if not PROMPT_FILE.exists():
    PROMPT_FILE = BASE_DIR / "prompts" / "system_prompt.txt"
 
with open(PROMPT_FILE, "r", encoding="utf-8") as f:
    SYSTEM_PROMPT = f.read()
 
 
OLLAMA_BASE_URL = Config.OLLAMA_BASE_URL
OLLAMA_MODEL    = Config.OLLAMA_MODEL
 
OPENAI_API_KEY = Config.OPENAI_API_KEY
OPENAI_MODEL   = Config.OPENAI_MODEL
 
OPENROUTER_API_KEY = Config.OPENROUTER_API_KEY
OPENROUTER_MODEL   = Config.OPENROUTER_MODEL

GROQ_API_KEY = Config.GROQ_API_KEY
GROQ_MODEL   = Config.GROQ_MODEL
 
STT_API_KEY  = Config.STT_API_KEY
STT_MODEL    = Config.STT_MODEL
STT_LANGUAGE = Config.STT_LANGUAGE
TTS_API_KEY  = Config.TTS_API_KEY
TTS_PROVIDER = Config.TTS_PROVIDER
TTS_MODEL    = Config.TTS_MODEL
TTS_VOICE    = Config.TTS_VOICE
DEEPGRAM_API_KEY = Config.STT_API_KEY
LLM_PROVIDER = Config.LLM_PROVIDER
 
MYSQL_HOST     = Config.MYSQL_HOST
MYSQL_USER     = Config.MYSQL_USER
MYSQL_PASSWORD = Config.MYSQL_PASSWORD
MYSQL_DATABASE = Config.MYSQL_DATABASE
DATABASE_PATH  = Config.DATABASE_PATH
LOG_LEVEL      = Config.LOG_LEVEL
 
# SIP / Plivo
SIP_TRUNK_USERNAME = Config.SIP_TRUNK_USERNAME
SIP_TRUNK_PASSWORD = Config.SIP_TRUNK_PASSWORD
SIP_ROOM_PREFIX    = Config.SIP_ROOM_PREFIX
 
# Worker dispatch identity
WORKER_AGENT_NAME = Config.WORKER_AGENT_NAME
 
# Recording coordinator mode
RECORDING_COORDINATOR_MODE = Config.RECORDING_COORDINATOR_MODE
 
# Asterisk AudioBridge
AST_BRIDGE_HOST           = Config.AST_BRIDGE_HOST
AST_BRIDGE_ADVERTISE_HOST = Config.AST_BRIDGE_ADVERTISE_HOST
AST_BRIDGE_PORT           = Config.AST_BRIDGE_PORT
AST_SAMPLE_RATE           = Config.AST_SAMPLE_RATE
AST_ROOM_PREFIX           = Config.AST_ROOM_PREFIX
 
# Asterisk ARI Settings
ARI_URL      = Config.ARI_URL
ARI_WS_URL   = Config.ARI_WS_URL
ARI_USER     = Config.ARI_USER
ARI_PASSWORD = Config.ARI_PASSWORD
ARI_APP_NAME = Config.ARI_APP_NAME

# RAG Retrieval Pipeline
RAG_TIMEOUT            = Config.RAG_TIMEOUT
RAG_FILLER_DELAY       = Config.RAG_FILLER_DELAY
RAG_FILLER_MODE        = Config.RAG_FILLER_MODE
RAG_MAX_CONTEXT_CHARS  = Config.RAG_MAX_CONTEXT_CHARS
RAG_ALLOWED_HOSTS      = Config.RAG_ALLOWED_HOSTS
RAG_ALLOW_INSECURE_DEV = Config.RAG_ALLOW_INSECURE_DEV
RAG_ALLOW_METADATA_CONFIG = Config.RAG_ALLOW_METADATA_CONFIG
RAG_SECRET_KEY         = Config.RAG_SECRET_KEY

# Outbound Calling
OUTBOUND_ENABLED              = Config.OUTBOUND_ENABLED
OUTBOUND_CALLER_ID            = Config.OUTBOUND_CALLER_ID
OUTBOUND_TRUNK_ENDPOINT       = Config.OUTBOUND_TRUNK_ENDPOINT
OUTBOUND_DEFAULT_COUNTRY_CODE = Config.OUTBOUND_DEFAULT_COUNTRY_CODE
OUTBOUND_ALLOWED_PREFIXES     = Config.OUTBOUND_ALLOWED_PREFIXES
OUTBOUND_MAX_CALLS            = Config.OUTBOUND_MAX_CALLS
OUTBOUND_RING_TIMEOUT         = Config.OUTBOUND_RING_TIMEOUT
OUTBOUND_DIAL_PLUS            = Config.OUTBOUND_DIAL_PLUS
OUTBOUND_API_HOST             = Config.OUTBOUND_API_HOST
OUTBOUND_API_PORT             = Config.OUTBOUND_API_PORT
OUTBOUND_API_KEY              = Config.OUTBOUND_API_KEY
COORDINATOR_PHONE_NUMBER      = Config.COORDINATOR_PHONE_NUMBER
COORDINATOR_DIAL_TIMEOUT_SECONDS = Config.COORDINATOR_DIAL_TIMEOUT_SECONDS

# Multi-language & Translation
STT_PROVIDER                = Config.STT_PROVIDER
MULTI_STT_API_KEY           = Config.MULTI_STT_API_KEY
MULTI_STT_MODEL             = Config.MULTI_STT_MODEL
MULTI_STT_LANGUAGE          = Config.MULTI_STT_LANGUAGE
MULTI_TTS_API_KEY           = Config.MULTI_TTS_API_KEY
MULTI_TTS_MODEL             = Config.MULTI_TTS_MODEL
MULTI_TTS_SPEAKER           = Config.MULTI_TTS_SPEAKER
MULTI_TTS_LANGUAGE_CODE     = Config.MULTI_TTS_LANGUAGE_CODE
MULTI_TTS_PACE              = Config.MULTI_TTS_PACE
TRANSLATOR_API_KEY          = Config.TRANSLATOR_API_KEY
TRANSLATOR_MODEL            = Config.TRANSLATOR_MODEL
TRANSLATION_MODE            = Config.TRANSLATION_MODE
TRANSLATION_NUMERALS_FORMAT = Config.TRANSLATION_NUMERALS_FORMAT
TRANSLATION_ENABLED         = Config.TRANSLATION_ENABLED
PRIMARY_LANGUAGE            = Config.PRIMARY_LANGUAGE
DEEPGRAM_API_KEY            = Config.DEEPGRAM_API_KEY
DEEPGRAM_MODEL              = Config.DEEPGRAM_MODEL
DEEPGRAM_LANGUAGE           = Config.DEEPGRAM_LANGUAGE
SARVAM_API_KEY              = Config.SARVAM_API_KEY
SARVAM_SPEAKER              = Config.SARVAM_SPEAKER
SARVAM_MODEL                = Config.SARVAM_MODEL
SARVAM_LANGUAGE_CODE        = Config.SARVAM_LANGUAGE_CODE