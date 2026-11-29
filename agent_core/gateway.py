"""LLM Gateway: a thin OpenAI-compatible client with structured tool calling.

Only one concrete client is provided today (``OpenAICompatibleClient``), which works
against any OpenAI-compatible endpoint (OpenAI, Qwen/DashScope, vLLM, Ollama, ...) by
overriding ``base_url``. The gateway operates on plain OpenAI chat messages and returns
a normalized ``LLMResult`` so the rest of the framework stays provider-agnostic.

Calls are traced via OpenTelemetry (no prompt/output content is recorded — only model,
tool-call count, token usage, status and error type).
"""

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from openai import AsyncOpenAI

from . import tracing
from .runtime import Tool


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResult:
    """Either a final text answer or a list of tool calls, never both."""

    final_text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMClient(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict]) -> LLMResult: ...


def tool_to_openai(tool: Tool) -> dict:
    """Convert a registered :class:`Tool` to OpenAI's function-calling spec."""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.schema.model_json_schema(),
        },
    }


class OpenAICompatibleClient:
    def __init__(self, *, model: str, api_key: str = "", base_url: str | None = None,
                 timeout: float = 60.0, provider: str = "openai-compatible"):
        self.model = model
        self.provider = provider
        # Some self-hosted endpoints ignore the key entirely; use a placeholder so the
        # SDK does not reject an empty key outright.
        self._client = AsyncOpenAI(api_key=api_key or "EMPTY", base_url=base_url or None, timeout=timeout)

    async def chat(self, messages: list[dict], tools: list[dict]) -> LLMResult:
        tracer = tracing.get_tracer("agent-core.llm")
        attrs = {tracing.ATTR_LLM_MODEL: self.model, "llm.provider": self.provider}
        with tracer.start_as_current_span("llm.chat", attributes=attrs) as span:
            try:
                resp = await self._client.chat.completions.create(
                    model=self.model, messages=messages, tools=tools or None)
                message = resp.choices[0].message
                usage = getattr(resp, "usage", None)
                tool_count = len(getattr(message, "tool_calls", None) or [])
                span.set_attributes({
                    tracing.ATTR_LLM_TOOL_COUNT: tool_count,
                    tracing.ATTR_LLM_PROMPT_TOKENS: usage.prompt_tokens if usage else 0,
                    tracing.ATTR_LLM_COMPLETION_TOKENS: usage.completion_tokens if usage else 0,
                    tracing.ATTR_LLM_TOTAL_TOKENS: usage.total_tokens if usage else 0,
                })
                tracing.mark_ok(span)
                return self._parse(message)
            except Exception as e:
                tracing.record_exception(span, e)
                raise

    @staticmethod
    def _parse(message: Any) -> LLMResult:
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            calls = []
            for tc in tool_calls:
                try:
                    arguments = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=arguments))
            return LLMResult(tool_calls=calls)
        return LLMResult(final_text=message.content or "")
