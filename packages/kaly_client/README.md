# `packages/kaly_client` — Kaly API v3 Client SDK

Lightweight, zero-coupling Python client package for host applications (such as `apps/kapy/backend`, Dify, or custom orchestrators) communicating with `apps/kaly/server` strictly over external boundaries:

- **HTTP Control Plane (`KalyHTTPClient`)**: covers all 4 Kaly `/v3/*` endpoint groups (`ResourceGroup`, `Thread` + integrated `Switchboard`, direct Tier-1 OpenSOL `Machine` & `Snapshot`, and Governance/Ops).
- **SSE Observation Stream (`KalySseClient`)**: consumes standard `GET /v3/threads/{thread_id}/stream` (`replay_event`, `replay_end`, `delta`, `live_event`, `error`) with `Authorization: Bearer` and `Last-Event-ID` headers.
- **Outbound Callback Webhook Verification (`verify_webhook_signature`, `parse_and_verify_webhook`)**: validates Kaly `OutboundCallbackWorker` HMAC-SHA256 signatures (`X-Kaly-Signature: v1=...`), timestamp replay windows, and `X-Kaly-Event-Id` idempotency envelopes.

Depends exclusively on `httpx2` with zero imports of `kaly` or `opensol`.
