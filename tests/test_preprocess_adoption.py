from uuid import uuid4

import pytest
from backend.database import connect_database

from spectrumagent.experiments.csv_training import prepare_from_csv
from test_csv_unified_workflow import application, csv_env, publish, workspace
from test_model_planning import ScriptedModel, enable_kit, run, steps, stream, tool, offered, end


def training(csv_env, tmp_path):
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, kind='classification', group='source')
    prepare_from_csv(base, worker.paths, owner, table, test_fraction=1/3, seed=0)
    args = dict(expected_revision=1, preprocessing=[
        dict(op='savgol', window=5, polyorder=2, derivative=0), dict(op='snv', ddof=1)])
    events = run(app, owner, 'SG 改成五点，二阶，后面的 SNV 留着', ScriptedModel(tool('experiments.draft_update', args)))
    assert 'experiments.draft_update' in steps(events), events
    record = base._read(owner)
    assert record['revision'] == 2 and not base.tasks.latest(owner)
    args = dict(source='training', mode='compare', plans=[dict(changes=[]),
        dict(changes=[dict(op='savgol', window=7, polyorder=3)])])
    model = ScriptedModel(enable_kit('preprocess_recipe'), tool('preprocess.preview', args))
    events = run(app, owner, '只试算原链和七点三阶，其他不动', model)
    assert base._read(owner) == record
    assert 'preprocess.preview' in steps(events), events
    group = next(v['result_summary']['preprocess_group'] for k,v in events
                 if k == 'step' and v['tool'] == 'preprocess.preview')
    return app, owner, base, record, group


def selection(group_id, **kwargs):
    return dict(source='training', group=group_id, revision=2, plan='B', scope='all') | kwargs


def test_partial(csv_env, tmp_path):
    app, owner, base, record, group = training(csv_env, tmp_path)
    args = selection(group, scope='fields', step=1, fields=['window'])
    model = ScriptedModel(tool('preprocess.adoption', args))
    body = dict(content='用 B 的窗口，阶数别动')
    request = str(uuid4())
    events = list(stream(app, owner, body, model, request))
    assert 'preprocess.adoption' in offered(model), events
    schema = next(t['function']['parameters'] for t in model.requests[0][1]
                  if t['function']['name'] == 'preprocess.adoption')
    assert schema['properties']['group']['enum'] == [group]
    assert schema['properties']['plan']['enum'] == ['A', 'B']
    assert 'output_name' not in schema['properties']
    assert steps(events) == ['preprocess.adoption'], events
    saved = base._read(owner)
    assert saved['revision'] == 3 and not saved['review_turn']
    record['document']['preprocessing'][0]['window'] = 7
    assert saved['document'] == record['document']
    assert '组合未单独试算' in events[-1][1]['content']
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
    replay = ScriptedModel()
    assert list(stream(app, owner, body, replay, request))[-1][1]['content'] == events[-1][1]['content']
    assert not replay.requests
    assert base._read(owner) == saved
    with connect_database(base.database) as db:
        trial, = (entry for entry in app.state.agent_sessions.preprocess_trials.entries.values()
                  if entry['group'] == group)
        assert db.execute('SELECT request_id,trial_request,source,target,revision,plan FROM preprocess_adoption'
                          ).fetchall() == [(request,trial['trial_request'],'training',owner,3,'B')]
    events = run(app,owner,'恢复上一版',ScriptedModel(tool('experiments.draft_update', dict(expected_revision=3,undo=True))))
    assert 'experiments.draft_update' in steps(events), events
    record['document']['preprocessing'][0]['window'] = 5
    assert base._read(owner)['document'] == record['document'] and base._read(owner)['revision'] == 4


@pytest.mark.parametrize('text', ['用 B', '套用第二种', '按刚才那一组来'])
def test_adopt_after_questions(csv_env, tmp_path, text):
    app, owner, base, record, group = training(csv_env, tmp_path)
    for question in ('好', '先不跑', '他说用 B，我还没决定', '别应用，讲讲区别'):
        model = ScriptedModel(end())
        run(app, owner, question, model)
        assert len(model.requests) == 1 and group in str(model.requests[0])
        assert base._read(owner) == record
    # A read with no new proposal must not supersede B, even when malformed.
    malformed = dict(source='training', mode='compare', show='summary')
    run(app, owner, '先看效果', ScriptedModel(tool('preprocess.preview', malformed)))
    assert base._read(owner) == record
    for mode in ('inspect', 'prepare'):
        args = dict(source='training', mode=mode, plan='B')
        events = run(app, owner, '先看 B 的效果', ScriptedModel(tool('preprocess.preview', args)))
        assert steps(events) == ['preprocess.preview'] and events[-1][1]['task_result'] == 'observed', events
        assert base._read(owner) == record
    events = run(app, owner, text, ScriptedModel(tool('preprocess.adoption', selection(group))))
    assert steps(events) == ['preprocess.adoption'], events
    doc = record['document']
    doc['preprocessing'][0].update(window=7, polyorder=3)
    assert base._read(owner)['document'] == doc
    assert not base.tasks.latest(owner) and not base.study.latest(owner)


def test_direct_edit_with_candidates_does_not_record_adoption(csv_env, tmp_path):
    app, owner, base, record, _ = training(csv_env, tmp_path)
    change = dict(action='update', index=1, step=dict(op='savgol', window=7))
    args = dict(expected_revision=2, preprocessing_edits=[change])
    model = ScriptedModel(tool('experiments.draft_update', args))
    events = run(app, owner, '直接把窗口改成七点，阶数不动', model)
    assert steps(events).count('experiments.draft_update') == 1 and 'preprocess.adoption' not in steps(events), events
    assert {'experiments.draft_update', 'preprocess.adoption'} <= offered(model)
    saved = base._read(owner)
    record['document']['preprocessing'][0]['window'] = 7
    assert saved['revision'] == 3 and saved['document'] == record['document']
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM preprocess_adoption').fetchone()


def test_invalid_and_no_change(csv_env, tmp_path):
    app, owner, base, record, group = training(csv_env, tmp_path)
    for overrides in [dict(group=str(uuid4())), dict(revision=1), dict(plan='C'), dict(source='table'),
                      dict(scope='fields', step=2, fields=['window']), dict(plan='A')]:
        model = ScriptedModel(tool('preprocess.adoption', selection(group, **overrides)))
        events = run(app, owner, '沿用试算', model)
        assert base._read(owner) == record
        if overrides == dict(plan='A'):
            assert steps(events) == ['preprocess.adoption'], events
            assert '未变' in events[-1][1]['content']
        else:
            assert not steps(events)
    entry = next(iter(app.state.agent_sessions.preprocess_trials.entries.values()))
    entry['expires'] = 0
    model = ScriptedModel(tool('preprocess.adoption', selection(group)), end())
    run(app, owner, '用 B', model)
    assert 'preprocess.adoption' not in offered(model)
    assert base._read(owner) == record
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM preprocess_adoption').fetchall()
    assert not base.tasks.latest(owner)


@pytest.mark.parametrize('source', ['image','table','occupied'])
def test_independent_draft(csv_env, tmp_path, source):
    app, worker, caller = csv_env
    if source == 'image':
        from test_workspace_training import imported
        owner, base, _ = imported(app, tmp_path, prepare_training=False)
        params = dict(scope='intake', image=1)
        op = 'sg_smooth'
    else:
        owner = caller.session_id
        base = app.state.agent_tools.experiment_dialogue
        publish(csv_env, tmp_path, group='source')
        if source == 'table':
            owner = app.state.agent_sessions.create()['id']
        params = dict(source='table', table=1)
        op = 'savgol'
    app.state.agent_sessions.activate(owner)
    trial = dict(mode='compare', plans=[dict(changes=[dict(op=op, window=5, polyorder=2)])], **params)
    model = ScriptedModel(enable_kit('preprocess_recipe'), tool('preprocess.preview', trial))
    events = run(app, owner, '只比较一下第一份数据', model)
    assert events[-1][1].get('task_result') == 'observed', events[-1]
    group = next(d['result_summary']['preprocess_group'] for k,d in events
                 if k=='step' and d['tool']=='preprocess.preview')
    if source == 'occupied':
        args = dict(source='table', group=group, plan='A', scope='all', revision=0, output_name='开发光谱')
        events = run(app, owner, '用第一种', ScriptedModel(tool('preprocess.adoption', args)))
        assert not steps(events)
        with connect_database(base.database) as db:
            assert not db.execute('SELECT 1 FROM preprocess_adoption').fetchone()
        return
    args = dict(source=source, group=group, plan='A', scope='all', revision=0)
    if source=='table':
        args['output_name'] = '开发光谱'
    events = run(app, owner, '照第一种设置，输出名开发光谱', ScriptedModel(tool('preprocess.adoption', args)))
    assert steps(events) == ['preprocess.adoption'], events
    with connect_database(base.database) as db:
        from spectrumagent.agent.preprocess_targets import current
        (project, target), = db.execute('SELECT project_id,target FROM preprocess_adoption '
                                        'WHERE session_id=? AND source=? AND revision=1', (owner, source))
        actual, revision, chain = current(db, owner, project, source)
        assert (actual, revision) == (target, 1)
        step, = chain
        assert step['op'] == op and step['params']['window'] == 5 and step['params']['polyorder'] == 2
        other = 'table' if source == 'image' else 'image'
        assert current(db, owner, project, other) is None
    assert not base._read(owner) and not base.tasks.latest(owner)


def test_adoption_disconnect(csv_env, tmp_path):
    app, owner, base, record, group = training(csv_env, tmp_path)
    request = str(uuid4())
    body = dict(content='用 B')
    model = ScriptedModel(tool('preprocess.adoption', selection(group)))
    events = stream(app, owner, body, model, request)
    assert next(v for k,v in events if k=='step')['tool']=='preprocess.adoption'
    events.close()
    saved = base._read(owner)
    assert saved['revision']==3 and not saved['review_turn']
    replay = ScriptedModel()
    received = list(stream(app, owner, body, replay, request))
    assert any(k=='step' and v['result_summary'].get('revision')==3 for k,v in received), received
    recovered = list(stream(app, owner, dict(recover_request_id=request), replay, str(uuid4())))
    assert any(k=='step' and v['result_summary'].get('adoption_plan')=='B'
               and v['result_summary'].get('revision')==3 for k,v in recovered), recovered
    assert not replay.requests and base._read(owner)==saved
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
    with connect_database(base.database) as db:
        assert db.execute('SELECT count(*) FROM preprocess_adoption').fetchone()==(1,)


@pytest.mark.parametrize('domains', [('sam',), ('band',), ('sam','band')])
def test_same_letter_is_not_approval(csv_env, tmp_path, domains):
    from time import monotonic
    from spectrumagent.agent import band_trials, band_snapshot
    app, owner, base, record, group = training(csv_env, tmp_path)
    service = app.state.agent_sessions
    epoch, expiry = service.annotation_epoch, monotonic()+120
    # Context fixture only. No synthetic authorization or execution references.
    if 'sam' in domains:
        service.sam_trials.groups['other'] = dict(owner=owner, epoch=epoch, current=True,
            expires=expiry, letters='AB', scope='session')
    if 'band' in domains:
        snapshot = dict(epoch=epoch, workspace=band_snapshot.digest(band_snapshot.binding_workspace({}, False)))
        service.band_trials.entries['other'] = band_trials.Entry(owner, expiry, 0, snapshot, {}, {}, {}, 'shown')
    model = ScriptedModel(end())
    events = run(app, owner, '好', model)
    assert len(model.requests)==1 and not steps(events), events
    messages = str(model.requests[0][0])
    assert 'displayed_trials' in messages and group in messages and all(d in messages for d in domains)
    assert base._read(owner)==record and not base.tasks.latest(owner) and not base.study.latest(owner)
    assert not service.preparation.read(None, owner=owner)


@pytest.mark.parametrize('change', ['source', 'project', 'revision'])
def test_recheck_during_model_request(csv_env, tmp_path, change):
    from spectrumagent.projects import Projects
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base, before, group = training(csv_env, tmp_path)
    desktop = Projects(base.database)
    original = desktop.list()['current_project_id']
    other = desktop.create('隔离项目')['id']
    attempted = []

    def race(messages):
        assert group in str(messages)
        attempted.append(change)
        if change == 'project':
            desktop.select(other)
        elif change == 'source':
            # This test owns the isolated CSV snapshot.
            path, = tmp_path.rglob('train.npz')
            with path.open('ab') as data:
                data.write(b'changed')
        else:
            base.update(owner, DraftUpdate(expected_revision=2, name='并发编辑'))
        return tool('preprocess.adoption', selection(group))

    try:
        events = run(app, owner, '采用第二个', ScriptedModel(race))
    finally:
        desktop.select(original)
    assert attempted==[change]
    assert not any(k=='step' and v['status']=='ok' for k,v in events)
    current = base._read(owner)
    if change == 'revision':
        assert current['revision']==3 and current['document']['name']=='并发编辑'
        assert current['document']['preprocessing']==before['document']['preprocessing']
    else:
        assert current==before
    with connect_database(base.database) as db:
        assert db.execute('SELECT count(*) FROM preprocess_adoption').fetchone()==(0,)
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
