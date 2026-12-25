"""Run only deterministic local workflows. Write numeric summaries, never model payloads."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src-python')]

from spectrumagent.agent import request_cost, route_trace
from spectrumagent.agent.state import StateMachine


class Benchmark:
    def __init__(self):
        self.tasks = []

    @pytest.fixture(autouse=True)
    def record(self, monkeypatch):
        record = Counter()
        parts = Counter()
        rules = Counter()
        payloads = set()
        execute = StateMachine._execute

        def dispatch(machine, *args, **kwargs):
            record['executed_tools'] += 1
            step, error = execute(machine, *args, **kwargs)
            record['tool_errors'] += int(error is not None)
            return step, error
        seen = set()
        original = route_trace.context
        selected = route_trace.selected

        def measure(request, tools):
            values = request_cost.inputs(request, tools, previous=payloads)
            parts.update(values.pop('parts'))
            rules.update(values.pop('rules_by_block'))
            record.update(values)
            record['model_calls'] += 1
            original(request, tools)

        def output(reply, tools):
            record.update(request_cost.outputs(reply))
            for call in reply.tool_calls:
                key = (call.name, json.dumps(json.loads(call.arguments_json), sort_keys=True))
                record['repeated_requests'] += int(key in seen)
                seen.add(key)
            selected(reply, tools)

        monkeypatch.setattr(route_trace, 'context', measure)
        monkeypatch.setattr(route_trace, 'selected', output)
        monkeypatch.setattr(StateMachine, '_execute', dispatch)
        self.current = dict(counts=record, parts=parts, rules_by_block=rules)
        yield
        seen.clear()
        payloads.clear()

    def pytest_runtest_logreport(self, report):
        if report.when == 'call':
            counts = self.current['counts']
            self.tasks.append(dict(**self.current, case=report.nodeid.split('::')[-1], passed=report.passed,
                                   total_estimate=counts['input_estimate'] + counts['output_estimate']))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    parser.add_argument('--basetemp', required=True)
    args = parser.parse_args()
    if Path(args.basetemp).exists():
        parser.error('choose a fresh temporary directory for this run')
    suite = Benchmark()
    cases = ['edit', 'read', 'catalog', 'mixed', 'invalid', 'text']
    status = pytest.main(['-q', '--tb=no', '-p', 'no:cacheprovider', '--basetemp', args.basetemp,
        *[f'tests/test_agent_csv_chain.py::test_prepare_and_configure_same_request[{case}]' for case in cases],
        'tests/test_agent_recovery_chain.py'], plugins=[suite])
    total = sum((r['counts'] for r in suite.tasks), Counter())
    summary = dict(local_estimates=True, tasks=len(suite.tasks), passed=sum(t['passed'] for t in suite.tasks),
                   average_input=total['input_estimate'] / max(total['model_calls'], 1),
                   totals=total, breakdown=suite.tasks)
    args.output.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return status


if __name__ == '__main__':
    raise SystemExit(main())

