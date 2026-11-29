"""HomeStock Event Store (SQLite) + a repository interface for future PostgreSQL.

Append-only with optimistic concurrency and idempotency:
  - ``event_id`` UNIQUE      -> duplicate events (same command) are rejected, never re-applied.
  - ``(aggregate_id, aggregate_version)`` UNIQUE -> per-aggregate ordering + conflict detection.
  - ``global_position``      -> monotonic AUTOINCREMENT, used for projection rebuild/replay.

Appends/reads are traced via OpenTelemetry; ``homestock.command.id`` (from Baggage) links an
append span back to its command, and ``homestock.event.ids`` lists the persisted events.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from .. import tracing


class ConcurrencyError(Exception):
    def __init__(self, aggregate_id, expected, actual):
        super().__init__(f"{aggregate_id}: expected version {expected}, actual {actual}")
        self.aggregate_id = aggregate_id
        self.expected = expected
        self.actual = actual


class DuplicateEventError(Exception):
    def __init__(self, event_id):
        super().__init__(f"duplicate event_id: {event_id}")
        self.event_id = event_id


@dataclass(frozen=True)
class EventRecord:
    event_id: str
    aggregate_id: str
    aggregate_version: int
    event_type: str
    payload: dict
    metadata: dict
    global_position: int
    occurred_at: str


class EventStore(Protocol):
    """Repository interface — a PostgreSQL implementation can replace SqliteEventStore."""

    def append(self, aggregate_id: str, events: list[dict], expected_version: int) -> int: ...
    def load(self, aggregate_id: str) -> list[EventRecord]: ...
    def load_all(self) -> list[EventRecord]: ...
    def load_since(self, global_position: int) -> list[EventRecord]: ...
    def version(self, aggregate_id: str) -> int: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    global_position INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    aggregate_id TEXT NOT NULL,
    aggregate_version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    metadata TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    UNIQUE(aggregate_id, aggregate_version)
);
"""


class SqliteEventStore:
    def __init__(self, path):
        self.path = str(path)
        self._tracer = tracing.get_tracer("agent-core.homestock")
        with self._connect() as c:
            c.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _record(row) -> EventRecord:
        return EventRecord(
            event_id=row["event_id"],
            aggregate_id=row["aggregate_id"],
            aggregate_version=row["aggregate_version"],
            event_type=row["event_type"],
            payload=json.loads(row["payload"]),
            metadata=json.loads(row["metadata"]),
            global_position=row["global_position"],
            occurred_at=row["occurred_at"],
        )

    def append(self, aggregate_id: str, events: list[dict], expected_version: int) -> int:
        """Append a batch atomically. Raises on version conflict or duplicate event_id."""
        event_ids = ",".join(e["event_id"] for e in events)
        command_id = tracing.get_baggage(tracing.ATTR_HS_COMMAND_ID) or ""
        with self._tracer.start_as_current_span("homestock.event_store.append", attributes={
            tracing.ATTR_HS_PRODUCT: aggregate_id,
            tracing.ATTR_HS_EVENT_COUNT: len(events),
            tracing.ATTR_HS_EVENT_IDS: event_ids,
            tracing.ATTR_HS_COMMAND_ID: command_id,
        }) as span:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    "SELECT COALESCE(MAX(aggregate_version),0) FROM events WHERE aggregate_id=?",
                    (aggregate_id,)).fetchone()[0]
                if current != expected_version:
                    raise ConcurrencyError(aggregate_id, expected_version, current)

                version = current
                for e in events:
                    version += 1
                    exists = conn.execute("SELECT 1 FROM events WHERE event_id=?", (e["event_id"],)).fetchone()
                    if exists:
                        raise DuplicateEventError(e["event_id"])
                    conn.execute(
                        "INSERT INTO events(event_id, aggregate_id, aggregate_version, event_type,"
                        " payload, metadata, occurred_at) VALUES(?,?,?,?,?,?,?)",
                        (e["event_id"], aggregate_id, version, e["event_type"],
                         json.dumps(e["payload"]), json.dumps(e["metadata"]), e["occurred_at"]))
                conn.commit()
                span.set_attribute(tracing.ATTR_HS_VERSION, version)
                tracing.mark_ok(span)
                return version
            except Exception as e:
                conn.rollback()
                tracing.record_exception(span, e)
                raise
            finally:
                conn.close()

    def load(self, aggregate_id: str) -> list[EventRecord]:
        with self._tracer.start_as_current_span("homestock.event_store.read",
                                                attributes={tracing.ATTR_HS_PRODUCT: aggregate_id}):
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM events WHERE aggregate_id=? ORDER BY aggregate_version",
                    (aggregate_id,)).fetchall()
                return [self._record(r) for r in rows]
            finally:
                conn.close()

    def load_all(self) -> list[EventRecord]:
        with self._tracer.start_as_current_span("homestock.event_store.read_all"):
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT * FROM events ORDER BY global_position").fetchall()
                return [self._record(r) for r in rows]
            finally:
                conn.close()

    def load_since(self, global_position: int) -> list[EventRecord]:
        with self._tracer.start_as_current_span("homestock.event_store.read_since",
                                                attributes={"homestock.position": global_position}):
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM events WHERE global_position>? ORDER BY global_position",
                    (global_position,)).fetchall()
                return [self._record(r) for r in rows]
            finally:
                conn.close()

    def version(self, aggregate_id: str) -> int:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT COALESCE(MAX(aggregate_version),0) FROM events WHERE aggregate_id=?",
                (aggregate_id,)).fetchone()[0]
        finally:
            conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
