"""Comprehensive integration tests for headless multi-tenant runtime, sync API, WebRTC /v1/sessions, vector store, and webhooks."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiortc import RTCPeerConnection, RTCSessionDescription

from models.llm_selector import build_llm_from_config
from models.llm_types import ToolContext
from runtime.call_hydrator import evaluate_call_gate, hydrate_call_runtime
from runtime.crypto import decrypt_secrets, encrypt_secrets, sanitize_for_log
from runtime.hmac_auth import sign_hmac_header, verify_hmac_signature
from runtime.replica_store import ReplicaStore
from runtime.vector_store import TenantVectorStore
from runtime.webhooks import WebhookDispatcher
from webcall.settings import WebCallSettings
from webcall.server import WebCallServer


API_KEY_OUT = "test-outbound-sync-key"
API_KEY_IN = "test-inbound-webhook-key"
HMAC_SECRET = "test-hmac-shared-secret-2026"


@pytest.fixture(autouse=True)
def _env_setup(monkeypatch):
    monkeypatch.setenv("VOICE_AGENT_OUTBOUND_API_KEY", API_KEY_OUT)
    monkeypatch.setenv("VOICE_AGENT_INBOUND_API_KEY", API_KEY_IN)
    monkeypatch.setenv("VOICE_AGENT_HMAC_SECRET", HMAC_SECRET)
    monkeypatch.setenv("REPLICA_ENCRYPTION_KEY", "test-master-encryption-key-2026")
    monkeypatch.setenv("ALLOW_UNSYNCED_WEBCALL", "0")


def _signed_headers(body_dict: dict | str = "", idemp: str = ""):
    raw = body_dict if isinstance(body_dict, str) else json.dumps(body_dict)
    headers = {
        "Content-Type": "application/json",
        "X-Service-Api-Key": API_KEY_OUT,
        "X-Webhook-Signature": sign_hmac_header(HMAC_SECRET, raw),
    }
    if idemp:
        headers["Idempotency-Key"] = idemp
    return raw, headers


def test_crypto_and_log_sanitization():
    payload = {
        "llm_config": {"provider": "GEMINI", "api_key": "secret-gemini-123"},
        "recording_storage": {"access_key_id": "AKIA123", "secret_access_key": "sec456"},
    }
    enc = encrypt_secrets(payload)
    assert enc["llm_config"]["api_key"].startswith("enc:v1:")
    assert enc["recording_storage"]["secret_access_key"].startswith("enc:v1:")
    assert decrypt_secrets(enc) == payload

    sanitized = sanitize_for_log(payload)
    assert sanitized["llm_config"]["api_key"] == "***REDACTED***"
    assert sanitized["recording_storage"]["secret_access_key"] == "***REDACTED***"


def test_hmac_verification_and_replay_window():
    body = '{"hello":"world"}'
    sig = sign_hmac_header(HMAC_SECRET, body)
    assert verify_hmac_signature(HMAC_SECRET, sig, body) == (True, "OK")
    assert verify_hmac_signature(HMAC_SECRET, sig, '{"tampered":true}')[0] is False

    old_sig = sign_hmac_header(HMAC_SECRET, body, timestamp=int(time.time()) - 400)
    ok, reason = verify_hmac_signature(HMAC_SECRET, old_sig, body)
    assert not ok and reason == "EXPIRED_TIMESTAMP"


@pytest.mark.asyncio
async def test_sync_api_encryption_at_rest_and_vector_isolation(tmp_path: Path):
    store = ReplicaStore(tmp_path / "replica.db")
    vstore = TenantVectorStore(tmp_path / "vectors.db")
    server = WebCallServer(
        settings=WebCallSettings(allowed_origins=("http://localhost:5173",)),
        store=store,
        vector_store=vstore,
    )
    app = server.build_app()

    async with TestClient(TestServer(app)) as client:
        # 1. Health check
        resp = await client.get("/v1/health")
        assert resp.status == 200
        h = await resp.json()
        assert h["status"] == "UP" and h["vector_db_connected"] is True

        # 2. Reject invalid HMAC signature
        resp = await client.put(
            "/v1/sync/platform/config",
            data='{"version":1}',
            headers={"X-Service-Api-Key": API_KEY_OUT, "X-Webhook-Signature": "t=1,v1=bad"},
        )
        assert resp.status == 403

        # 3. Sync platform config (encrypted at rest in SQLite)
        plat_payload = {
            "version": 2,
            "llm_config": {"provider": "GEMINI", "model": "gemini-2.5-flash", "api_key": "gm-secret-xyz"},
            "embedding_config": {"provider": "OLLAMA", "model": "nomic-embed-text"},
            "voice_config": {
                "stt": {"provider": "DEEPGRAM", "model": "nova-3", "language": "en-IN", "api_key": "dg-secret"},
                "tts": {"provider": "DEEPGRAM", "model": "aura-2-thalia-en", "api_key": "dg-secret"},
            },
        }
        raw, hdrs = _signed_headers(plat_payload, idemp="plat-v2")
        resp = await client.put("/v1/sync/platform/config", data=raw, headers=hdrs)
        assert resp.status == 200
        assert (await resp.json()) == {"status": "SYNCED", "version": 2}

        # Verify raw DB never stores plaintext api_key
        conn = sqlite3.connect(str(tmp_path / "replica.db"))
        stored_json = conn.execute("SELECT payload_json FROM platform_config WHERE id = 1").fetchone()[0]
        conn.close()
        assert "gm-secret-xyz" not in stored_json
        assert "enc:v1:" in stored_json

        # 4. Sync two tenants + verify DID routing
        org_a = {
            "tenant_key": "eoxys",
            "name": "Eoxys Support",
            "status": "ACTIVE",
            "default_language": "en-IN",
            "phone_numbers_e164": ["+918031451001"],
            "credits": {"available_minutes": 12.5, "warn_before_cutoff_seconds": 30},
            "agent_config": {"greeting": "Welcome to Eoxys!", "system_instructions": "Be helpful."},
            "rag_config": {"top_k": 3, "similarity_threshold": 0.1, "visibility_scope": "PUBLIC_CUSTOMER"},
        }
        raw, hdrs = _signed_headers(org_a, idemp="org-eoxys-1")
        resp = await client.put("/v1/sync/organizations/eoxys", data=raw, headers=hdrs)
        assert resp.status == 200
        assert store.resolve_tenant_by_did("+918031451001") == "eoxys"

        org_b = {**org_a, "tenant_key": "other_co", "phone_numbers_e164": ["+919999999999"]}
        raw, hdrs = _signed_headers(org_b, idemp="org-other-1")
        resp = await client.put("/v1/sync/organizations/other_co", data=raw, headers=hdrs)
        assert resp.status == 200

        # 5. Patch credits
        raw, hdrs = _signed_headers({"available_minutes": 25.0, "auto_recharge_enabled": True}, idemp="cred-1")
        resp = await client.patch("/v1/sync/organizations/eoxys/credits", data=raw, headers=hdrs)
        assert resp.status == 200
        eoxys_org = store.get_organization("eoxys")
        assert eoxys_org is not None
        assert eoxys_org["credits"]["available_minutes"] == 25.0

        # 6. Index documents & test namespace isolation
        doc_a = {
            "document_id": "doc-1",
            "title": "Refund Policy",
            "visibility_scope": "PUBLIC_CUSTOMER",
            "content": "Eoxys provides full refunds within 14 business days for annual plans.",
        }
        raw, hdrs = _signed_headers(doc_a, idemp="doc-a-1")
        resp = await client.put("/v1/sync/organizations/eoxys/documents/doc-1", data=raw, headers=hdrs)
        assert resp.status == 200
        assert (await resp.json())["indexed_chunks"] >= 1

        doc_b = {
            "document_id": "doc-2",
            "title": "Secret OtherCo Policy",
            "visibility_scope": "PUBLIC_CUSTOMER",
            "content": "OtherCo secret pineapple code is 998877.",
        }
        raw, hdrs = _signed_headers(doc_b, idemp="doc-b-1")
        resp = await client.put("/v1/sync/organizations/other_co/documents/doc-2", data=raw, headers=hdrs)
        assert resp.status == 200

        hits_a = await vstore.search("eoxys", "pineapple secret code", top_k=5, similarity_threshold=0.0)
        assert all(h["document_id"] != "doc-2" for h in hits_a)
        hits_refund = await vstore.search("eoxys", "refund policy 14 days", top_k=3, similarity_threshold=0.1)
        assert len(hits_refund) >= 1 and hits_refund[0]["document_id"] == "doc-1"

        # 7. Delete org purges routes and vectors
        raw, hdrs = _signed_headers("", idemp="del-other")
        resp = await client.delete("/v1/sync/organizations/other_co", data=raw, headers=hdrs)
        assert resp.status == 200
        assert store.get_organization("other_co") is None
        assert vstore.document_count("other_co") == 0

    store.close()
    vstore.close()


@pytest.mark.asyncio
async def test_webrtc_sessions_start_offer_answer_and_hangup(tmp_path: Path):
    store = ReplicaStore(tmp_path / "replica.db")
    vstore = TenantVectorStore(tmp_path / "vectors.db")
    store.upsert_organization("eoxys", {
        "tenant_key": "eoxys",
        "status": "ACTIVE",
        "default_language": "en-IN",
        "credits": {"available_minutes": 10.0},
    })
    store.upsert_organization("paused_org", {
        "tenant_key": "paused_org",
        "status": "SUSPENDED",
        "credits": {"available_minutes": 10.0},
    })
    store.upsert_organization("broke_org", {
        "tenant_key": "broke_org",
        "status": "ACTIVE",
        "credits": {"available_minutes": 0.0},
    })

    server = WebCallServer(
        settings=WebCallSettings(allowed_origins=("http://localhost:5173",)),
        store=store,
        vector_store=vstore,
    )
    app = server.build_app()
    cors_headers = {"Origin": "http://localhost:5173"}

    async with TestClient(TestServer(app)) as client:
        # 1. Validation status codes
        r_404 = await client.post("/v1/sessions/start", json={"tenant_key": "missing"}, headers=cors_headers)
        assert r_404.status == 404
        assert r_404.headers.get("Access-Control-Allow-Origin") == "http://localhost:5173"
        assert (await r_404.json())["error_code"] == "TENANT_NOT_FOUND"

        r_403 = await client.post("/v1/sessions/start", json={"tenant_key": "paused_org"}, headers=cors_headers)
        assert r_403.status == 403 and (await r_403.json())["error_code"] == "TENANT_INACTIVE"

        r_402 = await client.post("/v1/sessions/start", json={"tenant_key": "broke_org"}, headers=cors_headers)
        assert r_402.status == 402 and (await r_402.json())["error_code"] == "INSUFFICIENT_CREDITS"

        # 2. Valid session start
        r_start = await client.post(
            "/v1/sessions/start",
            json={"tenant_key": "eoxys", "caller_name": "Test User", "preferred_language": "en-IN"},
            headers=cors_headers,
        )
        assert r_start.status == 201
        start_body = await r_start.json()
        ext_id = start_body["external_call_id"]
        assert start_body["transport"] == "WEBRTC_SDP"
        assert start_body["max_call_duration_seconds"] == 600

        # 3. Real aiortc SDP offer -> answer negotiation
        pc = RTCPeerConnection()
        pc.createDataChannel("control")
        pc.addTransceiver("audio", direction="sendrecv")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)

        r_offer = await client.post(
            f"/v1/sessions/{ext_id}/offer",
            json={"type": "offer", "sdp": pc.localDescription.sdp},
            headers=cors_headers,
        )
        assert r_offer.status == 200
        ans_body = await r_offer.json()
        assert ans_body["type"] == "answer"
        assert ("a=setup:active" in ans_body["sdp"]) or ("a=setup:passive" in ans_body["sdp"])
        assert "a=setup:actpass" not in ans_body["sdp"]

        # Browser side must accept remote answer SDP cleanly!
        await pc.setRemoteDescription(RTCSessionDescription(sdp=ans_body["sdp"], type=ans_body["type"]))

        # 4. Hangup
        r_hang = await client.post(f"/v1/sessions/{ext_id}/hangup", json={"external_call_id": ext_id}, headers=cors_headers)
        assert r_hang.status == 204
        await pc.close()

    store.close()
    vstore.close()


@pytest.mark.asyncio
async def test_dynamic_hydration_llm_tools_and_call_completed_webhook(tmp_path: Path):
    store = ReplicaStore(tmp_path / "replica.db")
    vstore = TenantVectorStore(tmp_path / "vectors.db")
    webhooks = WebhookDispatcher(store=store)

    store.upsert_platform_config({
        "version": 1,
        "llm_config": {"provider": "GEMINI", "model": "gemini-2.5-flash", "api_key": "fake-gemini-key-1234"},
        "callbacks": {"call_completed_url": "http://localhost:9999/api/v1/webhooks/voice-agent/call-completed"},
    })
    store.upsert_organization("acme", {
        "tenant_key": "acme",
        "name": "Acme Corp",
        "status": "ACTIVE",
        "credits": {"available_minutes": 10.0, "warn_before_cutoff_seconds": 30},
        "telephony_config": {"blocked_numbers": ["+919000011111"]},
        "routing_context": {
            "business_hours": {"timezone": "UTC", "schedule": [{"is_24x7": True}]},
            "after_hours_message": "Closed now.",
        },
        "agent_config": {"greeting": "Hi from Acme!", "system_instructions": "Assist Acme callers."},
        "goals": [
            {"id": "g_support", "name": "Support", "goal_type": "STANDARD", "trigger_phrases": ["ticket"], "enabled": True},
        ],
        "actions": [
            {
                "id": "a1",
                "goal_id": "g_support",
                "function_name": "create_support_ticket",
                "display_name": "Create Support Ticket",
                "parameters": {
                    "type": "object",
                    "properties": {"subject": {"type": "string"}},
                    "required": ["subject"],
                },
                "enabled": True,
                "data_source": {"source_type": "platform_action", "platform_action_type": "CREATE_TICKET"},
            }
        ],
        "tools": [
            {
                "tool_name": "refund_order",
                "description": "Issue a refund",
                "risk_level": "HIGH",
                "requires_otp_verification": True,
                "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
            }
        ],
    })

    org = store.get_organization("acme")
    assert org is not None
    assert evaluate_call_gate(org, "+919000011111")[0] is False
    assert evaluate_call_gate(org, "+919876543210")[0] is True

    # Test multi-provider LLM builder (GEMINI / OPENAI / GROK)
    for prov, key in (("GEMINI", "gm-key-123456"), ("OPENAI", "sk-key-123456"), ("GROK", "xai-key-123456")):
        _, choice = build_llm_from_config({"provider": prov, "api_key": key})
        assert choice.provider == prov.lower()

    rt = hydrate_call_runtime(
        store=store,
        vector_store=vstore,
        webhooks=webhooks,
        tenant_key="acme",
        caller_handle="Guest",
        channel_type="WEB_VOICE_CHAT",
        external_call_id="web_test_1",
    )
    assert rt.greeting == "Hi from Acme!"
    schemas = ToolContext(rt.tool_registry.tools).parse_function_tools("openai")
    names = {s["function"]["name"] for s in schemas}
    assert {"create_support_ticket", "refund_order", "end_call"}.issubset(names)

    # Mock /call-completed webhook and verify local remaining_minutes sync update
    with patch.object(
        webhooks,
        "_post_signed",
        new=AsyncMock(return_value=(200, {"status": "PROCESSED", "remaining_minutes": 8.5})),
    ):
        ok, body = await webhooks.dispatch_call_completed({
            "tenant_key": "acme",
            "external_call_id": "web_test_1",
            "timing": {"duration_seconds": 90, "billable_minutes": 1.5},
        })
        assert ok is True and body is not None and body["remaining_minutes"] == 8.5
        acme_org = store.get_organization("acme")
        assert acme_org is not None
        assert acme_org["credits"]["available_minutes"] == 8.5

    store.close()
    vstore.close()


def test_headless_mode_ignores_env_api_keys_and_prefers_synced_ui_config(tmp_path: Path, monkeypatch):
    from models.llm_selector import resolve_runtime_llm_choice
    from runtime.call_hydrator import resolve_voice_settings
    from services.translator import SarvamTranslator

    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "env-stale-groq-key-9999")
    monkeypatch.setenv("GEMINI_API_KEY", "env-stale-gemini-key-9999")
    monkeypatch.setenv("STT_API_KEY", "env-stale-stt-key-9999")
    monkeypatch.setenv("TTS_API_KEY", "env-stale-tts-key-9999")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "env-stale-dg-key-9999")
    monkeypatch.setenv("TRANSLATOR_API_KEY", "env-stale-trans-key-9999")

    store = ReplicaStore(tmp_path / "replica.db")
    vstore = TenantVectorStore(tmp_path / "vectors.db")
    webhooks = WebhookDispatcher(store=store)

    store.upsert_platform_config({
        "version": 4,
        "llm_config": {
            "provider": "GEMINI",
            "model": "gemini-2.5-flash",
            "api_key": "ui-synced-gemini-key-1234",
            "temperature": 0.45,
            "max_tokens": 700,
        },
        "voice_config": {
            "stt": {"provider": "DEEPGRAM", "model": "nova-3", "language": "en-IN", "api_key": "ui-dg-stt-key"},
            "tts": {"provider": "DEEPGRAM", "model": "aura-2-thalia-en", "api_key": "ui-dg-tts-key"},
        },
        "configured_providers": {
            "llm": [
                {"provider": "GEMINI", "model": "gemini-2.5-flash", "api_key": "ui-synced-gemini-key-1234", "is_active": True},
                {"provider": "GROQ", "model": "openai/gpt-oss-120b", "api_key": "ui-synced-groq-key-5678", "is_active": False},
            ],
            "stt": [{"provider": "SARVAM", "model": "saaras:v3", "api_key": "ui-sarvam-stt-key"}],
            "tts": [{"provider": "SARVAM", "model": "bulbul:v4-flash", "voice_id": "ritu_hi_customer", "api_key": "ui-sarvam-tts-key"}],
        },
    })
    store.upsert_organization("hotel", {
        "tenant_key": "hotel",
        "name": "Grand Hotel",
        "status": "ACTIVE",
        "default_language": "en-IN",
        "credits": {"available_minutes": 20.0},
    })

    # 1. Startup/FSM choice reads synced ReplicaStore (GEMINI), not env GROQ
    runtime_choice = resolve_runtime_llm_choice(store=store)
    assert runtime_choice.provider == "gemini"
    assert runtime_choice.api_key == "ui-synced-gemini-key-1234"
    assert runtime_choice.temperature == 0.45
    assert runtime_choice.max_tokens == 700

    # 2. English call uses UI Deepgram keys and never env Deepgram/Translator keys
    rt_en = hydrate_call_runtime(store, vstore, webhooks, "hotel", "Guest", "WEB_VOICE_CHAT", "web_1")
    assert rt_en.voice_settings["stt_api_key"] == "ui-dg-stt-key"
    assert rt_en.voice_settings["tts_api_key"] == "ui-dg-tts-key"
    assert rt_en.voice_settings["translator_api_key"] == "ui-sarvam-tts-key"
    assert rt_en.voice_settings["translator_enabled"] is False
    assert getattr(rt_en.llm.primary_llm, "api_key", None) == "ui-synced-gemini-key-1234"
    assert getattr(rt_en.llm.primary_llm, "max_tokens", None) == 700

    # 3. Indic call picks synced Sarvam key for translator instead of env TRANSLATOR_API_KEY
    vs_hi = resolve_voice_settings(store.get_platform_config(), store.get_organization("hotel"), preferred_language="hi-IN")
    assert vs_hi["stt_provider"] == "sarvam"
    assert vs_hi["stt_api_key"] == "ui-sarvam-stt-key"
    assert vs_hi["tts_api_key"] == "ui-sarvam-tts-key"
    assert vs_hi["translator_api_key"] == "ui-sarvam-tts-key"
    assert vs_hi["translator_enabled"] is True

    # 4. Translator & LLM builder ignore .env keys when headless
    tr = SarvamTranslator(api_key="", target_lang="hi-IN", enabled=False)
    assert tr.api_key is None
    _, missing_choice = build_llm_from_config({"provider": "OPENAI", "api_key": ""}, allow_env_fallback=False)
    assert missing_choice.provider == "ollama"

    store.close()
    vstore.close()
