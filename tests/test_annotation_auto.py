"""L2 HTTP lifecycle, archived-model numerics and protection of human labels."""
import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from test_experiments import workspace, config_for
from test_sam_annotation import scene
from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation.automatic import AutoStart, AutoRead, AutoReview, AutoPick, AutoPreview, object_mask, foreground_points
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from spectrumagent.experiments.schema import ExperimentConfig


def wait(service, cube, ref):
    deadline = monotonic()+12
    while monotonic() < deadline:
        job = service.read(cube, ref)
        if job['status'] not in ('queued', 'running', 'canceling'):
            return job
        sleep(.01)
    raise AssertionError('Automatic annotation worker did not finish')


def masks(shape=(12, 18)):
    first = np.zeros(shape, bool); first[2:8, 3:9] = True
    second = np.zeros(shape, bool); second[2:8, 11:17] = True
    return [{'segmentation': mask, 'predicted_iou': .95, 'stability_score': .99}
            for mask in [first, first.copy(), second, np.ones(shape, bool)]]


@pytest.fixture
def auto(scene, monkeypatch):
    app, identity, cube, label, data = scene
    service = app.state.automatic_annotation
    service.sam.weight_hash = 'b'*64
    monkeypatch.setattr(service, '_masks', lambda *args: masks())
    yield service, app, identity, cube, label, data
    service.executor.shutdown(wait=True)


def start(service, cube, **overrides):
    if 'image_label_id' not in overrides:
        overrides['image_label_id'] = next((r[0] for r in service.sessions.drafts.labels(cube) if r[2]=='PP'), None)
    return service.start(cube, AutoStart(revision=service.sessions._state(cube).revision,
        view={'bands': [5, 3, 1]}, min_pixels=4, **overrides))['job_ref']


def test_pick_and_preview_use_canvas_coordinates_without_accepting_regions(auto):
    import base64
    from io import BytesIO
    from PIL import Image
    service,app,identity,cube,_,_=auto
    ref=start(service,cube);job=wait(service,cube,ref)
    picked=service.pick(cube,AutoPick(job_ref=ref,point=[4,12]))
    assert picked['candidate_ref'] == job['candidates'][1]['candidate_ref']
    assert service.pick(cube,AutoPick(job_ref=ref,point=[0,0]))['candidate_ref'] is None
    with pytest.raises(DataError):service.pick(cube,AutoPick(job_ref=ref,point=[12,0]))
    preview=service.preview(cube,AutoPreview(job_ref=ref,candidate_ref=job['candidates'][0]['candidate_ref']))
    rgba=np.asarray(Image.open(BytesIO(base64.b64decode(preview['png_base64']))).convert('RGBA'))
    assert rgba[4,12,3] > 0, 'Other pending objects must remain visible while one is selected'
    assert preview['focus_bounds'] == [2,3,8,9], 'Screen-space focus must follow the selected original object'
    assert tuple(rgba[2,3]) == (255,230,0,255), 'Selected outline must be opaque and distinct from pending fill'
    assert tuple(rgba[1,3]) == (12,18,26,255), 'Dark keyline keeps focus visible on bright objects'
    assert tuple(rgba[4,12]) == (*bytes.fromhex(auto[4]['color_hex'][1:]),255)
    other=service.preview(cube,AutoPreview(job_ref=ref,candidate_ref=job['candidates'][1]['candidate_ref']))
    assert other['focus_bounds'] == [2,11,8,17]
    overview=service.preview(cube,AutoPreview(job_ref=ref))
    assert overview['focus_bounds'] is None
    assert service.sessions.drafts.get(cube) is None
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as client:
        root=f'/api/v1/datasets/{cube}/annotations/auto/pick'
        assert client.post(root,json={'job_ref':ref,'point':[4,12]}).json() == picked
        assert client.post(root,json={'job_ref':ref,'point':[-1,0]}).status_code == 400


def test_scanner_bands_are_filtered_but_boundary_objects_get_small_object_prompts():
    mask=np.zeros((100,200),bool);mask[:,0:8]=True
    assert object_mask({'segmentation':mask},mask.shape) is None
    mask[:]=False;mask[20:40,0:8]=True
    assert object_mask({'segmentation':mask},mask.shape) is not None
    rgb=np.zeros((100,200,3),np.uint8);rgb[:,0:8]=255;rgb[40:47,90:98]=200
    points=foreground_points(rgb)
    assert len(points) == 1
    x,y=points[0]*[200,100];assert 90<=x<98 and 40<=y<47


def test_nested_masks_produce_one_complete_candidate_and_keep_existing_labels(auto,monkeypatch):
    service,_,_,cube,label,_=auto
    whole=np.zeros((12,18),bool);whole[2:10,3:11]=True
    part=np.zeros((12,18),bool);part[3:8,4:9]=True
    monkeypatch.setattr(service,'_masks',lambda *args:[{'segmentation':part,'predicted_iou':.99}, {'segmentation':whole,'predicted_iou':.9}])
    ref=start(service,cube);job=wait(service,cube,ref)
    assert len(job['candidates']) == 1 and job['candidates'][0]['pixel_count'] == 36
    service.review(cube,AutoReview(job_ref=ref,candidate_ref=job['candidates'][0]['candidate_ref'],revision=0,action='accept'))
    repeated=wait(service,cube,start(service,cube))
    assert repeated['candidates'] == [] and repeated['covered_count'] > 0
    assert service.sessions._state(cube).revision == 1


@pytest.mark.parametrize("keep_first", [False, True])
def test_finalize_pending_regions_after_rejecting_one(auto, monkeypatch, keep_first):
    service, app, identity, cube, label, _ = auto
    items = []
    for col in (1, 7, 13):
        mask = np.zeros((12, 18), bool)
        mask[2:9, col:col+5] = True
        items.append(dict(segmentation=mask, predicted_iou=.95, stability_score=.99))
    monkeypatch.setattr(service, '_masks', lambda *args: items)
    ref = start(service, cube, image_label_id=label['id'])
    job = wait(service, cube, ref)
    assert len(job['candidates']) == 3
    root = f'/api/v1/datasets/{cube}/annotations/auto'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        revision = 0
        for action in (['non_target', 'accept'] if keep_first else ['non_target']):
            candidate = job['candidates'][revision]
            result = client.post(root+'/review', json=dict(job_ref=ref, revision=revision,
                candidate_ref=candidate['candidate_ref'], action=action))
            assert result.status_code == 200, result.text
            revision = result.json()['revision']
        result = client.post(root+'/decide', json=dict(job_ref=ref, revision=revision, action='finalize'))
        assert result.status_code == 200, result.text
        regions = service.sessions.drafts.get(cube)['document']['regions']
        assert len(regions) == len({r['region_id'] for r in regions}) == 2
        assert {r['provenance']['auto_candidate_ref'] for r in regions} == {
            c['candidate_ref'] for c in job['candidates'][1:]}


def test_real_http_candidates_preview_review_save_restart_and_idempotency(auto, workspace):
    service, app, identity, cube, label, _ = auto
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        root = f'/api/v1/datasets/{cube}/annotations/auto'
        assert client.get(root+'/models').status_code in (404, 405)
        response = client.post(root+'/start', json={'revision': 0, 'image_label_id': label['id'], 'view': {'bands': [5, 3, 1]}, 'min_pixels': 4})
        assert response.status_code == 200, response.text
        ref = response.json()['job_ref']
        job = wait(service, cube, ref)
        assert job['status'] == 'ready', job
        assert len(job['candidates']) == 2  # Duplicate and whole-image background removed.
        assert all(c['pixel_count'] == 16 for c in job['candidates'])
        assert service.sessions.drafts.get(cube) is None  # Generation is never acceptance.
        preview = client.post(root+'/preview', json={'job_ref': ref})
        assert preview.status_code == 200 and preview.json()['png_base64']
        request = dict(job_ref=ref, candidate_ref=job['candidates'][0]['candidate_ref'],
                       revision=0, action='accept')
        assert client.post(root+'/review', json=dict(request,label_id=label['id'])).is_error
        accepted = client.post(root+'/review', json=request)
        assert accepted.status_code == 200, accepted.text
        assert client.post(root+'/review', json=request).json() == accepted.json()
        assert client.post(root+'/read', json={'job_ref': ref}).json()['candidates'][1]['status'] == 'pending'
        request.update(candidate_ref=job['candidates'][1]['candidate_ref'], revision=1)
        assert client.post(root+'/review', json=request).status_code == 200
        state = service.sessions._state(cube)
        assert np.count_nonzero(state.label_map >= 0) == 32
        document = service.sessions.drafts.get(cube)['document']
        assert len(document['regions']) == 2
        provenance = document['regions'][0]['provenance']
        assert provenance['review_status'] == 'human_accepted'
        assert provenance['segmentation_model']['weight_hash'] == 'b'*64
        assert provenance['original_rows'] and provenance['edge_trim']['radius'] == 1
        saved = client.post(f'/api/v1/datasets/{cube}/annotations/save', json={})
        assert saved.status_code >= 400
        checked = client.post(root+'/decide',json=dict(action='checked',job_ref=ref,revision=2))
        assert checked.is_success, checked.text
        summary = client.post(root+'/summary', json=dict(cube_ids=[cube])).json()
        assert summary['operation'], summary
        assert summary['items'][0]['classes'] == {'PP': 2}
        body = dict(operation=summary['operation'], revisions={cube:checked.json()['revision']})
        response = client.post(root+'/submit', json=body)
        assert response.is_success, response.text
        result = response.json()['results'][0]
        assert 'saved' in result, result
        assert service.sessions.read_version(result['saved']['id'])['document'] == document
        assert client.post(root+'/submit', json=body).json() == response.json()
    restarted = create_app(workspace, EngineIdentity())
    recovered = restarted.state.automatic_annotation.read(cube, ref)
    assert [c['status'] for c in recovered['candidates']] == ['accepted', 'accepted']


def test_generation_excludes_existing_and_review_protects_new_human_pixels(auto):
    service, _, _, cube, label, _ = auto
    mask = np.zeros((12, 18), bool); mask[4, 4] = True
    service.sessions.edit(cube, mask, action='confirm', label_id=label['id'])
    ref = start(service, cube)
    job = wait(service, cube, ref)
    assert job['status'] == 'ready', job
    assert job['candidates'][0]['pixel_count'] == 15
    changed = np.zeros_like(mask); changed[4, 5] = True
    service.sessions.edit(cube, changed, action='uncertain')
    revision = service.sessions._state(cube).revision
    request = AutoReview(job_ref=ref, candidate_ref=job['candidates'][0]['candidate_ref'],
        revision=revision, action='accept')
    with pytest.raises(DataError) as caught:
        service.review(cube, request)
    assert caught.value.code == 'AUTO_OVERLAP'
    assert service.sessions._state(cube).label_map[4, 5] == -2
    request.candidate_ref = job['candidates'][1]['candidate_ref']
    service.review(cube, request)  # Non-overlapping candidates survive unrelated human edits.


def test_revision_source_reject_and_undo_rules(auto):
    service, _, _, cube, label, _ = auto
    ref = start(service, cube); job = wait(service, cube, ref)
    first, second = job['candidates']
    accepted = AutoReview(job_ref=ref, candidate_ref=first['candidate_ref'], revision=0,
                         action='accept')
    service.review(cube, accepted)
    with pytest.raises(DataError) as caught:
        service.review(cube, AutoReview(job_ref=ref, candidate_ref=second['candidate_ref'],
                                       revision=0, action='accept'))
    assert caught.value.code == 'DRAFT_REVISION_CONFLICT'
    service.sessions.undo(cube)
    accepted.revision = service.sessions._state(cube).revision
    assert service.read(cube)['candidates'][0]['status'] == 'pending'
    assert service.review(cube, accepted)['status'] == 'accepted'
    accepted.revision = service.sessions._state(cube).revision
    rejected = AutoReview(job_ref=ref, candidate_ref=second['candidate_ref'], revision=accepted.revision, action='reject')
    before = service.sessions._state(cube).revision
    assert service.review(cube, rejected)['status'] == 'rejected'
    assert service.review(cube, rejected)['status'] == 'rejected'
    assert service.sessions._state(cube).revision == before + 1


def test_background_cancel_is_responsive_and_never_writes_labels(auto, monkeypatch):
    service, _, _, cube, _, _ = auto
    entered, release = Event(), Event()
    def slow(cube, request, check, progress):
        entered.set(); release.wait(5); check(); return masks()
    monkeypatch.setattr(service, '_masks', slow)
    ref = start(service, cube)
    try:
        assert entered.wait(3)
        assert service.cancel(cube, ref)['status'] == 'canceling'
    finally:
        release.set()
    assert wait(service, cube, ref)['status'] == 'canceled'
    assert service.sessions.drafts.get(cube) is None


@pytest.mark.parametrize('kind', ['plsda', 'rf', 'svm'])
def test_archived_classifier_is_readonly_and_unavailable_to_annotation(auto, tmp_path, kind):
    service, app, _, cube, label, data = auto
    config = config_for(tmp_path)
    config['wavelengths_nm'] = config['wavelengths_nm'][:8]
    for spec in (config['train'], config['test']):
        path = spec['paths'][0]
        with np.load(path) as archive:
            X, y = archive['X'][:, :8].copy(), archive['y'].copy()
        np.savez(path, X=X, y=y, wavelengths_nm=config['wavelengths_nm'])
    config['classes'] = {1: 'PP', 2: 'PE'}
    if kind == 'rf':
        config['model'] = {'kind':'rf', 'n_estimators':10, 'random_state':42}
    elif kind == 'svm':
        config['model'] = {'kind':'svm', 'kernel':'linear', 'C':1}
    result = app.state.experiments.run(ExperimentConfig.model_validate(config))
    identifier = result['experiment_id']
    second = LabelStore(service.paths.database).add(SimpleLabelRequest(project_id=label['project_id'], name='PE', color_hex='#ff0000'))
    source = tmp_path / 'source' / 'model-scene.hdr'
    envi.save_image(str(source), data, ext='.dat', metadata={'wavelength': config['wavelengths_nm'], 'wavelength units': 'nm'})
    cube = str(service.registry.import_path(str(source)).datasets[0].id)
    model = app.state.experiments.archive.load_model(identifier)
    frozen = app.state.experiments.archive.model_metadata(identifier)['sha256']
    mapping = {'1': label['id'], '2': second['id']}
    from pydantic import ValidationError
    for supplied in (mapping, {'1': 'wrong'}):
        with pytest.raises(ValidationError):
            start(service, cube, model_id=identifier, class_mapping=supplied)
    assert service.read(cube)['status'] == 'empty'
    ref = start(service, cube, image_label_id=label['id'])
    job = wait(service, cube, ref)
    assert job['status'] == 'ready', job
    internal = service._load(cube, ref)['candidates'][0]
    core = decode_rle(internal['rows'], (12, 18))
    prediction = model.predict(data[core], config['wavelengths_nm'])
    assert len(prediction) == int(core.sum()) and set(prediction) <= {1,2}
    assert 'recommendation' not in internal
    assert {c['draft_label_id'] for c in job['candidates']} == {label['id']}
    assert app.state.experiments.archive.model_metadata(identifier)['sha256'] == frozen
    assert not hasattr(service,'models')


def test_roi_neighborhood_preserves_frozen_nonlinear_pipeline():
    from scipy.ndimage import uniform_filter
    from spectrumagent.experiments.pipeline import SpectralPipeline
    from spectrumagent.experiments.schema import SNV
    data = np.random.default_rng(45).uniform(.1, 1, (9, 10, 4)).astype(np.float32)
    model = SimpleNamespace(classes_=np.array([1, 2]), config=SimpleNamespace(train=SimpleNamespace()), seen=[])
    pipeline = SpectralPipeline([SNV(op='snv')]); pipeline.fit_transform(data.reshape(-1, 4))
    def response(X, wave):
        model.seen.extend(X.copy()); transformed = pipeline.transform(X)
        return np.column_stack([transformed[:, 0], -transformed[:, 0]])
    model.decision_function = response
    from spectrumagent.experiments.inputs import _center_spectrum
    from scipy.ndimage import minimum_filter
    mask = np.zeros((9,10), bool); mask[1:8,1:9]=True
    centers = np.argwhere(minimum_filter(mask,3,mode='constant'))
    values = np.array([_center_spectrum(data, y, x, 1) for y,x in centers])
    decision = model.decision_function(values, [1,2,3,4])
    expected = uniform_filter(data.astype(np.float64), size=(3,3,1))[2:7,2:8].reshape(-1,4).astype(np.float32)
    np.testing.assert_allclose(np.asarray(model.seen), expected, rtol=1e-6)
    assert len(centers)==30
    np.testing.assert_allclose(decision[:,0],pipeline.transform(expected)[:,0],rtol=1e-5,atol=1e-6)


def test_annotation_read_does_not_apply_scale_factor_twice(auto,tmp_path):
    s = auto[0]
    data = np.arange(6*6*3, dtype=np.float64).reshape(6,6,3)/1000+.1
    source = tmp_path / 'source' / 'scaled.hdr'
    envi.save_image(str(source),data*10000,ext='.dat',metadata={'reflectance scale factor':10000})
    cube = str(s.registry.import_path(str(source)).datasets[0].id)
    dataset = s.registry.readable(cube,raw=False)[0]
    assert dataset.metadata['scale_applied']
    seen = dataset.read_region(0,6,0,6).reshape(-1,3)
    np.testing.assert_allclose(np.asarray(seen),data.reshape(-1,3),rtol=1e-6)


def test_source_changes_and_cross_project_requests_cannot_apply_candidates(auto):
    from spectrumagent.projects import Projects, bind
    service, app, identity, cube, label, _ = auto
    ref = start(service,cube); job=wait(service,cube,ref)
    other = Projects(service.paths.database).create('隔离项目')
    with bind(other['id']):
        for action in (lambda:service.read(cube,ref),lambda:service.preview(cube,AutoPreview(job_ref=ref))):
            with pytest.raises(DataError) as forbidden:
                action()
            assert forbidden.value.code == 'RESOURCE_NOT_FOUND'
    dataset,_=service.registry.get(cube)
    with open(dataset.data_path,'r+b') as stream:
        stream.seek(0);stream.write(np.float32(.789).tobytes())
    request=AutoReview(job_ref=ref,candidate_ref=job['candidates'][0]['candidate_ref'],revision=0,
                       action='accept')
    with pytest.raises(DataError) as changed:
        service.review(cube,request)
    assert changed.value.code == 'SOURCE_CHANGED'
    assert service.sessions.drafts.get(cube) is None


def test_failed_generation_and_invalid_http_bodies_are_explicit(auto,monkeypatch):
    service,app,identity,cube,_,_=auto
    def failed(*args):raise DataError('SAM_NOT_INSTALLED','请安装本地模型')
    monkeypatch.setattr(service,'_masks',failed)
    ref=start(service,cube);job=wait(service,cube,ref)
    assert job['status']=='failed' and job['error']['code']=='SAM_NOT_INSTALLED'
    assert service.sessions.drafts.get(cube) is None
    with TestClient(app,headers={'Authorization':'Bearer '+identity.token}) as client:
        root=f'/api/v1/datasets/{cube}/annotations/auto'
        for body in ({'revision':0,'view':{'bands':[1,2,3]},'points_per_side':1024},
                     {'revision':0,'view':{'bands':[1,2,3]},'edge_trim_radius':-1},
                     {'revision':0,'view':{'bands':[1,2,3]},'url':'https://example.com'}):
            assert client.post(root+'/start',json=body).status_code==400

def test_canvas_fill_remove_undo_save_and_reopen(auto):
    from test_sam_annotation import predictor
    from spectrumagent.annotation.engines.sam import SamView, PredictRequest
    from spectrumagent.annotation.review import decide, Decision

    service, _, _, cube, label, _ = auto
    predictor(service.sam, (12, 18))
    ref = start(service, cube, image_label_id=label['id'], edge_trim_radius=0)
    assert wait(service, cube, ref)['status'] == 'ready'

    def edit(point, sam_ref=None):
        overlay = service.preview(cube, AutoPreview(job_ref=ref))
        request = Decision(job_ref=ref, revision=overlay['revision'], erase_key=overlay['erase_key'],
                           action='fill_region' if sam_ref else 'remove_region', point=point, sam_ref=sam_ref)
        decide(service, cube, request)
        return request

    sessions = service.sessions
    view = service.sam.prepare(cube, SamView(bands=[5, 3, 1]))
    prediction = service.sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
        prompt=dict(points=[[4, 10]], point_labels=[1])))
    edit([4, 10], prediction['candidate_ref'])
    assert (sessions._state(cube).label_map >= 0).sum() == 12
    stale = edit([4, 10])
    assert (sessions._state(cube).label_map >= 0).sum() == 0
    with pytest.raises(DataError):
        decide(service, cube, stale)
    sessions.undo(cube)
    edit([4, 4])
    sessions.undo(cube)
    edit([4, 12])
    decide(service, cube, Decision(job_ref=ref, revision=sessions._state(cube).revision, action='finalize'))
    expected = np.zeros((12, 18), bool)
    expected[2:8, 3:11] = True
    assert np.array_equal(sessions._state(cube).label_map >= 0, expected)
    from test_annotation_references import submit, ticket
    assert submit(service, cube, ticket(service, cube))["results"][0]["saved"]
    sessions.forget(cube)
    assert np.array_equal(sessions._state(cube).label_map >= 0, expected)
    edit([4, 4])
    assert (sessions._state(cube).label_map >= 0).sum() == 12


def test_canvas_overlaps_save_visible_union_once_and_undo_restores_masks(auto, monkeypatch):
    from test_annotation_references import submit, ticket
    from spectrumagent.annotation.review import decide, Decision

    service, _, _, cube, label, _ = auto
    left, right = (np.zeros((12, 18), bool) for _ in range(2))
    left[2:8, 2:10] = True
    right[2:8, 8:15] = True
    monkeypatch.setattr(service, '_masks', lambda *args: [
        dict(segmentation=m, predicted_iou=.95, stability_score=.99) for m in (left, right)])
    ref = start(service, cube, image_label_id=label['id'], edge_trim_radius=0)
    initial = wait(service, cube, ref)
    assert len(initial['candidates']) == 2
    sessions = service.sessions
    for attempt in range(2):
        decide(service, cube, Decision(job_ref=ref, revision=sessions._state(cube).revision, action='finalize'))
        assert np.array_equal(sessions._state(cube).label_map >= 0, left | right)
        regions = sessions.drafts.get(cube)['document']['regions']
        assert sum(n for r in regions for _, _, n in r['geometry']['rows']) == (left | right).sum()
        if not attempt:
            sessions.undo(cube)
            assert service.read(cube, ref)['candidates'] == initial['candidates']
    assert submit(service, cube, ticket(service, cube))['results'][0]['saved']
