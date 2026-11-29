"""Periodic local stock checks with a durable latest result."""
import asyncio
import json
import logging

import httpx
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)


class RedisInspectionLease:
    def __init__(self, url, namespace):
        from redis import Redis

        self.client = Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
        self.key = f'{namespace}:inspection'

    def acquire(self, seconds):
        return self.client.set(self.key, '1', nx=True, ex=seconds)


class StockInspection:
    def __init__(self, inventory, decisions, interval_seconds, warning_days=7, webhook_url=None, lease=None):
        self.inventory = inventory
        self.decisions = decisions
        self.interval_seconds = interval_seconds
        self.warning_days = warning_days
        self.webhook_url = webhook_url
        self.lease = lease
        with inventory.connect() as connection:
            connection.execute(
                'CREATE TABLE IF NOT EXISTS stock_inspection '
                '(id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL)'
            )
            connection.execute('CREATE TABLE IF NOT EXISTS inspection_delivery (alert_key TEXT PRIMARY KEY)')

    def check(self):
        if self.lease is not None and not self.lease.acquire(self.interval_seconds):
            return
        alerts = self.decisions.alerts(date.today(), self.warning_days)
        snapshot = {
            'completed_at': datetime.now(timezone.utc).isoformat(),
            'warning_days': self.warning_days,
            'alerts': alerts,
        }
        with self.inventory.connect() as connection:
            connection.execute(
                'INSERT INTO stock_inspection (id, payload) VALUES (1, ?) '
                'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                (json.dumps(snapshot, ensure_ascii=False),),
            )

        if self.webhook_url:
            self.notify(alerts)

    def notify(self, alerts):
        active = {
            json.dumps([item['kind'], item['sku'], item.get('version')]): item
            for item in alerts
        }
        with self.inventory.connect() as connection:
            delivered = {row['alert_key'] for row in connection.execute(
                'SELECT alert_key FROM inspection_delivery'
            )}
            connection.executemany(
                'DELETE FROM inspection_delivery WHERE alert_key=?',
                [(key,) for key in sorted(delivered - active.keys())],
            )

        pending = active.keys() - delivered
        if not pending:
            return
        try:
            response = httpx.post(
                self.webhook_url,
                json={'event': 'homestock.inventory_alerts', 'alerts': [
                    item for key, item in active.items() if key in pending
                ]},
                timeout=10,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise RuntimeError('Alert webhook delivery failed') from None
        with self.inventory.connect() as connection:
            connection.executemany(
                'INSERT INTO inspection_delivery (alert_key) VALUES (?) ON CONFLICT DO NOTHING',
                [(key,) for key in sorted(pending)],
            )

    def latest(self):
        with self.inventory.connect() as connection:
            row = connection.execute('SELECT payload FROM stock_inspection WHERE id=1').fetchone()
        return {
            'enabled': self.interval_seconds > 0,
            'interval_seconds': self.interval_seconds,
            'latest': json.loads(row['payload']) if row else None,
        }

    async def run(self, stop):
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.check)
            except Exception:
                logger.exception('Stock inspection failed')
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                continue
