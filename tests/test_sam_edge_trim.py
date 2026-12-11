"""Real candidate lifecycle, preview/save parity and deterministic inward geometry."""
import base64
from io import BytesIO

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from test_experiments import workspace
from test_sam_annotation import scene, predictor
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation.edge_trim import trim_mask
from spectrumagent.annotation.engines.sam import SamView, PredictRequest, SamPrompt, AcceptRequest, TrimRequest, unpacked
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError


@pytest.mark.parametrize('radius', [0, 1, 2, 10])
def test_trim_excludes_image_border_and_uses_source_pixel_width(radius):
    original = np.ones((9, 11), bool)
    expected = np.zeros_like(original)
    if radius == 0:
        expected[:] = True
    elif radius < 5:
        expected[radius:-radius, radius:-radius] = True
    np.testing.assert_array_equal(trim_mask(original, radius), expected)
    assert original.all()  # The raw SAM geometry is never overwritten.


def test_trim_preserves_holes_and_does_not_silently_keep_thin_objects():
    original = np.ones((9, 9), bool); original[4, 4] = False
    expected = np.zeros_like(original); expected[1:8, 1:8] = True; expected[3:6, 3:6] = False
    np.testing.assert_array_equal(trim_mask(original, 1), expected)
    assert not trim_mask(np.ones((1, 12), bool), 1).any()


@pytest.mark.parametrize('radius', [-1, 11, True, 1.5])
def test_trim_rejects_invalid_width(radius):
    with pytest.raises(ValueError):
        trim_mask(np.ones((3, 3), bool), radius)


def predict_trimmed(sam, cube, radius=1):
    predictor(sam, (12, 18))
    view = sam.prepare(cube, SamView(bands=[0, 1, 2]))
    return sam.predict(cube, PredictRequest(view_ref=view['view_ref'], revision=0,
        prompt=SamPrompt(points=[[4, 7]], point_labels=[1]), edge_trim_radius=radius))


def test_trim_preview_accept_restart_save_and_reload_share_exact_mask(scene, workspace):
    app, identity, cube, label, _ = scene
    sam = app.state.sam_engine
    predictor(sam, (12, 18))
    view = sam.prepare(cube, SamView(bands=[0, 1, 2]))
    path = f'/api/v1/datasets/{cube}/annotations'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        result = client.post(path+'/sam/predict', json={'view_ref': view['view_ref'], 'revision': 0,
            'prompt': {'points': [[4, 7]], 'point_labels': [1]}, 'edge_trim_radius': 1})
        assert result.status_code == 200, result.text
        ref = result.json()['candidate_ref']
        working = client.get(path+'/working').json()
        candidate = working['queue'][0]
        assert candidate['edge_trim'] == {'radius': 1, 'original_pixels': 48, 'retained_pixels': 24, 'removed_pixels': 24}
        rgba = np.asarray(Image.open(BytesIO(base64.b64decode(candidate['overlay']['png_base64']))))
        assert rgba[2, 3].tolist() == [255, 255, 255, 225]  # Raw outline, not a labeled pixel.
        assert rgba[4, 7].tolist() == [34, 211, 238, 145]
        assert working['statistics']['pending_pixels'] == 30  # Union of all three trimmed alternatives.
        assert working['statistics']['labeled_pixels'] == 0
    expected = np.zeros((12, 18), bool); expected[3:7, 4:10] = True
    restarted = create_app(workspace, EngineIdentity())
    sam, sessions = restarted.state.sam_engine, restarted.state.annotation_sessions
    assert sam.pending(cube, 0)[0]['edge_trim']['retained_pixels'] == 24
    request = AcceptRequest(candidate_ref=ref, revision=0, label_id=label['id'])
    assert sam.accept(cube, request) == sam.accept(cube, request)
    np.testing.assert_array_equal(sessions._state(cube).label_map >= 0, expected)
    document = sessions.drafts.get(cube)['document']
    provenance = document['regions'][0]['provenance']
    assert provenance['edge_trim']['radius'] == 1
    assert decode_rle(provenance['original_rows'], expected.shape).sum() == 48
    saved = sessions.save(cube)
    assert saved['export']['ok']
    assert sessions.read_version(saved['id'])['document'] == document
    sessions.forget(cube)
    np.testing.assert_array_equal(sessions._state(cube).label_map >= 0, expected)
    sam.accept(cube, request)  # Idempotent even after working-state reload.


def test_trim_replaces_group_from_raw_without_inference_and_preserves_owner(scene):
    app, _, cube, label, _ = scene
    sam, sessions = app.state.sam_engine, app.state.annotation_sessions
    first = predict_trimmed(sam, cube)
    original_refs = [c['candidate_ref'] for c in sam.pending(cube, 0)]
    selected = original_refs[1]
    sam.bind(cube, selected, 'owner-A')
    sam.predictor.predict = lambda **kwargs: pytest.fail('Changing trim must not run SAM again')
    changed = sam.trim(cube, TrimRequest(candidate_ref=selected, revision=0, radius=2))
    next_ref = changed['candidate_ref']
    pending = sam.pending(cube, 0)
    assert next_ref == pending[1]['candidate_ref']
    assert not set(original_refs) & {c['candidate_ref'] for c in pending}
    assert {c['edge_trim']['radius'] for c in pending} == {2}
    assert pending[1]['pixel_count'] == 12
    with pytest.raises(DataError) as wrong_owner:
        sam.bind(cube, next_ref, 'owner-B')
    assert wrong_owner.value.code == 'SESSION_SCOPE_MISMATCH'
    with pytest.raises(DataError) as stale:
        sam.accept(cube, AcceptRequest(candidate_ref=first['candidate_ref'], revision=0, label_id=label['id']))
    assert stale.value.code == 'CANDIDATE_NOT_FOUND'
    restored = sam.trim(cube, TrimRequest(candidate_ref=next_ref, revision=0, radius=0))
    assert sam.pending(cube, 0)[1]['pixel_count'] == 56
    accepted = sam.accept(cube, AcceptRequest(candidate_ref=restored['candidate_ref'], revision=0, label_id=label['id']))
    assert accepted['revision'] == 1
    assert (sessions._state(cube).label_map >= 0).sum() == 56
    sessions.undo(cube)
    assert not (sessions._state(cube).label_map >= 0).any()


def test_empty_trim_stays_recoverable_and_cannot_be_accepted_or_reused_stale(scene):
    app, identity, cube, label, _ = scene
    sam, sessions = app.state.sam_engine, app.state.annotation_sessions
    first = predict_trimmed(sam, cube, radius=3)
    path = f'/api/v1/datasets/{cube}/annotations/sam'
    with TestClient(app, headers={'Authorization': 'Bearer '+identity.token}) as client:
        response = client.post(path+'/accept', json={'candidate_ref': first['candidate_ref'], 'revision': 0, 'label_id': label['id']})
        assert response.status_code >= 400 and response.json()['error'] == 'SAM_TRIM_EMPTY'
        assert sessions.drafts.get(cube) is None
        for radius in (-1, 11, True):
            rejected = client.post(path+'/trim', json={'candidate_ref': first['candidate_ref'], 'revision': 0, 'radius': radius})
            assert rejected.status_code == 400, rejected.text
        restored = client.post(path+'/trim', json={'candidate_ref': first['candidate_ref'], 'revision': 0, 'radius': 1})
        assert restored.status_code == 200, restored.text
        ref = restored.json()['candidate_ref']
        payload = unpacked(sam.candidate(cube, ref)[2])
        assert payload['pixel_count'] == 24  # Recomputed from raw, not the empty mask.
        edited = np.zeros((12, 18), bool); edited[0, 0] = True
        sessions.edit(cube, edited, action='confirm', label_id=label['id'])
        stale = client.post(path+'/trim', json={'candidate_ref': ref, 'revision': 0, 'radius': 0})
        assert stale.status_code >= 400 and stale.json()['error'] == 'DRAFT_REVISION_CONFLICT'
        assert len(sessions.drafts.get(cube)['document']['regions']) == 1
