"""A real imported three-class table and the same goal for offline and live tests."""
import csv
import io
from uuid import uuid4
import numpy as np
from test_csv_primary_store import mapping, external, commit
from test_experiment_edit_review import application, workspace, csv_env
from test_model_planning import stream
from test_single_loop_agent import Model, say, tool

A='帮我把项目里这几个产地的黄芪光谱表建一个分类训练方案，预处理比较一下 SG 一阶导和 SNV，模型试试收缩 LDA 和 SVM，按 2/3 训练、1/3 独立测试划分，先配好方案并预检能不能跑，正式训练或寻优前等我确认。'
WHY='为什么测试集不能参与交叉验证？'
B='算了，预处理只用 SNV 吧，模型只保留收缩 LDA，改完告诉我现在的参数'

def astragalus(env,tmp_path):
    app,_,caller=env
    app.state.agent_sessions.activate(caller.session_id)
    axis=np.arange(1100.,1500.,5.)
    features=[f'b{i}' for i in range(len(axis))]
    config=mapping(target='classification')
    config.update(feature_columns=features,sample_column='sample')
    config['values'].update(stage='reflectance',quantity='reflectance')
    config['axis'].update(axis_kind='wavelength',feature_count=len(axis),wavelength_unit='nm',wavelengths=axis.tolist())
    out=io.StringIO(newline='')
    writer=csv.writer(out,lineterminator='\n')
    writer.writerow([*features,'y','sample'])
    rng=np.random.default_rng(23)
    for k,label in enumerate(['甘肃','山西','内蒙古']):
        for i in range(24):
            x=.42+.06*np.sin(axis/50+k)+rng.normal(0,.008,len(axis))
            writer.writerow([*x,label,f'{k}-{i:02}'])
    body=external(env,tmp_path,raw=out.getvalue().encode(),config=config).model_copy(update={'name':'黄芪产地光谱（合成）'})
    table=commit(env,body)['dataset']['id']
    return app,caller.session_id,app.state.agent_tools.experiment_dialogue,table

import json
import os
import pytest
from test_agent_csv_chain import wait_task, step
from test_agent_live_planning import live_model, call_budget
from test_model_planning import steps, offered

GRID = dict(preprocessing=['sg1','snv'], models=['lda','svm'])
FINAL = dict(preprocessing=['snv'], models=['lda'])


def send(app, sid, content, model, request=None):
    print('stage', {A:'A', WHY:'WHY', B:'B'}[content], flush=True)
    events = list(stream(app, sid, {'content':content}, model, request or str(uuid4())))
    print('events', json.dumps(events, ensure_ascii=False), flush=True)
    return events


def latest_card(events, record):
    cards = [d['result_summary'] for k,d in events if k=='step' and d['tool']=='experiments.draft_presentation']
    assert cards and cards[-1]['draft_revision'] == record['revision']
    return cards[-1]


def check_goal(env, tmp_path, live=None):
    app, sid, base, table = astragalus(env, tmp_path)
    a_model = live or Model(tool('experiments.tables_list',{}), tool('experiments.csv_training_prepare',
                                    dict(table_id=table, test_fraction=1/3, comparison=GRID)),
                            tool('experiments.inspect', {}), say('已预检。'))
    a = send(app, sid, A, a_model)
    if not live:
        print('schema_sizes',json.dumps({t['function']['name']:len(json.dumps(t,ensure_ascii=False,separators=(',',':'))) for t in a_model.requests[0][1]}))
    assert a[-1][0] in ('done', 'clarify')
    record = base._read(sid)
    assert record and not base.tasks.latest(sid) and not base.study.latest(sid)
    doc = record['document']
    print('goal_A', record['revision'], doc.get('comparison'), doc['csv_selection']['split_counts'], flush=True)
    assert doc['csv_selection']['table_id'] == table
    assert doc['csv_selection']['split_counts'] == {'train':48,'test':24}
    assert all(set(doc['comparison'][k]) == set(v) for k,v in GRID.items())
    assert doc['test_usage'] == 'independent_test'
    card = latest_card(a, record)
    assert card['draft_ready'] and all(label in card['draft_summary'] for label in ('SG','SNV','LDA','SVM'))
    # A ready review requires successful _config and review_sources for this revision.
    assert record['review_sources_json']
    assert record['reviewed_revision'] == record['revision']
    assert record['review_turn']
    why = send(app, sid, WHY, live or Model(say('独立测试集用于最终评价，不能参与交叉验证选参。')))
    assert base._read(sid) == record
    assert why[-1][0] == 'done'
    assert not set(steps(why)) & {'experiments.draft_update', 'experiments.csv_training_prepare','steps.change'}
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    req = str(uuid4())
    b = send(app, sid, B, live or Model(tool('experiments.draft_update',dict(
        expected_revision=record['revision'], preprocessing=['snv'], model={'kind':'lda'})), say('SNV 和收缩 LDA。')), req)
    current = base._read(sid)
    print('goal_B',current['revision'],current['document']['model'], current['document']['preprocessing'], flush=True)
    assert current['revision'] > record['revision']
    assert b[-1][0] in ('done','clarify')
    assert current['document']['model']['kind']=='lda'
    assert [s['op'] for s in current['document']['preprocessing']]==['snv']
    if 'comparison' in current['document']:
        assert all(current['document']['comparison'][k] == v for k,v in FINAL.items())
    assert current['document']['csv_selection']==doc['csv_selection']
    card = latest_card(b, current)
    assert card['draft_ready'] and 'SNV' in card['draft_summary'] and 'LDA' in card['draft_summary']
    assert 'SVM' not in card['draft_summary'] and 'SG 一阶' not in card['draft_summary']
    assert current['document']['model'] == dict(kind='lda', solver='lsqr', shrinkage='auto')
    assert current['reviewed_revision'] == current['revision'] and current['review_turn'] != record['review_turn']
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    assert list(stream(app,sid,{'content':B},Model(),req))[-1] == b[-1]
    assert base._read(sid)==current
    print('stage C', flush=True)
    button = dict(ui_action=dict(kind='experiment_confirm', revision=current['revision'], review_token=current['review_turn']))
    rid = str(uuid4())
    button_model = Model()
    submitted = list(stream(app,sid,button,button_model,rid))
    print('events', json.dumps(submitted, ensure_ascii=False), flush=True)
    assert 'experiments.run' in steps(submitted),submitted[-1]
    task_id = step(submitted,'experiments.run')['experiment_task_id']
    task = wait_task(base.tasks,sid,task_id)
    assert task['status']=='succeeded',task
    replay = list(stream(app,sid,button,button_model,rid))
    print('replay', json.dumps(replay, ensure_ascii=False), flush=True)
    assert not button_model.requests
    assert step(replay,'experiments.run')['experiment_task_id']==task_id
    result = base.service.get(task['experiment_id'])
    print('goal_C', task_id, result['status'], result.keys(),flush=True)
    assert result['status']=='succeeded'
    assert result['config']['model']==current['document']['model']
    assert [s['op'] for s in result['config']['preprocessing']]==['snv']
    from backend.database import connect_database
    with connect_database(base.database) as db:
        assert db.execute('SELECT count(*) FROM experiment_task WHERE session_id=?', (sid,)).fetchone()[0]==1


def test_numbered_goal_trial_preflight_and_quoted_confirmation(csv_env, tmp_path):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    goal = '1. 查看适合分类的数据。2. 比较 SG 一阶导、SNV 和原始光谱，收缩 LDA 和 SVM，留三分之一测试。试算后预检，先别训练。'
    grid = dict(GRID, preprocessing=['sg1', 'snv', 'raw'])
    model = Model(tool('experiments.tables_list', {}),
                  tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, comparison=grid)),
                  tool('preprocess.preview', dict(source='training', mode='compare', plans=[dict(changes=[])])),
                  tool('experiments.inspect', {}), say('已预检。'))
    events = list(stream(app, sid, dict(content=goal), model, str(uuid4())))
    record = base._read(sid)
    assert len(model.requests) == 5 and steps(events).count('experiments.csv_training_prepare') == 1, steps(events)
    assert step(events, 'preprocess.preview')['paired'] > 0
    assert 'preprocess_group' not in str(model.requests[3][0])
    assert step(events, 'experiments.inspect')['revision'] == record['revision'] == 1
    assert latest_card(events, record)['draft_ready'] and record['document']['comparison']['models'] == grid['models']
    assert set(record['document']['comparison']['preprocessing']) == set(grid['preprocessing'])
    assert record['document']['csv_selection']['split_counts'] == dict(train=48, test=24)
    for text in ('刚才你说的“确认训练”是什么意思？我没有让你训练。', '确认', WHY):
        answer = Model(say('请在核对卡上确认。'))
        reply = list(stream(app, sid, dict(content=text), answer, str(uuid4())))
        assert len(answer.requests) == 1 and goal in str(answer.requests[0][0])
        assert not steps(reply) and 'task_result' not in reply[-1][1] and base._read(sid) == record
    check = Model(tool('experiments.inspect', {}), say('已检查。'))
    events = list(stream(app, sid, dict(content='好，继续刚才的事情，检查一下现在能不能训练。'), check, str(uuid4())))
    assert latest_card(events, record)['draft_ready'] and base._read(sid)['revision'] == 1
    assert not base.tasks.latest(sid) and not base.study.latest(sid)


def test_feedback_resume_and_repair(csv_env, tmp_path):
    from spectrumagent.agent.argument_debug import rejected_calls

    app, sid, base, table = astragalus(csv_env, tmp_path)
    prepare = tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, comparison=GRID))
    events = send(app, sid, A, Model(prepare, say('已核对。')))
    row = base._read(sid)
    assert latest_card(events, row)['draft_ready'] and row['review_sources_json']
    assert row['reviewed_revision'] == 1 and not base.tasks.latest(sid)
    for text in ('确认训练', '确认执行', '确认探索性寻优', '确认推理'):
        blocked = Model(say('请使用核对卡。'))
        turns = list(stream(app, sid, dict(content=text), blocked, str(uuid4())))
        assert not set(steps(turns)) & {'experiments.run', 'experiments.study', 'experiments.inference_run'}
        assert base._read(sid) == row and not base.tasks.latest(sid) and not base.study.latest(sid)

    def repair(messages, tools):
        assert 'draft_images' not in str(messages)
        assert 'shrinkage_mode' in str(messages) and 'fix_arguments_and_retry' in str(messages)
        receipt = json.loads(messages[-1]['content'])
        assert json.loads(receipt['comparison'])['models'] == ['lda', 'svm']
        return tool('experiments.draft_update', dict(expected_revision=receipt['revision'],
                    preprocessing=['snv'], model=dict(kind='lda')))

    bad = dict(expected_revision=1, model=dict(kind='lda', shrinkage_mode='unsupported'))
    model = Model(tool('experiments.draft_update', bad), tool('experiments.draft_update', bad),
                  tool('experiments.draft_resume', {}), repair, tool('experiments.inspect', {}), say('已核对。'))
    logs = []
    token = rejected_calls.set(logs)
    try:
        events = send(app, sid, B, model)
    finally:
        rejected_calls.reset(token)
    assert [json.loads(item['arguments_json']) for item in logs] == [bad, bad]
    assert events[-1][0]=='done' and len(model.requests)==6
    assert not any('draft_images' in str(messages) for messages, _ in model.requests)
    assert 'unsupported' not in str(model.requests[-1][0])
    final = base._read(sid)
    assert final['revision'] > 1 and latest_card(events, final)['draft_ready']
    assert final['document']['comparison']['models']==['lda'] and not base.tasks.latest(sid)


def test_saved_review_and_partial_edit_bind_to_current_revision(csv_env, tmp_path):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    # The first model is active. Start on SVM so the edit really changes it.
    grid = dict(preprocessing=['sg1', 'snv', 'raw'], models=['svm', 'lda'])
    create = Model(tool('experiments.csv_training_prepare',
                        dict(table_id=table, test_fraction=1/3, comparison=grid)), say('已预检。'))
    first = send(app, sid, A, create)
    before = base._read(sid)
    receipt = json.loads(create.requests[-1][0][-1]['content'])
    assert receipt['table_id'] == table and receipt['can_run'] and not receipt['submitted']
    assert '样品编号' in receipt['split_basis']
    assert receipt['group_kind'] == 'confirmed_sample' and receipt['external_test'] is False
    assert receipt['split_method'] == 'stratified'
    assert receipt['train_rows'] == receipt['train_groups'] == 48
    assert receipt['test_rows'] == receipt['test_groups'] == 24
    assert latest_card(first, before)['draft_ready'] and before['reviewed_revision'] == receipt['revision']
    assert set(json.loads(receipt['comparison'])['preprocessing']) == set(grid['preprocessing'])
    assert before['document']['model']['kind'] == 'svm'
    assert 'review_token' not in str(create.requests[-1][0])
    assert send(app, sid, WHY, Model(say('独立测试只做最终评价。')))[-1][0] == 'done'
    edit = Model(tool('experiments.draft_update', dict(preprocessing=['snv'], model=dict(kind='lda'))),
                 say('已缩减。'))
    result = send(app, sid, B, edit)
    receipt = json.loads(edit.requests[-1][0][-1]['content'])
    assert receipt['revision'] == 2 and receipt['can_run'] and not receipt['submitted']
    assert set(json.loads(receipt['changed_fields'])) == {'name', 'preprocessing', 'model', 'comparison'}
    current = base._read(sid)
    assert current['document']['name'] != before['document']['name']
    assert current['document']['csv_selection'] == before['document']['csv_selection']
    assert current['document']['model'] == dict(kind='lda', solver='lsqr', shrinkage='auto')
    assert latest_card(result, current)['draft_ready'] and not base.tasks.latest(sid)


def test_edit_offer_is_one_time_and_bound_to_the_displayed_request(csv_env, tmp_path, monkeypatch):
    from test_single_loop_agent import edit_action
    from spectrumagent.agent import experiment_authorization as auth
    from spectrumagent.agent.tools.experiments import DraftUpdate

    app, sid, base, table = astragalus(csv_env, tmp_path)
    send(app, sid, A, Model(tool('experiments.csv_training_prepare', dict(table_id=table)), say('已保存。')))
    def propose():
        events = list(stream(app, sid, dict(content='关闭当前训练方案'),
                             Model(tool('experiments.draft_cancel', {})), str(uuid4())))
        return edit_action(events)

    model = Model()
    def click(action, request=None):
        return list(stream(app, sid, dict(ui_action=action), model, request or str(uuid4())))

    action = propose()
    text = Model(say('请在卡片中操作。'))
    list(stream(app, sid, dict(content='确认关闭训练草稿'), text, str(uuid4())))
    assert len(text.requests) == 1 and action['offer_id'] not in str(text.requests)
    assert 'experiments.draft_cancel' not in steps(click(action))
    assert 'experiments.draft_cancel' not in steps(click(dict(propose(), offer_id=str(uuid4()))))
    assert 'experiments.draft_cancel' not in steps(click(dict(propose(), revision=999)))
    action = propose()
    with monkeypatch.context() as patch:
        patch.setattr(auth, 'time', lambda: 10**11)
        assert 'experiments.draft_cancel' not in steps(click(action))
    action = propose()
    base.update(sid, DraftUpdate(expected_revision=action['revision'], name='手动修改'))
    assert 'experiments.draft_cancel' not in steps(click(action)) and base._read(sid)['active']
    action, request = propose(), str(uuid4())
    events = click(action, request)
    assert 'experiments.draft_cancelled' in steps(events) and not base._read(sid)['active']
    assert click(action, request)[-1] == events[-1]
    assert 'experiments.draft_cancel' not in steps(click(action))
    assert not model.requests and not base.tasks.latest(sid)


def test_busy_journal_retries_one_entry_without_repeating_the_tool(csv_env, tmp_path, monkeypatch):
    from contextlib import contextmanager
    import sqlite3
    from spectrumagent.agent import session_history

    app, sid, base, table = astragalus(csv_env, tmp_path)
    connect = session_history.connect_database
    original = session_history.SessionHistory.append
    attempts = []

    def locked_append(history, owner, kind, payload, request, source_key):
        if kind != 'step' or payload.get('tool') != 'experiments.csv_training_prepare':
            return original(history, owner, kind, payload, request, source_key)
        with connect(history.database) as reader:
            reader.execute('BEGIN IMMEDIATE' if reader.execute('PRAGMA journal_mode').fetchone()[0] == 'wal' else 'BEGIN')
            reader.execute('SELECT count(*) FROM agent_session_event').fetchone()

            @contextmanager
            def busy_once(path):
                attempts.append(source_key)
                try:
                    with connect(path, timeout=0) as db:
                        yield db
                finally:
                    reader.rollback()

            with monkeypatch.context() as patch:
                patch.setattr(session_history, 'connect_database', busy_once)
                original(history, owner, kind, payload, request, source_key)
        original(history, owner, kind, payload, request, source_key)

    monkeypatch.setattr(session_history.SessionHistory, 'append', locked_append)
    model = Model(tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, comparison=GRID)),
                  say('已核对。'))
    events = send(app, sid, A, model)
    assert events[-1][1]['task_result'] == 'succeeded' and len(model.requests) == 2
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert base._read(sid)['revision'] == 1 and not base.tasks.latest(sid)
    with connect(base.database) as db:
        assert db.execute('SELECT count(*) FROM agent_session_event WHERE session_id=? AND source_key=?',
                          (sid, attempts[0])).fetchone()[0] == 1
        db.execute('BEGIN IMMEDIATE')
        history = session_history.SessionHistory(app.state.agent_sessions)
        attempts.clear()

        @contextmanager
        def always_busy(path):
            attempts.append(path)
            with connect(path, timeout=0) as writer:
                yield writer

        monkeypatch.setattr(session_history, 'connect_database', always_busy)
        with pytest.raises(sqlite3.OperationalError) as failure:
            history.append(sid, 'done', {}, None, 'locked')
        assert failure.value.sqlite_errorcode == sqlite3.SQLITE_BUSY and len(attempts) == 2


def test_read_only_batch_has_no_draft_receipt(csv_env, tmp_path):
    app, sid, base, _ = astragalus(csv_env, tmp_path)
    batch = tool('experiments.tables_list', {})
    for name in ('experiments.session_summary', 'experiments.draft_get'):
        batch.tool_calls.extend(tool(name, {}).tool_calls)
    text = '已保存并出卡。请核对预检卡片。'
    model = Model(batch, say(text))
    events = send(app, sid, A, model)
    empty = step(events, 'experiments.draft_get')
    assert empty['state'] == 'absent' and empty['revision'] == 0
    assert not empty['active'] and not empty['ready'] and '尚无' in empty['plan_summary']
    assert 'plan' not in empty and '待补充' not in str(empty)
    assert empty['plan_summary'] in str(model.requests[-1][0])
    done = events[-1][1]
    assert done['content'] == text and done['task_result'] == 'observed' and done['reply_status'] == 'replied'
    assert len(model.requests) == 2 and all('当前训练草稿：未创建' in str(m) for m,_ in model.requests)
    assert not base._read(sid) and not base.tasks.latest(sid) and not base.confirmation(sid, 'experiment')
    assert 'experiments.draft_presentation' not in steps(events)


def test_business_facts_follow_committed_revision(csv_env, tmp_path):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    model = Model(tool('experiments.csv_training_prepare', dict(table_id=table,test_fraction=1/3,comparison=GRID)),
                  tool('experiments.draft_update', dict(expected_revision=1, preprocessing=['snv'], model={'kind':'lda'})),
                  say('已核对。'))
    events = send(app, sid, A, model)
    assert events[-1][1]['task_result'] == 'succeeded'
    lines = [next(m['content'] for m in messages if m['content'] and m['content'].startswith('当前训练草稿：'))
             for messages,_ in model.requests]
    assert '未创建' in lines[0] and '候选数=4' in lines[1] and 'revision=1' in lines[1]
    assert 'revision=2，预处理=snv，模型=lda' in lines[2] and '推理：1' in lines[2]
    assert all(len(line) < 95 for line in lines)
    record = base._read(sid)
    read = send(app,sid,WHY,Model(tool('experiments.draft_get', {}),say('只读。')))
    assert 'SNV' in step(read,'experiments.draft_get')['plan']
    assert read[-1][1]['task_result']=='observed' and base._read(sid)==record


def test_chat_wide_csv_preserves_native_dn_and_stratifies_without_group_binding(csv_env, tmp_path):
    from test_chat_csv_import import CARD, DRAFT, PROBE, action
    app, worker, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    path = tmp_path/'native.csv'
    axis = [900.5, 902.18, 903.93, 905.72, 907.51, 909.34, 911.2]
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['source', 'region_id', 'label', *axis])
        for k in range(3):
            for i in range(9):
                writer.writerow([f'private-{k}', f'r{i}', f'L00{k+1}',
                                 *[40.1234567 + k + i + j for j in range(len(axis))]])

    def submit(model, **body):
        return list(stream(app, sid, body, model, str(uuid4())))

    probe = Model(tool(PROBE, dict(source_ref='S1')), tool(DRAFT, dict(source_ref='S1')))
    first = step(submit(probe, content=f'导入 "{path}"'), CARD)
    assert first['target_col_ref'] == 'C3' and first['feature_col_start'] == 'C4'
    assert not first['source_col_ref'] and not first['batch_col_ref'] and not first['ready']
    ui = Model()
    review = step(submit(ui, ui_action=dict(kind='csv_import_update', source_ref='S1',
        expected_sha256=first['expected_sha256'], wavelength_unit='nm', values_stage='raw_dn',
        ordinary_without_complete_batches=True)), CARD)
    table = step(submit(ui, ui_action=action(review)), CARD)['table_id']
    assert not ui.requests
    data = worker.store.read(table)
    assert data.metadata.axis.wavelengths == axis and data.X[0, 0] == 40.1234567
    model = Model(tool('experiments.csv_training_prepare', dict(table_id=table, comparison=GRID, test_fraction=1/3)),
                  tool('experiments.inspect', {}), say('核对完毕。'))
    events = submit(model, content=A)
    record = base._read(sid)
    doc = record['document']
    card = latest_card(events, record)
    assert card['draft_ready'] and '线性重采样' in card['draft_summary']
    assert record['reviewed_revision'] == 1 and not base.tasks.latest(sid)
    assert doc['csv_selection']['group_kind'] == 'row'
    assert [c['name'] for c in doc['classes']] == ['L001', 'L002', 'L003']
    grid = np.linspace(axis[0], axis[-1], len(axis))
    np.testing.assert_allclose(doc['wavelengths_nm'], grid)
    assert np.isclose(doc['preprocessing'][0]['delta_nm'], grid[1]-grid[0])
    for role, size in [('train', 6), ('test', 3)]:
        with np.load(record['sources'][doc[role]['source_refs'][0]]) as stored:
            assert np.bincount(stored['y'].astype(int)).tolist() == [0, size, size, size]
    outbound = str(probe.requests + model.requests)
    assert '按行留出' in outbound and '未验证跨独立样品' in outbound
    assert 'current_grid' in outbound
    for secret in ('private-0', '40.1234567', review['review_token'], str(path)):
        assert secret not in outbound



def test_goal(csv_env,tmp_path):
    check_goal(csv_env,tmp_path)


@pytest.mark.parametrize('failure', ['stale', 'invalid', 'none'])
def test_sequential_writes(csv_env, tmp_path, failure):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    prepare = tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3))
    change = dict(expected_revision=1, comparison=FINAL)
    patch = tool('experiments.draft_update', change)
    second = dict(change)
    if failure == 'stale':
        second['expected_revision'] = 0
    if failure == 'invalid':
        second['comparison'] = dict(preprocessing=['sg1'], models=['lda'], window=6, polyorder=2)
    prepare.tool_calls.extend(tool('experiments.draft_update', second).tool_calls)
    model = Model(prepare, *([patch] if failure != 'none' else []), say('已保存。'))
    request = str(uuid4())
    result = send(app, sid, A, model, request)
    assert 'plan' not in [kind for kind,_ in result]
    assert steps(result).count('experiments.csv_training_prepare')==1
    assert steps(result).count('experiments.draft_update')==1
    assert len(model.requests)==2+int(failure!='none')
    assert result[-1][0] == 'done'
    assert 'draft_images' not in str(model.requests[-1][0])
    if failure!='none':
        errors = [d['result_summary'] for kind,d in result if kind=='step' and d['status']=='rejected']
        assert len(errors)==1 and errors[0]['latest_revision']==1 and errors[0]['detail']
        if failure == 'invalid':
            assert errors[0]['field_1_location'] == 'comparison.window'
            assert errors[0]['field_1_actual'] == 6 and 'odd' in errors[0]['field_1_expected']
    assert base._read(sid)['revision']==2 and not base.tasks.latest(sid)
    assert list(stream(app,sid,dict(content=A),Model(),request))[-1]==result[-1]
    assert base._read(sid)['revision']==2


def test_candidate_grid_only_fits_training_folds(csv_env, tmp_path, monkeypatch):
    check_folds(csv_env, tmp_path, monkeypatch, reduced=False)


def test_single_pair_only_fits_training_folds(csv_env, tmp_path, monkeypatch):
    check_folds(csv_env, tmp_path, monkeypatch, reduced=True)


def check_folds(csv_env, tmp_path, monkeypatch, reduced):
    from pathlib import Path
    from spectrumagent.experiments.pipeline import SpectralPipeline
    from test_experiment_conversation import confirm_current
    from test_experiment_study import until

    app, sid, base, table = astragalus(csv_env, tmp_path)
    send(app, sid, A, Model(tool('experiments.csv_training_prepare', dict(
        table_id=table, test_fraction=1/3, comparison=GRID)), tool('experiments.inspect', {}), say('预检完成。')))
    if reduced:
        send(app, sid, B, Model(tool('experiments.draft_update', dict(
            expected_revision=1, preprocessing=['snv'], model={'kind':'lda'})),
            tool('experiments.inspect', {}), say('预检完成。')))
    row = base._read(sid)
    assert row['document']['csv_selection']['split_counts'] == {'train':48, 'test':24}
    original_fit, original_load = SpectralPipeline.fit_transform, np.load
    fitting = []

    def load(path, *args, **kwargs):
        if isinstance(path, (str, Path)):
            assert Path(path).name != 'test.npz', 'Study opened the holdout'
        return original_load(path, *args, **kwargs)

    def fit(pipe, array, *args, **kwargs):
        fitting.append(np.array(array))
        return original_fit(pipe, array, *args, **kwargs)

    monkeypatch.setattr(np, 'load', load)
    monkeypatch.setattr(SpectralPipeline, 'fit_transform', fit)
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=3), structured=True)
    assert not base.study.latest(sid) and not base.tasks.latest(sid)
    submitted = confirm_current(app, sid, 'study')
    identifier = step(submitted, 'experiments.study')['study_id']
    assert until(base.study, sid, identifier)['status'] == 'succeeded'
    rows = base.study.result(sid, identifier)['candidates']
    if reduced:
        assert len(rows) == 1 and rows[0]['model_kind'] == 'lda'
    else:
        assert len(rows) == 4 and {r['model_kind'] for r in rows} == {'lda','svm'}
    assert all('cv_f1' in r for r in rows)
    with original_load(base.study.folder(identifier)/'training_cache.npz') as cache:
        assignment, X = cache['fold_assignment'], cache['X']
        assert len(X) == 48 and fitting
        for observed in fitting:
            assert any(np.array_equal(observed, X[assignment!=fold]) for fold in range(1,4))


def test_optional_board_never_blocks_edits(csv_env, tmp_path):
    from spectrumagent.agent import step_plan

    app, sid, base, table = astragalus(csv_env, tmp_path)
    model = Model(tool('tools.enable_kit', {'kit':'steps'}),
                  tool('steps.change', dict(action='create', first='介绍交叉验证', later=['配置方案'],
                                            kinds=['answer','draft'])), say('已列出进度。'))
    list(stream(app, sid, dict(content='请列个进度表。先介绍交叉验证，再配方案。'), model, str(uuid4())))
    before = step_plan.read(base.database, sid)
    assert before and before['waiting']
    model = Model(tool('experiments.csv_training_prepare', dict(table_id=table, test_fraction=1/3, comparison=GRID)),
                  tool('experiments.inspect', {}), say('预检完成。'))
    send(app, sid, A, model)
    assert {'steps.change','experiments.draft_update','experiments.inspect'} <= offered(model)
    send(app, sid, B, Model(tool('experiments.draft_update', dict(expected_revision=1, comparison=FINAL)), say('已保存。')))
    assert base._read(sid)['revision']==2 and not base.tasks.latest(sid)
    assert step_plan.read(base.database, sid)==before


def test_three_writes_then_request_review_is_not_submission(csv_env, tmp_path):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    batch = tool('experiments.csv_training_prepare', dict(table_id=table))
    batch.tool_calls.extend(tool('experiments.csv_split', dict(test_fraction=1/3)).tool_calls)
    batch.tool_calls.extend(tool('experiments.draft_update', dict(expected_revision=2, comparison=GRID)).tool_calls)
    events = send(app, sid, A, Model(batch, say("已保存。")))
    assert [n for n in steps(events) if n != 'experiments.draft_presentation'] == ['experiments.csv_training_prepare','experiments.csv_split','experiments.draft_update']
    row = base._read(sid)
    assert steps(events).count('experiments.draft_presentation') == 3
    assert row['revision'] == 3 and row['document']['csv_selection']['split_counts'] == {'train':48, 'test':24}
    assert row['document']['preprocessing'][0]['delta_nm'] == 5.
    review = Model(tool('experiments.request_run', dict(flow='training', expected_revision=3)))
    result = list(stream(app, sid, dict(content='确认训练'), review, str(uuid4())))
    assert step(result, 'experiments.request_run')['submitted'] is False
    assert base.confirmation(sid, 'experiment')[:2] == ('experiment', 3)
    assert not base.tasks.latest(sid) and not base.study.latest(sid)


def test_frozen_budgets(monkeypatch):
    import runpy
    import sys
    from spectrumagent.agent import open_access

    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setenv('SPECTRUMAGENT_OPEN_ACCESS', '1')
    caps = runpy.run_path(open_access.__file__)
    assert not caps['OPEN_ACCESS']
    assert (caps['MAX_TOOL_CALLS'], caps['MAX_WORKFLOW_STEPS']) == (32,64)

@pytest.mark.skipif(not os.environ.get('SPECTRUM_AGENT_LIVE_ROOT'),reason='requires desktop gateway')
@pytest.mark.parametrize('attempt', range(1,6))
def test_live_goal(csv_env,tmp_path,live_model,attempt):
    from spectrumagent.agent.argument_debug import arguments_json, rejected_calls

    chat = live_model.chat
    def traced_chat(*args, **kwargs):
        reply = chat(*args, **kwargs)
        print('model_reply', json.dumps(dict(content=reply.content, calls=[
            dict(name=c.name, id=c.id, arguments_json=arguments_json(c.arguments_json))
            for c in reply.tool_calls]), ensure_ascii=False), flush=True)
        return reply

    live_model.chat = traced_chat
    logs = []
    token = rejected_calls.set(logs)
    try:
        check_goal(csv_env,tmp_path,live_model)
    finally:
        rejected_calls.reset(token)
        print('rejections', json.dumps(logs, ensure_ascii=False), flush=True)
