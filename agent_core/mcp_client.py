"""MCP client: connect to a local stdio MCP server and adapt its tools to native Tools.

Provides :class:`McpToolSource`, an async context manager that:
    1. launches a stdio MCP server as a subprocess,
    2. discovers its tools (``list_tools``),
    3. wraps each discovered tool as a native :class:`Tool` (with a Pydantic schema built
       from the tool's JSON Schema) so the existing LangGraph runtime can call it.

Whitelisting, per-source approval, call timeout and subprocess cleanup are handled here.
"""

import asyncio
import json
import uuid
from typing import Annotated, Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import BaseModel, ConfigDict, Field, create_model

from . import tracing
from .runtime import Tool


class McpToolError(RuntimeError):
    """Raised when an MCP tool reports an error or its call fails."""

    def __init__(self, tool: str, message: str):
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message


class McpTimeoutError(McpToolError):
    """Raised when an MCP tool call exceeds its configured timeout."""


_JSON_TO_PY = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


def _annotation(schema: dict) -> Any:
    if not isinstance(schema, dict):
        return Any
    t = schema.get("type")
    base = _JSON_TO_PY.get(t, Any)
    if t == "string":
        constraints = {}
        if "minLength" in schema:
            constraints["min_length"] = schema["minLength"]
        if "maxLength" in schema:
            constraints["max_length"] = schema["maxLength"]
        if constraints:
            return Annotated[str, Field(**constraints)]
    if t in ("integer", "number"):
        constraints = {}
        if "minimum" in schema:
            constraints["ge"] = schema["minimum"]
        if "maximum" in schema:
            constraints["le"] = schema["maximum"]
        if constraints:
            return Annotated[base, Field(**constraints)]
    return base


def schema_to_model(schema: dict | None, name: str = "McpArgs") -> type[BaseModel]:
    """Build a Pydantic model from an MCP tool's JSON Schema for argument validation."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return create_model(name, __config__=ConfigDict(extra="allow"))
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fields = {}
    for fname, subschema in properties.items():
        default = ... if fname in required else None
        fields[fname] = (_annotation(subschema), default)
    return create_model(name, **fields, __config__=ConfigDict(extra="forbid"))


def _texts(result) -> list[str]:
    return [c.text for c in result.content if getattr(c, "type", None) == "text"]


def _to_value(result) -> Any:
    """Convert an MCP ``CallToolResult`` back to a plain Python value."""
    if getattr(result, "structuredContent", None) is not None:
        return result.structuredContent
    texts = _texts(result)
    if not texts:
        return None
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except (json.JSONDecodeError, TypeError):
            return texts[0]
    return "\n".join(texts)


def _class_name(full_name: str) -> str:
    parts = [p for p in full_name.split(".") if p]
    return ("".join(p.capitalize() for p in parts) + "Args") if parts else "McpArgs"


class McpToolSource:
    """Connect to a stdio MCP server and yield native ``Tool`` objects."""

    def __init__(self, command, args=None, *, label="mcp", whitelist=None,
                 requires_approval=False, timeout=30.0, env=None, cwd=None):
        self._server = StdioServerParameters(command=command, args=list(args or []),
                                             env=env, cwd=cwd)
        self.label = label
        self.whitelist = set(whitelist) if whitelist else None
        self.requires_approval = requires_approval
        self.timeout = timeout
        self.tools: list[Tool] = []
        self._stdio_cm = None
        self._session_cm = None
        self._session = None

    async def __aenter__(self) -> list[Tool]:
        self._stdio_cm = stdio_client(self._server)
        read, write = await self._stdio_cm.__aenter__()
        self._session_cm = ClientSession(read, write)
        self._session = await self._session_cm.__aenter__()
        await self._session.initialize()
        self.tools = await self._discover()
        return self.tools

    async def __aexit__(self, *exc):
        # Best-effort cleanup: always try to close both the session and the subprocess.
        try:
            if self._session_cm is not None:
                await self._session_cm.__aexit__(*exc)
        except Exception:
            pass
        try:
            if self._stdio_cm is not None:
                await self._stdio_cm.__aexit__(*exc)
        except Exception:
            pass

    async def _discover(self) -> list[Tool]:
        result = await self._session.list_tools()
        tools = []
        for t in result.tools:
            if self.whitelist is not None and t.name not in self.whitelist:
                continue
            full_name = f"{self.label}.{t.name}" if self.label else t.name
            tools.append(self._wrap(full_name, t))
        return tools

    def _wrap(self, full_name: str, t) -> Tool:
        schema_cls = schema_to_model(t.inputSchema, name=_class_name(full_name))
        source = self
        tracer = tracing.get_tracer("agent-core.mcp")

        async def execute(**kwargs):
            correlation_id = uuid.uuid4().hex
            attrs = {
                tracing.ATTR_MCP_SERVER: source.label or "mcp",
                tracing.ATTR_MCP_TOOL: t.name,
                tracing.ATTR_MCP_CORRELATION: correlation_id,
            }
            with tracer.start_as_current_span("mcp.call", attributes=attrs) as span:
                try:
                    result = await asyncio.wait_for(
                        source._session.call_tool(t.name, kwargs),
                        timeout=source.timeout,
                    )
                except asyncio.TimeoutError as e:
                    tracing.mark_error(span, "timeout")
                    raise McpTimeoutError(t.name, f"timed out after {source.timeout}s") from e
                except McpToolError:
                    tracing.mark_error(span, "mcp_error")
                    raise
                except Exception as e:
                    tracing.mark_error(span, "call_failed")
                    raise McpToolError(t.name, f"call failed: {e}") from e
                if getattr(result, "isError", False):
                    tracing.mark_error(span, "tool_error")
                    raise McpToolError(t.name, "\n".join(_texts(result)) or "tool error")
                tracing.mark_ok(span)
                return _to_value(result)

        return Tool(
            name=full_name,
            schema=schema_cls,
            execute=execute,
            requires_approval=self.requires_approval,
            description=t.description or "",
        )
