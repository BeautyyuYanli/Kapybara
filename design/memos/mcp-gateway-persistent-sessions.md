# 修改 Memo：`packages/mcp_gateway` 支持常驻（Resident / Persistent）会话模式

关联文档：[VoltAgent MCP-over-Tunnel 规范](../voltagent/06-transport-mcp-and-oar.md) §2 · [Kapy SPI 集成包](../voltagent_kapy_integration/README.md) · 目标包：[packages/mcp_gateway/README.md](../../packages/mcp_gateway/README.md)

> **状态**：延后改造备忘录（`packages/mcp_gateway` **已移出当前 VoltAgent 设计范围**，尚未修改 `packages/mcp_gateway/` 代码；待后续具备精力落地常驻会话模式后再接入 VoltAgent）  
> **目标包范围**：仅改动 `packages/mcp_gateway` 内部实现，保持其**零 VoltAgent / 零 PostgreSQL / 零 Redis 反向依赖**的独立包边界。

---

## 1. 背景与源码级现状诊断

当前 `packages/mcp_gateway` 采用的是完全无状态的 **serverless / per-request** 上游连接模型，对应以下两处核心源码实现：

1. [gateway.py:150-156](../../packages/mcp_gateway/src/mcp_gateway/gateway.py#L150-L156)：`StdioTransport(..., keep_alive=False)`，每次 MCP 请求（`list_tools`、`call_tool`、`read_resource`）都会重新拉起上游 `stdio` 子进程并在该次调用返回时立即关闭；
2. [gateway.py:182-194](../../packages/mcp_gateway/src/mcp_gateway/gateway.py#L182-L194)：`GrantedProvider._proxy()` 在每次查询和调用时都新建一个 `ProxyProvider(lambda: _client(...), cache_ttl=0)`，每次调用都会对上游 HTTP/SSE MCP 重新发起 `initialize` 握手并在调用结束后关闭会话。

这一设计在无状态多副本 HTTP/JWE 场景下保证了零跨用户缓存与零跨租户凭据串流，但接入 VoltAgent 运行时后暴露出三个明确短板：
- **无法承载有状态上游 MCP**：依赖跨多次 `tools/call` 维持内存状态的上游（如浏览器会话、交互式 REPL、有状态数据库连接/事务）在 `per_request` 模式下每次调用都会丢状态；
- **重型 `stdio` 上游冷启动开销过高**：例如基于 `uvx` / `npx` 的 `stdio` 上游在一次 Agent Turn 内被调用 10 次就会冷启动 10 次进程，且 `list_tools` 与 `call_tool` 分别建连；
- **VoltAgent 内嵌 ASGI 模式缺少无 JWE 凭据注入与显式会话回收钩子**：在 `voltagent-worker` 的 Reverse-H2 隧道后方（模式 A），请求已经过 `TunnelContext` 认证，需要复用长驻 `FastMCP` 实例和会话池，并在 `TransportTunnel` 关闭或撤销时立即释放该隧道对应的全部上游会话。

---

## 2. 设计目标与安全不变量

本次改造旨在为 `packages/mcp_gateway` 引入**常驻上游会话能力**，同时严格维持全部既有安全红线：

1. **三态显式模型，保留 `per_request` 兼容**：新增 `session_mode: "per_request" | "downstream_session" | "gateway"`；原有纯无状态行为仍可按上游显式保留；
2. **绝不跨用户 / 跨令牌泄漏凭据或组件缓存**：
   - `downstream_session` 模式下，上游会话、子进程与会话内工具列表缓存严格绑定 `(downstream_session_id, jti, namespace)`（HTTP/JWE）或 `(session_key, namespace)`（嵌入式 / inline）；
   - `gateway`（进程级共享常驻）模式**强制 fail-closed**：严禁配置任何按客户端下发的凭据（`credential_env`、`auth_factory` 或任意非空 `UpstreamCredentials`）；
3. **诚实故障，绝不静默重放有副作用调用**：上游断连或子进程崩溃时，当次在途 RPC 立即返回错误（契合 VoltAgent `voltagent_tool_effects` 诚实记录契约），绝不自动重试；
4. **生命周期确定可回收**：所有常驻上游客户端与 `stdio` 子进程统一纳入 `UpstreamSessionPool`，受 FastMCP `lifespan`、下游 `DELETE /mcp`、`token.exp` 到期、`idle_timeout`、显式 `close_session()` 与硬上限配额共同托管，不产生僵尸进程或泄漏连接。

---

## 3. 配置与数据模型变更（`models.py`）

### 3.1 新增类型与上游配置字段

```python
SessionMode = Literal["per_request", "downstream_session", "gateway"]
ReconnectPolicy = Literal["on_next_request", "fail_session"]
```

在 `HTTPUpstream` 与 `StdioUpstream` 上新增可选字段（均带向后兼容默认值）：

| 字段 | 类型与默认值 | 语义与约束 |
| --- | --- | --- |
| `session_mode` | `SessionMode = "per_request"` | `"per_request"`：维持现有单次建连语义；<br/>`"downstream_session"`：按单个下游 MCP 会话常驻复用；<br/>`"gateway"`：按整个 Gateway 进程生命周期共享常驻（仅限无个体凭据上游） |
| `idle_timeout` | `float = 300.0`（`> 0`） | 仅对 `"downstream_session"` 生效：超过该空闲秒数未活跃则由后台 Reaper 回收 |
| `tool_cache_ttl` | `float = 0.0`（`>= 0`） | 仅对常驻模式（`"downstream_session"` / `"gateway"`）生效，限定在对应会话/网关隔离作用域内缓存 `list_tools/resources/prompts` 元数据；收到上游 `notifications/*/list_changed` 立即失效 |
| `reconnect_policy` | `ReconnectPolicy = "on_next_request"` | 常驻上游异常断开后的策略：`"on_next_request"` 允许下次新调用懒重建（适合重型无状态 `stdio`）；`"fail_session"` 将该 `(session, namespace)` 标为 `tainted` 直至下游重建会话（**有状态上游强烈推荐**，防止静默丢状态后误操作） |

### 3.2 全局池限额字段（`GatewayConfig` / `InlineGatewayConfig`）

| 字段 | 类型与默认值 | 语义 |
| --- | --- | --- |
| `max_resident_sessions` | `int = 256`（`>= 1`） | 单个 Gateway 实例允许同时驻留的下游会话上限，超限拒绝新建常驻会话并报受控错误 |
| `max_stdio_processes` | `int = 64`（`>= 1`） | 单个 Gateway 实例允许同时存活的常驻 `stdio` 子进程总数硬上限，防资源耗尽 |
| `reaper_interval` | `float = 30.0`（`> 0`） | 后台过期/空闲回收协程的扫描周期（秒） |

### 3.3 Fail-Closed 校验规则（`models.py` & `gateway.py:validate_grants`）

1. **`session_mode == "gateway"` 严禁个体凭据**：
   - `StdioUpstream` 若 `session_mode == "gateway"` 且 `credential_env` 非空 -> 配置校验直接报错；
   - `create_gateway` / `create_stdio_gateway` 若 `namespace` 配置了 `auth_factory` 且 `session_mode == "gateway"` -> 构造直接报错；
   - `validate_grants` 对 `session_mode == "gateway"` 的上游，仅允许空授权 `UpstreamCredentials()`（用于授权可见性）；若 grant 携带任意 `bearer` / `basic` / `headers` / `env` / `custom`，立即拒绝该 token/配置。
2. **`session_mode == "per_request"` 与 `tool_cache_ttl`**：若同时设置 `tool_cache_ttl > 0`，校验报错（防止误以为无状态模式存在缓存）。

---

## 4. 核心架构：`UpstreamSessionPool`（新增 `sessions.py`）

### 4.1 隔离键（`SessionKey`）与所有权矩阵

| 运行形态 | `session_mode` | `SessionKey` | 宿主 / 终止触发源 |
| --- | --- | --- | --- |
| **HTTP / JWE（`create_gateway`）** | `downstream_session` | `("http", mcp_session_id, token.client_id [jti], namespace)` | 下游 `DELETE /mcp`、FastMCP 会话关闭、`token.exp` 到期、`idle_timeout`、Gateway lifespan 关闭 |
| **内嵌 `grant_resolver`（VoltAgent 模式 A）** | `downstream_session` | `("embedded", resolved.session_key [tunnel_id], namespace)` | 宿主显式调用 `await pool.close_session(tunnel_id)`（`TransportTunnel` 销毁 / `force` cancel / 撤销）、`resolved.expires_at` 到期、`idle_timeout`、lifespan 关闭 |
| **Inline `stdio`（`create_stdio_gateway`）** | `downstream_session` | `("stdio", "inline", namespace)` | `stdio` 管道 EOF / `SIGTERM` / `gateway` 退出、`idle_timeout` |
| **任意形态（仅无个体凭据上游）** | `gateway` | `("gateway", "__shared__", namespace)` | Gateway lifespan 关闭（懒初始化或可选预热） |

> **关键 Fail-Closed 约束（HTTP 无 `Mcp-Session-Id` 场景）**：在 HTTP/JWE 模式下，若某上游配置了 `session_mode == "downstream_session"` 但下游请求未建立/未携带有效 `Mcp-Session-Id`，**必须直接返回 `MCPError` 拒绝**，绝不静默降级为无状态或退化到共享键。

### 4.2 数据结构与两级并发锁

```python
@dataclass
class ResidentEntry:
    key: SessionKey
    namespace: str
    is_stdio: bool
    lock: asyncio.Lock                 # 仅保护单条目的懒建连、重建与关闭，不阻塞其他租户/上游
    stack: AsyncExitStack | None = None
    client: ProxyClient | None = None
    provider: ProxyProvider | None = None
    created_at: float = 0.0
    last_active_at: float = 0.0
    expires_at: float | None = None    # 来自 token.exp 或 resolved.expires_at
    tainted: bool = False              # reconnect_policy == "fail_session" 触发后置 True
```

并发与连接管理规则：
1. **两级锁防队头阻塞**：
   - 全局 `_pool_lock` 仅在内存中查找/占位 `ResidentEntry` 与核扣 `max_resident_sessions` / `max_stdio_processes` 计数（微秒级，绝不持锁做网络/子进程 I/O）；
   - 单条目 `entry.lock` 仅保护首次懒建连（`await stack.enter_async_context(client)`）与关闭，防止同会话并发 `list_tools` + `call_tool` 重复拉起两次 `stdio` 进程；建连完成后，正常 RPC 并发复用同一常驻 `ProxyClient`（JSON-RPC 请求按 ID 多路复用）。
2. **`StdioTransport` 常驻化与进程组清理**：
   - 常驻模式下构造 `StdioTransport(server.command, server.args, env=env, cwd=server.cwd, keep_alive=True)`（`per_request` 仍保持 `keep_alive=False`）；
   - 关闭条目时退出 `AsyncExitStack`，对 `stdio` 子进程执行有界优雅退出（`SIGTERM` -> 最长等待 3 秒 -> `SIGKILL` 进程组），防止异常子进程残留僵尸。
3. **会话级组件缓存与上游变更通知**：
   - `ResidentEntry.provider` 使用固定常驻的 `ProxyProvider(client_factory_returning_resident_client, cache_ttl=server.tool_cache_ttl)` 并挂载 `DotNamespace(namespace)`；
   - 因为每个 `SessionKey` 拥有独立的 `ResidentEntry`，`tool_cache_ttl > 0` 仅在该会话内生效，**绝不跨用户共享**；若上游推送 `notifications/tools/list_changed`（或 resources/prompts 变更），清除该条目的本地缓存并经 FastMCP 转发通知给下游。

### 4.3 断连故障处理（不静默重放）

```mermaid
flowchart LR
    Call["下游 MCP RPC 调用"] --> Check{"entry.tainted?"}
    Check -- "是" --> ErrTainted["直接返回 MCPError<br/>(提示上游会话已中断，需重建下游会话)"]
    Check -- "否" --> Ensure["按 entry.lock 懒建连<br/>并刷新 last_active_at"]
    Ensure --> Exec["通过常驻 ProxyClient 执行 RPC"]
    Exec -- "成功" --> Ok["返回结果"]
    Exec -- "断连 / 子进程退出 / 上游 404 Session" --> Evict["关闭并驱逐坏 ProxyClient<br/>（绝不自动重试本次 RPC）"]
    Evict --> Policy{"reconnect_policy?"}
    Policy -- "fail_session" --> Mark["置 entry.tainted = True"] --> ErrFail["返回脱敏 MCPError"]
    Policy -- "on_next_request" --> ErrFail
```

### 4.4 生命周期回收闭环（Lifespan + `DELETE /mcp` + Reaper + 显式关闭）

1. **FastMCP Lifespan 绑定**：`create_gateway` / `create_stdio_gateway` / `create_embedded_gateway` 均将 `UpstreamSessionPool.lifespan()` 挂入 `FastMCP(..., lifespan=...)`：
   - 启动时拉起后台 `_reaper_loop` 协程；
   - 退出时取消 `_reaper_loop` 并并发关闭池内全部 `ResidentEntry`（含 `gateway` 级共享条目与全部 `downstream_session` 条目）。
2. **后台 Reaper**：每 `reaper_interval` 扫描 `downstream_session` 条目，满足 `now >= entry.expires_at` 或 `now - entry.last_active_at >= server.idle_timeout` 时移出池并异步关闭。
3. **下游 `DELETE /mcp` 即时释放**：在 HTTP Streamable HTTP ASGI 层挂钩下游会话终止（`DELETE <path>` 携带 `Mcp-Session-Id` 且鉴权通过，或 FastMCP 内部 session teardown 回调），立即调用 `await pool.close_by_downstream_session(mcp_session_id)` 释放该会话名下所有上游连接与子进程，无需等待 `idle_timeout`。
4. **每次请求依然强制核验 `exp` 与 `jti`**：即便 Reaper 尚未扫到刚过期的条目，下次请求到达时 `JWETokenVerifier` 立即返回 `401`，且 `SessionKey` 包含 `jti` 保证旧会话绝不能被另一枚新 JWE 劫持。

---

## 5. 协同补齐 VoltAgent 内嵌所需的两处轻量接口扩展

为避免 `voltagent-worker` 在模式 A（Reverse-H2 隧道内嵌 `mcp_gateway`）绕路编解码 JWE 或每 Turn 重建 `FastMCP` 对象，本次改造同步在 `gateway.py` 提供两项零侵入扩展：

1. **嵌入式 `grant_resolver` 入口（`create_embedded_gateway`）**：
   ```python
   @dataclass(frozen=True)
   class ResolvedGrantContext:
       session_key: str                                   # 如 VoltAgent 的 tunnel_id
       upstreams: Mapping[str, UpstreamCredentials]
       expires_at: float | None = None

   GrantResolver = Callable[[], ResolvedGrantContext | None]

   def create_embedded_gateway(
       config: GatewayConfig,
       grant_resolver: GrantResolver,
       *,
       auth_factories: Mapping[str, AuthFactory] | None = None,
       pool: UpstreamSessionPool | None = None,
   ) -> tuple[FastMCP, UpstreamSessionPool]: ...
   ```
   - `voltagent-worker` 在 Reverse-H2 ASGI Router 中通过 `contextvars` 注入当前 `TunnelContext` 供 `grant_resolver` 读取；
   - `TransportTunnel` 销毁、`force` cancel 或收到 `POST /v3/revocations` 时，`voltagent-worker` 直接调用 `await pool.close_session(tunnel_id)` 即时释放该隧道的全部常驻上游连接与 `stdio` 子进程。
2. **单命名空间视图辅助（服务 VoltAgent `/mcp/ext/{server_id}`）**：
   - 在 `GrantedProvider` / `create_embedded_gateway` 支持可选 `strip_namespace: bool = False`（仅在单上游视图下允许），或由 VoltAgent 路由层在 `grant_resolver` 中仅授权 `{server_id: grant}`，复用同一套 `UpstreamSessionPool` 与隔离键逻辑，避免重复造第二套代理。

---

## 6. 多副本部署拓扑约束（HTTP / JWE 模式 B）

启用常驻模式后，独立部署 `mcp-gateway serve` 的运维前提变化必须在文档中明确标注：

| 配置情况 | 多副本 LB 要求 | 故障转移行为 |
| --- | --- | --- |
| 全部上游为 `session_mode="per_request"` | **无需 Sticky Session**（完全无状态） | 任意副本无感切换 |
| 存在 `session_mode="downstream_session"` 上游 | **必须按 `Mcp-Session-Id` 请求头配置 Sticky Routing**（或单实例部署，或改用 `voltagent-worker` 内嵌模式 A） | 某副本重启后，下游收到会话不存在错误并重建 MCP Session；VoltAgent 侧对在途失败保留诚实 `ToolEffect` |
| 存在 `session_mode="gateway"` 上游 | 无需 Sticky Session（每副本各自持有无状态/只读共享常驻连接） | 副本独立重启自愈 |

---

## 7. 逐文件改造清单与测试验证矩阵

### 7.1 代码与文档改动范围

| 文件 | 改动摘要 |
| --- | --- |
| `packages/mcp_gateway/src/mcp_gateway/models.py` | 新增 `SessionMode`、`ReconnectPolicy`；为 `HTTPUpstream` / `StdioUpstream` 添加 `session_mode`、`idle_timeout`、`tool_cache_ttl`、`reconnect_policy`；为 `GatewayConfig` / `InlineGatewayConfig` 添加 `max_resident_sessions`、`max_stdio_processes`、`reaper_interval` 及 fail-closed 校验 |
| `packages/mcp_gateway/src/mcp_gateway/sessions.py`（**新增**） | 实现 `SessionKey`、`ResidentEntry`、`UpstreamSessionPool`（两级锁、配额护栏、Reaper、按 `downstream_session_id` / `session_key` 精确关闭、`tainted` 状态机、`stdio` 进程组优雅回收与 `lifespan` 上下文） |
| `packages/mcp_gateway/src/mcp_gateway/gateway.py` | 改造 `_client` 支持 `keep_alive=True`；改造 `GrantedProvider` 按 `session_mode` 分派 `per_request` vs. `UpstreamSessionPool`；挂接 `FastMCP` lifespan 与 `DELETE /mcp` 清理钩子；新增 `ResolvedGrantContext`、`GrantResolver` 与 `create_embedded_gateway` |
| `packages/mcp_gateway/src/mcp_gateway/cli.py` | `serve` / `stdio` 透传新配置字段并在退出时确保 lifespan 清理；无需新增复杂 CLI 参数（全部通过配置 JSON 声明） |
| `packages/mcp_gateway/src/mcp_gateway/__init__.py` | 导出 `SessionMode`、`ReconnectPolicy`、`ResolvedGrantContext`、`GrantResolver`、`UpstreamSessionPool`、`create_embedded_gateway` |
| `packages/mcp_gateway/README.md` | 更新“聚合契约”与“部署说明”章节，补充三种 `session_mode`、Sticky Session 约束、配额与常驻生命周期说明 |

### 7.2 必覆盖测试矩阵（新增 `packages/mcp_gateway/tests/test_persistent_sessions.py`）

1. **有状态 HTTP 上游跨调用保活**：本地测试 MCP Server 维护 session 内计数器，`session_mode="downstream_session"` 下连续多次 `call_tool` 递增同一计数器，`per_request` 下每次归零；
2. **常驻 `stdio` 子进程 PID 复用与清理**：`downstream_session` 下多次调用返回相同子进程 PID；收到 `DELETE /mcp`、inline stdio EOF 或 ASGI lifespan 退出后子进程在宽限期内退出（无残留）；
3. **多租户 / 跨 `jti` 严格隔离**：同一 `subject` 的两枚不同 JWE 或两个不同 `Mcp-Session-Id` 各自获得独立上游会话与独立 `tool_cache_ttl` 缓存，互不可见；
4. **安全 Fail-Closed 校验**：
   - `session_mode="gateway"` 绑定 `credential_env`、`auth_factory` 或非空 grant 时立即报错拒绝；
   - HTTP `downstream_session` 缺少 `Mcp-Session-Id` 时 fail-closed 拒绝；
5. **Reaper 到期与空闲回收**：短 `idle_timeout` 与短 `token.exp` 触发后，Reaper 自动关闭上游连接与 `stdio` 子进程并释放配额计数；
6. **上游崩溃与 `reconnect_policy`**：强杀常驻 `stdio` 子进程后，当次调用立即报错且不静默重试；`on_next_request` 下一次调用拉起新 PID；`fail_session` 下后续调用持续报错直至下游新建会话；
7. **并发与配额过载保护**：并发 `list_tools` + `call_tool` 仅拉起 1 个 `stdio` 子进程；超出 `max_resident_sessions` / `max_stdio_processes` 时返回受控错误且不破坏已有会话；
8. **嵌入式 `create_embedded_gateway` + `grant_resolver`**：通过 `contextvars` 切换 `tunnel_id` 隔离上游会话，调用 `await pool.close_session(tunnel_id)` 后立即回收该隧道的常驻子进程且不影响并发其他隧道。
