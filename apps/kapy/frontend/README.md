# `apps/kapy/frontend` — Kapy Vue 3 SPA

Production Vue 3 + TypeScript + Vite single-page application implementing [design/kapy/02-vue-frontend.md](../../../design/kapy/02-vue-frontend.md) over `apps/kapy/backend` (`/api/*` HTTP and `GET /api/rooms/:id/stream` SSE).

## Commands

Run inside `apps/kapy/frontend/`:

```bash
npm ci                 # Reproducible dependency install from package-lock.json
npm run dev            # Start Vite dev server (proxies /api HTTP & SSE to http://127.0.0.1:8001)
npm run type-check     # Strict TypeScript + Vue template check (vue-tsc --noEmit)
npm run test:unit      # Run Vitest unit & component suites (happy-dom)
npm run build          # Type-check and build production bundle to dist/
npm run preview        # Preview production dist/ bundle locally
```

## Backend Proxy & Authentication Boundary

- **Dev proxy (`vite.config.ts`)**: forwards `/api` HTTP and SSE streams to `http://127.0.0.1:8001` (`apps/kapy/backend`).
- **Optional `KAPY_WEB_TOKEN` flow**:
  - When `kapy-backend` enables `KAPY_WEB_TOKEN`, HTTP `401` or SSE `401`/`403` opens `AuthModal.vue`.
  - Saving a token stores it in browser `sessionStorage` (`kapy_web_token`, with in-memory fallback) and sends `Authorization: Bearer <token>` strictly in HTTP headers for both REST requests and `fetch`-based SSE streams (never URL query strings, LD-1).
  - The browser never touches `KAPY_KALY_API_TOKEN`, `KAPY_INTERNAL_TOKEN`, `KAPY_CALLBACK_SECRET`, or plaintext LLM provider API keys.

## Routes & Module Layout

| Route | View | Kapy / Kaly Surface |
| --- | --- | --- |
| `/` | Redirect -> `/rooms` | Default landing route (unknown paths also redirect to `/rooms`) |
| `/rooms/:roomId?` | `src/views/RoomsView.vue` | Host-owned Rooms sidebar, message timeline with Scheme-2 live read-only `thinking`/`text` step buffers over SSE (`Last-Event-ID` reconnect), structured priority & `@target` composer, `withdraw`, `auto_wake_paused` toggle, and embedded `AgentActivityDrawer` (`compact`, `reset-context`, `poll`, `cancel`, faithful `kaly_thread_events`) |
| `/rooms/:roomId/machines` | `src/views/MachinesPanel.vue` | Tier-1 OpenSOL `managed`/`attached` Machine management (mount, Direct Exec, capability-gated OpenSOL Layer-2 `files` transfer, bounded `keep-awake`, live Fork & logical Snapshots, retire) |
| `/settings` | `src/views/SettingsView.vue` | Kapy config CRUD: Providers (redacted keys), Tier-1 OpenSOL Machine Profiles (`GET /api/backends` discovery), Agents (`active_snapshot_hash`) |

```text
src/
├── main.ts / router.ts / App.vue      # Bootstrap, routes, navigation shell & SSE status badge
├── styles/theme.css                   # Self-contained CSS system (no external CDNs/UI libs)
├── api/
│   ├── auth.ts                        # Optional KAPY_WEB_TOKEN reactive state + sessionStorage
│   ├── types.ts                       # Kapy Room/Settings schemas & Kaly v3 wire contracts
│   ├── http.ts                        # Typed /api/* HTTP client + ApiError + binary file transfer
│   └── stream.ts                      # Native fetch SSE parser, Scheme-2 step buffers & reconnect client
├── utils/helpers.ts                   # Shared parsers, backend options & trajectory formatters
├── components/
│   ├── ModalDialog.vue                # Shared accessible dialog/form modal shell
│   ├── AuthModal.vue                  # Optional KAPY_WEB_TOKEN unlock modal
│   ├── RoomCreateModal.vue            # Create Room modal (policy, max_hops, initial agents)
│   ├── AddMemberModal.vue             # Add Agent member to Room modal
│   ├── MessageTimeline.vue            # Persisted room messages + Scheme-2 live step buffers
│   ├── TrajectoryEventItem.vue        # Single faithful trajectory event card
│   ├── AgentActivityDrawer.vue        # Thread 4-state inspector, mounts, controls & trajectory events
│   ├── MachineExecConsole.vue         # Direct Tier-1 OpenSOL Exec console
│   ├── MachineFilesPanel.vue          # Capability-gated OpenSOL Layer-2 file read/write/upload/download
│   ├── SettingsProvidersTab.vue       # Providers CRUD tab
│   ├── SettingsMachineProfilesTab.vue # Tier-1 OpenSOL Machine Profiles CRUD tab
│   └── SettingsAgentsTab.vue          # Agents CRUD tab
├── views/                             # RoomsView, MachinesPanel, SettingsView
└── __tests__/                         # http.spec.ts, stream.spec.ts, views.spec.ts
```
