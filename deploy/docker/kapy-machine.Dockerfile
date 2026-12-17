# syntax=docker/dockerfile:1.7
# Production Machine sandbox container image for Kapy (e.g. OpenSOL `docker` backend).
# Compiles Kapy's static Go `kapy` executable (`apps/kapy/daemon`, embedding the
# host-agnostic `packages/voltagent-transportd` library) and runs `kapy daemon` as
# non-root UID 10001 with zero VoltAgent-branded binaries in the container.

# ---------------------------------------------------------------------------
# Stage 1: Static Go `kapy` Machine executable builder (CGO_ENABLED=0)
# ---------------------------------------------------------------------------
FROM golang:1.25-alpine AS kapy-daemon-builder

ARG KAPY_VERSION=dev

WORKDIR /src
COPY packages/voltagent-transportd/go.mod packages/voltagent-transportd/go.sum /src/packages/voltagent-transportd/
COPY apps/kapy/daemon/go.mod apps/kapy/daemon/go.sum /src/apps/kapy/daemon/
WORKDIR /src/apps/kapy/daemon
RUN go mod download

COPY packages/voltagent-transportd/ /src/packages/voltagent-transportd/
COPY apps/kapy/daemon/ /src/apps/kapy/daemon/
RUN CGO_ENABLED=0 GOOS=linux go build \
    -trimpath \
    -ldflags="-s -w -X main.version=${KAPY_VERSION}" \
    -o /out/kapy \
    ./cmd/kapy

# ---------------------------------------------------------------------------
# Stage 2: Minimal non-root Machine sandbox runtime
# ---------------------------------------------------------------------------
FROM debian:trixie-slim AS runtime

# Place Kapy runtime state (/run/kapy, /var/lib/kapy/harness-sessions) strictly
# outside $HOME (/home/kapy) and outside /tmp to satisfy Linux Landlock scoping.
RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        git \
        jq \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 kapy \
    && useradd \
        --uid 10001 \
        --gid 10001 \
        --create-home \
        --home-dir /home/kapy \
        --shell /bin/bash \
        kapy \
    && mkdir -p \
        /workspace \
        /run/kapy \
        /var/lib/kapy/harness-sessions \
    && chown -R kapy:kapy \
        /home/kapy \
        /workspace \
        /run/kapy \
        /var/lib/kapy \
    && chmod 0755 /workspace \
    && chmod 0750 /run/kapy /var/lib/kapy /var/lib/kapy/harness-sessions

COPY --from=kapy-daemon-builder --chmod=0755 /out/kapy /usr/local/bin/kapy

# Bind control plane on 0.0.0.0:8780 for container-network dialing (protected by
# mandatory Bearer token KAPY_DAEMON_CONTROL_TOKEN / --control-token) while keeping
# the local reverse proxy loopback-only (127.0.0.1:8781).
ENV HOME=/home/kapy \
    KAPY_DAEMON_CONTROL_LISTEN=0.0.0.0:8780 \
    KAPY_DAEMON_PROXY_LISTEN=127.0.0.1:8781 \
    KAPY_DAEMON_FILES_ROOT=/workspace \
    KAPY_DAEMON_RUNTIME_DIR=/run/kapy \
    KAPY_DAEMON_OAR_SESSIONS_ROOT=/var/lib/kapy/harness-sessions

WORKDIR /workspace
USER kapy

EXPOSE 8780

ENTRYPOINT ["/usr/local/bin/kapy"]
CMD ["daemon"]
