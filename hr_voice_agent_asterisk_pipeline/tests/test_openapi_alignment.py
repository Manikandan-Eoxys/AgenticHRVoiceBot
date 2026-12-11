"""Tests verifying alignment with voice-agent-openapi 2.yaml."""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from aiohttp import web

from models.llm_selector import build_llm_from_config
from models.ollama_llm import FallbackLLM
from runtime.call_hydrator import resolve_voice_settings
from runtime.hmac_auth import verify_hmac_signature
from runtime.replica_store import ReplicaStore
from runtime.vector_store import Embedder
from runtime.webhooks import WebhookDispatcher
from services.translator import SarvamTranslator


@pytest.mark.asyncio
async def test_session_events_webhook_url_derivation_and_hmac(tmp_path) -> None:
    store = ReplicaStore(tmp_path / "replica.db")
    received: List[Dict[str, Any]] = []
    headers_seen: List[Dict[str, str]] = []

    async def handle_session_event(request: web.Request) -> web.Response:
        raw = await request.read()
        ok, reason = verify_hmac_signature(
            "voice-agent-hmac-shared-secret-2026",
            request.headers.get("X-Webhook-Signature"),
            raw,
        )
        assert ok, f"HMAC verification failed: {reason}"
        assert request.headers.get("Idempotency-Key")
        assert request.headers.get("X-Service-Api-Key")
        headers_seen.append(dict(request.headers))
        received.append(json.loads(raw.decode("utf-8")))
        return web.json_response(
            {
                "status": "OK",
                "session_id": "sess-1",
                "external_call_id": received[-1]["external_call_id"],
                "call_state": received[-1].get("call_state", "UP"),
                "is_live": True,
            }
        )

    app = web.Application()
    app.router.add_post("/api/v1/webhooks/voice-agent/session-events", handle_session_event)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        store.upsert_platform_config(
            {
                "version": 1,
                "callbacks": {
                    "call_completed_url": f"http://127.0.0.1:{port}/api/v1/webhooks/voice-agent/call-completed",
                },
            }
        )
        dispatcher = WebhookDispatcher(store=store)
        ok, body = await dispatcher.dispatch_session_event(
            tenant_key="acme",
            external_call_id="sip_chan-123",
            event_type="BRIDGED",
            asterisk_channel_id="chan-123",
            asterisk_bridge_id="bridge-456",
            direction="INBOUND",
            call_state="BRIDGED",
            customer_phone_e164="+919876543210",
            metadata={"trunk": "plivo"},
        )
        assert ok is True
        assert body is not None and body["is_live"] is True
        assert len(received) == 1
        evt = received[0]
        assert evt["tenant_key"] == "acme"
        assert evt["external_call_id"] == "sip_chan-123"
        assert evt["event_type"] == "BRIDGED"
        assert evt["asterisk_channel_id"] == "chan-123"
        assert evt["asterisk_bridge_id"] == "bridge-456"
        assert evt["direction"] == "INBOUND"
        assert evt["call_state"] == "BRIDGED"
        assert evt["metadata"] == {"trunk": "plivo"}
    finally:
        await runner.cleanup()


def test_llm_config_fallback_chain() -> None:
    llm, choice = build_llm_from_config(
        {
            "provider": "OPENAI",
            "model": "gpt-4o-mini",
            "api_key": "sk-primary-valid-key-123456",
            "temperature": 0.2,
            "max_tokens": 512,
            "fallback": {
                "provider": "GROQ",
                "model": "llama-3.3-70b-versatile",
                "api_key": "gsk-fallback-valid-key-123456",
                "temperature": 0.3,
                "max_tokens": 256,
            },
        },
        allow_env_fallback=False,
    )
    assert choice.provider == "openai"
    assert isinstance(llm, FallbackLLM)
    assert isinstance(llm.fallback_llm, FallbackLLM)

    # Missing primary key promotes configured fallback
    llm2, choice2 = build_llm_from_config(
        {
            "provider": "OPENAI",
            "model": "gpt-4o-mini",
            "api_key": None,
            "fallback": {
                "provider": "GROQ",
                "model": "llama-3.3-70b-versatile",
                "api_key": "gsk-fallback-valid-key-123456",
            },
        },
        allow_env_fallback=False,
    )
    assert choice2.provider == "groq"
    assert isinstance(llm2, FallbackLLM)


@pytest.mark.asyncio
async def test_embedder_openrouter_and_fallback() -> None:
    seen_urls: List[str] = []

    async def handle_openrouter(request: web.Request) -> web.Response:
        seen_urls.append("primary")
        return web.Response(status=500, text="upstream error")

    async def handle_fallback(request: web.Request) -> web.Response:
        seen_urls.append("fallback")
        body = await request.json()
        assert body.get("dimensions") == 4
        return web.json_response(
            {
                "data": [
                    {"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0]},
                ]
            }
        )

    app = web.Application()
    app.router.add_post("/primary/embeddings", handle_openrouter)
    app.router.add_post("/fb/embeddings", handle_fallback)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        emb = Embedder()
        vecs = await emb.embed_texts(
            ["hello world"],
            {
                "provider": "OPENROUTER",
                "model": "openai/text-embedding-3-small",
                "api_key": "or-key-123456",
                "base_url": f"http://127.0.0.1:{port}/primary",
                "fallback": {
                    "provider": "OPENAI",
                    "model": "text-embedding-3-small",
                    "api_key": "sk-fb-123456",
                    "base_url": f"http://127.0.0.1:{port}/fb",
                    "dimensions": 4,
                },
            },
        )
        assert seen_urls == ["primary", "fallback"]
        assert len(vecs) == 1
        assert vecs[0].shape == (4,)
    finally:
        await runner.cleanup()


def test_resolve_voice_settings_translator_and_fallbacks() -> None:
    plat = {
        "voice_config": {
            "stt": {
                "provider": "deepgram",
                "model": "nova-3",
                "language": "kn-IN",
                "api_key": "",
                "fallback": {
                    "provider": "sarvam",
                    "model": "saaras:v3",
                    "language": "kn-IN",
                    "api_key": "sarvam-stt-fb-key",
                    "base_url": "https://api.sarvam.ai",
                },
            },
            "tts": {
                "provider": "sarvam",
                "model": "bulbul:v4-flash",
                "voice_id": "anushka",
                "api_key": "sarvam-tts-key",
                "base_url": "https://api.sarvam.ai",
            },
            "translator": {
                "enabled": True,
                "provider": "SARVAM",
                "model": "mayura:v1",
                "mode": "formal",
                "numerals_format": "native",
                "speaker_gender": "Male",
                "api_key": "sarvam-translator-key",
                "base_url": "https://api.sarvam.ai",
                "fallback": {
                    "enabled": True,
                    "provider": "SARVAM",
                    "model": "mayura:v1",
                    "api_key": "sarvam-translator-fb-key",
                },
            },
            "vad": {"silence_timeout_ms": 500, "allow_barge_in": False},
        }
    }
    vs = resolve_voice_settings(plat, {"default_language": "kn-IN"}, allow_env_fallback=False)
    assert vs["stt_provider"] == "sarvam"
    assert vs["stt_api_key"] == "sarvam-stt-fb-key"
    assert vs["stt_base_url"] == "https://api.sarvam.ai"
    assert vs["tts_base_url"] == "https://api.sarvam.ai"
    assert vs["translator_enabled"] is True
    assert vs["translator_api_key"] == "sarvam-translator-key"
    assert vs["translator_mode"] == "formal"
    assert vs["translator_numerals_format"] == "native"
    assert vs["translator_speaker_gender"] == "Male"
    assert vs["translator_base_url"] == "https://api.sarvam.ai"
    assert vs["translator_fallback"]["api_key"] == "sarvam-translator-fb-key"
    assert vs["vad_silence_timeout_ms"] == 500
    assert vs["allow_barge_in"] is False

    # Explicit enabled=False disables translation even for Indic languages
    plat["voice_config"]["translator"]["enabled"] = False
    vs_disabled = resolve_voice_settings(plat, {"default_language": "kn-IN"}, allow_env_fallback=False)
    assert vs_disabled["translator_enabled"] is False


@pytest.mark.asyncio
async def test_translator_custom_base_url_and_fallback() -> None:
    calls: List[str] = []

    async def handle_primary(request: web.Request) -> web.Response:
        calls.append("primary")
        return web.Response(status=503, text="busy")

    async def handle_fb(request: web.Request) -> web.Response:
        calls.append("fallback")
        body = await request.json()
        assert body["mode"] == "formal"
        return web.json_response({"translated_text": "ನಮಸ್ಕಾರ"})

    app = web.Application()
    app.router.add_post("/primary/translate", handle_primary)
    app.router.add_post("/fb/translate", handle_fb)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        tr = SarvamTranslator(
            api_key="key-1",
            target_lang="kn-IN",
            source_lang="en-IN",
            enabled=True,
            mode="modern-colloquial",
            base_url=f"http://127.0.0.1:{port}/primary",
            fallback={
                "api_key": "key-2",
                "mode": "formal",
                "base_url": f"http://127.0.0.1:{port}/fb",
            },
            allow_env_fallback=False,
        )
        out = await tr.to_target("Hello")
        assert calls == ["primary", "fallback"]
        assert out == "ನಮಸ್ಕಾರ"
        await tr.close()
    finally:
        await runner.cleanup()

