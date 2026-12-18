"""Opt-in transmission image contours, from band selection to folder save."""
from types import SimpleNamespace

import numpy as np
import pytest
from spectral.io import envi

from spectrumagent.annotation import dark_core
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from test_annotation_prefill import auto, scene, workspace, summary, submit
from test_annotation_folders import plan as folder_plan
from test_annotation_preparation import request, wait


def transmission():
    y, x = np.indices((192, 200))
    r = np.hypot(y - 99, x - 108)
    data = np.zeros((*r.shape, 3), dtype=np.float32)
    data[r < 78] = [.2, .4, .5]
    data[r < 47] = [.35, .7, 1.]
    data[r < 34] = [.07, .55, .4]
    data[98:100, 155:] = [.4, .65, 1.]
    return data, r


def test_band_units_order_and_no_outer_fallback():
    data, r = transmission()
    ds = SimpleNamespace(metadata={'wavelength units': 'um'}, shape=data.shape,
                         wavelengths=[1.075, .989, 1.062],
                         read_subimage=lambda rows, cols, bands: data[:, :, [2, 0, 1]][:, :, bands])
    indices, _ = dark_core.bands(ds)
    assert indices == [1, 2, 0]
    mask = dark_core.detect(ds, indices, lambda: None)[0]['segmentation']
    assert mask[r < 30].all() and not mask[r > 35].any()
    data[r < 24] = 0
    assert not dark_core.detect(ds, indices, lambda: None)
    data[r < 47] = [.07, .55, .4]
    data[r >= 47] = 0  # A solid bright patch without a surrounding ring.
    assert not dark_core.detect(ds, indices, lambda: None)
    data[:] = 0
    assert not dark_core.detect(ds, indices, lambda: None)
    ds.metadata['bbl'] = [1, 0, 1]
    with pytest.raises(DataError):
        dark_core.bands(ds)
    del ds.metadata['bbl']
    ds.wavelengths = [1.2, 1.3, 1.4]
    with pytest.raises(DataError):
        dark_core.bands(ds)


def test_switch_from_halo_replay_and_save(auto, tmp_path, monkeypatch):
    service, app, _, _, label, _ = auto
    data, r = transmission()
    path = tmp_path / 'source' / 'fertile' / 'egg.hdr'
    path.parent.mkdir()
    envi.save_image(str(path), data, ext='.dat', metadata={
        'wavelength': list(dark_core.TARGET_NM), 'wavelength units': 'Nanometers'})
    cube = str(service.registry.import_path(str(path)).datasets[0].id)
    store = LabelStore(service.paths.database)
    scope = dict(project_id=label['project_id'], root=str(path.parent.parent), cube_ids=[cube])
    _, apply = folder_plan(store, scope, mode='prefill',
                           rules=[dict(directory='fertile', same_class=True, name='fertile')])
    receipt = store.apply_tree(apply)
    preparation = app.state.annotation_preparation

    def generate(inner):
        req = request([cube])
        req.sam.view.bands = [0, 1, 2]
        req.folder_batch = receipt['batch_id']
        req.single_object = True
        req.inner_dark = inner
        ref = preparation.start(cube, req)['job_ref']
        result = wait(preparation, cube, ref)
        assert result['ready_count'] == 1, result
        return service._load(cube)

    calls = []
    def outer(*_):
        calls.append(1)
        return [dict(segmentation=r < 78, predicted_iou=.97, stability_score=.98)]
    monkeypatch.setattr(service, '_masks', outer)
    before = generate(False)
    assert before['candidates'][0]['pixel_count'] > 15000
    current = generate(True)
    assert current['cache_key'] != before['cache_key']
    assert current['statistics']['subject']['inner_dark']
    candidate, = current['candidates']
    assert candidate['predicted_iou'] is None
    mask = decode_rle(candidate['rows'], r.shape)
    assert mask[r < 28].all() and not mask[r > 35].any()
    replay = generate(True)
    assert replay['reused_contours'] and replay['candidates'][0]['rows'] == candidate['rows']
    assert len(calls) == 1
    assert generate(False)['candidates'][0]['pixel_count'] > 15000
    assert generate(True)['candidates'][0]['rows'] == candidate['rows']
    plan = summary(service, [cube])
    assert plan['operation'], plan
    assert 'saved' in submit(service, [cube], plan)[0]
    region, = service.sessions.drafts.get(cube)['document']['regions']
    assert region['geometry']['rows'] == candidate['rows']
    assert region['provenance']['segmentation_source'] == 'inner_dark'
