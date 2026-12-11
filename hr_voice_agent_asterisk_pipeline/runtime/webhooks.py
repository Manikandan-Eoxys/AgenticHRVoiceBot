"""Signed outbound webhook dispatcher (live in-call callbacks + post-call /call-completed with DLQ)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Optional, Tuple

import aiohttp

from .crypto import sanitize_for_log
from .hmac_auth import sign_hmac_header
from .replica_store import ReplicaStore, get_replica_store

logger = logging.getLogger("runtime.webhooks")

RETRY_BACKOFF_SECONDS = (5, 30, 120, 600)
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class WebhookDispatcher:
    """Dispatches HMAC-SHA256 signed callbacks back to core-platform-service."""

    def __init__(self, store: Optional[ReplicaStore] = None) -> None:
        self.store = store or get_replica_store()
        self._dlq_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def _tenant_callbacks(self, tenant_key: Optional[str]) -> Dict[str, Any]:
        if not tenant_key:
            return {}
        org = self.store.get_organization(tenant_key) or {}
        cb = org.get("callbacks")
        if isinstance(cb, dict):
            return cb
        telephony = org.get("telephony_config") or {}
        cb2 = telephony.get("callbacks")
        return cb2 if isinstance(cb2, dict) else {}

    def _inbound_api_key(self, tenant_key: Optional[str] = None) -> str:
        t_cb = self._tenant_callbacks(tenant_key)
        t_key = t_cb.get("api_key") or t_cb.get("service_api_key")
        if isinstance(t_key, str) and t_key.strip():
            return t_key.strip()
        return (
            os.getenv("VOICE_AGENT_INBOUND_API_KEY")
            or os.getenv("SYNC_SERVICE_API_KEY")
            or "voice-agent-webhook-key-2026"
        ).strip()

    def _hmac_secret(self, tenant_key: Optional[str] = None) -> str:
        t_cb = self._tenant_callbacks(tenant_key)
        t_secret = t_cb.get("hmac_secret")
        if isinstance(t_secret, str) and t_secret.strip():
            return t_secret.strip()
        return (
            os.getenv("VOICE_AGENT_HMAC_SECRET")
            or os.getenv("WEBHOOK_SIGNING_SECRET")
            or "voice-agent-hmac-shared-secret-2026"
        ).strip()

    def _resolve_url(self, callback_key: str, default_path: str, tenant_key: Optional[str] = None) -> str:
        t_cb = self._tenant_callbacks(tenant_key)
        t_url = t_cb.get(callback_key)
        if t_url and isinstance(t_url, str) and t_url.strip():
            return t_url.strip()
        t_base = t_cb.get("callback_base_url") or t_cb.get("base_url")
        if t_base and isinstance(t_base, str) and t_base.strip():
            return f"{t_base.strip().rstrip('/')}/api/v1/webhooks/voice-agent{default_path}"

        plat = self.store.get_platform_config() or {}
        callbacks = plat.get("callbacks") or {}
        url = callbacks.get(callback_key)
        if url and isinstance(url, str) and url.strip():
            return url.strip()
        if callback_key == "session_events_url":
            for candidate in (
                t_cb.get("call_completed_url"),
                callbacks.get("call_completed_url"),
            ):
                if isinstance(candidate, str) and candidate.strip().endswith("/call-completed"):
                    return candidate.strip()[: -len("/call-completed")] + "/session-events"
        base = os.getenv("CORE_CALLBACK_BASE_URL", "http://localhost:8080").rstrip("/")
        return f"{base}/api/v1/webhooks/voice-agent{default_path}"

    async def _post_signed(
        self,
        url: str,
        payload: Dict[str, Any],
        idempotency_key: str,
        correlation_id: Optional[str] = None,
        timeout_sec: float = 5.0,
        max_attempts: int = 2,
        tenant_key: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        corr = correlation_id or str(uuid.uuid4())
        last_err: Optional[Exception] = None
        last_status = 0
        last_body: Dict[str, Any] = {}
        eff_tenant = tenant_key or payload.get("tenant_key")

        for attempt in range(1, max_attempts + 1):
            headers = {
                "Content-Type": "application/json",
                "X-Service-Api-Key": self._inbound_api_key(eff_tenant),
                "X-Webhook-Signature": sign_hmac_header(self._hmac_secret(eff_tenant), raw_body),
                "Idempotency-Key": idempotency_key,
                "X-Correlation-Id": corr,
            }
            try:
                timeout = aiohttp.ClientTimeout(total=timeout_sec)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, data=raw_body.encode("utf-8"), headers=headers) as resp:
                        last_status = resp.status
                        text = await resp.text()
                        try:
                            last_body = json.loads(text) if text else {}
                        except Exception:
                            last_body = {"raw": text}
                        if resp.status not in (502, 503) or attempt == max_attempts:
                            return resp.status, last_body
            except Exception as exc:
                last_err = exc
                if attempt == max_attempts:
                    raise
            await asyncio.sleep(0.25)

        if last_err:
            raise last_err
        return last_status, last_body

    # ── Live In-Call Callbacks (5s timeout, max 1 retry on 502/503) ──────────

    async def request_otp(
        self,
        tenant_key: str,
        external_call_id: str,
        channel_type: str,
        handle: str,
    ) -> Tuple[int, Dict[str, Any]]:
        url = self._resolve_url("otp_request_url", "/otp/request", tenant_key=tenant_key)
        payload = {
            "tenant_key": tenant_key,
            "external_call_id": external_call_id,
            "channel_type": channel_type,
            "handle": handle,
        }
        idemp = f"otp-req:{external_call_id}:{uuid.uuid4().hex[:8]}"
        return await self._post_signed(url, payload, idemp, timeout_sec=5.0, max_attempts=2)

    async def confirm_otp(
        self,
        tenant_key: str,
        external_call_id: str,
        channel_type: str,
        handle: str,
        otp_code: str,
    ) -> Tuple[int, Dict[str, Any]]:
        url = self._resolve_url("otp_confirm_url", "/otp/confirm", tenant_key=tenant_key)
        payload = {
            "tenant_key": tenant_key,
            "external_call_id": external_call_id,
            "channel_type": channel_type,
            "handle": handle,
            "otp_code": otp_code,
        }
        idemp = f"otp-cfm:{external_call_id}:{uuid.uuid4().hex[:8]}"
        return await self._post_signed(url, payload, idemp, timeout_sec=5.0, max_attempts=2)

    async def execute_tool(
        self,
        tenant_key: str,
        external_call_id: str,
        customer_id: Optional[str],
        tool_name: str,
        arguments: Dict[str, Any],
        idempotency_key: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        url = self._resolve_url("tool_execute_url", "/tool-execute", tenant_key=tenant_key)
        payload = {
            "tenant_key": tenant_key,
            "external_call_id": external_call_id,
            "customer_id": customer_id,
            "tool_name": tool_name,
            "arguments": arguments or {},
        }
        idemp = idempotency_key or f"tool:{external_call_id}:{tool_name}:{uuid.uuid4().hex[:8]}"
        return await self._post_signed(url, payload, idemp, timeout_sec=5.0, max_attempts=2)

    async def create_ticket(
        self,
        tenant_key: str,
        external_call_id: str,
        caller_handle: str,
        subject: str,
        description: str = "",
        category: str = "SUPPORT",
        priority: str = "MEDIUM",
        department_hint: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        url = self._resolve_url("tickets_url", "/tickets", tenant_key=tenant_key)
        payload: Dict[str, Any] = {
            "tenant_key": tenant_key,
            "external_call_id": external_call_id,
            "caller_handle": caller_handle,
            "subject": subject,
            "description": description,
            "category": category,
            "priority": (priority or "MEDIUM").upper(),
        }
        if department_hint:
            payload["department_hint"] = department_hint
        idemp = f"tkt:{external_call_id}:{uuid.uuid4().hex[:8]}"
        return await self._post_signed(url, payload, idemp, timeout_sec=5.0, max_attempts=2)

    async def dispatch_session_event(
        self,
        tenant_key: str,
        external_call_id: str,
        event_type: str,
        *,
        asterisk_channel_id: Optional[str] = None,
        asterisk_bridge_id: Optional[str] = None,
        trunk_name: Optional[str] = None,
        did_number_e164: Optional[str] = None,
        customer_phone_e164: Optional[str] = None,
        customer_name: Optional[str] = None,
        direction: Optional[str] = None,
        call_state: Optional[str] = None,
        voice_agent_instance_code: Optional[str] = None,
        occurred_at_utc: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        termination_reason: Optional[str] = None,
        recording_url: Optional[str] = None,
        summary: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Dispatch real-time Asterisk/session lifecycle event to /api/v1/webhooks/voice-agent/session-events."""
        from datetime import datetime, timezone

        t_key = str(tenant_key or "").strip().lower()
        if not t_key or not external_call_id:
            return False, None

        url = self._resolve_url("session_events_url", "/session-events", tenant_key=t_key)
        ts_utc = occurred_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        inst_code = voice_agent_instance_code or os.getenv("VOICE_AGENT_INSTANCE_CODE") or None

        payload: Dict[str, Any] = {
            "tenant_key": t_key,
            "external_call_id": external_call_id,
            "event_type": str(event_type).upper(),
            "occurred_at_utc": ts_utc,
        }
        optional_fields: Dict[str, Any] = {
            "asterisk_channel_id": asterisk_channel_id,
            "asterisk_bridge_id": asterisk_bridge_id,
            "trunk_name": trunk_name,
            "did_number_e164": did_number_e164,
            "customer_phone_e164": customer_phone_e164,
            "customer_name": customer_name,
            "direction": direction,
            "call_state": call_state,
            "voice_agent_instance_code": inst_code,
            "duration_seconds": duration_seconds,
            "termination_reason": termination_reason,
            "recording_url": recording_url,
            "summary": summary,
            "metadata": metadata,
        }
        for k, v in optional_fields.items():
            if v is not None:
                payload[k] = v

        idemp = idempotency_key or f"sevt:{t_key}:{external_call_id}:{payload['event_type']}:{uuid.uuid4().hex[:8]}"
        try:
            status, body = await self._post_signed(
                url,
                payload,
                idemp,
                timeout_sec=3.0,
                max_attempts=1,
                tenant_key=t_key,
            )
            if 200 <= status < 300:
                return True, body
            logger.debug("⚠️ [Webhook /session-events] event=%s call=%s status=%s", payload["event_type"], external_call_id, status)
            return False, body
        except Exception as exc:
            logger.debug("⚠️ [Webhook /session-events] event=%s call=%s err=%s", payload["event_type"], external_call_id, exc)
            return False, None

    # ── Merged Post-Call Webhook (5s -> 30s -> 2m -> 10m -> DLQ) ─────────────

    async def dispatch_call_completed(
        self,
        payload: Dict[str, Any],
        idempotency_key: Optional[str] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        ext_id = payload.get("external_call_id", "unknown")
        tenant_key = str(payload.get("tenant_key") or "").strip().lower()
        url = self._resolve_url("call_completed_url", "/call-completed", tenant_key=tenant_key or None)
        idemp = idempotency_key or f"call-end:{tenant_key}:{ext_id}"
        corr_id = str(uuid.uuid4())

        try:
            status, body = await self._post_signed(
                url,
                payload,
                idemp,
                correlation_id=corr_id,
                timeout_sec=10.0,
                max_attempts=1,
            )
            if 200 <= status < 300:
                if "remaining_minutes" in body and body["remaining_minutes"] is not None and tenant_key:
                    self.store.update_credits(tenant_key, float(body["remaining_minutes"]))
                logger.info(
                    "📤 [Webhook /call-completed] tenant=%s call=%s status=%s remaining=%s",
                    tenant_key,
                    ext_id,
                    status,
                    body.get("remaining_minutes"),
                )
                return True, body

            err = f"HTTP {status}: {json.dumps(sanitize_for_log(body))[:300]}"
            if status in RETRYABLE_STATUSES:
                self.store.enqueue_webhook_retry(
                    url=url,
                    payload=payload,
                    idempotency_key=idemp,
                    correlation_id=corr_id,
                    next_retry_at=time.time() + RETRY_BACKOFF_SECONDS[0],
                    retry_count=1,
                    last_error=err,
                )
                logger.warning("⚠️ [Webhook /call-completed] Retry queued for %s: %s", ext_id, err)
            else:
                logger.error("❌ [Webhook /call-completed] Non-retryable failure for %s: %s", ext_id, err)
            return False, body
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self.store.enqueue_webhook_retry(
                url=url,
                payload=payload,
                idempotency_key=idemp,
                correlation_id=corr_id,
                next_retry_at=time.time() + RETRY_BACKOFF_SECONDS[0],
                retry_count=1,
                last_error=err,
            )
            logger.warning("⚠️ [Webhook /call-completed] Network error, retry queued for %s: %s", ext_id, err)
            return False, None

    async def process_dlq_once(self) -> int:
        due = self.store.fetch_due_webhooks(limit=10)
        processed = 0
        for row in due:
            payload = json.loads(row["payload_json"])
            tenant_key = str(payload.get("tenant_key") or "").strip().lower()
            try:
                status, body = await self._post_signed(
                    row["url"],
                    payload,
                    row["idempotency_key"],
                    correlation_id=row["correlation_id"],
                    timeout_sec=10.0,
                    max_attempts=1,
                )
                if 200 <= status < 300:
                    if "remaining_minutes" in body and body["remaining_minutes"] is not None and tenant_key:
                        self.store.update_credits(tenant_key, float(body["remaining_minutes"]))
                    self.store.mark_webhook_completed(row["id"])
                    processed += 1
                    continue
                err = f"HTTP {status}: {str(body)[:300]}"
                retryable = status in RETRYABLE_STATUSES
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
                retryable = True

            next_retry = int(row["retry_count"]) + 1
            if not retryable or next_retry > len(RETRY_BACKOFF_SECONDS):
                self.store.update_webhook_failure(row["id"], next_retry, time.time(), "FAILED_DLQ", err)
                logger.error("❌ [Webhook DLQ] Event %s moved to FAILED_DLQ: %s", row["idempotency_key"], err)
            else:
                delay = RETRY_BACKOFF_SECONDS[next_retry - 1]
                self.store.update_webhook_failure(row["id"], next_retry, time.time() + delay, "PENDING", err)
        return processed

    def start_dlq_worker(self) -> None:
        if self._dlq_task and not self._dlq_task.done():
            return
        self._stop_event.clear()

        async def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    await self.process_dlq_once()
                except Exception as exc:
                    logger.debug("Webhook DLQ poll notice: %s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

        self._dlq_task = asyncio.create_task(_loop(), name="WebhookDLQWorker")

    async def stop_dlq_worker(self) -> None:
        self._stop_event.set()
        if self._dlq_task and not self._dlq_task.done():
            self._dlq_task.cancel()
            try:
                await self._dlq_task
            except asyncio.CancelledError:
                pass
            self._dlq_task = None


_DEFAULT_DISPATCHER: Optional[WebhookDispatcher] = None


def get_webhook_dispatcher() -> WebhookDispatcher:
    global _DEFAULT_DISPATCHER
    if _DEFAULT_DISPATCHER is None:
        _DEFAULT_DISPATCHER = WebhookDispatcher()
    return _DEFAULT_DISPATCHER
