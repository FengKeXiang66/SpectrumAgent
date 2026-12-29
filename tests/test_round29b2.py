"""29B.2. Synthetic sources only. No jobs, estimator fitting or model inference."""
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from spectral.io import envi

from backend.database import connect_database
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.csv_store import CsvStore
from spectrumagent.data import DataError
from spectrumagent.experiments import managed, inputs, study
from spectrumagent.experiments.saved_spectra import LocalReview, prepare_saved
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.experiments.study_metrics import SampleScorer
from spectrumagent.extraction.models import Prepare
from spectrumagent.sample_set import SnapshotStore
from test_round29b1 import application, workspace, csv_env, load
from spectrumagent.experiments import service, managed_archive, inference
from spectrumagent import projects
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments.schema import SampleDefinition
from PIL import Image
from test_spectral_extraction import document


@pytest.fixture(autouse=True)
def no_jobs(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected job or fit')
    for cls, name in [(service.ExperimentModel,'fit'),(service.ExperimentModel,'predict'),
                      (study.StudyService,'run'), (study.SpectralPipeline,'fit_transform'),
                      (study,'fit_estimator'), (study,'responses_for')]:
        monkeypatch.setattr(cls, name, forbidden)


def scene(env, tmp_path, *, tiny=False):
    app, worker, caller = env
    state = app.state
    base = state.agent_tools.experiment_dialogue
    caller = caller.model_copy(update={'channel':'native-extraction'})
    labels = [LabelStore(worker.paths.database).add(SimpleLabelRequest(project_id=caller.project_id,
              name=f'class-{i}', color_hex='#112233')) for i in range(2)]
    tmp_path = tmp_path/'raw'
    tmp_path.mkdir()
    selected, assignments, arrays = [], {}, []
    views = ('abcd', [0,0,1,1]) if tiny else ('aabcdex', [0,0,0,1,1,1,0])
    for i, (sample,label) in enumerate(zip(*views)):
        X = np.arange(100.,dtype=np.float64).reshape(5,5,4)**2/1234 + i + .123456789
        if i == 6:
            X[:] = 0
        arrays.append(X)
        header = tmp_path/f'view{i}.hdr'
        envi.save_image(str(header), X, dtype=np.float64, ext='.dat', metadata={
            'wavelength':[1000,1010,1020,1030], 'wavelength units':'nm', 'reflectance scale factor':10,
            'physical quantity':'reflectance','processing':'none'})
        sid = str(state.dataset_registry.import_path(str(header), raw=True).datasets[0].id)
        doc = document(sid, X.shape)
        for entry, saved in zip(doc['classes'], labels):
            entry['code'] = saved['code']
        doc['regions'][0]['class_index'] = label
        version = state.annotation_sessions.import_external(sid, doc)['id']
        selected.append(dict(cube_id=sid, annotation_version_id=version))
        assignments[sid] = sample
    request = Prepare(session_id=caller.session_id, client_request_id=str(uuid4()), inputs=selected,
        method='region_center', name='local scene', ordinary_without_complete_batches=True,
        parameters=dict(target_kind='classification', grouping_basis='unknown'))
    service = state.extraction
    view = service.prepare(caller, request)
    table = service.commit(caller, view['operation_ref'], view['review_token'])['dataset']['id']
    record = CsvStore(worker.paths).record(table)
    review = LocalReview(project_id=caller.project_id, snapshot_id=record['snapshot_id'],
        evidence_sha256=record['evidence_sha256'], revision=1, quantity='reflectance', processing='none',
        divisor=10, wavelength_unit='nm', mode='MAPPED', assignments=assignments, window=1,
        quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None))
    return base, state.annotation_sessions, caller.session_id, table, review, np.array(arrays)


def test_saved(csv_env, tmp_path, monkeypatch, record_property):
    base, sessions, owner, table, review, raw = scene(csv_env, tmp_path)
    paths = base.service.paths
    with pytest.raises(DataError):
        prepare_saved(base, sessions, owner, table, review.model_copy(update={'divisor':1.}))
    assert base.sampling.prepare_training(base.sampling.caller(owner), table, review.model_dump(),
                                          request_id=str(uuid4())) == 1
    base.update(owner, DraftUpdate(expected_revision=1, test_usage='none'))
    cfg = base._config(base._read(owner))
    data = load(base,cfg)
    with connect_database(paths.database) as db:
        proof, receipt, _ = managed.registered(db, cfg.train.binding)
    snap = SnapshotStore(paths).read(receipt)
    assert len(proof['saved']['members']) == 7 and len(snap.X) == 6
    assert snap.X.dtype == np.float64 and np.array_equal(snap.X,raw[:6,2,2])
    assert np.array_equal(data.X,raw[:6,2,2]/10)
    assert snap.metadata.geometry.spatial.rows == [2]*6
    assert [r['row_id'] for r in data.origins] == snap.metadata.rows.row_ids
    with monkeypatch.context() as trap:
        trap.setattr(CsvStore, 'read', lambda *a,**kw: pytest.fail('parent reopened'))
        trap.setattr(sessions.registry, 'readable', lambda *a,**kw: pytest.fail('image reopened'))
        base.study.prepare_structured(owner, str(uuid4()), dict(folds=2, profiles=['raw'],
            normalizations=['none'], components_min=1, components_max=1,
            sample_mode='MAPPED', sample_minimum_valid=1, evaluation_target='sample'), structured=True)
        with connect_database(paths.database) as db:
            draft = base.study._active_preview(owner, db)
        config = ExperimentConfig.model_validate(draft['config'])
        data, (groups, folds, support, _) = base.study.prepare_evaluation(draft, config, lambda **kw:None)
        assert groups[0] == groups[1] and len(folds) == 2
        for train,valid in folds:
            assert not set(groups[train]) & set(groups[valid])
        scorer = SampleScorer(config, data)
        assert sorted(support.values()) == [2,3]
        a,b = data.y[0],data.y[3]
        scored = scorer.score([a,b,a,b,b,a])
        assert (scored['total'],scored['included'],scored['correct'],scored['unclassified']) == (6,5,3,1)
        assert scored['metrics']['accuracy'] == .6 and scored['exclusion_counts'] == {
            'truth_unavailable':1, 'insufficient':1}
        assert scored['failure_counts'] == {'tie':1}
        with pytest.raises(ValueError):
            scorer.score([a], [0])
        with pytest.raises(ValueError):
            scorer.score([0]*6)
        # Real OOF assembly and ranking with both numerical boundaries substituted.
        trap.setattr(study, 'SpectralPipeline', lambda steps: SimpleNamespace(
            fit_transform=lambda X,*a,**kw:X, transform=lambda X:X))
        trap.setattr(study, 'make_estimator', lambda *a:object())
        trap.setattr(study, 'fit_estimator', lambda *a,**kw:None)
        responses = dict(zip(data.X[:,0], [a,b,a,b,b,a]))
        trap.setattr(study, 'responses_for', lambda model, kind, X, labels:
                     np.asarray([labels==responses[row[0]] for row in X],float))
        result = study.evaluate(config, data, folds, draft['options'], lambda **kw:None, groups)
        row = result['candidates'][0]
        assert result['best'] == row['id'] and result['aggregation'] == 'pooled_oof'
        assert row['cv_accuracy'] == .6 and row['cv_f1'] == scored['metrics']['macro_f1']
        assert 'fold_f1_sd' in row and 'cv_f1_sd' not in row
        from spectrumagent.agent.study_receipt import candidate_metrics, metadata
        public = candidate_metrics(row, metadata(result), archive=True)
        assert public['cv_f1'] == row['cv_f1'] and 'rows' not in str(public)
        record_property('oof', f"{row['cv_f1']} sd={row['fold_f1_sd']}")
        conflict = SimpleNamespace(y=data.y.copy(),origins=data.origins)
        conflict.y[1] = b
        report = SampleScorer(config,conflict).score([a,b,a,b,b,a])
        assert report['included'] == 4 and report['exclusion_counts']['truth_conflict'] == 1
        with pytest.raises(ValueError):
            study.group_kind(config.model_copy(update={'sample_evaluation':SampleDefinition(mode='IMAGE')}),
                             dict(evaluation_target='sample',grouping='auto'))
        # Reuse the identical labels and ordering for the historical HDR protocol.
        from spectrumagent.experiments.sample_evaluation import aggregate, source_ref
        old = [str(tmp_path/'raw'/f'view{i}.hdr') for i in range(7)]
        definition = dict(scorer.definition, mapping=[dict(source_ref=source_ref(s), sample_id=obj)
                          for s,obj in zip(old, 'aabcdex')])
        previous = aggregate([('test',data.y,[a,b,a,b,b,a],[dict(source=s) for s in old[:6]])],
                             config.classes, definition, {'test':old})['roles']['test']
        assert previous['metrics']['macro_f1'] == row['cv_f1']
    precision(tmp_path, data, cfg, record_property)
    pixel = archive(base.service, cfg)
    partial = dict(review.assignments)
    partial.pop(next(reversed(partial)))
    prepare_saved(base,sessions,owner,table,review.model_copy(update=dict(window=3, revision=2,assignments=partial)))
    base.update(owner, DraftUpdate(expected_revision=base._read(owner)['revision'], test_usage='none'))
    window = base._config(base._read(owner))
    assert window.train.roster is None
    assert '3×3 邻域均值' in study.sampling_text(window.train)
    assert '无重叠' not in study.sampling_text(window.train)
    with pytest.raises(ValueError):
        study.group_kind(window.model_copy(update={'sample_evaluation':SampleDefinition(mode='MAPPED')}),
                         dict(evaluation_target='sample',grouping='auto'))
    assert np.allclose(load(base,window).X, raw[:6,1:4,1:4].mean(axis=(1,2))/10,rtol=0,atol=1e-14)
    with pytest.raises(DataError):
        load(base,cfg)
    with monkeypatch.context() as trap:
        trap.setattr(CsvStore, 'read', lambda *a,**kw:pytest.fail('mixed parent'))
        trap.setattr(sessions.registry, 'readable', lambda *a,**kw:pytest.fail('training raw'))
        checked = base.service.archive.managed_evidence(pixel)
        assert checked['read_only'] and not checked['can_resume'] and checked['members'] == 7
        paint(base.service, pixel, cfg, raw[0], tmp_path)
        paint(base.service, archive(base.service,window), window, raw[0], tmp_path)
    assert np.array_equal(CsvStore(paths).read(table, cache=False).X, raw[:,2,2])
    check_holdout(base, sessions, owner, table, review, monkeypatch)


def test_image_holdout(csv_env, tmp_path, monkeypatch):
    base, sessions, owner, table, review, _ = scene(csv_env, tmp_path, tiny=True)
    review = review.model_copy(update={'mode':'IMAGE', 'assignments':{}})
    check_holdout(base, sessions, owner, table, review, monkeypatch)


def check_holdout(base, sessions, owner, table, review, monkeypatch):
    from spectrumagent.experiments.conversation import DraftIssue
    from spectrumagent.experiments.csv_inference import guard_tables
    paths = base.service.paths
    prepare_saved(base, sessions, owner, table, review.model_copy(update={'revision':3}), test_fraction=.33)
    active = base._read(owner)
    with pytest.raises(DraftIssue, match='留出'):
        base._config(active)
    cfg = base._config(active, training_only=True)
    with connect_database(paths.database) as db:
        proof, _, doc = managed.registered(db, cfg.train.binding)
        held = managed.reserved_scope(db, doc)
    images = {row['cube_id'] for row in held['images']}
    train = {row['cube_id'] for row in proof['saved']['members']}
    assert images and not images & train and cfg.train.roster.mode == review.mode
    if review.mode == 'MAPPED':
        assert len(images | train) == 7
        assert not {review.assignments[i] for i in images} & {review.assignments[i] for i in train}
    else:
        assert len(images | train) == 4 and len(set(cfg.train.roster.identities.values())) == len(train)
    cube = next(iter(images))
    stored, _ = sessions.registry.get(cube)
    monkeypatch.setattr(CsvStore, 'read', lambda *a,**kw:pytest.fail('mixed parent after hold'))
    monkeypatch.setattr(sessions.registry, 'readable', lambda *a,**kw:pytest.fail('raw after hold'))
    assert len(load(base,cfg).X) == len(proof['saved']['positions'])
    for action in [lambda:guard_tables(paths, [table]),
                   lambda:guard_tables(paths, files=[CsvStore(paths).root()/'spectra'/table/'data.csv']),
                   lambda:managed.guard_images(paths, stored.header_path),
                   lambda:managed.guard_images(paths, stored.data_path),
                   lambda:prepare_saved(base, sessions, owner, table, review),
                   lambda:managed_archive.capture(paths, cfg)]:
        with pytest.raises(DataError):
            action()


def precision(tmp_path, data, cfg, record_property):
    from spectrumagent.sample_set.samples import convert
    from test_round29a import loss
    bound = 1e-7
    opt = SimpleNamespace(max_per_class=None, sampling_seed=42, neighborhood=1, wavelength_unit='nm',
                          mapping_window_nm=1.,nearest_tolerance_nm=0.,evaluation_unit='center_pixel')
    members = [(SimpleNamespace(sample_id=str(i),batch=None),tmp_path/'raw'/f'view{i}.hdr',
                tmp_path/'raw'/f'view{i}.dat',np.asarray([12]),[1]) for i in range(6)]
    old = inputs._sample_centers(opt,cfg.wavelengths_nm,cfg.classes,members,[data.y],{},0,None)
    cast, comparison = convert(data.X,[o['row_id'] for o in data.origins],loss(bound))
    assert np.array_equal(old.X,cast) and np.array_equal(old.y,data.y)
    assert all(o['row']==o['col']==2 for o in old.origins)
    error = np.max(abs(data.X-old.X))
    assert 0 < error == comparison['measured_max'] <= bound
    record_property('max_absolute_error',str(error))
    record_property('old_vs_explicit',str(np.max(abs(old.X-cast))))


def archive(svc, cfg):
    # Real archive parser and file hashes. Inert bytes at the model boundary, never unpickled.
    identifier = str(uuid4())
    with connect_database(svc.paths.database) as db:
        projects.register(db,'experiment',identifier)
    folder = svc.folder(identifier)
    folder.mkdir(parents=True)
    config = cfg.model_dump(mode='json')
    service.write_json(folder/'config.json',config)
    service.write_json(folder/managed_archive.FILE, managed_archive.capture(svc.paths, cfg))
    (folder/'model.joblib').write_bytes(b'non-executable synthetic marker')
    artifacts = {p.name:dict(sha256=inputs.sha256(p),bytes=p.stat().st_size) for p in folder.iterdir()}
    service.write_json(folder/'result.json',dict(status='succeeded', experiment_id=identifier, csv_partition={},
                       config=config, artifacts=artifacts, model_sha256=artifacts['model.joblib']['sha256'], environment={}))
    service.write_json(folder/'status.json',dict(status='succeeded'))
    return identifier


def paint(svc, identifier, cfg, X, tmp_path):
    engine = inference.InferenceService(svc)
    meta = svc.archive.model_metadata(identifier)
    rule = meta['spatial']
    assert inference.supports_envi_staining(meta)
    assert not inference.supports_envi_staining(dict(meta,task_type='regression'))
    assert not inference.supports_envi_staining(dict(meta,spatial=None))
    assert not inference.supports_envi_staining(dict(meta,neighborhood=5))
    header = tmp_path/'raw'/'view0.hdr'
    spec = inference.ENVIInference(kind='envi',paths=[str(header)], wavelength_unit='nm',
        mapping_window_nm=1., nearest_tolerance_nm=0., quality=rule['quality'],
        region=dict(mode='box',row_start=1,row_end=5,col_start=1,col_end=5))
    config = inference.InferenceConfig(model_id=identifier,input=spec)
    region = engine.inspect(config,register=False)['images'][str(header)]['region']
    with pytest.raises(DataError):
        inference.envi_mapping(header,spec,cfg.wavelengths_nm,spatial=dict(rule,quantity='dn'))
    with pytest.raises(DataError):
        inference.envi_mapping(header,spec,cfg.wavelengths_nm,spatial=dict(rule,axis_nm=[1.,2.]))
    with pytest.raises(DataError):
        inference.envi_mapping(header,spec,cfg.wavelengths_nm,spatial=dict(rule,quality={}))
    captured = []
    def predict(values, axis):
        captured.append(values.copy())
        return np.arange(len(values))%2+1
    fake = SimpleNamespace(config=cfg,classes_=[1,2],predict=predict)
    k = cfg.train.neighborhood
    folder = svc.folder(identifier)
    engine._image(header,spec,fake,folder,k,lambda **kw:None,lambda:None,region_info=region,spatial=rule)
    n = 5-k
    expected = [X[i:i+k,j:j+k].mean(axis=(0,1))/10 for i in range(1,n+1) for j in range(1,n+1)]
    assert captured[0].dtype == np.float64
    np.testing.assert_allclose(captured[0],expected,atol=1e-15,rtol=0)
    with np.load(folder/f'{k}.npz',allow_pickle=False) as saved:
        mask = saved['valid_mask']
        assert mask.sum()==n*n and saved['crop_box'].tolist()==[1,5,1,5]
        assert np.all(saved['exclusion_reason'][~mask]==4)
        assert saved['prediction_map'][mask].tolist()==[1,2]*(n*n//2)
    colors = inference.class_palette(fake.classes_,cfg.classes,cfg.class_colors)
    with Image.open(folder/f'{k}.png') as image:
        assert tuple(np.array(image)[mask][0]) == colors['1']
        if k>1:
            assert tuple(np.array(image)[0,0]) == inference.BACKGROUND_COLORS['other']


def test_no_unverified_staining_or_groups():
    from spectrumagent.experiments.schema import ArchiveInput
    spec = ArchiveInput(kind='npz',paths=['unopened.npz'],spectra_key='X',groups_key='groups',
                        input_stage='spectra',neighborhood=1,evaluation_unit='spectrum')
    cfg = SimpleNamespace(train=spec, sample_evaluation=SampleDefinition(mode='IMAGE'),workspace_evidence=None)
    with pytest.raises(ValueError,match='NPZ'):
        study.group_kind(cfg,dict(evaluation_target='sample',grouping='auto'))
    assert not inference.supports_envi_staining(spec.model_dump())
    assert not inference.supports_envi_staining(dict(spec.model_dump(),evaluation_unit="center_pixel"))
    assert inference.region_pixel_inference_note(dict(input_stage='roi_images',evaluation_unit='region'))

