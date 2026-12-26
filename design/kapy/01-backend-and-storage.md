# Kapy 后端设计（`apps/kapy/backend`）：宿主房间存储、Kaly HTTP/SSE 客户端与回调闭环

返回 Kapy 总览：[README.md](./README.md) · 前端设计：[02-vue-frontend.md](./02-vue-frontend.md) · Kaly v3 接口契约：[../kaly/05-interfaces.md](../kaly/05-interfaces.md)

---

## 1. 技术栈与零耦合边界

`apps/kapy/backend/` 使用 **Python + FastAPI + SQLModel + Alembic + `uv` + `pyrefly`**，**严禁导入或安装任何 `kaly.*`、`opensol.*` 模块**，也不再依赖 `kapy_integration` 或 `kaly_member`。Kapy 与 Kaly 之间只有纯粹的 HTTP `/v3/*`、SSE `GET /v3/threads/{id}/stream` 与签名 HTTP Webhook 契约：

```text
apps/kapy/backend/
├── pyproject.toml              # package: kapy-backend (uv_build + pyrefly + ruff)
├── alembic.ini                 # 独立 Alembic 配置（作用于共享 PG 实例上的 kapy 逻辑库）
├── migrations/
├── src/kapy/
│   ├── app.py                  # FastAPI 应用入口与 lifespan（管理 httpx2 client 与 DB engine）
│   ├── config.py               # KapySettings: KAPY_KALY_BASE_URL, KAPY_KALY_API_TOKEN, KAPY_DATABASE_URL, KAPY_INTERNAL_TOKEN, KAPY_CALLBACK_SECRET
│   ├── storage/                # Kapy 逻辑库 SQLModel 模型、Repository 与密钥加密工具
│   ├── rooms/                  # 宿主侧 Room 路由、防环（max_hops / auto_wake_paused）与事件扇出
│   └── api/                    # 1) /api/*（面向 Vue 前端，含 SSE）; 2) /internal/kaly/*（供 Kaly 调用）
└── tests/
```

---

## 2. 外部 Kaly 服务客户端（独立包 `packages/kaly_client`）

Kapy 通过独立的零耦合客户端包 [`packages/kaly_client`](../../../packages/kaly_client/README.md)（仅依赖 `httpx2`）与 Kaly 通信：

- **HTTP 客户端（`KalyHTTPClient`）**：基于共享连接池 `httpx2.AsyncClient(base_url=settings.kaly_base_url)`，每请求携带 `Authorization: Bearer <KAPY_KALY_API_TOKEN>`，封装 Kaly 精简后的 4 组 `/v3/*` 端点：
  - `ResourceGroup`：`create` / `get` / `list_threads` / `list_machines` / `retire`
  - `Thread & Switchboard`：`create` / `get` / `events` / `list_sources` / `bind_source` / `unbind_source` / `enqueue_inbox` / `poll` / `withdraw` / `mount_machine` / `unmount_machine` / `cancel` / `compact` / `reset_context` / `archive`
  - `Machine & Snapshot`：`create`（统一 `source`）/ `get` / `fork` / `exec` / `keep_awake` / `files/{read,write,upload,download}` / `create_snapshot` / `delete_snapshot` / `retire`
  - `Governance`：`list_backends` / `revocations` / `tombstones` / `healthz` / `readyz`
- **SSE 观测客户端（`KalySseClient`）**：通过 `httpx2` 流式请求连接 Kaly `GET /v3/threads/{thread_id}/stream?after_seq=...&include_deltas=true`（透传 `Authorization: Bearer` 与 `Last-Event-ID` 请求头，遵守 **LD-1**），供 `GET /api/rooms/{room_id}/stream` 或 `GET /api/threads/{thread_id}/stream` 向 Vue 前端实时转发 `replay_event` / `live_event` / `delta`（不再使用 WebSocket）。
- **Webhook 验签工具（`verify_webhook_signature` / `parse_and_verify_webhook`）**：校验 Kaly `OutboundCallbackWorker` 下发的 `X-Kaly-Signature: v1=...`、`X-Kaly-Timestamp` 与 `X-Kaly-Event-Id`。

---

## 3. Kapy 逻辑库存储模型（共享 PG 实例上的独立 `kapy` DB，LD-4 / D10）

去除 Kaly 内部的 `Channel` 后，**Kapy 成为产品层 Room 与聊天消息的唯一权威写所有者**；Kaly 仅负责持久化 Agent 执行态（`Thread` / `Switchboard` / `ThreadEvents` / `Checkpoint` / `Machine`），两边零双写业务表、零跨库 SQL JOIN：

| 表名（SQLModel） | 核心字段 | 职责 |
| --- | --- | --- |
| `kapy_providers` | `id` PK, `name` UNIQUE, `kind`, `base_url`, `api_key_ref`（`env://...` 或加密值）, `updated_at` | LLM Provider 配置 |
| `kapy_machine_profiles` | `id` PK, `name` UNIQUE, `backend`（开放 OpenSOL 字符串）, `ownership_mode`（`managed \| attached`）, `opensol_config_json`, `default_sandbox_spec_json`, `opensol_connection_config_json`, `opensol_process_manager_config_json`, `idle_stop_ttl_seconds`, `max_keep_awake_seconds` | 纯 Tier-1 OpenSOL `MachineBackendProfile` 模板（无 `daemon_dial_json`） |
| `kapy_agents` | `id` PK, `name` UNIQUE, `provider_id` FK, `model`, `machine_profile_id` FK (nullable), `system_prompt`, `tool_policies_json`, `mcp_servers_json`, `active_snapshot_hash`, `status` | Kapy Agent 定义（创建 Kaly `Thread` 时作为不透明 `profile_id` 传入；编辑即刷新 `active_snapshot_hash`，下一 Turn 生效） |
| `kapy_rooms` | `room_id` PK, `title`, `resource_group_id`（关联 1 个 Kaly `ResourceGroup`）, `status` (`active \| archived`), `dispatch_policy` (`targeted \| broadcast`), `default_member_id`, `max_hops`, `auto_wake_paused`, `last_seq`, `created_at`, `updated_at` | 宿主侧 1:1 或多 Agent 协作房间，承载房间级路由策略与宿主侧防环开关 |
| `kapy_room_members` | `(room_id, member_id)` PK, `member_kind` (`user \| agent`), `agent_id` FK (nullable), `thread_id` (nullable, Kaly `thread_id`), `display_name`, `auto_wake: bool`, `created_at` | 房间成员表（将人类成员与 Kaly `Thread` 关联到房间，绑定 `source_id = "room:<room_id>"`） |
| `kapy_room_messages` | `message_id` PK, UNIQUE `(room_id, seq)`, UNIQUE `kaly_event_id` (nullable), `sender_kind`, `sender_id`, `sender_name`, `target_member_ids_json`, `reply_to_message_id`, `hop_count`, `body_text`, `attachments_json`, `created_at` | 宿主侧聊天消息主表（支持全文搜索、结构化目标与引用回复；经 `kaly_event_id` 对 Kaly Outbox 回调天然幂等去重） |

---

## 4. 两类 HTTP/SSE 路由边界

### 4.1 面向 Vue 前端的接口（`/api/*`）

- **轻量配置 CRUD**：`/api/providers`、`/api/machine-profiles`（支持 `GET /api/backends` 透传 Kaly OpenSOL 后端发现）、`/api/agents`。
- **宿主 Rooms & 聊天接口**：
  - `POST/GET /api/rooms`、`GET/PATCH /api/rooms/{id}`、`POST /api/rooms/{id}/archive`（调用 Kaly `POST /v3/resource-groups/{rg_id}/retire` 停计费并保留只读历史）、`DELETE /api/rooms/{id}`（调用 Kaly `POST /v3/tombstones` 物理清理）；
  - `POST/DELETE /api/rooms/{id}/members`（向房间添加/移除 Agent，同步在 Kaly 创建/归档 `Thread` 并绑定 `source_id = "room:<id>"`）；
  - `GET /api/rooms/{id}/messages`、`POST /api/rooms/{id}/messages`（写入 `kapy_room_messages` 后按宿主路由策略向目标 `Thread` 调用 `POST /v3/threads/{tid}/inbox`；支持 `priority: "high"` 注入 `steer`）、`POST /api/rooms/{id}/messages/{msg_id}/withdraw`（调用 Kaly `POST /v3/threads/{tid}/withdraw`）；
  - `GET /api/rooms/{id}/stream`（**SSE**）：推送新落库的 `room_message` 事件，并按需聚合转发房间内活跃 `Thread` 的实时 `delta`（`thinking | text`）与执行步骤。
- **Thread 观测与控制接口**：`/api/threads/{id}`、`GET /api/threads/{id}/events`、`GET /api/threads/{id}/stream`（SSE 透传）、`POST /api/threads/{id}/{cancel,compact,reset-context,poll,archive}`、`POST/DELETE /api/threads/{id}/machines`。
- **Machine 直接操作接口**：`/api/rooms/{id}/machines`、`/api/machines/{id}/{exec,keep-awake,fork,snapshots,files/*,retire}`（透传 Kaly Direct Machine API）。
- **简单单租户鉴权**：可选 `KAPY_WEB_TOKEN`（HTTP `Authorization: Bearer` 校验；本机开发可关闭）。

### 4.2 面向 Kaly 内置适配器的内部回调接口（`/internal/kaly/*`）

由共享内部密钥（`X-Kaly-Admission-Token` / `X-Kaly-Signature`）保护，直接对接 Kaly 内置的 `HttpAdmissionProvider` 与 `WebhookActorCallbackSink`（**D9，零独立 `kapy_integration` 包**）：

| 端点 | 触发方（Kaly 内置能力） | 职责 |
| --- | --- | --- |
| `POST /internal/kaly/wake-admission` | `kaly-worker` `HttpAdmissionProvider` | 按传入的不透明 `profile_id`（`kapy_agents.id`）与 `purpose: wake \| renew` 查询 `kapy_agents` + 关联 `kapy_providers` / `kapy_machine_profiles`，解析密钥并返回 `config_hash`、`runtime_config` 与 15–30 分钟内存短时凭据；Agent 已归档/删除时返回 `404/403`（驱动 Kaly `admission_denied`） |
| `POST /internal/kaly/callbacks` | `kaly-worker` `OutboundCallbackWorker` (`WebhookActorCallbackSink`) | 验签 `X-Kaly-Signature`；收到 `reply_committed(source_id="room:<room_id>")` 时按 `X-Kaly-Event-Id` 幂等写入 `kapy_room_messages`、通知前端 SSE，并在 `hop_count < room.max_hops` 且 `not room.auto_wake_paused` 时按宿主路由策略决定是否唤醒同房其他 Agent `Thread`；同时更新房间内活跃状态 |
