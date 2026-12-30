"""Project CSVs join the existing confirmation, Study and inference engines."""
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest

from test_csv_primary_store import application, workspace, csv_env, commit, external, mapping
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.data import DataError
from spectrumagent.experiments.csv_training import prepare_from_csv, split_csv
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.experiments.schema import ExperimentConfig
from test_experiment_conversation import ChatResult, ScriptedModel, enable_kit, machine_for, tool, wait_task
from test_experiment_inference import wait
from test_experiment_study import until
from test_model_planning import run as run_dialogue
from test_experiments import config_for
from test_spectral_extraction import saved, body as extraction_body


AXIS = np.arange(1200., 1690., 5.)


def publish(env, tmp_path, *, kind='classification', group=None, seed=8, bad=None, unit='nm', axis=AXIS, quantity='reflectance', target_unit=None):
    rng = np.random.default_rng(seed)
    X = rng.uniform(.36, .48, size=(48, len(axis)))
    X[1::2] += .07*np.sin(np.arange(len(axis))*.17)
    labels = ['PE','PET']
    features = [f'b{i}' for i in range(len(axis))]
    config = mapping(target=kind)
    config.update(feature_columns=features, sample_column='id' if group=='sample' else None,
                  source_column='id' if group in ('source', 'single_source') else None, batch_column='id' if group=='batch' else None)
    config['values'].update(stage=quantity,quantity=quantity)
    if target_unit:
        config['target_unit'] = target_unit
    config['axis'].update(axis_kind='wavelength', feature_count=len(axis), wavelength_unit=unit,
                          wavelengths=(axis/(1000 if unit=='um' else 1)).tolist())
    stream = StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow([*features,'y','id'])
    for i, values in enumerate(X):
        row = values.tolist()
        if i == 0 and bad == 'nonfinite':
            row[0] = ''
        label = labels[i%2] if kind == 'classification' else i if kind == 'regression' else ''
        if i == 0 and bad == 'missing':
            label = ''
        writer.writerow([*row,label,str(i%2) if group=='single_source' else str(i//8) if group=='sample' else f'{seed}-{i//8}'])
    body = external(env,tmp_path,raw=stream.getvalue().encode(),config=config)
    return commit(env,body)['dataset']['id']


def step(events, name):
    return next(entry['result_summary'] for event, entry in events if event=='step' and entry['tool']==name)


def actions(app, owner, **kwargs):
    return list(machine_for(app,owner,ScriptedModel()).message(**kwargs))


def check_split_review(base, owner, expected, label):
    from spectrumagent.agent import model_views
    from spectrumagent.agent.experiment_context import draft_metadata
    review = base.draft_presentation(owner, base.view(owner))
    assert label in review['draft_summary']
    assert 'draft_split_detail' not in review
    facts = draft_metadata(base, owner)
    partition = model_views.project(facts['partition'], model_views.partition)
    assert partition['split_method'] == expected
    assert not {'test_mask_hex', 'test_partition_sha256', 'split_strategy'} & facts['csv_selection'].keys()
    return review


def fit_reviewed(base, owner):
    """Exercise the same review and confirmation path as an interactive managed run."""
    record = base._read(owner)
    assert record['document']['test'] == {'kind': 'reserved'}
    assert base._config(record, training_only=True).test is None
    review = base.presented(owner, str(uuid4()))
    assert review['can_run'], review.get('issues')
    base.run_confirmed(owner, '确认执行', str(uuid4()))
    completed = base._read(owner)
    assert completed['run_status'] == 'succeeded'
    return completed['experiment_id']


def evaluated(base, identifier, role):
    """Check actual prepared inputs and original identities only after evaluation."""
    folder = base.service.folder(identifier)
    origins = json.loads((folder / f'{role}_origins.json').read_text(encoding='utf-8'))
    with np.load(folder / f'{role}_prepared.npz', allow_pickle=False) as data:
        assert len(origins) == len(data['y']) == len(data['X'])
        return origins, tuple(data['y']), data['wavelengths_nm']


@pytest.mark.parametrize('method',['numbers','stratified','row','test_table'])
def test_project_csv_split_modes(csv_env,tmp_path,method):
    app,worker,caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    group = {'numbers':'sample','stratified':'source','row':None,'test_table':'batch'}[method]
    table = publish(csv_env,tmp_path,group=group,unit='um')
    card = step(actions(app,owner,ui_action={'kind':'csv_start_training','table_id':table}), 'experiments.draft_presentation')
    assert card['input_kind']=='npz' and card['csv_selection'] and card['needs_test'] and not card['draft_ready']
    draft = base._read(owner)['document']
    assert [item['name'] for item in draft['classes']] == ['PE','PET']
    np.testing.assert_allclose(draft['wavelengths_nm'], AXIS, rtol=0, atol=1e-9)
    assert draft['csv_selection']['group_kind'] == {'sample':'confirmed_sample',None:'row'}.get(group,group)
    params = {'numbers':dict(test_numbers=[2,4]),'stratified':dict(test_fraction=.33,seed=33),
              'row':dict(test_fraction=.25,seed=33)}.get(method)
    if method == 'test_table':
        before = base._read(owner)
        with pytest.raises(DataError, match='数据内容一致') as identical:
            split_csv(base, worker.paths, owner, test_table_id=table)
        assert identical.value.code == 'CSV_SPLIT_OVERLAP' and base._read(owner) == before
        params = dict(test_table_id=publish(csv_env,tmp_path,group=group,unit='um',seed=29))
    else:
        # Exercise the structured main-loop tool and its receipt at least once.
        app.state.agent_sessions.activate(owner)
        events = run_dialogue(app, owner, '设置当前 CSV 的测试集', ScriptedModel(tool('experiments.csv_split', params)))
        assert step(events,'experiments.draft_presentation')['draft_ready'],events
    record = base._read(owner)
    if method == 'test_table':
        report = split_csv(base,worker.paths,owner,**params)
        assert (report['training_count'],report['test_count']) == (48,48)
        record = base._read(owner)
    selection = record['document']['csv_selection']
    strategy = {'numbers': ('specified_groups', '同表指定分组留出'), 'test_table': ('external_table', '另一张表')}
    review = check_split_review(base, owner, *strategy.get(method, ('stratified', '同表分层随机留出')))
    assert 'PE ' in review['draft_summary'] and str(tmp_path) not in review['draft_summary']
    assert 'test_mask_hex' not in selection
    # A sealed partition must not be reopened, even with the original parameters.
    with pytest.raises(DataError) as frozen:
        split_csv(base, worker.paths, owner, **params)
    assert frozen.value.code == 'MANAGED_HOLDOUT' and base._read(owner) == record

    identifier = fit_reviewed(base, owner)
    train, y_train, train_axis = evaluated(base, identifier, 'train')
    test, y_test, test_axis = evaluated(base, identifier, 'test')
    for axis in (train_axis, test_axis):
        np.testing.assert_allclose(axis, AXIS, rtol=0, atol=1e-9)
    assert selection['split_counts'] == {'train': len(y_train), 'test': len(y_test)}
    assert len(train) + len(test) == (96 if method == 'test_table' else 48)
    assert set(y_train) == set(y_test) == {1, 2}
    assert selection['class_counts'] == {'PE': y_train.count(1), 'PET': y_train.count(2)}
    assert len({row['row_id'] for row in train + test}) == len(train) + len(test)
    if group:
        key = {'sample': 'sample_id', 'source': 'source', 'batch': 'batch'}[group]
        left, right = ({row[key] for row in records} for records in (train, test))
        assert None not in left | right and left.isdisjoint(right)
        assert (len(left), len(right)) == ((6, 6) if method == 'test_table' else (4, 2))
        if method == 'numbers':
            assert right == {'1', '3'}
    else:
        assert len(y_test) == 12 and y_test.count(1) == y_test.count(2) == 6
        assert '实物独立性未知' in record['document']['notes']
    if method in ('stratified', 'row'):
        assert selection['split_seed'] == 33 and selection['test_fraction'] == params['test_fraction']


def test_project_csv_tail_per_class_split(csv_env, tmp_path):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env, tmp_path, group=None, unit='um')
    prepare_from_csv(base, worker.paths, owner, table)
    with pytest.raises(DataError, match='每类至少保留'):
        split_csv(base, worker.paths, owner, test_tail_per_class=24)
    report = split_csv(base, worker.paths, owner, test_tail_per_class=2)
    assert (report['training_count'], report['test_count']) == (44, 4)
    record = base._read(owner)
    review = check_split_review(base, owner, 'class_tail', '同表按类尾部留出')
    assert '按各类别原表末尾留出 2 行（非随机）' in review['draft_summary']
    assert 'split_seed' not in record['document']['csv_selection']
    identifier = fit_reviewed(base, owner)
    _, y_train, _ = evaluated(base, identifier, 'train')
    _, y_test, _ = evaluated(base, identifier, 'test')
    assert len(y_train) == 44 and list(y_test) == [1, 2, 1, 2]
    assert set(y_train) == set(y_test) == {1, 2}
    assert '末尾' in record['document']['notes'] and '实物独立性未知' in record['document']['notes']
    # Changing metadata alone cannot make copies of reserved observations a new dataset.
    duplicate = publish(csv_env, tmp_path, group='batch', unit='um')
    before = base._read(owner)
    with pytest.raises(DataError) as overlap:
        prepare_from_csv(base, worker.paths, owner, duplicate)
    assert overlap.value.code == 'CSV_PREVIEW_SCOPE' and base._read(owner) == before
    grouped = publish(csv_env, tmp_path, group='batch', unit='um', seed=29)
    prepare_from_csv(base, worker.paths, owner, grouped)
    with pytest.raises(DataError, match='无分组字段'):
        split_csv(base, worker.paths, owner, test_tail_per_class=2)


@pytest.mark.parametrize(('split_first','mode','interpolator'), [
    (False,'numbers','linear'), (True,'ratio','linear'), (False,'table','spline'),
])
def test_nonuniform_csv_resamples_replays_and_trains(csv_env,tmp_path,split_first,mode,interpolator):
    from spectrumagent.experiments import managed
    from spectrumagent.experiments.schema import grid_hint

    app,worker,caller = csv_env
    base,owner = app.state.agent_tools.experiment_dialogue,caller.session_id
    axis = 1200 + np.r_[0.,np.cumsum(np.tile([4.18,4.19],12))]
    table = publish(csv_env,tmp_path,group='source',axis=axis)
    prepare_from_csv(base,worker.paths,owner,table)
    from spectrumagent.agent.experiment_context import draft_metadata

    metadata = draft_metadata(base,owner)
    assert metadata['wavelength_range_nm'] == [axis.min(), axis.max()]
    assert metadata['wavelength_count'] == len(axis)
    assert f'沿用项目 CSV 共享的 {len(axis)} 个波段（{axis[0]:g}–{axis[-1]:g} nm）' in metadata['plan']
    assert '步长 2 nm' in grid_hint(axis)
    if mode == 'table':
        split = dict(test_table_id=publish(csv_env,tmp_path,group='source',seed=27,axis=axis))
    else:
        split = dict(test_fraction=.33) if mode == 'ratio' else dict(test_numbers=[5,6])
    if split_first:
        split_csv(base,worker.paths,owner,**split)
    before = base._read(owner)
    def edit_axis(**fields):
        return base.update(owner,DraftUpdate(expected_revision=base._read(owner)['revision'],axis=fields))
    bad = edit_axis(kind='grid',start_nm=1195.,stop_nm=1280.,step_nm=5.)
    assert '禁止外推' in bad['unapplied_notes'] and base._read(owner) == before
    edit_axis(kind='grid',start_nm=1210.,stop_nm=1280.,step_nm=5.,
              **({'method':interpolator} if interpolator=='spline' else {}))
    edit_axis(kind='crop',start_nm=1215.,stop_nm=1275.)
    if not split_first:
        split_csv(base,worker.paths,owner,**split)
    record = base._read(owner)
    expected = np.arange(1215.,1280.,5.)
    config = base._config(record,training_only=True)
    assert record['document']['test'] == {'kind':'reserved'}
    if split_first:
        assert config.train.binding == before['document']['train']['binding']
    np.testing.assert_array_equal(config.wavelengths_nm,expected)
    samples = managed.resolve(worker.paths,config.train,config.wavelengths_nm,config.classes)
    assert samples.X.shape[1] == len(expected)
    rules = record['document']['csv_selection']['axis_operations']
    assert config.train.operations == rules
    assert [rule['kind'] for rule in rules] == ['resample','crop'] and rules[0]['method']==interpolator
    assert not grid_hint(expected)
    view = base.update(owner,DraftUpdate(expected_revision=record['revision'],
        preprocessing=[dict(op='snv'),dict(op='savgol',window=5,polyorder=2,derivative=2)]))
    assert view['can_review'] and view['auto_delta_nm'] == 5.
    preview = base.study.prepare_structured(owner,str(uuid4()),dict(folds=2,profiles=['sg1'],normalizations=['none'],
        components_min=1,components_max=1,include_current_preprocessing=True),structured=True)[1]
    study_task = base.study.submit_action(owner,str(uuid4()),preview['study_preview_id'])
    state = until(base.study,owner,study_task['study_id'])
    assert state['status']=='succeeded',state
    assert base.study.result(owner,study_task['study_id'])['grouping']=='npz_group'
    base.resume_training(owner)
    token = str(uuid4())
    assert base.presented(owner,token)['can_run']
    task = base.tasks.submit_action(owner,str(uuid4()),revision=base._read(owner)['revision'],review_token=token)
    state = wait_task(base.tasks,owner,task['task_id'])
    assert state['status']=='succeeded',state

    import joblib
    from spectrumagent.experiments.csv_inference import _aligned
    from spectrumagent.preprocess.operators.resample import resample
    mid = state['experiment_id']
    model = joblib.load(base.service.artifact(mid,'model.joblib'))
    assert model.config.resample_method == interpolator
    unlabelled = publish(csv_env,tmp_path,kind='none',seed=36,axis=axis)
    X = base.data_profiles.csv_store.read(unlabelled,cache=False).X
    with pytest.raises(DataError):
        _aligned(X, axis, expected)
    with pytest.raises(DataError, match='外推'):
        _aligned(X, axis, expected+100, interpolator)
    base.inference.prepare_csv(owner,unlabelled)
    review_turn = str(uuid4())
    view = base.inference.presented(owner,review_turn)
    assert view['can_run'] and interpolator in str(view['presentation']['groups']), view
    req = base.inference.config(owner)
    assert req.model_id == mid
    inf = base.inference.service
    run = base.inference.confirm_action(owner,str(uuid4()),revision=base.inference.read(owner)['revision'],
                                        review_token=review_turn)['inference_run_id']
    assert wait(inf,mid,run)['status']=='succeeded'
    assert interpolator in inf.result(mid,run)['note']
    manual,_ = resample(X,dict(source=axis,target=expected,method=interpolator))
    with np.load(inf.folder(mid,run)/'0.npz') as result:
        np.testing.assert_array_equal(result['prediction'],model.predict(manual,expected))


@pytest.mark.parametrize('change', ['crop','split','study'])
def test_reopened_csv_crop_and_resplit(csv_env, tmp_path, change):
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    prepare_from_csv(base, worker.paths, owner, publish(csv_env, tmp_path, group='source'))
    split_csv(base, worker.paths, owner, test_numbers=[5,6])
    base.presented(owner, str(uuid4()))
    base.run_confirmed(owner, '确认执行', str(uuid4()))
    base.resume_training(owner, require_edit=True)
    before = base._read(owner)
    assert before['run_status']=='succeeded' and base.can_crop_wavelength(owner)
    with pytest.raises(DataError) as frozen:
        split_csv(base, worker.paths, owner, test_numbers=[5,6])
    assert frozen.value.code == 'MANAGED_HOLDOUT' and base._read(owner) == before
    if change == 'study':
        app.state.agent_sessions.activate(owner)
        events = run_dialogue(app, owner, '基于当前方案重新发起两折寻优', ScriptedModel(
            enable_kit('experiment','study'), tool('experiments.study_prepare',{'folds':2})))
        preview = step(events,'experiments.study_preview')
        reopened = base._read(owner)
        assert reopened['revision'] == before['revision'] + 1
        assert reopened['document']['csv_selection'] == before['document']['csv_selection']
        assert reopened['document']['train'] == before['document']['train']
        assert not base.view(owner)['can_run']
        task = base.study.submit_action(owner,str(uuid4()),preview['study_preview_id'])
        state = until(base.study,owner,task['study_id'])
        assert state['status'] == 'succeeded',state
        return
    if change == 'crop':
        base.apply_wavelength(owner, before['revision'], bounds=(1200, 1685))
        assert base._read(owner) == before
        base.apply_wavelength(owner, before['revision'], bounds=(1210, 1670))
        assert base._read(owner)['document']['wavelengths_nm'][0] == 1210
    else:
        with pytest.raises(DataError) as resplit:
            split_csv(base, worker.paths, owner, test_numbers=[1,2])
        assert resplit.value.code == 'MANAGED_HOLDOUT' and base._read(owner) == before
        return
    assert base._read(owner)['revision'] == before['revision'] + 1
    assert base._read(owner)['run_status']=='idle'


def test_csv_training_study_crop_report_and_label_free_inference(csv_env,tmp_path,monkeypatch):
    app,worker,caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    table = publish(csv_env,tmp_path,group='source')
    unlabelled = publish(csv_env,tmp_path,kind='none',seed=36)
    prepare_from_csv(base,worker.paths,owner,table)
    split_csv(base,worker.paths,owner,test_numbers=[5,6])
    revision = base._read(owner)['revision']
    result = base.update(owner,DraftUpdate(expected_revision=revision,
        axis=dict(kind='crop',start_nm=1210.,stop_nm=1675.),preprocessing=[dict(op='absorbance'),
        dict(op='savgol',window=7,polyorder=2,derivative=1),dict(op='band_select',method='vip',top_k=10)]))
    assert result['can_review'] and result['auto_delta_nm']==5.
    record = base._read(owner)
    from spectrumagent.sample_set import SnapshotStore
    target = np.asarray(base._config(record, training_only=True).wavelengths_nm)
    np.testing.assert_array_equal(target, AXIS[(AXIS >= 1210.) & (AXIS <= 1675.)])
    assert record['document']['test'] == {'kind': 'reserved'}
    read_snapshot = SnapshotStore.read
    reads = []

    def without_holdout(store, receipt):
        reads.append(receipt.identity.role)
        assert receipt.identity.role != 'test', 'Study opened holdout'
        return read_snapshot(store, receipt)

    with monkeypatch.context() as patch:
        patch.setattr(SnapshotStore, 'read', without_holdout)
        preview = base.study.prepare_structured(owner,str(uuid4()),dict(folds=2,profiles=['raw'],normalizations=['none'],
            components_min=1,components_max=1,include_current_preprocessing=True),structured=True)[1]
        assert preview['study_sampling'] == '沿用项目 CSV 光谱（已冻结快照）'
        assert '按项目 CSV 来源分组' in preview['study_overview'] and 'NPZ' not in preview['study_overview']
        task = base.study.submit_action(owner,str(uuid4()),preview['study_preview_id'])
        state = until(base.study,owner,task['study_id'])
        assert state['status']=='succeeded',state
        result = base.study.result(owner,task['study_id'])
        assert result['grouping']=='npz_group'
        assert 'train' in reads and 'test' not in reads
        with np.load(base.study.folder(task['study_id'])/'training_cache.npz', allow_pickle=False) as cache:
            assert cache['X'].shape == (32, len(target)) and len(set(cache['groups'])) == 4
            assert all(len(set(cache['fold_assignment'][cache['groups']==group]))==1 for group in set(cache['groups']))
    revision = base._read(owner)['revision']
    base.update(owner,DraftUpdate(expected_revision=revision,preprocessing=[dict(op='absorbance'),
        dict(op='savgol',window=7,polyorder=2,derivative=1),dict(op='band_select',method='spa',top_k=10)]))
    turn = str(uuid4())
    assert base.presented(owner,turn)['can_run']
    row = base.tasks.submit_action(owner,str(uuid4()),revision=base._read(owner)['revision'],review_token=turn)
    state = wait_task(base.tasks,owner,row['task_id'])
    assert state['status']=='succeeded',state
    model_id = state['experiment_id']
    assert base.service.get(model_id)['wavelength_importance']['method']=='plsda_vip'
    for role, size in [('train', 32), ('test', 16)]:
        _, y, axis = evaluated(base, model_id, role)
        assert len(y) == size
        np.testing.assert_array_equal(axis, target)
    card = step(actions(app,owner,ui_action={'kind':'inference_from_csv','table_id':unlabelled}), 'experiments.inference_presentation')
    presentation = json.loads(card['inference_card_json'])
    assert presentation['ready'] and not presentation['envi'] and 'CSV 光谱表' in card['inference_card_json']
    action = dict(kind='inference_confirm',revision=presentation['revision'],review_token=presentation['review_token'])
    events = actions(app,owner,ui_action=action)
    run = step(events,'experiments.inference_run')['inference_run_id']
    inference = base.inference.service
    assert wait(inference,model_id,run)['status']=='succeeded'
    result = inference.result(model_id,run)
    assert result['kind']=='csv' and 'accuracy' not in result and result['files'][0]['classified']==48
    with inference.artifact(model_id,run,'0.csv').open(encoding='utf-8-sig',newline='') as stream:
        output = next(csv.DictReader(stream))
    assert {'row_id','source_id','index','class_id','class_name','response_1','response_2'} <= output.keys()

    from test_regression_workflow import _submit_confirmed_inference
    external_bundle = tmp_path/'portable'
    external_bundle.mkdir()
    for name in ('data.csv','metadata.json'):
        (external_bundle/name).write_bytes(worker.store.download(unlabelled,name))
    canonical = InferenceConfig(model_id=model_id,input=dict(kind='csv',paths=[str(external_bundle)]))
    reviewed = inference.inspect(canonical)
    assert str(external_bundle/'metadata.json') in reviewed['sources']
    portable_run = _submit_confirmed_inference(base,owner,model_id,external_bundle,dict(kind='csv'))
    assert wait(inference,model_id,portable_run)['status']=='succeeded'

    file = tmp_path/'predict.csv'
    columns = [f'band{i}' for i in range(len(target))]
    file.write_text('row_id,sample_id,'+','.join(columns)+'\nrow-7,item-2,'+','.join(['0.46']*len(columns))+'\n','utf-8')
    config = InferenceConfig(model_id=model_id,input=dict(kind='csv',paths=[str(file)],
        spectral_columns=columns,wavelengths_nm=target.tolist()))
    run = _submit_confirmed_inference(base,owner,model_id,file,dict(kind='csv',
        spectral_columns=columns,wavelengths_nm=target.tolist()))
    assert wait(inference,model_id,run)['status']=='succeeded'
    with inference.artifact(model_id,run,'0.csv').open(encoding='utf-8-sig',newline='') as stream:
        row = next(csv.DictReader(stream))
    assert row['row_id']=='row-7' and row['sample_id']=='item-2'
    for patch, error in [(dict(wavelengths_nm=(target+.1).tolist()),'INFERENCE_AXIS_MISMATCH'),
                         (dict(spectral_columns=None,wavelengths_nm=None),'INFERENCE_INPUT_INVALID')]:
        invalid = config.model_copy(update={'input':config.input.model_copy(update=patch)})
        with pytest.raises(DataError) as caught:
            inference.inspect(invalid)
        assert caught.value.code==error
    # Re-importing the original mixed table would expose the reserved rows to development.
    before = base._read(owner)
    with pytest.raises(DataError) as locked:
        prepare_from_csv(base, worker.paths, owner, table)
    assert locked.value.code == 'MANAGED_HOLDOUT' and base._read(owner) == before
    assert before['document']['test_usage'] == 'independent_test'


@pytest.mark.parametrize(('target','bad','code'),[
    ('regression','missing','CSV_MISSING_TARGETS'),('none',None,'CSV_CLASSIFICATION_REQUIRED'),
    ('classification','missing','CSV_MISSING_LABELS'),('classification','nonfinite','CSV_NONFINITE')])
def test_invalid_csv_training_does_not_replace_draft(csv_env,tmp_path,target,bad,code):
    app,worker,caller = csv_env
    table = publish(csv_env,tmp_path,kind=target,bad=bad)
    base = app.state.agent_tools.experiment_dialogue
    with pytest.raises(DataError) as caught:
        prepare_from_csv(base,worker.paths,caller.session_id,table)
    assert caught.value.code==code
    assert not (base._read(caller.session_id) or {}).get('document')


@pytest.mark.parametrize('neighborhood',[1,3])
def test_envi_models_accept_only_compatible_csv_spatial_input(csv_env,tmp_path,neighborhood):
    app,_,caller = csv_env
    body = config_for(tmp_path)
    waves = body['wavelengths_nm']
    for role, seed in (('train',17),('test',19)):
        members = []
        for idx, (name, start, stop) in enumerate([('A',0,4),('B',5,9)]):
            path = tmp_path/f'{role}_{name}.hdr'
            raw = np.random.default_rng(seed + idx).integers(2500,12000,(9,10,len(waves)),dtype=np.uint16)
            path.with_suffix('.img').write_bytes(raw.tobytes())
            path.write_text('ENVI\nlines=9\nsamples=10\nbands=9\ndata type=12\ninterleave=bip\nbyte order=0\n'
                            'reflectance scale factor=10000\nwavelength units=nm\nwavelength={'+','.join(map(str,waves))+'}\n','utf-8')
            roi = path.with_suffix('.json')
            roi.write_text(json.dumps(dict(imageHeight=9,imageWidth=10,material_confirmed=True,
                source_signature=dict(hdr_sha256=sha256(path.read_bytes()).hexdigest()),shapes=[
                dict(label=name,shape_type='rectangle',points=[[start,0],[stop,8]])])),'utf-8')
            members.append(dict(header_path=str(path),roi_path=str(roi),sample_id=f'{role}_{name}'))
        body[role] = dict(kind='roi_images',members=members,
            neighborhood=neighborhood,wavelength_unit='nm',mapping_window_nm=5.,nearest_tolerance_nm=0.,
            quality=dict(min_mean=0.,min_std=0.,max_zero_fraction=1.,saturation=None))
    trained = app.state.experiments.run(ExperimentConfig.model_validate(body))
    model_id = trained['experiment_id']
    table = publish(csv_env,tmp_path,kind='none',axis=np.asarray(waves))
    dialogue = app.state.agent_tools.experiment_dialogue
    service = dialogue.inference.service
    config = InferenceConfig(model_id=model_id,input=dict(kind='csv',table_ids=[table]))
    if neighborhood==3:
        with pytest.raises(DataError) as caught:
            service.inspect(config)
        assert caught.value.code=='INFERENCE_STAGE_MISMATCH'
    else:
        dialogue.inference.prepare_csv(caller.session_id,table,model_id=model_id)
        turn = str(uuid4())
        assert dialogue.inference.presented(caller.session_id,turn)['can_run']
        run = dialogue.inference.confirm_action(caller.session_id,str(uuid4()),
            revision=dialogue.inference.read(caller.session_id)['revision'],review_token=turn)['inference_run_id']
        assert wait(service,model_id,run)['status']=='succeeded'


def test_standalone_extraction_does_not_intercept_conversation(saved):
    app,service,caller,*_ = saved
    request = extraction_body(saved).model_copy(update={'standalone':True})
    review = service.prepare(caller,request)
    assert review['draft']['status']=='ready'
    model = ScriptedModel(ChatResult(content='可以继续在对话里配置分类实验。',finish_reason='stop',tool_calls=[]))
    events = list(machine_for(app,caller.session_id,model).message(content='请介绍塑料分类的步骤'))
    assert events[-1][0]=='done' and '配置分类实验' in events[-1][1]['content']
    assert all(item['function']['name']!='draft.propose' for item in model.requests[0][1])
    result = service.commit(caller,review['operation_ref'],review['review_token'])
    assert result['task']['status']=='succeeded' and result['dataset']['storage_kind']=='csv_v3'


def test_readable_extraction_download_keeps_exact_spectra_and_authority(saved):
    from fastapi.testclient import TestClient

    app, service, caller, *_ = saved
    request = extraction_body(saved,'stride',step=2)
    review = service.prepare(caller,request)
    result = service.commit(caller,review['operation_ref'],review['review_token'])
    identifier = result['dataset']['id']
    store = service.store
    originals = {name:store.download(identifier,name) for name in ('data.csv','metadata.json','evidence.json')}
    with TestClient(app) as client:
        client.headers['Authorization'] = 'Bearer ' + app.state.testing_identity.token
        root = f'/api/v1/agent/spectral-tables/{identifier}/files'
        response = client.get(root+'/readable.csv')
        assert response.status_code == 200 and response.content.startswith(b'\xef\xbb\xbf')
        assert response.headers['x-content-sha256'] == sha256(response.content).hexdigest()
        readable = list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))
        original = list(csv.reader(StringIO(originals['data.csv'].decode('utf-8'))))
        assert readable[0] == ['source','region_id','label','1000','1010']
        assert len(readable) == len(original)
        for row, authority in zip(readable[1:],original[1:]):
            assert row[0] == 'image' and row[1:] == [authority[2],*authority[8:]]
        for name, raw in originals.items():
            assert client.get(root+'/'+name).content == raw


def test_release_smoke_uses_unified_csv_endpoints(csv_env, tmp_path):
    from fastapi.testclient import TestClient
    from scripts.verify_frozen_backend import chat_message, verify_csv_workflow

    app = csv_env[0]
    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.testing_identity.token}) as client:
        def read_response(path, body=None):
            response = client.get(path) if body is None else client.post(path, json=body)
            assert response.status_code == 200, response.text
            return response.text

        def request(path, body=None):
            return json.loads(read_response(path, body))

        verify_csv_workflow(request, lambda session, body: chat_message(read_response, session, body), tmp_path)


def test_csv_draft_group_preview_finishes_once_before_split(csv_env, tmp_path):
    from spectrumagent.agent.experiment_receipts import group_preview_reply

    app, _, caller = csv_env
    owner = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    app.state.agent_sessions.activate(owner)
    config = mapping(target='classification')
    config.update(feature_columns=['a','b','c'], source_column='source')
    config['axis'].update(axis_kind='wavelength', feature_count=3, wavelength_unit='nm',
                          wavelengths=[1100., 1150., 1200.])
    raw = 'a,b,c,y,source\n' + ''.join(f'0.{i},0.3,0.4,{i % 2},source-{i}\n' for i in range(1, 7))
    table = commit(csv_env, external(csv_env, tmp_path, raw=raw.encode(), config=config))['dataset']['id']
    model = ScriptedModel(tool('experiments.csv_training_prepare', {'table_id':table}))
    text = '用这张表创建分类训练草稿，请把分组给我预览，暂时不划分、不寻优、不训练。'
    events = run_dialogue(app, owner, text, model)
    assert events[-1][0] == 'clarify', events
    assert '每类 3 组' in events[-1][1]['question'] and '尚未划分' in events[-1][1]['question']
    cards = [v['result_summary'] for k,v in events if k=='step' and v['tool']=='experiments.draft_presentation']
    assert len(cards) == len(model.requests) == 1
    assert not base._read(owner)['document'].get('test') and not base.tasks.latest(owner)
    assert group_preview_reply('先不划分，请预览分组并配置 SNV。', cards[0]) is None
    assert group_preview_reply('建稿，预览分组，按 8:2 划分。', cards[0]) is None
    assert group_preview_reply(text, dict(cards[0], draft_unapplied='未完成')) is None
    assert group_preview_reply(text, dict(cards[0], needs_test=False)) is None


def test_project_table_tools_only_offer_current_metadata_and_prepare(csv_env, tmp_path):
    from spectrumagent.projects import Projects
    from spectrumagent.agent.state import AgentStore
    app, worker, caller = csv_env
    owner = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    table = publish(csv_env, tmp_path, group='source')
    rows = []

    def prepare(messages):
        rows.extend(json.loads(json.loads(messages[-1]['content'])['tables_json']))
        return tool('experiments.csv_training_prepare', {'table_id': rows[0]['table_id']})

    model = ScriptedModel(enable_kit('experiment', 'inputs'), tool('experiments.tables_list', {}), prepare,
                          ChatResult(content='已保存。', finish_reason='stop'))
    app.state.agent_sessions.activate(owner)
    events = run_dialogue(app, owner, '用项目光谱表建立训练方案', model)
    assert len(rows) == 1
    row = rows[0]
    # The model receives typed metadata only. Names and user-defined column titles stay local.
    assert set(row) == {'table_id','spectrum_rows','n_bands','stage','has_target','target_kind',
                        'storage_kind','wavelength_range_nm','sample_grouped','group_kind',
                        'quantity','processing','fit_scope','origin','class_count',
                        'source_count','missing_targets'}
    assert row['has_target'] and row['class_count'] == 2 and row['source_count'] == 6
    assert row['n_bands'] == len(AXIS) and row['missing_targets'] == 0
    assert row['group_kind'] == 'source' and row['sample_grouped'] is False
    assert row['table_id'] == table and row['target_kind'] == 'classification'
    assert row['wavelength_range_nm'] == [1200, 1685] and row['spectrum_rows'] == 48
    assert str(tmp_path) not in str(rows) and 'sha256' not in str(rows)
    assert step(events,'experiments.draft_presentation')['csv_selection']
    assert base._read(owner)['document']['csv_selection']['table_id'] == table
    assert not base.tasks.latest(owner)
    projects = Projects(base.database)
    projects.select(projects.create('another')['id'])
    other = AgentStore(base.database).create_session()['id']
    model = ScriptedModel(enable_kit('experiment', 'inputs'), tool('experiments.tables_list', {}),
                          ChatResult(content='没有表。',finish_reason='stop'))
    events = list(machine_for(app,other,model).message(content='查看项目光谱表'))
    assert json.loads(step(events,'experiments.tables_list')['tables_json']) == []


def test_inference_tool_rejects_complete_but_uncovered_wavelengths(csv_env, tmp_path):
    app, _, caller = csv_env
    owner = caller.session_id
    base = app.state.agent_tools.experiment_dialogue
    model_id = base.service.run(ExperimentConfig.model_validate(config_for(tmp_path)))['experiment_id']
    table = publish(csv_env, tmp_path, kind='none')
    base.inference.prepare_csv(owner, table, model_id)
    view = base.inference.presented(owner, str(uuid4()))
    assert not view['can_run'] and '不包含模型所需的全部波长' in view['question']
    model = ScriptedModel(tool('experiments.inference_get', {}), ChatResult(content='请检查波长。',finish_reason='stop'))
    app.state.agent_sessions.activate(owner)
    events = run_dialogue(app, owner, '检查推理方案是否就绪', model)
    read = step(events,'experiments.inference_get')
    assert read.get('fields_complete') and not read['ready'] and not read['can_run'], read
    assert '尚未通过' in read['question'] and '单独回复' not in read['question']
    assert '尚未通过' in str(model.requests[1][0])
    assert not base.confirmation(owner, 'inference')


def test_regression_study_retains_input_and_target_units(csv_env,tmp_path):
    from spectrumagent.agent.tools.experiments import study_candidate_summary
    app,worker,caller = csv_env
    base,owner = app.state.agent_tools.experiment_dialogue,caller.session_id
    table = publish(csv_env,tmp_path,kind='regression',target_unit='g',group='source',unit='um')
    prepare_from_csv(base,worker.paths,owner,table,test_fraction=1/3)
    text,card = base.study.prepare_structured(owner,str(uuid4()),dict(
        folds=2,profiles=['raw'],normalizations=['none'],model_kinds=['plsr'],
        components_min=1,components_max=2),structured=True)
    assert '预测y（g）' in text and 'RMSE' in text and 'PLS-DA' not in text
    sid = base.study.submit_action(owner,str(uuid4()),card['study_preview_id'])['study_id']
    assert until(base.study,owner,sid)['status']=='succeeded'
    result = base.study.result(owner,sid)
    assert result['target_unit']=='g' and result['goal']=='预测y（g）'
    assert '交叉验证 RMSE' in study_candidate_summary(result['candidates'][0],result['evaluation_target'])['metrics']
    base.study.adopt(owner,sid,result['recommended'])
    cfg = base._config(base._read(owner))
    assert cfg.train.spectrum.quantity=='reflectance' and cfg.train.spectrum.wavelength_unit=='um'
    check_split_review(base, owner, 'random', '同表随机留出')
    assert cfg.target_unit == cfg.train.target_unit == 'g'
    np.testing.assert_allclose(cfg.wavelengths_nm, AXIS, rtol=0, atol=1e-9)
    model = fit_reviewed(base, owner)
    for role in ('train', 'test'):
        np.testing.assert_allclose(evaluated(base, model, role)[2], AXIS, rtol=0, atol=1e-9)
    metadata = base.service.archive.model_metadata(model)
    assert metadata['spectrum']['quantity']=='reflectance' and metadata['target_unit']=='g'
    html = base.service.artifact(model,'report.html').read_text(encoding='utf-8')
    assert all(label in html for label in ('反射率','回归目标 y g','残差','训练集拟合','独立测试'))
    assert '准确率' not in html and '混淆矩阵' not in html


@pytest.mark.parametrize('ranking', ['best','recommended'])
def test_choose_regression_study_by_ids(csv_env, tmp_path, ranking):
    from test_model_planning import run, steps
    from test_experiment_conversation import ScriptedModel, tool
    app, worker, caller = csv_env
    base, owner = app.state.agent_tools.experiment_dialogue, caller.session_id
    app.state.agent_sessions.activate(owner)
    table = publish(csv_env, tmp_path, kind='regression', target_unit='g', group='source', seed=8)
    prepare_from_csv(base, worker.paths, owner, table, test_fraction=1/3)
    _, card = base.study.prepare_structured(owner, str(uuid4()), dict(
        folds=2, profiles=['raw','sg1'], normalizations=['none','l2'], model_kinds=['plsr'],
        components_min=1, components_max=4), structured=True)
    sid = base.study.submit_action(owner, str(uuid4()), card['study_preview_id'])['study_id']
    assert until(base.study,owner,sid)['status']=='succeeded'
    result = base.study.result(owner,sid)
    assert result['best'] != result['recommended']
    before = base._read(owner)
    for invalid in ({}, dict(study_id=sid), dict(candidate_id=result['best']),
                    dict(study_id=str(uuid4()), candidate_id=result['best']), dict(study_id=sid, candidate_id=999)):
        rejected = run(app,owner,'把推荐方案用上',ScriptedModel(tool('experiments.study_adopt', invalid)))
        assert not any(k=='step' and p['status']=='ok' for k,p in rejected)
        assert base._read(owner)==before and not base.tasks.latest(owner)
    text = '就按误差最低的来' if ranking=='best' else '用一倍标准误规则推荐的那套'
    selected = dict(study_id=sid, candidate_id=result[ranking])
    events = run(app, owner, text, ScriptedModel(tool('experiments.study_adopt', selected)))
    assert 'experiments.study_adopt' in steps(events), events
    saved = base._read(owner)
    assert saved['document']['study_selection']['candidate_id']==selected['candidate_id']
    assert saved['revision']==before['revision']+1 and not base.tasks.latest(owner)


def test_grouped_csv_rejection_is_actionable_and_replayed(csv_env, tmp_path):
    from spectrumagent.agent.conversation import journal_messages
    from test_single_loop_agent import Model, enable, send

    app, worker, caller = csv_env
    base, sid = app.state.agent_tools.experiment_dialogue, caller.session_id
    app.state.agent_sessions.activate(sid)
    table = publish(csv_env, tmp_path, group='single_source')
    prepare_from_csv(base, worker.paths, sid, table)
    original = base._read(sid)
    for params, reason, hint in [
        (dict(test_tail_per_class=2), 'csv_tail_requires_ungrouped', '无分组字段'),
        (dict(test_fraction=.3), 'group_fraction_needs_two_groups', '调整比例无法解决'),
    ]:
        model = Model(enable('experiment', 'inputs'), tool('experiments.csv_split', params))
        events = send(app, sid, '调整该表的测试集划分', model)
        assert any(k == 'step' and v['tool'] == 'experiments.csv_split' for k, v in events), events[-3:]
        result = step(events, 'experiments.csv_split')
        assert result.get('reason_code') == reason, result
        assert result['committed'] is False and base._read(sid) == original
        assert events[-1][0] == 'clarify', events[-1]
        text = events[-1][1]['question']
        assert hint in text and '独立测试表' in text and '原方案未改动' in text, text
        history = journal_messages(base.database, sid)
        assert any(reason in msg['content'] and hint in msg['content'] for msg in history), history[-2:]
