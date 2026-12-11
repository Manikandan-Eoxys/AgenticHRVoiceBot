"""llm_selector.py - dynamic per-call and fallback LLM builder (no process-wide singleton lock-in).

Supports: GEMINI, OPENAI, GROK, OPENROUTER, GROQ, and OLLAMA.
When a cloud LLM is chosen and local Ollama is available, wraps in FallbackLLM.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Optional

logger = logging.getLogger("llm_selector")

OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROK_BASE_URL = "https://api.x.ai/v1"
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

PROVIDER_BASE_URLS: Dict[str, str] = {
    "openai": OPENAI_BASE_URL,
    "openrouter": OPENROUTER_BASE_URL,
    "groq": GROQ_BASE_URL,
    "grok": GROK_BASE_URL,
    "gemini": GEMINI_OPENAI_BASE_URL,
}

PROVIDER_DEFAULT_MODELS: Dict[str, str] = {
    "openai": "gpt-4o-mini",
    "openrouter": "qwen/qwen-2.5-72b-instruct",
    "groq": "openai/gpt-oss-120b",
    "grok": "grok-3-mini",
    "gemini": "gemini-3.5-flash-lite",
    "ollama": "qwen3:8b",
}

_DEPRECATED_MODEL_ALIASES: Dict[str, str] = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "models/gemini-2.5-flash": "gemini-3.5-flash-lite",
}


@dataclass(frozen=True)
class LLMChoice:
    provider: str          # "ollama" | "openrouter" | "groq" | "openai" | "gemini" | "grok"
    model: str
    base_url: str
    api_key: str           # "" for local Ollama
    reason: str
    ollama_model: str
    ollama_base_url: str
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None

    @property
    def is_cloud(self) -> bool:
        return self.provider != "ollama"

    def describe(self) -> str:
        if self.is_cloud:
            return f"{self.provider} ({self.model}) with local Ollama ({self.ollama_model}) as outage fallback - {self.reason}"
        return f"local Ollama ({self.ollama_model}) - {self.reason}"


def _setting(name: str, default: str = "") -> str:
    try:
        import config
        return str(getattr(config, name, None) or os.getenv(name, default) or default).strip()
    except Exception:
        return str(os.getenv(name, default) or default).strip()


def _valid_key(key: Optional[str]) -> bool:
    if not key:
        return False
    low = key.strip().lower()
    return bool(low) and not low.startswith("your-") and "placeholder" not in low and len(low) >= 8


def _resolve_env_choice(providers_auto: tuple[str, ...] = ("openrouter", "groq")) -> LLMChoice:
    """Resolve default LLM from environment/config (uncached for dynamic per-call use)."""
    ollama_model = _setting("OLLAMA_MODEL", "qwen3:8b")
    ollama_url = _setting("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    requested = (_setting("LLM_PROVIDER", "auto") or "auto").lower()

    use_cloud_env = _setting("USE_CLOUD_LLM", "").lower()
    if use_cloud_env in ("false", "0", "no", "off"):
        requested = "local"

    def local(reason: str) -> LLMChoice:
        return LLMChoice("ollama", ollama_model, ollama_url, "", reason, ollama_model, ollama_url)

    def cloud(provider: str, reason: str) -> Optional[LLMChoice]:
        key = _setting(f"{provider.upper()}_API_KEY")
        if not _valid_key(key):
            return None
        model = _setting(f"{provider.upper()}_MODEL", PROVIDER_DEFAULT_MODELS.get(provider, ""))
        base_url = _setting(f"{provider.upper()}_BASE_URL", PROVIDER_BASE_URLS.get(provider, OPENAI_BASE_URL))
        return LLMChoice(provider, model, base_url, key, reason, ollama_model, ollama_url)

    if requested == "local":
        return local("LLM_PROVIDER=local")
    if requested in PROVIDER_BASE_URLS:
        choice = cloud(requested, f"LLM_PROVIDER={requested}")
        return choice or local(f"LLM_PROVIDER={requested} but {requested.upper()}_API_KEY is not set")
    if requested != "auto":
        logger.warning("Unknown LLM_PROVIDER=%r - treating as 'auto'", requested)
    for provider in providers_auto:
        choice = cloud(provider, f"auto: {provider.upper()}_API_KEY is set")
        if choice:
            return choice
    return local("auto: no cloud LLM key set")


@lru_cache(maxsize=1)
def get_llm_choice() -> LLMChoice:
    """Process-cached env fallback for legacy callers and tests."""
    return _resolve_env_choice(("openrouter", "groq"))


def build_llm(choice: Optional[LLMChoice] = None):
    """Create the LLM object for one call from an LLMChoice."""
    from models.ollama_llm import FallbackLLM, OllamaLLM

    choice = choice or get_llm_choice()
    local = OllamaLLM(model=choice.ollama_model, base_url=choice.ollama_base_url, think=False)
    if not choice.is_cloud:
        return local
    from models.llm_types import OpenAICompatibleLLM

    cloud_llm = OpenAICompatibleLLM(
        model=choice.model,
        api_key=choice.api_key,
        base_url=choice.base_url,
        temperature=choice.temperature,
        max_tokens=choice.max_tokens,
    )
    return FallbackLLM(primary_llm=cloud_llm, fallback_llm=local)


def _build_single_llm_from_cfg(
    cfg: Dict[str, Any],
    configured_llm_providers: Optional[list[Dict[str, Any]]] = None,
    allow_env_fallback: Optional[bool] = None,
) -> tuple[Optional[Any], Optional[LLMChoice]]:
    """Build one LLM instance + LLMChoice from a single config dict without fallback wrapping."""
    from models.llm_types import OpenAICompatibleLLM
    from models.ollama_llm import OllamaLLM

    ollama_model = _setting("OLLAMA_MODEL", "qwen3:8b")
    ollama_url = _setting("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    use_env = bool(allow_env_fallback)
    work = dict(cfg or {})
    provider = str(work.get("provider") or "").strip().lower()
    if not provider:
        return None, None

    if provider != "ollama" and not _valid_key(work.get("api_key")):
        for item in (configured_llm_providers or []):
            if str(item.get("provider") or "").strip().lower() == provider and _valid_key(item.get("api_key")):
                work["api_key"] = item.get("api_key")
                if not work.get("base_url") and item.get("base_url"):
                    work["base_url"] = item.get("base_url")
                if not work.get("model") and item.get("model"):
                    work["model"] = item.get("model")
                break
        if use_env and not _valid_key(work.get("api_key")):
            env_key = _setting(f"{provider.upper()}_API_KEY")
            if _valid_key(env_key):
                work["api_key"] = env_key

    temp = float(work["temperature"]) if work.get("temperature") is not None else None
    max_tok = int(work["max_tokens"]) if work.get("max_tokens") is not None else None

    if provider == "ollama":
        model = str(work.get("model") or ollama_model).strip()
        base_url = str(work.get("base_url") or ollama_url).strip()
        choice = LLMChoice("ollama", model, base_url, "", "synced_config", model, base_url, temp, max_tok)
        return OllamaLLM(model=model, base_url=base_url, think=False), choice

    api_key = str(work.get("api_key") or "").strip()
    if provider in PROVIDER_BASE_URLS and _valid_key(api_key):
        raw_model = str(work.get("model") or PROVIDER_DEFAULT_MODELS.get(provider, "gpt-4o-mini")).strip()
        model = _DEPRECATED_MODEL_ALIASES.get(raw_model, raw_model)
        if model != raw_model:
            logger.info("Upgraded deprecated model '%s' -> '%s'.", raw_model, model)
        base_url = str(work.get("base_url") or PROVIDER_BASE_URLS[provider]).strip()
        choice = LLMChoice(provider, model, base_url, api_key, "synced_config", ollama_model, ollama_url, temp, max_tok)
        llm_obj = OpenAICompatibleLLM(
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=temp,
            max_tokens=max_tok,
        )
        return llm_obj, choice

    return None, None


def build_llm_from_config(
    llm_cfg: Optional[Dict[str, Any]],
    configured_llm_providers: Optional[list[Dict[str, Any]]] = None,
    allow_env_fallback: Optional[bool] = None,
) -> tuple[Any, LLMChoice]:
    """Build a per-call LLM from synced llm_override / platform llm_config (with optional fallback chain)."""
    from models.ollama_llm import FallbackLLM, OllamaLLM

    ollama_model = _setting("OLLAMA_MODEL", "qwen3:8b")
    ollama_url = _setting("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    use_env = bool(allow_env_fallback)
    cfg = dict(llm_cfg or {})
    provider = str(cfg.get("provider") or "").strip().lower()

    if not provider:
        for item in (configured_llm_providers or []):
            if item.get("is_active") and (str(item.get("provider") or "").strip().lower() == "ollama" or _valid_key(item.get("api_key"))):
                cfg = dict(item)
                provider = str(cfg.get("provider") or "").strip().lower()
                break

    if not provider:
        if use_env:
            choice = _resolve_env_choice(("gemini", "openai", "openrouter", "groq", "grok"))
            return build_llm(choice), choice
        choice = LLMChoice("ollama", ollama_model, ollama_url, "", "headless: awaiting synced LLM config", ollama_model, ollama_url)
        return build_llm(choice), choice

    primary_llm, primary_choice = _build_single_llm_from_cfg(
        cfg,
        configured_llm_providers=configured_llm_providers,
        allow_env_fallback=use_env,
    )

    fb_cfg = cfg.get("fallback") if isinstance(cfg.get("fallback"), dict) else None
    fb_llm, fb_choice = (
        _build_single_llm_from_cfg(
            fb_cfg,
            configured_llm_providers=configured_llm_providers,
            allow_env_fallback=use_env,
        )
        if fb_cfg
        else (None, None)
    )

    if primary_llm is not None and primary_choice is not None:
        local = OllamaLLM(model=primary_choice.ollama_model, base_url=primary_choice.ollama_base_url, think=False)
        if fb_llm is not None and fb_choice is not None:
            fb_chain = FallbackLLM(primary_llm=fb_llm, fallback_llm=local) if fb_choice.is_cloud else fb_llm
            return FallbackLLM(primary_llm=primary_llm, fallback_llm=fb_chain), primary_choice
        if primary_choice.is_cloud:
            return FallbackLLM(primary_llm=primary_llm, fallback_llm=local), primary_choice
        return primary_llm, primary_choice

    if fb_llm is not None and fb_choice is not None:
        logger.warning("Primary LLM provider '%s' unavailable; promoting configured fallback '%s'.", provider, fb_choice.provider)
        if fb_choice.is_cloud:
            local = OllamaLLM(model=fb_choice.ollama_model, base_url=fb_choice.ollama_base_url, think=False)
            return FallbackLLM(primary_llm=fb_llm, fallback_llm=local), fb_choice
        return fb_llm, fb_choice

    if use_env:
        logger.warning("Synced LLM provider '%s' missing valid credentials; falling back to env selection.", provider)
        choice = _resolve_env_choice(("gemini", "openai", "openrouter", "groq", "grok"))
        return build_llm(choice), choice

    logger.warning("Synced LLM provider '%s' missing valid credentials in headless replica; using local Ollama.", provider)
    choice = LLMChoice(
        "ollama",
        ollama_model,
        ollama_url,
        "",
        f"headless: synced provider '{provider}' missing API key",
        ollama_model,
        ollama_url,
    )
    return build_llm(choice), choice


def resolve_runtime_llm_choice(store: Optional[Any] = None) -> LLMChoice:
    """Resolve current active LLM choice from synced ReplicaStore."""
    if store is None:
        from runtime.replica_store import get_replica_store
        store = get_replica_store()
    plat = store.get_platform_config() or {}
    configured = plat.get("configured_providers") or {}
    _, choice = build_llm_from_config(
        plat.get("llm_config"),
        configured_llm_providers=configured.get("llm"),
        allow_env_fallback=False,
    )
    return choice
