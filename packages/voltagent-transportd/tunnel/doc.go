// Package tunnel manages Machine-side Reverse-H2-over-WS TransportTunnels.
//
// Each tunnel is allocated over the Forward Control Plane (POST /v1/tunnels)
// with a 128-bit lowercase hex tunnel_id and a 256-bit CSPRNG tunnel_token.
//
// Security and lifecycle invariants:
//   - Plaintext tunnel_token values are never returned over HTTP and never
//     retained in Manager or Tunnel memory after atomic 0600 disk write to
//     <runtime_dir>/tunnels/<tunnel_id>/token. Lookup uses SHA-256 hashes only
//     (byTokenHash).
//   - Lock ordering is strictly Manager.mu -> Tunnel.mu to avoid deadlocks.
//   - Every accepted GET /v1/tunnels/{tunnel_id}/stream upgrade increments a
//     monotonic generation counter (gen++), cleanly superseding stale streams
//     without arming reconnect grace timers for superseded generations.
//   - Unexpected WebSocket drops arm a bounded reconnect grace window (default
//     30s) fenced by gen; waiting local requests block up to PendingWaitTimeout
//     (default 5s) before failing with ErrTunnelUnavailable (HTTP 503).
//   - In-flight RoundTrip calls execute exactly once against the active
//     http2.ClientConn with zero automatic retries; connection loss surfaces as
//     ErrTunnelDisconnected (HTTP 502).
//
// Collaborators:
//   - internal/proxy authenticates local TCP/UDS requests via LookupByTokenHash
//     and dispatches through Tunnel.RoundTrip.
//   - internal/oar resolves active tunnel metadata (TokenFilePath) via
//     LookupByID when launching Machine-local OAR runners.
package tunnel
