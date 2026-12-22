"""Class-blind SAM purification, including the no-library batch save path."""
from types import SimpleNamespace

import numpy as np
import pytest

from spectrumagent.annotation import confirmation, folders, purification, references, schemes
from spectrumagent.annotation.automatic import AutoPreview
from spectrumagent.annotation.review import Decision, decide
from spectrumagent.annotation.raster import decode_rle, encode_rle
from spectrumagent.annotation.spectral_edges import restore
from spectrumagent.data import DataError
from test_annotation_preparation import request, wait
from test_annotation_prefill import submit
from test_annotation_publication import act
from test_annotation_quick import add, auto, authorize, files, scan, scene, workspace


def signals(side):
    y, x = np.ogrid[:side, :side]
    radius = np.hypot(x-side//2, y-side//2) / side
    mask, target = radius < .38, radius < .14
    data = np.full((side, side, 8), .01, np.float32)
    data[mask] = np.linspace(.75, .12, 8)
    data[target] = np.linspace(.12, .75, 8)
    return mask, target, data


def reader(data):
    return SimpleNamespace(shape=data.shape, metadata={}, wavelengths=None, fwhm=None, dtype=data.dtype,
                           read_region=lambda top, bottom, left, right: data[top:bottom, left:right])


def candidate(mask):
    return dict(rows=encode_rle(mask), pixel_count=int(mask.sum()),
                edge_trim=dict(original_pixels=int(mask.sum())))


@pytest.mark.parametrize('source', ['interior', 'brush', 'samples'])
def test_big_candidate_can_keep_less_than_quarter_and_replay(source):
    mask, target, data = signals(480)
    item = candidate(mask)
    examples = [dict(curve=data[240, 240], label_id='unrelated')] if source == 'samples' else []
    purification.apply(item, reader(data), list(range(8)), dict(source=source, runs=[[240, 218, 20]]),
                       16, lambda: None, examples=examples)
    result = decode_rle(item['rows'], mask.shape)
    assert not (result & ~mask).any()
    assert .98*target.sum() <= result.sum() < .25*mask.sum()
    assert np.logical_xor(result, target).sum() < 20
    assert item['spectral_removed'] == mask.sum()-result.sum()
    replay = candidate(mask)
    restore(replay, item, mask.shape)
    assert replay['rows'] == item['rows']


def test_no_contrast_is_visible_and_does_not_destroy_sam():
    mask, _, data = signals(64)
    data[:] = 1
    item = candidate(mask)
    purification.apply(item, reader(data), list(range(8)), dict(source='interior'), 16, lambda: None)
    assert item['rows'] == encode_rle(mask)
    assert item['purification']['trim_skip_reason']
    assert not item.get('spectral_excluded')


def test_only_explicit_brush_on_this_image_and_no_retired_template():
    assert schemes.EGG_ID not in {s['id'] for s in schemes.catalog()['schemes']}
    assert schemes.preset()['id'] == schemes.EGG_ID
    params = dict(source='brush', cube_id='one', runs=[[1, 2, 4]])
    schemes.check_brush(params, 'one', (20, 20))
    with pytest.raises(DataError):
        schemes.check_brush(params, 'other', (20, 20))
    with pytest.raises(DataError):
        schemes.check_brush(dict(params, runs=[[1, 19, 4]]), 'one', (20, 20))


def test_folder_purification_reuses_sam_and_saves_only_after_confirmation(auto, tmp_path, monkeypatch):
    service, app, _, _, pp, _ = auto
    mask, target, data = signals(96)
    ids = [add(service, tmp_path/'source', name+'/a.hdr', data) for name in ('pp', 'pet')]
    prep = app.state.annotation_preparation
    monkeypatch.setattr(service, '_masks', lambda *a: [
        dict(segmentation=mask, predicted_iou=.94, stability_score=.97)])
    raw_request = request(ids)
    raw_request.folder_batch = authorize(service, scan(service, ids)['folder_scope'])['batch_id']
    raw = prep.start(ids[0], raw_request)
    assert wait(prep, ids[0], raw['job_ref'])['ready_count'] == 2
    monkeypatch.setattr(service, '_masks', lambda *a: pytest.fail('SAM should be cached'))
    monkeypatch.setattr(references, 'match', lambda *a, **kw: pytest.fail('no spectral classifier'))
    receipt = authorize(service, dict(scan(service, ids)['folder_scope'], mode=folders.SPECTRAL))
    scheme = schemes.template(folders.SPECTRAL)
    scheme['steps'][2] = dict(id='sam_purify', version='1', params=dict(source='interior'))
    req = request(ids)
    req.mode, req.folder_batch, req.scheme = folders.SPECTRAL, receipt['batch_id'], scheme
    before = files(service)
    task = prep.start(ids[0], req)
    done = wait(prep, ids[0], task['job_ref'])
    assert done['ready_count'] == 2, done
    assert all(row['reused_contours'] for row in done['items'])
    jobs = [service.read(key) for key in ids]
    items = [job['candidates'][0] for job in jobs]
    assert jobs[0]['folder_check']['label_id'] == pp['id']
    assert jobs[1]['folder_check']['label_id'] != pp['id']
    for job, item in zip(jobs, items):
        # A purified contour is not evidence that the material matches its folder.
        assert 'material' not in item and 'recommendation' not in item
        assert item['draft_label_id'] == job['image_label_id'] == job['folder_check']['label_id']
        assert item['purification']['source']=='interior'
        assert abs(item['pixel_count']-target.sum()) < 20
    assert files(service) == before and not service.sessions.drafts.get(ids[0])
    selection = confirmation.Selection(cube_ids=ids, batch_ref=task['job_ref'], include_suggestions=True)
    pending = confirmation.summary(service, ids[0], selection)
    assert all(row['prefilled'] for row in pending['items']) and files(service) == before
    confirmation.summary(service, ids[0], confirmation.CancelSummary(cancel_operation=pending['operation']))
    for cube, job in zip(ids, jobs):
        act(service, cube, 'accept', 0)
    preview = service.preview(ids[0], AutoPreview(job_ref=jobs[0]['job_ref']))
    decide(service, ids[0], Decision(action='erase', job_ref=jobs[0]['job_ref'], revision=preview['revision'],
        erase_box=[46, 46, 50, 50], erase_key=preview['erase_key']))
    for cube in ids:
        act(service, cube, 'checked')
    plan = confirmation.summary(service, ids[0], selection)
    assert plan['operation'], [row['issues'] for row in plan['items']]
    assert files(service) == before and service.sessions.drafts.get(ids[1])
    assert all('saved' in row for row in submit(service, ids, plan))
    assert (service.sessions.working(ids[0])['label_map'][46:50, 46:50] == -1).all()
    assert (service.sessions.working(ids[1])['label_map'][46:50, 46:50] >= 0).all()
    for cube, job in zip(ids, jobs):
        region = service.sessions.drafts.get(cube)['document']['regions'][0]
        assert region['source'] == 'folder'
        assert region['provenance']['expected_folder']['label_id'] == job['folder_check']['label_id']
        assert region['provenance']['purification']['algorithm'] == purification.VERSION
