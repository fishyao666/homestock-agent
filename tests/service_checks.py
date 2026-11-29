"""Explicit integration tests requiring disposable PostgreSQL and Redis services."""
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from agent_core.graph_runtime import GraphRuntime
from agent_core.storage import Postgres
from homestock.api import create_app
from homestock.evaluation import evaluate, scripted_planner, seed
from homestock.inspection import RedisInspectionLease
from homestock.migrate import migrate


def test_postgres_migration_and_agent_roundtrip(tmp_path):
    database = Postgres(os.environ['HOMESTOCK_TEST_POSTGRES_DSN'], 'test_' + uuid.uuid4().hex)
    source = tmp_path / 'source.db'
    with TestClient(create_app(source, inspection_seconds=0)) as client:
        seed(client)

    report = migrate(source, database)
    assert report['products'] == 2
    assert report['inventory_events'] == 1
    with pytest.raises(ValueError, match='already contains'):
        migrate(source, database)

    app = create_app(database, scripted_planner, inspection_seconds=0, runtime_class=GraphRuntime)
    with TestClient(app) as client:
        assert client.get('/api/v1/inventory/milk').json()['ledger_quantity'] == 2
        assert evaluate(client)['passed'] == 9
        assert client.post('/api/v1/products', json={
            'sku': 'duplicate', 'name': 'duplicate', 'price_cents': 100, 'target_quantity': 1,
            'barcode': '036000291452',
        }).status_code == 409
        receipt = client.post('/api/v1/receipts/draft', json={'query': 'milk x2'}).json()
        url = f"/api/v1/receipts/{receipt['id']}/confirm"
        payload = {'lines': [{'sku': 'milk', 'quantity': 2, 'expected_version': 1}]}
        assert client.post(url, json=payload).status_code == 200
        assert client.post(url, json=payload).status_code == 200
        assert client.get('/api/v1/inventory/milk').json()['ledger_quantity'] == 4


def test_redis_shared_lease():
    url = os.environ['HOMESTOCK_TEST_REDIS_URL']
    name = 'test_' + uuid.uuid4().hex
    first = RedisInspectionLease(url, name)
    other = RedisInspectionLease(url, name)
    assert first.acquire(10)
    assert not other.acquire(10)
    assert RedisInspectionLease(url, name + '_another').acquire(10)

def test_configured_app_schedules_inspection_through_services(monkeypatch):
    import time

    from homestock.api import configured_app

    monkeypatch.setenv('HOMESTOCK_POSTGRES_DSN', os.environ['HOMESTOCK_TEST_POSTGRES_DSN'])
    monkeypatch.setenv('HOMESTOCK_REDIS_URL', os.environ['HOMESTOCK_TEST_REDIS_URL'])
    app = configured_app('service-' + uuid.uuid4().hex + '.db', inspection_seconds=1)
    with TestClient(app) as client:
        seed(client)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            report = client.get('/api/v1/alerts/inspection').json()['latest']
            if report and any(item['sku'] == 'eggs' for item in report['alerts']):
                assert report['warning_days'] == 7
                break
            time.sleep(0.03)
        else:
            pytest.fail('PostgreSQL snapshot from Redis-coordinated inspection was not published')
