"""Optional local probe. Explicitly run with pytest and tiktoken 0.14.0.
Uses synthetic workspaces, no provider or production data. See the roadmap.
"""
from collections import Counter
import json
from pathlib import Path

import pytest

from test_single_loop_agent import (
    Model, imported, machine_for, names, owner, say, single_app, tool, workspace,
)
from spectrumagent.agent.annotation_dialogue import route
from spectrumagent.agent.llm import _hide_user_paths, _redact_assistant_paths, _workflow_wire
from spectrumagent.agent.skill import FLOW_POLICY
from spectrumagent.agent.tool_catalog import KIT_MEMBERS
from spectrumagent.agent.tool_policy import CORE_TOOLS, FOCUSED_CORE, HIDDEN_NAMES, V2_POLICIES
from spectrumagent.agent.workflow_messages import CORE_PROMPT

codec = pytest.importorskip('tiktoken').get_encoding('o200k_base')


def tokens(text):
    return len(codec.encode_ordinary(text))


def wire(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def measure(messages, tools):
    rows, schemas, _ = _workflow_wire(_redact_assistant_paths(_hide_user_paths(messages)), tools)
    total = tokens(wire(dict(messages=rows, tools=schemas)))
    parts = Counter(schemas=tokens(wire(schemas)))
    current = max(i for i, row in enumerate(rows) if row['role'] == 'user')
    for i, row in enumerate(rows):
        role = row['role']
        text = row.get('content') or ''
        if role == 'system':
            if text == CORE_PROMPT:
                key = 'core'
            elif text.startswith(('{', '[')):
                key = 'facts'
            elif '标注摘要（仅数据）' in text:
                text, facts = text.split('标注摘要（仅数据）', 1)
                parts['facts'] += tokens(facts)
                key = 'extra'
            else:
                key = 'extra'
        elif role == 'tool':
            key = 'results'
        elif i == current:
            key = 'user'
        elif row.get('tool_calls'):
            key, text = 'calls', wire(row['tool_calls'])
        else:
            key = 'history'
        parts[key] += tokens(text)
    parts['frame'] = total - sum(parts.values())
    return dict(parts, total=total, visible=sorted(names(tools)))


def test_probe(single_app, tmp_path):
    app = single_app
    data = dict(policy=sorted(V2_POLICIES), hidden=sorted(HIDDEN_NAMES), core=sorted(CORE_TOOLS),
                focused=sorted(FOCUSED_CORE), core_chars=len(CORE_PROMPT), flow_chars=len(FLOW_POLICY),
                kits={k: dict(all=sorted(p.name for p in V2_POLICIES.values() if k in p.kits),
                              visible=sorted(tools)) for k, tools in KIT_MEMBERS.items()})

    def probe(sid, title, text, *replies):
        model = Model(*replies)
        machine = machine_for(app, sid, model)
        events = list(machine.message(content=text))
        data[title] = [measure(*request) for request in model.requests]
        print(title, [(k, p.get('tool'), p.get('status'), p.get('result_summary', {}).get('error'))
                      for k, p in events], [(len(v['visible']), v['total']) for v in data[title]])

    sid = owner(app)
    machine = machine_for(app, sid, Model())
    for work in (False, True):
        machine.tools.work = work
        data['work' if work else 'global'] = sorted(names(machine.tools.snapshot()))
    probe(sid, 'cold', '你好', say('你好'))
    probe(sid, 'query', '看看有哪些数据', tool('datasets.list', {}), say('已检查'))
    sid, base, _ = imported(app, tmp_path, count=6)
    app.state.agent_sessions.activate(sid)
    text = '将第2张设为测试，其余用于训练'
    assert route(machine_for(app, sid, Model()), text) is None
    before = base._read(sid)['revision']

    def candidate(messages, tools):
        if 'references.plan' in names(tools):
            return tool('references.plan', dict(purpose='test'))
        return tool('experiments.workspace_split', dict(test_numbers=[2]))

    probe(sid, 'split', text, candidate)
    print('revision delta', base._read(sid)['revision'] - before)
    probe(sid, 'correct', text, tool('experiments.workspace_split', dict(test_numbers=[2])))
    probe(sid, 'annotation', '帮我看看标注情况', say('请说明范围'))
    Path('.runtime').mkdir(exist_ok=True)
    Path('.runtime/agent-route-probe.json').write_text(json.dumps(data, indent=2), encoding='utf8')
