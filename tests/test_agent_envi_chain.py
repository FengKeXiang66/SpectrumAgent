"""Synthetic ENVI, reviewed masks, project spectra, training and out-of-sample predictions."""
import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
import time
from uuid import uuid4
from zipfile import ZipFile

import pytest
import numpy as np
from spectral.io import envi

from backend.database import connect_database
from spectrumagent.agent.automatic_dialogue import progress
from spectrumagent.annotation import confirmation as save
from spectrumagent.extraction.sampling import Confirm
from test_csv_unified_workflow import application, csv_env, workspace, publish, step, wait_task, wait, covered
from test_model_planning import ScriptedModel, enable_kit, tool, stream, run


def ready(read, key):
    for _ in range(600):
        job = read()
        if job and job['status'] not in ('queued', 'running', 'canceling'):
            assert job['status'] == key, job
            return job
        time.sleep(.1)
    raise AssertionError('background task timed out')


def extracted(csv_env, tmp_path, regression=False, planner=None, *, measured=False, fault=False, check_pending=False):
    app, _, caller = csv_env
    sid = caller.session_id
    sessions = app.state.agent_sessions
    sessions.activate(sid)
    images = tmp_path / 'synthetic'
    truth = {}
    categories = ('Cotton', 'Polyester') if regression else ('PE','PET')
    for i in range(12):
        folder = images / categories[i % 2]
        folder.mkdir(parents=True, exist_ok=True)
        cube = np.zeros((64, 64, 32), dtype=np.float32)
        x = np.arange(32)
        name = f'blend{i}' if regression else f'plastic{i}'
        truth[name] = 10 + 7*i
        phase = truth[name]/50 if regression else (i%2)*1.5 + i*.01
        cube[12:52,12:52,:] = .45 + .16*np.sin(x*.31 + phase)
        envi.save_image(str(folder / f'{name}.hdr'), cube, ext='.dat',
                        metadata={'wavelength': list(range(1200,1360,5)), 'wavelength units':'nm'})
    original = {f:f.stat().st_mtime_ns for f in images.rglob('*') if f.is_file()}

    def local(text):
        events = run(app, sid, text, ScriptedModel() if fault and text.startswith('导入') else None)
        assert events[-1][0] in ('done','clarify'), events[-1]
        return events[-1][1]

    assert local(f'导入 "{images}"')['data_intake']['imported_count'] == 12
    local('按文件夹创建标签')
    local('确认设置标签')
    model = ScriptedModel(tool('workspace.current', {}), enable_kit('annotation'),
                          tool('automatic.plan', dict(operation='start', scope='intake',
                               method='screen', polarity='bright', radius=2)))
    preview = run(app, sid, '核对工作台后给本批预览单波段自动标注，亮目标，剪边2像素', planner or model)
    card = sessions.annotation_dialogue[sid].card
    assert card and card['total'] == 12 and not card['blocked'], preview[-1][0]
    assert not sessions.preparation.read(None, owner=sid)
    if check_pending:
        from test_model_planning import end, steps
        before = dict(card)
        neutral = ScriptedModel(end())
        events = run(app, sid, '好', neutral)
        assert len(neutral.requests)==1 and not steps(events) and 'automatic' in str(neutral.requests[0][0])
        assert sessions.annotation_dialogue[sid].card == before and not sessions.preparation.read(None, owner=sid)
        return
    action = dict(kind='annotation_card', operation='start', card_ref=card['review_ref'])
    submitted = list(stream(app, sid, {'ui_action':action}, ScriptedModel(), str(uuid4())))
    assert submitted[-1][0] == 'done', submitted[-1]
    job = ready(lambda: sessions.preparation.read(None, owner=sid), 'completed')
    items = progress(sessions,sid)['images']
    assert job['ready'] == len(items) == 12
    ids = [item['id'] for item in items]
    with connect_database(sessions.database) as db:
        assert not db.execute('SELECT 1 FROM annotation_version').fetchone()
    plan = save.summary(sessions.automatic,ids[0],save.Selection(
        cube_ids=ids,batch_ref=job['job_ref'],include_suggestions=True))
    assert len(plan['items']) == 12 and all(not r['issues'] and not r['overwrite'] for r in plan['items'])
    results = save.submit(sessions.automatic,ids[0],save.Submit(operation=plan['operation'],
        revisions={r['cube_id']:r['revision'] for r in plan['items']}))['results']
    assert len(results) == 12 and all(r.get('saved') for r in results)
    with connect_database(sessions.database) as db:
        assert db.execute('SELECT count(*) FROM annotation_version').fetchone()[0] == 12
    def verify_after_save(messages):
        receipts = [json.loads(m['content']) for m in messages if m['role']=='tool']
        assert {'historical':True,'refresh':'workspace.current'} in receipts
        assert '待保存标注' not in str(receipts)
        assert receipts[-1]['annotated_count']==12
        return tool('annotations.observe', {'topic':'results'})

    def check_versions(messages):
        latest = json.loads(next(m['content'] for m in reversed(messages) if m['role']=='tool'))
        assert latest['saved']==12 and latest['dirty']==0 and 'saved_basis' in latest, latest
        assert not {'job_ref','source_binding','local_answer','query_binding'} & latest.keys()
        return enable_kit('experiment','sampling')

    spec = dict(method='patch_mean', patch_size=5, max_per_region=8)
    if measured:
        spec['target_kind']='regression'
    def repair(messages):
        assert 'annotations.observe 查询参数未通过校验' in str(messages)
        assert 'private-missing-field' not in str(messages)
        assert any(m['role']=='user' and '每个区域最多8条' in m['content'] for m in messages)
        return verify_after_save([m for m in messages if m['role']!='tool' or
                                  'TOOL_ARGS_INVALID' not in m['content']])
    sequence = [tool('workspace.current', {}),verify_after_save]
    if fault:
        sequence = [tool('workspace.current', {}),tool('annotations.observe',{'unknown':'private-missing-field'}),repair]
    model = ScriptedModel(*sequence, check_versions, tool('experiments.sampling_draft', spec))
    goal = '查看已保存标注，按5像素方块均值提取，每个区域最多8条光谱。'
    events = run(app,sid,goal+('做涤棉含量回归，在卡片填实测值。' if measured else ''),planner or model)
    sampling = app.state.extraction.sampling
    owner = sampling.caller(sid)
    review = sampling.read(owner).get('card')
    assert review and review['images']==12 and review['status']=='review', events[-1]
    if fault:
        assert sum(k=='step' and v['tool']=='workspace.current' for k,v in events)==1
        assert sum(k=='step' and v['tool']=='experiments.sampling_draft' for k,v in events)==1
        assert 'experiments.sampling_draft' in {t['function']['name'] for t in model.requests[3][1]}
    confirm = dict(kind='sampling_confirm',review_token=review['review_token'],ordinary_without_complete_batches=True)
    if measured:
        from spectrumagent.data import DataError
        assert review['spec']['target_kind']=='regression'
        assert len(review['target_rows'])==12 and 'target_rows' not in str(events)
        by_source = {r['source_id']:truth[Path(r['name']).stem] for r in review['target_rows']}
        assert set(by_source)==set(ids) and set(by_source.values())==set(truth.values())
        targets = {r['key']:by_source[r['source_id']] for r in review['target_rows']}
        for bad in ({}, dict(list(targets.items())[1:]), {**targets,'foreign:r-0001':17}):
            with pytest.raises(DataError):
                sampling.action(owner,Confirm(**confirm,regression_targets=bad))
            assert sampling.read(owner)['card']==review
        confirm.update(regression_targets=targets,target_unit='%')
    assert sampling.action(owner,Confirm(**confirm))['status']=='running'
    table = ready(lambda:sampling.read(owner)['card'], 'succeeded')
    if measured:
        with pytest.raises(DataError):
            sampling.action(owner,Confirm(**confirm))
        assert original == {f:f.stat().st_mtime_ns for f in images.rglob('*') if f.is_file()}
        raw = app.state.extraction.store.read(table['table_id'], cache=False)
        assert raw.metadata.targets.kind=='regression' and raw.metadata.targets.unit=='%'
        assert table['shape']==[96,32] and table['counts']=={}
        assert len(raw.table.y)==96 and set(raw.metadata.rows.source_ids)==set(by_source)
        assert list(raw.table.y)==[by_source[source] for source in raw.metadata.rows.source_ids]
        return table['table_id']
    assert set(table['counts']) == set(categories) and table['shape']==[96,32], table
    rows = list(csv.reader(StringIO(app.state.extraction.store.export_readable_csv(
        table['table_id']).decode('utf-8-sig'))))
    assert len(rows)==97 and rows[0][3:]==[str(w) for w in range(1200,1360,5)]
    assert original == {f:f.stat().st_mtime_ns for f in images.rglob('*') if f.is_file()}
    if regression:
        # The annotation labels identify regions, not concentrations. Join the independent
        # synthetic reference measurements by source, never use class indices as the target.
        from test_csv_primary_store import commit, external, mapping
        columns = [f'b{i}' for i in range(32)]
        config = mapping(target='regression')
        config.update(feature_columns=columns, source_column='source')
        config['values'].update(stage='reflectance',quantity='reflectance')
        config['axis'].update(axis_kind='wavelength',feature_count=32,wavelength_unit='nm',
                              wavelengths=list(range(1200,1360,5)))
        data = StringIO(newline='')
        writer = csv.writer(data)
        writer.writerow([*columns,'source','y'])
        assert set(row[0] for row in rows[1:]) == set(truth)
        for source, _, _, *values in rows[1:]:
            writer.writerow([*values,source,truth[source]])
        return commit(csv_env,external(csv_env,tmp_path,raw=data.getvalue().encode(),config=config))['dataset']['id']
    return table['table_id']


@pytest.mark.parametrize('regression', [False, True], ids=['plastic','blend'])
def test_envi_roundtrip(csv_env, tmp_path, regression):
    roundtrip(csv_env, tmp_path, regression)


def test_csv_sampling_note_distinguishes_missing_and_reused_inputs():
    from spectrumagent.experiments.csv_inference import input_note
    spectrum = dict(sampling=dict(method='patch_mean', patch_size=5))
    model = dict(spectrum=spectrum, csv_partition=dict(train_source_table_id='train', test_source_table_id='test'))
    assert not input_note(model, 'new', spectrum)
    assert '未记录取谱方式' in input_note(model, None, None)
    assert '参数与训练时不同' in input_note(model, 'new', dict(sampling=dict(method='stride', step=1)))
    assert '重复评价' in input_note(model, 'test', spectrum)
    assert '训练来源表' in input_note(model, 'train', spectrum)


def test_measured_envi_regression_without_csv_reimport(csv_env,tmp_path):
    roundtrip(csv_env,tmp_path,regression=True,measured=True)


def test_plastic_recovers_invalid_annotation_query(csv_env,tmp_path):
    roundtrip(csv_env,tmp_path,False,fault=True)


def roundtrip(csv_env, tmp_path, regression, planner=None, *, measured=False, fault=False):
    app, _, caller = csv_env
    sid = caller.session_id
    table = extracted(csv_env,tmp_path,regression,planner,measured=measured,fault=fault)
    base = app.state.agent_tools.experiment_dialogue
    def configure(messages):
        record = base._read(sid)
        return tool('experiments.draft_update', dict(expected_revision=record['revision'],**({} if regression else {'additional_metrics':['kappa','weighted_f1']}),
            preprocessing=[
            dict(op='savgol',window=5,polyorder=2),dict(op='snv',ddof=1),
            dict(op='band_select',method='vip',top_k=10)]))
    model = ScriptedModel(tool('experiments.tables_list',{}),
        tool('experiments.csv_training_prepare',dict(table_id=table,test_fraction=1/3,seed=0,continue_planning=True)),configure)
    target = '涤棉含量回归表，准备PLSR' if regression else '塑料分类表，准备PLS-DA'
    metrics = '' if regression else '，附加指标用kappa和加权F1'
    events = run(app,sid,'查一下项目里的'+target+'训练。按来源留三分之一测试，种子0，做SG五点二阶、SNV、VIP选10波段'+metrics+'，先不运行。',planner or model)
    record = base._read(sid)
    assert record and record['review_turn'] and record['revision']==2, events[-1]
    assert record['document']['csv_selection']['table_id']==table
    sampled = measured or not regression
    if sampled:
        for role in ('train','test'):
            spec = record['document'][role]
            assert spec['spectrum']['sampling'] == dict(method='patch_mean', patch_size=5)
            assert spec['neighborhood'] == 5 and spec['input_stage'] == 'neighborhood_mean'
    doc = record['document']
    assert doc.get('task_type','classification') == ('regression' if regression else 'classification')
    assert [p['op'] for p in doc['preprocessing']] == ['savgol','snv','band_select']
    assert tuple(doc['preprocessing'][0][k] for k in ('window','polyorder','derivative'))==(5,2,0)
    assert doc['preprocessing'][-1]['method']=='vip' and doc['preprocessing'][-1]['top_k']==10
    assert covered(record,'train')[0] and covered(record,'test')[0]
    assert covered(record,'train')[0].isdisjoint(covered(record,'test')[0])
    assert not base.tasks.latest(sid)
    if planner is None:
        from test_experiment_study import until
        spec = dict(folds=2, components_min=1, components_max=2, profiles=['raw'], normalizations=['none'],
                    model_kinds=['plsr' if regression else 'plsda'], include_current_preprocessing=True)
        proposal = run(app,sid,'保留现有预处理，训练侧两折寻优，比较一到两个潜变量。',
                       ScriptedModel(tool('experiments.study_prepare',spec)))
        preview = step(proposal,'experiments.study_preview')
        action = dict(kind='study_confirm', study_preview_id=preview['study_preview_id'])
        submitted = list(stream(app,sid,{'ui_action':action},ScriptedModel(),str(uuid4())))
        study_id = step(submitted,'experiments.study')['study_id']
        assert until(base.study,sid,study_id)['status']=='succeeded'
        study = base.study.result(sid,study_id)
        assert study['best'] and len(study['candidates'])>=2
        choice = dict(study_id=study_id,candidate_id=study['best'])
        if fault:
            def after_adoption(messages):
                current = base._read(sid)
                assert current['document']['study_selection']['candidate_id']==study['best']
                assert current['revision']>record['revision']
                return tool('experiments.draft_update', dict(expected_revision=current['revision'],name='塑料验证'))
            adopted = run(app,sid,'采用第一名并把方案命名为塑料验证，先不运行。',ScriptedModel(
                tool('experiments.study_adopt',dict(choice,continue_planning=True)),after_adoption))
            assert step(adopted,'experiments.study_adopt')['adopted_candidate_id']==study['best']
            assert step(adopted,'experiments.draft_update')['revision']==record['revision']+2
            assert base._read(sid)['document']['name']=='塑料验证'
        else:
            adopted = run(app,sid,'采用刚才排名第一的候选，只更新草稿。',ScriptedModel(tool('experiments.study_adopt',choice)))
            assert step(adopted,'experiments.draft_presentation')['adopted_candidate_id']==study['best']
        record = base._read(sid)
        assert record['review_turn'] and not base.tasks.latest(sid)
        assert record['document']['csv_selection']['table_id']==table
    def confirm(kind, revision, token):
        return list(stream(app,sid,{'ui_action':dict(kind=kind,revision=revision,review_token=token)},
                           ScriptedModel(),str(uuid4())))
    submitted = confirm('experiment_confirm',record['revision'],record['review_turn'])
    task = wait_task(base.tasks,sid,step(submitted,'experiments.run')['experiment_task_id'])
    assert task['status']=='succeeded', task
    identifier = task['experiment_id']
    archived = base.service.get(identifier)
    assert archived['status']=='succeeded'
    if sampled:
        assert archived['config']['train']['spectrum']['sampling']['patch_size'] == 5
        assert '5×5 无重叠块均值' in base.service.artifact(identifier, 'report.html').read_text(encoding='utf-8')
    assert archived['config']['model'].get('kind','plsda') == ('plsr' if regression else 'plsda')
    assert base.service.artifact(identifier, 'model.joblib').stat().st_size > 0
    assert np.isfinite(archived['metrics']['test']['rmse' if regression else 'weighted_f1'])
    analysis = run(app, sid, '核对归档实验的波段权重和VIP。', ScriptedModel(
        enable_kit('results'), tool('experiments.explain_result', {'topic':'coefficients','experiment_id':identifier})))
    receipt = step(analysis, 'experiments.explain_result')
    assert receipt['archived_experiment_id'] == identifier
    assert 'VIP' in receipt['answer'] and identifier[:8] in receipt['answer']
    if sampled:
        replay = list(stream(app,sid,{'ui_action':dict(kind='inference_from_csv',table_id=table,model_id=identifier)},
                             ScriptedModel(),str(uuid4())))
        view = json.loads(step(replay,'experiments.inference_presentation')['inference_card_json'])
        assert view['ready'] and '5×5 无重叠块均值' in str(view) and '训练来源表' in str(view)
        execution = confirm('inference_confirm',view['revision'],view['review_token'])
        replay_id = step(execution,'experiments.inference_run')['inference_run_id']
        service = base.inference.service
        assert wait(service,identifier,replay_id)['status']=='succeeded'
        assert '训练来源表' in service.result(identifier,replay_id)['note']
    unseen = publish(csv_env,tmp_path,kind='none',seed=47,axis=np.arange(1200.,1360.,5.))
    review = list(stream(app,sid,{'ui_action':dict(kind='inference_from_csv',table_id=unseen,model_id=identifier)},
                         ScriptedModel(),str(uuid4())))
    card = json.loads(step(review,'experiments.inference_presentation')['inference_card_json'])
    assert card['ready']
    predicted = confirm('inference_confirm',card['revision'],card['review_token'])
    run_id = step(predicted,'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service,identifier,run_id)['status']=='succeeded'
    if fault:
        requested = run(app,sid,'导出最近一次推理的预测结果。',ScriptedModel(
            tool('experiments.inference_get', dict(query='latest', export_card=True))))
        receipt = step(requested,'experiments.inference_get')
        assert receipt['export_card'] and receipt['result_verified']
        assert (receipt['model_id'], receipt['inference_run_id']) == (identifier, run_id)
        assert '尚未写入文件' in str(requested) and 'destination' not in str(requested)
    output = BytesIO()
    service.export(identifier,run_id,output=output)
    with ZipFile(output) as archive:
        assert json.loads(archive.read('result.json'))['run_id']==run_id
        rows = list(csv.DictReader(archive.read('0.csv').decode('utf-8-sig').splitlines()))
        assert len(rows)==48 and all(row['prediction' if regression else 'class_name'] for row in rows)
        if regression:
            assert np.isfinite([float(row['prediction']) for row in rows]).all()


def test_short_reply_preserves_automatic_review(csv_env, tmp_path):
    extracted(csv_env, tmp_path, check_pending=True)
