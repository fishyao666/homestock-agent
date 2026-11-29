"""Expose the native Tool Registry as an MCP server (stdio transport).

Uses the official ``mcp`` SDK (FastMCP). Each native :class:`Tool` is registered as an
MCP tool; the handler signature is rebuilt from the Pydantic schema so FastMCP emits a
flat JSON Schema that preserves field constraints (min_length, ...).
"""

import inspect
from typing import Annotated

from mcp.server.fastmcp import FastMCP

from . import tracing
from .runtime import Tool


def _make_handler(tool: Tool):
    params, annotations = [], {}
    for fname, finfo in tool.schema.model_fields.items():
        ann = Annotated[finfo.annotation, *finfo.metadata] if finfo.metadata else finfo.annotation
        default = inspect.Parameter.empty if finfo.is_required() else (
            finfo.default if finfo.default is not None else None)
        params.append(inspect.Parameter(fname, inspect.Parameter.KEYWORD_ONLY,
                                        annotation=ann, default=default))
        annotations[fname] = ann

    tracer = tracing.get_tracer("agent-core.mcp")

    async def handler(**kwargs):
        with tracer.start_as_current_span("mcp.execute",
                                          attributes={tracing.ATTR_MCP_TOOL: tool.name}) as span:
            try:
                result = tool.execute(**kwargs)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as e:
                tracing.record_exception(span, e)
                raise
            tracing.mark_ok(span)
            return result

    handler.__signature__ = inspect.Signature(params)
    handler.__annotations__ = annotations
    handler.__name__ = tool.name
    handler.__doc__ = tool.description or None
    return handler


def create_mcp_server(tools: list[Tool], name: str = "agent-tools") -> FastMCP:
    mcp = FastMCP(name)
    for tool in tools:
        mcp.add_tool(_make_handler(tool), name=tool.name, description=tool.description)
    return mcp


def main() -> None:
    """Run a standalone stdio server exposing the demo inventory tool."""
    from pydantic import BaseModel, Field

    class InventoryArgs(BaseModel):
        product: str = Field(min_length=1, max_length=100)

    def inventory(product):
        return {"product": product,
                "confirmed_quantity": {"milk": 2, "eggs": 6}.get(product, 0),
                "source": "demo fixture"}

    tools = [Tool("inventory", InventoryArgs, inventory,
                  description="查询家庭库存中某商品的剩余数量")]
    create_mcp_server(tools).run(transport="stdio")


if __name__ == "__main__":
    main()
