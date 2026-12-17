# Kapy 后端设计（`apps/kapy/backend`）：FastAPI、外部 VoltAgent 客户端与独立轻存储

返回 Kapy 总览：[README.md](./README.md) · 前端设计：[02-vue-frontend.md](./02-vue-frontend.md) · `kapy_integration` 包：[../voltagent_kapy_integration/README.md](../voltagent_kapy_integration/README.md) · VoltAgent v3 接口契约：[../voltagent/05-interfaces.md](../voltagent/05-interfaces.md)

---

## 1. 技术栈与模块分层

`apps/kapy/backend/` 使用 **Python + FastAPI + SQLModel + Alembic + `uv` + `pyrefly`**，且**严禁导入任何 `voltagent.*` 或 `kapy_integration.*` 模块**，确保 Kapy 与 VoltAgent 之间只有纯净的 HTTP（`/v3/*`） / WebSocket（`WS /v3/stream`）外部服务契约：

```text
apps/kapy/backend/
├── pyproject.toml              # package: kapy-backend (uv_build + pyrefly + ruff)
├── alembic.ini                 # Kapy 独立数据库迁移配置
├── migrations/                 # 独立 Alembic 迁移（与 apps/voltagent/server/migrations 完全隔离）
├── src/kapy/
│   ├── app.py                  # FastAPI 应用入口与 lifespan（管理 httpx client 与 DB engine）
│   ├── config.py               # KapySettings: KAPY_VOLTAGENT_BASE_URL, KAPY_VOLTAGENT_API_TOKEN, KAPY_DATABASE_URL, KAPY_INTERNAL_TOKEN
│   ├── voltagent_client/       # 纯外部 HTTP (/v3/*) + WS (/v3/stream) 客户端
│   ├── storage/                # 可选独立轻数据库（SQLModel 表模型与 Repository）
│   └── api/                    # 1) /api/*（面向 Vue 前端）; 2) /internal/voltagent/*（面向 kapy_integration）
└── tests/
```

---

## 2. 外部 VoltAgent 服务客户端（`src/kapy/voltagent_client/`）

`kapy-backend` 将 `apps/voltagent/server` 视为完全黑盒的外部服务（调用其 **v3** HTTP/WS API）：
- **HTTP 客户端**：基于 `httpx.AsyncClient(base_url=settings.voltagent_base_url)`，每请求携带 `Authorization: Bearer <KAPY_VOLTAGENT_API_TOKEN>`，封装 `/v3/*` 全部控制端点：
  - `ResourceGroup`：`create` / `get` / `update_credits` / `retire`
  - `Channel`：`create` / `get` / `patch` / `members` / `deliver` / `list_messages` / `search_messages` / `archive`
  - `Thread`：`create` / `get` / `events` / `mount_machine` / `unmount_machine` / `cancel` / `withdraw` / `compact` / `rebuild_context` / `resolve_action` / `archive`
  - `Machine`：`create`（统一 `source`）/ `list` / `get`（含静态 `capabilities`）/ `fork` / `exec` / `keep_awake` / `files/{list,read,write,upload,download}` / `create_snapshot` / `delete_snapshot` / `retire`
  - `Governance`：`tombstones` / `revocations` / `healthz`
- **WebSocket 转发（`/api/stream` -> 外部 `WS /v3/stream`）**：
  - Vue 前端连接 `kapy-backend` 的 `WS /api/stream`（不直接暴露 `KAPY_VOLTAGENT_API_TOKEN` 给浏览器）；
  - `kapy-backend` 将客户端订阅帧透传到外部 `voltagent-gateway` 的 `WS /v3/stream`（使用请求头 `Authorization: Bearer <KAPY_VOLTAGENT_API_TOKEN>`，满足 **LD-1**）；
  - 不在 `kapy-backend` 重写去重状态机——`after_seq -> replay_event -> replay_end -> live_event + execution_step + ephemeral_delta` 完全由外部 `voltagent-gateway` 单点保证。

---

## 3. Kapy 独立轻数据库（SQLModel + Alembic）

如果 Kapy 需要持久化自身配置与前端导航状态，使用**完全独立的数据库**（本地开发可用 SQLite，生产可用独立 PostgreSQL 逻辑库），并严格遵守 **“零双写 VoltAgent 运行时数据”**（消息正文、执行事件、Checkpoint、Machine 状态全部实时从 VoltAgent v3 API 读取）：

| 表名（SQLModel） | 核心字段 | 职责 |
| --- | --- | --- |
| `kapy_providers` | `id` PK, `name` UNIQUE, `kind`, `base_url`, `api_key_ref`（`env://...` 或加密值）, `updated_at` | LLM Provider 配置 |
| `kapy_machine_profiles` | `id` PK, `name` UNIQUE, `backend`（开放字符串，直接对齐 OpenSOL `list_backends()`，无硬编码后端枚举）, `ownership_mode`（`managed \| attached`）, `opensol_config_json`, `default_sandbox_spec_json`, `opensol_connection_config_json`, `opensol_process_manager_config_json`, `daemon_dial_json`（`DaemonDialConfig`，不含 Landlock 字段）, `idle_stop_ttl_seconds`, `max_keep_awake_seconds` | 三段正交结构的 OpenSOL `MachineBackendProfile` 模板（见 [../voltagent/07-machine-opensol-and-transport.md](../voltagent/07-machine-opensol-and-transport.md) §2.1） |
| `kapy_agents` | `id` PK, `name` UNIQUE, `provider_id` FK, `model`, `harness` (`pydantic_ai \| oar`), `machine_profile_id` FK (nullable), `system_prompt`, `tool_policies_json`, `active_snapshot_hash`, `status` | 简洁的 Kapy Agent 定义（创建 VoltAgent `Thread` 时作为不透明 `profile_id` 传入）；每次编辑重新计算确定性 `active_snapshot_hash`（`sha256`），下次 `wake-admission` 返回新 `config_hash` 与 `runtime_config` 即在 Turn 边界自然生效（**LD-9**） |
| `kapy_channel_bookmarks` | `channel_id` PK, `resource_group_id`, `title`, `created_at`, `updated_at` | 极薄的前端侧边栏索引（仅存 `channel_id`/`resource_group_id` 与标题，**不存任何消息或事件**） |

> 即使未来需要无数据库模式，上述配置同样可由静态 `kapy.yaml` 加载，对外 `/api/*` 与 `/internal/voltagent/*` 契约保持不变。

---

## 4. 两类 HTTP 路由边界

### 4.1 面向 Vue 前端的接口（`/api/*`）

- **轻量配置 CRUD**：`/api/providers`、`/api/machine-profiles`、`/api/agents`（编辑 Agent 立即刷新 `active_snapshot_hash`，下一 Turn 生效）；
- **VoltAgent v3 能力代理**：`/api/resource-groups/*`、`/api/channels/*`（创建时同步记录 `kapy_channel_bookmarks`）、`/api/threads/*`、`/api/machines/*`、`WS /api/stream`；
- **简单单租户鉴权**：单枚可选 `KAPY_WEB_TOKEN`（通过 HTTP `Authorization: Bearer` 与 WS 首帧 `{"type": "auth", "token": "..."}` 校验；本机 `127.0.0.1` 开发可关闭）。

### 4.2 面向 `packages/kapy_integration` 的内部回调接口（`/internal/voltagent/*`）

仅由 `X-Kapy-Internal-Token` 保护，供配置了 `VOLTAGENT_INTEGRATION=kapy` 的 `apps/voltagent/server` 调用：

| 端点 | 职责 |
| --- | --- |
| `POST /internal/voltagent/wake-admission` | 按传入的不透明 `profile_id`（即 `kapy_agents.id`）查询 `kapy_agents` + 关联 `kapy_providers` / `kapy_machine_profiles`；解析 `api_key_ref`（`env://` 或受保护存储）返回 `config_hash`、`runtime_config` 与 15–30 分钟内存短时凭据；若 Agent 已归档/删除返回 `404/403`（驱动 VoltAgent 触发 `admission_denied`） |
| `POST /internal/voltagent/actor-callbacks` *(可选)* | 接收 VoltAgent 异步 `ExecutionActor` 回调事件（仅在 Kapy 发起外部 Actor 编排时使用） |
