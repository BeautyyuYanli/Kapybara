// Package machine is the host-agnostic VoltAgent Machine-side Go library
// embedded into host-branded Machine executables (such as Kapy's `kapy` binary).
//
// It provides reusable, composable runtime components with zero forced binary name:
//   - Forward Control Plane (Bearer-authenticated /v1/* + unauthenticated GET /healthz)
//   - Reverse-H2-over-WS TransportTunnel lifecycle (/v1/tunnels/*) via subpackage `tunnel`
//   - Dual local Loopback TCP + optional 0600 UDS unbuffered reverse proxy via subpackage `proxy`
//   - Streaming Direct Machine /v1/files/* bounded via os.Root (rw | ro) via subpackage `files`
//   - Machine-local OAR runner lifecycle (/v1/oar/sessions/*) with process-group
//     isolation and Linux Landlock scoping via subpackage `oar`
//
// Explicitly excluded: /v1/jobs/*, tmux, SQLite job ledgers, vendor-specific
// business routes, and unauthenticated fallback routes on either listener.
package machine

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
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine/files"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine/httpx"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine/oar"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine/proxy"
	"github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine/tunnel"
)

const (
	// DefaultControlListen is the default Forward Control Plane HTTP bind address.
	DefaultControlListen = "127.0.0.1:8780"
	// DefaultProxyListen is the default local Loopback TCP reverse-proxy bind address.
	DefaultProxyListen = "127.0.0.1:8781"
	// DefaultRuntimeDir is the default runtime directory for 0600 tunnel token files.
	DefaultRuntimeDir = "/run/voltagent-machine"
	// DefaultFilesRoot is the default root directory bounding /v1/files/*.
	DefaultFilesRoot = "/workspace"
	// DefaultFilesMode is the default file access mode ("rw").
	DefaultFilesMode = files.ModeReadWrite
	// DefaultOARSessionsRoot is the default per-thread OAR state directory root.
	DefaultOARSessionsRoot = "/var/lib/voltagent/harness-sessions"
	// DefaultOARRunnerCmd is the default OAR runner executable.
	DefaultOARRunnerCmd = "voltagent-oar-runner"
	// DefaultOARLandlock enables Linux Landlock scoping by default when supported.
	DefaultOARLandlock = true
	// DefaultEnvPrefix is the default environment variable prefix used by ParseConfig.
	DefaultEnvPrefix = "VOLTAGENT_MACHINE"
	// DefaultShutdownTimeout bounds ordered graceful shutdown in Run.
	DefaultShutdownTimeout = 10 * time.Second
)

// ParseOptions customizes CLI flag names, defaults, and environment variable
// lookup prefixes when a host executable embeds packages/voltagent-machine.
type ParseOptions struct {
	// ProgramName is passed to flag.NewFlagSet for usage output (defaults to "voltagent-machine").
	ProgramName string
	// AppName identifies the daemon in startup/shutdown log messages (defaults to ProgramName).
	AppName string
	// EnvPrefixes lists environment variable prefixes checked in priority order
	// (e.g. []string{"KAPY_DAEMON", "VOLTAGENT_MACHINE"}). Defaults to []string{DefaultEnvPrefix}.
	EnvPrefixes []string
	// DefaultRuntimeDir overrides DefaultRuntimeDir when non-empty.
	DefaultRuntimeDir string
	// DefaultFilesRoot overrides DefaultFilesRoot when non-empty.
	DefaultFilesRoot string
	// DefaultOARSessionsRoot overrides DefaultOARSessionsRoot when non-empty.
	DefaultOARSessionsRoot string
	// DefaultOARRunnerCmd overrides DefaultOARRunnerCmd when non-empty.
	DefaultOARRunnerCmd string
	// UsageOutput receives flag usage output (defaults to io.Discard).
	UsageOutput io.Writer
}

// Config holds the runtime configuration for a Machine Daemon instance.
type Config struct {
	// AppName is used in structured startup/shutdown log lines (defaults to "voltagent-machine").
	AppName string
	// ControlListen is the Forward Control Plane HTTP listen address (default 127.0.0.1:8780).
	ControlListen string
	// ControlToken is the required shared Bearer token protecting all control endpoints except GET /healthz.
	ControlToken string
	// ProxyListen is the local Loopback TCP reverse-proxy listen address (default 127.0.0.1:8781).
	ProxyListen string
	// ProxyUDS is the optional Unix domain socket path for the local reverse proxy (0600).
	ProxyUDS string
	// RuntimeDir stores per-tunnel 0600 token files at <RuntimeDir>/tunnels/<tunnel_id>/token.
	// Should reside outside /tmp when Landlock is enabled.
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
	OARRunnerArgs []string
	// OARLandlock enables Linux Landlock scoping for OAR child processes when supported by the kernel.
	OARLandlock bool
	// ForbiddenOAREnvVars lists additional environment variable keys (beyond
	// VOLTAGENT_MACHINE_CONTROL_TOKEN) stripped and rejected from OAR child
	// environments (automatically populated with <PREFIX>_CONTROL_TOKEN by ParseConfig).
	ForbiddenOAREnvVars []string
	// ExtraControlRoutes optionally registers additional Bearer-authenticated
	// routes on the control-plane mux (host-specific Machine extensions).
	ExtraControlRoutes func(mux *http.ServeMux)
	// ShutdownTimeout overrides DefaultShutdownTimeout for Run when > 0.
	ShutdownTimeout time.Duration
	// Logger receives diagnostic logs (defaults to log.Default()).
	Logger *log.Logger
}

func (c Config) effectiveAppName() string {
	if trimmed := strings.TrimSpace(c.AppName); trimmed != "" {
		return trimmed
	}
	return "voltagent-machine"
}

// ParseConfig parses CLI flags with environment variable fallbacks (CLI flags
// take precedence over environment variables, and earlier EnvPrefixes take
// precedence over later ones) and validates startup invariants.
func ParseConfig(args []string, lookupEnv func(string) (string, bool), opts ...ParseOptions) (Config, error) {
	var opt ParseOptions
	if len(opts) > 0 {
		opt = opts[0]
	}

	programName := strings.TrimSpace(opt.ProgramName)
	if programName == "" {
		programName = "voltagent-machine"
	}
	appName := strings.TrimSpace(opt.AppName)
	if appName == "" {
		appName = programName
	}

	prefixes := make([]string, 0, len(opt.EnvPrefixes)+1)
	for _, p := range opt.EnvPrefixes {
		if trimmed := strings.TrimRight(strings.TrimSpace(p), "_"); trimmed != "" {
			prefixes = append(prefixes, trimmed)
		}
	}
	if len(prefixes) == 0 {
		prefixes = []string{DefaultEnvPrefix}
	}

	usageOut := opt.UsageOutput
	if usageOut == nil {
		usageOut = io.Discard
	}

	runtimeDirDefault := opt.DefaultRuntimeDir
	if runtimeDirDefault == "" {
		runtimeDirDefault = DefaultRuntimeDir
	}
	filesRootDefault := opt.DefaultFilesRoot
	if filesRootDefault == "" {
		filesRootDefault = DefaultFilesRoot
	}
	oarSessionsRootDefault := opt.DefaultOARSessionsRoot
	if oarSessionsRootDefault == "" {
		oarSessionsRootDefault = DefaultOARSessionsRoot
	}
	oarRunnerCmdDefault := opt.DefaultOARRunnerCmd
	if oarRunnerCmdDefault == "" {
		oarRunnerCmdDefault = DefaultOARRunnerCmd
	}

	lookupFirst := func(suffix string) (string, string, bool) {
		if lookupEnv == nil {
			return "", "", false
		}
		for _, prefix := range prefixes {
			key := prefix + "_" + suffix
			if v, ok := lookupEnv(key); ok {
				return key, v, true
			}
		}
		return "", "", false
	}

	envOrDefault := func(suffix, fallback string) string {
		if _, v, ok := lookupFirst(suffix); ok {
			return v
		}
		return fallback
	}

	landlockDefault := DefaultOARLandlock
	if key, raw, ok := lookupFirst("OAR_LANDLOCK"); ok && strings.TrimSpace(raw) != "" {
		parsed, err := strconv.ParseBool(strings.TrimSpace(raw))
		if err != nil {
			return Config{}, fmt.Errorf("invalid %s %q: %w", key, raw, err)
		}
		landlockDefault = parsed
	}

	fs := flag.NewFlagSet(programName, flag.ContinueOnError)
	fs.SetOutput(usageOut)

	forbiddenEnvVars := make([]string, 0, len(prefixes))
	for _, prefix := range prefixes {
		forbiddenEnvVars = append(forbiddenEnvVars, prefix+"_CONTROL_TOKEN")
	}

	cfg := Config{
		AppName:             appName,
		ForbiddenOAREnvVars: forbiddenEnvVars,
	}
	fs.StringVar(&cfg.ControlListen, "control-listen", envOrDefault("CONTROL_LISTEN", DefaultControlListen), "Forward control & data-plane HTTP listen address")
	fs.StringVar(&cfg.ControlToken, "control-token", envOrDefault("CONTROL_TOKEN", ""), "Shared Bearer token protecting all control-plane endpoints except GET /healthz")
	fs.StringVar(&cfg.ProxyListen, "proxy-listen", envOrDefault("PROXY_LISTEN", DefaultProxyListen), "Local loopback TCP reverse-proxy listen address")
	fs.StringVar(&cfg.ProxyUDS, "proxy-uds", envOrDefault("PROXY_UDS", ""), "Optional Unix domain socket path for local reverse proxy")
	fs.StringVar(&cfg.RuntimeDir, "runtime-dir", envOrDefault("RUNTIME_DIR", runtimeDirDefault), "Runtime directory for 0600 tunnel token files")
	fs.StringVar(&cfg.FilesRoot, "files-root", envOrDefault("FILES_ROOT", filesRootDefault), "Root directory bounding /v1/files/*")
	fs.StringVar(&cfg.FilesMode, "files-mode", envOrDefault("FILES_MODE", DefaultFilesMode), "File access mode (rw or ro)")
	fs.StringVar(&cfg.OARSessionsRoot, "oar-sessions-root", envOrDefault("OAR_SESSIONS_ROOT", oarSessionsRootDefault), "Per-thread OAR state root (must reside strictly outside $HOME)")
	fs.StringVar(&cfg.OARRunnerCmd, "oar-runner-cmd", envOrDefault("OAR_RUNNER_CMD", oarRunnerCmdDefault), "Default OAR runner executable")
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
		return errors.New("--control-token (or *_CONTROL_TOKEN env var) is required")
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
	cfg          Config
	logger       *log.Logger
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
// wires the complete Machine daemon runtime without yet serving connections.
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
		SessionsRoot:     cfg.OARSessionsRoot,
		RunnerCmd:        cfg.OARRunnerCmd,
		RunnerArgs:       cfg.OARRunnerArgs,
		DefaultCwd:       cfg.FilesRoot,
		ProxyURL:         proxyURLFunc,
		TunnelManager:    tunnelMgr,
		EnableLandlock:   cfg.OARLandlock,
		ForbiddenEnvVars: cfg.ForbiddenOAREnvVars,
		Logger:           logger,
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

	ctrlHandler := BuildControlHandler(cfg.ControlToken, tunnelMgr, filesHandler, oarMgr, cfg.ExtraControlRoutes)
	ctrlSrv := &http.Server{
		Handler:           ctrlHandler,
		ReadHeaderTimeout: 10 * time.Second,
		// Zero WriteTimeout / IdleTimeout so WebSocket upgrades, OAR SSE
		// streams, and large file transfers are never cut off by write timers.
		WriteTimeout: 0,
		IdleTimeout:  0,
	}

	return &Daemon{
		cfg:          cfg,
		logger:       logger,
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

// Run constructs, starts, and serves a Daemon until ctx is cancelled or a fatal
// listener error occurs, then performs ordered graceful shutdown.
func Run(ctx context.Context, cfg Config) error {
	d, err := NewDaemon(cfg)
	if err != nil {
		return fmt.Errorf("startup failed: %w", err)
	}

	appName := cfg.effectiveAppName()
	llProbe := oar.ProbeLandlock()
	d.logger.Printf(
		"%s listening (control=%s proxy=%s uds=%q runtime_dir=%s files_root=%s files_mode=%s oar_sessions_root=%s landlock_enabled=%t landlock_supported=%t landlock_abi=%d)",
		appName, d.ControlAddr(), d.ProxyAddr(), d.ProxyUDS(), cfg.RuntimeDir, cfg.FilesRoot, cfg.FilesMode,
		cfg.OARSessionsRoot, cfg.OARLandlock, llProbe.Supported, llProbe.ABIVersion,
	)

	errCh := d.Start()

	var runErr error
	select {
	case <-ctx.Done():
		d.logger.Printf("%s received shutdown signal", appName)
	case serveErr, ok := <-errCh:
		if ok && serveErr != nil {
			d.logger.Printf("%s fatal listener error: %v", appName, serveErr)
			runErr = serveErr
		}
	}

	timeout := cfg.ShutdownTimeout
	if timeout <= 0 {
		timeout = DefaultShutdownTimeout
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	if err := d.Shutdown(shutdownCtx); err != nil {
		d.logger.Printf("%s shutdown error: %v", appName, err)
		runErr = errors.Join(runErr, err)
	}
	return runErr
}

// BuildControlHandler constructs the control-plane HTTP handler with
// unauthenticated GET /healthz and constant-time Bearer authentication over all
// remaining paths (including /v1/* and any optional host ExtraControlRoutes).
func BuildControlHandler(
	controlToken string,
	tunnelMgr *tunnel.Manager,
	filesHandler *files.Handler,
	oarMgr *oar.Manager,
	extraRoutes func(mux *http.ServeMux),
) http.Handler {
	v1Mux := http.NewServeMux()
	tunnelMgr.RegisterRoutes(v1Mux)
	filesHandler.RegisterRoutes(v1Mux)
	oarMgr.RegisterRoutes(v1Mux)
	if extraRoutes != nil {
		extraRoutes(v1Mux)
	}

	authProtected := RequireBearerAuth(controlToken, v1Mux)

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

// RequireBearerAuth enforces constant-time Authorization: Bearer token matching.
func RequireBearerAuth(expectedToken string, next http.Handler) http.Handler {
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
