"""Synthetic local snapshots. No models, fitting, scoring, or inference."""
import numpy as np
import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import initialize_settings, set_project_paths
from spectrumagent.contracts import schema_v3 as v3
from spectrumagent.csv_store import CsvStore
from spectrumagent.data import DataError
from spectrumagent.sample_set import (
    Identity, SnapshotStore, from_memory, from_v3, mapping_digest, validate_metadata, verify_source,
)
from test_experiment_conversation import application, workspace
from test_spectral_extraction import saved, body, run


@pytest.fixture
def local(workspace, tmp_path):
    initialize_settings(workspace)
    with connect_database(workspace.database) as db:
        project = projects.current(db)
    set_project_paths(workspace, project, '', str(tmp_path/'chosen'))
    return SnapshotStore(workspace), Identity(project_id=project, asset_id='set', snapshot_id='first')


def rows():
    return v3.RowAlignment(row_ids=['r1', 'r2'], source_ids=['table', 'table'], sample_ids=[None]*2,
        batch_ids=[None]*2, group_ids=[None]*2, region_ids=[None]*2, grouping_basis='unknown',
        grouping_scope_id=None, sample_mapping_status='unknown')


def memory(identity, X=None, **options):
    if X is None:
        X = np.arange(4, dtype=np.uint16).reshape(2, 2)
    return from_memory(X, identity=identity, rows=options.pop('rows', rows()), memory_source='input', **options)


def loss(bound):
    return dict(precision='float32_lossy', requested_by='caller', max_absolute_error=bound)


def test_memory(local):
    store, identity = local
    X = np.array([[2**53+1, 2**64-1], [2, 3]], dtype=np.uint64)
    before = X.copy()
    samples = memory(identity, X, y=['红豆', None],
                     targets=dict(kind='classification', dtype='utf8', classes={'红豆':'红色'}, unit=None, missing_count=1))
    X[:] = 0
    receipt = store.publish(samples)
    assert store.verify_bytes(receipt) == 'bytes_checked'
    result = SnapshotStore(store.paths).read(receipt)
    assert result.X.dtype == before.dtype and np.array_equal(result.X, before)
    assert result.metadata.rows == rows() and result.metadata.identity.role == 'unassigned'
    assert result.y.tolist() == ['红豆', ''] and result.y_missing.tolist() == [False, True]
    assert result.metadata.targets.classes == {'红豆':'红色'} and result.wavelengths_nm is None
    assert result.metadata.origin is None and not result.X.flags.writeable
    assert verify_source(result, samples) == 'source_checked'
    with pytest.raises(DataError):
        verify_source(result, store.read(receipt))
    result.metadata.identity.snapshot_id = 'renamed'
    with pytest.raises(DataError):
        store.publish(result)


def test_precision(local):
    store, identity = local
    X = np.array([[1/3, np.nan], [np.inf, -1/7]], dtype=np.float64)
    before = X.copy()
    for i, request in enumerate([None, loss(1e-7)]):
        samples = memory(identity.model_copy(update=dict(snapshot_id=str(i))), X, value_origin='computed',
                         source_dtype='uint16', y=[0.125, None], loss=request,
                         targets=dict(kind='regression', dtype='float64', classes={}, unit='mg/g', missing_count=1))
        got = store.read(store.publish(samples))
        assert got.y.tolist() == [0.125, 0.] and got.y_missing.tolist() == [False, True]
        assert np.array_equal(np.isnan(before), np.isnan(got.X)) and np.isposinf(got.X[1, 0])
        finite = np.isfinite(before)
        diff = max(abs(before[finite] - got.X[finite]))
        if request:
            assert got.X.dtype == np.float32 and 0 < diff == got.metadata.conversion.measured_max <= 1e-7
        else:
            assert got.X.dtype == before.dtype and diff == 0 and got.metadata.conversion is None
    for bad in [X, np.full((2, 1), 2**53+1, dtype=np.uint64), np.full((2, 1), 1e100)]:
        with pytest.raises(DataError):
            memory(identity, bad, loss=loss(0))


def test_real_v3(saved):
    _, service, caller, cube, version, X, folder = saved
    request = body(saved, 'specified_pixels', coordinates=[dict(source_id=cube, row=r, col=1) for r in (3, 1)])
    identifier = run(saved, request)['dataset']['id']
    csv, store = CsvStore(service.paths), SnapshotStore(service.paths)
    identity = Identity(project_id=caller.project_id, asset_id='pixels', snapshot_id='first')
    original = csv.read(identifier, cache=False)
    source_dir = csv.root()/'spectra'/identifier
    old_files = {p.name:p.read_bytes() for p in source_dir.iterdir()}
    before = original.X.copy()
    samples = from_v3(csv, identifier, identity=identity)
    receipt = store.publish(samples)
    got = SnapshotStore(service.paths).read(receipt)
    assert got.X.dtype == before.dtype and np.array_equal(got.X, before) and np.array_equal(before, X[[3, 1], 1])
    assert got.metadata.rows == original.metadata.rows and got.metadata.geometry.sources == original.metadata.sources
    assert got.metadata.geometry.sources[0].annotation_version_id == version
    assert got.metadata.geometry.spatial == original.metadata.spatial
    assert got.metadata.geometry.support == original.metadata.support
    assert got.y.tolist() == list(original.table.y)
    assert got.wavelengths_nm.tolist() == [1000, 1010]
    rebuilt = from_v3(csv, identifier, identity=identity)
    assert verify_source(got, rebuilt) == 'source_checked'
    child = got.take([1, 0], identity.model_copy(update=dict(snapshot_id='second', role='train', split_id='split')))
    other = store.read(store.publish(child))
    assert verify_source(other, rebuilt) == 'source_checked'
    assert other.metadata.rows.row_ids == got.metadata.rows.row_ids[::-1]
    assert other.metadata.geometry.spatial.rows == [1, 3] and other.metadata.geometry.pixels == [[[1, 1]], [[3, 1]]]
    assert np.array_equal(other.X, before[::-1])
    assert old_files == {p.name:p.read_bytes() for p in source_dir.iterdir()}
    # Selected coordinates must be independent, including the nested pixel pairs.
    assert child.metadata.geometry.pixels[0][0] is not got.metadata.geometry.pixels[1][0]
    child.metadata.geometry.pixels[0][0][0] = 0
    with pytest.raises(DataError):
        child.verify()
    got.verify()
    corrupt = got.metadata.model_dump()
    corrupt['geometry']['spatial']['rows'][0] = 0
    with pytest.raises(DataError):
        validate_metadata(corrupt)
    with connect_database(service.database) as db:
        ref = db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=?', (version,)).fetchone()[0]
    annotation = service.sessions.paths.snapshots/ref/'annotation.json'
    saved_bytes = annotation.read_bytes()
    annotation.write_bytes(saved_bytes + b' ')
    with pytest.raises(DataError, match='来源'):
        from_v3(csv, identifier, identity=identity)
    annotation.write_bytes(saved_bytes)
    assert from_v3(csv, identifier, identity=identity).fingerprint == samples.fingerprint
    (folder/'image.dat').write_bytes(b'changed synthetic source')
    with pytest.raises(DataError, match='来源'):
        from_v3(csv, identifier, identity=identity)
    assert store.read(receipt).fingerprint == got.fingerprint


def test_controlled_mapping(local):
    from spectrumagent.sample_set import Confirmation, verify_mapping

    store, identity = local
    fold = dict(scope_id='original-sheet', group_ids=['A', 'B'])
    ordinary = memory(identity, fold_groups=fold)
    assert ordinary.metadata.mapping_coverage == 'none'
    aligned = rows()
    aligned.group_ids = ['A', 'B']
    with pytest.raises(DataError):
        memory(identity, rows=aligned)
    aligned = rows()
    aligned.sample_ids = ['physical-A', None]
    aligned.sample_mapping_status = 'user_confirmed'
    with pytest.raises(DataError):
        memory(identity, rows=aligned)
    proof = Confirmation(project_id=identity.project_id, reference='local', revision=1,
                         assignments={'r1':['table', 'physical-A']})
    with pytest.raises(DataError):
        memory(identity, rows=aligned, confirmation=proof, scoring_unit='sample')
    samples = memory(identity, rows=aligned, confirmation=proof, fold_groups=fold,
                     targets=dict(kind='classification', dtype='integer', classes={'0':'青', '2':'红'},
                                  unit=None, missing_count=1), y=[0, None])
    got = store.read(store.publish(samples))
    assert verify_mapping(got, proof) == 'partial'
    assert got.metadata.mapping.rows_sha256 == mapping_digest(aligned)
    assert got.y.tolist() == [0, 0] and got.y_missing.tolist() == [False, True]
    for indices, status in [([0], 'complete'), ([1], 'none'), ([1, 0], 'partial')]:
        child = got.take(indices, identity.model_copy(update=dict(snapshot_id=str(indices))))
        assert child.metadata.mapping_coverage == status
        assert child.metadata.fold_groups.group_ids == [fold['group_ids'][i] for i in indices]
        assert child.y_missing.tolist() == [bool(i) for i in indices]
        assert child.metadata.targets.missing_count == sum(indices)
        if status != 'none':
            assert verify_mapping(child, proof) == status
    proof.revision += 1
    with pytest.raises(DataError):
        verify_mapping(got, proof)


def test_metadata_and_row_binding(local):
    store, identity = local
    axis = dict(axis_kind='wavelength', feature_count=2, wavelengths=[1.01, 1.032], wavelength_unit='µm',
                names=None, units=None, fingerprint_policy='definition_only', implementation=None, axis_sha256=None)
    samples = memory(identity, axis=axis)
    assert samples.wavelengths_nm.tolist() == [1010, 1032]
    assert samples.metadata.axis.wavelengths == axis['wavelengths']
    assert samples.y is None
    assert memory(identity, axis=axis).fingerprint == samples.fingerprint
    for section, field, value in [('rows','row_ids',['r1','r1']), ('axis','feature_count',1),
                                  ('matrix','shape',[2,3]), ('identity','role','train'),
                                  ('values','stage','raw_dn'), ('rows','sample_mapping_status','user_confirmed'),
                                  ('matrix','precision','float32_lossy'), ('missing','infinity_count',1)]:
        raw = samples.metadata.model_dump()
        raw[section][field] = value
        with pytest.raises(DataError):
            validate_metadata(raw)
    for indices in ([0, 0], [1, -1], [True], [2], []):
        with pytest.raises(DataError):
            samples.take(indices, identity.model_copy(update=dict(snapshot_id='other')))
    for invalid in ([1], [1., np.nan], np.array([1, 2], dtype=object)):
        with pytest.raises(DataError):
            memory(identity, y=invalid, targets=dict(kind='regression', dtype='float64',
                                                   unit=None, classes={}, missing_count=0))
    with pytest.raises(DataError):
        memory(identity, prediction_mode='pixel')
    samples.metadata.rows.row_ids.reverse()
    with pytest.raises(DataError):
        store.publish(samples)


def test_spatial_evidence_and_aggregate(local):
    import json
    from pathlib import Path
    from spectrumagent.contracts.schema_v2 import fingerprint

    store, identity = local
    fixtures = Path(__file__).parent/'fixtures/csv-v3'
    doc = v3.DataModelV3.model_validate_json((fixtures/'means.meta.json').read_bytes())
    pixels = [e['pixels'] for e in json.loads((fixtures/'means.support.json').read_bytes())]
    geo = dict(spatial=doc.spatial.model_dump(), extraction=doc.extraction, sources=doc.sources,
               support=doc.support, region_map_policy=doc.region_map_policy, pixels=pixels)
    inputs = np.arange(36, dtype=np.uint16).reshape(2, 3, 3, 2)
    inputs[:, 0, 0, 0] += 1
    before = inputs.mean(axis=(1, 2))
    assert not np.array_equal(before, before.astype('float32'))
    for mode in ['region_aggregate', 'neighborhood_mean']:
        if mode == 'neighborhood_mean':
            geo['spatial'].update(rows=[1, 1], cols=[1, 1])
            geo['extraction'] = dict(method=mode, window=3, boundary='full_window_only',
                                     quality_filter='disabled', accumulation_dtype='float64', aggregation='mean')
        # Bind this synthetic scene, not the fixture's original source files.
        for i, src in enumerate(geo['sources']):
            src.source_parts = dict(cube=fingerprint(inputs[i].tolist()))
        samples = memory(identity.model_copy(update=dict(snapshot_id=mode)), before, rows=doc.rows,
                         geometry=geo, source_dtype='uint16', value_origin='computed', axis=doc.axis)
        got = store.read(store.publish(samples))
        assert got.X.dtype == before.dtype and np.array_equal(got.X, before)
        assert got.metadata.input_stage == mode and got.metadata.prediction_mode == 'unspecified'
        assert got.metadata.scoring_unit == 'unspecified'
        assert got.metadata.geometry.support == doc.support and got.metadata.rows == doc.rows
    for change in ['pixels', 'support', 'row', 'window', 'source']:
        raw = got.metadata.model_dump()
        g = raw['geometry']
        if change == 'pixels':
            g['pixels'][0].reverse()
        elif change == 'support':
            g['support'][0]['support_sha256'] = 'f'*64
        elif change == 'row':
            g['spatial']['rows'][0] = 0
        elif change == 'window':
            g['extraction']['window'] = 5
        else:
            g['sources'][0]['source_id'] = 'missing'
        with pytest.raises(DataError):
            validate_metadata(raw)
    geo['sources'][0].annotation_sha256 = 'a'*64
    other = memory(got.metadata.identity, before, rows=doc.rows, geometry=geo,
                   source_dtype='uint16', value_origin='computed', axis=doc.axis)
    with pytest.raises(DataError):
        verify_source(got, other)


def test_processed_and_upstream_loss(local):
    import json
    from pathlib import Path

    store, identity = local
    doc = json.loads((Path(__file__).parent/'fixtures/csv-v3/components.meta.json').read_bytes())
    opts = {k: doc[k] for k in ('axis', 'processing', 'values', 'fitting')}
    for dtype in (np.float32, np.float64):
        X = np.eye(2, dtype=dtype)
        samples = memory(identity.model_copy(update=dict(snapshot_id=X.dtype.name)), X, **opts,
                         source_dtype='float64', value_origin='computed', upstream_lossy=True)
        got = store.read(store.publish(samples))
        assert got.metadata.upstream_lossy and got.metadata.conversion is None
        assert got.metadata.fitting.model_dump() == doc['fitting'] and got.wavelengths_nm is None
        assert got.metadata.processing.model_dump() == doc['processing']
        bad = got.metadata.model_dump()
        bad['values'].update(stage='raw_dn', quantity='dn')
        with pytest.raises(DataError):
            validate_metadata(bad)


def test_receipt_and_failure(local, monkeypatch):
    from spectrumagent.storage import guard

    store, identity = local
    samples = memory(identity)
    receipt = store.publish(samples)
    assert store.inspect(receipt) == samples.metadata
    with pytest.raises(DataError):
        store.publish(samples)
    for update in (dict(project_id='wrong'), dict(snapshot_id='wrong'), dict(role='test', split_id='test')):
        with pytest.raises(DataError):
            store.read(receipt.model_copy(update=dict(identity=identity.model_copy(update=update))))
    second = identity.model_copy(update=dict(snapshot_id='second'))
    original = guard.replace

    def fail(src, dst, **kwargs):
        if src.is_dir():
            raise OSError('private source path')
        return original(src, dst, **kwargs)

    monkeypatch.setattr(guard, 'replace', fail)
    with pytest.raises(DataError) as exc:
        store.publish(memory(second))
    assert 'private' not in str(exc.value.as_dict()) and not exc.value.payload.context
    assert list(store._folder(identity).parent.iterdir()) == [store._folder(identity)]
    assert store.read(receipt).fingerprint == samples.fingerprint


def test_corruption_and_layout(local):
    from hashlib import sha256
    from io import BytesIO
    import json
    from zipfile import ZipFile

    store, identity = local
    samples = memory(identity)
    receipt = store.publish(samples)
    folder = store._folder(identity)
    meta, carrier = folder/'manifest.json', folder/'samples.npz'
    original, good = meta.read_bytes(), carrier.read_bytes()

    def check_bad(raw, version=1):
        carrier.write_bytes(raw)
        data = json.loads(original)
        data['metadata']['schema_version'] = version
        data['npz_sha256'] = sha256(raw).hexdigest()
        meta.write_text(json.dumps(data), encoding='utf-8')
        with pytest.raises(DataError):
            store.read(receipt)
        # Even if handed replacement physical hashes, enforce layout and content.
        edited = receipt.model_copy(update=dict(npz_sha256=data['npz_sha256'],
                                                 manifest_sha256=sha256(meta.read_bytes()).hexdigest()))
        assert store.verify_bytes(edited) == 'bytes_checked'
        with pytest.raises(DataError):
            store.read(edited)

    check_bad(good, 2)
    check_bad(good[:-1])
    for arrays in ({}, dict(extra=samples.X), dict(sa1_X=samples.X[::-1]),
                   dict(sa1_X=np.zeros((2, 2), dtype=object)), dict(sa1_X=samples.X.astype('float32')),
                   dict(sa1_X=samples.X.reshape(1, 4)), dict(sa1_X=samples.X, unexpected=samples.X)):
        stream = BytesIO()
        np.savez(stream, **arrays)
        check_bad(stream.getvalue())
    with ZipFile(BytesIO(good)) as z:
        member = z.read('sa1_X.npy')
    for bad in (member[:-1], member+b'!', member):
        archive = BytesIO()
        with ZipFile(archive, 'w') as z:
            z.writestr('sa1_X.npy', bad)
            if bad == member:
                with pytest.warns(UserWarning):
                    z.writestr('sa1_X.npy', member)
        check_bad(archive.getvalue())


def test_existing_formats_unchanged(tmp_path):
    from scipy.io import savemat
    from spectrumagent.experiments.mat_io import load_archive_arrays

    arrays = dict(X=np.eye(2), y=np.array([[0, 1]]), wavelengths_nm=np.array([[650., 660.]]))
    for suffix, write in [('mat', savemat), ('npz', lambda p, a: np.savez_compressed(p, **a))]:
        path = tmp_path/('synthetic.'+suffix)
        write(path, arrays)
        before = path.read_bytes()
        result = load_archive_arrays(path, arrays)
        assert all(np.array_equal(result[k].reshape(-1), v.reshape(-1)) for k, v in arrays.items())
        assert path.read_bytes() == before
