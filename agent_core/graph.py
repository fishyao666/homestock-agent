"""LangGraph orchestration layer: replaces the Stage-1 hand-written loop.

The graph encodes the six core components:
    Planner            -> ``agent`` node + ``gateway.LLMClient``
    Tool Registry      -> ``tools`` list (name -> Tool)
    Schema Validator   -> Pydantic ``model_validate`` inside ``tool`` node
    Execution Controller -> conditional edges (final / budget / approval interrupt)
    Checkpoint Store   -> LangGraph ``AsyncSqliteSaver`` (thread_id == run_id)
    Trace Collector    -> OpenTelemetry spans (+ legacy ``Store.span`` for compatibility)

Every run carries ``agent.run.id`` in Baggage so spans (planner, tool, LLM, MCP, HomeStock)
can be correlated back to the run.
"""

import inspect
import json
import time
import uuid
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from opentelemetry import context
from pydantic import ValidationError

from . import tracing
from .gateway import LLMClient, tool_to_openai
from .runtime import Store, Tool

TERMINAL = ("DONE", "FAILED", "DENIED", "BUDGET_EXHAUSTED")

SYSTEM_PROMPT = (
    "你是一个乐于助人的助手。需要外部数据时调用工具，否则直接回答。"
    "每次只调用一个工具，并始终用中文回答。"
)


class AgentState(TypedDict, total=False):
    run_id: str
    query: str
    steps: int
    status: str
    answer: str
    history: list[dict]      # tool results/errors (API-visible)
    messages: list[dict]     # OpenAI-format conversation for the model
    tool_calls: list[dict]   # the single pending tool call for this round


async def _execute(tool: Tool, args: dict) -> Any:
    result = tool.execute(**args)
    if inspect.isawaitable(result):
        result = await result
    return result


def build_graph(tools: list[Tool], llm: LLMClient, store: Store, max_steps: int) -> StateGraph:
    registry = {t.name: t for t in tools}
    tool_specs = [tool_to_openai(t) for t in tools]
    tracer = tracing.get_tracer("agent-core.runtime")

    async def agent(state: AgentState) -> dict:
        with tracer.start_as_current_span(
                "agent.planner", attributes={tracing.ATTR_RUN_ID: state.get("run_id", "")}) as span:
            steps = state.get("steps", 0) + 1
            span.set_attribute(tracing.ATTR_AGENT_STEPS, steps)
            if steps > max_steps:
                span.set_attribute(tracing.ATTR_AGENT_STATUS, "BUDGET_EXHAUSTED")
                return {"steps": steps, "status": "BUDGET_EXHAUSTED", "tool_calls": []}

            messages = list(state.get("messages") or [])
            if not messages:
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": state["query"]},
                ]

            try:
                result = await llm.chat(messages, tool_specs)
            except Exception:
                tracing.mark_error(span, "llm_error")
                span.set_attribute(tracing.ATTR_AGENT_STATUS, "FAILED")
                return {"steps": steps, "status": "FAILED", "answer": "LLM call failed", "tool_calls": []}

            if result.final_text is not None:
                messages.append({"role": "assistant", "content": result.final_text})
                tracing.mark_ok(span)
                span.set_attribute(tracing.ATTR_AGENT_STATUS, "DONE")
                return {"steps": steps, "status": "DONE", "answer": result.final_text,
                        "messages": messages, "tool_calls": []}

            if not result.tool_calls:
                tracing.mark_ok(span)
                span.set_attribute(tracing.ATTR_AGENT_STATUS, "DONE")
                return {"steps": steps, "status": "DONE", "answer": "",
                        "messages": messages, "tool_calls": []}

            call = result.tool_calls[0]  # one tool per turn
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": call.id, "type": "function",
                                "function": {"name": call.name,
                                             "arguments": json.dumps(call.arguments, ensure_ascii=False)}}],
            })
            span.set_attribute("agent.tool.selected", call.name)
            span.set_attribute(tracing.ATTR_AGENT_STATUS, "READY")
            return {"steps": steps, "status": "READY", "messages": messages,
                    "tool_calls": [{"id": call.id, "name": call.name, "arguments": call.arguments}]}

    async def tool_node(state: AgentState) -> dict:
        call = state["tool_calls"][0]
        with tracer.start_as_current_span(
                "agent.tool", attributes={tracing.ATTR_RUN_ID: state.get("run_id", ""),
                                          "agent.tool.name": call["name"]}) as span:
            tool = registry.get(call["name"])
            messages = list(state["messages"])
            history = list(state.get("history") or [])

            if tool is None:
                tracing.mark_error(span, "unknown_tool")
                history.append({"error": "unknown tool"})
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps({"error": "unknown tool"})})
                return {"history": history, "messages": messages, "tool_calls": []}

            try:
                args = tool.schema.model_validate(call.get("arguments", {})).model_dump(mode="json")
            except ValidationError:
                tracing.mark_error(span, "invalid_arguments")
                history.append({"tool": tool.name, "error": "invalid arguments"})
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps({"error": "invalid arguments"})})
                return {"history": history, "messages": messages, "tool_calls": []}

            if tool.requires_approval:
                span.set_attribute("agent.approval", "pending")
                decision = interrupt({"tool": tool.name, "arguments": args})
                span.set_attribute("agent.approval", "approved" if decision else "denied")
                if decision is False:
                    span.set_attribute(tracing.ATTR_AGENT_STATUS, "DENIED")
                    return {"status": "DENIED", "tool_calls": []}

            started = time.monotonic()
            try:
                result = await _execute(tool, args)
                json.dumps(result)
                record = {"tool": tool.name, "result": result}
                span_status = "OK"
            except Exception:
                tracing.mark_error(span, "tool_execution_failed")
                record = {"tool": tool.name, "error": "tool execution failed"}
                span_status = "ERROR"
            store.span(state["run_id"], tool.name, span_status, time.monotonic() - started)

            history.append(record)
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": json.dumps(record, ensure_ascii=False)})
            tracing.mark_ok(span)
            return {"history": history, "messages": messages, "tool_calls": []}

    def route_agent(state: AgentState) -> str:
        return END if state.get("status") in TERMINAL else "tool"

    def route_tool(state: AgentState) -> str:
        return END if state.get("status") == "DENIED" else "agent"

    g = StateGraph(AgentState)
    g.add_node("agent", agent)
    g.add_node("tool", tool_node)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route_agent, {"tool": "tool", END: END})
    g.add_conditional_edges("tool", route_tool, {"agent": "agent", END: END})
    return g


class LangGraphRuntime:
    """Async runtime wrapping the compiled graph + a persistent checkpointer."""

    def __init__(self, store: Store, graph, checkpointer_cm):
        self.store = store
        self.graph = graph
        self._cm = checkpointer_cm
        self._tracer = tracing.get_tracer("agent-core.runtime")

    async def start(self, query: str) -> dict:
        run_id = uuid.uuid4().hex
        self.store.save(run_id, dict(query=query, history=[], steps=0, status="READY", pending=None))
        config = {"configurable": {"thread_id": run_id}}
        initial = {"run_id": run_id, "query": query, "steps": 0, "status": "READY",
                   "answer": "", "history": [], "messages": [], "tool_calls": []}
        token = tracing.set_baggage(tracing.ATTR_RUN_ID, run_id)
        try:
            with self._tracer.start_as_current_span(
                    "agent.run", attributes={tracing.ATTR_RUN_ID: run_id}):
                out = await self.graph.ainvoke(initial, config)
        finally:
            context.detach(token)
        return await self._sync(run_id, config, out)

    async def advance(self, run_id: str, approval: bool | None = None) -> dict:
        s = self.store.load(run_id)
        if s["status"] in TERMINAL:
            return dict(run_id=run_id, **s)
        if approval is None:
            return dict(run_id=run_id, **s)
        if s["status"] != "WAITING_APPROVAL":
            return dict(run_id=run_id, **s)

        config = {"configurable": {"thread_id": run_id}}
        token = tracing.set_baggage(tracing.ATTR_RUN_ID, run_id)
        try:
            with self._tracer.start_as_current_span(
                    "agent.resume", attributes={tracing.ATTR_RUN_ID: run_id,
                                                "agent.approval": approval}):
                out = await self.graph.ainvoke(Command(resume=approval), config)
        finally:
            context.detach(token)
        return await self._sync(run_id, config, out)

    async def _sync(self, run_id: str, config: dict, out: dict) -> dict:
        snapshot = await self.graph.aget_state(config)
        values = snapshot.values
        state = {
            "query": values.get("query"),
            "history": values.get("history", []),
            "steps": values.get("steps", 0),
            "status": values.get("status", "READY"),
            "pending": None,
        }
        if values.get("answer"):
            state["answer"] = values["answer"]

        interrupts = out.get("__interrupt__", ()) if isinstance(out, dict) else ()
        if interrupts:
            value = interrupts[0]
            state["status"] = "WAITING_APPROVAL"
            state["pending"] = value.value if hasattr(value, "value") else value

        self.store.save(run_id, state)
        return dict(run_id=run_id, **state)

    async def close(self) -> None:
        await self._cm.__aexit__(None, None, None)


async def build_runtime(tools: list[Tool], llm: LLMClient, store: Store,
                        max_steps: int = 6, checkpoint_path: str | None = None) -> LangGraphRuntime:
    path = checkpoint_path or (store.path + ".checkpoint")
    cm = AsyncSqliteSaver.from_conn_string(path)
    checkpointer = await cm.__aenter__()
    graph = build_graph(tools, llm, store, max_steps).compile(checkpointer=checkpointer)
    return LangGraphRuntime(store, graph, cm)
