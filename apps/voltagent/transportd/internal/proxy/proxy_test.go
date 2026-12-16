package proxy_test

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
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

	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/proxy"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/tunnel"
)

func dialWorkerH2(t *testing.T, wsURL string, handler http.Handler) func() {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	wsConn, _, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		CompressionMode: websocket.CompressionDisabled,
	})
	if err != nil {
		cancel()
		t.Fatalf("worker dial %s: %v", wsURL, err)
	}
	nc := websocket.NetConn(ctx, wsConn, websocket.MessageBinary)
	done := make(chan struct{})
	go func() {
		defer close(done)
		(&http2.Server{}).ServeConn(nc, &http2.ServeConnOpts{Handler: handler})
	}()

	var once sync.Once
	closeFn := func() {
		once.Do(func() {
			cancel()
			_ = wsConn.CloseNow()
			_ = nc.Close()
			<-done
		})
	}
	t.Cleanup(closeFn)
	return closeFn
}

func TestDualListenersAuthHeaderSanitizationAndUnbufferedSSE(t *testing.T) {
	runtimeDir := t.TempDir()
	udsPath := filepath.Join(runtimeDir, "proxy.sock")

	var proxySrv *proxy.Server
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         runtimeDir,
		ProxyURL:           func() string { return proxySrv.ProxyURL() },
		ProxyUDS:           udsPath,
		GraceWindow:        2 * time.Second,
		PendingWaitTimeout: 300 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	proxySrv, err = proxy.NewServer(proxy.Config{
		TCPAddr: "127.0.0.1:0",
		UDSPath: udsPath,
		Manager: mgr,
	})
	if err != nil {
		t.Fatalf("proxy.NewServer: %v", err)
	}
	proxyErrCh := proxySrv.Start()
	// Repeated Start() must return the exact same error channel.
	if proxySrv.Start() != proxyErrCh {
		t.Fatal("expected repeated Start() calls to return the same error channel")
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = proxySrv.Shutdown(ctx)
		for err := range proxyErrCh {
			if err != nil {
				t.Errorf("proxy serve error: %v", err)
			}
		}
	}()

	// Verify 0600 UDS socket permissions.
	udsInfo, err := os.Stat(udsPath)
	if err != nil {
		t.Fatalf("stat uds socket: %v", err)
	}
	if got := udsInfo.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected 0600 UDS socket mode, got %04o", got)
	}

	// Control plane server for WS upgrade.
	ctrlMux := http.NewServeMux()
	mgr.RegisterRoutes(ctrlMux)
	ctrlSrv := httptest.NewServer(ctrlMux)
	defer ctrlSrv.Close()

	// Create tunnel & read token from 0600 file.
	tun, err := mgr.Create(tunnel.CreateRequest{ThreadID: "thr_proxy"})
	if err != nil {
		t.Fatalf("Create tunnel: %v", err)
	}
	tokenBytes, err := os.ReadFile(tun.TokenFilePath())
	if err != nil {
		t.Fatalf("read token file: %v", err)
	}
	token := string(tokenBytes)

	// 1. Fail-closed auth on BOTH TCP and UDS listeners (zero unauthenticated routes).
	udsClient := &http.Client{
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				var d net.Dialer
				return d.DialContext(ctx, "unix", udsPath)
			},
		},
	}
	for _, tc := range []struct {
		name   string
		client *http.Client
		url    string
		header map[string]string
	}{
		{"tcp_no_auth", http.DefaultClient, proxySrv.ProxyURL() + "/healthz", nil},
		{"tcp_bad_token", http.DefaultClient, proxySrv.ProxyURL() + "/mcp/runtime", map[string]string{"Authorization": "Bearer wrong"}},
		{"tcp_non_bearer", http.DefaultClient, proxySrv.ProxyURL() + "/mcp/runtime", map[string]string{"Authorization": "Basic abc"}},
		{"uds_no_auth", udsClient, "http://uds/mcp/runtime", nil},
		{"uds_bad_x_token", udsClient, "http://uds/mcp/runtime", map[string]string{"X-Tunnel-Token": "wrong"}},
	} {
		req, _ := http.NewRequest(http.MethodGet, tc.url, nil)
		for k, v := range tc.header {
			req.Header.Set(k, v)
		}
		resp, err := tc.client.Do(req)
		if err != nil {
			t.Fatalf("%s request error: %v", tc.name, err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusUnauthorized || errBody["error"] != "tunnel_unauthorized" {
			t.Fatalf("%s: got status=%d body=%v, want 401 tunnel_unauthorized", tc.name, resp.StatusCode, errBody)
		}
	}

	// 2. Request before Worker connects times out cleanly with 503 tunnel_unavailable.
	{
		req, _ := http.NewRequest(http.MethodGet, proxySrv.ProxyURL()+"/llm/openai/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("pending timeout request: %v", err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusServiceUnavailable || errBody["error"] != "tunnel_unavailable" {
			t.Fatalf("expected 503 tunnel_unavailable, got status=%d body=%v", resp.StatusCode, errBody)
		}
	}

	// 3. Connect simulated Worker H2 server that verifies header stripping, SSE unbuffered streaming, and concurrency.
	sseReleaseChunk2 := make(chan struct{})
	inflightEntered := make(chan struct{})
	inflightHold := make(chan struct{})
	var inflightHits atomic.Int32

	workerHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/inspect":
			snapshot := map[string]any{
				"host":    r.Host,
				"headers": r.Header,
				"proto":   r.Proto,
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(snapshot)
		case "/sse":
			flusher := w.(http.Flusher)
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "data: chunk1\n\n")
			flusher.Flush()
			select {
			case <-sseReleaseChunk2:
			case <-r.Context().Done():
				return
			}
			_, _ = io.WriteString(w, "data: chunk2\n\n")
			flusher.Flush()
		case "/mcp/runtime":
			body, _ := io.ReadAll(r.Body)
			w.Header().Set("Mcp-Session-Id", r.Header.Get("Mcp-Session-Id"))
			_, _ = fmt.Fprintf(w, "rpc:%s", string(body))
		case "/drop-inflight":
			inflightHits.Add(1)
			close(inflightEntered)
			select {
			case <-inflightHold:
			case <-r.Context().Done():
			}
		default:
			http.NotFound(w, r)
		}
	})

	wsURL := "ws" + strings.TrimPrefix(ctrlSrv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"
	closeWorker := dialWorkerH2(t, wsURL, workerHandler)
	deadline := time.Now().Add(2 * time.Second)
	for !tun.IsConnected() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if !tun.IsConnected() {
		t.Fatal("tunnel did not connect")
	}

	// 4. Verify header sanitization & authority rewrite over TCP (including Upgrade,
	// Proxy-Connection, and X-Forwarded-* prefix stripping).
	{
		req, _ := http.NewRequest(http.MethodGet, proxySrv.ProxyURL()+"/inspect", nil)
		req.Header.Set("Authorization", "bEaReR "+token)
		req.Header.Set("X-Tunnel-Token", "should-be-stripped")
		req.Header.Set("X-Forwarded-For", "1.2.3.4")
		req.Header.Set("X-Forwarded-Host", "evil.example")
		req.Header.Set("X-Forwarded-Proto", "https")
		req.Header.Set("X-Forwarded-User", "spoofed-admin")
		req.Header.Set("Connection", "X-Custom-Hop, Keep-Alive, Upgrade")
		req.Header.Set("Upgrade", "websocket")
		req.Header.Set("X-Custom-Hop", "hop-secret")
		req.Header.Set("Keep-Alive", "timeout=5")
		req.Header.Set("Te", "trailers")
		req.Header.Set("Proxy-Authorization", "Basic secret")
		req.Header.Set("Proxy-Connection", "keep-alive")
		req.Header.Set("Proxy-Custom", "strip-me")
		req.Header.Set("Mcp-Session-Id", "sid-keep-me")

		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /inspect over TCP: %v", err)
		}
		var result struct {
			Host    string              `json:"host"`
			Headers map[string][]string `json:"headers"`
			Proto   string              `json:"proto"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
			t.Fatalf("decode inspect: %v", err)
		}
		_ = resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status=%d", resp.StatusCode)
		}
		if result.Host != "voltagent-transport.internal" {
			t.Fatalf("expected rewritten host voltagent-transport.internal, got %q", result.Host)
		}
		if result.Proto != "HTTP/2.0" {
			t.Fatalf("expected HTTP/2.0 upstream, got %q", result.Proto)
		}
		mustStrip := []string{
			"Authorization", "X-Tunnel-Token",
			"X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-User",
			"Connection", "X-Custom-Hop", "Keep-Alive", "Te", "Upgrade",
			"Proxy-Authorization", "Proxy-Custom", "Proxy-Connection",
		}
		for _, h := range mustStrip {
			if vals, exists := result.Headers[h]; exists {
				t.Fatalf("header %q leaked upstream: %v", h, vals)
			}
		}
		if got := result.Headers["Mcp-Session-Id"]; len(got) != 1 || got[0] != "sid-keep-me" {
			t.Fatalf("expected Mcp-Session-Id preserved, got %v", got)
		}
	}

	// 5. Verify UDS listener works identically with X-Tunnel-Token header.
	{
		req, _ := http.NewRequest(http.MethodPost, "http://uds/mcp/runtime", strings.NewReader(`{"method":"tools/list"}`))
		req.Header.Set("X-Tunnel-Token", token)
		req.Header.Set("Mcp-Session-Id", "uds-sid")
		resp, err := udsClient.Do(req)
		if err != nil {
			t.Fatalf("POST via UDS: %v", err)
		}
		b, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || string(b) != `rpc:{"method":"tools/list"}` || resp.Header.Get("Mcp-Session-Id") != "uds-sid" {
			t.Fatalf("unexpected UDS response: status=%d sid=%q body=%q", resp.StatusCode, resp.Header.Get("Mcp-Session-Id"), b)
		}
	}

	// 6. Verify unbuffered SSE streaming (chunk1 arrives BEFORE server writes chunk2) + parallel POST over same H2 tunnel.
	{
		req, _ := http.NewRequest(http.MethodGet, proxySrv.ProxyURL()+"/sse", nil)
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /sse: %v", err)
		}
		defer func() { _ = resp.Body.Close() }()

		reader := bufio.NewReader(resp.Body)
		lineCh := make(chan string, 1)
		errCh := make(chan error, 1)
		go func() {
			line, err := reader.ReadString('\n')
			if err != nil {
				errCh <- err
				return
			}
			lineCh <- line
		}()

		select {
		case err := <-errCh:
			t.Fatalf("reading SSE chunk1: %v", err)
		case line := <-lineCh:
			if strings.TrimSpace(line) != "data: chunk1" {
				t.Fatalf("unexpected chunk1: %q", line)
			}
		case <-time.After(2 * time.Second):
			t.Fatal("SSE chunk1 was buffered instead of flushed immediately")
		}

		// While SSE is open and blocked, run 6 parallel POSTs over the same Reverse-H2 tunnel.
		var wg sync.WaitGroup
		for i := range 6 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				pReq, _ := http.NewRequest(http.MethodPost, proxySrv.ProxyURL()+"/mcp/runtime", strings.NewReader(fmt.Sprintf("call-%d", idx)))
				pReq.Header.Set("Authorization", "Bearer "+token)
				pResp, err := http.DefaultClient.Do(pReq)
				if err != nil {
					t.Errorf("parallel call %d: %v", idx, err)
					return
				}
				body, _ := io.ReadAll(pResp.Body)
				_ = pResp.Body.Close()
				if string(body) != fmt.Sprintf("rpc:call-%d", idx) {
					t.Errorf("parallel call %d body=%q", idx, body)
				}
			}(i)
		}
		wg.Wait()

		close(sseReleaseChunk2)
		rest, err := io.ReadAll(reader)
		if err != nil {
			t.Fatalf("reading SSE rest: %v", err)
		}
		if !strings.Contains(string(rest), "data: chunk2") {
			t.Fatalf("missing chunk2 in SSE stream: %q", rest)
		}
	}

	// 7. Disconnect WS while request is in flight -> 502 tunnel_disconnected, zero auto-retry.
	{
		type dropResult struct {
			status int
			code   string
			err    error
		}
		resCh := make(chan dropResult, 1)
		go func() {
			req, _ := http.NewRequest(http.MethodPost, proxySrv.ProxyURL()+"/drop-inflight", strings.NewReader("payload"))
			req.Header.Set("Authorization", "Bearer "+token)
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				resCh <- dropResult{err: err}
				return
			}
			var errBody map[string]string
			_ = json.NewDecoder(resp.Body).Decode(&errBody)
			_ = resp.Body.Close()
			resCh <- dropResult{status: resp.StatusCode, code: errBody["error"]}
		}()

		<-inflightEntered
		closeWorker()
		close(inflightHold)

		select {
		case res := <-resCh:
			if res.err != nil {
				t.Fatalf("drop-inflight HTTP call failed: %v", res.err)
			}
			if res.status != http.StatusBadGateway || res.code != "tunnel_disconnected" {
				t.Fatalf("expected 502 tunnel_disconnected, got status=%d code=%q", res.status, res.code)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for 502 tunnel_disconnected")
		}
		if hits := inflightHits.Load(); hits != 1 {
			t.Fatalf("expected 1 upstream invocation (zero retry), got %d", hits)
		}
	}

	// 8. Delete tunnel -> subsequent requests immediately fail closed with 401 tunnel_unauthorized.
	if err := mgr.Delete(tun.ID()); err != nil {
		t.Fatalf("Delete tunnel: %v", err)
	}
	{
		req, _ := http.NewRequest(http.MethodGet, proxySrv.ProxyURL()+"/inspect", nil)
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("post-delete request: %v", err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusUnauthorized || errBody["error"] != "tunnel_unauthorized" {
			t.Fatalf("expected 401 tunnel_unauthorized after delete, got status=%d body=%v", resp.StatusCode, errBody)
		}
	}
}

func TestProxyUDSRecoveryRefusalPendingDeleteAndClientCancel(t *testing.T) {
	runtimeDir := t.TempDir()
	mgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir:         runtimeDir,
		GraceWindow:        2 * time.Second,
		PendingWaitTimeout: 3 * time.Second,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close() }()

	// 1. Refuse to overwrite a non-socket regular file at UDSPath.
	regularFile := filepath.Join(runtimeDir, "not-a-socket")
	if err := os.WriteFile(regularFile, []byte("keep-me"), 0o600); err != nil {
		t.Fatalf("write regular file: %v", err)
	}
	if _, err := proxy.NewServer(proxy.Config{
		TCPAddr: "127.0.0.1:0",
		UDSPath: regularFile,
		Manager: mgr,
	}); err == nil || !strings.Contains(err.Error(), "non-socket") {
		t.Fatalf("expected non-socket refusal error, got: %v", err)
	}
	if content, err := os.ReadFile(regularFile); err != nil || string(content) != "keep-me" {
		t.Fatalf("regular file was modified or removed: err=%v content=%q", err, content)
	}

	// 2. Recover cleanly from a leftover stale Unix socket file.
	udsPath := filepath.Join(runtimeDir, "stale.sock")
	staleLn, err := net.Listen("unix", udsPath)
	if err != nil {
		t.Fatalf("create stale socket: %v", err)
	}
	// Close without removing socket path (net.UnixListener.SetUnlinkOnClose(false)).
	staleLn.(*net.UnixListener).SetUnlinkOnClose(false)
	_ = staleLn.Close()
	if _, err := os.Lstat(udsPath); err != nil {
		t.Fatalf("expected stale socket to exist on disk: %v", err)
	}

	proxySrv, err := proxy.NewServer(proxy.Config{
		TCPAddr: "127.0.0.1:0",
		UDSPath: udsPath,
		Manager: mgr,
	})
	if err != nil {
		t.Fatalf("expected NewServer to recover stale socket, got: %v", err)
	}
	errCh := proxySrv.Start()
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = proxySrv.Shutdown(ctx)
		for serveErr := range errCh {
			if serveErr != nil {
				t.Errorf("proxy serve error: %v", serveErr)
			}
		}
		if _, err := os.Lstat(udsPath); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("expected UDS unlinked after Shutdown, err=%v", err)
		}
	}()

	// 3. Pending request when mgr.Delete runs mid-wait -> 401 tunnel_unauthorized.
	tun1, err := mgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create tun1: %v", err)
	}
	tok1, _ := os.ReadFile(tun1.TokenFilePath())

	type waitRes struct {
		status int
		code   string
		err    error
	}
	delResCh := make(chan waitRes, 1)
	go func() {
		req, _ := http.NewRequest(http.MethodGet, proxySrv.ProxyURL()+"/mcp/runtime", nil)
		req.Header.Set("Authorization", "Bearer "+string(tok1))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			delResCh <- waitRes{err: err}
			return
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		delResCh <- waitRes{status: resp.StatusCode, code: errBody["error"]}
	}()

	time.Sleep(60 * time.Millisecond)
	if err := mgr.Delete(tun1.ID()); err != nil {
		t.Fatalf("Delete tun1: %v", err)
	}

	select {
	case res := <-delResCh:
		if res.err != nil {
			t.Fatalf("pending-delete request failed: %v", res.err)
		}
		if res.status != http.StatusUnauthorized || res.code != "tunnel_unauthorized" {
			t.Fatalf("expected 401 tunnel_unauthorized on mid-wait delete, got status=%d code=%q", res.status, res.code)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for mid-wait delete response")
	}

	// 4. Client req.Context() cancellation mid-wait cancels cleanly without hanging.
	tun2, err := mgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create tun2: %v", err)
	}
	tok2, _ := os.ReadFile(tun2.TokenFilePath())

	reqCtx, reqCancel := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer reqCancel()
	req, _ := http.NewRequestWithContext(reqCtx, http.MethodGet, proxySrv.ProxyURL()+"/mcp/runtime", nil)
	req.Header.Set("Authorization", "Bearer "+string(tok2))
	start := time.Now()
	resp, err := http.DefaultClient.Do(req)
	if resp != nil {
		_ = resp.Body.Close()
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected client context DeadlineExceeded, got err=%v", err)
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("client cancel took too long (%v)", elapsed)
	}
}
