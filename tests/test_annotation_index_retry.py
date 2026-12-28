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


def test_workbench_single_retry_is_bound_to_latest_target(auto, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_annotation_publication import act, submit, ticket, files, edit

    service, app, identity, outside, label, _ = auto
    prep = app.state.annotation_preparation
    data = np.full((12, 18, 8), 0.1, np.float32)
    data[3:9, 5:13, 0] = .9
    ids = [add(service, tmp_path/'source', name, data)
           for name in ('PP/a.hdr','PP/dup.hdr','PE/dup.hdr','PP/b.hdr','PP/c.hdr')]
    ready, target, failed, saved, manual = ids
    start = service.start
    calls = []

    def inject(cube, *args, **kwargs):
        if cube in (target, failed):
            raise DataError('PREPARE_FAILED', 'once')
        return start(cube, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service, 'start', inject)
        first = folder_run(auto, ids, 0, .5)
    assert first['failed_count'] == 2 and first['ready_count'] == 3, first
    act(service, saved, 'finalize')
    assert submit(service, saved, ticket(service, saved))['results'][0]['saved']
    act(service, manual, 'reject', 0)
    before = {c: service._load(c) for c in ids if c != target}
    published = files(service)
    original = schemes.generate

    def generate(*args, **kwargs):
        calls.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(schemes, 'generate', generate)
    ref = first['job_ref']
    with TestClient(app, headers={'Authorization':'Bearer '+identity.token}) as client:
        def retry(cube, **body):
            return client.post(f'/api/v1/datasets/{cube}/annotations/preparation/retry',
                               json=dict(job_ref=ref, **body))
        for cube, other in ((outside,outside), (target,None), (target,''), (target,failed), (ready,ready)):
            assert not retry(cube, target_id=other).is_success
        assert not retry(target, member_ids=[target]).is_success
        assert prep.read(target)['job_ref'] == ref
        result = retry(target, target_id=target)
        assert result.is_success, result.text
        assert not retry(target, target_id=target).is_success
        done = wait(prep, target, result.json()['job_ref'])
        assert done['retry_of']==ref and done['attempt_count']==1 and done['ready_count']==4, done
        assert calls == [[0]] and files(service)==published
        assert all(service._load(c)==job for c, job in before.items())
        ref = done['job_ref']
        edit(service, failed, {'id':first['items'][2]['image_label_id']})
        assert not retry(failed, target_id=failed).is_success
        assert prep.read(target)['job_ref']==ref


def test_workbench_continue_only_one_unattempted_image(auto, tmp_path, monkeypatch):
    service, app, _, _, label, data = auto
    prep = app.state.annotation_preparation
    ids = [add(service, tmp_path/'source', f'PP/{i}.hdr', data) for i in range(3)]
    with monkeypatch.context() as patch:
        patch.setattr(prep, '_submit', lambda *_: None)
        receipt = prep.start(ids[0], request(ids, image_label_id=label['id']))
        prep.cancel(ids[0], receipt['job_ref'])
        prep._execute(label['project_id'], receipt['job_ref'])
    first = prep.read(ids[0])
    assert [r['status'] for r in first['items']] == ['not_attempted']*3
    retry = prep.retry(ids[1], first['job_ref'], target_id=ids[1])
    done = wait(prep, ids[1], retry['job_ref'])
    assert [r['status'] for r in done['items']] == ['not_attempted','ready','not_attempted'], done
    assert service._load(ids[0]) is None and service._load(ids[2]) is None


def test_missing_spectral_cache_requires_bound_index_recovery(auto, tmp_path, monkeypatch):
    service, app, *_ = auto
    prep = app.state.annotation_preparation
    data = np.full((12, 18, 8), .1, np.float32)
    data[3:9, 5:13, 1] = .9
    ids = [add(service, tmp_path/'source', f'PP/{i}.hdr', data) for i in range(2)]
    assert folder_run(auto, ids, 1, .5)['ready_count'] == 2
    a, b = ids
    original, sibling = map(service._load, ids)
    with connect_database(service.paths.database) as db:
        db.execute('DELETE FROM annotation_contour_cache WHERE cube_id=?', (a,))
    target = scan(service, ids)['rescans'][a]
    assert target['index_scheme']==original['scheme']
    req = request([a], resegment=True)
    req.folder_batch = target['folder_batch']
    req.resegment_from = target['token']
    with pytest.raises(DataError):
        prep.start(a, req)
    monkeypatch.setattr(service, '_masks', lambda *_: pytest.fail('SAM not requested'))
    req.scheme = target['index_scheme']
    result = wait(prep, a, prep.start(a, req)['job_ref'])
    assert result['ready_count']==1 and not result['items'][0]['reused_contours'], result
    restored = service._load(a)
    assert restored['scheme']==original['scheme'] and restored['candidates'][0]['pixel_count']==48
    assert not service.read(a).get('needs_refresh') and service._load(b)==sibling
