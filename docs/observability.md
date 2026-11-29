# OpenTelemetry 可观测性体系

使用官方 OpenTelemetry API/SDK 为 Agent Runtime、LLM Gateway、MCP、HomeStock 及 FastAPI
建立统一链路追踪。未配置时全部为 no-op，不影响既有行为。

## 架构

```mermaid
flowchart LR
    App["业务代码（Runtime/Gateway/MCP/HomeStock/API）"] -->|start_as_current_span| Tracing["tracing.py"]
    Tracing --> Provider["TracerProvider（模块级 _provider）"]
    Provider --> P1["SimpleSpanProcessor / BatchSpanProcessor"]
    P1 --> E1["ConsoleSpanExporter"]
    P1 --> E2["OTLPSpanExporter（HTTP）"]
    P1 --> E3["InMemorySpanExporter（测试）"]
    Provider --> Bridge["LegacyTraceBridge（兼容旧 Store.span）"]
    Bridge --> Store[("旧 SQLite spans 表")]
    Tracing -->|Baggage| Ctx["W3C Trace Context / Baggage"]
```

- `tracing.py`：`configure_tracing` / `get_tracer` / `configure_from_settings` / exporter 工厂 / `reset`。
- 使用**模块级 `_provider`** 而非 OTel 全局 provider（全局 provider 仅可设置一次，便于测试重配）。

## 关联链

```
run_id ──► trace_id ──► span_id ──► command_id ──► event_id ──► aggregate_version
```

- `run_id` 通过 Baggage（`agent.run.id`）贯穿整个任务；根 span `agent.run` 记录 `agent.run.id`。
- `command_id` 通过 Baggage（`homestock.command.id`）从 Command Handler 传给 Event Store append。
- `event_id` / `aggregate_version` 记录在 `homestock.event_store.append` span 上。
- 领域事件仍是业务事实唯一依据，OTel 仅为执行观测数据。

## Span 属性规范

| 属性 | 说明 | 出现位置 |
|---|---|---|
| `agent.run.id` | 任务 run_id | agent.run / agent.planner / agent.tool / resume |
| `agent.status` / `agent.steps` | 任务状态 / 循环次数 | agent.planner |
| `agent.tool.selected` / `agent.tool.name` | 选中的工具 | agent.planner / agent.tool |
| `agent.approval` | pending/approved/denied | agent.tool |
| `llm.provider` / `llm.model` | 模型提供商 / 模型名 | llm.chat |
| `llm.tool_call.count` | tool calling 次数 | llm.chat |
| `llm.usage.prompt_tokens` / `completion_tokens` / `total_tokens` | token 用量 | llm.chat |
| `mcp.server.name` / `mcp.tool.name` / `mcp.correlation_id` | MCP 服务器/工具/关联 id | mcp.call / mcp.execute |
| `homestock.command.id` / `command.type` / `product` | 命令关联 | homestock.command |
| `homestock.aggregate_version` / `event.ids` / `event.count` | 事件追加 | homestock.event_store.append |
| `homestock.verify.ok` | 投影一致性校验结果 | homestock.projection.verify |
| `http.method` / `http.route` / `http.status_code` | HTTP 请求 | http.request |

## 模块接入

| 模块 | Span | 记录内容 |
|---|---|---|
| Agent Runtime | `agent.run` / `agent.planner` / `agent.tool` / `agent.resume` | 任务、planner、工具选择、循环、审批、恢复 |
| LLM Gateway | `llm.chat` | 模型、耗时、token、tool_call 数、状态、错误 |
| MCP | `mcp.call`（客户端）/ `mcp.execute`（服务端） | 服务器、工具、耗时、状态、超时/连接异常 |
| HomeStock | `homestock.command` / `homestock.fefo` / `homestock.event_store.*` / `homestock.projection.*` | 命令、FEFO、追加/读取、重建/校验 |
| FastAPI | `http.request` | 方法、路由、状态码、耗时 |

## 隐私与脱敏

- LLM span 不记录 prompt / 输出内容，仅记录模型、token 用量、tool_call 数、状态、错误类型。
- HTTP span 不记录 header / body（Authorization、Cookie、API Key 天然不采集）。
- 模型调用成本：仅在存在可靠计价信息时计算（当前未实现，记为待开发）。

## 配置（`AGENT_` 前缀环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_OTEL_ENABLED` | `false` | 是否启用（API 启动时 `configure_from_settings`） |
| `AGENT_OTEL_EXPORTER` | `console` | `console` / `otlp-http` / `none` |
| `AGENT_OTEL_SERVICE_NAME` | `agent-core` | 服务名 |
| `AGENT_OTEL_ENDPOINT` | `http://localhost:4318/v1/traces` | OTLP HTTP 接收端 |
| `AGENT_OTEL_SAMPLE_RATIO` | `1.0` | 采样率 |

## MCP 跨进程关联（设计）

- **客户端**：每次 MCP 工具调用在 Agent 的 trace 内产生 `mcp.call` span，记录
  `mcp.server.name` / `mcp.tool.name` / `mcp.correlation_id`（每次调用唯一）。
- **服务端**：`mcp.execute` span 记录 `mcp.tool.name`（服务端独立进程/独立 trace）。
- **跨进程关联设计**：理想方案是通过 W3C `traceparent` 注入 MCP 请求的保留字段 `_meta`，
  由服务端 `propagate.extract` 恢复父上下文。当前 `mcp` SDK 的 `RequestParams.Meta`
  仅建模 `progressToken`，FastMCP 不暴露任意 `_meta`，故**未实现**跨进程 trace 级联，
  仅以 `mcp.correlation_id` 作为设计好的关联键（客户端侧已记录，服务端侧为文档化扩展点）。
  不修改 MCP 协议。

## 兼容性（旧 Store.span）

- 保留 `Store.span` 及 `GET /runs/{id}/traces` 查询能力（未删除）。
- `trace_compat.LegacyTraceBridge`（SpanProcessor）把带 `agent.run.id` 的 OTel span 镜像到
  旧 `spans` 表，支持迁移期 OTel-only 部署仍兼容旧查询接口。

## Exporter 失败隔离

默认使用 `BatchSpanProcessor`，导出失败仅记录日志、不影响业务；测试用
`SimpleSpanProcessor`（同步导出）便于断言。
