package tunnel_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

// dialReverseH2Worker connects as a simulated kaly-worker to
// GET /v1/tunnels/{tunnel_id}/stream and serves an HTTP/2 server (h2c) inside
// the binary WebSocket connection.
func dialReverseH2Worker(
	t *testing.T,
	wsURL string,
	handler http.Handler,
) (closeConn func(), done <-chan struct{}) {
	t.Helper()

	ctx, cancel := context.WithCancel(context.Background())
	wsConn, _, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		CompressionMode: websocket.CompressionDisabled,
	})
	if err != nil {
		cancel()
		t.Fatalf("worker websocket.Dial(%s): %v", wsURL, err)
	}

	netConn := websocket.NetConn(ctx, wsConn, websocket.MessageBinary)
	finished := make(chan struct{})
	h2Srv := &http2.Server{}

	go func() {
		defer close(finished)
		h2Srv.ServeConn(netConn, &http2.ServeConnOpts{
			Handler: handler,
		})
	}()

	var once sync.Once
	closeFn := func() {
		once.Do(func() {
			cancel()
			_ = wsConn.CloseNow()
			_ = netConn.Close()
			<-finished
		})
	}
	t.Cleanup(closeFn)
	return closeFn, finished
}

func TestTunnelCRUDTokenFileAndSHA256Lookup(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir: runtimeDir,
		ProxyURL:   func() string { return "http://127.0.0.1:18781" },
		ProxyUDS:   filepath.Join(runtimeDir, "proxy.sock"),
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	// Create tunnel #1.
	resp, err := http.Post(srv.URL+"/v1/tunnels", "application/json", strings.NewReader(`{"thread_id":"thr_1","machine_id":"mch_1"}`))
	if err != nil {
		t.Fatalf("POST /v1/tunnels: %v", err)
	}
	rawBody, err := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if err != nil {
		t.Fatalf("read create body: %v", err)
	}
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("status=%d body=%s", resp.StatusCode, rawBody)
	}

	var createResp tunnel.CreateResponse
	if err := json.Unmarshal(rawBody, &createResp); err != nil {
		t.Fatalf("unmarshal create response: %v", err)
	}
	if len(createResp.TunnelID) != 32 {
		t.Fatalf("expected 32-hex tunnel_id, got %q", createResp.TunnelID)
	}
	if _, err := hex.DecodeString(createResp.TunnelID); err != nil {
		t.Fatalf("tunnel_id not hex: %v", err)
	}
	if !filepath.IsAbs(createResp.TokenFile) {
		t.Fatalf("expected absolute token_file path, got %q", createResp.TokenFile)
	}
	if createResp.ProxyURL != "http://127.0.0.1:18781" {
		t.Fatalf("unexpected proxy_url: %q", createResp.ProxyURL)
	}
	if createResp.ProxyUDS != filepath.Join(runtimeDir, "proxy.sock") {
		t.Fatalf("unexpected proxy_uds: %q", createResp.ProxyUDS)
	}

	// Verify 0700 directory and 0600 token file permissions.
	dirInfo, err := os.Stat(filepath.Dir(createResp.TokenFile))
	if err != nil {
		t.Fatalf("stat token dir: %v", err)
	}
	if got := dirInfo.Mode().Perm(); got != 0o700 {
		t.Fatalf("expected 0700 tunnel dir mode, got %04o", got)
	}
	fileInfo, err := os.Stat(createResp.TokenFile)
	if err != nil {
		t.Fatalf("stat token file: %v", err)
	}
	if got := fileInfo.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected 0600 token file mode, got %04o", got)
	}

	tokenBytes, err := os.ReadFile(createResp.TokenFile)
	if err != nil {
		t.Fatalf("read token file: %v", err)
	}
	tokenStr := string(tokenBytes)
	if len(tokenStr) != 64 {
		t.Fatalf("expected 64-hex token, got len=%d", len(tokenStr))
	}
	if _, err := hex.DecodeString(tokenStr); err != nil {
		t.Fatalf("token not hex: %v", err)
	}
	// Plaintext token MUST NEVER appear in the HTTP response body.
	if strings.Contains(string(rawBody), tokenStr) || strings.Contains(string(rawBody), "tunnel_token") {
		t.Fatalf("plaintext tunnel_token leaked in HTTP create response: %s", rawBody)
	}

	// Verify SHA-256 lookup finds tunnel #1.
	hash1 := sha256.Sum256(tokenBytes)
	found, ok := mgr.LookupByTokenHash(hash1)
	if !ok || found.ID() != createResp.TunnelID {
		t.Fatalf("LookupByTokenHash failed: ok=%v", ok)
	}

	// Create sibling tunnel #2 (with empty body) and ensure deleting #1 does not affect #2.
	resp2, err := http.Post(srv.URL+"/v1/tunnels", "application/json", nil)
	if err != nil {
		t.Fatalf("POST sibling tunnel: %v", err)
	}
	var createResp2 tunnel.CreateResponse
	if err := json.NewDecoder(resp2.Body).Decode(&createResp2); err != nil {
		t.Fatalf("decode sibling response: %v", err)
	}
	_ = resp2.Body.Close()
	token2Bytes, err := os.ReadFile(createResp2.TokenFile)
	if err != nil {
		t.Fatalf("read sibling token file: %v", err)
	}
	hash2 := sha256.Sum256(token2Bytes)

	// Delete tunnel #1 twice (idempotent).
	for i := range 2 {
		req, _ := http.NewRequest(http.MethodDelete, srv.URL+"/v1/tunnels/"+createResp.TunnelID, nil)
		delResp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("DELETE attempt %d: %v", i, err)
		}
		var dr tunnel.DeleteResponse
		if err := json.NewDecoder(delResp.Body).Decode(&dr); err != nil {
			t.Fatalf("decode delete response: %v", err)
		}
		_ = delResp.Body.Close()
		if delResp.StatusCode != http.StatusOK || !dr.Deleted || dr.TunnelID != createResp.TunnelID {
			t.Fatalf("unexpected delete response on attempt %d: status=%d %+v", i, delResp.StatusCode, dr)
		}
	}

	// Verify #1 is revoked and deleted from disk, while #2 remains intact.
	if _, ok := mgr.LookupByTokenHash(hash1); ok {
		t.Fatal("deleted tunnel still present in byTokenHash")
	}
	if _, err := os.Stat(createResp.TokenFile); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected token file removed, stat err=%v", err)
	}
	if _, ok := mgr.LookupByTokenHash(hash2); !ok {
		t.Fatal("sibling tunnel was unexpectedly invalidated")
	}
	if _, err := os.Stat(createResp2.TokenFile); err != nil {
		t.Fatalf("sibling token file unexpectedly removed: %v", err)
	}

	// Stream on unknown/deleted tunnel returns 404 tunnel_not_found.
	streamResp, err := http.Get(srv.URL + "/v1/tunnels/" + createResp.TunnelID + "/stream")
	if err != nil {
		t.Fatalf("GET deleted stream: %v", err)
	}
	var errBody map[string]string
	_ = json.NewDecoder(streamResp.Body).Decode(&errBody)
	_ = streamResp.Body.Close()
	if streamResp.StatusCode != http.StatusNotFound || errBody["error"] != "tunnel_not_found" {
		t.Fatalf("expected 404 tunnel_not_found for deleted tunnel stream, got status=%d body=%v", streamResp.StatusCode, errBody)
	}

	// Invalid JSON body returns 400 invalid_json.
	badResp, err := http.Post(srv.URL+"/v1/tunnels", "application/json", strings.NewReader("{bad"))
	if err != nil {
		t.Fatalf("POST invalid json: %v", err)
	}
	var badBody map[string]string
	_ = json.NewDecoder(badResp.Body).Decode(&badBody)
	_ = badResp.Body.Close()
	if badResp.StatusCode != http.StatusBadRequest || badBody["error"] != "invalid_json" {
		t.Fatalf("expected 400 invalid_json, got status=%d body=%v", badResp.StatusCode, badBody)
	}
}

func TestReverseH2MultiplexingReconnectGraceGenFencingAndKeepalive(t *testing.T) {
	runtimeDir := t.TempDir()
	const (
		graceWindow  = 180 * time.Millisecond
		pingInterval = 50 * time.Millisecond
		pingTimeout  = 80 * time.Millisecond
	)
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         runtimeDir,
		GraceWindow:        graceWindow,
		PendingWaitTimeout: 1500 * time.Millisecond,
		PingInterval:       pingInterval,
		PingTimeout:        pingTimeout,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	tun, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_h2"})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"

	// 1. Concurrent multiplexed H2 streams on gen=1.
	inflightStarted := make(chan struct{})
	blockInflight := make(chan struct{})
	var inflightCalls atomic.Int32

	workerHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/echo":
			body, _ := io.ReadAll(r.Body)
			w.Header().Set("X-Gen-Test", "ok")
			_, _ = fmt.Fprintf(w, "echo:%s", string(body))
		case "/block":
			inflightCalls.Add(1)
			close(inflightStarted)
			select {
			case <-blockInflight:
			case <-r.Context().Done():
			}
		default:
			http.NotFound(w, r)
		}
	})

	closeWorker1, _ := dialReverseH2Worker(t, wsURL, workerHandler)
	waitUntil(t, 2*time.Second, func() bool { return tun.IsConnected() && tun.Generation() == 1 })

	// Verify healthy peer survives multiple keepalive ping intervals (3+ pings).
	time.Sleep(180 * time.Millisecond)
	if !tun.IsConnected() || tun.Generation() != 1 {
		t.Fatalf("healthy tunnel dropped across keepalive pings: connected=%v gen=%d", tun.IsConnected(), tun.Generation())
	}

	// Fire 8 concurrent requests over the single WebSocket H2 tunnel.
	var wg sync.WaitGroup
	for i := range 8 {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			payload := fmt.Sprintf("msg-%d", idx)
			req, _ := http.NewRequest(http.MethodPost, "http://kaly-transport.internal/echo", bytes.NewBufferString(payload))
			resp, err := tun.RoundTrip(req)
			if err != nil {
				t.Errorf("concurrent RoundTrip %d: %v", idx, err)
				return
			}
			body, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if string(body) != "echo:"+payload {
				t.Errorf("concurrent %d: got %q want %q", idx, body, "echo:"+payload)
			}
		}(i)
	}
	wg.Wait()

	// 2. Drop WS while a request is in flight -> MUST return ErrTunnelDisconnected with ZERO retry.
	inflightErrCh := make(chan error, 1)
	go func() {
		req, _ := http.NewRequest(http.MethodPost, "http://kaly-transport.internal/block", strings.NewReader("side-effect"))
		resp, err := tun.RoundTrip(req)
		if resp != nil {
			_ = resp.Body.Close()
		}
		inflightErrCh <- err
	}()

	<-inflightStarted
	closeWorker1()
	close(blockInflight)

	select {
	case err := <-inflightErrCh:
		if !errors.Is(err, tunnel.ErrTunnelDisconnected) {
			t.Fatalf("expected ErrTunnelDisconnected on in-flight drop, got: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for in-flight request failure")
	}
	if got := inflightCalls.Load(); got != 1 {
		t.Fatalf("expected exactly 1 call (zero auto-retry), got %d", got)
	}

	// Wait for tunnel to enter disconnected grace window.
	waitUntil(t, 2*time.Second, func() bool { return !tun.IsConnected() && !tun.IsClosed() })

	// 3. Issue a new request during reconnect grace; reconnect worker mid-wait (gen++ -> 2).
	waitRespCh := make(chan string, 1)
	waitErrCh := make(chan error, 1)
	go func() {
		req, _ := http.NewRequest(http.MethodPost, "http://kaly-transport.internal/echo", strings.NewReader("after-reconnect"))
		resp, err := tun.RoundTrip(req)
		if err != nil {
			waitErrCh <- err
			return
		}
		b, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		waitRespCh <- string(b)
	}()

	time.Sleep(50 * time.Millisecond)
	_, done2 := dialReverseH2Worker(t, wsURL, workerHandler)

	select {
	case err := <-waitErrCh:
		t.Fatalf("request during grace window failed: %v", err)
	case body := <-waitRespCh:
		if body != "echo:after-reconnect" {
			t.Fatalf("unexpected body after reconnect: %q", body)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for request across reconnect")
	}
	if tun.Generation() != 2 {
		t.Fatalf("expected gen=2 after reconnect, got %d", tun.Generation())
	}

	// Sleep past gen=1's grace window to ensure gen=1's timer cannot destroy gen=2.
	time.Sleep(graceWindow + 60*time.Millisecond)
	if !tun.IsConnected() || tun.IsClosed() || tun.Generation() != 2 {
		t.Fatalf("gen=2 unexpectedly torn down after gen=1 grace window: connected=%v closed=%v gen=%d",
			tun.IsConnected(), tun.IsClosed(), tun.Generation())
	}

	// 4. Superseding reconnect (gen=3 while gen=2 is live):
	//    - superseded gen=2 stream (done2) MUST close promptly
	//    - waiting past GraceWindow MUST NOT tear down gen=3
	_, _ = dialReverseH2Worker(t, wsURL, workerHandler)
	waitUntil(t, 2*time.Second, func() bool { return tun.Generation() == 3 && tun.IsConnected() })

	select {
	case <-done2:
	case <-time.After(2 * time.Second):
		t.Fatal("superseded gen=2 worker stream did not close promptly")
	}

	// Wait beyond GraceWindow to prove superseded gen=2 did NOT arm a destructive grace timer.
	time.Sleep(graceWindow + 60*time.Millisecond)
	if !tun.IsConnected() || tun.IsClosed() || tun.Generation() != 3 {
		t.Fatalf("gen=3 broken after grace window: connected=%v closed=%v gen=%d",
			tun.IsConnected(), tun.IsClosed(), tun.Generation())
	}

	req, _ := http.NewRequest(http.MethodPost, "http://kaly-transport.internal/echo", strings.NewReader("gen3"))
	resp, err := tun.RoundTrip(req)
	if err != nil {
		t.Fatalf("RoundTrip on gen=3 failed: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if string(body) != "echo:gen3" {
		t.Fatalf("unexpected gen=3 body: %q", body)
	}
}

func TestKeepalivePingTimeoutDisconnectsAndEntersGrace(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         runtimeDir,
		GraceWindow:        500 * time.Millisecond,
		PendingWaitTimeout: 500 * time.Millisecond,
		PingInterval:       40 * time.Millisecond,
		PingTimeout:        60 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	tun, err := mgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	// Dial WS as a frozen peer that completes the handshake and never reads
	// frames (so it never sends WebSocket pong replies or H2 responses).
	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"
	dialCtx, dialCancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer dialCancel()
	frozenWS, _, err := websocket.Dial(dialCtx, wsURL, &websocket.DialOptions{
		CompressionMode: websocket.CompressionDisabled,
	})
	if err != nil {
		t.Fatalf("dial frozen WS: %v", err)
	}
	t.Cleanup(func() { _ = frozenWS.CloseNow() })

	waitUntil(t, 2*time.Second, func() bool { return tun.IsConnected() })

	// Launch an in-flight RoundTrip against the frozen peer; PingTimeout must
	// sever the connection, fail the request with ErrTunnelDisconnected, and
	// enter the reconnect grace window (disconnected, not yet closed).
	req, _ := http.NewRequest(http.MethodGet, "http://kaly-transport.internal/llm/openai/v1/models", nil)
	resp, err := tun.RoundTrip(req)
	if resp != nil {
		_ = resp.Body.Close()
	}
	if !errors.Is(err, tunnel.ErrTunnelDisconnected) {
		t.Fatalf("expected ErrTunnelDisconnected on keepalive ping timeout, got: %v", err)
	}
	waitUntil(t, 2*time.Second, func() bool { return !tun.IsConnected() && !tun.IsClosed() })
}

func TestPendingWaitTimeoutAndGraceExpiry(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         runtimeDir,
		GraceWindow:        200 * time.Millisecond,
		PendingWaitTimeout: 120 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	tun, err := mgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	tokenBytes, err := os.ReadFile(tun.TokenFilePath())
	if err != nil {
		t.Fatalf("read token file: %v", err)
	}
	tokenHash := sha256.Sum256(tokenBytes)

	// No stream connected -> RoundTrip times out with ErrTunnelUnavailable (503).
	req, _ := http.NewRequest(http.MethodGet, "http://kaly-transport.internal/mcp/runtime", nil)
	if _, err := tun.RoundTrip(req); !errors.Is(err, tunnel.ErrTunnelUnavailable) {
		t.Fatalf("expected ErrTunnelUnavailable, got %v", err)
	}

	// Connect and drop -> grace expires after 200ms and destroys tunnel + token file.
	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"
	closeWorker, _ := dialReverseH2Worker(t, wsURL, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("ok"))
	}))
	waitUntil(t, 2*time.Second, func() bool { return tun.IsConnected() })
	closeWorker()

	waitUntil(t, 2*time.Second, func() bool {
		if !tun.IsClosed() {
			return false
		}
		_, ok := mgr.LookupByTokenHash(tokenHash)
		return !ok
	})

	if _, err := os.Stat(tun.TokenFilePath()); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected token file deleted after grace expiry, err=%v", err)
	}
	if _, err := tun.RoundTrip(req); !errors.Is(err, tunnel.ErrTunnelClosed) {
		t.Fatalf("expected ErrTunnelClosed after grace expiry, got %v", err)
	}
}

func TestManagerResetClearsActiveTunnelsAndStaysOpen(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: runtimeDir})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	t1, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_1"})
	if err != nil {
		t.Fatalf("Create t1: %v", err)
	}
	t2, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_2"})
	if err != nil {
		t.Fatalf("Create t2: %v", err)
	}
	if mgr.ActiveCount() != 2 {
		t.Fatalf("ActiveCount=%d want 2", mgr.ActiveCount())
	}

	cleared, err := mgr.Reset()
	if err != nil {
		t.Fatalf("Reset: %v", err)
	}
	if cleared != 2 || mgr.ActiveCount() != 0 {
		t.Fatalf("cleared=%d ActiveCount=%d want 2, 0", cleared, mgr.ActiveCount())
	}
	for _, p := range []string{t1.TokenFilePath(), t2.TokenFilePath()} {
		if _, err := os.Stat(p); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected token file %s removed on Reset, err=%v", p, err)
		}
	}

	// Manager remains usable immediately after Reset.
	t3, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_3"})
	if err != nil {
		t.Fatalf("Create after Reset: %v", err)
	}
	if mgr.ActiveCount() != 1 || t3.ID() == "" {
		t.Fatalf("expected fresh tunnel after Reset, count=%d id=%q", mgr.ActiveCount(), t3.ID())
	}
}

func TestManagerResetTearsDownActiveWSRevokesHashSweepsStaleAndRacesCleanly(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: runtimeDir})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	// Seed a stale directory under <RuntimeDir>/tunnels/* as if left from a forked snapshot.
	staleDir := filepath.Join(runtimeDir, "tunnels", "stale-fork-orphan")
	if err := os.MkdirAll(staleDir, 0o700); err != nil {
		t.Fatalf("mkdir staleDir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(staleDir, "token"), []byte("stale"), 0o600); err != nil {
		t.Fatalf("write stale token: %v", err)
	}

	tun, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_ws"})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	tokenBytes, err := os.ReadFile(tun.TokenFilePath())
	if err != nil {
		t.Fatalf("read token file: %v", err)
	}
	tokenHash := sha256.Sum256(bytes.TrimSpace(tokenBytes))
	if _, ok := mgr.LookupByTokenHash(tokenHash); !ok {
		t.Fatal("expected tunnel token hash active before Reset")
	}

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"
	_, wsDone := dialReverseH2Worker(t, wsURL, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	waitUntil(t, 3*time.Second, func() bool {
		return tun.IsConnected()
	})

	cleared, err := mgr.Reset()
	if err != nil {
		t.Fatalf("Reset: %v", err)
	}
	if cleared != 1 {
		t.Fatalf("cleared=%d want 1", cleared)
	}
	select {
	case <-wsDone:
	case <-time.After(3 * time.Second):
		t.Fatal("expected active reverse-H2 WebSocket loop torn down on Reset")
	}
	if _, ok := mgr.LookupByID(tun.ID()); ok {
		t.Fatal("expected tunnel ID removed after Reset")
	}
	if _, ok := mgr.LookupByTokenHash(tokenHash); ok {
		t.Fatal("expected token hash revoked after Reset")
	}
	if _, err := os.Stat(staleDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected stale tunnel directory swept on Reset, err=%v", err)
	}

	// Concurrent Create + Reset stress keeping surviving tunnels (not deleting every tunnel
	// immediately), then verifying registry <-> disk consistency deterministically after wg.Wait().
	var (
		wg          sync.WaitGroup
		createdMu   sync.Mutex
		createdTuns []*tunnel.Tunnel
	)
	for i := range 4 {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			for j := range 5 {
				created, cErr := mgr.Create(tunnel.CreateRequest{ThreadID: fmt.Sprintf("thr_c_%d_%d", idx, j)})
				if cErr != nil {
					t.Errorf("concurrent Create %d/%d: %v", idx, j, cErr)
					continue
				}
				createdMu.Lock()
				createdTuns = append(createdTuns, created)
				createdMu.Unlock()
			}
		}(i)
	}
	for range 3 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range 4 {
				if _, rErr := mgr.Reset(); rErr != nil {
					t.Errorf("concurrent Reset: %v", rErr)
				}
			}
		}()
	}
	wg.Wait()
	surviving := 0
	for _, ct := range createdTuns {
		if _, ok := mgr.LookupByID(ct.ID()); ok {
			surviving++
			info, stErr := os.Stat(ct.TokenFilePath())
			if stErr != nil {
				t.Errorf("surviving tunnel %s missing token file %s: %v", ct.ID(), ct.TokenFilePath(), stErr)
			} else if info.Mode().Perm() != 0o600 {
				t.Errorf("surviving tunnel %s token file mode=%o want 0600", ct.ID(), info.Mode().Perm())
			}
		}
	}
	if surviving != mgr.ActiveCount() {
		t.Fatalf("surviving count mismatch: tracked=%d ActiveCount=%d", surviving, mgr.ActiveCount())
	}
	entries, err := os.ReadDir(filepath.Join(runtimeDir, "tunnels"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("ReadDir tunnels after concurrent Reset: %v", err)
	}
	if len(entries) != surviving {
		t.Fatalf("on-disk tunnel dir count=%d does not match surviving=%d", len(entries), surviving)
	}
	if _, err := mgr.Reset(); err != nil {
		t.Fatalf("final Reset: %v", err)
	}
	if mgr.ActiveCount() != 0 {
		t.Fatalf("expected ActiveCount=0 after final Reset, got %d", mgr.ActiveCount())
	}

	// Surviving tunnel created after Reset retains its 0600 token file on disk, and
	// LookupByTokenHash returns false once Reset revokes it.
	postTun, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_post_reset"})
	if err != nil {
		t.Fatalf("Create after Reset: %v", err)
	}
	rawTok, err := os.ReadFile(postTun.TokenFilePath())
	if err != nil {
		t.Fatalf("expected intact token file on disk after Create: %v", err)
	}
	postHash := sha256.Sum256([]byte(strings.TrimSpace(string(rawTok))))
	if _, ok := mgr.LookupByTokenHash(postHash); !ok {
		t.Fatal("expected LookupByTokenHash true for live post-Reset tunnel")
	}
	if _, err := mgr.Reset(); err != nil {
		t.Fatalf("Reset postTun: %v", err)
	}
	if _, ok := mgr.LookupByTokenHash(postHash); ok {
		t.Fatal("expected LookupByTokenHash false after Reset")
	}
	if _, err := os.Stat(postTun.TokenFilePath()); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected token file deleted on Reset, err=%v", err)
	}

	// Dual concurrent Close() with an active WebSocket stream + concurrent Create():
	// both Close() callers tear down cleanly and leave zero tunnel dirs on disk.
	// (Deterministic m.wg.Wait() synchronization for BOTH Close() paths is verified in
	// TestManager_DualCloseSynchronizesOnWgWait in manager_internal_test.go.)
	closeMux := http.NewServeMux()
	mgr.RegisterRoutes(closeMux)
	streamExited := make(chan struct{})
	var streamExitOnce sync.Once
	closeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer streamExitOnce.Do(func() { close(streamExited) })
		closeMux.ServeHTTP(w, r)
	}))
	defer closeSrv.Close()

	activeTun, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_active_ws_close"})
	if err != nil {
		t.Fatalf("Create activeTun: %v", err)
	}
	activeWSURL := "ws" + strings.TrimPrefix(closeSrv.URL, "http") + "/v1/tunnels/" + activeTun.ID() + "/stream"
	closeWorker, _ := dialReverseH2Worker(t, activeWSURL, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer closeWorker()
	waitUntil(t, 2*time.Second, func() bool { return activeTun.IsConnected() })

	var closeWG sync.WaitGroup
	closeWG.Add(3)
	go func() {
		defer closeWG.Done()
		c, cErr := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_close_race"})
		if cErr != nil && !errors.Is(cErr, tunnel.ErrTunnelClosed) {
			t.Errorf("unexpected Create error racing Close(): %v", cErr)
		}
		if c != nil {
			_ = mgr.Delete(c.ID())
		}
	}()
	for i := range 2 {
		go func(idx int) {
			defer closeWG.Done()
			if err := mgr.Close(); err != nil {
				t.Errorf("concurrent Close(%d): %v", idx, err)
			}
			if activeTun.IsConnected() {
				t.Errorf("Close(%d) returned while active WS stream was still connected", idx)
			}
		}(i)
	}
	closeWG.Wait()
	select {
	case <-streamExited:
	case <-time.After(2 * time.Second):
		t.Fatal("stream HTTP handler did not exit after Close()")
	}
	entriesAfterClose, err := os.ReadDir(filepath.Join(runtimeDir, "tunnels"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("ReadDir tunnels after Close(): %v", err)
	}
	if len(entriesAfterClose) != 0 {
		t.Fatalf("expected zero tunnel dirs on disk after Close(), found %d", len(entriesAfterClose))
	}

	// Deterministic post-Close() Create returns ErrTunnelClosed without writing to disk!
	if _, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_post_close"}); !errors.Is(err, tunnel.ErrTunnelClosed) {
		t.Fatalf("expected ErrTunnelClosed after Close(), got %v", err)
	}
	entriesPostClose, err := os.ReadDir(filepath.Join(runtimeDir, "tunnels"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("ReadDir tunnels after post-Close Create: %v", err)
	}
	if len(entriesPostClose) != 0 {
		t.Fatalf("post-Close Create wrote %d tunnel dirs on disk", len(entriesPostClose))
	}

	// Short GraceWindow -race test overlapping expireGrace with Reset() and Close().
	graceDir := t.TempDir()
	graceMgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         graceDir,
		GraceWindow:        40 * time.Millisecond,
		PendingWaitTimeout: 500 * time.Millisecond,
		PingInterval:       20 * time.Millisecond,
		PingTimeout:        40 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager graceMgr: %v", err)
	}
	graceMux := http.NewServeMux()
	graceMgr.RegisterRoutes(graceMux)
	graceSrv := httptest.NewServer(graceMux)
	defer graceSrv.Close()

	for round := range 4 {
		gt, err := graceMgr.Create(tunnel.CreateRequest{ThreadID: fmt.Sprintf("thr_grace_%d", round)})
		if err != nil {
			t.Fatalf("Create grace round %d: %v", round, err)
		}
		gURL := "ws" + strings.TrimPrefix(graceSrv.URL, "http") + "/v1/tunnels/" + gt.ID() + "/stream"
		dropWorker, _ := dialReverseH2Worker(t, gURL, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
		}))
		waitUntil(t, 2*time.Second, func() bool { return gt.IsConnected() })
		// Disconnect worker to arm the 40ms expireGrace timer, then race Reset() around expiry!
		dropWorker()
		time.Sleep(time.Duration(25+round*10) * time.Millisecond)
		if _, err := graceMgr.Reset(); err != nil {
			t.Fatalf("Reset racing expireGrace round %d: %v", round, err)
		}
	}
	// Final round: arm expireGrace and race directly against Close().
	gtFinal, err := graceMgr.Create(tunnel.CreateRequest{ThreadID: "thr_grace_close"})
	if err != nil {
		t.Fatalf("Create grace final: %v", err)
	}
	gFinalURL := "ws" + strings.TrimPrefix(graceSrv.URL, "http") + "/v1/tunnels/" + gtFinal.ID() + "/stream"
	dropFinal, _ := dialReverseH2Worker(t, gFinalURL, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	waitUntil(t, 2*time.Second, func() bool { return gtFinal.IsConnected() })
	dropFinal()
	time.Sleep(35 * time.Millisecond)
	if err := graceMgr.Close(); err != nil {
		t.Fatalf("Close racing expireGrace: %v", err)
	}
	entriesGrace, err := os.ReadDir(filepath.Join(graceDir, "tunnels"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("ReadDir tunnels after grace Close(): %v", err)
	}
	if len(entriesGrace) != 0 {
		t.Fatalf("expected zero tunnel dirs after grace Close(), found %d", len(entriesGrace))
	}
}

func waitUntil(t *testing.T, timeout time.Duration, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("condition not met within %s", timeout)
}
