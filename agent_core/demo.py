from pydantic import BaseModel, ConfigDict, Field
from .runtime import Runtime, Store, Tool

class InventoryArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    product: str=Field(min_length=1,max_length=100)

def inventory(product):
    return {'product':product,'confirmed_quantity':{'milk':2,'eggs':6}.get(product,0),'source':'demo fixture'}

def demo_planner(state, tools):
    if not state['history']:
        return {'type':'tool','name':'inventory','arguments':{'product':state['query']}}
    return {'type':'final','answer':str(state['history'][-1])}

def make_runtime(path='agent.db'):
    return Runtime(Store(path),[Tool('inventory',InventoryArgs,inventory)],demo_planner)

if __name__=='__main__':
    import sys, json
    r=make_runtime(); print(json.dumps(r.start(sys.argv[1] if len(sys.argv)>1 else 'milk'),ensure_ascii=False,indent=2))
