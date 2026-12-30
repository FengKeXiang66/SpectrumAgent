"""Local project publication. Trust starts with a separately retained receipt."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile, ZIP_STORED

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.actions.evidence import output_root
from spectrumagent.contracts.schema_v2 import Contract, Digest
from spectrumagent.csv_store.store import CsvStore, bounded, json_value, safe_npz, sha
from spectrumagent.exports.common import safe_path
from spectrumagent.storage import guard

from .samples import SampleSet, _build, assemble, boundary, encoded, target_dtype
from .schema import Geometry, Identity, Metadata, V3Origin, mapping_digest, require


MAX_METADATA = 64 * 1024**2
MAX_NPZ = 512 * 1024**2
source_error = boundary('SAMPLE_SET_SOURCE_CHANGED', '样本集来源未能通过复核')
read_error = boundary('SAMPLE_SET_READ_FAILED', '样本集不可用或核验不通过')


class _Limit(Exception):
    pass


class Receipt(Contract):
    identity: Identity
    fingerprint: Digest
    manifest_sha256: Digest
    npz_sha256: Digest


class Manifest(Contract):
    metadata: Metadata
    fingerprint: Digest
    npz_sha256: Digest


def _has_loss(store, doc):
    if doc.matrix.precision == 'float32_lossy':
        return True
    # Derived V3 tables can widen a lossy parent to float64.
    return any(_has_loss(store, store.read(p.artifact_id, cache=False).metadata)
               for p in doc.parents if p.kind == 'data_model_v3')


@source_error
def from_v3(store: CsvStore, artifact_id: str, *, identity, loss=None):
    """The caller selects the registered input. Snapshot metadata never selects a file."""
    data = store.read(artifact_id, cache=False)
    doc, record, evidence = data.metadata, data.record, data.evidence
    origin = V3Origin(identity=doc.identity, csv_sha256=doc.csv.sha256, parents=doc.parents,
                      metadata_sha256=record['metadata_sha256'], evidence_sha256=record['evidence_sha256'],
                      batch=doc.batch_declaration, protocol_ref=doc.protocol_ref, protocol=evidence['protocol'])
    spatial = doc.spatial.model_copy(deep=True)
    if doc.extraction:
        spatial.source_shapes = {s.source_id: spatial.source_shapes[s.source_id] for s in doc.sources}
    geometry = Geometry(spatial=spatial, extraction=doc.extraction, sources=doc.sources,
                        region_map_policy=doc.region_map_policy, support=doc.support,
                        pixels=[e['pixels'] for e in evidence['support']] if doc.extraction else None)
    mapping = None
    if any(doc.rows.sample_ids):
        mapping = dict(source='v3_declaration', reference=doc.identity.snapshot_id,
                       evidence_sha256=origin.metadata_sha256, rows_sha256=mapping_digest(doc.rows))
    result = _build(data.X, identity=identity, memory_source=None, origin=origin, rows=doc.rows,
                    targets=doc.targets, y=None if doc.targets.kind == 'none' else data.table.y,
                    geometry=geometry, mapping=mapping, values=doc.values, axis=doc.axis,
                    shape_kind=doc.shape_kind, processing=doc.processing, fitting=doc.fitting,
                    source_dtype=doc.matrix.source_dtype, value_origin=doc.matrix.value_origin,
                    upstream_lossy=_has_loss(store, doc), loss=loss)
    require(result.metadata.missing == doc.missing)
    return result


@source_error
def verify_source(samples: SampleSet, trusted: SampleSet):
    """Compare with an independently rebuilt original or immediate verified parent."""
    require(samples is not trusted and trusted._from_input)
    samples.verify()
    m = samples.metadata
    if m.parent:
        # take() verifies the entire trusted parent before selecting any rows.
        expected = trusted.take(m.parent.indices, m.identity)
    else:
        trusted.verify()
        expected = trusted
    require(expected.metadata.identity == m.identity and expected.fingerprint == samples.fingerprint)
    return 'source_checked'


def layouts(m):
    n, b = m.matrix.shape
    layout = {'sa1_X': ((n, b), np.dtype(m.matrix.storage_dtype))}
    if m.targets.kind != 'none':
        layout.update(sa1_y=((n,), target_dtype(m.targets)), sa1_y_missing=((n,), np.dtype(bool)))
    if m.axis.axis_kind == 'wavelength':
        layout['sa1_wavelengths_nm'] = ((b,), np.dtype('<f8'))
    return layout


def _decode(raw, manifest):
    layout = layouts(manifest.metadata)
    # V1 has no compressed members. Never inflate arbitrary archives or trust a
    # header's element count. safe_npz verifies NPY payloads before np.load.
    with ZipFile(BytesIO(raw)) as archive:
        require(all(i.compress_type == ZIP_STORED and i.compress_size == i.file_size
                    and i.orig_filename == i.filename for i in archive.infolist()))
    arrays = safe_npz(raw, layout, layouts=layout)
    return assemble(manifest.metadata, arrays['sa1_X'], arrays.get('sa1_y'), arrays.get('sa1_y_missing'),
                    manifest.fingerprint, arrays.get('sa1_wavelengths_nm'))


def _path(root, name):
    target = safe_path(root, name)
    require(target == root / name)
    return target


def _read_files(folder, receipt):
    require({p.name for p in folder.iterdir()} == {'manifest.json', 'samples.npz'})
    meta = bounded(_path(folder, 'manifest.json'), MAX_METADATA)
    raw = bounded(_path(folder, 'samples.npz'), MAX_NPZ)
    require(sha(meta) == receipt.manifest_sha256 and sha(raw) == receipt.npz_sha256)
    return meta, raw


def _manifest(meta, receipt):
    manifest = Manifest.model_validate(json_value(meta))
    require(manifest.metadata.identity == receipt.identity and manifest.fingerprint == receipt.fingerprint
            and manifest.npz_sha256 == receipt.npz_sha256)
    return manifest


def _checked(folder, receipt):
    meta, raw = _read_files(folder, receipt)
    return _decode(raw, _manifest(meta, receipt))


@dataclass(frozen=True)
class SnapshotStore:
    paths: object

    def _folder(self, identity):
        with connect_database(self.paths.database) as db:
            project = projects.require_project(db, projects.current(db))
        require(identity.project_id == project)
        root = output_root(self.paths, project)
        key = sha256(encoded([identity.asset_id, identity.snapshot_id])).hexdigest()
        return _path(root, 'sample-sets/' + key)

    @read_error
    def inspect(self, receipt: Receipt) -> Metadata:
        """Local-only metadata. Does not open the NPZ or verify its contents."""
        receipt = Receipt.model_validate(receipt.model_dump())
        meta = bounded(_path(self._folder(receipt.identity), 'manifest.json'), MAX_METADATA)
        require(sha(meta) == receipt.manifest_sha256)
        return _manifest(meta, receipt).metadata

    @read_error
    def verify_bytes(self, receipt: Receipt):
        receipt = Receipt.model_validate(receipt.model_dump())
        _read_files(self._folder(receipt.identity), receipt)
        return 'bytes_checked'

    @read_error
    def read(self, receipt: Receipt) -> SampleSet:
        receipt = Receipt.model_validate(receipt.model_dump())
        return _checked(self._folder(receipt.identity), receipt)

    def publish(self, samples: SampleSet) -> Receipt:
        try:
            return self._publish(samples)
        except _Limit:
            raise DataError('SAMPLE_SET_WRITE_FAILED', '超出 V1 载体限制（NPZ 512 MiB，清单 64 MiB），原数据保留。') from None
        except Exception:
            raise DataError('SAMPLE_SET_WRITE_FAILED', '样本集发布失败，请核对数据、保存位置及版本') from None

    def _publish(self, samples):
        samples.verify()
        identity = samples.metadata.identity.model_copy(deep=True)
        folder = self._folder(identity)
        require(not folder.exists())
        if sum(a.nbytes for a in samples.arrays().values()) >= MAX_NPZ:
            raise _Limit
        guard.mkdir(folder.parent, parents=True, exist_ok=True)
        stage = _path(folder.parent, '.pending-' + uuid4().hex)
        guard.mkdir(stage)
        try:
            carrier = _path(stage, 'samples.npz')
            with guard.atomic_output(carrier, kind='SAMPLE_SET_ARRAYS', exclusive=True) as stream:
                np.savez(stream, **samples.arrays())
            if carrier.stat().st_size > MAX_NPZ:
                raise _Limit
            digest = sha(bounded(carrier, MAX_NPZ))
            manifest = Manifest(metadata=samples.metadata, fingerprint=samples.fingerprint, npz_sha256=digest)
            meta = encoded(manifest.model_dump())
            if len(meta) > MAX_METADATA:
                raise _Limit
            with guard.atomic_output(_path(stage, 'manifest.json'), kind='SAMPLE_SET_MANIFEST',
                                     exclusive=True) as stream:
                stream.write(meta)
            receipt = Receipt(identity=identity, fingerprint=samples.fingerprint,
                              manifest_sha256=sha(meta), npz_sha256=digest)
            _checked(stage, receipt)
            require(self._folder(identity) == folder)
            guard.replace(stage, folder, exclusive=True)
            return receipt
        except BaseException:
            for name in ('manifest.json', 'samples.npz'):
                guard.discard_uncommitted(stage / name)
            if stage.is_dir():
                guard.io_path(guard.resolve_delete(stage)).rmdir()
            raise
