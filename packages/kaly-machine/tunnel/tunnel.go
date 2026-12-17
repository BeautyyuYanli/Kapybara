package tunnel

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
)

// Tunnel represents a single allocated Reverse-H2-over-WS TransportTunnel.
//
// Connection state is guarded by mu. A Tunnel begins in waiting state
// (cc == nil, readyCh open), transitions to connected when a Worker dials
// GET /v1/tunnels/{tunnel_id}/stream (gen++, readyCh closed), returns to
// waiting with an armed graceTimer on unexpected WS disconnect, and ends in
// closed state upon DELETE, grace expiry, or Manager.Close.
type Tunnel struct {
	id        string
	tokenHash [32]byte
	tokenFile string
	tunnelDir string
	createdAt time.Time
	mgr       *Manager

	mu          sync.Mutex
	gen         uint64
	cc          *http2.ClientConn
	connCancel  context.CancelFunc
	readyCh     chan struct{}
	readyClosed bool
	graceTimer  *time.Timer
	closed      bool
}

// ID returns the 32-char lowercase hex tunnel identifier.
func (t *Tunnel) ID() string { return t.id }

// TokenFilePath returns the absolute path of the 0600 tunnel token file on disk.
func (t *Tunnel) TokenFilePath() string { return t.tokenFile }

// Generation returns the monotonic stream connection generation counter.
func (t *Tunnel) Generation() uint64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.gen
}

// IsConnected reports whether an active Reverse-H2 ClientConn is attached.
func (t *Tunnel) IsConnected() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return !t.closed && t.cc != nil
}

// IsClosed reports whether the tunnel has been permanently closed.
func (t *Tunnel) IsClosed() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.closed
}

// RoundTrip dispatches req over the tunnel's active Reverse-H2 ClientConn.
//
// If no stream is currently attached (initial connect pending or inside the
// reconnect grace window), RoundTrip blocks up to PendingWaitTimeout awaiting a
// stream attachment, returning ErrTunnelUnavailable (HTTP 503) on timeout,
// ErrTunnelClosed (HTTP 401) if the tunnel closes while waiting, or the raw
// unwrapped req.Context().Err() if the caller cancels req.
//
// Once a ClientConn is acquired, cc.RoundTrip(req) is executed exactly once
// with zero automatic retries. When req.Context().Err() != nil, that raw
// context error is returned unwrapped; otherwise any transport failure is
// wrapped with ErrTunnelDisconnected (HTTP 502).
func (t *Tunnel) RoundTrip(req *http.Request) (*http.Response, error) {
	cc, err := t.acquireClientConn(req.Context())
	if err != nil {
		return nil, err
	}

	resp, err := cc.RoundTrip(req)
	if err != nil {
		if ctxErr := req.Context().Err(); ctxErr != nil {
			return nil, ctxErr
		}
		return nil, fmt.Errorf("%w: %v", ErrTunnelDisconnected, err)
	}
	return resp, nil
}

func (t *Tunnel) acquireClientConn(ctx context.Context) (*http2.ClientConn, error) {
	var timer *time.Timer
	defer func() {
		if timer != nil {
			timer.Stop()
		}
	}()

	for {
		t.mu.Lock()
		if t.closed {
			t.mu.Unlock()
			return nil, ErrTunnelClosed
		}
		if t.cc != nil {
			cc := t.cc
			t.mu.Unlock()
			return cc, nil
		}
		ready := t.readyCh
		t.mu.Unlock()

		if timer == nil {
			timer = time.NewTimer(t.mgr.cfg.PendingWaitTimeout)
		}

		select {
		case <-ready:
			// State changed (stream attached or tunnel closed); loop to re-check.
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-timer.C:
			return nil, ErrTunnelUnavailable
		}
	}
}

// serveStream upgrades an inbound Worker control-plane HTTP request to a binary
// WebSocket, mounts a dedicated h2c http2.ClientConn on top of websocket.NetConn,
// runs WebSocket keepalive pings, and manages reconnect grace on unexpected drop.
func (t *Tunnel) serveStream(w http.ResponseWriter, r *http.Request) {
	if t.IsClosed() {
		httpx.WriteError(w, http.StatusNotFound, "tunnel_not_found", fmt.Sprintf("tunnel %q not found", t.id))
		return
	}

	// Control-plane Bearer auth has already validated this caller; disable browser
	// Origin rejection for non-browser Worker dialers and disable permessage-deflate
	// to avoid BREACH/CRIME side channels and frame buffering on SSE streams.
	wsConn, err := websocket.Accept(w, r, &websocket.AcceptOptions{
		CompressionMode:    websocket.CompressionDisabled,
		InsecureSkipVerify: true,
	})
	if err != nil {
		return
	}

	// Register with Manager.wg while holding Manager.mu.RLock() so wg.Add(1)
	// cannot race with Manager.Close's wg.Wait() (which runs after setting
	// m.closed = true under Manager.mu.Lock()).
	t.mgr.mu.RLock()
	if t.mgr.closed {
		t.mgr.mu.RUnlock()
		_ = wsConn.CloseNow()
		return
	}
	t.mgr.wg.Add(1)
	t.mgr.mu.RUnlock()
	defer func() {
		if hook := t.mgr.onBeforeStreamDone; hook != nil {
			hook()
		}
		t.mgr.wg.Done()
	}()

	// Derive connCtx from Manager.baseCtx (not r.Context(), which is invalidated
	// once websocket.Accept hijacks the underlying HTTP connection).
	connCtx, connCancel := context.WithCancel(t.mgr.baseCtx)
	defer connCancel()

	rawNetConn := websocket.NetConn(connCtx, wsConn, websocket.MessageBinary)
	watchedConn := newWatchedNetConn(rawNetConn)

	// Dedicated h2c transport bound 1:1 to this WS connection: DisableCompression
	// preserves unbuffered streaming, and StrictMaxConcurrentStreams honors the
	// peer Worker H2 server's SETTINGS_MAX_CONCURRENT_STREAMS.
	h2Transport := &http2.Transport{
		AllowHTTP:                  true,
		DisableCompression:         true,
		StrictMaxConcurrentStreams: true,
	}
	cc, err := h2Transport.NewClientConn(watchedConn)
	if err != nil {
		_ = wsConn.CloseNow()
		return
	}

	t.mu.Lock()
	if t.closed {
		t.mu.Unlock()
		connCancel()
		_ = cc.Close()
		_ = wsConn.CloseNow()
		return
	}
	if t.graceTimer != nil {
		t.graceTimer.Stop()
		t.graceTimer = nil
	}
	prevCancel := t.connCancel
	prevCC := t.cc
	t.gen++
	myGen := t.gen
	t.cc = cc
	t.connCancel = connCancel
	t.closeReadyLocked()
	t.mu.Unlock()

	// Tear down any superseded connection outside the lock; its handler observes
	// t.gen != myGen and exits without arming a grace timer.
	teardownConn(prevCancel, prevCC)

	pingDone := make(chan struct{})
	go func() {
		defer close(pingDone)
		t.runPingLoop(connCtx, wsConn, connCancel)
	}()

	select {
	case <-connCtx.Done():
	case <-watchedConn.Done():
	}

	connCancel()
	_ = cc.Close()
	_ = wsConn.CloseNow()
	<-pingDone

	t.mu.Lock()
	if t.closed || t.gen != myGen {
		t.mu.Unlock()
		return
	}
	// Unexpected WS disconnect for the active generation: enter grace window and
	// reset readyCh so incoming local requests wait up to PendingWaitTimeout.
	t.cc = nil
	t.connCancel = nil
	t.readyCh = make(chan struct{})
	t.readyClosed = false
	t.graceTimer = time.AfterFunc(t.mgr.cfg.GraceWindow, func() {
		t.mgr.expireGrace(t, myGen)
	})
	t.mu.Unlock()
}

func (t *Tunnel) runPingLoop(ctx context.Context, wsConn *websocket.Conn, cancel context.CancelFunc) {
	ticker := time.NewTicker(t.mgr.cfg.PingInterval)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pingCtx, pingCancel := context.WithTimeout(ctx, t.mgr.cfg.PingTimeout)
			err := wsConn.Ping(pingCtx)
			pingCancel()
			if err != nil {
				cancel()
				_ = wsConn.CloseNow()
				return
			}
		}
	}
}

func (t *Tunnel) closeAndTeardown() {
	t.mu.Lock()
	if t.closed {
		t.mu.Unlock()
		return
	}
	cancel, cc := t.closeLocked()
	t.mu.Unlock()

	teardownConn(cancel, cc)
}

// closeLocked transitions t into the permanent closed state, stopping any armed
// grace timer, closing readyCh, and returning any active connection teardown
// handles for release outside t.mu.
func (t *Tunnel) closeLocked() (context.CancelFunc, *http2.ClientConn) {
	t.closed = true
	if t.graceTimer != nil {
		t.graceTimer.Stop()
		t.graceTimer = nil
	}
	cancel := t.connCancel
	t.connCancel = nil
	cc := t.cc
	t.cc = nil
	t.closeReadyLocked()
	return cancel, cc
}

func teardownConn(cancel context.CancelFunc, cc *http2.ClientConn) {
	if cancel != nil {
		cancel()
	}
	if cc != nil {
		_ = cc.Close()
	}
}

func (t *Tunnel) closeReadyLocked() {
	if !t.readyClosed {
		close(t.readyCh)
		t.readyClosed = true
	}
}

// watchedNetConn wraps a net.Conn and closes done on the first Read/Write error
// or Close call so serveStream immediately observes remote WebSocket teardown.
type watchedNetConn struct {
	net.Conn
	doneOnce sync.Once
	done     chan struct{}
}

func newWatchedNetConn(c net.Conn) *watchedNetConn {
	return &watchedNetConn{
		Conn: c,
		done: make(chan struct{}),
	}
}

func (w *watchedNetConn) markDone() {
	w.doneOnce.Do(func() {
		close(w.done)
	})
}

func (w *watchedNetConn) Done() <-chan struct{} {
	return w.done
}

func (w *watchedNetConn) Read(p []byte) (int, error) {
	n, err := w.Conn.Read(p)
	if err != nil {
		w.markDone()
	}
	return n, err
}

func (w *watchedNetConn) Write(p []byte) (int, error) {
	n, err := w.Conn.Write(p)
	if err != nil {
		w.markDone()
	}
	return n, err
}

func (w *watchedNetConn) Close() error {
	w.markDone()
	return w.Conn.Close()
}
