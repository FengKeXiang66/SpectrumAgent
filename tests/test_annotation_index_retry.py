"""Real spectral segmentation with renewed directory assignments, independent of SAM."""
import numpy as np
import pytest

from test_annotation_quick import add, auto, authorize, request, scan, scene, wait, workspace
from backend.database import connect_database
from spectrumagent.annotation import contours, review, schemes
from spectrumagent.data import DataError


def folder_run(auto, ids, band, threshold, **settings):
    service, app, *_ = auto
    preparation = app.state.annotation_preparation
    receipt = authorize(service, scan(service, ids)['folder_scope'])
    req = request(ids, edge_trim_radius=0)
    req.folder_batch = receipt['batch_id']
    req.scheme = schemes.template('folder', key='single', name='单波段阈值', params=dict(
        operator='single', unit='index', bands=[band], threshold=threshold, min_area=4, **settings))
    started = preparation.start(ids[0], req)
    return wait(preparation, ids[0], started['job_ref'])


@pytest.mark.parametrize('band,threshold', [(1, None), (0, 0.5)])
def test_empty_index_result_with_new_folder_receipt_recomputes(auto, tmp_path, monkeypatch, band, threshold):
    service = auto[0]
    monkeypatch.setattr(service, '_masks', lambda *_: pytest.fail('unexpected SAM segmentation'))
    data = np.full((12, 18, 8), 0.1, np.float32)
    data[2:8, 3:9, 0] = 0.9
    data[3:9, 5:13, 1] = 0.9
    ids = [add(service, tmp_path/'source', f'PP/{i}.hdr', data) for i in range(2)]
    first = folder_run(auto, ids, 0, 0.0)
    assert first['empty_count'] == len(ids) and first['failed_count'] == 0, first
    assert all(item['statistics']['large'] == 1 for item in first['items'])
    before = {cube: service._load(cube) for cube in ids}
    second = folder_run(auto, ids, band, threshold)
    assert second['ready_count'] == len(ids), [item['error'] for item in second['items']]
    for cube in ids:
        job = service._load(cube)
        assert job['folder_batch'] != before[cube]['folder_batch']
        assert job['cache_key'] != before[cube]['cache_key'] and not job['reused_contours']
        candidate, = job['candidates']
        assert candidate['status'] == 'pending'
        assert candidate['pixel_count'] == (48 if band else 36)
        evidence = candidate['segmentation_evidence']
        assert evidence['indices'] == [band] and evidence['automatic'] == (threshold is None)


def test_retry_previous_failed_batch_uses_its_spectral_settings(auto, tmp_path, monkeypatch):
    service, app, *_ = auto
    preparation = app.state.annotation_preparation
    data = np.full((12, 18, 8), 0.1, np.float32)
    data[3:9, 5:13, 1] = 0.9
    ids = [add(service, tmp_path/'source', f'PP/{i}.hdr', data) for i in range(6)]
    assert folder_run(auto, ids, 0, 0.0)['empty_count'] == 6

    def previous_failure(*args, **kwargs):
        raise DataError('AUTO_CACHE_MISSING', contours.CACHE_MISSING)

    with monkeypatch.context() as patch:
        patch.setattr(service, 'start', previous_failure)
        failed = folder_run(auto, ids, 1, None)
    assert failed['failed_count'] == 6
    assert all(row['error']['code'] == 'AUTO_CACHE_MISSING' for row in failed['items'])
    retry = preparation.retry(ids[0], failed['job_ref'])
    result = wait(preparation, ids[0], retry['job_ref'])
    assert result['ready_count'] == 6, [row.get('error') for row in result['items']]
    for cube in ids:
        candidate, = service._load(cube)['candidates']
        assert candidate['segmentation_evidence']['indices'] == [1]
        assert candidate['pixel_count'] == 48


def test_mask_limit_is_preserved_on_replay_and_large_masks_need_review(auto, tmp_path):
    from spectrumagent.annotation.scheme_preview import preview
    from spectrumagent.api.annotations import SchemePreview

    service = auto[0]
    data = np.full((12, 18, 8), 0.1, np.float32)
    data[3:9, 5:13, 0] = 0.9
    cube = add(service, tmp_path/'source', 'PP/a.hdr', data)
    assert folder_run(auto, [cube], 0, 0.0)['empty_count'] == 1
    default_plan = service._load(cube)['scheme']
    assert 'max_mask_fraction' not in default_plan['steps'][2]['params']
    custom_plan = schemes.freeze(default_plan, 'folder')
    custom_plan['steps'][2]['params']['max_mask_fraction'] = 1.0
    trial = preview(service.sessions, cube, SchemePreview(project_id=auto[4]['project_id'],
        cube_ids=[cube], action='compare', schemes=[default_plan, custom_plan], edge_trim_radius=0, min_pixels=4))
    assert [row.get('pixels') for row in trial['results']] == [0, 216]
    result = folder_run(auto, [cube], 0, 0.0, max_mask_fraction=1.0)
    assert result['ready_count'] == 1, result['items']
    job = service._load(cube)
    assert schemes.mask_limit(job['scheme']) == 1.0
    candidate, = job['candidates']
    assert candidate['pixel_count'] == 216 and not candidate['batch_allowed']
    with connect_database(service.paths.database) as db:
        review.reconcile(db, cube, job, job['baseline_doc'], data.shape[:2])
    assert not job.get('needs_refresh') and job['candidates'] == [candidate]


def test_stale_empty_retry_cannot_replace_reviewed_spectral_candidates(auto, tmp_path):
    from spectrumagent.annotation.automatic import StoredAutoStart
    from test_annotation_publication import act

    service = auto[0]
    data = np.full((12, 18, 8), 0.1, np.float32)
    data[3:9, 5:13, 0] = 0.9
    cube = add(service, tmp_path/'source', 'PP/a.hdr', data)
    batch = folder_run(auto, [cube], 0, 0.5)
    assert batch['ready_count'] == 1
    act(service, cube, 'reject', 0)
    before = service._load(cube)
    req = StoredAutoStart.model_validate(before['request'])
    req.revision = service.sessions._state(cube).revision
    with pytest.raises(DataError) as error:
        service.start(cube, req, enqueue=False, retry_empty=True, preparation=batch['job_ref'],
                      folder_check=before['folder_check'], directory=True, scheme=before['scheme'])
    assert error.value.code == 'AUTO_RISK'
    assert service._load(cube) == before


@pytest.mark.parametrize('value', [0, 1.01, '0.95'])
def test_mask_limit_validation(value):
    plan = schemes.template('folder', params={'bands': [0]})
    plan['steps'][2]['params']['max_mask_fraction'] = value
    with pytest.raises(DataError) as error:
        schemes.freeze(plan, 'folder')
    assert error.value.code == 'SCHEME_INVALID'
