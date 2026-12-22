"""SAM contract tests: real HTTP, persistent masks and pixel-only save/reopen.

The predictor double isolates geometry/transactions from model accuracy. A
separate real-model smoke script exercises the installed official checkpoint.
"""
import json
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

from test_experiments import workspace
from backend.identity import EngineIdentity
from backend.database import connect_database
from spectrumagent.app import create_app
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.annotation.engines.superpixels import Parameters
from spectrumagent.annotation.engines.sam import SamView, PredictRequest, SamPrompt, AcceptRequest, packed, unpacked
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError


@pytest.fixture
def scene(workspace, tmp_path):
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    data = np.random.default_rng(73).uniform(.1, .9, (12, 18, 8)).astype(np.float32)
    source_dir = tmp_path / 'source'; source_dir.mkdir()
    source = source_dir / 'scene.hdr'
    envi.save_image(str(source), data, ext='.dat')
    cube = str(app.state.dataset_registry.import_path(str(source)).datasets[0].id)
    with connect_database(workspace.database) as db:
        project = db.execute('SELECT project_id FROM dataset_registry WHERE id=?', (cube,)).fetchone()[0]
    label = LabelStore(workspace.database).add(SimpleLabelRequest(project_id=project, name='PP', color_hex='#2563eb'))
    return app, identity, cube, label, data


def predictor(engine, shape):
    calls = {}
    def set_image(rgb):
        calls['rgb'] = rgb.copy()
    def predict(**kwargs):
        calls.update(kwargs)
        masks = np.zeros((3, *shape), dtype=bool)
        masks[:, 2:8, 3:11] = True
        masks[1, 8, 3:11] = True
        return masks, np.array([.9, .8, .7]), np.zeros((3, 256, 256))
    engine.predictor = SimpleNamespace(set_image=set_image, predict=predict)
    engine.weight_hash = 'a'*64
    engine.device = 'test'
    return calls


def test_polygon_without_slic_saves_reopens_and_attaches_slic(scene, workspace):
    app, identity, cube, label, _ = scene
    headers = {'Authorization': 'Bearer '+identity.token}
    with TestClient(app, headers=headers) as client:
        path = f'/api/v1/datasets/{cube}/annotations'
        edited = client.post(path+'/regions', json={'geometry': {'polygon': [[2, 3], [2, 10], [7, 10], [7, 3]]}, 'action': 'confirm', 'label_id': label['id']})
        assert edited.status_code == 200, edited.text
        working = client.get(path+'/working').json()
        assert working['params'] is None and working['superpixel_count'] == 0
        assert working['statistics']['labeled_pixels'] > 0 and working['overlay']['png_base64']
        saved = client.post(path+'/save', json={})
        assert saved.status_code == 200, saved.text
        assert saved.json()['quality']['checks']['superpixel_spectra'] == 'not_applicable'
        assert client.get(path).json()['current']['params'] is None
        app.state.annotation_sessions.forget(cube)
        reopened = client.get(path+'/working').json()
        assert reopened['statistics'] == working['statistics']
        assert reopened['overlay'] == working['overlay']
        assert app.state.annotation_sessions._state(cube).segments is None
        prepared = client.post(f'/api/v1/datasets/{cube}/superpixels', json={'n_segments': 4, 'pca_components': 3})
        assert prepared.status_code == 200, prepared.text
        assert client.get(path+'/working').json()['statistics']['labeled_pixels'] == working['statistics']['labeled_pixels']


def test_external_roi_params_can_attach_slic_in_same_session(scene):
    app, _, cube, label, _ = scene
    sessions = app.state.annotation_sessions
    mask = np.zeros((12,18), bool); mask[2:8,3:11] = True
    sessions.edit(cube, mask, action='confirm', label_id=label['id'])
    document = sessions.drafts.get(cube)['document']
    sessions.import_external(cube, document)
    assert sessions._state(cube).params == {'block_size': 32, 'source': 'external_roi'}
    app.state.segmentation_resources.prepare(cube, Parameters(n_segments=4, pca_components=3))
    assert np.array_equal(sessions._state(cube).label_map >= 0, mask)


def test_pending_sam_masks_survive_restart_and_accept_is_idempotent(scene, workspace):
    app, _, cube, label, _ = scene
    sam, sessions = app.state.sam_engine, app.state.annotation_sessions
    calls = predictor(sam, (12,18))
    view = sam.prepare(cube, SamView(bands=[5,3,1]))
    response = sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
                           prompt=SamPrompt(points=[[4,7]], point_labels=[1])))
    assert calls['point_coords'].tolist() == [[7,4]]
    assert sessions.drafts.get(cube) is None
    assert not np.any(sessions._state(cube).label_map >= 0)
    restarted = create_app(workspace, EngineIdentity())
    sam, sessions = restarted.state.sam_engine, restarted.state.annotation_sessions
    candidates = sam.pending(cube, 0)
    assert len(candidates) == 3 and len({c['candidate_ref'] for c in candidates}) == 3
    request = AcceptRequest(candidate_ref=response['candidate_ref'], revision=0, label_id=label['id'])
    first = sam.accept(cube, request)
    second = sam.accept(cube, request)
    assert first == second and first['revision'] == 1
    assert sam.pending(cube, 1) == []
    document = sessions.drafts.get(cube)['document']
    assert len(document['regions']) == 1
    region = document['regions'][0]
    assert region['source'] == 'model' and region['geometry']['segments_fingerprint'] is None
    assert region['provenance']['weight_hash'] == 'a'*64
    assert region['provenance']['view_ref'] == view['view_ref']
    saved = sessions.save(cube)
    assert saved['export']['ok'] and sessions.read_version(saved['id'])['document'] == document
    sessions.undo(cube)
    with pytest.raises(DataError) as consumed:
        sam.accept(cube, request)
    assert consumed.value.code == 'CANDIDATE_NOT_FOUND'


def test_sam_rejects_revision_conflict_and_wrong_session(scene):
    app, _, cube, label, _ = scene
    sam, sessions = app.state.sam_engine, app.state.annotation_sessions
    predictor(sam, (12,18))
    view = sam.prepare(cube, SamView(bands=[0,1,2]))
    response = sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
                           prompt=SamPrompt(points=[[4,7]], point_labels=[1])))
    sam.bind(cube, response['candidate_ref'], 'session-A')
    with pytest.raises(DataError) as wrong:
        sam.bind(cube, response['candidate_ref'], 'session-B')
    assert wrong.value.code == 'SESSION_SCOPE_MISMATCH'
    mask = np.zeros((12,18),bool); mask[0,0] = True
    sessions.edit(cube, mask, action='confirm', label_id=label['id'])
    with pytest.raises(DataError) as stale:
        sam.accept(cube, AcceptRequest(candidate_ref=response['candidate_ref'], revision=0, label_id=label['id']))
    assert stale.value.code == 'DRAFT_REVISION_CONFLICT'
    assert len(sessions.drafts.get(cube)['document']['regions']) == 1


@pytest.mark.parametrize('axis, bands, expected', [
    ([700, 760, 905, 1198, 1500, 1530, 1700], 7, (4, 3, 2, False)),
    ([1700, 1500, 1200, 900, 700], 5, (1, 2, 3, False)),
    ([700, 700.1, 700.2, 1700], 4, (3, 2, 1, False)),
    ([], 11, (8, 5, 2, True)),
    ([], 4, (3, 2, 1, True)),
    (None, 3, (2, 1, 0, True)),
])
def test_auto_rgb_uses_wavelength_span_without_reading_pixels(axis, bands, expected):
    from spectrumagent.display.falsecolor import select_feature_bands
    assert select_feature_bands(None, (10, 20, bands), axis) == expected


def test_sam_auto_rgb_matches_full_preview(scene):
    import base64
    import io
    from PIL import Image
    app, identity, cube, _, _ = scene
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        response = client.get(f'/api/v1/datasets/{cube}/preview?bands=auto&stretch=auto&size=full')
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview['bands'] == [6, 4, 1]
        calls = predictor(app.state.sam_engine, (12, 18))
        app.state.sam_engine.prepare(cube, SamView(bands=preview['bands'], stretch='auto'))
        with Image.open(io.BytesIO(base64.b64decode(preview['png_base64']))) as png:
            assert np.array_equal(calls['rgb'], np.asarray(png))


def test_sam_lut_matches_canvas_and_negative_points_are_xy(scene):
    app, _, cube, _, data = scene
    sam = app.state.sam_engine
    calls = predictor(sam, (12,18))
    view = sam.prepare(cube, SamView(bands=[2,1,0], stretch='none', black=24, white=220, gamma=1.7))
    from spectrumagent.display.falsecolor import map_values
    base = map_values(data[:,:,[2,1,0]], 'none')
    expected = np.floor(np.clip((base.astype(float)-24)/(220-24),0,1)**(1/1.7)*255+.5).astype('uint8')
    assert np.array_equal(calls['rgb'], expected)
    sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
        prompt=SamPrompt(points=[[4,7],[0,1]], point_labels=[1,0])))
    assert calls['point_coords'].tolist() == [[7,4],[1,0]]
    assert calls['point_labels'].tolist() == [1,0]


def test_canvas_candidate_can_be_applied_by_conversation_without_slic(scene):
    app, _, cube, label, _ = scene
    sam, sessions = app.state.sam_engine, app.state.annotation_sessions
    predictor(sam, (12,18))
    view = sam.prepare(cube, SamView(bands=[0,1,2]))
    result = sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
                         prompt=SamPrompt(points=[[4,7]], point_labels=[1])))
    from spectrumagent.agent.scope import ScopedToolRegistry
    from spectrumagent.agent import context
    from spectrumagent.api.agent import Workspace
    service = app.state.agent_sessions
    owner = service.create()['id']
    scoped = ScopedToolRegistry(app.state.agent_tools, service, owner,
        engine=app.state.superpixel_engine, annotations=sessions)
    workspace = Workspace(cube_id=cube, candidate_ref=result['candidate_ref'],
                          view_ref=view['view_ref'], annotation_method='sam').model_dump(exclude_none=True)
    scoped.check_workspace(workspace)
    state = context.remember_user(service.store.context(owner), '把这个标为PP', workspace)
    service.store.save_context(owner, state)
    scoped.user_content = '把这个标为PP'
    applied = scoped.invoke('annotations.apply_candidate', {'cube_id': cube,
        'candidate_ref': result['candidate_ref'], 'revision': 0, 'class_code': label['code']})
    assert applied['status'] == 'applied' and sessions._state(cube).segments is None
    assert np.count_nonzero(sessions._state(cube).label_map >= 0) == 48


def test_sam_intent_does_not_authorize_slic_preparation():
    from spectrumagent.agent.authorization import operations
    assert operations('请用 SAM 分割当前图片的物体') == {'sam'}
    assert operations('请用SAM分割当前图片的物体') == {'sam'}
    assert operations('请生成当前图片的超像素分割') == {'prepare'}
    assert operations('不要用 SAM 分割') == set()


def test_fragmented_candidates_report_geometry_without_filling_holes(scene, workspace):
    app, identity, cube, label, _ = scene
    sam = app.state.sam_engine
    masks = np.zeros((1, 12, 18), bool)
    masks[0, 2:8, 3:11] = True
    masks[0, 4:6, 6:8] = False  # Real object hole must survive preview and acceptance.
    masks[0, 10, 15] = True
    masks[0, 11, 16] = True  # Diagonal pixels belong to the same 8-connected island.
    predictor(sam, (12, 18))
    sam.predictor.predict = lambda **kwargs: (masks, np.array([.75]), None)
    view = sam.prepare(cube, SamView(bands=[0, 1, 2]))
    result = sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
        prompt=SamPrompt(points=[[3, 4]], point_labels=[1])))
    reference = result['candidate_ref']
    # Remove new metadata to exercise compatibility with pre-upgrade stored masks.
    payload = unpacked(sam.candidate(cube, reference)[2])
    for key in ('component_count', 'largest_component_fraction', 'image_fraction'):
        payload.pop(key)
    with connect_database(workspace.database) as db:
        db.execute('UPDATE annotation_sam_candidate SET payload=? WHERE ref=?', (packed(payload), reference))
    restarted_identity = EngineIdentity()
    restarted = create_app(workspace, restarted_identity)
    with TestClient(restarted, headers={'Authorization': 'Bearer '+restarted_identity.token}) as client:
        response = client.get(f'/api/v1/datasets/{cube}/annotations/working')
    assert response.status_code == 200, response.text
    candidate = response.json()['queue'][0]
    assert candidate['component_count'] == 2
    assert candidate['largest_component_fraction'] == pytest.approx(44/46)
    assert candidate['image_fraction'] == pytest.approx(46/216)
    restarted.state.sam_engine.accept(cube, AcceptRequest(candidate_ref=reference, revision=0, label_id=label['id']))
    assert np.array_equal(restarted.state.annotation_sessions._state(cube).label_map >= 0, masks[0])
    assert np.array_equal(decode_rle(payload['rows'], masks.shape[1:]), masks[0])


def test_sam_candidate_reads_and_rejection_enforce_project_ownership(scene, workspace):
    from spectrumagent import projects
    app, identity, cube, _, _ = scene
    sam = app.state.sam_engine
    predictor(sam, (12, 18))
    view = sam.prepare(cube, SamView(bands=[0, 1, 2]))
    result = sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
        prompt=SamPrompt(points=[[4, 7]], point_labels=[1])))
    reference = result['candidate_ref']
    management = projects.Projects(workspace.database)
    other = management.create('另一个项目')['id']
    with projects.bind(other):
        for operation in (lambda: sam.pending(cube, 0), lambda: sam.candidate(cube, reference),
                          lambda: sam.reject(cube, reference)):
            with pytest.raises(DataError) as denied:
                operation()
            assert denied.value.code == 'RESOURCE_NOT_FOUND'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        client.put(f'/api/v1/agent/projects/{other}/current').raise_for_status()
        response = client.post(f'/api/v1/datasets/{cube}/annotations/sam/reject', json={'candidate_ref': reference})
        assert response.status_code == 404, response.text
    with connect_database(workspace.database) as db:
        assert db.execute('SELECT status FROM annotation_sam_candidate WHERE ref=?', (reference,)).fetchone()[0] == 'pending'
