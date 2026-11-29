"""Copy an existing SQLite HomeStock database to an empty PostgreSQL schema."""
import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from agent_core.runtime import Store
from agent_core.storage import Postgres, connect, create_postgres_schema, database_namespace

from .decision import Decisions
from .inspection import StockInspection
from .inventory import Inventory

TABLES = (
    ('products', 'sku,payload'),
    ('inventory_events', 'key,sku,version,delta,kind,payload,quantity_after,created_at'),
    ('receipt_drafts', 'id,text,status,confirmation,result'),
    ('brand_preferences', 'id,payload'),
    ('runs', 'id,state'),
    ('spans', 'id,run_id,name,status,duration,created'),
    ('stock_inspection', 'id,payload'),
    ('inspection_delivery', 'alert_key'),
)


def migrate(source, destination):
    if not source.is_file():
        raise ValueError('Source SQLite database does not exist')
    create_postgres_schema(destination)
    inventory = Inventory(destination)
    decisions = Decisions(inventory)
    StockInspection(inventory, decisions, 0)
    Store(destination)

    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as old:
        old.execute('BEGIN')
        tables = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'inventory_events', 'products'} <= tables:
            raise ValueError('Source is missing the HomeStock inventory or product tables')
        with connect(destination) as new:
            new.execute('BEGIN IMMEDIATE')
            if any(new.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table, _ in TABLES):
                raise ValueError('Destination already contains HomeStock data')
            report = {}
            for table, columns in TABLES:
                if table not in tables:
                    continue
                placeholders = ','.join('?' for _ in columns.split(','))
                records = old.execute(f'SELECT {columns} FROM {table}')
                count = 0
                while batch := records.fetchmany(500):
                    new.executemany(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})', batch)
                    count += len(batch)
                report[table] = count
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--name', help='Target family ID or database name, defaults to source filename')
    arguments = parser.parse_args()
    dsn = os.environ.get('HOMESTOCK_POSTGRES_DSN')
    if not dsn:
        parser.error('Set HOMESTOCK_POSTGRES_DSN')
    try:
        report = migrate(arguments.source, Postgres(dsn, database_namespace(arguments.name or arguments.source)))
    except ValueError as error:
        parser.error(str(error))
    for table, count in report.items():
        print(f'{table}: {count}')


if __name__ == '__main__':
    main()
