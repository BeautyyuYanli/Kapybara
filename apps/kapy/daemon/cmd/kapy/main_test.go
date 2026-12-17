package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
)

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

func mapLookup(env map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) {
		v, ok := env[k]
		return v, ok
	}
}

func TestCLIHelpVersionAndUnknownSubcommand(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := run(context.Background(), []string{"--help"}, mapLookup(nil), &stdout, &stderr); code != 0 {
		t.Fatalf("kapy --help exit=%d stderr=%q", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "kapy <command>") || !strings.Contains(stdout.String(), "daemon") {
		t.Fatalf("unexpected help output: %q", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := run(context.Background(), []string{"version"}, mapLookup(nil), &stdout, &stderr); code != 0 {
		t.Fatalf("kapy version exit=%d stderr=%q", code, stderr.String())
	}
	if !strings.HasPrefix(stdout.String(), "kapy ") {
		t.Fatalf("unexpected version output: %q", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := run(context.Background(), []string{"daemon", "--help"}, mapLookup(nil), &stdout, &stderr); code != 0 {
		t.Fatalf("kapy daemon --help exit=%d stderr=%q", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "Usage of kapy daemon:") ||
		!strings.Contains(stdout.String(), "/run/kapy") ||
		!strings.Contains(stdout.String(), "/var/lib/kapy/harness-sessions") {
		t.Fatalf("unexpected daemon help output: %q", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := run(context.Background(), []string{"nope"}, mapLookup(nil), &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for unknown subcommand, got %d", code)
	}
	if !strings.Contains(stderr.String(), `unknown subcommand "nope"`) {
		t.Fatalf("expected unknown subcommand message, got %q", stderr.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := run(context.Background(), nil, mapLookup(nil), &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for missing subcommand, got %d", code)
	}
}

func TestDaemonRequiresControlToken(t *testing.T) {
	var stdout, stderr bytes.Buffer
	code := run(context.Background(), []string{"daemon"}, mapLookup(nil), &stdout, &stderr)
	if code != 2 {
		t.Fatalf("expected exit 2 when control token missing, got %d", code)
	}
	if !strings.Contains(stderr.String(), "--control-token") {
		t.Fatalf("expected missing control-token diagnostic, got %q", stderr.String())
	}
}

func TestDaemonRunsEndToEndWithKapyEnvPrecedence(t *testing.T) {
	tmpDir := t.TempDir()
	runtimeDir := filepath.Join(tmpDir, "run")
	filesRoot := filepath.Join(tmpDir, "workspace")
	oarRoot := filepath.Join(tmpDir, "oar-sessions")
	if err := os.MkdirAll(filesRoot, 0o755); err != nil {
		t.Fatalf("mkdir filesRoot: %v", err)
	}

	// Verify KAPY_DAEMON_* takes precedence over KALY_MACHINE_*.
	env := map[string]string{
		"KAPY_DAEMON_CONTROL_TOKEN":     "kapy-secret-token",
		"KALY_MACHINE_CONTROL_TOKEN":    "kaly-fallback-token",
		"KAPY_DAEMON_CONTROL_LISTEN":    "127.0.0.1:0",
		"KAPY_DAEMON_PROXY_LISTEN":      "127.0.0.1:0",
		"KAPY_DAEMON_RUNTIME_DIR":       runtimeDir,
		"KAPY_DAEMON_FILES_ROOT":        filesRoot,
		"KAPY_DAEMON_OAR_SESSIONS_ROOT": oarRoot,
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var stdout syncBuffer
	var stderr syncBuffer
	exitCh := make(chan int, 1)
	go func() {
		exitCh <- run(ctx, []string{"daemon"}, mapLookup(env), &stdout, &stderr)
	}()

	// Wait for the "kapy daemon listening (control=...)" log banner.
	re := regexp.MustCompile(`kapy daemon listening \(control=([^ ]+) `)
	var controlAddr string
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if m := re.FindStringSubmatch(stderr.String()); len(m) == 2 {
			controlAddr = m[1]
			break
		}
		select {
		case code := <-exitCh:
			t.Fatalf("kapy daemon exited prematurely with code %d: %s", code, stderr.String())
		case <-time.After(20 * time.Millisecond):
		}
	}
	if controlAddr == "" {
		cancel()
		<-exitCh
		t.Fatalf("timed out waiting for kapy daemon listening banner; stderr=%q", stderr.String())
	}

	baseURL := "http://" + controlAddr
	client := &http.Client{
		Transport: &http.Transport{DisableKeepAlives: true},
	}
	defer client.CloseIdleConnections()

	// 1. Unauthenticated /healthz succeeds.
	resp, err := client.Get(baseURL + "/healthz")
	if err != nil {
		t.Fatalf("GET /healthz failed: %v", err)
	}
	var health map[string]string
	if err := json.NewDecoder(resp.Body).Decode(&health); err != nil {
		t.Fatalf("decode /healthz: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || health["status"] != "ok" {
		t.Fatalf("unexpected /healthz response: status=%d body=%v", resp.StatusCode, health)
	}

	// 2. Fallback KALY_MACHINE_CONTROL_TOKEN is rejected because KAPY_DAEMON_CONTROL_TOKEN won.
	reqBad, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/files/list?path=.", nil)
	reqBad.Header.Set("Authorization", "Bearer kaly-fallback-token")
	respBad, err := client.Do(reqBad)
	if err != nil {
		t.Fatalf("GET /v1/files/list (bad token): %v", err)
	}
	_, _ = io.Copy(io.Discard, respBad.Body)
	_ = respBad.Body.Close()
	if respBad.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 with overridden token, got %d", respBad.StatusCode)
	}

	// 3. KAPY_DAEMON_CONTROL_TOKEN succeeds on /v1/capabilities, /v1/state, and /v1/files/list.
	reqCaps, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/capabilities", nil)
	reqCaps.Header.Set("Authorization", "Bearer kapy-secret-token")
	respCaps, err := client.Do(reqCaps)
	if err != nil {
		t.Fatalf("GET /v1/capabilities: %v", err)
	}
	var caps struct {
		AppName string `json:"app_name"`
		Files   struct {
			Enabled bool   `json:"enabled"`
			Mode    string `json:"mode"`
		} `json:"files"`
		OAR struct {
			Enabled bool `json:"enabled"`
		} `json:"oar"`
	}
	if err := json.NewDecoder(respCaps.Body).Decode(&caps); err != nil {
		t.Fatalf("decode /v1/capabilities: %v", err)
	}
	_ = respCaps.Body.Close()
	if respCaps.StatusCode != http.StatusOK || caps.AppName != "kapy daemon" || !caps.Files.Enabled || caps.Files.Mode != "rw" || !caps.OAR.Enabled {
		t.Fatalf("unexpected /v1/capabilities: status=%d %+v", respCaps.StatusCode, caps)
	}

	reqState, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/state", nil)
	reqState.Header.Set("Authorization", "Bearer kapy-secret-token")
	respState, err := client.Do(reqState)
	if err != nil {
		t.Fatalf("GET /v1/state: %v", err)
	}
	var state struct {
		ActiveTunnels     int `json:"active_tunnels"`
		ActiveOARSessions int `json:"active_oar_sessions"`
	}
	if err := json.NewDecoder(respState.Body).Decode(&state); err != nil {
		t.Fatalf("decode /v1/state: %v", err)
	}
	_ = respState.Body.Close()
	if respState.StatusCode != http.StatusOK || state.ActiveTunnels != 0 || state.ActiveOARSessions != 0 {
		t.Fatalf("unexpected /v1/state: status=%d %+v", respState.StatusCode, state)
	}

	reqOK, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/files/list?path=.", nil)
	reqOK.Header.Set("Authorization", "Bearer kapy-secret-token")
	respOK, err := client.Do(reqOK)
	if err != nil {
		t.Fatalf("GET /v1/files/list (good token): %v", err)
	}
	_, _ = io.Copy(io.Discard, respOK.Body)
	_ = respOK.Body.Close()
	if respOK.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 with KAPY_DAEMON_CONTROL_TOKEN, got %d", respOK.StatusCode)
	}
	client.CloseIdleConnections()

	// 4. Clean context cancellation shuts down with exit code 0.
	cancel()
	select {
	case code := <-exitCh:
		if code != 0 {
			t.Fatalf("expected clean exit 0, got %d; stderr=%q", code, stderr.String())
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for kapy daemon shutdown")
	}
}
