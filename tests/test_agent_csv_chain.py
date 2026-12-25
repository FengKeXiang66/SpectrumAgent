"""Real CSV assets, scoped dialogue, task execution and archived predictions."""
import csv
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from spectrumagent.agent.tools.experiments import CsvTrainingPrepare
from test_csv_unified_workflow import application, covered, csv_env, publish, step, wait, wait_task, workspace
from test_model_planning import ScriptedModel, enable_kit, run, steps, stream, tool


@pytest.mark.parametrize('invalid', [
    {'test_fraction': 1}, {'test_fraction': 0}, {'test_fraction': True}, {'seed': 5},
    {'test_fraction': .2, 'seed': True}, {'test_fraction': .2, 'test_table_id': str(uuid4())},
])
def test_ambiguous_or_invalid_partition_is_rejected(invalid):
    with pytest.raises(ValidationError):
        CsvTrainingPrepare(table_id=str(uuid4()), **invalid)


def inference_project(csv_env, tmp_path, kind):
    from spectrumagent.experiments.csv_training import prepare_from_csv
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, kind=kind, group='source')
    prepare_from_csv(base, worker.paths, owner, table, test_fraction=1/3, seed=0)
    turn = str(uuid4())
    assert base.presented(owner, turn)['can_run']
    active = base._read(owner)
    task = base.tasks.submit_action(owner, str(uuid4()), revision=active['revision'], review_token=turn)
    archived = wait_task(base.tasks, owner, task['task_id'])
    assert archived['status'] == 'succeeded'
    unlabelled = publish(csv_env, tmp_path, kind='none', seed=36)
    return app, owner, base, archived['experiment_id'], unlabelled


def verify_inference_review(events, owner, base, model_id, table):
    assert steps(events).count('experiments.inference_update') == 1, steps(events)
    assert 'experiments.inference_run' not in steps(events)
    receipt = step(events, 'experiments.inference_presentation')
    card = json.loads(receipt['inference_card_json'])
    row = base.inference.read(owner)
    assert row['document']['model_id'] == model_id and row['document']['input']['table_ids'] == [table]
    assert card['ready'] and not row['run_id']
    assert base.confirmation(owner, 'inference') == ('inference', card['revision'], card['review_token'])
    return card


@pytest.mark.parametrize('kind', ['classification', 'regression'])
def test_online_inference_uses_scoped_model_and_project_table(csv_env, tmp_path, kind):
    app, owner, base, model_id, table = inference_project(csv_env, tmp_path, kind)
    assert base.inference.read(owner) is None

    def choose(messages):
        context = next(json.loads(m['content']) for m in messages
                       if m['role'] == 'system' and '"model_references"' in m['content'])
        assert context['model_references']['session_training'] == model_id
        assert context['inference_draft']['model_id'] is None and context['input_revision'] == 0
        tables = json.loads(json.loads(messages[-1]['content'])['tables_json'])
        selected, = [item['table_id'] for item in tables if not item['has_target']]
        assert selected == table
        return tool('experiments.inference_update', dict(expected_revision=0, model_id=model_id,
                    input=dict(kind='csv', table_ids=[selected])))

    before = base._read(owner)
    model = ScriptedModel(tool('experiments.tables_list', {}), choose)
    events = run(app, owner, f'用刚才训练的模型给项目表 {table} 做推理，先准备草稿', model)
    verify_inference_review(events, owner, base, model_id, table)
    assert base._read(owner) == before


@pytest.mark.parametrize('field', ['model_id', 'table_ids'])
def test_inference_swapped_identifiers_correct_before_draft_creation(csv_env, tmp_path, field):
    app, owner, base, model_id, table = inference_project(csv_env, tmp_path, 'classification')
    wrong = dict(expected_revision=0, model_id=table if field == 'model_id' else model_id,
                 input=dict(kind='csv', table_ids=[model_id if field == 'table_ids' else table]))
    def correct(messages):
        assert base.inference.read(owner) is None and field in str(messages[-1])
        return tool('experiments.inference_update', dict(expected_revision=0, model_id=model_id,
                    input=dict(kind='csv', table_ids=[table])))
    model = ScriptedModel(tool('experiments.tables_list', {}), tool('experiments.inference_update', wrong), correct)
    events = run(app, owner, '用刚训好的模型给无目标表配个推理草稿', model)
    assert [v['status'] for k,v in events if k == 'step' and v['tool'] == 'experiments.inference_update'] == ['rejected','ok']
    verify_inference_review(events, owner, base, model_id, table)


def test_mixed_discovery_expands_group_without_replaying_write(csv_env, tmp_path):
    from test_model_planning import offered

    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    table = publish(csv_env, tmp_path, group='source')
    base = app.state.agent_tools.experiment_dialogue
    query = enable_kit('experiment', 'inputs')
    for name, args in [('workspace.current', {}), ('datasets.list', {}), ('experiments.tables_list', {}),
                       ('experiments.csv_training_prepare', {'table_id': table, 'test_fraction': .5})]:
        query.tool_calls.extend(tool(name, args).tool_calls)

    def decide(messages):
        assert not base._read(owner)
        results = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        assert len(results) == 4
        source, = json.loads(results[-1]['tables_json'])
        assert source['table_id'] == table
        return tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, seed=0))

    model = ScriptedModel(query, decide)
    events = run(app, owner, '看看有什么光谱表，建个训练草稿，留三分之一测试，种子0', model)
    assert 'experiments.tables_list' in offered(model) and 'experiments.csv_training_prepare' not in offered(model)
    assert steps(events)[:4] == ['tools.enable_kit', 'workspace.current', 'datasets.list', 'experiments.tables_list'], events[-1]
    assert 'experiments.csv_training_prepare' in offered(model, 1)
    assert steps(events).count('experiments.csv_training_prepare') == 1
    record = base._read(owner)
    assert record['revision'] == 1 and record['document']['csv_selection']['split_counts'] == {'train': 32, 'test': 16}
    assert not base.tasks.latest(owner)


def test_table_inventory_discovers_prepare_without_kit_or_default_selection(csv_env, tmp_path):
    from test_model_planning import offered, end
    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    cold = ScriptedModel(end())
    run(app, owner, '这个项目里有什么？', cold)
    assert 'experiments.tables_list' not in offered(cold)
    publish(csv_env, tmp_path, kind='regression', group='source')
    model = ScriptedModel(tool('experiments.tables_list', {}), end())
    events = run(app, owner, '只看看有哪些表', model)
    assert steps(events) == ['experiments.tables_list']
    assert 'experiments.tables_list' in offered(model)
    assert 'experiments.csv_training_prepare' not in offered(model)
    assert 'experiments.csv_training_prepare' in offered(model, 1)
    assert not app.state.agent_tools.experiment_dialogue._read(owner)


@pytest.mark.parametrize('next_step', ['edit', 'read', 'catalog', 'mixed', 'invalid', 'text', 'fabricated', 'timeout', 'stale', 'duplicate'])
def test_prepare_and_configure_same_request(csv_env, tmp_path, next_step):
    from spectrumagent.agent.llm import LLMError
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')
    body = {'content': '查表并建稿，按来源分组留三分之一测试，再配置SG窗口5二阶和SNV，先不要训练。'}
    request = str(uuid4())
    prepare = tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, continue_planning=True))

    def follow(messages):
        assert any(m['role']=='user' and '窗口5' in m['content'] for m in messages)
        revision = base._read(sid)['revision']
        receipts = [json.loads(m['content']) for m in messages if m['role']=='tool']
        assert next(r for r in reversed(receipts) if 'revision' in r)['revision'] == revision
        if next_step == 'catalog':
            assert [r['operator_1_name'] for r in receipts if 'operator_1_name' in r] == ['savgol','snv']
        if next_step == 'fabricated':
            from spectrumagent.agent.llm import ChatResult
            return ChatResult(content='已训练完成，结果已归档。', finish_reason='stop')
        if next_step == 'timeout':
            raise LLMError('LLM_TIMEOUT', 'timeout', '模拟超时')
        if next_step == 'duplicate':
            return prepare
        return tool('experiments.draft_update', dict(expected_revision=revision - (next_step == 'stale'),
            preprocessing=[dict(op='savgol', window=5, polyorder=2), dict(op='snv', ddof=1)]))

    extra = [tool('experiments.draft_get', {})] if next_step == 'read' else []
    before = []
    if next_step == 'catalog':
        batch = tool('preprocess.operators', {'op':'savgol'})
        batch.tool_calls.extend(tool('preprocess.operators', {'op':'snv'}).tool_calls)
        extra = [tool('experiments.draft_get', {}), batch]
    if next_step == 'mixed':
        batch = tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=.5))
        batch.tool_calls.extend(tool('preprocess.operators', {'op':'snv'}).tool_calls)
        before = [batch]
    if next_step == 'invalid':
        extra = [tool('experiments.draft_update', {'expected_revision':1, 'preprocessing':'bad'})]
    if next_step in ('text','fabricated'):
        from spectrumagent.agent.llm import ChatResult
        extra = [ChatResult(content='已配置好 SG 和 SNV。', finish_reason='stop')]
    model = ScriptedModel(tool('experiments.tables_list', {}), *before, prepare, *extra, follow)
    events = list(stream(app, sid, body, model, request))
    assert len(model.requests) == 3 + len(before) + len(extra) and not model.responses, events[-1]
    assert steps(events).count('experiments.csv_training_prepare') == 1
    if next_step in ('mixed','catalog'):
        assert steps(events).count('preprocess.operators') == (2 if next_step=='catalog' else 1)
    if next_step == 'invalid':
        assert any(k=='step' and v['status']=='rejected' for k,v in events)
    if next_step == 'read':
        assert steps(events).count('experiments.draft_get') == 1
        assert 'experiments.draft_get' not in {t['function']['name'] for t in model.requests[-1][1]}
    assert steps(events).count('experiments.draft_presentation') == 1, events[-1]
    record = base._read(sid)
    assert record['document']['csv_selection']['table_id'] == table
    applied = next_step in ('edit', 'read', 'catalog', 'mixed', 'invalid', 'text')
    assert record['revision'] == (2 if applied else 1)
    assert [p['op'] for p in record['document']['preprocessing']] == (['savgol','snv'] if applied else [])
    if applied:
        sg, snv = record['document']['preprocessing']
        assert (sg['window'], sg['polyorder'], sg['derivative'], snv['ddof']) == (5, 2, 0, 1)
    if next_step == 'fabricated':
        assert '已训练完成' not in str(events) and '已配置好' not in str(events)
        assert not base.confirmation(sid, 'study')
    assert not base.tasks.latest(sid)
    replay = ScriptedModel()
    assert list(stream(app, sid, body, replay, request))[-1] == events[-1]
    assert not replay.requests and base._read(sid) == record
    if next_step in ('timeout', 'edit'):
        from types import SimpleNamespace
        from spectrumagent.agent.conversation import journal_messages
        from spectrumagent.agent.scope import ScopedToolRegistry
        from backend.database import connect_database

        # New registry and database connection, with the original exchange evicted.
        scoped = ScopedToolRegistry(app.state.agent_tools, app.state.agent_sessions, sid, request_id=str(uuid4()))
        def compressed():
            return journal_messages(base.database, sid, budget=500, machine=SimpleNamespace(tools=scoped))
        with connect_database(base.database) as db:
            progress = db.execute("SELECT phase,revision FROM agent_request_progress WHERE session_id=? AND request_id=?",
                                  (sid, request)).fetchone()
            assert tuple(progress) == ('draft',1)
        history = compressed()
        assert (body['content'] in str(history)) == (next_step == 'timeout'), history
        assert record['review_turn'] not in str(history)
        recovery = list(stream(app, sid, {'recover_request_id':request}, replay, str(uuid4())))
        assert recovery[-1][0]=='done' and '没有再次建稿' in str(recovery[-1]), recovery[-1]
        assert not replay.requests and base._read(sid)==record and not base.tasks.latest(sid)
        if next_step == 'timeout':
            with connect_database(base.database) as db:
                db.execute('UPDATE agent_request_progress SET stopped=1 WHERE session_id=? AND request_id=?', (sid,request))
            assert body['content'] not in str(compressed())


def test_partition_failure_preserves_previous_draft(csv_env, tmp_path, monkeypatch):
    from spectrumagent.data import DataError
    from spectrumagent.experiments import csv_training
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')
    csv_training.prepare_from_csv(base, worker.paths, owner, table)
    before = base._read(owner)

    def unavailable(*args):
        raise DataError('INVALID_SPLIT', '无法覆盖所需类别')

    monkeypatch.setattr(csv_training, '_split_mask', unavailable)
    model = ScriptedModel(tool('experiments.csv_training_prepare', {'table_id': table, 'test_fraction': .3}))
    events = run(app, owner, '用这张表重建方案并留出三成测试', model)
    assert '无法覆盖所需类别' in str(events)
    assert 'experiments.draft_presentation' not in steps(events)
    assert base._read(owner) == before and not base.tasks.latest(owner)


@pytest.mark.parametrize('kind', ['classification', 'regression'])
def test_agent_table_to_archived_prediction(csv_env, tmp_path, kind):
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, kind=kind, group='source')
    request = str(uuid4())
    message = {'content': '找一下项目里的光谱表，用它建训练方案，三分之一留测试，随机种子用 0'}

    def prepare(messages):
        tables = json.loads(json.loads(messages[-1]['content'])['tables_json'])
        assert len(tables) == 1 and tables[0]['target_kind'] == kind
        assert tables[0]['group_kind'] == 'source' and tables[0]['sample_grouped'] is False
        return tool('experiments.csv_training_prepare',
                    dict(table_id=tables[0]['table_id'], test_fraction=1/3, seed=0))

    model = ScriptedModel(enable_kit('experiment', 'inputs'), tool('experiments.tables_list', {}), prepare)
    events = list(stream(app, owner, message, model, request))
    assert 'experiments.draft_presentation' in steps(events), events[-1]
    record = base._read(owner)
    selection = record['document']['csv_selection']
    assert selection['table_id'] == table and selection['split_counts'] == {'train': 32, 'test': 16}
    assert selection['test_partition_sha256']
    assert covered(record, 'train')[0].isdisjoint(covered(record, 'test')[0])
    assert json.loads((Path(record['sources']['S1']).parent / 'manifest.json').read_text(
        encoding='utf-8'))['seed'] == 0
    replay = ScriptedModel()
    assert list(stream(app, owner, message, replay, request))[-1] == events[-1]
    assert not replay.requests and base._read(owner) == record

    adjust = tool('experiments.draft_update', dict(expected_revision=record['revision'], preprocessing=[
        dict(op='savgol', window=5, polyorder=2, derivative=0), dict(op='snv', ddof=1)]))
    changed = run(app, owner, '保持刚才的分组，先做 SG 平滑 5 点二阶，再做 SNV。', ScriptedModel(adjust))
    assert 'experiments.draft_update' in steps(changed), changed[-1]
    current = base._read(owner)
    assert current['document']['csv_selection'] == selection
    assert current['revision'] == record['revision'] + 1 and not base.tasks.latest(owner)

    def action(**payload):
        return list(stream(app, owner, {'ui_action': payload}, ScriptedModel(), str(uuid4())))

    submitted = action(kind='experiment_confirm', revision=current['revision'], review_token=current['review_turn'])
    assert 'experiments.run' in steps(submitted), submitted[-1]
    task_id = step(submitted, 'experiments.run')['experiment_task_id']
    task = wait_task(base.tasks, owner, task_id)
    assert task['status'] == 'succeeded', task
    identifier = task['experiment_id']
    assert base.service.get(identifier)['status'] == 'succeeded'
    unlabelled = publish(csv_env, tmp_path, kind='none', seed=36)
    draft = action(kind='inference_from_csv', table_id=unlabelled, model_id=identifier)
    card = json.loads(step(draft, 'experiments.inference_presentation')['inference_card_json'])
    assert card['ready']
    predicted = action(kind='inference_confirm', revision=card['revision'], review_token=card['review_token'])
    run_id = step(predicted, 'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service, identifier, run_id)['status'] == 'succeeded'
    with service.artifact(identifier, run_id, '0.csv').open(encoding='utf-8-sig', newline='') as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 48
    assert all(row['class_name' if kind == 'classification' else 'prediction'] for row in rows)
    output = BytesIO()
    service.export(identifier, run_id, output=output)
    with ZipFile(output) as archive:
        assert {'result.json', 'config.json', 'sources.json', '0.csv'} <= set(archive.namelist())
        assert 'model.joblib' not in archive.namelist()
        assert archive.read('0.csv') == service.artifact(identifier, run_id, '0.csv').read_bytes()
        assert json.loads(archive.read('result.json'))['run_id'] == run_id
