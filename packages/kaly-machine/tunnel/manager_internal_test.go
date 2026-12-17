package tunnel

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"
)

// TestManager_DualCloseSynchronizesOnWgWait deterministically verifies P2-6:
// BOTH concurrent Manager.Close() callers (Caller 0 taking the primary close path
// and Caller 1 taking the already-closed early path) release m.fsMu immediately and
// synchronize exclusively on m.wg.Wait() until serveStream finishes and calls wg.Done().
func TestManager_DualCloseSynchronizesOnWgWait(t *testing.T) {
	mgr, err := NewManager(Config{
		RuntimeDir:  t.TempDir(),
		GraceWindow: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	beforeDoneHit := make(chan struct{})
	allowDone := make(chan struct{})
	var hitOnce sync.Once
	mgr.onBeforeStreamDone = func() {
		hitOnce.Do(func() { close(beforeDoneHit) })
		<-allowDone
	}

	mux := http.NewServeMux()
	mgr.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	tun, err := mgr.Create(CreateRequest{ThreadID: "thr_wg_wait_dual_close"})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	wsURL := "ws" + strings.TrimPrefix(srv.URL, "http") + "/v1/tunnels/" + tun.ID() + "/stream"
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	wsConn, _, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		CompressionMode: websocket.CompressionDisabled,
	})
	if err != nil {
		t.Fatalf("websocket.Dial: %v", err)
	}
	netConn := websocket.NetConn(ctx, wsConn, websocket.MessageBinary)
	workerDone := make(chan struct{})
	go func() {
		defer close(workerDone)
		h2Srv := &http2.Server{}
		h2Srv.ServeConn(netConn, &http2.ServeConnOpts{
			Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			}),
		})
	}()
	defer func() {
		cancel()
		_ = wsConn.CloseNow()
		_ = netConn.Close()
		<-workerDone
	}()

	deadline := time.Now().Add(2 * time.Second)
	for !tun.IsConnected() {
		if time.Now().After(deadline) {
			t.Fatal("timed out waiting for tunnel connection")
		}
		time.Sleep(10 * time.Millisecond)
	}

	// Disconnect client FIRST so serveStream exits its read loop, finishes wsConn.CloseNow(),
	// and blocks inside onBeforeStreamDone right before m.wg.Done() (holding zero locks).
	cancel()
	_ = wsConn.CloseNow()
	_ = netConn.Close()
	select {
	case <-beforeDoneHit:
	case <-time.After(2 * time.Second):
		close(allowDone)
		t.Fatal("timed out waiting for serveStream to reach before-wg.Done hook")
	}

	closeReturned := make(chan int, 2)
	var wg sync.WaitGroup
	wg.Add(2)
	for idx := range 2 {
		go func(i int) {
			defer wg.Done()
			if i == 1 {
				// Let Caller 0 acquire m.fsMu, set m.closed=true, release m.fsMu, and enter m.wg.Wait()
				// so Caller 1 deterministically enters the m.closed==true early m.wg.Wait() branch!
				time.Sleep(15 * time.Millisecond)
			}
			if cErr := mgr.Close(); cErr != nil {
				t.Errorf("Close(%d): %v", i, cErr)
			}
			closeReturned <- i
		}(idx)
	}

	// Wait until m.closed is set and BOTH Close() callers have released m.fsMu (proven by
	// acquiring m.fsMu.TryLock() cleanly after Caller 1 has started).
	time.Sleep(40 * time.Millisecond)
	if !mgr.fsMu.TryLock() {
		close(allowDone)
		t.Fatal("expected m.fsMu to be unlocked while both Close() callers wait on m.wg.Wait()")
	}
	isClosed := mgr.closed
	mgr.fsMu.Unlock()
	if !isClosed {
		close(allowDone)
		t.Fatal("expected mgr.closed == true before releasing m.wg.Done()")
	}

	// Neither Caller 0 (line 395) nor Caller 1 (line 372) may return before m.wg.Done()!
	select {
	case idx := <-closeReturned:
		close(allowDone)
		t.Fatalf("Close(%d) returned BEFORE m.wg.Done()", idx)
	case <-time.After(60 * time.Millisecond):
	}

	close(allowDone)
	wg.Wait()
}
