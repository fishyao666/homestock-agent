import os
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agent_core.gateway import LLMResult, ToolCall
from agent_core.graph import build_runtime
from agent_core.mcp_client import (
    McpTimeoutError,
    McpToolError,
    McpToolSource,
    _to_value,
    schema_to_model,
)
from agent_core.runtime import Store

SERVER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_test_server.py")


class ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    async def chat(self, messages, tools):
        return self._responses.pop(0) if self._responses else LLMResult(final_text="done")


# --- unit tests: schema conversion & result conversion ---

def test_schema_to_model_flat():
    schema = {"type": "object",
              "properties": {"text": {"type": "string", "minLength": 1}},
              "required": ["text"]}
    model = schema_to_model(schema)
    assert model.model_validate({"text": "hi"}).text == "hi"
    with pytest.raises(ValidationError):
        model.model_validate({"text": ""})          # violates minLength
    with pytest.raises(ValidationError):
        model.model_validate({"other": 1})          # extra field forbidden


def test_schema_to_model_non_object():
    model = schema_to_model({"type": "string"})
    assert model.model_validate({"anything": 1}).anything == 1  # permissive


def test_to_value():
    json_block = SimpleNamespace(type="text", text='{"a": 1}')
    assert _to_value(SimpleNamespace(structuredContent=None, content=[json_block])) == {"a": 1}
    plain = SimpleNamespace(type="text", text="plain text")
    assert _to_value(SimpleNamespace(structuredContent=None, content=[plain])) == "plain text"


# --- integration tests against a real stdio MCP server ---

@pytest.mark.asyncio
async def test_discover_and_call():
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp") as tools:
        names = {t.name for t in tools}
        assert {"mcp.echo", "mcp.fail", "mcp.slow", "mcp.crash"} <= names
        echo_tool = next(t for t in tools if t.name == "mcp.echo")
        result = await echo_tool.execute(text="hello")
        assert result["text"] == "hello"
        assert result["source"] == "mcp-test-server"


@pytest.mark.asyncio
async def test_whitelist():
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp",
                             whitelist=["echo"]) as tools:
        assert [t.name for t in tools] == ["mcp.echo"]


@pytest.mark.asyncio
async def test_agent_full_chain(tmp_path):
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp") as tools:
        llm = ScriptedLLM([
            LLMResult(tool_calls=[ToolCall(id="c1", name="mcp.echo", arguments={"text": "hi"})]),
            LLMResult(final_text="done"),
        ])
        rt = await build_runtime(tools, llm, Store(tmp_path / "db"))
        try:
            result = await rt.start("go")
            assert result["status"] == "DONE"
            assert result["history"][0]["tool"] == "mcp.echo"
            assert result["history"][0]["result"]["text"] == "hi"
        finally:
            await rt.close()


@pytest.mark.asyncio
async def test_tool_exception():
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp") as tools:
        fail_tool = next(t for t in tools if t.name == "mcp.fail")
        with pytest.raises(McpToolError):
            await fail_tool.execute()


@pytest.mark.asyncio
async def test_timeout():
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp", timeout=0.3) as tools:
        slow_tool = next(t for t in tools if t.name == "mcp.slow")
        with pytest.raises(McpTimeoutError):
            await slow_tool.execute(seconds=2)


@pytest.mark.asyncio
async def test_approval_and_denial(tmp_path):
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp",
                             requires_approval=True) as tools:
        llm = ScriptedLLM([
            LLMResult(tool_calls=[ToolCall(id="c1", name="mcp.echo", arguments={"text": "hi"})]),
            LLMResult(final_text="done"),
        ])
        rt = await build_runtime(tools, llm, Store(tmp_path / "db"))
        try:
            a = await rt.start("go")
            assert a["status"] == "WAITING_APPROVAL"
            assert (await rt.advance(a["run_id"], True))["status"] == "DONE"
        finally:
            await rt.close()

        # fresh run -> deny
        llm2 = ScriptedLLM([
            LLMResult(tool_calls=[ToolCall(id="c1", name="mcp.echo", arguments={"text": "hi"})]),
            LLMResult(final_text="done"),
        ])
        rt2 = await build_runtime(tools, llm2, Store(tmp_path / "db2"))
        try:
            a2 = await rt2.start("go")
            assert (await rt2.advance(a2["run_id"], False))["status"] == "DENIED"
        finally:
            await rt2.close()


@pytest.mark.asyncio
async def test_connection_drop():
    async with McpToolSource(sys.executable, [SERVER_SCRIPT], label="mcp", timeout=5) as tools:
        crash_tool = next(t for t in tools if t.name == "mcp.crash")
        with pytest.raises(McpToolError):
            await crash_tool.execute()
