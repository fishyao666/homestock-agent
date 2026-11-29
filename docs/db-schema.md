# 数据库结构说明

当前使用 **SQLite** 落地（`SqliteEventStore`），并预留 `EventStore` 协议供 PostgreSQL 迁移。

## events 表

```sql
CREATE TABLE events(
    global_position   INTEGER PRIMARY KEY AUTOINCREMENT,  -- 全局单调序号（重放/投影）
    event_id          TEXT NOT NULL UNIQUE,               -- 幂等键（command_id:N）
    aggregate_id      TEXT NOT NULL,                      -- 聚合根标识（product）
    aggregate_version INTEGER NOT NULL,                   -- 聚合内版本（1,2,3...）
    event_type        TEXT NOT NULL,                      -- ItemAdded / ...
    payload           TEXT NOT NULL,                      -- 事件负载（JSON）
    metadata          TEXT NOT NULL,                      -- command_id/tool/user（JSON）
    occurred_at       TEXT NOT NULL,                      -- ISO 时间戳
    UNIQUE(aggregate_id, aggregate_version)               -- 并发冲突检测 + 聚合内顺序
);
```

## 约束与机制

| 约束 | 作用 |
|---|---|
| `event_id UNIQUE` | 幂等：相同 `command_id` 的事件重复追加被拒绝，不重复改变库存 |
| `(aggregate_id, aggregate_version) UNIQUE` | 乐观并发：版本冲突抛 `ConcurrencyError` |
| `global_position AUTOINCREMENT` | 全量重放 / 投影增量更新的游标 |

追加在单个 `BEGIN IMMEDIATE ... COMMIT` 事务内完成；任何失败（版本冲突 / 重复 event_id）
整体 `ROLLBACK`，不产生部分事件。

## Repository 接口（PostgreSQL 迁移预留）

```python
class EventStore(Protocol):
    def append(self, aggregate_id, events, expected_version) -> int: ...
    def load(self, aggregate_id) -> list[EventRecord]: ...
    def load_all(self) -> list[EventRecord]: ...
    def load_since(self, global_position) -> list[EventRecord]: ...
    def version(self, aggregate_id) -> int: ...
```

上层（Command Handler、Projection）只依赖此协议，替换为 PostgreSQL 实现时不改动业务代码。
当前阶段未进行 PostgreSQL 兼容性验证。
