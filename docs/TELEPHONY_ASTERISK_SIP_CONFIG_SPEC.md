# UI Configuration Spec: Asterisk SIP & Telephony

A concise, UI-developer-ready specification of **only the necessary fields** to configure **Asterisk SIP** and **Telephony** from the frontend and sync to the voice agent.
*(LiveKit options are excluded. Low-level internal server defaults like `http.conf` keepalives, `rtp.conf` ranges, and `AudioSocket` bindings stay in backend/Asterisk config.)*

---

## 1. Organization-Level (Existing Workspace Telephony / SIP Tab)

### 1.1 Already in UI — Keep As-Is
These fields already exist in `WorkspacePhoneConfigTab.tsx` / `TenantTelephonyDtos.java`:
* **Trunk & Caller ID:** `sipTrunkProvider`, `outboundTrunkEndpoint`, `sipCallerId`, `callerDisplayName`
* **Coordinator Transfer:** `coordinatorPhoneE164`, `coordinatorDialTimeoutSeconds`, `transferMode` (`bridge` | `dialplan`), `transferRingbackEnabled`, `recordingCoordinatorMode`
* **Call Limits & Behavior:** `maxConcurrentCalls`, `maxCallsPerCaller`, `inactivityTimeoutSeconds`, `dtmfFallbackEnabled`, `afterHoursMessage`
* **Outbound Rules:** `outboundEnabled`, `outboundDefaultCountryCode`, `outboundAllowedPrefixes`, `outboundMaxConcurrentCalls`, `outboundRingTimeoutSeconds`, `outboundDialPlus`
* **Blocklist:** `phoneOrSipId`, `reason`, `isActive`

---

### 1.2 New Fields to Add — Multi-Number (`phoneNumbers[]`)
Extend the existing Phone Numbers table so each organization can manage multiple DIDs/numbers with different routing:

| Field Name | Type | Purpose |
| :--- | :--- | :--- |
| `label` | `string` | Friendly name for the number (e.g., `"HR India DID"`, `"Support US"`). |
| `direction` | `enum` (`INBOUND`, `OUTBOUND`, `BOTH`) | Controls whether the number accepts inbound calls, places outbound calls, or both. |
| `countryCode` | `string` | Country calling code for this number (e.g., `"91"`). |
| `inboundTrunkName` | `string` | Asterisk inbound trunk/endpoint mapped to this DID (e.g., `plivo-inbound`). |
| `outboundTrunkEndpoint` | `string` | Asterisk outbound trunk used when dialing out from this number. |
| `coordinatorPhoneE164` | `string` *(optional)* | Per-number coordinator transfer number (overrides org default). |
| `greetingMessage` | `string` *(optional)* | Per-number opening greeting (overrides org default). |
| `recordingEnabled` | `boolean` | Enable/disable call recording for this specific number. |

*(Existing fields kept: `phoneNumberE164`, `channelType`, `providerName`, `isActive`, `isPrimaryCallerId`.)*

---

### 1.3 New Fields to Add — Organization SIP Trunk & Extensions
Add a **SIP Trunk & Extensions** section inside the Workspace Telephony tab:

| Section | Field Name | Type | Purpose |
| :--- | :--- | :--- | :--- |
| **Inbound SIP Trunk** | `inboundAuthMode` | `enum` (`IP`, `CREDENTIALS`) | Identify inbound SIP traffic by carrier IP or username/password. |
| | `inboundAllowedIps` | `string[]` | Allowed SIP carrier IP/CIDRs (e.g., Plivo Zentrunk IPs). |
| | `inboundSipUsername` | `string` *(optional)* | SIP username (only if `inboundAuthMode = CREDENTIALS`). |
| | `inboundSipPassword` | `password` *(optional)* | SIP password (only if `inboundAuthMode = CREDENTIALS`). |
| **Outbound SIP Trunk** | `outboundSipHost` | `string` | Carrier SIP domain/IP (e.g., `55329168785806490.zt.plivo.com`). |
| | `outboundSipPort` | `integer` | Carrier SIP port (e.g., `5061` for TLS, `5060` for UDP/TCP). |
| | `outboundTransport` | `enum` (`TLS`, `UDP`, `TCP`) | Transport protocol for outbound SIP calls. |
| | `outboundSipUsername` | `string` *(optional)* | Outbound trunk auth username (if required by carrier). |
| | `outboundSipPassword` | `password` *(optional)* | Outbound trunk auth password (if required by carrier). |
| **Softphone / WebRTC** | `sipExtensions[]` | `object[]` | List of internal SIP extensions (`extension`, `username`, `password`, `isActive`). |
| | `webrtcExtension` | `string` | WebRTC browser call extension (e.g., `200`). |
| | `webrtcUsername` | `string` | WebRTC SIP auth username. |
| | `webrtcPassword` | `password` | WebRTC SIP auth password. |

---

### 1.4 New Fields to Add — Multi-Channel Support (`channels[]`)
Configure each enabled channel (`TELEPHONE_CALL`, `SIP_WEBRTC`, `WEB_VOICE_CHAT`, `WEB_TEXT_CHAT`, `WHATSAPP`) per organization:

| Field Name | Type | Purpose |
| :--- | :--- | :--- |
| `channelType` | `enum` | `TELEPHONE_CALL`, `SIP_WEBRTC`, `WEB_VOICE_CHAT`, `WEB_TEXT_CHAT`, `WHATSAPP`. |
| `isEnabled` | `boolean` | Enable/disable this channel for the organization. |
| `welcomeMessage` | `string` | Opening greeting for this channel. |
| `afterHoursMessage` | `string` | Message returned outside business hours. |
| `maxConcurrentSessions` | `integer` | Max active sessions allowed on this channel. |
| `escalationEnabled` | `boolean` | Allow escalating to a human agent from this channel. |
| `escalationTarget` | `string` | Target phone number, queue, or email for escalation. |
| `channelConfig` | `json` | Channel-specific fields: **SIP_WEBRTC** (`wssUrl`, `sipDomain`, `stunTurnUrl`); **WEB_VOICE_CHAT** (`allowedOrigins[]`, `enableInterruptions`); **WHATSAPP / WEB_TEXT_CHAT** (`webhookUrl`, `senderId`, `verifyToken`). |

---

## 2. Platform-Level (Super-Admin / Asterisk Server Config UI)

Shared across all organizations on the single Asterisk PBX. Create a **System → Asterisk & Telephony Server** settings page with only these fields:

| Group | Field Name | Type | Purpose |
| :--- | :--- | :--- | :--- |
| **Asterisk Network / NAT** | `externalIp` | `string` | Server Public IPv4 for SIP signaling & RTP media (`115.99.235.223`). |
| | `localNets` | `string[]` | Internal LAN CIDRs excluded from NAT (`192.168.1.0/24`). |
| | `sipUdpPort` | `integer` | Asterisk SIP UDP/TCP signaling port (default `5080`). |
| | `webrtcWssUrl` | `string` | Public WSS URL for browser WebRTC clients (e.g., `wss://<domain>:8089/ws`). |
| **STUN / TURN (WebRTC)** | `stunServer` | `string` | STUN server address (e.g., `stun.l.google.com:19302`). |
| | `turnEnabled` | `boolean` | Enable TURN relay for strict NAT/firewall clients. |
| | `turnServerUrl` | `string` | TURN URL (`turn:<public-ip>:3478`). |
| | `turnUsername` | `string` | TURN auth username. |
| | `turnPassword` | `password` | TURN auth password. |
| **Asterisk ARI Connection** | `ariUrl` | `string` | Asterisk ARI HTTP URL (`http://127.0.0.1:8088/ari`). |
| | `ariUser` | `string` | ARI username (`asterisk`). |
| | `ariPassword` | `password` | ARI password. |
| | `ariAppName` | `string` | Stasis app name (`hr_voicebot`). |
| **Global Safety Caps** | `globalMaxTotalCalls` | `integer` | System-wide concurrent call limit across all tenants (e.g., `10`). |
| | `defaultOutboundCallerId` | `string` | Fallback outbound Caller ID if an organization has none set. |
