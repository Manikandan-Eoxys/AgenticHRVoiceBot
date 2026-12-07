# Asterisk Voice Agent Pipeline — API Documentation

This document describes the telephony transport, HTTP, WebSocket, and WebRTC APIs exposed by `hr_voice_agent_asterisk_pipeline`.

---

## Table of Contents

1. [Inbound PSTN & Telephony Transport Protocols (ARI + AudioSocket)](#1-inbound-pstn--telephony-transport-protocols-ari--audiosocket)
2. [Outbound Call HTTP API](#2-outbound-call-http-api)
3. [WebCall (Browser WebRTC) API](#3-webcall-browser-webrtc-api)
4. [Dashboard Monitoring API (FastAPI Sub-App)](#4-dashboard-monitoring-api-fastapi-sub-app)
5. [Global Monitor REST API (FastAPI Router)](#5-global-monitor-rest-api-fastapi-router)
6. [RAG Configuration API (FastAPI Router)](#6-rag-configuration-api-fastapi-router)
7. [Guardrails Configuration API (Agent Builder)](#7-guardrails-configuration-api-agent-builder)

---

## 1. Inbound PSTN & Telephony Transport Protocols (ARI + AudioSocket)

* **Source:** `pipeline/server.py`, `audio/audiosocket.py`
* **Flow:** Inbound PSTN calls arrive via the Plivo SIP trunk into Asterisk, which dispatches Stasis events over ARI to `AsteriskServer`. `AsteriskServer` answers the channel, creates a mixing bridge and an `externalMedia` AudioSocket channel, and streams bidirectional audio into an isolated `AsteriskVoiceSession`.

### Asterisk ARI (Stasis)

* **WebSocket:** `ARI_WS_URL?app=<ARI_APP_NAME>` (default `ws://127.0.0.1:8088/ari/events?app=hr_voicebot`)
* **REST Base URL:** `ARI_URL` (default `http://127.0.0.1:8088/ari`)
* **Auth:** HTTP Basic Auth (`ARI_USER`, `ARI_PASSWORD`)
* **Handled Events:** `StasisStart`, `StasisEnd`, `ChannelDtmfReceived`

### AudioSocket TCP Server

* **Listen Address:** `AST_BRIDGE_HOST:AST_BRIDGE_PORT` (default `0.0.0.0:9090`, advertised as `AST_BRIDGE_ADVERTISE_HOST`)
* **Audio Format:** `8000 Hz` (`AST_SAMPLE_RATE`), 16-bit signed linear PCM (`slin`), 20 ms frames (320 bytes/frame).
* **Wire Format** (`audio/audiosocket.py`): 3-byte header `[Type (1B)] [Length (2B big-endian uint16)] [Payload (N bytes)]`

| Type Byte | Name | Description |
| :--- | :--- | :--- |
| `0x00` | `TYPE_HANGUP` | Disconnect / hangup |
| `0x01` | `TYPE_UUID` | 16-byte binary UUID or ASCII UUID string |
| `0x02` | `TYPE_SILENCE` | Heartbeat / silence frame |
| `0x03` | `TYPE_ERROR` | Error packet |
| `0x10` | `TYPE_AUDIO` | Linear 16-bit signed PCM audio frame |

---

## 2. Outbound Call HTTP API

* **Source:** `pipeline/outbound.py`
* **Startup:** Automatically started by `agent.py` when `OUTBOUND_ENABLED=1` (requires `OUTBOUND_API_KEY` >= 16 characters and `OUTBOUND_CALLER_ID`).
* **Default Base URL:** `http://127.0.0.1:8090` (`OUTBOUND_API_HOST`, `OUTBOUND_API_PORT`)
* **Authentication:** Required header `X-API-Key: <OUTBOUND_API_KEY>` (returns `401 {"error": "unauthorized"}` if missing or invalid).

### `POST /api/outbound/call`

Initiates an outbound PSTN call through Asterisk ARI (`POST /channels`) to `PJSIP/<number>@<OUTBOUND_TRUNK_ENDPOINT>` (default `plivo-outbound`) and bridges it into `AsteriskVoiceSession`.

#### Request Body (`application/json`, max 16 KB)

```json
{
  "to": "+919876543210",
  "callType": "assistant",
  "employeeId": "1024",
  "employeeName": "Jane Doe",
  "reminderPrompt": "Optional prompt for scheduled_reminder"
}
```

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `to` | string | Conditional | Destination phone number (required for `assistant`; optional if `employeeId` resolves from HR DB). |
| `callType` | string | No | One of `assistant` (default), `leave_verification`, `scheduled_reminder`, `policy_acknowledgement`. |
| `employeeId` | string | Conditional | Required for `leave_verification`, `scheduled_reminder`, and `policy_acknowledgement`. |
| `employeeName` | string | No | Employee display name (auto-resolved from HR DB if omitted). |
| `reminderPrompt` | string | No | Custom prompt for `scheduled_reminder` calls. |

#### Responses

* **`202 Accepted`**
  ```json
  {
    "channelId": "uuid-string",
    "to": "+919876543210",
    "callType": "assistant",
    "status": "dialing"
  }
  ```
* **`400 Bad Request`** — Invalid JSON, invalid phone number, or missing required fields.
* **`403 Forbidden`** — Country prefix not in `OUTBOUND_ALLOWED_PREFIXES` or number is on the blocklist.
* **`404 Not Found`** — Employee not found or has no phone number.
* **`500 Internal Server Error`** — `OUTBOUND_CALLER_ID` not configured or employee lookup failed.
* **`502 Bad Gateway`** — Asterisk ARI refused the call or was unreachable.
* **`503 Service Unavailable`** — Concurrency limit (`OUTBOUND_MAX_CALLS`) reached.

---

### `GET /api/outbound/calls`

Lists currently active or dialing outbound calls.

#### Response (`200 OK`)

```json
{
  "calls": [
    {
      "channelId": "uuid-string",
      "status": "dialing",
      "to_number": "+919876543210",
      "call_type": "assistant",
      "employee_id": "1024",
      "employee_name": "Jane Doe"
    }
  ]
}
```

---

## 3. WebCall (Browser WebRTC) API

* **Source:** `webcall/server.py`, `webcall/settings.py`
* **Startup:** Started by `agent.py` when `WEBCALL_ENABLED=1`, or standalone via `python -m webcall.server`.
* **Default Base URL:** `http(s)://0.0.0.0:8443` (`WEBCALL_HOST`, `WEBCALL_PORT`; serves HTTPS when `WEBCALL_CERT_FILE` and `WEBCALL_KEY_FILE` are configured).
* **CORS:** Controlled by `WEBCALL_ALLOWED_ORIGINS`.

### Endpoints Overview

| Method & Path | Description | Response |
| :--- | :--- | :--- |
| `GET /` | Serves the web call landing page (`web/index.html`) | HTML (`Cache-Control: no-store`) |
| `GET /static/{path}` | Serves static assets from `WEBCALL_STATIC_DIR` | Static file |
| `GET /healthz` | Health check and active call count | `200 {"ok": true, "activeCalls": 0}` |
| `GET /api/webcall/config` | Returns ICE servers and call limits | `200 {"iceServers": [...], "maxSeconds": 300, "activeCalls": 0, "maxCalls": 2}` |

---

### `POST /api/webcall/offer`

Negotiates a WebRTC peer connection and bridges browser audio to the AudioSocket pipeline.

#### Request Body (`application/json`, max 64 KB)

```json
{
  "type": "offer",
  "sdp": "<WebRTC SDP offer string>"
}
```

#### Responses

* **`200 OK`**
  ```json
  {
    "type": "answer",
    "sdp": "<WebRTC SDP answer string>",
    "callId": "<call-id>"
  }
  ```
* **`400 Bad Request`** — `{"error": "bad_offer"}` or `{"error": "negotiation_failed"}`
* **`429 Too Many Requests`** — `{"error": "rate_limited"}` (`WEBCALL_OFFERS_PER_MINUTE`) or `{"error": "too_many_calls"}` (`WEBCALL_PER_IP_MAX`)
* **`503 Service Unavailable`** — `{"error": "busy"}` (`WEBCALL_MAX_CALLS` reached)

---

### `POST /api/webcall/hangup`

Terminates an active WebRTC call.

#### Request Body

```json
{
  "callId": "<call-id>"
}
```

#### Response

* **`204 No Content`**

---

### WebRTC DataChannel Events

* **Client → Server:** `{"digit": "1"}` — Sends a DTMF digit into the active voice session.
* **Server → Client:** `{"type": "event", "event": "call_started" | "call_ended", "reason": "<optional>"}`

---

## 4. Dashboard Monitoring API (FastAPI Sub-App)

* **Source:** `controllers/agentDashboardController.py`
* **Factory:** `create_dashboard_app() -> FastAPI` (intended to be mounted, e.g. `app.mount("/dashboard", create_dashboard_app())`).
* **Authentication:** Optional Bearer token via `AGENT_DASHBOARD_TOKEN`. When set, requests must supply `authorization` matching `Bearer <token>` (returns `401` otherwise). Open in dev mode if unset.

### Endpoints

| Method & Path | Description | Response |
| :--- | :--- | :--- |
| `GET /status` | Worker health, uptime, voice state, FSM state, and log buffer size | `200 {"status": "ok", "uptime_seconds": ..., "voice": {...}, "fsm": {...}, "log_buffer_size": ...}` |
| `GET /calls` | Active call count and active room IDs | `200 {"active_call_count": 0, "active_rooms": []}` |
| `GET /logs/stream` | Server-Sent Events (SSE) stream of up to 200 buffered + live logs | `text/event-stream` (`data: {"ts", "level", "name", "msg"}\n\n`) |
| `WS /ws/monitor` | WebSocket pushing state snapshots every 2s plus immediate FSM/tool events | JSON `{"type": "snapshot", "ts": ..., ...}` |

---

## 5. Global Monitor REST API (FastAPI Router)

* **Source:** `controllers/monitor_router.py`
* **Router Prefix:** `/monitor`

| Method & Path | Description | Response |
| :--- | :--- | :--- |
| `GET /monitor/agents` | Full `GlobalMonitorFSM` snapshot (global state, counts, per-agent states) | `200` JSON snapshot |
| `GET /monitor/global-state` | Lightweight polling endpoint (`global_state`, `active_calls`, `total_agents`, `total_calls_served`, `uptime_seconds`) | `200` JSON |
| `GET /monitor/health` | Liveness check (`DEGRADED` or `SHUTDOWN` returns `503`) | `200` or `503` `{"status": "ok" \| "degraded", "global_state": "..."}` |
| `GET /monitor/active-assistants` | List of active call assistants (PID, `agent_id`, state, room, participant, durations) | `200 {"status": "ok", "active_count": ..., "assistants": [...]}` |
| `GET /monitor/kpis` | Real-time operational KPIs (concurrency, reliability, performance, state breakdown) | `200 {"status": "ok", "kpis": {...}}` |
| `POST /monitor/assistants/{pid}/close` | Terminates a worker process by PID (`?force=true` sends `SIGKILL` instead of `SIGTERM`) | `200` on success, `400` on failure |
| `POST /monitor/assistants/close-all` | Terminates all active assistant processes (`?force=true` sends `SIGKILL`) | `200` on success, `500` on failure |

---

## 6. RAG Configuration API (FastAPI Router)

* **Source:** `controllers/rag_router.py`
* **Router Prefix:** `/rag`
* **Encryption:** `externalRag.authValue` is encrypted at rest using Fernet (`RAG_SECRET_KEY`).

### `PUT /rag/config/{agent_id}`

Saves or updates the `knowledgeBase` configuration for `agent_id` in `agent_rag_config`.

#### Request Body

```json
{
  "ragEnabled": true,
  "groundingMode": "balanced",
  "sourceMode": "external",
  "topK": 3,
  "externalRag": {
    "url": "https://example.com/search",
    "method": "POST",
    "authType": "bearer",
    "authValue": "my-secret-or-********",
    "authName": "",
    "queryKey": "query",
    "responsePath": "results[].content"
  }
}
```

* Sending `"authValue": "********"` keeps the existing stored encrypted secret unchanged.
* Validates `externalRag.url` against SSRF rules (`validate_rag_url`).

#### Responses

* **`200 OK`** — `{"ok": true, "agent_id": "...", "message": "RAG configuration saved"}`
* **`400 Bad Request`** — Empty `agent_id`.
* **`422 Unprocessable Entity`** — URL validation failed or `RAG_SECRET_KEY` is not set when storing a secret.
* **`500 Internal Server Error`** — Database write failure.

---

### `GET /rag/config/{agent_id}`

Retrieves the saved RAG configuration for `agent_id`. `authValue` is always masked as `"********"`.

#### Responses

* **`200 OK`** — `{"ok": true, "agent_id": "...", "knowledgeBase": {...}}`
* **`400 Bad Request`** — Empty `agent_id`.
* **`404 Not Found`** — No RAG configuration found for `agent_id`.

---

### `POST /rag/test-connection`

Executes a single live retrieval query against the stored or inline external RAG endpoint.

#### Request Body

```json
{
  "agent_id": "optional-agent-id",
  "externalRag": {
    "url": "https://example.com/search",
    "method": "POST",
    "authType": "bearer",
    "authValue": "********",
    "queryKey": "query",
    "responsePath": "results[].content"
  },
  "sample_query": "leave policy"
}
```

#### Response (`200 OK`)

```json
{
  "ok": true,
  "status": 200,
  "latency_ms": 142.5,
  "snippet_count": 3,
  "sample": "First 120 characters of top snippet...",
  "error": null
}
```

---

## 7. Guardrails Configuration API (Agent Builder)

* **Source:** `agent_builder/backend/routers/guardrails_router.py` (mounted in `agent_builder/backend/main.py`)
* **Router Prefix:** `/api/guardrails`
* **Storage:** Persists each configuration locally as a JSON file at `agent_builder/data/guardrails/{agent_id}.json`.

### Endpoints Overview

| Method & Path | Description | Response |
| :--- | :--- | :--- |
| `POST /api/guardrails` | Save guardrails JSON (uses `agent_id` in body or `"default"`) | `200 {"status": "ok", "agent_id": "...", "guardrails": {...}}` |
| `PUT /api/guardrails/{agent_id}` | Save or update guardrails JSON for `agent_id` | `200 {"status": "ok", "agent_id": "...", "guardrails": {...}}` |
| `GET /api/guardrails` | List all locally stored guardrail configurations | `200 {"status": "ok", "count": ..., "guardrails": [...]}` |
| `GET /api/guardrails/{agent_id}` | Retrieve guardrails JSON for `agent_id` | `200 {"status": "ok", "agent_id": "...", "guardrails": {...}}` or `404` |
| `DELETE /api/guardrails/{agent_id}` | Delete stored guardrails JSON for `agent_id` | `200 {"status": "ok", "message": "..."}` or `404` |

### `POST /api/guardrails` & `PUT /api/guardrails/{agent_id}`

Accepts any valid JSON object representing guardrails (`extra="allow"`), adds `agent_id` and `updated_at`, and writes it to `agent_builder/data/guardrails/{agent_id}.json`.

#### Example Request Body (`application/json`)

```json
{
  "agent_id": "hr_voice_agent",
  "enabled": true,
  "blocked_topics": ["politics", "competitor_pricing"],
  "pii_redaction": true,
  "max_output_chars": 1200
}
```

