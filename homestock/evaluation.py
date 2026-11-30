"""Run offline HomeStock Agent regression cases against a synthetic inventory."""
import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient


@dataclass(frozen=True)
class Case:
    name: str
    query: str
    tool: str
    arguments: dict
    expected: dict


CASES = (
    Case('ledger', '查询 milk 的账面库存', 'query_inventory', {'sku': 'milk'},
         {'ledger_quantity': 2, 'physical_stock': 'UNKNOWN'}),
    Case('recent_count', '估计 milk 的实际库存', 'estimate_inventory', {'sku': 'milk'},
         {'status': 'RECENT_COUNT', 'estimated_quantity': 2, 'requires_confirmation': False}),
    Case('unknown_count', '估计 eggs 的实际库存', 'estimate_inventory', {'sku': 'eggs'},
         {'status': 'UNKNOWN', 'estimated_quantity': None, 'requires_confirmation': True}),
    Case('barcode', '匹配条码 036000291452', 'match_product', {'text': '036000291452'},
         {'exact_unique': 'milk', 'requires_confirmation': False, 'matched_by': 'barcode'}),
    Case('budget', '采购预算 500 分', 'plan_shopping', {'budget_cents': 500},
         {'total_cents': 500, 'covered_units': 2, 'requires_approval': True}),
    Case('zero_budget', '采购预算 0 分', 'plan_shopping', {'budget_cents': 0},
         {'total_cents': 0, 'covered_units': 0, 'requires_approval': True}),
    Case('forecast', '预测 milk 的消耗', 'forecast_consumption',
         {'sku': 'milk', 'lookback_days': 30, 'horizon_days': 7},
         {'status': 'INSUFFICIENT_DATA', 'forecast': []}),
    Case('memory', '查看 milk 的采购历史', 'query_purchase_memory',
         {'sku': 'milk', 'recent_days': 10}, {'purchase_days': 0, 'total_quantity': 0}),
    Case('alerts', '查看库存提醒范围 7 天', 'query_stock_alerts',
         {'warning_days': 7}, {'open_reminders': []}),
)


def scripted_planner(state, tools):
    if state['history']:
        return {'type': 'final', 'answer': 'Offline evaluation completed.'}

    query = state['query']
    for pattern, tool, field, convert, extra in (
        (r'查询 (\w+) 的账面库存', 'query_inventory', 'sku', str, {}),
        (r'估计 (\w+) 的实际库存', 'estimate_inventory', 'sku', str, {}),
        (r'匹配条码 (\d+)', 'match_product', 'text', str, {}),
        (r'采购预算 (\d+) 分', 'plan_shopping', 'budget_cents', int, {}),
        (r'预测 (\w+) 的消耗', 'forecast_consumption', 'sku', str,
         {'lookback_days': 30, 'horizon_days': 7}),
        (r'查看 (\w+) 的采购历史', 'query_purchase_memory', 'sku', str, {'recent_days': 10}),
        (r'查看库存提醒范围 (\d+) 天', 'query_stock_alerts', 'warning_days', int, {}),
    ):
        match = re.fullmatch(pattern, query)
        if match:
            return {'type': 'tool', 'name': tool,
                    'arguments': {field: convert(match[1]), **extra}}
    return {'type': 'final', 'answer': 'No evaluation pattern matched.'}


def inventory_only(state, tools):
    if state['history']:
        return {'type': 'final', 'answer': 'Offline baseline completed.'}
    match = re.search(r'\b[a-z]+\b', state['query'])
    return {'type': 'tool', 'name': 'query_inventory',
            'arguments': {'sku': match[0] if match else 'milk'}}


def seed(client):
    for product in (
        {'sku': 'milk', 'name': '牛奶250ml', 'barcode': '036000291452',
         'price_cents': 250, 'target_quantity': 5},
        {'sku': 'eggs', 'name': '鸡蛋', 'price_cents': 100, 'target_quantity': 6},
    ):
        client.post('/api/v1/products', json=product).raise_for_status()
    client.post('/api/v1/inventory/events', json={
        'sku': 'milk', 'kind': 'RECONCILE', 'quantity': 2,
        'expected_version': 0, 'idempotency_key': 'evaluation-count',
    }).raise_for_status()


def evaluate(client, *, include_answers=False):
    outcomes = []
    for case in CASES:
        response = client.post('/api/v1/agent/runs', json={'query': case.query})
        response.raise_for_status()
        run = response.json()
        trace = client.get(f"/api/v1/agent/runs/{run['run_id']}/traces")
        trace.raise_for_status()
        spans = trace.json()
        records = run['history']
        record = records[0] if len(records) == 1 else {}
        result = record.get('result', {})
        checks = {
            'completed': run['status'] == 'DONE',
            'tool': record.get('tool') == case.tool,
            'arguments': record.get('arguments') == case.arguments,
            'result': all(key in result and result[key] == value
                          for key, value in case.expected.items()),
            'trace': [(span['name'], span['status']) for span in spans] == [(case.tool, 'OK')],
        }
        outcome = {'case': case.name, 'passed': all(checks.values()), 'checks': checks}
        if include_answers:
            outcome['answer_for_manual_review'] = run.get('answer')
            outcome['observed_tools'] = [
                {'tool': item.get('tool'), 'arguments': item.get('arguments'), 'error': item.get('error')}
                for item in records
            ]
        outcomes.append(outcome)
    return {'passed': sum(case['passed'] for case in outcomes),
            'total': len(outcomes), 'cases': outcomes}


def run_suite(create_app, directory):
    reports = {}
    for name, planner in (('scripted', scripted_planner), ('inventory_only', inventory_only)):
        with TestClient(create_app(directory / f'{name}.db', planner, inspection_seconds=0)) as client:
            seed(client)
            reports[name] = evaluate(client)
            if client.get('/api/v1/inventory/milk').json()['version'] != 1:
                raise AssertionError('Evaluation changed seeded inventory')
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true',
                        help='Also submit synthetic queries to the configured chat model')
    options = parser.parse_args()
    with TemporaryDirectory(prefix='.homestock-eval-', dir=Path.cwd()) as temporary:
        directory = Path(temporary)
        from .api import create_app

        report = run_suite(create_app, directory)
        if options.live:
            from agent_core.llm import ChatPlanner

            try:
                planner = ChatPlanner.from_env()
            except KeyError:
                parser.error('--live requires LLM_BASE_URL, LLM_MODEL and LLM_API_KEY')
            with planner.client, TestClient(create_app(
                directory / 'live.db', planner, inspection_seconds=0,
            )) as client:
                seed(client)
                report['live'] = evaluate(client, include_answers=True)
    print(json.dumps(report, indent=2))
    required = ['scripted', 'live'] if options.live else ['scripted']
    return int(any(report[name]['passed'] != report[name]['total'] for name in required))


if __name__ == '__main__':
    raise SystemExit(main())
