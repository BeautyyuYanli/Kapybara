// Package proxy serves unbuffered Loopback TCP and optional Unix Domain Socket
// reverse proxying into active Reverse-H2 TransportTunnels.
//
// Security and streaming invariants:
//   - Both listeners serve the identical fail-closed http.Handler with zero
//     unauthenticated routes. Every request must present a valid tunnel_token
//     via Authorization: Bearer <token> or X-Tunnel-Token: <token>, verified
//     exclusively against tunnel.Manager.LookupByTokenHash(sha256(token)).
//   - Before forwarding over H2, Rewrite unconditionally strips Authorization,
//     X-Tunnel-Token, all X-Forwarded-* headers, all RFC 7230/9110 hop-by-hop
//     headers (Connection, Connection-nominated headers, Upgrade, Te,
//     Keep-Alive, Transfer-Encoding), and all Proxy-* headers, rewriting the
//     upstream authority to voltagent-transport.internal.
//   - httputil.ReverseProxy runs with FlushInterval = -1 over an http2.ClientConn
//     configured with DisableCompression = true, and both http.Server instances
//     set WriteTimeout = 0 and IdleTimeout = 0 so long-lived SSE / Streamable
//     HTTP MCP streams flush immediately and are never killed by idle timeouts.
//   - When UDSPath is configured, NewServer removes an existing stale socket
//     file (refusing to overwrite any non-socket path), enforces 0600 mode on
//     the bound socket, and unlinks it during Shutdown.
//
// Collaborators:
//   - internal/tunnel provides SHA-256 token lookup and Reverse-H2 RoundTrip.
package proxy
