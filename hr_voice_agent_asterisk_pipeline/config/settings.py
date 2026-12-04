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
 
    LLM_MODEL          = os.getenv("LLM_MODEL", "").strip()
    LLM_API_KEY        = os.getenv("LLM_API_KEY", None)
    OPENROUTER_API_KEY = LLM_API_KEY or os.getenv("OPENROUTER_API_KEY", None)
    OPENROUTER_MODEL   = LLM_MODEL or os.getenv("OPENROUTER_MODEL", "qwen/qwen-2.5-72b-instruct")

    GROQ_API_KEY   = LLM_API_KEY or os.getenv("GROQ_API_KEY", None)
    GROQ_MODEL     = LLM_MODEL or os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
 
    # Speech services (provider-neutral names)
    STT_API_KEY  = os.getenv("STT_API_KEY") or os.getenv("DEEPGRAM_API_KEY")
    STT_PROVIDER = os.getenv("STT_PROVIDER", "deepgram").strip().lower()
    STT_MODEL    = os.getenv("STT_MODEL", "nova-3")
    STT_LANGUAGE = os.getenv("STT_LANGUAGE", "en")
    TTS_API_KEY  = os.getenv("TTS_API_KEY") or os.getenv("DEEPGRAM_API_KEY")
    TTS_PROVIDER = os.getenv("TTS_PROVIDER", "deepgram").strip().lower()
    TTS_MODEL    = os.getenv("TTS_MODEL", "aura-2-thalia-en")
    TTS_VOICE    = os.getenv("TTS_VOICE", "")

    DEEPGRAM_API_KEY     = STT_API_KEY
    DEEPGRAM_MODEL       = STT_MODEL
    DEEPGRAM_LANGUAGE    = STT_LANGUAGE

    # Local Indic STT / Edge TTS
    INDIC_CONFORMER_DIR   = os.getenv("INDIC_CONFORMER_DIR", "/home/eoxys/Downloads/indic-conformer-600m-multilingual").strip()
    LOCAL_STT_URL         = os.getenv("LOCAL_STT_URL", "http://127.0.0.1:8005/stt/transcribe").strip()
    LOCAL_STT_LANGUAGE    = os.getenv("LOCAL_STT_LANGUAGE", "hi").strip()
    LOCAL_STT_DECODER     = os.getenv("LOCAL_STT_DECODER", "ctc").strip().lower()
    LOCAL_TTS_URL         = os.getenv("LOCAL_TTS_URL", "http://127.0.0.1:8005/tts/synthesize").strip()
    LOCAL_TTS_SPEAKER     = os.getenv("LOCAL_TTS_SPEAKER", "female").strip()
    EDGE_TTS_VOICE        = os.getenv("EDGE_TTS_VOICE", "kn-IN-SapnaNeural").strip()
    EDGE_TTS_RATE         = os.getenv("EDGE_TTS_RATE", "+0%").strip()
    INDIC_TRANS_ENABLED      = os.getenv("INDIC_TRANS_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    INDIC_TRANS_EN_INDIC_DIR = os.getenv("INDIC_TRANS_EN_INDIC_DIR", "/home/eoxys/Downloads/indictrans2-en-indic-dist-200M").strip()
    INDIC_TRANS_INDIC_EN_DIR = os.getenv("INDIC_TRANS_INDIC_EN_DIR", "/home/eoxys/Downloads/indictrans2-indic-en-dist-200M").strip()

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
LLM_MODEL      = Config.LLM_MODEL
 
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

# Speech provider settings
STT_PROVIDER                = Config.STT_PROVIDER
DEEPGRAM_API_KEY            = Config.DEEPGRAM_API_KEY
DEEPGRAM_MODEL              = Config.DEEPGRAM_MODEL
DEEPGRAM_LANGUAGE           = Config.DEEPGRAM_LANGUAGE
INDIC_CONFORMER_DIR         = Config.INDIC_CONFORMER_DIR
LOCAL_STT_URL               = Config.LOCAL_STT_URL
LOCAL_STT_LANGUAGE          = Config.LOCAL_STT_LANGUAGE
LOCAL_STT_DECODER           = Config.LOCAL_STT_DECODER
LOCAL_TTS_URL               = Config.LOCAL_TTS_URL
LOCAL_TTS_SPEAKER           = Config.LOCAL_TTS_SPEAKER
EDGE_TTS_VOICE              = Config.EDGE_TTS_VOICE
EDGE_TTS_RATE               = Config.EDGE_TTS_RATE
INDIC_TRANS_ENABLED         = Config.INDIC_TRANS_ENABLED
INDIC_TRANS_EN_INDIC_DIR    = Config.INDIC_TRANS_EN_INDIC_DIR
INDIC_TRANS_INDIC_EN_DIR    = Config.INDIC_TRANS_INDIC_EN_DIR