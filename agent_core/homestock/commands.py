"""HomeStock command handlers: validate, produce events, append atomically.

Business rules are enforced here (positive quantities, no negative stock, valid dates).
A command produces zero or more domain events; a failed command produces no events.
Idempotency is keyed by ``command_id``: re-sending the same command is a no-op.

Commands are traced via OpenTelemetry; ``homestock.command.id`` is propagated in Baggage
so the Event Store append span can be correlated back to the command and its events.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from opentelemetry import context

from .. import tracing
from . import events
from .aggregate import InsufficientStockError, allocate_fefo, build_state
from .store import DuplicateEventError, now_iso


class CommandError(Exception):
    pass


@dataclass(frozen=True)
class AddItem:
    product: str
    quantity: int
    expiry_date: str
    batch_id: str = ""
    command_id: str = ""
    user: str = "agent"


@dataclass(frozen=True)
class RemoveItem:
    product: str
    quantity: int
    reason: str = ""
    command_id: str = ""
    user: str = "agent"


@dataclass(frozen=True)
class ConsumeItem:
    product: str
    quantity: int
    used_for: str = ""
    command_id: str = ""
    user: str = "agent"


@dataclass(frozen=True)
class ReconcileInventory:
    product: str
    expected_quantity: int
    reason: str = ""
    expiry_date: str = ""   # only used when reconciling upward
    batch_id: str = ""
    command_id: str = ""
    user: str = "agent"


class InventoryService:
    def __init__(self, store):
        self.store = store
        self._tracer = tracing.get_tracer("agent-core.homestock")

    # -- internal helpers -------------------------------------------------
    def _events(self, product):
        return [events.deserialize(r.event_type, r.payload) for r in self.store.load(product)]

    def _state(self, product):
        return build_state(self._events(product))

    def _append(self, product, domain_events, version, command_id, tool, user):
        occurred = now_iso()
        records = []
        for i, e in enumerate(domain_events):
            records.append({
                "event_id": f"{command_id}:{i}",
                "event_type": events.event_type(e),
                "payload": events.serialize(e),
                "metadata": {"command_id": command_id, "tool": tool, "user": user},
                "occurred_at": occurred,
            })
        token = tracing.set_baggage(tracing.ATTR_HS_COMMAND_ID, command_id)
        try:
            new_version = self.store.append(product, records, version)
        finally:
            context.detach(token)
        return new_version, [r["event_type"] for r in records]

    @staticmethod
    def _check_quantity(q):
        if q <= 0:
            raise CommandError("quantity must be positive")

    @staticmethod
    def _validate_date(s):
        try:
            date.fromisoformat(s)
        except (ValueError, TypeError) as e:
            raise CommandError(f"invalid date: {s!r}") from e

    def _dup(self, command_id, product):
        return {"command_id": command_id, "product": product, "status": "duplicate",
                "version": self.store.version(product), "quantity": self._state(product).total()}

    def _summary(self, command_id, product, status, event_types, version):
        return {"command_id": command_id, "product": product, "status": status,
                "version": version, "events": event_types,
                "quantity": self._state(product).total()}

    def _span(self, command_type, product, command_id):
        return self._tracer.start_as_current_span("homestock.command", attributes={
            tracing.ATTR_HS_COMMAND_TYPE: command_type,
            tracing.ATTR_HS_PRODUCT: product,
            tracing.ATTR_HS_COMMAND_ID: command_id,
        })

    # -- commands ---------------------------------------------------------
    def add_item(self, cmd: AddItem, tool="add_item"):
        self._check_quantity(cmd.quantity)
        self._validate_date(cmd.expiry_date)
        product = cmd.product
        command_id = cmd.command_id or uuid.uuid4().hex
        with self._span("AddItem", product, command_id) as span:
            batch_id = cmd.batch_id or uuid.uuid4().hex[:8]
            event = events.ItemAdded(product, batch_id, cmd.quantity, cmd.expiry_date)
            version = self.store.version(product)
            try:
                new_version, types = self._append(product, [event], version, command_id, tool, cmd.user)
            except DuplicateEventError:
                span.set_attribute("homestock.status", "duplicate")
                return self._dup(command_id, product)
            span.set_attribute(tracing.ATTR_HS_VERSION, new_version)
            span.set_attribute("homestock.status", "applied")
            tracing.mark_ok(span)
            return self._summary(command_id, product, "applied", types, new_version)

    def remove_item(self, cmd: RemoveItem, tool="remove_item"):
        self._check_quantity(cmd.quantity)
        product = cmd.product
        command_id = cmd.command_id or uuid.uuid4().hex
        with self._span("RemoveItem", product, command_id) as span:
            state = self._state(product)
            if cmd.quantity > state.total():
                tracing.mark_error(span, "insufficient_stock")
                raise InsufficientStockError(f"cannot remove {cmd.quantity}, have {state.total()}")
            with self._tracer.start_as_current_span("homestock.fefo",
                                                    attributes={"homestock.quantity": cmd.quantity}):
                allocations = allocate_fefo(state, cmd.quantity)
            event = events.ItemRemoved(product, cmd.quantity, tuple(allocations), cmd.reason)
            version = self.store.version(product)
            try:
                new_version, types = self._append(product, [event], version, command_id, tool, cmd.user)
            except DuplicateEventError:
                span.set_attribute("homestock.status", "duplicate")
                return self._dup(command_id, product)
            span.set_attribute(tracing.ATTR_HS_VERSION, new_version)
            span.set_attribute("homestock.status", "applied")
            tracing.mark_ok(span)
            return self._summary(command_id, product, "applied", types, new_version)

    def consume_item(self, cmd: ConsumeItem, tool="consume_item"):
        self._check_quantity(cmd.quantity)
        product = cmd.product
        command_id = cmd.command_id or uuid.uuid4().hex
        with self._span("ConsumeItem", product, command_id) as span:
            state = self._state(product)
            if cmd.quantity > state.total():
                tracing.mark_error(span, "insufficient_stock")
                raise InsufficientStockError(f"cannot consume {cmd.quantity}, have {state.total()}")
            with self._tracer.start_as_current_span("homestock.fefo",
                                                    attributes={"homestock.quantity": cmd.quantity}):
                allocations = allocate_fefo(state, cmd.quantity)
            event = events.ItemConsumed(product, cmd.quantity, tuple(allocations), cmd.used_for)
            version = self.store.version(product)
            try:
                new_version, types = self._append(product, [event], version, command_id, tool, cmd.user)
            except DuplicateEventError:
                span.set_attribute("homestock.status", "duplicate")
                return self._dup(command_id, product)
            span.set_attribute(tracing.ATTR_HS_VERSION, new_version)
            span.set_attribute("homestock.status", "applied")
            tracing.mark_ok(span)
            return self._summary(command_id, product, "applied", types, new_version)

    def reconcile_inventory(self, cmd: ReconcileInventory, tool="reconcile_inventory"):
        if cmd.expected_quantity < 0:
            raise CommandError("expected_quantity must be >= 0")
        if cmd.expiry_date:
            self._validate_date(cmd.expiry_date)
        product = cmd.product
        command_id = cmd.command_id or uuid.uuid4().hex
        with self._span("ReconcileInventory", product, command_id) as span:
            state = self._state(product)
            current = state.total()
            if cmd.expected_quantity == current:
                span.set_attribute("homestock.status", "noop")
                return {"command_id": command_id, "product": product,
                        "status": "noop", "quantity": current}

            added = None
            removed = ()
            if cmd.expected_quantity > current:
                batch_id = cmd.batch_id or uuid.uuid4().hex[:8]
                expiry = cmd.expiry_date or date.today().isoformat()
                added = events.BatchAddition(batch_id, cmd.expected_quantity - current, expiry)
            else:
                with self._tracer.start_as_current_span("homestock.fefo",
                                                        attributes={"homestock.quantity": current - cmd.expected_quantity}):
                    removed = tuple(allocate_fefo(state, current - cmd.expected_quantity))

            event = events.ItemReconciled(product, cmd.expected_quantity, current, added, removed, cmd.reason)
            version = self.store.version(product)
            try:
                new_version, types = self._append(product, [event], version, command_id, tool, cmd.user)
            except DuplicateEventError:
                span.set_attribute("homestock.status", "duplicate")
                return self._dup(command_id, product)
            span.set_attribute(tracing.ATTR_HS_VERSION, new_version)
            span.set_attribute("homestock.status", "applied")
            tracing.mark_ok(span)
            return self._summary(command_id, product, "applied", types, new_version)
