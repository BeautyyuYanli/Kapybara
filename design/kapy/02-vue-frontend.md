# Kapy 前端设计（`apps/kapy/frontend`）：Vue 3 直接呈现 Kaly 核心能力

返回 Kapy 总览：[README.md](./README.md) · 后端设计：[01-backend-and-storage.md](./01-backend-and-storage.md) · Kaly v3 接口协议：[../kaly/05-interfaces.md](../kaly/05-interfaces.md)

---

## 1. 技术栈与设计原则

`apps/kapy/frontend/` 使用 **Vue 3 + TypeScript + Vite**（与仓库既有前端栈一致：`vue` 3.5+、`vue-router`、`vite`、`vue-tsc`、`vitest`）。

核心原则：
1. **零概念扭曲**：界面直接围绕 Kaly 的核心原语组织（`Channel` / `Thread` / `Machine` / `ResourceGroup`），不做冗余的业务概念包装；
2. **单一数据源**：前端仅调用 `apps/kapy/backend` 的 `/api/*` 与 `WS /api/stream`，浏览器永不直接接触 `KAPY_KALY_API_TOKEN` 或任何模型/沙盒密钥；
3. **单 WS 多路复用 + 无损断线恢复**：维护按 `sub_id` 隔离的 `last_seq` 游标，在断线、`1001 going_away` 或 `4008 slow_consumer` 时自动重连并携带 `after_seq` 无损追平（**LD-1**）。

---

## 2. 界面视图规划（4 个 Kaly 核心视图 + 1 个极简设置页）

| 视图 | 路由 | 直接呈现的 Kaly 核心能力 |
| --- | --- | --- |
| **1. Channels（主视图：1:1 与多 Agent 频道）** | `/channels/:channelId?` | - 侧边栏展示 `ResourceGroup` / `Channel` 书签列表、新建入口（支持 `dispatch_policy: targeted \| moderator \| broadcast`，自动附加可写 `user:chat_user` `member`、所选 Agent `Thread` 与规范 `"thread:<id>"` `default_responder`）及按 `target_member` 过滤的全文搜索；<br/>- 消息时间线渲染纯同构消息（含结构化 `to` 标签、引用回复 `reply_to` 预览、`woken_members` 与按 `target_member` 筛选）、经 `stream_id` 或 `msg.reply_to === step.causation_message_id` 关联的可折叠 `execution_step`，以及按 `(stream_id, part_index)` 索引、支持任意成员（`thread` / `bot` / `workflow` / `user`）的流式 `ephemeral_delta` 草稿（`text_delta \| reset \| abort`）；<br/>- 输入区支持结构化 `to` 成员芯片、引用回复 `reply_to` 选择与 Turn 运行中直接向当前 `Channel` 发送消息注入 `steer`（经 `kapy-backend` -> `kaly_member` 提交至 `/v3/member/channels/{id}/messages`），按返回的 `woken_members`（`"thread:<id>"`）+ `message_id` 提供按 `{"message_id": ...}` 撤回（`withdraw`），由 `draft.from.kind === "thread"` 推导 `streamingThreadIds` 并提供 `cooperative` / `force` 取消（`cancel`）；<br/>- `AddMemberModal` 双模式支持：（1）新建 Agent `Thread` 并通过 `channel_memberships` 加入；（2）将同 `namespace` 已有 `thread` / `user` / `bot` / `workflow` 成员挂载入当前频道（非 `user` 的可写 `member \| moderator` 均可配置 `auto_wake`，`user` 或 `observer` 禁用/默认 `false`，**LD-11**） |
| **2. Thread Inspector（右栏 / 抽屉）** | 嵌于 Channel 视图 | - 展示每个 `Thread` 的 4 态状态（`idle \| running \| interrupted \| archived`）、`profile_id`、`last_config_hash`、`harness`（`pydantic_ai \| oar`）、绑定的 `Switchboard v1` `sources` 线路、M:N **`channel_memberships`**（含 `channel_id`、`role`、`auto_wake` 实时切换、`wake_priority` / `ambient_delivery`、`last_consumed_seq` 与不归档 `Thread` 的 `Leave` 解绑按钮）及挂载的 `Machine` 列表；<br/>- 提供手动 **`compact`**、**`rebuild-context`**（丢弃 `Checkpoint` 并从 `kaly_thread_events` 尽力投影重建上下文）、忠实完整轨迹查看（`input_ingested`、`context_injected`、`assistant_step` 含 `thinking` 与中间文本、`tool_call`、`tool_result` 含实际输出、`egress_held`、`reply_committed`、`turn_silent_done`）与单 Thread **`archive`** 操作 |
| **3. Machines Panel（OpenSOL 托管/接入机器）** | `/channels/:channelId/machines` 或抽屉 | - 展示所属 `ResourceGroup` 下的 `Machine`（`ownership_mode: managed \| attached`、诚实四态 `active \| retired \| destroyed \| detached`、由 OpenSOL 单一真相投影的静态 `capabilities`（`sleep_behavior: never \| ephemeral \| hibernate_on_idle`、`fork_fidelity`、`snapshot_fidelity`、`files.supports_list`）、`access_mode`、`awake_until`、`parent_machine_id`、`base_snapshot_id`，遵守 **LD-7** 不展示伪实时休眠开关或跨组许可开关）；<br/>- 支持同 `namespace` M:N 挂载/卸载（`alias` + `rw \| ro` + `is_execution_host`）；<br/>- 内置 **Direct Files 浏览器**（按 `capabilities.files` 动态适配列目录/预览/上传下载）与 **Direct Exec 控制台**；<br/>- 提供 Layer-1 **`keep-awake`**、活体 **`Fork`**、逻辑 **`Snapshot`（不可变分叉点）**（均显式标注 `fidelity`）与单机 **`retire`** |
| **4. ResourceGroup 生命周期与防环控制条** | 顶部工具条 | - 展示与调节 `auto_wake_credits` / `auto_wake_credit_limit` 与独立紧急熔断开关 **`auto_wake_paused`**（**LD-11**）；<br/>- 提供 Stage 2 **`retire`**（销毁所有自有 `managed` `Machine` 停计费、解绑自有 `attached` `Machine`、频道转只读可回放）与 Stage 3 **`tombstone`**（物理清理）操作 |
| **5. Settings（极简配置页）** | `/settings` | 管理 `kapy-backend` 独立库中的 **Providers**、三段正交 **OpenSOL Machine Profiles**（后端列表直接读取 OpenSOL `list_backends()`，零后端枚举硬编码）与 **Agents**（修改 Agent 后自动刷新 `active_snapshot_hash`，在既有频道发起下一 Turn 即可观察 `config_changed` 生效） |

---

## 3. 前端 WebSocket 流状态机（`src/api/stream.ts`）

```text
[DISCONNECTED]
   │  open WS /api/stream
   ▼
[AUTHENTICATING] ── 首帧发送 {"type": "auth", "token": ...}（若启用鉴权）
   │  收到 auth_ok
   ▼
[SUBSCRIBED(sub_id)] ── 发送 subscribe(target=channel:<id>, after_seq=lastSeq, include_execution_steps=true)
   ├─ replay_event    -> 按 seq 幂等合并历史消息并推进 lastSeq
   ├─ replay_end      -> 标记历史追平完成
   ├─ live_event      -> 落定新消息、推进 lastSeq、按 stream_id（回退到 from.kind + from.id）清除对应临时 delta 缓冲
   ├─ execution_step  -> 挂接到对应 turn_id / causation_message_id 的折叠步骤列表
   ├─ ephemeral_delta -> 按 (stream_id, part_index) 更新进行中草稿缓冲（处理 text_delta / reset / abort，不推进 lastSeq）
   └─ error(retired | revoked | cursor_expired) -> 停止该订阅并更新只读/提示态
```

---

## 4. 目录结构

```text
apps/kapy/frontend/
├── package.json            # vue 3.5+, vue-router, vite, typescript, vue-tsc, vitest
├── index.html
├── vite.config.ts          # 开发期将 /api 与 /api/stream 反向代理到 apps/kapy/backend
├── tsconfig.json
└── src/
    ├── main.ts
    ├── App.vue
    ├── api/                # HTTP 封装 + WS /api/stream 游标客户端
    ├── views/              # ChannelsView / MachinesPanel / SettingsView
    └── components/         # MessageTimeline / ExecutionSteps / ThreadInspector / ResourceGroupBar / ChannelCreateModal / AddMemberModal
```
