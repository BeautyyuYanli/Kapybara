package transportd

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
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"
	"golang.org/x/sys/unix"

	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-transportd/files"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-transportd/oar"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-transportd/tunnel"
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
		"VOLTAGENT_TRANSPORTD_CONTROL_LISTEN":    "127.0.0.1:9000",
		"VOLTAGENT_TRANSPORTD_CONTROL_TOKEN":     "env-token",
		"VOLTAGENT_TRANSPORTD_PROXY_LISTEN":      "127.0.0.1:9001",
		"VOLTAGENT_TRANSPORTD_FILES_MODE":        "ro",
		"VOLTAGENT_TRANSPORTD_OAR_SESSIONS_ROOT": validSessions,
		"VOLTAGENT_TRANSPORTD_OAR_LANDLOCK":      "false",
	}
	lookup := func(k string) (string, bool) {
		v, ok := env[k]
		return v, ok
	}

	// CLI flags override env vars.
	cfg, err := ParseConfig([]string{
		"--control-token=cli-token",
		"--files-mode=rw",
		"--oar-landlock=true",
	}, lookup)
	if err != nil {
		t.Fatalf("ParseConfig failed: %v", err)
	}
	if cfg.ControlToken != "cli-token" || cfg.ControlListen != "127.0.0.1:9000" || cfg.FilesMode != "rw" || !cfg.OARLandlock {
		t.Fatalf("unexpected precedence result: %+v", cfg)
	}

	// Custom EnvPrefixes take priority over fallback prefixes and collect forbidden token env vars.
	hostEnv := map[string]string{
		"KAPY_DAEMON_CONTROL_TOKEN":              "kapy-token",
		"VOLTAGENT_TRANSPORTD_CONTROL_TOKEN":     "volt-token",
		"VOLTAGENT_TRANSPORTD_CONTROL_LISTEN":    "127.0.0.1:9100",
		"VOLTAGENT_TRANSPORTD_OAR_SESSIONS_ROOT": validSessions,
	}
	hostCfg, err := ParseConfig(nil, func(k string) (string, bool) {
		v, ok := hostEnv[k]
		return v, ok
	}, ParseOptions{
		ProgramName:            "kapy daemon",
		AppName:                "kapy daemon",
		EnvPrefixes:            []string{"KAPY_DAEMON", "VOLTAGENT_TRANSPORTD"},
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

	// oar-sessions-root inside $HOME fails fast with $HOME diagnostic.
	if _, err := ParseConfig([]string{"--control-token=tok", "--oar-sessions-root=" + filepath.Join(fakeHome, "oar")}, func(string) (string, bool) { return "", false }); err == nil || !strings.Contains(err.Error(), "$HOME") {
		t.Fatalf("expected $HOME error, got: %v", err)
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
		FilesRoot:           filesRoot,
		FilesMode:           files.ModeReadWrite,
		OARSessionsRoot:     sessionsRoot,
		OARRunnerCmd:        exe,
		OARRunnerArgs:       []string{"-test.run=^TestDaemonHelperRunner$"},
		OARLandlock:         true,
		ForbiddenOAREnvVars: []string{"KAPY_DAEMON_CONTROL_TOKEN"},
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
		{http.MethodGet, "/v1/tunnels", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/tunnels", "Bearer wrong", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/files/list", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/oar/sessions", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/host/ping", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/host/ping", "Bearer " + controlToken, http.StatusOK, ""},
		{http.MethodGet, "/v1/jobs/run", "", http.StatusUnauthorized, "unauthorized"},
		{http.MethodGet, "/v1/jobs/run", "Bearer " + controlToken, http.StatusNotFound, ""},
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
	writeReq, _ := http.NewRequest(http.MethodPut, d.ControlURL()+"/v1/files/write?path=hello.txt", strings.NewReader("voltagent"))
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
	if readResp.StatusCode != http.StatusOK || string(readBody) != "voltagent" {
		t.Fatalf("readback mismatch: status=%d body=%q", readResp.StatusCode, readBody)
	}

	// 5b. Forbidden host control token env var must be rejected on OAR session create.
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
	_ = badEnvResp.Body.Close()
	if badEnvResp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for forbidden host control token env, got %d", badEnvResp.StatusCode)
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
	if err := json.NewDecoder(oarCreateResp.Body).Decode(&oarSess); err != nil {
		t.Fatalf("decode oar session: %v", err)
	}
	_ = oarCreateResp.Body.Close()
	if oarCreateResp.StatusCode != http.StatusCreated {
		t.Fatalf("oar create status=%d", oarCreateResp.StatusCode)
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
			FilesRoot:       t.TempDir(),
			FilesMode:       files.ModeReadWrite,
			OARSessionsRoot: filepath.Join(t.TempDir(), "harness-sessions"),
			OARLandlock:     false,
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
