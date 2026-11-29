"""Local stdio MCP server used by the MCP integration/exception tests.

Run as a subprocess: ``python tests/mcp_test_server.py``. Exposes a handful of tools to
exercise normal calls, tool errors, timeouts and connection drops.
"""

import asyncio
import os
import sys

from pydantic import BaseModel, Field

# Make ``agent_core`` importable when launched as a plain script from the tests/ dir.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_core.mcp_server import create_mcp_server  # noqa: E402
from agent_core.runtime import Tool  # noqa: E402


class EchoArgs(BaseModel):
    text: str = Field(min_length=1)


class NoArgs(BaseModel):
    pass


class SlowArgs(BaseModel):
    seconds: float = 0.5


def echo(text):
    return {"text": text, "source": "mcp-test-server"}


def fail():
    raise RuntimeError("boom")


async def slow(seconds):
    await asyncio.sleep(seconds)
    return {"slept": seconds}


def crash():
    os._exit(1)


TOOLS = [
    Tool("echo", EchoArgs, echo, description="回显文本"),
    Tool("fail", NoArgs, fail, description="总是抛异常"),
    Tool("slow", SlowArgs, slow, description="休眠指定秒数"),
    Tool("crash", NoArgs, crash, description="杀死服务器进程"),
]


def main():
    create_mcp_server(TOOLS, name="mcp-test-server").run(transport="stdio")


if __name__ == "__main__":
    main()
