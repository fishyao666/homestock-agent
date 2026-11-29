"""Opt-in, real-network DeepSeek acceptance checks; never mocked.

Run only after setting LLM_API_KEY locally:
    python -m pytest -q tests/test_live_deepseek.py
"""
import datetime as dt
import os
import pytest
import httpx
from fastapi.testclient import TestClient
from agent_core.llm import ChatPlanner
from homestock.api import create_app
from homestock.inventory import Inventory
from homestock.decision import Decisions, Product
from homestock.lifecycle import Lifecycle, BatchPurchase, ConsumptionObservation

pytestmark=pytest.mark.skipif(not os.environ.get('LLM_API_KEY'),reason='set LLM_API_KEY locally to run real DeepSeek acceptance')

def prepared_app(tmp_path):
    db=tmp_path/'live-deepseek.db'
    inventory=Inventory(db); decisions=Decisions(inventory); lifecycle=Lifecycle(inventory,decisions)
    decisions.save_product(Product(sku='milk',name='测试牛奶250ml',price_cents=500,target_quantity=4))
    lifecycle.purchase_batch(BatchPurchase(sku='milk',quantity=20,expected_version=0,
        idempotency_key='live-seed-purchase',expires_at=dt.date.today()+dt.timedelta(days=30)))
    today=dt.date.today()
    for index,quantity in enumerate((1,2,1)):
        lifecycle.record_consumption(ConsumptionObservation(sku='milk',quantity=0,
            observed_on=today-dt.timedelta(days=3-index),expected_version=1,
            idempotency_key=f'live-zero-day-{index}'))
    return db,create_app(db)

def test_live_model_selects_tools_keeps_context_and_recovers_from_tool_failure(tmp_path):
    db,app=prepared_app(tmp_path)
    with TestClient(app) as client:
        # One actual model-backed Agent run must call the requested tools in order.
        run=client.post('/api/v1/agent/runs',json={'query':
            '请先调用 query_inventory 查询 SKU milk 的账面库存，然后调用 forecast_consumption 查询 milk 的消耗预测，最后用中文总结。'})
        assert run.status_code==200,run.status_code
        state=run.json()
        assert state['status']=='DONE'
        trace=client.get(f"/api/v1/agent/runs/{state['run_id']}/traces").json()
        assert [span['name'] for span in trace][:2]==['query_inventory','forecast_consumption']
        assert state['history'][0]['result']['ledger_quantity']==20
        assert state['history'][1]['result']['status']=='FORECAST_AVAILABLE'

        # The model must request approval before a real mutation; the command
        # then fails for insufficient batches and the model must explain it.
        attempted=client.post('/api/v1/agent/runs',json={'query':
            '请调用 consume_inventory 工具，SKU milk，quantity 999；必须先请求审批，执行失败时说明原因。'})
        assert attempted.status_code==200
        pending=attempted.json()
        assert pending['status']=='WAITING_APPROVAL'
        assert pending['pending']['name']=='consume_inventory'
        denied_by_domain=client.post(f"/api/v1/agent/runs/{pending['run_id']}/approval",json={'approved':True})
        assert denied_by_domain.status_code==200
        result=denied_by_domain.json()
        assert any('insufficient batch' in entry.get('error','') for entry in result['history'])
        assert client.get('/api/v1/inventory/milk').json()['ledger_quantity']==20

def test_live_deepseek_rejects_invalid_key_without_echoing_it():
    invalid='homestock-invalid-key-acceptance'
    planner=ChatPlanner(os.environ.get('LLM_BASE_URL','https://api.deepseek.com'),
        os.environ.get('LLM_MODEL','deepseek-flash'),invalid,
        client=httpx.Client(timeout=httpx.Timeout(15,connect=5)))
    try:
        with pytest.raises(httpx.HTTPStatusError) as error:
            planner({'query':'authentication check','history':[]},[])
        assert error.value.response.status_code in (401,403)
        assert invalid not in str(error.value.response.headers)
    finally:
        planner.client.close()

def test_live_deepseek_timeout_and_invalid_model_are_network_errors_not_secret_leaks():
    key=os.environ['LLM_API_KEY']
    timeout_planner=ChatPlanner(os.environ.get('LLM_BASE_URL','https://api.deepseek.com'),
        os.environ.get('LLM_MODEL','deepseek-flash'),key,client=httpx.Client(timeout=.001))
    try:
        with pytest.raises(httpx.TimeoutException):
            timeout_planner({'query':'timeout acceptance','history':[]},[])
    finally:
        timeout_planner.client.close()
    invalid_model=ChatPlanner(os.environ.get('LLM_BASE_URL','https://api.deepseek.com'),
        'homestock-invalid-model-acceptance',key,client=httpx.Client(timeout=httpx.Timeout(15,connect=5)))
    try:
        with pytest.raises(httpx.HTTPStatusError) as error:
            invalid_model({'query':'model error acceptance','history':[]},[])
        assert 400<=error.value.response.status_code<500
        assert key not in str(error.value.response.headers)
    finally:
        invalid_model.client.close()
