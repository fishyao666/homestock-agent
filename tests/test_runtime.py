from agent_core.runtime import Runtime, Store, Tool
from agent_core.demo import make_runtime, InventoryArgs, inventory

def test_run(tmp_path):
    r=make_runtime(tmp_path/'db'); result=r.start('milk')
    assert result['status']=='DONE'
    assert result['history'][0]['result']['confirmed_quantity']==2
    assert len(r.store.traces(result['run_id']))==1

def test_approval(tmp_path):
    calls=[]
    def planner(s,t): return {'type':'final','answer':'done'} if s['history'] else {'type':'tool','name':'x','arguments':{'product':'milk'}}
    store=Store(tmp_path/'db'); tools=[Tool('x',InventoryArgs,lambda product:calls.append(product),True)]
    r=Runtime(store,tools,planner); a=r.start('test'); assert a['status']=='WAITING_APPROVAL' and not calls
    r=Runtime(store,tools,planner); b=r.advance(a['run_id'],True); assert b['status']=='DONE' and calls==['milk']
    r.advance(a['run_id'],True); assert calls==['milk']

def test_denial(tmp_path):
    r=Runtime(Store(tmp_path/'db'),[Tool('x',InventoryArgs,inventory,True)],lambda s,t:{'type':'tool','name':'x','arguments':{'product':'milk'}})
    a=r.start('x'); assert r.advance(a['run_id'],False)['status']=='DENIED'; assert not r.store.traces(a['run_id'])

def test_budget(tmp_path):
    r=Runtime(Store(tmp_path/'db'),[],lambda s,t:{'type':'tool','name':'unknown'},max_steps=2)
    assert r.start('x')['status']=='BUDGET_EXHAUSTED'

def test_validation(tmp_path):
    r=Runtime(Store(tmp_path/'db'),[Tool('x',InventoryArgs,inventory)],lambda s,t:{'type':'tool','name':'x','arguments':{}},max_steps=1)
    a=r.start('x'); assert a['history'][0]['error']=='invalid arguments'; assert not r.store.traces(a['run_id'])

def test_tool_domain_errors_are_actionable_but_unexpected_errors_are_hidden(tmp_path):
    def planner(state,tools):
        return {'type':'final','answer':'done'} if state['history'] else {'type':'tool','name':'x','arguments':{'product':'milk'}}
    r=Runtime(Store(tmp_path/'domain.db'),[Tool('x',InventoryArgs,lambda product:(_ for _ in ()).throw(ValueError('insufficient batch stock')))],planner)
    result=r.start('consume milk')
    assert result['history'][0]['error']=='insufficient batch stock'
    r=Runtime(Store(tmp_path/'unexpected.db'),[Tool('x',InventoryArgs,lambda product:(_ for _ in ()).throw(RuntimeError('secret internals')))],planner)
    result=r.start('consume milk')
    assert result['history'][0]['error']=='tool execution failed'
    assert 'secret internals' not in str(result)
