package oar

import (
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

func newWhiteboxFixture(t *testing.T, runnerCmd string, runnerArgs []string) (*Manager, string, string) {
	t.Helper()
	// Place sessionsRoot strictly under os.TempDir() so ValidateSessionsRoot succeeds
	// regardless of whether $HOME overlaps with t.TempDir().
	baseDir, err := os.MkdirTemp("", "kaly-oar-wb-*")
	if err != nil {
		t.Fatalf("MkdirTemp: %v", err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(baseDir) })

	runtimeDir := filepath.Join(baseDir, "runtime")
	sessionsRoot := filepath.Join(baseDir, "sessions")
	workDir := filepath.Join(baseDir, "work")
	if err := os.MkdirAll(workDir, 0o700); err != nil {
		t.Fatalf("MkdirAll workDir: %v", err)
	}

	tunMgr, err := tunnel.NewManager(tunnel.Config{RuntimeDir: runtimeDir})
	if err != nil {
		t.Fatalf("tunnel.NewManager: %v", err)
	}
	t.Cleanup(func() { _ = tunMgr.Close() })

	tun, err := tunMgr.Create(tunnel.CreateRequest{ThreadID: "thr_wb_tun"})
	if err != nil {
		t.Fatalf("tunnel.Create: %v", err)
	}

	mgr, err := NewManager(Config{
		SessionsRoot:  sessionsRoot,
		RunnerCmd:     runnerCmd,
		RunnerArgs:    runnerArgs,
		DefaultCwd:    workDir,
		TunnelManager: tunMgr,
		KillGrace:     200 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	t.Cleanup(func() { _ = mgr.Close() })
	return mgr, sessionsRoot, tun.ID()
}

// TestManager_WhiteboxInFlightDirGuards deterministically verifies P2-3:
// (1) DeleteSession(s1, true) preserves sessionDir while sibling s2 is inside s2.Abort();
// (2) DeleteSession(cleanup=true) preserves sessionDir while inFlightDirs[sessionDir] > 0
//     with zero entries in m.sessions;
// (3) Non-recursive os.Remove on spawn failure leaves an unexpected file inside a newly
//     created sessionDir intact;
// (4) Dual concurrent failing CreateSession calls on a brand-new thread_id leave zero orphan dirs.
func TestManager_WhiteboxInFlightDirGuards(t *testing.T) {
	// Subtest 1: Sibling DeleteSession(s1, true) MUST preserve sessionDir while s2 is in Abort().
	t.Run("DeleteSessionPreservesDirAcrossSiblingAbort", func(t *testing.T) {
		sleepBin := "/bin/sleep"
		if _, err := os.Stat(sleepBin); err != nil {
			t.Skip("requires /bin/sleep")
		}
		mgr, sessionsRoot, tunID := newWhiteboxFixture(t, sleepBin, []string{"60"})

		const thr = "thr_dual_delete_abort"
		s1, err := mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID})
		if err != nil {
			t.Fatalf("CreateSession s1: %v", err)
		}
		s2, err := mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID})
		if err != nil {
			t.Fatalf("CreateSession s2: %v", err)
		}
		dir := filepath.Join(sessionsRoot, thr)
		marker := filepath.Join(dir, "sibling-alive.txt")
		if err := os.WriteFile(marker, []byte("still-draining"), 0o600); err != nil {
			t.Fatalf("write marker: %v", err)
		}

		s2InAbort := make(chan struct{})
		releaseS2Abort := make(chan struct{})
		mgr.onBeforeDeleteAbort = func(sessionID, _ string) {
			if sessionID == s2.ID() {
				close(s2InAbort)
				<-releaseS2Abort
			}
		}

		s2Done := make(chan error, 1)
		go func() {
			s2Done <- mgr.DeleteSession(s2.ID(), true)
		}()

		select {
		case <-s2InAbort:
		case <-time.After(2 * time.Second):
			close(releaseS2Abort)
			t.Fatal("timed out waiting for s2 to enter Abort window")
		}

		// s2 has ALREADY been deleted from m.sessions, so ONLY inFlightDirs protects sessionDir!
		mgr.mu.RLock()
		_, s2StillMapped := mgr.sessions[s2.ID()]
		mgr.mu.RUnlock()
		if s2StillMapped {
			close(releaseS2Abort)
			t.Fatal("expected s2 already deleted from m.sessions before Abort hook")
		}

		if err := mgr.DeleteSession(s1.ID(), true); err != nil {
			close(releaseS2Abort)
			t.Fatalf("DeleteSession s1: %v", err)
		}
		// Dir and marker MUST still exist while s2 is draining in Abort()!
		if got, err := os.ReadFile(marker); err != nil || string(got) != "still-draining" {
			close(releaseS2Abort)
			t.Fatalf("DeleteSession(s1, true) wiped sessionDir during sibling s2.Abort(): got=%q err=%v", string(got), err)
		}

		close(releaseS2Abort)
		if err := <-s2Done; err != nil {
			t.Fatalf("DeleteSession s2: %v", err)
		}
		// Now that BOTH siblings finished Abort, sessionDir MUST be cleanly removed!
		if _, err := os.Stat(dir); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected sessionDir removed after last sibling DeleteSession, err=%v", err)
		}
	})

	// Subtest 2: DeleteSession(cleanup=true) preserves sessionDir while a CreateSession is
	// in-flight (inFlightDirs > 0) with zero sessions remaining in m.sessions!
	t.Run("DeleteSessionPreservesDirWhileCreateInFlightWithEmptySessions", func(t *testing.T) {
		sleepBin := "/bin/sleep"
		if _, err := os.Stat(sleepBin); err != nil {
			t.Skip("requires /bin/sleep")
		}
		mgr, sessionsRoot, tunID := newWhiteboxFixture(t, sleepBin, []string{"60"})

		const thr = "thr_delete_vs_inflight_create"
		s1, err := mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID})
		if err != nil {
			t.Fatalf("CreateSession s1: %v", err)
		}
		dir := filepath.Join(sessionsRoot, thr)
		marker := filepath.Join(dir, "inflight.txt")
		if err := os.WriteFile(marker, []byte("keep-for-creator"), 0o600); err != nil {
			t.Fatalf("write marker: %v", err)
		}

		createPaused := make(chan struct{})
		releaseCreate := make(chan struct{})
		mgr.onAfterSessionDirCreate = func(_ string) {
			close(createPaused)
			<-releaseCreate
		}

		var s2 *Session
		var s2Err error
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			s2, s2Err = mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID})
		}()

		select {
		case <-createPaused:
		case <-time.After(2 * time.Second):
			close(releaseCreate)
			t.Fatal("timed out waiting for s2 CreateSession to enter inFlightDirs")
		}

		// Delete the only registered session s1 -> m.sessions becomes empty, ONLY inFlightDirs guards dir!
		if err := mgr.DeleteSession(s1.ID(), true); err != nil {
			close(releaseCreate)
			t.Fatalf("DeleteSession s1: %v", err)
		}
		if got, err := os.ReadFile(marker); err != nil || string(got) != "keep-for-creator" {
			close(releaseCreate)
			t.Fatalf("DeleteSession removed sessionDir while CreateSession was in-flight: got=%q err=%v", string(got), err)
		}

		close(releaseCreate)
		wg.Wait()
		if s2Err != nil || s2 == nil {
			t.Fatalf("expected s2 CreateSession to succeed: s2=%v err=%v", s2, s2Err)
		}
		if err := mgr.DeleteSession(s2.ID(), true); err != nil {
			t.Fatalf("DeleteSession s2: %v", err)
		}
	})

	// Subtest 3: Non-recursive os.Remove on spawn failure preserves an unexpected file inside a
	// newly created sessionDir (discriminates os.Remove from os.RemoveAll)!
	t.Run("NonRecursiveRemovePreservesUnexpectedFileOnSpawnFailure", func(t *testing.T) {
		badExec := filepath.Join(t.TempDir(), "bad-exec-wb")
		if err := os.WriteFile(badExec, []byte("not-an-exec"), 0o755); err != nil {
			t.Fatalf("write badExec: %v", err)
		}
		mgr, sessionsRoot, tunID := newWhiteboxFixture(t, badExec, nil)

		const thr = "thr_nonrecursive_remove"
		unexpectedPath := filepath.Join(sessionsRoot, thr, "unexpected.txt")
		mgr.onAfterSessionDirCreate = func(sessionDir string) {
			_ = os.WriteFile(filepath.Join(sessionDir, "unexpected.txt"), []byte("keep-file"), 0o600)
		}

		if _, err := mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID}); err == nil {
			t.Fatal("expected spawn failure for badExec")
		}
		if got, err := os.ReadFile(unexpectedPath); err != nil || string(got) != "keep-file" {
			t.Fatalf("non-recursive os.Remove must preserve unexpected file inside new sessionDir: got=%q err=%v", string(got), err)
		}
	})

	// Subtest 4: Dual concurrent failing CreateSession calls on a brand-new thread_id MUST NOT
	// leave an orphan empty 0700 directory regardless of which goroutine exits first!
	t.Run("DualConcurrentFailingCreateLeavesZeroOrphanDirs", func(t *testing.T) {
		badExec := filepath.Join(t.TempDir(), "bad-exec-dual")
		if err := os.WriteFile(badExec, []byte("not-an-exec"), 0o755); err != nil {
			t.Fatalf("write badExec: %v", err)
		}
		mgr, sessionsRoot, tunID := newWhiteboxFixture(t, badExec, nil)

		const thr = "thr_dual_fail_orphan"
		// Synchronize BOTH goroutines at onAfterSessionDirCreate so both hold inFlightDirs
		// simultaneously (one created the dir, one observed ErrExist), then release the creator
		// first so the non-creator MUST be the last one out and remove the empty dir!
		var mu sync.Mutex
		arrived := 0
		bothArrived := make(chan struct{})
		releaseSecond := make(chan struct{})
		mgr.onAfterSessionDirCreate = func(_ string) {
			mu.Lock()
			arrived++
			idx := arrived
			if arrived == 2 {
				close(bothArrived)
			}
			mu.Unlock()
			<-bothArrived
			if idx == 2 {
				<-releaseSecond
			}
		}

		var wg sync.WaitGroup
		firstDone := make(chan struct{})
		wg.Add(2)
		for i := range 2 {
			go func(worker int) {
				defer wg.Done()
				_, err := mgr.CreateSession(CreateSessionRequest{ThreadID: thr, TunnelID: tunID})
				if err == nil {
					t.Errorf("worker %d: expected spawn failure", worker)
				}
				select {
				case firstDone <- struct{}{}:
				default:
				}
			}(i)
		}
		// Wait for the first goroutine to finish cleanupCreatedDir while the second still holds inFlightDirs,
		// then release the second goroutine so the last-out cleanup removes the empty dir!
		select {
		case <-firstDone:
		case <-time.After(2 * time.Second):
			close(releaseSecond)
			t.Fatal("timed out waiting for first failing CreateSession")
		}
		close(releaseSecond)
		wg.Wait()

		entries, err := os.ReadDir(sessionsRoot)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("ReadDir sessionsRoot: %v", err)
		}
		if len(entries) != 0 {
			t.Fatalf("dual failing CreateSession leaked %d orphan dirs in sessionsRoot", len(entries))
		}
	})
}
