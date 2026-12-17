"""Project references may guide shape even when class evidence needs review."""
from types import SimpleNamespace

import numpy as np
import pytest
from spectral.io import envi

from backend.database import connect_database
from spectrumagent.annotation import prepare_batch, references, segmentation_resources
from spectrumagent.annotation import spectral_edges
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from test_annotation_preparation import wait
from test_annotation_prefill import summary, submit as submit_prefilled
from test_annotation_references import (
    AXIS, PP, PE, act, auto, call, configure, draw, freeze, library, prepare,
    scene, submit, ticket, workspace,
)


def circle():
    y, x = np.ogrid[:80, :84]
    radius = np.hypot(y-40, x-42)
    target = radius < 18
    return target, radius < 24, np.where(target[:, :, None], PP, np.full_like(PP, .12))


def test_reference_larger_than_four_million_values_is_not_truncated():
    # Reproduce a 23,939-pixel polygon with 200 bands. Include a long tail
    # so a prefix sample or a median of equal-sized chunks would be wrong.
    n, bands = 23_939, 200
    mask = np.arange(120*200).reshape(120, 200) < n
    raw = np.linspace(.1, .8, mask.size, dtype=np.float64).reshape(*mask.shape, 1)
    raw = np.broadcast_to(raw, (*mask.shape, bands))
    ds = SimpleNamespace(shape=raw.shape, metadata={}, read_region=lambda a,b,c,d: raw[a:b,c:d])
    values, stats = references.pixels(ds, np.argwhere(mask), lambda: None)
    assert len(values) == stats['valid'] == stats['pixels'] == n
    np.testing.assert_array_equal(stats['curve'], raw.reshape(-1, bands)[n//2])


def test_streamed_reference_matches_exact_median_spread_and_strict_vote(monkeypatch):
    rng = np.random.default_rng(49)
    raw = PP + rng.uniform(-.01, .01, size=(21, 17, 8))
    mask = rng.random(raw.shape[:2]) > .3
    raw[::9, 3] = np.nan
    raw[::7, 8] = 0.
    requests = []
    def read(rows, columns, bands):
        requests.append(len(rows)*len(columns)*len(bands))
        return raw[np.ix_(rows, columns, bands)]
    ds = SimpleNamespace(shape=raw.shape, wavelengths=AXIS['wavelength'], fwhm=None,
        metadata=dict(AXIS, value_mode='reflectance', scale_factor=1, scale_applied=True),
        read_region=lambda a,b,c,d: raw[a:b,c:d], read_subimage=read)
    rows = [dict(key=str(i), label_id=name, name=name, object_id=str(i), batch='',
                 image=str(i), region_id='r', curve=curve.tolist())
            for i, (name, curve) in enumerate([('pp', PP), ('pe', PE)])]
    data = dict(examples=rows, axis=references.axis(ds),
                params=dict(reason='', max_angle=5., min_gap=1.))
    expected = references.match(data, ds, mask, lambda: None)
    monkeypatch.setattr(references, '_CACHE_VALUES', 100)
    monkeypatch.setattr(references, '_BLOCK_VALUES', 512)
    actual = references.match(data, ds, mask, lambda: None)
    assert actual == expected and actual['label_id'] == 'pp'
    assert requests and max(requests) <= 512
    valid = raw[mask][references.valid_pixels(ds, raw[mask])]
    values, stats = references.pixels(ds, np.argwhere(mask), lambda: None)
    np.testing.assert_array_equal(stats['curve'], np.median(valid, axis=0))
    np.testing.assert_array_equal(values[1:30], valid[1:30])
    assert actual['reference']['supported'] == len(valid)


def test_noisy_examples_keep_manual_review_and_permissions(library, tmp_path):
    service, app, _, target, keys, pp, _ = library
    path = tmp_path / 'source' / 'noisy.hdr'
    raw = np.full((12,18,8), .01, dtype=np.float32)
    raw[2:8,3:9] = PP
    raw[2:4,3:9] = PE
    envi.save_image(str(path), raw, ext='.dat', metadata=AXIS.copy())
    cube = str(service.registry.import_path(str(path)).datasets[0].id)
    draw(service, cube, pp, 3)
    assert submit(service, cube, ticket(service,cube))['results'][0]['saved']
    row = next(r for r in call(service,target)['rows'] if r['cube_id']==cube)
    selected = [*keys,row['key']]
    with pytest.raises(DataError, match='未授权'):
        freeze(service,target,selected,edge_mode='spectral')
    configure(service,target,[row])
    with pytest.raises(DataError, match='离散过大'):
        freeze(service,target,selected)
    token = freeze(service,target,selected,remaining_only=True,edge_mode='spectral')
    assert prepare(app,target,reference_id=token)['status']=='ready'
    for region in service.read(target)['candidates']:
        assert region['recommendation']['reference']['nearest']
        assert not region['batch_allowed'] and not region['recommendation']['label_id']
        assert not region.get('draft_label_id')


def test_spectral_workspace_is_temporary_and_budget_failure_can_retry(library, tmp_path, monkeypatch):
    service, app, _, _, keys, _, _ = library
    path = tmp_path / 'source' / 'large.hdr'
    raw = np.full((231, 640, 8), .01, dtype=np.float32)
    raw[50:110, 120:180] = PP
    envi.save_image(str(path), raw, ext='.dat', metadata=AXIS.copy())
    cube = str(service.registry.import_path(str(path)).datasets[0].id)
    mask = raw[:, :, 0] > .1
    monkeypatch.setattr(service, '_masks', lambda *a: [
        dict(segmentation=mask, predicted_iou=.95, stability_score=.99)])
    token = freeze(service, cube, keys, edge_mode='spectral', remaining_only=True)
    resources = service.sessions.resources
    prep = app.state.annotation_preparation
    monkeypatch.setattr(segmentation_resources, 'memory_bytes', lambda: (0, 0))
    monkeypatch.setattr(prepare_batch, 'physical_memory_bytes', lambda: 240 * 1024**2)
    failed = prepare(app, cube, reference_id=token)
    assert failed['error']['code'] == 'CACHE_MEMORY_BUDGET'
    assert resources._temporary == 0
    with connect_database(service.paths.database) as db:
        assert references.quick_target(service, db, cube)
    monkeypatch.setattr(prepare_batch, 'physical_memory_bytes', lambda: 8 * 1024**3)
    retry = prep.retry(cube, prep.read(cube)['job_ref'])
    row = wait(prep, cube, retry['job_ref'])['items'][0]
    assert row['status'] == 'ready', row
    assert resources.peak_temporary_bytes > resources.retained_limit >= resources.retained_bytes()
    assert resources._temporary == 0


def test_nearest_angle_handles_close_distant_and_tied_classes(monkeypatch):
    monkeypatch.setattr(references, 'axis', lambda ds: {})
    monkeypatch.setattr(references, 'pixels', lambda *a: (
        np.ones((8, 2)), dict(curve=[1., 0.], spread=.4, pixels=8)))
    def match(a, b):
        rows = [dict(label_id=name, name=name, key=name, object_id=name, batch='',
                     image=name, region_id='r', curve=[np.cos(np.radians(x)), np.sin(np.radians(x))])
                for name, x in [('pet', a), ('pp', b)]]
        data = dict(examples=rows, axis={}, params=dict(rule='nearest_angle', max_angle=15))
        return references.match(data, None, np.ones((2, 4)), lambda: None)
    assert match(5.903, 7.435)['label_id'] == 'pet'
    assert match(70.109, 68.053)['label_id'] is None
    assert match(6, 6)['risk'] == 'conflict'
    assert match(20, 14.99)['label_id'] == 'pp'
    assert match(20, 15.01)['label_id'] is None


def test_angle_limit_leaves_distant_region_out_of_confirmed_save(library, tmp_path):
    service, app, _, _, keys, pp, _ = library
    path = tmp_path / 'source' / 'different.hdr'
    raw = np.full((12, 18, 8), .02, dtype=np.float32)
    raw[2:8, 3:9] = PP
    raw[2:8, 11:17] = .45
    envi.save_image(str(path), raw, ext='.dat', metadata=AXIS.copy())
    cube = str(service.registry.import_path(str(path)).datasets[0].id)
    token = freeze(service, cube, keys, edge_mode='sam', angle_limit=15, remaining_only=True)
    assert prepare(app, cube, reference_id=token)['status'] == 'ready'
    close, far = service.read(cube)['candidates']
    assert close['draft_label_id'] == pp
    assert far['angle_skipped'] and not far.get('draft_label_id')
    assert close['status'] == far['status'] == 'pending'
    plan = summary(service, [cube])
    assert plan['items'][0]['prefilled'] == 1
    assert plan['items'][0]['ignored'] == ['光谱角超过上限，未标注']
    assert submit_prefilled(service, [cube], plan)[0]['saved']
    assert len(service.sessions.drafts.get(cube)['document']['regions']) == 1


def test_superpixel_edges_preserve_clean_boundary_and_uniform_background():
    target, larger, raw = circle()
    ds = SimpleNamespace(metadata={}, shape=raw.shape,
        read_region=lambda a,b,c,d: raw[a:b,c:d])
    def refine(mask):
        return spectral_edges.refine(ds, mask, np.ones_like(mask), [dict(curve=PP)], 16, lambda:None)
    np.testing.assert_array_equal(refine(target),target)
    raw[:] = PP
    np.testing.assert_array_equal(refine(larger),larger)


def test_refinement_is_reversible_and_keeps_the_sam_cache(library, tmp_path, monkeypatch):
    service, app, _, _, keys, pp, _ = library
    target, larger, raw = circle()
    path = tmp_path / 'source' / 'overshoot.hdr'
    envi.save_image(str(path), raw.astype('float32'), ext='.dat', metadata=AXIS.copy())
    cube = str(service.registry.import_path(str(path)).datasets[0].id)
    monkeypatch.setattr(service,'_masks',lambda *a:[dict(segmentation=larger,predicted_iou=.95,stability_score=.99)])
    token = freeze(service,cube,keys,edge_mode='spectral')
    assert prepare(app,cube,reference_id=token,edge_trim_radius=0)['status']=='ready'
    item = service._load(cube)['candidates'][0]
    mask = decode_rle(item['rows'],target.shape)
    assert item['spectral_removed'] == larger.sum()-mask.sum()
    assert not (mask & ~larger).any() and not (target & ~mask).any()
    assert (mask & ~target).sum() < (larger & ~target).sum() / 4
    assert 'spectral_excluded' not in service.read(cube)['candidates'][0]
    np.testing.assert_array_equal(decode_rle(item['original_rows'],target.shape), larger)
    monkeypatch.setattr(service,'_masks',lambda *a:pytest.fail('unexpected resegmentation'))
    raw_token = freeze(service,cube,keys,edge_mode='sam')
    assert raw_token != token
    assert prepare(app,cube,reference_id=raw_token,edge_trim_radius=0)['status']=='ready'
    restored = service._load(cube)['candidates'][0]
    np.testing.assert_array_equal(decode_rle(restored['rows'],target.shape),larger)
