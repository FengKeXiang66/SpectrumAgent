"""Freeze project CSV data as immutable inputs to the existing experiment engine."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256 as digest
import json
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.registry import display_names, safe_name
from spectrumagent.csv_store.store import CsvStore, training_table_reads
from spectrumagent.data import DataError
from spectrumagent.agent.workflow_rules import check_inputs, training_editable
from spectrumagent.storage import guard
from .class_order import class_key
from .inputs import file_snapshot, sha256
from .service import read_json, save_arrays, write_json


GROUP_NAMES = {'external': '按已绑定的防重复组分折，实物独立性未知', 'confirmed_sample': '按 CSV 样品编号列分组', 'source': '按来源保守分组，实物独立性未知',
               'batch': '按采集批次分组，实物独立性未知', 'row': '无分组字段，实物独立性未知'}
STUDY_OVERLAP = '当前测试行可能已参与此前的寻优，按开发复现核验报告。'


def wavelengths(axis, code='CSV_WAVELENGTH_REQUIRED'):
    unit = axis.wavelength_unit
    if axis.axis_kind == 'wavelength' and axis.wavelengths is not None and unit in ('nm', 'um', 'µm', 'μm'):
        waves = np.asarray(axis.wavelengths, dtype=float) * (1 if unit == 'nm' else 1000)
        if len(waves) >= 2 and np.isfinite(waves).all() and waves[0] > 0 and np.all(np.diff(waves) > 0):
            return waves
    raise DataError(code, '请使用已声明波长单位且至少有两个严格递增波段的 CSV；不会根据列名或位置猜测。')


def spectrum(doc, *, include_sampling=True):
    """Original numeric declarations, separate from the frozen nm axis and fitted pipeline."""
    processing = doc.processing
    steps = ([processing.b01] if processing.b01 else []) + processing.steps
    origin = {}
    # V3 tables store extraction at the root, managed snapshots under geometry.
    extraction = getattr(doc, 'geometry', doc).extraction
    if include_sampling and extraction:
        params = (dict(patch_size=extraction.window) if extraction.method == 'neighborhood_mean' else
                  extraction.params.model_dump(include={'patch_size','radius','step','n_clusters','representative'}))
        origin['sampling'] = dict(method=extraction.method, **params)
    return dict(doc.values.model_dump(include={'stage', 'quantity', 'unit', 'scale', 'offset'}), **origin,
                wavelength_unit=doc.axis.wavelength_unit, processing=[s.operation.canonical_id for s in steps],
                transform_fingerprint=processing.transform_fingerprint)


def sampling_label(values):
    spec = (values or {}).get('sampling') or {}
    method = spec.get('method')
    if method == 'patch_mean':
        return f"{spec['patch_size']}×{spec['patch_size']} 无重叠块均值"
    if method == 'neighborhood_mean':
        return f"{spec['patch_size']}×{spec['patch_size']} 邻域均值"
    if method == 'stride':
        return f"单像元，步长 {spec['step']}"
    if method == 'eroded_mean':
        return f"腐蚀后区域均值，半径 {spec['radius']}"
    if method == 'region_cluster':
        reducer = '均值' if spec['representative']=='mean' else '中位数'
        return f"区域聚类，K={spec['n_clusters']}，{reducer}"
    return {'region_mean':'区域均值','region_median':'区域中位数','region_center':'区域中心像元',
            'specified_pixels':'指定像元'}.get(method, '取谱方式未记录')


def spectrum_label(values):
    if not values:
        return '未记录，无法核实'
    labels = {'reflectance':'反射率', 'absorbance':'吸光度', 'dn':'DN', 'raw_dn':'原始 DN',
              'intensity':'光强', 'transformed':'变换值', 'preprocessed':'已预处理', 'unknown':'未记录'}
    parts = [labels.get(values['quantity'], values['quantity']), '阶段 ' + labels.get(values['stage'], values['stage']),
             '数值单位 ' + (values['unit'] or '未记录'), '源波长单位 ' + values['wavelength_unit']]
    if values['scale'] is not None:
        parts.append(f"缩放 {values['scale']:g}，偏移 {values['offset']:g}")
    if values['processing']:
        parts.append('已有处理 ' + ' → '.join(values['processing']))
    if values.get('sampling'):
        parts.append('来源取谱 ' + sampling_label(values))
    return ' · '.join(parts)


def spectrum_conflict(expected, actual):
    if not expected or not actual:
        return ''
    fields = {'quantity':'物理量', 'stage':'数值阶段', 'unit':'数值单位', 'scale':'缩放', 'offset':'偏移',
              'processing':'处理步骤', 'transform_fingerprint':'处理参数'}
    return '、'.join(label for key, label in fields.items() if expected[key] not in (None, 'unknown')
                    and actual[key] not in (None, 'unknown') and expected[key] != actual[key])


def training_spectra(document):
    train = document['train'].get('spectrum')
    if not train and not document.get('csv_selection'):
        return []
    lines = ['训练光谱 · ' + spectrum_label(train)]
    if (document.get('test') or {}).get('kind') == 'reserved':
        lines.append('测试光谱 · 已隔离，确认并拟合后评价')
    elif document.get('test'):
        testing = document['test'].get('spectrum')
        if testing != train or (document.get('csv_selection') or {}).get('test_table_id'):
            lines.append('测试光谱 · ' + spectrum_label(testing))
        if differences := spectrum_conflict(train, testing):
            lines.append(f'⚠ 训练表与测试表的{differences}不一致。未自动转换，请更换测试表。')
    return lines


def confirmed_samples(rows):
    return rows.sample_mapping_status == 'user_confirmed' and all(rows.sample_ids)


def _checked(store, table_id, *, filtered=False):
    data = store.read(table_id, cache=False)
    targets = data.metadata.targets
    if targets.kind=='regression' and (targets.missing_count or not np.isfinite(np.asarray(data.table.y,float)).all()):
        raise DataError('CSV_MISSING_TARGETS','连续目标缺失或非有限，请修正后再导入')
    missing, _ = check_inputs('training', 'csv', table=True, targets=targets.kind in ('classification','regression'))
    if missing:
        raise DataError('CSV_CLASSIFICATION_REQUIRED', '训练需要已声明的分类标签或连续目标。')
    if targets.missing_count or any(label is None for label in data.table.y):
        raise DataError('CSV_MISSING_LABELS', 'CSV 有缺失分类标签，请修正后重新导入。')
    if not filtered and not np.isfinite(data.X).all():
        raise DataError('CSV_NONFINITE', 'CSV 有 NaN 或无穷值，请修正后重新导入。')
    if data.X.dtype.kind in 'iu' and any(int(float(value)) != int(value) for value in data.X.flat):
        raise DataError('CSV_PRECISION', 'CSV 整数特征无法精确转换为模型输入，请核对数值尺度。')
    if data.metadata.fitting.scope != 'none' or data.metadata.processing.state != 'known':
        raise DataError('CSV_FITTING_SCOPE', '该表已有拟合或处理历史未知；请使用未进行全表拟合的源 CSV。')
    return data, wavelengths(data.metadata.axis)


def row_counts(rows):
    counts = dict(source_count=len(set(rows.source_ids)))
    if confirmed_samples(rows):
        counts['distinct_sample_ids'] = len(set(rows.sample_ids))
    if all(rows.batch_ids):
        counts['batch_count'] = len(set(rows.batch_ids))
    if all(rows.region_ids):
        counts['region_count'] = len(set(zip(rows.source_ids, rows.region_ids)))
    return counts


def _group_kind(rows):
    if confirmed_samples(rows):
        return 'confirmed_sample'
    if len(set(filter(None, rows.source_ids))) >= 2:
        return 'source'
    if len(set(filter(None, rows.batch_ids))) >= 2:
        return 'batch'
    return 'row'


def _groups(rows, kind):
    if kind in ('row', 'external'):
        return None
    field = {'confirmed_sample': 'sample_ids', 'source': 'source_ids', 'batch': 'batch_ids'}[kind]
    # Keep every row with unknown identity together. Never promote row IDs to sample IDs.
    return np.asarray(['known:'+value if value else 'unknown' for value in getattr(rows, field)])


def _identity(data):
    return {'table_id': data.record['id'], 'data_csv_sha256': data.record['sha256'],
            'metadata_sha256': data.record['metadata_sha256']}


def _selection(dialogue, data, kind, labels, groups):
    names = {}
    if kind == 'source':
        with connect_database(dialogue.database) as db:
            rows = db.execute('SELECT id,payload,raw FROM dataset_registry WHERE project_id=? ORDER BY rowid',
                              (projects.current(db),))
            names = display_names((identifier, json.loads(payload).get('name'), raw) for identifier,payload,raw in rows)
    rows = []
    if groups is not None:
        counts = {}
        for group, label in zip(groups.tolist(), labels):
            counts.setdefault(group, Counter())[label] += 1
        for number, (key, values) in enumerate(counts.items(), 1):
            actual = key.removeprefix('known:')
            name = ('未提供编号（合并核验）' if key == 'unknown' else
                    names.get(actual, f'来源组 {number}') if kind == 'source' else safe_name(actual))
            rows.append(dict(number=number, id=key, name=name, counts=dict(values)))
    return dict(table_id=data.record['id'], table_name=safe_name(data.record['name']), group_kind=kind,
                total_rows=len(labels), class_counts=dict(Counter(labels)), groups=rows)


def group_guide(document):
    """Display only already-visible class counts of intact, single-class groups before binding a holdout."""
    selection = document.get('csv_selection') or {}
    groups = selection.get('groups') or []
    kind = selection.get('group_kind')
    if (not 2 <= len(groups) <= 1000 or kind not in ('source', 'confirmed_sample', 'batch')
            or document.get('test') or document.get('test_usage') == 'none'
            or document.get('task_type') == 'regression' or selection.get('test_partition_sha256')
            or selection.get('test_table_id') or document.get('train', {}).get('kind') != 'managed_v1'
            or selection.get('split_group_counts', {}).get('train') != len(groups)):
        return None
    # Merged identities, mixed classes and incomplete summaries need the full split solver.
    items, totals = [], Counter()
    for number, group in enumerate(groups, 1):
        if number != group['number'] or len(group['counts']) != 1:
            return None
        label, rows = next(iter(group['counts'].items()))
        if not label or rows <= 0:
            return None
        items.append(dict(number=number, label=label, rows=rows))
        totals[label] += rows
    if len(totals) < 2 or totals != selection.get('class_counts') or sum(totals.values()) != selection['total_rows']:
        return None
    values = document['train'].get('spectrum') or {}
    return dict(table_id=selection['table_id'], kind=kind, items=items,
                exploratory='unknown' in (values.get('quantity'), values.get('stage')))


def matches_group_split(record, action):
    if not record.get('active') or record.get('revision') != action['revision']:
        return False
    guide = group_guide(record.get('document') or {})
    if not guide or guide['table_id'] != action['table_id']:
        return False
    test = set(action['test_numbers'])
    groups = guide['items']
    # Both sides must retain every class for this guided comparison.
    return (test < {g['number'] for g in groups}
            and {g['label'] for g in groups if g['number'] in test}
            == {g['label'] for g in groups if g['number'] not in test})


def _archive_spec(ref, kind, spectrum=None):
    size = ((spectrum or {}).get('sampling') or {}).get('patch_size', 1)
    return dict(kind='npz', source_refs=[ref], spectra_key='X', labels_key='y', wavelengths_key='wavelengths_nm',
                groups_key='groups' if kind != 'row' else None, csv_group_kind=kind,
                input_stage='neighborhood_mean' if size > 1 else 'spectra',
                neighborhood=size, evaluation_unit='spectrum', **({'spectrum': spectrum} if spectrum else {}))


def _split_strategy(manifest, classes):
    if manifest.get('test_numbers'):
        return 'specified_groups'
    if manifest.get('test_tail_per_class'):
        return 'class_tail'
    return 'stratified' if classes else 'random'


def reviewed_split_method(selection):
    # The reservation proof keeps 'same_table' even when the review knows how rows were chosen.
    method = selection.get('split_method')
    if method == 'same_table':
        return selection.get('split_strategy') or method
    return method


def _freeze(dialogue, document, axis, splits, manifest):
    root = dialogue.service.paths.exports/'csv-training'/str(uuid4())
    guard.mkdir(root, parents=True)
    sources, fingerprints = {}, {}
    for role, (X, y, groups) in splits.items():
        path = root/(role+'.npz')
        save_arrays(path, X=X, y=y, wavelengths_nm=axis, **({'groups': groups} if groups is not None else {}))
        ref = 'S'+str(len(sources)+1)
        source = manifest.get('test_source', manifest) if role == 'test' else manifest
        kind = document['csv_selection']['group_kind'] if groups is not None else 'row'
        document[role] = _archive_spec(ref, kind, source.get('spectrum'))
        sources[ref] = str(path.resolve())
        fingerprints[role] = dict(ref=ref, sha256=sha256(path), snapshot=file_snapshot(path))
    document['axis'] = dict(kind='saved_native', wavelengths=axis.tolist(), declared_unit='nm')
    document['wavelengths_nm'] = axis.tolist()
    document['csv_selection']['split_counts'] = {role: len(values[1]) for role, values in splits.items()}
    selection = document['csv_selection']
    selection['split_group_counts'] = {role: len(set(groups.tolist()))
                                       for role, (_, _, groups) in splits.items() if groups is not None}
    if manifest.get('test_table_id'):
        selection['split_method'] = 'external_table'
    elif 'test' in splits:
        selection['split_method'] = _split_strategy(manifest, document['classes'])
    else:
        selection['split_method'] = 'train_only'
    with connect_database(dialogue.database) as db:
        project = projects.current(db)
    write_json(root/'manifest.json', {**manifest, 'project_id': project, 'wavelengths_nm': axis.tolist(),
                                     'axis_operations': document['csv_selection'].get('axis_operations', []),
                                     'classes': document['classes'], 'files': fingerprints})
    document['csv_snapshot'] = dict(directory=root.name, files=fingerprints, sha256=sha256(root/'manifest.json'))
    from .sources import csv_snapshot
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        projects.require_project(db, project)
        if projects.current(db) != project:
            raise projects.denied()
        csv_snapshot(db, root.name, manifest, fingerprints, selection)
    return sources


def _axis_rule(axis, rule):
    start, stop = rule['start_nm'], rule['stop_nm']
    if rule['kind'] == 'crop':
        columns = (axis >= start-1e-9) & (axis <= stop+1e-9)
        if np.count_nonzero(columns) < 2:
            raise DataError('CSV_WAVELENGTH_MISMATCH', '裁剪范围内至少需要两个已有物理波段。',
                            reason_code='csv_crop_insufficient_bands')
        return axis[columns], columns

    step, method = rule['step_nm'], rule['method']
    if not np.isfinite([start, stop, step]).all() or not start < stop or step <= 0 or method not in ('linear', 'spline'):
        raise DataError('CSV_WAVELENGTH_MISMATCH', '重采样须提供递增的波长范围、正数步长以及 linear 或 spline 方法。',
                        reason_code='csv_resample_parameters')
    if start < axis[0]-1e-9 or stop > axis[-1]+1e-9:
        raise DataError('CSV_WAVELENGTH_MISMATCH', f'重采样范围须在现有 {axis[0]:g}–{axis[-1]:g} nm 以内，禁止外推。',
                        reason_code='no_extrapolation')
    start, stop = max(start, axis[0]), min(stop, axis[-1])
    intervals = (stop-start)/step
    if not 0 < intervals < 10_000:
        raise DataError('CSV_WAVELENGTH_MISMATCH', '重采样网格须包含 2 至 10000 个波段。', reason_code='csv_resample_grid')
    count = int(round(intervals)) if abs(intervals-round(intervals)) < 1e-9 else int(intervals)
    if not 1 <= count <= 9999:
        raise DataError('CSV_WAVELENGTH_MISMATCH', '重采样网格须包含 2 至 10000 个波段。', reason_code='csv_resample_grid')
    target = start + np.arange(count+1)*step
    if target[-1] > stop:
        target[-1] = stop  # Snap floating-point endpoint noise without extrapolating.
    from .schema import grid_hint
    if np.any(np.diff(target) <= 0) or grid_hint(target):
        raise DataError('CSV_WAVELENGTH_MISMATCH', '该步长无法生成有效的等距波长网格，请调整步长。', reason_code='csv_resample_grid')
    return target, None


def _requested_steps(document, patch):
    from .conversation import edit_preprocessing
    changes = patch.get('preprocessing_edits') or []
    return edit_preprocessing(document, changes) if changes else patch.get('preprocessing', document.get('preprocessing')) or []


def check_native_pipeline(document, patch):
    """An agent edit must not silently drop an SG step and renumber the rest."""
    from .schema import grid_hint
    for step in _requested_steps(document, patch):
        if step['op'] == 'band_aggregate':
            break
        if step['op'] == 'savgol' and grid_hint(document['wavelengths_nm']):
            missing = [label for key, label in [('window', '窗口'), ('polyorder', '多项式阶数')]
                       if step.get(key) is None]
            raise DataError('TOOL_ARGS_INVALID', '当前波长轴非等距，请补充' +
                            '、'.join(['网格间隔（nm）', *missing]) + '。补齐后可在现有波长范围一起设置网格和全部预处理步骤。',
                            reason_code='native_axis_nonuniform')


def grid_method(document, grid):
    operations = document['csv_selection'].get('axis_operations', [])
    return grid.get('method') or next((op['method'] for op in reversed(operations) if op['kind'] == 'resample'), 'linear')


def _axis_source(document, rule):
    """A wider edit needs the frozen inputs, not a cropped subset or extrapolation."""
    snapshot = document.get('csv_snapshot', {})
    axis = document['wavelengths_nm']
    if rule['start_nm'] < axis[0] or rule['stop_nm'] > axis[-1]:
        key = 'before_crop' if rule['kind'] == 'crop' else 'original'
        if source := snapshot.get(key):
            return np.asarray(source['waves']), source['snapshot']
    return np.asarray(axis), snapshot


def snapshot_sources(dialogue, document, snapshot):
    """Rebind only a pinned local snapshot of the same table and partition."""
    root = dialogue.service.paths.exports/'csv-training'/str(UUID(snapshot['directory']))
    paths = {item['ref']: str((root/(role+'.npz')).resolve())
             for role, item in snapshot['files'].items() if role in ('train', 'test')}
    manifest = _read_manifest(dict(document, csv_snapshot=snapshot), paths, verify_contents=True)
    with connect_database(dialogue.database) as db:
        projects.require_project(db, manifest['project_id'])
        if projects.current(db) != manifest['project_id']:
            raise projects.denied()
    selection = document['csv_selection']
    if any(manifest.get(key) != selection.get(key) for key in ('table_id', 'test_table_id')):
        raise DataError('CSV_SNAPSHOT_CHANGED', '训练表或测试表不一致。')
    return paths, manifest


def preview_grid_pipeline(document, patch):
    """Validate a combined proposal on metadata alone, before freezing new CSV inputs."""
    from pydantic import ValidationError
    from .conversation import step_output_axis
    from .schema import SG

    rule = dict(patch['axis'], kind='resample')
    rule['method'] = grid_method(document, rule)
    target, _ = _axis_rule(_axis_source(document, rule)[0], rule)
    axis = target
    for step in _requested_steps(document, patch):
        if step['op'] == 'savgol':
            if axis is None or len(axis) < 2:
                raise DataError('TOOL_ARGS_INVALID', 'SG 需要位于物理波长轴上，请检查步骤顺序。',
                                reason_code='sg_physical_axis_required')
            delta = step.get('delta_nm')
            try:
                sg = SG.model_validate(dict(step, delta_nm=float(axis[1]-axis[0]) if delta is None else delta))
                sg.check_axis(axis)
            except ValidationError as exc:
                raise DataError('TOOL_ARGS_INVALID', '请核对 SG 参数。窗口须为正奇数，导数阶数 ≤ 多项式阶数 < 窗口。',
                                reason_code='sg_invalid_window') from exc
            except ValueError as exc:
                raise DataError('TOOL_ARGS_INVALID', str(exc), reason_code=getattr(exc, 'reason_code', None)) from exc
        axis = step_output_axis(axis, step)
    return target.tolist(), rule


def _apply_rule(X, axis, target, columns, rule):
    if columns is not None:
        return X[:, columns]
    from spectrumagent.preprocess.operators.resample import resample
    result, _ = resample(X, {'source': axis, 'target': target, 'method': rule['method']})
    if not np.isfinite(result).all():
        raise DataError('CSV_WAVELENGTH_MISMATCH', '重采样产生了非有限值，请检查光谱或改用线性插值。', reason_code='csv_resample_nonfinite')
    return result


def _axis_replay(axis, expected, rules):
    if not rules:
        # Older snapshots only saved the resulting subset axis.
        columns = np.isin(axis, expected)
        if not np.array_equal(axis[columns], expected):
            raise DataError('CSV_WAVELENGTH_MISMATCH', '当前裁剪波长与项目 CSV 的原始波段不一致。',
                            reason_code='csv_crop_axis_mismatch')
        return [(axis, expected, columns, {})]
    operations = []
    for rule in rules:
        target, columns = _axis_rule(axis, rule)
        operations.append((axis, target, columns, rule))
        axis = target
    if not np.array_equal(axis, expected):
        raise DataError('CSV_SNAPSHOT_CHANGED', '波长处理规则与已冻结的波长轴不一致，请重新选表。')
    return operations


def _replay_spectra(X, operations):
    for axis, target, columns, rule in operations:
        X = _apply_rule(X, axis, target, columns, rule)
    return X


def _read_manifest(document, sources, *, training_only=False, verify_contents=False):
    from .managed import marked, require
    require(not marked(document))
    snapshot = document['csv_snapshot']
    roles = ('train',) if training_only else tuple(snapshot['files'])
    train = Path(sources[snapshot['files']['train']['ref']])
    path = train.with_name('manifest.json')
    try:
        if sha256(path) != snapshot['sha256']:
            raise ValueError
        manifest = read_json(path)
        for role in roles:
            source_info = manifest.get('test_source', manifest) if role == 'test' else manifest
            if document[role].get('spectrum') != source_info.get('spectrum'):
                raise ValueError
            info = snapshot['files'][role]
            source = Path(sources[info['ref']])
            if source.parent != train.parent or info != manifest['files'][role] or file_snapshot(source) != info['snapshot']:
                raise ValueError
            if verify_contents and sha256(source) != info['sha256']:
                raise ValueError
    except (OSError, KeyError, ValueError, DataError):
        raise DataError('CSV_SNAPSHOT_CHANGED', '训练用 CSV 冻结快照发生变化，请从项目 CSV 重新建立方案。') from None
    return manifest


def verify_snapshot(document, sources, *, training_only=False):
    if document.get('csv_snapshot'):
        _read_manifest(document, sources, training_only=training_only)


def verified_output(path, digest, database):
    """Managed snapshots must match their creating project and immutable file entry."""
    try:
        identifier = str(UUID(path.parent.name))
        manifest = read_json(path.with_name('manifest.json'))
        with connect_database(database) as db:
            project = projects.current(db)
        if (identifier == path.parent.name and path.name in ('train.npz','test.npz')
                and project == manifest['project_id'] and manifest['files'][path.stem]['sha256'] == digest):
            return identifier
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise DataError('CSV_SNAPSHOT_CHANGED', 'CSV 训练快照内容或所属项目不一致，请重新选择项目表。')


def _ensure_idle(dialogue, owner):
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
        raise DataError('EXPERIMENT_BUSY', '训练或寻优正在运行，请等待结束后再修改方案。')


def _save(dialogue, owner, previous, document, sources, *, base_experiment_id=None, verify=None, request_id=None, pending=None):
    _ensure_idle(dialogue, owner)
    store = CsvStore(dialogue.service.paths) if document.get('csv_selection') else None
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN IMMEDIATE')
        if verify:
            verify(db)
        dialogue._check_training_change(db, owner)
        current = dialogue._read(owner, db)
        if current != previous:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请查看最新方案再操作。')
        if document.get('csv_selection'):
            from .csv_usage import guard_parent
            selection = document['csv_selection']
            for table in (selection['table_id'], selection.get('test_table_id')):
                if table:
                    guard_parent(db, store, table)
        if pending:
            from .managed import register
            if pending.get('saved'):
                from .saved_spectra import recheck
                recheck(db, dialogue.service.paths, pending)
            register(db, owner, (previous or {}).get('revision', 0)+1, request_id, document, pending)
        from .csv_usage import check_experiment
        check_experiment(db, dialogue, dict(document=document, sources=sources))
        db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)', (owner,))
        db.execute("UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=revision+1,active=1,"
                   "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,run_status='idle',experiment_id=NULL,"
                   "previous_document_json=?,base_experiment_id=? WHERE session_id=?",
                   (json.dumps(document, ensure_ascii=False), json.dumps(sources, ensure_ascii=False),
                    json.dumps(previous['document'], ensure_ascii=False) if previous and not pending else None,
                    base_experiment_id, owner))
        invalidated = dialogue.study.discard_preview(db, owner)
        dialogue.clear_confirmation(db, owner, ('experiment', 'study'))
        if request_id:
            # Record the committed draft even if streaming stops before the tool receipt.
            db.execute("""UPDATE agent_request_progress SET phase='draft', revision=(
                SELECT revision FROM experiment_dialogue WHERE session_id=?)
                WHERE session_id=? AND request_id=?""", (owner, owner, request_id))
    return invalidated


def _encode(data, classes):
    if not classes:
        if any(isinstance(v, int) and int(float(v)) != v for v in data.table.y):
            raise DataError('CSV_PRECISION', '连续目标无法无损转换到计算精度。')
        return np.asarray(data.table.y,dtype=np.float64)
    ids = {entry['name']: entry['label'] for entry in classes}
    try:
        return np.asarray([ids[str(label)] for label in data.table.y], dtype=np.int64)
    except KeyError:
        raise DataError('CSV_TEST_CLASSES', '测试表包含训练表没有的类别。') from None


def _mark_study_overlap(dialogue, document, *, test_table_id=None, partition=None):
    selection = document['csv_selection']
    selection.pop('holdout_study_overlap', None)
    selection['test_partition_sha256'] = partition
    selection['test_table_id'] = test_table_id
    if not test_table_id:
        selection.pop('test_table_name', None)
    if test_table_id:
        selection.pop('test_mask_hex', None)
    from . import csv_usage
    with connect_database(dialogue.database) as db:
        if csv_usage.exposed(db, lambda: csv_usage.test_scope(CsvStore(dialogue.service.paths), document, test_table_id)):
            document['test_usage'] = 'development_regression'
            document['notes'] += ' ' + csv_usage.USED + ' 本次仅作开发复现。'
    for status_path in dialogue.study.root.glob('*/status.json'):
        try:
            folder = dialogue.study.folder(status_path.parent.name)
            state = read_json(folder/'status.json')
            if state['status'] != 'succeeded':
                continue
            plan = folder/'plan.json'
            if state.get('plan_sha256') and sha256(plan) != state['plan_sha256']:
                continue
            prior = read_json(plan)['snapshot']['document'].get('csv_selection')
            if not prior:
                continue
            if (test_table_id and prior['table_id'] == test_table_id or
                    not test_table_id and prior['table_id'] == selection['table_id'] and
                    partition != prior.get('test_partition_sha256')):
                selection['holdout_study_overlap'] = True
                document['test_usage'] = 'development_regression'
                document['notes'] += ' '+STUDY_OVERLAP
                return
        except (DataError, OSError, ValueError, KeyError, TypeError):
            continue


def _test_data(train, train_axis, test, test_axis, classes, kind, train_groups):
    if train.metadata.targets.kind!=test.metadata.targets.kind or train.metadata.targets.unit!=test.metadata.targets.unit:
        raise DataError('EXPERIMENT_CONFIG_INVALID','训练和测试任务或目标单位不一致', reason_code='train_test_task_mismatch')
    if train.record['sha256'] == test.record['sha256']:
        raise DataError('CSV_SPLIT_OVERLAP', '训练与测试表的数据内容一致，请选择另一张表。', reason_code='csv_overlap_identical')
    if train_axis.shape != test_axis.shape or not np.allclose(train_axis, test_axis, rtol=0, atol=1e-6):
        raise DataError('CSV_WAVELENGTH_MISMATCH', '两张表的波长轴须逐项一致。', reason_code='csv_dual_table_axis_mismatch')
    train_rows, test_rows = train.metadata.rows, test.metadata.rows
    if set(train_rows.row_ids) & set(test_rows.row_ids):
        raise DataError('CSV_SPLIT_OVERLAP', '两张表包含相同的观测编号，请核对来源。', reason_code='csv_overlap_observations')
    if train_rows.sample_mapping_status == test_rows.sample_mapping_status == 'user_confirmed' and (
            set(filter(None, train_rows.sample_ids)) & set(filter(None, test_rows.sample_ids))):
        raise DataError('CSV_SPLIT_OVERLAP', '两张表包含相同的已确认实物编号。', reason_code='csv_overlap_samples')
    test_groups = None if kind == 'confirmed_sample' and not confirmed_samples(test_rows) else _groups(test_rows, kind)
    if train_groups is not None and test_groups is not None and np.intersect1d(train_groups, test_groups).size:
        raise DataError('CSV_SPLIT_OVERLAP', '两张表的当前分组有交叉，请核对实物、来源或批次。', reason_code='csv_overlap_groups')
    return test.X, _encode(test, classes), test_groups


def _managed_freeze(store, data, document, saved=None):
    from spectrumagent.sample_set import Identity, from_v3
    from . import managed, csv_usage
    selection = document['csv_selection']
    identity = Identity(project_id=data.metadata.identity.project_id, asset_id=data.record['id'],
                        snapshot_id=data.metadata.identity.snapshot_id)
    with connect_database(store.database) as db:
        csv_usage.guard_parent(db, store, data.record['id'])
    parent, proof = saved if saved else (from_v3(store, data.record['id'], identity=identity), None)
    managed.require(parent.metadata.origin.metadata_sha256 == data.record['metadata_sha256']
                    and parent.metadata.origin.csv_sha256 == data.record['sha256'])
    mask = csv_usage.partition(document, data.metadata)
    managed.require((mask is not None) == bool(selection.get('test_partition_sha256')))
    selected = mask
    if saved and mask is not None:
        selected = mask[proof['positions']]
    if selected is not None:
        _, groups = managed.groups_for(parent)
        if groups:
            keys = np.asarray(groups)
            managed.require(not set(keys[selected]).intersection(keys[~selected]))
    # Scope pins for local preprocessing previews. Lack of bounded proof disables only that preview.
    scope = None
    try:
        metadata = csv_usage.metadata(store, data.record['id'])
        split = selection.get('test_partition_sha256')
        scope = dict(train=csv_usage.scope(metadata, None if mask is None else ~mask, side='train', split=split),
                     reserved=csv_usage.scope(metadata, mask, side='test', split=split) if mask is not None else None)
    except DataError:
        if mask is not None:
            raise
    with connect_database(store.database) as db:
        csv_usage.guard_parent(db, store, data.record['id'])
    if proof:
        from .saved_spectra import restrict
        proof = restrict(proof, scope, mask, data.metadata)
    if external := selection.get('test_table_id'):
        # Pin declarations and source digests only. No test matrix or target
        # values are opened during development, including across draft edits.
        managed.require(scope and not proof and mask is None)
        with connect_database(store.database) as db:
            csv_usage.guard_parent(db, store, external)
        meta = csv_usage.metadata(store, external)
        record, doc = meta[:2]
        # Diagnose an identical table from its registered digest, without reading test spectra.
        if record['sha256'] == data.record['sha256']:
            raise DataError('CSV_SPLIT_OVERLAP', '训练与测试表的数据内容一致，请选择另一张表。',
                            reason_code='csv_overlap_identical')
        held = csv_usage.scope(meta, side='test')
        if csv_usage.overlaps(scope['train'], held) or set(doc.rows.row_ids) & set(data.metadata.rows.row_ids):
            raise DataError('CSV_SPLIT_OVERLAP', '训练表与外测表的来源、分组或观测有交叉。', reason_code='csv_overlap_groups')
        if doc.targets.missing_count or doc.targets.kind != data.metadata.targets.kind or doc.targets.unit != data.metadata.targets.unit:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '训练表与外测表的任务或目标单位不一致，或外测表存在缺失标签。',
                            reason_code='train_test_task_mismatch')
        managed.check_values(doc)
        expected, actual = spectrum(data.metadata), spectrum(doc)
        if spectrum_conflict(expected, actual) or any(expected.get(k) != actual.get(k)
                                                      for k in ('quantity', 'stage', 'sampling')):
            raise DataError('INFERENCE_STAGE_MISMATCH',
                            f'训练表（{spectrum_label(expected)}）与外测表（{spectrum_label(actual)}）不一致，请更换测试表。',
                            reason_code='csv_test_spectrum_mismatch')
        from spectrumagent.sample_set.samples import wavelengths as canonical_nm
        if not np.array_equal(parent.wavelengths_nm, canonical_nm(doc.axis)):
            raise DataError('CSV_WAVELENGTH_MISMATCH', '两张表的波长轴须逐项一致。', reason_code='csv_dual_table_axis_mismatch')
        scope['reserved'] = held
    pending = managed.prepare(store.paths, parent, document, saved=proof,
                              indices=np.flatnonzero(~selected) if selected is not None else None, scope=scope)
    # Keep the verified group totals on the archive edge. No test spectra or
    # class information are needed for the subsequent prediction handoff.
    if selected is not None and groups:
        selection['split_group_counts']['test'] = len(set(keys[selected]))
    if external:
        if (kind := _group_kind(doc.rows)) == selection['group_kind'] and kind != 'row':
            selection['split_group_counts']['test'] = len(set(_groups(doc.rows, kind)))
        pending['external'] = dict(identity=doc.identity.model_dump(), csv_sha256=record['sha256'],
                                   metadata_sha256=record['metadata_sha256'], evidence_sha256=record['evidence_sha256'])
        document['test'] = dict(kind='reserved')
        selection.update(split_method='external_table', test_table_name='项目外测表')
        selection['split_counts']['test'] = held['size']
    return pending


@training_table_reads()
def prepare_from_csv(dialogue, paths, owner, table_id, *, test_table_id=None, test_fraction=None, seed=42, comparison=None, verify=None, request_id=None, new_owner=None, _saved=None, preset=None):
    """Validate and freeze the requested partition before publishing a single revision."""
    if test_fraction is not None and (test_table_id is not None or not 0 < test_fraction < 1):
        raise DataError('INVALID_SPLIT', '测试比例应在 0 与 1 之间，且不能同时指定独立测试表。', reason_code='invalid_fraction')
    _ensure_idle(dialogue, owner)
    previous = dialogue._read(owner)
    store = CsvStore(paths)
    from .managed import check_request
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        check_request(db, owner, request_id)
        from .csv_usage import guard_parent
        guard_parent(db, store, table_id)
        if test_table_id:
            guard_parent(db, store, test_table_id)
    data, axis = _checked(store, table_id, filtered=True) if _saved else _checked(store, table_id)
    labels = [str(label) for label in data.table.y]
    classes = [dict(label=index, name=name) for index, name in enumerate(sorted(set(labels), key=class_key), 1)]
    if data.metadata.targets.kind=='regression':
        labels=['观测']*len(labels)
        classes=[]
    elif len(classes) < 2:
        raise DataError('INSUFFICIENT_CLASSES', '分类训练至少需要两种标签。')
    kind = _group_kind(data.metadata.rows)
    groups = _groups(data.metadata.rows, kind)
    if _saved:
        components = {m['cube_id']:m['component'] for m in _saved[1]['members']}
        groups = np.asarray([components[s] for s in data.metadata.rows.source_ids])
        kind = 'source'
    selection = _selection(dialogue, data, kind, labels, groups)
    selection['table_name'] = '项目训练表'
    document = dict(name='项目训练表 PLS-DA', csv_selection=selection, classes=classes,
                    preprocessing=[], model=dict(n_components=1, scale=False, max_iter=1000),
                    additional_metrics=['kappa'], test_usage='independent_test', notes=GROUP_NAMES[kind]+'。')
    if not classes:
        document.update(name='项目训练表 PLSR', task_type='regression', target_name='y',
                        target_unit=data.metadata.targets.unit,additional_metrics=[])
        document['model']['kind']='plsr'
    if preset:
        from .sampling_preset import configure
        if comparison or (previous or {}).get('document'):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '已有训练方案，请在新对话中选择预处理。')
        configure(document, preset)
    if comparison:
        if not classes:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '分类候选不能用于回归表。', reason_code='task_model_mismatch')
        comparison.apply(document)
        from .conversation import sync_default_model_name
        sync_default_model_name(document)
    manifest = {**_identity(data), 'group_kind': kind, 'spectrum': spectrum(data.metadata)}
    if test_table_id:
        _mark_study_overlap(dialogue, document, test_table_id=test_table_id)
    if test_fraction is not None:
        _partition_table(dialogue, document, manifest, data.X, _encode(data, classes), groups,
                         test_fraction=test_fraction, seed=seed, development=True)
    pending = _managed_freeze(store, data, document, _saved)
    sources = {}
    if comparison:
        axis = np.asarray(document['wavelengths_nm'])
        from .schema import grid_hint
        if any(op in ('sg1', 'sg2') for op in comparison.preprocessing) and grid_hint(axis):
            # Keep the original table and native snapshot. All candidates use
            # the same physical grid, without learning from either partition.
            step = float((axis[-1] - axis[0]) / (len(axis) - 1))
            target, _ = _axis_rule(axis, rule := dict(kind='resample', start_nm=float(axis[0]),
                                                       stop_nm=float(axis[-1]), step_nm=step, method='linear'))
            selection['axis_operations'] = [rule]
            document['axis']['wavelengths'] = document['wavelengths_nm'] = target.tolist()
        dialogue._fill_sg_delta(document, dict(document=document, sources=sources))
    if new_owner:
        # Resolve a fresh destination only after the table and split pass validation.
        owner, previous = new_owner(), None
    _save(dialogue, owner, previous, document, sources, verify=verify, request_id=request_id, pending=pending)
    return (previous or {}).get('revision', 0) + 1


def _split_mask(selection, y, groups, numbers, fraction, seed, tail=None, *, development=False):
    if tail is not None:
        if groups is not None or y.dtype.kind == 'f':
            raise DataError('INVALID_SPLIT', '按类别末尾留出仅适用于无分组字段的分类项目表。', reason_code='csv_tail_requires_ungrouped')
        mask = np.zeros(len(y), dtype=bool)
        for label in np.unique(y):
            rows = np.flatnonzero(y == label)
            if len(rows) <= tail:
                raise DataError('INVALID_SPLIT', '按类别末尾留出时每类至少保留一条训练观测，请减小末尾行数。',
                                reason_code='csv_tail_exceeds_class_size')
            mask[rows[-tail:]] = True
    elif numbers is not None:
        by_number = {row['number']: row['id'] for row in selection['groups']}
        if not numbers or not set(numbers) < set(by_number):
            raise DataError('INVALID_SPLIT', '请从编号清单选择部分分组作为测试，其余分组用于训练。',
                            reason_code='csv_split_select_partial_groups')
        mask = np.isin(groups, [by_number[number] for number in numbers])
        if development:
            # A fixed group assignment cannot depend on which labels occur only on the other side.
            # projection() enforces the training vocabulary after the role has been fixed.
            return mask
    elif y.dtype.kind=='f':
        from .archive_split import _partition
        return _partition(y,groups,fraction,'random',seed)
    elif groups is not None:
        from .group_split import physical_test
        # Aggregate by class and group before calling the shared stratified group solver.
        grouped = {}
        for group, label in zip(groups.tolist(), y.tolist()):
            grouped.setdefault(group, Counter())[label] += 1
        if min(sum(int(label in counts) for counts in grouped.values()) for label in np.unique(y)) < 2:
            raise DataError('INVALID_SPLIT', '按比例划分要求每个类别至少出现在两个分组中。', reason_code='group_fraction_needs_two_groups')
        try:
            chosen = physical_test(grouped, np.unique(y), fraction, seed, aggregated=True)
        except ValueError as error:
            raise DataError('INVALID_SPLIT', str(error), reason_code='split_class_coverage_missing') from None
        mask = np.isin(groups, list(chosen))
    else:
        # Stratify within each class and reserve at least one row on each side.
        rng = np.random.default_rng(seed)
        mask = np.zeros(len(y), dtype=bool)
        for label in np.unique(y):
            rows = rng.permutation(np.flatnonzero(y == label))
            if len(rows) < 2:
                raise DataError('INVALID_SPLIT', '按行分层划分要求每类至少有两条观测。', reason_code='row_stratify_needs_two_rows')
            mask[rows[:max(1, min(len(rows)-1, round(len(rows)*fraction)))]] = True
    if y.dtype.kind=="f" and mask.any() and not mask.all():return mask
    if not mask.any() or set(y[~mask]) != set(y) or (numbers is None and set(y[mask]) != set(y)):
        raise DataError('INVALID_SPLIT', '该划分无法覆盖所需类别，请调整测试组或补充数据。', reason_code='split_class_coverage_missing')
    return mask


def _partition_table(dialogue, document, manifest, X, y, groups, *, test_numbers=None, test_fraction=None,
                     seed=42, test_tail_per_class=None, development=False):
    """Apply the same partition, usage checks and receipt to new and existing drafts."""
    from .split_detail import table_split
    selection, classes = document['csv_selection'], document['classes']
    kind = selection['group_kind']
    mask = _split_mask(selection, y, groups, test_numbers, test_fraction, seed, test_tail_per_class,
                       development=development)
    splits = {role: (X[rows], y[rows], groups[rows] if groups is not None else None)
              for role, rows in (('train', ~mask), ('test', mask))}
    manifest.update(test_numbers=test_numbers, test_fraction=test_fraction, seed=seed,
                    test_tail_per_class=test_tail_per_class)
    strategy = GROUP_NAMES[kind]
    if kind == 'row':
        strategy = (f'按各类别原表末尾留出 {test_tail_per_class} 行（非随机）'
                    if test_tail_per_class is not None else ('按行分层划分' if classes else '按行随机划分'))
        document['notes'] = strategy + '，实物独立性未知。'
    selection['test_mask_hex'] = np.packbits(mask).tobytes().hex()
    _mark_study_overlap(dialogue, document, partition=digest(mask.tobytes()).hexdigest())
    if development:
        # Keep the policy, never the held-out labels or source identities, in the review.
        selection['split_strategy'] = _split_strategy(manifest, classes)
        if test_fraction is not None:
            selection.update(split_seed=seed, test_fraction=test_fraction)
        return splits
    document['split_preview'] = table_split(strategy, classes, {k: v[1:] for k, v in splits.items()},
        seed=seed if test_numbers is None and test_tail_per_class is None else None,
        groups=selection['groups'],
        numbers={'train': np.flatnonzero(~mask) + 1, 'test': np.flatnonzero(mask) + 1} if kind == 'row' else None)
    return splits


@training_table_reads()
def split_csv(dialogue, paths, owner, *, test_numbers=None, test_fraction=None, seed=42, test_table_id=None,
              test_tail_per_class=None, expected_source=None, verify=None, request_id=None):
    _ensure_idle(dialogue, owner)
    record = dialogue._read(owner)
    if not training_editable(record) or not record['document'].get('csv_selection'):
        raise DataError('INVALID_SPLIT', '请先在项目 CSV 选择一张表新建训练方案。', reason_code='csv_draft_required')
    if sum(value is not None for value in (test_numbers, test_fraction, test_table_id, test_tail_per_class)) != 1:
        raise DataError('INVALID_SPLIT', '请选择分组编号、测试比例、另一张测试表或每类末尾行数中的一种划分方式。',
                        reason_code='csv_split_select_one_mode')
    document = deepcopy(record['document'])
    selection, classes = document['csv_selection'], document['classes']
    if expected_source and expected_source != (record['revision'], selection['table_id']):
        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请从当前方案更换测试表。')
    from . import managed
    current = managed.marked(document)
    if current:
        managed.configuration(paths, record, True)
        if document.get('test'):
            raise DataError('MANAGED_HOLDOUT', '已绑定留出，不能在开发阶段重读混合原表重新划分。', reason_code='managed_holdout_no_resplit')
        with connect_database(dialogue.database) as db:
            evidence, _, _ = managed.registered(db, document['train']['binding'], record['revision'])
        if evidence.get('saved'):
            raise DataError('INVALID_SPLIT', '请在本机取谱确认时按完整实物分组选择留出比例，不能改用表格行号重划。',
                            reason_code='csv_managed_requires_extraction_split')
        origin = evidence['source']
        manifest = dict(table_id=selection['table_id'], data_csv_sha256=origin['csv_sha256'],
                        metadata_sha256=origin['metadata_sha256'], axis_operations=selection.get('axis_operations', []))
    else:
        manifest = _read_manifest(document, record['sources'])
    store = CsvStore(paths)
    from .csv_usage import guard_parent
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        if current and request_id:
            managed.check_request(db, owner, 'split:' + request_id)
        guard_parent(db, store, selection['table_id'])
        if test_table_id:
            guard_parent(db, store, test_table_id)
    data, full_axis = _checked(store, selection['table_id'])
    previous_table = manifest.get('test_table_id')
    previous_partition = selection.get('test_partition_sha256')
    identity = _identity(data)
    if any(manifest[key] != value for key, value in identity.items()):
        raise DataError('CSV_SNAPSHOT_CHANGED', '源 CSV 与首次选表时的摘要不同，请重新建立方案。')
    axis = np.asarray(document['wavelengths_nm'])
    rules = manifest.get('axis_operations', [])
    if current:
        from spectrumagent.sample_set.samples import wavelengths as canonical_nm
        full_axis = canonical_nm(data.metadata.axis)
    operations = _axis_replay(full_axis, axis, rules)
    if not rules and not np.array_equal(full_axis, axis):
        selection['axis_operations'] = [dict(kind='crop', start_nm=float(axis[0]), stop_nm=float(axis[-1]))]
    kind = selection['group_kind']
    groups = _groups(data.metadata.rows, kind)
    if test_tail_per_class is not None and (kind != 'row' or not classes):
        raise DataError('INVALID_SPLIT', '按类别末尾留出仅适用于无分组字段的分类项目表。', reason_code='csv_tail_requires_ungrouped')
    if current:
        labels = [str(label) for label in data.table.y]
        selection['groups'] = _selection(dialogue, data, kind, labels, groups)['groups']
        classes = [dict(label=i, name=k) for i,k in enumerate(sorted(set(labels), key=class_key), 1)] if classes else []
    X, y = (data.X if current else _replay_spectra(data.X, operations)), _encode(data, classes)
    manifest = {**identity, 'group_kind': kind, 'spectrum': spectrum(data.metadata)}
    document['notes'] = GROUP_NAMES[kind]+'。'
    if document.get('test_usage') == 'none':
        document['test_usage'] = 'independent_test'
    if current and test_table_id:
        _mark_study_overlap(dialogue, document, test_table_id=test_table_id)
        splits = dict(train=(X, y, groups))
    elif test_table_id:
        test, test_axis = _checked(store, test_table_id)
        test_X, test_y, test_groups = _test_data(data, full_axis, test, test_axis, classes, kind, groups)
        selection['test_table_name'] = safe_name(test.record['name'])
        splits = dict(train=(X, y, groups), test=(_replay_spectra(test_X, operations), test_y, test_groups))
        manifest.update(test_table_id=test_table_id, test_source=dict(_identity(test), spectrum=spectrum(test.metadata)))
        _mark_study_overlap(dialogue, document, test_table_id=test_table_id)
        from .split_detail import table_split
        document['split_preview'] = table_split('项目 CSV 双表划分', classes, {k: v[1:] for k, v in splits.items()})
    else:
        splits = _partition_table(dialogue, document, manifest, X, y, groups, test_numbers=test_numbers,
                                  test_fraction=test_fraction, seed=seed, test_tail_per_class=test_tail_per_class,
                                  development=current)
    if (document.get('resume_pending_revision') == record['revision']
            and test_table_id == previous_table and selection.get('test_partition_sha256') == previous_partition):
        raise DataError('INVALID_SPLIT', '测试集未变化。', reason_code='csv_split_unchanged')
    document.pop('resume_pending_revision', None)
    pending = None
    if current:
        pending = _managed_freeze(store, data, document)
        pending['operation'] = 'split'
        document['axis']['wavelengths'] = document['wavelengths_nm'] = axis.tolist()
        sources = {}
    else:
        sources = _freeze(dialogue, document, axis, splits, manifest)
    invalidated = _save(dialogue, owner, record, document, sources, base_experiment_id=record['base_experiment_id'],
                        verify=verify, request_id=request_id, pending=pending)
    return dict(revision=record['revision'] + 1,
                training_count=len(splits['train'][1]), test_count=selection['split_counts']['test'] if current else len(splits['test'][1]),
                study_preview_invalidated=invalidated)


def _apply_axis(dialogue, document, sources, rule, *, record, awaiting_edit=False):
    from . import managed
    if managed.marked(document):
        current = np.asarray(document['wavelengths_nm'])
        axis = current
        rules = document['csv_selection'].get('axis_operations', [])
        changed_method = rule['kind'] == 'resample' and rule['method'] != grid_method(document, {})
        if rules and (rule['start_nm'] < current[0] or rule['stop_nm'] > current[-1] or changed_method):
            axis = managed.training_axis(dialogue.service.paths, record)
            # A crop edits the range on the last grid. A wider grid starts at the frozen source.
            keep = 0
            if rule['kind'] == 'crop':
                keep = max((i for i, op in enumerate(rules, 1) if op['kind'] == 'resample'), default=0)
            rules = rules[:keep]
            for previous in rules:
                axis, _ = _axis_rule(axis, previous)
        target, _ = _axis_rule(axis, rule)
        if not np.array_equal(target, current) or changed_method:
            document['csv_selection']['axis_operations'] = [*rules, rule]
            document['axis']['wavelengths'] = document['wavelengths_nm'] = target.tolist()
        return sources
    manifest = _read_manifest(document, sources)
    current = document['csv_snapshot']
    axis, snapshot = _axis_source(document, rule)
    inputs = sources
    if snapshot is not current:
        inputs, manifest = snapshot_sources(dialogue, document, snapshot)
    target, columns = _axis_rule(axis, rule)
    if np.array_equal(target, document['wavelengths_nm']) and (
            rule['kind'] == 'crop' or rule['method'] == grid_method(document, {})):
        return sources
    splits = {}
    for role, item in manifest['files'].items():
        path = Path(inputs[item['ref']])
        if snapshot is current and sha256(path) != item['sha256']:
            raise DataError('CSV_SNAPSHOT_CHANGED', '训练用 CSV 冻结快照已变化，请重新选表。')
        with np.load(path, allow_pickle=False) as archive:
            parts = _apply_rule(archive['X'], axis, target, columns, rule)
            splits[role] = (parts, archive['y'], archive['groups'] if 'groups' in archive else None)
    previous = manifest.get('axis_operations')
    if previous is None:
        # Preserve the bounds of snapshots cropped before the operation log existed.
        previous = [dict(kind='crop', start_nm=float(axis[0]), stop_nm=float(axis[-1]))]
    updated = deepcopy(document)
    updated['csv_selection']['axis_operations'] = [*previous, rule]
    references = _freeze(dialogue, updated, target, splits, manifest)
    if current.get('directory'):
        # Never chain nested snapshots. Changing the partition starts a new lineage in _freeze.
        source = dict(waves=document['wavelengths_nm'],
                      snapshot={k: current[k] for k in ('directory', 'files', 'sha256')})
        updated['csv_snapshot']['original'] = current.get('original', source)
        if rule['kind'] == 'crop':
            updated['csv_snapshot']['before_crop'] = current.get('before_crop', source)
    document.update(updated)
    return references


def apply_crop(dialogue, document, sources, start, stop, *, record, awaiting_edit=False):
    return _apply_axis(dialogue, document, sources, dict(kind='crop', start_nm=start, stop_nm=stop),
                       record=record, awaiting_edit=awaiting_edit)


def apply_resample(dialogue, document, sources, start_nm, stop_nm, step_nm, method='linear', *, record):
    return _apply_axis(dialogue, document, sources, dict(kind='resample', start_nm=start_nm, stop_nm=stop_nm,
                                                       step_nm=step_nm, method=method), record=record)
