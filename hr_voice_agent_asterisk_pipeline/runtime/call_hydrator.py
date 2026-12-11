"""Per-call multi-tenant runtime hydration: LLM, STT/TTS/Translator, prompts, dynamic goals/actions/tools, and call gates."""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from datasources.rest_api_source import RestApiSource
from models.config_models import DataSourceConfig
from models.llm_selector import build_llm_from_config
from models.llm_types import function_tool
from pipeline.sarvam_stt import normalize_stt_lang

from .replica_store import ReplicaStore, normalize_phone_e164
from .vector_store import TenantVectorStore
from .webhooks import WebhookDispatcher

logger = logging.getLogger("runtime.call_hydrator")

DAY_ALIASES = {
    "MON": 0, "MONDAY": 0,
    "TUE": 1, "TUESDAY": 1,
    "WED": 2, "WEDNESDAY": 2,
    "THU": 3, "THURSDAY": 3,
    "FRI": 4, "FRIDAY": 4,
    "SAT": 5, "SATURDAY": 5,
    "SUN": 6, "SUNDAY": 6,
}


@dataclass
class CallRuntimeState:
    """Mutable per-call tracking persisted to /call-completed on hangup."""

    tenant_key: str
    external_call_id: str
    channel_type: str
    caller_handle: str
    started_at: str = field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )
    started_monotonic: float = field(default_factory=time.monotonic)
    customer_id: Optional[str] = None
    otp_verified: bool = False
    captured_name: Optional[str] = None
    captured_email: Optional[str] = None
    captured_phone: Optional[str] = None
    detected_intent: Optional[str] = None
    termination_reason: str = "COMPLETED"
    error_code: Optional[str] = None
    error_detail: Optional[str] = None
    messages: List[Dict[str, Any]] = field(default_factory=list)
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    referenced_document_ids: List[str] = field(default_factory=list)
    created_ticket_numbers: List[str] = field(default_factory=list)
    provider_metrics: Dict[str, Any] = field(default_factory=dict)

    def add_message(self, sender_type: str, content: str) -> None:
        text = (content or "").strip()
        if not text:
            return
        self.messages.append({
            "sequence": len(self.messages) + 1,
            "sender_type": sender_type.upper(),
            "content": text,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        })

    def add_document_citation(self, doc_id: str) -> None:
        if doc_id and doc_id not in self.referenced_document_ids:
            self.referenced_document_ids.append(doc_id)


def is_within_business_hours(routing_context: Optional[Dict[str, Any]], now_utc: Optional[datetime.datetime] = None) -> bool:
    rc = routing_context or {}
    bh = rc.get("business_hours") or {}
    schedule = bh.get("schedule") or []
    if not schedule:
        return True

    tz_name = str(bh.get("timezone") or "UTC").strip() or "UTC"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")

    local_now = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(tz)
    weekday = local_now.weekday()
    now_hhmm = local_now.strftime("%H:%M")

    for entry in schedule:
        if entry.get("is_24x7"):
            return True
        days = {DAY_ALIASES.get(str(d).strip().upper(), -1) for d in (entry.get("days") or [])}
        if days and weekday not in days:
            continue
        open_t = str(entry.get("open") or "00:00").strip()[:5]
        close_t = str(entry.get("close") or "23:59").strip()[:5]
        if open_t <= now_hhmm <= close_t:
            return True
    return False


def evaluate_call_gate(
    org: Dict[str, Any],
    caller_handle: str,
    now_utc: Optional[datetime.datetime] = None,
    active_tenant_calls: int = 0,
    active_caller_calls: int = 0,
) -> Tuple[bool, str, str]:
    """Check status, blocklist, concurrency, credits, and business hours for a tenant call."""
    status = str(org.get("status") or "ACTIVE").upper()
    if status != "ACTIVE":
        return False, "TENANT_INACTIVE", "Support for this organization is currently paused."

    telephony = org.get("telephony_config") or {}
    blocked = {str(b).strip().lower() for b in (telephony.get("blocked_numbers") or []) if b}
    norm_caller = normalize_phone_e164(caller_handle)
    if (caller_handle or "").strip().lower() in blocked or (norm_caller and norm_caller.lower() in blocked):
        return False, "CALLER_BLOCKED", "This caller is blocked."

    try:
        max_concurrent = int(telephony.get("max_concurrent_calls") or 0)
    except (TypeError, ValueError):
        max_concurrent = 0
    if max_concurrent > 0 and active_tenant_calls >= max_concurrent:
        return False, "CONCURRENCY_LIMIT_REACHED", "All agent lines for this organization are currently busy."

    try:
        max_per_caller = int(telephony.get("max_calls_per_caller") or 0)
    except (TypeError, ValueError):
        max_per_caller = 0
    if max_per_caller > 0 and active_caller_calls >= max_per_caller:
        return False, "CALLER_CONCURRENCY_LIMIT_REACHED", "You already have an active call in progress."

    credits = org.get("credits") or {}
    avail = float(credits.get("available_minutes") or 0.0)
    if avail <= 0.0:
        return False, "CREDIT_LIMIT_REACHED", "Your organization's voice support minutes are exhausted."

    routing = org.get("routing_context") or {}
    if not is_within_business_hours(routing, now_utc=now_utc):
        msg = str(
            routing.get("after_hours_message")
            or "Our human agents are currently offline. Please try again during business hours."
        )
        return False, "AFTER_HOURS_DISCONNECT", msg

    return True, "OK", ""


def _resolve_provider_creds(
    configured_providers: Dict[str, List[Dict[str, Any]]],
    category: str,
    provider_name: str,
) -> Dict[str, Any]:
    target = (provider_name or "").strip().lower()
    for item in (configured_providers.get(category) or []):
        if str(item.get("provider") or "").strip().lower() == target:
            return dict(item)
    return {}


def resolve_voice_settings(
    platform_config: Optional[Dict[str, Any]],
    org: Optional[Dict[str, Any]],
    preferred_language: Optional[str] = None,
    allow_env_fallback: Optional[bool] = None,
) -> Dict[str, Any]:
    """Resolve STT, TTS, VAD, and translation config for a single call."""
    plat = platform_config or {}
    voice_cfg = plat.get("voice_config") or {}
    configured = plat.get("configured_providers") or {}
    org_voice = (org or {}).get("voice_override") or {}
    use_env = bool(allow_env_fallback)

    stt = dict(voice_cfg.get("stt") or {})
    tts = dict(voice_cfg.get("tts") or {})
    translator_cfg = dict(voice_cfg.get("translator") or {}) if isinstance(voice_cfg.get("translator"), dict) else {}
    vad = dict(voice_cfg.get("vad") or {})

    lang = (
        preferred_language
        or org_voice.get("stt_language")
        or (org or {}).get("default_language")
        or stt.get("language")
        or (os.getenv("STT_LANGUAGE", "en-IN") if use_env else "en-IN")
    )
    lang = str(lang).strip()

    stt_fb = dict(stt.get("fallback") or {}) if isinstance(stt.get("fallback"), dict) else {}
    stt_provider = str(
        stt.get("provider") or (os.getenv("STT_PROVIDER", "deepgram") if use_env else "deepgram")
    ).strip().lower()
    stt_cred = _resolve_provider_creds(configured, "stt", stt_provider)
    stt_model = str(
        stt.get("model") or stt_cred.get("model") or (os.getenv("STT_MODEL", "nova-3") if use_env else "nova-3")
    ).strip()
    stt_api_key = str(
        stt.get("api_key")
        or stt_cred.get("api_key")
        or ((os.getenv("STT_API_KEY") or os.getenv("DEEPGRAM_API_KEY")) if use_env else "")
        or ""
    ).strip()
    stt_base_url = str(stt.get("base_url") or stt_cred.get("base_url") or "").strip()
    if not stt_api_key and stt_fb.get("provider"):
        fb_prov = str(stt_fb.get("provider") or "").strip().lower()
        fb_cred = _resolve_provider_creds(configured, "stt", fb_prov)
        fb_key = str(stt_fb.get("api_key") or fb_cred.get("api_key") or "").strip()
        if fb_key:
            stt_provider = fb_prov
            stt_model = str(stt_fb.get("model") or fb_cred.get("model") or stt_model).strip()
            stt_api_key = fb_key
            stt_base_url = str(stt_fb.get("base_url") or fb_cred.get("base_url") or stt_base_url).strip()

    tts_fb = dict(tts.get("fallback") or {}) if isinstance(tts.get("fallback"), dict) else {}
    tts_provider = str(
        tts.get("provider") or (os.getenv("TTS_PROVIDER", "deepgram") if use_env else "deepgram")
    ).strip().lower()
    tts_cred = _resolve_provider_creds(configured, "tts", tts_provider)
    tts_model = str(
        tts.get("model") or tts_cred.get("model") or (os.getenv("TTS_MODEL", "aura-2-thalia-en") if use_env else "aura-2-thalia-en")
    ).strip()
    tts_voice = str(
        org_voice.get("tts_voice_id")
        or tts.get("voice_id")
        or tts_cred.get("voice_id")
        or (os.getenv("TTS_VOICE", "") if use_env else "")
    ).strip()
    tts_api_key = str(
        tts.get("api_key")
        or tts_cred.get("api_key")
        or ((os.getenv("TTS_API_KEY") or os.getenv("DEEPGRAM_API_KEY")) if use_env else "")
        or ""
    ).strip()
    tts_base_url = str(tts.get("base_url") or tts_cred.get("base_url") or "").strip()
    if not tts_api_key and tts_fb.get("provider"):
        fb_prov = str(tts_fb.get("provider") or "").strip().lower()
        fb_cred = _resolve_provider_creds(configured, "tts", fb_prov)
        fb_key = str(tts_fb.get("api_key") or fb_cred.get("api_key") or "").strip()
        if fb_key:
            tts_provider = fb_prov
            tts_model = str(tts_fb.get("model") or fb_cred.get("model") or tts_model).strip()
            tts_voice = str(org_voice.get("tts_voice_id") or tts_fb.get("voice_id") or fb_cred.get("voice_id") or tts_voice).strip()
            tts_api_key = fb_key
            tts_base_url = str(tts_fb.get("base_url") or fb_cred.get("base_url") or tts_base_url).strip()

    # If org picked non-English Indic language and Sarvam is configured in configured_providers, auto-prefer Sarvam
    lang_prefix = lang.lower().split("-")[0]
    sarvam_stt_cred = _resolve_provider_creds(configured, "stt", "sarvam")
    sarvam_tts_cred = _resolve_provider_creds(configured, "tts", "sarvam")
    is_indic_non_en = lang_prefix in {"hi", "ta", "te", "kn", "ml", "mr", "bn", "gu", "pa", "od"}

    if is_indic_non_en and stt_provider not in ("sarvam", "bhashini", "ai4bharat") and sarvam_stt_cred.get("api_key"):
        stt_provider = "sarvam"
        stt_model = str(sarvam_stt_cred.get("model") or "saaras:v3")
        stt_api_key = str(sarvam_stt_cred.get("api_key") or stt_api_key)

    if is_indic_non_en and tts_provider not in ("sarvam", "bhashini", "ai4bharat") and sarvam_tts_cred.get("api_key"):
        tts_provider = "sarvam"
        tts_model = str(sarvam_tts_cred.get("model") or "bulbul:v4-flash")
        tts_voice = str(sarvam_tts_cred.get("voice_id") or tts_voice or "ritu_hi_customer")
        tts_api_key = str(sarvam_tts_cred.get("api_key") or tts_api_key)

    # Graceful fallback for BHASHINI / AI4BHARAT if keys/endpoints aren't provided
    if stt_provider in ("bhashini", "ai4bharat") and not stt_api_key:
        dg = _resolve_provider_creds(configured, "stt", "deepgram")
        dg_key = dg.get("api_key") or (os.getenv("DEEPGRAM_API_KEY") if use_env else "")
        if dg_key:
            stt_provider = "deepgram"
            stt_model = str(dg.get("model") or "nova-3")
            stt_api_key = str(dg_key)

    if tts_provider in ("bhashini", "ai4bharat") and not tts_api_key:
        dg = _resolve_provider_creds(configured, "tts", "deepgram")
        dg_key = dg.get("api_key") or (os.getenv("DEEPGRAM_API_KEY") if use_env else "")
        if dg_key:
            tts_provider = "deepgram"
            tts_model = str(dg.get("model") or "aura-2-thalia-en")
            tts_api_key = str(dg_key)

    # Normalize Deepgram language codes ("en-IN" -> "en" or "en-IN", Deepgram supports "en-IN" & "en")
    dg_lang = lang
    sarvam_lang = normalize_stt_lang(lang)
    sarvam_trans_cred = _resolve_provider_creds(configured, "translator", "sarvam")
    trans_fb = dict(translator_cfg.get("fallback") or {}) if isinstance(translator_cfg.get("fallback"), dict) else {}
    translator_key = str(
        translator_cfg.get("api_key")
        or sarvam_trans_cred.get("api_key")
        or trans_fb.get("api_key")
        or sarvam_tts_cred.get("api_key")
        or sarvam_stt_cred.get("api_key")
        or (tts_api_key if tts_provider == "sarvam" else "")
        or (os.getenv("TRANSLATOR_API_KEY") if use_env else "")
        or ""
    ).strip()
    translator_enabled_flag = translator_cfg.get("enabled")
    if translator_enabled_flag is False:
        need_translator = False
    else:
        need_translator = is_indic_non_en and bool(translator_key)

    translator_model = str(
        translator_cfg.get("model")
        or sarvam_trans_cred.get("model")
        or (os.getenv("TRANSLATOR_MODEL", "mayura:v1") if use_env else "mayura:v1")
    ).strip()
    translator_mode = str(
        translator_cfg.get("mode")
        or (os.getenv("TRANSLATION_MODE", "modern-colloquial") if use_env else "modern-colloquial")
    ).strip()
    translator_numerals = str(
        translator_cfg.get("numerals_format")
        or (os.getenv("TRANSLATION_NUMERALS_FORMAT", "international") if use_env else "international")
    ).strip()
    translator_gender = str(translator_cfg.get("speaker_gender") or "Female").strip()
    translator_base_url = str(translator_cfg.get("base_url") or sarvam_trans_cred.get("base_url") or "").strip()

    return {
        "language": lang,
        "stt_provider": stt_provider,
        "stt_model": stt_model,
        "stt_language": sarvam_lang if stt_provider == "sarvam" else dg_lang,
        "stt_api_key": stt_api_key,
        "stt_base_url": stt_base_url,
        "stt_fallback": stt_fb or None,
        "tts_provider": tts_provider,
        "tts_model": tts_model,
        "tts_voice": tts_voice,
        "tts_api_key": tts_api_key,
        "tts_base_url": tts_base_url,
        "tts_fallback": tts_fb or None,
        "sarvam_language_code": sarvam_lang,
        "sarvam_speaker": tts_voice or (os.getenv("MULTI_TTS_SPEAKER", "ritu_hi_customer") if use_env else "ritu_hi_customer"),
        "translator_enabled": need_translator,
        "translator_api_key": translator_key,
        "translator_model": translator_model,
        "translator_mode": translator_mode,
        "translator_numerals_format": translator_numerals,
        "translator_speaker_gender": translator_gender,
        "translator_base_url": translator_base_url,
        "translator_fallback": trans_fb or None,
        "vad_silence_timeout_ms": int(vad.get("silence_timeout_ms") or 650),
        "allow_barge_in": bool(vad.get("allow_barge_in", True)),
    }


def build_dynamic_prompt(org: Dict[str, Any], preferred_language: Optional[str] = None) -> str:
    agent_cfg = org.get("agent_config") or {}
    org_name = str(org.get("name") or org.get("tenant_key") or "Support").strip()
    industry = str(org.get("industry_type") or "Customer Support").strip()
    tone = str(agent_cfg.get("persona_tone") or "professional, warm, concise").strip()
    instructions = str(agent_cfg.get("system_instructions") or "").strip()
    today_str = datetime.date.today().strftime("%A, %B %-d, %Y")

    parts = [
        f"You are the AI Voice Support Assistant for {org_name} ({industry}).",
        f"Today is {today_str}.",
        f"Tone & Persona: {tone}.",
    ]
    if preferred_language and not preferred_language.lower().startswith("en"):
        parts.append(f"Caller's preferred language is {preferred_language}. Reply clearly and concisely.")
    if instructions:
        parts.append(f"Organization Instructions:\n{instructions}")
    parts.append(
        "Voice Guidelines:\n"
        "- Speak in short, natural spoken sentences (1-3 sentences).\n"
        "- NEVER use markdown formatting, bullet points, asterisks, or emojis.\n"
        "- Only call tools when you need live data or to perform an action. Never fabricate tool outputs, ticket numbers, or policies.\n"
        "- Only call end_call when the caller explicitly says goodbye or confirms they have no more questions."
    )
    return "\n\n".join(parts)


def build_dynamic_greeting(org: Dict[str, Any]) -> str:
    agent_cfg = org.get("agent_config") or {}
    org_name = str(org.get("name") or org.get("tenant_key") or "Support").strip()
    greeting = str(agent_cfg.get("greeting") or "").strip()
    if greeting:
        return greeting
    return f"Hello! Welcome to {org_name} Support. How can I help you today?"


def _build_json_tool_schema(name: str, description: str, raw_schema: Any) -> Dict[str, Any]:
    if isinstance(raw_schema, dict) and raw_schema.get("type") == "object":
        params = {
            "type": "object",
            "properties": raw_schema.get("properties") or {},
            "required": raw_schema.get("required") or [],
        }
    else:
        params = {"type": "object", "properties": {}, "required": []}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description or name,
            "parameters": params,
        },
    }


class DynamicToolRegistry:
    """Compiles synced goals[], actions[], and tools[] into runtime LLM tools with intent routing."""

    def __init__(
        self,
        org: Dict[str, Any],
        platform_config: Optional[Dict[str, Any]],
        state: CallRuntimeState,
        vector_store: TenantVectorStore,
        webhooks: WebhookDispatcher,
        session_ref: Any = None,
    ) -> None:
        self.org = org
        self.platform_config = platform_config or {}
        self.state = state
        self.vector_store = vector_store
        self.webhooks = webhooks
        self.session_ref = session_ref

        self.goals: List[Dict[str, Any]] = [g for g in (org.get("goals") or []) if g.get("enabled", True)]
        self.goal_by_id: Dict[str, Dict[str, Any]] = {str(g.get("id")): g for g in self.goals if g.get("id")}
        self.tool_goal_map: Dict[str, str] = {}
        self.tools: List[Callable] = []
        self._build_tools()

    def _register_tool(self, fn: Callable, name: str, description: str, schema: Any, goal_id: str = "") -> None:
        decorated = function_tool(name=name, description=description)(fn)
        setattr(decorated, "__tool_schema__", _build_json_tool_schema(name, description, schema))
        self.tools.append(decorated)
        if goal_id:
            self.tool_goal_map[name] = goal_id

    def _build_tools(self) -> None:
        seen_names: set[str] = set()
        telephony = self.org.get("telephony_config") or {}
        routing = self.org.get("routing_context") or {}
        coord_phone = str(telephony.get("coordinator_phone") or routing.get("escalation_transfer_number") or "").strip()
        rag_cfg = self.org.get("rag_config") or {}

        # 1. Synced Goal Actions
        for action in (self.org.get("actions") or []):
            if not action.get("enabled", True):
                continue
            fn_name = re.sub(r"[^a-zA-Z0-9_]", "_", str(action.get("function_name") or "").strip())
            if not fn_name or fn_name in seen_names:
                continue
            goal_id = str(action.get("goal_id") or "")
            if goal_id and goal_id not in self.goal_by_id:
                continue
            seen_names.add(fn_name)
            desc = " ".join(
                p for p in [action.get("display_name"), action.get("trigger"), action.get("instruction")] if p
            ).strip() or fn_name
            ds = action.get("data_source") or {}
            source_type = str(ds.get("source_type") or "none").lower()
            params_schema = action.get("parameters")

            if source_type == "platform_action":
                ptype = str(ds.get("platform_action_type") or "").upper()
                fn = self._make_platform_action_fn(fn_name, ptype, coord_phone, rag_cfg)
            elif source_type == "rest_api":
                fn = self._make_rest_api_fn(fn_name, ds)
            else:
                fn = self._make_noop_action_fn(fn_name, action.get("instruction") or "")

            self._register_tool(fn, fn_name, desc, params_schema, goal_id=goal_id)

        # 2. Synced Organization Tools (routed via /api/v1/webhooks/voice-agent/tool-execute)
        for tool_def in (self.org.get("tools") or []):
            t_name = re.sub(r"[^a-zA-Z0-9_]", "_", str(tool_def.get("tool_name") or "").strip())
            if not t_name or t_name in seen_names:
                continue
            seen_names.add(t_name)
            t_desc = str(tool_def.get("description") or t_name)
            fn = self._make_org_tool_fn(t_name, tool_def)
            self._register_tool(fn, t_name, t_desc, tool_def.get("input_schema"))

        # 3. Built-in end_call tool
        if "end_call" not in seen_names:
            async def end_call(**kwargs: Any) -> str:
                """End the active voice call politely after the caller says goodbye."""
                if self.session_ref is not None:
                    self.state.termination_reason = "COMPLETED"
                    import asyncio
                    asyncio.get_running_loop().call_later(
                        1.5, lambda: asyncio.ensure_future(self.session_ref.hangup())
                    )
                return "Call ending politely."

            self._register_tool(
                end_call,
                "end_call",
                "End the voice call politely when the caller says goodbye or confirms nothing else is needed.",
                {"type": "object", "properties": {}, "required": []},
            )

    def _make_platform_action_fn(
        self,
        fn_name: str,
        platform_action_type: str,
        coordinator_phone: str,
        rag_cfg: Dict[str, Any],
    ) -> Callable:
        async def _run(**kwargs: Any) -> str:
            t0 = time.perf_counter()
            if platform_action_type == "CREATE_TICKET":
                subject = str(kwargs.get("subject") or kwargs.get("title") or "Customer Support Request")
                description = str(kwargs.get("description") or kwargs.get("details") or subject)
                priority = str(kwargs.get("priority") or "MEDIUM").upper()
                category = str(kwargs.get("category") or "SUPPORT").upper()
                dept = kwargs.get("department_hint")
                status, body = await self.webhooks.create_ticket(
                    tenant_key=self.state.tenant_key,
                    external_call_id=self.state.external_call_id,
                    caller_handle=self.state.caller_handle,
                    subject=subject,
                    description=description,
                    category=category,
                    priority=priority,
                    department_hint=str(dept) if dept else None,
                )
                latency = int((time.perf_counter() - t0) * 1000)
                if 200 <= status < 300 and body.get("ticket_number"):
                    tnum = str(body["ticket_number"])
                    if tnum not in self.state.created_ticket_numbers:
                        self.state.created_ticket_numbers.append(tnum)
                    self.state.tool_calls.append({
                        "tool_name": fn_name, "risk_level": "LOW", "status": "SUCCESS",
                        "sanitized_input": kwargs, "verified_output": body, "latency_ms": latency,
                    })
                    return f"Ticket created successfully. Ticket number is {tnum}."
                return f"Could not create support ticket right now (status {status})."

            if platform_action_type == "OTP_VERIFY":
                otp_code = str(kwargs.get("otp_code") or kwargs.get("code") or "").strip()
                handle = str(kwargs.get("handle") or kwargs.get("email") or kwargs.get("phone") or self.state.caller_handle).strip()
                if otp_code:
                    status, body = await self.webhooks.confirm_otp(
                        tenant_key=self.state.tenant_key,
                        external_call_id=self.state.external_call_id,
                        channel_type=self.state.channel_type,
                        handle=handle,
                        otp_code=otp_code,
                    )
                    if body.get("verified"):
                        self.state.otp_verified = True
                        if body.get("customer_id"):
                            self.state.customer_id = str(body["customer_id"])
                        if "@" in handle:
                            self.state.captured_email = handle
                        elif handle.lstrip("+").isdigit():
                            self.state.captured_phone = handle
                        return "OTP verification succeeded. Caller identity is now verified."
                    return "OTP verification failed. Please ask the caller to double-check the code."
                status, body = await self.webhooks.request_otp(
                    tenant_key=self.state.tenant_key,
                    external_call_id=self.state.external_call_id,
                    channel_type=self.state.channel_type,
                    handle=handle,
                )
                if 200 <= status < 300 and body.get("sent"):
                    return "An OTP verification code has been sent. Ask the caller to read back the 6-digit code."
                return "Unable to send OTP right now. Please confirm the caller's email or phone."

            if platform_action_type == "HUMAN_TRANSFER":
                target = str(kwargs.get("target") or coordinator_phone or "").strip()
                if not target or self.session_ref is None:
                    return "Human transfer is not available right now. Offer to create a support ticket instead."
                ok = await self.session_ref.transfer_call(target)
                if ok:
                    self.state.termination_reason = "TRANSFERRED_TO_HUMAN"
                    return "Connecting you to a human agent now."
                return "No human agent answered right now. Offer to log a support ticket instead."

            if platform_action_type == "KNOWLEDGE_SEARCH":
                query = str(kwargs.get("query") or kwargs.get("question") or "").strip()
                emb_cfg = (self.platform_config or {}).get("embedding_config")
                hits = await self.vector_store.search(
                    tenant_key=self.state.tenant_key,
                    query=query,
                    top_k=int(rag_cfg.get("top_k") or 5),
                    similarity_threshold=float(rag_cfg.get("similarity_threshold") or 0.0),
                    visibility_scope=str(rag_cfg.get("visibility_scope") or "PUBLIC_CUSTOMER"),
                    embedding_config=emb_cfg,
                )
                if not hits:
                    return "No matching knowledge base articles were found."
                for h in hits:
                    self.state.add_document_citation(h["document_id"])
                return "\n".join(f"[{h['title']}]: {h['content']}" for h in hits)

            return f"Completed {platform_action_type}."

        return _run

    def _make_rest_api_fn(self, fn_name: str, ds: Dict[str, Any]) -> Callable:
        adapter = RestApiSource(
            DataSourceConfig(
                source_type="rest_api",
                api_url=ds.get("api_url"),
                method=ds.get("method") or "GET",
                auth_type=ds.get("auth_type") or "none",
                auth_header=ds.get("auth_header"),
                secret_ref=ds.get("api_secret") or "",
            )
        )

        async def _run(**kwargs: Any) -> str:
            t0 = time.perf_counter()
            res = await adapter.execute(kwargs)
            latency = int((time.perf_counter() - t0) * 1000)
            ok = isinstance(res, dict) and str(res.get("status", "")).startswith("2")
            self.state.tool_calls.append({
                "tool_name": fn_name, "risk_level": "LOW", "status": "SUCCESS" if ok else "FAILED",
                "sanitized_input": kwargs, "verified_output": res, "latency_ms": latency,
            })
            return json.dumps(res)

        return _run

    def _make_noop_action_fn(self, fn_name: str, instruction: str) -> Callable:
        async def _run(**kwargs: Any) -> str:
            self.state.tool_calls.append({
                "tool_name": fn_name, "risk_level": "LOW", "status": "SUCCESS",
                "sanitized_input": kwargs, "verified_output": {"instruction": instruction}, "latency_ms": 1,
            })
            return instruction or f"Action {fn_name} acknowledged."

        return _run

    def _make_org_tool_fn(self, tool_name: str, tool_def: Dict[str, Any]) -> Callable:
        risk = str(tool_def.get("risk_level") or "LOW").upper()
        req_otp = bool(tool_def.get("requires_otp_verification"))

        async def _run(**kwargs: Any) -> str:
            if req_otp and not self.state.otp_verified:
                return (
                    "OTP_VERIFICATION_REQUIRED: Ask the caller for their email or phone and verify an OTP "
                    f"before running {tool_name}."
                )
            t0 = time.perf_counter()
            status, body = await self.webhooks.execute_tool(
                tenant_key=self.state.tenant_key,
                external_call_id=self.state.external_call_id,
                customer_id=self.state.customer_id,
                tool_name=tool_name,
                arguments=kwargs,
                idempotency_key=f"tool:{self.state.external_call_id}:{tool_name}:{uuid.uuid4().hex[:8]}",
            )
            latency = int((time.perf_counter() - t0) * 1000)
            if status == 202 or body.get("status") == "PENDING_APPROVAL":
                self.state.tool_calls.append({
                    "tool_name": tool_name, "risk_level": risk, "status": "PENDING_APPROVAL",
                    "sanitized_input": kwargs, "verified_output": body, "latency_ms": latency,
                })
                return str(
                    body.get("spoken_hint")
                    or "This request requires supervisor approval and has been submitted for review."
                )
            if status == 403 and body.get("error_code") == "OTP_VERIFICATION_REQUIRED":
                return (
                    "OTP_VERIFICATION_REQUIRED: Ask the caller to verify their identity via OTP first."
                )
            if 200 <= status < 300:
                self.state.tool_calls.append({
                    "tool_name": tool_name, "risk_level": risk, "status": "SUCCESS",
                    "sanitized_input": kwargs, "verified_output": body.get("result") or body, "latency_ms": latency,
                })
                return json.dumps(body.get("result") or body)

            self.state.tool_calls.append({
                "tool_name": tool_name, "risk_level": risk, "status": "FAILED",
                "sanitized_input": kwargs, "verified_output": body, "latency_ms": latency,
            })
            return f"Tool {tool_name} failed: {body.get('message') or f'HTTP {status}'}"

        return _run

    def select_tools_for_turn(self, user_text: str) -> List[Callable]:
        """Filter tools by synced goal trigger_phrases while keeping always-on & auth tools available."""
        if len(self.tools) <= 10:
            return list(self.tools)
        lowered = (user_text or "").lower()
        matched_goals: set[str] = set()
        for gid, goal in self.goal_by_id.items():
            gtype = str(goal.get("goal_type") or "STANDARD").upper()
            if gtype in ("IDENTITY_VERIFICATION", "ESCALATION_TRANSFER"):
                matched_goals.add(gid)
                continue
            phrases = [str(p).lower() for p in (goal.get("trigger_phrases") or []) if p]
            if any(p in lowered for p in phrases):
                matched_goals.add(gid)

        selected: List[Callable] = []
        for t in self.tools:
            info = getattr(t, "info", None)
            tname = getattr(info, "name", getattr(t, "__name__", ""))
            gid = self.tool_goal_map.get(tname, "")
            if not gid or not matched_goals or gid in matched_goals or tname == "end_call":
                selected.append(t)
        return selected or list(self.tools)


@dataclass
class HydratedCallRuntime:
    tenant_key: str
    org: Dict[str, Any]
    platform_config: Dict[str, Any]
    state: CallRuntimeState
    llm: Any
    llm_choice_desc: str
    voice_settings: Dict[str, Any]
    system_prompt: str
    greeting: str
    max_call_duration_seconds: int
    warn_before_cutoff_seconds: int
    tool_registry: DynamicToolRegistry


def hydrate_call_runtime(
    store: ReplicaStore,
    vector_store: TenantVectorStore,
    webhooks: WebhookDispatcher,
    tenant_key: str,
    caller_handle: str,
    channel_type: str,
    external_call_id: str,
    preferred_language: Optional[str] = None,
    session_ref: Any = None,
    max_duration_override: Optional[int] = None,
) -> HydratedCallRuntime:
    org = store.get_organization(tenant_key) or {
        "tenant_key": tenant_key,
        "name": tenant_key,
        "status": "ACTIVE",
        "credits": {"available_minutes": 30.0, "warn_before_cutoff_seconds": 30},
        "agent_config": {},
        "rag_config": {"top_k": 5, "similarity_threshold": 0.0, "visibility_scope": "PUBLIC_CUSTOMER"},
        "goals": [],
        "actions": [],
        "tools": [],
    }
    plat = store.get_platform_config() or {}
    configured = plat.get("configured_providers") or {}

    llm_cfg = org.get("llm_override") or plat.get("llm_config")
    llm, choice = build_llm_from_config(
        llm_cfg,
        configured_llm_providers=configured.get("llm"),
        allow_env_fallback=False,
    )
    voice = resolve_voice_settings(
        plat,
        org,
        preferred_language=preferred_language,
        allow_env_fallback=False,
    )

    credits = org.get("credits") or {}
    avail_sec = max(15, int(float(credits.get("available_minutes") or 30.0) * 60))
    if max_duration_override:
        avail_sec = min(avail_sec, int(max_duration_override))
    warn_sec = int(credits.get("warn_before_cutoff_seconds") or 30)

    state = CallRuntimeState(
        tenant_key=tenant_key,
        external_call_id=external_call_id,
        channel_type=channel_type,
        caller_handle=caller_handle,
        provider_metrics={
            "llm_provider": choice.provider,
            "llm_model": choice.model,
            "stt_provider": voice["stt_provider"],
            "tts_provider": voice["tts_provider"],
            "language": voice["language"],
        },
    )
    registry = DynamicToolRegistry(
        org=org,
        platform_config=plat,
        state=state,
        vector_store=vector_store,
        webhooks=webhooks,
        session_ref=session_ref,
    )
    return HydratedCallRuntime(
        tenant_key=tenant_key,
        org=org,
        platform_config=plat,
        state=state,
        llm=llm,
        llm_choice_desc=choice.describe(),
        voice_settings=voice,
        system_prompt=build_dynamic_prompt(org, preferred_language=voice["language"]),
        greeting=build_dynamic_greeting(org),
        max_call_duration_seconds=avail_sec,
        warn_before_cutoff_seconds=warn_sec,
        tool_registry=registry,
    )
