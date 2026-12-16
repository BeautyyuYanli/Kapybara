# `apps/kapy/frontend` — Kapy Vue 3 SPA

Minimal Vue 3 + Vite + TypeScript frontend implementing [design/kapy/02-vue-frontend.md](../../../design/kapy/02-vue-frontend.md).

Communicates strictly with `apps/kapy/backend` (`/api/*` and `WS /api/stream`) to present VoltAgent's core capabilities (`Channel`, `Thread`, `Machine`, `ResourceGroup`, `PendingAction`) directly.
