from dataclasses import FrozenInstanceError

import pytest

from agent_core.gateway import LLMResult, ToolCall
from agent_core.graph import build_runtime
from agent_core.homestock import (
    AddItem,
    ConsumeItem,
    InsufficientStockError,
    InventoryProjection,
    InventoryService,
    ItemAdded,
    ItemConsumed,
    ReconcileInventory,
    RemoveItem,
    SqliteEventStore,
    build_homestock_tools,
    build_state,
    deserialize,
)
from agent_core.homestock.store import ConcurrencyError, DuplicateEventError
from agent_core.runtime import Store


class ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    async def chat(self, messages, tools):
        return self._responses.pop(0) if self._responses else LLMResult(final_text="done")


def _ev(event_id, event_type, payload):
    return {"event_id": event_id, "event_type": event_type, "payload": payload,
            "metadata": {"command_id": "x"}, "occurred_at": "2026-11-29T00:00:00+00:00"}


def _svc(tmp_path):
    return InventoryService(SqliteEventStore(tmp_path / "events.db"))


# --- domain / event store ---

def test_event_immutability():
    e = ItemAdded("milk", "b1", 2, "2026-12-31")
    with pytest.raises(FrozenInstanceError):
        e.quantity = 5


def test_event_ordering(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="b1"))
    svc.add_item(AddItem("milk", 2, "2026-11-30", batch_id="b2"))
    records = svc.store.load("milk")
    assert [r.aggregate_version for r in records] == [1, 2]
    assert [r.global_position for r in records] == [1, 2]  # monotonic


def test_duplicate_command_is_idempotent(tmp_path):
    svc = _svc(tmp_path)
    cmd = AddItem("milk", 3, "2026-12-31", batch_id="b1", command_id="cmd-1")
    assert svc.add_item(cmd)["status"] == "applied"
    assert svc.add_item(cmd)["status"] == "duplicate"  # same command_id re-sent
    assert svc._state("milk").total() == 3            # unchanged


def test_concurrent_write_conflict(tmp_path):
    store = SqliteEventStore(tmp_path / "db")
    store.append("milk", [_ev("c1:0", "ItemAdded",
                              {"product": "milk", "batch_id": "b1", "quantity": 2,
                               "expiry_date": "2026-12-31"})], 0)
    with pytest.raises(ConcurrencyError):
        store.append("milk", [_ev("c2:0", "ItemAdded",
                                  {"product": "milk", "batch_id": "b2", "quantity": 1,
                                   "expiry_date": "2026-12-31"})], 0)  # stale version


def test_negative_stock_blocked(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 2, "2026-12-31", batch_id="b1"))
    with pytest.raises(InsufficientStockError):
        svc.consume_item(ConsumeItem("milk", 5))
    with pytest.raises(InsufficientStockError):
        svc.remove_item(RemoveItem("milk", 3))
    assert svc._state("milk").total() == 2


def test_rollback_no_partial_events(tmp_path):
    store = SqliteEventStore(tmp_path / "db")
    payload = {"product": "milk", "batch_id": "b1", "quantity": 2, "expiry_date": "2026-12-31"}
    store.append("milk", [_ev("c1:0", "ItemAdded", payload)], 0)
    with pytest.raises(DuplicateEventError):
        store.append("milk", [
            _ev("c2:0", "ItemAdded", payload),
            _ev("c1:0", "ItemAdded", payload),  # duplicate -> whole batch rolls back
        ], 1)
    assert store.version("milk") == 1
    assert len(store.load("milk")) == 1


# --- projection ---

def test_projection_rebuild_and_verify(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="b1"))
    svc.add_item(AddItem("eggs", 6, "2026-12-31", batch_id="b1"))
    svc.consume_item(ConsumeItem("milk", 1))
    proj = InventoryProjection(svc.store).rebuild()
    assert proj.quantity("milk") == 2
    assert proj.quantity("eggs") == 6
    assert proj.verify()


def test_projection_incremental_update(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="b1"))
    proj = InventoryProjection(svc.store).rebuild()
    svc.add_item(AddItem("milk", 2, "2026-11-30", batch_id="b2"))
    proj.catch_up()  # incremental
    assert proj.quantity("milk") == 5
    assert proj.verify()


# --- FEFO / batches ---

def test_fefo_earliest_expiry_first(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="late"))
    svc.add_item(AddItem("milk", 2, "2026-11-30", batch_id="early"))
    svc.consume_item(ConsumeItem("milk", 3))
    consumed = [e for e in svc._events("milk") if isinstance(e, ItemConsumed)][0]
    alloc = {a.batch_id: a.quantity for a in consumed.allocations}
    assert alloc["early"] == 2   # expires first -> consumed first
    assert alloc["late"] == 1


def test_batch_allocations_sum_to_quantity(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="late"))
    svc.add_item(AddItem("milk", 2, "2026-11-30", batch_id="early"))
    svc.consume_item(ConsumeItem("milk", 4))
    consumed = [e for e in svc._events("milk") if isinstance(e, ItemConsumed)][0]
    assert sum(a.quantity for a in consumed.allocations) == 4


# --- reconcile ---

def test_reconcile_down_and_up(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 5, "2026-12-31", batch_id="b1"))
    assert svc.reconcile_inventory(ReconcileInventory("milk", 2, reason="counted"))["status"] == "applied"
    assert svc._state("milk").total() == 2
    svc.reconcile_inventory(ReconcileInventory("milk", 4, reason="found", expiry_date="2027-01-01"))
    assert svc._state("milk").total() == 4


# --- replay / migration ---

def test_replay_reconstructs_state(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 3, "2026-12-31", batch_id="b1"))
    svc.consume_item(ConsumeItem("milk", 1))
    # rebuild the aggregate purely from its persisted event history
    state = build_state([deserialize(r.event_type, r.payload) for r in svc.store.load("milk")])
    assert state.total() == 2
    assert state.batches["b1"].quantity == 2


# --- agent integration (tools route through the command handler) ---

@pytest.mark.asyncio
async def test_agent_queries_inventory(tmp_path):
    svc = _svc(tmp_path)
    svc.add_item(AddItem("milk", 5, "2026-12-31", batch_id="b1"))
    proj = InventoryProjection(svc.store).rebuild()
    tools = build_homestock_tools(svc, proj)
    llm = ScriptedLLM([
        LLMResult(tool_calls=[ToolCall(id="c1", name="query_inventory", arguments={"product": "milk"})]),
        LLMResult(final_text="done"),
    ])
    rt = await build_runtime(tools, llm, Store(tmp_path / "rt.db"))
    try:
        result = await rt.start("check milk")
        assert result["status"] == "DONE"
        assert result["history"][0]["tool"] == "query_inventory"
        assert result["history"][0]["result"]["quantity"] == 5
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_agent_add_item_requires_approval(tmp_path):
    svc = _svc(tmp_path)
    proj = InventoryProjection(svc.store)
    tools = build_homestock_tools(svc, proj)
    llm = ScriptedLLM([
        LLMResult(tool_calls=[ToolCall(id="c1", name="add_item",
                                       arguments={"product": "milk", "quantity": 3,
                                                  "expiry_date": "2026-12-31"})]),
        LLMResult(final_text="done"),
    ])
    rt = await build_runtime(tools, llm, Store(tmp_path / "rt.db"))
    try:
        a = await rt.start("add milk")
        assert a["status"] == "WAITING_APPROVAL"
        assert svc._state("milk").total() == 0          # not applied before approval
        b = await rt.advance(a["run_id"], True)
        assert b["status"] == "DONE"
        assert svc._state("milk").total() == 3          # applied via command handler
    finally:
        await rt.close()
