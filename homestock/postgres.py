"""基于 psycopg 3 的 PostgreSQL 库存事件存储。"""
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from .inventory import Inventory, normalize_sku


class PostgresInventory(Inventory):
    placeholder='%s'

    @contextmanager
    def connect(self):
        with psycopg.connect(self.path,row_factory=dict_row) as connection:
            yield connection

    def _begin(self,c,event,owner):
        c.execute('SELECT pg_advisory_xact_lock(1,hashtext(%s))',(owner+'\x1f'+event.idempotency_key,))
        c.execute('SELECT pg_advisory_xact_lock(2,hashtext(%s))',(owner+'\x1f'+normalize_sku(event.sku),))
