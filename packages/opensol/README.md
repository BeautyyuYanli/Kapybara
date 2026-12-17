# OpenSOL

**Open Sandbox Operation Layer**：以 Rust 异步核心提供 Python `opensol.Async*` 客户端；同步类型是同一核心的阻塞视图。当前版本尚未发布，原 `agent-sandbox-sdk` 包与 crate 名称不再保留别名；供应商 `agent-sandbox` 的 backend、feature 与协议名称保持原义。

面向 Agent 的可组合沙盒集成 SDK，以 Rust 为核心。借鉴 OpenDAL 的统一接口、独立后端、显式能力查询，但不实现沙盒运行时、守护进程、队列或控制面。

这是独立 Cargo workspace，不依赖 `kapy.*`，也不替换本仓库当前的进程实现或 shellctl。首版包含 Rust 和独立的 Python/PyO3 绑定。

## 三层不是流水线

三层表示责任边界，不是强制 `SandboxManager → Connection → ProcessManager` 的调用链：

| 公共接口 | 职责 | 返回或标识 |
| --- | --- | --- |
| `SandboxManager` | `create/get/list`；单个沙盒经由 `Sandbox` 操作（含 `set_timeout` / `expose_port` / `fork`） | `Sandbox`、可保存的 `SandboxRef`、状态 `SandboxInfo`（含可选 `expires_at` / `idle_timeout_seconds`）和 `ExposedEndpoint` |
| `Connection` | `exec`（支持有界 `max_output_bytes` / `truncated`）与按能力声明的字节/归档传输（`download_file` / `upload_file` / `export_archive` / `import_archive`） | 字节 stdout/stderr、退出状态、文件字节或 tar 字节流 |
| `ProcessManager` | 原生任务发现、创建与本地绑定 | `Process`：任务操作与 output/terminal 视图 |

例如：

```text
DockerSandboxManager ──资源引用──> DockerConnection ──注入──> Pueue
E2bSandboxManager ──资源引用──> Envd ──视图──> Connection + ProcessManager
AgentSandboxManager                  Sandboxd (Connection)
OpenShellSandboxManager ──资源引用──> OpenShellConnection
Local、Ssh 或 DockerConnection ──注入──> Pueue 或 Tmux
```

Pueue 和 Tmux 包装显式注入的公共 `Connection`；envd 通过原生 RPC 同时实现第二、第三层。通过同一 Backend 打开的入口复用原生客户端。生命周期层不为资源猜测网络地址，`sandboxd` 的端点由调用方提供。

## 配置、Backend 与统一入口

Python 按 OpenDAL 的形式，从同一个 `opensol` 模块导出异步主接口和可选同步视图。普通构造器不需要 await：

```python
AsyncBackend(config, *, connection=None)
AsyncSandboxManager(source)
AsyncConnection(source, *, target=None)
AsyncProcessManager(source, *, target=None, connection=None)
```

source 接受纯数据 BackendConfig、AsyncBackend 或同步 Backend。传配置时创建并持有独立访问上下文；显式构造上下文再传入不同入口，才共享同一原生客户端，不按配置值作全局缓存。Backend 不管理远端资源生存期。业务 API、绑定资源、视图和订阅保留其访问资源；Pueue/Tmux 上下文保留注入的 Connection，不缓存公共 API 形成引用环。

构造、get、属性、能力查询及视图转换只做本地绑定，不发网络请求，无需正在运行的 Python 事件循环；连接握手和 E2B 的只读端点发现延迟到首次 I/O。异步 I/O 方法使用 await；同步 I/O 驱动同一 Rust Future 并释放 GIL。Docker/E2B/OpenShell 的执行入口需要 SandboxRef target；Local、SSH、独立 envd/sandboxd 无需沙盒引用。Pueue/Tmux 只支持 ProcessManager，connection 必须显式注入；已有 Backend 的依赖不可重写。缺少绑定、错误引用或冲突参数在目标 I/O 前返回 InvalidArgument，不支持的业务入口返回 Unsupported。

`BackendConfig.capabilities()` 和 `Backend.capabilities()` 返回 `BackendCapabilities`，`opensol.list_backends()`（Rust：`opensol_adapters::list_backends()`）枚举全部已编译后端的静态三层能力树，`BackendConfig.inspect_capabilities()` 与 `Backend.inspect_capabilities()` 返回聚合的 `FullCapabilities`（全程零目标 I/O）。同步/异步 Python Backend 均提供同名同步方法。sandboxes、connection、processes 各为 None（无入口）、`forbidden`（不接受 SandboxRef）或 `required`（需要本后端作用域的 SandboxRef）；connection_dependency 为 `forbidden` 或 `required`，描述构造配置时是否必须注入 Connection，与 Connection 业务入口独立。内置配置和运行上下文共用此路由描述验证绑定；配置查询不构造客户端、不读取文件、不握手。E2B 的两个执行入口绑定 E2B target，随后继续使用 envd ProcessRef。

需要阻塞调用时，使用 `async_connection.to_connection()`；`connection.to_async_connection()` 转回异步视图。Backend、SandboxManager、ProcessManager 分别提供同样的 `to_backend/to_async_backend`、`to_sandbox_manager/to_async_sandbox_manager`、`to_process_manager/to_async_process_manager`。转换共享原生上下文和目标，不重新连接。也可直接用无 Async 前缀的构造器创建同步视图。

BackendConfig 只保存访问参数。DockerSandboxSpec、E2bSandboxSpec、AgentSandboxSpec、OpenShellSandboxSpec 每次 create 供应完整的创建请求，包含 name/labels；同一管理器可创建不同规格，list/get 无需镜像或模板。Docker 的 HostConfig、Kubernetes 的 PodTemplate/PVC 在 Python 中是结构化 dict/list；OpenShell 使用命名 workload template 或固定上游 SandboxSpec 的 protobuf bytes，二选一。类型、互斥项及公共参数本地校验，复杂供应商 schema 仍由原生服务校验。

Python 同步与异步类型共享数据对象，提供 to_dict/to_json 与 from_dict/from_json，不触发 I/O；配置序列化明确包含凭据，repr 隐藏凭据。Rust 配置与供应商规格支持 serde，OpenShell 原生规格保存 protobuf bytes。Ref 仍只保存原作用域内的身份，不代替访问配置或认证。旧 Python 工厂、能力容器、`.open()` 和 `aio` 命名空间已移除，未增加兼容别名。

[`opensol-core`](crates/core/src/lib.rs) 区分适配器扩展契约与业务客户端，共享 DTO、错误和能力模型：

| 适配器实现 | 业务使用 |
| --- | --- |
| `raw::SandboxManagerAccess` | `SandboxManager`、绑定的 `Sandbox` |
| `raw::ConnectionAccess` | `Connection` |
| `raw::ProcessManagerAccess` | `ProcessManager`、绑定的 `Process` 与 `OutputSubscription` |
| `raw::OutputAccess` | 原始字节 `Output` |
| `raw::TerminalAccess` | 原生渲染文本 `Terminal` |

业务客户端是可廉价 clone 的具体类型，通过 `SandboxManager::new(adapter)` 等构造；不要求调用方管理动态 trait 对象。公共入口统一检查参数、引用与已声明能力，适配器负责原生协议、状态、权限和保留策略。第三方后端只需实现对应 raw trait 并包装，无需插件注册、全局状态或配置 DSL。`Sandbox` 与 `Process` 分别绑定管理器和单个引用，提供单对象操作。这借鉴 OpenDAL 的 raw Service / 公共 Operator 边界，三类能力仍独立组合。

## 沙盒管理与单个沙盒

`SandboxManager` 提供 backend、capabilities、create、get、list。create(spec) 返回绑定的 Sandbox，get(SandboxRef) 只本地绑定，不检查存在性或权限。单个 Sandbox 提供只读 ref，以及 inspect、start、stop、delete、fork、set_timeout（延长原生不活跃超时）和 expose_port（暴露沙盒端口并返回 `ExposedEndpoint { url, headers, tls_ca }`）；fork 返回新的 Sandbox。Rust 使用 `sandbox.reference()`，Python 使用 `sandbox.ref`。SandboxInfo 的 sandbox 字段是 SandboxRef，另有 name、labels、state、native_state，以及可选只读元数据 `expires_at`（RFC 3339）与 `idle_timeout_seconds`（由支持该字段的后端返回，例如 E2B）。绑定、clone 和丢弃对象都不改变原生沙盒生命周期。

`SandboxManagerCapabilities` 包含 list、create 和 sandbox；`Sandbox.capabilities()` 返回该 `SandboxCapabilities` 投影，包含 inspect、start、stop、delete、fork、set_timeout 和 port_exposure。stop 为 None 时不支持；存在时 `stop.preserves_memory` 声明内存保留保证，仅 E2B 为 true（Docker、agent-sandbox 和 OpenShell 为 false）。fork 为 None 时不支持；存在时为结构化 `ForkCapabilities { preserves_memory, supports_immutable_point }`（E2B 为 `{ preserves_memory: true, supports_immutable_point: false }`，其余生命周期后端为 None）。`set_timeout` 仅在原生支持延长不活跃超时的后端（E2B）为 true；`port_exposure` 在 Docker、E2B、OpenShell 为 true。

create/start/stop/delete/fork 成功只共同承诺对应原生请求成功返回，不提供统一的就绪、状态收敛或资源消失屏障。Docker create 产生停止容器；Kubernetes create 产生 CR，start/stop 修改 desired operatingMode，inspect 只信任当前 generation 的 observed conditions；OpenShell 可能继续 provisioning/starting/deleting；E2B 保留原生创建和内存 pause/resume。需等待状态时使用 inspect：Running 是后端的运行/就绪观察值，exec 端点仍可能因竞争或不可达而失败。带整体 `asyncio.timeout` 的启动、删除轮询见 [Python 范例](bindings/python/README.md#沙盒操作返回时点)及[可运行示例](examples/async_sandbox.py)。

```python
import opensol as sdk

backend = sdk.AsyncBackend(sdk.DockerConfig())
manager = sdk.AsyncSandboxManager(backend)
sandbox = await manager.create(sdk.DockerSandboxSpec("my-image", command=["sleep", "infinity"], labels={"project": "example"}))
try:
    saved = sandbox.ref
    rebound = manager.get(saved)
    await rebound.start()
    connection = sdk.AsyncConnection(backend, target=saved)
    print((await connection.exec(["true"])).success)
    for info in await manager.list():
        if info.labels.get("project") == "example":
            print(info.name, (await manager.get(info.sandbox).inspect()).state)
finally:
    await sandbox.delete()
```

list 返回 `list[SandboxInfo]`（Rust 为 Vec），支持情况由 SandboxManagerCapabilities.list 声明。列表范围遵循当前连接和权限，创建配置中的镜像、模板和 labels 不作为隐式过滤条件：Docker 查询当前 Engine 的全部容器（含停止状态）；agent-sandbox 查询配置 namespace 的 Sandbox CR；E2B 查询当前 API key 可见的 running/paused 沙盒；OpenShell 查询配置 workspace。E2B 和 OpenShell 自动读取全部原生分页，错误不返回截断的成功列表；列表与后续 inspect 之间的状态变化由原生后端决定。E2B 的 GET /v2/sandboxes、state、nextToken 和 X-Next-Token 遵循[上游 OpenAPI](https://github.com/e2b-dev/E2B/blob/main/spec/openapi.yml)。

name/labels 仅来自本次原生 list/inspect 响应；缺少 name 为 None，缺少标签为空映射，不从创建请求回填，也不在 list 后逐项 inspect。Python 属性只读，labels 每次返回副本。

| 后端 | name | labels |
| --- | --- | --- |
| Docker | inspect Name / list 原生容器名称，移除开头 `/` | Config.Labels / list Labels |
| agent-sandbox、OpenShell | metadata.name | metadata.labels |
| E2B | metadata["name"] | 原生 metadata 全部项，含 name |

E2B create 依次合并本次 E2bSandboxSpec.metadata 和 labels，显式 name 最后覆盖 metadata["name"]；读取同样映射，但名称不保证唯一。SandboxRef/ProcessRef 只在原管理器配置作用域有效：恢复时需相同目标、账号/凭据范围、endpoint、namespace/workspace、Connection 及相关配置。引用不携带凭据或完整路由，backend 校验不能证明目标相同。

适配器分别实现 raw::SandboxManagerAccess、raw::ConnectionAccess、raw::ProcessManagerAccess；raw 沙盒操作接受 SandboxRef，create/fork 返回 SandboxRef，公共管理器将其绑定成 Sandbox。

## 集成与能力

| 后端 / Cargo feature | 生命周期 | 短命令连接 | 进程管理 |
| --- | --- | --- | --- |
| Local / `local` | 无 | 本机 argv 与显式 shell | 可组合本机 Pueue / Tmux；没有隔离保证 |
| SSH / `ssh` | 无 | 系统 OpenSSH | 可组合远端 Pueue / Tmux |
| Docker / `docker` | create/inspect/start/stop/delete | 原生 Engine exec，Bollard | 可组合容器内 Pueue / Tmux |
| E2B / `e2b` | create/inspect/resume/pause/delete/native fork | 组合 envd | 组合 envd |
| agent-sandbox / `agent-sandbox` | Kubernetes Sandbox CR 生命周期 | 独立组合 sandboxd 或其他连接 | 无 SDK 自建进程服务 |
| OpenShell / `openshell` | 原生 gRPC 生命周期 | 原生 gRPC exec | 不提供通用进程管理 |
| Pueue / `pueue` | 无 | 复用注入的连接 | 官方 v4 CLI / pueued |
| Tmux / `tmux` | 无 | 复用注入的连接 | 已有 tmux >= 3.5 server，每任务一个 session/window/pane |
| envd / `envd` | 无 | 原生 Start 并收集结果 | 原生 ConnectRPC 进程接口 |
| sandboxd / `sandboxd` | 无 | 原生 gRPC Execute | 不提供连接外的进程句柄 |

Docker、agent-sandbox、OpenShell 的 `fork` 返回 `Unsupported`，不以重建、复制文件或 Docker commit 冒充内存 fork。E2B 使用原生 `fork`，一次返回一个子沙盒。

### 第三层的独立能力

| 能力 | Pueue | envd | Tmux |
| --- | --- | --- | --- |
| stdin | UTF-8、无 NUL 的有限输入 | 字节 stdin / PTY 输入 | 任意字节，单次最多 8192 字节；PTY 行规仍生效 |
| close_stdin | 不支持 | 非 PTY 支持 | 不支持 |
| PTY / resize | 不支持 | 支持；输出是 `terminal` 合并终端流 | 必须显式请求 PTY；支持 resize |
| 信号 | SIGINT / SIGTERM / SIGKILL，由原生任务状态决定 | SIGTERM / SIGKILL；SIGINT 返回 Unsupported | 不支持 |
| 脱离输出订阅继续运行 | 支持 | 支持 | 支持 |
| 按 ID 重连 | 原生任务仍保留时 | 原生 PID 仍可连接时 | 原生 session、window、pane 和归属仍匹配时 |
| 历史输出 | Pueue 仍保留任务及日志时 | 不承诺完整历史输出 | 不支持 |
| 实时输出 | 首版不提供，完成后返回合并日志 | 原生输出流 | 不支持；订阅只交付 Completed |
| daemon 重启后恢复运行进程 | 不承诺 | 不承诺 | 不承诺 |
| probe / list | 原生 status；list 可按配置 group 过滤 | 原生 List | 实际访问 server；只发现本前缀内有效归属的任务 |
| pause / start | 原生暂停及开始；start 可强制启动排队任务 | 不支持 | 不支持 |
| restart / remove | 原生原地重启、任务及日志移除 | 不支持 | 仅 dead pane；原生队列内检查，运行中 Conflict |
| kill | 原生单任务 kill | 原生 SIGKILL | 销毁 pane 和任务；后续 NotFound，没有退出结果 |
| 完成状态 | Done → Completed，Success/Failed 有真实退出码；Killed/FailedToSpawn 等可无 exit | 原生 End 提供真实退出码 | pane Dead/EOF → Completed；OS 状态可能稍后才可用 |
| Output.read / tail | 配置 `pueue_directory` 后支持有界双向读取 | 不支持 | 不支持 |
| Output.subscribe | 完成后交付保留日志 | 原生输出订阅 | 仅 Completed |
| Terminal.read | 不支持 | 不支持 | 不支持，无可靠稳定游标 |
| Terminal.tail / screen | 不支持 | 不支持 | 有界滚动历史 / 当前画面，均为原生文本行 |

运行中、可重连、日志可回读、daemon 重启恢复是不同能力。`ProcessManagerCapabilities` 包含 probe、list、spawn_modes，以及 process/output/terminal 三种配置上限。spawn、inspect 和 wait 是第三层基础操作；spawn_modes 是非空的合法 `(pty, stdin)` 组合集合，公共边界按完整组合检查：Pueue 允许无 PTY 的两种 stdin 选择，envd 允许四种组合，Tmux 仅允许 PTY，且 stdin=true 需要底层可传递控制脚本。stdin=false 不表示关闭原生 PTY 输入。

`Process.capabilities()` 只返回 `ProcessCapabilities`：pause/start/restart/remove/resize、可选 kill/input、supported_signals、detached/reconnect/daemon_restart_recovery 和 completion。list、probe、spawn 及表示能力不属于单任务；Output、Terminal 各自查询能力。查询按引用本地裁剪，不探测存在性、权限、状态或开放输入，支持也不保证成功。集合去重并以固定顺序返回，信号统一序列化为编号 2/9/15。内置后端均不保证 daemon 重启恢复。

input 为 None 时 send_input/close_stdin 均不支持；存在时包含 constraints 与 close。`constraints.content` 为 `bytes` 或 `utf8_without_nul`；`max_bytes` 是单次公开载荷的正整数 SDK 上限，None 仅表示无额外固定 SDK 上限，不覆盖协议信封、OS 或服务端限制。Pueue 使用 UTF-8、无 NUL 内容域，无固定上限，close=false；envd 为 bytes，无固定上限，pty=None 时 input=None、resize=false，非 PTY 时 close=true、resize=false，PTY 时 close=false、resize=true。未知模式仍可 inspect/wait/signal/kill/订阅。Tmux 完整归属且 pty=True 时可输入 bytes，单任务上限不超过 8192，否则 input=None、resize=false；模式提示不代表权威状态。

kill 为 `request_termination`（Pueue/envd）或 `remove_task`（Tmux），None 表示不支持。completion 为 `os_exit`（envd End）或 `native_task`（Pueue/Tmux）；后者的 Completed 不证明 OS 已退出。实际成功与否仍以 ProcessOutcome 为准。公共参数/引用先校验，再按适用能力检查操作、spawn 组合与输入内容/大小，最后进入 raw；无效参数或超限为 InvalidArgument，不支持的合法形态/内容域为 Unsupported。SDK 不隐式分块或重试不确定输入。

Connection 的必需 exec 使用 `ConnectionCapabilities { stdin, timeout, separate_stderr, cancellation, transfer }`。stdin 是可选 InputConstraints；sandboxd 无输入，其他内置连接为 bytes、无额外固定上限，所有内置连接支持 timeout 与分离 stderr。stdin 是一次有限输入，空输入始终合法；没有 close_stdin 能力。`ExecRequest.max_output_bytes` 为可选单次输出字节上限，超出时截断缓冲并在 `ExecResult.truncated` 置 `true`（不影响底层命令完成与退出状态）。`transfer` 为可选 `TransferCapabilities { file, archive }`，按能力开放 `download_file`/`upload_file`（单文件字节传输）与 `export_archive`/`import_archive`（POSIX tar 流传输，目录导出均为相对目录内容，不附加目标目录名前缀）；OpenSOL 不提供第四层通用 POSIX 文件系统（无 `list_dir`/`stat`/`watch`）。Local 与 SSH 与 Docker 支持 `file + archive`；envd（含 E2B）支持 `file`；OpenShell 与 sandboxd 为 None。Local 的 cancellation 为 `request_target_termination`，表示取消 Future 时请求清理目标；其余为 `no_target_termination_guarantee`，SSH 清理本机客户端不升级为终止远端。两者均不保证副作用被撤销。Pueue/Tmux 构造时本地检查底层 timeout 与 separate_stderr，不满足则 Unsupported；Pueue 文本输入经 argv，不依赖底层 stdin。

## 命令与错误契约

- 默认传显式 argv，只有 `Command::shell` / Python `.shell()` 使用 `/bin/sh -c`。SSH 和 Pueue 所需的 POSIX shell 转换逐项引用参数，不直接拼接用户命令。
- SSH 远端和 Pueue 的 CLI/daemon 执行环境需要 `env`，以及支持 `-n 0 --` 的 `/usr/bin/nice`；SSH 的 Layer-2 文件与归档传输还需要远端提供 `cat`、`mkdir`、`dirname`、`basename` 与 `tar`。该固定原生 helper 在环境覆盖后保持优先级不变，并保留包含 `=` 的可执行路径和非 POSIX 环境键；任务 PATH 不影响 helper 定位。
- `cwd`、`env` 是请求字段，`stdin`、stdout、stderr 都使用字节。PTY、Pueue 合并输出分别标为 `Terminal`、`Combined`，不伪装成分离 stderr。
- 第二层 `exec` 等待完成，不返回后台任务 ID。Rust 为 async I/O，Python `AsyncConnection` 将原生 Future 接入调用方的 asyncio loop，同步 Connection 提供释放 GIL 的阻塞视图；输出收集到内存，不适合无限输出。
- 非零退出码属于正常 `ExecResult`，不是传输异常。信号退出可以没有数字退出码。`ProcessState::Completed`（Python/序列化为 `"completed"`）只确认原生受管任务完成。wait 返回 `ProcessOutcome { exit: Option<ExitStatus>, native_result: Option<String> }`，至少一项可用；exit 只保留原生可证实的 OS 退出码或信号，缺少 exit 不能推断成功或 OS 已退出。`ProcessInfo.outcome` 在非终态为 None，事件为 `Completed(ProcessOutcome)`。`Connection.exec` 继续返回带 ExitStatus 的 ExecResult。
- `Process.kill()` 共同保证原生控制请求成功，不统一保证 OS 已退出或任务仍保留。Pueue/envd 的 inspect/wait 受原生任务保留和结果窗口限制；Tmux 销毁 pane，后续 inspect/wait/subscribe 为 NotFound，无合成 outcome。
- SDK 错误分为 InvalidArgument、Unsupported、NotFound、Conflict、Permission、Timeout、Transport、Backend，并带 backend/operation。普通错误不回显供应商响应正文、命令输入或凭据。
- `ExecRequest.timeout=None` 表示不设置整条命令的 SDK deadline；连接建立和原生控制请求仍可以有适配器级超时。零超时无效。
- 公共客户端在进入适配器前检查 argv、工作目录和环境变量的 NUL 等约束、正超时、PTY 尺寸、输出 limit 和引用后端，并按 capabilities 拒绝不支持的 stdin、PTY、信号和可选操作。输入载荷、模式信息的必要性、状态竞争和 cursor 版本由适配器判断。
- 超时/断连不等于远端进程已停止。Local 在取消时清理 Unix 进程组；SSH 只保证结束本机客户端；Docker 关闭 exec attachment，不保证终止 exec；envd 关闭订阅而不隐式发送 kill；OpenShell 的原生执行超时由服务端处理；sandboxd 取消请求的清理行为由服务端决定。
- SDK 不自行重试 create/fork/exec/spawn 等不确定结果。HTTP 客户端禁用重试及重定向；kubectl 仍保留 client-go 对明确 `Retry-After` 响应的内置行为，创建始终使用明确的 `metadata.name`，同次重放不会产生另一个名称的 CR。调用方不得盲目重做超时的副作用操作。
- 资源始终显式 `delete`。丢弃 Rust/Python 客户端、输出订阅或网络连接不自动销毁沙盒。

## 后端前提和边界

### Local / SSH / Docker

Local 在本机继承环境，并应用请求的环境覆盖；它不是沙盒。SSH 需要 POSIX 远端及系统 `ssh`，使用 BatchMode，保留用户配置、SSH agent 和 known_hosts 校验，不添加跳过主机校验的选项。OpenSSH 的退出 255 无法与远端命令退出 255 完全区分，统一报告 Transport；需要无此歧义的协议时使用其他连接。

Docker 使用调用者提供的 Engine 客户端，或 Bollard 的默认连接配置。不会自动 pull 镜像。create 返回停止的容器，start 需要显式调用；stop/start 不保留进程内存；delete 强制移除容器，但不会代替调用方清理外部卷。隔离、资源限额、挂载和网络设置来自 `DockerSandboxSpec.host_config`，SDK 不为它们作安全兜底。

`DockerSandboxManager.sandboxes()` 与 `.connection(resource)` 分别提供公共生命周期和执行客户端，复用原来的 Engine 连接。绑定不检查存在性、不启动容器。独立 `DockerConnection::connect_defaults` 用于连接已有容器，使用时包装为公共 `Connection`。

Docker exec 观察原生完成后取消未被消费的 stdin，仍读完输出再返回退出码；进程仍在运行时的输入/传输错误不会被忽略。

### Pueue

调用方安装 Pueue v4，并管理 pueued、分组和并发策略。SDK 不安装、启动或关闭守护进程。CLI 必须与 daemon 位于相同执行环境，并设置 `client.read_local_logs: true`，才能通过 `pueue follow` 保留任意字节；原生远程日志协议会进行文本解码。

输出订阅在任务完成后读取合并日志，不宣称实时 streaming。独立的输出资源可以读取运行中已写入的原生日志：配置 `pueue_directory` 为同一执行目标上的 daemon 数据目录，要求 Linux 和 GNU stat/dd。所有文件访问经过注入的 Local/SSH/Docker Connection；不把远端路径当成本机路径。目录需与 config/profile 匹配，不自动猜测配置。`send_input` 仅支持 CLI 可表达的 UTF-8、无 NUL 输入，不提供关闭 stdin。清理原生任务或日志后，SDK 没有自己的副本；daemon 重启后的原生任务保留不等于进程恢复。

`probe()` 通过实际管理请求验证可访问性，配置日志访问时也检查目标依赖与目录。返回可确认的 CLI 版本，server_version 为 None；Pueue CLI 无法结构化区分的认证/连接失败保留为脱敏 Backend，注入 Connection 的结构化错误类别仍保留。静态能力表达配置，不缓存探测结果。

`pause/start/restart/kill/remove` 始终针对明确的单个 task ID。start 使用 Pueue 的原生强制开始语义，可绕过队列限制和依赖；restart 只允许终结任务，使用 `restart --in-place` 保留 ID 并覆盖上次日志。remove 由原生状态和依赖决定是否允许，绝不暗中 kill 或删除其他任务。kill 的原生回执表示接受请求，终结由 inspect/wait 确认。`ProcessOutcome.native_result` 只返回 Success、Failed、FailedToSpawn、Killed、Errored、DependencyFailed 等脱敏的原生名称；Success/Failed 保留真实退出码，Killed 等结果的 exit 为 None。订阅读取可用日志后交付 Completed；日志读取、权限、传输和协议失败仍按实际错误返回。

任务 `env` 在安全引用的队列命令内应用，不修改 Pueue CLI 的 PATH、HOME 或配置环境。

### Tmux

调用方安装 tmux 3.5 或更新版本并启动 server，保留一个 session 或自行配置 `exit-empty off`。适配器通过注入的 Connection 执行所有目标操作；tmux 管理请求始终显式指定 `-S socket_path` 和 `-N`，不隐式启动、关闭 server，不修改全局选项。`probe()` 实际访问 server，并返回可确认的 client/server version；离线、权限或版本不支持均返回真实类别的脱敏错误。Rust 使用 `Tmux::new(connection, TmuxConfig::new("/absolute/target/socket"))`，再包装为 `ProcessManager`；独立 `tmux` feature 不要求 local/ssh/docker。配置可选 program、session_prefix 和正数 request_timeout，构造不进行目标 I/O。

每个任务占用独立 session/window/pane，原生 user option 保存归属与执行代次。ProcessRef 是可保存的不透明完整身份，pty 为 True；list 只发现本前缀且归属有效的任务，不接管用户 session。前缀限制发现范围，不是权限隔离。调用方不得改写归属选项或重组被管理 session。

spawn 必须显式提供 PTY 尺寸；缺少 PTY 在创建任何资源前返回 Unsupported。创建在一个原生队列中先启动阻塞于 shell 内建 read 的占位 pane，配置本任务的 remain-on-exit、归属与尺寸，再以初始化专用的强制 respawn 启动实际命令。本 pane 的 remain-on-exit-format 为空，避免默认退出横幅把首行滚入历史；管理客户端显式使用 `-u`，保留 UTF-8 文本和结构化分隔字段。目标需要 `/bin/sh`、`env` 与支持 `-n 0 --` 的 `/usr/bin/nice`；任务 env 只应用于被管理命令，不污染 tmux 客户端。

指定 cwd 时，完整启动 argv 包含进入目录后才 exec 用户 argv 的固定 shell 门槛，任务环境在成功进入目录后应用，仍保留非 POSIX 环境键及包含 `=` 的可执行路径。相对 cwd 使用同一 Connection 目标的 `pwd -P` 解析为绝对路径，保留到后续执行。tmux 原生 chdir 失败会回退 HOME 或 `/`，因此每次初始执行和 restart 都重新进入该绝对目录，失败时实际启动进程以 125 退出，用户命令不会在回退目录执行。OS 退出状态就绪后可由 wait/inspect 读取该结果，不是 spawn 的同步目录预检查。tmux 保存完整启动 argv/cwd/env，后续 restart 不由 SDK 保存或重建任务配置。

state、wait 和 Completed 均以原生 pane 生命周期为准：pane Dead/EOF 时映射 Completed 并可返回完成。pane Dead/EOF、OS 进程退出和数值退出状态就绪可以分离；wait 返回后 OS 进程仍可能继续工作，exit=None 不能推断 OS 进程成功或已退出。wait 轮询原生 pane 状态，超时仅停止等待。可用的真实退出码、原生数字信号以及可确认的 INT/KILL/TERM 名称对应编号保留在 exit，其他原生信号以 `SIG...` 名称保留在 native_result，无可用 OS 状态时仅报告 `Dead`。

restart 只允许 dead pane，保留引用并更新原生执行代次；remove 在同一原生队列内按 dead 条件销毁任务，运行中返回 Conflict。kill 使用 kill-pane，销毁任务和画面，后续查询为 NotFound，不生成退出结果。server 消失返回连接错误，SDK 不恢复进程。

每次订阅在 subscribe 建立时绑定执行代次与原生 pane PID，只交付 Completed，不生成 Output 事件。消费与完成交付前核对代次；可检测的内部/外部 respawn 返回 Conflict，原生清理返回 NotFound。完成事件只交付一次，之后订阅结束；已交付事件的 outcome（包括 exit=None）保持不变；Process.wait/inspect 查询当前执行，后续可取得已就绪的状态。不承诺检测两次观察间无法分辨的外部修改。轮询没有独立后台任务，关闭或取消订阅不会 kill。

输入直接使用 `send-keys -H`，无 UTF-8 或 NUL 限制，不使用 paste buffer 或临时文件。为绕过 tmux 3.5 的 CLI 消息容量限制，一条经过完整身份保护的发送命令由原生 `source-file -` 从 stdin 读取，仍仅执行一次 send-keys。控制脚本是无 NUL 的 UTF-8，因此底层 bytes 和 utf8_without_nul 均可承载；无 stdin 则禁用输入及 spawn 的 stdin=true。管理器声明潜在 8192 字节上限；若底层有字节上限 B，令 L1 为实际编码器对该引用编码一个任务字节的长度，B<L1 则禁用输入，否则单任务上限为 `min(8192, 1 + (B-L1)/3)`，整数除法。查询与发送复用编码器，超出声明上限在目标 I/O 前返回 InvalidArgument，不自动拆分。空输入不发送按键；PTY 行规仍控制接收方式，逐字节接收需应用自行切换 raw 模式。

```python
# server 已由调用方启动；socket 路径属于 connection 的目标机器。
manager = sdk.ProcessManager(sdk.TmuxConfig(socket_path="/tmp/my-tmux.sock"), connection=sdk.Connection(sdk.LocalConfig()))
process = manager.spawn(["python3", "-c", "print('terminal')"], pty=(80, 24))
print(process.wait(timeout=5).exit)
screen = process.terminal.screen()  # TerminalScreen：实际 cols / rows 和文本行。
history = process.terminal.tail(lines=200)  # 只读取滚动历史，不含当前画面。
process.remove()
```

`process.terminal.capabilities()` 的 tail/screen 为 true、read 为 false；`process.output` 的 read/tail、订阅历史/实时交付声明均为 false。Tmux 订阅只交付 Completed，不合成 Output 字节。Terminal 复用完整任务归属与执行代次/PID 检查；可观察的代次变化或捕获冲突返回 Conflict，任务清理返回 NotFound。

Terminal 使用目标侧 `tmux -u -N -S ... capture-pane -p -N`，保留行尾空格和每条物理渲染行，只按 LF 分隔，不解码控制序列、不合并软换行、不捕获属性转义。screen 返回真实 cols/rows 及恰好 rows 条文本行，宽度由原生渲染列决定。tail 使用 `-S -<lines> -E -1` 的有限历史范围，空历史直接返回空页。两种查询都读取当前活动主屏或备用屏的原生 grid，不读取 copy-mode 浏览画面；备用屏无历史时为空，退出备用屏后恢复主屏，不拼接保存的历史。capture 范围见 [Tmux 3.5a 手册](https://raw.githubusercontent.com/tmux/tmux/3.5a/tmux.1)与[原生实现](https://raw.githubusercontent.com/tmux/tmux/3.5a/cmd-capture-pane.c)。

Tmux tail 的 before/after 均为 None，at_tail 为 true；同次观测可证明覆盖全部保留历史时 at_head 为 true，否则为 false。历史可以增长、淘汰、清除；清屏遵循原生 scroll-on-clear 设置。SDK 不修改该设置、不归档画面，也不使用 pipe-pane、日志文件或常驻采集进程。

### E2B / envd

E2B 控制面使用 v2 create/connect、inspect、full-memory pause、delete 和原生 fork。create 一般返回运行中沙盒；stop 是原生内存暂停，start 是 resume，不等同 Docker stop/start。权限、模板与套餐是否允许操作仍由服务端决定。

`AsyncConnection(e2b_backend, target=ref)` 和 `AsyncProcessManager(e2b_backend, target=ref)` 在首次 I/O 时只读 inspect 发现 envd token/domain，同一上下文和 target 复用原生 envd 客户端、HTTP pool 和 request_timeout。并发首次请求共享发现；取消或失败的只读发现可在下次 I/O 重试，不隐式 resume。独立 EnvdConfig 无需 E2B 生命周期。API key 与 envd access token 分开，按请求设置；E2B 代理路由通过 Sandbox ID/port headers 传递。创建生存时间由本次 E2bSandboxSpec.sandbox_timeout 提供，默认 300 秒；start/resume 与 fork 各自明确使用 300 秒，不继承任何创建请求，也不与 HTTP request_timeout 混用。

envd 的 `Start` / `Connect` 是 ConnectRPC，而不是假设为 gRPC。字节输出、stdin、信号和 PTY 使用固定的上游 protobuf schema。`status` 使用原生 List；进程不在 List 中时返回 NotFound，不能推断历史退出码。原生 End 映射为带真实 ExitStatus 的 Completed outcome；缺少完成证据的意外断流返回 Transport。重连遵循 envd 的保留窗口，不是持久日志系统。

`probe/list` 同样使用原生 List，kill 使用原生 SendSignal(SIGKILL)。固定协议没有暂停、开始、重启、历史移除和分页日志 RPC，对应操作返回 Unsupported。`ProcessRef.pty` 为 `Option<bool>`：spawn 返回已知模式，List 不包含 PTY 元信息，返回 `None`。未知模式仍可 inspect、signal、kill、wait 和订阅；send_input、close_stdin、resize 显式返回 Unsupported，不猜测 RPC 通道。应用应保存 spawn 引用，或在已知模式时显式构造引用。Pueue 返回 `Some(false)`。envd 不报告客户端/服务端版本，ManagerInfo 的两项版本为 None。

短命令结束后，SendInput/CloseStdin 可能因原生进程已移除而返回 NotFound；只有同时取得含真实 ExitStatus 的完成事件才将其视为正常完成。等待这类竞争的完成事件受控制请求超时限制，其他输入错误仍然报错。

### Kubernetes SIGs agent-sandbox / sandboxd

生命周期通过系统 kubectl 操作 `agents.x-k8s.io/v1beta1` 的 Sandbox CR，复用 kubeconfig/context/exec credential provider。PodTemplate 与 PVC 使用供应商原生 JSON 配置，交由 Kubernetes 校验。start/stop 只修改 `spec.operatingMode`，不等待 controller 完成；inspect 使用当前 generation 的 observed conditions，不能把 desired mode 当作实际状态。

Suspended 删除 Pod、保留 CR 和卷，不保留内存。sandboxd 是独立原生 gRPC Connection，不从旧 HTTP router 猜地址。其 Execute 没有 stdin 字段，非空 stdin 返回 Unsupported；连接绑定的 Start 缺少脱离/重连语义，因此首版不冒充第三层。

### NVIDIA OpenShell

使用 OpenShell v0.1.4 原生 gRPC，显式提供 gateway endpoint、workspace，以及可选的 bearer、CA、mTLS 证书/私钥。HTTPS 验证服务器证书，不读取 CLI 登录态，不自动建立代理隧道。远程网络上的明文 HTTP 不适合传凭据。

创建可以使用原生 `SandboxSpec` 或命名 workload template，二选一。exec 先只读查询 owner，转发路由 hint，然后调用原生 exec；不在不确定失败后重试。执行使用非 login shell 模式，保留 argv 和分离的字节输出。普通 exec 不等于主进程 connect：主进程的有限 replay 不作为任意进程历史接口。delete 表示服务端接受请求，不保证资源已同步消失。

同一 Backend 打开的 SandboxManager 和 Connection 复用 gateway channel、TLS、凭据与 workspace；目标绑定无需 I/O。Rust 适配器仍可直接包装 raw 实现；供应商配置与派发留在 adapters，不加入 core 的生命周期契约。

## Rust 使用

从本目录执行；要求 Rust 1.89+，验证使用 Rust 1.99。核心不依赖任何供应商 SDK，适配器默认只开启 `local`，使用 feature 按需启用：

```toml
[dependencies]
opensol-core = { path = "../opensol/crates/core" }
opensol-adapters = { path = "../opensol/crates/adapters", default-features = false, features = ["docker", "pueue"] }
```

可编译的组合示例在 [`examples/`](examples/)：

Rust 使用供应商无关的 `opensol_core::{Backend, SandboxManager, Connection, ProcessManager}`，配置与规格来自 adapters。`Backend::open(config, connection)`、`SandboxManager::open(source)`、`Connection::open(source, target)`、`ProcessManager::open(source, target, connection)` 都需要 await；source 可为原生配置、adapters::BackendConfig 枚举或 `&Backend`。目标与依赖用 Option 显式传递。第三方仍可通过 `::new(raw_adapter)` 直接构造，也可实现 core 的 BackendConfig/BackendAccess 扩展，无需注册。

```sh
cargo run -p opensol-adapters --example local_exec
# 需要已存在的镜像、Docker daemon，以及镜像内可作为主命令运行的 pueued。
PUEUE_IMAGE=your-pueue-image cargo run -p opensol-adapters --features docker,pueue --example docker_pueue
# 创建并显式删除真实的计费资源，仅在准备好云凭据后运行。
E2B_API_KEY=... cargo run -p opensol-adapters --features e2b --example e2b_envd
```

## Python 使用

构建与使用详见 [`bindings/python/README.md`](bindings/python/README.md)。示例只使用本机，不创建服务：

```python
import opensol as sdk

connection = sdk.AsyncConnection(sdk.LocalConfig())
result = await connection.exec(["printf", "%s", "hello\n"], timeout=5)
assert result.success
assert result.stdout == b"hello\n"

# 在同步调用方中可以使用同一客户端的阻塞视图。
blocking = connection.to_connection()
assert blocking.exec(["true"]).success
asynchronous = blocking.to_async_connection()
```

`AsyncBackend(config)` 保留 Engine/gateway/HTTP 客户端、凭据、作用域和超时。`AsyncSandboxManager(backend)`、`AsyncConnection(backend, target=ref)`、`AsyncProcessManager(backend, target=ref)` 直接返回固定业务类型。E2B 在每个 target 的首次 I/O 时只读发现 envd，随后两个入口共享该原生客户端及 HTTP pool；独立 EnvdConfig 无需 E2B 生命周期。新上下文可重新发现访问参数，不存在配置值的全局缓存。

Async* 的公共 I/O 方法都是 `async def`：调用只创建 coroutine，执行 coroutine 时才创建并 await 原生 Future，可直接交给 `asyncio.create_task()`。构造、配置与规格、get、本地视图和属性仍同步：

```python
import asyncio
import opensol as sdk

async def main():
    connection = sdk.AsyncConnection(sdk.LocalConfig())
    result = await connection.exec(["printf", "%s", "hello\n"], timeout=5)
    print(result.stdout)
    # pueued 和配置文件由调用方提供。
    processes = sdk.AsyncProcessManager(sdk.PueueConfig(config_file="/path/to/pueue.yml"), connection=connection)
    process = await processes.spawn(["python3", "-c", "print('job')"])
    subscription = await process.output.subscribe()
    try:
        async for event in subscription:
            if event.outcome is None:
                print(event.channel, event.data)
    finally:
        await subscription.aclose()  # 只关闭订阅；终止进程需显式 signal。

asyncio.run(main())
```

取消 `next_event` 或等待超时后可继续读取，已从 Rust 消费但尚未交付 Python 的一条事件或终结错误会保留。等待完成使用 `process.wait(timeout=...)`；需要输出时消费订阅并从 Completed 事件取得该次执行的结果。`aclose` 可重复调用并唤醒阻塞读取，不终止任务。取消 create/spawn/exec 不表示远端未执行或已停止，也不触发自动重试。详见 [Python 订阅与取消](bindings/python/README.md#输出订阅与取消)；[本地异步示例](examples/async_local.py) 可直接运行。

## 进程、Output 与 Terminal

公共 ProcessManager 负责构造、后端信息、capabilities、probe、list、spawn、get。`spawn` 返回 Process；已有引用通过 `manager.get(ref)` 本地绑定：

| 对象 | 公共入口 |
| --- | --- |
| `Process` | 引用、capabilities、inspect、wait、pause、start、restart、kill、remove、signal、send_input、close_stdin、resize；只读 output、terminal |
| `Output` | capabilities、read、tail、subscribe；带 channel 的原始 bytes |
| `Terminal` | capabilities、read、tail、screen；上游已渲染的文本行 |
| `OutputSubscription` | 一次输出订阅；Rust 使用 events / wait_events，Python 使用 next_event / close 或 aclose |

`Process` 绑定公共 ProcessManager 和 ProcessRef，构造与丢弃都不做远端操作，也不缓存权威状态。Rust/Python 均可调用 `manager.get(ref)`；Rust 也可以使用 `Process::new(manager, ref)`。公共 `spawn` 只返回 Process。Pueue/Tmux 不建立或保存初始订阅，每次 `process.output.subscribe()` 都绑定本次原生可观察的执行，spawn 对象、clone、已有 Output 视图和重新绑定对象遵循相同时点。envd 的执行不可 restart，保留必要 Start 原始流；第一次 subscribe 接管它，Process/Output clone 共享一次移交，并发接管至多一方取得 Start，其余走原生 Connect。两种流的输出覆盖范围遵循原生保留窗口，不承诺相同历史。Python 通过只读 `process.ref` 返回 ProcessRef，Rust 使用 `process.reference()`；订阅不公开任务引用。

属性、视图构造及 capabilities 只做本地绑定，不 probe、查询、重连或采集。异步客户端的属性同步返回 AsyncOutput/AsyncTerminal 视图，I/O 方法都是 coroutine。Output 的 terminal channel 仍表示可含终端控制序列的 PTY 原始字节，与 Terminal 的文本表示独立；SDK 不在两种表示之间转换。

`raw::ProcessManagerAccess` 的单任务操作继续接受 ProcessRef；spawn 返回 `raw::SpawnedProcess { reference, initial_subscription }`。执行可替换的后端必须返回 None，不可替换的后端可供应必需的初始流。适配器使用 `OutputSubscription::new(reference, delivery, events)` 保存来源描述，订阅引用仍私有；`OutputSubscription.capabilities()` 返回固定的实际 SubscriptionDelivery。同步 process_capabilities 返回 ProcessCapabilities，公共查询和任务操作共用它；output_access / terminal_access 只 clone 原生客户端，各自能力钩子接收 ProcessRef 并本地裁剪。未供应视图 access 时原生能力为空，但真实持有的初始流仍可移交。第三方可用 `Output::new(access, reference)` 或 `Terminal::new(access, reference)` 独立包装一种表示。裁剪不得新增操作、信号、channel，放宽输入限制或升级生命周期保证；声明矛盾属于适配器契约错误，不以探测修正或全局缓存失败。

```python
manager = sdk.ProcessManager(sdk.PueueConfig(config_file="/path/to/pueue.yml",
                    pueue_directory="/path/to/pueue-data"), connection=sdk.Connection(sdk.LocalConfig()))
print(manager.probe().client_version)
process = manager.spawn(["python3", "-c", "print('managed')"])
page = process.output.read(max_bytes=65536)
for chunk in page.chunks:
    print(chunk.channel, chunk.data)
saved_cursor = page.after.value  # 可由应用保存
next_page = process.output.read(cursor=sdk.OutputCursor(saved_cursor))
previous_page = process.output.read(cursor=next_page.before, direction="backward")
last_page = process.output.tail(max_bytes=4096)
print(process.inspect().state, next_page.at_tail)
```

两种表示分别查询能力。OutputCapabilities 包含 read/tail、仅描述分页的 read_channels，以及 subscribe.initial/reconnect 两种可选 SubscriptionDelivery。每个来源独立声明 channels、historical_output、streaming_output、completion；来源存在但 channels 为空表示只交付 Completed，两个来源均 None 才不能订阅。历史保证仅覆盖原生仍保留的该次执行输出，实时不保证完整生命周期日志或无丢失重连。Pueue 配置目录后 read/tail 的 channel 为 Combined，reconnect 始终 Combined、历史 true、实时 false、NativeTask。Tmux 无分页，reconnect 为仅 Completed、NativeTask；Terminal.tail/screen 为 true，read 为 false。

envd 无分页；Start 根据实际 spawn 模式声明 Stdout/Stderr 或 Terminal，Connect 的可能 channel 集合始终是 Stdout/Stderr/Terminal，不从可修改的 PTY 提示推导分离保证。两种来源均历史不保证、实时 true、OsExit；原生事件违反该来源 channel 时返回 Backend，不改写 channel。管理器 output.initial 描述新建时可能供应的流；绑定 Output.initial 仅来自共享槽中确实未移交的流，通过 get 不产生初始流。Process/Output clones 共享一次原子移交，接管后相关视图 initial 均变为 None，reconnect 不变；并发查询不预留。每次 subscribe 返回的实际来源可从订阅 capabilities 查询，完成、关闭或取消读取均不改变它。查询单任务控制能力不读取该槽。

`process.wait(timeout=...)` 查询原生任务当前执行的完成状态；订阅通过一次 Completed 事件交付其绑定执行的结果，随后结束。Pueue 在每次 subscribe 建立时绑定可观测的原生执行，延迟消费也不跟随任务 ID 的重启或替换；wait/follow 前后发现执行改变返回 Conflict，任务清理返回 NotFound。正常的同一 Queued 执行开始仍可消费，已经交付的完成事件继续属于原来的执行。与原生 restart 并发的 subscribe 可绑定操作期间观察到的执行，不提供跨进程原子快照；restart 已完成后新建订阅观察新执行。SDK 不归档被替换的旧日志。关闭或丢弃订阅不终止任务，资源仍由调用方显式清理。

OutputPage 包含 chunks、before/after、at_head/at_tail；TerminalPage 对应 lines 和 TerminalCursor。before/after 是本页前后边界：after 向前、before 向后读取相邻内容且不重复；反向页内仍按原生顺序返回。无 cursor 时 forward 从保留头部、backward 从本次观测尾部开始；tail 直接取得最后一页，不依赖 read 能力。空且已知位置的页允许两个边界相同，不能证明位置时边界为 None。at_head 无法确认时为 None，at_tail 只表示本次观测尾部，与任务完成无关。

Output 默认 65,536 字节，整数范围 1–1,048,576，限制全部 chunks 合计字节数；Terminal 默认 200 行，整数范围 1–10,000。公共边界在目标 I/O 前校验大小和方向，目标侧有界读取，立即返回，不先下载全量再切片。OutputCursor / TerminalCursor 是不同类型，可保存 value；编码绑定目标、任务、执行、表示及可观察的文件身份与大小，不携带凭据，也不能选择目标路径。格式非法返回 InvalidArgument，可检测的不相容变化返回 Conflict，原生任务/日志清理返回 NotFound，不重置到开头或跳过缺失数据。

Pueue 页保持 Combined bytes，通过同一 Connection 在同一打开的日志描述符上 stat/dd，观察大小后计算正向、反向或尾部范围；请求前后核对执行与原生身份。尚未开始的任务返回空页，不读上次残留日志；同一 Queued 执行的初始空 cursor 可以在其开始后继续使用，无法确认同次执行的转换返回 Conflict。文件身份和大小无法检测两次请求之间截断后重新写长的全部历史，也无法识别完整克隆目标。SDK 不归档被上游清除的数据，不增加输出保留缓冲、终端解释器、后台采集、持久化或 daemon 管理。

Rust 使用相同 DTO 和 `ReadDirection`，大小显式传入：

```rust,ignore
let output = process.output();
let page = output.read(None, ReadDirection::Forward, 65_536).await?;
let previous = output.read(page.before.as_ref(), ReadDirection::Backward, 65_536).await?;
let last = output.tail(4096).await?;
let screen = process.terminal().screen().await?;
```

## 生成与验证

协议来源与固定版本见 [`protocols/README.md`](crates/adapters/protocols/README.md)。上游文件由 `scripts/update-protocols.sh` 按固定版本下载并核对 SHA-256；Rust 通过 vendored protoc 在 Cargo `OUT_DIR` 生成。不手工改下载文件或生成代码。

流程测试需要真实进程、SSH、Pueue、tmux >= 3.5、kubectl、OpenSSL 和 Docker socket，必须在容器中运行，不以宿主机 skip 作为通过。构建测试镜像不会创建 Kubernetes 或云沙盒：

```sh
docker build -f Dockerfile.tests -t opensol-tests:latest .
docker run --rm \
  -v "$PWD:/workspace:ro" \
  -v opensol-target:/target \
  -v opensol-registry:/usr/local/cargo/registry \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -e CARGO_TARGET_DIR=/target \
  -e CARGO_BUILD_JOBS=2 \
  -e OPENSOL_TEST_IMAGE=opensol-tests:latest \
  opensol-tests:latest
```

Docker socket 具有宿主机管理权限，只对可信代码运行。测试会创建并删除隔离的 Docker 容器、sshd、pueued 和 tmux server；不启动 Kapy。脚本执行格式检查、各 feature 编译、Rust 测试/Clippy/rustdoc、构建并安装 Python wheel，再运行 Python 绑定测试。Python envd fixture 使用同一固定 schema，由 grpcio-tools 在临时目录生成协议类型；它不是 wheel 的运行时依赖。

Local、SSH、Docker、Pueue、Tmux 使用真实运行时验证；Tmux 覆盖短命令退出、二进制输入、resize、渲染快照、代次绑定及注入目标边界。E2B/envd、sandboxd、OpenShell 使用固定 schema 的本地 HTTP/ConnectRPC/gRPC fixture；gRPC 另验证真实 TLS 的 CA/主机名校验和必需的 mTLS 客户端身份；agent-sandbox 使用真实 kubectl 对接本地 Kubernetes discovery/CR fixture。后者验证协议与参数边界，不代表已通过真实云服务、Kubernetes controller 或 OpenShell 部署的端到端认证测试。
