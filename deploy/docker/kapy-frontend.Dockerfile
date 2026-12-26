# syntax=docker/dockerfile:1.7
# Production multi-stage image for kapy-frontend.
# Builds the Vue 3 + TypeScript SPA with Vite and serves static bundles + API/SSE reverse
# proxy via hardened unprivileged Nginx on port 8080 (zero Node/Vite in runtime).

# ---------------------------------------------------------------------------
# Stage 1: Vue 3 + Vite production bundle builder
# ---------------------------------------------------------------------------
FROM node:22-alpine AS builder

WORKDIR /build
COPY apps/kapy/frontend/package.json apps/kapy/frontend/package-lock.json ./
RUN npm ci

COPY apps/kapy/frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 2: Unprivileged Nginx runtime serving static SPA & reverse proxy
# ---------------------------------------------------------------------------
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

COPY deploy/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /build/dist /usr/share/nginx/html

EXPOSE 8080
