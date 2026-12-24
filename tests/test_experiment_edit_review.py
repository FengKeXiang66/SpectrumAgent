"""Live session journal, real project CSV and a scripted function-calling model."""
import json

import numpy as np
import pytest

from spectrumagent.agent import experiment_authorization as edits
from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.state import AgentStore
from spectrumagent.experiments.csv_training import prepare_from_csv
from test_csv_unified_workflow import application, csv_env, publish, workspace
from test_model_planning import ScriptedModel, run, steps, tool


CONFIRM = '确认修改训练草稿'
RANGE = '等间隔网格范围修改为：start=1000、stop=1600、step=5'
FAKE = '拟修改训练草稿，按 SG 平滑 → SNV 处理。确认无误请回复“**确认修改训练草稿**”。'


def say(text):
    return ChatResult(content=text, finish_reason='stop')


@pytest.fixture
def training(csv_env, tmp_path):
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    axis = np.array([900.5, 950., 1001., 1100., 1200., 1300., 1400., 1500., 1601., 1700.41])
    table = publish(csv_env, tmp_path, group='source', axis=axis)
    prepare_from_csv(base, worker.paths, owner, table)
    return app, owner, base


def combined(revision):
    return dict(expected_revision=revision, axis=dict(kind='grid', start_nm=1000, stop_nm=1600, step_nm=5),
                preprocessing_edits=[
                    dict(action='append', step=dict(op='savgol', window=5, polyorder=2, derivative=0)),
                    dict(action='append', step=dict(op='snv', ddof=1))])


def reviews(app, owner):
    store = AgentStore(app.state.experiments.paths.database)
    return [json.loads(s['arguments_json']) for s in store.steps(owner) if s['tool'] == edits.REVIEW]


def test_multiturn_grid_sg_snv_applies_directly_once(training):
    app, owner, base = training
    before = base._read(owner)
    first = '添加SG平滑和SNV预处理'
    second = '把波长轴设成等间隔网格（5nm）？SG 平滑的 window 和 polyorder 分别是5和2'
    for text, question in [(first, '请指定网格间隔、窗口和多项式阶数。'), (second, '网格起止波长是多少？')]:
        model = ScriptedModel(say(question))
        assert run(app, owner, text, model)[-1][1]['content'] == question
        assert len(model.requests) == 1 and not reviews(app, owner)
    patch = combined(before['revision'])
    model = ScriptedModel(tool(edits.UPDATE, patch))
    events = run(app, owner, RANGE, model)
    assert len(model.requests) == 1 and not reviews(app, owner)
    history = [m['content'] for m in model.requests[0][0] if m['role'] == 'user']
    assert history[-3:] == [first, second, RANGE]
    assert steps(events).count(edits.UPDATE) == 1, events
    assert 'experiments.draft_presentation' in steps(events) and CONFIRM not in str(events)
    after = base._read(owner)
    assert after['revision'] == before['revision'] + 1
    doc = after['document']
    assert doc['wavelengths_nm'] == list(range(1000, 1601, 5))
    sg, snv = doc['preprocessing']
    assert (sg['op'], sg['window'], sg['polyorder'], sg['derivative'], sg['delta_nm']) == ('savgol',5,2,0,5)
    assert snv == dict(op='snv', ddof=1)
    assert doc['model'] == before['document']['model'] and not doc.get('test')
    assert base.tasks.latest(owner) is None
    assert not steps(run(app, owner, CONFIRM, ScriptedModel()))
    assert base._read(owner) == after


@pytest.mark.parametrize('answer', [FAKE, '拟修改训练草稿。请回复“确认”。'])
def test_text_cannot_trigger_a_direct_write_or_invent_an_invitation(training, answer):
    app, owner, base = training
    before = base._read(owner)
    model = ScriptedModel(say(answer), tool(edits.UPDATE, combined(before['revision'])))
    events = run(app, owner, RANGE, model)
    assert len(model.requests) == 1 and not reviews(app, owner), events
    assert events[-1][0] == 'clarify' and CONFIRM not in str(events) and answer not in str(events)
    assert not steps(run(app, owner, CONFIRM, ScriptedModel()))
    assert base._read(owner) == before


@pytest.mark.parametrize('failure', ['empty', 'stale', 'multiple'])
def test_invalid_call_cannot_write_or_create_a_receipt(training, failure):
    app, owner, base = training
    before = base._read(owner)
    rev = before['revision']
    call = tool(edits.UPDATE, {'expected_revision': rev} if failure == 'empty'
                else combined(rev - 1 if failure == 'stale' else rev))
    if failure == 'multiple':
        call.tool_calls.extend(tool('experiments.draft_cancel', {}).tool_calls)
    events = run(app, owner, RANGE, ScriptedModel(call))
    assert events[-1][0] == 'clarify' and not steps(events) and not reviews(app, owner), events
    assert base._read(owner) == before


@pytest.mark.parametrize('field,value,message', [
    ('start_nm', 800, '禁止外推'),
    ('window', 6, '正奇数'),
    ('window', 151, '输入波段数'),
    ('delta_nm', 1, '等间隔波长轴'),
])
def test_grid_and_sg_are_checked_before_the_write(training, field, value, message):
    app, owner, base = training
    before = base._read(owner)
    patch = combined(before['revision'])
    target = patch['axis'] if field == 'start_nm' else patch['preprocessing_edits'][0]['step']
    target[field] = value
    events = run(app, owner, RANGE, ScriptedModel(tool(edits.UPDATE, patch)))
    assert events[-1][0] == 'clarify' and message in events[-1][1]['question'], events
    assert not reviews(app, owner) and base._read(owner) == before


def test_frozen_csv_failure_does_not_write_snv_alone(training, monkeypatch):
    from spectrumagent.experiments import csv_training
    app, owner, base = training
    before = base._read(owner)
    def unavailable(*args, **kwargs):
        raise OSError('source unavailable')
    monkeypatch.setattr(csv_training, 'apply_resample', unavailable)
    events = run(app, owner, RANGE, ScriptedModel(tool(edits.UPDATE, combined(before['revision']))))
    assert edits.UPDATE not in steps(events) and base._read(owner) == before, events


def test_read_and_advice_do_not_reintroduce_double_confirmation(training):
    app, owner, base = training
    before = base._read(owner)
    patch = dict(combined(before['revision']), advice=FAKE)
    model = ScriptedModel(tool('experiments.draft_get', {}), tool(edits.UPDATE, patch))
    events = run(app, owner, '先核对草稿，再按上述要求调整网格与预处理。', model)
    assert steps(events).count(edits.UPDATE) == 1 and not reviews(app, owner), events
    assert base._read(owner)['revision'] == before['revision'] + 1
    assert CONFIRM not in str(events) and FAKE not in str(events)


def test_only_the_model_projection_removes_legacy_invitations():
    original = [dict(role='user', content=RANGE), dict(role='assistant', content=FAKE)]
    projected = list(edits.history_for_model(original))
    assert projected[0] == original[0] and CONFIRM not in projected[1]['content']
    assert original[1]['content'] == FAKE
    assert edits.confirmation('确认') is None
