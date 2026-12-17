# syntax=docker/dockerfile:1.7
# Production multi-stage image for kaly-migrate, kaly-gateway, and kaly-worker.
# Compiles static Go `kapy` executable (apps/kapy/daemon embedding packages/kaly-machine)
# and real Rust-backed opensol wheel (cp312-abi3), installs kaly-server + kapy-integration +
# opensol into /opt/venv with zero dev/build toolchains in the final runtime layer, and runs as
# non-root UID 10001.

# ---------------------------------------------------------------------------
# Stage 1: Static Go `kapy` Machine executable builder (CGO_ENABLED=0)
# ---------------------------------------------------------------------------
FROM golang:1.25-alpine AS kapy-daemon-builder

WORKDIR /src
COPY packages/kaly-machine/go.mod packages/kaly-machine/go.sum /src/packages/kaly-machine/
COPY apps/kapy/daemon/go.mod apps/kapy/daemon/go.sum /src/apps/kapy/daemon/
WORKDIR /src/apps/kapy/daemon
RUN go mod download

COPY packages/kaly-machine/ /src/packages/kaly-machine/
COPY apps/kapy/daemon/ /src/apps/kapy/daemon/
RUN CGO_ENABLED=0 GOOS=linux go build \
    -trimpath \
    -ldflags="-s -w" \
    -o /out/kapy \
    ./cmd/kapy

# ---------------------------------------------------------------------------
# Stage 2: Rust-backed opensol Python wheel builder (abi3-py312 on Debian trixie)
# ---------------------------------------------------------------------------
FROM rust:1-slim-trixie AS opensol-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/maturin-venv \
    && /opt/maturin-venv/bin/pip install --no-cache-dir 'maturin>=1.10,<2'

WORKDIR /src
COPY packages/opensol /src/packages/opensol
RUN mkdir -p /out/wheels \
    && /opt/maturin-venv/bin/maturin build \
        --release \
        --locked \
        --out /out/wheels \
        --manifest-path /src/packages/opensol/bindings/python/Cargo.toml

# ---------------------------------------------------------------------------
# Stage 3: Python runtime virtualenv builder (zero dev dependencies)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-trixie AS python-builder

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /src
COPY apps/kaly/server /src/apps/kaly/server
COPY packages/kapy_integration /src/packages/kapy_integration
COPY --from=opensol-builder /out/wheels /out/wheels

RUN uv venv --python /usr/local/bin/python3.12 /opt/venv \
    && uv pip install \
        --python /opt/venv/bin/python \
        --no-cache \
        /src/apps/kaly/server \
        /src/packages/kapy_integration \
        /out/wheels/opensol-*.whl

# ---------------------------------------------------------------------------
# Stage 4: Minimal non-root runtime image (matching Debian trixie glibc ABI)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-trixie AS runtime

# Keep runtime state (/var/lib/kaly/* and /var/run/kaly) strictly outside
# $HOME (/home/kaly) and outside /tmp to satisfy Go `kapy daemon` startup
# checks and per-thread Linux Landlock filesystem isolation.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 kaly \
    && useradd \
        --uid 10001 \
        --gid 10001 \
        --create-home \
        --home-dir /home/kaly \
        --shell /usr/sbin/nologin \
        kaly \
    && mkdir -p \
        /app/apps/kaly/server \
        /var/lib/kaly/artifacts \
        /var/lib/kaly/machines \
        /var/lib/kaly/harness-sessions \
        /var/run/kaly \
    && chown -R kaly:kaly \
        /app \
        /home/kaly \
        /var/lib/kaly \
        /var/run/kaly \
    && chmod 0750 \
        /var/lib/kaly \
        /var/lib/kaly/artifacts \
        /var/lib/kaly/machines \
        /var/lib/kaly/harness-sessions \
        /var/run/kaly

COPY --from=python-builder /opt/venv /opt/venv
COPY --from=kapy-daemon-builder --chmod=0755 /out/kapy /usr/local/bin/kapy
COPY --chown=kaly:kaly apps/kaly/server/alembic.ini /app/apps/kaly/server/alembic.ini
COPY --chown=kaly:kaly apps/kaly/server/migrations /app/apps/kaly/server/migrations

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/kaly

WORKDIR /app
USER kaly

# Deliberately omit EXPOSE because this image is shared with the zero-port
# kaly-worker service (gateway communicates over internal Compose networks).
CMD ["kaly-server"]
