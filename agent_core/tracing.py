"""Unified OpenTelemetry tracing: provider / processor / exporter setup + helpers.

When no ``TracerProvider`` is configured, all OpenTelemetry calls degrade to no-ops, so
instrumentation can be added everywhere without affecting existing behavior.

Correlation design (see docs/observability.md): every agent run carries ``agent.run.id``
in Baggage; HomeStock commands carry ``homestock.command.id``. This links
``run_id -> trace_id -> span_id -> command_id -> event_id -> aggregate_version``.
"""

from opentelemetry import baggage, context, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, Status, StatusCode

# Module-level provider. OpenTelemetry's global TracerProvider is set-once, which breaks
# reconfiguration in tests; keeping our own reference lets callers reset it freely.
_provider: TracerProvider | None = None

# Span attribute names (see docs/observability.md for the full spec).
ATTR_RUN_ID = "agent.run.id"
ATTR_AGENT_STATUS = "agent.status"
ATTR_AGENT_STEPS = "agent.steps"
ATTR_LLM_MODEL = "llm.model"
ATTR_LLM_TOOL_COUNT = "llm.tool_call.count"
ATTR_LLM_PROMPT_TOKENS = "llm.usage.prompt_tokens"
ATTR_LLM_COMPLETION_TOKENS = "llm.usage.completion_tokens"
ATTR_LLM_TOTAL_TOKENS = "llm.usage.total_tokens"
ATTR_MCP_SERVER = "mcp.server.name"
ATTR_MCP_TOOL = "mcp.tool.name"
ATTR_MCP_CORRELATION = "mcp.correlation_id"
ATTR_HS_COMMAND_ID = "homestock.command.id"
ATTR_HS_COMMAND_TYPE = "homestock.command.type"
ATTR_HS_PRODUCT = "homestock.product"
ATTR_HS_VERSION = "homestock.aggregate_version"
ATTR_HS_EVENT_IDS = "homestock.event.ids"
ATTR_HS_EVENT_COUNT = "homestock.event.count"


def make_console_exporter() -> SpanExporter:
    return ConsoleSpanExporter()


def make_otlp_http_exporter(endpoint: str, headers: dict | None = None) -> SpanExporter:
    return OTLPSpanExporter(endpoint=endpoint, headers=headers)


def make_in_memory_exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


def configure_tracing(service_name: str = "agent-core", exporter: SpanExporter | None = None,
                      sampler=None, resource_attrs: dict | None = None,
                      use_batch: bool = True) -> TracerProvider:
    """Create and install a TracerProvider (stored on this module). ``exporter``
    defaults to ConsoleSpanExporter; use ``use_batch=False`` for synchronous export."""
    global _provider
    resource = Resource.create({"service.name": service_name, **(resource_attrs or {})})
    provider = TracerProvider(resource=resource, sampler=sampler)
    processor_cls = BatchSpanProcessor if use_batch else SimpleSpanProcessor
    provider.add_span_processor(processor_cls(exporter or ConsoleSpanExporter()))
    _provider = provider
    return provider


def reset() -> None:
    """Clear the module-level provider (back to no-op tracing)."""
    global _provider
    _provider = None


def add_span_processor(processor) -> None:
    if _provider is not None:
        _provider.add_span_processor(processor)


def get_tracer(name: str, version: str | None = None) -> trace.Tracer:
    if _provider is not None:
        return _provider.get_tracer(name, version)
    return trace.get_tracer(name, version)


def current_span() -> trace.Span:
    return trace.get_current_span()


def set_baggage(key: str, value: str):
    """Attach baggage and return a detach token (call ``context.detach`` when done)."""
    return context.attach(baggage.set_baggage(key, value))


def get_baggage(key: str) -> str | None:
    return baggage.get_baggage(key)


def record_exception(span, exc: BaseException) -> None:
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR))


def mark_error(span, error_type: str) -> None:
    span.set_attribute("error.type", str(error_type))
    span.set_status(Status(StatusCode.ERROR))


def mark_ok(span) -> None:
    span.set_status(Status(StatusCode.OK))


def configure_from_settings(s=None) -> TracerProvider | None:
    """Configure tracing from a :class:`~agent_core.settings.Settings` instance.

    Returns the provider, or None when tracing is disabled. With ``otel_enabled`` the
    exporter is chosen by ``otel_exporter`` (``console`` | ``otlp-http``).
    """
    from .settings import settings as _default

    s = s or _default
    if not s.otel_enabled:
        return None
    if s.otel_exporter == "otlp-http":
        exporter = make_otlp_http_exporter(s.otel_endpoint)
    elif s.otel_exporter == "none":
        return None
    else:
        exporter = make_console_exporter()
    sampler = TraceIdRatioBased(s.otel_sample_ratio) if s.otel_sample_ratio < 1.0 else None
    return configure_tracing(service_name=s.otel_service_name, exporter=exporter,
                             sampler=sampler)
