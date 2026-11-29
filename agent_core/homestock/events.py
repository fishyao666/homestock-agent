"""HomeStock domain events (immutable facts, append-only).

Events are ``frozen`` dataclasses. They are serialized to JSON for the event store and
never mutated in place; replay always reconstructs the same state from the same events.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BatchAllocation:
    """A quantity taken from (or added to) a specific batch."""

    batch_id: str
    quantity: int


@dataclass(frozen=True)
class BatchAddition:
    """A quantity added to a batch, carrying the expiry date (deterministic replay)."""

    batch_id: str
    quantity: int
    expiry_date: str  # ISO date YYYY-MM-DD


@dataclass(frozen=True)
class ItemAdded:
    product: str
    batch_id: str
    quantity: int
    expiry_date: str  # ISO date


@dataclass(frozen=True)
class ItemRemoved:
    product: str
    quantity: int
    allocations: tuple[BatchAllocation, ...]
    reason: str


@dataclass(frozen=True)
class ItemConsumed:
    product: str
    quantity: int
    allocations: tuple[BatchAllocation, ...]
    used_for: str = ""


@dataclass(frozen=True)
class ItemReconciled:
    product: str
    expected_quantity: int
    previous_quantity: int
    added: BatchAddition | None
    removed: tuple[BatchAllocation, ...]
    reason: str


_EVENT_TYPES = {
    "ItemAdded": ItemAdded,
    "ItemRemoved": ItemRemoved,
    "ItemConsumed": ItemConsumed,
    "ItemReconciled": ItemReconciled,
}


def event_type(event) -> str:
    return type(event).__name__


def _alloc_to_dict(a: BatchAllocation) -> dict:
    return {"batch_id": a.batch_id, "quantity": a.quantity}


def _alloc_from_dict(d: dict) -> BatchAllocation:
    return BatchAllocation(d["batch_id"], d["quantity"])


def _add_to_dict(a: BatchAddition) -> dict:
    return {"batch_id": a.batch_id, "quantity": a.quantity, "expiry_date": a.expiry_date}


def _add_from_dict(d: dict) -> BatchAddition:
    return BatchAddition(d["batch_id"], d["quantity"], d["expiry_date"])


def serialize(event) -> dict[str, Any]:
    if isinstance(event, ItemAdded):
        return {"product": event.product, "batch_id": event.batch_id,
                "quantity": event.quantity, "expiry_date": event.expiry_date}
    if isinstance(event, ItemRemoved):
        return {"product": event.product, "quantity": event.quantity,
                "allocations": [_alloc_to_dict(a) for a in event.allocations],
                "reason": event.reason}
    if isinstance(event, ItemConsumed):
        return {"product": event.product, "quantity": event.quantity,
                "allocations": [_alloc_to_dict(a) for a in event.allocations],
                "used_for": event.used_for}
    if isinstance(event, ItemReconciled):
        return {"product": event.product, "expected_quantity": event.expected_quantity,
                "previous_quantity": event.previous_quantity,
                "added": _add_to_dict(event.added) if event.added else None,
                "removed": [_alloc_to_dict(a) for a in event.removed],
                "reason": event.reason}
    raise ValueError(f"unknown event: {event!r}")


def deserialize(event_type_str: str, payload: dict):
    cls = _EVENT_TYPES.get(event_type_str)
    if cls is None:
        raise ValueError(f"unknown event type: {event_type_str}")
    if cls is ItemAdded:
        return ItemAdded(payload["product"], payload["batch_id"],
                         payload["quantity"], payload["expiry_date"])
    if cls is ItemRemoved:
        return ItemRemoved(payload["product"], payload["quantity"],
                           tuple(_alloc_from_dict(a) for a in payload["allocations"]),
                           payload["reason"])
    if cls is ItemConsumed:
        return ItemConsumed(payload["product"], payload["quantity"],
                            tuple(_alloc_from_dict(a) for a in payload["allocations"]),
                            payload.get("used_for", ""))
    if cls is ItemReconciled:
        return ItemReconciled(payload["product"], payload["expected_quantity"],
                              payload["previous_quantity"],
                              _add_from_dict(payload["added"]) if payload.get("added") else None,
                              tuple(_alloc_from_dict(a) for a in payload.get("removed", [])),
                              payload["reason"])
    raise ValueError(f"unhandled event type: {event_type_str}")
