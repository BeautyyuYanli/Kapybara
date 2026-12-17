# VoltAgent 设计覆写（Overlay）：基于 OpenSOL 统一 Server 侧 `Machine` 概念与分叉模型

> **文档性质**：主文档覆写规范（**Design Overlay** · `Draft`）。本文件记录 VoltAgent Server 侧 `Machine` 概念与 `packages/opensol` 统一对齐的增量设计与变更契约，**尚未合入主文档，也尚未修改现有源码**；经评审确认后再合入对应主文档并分阶段落地重构。  
> **覆写目标主文档**：
> - [../concepts.md](../concepts.md)（§2 `Machine` 定义、§3 所有权边、§4 生命周期）
> - [../04-machine-and-stub.md](../04-machine-and-stub.md)（§1 资源模型、§2 逻辑 `Machine` / `MachineBackend` / `keep_awake` / `Snapshot`）
> - [../05-interfaces.md](../05-interfaces.md)（§1.2 `Machine` API、§4 Agent 工具面）
> - [../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md)（§1 边界、§2 `OpenSolMachineBackend` 与快照、§3 机内守护进程对接）
> - [../../decisions.md](../../decisions.md)（**LD-7**、**LD-12**、**LD-13**）
>
> **上游底座参考**：[packages/opensol/README.md](../../../packages/opensol/README.md) · [packages/opensol/bindings/python/README.md](../../../packages/opensol/bindings/python/README.md) · [packages/voltagent-machine/README.md](../../../packages/voltagent-machine/README.md)

---

## 1. 改造动机与核心原则

### 1.1 核心设计原则

当 VoltAgent 明确以 **`packages/opensol`** 作为唯一基础设施底座时，Server 侧的 `Machine` 抽象必须遵守以下 4 条不变量：

1. **职责正交，绝不重复造底层轮子**：OpenSOL 负责无控制面、无策略的正向基础设施原语（`SandboxManager` / `Connection` / `ProcessManager`）；VoltAgent Server `Machine` 负责构筑其上的**有状态逻辑治理聚合**（归属、挂载、透明休眠、工作空间与衍生、Agent 反向隧道绑定）。
2. **能力单一真相，绝不伪造底层保证**：`Machine` 的静态能力必须实时派生自 OpenSOL 的 `.capabilities()` 与机内守护进程配置；VoltAgent 可以在控制面提供更高层组合操作（例如人工文件分叉），但必须通过显式保真度字段诚实声明底层语义，绝不以文件拷贝冒充内存分叉。
3. **不强行把无生命周期连接塞进沙盒生灭模型**：与 OpenSOL `BackendCapabilities.sandboxes == None` 1:1 对齐，显式区分 `managed`（托管生灭）与 `attached`（接入已有宿主，退组仅解绑不销毁）。
4. **物理存活控制与进程管理严格解耦**：`keep_awake` 归属 Layer 1（物理沙箱存活 / 阻止休眠），与 Layer 3 `ProcessManager` 是否启用完全正交。
5. **面向 OpenSOL 演进开放，以 Capability 驱动行为与 Agent 工具**：VoltAgent Server 不封闭枚举 OpenSOL 后端类型、不按供应商名称写分支；OpenSOL 协议新增能力或内部新增沙箱实现时，控制面运行时与面向 Agent 的动态工具集均按 `.capabilities()` 自动适配。

### 1.2 当前主文档与实现中的 7 处真实割裂（基线诊断）

| # | 现状问题 | 源码 / 文档依据 | 本 Overlay 的收口方案 |
| --- | --- | --- | --- |
| **D1** | **无生命周期后端被硬塞进 `create/destroy`** | `opensol` 声明 `Local`/`SSH` 无 `SandboxManager`；但 `voltagent_machines` 强制同构生灭，导致 `local` 自造目录模拟、`ssh` 接入已有主机语义拧巴 | §3 引入 `ownership_mode: managed \| attached` |
| **D2** | **`Snapshot` 与原生 `fork` 割裂为两套概念** | `04` §1/§2.4 仅有 `tar.zst` 文件打包快照；`opensol` E2B 原生 `sandbox.fork()` 未接入，且活体分叉被迫拆成“打包 -> 创建 -> 删包”三步 | §4 统一为 **Machine 分叉（`Fork`）+ 显式保真度**，将 `Snapshot` 收束为**离线固化分叉点** |
| **D3** | **能力表硬编码漂移 + 术语不统一** | `opensol_backend.py` 硬编码 `_BACKEND_STOP_CAPS` 且未调用 `opensol` `.capabilities()`；文档写 `none \| freeze_memory \| terminate_processes`，代码 `backend.py` 写 `never \| ephemeral \| hibernate_on_idle` | §5 单一真相动态投影 + 统一词表并透出至 `GET /v3/machines/{id}` |
| **D4** | **封闭后端枚举 + 静态 Agent 工具集阻碍 OpenSOL 演进** | `backend.py` 写死 `OpenSolBackendKind` 6 后端枚举、`opensol_backend.py` 多处 `if backend == "e2b"/"docker"/"agent-sandbox"` 分支；`loop/tools.py` 写死 4 个静态 `BUILTIN_MACHINE_TOOLS`，不感知挂载能力与 `ro` 权限，无法随 OpenSOL 协议/适配器演进自动产生或裁剪 Agent 工具 | §6 引入通用 OpenSOL 多态驱动（`from_dict`）+ 声明式 **Capability 驱动动态工具生成引擎** |
| **D5** | **自写双轨 fallback + 未复用 `opensol.AsyncBackend`** | `opensol_backend.py` 维护约 500 行 `docker` CLI / `local` subprocess fallback，且每次 `exec()` 新建 `AsyncBackend` 丢弃连接池与 E2B `envd` 发现缓存；`04` §2.1 的 `acquire/release + MachineLease` 与 `backend.py` 6 方法协议漂移 | §7 强依赖 `opensol` 移除双轨 fallback；恢复 `MachineLease` 与 `AsyncBackend` 池化 |
| **D6** | **配置模型混杂** | `MachineBackendProfile.backend_config` 混装 OpenSOL 参数与 7 个 VoltAgent 私有拨号键，靠 `_VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS` 黑名单剥离 | §7 将 `MachineBackendProfile` 拆分为 `opensol_config` / `process_manager_config` / `daemon_dial` 三段正交结构 |
| **D7** | **远端文件/快照与 `local` Landlock 边界不实** | `worker/machine_rpc.py` 与 `snapshots.py` 在无 daemon 时只支持本机目录；`local` 普通 `exec` 实际未套 Landlock（仅 Go `oar` 套了 Landlock），与 `07` §2.3-2.4 描述不一致 | §2 与 §7.4 如实对齐边界，并在 §9 锁定自托管通道收口路线 |

---

## 2. 统一分层拓扑（OpenSOL × VoltAgent Server × `packages/voltagent-machine`）

```mermaid
flowchart TB
    subgraph CP["VoltAgent Server 控制面 (apps/voltagent/server/src/voltagent/machine)"]
        AGG["Logical Machine Aggregate (PG voltagent_machines)<br/>• ownership_mode: managed | attached<br/>• ResourceGroup 归属 & Thread M:N 挂载<br/>• 透明唤醒 / Idle Stopper / keep_awake (Layer 1 存活)<br/>• 统一 Fork & 离线固化分叉点 (Snapshot)<br/>• 静态能力单一真相投影 (Capabilities)"]
        LEASE["MachineLease & Backend Context Pool<br/>按 (profile_id, credential_fingerprint) 复用 opensol.AsyncBackend"]
        AGG --> LEASE
    end

    subgraph SUB["OpenSOL 基础设施原语层 (packages/opensol · Rust + PyO3 · 零控制面)"]
        L1["Layer 1: SandboxManager / Sandbox<br/>create / inspect / start / stop / delete / native fork"]
        L2["Layer 2: Connection<br/>短命令 exec / shell (stdin & cancellation 能力声明)"]
        L3["Layer 3: ProcessManager (可选、与 keep_awake 正交)<br/>Pueue / Tmux / envd · Process / Output / Terminal"]
    end

    subgraph GUEST["机内 Agent 运行时面 (packages/voltagent-machine · Go 纯库 -> kapy daemon)"]
        TUN["Reverse-H2 反向隧道 & 本地代理<br/>/llm/* · /mcp/* · /artifacts/* · /host/*"]
        FS["os.Root 流式文件面<br/>/v1/files/* (rw | ro)"]
        OAR["OAR Runner 管控 & Linux Landlock<br/>/v1/oar/sessions/*"]
    end

    LEASE -- "Layer 1 生命周期 / 休眠 / 原生 fork" --> L1
    LEASE -- "Layer 2 正向短命令" --> L2
    LEASE -. "Layer 3 可选按需透传" .-> L3
    LEASE -. "机内控制面拨号 (daemon_dial)" .-> GUEST
```

### 2.1 四层边界对照表

| 层级 | 唯一真相 / 职责 | 明确排除 |
| --- | --- | --- |
| **OpenSOL Layer 1 (`SandboxManager`)** | 物理沙盒生灭、状态观测、`start`/`stop`（声明 `preserves_memory`）、原生 `fork` | 不做就绪轮询屏障、不做自动休眠/回收、不用文件拷贝冒充 `fork` |
| **OpenSOL Layer 2 (`Connection`)** | 正向短命令 `exec`/`shell`、显式声明 `stdin` 与 `cancellation` 保证 | 不管理后台任务、不提供文件 API、不建立反向通道 |
| **OpenSOL Layer 3 (`ProcessManager`)** | 可选后台任务 `Process`、`Output`（原始字节）、`Terminal`（渲染画面） | **不与 `keep_awake` 耦合**；本阶段在 Server 侧保持可选/未强制接入，未来按能力无侵入透传 |
| **VoltAgent Server `Machine`** | 逻辑实体归属与 M:N 挂载、透明物理休眠与 `keep_awake`、统一 `Fork` 与离线固化分叉点（`Snapshot`）、能力投影与 `MachineLease` 池化 | 不手写底层容器/SSH 客户端、不维护第二份静态能力表、不自建进程日志库 |
| **`packages/voltagent-machine` (Go lib)** | 供宿主打包为 `kapy daemon` 等可执行体：Reverse-H2 反向通道、`os.Root` `/v1/files/*`、OAR runner + Landlock | 不管理云沙盒生命周期、不含业务路由与静态密钥 |

---

## 3. 概念覆写 1：托管模式分离（`managed` vs `attached`）

> 覆写 [../concepts.md](../concepts.md) §2、`04-machine-and-stub.md` §1–2。

VoltAgent Server `Machine` 新增不可变属性 **`ownership_mode: "managed" | "attached"`**，直接对齐 OpenSOL `BackendCapabilities.sandboxes`：

| 维度 | `ownership_mode = "managed"` | `ownership_mode = "attached"` |
| --- | --- | --- |
| **典型后端** | `docker`、`e2b`、`openshell`、`agent-sandbox`（OpenSOL `sandboxes != None`）；以及由 VoltAgent 托管隔离目录对的 `local` | `ssh`、独立 `envd`/`sandboxd`、或显式绑定到既有容器/宿主机（OpenSOL `sandboxes == None` 或外部预置实例） |
| **创建语义** | 通过 OpenSOL `SandboxManager.create(spec)` 实际创建物理实例（`local` 分配独立隔离目录），轮询就绪并在失败时补偿删除 | 仅校验目标连接可达性与配置合法性，写入无凭据 `machine_ref`，**不创建物理主机** |
| **物理休眠与 `keep_awake`** | 遵循 OpenSOL `stop` 能力：`hibernate_on_idle`（E2B 原生 TTL）或 `ephemeral`（Worker Idle Stopper）；支持有界 `keep_awake` | 固定 `sleep_behavior = "never"`、`supports_keep_awake = false`（外部主机不由 VoltAgent 开关机） |
| **`retire` / 退组行为** | 标记 `retired`，由 Worker GC 调用 `sandbox.delete()`（或清理 `local` 隔离目录）并确认消失后置 `destroyed`，强解绑所有挂载 | **仅解绑所有 `voltagent_thread_machines` 挂载并释放本地句柄**，同步置 `destroyed`（或 `detached`，见 §9.1），**绝不销毁或清空外部宿主机** |
| **单侧消失 (`MachineLostError`)** | `inspect()` 遇 `NotFoundError` / `failed` / `completed` 诚实报 `MachineLostError` | 目标不可达按 `TransportError` / `PermissionError` 报 `MachineUnavailableError`（不误判为已销毁） |

---

## 4. 概念覆写 2：统一 `Fork` 抽象与离线固化分叉点（`Snapshot`）

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §1, §2.1, §2.4、[../05-interfaces.md](../05-interfaces.md) §1.2、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.5。

### 4.1 统一心智模型

`Snapshot` 与 `Fork` 不再作为两套互不关联的机制并列，而是收束为统一的 **Machine 衍生 / 分叉（Forking）模型**：

- **本质**：从已有 Machine 状态衍生出新 Machine 的统一能力；
- **活体即时分叉（Live Fork：`Machine A -> Machine B`）**：一步从现有 `Machine A` 分叉出 `Machine B`；有原生能力则走原生，无原生能力则走人工文件系统分叉（CoW 或 `tar.zst` 流式迁移），无需上层手工中转临时快照。
- **离线固化分叉点（Offline Frozen Fork Point = `Snapshot`）**：将 `Machine A` 的 **`filesystem_only`** 状态冻结并持久化到 `ArtifactStore`（`artifact://...`），使其**脱离源 `Machine A` 的生命周期**，可用于：
  1. 在源 Machine 销毁后长期作为 Agent 启动母本（1:N 批量衍生，`base_snapshot_id` 漂移检测）；
  2. 跨不同后端类型迁移工作区状态（例如从 `local` 固化后在 `docker` / `e2b` 上衍生）。

```text
活体即时分叉 (1:1):
  Machine A ──[fork(fidelity=auto|memory_and_fs|filesystem_only)]──> Machine B
                ├── E2B (OpenSOL sandbox.fork)  => fidelity = "memory_and_fs"
                └── Docker / Local / OpenShell  => fidelity = "filesystem_only" (CoW / tar.zst)

离线固化分叉点 (1:N · 脱离源机生命周期 · 可跨后端):
  Machine A ──[POST /machines/{id}/snapshots]──> Snapshot S (ArtifactStore, filesystem_only)
                                                    └──[create(source=snapshot)]──> Machine B, C, ...
```

### 4.2 保真度诚实契约（`ForkFidelity`）

为了严格守住 OpenSOL “不以文件拷贝冒充内存分叉” 的红线，VoltAgent Server 在能力声明与分叉响应中必须显式区分三种保真度：

| `ForkFidelity` | 底层实现 | 保留内容 | 明确不保留 |
| --- | --- | --- | --- |
| **`memory_and_fs`** | OpenSOL 原生 `Sandbox.fork()`（当前仅 `e2b`） | 完整内存态、运行中进程、`$HOME` 与 `/workspace` 文件系统 | 不包含 Worker 侧内存凭据与已撤销的旧 `TransportTunnel` |
| **`filesystem_only`** | 人工分叉：Local CoW reflink 或 `tar.zst` 归档恢复（严格排除 OAR session 与 tunnel token） | `/workspace`（及托管目录内非敏感文件） | **不保留内存与运行中进程**；不保留 `/var/lib/{voltagent,kapy}/harness-sessions/*` 与 `*/tunnels/*` |
| **`none`** | `attached` 主机或显式禁用分叉的后端 | 无 | 调用 `fork` 返回 `400/501 unsupported` |

**请求参数语义**：
- `POST /v3/machines/{machine_id}/fork` 接受 `fidelity: "auto" | "memory_and_fs" | "filesystem_only"`（默认 `"auto"`）：
  - `"auto"`：优先 `memory_and_fs`（若 OpenSOL `sandbox.fork == True`），否则落到 `filesystem_only`（若支持），并在响应体中**明确回传实际执行的 `actual_fidelity`**；
  - `"memory_and_fs"`：强制要求原生全量分叉；若后端不支持，**直接 fail-closed 返回 `400/501 unsupported`**，绝不静默降级为文件拷贝；
  - `"filesystem_only"`：强制执行干净的文件系统分叉（即使在 E2B 上也只复制工作区文件，不克隆内存进程）。

### 4.3 原生 `memory_and_fs` 分叉的安全与会话卫生护栏

E2B 原生 `sandbox.fork()` 会把源沙盒的内存与磁盘原样复制到子沙盒，因此必须遵守三条护栏：
1. **零静态凭据天然安全**：按 **LD-6**，真实 LLM/MCP/Provider 凭据从未写入 Machine 磁盘或环境，原生分叉不会泄露静态凭据；
2. **隧道隔离**：源沙盒中已落盘的 `0600` `tunnel_token` 仅对应 Worker 内存中源 `machine_id` 的活跃隧道，且随 Turn 结束撤销；`fork(memory_and_fs)` 应在源 Machine **无活跃 OAR Turn 持有隧道**时执行（若存在活跃 OAR 隧道，默认返回 `409 machine_busy` 或要求先等待 Turn 空闲）；
3. **OAR Checkpoint 卫生**：新衍生出的 `Machine B` 拥有全新 `machine_id`；若后续作为某 `Thread` 的 `is_execution_host`，初始化会话目录时须以空状态目录（或独立 `<thread_id>`）启动，不继承源 Machine 上其他 `Thread` 的 `machine_local` Checkpoint。

### 4.4 `CreateMachineRequest` 统一 `source` 表达（向后兼容）

```python
class MachineSourceFromSnapshot(BaseModel):
    kind: Literal["snapshot"] = "snapshot"
    snapshot_ref: str = Field(min_length=1)

class MachineSourceFromMachine(BaseModel):
    kind: Literal["machine"] = "machine"
    machine_id: str = Field(min_length=1)
    fidelity: Literal["auto", "memory_and_fs", "filesystem_only"] = "auto"
```

- `POST /v3/resource-groups/{group_id}/machines` 支持统一 `source` 字段，同时保留顶层 `snapshot_ref` 作为 `{kind: "snapshot", snapshot_ref}` 的向后兼容简写（二者互斥同时传入报 `422`）；
- `POST /v3/machines/{machine_id}/fork` 作为活体分叉的便捷一等入口，语义等价于以 `source = {kind: "machine", machine_id}` 创建新 Machine；
- `POST /v3/machines/{machine_id}/snapshots` 与 `DELETE /v3/snapshots/{snapshot_id}` 保留，用于显式创建/删除**离线固化分叉点**；
- `voltagent_machines` 可选记录 `parent_machine_id: str | None`（事实溯源，非外键级联删除，源机销毁不影响子机）与既有的 `base_snapshot_id: str | None`。

---

## 5. 概念覆写 3：OpenSOL 静态能力单一真相投影与 `keep_awake` 边界

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §2.2–2.3、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.3。

### 5.1 统一 `sleep_behavior` 词表与 `keep_awake` 精确边界

统一采用现有代码词表 **`never | ephemeral | hibernate_on_idle`**（废除旧文档中未落地的 `none | terminate_processes | freeze_memory` 写法），直接由 OpenSOL `SandboxCapabilities.stop` 单一投影：

| OpenSOL `capabilities.sandbox.stop` | VoltAgent `sleep_behavior` | `supports_keep_awake` | 物理存活与休眠机制 |
| --- | --- | --- | --- |
| `None`（`local` / `ssh` / 任意 `attached`） | `never` | `false` | 无物理休眠；`keep_awake` 诚实返回 `supported: false` |
| `{"preserves_memory": true}`（`e2b`） | `hibernate_on_idle` | `true` | 原生内存休眠（`auto_pause`）；`keep_awake` 延长原生超时（OpenSOL Gap **G1** `set_timeout`） |
| `{"preserves_memory": false}`（`docker` / `openshell` / `agent-sandbox`） | `ephemeral` | `true` | Generalized Worker Idle Stopper 调用 `sandbox.stop()`；`keep_awake` 在 `awake_until` 前豁免停止 |

**再次明确 `keep_awake` 边界**：`keep_awake` 是纯粹的 **Layer 1 物理沙箱存活控制**（阻止物理休眠/停机），不以 Layer 3 `ProcessManager` 为前提。

### 5.2 面向 API 与 LLM 的结构化 `MachineCapabilities` 投影

保留“不暴露 `start`/`stop` 按钮、不提供同步物理在线态查询”的透明休眠原则，但在 `GET /v3/machines/{machine_id}`、创建/分叉响应及注入给 LLM 的 mount 描述中，统一透出**不可变静态 `capabilities`**（全部由 OpenSOL `.capabilities()` 与 profile 动态计算，零硬编码副本）：

```json
{
  "ownership_mode": "managed",
  "sleep_behavior": "hibernate_on_idle",
  "supports_keep_awake": true,
  "default_idle_sleep_seconds": 300,
  "max_keep_awake_seconds": 3600,
  "fork_fidelity": "memory_and_fs",
  "supports_offline_snapshot": true,
  "exec": {
    "supports_stdin": true,
    "cancellation": "no_target_termination_guarantee"
  },
  "daemon": {
    "enabled": true,
    "dial_mode": "e2b_port",
    "supports_files": true,
    "supports_reverse_tunnel": true,
    "supports_oar": true
  },
  "processes": {
    "enabled": false
  }
}
```

- 当 `opensol` 升级或 profile 切换（例如 `agent-sandbox` 接入 `sandboxd` 时 `exec.supports_stdin` 自动变为 `false`），投影结果自动随之变化，彻底消除文档/静态表与实际能力漂移；
- 为平滑承接 OpenSOL 协议向前演进，`MachineCapabilities` 额外保留 **`opensol_raw: dict[str, Any]`**（原样透传 OpenSOL `.capabilities()` 中尚未纳入标准切面的新字段，解析时严禁对 OpenSOL 能力字典设置 `extra="forbid"`；对旧版 OpenSOL 缺失的新字段统一 fail-closed 为 `false`/`None`）。

---

## 6. 概念覆写 4：面向 OpenSOL 演进的零硬编码适配与 Capability 驱动的动态 Agent 工具生成

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §3.1、[../05-interfaces.md](../05-interfaces.md) §4、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §1–2。

### 6.1 平滑承接 OpenSOL 内部沙箱接入与协议演进

为了让 `packages/opensol` 独立迭代（新增沙箱供应商、给既有供应商补齐能力、升级能力协议字段）时，VoltAgent Server **无需反复改核心代码**，建立三条解耦契约：

1. **废除封闭后端枚举，改为 OpenSOL 多态配置驱动**：
   - `voltagent_machines.backend_type` 本身已是开放 `TEXT` 列；在 Python 运行时侧废除封闭的 `OpenSolBackendKind = Literal[...]`、`ALL_OPENSOL_BACKENDS`、`_CONFIG_CLASS_NAMES` 与 `_SPEC_CLASS_NAMES` 映射表；
   - 由单一通用 **`OpenSolMachineRuntime`** 通过 OpenSOL 原生多态反序列化接口 **`opensol.BackendConfig.from_dict(opensol_config)`** 和 **`opensol.SandboxSpec.from_dict(sandbox_spec)`** 构造底层对象，并直接读取其 `.capabilities()`；
   - 当 OpenSOL 新增任意新沙箱实现（例如 Firecracker / Modal / Daytona / Fly Machines 等）时，只要升级 `opensol` 包并在宿主 Profile 中提供对应 `opensol_config`/`default_sandbox_spec`，VoltAgent Server **零代码修改即可接入并按真实能力运作**。
2. **所有运行时策略由能力谓词驱动，禁止 `if backend == "<vendor>"` 分支**：
   - 生命周期与休眠策略只读 `capabilities.sandbox`（`stop is None` / `stop["preserves_memory"]` / `fork` / 未来 `set_timeout` 能力位），不再硬编码 `if backend == "e2b"`；
   - 执行与取消策略只读 `capabilities.connection`（`stdin` / `cancellation`）与 `capabilities.processes`（`spawn_modes` / `supported_signals` / `output` / `terminal`）；
   - 机内守护进程拨号尽量收敛到通用模式（`local_uds`、`direct_http` 通用 URL/TLS/Header 模板、`ssh_forward`，以及未来 OpenSOL 若抽象出通用端口暴露能力后的 `opensol_expose`），将厂商特有 URL 拼接下沉到 OpenSOL 上游或宿主 Profile 模板。
3. **能力结构向前兼容（Forward-Compatible Envelope）**：
   - VoltAgent 侧解析 OpenSOL 能力树时采用宽容读取（未知新键透传至 `opensol_raw` 供宿主 UI/诊断消费，缺失键按 fail-closed 降级为不支持），确保 `opensol` minor/protocol 演进不会破坏存量 Worker。

### 6.2 Capability 驱动的动态 Agent 工具生成引擎（Built-in Loop & OAR `/mcp/runtime` 统一）

当前 `apps/voltagent/server/src/voltagent/loop/tools.py` 采用写死的静态工具列表（`BUILTIN_MACHINE_TOOLS`），既不能对 `ro` 挂载或无 `keep_awake` 机器自动隐藏无效工具，也无法在 OpenSOL 协议/沙箱能力扩展后自动把新能力暴露给 Agent。

本 Overlay 将 Machine 侧 Agent 工具面升级为**声明式 Capability 投影引擎**：

#### 1) 三方交集计算与 Turn 边界锁定（契合 LD-9）

在每个 Turn 启动、锁定 `runtime_config` 与 `last_config_hash` 的同一时刻，针对当前 `Thread` 挂载的每台 `Machine` 计算其**有效挂载能力**：

```text
EffectiveMountCaps(mount) =
    machine.capabilities          # 来自 OpenSOL .capabilities() + daemon_dial（单一真相）
  ∩ mount.permissions (rw | ro)   # 挂载读写边界（ro 自动剥离写文件等变更能力）
  ∩ turn.tool_policies            # 宿主/运行时策略（allow | require_approval | deny）
```

**Prompt Cache 与确定性不变量（LD-9）**：动态生成的工具定义集合在 **Turn 边界一次性物化并在整个 Turn 内保持不可变**（涵盖 Turn 内 `steer`、`PendingAction` 审批续行、以及 OAR `/mcp/runtime` 的 `tools/list`），避免 Turn 中途工具列表抖动破坏 LLM Prompt Cache 或导致 `ToolEffect` 校验不一致。

#### 2) 声明式工具投影规则（`CapabilityToolRule`）

每个 Machine 工具都通过一条纯声明式规则注册：`(name, predicate(EffectiveMountCaps) -> bool, build_schema(eligible_mounts) -> ToolSchema)`。核心投影矩阵如下：

| 工具名（OAR 远端挂载自动加 `remote_` 前缀） | 生效条件（至少 1 台挂载满足且策略非 `deny`） | Schema 动态特化规则 |
| --- | --- | --- |
| `machine_exec` | `connection` 可用 | 根据 `exec.supports_stdin` 动态决定是否包含 `stdin` 参数及说明；在 description 中标注 `cancellation` 保证级别 |
| `machine_files_list` / `machine_files_read` | `daemon.supports_files`（或 Tier 1 文件能力）为 `true` | `machine` 枚举仅包含支持文件的挂载别名 |
| `machine_files_write` | 存在 `supports_files == true` **且** `files_mode == "rw"` **且** `mount.permissions == "rw"` 的挂载 | 纯 `ro` 挂载的 Thread **根本不生成写工具**；多挂载时 `machine.enum` 自动剔除所有 `ro` 挂载 |
| `machine_keep_awake` | `supports_keep_awake == true`（即 OpenSOL `stop != None`） | `duration_seconds.maximum` 动态绑定到候选挂载的 `max_keep_awake_seconds`；对纯 `local`/`ssh`/`attached` 挂载自动隐藏 |
| `machine_fork` | `fork_fidelity != "none"` | `fidelity.enum` 动态收敛：仅当存在原生 `memory_and_fs`（如 E2B OpenSOL `sandbox.fork`）挂载时包含 `"memory_and_fs"`，否则仅暴露 `["filesystem_only"]` |
| `machine_capture_snapshot` | `supports_offline_snapshot == true` | description 明确标注其为“冻结离线可复用文件系统分叉点” |
| **OpenSOL Layer 3 动态工具族** *(仅当挂载启用 OpenSOL `ProcessManager` 时自动亮起)* | | |
| `machine_process_{spawn,inspect,wait,list}` | `processes.enabled == true` | `spawn` 的 `pty` / `stdin` 合法组合直接由 OpenSOL `spawn_modes` 动态约束 |
| `machine_process_{signal,kill}` | `processes.supported_signals` 非空或 `kill != None` | `signal` 枚举直接投影自 OpenSOL `supported_signals`（如 `[2, 9, 15]`） |
| `machine_process_input` | `processes.input != None` | Schema 与说明直接携带 OpenSOL `constraints.content`（`bytes`/`utf8_without_nul`）与 `max_bytes` 上限 |
| `machine_process_output_read` | `processes.output.read == true` 或 `tail == true` | 仅在 Pueue 配置日志目录等支持分页输出的后端上自动生成 |
| `machine_terminal_{screen,tail}` | `processes.terminal.screen == true` 或 `tail == true` | 如 `tmux` 挂载自动亮起，`pueue`/`envd` 自动隐藏 |

#### 3) 多挂载 `machine` 参数按工具精准收窄

- **0 挂载**：不生成任何 Machine 工具（除非配置允许按需自动创建默认 Machine）；
- **1 挂载**：直接省略 `machine` 参数（零额外 token，保持 [../04-machine-and-stub.md](../04-machine-and-stub.md) §3.1 零摩擦体验）；
- **2+ 挂载**：每个动态生成的工具，其 `machine` 参数的 JSON Schema `enum` **仅列出满足该工具能力谓词的挂载别名**。
  - 示例：某 `Thread` 同时挂载了 `dev`（E2B, `rw`, 启用 daemon）与 `docs`（SSH `attached`, `ro`），则：
    - `machine_exec` / `machine_files_read`：`machine.enum = ["dev", "docs"]`；
    - `machine_files_write` / `machine_keep_awake` / `machine_fork`：`machine.enum = ["dev"]`（从 Schema 层杜绝 LLM 误调只读或无休眠能力的机器）。

#### 4) 双 Harness 同源与未来协议扩展

- **Built-in Loop** 与 **OAR `/mcp/runtime`** 共用同一个 `project_machine_tools(mounts, policies, harness)` 投影函数（OAR 下宿主自身 `is_execution_host` 使用本地原生工具，其余远端挂载按同一能力引擎生成 `remote_machine_*` MCP 工具）；
- 未来当 OpenSOL 协议新增全新能力面（例如端口转发、原生文件 API、GPU 设备查询等）时，VoltAgent 只需补充对应 `CapabilityToolRule` 即可在所有支持该能力的 OpenSOL 后端上自动生效，同时系统提示词里的挂载能力摘要也会自动同步更新。

---

## 7. 内部运行时覆写：配置三段式、池化 `MachineLease` 与去双轨

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §2.1、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.1–2.2。

### 7.1 `MachineBackendProfile` 三段式正交拆分

彻底废弃 `profile.backend_config` 混装私有键 + `_VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS` 黑名单的做法，将临时内存 Profile 拆为三个与 OpenSOL 1:1 对应的独立结构（并将 `backend` 放开为开放 `str`，不再硬编码 6 后端枚举）：

```python
@dataclass(frozen=True)
class DaemonDialConfig:
    """机内 Go 守护进程（如 kapy daemon）拨号与本地引导配置（与 OpenSOL 完全无关）。"""
    dial_mode: TransportDialMode = "none"
    control_host: str | None = None
    control_port: int = 8780
    control_tls: bool = False
    control_token: str | None = field(default=None, repr=False)
    exposed_endpoint: str | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    forward_bind_host: str = "127.0.0.1"
    forward_local_port: int | None = None
    files_mode: Literal["rw", "ro"] = "rw"
    daemon_binary: str = "voltagent-machine"
    daemon_args: tuple[str, ...] = ()
    oar_sessions_root: str | None = None
    oar_runner_cmd: str = "voltagent-oar-runner"
    oar_landlock: bool = True

@dataclass(frozen=True)
class MachineBackendProfile:
    profile_id: str
    backend: str  # 开放标识符，匹配 opensol BackendConfig.backend 或自定义插件 key
    ownership_mode: Literal["managed", "attached"] = "managed"
    # 1. 纯 OpenSOL BackendConfig 数据（直接交由 opensol.BackendConfig.from_dict() 校验与能力查询）
    opensol_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
    # 2. 纯 OpenSOL SandboxSpec 默认模板（仅 managed 生命周期后端使用，交由 SandboxSpec.from_dict()）
    default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
    # 3. 可选独立 Connection 覆盖（如 SandboxdConfig）与可选 Layer 3 ProcessManager 配置（Pueue/Tmux 等）
    opensol_connection_config: Mapping[str, Any] | None = field(default=None, repr=False)
    opensol_process_manager_config: Mapping[str, Any] | None = field(default=None, repr=False)
    # 4. 可选机内守护进程拨号配置
    daemon_dial: DaemonDialConfig = field(default_factory=DaemonDialConfig)
    # 5. Local 托管目录根路径与休眠策略
    local_root: str | None = None
    idle_stop_ttl_seconds: int = 900
    readiness_timeout_seconds: float = 30.0
    max_keep_awake_seconds: int = 3600
```

### 7.2 `opensol.AsyncBackend` 作用域池化与 `MachineLease` 对齐

- OpenSOL 的 `AsyncBackend` 被设计为跨 `AsyncSandboxManager`、`AsyncConnection`、`AsyncProcessManager` 共享底层客户端与缓存（Docker Engine HTTP 连接池、OpenShell gRPC channel、E2B `envd` 只读发现缓存）。
- Worker 内部按 `(profile_id, credential_fingerprint)` 维护有界 LRU/TTL 的 `opensol.AsyncBackend` 池（当 `AdmissionProvider` 轮换凭据或收到 revocation 时自动驱逐旧条目），**禁止每次 `exec()` 重建 `AsyncBackend`**。
- 同步对齐 [../04-machine-and-stub.md](../04-machine-and-stub.md) §2.1 与 `apps/voltagent/server/src/voltagent/machine/backend.py` 的内部协议：
  - 将操作收口到 `MachineLease`（持有复用的 OpenSOL 连接、`keepalive` 协程、以及懒加载的 `MachineDaemonClient`），使 `exec` / `files` / `fork` / `snapshot`（及可选 Layer 3 `processes`）在同一 Turn 或 Direct RPC 内共享上下文。

### 7.3 移除 `opensol_backend.py` 双轨 Fallback

- `apps/voltagent/server` 生产镜像已内置真实 Rust-backed `opensol` wheel；移除 `opensol_backend.py` 中手写的 `docker` CLI 与 `local` subprocess fallback（约 500 行），单测继续通过依赖注入 `opensol_module` 注入 fake/stub OpenSOL，确保开发、测试与生产只有**一套** OpenSOL 行为路径。

### 7.4 `local` 后端安全边界与远端文件/快照缺口如实对齐

1. **`local` Landlock 边界**：当前只有 Go `packages/voltagent-machine/oar` 子进程受 Linux Landlock 约束，经 OpenSOL `LocalConfig` 执行的普通 `exec` **不受 Landlock 约束**（只受限于隔离 `cwd`/`HOME`）。合入主文档前必须二选一：要么在文档中如实收窄声明，要么通过 §9.1 路线 B 在机内 Go 库补齐带 Landlock 的受控 `/v1/exec`。
2. **远端无 daemon 后端的 `files/*` 与 `Snapshot`**：在未启用 `daemon_dial` 的远端 OpenSOL 后端（如纯 `docker`/`e2b`/`ssh`）上，明确选择：
   - 补齐基于 OpenSOL `Connection.exec` 的有界小文件与流式归档通道（受 `exec.supports_stdin` 能力门控）；
   - 或在 `capabilities.daemon.supports_files` / `supports_offline_snapshot` 中诚实声明 `false`，要求需文件/快照能力的 Profile 启用机内 `kapy daemon`。

---

## 8. API v3 / 数据模型 / 上游与 Kapy 增量影响面

| 模块 | 具体增量 | 兼容性 |
| --- | --- | --- |
| **PG `voltagent_machines`** | 新增 `ownership_mode TEXT NOT NULL DEFAULT 'managed'`（check `managed \| attached`）、`parent_machine_id TEXT NULL` | 纯增量 Alembic migration，存量行默认 `managed` |
| **HTTP `/v3/*` API** | 1. `GET /v3/machines/{id}` 与创建响应增加 `ownership_mode`、`parent_machine_id`、`capabilities`（含 `opensol_raw` 透传）；<br/>2. `POST /v3/resource-groups/{id}/machines` 增加 `ownership_mode` 与统一 `source`（保留 `snapshot_ref` 别名）；<br/>3. 新增 `POST /v3/machines/{id}/fork`（支持 `fidelity`、`target_resource_group_id`、`keep_awake_seconds`） | 100% 向后兼容现有 `/v3/machines/*` 与 `/v3/snapshots/*` |
| **Agent 运行时工具（`05` §4 & `loop/tools.py`）** | 静态工具表升级为 **Turn 边界 Capability 驱动动态投影引擎**（覆盖 Built-in Loop 与 OAR `/mcp/runtime`）：自动按 `capabilities ∩ mount.permissions ∩ tool_policies` 生成/裁剪工具与 `machine` 别名枚举，涵盖 `exec`/`files`/`keep_awake`/`fork`/`snapshot` 及按需亮起的 OpenSOL Layer 3 `process`/`terminal` 工具族 | 增量演进，既有允许策略完全兼容 |
| **`packages/opensol` 上游** | 补齐 Design 07 **G1**（E2B `set_timeout(ttl)` 精确支撑 `keep_awake`）与 **G2**（OpenShell `ExposeService`/`ForwardTcp` 打通机内 daemon 拨号）；保持 `BackendConfig.from_dict` / `SandboxSpec.from_dict` / `.capabilities()` 稳定演进 | 纯增量能力，不改既有契约 |
| **Kapy (`packages/kapy_integration` & `apps/kapy`)** | Machine Profile 适配三段式结构并解除后端类型硬编码；`MachinesPanel.vue` 展示 `ownership_mode` / `capabilities` 徽章并增加“一键 Fork”按钮（区分 `memory_and_fs` 与 `filesystem_only` 提示） | 与 VoltAgent API 增量同步升级 |

---

## 9. 待拍板决策与分阶段实施路径

### 9.1 合入主文档与动工前需确认的 3 个小决策

1. **自托管容器/本机的 `exec` 与无 daemon 远端文件策略**：
   - **路线 A（严守正交）**：所有 `exec` 走 OpenSOL `Connection`；`packages/voltagent-machine` 仅管 `tunnel` / `files` / `oar`；`local` `exec` 文档如实注明仅 OAR 受 Landlock 保护，无 daemon 远端后端的 `files`/`snapshot` 在 `capabilities` 中诚实声明 `false`（或后续按 `Connection.exec` 补齐有界实现）。
   - **路线 B（单机内进程收敛）**：在 `packages/voltagent-machine` 增加受控 `/v1/exec`（复用同一套 Linux Landlock 与进程组隔离），让自托管容器（`local`/`docker`/`k8s`）只需运行唯一一个 `kapy daemon`（同时补齐 `local` `exec` 的 Landlock 隔离与 K8s `sandboxd` 无 `stdin` 短板），第三方云沙盒（E2B / OpenShell / SSH）仍走 OpenSOL 原生 `Connection`。
2. **`attached` Machine 执行 `retire` 后的终态表示**：
   - 推荐保持现有三态 `active | retired | destroyed` 不变，对 `attached` 在 `retire` 时同步解绑全部挂载并直接置 `destroyed`（不触碰外部物理机），避免破坏所有上层状态机枚举。
3. **`POST /v3/machines/{id}/fork` 的目标 `ResourceGroup`**：
   - 默认衍生到源 Machine 所在的同 `ResourceGroup`；是否允许 Host API 显式传同 `namespace` 内的 `target_resource_group_id`（Agent 工具调用始终锁定同组）。

### 9.2 分阶段落地路线

- **Phase 0（文档定稿）**：确认 §9.1 决策后，将本 Overlay 正式合入 `design/voltagent/{concepts,04,05,07}.md` 与 `design/decisions.md`（并归档或移除本 overlay）。
- **Phase 1（零硬编码底座收口）**：重构 `MachineBackendProfile` 三段式结构 + 开放 `backend: str` -> 切换为通用 `OpenSolMachineRuntime`（`BackendConfig.from_dict` / `SandboxSpec.from_dict` + `.capabilities()` 动态投影 + `opensol_raw` 透传）-> 池化 `opensol.AsyncBackend` 与 `MachineLease` -> 移除 `opensol_backend.py` 双轨 fallback。
- **Phase 2（概念与动态工具引擎落地）**：PG migration + `ownership_mode`（`managed` / `attached`）+ 统一 `source` & `POST /v3/machines/{id}/fork`（E2B 原生 `memory_and_fs` + 人工 `filesystem_only` + 离线固化分叉点 `Snapshot`）+ `loop/tools.py` & `/mcp/runtime` Turn 边界 **Capability 驱动动态工具生成引擎**。
- **Phase 3（上游与 Kapy 闭环）**：补齐 OpenSOL G1/G2，同步升级 `packages/kapy_integration` 与 `apps/kapy`（后端解除后端枚举硬编码 + Vue 前端 Fork/动态能力展示）并通过全量 E2E 验证。
