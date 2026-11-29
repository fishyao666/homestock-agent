"""Agent tools that route inventory operations through the Command Handler.

The write tools never mutate inventory directly — they issue commands to
``InventoryService``, so the agent cannot bypass domain rules. Purchases (add_item) and
corrections (reconcile_inventory) require human approval.
"""

import uuid

from pydantic import BaseModel, ConfigDict, Field

from ..runtime import Tool
from .commands import (
    AddItem,
    ConsumeItem,
    InventoryService,
    ReconcileInventory,
    RemoveItem,
)
from .projection import InventoryProjection


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryArgs(_Strict):
    product: str = Field(min_length=1, max_length=100)


class AddArgs(_Strict):
    product: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0)
    expiry_date: str = Field(min_length=10, max_length=10, description="YYYY-MM-DD")


class RemoveArgs(_Strict):
    product: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0)
    reason: str = ""


class ConsumeArgs(_Strict):
    product: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0)
    used_for: str = ""


class ReconcileArgs(_Strict):
    product: str = Field(min_length=1, max_length=100)
    expected_quantity: int = Field(ge=0)
    reason: str = ""


def _dispatch(service: InventoryService, cmd, tool: str) -> dict:
    if isinstance(cmd, AddItem):
        return service.add_item(cmd, tool=tool)
    if isinstance(cmd, RemoveItem):
        return service.remove_item(cmd, tool=tool)
    if isinstance(cmd, ConsumeItem):
        return service.consume_item(cmd, tool=tool)
    if isinstance(cmd, ReconcileInventory):
        return service.reconcile_inventory(cmd, tool=tool)
    raise TypeError(f"unknown command {cmd!r}")


def build_homestock_tools(service: InventoryService, projection: InventoryProjection) -> list[Tool]:
    def query_inventory(product):
        projection.catch_up()
        state = projection.current(product)
        return {"product": product, "quantity": state.total(),
                "batches": [{"batch_id": b.batch_id, "quantity": b.quantity,
                             "expiry_date": b.expiry_date.isoformat()}
                            for b in state.sorted_batches()]}

    def add_item(product, quantity, expiry_date):
        result = _dispatch(service, AddItem(product, quantity, expiry_date,
                                            command_id=uuid.uuid4().hex), "add_item")
        projection.catch_up()
        return result

    def remove_item(product, quantity, reason):
        result = _dispatch(service, RemoveItem(product, quantity, reason,
                                               command_id=uuid.uuid4().hex), "remove_item")
        projection.catch_up()
        return result

    def consume_item(product, quantity, used_for):
        result = _dispatch(service, ConsumeItem(product, quantity, used_for,
                                                command_id=uuid.uuid4().hex), "consume_item")
        projection.catch_up()
        return result

    def reconcile_inventory(product, expected_quantity, reason):
        result = _dispatch(service, ReconcileInventory(product, expected_quantity, reason,
                                                       command_id=uuid.uuid4().hex),
                           "reconcile_inventory")
        projection.catch_up()
        return result

    return [
        Tool("query_inventory", QueryArgs, query_inventory,
             description="查询某商品当前库存与批次明细"),
        Tool("add_item", AddArgs, add_item, requires_approval=True,
             description="采购入库（新增批次，需人工审批）"),
        Tool("remove_item", RemoveArgs, remove_item,
             description="移除商品（如丢弃/赠送）"),
        Tool("consume_item", ConsumeArgs, consume_item,
             description="消耗商品（如烹饪使用，按 FEFO 扣减）"),
        Tool("reconcile_inventory", ReconcileArgs, reconcile_inventory, requires_approval=True,
             description="库存盘点纠正到目标数量（需人工审批）"),
    ]
