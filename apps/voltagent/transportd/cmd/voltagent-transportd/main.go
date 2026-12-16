// Command voltagent-transportd runs inside a VoltAgent Machine as a static
// CGO_ENABLED=0 daemon providing:
//   - Forward Control Plane (Bearer-authenticated /v1/* + unauthenticated GET /healthz)
//   - Reverse-H2-over-WS TransportTunnel lifecycle (/v1/tunnels/*)
//   - Dual local Loopback TCP + optional 0600 UDS unbuffered reverse proxy
//   - Streaming Direct Machine /v1/files/* bounded via os.Root (rw | ro)
//   - Machine-local OAR runner lifecycle (/v1/oar/sessions/*) with process-group
//     isolation and Linux Landlock scoping
//
// Explicitly excluded: /v1/jobs/*, tmux, SQLite job ledgers, vendor-specific
// business routes, and unauthenticated fallback routes on either listener.
package main

import (
	"context"
	"crypto/subtle"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/files"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/httpx"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/oar"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/proxy"
	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/tunnel"
)

const (
	defaultControlListen   = "127.0.0.1:8780"
	defaultProxyListen     = "127.0.0.1:8781"
	defaultRuntimeDir      = "/run/voltagent-transportd"
	defaultFilesRoot       = "/workspace"
	defaultFilesMode       = files.ModeReadWrite
	defaultOARSessionsRoot = "/var/lib/voltagent/harness-sessions"
	defaultOARRunnerCmd    = "voltagent-oar-runner"
	defaultOARLandlock     = true

	defaultShutdownTimeout = 10 * time.Second
)

// Config holds the parsed CLI/environment configuration for voltagent-transportd.
type Config struct {
	// ControlListen is the Forward Control Plane HTTP listen address (default 127.0.0.1:8780).
	ControlListen string
	// ControlToken is the required shared Bearer token protecting all control endpoints except GET /healthz.
	ControlToken string
	// ProxyListen is the local Loopback TCP reverse-proxy listen address (default 127.0.0.1:8781).
	ProxyListen string
	// ProxyUDS is the optional Unix domain socket path for the local reverse proxy (0600).
	ProxyUDS string
	// RuntimeDir stores per-tunnel 0600 token files at <RuntimeDir>/tunnels/<tunnel_id>/token.
	// Should reside outside /tmp (e.g. /run/voltagent-transportd) when Landlock is enabled.
	RuntimeDir string
	// FilesRoot is the root directory opened via os.OpenRoot bounding /v1/files/*.
	FilesRoot string
	// FilesMode controls /v1/files/* write access ("rw" or "ro").
	FilesMode string
	// OARSessionsRoot holds per-thread OAR state directories and must resolve strictly outside $HOME
	// (and outside /tmp in production when Landlock is enabled).
	OARSessionsRoot string
	// OARRunnerCmd is the fixed runner executable invoked for POST /v1/oar/sessions.
	OARRunnerCmd string
	// OARRunnerArgs are optional static arguments passed to OARRunnerCmd.
	// Programmatic-only (used by Go integration wiring/tests; not exposed as a CLI flag).
	OARRunnerArgs []string
	// OARLandlock enables Linux Landlock scoping for OAR child processes when supported by the kernel.
	OARLandlock bool
	// Logger receives diagnostic logs (defaults to log.Default()). Programmatic-only.
	Logger *log.Logger
}

// ParseConfig parses CLI flags with environment variable fallbacks (CLI flags
// take precedence over environment variables) and validates startup invariants,
// suppressing flag usage output for clean test/programmatic invocation.
func ParseConfig(args []string, lookupEnv func(string) (string, bool)) (Config, error) {
	return parseConfigWithOutput(args, lookupEnv, io.Discard)
}

func parseConfigWithOutput(args []string, lookupEnv func(string) (string, bool), usageOut io.Writer) (Config, error) {
	envOrDefault := func(envKey, fallback string) string {
		if v, ok := lookupEnv(envKey); ok {
			return v
		}
		return fallback
	}

	landlockDefault := defaultOARLandlock
	if raw, ok := lookupEnv("VOLTAGENT_TRANSPORTD_OAR_LANDLOCK"); ok && strings.TrimSpace(raw) != "" {
		parsed, err := strconv.ParseBool(strings.TrimSpace(raw))
		if err != nil {
			return Config{}, fmt.Errorf("invalid VOLTAGENT_TRANSPORTD_OAR_LANDLOCK %q: %w", raw, err)
		}
		landlockDefault = parsed
	}

	fs := flag.NewFlagSet("voltagent-transportd", flag.ContinueOnError)
	fs.SetOutput(usageOut)

	cfg := Config{}
	fs.StringVar(&cfg.ControlListen, "control-listen", envOrDefault("VOLTAGENT_TRANSPORTD_CONTROL_LISTEN", defaultControlListen), "Forward control & data-plane HTTP listen address")
	fs.StringVar(&cfg.ControlToken, "control-token", envOrDefault("VOLTAGENT_TRANSPORTD_CONTROL_TOKEN", ""), "Shared Bearer token protecting all control-plane endpoints except GET /healthz")
	fs.StringVar(&cfg.ProxyListen, "proxy-listen", envOrDefault("VOLTAGENT_TRANSPORTD_PROXY_LISTEN", defaultProxyListen), "Local loopback TCP reverse-proxy listen address")
	fs.StringVar(&cfg.ProxyUDS, "proxy-uds", envOrDefault("VOLTAGENT_TRANSPORTD_PROXY_UDS", ""), "Optional Unix domain socket path for local reverse proxy")
	fs.StringVar(&cfg.RuntimeDir, "runtime-dir", envOrDefault("VOLTAGENT_TRANSPORTD_RUNTIME_DIR", defaultRuntimeDir), "Runtime directory for 0600 tunnel token files")
	fs.StringVar(&cfg.FilesRoot, "files-root", envOrDefault("VOLTAGENT_TRANSPORTD_FILES_ROOT", defaultFilesRoot), "Root directory bounding /v1/files/*")
	fs.StringVar(&cfg.FilesMode, "files-mode", envOrDefault("VOLTAGENT_TRANSPORTD_FILES_MODE", defaultFilesMode), "File access mode (rw or ro)")
	fs.StringVar(&cfg.OARSessionsRoot, "oar-sessions-root", envOrDefault("VOLTAGENT_TRANSPORTD_OAR_SESSIONS_ROOT", defaultOARSessionsRoot), "Per-thread OAR state root (must reside strictly outside $HOME)")
	fs.StringVar(&cfg.OARRunnerCmd, "oar-runner-cmd", envOrDefault("VOLTAGENT_TRANSPORTD_OAR_RUNNER_CMD", defaultOARRunnerCmd), "Default OAR runner executable")
	fs.BoolVar(&cfg.OARLandlock, "oar-landlock", landlockDefault, "Enable Linux Landlock scoping for OAR child processes when kernel supports it")

	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if err := cfg.Validate(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// Validate enforces fail-fast startup constraints.
func (c Config) Validate() error {
	if strings.TrimSpace(c.ControlToken) == "" {
		return errors.New("--control-token (or VOLTAGENT_TRANSPORTD_CONTROL_TOKEN) is required")
	}
	if c.FilesMode != files.ModeReadWrite && c.FilesMode != files.ModeReadOnly {
		return fmt.Errorf("--files-mode must be %q or %q, got %q", files.ModeReadWrite, files.ModeReadOnly, c.FilesMode)
	}
	if _, err := oar.ValidateSessionsRoot(c.OARSessionsRoot); err != nil {
		return err
	}
	if strings.TrimSpace(c.ControlListen) == "" {
		return errors.New("--control-listen is required")
	}
	if strings.TrimSpace(c.ProxyListen) == "" {
		return errors.New("--proxy-listen is required")
	}
	if strings.TrimSpace(c.RuntimeDir) == "" {
		return errors.New("--runtime-dir is required")
	}
	if strings.TrimSpace(c.FilesRoot) == "" {
		return errors.New("--files-root is required")
	}
	return nil
}

// Daemon wires the control-plane HTTP server, dual local reverse proxy,
// tunnel manager, files handler, and OAR manager with ordered graceful shutdown.
type Daemon struct {
	tunnelMgr    *tunnel.Manager
	proxySrv     *proxy.Server
	filesHandler *files.Handler
	oarMgr       *oar.Manager

	ctrlLn  *httpx.OnceCloseListener
	ctrlSrv *http.Server

	startOnce    sync.Once
	errCh        chan error
	shutdownOnce sync.Once
	stopping     atomic.Bool
	wg           sync.WaitGroup
}

// NewDaemon validates cfg, opens all required directories and listeners, and
// wires the complete transportd runtime without yet serving connections.
func NewDaemon(cfg Config) (*Daemon, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}

	filesHandler, err := files.NewHandler(files.Config{
		RootDir: cfg.FilesRoot,
		Mode:    cfg.FilesMode,
	})
	if err != nil {
		return nil, err
	}

	var proxySrv *proxy.Server
	proxyURLFunc := func() string {
		if proxySrv == nil {
			return ""
		}
		return proxySrv.ProxyURL()
	}

	tunnelMgr, err := tunnel.NewManager(tunnel.Config{
		RuntimeDir: cfg.RuntimeDir,
		ProxyURL:   proxyURLFunc,
		ProxyUDS:   cfg.ProxyUDS,
		Logger:     logger,
	})
	if err != nil {
		_ = filesHandler.Close()
		return nil, err
	}

	proxySrv, err = proxy.NewServer(proxy.Config{
		TCPAddr: cfg.ProxyListen,
		UDSPath: cfg.ProxyUDS,
		Manager: tunnelMgr,
		Logger:  logger,
	})
	if err != nil {
		_ = tunnelMgr.Close()
		_ = filesHandler.Close()
		return nil, err
	}

	oarMgr, err := oar.NewManager(oar.Config{
		SessionsRoot:   cfg.OARSessionsRoot,
		RunnerCmd:      cfg.OARRunnerCmd,
		RunnerArgs:     cfg.OARRunnerArgs,
		DefaultCwd:     cfg.FilesRoot,
		ProxyURL:       proxyURLFunc,
		TunnelManager:  tunnelMgr,
		EnableLandlock: cfg.OARLandlock,
		Logger:         logger,
	})
	if err != nil {
		_ = proxySrv.Shutdown(context.Background())
		_ = tunnelMgr.Close()
		_ = filesHandler.Close()
		return nil, err
	}

	rawCtrlLn, err := net.Listen("tcp", cfg.ControlListen)
	if err != nil {
		_ = oarMgr.Close()
		_ = proxySrv.Shutdown(context.Background())
		_ = tunnelMgr.Close()
		_ = filesHandler.Close()
		return nil, fmt.Errorf("control listen %q: %w", cfg.ControlListen, err)
	}
	ctrlLn := httpx.NewOnceCloseListener(rawCtrlLn)

	ctrlHandler := buildControlHandler(cfg.ControlToken, tunnelMgr, filesHandler, oarMgr)
	ctrlSrv := &http.Server{
		Handler:           ctrlHandler,
		ReadHeaderTimeout: 10 * time.Second,
		// Zero WriteTimeout / IdleTimeout so WebSocket upgrades, OAR SSE
		// streams, and large file transfers are never cut off by write timers.
		WriteTimeout: 0,
		IdleTimeout:  0,
	}

	return &Daemon{
		tunnelMgr:    tunnelMgr,
		proxySrv:     proxySrv,
		filesHandler: filesHandler,
		oarMgr:       oarMgr,
		ctrlLn:       ctrlLn,
		ctrlSrv:      ctrlSrv,
	}, nil
}

// ControlAddr returns the bound control-plane host:port address.
func (d *Daemon) ControlAddr() string { return d.ctrlLn.Addr().String() }

// ControlURL returns the bound control-plane HTTP base URL.
func (d *Daemon) ControlURL() string { return "http://" + d.ControlAddr() }

// ProxyAddr returns the bound local loopback TCP proxy host:port address.
func (d *Daemon) ProxyAddr() string { return d.proxySrv.Addr() }

// ProxyURL returns the bound local loopback TCP proxy HTTP base URL.
func (d *Daemon) ProxyURL() string { return d.proxySrv.ProxyURL() }

// ProxyUDS returns the configured UDS proxy path, or "" if disabled.
func (d *Daemon) ProxyUDS() string { return d.proxySrv.UDSPath() }

// Start begins serving both the control plane and the dual local proxy in
// background goroutines. Repeated calls return the same error channel, which
// closes once all serve goroutines exit.
func (d *Daemon) Start() <-chan error {
	d.startOnce.Do(func() {
		d.errCh = make(chan error, 3)
		proxyErrCh := d.proxySrv.Start()

		d.wg.Add(1)
		go func() {
			defer d.wg.Done()
			if err := d.ctrlSrv.Serve(d.ctrlLn); err != nil && !errors.Is(err, http.ErrServerClosed) {
				if !d.stopping.Load() || !errors.Is(err, net.ErrClosed) {
					d.errCh <- fmt.Errorf("control server: %w", err)
				}
			}
		}()

		d.wg.Add(1)
		go func() {
			defer d.wg.Done()
			for err := range proxyErrCh {
				if err != nil {
					d.errCh <- err
				}
			}
		}()

		go func() {
			d.wg.Wait()
			close(d.errCh)
		}()
	})
	return d.errCh
}

// Shutdown executes the ordered graceful shutdown lifecycle:
//  1. Stop accepting new connections on control HTTP, loopback TCP proxy, and UDS proxy.
//  2. Terminate all active OAR runner process groups (SIGTERM -> SIGKILL) and close SSE streams.
//  3. Close all active tunnels (canceling WS/H2 connections, removing 0600 token files, invalidating byTokenHash).
//  4. Finish draining HTTP servers, remove UDS socket file, and close os.Root.
func (d *Daemon) Shutdown(ctx context.Context) error {
	var shutdownErr error
	d.shutdownOnce.Do(func() {
		d.stopping.Store(true)

		// Step 1: Stop accepting new connections on all listeners immediately.
		d.ctrlSrv.SetKeepAlivesEnabled(false)
		_ = d.ctrlLn.Close()
		d.proxySrv.StopAccepting()

		// Step 2: Terminate all active OAR process groups and unblock SSE streams.
		errOAR := d.oarMgr.Close()

		// Step 3: Close all active Reverse-H2 tunnels and remove 0600 token files.
		errTunnel := d.tunnelMgr.Close()

		// Step 4: Drain control and proxy HTTP servers concurrently (matching
		// proxy.Server's concurrent TCP+UDS drain so StateNew connection grace
		// windows never stack serially), remove UDS socket file, and close os.Root.
		var errCtrl, errProxy error
		var drainWG sync.WaitGroup
		drainWG.Add(2)
		go func() {
			defer drainWG.Done()
			errCtrl = d.ctrlSrv.Shutdown(ctx)
		}()
		go func() {
			defer drainWG.Done()
			errProxy = d.proxySrv.Shutdown(ctx)
		}()
		drainWG.Wait()
		d.wg.Wait()
		errFiles := d.filesHandler.Close()

		shutdownErr = errors.Join(errOAR, errTunnel, errCtrl, errProxy, errFiles)
	})
	return shutdownErr
}

func buildControlHandler(
	controlToken string,
	tunnelMgr *tunnel.Manager,
	filesHandler *files.Handler,
	oarMgr *oar.Manager,
) http.Handler {
	v1Mux := http.NewServeMux()
	tunnelMgr.RegisterRoutes(v1Mux)
	filesHandler.RegisterRoutes(v1Mux)
	oarMgr.RegisterRoutes(v1Mux)

	authProtected := requireControlBearerAuth(controlToken, v1Mux)

	rootMux := http.NewServeMux()
	rootMux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}` + "\n"))
	})
	// Route every other method and path (including non-GET /healthz and all /v1/*)
	// through constant-time Bearer authentication so zero unauthenticated fallback
	// paths exist on the control listener.
	rootMux.Handle("/", authProtected)
	return rootMux
}

func requireControlBearerAuth(expectedToken string, next http.Handler) http.Handler {
	expectedBytes := []byte(expectedToken)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		scheme, presented, ok := strings.Cut(auth, " ")
		if !ok || !strings.EqualFold(scheme, "Bearer") {
			httpx.WriteError(w, http.StatusUnauthorized, "unauthorized", "missing or invalid bearer token")
			return
		}
		if subtle.ConstantTimeCompare([]byte(presented), expectedBytes) != 1 {
			httpx.WriteError(w, http.StatusUnauthorized, "unauthorized", "missing or invalid bearer token")
			return
		}
		next.ServeHTTP(w, r)
	})
}

func main() {
	cfg, err := parseConfigWithOutput(os.Args[1:], os.LookupEnv, os.Stderr)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			os.Exit(0)
		}
		fmt.Fprintf(os.Stderr, "voltagent-transportd: %v\n", err)
		os.Exit(1)
	}

	d, err := NewDaemon(cfg)
	if err != nil {
		fmt.Fprintf(os.Stderr, "voltagent-transportd: startup failed: %v\n", err)
		os.Exit(1)
	}

	llProbe := oar.ProbeLandlock()
	log.Printf(
		"voltagent-transportd listening (control=%s proxy=%s uds=%q runtime_dir=%s files_root=%s files_mode=%s oar_sessions_root=%s landlock_enabled=%t landlock_supported=%t landlock_abi=%d)",
		d.ControlAddr(), d.ProxyAddr(), d.ProxyUDS(), cfg.RuntimeDir, cfg.FilesRoot, cfg.FilesMode,
		cfg.OARSessionsRoot, cfg.OARLandlock, llProbe.Supported, llProbe.ABIVersion,
	)

	errCh := d.Start()

	sigCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	exitCode := 0
	select {
	case <-sigCtx.Done():
		log.Printf("voltagent-transportd received shutdown signal")
	case serveErr, ok := <-errCh:
		if ok && serveErr != nil {
			log.Printf("voltagent-transportd fatal listener error: %v", serveErr)
			exitCode = 1
		}
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), defaultShutdownTimeout)
	defer cancel()
	if err := d.Shutdown(shutdownCtx); err != nil {
		log.Printf("voltagent-transportd shutdown error: %v", err)
		exitCode = 1
	}
	if exitCode != 0 {
		os.Exit(exitCode)
	}
}
