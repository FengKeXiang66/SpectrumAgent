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


def check_goal(env, tmp_path, live=None):
    app, sid, base, table = astragalus(env, tmp_path)
    a_model = live or Model(tool('experiments.tables_list',{}), tool('experiments.csv_training_prepare',
                                    dict(table_id=table, test_fraction=1/3, comparison=GRID)),
                            tool('experiments.inspect', {}), say('已预检。'))
    a = send(app, sid, A, a_model)
    if not live:
        print('schema_sizes',json.dumps({t['function']['name']:len(json.dumps(t,ensure_ascii=False,separators=(',',':'))) for t in a_model.requests[0][1]}))
    assert 'experiments.tables_list' in steps(a) and 'steps.change' not in steps(a)
    record = base._read(sid)
    assert record and not base.tasks.latest(sid) and not base.study.has_active(sid)
    doc = record['document']
    print('goal_A', record['revision'], doc.get('comparison'), doc['csv_selection']['split_counts'], flush=True)
    assert doc['csv_selection']['table_id'] == table
    assert doc['csv_selection']['split_counts'] == {'train':48,'test':24}
    assert all(set(doc['comparison'][k]) == set(v) for k,v in GRID.items())
    assert doc['test_usage'] == 'independent_test'
    assert 'experiments.draft_presentation' in steps(a)
    assert any(name in steps(a)[steps(a).index('experiments.csv_training_prepare')+1:]
               for name in ('experiments.inspect','experiments.draft_get','experiments.request_run')), steps(a)
    assert all(label in str(a[-1]) for label in ('SG','SNV','LDA','SVM'))
    assert record['reviewed_revision'] == record['revision']
    assert record['review_turn']
    why = send(app, sid, WHY, live or Model(say('独立测试集用于最终评价，不能参与交叉验证选参。')))
    assert base._read(sid)['revision'] == record['revision']
    assert why[-1][0] == 'done'
    assert not set(steps(why)) & {'experiments.draft_update', 'experiments.csv_training_prepare','steps.change'}
    assert not base.tasks.latest(sid) and not base.study.has_active(sid)
    req = str(uuid4())
    b = send(app, sid, B, live or Model(tool('experiments.draft_update',dict(
        expected_revision=record['revision'], comparison=FINAL))), req)
    current = base._read(sid)
    print('goal_B',current['revision'],current['document']['model'], current['document']['preprocessing'], flush=True)
    assert current['revision'] == record['revision']+1
    assert current['document']['model']['kind']=='lda'
    assert [s['op'] for s in current['document']['preprocessing']]==['snv']
    if 'comparison' in current['document']:
        assert all(current['document']['comparison'][k] == v for k,v in FINAL.items())
    assert current['document']['csv_selection']==doc['csv_selection']
    assert 'experiments.draft_presentation' in steps(b)
    assert 'SNV' in str(b[-1]) and 'LDA' in str(b[-1])
    assert current['reviewed_revision'] == current['revision'] and current['review_turn'] != record['review_turn']
    assert not base.tasks.latest(sid) and not base.study.has_active(sid)
    assert list(stream(app,sid,{'content':B},Model(),req))[-1] == b[-1]
    assert base._read(sid)==current
    print('stage C', flush=True)
    button = dict(ui_action=dict(kind='experiment_confirm', revision=current['revision'], review_token=current['review_turn']))
    rid = str(uuid4())
    submitted = list(stream(app,sid,button,Model(),rid))
    assert 'experiments.run' in steps(submitted),submitted[-1]
    task_id = step(submitted,'experiments.run')['experiment_task_id']
    task = wait_task(base.tasks,sid,task_id)
    assert task['status']=='succeeded',task
    replay = list(stream(app,sid,button,Model(),rid))
    assert step(replay,'experiments.run')['experiment_task_id']==task_id
    result = base.service.get(task['experiment_id'])
    print('goal_C', task_id, result['status'], result.keys(),flush=True)
    assert result['status']=='succeeded'
    assert result['config']['model']==current['document']['model']
    assert [s['op'] for s in result['config']['preprocessing']]==['snv']
    from backend.database import connect_database
    with connect_database(base.database) as db:
        assert db.execute('SELECT count(*) FROM experiment_task WHERE session_id=?', (sid,)).fetchone()[0]==1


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
        second['comparison'] = dict(preprocessing=['sg1'], models=['lda'], window=4)
    prepare.tool_calls.extend(tool('experiments.draft_update', second).tool_calls)
    model = Model(prepare, patch)
    request = str(uuid4())
    result = send(app, sid, A, model, request)
    assert 'plan' not in [kind for kind,_ in result]
    assert steps(result).count('experiments.csv_training_prepare')==1
    assert steps(result).count('experiments.draft_update')==1
    assert len(model.requests)==1+int(failure!='none')
    if failure!='none':
        errors = [d['result_summary'] for kind,d in result if kind=='step' and d['status']=='rejected']
        assert len(errors)==1 and errors[0]['latest_revision']==1 and errors[0]['detail']
    assert base._read(sid)['revision']==2 and not base.tasks.latest(sid)
    assert list(stream(app,sid,dict(content=A),Model(),request))[-1]==result[-1]
    assert base._read(sid)['revision']==2


def test_candidate_grid_only_fits_training_folds(csv_env, tmp_path, monkeypatch):
    from pathlib import Path
    from spectrumagent.experiments.pipeline import SpectralPipeline
    from test_experiment_conversation import confirm_current
    from test_experiment_study import until

    app, sid, base, table = astragalus(csv_env, tmp_path)
    send(app, sid, A, Model(tool('experiments.csv_training_prepare', dict(
        table_id=table, test_fraction=1/3, comparison=GRID)), tool('experiments.inspect', {})))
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
                  tool('experiments.inspect', {}))
    send(app, sid, A, model)
    assert {'steps.change','experiments.draft_update','experiments.inspect'} <= offered(model)
    send(app, sid, B, Model(tool('experiments.draft_update', dict(expected_revision=1, comparison=FINAL))))
    assert base._read(sid)['revision']==2 and not base.tasks.latest(sid)
    assert step_plan.read(base.database, sid)==before


def test_three_writes_then_request_review_is_not_submission(csv_env, tmp_path):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    batch = tool('experiments.csv_training_prepare', dict(table_id=table))
    batch.tool_calls.extend(tool('experiments.csv_split', dict(test_fraction=1/3)).tool_calls)
    batch.tool_calls.extend(tool('experiments.draft_update', dict(expected_revision=2, comparison=GRID)).tool_calls)
    events = send(app, sid, A, Model(batch))
    assert steps(events)[:3] == ['experiments.csv_training_prepare','experiments.csv_split','experiments.draft_update']
    row = base._read(sid)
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
    check_goal(csv_env,tmp_path,live_model)
