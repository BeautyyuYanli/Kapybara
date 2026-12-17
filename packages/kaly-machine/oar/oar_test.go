package oar_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/oar"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

const helperMaxLifetime = 30 * time.Second

// TestOARHelperRunner acts as a real subprocess OAR runner when invoked with
// GO_WANT_OAR_HELPER=1 via the compiled test binary. All blocking modes exit
// automatically after helperMaxLifetime so aborted test runs never leak sleepers.
func TestOARHelperRunner(t *testing.T) {
	if os.Getenv("GO_WANT_OAR_HELPER") != "1" {
		return
	}

	// Optional grandchild mode: ignores SIGTERM so parent test can verify
	// SIGTERM -> SIGKILL process-group cleanup.
	if role := os.Getenv("OAR_HELPER_ROLE"); role == "grandchild" || role == "detached_grandchild" {
		if role == "grandchild" {
			sigCh := make(chan os.Signal, 1)
			signal.Notify(sigCh, syscall.SIGTERM)
		}
		time.Sleep(helperMaxLifetime)
		os.Exit(0)
	}

	// Optional protocol edge-case emitter (large >64 KiB line, oversized
	// truncation + recovery, plain text stdout, typeless JSON, buffer eviction).
	if os.Getenv("TEST_EMIT_PROTOCOL_CASES") == "1" {
		bw := bufio.NewWriterSize(os.Stdout, 128*1024)
		// 1. Valid >64 KiB JSON event.
		largePayload, _ := json.Marshal(map[string]any{
			"type": "large_event",
			"blob": strings.Repeat("A", 70*1024),
		})
		_, _ = bw.Write(largePayload)
		_ = bw.WriteByte('\n')
		// 2. Oversized line (> 80 KiB MaxLineBytes configured by test) -> runner_output_truncated.
		_, _ = bw.WriteString(`{"type":"too_big","blob":"` + strings.Repeat("B", 100*1024) + `"}` + "\n")
		// 3. Recovery event right after truncated line.
		_, _ = bw.WriteString(`{"type":"after_truncate","ok":true}` + "\n")
		// 4. Plain non-JSON stdout line -> event: stdout.
		_, _ = bw.WriteString("plain non-json output line\n")
		// 5. Valid JSON object without "type" -> event: message.
		_, _ = bw.WriteString(`{"hello":"no-type"}` + "\n")
		// 6. Trailing numbered events to exercise ring eviction.
		for i := range 3 {
			_, _ = fmt.Fprintf(bw, `{"type":"tail","n":%d}`+"\n", i)
		}
		_ = bw.Flush()
		os.Exit(0)
	}

	// Verify own token_file read.
	tokenFile := os.Getenv("KALY_TUNNEL_TOKEN_FILE")
	tokenData, tokenErr := os.ReadFile(tokenFile)

	// Verify own session_dir and cwd are writable.
	sessionDir := os.Getenv("KALY_OAR_SESSION_DIR")
	markerErr := os.WriteFile(filepath.Join(sessionDir, "state.json"), []byte(`{"ok":true}`), 0o600)
	cwdWriteErr := os.WriteFile("cwd-marker.txt", []byte("ok"), 0o600)

	// Optionally spawn an in-group grandchild that ignores SIGTERM.
	grandchildPID := 0
	if os.Getenv("TEST_SPAWN_GRANDCHILD") == "1" {
		exe, _ := os.Executable()
		gc := exec.Command(exe, "-test.run=^TestOARHelperRunner$")
		gc.Env = append(os.Environ(), "GO_WANT_OAR_HELPER=1", "OAR_HELPER_ROLE=grandchild")
		if err := gc.Start(); err == nil {
			grandchildPID = gc.Process.Pid
		}
	}

	// Optionally spawn a detached setsid grandchild that inherits stdout & stderr.
	detachedPID := 0
	if os.Getenv("TEST_DETACHED_GRANDCHILD") == "1" {
		exe, _ := os.Executable()
		dgc := exec.Command(exe, "-test.run=^TestOARHelperRunner$")
		dgc.Env = append(os.Environ(), "GO_WANT_OAR_HELPER=1", "OAR_HELPER_ROLE=detached_grandchild")
		dgc.Stdout = os.Stdout
		dgc.Stderr = os.Stderr
		dgc.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		if err := dgc.Start(); err == nil {
			detachedPID = dgc.Process.Pid
		}
	}

	readyPayload := map[string]any{
		"type":                      "runner_ready",
		"pid":                       os.Getpid(),
		"pgid":                      unix.Getpgrp(),
		"grandchild_pid":            grandchildPID,
		"detached_grandchild_pid":   detachedPID,
		"thread_id":                 os.Getenv("KALY_THREAD_ID"),
		"session_id":                os.Getenv("KALY_SESSION_ID"),
		"session_dir":               sessionDir,
		"oar_runtime":               os.Getenv("KALY_OAR_RUNTIME"),
		"harness_session_id":        os.Getenv("KALY_HARNESS_SESSION_ID"),
		"tunnel_id":                 os.Getenv("KALY_TUNNEL_ID"),
		"token_file":                tokenFile,
		"proxy_url":                 os.Getenv("KALY_PROXY_URL"),
		"mcp_base_url":              os.Getenv("KALY_MCP_BASE_URL"),
		"mcp_runtime_url":           os.Getenv("KALY_MCP_RUNTIME_URL"),
		"openai_base_url":           os.Getenv("OPENAI_BASE_URL"),
		"anthropic_base_url":        os.Getenv("ANTHROPIC_BASE_URL"),
		"gemini_base_url":           os.Getenv("GEMINI_BASE_URL"),
		"custom_var":                os.Getenv("CUSTOM_TEST_VAR"),
		"control_token_present":     os.Getenv("KALY_MACHINE_CONTROL_TOKEN") != "",
		"control_token_value":       os.Getenv("KALY_MACHINE_CONTROL_TOKEN"),
		"token_read_ok":             tokenErr == nil && len(tokenData) == 64,
		"session_dir_write_ok":    markerErr == nil,
		"cwd_write_ok":            cwdWriteErr == nil,
	}
	if os.Getenv("TEST_IGNORE_SIGTERM") == "1" {
		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGTERM)
	}

	enc := json.NewEncoder(os.Stdout)
	_ = enc.Encode(readyPayload)

	// Blocked-stdin mode: never read os.Stdin so >64 KiB prompts fill the pipe.
	if os.Getenv("TEST_BLOCK_STDIN") == "1" {
		time.Sleep(helperMaxLifetime)
		os.Exit(0)
	}

	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		var cmd struct {
			Type    string          `json:"type"`
			Payload json.RawMessage `json:"payload"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &cmd); err != nil {
			continue
		}
		_ = enc.Encode(map[string]any{
			"type":    "ack_" + cmd.Type,
			"payload": cmd.Payload,
		})
		if cmd.Type == "abort" && os.Getenv("TEST_IGNORE_SIGTERM") != "1" {
			os.Exit(0)
		}
	}
	if os.Getenv("TEST_IGNORE_SIGTERM") == "1" {
		time.Sleep(helperMaxLifetime)
	}
	os.Exit(0)
}

type sseEvent struct {
	ID   uint64
	Type string
	Data string
}

type sseReadResult struct {
	Events     []sseEvent
	Keepalives int
	HitEOF     bool
}

func readSSEUntil(t *testing.T, r io.Reader, stop func(sseEvent, int) bool) sseReadResult {
	t.Helper()
	br := bufio.NewReaderSize(r, 128*1024)
	var res sseReadResult
	var cur sseEvent

	for {
		line, err := br.ReadString('\n')
		if err != nil {
			if errors.Is(err, io.EOF) {
				res.HitEOF = true
				return res
			}
			t.Fatalf("read SSE: %v", err)
		}
		line = strings.TrimRight(line, "\r\n")
		if line == "" {
			if cur.ID != 0 || cur.Type != "" || cur.Data != "" {
				res.Events = append(res.Events, cur)
				if stop != nil && stop(cur, res.Keepalives) {
					return res
				}
				cur = sseEvent{}
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			if strings.Contains(line, "keepalive") {
				res.Keepalives++
				if stop != nil && stop(sseEvent{}, res.Keepalives) {
					return res
				}
			}
			continue
		}
		if v, ok := strings.CutPrefix(line, "id:"); ok {
			cur.ID, _ = strconv.ParseUint(strings.TrimSpace(v), 10, 64)
		} else if v, ok := strings.CutPrefix(line, "event:"); ok {
			cur.Type = strings.TrimSpace(v)
		} else if v, ok := strings.CutPrefix(line, "data:"); ok {
			cur.Data = strings.TrimSpace(v)
		}
	}
}

func TestValidateSessionsRootOutsideHome(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	if _, err := oar.ValidateSessionsRoot(fakeHome); err == nil || !strings.Contains(err.Error(), "$HOME") {
		t.Fatalf("expected $HOME error when sessionsRoot equals $HOME, got: %v", err)
	}
	if _, err := oar.ValidateSessionsRoot(filepath.Join(fakeHome, "nested", "sessions")); err == nil || !strings.Contains(err.Error(), "$HOME") {
		t.Fatalf("expected $HOME error when sessionsRoot is inside $HOME, got: %v", err)
	}

	// Symlink outside $HOME pointing inside $HOME must also be rejected.
	outside := t.TempDir()
	linkToHome := filepath.Join(outside, "tricky-link")
	if err := os.Symlink(fakeHome, linkToHome); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if _, err := oar.ValidateSessionsRoot(filepath.Join(linkToHome, "sessions")); err == nil || !strings.Contains(err.Error(), "$HOME") {
		t.Fatalf("expected $HOME error for symlinked sessionsRoot, got: %v", err)
	}

	// Sibling path outside $HOME must succeed.
	validRoot := filepath.Join(outside, "harness-sessions")
	got, err := oar.ValidateSessionsRoot(validRoot)
	if err != nil {
		t.Fatalf("expected valid sessions root outside $HOME, got err=%v", err)
	}
	if got != validRoot {
		t.Fatalf("got %q want %q", got, validRoot)
	}
}

func TestOARSessionIsolationProcessGroupsControlSSEAndDefaultDelete(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	t.Setenv("KALY_MACHINE_CONTROL_TOKEN", "super-secret-control-token")

	runtimeDir := t.TempDir()
	sessionsRoot := filepath.Join(t.TempDir(), "harness-sessions")
	workspaceDir := t.TempDir()

	tunMgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir: runtimeDir,
		ProxyURL:   func() string { return "http://127.0.0.1:18781" },
	})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	defer func() { _ = tunMgr.Close() }()

	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}

	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:         sessionsRoot,
		RunnerCmd:            exe,
		RunnerArgs:           []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:           workspaceDir,
		ProxyURL:             func() string { return "http://127.0.0.1:18781" },
		TunnelManager:        tunMgr,
		ForbiddenEnvVars:     []string{"KALY_MACHINE_CONTROL_TOKEN"},
		KillGrace:            300 * time.Millisecond,
		SSEKeepaliveInterval: 60 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("oar.NewManager: %v", err)
	}
	defer func() { _ = oarMgr.Close() }()

	mux := http.NewServeMux()
	oarMgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	tun1, err := tunMgr.Create(tunnel.CreateRequest{ThreadID: "thr_alpha"})
	if err != nil {
		t.Fatalf("create tun1: %v", err)
	}
	tun2, err := tunMgr.Create(tunnel.CreateRequest{ThreadID: "thr_beta"})
	if err != nil {
		t.Fatalf("create tun2: %v", err)
	}

	// Negative validation checks asserting exact JSON error codes.
	for _, tc := range []struct {
		name       string
		body       string
		wantStatus int
		wantCode   string
	}{
		{"invalid_thread_id", fmt.Sprintf(`{"thread_id":"../escape","tunnel_id":%q}`, tun1.ID()), http.StatusBadRequest, "invalid_thread_id"},
		{"forbidden_control_token", fmt.Sprintf(`{"thread_id":"thr_bad","tunnel_id":%q,"env":{"KALY_MACHINE_CONTROL_TOKEN":"override"}}`, tun1.ID()), http.StatusBadRequest, "invalid_env"},
		{"unknown_tunnel", `{"thread_id":"thr_missing","tunnel_id":"00000000000000000000000000000000"}`, http.StatusNotFound, "tunnel_not_found"},
	} {
		resp, err := http.Post(srv.URL+"/v1/oar/sessions", "application/json", strings.NewReader(tc.body))
		if err != nil {
			t.Fatalf("%s POST error: %v", tc.name, err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != tc.wantStatus || errBody["error"] != tc.wantCode {
			t.Fatalf("%s: got status=%d code=%q want %d %q", tc.name, resp.StatusCode, errBody["error"], tc.wantStatus, tc.wantCode)
		}
	}

	createSession := func(req oar.CreateSessionRequest) oar.CreateSessionResponse {
		b, _ := json.Marshal(req)
		resp, err := http.Post(srv.URL+"/v1/oar/sessions", "application/json", bytes.NewReader(b))
		if err != nil {
			t.Fatalf("POST /v1/oar/sessions: %v", err)
		}
		defer func() { _ = resp.Body.Close() }()
		if resp.StatusCode != http.StatusCreated {
			body, _ := io.ReadAll(resp.Body)
			t.Fatalf("create session failed: status=%d body=%s", resp.StatusCode, body)
		}
		var out oar.CreateSessionResponse
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatalf("decode create session: %v", err)
		}
		return out
	}

	// Session A also attempts to spoof authoritative Kaly env vars in req.Env;
	// The daemon must overwrite them with real authoritative values.
	sessA := createSession(oar.CreateSessionRequest{
		ThreadID:         "thr_alpha",
		TunnelID:         tun1.ID(),
		OARRuntime:       "claude-code",
		HarnessSessionID: "hs_001",
		Cwd:              workspaceDir,
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":          "1",
			"CUSTOM_TEST_VAR":             "hello-alpha",
			"TEST_SPAWN_GRANDCHILD":       "1",
			"TEST_IGNORE_SIGTERM":         "1",
			"KALY_TUNNEL_TOKEN_FILE": "/etc/passwd",
			"KALY_PROXY_URL":         "http://evil.invalid",
			"KALY_OAR_SESSION_DIR":   "/tmp/spoofed",
		},
	})
	sessB := createSession(oar.CreateSessionRequest{
		ThreadID:   "thr_beta",
		TunnelID:   tun2.ID(),
		OARRuntime: "codex",
		Cwd:        workspaceDir,
		Env: map[string]string{
			"GO_WANT_OAR_HELPER": "1",
			"CUSTOM_TEST_VAR":    "hello-beta",
		},
	})

	// Verify 0700 isolated session_dir permissions.
	for _, dir := range []string{sessA.SessionDir, sessB.SessionDir} {
		fi, err := os.Stat(dir)
		if err != nil {
			t.Fatalf("stat session_dir %s: %v", dir, err)
		}
		if fi.Mode().Perm() != 0o700 {
			t.Fatalf("expected 0700 on %s, got %04o", dir, fi.Mode().Perm())
		}
	}

	// Open SSE for Session A, verify real subprocess PID/PGID/env AND idle ": keepalive" comment.
	sseCtxA, sseCancelA := context.WithTimeout(context.Background(), 5*time.Second)
	defer sseCancelA()
	sseReqA, _ := http.NewRequestWithContext(sseCtxA, http.MethodGet, srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/events", nil)
	sseRespA, err := http.DefaultClient.Do(sseReqA)
	if err != nil {
		t.Fatalf("GET events A: %v", err)
	}
	defer func() { _ = sseRespA.Body.Close() }()

	if ct := sseRespA.Header.Get("Content-Type"); !strings.HasPrefix(ct, "text/event-stream") {
		t.Fatalf("expected text/event-stream, got %q", ct)
	}

	// Wait until runner_ready AND at least 1 ": keepalive" comment have arrived.
	var gotReadyA bool
	initA := readSSEUntil(t, sseRespA.Body, func(ev sseEvent, keepalives int) bool {
		if ev.Type == "runner_ready" {
			gotReadyA = true
		}
		return gotReadyA && keepalives >= 1
	})
	if len(initA.Events) == 0 || initA.Keepalives < 1 {
		t.Fatalf("expected runner_ready + keepalive, got %+v", initA)
	}

	type readySnapshot struct {
		PID                 int    `json:"pid"`
		PGID                int    `json:"pgid"`
		GrandchildPID       int    `json:"grandchild_pid"`
		ThreadID            string `json:"thread_id"`
		SessionID           string `json:"session_id"`
		SessionDir          string `json:"session_dir"`
		OARRuntime          string `json:"oar_runtime"`
		HarnessSessionID    string `json:"harness_session_id"`
		TunnelID            string `json:"tunnel_id"`
		TokenFile           string `json:"token_file"`
		ProxyURL            string `json:"proxy_url"`
		MCPBaseURL          string `json:"mcp_base_url"`
		MCPRuntimeURL       string `json:"mcp_runtime_url"`
		OpenAIBaseURL       string `json:"openai_base_url"`
		AnthropicBaseURL    string `json:"anthropic_base_url"`
		GeminiBaseURL       string `json:"gemini_base_url"`
		CustomVar           string `json:"custom_var"`
		ControlTokenPresent bool   `json:"control_token_present"`
		TokenReadOK         bool   `json:"token_read_ok"`
		SessionDirWriteOK   bool   `json:"session_dir_write_ok"`
	}
	var readyA readySnapshot
	if err := json.Unmarshal([]byte(initA.Events[0].Data), &readyA); err != nil {
		t.Fatalf("unmarshal readyA: %v", err)
	}

	// Verify real OS PID/PGID reported by the child process itself (not just struct echo).
	if readyA.PID != sessA.PID || readyA.PGID != sessA.PGID || readyA.PID != readyA.PGID {
		t.Fatalf("child real PID/PGID mismatch: child=(%d,%d) api=(%d,%d)", readyA.PID, readyA.PGID, sessA.PID, sessA.PGID)
	}
	if readyA.PGID == unix.Getpgrp() {
		t.Fatalf("child PGID %d must differ from daemon PGID", readyA.PGID)
	}
	if readyA.ControlTokenPresent {
		t.Fatal("KALY_MACHINE_CONTROL_TOKEN leaked into OAR child env!")
	}
	if !readyA.TokenReadOK || !readyA.SessionDirWriteOK {
		t.Fatalf("runner could not read token_file or write session_dir: %+v", readyA)
	}
	if readyA.SessionID != sessA.SessionID ||
		readyA.SessionDir != sessA.SessionDir ||
		readyA.TunnelID != tun1.ID() ||
		readyA.TokenFile != tun1.TokenFilePath() ||
		readyA.ThreadID != "thr_alpha" ||
		readyA.OARRuntime != "claude-code" ||
		readyA.HarnessSessionID != "hs_001" ||
		readyA.ProxyURL != "http://127.0.0.1:18781" ||
		readyA.MCPBaseURL != "http://127.0.0.1:18781/mcp" ||
		readyA.MCPRuntimeURL != "http://127.0.0.1:18781/mcp/runtime" ||
		readyA.OpenAIBaseURL != "http://127.0.0.1:18781/llm/openai" ||
		readyA.AnthropicBaseURL != "http://127.0.0.1:18781/llm/anthropic" ||
		readyA.GeminiBaseURL != "http://127.0.0.1:18781/llm/gemini" ||
		readyA.CustomVar != "hello-alpha" {
		t.Fatalf("unexpected/spoofed injected env snapshot: %+v", readyA)
	}
	if readyA.GrandchildPID <= 0 {
		t.Fatalf("expected grandchild PID > 0, got %d", readyA.GrandchildPID)
	}

	// Send prompt, steer, compact to Session A and verify replay via Last-Event-ID and after_seq.
	for _, ep := range []string{"prompt", "steer", "compact"} {
		resp, err := http.Post(srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/"+ep, "application/json", strings.NewReader(`{"msg":"`+ep+`"}`))
		if err != nil {
			t.Fatalf("POST %s: %v", ep, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusAccepted {
			t.Fatalf("POST %s status=%d", ep, resp.StatusCode)
		}
	}

	// Replay after seq=1 via Last-Event-ID header.
	replayCtx, replayCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer replayCancel()
	replayReq, _ := http.NewRequestWithContext(replayCtx, http.MethodGet, srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/events", nil)
	replayReq.Header.Set("Last-Event-ID", strconv.FormatUint(initA.Events[0].ID, 10))
	replayResp, err := http.DefaultClient.Do(replayReq)
	if err != nil {
		t.Fatalf("GET replay events: %v", err)
	}
	ackRes := readSSEUntil(t, replayResp.Body, func(ev sseEvent, _ int) bool { return ev.Type == "ack_compact" })
	_ = replayResp.Body.Close()
	if len(ackRes.Events) < 3 || ackRes.Events[0].Type != "ack_prompt" || ackRes.Events[1].Type != "ack_steer" || ackRes.Events[2].Type != "ack_compact" {
		t.Fatalf("unexpected Last-Event-ID replayed events: %+v", ackRes.Events)
	}

	// Replay with after_seq query param taking precedence over Last-Event-ID.
	afterSeqCtx, afterSeqCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer afterSeqCancel()
	afterSeqReq, _ := http.NewRequestWithContext(afterSeqCtx, http.MethodGet,
		srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/events?after_seq="+strconv.FormatUint(ackRes.Events[1].ID, 10), nil)
	afterSeqReq.Header.Set("Last-Event-ID", "0")
	afterSeqResp, err := http.DefaultClient.Do(afterSeqReq)
	if err != nil {
		t.Fatalf("GET after_seq events: %v", err)
	}
	afterSeqRes := readSSEUntil(t, afterSeqResp.Body, func(ev sseEvent, _ int) bool { return ev.Type == "ack_compact" })
	_ = afterSeqResp.Body.Close()
	if len(afterSeqRes.Events) != 1 || afterSeqRes.Events[0].Type != "ack_compact" {
		t.Fatalf("expected only ack_compact via after_seq, got %+v", afterSeqRes.Events)
	}

	// Abort Session A -> must SIGTERM->SIGKILL Session A + grandchild, emit session_closed with signal="killed",
	// close SSE stream cleanly to io.EOF, and leave sibling Session B untouched!
	abortResp, err := http.Post(srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/abort", "application/json", nil)
	if err != nil {
		t.Fatalf("POST abort A: %v", err)
	}
	_ = abortResp.Body.Close()
	if abortResp.StatusCode != http.StatusOK {
		t.Fatalf("abort status=%d", abortResp.StatusCode)
	}

	// Read stream A ALL THE WAY to io.EOF (stop == nil).
	tailRes := readSSEUntil(t, sseRespA.Body, nil)
	if !tailRes.HitEOF {
		t.Fatal("expected SSE stream A to reach io.EOF after session_closed")
	}
	if len(tailRes.Events) == 0 || tailRes.Events[len(tailRes.Events)-1].Type != "session_closed" {
		t.Fatalf("expected terminal session_closed event, got %+v", tailRes.Events)
	}
	var closedA struct {
		ExitCode int    `json:"exit_code"`
		Signal   string `json:"signal"`
	}
	if err := json.Unmarshal([]byte(tailRes.Events[len(tailRes.Events)-1].Data), &closedA); err != nil {
		t.Fatalf("unmarshal session_closed A: %v", err)
	}
	if closedA.ExitCode != -1 || closedA.Signal != "killed" {
		t.Fatalf("expected SIGKILL escalation exit_code=-1 signal=killed, got %+v", closedA)
	}

	// Both Session A and its SIGTERM-ignoring grandchild must be dead (ESRCH).
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if errors.Is(unix.Kill(-sessA.PGID, 0), unix.ESRCH) && errors.Is(unix.Kill(readyA.GrandchildPID, 0), unix.ESRCH) {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if !errors.Is(unix.Kill(-sessA.PGID, 0), unix.ESRCH) {
		t.Fatalf("session A process group %d still alive after abort!", sessA.PGID)
	}
	if !errors.Is(unix.Kill(readyA.GrandchildPID, 0), unix.ESRCH) {
		t.Fatalf("session A grandchild %d still alive after abort!", readyA.GrandchildPID)
	}

	// Prompting exited Session A must return 409 session_not_running.
	postExitResp, err := http.Post(srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"/prompt", "application/json", strings.NewReader(`{}`))
	if err != nil {
		t.Fatalf("POST prompt after exit: %v", err)
	}
	var postExitBody map[string]string
	_ = json.NewDecoder(postExitResp.Body).Decode(&postExitBody)
	_ = postExitResp.Body.Close()
	if postExitResp.StatusCode != http.StatusConflict || postExitBody["error"] != "session_not_running" {
		t.Fatalf("expected 409 session_not_running, got status=%d body=%v", postExitResp.StatusCode, postExitBody)
	}

	// Sibling Session B MUST still be alive with its own distinct real PGID and accepting prompts!
	promptBResp, err := http.Post(srv.URL+"/v1/oar/sessions/"+sessB.SessionID+"/prompt", "application/json", strings.NewReader(`{"hello":"beta"}`))
	if err != nil {
		t.Fatalf("POST prompt B: %v", err)
	}
	_ = promptBResp.Body.Close()
	if promptBResp.StatusCode != http.StatusAccepted {
		t.Fatalf("sibling session B was affected by A's abort! status=%d", promptBResp.StatusCode)
	}

	sseCtxB, sseCancelB := context.WithTimeout(context.Background(), 5*time.Second)
	defer sseCancelB()
	sseReqB, _ := http.NewRequestWithContext(sseCtxB, http.MethodGet, srv.URL+"/v1/oar/sessions/"+sessB.SessionID+"/events", nil)
	sseRespB, err := http.DefaultClient.Do(sseReqB)
	if err != nil {
		t.Fatalf("GET events B: %v", err)
	}
	eventsB := readSSEUntil(t, sseRespB.Body, func(ev sseEvent, _ int) bool { return ev.Type == "ack_prompt" })
	_ = sseRespB.Body.Close()
	if len(eventsB.Events) < 2 || eventsB.Events[0].Type != "runner_ready" || eventsB.Events[len(eventsB.Events)-1].Type != "ack_prompt" {
		t.Fatalf("unexpected events from sibling session B: %+v", eventsB.Events)
	}
	var readyB readySnapshot
	if err := json.Unmarshal([]byte(eventsB.Events[0].Data), &readyB); err != nil {
		t.Fatalf("unmarshal readyB: %v", err)
	}
	if readyB.PID != sessB.PID || readyB.PGID != sessB.PGID || readyB.PGID == readyA.PGID {
		t.Fatalf("sibling B real PID/PGID invalid: B=(%d,%d) api=(%d,%d) A.PGID=%d", readyB.PID, readyB.PGID, sessB.PID, sessB.PGID, readyA.PGID)
	}

	// Default DELETE Session B (WITHOUT ?cleanup=true) MUST preserve sessB.SessionDir/state.json!
	delReqB, _ := http.NewRequest(http.MethodDelete, srv.URL+"/v1/oar/sessions/"+sessB.SessionID, nil)
	delRespB, err := http.DefaultClient.Do(delReqB)
	if err != nil {
		t.Fatalf("default DELETE session B: %v", err)
	}
	_ = delRespB.Body.Close()
	if delRespB.StatusCode != http.StatusOK {
		t.Fatalf("default DELETE B status=%d", delRespB.StatusCode)
	}
	if _, err := os.Stat(filepath.Join(sessB.SessionDir, "state.json")); err != nil {
		t.Fatalf("default DELETE without cleanup=true unexpectedly removed state.json: %v", err)
	}

	// DELETE Session A WITH ?cleanup=true removes ONLY sessA.SessionDir, preserving sessB.SessionDir!
	for range 2 {
		delReqA, _ := http.NewRequest(http.MethodDelete, srv.URL+"/v1/oar/sessions/"+sessA.SessionID+"?cleanup=true", nil)
		delRespA, err := http.DefaultClient.Do(delReqA)
		if err != nil {
			t.Fatalf("DELETE session A: %v", err)
		}
		_ = delRespA.Body.Close()
		if delRespA.StatusCode != http.StatusOK {
			t.Fatalf("DELETE A status=%d", delRespA.StatusCode)
		}
	}
	if _, err := os.Stat(sessA.SessionDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected sessA.SessionDir removed with cleanup=true, stat err=%v", err)
	}
	if _, err := os.Stat(filepath.Join(sessB.SessionDir, "state.json")); err != nil {
		t.Fatalf("sibling sessB.SessionDir was unexpectedly removed: %v", err)
	}
}

func TestOARAbortDoesNotDeadlockOnBlockedStdin(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	tunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: t.TempDir()})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	defer func() { _ = tunMgr.Close() }()
	tun, err := tunMgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create tunnel: %v", err)
	}

	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:  filepath.Join(t.TempDir(), "sessions"),
		RunnerCmd:     exe,
		RunnerArgs:    []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:    t.TempDir(),
		TunnelManager: tunMgr,
		KillGrace:     200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("oar.NewManager: %v", err)
	}
	defer func() { _ = oarMgr.Close() }()

	mux := http.NewServeMux()
	oarMgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	sess, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_blocked_stdin",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER": "1",
			"TEST_BLOCK_STDIN":   "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	snap := sess.Snapshot()

	// Send a >64 KiB prompt (256 KiB) to a runner that never reads stdin so
	// SendCommand blocks on stdin.Write while holding stdinMu.
	bigPrompt := `{"text":"` + strings.Repeat("X", 256*1024) + `"}`
	promptDone := make(chan int, 1)
	go func() {
		resp, err := http.Post(srv.URL+"/v1/oar/sessions/"+snap.SessionID+"/prompt", "application/json", strings.NewReader(bigPrompt))
		if err != nil {
			promptDone <- -1
			return
		}
		_ = resp.Body.Close()
		promptDone <- resp.StatusCode
	}()

	time.Sleep(80 * time.Millisecond)

	// Abort MUST NOT deadlock on stdinMu or blocked pipe write.
	abortCtx, abortCancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer abortCancel()
	abortReq, _ := http.NewRequestWithContext(abortCtx, http.MethodPost, srv.URL+"/v1/oar/sessions/"+snap.SessionID+"/abort", nil)
	abortResp, err := http.DefaultClient.Do(abortReq)
	if err != nil {
		t.Fatalf("POST /abort deadlocked or failed on blocked stdin: %v", err)
	}
	_ = abortResp.Body.Close()
	if abortResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on abort, got %d", abortResp.StatusCode)
	}

	// Blocked prompt request must unwind promptly with 409 session_not_running and runner PGID must be gone.
	select {
	case status := <-promptDone:
		if status != http.StatusConflict {
			t.Fatalf("expected 409 Conflict from interrupted blocked prompt, got %d", status)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("blocked prompt request never unwound after abort")
	}
	if !errors.Is(unix.Kill(-snap.PGID, 0), unix.ESRCH) {
		t.Fatalf("runner PGID %d still alive after abort", snap.PGID)
	}
}

func TestOARAbortWithDetachedSetsidGrandchildHoldingStdout(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	tunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: t.TempDir()})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	defer func() { _ = tunMgr.Close() }()
	tun, err := tunMgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create tunnel: %v", err)
	}

	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:  filepath.Join(t.TempDir(), "sessions"),
		RunnerCmd:     exe,
		RunnerArgs:    []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:    t.TempDir(),
		TunnelManager: tunMgr,
		KillGrace:     200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("oar.NewManager: %v", err)
	}
	defer func() { _ = oarMgr.Close() }()

	mux := http.NewServeMux()
	oarMgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	sess, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_setsid",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":       "1",
			"TEST_DETACHED_GRANDCHILD": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	snap := sess.Snapshot()

	sseCtx, sseCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer sseCancel()
	sseReq, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, srv.URL+"/v1/oar/sessions/"+snap.SessionID+"/events", nil)
	sseResp, err := http.DefaultClient.Do(sseReq)
	if err != nil {
		t.Fatalf("GET events: %v", err)
	}
	defer func() { _ = sseResp.Body.Close() }()

	initRes := readSSEUntil(t, sseResp.Body, func(ev sseEvent, _ int) bool { return ev.Type == "runner_ready" })
	var ready struct {
		DetachedPID int `json:"detached_grandchild_pid"`
	}
	if err := json.Unmarshal([]byte(initRes.Events[0].Data), &ready); err != nil {
		t.Fatalf("unmarshal ready: %v", err)
	}
	if ready.DetachedPID <= 0 {
		t.Fatalf("expected detached grandchild PID > 0, got %d", ready.DetachedPID)
	}
	t.Cleanup(func() {
		_ = unix.Kill(ready.DetachedPID, unix.SIGKILL)
	})

	// Abort must return 200 promptly even while the detached setsid grandchild
	// still holds the stdout/stderr write descriptors open!
	abortCtx, abortCancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer abortCancel()
	abortReq, _ := http.NewRequestWithContext(abortCtx, http.MethodPost, srv.URL+"/v1/oar/sessions/"+snap.SessionID+"/abort", nil)
	abortResp, err := http.DefaultClient.Do(abortReq)
	if err != nil {
		t.Fatalf("POST /abort hung with detached setsid grandchild holding stdout: %v", err)
	}
	_ = abortResp.Body.Close()
	if abortResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on abort, got %d", abortResp.StatusCode)
	}

	tailRes := readSSEUntil(t, sseResp.Body, nil)
	if !tailRes.HitEOF || len(tailRes.Events) == 0 || tailRes.Events[len(tailRes.Events)-1].Type != "session_closed" {
		t.Fatalf("expected session_closed + EOF despite detached grandchild, got %+v", tailRes)
	}
	if !errors.Is(unix.Kill(-snap.PGID, 0), unix.ESRCH) {
		t.Fatalf("runner PGID %d still alive after abort", snap.PGID)
	}
}

func TestOAREventRingEvictionLargeLineTruncationPlainTextAndNormalExit(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)

	tunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: t.TempDir()})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	defer func() { _ = tunMgr.Close() }()
	tun, err := tunMgr.Create(tunnel.CreateRequest{})
	if err != nil {
		t.Fatalf("Create tunnel: %v", err)
	}

	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:    filepath.Join(t.TempDir(), "sessions"),
		RunnerCmd:       exe,
		RunnerArgs:      []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:      t.TempDir(),
		TunnelManager:   tunMgr,
		EventBufferSize: 4,         // small ring to verify FIFO eviction
		MaxLineBytes:    80 * 1024, // allows 70 KiB line, truncates 100 KiB line
	})
	if err != nil {
		t.Fatalf("oar.NewManager: %v", err)
	}
	defer func() { _ = oarMgr.Close() }()

	// Run #1: large buffer (16) to verify every emitted event type & >64 KiB line + truncation recovery.
	oarMgrFull, err := oar.NewManager(oar.Config{
		SessionsRoot:    filepath.Join(t.TempDir(), "sessions-full"),
		RunnerCmd:       exe,
		RunnerArgs:      []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:      t.TempDir(),
		TunnelManager:   tunMgr,
		EventBufferSize: 16,
		MaxLineBytes:    80 * 1024,
	})
	if err != nil {
		t.Fatalf("oar.NewManager full: %v", err)
	}
	defer func() { _ = oarMgrFull.Close() }()
	muxFull := http.NewServeMux()
	oarMgrFull.RegisterRoutes(muxFull)
	srvFull := httptest.NewServer(muxFull)
	defer srvFull.Close()

	sessFull, err := oarMgrFull.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_proto_full",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":       "1",
			"TEST_EMIT_PROTOCOL_CASES": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession full: %v", err)
	}
	sseCtx, sseCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer sseCancel()
	sseReq, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, srvFull.URL+"/v1/oar/sessions/"+sessFull.ID()+"/events", nil)
	sseResp, err := http.DefaultClient.Do(sseReq)
	if err != nil {
		t.Fatalf("GET events full: %v", err)
	}
	fullRes := readSSEUntil(t, sseResp.Body, nil)
	_ = sseResp.Body.Close()

	if !fullRes.HitEOF {
		t.Fatal("expected SSE EOF after normal process exit")
	}
	wantTypes := []string{
		"large_event",
		"runner_output_truncated",
		"after_truncate",
		"stdout",
		"message",
		"tail",
		"tail",
		"tail",
		"session_closed",
	}
	if len(fullRes.Events) != len(wantTypes) {
		t.Fatalf("event count=%d want %d: %+v", len(fullRes.Events), len(wantTypes), fullRes.Events)
	}
	for i, wt := range wantTypes {
		if fullRes.Events[i].Type != wt {
			t.Fatalf("event[%d].Type=%q want %q", i, fullRes.Events[i].Type, wt)
		}
	}
	if len(fullRes.Events[0].Data) <= 64*1024 {
		t.Fatalf("expected large_event > 64 KiB, got len=%d", len(fullRes.Events[0].Data))
	}
	var stdoutEv struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal([]byte(fullRes.Events[3].Data), &stdoutEv); err != nil || stdoutEv.Text != "plain non-json output line" {
		t.Fatalf("unexpected plain stdout wrapper: %s err=%v", fullRes.Events[3].Data, err)
	}
	var closedEv struct {
		ExitCode int    `json:"exit_code"`
		Signal   string `json:"signal"`
	}
	if err := json.Unmarshal([]byte(fullRes.Events[8].Data), &closedEv); err != nil || closedEv.ExitCode != 0 || closedEv.Signal != "" {
		t.Fatalf("expected clean exit_code=0 signal=\"\", got %+v", closedEv)
	}

	// Run #2: EventBufferSize=4 -> verify FIFO eviction retains only the latest 4 events (seq 6..9).
	sessRing, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_ring",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":       "1",
			"TEST_EMIT_PROTOCOL_CASES": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession ring: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for !sessRing.IsClosed() && time.Now().Before(deadline) {
		time.Sleep(15 * time.Millisecond)
	}
	if !sessRing.IsClosed() {
		t.Fatal("ring session did not exit cleanly")
	}
	ringEvents, _, closed := sessRing.ReadSince(0)
	if !closed || len(ringEvents) != 4 {
		t.Fatalf("expected 4 retained events after ring eviction, got closed=%v len=%d", closed, len(ringEvents))
	}
	if ringEvents[0].Seq != 6 || ringEvents[3].Seq != 9 || ringEvents[3].Type != "session_closed" {
		t.Fatalf("unexpected retained seq window: first=%+v last=%+v", ringEvents[0], ringEvents[3])
	}
}

func TestOARResetAndForbiddenEnvDrivenPurelyByConfig(t *testing.T) {
	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}

	tunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: t.TempDir()})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	defer func() { _ = tunMgr.Close() }()
	tun, err := tunMgr.Create(tunnel.CreateRequest{ThreadID: "thr_reset"})
	if err != nil {
		t.Fatalf("Create tunnel: %v", err)
	}

	sessionsRoot := filepath.Join(t.TempDir(), "sessions")
	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:     sessionsRoot,
		RunnerCmd:        exe,
		RunnerArgs:       []string{"-test.run=^TestOARHelperRunner$"},
		DefaultCwd:       t.TempDir(),
		TunnelManager:    tunMgr,
		ForbiddenEnvVars: []string{"CUSTOM_HOST_CONTROL_TOKEN"},
		KillGrace:        200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("oar.NewManager: %v", err)
	}
	defer func() { _ = oarMgr.Close() }()

	// ForbiddenEnvVars is honored strictly from config (zero hardcoded KALY_MACHINE_CONTROL_TOKEN).
	_, err = oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_bad_custom",
		TunnelID: tun.ID(),
		Env:      map[string]string{"CUSTOM_HOST_CONTROL_TOKEN": "secret"},
	})
	var httpErr *httpx.Error
	if !errors.As(err, &httpErr) || httpErr.Code != "invalid_env" || !strings.Contains(httpErr.Message, "CUSTOM_HOST_CONTROL_TOKEN") {
		t.Fatalf("expected invalid_env naming CUSTOM_HOST_CONTROL_TOKEN, got %v", err)
	}

	sess, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_reset_1",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":         "1",
			"KALY_MACHINE_CONTROL_TOKEN": "allowed-when-not-configured-forbidden",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}
	// Verify child actually received KALY_MACHINE_CONTROL_TOKEN when not listed in ForbiddenEnvVars.
	mux := http.NewServeMux()
	oarMgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()
	evResp, err := http.Get(srv.URL + "/v1/oar/sessions/" + sess.ID() + "/events")
	if err != nil {
		t.Fatalf("GET events: %v", err)
	}
	br := bufio.NewReader(evResp.Body)
	var readyData map[string]any
	for {
		line, readErr := br.ReadString('\n')
		if strings.HasPrefix(line, "data: ") {
			var parsed map[string]any
			if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &parsed) == nil && parsed["type"] == "runner_ready" {
				readyData = parsed
				break
			}
		}
		if readErr != nil {
			break
		}
	}
	_ = evResp.Body.Close()
	if readyData["control_token_value"] != "allowed-when-not-configured-forbidden" {
		t.Fatalf("expected child to receive KALY_MACHINE_CONTROL_TOKEN, got %+v", readyData)
	}
	snap := sess.Snapshot()
	if oarMgr.ActiveCount() != 1 {
		t.Fatalf("ActiveCount=%d want 1", oarMgr.ActiveCount())
	}

	// Verify Reset(false) terminates active runners while preserving session_dir on disk.
	marker := filepath.Join(snap.SessionDir, "checkpoint.json")
	if err := os.WriteFile(marker, []byte(`{"ok":true}`), 0o600); err != nil {
		t.Fatalf("write marker: %v", err)
	}
	termNoPurge, err := oarMgr.Reset(false)
	if err != nil || termNoPurge != 1 {
		t.Fatalf("Reset(false) = (%d, %v), want (1, nil)", termNoPurge, err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("expected checkpoint marker preserved on Reset(false), err=%v", err)
	}

	// Verify ActiveCount() excludes already-exited sessions and Reset counts only active ones.
	exiting, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_exited_1",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":       "1",
			"TEST_EMIT_PROTOCOL_CASES": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession exiting: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for !exiting.IsClosed() && time.Now().Before(deadline) {
		time.Sleep(15 * time.Millisecond)
	}
	if !exiting.IsClosed() || oarMgr.ActiveCount() != 0 {
		t.Fatalf("expected exited session closed with ActiveCount=0, closed=%t count=%d", exiting.IsClosed(), oarMgr.ActiveCount())
	}

	// Spawn an active session, then run Reset(true) to terminate AND purge all session_dirs.
	sessActive, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_reset_active",
		TunnelID: tun.ID(),
		Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
	})
	if err != nil {
		t.Fatalf("CreateSession active: %v", err)
	}
	snapActive := sessActive.Snapshot()
	terminated, err := oarMgr.Reset(true)
	if err != nil {
		t.Fatalf("oarMgr.Reset(true): %v", err)
	}
	if terminated != 1 {
		t.Fatalf("terminated=%d want 1 (exited session must not inflate count)", terminated)
	}
	if oarMgr.ActiveCount() != 0 {
		t.Fatalf("ActiveCount after Reset=%d want 0", oarMgr.ActiveCount())
	}
	if !errors.Is(unix.Kill(-snapActive.PGID, 0), unix.ESRCH) {
		t.Fatalf("runner PGID %d still alive after Reset", snapActive.PGID)
	}
	if _, err := os.Stat(snap.SessionDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected old session_dir purged after Reset(true), err=%v", err)
	}
	if _, err := os.Stat(snapActive.SessionDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected active session_dir purged after Reset(true), err=%v", err)
	}
	// Post-reset GetSession returns false and HTTP events endpoint returns 404.
	if _, ok := oarMgr.GetSession(sessActive.ID()); ok {
		t.Fatalf("expected GetSession(%s) == false after Reset", sessActive.ID())
	}
	ev404Resp, err := http.Get(srv.URL + "/v1/oar/sessions/" + sessActive.ID() + "/events")
	if err != nil {
		t.Fatalf("GET events after reset: %v", err)
	}
	_ = ev404Resp.Body.Close()
	if ev404Resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 for post-reset session events, got %d", ev404Resp.StatusCode)
	}

	// SIGTERM-ignoring runner must be serialized & SIGKILLed before Reset(true) returns.
	stubborn, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_sigterm_ignore",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":  "1",
			"TEST_IGNORE_SIGTERM": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession stubborn: %v", err)
	}
	stubbornSnap := stubborn.Snapshot()
	// Wait for runner_ready so SIGTERM handler is installed before Reset.
	stubbornEv, err := http.Get(srv.URL + "/v1/oar/sessions/" + stubborn.ID() + "/events")
	if err != nil {
		t.Fatalf("GET stubborn events: %v", err)
	}
	readyRes := readSSEUntil(t, stubbornEv.Body, func(ev sseEvent, _ int) bool {
		return ev.Type == "runner_ready"
	})
	_ = stubbornEv.Body.Close()
	if len(readyRes.Events) == 0 || readyRes.Events[len(readyRes.Events)-1].Type != "runner_ready" {
		t.Fatalf("expected runner_ready SSE event before Reset, got %+v", readyRes)
	}

	// Race two overlapping Reset(true) calls on the SIGTERM-ignoring runner:
	// the second caller MUST block behind resetMu until the first finishes SIGKILL + purge.
	type resetRes struct {
		term     int
		err      error
		pgidDead bool
		dirGone  bool
	}
	resCh := make(chan resetRes, 2)
	for i := range 2 {
		go func(delay time.Duration) {
			if delay > 0 {
				time.Sleep(delay)
			}
			term, rErr := oarMgr.Reset(true)
			pgidDead := errors.Is(unix.Kill(-stubbornSnap.PGID, 0), unix.ESRCH)
			_, statErr := os.Stat(stubbornSnap.SessionDir)
			resCh <- resetRes{
				term:     term,
				err:      rErr,
				pgidDead: pgidDead,
				dirGone:  errors.Is(statErr, os.ErrNotExist),
			}
		}(time.Duration(i) * 20 * time.Millisecond)
	}
	totalTerm := 0
	for range 2 {
		r := <-resCh
		if r.err != nil {
			t.Fatalf("overlapping Reset(true) error: %v", r.err)
		}
		if !r.pgidDead {
			t.Fatalf("overlapping Reset(true) returned before stubborn PGID %d died", stubbornSnap.PGID)
		}
		if !r.dirGone {
			t.Fatalf("overlapping Reset(true) returned before stubborn session_dir was purged")
		}
		totalTerm += r.term
	}
	if totalTerm != 1 {
		t.Fatalf("overlapping Reset(true) terminated=%d want 1", totalTerm)
	}

	// Concurrent CreateSession + Reset(true) race keeping surviving sessions, followed by
	// deterministic post-wg.Wait() registry <-> disk consistency verification (no TOCTOU).
	var (
		wg          sync.WaitGroup
		createdMu   sync.Mutex
		createdSess []*oar.Session
	)
	for i := range 3 {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			for j := range 2 {
				s, createErr := oarMgr.CreateSession(oar.CreateSessionRequest{
					ThreadID: fmt.Sprintf("thr_race_%d_%d", idx, j),
					TunnelID: tun.ID(),
					Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
				})
				if createErr != nil {
					t.Errorf("concurrent CreateSession %d/%d: %v", idx, j, createErr)
					return
				}
				if s.Snapshot().SessionDir == "" {
					t.Errorf("empty SessionDir for concurrent CreateSession %d/%d", idx, j)
				}
				createdMu.Lock()
				createdSess = append(createdSess, s)
				createdMu.Unlock()
			}
		}(i)
	}
	for range 2 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, resetErr := oarMgr.Reset(true); resetErr != nil {
				t.Errorf("concurrent Reset(true): %v", resetErr)
			}
		}()
	}
	wg.Wait()
	// After all goroutines settle, every surviving session in the registry MUST still have its
	// session_dir intact on disk.
	surviving := 0
	for _, s := range createdSess {
		if _, ok := oarMgr.GetSession(s.ID()); ok {
			surviving++
			if _, stErr := os.Stat(s.Snapshot().SessionDir); stErr != nil {
				t.Errorf("surviving session %s missing SessionDir %s: %v", s.ID(), s.Snapshot().SessionDir, stErr)
			}
		}
	}
	if surviving != oarMgr.ActiveCount() {
		t.Fatalf("surviving count mismatch: tracked=%d ActiveCount=%d", surviving, oarMgr.ActiveCount())
	}
	survivingDirs, rdErr := os.ReadDir(sessionsRoot)
	if rdErr != nil && !errors.Is(rdErr, os.ErrNotExist) {
		t.Fatalf("ReadDir sessionsRoot after concurrent race: %v", rdErr)
	}
	if len(survivingDirs) != surviving {
		t.Fatalf("on-disk session_dir count=%d does not match surviving=%d", len(survivingDirs), surviving)
	}
	// Final Reset(true) leaves zero active sessions and clean root on disk.
	if _, err := oarMgr.Reset(true); err != nil {
		t.Fatalf("final Reset(true): %v", err)
	}
	if oarMgr.ActiveCount() != 0 {
		t.Fatalf("ActiveCount after concurrent race=%d want 0", oarMgr.ActiveCount())
	}
	afterResetDirs, rdErr := os.ReadDir(sessionsRoot)
	if rdErr != nil && !errors.Is(rdErr, os.ErrNotExist) {
		t.Fatalf("ReadDir sessionsRoot after final Reset(true): %v", rdErr)
	}
	if len(afterResetDirs) != 0 {
		t.Fatalf("expected 0 session_dirs after final Reset(true), found %d", len(afterResetDirs))
	}

	// Same-thread concurrent CreateSession + DeleteSession(cleanup=true) MUST preserve the
	// shared session_dir while any sibling session or in-flight creator remains active!
	const sharedThreadID = "thr_shared_dir_guard"
	sShared1, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: sharedThreadID,
		TunnelID: tun.ID(),
		Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
	})
	if err != nil {
		t.Fatalf("CreateSession sShared1: %v", err)
	}
	sharedMarker := filepath.Join(sShared1.Snapshot().SessionDir, "sibling.txt")
	if err := os.WriteFile(sharedMarker, []byte("keep-sibling"), 0o600); err != nil {
		t.Fatalf("write sharedMarker: %v", err)
	}
	var sharedWG sync.WaitGroup
	var sShared2 *oar.Session
	sharedWG.Add(2)
	go func() {
		defer sharedWG.Done()
		s2, cErr := oarMgr.CreateSession(oar.CreateSessionRequest{
			ThreadID: sharedThreadID,
			TunnelID: tun.ID(),
			Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
		})
		if cErr != nil {
			t.Errorf("concurrent sibling CreateSession: %v", cErr)
			return
		}
		sShared2 = s2
	}()
	go func() {
		defer sharedWG.Done()
		time.Sleep(10 * time.Millisecond)
		if dErr := oarMgr.DeleteSession(sShared1.ID(), true); dErr != nil {
			t.Errorf("DeleteSession(cleanup=true) on sibling: %v", dErr)
		}
	}()
	sharedWG.Wait()
	if sShared2 == nil {
		t.Fatal("expected sibling sShared2 to succeed")
	}
	if got, err := os.ReadFile(sharedMarker); err != nil || string(got) != "keep-sibling" {
		t.Fatalf("DeleteSession(cleanup=true) damaged sibling session_dir: got=%q err=%v", string(got), err)
	}
	// Deleting the LAST sibling session with cleanup=true removes the session_dir cleanly!
	if err := oarMgr.DeleteSession(sShared2.ID(), true); err != nil {
		t.Fatalf("DeleteSession last sibling: %v", err)
	}
	if _, err := os.Stat(sShared2.Snapshot().SessionDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected shared session_dir removed after last sibling deleted, err=%v", err)
	}

	// Manager remains open and can spawn fresh sessions immediately after Reset, with intact dir on disk.
	sess2, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_reset_2",
		TunnelID: tun.ID(),
		Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
	})
	if err != nil {
		t.Fatalf("CreateSession after Reset: %v", err)
	}
	if _, err := os.Stat(sess2.Snapshot().SessionDir); err != nil {
		t.Fatalf("post-Reset SessionDir missing on disk: %v", err)
	}
	if err := oarMgr.DeleteSession(sess2.ID(), true); err != nil {
		t.Fatalf("DeleteSession post-Reset: %v", err)
	}

	// cleanupCreatedDir discrimination: failing cmd.Start() removes newly created empty sessionDir
	// (created=true) while preserving pre-existing sessionDir & files (created=false)!
	badExec := filepath.Join(t.TempDir(), "not-a-valid-exec")
	if err := os.WriteFile(badExec, []byte("not-an-elf-or-shebang"), 0o755); err != nil {
		t.Fatalf("write badExec: %v", err)
	}
	failRoot := filepath.Join(t.TempDir(), "fail-sessions")
	failMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:  failRoot,
		RunnerCmd:     badExec,
		DefaultCwd:    t.TempDir(),
		TunnelManager: tunMgr,
		KillGrace:     200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager failMgr: %v", err)
	}
	defer failMgr.Close()
	// (a) created=true: non-existent thread dir must NOT remain on disk after spawn failure.
	if _, err := failMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_fail_new",
		TunnelID: tun.ID(),
	}); err == nil {
		t.Fatal("expected spawn failure for badExec")
	}
	entriesFailNew, rdErr := os.ReadDir(failRoot)
	if rdErr != nil && !errors.Is(rdErr, os.ErrNotExist) {
		t.Fatalf("ReadDir failRoot after spawn failure: %v", rdErr)
	}
	if len(entriesFailNew) != 0 {
		t.Fatalf("expected newly created session_dir cleaned up on spawn failure, found %d entries", len(entriesFailNew))
	}
	// (b) created=false with EMPTY pre-existing dir: MUST survive spawn failure (discriminates
	//     if !createdSessionDir rather than relying on ENOTEMPTY from files inside the dir)!
	preEmptyDir := filepath.Join(failRoot, "thr_fail_pre_empty")
	if err := os.MkdirAll(preEmptyDir, 0o700); err != nil {
		t.Fatalf("mkdir preEmptyDir: %v", err)
	}
	if _, err := failMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_fail_pre_empty",
		TunnelID: tun.ID(),
	}); err == nil {
		t.Fatal("expected spawn failure for empty pre-existing dir")
	}
	if fi, err := os.Stat(preEmptyDir); err != nil || !fi.IsDir() {
		t.Fatalf("empty pre-existing session_dir was wrongly removed on spawn failure: err=%v", err)
	}
	// (c) created=false with populated pre-existing dir: marker survives untouched!
	preDir := filepath.Join(failRoot, "thr_fail_pre")
	if err := os.MkdirAll(preDir, 0o700); err != nil {
		t.Fatalf("mkdir preDir: %v", err)
	}
	markerPath := filepath.Join(preDir, "keep.txt")
	if err := os.WriteFile(markerPath, []byte("preserve-me"), 0o600); err != nil {
		t.Fatalf("write marker: %v", err)
	}
	if _, err := failMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_fail_pre",
		TunnelID: tun.ID(),
	}); err == nil {
		t.Fatal("expected spawn failure for pre-existing dir")
	}
	if got, err := os.ReadFile(markerPath); err != nil || string(got) != "preserve-me" {
		t.Fatalf("pre-existing session_dir marker was damaged on spawn failure: got=%q err=%v", string(got), err)
	}
	// (d) exec.LookPath failure (runner_not_found) MUST NOT create any directory in sessionsRoot!
	missingBinRoot := filepath.Join(t.TempDir(), "missing-bin-sessions")
	missingBinMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:  missingBinRoot,
		RunnerCmd:     "definitely-nonexistent-oar-runner-binary-xyz",
		DefaultCwd:    t.TempDir(),
		TunnelManager: tunMgr,
		KillGrace:     200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager missingBinMgr: %v", err)
	}
	defer missingBinMgr.Close()
	if _, err := missingBinMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_no_runner",
		TunnelID: tun.ID(),
	}); err == nil {
		t.Fatal("expected runner_not_found error")
	} else {
		var httpErr *httpx.Error
		if !errors.As(err, &httpErr) || httpErr.Code != "runner_not_found" {
			t.Fatalf("expected runner_not_found error, got %v", err)
		}
	}
	entriesMissingBin, rdErr := os.ReadDir(missingBinRoot)
	if rdErr != nil && !errors.Is(rdErr, os.ErrNotExist) {
		t.Fatalf("ReadDir missingBinRoot: %v", rdErr)
	}
	if len(entriesMissingBin) != 0 {
		t.Fatalf("runner_not_found leaked %d dirs in sessionsRoot", len(entriesMissingBin))
	}

	// Dual concurrent Close() blocking on a live SIGTERM-ignoring runner: BOTH Close() callers
	// must wait until the stubborn process group is dead and ActiveCount == 0.
	stubbornClose, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_dual_close",
		TunnelID: tun.ID(),
		Env: map[string]string{
			"GO_WANT_OAR_HELPER":  "1",
			"TEST_IGNORE_SIGTERM": "1",
		},
	})
	if err != nil {
		t.Fatalf("CreateSession stubbornClose: %v", err)
	}
	stubbornCloseSnap := stubbornClose.Snapshot()
	closeEvResp, err := http.Get(srv.URL + "/v1/oar/sessions/" + stubbornClose.ID() + "/events")
	if err != nil {
		t.Fatalf("GET stubbornClose events: %v", err)
	}
	closeReady := readSSEUntil(t, closeEvResp.Body, func(ev sseEvent, _ int) bool {
		return ev.Type == "runner_ready"
	})
	_ = closeEvResp.Body.Close()
	if len(closeReady.Events) == 0 || closeReady.Events[len(closeReady.Events)-1].Type != "runner_ready" {
		t.Fatalf("expected runner_ready before dual Close(), got %+v", closeReady)
	}
	closeDeadCh := make(chan bool, 2)
	var closeWG sync.WaitGroup
	closeWG.Add(3)
	go func() {
		defer closeWG.Done()
		s, cErr := oarMgr.CreateSession(oar.CreateSessionRequest{
			ThreadID: "thr_closing_race",
			TunnelID: tun.ID(),
			Env:      map[string]string{"GO_WANT_OAR_HELPER": "1"},
		})
		if cErr != nil {
			var httpErr *httpx.Error
			if !errors.As(cErr, &httpErr) || httpErr.Code != "manager_closed" {
				t.Errorf("unexpected error racing Close(): %v", cErr)
			}
		} else if s != nil {
			_ = oarMgr.DeleteSession(s.ID(), true)
		}
	}()
	for i := range 2 {
		go func(delay time.Duration) {
			defer closeWG.Done()
			if delay > 0 {
				time.Sleep(delay)
			}
			oarMgr.Close()
			closeDeadCh <- errors.Is(unix.Kill(-stubbornCloseSnap.PGID, 0), unix.ESRCH)
		}(time.Duration(i) * 20 * time.Millisecond)
	}
	closeWG.Wait()
	for range 2 {
		if !<-closeDeadCh {
			t.Fatalf("concurrent Close() returned before stubborn PGID %d died", stubbornCloseSnap.PGID)
		}
	}
	if oarMgr.ActiveCount() != 0 {
		t.Fatalf("expected ActiveCount=0 after Close(), got %d", oarMgr.ActiveCount())
	}

	// Deterministic post-Close() CreateSession rejects with manager_closed without creating any dir!
	postCloseDir := filepath.Join(sessionsRoot, "thr_post_close_never")
	if _, err := oarMgr.CreateSession(oar.CreateSessionRequest{
		ThreadID: "thr_post_close_never",
		TunnelID: tun.ID(),
	}); err == nil {
		t.Fatal("expected manager_closed error after Close()")
	} else {
		var httpErr *httpx.Error
		if !errors.As(err, &httpErr) || httpErr.Code != "manager_closed" {
			t.Fatalf("expected manager_closed after Close(), got %v", err)
		}
	}
	if _, err := os.Stat(postCloseDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("post-Close CreateSession created directory %s on disk (err=%v)", postCloseDir, err)
	}
}
