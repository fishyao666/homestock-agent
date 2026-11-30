import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace.export import SpanExporter

from agent_core import tracing
from agent_core.gateway import LLMResult, OpenAICompatibleClient, ToolCall
from agent_core.graph import build_runtime
from agent_core.homestock import (
    AddItem,
    ConsumeItem,
    InsufficientStockError,
    InventoryProjection,
    InventoryService,
    SqliteEventStore,
    build_homestock_tools,
)
from agent_core.runtime import Store
from agent_core.trace_compat import LegacyTraceBridge

SERVER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_test_server.py")


class ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    async def chat(self, messages, tools):
        return self._responses.pop(0) if self._responses else LLMResult(final_text="done")


@pytest.fixture
def otel():
    exporter = tracing.make_in_memory_exporter()
    provider = tracing.configure_tracing("test", exporter=exporter, use_batch=False)
    yield exporter, provider
    tracing.reset()


# --- core tracing ---

def test_trace_creation(otel):
    exporter, _ = otel
    tracer = tracing.get_tracer("test")
    with tracer.start_as_current_span("test.op"):
        pass
    assert any(s.name == "test.op" for s in exporter.get_finished_spans())


def test_span_parent_child(otel):
    exporter, _ = otel
    tracer = tracing.get_tracer("test")
    with tracer.start_as_current_span("parent"):
        with tracer.start_as_current_span("child"):
            pass
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert spans["child"].parent.span_id == spans["parent"].get_span_context().span_id


@pytest.mark.asyncio
async def test_async_context_propagation(otel):
    exporter, _ = otel
    tracer = tracing.get_tracer("test")

    async def inner():
        with tracer.start_as_current_span("inner"):
            await asyncio.sleep(0)

    with tracer.start_as_current_span("outer"):
        await inner()
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert spans["inner"].parent.span_id == spans["outer"].get_span_context().span_id


def test_exporter_export(otel):
    exporter, _ = otel
    with tracing.get_tracer("test").start_as_current_span("x"):
        pass
    assert len(exporter.get_finished_spans()) == 1


# --- agent runtime ---

@pytest.mark.asyncio
async def test_agent_run_trace(tmp_path, otel):
    """agent.run/planner/tool span 由带 tracing 的 LangGraph runtime 产生。

    离线 demo（``demo.make_runtime``）是同步 Stage-1 状态机，不产生这些 span；
    本测试需使用生产 API 同款异步 runtime（``graph.build_runtime``）。
    """
    exporter, _ = otel
    from agent_core.runtime import Tool
    from pydantic import BaseModel

    class Args(BaseModel):
        product: str

    tool = Tool("inventory", Args, lambda product: {"qty": 2},
                description="查询库存")
    llm = ScriptedLLM([
        LLMResult(tool_calls=[ToolCall(id="c1", name="inventory",
                                       arguments={"product": "milk"})]),
        LLMResult(final_text="done"),
    ])
    rt = await build_runtime([tool], llm, Store(str(tmp_path / "db")))
    try:
        result = await rt.start("milk")
        assert result["status"] == "DONE"
    finally:
        await rt.close()

    spans = exporter.get_finished_spans()
    names = {s.name for s in spans}
    assert {"agent.run", "agent.planner", "agent.tool"} <= names
    assert len({s.get_span_context().trace_id for s in spans}) == 1  # single trace
    root = next(s for s in spans if s.name == "agent.run")
    assert root.attributes[tracing.ATTR_RUN_ID] == result["run_id"]


# --- LLM gateway ---

class _FakeCompletions:
    def __init__(self, message, usage=None):
        self._message = message
        self._usage = usage

    async def create(self, **kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=self._message)], usage=self._usage)


@pytest.mark.asyncio
async def test_llm_call_tracing(otel):
    exporter, _ = otel
    msg = SimpleNamespace(content="hello", tool_calls=None)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    client = OpenAICompatibleClient(model="test-model")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(msg, usage)))
    result = await client.chat([{"role": "user", "content": "hi"}], [])
    assert result.final_text == "hello"

    span = next(s for s in exporter.get_finished_spans() if s.name == "llm.chat")
    assert span.attributes[tracing.ATTR_LLM_MODEL] == "test-model"
    assert span.attributes[tracing.ATTR_LLM_PROMPT_TOKENS] == 10
    assert span.attributes[tracing.ATTR_LLM_COMPLETION_TOKENS] == 5
    assert span.attributes[tracing.ATTR_LLM_TOTAL_TOKENS] == 15


@pytest.mark.asyncio
async def test_llm_error_span_status(otel):
    exporter, _ = otel
    class _Fail:
        async def create(self, **kwargs):
            raise RuntimeError("boom")
    client = OpenAICompatibleClient(model="m")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_Fail()))
    with pytest.raises(RuntimeError):
        await client.chat([{"role": "user", "content": "hi"}], [])
    span = next(s for s in exporter.get_finished_spans() if s.name == "llm.chat")
    assert span.status.status_code.name == "ERROR"


@pytest.mark.asyncio
async def test_sensitive_redaction(otel):
    exporter, _ = otel
    msg = SimpleNamespace(content="SECRET_OUTPUT", tool_calls=None)
    usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    client = OpenAICompatibleClient(model="m")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(msg, usage)))
    await client.chat([{"role": "user", "content": "SECRET_PROMPT"}], [])
    span = next(s for s in exporter.get_finished_spans() if s.name == "llm.chat")
    values = " ".join(str(v) for v in span.attributes.values())
    assert "SECRET_PROMPT" not in values
    assert "SECRET_OUTPUT" not in values


# --- MCP ---

@pytest.mark.asyncio
async def test_mcp_tool_call_tracing(otel):
    exporter, _ = otel
    from agent_core.mcp_client import McpToolSource
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp") as tools:
        echo = next(t for t in tools if t.name == "mcp.echo")
        await echo.execute(text="hi")
    span = next(s for s in exporter.get_finished_spans() if s.name == "mcp.call")
    assert span.attributes[tracing.ATTR_MCP_TOOL] == "echo"
    assert span.attributes[tracing.ATTR_MCP_SERVER] == "mcp"
    assert tracing.ATTR_MCP_CORRELATION in span.attributes


# --- HomeStock ---

def test_homestock_command_tracing(tmp_path, otel):
    exporter, _ = otel
    svc = InventoryService(SqliteEventStore(tmp_path / "db"))
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="b1", command_id="cmd-1"))

    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert "homestock.command" in spans
    assert "homestock.event_store.append" in spans

    cmd = spans["homestock.command"]
    append = spans["homestock.event_store.append"]
    assert cmd.attributes[tracing.ATTR_HS_COMMAND_ID] == "cmd-1"
    assert append.attributes[tracing.ATTR_HS_COMMAND_ID] == "cmd-1"  # via baggage
    assert append.attributes[tracing.ATTR_HS_EVENT_IDS] == "cmd-1:0"
    assert append.parent.span_id == cmd.get_span_context().span_id


def test_event_store_tracing(tmp_path, otel):
    exporter, _ = otel
    store = SqliteEventStore(tmp_path / "db")
    store.append("milk", [{"event_id": "e1", "event_type": "ItemAdded",
                           "payload": {"product": "milk", "batch_id": "b1", "quantity": 1,
                                       "expiry_date": "2026-12-31"},
                           "metadata": {}, "occurred_at": "2026-11-29T00:00:00+00:00"}], 0)
    span = next(s for s in exporter.get_finished_spans() if s.name == "homestock.event_store.append")
    assert span.attributes[tracing.ATTR_HS_EVENT_IDS] == "e1"


def test_projection_tracing(tmp_path, otel):
    exporter, _ = otel
    svc = InventoryService(SqliteEventStore(tmp_path / "db"))
    svc.add_item(AddItem("milk", 2, "2026-12-31", batch_id="b1"))
    proj = InventoryProjection(svc.store).rebuild()
    assert proj.verify()
    names = {s.name for s in exporter.get_finished_spans()}
    assert "homestock.projection.rebuild" in names
    assert "homestock.projection.verify" in names


def test_homestock_exception_span(tmp_path, otel):
    exporter, _ = otel
    svc = InventoryService(SqliteEventStore(tmp_path / "db"))
    with pytest.raises(InsufficientStockError):
        svc.consume_item(ConsumeItem("milk", 5))
    span = next(s for s in exporter.get_finished_spans() if s.name == "homestock.command")
    assert span.status.status_code.name == "ERROR"


@pytest.mark.asyncio
async def test_agent_homestock_correlation(tmp_path, otel):
    """run_id -> trace_id -> command_id -> event_id, all within one agent trace."""
    exporter, _ = otel
    store = SqliteEventStore(tmp_path / "events.db")
    svc = InventoryService(store)
    proj = InventoryProjection(store)
    svc.add_item(AddItem("milk", 5, "2026-12-31", batch_id="b1"))
    proj.rebuild()
    tools = build_homestock_tools(svc, proj)
    llm = ScriptedLLM([
        LLMResult(tool_calls=[ToolCall(id="c1", name="consume_item",
                                       arguments={"product": "milk", "quantity": 2})]),
        LLMResult(final_text="done"),
    ])
    rt = await build_runtime(tools, llm, Store(tmp_path / "rt.db"))
    try:
        result = await rt.start("consume milk")
        assert result["status"] == "DONE"
    finally:
        await rt.close()

    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "agent.run")
    trace_id = root.get_span_context().trace_id
    # all agent-run spans share the run's trace_id
    assert all(s.get_span_context().trace_id == trace_id
               for s in spans if s.name in ("agent.run", "agent.planner", "agent.tool"))
    assert root.attributes[tracing.ATTR_RUN_ID] == result["run_id"]

    # the consume command (not the seed AddItem) is in the same trace
    cmd = next(s for s in spans if s.name == "homestock.command"
               and s.attributes.get(tracing.ATTR_HS_COMMAND_TYPE) == "ConsumeItem")
    assert cmd.get_span_context().trace_id == trace_id
    assert cmd.attributes[tracing.ATTR_HS_COMMAND_ID]

    # its event-store append span shares the same command_id (run -> command -> event)
    append = next(s for s in spans if s.name == "homestock.event_store.append"
                  and s.attributes.get(tracing.ATTR_HS_COMMAND_ID) == cmd.attributes[tracing.ATTR_HS_COMMAND_ID])
    assert append.attributes[tracing.ATTR_HS_EVENT_IDS]


# --- exporter failure isolation ---

class _FailingExporter(SpanExporter):
    def export(self, spans):
        raise RuntimeError("export failed")

    def shutdown(self):
        pass


def test_exporter_failure_isolation(tmp_path):
    provider = tracing.configure_tracing("test", exporter=_FailingExporter(), use_batch=True)
    try:
        svc = InventoryService(SqliteEventStore(tmp_path / "db"))
        result = svc.add_item(AddItem("milk", 2, "2026-12-31", batch_id="b1"))
        assert result["status"] == "applied"          # business unaffected by exporter failure
        provider.force_flush()
    finally:
        tracing.reset()


# --- legacy trace compatibility ---

def test_legacy_trace_bridge(tmp_path, otel):
    exporter, provider = otel
    store = Store(tmp_path / "store.db")
    provider.add_span_processor(LegacyTraceBridge(store))
    with tracing.get_tracer("test").start_as_current_span(
            "agent.tool", attributes={tracing.ATTR_RUN_ID: "run-1"}):
        pass
    records = store.traces("run-1")
    assert len(records) == 1
    assert records[0]["name"] == "agent.tool"
