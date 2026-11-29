from types import SimpleNamespace

from pydantic import BaseModel

from agent_core.gateway import OpenAICompatibleClient, tool_to_openai
from agent_core.runtime import Tool


class Args(BaseModel):
    product: str


def _echo(product):
    return {"product": product}


def test_tool_to_openai():
    spec = tool_to_openai(Tool("inventory", Args, _echo, description="查询库存"))
    assert spec["type"] == "function"
    assert spec["function"]["name"] == "inventory"
    assert spec["function"]["description"] == "查询库存"
    assert spec["function"]["parameters"]["properties"]["product"]["type"] == "string"


def test_parse_tool_calls():
    msg = SimpleNamespace(
        tool_calls=[SimpleNamespace(id="c1", function=SimpleNamespace(name="inventory",
                                                                     arguments='{"product":"milk"}'))],
        content=None,
    )
    result = OpenAICompatibleClient._parse(msg)
    assert result.final_text is None
    assert result.tool_calls[0].name == "inventory"
    assert result.tool_calls[0].arguments == {"product": "milk"}


def test_parse_final_text():
    msg = SimpleNamespace(tool_calls=None, content="hello")
    result = OpenAICompatibleClient._parse(msg)
    assert result.final_text == "hello"
    assert result.tool_calls == []


def test_parse_invalid_json_arguments():
    msg = SimpleNamespace(
        tool_calls=[SimpleNamespace(id="c1", function=SimpleNamespace(name="x", arguments="not-json"))],
        content=None,
    )
    result = OpenAICompatibleClient._parse(msg)
    assert result.tool_calls[0].arguments == {}
