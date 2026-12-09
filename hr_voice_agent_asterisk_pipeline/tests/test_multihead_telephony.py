"""Unit tests for the 5 multi-head / multi-tenant telephony features."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from pipeline.outbound import OutboundSettings
from pipeline.voice_session import AsteriskDtmfCollector
from runtime.asterisk_sync import (
    render_extensions_tenants,
    render_pjsip_tenants,
    sync_asterisk_configs,
)
from runtime.call_hydrator import evaluate_call_gate
from runtime.hmac_auth import sign_hmac_header
from runtime.replica_store import ReplicaStore
from runtime.webhooks import WebhookDispatcher
from webcall.sync_routes import SyncRouteHandler


def _make_store(tmp_path: Path) -> ReplicaStore:
    return ReplicaStore(str(tmp_path / "replica.db"))


def test_per_tenant_webhook_urls_and_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _make_store(tmp_path)
    store.upsert_organization(
        "hr-org",
        {
            "status": "ACTIVE",
            "callbacks": {
                "callback_base_url": "https://hr.example.com",
                "hmac_secret": "hr-secret-123",
                "api_key": "hr-api-key",
            },
        },
    )
    store.upsert_organization(
        "ticket-org",
        {
            "status": "ACTIVE",
            "callbacks": {
                "call_completed_url": "https://tickets.example.com/hooks/done",
                "hmac_secret": "ticket-secret-456",
            },
        },
    )
    monkeypatch.setenv("CORE_CALLBACK_BASE_URL", "http://localhost:8080")
    wd = WebhookDispatcher(store=store)

    assert wd._resolve_url("call_completed_url", "/call-completed", tenant_key="hr-org") == (
        "https://hr.example.com/api/v1/webhooks/voice-agent/call-completed"
    )
    assert wd._resolve_url("call_completed_url", "/call-completed", tenant_key="ticket-org") == (
        "https://tickets.example.com/hooks/done"
    )
    assert wd._hmac_secret("hr-org") == "hr-secret-123"
    assert wd._hmac_secret("ticket-org") == "ticket-secret-456"
    assert wd._inbound_api_key("hr-org") == "hr-api-key"


@pytest.mark.asyncio
async def test_per_head_sync_auth_and_tenant_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _make_store(tmp_path)
    monkeypatch.setenv(
        "SYNC_HEAD_CREDENTIALS",
        json.dumps(
            {
                "hr-key": {"hmac_secret": "hr-hmac", "allowed_tenants": ["hr-*"]},
                "tkt-key": {"hmac_secret": "tkt-hmac", "allowed_tenants": ["ticket-*"]},
            }
        ),
    )

    from runtime.vector_store import TenantVectorStore

    vstore = TenantVectorStore(str(tmp_path / "vec.db"))
    app = web.Application()
    SyncRouteHandler(store=store, vector_store=vstore).register(app)

    async with TestClient(TestServer(app)) as client:
        body = json.dumps({"status": "ACTIVE", "phone_numbers_e164": ["+918031451001"]})
        # HR key syncing hr-acme -> 200
        resp_ok = await client.put(
            "/v1/sync/organizations/hr-acme",
            data=body,
            headers={
                "X-Service-Api-Key": "hr-key",
                "X-Webhook-Signature": sign_hmac_header("hr-hmac", body),
                "Content-Type": "application/json",
            },
        )
        assert resp_ok.status == 200

        # HR key trying to overwrite ticket-acme -> 403 TENANT_ACCESS_DENIED
        resp_denied = await client.put(
            "/v1/sync/organizations/ticket-acme",
            data=body,
            headers={
                "X-Service-Api-Key": "hr-key",
                "X-Webhook-Signature": sign_hmac_header("hr-hmac", body),
                "Content-Type": "application/json",
            },
        )
        assert resp_denied.status == 403
        err_json = await resp_denied.json()
        assert err_json["error_code"] == "TENANT_ACCESS_DENIED"


def test_non_did_routing_and_per_tenant_concurrency(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.upsert_organization(
        "ticket-org",
        {
            "status": "ACTIVE",
            "credits": {"available_minutes": 100},
            "telephony_config": {
                "max_concurrent_calls": 2,
                "max_calls_per_caller": 1,
                "webrtc_endpoint": {"endpointName": "webrtc-ticket", "extension": "201"},
                "inbound_sip_trunk": {"trunkName": "plivo-in-ticket"},
            },
        },
    )

    assert store.resolve_tenant_by_endpoint_or_exten(dialed_exten="201") == "ticket-org"
    assert store.resolve_tenant_by_endpoint_or_exten(channel_name="PJSIP/webrtc-ticket-000001") == "ticket-org"
    assert store.resolve_tenant_by_endpoint_or_exten(channel_name="PJSIP/plivo-in-ticket-000001") == "ticket-org"
    assert store.resolve_tenant_by_endpoint_or_exten(header_tenant="ticket-org") == "ticket-org"

    org = store.get_organization("ticket-org")
    assert org is not None
    ok, reason, _ = evaluate_call_gate(org, "+919876543210", active_tenant_calls=0, active_caller_calls=0)
    assert ok and reason == "OK"

    ok2, reason2, _ = evaluate_call_gate(org, "+919876543210", active_tenant_calls=2, active_caller_calls=0)
    assert not ok2 and reason2 == "CONCURRENCY_LIMIT_REACHED"

    ok3, reason3, _ = evaluate_call_gate(org, "+919876543210", active_tenant_calls=1, active_caller_calls=1)
    assert not ok3 and reason3 == "CALLER_CONCURRENCY_LIMIT_REACHED"


def test_dtmf_and_outbound_tenant_driven() -> None:
    collected: list[str] = []
    dtmf_6 = AsteriskDtmfCollector(on_id_complete=lambda c: collected.append(c), digit_length=6, enabled=True)
    for d in "123456":
        dtmf_6.on_digit(d)
    assert collected == ["123456"]

    disabled_collected: list[str] = []
    dtmf_off = AsteriskDtmfCollector(on_id_complete=lambda c: disabled_collected.append(c), digit_length=4, enabled=False)
    for d in "1234":
        dtmf_off.on_digit(d)
    assert disabled_collected == []

    org = {
        "telephony_config": {
            "outbound_trunk_endpoint": "ticket-outbound",
            "sip_caller_id": "+918031452002",
            "outbound_default_country_code": "1",
            "outbound_allowed_prefixes": ["1", "44"],
            "outbound_max_concurrent_calls": 5,
            "outbound_ring_timeout_seconds": 45,
            "outbound_dial_plus": True,
        }
    }
    s = OutboundSettings.for_tenant(org)
    assert s.trunk_endpoint == "ticket-outbound"
    assert s.caller_id == "918031452002"
    assert s.country_code == "1"
    assert s.allowed_prefixes == ("1", "44")
    assert s.max_calls == 5
    assert s.ring_timeout == 45
    assert s.dial_plus is True


def test_dynamic_asterisk_config_generation(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.upsert_organization(
        "ticket-org",
        {
            "status": "ACTIVE",
            "phone_numbers_e164": ["+918031452002"],
            "telephony_config": {
                "inbound_sip_trunk": {
                    "trunkName": "ticket-in",
                    "allowedIps": ["204.89.151.64/26"],
                    "allowedCodecs": ["ulaw", "alaw"],
                },
                "outbound_sip_trunk": {
                    "trunkName": "ticket-out",
                    "sipHost": "sip.tickets.example.com",
                    "sipPort": 5061,
                    "transport": "tls",
                },
                "webrtc_endpoint": {
                    "endpointName": "webrtc-ticket",
                    "extension": "201",
                    "username": "webrtc-ticket",
                    "password": "secret",
                },
            },
        },
    )

    pjsip_txt = render_pjsip_tenants(store)
    ext_txt = render_extensions_tenants(store)
    assert "[ticket-in]" in pjsip_txt
    assert "match=204.89.151.64/26" in pjsip_txt
    assert "[ticket-out]" in pjsip_txt
    assert "contact=sip:sip.tickets.example.com:5061;transport=tls" in pjsip_txt
    assert "[webrtc-ticket](webrtc-endpoint-template)" in pjsip_txt
    assert "exten => +918031452002,1,NoOp" in ext_txt
    assert "Stasis(hr_voicebot,ticket-org)" in ext_txt
    assert "exten => 201,1,NoOp" in ext_txt

    out_dir = tmp_path / "asterisk"
    out_dir.mkdir()
    res = sync_asterisk_configs(store, output_dir=str(out_dir), auto_reload=False)
    assert res["written"] is True
    assert (out_dir / "pjsip_tenants.conf").exists()
    assert (out_dir / "extensions_tenants.conf").exists()


def test_platform_asterisk_server_sync_overrides_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pipeline.server import AsteriskServer
    from webcall.server import WebCallServer

    store = _make_store(tmp_path)
    store.upsert_platform_config(
        {
            "version": 7,
            "asterisk_server": {
                "ari_url": "http://10.0.0.5:8088/ari",
                "ari_user": "custom_ari",
                "ari_password": "secret_ari",
                "ari_app_name": "neurodesk_voice",
                "stun_server": "stun.example.com:3478",
                "turn_enabled": True,
                "turn_server_url": "turn:115.99.235.223:3478",
                "turn_username": "hrbot",
                "turn_password": "TurnSecretPass2026",
            },
        }
    )
    store.upsert_organization(
        "hr-org",
        {"status": "ACTIVE", "phone_numbers_e164": ["+918031451001"]},
    )
    monkeypatch.setattr("runtime.replica_store.get_replica_store", lambda: store)

    srv = AsteriskServer()
    ari_cfg = srv._ari_config()
    assert ari_cfg["url"] == "http://10.0.0.5:8088/ari"
    assert ari_cfg["ws_url"] == "ws://10.0.0.5:8088/ari/events"
    assert ari_cfg["user"] == "custom_ari"
    assert ari_cfg["password"] == "secret_ari"
    assert ari_cfg["app_name"] == "neurodesk_voice"

    wc = WebCallServer(store=store)
    ice = wc._effective_ice_servers()
    assert ice[0] == {"urls": "stun:stun.example.com:3478"}
    assert ice[1] == {
        "urls": "turn:115.99.235.223:3478",
        "username": "hrbot",
        "credential": "TurnSecretPass2026",
    }

    out_dir = tmp_path / "ast2"
    out_dir.mkdir()
    sync_asterisk_configs(store, output_dir=str(out_dir), auto_reload=False)
    assert "Stasis(neurodesk_voice,hr-org)" in (out_dir / "extensions_tenants.conf").read_text(encoding="utf-8")

