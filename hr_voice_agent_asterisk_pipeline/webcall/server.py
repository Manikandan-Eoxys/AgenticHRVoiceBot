"""webcall/server.py - HTTP/HTTPS WebRTC + Push-Sync front door.

Multi-tenant WebRTC SDP endpoints (consumed by ai-agentic-voice-bot frontend-web):
  POST /v1/sessions/start
  POST /v1/sessions/{externalCallId}/offer
  POST /v1/sessions/{externalCallId}/hangup

Push-Sync & Health endpoints (consumed by core-platform-service):
  GET  /v1/health
  PUT/DELETE/PATCH/POST /v1/sync/...

Legacy demo endpoints (retained for standalone testing):
  GET  /, /healthz, /static/...
  GET  /api/webcall/config
  POST /api/webcall/offer, /api/webcall/hangup
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import ssl
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import jwt
from aiohttp import web
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription

from runtime.replica_store import ReplicaStore, get_replica_store
from runtime.vector_store import TenantVectorStore, get_vector_store
from .audio_io import InboundConverter, OutboundAudioTrack
from .bridge import WebCallBridge
from .settings import WebCallSettings
from .sync_routes import SyncRouteHandler

logger = logging.getLogger("webcall.server")

DEFAULT_ICE_SERVERS = ({"urls": "stun:stun.l.google.com:19302"},)
PENDING_SESSION_TTL_SECONDS = 300


def _err(status: int, code: str, message: Optional[str] = None, correlation_id: Optional[str] = None) -> web.Response:
    body: Dict[str, Any] = {
        "error": code,
        "error_code": code,
        "retryable": status in (408, 429, 500, 502, 503, 504),
        "correlation_id": correlation_id or str(uuid.uuid4()),
    }
    if message:
        body["message"] = message
    return web.json_response(body, status=status)


@dataclass
class PendingSession:
    external_call_id: str
    tenant_key: str
    caller_name: str
    preferred_language: str
    max_call_duration_seconds: int
    ip: str
    expires_at: float
    caller_claims: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ActiveCall:
    call_id: str
    ip: str
    pc: RTCPeerConnection
    bridge: WebCallBridge
    inbound: Any = None
    channel: Any = None
    task: Optional[asyncio.Task] = None
    ended: bool = False


class WebCallServer:
    def __init__(
        self,
        settings: Optional[WebCallSettings] = None,
        asterisk_server: Optional[object] = None,
        store: Optional[ReplicaStore] = None,
        vector_store: Optional[TenantVectorStore] = None,
    ) -> None:
        self.settings = settings or WebCallSettings.from_env()
        self.asterisk_server = asterisk_server
        self.store = store or get_replica_store()
        self.vector_store = vector_store or get_vector_store()
        self.calls: Dict[str, ActiveCall] = {}
        self.pending_sessions: Dict[str, PendingSession] = {}
        self._offers: Dict[str, deque] = defaultdict(deque)
        self._runner: Optional[web.AppRunner] = None
        self._stop = asyncio.Event()

    def _effective_ice_servers(self) -> tuple:
        plat = self.store.get_platform_config() or {}
        ast_cfg = plat.get("asterisk_server") if isinstance(plat.get("asterisk_server"), dict) else {}
        if ast_cfg:
            servers = []
            stun = str(ast_cfg.get("stun_server") or "").strip()
            if stun:
                servers.append({"urls": stun if stun.startswith("stun:") else f"stun:{stun}"})
            if ast_cfg.get("turn_enabled") and ast_cfg.get("turn_server_url"):
                turn_entry: Dict[str, Any] = {"urls": str(ast_cfg["turn_server_url"]).strip()}
                if ast_cfg.get("turn_username"):
                    turn_entry["username"] = str(ast_cfg["turn_username"]).strip()
                if ast_cfg.get("turn_password"):
                    turn_entry["credential"] = str(ast_cfg["turn_password"]).strip()
                servers.append(turn_entry)
            if servers:
                return tuple(servers)
        return self.settings.ice_servers or DEFAULT_ICE_SERVERS

    # ── lifecycle ────────────────────────────────────────────────────────────
    def build_app(self) -> web.Application:
        s = self.settings

        @web.middleware
        async def cors(request: web.Request, handler):
            origin = request.headers.get("Origin", "")
            allow_origin = ""
            if origin and ("*" in s.allowed_origins or origin in s.allowed_origins):
                allow_origin = origin

            resp = web.Response(status=204) if request.method == "OPTIONS" else await handler(request)
            if allow_origin:
                resp.headers.update({
                    "Access-Control-Allow-Origin": allow_origin,
                    "Access-Control-Allow-Credentials": "true",
                    "Vary": "Origin",
                    "Access-Control-Allow-Headers": (
                        "Content-Type, Authorization, X-Service-Api-Key, "
                        "X-Webhook-Signature, Idempotency-Key, X-Correlation-Id"
                    ),
                    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                })
            return resp

        app = web.Application(middlewares=[cors], client_max_size=1024 * 1024)
        app.router.add_get("/", self._index)
        app.router.add_get("/healthz", self._health)
        app.router.add_get("/api/webcall/config", self._config)
        app.router.add_post("/api/webcall/offer", self._offer_legacy)
        app.router.add_post("/api/webcall/hangup", self._hangup_legacy)

        # Multi-tenant WebRTC SDP signaling (/v1/sessions/*)
        app.router.add_post("/v1/sessions/start", self._start_session)
        app.router.add_post("/v1/sessions/{externalCallId}/offer", self._offer_session)
        app.router.add_post("/v1/sessions/{externalCallId}/hangup", self._hangup_session)

        # Push-Sync & Health routes (/v1/health, /v1/sync/*)
        sync_handler = SyncRouteHandler(
            store=self.store,
            vector_store=self.vector_store,
            asterisk_server=self.asterisk_server,
            active_webcall_count_fn=lambda: len(self.calls),
        )
        sync_handler.register(app)

        if s.static_dir.exists():
            app.router.add_static("/static", s.static_dir)
        return app

    async def start(self) -> None:
        s = self.settings
        ssl_ctx = None
        if s.cert_file and s.key_file and os.path.exists(s.cert_file) and os.path.exists(s.key_file):
            ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ssl_ctx.load_cert_chain(s.cert_file, s.key_file)
        try:
            self._runner = web.AppRunner(self.build_app())
            await self._runner.setup()
            await web.TCPSite(self._runner, s.host, s.port, ssl_context=ssl_ctx).start()
        except Exception:
            logger.exception("❌ [WebCall] could not start on %s:%s", s.host, s.port)
            return
        logger.info(
            "🌐 [WebCall] %s://%s:%s  max %s calls x %ss  → AudioSocket %s:%s (CORS: %s)",
            "https" if ssl_ctx else "http",
            s.host,
            s.port,
            s.max_calls,
            s.max_seconds,
            s.audiosocket_host,
            s.audiosocket_port,
            ", ".join(s.allowed_origins),
        )
        await self._stop.wait()

    async def stop(self) -> None:
        self.pending_sessions.clear()
        for call in list(self.calls.values()):
            await self._finish(call, "server_shutdown")
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
        self._stop.set()

    # ── Helpers ──────────────────────────────────────────────────────────────
    async def _index(self, request: web.Request) -> web.StreamResponse:
        index_path = self.settings.static_dir / "index.html"
        if not index_path.exists():
            return web.json_response({"service": "voice-agent", "status": "UP"})
        return web.FileResponse(index_path, headers={"Cache-Control": "no-store"})

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "activeCalls": len(self.calls)})

    async def _config(self, request: web.Request) -> web.Response:
        s = self.settings
        return web.json_response({
            "iceServers": list(self._effective_ice_servers()),
            "maxSeconds": s.max_seconds,
            "activeCalls": len(self.calls),
            "maxCalls": s.max_calls,
        })

    def _client_ip(self, request: web.Request) -> str:
        if self.settings.trust_proxy:
            fwd = request.headers.get("X-Forwarded-For", "")
            if fwd:
                return fwd.split(",")[0].strip()
        return request.remote or "unknown"

    def _allow_offer(self, ip: str) -> bool:
        now, window = time.monotonic(), self._offers[ip]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.settings.offers_per_minute:
            return False
        window.append(now)
        return True

    def _prune_pending(self) -> None:
        now = time.monotonic()
        expired = [cid for cid, p in self.pending_sessions.items() if p.expires_at <= now]
        for cid in expired:
            self.pending_sessions.pop(cid, None)

    def _verify_caller_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token:
            return {}
        secret = (os.getenv("CALLER_JWT_SECRET") or os.getenv("JWT_SIGNING_SECRET") or "").strip()
        if not secret:
            return {}
        try:
            return jwt.decode(token, secret, algorithms=["HS256", "HS384", "HS512"])
        except Exception as exc:
            logger.warning("Rejected invalid caller_token: %s", exc)
            return None

    # ── Multi-Tenant /v1/sessions/* Endpoints ────────────────────────────────
    async def _start_session(self, request: web.Request) -> web.Response:
        s, ip = self.settings, self._client_ip(request)
        self._prune_pending()

        if not self._allow_offer(ip):
            return _err(429, "RATE_LIMITED", "Too many session attempts. Please wait a minute and try again.")
        if len(self.calls) >= s.max_calls:
            return _err(503, "BUSY", "All voice lines are currently busy. Please try again shortly.")
        if sum(1 for c in self.calls.values() if c.ip == ip) >= s.per_ip_max:
            return _err(429, "RATE_LIMITED", "You already have active calls at the concurrency limit.")

        try:
            body = await request.json()
        except Exception:
            return _err(400, "INVALID_PAYLOAD", "Malformed JSON body.")

        tenant_key = str(body.get("tenant_key") or "").strip().lower()
        if not tenant_key:
            return _err(400, "INVALID_PAYLOAD", "tenant_key is required.")

        caller_token = body.get("caller_token")
        claims = self._verify_caller_token(caller_token)
        if claims is None:
            return _err(401, "INVALID_CALLER_TOKEN", "Invalid or expired caller_token.")

        org = self.store.get_organization(tenant_key)
        allow_unsynced = os.getenv("ALLOW_UNSYNCED_WEBCALL", "0").strip().lower() in ("1", "true", "yes")
        if org is None:
            if not allow_unsynced:
                return _err(404, "TENANT_NOT_FOUND", f"Organization '{tenant_key}' is not provisioned on voice-agent.")
            avail_minutes = float(s.max_seconds) / 60.0
            default_lang = "en-IN"
            max_concurrent = s.max_calls
        else:
            status = str(org.get("status") or "ACTIVE").upper()
            if status != "ACTIVE":
                return _err(403, "TENANT_INACTIVE", f"Voice support is currently {status.lower()} for this organization.")
            credits = org.get("credits") or {}
            avail_minutes = float(credits.get("available_minutes") or 0.0)
            if avail_minutes <= 0.0:
                return _err(402, "INSUFFICIENT_CREDITS", "Voice support minutes are exhausted for this organization.")
            default_lang = str(org.get("default_language") or "en-IN")
            telephony = org.get("telephony_config") or {}
            max_concurrent = int(telephony.get("max_concurrent_calls") or s.max_calls)

        tenant_active = sum(
            1 for c in self.calls.values()
            if c.bridge.session_metadata.get("tenant_key") == tenant_key
        )
        if tenant_active >= max_concurrent:
            return _err(503, "BUSY", "Organization concurrent call limit reached.")

        caller_name = str(body.get("caller_name") or "Web Visitor").strip() or "Web Visitor"
        preferred_lang = str(body.get("preferred_language") or default_lang or "en-IN").strip()
        max_duration = min(s.max_seconds, max(15, int(avail_minutes * 60)))
        ext_call_id = f"web_{uuid.uuid4().hex[:12]}"

        self.pending_sessions[ext_call_id] = PendingSession(
            external_call_id=ext_call_id,
            tenant_key=tenant_key,
            caller_name=caller_name,
            preferred_language=preferred_lang,
            max_call_duration_seconds=max_duration,
            ip=ip,
            expires_at=time.monotonic() + PENDING_SESSION_TTL_SECONDS,
            caller_claims=claims,
        )
        ice_servers = list(self._effective_ice_servers())
        logger.info("🆕 [WebCall %s] started session for tenant=%s lang=%s max=%ss", ext_call_id, tenant_key, preferred_lang, max_duration)
        return web.json_response(
            {
                "external_call_id": ext_call_id,
                "transport": "WEBRTC_SDP",
                "ice_servers": ice_servers,
                "max_call_duration_seconds": max_duration,
                "expires_in_seconds": PENDING_SESSION_TTL_SECONDS,
            },
            status=201,
        )

    async def _offer_session(self, request: web.Request) -> web.Response:
        self._prune_pending()
        ext_call_id = request.match_info["externalCallId"].strip()
        pending = self.pending_sessions.pop(ext_call_id, None)
        if pending is None:
            return _err(404, "SESSION_NOT_FOUND", "Unknown or expired voice session.")

        try:
            body = await request.json()
            if body.get("type") != "offer":
                raise ValueError("not an offer")
            offer = RTCSessionDescription(sdp=str(body["sdp"]), type="offer")
        except Exception:
            return _err(400, "BAD_OFFER", "Invalid SDP offer payload.")

        meta = {
            "tenant_key": pending.tenant_key,
            "external_call_id": ext_call_id,
            "caller_name": pending.caller_name,
            "caller_handle": pending.caller_name,
            "preferred_language": pending.preferred_language,
            "channel_type": "WEB_VOICE_CHAT",
            "max_call_duration_seconds": pending.max_call_duration_seconds,
            "caller_claims": pending.caller_claims,
        }
        call, err_resp = await self._negotiate_webrtc_call(
            call_id=ext_call_id,
            ip=pending.ip,
            caller_label=pending.caller_name,
            offer=offer,
            session_metadata=meta,
            max_seconds=pending.max_call_duration_seconds,
        )
        if err_resp is not None or call is None:
            return err_resp  # type: ignore[return-value]

        return web.json_response({
            "external_call_id": ext_call_id,
            "type": call.pc.localDescription.type,
            "sdp": call.pc.localDescription.sdp,
        })

    async def _hangup_session(self, request: web.Request) -> web.Response:
        ext_call_id = request.match_info["externalCallId"].strip()
        self.pending_sessions.pop(ext_call_id, None)
        call = self.calls.get(ext_call_id)
        if call is not None:
            await self._finish(call, "browser_hangup")
        return web.Response(status=204)

    # ── Legacy /api/webcall/* Endpoints ──────────────────────────────────────
    async def _offer_legacy(self, request: web.Request) -> web.Response:
        s, ip = self.settings, self._client_ip(request)
        if not self._allow_offer(ip):
            return _err(429, "rate_limited")
        if len(self.calls) >= s.max_calls:
            return _err(503, "busy")
        if sum(c.ip == ip for c in self.calls.values()) >= s.per_ip_max:
            return _err(429, "too_many_calls")
        try:
            body = await request.json()
            if body.get("type") != "offer":
                raise ValueError("not an offer")
            offer = RTCSessionDescription(sdp=str(body["sdp"]), type="offer")
        except Exception:
            return _err(400, "bad_offer")

        call_id = secrets.token_urlsafe(9)
        call, err_resp = await self._negotiate_webrtc_call(
            call_id=call_id,
            ip=ip,
            caller_label=f"web-{call_id[:6]}",
            offer=offer,
            session_metadata=None,
            max_seconds=s.max_seconds,
        )
        if err_resp is not None or call is None:
            return err_resp  # type: ignore[return-value]
        return web.json_response({
            "type": call.pc.localDescription.type,
            "sdp": call.pc.localDescription.sdp,
            "callId": call_id,
        })

    async def _hangup_legacy(self, request: web.Request) -> web.Response:
        try:
            call = self.calls.get(json.loads(await request.text()).get("callId", ""))
        except Exception:
            call = None
        if call is not None:
            await self._finish(call, "browser_hangup")
        return web.Response(status=204)

    # ── Shared WebRTC Negotiation & Plumbing ─────────────────────────────────
    async def _negotiate_webrtc_call(
        self,
        call_id: str,
        ip: str,
        caller_label: str,
        offer: RTCSessionDescription,
        session_metadata: Optional[Dict[str, Any]],
        max_seconds: int,
    ) -> tuple[Optional[ActiveCall], Optional[web.Response]]:
        s = self.settings
        ice_servers = [RTCIceServer(**i) for i in self._effective_ice_servers()]
        pc = RTCPeerConnection(RTCConfiguration(iceServers=ice_servers))
        bridge = WebCallBridge(
            call_id,
            caller_label,
            s,
            self.asterisk_server,
            session_metadata=session_metadata,
            max_seconds=max_seconds,
        )
        call = self.calls[call_id] = ActiveCall(call_id, ip, pc, bridge)
        self._wire(call)
        try:
            await pc.setRemoteDescription(offer)
            await pc.setLocalDescription(await pc.createAnswer())
        except Exception:
            logger.exception("❌ [WebCall %s] negotiation failed", call_id)
            await self._finish(call, "negotiation_failed")
            return None, _err(400, "negotiation_failed", "WebRTC SDP negotiation failed.")

        asyncio.get_running_loop().call_later(
            s.connect_timeout,
            lambda: pc.connectionState != "connected" and asyncio.ensure_future(self._finish(call, "connect_timeout")),
        )
        logger.info("📲 [WebCall %s] offer accepted from %s", call_id, ip)
        return call, None

    def _wire(self, call: ActiveCall) -> None:
        pc = call.pc

        @pc.on("track")
        def on_track(track):
            if track.kind != "audio" or call.inbound is not None:
                return
            call.inbound = track
            pc.addTrack(OutboundAudioTrack(call.bridge.outbound))
            self._maybe_start(call)

        @pc.on("datachannel")
        def on_datachannel(channel):
            call.channel = channel

            @channel.on("message")
            def on_message(message):
                try:
                    call.bridge.send_digit(json.loads(message).get("digit"))
                except Exception:
                    pass

        @pc.on("connectionstatechange")
        async def on_state():
            state = pc.connectionState
            if state == "connected":
                self._maybe_start(call)
            elif state in ("failed", "closed"):
                await self._finish(call, f"peer_{state}")
            elif state == "disconnected":
                asyncio.get_running_loop().call_later(
                    10,
                    lambda: pc.connectionState == "disconnected"
                    and asyncio.ensure_future(self._finish(call, "peer_disconnected")),
                )

    def _maybe_start(self, call: ActiveCall) -> None:
        if call.task or call.inbound is None or call.pc.connectionState != "connected":
            return
        converter = InboundConverter()

        async def read_pcm() -> bytes:
            while True:
                data = converter.convert(await call.inbound.recv())
                if data:
                    return data

        async def run() -> None:
            await self._finish(call, await call.bridge.run(read_pcm))

        call.task = asyncio.create_task(run(), name=f"webcall-{call.call_id}")
        self._notify(call, "call_started")

    def _notify(self, call: ActiveCall, event: str, reason: Optional[str] = None) -> None:
        ch = call.channel
        if ch is not None and ch.readyState == "open":
            ch.send(json.dumps({"type": "event", "event": event, "reason": reason}))

    async def _finish(self, call: ActiveCall, reason: str) -> None:
        if call.ended:
            return
        call.ended = True
        self.calls.pop(call.call_id, None)
        logger.info("📴 [WebCall %s] ended (%s)", call.call_id, reason)
        self._notify(call, "call_ended", reason)
        await asyncio.sleep(0.15)
        await call.bridge.close(reason)
        if call.task is not None and call.task is not asyncio.current_task():
            call.task.cancel()
        try:
            await asyncio.wait_for(call.pc.close(), timeout=3)
        except Exception:
            pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s")
    try:
        asyncio.run(WebCallServer().start())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
