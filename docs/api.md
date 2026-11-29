# HomeStock API

## 命令（Command Handler）

`InventoryService` 提供四个命令，均返回 JSON 摘要
`{command_id, product, status, version, events, quantity}`：

| 命令 | 方法 | 领域事件 | 业务规则 |
|---|---|---|---|
| `AddItem(product, quantity, expiry_date, batch_id?)` | `add_item` | `ItemAdded` | quantity>0，日期合法 |
| `RemoveItem(product, quantity, reason?)` | `remove_item` | `ItemRemoved` | quantity>0，不超库存 |
| `ConsumeItem(product, quantity, used_for?)` | `consume_item` | `ItemConsumed` | quantity>0，不超库存，FEFO |
| `ReconcileInventory(product, expected_quantity, reason?)` | `reconcile_inventory` | `ItemReconciled` | expected>=0 |

`command_id` 缺省时自动生成；显式提供时实现幂等（重复投递返回 `status: "duplicate"`）。

## Agent 工具（`build_homestock_tools`）

| 工具名 | 类型 | 需审批 | 说明 |
|---|---|---|---|
| `query_inventory` | 只读 | 否 | 查询某商品当前库存与批次（走投影） |
| `add_item` | 写 | **是** | 采购入库 |
| `remove_item` | 写 | 否 | 移除（丢弃/赠送） |
| `consume_item` | 写 | 否 | 消耗（FEFO 扣减） |
| `reconcile_inventory` | 写 | **是** | 盘点纠正 |

写工具均通过 `InventoryService` 发出命令，Agent 无法绕过领域规则直接改库存。

## 投影（`InventoryProjection`）

| 方法 | 说明 |
|---|---|
| `rebuild()` | 从事件流零起点全量重建 |
| `catch_up()` | 按 `global_position` 增量更新 |
| `quantity(product)` | 当前总库存 |
| `batches(product)` | 批次明细（FEFO 排序） |
| `verify()` | 全量重建与增量投影一致性校验 |
