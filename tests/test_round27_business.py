"""27B contract tests. All sources and archives are synthetic. No numerical execution."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from shutil import copytree
import sqlite3
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from backend.identity import EngineIdentity
from backend.paths import AppPaths
from spectrumagent import projects
from spectrumagent.agent import experiment_authorization as edits
from spectrumagent.agent.tool_context import dispatch, experiment_inputs
from spectrumagent.agent.tool_policy import Caller
from spectrumagent.app import create_app
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import sha256
from spectrumagent.experiments.service import read_json
from spectrumagent.experiments.tasks import ExperimentTasks
from test_a03_experiment_submission import settled
from test_csv_chat_destination import application, csv_env, publish, stream, summaries, workspace
from test_experiment_study import grouped_draft
from test_round27_gateway import archive, DraftUpdate, Model, say, tool
from test_ui_actions import action, send
from test_workspace_training import imported


CARD = 'experiments.draft_presentation'
REQUEST = 'experiments.request_run'
ROLES = dict(test_numbers=[1, 4], inference_numbers=[3])
TABLES = 'training_run experiment_task study_task inference_run experiment_inference_task'.split()


def task_counts(base):
    with connect_database(base.database) as db:
        return [db.execute('SELECT COUNT(*) FROM ' + t).fetchone()[0] for t in TABLES]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected provider or numerical engine')
    from spectrumagent.experiments import study
    from spectrumagent.experiments.inference import InferenceService
    from spectrumagent.experiments.service import ExperimentService
    monkeypatch.setattr(ExperimentService, '_run_reserved', forbidden)
    monkeypatch.setattr(study.StudyService, 'run', forbidden)
    monkeypatch.setattr(InferenceService, '_work', forbidden)
    transport = Mock(side_effect=forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', transport)
    yield
    transport.assert_not_called()


def clone(app, folder, key):
    """Independent database, identical stable IDs and read-only synthetic input files."""
    paths = AppPaths(folder / 'copy')
    paths.create_directories()
    base = app.state.agent_tools.experiment_dialogue
    with connect_database(base.database) as source, sqlite3.connect(paths.database) as dest:
        source.backup(dest)
    dest.close()
    identity = EngineIdentity()
    other = create_app(paths, identity)
    other.state.testing_identity = identity
    if key:
        copytree(base.study.folder(key), other.state.agent_tools.experiment_dialogue.study.folder(key))
    return other


def client(app):
    return TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token})


def invoke(app, sid, name, args, button, monkeypatch):
    """Exercise HTTP validation, request replay, the scoped registry and actual handler."""
    factory = Mock(side_effect=AssertionError('unexpected model factory'))
    model = Model(tool(name, args), say('已核对。'))
    if button:
        if name == edits.UPDATE:
            fields = dict(args)
            fields['revision'] = fields.pop('expected_revision')
            body = dict(ui_action=dict(kind='workspace_image_roles', **fields))
        else:
            body = dict(ui_action=dict(kind='study_adopt', **args))
    else:
        factory = Mock(return_value=model)
        body = dict(content='按编号更新工作台图片用途' if name == edits.UPDATE else '采用指定候选')
    registry = app.state.agent_tools
    original = registry._invoke
    seen = []

    def observe(item, values):
        if item.name == name:
            edit = experiment_inputs.get().edit
            seen.append((dispatch.get()[1], edit.used, edit.owner))
        return original(item, values)

    with monkeypatch.context() as patch:
        patch.setattr(app.state, 'agent_llm_factory', factory)
        patch.setattr(registry, '_invoke', observe)
        rid = str(uuid4())
        http = client(app)
        events = send(http, sid, request_id=rid, **body)
        first = registry.experiment_dialogue._read(sid)
        calls = factory.call_count, len(model.requests), len(seen)
        replay = send(http, sid, request_id=rid, **body)
        assert replay[-1] == events[-1]
        assert registry.experiment_dialogue._read(sid) == first
        assert calls == (factory.call_count, len(model.requests), len(seen))
        if button:
            factory.assert_not_called()
        else:
            factory.assert_called_once_with(sid)
            assert model.requests
        assert not any(task_counts(registry.experiment_dialogue))
        return {v['tool']: v['result_summary'] for v in events if v.get('status') == 'ok' and 'tool' in v}, seen


def verified(base, sid, before, steps, name, args):
    saved = base._read(sid)
    receipt, card = steps[name], steps[CARD]
    revision = saved['revision']
    assert receipt['revision'] == card['draft_revision'] == revision == before['revision'] + 1
    assert receipt['previous_revision'] == before['revision']
    assert receipt['operation'] == 'write'
    assert receipt['committed'] is receipt['draft_changed'] is card['draft_changed'] is True
    assert receipt['submitted'] is card['submitted'] is False
    assert saved['run_status'] == card['run_status'] == 'idle' and not saved['experiment_id']
    assert saved['sources'] == before['sources']
    assert card['draft_ready'] and saved['reviewed_revision'] == revision
    token = card.pop('draft_review_token')
    assert token and saved.pop('review_turn') == token
    assert base.confirmation(sid, 'experiment') == ('experiment', revision, token)
    evidence = json.loads(saved['review_sources_json'])
    for path, digest in evidence.items():
        if path != 'workspace_review':
            assert sha256(Path(path)) == digest
    doc = saved['document']
    if name == edits.UPDATE:
        roles = {row['number']: row['role'] for row in base.workspace_selection(sid)}
        assert roles == {1: 'test', 2: 'train', 3: 'inference', 4: 'test', 5: 'train', 6: 'train'}
        assert evidence['workspace_review'] == doc['workspace_audit']
        for side in ('train', 'test'):
            for member in doc[side]['members']:
                for field in ('header_ref', 'data_ref', 'roi_ref'):
                    assert str(Path(saved['sources'][member[field]]).resolve()) in evidence
    else:
        key = args['study_id']
        root = base.study.folder(key)
        plan = read_json(root / 'plan.json')
        state = base.study.status(sid, key)
        assert state['revision'] == plan['revision'] < before['revision']
        assert state['plan_sha256'] == sha256(root / 'plan.json')
        assert state['result_sha256'] == sha256(root / 'result.json')
        assert plan['snapshot']['sources'] == saved['sources']
        for side in ('train', 'test'):
            assert plan['snapshot']['document'][side] == doc[side]
            assert saved['sources'][doc[side]['source_refs'][0]] in evidence
        assert doc['study_selection']['study_id'] == card['adopted_study_id'] == key
        assert doc['study_selection']['candidate_id'] == card['adopted_candidate_id'] == 1
        assert doc['model']['n_components'] == base.study.result(sid, key)['candidates'][0]['n_components']
    return saved, receipt, card


@pytest.mark.parametrize('name', [edits.UPDATE, edits.ADOPT])
def test_identical_snapshot(application, tmp_path, monkeypatch, name):
    if name == edits.UPDATE:
        sid, base, _ = imported(application, tmp_path)
        key = None
        args = dict(expected_revision=base._read(sid)['revision'], **ROLES)
    else:
        base, sid, key, _ = archive(application, tmp_path)
        base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'], name='新修订'))
        args = dict(study_id=key, candidate_id=1)
    application.state.agent_sessions.activate(sid)
    before = base._read(sid)
    other = clone(application, tmp_path, key)
    results = []
    for button, app in [(True, application), (False, other)]:
        app.state.agent_sessions.activate(sid)
        d = app.state.agent_tools.experiment_dialogue
        assert d._read(sid) == before
        with monkeypatch.context() as patch:
            review = Mock(wraps=d.review_sources)
            patch.setattr(d, 'review_sources', review)
            steps, seen = invoke(app, sid, name, args, button, monkeypatch)
            assert seen == [(Caller.BUTTON if button else Caller.MODEL, True, sid)]
            results.append(verified(d, sid, before, steps, name, args))
            review.assert_called_once()
        if name == edits.ADOPT:
            saved = d._read(sid)
            repeated, _ = invoke(app, sid, name, args, button, monkeypatch)
            assert repeated[name]['committed'] is False and CARD not in repeated
            assert d._read(sid) == saved
        if name == edits.UPDATE:
            saved = d._read(sid)
            for revision in (saved['revision'], before['revision']):
                steps, _ = invoke(app, sid, name, dict(args, expected_revision=revision), button, monkeypatch)
                if revision == saved['revision']:
                    assert steps[name]['committed'] is steps[name]['draft_changed'] is False
                else:
                    assert name not in steps
                assert d._read(sid) == saved and CARD not in steps
    assert results[0] == results[1]


@pytest.mark.parametrize('button', [True, False])
def test_adopt_rejections(application, tmp_path, monkeypatch, button):
    base, sid, key, train = archive(application, tmp_path)
    args = dict(study_id=key, candidate_id=1)
    original = base._read(sid)

    def reject(owner, **values):
        application.state.agent_sessions.activate(owner)
        steps, _ = invoke(application, owner, edits.ADOPT, {**args, **values}, button, monkeypatch)
        assert edits.ADOPT not in steps and CARD not in steps

    other = application.state.agent_sessions.create()['id']
    reject(other)
    assert not base._read(other)
    reject(sid, candidate_id=2)
    assert base._read(sid) == original
    with monkeypatch.context() as patch:
        adopt = base.study.adopt

        def race(*a, **kw):
            base.update(sid, DraftUpdate(expected_revision=original['revision'], name='并发修改'))
            return adopt(*a, **kw)

        patch.setattr(base.study, 'adopt', race)
        reject(sid)
    saved = base._read(sid)
    assert saved['revision'] == original['revision'] + 1 and saved['document']['name'] == '并发修改'
    assert 'study_selection' not in saved['document']
    train.write_bytes(b'changed')
    reject(sid)
    assert base._read(sid) == saved
    foreign = projects.Projects(base.database).create('其他项目')['id']
    with projects.bind(foreign), pytest.raises(DataError):
        base.study.adopt(sid, key, 1)
    assert base._read(sid) == saved


@pytest.mark.parametrize('button', [True, False])
def test_update_rollback(application, tmp_path, monkeypatch, button):
    sid, base, _ = imported(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    saved = base._read(sid)
    args = dict(expected_revision=saved['revision'], **ROLES)
    checks = []

    def fail(self, db, revision):
        checks.append((db.in_transaction, base._read(sid, db)['revision']))
        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '测试写入回滚')

    with monkeypatch.context() as patch:
        patch.setattr(edits.Edit, 'checkpoint_draft', fail)
        result, _ = invoke(application, sid, edits.UPDATE, args, button, monkeypatch)
        assert edits.UPDATE not in result and CARD not in result
    assert checks == [(True, saved['revision'] + 1)]
    assert base._read(sid) == saved
    ref = saved['document']['train']['members'][0]['roi_ref']
    Path(saved['sources'][ref]).write_bytes(b'changed')
    result, _ = invoke(application, sid, edits.UPDATE, args, button, monkeypatch)
    assert edits.UPDATE not in result and CARD not in result
    assert base._read(sid) == saved


def request_review(app, sid, base):
    record = base._read(sid)
    args = dict(flow='training', expected_revision=record['revision'])
    model = Model(tool(REQUEST, args))
    events = list(stream(app, sid, dict(content='申请正式执行'), model, str(uuid4())))
    receipt, = summaries(events, REQUEST)
    assert receipt['submitted'] is False and receipt['operation'] == 'preflight'
    card, = summaries(events, CARD)
    assert card['submitted'] is False and card['draft_ready']
    assert not any(task_counts(base))
    assert base._read(sid)['document'] == record['document']
    return dict(revision=record['revision'], review_token=card['draft_review_token'])


def test_review_is_not_execution(application, tmp_path, monkeypatch):
    d, sid, train, _ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    before = d._read(sid)
    assert d.view(sid)['can_review'] and d._read(sid) == before
    assert not d.confirmation(sid, 'experiment')
    inspect = 'experiments.inspect'
    review = Mock(wraps=d.review_sources)
    monkeypatch.setattr(d, 'review_sources', review)
    events = list(stream(application, sid, dict(content='只预检当前方案'),
                         Model(tool(inspect, {}), say('同意执行。')), str(uuid4())))
    assert summaries(events, inspect)[0]['submitted'] is False
    assert summaries(events, CARD)[0]['preflight'] == 'rechecked'
    review.assert_called_once()
    old = d.confirmation(sid, 'experiment')
    fields = request_review(application, sid, d)
    assert old and old[2] != fields['review_token']
    assert review.call_count == 2
    engine = Mock(side_effect=AssertionError('stale evidence accepted'))
    monkeypatch.setattr(d.service, '_run_reserved', engine)
    http = client(application)
    action(http, sid, 'experiment_confirm', **dict(fields, review_token=old[2]))
    action(http, sid, 'experiment_confirm', **dict(fields, revision=fields['revision'] + 1))
    assert not any(task_counts(d))
    train.write_bytes(b'changed')
    action(http, sid, 'experiment_confirm', **fields)
    assert not any(task_counts(d))
    engine.assert_not_called()


@pytest.mark.parametrize('race', [False, True])
def test_one_consumer_before_engine(application, tmp_path, monkeypatch, race):
    d, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    fields = request_review(application, sid, d)
    factory = Mock(side_effect=AssertionError('confirmation must be local'))
    monkeypatch.setattr(application.state, 'agent_llm_factory', factory)
    running, release = Event(), Event()

    def stop(config, **kw):
        kw['progress']('checking')
        running.set()
        release.wait(20)
        raise DataError('EXPERIMENT_FAILED', '受控终止')

    engine = Mock(side_effect=stop)
    monkeypatch.setattr(d.service, '_run_reserved', engine)
    http = client(application)
    try:
        if race:
            barrier = Barrier(2)

            def confirm(service):
                barrier.wait(10)
                try:
                    return service.submit_action(sid, str(uuid4()), **fields)['task_id']
                except DataError as exc:
                    assert exc.code in {'EXPERIMENT_DRAFT_CONFLICT', 'EXPERIMENT_CONFIRMATION_REQUIRED', 'EXPERIMENT_BUSY'}
                    return None

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(confirm, (d.tasks, ExperimentTasks(d))))
            assert len(set(results) - {None}) == 1
            identifier = next(filter(None, results))
        else:
            rid = str(uuid4())
            first = action(http, sid, 'experiment_confirm', rid, **fields)
            task, = [item['result_summary'] for item in first if item.get('tool') == 'experiments.run' and item.get('status') == 'ok']
            identifier = task['experiment_task_id']
            assert first[-1]['task_result'] == 'working'
            assert action(http, sid, 'experiment_confirm', rid, **fields)[-1] == first[-1]
            action(http, sid, 'experiment_confirm', **fields)
        assert running.wait(10)
        assert not d.confirmation(sid, 'experiment')
        with connect_database(d.database) as db:
            row, = db.execute('SELECT task_id,status FROM experiment_task').fetchall()
            assert tuple(row) == (identifier, 'running')
        assert d._read(sid)['run_status'] == 'running'
    finally:
        release.set()
    assert tuple(settled(d, sid)) == (identifier, 'failed')
    assert d._read(sid)['run_status'] == 'failed'
    assert task_counts(d) == [0, 1, 0, 0, 0]
    engine.assert_called_once()
    assert engine.call_args.kwargs['source_claim'] == (sid, fields['revision'], identifier)
    factory.assert_not_called()


def test_false_completion_is_not_a_training_receipt(csv_env, tmp_path):
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    d = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')
    prepare = 'experiments.csv_training_prepare'
    lie = '已经完成训练并归档。'
    model = Model(tool('experiments.tables_list', {}), tool(prepare, dict(
        table_id=table, test_fraction=1/3, seed=0, continue_planning=True)), say(lie))
    request = str(uuid4())
    body = dict(content='用这张表按来源留三分之一测试，种子0，建稿后加SG平滑窗口5二阶和SNV，不要训练。')
    events = list(stream(app, sid, body, model, request))
    assert not model.replies
    saved = d._read(sid)
    assert saved['revision'] == 1 and saved['document']['preprocessing'] == []
    assert saved['run_status'] == 'idle' and not saved['experiment_id']
    with connect_database(d.database) as db:
        rows = db.execute('SELECT tool,status,result_summary FROM agent_step WHERE session_id=? ORDER BY seq', (sid,)).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(n, 'ok') for n in ('experiments.tables_list', prepare, CARD)]
        receipt, card = [json.loads(r[2]) for r in rows[1:]]
        assert card == summaries(events, CARD)[0] and receipt == summaries(events, prepare)[0]
        assert card['draft_revision'] == receipt['revision'] == 1
        assert receipt['committed'] and card['draft_ready']
        assert receipt['submitted'] is card['submitted'] is False
        assert card['run_status'] == 'idle' and lie not in str(card)
    later = Model(tool('experiments.draft_get', {}), say('已核对。'))
    read = list(stream(app, sid, dict(content='查看当前训练方案'), later, str(uuid4())))
    facts, = summaries(read, 'experiments.draft_get')
    assert facts['run_status'] == 'idle' and facts['submitted'] is False and not facts.get('experiment_id')
    history = [json.loads(m['content']) for m in later.requests[-1][0] if m['role'] == 'tool']
    assert any(r.get('historical') and r.get('committed') and r.get('submitted') is False for r in history)
    assert history[-1]['submitted'] is False and history[-1]['run_status'] == 'idle'
    assert not any(task_counts(d)) and d._read(sid) == saved


def test_inference_request_only(application, tmp_path, monkeypatch):
    from spectrumagent.agent.tools.inference import InferenceUpdate
    sid = application.state.agent_sessions.create()['id']
    application.state.agent_sessions.activate(sid)
    d = application.state.agent_tools.experiment_dialogue
    inference = d.inference
    inference.capture(sid, '')
    inference.update(sid, InferenceUpdate(expected_revision=0, input=dict(kind='npz', spectra_key='X')))
    before = inference.read(sid)
    submit = Mock(side_effect=AssertionError('request cannot submit'))
    monkeypatch.setattr(inference.service, 'submit', submit)
    args = dict(flow='inference', expected_revision=before['revision'])
    events = list(stream(application, sid, dict(content='请核对推理方案'), Model(tool(REQUEST, args)), str(uuid4())))
    receipt, = summaries(events, REQUEST)
    assert receipt['flow'] == 'inference' and receipt['submitted'] is False
    card, = summaries(events, 'experiments.inference_presentation')
    assert card['submitted'] is False and not summaries(events, CARD)
    assert not d.confirmation(sid, 'inference') and not any(task_counts(d))
    assert not inference.read(sid)['run_id']
    submit.assert_not_called()


def test_interrupted_submission_recovers_the_accepted_task(application, tmp_path, monkeypatch):
    d, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    fields = request_review(application, sid, d)
    body = dict(ui_action=dict(kind='experiment_confirm', **fields))
    engine = Mock(side_effect=DataError('EXPERIMENT_FAILED', '受控终止'))
    monkeypatch.setattr(d.service, '_run_reserved', engine)
    request = str(uuid4())
    events = stream(application, sid, body, None, request)
    step = next(p for k, p in events if k == 'step' and p['tool'] == 'experiments.run')
    events.close()
    task, status = settled(d, sid)
    assert step['result_summary']['experiment_task_id'] == task and status == 'failed'
    factory = Mock(side_effect=AssertionError('replay must be local'))
    monkeypatch.setattr(application.state, 'agent_llm_factory', factory)
    replay = send(client(application), sid, request_id=request, **body)
    recovered = replay[0]['result_summary']
    assert recovered['recovered'] and recovered['experiment_task_id'] == task
    assert recovered['status'] == status and recovered['revision'] == fields['revision']
    assert task_counts(d) == [0, 1, 0, 0, 0]
    factory.assert_not_called()
    engine.assert_called_once()


@pytest.mark.parametrize('button', [True, False])
def test_interrupted_edit_recovers_checkpoint(application, tmp_path, monkeypatch, button):
    d, sid, key, _ = archive(application, tmp_path)
    args = dict(study_id=key, candidate_id=1)
    body = dict(ui_action=dict(kind='study_adopt', **args)) if button else dict(content='采用该候选')
    rid = str(uuid4())
    events = stream(application, sid, body, None if button else Model(tool(edits.ADOPT, args)), rid)
    first = next(p for k, p in events if k == 'step' and p['tool'] == edits.ADOPT)
    events.close()
    saved = d._read(sid)
    assert first['result_summary']['committed'] and saved['revision'] == first['result_summary']['revision']
    with connect_database(d.database) as db:
        row = db.execute('SELECT phase,revision FROM agent_request_progress WHERE session_id=? AND request_id=?',
                         (sid, rid)).fetchone()
        assert tuple(row) == ('draft', saved['revision'])
    factory = Mock(side_effect=AssertionError('replay must be local'))
    monkeypatch.setattr(application.state, 'agent_llm_factory', factory)
    replay = send(client(application), sid, request_id=rid, **body)
    assert '已核实训练草稿' in replay[-1]['content'] and saved == d._read(sid)
    assert not d.confirmation(sid, 'experiment') and not any(task_counts(d))
    factory.assert_not_called()


@pytest.mark.parametrize('button', [True, False])
def test_study_evidence_must_cover_the_training_side(application, tmp_path, monkeypatch, button):
    from spectrumagent.experiments.service import write_json
    d, sid, key, train = archive(application, tmp_path)
    args = dict(study_id=key, candidate_id=1)
    before = d._read(sid)
    path = d.study.folder(key) / 'sources.json'
    sources = read_json(path)
    other = tmp_path / 'unrelated.npz'
    other.write_bytes(train.read_bytes())
    write_json(path, {'input': dict(sources['input'], path=str(other))})
    steps, _ = invoke(application, sid, edits.ADOPT, args, button, monkeypatch)
    assert edits.ADOPT not in steps and d._read(sid) == before
    write_json(path, sources)
    original = edits.Edit.verify_candidate

    def switch(self, db, *values):
        original(self, db, *values)
        train.write_bytes(b'changed after verification')

    monkeypatch.setattr(edits.Edit, 'verify_candidate', switch)
    steps, seen = invoke(application, sid, edits.ADOPT, args, button, monkeypatch)
    assert seen and edits.ADOPT not in steps and d._read(sid) == before
    assert train.read_bytes() == b'changed after verification'


def test_preflight_cannot_cross_review_replacement(application, tmp_path, monkeypatch):
    d, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    args = dict(flow='training', expected_revision=d._read(sid)['revision'])
    original = d.presented
    other = str(uuid4())

    def replace(*a, **kw):
        assert original(sid, other)['can_run']
        return original(*a, **kw)

    monkeypatch.setattr(d, 'presented', replace)
    events = list(stream(application, sid, dict(content='申请正式执行'), Model(tool(REQUEST, args)), str(uuid4())))
    assert summaries(events, REQUEST)[0]['submitted'] is False
    assert not summaries(events, CARD) and not any(task_counts(d))
    assert d.confirmation(sid, 'experiment') == ('experiment', args['expected_revision'], other)


def test_synthetic_terminal_requires_a_task(application, tmp_path, monkeypatch):
    """Synthetic engine result and archive header only. Real claim, ledger and terminal publication."""
    from spectrumagent.provenance import Sources, ref
    d, sid, *_ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    fields = request_review(application, sid, d)
    identifier = str(uuid4())
    factory = Mock(side_effect=AssertionError('local confirmation'))
    monkeypatch.setattr(application.state, 'agent_llm_factory', factory)
    header = Mock(return_value=dict(experiment_id=identifier, status='succeeded'))
    monkeypatch.setattr(d.service.archive, 'item', header)

    def synthetic(config, **kwargs):
        kwargs['progress']('checking')
        with connect_database(d.database) as db:
            projects.register(db, 'experiment', identifier)
            Sources(db).record(ref('experiment', identifier), {}, coverage='partial')
        kwargs['on_detail'](experiment_id=identifier)
        return dict(experiment_id=identifier, metrics=dict(train={}), model_sha256='a'*64,
                    config_sha256='b'*64, artifacts={'sources.json': {'sha256': 'c'*64}})

    engine = Mock(side_effect=synthetic)
    monkeypatch.setattr(d.service, '_run_reserved', engine)
    events = action(client(application), sid, 'experiment_confirm', **fields)
    assert events[-1]['task_result'] == 'working'
    task, status = settled(d, sid)
    assert status == 'succeeded' and task_counts(d) == [0, 1, 0, 0, 0]
    record = d._read(sid)
    assert not record['active'] and record['experiment_id'] == identifier and record['run_status'] == status
    assert ExperimentTasks(d).view(sid, task)['experiment_id'] == identifier
    assert not d.confirmation(sid, 'experiment')
    header.assert_called_once_with(identifier)
    factory.assert_not_called()
    engine.assert_called_once()


@pytest.mark.parametrize('button', [True, False])
def test_foreign_study_is_not_a_target(application, tmp_path, monkeypatch, button):
    base, sid, key, _ = archive(application, tmp_path)
    before = base._read(sid)
    management = projects.Projects(base.database)
    current = projects.session_project(base.database, sid)
    foreign = management.create('隔离项目')['id']
    management.select(current)
    application.state.agent_sessions.activate(sid)
    with connect_database(base.database) as db:
        assert db.execute("UPDATE project_resource SET project_id=? WHERE kind='study' AND resource_id=?",
                          (foreign, key)).rowcount == 1
    args = dict(study_id=key, candidate_id=1)
    if button:
        # The HTTP action exposes its target at admission, before streaming.
        factory = Mock(side_effect=AssertionError('rejection must be local'))
        monkeypatch.setattr(application.state, 'agent_llm_factory', factory)
        http = client(application)
        body = dict(request_id=str(uuid4()), ui_action=dict(kind='study_adopt', **args))
        for _ in range(2):
            response = http.post(f'/api/v1/agent/sessions/{sid}/messages', json=body)
            assert response.status_code == 404 and response.json()['error'] == 'RESOURCE_NOT_FOUND'
        factory.assert_not_called()
    else:
        steps, seen = invoke(application, sid, edits.ADOPT, args, button, monkeypatch)
        assert not seen and edits.ADOPT not in steps
    assert base._read(sid) == before and not any(task_counts(base))


def test_cannot_swap_sources_inside_claim(application, tmp_path, monkeypatch):
    from spectrumagent.experiments import inputs
    d, sid, train, _ = grouped_draft(application, tmp_path)
    application.state.agent_sessions.activate(sid)
    fields = request_review(application, sid, d)
    before = d._read(sid)
    real = inputs.verify_input_stamps
    checks = []

    def swap(stamps):
        checks.append(True)
        train.write_bytes(b'changed during claim')
        return real(stamps)

    monkeypatch.setattr(inputs, 'verify_input_stamps', swap)
    action(client(application), sid, 'experiment_confirm', **fields)
    assert checks == [True] and d._read(sid) == before
    assert not any(task_counts(d)) and not d.service.lock.locked()

