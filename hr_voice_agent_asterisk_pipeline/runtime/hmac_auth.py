"""HMAC-SHA256 signing & verification matching HmacSignatureUtil.java."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Mapping, Optional, Tuple

MAX_REPLAY_SKEW_SECONDS = 300


def sign_hmac_header(secret: str, raw_body: str | bytes, timestamp: Optional[int] = None) -> str:
    """Build X-Webhook-Signature header: t=<epoch>,v1=<hex_hmac_sha256>."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    signing_input = f"{ts}.".encode("utf-8") + body_bytes
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def verify_hmac_signature(
    secret: str,
    signature_header: Optional[str],
    raw_body: str | bytes,
    max_skew_seconds: int = MAX_REPLAY_SKEW_SECONDS,
    now: Optional[int] = None,
) -> Tuple[bool, str]:
    """Verify X-Webhook-Signature with ±max_skew_seconds replay protection."""
    if not signature_header or not signature_header.strip():
        return False, "MISSING_SIGNATURE"
    if not secret:
        return False, "MISSING_SECRET"

    ts_str: Optional[str] = None
    v1: Optional[str] = None
    for part in signature_header.split(","):
        p = part.strip()
        if p.startswith("t="):
            ts_str = p[2:].strip()
        elif p.startswith("v1="):
            v1 = p[3:].strip().lower()

    if not ts_str or not v1:
        return False, "MALFORMED_SIGNATURE"
    try:
        ts = int(ts_str)
    except ValueError:
        return False, "INVALID_TIMESTAMP"

    current = int(time.time()) if now is None else int(now)
    if abs(current - ts) > max_skew_seconds:
        return False, "EXPIRED_TIMESTAMP"

    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    signing_input = f"{ts}.".encode("utf-8") + body_bytes
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest().lower()
    if not hmac.compare_digest(expected, v1):
        return False, "SIGNATURE_MISMATCH"
    return True, "OK"


def verify_sync_auth(
    headers: Mapping[str, str],
    raw_body: bytes,
    expected_api_key: str,
    hmac_secret: str,
) -> Tuple[bool, str, str]:
    """Validate X-Service-Api-Key and X-Webhook-Signature on inbound sync requests."""
    provided_key = headers.get("X-Service-Api-Key", "")
    if not provided_key or not expected_api_key or not hmac.compare_digest(provided_key, expected_api_key):
        return False, "INVALID_API_KEY", "Invalid or missing X-Service-Api-Key"

    sig = headers.get("X-Webhook-Signature", "")
    ok, reason = verify_hmac_signature(hmac_secret, sig, raw_body)
    if not ok:
        return False, "INVALID_SIGNATURE", f"Invalid or expired X-Webhook-Signature ({reason})"
    return True, "OK", "OK"
