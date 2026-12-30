"""Freeze a user-declared archive partition into managed experiment inputs."""
from hashlib import sha256 as hash_bytes
import json
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.storage import guard
from .csv_training import _ensure_idle, _save
from .inputs import sha256, source_path
from .mat_io import archive_groups, archive_labels, as_1d_vector, is_archive_path, load_archive_arrays, spectra_matrix, wavelengths_nm
from .service import save_arrays, write_json


def verify_snapshot(path, digest, manifest_digest, database=None):
    try:
        identifier = str(UUID(path.parent.name))
        content = path.with_name('manifest.json').read_bytes()
        if not manifest_digest or hash_bytes(content).hexdigest() != manifest_digest:
            raise ValueError()
        manifest = json.loads(content)
        if database is not None:
            with connect_database(database) as db:
                if manifest['project_id'] != projects.current(db):
                    raise ValueError()
        if (path.name in {'train.npz', 'test.npz'} and identifier == path.parent.name
                and identifier == manifest['split_id'] and (digest is None or digest == manifest['files'][path.name])):
            return identifier
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise DataError('ARCHIVE_SNAPSHOT_CHANGED', '光谱切分快照或清单已变化，或不属于当前项目，请重新切分。')


def _partition(y, groups, fraction, mode, seed):
    count = max(1, round(len(y) * fraction))
    if y.dtype.kind=='f' and groups is not None and mode=='random':
        from sklearn.model_selection import GroupShuffleSplit
        _,rows=next(GroupShuffleSplit(n_splits=1,test_size=fraction,random_state=seed).split(y,groups=groups))
        mask=np.zeros(len(y),bool)
        mask[rows]=True
    elif groups is None:
        rows = (np.arange(len(y) - count, len(y)) if mode == 'tail'
                else np.random.default_rng(seed).choice(len(y), count, replace=False))
        mask = np.zeros(len(y), dtype=bool)
        mask[rows] = True
    else:
        # In tail mode, an interleaved group's position is its last observation.
        by_group = {}
        for index, group in enumerate(groups):
            by_group.setdefault(group, []).append(index)
        order = sorted(by_group, key=lambda group: by_group[group][-1], reverse=True)
        if mode == 'random':
            order = np.random.default_rng(seed).permutation(order)
        mask = np.zeros(len(y), dtype=bool)
        selected = 0
        for group in order:
            rows = by_group[group]
            mask[rows] = True
            selected += len(rows)
            if selected >= count:
                break
    if not mask.any() or mask.all() or (y.dtype.kind!='f' and set(y[~mask]) != set(y)):
        raise ValueError('此切分无法保留全部训练类别并产生非空测试集，请调整比例、分组或切分方式。')
    return mask


def prepare(dialogue, owner, spec, *, check=None):
    _ensure_idle(dialogue, owner)
    previous = dialogue._read(owner)
    if not previous:
        raise DataError('EXPERIMENT_SOURCE_INVALID', '请先提供一个本地光谱文件。')

    options = spec.model_dump(exclude={'advice', 'source_ref'})
    try:
        path = source_path(dialogue._source(previous, spec.source_ref))
        if not is_archive_path(path):
            raise ValueError('切分输入须为单个 NPZ 或 MAT 文件。')
        # Apply the same external-input boundary used by formal training before reading.
        guard.for_database(dialogue.database).add_sources([path])
        digest = sha256(path, check)
        keys = [spec.spectra_key, spec.labels_key, spec.wavelengths_key]
        if spec.groups_key:
            keys.append(spec.groups_key)
        data = load_archive_arrays(path, keys, check=check)
        X = spectra_matrix(data[spec.spectra_key])
        axis = wavelengths_nm(data[spec.wavelengths_key], spec.wavelength_unit)
        raw = as_1d_vector(data[spec.labels_key], '标签')
        if spec.task_type=='regression':
            from .inputs import continuous
            classes={}
            y=continuous(raw)
        elif raw.dtype.kind in 'US':
            names = sorted(set(raw.astype(str)))
            if any(not name.strip() for name in names):
                raise ValueError('标签名称不可为空。')
            classes = dict(enumerate(names, 1))
        elif raw.dtype.kind in 'iu':
            classes = {int(label): f'类别 {label}' for label in np.unique(raw)}
        else:
            raise ValueError('标签须为整数编号或非空文本。')
        if classes:y = archive_labels(raw, classes)
        if (classes and len(classes) < 2) or X.shape != (len(y), len(axis)):
            raise ValueError('切分需要至少两个类别，且光谱行数与标签数、列数与波长数须一致。')
        groups = archive_groups(data[spec.groups_key], len(y)) if spec.groups_key else None
        test = _partition(y, groups, spec.test_fraction, spec.split_mode, spec.seed)
        if digest != sha256(path, check):
            raise ValueError('源文件在切分期间发生变化，请重新提供。')
        common = dict(kind='npz', spectra_key='X', labels_key='y', wavelengths_key='wavelengths_nm',
                      groups_key='groups' if groups is not None else None, wavelength_unit='nm',
                      input_stage=spec.input_stage, neighborhood=spec.neighborhood, evaluation_unit=spec.evaluation_unit)
    except DataError:
        raise
    except ValueError as error:
        raise DataError('EXPERIMENT_INPUT_INVALID', str(error),
                        reason_code=getattr(error, 'reason_code', 'archive_split_invalid')) from None
    except OSError:
        raise DataError('EXPERIMENT_INPUT_INVALID', '无法读取切分来源，请核对本地光谱文件。') from None

    identifier = str(uuid4())
    root = dialogue.service.paths.exports / 'archive-splits' / identifier
    sources = dict(previous['sources'])
    scope = '按所选分组字段切分，同组不跨训练与测试。' if groups is not None else '按行切分，无分组字段，实物独立性未知。'
    document = dict(name='光谱归档切分 ' + identifier[:8], preprocessing=[],
                    model=dict(n_components=1, scale=False, max_iter=1000),
                    classes=[dict(label=label, name=name) for label, name in classes.items()],
                    axis=dict(kind='saved_native', wavelengths=axis.tolist(), declared_unit='nm'),
                    wavelengths_nm=axis.tolist(), test_usage='development_regression',
                    notes=scope + f' 训练 {int((~test).sum())} 条，测试 {int(test.sum())} 条。')
    if not classes:
        document.update(task_type='regression',target_name=spec.target_name or spec.labels_key,target_unit=spec.target_unit)
        document['model']['kind']='plsr'
    from .split_detail import table_split
    strategy = ('按组' if groups is not None else '按行') + ('随机划分' if spec.split_mode == 'random' else '尾部划分')
    masks = {'train': ~test, 'test': test}
    document['split_preview'] = table_split(strategy, document['classes'],
        {key: (y[mask], None) for key, mask in masks.items()},
        seed=spec.seed if spec.split_mode == 'random' else None,
        numbers={key: np.flatnonzero(mask) + 1 for key, mask in masks.items()})
    fingerprints = {}
    with connect_database(dialogue.database) as db:
        project = projects.current(db)
    guard.mkdir(root, parents=True)
    try:
        for role, mask in (('train', ~test), ('test', test)):
            output = root / (role + '.npz')
            save_arrays(output, check=check, X=X[mask], y=y[mask], wavelengths_nm=axis,
                        **({'groups': groups[mask]} if groups is not None else {}))
            ref = 'S' + str(len(sources) + 1)
            sources[ref] = str(output.resolve())
            document[role] = dict(common, source_refs=[ref])
            fingerprints[output.name] = sha256(output, check)
        manifest = root/'manifest.json'
        write_json(manifest, dict(split_id=identifier, project_id=project, source_sha256=digest, parameters=options,
                                  group_basis='provided_field' if groups is not None else 'row_only', files=fingerprints))
        manifest_digest = sha256(manifest, check)
        for role in ('train', 'test'):
            document[role]['archive_split_manifest_sha256'] = manifest_digest
        if check:
            check()
        _save(dialogue, owner, previous, document, sources)
    except BaseException:
        guard.rmtree(root)
        raise
    return {'revision': (previous or {}).get('revision', 0) + 1,
            'draft_notice': '已生成训练和测试快照。' + document['notes'], 'draft_advice': spec.advice}
