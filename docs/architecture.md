# HomeStock 架构

## 整体流程

```mermaid
flowchart LR
    Agent["Agent Runtime（LangGraph）"] -->|工具调用| Tools["Agent 工具（tools.py）"]
    Tools -->|只读查询| Proj["Projection 投影"]
    Tools -->|命令| CH["Command Handler（commands.py）"]
    CH -->|1. 加载聚合状态| Agg["Inventory 聚合（aggregate.py）"]
    CH -->|2. 校验业务规则 + FEFO 分配| Agg
    CH -->|3. 产生领域事件| EV["Domain Events（events.py）"]
    CH -->|4. 原子追加 + 乐观并发 + 幂等| ES[("Event Store（SQLite）")]
    ES -->|事件流（global_position 递增）| Proj
    Proj -->|一致性校验 verify()| ES
```

## 组件职责

| 组件 | 文件 | 职责 |
|---|---|---|
| Domain Events | `events.py` | 不可变事实（`frozen` dataclass），序列化/反序列化 |
| Aggregate | `aggregate.py` | 派生状态 `InventoryState`、纯函数 `apply_event`、`allocate_fefo` |
| Event Store | `store.py` | 追加、版本校验、唯一约束、幂等、乐观并发；`EventStore` 协议预留 PG |
| Command Handler | `commands.py` | 命令校验 → 产生事件 → 原子追加 |
| Projection | `projection.py` | 当前库存 / 批次读模型，全量重建 + 增量更新 + 一致性校验 |
| Agent Tools | `tools.py` | 只读查询 + 写命令（走 Command Handler，采购/纠正需审批） |

## 核心不变量

1. **事件不可变**：事件追加后不修改、不删除；历史仅追加。
2. **命令是唯一写入口**：Agent 只能通过 Command Handler 修改库存，不能绕过领域规则。
3. **失败零副作用**：校验在追加前完成，追加在单个 SQLite 事务内原子提交。
4. **幂等**：相同 `command_id` 重复投递不会重复改变库存（`event_id = command_id:N`）。
5. **可重建**：任意时刻都可用事件流从零重建投影，且与增量投影一致（`verify()`）。
