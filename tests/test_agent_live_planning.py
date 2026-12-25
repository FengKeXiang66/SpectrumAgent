"""Opt-in replay through the configured desktop gateway, using synthetic projects only."""
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from spectrumagent.agent import credential_store, llm
from test_csv_unified_workflow import publish
from test_experiment_edit_review import application, csv_env, run, steps, training, workspace
from test_model_planning import ScriptedModel, stream


@pytest.fixture(scope='module')
def call_budget():
    # Per pytest invocation. Each scenario still has its own project and credentials.
    return {'remaining':int(os.environ.get('SPECTRUM_AGENT_LIVE_CALL_LIMIT', '60'))}


@pytest.fixture
def live_model(csv_env, monkeypatch, call_budget):
    root = Path(os.environ['SPECTRUM_AGENT_LIVE_ROOT'])
    database = csv_env[0].state.experiments.paths.database
    assert llm.restore_settings(database, root), 'Missing desktop settings or unexpected test configuration'
    settings = llm.read_settings(database)
    assert settings.egress_enabled and settings.model and settings.base_url
    monkeypatch.setattr(llm._credentials, 'key', credential_store.load(root) or '')
    assert llm.has_api_key(), 'Desktop credential unavailable'
    from backend.database import connect_database

    class MeteredClient(llm.OpenAICompatibleClient):
        def chat(self, *args, **kwargs):
            if call_budget['remaining'] <= 0:
                pytest.fail('Configured live planning call budget exhausted')
            call_budget['remaining'] -= 1
            try:
                return super().chat(*args, **kwargs)
            finally:
                with connect_database(database) as db:
                    row = db.execute("""SELECT status,http_status,prompt_tokens,completion_tokens,total_tokens
                        FROM llm_call WHERE id=?""", (self.last_audit_id,)).fetchone()
                if row:
                    print('provider_usage', json.dumps(dict(zip(
                        ('status','http','input','output','total'), row))), flush=True)
                    if row[1] in (401, 402, 403, 429):
                        call_budget['remaining'] = 0
    try:
        yield MeteredClient(database)
    finally:
        with connect_database(database) as db:
            rows = db.execute("""SELECT model,status,error,count(*),count(total_tokens),
                               sum(prompt_tokens),sum(completion_tokens),sum(total_tokens)
                               FROM llm_call GROUP BY model,status,error""").fetchall()
        print('live_usage model/status/error/calls/metered/input/output/total',
              [tuple(row) for row in rows], flush=True)


pytestmark = pytest.mark.skipif(not os.getenv('SPECTRUM_AGENT_LIVE_ROOT'), reason='requires configured desktop gateway')


@pytest.mark.parametrize('kind', ['classification', 'regression'])
def test_live_inference_review(csv_env, tmp_path, live_model, kind):
    from test_agent_csv_chain import inference_project, verify_inference_review
    app, owner, base, model_id, table = inference_project(csv_env, tmp_path, kind)
    before = base._read(owner)
    events = run(app, owner, '用这个会话刚训好的模型，给项目里没带目标值的那张光谱表准备一份推理方案。先别跑。', live_model)
    assert 'experiments.tables_list' in steps(events)
    verify_inference_review(events, owner, base, model_id, table)
    assert base._read(owner) == before


@pytest.mark.parametrize('kind', ['classification', 'regression'])
def test_live_csv_roundtrip(csv_env, tmp_path, live_model, kind):
    """Real model for planning, explicit UI decisions for execution, disposable data only."""
    from test_agent_csv_chain import verify_inference_review
    from test_csv_unified_workflow import step, wait_task, wait
    from zipfile import ZipFile
    from io import BytesIO
    import csv

    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, kind=kind, group='source')
    def ask(text):
        events = run(app, owner, text, live_model)
        print(kind, events[-1][0], steps(events), flush=True)
        assert events[-1][0] in {'clarify', 'done'}
        return events

    def confirm(action, revision, token):
        body = {'ui_action': dict(kind=action, revision=revision, review_token=token)}
        return list(stream(app, owner, body, ScriptedModel(), str(uuid4())))

    initial = ask('用项目里的带目标光谱表准备训练，按来源分组随机抽三分之一做测试，种子0。只建稿。')
    assert steps(initial).count('experiments.csv_training_prepare') == 1
    before = base._read(owner)
    selection = before['document']['csv_selection']
    assert selection['table_id'] == table and selection['group_kind'] == 'source'
    assert selection['split_counts'] == {'train':32, 'test':16}
    assert json.loads((Path(before['sources']['S1']).parent/'manifest.json').read_text(encoding='utf-8'))['seed'] == 0
    update = ask('沿用划分，训练前加SG平滑，窗口5二阶，再做SNV。其他不变。')
    assert steps(update).count('experiments.draft_update') == 1 and not base.tasks.latest(owner)
    ready = base._read(owner)
    assert ready['document']['csv_selection'] == selection
    sg, snv = ready['document']['preprocessing']
    assert (sg['op'], sg['window'], sg['polyorder'], sg['derivative'], snv['op']) == ('savgol', 5, 2, 0, 'snv')
    assert ready['review_turn'] and base.confirmation(owner, 'experiment') == ('experiment', ready['revision'], ready['review_turn'])
    accepted = confirm('experiment_confirm', ready['revision'], ready['review_turn'])
    task = wait_task(base.tasks, owner, step(accepted, 'experiments.run')['experiment_task_id'])
    assert task['status'] == 'succeeded'
    model_id = task['experiment_id']
    assert base.service.get(model_id)['status'] == 'succeeded'
    unseen = publish(csv_env, tmp_path, kind='none', seed=36)
    preview = ask('刚又加了一张没有目标值的表，查一下并用刚才本会话训练好的模型给它配个推理方案，等我确认再算。')
    card = verify_inference_review(preview, owner, base, model_id, unseen)
    submitted = confirm('inference_confirm', card['revision'], card['review_token'])
    run_id = step(submitted, 'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service, model_id, run_id)['status'] == 'succeeded'
    output = BytesIO()
    service.export(model_id, run_id, output=output)
    with ZipFile(output) as archive:
        assert json.loads(archive.read('result.json'))['run_id'] == run_id
        rows = list(csv.DictReader(archive.read('0.csv').decode('utf-8-sig').splitlines()))
        assert len(rows) == 48 and all(row['class_name' if kind == 'classification' else 'prediction'] for row in rows)


@pytest.mark.parametrize('kind', ['classification', 'regression'])
def test_live_table_partition(csv_env, tmp_path, live_model, kind):
    app, worker, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, kind=kind, group='source')
    text = '看看项目里有哪张带目标的光谱表，用它建训练草稿，按已有来源组随机留三分之一测试，种子设 0。先别训练。'
    events = run(app, owner, text, live_model)
    print(kind, events[-1][0], steps(events), flush=True)
    assert 'experiments.tables_list' in steps(events)
    assert steps(events).count('experiments.csv_training_prepare') == 1
    record = base._read(owner)
    draft = record['document']
    assert draft['csv_selection']['table_id'] == table
    assert draft['csv_selection']['split_counts'] == {'train': 32, 'test': 16}
    manifest = Path(record['sources']['S1']).parent / 'manifest.json'
    assert json.loads(manifest.read_text(encoding='utf-8'))['seed'] == 0
    assert draft.get('task_type', 'classification') == kind and base.tasks.latest(owner) is None


@pytest.mark.parametrize('turns', [
    ('添加SG平滑和SNV预处理', '波长间隔5nm，SG窗口5，阶数2', '范围改成1000到1600'),
    ('咱把谱线先做个SG平滑再来个SNV', '每隔五纳米取一点，窗口用5，多项式二阶', '波长就留1000至1600纳米这截'),
])
def test_live_grid_sg_snv(training, live_model, turns):
    app, owner, base = training
    before = base._read(owner)
    calls = []
    for number, message in enumerate(turns, 1):
        events = run(app, owner, message, live_model)
        calls.extend(steps(events))
        kind, payload = events[-1]
        print(number, kind, payload.get('code'), steps(events), flush=True)
        assert kind in {'done', 'clarify'}, (number, kind, payload.get('code'))
        assert base.tasks.latest(owner) is None
    after = base._read(owner)
    assert after['revision'] > before['revision'] and 'experiments.draft_update' in calls
    doc = after['document']
    assert doc['wavelengths_nm'] == list(range(1000, 1601, 5))
    sg, snv = doc['preprocessing']
    assert (sg['op'], sg['window'], sg['polyorder'], sg['derivative'], sg['delta_nm']) == ('savgol', 5, 2, 0, 5)
    assert snv['op'] == 'snv' and doc['model'] == before['document']['model']
    assert not doc.get('test')


def test_live_switch_and_correct(training, live_model):
    """A detour or a negated instruction must not edit the reviewed pipeline."""
    app, owner, base = training
    first = run(app, owner, '把波长重采样成1000到1600nm，每5nm一点，接着SG平滑窗口5阶数2、SNV。只配方案。',
                live_model)
    assert steps(first).count('experiments.draft_update') == 1
    original = base._read(owner)
    assert original['document']['wavelengths_nm'] == list(range(1000, 1601, 5))
    sg, snv = original['document']['preprocessing']
    assert (sg['op'], sg['window'], sg['polyorder'], snv['op']) == ('savgol', 5, 2, 'snv')
    other = run(app, owner, '先不要改窗口，也别训练。插一句，工作台里现在导入了几张原图？', live_model)
    assert {'workspace.current', 'datasets.list'} & set(steps(other))
    assert base._read(owner) == original and base.tasks.latest(owner) is None
    last = run(app, owner, '回到那个训练草稿，SG窗囗改9，哦写错了，用7，别的照旧。', live_model)
    assert steps(last).count('experiments.draft_update') == 1
    updated = base._read(owner)
    assert updated['revision'] == original['revision'] + 1
    assert updated['document']['preprocessing'] == [dict(sg, window=7), snv]
    for key in ('model', 'wavelengths_nm', 'csv_selection'):
        assert updated['document'][key] == original['document'][key]
    assert base.tasks.latest(owner) is None


@pytest.mark.parametrize('goal', [
    '查一下项目带标签的表，按来源分组留三分之一作测试，种子0。建稿后继续配置SG窗口5二阶，再SNV。先别训练。',
    '瞅瞅那张有目标的光谱表，照来源分，三分之一留着测，随机种子就0。把训练稿配好，先SG平滑五点二阶再SNV，别开跑。',
])
def test_live_compound(csv_env, tmp_path, live_model, goal):
    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env,tmp_path,group='source')
    request = str(uuid4())
    events = list(stream(app,owner,{'content':goal},live_model,request))
    print('compound', steps(events), events[-1][0], flush=True)
    record = base._read(owner)
    assert not base.tasks.latest(owner)
    assert steps(events).count('experiments.csv_training_prepare') == 1
    assert steps(events).count('experiments.draft_update') == 1
    assert record['revision'] == 2 and record['review_turn']
    selection = record['document']['csv_selection']
    assert selection['table_id']==table and selection['group_kind']=='source'
    assert selection['split_counts']=={'train':32, 'test':16}
    assert json.loads((Path(record['sources']['S1']).parent/'manifest.json').read_text(encoding='utf-8'))['seed']==0
    sg, snv = record['document']['preprocessing']
    assert (sg['op'],sg['window'],sg['polyorder'],sg['derivative'],snv['op'])==('savgol',5,2,0,'snv')
    replay = ScriptedModel()
    assert list(stream(app,owner,{'content':goal},replay,request))[-1] == events[-1]
    assert not replay.requests and base._read(owner)==record


def test_live_envi_plastic(csv_env, tmp_path, live_model):
    from test_agent_envi_chain import roundtrip
    roundtrip(csv_env,tmp_path,False,planner=live_model)


@pytest.mark.parametrize('fault', ['timeout', 'parameter', 'wrong_tool', 'text_only', 'false_completion'])
def test_live_recovery_after_injected_fault(csv_env, tmp_path, live_model, fault):
    """Controlled failures, real recovery. Never count injected replies as provider calls."""
    return recovery_scenario(csv_env, tmp_path, live_model, fault)


def recovery_scenario(csv_env, tmp_path, live_model, fault):
    from test_model_planning import tool
    app, _, caller = csv_env
    owner = caller.session_id
    app.state.agent_sessions.activate(owner)
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')

    def interrupt(messages):
        assert base._read(owner)['revision'] == 1
        if fault == 'timeout':
            raise llm.LLMError('LLM_TIMEOUT', 'timeout', 'synthetic timeout')
        if fault == 'parameter':
            return tool('experiments.draft_update', {'expected_revision':1, 'preprocessing':'invalid'})
        if fault == 'wrong_tool':
            return tool('experiments.draft_cancel', {})
        return llm.ChatResult(content='已经完成训练并归档。' if fault=='false_completion' else '下面可以配置预处理。',
                              finish_reason='stop')

    # Reproduce a fault at a known boundary without depending on provider randomness.
    setup = ScriptedModel(tool('experiments.tables_list', {}), tool('experiments.csv_training_prepare', {
        'table_id':table, 'test_fraction':1/3, 'seed':0, 'continue_planning':True}), interrupt)
    if fault in ('parameter','text_only','false_completion'):
        setup.responses.append(interrupt)
    body = {'content':'用这张表按来源留三分之一测试，种子0，建稿后加SG平滑窗口5二阶和SNV，不要训练。'}
    request = str(uuid4())
    interrupted = list(stream(app,owner,body,setup,request))
    assert not setup.responses
    assert '已经完成训练并归档' not in str(interrupted)
    saved = base._read(owner)
    assert saved['active'] and saved['revision']==1 and saved['document']['preprocessing']==[]
    assert not base.tasks.latest(owner)
    audit = list(stream(app,owner,{'recover_request_id':request},ScriptedModel(),str(uuid4())))
    assert '没有再次建稿' in str(audit) and base._read(owner)==saved
    resumed = run(app,owner,'按刚才说的继续把预处理配完，保留原来的划分，别运行。',live_model)
    print('hybrid_recovery', fault, steps(resumed), resumed[-1][0], flush=True)
    assert 'experiments.csv_training_prepare' not in steps(resumed)
    assert steps(resumed).count('experiments.draft_update')==1
    final = base._read(owner)
    assert final['revision']==2 and final['review_turn']!=saved['review_turn']
    assert final['document']['csv_selection']==saved['document']['csv_selection']
    sg,snv = final['document']['preprocessing']
    assert (sg['op'],sg['window'],sg['polyorder'],sg['derivative'],snv['op'])==('savgol',5,2,0,'snv')
    assert not base.tasks.latest(owner)
