import datetime as dt
import re, shutil, subprocess
import pytest
from fastapi.testclient import TestClient
from homestock.inventory import Inventory, Conflict
from homestock.decision import Decisions, Product
from homestock.lifecycle import Lifecycle, BatchPurchase, BatchReconcile, BatchConsume, InventoryStocktake, ConsumptionObservation, MemoryInput
from homestock.api import create_app

UTC=dt.timezone.utc

def setup(tmp_path):
    inv=Inventory(tmp_path/'stage4.db'); dec=Decisions(inv); life=Lifecycle(inv,dec)
    dec.save_product(Product(sku='milk',name='纯牛奶250ml',price_cents=500,target_quantity=4))
    return inv,dec,life

def test_batch_purchase_and_fefo(tmp_path):
    inv,dec,life=setup(tmp_path)
    p1=BatchPurchase(sku='milk',quantity=3,expected_version=0,idempotency_key='b1',expires_at=dt.date(2026,12,2))
    p2=BatchPurchase(sku='milk',quantity=4,expected_version=1,idempotency_key='b2',expires_at=dt.date(2026,12,20))
    life.purchase_batch(p1); life.purchase_batch(p2)
    result=life.consume_fefo(BatchConsume(sku='milk',quantity=4,expected_version=2,idempotency_key='consume1'))
    assert [x['quantity'] for x in result['allocations']]==[3,1]
    batches=life.batches('milk')
    assert [x['remaining_quantity'] for x in batches]==[0,3]
    assert inv.get('milk')['ledger_quantity']==3

def test_batch_idempotency_and_insufficient_atomic(tmp_path):
    inv,dec,life=setup(tmp_path)
    req=BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='purchase')
    first=life.purchase_batch(req); duplicate=life.purchase_batch(req)
    assert duplicate['duplicate'] is True and first['batch_id']==duplicate['batch_id']
    with pytest.raises(Conflict):
        life.consume_fefo(BatchConsume(sku='milk',quantity=3,expected_version=1,idempotency_key='too-many'))
    assert inv.get('milk')['ledger_quantity']==2
    assert sum(x['remaining_quantity'] for x in life.batches('milk'))==2

def test_expiry_alert_and_reminder_dedup(tmp_path):
    inv,dec,life=setup(tmp_path)
    today=dt.date(2026,11,29)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='exp',expires_at=today+dt.timedelta(days=2)))
    alerts=life.expiry_alerts(7,today)
    assert len(alerts)==1 and alerts[0]['status']=='EXPIRING'
    first=life.generate_reminders(7,today); second=life.generate_reminders(7,today)
    assert len(first['created'])==1 and len(second['created'])==0
    assert len(second['open_reminders'])==1

def test_forecast_sma_ses_and_insufficient(tmp_path):
    inv,dec,life=setup(tmp_path)
    assert life.forecast('milk')['status']=='INSUFFICIENT_DATA'
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=30,expected_version=0,idempotency_key='forecast-stock'))
    for idx,(day,q) in enumerate([(1,2),(2,4),(3,3),(4,5)]):
        version=idx+1
        life.record_consumption(ConsumptionObservation(sku='milk',quantity=q,observed_on=dt.date(2026,11,day),expected_version=version,idempotency_key=f'c{idx}'))
    result=life.forecast('milk',window=3,horizon=2,alpha=.5)
    assert result['status']=='FORECAST_AVAILABLE'
    assert result['sma_daily']==4.0
    assert result['ses_daily']==4.0
    assert result['backtest_mae_ses'] is not None
    assert len(result['forecast'])==2

def test_consumption_observation_idempotency(tmp_path):
    inv,dec,life=setup(tmp_path)
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=5,expected_version=0,idempotency_key='obs-stock'))
    req=ConsumptionObservation(sku='milk',quantity=1,observed_on=dt.date(2026,11,29),expected_version=1,idempotency_key='obs1')
    a=life.record_consumption(req); b=life.record_consumption(req)
    assert a['observation_id']==b['observation_id'] and b['duplicate'] is True
    assert inv.get('milk')['ledger_quantity']==4
    with pytest.raises(Conflict):
        life.record_consumption(req.model_copy(update={'quantity':2}))

def test_observed_consumption_updates_fefo_batches_atomically(tmp_path):
    inv,dec,life=setup(tmp_path)
    today=dt.date.today()
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='observed-b1',expires_at=today+dt.timedelta(days=1)))
    life.purchase_batch(BatchPurchase(sku='milk',quantity=3,expected_version=1,idempotency_key='observed-b2',expires_at=today+dt.timedelta(days=9)))
    result=life.record_consumption(ConsumptionObservation(sku='milk',quantity=3,observed_on=today,expected_version=2,idempotency_key='observed-consume'))
    assert [a['quantity'] for a in result['allocations']]==[2,1]
    assert [b['remaining_quantity'] for b in life.batches('milk')]==[0,2]
    assert inv.get('milk')['ledger_quantity']==2

def test_observed_consumption_cannot_leave_batch_ledger_inconsistent(tmp_path):
    inv,dec,life=setup(tmp_path)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='only-expired',expires_at=dt.date.today()-dt.timedelta(days=1)))
    with pytest.raises(Conflict):
        life.record_consumption(ConsumptionObservation(sku='milk',quantity=1,observed_on=dt.date.today(),expected_version=1,idempotency_key='bad-observation'))
    assert inv.get('milk')['ledger_quantity']==2
    assert life.batches('milk')[0]['remaining_quantity']==2

def test_memory_expiration_and_source(tmp_path):
    inv,dec,life=setup(tmp_path)
    now=dt.datetime(2026,11,29,tzinfo=UTC)
    life.put_memory(MemoryInput(memory_key='brand.milk',memory_type='brand_preference',value='品牌A',confidence=.9,expires_at=now+dt.timedelta(days=30)),now)
    life.put_memory(MemoryInput(memory_key='budget.weekly',memory_type='budget_preference',value='每周预算不超过200元',confidence=.8),now)
    assert len(life.memories(now))==2
    assert len(life.memories(now+dt.timedelta(days=31)))==1
    assert life.memories(now+dt.timedelta(days=31))[0]['source']=='USER_CONFIRMED'

def test_stage4_api(tmp_path):
    with TestClient(create_app(tmp_path/'api.db')) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'纯牛奶250ml','price_cents':500,'target_quantity':4})
        r=c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':3,'expected_version':0,'idempotency_key':'api-batch','expires_at':'2026-12-02'})
        assert r.status_code==200
        assert c.get('/api/v1/inventory/expiry-alerts?within_days=7').status_code==200
        assert c.post('/api/v1/memories',json={'memory_key':'brand','memory_type':'brand_preference','value':'品牌A','confidence':.8}).status_code==200
        assert len(c.get('/api/v1/memories').json())==1
        assert c.post('/api/v1/reminders/refresh?within_days=7').status_code==200

def test_dashboard_api_aggregates_sqlite_inventory_batches_and_reminders(tmp_path):
    with TestClient(create_app(tmp_path/'dashboard.db')) as c:
        assert c.post('/api/v1/products',json={'sku':'milk','name':'纯牛奶','price_cents':500,'target_quantity':4}).status_code==200
        purchased=c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':3,'expected_version':0,'idempotency_key':'dash-batch','expires_at':(dt.date.today()+dt.timedelta(days=2)).isoformat()})
        assert purchased.status_code==200
        result=c.get('/api/v1/dashboard')
        assert result.status_code==200
        data=result.json()
        assert data['summary']=={'product_count':1,'known_ledger_skus':1,'open_reminders':1,'expiring_batches':1}
        assert data['products'][0]['ledger_quantity']==3
        assert data['products'][0]['tracked_batch_quantity']==3
        assert data['reminders'][0]['sku']=='milk'

def test_agent_write_requires_approval_then_executes_command(tmp_path):
    from homestock.api import create_app
    def planner(state,tools):
        if state['history']: return {'type':'final','answer':'已处理'}
        return {'type':'tool','name':'consume_inventory','arguments':{'sku':'milk','quantity':1}}
    with TestClient(create_app(tmp_path/'agent-write.db',planner=planner)) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':4})
        c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':2,'expected_version':0,'idempotency_key':'agent-stock'})
        run=c.post('/api/v1/agent/runs',json={'query':'消耗一盒牛奶'}).json()
        assert run['status']=='WAITING_APPROVAL'
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity']==2
        done=c.post(f"/api/v1/agent/runs/{run['run_id']}/approval",json={'approved':True})
        assert done.status_code==200 and done.json()['status']=='DONE'
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity']==1

def test_background_reminder_scheduler_generates_on_startup_and_stops(tmp_path):
    db=tmp_path/'scheduled.db'
    inv=Inventory(db); dec=Decisions(inv); life=Lifecycle(inv,dec)
    dec.save_product(Product(sku='tea',name='茶',price_cents=300,target_quantity=2))
    life.purchase_batch(BatchPurchase(sku='tea',quantity=1,expected_version=0,idempotency_key='scheduled-batch',expires_at=dt.date.today()+dt.timedelta(days=2)))
    app=create_app(db,reminder_interval_seconds=60)
    with TestClient(app) as c:
        # The startup sweep is asynchronous; the scheduler status records its completion.
        import time
        deadline=time.monotonic()+2
        status=c.get('/api/v1/reminders/scheduler').json()
        while status['last_run_at'] is None and time.monotonic()<deadline:
            time.sleep(.02)
            status=c.get('/api/v1/reminders/scheduler').json()
        assert status['running'] is True and status['last_run_at']
        reminders=c.get('/api/v1/reminders').json()
        assert reminders and reminders[0]['sku']=='tea'
    assert app.state.reminder_task.done()

def test_agent_can_read_forecast_and_confirm_received_purchase(tmp_path):
    requested_expiry=dt.date.today()+dt.timedelta(days=10)
    def planner(state,tools):
        if state['history']: return {'type':'final','answer':'已登记到货'}
        assert {'forecast_consumption','get_household_preferences','record_received_purchase'} <= set(t.name for t in tools)
        return {'type':'tool','name':'record_received_purchase','arguments':{'sku':'milk','quantity':2,'expires_at':requested_expiry.isoformat(),'unit_cost_cents':450}}
    with TestClient(create_app(tmp_path/'agent-purchase.db',planner=planner)) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':4})
        run=c.post('/api/v1/agent/runs',json={'query':'牛奶到货两盒，请录入'}).json()
        assert run['status']=='WAITING_APPROVAL'
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity']==0
        completed=c.post(f"/api/v1/agent/runs/{run['run_id']}/approval",json={'approved':True}).json()
        assert completed['status']=='DONE'
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity']==2
        batch=c.get('/api/v1/inventory/batches?sku=milk').json()[0]
        assert batch['remaining_quantity']==2 and batch['expires_at']==requested_expiry.isoformat()

def test_home_page_has_procurement_to_receipt_flow(tmp_path):
    with TestClient(create_app(tmp_path/'page.db')) as c:
        page=c.get('/')
        assert page.status_code==200
        assert 'async function loadDashboard()' in page.text
        assert 'async function plan()' in page.text
        assert '填入到货登记' in page.text
        assert 'function renderAgent(r)' in page.text
        assert '批准执行' in page.text and '拒绝' in page.text
        assert 'prepareStocktake()' in page.text and 'addStocktakeRow()' in page.text

def test_inline_frontend_scripts_parse_with_node(tmp_path):
    node=shutil.which('node')
    if not node: pytest.skip('Node.js is not installed')
    html=(__import__('pathlib').Path(__file__).parents[1]/'homestock'/'index.html').read_text(encoding='utf-8')
    scripts=re.findall(r'<script>(.*?)</script>',html,re.S)
    assert scripts
    for index,script in enumerate(scripts,1):
        result=subprocess.run([node,'--check','-'],input=script,text=True,capture_output=True)
        assert result.returncode==0, f'inline script {index}: {result.stderr}'

def test_shopping_list_persists_deduplicates_and_closes(tmp_path):
    with TestClient(create_app(tmp_path/'shopping-list.db')) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':4})
        c.post('/api/v1/inventory/events',json={'sku':'milk','kind':'RECONCILE','quantity':0,'expected_version':0,'idempotency_key':'shopping-count'})
        first=c.post('/api/v1/shopping/lists',json={'budget_cents':2000,'items':[{'sku':'milk','quantity':2}]})
        assert first.status_code==200
        list_id=first.json()['id']
        duplicate=c.post('/api/v1/shopping/lists',json={'budget_cents':2000,'items':[{'sku':'milk','quantity':3}]})
        assert duplicate.status_code==200 and duplicate.json()['already_listed']==['milk']
        assert duplicate.json()['items'][0]['quantity']==2
        assert c.get('/api/v1/shopping/lists/active').json()['id']==list_id
        closed=c.post(f'/api/v1/shopping/lists/{list_id}/close?status=COMPLETED')
        assert closed.json()['status']=='COMPLETED'
        assert c.get('/api/v1/shopping/lists/active').json() is None

def test_shopping_list_only_accepts_current_recommendations(tmp_path):
    with TestClient(create_app(tmp_path/'shopping-recommendation.db')) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':1})
        result=c.post('/api/v1/shopping/lists',json={'budget_cents':1000,'items':[{'sku':'milk','quantity':99}]})
        assert result.status_code==422
        assert c.get('/api/v1/shopping/lists/active').json() is None

def test_deepseek_defaults_and_secret_free_agent_status(tmp_path,monkeypatch):
    monkeypatch.delenv('LLM_BASE_URL',raising=False)
    monkeypatch.delenv('LLM_MODEL',raising=False)
    monkeypatch.delenv('LLM_API_KEY',raising=False)
    with TestClient(create_app(tmp_path/'agent-status.db')) as c:
        status=c.get('/api/v1/agent/status').json()
        assert status=={'configured':False,'provider':'DeepSeek','base_url':'https://api.deepseek.com','model':'deepseek-flash','api_key_present':False}
        response=c.post('/api/v1/agent/runs',json={'query':'查看库存'})
        assert response.status_code==503 and 'LLM_API_KEY' in response.json()['detail']
    monkeypatch.setenv('LLM_API_KEY','local-test-placeholder')
    with TestClient(create_app(tmp_path/'agent-status-configured.db')) as c:
        status=c.get('/api/v1/agent/status').json()
        assert status['configured'] and status['api_key_present']
        assert 'local-test-placeholder' not in str(status)

def test_full_sqlite_lifecycle_procurement_and_restart_flow(tmp_path):
    db=tmp_path/'full-household.db'
    today=dt.date.today()
    with TestClient(create_app(db)) as c:
        product=c.post('/api/v1/products',json={'sku':'milk','name':'纯牛奶250ml','price_cents':500,'target_quantity':4})
        assert product.status_code==200
        first=c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':3,'expected_version':0,'idempotency_key':'flow-batch-a','expires_at':(today+dt.timedelta(days=2)).isoformat()})
        second=c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':4,'expected_version':1,'idempotency_key':'flow-batch-b','expires_at':(today+dt.timedelta(days=20)).isoformat()})
        assert first.status_code==second.status_code==200
        observed=[]
        for index,(offset,quantity,version) in enumerate([(-3,2,2),(-2,1,3),(-1,1,4)]):
            response=c.post('/api/v1/consumption/observations',json={'sku':'milk','quantity':quantity,
                'observed_on':(today+dt.timedelta(days=offset)).isoformat(),'expected_version':version,'idempotency_key':f'flow-consume-{index}'})
            assert response.status_code==200
            observed.append(response.json())
        assert [a['quantity'] for a in observed[0]['allocations']]==[2]
        assert [a['quantity'] for a in observed[1]['allocations']]==[1]
        assert observed[2]['allocations'][0]['quantity']==1
        assert c.get('/api/v1/inventory/batches?sku=milk').json()[0]['remaining_quantity']==0
        assert c.get('/api/v1/consumption/milk/forecast').json()['status']=='FORECAST_AVAILABLE'
        new_purchase=c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':5,'expected_version':5,
            'idempotency_key':'flow-batch-c','expires_at':(today+dt.timedelta(days=1)).isoformat()})
        assert new_purchase.status_code==200
        stocktake=c.post('/api/v1/inventory/stocktake',json={'sku':'milk','counted_quantity':9,'expected_version':6,
            'idempotency_key':'flow-stocktake','allocations':[{'quantity':5,'expires_at':(today+dt.timedelta(days=1)).isoformat()},
                {'quantity':4,'expires_at':(today+dt.timedelta(days=20)).isoformat()}]})
        assert stocktake.status_code==200 and stocktake.json()['inventory']['ledger_quantity']==9
        advice=c.post('/api/v1/shopping/plan',json={'budget_cents':3000}).json()
        milk_signal=next(s for s in advice['signals'] if s['sku']=='milk')
        assert milk_signal['projected_expiry_loss_7d']>0
        milk_line=next(i for i in advice['items'] if i['sku']=='milk')
        assert milk_line['quantity']>0
        saved=c.post('/api/v1/shopping/lists',json={'budget_cents':3000,'items':[{'sku':'milk','quantity':milk_line['quantity']}]})
        assert saved.status_code==200
        list_id=saved.json()['id']
        assert c.get('/api/v1/shopping/lists/active').json()['items'][0]['sku']=='milk'
        assert c.post(f'/api/v1/shopping/lists/{list_id}/close?status=COMPLETED').json()['status']=='COMPLETED'
    # A new app instance over the same real SQLite file observes persisted state.
    with TestClient(create_app(db)) as restarted:
        assert restarted.get('/api/v1/inventory/milk').json()['ledger_quantity']==9
        assert restarted.get('/api/v1/inventory/batches?sku=milk').json()
        assert restarted.get('/api/v1/shopping/lists/active').json() is None

def test_purchase_plan_applies_confirmed_avoid_and_budget_memories(tmp_path):
    inv,dec,life=setup(tmp_path)
    dec.save_product(Product(sku='eggs',name='鸡蛋',price_cents=200,target_quantity=4))
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='RECONCILE',quantity=0,expected_version=0,idempotency_key='count-milk'))
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='eggs',kind='RECONCILE',quantity=0,expected_version=0,idempotency_key='count-eggs'))
    life.put_memory(MemoryInput(memory_key='avoid.milk',memory_type='avoid_product',value='milk',confidence=1))
    life.put_memory(MemoryInput(memory_key='budget.weekly',memory_type='budget_preference',value='每周预算上限 ¥5',confidence=1))
    result=dec.plan(2000)
    assert result['effective_budget_cents']==500
    assert result['total_cents']<=500
    assert all(line['sku']!='milk' for line in result['items'])
    assert result['excluded_by_preferences'][0]['sku']=='milk'

def test_purchase_plan_increases_quantity_for_forecasted_expiry_loss(tmp_path):
    inv,dec,life=setup(tmp_path)
    today=dt.date.today()
    life.purchase_batch(BatchPurchase(sku='milk',quantity=10,expected_version=0,idempotency_key='expiry-plan-stock',expires_at=today+dt.timedelta(days=1)))
    for index,quantity in enumerate([1,1,1]):
        life.record_consumption(ConsumptionObservation(sku='milk',quantity=quantity,observed_on=today-dt.timedelta(days=3-index),expected_version=index+1,idempotency_key=f'expiry-plan-use-{index}'))
    life.stocktake(InventoryStocktake(sku='milk',counted_quantity=7,expected_version=4,idempotency_key='expiry-plan-count',allocations=[{'quantity':7,'expires_at':today+dt.timedelta(days=1)}]))
    plan=dec.plan(5000)
    signal=next(item for item in plan['signals'] if item['sku']=='milk')
    assert signal['forecast_status']=='FORECAST_AVAILABLE'
    assert signal['projected_expiry_loss_7d']>0
    assert next(item for item in plan['items'] if item['sku']=='milk')['quantity']>0

def test_shopping_plan_exposes_forecast_expiry_and_duplicate_signals(tmp_path):
    inv,dec,life=setup(tmp_path)
    dec.save_product(Product(sku='milk-copy',name='纯牛奶250ml',price_cents=500,target_quantity=4))
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='plan-exp',expires_at=dt.date.today()+dt.timedelta(days=2)))
    plan=dec.plan(2000)
    assert plan['signals'][0]['expiring_quantity']==2
    assert plan['possible_duplicates']

def test_zero_consumption_observation_is_not_missing_data(tmp_path):
    inv,dec,life=setup(tmp_path)
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=10,expected_version=0,idempotency_key='zero-stock'))
    version=1
    for idx,(day,q) in enumerate([(1,2),(2,0),(3,3)]):
        result=life.record_consumption(ConsumptionObservation(sku='milk',quantity=q,observed_on=dt.date(2026,11,day),expected_version=version,idempotency_key=f'z{idx}'))
        if q: version+=1
        assert result['duplicate'] is False
    f=life.forecast('milk')
    assert f['status']=='FORECAST_AVAILABLE'
    assert f['sma_daily']==round((2+0+3)/3,3)
    assert inv.get('milk')['ledger_quantity']==5

def test_forecast_rejects_gapped_observation_dates(tmp_path):
    inv,dec,life=setup(tmp_path)
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=20,expected_version=0,idempotency_key='gap-stock'))
    for idx,(day,q) in enumerate([(1,2),(2,1),(4,3)]):
        life.record_consumption(ConsumptionObservation(sku='milk',quantity=q,observed_on=dt.date(2026,11,day),expected_version=idx+1,idempotency_key=f'g{idx}'))
    assert life.forecast('milk')['status']=='GAPPED_DATA'

def test_expired_batches_not_consumed(tmp_path):
    inv,dec,life=setup(tmp_path)
    today=dt.date.today()
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='expired',expires_at=today-dt.timedelta(days=1)))
    life.purchase_batch(BatchPurchase(sku='milk',quantity=3,expected_version=1,idempotency_key='fresh',expires_at=today+dt.timedelta(days=5)))
    result=life.consume_fefo(BatchConsume(sku='milk',quantity=2,expected_version=2,idempotency_key='fresh-consume'))
    assert len(result['allocations'])==1
    assert result['allocations'][0]['quantity']==2
    batches=life.batches('milk')
    assert batches[0]['remaining_quantity']==2
    assert batches[1]['remaining_quantity']==1

def test_reminder_can_be_resolved(tmp_path):
    inv,dec,life=setup(tmp_path)
    today=dt.date(2026,11,29)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=2,expected_version=0,idempotency_key='soon',expires_at=today+dt.timedelta(days=1)))
    result=life.generate_reminders(7,today)
    rid=result['created'][0]['id']
    assert life.resolve_reminder(rid,'DONE')['changed'] is True
    assert life.resolve_reminder(rid,'DISMISSED')['status']=='DONE'

def test_expiry_reminder_auto_resolves_when_batch_is_consumed(tmp_path):
    inv,dec,life=setup(tmp_path)
    expiry=dt.date.today()+dt.timedelta(days=2)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=1,expected_version=0,idempotency_key='remind-consume',expires_at=expiry))
    created=life.generate_reminders(7)
    reminder_id=created['created'][0]['id']
    life.consume_fefo(BatchConsume(sku='milk',quantity=1,expected_version=1,idempotency_key='consume-reminder-batch'))
    refreshed=life.generate_reminders(7)
    assert refreshed['open_reminders']==[]
    with inv.connect() as c:
        status=c.execute('SELECT status FROM reminders WHERE id=?',(reminder_id,)).fetchone()['status']
    assert status=='AUTO_RESOLVED'

def test_batch_reconciliation_assigns_existing_ledger_without_changing_it(tmp_path):
    inv,dec,life=setup(tmp_path)
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=5,expected_version=0,idempotency_key='unbatched'))
    result=life.reconcile_batches(BatchReconcile(sku='milk',expected_version=1,allocations=[
        {'quantity':2,'expires_at':'2026-12-05'},{'quantity':3,'expires_at':'2026-12-20'}]))
    assert result['ledger_changed'] is False
    assert inv.get('milk')['ledger_quantity']==5
    assert sum(x['remaining_quantity'] for x in life.batches('milk'))==5
    assert all(x['source']=='RECONCILIATION' for x in life.batches('milk'))

def test_batch_reconciliation_requires_exact_ledger_total(tmp_path):
    inv,dec,life=setup(tmp_path)
    inv.append(__import__('homestock.inventory',fromlist=['InventoryEvent']).InventoryEvent(sku='milk',kind='PURCHASE',quantity=5,expected_version=0,idempotency_key='unbatched2'))
    with pytest.raises(Conflict):
        life.reconcile_batches(BatchReconcile(sku='milk',expected_version=1,allocations=[{'quantity':4}]))
    assert life.batches('milk')==[]

def test_batch_reconciliation_accepts_empty_allocation_for_zero_ledger(tmp_path):
    inv,dec,life=setup(tmp_path)
    result=life.reconcile_batches(BatchReconcile(sku='milk',expected_version=0,allocations=[]))
    assert result['allocated_quantity']==0
    assert inv.get('milk')['ledger_quantity']==0

def test_stocktake_atomically_corrects_ledger_and_replaces_batches(tmp_path):
    inv,dec,life=setup(tmp_path)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=5,expected_version=0,idempotency_key='before-count',expires_at=dt.date.today()+dt.timedelta(days=30)))
    req=InventoryStocktake(sku='milk',counted_quantity=3,expected_version=1,idempotency_key='count-one',allocations=[
        {'quantity':1,'expires_at':dt.date.today()+dt.timedelta(days=2)},
        {'quantity':2,'expires_at':dt.date.today()+dt.timedelta(days=10)}])
    first=life.stocktake(req); repeated=life.stocktake(req)
    assert first['ledger_changed'] and first['inventory']['ledger_quantity']==3
    assert repeated['duplicate'] is True
    assert sum(b['remaining_quantity'] for b in life.batches('milk'))==3
    assert sum(b['remaining_quantity'] for b in life.batches('milk') if b['source']=='PURCHASE')==0

def test_stocktake_rolls_back_if_allocations_do_not_match_count(tmp_path):
    inv,dec,life=setup(tmp_path)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=4,expected_version=0,idempotency_key='stocktake-rollback'))
    with pytest.raises(Exception):
        InventoryStocktake(sku='milk',counted_quantity=3,expected_version=1,idempotency_key='wrong-total',allocations=[{'quantity':2}])
    assert inv.get('milk')['ledger_quantity']==4
    assert sum(b['remaining_quantity'] for b in life.batches('milk'))==4

def test_stocktake_rejects_idempotency_key_owned_by_other_command(tmp_path):
    inv,dec,life=setup(tmp_path)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=4,expected_version=0,idempotency_key='shared-key'))
    with pytest.raises(Conflict,match='already belongs'):
        life.stocktake(InventoryStocktake(sku='milk',counted_quantity=2,expected_version=1,idempotency_key='shared-key',allocations=[{'quantity':2}]))
    assert inv.get('milk')['ledger_quantity']==4
    assert sum(b['remaining_quantity'] for b in life.batches('milk'))==4

def test_generic_events_cannot_bypass_batch_lifecycle_commands(tmp_path):
    with TestClient(create_app(tmp_path/'guarded-events.db')) as c:
        c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':3})
        c.post('/api/v1/inventory/batches',json={'sku':'milk','quantity':3,'expected_version':0,'idempotency_key':'guarded-batch'})
        for kind in ['PURCHASE','CONSUME','DISCARD','RECONCILE']:
            result=c.post('/api/v1/inventory/events',json={'sku':'milk','kind':kind,'quantity':1,'expected_version':1,'idempotency_key':'bypass-'+kind})
            assert result.status_code==409
        assert c.get('/api/v1/inventory/milk').json()['ledger_quantity']==3
        assert sum(b['remaining_quantity'] for b in c.get('/api/v1/inventory/batches?sku=milk').json())==3

def test_fefo_consumption_idempotent(tmp_path):
    inv,dec,life=setup(tmp_path)
    life.purchase_batch(BatchPurchase(sku='milk',quantity=4,expected_version=0,idempotency_key='fefo-p'))
    req=BatchConsume(sku='milk',quantity=2,expected_version=1,idempotency_key='fefo-c')
    first=life.consume_fefo(req); second=life.consume_fefo(req)
    assert first['duplicate'] is False and second['duplicate'] is True
    assert inv.get('milk')['ledger_quantity']==2
    assert sum(x['remaining_quantity'] for x in life.batches('milk'))==2

def test_memory_rejects_timezone_naive_expiration(tmp_path):
    inv,dec,life=setup(tmp_path)
    with pytest.raises(Exception):
        MemoryInput(memory_key='x',memory_type='household_rule',value='x',confidence=.5,expires_at=dt.datetime(2026,12,1))

def test_lifecycle_api_routes_and_zero_day(tmp_path):
    with TestClient(create_app(tmp_path/'lifecycle-api.db')) as c:
        assert c.post('/api/v1/products',json={'sku':'milk','name':'牛奶','price_cents':500,'target_quantity':4}).status_code==200
        assert c.post('/api/v1/inventory/events',json={'sku':'milk','kind':'PURCHASE','quantity':5,'expected_version':0,'idempotency_key':'base'}).status_code==200
        r=c.post('/api/v1/inventory/batches/reconcile',json={'sku':'milk','expected_version':1,'allocations':[{'quantity':5,'expires_at':'2026-12-10'}]})
        assert r.status_code==200
        z=c.post('/api/v1/consumption/observations',json={'sku':'milk','quantity':0,'observed_on':'2026-11-29','expected_version':1,'idempotency_key':'zero-day'})
        assert z.status_code==200 and z.json()['inventory']['no_consumption_event'] is True
        assert c.get('/api/v1/inventory/batches?sku=milk').status_code==200
        reminders=c.post('/api/v1/reminders/refresh?within_days=30').json()
        assert reminders['created']
        rid=reminders['created'][0]['id']
        assert c.post(f'/api/v1/reminders/{rid}/resolve?status=DONE').status_code==200
