"""Read-only evidence for local managed results. Never creates a draft or a claim."""
import json
import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.sample_set import Receipt, SnapshotStore
from spectrumagent.sample_set.samples import wavelengths
from . import managed
from .csv_training import _axis_replay, spectrum
from .schema import ExperimentConfig

FILE = 'managed-input.json'


def capture(paths, config):
    spec = config.train
    with connect_database(paths.database) as db:
        evidence, receipt, doc = managed.registered(db, spec.binding, spec.revision)
        managed.require(config.test_usage == doc.get('test_usage')
                        and bool(config.test) == bool(doc.get('test')) == bool(evidence.get('holdout') or evidence.get('external'))
                        and spec == managed.spec_for(doc, spec.revision))
        managed.reviewed_axis(doc, config.wavelengths_nm, config.excluded_ranges_nm)
    return dict(version=1, binding=spec.binding, config=managed.digest(config.model_dump(mode='json')),
                receipt=receipt.model_dump(), evidence=evidence)


def inspect(paths, config, archive):
    """Match the immutable registration, independent of current session and draft revisions."""
    from .csv_usage import guard_managed
    spec = config.train
    require = managed.require
    require(spec.kind == 'managed_v1'
            and archive['version'] == 1 and archive['binding'] == spec.binding
            and archive['config'] == managed.digest(config.model_dump(mode='json')))
    evidence = archive['evidence']
    receipt = Receipt.model_validate(archive['receipt'])
    require(managed.digest(evidence) == spec.binding and evidence['receipt'] == archive['receipt']
            and evidence['purpose'] == 'development'
            and bool(config.test) == bool(evidence['reserved_digest']) == bool(evidence.get('holdout') or evidence.get('external'))
            and spec.model_dump(exclude={'binding','revision','operations'}) == evidence['spec']
            and spec.revision >= evidence['revision'] and receipt.identity.role == 'train')
    with connect_database(paths.database) as db:
        project = projects.current(db)
        row = db.execute("""SELECT evidence,owner,revision FROM experiment_sample_binding
                        WHERE project_id=? AND binding=? AND enabled=1""", (project,spec.binding)).fetchone()
        require(row and receipt.identity.project_id == project and json.loads(row[0]) == evidence
                and list(row[1:]) == [evidence['owner'], evidence['revision']])
        managed.verify_version(db, project, receipt, evidence['source'])
        if evidence['source']:
            guard_managed(db, receipt.identity.asset_id, accessed=evidence['scope'], binding=spec.binding)
            if evidence.get('external'):
                require(any(key == spec.binding and proof == evidence for key, proof, _ in managed.reservations(db)))
    store = SnapshotStore(paths)
    if evidence.get('holdout'):
        store.verify_bytes(managed.test_receipt(evidence, receipt))
    m = store.inspect(receipt)
    store.verify_bytes(receipt)
    # Compare the declaration as archived. Older bindings predate sampling metadata.
    require(m.parent.fingerprint == evidence['parent']
            and spectrum(m, include_sampling=spec.spectrum.sampling is not None) == spec.spectrum.model_dump()
            and spec.input_stage == m.input_stage)
    axis = wavelengths(m.axis)
    _axis_replay(axis, np.asarray(config.unmasked_wavelengths_nm or config.wavelengths_nm), spec.operations)
    result = dict(status='verified', read_only=True, can_resume=False, rows=m.matrix.shape[0],
                  storage_dtype=m.matrix.storage_dtype, precision=m.matrix.precision,
                  upstream_lossy=m.upstream_lossy, spatial=None)
    saved = evidence.get('saved')
    if not saved:
        return result
    review = saved['review']
    window = review['window']
    require(m.origin.evidence_sha256 == review['evidence_sha256'] and window == spec.neighborhood
            and m.prediction_mode == ('pixel' if window == 1 else 'sliding_window')
            and getattr(m.geometry.extraction, 'window', 1) == window
            and m.values.quantity == review['quantity'] and m.values.scale == 1/review['divisor']
            and m.processing.path == 'none' and m.fitting.scope == 'none'
            and m.geometry.pixels and len(m.geometry.pixels) == len(saved['positions']))
    result.update(members=len(saved['members']), mode=saved['mode'])
    result['spatial'] = dict(binding=spec.binding, prediction=m.prediction_mode, window=window,
        extraction=saved['extraction'], boundary='full_window_only', quality=review['quality'],
        quantity=review['quantity'], divisor=review['divisor'], axis_nm=axis.tolist(),
        operations=spec.operations, preprocessing=managed.digest(config.model_dump(mode='json')['preprocessing']))
    return result


def restore(service, identifier, *, check=None):
    from .service import read_json
    record = service.get(identifier)
    managed.require(record['status'] == 'succeeded')
    document = read_json(service.artifact(identifier, 'config.json', check=check))
    managed.require(document == record['config'] and document['train']['kind'] == 'managed_v1')
    if FILE not in record['artifacts']:
        return dict(status='historical_only', read_only=True, can_resume=False, spatial=None)
    try:
        archive = read_json(service.artifact(identifier, FILE, check=check))
        return inspect(service.paths, ExperimentConfig.model_validate(document), archive)
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        raise DataError('SAMPLE_BINDING_INVALID', '受管归档证据不完整，仅可查看历史结果。') from None
