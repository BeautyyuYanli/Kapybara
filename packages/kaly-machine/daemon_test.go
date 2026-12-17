package machine

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"
	"golang.org/x/sys/unix"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/files"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/oar"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

// TestDaemonHelperRunner acts as a real OAR runner subprocess for daemon-level
// graceful shutdown and SSE draining verification.
func TestDaemonHelperRunner(t *testing.T) {
	if os.Getenv("GO_WANT_DAEMON_HELPER") != "1" {
		return
	}
	_ = json.NewEncoder(os.Stdout).Encode(map[string]any{
		"type": "runner_ready",
		"pid":  os.Getpid(),
		"pgid": unix.Getpgrp(),
	})
	time.Sleep(30 * time.Second)
	os.Exit(0)
}

func TestParseConfigPrecedenceHelpAndFailFastValidation(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	validSessions := filepath.Join(t.TempDir(), "sessions")

	env := map[string]string{
		"KALY_MACHINE_CONTROL_LISTEN":    "127.0.0.1:9000",
		"KALY_MACHINE_CONTROL_TOKEN":     "env-token",
		"KALY_MACHINE_PROXY_LISTEN":      "127.0.0.1:9001",
		"KALY_MACHINE_FILES_MODE":        "ro",
		"KALY_MACHINE_OAR_SESSIONS_ROOT": validSessions,
		"KALY_MACHINE_ENABLE_OAR":        "false",
	}
	lookup := func(k string) (string, bool) {
		v, ok := env[k]
		return v, ok
	}

	// CLI flags override env vars.
	cfg, err := ParseConfig([]string{
		"--control-token=cli-token",
		"--files-mode=rw",
		"--enable-oar=true",
	}, lookup)
	if err != nil {
		t.Fatalf("ParseConfig failed: %v", err)
	}
	if cfg.ControlToken != "cli-token" || cfg.ControlListen != "127.0.0.1:9000" || cfg.FilesMode != "rw" || !cfg.EnableFiles || !cfg.EnableOAR {
		t.Fatalf("unexpected precedence result: %+v", cfg)
	}

	// Custom EnvPrefixes take priority over fallback prefixes and collect forbidden token env vars.
	hostEnv := map[string]string{
		"KAPY_DAEMON_CONTROL_TOKEN":              "kapy-token",
		"KALY_MACHINE_CONTROL_TOKEN":     "kaly-token",
		"KALY_MACHINE_CONTROL_LISTEN":    "127.0.0.1:9100",
		"KALY_MACHINE_OAR_SESSIONS_ROOT": validSessions,
	}
	hostCfg, err := ParseConfig(nil, func(k string) (string, bool) {
		v, ok := hostEnv[k]
		return v, ok
	}, ParseOptions{
		ProgramName:            "kapy daemon",
		AppName:                "kapy daemon",
		EnvPrefixes:            []string{"KAPY_DAEMON", "KALY_MACHINE"},
		DefaultRuntimeDir:      "/run/kapy",
		DefaultOARSessionsRoot: validSessions,
	})
	if err != nil {
		t.Fatalf("ParseConfig with host options failed: %v", err)
	}
	if hostCfg.ControlToken != "kapy-token" || hostCfg.ControlListen != "127.0.0.1:9100" || hostCfg.RuntimeDir != "/run/kapy" || hostCfg.AppName != "kapy daemon" {
		t.Fatalf("unexpected host config: %+v", hostCfg)
	}
	if len(hostCfg.ForbiddenOAREnvVars) != 2 || hostCfg.ForbiddenOAREnvVars[0] != "KAPY_DAEMON_CONTROL_TOKEN" {
		t.Fatalf("expected forbidden control token env vars, got %v", hostCfg.ForbiddenOAREnvVars)
	}

	// --help prints flag usage and returns flag.ErrHelp.
	var helpBuf bytes.Buffer
	if _, err := ParseConfig([]string{"--help"}, func(string) (string, bool) { return "", false }, ParseOptions{
		ProgramName: "kapy daemon",
		UsageOutput: &helpBuf,
	}); !errors.Is(err, flag.ErrHelp) {
		t.Fatalf("expected flag.ErrHelp, got %v", err)
	}
	if !strings.Contains(helpBuf.String(), "--control-token") && !strings.Contains(helpBuf.String(), "-control-token") {
		t.Fatalf("expected flag usage output on --help, got %q", helpBuf.String())
	}

	// Missing control token fails fast with clear diagnostic.
	if _, err := ParseConfig([]string{"--oar-sessions-root=" + validSessions}, func(string) (string, bool) { return "", false }); err == nil || !strings.Contains(err.Error(), "control-token") {
		t.Fatalf("expected control-token error, got: %v", err)
	}

	// Invalid files-mode fails fast with clear diagnostic.
	if _, err := ParseConfig([]string{"--control-token=tok", "--files-mode=invalid", "--oar-sessions-root=" + validSessions}, func(string) (string, bool) { return "", false }); err == nil || !strings.Contains(err.Error(), "files-mode") {
		t.Fatalf("expected files-mode error, got: %v", err)
	}

	// oar-sessions-root inside $HOME fails fast with $HOME diagnostic when OAR enabled.
	if _, err := ParseConfig([]string{"--control-token=tok", "--oar-sessions-root=" + filepath.Join(fakeHome, "oar")}, func(string) (string, bool) { return "", false }); err == nil || !strings.Contains(err.Error(), "$HOME") {
		t.Fatalf("expected $HOME error, got: %v", err)
	}

	// Disabling both files and OAR skips their root/mode checks cleanly.
	if _, err := ParseConfig([]string{"--control-token=tok", "--enable-files=false", "--files-mode=invalid", "--enable-oar=false", "--oar-sessions-root=" + filepath.Join(fakeHome, "oar")}, func(string) (string, bool) { return "", false }); err != nil {
		t.Fatalf("expected tunnel-only config to validate cleanly, got: %v", err)
	}
}

func TestDaemonEndToEndAuthTunnelProxyFilesOARAndGracefulShutdown(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	runtimeDir := t.TempDir()
	filesRoot := t.TempDir()
	sessionsRoot := filepath.Join(t.TempDir(), "harness-sessions")
	udsPath := filepath.Join(runtimeDir, "proxy.sock")
	controlToken := "ctrl-secret-256bit-test-token"

	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}

	d, err := NewDaemon(Config{
		AppName:             "kapy daemon",
		ControlListen:       "127.0.0.1:0",
		ControlToken:        controlToken,
		ProxyListen:         "127.0.0.1:0",
		ProxyUDS:            udsPath,
		RuntimeDir:          runtimeDir,
		EnableFiles:         true,
		FilesRoot:           filesRoot,
		FilesMode:           files.ModeReadWrite,
		EnableOAR:           true,
		OARSessionsRoot:     sessionsRoot,
		OARRunnerCmd:        exe,
		OARRunnerArgs:       []string{"-test.run=^TestDaemonHelperRunner$"},
		ForbiddenOAREnvVars: []string{"KAPY_DAEMON_CONTROL_TOKEN"},
		ExtraCapabilities:   map[string]any{"product": "kapy"},
		ExtraControlRoutes: func(mux *http.ServeMux) {
			mux.HandleFunc("GET /v1/host/ping", func(w http.ResponseWriter, _ *http.Request) {
				_, _ = io.WriteString(w, "kapy-pong")
			})
		},
	})
	if err != nil {
		t.Fatalf("NewDaemon: %v", err)
	}
	errCh := d.Start()
	// Repeated Start() must return the exact same error channel.
	if d.Start() != errCh {
		t.Fatal("expected repeated Daemon.Start() calls to return the same channel")
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		defer cancel()
		_ = d.Shutdown(ctx)
	})

	shortClient := &http.Client{
		Transport: &http.Transport{DisableKeepAlives: true},
	}
	t.Cleanup(shortClient.CloseIdleConnections)
	sseClient := &http.Client{
		Transport: &http.Transport{DisableKeepAlives: true},
	}
	t.Cleanup(sseClient.CloseIdleConnections)

	// 1. GET /healthz is unauthenticated and returns 200 {"status":"ok"}.
	{
		resp, err := shortClient.Get(d.ControlURL() + "/healthz")
		if err != nil {
			t.Fatalf("GET /healthz: %v", err)
		}
		var body map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || body["status"] != "ok" {
			t.Fatalf("unexpected /healthz: status=%d body=%v", resp.StatusCode, body)
		}
	}

	// 2. Control-plane auth checks (including ExtraControlRoutes protected by Bearer auth).
	for _, tc := range []struct {
		method     string
		path       string
		auth       string
		wantStatus int
		wantCode   string
	}{
		{http.MethodPost, "/healthz", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/capabilities", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/state", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodPost, "/v1/reset-ephemeral", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/tunnels", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/tunnels", "Bearer wrong", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/files/list", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/oar/sessions", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/host/ping", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/host/ping", "Bearer " + controlToken, http.StatusOK, ""},
		{http.MethodGet, "/v1/jobs/run", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/jobs/run", "Bearer " + controlToken, http.StatusNotFound, ""},
		{http.MethodPost, "/v1/exec", "Bearer " + controlToken, http.StatusNotFound, ""},
		{http.MethodGet, "/v1/processes/1", "Bearer " + controlToken, http.StatusNotFound, ""},
	} {
		req, _ := http.NewRequest(tc.method, d.ControlURL()+tc.path, nil)
		if tc.auth != "" {
			req.Header.Set("Authorization", tc.auth)
		}
		resp, err := shortClient.Do(req)
		if err != nil {
			t.Fatalf("control check %s %s: %v", tc.method, tc.path, err)
		}
		rawBody, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != tc.wantStatus {
			t.Fatalf("%s %s (auth=%q): status=%d want %d", tc.method, tc.path, tc.auth, resp.StatusCode, tc.wantStatus)
		}
		if tc.wantCode != "" {
			var errBody map[string]string
			_ = json.Unmarshal(rawBody, &errBody)
			if errBody["error"] != tc.wantCode {
				t.Fatalf("%s %s: error code=%q want %q", tc.method, tc.path, errBody["error"], tc.wantCode)
			}
		}
		if tc.path == "/v1/host/ping" && tc.wantStatus == http.StatusOK && string(rawBody) != "kapy-pong" {
			t.Fatalf("unexpected extra route body: %q", string(rawBody))
		}
	}

	// 2b. GET /v1/capabilities reports enabled modules, ExtraCapabilities, and zero Landlock fields.
	{
		capsReq, _ := http.NewRequest(http.MethodGet, d.ControlURL()+"/v1/capabilities", nil)
		capsReq.Header.Set("Authorization", "Bearer "+controlToken)
		capsResp, err := shortClient.Do(capsReq)
		if err != nil {
			t.Fatalf("GET /v1/capabilities: %v", err)
		}
		rawCaps, _ := io.ReadAll(capsResp.Body)
		_ = capsResp.Body.Close()
		if capsResp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/capabilities status=%d", capsResp.StatusCode)
		}
		if strings.Contains(strings.ToLower(string(rawCaps)), "landlock") {
			t.Fatalf("unexpected landlock field in /v1/capabilities: %s", rawCaps)
		}
		var caps CapabilitiesResponse
		if err := json.Unmarshal(rawCaps, &caps); err != nil {
			t.Fatalf("decode capabilities: %v", err)
		}
		if caps.AppName != "kapy daemon" || !caps.Tunnel.Enabled || !caps.Tunnel.ProxyUDSEnabled ||
			!caps.Files.Enabled || caps.Files.Mode != "rw" || !caps.OAR.Enabled ||
			caps.ExtraCapabilities["product"] != "kapy" {
			t.Fatalf("unexpected capabilities payload: %+v", caps)
		}
	}

	// 3. Create tunnel via authenticated control plane -> verify proxy_url matches ephemeral bind.
	reqCreate, _ := http.NewRequest(http.MethodPost, d.ControlURL()+"/v1/tunnels", strings.NewReader(`{"thread_id":"thr_e2e"}`))
	reqCreate.Header.Set("Authorization", "Bearer "+controlToken)
	reqCreate.Header.Set("Content-Type", "application/json")
	createRespHTTP, err := shortClient.Do(reqCreate)
	if err != nil {
		t.Fatalf("POST /v1/tunnels: %v", err)
	}
	var created tunnel.CreateResponse
	if err := json.NewDecoder(createRespHTTP.Body).Decode(&created); err != nil {
		t.Fatalf("decode create tunnel: %v", err)
	}
	_ = createRespHTTP.Body.Close()
	if createRespHTTP.StatusCode != http.StatusCreated || created.ProxyURL != d.ProxyURL() || created.ProxyUDS != udsPath {
		t.Fatalf("unexpected create response: status=%d %+v", createRespHTTP.StatusCode, created)
	}

	// Unauthenticated WebSocket dial to /v1/tunnels/{id}/stream must fail 401 unauthorized.
	wsURL := "ws" + strings.TrimPrefix(d.ControlURL(), "http") + "/v1/tunnels/" + created.TunnelID + "/stream"
	{
		unauthCtx, unauthCancel := context.WithTimeout(context.Background(), 2*time.Second)
		_, resp, err := websocket.Dial(unauthCtx, wsURL, &websocket.DialOptions{
			CompressionMode: websocket.CompressionDisabled,
			HTTPClient:      shortClient,
		})
		unauthCancel()
		if err == nil {
			t.Fatal("expected unauthenticated WS dial to fail")
		}
		if resp == nil || resp.StatusCode != http.StatusUnauthorized {
			t.Fatalf("expected 401 on unauthenticated WS dial, got resp=%v err=%v", resp, err)
		}
	}

	tokenBytes, err := os.ReadFile(created.TokenFile)
	if err != nil {
		t.Fatalf("read token file: %v", err)
	}
	token := string(tokenBytes)

	// 4. Dial authenticated Reverse-H2 WS stream as Worker and verify proxy round-trip.
	wsCtx, wsCancel := context.WithCancel(context.Background())
	wsConn, _, err := websocket.Dial(wsCtx, wsURL, &websocket.DialOptions{
		CompressionMode: websocket.CompressionDisabled,
		HTTPHeader:      http.Header{"Authorization": []string{"Bearer " + controlToken}},
	})
	if err != nil {
		wsCancel()
		t.Fatalf("worker WS dial: %v", err)
	}
	t.Cleanup(func() {
		wsCancel()
		_ = wsConn.CloseNow()
	})

	wsNetConn := websocket.NetConn(wsCtx, wsConn, websocket.MessageBinary)
	workerDone := make(chan struct{})
	go func() {
		defer close(workerDone)
		(&http2.Server{}).ServeConn(wsNetConn, &http2.ServeConnOpts{
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.WriteString(w, "worker-ok:"+r.URL.Path)
			}),
		})
	}()

	proxyReq, _ := http.NewRequest(http.MethodGet, created.ProxyURL+"/llm/openai/ping", nil)
	proxyReq.Header.Set("Authorization", "Bearer "+token)
	proxyResp, err := shortClient.Do(proxyReq)
	if err != nil {
		t.Fatalf("proxy request: %v", err)
	}
	proxyBody, _ := io.ReadAll(proxyResp.Body)
	_ = proxyResp.Body.Close()
	if proxyResp.StatusCode != http.StatusOK || string(proxyBody) != "worker-ok:/llm/openai/ping" {
		t.Fatalf("unexpected proxy response: status=%d body=%q", proxyResp.StatusCode, proxyBody)
	}

	// 5. Write and read back file via authenticated /v1/files/* endpoints.
	writeReq, _ := http.NewRequest(http.MethodPut, d.ControlURL()+"/v1/files/write?path=hello.txt", strings.NewReader("kaly"))
	writeReq.Header.Set("Authorization", "Bearer "+controlToken)
	writeResp, err := shortClient.Do(writeReq)
	if err != nil {
		t.Fatalf("PUT /v1/files/write: %v", err)
	}
	_ = writeResp.Body.Close()
	if writeResp.StatusCode != http.StatusOK {
		t.Fatalf("write status=%d", writeResp.StatusCode)
	}
	readReq, _ := http.NewRequest(http.MethodGet, d.ControlURL()+"/v1/files/read?path=hello.txt", nil)
	readReq.Header.Set("Authorization", "Bearer "+controlToken)
	readResp, err := shortClient.Do(readReq)
	if err != nil {
		t.Fatalf("GET /v1/files/read: %v", err)
	}
	readBody, _ := io.ReadAll(readResp.Body)
	_ = readResp.Body.Close()
	if readResp.StatusCode != http.StatusOK || string(readBody) != "kaly" {
		t.Fatalf("readback mismatch: status=%d body=%q", readResp.StatusCode, readBody)
	}

	// 5b. Forbidden host control token env var must be rejected with invalid_env.
	badEnvBody, _ := json.Marshal(oar.CreateSessionRequest{
		ThreadID: "thr_bad_env",
		TunnelID: created.TunnelID,
		Cwd:      filesRoot,
		Env:      map[string]string{"KAPY_DAEMON_CONTROL_TOKEN": "leak"},
	})
	badEnvReq, _ := http.NewRequest(http.MethodPost, d.ControlURL()+"/v1/oar/sessions", bytes.NewReader(badEnvBody))
	badEnvReq.Header.Set("Authorization", "Bearer "+controlToken)
	badEnvReq.Header.Set("Content-Type", "application/json")
	badEnvResp, err := shortClient.Do(badEnvReq)
	if err != nil {
		t.Fatalf("POST /v1/oar/sessions bad env: %v", err)
	}
	badEnvRaw, _ := io.ReadAll(badEnvResp.Body)
	_ = badEnvResp.Body.Close()
	if badEnvResp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for forbidden host control token env, got %d body=%s", badEnvResp.StatusCode, badEnvRaw)
	}
	if !strings.Contains(string(badEnvRaw), `"invalid_env"`) || !strings.Contains(string(badEnvRaw), "KAPY_DAEMON_CONTROL_TOKEN") {
		t.Fatalf("expected invalid_env mentioning KAPY_DAEMON_CONTROL_TOKEN, got %s", badEnvRaw)
	}

	// 6. Start a real active OAR session and hold an open /v1/oar/sessions/{id}/events SSE stream.
	oarReqBody, _ := json.Marshal(oar.CreateSessionRequest{
		ThreadID: "thr_e2e_oar",
		TunnelID: created.TunnelID,
		Cwd:      filesRoot,
		Env:      map[string]string{"GO_WANT_DAEMON_HELPER": "1"},
	})
	oarCreateReq, _ := http.NewRequest(http.MethodPost, d.ControlURL()+"/v1/oar/sessions", bytes.NewReader(oarReqBody))
	oarCreateReq.Header.Set("Authorization", "Bearer "+controlToken)
	oarCreateReq.Header.Set("Content-Type", "application/json")
	oarCreateResp, err := shortClient.Do(oarCreateReq)
	if err != nil {
		t.Fatalf("POST /v1/oar/sessions: %v", err)
	}
	var oarSess oar.CreateSessionResponse
	oarRaw, _ := io.ReadAll(oarCreateResp.Body)
	_ = oarCreateResp.Body.Close()
	if strings.Contains(strings.ToLower(string(oarRaw)), "landlock") {
		t.Fatalf("unexpected landlock field in /v1/oar/sessions response: %s", oarRaw)
	}
	if err := json.Unmarshal(oarRaw, &oarSess); err != nil {
		t.Fatalf("decode oar session: %v", err)
	}
	if oarCreateResp.StatusCode != http.StatusCreated {
		t.Fatalf("oar create status=%d body=%s", oarCreateResp.StatusCode, oarRaw)
	}

	sseReq, _ := http.NewRequest(http.MethodGet, d.ControlURL()+"/v1/oar/sessions/"+oarSess.SessionID+"/events", nil)
	sseReq.Header.Set("Authorization", "Bearer "+controlToken)
	sseResp, err := sseClient.Do(sseReq)
	if err != nil {
		t.Fatalf("GET /v1/oar/sessions/events: %v", err)
	}
	defer func() { _ = sseResp.Body.Close() }()

	sseReady := make(chan struct{})
	sseClosedEOF := make(chan bool, 1)
	go func() {
		br := bufio.NewReader(sseResp.Body)
		sawReady := false
		sawClosed := false
		for {
			line, err := br.ReadString('\n')
			if strings.HasPrefix(line, "event: runner_ready") && !sawReady {
				sawReady = true
				close(sseReady)
			}
			if strings.HasPrefix(line, "event: session_closed") {
				sawClosed = true
			}
			if err != nil {
				sseClosedEOF <- sawClosed && errors.Is(err, io.EOF)
				return
			}
		}
	}()

	select {
	case <-sseReady:
	case <-time.After(3 * time.Second):
		t.Fatal("OAR helper did not emit runner_ready before shutdown")
	}

	// 7. Execute Daemon.Shutdown BEFORE wsCancel/wsConn.CloseNow.
	shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer shutdownCancel()
	if err := d.Shutdown(shutdownCtx); err != nil {
		t.Fatalf("Daemon.Shutdown: %v", err)
	}

	select {
	case <-workerDone:
	case <-time.After(2 * time.Second):
		t.Fatal("Worker WS H2 server did not exit automatically during Daemon.Shutdown")
	}

	select {
	case ok := <-sseClosedEOF:
		if !ok {
			t.Fatal("OAR SSE stream did not observe session_closed + clean io.EOF on shutdown")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("OAR SSE stream did not drain on Daemon.Shutdown")
	}

	if !errors.Is(unix.Kill(-oarSess.PGID, 0), unix.ESRCH) {
		t.Fatalf("OAR runner PGID %d still alive after Daemon.Shutdown", oarSess.PGID)
	}

	for serveErr := range errCh {
		t.Fatalf("unexpected fatal serve error during clean shutdown: %v", serveErr)
	}
	if _, err := os.Stat(created.TokenFile); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected token file deleted on shutdown, err=%v", err)
	}
	if _, err := os.Stat(udsPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected UDS socket unlinked on shutdown, err=%v", err)
	}
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestRunStartsLogsAndShutsDownOnContextCancel(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	var logBuf syncBuffer
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- Run(ctx, Config{
			AppName:         "kapy daemon",
			ControlListen:   "127.0.0.1:0",
			ControlToken:    "run-test-token",
			ProxyListen:     "127.0.0.1:0",
			RuntimeDir:      t.TempDir(),
			EnableFiles:     true,
			FilesRoot:       t.TempDir(),
			FilesMode:       files.ModeReadWrite,
			EnableOAR:       true,
			OARSessionsRoot: filepath.Join(t.TempDir(), "harness-sessions"),
			Logger:          log.New(&logBuf, "", 0),
		})
	}()

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if strings.Contains(logBuf.String(), "kapy daemon listening") {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if !strings.Contains(logBuf.String(), "kapy daemon listening") {
		cancel()
		t.Fatalf("expected listening banner in logs, got %q", logBuf.String())
	}

	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Run returned error on clean cancel: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not exit after context cancellation")
	}
}

func TestDaemonStateResetEphemeralAndOptionalModules(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}

	// 1. Tunnel-only daemon (both files and OAR disabled) starts and reports enabled=false.
	tunnelOnly, err := NewDaemon(Config{
		AppName:       "tunnel-only",
		ControlListen: "127.0.0.1:0",
		ControlToken:  "tok-min",
		ProxyListen:   "127.0.0.1:0",
		RuntimeDir:    t.TempDir(),
		EnableFiles:   false,
		EnableOAR:     false,
	})
	if err != nil {
		t.Fatalf("NewDaemon tunnel-only: %v", err)
	}
	tunnelOnly.Start()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = tunnelOnly.Shutdown(ctx)
	})

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	defer client.CloseIdleConnections()

	reqCaps, _ := http.NewRequest(http.MethodGet, tunnelOnly.ControlURL()+"/v1/capabilities", nil)
	reqCaps.Header.Set("Authorization", "Bearer tok-min")
	respCaps, err := client.Do(reqCaps)
	if err != nil {
		t.Fatalf("GET /v1/capabilities: %v", err)
	}
	var minCaps CapabilitiesResponse
	_ = json.NewDecoder(respCaps.Body).Decode(&minCaps)
	_ = respCaps.Body.Close()
	if minCaps.Files.Enabled || minCaps.OAR.Enabled || !minCaps.Tunnel.Enabled || minCaps.Tunnel.ProxyUDSEnabled {
		t.Fatalf("unexpected tunnel-only capabilities: %+v", minCaps)
	}
	for _, disabledCase := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodGet, "/v1/files/list", ""},
		{http.MethodGet, "/v1/oar/sessions", ""},
		{http.MethodPost, "/v1/oar/sessions", `{"thread_id":"t1","tunnel_id":"tun1"}`},
	} {
		req, _ := http.NewRequest(disabledCase.method, tunnelOnly.ControlURL()+disabledCase.path, strings.NewReader(disabledCase.body))
		req.Header.Set("Authorization", "Bearer tok-min")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", disabledCase.method, disabledCase.path, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusNotFound {
			t.Fatalf("expected 404 for disabled route %s %s, got %d", disabledCase.method, disabledCase.path, resp.StatusCode)
		}
	}
	// Nil-module GET /v1/state and POST /v1/reset-ephemeral (empty body) succeed cleanly.
	{
		stReq, _ := http.NewRequest(http.MethodGet, tunnelOnly.ControlURL()+"/v1/state", nil)
		stReq.Header.Set("Authorization", "Bearer tok-min")
		stResp, err := client.Do(stReq)
		if err != nil {
			t.Fatalf("GET /v1/state on tunnel-only: %v", err)
		}
		var st StateResponse
		_ = json.NewDecoder(stResp.Body).Decode(&st)
		_ = stResp.Body.Close()
		if stResp.StatusCode != http.StatusOK || st.ActiveTunnels != 0 || st.ActiveOARSessions != 0 {
			t.Fatalf("unexpected tunnel-only state: status=%d %+v", stResp.StatusCode, st)
		}

		rsReq, _ := http.NewRequest(http.MethodPost, tunnelOnly.ControlURL()+"/v1/reset-ephemeral", nil)
		rsReq.Header.Set("Authorization", "Bearer tok-min")
		rsResp, err := client.Do(rsReq)
		if err != nil {
			t.Fatalf("POST /v1/reset-ephemeral empty body on tunnel-only: %v", err)
		}
		var rr ResetEphemeralResponse
		_ = json.NewDecoder(rsResp.Body).Decode(&rr)
		_ = rsResp.Body.Close()
		if rsResp.StatusCode != http.StatusOK || !rr.Reset || rr.OARSessionDirsPurged {
			t.Fatalf("unexpected tunnel-only reset: status=%d %+v", rsResp.StatusCode, rr)
		}
	}

	// Reject malformed JSON, unknown fields, and trailing tokens on POST /v1/reset-ephemeral
	// while preserving the "invalid_json" error code in the response payload.
	for _, badBody := range []string{`{invalid`, `{"unknown_field":true}`, `{"purge_oar_session_dirs":false} {"extra":1}`} {
		req, _ := http.NewRequest(http.MethodPost, tunnelOnly.ControlURL()+"/v1/reset-ephemeral", strings.NewReader(badBody))
		req.Header.Set("Authorization", "Bearer tok-min")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST /v1/reset-ephemeral %q: %v", badBody, err)
		}
		var errPayload struct {
			Error string `json:"error"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&errPayload)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest || errPayload.Error != "invalid_json" {
			t.Fatalf("expected 400 invalid_json for body %q, got status=%d payload=%+v", badBody, resp.StatusCode, errPayload)
		}
	}

	// Unmarshalable ExtraCapabilities fails fast at NewDaemon startup.
	if _, err := NewDaemon(Config{
		ControlListen:     "127.0.0.1:0",
		ControlToken:      "tok-bad-extra",
		ProxyListen:       "127.0.0.1:0",
		RuntimeDir:        t.TempDir(),
		ExtraCapabilities: map[string]any{"bad": make(chan int)},
	}); err == nil {
		t.Fatal("expected NewDaemon to reject unmarshalable ExtraCapabilities")
	}

	// CLI --enable-files=false overrides invalid ENABLE_FILES env var (env parsed only for unset flags).
	parsedCfg, err := ParseConfig(
		[]string{"--control-token=tok", "--enable-files=false", "--enable-oar=false"},
		func(k string) (string, bool) {
			if k == "KALY_MACHINE_ENABLE_FILES" || k == "KALY_MACHINE_ENABLE_OAR" {
				return "not-a-bool", true
			}
			return "", false
		},
		ParseOptions{},
	)
	if err != nil || parsedCfg.EnableFiles || parsedCfg.EnableOAR {
		t.Fatalf("explicit CLI bool flags must override invalid env: cfg=%+v err=%v", parsedCfg, err)
	}

	// ParseConfig rejects trailing positional args (such as `--enable-files false` instead of `--enable-files=false`).
	if _, err := ParseConfig(
		[]string{"--control-token=tok", "--enable-files", "false"},
		nil,
		ParseOptions{},
	); err == nil {
		t.Fatal("expected ParseConfig to reject trailing positional argument")
	}

	// ParseConfig env-only boolean flags + invalid env bool failure + prefix fallback across empty higher-priority var.
	envOnlyCfg, err := ParseConfig(
		nil,
		func(k string) (string, bool) {
			switch k {
			case "KAPY_DAEMON_CONTROL_TOKEN":
				return "tok-env", true
			case "KAPY_DAEMON_ENABLE_FILES":
				return "", true
			case "KALY_MACHINE_ENABLE_FILES":
				return "false", true
			case "KAPY_DAEMON_ENABLE_OAR":
				return "false", true
			default:
				return "", false
			}
		},
		ParseOptions{EnvPrefixes: []string{"KAPY_DAEMON", "KALY_MACHINE"}},
	)
	if err != nil || envOnlyCfg.EnableFiles || envOnlyCfg.EnableOAR {
		t.Fatalf("expected env-only bool disable with prefix fallback, cfg=%+v err=%v", envOnlyCfg, err)
	}
	if _, err := ParseConfig(
		[]string{"--control-token=tok"},
		func(k string) (string, bool) {
			if k == "KALY_MACHINE_ENABLE_FILES" {
				return "definitely-not-bool", true
			}
			return "", false
		},
		ParseOptions{},
	); err == nil {
		t.Fatal("expected ParseConfig to reject invalid env boolean when flag is unset")
	}

	// Asymmetric (EnableFiles=true, EnableOAR=false) & nil (*files.Handler).Mode() / Close() checks.
	var nilFiles *files.Handler
	if nilFiles.Mode() != "" {
		t.Fatalf("expected nil (*files.Handler).Mode() == \"\", got %q", nilFiles.Mode())
	}
	if err := nilFiles.Close(); err != nil {
		t.Fatalf("expected nil (*files.Handler).Close() == nil, got %v", err)
	}
	filesOnly, err := NewDaemon(Config{
		ControlListen: "127.0.0.1:0",
		ControlToken:  "tok-files-only",
		ProxyListen:   "127.0.0.1:0",
		RuntimeDir:    t.TempDir(),
		EnableFiles:   true,
		FilesRoot:     t.TempDir(),
		FilesMode:     files.ModeReadOnly,
		EnableOAR:     false,
	})
	if err != nil {
		t.Fatalf("NewDaemon files-only: %v", err)
	}
	filesOnly.Start()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = filesOnly.Shutdown(ctx)
	})
	reqFO, _ := http.NewRequest(http.MethodGet, filesOnly.ControlURL()+"/v1/capabilities", nil)
	reqFO.Header.Set("Authorization", "Bearer tok-files-only")
	respFO, err := client.Do(reqFO)
	if err != nil {
		t.Fatalf("GET /v1/capabilities files-only: %v", err)
	}
	var foCaps CapabilitiesResponse
	_ = json.NewDecoder(respFO.Body).Decode(&foCaps)
	_ = respFO.Body.Close()
	if !foCaps.Files.Enabled || foCaps.Files.Mode != "ro" || foCaps.OAR.Enabled {
		t.Fatalf("unexpected files-only capabilities: %+v", foCaps)
	}

	// Asymmetric (EnableFiles=false, EnableOAR=true).
	oarOnly, err := NewDaemon(Config{
		ControlListen:   "127.0.0.1:0",
		ControlToken:    "tok-oar-only",
		ProxyListen:     "127.0.0.1:0",
		RuntimeDir:      t.TempDir(),
		EnableFiles:     false,
		EnableOAR:       true,
		OARSessionsRoot: filepath.Join(t.TempDir(), "sessions-only"),
	})
	if err != nil {
		t.Fatalf("NewDaemon oar-only: %v", err)
	}
	oarOnly.Start()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = oarOnly.Shutdown(ctx)
	})
	reqOO, _ := http.NewRequest(http.MethodGet, oarOnly.ControlURL()+"/v1/capabilities", nil)
	reqOO.Header.Set("Authorization", "Bearer tok-oar-only")
	respOO, err := client.Do(reqOO)
	if err != nil {
		t.Fatalf("GET /v1/capabilities oar-only: %v", err)
	}
	var ooCaps CapabilitiesResponse
	_ = json.NewDecoder(respOO.Body).Decode(&ooCaps)
	_ = respOO.Body.Close()
	if ooCaps.Files.Enabled || ooCaps.Files.Mode != "" || !ooCaps.OAR.Enabled {
		t.Fatalf("unexpected oar-only capabilities: %+v", ooCaps)
	}

	// 2. Full daemon: GET /v1/state and POST /v1/reset-ephemeral clear active tunnels + OAR sessions
	// and purge OAR session dirs while keeping listeners alive for new tunnels & sessions.
	sessionsRoot := filepath.Join(t.TempDir(), "sessions")
	filesRoot := t.TempDir()
	full, err := NewDaemon(Config{
		AppName:         "kapy daemon",
		ControlListen:   "127.0.0.1:0",
		ControlToken:    "tok-full",
		ProxyListen:     "127.0.0.1:0",
		RuntimeDir:      t.TempDir(),
		EnableFiles:     true,
		FilesRoot:       filesRoot,
		FilesMode:       files.ModeReadWrite,
		EnableOAR:       true,
		OARSessionsRoot: sessionsRoot,
		OARRunnerCmd:    exe,
		OARRunnerArgs:   []string{"-test.run=^TestDaemonHelperRunner$"},
	})
	if err != nil {
		t.Fatalf("NewDaemon full: %v", err)
	}
	full.Start()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = full.Shutdown(ctx)
	})

	getState := func() StateResponse {
		req, _ := http.NewRequest(http.MethodGet, full.ControlURL()+"/v1/state", nil)
		req.Header.Set("Authorization", "Bearer tok-full")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("GET /v1/state: %v", err)
		}
		defer func() { _ = resp.Body.Close() }()
		var st StateResponse
		if err := json.NewDecoder(resp.Body).Decode(&st); err != nil {
			t.Fatalf("decode state: %v", err)
		}
		return st
	}

	if st := getState(); st.ActiveTunnels != 0 || st.ActiveOARSessions != 0 {
		t.Fatalf("expected zero initial state, got %+v", st)
	}

	// Create tunnel + active OAR session.
	reqTun, _ := http.NewRequest(http.MethodPost, full.ControlURL()+"/v1/tunnels", strings.NewReader(`{"thread_id":"thr_fork"}`))
	reqTun.Header.Set("Authorization", "Bearer tok-full")
	respTun, err := client.Do(reqTun)
	if err != nil {
		t.Fatalf("create tunnel: %v", err)
	}
	var tun tunnel.CreateResponse
	_ = json.NewDecoder(respTun.Body).Decode(&tun)
	_ = respTun.Body.Close()

	oarBody, _ := json.Marshal(oar.CreateSessionRequest{
		ThreadID: "thr_fork",
		TunnelID: tun.TunnelID,
		Cwd:      filesRoot,
		Env:      map[string]string{"GO_WANT_DAEMON_HELPER": "1"},
	})
	reqOAR, _ := http.NewRequest(http.MethodPost, full.ControlURL()+"/v1/oar/sessions", bytes.NewReader(oarBody))
	reqOAR.Header.Set("Authorization", "Bearer tok-full")
	respOAR, err := client.Do(reqOAR)
	if err != nil {
		t.Fatalf("create oar session: %v", err)
	}
	var sess oar.CreateSessionResponse
	_ = json.NewDecoder(respOAR.Body).Decode(&sess)
	_ = respOAR.Body.Close()

	if st := getState(); st.ActiveTunnels != 1 || st.ActiveOARSessions != 1 {
		t.Fatalf("expected active_tunnels=1 active_oar_sessions=1, got %+v", st)
	}

	// Reject malformed JSON, unknown fields, and trailing tokens against active (1, 1) state
	// and prove neither the active tunnel nor the active OAR session was disturbed.
	for _, badBody := range []string{`{invalid`, `{"unknown_field":true}`, `{"purge_oar_session_dirs":false} {"extra":1}`} {
		req, _ := http.NewRequest(http.MethodPost, full.ControlURL()+"/v1/reset-ephemeral", strings.NewReader(badBody))
		req.Header.Set("Authorization", "Bearer tok-full")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST /v1/reset-ephemeral active %q: %v", badBody, err)
		}
		var errPayload struct {
			Error string `json:"error"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&errPayload)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest || errPayload.Error != "invalid_json" {
			t.Fatalf("expected 400 invalid_json on active daemon for %q, got status=%d payload=%+v", badBody, resp.StatusCode, errPayload)
		}
		if st := getState(); st.ActiveTunnels != 1 || st.ActiveOARSessions != 1 {
			t.Fatalf("malformed reset-ephemeral body %q disturbed active state: %+v", badBody, st)
		}
	}

	// Invoke POST /v1/reset-ephemeral with purge_oar_session_dirs=true.
	reqReset, _ := http.NewRequest(http.MethodPost, full.ControlURL()+"/v1/reset-ephemeral", strings.NewReader(`{"purge_oar_session_dirs":true}`))
	reqReset.Header.Set("Authorization", "Bearer tok-full")
	respReset, err := client.Do(reqReset)
	if err != nil {
		t.Fatalf("POST /v1/reset-ephemeral: %v", err)
	}
	var resetResp ResetEphemeralResponse
	_ = json.NewDecoder(respReset.Body).Decode(&resetResp)
	_ = respReset.Body.Close()
	if respReset.StatusCode != http.StatusOK || !resetResp.Reset || resetResp.TunnelsCleared != 1 || resetResp.OARSessionsTerminated != 1 || !resetResp.OARSessionDirsPurged {
		t.Fatalf("unexpected reset response: status=%d %+v", respReset.StatusCode, resetResp)
	}
	if st := getState(); st.ActiveTunnels != 0 || st.ActiveOARSessions != 0 {
		t.Fatalf("expected zero state after reset, got %+v", st)
	}
	if _, err := os.Stat(tun.TokenFile); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected tunnel token file removed on reset, err=%v", err)
	}
	if _, err := os.Stat(sess.SessionDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected OAR session dir purged on reset, err=%v", err)
	}
	if !errors.Is(unix.Kill(-sess.PGID, 0), unix.ESRCH) {
		t.Fatalf("expected OAR runner PGID %d terminated on reset", sess.PGID)
	}

	// Listeners remain alive and immediately serve fresh tunnels after reset.
	reqTun2, _ := http.NewRequest(http.MethodPost, full.ControlURL()+"/v1/tunnels", strings.NewReader(`{"thread_id":"thr_after_reset"}`))
	reqTun2.Header.Set("Authorization", "Bearer tok-full")
	respTun2, err := client.Do(reqTun2)
	if err != nil {
		t.Fatalf("create tunnel after reset: %v", err)
	}
	_ = respTun2.Body.Close()
	if respTun2.StatusCode != http.StatusCreated {
		t.Fatalf("expected 201 creating tunnel after reset, got %d", respTun2.StatusCode)
	}

	// 3. POST /v1/reset-ephemeral aggregates errors from BOTH tunnelMgr and oarMgr without short-circuiting.
	closedTunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: t.TempDir()})
	if err != nil {
		t.Fatalf("NewManager closedTunMgr: %v", err)
	}
	closedOarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:  filepath.Join(t.TempDir(), "sessions-err"),
		RunnerCmd:     exe,
		RunnerArgs:    []string{"-test.run=^TestDaemonHelperRunner$"},
		DefaultCwd:    filesRoot,
		TunnelManager: closedTunMgr,
	})
	if err != nil {
		t.Fatalf("NewManager closedOarMgr: %v", err)
	}
	_ = closedTunMgr.Close()
	_ = closedOarMgr.Close()
	errHandler := BuildControlHandler("tok-err", closedTunMgr, nil, closedOarMgr)
	errSrv := httptest.NewServer(errHandler)
	defer errSrv.Close()
	reqErrReset, _ := http.NewRequest(http.MethodPost, errSrv.URL+"/v1/reset-ephemeral", strings.NewReader(`{"purge_oar_session_dirs":true}`))
	reqErrReset.Header.Set("Authorization", "Bearer tok-err")
	respErrReset, err := client.Do(reqErrReset)
	if err != nil {
		t.Fatalf("POST /v1/reset-ephemeral error aggregation: %v", err)
	}
	var errBody struct {
		Error   string `json:"error"`
		Message string `json:"message"`
	}
	_ = json.NewDecoder(respErrReset.Body).Decode(&errBody)
	_ = respErrReset.Body.Close()
	if respErrReset.StatusCode != http.StatusInternalServerError || errBody.Error != "reset_failed" {
		t.Fatalf("expected 500 reset_failed, got status=%d payload=%+v", respErrReset.StatusCode, errBody)
	}
	if !strings.Contains(errBody.Message, "tunnel") || !strings.Contains(errBody.Message, "oar") {
		t.Fatalf("expected aggregated error mentioning both tunnel and oar, got %q", errBody.Message)
	}
}
