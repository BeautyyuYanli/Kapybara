// Command kapy is Kapy's Machine-side executable.
//
// It embeds the host-agnostic VoltAgent Machine runtime library
// (github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine) under the
// `kapy daemon` subcommand so sandbox containers and Machine runtimes ship and
// execute a single Kapy binary rather than a VoltAgent-branded daemon.
package main

import (
	"bytes"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"syscall"

	machine "github.com/BeautyyuYanli/Kapybara/packages/voltagent-machine"
)

// version is stamped at build time via -ldflags "-X main.version=<semver>".
var version = "dev"

const (
	defaultKapyRuntimeDir      = "/run/kapy"
	defaultKapyOARSessionsRoot = "/var/lib/kapy/harness-sessions"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	os.Exit(run(ctx, os.Args[1:], os.LookupEnv, os.Stdout, os.Stderr))
}

func run(
	ctx context.Context,
	args []string,
	lookupEnv func(string) (string, bool),
	stdout io.Writer,
	stderr io.Writer,
) int {
	if len(args) == 0 {
		printRootUsage(stderr)
		return 2
	}

	switch args[0] {
	case "daemon":
		return runDaemon(ctx, args[1:], lookupEnv, stdout, stderr)
	case "version", "--version", "-v":
		_, _ = fmt.Fprintf(stdout, "kapy %s\n", version)
		return 0
	case "help", "--help", "-h":
		printRootUsage(stdout)
		return 0
	default:
		_, _ = fmt.Fprintf(stderr, "kapy: unknown subcommand %q\n\n", args[0])
		printRootUsage(stderr)
		return 2
	}
}

func runDaemon(
	ctx context.Context,
	args []string,
	lookupEnv func(string) (string, bool),
	stdout io.Writer,
	stderr io.Writer,
) int {
	var flagBuf bytes.Buffer
	cfg, err := machine.ParseConfig(args, lookupEnv, machine.ParseOptions{
		ProgramName:            "kapy daemon",
		AppName:                "kapy daemon",
		EnvPrefixes:            []string{"KAPY_DAEMON", machine.DefaultEnvPrefix},
		DefaultRuntimeDir:      defaultKapyRuntimeDir,
		DefaultOARSessionsRoot: defaultKapyOARSessionsRoot,
		UsageOutput:            &flagBuf,
	})
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			_, _ = io.Copy(stdout, &flagBuf)
			return 0
		}
		if flagBuf.Len() > 0 {
			_, _ = io.Copy(stderr, &flagBuf)
		} else {
			_, _ = fmt.Fprintf(stderr, "kapy daemon: %v\n", err)
		}
		return 2
	}

	cfg.Logger = log.New(stderr, "", log.LstdFlags)
	if err := machine.Run(ctx, cfg); err != nil {
		_, _ = fmt.Fprintf(stderr, "kapy daemon: %v\n", err)
		return 1
	}
	return 0
}

func printRootUsage(w io.Writer) {
	_, _ = fmt.Fprint(w, `Usage:
  kapy <command> [flags]

Commands:
  daemon    Run the Kapy Machine daemon (embeds packages/voltagent-machine)
  version   Print the kapy binary version
  help      Show this help message

Run "kapy daemon --help" for daemon flags and environment variables.
`)
}
