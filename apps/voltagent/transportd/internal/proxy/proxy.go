package proxy

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/httpx"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/tunnel"
)

const (
	upstreamAuthority = "voltagent-transport.internal"
	readHeaderTimeout = 10 * time.Second
)

type tunnelContextKey struct{}

// hopByHopHeaders lists non-prefix RFC 7230/9110 hop-by-hop headers stripped
// unconditionally before forwarding over Reverse-H2 (Proxy-* and X-Forwarded-*
// are stripped by prefix in sanitizeOutboundHeaders).
var hopByHopHeaders = []string{
	"Connection",
	"Upgrade",
	"Te",
	"Keep-Alive",
	"Transfer-Encoding",
}

// Config configures the dual local reverse proxy server.
type Config struct {
	// TCPAddr is the loopback TCP listen address (e.g. "127.0.0.1:8781" or
	// "127.0.0.1:0" for an ephemeral port). Required.
	TCPAddr string
	// UDSPath is an optional Unix domain socket path created with 0600 mode.
	// Existing stale sockets at UDSPath are unlinked before bind; non-socket
	// paths are rejected without modification.
	UDSPath string
	// Manager resolves SHA-256 tunnel tokens and executes Reverse-H2 RoundTrips.
	// Required (must be non-nil).
	Manager *tunnel.Manager
	// Logger receives diagnostic messages. Defaults to log.Default().
	Logger *log.Logger
}

// NewHandler constructs the fail-closed unbuffered reverse-proxy http.Handler
// shared by the Loopback TCP and Unix Domain Socket listeners.
//
// Precondition: mgr must be non-nil (panics if mgr == nil).
func NewHandler(mgr *tunnel.Manager, logger *log.Logger) http.Handler {
	if mgr == nil {
		panic("proxy: NewHandler requires a non-nil tunnel.Manager")
	}
	if logger == nil {
		logger = log.Default()
	}

	rp := &httputil.ReverseProxy{
		// Flush every write immediately so SSE and LLM token streams suffer zero buffering.
		FlushInterval: -1,
		Transport: roundTripperFunc(func(req *http.Request) (*http.Response, error) {
			tun, ok := req.Context().Value(tunnelContextKey{}).(*tunnel.Tunnel)
			if !ok || tun == nil {
				return nil, tunnel.ErrTunnelClosed
			}
			return tun.RoundTrip(req)
		}),
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.Out.URL.Scheme = "http"
			pr.Out.URL.Host = upstreamAuthority
			pr.Out.Host = upstreamAuthority
			sanitizeOutboundHeaders(pr.In.Header, pr.Out.Header)
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			// Client canceled/disconnected mid-stream: exit silently without bogus 502 log spam.
			if r.Context().Err() != nil && errors.Is(err, context.Canceled) {
				return
			}
			switch {
			case errors.Is(err, tunnel.ErrTunnelDisconnected):
				httpx.WriteError(w, http.StatusBadGateway, "tunnel_disconnected", "tunnel stream disconnected while request was in flight")
			case errors.Is(err, tunnel.ErrTunnelUnavailable):
				httpx.WriteError(w, http.StatusServiceUnavailable, "tunnel_unavailable", "tunnel stream unavailable")
			case errors.Is(err, tunnel.ErrTunnelClosed):
				httpx.WriteError(w, http.StatusUnauthorized, "tunnel_unauthorized", "tunnel is closed")
			default:
				logger.Printf("proxy: upstream error for %s %s: %v", r.Method, r.URL.Path, err)
				httpx.WriteError(w, http.StatusBadGateway, "tunnel_bad_gateway", "upstream reverse-h2 request failed")
			}
		},
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token, ok := extractTunnelToken(r)
		if !ok {
			httpx.WriteError(w, http.StatusUnauthorized, "tunnel_unauthorized", "missing or invalid tunnel token")
			return
		}
		hash := sha256.Sum256([]byte(token))
		tun, ok := mgr.LookupByTokenHash(hash)
		if !ok {
			httpx.WriteError(w, http.StatusUnauthorized, "tunnel_unauthorized", "unknown or revoked tunnel token")
			return
		}
		ctx := context.WithValue(r.Context(), tunnelContextKey{}, tun)
		rp.ServeHTTP(w, r.WithContext(ctx))
	})
}

// extractTunnelToken extracts a tunnel token from Authorization: Bearer <token>
// (case-insensitive Bearer scheme) or X-Tunnel-Token: <token>.
func extractTunnelToken(r *http.Request) (string, bool) {
	if auth := r.Header.Get("Authorization"); auth != "" {
		scheme, rest, found := strings.Cut(auth, " ")
		if found && strings.EqualFold(scheme, "Bearer") {
			if token := strings.TrimSpace(rest); token != "" {
				return token, true
			}
		}
	}
	if token := strings.TrimSpace(r.Header.Get("X-Tunnel-Token")); token != "" {
		return token, true
	}
	return "", false
}

// sanitizeOutboundHeaders removes local auth credentials, all X-Forwarded-*
// headers, RFC 7230/9110 hop-by-hop headers (including Connection-nominated
// headers and Te), and all Proxy-* headers before sending over H2.
func sanitizeOutboundHeaders(in, out http.Header) {
	// Read Connection-nominated headers from pr.In.Header because ReverseProxy
	// strips Connection from pr.Out.Header prior to invoking Rewrite.
	for _, connVal := range in.Values("Connection") {
		for _, part := range strings.Split(connVal, ",") {
			if name := strings.TrimSpace(part); name != "" {
				out.Del(name)
			}
		}
	}

	out.Del("Authorization")
	out.Del("X-Tunnel-Token")
	for _, h := range hopByHopHeaders {
		out.Del(h)
	}
	for k := range out {
		ck := http.CanonicalHeaderKey(k)
		if strings.HasPrefix(ck, "Proxy-") || strings.HasPrefix(ck, "X-Forwarded-") {
			out.Del(k)
		}
	}
}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (f roundTripperFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

// Server hosts the dual local reverse proxy on a Loopback TCP listener and an
// optional 0600 Unix Domain Socket listener.
type Server struct {
	tcpLn  *httpx.OnceCloseListener
	tcpSrv *http.Server

	udsPath string
	udsLn   *httpx.OnceCloseListener
	udsSrv  *http.Server

	startOnce    sync.Once
	errCh        chan error
	shutdownOnce sync.Once
	stopping     atomic.Bool
	wg           sync.WaitGroup
}

// NewServer validates cfg and synchronously binds the Loopback TCP listener and
// optional UDS listener (chmod 0600) so Addr() and ProxyURL() are immediately
// known before accepting traffic. Call Shutdown to release bound listeners even
// if Start was never invoked.
func NewServer(cfg Config) (*Server, error) {
	if cfg.Manager == nil {
		return nil, errors.New("proxy: Manager is required")
	}
	if cfg.TCPAddr == "" {
		return nil, errors.New("proxy: TCPAddr is required")
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}

	handler := NewHandler(cfg.Manager, logger)

	rawTCPLn, err := net.Listen("tcp", cfg.TCPAddr)
	if err != nil {
		return nil, fmt.Errorf("proxy: listen tcp %q: %w", cfg.TCPAddr, err)
	}
	tcpLn := httpx.NewOnceCloseListener(rawTCPLn)

	s := &Server{
		tcpLn: tcpLn,
		tcpSrv: &http.Server{
			Handler:           handler,
			ReadHeaderTimeout: readHeaderTimeout,
			// Zero WriteTimeout and IdleTimeout so long-lived SSE / Streamable
			// HTTP MCP streams are never terminated by idle server timeouts.
			WriteTimeout: 0,
			IdleTimeout:  0,
		},
		udsPath: cfg.UDSPath,
	}

	if cfg.UDSPath != "" {
		rawUDSLn, err := listenUDS(cfg.UDSPath)
		if err != nil {
			_ = tcpLn.Close()
			return nil, err
		}
		s.udsLn = httpx.NewOnceCloseListener(rawUDSLn)
		s.udsSrv = &http.Server{
			Handler:           handler,
			ReadHeaderTimeout: readHeaderTimeout,
			WriteTimeout:      0,
			IdleTimeout:       0,
		}
	}

	return s, nil
}

func listenUDS(udsPath string) (net.Listener, error) {
	dir := filepath.Dir(udsPath)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("proxy: create uds parent dir %q: %w", dir, err)
	}
	if fi, err := os.Lstat(udsPath); err == nil {
		if fi.Mode()&os.ModeSocket == 0 {
			return nil, fmt.Errorf("proxy: refuse to overwrite non-socket path %q", udsPath)
		}
		if err := os.Remove(udsPath); err != nil {
			return nil, fmt.Errorf("proxy: remove stale uds socket %q: %w", udsPath, err)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("proxy: stat uds path %q: %w", udsPath, err)
	}

	ln, err := net.Listen("unix", udsPath)
	if err != nil {
		return nil, fmt.Errorf("proxy: listen unix %q: %w", udsPath, err)
	}
	if err := os.Chmod(udsPath, 0o600); err != nil {
		_ = ln.Close()
		_ = os.Remove(udsPath)
		return nil, fmt.Errorf("proxy: chmod 0600 uds %q: %w", udsPath, err)
	}
	return ln, nil
}

// Addr returns the bound TCP address (host:port), resolving :0 ephemeral binds.
func (s *Server) Addr() string {
	return s.tcpLn.Addr().String()
}

// ProxyURL returns the loopback HTTP base URL (e.g. "http://127.0.0.1:8781").
func (s *Server) ProxyURL() string {
	return "http://" + s.Addr()
}

// UDSPath returns the configured Unix domain socket path, or "" if disabled.
func (s *Server) UDSPath() string {
	return s.udsPath
}

// Start begins serving HTTP on the TCP listener and optional UDS listener in
// background goroutines. Repeated calls return the same error channel, which
// closes once all serve goroutines exit.
func (s *Server) Start() <-chan error {
	s.startOnce.Do(func() {
		s.errCh = make(chan error, 2)
		serve := func(name string, srv *http.Server, ln net.Listener) {
			s.wg.Add(1)
			go func() {
				defer s.wg.Done()
				if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
					if !s.stopping.Load() || !errors.Is(err, net.ErrClosed) {
						s.errCh <- fmt.Errorf("proxy %s server: %w", name, err)
					}
				}
			}()
		}

		serve("tcp", s.tcpSrv, s.tcpLn)
		if s.udsLn != nil {
			serve("uds", s.udsSrv, s.udsLn)
		}

		go func() {
			s.wg.Wait()
			close(s.errCh)
		}()
	})
	return s.errCh
}

// StopAccepting idempotently closes the listening sockets immediately without
// closing already-established connections, allowing callers to tear down
// upstream tunnels before draining active handlers.
func (s *Server) StopAccepting() {
	s.stopping.Store(true)
	s.tcpSrv.SetKeepAlivesEnabled(false)
	_ = s.tcpLn.Close()
	if s.udsSrv != nil {
		s.udsSrv.SetKeepAlivesEnabled(false)
	}
	if s.udsLn != nil {
		_ = s.udsLn.Close()
	}
}

// Shutdown gracefully stops both HTTP servers, releases bound listeners even if
// Start was never called, waits for serving goroutines to exit, and unlinks the
// UDS socket file if created by this Server.
func (s *Server) Shutdown(ctx context.Context) error {
	var shutdownErr error
	s.shutdownOnce.Do(func() {
		s.stopping.Store(true)
		// Close wrapped listeners idempotently so startup rollbacks before Start()
		// never leak descriptors.
		_ = s.tcpLn.Close()
		if s.udsLn != nil {
			_ = s.udsLn.Close()
		}

		var wg sync.WaitGroup
		var mu sync.Mutex
		var errs []error
		recordErr := func(err error) {
			if err != nil {
				mu.Lock()
				errs = append(errs, err)
				mu.Unlock()
			}
		}

		wg.Add(1)
		go func() {
			defer wg.Done()
			recordErr(s.tcpSrv.Shutdown(ctx))
		}()

		if s.udsSrv != nil {
			wg.Add(1)
			go func() {
				defer wg.Done()
				recordErr(s.udsSrv.Shutdown(ctx))
			}()
		}
		wg.Wait()
		s.wg.Wait()

		if s.udsLn != nil && s.udsPath != "" {
			if err := os.Remove(s.udsPath); err != nil && !errors.Is(err, os.ErrNotExist) {
				recordErr(fmt.Errorf("proxy: remove uds %q: %w", s.udsPath, err))
			}
		}
		shutdownErr = errors.Join(errs...)
	})
	return shutdownErr
}
