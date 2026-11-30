"""Integration coverage for recognition, disambiguation, auth and full-app wiring.

These tests are fully offline: vision/OCR services are injected, no paid API
or local Tesseract is required.
"""
from __future__ import annotations

import io
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from homestock.api import configured_app, create_app
from homestock.auth import Users
from homestock.decision import Decisions, Product
from homestock.inventory import Inventory
from homestock.evaluation import evaluate, scripted_planner, seed


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), 'white').save(buf, format='PNG')
    return buf.getvalue()


def test_barcode_entity_disambiguation(tmp_path):
    """条码精确命中唯一 SKU → 无需人工确认；规格冲突的候选被排除。"""
    d = Decisions(Inventory(tmp_path / 'db'))
    d.save_product(Product(sku='milk', name='纯牛奶250ml', barcode='036000291452',
                           price_cents=250, target_quantity=5))
    d.save_product(Product(sku='large', name='纯牛奶1L', price_cents=1200, target_quantity=2))
    r = d.match('036000291452')
    assert r['exact_unique'] == 'milk' and r['requires_confirmation'] is False
    assert r['matched_by'] == 'barcode'
    # 规格不一致的 1L 不会出现在 250ml 查询候选里。
    names = [x['sku'] for x in d.match('纯牛奶250毫升')['candidates']]
    assert 'large' not in names


def test_injected_ocr_receipt_pipeline(tmp_path):
    """注入 OCR 后，图片小票端到端生成草稿并完成确认，无需 Tesseract。"""
    with TestClient(create_app(tmp_path / 'db', ocr_extractor=lambda _: '纯牛奶250ml ×2')) as c:
        c.post('/api/v1/products', json={'sku': 'milk', 'name': '纯牛奶250ml',
                                         'price_cents': 500, 'target_quantity': 4})
        r = c.post('/api/v1/receipts/image', content=_png(), headers={'Content-Type': 'image/png'})
        assert r.status_code == 200
        body = r.json()
        assert body['suggestions'][0]['quantity'] == 2
        assert body['suggestions'][0]['match']['exact_unique'] == 'milk'
        confirm = c.post(f"/api/v1/receipts/{body['id']}/confirm", json={
            'lines': [{'sku': 'milk', 'quantity': 2, 'expected_version': 0}]})
        assert confirm.status_code == 200
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity'] == 2


def test_vision_recognition_wired_to_catalog(tmp_path):
    """多模态识别服务接入主链路：图片 → 名称/条码 → 目录匹配。"""
    class Vision:
        def recognize(self, data, mime):
            assert data.startswith(b'\x89PNG') and mime == 'image/png'
            return {'name': '牛奶', 'barcode': '036000291452'}

    with TestClient(create_app(tmp_path / 'db', recognition_service=Vision())) as c:
        c.post('/api/v1/products', json={'sku': 'milk', 'name': '牛奶250ml',
                                         'barcode': '036000291452', 'price_cents': 250,
                                         'target_quantity': 5})
        r = c.post('/api/v1/products/recognize', content=_png(),
                   headers={'Content-Type': 'image/png'})
        assert r.status_code == 200
        body = r.json()
        assert body['source'] == 'vision' and body['barcode'] == '036000291452'
        assert body['match']['exact_unique'] == 'milk'
        assert body['requires_confirmation'] is True  # 识别结果不直接入库


def test_bearer_auth_guards_writes_only(tmp_path):
    """令牌鉴权只保护写接口；读接口与首页公开。"""
    db = str(tmp_path / 'auth.db')

    def connect():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    users = Users(connect)
    token = users.create()['token']
    payload = {'sku': 'x', 'name': 'X', 'price_cents': 100, 'target_quantity': 1}
    with TestClient(create_app(tmp_path / 'main.db', auth_users=users)) as c:
        assert c.post('/api/v1/products', json=payload).status_code == 401
        assert c.post('/api/v1/products', json=payload,
                      headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert c.post('/api/v1/products', json=payload,
                      headers={'Authorization': f'Bearer {token}'}).status_code == 200
        assert c.get('/api/v1/products').status_code == 200
        assert c.get('/').status_code == 200


def test_configured_app_accepts_legacy_kwargs(tmp_path):
    """旧版调用方传入 inspection_seconds / runtime_class 不再导致 TypeError。"""
    from agent_core.graph_runtime import GraphRuntime

    app = configured_app(tmp_path / 'app.db', scripted_planner,
                         inspection_seconds=0, runtime_class=GraphRuntime)
    with TestClient(app) as c:
        seed(c)
        assert c.get('/api/v1/alerts/inspection').json()['enabled'] is False
        assert evaluate(c)['passed'] == 9
