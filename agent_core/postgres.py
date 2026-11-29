"""基于 psycopg 3 的 PostgreSQL 任务与轨迹存储。"""
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from .runtime import Store


class PostgresStore(Store):
    placeholder='%s'

    @contextmanager
    def connect(self):
        with psycopg.connect(self.path,row_factory=dict_row) as connection:
            yield connection
