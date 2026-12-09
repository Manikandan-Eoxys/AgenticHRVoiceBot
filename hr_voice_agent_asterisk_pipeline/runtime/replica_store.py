"""Encrypted SQLite replica store + <1ms in-memory cache for synced platform & tenant state."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .crypto import decrypt_secrets, encrypt_secrets

logger = logging.getLogger("runtime.replica_store")

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "voice_agent_replica.db"


def normalize_phone_e164(phone: Optional[str]) -> str:
    """Normalize phone numbers for consistent DID -> tenant lookup."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return raw.lower()
    return f"+{digits}" if raw.startswith("+") or len(digits) >= 10 else digits


class ReplicaStore:
    """
    Thread-safe local replica of push-synced platform config, organizations,
    phone DID routes, sync idempotency keys, and webhook DLQ.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        resolved = Path(db_path or os.getenv("REPLICA_DB_PATH") or os.getenv("REPLICA_DB_URL") or DEFAULT_DB_PATH)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = resolved
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

        # Hot in-memory caches (decrypted)
        self._platform_config: Optional[Dict[str, Any]] = None
        self._orgs: Dict[str, Dict[str, Any]] = {}
        self._did_to_tenant: Dict[str, str] = {}
        self._load_cache()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS platform_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS organizations (
                    tenant_key TEXT PRIMARY KEY,
                    organization_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    available_minutes REAL NOT NULL DEFAULT 0.0,
                    auto_recharge_enabled INTEGER NOT NULL DEFAULT 0,
                    warn_before_cutoff_seconds INTEGER NOT NULL DEFAULT 30,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS phone_routes (
                    phone_e164 TEXT PRIMARY KEY,
                    tenant_key TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_phone_routes_tenant ON phone_routes(tenant_key);
                CREATE TABLE IF NOT EXISTS sync_idempotency (
                    idemp_key TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS webhook_dlq (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    last_error TEXT,
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def _load_cache(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute("SELECT payload_json FROM platform_config WHERE id = 1").fetchone()
            if row:
                try:
                    self._platform_config = decrypt_secrets(json.loads(row["payload_json"]))
                except Exception as exc:
                    logger.error("Failed to decrypt cached platform_config: %s", exc)
                    self._platform_config = None

            self._orgs.clear()
            for o in cur.execute("SELECT tenant_key, payload_json FROM organizations").fetchall():
                try:
                    self._orgs[o["tenant_key"]] = decrypt_secrets(json.loads(o["payload_json"]))
                except Exception as exc:
                    logger.error("Failed to decrypt org '%s': %s", o["tenant_key"], exc)

            self._did_to_tenant.clear()
            for pr in cur.execute("SELECT phone_e164, tenant_key FROM phone_routes").fetchall():
                self._did_to_tenant[pr["phone_e164"]] = pr["tenant_key"]

    # ── Idempotency ──────────────────────────────────────────────────────────

    def get_idempotent_response(self, idemp_key: str) -> Optional[Tuple[int, Dict[str, Any]]]:
        if not idemp_key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT status_code, response_json FROM sync_idempotency WHERE idemp_key = ?",
                (idemp_key,),
            ).fetchone()
            if not row:
                return None
            return int(row["status_code"]), json.loads(row["response_json"])

    def save_idempotent_response(self, idemp_key: str, status_code: int, response: Dict[str, Any]) -> None:
        if not idemp_key:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sync_idempotency (idemp_key, status_code, response_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (idemp_key, int(status_code), json.dumps(response), time.time()),
            )
            self._conn.commit()

    # ── Platform Config ──────────────────────────────────────────────────────

    def upsert_platform_config(self, payload: Dict[str, Any]) -> int:
        version = int(payload.get("version") or 1)
        encrypted_json = json.dumps(encrypt_secrets(payload))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO platform_config (id, version, payload_json, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    version = excluded.version,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (version, encrypted_json, time.time()),
            )
            self._conn.commit()
            self._platform_config = copy.deepcopy(payload)
        return version

    def get_platform_config(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._platform_config) if self._platform_config else None

    # ── Organizations & DID Routing ──────────────────────────────────────────

    def upsert_organization(self, tenant_key: str, payload: Dict[str, Any]) -> None:
        key = tenant_key.strip().lower()
        data = copy.deepcopy(payload)
        data["tenant_key"] = key
        credits = data.get("credits") or {}
        avail = float(credits.get("available_minutes") or 0.0)
        auto_rec = 1 if credits.get("auto_recharge_enabled") else 0
        warn_sec = int(credits.get("warn_before_cutoff_seconds") or 30)
        status = str(data.get("status") or "ACTIVE").upper()
        org_id = str(data.get("organization_id") or "")
        phones = [normalize_phone_e164(p) for p in (data.get("phone_numbers_e164") or []) if p]
        encrypted_json = json.dumps(encrypt_secrets(data))

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO organizations (
                    tenant_key, organization_id, status, available_minutes,
                    auto_recharge_enabled, warn_before_cutoff_seconds, payload_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_key) DO UPDATE SET
                    organization_id = excluded.organization_id,
                    status = excluded.status,
                    available_minutes = excluded.available_minutes,
                    auto_recharge_enabled = excluded.auto_recharge_enabled,
                    warn_before_cutoff_seconds = excluded.warn_before_cutoff_seconds,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (key, org_id, status, avail, auto_rec, warn_sec, encrypted_json, time.time()),
            )
            self._conn.execute("DELETE FROM phone_routes WHERE tenant_key = ?", (key,))
            for p in phones:
                if p:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO phone_routes (phone_e164, tenant_key) VALUES (?, ?)",
                        (p, key),
                    )
            self._conn.commit()

            # Refresh in-memory cache
            self._orgs[key] = data
            self._did_to_tenant = {k: v for k, v in self._did_to_tenant.items() if v != key}
            for p in phones:
                if p:
                    self._did_to_tenant[p] = key

    def delete_organization(self, tenant_key: str) -> bool:
        key = tenant_key.strip().lower()
        with self._lock:
            cur = self._conn.execute("DELETE FROM organizations WHERE tenant_key = ?", (key,))
            self._conn.execute("DELETE FROM phone_routes WHERE tenant_key = ?", (key,))
            self._conn.commit()
            self._orgs.pop(key, None)
            self._did_to_tenant = {k: v for k, v in self._did_to_tenant.items() if v != key}
            return cur.rowcount > 0

    def update_credits(
        self,
        tenant_key: str,
        available_minutes: float,
        auto_recharge_enabled: Optional[bool] = None,
    ) -> bool:
        key = tenant_key.strip().lower()
        with self._lock:
            org = self._orgs.get(key)
            if org is None:
                return False
            updated = copy.deepcopy(org)
            credits = dict(updated.get("credits") or {})
            credits["available_minutes"] = float(available_minutes)
            if auto_recharge_enabled is not None:
                credits["auto_recharge_enabled"] = bool(auto_recharge_enabled)
            updated["credits"] = credits
            encrypted_json = json.dumps(encrypt_secrets(updated))
            self._conn.execute(
                """
                UPDATE organizations
                SET available_minutes = ?,
                    auto_recharge_enabled = ?,
                    payload_json = ?,
                    updated_at = ?
                WHERE tenant_key = ?
                """,
                (
                    float(available_minutes),
                    1 if credits.get("auto_recharge_enabled") else 0,
                    encrypted_json,
                    time.time(),
                    key,
                ),
            )
            self._conn.commit()
            self._orgs[key] = updated
            return True

    def get_organization(self, tenant_key: str) -> Optional[Dict[str, Any]]:
        if not tenant_key:
            return None
        key = tenant_key.strip().lower()
        with self._lock:
            org = self._orgs.get(key)
            return copy.deepcopy(org) if org else None

    def resolve_tenant_by_did(self, phone_number: Optional[str]) -> Optional[str]:
        norm = normalize_phone_e164(phone_number)
        if not norm:
            return None
        with self._lock:
            if norm in self._did_to_tenant:
                return self._did_to_tenant[norm]
            # Fallback match without '+'
            digits = norm.lstrip("+")
            return self._did_to_tenant.get(digits)

    def resolve_tenant_by_endpoint_or_exten(
        self,
        channel_name: Optional[str] = None,
        dialed_exten: Optional[str] = None,
        header_tenant: Optional[str] = None,
    ) -> Optional[str]:
        """Fallback tenant resolution for non-DID calls (WebRTC extensions, SIP headers, trunks)."""
        with self._lock:
            if header_tenant:
                h_norm = header_tenant.strip().lower()
                if h_norm in self._orgs:
                    return h_norm

            ep_name = ""
            if channel_name and "/" in channel_name:
                # e.g. "PJSIP/webrtc-client-00000001" -> "webrtc-client"
                tail = channel_name.split("/", 1)[1]
                ep_name = tail.rsplit("-", 1)[0].strip().lower() if "-" in tail else tail.strip().lower()
            ext = (dialed_exten or "").strip().lower()

            for key, org in self._orgs.items():
                telephony = org.get("telephony_config") or {}
                # WebRTC endpoint/extension match
                webrtc_ep = telephony.get("webrtc_endpoint") or org.get("webrtc_endpoint") or {}
                for cand in (
                    telephony.get("webrtc_extension"),
                    webrtc_ep.get("extension"),
                    webrtc_ep.get("endpointName"),
                    webrtc_ep.get("endpoint_name"),
                ):
                    c = str(cand or "").strip().lower()
                    if c and (c == ext or c == ep_name):
                        return key

                # Softphone extensions match
                for item in (telephony.get("sip_extensions") or org.get("sip_extensions") or []):
                    if not isinstance(item, dict) or item.get("isActive") is False:
                        continue
                    for cand in (item.get("extension"), item.get("username")):
                        c = str(cand or "").strip().lower()
                        if c and (c == ext or c == ep_name):
                            return key

                # Inbound SIP trunk name match
                inbound = (telephony.get("inbound_sip_trunk") or (org.get("sip_trunks") or {}).get("inbound") or {})
                trunk_name = str(inbound.get("trunkName") or inbound.get("trunk_name") or "").strip().lower()
                if trunk_name and trunk_name == ep_name:
                    return key
        return None

    def synced_organization_count(self) -> int:
        with self._lock:
            return len(self._orgs)

    def list_organizations(self) -> List[str]:
        with self._lock:
            return sorted(self._orgs.keys())

    # ── Webhook DLQ ──────────────────────────────────────────────────────────

    def enqueue_webhook_retry(
        self,
        url: str,
        payload: Dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
        next_retry_at: float,
        retry_count: int = 0,
        last_error: str = "",
        record_id: Optional[str] = None,
    ) -> str:
        rid = record_id or str(uuid.uuid4())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO webhook_dlq (
                    id, url, payload_json, idempotency_key, correlation_id,
                    retry_count, next_retry_at, status, last_error, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                """,
                (
                    rid,
                    url,
                    json.dumps(payload),
                    idempotency_key,
                    correlation_id,
                    retry_count,
                    next_retry_at,
                    last_error[:500],
                    time.time(),
                ),
            )
            self._conn.commit()
        return rid

    def fetch_due_webhooks(self, limit: int = 10) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM webhook_dlq
                WHERE status = 'PENDING' AND next_retry_at <= ?
                ORDER BY next_retry_at ASC LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_webhook_completed(self, record_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM webhook_dlq WHERE id = ?", (record_id,))
            self._conn.commit()

    def update_webhook_failure(
        self,
        record_id: str,
        retry_count: int,
        next_retry_at: float,
        status: str,
        last_error: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE webhook_dlq
                SET retry_count = ?, next_retry_at = ?, status = ?, last_error = ?
                WHERE id = ?
                """,
                (retry_count, next_retry_at, status, last_error[:500], record_id),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_DEFAULT_STORE: Optional[ReplicaStore] = None
_STORE_LOCK = threading.Lock()


def get_replica_store() -> ReplicaStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = ReplicaStore()
        return _DEFAULT_STORE
