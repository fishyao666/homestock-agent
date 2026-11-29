import json, concurrent.futures
import httpx, pytest
from fastapi.testclient import TestClient
from homestock.inventory import Inventory, InventoryEvent, Conflict
from homestock.api import create_app
from agent_core.llm import ChatPlanner

def event(key='a',kind='PURCHASE',quantity=6,version=0):
    return InventoryEvent(sku='milk',kind=kind,quantity=quantity,expected_version=version,idempotency_key=key)

def test_replay(tmp_path):
    i=Inventory(tmp_path/'db'); i.append(event()); i.append(event('b','CONSUME',2,1)); i.append(event('c','RECONCILE',1,2))
    assert i.get('milk')['ledger_quantity']==1
    assert sum(x['delta'] for x in i.history('milk'))==1
    assert i.get('milk')['physical_stock']=='UNKNOWN'

def test_idempotent(tmp_path):
    i=Inventory(tmp_path/'db'); i.append(event()); assert i.append(event())['duplicate']; assert len(i.history('milk'))==1
    with pytest.raises(Conflict): i.append(event(quantity=7))

def test_negative_and_stale(tmp_path):
    i=Inventory(tmp_path/'db'); i.append(event())
    with pytest.raises(Conflict): i.append(event('b','CONSUME',7,1))
    with pytest.raises(Conflict): i.append(event('c','CONSUME',1,0))
    assert i.get('milk')['ledger_quantity']==6

def test_concurrent(tmp_path):
    i=Inventory(tmp_path/'db'); i.append(event())
    def submit(key):
        try: i.append(event(key,'CONSUME',4,1)); return True
        except Conflict: return False
    with concurrent.futures.ThreadPoolExecutor(2) as pool: assert sum(pool.map(submit,['b','c']))==1
    assert i.get('milk')['ledger_quantity']==2

def test_native_tool_roundtrip(tmp_path):
    requests=[]
    def handler(req):
        body=json.loads(req.content); requests.append(body)
        if len(requests)==1: m={'tool_calls':[{'id':'call1','type':'function','function':{'name':'query_inventory','arguments':'{"sku":"milk"}'}}]}
        else:
            assert body['messages'][-1]['role']=='tool'
            assert json.loads(body['messages'][-1]['content'])['result']['ledger_quantity']==6
            m={'content':'账面6件，实际库存待确认'}
        return httpx.Response(200,json={'choices':[{'message':m}]})
    client=httpx.Client(transport=httpx.MockTransport(handler))
    p=ChatPlanner('https://example.test/v1','mock-model','mock-key',client)
    with TestClient(create_app(tmp_path/'db',p)) as c:
        assert c.post('/api/v1/inventory/events',json=event().model_dump()).status_code==200
        r=c.post('/api/v1/agent/runs',json={'query':'milk库存'}).json()
        assert r['status']=='DONE'; assert len(requests)==2
        assert c.get('/api/v1/agent/runs/'+r['run_id']+'/traces').json()[0]['name']=='query_inventory'

def test_invalid_model_args():
    def handler(req): return httpx.Response(200,json={'choices':[{'message':{'tool_calls':[{'function':{'name':'query_inventory','arguments':'[]'}}]}}]})
    p=ChatPlanner('https://example.test/v1','mock','key',httpx.Client(transport=httpx.MockTransport(handler)))
    assert p({'query':'x','history':[]},[])=={'type':'invalid'}
