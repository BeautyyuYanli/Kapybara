// Package tunnel manages per-(thread, machine) Reverse-H2-over-WS TransportTunnels,
// SHA-256 token lookup, 0600 Landlock-scoped token files, and 30s reconnect grace.
package tunnel
