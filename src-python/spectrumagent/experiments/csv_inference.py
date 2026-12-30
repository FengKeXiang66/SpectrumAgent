"""Read validated project CSVs or explicit external CSV columns for prediction."""
import csv
from pathlib import Path

import numpy as np

from spectrumagent.api.registry import safe_name
from spectrumagent.contracts.csv_v3 import decode_csv
from spectrumagent.contracts.schema_v3 import DataModelV3
from spectrumagent.csv_store.store import CsvStore, safe_path
from spectrumagent.data import DataError
from .classifiers import MODEL_NAMES
from .schema import already_absorbance
from .csv_training import spectrum, spectrum_conflict, spectrum_label, wavelengths


ID_COLUMNS = ('row_id', 'sample_id', 'source_id')


def guard_tables(paths, identifiers=(), files=()):
    from backend.database import connect_database
    from .csv_usage import guard_parent
    tables = set(identifiers)
    for file in files:
        resolved = Path(file).resolve()
        if resolved.parent.parent.name.casefold() == 'spectra' and resolved.name.casefold() in ('data.csv', 'original.csv'):
            tables.add(resolved.parent.name.lower())
    if tables:
        store = CsvStore(paths)
        with connect_database(paths.database) as db:
            for table in tables:
                guard_parent(db, store, table)


def inputs(paths, spec, check=None):
    from .inference import filtered_files

    if spec.table_ids:
        guard_tables(paths, spec.table_ids)
        store = CsvStore(paths)
        entries = [(safe_path(store.root(), store.record(identifier)['data_relative']), identifier) for identifier in spec.table_ids]
    else:
        entries = [(path, None) for path in filtered_files(spec, check)[0]]
        guard_tables(paths, files=[path for path, _ in entries])
    if len({path for path, _ in entries}) != len(entries):
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 输入包含重复表。', reason_code='inference_csv_duplicate')
    return entries


def _canonical(path):
    sidecar = path.with_name('metadata.json')
    if not sidecar.is_file():
        return None
    try:
        doc = DataModelV3.model_validate_json(sidecar.read_bytes())
        table = decode_csv(path.read_bytes(), doc)
    except (OSError, ValueError, TypeError):
        return None
    return doc, table


def _external(path, spec, check):
    if not spec.spectral_columns or not spec.wavelengths_nm:
        raise DataError('INFERENCE_INPUT_INVALID', '外部 CSV 缺少可核验的波长元数据。请明确给出有序的光谱列名及对应 nm 波长。',
                        reason_code='inference_csv_missing_wavelengths')
    columns, values, row_info = spec.spectral_columns, [], []
    try:
        with path.open('r', encoding=spec.encoding, newline='') as stream:
            rows = csv.DictReader(stream, strict=True)
            header = rows.fieldnames or []
            if len(header) != len(set(header)) or not set(columns).issubset(header):
                raise DataError('INFERENCE_INPUT_INVALID', 'CSV 表头重复或缺少指定光谱列。',
                                reason_code='inference_csv_header_mismatch')
            identifiers = tuple(name for name in ID_COLUMNS if name in header)
            for row in rows:
                if check:
                    check()
                if None in row or any(value is None for value in row.values()):
                    raise DataError('INFERENCE_INPUT_INVALID', 'CSV 有行列数与表头不一致。',
                                    reason_code='inference_csv_row_width')
                values.append([float(row[column]) for column in columns])
                row_info.append({name: row[name] for name in identifiers})
    except (OSError, csv.Error, UnicodeError, ValueError) as error:
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 无法按声明编码读取，或光谱列包含空值或非数值。',
                        reason_code='inference_csv_encoding') from error
    return np.asarray(values), np.asarray(spec.wavelengths_nm), row_info, identifiers, path.name


def align_indices(axis, target):
    target = np.asarray(target)
    positions = np.searchsorted(axis, target)
    right = np.minimum(positions, len(axis)-1)
    left = np.maximum(positions-1, 0)
    nearest = np.where(abs(axis[left]-target) <= abs(axis[right]-target), left, right)
    if (np.any(abs(axis[nearest]-target) > 1e-6) or np.any(np.diff(nearest) <= 0) or
            np.any((left != right) & (abs(axis[left]-target) <= 1e-6) & (abs(axis[right]-target) <= 1e-6))):
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 物理波段不包含模型所需的全部波长，或匹配不唯一；请核对 nm 波长。',
                        reason_code='csv_wavelength_not_covered')
    return nearest


def alignment(axis, target, method=None):
    axis = np.asarray(axis, dtype=float)
    if len(axis) < 2 or not np.isfinite(axis).all() or np.any(np.diff(axis) <= 0):
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 波长须有限且严格递增，不可重复。', reason_code='csv_wavelength_non_monotonic')
    try:
        return align_indices(axis, target)
    except DataError:
        if method not in ('linear', 'spline'):
            raise
        if axis[0] > target[0]+1e-9 or axis[-1] < target[-1]-1e-9:
            raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 波长范围未覆盖模型目标波长，禁止外推。', reason_code='csv_no_extrapolation') from None
        return None


def model_conflict(model, current):
    trained = (model.get('spectrum') or {}).get('sampling')
    if model.get('input_kind') == 'managed_v1' and trained and current.get('sampling') and current['sampling'] != trained:
        return '表格取谱方式或参数与训练时不一致。'
    if already_absorbance(current) and any(step['op']=='absorbance' for step in model['preprocessing']):
        return '模型含吸光度变换，输入已是吸光度，请更换输入以避免重复变换。'
    return ''


def _image_parts(document):
    used = set(document.rows.source_ids or ())
    return {part for src in document.sources or () if src.source_id in used
            and (part := src.source_parts.get('source/data'))}


def source_overlap(store, model, table_id, doc, *, cache=None):
    """Compare source identities. Cache only for one inventory, never across requests."""
    parent = (model.get('csv_partition') or {}).get('train_source_table_id')
    if not parent or parent == table_id or not doc.rows.source_ids:
        return None
    if cache is None:
        cache = {}
    if parent not in cache:
        from .csv_usage import metadata
        try:
            _, original, _, _ = metadata(store, parent)
            cache[parent] = set(original.rows.source_ids or ()), _image_parts(original)
        except (DataError, KeyError, OSError, ValueError, TypeError):
            cache[parent] = None  # Missing provenance is not proof of independence.
    if cache[parent] is None:
        return None
    ids, images = cache[parent]
    matches = images & _image_parts(doc)
    if matches:
        return {'shared_images': len(matches)}
    # A CSV exported without images can still carry the original source IDs.
    return {'shared_source_ids': len(ids.intersection(doc.rows.source_ids))}


def input_note(model, table_id, values, *, shared_images=None, shared_source_ids=None):
    notes = []
    trained = (model.get('spectrum') or {}).get('sampling')
    actual = (values or {}).get('sampling')
    if trained and not actual:
        notes.append('输入表未记录取谱方式，无法核实与训练时一致。')
    elif trained and actual != trained:
        notes.append('输入表取谱方式或参数与训练时不同，请核对。')
    partition = model.get('csv_partition') or {}
    if table_id and partition.get('train_source_table_id') == table_id:
        notes.append('本次输入包含训练来源表，结果含拟合样本回放，不能作为独立测试成绩。')
    elif table_id and any(key.endswith('_source_table_id') and value == table_id for key, value in partition.items()):
        notes.append('本次输入包含该模型此前的测试来源表，属于重复评价。')
    if shared_source_ids:
        notes.append(f'有 {shared_source_ids} 个来源编号与建模来源表重合，请仅作复核。')
    elif shared_images:
        notes.append(f'有 {shared_images} 张原图也出现在建模来源表中，本次只能用于复核，不能作为新批次验证。')
    return ''.join(notes)


def metadata_match(model, metadata, axis):
    """Screen declarations only. Full matrix and truth checks stay in values()."""
    if metadata.fitting.scope != 'none' or metadata.processing.state != 'known':
        return None, '该表已拟合或处理历史未知'
    current = spectrum(metadata)
    size = (current.get('sampling') or {}).get('patch_size', 1)
    extracted = model.get('input_kind') == 'managed_v1' and model['input_stage'] in ('region_aggregate','pixel','region_center')
    if not extracted and (model['neighborhood'] != size or model['input_stage'] not in ('roi_images', 'spectra', 'neighborhood_mean')):
        return None, '输入组织方式或邻域不符'
    if duplicate := model_conflict(model, current):
        return None, duplicate
    if mismatch := spectrum_conflict(model['spectrum'], current):
        return None, mismatch + '不一致（模型 ' + spectrum_label(model['spectrum']) + '）'
    columns = alignment(axis, model['wavelengths_nm'], model.get('resample_method'))
    return model['resample_method'] if columns is None else 'exact_bands', ''


def candidates(archive, data, axis, check):
    current = spectrum(data.metadata)
    options, reasons = [], set()
    if data.metadata.fitting.scope != 'none' or data.metadata.processing.state != 'known':
        return [], '该表已拟合或处理历史未知，请换用原始表。'
    for folder in archive.folders():
        if check:
            check()
        try:
            model = archive.model_metadata(folder.name, check=check)
            if model['model_id'] != folder.name:
                continue
            _, issue = metadata_match(model, data.metadata, axis)
            if issue:
                reasons.add(issue)
                continue
        except DataError as error:
            if error.code == 'INFERENCE_AXIS_MISMATCH':
                reasons.add('波长不匹配')
            elif error.code in ('EXPERIMENT_ARTIFACT_CHANGED', 'EXPERIMENT_ARTIFACT_NOT_FOUND'):
                reasons.add('归档校验失败')
            elif error.code not in ('EXPERIMENT_MODEL_NOT_READY', 'EXPERIMENT_NOT_FOUND'):
                raise
            continue
        except (OSError, ValueError, KeyError):
            reasons.add('归档不可读')
            continue
        kind = model['parameters'].get('kind', 'plsda')
        options.append(dict(model_id=model['model_id'], goal=model['goal'], name=model['name'],
                            kind=MODEL_NAMES.get(kind, kind.upper()),
                            score=model['score_summary'], spectrum=model['spectrum_label'],
                            verified=bool(model['spectrum'] and model['spectrum']['quantity'] != 'unknown'
                                          and current['quantity'] != 'unknown')))
    options.sort(key=lambda m: (m['goal'], m['name'], m['kind'], m['model_id']))
    if options:
        message = '请选择预测目标和模型。' if len(options)>1 else '光谱物理量无法核实，请核对后选用模型。'
    else:
        message = '没有适用模型。' + ('；'.join(sorted(reasons)) or '项目中没有可用的归档模型') + '。请更换输入或查看历史与模型。'
    return options, message


def matching_truth(data, model):
    """Use only complete, declared targets for the same task. Never infer truth from IDs."""
    targets = data.metadata.targets
    if targets.kind != model['task_type'] or targets.missing_count:
        return None
    if targets.kind == 'regression':
        mapping = (data.evidence.get('provenance') or {}).get('mapping') or {}
        name = mapping.get('target_column')
        if not name or safe_name(name) != model['target_name'] or targets.unit != model['target_unit']:
            return None
        y = np.asarray(data.table.y, dtype=float)
        return y if np.isfinite(y).all() else None
    labels = {name: int(key) for key, name in model['classes'].items()}
    # V3 targets carry local codes (e.g. L002). Their declared names, not the
    # codes themselves, identify the classes in the archived model.
    names = targets.classes
    if (not labels or len(labels) != len(model['classes']) or not names
            or len(set(names.values())) != len(names)):
        return None
    try:
        return np.asarray([labels[names[str(v)]] for v in data.table.y], dtype=np.int64)
    except KeyError:
        return None


def counts_text(counts):
    units = {'spectrum_rows': '行光谱', 'distinct_sample_ids': '个不同样品编号', 'source_count': '个来源编号',
             'batch_count': '个批次', 'region_count': '个区域', 'matched_truth_rows': '行匹配真值'}
    fields = [f'{counts[key]} {label}' for key, label in units.items() if counts.get(key) is not None]
    if fields:
        fields.append('独立实物数量未知')
    return ' · '.join(fields)


def values(paths, path, table_id, spec, model, check=None, *, applied=None, counts=None, provenance=None):
    target, method = model['wavelengths_nm'], model.get('resample_method')
    truth = None
    guard_tables(paths, [table_id] if table_id else (), [path] if path else ())
    if table_id:
        data = CsvStore(paths).read(table_id, cache=False)
        doc, table, X = data.metadata, data.table, data.X
        name = safe_name(data.record['name'])
        truth = matching_truth(data, model)
    elif canonical := _canonical(path):
        doc, table = canonical
        name = path.name
        X = np.asarray(table.X, dtype=doc.matrix.storage_dtype)
    else:
        X, axis, rows, identifiers, name = _external(path, spec, check)
        return _aligned(X, axis, target, method, applied), rows, identifiers, name, None, None
    if doc.fitting.scope != 'none' or doc.processing.state != 'known':
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 已经过拟合或处理历史未知，请提供与归档模型入口一致的光谱。',
                        reason_code='inference_csv_prefitted_or_unknown')
    if counts is not None:
        from .csv_training import row_counts
        counts.update(row_counts(doc.rows))
    if provenance is not None and table_id:
        provenance.update(source_overlap(CsvStore(paths), model, table_id, doc) or {})
    current = spectrum(doc)
    if sampling := current.get('sampling'):
        trained = (model.get('spectrum') or {}).get('sampling')
        expected = (trained or {}).get('patch_size', spec.neighborhood)
        if sampling.get('patch_size', 1) != expected and (trained or spec.neighborhood > 1):
            raise DataError('INFERENCE_STAGE_MISMATCH', '光谱表已记录的取谱邻域与模型要求不同，请核对原表。',
                            reason_code='csv_neighborhood_mismatch')
    if duplicate := model_conflict(model, current):
        raise DataError('INFERENCE_STAGE_MISMATCH', duplicate, reason_code='csv_duplicate_source')
    axis = wavelengths(doc.axis, 'INFERENCE_AXIS_MISMATCH')
    identifiers = tuple(name for name in ID_COLUMNS if any(row.get(name) is not None for row in table.row_info))
    return _aligned(X, axis, target, method, applied), table.row_info, identifiers, name, current, truth


def _aligned(X, axis, target, method=None, applied=None):
    if X.ndim != 2 or not len(X) or X.shape[1] != len(axis) or not np.isfinite(X).all():
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 必须包含非空、有限且与波长列一一对应的光谱矩阵。',
                        reason_code='inference_csv_invalid_matrix')
    if X.dtype.kind in 'iu' and any(int(float(value)) != int(value) for value in X.flat):
        raise DataError('INFERENCE_INPUT_INVALID', 'CSV 含无法精确转换为模型输入的整数特征。', reason_code='inference_csv_precision')
    columns = alignment(axis, target, method)
    if applied is not None:
        applied.append(method if columns is None else None)
    if columns is not None:
        return X[:, columns]
    from spectrumagent.preprocess.operators.resample import resample
    result, _ = resample(X, dict(source=axis, target=np.clip(target, axis[0], axis[-1]), method=method))
    if not np.isfinite(result).all():
        raise DataError('INFERENCE_AXIS_MISMATCH', 'CSV 重采样结果包含无效光谱。', reason_code='inference_csv_invalid_resampling')
    return result


def describe(path):
    """Only column names and row count cross the tool boundary."""
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            with path.open('r', encoding=encoding, newline='') as stream:
                reader = csv.reader(stream, strict=True)
                columns = next(reader, [])
                if not columns or len(set(columns)) != len(columns):
                    raise ValueError
                rows = sum(1 for _ in reader)
        except (OSError, csv.Error, UnicodeError, ValueError):
            continue
        return dict(csv_columns=columns, csv_rows=rows, csv_encoding=encoding,
                    csv_has_metadata=path.with_name('metadata.json').is_file())
    raise DataError('INFERENCE_INPUT_INVALID', '无法读取 CSV 表头，请核对编码和列定义。', reason_code='inference_csv_header_invalid')
