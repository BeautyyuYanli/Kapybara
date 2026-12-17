// Package oar manages Machine-local OAR (kaly-oar-runner) process
// lifecycles, isolated per-thread state directories, NDJSON control/event
// streaming over SSE, and Unix process-group termination.
//
// Isolation and security invariants:
//   - Every session_dir resides at <sessions_root>/<thread_id>, strictly
//     outside $HOME (verified both lexically and after symlink resolution) so
//     private harness sessions never collide across threads and remain excluded
//     from workspace snapshots.
//   - The runner executable is bound at daemon startup (--oar-runner-cmd) and
//     cannot be overridden per HTTP request.
//   - Child environments inherit only minimal safe base variables (PATH, HOME,
//     LANG, TERM), reject and strip all configured ForbiddenEnvVars (such as
//     host *_CONTROL_TOKEN keys populated automatically by ParseConfig), and
//     inject zero-secret loopback proxy/MCP/LLM URLs plus the tunnel's 0600
//     token_file (authoritative Kaly vars always win over caller req.Env).
//   - Each runner spawns in its own Unix process group (Setpgid: true); abort,
//     delete, reset, and close never block on stdin locks/pipes and signal only
//     -pgid (SIGTERM -> SIGKILL) at most once via sync.Once, leaving sibling
//     threads, recycled PGIDs, and the host daemon itself untouched.
//   - stdout/stderr use explicit os.Pipe descriptors with an independent
//     cmd.Wait() and a bounded post-exit drain window (200ms) so detached setsid
//     grandchildren inheriting stdout/stderr cannot hang Abort, Delete, Reset,
//     or daemon shutdown.
//   - OS-level sandbox wrappers (such as Linux Landlock) are intentionally
//     excluded from this in-guest control library.
//
// Runner NDJSON & SSE protocol:
//   - Control endpoints write single-line JSON frames to runner stdin:
//     {"type":"prompt"|"steer"|"compact"|"abort","payload":...}.
//   - Runner stdout is parsed line-by-line (up to MaxLineBytes, default 4 MiB):
//     valid JSON with a single-line string "type" uses that event name; valid
//     JSON without "type" emits event "message"; non-JSON lines wrap as event
//     "stdout" with {"type":"stdout","text":...}; lines exceeding MaxLineBytes
//     emit "runner_output_truncated" and continue cleanly.
//   - Events are stored in a bounded ring (default 512 events, FIFO eviction)
//     and streamed via GET /v1/oar/sessions/{session_id}/events with
//     after_seq taking precedence over Last-Event-ID, 15s ": keepalive"
//     comments, and a terminal "session_closed" event followed by EOF.
//
// Collaborators:
//   - tunnel provides active tunnel lookup and 0600 TokenFilePath.
//   - proxy provides the loopback HTTP proxy URL injected into runner env.
//   - root package machine optionally mounts OAR routes behind control Bearer
//     auth and calls Manager.Reset / Manager.Close.
package oar
