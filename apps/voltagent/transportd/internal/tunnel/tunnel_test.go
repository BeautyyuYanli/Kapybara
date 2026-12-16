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

	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/tunnel"
)

// dialReverseH2Worker connects as a simulated voltagent-worker to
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
			req, _ := http.NewRequest(http.MethodPost, "http://voltagent-transport.internal/echo", bytes.NewBufferString(payload))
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
		req, _ := http.NewRequest(http.MethodPost, "http://voltagent-transport.internal/block", strings.NewReader("side-effect"))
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
		req, _ := http.NewRequest(http.MethodPost, "http://voltagent-transport.internal/echo", strings.NewReader("after-reconnect"))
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

	req, _ := http.NewRequest(http.MethodPost, "http://voltagent-transport.internal/echo", strings.NewReader("gen3"))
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
	req, _ := http.NewRequest(http.MethodGet, "http://voltagent-transport.internal/llm/openai/v1/models", nil)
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
	req, _ := http.NewRequest(http.MethodGet, "http://voltagent-transport.internal/mcp/runtime", nil)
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
