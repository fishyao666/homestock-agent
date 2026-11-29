"""HomeStock: event-sourced household inventory domain."""

from .aggregate import (
    Batch,
    InsufficientStockError,
    InventoryState,
    allocate_fefo,
    apply_event,
    build_state,
)
from .commands import (
    AddItem,
    CommandError,
    ConsumeItem,
    InventoryService,
    ReconcileInventory,
    RemoveItem,
)
from .events import (
    BatchAddition,
    BatchAllocation,
    ItemAdded,
    ItemConsumed,
    ItemReconciled,
    ItemRemoved,
    deserialize,
    serialize,
)
from .projection import InventoryProjection, PROJECTION_VERSION
from .store import (
    ConcurrencyError,
    DuplicateEventError,
    EventRecord,
    EventStore,
    SqliteEventStore,
)
from .tools import build_homestock_tools

__all__ = [
    "Batch",
    "InsufficientStockError",
    "InventoryState",
    "allocate_fefo",
    "apply_event",
    "build_state",
    "AddItem",
    "RemoveItem",
    "ConsumeItem",
    "ReconcileInventory",
    "CommandError",
    "InventoryService",
    "ItemAdded",
    "ItemRemoved",
    "ItemConsumed",
    "ItemReconciled",
    "BatchAddition",
    "BatchAllocation",
    "serialize",
    "deserialize",
    "InventoryProjection",
    "PROJECTION_VERSION",
    "ConcurrencyError",
    "DuplicateEventError",
    "EventRecord",
    "EventStore",
    "SqliteEventStore",
    "build_homestock_tools",
]
