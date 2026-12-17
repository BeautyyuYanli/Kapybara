# VoltAgent 设计覆写（Overlay）：基于 OpenSOL 统一 Server 侧 `Machine` 概念、分叉模型与演进契约

> **文档性质**：主文档覆写规范（**Design Overlay** · 理想终态方案，**不背负旧版向后兼容包袱**）。本文件定义 VoltAgent Server 侧 `Machine` 概念与 `packages/opensol` 统一对齐的目标架构，**尚未合入主文档，也尚未修改源码**。  
> **覆写目标主文档**：
> - [../concepts.md](../concepts.md)（§2 `Machine` 定义、§3 所有权边、§4 生命周期）
> - [../04-machine-and-stub.md](../04-machine-and-stub.md)（§1 资源模型、§2 逻辑 `Machine` / `MachineLease` / `keep_awake` / 统一 `Fork` & 逻辑 `Snapshot`、§3 挂载与提示）
> - [../05-interfaces.md](../05-interfaces.md)（§1.2 `Machine` API、§4 Agent 工具面）
> - [../06-transport-mcp-and-oar.md](../06-transport-mcp-and-oar.md)（§1–3 移除机内 Linux Landlock 需求，补充机内能力自省与分叉瞬态重置契约）
> - [../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md)（§1 边界、§2 OpenSOL 通用运行时与能力对接、§3 机内守护进程对接与可选模块化；移除旧 §2.5 将快照绑死于 `tar.zst` 文件打包的定义及旧 §2/§3 中的 Landlock 包装需求）
> - [../../decisions.md](../../decisions.md)（**LD-7**、**LD-12**、**LD-13**）
>
> **上游底座参考**：[packages/opensol/README.md](../../../packages/opensol/README.md) · [packages/opensol/crates/core/src/capabilities.rs](../../../packages/opensol/crates/core/src/capabilities.rs) · [packages/voltagent-machine/README.md](../../../packages/voltagent-machine/README.md)

---

## 1. 核心架构原则与现状问题收口

### 1.1 五条设计铁律

1. **职责正交，单一真相**：`packages/opensol` 是唯一正向基础设施操作层（无控制面、无策略、诚实声明能力树）；VoltAgent Server `Machine` 是构筑其上的**有状态逻辑治理聚合**（归属、挂载、透明休眠、统一分叉与逻辑 `Snapshot`、Agent 运行时绑定）；`packages/voltagent-machine`（Go 纯库，宿主打包为 `kapy daemon`）专职机内 Agent 运行时面（Reverse-H2 反向通道、零静态密钥本地代理、OAR runner 控制）。
2. **零供应商硬编码，平滑承接 OpenSOL 演进**：VoltAgent Server 彻底废除封闭后端枚举与 `if backend == "<vendor>"` 分支，完全通过 OpenSOL 多态配置（`from_dict`）与 `.capabilities()` 驱动行为；OpenSOL 新增沙箱实现或演进能力协议时，Server 侧零核心代码改动即可承接。
3. **不强行把无生命周期目标塞进沙盒生灭模型**：与 OpenSOL `BackendCapabilities.sandboxes` 严格对齐，显式区分 `managed`（托管生灭）与 `attached`（接入外部已有宿主，退组仅解绑）。
4. **物理存活控制与进程管理严格正交**：`keep_awake` 属于 Layer 1（阻止物理沙箱休眠/停机），不以 Layer 3 `ProcessManager` 为前提。
5. **工具定义稳定、状态变化走 Prompt 声明**：工具家族由 OpenSOL 能力协议声明式映射，但在活跃会话内**保持发给 LLM 的 `tools` JSON Schema 稳定不变（保护 Prompt Cache）**；挂载增删、权限变化或机器能力变化时，通过 Turn Prompt 注入结构化状态变化声明通知 LLM，并在执行期做 fail-closed 能力校验。

### 1.2 相对当前代码的彻底清理项（无兼容包袱）

- **删除** `OpenSolBackendKind` 封闭 6 后端 `Literal`、`ALL_OPENSOL_BACKENDS`、`_CONFIG_CLASS_NAMES`、`_SPEC_CLASS_NAMES`、`_BACKEND_STOP_CAPS`、`_VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS`。
- **删除** `opensol_backend.py` 内手写的 `docker` CLI 与 `local` subprocess 双轨 fallback（生产与常规运行强依赖 `opensol`，单测通过依赖注入 fake `opensol`）。
- **移除**把 `Snapshot` 绑定为“基于文件系统 `tar.zst` 打包”的实现耦合定义与顶层 `CreateMachineRequest.snapshot_ref` 散装字段：保留纯逻辑的 **`Snapshot`（不可变分叉点）** 与统一 `source`（`None | machine | snapshot`），具体实现机制交由底层后端按能力承接。
- **废除** `04`/`07` 旧文档中的 `sleep_behavior: none | terminate_processes | freeze_memory`，统一为 `never | ephemeral | hibernate_on_idle`。
- **废除** 每次 `exec()` 新建 `opensol.AsyncBackend` 的无池化写法，统一收口到池化 `AsyncBackend` + `MachineLease`。
- **删除** 全部 Linux Landlock 需求与实现（含 `packages/voltagent-machine/oar/landlock*.go`、`--oar-landlock` / `*_OAR_LANDLOCK`、`Config.OARLandlock`、`oar.Config.EnableLandlock`、`CreateSessionResponse.Landlock`、`DaemonDialConfig.oar_landlock` 以及旧文档中用 Landlock 包装 `local` 后端的设计）——Landlock 本质上是独立的 OS 级沙盒实现，不属于 OpenSOL `LocalConfig` 或机内控制库 `packages/voltagent-machine` 的职责。
- **删除** `packages/voltagent-machine` 中把 `FilesRoot` / `OARSessionsRoot` 绑死为全局必选的强制校验，以及 `oar/manager.go` 硬编码的 `controlTokenEnvVar`。

---

## 2. 统一分层拓扑

```mermaid
flowchart TB
    subgraph CP["VoltAgent Server 控制面 (apps/voltagent/server/src/voltagent/machine)"]
        AGG["Logical Machine Aggregate (PG voltagent_machines)<br/>• ownership_mode: managed | attached<br/>• ResourceGroup 归属 & Thread M:N 挂载<br/>• 透明唤醒 / Idle Stopper / keep_awake (Layer 1 存活)<br/>• 统一 Fork 体系 (Live Fork + 逻辑 Snapshot 不可变分叉点)<br/>• 静态能力单一真相投影 (Capabilities)"]
        LEASE["MachineLease & Backend Context Pool<br/>按 (profile_id, credential_fingerprint) 复用 opensol.AsyncBackend"]
        PROMPT["Capability Tool Catalog + Turn Prompt State Projector<br/>稳定 tools 定义 + 变更时向 Prompt 注入挂载/能力状态增量"]
        AGG --> LEASE
        AGG --> PROMPT
    end

    subgraph SUB["OpenSOL 基础设施原语层 (packages/opensol · Rust + PyO3 · 严格三层 · 零控制面)"]
        L1["Layer 1: SandboxManager / Sandbox<br/>create / inspect / start / stop / delete / fork / [O1] set_timeout / [O2] expose_port"]
        L2["Layer 2: Connection<br/>短命令 exec / shell ([O4] max_output_bytes) + 能力门控 transfer (file / archive stream)"]
        L3["Layer 3: ProcessManager (按能力可选)<br/>Pueue / Tmux / envd · Process / Output / Terminal"]
    end

    subgraph GUEST["机内 Agent 运行时面 (packages/voltagent-machine · Go 纯库 -> kapy daemon)"]
        CTRL["控制面元端点 (Bearer)<br/>/v1/capabilities · /v1/state · /v1/reset-ephemeral"]
        TUN["Reverse-H2 反向隧道 & 本地代理<br/>/v1/tunnels/* · /llm/* · /mcp/* · /artifacts/* · /host/*"]
        FS["[可选] os.Root 交互式流式文件面<br/>/v1/files/* (list / read / write / upload / download)"]
        OAR["[可选] OAR Runner 管控 & 进程组隔离<br/>/v1/oar/sessions/*"]
    end

    LEASE -- "Layer 1/2/3 正向原语" --> SUB
    LEASE -. "机内控制面拨号 (daemon_dial / O2)" .-> GUEST
```

**明确不做的事**：`packages/voltagent-machine`（`kapy daemon`）**不重复实现 `exec` 或 `ProcessManager`**；所有正向命令执行、长进程与沙盒生命周期统一归属 OpenSOL，避免容器内出现双轨执行引擎。

### 2.1 文件传输分层：`ArtifactStore` 对象总线 × OpenSOL `Connection` 传输 × `kapy daemon` 文件面

三者不是替代关系，而是“对象总线”与“沙盒最后一公里管道”的上下游协作：

| 场景 | 主载体 | 最后一公里通路（按优先级与能力自动路由） |
| --- | --- | --- |
| **跨 Machine 传文件 / Agent 附件 / 大文件传输** | **统一走 `ArtifactStore`**（只传递不可变 `artifact://` 引用，不经 PG/Redis） | 1. **优先（大文件 / 启用 `kapy daemon` 或沙盒可直连存储）**：沙盒内直连预签名 URL，或经 `kapy daemon` Reverse-H2 `/artifacts/*` 零缓冲流式直传（不占 Worker 内存）；<br/>2. **纯 OpenSOL 断网/无 daemon 沙盒**：Worker 直接流式桥接 **`OpenSOL Connection.{download,upload}_file` / `{export,import}_archive` <-> `ArtifactStore`** |
| **前端 / API 交互式文件浏览与编辑（`files/{list,read,write,upload,download}`）** | 实时工作区操作（不落 `ArtifactStore`） | 1. **启用 `kapy daemon`**：走 `/v1/files/*`（完整 `list`/`read`/`write`/`upload`/`download` + `os.Root` 路径边界防逃逸）；<br/>2. **无 `kapy daemon`**：若 OpenSOL `Connection` 声明支持 `transfer.file`，则按能力提供单文件读写/上传下载，并在 `capabilities.files.supports_list` 中诚实声明 `false` |

---

## 3. 概念覆写 1：托管模式分离（`managed` vs `attached`）与诚实四态

> 覆写 [../concepts.md](../concepts.md) §2–4、[../04-machine-and-stub.md](../04-machine-and-stub.md) §1–2。

`voltagent_machines` 新增不可变属性 **`ownership_mode: "managed" | "attached"`**，并采用诚实四态 **`status: "active" | "retired" | "destroyed" | "detached"`**：

| 维度 | `ownership_mode = "managed"` | `ownership_mode = "attached"` |
| --- | --- | --- |
| **对应 OpenSOL 能力** | `BackendCapabilities.sandboxes != None`（如 `docker`、`e2b`、`openshell`、`agent-sandbox`）或 VoltAgent 托管隔离目录的 `local` | `BackendCapabilities.sandboxes == None`（`ssh`、独立 `envd`/`sandboxd`）或显式接入既有外部容器/宿主机 |
| **状态流转** | `active -> retired -> destroyed`（Worker GC 异步物理删除并确认 `NotFound`） | `active -> detached`（`retire` 时同步解绑所有挂载并释放句柄，**绝不销毁外部宿主机**） |
| **创建语义** | 调用 `SandboxManager.create(spec)`（`local` 创建隔离目录），轮询就绪并在失败时补偿删除 | 校验配置与连接可达性，写入无凭据 `machine_ref`，不创建物理主机 |
| **休眠与 `keep_awake`** | 依 `SandboxCapabilities.stop` 自动判定 `hibernate_on_idle` / `ephemeral` / `never`；可休眠后端支持有界 `keep_awake` | 固定 `sleep_behavior = "never"`、`supports_keep_awake = false` |
| **故障映射** | `NotFoundError` / `failed` / `completed` -> `MachineLostError` | 网络/认证失败 -> `MachineUnavailableError`（不误报为已销毁） |

---

## 4. 概念覆写 2：统一 `Fork` 体系与纯逻辑 `Snapshot`（去文件系统实现耦合）

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §1, §2.1, §2.4、[../05-interfaces.md](../05-interfaces.md) §1.2、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.5。

### 4.1 概念澄清：`Snapshot` 是从 `Machine` fork 出来的不可变逻辑点

原设计把 `Snapshot` 写死为“基于文件系统的 `tar.zst` 归档包”，这是把**底层退化实现方式**当成了**概念定义**。在 VoltAgent 概念层，**不再讨论 `Snapshot` 的物理实现**——它与 `Fork` 属于同一套逻辑衍生体系的两种形态：

- **活体分叉（Live `Fork`：`Machine A -> Machine B`）**：直接从可变 `Machine A` 衍生出一台新的可变 `Machine B`；
- **逻辑快照（Logical `Snapshot`：`Machine A -> Snapshot S -> 0..N Machine`）**：从 `Machine A` **fork 出来的一个不可变逻辑点**，脱离源 `Machine A` 的生命周期存在，可用于 1:N 反复衍生新 `Machine`（作为模板基线或检查点回退）。

```text
统一逻辑衍生图 (Implementation-Agnostic):
  Machine A ──[fork]──────────────────────> Machine B (可变实例, parent_machine_id = A)
  Machine A ──[snapshot (不可变分叉点)]──> Snapshot S (不可变逻辑点, 脱离 A 生命周期)
                                              └──[create / fork]──> Machine C, D, ... (base_snapshot_id = S)
```

底层究竟由云沙盒原生分叉/原生不可变模板实现，还是在缺乏原生能力的后端上退化为 CoW / 文件系统打包实现，**属于具体后端实现层细节，不进入 VoltAgent 的 `Snapshot` 概念定义**。

### 4.2 保真度诚实契约（`ForkFidelity`）

遵循 OpenSOL 诚实契约，概念层不绑定实现方式，但通过能力与响应中的 `ForkFidelity` 诚实声明衍生前后保留的状态语义（同样适用于活体 `Fork` 与 `Snapshot`）：

| `ForkFidelity` | 逻辑状态保留契约 | 明确不保留 |
| --- | --- | --- |
| **`memory_and_fs`** | 保留完整运行态内存、进程与磁盘状态（例如具备原生全量能力的后端） | Worker 侧临时内存凭据与已撤销的旧 `TransportTunnel` |
| **`filesystem_only`** | 仅保留工作区磁盘状态（不保留内存与运行中进程） | 内存态、运行中进程、以及 OAR 私有会话目录与 tunnel token |
| **`none`** | 不支持衍生（如 `attached` 外部主机） | 调用返回 `400 unsupported` |

- `POST /v3/machines/{machine_id}/fork` 与 `POST /v3/machines/{machine_id}/snapshots` 均接受可选 `fidelity: "auto" | "memory_and_fs" | "filesystem_only"`（默认 `"auto"`）：
  - `"auto"`：按后端最优能力执行，并在响应中**明示 `actual_fidelity`**；
  - 显式指定后端不支持的保真度时**直接 fail-closed 报错 `unsupported`**，绝不静默降级。

### 4.3 统一创建源与安全护栏

- `CreateMachineRequest` 统一采用单一结构化 `source` 字段（移除旧散装 `snapshot_ref`）：
  ```python
  MachineSource = (
      {"kind": "machine", "machine_id": str, "fidelity": "auto" | "memory_and_fs" | "filesystem_only"}
      | {"kind": "snapshot", "snapshot_id": str}
      | None  # 空白初始环境
  )
  ```
- `POST /v3/machines/{machine_id}/fork` 为活体分叉一等入口，默认在同 `ResourceGroup` 衍生；Host 控制面 API 允许指定同 `namespace` 内的 `target_resource_group_id`（Agent 工具调用始终锁定同 `ResourceGroup`）；
- `POST /v3/machines/{machine_id}/snapshots` 与 `DELETE /v3/snapshots/{snapshot_id}` 创建/删除不可变逻辑分叉点（`Snapshot`）；
- `voltagent_machines` 分别记录事实溯源字段 `parent_machine_id: str | None` 与 `base_snapshot_id: str | None`（均非级联外键，源机销毁不影响衍生机）；
- **全量状态分叉卫生护栏**：当以 `memory_and_fs` 执行 `fork` 或创建 `Snapshot` 时，若源 Machine 存在活跃 OAR Turn 持有 `TransportTunnel`，默认返回 `409 machine_busy`；衍生出的新 Machine 首次运行 OAR 时必须以空会话目录启动，禁止继承源机其他 `Thread` 的 `machine_local` Checkpoint。

---

## 5. 概念覆写 3：OpenSOL 单一真相能力投影与 `keep_awake` 边界

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §2.2–2.3、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.3。

### 5.1 统一 `sleep_behavior` 与 `keep_awake`（Layer 1 物理存活）

`sleep_behavior` 统一由 OpenSOL `SandboxCapabilities.stop` 直接投影，彻底删除手工静态表：

| OpenSOL `capabilities.sandbox.stop` | `sleep_behavior` | `supports_keep_awake` | 物理存活与休眠机制 |
| --- | --- | --- | --- |
| `None`（含全部 `attached`） | `never` | `false` | 无物理休眠；`keep_awake` 诚实返回 `supported: false` |
| `{"preserves_memory": true}` | `hibernate_on_idle` | `true` | 原生内存休眠；`keep_awake` 调用原生 `set_timeout`（§8 **O1**） |
| `{"preserves_memory": false}` | `ephemeral` | `true` | Generalized Worker Idle Stopper 调用 `sandbox.stop()`；`keep_awake` 在 `awake_until` 前豁免停机 |

`keep_awake` 严格定义在 **Layer 1 物理沙箱存活 / 休眠控制**，与是否启用 Layer 3 `ProcessManager` 无关。

### 5.2 面向 API 与 Prompt 的规范化 `MachineCapabilities`

在保持“隐藏 `start`/`stop`、不暴露同步实时物理在线态”的前提下，在 `GET /v3/machines/{machine_id}` 与创建/分叉响应中统一透出不可变静态 `capabilities`（含向前兼容的 `opensol_raw` 透传）：

```json
{
  "ownership_mode": "managed",
  "sleep_behavior": "hibernate_on_idle",
  "supports_keep_awake": true,
  "default_idle_sleep_seconds": 300,
  "max_keep_awake_seconds": 3600,
  "fork_fidelity": "memory_and_fs",
  "snapshot_fidelity": "memory_and_fs",
  "exec": {
    "supports_stdin": true,
    "cancellation": "no_target_termination_guarantee"
  },
  "files": {
    "enabled": true,
    "mode": "rw",
    "supports_list": true,
    "via": "machine_daemon"
  },
  "processes": {
    "enabled": false
  },
  "daemon": {
    "enabled": true,
    "supports_reverse_tunnel": true,
    "supports_oar": true
  },
  "opensol_raw": {}
}
```

解析 OpenSOL 能力树时**严禁 `extra="forbid"`**：新版 OpenSOL 新增字段自动落入 `opensol_raw` 供上层 UI/诊断消费，旧版缺失字段统一 fail-closed 为 `false`/`None`。

---

## 6. 概念覆写 4：零硬编码 OpenSOL 演进适配 + 稳定工具定义与 Prompt 状态声明

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §3.1、[../05-interfaces.md](../05-interfaces.md) §4、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §1–2。

### 6.1 通用 `OpenSolMachineRuntime`（承接 OpenSOL 后端与协议演进）

- **单一通用运行时**：废除按厂商拆分的硬编码类表，由单一 `OpenSolMachineRuntime` 通过 OpenSOL 多态入口 **`opensol.BackendConfig.from_dict()`** + **`opensol.SandboxSpec.from_dict()`** 驱动全部 OpenSOL 后端（配合 `voltagent_machines.backend_type: TEXT` 与 §8 **O3** `opensol.list_backends()`）。
- **全谓词驱动**：生命周期、休眠、保活、分叉、执行取消、可选进程管理全部由 `.capabilities()` 谓词驱动，零 `if backend == "e2b"` / `"docker"` / `"agent-sandbox"` 分支。
- **三段正交配置 + 池化 `MachineLease`**：
  ```python
  @dataclass(frozen=True)
  class DaemonDialConfig:
      """机内 Go 守护进程（如 kapy daemon）拨号与本地引导配置（与 OpenSOL 正交）。"""
      mode: Literal["none", "local_uds", "direct_http", "opensol_expose", "ssh_forward"] = "none"
      endpoint_template: str | None = None      # 如 http://{host}:{port} 或直接 URL
      port: int = 8780
      control_token: str | None = field(default=None, repr=False)
      extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
      files_mode: Literal["rw", "ro"] = "rw"
      daemon_binary: str = "voltagent-machine"
      daemon_args: tuple[str, ...] = ()
      oar_sessions_root: str | None = None
      oar_runner_cmd: str = "voltagent-oar-runner"

  @dataclass(frozen=True)
  class MachineBackendProfile:
      profile_id: str
      backend: str                              # 开放字符串，与 opensol BackendConfig.backend 对齐
      ownership_mode: Literal["managed", "attached"] = "managed"
      opensol_config: Mapping[str, Any] = field(default_factory=dict, repr=False)
      default_sandbox_spec: Mapping[str, Any] = field(default_factory=dict, repr=False)
      opensol_connection_config: Mapping[str, Any] | None = field(default=None, repr=False)
      opensol_process_manager_config: Mapping[str, Any] | None = field(default=None, repr=False)
      daemon_dial: DaemonDialConfig = field(default_factory=DaemonDialConfig)
      local_root: str | None = None
      idle_stop_ttl_seconds: int = 900
      readiness_timeout_seconds: float = 30.0
      max_keep_awake_seconds: int = 3600
  ```
- Worker 按 `(profile_id, credential_fingerprint)` 池化复用 `opensol.AsyncBackend`（共享 Docker Engine 客户端、OpenShell gRPC channel、E2B `envd` 只读发现缓存），由 `MachineLease` 持有连接上下文与 in-memory keepalive，凭据轮换或收到 `revocations` 时立即驱逐。

### 6.2 面向 Agent 的工具目录与 Prompt 状态声明机制（保护 Prompt Cache）

**核心原则**：**工具家族按 OpenSOL 能力协议声明式映射，但不对 LLM 动态篡改 `tools` JSON Schema；挂载与能力的状态变化一律通过 Prompt 状态增量向 LLM 表明。**

#### 1) 稳定的规范工具目录（由 OpenSOL 能力协议声明式派生，会话内冻结）

- VoltAgent 维护一份按 OpenSOL 能力切面组织的声明式工具目录（覆盖 Built-in Loop 与 OAR `/mcp/runtime`）：
  - **执行面（OpenSOL Layer 2）**：`machine_exec`（`remote_machine_exec`）
  - **工作空间文件面（`kapy daemon` `/v1/files/*` 或 OpenSOL `Connection` `transfer`）**：`machine_files_{list,read,write}`
  - **物理存活与衍生面（OpenSOL Layer 1）**：`machine_keep_awake`、`machine_fork`、`machine_snapshot`
  - **后台进程与终端面（OpenSOL Layer 3，按协议能力注册）**：`machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}`、`machine_terminal_{screen,tail}`
- 当 OpenSOL 协议演进新增能力切面（例如 Layer 3 或未来的端口暴露等）时，VoltAgent 只需在能力注册表新增对应能力族的规范工具定义，即可自动对接所有声明该能力的 OpenSOL 后端，无需按厂商逐个适配。
- **关键稳定性约束**：对一个活跃的 `Thread` / `Checkpoint` 会话，发给 LLM 的 `tools` 定义列表在会话初始配置（由 `runtime_config.tool_policies` 与已启用的能力族决定）确定后**保持冻结稳定**——**不会**因为挂载增减、某台 Machine 改了 `rw`/`ro`、新增了一台不支持 `fork` 的 SSH 机器、或某台 Machine 被 `retire`/`lost` 而动态增删工具定义或重写参数 `enum`，从而：
  1. 最大化 Anthropic / OpenAI / Gemini 的 **KV Prompt Cache 命中率**（`system + tools` 前缀保持字节级稳定）；
  2. 避免历史消息中已调用过的工具名在后续 Turn 的 `tools` 列表里“消失”导致部分模型 API 报错或注意力漂移。

#### 2) 运行时挂载与能力状态变化 -> Prompt 增量声明

VoltAgent 为每个 `Thread` 在 Checkpoint 元数据中记录上次注入给 LLM 的 **`last_machine_state_digest`**（对当前全部挂载的 `(machine_id, alias, is_default, permissions, ownership_mode, status, capabilities)` 做规范化摘要）：

- **首次进入有挂载的 Turn**，或 **检测到摘要发生变化**（例如新挂载/卸载了 Machine、修改了 `rw|ro`、`Machine` 被 `retire`/`detached`/`lost`、或分叉出新 Machine 并挂载进来）时，在当前 Turn 输入上下文中追加一段精简的结构化状态变化块（不改写 system prompt 前缀，也不改写 `tools` JSON）：

```xml
<machine_state_update reason="mount_changed">
Current mounted machines:
- alias="dev" (default, rw, managed): sleep=hibernate_on_idle, keep_awake(max=3600s), fork=memory_and_fs, snapshot=memory_and_fs, exec(stdin=true), files=rw, processes=disabled
- alias="docs" (ro, attached): sleep=never, keep_awake=unsupported, fork=none, snapshot=none, exec(stdin=true), files=ro, processes=disabled
Removed since last turn:
- alias="tmp-gpu" (retired)
</machine_state_update>
```

- **未发生变化时零注入**（不重复占用 token）。
- **执行期 Fail-Closed 兜底**：即便 LLM 忽略 Prompt 声明、对 `ro` 或无对应能力的 Machine 发起了调用，Runtime 执行层仍按 `machine.capabilities ∩ mount.permissions ∩ tool_policies` 严格拦截，返回清晰的机器可读能力错误（如 `capability_unsupported: fork(memory_and_fs) is not supported on alias="docs" (fork_fidelity=none)`），由 LLM 自行决策，不伪造结果。

---

## 7. 机内 `packages/voltagent-machine`（Go 库）联动变更

> 覆写 [../06-transport-mcp-and-oar.md](../06-transport-mcp-and-oar.md) §1–3、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §3。

在统一架构中，`packages/voltagent-machine`（纯 Go 可组合库，由 Kapy 等宿主产品打包进 `kapy daemon` 等品牌可执行文件）的职责收束为纯粹的**机内 Agent 运行时面**（Reverse-H2 反向隧道与本地反代 + 可选交互式 `os.Root` 文件面 + 可选 OAR runner 进程管控），联动改造如下：

### 7.1 新增（Add）

1. **机内静态能力自省端点：`GET /v1/capabilities`（Bearer 鉴权）**
   - 现状仅提供无鉴权 `GET /healthz`（固定返回 `{"status":"ok"}`），Worker 连上远端容器内的 `kapy daemon` 后只能凭静态 Profile 猜测启用的模块与 `rw`/`ro` 权限。
   - 新增 `GET /v1/capabilities`，让 Server 侧 `MachineCapabilities`（§5.2）在机内段也保持**单一真相投影**（不含任何 Landlock 字段）：
     ```json
     {
       "app_name": "kapy daemon",
       "tunnel": { "enabled": true, "proxy_uds_enabled": true },
       "files": { "enabled": true, "mode": "rw" },
       "oar": { "enabled": true },
       "extra_capabilities": {}
     }
     ```
   - `machine.Config` 新增可选 `ExtraCapabilities map[string]any`（与现有 `ExtraControlRoutes` 对称），供宿主二进制透出扩展能力元数据。

2. **面向 `memory_and_fs` 原生分叉的活跃态检查与瞬态重置：`GET /v1/state` + `POST /v1/reset-ephemeral`（Bearer 鉴权）**
   - **背景**：当后端执行 `memory_and_fs` 原生 `fork`（如 E2B）时，容器内 PID 1 的 `kapy daemon` 会连同内存一并克隆进子沙盒，导致子机内存中残留父机的 `byTokenHash` 隧道表、断连重连宽限计时器及克隆出的 OAR 子进程。
   - **`GET /v1/state`**：返回轻量只读活跃计数（`{"active_tunnels": N, "active_oar_sessions": M}`），供 Worker 在分叉或创建 `memory_and_fs` `Snapshot` 前执行 §4.3 卫生护栏（非零时默认返回 `409 machine_busy`）。
   - **`POST /v1/reset-ephemeral`**：由 Worker 在首次接管 `memory_and_fs` 衍生出的新子机时调用，接收可选 `{"purge_oar_session_dirs": true}`，在不关闭守护进程监听器的前提下完成内存与瞬态文件清零：
     1. `tunnel.Manager.Reset()`：立即撤销全部继承的活跃隧道、取消克隆出的 WS/H2 流与宽限计时器、清空 `byID`/`byTokenHash` 并删除 `<RuntimeDir>/tunnels/*` 下所有 `0600` token 文件；
     2. `oar.Manager.Reset(purgeSessionDirs)`（仅当启用 `oar`）：以 `SIGTERM -> SIGKILL` 终止全部继承的 OAR 子进程组并清空内存会话表；当 `purge_oar_session_dirs=true` 时清空 `<OARSessionsRoot>/*`，确保衍生子机不继承源机其他 `Thread` 的 `machine_local` Checkpoint（严格兑现 §4.3 护栏）；
     3. 控制面 HTTP、Loopback TCP 反代与可选 UDS 反代保持存活，立即可服务子机的新隧道与新 OAR 会话。

### 7.2 改变（Change）

1. **`files` 与 `oar` 改为可插拔的可选模块**
   - 现状 `Config.Validate()`、`NewDaemon()` 与 `BuildControlHandler()` 将 `files` 和 `oar` 写死为全局必选组件，宿主无法组装“仅反向隧道代理（供纯内置 Agent Loop 使用）”或“隧道 + 文件面（无 OAR）”的轻量二进制。
   - 改为支持显式模块开关（未启用时 `NewDaemon()` 不打开对应目录与管理器，`BuildControlHandler()` 允许对应处理器为 `nil` 且不注册 `/v1/files/*` 或 `/v1/oar/*` 路由，`GET /v1/capabilities` 诚实上报 `enabled: false`）。
2. **`files` 子包定位聚焦为“交互式强边界工作区文件面”**
   - 配合 OpenSOL **O4**（`Connection.transfer` 负责无 daemon 纯 OpenSOL 沙盒的单文件/归档流传输与 `ArtifactStore` 桥接），`packages/voltagent-machine/files` 聚焦提供 OpenSOL 刻意不做的目录浏览 `list`、局部 `offset`/`limit` 预览以及基于 `os.Root` 的路径防逃逸读写。
3. **移除库内隐式环境变量前缀硬编码**
   - 移除 `packages/voltagent-machine/oar/manager.go` 中硬编码的 `controlTokenEnvVar = "VOLTAGENT_MACHINE_CONTROL_TOKEN"`，使 OAR 子进程禁止传入/继承的环境变量列表完全由 `Config.ForbiddenOAREnvVars` / `oar.Config.ForbiddenEnvVars` 驱动（`ParseConfig` 自动将 `EnvPrefixes` 对应的全部 `<PREFIX>_CONTROL_TOKEN` 注入）。

### 7.3 删除（Delete）与明确边界

- **删除全部 Linux Landlock 需求与实现**：
  - 删除 `packages/voltagent-machine/oar/landlock.go`、`landlock_linux.go`、`landlock_linux_test.go`、`landlock_other.go`；
  - 删除 `DefaultOARLandlock`、`Config.OARLandlock`、`--oar-landlock` / `*_OAR_LANDLOCK`、`oar.Config.EnableLandlock`、`oar.CreateSessionResponse.Landlock`、`Run()` 启动日志中的 `landlock_*` 字段、`DaemonDialConfig.oar_landlock`，以及因 Landlock 施加的“禁止 `/tmp` 路径”特殊约束；
  - **边界说明**：与 §8 不把 Landlock 揉进 OpenSOL `LocalConfig` 一致，Landlock 本质上是独立的 OS 级沙盒实现，不属于机内控制库职责；`oar` 仅保留清晰的进程级隔离（独立 Unix `Setpgid` 进程组、`0700` 且位于 `$HOME` 之外的每线程 `session_dir`、最小化子进程环境变量与禁止控制面 token 透传）。
- **删除全局必选模块校验**：移除 `Config.Validate()` 对 `FilesRoot`、`FilesMode`、`OARSessionsRoot` 的无条件必选校验，改为仅在对应模块启用时强制校验。
- **明确保留**：`tunnel`、`proxy`、`files`、`oar`、`httpx` 五个公开 Go 子包全部保留并支持独立组合。
- **明确不做**：**绝不在 `packages/voltagent-machine` 中新增 `/v1/exec` 或 `/v1/processes/*`**；正向命令执行、长进程与终端全部归属 OpenSOL Layer 2 / Layer 3，杜绝容器内双轨执行引擎。

---

## 8. `packages/opensol` 上游能力需求清单（VoltAgent 需要但 OpenSOL 尚未提供）

为了不让 VoltAgent 在外围打补丁或重复造底层轮子，以下 6 项能力**按职责天然属于 `packages/opensol`**（严格维持 OpenSOL 三层边界，100% 零 VoltAgent/Kapy 概念、零控制面、OpenDAL 式诚实能力门控）：

| 编号 | 建议在 OpenSOL 新增的能力 | 当前 OpenSOL 现状 | VoltAgent 需要它解决什么问题 | 建议的 OpenSOL 契约形态 |
| --- | --- | --- | --- | --- |
| **O1** | **Layer 1 `Sandbox.set_timeout(duration)`** | `e2b.rs` 仅在 `create` 传 `sandbox_timeout`，`start()` 硬编码 300s，无续期接口 | 精确支撑 `keep_awake(duration_seconds)` 与活跃 Lease 续期，不再靠 `sandbox.start()` 绕路 | `SandboxCapabilities.set_timeout: bool` + `Sandbox.set_timeout(timeout: Duration)`（E2B 为 `true`，其余为 `false`） |
| **O2** | **Layer 1 通用端口暴露 / 端点解析（`expose_port`）** | `openshell.proto` 已有 `ExposeService`/`ForwardTcp` 但未封装；Docker IP / E2B 端口 URL / K8s Service 全靠 VoltAgent 按供应商硬编码 | 让 Worker 以**零供应商分支**的方式拨通沙盒内 `kapy daemon`（8780）以及预览沙盒 Web 服务端口 | `SandboxCapabilities.port_exposure: bool` + `Sandbox.expose_port(port) -> ExposedEndpoint { url, headers, tls_ca? }`（不猜测无协议支持的地址，不支持者报 `Unsupported`） |
| **O3** | **顶层后端发现与聚合静态能力自省** | `BackendConfig.capabilities()` 仅返回 4 个入口路由位；无 `list_backends()`，需分别构造三层客户端才知完整能力 | 让 VoltAgent/Kapy 升级 `opensol` wheel 后自动发现新沙箱后端并一步构建完整 `MachineCapabilities` | `opensol.list_backends() -> list[BackendDescriptor]` + `config.inspect_capabilities() -> FullCapabilities`（纯本地零 I/O） |
| **O4** | **Layer 2 `ExecRequest.max_output_bytes` 与能力门控 `transfer`** | `Connection.exec` 全量收集 `stdout`/`stderr` 进内存易 OOM；无底层字节/归档传输原语（Docker `/archive`、E2B `envd /files`、SSH SFTP、Local 均未复用现有 `Connection` 暴露） | 1. 防止大命令输出打爆 Worker 内存；<br/>2. 打通无外网/无 `kapy daemon` 纯 OpenSOL 沙盒的最后一公里数据注入、单文件收发与 `ArtifactStore` 流式桥接 | 1. `ExecRequest.max_output_bytes: Option<usize>` + `ExecResult.truncated: bool`；<br/>2. `ConnectionCapabilities.transfer: Option<TransferCapabilities { file: bool, archive: bool }>` + `download_file`/`upload_file` 与流式 `export_archive`/`import_archive`（不支持者如 OpenShell/`sandboxd` 诚实声明 `transfer: None`） |
| **O5** | **`SandboxInfo` 补齐供应商已知超时元数据** | `SandboxInfo` 仅含 `sandbox`/`name`/`labels`/`state`/`native_state` | 让 Worker 精确对齐云沙盒（如 E2B）的原生到期时间与续期间隔，而非硬编码 300s | `SandboxInfo.expires_at: Option<DateTime>` / `idle_timeout_seconds: Option<u64>`（无则 `None`） |
| **O6** | **结构化 `ForkCapabilities`（对称 `StopCapabilities`）** | `SandboxCapabilities.fork` 目前仅为 `bool` | 当不同云沙盒/本地后端接入原生分叉或不可变分叉点时，以结构化能力诚实区分保留语义与是否支持不可变分叉点 | `SandboxCapabilities.fork: Option<ForkCapabilities { preserves_memory: bool, supports_immutable_point: bool }>`（与 `StopCapabilities` 对称） |

> **显式不纳入 OpenSOL 的两项边界**：
> - **Landlock**：本质上是独立的 OS 级沙盒实现，既不作为策略开关揉进明确非沙盒的 `LocalConfig`，也已从 `packages/voltagent-machine` 中整体移除（§7.3）；如需 Landlock 沙盒，应视为独立沙盒后端实现，而非附属配置；
> - **完整 POSIX FileSystem（第四层）**：OpenSOL 保持 `SandboxManager` / `Connection` / `ProcessManager` 严格三层，不扩出第四层对象，也不在 `Connection` 上模拟 `list`/`stat`/`chmod`/`os.Root` 权限或排除过滤策略；`Connection` 仅承载克制的字节/归档流传输（**O4** `transfer`），交互式目录浏览与强 `os.Root` 边界仍由机内 `packages/voltagent-machine`（`kapy daemon`）承接。

---

## 9. 数据模型、API v3 与 Kapy 改造汇总（无兼容包袱终态）

| 模块 | 目标终态 |
| --- | --- |
| **PG `voltagent_machines`** | • `ownership_mode TEXT NOT NULL` (`managed \| attached`)<br/>• `status TEXT NOT NULL` (`active \| retired \| destroyed \| detached`)<br/>• `parent_machine_id TEXT NULL`、`base_snapshot_id TEXT NULL`<br/>• `backend_type TEXT NOT NULL`（完全开放，与 OpenSOL 对齐） |
| **HTTP `/v3/*` API** | • `POST /v3/resource-groups/{id}/machines`：接收 `backend_type`、`ownership_mode`、统一 `source`（`None \| machine \| snapshot`）、`access_mode`、`allow_cross_group_mount`、`keep_awake_seconds`<br/>• `POST /v3/machines/{id}/fork`：接收 `fidelity`（`auto \| memory_and_fs \| filesystem_only`）、可选同 `namespace` `target_resource_group_id`、`keep_awake_seconds`，返回新 Machine 与 `actual_fidelity`<br/>• `POST /v3/machines/{id}/snapshots` & `DELETE /v3/snapshots/{id}`：创建/删除不可变逻辑分叉点 `Snapshot`（返回 `snapshot_id` 与 `actual_fidelity`，概念层不绑定实现方式）<br/>• `GET /v3/machines/{id}`：返回 `ownership_mode`、`status`、`parent_machine_id`、`base_snapshot_id`、`capabilities`（含 `opensol_raw`） |
| **Agent Loop & `/mcp/runtime`** | • 规范工具目录按 OpenSOL 能力协议声明式组织（含 `machine_fork` 与 `machine_snapshot`），**会话内 `tools` 定义保持稳定**；<br/>• 挂载/能力变化时注入 `<machine_state_update>` Prompt 增量块；<br/>• 执行层按 `capabilities ∩ mount.permissions ∩ tool_policies` fail-closed 强校验 |
| **机内 `packages/voltagent-machine` & `apps/kapy/daemon`** | • 新增 Bearer 鉴权 `GET /v1/capabilities`（含 `ExtraCapabilities`）、`GET /v1/state` 与 `POST /v1/reset-ephemeral`（`tunnel.Manager.Reset()` / `oar.Manager.Reset()`）；<br/>• `files` 与 `oar` 改为可插拔可选模块；移除 `oar/manager.go` 硬编码前缀；<br/>• 彻底删除 `oar/landlock*.go`、`--oar-landlock` / `OARLandlock` 及全部机内 Landlock 需求 |
| **Kapy (`packages/kapy_integration` & `apps/kapy`)** | • Machine Profile 切换为三段正交结构，移除后端枚举硬编码（直接读取 OpenSOL `list_backends()`）；<br/>• `MachinesPanel.vue` 展示 `ownership_mode` / 真实 `capabilities`，提供“Fork”与逻辑“Snapshot（不可变分叉点）”入口（均显式标注 `fidelity`） |

---

## 10. 分阶段实施路线

- **Phase 0（文档合入）**：确认本 Overlay 后直接覆写合入 `design/voltagent/{concepts,04,05,06,07}.md` 与 `design/decisions.md`。
- **Phase 1（OpenSOL 上游优先补齐高价值原语）**：在 `packages/opensol` 优先落地 **O1**（E2B `set_timeout`）、**O2**（`expose_port`，覆盖 Docker/E2B/OpenShell）、**O3**（`list_backends` + 聚合静态能力）与 **O4**（`ExecRequest.max_output_bytes` + `Connection` 能力门控 `transfer`）；**O5–O6** 随后续迭代平滑接入（VoltAgent 侧无需改架构，按能力位自动生效）。
- **Phase 2（VoltAgent Server 与机内 `voltagent-machine` 底座重构）**：Server 侧落地单一通用 `OpenSolMachineRuntime`（`from_dict` + `.capabilities()` + `opensol_raw`）、三段式 `MachineBackendProfile`、池化 `AsyncBackend` + `MachineLease`，彻底删除 `OpenSolBackendKind` 硬编码与双轨 fallback；机内 `packages/voltagent-machine` 同步落地 `GET /v1/capabilities`、`GET /v1/state`、`POST /v1/reset-ephemeral`、可选 `files`/`oar` 模块化并彻底删除 Landlock 代码。
- **Phase 3（Server 概念 + Prompt 状态投影 + Kapy 闭环）**：PG schema 迁移（`ownership_mode` / 四态 / `parent_machine_id`）+ 统一 `source`、`POST /v3/machines/{id}/fork` 与逻辑 `Snapshot` 契约 + 稳定工具目录与 `<machine_state_update>` Prompt 增量注入 + Kapy 后端/前端升级与全量 E2E 验证。
