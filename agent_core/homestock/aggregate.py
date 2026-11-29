"""HomeStock inventory aggregate: derived state + pure event application + FEFO."""

from dataclasses import dataclass, field
from datetime import date

from . import events


class InsufficientStockError(Exception):
    pass


@dataclass(frozen=True)
class Batch:
    batch_id: str
    quantity: int
    expiry_date: date


@dataclass(frozen=True)
class InventoryState:
    """The inventory of a single product, as a map of batch_id -> Batch."""

    batches: dict[str, Batch] = field(default_factory=dict)

    def total(self) -> int:
        return sum(b.quantity for b in self.batches.values())

    def sorted_batches(self) -> list[Batch]:
        """Batches in FEFO order (earliest expiry first)."""
        return sorted(self.batches.values(), key=lambda b: b.expiry_date)


def apply_event(state: InventoryState, event) -> InventoryState:
    """Pure fold: return a NEW state with `event` applied. Never mutates input."""
    batches = dict(state.batches)

    if isinstance(event, events.ItemAdded):
        b = batches.get(event.batch_id)
        if b is None:
            batches[event.batch_id] = Batch(event.batch_id, event.quantity,
                                            date.fromisoformat(event.expiry_date))
        else:
            batches[event.batch_id] = Batch(b.batch_id, b.quantity + event.quantity, b.expiry_date)

    elif isinstance(event, (events.ItemRemoved, events.ItemConsumed)):
        for a in event.allocations:
            b = batches[a.batch_id]
            remaining = b.quantity - a.quantity
            if remaining <= 0:
                batches.pop(a.batch_id, None)
            else:
                batches[a.batch_id] = Batch(b.batch_id, remaining, b.expiry_date)

    elif isinstance(event, events.ItemReconciled):
        if event.added is not None:
            a = event.added
            b = batches.get(a.batch_id)
            if b is None:
                batches[a.batch_id] = Batch(a.batch_id, a.quantity,
                                            date.fromisoformat(a.expiry_date))
            else:
                batches[a.batch_id] = Batch(b.batch_id, b.quantity + a.quantity, b.expiry_date)
        for a in event.removed:
            b = batches[a.batch_id]
            remaining = b.quantity - a.quantity
            if remaining <= 0:
                batches.pop(a.batch_id, None)
            else:
                batches[a.batch_id] = Batch(b.batch_id, remaining, b.expiry_date)

    return InventoryState(batches)


def build_state(events) -> InventoryState:
    state = InventoryState()
    for e in events:
        state = apply_event(state, e)
    return state


def allocate_fefo(state: InventoryState, quantity: int) -> list[events.BatchAllocation]:
    """Allocate ``quantity`` from batches in FEFO order (earliest expiry first)."""
    if quantity > state.total():
        raise InsufficientStockError(f"insufficient stock: need {quantity}, have {state.total()}")
    remaining = quantity
    result: list[events.BatchAllocation] = []
    for b in state.sorted_batches():
        if remaining <= 0:
            break
        take = min(b.quantity, remaining)
        result.append(events.BatchAllocation(b.batch_id, take))
        remaining -= take
    return result
