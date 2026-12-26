# Kapy 应用架构总览（`apps/kapy`）

返回全局总览：[../README.md](../README.md) · Kaly 核心运行时：[../kaly/README.md](../kaly/README.md) · Kaly 核心概念：[../kaly/concepts.md](../kaly/concepts.md) · Kaly 接口契约：[../kaly/05-interfaces.md](../kaly/05-interfaces.md)

---

## 1. 定位：独立宿主应用（自有房间与消息存储，外调 Kaly 基层 Agent 服务）

Kapy（`apps/kapy/`）是一个独立的全栈 Web 应用（`FastAPI` 后端 + `Vue 3` 前端），作为 Kaly 独立基层 Agent 服务的参考宿主实现，职责边界完全清晰：

1. **拥有业务层产品数据与多 Agent 协作**：在共享 PostgreSQL 实例的独立逻辑库 `kapy`（由 `SQLModel` + `Alembic` 独立管理，与 `kaly` 逻辑库零跨库 JOIN）中，管理 Provider/模型、OpenSOL `Machine` 档案、Agent 定义，以及 **Room（1:1 与多 Agent 房间）、成员、聊天消息历史与宿主侧路由/防环策略**；
2. **纯外部 HTTP + SSE 驱动 `apps/kaly/server`**：仅通过 Kaly 的 v3 控制面（`/v3/resource-groups/*`、`/v3/threads/*`、`/v3/machines/*`）与标准 SSE 流（`GET /v3/threads/{id}/stream`）调度持久化 Agent 执行与沙盒机器，**零导入 `kaly` / `opensol` 内部代码、零直连 `kaly` 数据库或 Redis**；
3. **零插件包完成双向对接（D9）**：不再需要独立的 `packages/kapy_integration`、`packages/kaly_member` 或 `apps/kapy/daemon`。Kaly 直接通过内置配置项 `KALY_ADMISSION_URL` 与 `KALY_CALLBACK_URL` 调用 Kapy 的两个内部 HTTP 接口（`POST /internal/kaly/wake-admission` 与 `POST /internal/kaly/callbacks`）。

### 1.1 显式边界与非目标（Non-Goals）

| 维度 | Kapy 包含 | 明确排除（Non-Goals） |
| --- | --- | --- |
| **宿主产品能力** | Rooms（1:1 与多 Agent 房间、消息历史、成员与结构化 `@`/目标路由、宿主侧 `max_hops` / 暂停防环）、Agent 实时观测抽屉（SSE `replay_event -> live_event + delta`、忠实轨迹、`steer`/`withdraw`/`cancel`/`compact`/`reset-context`）、Machines 面板（OpenSOL `managed`/`attached` 挂载/`exec`/`files`/`keep-awake`/`fork`/`snapshot`）、Settings（Providers / OpenSOL Machine Profiles / Agents） | 多租户工作空间、复杂 RBAC、OAuth 账号中心、`CallerScope`、KMS 密钥托管 |
| **集成与生态** | 仅保留 `apps/kapy/backend` + `apps/kapy/frontend`；零自定义 Python SPI 包、零独立 Member SDK、零机内 Go daemon | `packages/kapy_integration`、`packages/kaly_member`、`packages/kaly-machine`、`apps/kapy/daemon`、`packages/mcp_gateway`、IM 连接器矩阵 |

---

## 2. `apps/kapy` 与 `apps/kaly` 的双服务协作拓扑

```mermaid
flowchart TB
    subgraph KapyApp["apps/kapy（独立宿主 Web 应用）"]
        FE["apps/kapy/frontend<br/>Vue 3 + Vite + TypeScript SPA<br/>Rooms · Agent Activity · Machines · Settings<br/>(HTTP /api/* + SSE /api/rooms/{id}/stream)"]
        BE["apps/kapy/backend<br/>FastAPI + SQLModel/Alembic (uv + pyrefly)<br/>• 拥有 Rooms / Members / Messages / Agents / Profiles<br/>• 宿主侧路由与防环 -> POST /v3/threads/{id}/inbox<br/>• SSE 聚合转发 GET /v3/threads/{id}/stream<br/>• POST /internal/kaly/wake-admission & /internal/kaly/callbacks"]
        FE <--> BE
    end

    subgraph SharedPG["共享 PostgreSQL 17 实例（两个完全隔离的逻辑库 · 零跨库 JOIN）"]
        KAPYDB[("DB: kapy<br/>kapy_providers · kapy_machine_profiles · kapy_agents<br/>kapy_rooms · kapy_room_members · kapy_room_messages")]
        KALYDB[("DB: kaly (13 Tables)<br/>ResourceGroups · Machines · Snapshots · ThreadMachines<br/>Threads · SwitchboardSources · SwitchboardInbox · ThreadEvents<br/>Checkpoints · ToolEffects · OutboundDeliveries · Tombstones")]
    end

    subgraph KalySvc["apps/kaly/server（独立基层 Agent 服务 · API v3）"]
        GW["kaly-gateway (MODE=gateway)<br/>HTTP /v3/* · SSE GET /v3/threads/{id}/stream<br/>Direct OpenSOL Machine Ops (零 Redis RPC)"]
        WK["kaly-worker (MODE=worker · 零入站端口)<br/>pydantic-ai Loop · Switchboard Scheduler<br/>OutboundCallbackWorker · OpenSOL Runtime · Idle Stopper · GC"]
        VRD[("kaly-redis<br/>仅唤醒通知与 SSE 实时扇出")]

        GW <--> KALYDB
        GW <--> VRD
        WK <--> KALYDB
        WK <--> VRD
    end

    BE <--> KAPYDB
    BE -- "HTTP /v3/* + SSE<br/>Authorization: Bearer KAPY_KALY_API_TOKEN" --> GW
    WK -- "内置 HttpAdmissionProvider & WebhookActorCallbackSink<br/>POST /internal/kaly/{wake-admission,callbacks}" --> BE
```

---

## 3. 部署形态（D10：共用 PG 实例不同逻辑库）

本地与生产编排（[../../compose.yaml](../../compose.yaml)）收束为 6 个核心常驻服务（外加一次性迁移任务）：

| 服务 | 角色 | 关键依赖与说明 |
| --- | --- | --- |
| **`postgres`** | 共享 PostgreSQL 17 实例 | 启动脚本初始化 `kaly` 与 `kapy` 两个独立逻辑数据库（各自独立 Alembic 迁移，严禁跨库访问） |
| **`kaly-redis`** | Redis / Valkey | 仅供 `kaly-gateway` 与 `kaly-worker` 做轻量唤醒通知与 SSE 实时扇出（严禁作 RPC） |
| **`kaly-gateway`** | `apps/kaly/server` (`KALY_MODE=gateway`) | 无状态 HTTP/SSE 网关 + 直连 Tier-1 OpenSOL Machine 后端（无 Redis RPC） |
| **`kaly-worker`** | `apps/kaly/server` (`KALY_MODE=worker`) | 零入站端口；使用内置 `HttpAdmissionProvider`（`KALY_ADMISSION_URL=http://kapy-backend:8001/internal/kaly/wake-admission`）与 `WebhookActorCallbackSink`（`KALY_CALLBACK_URL=http://kapy-backend:8001/internal/kaly/callbacks`） |
| **`kapy-backend`** | `apps/kapy/backend` | 连接 `postgres/kapy` 逻辑库，以纯外部客户端调用 `kaly-gateway` |
| **`kapy-frontend`** | `apps/kapy/frontend` (Nginx) | 静态产物 + `/api/` 反向代理（开启 SSE `proxy_buffering off`） |

---

## 4. 文档导航

| 文档 | 核心内容 |
| --- | --- |
| [01-backend-and-storage.md](./01-backend-and-storage.md) | `apps/kapy/backend` 分层、Room/Message 独立表模型、宿主侧路由与防环、Kaly HTTP/SSE 客户端，以及 `/internal/kaly/{wake-admission,callbacks}` 契约 |
| [02-vue-frontend.md](./02-vue-frontend.md) | `apps/kapy/frontend` Vue 3 架构、产品级视图（Rooms / Agent Activity / Machines / Settings）与原生 SSE 消费状态机 |
