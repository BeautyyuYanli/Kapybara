# VoltAgent 设计覆写（Overlay）：基于 OpenSOL 统一 Server 侧 `Machine` 概念、分叉模型与演进契约

> **文档性质**：主文档覆写规范（**Design Overlay** · 理想终态方案，**不背负旧版向后兼容包袱**）。本文件定义 VoltAgent Server 侧 `Machine` 概念与 `packages/opensol` 统一对齐的目标架构，**尚未合入主文档，也尚未修改源码**。  
> **覆写目标主文档**：
> - [../concepts.md](../concepts.md)（§2 `Machine` 定义、§3 所有权边、§4 生命周期）
> - [../04-machine-and-stub.md](../04-machine-and-stub.md)（§1 资源模型、§2 逻辑 `Machine` / `MachineLease` / `keep_awake` / 分叉与快照、§3 挂载与提示）
> - [../05-interfaces.md](../05-interfaces.md)（§1.2 `Machine` API、§4 Agent 工具面）
> - [../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md)（§1 边界、§2 OpenSOL 通用运行时、§3 机内守护进程对接）
> - [../../decisions.md](../../decisions.md)（**LD-7**、**LD-12**、**LD-13**）
>
> **上游底座参考**：[packages/opensol/README.md](../../../packages/opensol/README.md) · [packages/opensol/crates/core/src/capabilities.rs](../../../packages/opensol/crates/core/src/capabilities.rs) · [packages/voltagent-machine/README.md](../../../packages/voltagent-machine/README.md)

---

## 1. 核心架构原则与现状问题收口

### 1.1 五条设计铁律

1. **职责正交，单一真相**：`packages/opensol` 是唯一正向基础设施操作层（无控制面、无策略、诚实声明能力树）；VoltAgent Server `Machine` 是构筑其上的**有状态逻辑治理聚合**（归属、挂载、透明休眠、分叉/离线分叉点、Agent 运行时绑定）；`packages/voltagent-machine`（Go 纯库，宿主打包为 `kapy daemon`）专职机内 Agent 运行时面（Reverse-H2 反向通道、零静态密钥本地代理、OAR runner 控制）。
2. **零供应商硬编码，平滑承接 OpenSOL 演进**：VoltAgent Server 彻底废除封闭后端枚举与 `if backend == "<vendor>"` 分支，完全通过 OpenSOL 多态配置（`from_dict`）与 `.capabilities()` 驱动行为；OpenSOL 新增沙箱实现或演进能力协议时，Server 侧零核心代码改动即可承接。
3. **不强行把无生命周期目标塞进沙盒生灭模型**：与 OpenSOL `BackendCapabilities.sandboxes` 严格对齐，显式区分 `managed`（托管生灭）与 `attached`（接入外部已有宿主，退组仅解绑）。
4. **物理存活控制与进程管理严格正交**：`keep_awake` 属于 Layer 1（阻止物理沙箱休眠/停机），不以 Layer 3 `ProcessManager` 为前提。
5. **工具定义稳定、状态变化走 Prompt 声明**：工具家族由 OpenSOL 能力协议声明式映射，但在活跃会话内**保持发给 LLM 的 `tools` JSON Schema 稳定不变（保护 Prompt Cache）**；挂载增删、权限变化或机器能力变化时，通过 Turn Prompt 注入结构化状态变化声明通知 LLM，并在执行期做 fail-closed 能力校验。

### 1.2 相对当前代码的彻底清理项（无兼容包袱）

- **删除** `OpenSolBackendKind` 封闭 6 后端 `Literal`、`ALL_OPENSOL_BACKENDS`、`_CONFIG_CLASS_NAMES`、`_SPEC_CLASS_NAMES`、`_BACKEND_STOP_CAPS`、`_VOLTAGENT_ONLY_BACKEND_CONFIG_KEYS`。
- **删除** `opensol_backend.py` 内手写的 `docker` CLI 与 `local` subprocess 双轨 fallback（生产与常规运行强依赖 `opensol`，单测通过依赖注入 fake `opensol`）。
- **删除** `CreateMachineRequest` 顶层 `snapshot_ref` 字段，收敛为唯一结构化 `source` 字段。
- **废除** `04`/`07` 旧文档中的 `sleep_behavior: none | terminate_processes | freeze_memory`，统一为 `never | ephemeral | hibernate_on_idle`。
- **废除** 每次 `exec()` 新建 `opensol.AsyncBackend` 的无池化写法，统一收口到池化 `AsyncBackend` + `MachineLease`。

---

## 2. 统一分层拓扑

```mermaid
flowchart TB
    subgraph CP["VoltAgent Server 控制面 (apps/voltagent/server/src/voltagent/machine)"]
        AGG["Logical Machine Aggregate (PG voltagent_machines)<br/>• ownership_mode: managed | attached<br/>• ResourceGroup 归属 & Thread M:N 挂载<br/>• 透明唤醒 / Idle Stopper / keep_awake (Layer 1 存活)<br/>• 统一 Fork & 离线固化分叉点 (Snapshot)<br/>• 静态能力单一真相投影 (Capabilities)"]
        LEASE["MachineLease & Backend Context Pool<br/>按 (profile_id, credential_fingerprint) 复用 opensol.AsyncBackend"]
        PROMPT["Capability Tool Catalog + Turn Prompt State Projector<br/>稳定 tools 定义 + 变更时向 Prompt 注入挂载/能力状态增量"]
        AGG --> LEASE
        AGG --> PROMPT
    end

    subgraph SUB["OpenSOL 基础设施原语层 (packages/opensol · Rust + PyO3 · 零控制面)"]
        L1["Layer 1: SandboxManager / Sandbox<br/>create / inspect / start / stop / delete / fork / [O1] set_timeout / [O2] expose_port"]
        L2["Layer 2: Connection<br/>短命令 exec / shell ([O4] max_output_bytes, [O5] local Landlock)"]
        L3["Layer 3: ProcessManager (按能力可选)<br/>Pueue / Tmux / envd · Process / Output / Terminal"]
        L4["Layer 4: [O4 提案] FileSystem (按能力可选)<br/>list / read / write / archive_stream"]
    end

    subgraph GUEST["机内 Agent 运行时面 (packages/voltagent-machine · Go 纯库 -> kapy daemon)"]
        TUN["Reverse-H2 反向隧道 & 本地代理<br/>/llm/* · /mcp/* · /artifacts/* · /host/*"]
        FS["os.Root 流式文件面<br/>/v1/files/* (在 OpenSOL L4 落地前/高吞吐流式场景提供)"]
        OAR["OAR Runner 管控 & Linux Landlock<br/>/v1/oar/sessions/*"]
    end

    LEASE -- "Layer 1/2/3/4 正向原语" --> SUB
    LEASE -. "机内控制面拨号 (daemon_dial / O2)" .-> GUEST
```

**明确不做的事**：`packages/voltagent-machine`（`kapy daemon`）**不重复实现 `exec` 或 `ProcessManager`**；所有正向命令执行、长进程与沙盒生命周期统一归属 OpenSOL，避免容器内出现双轨执行引擎。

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

## 4. 概念覆写 2：统一 `Fork` 抽象与离线固化分叉点（`Snapshot`）

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §1, §2.1, §2.4、[../05-interfaces.md](../05-interfaces.md) §1.2、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.5。

### 4.1 统一衍生模型

`Fork` 与 `Snapshot` 统一为同一套 **Machine 衍生（Derivation / Forking）** 概念：

- **活体即时分叉（Live Fork：`Machine A -> Machine B`）**：一步从现有 `Machine A` 衍生出 `Machine B`。有原生能力直接走 OpenSOL `sandbox.fork()`，无原生能力由 VoltAgent 内部通过 CoW reflink 或 `tar.zst` 流式归档恢复完成，上层无需手工打包中转。
- **离线固化分叉点（Offline Frozen Fork Point = `Snapshot`）**：将 `Machine A` 当前的 `filesystem_only` 状态冻结并持久化到 `ArtifactStore`（`artifact://...`），使其脱离源 `Machine A` 的生命周期，用于 1:N 模板复用（`base_snapshot_id`）及跨后端类型迁移。

```text
活体即时分叉 (1:1):
  Machine A ──[POST /v3/machines/{id}/fork]──> Machine B
                ├── OpenSOL 原生 fork (preserves_memory=true)  => fidelity = "memory_and_fs"
                └── 人工文件系统分叉 (CoW / tar.zst 归档恢复)    => fidelity = "filesystem_only"

离线固化分叉点 (1:N · 脱离源机生命周期 · 可跨后端):
  Machine A ──[POST /v3/machines/{id}/snapshots]──> Snapshot S (ArtifactStore, filesystem_only)
                                                      └──[create(source={kind:"snapshot"})]──> Machine B, C, ...
```

### 4.2 保真度诚实契约（`ForkFidelity`）

严格遵循 OpenSOL 反伪造铁律——VoltAgent 可以用文件打包实现人工分叉，但必须通过 `ForkFidelity` 诚实声明，绝不冒充内存分叉：

| `ForkFidelity` | 底层实现 | 保留内容 | 明确不保留 |
| --- | --- | --- | --- |
| **`memory_and_fs`** | OpenSOL 原生 `Sandbox.fork()`（`preserves_memory=true`，如 E2B） | 完整内存态、运行中进程、`$HOME` 与 `/workspace` | Worker 侧内存凭据与已撤销的旧 `TransportTunnel` |
| **`filesystem_only`** | Local CoW reflink 或 `tar.zst` 归档恢复（严格排除 OAR session 与 tunnel token） | 工作区文件系统 | **内存与运行中进程**；`/var/lib/{voltagent,kapy}/harness-sessions/*` 与 `*/tunnels/*` |
| **`none`** | `attached` 主机或不支持分叉的后端 | 无 | 调用返回 `400 unsupported` |

- 请求参数 `fidelity: "auto" | "memory_and_fs" | "filesystem_only"`（默认 `"auto"`）：
  - `"auto"`：优先 `memory_and_fs`，否则降级到 `filesystem_only`，并在响应体中**明示 `actual_fidelity`**；
  - `"memory_and_fs"`：后端不支持原生内存分叉时**直接 fail-closed 报错 `unsupported`**，绝不静默降级；
  - `"filesystem_only"`：强制执行干净文件系统分叉（不复制内存/进程）。

### 4.3 统一创建源与安全护栏

- `CreateMachineRequest` 移除独立 `snapshot_ref`，统一为单一 `source` 字段：
  ```python
  MachineSource = (
      MachineSourceFromSnapshot  # {"kind": "snapshot", "snapshot_ref": "artifact://..."}
      | MachineSourceFromMachine # {"kind": "machine", "machine_id": "m_...", "fidelity": "auto"}
      | None                     # 从 Profile 默认空白环境创建
  )
  ```
- `POST /v3/machines/{machine_id}/fork` 作为一等快捷入口，默认在同 `ResourceGroup` 衍生；Host 控制面 API 允许指定同 `namespace` 内的 `target_resource_group_id`（Agent 工具调用始终锁定同 `ResourceGroup`）。
- `voltagent_machines` 记录 `parent_machine_id: str | None`（纯事实溯源，无级联删除）与 `base_snapshot_id: str | None`。
- **原生 `memory_and_fs` 分叉卫生护栏**：若源 Machine 当前存在活跃 OAR Turn 持有 `TransportTunnel`，默认返回 `409 machine_busy`（避免将正在运行的 OAR runner 与半途隧道态复制到子沙盒）；子沙盒首次启用 OAR 时必须以空会话目录启动，禁止继承源机其他 `Thread` 的 `machine_local` Checkpoint。

---

## 5. 概念覆写 3：OpenSOL 单一真相能力投影与 `keep_awake` 边界

> 覆写 [../04-machine-and-stub.md](../04-machine-and-stub.md) §2.2–2.3、[../07-machine-opensol-and-transport.md](../07-machine-opensol-and-transport.md) §2.3。

### 5.1 统一 `sleep_behavior` 与 `keep_awake`（Layer 1 物理存活）

`sleep_behavior` 统一由 OpenSOL `SandboxCapabilities.stop` 直接投影，彻底删除手工静态表：

| OpenSOL `capabilities.sandbox.stop` | `sleep_behavior` | `supports_keep_awake` | 物理存活与休眠机制 |
| --- | --- | --- | --- |
| `None`（含全部 `attached`） | `never` | `false` | 无物理休眠；`keep_awake` 诚实返回 `supported: false` |
| `{"preserves_memory": true}` | `hibernate_on_idle` | `true` | 原生内存休眠；`keep_awake` 调用原生 `set_timeout`（§7 **O1**） |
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
  "supports_offline_snapshot": true,
  "exec": {
    "supports_stdin": true,
    "cancellation": "no_target_termination_guarantee"
  },
  "files": {
    "enabled": true,
    "mode": "rw",
    "provider": "machine_daemon"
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

- **单一通用运行时**：废除按厂商拆分的硬编码类表，由单一 `OpenSolMachineRuntime` 通过 OpenSOL 多态入口 **`opensol.BackendConfig.from_dict()`** + **`opensol.SandboxSpec.from_dict()`** 驱动全部 OpenSOL 后端（配合 `voltagent_machines.backend_type: TEXT` 与 §7 **O3** `opensol.list_backends()`）。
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
      oar_landlock: bool = True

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
  - **工作空间文件面（OpenSOL Layer 4 / `kapy daemon`）**：`machine_files_{list,read,write}`
  - **物理存活与衍生面（OpenSOL Layer 1）**：`machine_keep_awake`、`machine_fork`、`machine_capture_snapshot`
  - **后台进程与终端面（OpenSOL Layer 3，按协议能力注册）**：`machine_process_{spawn,inspect,wait,list,input,signal,kill,output_read}`、`machine_terminal_{screen,tail}`
- 当 OpenSOL 协议演进新增能力切面（例如 Layer 3 或未来的端口转发/原生文件 API）时，VoltAgent 只需在能力注册表新增对应能力族的规范工具定义，即可自动对接所有声明该能力的 OpenSOL 后端，无需按厂商逐个适配。
- **关键稳定性约束**：对一个活跃的 `Thread` / `Checkpoint` 会话，发给 LLM 的 `tools` 定义列表在会话初始配置（由 `runtime_config.tool_policies` 与已启用的能力族决定）确定后**保持冻结稳定**——**不会**因为挂载增减、某台 Machine 改了 `rw`/`ro`、新增了一台不支持 `fork` 的 SSH 机器、或某台 Machine 被 `retire`/`lost` 而动态增删工具定义或重写参数 `enum`，从而：
  1. 最大化 Anthropic / OpenAI / Gemini 的 **KV Prompt Cache 命中率**（`system + tools` 前缀保持字节级稳定）；
  2. 避免历史消息中已调用过的工具名在后续 Turn 的 `tools` 列表里“消失”导致部分模型 API 报错或注意力漂移。

#### 2) 运行时挂载与能力状态变化 -> Prompt 增量声明

VoltAgent 为每个 `Thread` 在 Checkpoint 元数据中记录上次注入给 LLM 的 **`last_machine_state_digest`**（对当前全部挂载的 `(machine_id, alias, is_default, permissions, ownership_mode, status, capabilities)` 做规范化摘要）：

- **首次进入有挂载的 Turn**，或 **检测到摘要发生变化**（例如新挂载/卸载了 Machine、修改了 `rw|ro`、`Machine` 被 `retire`/`detached`/`lost`、或分叉出新 Machine 并挂载进来）时，在当前 Turn 输入上下文中追加一段精简的结构化状态变化块（不改写 system prompt 前缀，也不改写 `tools` JSON）：

```xml
<machine_state_update reason="mount_changed">
Current mounted machines:
- alias="dev" (default, rw, managed): sleep=hibernate_on_idle, keep_awake(max=3600s), fork=memory_and_fs, offline_snapshot=true, exec(stdin=true), files=rw, processes=disabled
- alias="docs" (ro, attached): sleep=never, keep_awake=unsupported, fork=none, offline_snapshot=false, exec(stdin=true), files=ro, processes=disabled
Removed since last turn:
- alias="tmp-gpu" (retired)
</machine_state_update>
```

- **未发生变化时零注入**（不重复占用 token）。
- **执行期 Fail-Closed 兜底**：即便 LLM 忽略 Prompt 声明、对 `ro` 或无对应能力的 Machine 发起了调用，Runtime 执行层仍按 `machine.capabilities ∩ mount.permissions ∩ tool_policies` 严格拦截，返回清晰的机器可读能力错误（如 `capability_unsupported: fork(memory_and_fs) is not supported on alias="docs" (fork_fidelity=none)`），由 LLM 自行决策，不伪造结果。

---

## 7. `packages/opensol` 上游能力需求清单（VoltAgent 需要但 OpenSOL 尚未提供）

为了不让 VoltAgent 在外围打补丁或重复造底层轮子，以下 7 项能力**按职责天然属于 `packages/opensol`**（均保持 100% 零 VoltAgent/Kapy 概念、零控制面、OpenDAL 式诚实能力门控）：

| 编号 | 建议在 OpenSOL 新增的能力 | 当前 OpenSOL 现状 | VoltAgent 需要它解决什么问题 | 建议的 OpenSOL 契约形态 |
| --- | --- | --- | --- | --- |
| **O1** | **Layer 1 `Sandbox.set_timeout(duration)`** | `e2b.rs` 仅在 `create` 传 `sandbox_timeout`，`start()` 硬编码 300s，无续期接口 | 精确支撑 `keep_awake(duration_seconds)` 与活跃 Lease 续期，不再靠 `sandbox.start()` 绕路 | `SandboxCapabilities.set_timeout: bool` + `Sandbox.set_timeout(timeout: Duration)`（E2B 为 `true`，其余为 `false`） |
| **O2** | **Layer 1 通用端口暴露 / 端点解析（`expose_port`）** | `openshell.proto` 已有 `ExposeService`/`ForwardTcp` 但未封装；Docker IP / E2B 端口 URL / K8s Service 全靠 VoltAgent 按供应商硬编码 | 让 Worker 以**零供应商分支**的方式拨通沙盒内 `kapy daemon`（8780）以及预览沙盒 Web 服务端口 | `SandboxCapabilities.port_exposure: bool` + `Sandbox.expose_port(port) -> ExposedEndpoint { url, headers, tls_ca? }`（不猜测无协议支持的地址，不支持者报 `Unsupported`） |
| **O3** | **顶层后端发现与聚合静态能力自省** | `BackendConfig.capabilities()` 仅返回 4 个入口路由位；无 `list_backends()`，需分别构造三层客户端才知完整能力 | 让 VoltAgent/Kapy 升级 `opensol` wheel 后自动发现新沙箱后端并一步构建完整 `MachineCapabilities` | `opensol.list_backends() -> list[BackendDescriptor]` + `config.inspect_capabilities() -> FullCapabilities`（纯本地零 I/O） |
| **O4** | **Layer 2 `ExecRequest.max_output_bytes` + 可选 Layer 4 `FileSystem`** | `Connection.exec` 全量收集输出进内存易 OOM；无文件读写/归档层（Docker archive / E2B envd files / SSH SFTP / Local `os.Root` 均未暴露） | 1. 防止大命令输出打爆 Worker 内存；<br/>2. 让无 `kapy daemon` 的纯 OpenSOL 远端后端也能原生支持 `files/*` 与 `filesystem_only` 归档分叉 | 1. `ExecRequest.max_output_bytes: Option<usize>` + `ExecResult.truncated: bool`；<br/>2. 独立正交 Layer 4 `FileSystem`（`list`/`read`/`write`/`stream_archive`），无原生支持者诚实声明 `files: None` |
| **O5** | **`LocalConfig` 可选 OS 级路径隔离策略（Linux Landlock）** | `LocalConfig` 声明无隔离保证，导致 VoltAgent `local` 普通 `exec` 与 Go `oar` 的 Landlock 隔离水平不一致 | 统一 `local` 后端下 `exec` 与 OAR 的文件系统边界，防止普通命令读写 `$HOME` 或控制进程 `/proc` | `LocalConfig.sandbox_policy: Option<LocalSandboxPolicy { rw_paths, ro_paths }>` + 能力位声明（不支持平台 fail-closed 或显式降级） |
| **O6** | **`SandboxInfo` 补齐供应商已知超时元数据** | `SandboxInfo` 仅含 `sandbox`/`name`/`labels`/`state`/`native_state` | 让 Worker 精确对齐云沙盒（如 E2B）的原生到期时间与续期间隔，而非硬编码 300s | `SandboxInfo.expires_at: Option<DateTime>` / `idle_timeout_seconds: Option<u64>`（无则 `None`） |
| **O7** | **结构化 `ForkCapabilities`（对称 `StopCapabilities`）** | `SandboxCapabilities.fork` 目前仅为 `bool` | 当 Docker CRIU / Firecracker / 云磁盘快照接入 OpenSOL 时，原生区分“内存+文件热分叉”与“仅磁盘原生快照分叉” | `SandboxCapabilities.fork: Option<ForkCapabilities { preserves_memory: bool }>`（与 `StopCapabilities { preserves_memory: bool }` 完全对称） |

---

## 8. 数据模型、API v3 与 Kapy 改造汇总（无兼容包袱终态）

| 模块 | 目标终态 |
| --- | --- |
| **PG `voltagent_machines`** | • `ownership_mode TEXT NOT NULL` (`managed \| attached`)<br/>• `status TEXT NOT NULL` (`active \| retired \| destroyed \| detached`)<br/>• `parent_machine_id TEXT NULL`、`base_snapshot_id TEXT NULL`<br/>• `backend_type TEXT NOT NULL`（完全开放，与 OpenSOL 对齐） |
| **HTTP `/v3/*` API** | • `POST /v3/resource-groups/{id}/machines`：接收 `backend_type`、`ownership_mode`、统一 `source`（`None \| machine \| snapshot`）、`access_mode`、`allow_cross_group_mount`、`keep_awake_seconds`（移除旧顶层 `snapshot_ref`）<br/>• `POST /v3/machines/{id}/fork`：接收 `fidelity`（`auto \| memory_and_fs \| filesystem_only`）、可选同 `namespace` `target_resource_group_id`、`keep_awake_seconds`，返回新 Machine 与 `actual_fidelity`<br/>• `POST /v3/machines/{id}/snapshots` & `DELETE /v3/snapshots/{id}`：明确定义为**离线固化分叉点**（`ArtifactStore`）<br/>• `GET /v3/machines/{id}`：返回 `ownership_mode`、`status`、`parent_machine_id`、`base_snapshot_id`、`capabilities`（含 `opensol_raw`） |
| **Agent Loop & `/mcp/runtime`** | • 规范工具目录按 OpenSOL 能力协议声明式组织，**会话内 `tools` 定义保持稳定**；<br/>• 挂载/能力变化时注入 `<machine_state_update>` Prompt 增量块；<br/>• 执行层按 `capabilities ∩ mount.permissions ∩ tool_policies` fail-closed 强校验 |
| **Kapy (`packages/kapy_integration` & `apps/kapy`)** | • Machine Profile 切换为三段正交结构，移除后端枚举硬编码（直接读取 OpenSOL `list_backends()`）；<br/>• `MachinesPanel.vue` 展示 `ownership_mode` / 真实 `capabilities`，提供“一键 Fork”（显式展示 `memory_and_fs` vs `filesystem_only`）与“固化离线分叉点（Snapshot）”入口 |

---

## 9. 分阶段实施路线

- **Phase 0（文档合入）**：确认本 Overlay 后直接覆写合入 `design/voltagent/{concepts,04,05,07}.md` 与 `design/decisions.md`。
- **Phase 1（OpenSOL 上游优先补齐高价值原语）**：在 `packages/opensol` 优先落地 **O1**（E2B `set_timeout`）、**O2**（`expose_port`，覆盖 Docker/E2B/OpenShell）、**O3**（`list_backends` + 聚合静态能力）与 **O4a**（`ExecRequest.max_output_bytes`）；**O4b**（Layer 4 `FileSystem`）、**O5**（`Local` Landlock）、**O6–O7** 随后续迭代平滑接入（VoltAgent 侧无需改架构，按能力位自动生效）。
- **Phase 2（VoltAgent Server 底座重构）**：落地单一通用 `OpenSolMachineRuntime`（`from_dict` + `.capabilities()` + `opensol_raw`）、三段式 `MachineBackendProfile`、池化 `AsyncBackend` + `MachineLease`，彻底删除 `OpenSolBackendKind` 硬编码与双轨 fallback。
- **Phase 3（Server 概念 + Prompt 状态投影 + Kapy 闭环）**：PG schema 迁移（`ownership_mode` / 四态 / `parent_machine_id`）+ 统一 `source` & `POST /v3/machines/{id}/fork` + 稳定工具目录与 `<machine_state_update>` Prompt 增量注入 + Kapy 后端/前端升级与全量 E2E 验证。
