// Command voltagent-transportd runs inside a VoltAgent Machine to terminate
// Worker-dialed Reverse-H2-over-WS tunnels, local TCP/UDS reverse proxying,
// streaming file access, and Machine-local OAR runner control.
package main

import (
	"context"
	"flag"
	"log"
	"net/http"
	"os/signal"
	"syscall"
	"time"
)

func main() {
	controlAddr := flag.String("control-listen", "127.0.0.1:8780", "Forward data-plane HTTP listen address")
	proxyAddr := flag.String("proxy-listen", "127.0.0.1:8781", "Local loopback reverse-proxy listen address")
	udsPath := flag.String("proxy-uds", "", "Optional Unix domain socket path for local reverse proxy")
	runtimeDir := flag.String("runtime-dir", "/run/voltagent-transportd", "Runtime directory for 0600 tunnel token files")
	flag.Parse()

	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})

	srv := &http.Server{
		Addr:              *controlAddr,
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	go func() {
		log.Printf(
			"voltagent-transportd starting (control=%s proxy=%s uds=%q runtime_dir=%s)",
			*controlAddr, *proxyAddr, *udsPath, *runtimeDir,
		)
		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatalf("control server error: %v", err)
		}
	}()

	<-ctx.Done()
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		log.Printf("graceful shutdown error: %v", err)
	}
}
