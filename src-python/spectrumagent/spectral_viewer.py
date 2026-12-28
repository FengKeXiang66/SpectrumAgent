"""Read-only spectral views. Row indices are zero-based; displayed row numbers start at one."""
from collections import Counter
import csv
import math
from pathlib import Path
import re
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from backend.database import connect_database
from .spectral_tables import WAVE, csv_rows, fail


class ViewerRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mode: Literal['viewer']
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
    band_offset: int = Field(default=0, ge=0)
    band_limit: int = Field(default=15, ge=1, le=40)
    label_filter: str | None = None
    search: str | None = None
    row_indices: list[Annotated[int, Field(ge=0)]] | None = Field(default=None, max_length=8)


class TableViewerRequest(ViewerRequest):
    table_id: str


class FileViewerRequest(ViewerRequest):
    path: str
    encoding: Literal['utf-8-sig', 'gb18030'] = 'utf-8-sig'
    matrix_key: str | None = None
    wavelength_key: str | None = None
    label_key: str | None = None
    sample_key: str | None = None


class ViewSource(BaseModel):
    kind: Literal['project_table', 'local_file']
    format: Literal['csv_v3', 'legacy_readonly', 'csv', 'npz', 'mat_v5', 'mat_v73']
    name: str
    table_id: str | None = None
    sha256: str | None = None
    stage: str | None = None
    storage_kind: str | None = None
    encoding: str | None = None


class ArchiveField(BaseModel):
    name: str
    shape: list[int]
    dtype: str
    note: str | None


class SelectedKeys(BaseModel):
    matrix_key: str | None
    wavelength_key: str | None
    label_key: str | None
    sample_key: str | None


class LabelCount(BaseModel):
    label: str
    count: int


class TargetSummary(BaseModel):
    kind: Literal['none', 'categorical', 'numeric']
    column: str | None
    missing_count: int
    counts: list[LabelCount] = []
    total_classes: int = 0
    min: float | None = None
    max: float | None = None
    mean: float | None = None
    std: float | None = None


class ViewStats(BaseModel):
    n_rows: int
    n_bands: int
    dtype: str
    min: float | None
    max: float | None
    mean: float | None
    p5: float | None
    p50: float | None
    p95: float | None
    nan_count: int
    inf_count: int
    zero_count: int
    zero_ratio: float
    saturated_count: int
    wavelength_min: float | None
    wavelength_max: float | None
    uniform_step: bool | None
    min_step: float | None
    max_step: float | None
    wavelength_unit_note: str
    target_summary: TargetSummary


class MetaColumn(BaseModel):
    key: str
    label: str


class ViewRow(BaseModel):
    row_index: int
    meta: dict[str, str | int | float | None]
    values: list[float | str | None]


class ViewPage(BaseModel):
    offset: int
    limit: int
    total_rows: int
    filtered_rows: int
    band_offset: int
    band_limit: int
    total_bands: int
    meta_columns: list[MetaColumn]
    band_headers: list[str]
    rows: list[ViewRow]


class CurveSeries(BaseModel):
    id: str
    label: str
    kind: Literal['class_mean', 'overall_mean', 'row']
    row_index: int | None = None
    group: str | None = None
    y_values: list[float | None]


class ViewCurves(BaseModel):
    x_values: list[float]
    x_label: str
    downsampled: bool
    series: list[CurveSeries]


class SpectralView(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    source: ViewSource
    fields: list[ArchiveField]
    selected: SelectedKeys | None
    stats: ViewStats
    table: ViewPage
    curves: ViewCurves


UNDECLARED = '未声明（按原文件列头/字段只读显示）'
LABELS = ('y', 'label', 'labels', 'class', 'target', '标签', '类别', '目标值', '含量')
SAMPLES = ('sample_id', 'group_id', 'source_name', 'sample', 'id', '样品编号', '样本编号', '样品')
META = dict(y='标签 / 目标', source_id='来源图', sample_id='样品编号', region_id='区域',
            batch_id='批次', group_id='分组', row='行', col='列', row_id='行标识')


def clean(value):
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(value) else None
    return value if value is None or isinstance(value, (str, int)) else str(value)


def summary(values, column, kind):
    result = dict(column=column, missing_count=0, kind='none')
    if column is None:
        return result
    present = [v for v in values if v is not None and str(v).strip().lower() not in
               ('', 'nan', 'inf', '-inf', '+inf', 'infinity', '-infinity')]
    result['missing_count'] = len(values) - len(present)
    if kind != 'classification':
        try:
            a = np.asarray(present, dtype=float)
        except ValueError:
            a = None
        if a is not None and (kind == 'regression' or column.lower() in ('target', '目标值', '含量')
                              or not np.all(a == np.trunc(a))):
            result.update(kind='numeric')
            if a.size:
                result.update(min=clean(a.min()), max=clean(a.max()), mean=clean(a.mean()), std=clean(a.std()))
            return result
    counts = Counter(map(str, present))
    return dict(result, kind='categorical', total_classes=len(counts),
                counts=[dict(label=k, count=v) for k, v in counts.most_common(50)])


def header(name, index):
    return f'波段 {index+1}' if re.fullmatch(r'f\d{6}', name) else name


@np.errstate(invalid='ignore', over='ignore', divide='ignore')
def render(req, source, X, meta, *, target=None, kind=None, axis=None, unit=None,
           headers=None, fields=(), selected=None):
    n, b = X.shape
    labels = meta.get(target, [])
    distribution = summary(labels, target, kind)
    finite = X[np.isfinite(X)]
    zeros = int(np.count_nonzero(finite == 0))
    stats = dict(n_rows=n, n_bands=b, dtype=str(X.dtype), min=None, max=None, mean=None,
                 p5=None, p50=None, p95=None, nan_count=int(np.isnan(X).sum()), inf_count=int(np.isinf(X).sum()),
                 zero_count=zeros, zero_ratio=round(zeros / max(X.size, 1), 4),
                 saturated_count=int((finite >= 65535).sum()), target_summary=distribution,
                 wavelength_unit_note=unit or UNDECLARED, wavelength_min=None, wavelength_max=None,
                 min_step=None, max_step=None, uniform_step=None)
    if finite.size:
        stats.update(min=clean(finite.min()), max=clean(finite.max()), mean=clean(finite.mean(dtype=float)))
        stats['p5'], stats['p50'], stats['p95'] = map(clean, np.percentile(finite, [5, 50, 95]))
    del finite
    x = np.arange(1, b+1, dtype=float)
    xlabel = '波段序号'
    if axis is not None and b and np.isfinite(axis).all():
        x = np.asarray(axis, dtype=float)
        xlabel = f'波长 ({unit})' if unit else '波长（原文件数值）'
        stats.update(wavelength_min=clean(x.min()), wavelength_max=clean(x.max()))
        if b > 1:
            steps = np.diff(x)
            stats.update(min_step=clean(steps.min()), max_step=clean(steps.max()),
                         uniform_step=bool(np.allclose(steps, steps[0], atol=1e-10, rtol=0)))
        if headers is None:
            headers = [f'{v:.15g}' + (f' {unit}' if unit else '') for v in x]
    query = (req.search or '').strip().casefold()
    filtered = range(n)
    if query or req.label_filter is not None:
        filtered = [i for i in filtered if (req.label_filter is None or
                    (target and str(labels[i]) == req.label_filter)) and
                    (not query or query in str(i+1) or any(query in str(v[i]).casefold() for v in meta.values()))]
    page = filtered[req.offset:req.offset+req.limit]
    bands = range(b)[req.band_offset:req.band_offset+req.band_limit]
    table = dict(offset=req.offset, limit=req.limit, total_rows=n, filtered_rows=len(filtered),
                 band_offset=req.band_offset, band_limit=req.band_limit, total_bands=b,
                 meta_columns=[dict(key=k, label=META.get(k, header(k, j))) for j, k in enumerate(meta)],
                 band_headers=[header(headers[j] if headers else '', j) or f'波段 {j+1}' for j in bands],
                 rows=[dict(row_index=i, meta={k:clean(v[i]) for k,v in meta.items()},
                            values=[clean(X[i,j]) for j in bands]) for i in page])
    points = np.linspace(0, b-1, min(300, b), dtype=int)
    series = []
    if n and b:
        for item in distribution.get('counts', [])[:12]:
            label = item['label']
            mask = np.array([str(v) == label for v in labels])
            series.append(dict(kind='class_mean', group=label, id='class:'+label, label=label+' 均值',
                               y_values=mean_curve(X, points, mask)))
        if not series:
            series.append(dict(kind='overall_mean', id='mean', label='整体均值', y_values=mean_curve(X, points)))
        for i in (page[:3] if req.row_indices is None else dict.fromkeys(req.row_indices)):
            if i >= n:
                fail('所选行超出矩阵范围。')
            series.append(dict(kind='row', row_index=i, label=f'第 {i+1} 行', id=f'row:{i}',
                               y_values=list(map(clean, X[i, points]))))
    return SpectralView(source=source, fields=fields, selected=selected, stats=stats, table=table,
                        curves=dict(x_values=x[points].tolist(), x_label=xlabel, downsampled=b>300,
                                    series=series)).model_dump(mode='json')


def mean_curve(X, points, mask=None):
    result = []
    for j in points:
        column = X[:, j] if mask is None else X[mask, j]
        valid = column[np.isfinite(column)]
        result.append(clean(valid.mean(dtype=float)) if valid.size else None)
    return result


def view_table(service, req):
    from .api.registry import DatasetRegistry, display_names

    with connect_database(service.database) as db:
        service.identity(db)
        names = display_names(DatasetRegistry._labels(db))
    record = service.csv_store.record(req.table_id)
    fmt = record.get('storage_kind', 'legacy_readonly')
    source = dict(kind='project_table', format=fmt, storage_kind=fmt, name=record['name'],
                  stage=record.get('stage'), table_id=req.table_id, sha256=record.get('sha256'))
    if fmt != 'csv_v3':
        old = service.inspect_legacy(req.table_id)
        meta = {'sample_id': old['legacy_sample_ids']}
        if old['y'].size:
            meta['y'] = old['y'].tolist()
        return render(req, source, old['X'], meta, target='y' if 'y' in meta else None,
                      kind=record.get('target_kind'), axis=old['wavelengths_nm'], unit='nm')
    data = service.read_dataset(req.table_id, cache=False)
    axis, targets = data.metadata.axis, data.metadata.targets
    meta = {}
    for key in META:
        column = [row.get(key) for row in data.table.row_info]
        if key == 'source_id':
            column = [names.get(v, v) for v in column]
        if key == 'y' and targets.kind == 'classification':
            column = [targets.classes.get(v, v) for v in column]
        if any(v is not None for v in column):
            meta[key] = column
    wave = axis.axis_kind == 'wavelength'
    return render(req, source, data.X, meta, target='y' if 'y' in meta else None, kind=targets.kind,
                  axis=np.asarray(axis.wavelengths, dtype=float) if wave else None,
                  unit=axis.wavelength_unit if wave else None, headers=None if wave else axis.names)


def prefer(keys, aliases):
    by_name = {key.lower(): key for key in keys}
    return next((by_name[a] for a in aliases if a in by_name), None)


def csv_view(path, req, source):
    _, columns, rows, digest = csv_rows(path, req.encoding)
    source.update(encoding=req.encoding, sha256=digest)
    target = prefer(columns, LABELS)
    bands = [j for j, name in enumerate(columns) if WAVE.fullmatch(name)]
    axis = [float(WAVE.fullmatch(columns[j])[1]) for j in bands] or None
    if not bands:
        for j, name in enumerate(columns):
            if name == target or name.lower() in (*SAMPLES, *META):
                continue
            try:
                if any(row[j].strip() for row in rows):
                    for row in rows:
                        if row[j].strip():
                            float(row[j])
                    bands.append(j)
            except ValueError:
                continue
    try:
        X = np.array([[row[j].strip() or 'nan' for j in bands] for row in rows], dtype=float)
    except ValueError:
        fail('波长列存在无法读取的非数值内容。')
    other = set(range(len(columns))) - set(bands)
    meta = {name: [row[j] for row in rows] for j, name in enumerate(columns) if j in other}
    return render(req, source, X, meta, target=target, axis=axis, headers=[columns[j] for j in bands])


def archive_view(path, req, source):
    from .experiments.mat_io import inspect_archive, load_archive_arrays, MAX_MAT_BYTES

    info = inspect_archive(path)
    source['format'] = info['format']
    fields = info['fields']
    readable = {f['name']: f for f in fields if f['supported'] and not f['note']}

    def load(keys):
        size = sum(math.prod(readable[k]['shape']) * np.dtype(readable[k]['dtype']).itemsize for k in keys)
        if size > MAX_MAT_BYTES:
            fail('所选字段解码后超过 512 MiB。')
        return load_archive_arrays(path, keys)

    def numeric(k):
        return np.dtype(readable[k]['dtype']).kind in 'iuf'

    vectors = {k: math.prod(f['shape']) for k, f in readable.items()
               if len(f['shape']) == 1 or (len(f['shape']) == 2 and 1 in f['shape'])}
    matrices = [k for k, f in readable.items() if len(f['shape']) == 2 and numeric(k)]
    matrix = req.matrix_key
    if matrix is not None and matrix not in matrices:
        fail('请选择二维实数矩阵。')
    if not matrices:
        key = next(iter(vectors), None)
        preview = load([key])[key].reshape(-1)[:100] if key else []
        return render(req, source, np.empty((len(preview), 0)), {key: preview} if key else {}, fields=fields)
    matrix = matrix or prefer(matrices, ('x', 'spectra', 'data')) or next(
        (k for k in matrices if k not in vectors), matrices[0])
    n, b = readable[matrix]['shape']
    used = {matrix}
    for key, size in ((req.wavelength_key, b), (req.label_key, n), (req.sample_key, n)):
        if key is not None:
            if key in used or vectors.get(key) != size or (key == req.wavelength_key and not numeric(key)):
                fail('所选字段重复、类型不支持或向量长度与矩阵不匹配。')
            used.add(key)
    waves = [k for k in vectors if vectors[k] == b and k not in used and numeric(k)]
    wave = req.wavelength_key or next((k for k in waves if re.search('wave|wl|nm', k, re.I)), None)
    rows = [k for k in vectors if vectors[k] == n and k not in used and k != wave]
    label = req.label_key or prefer(rows, LABELS)
    sample = req.sample_key or prefer(rows, SAMPLES)
    if not wave:
        wave = next((k for k in waves if k not in (label, sample)), None)
    rest = iter(k for k in rows if k not in (label, sample, wave))
    label = label or next(rest, None)
    sample = sample or next(rest, None)
    selected = dict(matrix_key=matrix, wavelength_key=wave, label_key=label, sample_key=sample)
    arrays = load([k for k in selected.values() if k is not None])
    meta = {k: list(map(clean, arrays[k].reshape(-1))) for k in (label, sample) if k is not None}
    return render(req, source, arrays[matrix], meta, target=label, fields=fields, selected=selected,
                  axis=arrays[wave].reshape(-1) if wave else None)


def view_file(service, req):
    path = Path(req.path)
    try:
        if (not path.is_absolute() or path.suffix.lower() not in {'.npz', '.mat', '.csv'}
                or path.is_symlink() or not path.is_file()):
            fail('请选择本机 CSV、NPZ 或 MAT 普通文件的绝对路径，不支持符号链接。')
        source = dict(kind='local_file', name=path.name, format='csv')
        if path.suffix.lower() == '.csv':
            return csv_view(path, req, source)
        return archive_view(path, req, source)
    except (OSError, ValueError, OverflowError, TypeError):
        fail('文件不可读或字段格式无效，请检查文件、编码与所选字段。')


UUIDText = Annotated[str, Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]
PredictionOrder = Literal['row', 'prediction_asc', 'prediction_desc']


class InferencePredictionsRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mode: Literal['inference_predictions']
    model_id: UUIDText
    run_id: UUIDText
    file_index: int = Field(ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)
    search: str | None = None
    label_filter: str | None = None
    sort_by: PredictionOrder = 'row'


class InferencePredictionsView(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    task_type: Literal['classification', 'regression']
    file_index: int
    columns: list[str]
    total_rows: int
    filtered_rows: int
    offset: int
    limit: int
    sort_by: PredictionOrder
    classes: list[str]
    rows: list[dict[str, str | int | float | None]]


def view_inference_predictions(inference_service, req):
    result = inference_service.result(req.model_id, req.run_id)
    if result['kind'] not in ('csv', 'npz') or not any(
            f['file_index'] == req.file_index for f in result['files']):
        fail('该文件没有逐条预测结果，请选择已完成的 CSV 或 NPZ 推理文件。', 'INFERENCE_NOT_FOUND')
    # artifact checks the project, resolved archive path and the recorded SHA-256.
    path = inference_service.artifact(req.model_id, req.run_id, f'{req.file_index}.csv')
    try:
        with path.open(encoding='utf-8-sig', newline='') as stream:
            return prediction_page(csv.DictReader(stream), req)
    except (OSError, csv.Error, ValueError, TypeError, KeyError):
        fail('逐条预测文件无法读取或列格式不正确。', 'INFERENCE_ARTIFACT_CHANGED')


def prediction_page(reader, req):
    columns = reader.fieldnames or []
    regression = 'prediction' in columns
    if 'index' not in columns or (not regression and not {'class_id', 'class_name'} <= set(columns)):
        fail('无法识别逐条预测文件的列。', 'INFERENCE_ARTIFACT_CHANGED')
    numeric = [k for k in columns if k in ('prediction','measured','residual') or k.startswith('response_')]
    searchable = [k for k in columns if k not in numeric and k != 'class_id']
    sort = regression and req.sort_by != 'row'
    query = (req.search or '').strip().casefold()
    rows, classes = [], set()
    total = matched = 0
    for row in reader:
        total += 1
        if not regression:
            classes.add(row['class_name'])
            if req.label_filter is not None and row['class_name'] != req.label_filter:
                continue
        if query and not any(query in row[k].casefold() for k in searchable):
            continue
        matched += 1
        # Keep just the requested page unless global numeric ordering is required.
        if not sort and not req.offset < matched <= req.offset + req.limit:
            continue
        row['index'] = int(row['index'])
        if not regression:
            row['class_id'] = int(row['class_id'])
        for key in numeric:
            row[key] = clean(float(row[key])) if row[key] else None
        rows.append(row)
    if sort:
        direction = -1 if req.sort_by == 'prediction_desc' else 1
        rows.sort(key=lambda row: (row['prediction'] is None, direction * (row['prediction'] or 0)))
        rows = rows[req.offset:req.offset + req.limit]
    return InferencePredictionsView(
        task_type='regression' if regression else 'classification', file_index=req.file_index,
        columns=columns, total_rows=total, filtered_rows=matched, offset=req.offset, limit=req.limit,
        sort_by=req.sort_by if sort else 'row', classes=sorted(classes), rows=rows,
    ).model_dump(mode='json')
