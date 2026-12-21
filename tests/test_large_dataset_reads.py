"""Regression oracles for bounded reads, registration and single-image navigation."""
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from spectral.io import envi

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src-python')]
from test_experiment_conversation import application, workspace
from spectrumagent.api import datasets
from spectrumagent.api.registry import display_names
from spectrumagent.api.schemas import RegionRequest
from spectrumagent.csv_store import probe
from spectrumagent.data import DataError, MemmapAccess, SpectrumDataSet


def bind(data, interleave='bip', raw=False):
    axes = {'bip': (0, 1, 2), 'bil': (0, 2, 1), 'bsq': (2, 0, 1)}[interleave]
    storage = data.transpose(axes).copy().transpose(np.argsort(axes))
    storage.flags.writeable = False
    return SpectrumDataSet(name='test', shape=data.shape, dtype=data.dtype.name, interleave=interleave,
                           wavelengths=[], data_path='', header_path='').bind(
                               MemmapAccess(lambda: storage), raw=raw, scale_factor=65535.)


@pytest.mark.parametrize('interleave', ['bip', 'bil', 'bsq'])
@pytest.mark.parametrize('dtype', ['>u2', '<i4', '>f4', '<f8'])
@pytest.mark.parametrize('raw', [True, False])
def test_bounded_reads_preserve_order_precision_and_ownership(interleave, dtype, raw):
    source = np.arange(8*9*12).reshape(8, 9, 12).astype(dtype)
    ds = bind(source, interleave, raw)
    for indices in (([1, 3, 5], [1, 4, 7], [2]), ([3], [8], range(12)),
                    ([7, 3, 1], [0, 0], [8, 0, 8]), (range(8), range(9), range(12))):
        expected = source[np.ix_(*indices)]
        if not raw:
            expected = expected.astype(np.float64) / 65535.
        actual = ds.read_subimage(*indices)
        assert actual.dtype == expected.dtype and actual.tobytes() == expected.tobytes()
        actual.fill(0)
        assert ds.read_subimage(*indices).tobytes() == expected.tobytes()
    with pytest.raises(DataError, match='索引'):
        ds.read_band(-1)


@pytest.mark.parametrize('bands', [1, 2, 3, 7, 128])
@pytest.mark.parametrize('pixels', [5, 62, 10000])
def test_mean_preserves_pixel_order_and_nonfinite_bands(monkeypatch, bands, pixels):
    source = np.random.default_rng(42).normal(size=(33, 25, bands))
    if bands >= 3:
        source[:, :, 0] = np.nan
        source[4, 10, 1] = np.nan
        source[3, 3, 2] = np.inf
    ds = bind(source, 'bil')
    region = RegionRequest(l0=1, l1=32, s0=2, s1=25)
    values = source[1:32, 2:25] / 65535.
    monkeypatch.setattr(datasets, 'MEAN_BLOCK_BYTES', 8 * pixels * bands)
    original = MemmapAccess.read
    sizes = []
    def record(self, rows, cols, *args, **kwargs):
        sizes.append(len(rows) * len(cols))
        return original(self, rows, cols, *args, **kwargs)
    monkeypatch.setattr(MemmapAccess, 'read', record)
    mean, nan = datasets.region_mean(ds, region)
    expected = np.mean(values, axis=(0, 1), dtype=np.float64)
    assert mean.tobytes() == expected.tobytes()
    assert np.array_equal(nan, np.isnan(values).all(axis=(0, 1)))
    assert sum(sizes) == 31 * 23
    if bands > 1:
        assert max(sizes) <= pixels


def test_duplicate_names_keep_reserved_suffixes_and_raw_modes():
    rows = [('a', 'same', False), ('b', 'same.hdr', False), ('c', 'same', True),
            ('d', 'same（数值缩放 #2）', False), ('e', 'same（原始 DN）', False)]
    assert list(display_names(rows).values()) == [
        'same（数值缩放）', 'same（数值缩放 #3）', 'same（原始 DN #2）', 'same（数值缩放 #2）', 'same（原始 DN）']


def test_training_pins_compressed_snapshots_and_releases_decoded_inputs(application, tmp_path, monkeypatch):
    import weakref
    from spectrumagent.experiments import workspace_training as training
    from test_workspace_training import imported

    owner, dialogue, _ = imported(application, tmp_path, 4)
    registry, sessions = application.state.dataset_registry, application.state.annotation_sessions
    baseline = dialogue._read(owner)['document']['workspace_selection']
    cubes = [item['cube_id'] for item in baseline]
    original = training._label_map
    decoded = []
    def track(snapshot):
        if len(decoded) == len(cubes):
            # No decoded input from the validation pass should still be live.
            assert all(ref() is None for ref in decoded)
        raster = original(snapshot)
        decoded.append(weakref.ref(raster))
        return raster
    monkeypatch.setattr(training, '_label_map', track)
    result = training.prepare(dialogue, registry, sessions, owner, cubes)
    assert len(decoded) == 2 * len(cubes)
    assert result['workspace_selection'] == baseline


def test_receipt_and_open_are_scoped_and_verify_only_one_source(application, tmp_path, monkeypatch):
    source = tmp_path / 'images'
    source.mkdir()
    for i in range(7):
        envi.save_image(str(source / f'{i}.hdr'), np.ones((4, 6, 8), np.float32), ext='.dat')
    registry = application.state.dataset_registry
    prefix = '/api/v1/datasets'
    with TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token}) as client:
        project = client.get('/api/v1/projects').json()[0]['id']
        body = {'project_id': project, 'path': str(source)}
        with monkeypatch.context() as patch:
            def no_names(*args):
                raise AssertionError('receipt must not enumerate unrelated records')
            patch.setattr(registry, '_labels', no_names)
            response = client.post(prefix + '/import/receipt', json=body)
        assert response.status_code == 200, response.text
        items = response.json()['datasets']
        assert len(items) == 7 and all(set(item) == {'id', 'existing'} and not item['existing'] for item in items)
        assert client.post(prefix + '/import/receipt', json=body).json()['datasets'] == [
            dict(row, existing=True) for row in items]
        cube = items[2]['id']
        url = f'{prefix}/{cube}'
        stored = client.get(url).json()
        validated = []
        original = registry._read_stored
        def track(ds, mode):
            validated.append(ds.header_path)
            return original(ds, mode)
        monkeypatch.setattr(registry, '_read_stored', track)
        assert client.get(url + '/open').json() == stored
        assert validated == [stored['dataset']['header_path']]
        held = registry.import_path(str(source / '2.hdr'), result='batch')
        assert str(held[0].id) == cube
        (source / '2.dat').rename(source / 'gone.dat')
        assert client.get(url + '/open').json()['error'] == 'SOURCE_CHANGED'
        assert client.get(url).json() == stored
        # A failed batch must not leave a new image behind.
        envi.save_image(str(source / '8.hdr'), np.ones((4, 6, 8), np.float32), ext='.dat')
        assert client.post(prefix + '/import/receipt', json=body).status_code == 400
        assert registry.catalog()['total'] == 7


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'gb18030'])
def test_csv_narrow_passes_keep_multiline_preview_and_exact_counts(tmp_path, monkeypatch, encoding):
    source = tmp_path / 'table.csv'
    source.write_bytes(('仪器,测试\r\n样品,标签,410,420,430\r\n'
                        '1,"蓝\r\n色",1.0,2,3\r\n2,红,1.0,NaN,4\r\n3,缺列\r\n'
                        '4,红,1.00,3,\r\n5,绿,1.0,4,6\r\n').encode(encoding))
    expected = probe.probe_csv_file(source, header_row=1)
    monkeypatch.setattr(probe, 'PROFILE_DISTINCT_BUDGET', 2)
    actual = probe.probe_csv_file(source, header_row=1)
    assert actual == expected
    assert actual['encoding'] == encoding and actual['data_start_row'] == 2
    assert actual['preview'][0][1] == '蓝\r\n色' and actual['preview'][2] == ['3', '缺列']
    assert actual['row_count'] == 5 and actual['irregular_rows'] == 1
    assert actual['profiles'][2]['unique_count'] == 2
    assert actual['profiles'][3]['non_finite_count'] == 1
    assert actual['profiles'][4]['empty_count'] == 1
