"""Local saved-annotation review. No path, authority flag or tool schema."""
import json
from typing import Literal
from uuid import uuid4

import numpy as np
from pydantic import Field, FiniteFloat

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.contracts import schema_v2 as v2, schema_v3 as v3
from spectrumagent.csv_store import CsvStore
from spectrumagent.csv_store.store import bounded, safe_path, sha
from spectrumagent.data import DataError
from spectrumagent.extraction.inputs import frozen
from spectrumagent.extraction.kernel import selections
from spectrumagent.extraction.result import bundle
from spectrumagent.sample_set import Confirmation, Identity, from_v3
from spectrumagent.sample_set.samples import assemble, missing
from spectrumagent.sample_set.schema import Neighborhood, FoldGroups
from . import csv_usage, managed, source_use
from .inputs import WAVELENGTH_UNITS, quality_mask
from .schema import InputModel, Quality


class LocalReview(InputModel):
    project_id: str
    snapshot_id: str
    evidence_sha256: str
    revision: int = Field(ge=1)
    quantity: Literal['reflectance', 'dn']
    processing: Literal['none']
    divisor: FiniteFloat = Field(gt=0)
    wavelength_unit: Literal['nm', 'um']
    mode: Literal['IMAGE', 'MAPPED', 'MIXED', 'unknown']
    assignments: dict[str, str] = Field(default_factory=dict)
    window: int = Field(ge=1, le=31)
    quality: Quality


def require(value):
    if not value:
        raise DataError('SAVED_SPECTRA_INVALID', '请核对本机取谱版本、完整成员、物理量、缩放与空间证据。')


def check_measurement(dataset, quantity, divisor, unit, *, local=False):
    meta = dataset.metadata
    measurement = meta['measurement']
    values = measurement['values']
    allowed = (quantity, 'unknown') if local else (quantity,)
    require(not measurement['conflicts'] and values['quantity'] in allowed
            and values['processing'] in (('none', 'unknown') if local else ('none',))
            and not meta['scale_applied'] and meta['scale_factor'] == divisor
            and (local or meta['scale_source'] == 'header')
            and (quantity != 'dn' or divisor == 1))
    declared = str(meta.get('wavelength units', '')).strip().lower()
    require(declared in WAVELENGTH_UNITS[unit] or (local and not declared))
    return measurement


def images(members):
    return [source_use.image(m['cube_id'], m['parts']['source/data'],
            dict(object_id=m.get('object_id'), batch=m['batch'])) for m in members]


def guard(db, store, members):
    rows = images(members)
    graph = source_use.Graph(db, rows)
    csv_usage.protect_images(db, store, rows, graph)
    for row in rows:
        graph.protect(row)
        keys = graph.group(row)
        require(not keys.intersection(graph.conflicts | graph.sealed))
        objects = {k for k in graph.group(row, 'object') if k.startswith('object_id:')}
        if row['identity']['object_id']:
            require(objects <= source_use.tokens(row))
    return graph


def registration(db, project, members):
    pins = []
    for member in members:
        row = db.execute("""SELECT d.payload,v.snapshot_ref,m.revision,m.header_key,m.payload
            FROM dataset_registry d JOIN annotation_version v ON v.cube_id=d.id
            LEFT JOIN dataset_measurement m ON m.cube_id=d.id
            WHERE d.project_id=? AND d.id=? AND v.id=?
            AND NOT EXISTS (SELECT 1 FROM annotation_review_open WHERE cube_id=d.id)""",
            (project, member['cube_id'], member['annotation_version_id'])).fetchone()
        require(row)
        pins.append(managed.digest(list(row)))
    return pins


def prepare_saved(dialogue, sessions, owner, table, review: LocalReview, *, verify=None,
                  request_id=None, test_fraction=None, seed=42):
    """Trusted local review of an immutable extraction. Keep mandatory pins through commit."""
    from spectrumagent.agent.goals import latest
    from .csv_training import prepare_from_csv
    store = CsvStore(dialogue.service.paths)
    require(sessions.database == dialogue.database and review.window % 2 == 1)
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        previous = dialogue._read(owner, db)
        goal = latest(db, owner)[:2]
        managed.check_request(db, owner, request_id)
        require(projects.current(db) == review.project_id)
        csv_usage.guard_parent(db, store, table)
        record, doc, _, plan = csv_usage.metadata(store, table)
        require(doc.creation == 'extraction' and doc.targets.kind == 'classification'
                and doc.extraction.method in ('region_center', 'specified_pixels', 'stride')
                and doc.matrix.precision == 'preserve' and doc.processing.path == 'none'
                and doc.values.stage == doc.values.quantity == 'unknown'
                and doc.fitting.scope == 'none' and not doc.parents
                and review.snapshot_id == record['snapshot_id']
                and review.evidence_sha256 == record['evidence_sha256']
                and plan['files']['evidence.json']['bytes'] <= 64*1024**2)
        raw = bounded(safe_path(store.root(), record['evidence_relative']))
        require(sha(raw) == review.evidence_sha256)
        members = json.loads(raw)['provenance'].get('members')
        require(members and len(members) <= 4096)
        ids = [m['cube_id'] for m in members]
        require(len(ids) == len(set(ids)) and set(review.assignments) <= set(ids)
                and (review.mode == 'MAPPED' or not review.assignments))
        mode = review.mode
        if mode == 'MAPPED' and set(review.assignments) != set(ids):
            mode = 'partial'
        for m in members:
            sid = m['cube_id']
            m['ref'] = managed.digest([review.project_id, sid])
            value = review.assignments.get(sid)
            if value is not None:
                require(value.strip() and len(value) <= 160)
            m['object_id'] = m['ref'] if mode == 'IMAGE' else value.strip().casefold() if value else None
        pins = registration(db, review.project_id, members)
        # A new whole-image replay has no pre-existing training-side grant.
        from spectrumagent.extraction.scope import protect
        protect(db,store,review.project_id,images(members),registered=True)
        graph = guard(db, store, members)
        for m, row in zip(members, images(members)):
            m['component'] = managed.digest(sorted(graph.group(row)))
        if mode in ('MAPPED', 'IMAGE'):
            require(all(len({m['object_id'] for m in members if m['parts']['source/data'] == binary}) == 1
                        for binary in {m['parts']['source/data'] for m in members}))
    selected = [dict(cube_id=m['cube_id'], annotation_version_id=m['annotation_version_id']) for m in members]
    checks = []
    with frozen(sessions, selected, commit_checks=checks) as (rasters, _):
        for raster, m in zip(rasters, members):
            require(raster.parts == m['parts'] and list(raster.dataset.shape) == m['shape'])
            m['measurement'] = check_measurement(raster.dataset, review.quantity, review.divisor,
                                                 review.wavelength_unit, local=True)
        params = dict(target_kind='classification', precision='preserve', grouping_basis=doc.rows.grouping_basis,
                      grouping_scope_id=doc.rows.grouping_scope_id, batches={m['cube_id']:m['batch'] for m in members})
        replay = bundle(rasters, selections(rasters, doc.extraction), doc.extraction, params, review.project_id, table)
        require([sha(v) for v in (replay.csv, replay.metadata, replay.evidence)] ==
                [record['sha256'], record['metadata_sha256'], record['evidence_sha256']])
        parent = from_v3(store, table, identity=Identity(project_id=review.project_id, asset_id=table,
                         snapshot_id=review.snapshot_id))
        parent, positions = derive(parent, rasters, members, review)
        proof = dict(mode=mode, members=members, pins=pins, positions=positions, goal=list(goal),
                     declaration_sha256=managed.digest(review.model_dump()),
                     review=review.model_dump(exclude={'assignments'}), extraction=doc.extraction.method)
        def before_commit(db):
            if verify:
                verify(db)
            require(latest(db, owner)[:2] == goal and dialogue._read(owner, db) == previous)
            csv_usage.guard_parent(db, store, table)
            protect(db,store,review.project_id,images(members),registered=True)
            recheck(db, store.paths, {'saved':proof})
            for check in checks:
                check()

        return prepare_from_csv(dialogue, store.paths, owner, table, verify=before_commit, request_id=request_id,
                                test_fraction=test_fraction, seed=seed, _saved=(parent, proof))


def derive(raw, rasters, members, review):
    """Keep unscaled storage and original row order. Quality uses physical float64 values."""
    k = review.window
    radius = k // 2
    datasets = {r.source_id:r.dataset for r in rasters}
    by_id = {m['cube_id']:m for m in members}
    positions, windows, supports, values = [], [], [], []
    geo = raw.metadata.geometry
    for i, (sid, r, c) in enumerate(zip(raw.metadata.rows.source_ids, geo.spatial.rows, geo.spatial.cols)):
        ds = datasets[sid]
        if min(r, c, ds.shape[0]-r-1, ds.shape[1]-c-1) < radius:
            continue
        block = ds.read_region(r-radius, r+radius+1, c-radius, c+radius+1)
        require(np.array_equal(block[radius, radius], raw.X[i], equal_nan=True))
        if not np.isfinite(block).all():
            continue
        physical = managed.exact(block) / review.divisor
        if not quality_mask(physical, block, review.quality).all():
            continue
        positions.append(i)
        if k > 1:
            pixels = [[y, x] for y in range(r-radius, r+radius+1) for x in range(c-radius, c+radius+1)]
            region = raw.metadata.rows.region_ids[i]
            windows.append(pixels)
            supports.append(v3.Support(original_pixels=k*k, filtered_pixels=k*k, participating_pixels=k*k,
                            support_sha256=v3.support_fingerprint(sid, region, pixels)))
            total = np.zeros(block.shape[-1], np.float64)
            for pixel in block.reshape(-1, block.shape[-1]):
                total += pixel
            values.append(total / (k*k))
    require(positions)
    selected = raw.take(positions, raw.metadata.identity.model_copy(update={'snapshot_id':str(uuid4())}))
    m = selected.metadata.model_copy(deep=True)
    m.axis.wavelength_unit = review.wavelength_unit
    m.axis.axis_sha256 = v2.axis_fingerprint(m.axis)
    m.values = v2.ValueSemantics(stage='raw_dn' if review.quantity == 'dn' else 'reflectance',
        quantity=review.quantity, unit=None, scale=1/review.divisor, offset=0, declaration_source='user', warnings=[])
    m.processing.input_values = m.values
    m.processing.transform_fingerprint = v2.transform_fingerprint(m.processing)
    m.prediction_mode = 'pixel' if k == 1 else 'sliding_window'
    X = selected.X
    if k > 1:
        m.geometry.extraction = Neighborhood(method='neighborhood_mean', window=k, boundary='full_window_only',
                quality_filter='finite_spectrum', accumulation_dtype='float64', aggregation='mean')
        m.geometry.pixels, m.geometry.support = windows, supports
        X = np.asarray(values, np.float64)
        m.matrix = m.matrix.model_copy(update=dict(value_origin='computed', storage_dtype='float64', precision='float64'))
        m.input_stage = 'neighborhood_mean'
        m.missing = missing(X)
    rows = m.rows
    rows.sample_ids = [by_id[s]['object_id'] for s in rows.source_ids]
    if any(rows.sample_ids):
        rows.sample_mapping_status = 'user_confirmed'
        confirmation = Confirmation(project_id=review.project_id, reference=review.evidence_sha256,
            revision=review.revision, assignments={rid:[s, obj] for rid,s,obj in
                zip(rows.row_ids, rows.source_ids, rows.sample_ids) if obj})
        m.mapping = confirmation.evidence(rows)
    m.fold_groups = FoldGroups(scope_id=review.evidence_sha256, group_ids=[by_id[s]['component'] for s in rows.source_ids])
    return assemble(m.model_dump(), X, selected.y, selected.y_missing, from_input=True), positions


def restrict(proof, scope, mask, doc):
    """Separate member evidence before publication, including zero-row views of held objects."""
    require(scope)
    members = proof['members']
    groups = {m['cube_id']:m['component'] for m in members}
    held = {groups[s] for i,s in enumerate(doc.rows.source_ids) if mask is not None and mask[i]}
    for side, reserved in (('train', False), ('reserved', True)):
        if scope[side]:
            chosen = [m for m in members if (m['component'] in held) == reserved]
            scope[side]['images'] = images(chosen)
            keys = set(scope[side]['keys'])
            for m in chosen:
                keys.update(source_use.digest((kind, val)) for kind,val in (
                    ('sample', m['object_id']), ('binary', m['parts']['source/data']),
                    ('source', m['cube_id']), ('batch', m['batch'])) if val)
            scope[side]['keys'] = sorted(keys)
    if held:
        require(not csv_usage.overlaps(scope['train'], scope['reserved']))
    keep = [i for i,m in enumerate(members) if m['component'] not in held]
    return dict(proof, members=[members[i] for i in keep], pins=[proof['pins'][i] for i in keep],
                positions=[i for i in proof['positions'] if mask is None or not mask[i]])


def recheck(db, paths, pending):
    proof = pending['saved']
    members = proof['members']
    require(registration(db, projects.current(db), members) == proof['pins'])
    graph = guard(db, CsvStore(paths), members)
    for row, member in zip(images(members), members):
        require(managed.digest(sorted(graph.group(row))) == member['component'])
