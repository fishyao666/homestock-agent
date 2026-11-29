"""SQLite and PostgreSQL connection adapters for the shared event store."""
import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Postgres:
    dsn: str = field(repr=False)
    schema: str = 'homestock'

def database_namespace(path):
    return 'homestock_' + hashlib.sha256(Path(path).stem.encode()).hexdigest()[:32]


class PostgresConnection:
    def __init__(self, connection, schema):
        self.connection = connection
        self.lock_id = int.from_bytes(hashlib.sha256(schema.encode()).digest()[:8],
                                      'big', signed=True)

    def execute(self, statement, parameters=()):
        if statement == 'BEGIN IMMEDIATE':
            return self.connection.execute('SELECT pg_advisory_xact_lock(%s)', (self.lock_id,))
        return self.connection.execute(self._sql(statement), parameters)

    def executemany(self, statement, rows):
        with self.connection.cursor() as cursor:
            cursor.executemany(self._sql(statement), rows)

    def executescript(self, script):
        for statement in script.split(';'):
            if statement.strip():
                self.execute(statement)

    @staticmethod
    def _sql(statement):
        return statement.replace("json_extract(payload, '$.barcode')",
                                 "(payload::jsonb ->> 'barcode')").replace('?', '%s')


@contextmanager
def connect(database):
    if isinstance(database, Postgres):
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row

        with psycopg.connect(database.dsn, connect_timeout=10, row_factory=dict_row) as connection:
            connection.execute(
                sql.SQL('SET LOCAL search_path TO {}').format(sql.Identifier(database.schema))
            )
            yield PostgresConnection(connection, database.schema)
    else:
        connection = sqlite3.connect(str(database), timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def create_postgres_schema(database):
    import psycopg
    from psycopg import sql

    with psycopg.connect(database.dsn, connect_timeout=10) as connection:
        connection.execute(
            sql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(sql.Identifier(database.schema))
        )


def is_unique_violation(error):
    return (
        getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
        or getattr(error, 'sqlstate', None) == '23505'
    )
