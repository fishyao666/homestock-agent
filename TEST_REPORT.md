# 测试报告 / 交付说明

日期：2026-11-29。测试环境：Python 3.13.9（Windows 11）。

## 一、功能状态

### 已实现（Implemented）

| 功能 | 位置 |
|---|---|
| Tool Registry（工具注册） | `runtime.py` `Tool` |
| Pydantic 工具参数校验 | `graph.py` tool 节点 `model_validate` |
| Agent 任务执行循环 | `graph.py` LangGraph `StateGraph` |
| 最大执行步数限制 | `graph.py` `agent` 节点预算判断 |
| 人工审批 / 拒绝 / 中断恢复 | `graph.py` `interrupt()` + 持久化 checkpointer |
| SQLite 状态持久化 | `runtime.py` `Store` + LangGraph `AsyncSqliteSaver` |
| 工具异常捕获 | `graph.py` tool 节点 `try/except` |
| Trace 采集 | `runtime.py` `Store.span` |
| 真实 LLM Gateway（OpenAI 兼容，结构化 function calling） | `gateway.py` |
| LangGraph 编排 + checkpoint | `graph.py` |
| MCP Server（Tool Registry → stdio MCP） | `mcp_server.py` |
| MCP Client（stdio 连接、工具发现、schema 解析、结果转换） | `mcp_client.py` |
| MCP 工具白名单 / 超时 / 异常 / 审批 / 子进程清理 | `mcp_client.py` `McpToolSource` |
| HomeStock 领域事件（不可变）+ 聚合 + FEFO | `homestock/events.py` `aggregate.py` |
| HomeStock Event Store（追加/并发/幂等/唯一约束） | `homestock/store.py` |
| HomeStock Command Handler | `homestock/commands.py` |
| HomeStock Projection（全量/增量/一致性校验） | `homestock/projection.py` |
| HomeStock Agent 工具（走 Command Handler + 审批） | `homestock/tools.py` |
| OpenTelemetry 统一追踪模块（provider/processor/exporter） | `tracing.py` |
| Agent Runtime / LLM Gateway / MCP / HomeStock / FastAPI 追踪 | `graph.py` `gateway.py` `mcp_*.py` `homestock/*` `api.py` |
| 旧 Store.span 与 OTel span 兼容桥接 | `trace_compat.py` |

### 已测试（Tested）

`python -m pytest -q` → **49 passed**（见 `test-results.txt`）。

| 测试 | 覆盖 |
|---|---|
| `tests/test_runtime.py::test_run` | 完整任务执行（库存查询 + 结果） |
| `test_approval` | 审批前不执行、批准后继续、幂等 |
| `test_denial` | 拒绝后不执行工具 |
| `test_budget` | 超过最大步数停止 |
| `test_validation` | 非法参数不触发工具执行 |
| `tests/test_gateway.py`（4 项） | 工具 schema→OpenAI 格式、响应解析、非法 JSON 容错 |
| `tests/test_mcp.py::test_schema_to_model_flat` | MCP JSON Schema → Pydantic 模型（约束/多余字段） |
| `test_schema_to_model_non_object` | 非 object schema 宽容兜底 |
| `test_to_value` | MCP 结果 JSON/文本转换 |
| `test_discover_and_call` | 连接真实 stdio server、发现并调用工具 |
| `test_whitelist` | 工具白名单过滤 |
| `test_agent_full_chain` | Agent Runtime 经 MCP 工具完成一次完整任务 |
| `test_tool_exception` | 工具异常 → `McpToolError` |
| `test_timeout` | 超时 → `McpTimeoutError` |
| `test_approval_and_denial` | MCP 工具审批 / 拒绝 |
| `test_connection_drop` | 服务进程退出 → 调用报错 |
| `tests/test_homestock.py`（14 项） | 事件不可变 / 顺序 / 重复命令 / 并发 / 负库存 / 回滚 / 投影重建 / 增量 / 批次 / FEFO / 重放迁移 / Agent 查询 / Agent 审批 |
| `tests/test_tracing.py`（16 项） | Trace 创建 / 父子 / 异步传播 / 关联 / MCP / LLM / HomeStock / Event Store / Projection / 异常状态 / 导出 / 失败隔离 / 脱敏 / 兼容 |

### 待开发（Todo）

PostgreSQL + Alembic 迁移（含 HomeStock Event Store 的 PG 实现）、OTLP 采集器/后端集成验证、
MCP 跨进程 trace 级联（注入 `traceparent` 到 `_meta`）、模型调用成本计算、真实 LLM 评测、
API 认证、并发锁、工具自动重试与外部副作用 exactly-once。

## 二、依赖版本（已固定/已记录）

| 包 | 版本 |
|---|---|
| mcp | 1.30.0（`requirements.txt` 精确固定） |
| langgraph | 1.2.24 |
| langgraph-checkpoint-sqlite | 3.1.3 |
| openai | 1.109.1 |
| opentelemetry-api | 1.45.2 |
| opentelemetry-sdk | 1.45.2 |
| opentelemetry-exporter-otlp-proto-http | 1.45.2 |
| pydantic | 2.14.1 |
| pydantic-settings | 2.16.3 |
| fastapi | 0.165.0 |
| pytest-asyncio | 1.5.0 |

## 三、数据库兼容说明

当前仅使用 **SQLite**，未引入 PostgreSQL：

- `agent.db` —— `Store`：`runs`（run 状态，key=`id`）与 `spans`（轨迹，key=`id`，索引 `run_id`）。
- `agent.db.checkpoint` —— LangGraph `AsyncSqliteSaver`：图执行状态（messages + 审批暂停点），
  `thread_id == run_id`，用于审批中断后跨进程恢复。

PostgreSQL 迁移（含 pgvector、Redis、Alembic）为下一步工作；迁移时 `Store` 与 checkpointer
的接口已隔离，可替换为 PG 实现而不影响上层 Runtime 与 API 契约。

## 四、MCP 集成说明

- 不自行实现 MCP 协议，使用官方 `mcp` SDK（v1.30.0，FastMCP + `stdio_client`）。
- 集成测试连接**真实 stdio 子进程** MCP server，未将模拟调用结果冒充真实集成。
- MCP 工具以 `<label>.<tool>` 命名空间并入 Tool Registry，与 Native 工具共用同一执行循环、
  参数校验、审批与 Trace 体系。

## 五、HomeStock 集成说明

- 事件溯源核心：命令（Command）→ 领域事件（Event，不可变、追加）→ 投影（Projection，可重建）。
- 使用**真实 SQLite 数据库**执行集成测试，非 Mock。
- 验收满足：命令生成领域事件；从事件流全量重建库存；重建状态与实时（增量）投影一致（`verify()`）。
- 事件 `metadata` 记录 `command_id`/`tool`/`user`，与 Agent 层 span（`tool_name + run_id`）
  形成 `run_id → 工具调用 → command_id → 事件` 关联链。
- 设计文档见 `docs/`：`architecture.md` / `domain-events.md` / `db-schema.md` / `api.md`。

## 六、OpenTelemetry 集成说明

- 使用官方 OTel SDK，真实 `InMemorySpanExporter` / `ConsoleSpanExporter` 测试，非 Mock Span。
- 未配置时 OTel 为 no-op，既有 33 个测试全部保留通过。
- 关联链 `run_id → trace_id → span_id → command_id → event_id → aggregate_version` 已验证：
  一次 Agent 任务内，agent/planner/tool 与 HomeStock command/append 共享同一 trace_id，
  `command_id` 经 Baggage 从命令传递到 Event Store append，`event.ids` 落在 append span。
- 异常正确记录（`status=ERROR` + `record_exception`）；Exporter 失败不影响业务（BatchSpanProcessor 隔离）。
- LLM / HTTP 默认脱敏，不采集 prompt、header、body。
- **未验证**：OTLP 导出至真实采集器/后端（本机无外部平台，仅 `OTLPSpanExporter` 代码 + Console 验证）；
  MCP 跨进程 trace 级联为文档化设计（SDK `RequestParams.Meta` 仅建模 `progressToken`，未实现注入）。
- 设计文档见 `docs/observability.md`（含 Span 属性规范）。
