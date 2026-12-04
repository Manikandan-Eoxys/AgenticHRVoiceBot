"""WAV -> MP3 transcoding and pure-Python AWS SigV4 S3/MinIO recording upload."""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

import aiohttp

logger = logging.getLogger("runtime.s3_uploader")


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signature_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    return _sign(k_service, "aws4_request")


async def convert_wav_to_mp3(wav_path: Path) -> Optional[Path]:
    """Transcode WAV to MP3 via ffmpeg if available; returns MP3 path or None."""
    if not wav_path or not wav_path.exists():
        return None
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    mp3_path = wav_path.with_suffix(".mp3")
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-y",
            "-i",
            str(wav_path),
            "-codec:a",
            "libmp3lame",
            "-qscale:a",
            "4",
            str(mp3_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await asyncio.wait_for(proc.wait(), timeout=20.0)
        if rc == 0 and mp3_path.exists() and mp3_path.stat().st_size > 0:
            return mp3_path
    except Exception as exc:
        logger.warning("WAV->MP3 conversion skipped (%s): %s", wav_path.name, exc)
    return None


async def upload_recording_to_s3(
    local_wav_path: Optional[Path],
    tenant_key: str,
    external_call_id: str,
    recording_storage: Optional[Dict[str, Any]],
) -> Optional[str]:
    """
    Convert WAV -> MP3 (if ffmpeg available) and upload to synced S3/MinIO bucket.
    Returns public recording URL on success, or None if disabled / unconfigured / failed.
    """
    if not local_wav_path or not local_wav_path.exists():
        return None
    cfg = recording_storage or {}
    if not cfg.get("enabled"):
        return None

    bucket = str(cfg.get("bucket") or "").strip()
    access_key = str(cfg.get("access_key_id") or "").strip()
    secret_key = str(cfg.get("secret_access_key") or "").strip()
    region = str(cfg.get("region") or "ap-south-1").strip()
    endpoint_url = str(cfg.get("endpoint_url") or "").strip().rstrip("/")
    public_base = str(cfg.get("public_base_url") or "").strip().rstrip("/")

    if not bucket or not access_key or not secret_key:
        logger.debug("Recording upload skipped: missing bucket or S3 credentials.")
        return None

    upload_file = await convert_wav_to_mp3(local_wav_path) or local_wav_path
    content_type = "audio/mpeg" if upload_file.suffix == ".mp3" else "audio/wav"
    date_prefix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    object_key = f"recordings/{tenant_key}/{date_prefix}/{external_call_id}{upload_file.suffix}"
    encoded_key = "/".join(quote(part, safe="") for part in object_key.split("/"))

    data = upload_file.read_bytes()
    payload_hash = hashlib.sha256(data).hexdigest()

    if endpoint_url:
        parsed = urlparse(endpoint_url)
        host = parsed.netloc
        base_path = parsed.path.rstrip("/")
        canonical_uri = f"{base_path}/{bucket}/{encoded_key}"
        target_url = f"{endpoint_url}/{bucket}/{encoded_key}"
    else:
        host = f"{bucket}.s3.{region}.amazonaws.com"
        canonical_uri = f"/{encoded_key}"
        target_url = f"https://{host}/{encoded_key}"

    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "content-type;host;x-amz-content-sha256;x-amz-date"
    canonical_request = (
        f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    signing_key = _signature_key(secret_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Content-Type": content_type,
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }

    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.put(target_url, data=data, headers=headers) as resp:
                if 200 <= resp.status < 300:
                    final_url = f"{public_base}/{object_key}" if public_base else target_url
                    logger.info("☁️ [S3 Upload] Uploaded recording -> %s", final_url)
                    return final_url
                body = await resp.text()
                logger.error("❌ [S3 Upload] Failed HTTP %s: %s", resp.status, body[:300])
    except Exception as exc:
        logger.error("❌ [S3 Upload] Exception uploading %s: %s", object_key, exc)
    return None
