"""
agent_builder/backend/routers/guardrails_router.py

Guardrails Configuration API
============================
FastAPI router for saving, retrieving, listing, and deleting agent guardrails
in JSON format, persisted locally under ``agent_builder/data/guardrails/``.

Endpoints
---------
POST   /api/guardrails              - Save guardrails JSON (uses body.agent_id or "default")
PUT    /api/guardrails/{agent_id}   - Save/update guardrails JSON for an agent
GET    /api/guardrails              - List all saved guardrail configurations
GET    /api/guardrails/{agent_id}   - Retrieve guardrails JSON for an agent
DELETE /api/guardrails/{agent_id}   - Delete guardrails JSON for an agent
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

logger = logging.getLogger("agent_builder.guardrails")

_BUILDER_ROOT = Path(__file__).resolve().parents[2]  # agent_builder/
_GUARDRAILS_DIR = _BUILDER_ROOT / "data" / "guardrails"
_GUARDRAILS_DIR.mkdir(parents=True, exist_ok=True)

router = APIRouter(prefix="/api/guardrails", tags=["Guardrails"])


class GuardrailsPayload(BaseModel):
    """Flexible JSON payload for guardrails configuration (allows arbitrary fields)."""

    model_config = ConfigDict(extra="allow")

    agent_id: Optional[str] = None
    enabled: Optional[bool] = True


def _sanitize_agent_id(agent_id: str) -> str:
    """Normalizes agent_id to a safe filename stem."""
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "_", (agent_id or "").strip())
    cleaned = cleaned.strip(".")
    if not cleaned:
        raise HTTPException(status_code=400, detail="agent_id must not be empty.")
    return cleaned


def _guardrails_file(agent_id: str) -> Path:
    return _GUARDRAILS_DIR / f"{_sanitize_agent_id(agent_id)}.json"


def _save_guardrails(agent_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    safe_id = _sanitize_agent_id(agent_id)
    record: Dict[str, Any] = {
        **data,
        "agent_id": safe_id,
        "updated_at": time.time(),
    }
    fp = _GUARDRAILS_DIR / f"{safe_id}.json"
    fp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    logger.info("🛡️ [Guardrails] Saved guardrails for agent '%s' -> %s", safe_id, fp)
    return record


def _load_guardrails(agent_id: str) -> Optional[Dict[str, Any]]:
    fp = _guardrails_file(agent_id)
    if not fp.exists():
        return None
    try:
        return json.loads(fp.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("Failed to read guardrails file %s: %s", fp, exc)
        raise HTTPException(status_code=500, detail="Failed to read stored guardrails JSON.")


@router.post("")
async def create_or_update_guardrails(payload: GuardrailsPayload) -> Dict[str, Any]:
    """
    Accept guardrails in JSON format and store locally.
    Uses `payload.agent_id` if provided, otherwise stores under `"default"`.
    """
    data = payload.model_dump(exclude_none=False)
    agent_id = data.get("agent_id") or "default"
    saved = _save_guardrails(agent_id, data)
    return {
        "status": "ok",
        "message": "Guardrails saved.",
        "agent_id": saved["agent_id"],
        "guardrails": saved,
    }


@router.put("/{agent_id}")
async def put_guardrails(agent_id: str, payload: GuardrailsPayload) -> Dict[str, Any]:
    """Save or update guardrails JSON for a specific `agent_id`."""
    data = payload.model_dump(exclude_none=False)
    saved = _save_guardrails(agent_id, data)
    return {
        "status": "ok",
        "message": "Guardrails saved.",
        "agent_id": saved["agent_id"],
        "guardrails": saved,
    }


@router.get("")
async def list_guardrails() -> Dict[str, Any]:
    """List all locally stored guardrail configurations."""
    items = []
    for fp in sorted(_GUARDRAILS_DIR.glob("*.json")):
        try:
            items.append(json.loads(fp.read_text(encoding="utf-8")))
        except Exception:
            logger.warning("Skipping unreadable guardrails file: %s", fp)
    return {"status": "ok", "count": len(items), "guardrails": items}


@router.get("/{agent_id}")
async def get_guardrails(agent_id: str) -> Dict[str, Any]:
    """Retrieve stored guardrails JSON for `agent_id`."""
    data = _load_guardrails(agent_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Guardrails for agent '{agent_id}' not found.")
    return {"status": "ok", "agent_id": data.get("agent_id", agent_id), "guardrails": data}


@router.delete("/{agent_id}")
async def delete_guardrails(agent_id: str) -> Dict[str, Any]:
    """Delete stored guardrails JSON for `agent_id`."""
    fp = _guardrails_file(agent_id)
    if not fp.exists():
        raise HTTPException(status_code=404, detail=f"Guardrails for agent '{agent_id}' not found.")
    fp.unlink()
    logger.info("🗑️ [Guardrails] Deleted guardrails for agent '%s'", agent_id)
    return {"status": "ok", "message": f"Guardrails for '{agent_id}' deleted."}

