# Layer 1 - 03: Edge Streaming Tier and Docker / Nginx Deployment Orchestration

Back to Layer 1 Overview: [README.md](./README.md) · Dify Integration Overview: [../README.md](../README.md) · Kaly Core Concepts: [../../kaly/concepts.md](../../kaly/concepts.md) · Global Decision Ledger: [../../decisions.md](../../decisions.md) (Related: **LD-1 / LD-5 / LD-6 / LD-10**)

---

## 1. Edge Authentication & Kaly SSE Relay (LD-1 / LD-10)

Kaly (`kaly-gateway`) runs strictly on an internal private network and exposes standard HTTP **Server-Sent Events (`GET /v3/threads/{thread_id}/stream`, `text/event-stream`)** authenticated by `Authorization: Bearer <KALY_API_TOKEN>` (never exposed publicly to browsers).

Dify terminates public authentication and live RBAC inside its edge tier (`api` async streaming or `api_websocket` if Dify chooses to multiplex browser connections on its own edge):

```text
Browser / External Client
    |  HTTPS SSE (or Dify Edge WS) with Console Cookie / WebApp Passport / Bearer (never query-string tokens)
    v
Dify Edge Tier (api / api_websocket)
    |  - Executes all Dify auth schemes and live RBAC / CallerScope checks in-process (DIFY-SEC-01/03)
    |  - Controls include_deltas and filters internal execution events by caller role (Console vs EndUser)
    |  - Subscribes to Dify's internal revocation broadcast to terminate revoked client streams immediately
    |  - Relays Kaly internal SSE: GET /v3/threads/{thread_id}/stream?after_seq=...&include_deltas=...
    v
kaly-gateway (internal-only, stateless)
    |  - Single implementation of PG after_seq / Last-Event-ID replay -> replay_end -> Redis Live fan-out
    v
kaly-worker (pushes live ThreadEvents and coalesced read-only deltas via Redis Pub/Sub)
```

### Real-Time Revocation & Graceful Reconnect

- **Revocation**: Upon receiving a member-removal, RBAC-change, token-revocation, or `ResourceGroup` retirement broadcast from `api`, Dify's edge tier immediately closes affected client streams and aborts the upstream Kaly SSE HTTP request (paired with `POST /v3/revocations` to abort active Workers and close matching Kaly SSE streams with `event: error, code="revoked"`).
- **Rolling deploys**: When `kaly-gateway` shuts down gracefully, it emits `event: error (code="going_away")` and closes SSE connections; Dify's edge tier (or client) reconnects seamlessly using the latest durable `Last-Event-ID` (`seq`) with zero lost durable events.

---

## 2. Docker Compose & Nginx Orchestration

1. **Split Kaly roles (`MODE=gateway | worker`)** (**LD-5**):
   - `kaly-gateway` (`MODE=gateway`): internal-only; connects to Kaly PostgreSQL DB, Kaly Redis, and OpenSOL Machine backends (or an internal HTTP/gRPC machine proxy — **strictly zero Redis RPC**). Never exposed via public Nginx.
   - `kaly-worker` (`MODE=worker`): **zero inbound ports**; connects to Kaly PostgreSQL DB, Kaly Redis, `DIFY_AGENT_INNER_API_URL`, and OpenSOL Machine backends.
   - Single-node dev continues to support `MODE=all`.
2. **Dedicated logical PostgreSQL database (LD-4)**: Provision a separate `kaly` (or `dify_agent`) logical database (sharing a PG instance in lightweight self-hosted deployments or a separate PG instance in Cloud/EE) with independent Alembic migrations.
3. **Nginx reverse proxy**: Route public SSE endpoints to Dify's edge service with `proxy_buffering off`, `proxy_cache off`, HTTP/1.1 keepalive, and appropriate read timeouts (paired with `: keepalive` SSE comments). Never route public Nginx blocks directly to `kaly-gateway` or `kaly-worker`.
