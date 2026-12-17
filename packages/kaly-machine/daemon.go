// Package machine is the host-agnostic Kaly Machine-side Go library
// embedded into host-branded Machine executables (such as Kapy's `kapy` binary).
//
// It provides reusable, composable runtime components with zero forced binary name:
//   - Forward Control Plane (Bearer-authenticated /v1/* + unauthenticated GET /healthz),
//     including GET /v1/capabilities, GET /v1/state, and POST /v1/reset-ephemeral
//   - Reverse-H2-over-WS TransportTunnel lifecycle (/v1/tunnels/*) via subpackage `tunnel`
//   - Dual local Loopback TCP + optional 0600 UDS unbuffered reverse proxy via subpackage `proxy`
//   - Optional interactive os.Root workspace file surface (/v1/files/*, rw | ro) via subpackage `files`
//   - Optional Machine-local OAR runner lifecycle (/v1/oar/sessions/*) with Unix Setpgid
//     process-group isolation and minimal stripped child environments via subpackage `oar`
//
// Explicitly excluded: /v1/exec, /v1/processes/*, /v1/jobs/*, tmux, SQLite job
// ledgers, OS-level sandbox wrappers (such as Linux Landlock), vendor-specific
// business routes, and unauthenticated fallback routes on either listener.
package machine

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/files"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/oar"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/proxy"
	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/tunnel"
)

const (
	// DefaultControlListen is the default Forward Control Plane HTTP bind address.
	DefaultControlListen = "127.0.0.1:8780"
	// DefaultProxyListen is the default local Loopback TCP reverse-proxy bind address.
	DefaultProxyListen = "127.0.0.1:8781"
	// DefaultRuntimeDir is the default runtime directory for 0600 tunnel token files.
	DefaultRuntimeDir = "/run/kaly-machine"
	// DefaultEnableFiles enables the interactive /v1/files/* module by default in ParseConfig.
	DefaultEnableFiles = true
	// DefaultFilesRoot is the default root directory bounding /v1/files/*.
	DefaultFilesRoot = "/workspace"
	// DefaultFilesMode is the default file access mode ("rw").
	DefaultFilesMode = files.ModeReadWrite
	// DefaultEnableOAR enables the /v1/oar/sessions/* module by default in ParseConfig.
	DefaultEnableOAR = true
	// DefaultOARSessionsRoot is the default per-thread OAR state directory root.
	DefaultOARSessionsRoot = "/var/lib/kaly/harness-sessions"
	// DefaultOARRunnerCmd is the default OAR runner executable.
	DefaultOARRunnerCmd = "kaly-oar-runner"
	// DefaultEnvPrefix is the default environment variable prefix used by ParseConfig.
	DefaultEnvPrefix = "KALY_MACHINE"
	// DefaultShutdownTimeout bounds ordered graceful shutdown in Run.
	DefaultShutdownTimeout = 10 * time.Second

	maxResetBodyBytes = 1 << 20 // 1 MiB
)

// TunnelCapabilities describes the guest Reverse-H2 tunnel module.
type TunnelCapabilities struct {
	Enabled         bool `json:"enabled"`
	ProxyUDSEnabled bool `json:"proxy_uds_enabled"`
}

// FilesCapabilities describes the optional guest /v1/files/* module.
type FilesCapabilities struct {
	Enabled bool   `json:"enabled"`
	Mode    string `json:"mode,omitempty"`
}

// OARCapabilities describes the optional guest /v1/oar/sessions/* module.
type OARCapabilities struct {
	Enabled bool `json:"enabled"`
}

// CapabilitiesResponse is returned by Bearer-authenticated GET /v1/capabilities.
type CapabilitiesResponse struct {
	AppName           string             `json:"app_name"`
	Tunnel            TunnelCapabilities `json:"tunnel"`
	Files             FilesCapabilities  `json:"files"`
	OAR               OARCapabilities    `json:"oar"`
	ExtraCapabilities map[string]any     `json:"extra_capabilities"`
}

// StateResponse is returned by Bearer-authenticated GET /v1/state.
type StateResponse struct {
	ActiveTunnels     int `json:"active_tunnels"`
	ActiveOARSessions int `json:"active_oar_sessions"`
}

// ResetEphemeralRequest is the optional JSON body for POST /v1/reset-ephemeral.
type ResetEphemeralRequest struct {
	PurgeOARSessionDirs bool `json:"purge_oar_session_dirs"`
}

// ResetEphemeralResponse is returned by POST /v1/reset-ephemeral.
type ResetEphemeralResponse struct {
	Reset                 bool `json:"reset"`
	TunnelsCleared        int  `json:"tunnels_cleared"`
	OARSessionsTerminated int  `json:"oar_sessions_terminated"`
	OARSessionDirsPurged  bool `json:"oar_session_dirs_purged"`
}

// ControlHandlerOptions configures optional metadata and host extension routes
// registered by BuildControlHandler.
type ControlHandlerOptions struct {
	// AppName is reported in GET /v1/capabilities (defaults to "kaly-machine").
	AppName string
	// ProxyUDSEnabled reports whether the local UDS proxy listener is configured.
	ProxyUDSEnabled bool
	// ExtraCapabilities supplies optional host-defined metadata in GET /v1/capabilities.
	ExtraCapabilities map[string]any
	// ExtraControlRoutes registers optional host-specific Bearer-authenticated routes.
	ExtraControlRoutes func(mux *http.ServeMux)
}

// ParseOptions customizes CLI flag names, defaults, and environment variable
// lookup prefixes when a host executable embeds packages/kaly-machine.
type ParseOptions struct {
	// ProgramName is passed to flag.NewFlagSet for usage output (defaults to "kaly-machine").
	ProgramName string
	// AppName identifies the daemon in startup/shutdown log messages and /v1/capabilities (defaults to ProgramName).
	AppName string
	// EnvPrefixes lists environment variable prefixes checked in priority order
	// (e.g. []string{"KAPY_DAEMON", "KALY_MACHINE"}). Defaults to []string{DefaultEnvPrefix}.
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
	// AppName is used in structured startup/shutdown log lines and GET /v1/capabilities (defaults to "kaly-machine").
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
	RuntimeDir string
	// EnableFiles toggles the optional /v1/files/* module.
	EnableFiles bool
	// FilesRoot is the root directory opened via os.OpenRoot bounding /v1/files/* (required when EnableFiles is true).
	FilesRoot string
	// FilesMode controls /v1/files/* write access ("rw" or "ro", required when EnableFiles is true).
	FilesMode string
	// EnableOAR toggles the optional /v1/oar/sessions/* module.
	EnableOAR bool
	// OARSessionsRoot holds per-thread OAR state directories and must resolve strictly outside $HOME
	// (required when EnableOAR is true).
	OARSessionsRoot string
	// OARRunnerCmd is the fixed runner executable invoked for POST /v1/oar/sessions.
	OARRunnerCmd string
	// OARRunnerArgs are optional static arguments passed to OARRunnerCmd.
	OARRunnerArgs []string
	// ForbiddenOAREnvVars lists environment variable keys stripped and rejected
	// from OAR child environments (automatically populated with <PREFIX>_CONTROL_TOKEN
	// for every configured prefix by ParseConfig).
	ForbiddenOAREnvVars []string
	// ExtraCapabilities optionally injects host-specific capability metadata into GET /v1/capabilities.
	ExtraCapabilities map[string]any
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
	return "kaly-machine"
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
		programName = "kaly-machine"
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

	envBoolOrDefault := func(suffix string, fallback bool) (bool, error) {
		if lookupEnv == nil {
			return fallback, nil
		}
		for _, prefix := range prefixes {
			key := prefix + "_" + suffix
			if raw, ok := lookupEnv(key); ok && strings.TrimSpace(raw) != "" {
				parsed, err := strconv.ParseBool(strings.TrimSpace(raw))
				if err != nil {
					return false, fmt.Errorf("invalid %s %q: %w", key, raw, err)
				}
				return parsed, nil
			}
		}
		return fallback, nil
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
	fs.BoolVar(&cfg.EnableFiles, "enable-files", DefaultEnableFiles, "Enable interactive os.Root /v1/files/* module")
	fs.StringVar(&cfg.FilesRoot, "files-root", envOrDefault("FILES_ROOT", filesRootDefault), "Root directory bounding /v1/files/* (when --enable-files is true)")
	fs.StringVar(&cfg.FilesMode, "files-mode", envOrDefault("FILES_MODE", DefaultFilesMode), "File access mode (rw or ro, when --enable-files is true)")
	fs.BoolVar(&cfg.EnableOAR, "enable-oar", DefaultEnableOAR, "Enable Machine-local OAR /v1/oar/sessions/* module")
	fs.StringVar(&cfg.OARSessionsRoot, "oar-sessions-root", envOrDefault("OAR_SESSIONS_ROOT", oarSessionsRootDefault), "Per-thread OAR state root (must reside strictly outside $HOME when --enable-oar is true)")
	fs.StringVar(&cfg.OARRunnerCmd, "oar-runner-cmd", envOrDefault("OAR_RUNNER_CMD", oarRunnerCmdDefault), "Default OAR runner executable")

	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if fs.NArg() > 0 {
		return Config{}, fmt.Errorf("unexpected positional arguments: %v (use --flag=value for boolean flags)", fs.Args())
	}

	explicitFlags := make(map[string]bool)
	fs.Visit(func(f *flag.Flag) {
		explicitFlags[f.Name] = true
	})
	if !explicitFlags["enable-files"] {
		val, err := envBoolOrDefault("ENABLE_FILES", DefaultEnableFiles)
		if err != nil {
			return Config{}, err
		}
		cfg.EnableFiles = val
	}
	if !explicitFlags["enable-oar"] {
		val, err := envBoolOrDefault("ENABLE_OAR", DefaultEnableOAR)
		if err != nil {
			return Config{}, err
		}
		cfg.EnableOAR = val
	}

	if err := cfg.Validate(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// Validate enforces fail-fast startup constraints. Optional modules (files and
// oar) are validated only when enabled.
func (c Config) Validate() error {
	if strings.TrimSpace(c.ControlToken) == "" {
		return errors.New("--control-token (or *_CONTROL_TOKEN env var) is required")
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
	if c.EnableFiles {
		if strings.TrimSpace(c.FilesRoot) == "" {
			return errors.New("--files-root is required when files module is enabled")
		}
		if c.FilesMode != files.ModeReadWrite && c.FilesMode != files.ModeReadOnly {
			return fmt.Errorf("--files-mode must be %q or %q, got %q", files.ModeReadWrite, files.ModeReadOnly, c.FilesMode)
		}
	}
	if c.EnableOAR {
		if _, err := oar.ValidateSessionsRoot(c.OARSessionsRoot); err != nil {
			return err
		}
	}
	if len(c.ExtraCapabilities) > 0 {
		if _, err := json.Marshal(c.ExtraCapabilities); err != nil {
			return fmt.Errorf("invalid ExtraCapabilities: %w", err)
		}
	}
	return nil
}

// Daemon wires the control-plane HTTP server, dual local reverse proxy,
// tunnel manager, and optional files / OAR modules with ordered graceful shutdown.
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

// NewDaemon validates cfg, opens all enabled modules and listeners, and
// wires the complete Machine daemon runtime without yet serving connections.
func NewDaemon(cfg Config) (*Daemon, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}

	var filesHandler *files.Handler
	if cfg.EnableFiles {
		var err error
		filesHandler, err = files.NewHandler(files.Config{
			RootDir: cfg.FilesRoot,
			Mode:    cfg.FilesMode,
		})
		if err != nil {
			return nil, err
		}
	}
	closeFiles := func() {
		if filesHandler != nil {
			_ = filesHandler.Close()
		}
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
		closeFiles()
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
		closeFiles()
		return nil, err
	}

	var oarMgr *oar.Manager
	if cfg.EnableOAR {
		oarMgr, err = oar.NewManager(oar.Config{
			SessionsRoot:     cfg.OARSessionsRoot,
			RunnerCmd:        cfg.OARRunnerCmd,
			RunnerArgs:       cfg.OARRunnerArgs,
			DefaultCwd:       cfg.FilesRoot,
			ProxyURL:         proxyURLFunc,
			TunnelManager:    tunnelMgr,
			ForbiddenEnvVars: cfg.ForbiddenOAREnvVars,
			Logger:           logger,
		})
		if err != nil {
			_ = proxySrv.Shutdown(context.Background())
			_ = tunnelMgr.Close()
			closeFiles()
			return nil, err
		}
	}

	rawCtrlLn, err := net.Listen("tcp", cfg.ControlListen)
	if err != nil {
		if oarMgr != nil {
			_ = oarMgr.Close()
		}
		_ = proxySrv.Shutdown(context.Background())
		_ = tunnelMgr.Close()
		closeFiles()
		return nil, fmt.Errorf("control listen %q: %w", cfg.ControlListen, err)
	}
	ctrlLn := httpx.NewOnceCloseListener(rawCtrlLn)

	ctrlHandler := BuildControlHandler(cfg.ControlToken, tunnelMgr, filesHandler, oarMgr, ControlHandlerOptions{
		AppName:            cfg.effectiveAppName(),
		ProxyUDSEnabled:    proxySrv.UDSPath() != "",
		ExtraCapabilities:  cfg.ExtraCapabilities,
		ExtraControlRoutes: cfg.ExtraControlRoutes,
	})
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
//  2. Terminate all active OAR runner process groups (SIGTERM -> SIGKILL) and close SSE streams (when OAR enabled).
//  3. Close all active tunnels (canceling WS/H2 connections, removing 0600 token files, invalidating byTokenHash).
//  4. Finish draining HTTP servers, remove UDS socket file, and close os.Root (when files enabled).
func (d *Daemon) Shutdown(ctx context.Context) error {
	var shutdownErr error
	d.shutdownOnce.Do(func() {
		d.stopping.Store(true)

		// Step 1: Stop accepting new connections on all listeners immediately.
		d.ctrlSrv.SetKeepAlivesEnabled(false)
		_ = d.ctrlLn.Close()
		d.proxySrv.StopAccepting()

		// Step 2: Terminate all active OAR process groups and unblock SSE streams.
		var errOAR error
		if d.oarMgr != nil {
			errOAR = d.oarMgr.Close()
		}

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

		var errFiles error
		if d.filesHandler != nil {
			errFiles = d.filesHandler.Close()
		}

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
	d.logger.Printf(
		"%s listening (control=%s proxy=%s uds=%q runtime_dir=%s files_enabled=%t files_root=%q files_mode=%q oar_enabled=%t oar_sessions_root=%q)",
		appName, d.ControlAddr(), d.ProxyAddr(), d.ProxyUDS(), cfg.RuntimeDir,
		cfg.EnableFiles, cfg.FilesRoot, cfg.FilesMode, cfg.EnableOAR, cfg.OARSessionsRoot,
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
// remaining paths, including GET /v1/capabilities, GET /v1/state,
// POST /v1/reset-ephemeral, /v1/tunnels/*, optional /v1/files/*, optional
// /v1/oar/sessions/*, and any optional host ExtraControlRoutes.
//
// filesHandler and oarMgr may be nil to disable those modules cleanly.
func BuildControlHandler(
	controlToken string,
	tunnelMgr *tunnel.Manager,
	filesHandler *files.Handler,
	oarMgr *oar.Manager,
	opts ...ControlHandlerOptions,
) http.Handler {
	var opt ControlHandlerOptions
	if len(opts) > 0 {
		opt = opts[0]
	}
	appName := strings.TrimSpace(opt.AppName)
	if appName == "" {
		appName = "kaly-machine"
	}

	extraCaps := make(map[string]any, len(opt.ExtraCapabilities))
	maps.Copy(extraCaps, opt.ExtraCapabilities)

	capsPayload := CapabilitiesResponse{
		AppName: appName,
		Tunnel: TunnelCapabilities{
			Enabled:         tunnelMgr != nil,
			ProxyUDSEnabled: tunnelMgr != nil && opt.ProxyUDSEnabled,
		},
		Files: FilesCapabilities{
			Enabled: filesHandler != nil,
			Mode:    filesHandler.Mode(),
		},
		OAR: OARCapabilities{
			Enabled: oarMgr != nil,
		},
		ExtraCapabilities: extraCaps,
	}
	capsBytes, err := json.Marshal(capsPayload)
	if err != nil {
		capsPayload.ExtraCapabilities = map[string]any{}
		capsBytes, _ = json.Marshal(capsPayload)
	}
	capsBytes = append(capsBytes, '\n')

	v1Mux := http.NewServeMux()
	v1Mux.HandleFunc("GET /v1/capabilities", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(capsBytes)
	})
	v1Mux.HandleFunc("GET /v1/state", func(w http.ResponseWriter, _ *http.Request) {
		activeTunnels := 0
		if tunnelMgr != nil {
			activeTunnels = tunnelMgr.ActiveCount()
		}
		activeOAR := 0
		if oarMgr != nil {
			activeOAR = oarMgr.ActiveCount()
		}
		httpx.WriteJSON(w, http.StatusOK, StateResponse{
			ActiveTunnels:     activeTunnels,
			ActiveOARSessions: activeOAR,
		})
	})
	v1Mux.HandleFunc("POST /v1/reset-ephemeral", func(w http.ResponseWriter, r *http.Request) {
		var req ResetEphemeralRequest
		if r.Body != nil {
			dec := json.NewDecoder(io.LimitReader(r.Body, maxResetBodyBytes))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
				httpx.WriteError(w, http.StatusBadRequest, "invalid_json", fmt.Sprintf("invalid request JSON: %v", err))
				return
			} else if err == nil {
				var trailing any
				if err := dec.Decode(&trailing); !errors.Is(err, io.EOF) {
					httpx.WriteError(w, http.StatusBadRequest, "invalid_json", "unexpected trailing tokens after JSON body")
					return
				}
			}
		}

		var tunnelErr, oarErr error
		tunnelsCleared := 0
		if tunnelMgr != nil {
			tunnelsCleared, tunnelErr = tunnelMgr.Reset()
		}

		oarTerminated := 0
		oarPurged := false
		if oarMgr != nil {
			oarTerminated, oarErr = oarMgr.Reset(req.PurgeOARSessionDirs)
			if oarErr == nil {
				oarPurged = req.PurgeOARSessionDirs
			}
		}

		if resetErr := errors.Join(tunnelErr, oarErr); resetErr != nil {
			httpx.WriteError(w, http.StatusInternalServerError, "reset_failed", resetErr.Error())
			return
		}

		httpx.WriteJSON(w, http.StatusOK, ResetEphemeralResponse{
			Reset:                 true,
			TunnelsCleared:        tunnelsCleared,
			OARSessionsTerminated: oarTerminated,
			OARSessionDirsPurged:  oarPurged,
		})
	})

	if tunnelMgr != nil {
		tunnelMgr.RegisterRoutes(v1Mux)
	}
	if filesHandler != nil {
		filesHandler.RegisterRoutes(v1Mux)
	}
	if oarMgr != nil {
		oarMgr.RegisterRoutes(v1Mux)
	}
	if opt.ExtraControlRoutes != nil {
		opt.ExtraControlRoutes(v1Mux)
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
