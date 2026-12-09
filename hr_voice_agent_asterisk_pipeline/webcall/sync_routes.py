"""webcall/sync_routes.py - Push-Sync API & Health endpoints for core-platform-service."""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import uuid
from typing import Any, Callable, Dict, Optional, Tuple

from aiohttp import web

from runtime.asterisk_sync import sync_asterisk_configs
from runtime.crypto import sanitize_for_log
from runtime.hmac_auth import verify_sync_auth
from runtime.replica_store import ReplicaStore, get_replica_store
from runtime.vector_store import TenantVectorStore, get_vector_store

logger = logging.getLogger("webcall.sync")


def _err(status: int, code: str, message: str, correlation_id: Optional[str] = None) -> web.Response:
    return web.json_response(
        {
            "error_code": code,
            "message": message,
            "retryable": status in (408, 429, 500, 502, 503, 504),
            "correlation_id": correlation_id or str(uuid.uuid4()),
        },
        status=status,
    )


class SyncRouteHandler:
    """Handles /v1/health and HMAC-signed /v1/sync/* endpoints."""

    def __init__(
        self,
        store: Optional[ReplicaStore] = None,
        vector_store: Optional[TenantVectorStore] = None,
        asterisk_server: Optional[Any] = None,
        active_webcall_count_fn: Optional[Callable[[], int]] = None,
    ) -> None:
        self.store = store or get_replica_store()
        self.vector_store = vector_store or get_vector_store()
        self.asterisk_server = asterisk_server
        self.active_webcall_count_fn = active_webcall_count_fn

    def _outbound_api_key(self) -> str:
        return (
            os.getenv("VOICE_AGENT_OUTBOUND_API_KEY")
            or os.getenv("SYNC_SERVICE_API_KEY")
            or "voice-agent-sync-key-2026"
        ).strip()

    def _hmac_secret(self) -> str:
        return (
            os.getenv("VOICE_AGENT_HMAC_SECRET")
            or os.getenv("WEBHOOK_SIGNING_SECRET")
            or "voice-agent-hmac-shared-secret-2026"
        ).strip()

    def _head_credentials(self) -> Dict[str, Dict[str, Any]]:
        """Optional per-head credentials map: {api_key: {hmac_secret, allowed_tenants, head_id}}."""
        creds: Dict[str, Dict[str, Any]] = {}
        raw_env = os.getenv("SYNC_HEAD_CREDENTIALS", "").strip()
        if raw_env:
            try:
                parsed = json.loads(raw_env)
                if isinstance(parsed, dict):
                    for k, v in parsed.items():
                        if isinstance(v, dict):
                            creds[str(k).strip()] = v
            except Exception as exc:
                logger.warning("[SYNC] Invalid SYNC_HEAD_CREDENTIALS JSON: %s", exc)
        plat = self.store.get_platform_config() or {}
        plat_creds = plat.get("head_credentials")
        if isinstance(plat_creds, dict):
            for k, v in plat_creds.items():
                if isinstance(v, dict):
                    creds[str(k).strip()] = v
        return creds

    async def _verify_and_read(
        self,
        request: web.Request,
        tenant_key: Optional[str] = None,
    ) -> Tuple[Optional[bytes], Optional[web.Response]]:
        raw = await request.read()
        provided_key = request.headers.get("X-Service-Api-Key", "").strip()
        head_creds = self._head_credentials()

        expected_key = self._outbound_api_key()
        hmac_secret = self._hmac_secret()
        allowed_tenants: Optional[list[str]] = None

        if head_creds and provided_key in head_creds:
            entry = head_creds[provided_key]
            expected_key = provided_key
            hmac_secret = str(entry.get("hmac_secret") or hmac_secret).strip()
            raw_allowed = entry.get("allowed_tenants")
            if isinstance(raw_allowed, list):
                allowed_tenants = [str(p).strip().lower() for p in raw_allowed if str(p).strip()]

        ok, code, msg = verify_sync_auth(
            request.headers,
            raw,
            expected_api_key=expected_key,
            hmac_secret=hmac_secret,
        )
        if not ok:
            logger.warning("[SYNC_AUTH_REJECTED] path=%s reason=%s", request.path, code)
            return None, _err(403, code, msg)

        if tenant_key and allowed_tenants is not None:
            t_norm = tenant_key.strip().lower()
            if not any(fnmatch.fnmatchcase(t_norm, pat) for pat in allowed_tenants):
                logger.warning(
                    "[SYNC_TENANT_DENIED] path=%s tenant=%s allowed=%s",
                    request.path, t_norm, allowed_tenants,
                )
                return None, _err(403, "TENANT_ACCESS_DENIED", f"Head is not authorized for tenant '{t_norm}'")

        return raw, None

    def _check_idempotency(self, request: web.Request) -> Tuple[str, Optional[web.Response]]:
        idemp = request.headers.get("Idempotency-Key", "").strip()
        if idemp:
            cached = self.store.get_idempotent_response(idemp)
            if cached is not None:
                status_code, body = cached
                return idemp, web.json_response(body, status=status_code)
        return idemp, None

    def _reply_and_cache(self, idemp: str, status_code: int, body: Dict[str, Any]) -> web.Response:
        if idemp:
            self.store.save_idempotent_response(idemp, status_code, body)
        return web.json_response(body, status=status_code)

    async def health(self, request: web.Request) -> web.Response:
        srv = self.asterisk_server
        ari_connected = bool(getattr(srv, "ari_connected", False)) if srv else False
        audiosocket_connected = bool(getattr(srv, "_server", None) is not None) if srv else False
        ast_sessions = len(getattr(srv, "active_sessions", {}) or {}) if srv else 0
        web_sessions = self.active_webcall_count_fn() if self.active_webcall_count_fn else 0
        return web.json_response({
            "status": "UP",
            "asterisk_connected": ari_connected,
            "audiosocket_connected": audiosocket_connected,
            "vector_db_connected": self.vector_store.is_connected(),
            "synced_organizations": self.store.synced_organization_count(),
            "synced_documents": self.vector_store.document_count(),
            "active_sessions": max(ast_sessions, web_sessions),
        })

    async def sync_platform_config(self, request: web.Request) -> web.Response:
        raw, err_resp = await self._verify_and_read(request)
        if err_resp is not None or raw is None:
            return err_resp  # type: ignore[return-value]
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return _err(400, "INVALID_PAYLOAD", "Malformed JSON body")

        version = self.store.upsert_platform_config(payload)
        sync_asterisk_configs(self.store)
        if self.asterisk_server and hasattr(self.asterisk_server, "reload_ari_config"):
            self.asterisk_server.reload_ari_config()
        ast_cfg = payload.get("asterisk_server") if isinstance(payload.get("asterisk_server"), dict) else {}
        logger.info(
            "[SYNC] Platform config v%s synced: %s",
            version,
            json.dumps(sanitize_for_log(payload))[:240],
        )
        if ast_cfg:
            logger.info(
                "[SYNC] Asterisk Server config v%s: %s",
                version,
                json.dumps(sanitize_for_log(ast_cfg)),
            )
        return self._reply_and_cache(idemp, 200, {"status": "SYNCED", "version": version})

    async def sync_organization(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        raw, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None or raw is None:
            return err_resp  # type: ignore[return-value]
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return _err(400, "INVALID_PAYLOAD", "Malformed JSON body")

        self.store.upsert_organization(tenant_key, payload)
        sync_asterisk_configs(self.store)
        logger.info(
            "[SYNC] Organization '%s' synced (status=%s, phones=%s, goals=%d, actions=%d, tools=%d)",
            tenant_key,
            payload.get("status"),
            payload.get("phone_numbers_e164"),
            len(payload.get("goals") or []),
            len(payload.get("actions") or []),
            len(payload.get("tools") or []),
        )
        return self._reply_and_cache(
            idemp,
            200,
            {
                "status": "SYNCED",
                "tenant_key": tenant_key,
                "phone_numbers_mapped": len(payload.get("phone_numbers_e164") or []),
            },
        )

    async def delete_organization(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        _, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None:
            return err_resp
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        self.store.delete_organization(tenant_key)
        cleared = self.vector_store.delete_tenant(tenant_key)
        sync_asterisk_configs(self.store)
        logger.info("[SYNC] Purged organization '%s' (cleared_chunks=%d)", tenant_key, cleared)
        return self._reply_and_cache(idemp, 200, {"status": "PURGED", "tenant_key": tenant_key})

    async def patch_credits(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        raw, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None or raw is None:
            return err_resp  # type: ignore[return-value]
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return _err(400, "INVALID_PAYLOAD", "Malformed JSON body")

        if "available_minutes" not in payload:
            return _err(400, "INVALID_PAYLOAD", "available_minutes is required")
        avail = float(payload["available_minutes"])
        updated = self.store.update_credits(
            tenant_key,
            avail,
            payload.get("auto_recharge_enabled"),
        )
        if not updated:
            return _err(404, "TENANT_NOT_FOUND", f"Organization '{tenant_key}' is not synced")
        logger.info("[SYNC] Credits updated for '%s': available_minutes=%s", tenant_key, avail)
        return self._reply_and_cache(
            idemp,
            200,
            {"status": "UPDATED", "tenant_key": tenant_key, "available_minutes": avail},
        )

    async def upsert_document(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        doc_id = request.match_info["docId"].strip()
        raw, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None or raw is None:
            return err_resp  # type: ignore[return-value]
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return _err(400, "INVALID_PAYLOAD", "Malformed JSON body")

        plat = self.store.get_platform_config() or {}
        emb_cfg = plat.get("embedding_config")
        indexed_chunks = await self.vector_store.upsert_document(tenant_key, doc_id, payload, emb_cfg)
        logger.info("[SYNC] Indexed doc=%s tenant=%s chunks=%d", doc_id, tenant_key, indexed_chunks)
        return self._reply_and_cache(
            idemp,
            200,
            {
                "status": "INDEXED",
                "document_id": doc_id,
                "version": payload.get("version", 1),
                "indexed_chunks": indexed_chunks,
            },
        )

    async def delete_document(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        doc_id = request.match_info["docId"].strip()
        _, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None:
            return err_resp
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        deleted_chunks = self.vector_store.delete_document(tenant_key, doc_id)
        logger.info("[SYNC] Deleted doc=%s tenant=%s chunks=%d", doc_id, tenant_key, deleted_chunks)
        return self._reply_and_cache(
            idemp,
            200,
            {"status": "DELETED", "document_id": doc_id, "deleted_chunks": deleted_chunks},
        )

    async def reindex_tenant(self, request: web.Request) -> web.Response:
        tenant_key = request.match_info["tenantKey"].strip().lower()
        raw, err_resp = await self._verify_and_read(request, tenant_key=tenant_key)
        if err_resp is not None or raw is None:
            return err_resp  # type: ignore[return-value]
        idemp, cached = self._check_idempotency(request)
        if cached is not None:
            return cached
        cleared = self.vector_store.reindex_tenant(tenant_key)
        logger.info("[SYNC] Reindex prepared for tenant=%s cleared_chunks=%d", tenant_key, cleared)
        return self._reply_and_cache(idemp, 202, {"status": "REINDEX_READY", "cleared_chunks": cleared})

    def register(self, app: web.Application) -> None:
        app.router.add_get("/v1/health", self.health)
        app.router.add_put("/v1/sync/platform/config", self.sync_platform_config)
        app.router.add_put("/v1/sync/organizations/{tenantKey}", self.sync_organization)
        app.router.add_delete("/v1/sync/organizations/{tenantKey}", self.delete_organization)
        app.router.add_patch("/v1/sync/organizations/{tenantKey}/credits", self.patch_credits)
        app.router.add_put("/v1/sync/organizations/{tenantKey}/documents/{docId}", self.upsert_document)
        app.router.add_delete("/v1/sync/organizations/{tenantKey}/documents/{docId}", self.delete_document)
        app.router.add_post("/v1/sync/organizations/{tenantKey}/reindex", self.reindex_tenant)
