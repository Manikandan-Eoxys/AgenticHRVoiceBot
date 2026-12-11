"""
hr_voice_agent/asterisk/server.py

Asterisk ARI + AudioSocket Telephony Daemon
===========================================
Entry point for Asterisk-based telephony mode in AgenticVoiceBot.
Manages:
  1. AudioSocket TCP Server for bidirectional audio transport.
  2. Asterisk ARI WebSocket connection for Stasis call control.
  3. ExternalMedia channel provisioning and Mixing Bridge lifecycle.
  4. Multiple concurrent incoming calls with completely isolated voice sessions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import sys
import uuid
import time
from typing import Dict, Any, Optional

import aiohttp
from dotenv import load_dotenv

from config import (
    AST_BRIDGE_HOST,
    AST_BRIDGE_ADVERTISE_HOST,
    AST_BRIDGE_PORT,
    AST_SAMPLE_RATE,
    ARI_URL,
    ARI_WS_URL,
    ARI_USER,
    ARI_PASSWORD,
    ARI_APP_NAME,
)
from controllers.agentVoiceController import prewarm_worker_resources
from controllers.global_monitor_fsm import start_global_monitor
from security.call_blocklist import is_number_blocked
from services.monitoring_handler import install_monitoring_handler
from audio.audiosocket import (
    read_packet,
    HEADER_SIZE,
    TYPE_UUID,
)
from pipeline.transfer import TransferManager
from pipeline.voice_session import AsteriskVoiceSession

logger = logging.getLogger("asterisk.server")
_INITIAL_ARI_URL = ARI_URL


class AsteriskServer:
    """
    Main Asterisk Telephony Daemon coordinating ARI Stasis events and AudioSocket media.
    """

    def __init__(self) -> None:
        self.auth = aiohttp.BasicAuth(ARI_USER, ARI_PASSWORD)
        self.active_sessions: Dict[str, AsteriskVoiceSession] = {}   # channel_id -> session
        self.active_bridges: Dict[str, str] = {}                     # channel_id -> bridge_id
        self.pending_call_uuids: Dict[str, str] = {}                 # call_uuid -> channel_id
        self.pending_channels: Dict[str, str] = {}                   # channel_id -> call_uuid
        self.channel_callers: Dict[str, str] = {}                    # channel_id -> caller_num
        self.outbound_calls: Dict[str, Dict[str, Any]] = {}          # channel_id -> outbound call info (see pipeline/outbound.py)
        self.web_bridges: Dict[str, Any] = {}                        # web-call uuid -> WebCallBridge (browser leg)
        self.web_call_metadata: Dict[str, Dict[str, Any]] = {}       # web-call uuid -> synced tenant/session metadata
        self.sip_call_metadata: Dict[str, Dict[str, Any]] = {}       # channel_id -> synced tenant/gate metadata
        self.relay_calls: Dict[str, Any] = {}                        # relay uuid -> RelayEntry (coordinator leg of a web call)
        self.external_channels: Dict[str, str] = {}                  # caller channel_id -> AudioSocket (externalMedia) channel id
        self.transfers = TransferManager(self)                       # coordinator hand-off (pipeline/transfer.py)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self._ari_ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._server: Optional[asyncio.Server] = None
        self.ari_connected: bool = False
        self._running = True

    def _ari_config(self) -> Dict[str, str]:
        """Resolve ARI settings from synced platform_config.asterisk_server, falling back to env."""
        ast_cfg: Dict[str, Any] = {}
        try:
            from runtime.replica_store import get_replica_store
            plat = get_replica_store().get_platform_config() or {}
            raw = plat.get("asterisk_server")
            if isinstance(raw, dict):
                ast_cfg = raw
        except Exception:
            pass

        if ARI_URL != _INITIAL_ARI_URL:
            ari_url = ARI_URL.strip().rstrip("/")
        else:
            ari_url = str(ast_cfg.get("ari_url") or ARI_URL).strip().rstrip("/")
        if ari_url.startswith("https://"):
            default_ws = "wss://" + ari_url[len("https://"):] + "/events"
        elif ari_url.startswith("http://"):
            default_ws = "ws://" + ari_url[len("http://"):] + "/events"
        else:
            default_ws = ARI_WS_URL
        ari_ws_url = str(ast_cfg.get("ari_ws_url") or (default_ws if ast_cfg.get("ari_url") else ARI_WS_URL)).strip()
        ari_user = str(ast_cfg.get("ari_user") or ARI_USER).strip()
        ari_password = str(ast_cfg.get("ari_password") or ARI_PASSWORD).strip()
        ari_app = str(ast_cfg.get("ari_app_name") or ARI_APP_NAME).strip() or ARI_APP_NAME
        return {
            "url": ari_url,
            "ws_url": ari_ws_url,
            "user": ari_user,
            "password": ari_password,
            "app_name": ari_app,
        }

    def _ari_url(self) -> str:
        return self._ari_config()["url"]

    def _ari_app_name(self) -> str:
        return self._ari_config()["app_name"]

    def reload_ari_config(self) -> None:
        """Refresh ARI credentials and force WebSocket reconnect after platform config sync."""
        cfg = self._ari_config()
        self.auth = aiohttp.BasicAuth(cfg["user"], cfg["password"])
        ws = self._ari_ws
        if ws is not None and not ws.closed:
            try:
                asyncio.ensure_future(ws.close())
            except Exception:
                pass
        sess = self.http_session
        if sess is not None and not sess.closed:
            try:
                asyncio.ensure_future(sess.close())
            except Exception:
                pass
        logger.info("🔄 [ARI] Reloaded ARI config from platform sync (url=%s, app=%s)", cfg["url"], cfg["app_name"])

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Ensures an active aiohttp.ClientSession exists with ARI credentials."""
        if self.http_session is None or self.http_session.closed:
            cfg = self._ari_config()
            self.auth = aiohttp.BasicAuth(cfg["user"], cfg["password"])
            self.http_session = aiohttp.ClientSession(auth=self.auth)
        return self.http_session

    async def start(self) -> None:
        """Starts the AudioSocket TCP server and (optionally) ARI WebSocket listener."""
        logger.info(f"🚀 Initializing Asterisk Telephony Daemon (App: {self._ari_app_name()})...")
        ari_enabled = os.getenv("ARI_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")

        # Start Global Monitor FSM thread & background scheduler
        start_global_monitor()
        try:
            prewarm_worker_resources(None)
        except Exception:
            logger.exception("Worker prewarm completed with warnings (continuing).")

        self.http_session = await self._get_http_session()

        # 1. Start AudioSocket TCP server
        self._server = await asyncio.start_server(
            self._handle_audiosocket_client,
            AST_BRIDGE_HOST,
            AST_BRIDGE_PORT,
        )
        addrs = ", ".join(str(s.getsockname()) for s in self._server.sockets)
        logger.info(f"🌐 [AudioSocket] TCP server listening on {addrs} (Advertised: {AST_BRIDGE_ADVERTISE_HOST}:{AST_BRIDGE_PORT})")

        # 2. Run AudioSocket server (and ARI WebSocket listener if enabled)
        if ari_enabled:
            await asyncio.gather(
                self._server.serve_forever(),
                self._ari_event_loop(),
            )
        else:
            logger.info("☎️ [ARI] Disabled (ARI_ENABLED=0) — running AudioSocket + WebRTC mode.")
            await self._server.serve_forever()

    async def _ari_event_loop(self) -> None:
        """Connects to Asterisk ARI WebSocket and handles incoming call events."""
        while self._running:
            cfg = self._ari_config()
            ws_url = f"{cfg['ws_url']}?app={cfg['app_name']}"
            try:
                http_session = await self._get_http_session()
                logger.info(f"🔌 Connecting to Asterisk ARI WebSocket: {ws_url}")
                async with http_session.ws_connect(ws_url) as ws:
                    self._ari_ws = ws
                    self.ari_connected = True
                    logger.info(f"✅ Connected to Asterisk ARI Stasis Application '{cfg['app_name']}'")
                    async for msg in ws:
                        if not self._running:
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            event = json.loads(msg.data)
                            event_type = event.get("type")
                            logger.debug(f"📩 ARI Event: {event_type}")
                            asyncio.create_task(self._handle_ari_event(event))
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            logger.warning("⚠️ ARI WebSocket connection closed. Reconnecting in 3s...")
                            break
            except Exception as e:
                logger.warning(f"⚠️ ARI connection error: {e}. Retrying in 4 seconds...")
            finally:
                self._ari_ws = None
                self.ari_connected = False
            await asyncio.sleep(4)

    async def _handle_ari_event(self, event: Dict[str, Any]) -> None:
        """Dispatches ARI events: StasisStart, StasisEnd, ChannelDtmfReceived."""
        event_type = event.get("type")

        if event_type == "StasisStart":
            channel = event.get("channel", {})
            channel_id = channel.get("id")
            channel_name = channel.get("name", "")
            caller_num = channel.get("caller", {}).get("number", "unknown")

            # Ignore internal channels created by Python itself
            if "AudioSocket" in channel_name or "UnicastRTP" in channel_name or channel.get("dialplan", {}).get("app_data") == "externalMedia":
                return

            # Coordinator leg of a transfer just answered: join it to the caller's bridge.
            if await self.transfers.on_stasis_start(channel_id):
                return

            # Outbound call placed by pipeline/outbound.py: the callee just answered.
            outbound = self.outbound_calls.get(channel_id)
            if outbound is not None:
                outbound["status"] = "answered"
                callee = outbound["to_number"]
                logger.info(f"📞 [ARI] Outbound call answered by {callee} on channel {channel_id}")
                if outbound.get("tenant_key"):
                    self.sip_call_metadata[channel_id] = {
                        "tenant_key": outbound["tenant_key"],
                        "external_call_id": f"sip_{channel_id}",
                        "caller_handle": callee,
                        "channel_type": "TELEPHONE_CALL",
                        "direction": "OUTBOUND",
                    }
                    self._emit_session_event(
                        channel_id,
                        "CHANNEL_CREATED",
                        call_state="UP",
                        direction="OUTBOUND",
                    )
                self.channel_callers[channel_id] = callee
                await self._setup_incoming_call(channel_id, callee, answer=False)
                return

            dialed_exten = str(channel.get("dialplan", {}).get("exten") or "").strip()
            logger.info(f"📞 [ARI] Incoming call on channel {channel_id} from '{caller_num}' (exten='{dialed_exten}')")

            # Check static security blocklist before answering
            if is_number_blocked(caller_num):
                logger.warning(f"🚫 [CALL REJECTED] Caller '{caller_num}' is blocked. Hanging up channel {channel_id}.")
                await self._hangup_channel(channel_id)
                return

            # Multi-tenant DID / endpoint / SIP-header -> tenant_key resolution & gate check
            from runtime.replica_store import get_replica_store
            from runtime.call_hydrator import evaluate_call_gate

            store = get_replica_store()
            tenant_key = await self._resolve_tenant_for_channel(
                channel_id=channel_id,
                channel_name=channel_name,
                dialed_exten=dialed_exten,
                event=event,
                store=store,
            )
            if tenant_key:
                org = store.get_organization(tenant_key)
                if org:
                    active_tenant_calls, active_caller_calls = self._count_active_tenant_calls(
                        tenant_key, caller_num
                    )
                    allowed, reason, reject_msg = evaluate_call_gate(
                        org,
                        caller_num,
                        active_tenant_calls=active_tenant_calls,
                        active_caller_calls=active_caller_calls,
                    )
                    if not allowed and reason != "AFTER_HOURS_DISCONNECT":
                        logger.warning(
                            "🚫 [ARI Tenant Gate] Rejected channel %s (tenant=%s, reason=%s)",
                            channel_id, tenant_key, reason,
                        )
                        ari_reason = "busy" if reason in ("CONCURRENCY_LIMIT_REACHED", "CALLER_CONCURRENCY_LIMIT_REACHED") else ""
                        await self._hangup_channel(channel_id, reason=reason, ari_reason=ari_reason)
                        return
                    sip_meta: Dict[str, Any] = {
                        "tenant_key": tenant_key,
                        "external_call_id": f"sip_{channel_id}",
                        "caller_handle": caller_num,
                        "channel_type": "TELEPHONE_CALL",
                    }
                    if not allowed and reason == "AFTER_HOURS_DISCONNECT":
                        sip_meta["after_hours_message"] = reject_msg
                    self.sip_call_metadata[channel_id] = sip_meta
                    self._emit_session_event(
                        channel_id,
                        "CHANNEL_CREATED",
                        call_state="RINGING",
                        direction="INBOUND",
                        did_number_e164=dialed_exten or None,
                        trunk_name=channel_name.split("/")[1].split("-")[0] if "/" in channel_name else None,
                    )

            self.channel_callers[channel_id] = caller_num
            await self._setup_incoming_call(channel_id, caller_num)

        elif event_type == "ChannelDestroyed":
            channel_id = event.get("channel", {}).get("id")
            logger.info(f"🔕 [ARI] Channel destroyed: {channel_id} cause={event.get('cause')} ({event.get('cause_txt', '')})"
                        if self._is_call_leg(channel_id) else f"[ARI] Channel destroyed: {channel_id}")
            await self.transfers.on_channel_destroyed(channel_id, event.get("cause_txt", ""), event.get("cause"))
            rec = self.outbound_calls.get(channel_id)
            if rec is not None and rec.get("status") == "dialing":
                logger.info(f"📵 [Outbound] {rec.get('to_number')} did not answer: {event.get('cause_txt', 'unknown')}")
                self.outbound_calls.pop(channel_id, None)

        elif event_type == "ChannelHangupRequest":
            channel_id = event.get("channel", {}).get("id")
            if self._is_call_leg(channel_id):
                logger.info(f"🔔 [ARI] Hangup requested on {channel_id} cause={event.get('cause')} soft={event.get('soft')}")
            if channel_id:
                self._emit_session_event(channel_id, "CHANNEL_HANGUP")

        elif event_type == "ChannelStateChange":
            channel_id = event.get("channel", {}).get("id")
            if channel_id in self.transfers.pending or channel_id in self.transfers.by_coord:
                logger.info(f"📟 [ARI] Coordinator channel {channel_id} state -> {event.get('channel', {}).get('state')}")

        elif event_type == "StasisEnd":
            channel_id = event.get("channel", {}).get("id")
            logger.info(f"📴 [ARI] Call ended / left Stasis: Channel {channel_id}")
            await self.transfers.on_stasis_end(channel_id)    # a transferred call: end the other leg + bridge
            await self._cleanup_call(channel_id)

        elif event_type == "ChannelDtmfReceived":
            channel_id = event.get("channel", {}).get("id")
            digit = event.get("digit")
            session = self.active_sessions.get(channel_id) if channel_id else None
            if session and digit is not None:
                session.on_dtmf_digit(str(digit))
            if channel_id and digit is not None:
                self._emit_session_event(channel_id, "DTMF_RECEIVED", metadata={"digit": str(digit)})

    async def _setup_incoming_call(self, channel_id: str, caller_num: str, answer: bool = True) -> None:
        """Answers channel (inbound only), creates externalMedia channel pointing to AudioSocket, and mixes them."""
        try:
            http_session = await self._get_http_session()

            # 1. Answer channel (an outbound call is already answered when it enters Stasis)
            if answer:
                ans_url = f"{self._ari_url()}/channels/{channel_id}/answer"
                async with http_session.post(ans_url) as resp:
                    if resp.status not in (200, 204):
                        logger.error(f"Failed to answer channel {channel_id}: {resp.status}")
                        await self._cleanup_call(channel_id)
                        return
                self._emit_session_event(channel_id, "ANSWERED", call_state="UP")

            # 2. Register standard RFC 4122 UUID (required by Asterisk res_audiosocket)
            call_uuid = str(uuid.uuid4())
            self.pending_call_uuids[call_uuid] = channel_id
            self.pending_channels[channel_id] = call_uuid

            # 3. Create externalMedia channel in Asterisk pointing to Python AudioSocket TCP port
            ext_url = f"{self._ari_url()}/channels/externalMedia"
            payload = {
                "app": self._ari_app_name(),
                "external_host": f"{AST_BRIDGE_ADVERTISE_HOST}:{AST_BRIDGE_PORT}",
                "format": "slin",  # 8000 Hz 16-bit linear PCM
                "encapsulation": "audiosocket",
                "transport": "tcp",
                "connection_type": "client",
                "data": call_uuid,
            }
            logger.info(f"🛠️ Creating Asterisk externalMedia channel for UUID: {call_uuid}")
            async with http_session.post(ext_url, json=payload) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    logger.error(f"Failed to create externalMedia channel: {resp.status} - {body}")
                    await self._cleanup_call(channel_id)
                    return
                ext_chan = await resp.json()
                ext_channel_id = ext_chan.get("id")
                self.external_channels[channel_id] = ext_channel_id

            # 4. Create Mixing Bridge
            bridge_url = f"{self._ari_url()}/bridges"
            bridge_payload = {"type": "mixing", "name": f"bridge_{call_uuid}"}
            async with http_session.post(bridge_url, json=bridge_payload) as resp:
                if resp.status not in (200, 201):
                    logger.error(f"Failed to create bridge: {resp.status}")
                    await self._cleanup_call(channel_id)
                    return
                bridge = await resp.json()
                bridge_id = bridge.get("id")
                self.active_bridges[channel_id] = bridge_id

            # 5. Add caller and externalMedia to bridge
            add_url = f"{self._ari_url()}/bridges/{bridge_id}/addChannel"
            params = {"channel": f"{channel_id},{ext_channel_id}"}
            async with http_session.post(add_url, params=params) as resp:
                if resp.status in (200, 204):
                    logger.info(f"✅ [ARI Bridge {bridge_id}] Caller {channel_id} ↔ AudioSocket {ext_channel_id} bridged successfully.")
                    self._emit_session_event(
                        channel_id,
                        "BRIDGED",
                        call_state="BRIDGED",
                        asterisk_bridge_id=bridge_id,
                    )
                else:
                    logger.error(f"Failed to bridge channels: {resp.status}")
                    await self._cleanup_call(channel_id)

        except Exception as e:
            logger.error(f"❌ Error setting up call {channel_id}: {e}", exc_info=True)
            await self._cleanup_call(channel_id)

    async def _handle_audiosocket_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Handles TCP connection from Asterisk externalMedia."""
        peer = writer.get_extra_info("peername")
        logger.info(f"🔌 AudioSocket client connected from {peer}")

        channel_id: Optional[str] = None
        try:
            # 1. Read first packet (expected TYPE_UUID = 0x01)
            msg_type, payload = await read_packet(reader)
            call_uuid = ""
            if msg_type == TYPE_UUID and payload:
                if len(payload) == 16:
                    try:
                        call_uuid = str(uuid.UUID(bytes=payload))
                    except Exception:
                        call_uuid = payload.hex()
                else:
                    call_uuid = payload.decode("utf-8", errors="ignore").strip()

            if not call_uuid:
                call_uuid = next(iter(self.pending_call_uuids.keys()), str(uuid.uuid4()))

            logger.info(f"🆔 AudioSocket Handshake OK — Call UUID: {call_uuid}")

            # Coordinator leg of a WEB-call transfer: hand this connection to the browser bridge instead of the AI.
            relay = self.relay_calls.pop(call_uuid, None)
            if relay is not None:
                logger.info("🔀 [Transfer] Asterisk connected the coordinator audio for a web call")
                if not relay.connected.done():
                    relay.connected.set_result((reader, writer))
                await relay.closed.wait()
                try:
                    writer.close()
                except Exception:
                    pass
                return

            channel_id = self.pending_call_uuids.pop(call_uuid, call_uuid)
            self.pending_channels.pop(channel_id, None)
            caller_num = self.channel_callers.get(channel_id, "unknown")

            # 2. Instantiate and launch isolated voice session for this call
            http_session = await self._get_http_session()
            outbound = self.outbound_calls.get(channel_id)     # None for inbound phone calls and web calls
            web_meta = self.web_call_metadata.pop(call_uuid, None)
            sip_meta = self.sip_call_metadata.pop(channel_id, None)
            call_meta = web_meta or sip_meta or (dict(outbound) if outbound else None)
            session = AsteriskVoiceSession(
                call_uuid=call_uuid,
                channel_id=channel_id,
                caller_id=caller_num,
                reader=reader,
                writer=writer,
                sample_rate=AST_SAMPLE_RATE,
                ari_client_session=http_session,
                call_type=outbound["call_type"] if outbound else "inbound",
                call_metadata=call_meta,
                transfer_handler=lambda target, session=None, _cid=channel_id: self.transfers.transfer(_cid, target, session=session),
            )
            self.active_sessions[channel_id] = session
            await session.start()

        except Exception as e:
            logger.error(f"❌ AudioSocket client handler error: {e}", exc_info=True)
            if channel_id:
                await self._cleanup_call(channel_id)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _cleanup_call(self, channel_id: str) -> None:
        """Destroys ARI bridge and active session."""
        if self.transfers.is_transferred(channel_id):
            # The AI session ended after handing the caller to the coordinator. The bridge and the caller's
            # channel must stay alive until one of the two people hangs up (see TransferManager.end).
            self.active_sessions.pop(channel_id, None)
            return

        # Do not clean up caller bridge if this channel is an external media channel of a transferred call
        for caller, ext in list(self.external_channels.items()):
            if ext == channel_id and self.transfers.is_transferred(caller):
                self.external_channels.pop(caller, None)
                return

        self.external_channels.pop(channel_id, None)
        bridge_id = self.active_bridges.pop(channel_id, None)
        if bridge_id:
            try:
                http_session = await self._get_http_session()
                del_url = f"{self._ari_url()}/bridges/{bridge_id}"
                async with http_session.delete(del_url) as resp:
                    logger.info(f"🧹 Destroyed ARI bridge {bridge_id}: {resp.status}")
            except Exception as e:
                logger.debug(f"Bridge cleanup notice: {e}")

        session = self.active_sessions.pop(channel_id, None)
        if session:
            await session.hangup()

        self._emit_session_event(channel_id, "CALL_ENDED", call_state="ENDED")
        self.sip_call_metadata.pop(channel_id, None)
        self.channel_callers.pop(channel_id, None)
        self.outbound_calls.pop(channel_id, None)
        pending_uuid = self.pending_channels.pop(channel_id, None)
        if pending_uuid:
            self.pending_call_uuids.pop(pending_uuid, None)

    def _emit_session_event(
        self,
        channel_id: str,
        event_type: str,
        *,
        call_state: Optional[str] = None,
        direction: Optional[str] = None,
        asterisk_bridge_id: Optional[str] = None,
        trunk_name: Optional[str] = None,
        did_number_e164: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        termination_reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Fire-and-forget dispatch of real-time Asterisk session lifecycle event."""
        meta = self.sip_call_metadata.get(channel_id)
        if not meta:
            return
        tenant_key = str(meta.get("tenant_key") or "").strip().lower()
        ext_call_id = str(meta.get("external_call_id") or f"sip_{channel_id}").strip()
        if not tenant_key:
            return
        from runtime.webhooks import get_webhook_dispatcher

        coro = get_webhook_dispatcher().dispatch_session_event(
            tenant_key=tenant_key,
            external_call_id=ext_call_id,
            event_type=event_type,
            asterisk_channel_id=channel_id,
            asterisk_bridge_id=asterisk_bridge_id or self.active_bridges.get(channel_id),
            trunk_name=trunk_name,
            did_number_e164=did_number_e164,
            customer_phone_e164=str(meta.get("caller_handle") or "").strip() or None,
            customer_name=str(meta.get("caller_name") or "").strip() or None,
            direction=direction or str(meta.get("direction") or "INBOUND"),
            call_state=call_state,
            duration_seconds=duration_seconds,
            termination_reason=termination_reason,
            metadata=metadata,
        )
        try:
            asyncio.create_task(coro)
        except RuntimeError:
            pass

    def _is_call_leg(self, channel_id: Optional[str]) -> bool:
        t = self.transfers
        return bool(channel_id) and (channel_id in self.active_sessions or channel_id in self.active_bridges
                                     or channel_id in t.pending or channel_id in t.by_coord or channel_id in t.active)

    async def _get_channel_var(self, channel_id: str, var_name: str) -> str:
        try:
            http_session = await self._get_http_session()
            url = f"{self._ari_url()}/channels/{channel_id}/variable"
            async with http_session.get(url, params={"variable": var_name}) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return str(data.get("value") or "").strip()
        except Exception:
            pass
        return ""

    async def _resolve_tenant_for_channel(
        self,
        channel_id: str,
        channel_name: str,
        dialed_exten: str,
        event: Dict[str, Any],
        store: Any,
    ) -> Optional[str]:
        # 1. Stasis args (e.g. Stasis(hr_voicebot,hr-org))
        args = event.get("args") or []
        for arg in args:
            val = str(arg or "").strip()
            if val.startswith("tenant="):
                val = val.split("=", 1)[1].strip()
            if val and store.get_organization(val):
                return val.lower()

        # 2. DID lookup
        tenant_key = store.resolve_tenant_by_did(dialed_exten)
        if tenant_key:
            return tenant_key

        # 3. SIP Header (X-Tenant-Key) or channel variable (TENANT_KEY)
        header_tenant = await self._get_channel_var(channel_id, "TENANT_KEY")
        if not header_tenant:
            header_tenant = await self._get_channel_var(channel_id, "PJSIP_HEADER(read,X-Tenant-Key)")

        # 4. Endpoint / Extension / Header fallback
        return store.resolve_tenant_by_endpoint_or_exten(
            channel_name=channel_name,
            dialed_exten=dialed_exten,
            header_tenant=header_tenant,
        )

    def _count_active_tenant_calls(self, tenant_key: str, caller_num: str) -> tuple[int, int]:
        t_norm = tenant_key.strip().lower()
        c_norm = (caller_num or "").strip().lower()
        total = 0
        per_caller = 0
        for meta in list(self.sip_call_metadata.values()) + list(self.web_call_metadata.values()):
            if str(meta.get("tenant_key") or "").strip().lower() == t_norm:
                total += 1
                if c_norm and str(meta.get("caller_handle") or "").strip().lower() == c_norm:
                    per_caller += 1
        return total, per_caller

    async def _hangup_channel(self, channel_id: str, reason: str = "", ari_reason: str = "") -> None:
        logger.info(f"✂️ [ARI] We hang up channel {channel_id}" + (f" - {reason}" if reason else ""))
        try:
            http_session = await self._get_http_session()
            del_url = f"{self._ari_url()}/channels/{channel_id}"
            params = {"reason": ari_reason} if ari_reason else None
            await http_session.delete(del_url, params=params)
        except Exception:
            pass

    async def close(self) -> None:
        """Closes HTTP session and AudioSocket server cleanly."""
        self._running = False
        for chan_id, session in list(self.active_sessions.items()):
            try:
                await session.hangup()
            except Exception:
                pass
        self.active_sessions.clear()

        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
            self.http_session = None


def run_asterisk_server() -> None:
    """Entry point function to run the Asterisk server."""
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s %(name)s - %(message)s",
        force=True,
    )
    server = AsteriskServer()
    try:
        asyncio.run(server.start())
    except KeyboardInterrupt:
        logger.info("Asterisk server stopped by user.")


if __name__ == "__main__":
    run_asterisk_server()
