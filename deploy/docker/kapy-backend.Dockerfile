# syntax=docker/dockerfile:1.7
# Production multi-stage image for kapy-migrate and kapy-backend.
# Enforces strict package isolation: never copies or installs apps/kaly/server
# or packages/kapy_integration, omits all dev/build toolchains from runtime, and runs
# as non-root UID 10002.

# ---------------------------------------------------------------------------
# Stage 1: Python runtime virtualenv builder (zero dev dependencies)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-trixie AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /src
COPY packages/kaly_member /src/packages/kaly_member
COPY apps/kapy/backend /src/apps/kapy/backend

RUN uv venv --python /usr/local/bin/python3.12 /opt/venv \
    && uv pip install \
        --python /opt/venv/bin/python \
        --no-cache \
        /src/packages/kaly_member \
        /src/apps/kapy/backend

# ---------------------------------------------------------------------------
# Stage 2: Minimal non-root runtime image
# ---------------------------------------------------------------------------
FROM python:3.12-slim-trixie AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10002 kapy \
    && useradd \
        --uid 10002 \
        --gid 10002 \
        --create-home \
        --home-dir /home/kapy \
        --shell /usr/sbin/nologin \
        kapy \
    && mkdir -p /app/apps/kapy/backend \
    && chown -R kapy:kapy /app /home/kapy

COPY --from=builder /opt/venv /opt/venv
COPY --chown=kapy:kapy apps/kapy/backend/alembic.ini /app/apps/kapy/backend/alembic.ini
COPY --chown=kapy:kapy apps/kapy/backend/migrations /app/apps/kapy/backend/migrations

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/kapy

WORKDIR /app
USER kapy

EXPOSE 8001

CMD ["uvicorn", "kapy.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8001", "--proxy-headers", "--forwarded-allow-ips=*", "--timeout-graceful-shutdown", "20"]
