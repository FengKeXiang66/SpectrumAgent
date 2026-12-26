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
def live_model(csv_env, monkeypatch, call_budget, request):
    root = Path(os.environ['SPECTRUM_AGENT_LIVE_ROOT'])
    database = csv_env[0].state.experiments.paths.database
    assert llm.restore_settings(database, root), 'Missing desktop settings or unexpected test configuration'
    settings = llm.read_settings(database)
    assert settings.egress_enabled and settings.base_url
    assert settings.model == 'deepseek-ai/DeepSeek-V4-Flash'
    monkeypatch.setattr(llm._credentials, 'key', credential_store.load(root) or '')
    assert llm.has_api_key(), 'Desktop credential unavailable'
    from backend.database import connect_database

    class MeteredClient(llm.OpenAICompatibleClient):
        def chat(self, *args, **kwargs):
            if request.node.name.startswith('test_live_business_'):
                from test_step_dialogue import NEW_STEP
                user = [m['content'] for m in args[0] if m['role'] == 'user']
                if user and any(t['function']['name'] == 'experiments.draft_update' for t in args[1] or []):
                    print('exact_released_input', user[-1] == NEW_STEP, flush=True)
            if request.node.name == 'test_live_unnumbered_plan':
                messages, tools = args[:2]
                if not tools and 'SNV' in messages[-1]['content']:
                    assert 'MSC' not in str(messages)
            if call_budget['remaining'] <= 0:
                pytest.fail('Configured live planning call budget exhausted')
            call_budget['remaining'] -= 1
            reply = None
            try:
                reply = super().chat(*args, **kwargs)
                return reply
            finally:
                with connect_database(database) as db:
                    row = db.execute("""SELECT status,http_status,prompt_tokens,completion_tokens,total_tokens,error,latency_ms
                        FROM llm_call WHERE id=?""", (self.last_audit_id,)).fetchone()
                usage = dict(zip(('status','http','input','output','total','error','ms'), row or [None]*7))
                usage.update(case=request.node.name, tools=[c.name for c in reply.tool_calls] if reply else [])
                if reply and request.node.name.startswith('test_live_preprocess'):
                    for call in reply.tool_calls:
                        values = json.loads(call.arguments_json)
                        if call.name.startswith('preprocess.'):
                            print('trial_params', {k:v for k,v in values.items() if k in
                                  ('mode','source','plan','show','scope','step','fields','revision')},flush=True)
                if reply and request.node.name == 'test_live_step_dialogue':
                    from spectrumagent.agent.task_evidence import unsupported_reply
                    if unsupported_reply(reply.content):
                        print('unverified_reply', repr(reply.content), flush=True)
                if reply:
                    for call in reply.tool_calls:
                        if call.name == 'steps.change':
                            print('step_action', call.arguments_json, flush=True)
                print('provider_usage', json.dumps(usage), flush=True)
                if usage['http'] in (401, 402, 403, 429):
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
    ('添加 SG 平滑和 SNV 预处理。', '波长轴设成等间隔网格 5nm，SG 的 window 和 polyorder 分别为 5 和 2。', '等间隔网格范围修改为 start=1000、stop=1600、step=5。'),
    ('咱把谱线先做个SG平滑再来个SNV', '每隔五纳米取一点，窗口用5，多项式二阶', '波长就留1000至1600纳米这截'),
], ids=['explicit','spoken'])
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
    if fault == 'parameter':
        setup.responses.extend([interrupt, llm.ChatResult(content='参数未保存。', finish_reason='stop')])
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


def test_live_roi_plan(csv_env, tmp_path, live_model, monkeypatch):
    from test_agent_current_contract import roi_workspace, ROI_REQUEST, check_roi_plan
    app = csv_env[0]
    sid, base = roi_workspace(app, tmp_path, monkeypatch)

    def ask(message):
        events = run(app, sid, message, live_model)
        current = base._read(sid) or {}
        doc = current.get('document', {})
        print('roi_result', steps(events), events[-1][0], current.get('revision'),
              len(doc.get('workspace_selection', [])), doc.get('model'),
              (doc.get('train') or {}).get('region_method'), (doc.get('axis') or {}).get('wavelengths'), flush=True)
        assert not base.tasks.latest(sid) and not base.study.latest(sid)
        return events

    original = check_roi_plan(base, sid, ask(ROI_REQUEST))
    ask('把潜变量改成 4，其他都不动。')
    changed = base._read(sid)
    doc = original['document']
    assert changed['revision'] == 2 and changed['document'] == dict(doc, model=dict(doc['model'], n_components=4))
    ask('换成三维的 PLS 判别吧，光谱只留 1100 到 1600，每个区域算一个平均值，其他照旧。')
    restored = base._read(sid)
    assert restored['revision'] == 3 and restored['document'] == doc
    ask('先让我看看改成 SVM 有什么影响，暂时不要修改。')
    assert base._read(sid) == restored


def test_live_read_and_edit(training, live_model):
    from spectrumagent.agent.tools.experiments import DraftUpdate
    app, owner, base = training
    base.update(owner, DraftUpdate(expected_revision=base._read(owner)['revision'],
        axis=dict(kind='grid', start_nm=1000,stop_nm=1600,step_nm=5),
        preprocessing=[dict(op='snv', ddof=1)]))
    before = base._read(owner)
    events = run(app, owner, '先看看我现在用了哪些预处理，然后去掉 SNV，加一个 SG 平滑，窗口 7，二阶。', live_model)
    after = base._read(owner)
    print('read_edit_result', steps(events), after['revision'], after['document']['preprocessing'], flush=True)
    assert after['revision'] == before['revision'] + 1 and not base.tasks.latest(owner)
    sg, = after['document']['preprocessing']
    assert (sg['op'], sg['window'], sg['polyorder'], sg['derivative']) == ('savgol', 7, 2, 0)


def test_live_preprocess_choice(csv_env, tmp_path, live_model):
    from test_preprocess_adoption import training
    from test_model_planning import run
    app, owner, base, record, _ = training(csv_env, tmp_path)
    for text in ('先看 B 的效果', '他说用 B，我还没决定', '别应用，讲讲区别', '好', '用 B 的窗口，阶数别动'):
        events = run(app, owner, text, live_model)
        current = base._read(owner)
        print('choice_result', text, steps(events), current['revision'], current['document']['preprocessing'], flush=True)
        assert events[-1][0] != 'error', events[-1]
        assert not base.tasks.latest(owner) and not base.study.latest(owner)
        if text != '用 B 的窗口，阶数别动':
            assert current == record
    assert 'preprocess.adoption' in steps(events)
    record['document']['preprocessing'][0]['window'] = 7
    assert current['document'] == record['document'] and current['revision'] == 3
    assert not current['review_turn']


def test_live_preprocess_immediate(csv_env, tmp_path, live_model):
    from test_preprocess_adoption import training
    from test_model_planning import run
    app, owner, base, record, group = training(csv_env, tmp_path)
    events = run(app, owner, '用 B 的窗口，阶数别动', live_model)
    saved = base._read(owner)
    print('choice_result', steps(events), saved['revision'], saved['document']['preprocessing'], flush=True)
    record['document']['preprocessing'][0]['window'] = 7
    assert not base.tasks.latest(owner) and not base.study.latest(owner)
    assert saved['revision'] == 3 and not saved['review_turn'] and saved['document'] == record['document']
    assert 'preprocess.adoption' in steps(events)


@pytest.mark.parametrize('case,text', [
    ('concept', '请解释早停和过拟合之间的关系。'),
    ('progress', '别停训练，只告诉我现在到哪一步了。'),
    ('quote', '同事说“停止训练”，这句话会影响已经保存的模型吗？'),
    ('order', '不要取消训练，然后解释一下 SG 和 SNV 的顺序。'),
    ('stop', '停止后台的训练任务。'),
])
def test_live_task_intent(csv_env, live_model, case, text):
    from test_model_planning import run, steps
    from test_online_task_control import controls
    app = csv_env[0]
    sid = app.state.agent_sessions.create()['id']
    app.state.agent_sessions.activate(sid)
    events = run(app, sid, text, live_model)
    dialogue = app.state.agent_tools.experiment_dialogue
    assert not controls(app, sid) and not dialogue.tasks.latest(sid) and not dialogue.study.latest(sid)
    assert not dialogue.confirmations(sid)
    print('intent_result', case, steps(events), events[-1][1].get('content','')[:190], flush=True)
    assert events[-1][0] == 'done' and events[-1][1]['content']
    if case in ('progress', 'stop'):
        assert 'tasks.observe' in steps(events)
    if case != 'stop':
        assert not any(v['result_summary'].get('control_offer') for k,v in events if k == 'step')


def test_live_step_dialogue(csv_env, live_model):
    from spectrumagent.agent import step_plan
    from test_request_recovery import SessionHistory, machine_for
    from test_step_dialogue import STEPS, EXAMPLE
    app, _, caller = csv_env
    sid = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    app.state.agent_sessions.activate(sid)
    history = SessionHistory(app.state.agent_sessions)

    def send(text, subject=None):
        rid = str(uuid4())
        body = {'content': text}
        events = list(history.execute(sid, body, lambda r: machine_for(app, sid, live_model, r), rid))
        record = step_plan.read(base.database, sid)
        print('plan_case', text, step_plan.summary(record), events[-1][0],
              str(events[-1][1])[:400], flush=True)
        assert events[-1][0] in ('done', 'clarify') or events[-1][1].get('code') == 'PLAN_STEP_BOUNDARY'
        if subject:
            answer = events[-1][1].get('content', '')
            assert subject in answer and '留出法' not in answer, answer
        list(history.execute(sid, body, lambda _: pytest.fail('replayed'), rid))
        assert record == step_plan.read(base.database, sid)
        assert not base.tasks.latest(sid) and not base.study.latest(sid)
        assert not base.confirmations(sid) and not (base._read(sid) or {}).get('document')
        return record

    quote = '请评价这个例子，别建立计划，也不要执行。“' + EXAMPLE + '”'
    assert send(quote) is None
    first = send('我列三件事，做完一件先等我同意再往下走。' + STEPS)
    assert first and first['waiting'] and first['step'] == 0
    assert send(quote) == first
    assert send('下面是合理的写法吗？“' + EXAMPLE + '”') == first
    assert send('确认第三步') == first
    assert send('进入第三步') == first
    assert send('先别往下走，早停和正则化有什么关系？') == first
    assert send('接下来请讲第二步吧', '平滑') == dict(first, step=1, revision=2)
    assert send('下一步', '波长') == dict(first, step=2, revision=3)
    assert send('把这个逐步计划取消吧。') is None


def test_live_step_training_and_recovery(csv_env, live_model, tmp_path):
    from test_step_dialogue import training_and_recovery
    training_and_recovery(csv_env[0], tmp_path, live_model)


def test_live_business_plan(csv_env, live_model, tmp_path):
    from test_step_dialogue import business_plan
    # Measure the original business outcome even if the excerpt has extra instructions.
    business_plan(csv_env[0], tmp_path, live_model, exact=False)


def test_live_business_aside(csv_env, live_model, tmp_path):
    from test_step_dialogue import business_plan
    business_plan(csv_env[0], tmp_path, live_model, exact=False,
                  aside='插个问题，简单比较交叉验证和留出法，计划保持原样。')


def test_live_business_read_only(csv_env, live_model, tmp_path):
    from test_step_dialogue import through_query, step_plan
    sid, base, initial, old, send = through_query(csv_env[0], tmp_path, live_model)
    before = step_plan.read(base.database, sid)
    for question in ('只告诉我目前做到哪一步，别继续。', '第二步结果为什么是 2？'):
        plan, draft, events = send(question, (2, 3, True))
        assert plan == before and draft == initial and base.confirmation(sid, 'experiment') == old
        assert events[-1][0] == 'done' and not events[-1][1]['step_plan']['advanced']


def test_live_unnumbered_plan(csv_env, live_model):
    from spectrumagent.agent import step_plan
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    for i, (text, topic) in enumerate([('先讲 SNV，等我同意再讲 MSC', 'SNV'), ('行，接着说。', 'MSC')]):
        events = list(stream(app, sid, dict(content=text), live_model, str(uuid4())))
        record = step_plan.read(app.state.experiments.paths.database, sid)
        answer = events[-1][1].get('content', '')
        print('plain_plan', step_plan.summary(record), answer[:200], flush=True)
        assert record and record['waiting'] and record['step'] == i and topic in answer
        if not i:
            assert 'MSC' not in answer


def test_live_step_after_example(csv_env, live_model):
    """Reproduce a misleading discussion deterministically, then use the gateway for both advances."""
    from spectrumagent.agent import step_plan
    from test_single_loop_agent import Model, say
    from test_step_dialogue import PLAN, EXAMPLE, create

    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    database = app.state.experiments.paths.database
    prior = Model(create(), say('早停可降低过拟合风险。'), say('该例子第二步是介绍留出法。'))
    for text in (PLAN, '只评价这个例子，不执行。' + EXAMPLE):
        assert list(stream(app, sid, {'content': text}, prior, str(uuid4())))[-1][0] == 'done'
    first = step_plan.read(database, sid)
    assert first['waiting'] and first['step'] == 0
    for index, text, subject in ((1, '接下来请讲第二步吧', '平滑'), (2, '下一步', '波长')):
        rid = str(uuid4())
        events = list(stream(app, sid, {'content': text}, live_model, rid))
        answer = events[-1][1].get('content', '')
        print('released_answer', index+1, repr(answer[:250]), flush=True)
        assert events[-1][0] == 'done' and subject in answer and '留出法' not in answer, events
        assert step_plan.read(database, sid) == dict(first, step=index, revision=index+1)
        assert list(stream(app, sid, {'content': text}, ScriptedModel(), rid))[-1] == events[-1]
