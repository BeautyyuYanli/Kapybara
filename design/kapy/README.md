# Kapy 应用架构总览（`apps/kapy`）

返回全局总览：[../README.md](../README.md) · Kaly 核心运行时：[../kaly/README.md](../kaly/README.md) · Kaly 核心概念：[../kaly/concepts.md](../kaly/concepts.md) · `kapy_integration` SPI 包：[../kaly_kapy_integration/README.md](../kaly_kapy_integration/README.md)

---

## 1. 定位：极简前后端应用，作为外部服务客户端直接呈现 Kaly 核心能力

Kapy（`apps/kapy/`）是一个**独立的前后端 Web 应用**（`FastAPI` 后端 + `Vue 3` 前端），职责极其收束：
1. **管理 Kapy 自身的轻量配置**：Provider/模型、OpenSOL `Machine` 档案、Agent 预设（如果持久化到数据库，使用**完全独立于 Kaly 的数据库**，由 `SQLModel` + `Alembic` 独立管理）；
2. **作为标准外部服务连接 `apps/kaly/server`**：仅通过 Kaly 的 v3 HTTP 控制面（`/v3/*`）、成员面（`/v3/member/*`，经零内核依赖的独立 SDK `packages/kaly_member`）与多路复用 `WS /v3/stream` 驱动并呈现 Kaly 的核心原语，**零导入 `kaly` / `kapy_integration` / `opensol` 内部代码、零直连 Kaly PostgreSQL 或 Redis**；
3. **配合 `packages/kapy_integration` 完成唤醒准入闭环**：向 Kaly 暴露极薄的 `/internal/kaly/wake-admission` 内部接口，使 `apps/kaly/server` 在配置 `KALY_INTEGRATION=kapy` 启动时能动态获取 Kapy 中维护的 Agent 快照与内存短时凭据。

### 1.1 显式边界与非目标（Non-Goals）

| 维度 | Kapy 包含 | 明确排除（Non-Goals） |
| --- | --- | --- |
| **核心能力呈现** | 直接 1:1 呈现 Kaly 原语：`ResourceGroup`、独立 **`Switchboard v1`**（`sources` / `low_max_defer_seconds` / `inbox` / `poll`）、纯同构 `Channel`（1:1 & 多 Agent 结构化 `to` 与引用回复 `reply_to`、`kaly_channel_members` 角色 `member\|moderator\|observer`、`auto_wake` 与 `wake_priority` / `ambient_delivery`）、正交 M:N `Thread`（`steer`/`cancel`/`withdraw`/`compact`/`rebuild-context`、忠实轨迹查看与二元 `allow\|deny` 工具策略）、`Machine`（OpenSOL `managed`/`attached` 挂载/`exec`/`files`/`keep-awake`/`fork`/逻辑 `snapshot`）、`WS /v3/stream` | 不在 Kapy 中二次造一套复杂产品概念，不向 Kapy DB 双写聊天消息正文或执行事件 |
| **用户与鉴权** | 单命名空间（默认 `namespace = "default"`）+ 简单单口令/Token 鉴权（本机开发可无鉴权） | 多租户工作空间、复杂 RBAC、OAuth 账号中心、`CallerScope`、KMS 密钥托管 |
| **生态扩展** | 仅保留 Kapy 自身前后端 | IM 连接器矩阵（Telegram / Slack / Lark）、`packages/mcp_gateway`（已延后，见 [../memos/mcp-gateway-persistent-sessions.md](../memos/mcp-gateway-persistent-sessions.md)）、Temporal、`shellctl` |

---

## 2. `apps/kapy` 与 `apps/kaly` 的双服务协作拓扑

```mermaid
flowchart TB
    subgraph KapyApp["apps/kapy（独立前后端应用 + Machine 可执行体 · 独立 DB）"]
        FE["apps/kapy/frontend<br/>Vue 3 + Vite + TypeScript SPA<br/>4 个 Kaly 原生视图 + 极简配置页"]
        BE["apps/kapy/backend<br/>FastAPI + SQLModel/Alembic (uv + pyrefly)<br/>• /api/* & /api/stream (面向前端)<br/>• kaly_client + packages/kaly_member (纯外部 HTTP /v3/*, /v3/member/* + WS /v3/stream)<br/>• /internal/kaly/* (供 kapy_integration 调用)"]
        KDB[("Kapy 独立数据库（可选）<br/>SQLModel + Alembic<br/>仅存 Providers / MachineProfiles / Agents / Bookmarks<br/>绝不双写 Kaly 消息或事件")]
        KD["apps/kapy/daemon (Go -> kapy 可执行体)<br/>内嵌纯库 packages/kaly-machine<br/>容器与 Machine 内运行 kapy daemon"]

        FE <--> BE
        BE <--> KDB
    end

    subgraph KalyApp["apps/kaly（独立运行时服务 · 独立 PG & Redis · API v3）"]
        GW["apps/kaly/server (KALY_MODE=gateway | all)<br/>FastAPI: /v3/*, /v3/member/* + WS /v3/stream & /v3/member/stream"]
        WK["apps/kaly/server (KALY_MODE=worker | all)<br/>加载 packages/kapy_integration (KALY_INTEGRATION=kapy)<br/>OpenSolMachineRuntime · MemberCallbackWorker"]
        VDB[("Kaly 独立 PostgreSQL<br/>SQLModel + Alembic · 18 张运行时表")]
        VRD[("Kaly 独立 Redis / Valkey")]

        GW <--> VDB
        GW <--> VRD
        WK <--> VDB
        WK <--> VRD
    end

    BE -- "外部服务调用: HTTP /v3/*, /v3/member/* + WS /v3/stream<br/>Authorization: Bearer KAPY_KALY_API_TOKEN" --> GW
    WK -- "SPI 出站 (packages/kapy_integration)<br/>POST /internal/kaly/wake-admission" --> BE
    WK -. "Tier 2 Reverse-H2 (kapy daemon)" .-> KD
```

---

## 3. 独立部署形态

两套服务可以同机编排（本地 1 份 `compose.yaml`），也可以完全分机部署：

| 服务 | 镜像 / 进程 | 专属依赖 |
| --- | --- | --- |
| **Kaly（`apps/kaly/server`）** | FastAPI（`KALY_MODE=all`，生产可拆 `gateway` + `worker`），配置 `KALY_INTEGRATION=kapy` | 独立 Kaly PostgreSQL + 独立 Kaly Redis/Valkey + `packages/opensol` + （Tier 2）由 Kapy 打包的 Go `kapy` 二进制（`KALY_MACHINE_DAEMON_BINARY=/usr/local/bin/kapy`、`KALY_MACHINE_DAEMON_ARGS=daemon`） |
| **`kapy` Machine 守护进程（`apps/kapy/daemon`）** | 静态 Go 二进制 `kapy`（入口 `kapy daemon`，独立镜像 `deploy/docker/kapy-machine.Dockerfile`） | 导入纯库 `packages/kaly-machine`（含 `/v1/capabilities`、`/v1/state`、`/v1/reset-ephemeral` 与可插拔 `files`/`oar`，不含 Landlock 与 `/v1/exec`）；容器与沙盒内运行的是 `kapy` 而非独立 `kaly` 进程 |
| **`kapy-backend`（`apps/kapy/backend`）** | FastAPI | 仅通过 `KAPY_KALY_BASE_URL` + `KAPY_KALY_API_TOKEN` 连接外部 Kaly（API v3）；独立轻数据库（SQLite 或独立 PostgreSQL DB） |
| **`kapy-frontend`（`apps/kapy/frontend`）** | Vue 3 静态产物（开发期 `vite dev` 代理到 `kapy-backend`） | 仅连接 `kapy-backend` |

---

## 4. 文档导航

| 文档 | 核心内容 |
| --- | --- |
| [01-backend-and-storage.md](./01-backend-and-storage.md) | `apps/kapy/backend` FastAPI 分层、外部 `kaly_client`（HTTP `/v3/*` + `WS /v3/stream` 透传）与 `kaly_member` OBO 成员面发信、独立轻数据库（SQLModel + Alembic，零双写 Kaly 消息）以及 `/internal/kaly/wake-admission` 内部契约 |
| [02-vue-frontend.md](./02-vue-frontend.md) | `apps/kapy/frontend` Vue 3 架构、4 个 Kaly 核心能力视图 + 极简配置页、WebSocket `after_seq` 游标与流式状态管理 |
