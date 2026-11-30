"""离线确定性演示运行时（同步）。

``make_runtime`` 返回 Stage-1 手写状态机 ``Runtime``，无需任何 LLM 密钥即可
确定性演示。带 OpenTelemetry 埋点的异步 LangGraph 运行时见 ``agent_core.graph``
（``build_runtime``），生产 API 使用该实现。
"""
from pydantic import BaseModel, ConfigDict, Field
from .runtime import Runtime, Store, Tool


class InventoryArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product: str = Field(min_length=1, max_length=100)


def inventory(product):
    return {'product': product,
            'confirmed_quantity': {'milk': 2, 'eggs': 6}.get(product, 0),
            'source': 'demo fixture'}


def demo_planner(state, tools):
    if not state['history']:
        return {'type': 'tool', 'name': 'inventory', 'arguments': {'product': state['query']}}
    return {'type': 'final', 'answer': str(state['history'][-1])}


def make_runtime(path='agent.db'):
    return Runtime(Store(path), [Tool('inventory', InventoryArgs, inventory,
                                      description="查询某商品的确认数量（离线演示数据）")],
                   demo_planner)


if __name__ == '__main__':
    import sys
    import json
    r = make_runtime()
    print(json.dumps(r.start(sys.argv[1] if len(sys.argv) > 1 else 'milk'),
                     ensure_ascii=False, indent=2))
