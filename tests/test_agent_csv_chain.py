"""Real CSV assets, scoped dialogue, task execution and archived predictions."""
import csv
from io import BytesIO
import json
from uuid import uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from spectrumagent.agent.tools.experiments import CsvTrainingPrepare
from test_csv_unified_workflow import application, csv_env, publish, step, wait, wait_task, workspace
from test_model_planning import ScriptedModel, enable_kit, run, steps, stream, tool


@pytest.mark.parametrize('invalid', [
    {'test_fraction': 1}, {'test_fraction': 0}, {'test_fraction': True}, {'seed': 5},
    {'test_fraction': .2, 'seed': True}, {'test_fraction': .2, 'test_table_id': str(uuid4())},
])
def test_ambiguous_or_invalid_partition_is_rejected(invalid):
    with pytest.raises(ValidationError):
        CsvTrainingPrepare(table_id=str(uuid4()), **invalid)


def inference_project(csv_env, tmp_path, kind, **kwargs):
    from spectrumagent.experiments.csv_training import prepare_from_csv
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    # Independent archived models must not re-use another run's reserved sources.
    kwargs.setdefault('seed', 8 if kind == 'classification' else 29)
    table = publish(csv_env, tmp_path, kind=kind, group='source', **kwargs)
    prepare_from_csv(base, worker.paths, owner, table, test_fraction=1/3, seed=0)
    turn = str(uuid4())
    review = base.presented(owner, turn)
    assert review['can_run']
    if kind == 'regression':
        assert '准确率' not in review['plan'] and '混淆矩阵' not in review['plan']
    active = base._read(owner)
    task = base.tasks.submit_action(owner, str(uuid4()), revision=active['revision'], review_token=turn)
    archived = wait_task(base.tasks, owner, task['task_id'])
    assert archived['status'] == 'succeeded'
    unlabelled = publish(csv_env, tmp_path, kind='none', seed=1000 + kwargs['seed'])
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
        return tool('experiments.inference_update', dict(model_id=model_id,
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
    assert {'experiments.tables_list','experiments.csv_training_prepare'} <= offered(model)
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
    assert 'experiments.tables_list' in offered(cold)
    publish(csv_env, tmp_path, kind='regression', group='source')
    model = ScriptedModel(tool('experiments.tables_list', {}), end())
    events = run(app, owner, '只看看有哪些表', model)
    assert steps(events) == ['experiments.tables_list']
    assert 'experiments.tables_list' in offered(model)
    assert 'experiments.csv_training_prepare' in offered(model)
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
            return ChatResult(content='已完成训练，结果已归档。', finish_reason='stop')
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
    from test_single_loop_agent import say
    applied = next_step in ('edit', 'read', 'catalog', 'mixed', 'invalid')
    tail = [say('已建稿，后续配置待处理。')] if next_step=='text' else [follow]
    if applied or next_step=='stale':
        tail.append(say('核对完毕。'))
    model = ScriptedModel(tool('experiments.tables_list', {}), *before, prepare, *extra, *tail)
    events = list(stream(app, sid, body, model, request))
    assert len(model.requests) == 2 + len(before) + len(extra) + len(tail) and not model.responses, events[-1]
    assert steps(events).count('experiments.csv_training_prepare') == 1
    if next_step in ('mixed','catalog'):
        assert steps(events).count('preprocess.operators') == (2 if next_step=='catalog' else 1)
    if next_step == 'invalid':
        assert any(k=='step' and v['status']=='rejected' for k,v in events)
    if next_step == 'read':
        assert steps(events).count('experiments.draft_get') == 1
        assert 'experiments.draft_get' in {t['function']['name'] for t in model.requests[-1][1]}
    assert steps(events).count('experiments.draft_presentation') == 1 + int(applied), events[-1]
    record = base._read(sid)
    assert record['document']['csv_selection']['table_id'] == table
    assert record['revision'] == (2 if applied else 1)
    assert [p['op'] for p in record['document']['preprocessing']] == (['savgol','snv'] if applied else [])
    if applied:
        sg, snv = record['document']['preprocessing']
        assert (sg['window'], sg['polyorder'], sg['derivative'], snv['ddof']) == (5, 2, 0, 1)
    if next_step == 'fabricated':
        assert 'experiments.run' not in steps(events) and 'experiments.draft_update' not in steps(events)
        assert not base.study.latest(sid) and not record.get('experiment_id')
        assert not base.confirmation(sid, 'study')
    assert not base.tasks.latest(sid)
    replay = ScriptedModel()
    assert list(stream(app, sid, body, replay, request))[-1] == events[-1]
    assert not replay.requests and base._read(sid) == record
    if next_step in ('timeout', 'edit'):
        from test_experiment_conversation import machine_for
        from spectrumagent.agent.conversation import journal_messages
        from backend.database import connect_database

        # New registry and database connection, with the original exchange evicted.
        machine = machine_for(app, sid, replay)
        def compressed():
            return journal_messages(base.database, sid, budget=500, machine=machine)
        with connect_database(base.database) as db:
            progress = db.execute("SELECT phase,revision FROM agent_request_progress WHERE session_id=? AND request_id=?",
                                  (sid, request)).fetchone()
            # Preserve the preparation receipt separately from the last atomic edit.
            assert tuple(progress) == ('draft', record['revision'])
            assert db.execute("""SELECT json_extract(result_summary,'$.revision') FROM agent_step
                WHERE session_id=? AND status='ok' AND tool='experiments.csv_training_prepare'""",
                (sid,)).fetchall()==[(1,)]
        history = compressed()
        assert (body['content'] in str(history)) == (next_step == 'timeout'), history
        assert record['document']['test'] == {'kind': 'reserved'}
        token = record['review_turn']
        assert token and record['reviewed_revision'] == record['revision'] and record['review_sources_json']
        assert base.confirmation(sid, 'experiment') == ('experiment', record['revision'], token)
        assert record['run_status'] == 'idle' and not record['experiment_id']
        cards = [entry['result_summary'] for event, entry in events
                 if event == 'step' and entry['tool'] == 'experiments.draft_presentation']
        assert len(cards) == 1 + int(applied)
        assert cards[-1]['draft_ready'] and cards[-1]['draft_review_token'] == token
        assert 'experiments.run' not in steps(events) and not base.study.latest(sid)
        assert_private_training_history(record, history, model, tmp_path)
        recovery = list(stream(app, sid, {'recover_request_id':request}, replay, str(uuid4())))
        assert recovery[-1][0]=='done' and '没有再次建稿' in str(recovery[-1]), recovery[-1]
        assert f"第 {record['revision']} 版" in recovery[-1][1]['content']
        assert not replay.requests and base._read(sid)==record and not base.tasks.latest(sid)
        if next_step == 'timeout':
            with connect_database(base.database) as db:
                db.execute('UPDATE agent_request_progress SET stopped=1 WHERE session_id=? AND request_id=?', (sid,request))
            assert body['content'] not in str(compressed())


def assert_private_training_history(record, history, model, tmp_path):
    doc = record['document']
    assert model.requests
    for payload in (str(history), str([messages for messages, _ in model.requests])):
        for secret in (doc['train']['binding'], 'review_sources_json', 'draft_review_token',
                       'manifest_sha256', 'test_mask_hex', '8-0', 'PET', str(tmp_path), repr(str(tmp_path))[1:-1]):
            assert secret not in payload
        assert 'review_token' not in payload


def test_training_review_token_stays_local(csv_env, tmp_path, monkeypatch):
    from test_experiment_conversation import machine_for
    from test_model_planning import end
    from spectrumagent.agent.conversation import journal_messages
    from spectrumagent.data import DataError
    from spectrumagent.experiments import csv_training

    app, worker, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')
    csv_training.prepare_from_csv(base, worker.paths, sid, table)
    # The real presentation is journalled by the normal message loop.
    model = ScriptedModel(tool('experiments.draft_update', dict(expected_revision=1, test_usage='none')), end())
    events = run(app, sid, '本次明确不设测试集，只更新方案，先不要训练。', model)
    record = base._read(sid)
    card = step(events, 'experiments.draft_presentation')
    token = record['review_turn']
    assert isinstance(token, str) and token and card['draft_ready'] and card['draft_review_token'] == token
    assert record['revision'] == record['reviewed_revision'] == 2 and record['review_sources_json']
    assert base.confirmation(sid, 'experiment') == ('experiment', 2, token)
    reader = ScriptedModel(end())
    history = journal_messages(base.database, sid, budget=500, machine=machine_for(app, sid, reader))
    assert record['review_turn'] not in str(history)
    run(app, sid, '解释一下预处理的含义，不要执行。', reader)
    assert len(reader.requests) == 1 and token not in str(reader.requests) and token not in str(model.requests)
    assert_private_training_history(record, history, reader, tmp_path)
    base.invalidate_review(sid)
    assert not base.confirmation(sid, 'experiment')
    monkeypatch.setattr(base.service, 'acquire_compute', lambda: pytest.fail('unexpected compute'))
    with pytest.raises(DataError) as expired:
        base.tasks.submit_action(sid, str(uuid4()), revision=2, review_token=token)
    assert expired.value.code == 'EXPERIMENT_CONFIRMATION_REQUIRED'
    assert not base.tasks.latest(sid) and base._read(sid)['run_status'] == 'idle'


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

    def unavailable(*args, **kwargs):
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
    assert selection['split_seed'] == 0 and selection['test_fraction'] == 1/3
    assert not record['sources'] and record['document']['test'] == {'kind': 'reserved'}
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
    train, test = [json.loads(base.service.artifact(identifier, side + '_origins.json').read_text(encoding='utf-8'))
                   for side in ('train','test')]
    assert len(train) == 32 and len(test) == 16
    assert not {r['source'] for r in train} & {r['source'] for r in test}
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
        result = json.loads(archive.read('result.json'))
        assert result['run_id'] == run_id and 'metrics' not in result
        counts = result['files'][0]['row_counts']
        assert counts['spectrum_rows'] == result['files'][0]['classified'] == 48
        assert counts['matched_truth_rows'] == 0
        assert result['task_type'] == kind
        html = archive.read('report.html').decode()
        assert '48 行光谱' in html and '0 行匹配真值' in html
        assert '无匹配真值' in html and all(t not in html for t in ('准确率','RMSE','R²','混淆矩阵'))
        assert ('连续回归' in html) == (kind=='regression')


def test_archived_chat_prediction_and_exports_use_the_selected_model(csv_env, tmp_path):
    from backend.database import connect_database
    from spectrumagent import projects
    from spectrumagent.data import DataError
    from test_project_results import client

    app, original, base, model, table = inference_project(csv_env, tmp_path, 'classification')
    _, _, _, newer, _ = inference_project(csv_env, tmp_path, 'regression')
    assert model != newer
    sessions = app.state.agent_sessions
    sessions.archive(original)
    project = csv_env[2].project_id
    owner = sessions.create(project_id=project)['id']
    sessions.activate(owner)
    api = client(app)
    detail = api.get(f'/api/v1/agent/projects/{project}/results/experiment/{model}').json()
    assert detail['item']['session_archived'] and detail['data']['model']['model_id'] == model
    root = f'/api/v1/agent/sessions/{owner}/experiment-history/{model}'
    saved = api.get(root+'/result').json()
    assert saved['metrics'] == detail['data']['metrics'] == base.service.get(model)['metrics']
    html = api.get(root+'/export/report')
    bundle = api.get(root+'/export/bundle')
    assert html.status_code == bundle.status_code == 200
    assert saved['model']['csv_partition']['evaluation_scope'] == '同表留出测试'
    assert '同表留出测试' in html.content.decode()
    with ZipFile(BytesIO(bundle.content)) as z:
        assert z.read('report.html') == html.content
        assert json.loads(z.read('result.json'))['experiment_id'] == model
        assert json.loads(z.read('metrics.json')) == saved['metrics']
        assert z.read('config.json') == base.service.artifact(model, 'config.json').read_bytes()
        assert 'model.joblib' not in z.namelist()

    stub = ScriptedModel()

    def send(payload, request=None):
        events = list(stream(app, owner, {'ui_action':payload}, stub, request or str(uuid4())))
        assert not stub.requests
        return events

    def tasks():
        with connect_database(base.database) as db:
            assert not db.execute("SELECT 1 FROM agent_session_request WHERE session_id=? AND input_kind='content'",(owner,)).fetchone()
            return db.execute("SELECT run_id,model_id FROM experiment_inference_task WHERE session_id=?",(owner,)).fetchall()

    choose = dict(kind='inference_from_csv',table_id=table,model_id=model)
    events = send(choose)
    card = json.loads(step(events, 'experiments.inference_presentation')['inference_card_json'])
    snapshot = base.inference.read(owner)
    assert snapshot['document'] == {'model_id':model,'input':{'kind':'csv','table_ids':[table]}}
    assert card['ready'] and snapshot['revision'] == 1 and not snapshot['run_id'] and tasks() == []
    assert json.loads(card['raw'])['模型 SHA-256'] == saved['model']['sha256']
    for invalid in [dict(model_id=table), dict(table_id=model)]:
        with pytest.raises(DataError):
            base.inference.prepare_csv(owner, **{**dict(table_id=table,model_id=model), **invalid})
        assert base.inference.read(owner) == snapshot
    confirm = dict(kind='inference_confirm',revision=card['revision'],review_token=card['review_token'])
    send({**confirm, 'revision':card['revision']+1})
    assert tasks() == [] and base.inference.read(owner) == snapshot
    request = str(uuid4())
    run = step(send(confirm,request),'experiments.inference_run')['inference_run_id']
    assert wait(base.inference.service,model,run)['status']=='succeeded'
    send(confirm,request)
    send(confirm)
    assert tasks() == [(run,model)]
    prediction = api.get(root+f'/inferences/{run}/export')
    assert prediction.status_code == 200
    with ZipFile(BytesIO(prediction.content)) as z:
        result = json.loads(z.read('result.json'))
        assert result['run_id'] == run and result['model_id'] == model
        report = z.read('B-model-report.html').decode()
        assert 'B 训练模型报告' in report and model[:8] in report and run[:8] in report
        assert '无法评价精度' in report
        assert result['model_sha256'] == saved['model']['sha256']
        assert json.loads(z.read('config.json'))['input']['table_ids'] == [table]
        assert z.read('0.csv') == base.inference.service.artifact(model,run,'0.csv').read_bytes()
    store = projects.Projects(base.database)
    other = store.create('unrelated')['id']
    store.select(other)
    foreign = sessions.create(project_id=other)['id']
    assert api.get(f'/api/v1/agent/sessions/{foreign}/experiment-history/{model}/export/report').status_code != 200
    with pytest.raises(DataError):
        base.inference.prepare_csv(foreign, table, model)
    assert base.inference.read(foreign) is None


@pytest.mark.parametrize('first', ['classification', 'regression'])
def test_table_choice_and_truth(csv_env, tmp_path, first):
    import numpy as np
    second = 'regression' if first == 'classification' else 'classification'
    def train(kind):
        return inference_project(csv_env, tmp_path, kind, target_unit='g' if kind=='regression' else None)
    app, owner, base, model, table = train(first)
    def act(**payload):
        script = ScriptedModel()
        events = list(stream(app, owner, {'ui_action':payload}, script, str(uuid4())))
        assert not script.requests
        return events
    def choose(table_id, **kwargs):
        events = act(kind='inference_from_csv', table_id=table_id, **kwargs)
        assert 'experiments.inference_run' not in steps(events)
        assert 'experiments.inference_presentation' in steps(events), events[-1]
        return json.loads(step(events, 'experiments.inference_presentation')['inference_card_json'])
    assert choose(table)['ready']
    assert base.inference.read(owner)['document']['model_id'] == model
    act(kind='inference_cancel',revision=base.inference.read(owner)['revision'])
    *_, other, _ = train(second)
    card = choose(table)
    assert not card['ready'] and 'model_id' not in base.inference.read(owner)['document']
    choices = card['csv_input']['choices']['options']
    assert [c['goal'] for c in choices] == ['判断样品类别','预测y（g）']
    assert {c['model_id'] for c in choices} == {model, other}
    assert all(c['score'].startswith('同表留出测试') for c in choices)
    chosen = choose(table, model_id=model)
    assert chosen['ready'] and chosen['csv_input']['model_id'] == model
    wrong = publish(csv_env, tmp_path, seed=43, kind='none', quantity='absorbance')
    rejected = choose(wrong)
    assert not rejected['ready'] and not rejected['csv_input']['choices']['options']
    assert '反射率' in rejected['todo'] and '吸光度' in str(rejected)
    warning = choose(wrong, model_id=model)
    assert '不一致' in str(warning['groups']) and '未自动转换' in str(warning['groups'])
    assert base.inference.read(owner)['document']['input'] == dict(kind='csv',table_ids=[wrong])
    with_truth = publish(csv_env, tmp_path, seed=77, kind=first, target_unit='g' if first=='regression' else None)
    card = choose(with_truth, model_id=model)
    assert card['ready'] and '有匹配真值' in str(card['groups'])
    submitted = act(kind='inference_confirm',revision=card['revision'],review_token=card['review_token'])
    run_id = step(submitted,'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service, model, run_id)['status']=='succeeded'
    assert service.prepare_report(model,run_id)['ready']
    with ZipFile(BytesIO(service.export(model,run_id))) as z:
        report = z.read('report.html').decode()
        result = json.loads(z.read('result.json'))
        rows = list(csv.DictReader(z.read('0.csv').decode('utf-8-sig').splitlines()))
        scores = result['metrics']
        assert scores['n']==len(rows)==48 and scores['purpose']=='prediction'
        with np.load(BytesIO(z.read('0.npz'))) as data:
            pred, truth = data['prediction'], data['truth']
        if first=='regression':
            assert '准确率' not in report and '混淆矩阵' not in report and '预测y（g）' in report
            assert f'预测均值 {pred.mean():.6g} g' in report
            assert scores['rmse']==pytest.approx(np.sqrt(np.mean((pred-truth)**2)))
            assert [float(r['residual']) for r in rows]==pytest.approx(pred-truth)
            assert all(r['target_unit']=='g' for r in rows)
            assert 'residual' in z.read('predictions.csv').decode('utf-8-sig').splitlines()[0]
        else:
            assert '混淆矩阵' in report and 'RMSE' not in report
            assert scores['accuracy']==pytest.approx(np.mean(pred==truth))
            assert all(r['true_class']==result['classes'][str(truth[i])] for i,r in enumerate(rows))


@pytest.mark.parametrize('preset',[None, 'l2'])
def test_csv_new_chat_disconnect_keeps_study_and_replays_once(csv_env, tmp_path, preset):
    from backend.database import connect_database
    from spectrumagent.experiments.csv_training import prepare_from_csv

    app, worker, caller = csv_env
    sessions = app.state.agent_sessions
    base = app.state.agent_tools.experiment_dialogue
    source = caller.session_id
    sessions.activate(source)
    table = publish(csv_env, tmp_path, kind='regression', target_unit='%', group='source')
    prepare_from_csv(base, worker.paths, source, table, test_fraction=1/3)
    _, preview = base.study.prepare_structured(source, str(uuid4()), dict(
        folds=2, profiles=['raw'], normalizations=['none'], model_kinds=['plsr'],
        components_min=1, components_max=2), structured=True)
    original = base._read(source)
    key = str(uuid4())
    target = sessions.create(request_id=key, project_id=caller.project_id)['id']
    assert sessions.create(request_id=key, project_id=caller.project_id)['id'] == target != source
    sessions.activate(target)
    # The source draft has already reserved a holdout. A second draft must
    # neither consume those rows nor overwrite the study when it is rejected.
    denied = list(stream(app, target, dict(ui_action=dict(kind='csv_start_training',table_id=table)),
                         ScriptedModel(), str(uuid4())))
    assert any(k=='error' and v['code']=='MANAGED_HOLDOUT' for k,v in denied)
    assert not (base._read(target) or {}).get('document') and base._read(source)==original
    table = publish(csv_env, tmp_path, kind='regression', target_unit='%', group='source', seed=19)
    body = dict(ui_action=dict(kind='csv_start_training', table_id=table))
    if preset:
        body['ui_action']['preset']=preset
    model, rid = ScriptedModel(), str(uuid4())
    events = stream(app, target, body, model, rid)
    card = next(v['result_summary'] for k, v in events if k == 'step' and v['tool'] == 'experiments.draft_presentation')
    events.close()
    saved = base._read(target)
    assert saved['document']['preprocessing']==([dict(op='l2',epsilon=1e-12)] if preset else [])
    assert saved['revision'] == 1 and 'test' not in saved['document']
    assert saved['document']['csv_selection']['table_id'] == table and table[:8] in card['draft_summary']
    assert 'PLSR' in card['draft_summary'] and '%' in card['draft_summary']
    list(stream(app, target, body, model, rid))
    assert base._read(target) == saved and base._read(source) == original
    with connect_database(base.database) as db:
        assert base.study._active_preview(source, db)['id'] == preview['study_preview_id']
        assert not base.confirmations(target, db) and not base.study._active_preview(target, db)
    assert not model.requests and not base.tasks.latest(target) and not base.study.latest(target)


def test_csv_button_cannot_use_a_table_from_another_project(csv_env, tmp_path):
    from spectrumagent.projects import Projects

    app, worker, caller = csv_env
    table = publish(csv_env, tmp_path, group='source')
    projects = Projects(worker.database)
    other = projects.create('other')['id']
    projects.select(other)
    sessions = app.state.agent_sessions
    owner = sessions.create(project_id=other)['id']
    sessions.activate(owner)
    model = ScriptedModel()
    body = dict(ui_action=dict(kind='csv_start_training', table_id=table))
    events = list(stream(app, owner, body, model, str(uuid4())))
    base = app.state.agent_tools.experiment_dialogue
    assert events[-1][0] in ('error','clarify') and not model.requests
    assert not base._read(owner) and not base._read(caller.session_id)


def test_spectral_mismatch_replace_test_only(csv_env, tmp_path):
    from spectrumagent.experiments.csv_training import prepare_from_csv
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    train = publish(csv_env, tmp_path, group='source', unit='um')
    test = publish(csv_env, tmp_path, group='source', seed=29, quantity='absorbance')
    from spectrumagent.agent.tools.experiments import DraftUpdate
    from spectrumagent.data import DataError
    from spectrumagent.experiments.csv_training import split_csv
    revision = prepare_from_csv(base,worker.paths,owner,train)
    base.update(owner, DraftUpdate(expected_revision=revision, preprocessing=[dict(op='snv')]))
    old = base._read(owner)
    # Incompatible declarations must fail before reserving a table or changing the draft.
    with pytest.raises(DataError) as rejected:
        split_csv(base, worker.paths, owner, test_table_id=test)
    assert all(word in rejected.value.payload.detail for word in ('反射率','吸光度','不一致','更换测试表'))
    assert base._read(owner) == old
    good = publish(csv_env,tmp_path,group='source',seed=78)
    action = dict(kind='csv_start_training',table_id=train,test_table_id=good,revision=old['revision'])
    events = list(stream(app,owner,{'ui_action':action},ScriptedModel(),str(uuid4())))
    current = base._read(owner)
    assert current['revision']==old['revision']+1, events[-1]
    assert current['document']['csv_selection']['test_table_id']==good
    assert current['document']['model']==old['document']['model']
    assert current['document']['preprocessing']==old['document']['preprocessing']
    assert current['document']['preprocessing'][0]['op']=='snv'
    assert current['document']['csv_selection']['table_id']==train
    assert current['document']['train']['spectrum']['wavelength_unit']=='um'
    assert '不一致' not in step(events,'experiments.draft_presentation')['draft_summary']
    list(stream(app,owner,{'ui_action':action},ScriptedModel(),str(uuid4())))
    assert base._read(owner)['revision']==current['revision']


def test_same_goal_models_and_spectral_evidence(csv_env,tmp_path):
    from spectrumagent.experiments.csv_inference import matching_truth, model_conflict
    from spectrumagent.experiments.csv_training import spectrum_conflict
    from spectrumagent.experiments.schema import ExperimentConfig
    from spectrumagent.project_results import training_name
    app, owner, base, first, table = inference_project(csv_env,tmp_path,'regression',target_unit='g')
    _, _, _, second, _ = inference_project(csv_env,tmp_path,'regression',target_unit='g',seed=90)
    base.inference.prepare_csv(owner,table)
    view = base.inference.presented(owner,str(uuid4()))
    assert not view['ready']
    options = view['presentation']['csv_input']['choices']['options']
    assert {o['model_id'] for o in options} == {first,second}
    assert all(o['kind']=='PLSR' and 'RMSE' in o['score'] and o['goal']=='预测y（g）' for o in options)
    meta = base.service.archive.model_metadata(first)
    values = meta['spectrum']
    assert spectrum_conflict(values, dict(values,wavelength_unit='um')) == ''
    assert '缩放' in spectrum_conflict(dict(values,scale=1), dict(values,scale=100))
    assert '数值单位' in spectrum_conflict(dict(values,unit='%'),dict(values,unit='1'))
    different = publish(csv_env,tmp_path,kind='regression',target_unit='mg',seed=120)
    assert matching_truth(base.data_profiles.csv_store.read(different,cache=False),meta) is None
    assert '重复变换' in model_conflict(dict(meta,preprocessing=[dict(op='absorbance')]),dict(values,quantity='absorbance'))
    cfg = base.service.get(first)['config']
    for role in ('train', 'test'):
        cfg[role]['spectrum'].update(stage='absorbance',quantity='absorbance')
    cfg['preprocessing']=[dict(op='absorbance')]
    with pytest.raises(ValidationError, match='已声明为吸光度'):
        ExperimentConfig.model_validate_json(json.dumps(cfg))
    assert [training_name(dict(task_type=k)) for k in ('classification','regression',None)] == [
        '分类训练任务','回归训练任务','训练任务']


def test_archived_result_then_lookup_without_prediction(csv_env, tmp_path):
    from test_single_loop_agent import say
    app, owner, base, model_id, table = inference_project(csv_env, tmp_path, 'classification')
    before = base._read(owner)
    model = ScriptedModel(tool('experiments.explain_result', dict(experiment_id=model_id, topic='result')),
                          tool('experiments.tables_list', {}),
                          tool('experiments.inference_inspect', dict(source_ref=table)),
                          say('已核对输入，未执行预测。'))
    events = run(app, owner, '查看刚才训练的模型效果，再看看哪些数据可以用来预测，先不要执行。', model)
    assert steps(events) == ['experiments.explain_result', 'experiments.tables_list', 'experiments.inference_inspect']
    facts = json.loads(step(events, 'experiments.explain_result')['facts_json'])
    assert facts['experiment_id'] == model_id and facts['task_type'] == 'classification'
    assert {'accuracy', 'macro_f1'} <= facts['metrics']['test'].keys()
    assert facts['metrics']['test']['csv_group_kind'] == 'source'
    assert step(events, 'experiments.inference_inspect')['source_ref'] == table
    wire = json.loads(model.requests[-1][0][-1]['content'])
    assert wire['source_ref'] == table and wire['csv_column_count'] == 98
    assert 'csv_columns_json' not in wire
    assert table in step(events, 'experiments.tables_list')['tables_json']
    assert base._read(owner) == before and base.inference.read(owner) is None
    assert not base.inference.service.has_active(owner)
    from backend.database import connect_database
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM experiment_inference_task WHERE session_id=?', (owner,)).fetchone()
        assert db.execute('SELECT count(*) FROM experiment_task WHERE session_id=?', (owner,)).fetchone()[0] == 1

    def use_archive(messages):
        archive = json.loads(messages[-1]['content'])['item_1_experiment_id']
        assert archive == model_id
        return tool('experiments.inference_update', dict(model_id=archive, input=dict(kind='csv', table_ids=[table])))

    followup = ScriptedModel(tool('experiments.history_list', {}), use_archive)
    events = run(app, owner, '核对归档后就用这个模型和刚才那张表配好预测，先不要跑。', followup)
    verify_inference_review(events, owner, base, model_id, table)
    assert base._read(owner) == before


def test_prediction_picker_filters_reserved_table_and_requires_confirmation(csv_env, tmp_path):
    app, owner, base, model, table = inference_project(csv_env, tmp_path, 'classification')
    stub = ScriptedModel()
    events = run(app, owner, '预测新数据', stub)
    card = json.loads(step(events, 'experiments.prediction_options')['prediction_options_json'])
    assert card['model_id'] == model and [c['id'] for c in card['choices']] == [table]
    assert '留出' in str(card['rejected']) and base.inference.read(owner) is None
    pick = dict(kind='inference_from_csv', model_id=model, table_id=table)
    selected = list(stream(app, owner, {'ui_action':pick}, stub, str(uuid4())))
    review = json.loads(step(selected, 'experiments.inference_presentation')['inference_card_json'])
    assert review['csv_summary']['rows'] > 0 and review['csv_summary']['matched'] == 0
    assert review['ready'] and review['review_token'] and base.inference.read(owner)['run_id'] is None
    assert not stub.requests
