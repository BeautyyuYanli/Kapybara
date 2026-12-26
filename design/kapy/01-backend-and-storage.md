# Kapy 后端设计（`apps/kapy/backend`）：FastAPI、外部 Kaly 客户端与独立轻存储

返回 Kapy 总览：[README.md](./README.md) · 前端设计：[02-vue-frontend.md](./02-vue-frontend.md) · `kapy_integration` 包：[../kaly_kapy_integration/README.md](../kaly_kapy_integration/README.md) · Kaly v3 接口契约：[../kaly/05-interfaces.md](../kaly/05-interfaces.md)

---

## 1. 技术栈与模块分层

`apps/kapy/backend/` 使用 **Python + FastAPI + SQLModel + Alembic + `uv` + `pyrefly`**，仅依赖独立零内核依赖的 Member SDK **`kaly-member`**（`packages/kaly_member`，随 `deploy/docker/kapy-backend.Dockerfile` 打包），且**严禁导入或安装任何 `kaly.*`、`kapy_integration.*` 或 `opensol.*` 模块**，确保 Kapy 与 Kaly 之间只有纯净的 HTTP（控制面 `/v3/*` + 成员面 `/v3/member/*`） / WebSocket（`WS /v3/stream`）外部服务契约：

```text
apps/kapy/backend/
├── pyproject.toml              # package: kapy-backend (uv_build + pyrefly + ruff)
├── alembic.ini                 # Kapy 独立数据库迁移配置
├── migrations/                 # 独立 Alembic 迁移（与 apps/kaly/server/migrations 完全隔离）
├── src/kapy/
│   ├── app.py                  # FastAPI 应用入口与 lifespan（管理 httpx client 与 DB engine）
│   ├── config.py               # KapySettings: KAPY_KALY_BASE_URL, KAPY_KALY_API_TOKEN, KAPY_DATABASE_URL, KAPY_INTERNAL_TOKEN
│   ├── kaly_client/       # 纯外部 HTTP (/v3/*) + WS (/v3/stream) 客户端
│   ├── storage/                # 可选独立轻数据库（SQLModel 表模型与 Repository）
│   └── api/                    # 1) /api/*（面向 Vue 前端）; 2) /internal/kaly/*（面向 kapy_integration）
└── tests/
```

---

## 2. 外部 Kaly 服务客户端（`src/kapy/kaly_client/`）

`kapy-backend` 将 `apps/kaly/server` 视为完全黑盒的外部服务（调用其 **v3** 控制面与成员面 HTTP/WS API）：
- **控制面 HTTP 客户端（`KalyHttpClient`）**：基于共享连接池 `httpx.AsyncClient(base_url=settings.kaly_base_url)`，每请求携带 `Authorization: Bearer <KAPY_KALY_API_TOKEN>`，封装 `/v3/*` 控制端点：
  - `ResourceGroup`：`create` / `get` / `list_channels` / `list_threads` / `update_credits` / `retire`
  - `Channel`：`create`（`dispatch_policy: targeted | moderator | broadcast`，无内建成员） / `get` / `patch`（更新 `dispatch_policy` 或规范 `"kind:id"` `default_responder`） / `upsert_member` / `delete_member` / `list_messages`（支持 `target_member`）/ `search_messages`（支持 `target_member`）/ `archive`（控制面已移除 `deliver_channel_message`）
  - `Thread`：`create`（纯透传，不写书签）/ `get`（含 `Switchboard v1` `sources` 与 `low_max_defer_seconds`）/ `events`（忠实轨迹流，支持 `event_types` 与 `turn_id`）/ `inbox` / `poll` / `mount_machine` / `unmount_machine` / `cancel` / `withdraw`（按 `{"message_id": str}` / `{"external_message_id": str}` / `{"inbox_id": str}` 经 `Switchboard v1` 撤回）/ `compact` / `rebuild_context` / `archive`
  - `Switchboard v1`：`get_endpoint` / `patch_endpoint` / `bind_source` / `unbind_source` / `enqueue_inbox` / `poll_endpoint` / `withdraw`
  - `Machine`：`create`（统一 `source`）/ `list` / `get`（含静态 `capabilities`）/ `fork` / `exec` / `keep_awake` / `files/{list,read,write,upload,download}` / `create_snapshot` / `delete_snapshot` / `retire`
  - `Governance`：`tombstones` / `revocations` / `healthz`
- **成员面 OBO 代理（`kaly_member.MemberClient`）**：
  - `POST /api/channels/{channel_id}/deliver` 复用共享 `httpx.AsyncClient`，通过 `kaly_member.MemberClient` + `MemberCredentials.on_behalf_of(api_token=settings.kaly_api_token, actor_kind=..., actor_id=..., display_name=...)` 调用 `POST /v3/member/channels/{channel_id}/messages`（携带 `X-Kaly-Member` / `X-Kaly-Namespace` / `X-Kaly-Display-Name` 头），发送纯结构化 `{content, to, reply_to, stream_id, priority_hint, idempotency_key, metadata}` 并透传 `{message, message_id, channel_id, seq, created, woken_members}`。
- **WebSocket 转发（`/api/stream` -> 外部 `WS /v3/stream`）**：
  - Vue 前端连接 `kapy-backend` 的 `WS /api/stream`（不直接暴露 `KAPY_KALY_API_TOKEN` 给浏览器）；
  - `kapy-backend` 将客户端订阅帧透传到外部 `kaly-gateway` 的 `WS /v3/stream`（使用请求头 `Authorization: Bearer <KAPY_KALY_API_TOKEN>`，满足 **LD-1**）；
  - 不在 `kapy-backend` 重写去重状态机——`after_seq -> replay_event -> replay_end -> live_event + execution_step + ephemeral_delta` 完全由外部 `kaly-gateway` 单点保证。

---

## 3. Kapy 独立轻数据库（SQLModel + Alembic）

如果 Kapy 需要持久化自身配置与前端导航状态，使用**完全独立的数据库**（本地开发可用 SQLite，生产可用独立 PostgreSQL 逻辑库），并严格遵守 **“零双写 Kaly 运行时数据”**（消息正文、执行事件、Checkpoint、Machine 状态全部实时从 Kaly v3 API 读取）：

| 表名（SQLModel） | 核心字段 | 职责 |
| --- | --- | --- |
| `kapy_providers` | `id` PK, `name` UNIQUE, `kind`, `base_url`, `api_key_ref`（`env://...` 或加密值）, `updated_at` | LLM Provider 配置 |
| `kapy_machine_profiles` | `id` PK, `name` UNIQUE, `backend`（开放字符串，直接对齐 OpenSOL `list_backends()`，无硬编码后端枚举）, `ownership_mode`（`managed \| attached`）, `opensol_config_json`, `default_sandbox_spec_json`, `opensol_connection_config_json`, `opensol_process_manager_config_json`, `daemon_dial_json`（`DaemonDialConfig`，不含 Landlock 字段）, `idle_stop_ttl_seconds`, `max_keep_awake_seconds` | 三段正交结构的 OpenSOL `MachineBackendProfile` 模板（见 [../kaly/07-machine-opensol-and-transport.md](../kaly/07-machine-opensol-and-transport.md) §2.1） |
| `kapy_agents` | `id` PK, `name` UNIQUE, `provider_id` FK, `model`, `harness` (`pydantic_ai \| oar`), `machine_profile_id` FK (nullable), `system_prompt`, `tool_policies_json`, `active_snapshot_hash`, `status` | 简洁的 Kapy Agent 定义（创建 Kaly `Thread` 时作为不透明 `profile_id` 传入）；每次编辑重新计算确定性 `active_snapshot_hash`（`sha256`），下次 `wake-admission` 返回新 `config_hash` 与 `runtime_config` 即在 Turn 边界自然生效（**LD-9**） |
| `kapy_channel_bookmarks` | `channel_id` PK, `resource_group_id`, `title`, `created_at`, `updated_at` | 极薄的前端侧边栏索引（仅存 `channel_id`/`resource_group_id` 与标题，**不存任何消息或事件**） |

> 即使未来需要无数据库模式，上述配置同样可由静态 `kapy.yaml` 加载，对外 `/api/*` 与 `/internal/kaly/*` 契约保持不变。

---

## 4. 两类 HTTP 路由边界

### 4.1 面向 Vue 前端的接口（`/api/*`）

- **轻量配置 CRUD**：`/api/providers`、`/api/machine-profiles`、`/api/agents`（编辑 Agent 立即刷新 `active_snapshot_hash`，下一 Turn 生效）；
- **Kaly v3 能力代理**：`/api/resource-groups/*`（含 `/channels` 与 `/threads` 列表）、`/api/channels/*`（仅 `POST /api/channels` 同步记录 `kapy_channel_bookmarks`）、`/api/threads/*`（纯透传）、`/api/switchboard/*`（Switchboard v1 端点/源/收件箱/轮询/撤回透传）、`/api/machines/*`、`WS /api/stream`；
- **简单单租户鉴权**：单枚可选 `KAPY_WEB_TOKEN`（通过 HTTP `Authorization: Bearer` 与 WS 首帧 `{"type": "auth", "token": "..."}` 校验；本机 `127.0.0.1` 开发可关闭）。

### 4.2 面向 `packages/kapy_integration` 的内部回调接口（`/internal/kaly/*`）

仅由 `X-Kapy-Internal-Token` 保护，供配置了 `KALY_INTEGRATION=kapy` 的 `apps/kaly/server` 调用：

| 端点 | 职责 |
| --- | --- |
| `POST /internal/kaly/wake-admission` | 按传入的不透明 `profile_id`（即 `kapy_agents.id`）与 `purpose: wake \| renew` 查询 `kapy_agents` + 关联 `kapy_providers` / `kapy_machine_profiles`；解析 `api_key_ref`（`env://` 或受保护存储）返回 `config_hash`、`runtime_config` 与 15–30 分钟内存短时凭据；若 Agent 已归档/删除返回 `404/403`（驱动 Kaly 触发 `admission_denied`） |
| `POST /internal/kaly/actor-callbacks` *(可选)* | 接收 Kaly 异步 `ExecutionActor` 回调事件（仅在 Kapy 发起外部 Actor 编排时使用） |
