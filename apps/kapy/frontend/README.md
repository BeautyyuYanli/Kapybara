# `apps/kapy/frontend` — Kapy Vue 3 SPA

Production Vue 3 + TypeScript + Vite single-page application implementing [design/kapy/02-vue-frontend.md](../../../design/kapy/02-vue-frontend.md) directly over `apps/kapy/backend` (`/api/*` and `WS /api/stream`).

## Commands

Run inside `apps/kapy/frontend/`:

```bash
npm ci                 # Reproducible dependency install from package-lock.json
npm run dev            # Start Vite dev server (proxies /api HTTP & WS to http://127.0.0.1:8001)
npm run type-check     # Strict TypeScript + Vue template check (vue-tsc --noEmit)
npm run test:unit      # Run Vitest unit & component suites (happy-dom)
npm run build          # Type-check and build production bundle to dist/
npm run preview        # Preview production dist/ bundle locally
```

## Backend Proxy & Authentication Boundary

- **Dev proxy (`vite.config.ts`)**: forwards `/api` (both HTTP and WebSocket upgrades with `ws: true`) to `http://127.0.0.1:8001` (`apps/kapy/backend`).
- **Optional `KAPY_WEB_TOKEN` flow**:
  - When `kapy-backend` enables `KAPY_WEB_TOKEN`, HTTP `401` or WS `4001`/`4003` opens `AuthModal.vue`.
  - Saving a token stores it in browser `sessionStorage` (`kapy_web_token`, with in-memory fallback), injects `Authorization: Bearer <token>` on `/api/*` requests, and sends a uniform first-frame `{"type": "auth", "token": "..."}` -> `{"type": "auth_ok"}` handshake on `WS /api/stream` (never placing tokens in URL query strings, LD-1).
  - The browser never touches `KAPY_KALY_API_TOKEN`, `KAPY_INTERNAL_TOKEN`, or plaintext LLM provider API keys.

## Routes & Module Layout

| Route | View | Kaly / Kapy Surface |
| --- | --- | --- |
| `/` | Redirect -> `/channels` | Default landing route (unknown paths also redirect to `/channels`) |
| `/channels/:channelId?` | `src/views/ChannelsView.vue` | ResourceGroup filter & bookmarks, `target_member` quick search & timeline filter, `ResourceGroupBar`, homogeneous `MessageTimeline` (with trajectory badges), inline `ExecutionSteps` (faithful trajectory cards), structured `to` + quote-reply `reply_to` composer (`steer`, `withdraw` by `message_id`, `cancel`), `ThreadInspector` (Switchboard v1 `sources`, M:N `channel_memberships` with `wake_priority`/`ambient_delivery` + `auto_wake` toggle + `Leave`, durable trajectory drawer with `turn_id` filter) |
| `/channels/:channelId/machines` | `src/views/MachinesPanel.vue` | OpenSOL `managed`/`attached` Machine management (LD-7, 4 honest states, projected static capabilities), dynamic OpenSOL backend discovery (`GET /api/machine-backends`), unified derivation (`source`), live Fork & logical Snapshots with explicit fidelity, M:N thread mounts, bounded `keep-awake`, single-machine retire/detach, capability-adapted Direct Files, Direct Exec |
| `/settings` | `src/views/SettingsView.vue` | Kapy independent config CRUD: Providers (redacted keys), three-part orthogonal OpenSOL Machine Profiles (`GET /api/machine-backends` discovery + `daemon_dial_json`), Agents (`active_snapshot_hash`) |

```text
src/
├── main.ts / router.ts / App.vue    # Bootstrap, routes, navigation shell & WS badge
├── styles/theme.css                 # Self-contained CSS system (no external CDNs/UI libs)
├── api/
│   ├── auth.ts                      # Optional KAPY_WEB_TOKEN reactive state + sessionStorage
│   ├── types.ts                     # Kapy CRUD schemas & Kaly v3 wire contracts
│   ├── http.ts                      # Typed /api/* client + KapyApiError + raw binary files
│   └── stream.ts                    # Multiplexed WS /api/stream cursor & reconnect client
├── utils/helpers.ts                 # Shared integer/JSON parsers, harness, thread & execution-step helpers
├── components/
│   ├── ModalDialog.vue              # Shared accessible dialog/form modal shell
│   ├── AuthModal.vue                # Optional KAPY_WEB_TOKEN unlock modal
│   ├── ResourceGroupBar.vue         # RG credits/cap, auto_wake_paused, retire & tombstone controls
│   ├── MessageTimeline.vue          # Homogeneous channel timeline, structured to/reply_to chips, drafts & banners
│   ├── ExecutionSteps.vue           # Collapsible per-turn & in-flight trajectory step trace with summary badges
│   ├── TrajectoryEventItem.vue      # Shared trajectory event card (`assistant_step`, `tool_call`/`tool_result`, `context_injected`, `egress_held`, `reply_committed`, `turn_silent_done`)
│   ├── ThreadInspector.vue          # Right drawer: Thread 4-state badges, LD-9 drift, Switchboard sources, M:N memberships, mounts, actions & `turn_id`-filtered trajectory drawer
│   ├── ChannelCreateModal.vue       # Unified "+ New Channel" RG/channel/thread creation modal
│   ├── AddMemberModal.vue           # Dual-mode "+ Add Member" modal (create Thread / attach existing actor)
│   ├── MachineFilesBrowser.vue      # Capability-adapted Direct Files browser (daemon list vs daemonless opensol_transfer)
│   ├── MachineExecConsole.vue       # Keyed Direct Exec console (command/cwd/stdout/stderr)
│   ├── SettingsProvidersTab.vue     # Providers CRUD tab (redacted keys & PATCH secret preservation)
│   ├── SettingsMachineProfilesTab.vue # Orthogonal OpenSOL Machine Profiles CRUD tab (`GET /api/machine-backends`)
│   └── SettingsAgentsTab.vue        # Agents CRUD tab (`active_snapshot_hash` & profile unbind)
├── views/                           # ChannelsView, MachinesPanel, SettingsView
└── __tests__/                       # test-helpers.ts, http.spec.ts, stream.spec.ts, views.spec.ts
```
