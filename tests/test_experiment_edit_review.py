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


def test_new_sg_defaults_to_smoothing_but_partial_edits_preserve_derivative(training):
    from spectrumagent.experiments.csv_training import split_csv
    app, owner, base = training
    split_csv(base, app.state.experiments.paths, owner, test_fraction=1/3, seed=0)
    patch = combined(base._read(owner)['revision'])
    del patch['preprocessing_edits'][0]['step']['derivative']
    events = run(app, owner, '1000到1600每5nm，SG平滑窗口5二阶，再SNV', ScriptedModel(tool(edits.UPDATE, patch)))
    assert steps(events).count(edits.UPDATE) == 1
    ready = base._read(owner)
    sg, snv = ready['document']['preprocessing']
    assert sg['derivative'] == 0 and ready['review_turn']
    for message, fields in [('第一步改成一阶导', dict(derivative=1)), ('窗口改为7', dict(window=7))]:
        edit = dict(action='update', index=1, step=dict(op='savgol', **fields))
        update = dict(expected_revision=ready['revision'], preprocessing_edit=edit)
        events = run(app, owner, message, ScriptedModel(tool(edits.UPDATE, update)))
        assert steps(events).count(edits.UPDATE) == 1
        ready = base._read(owner)
        sg.update(fields)
        assert ready['document']['preprocessing'] == [sg, snv]
    assert not base.tasks.latest(owner)


def test_nonuniform_sg_does_not_renumber_snv_and_range_keeps_current_grid(training):
    app, owner, base = training
    before = base._read(owner)
    patch = combined(before['revision'])
    initial = dict(expected_revision=before['revision'], preprocessing_edits=[
        dict(action='append', step=dict(op='savgol')), dict(action='append', step=dict(op='snv'))])
    first = ScriptedModel(tool(edits.UPDATE, initial), say('请补充网格间隔。'))
    events = run(app, owner, '添加SG平滑和SNV预处理', first)
    assert '"wavelength_uniform":false' in str(first.requests[0][0])
    assert events[-1][0] == 'done' and '非等距' in str(first.requests[-1][0])
    assert base._read(owner) == before and not reviews(app, owner)
    patch['axis'].update(start_nm=900.5, stop_nm=1695.5)  # Last aligned point below 1700.41 nm.
    events = run(app, owner, '波长间隔5nm，SG窗口5，阶数2', ScriptedModel(tool(edits.UPDATE, patch)))
    assert steps(events).count(edits.UPDATE) == 1
    middle = base._read(owner)
    assert [s['op'] for s in middle['document']['preprocessing']] == ['savgol', 'snv']

    def revise(messages):
        facts = next(json.loads(m['content']) for m in messages if m['role'] == 'system'
                     and '"current_grid"' in m['content'])
        draft = facts['experiment_draft']
        grid = draft['current_grid']
        assert grid['step_nm'] == 5 and grid['method'] == 'linear' and grid['start_nm'] == 900.5
        return tool(edits.UPDATE, dict(expected_revision=draft['revision'], axis=dict(grid, start_nm=1000, stop_nm=1600)))

    model = ScriptedModel(revise)
    events = run(app, owner, '范围改成1000到1600', model)
    assert steps(events).count(edits.UPDATE) == 1, events[-1]
    doc = base._read(owner)['document']
    assert doc['wavelengths_nm'] == list(range(1000, 1601, 5))
    assert doc['preprocessing'] == middle['document']['preprocessing']
    assert not base.tasks.latest(owner)


@pytest.mark.parametrize('choice', ['grid', 'crop', 'other'])
def test_reconsider_off_grid_crop_without_replaying_or_changing_other_parameters(training, choice):
    app, owner, base = training
    initial = combined(base._read(owner)['revision'])
    initial['axis'].update(start_nm=900.5, stop_nm=1695.5)
    run(app, owner, '设置网格并添加SG和SNV', ScriptedModel(tool(edits.UPDATE, initial)))
    before = base._read(owner)
    proposal = dict(expected_revision=before['revision'], axis=dict(kind='crop', start_nm=1000, stop_nm=1600))
    selected = dict(proposal, axis=combined(before['revision'])['axis'])
    if choice == 'other':
        selected['name'] = '不应改名'
    model = ScriptedModel(tool(edits.UPDATE, proposal), tool(edits.UPDATE, proposal if choice == 'crop' else selected))
    text = '仅筛选已有波段1000到1600，不插值' if choice == 'crop' else '范围改成1000到1600'
    events = run(app, owner, text, model)
    assert len(model.requests) == (2 if choice == 'other' else 3) and '1000.5–1595.5' in str(model.requests[1][0])
    after = base._read(owner)
    if choice == 'other':
        assert before == after and not steps(events)
        return
    expected = np.arange(1000.5, 1600, 5).tolist() if choice == 'crop' else list(range(1000, 1601, 5))
    assert steps(events).count(edits.UPDATE) == 1 and after['revision'] == before['revision'] + 1
    assert after['document']['wavelengths_nm'] == expected
    assert before['document']['preprocessing'] == after['document']['preprocessing']


def test_query_cannot_authorize_a_followup_cancellation(training):
    app, owner, base = training
    before = base._read(owner)
    model = ScriptedModel(tool('experiments.draft_get', {}), tool('experiments.draft_cancel', {}))
    events = run(app, owner, '给我看看目前的训练草稿', model)
    assert steps(events) == ['experiments.draft_get'] and base._read(owner) == before
    assert all(t['function']['name'] != 'experiments.draft_cancel' for t in model.requests[1][1])


def test_batch_correction_keeps_local_error_details_off_the_wire(training, monkeypatch):
    from spectrumagent.data import DataError
    from spectrumagent.data.error_catalog import REASON_DIAGNOSTICS

    app, owner, base = training
    before = base._read(owner)
    secret = '私有样品批号甲乙丙'

    def reject(*args, **kwargs):
        raise DataError('INVALID_SPLIT', secret, reason_code='group_fraction_needs_two_groups')

    monkeypatch.setattr(base, 'update', reject)
    batch = tool(edits.UPDATE, dict(expected_revision=before['revision'], name='预览稿'))
    batch.tool_calls.extend(tool(edits.UPDATE, combined(before['revision'])).tool_calls)
    model = ScriptedModel(batch, say('请核对分组。'))
    run(app, owner, '修改方案名称并设置等间隔波长和预处理', model)
    assert len(model.requests) == 2
    wire = json.dumps(model.requests[1], ensure_ascii=False)
    assert '按逐项回执继续' in wire
    assert secret not in wire
    assert REASON_DIAGNOSTICS['group_fraction_needs_two_groups'].reason in wire
    assert base._read(owner) == before


def test_mixed_operator_and_draft_queries_then_edit(training):
    app, owner, base = training
    query = tool('experiments.draft_get', {})
    query.tool_calls.extend(tool('preprocess.operators', {}).tool_calls)
    model = ScriptedModel(query, tool(edits.UPDATE, combined(base._read(owner)['revision'])))
    events = run(app, owner, '先查草稿和支持的算子，再调整网格和SG、SNV', model)
    assert steps(events)[:3] == ['experiments.draft_get', 'preprocess.operators', edits.UPDATE], events
    schema = next(t['function'] for t in model.requests[0][1] if t['function']['name'] == 'experiments.draft_get')
    assert schema['parameters'] == {'type':'object', 'properties':{}, 'additionalProperties':False}
    assert 'experiments.pipeline' in str(model.requests[1][0])
    assert base._read(owner)['document']['wavelengths_nm'] == list(range(1000, 1601, 5))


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
    assert len(model.requests) == 2 and not reviews(app, owner)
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
    # Only an explicit no-test decision supplies the formal fitting configuration.
    run(app, owner, '不设测试集，只配方案。', ScriptedModel(tool(edits.UPDATE, {
        'expected_revision': after['revision'], 'test_usage': 'none'})))
    config = base._config(base._read(owner))
    assert config.test_usage == 'none' and list(config.wavelengths_nm) == list(range(1000, 1601, 5))
    sg, snv = config.preprocessing
    assert (sg.window, sg.polyorder, sg.derivative, sg.delta_nm, snv.op) == (5, 2, 0, 5, 'snv')
    assert not base.tasks.latest(owner)


def test_interrupt_before_grid_parameters_are_complete(training):
    app, owner, base = training
    before = base._read(owner)
    goal = '给训练加 SG 平滑和 SNV，窗口 9，阶数 2。'
    run(app, owner, goal, ScriptedModel(say('还需要等距网格范围和间隔。')))
    detour = run(app, owner, '先等等，看看我现在的方案。', ScriptedModel(
        tool('experiments.draft_get', {}), say('当前还没有预处理。')))
    assert 'experiments.draft_get' in steps(detour) and base._read(owner) == before
    change = '继续刚才的事，窗口改 5，网格 1000 到 1600 nm，步长 5。'

    def resume(messages):
        turns = [m['content'] for m in messages if m['role'] == 'user']
        assert goal in turns and turns[-1] == change
        return tool(edits.UPDATE, combined(before['revision']))

    result = run(app, owner, change, ScriptedModel(resume))
    assert steps(result).count(edits.UPDATE) == 1
    saved = base._read(owner)
    assert saved['revision'] == before['revision'] + 1 and not base.tasks.latest(owner)
    sg, snv = saved['document']['preprocessing']
    assert (sg['window'], sg['polyorder'], snv['op']) == (5, 2, 'snv')


@pytest.mark.parametrize('answer', [FAKE, '拟修改训练草稿。请回复“确认”。'])
def test_edit_phrase_goes_to_model_and_only_structured_call_saves_once(training, answer):
    app, owner, base = training
    before = base._read(owner)
    first = '加 SG 平滑，窗口 5 阶数 2，然后 SNV。'
    run(app, owner, first, ScriptedModel(say('请指定等距网格。')))
    initial = ScriptedModel(say(answer))
    discussion = run(app, owner, RANGE, initial)
    assert len(initial.requests) == 1 and not steps(discussion)
    assert base._read(owner) == before and not reviews(app, owner)
    model = ScriptedModel(tool(edits.UPDATE, combined(before['revision'])))
    events = run(app, owner, CONFIRM, model)
    assert len(model.requests) == 2 and not reviews(app, owner), events
    messages, offered = model.requests[0]
    assert {edits.UPDATE, 'experiments.draft_get'} <= {t['function']['name'] for t in offered}
    assert [m['content'] for m in messages if m['role'] == 'user'][-3:] == [first, RANGE, CONFIRM]
    assert steps(events).count(edits.UPDATE) == 1 and 'experiments.draft_presentation' in steps(events)
    after = base._read(owner)
    assert after['revision'] == before['revision'] + 1
    assert after['document']['wavelengths_nm'] == list(range(1000, 1601, 5))
    assert [p['op'] for p in after['document']['preprocessing']] == ['savgol', 'snv']
    assert not steps(run(app, owner, CONFIRM, ScriptedModel()))
    assert base._read(owner) == after and not base.tasks.latest(owner)


def test_read_then_text_recovery_keeps_original_revision_and_saves_once(training):
    app, owner, base = training
    before = base._read(owner)
    model = ScriptedModel(tool('experiments.draft_get', {}), say(FAKE),
                          tool(edits.UPDATE, combined(before['revision'])))
    events = run(app, owner, '先查看草稿，再加 SG 平滑 5/2 和 SNV，' + RANGE, model)
    assert steps(events) == ['experiments.draft_get'] and len(model.requests) == 2
    assert base._read(owner) == before
    events = run(app, owner, CONFIRM, model)
    assert steps(events).count(edits.UPDATE) == 1 and len(model.requests) == 4, events
    assert not reviews(app, owner) and 'experiments.draft_presentation' in steps(events)
    assert not steps(run(app, owner, CONFIRM, ScriptedModel()))
    assert base._read(owner)['revision'] == before['revision'] + 1


def test_recovered_edit_cannot_override_a_newer_revision(training):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base = training
    revision = base._read(owner)['revision']
    def concurrent(messages):
        base.update(owner, DraftUpdate(expected_revision=revision, name='手动编辑后的方案'))
        return tool(edits.UPDATE, combined(revision))
    run(app, owner, RANGE, ScriptedModel(say(FAKE)))
    events = run(app, owner, CONFIRM, ScriptedModel(concurrent))
    current = base._read(owner)
    assert current['revision'] == revision + 1 and current['document']['name'] == '手动编辑后的方案'
    assert not steps(events) and not reviews(app, owner)
    assert not steps(run(app, owner, CONFIRM, ScriptedModel()))
    assert base._read(owner) == current


@pytest.mark.parametrize('mode', ['text', 'wrong_tool', 'mixed', 'invalid'])
def test_recovery_never_authorizes_unrelated_or_invalid_calls(training, mode):
    app, owner, base = training
    before = base._read(owner)
    patch = combined(before['revision'])
    if mode == 'invalid':
        patch['axis']['start_nm'] = 800
    update = tool(edits.UPDATE, patch)
    cancel = tool('experiments.draft_cancel', {})
    if mode == 'mixed':
        update.tool_calls.extend(cancel.tool_calls)
    retry = {'text': say(FAKE), 'wrong_tool': cancel}.get(mode, update)
    model = ScriptedModel(say(FAKE), retry)
    events = run(app, owner, RANGE, model)
    assert len(model.requests) == 1 and not reviews(app, owner) and not steps(events)
    assert base._read(owner) == before
    followup = run(app, owner, CONFIRM, model)
    assert not set(steps(followup)) & {edits.UPDATE, 'experiments.draft_cancel'}
    assert not base.tasks.latest(owner)
    assert base._read(owner) == before


def test_revision_correction_never_rebases_over_a_concurrent_edit(training):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base = training
    revision = base._read(owner)['revision']
    current = []

    def retry(messages):
        base.update(owner, DraftUpdate(expected_revision=revision, name='手动修改'))
        current.append(base._read(owner))
        return tool(edits.UPDATE, combined(revision))

    model = ScriptedModel(tool(edits.UPDATE, combined(revision + 2)), retry)
    events = run(app, owner, RANGE, model)
    assert len(model.requests) == 2 and not steps(events) and not reviews(app, owner)
    assert base._read(owner) == current[0] and current[0]['document']['name'] == '手动修改'


def test_revision_correction_cannot_change_patch(training):
    app, owner, base = training
    before = base._read(owner)
    original = combined(before['revision'] + 1)
    changed = combined(before['revision'])
    changed['name'] = '不允许顺带改名'
    model = ScriptedModel(tool(edits.UPDATE, original), tool(edits.UPDATE, changed))
    events = run(app, owner, RANGE, model)
    assert len(model.requests) == 2 and events[-1][0] == 'clarify'
    assert base._read(owner) == before and not reviews(app, owner)


@pytest.mark.parametrize('failure', ['empty', 'stale', 'multiple'])
def test_invalid_call_cannot_write_or_create_a_receipt(training, failure):
    app, owner, base = training
    before = base._read(owner)
    rev = before['revision']
    call = tool(edits.UPDATE, {'expected_revision': rev} if failure == 'empty'
                else combined(rev - 1 if failure == 'stale' else rev))
    if failure == 'multiple':
        call.tool_calls.extend(tool('experiments.draft_cancel', {}).tool_calls)
    events = run(app, owner, RANGE, ScriptedModel(call, say('版本有变化，请核对。')))
    if failure == 'stale':
        receipt = next(d['result_summary'] for k,d in events if k=='step')
        assert not receipt['retryable'] and receipt['latest_revision'] == rev
        assert json.loads(receipt['model']) == before['document']['model']
    elif failure == 'multiple':
        # A mixed cancellation violates the protocol before validating any edit.
        assert events[-1][0] == 'error' and events[-1][1]['code'] == 'EXPERIMENT_TOOL_PROTOCOL', events
    else:
        assert events[-1][0] == 'clarify', events
    assert not steps(events) and not reviews(app, owner), events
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
    model = ScriptedModel(tool(edits.UPDATE, patch), say('请核对参数。'))
    events = run(app, owner, RANGE, model)
    assert events[-1][0] == 'done' and message in str(model.requests[-1][0]), events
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


def test_csv_crop_widen_grid_and_undo_restore_verified_spectra(training):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base = training
    first = base._read(owner)
    def edit(**fields):
        return base.update(owner, DraftUpdate(expected_revision=base._read(owner)['revision'], **fields))
    def spectra():
        from spectrumagent.experiments import managed
        config = base._config(base._read(owner), training_only=True)
        assert config.train.kind == 'managed_v1'
        return managed.resolve(base.service.paths, config.train, config.wavelengths_nm, config.classes).X.copy()
    original = spectra()
    edit(axis=dict(kind='crop', start_nm=1100, stop_nm=1500))
    narrow = base._read(owner)
    assert narrow['document']['wavelengths_nm'] == [1100,1200,1300,1400,1500]
    narrow_values = spectra()
    edit(axis=dict(kind='crop', start_nm=950, stop_nm=1601))
    wide = base._read(owner)
    assert wide['document']['train']['binding'] == first['document']['train']['binding']
    np.testing.assert_array_equal(spectra(), original[:,1:-1])
    edit(undo=True)
    assert base._read(owner)['document'] == narrow['document']
    np.testing.assert_array_equal(spectra(), narrow_values)
    grid = dict(kind='grid',start_nm=1000,stop_nm=1600,step_nm=5)
    edit(axis=dict(grid, method='spline'),test_usage='none')
    trained = base._config(base._read(owner))
    assert list(trained.wavelengths_nm) == list(range(1000,1601,5)) and trained.resample_method == 'spline'
    assert edit(axis=grid)['draft_changed'] is False
    gridded = spectra()
    edit(axis=dict(kind='crop', start_nm=1100, stop_nm=1500))
    edit(axis=dict(kind='crop', start_nm=1020, stop_nm=1590))
    np.testing.assert_array_equal(spectra(), gridded[:,4:-2])
    edit(axis=dict(grid, start_nm=1050))
    assert base._config(base._read(owner)).resample_method == 'spline'


def test_csv_undo_rejects_corrupt_previous_snapshot(training, tmp_path):
    from backend.database import connect_database
    from spectrumagent.experiments import managed
    from spectrumagent.sample_set import SnapshotStore
    from spectrumagent.data import DataError
    from spectrumagent.agent.tools.experiments import DraftUpdate
    _, owner, base = training
    original = base._read(owner)
    base.update(owner, DraftUpdate(expected_revision=original['revision'],
                                   axis=dict(kind='crop', start_nm=1100, stop_nm=1500)))
    current = base._read(owner)
    binding = original['document']['train']['binding']
    assert binding == current['document']['train']['binding']
    with connect_database(base.database) as db:
        _, receipt, _ = managed.registered(db, binding, current['revision'])
    previous = SnapshotStore(base.service.paths)._folder(receipt.identity) / 'samples.npz'
    assert previous.resolve().is_relative_to(tmp_path.resolve())
    with previous.open('r+b') as stream:
        stream.write(b'broken')
    with pytest.raises(DataError) as failure:
        base.update(owner, DraftUpdate(expected_revision=current['revision'], undo=True))
    assert failure.value.code == 'CSV_SNAPSHOT_CHANGED'
    assert base._read(owner) == current


def test_wire_schema_and_legacy_input_share_one_edit_list(training):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base = training
    revision = base._read(owner)['revision']
    step = dict(action='append', step=dict(op='snv'))
    legacy = DraftUpdate(expected_revision=revision, preprocessing_edit=step)
    canonical = DraftUpdate(expected_revision=revision, preprocessing_edits=[step])
    assert legacy.model_dump(exclude_unset=True) == canonical.model_dump(exclude_unset=True) == dict(
        expected_revision=revision, preprocessing_edits=[dict(action='append', step=dict(op='snv', ddof=1))])
    model = ScriptedModel(tool(edits.UPDATE, dict(legacy.model_dump(exclude_unset=True), test_usage='none')))
    events = run(app, owner, '加入 SNV，不设测试。', model)
    assert steps(events).count(edits.UPDATE) == 1
    messages, tools = model.requests[0]
    schema = next(t['function']['parameters'] for t in tools if t['function']['name'] == edits.UPDATE)
    assert not schema.get('required') and 'expected_revision' in schema['properties']
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        DraftUpdate(preprocessing=['snv'])
    properties = schema['properties']
    assert {'preprocessing', 'preprocessing_edits', 'replace_preprocessing', 'undo'} <= properties.keys()
    assert not {'preprocessing_edit', 'test_numbers', 'inference_numbers', 'train', 'test'} & properties.keys()
    assert 'preprocessing_edit ' not in str(messages)
    current = base._read(owner)
    assert current['document']['preprocessing'] == [dict(op='snv', ddof=1)]
    assert base._config(current).preprocessing[0].ddof == 1
