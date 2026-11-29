"""Compatibility adapter between the legacy ``Store.span`` traces and OpenTelemetry.

The legacy SQLite trace API (``GET /runs/{id}/traces``) must keep working during the
migration. ``LegacyTraceBridge`` is a SpanProcessor that mirrors finished OTel spans into
the legacy ``Store``, so a deployment can switch to OTel-only instrumentation while the
old query surface keeps returning data.
"""

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanProcessor

from . import tracing
from .runtime import Store


def _status_name(span: ReadableSpan) -> str:
    name = span.status.status_code.name
    return {"OK": "OK", "ERROR": "ERROR"}.get(name, "UNSET")


def otel_span_to_legacy(span: ReadableSpan) -> dict:
    """Convert a finished OTel span to a legacy trace record (name/status/duration)."""
    start = span.start_time / 1e9 if span.start_time else 0.0
    end = span.end_time / 1e9 if span.end_time else start
    ctx = span.get_span_context()
    return {
        "trace_id": format(ctx.trace_id, "032x"),
        "span_id": format(ctx.span_id, "016x"),
        "name": span.name,
        "status": _status_name(span),
        "duration": max(0.0, end - start),
    }


class LegacyTraceBridge(SpanProcessor):
    """Mirror finished OTel spans into the legacy SQLite ``Store``.

    Only spans carrying ``agent.run.id`` are mirrored; each becomes a legacy trace row
    keyed by that run id, preserving the ``/runs/{id}/traces`` query contract.
    """

    def __init__(self, store: Store):
        self.store = store

    def on_start(self, span, parent_context=None):
        pass

    def on_end(self, span: ReadableSpan):
        run_id = span.attributes.get(tracing.ATTR_RUN_ID)
        if not run_id:
            return
        rec = otel_span_to_legacy(span)
        self.store.span(run_id, span.name, rec["status"], rec["duration"])

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True
