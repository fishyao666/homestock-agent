"""LangGraph orchestration for the persisted Agent Core state machine."""
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .runtime import Runtime


class GraphState(TypedDict):
    run_id: str
    approval: bool | None
    result: dict


class GraphRuntime(Runtime):
    def __init__(self, store, tools, planner, max_steps=6):
        super().__init__(store, tools, planner, max_steps)
        graph = StateGraph(GraphState)
        graph.add_node('advance', self._step)
        graph.add_edge(START, 'advance')
        graph.add_conditional_edges('advance', self._route, {'advance': 'advance', 'done': END})
        self.graph = graph.compile()

    def _step(self, state: GraphState):
        result = super().advance(state['run_id'], state['approval'], single_step=True)
        return {'approval': None, 'result': result}

    @staticmethod
    def _route(state: GraphState):
        return 'advance' if state['result']['status'] == 'READY' else 'done'

    def advance(self, rid, approval=None):
        result = self.graph.invoke(
            {'run_id': rid, 'approval': approval, 'result': {}},
            {'recursion_limit': self.max_steps + 4},
        )
        return result['result']
