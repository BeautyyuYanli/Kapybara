# `kapy_integration` 设计文档（`packages/kapy_integration`）

返回全局总览：[../README.md](../README.md) · VoltAgent 接口与 SPI 契约：[../voltagent/05-interfaces.md](../voltagent/05-interfaces.md) §3 · VoltAgent 共用 SPI 管道：[../voltagent/08-standalone-adapter-and-shared-plumbing.md](../voltagent/08-standalone-adapter-and-shared-plumbing.md) · Kapy 产品应用设计：[../kapy/README.md](../kapy/README.md) · Dify 宿主集成对照：[../voltagent_dify_integration/foundation/01-host-adapter-and-auth.md](../voltagent_dify_integration/foundation/01-host-adapter-and-auth.md)

---

## 1. 定位、所有权与零耦合边界

`packages/kapy_integration/` 是一个**独立 Python 包**（`kapy-integration`，工具栈 `uv` + `pyrefly`），是 `apps/voltagent/server` 在启动时通过配置项 `VOLTAGENT_INTEGRATION` 可选加载的 **Outbound SPI `Protocol` 实现包**。

它与 `apps/voltagent/server` 和 `apps/kapy/backend` 之间保持严格的单向与网络边界：

```mermaid
flowchart LR
    subgraph VA["apps/voltagent/server（独立进程 · 独立 PG & Redis · API v3）"]
        LDR["voltagent.spi.loader<br/>读取 VOLTAGENT_INTEGRATION=kapy"]
        SPI["voltagent.spi.protocols<br/>5 个 Outbound SPI Protocol"]
        WK["voltagent-worker 运行时"]
        WK --> SPI
        LDR -. "启动时动态加载" .-> PKG
    end

    subgraph PKG["packages/kapy_integration（独立 Python 包）"]
        ADP["kapy_integration:build_adapter()"]
        IMPL["KapyAdmissionProvider · ModelGateway · ArtifactStore<br/>ActorCallbackSink · TelemetrySink"]
        ADP --> IMPL
    end

    subgraph KAPY["apps/kapy/backend（独立 FastAPI 服务 · 独立 DB）"]
        INT["POST /internal/voltagent/wake-admission<br/>POST /internal/voltagent/actor-callbacks（可选）"]
    end

    IMPL -- "仅走显式 HTTP 契约<br/>X-Kapy-Internal-Token" --> INT
    IMPL -- "直连 LLM / 本地或 S3 存储 / OTLP" --> EXT["外部基础设施"]
```

三条强制架构不变量：
1. **`apps/voltagent/server` 零静态依赖 `kapy_integration`**：VoltAgent 通过标准 Python entry point（`[project.entry-points."voltagent.integrations"] kapy = "kapy_integration:build_adapter"`）或 `module:factory` 在启动时动态加载；不安装本包时，VoltAgent 仍可用内置 `VOLTAGENT_INTEGRATION=standalone` 独立运行；
2. **`kapy_integration` 只依赖 `voltagent.spi` 协议层**：仅导入 `voltagent.spi.protocols` 的 `Protocol` / DTO 类型用于 `pyrefly` 静态检查，**严禁**访问 `voltagent.storage` 表或直接操作 VoltAgent 的 PostgreSQL / Redis；
3. **`kapy_integration` 零导入 `apps/kapy/backend` 代码、零直连 Kapy 数据库**：与 Kapy 后端交互一律经由受控内部 HTTP 契约（`KAPY_INTEGRATION_BACKEND_URL` + `X-Kapy-Internal-Token`），保证 `apps/voltagent` 与 `apps/kapy` 可独立部署与独立升级。

---

## 2. 启动配置与 Entry Point 加载契约

### 2.1 `pyproject.toml` 注册

```toml
[project.entry-points."voltagent.integrations"]
kapy = "kapy_integration:build_adapter"
```

### 2.2 启动环境变量（仅驻留 `voltagent-worker` 进程内存）

| 环境变量 | 必填 | 说明 |
| --- | --- | --- |
| `VOLTAGENT_INTEGRATION` | 是（启用本包时） | 设为 `kapy`（匹配 entry point）或显式 `kapy_integration:build_adapter` |
| `KAPY_INTEGRATION_BACKEND_URL` | 模式 1 必填 | Kapy 后端内网地址（如 `http://kapy-backend:8001`），供 `KapyAdmissionProvider` 调用 |
| `KAPY_INTEGRATION_INTERNAL_TOKEN` | 模式 1 必填 | 调用 Kapy `/internal/voltagent/*` 携带的共享内部密钥（`X-Kapy-Internal-Token`） |
| `KAPY_INTEGRATION_ARTIFACT_MODE` | 否（默认 `local`） | `local`（复用 VoltAgent `LocalFsArtifactStore`）或 `s3`（复用 VoltAgent `S3ArtifactStore`） |
| `KAPY_INTEGRATION_TIMEOUT_SECONDS` | 否（默认 `10.0`） | 内部 HTTP 请求超时 |

---

## 3. 5 个 VoltAgent Outbound SPI `Protocol` 映射

`kapy_integration` 刻意保持极薄：优先复用 VoltAgent 已内置的标准出站实现，只在确实需要对接 Kapy 控制态的 SPI 上做 HTTP 适配：

| `voltagent.spi` `Protocol` | `packages/kapy_integration` 实现 | 实际数据流与职责 |
| --- | --- | --- |
| **`AdmissionProvider`** | `KapyAdmissionProvider`（`admission.py`） | 在 `Thread` 唤醒、获批 `PendingAction` 执行前及长 Turn 续期（约 15m）时，调用 Kapy 后端 `POST /internal/voltagent/wake-admission`：<br/>- 传出 `(namespace, resource_group_id, thread_id, profile_id, last_config_hash, purpose)`（其中单命名空间默认 `namespace = "default"`，`profile_id` 对应 Kapy 的 `kapy_agents.id`）；<br/>- 取回有效 `config_hash`、`runtime_config`（含提示词、模型、Harness、工具审批规则、OpenSOL `MachineBackendProfile`）以及仅驻留 Worker 内存的短时凭据（TTL 15–30m，遵守 **LD-6**）；<br/>- 严格区分永久拒绝（`401/403/404` -> `AdmissionDeniedError` 终止投递）与瞬时故障（`5xx`/超时 -> `AdmissionTransientError` 指数退避） |
| **`ModelGateway`** | `KapyModelGateway`（`model_gateway.py`） | **直接复用 VoltAgent 内置 `DirectModelGateway`**（`pydantic-ai-slim` 直连 OpenAI / Anthropic / Gemini / OpenAI-Compatible）与共享 `/llm/{provider}/*` 代理，消费 `KapyAdmissionProvider` 返回的内存态 Provider 凭据——**不让 LLM 推理流绕行 Kapy 后端** |
| **`ArtifactStore`** | `KapyArtifactStore`（`artifact_store.py`） | 直接复用 VoltAgent 内置 `LocalFsArtifactStore` 或 `S3ArtifactStore`（保持 `artifact://<id>` 不可变引用与 Stage 3 `tombstone` 清理闭环） |
| **`ActorCallbackSink`** | `KapyActorCallbackSink`（`callbacks.py`） | 将 VoltAgent 发出的 `Thread` 生命周期与外部回调事件（`turn_ended` / `cancelled` / `archived` / `handoff`）按配置异步 POST 到 Kapy `POST /internal/voltagent/actor-callbacks` 或复用 VoltAgent 内置 `WebhookActorCallbackSink`；`/host/*` 默认关闭 |
| **`TelemetrySink`** | `KapyTelemetrySink`（`telemetry.py`） | 直接复用 VoltAgent 内置 `OtelTelemetrySink`（OTLP + Prometheus，未配置 OTLP 时静默降级为无操作） |

---

## 4. 目录结构与验证约束

```text
packages/kapy_integration/
├── pyproject.toml                  # uv_build + pyrefly + ruff + voltagent.integrations entry point
├── README.md
├── src/kapy_integration/
│   ├── __init__.py                 # 导出 build_adapter
│   ├── config.py                   # KapyIntegrationSettings (pydantic-settings)
│   ├── adapter.py                  # build_adapter() 组装 IntegrationAdapter
│   ├── admission.py                # KapyAdmissionProvider (httpx.AsyncClient -> /internal/voltagent/wake-admission)
│   ├── model_gateway.py            # 复用 VoltAgent DirectModelGateway
│   ├── artifact_store.py           # 复用 VoltAgent LocalFs / S3 ArtifactStore
│   ├── callbacks.py                # KapyActorCallbackSink
│   └── telemetry.py                # 复用 VoltAgent OtelTelemetrySink
└── tests/
    └── __init__.py                 # 本地契约测试（使用 mock HTTP 验证 200 / 401-404 永久拒绝 / 5xx 退避）
```

- **静态检查**：`pyrefly` 直接检查各实现类对 `voltagent.spi.protocols` 的结构化 `Protocol` 契约符合度，禁止静默漂移；
- **零反向泄漏**：测试中验证 `kapy_integration` 不导入任何 `kapy.*` 或 `voltagent.storage.*` 模块。
