# 领域事件设计

所有事件都是 `frozen` dataclass（不可变），通过 `events.serialize` / `events.deserialize`
往返 JSON。事件只在创建时产生，之后不被修改。

## 聚合

`Inventory` 以 `product`（SKU）为聚合根标识（`aggregate_id`）。聚合派生状态 `InventoryState`
为 `batch_id -> Batch{batch_id, quantity, expiry_date}`。每个 `product` 拥有独立的版本序列。

## 事件

### ItemAdded（采购入库）
- 语义：向某批次增加 `quantity` 件，`expiry_date` 为该批次的到期日。
- 约束：`quantity > 0`，`expiry_date` 为合法日期。
- 状态变化：若 `batch_id` 不存在则新建批次，否则累加数量。

### ItemRemoved（移除，如丢弃/赠送）
- 语义：移除 `quantity` 件，`reason` 记录原因。
- 约束：`quantity > 0`，且不超过当前总库存（否则 `InsufficientStockError`）。
- 状态变化：按 `allocations`（FEFO 顺序）逐批扣减，扣空的批次删除。

### ItemConsumed（消耗，如烹饪使用）
- 语义：同 `ItemRemoved`，语义上标记为「消耗」，`used_for` 记录用途。
- 状态变化：同 `ItemRemoved`。

### ItemReconciled（盘点纠正）
- 语义：将总库存纠正到 `expected_quantity`，`previous_quantity` 记录纠正前数量，`reason` 记录原因。
- 状态变化：`delta = expected - previous`。
  - `delta > 0`：`added` 记录新增批次（含 `expiry_date`，保证重放确定性）。
  - `delta < 0`：`removed` 记录按 FEFO 的扣减分配。
  - `delta == 0`：不产生事件（no-op）。

## FEFO（First-Expired-First-Out）

扣减时按 `expiry_date` 升序（最早到期优先）依次扣减。分配结果显式写入事件的
`allocations`，保证可审计、可重放。

## 元数据（关联关系）

每个事件 `metadata` 记录 `command_id`（命令 ID）、`tool`（触发工具名）、`user`。
结合 Agent 层的 span（`tool_name + run_id`），可形成 `run_id → 工具调用 → command_id → 事件`
的完整关联链。
