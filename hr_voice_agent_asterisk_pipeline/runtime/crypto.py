"""AES-256-GCM encryption at rest and log sanitization for synced secrets."""
from __future__ import annotations

import base64
import copy
import hashlib
import os
import secrets
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENC_PREFIX = "enc:v1:"
SENSITIVE_KEYS = frozenset({
    "api_key",
    "api_secret",
    "access_key_id",
    "secret_access_key",
    "auth_id",
    "auth_token",
    "password",
    "secret",
    "encrypted_api_secret",
})


def _master_key() -> bytes:
    raw = (
        os.getenv("REPLICA_ENCRYPTION_KEY")
        or os.getenv("VOICE_AGENT_HMAC_SECRET")
        or os.getenv("WEBHOOK_SIGNING_SECRET")
        or "voice-agent-hmac-shared-secret-2026"
    )
    return hashlib.sha256(raw.encode("utf-8")).digest()


def encrypt_value(plaintext: str) -> str:
    """Encrypt a plaintext string with AES-256-GCM and a random 96-bit nonce."""
    if not plaintext:
        return plaintext
    if plaintext.startswith(ENC_PREFIX):
        return plaintext
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_master_key()).encrypt(nonce, plaintext.encode("utf-8"), None)
    return ENC_PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def decrypt_value(ciphertext: str) -> str:
    """Decrypt an enc:v1: AES-256-GCM payload (passes through non-encrypted strings)."""
    if not ciphertext or not isinstance(ciphertext, str) or not ciphertext.startswith(ENC_PREFIX):
        return ciphertext
    raw = base64.b64decode(ciphertext[len(ENC_PREFIX):])
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_master_key()).decrypt(nonce, ct, None).decode("utf-8")


def _transform_secrets(obj: Any, encrypt: bool) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in SENSITIVE_KEYS and isinstance(v, str) and v:
                out[k] = encrypt_value(v) if encrypt else decrypt_value(v)
            else:
                out[k] = _transform_secrets(v, encrypt)
        return out
    if isinstance(obj, list):
        return [_transform_secrets(item, encrypt) for item in obj]
    return obj


def encrypt_secrets(payload: Any) -> Any:
    """Return a deep copy of payload with sensitive credential fields encrypted."""
    return _transform_secrets(copy.deepcopy(payload), encrypt=True)


def decrypt_secrets(payload: Any) -> Any:
    """Return a deep copy of payload with sensitive credential fields decrypted."""
    return _transform_secrets(copy.deepcopy(payload), encrypt=False)


def sanitize_for_log(payload: Any) -> Any:
    """Mask sensitive fields recursively before logging."""
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if str(k).lower() in SENSITIVE_KEYS and v:
                out[k] = "***REDACTED***"
            else:
                out[k] = sanitize_for_log(v)
        return out
    if isinstance(payload, list):
        return [sanitize_for_log(item) for item in payload]
    return payload
