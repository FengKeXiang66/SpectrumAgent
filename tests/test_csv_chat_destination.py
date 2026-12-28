"""Project table destinations through the production request lease and tool loop."""
import json
from uuid import uuid4

import pytest

from backend.database import connect_database
from spectrumagent.agent.session_history import SessionHistory
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments.csv_training import prepare_from_csv
from test_csv_unified_workflow import application, csv_env, publish, workspace
from test_goal_orchestration import Model, say, tool
from test_model_planning import stream

PREPARE = 'experiments.csv_training_prepare'
UPDATE = 'experiments.draft_update'
LINK = 'experiments.csv_training_created'
CARD = 'experiments.draft_presentation'


def summaries(events, name):
    return [v['result_summary'] for k, v in events if k == 'step' and v['tool'] == name and v['status'] == 'ok']


def counts(base):
    with connect_database(base.database) as db:
        return tuple(db.execute('SELECT count(*) FROM ' + name).fetchone()[0] for name in (
            'agent_session', 'experiment_dialogue', 'experiment_task', 'study_task', 'experiment_inference_task'))


@pytest.fixture
def prepared(csv_env, tmp_path):
    app, worker, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    a = publish(csv_env, tmp_path, seed=11, group='source')
    b = publish(csv_env, tmp_path, seed=23, group='source', kind='regression', target_unit='%')
    rev = prepare_from_csv(base, worker.paths, sid, a, test_fraction=1/3, seed=0)
    base.update(sid, DraftUpdate(expected_revision=rev, preprocessing=[dict(op='snv')]))
    assert base.presented(sid, str(uuid4()))['can_run']
    return app, base, sid, a, b


@pytest.mark.parametrize('same', [False, True])
def test_separate_plan_and_followup(prepared, same):
    app, base, sid, a, b = prepared
    sessions = app.state.agent_sessions
    original, auth = base._read(sid), base.confirmations(sid)
    before = counts(base)
    table = a if same else b

    def choose(messages, tools):
        assert table in str(messages)
        return tool(PREPARE, dict(table_id=table, **({} if same else {'destination': 'new'})))

    patch = dict(preprocessing=[dict(op='snv')])
    tail = [] if same else [tool('experiments.draft_get', {}), tool(UPDATE, dict(expected_revision=2, **patch)),
                            tool(UPDATE, dict(expected_revision=1, **patch)), tool('experiments.inspect', {})]
    model = Model(tool('experiments.tables_list', {}), choose, *tail, say('已核对。'))
    body = dict(content='同一张表再做一份默认方案' if same else '保留原方案，另用含量表建回归方案并加 SNV，别开训')
    rid = str(uuid4())
    events = list(stream(app, sid, body, model, rid))
    assert base._read(sid) == original and base.confirmations(sid) == auth
    schema = next(fn['function']['parameters'] for fn in model.requests[1][1] if fn['function']['name'] == PREPARE)
    assert set(schema['properties']['destination']['enum']) == {'new', 'replace'}
    assert 'session_id' not in schema['properties']
    assert counts(base) == (before[0]+1, before[1]+1, 0, 0, 0), events[-1]
    assert not summaries(events, CARD)
    assert summaries(events, LINK), events[-1]
    link = summaries(events, LINK)[-1]
    target = link['target_session_id']
    assert target != sid and sessions.active_session == sid
    assert summaries(events, PREPARE)[0]['table_id'] == table
    receipt = json.loads(model.requests[2][0][-1]['content'])
    assert receipt['revision'] == 1 and receipt['destination'] == 'new'
    assert not receipt['can_run'] and not receipt['submitted']
    assert 'target_session_id' not in receipt and 'review_token' not in receipt
    saved = base._read(target)
    assert saved['revision'] == link['revision'] == (1 if same else 2)
    doc = saved['document']
    assert doc['csv_selection']['table_id'] == table and 'test' not in doc
    assert [op['op'] for op in doc['preprocessing']] == ([] if same else ['snv'])
    if not same:
        assert doc['model']['kind'] == 'plsr' and doc['target_unit'] == '%'
        assert summaries(events, 'experiments.draft_get')[0]['revision'] == 1
        assert summaries(events, 'experiments.inspect')[0]['revision'] == 2
        assert any(v['result_summary'].get('latest_revision') == 1 for k, v in events if k == 'step')
    history = SessionHistory(sessions).page(target)['events']
    assert not any(row['kind'] == 'user' for row in history)
    cards = [row['payload']['result_summary'] for row in history if row['payload'].get('tool') == CARD]
    assert table[:8] in cards[-1]['draft_summary'] and cards[-1]['draft_revision'] == saved['revision']
    assert not base.confirmations(target)
    replay = Model()
    assert list(stream(app, sid, body, replay, rid)) == [e for e in events if e[0] != 'progress']
    assert not replay.requests and base._read(target) == saved
    sessions.activate(target)
    list(stream(app, target, dict(content='继续修改这份方案'), Model(
        tool(UPDATE, dict(name='第二份方案')), say('已保存')), str(uuid4())))
    changed = base._read(target)
    assert changed['revision'] == saved['revision']+1
    sessions.activate(sid)
    list(stream(app, sid, dict(content='查看之前的方案'), Model(
        tool('experiments.draft_get', {}), say('已核对')), str(uuid4())))
    assert base._read(sid) == original and base._read(target) == changed
    assert counts(base) == (before[0]+1, before[1]+1, 0, 0, 0)


def test_explicit_replace(prepared):
    app, base, sid, _, table = prepared
    before = counts(base)
    model = Model(tool(PREPARE, dict(table_id=table, destination='replace')), say('已核对'))
    events = list(stream(app, sid, dict(content='请在当前方案重建'), model, str(uuid4())))
    assert summaries(events, CARD)[0]['draft_revision'] == 3
    assert not summaries(events, LINK) and counts(base) == before
    assert base._read(sid)['document']['csv_selection']['table_id'] == table
    assert not base.confirmations(sid)


@pytest.mark.parametrize('cut', ['created', 'saved', 'reply'])
def test_branch_recovery(prepared, monkeypatch, cut):
    from spectrumagent.experiments import csv_training

    app, base, sid, _, table = prepared
    original = base._read(sid)
    before = counts(base)
    body = dict(content='用含量表另建一份，加 SNV')
    rid = str(uuid4())
    model = Model(tool(PREPARE, dict(table_id=table)), tool(UPDATE, dict(preprocessing=['snv'])), say('已核对'))
    save = csv_training._save

    class Disconnected(BaseException):
        pass

    def interrupt(*args, **kwargs):
        if cut == 'saved':
            save(*args, **kwargs)
        raise Disconnected

    events = stream(app, sid, body, model, rid)
    if cut == 'reply':
        next(v for k, v in events if k == 'done')
        events.close()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(csv_training, '_save', interrupt)
            with pytest.raises(Disconnected):
                list(events)
    expected = {'created': None, 'saved': 1, 'reply': 2}[cut]
    with connect_database(base.database) as db:
        target, version = db.execute("""SELECT s.session_id,p.revision FROM agent_request_progress p
            JOIN agent_session_scope s ON s.creation_key=p.stamp
            WHERE p.session_id=? AND p.request_id=? AND p.phase='csv_branch'""", (sid, rid)).fetchone()
        assert target != sid and version == expected
    saved = base._read(target)
    assert (saved and saved['revision']) == expected
    local = Model()
    for payload, request in [(body, rid), (dict(recover_request_id=rid), str(uuid4()))]:
        replay = list(stream(app, sid, payload, local, request))
        text = replay[-1][1]['content']
        assert target[:8] in text
        assert ('未保存方案' if not saved else f'已保存第 {expected} 版') in text
        assert not local.requests and base._read(target) == saved
    assert base._read(sid) == original and counts(base) == (before[0]+1, before[1]+bool(saved), 0, 0, 0)


@pytest.mark.parametrize('failure', ['invalid', 'create', 'occupied', 'switched', 'foreign', 'archived'])
def test_no_fallback_to_original(prepared, monkeypatch, failure):
    from spectrumagent.projects import Projects
    app, base, sid, _, table = prepared
    service = app.state.agent_sessions
    create = service.create
    original = base._read(sid)
    before = counts(base)
    targets = []

    def destination(**kwargs):
        if failure == 'create':
            raise RuntimeError('storage unavailable')
        if failure == 'foreign':
            kwargs['project_id'] = Projects(base.database).create('other')['id']
        target = create(**kwargs)
        targets.append(target['id'])
        if failure == 'occupied':
            from contextvars import Context
            Context().run(prepare_from_csv, base, base.service.paths, target['id'], table)
        if failure == 'switched':
            service.activate(target['id'])
        if failure == 'archived':
            service.archive(target['id'])
        return target

    monkeypatch.setattr(service, 'create', destination)
    batch = tool(PREPARE, dict(table_id=str(uuid4()) if failure == 'invalid' else table))
    batch.tool_calls.extend(tool(UPDATE, dict(name='不能写回原案')).tool_calls)
    events = list(stream(app, sid, dict(content='另建并改名'), Model(batch, say('核对')), str(uuid4())))
    assert not summaries(events, CARD) and not summaries(events, LINK)
    assert not summaries(events, UPDATE) and base._read(sid) == original
    assert not summaries(events, PREPARE)
    assert len(targets) == int(failure not in ('invalid', 'create'))
    assert counts(base) == (before[0]+len(targets), before[1]+int(failure == 'occupied'), 0, 0, 0)
    if failure == 'occupied':
        assert base._read(targets[0])['revision'] == 1


def test_study_preview_and_distinct_requests(prepared):
    app, base, sid, _, table = prepared
    prepare_from_csv(base, base.service.paths, sid, table, test_fraction=1/3)
    _, preview = base.study.prepare_structured(sid, str(uuid4()), dict(
        folds=2, profiles=['raw'], normalizations=['none'], model_kinds=['plsr'],
        components_min=1, components_max=2), structured=True)
    original = base._read(sid)
    targets = set()
    for _ in range(2):
        batch = tool(PREPARE, dict(table_id=table))
        batch.tool_calls.extend(tool(UPDATE, dict(preprocessing=['snv'])).tool_calls)
        model = Model(batch, tool('experiments.csv_split', dict(test_fraction=1/3)), say('已核对'))
        events = list(stream(app, sid, dict(content='再建一份，SNV，留三分之一测试'), model, str(uuid4())))
        target = summaries(events, LINK)[-1]['target_session_id']
        targets.add(target)
        assert base._read(target)['revision'] == 3, events[-1]
        assert base.confirmation(target, 'experiment')[1] == 3
        receipt = json.loads(model.requests[-1][0][-1]['content'])
        assert receipt['can_run'] and not receipt['submitted'] and receipt['revision'] == 3
        with connect_database(base.database) as db:
            assert base.study._active_preview(sid, db)['id'] == preview['study_preview_id']
            assert not base.study._active_preview(target, db)
        assert base._read(sid) == original
    assert len(targets) == 2 and sid not in targets


def test_replace_rechecks_displayed_revision(prepared):
    app, base, sid, _, table = prepared

    def stale(messages, tools):
        base.update(sid, DraftUpdate(expected_revision=2, name='更新后的方案'))
        return tool(PREPARE, dict(table_id=table, destination='replace'))

    before = counts(base)
    events = list(stream(app, sid, dict(content='当前方案重建'), Model(stale), str(uuid4())))
    assert not summaries(events, PREPARE) and not summaries(events, CARD)
    assert base._read(sid)['document']['name'] == '更新后的方案'
    assert counts(base) == before
