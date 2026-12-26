# Kapy 前端设计（`apps/kapy/frontend`）：Vue 3 产品化界面与原生 SSE 流

返回 Kapy 总览：[README.md](./README.md) · 后端设计：[01-backend-and-storage.md](./01-backend-and-storage.md) · Kaly v3 接口契约：[../kaly/05-interfaces.md](../kaly/05-interfaces.md)

---

## 1. 技术栈与设计原则

`apps/kapy/frontend/` 使用 **Vue 3 + TypeScript + Vite**（`vue` 3.5+、`vue-router`、`vite`、`vue-tsc`、`vitest`）。

核心原则：
1. **产品化呈现，不裸露内核细节**：用户围绕 **Rooms（对话/多 Agent 房间）、Agent Activity、Machines、Settings** 操作；Kaly 内部的 `ResourceGroup` 归属、`Switchboard` 底层队列与 `tombstone` 细节由后端自动折叠到房间的“归档/删除”动作中；
2. **单一数据源**：前端仅调用 `apps/kapy/backend` 的 `/api/*` 与标准 SSE 流，浏览器永不接触 `KAPY_KALY_API_TOKEN` 或任何模型/沙盒密钥；
3. **原生 SSE + 方案 2 流式呈现（LD-1 / LD-3）**：使用标准 HTTP `fetch` 流式读取 SSE（携带 `Authorization: Bearer` 头与 `Last-Event-ID` 自动重连），按 `(turn_id, step)` 自然展示实时 `thinking` / `text` 增量与工具调用步骤，无闪烁回滚（零 `reset_draft`），收到已提交的 `room_message` / `reply_committed` 时自然定稿。

---

## 2. 界面视图规划（3 个主视图 + 1 个嵌入式抽屉）

| 视图 | 路由 | 核心能力 |
| --- | --- | --- |
| **1. Rooms（主视图：1:1 与多 Agent 协作房间）** | `/rooms/:roomId?` | - 侧边栏展示 Kapy 自有 `kapy_rooms` 列表、新建房间（选 1 个或多个 Agent，配置 `targeted \| broadcast`）与消息搜索；<br/>- 消息时间线渲染 `kapy_room_messages`（含结构化 `@` 目标标签与引用回复），在 Agent 运行中直接按步骤展示来自 SSE 的实时 `thinking` / `text` 流式内容与折叠工具调用进度；<br/>- 输入区支持指定目标 Agent、引用回复、运行中发消息注入 `steer`（`priority="high"`）、对未消费消息执行 `withdraw`，以及 `cooperative` / `force` 取消；<br/>- 顶部状态栏提供宿主侧“暂停自动互唤醒（`auto_wake_paused`）”开关与房间两阶段终止（**归档**：停止关联 Machine 计费并保留只读聊天记录；**删除**：物理清理） |
| **2. Agent Activity Drawer（嵌入式线程抽屉）** | 嵌于 Room 视图 | - 展示房间内每个 Agent `Thread` 的 4 态状态（`idle \| running \| interrupted \| archived`）、当前配置摘要、挂载的 `Machine` 列表；<br/>- 完整展示 `kaly_thread_events` 忠实执行轨迹（`input_ingested`、`assistant_step` 含 `thinking`、`tool_call`、`tool_result`、`reply_committed`）；<br/>- 提供手动 **`compact`**（压缩上下文）、**`reset-context`**（轻量化摘要重置上下文）与移除成员操作 |
| **3. Machines Panel（OpenSOL 托管/接入机器）** | `/rooms/:roomId/machines` 或抽屉 | - 展示关联 `ResourceGroup` 下的 `Machine`（`managed \| attached`、诚实 4 态 `active \| retired \| destroyed \| detached`、静态 OpenSOL `capabilities`：`sleep_behavior`、`fork_fidelity`、`snapshot_fidelity`、`files` 能力、`awake_until`、`parent_machine_id`、`base_snapshot_id`）；<br/>- 支持同 `namespace` M:N 挂载/卸载（`alias` + `rw \| ro`）；<br/>- 内置 **Direct Exec 控制台** 与 **能力门控文件传输面板**（基于 OpenSOL `Connection.transfer` 上传/下载/读写，不支持时诚实隐藏/置灰）；<br/>- 提供 Layer-1 **`keep-awake`**、活体 **`Fork`**、逻辑 **`Snapshot`**（显式展示 `fidelity`）与单机 **`retire`** |
| **4. Settings（配置页）** | `/settings` | 管理 `kapy` 逻辑库中的 **Providers**、Tier-1 **OpenSOL Machine Profiles**（后端列表直接来自 `GET /api/backends` -> OpenSOL `list_backends()`，不含任何 daemon 配置项）与 **Agents**（含工具策略与 MCP Server 配置） |

---

## 3. 前端 SSE 流消费状态机（`src/api/stream.ts`）

```text
[DISCONNECTED]
   │  fetch GET /api/rooms/:id/stream (Authorization: Bearer, Last-Event-ID: lastSeq)
   ▼
[STREAMING]
   ├─ event: replay_event -> 按 seq 幂等合并历史事件并推进 lastSeq
   ├─ event: replay_end   -> 标记历史追平完成
   ├─ event: live_event   -> 落定新 room_message 或 ThreadEvent、推进 lastSeq、收口对应 step 临时缓冲
   ├─ event: delta        -> 按 (thread_id, turn_id, step, kind) 追加实时 thinking / text 流（不推进 lastSeq，不做撤回）
   └─ event: error / EOF  -> 终态错误（retired / revoked / 401）停止重连；瞬断/going_away 按指数退避携 Last-Event-ID 自动重连
```

---

## 4. 目录结构

```text
apps/kapy/frontend/
├── package.json            # vue 3.5+, vue-router, vite, typescript, vue-tsc, vitest
├── index.html
├── vite.config.ts          # 开发期将 /api 代理到 apps/kapy/backend（禁用 SSE 缓冲）
├── tsconfig.json
└── src/
    ├── main.ts
    ├── App.vue
    ├── router.ts
    ├── api/                # HTTP 封装 + 原生 SSE 客户端（无 WS 复用状态机）
    ├── views/              # RoomsView / MachinesPanel / SettingsView
    └── components/         # MessageTimeline / AgentActivityDrawer / RoomCreateModal / MachineExecConsole / ...
```
