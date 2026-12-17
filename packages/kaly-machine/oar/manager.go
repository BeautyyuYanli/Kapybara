package oar

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

const (
	defaultRunnerCmd       = "kaly-oar-runner"
	defaultKillGrace       = 3 * time.Second
	defaultSSEKeepalive    = 15 * time.Second
	maxControlCommandBytes = 4 * 1024 * 1024 // 4 MiB
	sessionIDBytes         = 16              // 128-bit -> 32 lowercase hex chars
)

var threadIDPattern = regexp.MustCompile(`^[A-Za-z0-9._-]+$`)

var safeInheritedEnvVars = []string{"PATH", "HOME", "LANG", "TERM"}

// Config configures the Machine-local OAR Manager.
type Config struct {
	// SessionsRoot is the parent directory for per-thread OAR state directories
	// (<SessionsRoot>/<thread_id>). Must reside strictly outside $HOME.
	SessionsRoot string
	// RunnerCmd is the fixed runner executable bound at daemon startup.
	RunnerCmd string
	// RunnerArgs are optional static arguments always passed to RunnerCmd.
	RunnerArgs []string
	// DefaultCwd is used when a create request omits cwd.
	DefaultCwd string
	// ProxyURL returns the local loopback proxy base URL ("http://127.0.0.1:<port>").
	ProxyURL func() string
	// TunnelManager resolves active tunnels and their 0600 token_file paths.
	TunnelManager *tunnel.Manager
	// ForbiddenEnvVars lists environment variable keys that callers may never
	// pass and that are stripped from OAR child processes (e.g. host daemon
	// control token vars automatically populated by ParseConfig).
	ForbiddenEnvVars []string
	// KillGrace bounds the SIGTERM -> SIGKILL escalation delay. Defaults to 3s.
	KillGrace time.Duration
	// EventBufferSize is the bounded per-session event log capacity. Defaults to 512.
	EventBufferSize int
	// MaxLineBytes bounds individual NDJSON stdout lines. Defaults to 4 MiB.
	MaxLineBytes int
	// SSEKeepaliveInterval sets the `: keepalive` comment period. Defaults to 15s.
	SSEKeepaliveInterval time.Duration
	// Logger receives diagnostic logs. Defaults to log.Default().
	Logger *log.Logger
}

// CreateSessionRequest is the JSON body for POST /v1/oar/sessions.
type CreateSessionRequest struct {
	ThreadID         string            `json:"thread_id"`
	TunnelID         string            `json:"tunnel_id"`
	OARRuntime       string            `json:"oar_runtime,omitempty"`
	HarnessSessionID string            `json:"harness_session_id,omitempty"`
	Cwd              string            `json:"cwd,omitempty"`
	Env              map[string]string `json:"env,omitempty"`
}

// CreateSessionResponse is returned by POST /v1/oar/sessions.
type CreateSessionResponse struct {
	SessionID  string `json:"session_id"`
	ThreadID   string `json:"thread_id"`
	TunnelID   string `json:"tunnel_id"`
	SessionDir string `json:"session_dir"`
	PID        int    `json:"pid"`
	PGID       int    `json:"pgid"`
	Status     string `json:"status"`
}

// AcceptResponse is returned by prompt, steer, and compact control endpoints.
type AcceptResponse struct {
	Accepted  bool   `json:"accepted"`
	SessionID string `json:"session_id"`
}

// AbortResponse is returned by POST /v1/oar/sessions/{session_id}/abort.
type AbortResponse struct {
	Aborted   bool   `json:"aborted"`
	SessionID string `json:"session_id"`
}

// DeleteResponse is returned by DELETE /v1/oar/sessions/{session_id}.
type DeleteResponse struct {
	Deleted   bool   `json:"deleted"`
	SessionID string `json:"session_id"`
}

// Manager owns active Machine-local OAR runner sessions. All exported methods
// are safe for concurrent use.
type Manager struct {
	cfg          Config
	sessionsRoot string
	log          *log.Logger
	forbiddenEnv map[string]struct{}

	// resetMu serializes Reset(purgeSessionDirs) exclusively against concurrent
	// CreateSession calls (RLock) and concurrent/retried Reset calls (Lock) so
	// fresh session_dirs are never wiped mid-create and retried Reset calls wait
	// for in-flight runner teardowns to finish before returning.
	resetMu sync.RWMutex

	mu              sync.RWMutex
	sessions        map[string]*Session
	inFlightDirs    map[string]int
	inFlightCreated map[string]bool
	closed          bool

	// Test-only hooks for deterministic concurrency testing inside package oar.
	onAfterSessionDirCreate func(sessionDir string)
	onBeforeDeleteAbort     func(sessionID, sessionDir string)
}

// NewManager validates cfg (including verifying SessionsRoot lies strictly
// outside $HOME) and prepares the Manager.
func NewManager(cfg Config) (*Manager, error) {
	if cfg.TunnelManager == nil {
		return nil, errors.New("oar: TunnelManager is required")
	}
	sessionsRoot, err := ValidateSessionsRoot(cfg.SessionsRoot)
	if err != nil {
		return nil, err
	}
	if cfg.RunnerCmd == "" {
		cfg.RunnerCmd = defaultRunnerCmd
	}
	if cfg.KillGrace <= 0 {
		cfg.KillGrace = defaultKillGrace
	}
	if cfg.EventBufferSize <= 0 {
		cfg.EventBufferSize = defaultEventBufferSize
	}
	if cfg.MaxLineBytes <= 0 {
		cfg.MaxLineBytes = defaultMaxLineBytes
	}
	if cfg.SSEKeepaliveInterval <= 0 {
		cfg.SSEKeepaliveInterval = defaultSSEKeepalive
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}

	forbiddenEnv := make(map[string]struct{}, len(cfg.ForbiddenEnvVars))
	for _, k := range cfg.ForbiddenEnvVars {
		if trimmed := strings.TrimSpace(k); trimmed != "" {
			forbiddenEnv[trimmed] = struct{}{}
		}
	}

	return &Manager{
		cfg:             cfg,
		sessionsRoot:    sessionsRoot,
		log:             logger,
		forbiddenEnv:    forbiddenEnv,
		sessions:        make(map[string]*Session),
		inFlightDirs:    make(map[string]int),
		inFlightCreated: make(map[string]bool),
	}, nil
}

// ValidateSessionsRoot verifies that sessionsRoot is non-empty and resolves
// strictly outside $HOME both lexically and after symlink resolution.
func ValidateSessionsRoot(sessionsRoot string) (string, error) {
	if strings.TrimSpace(sessionsRoot) == "" {
		return "", errors.New("oar: sessions root is required")
	}
	absRoot, err := filepath.Abs(sessionsRoot)
	if err != nil {
		return "", fmt.Errorf("oar: resolve sessions root %q: %w", sessionsRoot, err)
	}
	absRoot = filepath.Clean(absRoot)

	if err := ensureOutsideHome(absRoot); err != nil {
		return "", err
	}
	return absRoot, nil
}

// ValidateThreadID verifies that threadID is non-empty, matches ^[A-Za-z0-9._-]+$,
// and is neither "." nor "..".
func ValidateThreadID(threadID string) error {
	if threadID == "" || threadID == "." || threadID == ".." || len(threadID) > 255 {
		return fmt.Errorf("invalid thread_id %q", threadID)
	}
	if !threadIDPattern.MatchString(threadID) {
		return fmt.Errorf("thread_id %q contains invalid characters", threadID)
	}
	return nil
}

// CreateSession validates req, prepares the 0700 per-thread session_dir outside
// $HOME, resolves the active tunnel, spawns the configured OAR runner in its
// own Unix process group (Setpgid), and registers the Session. Validation and
// lookup failures return *httpx.Error.
func (m *Manager) CreateSession(req CreateSessionRequest) (*Session, error) {
	if err := ValidateThreadID(req.ThreadID); err != nil {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_thread_id", err.Error())
	}
	if strings.TrimSpace(req.TunnelID) == "" {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_tunnel_id", "tunnel_id is required")
	}

	if err := validateCallerEnv(req.Env, m.forbiddenEnv); err != nil {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_env", err.Error())
	}

	cwd := req.Cwd
	if cwd == "" {
		cwd = m.cfg.DefaultCwd
	}
	if cwd == "" {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_cwd", "cwd is required")
	}
	absCwd, err := filepath.Abs(cwd)
	if err != nil {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_cwd", fmt.Sprintf("resolve cwd: %v", err))
	}
	fi, err := os.Stat(absCwd)
	if err != nil || !fi.IsDir() {
		return nil, httpx.NewError(http.StatusBadRequest, "invalid_cwd", fmt.Sprintf("cwd %q is not an accessible directory", absCwd))
	}

	sessionDir := filepath.Join(m.sessionsRoot, req.ThreadID)
	if !isWithinPath(sessionDir, m.sessionsRoot) || sessionDir == m.sessionsRoot {
		return nil, httpx.NewError(http.StatusForbidden, "invalid_session_dir", "session_dir escapes sessions root")
	}
	if err := ensureOutsideHome(sessionDir); err != nil {
		return nil, httpx.NewError(http.StatusForbidden, "invalid_session_dir", err.Error())
	}

	m.resetMu.RLock()
	defer m.resetMu.RUnlock()

	m.mu.RLock()
	closedEarly := m.closed
	m.mu.RUnlock()
	if closedEarly {
		return nil, httpx.NewError(http.StatusServiceUnavailable, "manager_closed", "oar manager is shutting down")
	}

	tun, ok := m.cfg.TunnelManager.LookupByID(req.TunnelID)
	if !ok {
		return nil, httpx.NewError(http.StatusNotFound, "tunnel_not_found", fmt.Sprintf("tunnel %q not found", req.TunnelID))
	}

	sessionID, err := httpx.RandomHex(sessionIDBytes)
	if err != nil {
		return nil, httpx.NewError(http.StatusInternalServerError, "session_id_error", fmt.Sprintf("generate session_id: %v", err))
	}

	runnerPath, err := exec.LookPath(m.cfg.RunnerCmd)
	if err != nil {
		return nil, httpx.NewError(http.StatusInternalServerError, "runner_not_found", fmt.Sprintf("resolve runner %q: %v", m.cfg.RunnerCmd, err))
	}

	proxyURL := ""
	if m.cfg.ProxyURL != nil {
		proxyURL = strings.TrimRight(m.cfg.ProxyURL(), "/")
	}

	env := buildRunnerEnv(runnerEnvInput{
		sessionID:        sessionID,
		threadID:         req.ThreadID,
		sessionDir:       sessionDir,
		oarRuntime:       req.OARRuntime,
		harnessSessionID: req.HarnessSessionID,
		tunnelID:         tun.ID(),
		tokenFile:        tun.TokenFilePath(),
		proxyURL:         proxyURL,
		callerEnv:        req.Env,
		forbiddenEnv:     m.forbiddenEnv,
	})

	// Construct explicit os.Pipe descriptors for stdin, stdout, and stderr so
	// Session owns read/write deadlines and cmd.Wait() can complete independently
	// of detached setsid grandchildren inheriting stdout/stderr.
	stdinR, stdinW, err := os.Pipe()
	if err != nil {
		return nil, httpx.NewError(http.StatusInternalServerError, "runner_spawn_failed", fmt.Sprintf("stdin pipe: %v", err))
	}
	stdoutR, stdoutW, err := os.Pipe()
	if err != nil {
		_ = stdinR.Close()
		_ = stdinW.Close()
		return nil, httpx.NewError(http.StatusInternalServerError, "runner_spawn_failed", fmt.Sprintf("stdout pipe: %v", err))
	}
	stderrR, stderrW, err := os.Pipe()
	if err != nil {
		_ = stdinR.Close()
		_ = stdinW.Close()
		_ = stdoutR.Close()
		_ = stdoutW.Close()
		return nil, httpx.NewError(http.StatusInternalServerError, "runner_spawn_failed", fmt.Sprintf("stderr pipe: %v", err))
	}

	closeChildFDs := func() {
		_ = stdinR.Close()
		_ = stdoutW.Close()
		_ = stderrW.Close()
	}
	closeParentFDs := func() {
		_ = stdinW.Close()
		_ = stdoutR.Close()
		_ = stderrR.Close()
	}

	// Reject closed managers and reserve sessionDir in inFlightDirs BEFORE creating any
	// directory on disk so concurrent CreateSession / DeleteSession(cleanup=true) calls
	// sharing the same thread_id never remove sessionDir out from under an in-flight spawn.
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		closeChildFDs()
		closeParentFDs()
		return nil, httpx.NewError(http.StatusServiceUnavailable, "manager_closed", "oar manager is shutting down")
	}
	m.inFlightDirs[sessionDir]++
	m.mu.Unlock()

	inFlightReleased := false
	releaseInFlightLocked := func() {
		if inFlightReleased {
			return
		}
		inFlightReleased = true
		if n := m.inFlightDirs[sessionDir] - 1; n <= 0 {
			delete(m.inFlightDirs, sessionDir)
			delete(m.inFlightCreated, sessionDir)
		} else {
			m.inFlightDirs[sessionDir] = n
		}
	}
	defer func() {
		m.mu.Lock()
		releaseInFlightLocked()
		m.mu.Unlock()
	}()

	// Defer sessionDir creation until after RandomHex/LookPath/Pipe succeed so pre-spawn
	// errors never leak empty 0700 directories. Use atomic os.Mkdir so exactly the creator
	// in a concurrent batch marks inFlightCreated[sessionDir] = true without TOCTOU races.
	cleanupCreatedDir := func() {
		m.mu.Lock()
		defer m.mu.Unlock()
		wasCreated := m.inFlightCreated[sessionDir]
		releaseInFlightLocked()
		if m.inFlightDirs[sessionDir] > 0 {
			if wasCreated {
				m.inFlightCreated[sessionDir] = true
			}
			return
		}
		if !wasCreated {
			return
		}
		for _, existing := range m.sessions {
			if existing.sessionDir == sessionDir {
				return
			}
		}
		// Non-recursive os.Remove guarantees we never wipe a concurrent session's files.
		_ = os.Remove(sessionDir)
	}
	if err := os.MkdirAll(m.sessionsRoot, 0o700); err != nil {
		closeChildFDs()
		closeParentFDs()
		return nil, httpx.NewError(http.StatusInternalServerError, "session_dir_error", fmt.Sprintf("create sessions root: %v", err))
	}
	if mkErr := os.Mkdir(sessionDir, 0o700); mkErr == nil {
		m.mu.Lock()
		m.inFlightCreated[sessionDir] = true
		m.mu.Unlock()
	} else if errors.Is(mkErr, os.ErrExist) {
		if fi, statErr := os.Stat(sessionDir); statErr != nil || !fi.IsDir() {
			closeChildFDs()
			closeParentFDs()
			return nil, httpx.NewError(http.StatusInternalServerError, "session_dir_error", fmt.Sprintf("session_dir %q exists and is not a directory", sessionDir))
		}
	} else {
		closeChildFDs()
		closeParentFDs()
		return nil, httpx.NewError(http.StatusInternalServerError, "session_dir_error", fmt.Sprintf("create session_dir: %v", mkErr))
	}
	if err := os.Chmod(sessionDir, 0o700); err != nil {
		closeChildFDs()
		closeParentFDs()
		cleanupCreatedDir()
		return nil, httpx.NewError(http.StatusInternalServerError, "session_dir_error", fmt.Sprintf("chmod session_dir: %v", err))
	}
	if hook := m.onAfterSessionDirCreate; hook != nil {
		hook(sessionDir)
	}

	cmd := exec.Command(runnerPath, m.cfg.RunnerArgs...)
	cmd.Dir = absCwd
	cmd.Env = env
	cmd.Stdin = stdinR
	cmd.Stdout = stdoutW
	cmd.Stderr = stderrW
	// Isolate every OAR runner in its own process group (pgid == pid).
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	m.mu.RLock()
	isClosed := m.closed
	m.mu.RUnlock()
	if isClosed {
		closeChildFDs()
		closeParentFDs()
		cleanupCreatedDir()
		return nil, httpx.NewError(http.StatusServiceUnavailable, "manager_closed", "oar manager is shutting down")
	}

	err = cmd.Start()
	// Always close the child ends in the parent immediately after Start so EOF
	// and EPIPE propagate cleanly as soon as the runner exits.
	closeChildFDs()
	if err != nil {
		closeParentFDs()
		cleanupCreatedDir()
		return nil, httpx.NewError(http.StatusInternalServerError, "runner_spawn_failed", fmt.Sprintf("start runner: %v", err))
	}

	sess := newSession(
		sessionID,
		req.ThreadID,
		tun.ID(),
		sessionDir,
		cmd,
		stdinW,
		stdoutR,
		stderrR,
		m.cfg.EventBufferSize,
		m.cfg.MaxLineBytes,
		m.log,
	)

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		sess.Abort(m.cfg.KillGrace)
		cleanupCreatedDir()
		return nil, httpx.NewError(http.StatusServiceUnavailable, "manager_closed", "oar manager is shutting down")
	}
	m.sessions[sessionID] = sess
	delete(m.inFlightCreated, sessionDir)
	releaseInFlightLocked()
	m.mu.Unlock()

	return sess, nil
}

// GetSession returns the registered Session for sessionID if present.
func (m *Manager) GetSession(sessionID string) (*Session, bool) {
	m.mu.RLock()
	s, ok := m.sessions[sessionID]
	m.mu.RUnlock()
	return s, ok
}

// DeleteSession idempotently removes sessionID from the registry, terminates
// its runner process group (SIGTERM -> SIGKILL), and unblocks SSE streams.
// When cleanup == true, only this session's isolated session_dir is removed
// (preserving sibling threads). Unknown or already-deleted session IDs return
// nil cleanly.
func (m *Manager) DeleteSession(sessionID string, cleanup bool) error {
	m.resetMu.RLock()
	defer m.resetMu.RUnlock()

	m.mu.Lock()
	s, ok := m.sessions[sessionID]
	if ok {
		delete(m.sessions, sessionID)
		// Keep sessionDir pinned in inFlightDirs across Abort() so a concurrent
		// DeleteSession(sibling, cleanup=true) never removes sessionDir while this
		// runner process group is still draining.
		m.inFlightDirs[s.sessionDir]++
	}
	m.mu.Unlock()

	if !ok {
		return nil
	}

	if hook := m.onBeforeDeleteAbort; hook != nil {
		hook(sessionID, s.sessionDir)
	}
	s.Abort(m.cfg.KillGrace)

	var rmErr error
	m.mu.Lock()
	if n := m.inFlightDirs[s.sessionDir] - 1; n <= 0 {
		delete(m.inFlightDirs, s.sessionDir)
		delete(m.inFlightCreated, s.sessionDir)
	} else {
		m.inFlightDirs[s.sessionDir] = n
	}
	if cleanup && isWithinPath(s.sessionDir, m.sessionsRoot) && s.sessionDir != m.sessionsRoot {
		inUse := m.inFlightDirs[s.sessionDir] > 0
		if !inUse {
			for _, existing := range m.sessions {
				if existing.sessionDir == s.sessionDir {
					inUse = true
					break
				}
			}
		}
		if !inUse {
			rmErr = os.RemoveAll(s.sessionDir)
		}
	}
	m.mu.Unlock()
	if rmErr != nil {
		return fmt.Errorf("remove session_dir %q: %w", s.sessionDir, rmErr)
	}
	return nil
}

// ActiveCount returns the number of currently running (non-closed) OAR sessions.
func (m *Manager) ActiveCount() int {
	m.mu.RLock()
	defer m.mu.RUnlock()
	count := 0
	for _, s := range m.sessions {
		if !s.IsClosed() {
			count++
		}
	}
	return count
}

func abortSessions(sessions []*Session, killGrace time.Duration) {
	var wg sync.WaitGroup
	for _, s := range sessions {
		wg.Add(1)
		go func(sess *Session) {
			defer wg.Done()
			sess.Abort(killGrace)
		}(s)
	}
	wg.Wait()
}

// Reset terminates all registered OAR runner process groups (SIGTERM -> SIGKILL),
// clears the in-memory session registry, and—when purgeSessionDirs is true—
// removes all child entries beneath SessionsRoot while keeping the Manager open
// for fresh sessions (used when taking over a memory_and_fs forked sandbox).
// Returns the count of previously active (non-closed) sessions terminated.
func (m *Manager) Reset(purgeSessionDirs bool) (int, error) {
	m.resetMu.Lock()
	defer m.resetMu.Unlock()

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return 0, errors.New("oar: manager is closed")
	}
	sessions := make([]*Session, 0, len(m.sessions))
	activeTerminated := 0
	for _, s := range m.sessions {
		if !s.IsClosed() {
			activeTerminated++
		}
		sessions = append(sessions, s)
	}
	clear(m.sessions)
	m.mu.Unlock()

	abortSessions(sessions, m.cfg.KillGrace)

	var errs []error
	if purgeSessionDirs {
		entries, err := os.ReadDir(m.sessionsRoot)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			errs = append(errs, fmt.Errorf("oar: read sessions root %q: %w", m.sessionsRoot, err))
		} else {
			for _, entry := range entries {
				target := filepath.Join(m.sessionsRoot, entry.Name())
				if isWithinPath(target, m.sessionsRoot) && target != m.sessionsRoot {
					if err := os.RemoveAll(target); err != nil {
						errs = append(errs, fmt.Errorf("oar: purge session dir %q: %w", target, err))
					}
				}
			}
		}
	}
	return activeTerminated, errors.Join(errs...)
}

// Close terminates all active OAR runner process groups and unblocks any open
// SSE event streams.
func (m *Manager) Close() error {
	m.resetMu.Lock()
	defer m.resetMu.Unlock()

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return nil
	}
	m.closed = true
	sessions := make([]*Session, 0, len(m.sessions))
	for _, s := range m.sessions {
		sessions = append(sessions, s)
	}
	clear(m.sessions)
	m.mu.Unlock()

	abortSessions(sessions, m.cfg.KillGrace)
	return nil
}

// RegisterRoutes registers all OAR Forward Control Plane endpoints on mux.
// Callers must protect mux with control-plane Bearer authentication middleware.
func (m *Manager) RegisterRoutes(mux *http.ServeMux) {
	mux.HandleFunc("POST /v1/oar/sessions", m.handleCreate)
	mux.HandleFunc("POST /v1/oar/sessions/{session_id}/prompt", m.handleCommand("prompt"))
	mux.HandleFunc("POST /v1/oar/sessions/{session_id}/steer", m.handleCommand("steer"))
	mux.HandleFunc("POST /v1/oar/sessions/{session_id}/compact", m.handleCommand("compact"))
	mux.HandleFunc("POST /v1/oar/sessions/{session_id}/abort", m.handleAbort)
	mux.HandleFunc("GET /v1/oar/sessions/{session_id}/events", m.handleEvents)
	mux.HandleFunc("DELETE /v1/oar/sessions/{session_id}", m.handleDelete)
}

func (m *Manager) handleCreate(w http.ResponseWriter, r *http.Request) {
	var req CreateSessionRequest
	dec := json.NewDecoder(io.LimitReader(r.Body, maxControlCommandBytes))
	if err := dec.Decode(&req); err != nil {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_json", fmt.Sprintf("invalid JSON body: %v", err))
		return
	}

	sess, err := m.CreateSession(req)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}
	httpx.WriteJSON(w, http.StatusCreated, sess.Snapshot())
}

func (m *Manager) handleCommand(cmdType string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sessionID := r.PathValue("session_id")
		sess, ok := m.GetSession(sessionID)
		if !ok {
			httpx.WriteError(w, http.StatusNotFound, "session_not_found", fmt.Sprintf("session %q not found", sessionID))
			return
		}

		rawBody, err := io.ReadAll(io.LimitReader(r.Body, maxControlCommandBytes+1))
		if err != nil {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_body", fmt.Sprintf("read body: %v", err))
			return
		}
		if len(rawBody) > maxControlCommandBytes {
			httpx.WriteError(w, http.StatusRequestEntityTooLarge, "payload_too_large", "command payload exceeds limit")
			return
		}

		trimmed := bytes.TrimSpace(rawBody)
		var payload json.RawMessage
		if len(trimmed) == 0 {
			payload = json.RawMessage(`{}`)
		} else {
			if !json.Valid(trimmed) {
				httpx.WriteError(w, http.StatusBadRequest, "invalid_json", "request body must be valid JSON")
				return
			}
			payload = json.RawMessage(trimmed)
		}

		if err := sess.SendCommand(cmdType, payload); err != nil {
			if errors.Is(err, ErrSessionNotRunning) {
				httpx.WriteError(w, http.StatusConflict, "session_not_running", "oar session has already exited")
				return
			}
			httpx.WriteError(w, http.StatusInternalServerError, "command_failed", err.Error())
			return
		}

		httpx.WriteJSON(w, http.StatusAccepted, AcceptResponse{
			Accepted:  true,
			SessionID: sessionID,
		})
	}
}

func (m *Manager) handleAbort(w http.ResponseWriter, r *http.Request) {
	sessionID := r.PathValue("session_id")
	sess, ok := m.GetSession(sessionID)
	if !ok {
		httpx.WriteError(w, http.StatusNotFound, "session_not_found", fmt.Sprintf("session %q not found", sessionID))
		return
	}

	sess.Abort(m.cfg.KillGrace)
	httpx.WriteJSON(w, http.StatusOK, AbortResponse{
		Aborted:   true,
		SessionID: sessionID,
	})
}

func (m *Manager) handleEvents(w http.ResponseWriter, r *http.Request) {
	sessionID := r.PathValue("session_id")
	sess, ok := m.GetSession(sessionID)
	if !ok {
		httpx.WriteError(w, http.StatusNotFound, "session_not_found", fmt.Sprintf("session %q not found", sessionID))
		return
	}

	cursor, err := parseAfterSeq(r)
	if err != nil {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_param", err.Error())
		return
	}

	flusher, ok := w.(http.Flusher)
	if !ok {
		httpx.WriteError(w, http.StatusInternalServerError, "streaming_unsupported", "response writer does not support flushing")
		return
	}

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
	flusher.Flush()

	ticker := time.NewTicker(m.cfg.SSEKeepaliveInterval)
	defer ticker.Stop()

	for {
		events, notify, closed := sess.ReadSince(cursor)
		for _, ev := range events {
			if err := writeSSEEvent(w, ev); err != nil {
				return
			}
			cursor = ev.Seq
		}
		if len(events) > 0 {
			flusher.Flush()
		}
		if closed {
			return
		}

		select {
		case <-notify:
		case <-ticker.C:
			if _, err := io.WriteString(w, ": keepalive\n\n"); err != nil {
				return
			}
			flusher.Flush()
		case <-r.Context().Done():
			return
		}
	}
}

func (m *Manager) handleDelete(w http.ResponseWriter, r *http.Request) {
	sessionID := r.PathValue("session_id")
	cleanup := false
	if raw := r.URL.Query().Get("cleanup"); raw != "" {
		v, err := strconv.ParseBool(raw)
		if err != nil {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_param", "cleanup must be true or false")
			return
		}
		cleanup = v
	}

	if err := m.DeleteSession(sessionID, cleanup); err != nil {
		httpx.WriteError(w, http.StatusInternalServerError, "session_delete_failed", err.Error())
		return
	}
	httpx.WriteJSON(w, http.StatusOK, DeleteResponse{
		Deleted:   true,
		SessionID: sessionID,
	})
}

// parseAfterSeq extracts the SSE replay cursor; the explicit after_seq query
// parameter takes precedence over the standard Last-Event-ID header.
func parseAfterSeq(r *http.Request) (uint64, error) {
	raw := strings.TrimSpace(r.URL.Query().Get("after_seq"))
	if raw == "" {
		raw = strings.TrimSpace(r.Header.Get("Last-Event-ID"))
	}
	if raw == "" {
		return 0, nil
	}
	v, err := strconv.ParseUint(raw, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("invalid after_seq / Last-Event-ID %q", raw)
	}
	return v, nil
}

func writeSSEEvent(w io.Writer, ev Event) error {
	_, err := fmt.Fprintf(w, "id: %d\nevent: %s\ndata: %s\n\n", ev.Seq, ev.Type, ev.Data)
	return err
}

func validateCallerEnv(env map[string]string, forbidden map[string]struct{}) error {
	for k, v := range env {
		if k == "" || strings.ContainsAny(k, "=\x00") {
			return fmt.Errorf("invalid env variable key %q", k)
		}
		if strings.ContainsRune(v, '\x00') {
			return fmt.Errorf("env variable %q contains NUL byte", k)
		}
		if _, blocked := forbidden[k]; blocked {
			return fmt.Errorf("env variable %s is forbidden", k)
		}
	}
	return nil
}

type runnerEnvInput struct {
	sessionID        string
	threadID         string
	sessionDir       string
	oarRuntime       string
	harnessSessionID string
	tunnelID         string
	tokenFile        string
	proxyURL         string
	callerEnv        map[string]string
	forbiddenEnv     map[string]struct{}
}

func buildRunnerEnv(in runnerEnvInput) []string {
	merged := make(map[string]string, 16+len(in.callerEnv))

	// Inherit only minimal safe base variables from the daemon process.
	for _, k := range safeInheritedEnvVars {
		if v, ok := os.LookupEnv(k); ok {
			merged[k] = v
		}
	}

	// Merge caller-supplied env before authoritative Kaly wiring vars so
	// callers cannot override tunnel token paths, session_dir, or proxy URLs.
	for k, v := range in.callerEnv {
		if _, blocked := in.forbiddenEnv[k]; blocked {
			continue
		}
		merged[k] = v
	}

	merged["KALY_THREAD_ID"] = in.threadID
	merged["KALY_SESSION_ID"] = in.sessionID
	merged["KALY_OAR_SESSION_DIR"] = in.sessionDir
	if in.oarRuntime != "" {
		merged["KALY_OAR_RUNTIME"] = in.oarRuntime
	}
	if in.harnessSessionID != "" {
		merged["KALY_HARNESS_SESSION_ID"] = in.harnessSessionID
	}
	merged["KALY_TUNNEL_ID"] = in.tunnelID
	merged["KALY_TUNNEL_TOKEN_FILE"] = in.tokenFile
	merged["KALY_PROXY_URL"] = in.proxyURL
	merged["KALY_MCP_BASE_URL"] = in.proxyURL + "/mcp"
	merged["KALY_MCP_RUNTIME_URL"] = in.proxyURL + "/mcp/runtime"
	merged["OPENAI_BASE_URL"] = in.proxyURL + "/llm/openai"
	merged["ANTHROPIC_BASE_URL"] = in.proxyURL + "/llm/anthropic"
	merged["GEMINI_BASE_URL"] = in.proxyURL + "/llm/gemini"

	// Defense-in-depth: never leak forbidden variables (such as control tokens) to child runners.
	for k := range in.forbiddenEnv {
		delete(merged, k)
	}

	keys := slices.Sorted(maps.Keys(merged))
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+"="+merged[k])
	}
	return out
}

func ensureOutsideHome(absPath string) error {
	rawHome := strings.TrimSpace(os.Getenv("HOME"))
	if rawHome == "" {
		return nil
	}
	absHome, err := filepath.Abs(rawHome)
	if err != nil {
		return fmt.Errorf("oar: resolve HOME %q: %w", rawHome, err)
	}
	absHome = filepath.Clean(absHome)

	if isPathInsideHome(absPath, absHome) {
		return fmt.Errorf("oar: path %q must reside strictly outside $HOME (%q)", absPath, absHome)
	}

	realTarget := resolvePathWithMissingTail(absPath)
	realHome := resolvePathWithMissingTail(absHome)
	if isPathInsideHome(realTarget, realHome) {
		return fmt.Errorf("oar: resolved path %q must reside strictly outside $HOME (%q)", realTarget, realHome)
	}
	return nil
}

func isPathInsideHome(candidate, home string) bool {
	c := filepath.Clean(candidate)
	h := filepath.Clean(home)
	// Some minimal containers set HOME="/"; only reject "/" itself rather than
	// every path on the root filesystem.
	if h == string(filepath.Separator) {
		return c == h
	}
	return isWithinPath(c, h)
}

// resolvePathWithMissingTail resolves symlinks along the deepest existing
// ancestor of absPath and reattaches any not-yet-created suffix components.
func resolvePathWithMissingTail(absPath string) string {
	clean := filepath.Clean(absPath)
	cur := clean
	var tail []string
	for {
		resolved, err := filepath.EvalSymlinks(cur)
		if err == nil {
			for i := len(tail) - 1; i >= 0; i-- {
				resolved = filepath.Join(resolved, tail[i])
			}
			return filepath.Clean(resolved)
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return clean
		}
		tail = append(tail, filepath.Base(cur))
		cur = parent
	}
}

// isWithinPath reports whether candidate equals base or lies beneath base.
func isWithinPath(candidate, base string) bool {
	rel, err := filepath.Rel(filepath.Clean(base), filepath.Clean(candidate))
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}
