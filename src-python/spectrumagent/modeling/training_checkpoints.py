"""Atomic, hash-verified fold units; partial truth never includes unfinished rows."""
import hashlib
import json
import re
from pathlib import PurePosixPath
from uuid import uuid4

import numpy as np
from backend.database import connect_database
from spectrumagent.storage import guard as storage
from . import ModelingError
from .evaluation import encode, digest, summarize


def array_digest(value):
    return hashlib.sha256(np.ascontiguousarray(value).tobytes()).hexdigest()


def prepare(control, data, folds, protocol, threshold, support):
    identity = {'body': control.binding['body'], 'code_identity': control.binding['code_identity'],
                'cubes': data['cubes'], 'classes': data['classes'], 'pipeline': data['pipeline'],
                'axis': [data['wavelengths'], data['wavelength_unit']],
                'arrays': {k: array_digest(data[k]) for k in ('y', 'groups', 'cube_index', 'flat_index')},
                'folds': [{'fold_index': f['fold_index'], 'train': array_digest(f['train_idx']),
                           'test': array_digest(f['test_idx'])} for f in folds]}
    control.signature = digest(identity)
    control.data = data
    control.meta = {'n_pixels': len(data['y']), 'n_images': len(data['cubes']), 'n_samples': len(np.unique(data['groups'])),
                    'classes': data['classes'], 'group_kind': data['group_kind'], 'protocol': protocol,
                    'threshold': threshold, 'total_folds': len(folds), 'class_support': support}
    control.units = {}
    control.fold_indices = {f['fold_index']: f['test_idx'] for f in folds}
    if control.parent:
        with connect_database(control.service.database) as db:
            rows = db.execute('SELECT unit,manifest FROM training_checkpoint WHERE job_id=?', (control.parent,)).fetchall()
        for unit, raw in rows:
            manifest = json.loads(raw)
            if manifest['signature'] != control.signature:
                raise ModelingError('CHECKPOINT_IDENTITY_MISMATCH', '原任务输入、分折或算法身份已变化，不能继续')
            verify(control.service, manifest, unit)
            control.units[unit] = manifest


def path_for(service, relative):
    path = PurePosixPath(relative)
    if path.is_absolute() or '..' in path.parts or '\\' in relative or ':' in relative:
        raise ModelingError('INVALID_CHECKPOINT_PATH', '检查点路径非法')
    base = storage.resolved_path(service.runs.paths.product_root/'models')
    target = storage.resolved_path(base.joinpath(*path.parts))
    if not target.is_relative_to(base):
        raise ModelingError('INVALID_CHECKPOINT_PATH', '检查点路径非法')
    return target


@storage.logical_errors()
def verify(service, manifest, unit=None):
    if not isinstance(manifest,dict) or manifest.get('schema') != 1:
        raise ModelingError('CHECKPOINT_FORMAT_UNSUPPORTED', '检查点格式不受支持，请重新训练')
    if not isinstance(manifest.get('unit'),str) or not re.fullmatch(r'final|fold-\d+-(selected|baseline)',manifest['unit']):
        raise ModelingError('CHECKPOINT_FORMAT_UNSUPPORTED', '检查点单元格式非法')
    if unit is not None and manifest['unit'] != unit:
        raise ModelingError('CHECKPOINT_IDENTITY_MISMATCH', '检查点单元与登记身份不一致')
    for file in manifest['files'].values():
        path = storage.io_path(path_for(service, file['path']))
        if not path.is_file() or service.file_hash(path) != file['sha256']:
            raise ModelingError('CHECKPOINT_HASH_MISMATCH', '检查点缺失或摘要不一致，请重新训练')


@storage.logical_errors()
def save(control, unit, pack, indices=None, probabilities=None):
    control.check()
    if not isinstance(unit, str) or not re.fullmatch(r'final|fold-\d+-(selected|baseline)', unit):
        raise ModelingError('CHECKPOINT_FORMAT_UNSUPPORTED', '检查点单元格式非法')
    service = control.service
    run_id = service.status(control.identifier)['run_id']
    base = service.runs.paths.product_root/'models'
    folder = base/run_id/'training-checkpoints'/control.identifier
    if not storage.resolved_path(folder).is_relative_to(storage.resolved_path(base)):
        raise ModelingError('INVALID_CHECKPOINT_PATH', '检查点路径非法')
    storage.mkdir(folder, parents=True, exist_ok=True)
    stem = unit+'-'+str(uuid4())
    files, created = {}, []
    manifest = {'schema': 1, 'source_job_id': control.identifier, 'unit': unit, 'signature': control.signature,
                'meta': control.meta, 'files': files}
    try:
        document = folder/(stem+'.json')
        with storage.atomic_output(document, kind='WRITE_BYTES', encoding='utf-8', exclusive=True) as stream:
            stream.write(encode(pack))
        created.append(document)
        files['model'] = {'path': document.relative_to(base).as_posix(),
                          'sha256': service.file_hash(storage.io_path(document))}
        if probabilities is not None:
            data = control.data
            observations = {k: data[k][indices] for k in ('y', 'groups', 'cube_index', 'flat_index')}
            observations['probabilities'] = probabilities
            observations['fold_index'] = np.full(len(indices), int(unit.split('-')[1]), np.int32)
            arrays = folder/(stem+'.npz')
            with storage.atomic_output(arrays, kind='WRITE_BYTES', exclusive=True) as stream:
                np.savez_compressed(stream, **observations)
            created.append(arrays)
            files['observations'] = {'path': arrays.relative_to(base).as_posix(),
                                     'sha256': service.file_hash(storage.io_path(arrays))}
        verify(service, manifest, unit)
        with connect_database(service.database) as db:
            db.execute('INSERT INTO training_checkpoint VALUES (?,?,?)', (control.identifier, unit, encode(manifest)))
            # connect_database projects workspace state after the SQLite commit.
            # A later notification failure cannot roll back this registration.
            db.commit()
            created.clear()
    except BaseException:
        for path in created:
            storage.discard_uncommitted(path)
        raise
    control.units[unit] = manifest
    # Finish committing a unit even if a cancellation arrived during its write.
    service.event(control.identifier, 'checkpoint', {'unit': unit})


def _artifact(service, manifest, name):
    return storage.io_path(path_for(service, manifest['files'][name]['path']))


@storage.logical_errors()
def reuse(control, unit):
    manifest = control.units.get(unit)
    if not manifest:
        return None
    control.check()
    verify(control.service, manifest, unit)
    model = json.loads(_artifact(control.service, manifest, 'model').read_text('utf-8'))
    arrays = None
    if 'observations' in manifest['files']:
        with np.load(_artifact(control.service, manifest, 'observations'), allow_pickle=False) as data:
            arrays = {k: data[k].copy() for k in data.files}
        index=int(unit.split('-')[1]);indices=control.fold_indices[index]
        if any(not np.array_equal(arrays[k],control.data[k][indices]) for k in ('y','groups','cube_index','flat_index')) or not np.all(arrays['fold_index']==index):
            raise ModelingError('CHECKPOINT_IDENTITY_MISMATCH', '检查点观测与实际分折不一致')
        probabilities=arrays['probabilities']
        if probabilities.shape!=(len(indices),len(control.data['classes'])) or not np.isfinite(probabilities).all() or np.any(probabilities<0) or np.any(probabilities>1) or not np.allclose(probabilities.sum(axis=1),1):
            raise ModelingError('INVALID_CHECKPOINT_PREDICTION', '检查点分类得分非法')
    if manifest['source_job_id'] != control.identifier:
        with connect_database(control.service.database) as db:
            db.execute('INSERT OR IGNORE INTO training_checkpoint VALUES (?,?,?)', (control.identifier, unit, encode(manifest)))
        control.service.event(control.identifier, 'reused', {'unit': unit})
    return model, arrays


@storage.logical_errors()
def partial(service, identifier, owner=None):
    receipt = service.status(identifier, owner=owner)
    with connect_database(service.database) as db:
        rows = db.execute("SELECT unit,manifest FROM training_checkpoint WHERE job_id=? AND unit LIKE 'fold-%-selected' ORDER BY unit", (identifier,)).fetchall()
    parts, meta = [], None
    for unit, raw in rows:
        manifest = json.loads(raw)
        verify(service, manifest, unit)
        meta = manifest['meta']
        with np.load(_artifact(service, manifest, 'observations'), allow_pickle=False) as data:
            parts.append({k: data[k].copy() for k in data.files})
    result = {'job_id': identifier, 'complete': False, 'status': receipt['status'], 'reason': '评价不完整，仅包含有效的已完成折',
              'total_folds': receipt['total_folds'], 'completed_folds': receipt['completed_folds'],
              'baseline_completed_folds': receipt.get('baseline_folds', []), 'baseline_required': receipt.get('band_selection') == 'ipls',
              'n_evaluated_pixels': 0, 'n_planned_pixels': meta['n_pixels'] if meta else receipt.get('total_pixels'),
              'classes': meta['classes'] if meta else [], 'populations': None}
    if parts:
        all_rows = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
        probabilities = all_rows['probabilities']
        result.update(summarize(all_rows['y'], probabilities.argmax(axis=1), all_rows['groups'], probabilities.max(axis=1),
                                all_rows['fold_index'], labels=list(range(len(meta['classes']))), threshold=meta['threshold']))
        result['n_evaluated_pixels'] = len(all_rows['y'])
        result['completed_folds'] = sorted(set(map(int, all_rows['fold_index'])))
        result['class_support'] = meta['class_support']
    return result
