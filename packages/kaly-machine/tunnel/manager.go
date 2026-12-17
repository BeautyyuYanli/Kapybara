package tunnel

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
)

const (
	defaultGraceWindow        = 30 * time.Second
	defaultPendingWaitTimeout = 5 * time.Second
	defaultPingInterval       = 20 * time.Second
	defaultPingTimeout        = 10 * time.Second

	tunnelIDBytes    = 16 // 128-bit -> 32 lowercase hex chars
	tunnelTokenBytes = 32 // 256-bit -> 64 lowercase hex chars

	maxCreateBodyBytes = 1 << 20 // 1 MiB cap for optional diagnostic metadata JSON
)

var (
	// ErrTunnelClosed indicates the tunnel (or its owning Manager) has been
	// deleted, expired after reconnect grace, or shut down.
	ErrTunnelClosed = errors.New("tunnel closed")
	// ErrTunnelUnavailable indicates no Reverse-H2 stream became ready within PendingWaitTimeout.
	ErrTunnelUnavailable = errors.New("tunnel unavailable")
	// ErrTunnelDisconnected indicates an in-flight H2 request failed due to stream disconnect or reset.
	ErrTunnelDisconnected = errors.New("tunnel disconnected")
)

// Config configures a tunnel Manager.
type Config struct {
	// RuntimeDir is the base directory where per-tunnel 0600 token files are
	// persisted at <RuntimeDir>/tunnels/<tunnel_id>/token. Normalized via
	// filepath.Abs during NewManager so TokenFilePath is always absolute.
	RuntimeDir string
	// ProxyURL returns the effective local loopback HTTP proxy URL (e.g.
	// "http://127.0.0.1:8781") reported by POST /v1/tunnels. Using a function
	// allows ephemeral :0 bindings to resolve after listener startup.
	ProxyURL func() string
	// ProxyUDS is the optional local Unix domain socket path reported by
	// POST /v1/tunnels.
	ProxyUDS string
	// GraceWindow bounds how long a tunnel survives after an unexpected WS drop
	// while waiting for Worker reconnection. Defaults to 30s.
	GraceWindow time.Duration
	// PendingWaitTimeout bounds how long local proxy requests block waiting for
	// an initial or reconnecting Reverse-H2 stream before returning 503.
	// Defaults to 5s.
	PendingWaitTimeout time.Duration
	// PingInterval is the WebSocket keepalive ping cadence. Defaults to 20s.
	PingInterval time.Duration
	// PingTimeout bounds waiting for each WebSocket pong. Defaults to 10s.
	PingTimeout time.Duration
	// Logger receives diagnostic logs. Defaults to log.Default().
	Logger *log.Logger
}

// CreateRequest carries optional diagnostic metadata for POST /v1/tunnels.
type CreateRequest struct {
	ThreadID  string `json:"thread_id,omitempty"`
	MachineID string `json:"machine_id,omitempty"`
}

// CreateResponse is returned by POST /v1/tunnels. Plaintext tunnel_token is
// unconditionally omitted from HTTP responses.
type CreateResponse struct {
	TunnelID  string `json:"tunnel_id"`
	TokenFile string `json:"token_file"`
	ProxyURL  string `json:"proxy_url"`
	ProxyUDS  string `json:"proxy_uds"`
	CreatedAt string `json:"created_at"`
}

// DeleteResponse is returned by DELETE /v1/tunnels/{tunnel_id}.
type DeleteResponse struct {
	Deleted  bool   `json:"deleted"`
	TunnelID string `json:"tunnel_id"`
}

// Manager owns the registry of active TransportTunnels indexed by tunnel_id and
// by SHA-256 hash of tunnel_token. All exported methods are concurrency-safe.
//
// Lock ordering invariant: whenever both Manager.mu and Tunnel.mu must be held,
// Manager.mu is always acquired first. New stream handlers also register with
// Manager.wg while holding Manager.mu.RLock() after checking !Manager.closed so
// wg.Add(1) strictly precedes Manager.Close's wg.Wait().
type Manager struct {
	cfg Config
	log *log.Logger

	baseCtx    context.Context
	baseCancel context.CancelFunc
	wg         sync.WaitGroup

	mu          sync.RWMutex
	byID        map[string]*Tunnel
	byTokenHash map[[32]byte]*Tunnel
	closed      bool

	// fsMu serializes per-tunnel token file creation (RLock) against Reset's
	// orphaned token directory sweep (Lock) so concurrent Create+Reset is race-free.
	fsMu sync.RWMutex

	// Test-only hook invoked right before wg.Done() inside serveStream for deterministic
	// dual Close() m.wg.Wait() verification inside package tunnel tests.
	onBeforeStreamDone func()
}

// NewManager validates cfg, normalizes cfg.RuntimeDir to an absolute path,
// prepares <RuntimeDir>/tunnels with 0700 permissions, and initializes an empty
// tunnel Manager.
func NewManager(cfg Config) (*Manager, error) {
	if cfg.RuntimeDir == "" {
		return nil, errors.New("tunnel: RuntimeDir is required")
	}
	absRuntimeDir, err := filepath.Abs(cfg.RuntimeDir)
	if err != nil {
		return nil, fmt.Errorf("tunnel: resolve RuntimeDir %q: %w", cfg.RuntimeDir, err)
	}
	cfg.RuntimeDir = absRuntimeDir

	if cfg.GraceWindow <= 0 {
		cfg.GraceWindow = defaultGraceWindow
	}
	if cfg.PendingWaitTimeout <= 0 {
		cfg.PendingWaitTimeout = defaultPendingWaitTimeout
	}
	if cfg.PingInterval <= 0 {
		cfg.PingInterval = defaultPingInterval
	}
	if cfg.PingTimeout <= 0 {
		cfg.PingTimeout = defaultPingTimeout
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}

	tunnelsDir := filepath.Join(cfg.RuntimeDir, "tunnels")
	if err := os.MkdirAll(tunnelsDir, 0o700); err != nil {
		return nil, fmt.Errorf("tunnel: prepare tunnels dir %q: %w", tunnelsDir, err)
	}
	if err := os.Chmod(tunnelsDir, 0o700); err != nil {
		return nil, fmt.Errorf("tunnel: chmod tunnels dir %q: %w", tunnelsDir, err)
	}

	baseCtx, baseCancel := context.WithCancel(context.Background())
	return &Manager{
		cfg:         cfg,
		log:         logger,
		baseCtx:     baseCtx,
		baseCancel:  baseCancel,
		byID:        make(map[string]*Tunnel),
		byTokenHash: make(map[[32]byte]*Tunnel),
	}, nil
}

// Create allocates a new Tunnel with a CSPRNG tunnel_id and tunnel_token,
// writes the token atomically (0600) to disk, indexes only its SHA-256 digest
// in memory, and returns the registered Tunnel. Returns ErrTunnelClosed if the
// Manager has already been closed.
func (m *Manager) Create(_ CreateRequest) (*Tunnel, error) {
	id, err := httpx.RandomHex(tunnelIDBytes)
	if err != nil {
		return nil, fmt.Errorf("tunnel: generate tunnel_id: %w", err)
	}
	token, err := httpx.RandomHex(tunnelTokenBytes)
	if err != nil {
		return nil, fmt.Errorf("tunnel: generate tunnel_token: %w", err)
	}
	tokenHash := sha256.Sum256([]byte(token))

	m.fsMu.RLock()
	m.mu.RLock()
	if m.closed {
		m.mu.RUnlock()
		m.fsMu.RUnlock()
		return nil, ErrTunnelClosed
	}
	m.mu.RUnlock()
	tunnelDir := filepath.Join(m.cfg.RuntimeDir, "tunnels", id)
	tokenFile, err := writeTokenFileAtomic(tunnelDir, token)
	if err != nil {
		m.fsMu.RUnlock()
		return nil, err
	}
	// Drop local plaintext reference immediately; only tokenHash is retained.
	token = ""

	t := &Tunnel{
		id:          id,
		tokenHash:   tokenHash,
		tokenFile:   tokenFile,
		tunnelDir:   tunnelDir,
		createdAt:   time.Now().UTC(),
		mgr:         m,
		readyCh:     make(chan struct{}),
		readyClosed: false,
	}

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		_ = os.RemoveAll(tunnelDir)
		m.fsMu.RUnlock()
		return nil, ErrTunnelClosed
	}
	m.byID[id] = t
	m.byTokenHash[tokenHash] = t
	m.mu.Unlock()
	m.fsMu.RUnlock()

	return t, nil
}

// LookupByID returns the registered Tunnel for tunnelID if present and open.
func (m *Manager) LookupByID(tunnelID string) (*Tunnel, bool) {
	m.mu.RLock()
	t, ok := m.byID[tunnelID]
	m.mu.RUnlock()
	if !ok || t.IsClosed() {
		return nil, false
	}
	return t, true
}

// LookupByTokenHash returns the registered Tunnel matching the SHA-256 digest
// of a presented tunnel_token if present and open.
func (m *Manager) LookupByTokenHash(hash [32]byte) (*Tunnel, bool) {
	m.mu.RLock()
	t, ok := m.byTokenHash[hash]
	m.mu.RUnlock()
	if !ok || t.IsClosed() {
		return nil, false
	}
	return t, true
}

// Delete idempotently destroys the tunnel identified by tunnelID, tearing down
// any active WebSocket/H2 connection, invalidating byTokenHash, and removing
// its 0600 token directory from disk. Sibling tunnels are untouched.
func (m *Manager) Delete(tunnelID string) error {
	m.fsMu.RLock()
	defer m.fsMu.RUnlock()

	m.mu.Lock()
	t, ok := m.byID[tunnelID]
	if ok {
		delete(m.byID, t.id)
		delete(m.byTokenHash, t.tokenHash)
	}
	m.mu.Unlock()

	if !ok {
		return nil
	}
	t.closeAndTeardown()
	if err := os.RemoveAll(t.tunnelDir); err != nil {
		return fmt.Errorf("tunnel: remove dir %q: %w", t.tunnelDir, err)
	}
	return nil
}

// expireGrace destroys t only if it is still registered, disconnected, and at
// expectedGen (preventing a stale grace timer from removing a reconnected gen).
func (m *Manager) expireGrace(t *Tunnel, expectedGen uint64) {
	// Acquire fsMu.RLock before m.mu.Lock (preserving lock order fsMu -> Manager.mu -> Tunnel.mu)
	// so Close() cannot return before t.tunnelDir/token is removed from disk.
	m.fsMu.RLock()
	defer m.fsMu.RUnlock()

	m.mu.Lock()
	cur, ok := m.byID[t.id]
	if !ok || cur != t {
		m.mu.Unlock()
		return
	}

	t.mu.Lock()
	if t.closed || t.gen != expectedGen || t.cc != nil {
		t.mu.Unlock()
		m.mu.Unlock()
		return
	}
	cancel, cc := t.closeLocked()
	t.mu.Unlock()

	delete(m.byID, t.id)
	delete(m.byTokenHash, t.tokenHash)
	m.mu.Unlock()

	teardownConn(cancel, cc)
	if err := os.RemoveAll(t.tunnelDir); err != nil {
		m.log.Printf("tunnel: failed removing expired tunnel dir %s: %v", t.tunnelDir, err)
	}
}

// ActiveCount returns the number of currently registered open tunnels.
func (m *Manager) ActiveCount() int {
	m.mu.RLock()
	defer m.mu.RUnlock()
	count := 0
	for _, t := range m.byID {
		if !t.IsClosed() {
			count++
		}
	}
	return count
}

// Reset revokes all active tunnels, cancels cloned WS/H2 streams and reconnect
// grace timers, clears byID and byTokenHash, and removes all 0600 token
// directories under <RuntimeDir>/tunnels/* while keeping the Manager open for
// subsequent tunnels (used after a memory_and_fs sandbox fork).
func (m *Manager) Reset() (int, error) {
	m.fsMu.Lock()
	defer m.fsMu.Unlock()

	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return 0, ErrTunnelClosed
	}
	tunnels := make([]*Tunnel, 0, len(m.byID))
	for _, t := range m.byID {
		tunnels = append(tunnels, t)
	}
	clear(m.byID)
	clear(m.byTokenHash)
	m.mu.Unlock()

	var errs []error
	for _, t := range tunnels {
		t.closeAndTeardown()
		if err := os.RemoveAll(t.tunnelDir); err != nil {
			errs = append(errs, fmt.Errorf("tunnel: remove dir %q: %w", t.tunnelDir, err))
		}
	}

	tunnelsDir := filepath.Join(m.cfg.RuntimeDir, "tunnels")
	entries, err := os.ReadDir(tunnelsDir)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		errs = append(errs, fmt.Errorf("tunnel: read tunnels dir %q: %w", tunnelsDir, err))
	} else {
		for _, entry := range entries {
			target := filepath.Join(tunnelsDir, entry.Name())
			if err := os.RemoveAll(target); err != nil {
				errs = append(errs, fmt.Errorf("tunnel: remove stale dir %q: %w", target, err))
			}
		}
	}
	return len(tunnels), errors.Join(errs...)
}

// Close shuts down the Manager, closing every active tunnel, canceling all
// Reverse-H2 WebSocket loops, removing all token directories, and waiting for
// active stream goroutines to exit.
func (m *Manager) Close() error {
	m.fsMu.Lock()
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		m.fsMu.Unlock()
		m.wg.Wait()
		return nil
	}
	m.closed = true
	tunnels := make([]*Tunnel, 0, len(m.byID))
	for _, t := range m.byID {
		tunnels = append(tunnels, t)
	}
	clear(m.byID)
	clear(m.byTokenHash)
	m.mu.Unlock()

	m.baseCancel()

	var errs []error
	for _, t := range tunnels {
		t.closeAndTeardown()
		if err := os.RemoveAll(t.tunnelDir); err != nil {
			errs = append(errs, fmt.Errorf("tunnel: remove dir %q: %w", t.tunnelDir, err))
		}
	}
	m.fsMu.Unlock()

	m.wg.Wait()
	return errors.Join(errs...)
}

// RegisterRoutes registers the Forward Control Plane tunnel endpoints on mux.
// Callers must wrap mux with control-plane Bearer authentication middleware.
func (m *Manager) RegisterRoutes(mux *http.ServeMux) {
	mux.HandleFunc("POST /v1/tunnels", m.handleCreate)
	mux.HandleFunc("GET /v1/tunnels/{tunnel_id}/stream", m.handleStream)
	mux.HandleFunc("DELETE /v1/tunnels/{tunnel_id}", m.handleDelete)
}

func (m *Manager) handleCreate(w http.ResponseWriter, r *http.Request) {
	var req CreateRequest
	if r.Body != nil {
		limited := io.LimitReader(r.Body, maxCreateBodyBytes)
		dec := json.NewDecoder(limited)
		if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_json", fmt.Sprintf("invalid request JSON: %v", err))
			return
		}
	}

	t, err := m.Create(req)
	if err != nil {
		if errors.Is(err, ErrTunnelClosed) {
			httpx.WriteError(w, http.StatusServiceUnavailable, "manager_closed", "tunnel manager is shutting down")
			return
		}
		httpx.WriteError(w, http.StatusInternalServerError, "tunnel_create_failed", err.Error())
		return
	}

	proxyURL := ""
	if m.cfg.ProxyURL != nil {
		proxyURL = m.cfg.ProxyURL()
	}

	httpx.WriteJSON(w, http.StatusCreated, CreateResponse{
		TunnelID:  t.id,
		TokenFile: t.tokenFile,
		ProxyURL:  proxyURL,
		ProxyUDS:  m.cfg.ProxyUDS,
		CreatedAt: t.createdAt.Format(time.RFC3339),
	})
}

func (m *Manager) handleStream(w http.ResponseWriter, r *http.Request) {
	tunnelID := r.PathValue("tunnel_id")
	t, ok := m.LookupByID(tunnelID)
	if !ok {
		httpx.WriteError(w, http.StatusNotFound, "tunnel_not_found", fmt.Sprintf("tunnel %q not found", tunnelID))
		return
	}
	t.serveStream(w, r)
}

func (m *Manager) handleDelete(w http.ResponseWriter, r *http.Request) {
	tunnelID := r.PathValue("tunnel_id")
	if err := m.Delete(tunnelID); err != nil {
		httpx.WriteError(w, http.StatusInternalServerError, "tunnel_delete_failed", err.Error())
		return
	}
	httpx.WriteJSON(w, http.StatusOK, DeleteResponse{
		Deleted:  true,
		TunnelID: tunnelID,
	})
}

// writeTokenFileAtomic creates tunnelDir with 0700 permissions and atomically
// writes token to <tunnelDir>/token with 0600 permissions via temp file + Sync
// + Rename, removing tunnelDir on failure.
func writeTokenFileAtomic(tunnelDir, token string) (string, error) {
	if err := os.MkdirAll(tunnelDir, 0o700); err != nil {
		return "", fmt.Errorf("tunnel: create dir %q: %w", tunnelDir, err)
	}
	if err := os.Chmod(tunnelDir, 0o700); err != nil {
		_ = os.RemoveAll(tunnelDir)
		return "", fmt.Errorf("tunnel: chmod dir %q: %w", tunnelDir, err)
	}

	tmp, err := os.CreateTemp(tunnelDir, ".token-*")
	if err != nil {
		_ = os.RemoveAll(tunnelDir)
		return "", fmt.Errorf("tunnel: create temp token file: %w", err)
	}
	tmpPath := tmp.Name()
	cleanup := func() {
		_ = tmp.Close()
		_ = os.RemoveAll(tunnelDir)
	}

	if err := tmp.Chmod(0o600); err != nil {
		cleanup()
		return "", fmt.Errorf("tunnel: chmod temp token file: %w", err)
	}
	if _, err := tmp.WriteString(token); err != nil {
		cleanup()
		return "", fmt.Errorf("tunnel: write temp token file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		cleanup()
		return "", fmt.Errorf("tunnel: sync temp token file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		_ = os.RemoveAll(tunnelDir)
		return "", fmt.Errorf("tunnel: close temp token file: %w", err)
	}

	finalPath := filepath.Join(tunnelDir, "token")
	if err := os.Rename(tmpPath, finalPath); err != nil {
		_ = os.RemoveAll(tunnelDir)
		return "", fmt.Errorf("tunnel: rename token file: %w", err)
	}
	return finalPath, nil
}
