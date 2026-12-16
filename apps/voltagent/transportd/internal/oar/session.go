package oar

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

const (
	defaultEventBufferSize = 512
	defaultMaxLineBytes    = 4 * 1024 * 1024 // 4 MiB
	maxStderrLogBytes      = 64 * 1024

	// abortStdinWriteTimeout bounds the best-effort {"type":"abort"} write on
	// runner stdin so a full pipe buffer can never stall -pgid termination.
	abortStdinWriteTimeout = 25 * time.Millisecond

	// pipeDrainTimeout bounds how long transportd waits for stdout/stderr pipes
	// to reach EOF after the runner process exits (preventing detached setsid
	// grandchildren that inherited stdout/stderr from hanging shutdown).
	pipeDrainTimeout = 200 * time.Millisecond
)

// ErrSessionNotRunning indicates a command was sent after the runner exited or closed.
var ErrSessionNotRunning = errors.New("oar session is not running")

// Event is one ordered NDJSON record captured from an OAR runner or synthesized
// on terminal process exit (type "session_closed").
type Event struct {
	Seq  uint64
	Type string
	Data json.RawMessage
}

type runnerCommand struct {
	Type    string          `json:"type"`
	Payload json.RawMessage `json:"payload,omitempty"`
}

// Session tracks a single running or recently exited Machine-local OAR runner
// process group, its serialized stdin writer, and its bounded SSE event log.
//
// Concurrency and lock ordering contract:
//   - stdinMu and mu are never nested across each other (except stdinMu holding
//     methods calling lock-only IsClosed(), never mu calling into stdinMu).
//   - stdin is an immutable *os.File pipe write end; concurrent SetWriteDeadline
//     calls on stdin are safe per Go's os.File netpoller semantics and are used
//     by Abort / exit teardown to unblock stalled writes immediately.
//   - mu guards events, nextSeq, closed, and notify. events is a fixed-cap FIFO
//     ring (maxEvents, default 512) dropping the oldest entry on overflow.
//   - notify uses a close-and-replace broadcast channel while open, and remains
//     permanently closed once closed == true (after terminal session_closed).
//   - termOnce guarantees -pgid termination executes at most once, preventing
//     repeated Abort/Delete/Close calls from signaling a recycled OS PGID.
type Session struct {
	id         string
	threadID   string
	tunnelID   string
	sessionDir string
	pid        int
	pgid       int
	landlock   LandlockStatus
	log        *log.Logger

	stdin       *os.File
	stdinMu     sync.Mutex
	stdinClosed bool

	mu        sync.Mutex
	events    []Event
	maxEvents int
	nextSeq   uint64
	closed    bool
	notify    chan struct{}

	termOnce sync.Once
	exited   chan struct{}
}

func newSession(
	id, threadID, tunnelID, sessionDir string,
	cmd *exec.Cmd,
	stdinW, stdoutR, stderrR *os.File,
	landlock LandlockStatus,
	maxEvents, maxLineBytes int,
	logger *log.Logger,
) *Session {
	if maxEvents <= 0 {
		maxEvents = defaultEventBufferSize
	}
	if maxLineBytes <= 0 {
		maxLineBytes = defaultMaxLineBytes
	}
	if logger == nil {
		logger = log.Default()
	}

	pid := cmd.Process.Pid
	s := &Session{
		id:         id,
		threadID:   threadID,
		tunnelID:   tunnelID,
		sessionDir: sessionDir,
		pid:        pid,
		pgid:       pid, // spawned with Setpgid: true -> pgid == pid
		landlock:   landlock,
		log:        logger,
		stdin:      stdinW,
		events:     make([]Event, 0, min(maxEvents, 64)),
		maxEvents:  maxEvents,
		notify:     make(chan struct{}),
		exited:     make(chan struct{}),
	}

	stdoutDone := make(chan struct{})
	stderrDone := make(chan struct{})

	go func() {
		defer close(stdoutDone)
		s.readStdoutLoop(stdoutR, maxLineBytes)
	}()
	go func() {
		defer close(stderrDone)
		s.drainStderr(stderrR)
	}()
	go func() {
		defer close(s.exited)

		// Wait on the runner process independently of pipe EOF because stdout/stderr
		// are owned explicit os.Pipe descriptors (not exec.Cmd.StdoutPipe).
		waitErr := cmd.Wait()
		s.cancelAndCloseStdin()

		// Allow buffered output written prior to exit to drain, while bounding the
		// wait so a detached setsid grandchild holding stdout/stderr cannot hang
		// session termination or daemon shutdown.
		drainCtx, drainCancel := context.WithTimeout(context.Background(), pipeDrainTimeout)
		waitOrForceClose(drainCtx, stdoutDone, stdoutR)
		waitOrForceClose(drainCtx, stderrDone, stderrR)
		drainCancel()

		exitCode, sigName := extractExitStatus(cmd.ProcessState, waitErr)
		s.finish(exitCode, sigName)
	}()

	return s
}

func waitOrForceClose(ctx context.Context, done <-chan struct{}, r *os.File) {
	select {
	case <-done:
	case <-ctx.Done():
		_ = r.SetReadDeadline(time.Now())
		_ = r.Close()
		<-done
	}
}

// ID returns the session's 32-char lowercase hex identifier.
func (s *Session) ID() string { return s.id }

// Landlock returns the Landlock probe/application result recorded at spawn.
func (s *Session) Landlock() LandlockStatus { return s.landlock }

// IsClosed reports whether the runner has exited and closed its event log.
func (s *Session) IsClosed() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.closed
}

// Snapshot returns the JSON response payload describing this session.
func (s *Session) Snapshot() CreateSessionResponse {
	status := "running"
	if s.IsClosed() {
		status = "closed"
	}
	return CreateSessionResponse{
		SessionID:  s.id,
		ThreadID:   s.threadID,
		TunnelID:   s.tunnelID,
		SessionDir: s.sessionDir,
		PID:        s.pid,
		PGID:       s.pgid,
		Status:     status,
		Landlock:   s.landlock,
	}
}

// SendCommand writes a single NDJSON command frame to the runner's stdin.
// Returns ErrSessionNotRunning if the runner has already exited or closed stdin.
func (s *Session) SendCommand(cmdType string, payload json.RawMessage) error {
	line, err := json.Marshal(runnerCommand{
		Type:    cmdType,
		Payload: payload,
	})
	if err != nil {
		return fmt.Errorf("marshal runner command: %w", err)
	}
	line = append(line, '\n')

	s.stdinMu.Lock()
	defer s.stdinMu.Unlock()
	if s.stdinClosed || s.IsClosed() {
		return ErrSessionNotRunning
	}
	if _, err := s.stdin.Write(line); err != nil {
		s.stdinClosed = true
		_ = s.stdin.Close()
		return ErrSessionNotRunning
	}
	return nil
}

// Abort best-effort delivers {"type":"abort"} without ever blocking on stdinMu
// or a full stdin pipe, then terminates the runner's Unix process group (-pgid)
// with SIGTERM -> SIGKILL escalation and ensures stdin is closed.
func (s *Session) Abort(killGrace time.Duration) {
	// Never block on stdinMu (a concurrent SendCommand may be blocked on a full
	// 64 KiB pipe buffer if the runner stopped reading stdin).
	if s.stdinMu.TryLock() {
		if !s.stdinClosed && s.stdin != nil && !s.IsClosed() {
			_ = s.stdin.SetWriteDeadline(time.Now().Add(abortStdinWriteTimeout))
			_, _ = s.stdin.Write([]byte("{\"type\":\"abort\"}\n"))
			_ = s.stdin.SetWriteDeadline(time.Time{})
			s.stdinClosed = true
			_ = s.stdin.Close()
		}
		s.stdinMu.Unlock()
	} else if s.stdin != nil {
		// Interrupt any stalled concurrent SendCommand write immediately so it
		// unwinds without waiting for pipe EOF.
		_ = s.stdin.SetWriteDeadline(time.Now())
	}

	s.terminateProcessGroup(killGrace)
	s.cancelAndCloseStdin()
}

// ReadSince atomically returns buffered events with Seq > afterSeq, the current
// broadcast notify channel, and whether the session has closed.
func (s *Session) ReadSince(afterSeq uint64) ([]Event, <-chan struct{}, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()

	var out []Event
	for _, ev := range s.events {
		if ev.Seq > afterSeq {
			out = append(out, ev)
		}
	}
	return out, s.notify, s.closed
}

func (s *Session) cancelAndCloseStdin() {
	if s.stdin != nil {
		_ = s.stdin.SetWriteDeadline(time.Now())
	}
	s.stdinMu.Lock()
	defer s.stdinMu.Unlock()
	if !s.stdinClosed && s.stdin != nil {
		s.stdinClosed = true
		_ = s.stdin.Close()
	}
}

func (s *Session) readStdoutLoop(stdout *os.File, maxLineBytes int) {
	defer func() { _ = stdout.Close() }()
	br := bufio.NewReaderSize(stdout, 64*1024)

	for {
		line, truncated, err := readLineBounded(br, maxLineBytes)
		if truncated {
			msg, _ := json.Marshal(map[string]any{
				"type":      "runner_output_truncated",
				"max_bytes": maxLineBytes,
			})
			s.appendEvent("runner_output_truncated", msg)
		} else if len(line) > 0 {
			evType, data := parseRunnerLine(line)
			if len(data) > 0 {
				s.appendEvent(evType, data)
			}
		}
		if err != nil {
			return
		}
	}
}

func (s *Session) drainStderr(stderr *os.File) {
	defer func() { _ = stderr.Close() }()
	var buf bytes.Buffer
	limited := io.LimitReader(stderr, maxStderrLogBytes)
	_, _ = io.Copy(&buf, limited)
	// Drain any remaining stderr bytes so the child process never blocks on a full pipe.
	_, _ = io.Copy(io.Discard, stderr)
	if text := strings.TrimSpace(buf.String()); text != "" {
		s.log.Printf("oar session %s (thread=%s) stderr: %s", s.id, s.threadID, text)
	}
}

func (s *Session) appendEvent(evType string, data json.RawMessage) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return
	}
	s.pushEventLocked(evType, data)
	close(s.notify)
	s.notify = make(chan struct{})
}

func (s *Session) finish(exitCode int, sigName string) {
	payload, _ := json.Marshal(map[string]any{
		"type":      "session_closed",
		"exit_code": exitCode,
		"signal":    sigName,
	})

	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return
	}
	s.pushEventLocked("session_closed", payload)
	s.closed = true
	close(s.notify)
}

func (s *Session) pushEventLocked(evType string, data json.RawMessage) {
	s.nextSeq++
	ev := Event{
		Seq:  s.nextSeq,
		Type: evType,
		Data: append(json.RawMessage(nil), data...),
	}
	if len(s.events) < s.maxEvents {
		s.events = append(s.events, ev)
		return
	}
	copy(s.events, s.events[1:])
	s.events[len(s.events)-1] = ev
}

// readLineBounded reads one newline-delimited record up to maxBytes.
// If a line exceeds maxBytes, remaining bytes until '\n' (or EOF) are discarded
// and truncated=true is returned so oversized output cannot OOM transportd.
func readLineBounded(br *bufio.Reader, maxBytes int) ([]byte, bool, error) {
	var buf []byte
	truncated := false

	for {
		frag, err := br.ReadSlice('\n')
		if !truncated {
			if len(buf)+len(frag) > maxBytes {
				truncated = true
				buf = nil
			} else {
				buf = append(buf, frag...)
			}
		}
		if errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		if truncated {
			return nil, true, err
		}
		trimmed := bytes.TrimRight(buf, "\r\n")
		if err != nil {
			if errors.Is(err, io.EOF) && len(trimmed) > 0 {
				return trimmed, false, io.EOF
			}
			return nil, false, err
		}
		return trimmed, false, nil
	}
}

func parseRunnerLine(line []byte) (string, json.RawMessage) {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return "", nil
	}

	if json.Valid(trimmed) {
		var envelope struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal(trimmed, &envelope); err == nil {
			if evType := sanitizeEventName(envelope.Type); evType != "" {
				return evType, json.RawMessage(trimmed)
			}
		}
		return "message", json.RawMessage(trimmed)
	}

	wrapped, _ := json.Marshal(map[string]any{
		"type": "stdout",
		"text": string(trimmed),
	})
	return "stdout", wrapped
}

func sanitizeEventName(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" || strings.ContainsAny(s, "\r\n") {
		return ""
	}
	return s
}

func extractExitStatus(ps *os.ProcessState, waitErr error) (int, string) {
	if ps != nil {
		if ws, ok := ps.Sys().(syscall.WaitStatus); ok {
			if ws.Signaled() {
				return -1, ws.Signal().String()
			}
			return ws.ExitStatus(), ""
		}
		return ps.ExitCode(), ""
	}
	if waitErr != nil {
		return -1, ""
	}
	return 0, ""
}

// terminateProcessGroup signals only the runner's Unix process group (-pgid)
// with SIGTERM, waits up to killGrace for the runner to exit, and escalates to
// SIGKILL on -pgid if the runner or any grandchild in the process group survives.
// Guarded by termOnce (and skipped if exited is already closed) so repeated
// Abort/Delete/Close calls can never signal a recycled OS PGID.
func (s *Session) terminateProcessGroup(killGrace time.Duration) {
	s.termOnce.Do(func() {
		if s.pgid <= 0 {
			return
		}
		if killGrace <= 0 {
			killGrace = defaultKillGrace
		}

		select {
		case <-s.exited:
			// Runner already exited and was reaped earlier; do not signal -pgid
			// because the OS may have already recycled this PGID.
			return
		default:
		}

		_ = unix.Kill(-s.pgid, unix.SIGTERM)

		timer := time.NewTimer(killGrace)
		defer timer.Stop()

		select {
		case <-s.exited:
			// Runner exited promptly on SIGTERM; immediately sweep any surviving
			// in-group grandchild that ignored SIGTERM before returning.
			if unix.Kill(-s.pgid, 0) == nil {
				_ = unix.Kill(-s.pgid, unix.SIGKILL)
			}
		case <-timer.C:
			_ = unix.Kill(-s.pgid, unix.SIGKILL)
			<-s.exited
		}
	})
}
