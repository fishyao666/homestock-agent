"""HomeStock read models: current inventory + batch projection.

Supports full rebuild from scratch, incremental catch-up, and a consistency check that
compares the incremental projection against a from-scratch rebuild. All operations are
traced via OpenTelemetry.
"""

from .. import tracing
from . import events
from .aggregate import InventoryState, apply_event

PROJECTION_VERSION = 1


class InventoryProjection:
    def __init__(self, store):
        self.store = store
        self.state: dict[str, InventoryState] = {}
        self.position = 0  # last applied global_position
        self._tracer = tracing.get_tracer("agent-core.homestock")

    def rebuild(self) -> "InventoryProjection":
        """Full rebuild from the beginning of the event stream."""
        with self._tracer.start_as_current_span("homestock.projection.rebuild"):
            self.state = {}
            self.position = 0
            for rec in self.store.load_all():
                self._apply(rec)
        return self

    def catch_up(self) -> "InventoryProjection":
        """Incrementally apply events newer than the current position."""
        with self._tracer.start_as_current_span("homestock.projection.catch_up"):
            for rec in self.store.load_since(self.position):
                self._apply(rec)
        return self

    def _apply(self, rec):
        cur = self.state.get(rec.aggregate_id, InventoryState())
        self.state[rec.aggregate_id] = apply_event(cur, events.deserialize(rec.event_type, rec.payload))
        self.position = rec.global_position

    def current(self, product: str) -> InventoryState:
        return self.state.get(product, InventoryState())

    def quantity(self, product: str) -> int:
        return self.current(product).total()

    def batches(self, product: str):
        return self.current(product).sorted_batches()

    def verify(self) -> bool:
        """Consistency check: from-scratch rebuild must equal the incremental projection."""
        with self._tracer.start_as_current_span("homestock.projection.verify") as span:
            fresh = InventoryProjection(self.store).rebuild()
            ok = fresh.state == self.state and fresh.position == self.position
            span.set_attribute("homestock.verify.ok", ok)
            tracing.mark_ok(span)
            return ok
