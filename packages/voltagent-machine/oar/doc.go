// Package oar manages Machine-local OAR (voltagent-oar-runner) process
// lifecycles, isolated per-thread state directories, NDJSON control/event
// streaming over SSE, process-group termination, and Linux Landlock scoping.
//
// Isolation and security invariants:
//   - Every session_dir resides at <sessions_root>/<thread_id>, strictly
//     outside $HOME (verified both lexically and after symlink resolution) so
//     private harness sessions never collide across threads and remain excluded
//     from workspace snapshots.
//   - The runner executable is bound at daemon startup (--oar-runner-cmd) and
//     cannot be overridden per HTTP request.
//   - Child environments inherit only minimal safe base variables (PATH, HOME,
//     LANG, TERM), reject and strip VOLTAGENT_MACHINE_CONTROL_TOKEN (and any
//     configured ForbiddenEnvVars such as host *_CONTROL_TOKEN keys), and
//     inject zero-secret loopback proxy/MCP/LLM URLs plus the tunnel's 0600
//     token_file (authoritative VoltAgent vars always win over caller req.Env).
//   - Each runner spawns in its own Unix process group (Setpgid: true); abort
//     and delete never block on stdin locks/pipes and signal only -pgid
//     (SIGTERM -> SIGKILL) at most once via sync.Once, leaving sibling threads,
//     recycled PGIDs, and the host daemon itself untouched.
//   - stdout/stderr use explicit os.Pipe descriptors with an independent
//     cmd.Wait() and a bounded post-exit drain window (200ms) so detached setsid
//     grandchildren inheriting stdout/stderr cannot hang Abort, Delete, or
//     daemon shutdown.
//
// Linux Landlock boundary & deployment contract:
//   - When enabled and supported, Landlock scoping executes on a dedicated
//     runtime.LockOSThread goroutine that exits without unlocking so the Go
//     runtime terminates the restricted OS thread instead of returning it to
//     the daemon's thread pool.
//   - Landlock caps handled_access_fs at ABI v3 FS rights (omitting Access_net
//     and IOCTL_DEV so loopback TCP proxy access and device ioctls remain intact).
//   - Rules grant RW to cwd, session_dir, and /tmp; RO to the tunnel's specific
//     token_file; RO+Exec to the runner executable; and RO to standard system
//     directories (/usr, /lib, /lib64, /bin, /sbin, /etc, /dev/urandom) plus
//     RW /dev/null. Because /tmp is RW, production deployments MUST place
//     --runtime-dir and --oar-sessions-root outside /tmp (e.g. /run and /var/lib).
//   - "/proc/self" is intentionally NOT pre-opened in the parent ruleset:
//     opening "/proc/self" inside the daemon resolves to /proc/<daemon_pid>,
//     which would expose the daemon's /proc/<pid>/cmdline (including
//     --control-token) to the child without granting /proc/<child_pid>.
//   - If prctl(PR_SET_NO_NEW_PRIVS) or landlock_restrict_self returns
//     ENOSYS/EOPNOTSUPP/EPERM (e.g. container seccomp), startup degrades
//     safely with Applied=false and records the kernel errno reason.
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
//   - root package machine mounts OAR routes behind control Bearer auth and
//     calls Manager.Close during graceful shutdown.
package oar
