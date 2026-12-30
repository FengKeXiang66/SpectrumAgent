"""Prediction and matched-target evaluation using an archived model and its frozen fitted pipeline."""
import base64
import csv
import colorsys
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from io import BytesIO
from itertools import islice
from math import isfinite
import json
import logging
from pathlib import Path
from threading import Event, RLock, Thread
from time import monotonic, time
from typing import Annotated, Literal, Union
from uuid import uuid4
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED

import numpy as np
from PIL import Image
from pydantic import Field, FiniteFloat, model_validator
from threadpoolctl import threadpool_limits

from spectrumagent.data import DataError
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.labels import LABEL_COLORS
from spectrumagent.annotation.palette import model_colors
from spectrumagent.data.readers import open_envi
from spectrumagent.data.readers.header import DATA_EXTENSIONS, find_header
from spectrumagent.storage import guard as storage
from . import inference_report
from spectrumagent.agent.goals import worker_context
from .admission import InferenceClaim
from .session_state import restore_tasks
from .classifiers import SCORE_DEFINITIONS, SCORE_NOTES
from .inputs import CheckedStream, file_snapshot, record_source, check_sources, mapping_weights, sha256
from .mat_io import archive_files, load_archive_arrays, spectra_matrix, wavelengths_nm
from .schema import InputModel, Quality, region_description
from .exclusions import ExclusionRules
from .service import write_json, read_json, save_arrays
from .inference_errors import REASONS as FAILURE_REASONS


BACKGROUND_COLORS = {'brightness': (0, 0, 0), 'other': (224, 224, 224)}


def supports_envi_staining(metadata):
    if metadata.get('task_type') == 'regression':
        return False
    kind = metadata.get('input_kind', metadata.get('kind'))
    if kind in ('npz','csv'):
        return False
    if kind == 'managed_v1':
        rule = metadata.get('spatial') or {}
        k = metadata.get('neighborhood')
        return (metadata.get('task_type') == 'classification' and metadata.get('evidence_status') == 'verified'
                and rule.get('boundary') == 'full_window_only' and bool(rule.get('quality'))
                and rule.get('quantity') in ('reflectance','dn') and rule.get('axis_nm') is not None
                and rule.get('window') == k and type(k) is int and k > 0 and k % 2 == 1
                and ((k == 1 and rule.get('prediction') == 'pixel'
                      and metadata.get('input_stage') in ('pixel','region_center'))
                     or (k > 1 and rule.get('prediction') == 'sliding_window'
                         and metadata.get('input_stage') == 'neighborhood_mean')))
    return metadata['evaluation_unit'] == 'center_pixel' or (
        metadata.get('input_stage') == 'roi_images' and metadata.get('evaluation_unit') == 'region'
    )


def adjustable_window(metadata):
    return (metadata.get('input_stage') == 'roi_images' and metadata.get('evaluation_unit') == 'region'
            and metadata.get('input_kind') != 'managed_v1' and not metadata.get('spatial'))


def envi_window_size(metadata, requested):
    m = metadata['neighborhood']
    k = m if requested is None else requested
    if k != m and not adjustable_window(metadata):
        from spectrumagent.data.validation import configuration_issue
        context = dict(fixed_window=m, requested_window=k)
        issue = configuration_issue('INFERENCE_STAGE_MISMATCH', context)
        raise DataError('INFERENCE_STAGE_MISMATCH', issue.get('detail', '空间邻域须与模型训练一致。'), **context)
    if type(k) is not int or k < 1 or k % 2 == 0:
        raise DataError('INFERENCE_INPUT_INVALID', '空间平滑窗口须为正奇数。', reason_code='inference_neighborhood_odd')
    return k


def region_pixel_inference_note(metadata, neighborhood=None):
    if adjustable_window(metadata):
        k = neighborhood or metadata.get('neighborhood', 1)
        sampling = metadata.get('region_sampling') or '标注区域取谱'
        if k > 1:
            return f'模型训练按{sampling}，本次 ENVI 染色使用 {k}×{k} 像元窗口滑动平均，边界可能跨界混合。'
        return f'模型训练按{sampling}，本次 ENVI 染色按逐像元（1×1）独立预测（单像元噪声高于训练时的区域汇总谱）。'
    return None


_EXPORT_BLOCK = 1024*1024


def _read_small_export_file(path, item):
    try:
        with storage.io_path(path).open('rb') as source:
            data = source.read(item['bytes']+1)
        inference_report.verify_digest(hashlib.sha256(data).hexdigest(),len(data),item)
        return data
    except (OSError,KeyError,TypeError) as error:
        raise DataError('INFERENCE_ARTIFACT_CHANGED', '推理产物缺失或校验失败') from error


MATERIAL_COLORS = {
    'PE': (255, 62, 62), 'PP': (38, 211, 79), 'PET': (63, 118, 255),
    'EPS': (255, 163, 35), '纸': (177, 99, 215),
}


def class_palette(classes, materials, colors=None):
    colors = colors or {}
    palette = {}
    for i, label in enumerate(classes):
        key = int(label)
        if key in colors:
            rgb = tuple(bytes.fromhex(colors[key][1:]))
        elif materials.get(key) in MATERIAL_COLORS:
            rgb = MATERIAL_COLORS[materials[key]]
        elif i < len(LABEL_COLORS):
            rgb = tuple(bytes.fromhex(LABEL_COLORS[i][1:]))
        else:
            rgb = tuple(int(v*255) for v in colorsys.hsv_to_rgb(i/len(classes), .65, .85))
        palette[str(label)] = rgb
    return palette


def classification_preview(labels, accepted, reasons, palette):
    rgb = np.empty((*labels.shape, 3), np.uint8)
    rgb[:] = BACKGROUND_COLORS['other']
    rgb[reasons == 1] = BACKGROUND_COLORS['brightness']
    for label, color in palette.items():
        rgb[accepted & (labels == int(label))] = color
    image = Image.fromarray(rgb)
    image.thumbnail((1200, 1200), Image.Resampling.NEAREST)
    return image


class NPZInference(InputModel):
    kind: Literal['npz']
    paths: Annotated[list[str], Field(min_length=1)]
    spectra_key: str
    wavelengths_key: str
    wavelength_unit: Literal['nm', 'um'] = 'nm'
    input_stage: Literal['spectra', 'neighborhood_mean']
    neighborhood: Annotated[int, Field(ge=1)]
    evaluation_unit: Literal['spectrum', 'center_pixel']


class CsvInference(InputModel):
    kind: Literal['csv']
    table_ids: Annotated[list[Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]], Field(min_length=1)] | None = None
    paths: Annotated[list[str], Field(min_length=1)] | None = None
    spectral_columns: Annotated[list[str], Field(min_length=2)] | None = None
    wavelengths_nm: Annotated[list[FiniteFloat], Field(min_length=2)] | None = None
    encoding: Literal['utf-8-sig', 'gb18030'] = 'utf-8-sig'
    input_stage: Literal['spectra', 'neighborhood_mean'] = 'spectra'
    neighborhood: Annotated[int, Field(ge=1)] = 1
    evaluation_unit: Literal['spectrum', 'center_pixel'] = 'spectrum'

    @model_validator(mode='after')
    def check_csv(self):
        if bool(self.table_ids) == bool(self.paths):
            raise ValueError('项目 CSV 表和外部 CSV 路径须二选一')
        if self.neighborhood % 2 != 1 or (self.input_stage == 'spectra' and self.neighborhood != 1):
            raise ValueError('须明确奇数空间邻域；未平均光谱只支持单谱')
        if bool(self.spectral_columns) != bool(self.wavelengths_nm):
            raise ValueError('外部 CSV 明确列名时须同时提供对应的 nm 波长')
        if self.spectral_columns and (self.table_ids or len(set(self.spectral_columns)) != len(self.spectral_columns)
                                      or len(self.spectral_columns) != len(self.wavelengths_nm)
                                      or self.wavelengths_nm[0] <= 0 or any(np.diff(self.wavelengths_nm) <= 0)):
            raise ValueError('仅外部 CSV 可声明互异列名；波长须严格递增且与列数一致')
        return self


class NoForeground(InputModel):
    mode: Literal['none']


class BrightnessEdges(InputModel):
    mode: Literal['brightness_edges']
    wavelengths_nm: Annotated[list[FiniteFloat], Field(min_length=1)]
    threshold: FiniteFloat
    top_min: Annotated[int, Field(ge=0)] = 0
    bottom_min: Annotated[int, Field(ge=0)] = 0
    left_min: Annotated[int, Field(ge=0)]
    right_min: Annotated[int, Field(ge=0)]
    edge_search_columns: Annotated[int, Field(ge=0)]
    edge_bad_fraction: Annotated[FiniteFloat, Field(gt=0, le=1)]
    edge_low: FiniteFloat
    edge_high: FiniteFloat

    @model_validator(mode='after')
    def valid_levels(self):
        if self.edge_low>=self.edge_high or len(set(self.wavelengths_nm))!=len(self.wavelengths_nm):
            raise ValueError('边缘亮度上下界或探测波长不合法')
        return self


class FullImageRegion(InputModel):
    mode: Literal['full']


class ModelHoldoutRegion(InputModel):
    mode: Literal['model_holdout']


class SplitImageRegion(InputModel):
    mode: Literal['split']
    axis: Literal['vertical', 'horizontal']
    position: Annotated[FiniteFloat, Field(gt=0, lt=1)]
    side: Literal['before', 'after']


class BoxImageRegion(InputModel):
    mode: Literal['box']
    row_start: Annotated[int, Field(ge=0)]
    row_end: Annotated[int, Field(gt=0)]
    col_start: Annotated[int, Field(ge=0)]
    col_end: Annotated[int, Field(gt=0)]

    @model_validator(mode='after')
    def valid_bounds(self):
        if self.row_start >= self.row_end or self.col_start >= self.col_end:
            raise ValueError('推理区域起止行列须满足 row_start < row_end 且 col_start < col_end')
        return self


ENVIInferenceRegion = Annotated[
    Union[FullImageRegion, ModelHoldoutRegion, SplitImageRegion, BoxImageRegion],
    Field(discriminator='mode'),
]


class ENVIInference(InputModel):
    kind: Literal['envi']
    paths: Annotated[list[str], Field(min_length=1)]
    wavelength_unit: Literal['nm', 'um']
    mapping_window_nm: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    nearest_tolerance_nm: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    quality: Quality
    foreground: Annotated[Union[NoForeground,BrightnessEdges],Field(discriminator='mode')] = NoForeground(mode='none')
    exclusions: ExclusionRules | None = None
    region: ENVIInferenceRegion | None = None
    neighborhood: Annotated[int, Field(ge=1)] | None = None

    @model_validator(mode='after')
    def odd_window(self):
        if self.neighborhood is not None and self.neighborhood % 2 == 0:
            raise ValueError('空间平滑窗口须为正奇数')
        return self


def matching_train_member(header, binary, model_record, model_sources, *, check=None, manifest=None):
    """Only a verified HDR/data pair can identify the training mask and split."""
    train = ((model_record or {}).get('config') or {}).get('train') or {}
    if train.get('kind') != 'roi_images' or not model_sources:
        return None
    header, binary = Path(header).resolve(), Path(binary).resolve()
    observed = {} if manifest is None else manifest
    record_source(header, observed, check)
    members = [m for m in train.get('members') or () if m.get('data_path')]
    # Replacing a registered pair must not silently switch to another member's split.
    originals = [m for m in members if Path(m['header_path']) == header and Path(m['data_path']) == binary]
    candidates = [m for m in originals or members
                  if model_sources.get(m['header_path'], {}).get('sha256') == observed[str(header)]['sha256']]
    if not candidates:
        return None
    # ENVI images often share identical header bytes. Hash the binary once per manifest.
    record_source(binary, observed, check)
    matches = [m for m in candidates
               if model_sources.get(m['data_path'], {}).get('sha256') == observed[str(binary)]['sha256']]
    return matches[0] if len(matches) == 1 else None


def _roi_arrays(member, model_sources=None, check=None):
    roi_path = member.get('roi_path')
    if not roi_path:
        return None, None
    path = Path(roi_path)
    if not path.is_file():
        return None, None
    expected = (model_sources or {}).get(str(path), {}).get('sha256')
    if not expected:
        return None, None
    if sha256(path, check) != expected:
        raise DataError('INFERENCE_REGION_INVALID', '模型归档的标注区域快照已变化，无法安全核验推理区域。',
                        reason_code='annotation_snapshot_changed')
    with np.load(path, allow_pickle=False) as archive:
        regions = archive['annotation_regions'].copy() if 'annotation_regions' in archive else None
        labels = archive['label_map'].copy() if 'label_map' in archive else None
    return regions, labels


class EnviWindow:
    """Expose one validated inference region in local coordinates without copying the cube."""

    def __init__(self, dataset, region):
        self.dataset = dataset
        self.bounds = (region['row_start'], region['row_end'], region['col_start'], region['col_end'])
        r0, r1, c0, c1 = self.bounds
        self.shape = (r1 - r0, c1 - c0, dataset.shape[2])
        self.full_shape = dataset.shape
        self.metadata = dataset.metadata
        self.wavelengths = dataset.wavelengths
        self.dtype = dataset.dtype

    def read_region(self, first, last, left, right):
        if not (0 <= first < last <= self.shape[0] and 0 <= left < right <= self.shape[1]):
            raise DataError('INFERENCE_REGION_INVALID', '读取范围超出指定推理区域。', reason_code='region_read_out_of_bounds')
        r0, _, c0, _ = self.bounds
        return self.dataset.read_region(r0 + first, r0 + last, c0 + left, c0 + right)


def resolve_envi_region(path, dataset, spec, model_record=None, model_sources=None, *,
                        neighborhood=1, check=None, manifest=None):
    region = getattr(spec, 'region', None)
    if region is None or region.mode == 'full':
        return None
    height, width = int(dataset.shape[0]), int(dataset.shape[1])
    member = matching_train_member(path, dataset.data_path, model_record, model_sources,
                                   check=check, manifest=manifest)
    regions, labels = _roi_arrays(member, model_sources, check) if member else (None, None)
    if region.mode == 'model_holdout':
        if not member:
            raise DataError('INFERENCE_SOURCE_CHANGED',
                            '无法将头文件和光谱数据唯一匹配到模型训练原图，请核对文件配对或归档摘要。')
        plan = member.get('region_split') or {}
        line = plan.get('spatial')
        if not line:
            raise DataError('INFERENCE_REGION_INVALID',
                            '当前模型未记录该原图的图内空间分界线，无法自动继承留出测试区域；请改用 split 或 box 指定推理区域。',
                            reason_code='model_missing_spatial_split')
        horizontal = line['axis'] == 'horizontal'
        length = height if horizontal else width
        low, high = 0, length
        if line.get('basis') == 'annotations':
            mask = (regions > 0) if regions is not None else (labels > 0 if labels is not None else None)
            if mask is None or mask.shape != (height, width) or not mask.any():
                raise DataError('INFERENCE_REGION_INVALID', '缺少可核验的标注外接框快照，无法还原模型空间分界线。',
                                reason_code='annotation_snapshot_changed')
            indices = np.flatnonzero(np.any(mask, axis=1 if horizontal else 0))
            low, high = int(indices[0]), int(indices[-1]) + 1
        cut = int(round(low + plan['fraction'] * (high - low)))
        if not 0 < cut < length:
            raise DataError('INFERENCE_REGION_INVALID', '模型空间分界线未留下有效的留出推理区域。',
                            reason_code='spatial_split_empty_holdout')
        if horizontal:
            r0, r1, c0, c1 = (0, cut, 0, width) if line['test_side'] == 'before' else (cut, height, 0, width)
        else:
            r0, r1, c0, c1 = (0, height, 0, cut) if line['test_side'] == 'before' else (0, height, cut, width)
    elif region.mode == 'split':
        horizontal = region.axis == 'horizontal'
        length = height if horizontal else width
        cut = int(round(region.position * length))
        if not 0 < cut < length:
            raise DataError('INFERENCE_REGION_INVALID', '分界线位置超出图像有效范围，未留下有效推理区域。',
                            reason_code='spatial_split_empty_holdout')
        if horizontal:
            r0, r1, c0, c1 = (0, cut, 0, width) if region.side == 'before' else (cut, height, 0, width)
        else:
            r0, r1, c0, c1 = (0, height, 0, cut) if region.side == 'before' else (0, height, cut, width)
    else:
        r0, r1, c0, c1 = region.row_start, region.row_end, region.col_start, region.col_end
        if not (0 <= r0 < r1 <= height and 0 <= c0 < c1 <= width):
            raise DataError('INFERENCE_REGION_INVALID', f'推理区域超出原图尺寸（{height} × {width}）。',
                            reason_code='region_out_of_image_bounds', height=height, width=width)
    sub_h, sub_w = r1 - r0, c1 - c0
    if neighborhood > min(sub_h, sub_w):
        raise DataError('INFERENCE_REGION_INVALID',
                        f'指定推理区域尺寸（{sub_h} × {sub_w}）小于模型空间邻域（{neighborhood} × {neighborhood}）。',
                        reason_code='region_smaller_than_neighborhood', sub_h=sub_h, sub_w=sub_w, neighborhood=neighborhood)
    overlap = None
    if member is not None:
        train_mask = None
        plan = member.get('region_split') or {}
        if plan.get('role') == 'train' and regions is not None:
            held = list(plan.get('test_ids') or ())
            train_mask = (regions > 0) & (~np.isin(regions, held))
        elif labels is not None:
            train_mask = labels > 0
        elif regions is not None:
            train_mask = regions > 0
        if train_mask is not None and train_mask.shape == (height, width):
            overlap = int(train_mask[r0:r1, c0:c1].sum())
    return {
        'mode': region.mode,
        'row_start': r0, 'row_end': r1,
        'col_start': c0, 'col_end': c1,
        'full_shape': [height, width],
        'shape': [sub_h, sub_w],
        **({'training_overlap_pixels': overlap} if overlap is not None else {}),
    }


class InferenceConfig(InputModel):
    model_id: Annotated[str, Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]
    input: Annotated[Union[NPZInference, ENVIInference, CsvInference], Field(discriminator='kind')]


def file_entries(spec, check=None):
    extension = {'npz':'.npz', 'envi':'.hdr', 'csv':'.csv'}[spec.kind]
    files = []
    for value in spec.paths:
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.exists():
            raise DataError('INFERENCE_INPUT_INVALID', '推理输入须为存在的绝对文件或目录路径', reason_code='inference_local_input')
        if check:
            check()
        if spec.kind == 'npz':
            try:
                entries = archive_files(path)
                if not entries:
                    raise ValueError('没有找到 NPZ 或 MAT 推理文件。')
                files.extend((entry, path if path.is_dir() else None) for entry in entries)
            except ValueError as error:
                raise DataError('INFERENCE_INPUT_INVALID', str(error),
                                reason_code=getattr(error, 'reason_code', 'inference_read_error')) from None
        elif path.is_dir():
            found = []
            for entry in path.rglob('*' + extension):
                if check:
                    check()
                if entry.is_file():
                    found.append(entry)
            files.extend((entry,path) for entry in sorted(found))
        elif spec.kind == 'envi' and path.suffix.lower() in DATA_EXTENSIONS:
            header = find_header(path)
            if header is None:
                raise DataError('INFERENCE_INPUT_INVALID', '高光谱数据文件缺少同目录伴随 .hdr 头文件',
                                reason_code='inference_missing_hdr')
            files.append((header, None))
        else:
            files.append((path, None))
    resolved = [path.resolve() for path,_ in files]
    suffixes = {path.suffix.lower() for path in resolved}
    if spec.kind == 'npz' and len(suffixes) > 1:
        raise DataError('INFERENCE_INPUT_INVALID', '同一次推理不能混用 NPZ 和 MAT 文件，请分别提交。',
                        reason_code='inference_mixed_archive_formats')
    allowed = {'.mat', '.npz'} if spec.kind == 'npz' else {extension}
    if not resolved or len(resolved) != len(set(resolved)) or not suffixes <= allowed:
        raise DataError('INFERENCE_INPUT_INVALID', '没有找到对应格式的输入，或包含重复文件',
                        reason_code='inference_missing_or_duplicate')
    return [(real, path, root) for real,(path,root) in zip(resolved,files)]


def filtered_files(spec, check=None):
    included, excluded = [], []
    for path, entry, root in file_entries(spec, check):
        if check:
            check()
        reason = spec.exclusions.reason(entry,root) if spec.kind=='envi' and spec.exclusions else ''
        if reason:
            excluded.append({'file':entry.relative_to(root).as_posix() if root else entry.name,
                             'reason':reason,'source':str(path)})
        else:
            included.append(path)
    if not included:
        details = '、'.join(f"{row['file']}（{row['reason']}）" for row in excluded[:8])
        raise DataError('INFERENCE_INPUT_INVALID', f'输入已全部按用户规则排除（{len(excluded)} 幅）。{details}',
                        reason_code='inference_all_excluded')
    return included,excluded


def envi_mapping(path, spec, target, *, dataset=None, spatial=None, excluded_ranges_nm=()):
    if dataset is None:
        dataset = open_envi(path, raw=True)
    declared = str(dataset.metadata.get('wavelength units', '')).lower()
    from .inputs import WAVELENGTH_UNITS as units
    if declared and declared not in units[spec.wavelength_unit]:
        raise DataError('INFERENCE_AXIS_INVALID', '声明的波长单位与HDR记录不一致', reason_code='inference_axis_unit_conflict')
    source = np.asarray(dataset.wavelengths) * (1000 if spec.wavelength_unit == 'um' else 1)
    if spatial:
        from .saved_spectra import check_measurement
        from .csv_training import _axis_replay
        from decimal import Decimal
        if excluded_ranges_nm:
            raise DataError('INFERENCE_STAGE_MISMATCH', '受管空间模型要求匹配原波段，不能叠加波段排除。',
                            reason_code='managed_no_band_exclusion')
        check_measurement(dataset, spatial['quantity'], spatial['divisor'], spec.wavelength_unit)
        source = np.array([float(Decimal(str(w)) * (1000 if spec.wavelength_unit == 'um' else 1))
                           for w in dataset.wavelengths])
        if (not np.array_equal(source, spatial['axis_nm']) or spec.quality.model_dump() != spatial['quality']
                or spec.foreground.mode != 'none'
                or np.any(np.diff(source) <= spec.mapping_window_nm / 2)):
            raise DataError('INFERENCE_STAGE_MISMATCH', '受管模型要求匹配原波段、质量规则和单通道映射。',
                            reason_code='managed_exact_band_required')
        _axis_replay(source, np.asarray(target), spatial['operations'])
        return dataset, None
    weights = mapping_weights(source, target, spec.mapping_window_nm, spec.nearest_tolerance_nm, excluded_ranges_nm)
    return dataset, weights


def npz_values(path, spec, target, check=None, *, excluded_ranges_nm=()):
    try:
        archive = load_archive_arrays(path, [spec.spectra_key, spec.wavelengths_key], check=check)
        X = spectra_matrix(archive[spec.spectra_key])
        waves = wavelengths_nm(archive[spec.wavelengths_key], spec.wavelength_unit)
    except (ValueError, DataError) as error:
        if isinstance(error, DataError) and error.code != 'EXPERIMENT_INPUT_INVALID':
            raise
        detail = error.payload.detail if isinstance(error, DataError) else str(error)
        key = error.payload.context.get('reason_code') if isinstance(error, DataError) else getattr(error, 'reason_code', None)
        raise DataError('INFERENCE_INPUT_INVALID', detail, reason_code=key or 'inference_invalid_archive') from None
    from .inputs import masked_archive
    X, waves = masked_archive(X, waves, target, excluded_ranges_nm)
    if (waves.shape != (len(target),) or not np.array_equal(waves, target)):
        raise DataError('INFERENCE_AXIS_INVALID', '推理光谱的波长必须与模型目标波长逐项一致，不能按列号猜测',
                        reason_code='inference_spectral_axis_mismatch')
    if X.shape[1] != len(target):
        raise DataError('INFERENCE_INPUT_INVALID', '推理光谱矩阵的列数须与波长数一致', reason_code='inference_spectral_columns')
    return X


def _status_files(model):
    root = model / 'inferences'
    for path in storage.io_path(root).glob('*/status.json'):
        # Never pass a filesystem-only namespace to the JSON lock or audit.
        yield root / path.parent.name / path.name


def probe_channels(wave, foreground, tolerance):
    ids = np.abs(wave[:, None] - np.asarray(foreground.wavelengths_nm)).argmin(axis=0)
    if np.any(np.abs(wave[ids] - foreground.wavelengths_nm) > tolerance):
        raise DataError('INFERENCE_AXIS_INVALID', '亮度探测波长附近没有足够接近的原始通道', reason_code='foreground_unmapped')
    return ids


def brightness(raw, ids, dataset):
    return np.median(raw[:, :, ids].astype(np.float32) / float(dataset.metadata['scale_factor']), axis=2)


def side_widths(level, foreground, width):
    left,right=0,0
    if level is not None:
        abnormal=((level<foreground.edge_low)|(level>foreground.edge_high)).mean(axis=0)>=foreground.edge_bad_fraction
        search=min(width,foreground.edge_search_columns)
        left=max(foreground.left_min,int(np.flatnonzero(abnormal[:search]).max(initial=-1))+1)
        right=max(foreground.right_min,int(np.flatnonzero(abnormal[::-1][:search]).max(initial=-1))+1)
        if left+right>=width:
            raise DataError('INFERENCE_FOREGROUND_INVALID','声明的边缘屏蔽没有留下有效图像列，请核对尺寸和参数',
                            reason_code='foreground_edges_empty_image')
    return left, right


def exclusion_map(height, width, radius, level, foreground, left, right):
    reasons=np.full((height,width),3,np.uint8)
    reasons[:radius]=4
    if radius:
        reasons[-radius:]=4;reasons[:,:radius]=4;reasons[:,-radius:]=4
    if level is not None:
        reasons[np.isfinite(level)&(level<=foreground.threshold)]=1
        reasons[:foreground.top_min] = 2
        if foreground.bottom_min:
            reasons[-foreground.bottom_min:] = 2
    reasons[:,:left]=2
    if right:reasons[:,-right:]=2
    return reasons


def quality_block(dataset, weights, q, low, high, width, *, masked=False):
    raw = dataset.read_region(low, high, 0, width)
    if np.iscomplexobj(raw):
        raise DataError('INFERENCE_INPUT_INVALID', '不支持复数光谱', reason_code='inference_complex_input')
    raw = raw.astype(np.float64)
    if weights is None:
        from .inputs import quality_mask
        physical = raw / float(dataset.metadata['scale_factor'])
        return raw, quality_mask(physical, raw, q)
    from .inputs import map_spectra
    mapped = map_spectra(raw, dataset.metadata['scale_factor'], weights, masked)
    used = raw[:, :, weights.sum(axis=1) > 0]
    from .inputs import quality_mask
    return mapped, quality_mask(mapped, used, q)


def valid_centers(valid, k, low, first, last, level, foreground, left, right):
    from scipy.ndimage import minimum_filter

    valid = valid.copy()
    valid[:,:left]=False
    if right:valid[:,-right:]=False
    if level is not None:
        block = level[low:low+len(valid)]
        valid &= np.isfinite(block) & (block > foreground.threshold)
        valid[:max(0, foreground.top_min-low)] = False
        valid[max(0, len(level)-foreground.bottom_min-low):] = False
    return minimum_filter(valid, k, mode='constant', cval=0)[first-low:last-low]


class InferenceService:
    def __init__(self, experiments):
        self.experiments = experiments
        self.lock = RLock()
        self.active = {}
        self.report_lock = RLock()

    def folder(self, model_id, run_id):
        with connect_database(self.experiments.paths.database) as db:
            projects.require(db, 'experiment', model_id)
        base = self.experiments.folder(model_id) / 'inferences'
        # Reuse the UUID validator without allowing a path supplied by a caller.
        self.experiments.folder(run_id)
        folder = base / run_id
        if (storage.resolved_path(base) != storage.resolved_path(base.parent) / 'inferences'
                or storage.resolved_path(folder) != storage.resolved_path(base) / run_id):
            raise DataError('INFERENCE_NOT_FOUND', '推理任务不存在')
        return folder

    def inspect(self, config, *, check=None, on_file=None, register=True):
        metadata = self.experiments.archive.model_metadata(config.model_id,check=check)
        if metadata['task_type']=='regression' and config.input.kind=='envi':
            raise DataError('INFERENCE_INPUT_INVALID','回归不支持整图染色，请先采样为 CSV 或提供 NPZ、MAT',
                            reason_code='inference_regression_no_envi')
        spec = config.input
        if spec.kind in ('npz', 'csv'):
            stage = metadata['input_stage']
            expected_stage = ('neighborhood_mean' if metadata['neighborhood'] > 1 else 'spectra') if stage == 'roi_images' else stage
            if spec.kind == 'csv' and metadata.get('input_kind') == 'managed_v1' and stage in ('region_aggregate','pixel','region_center'):
                expected_stage = 'spectra'  # inputs are already extracted, one spectrum per row
            if (spec.input_stage != expected_stage or spec.neighborhood != metadata['neighborhood']
                    or spec.kind == 'npz' and spec.evaluation_unit != metadata['evaluation_unit']):
                raise DataError('INFERENCE_STAGE_MISMATCH', '输入阶段、邻域或评价单位与模型训练定义不同；不重复平均或重新拟合预处理',
                                reason_code='inference_input_stage_mismatch')
        elif not supports_envi_staining(metadata):
            raise DataError('INFERENCE_STAGE_MISMATCH', '该模型按光谱样本训练，不能直接冒充整图像元分类模型',
                            reason_code='spectral_model_no_envi_staining')
        else:
            k = envi_window_size(metadata, spec.neighborhood)
        csv_entries = {}
        if spec.kind == 'csv':
            from . import csv_inference
            csv_entries = dict(csv_inference.inputs(self.experiments.paths, spec, check))
            files, excluded = list(csv_entries), []
        else:
            files, excluded = filtered_files(spec, check)
        model_record, model_sources = None, None
        if spec.kind == 'envi' and spec.region and spec.region.mode != 'full':
            model_record = self.experiments.get(config.model_id)
            try:
                model_sources = read_json(self.experiments.artifact(config.model_id, 'sources.json', check=check))
            except (DataError, OSError, ValueError):
                model_sources = None
        manifest, images, applied, csv_inputs = {}, {}, [], []
        for index,path in enumerate(files,1):
            if check:
                check()
            if spec.kind == 'envi':
                from .managed import guard_images
                guard_images(self.experiments.paths, path)
            record_source(path, manifest, check)
            if spec.kind == 'npz':
                npz_values(path, spec, metadata['wavelengths_nm'], check, excluded_ranges_nm=metadata.get('excluded_ranges_nm', ()))
            elif spec.kind == 'csv':
                sidecar = path.with_name('metadata.json')
                if sidecar.is_file():
                    record_source(sidecar, manifest, check)
                counts, provenance = {}, {}
                matrix, _, _, name, values, truth = csv_inference.values(
                    self.experiments.paths, path, csv_entries[path], spec, metadata, check, applied=applied, counts=counts,
                    provenance=provenance)
                counts.update(spectrum_rows=len(matrix), matched_truth_rows=len(truth) if truth is not None else 0)
                del matrix
                csv_inputs.append(dict(name=name, spectrum=values, has_truth=truth is not None, row_counts=counts,
                                       conflict=csv_inference.spectrum_conflict(metadata.get('spectrum'), values)))
                if note := csv_inference.input_note(metadata, csv_entries[path], values, **provenance):
                    csv_inputs[-1]['input_note'] = note
            else:
                dataset, _ = envi_mapping(path, spec, metadata['wavelengths_nm'],
                                          spatial=metadata.get('spatial'),
                                          excluded_ranges_nm=metadata.get('excluded_ranges_nm', ()))
                guard_images(self.experiments.paths, dataset.data_path)
                binary = Path(dataset.data_path).resolve()
                image = file_snapshot(binary, check)
                if register and image['change_time'] is None:
                    # Some filesystems do not expose a change timestamp.
                    record_source(binary, manifest, check)
                    if file_snapshot(binary,check) != image:
                        raise DataError('INFERENCE_SOURCE_CHANGED', 'IMG 在核验期间发生变化。')
                region_info = resolve_envi_region(path, dataset, spec, model_record, model_sources,
                                                  neighborhood=k, check=check, manifest=manifest)
                if region_info and file_snapshot(binary, check) != image:
                    raise DataError('INFERENCE_SOURCE_CHANGED', '原图在子区域核验期间发生变化，请重新审阅。')
                eff_h, eff_w = region_info['shape'] if region_info else dataset.shape[:2]
                images[str(path)] = {'path':str(binary),'snapshot':image,'shape':list(dataset.shape),
                                     **({'region': region_info} if region_info else {})}
                if k > min(eff_h, eff_w):
                    raise DataError('INFERENCE_INPUT_INVALID', '模型要求的邻域大于输入图像尺寸',
                                    reason_code='inference_neighborhood_exceeds_image')
                fg=spec.foreground
                if fg.mode!='none':
                    wave=np.asarray(dataset.wavelengths)*(1000 if spec.wavelength_unit=='um' else 1)
                    if (fg.left_min+fg.right_min>=eff_w or fg.top_min+fg.bottom_min>=eff_h
                            or np.any(np.min(np.abs(wave[:,None]-fg.wavelengths_nm),axis=0)>spec.nearest_tolerance_nm)):
                        raise DataError('INFERENCE_FOREGROUND_INVALID','前景规则的边缘宽度或探测波长与原图不兼容',
                                        reason_code='foreground_incompatible')
            if on_file:
                on_file(index)
        if register and not (spec.kind == 'csv' and spec.table_ids):
            sources = list(manifest) + [item['path'] for item in images.values()]
            storage.for_database(self.experiments.paths.database).add_sources(list(dict.fromkeys(sources)))
        return {'sources': manifest, 'images':images, 'model_sha256': metadata['sha256'], 'files': [str(p) for p in files],
                'excluded_files':excluded,
                **({'csv_inputs': csv_inputs} if csv_inputs else {}),
                **({'input_resampling': applied} if any(applied) else {}),
                'config_sha256':hashlib.sha256(config.model_dump_json().encode()).hexdigest()}

    def _inspect_review(self, config, reviewed, *, check=None, on_file=None, before_claim=False):
        current = self.inspect(config, check=check, on_file=on_file, register=False)
        # Historical reviews hash the entire IMG instead of storing snapshots.
        legacy = 'images' not in reviewed
        ignored = {'sources', 'images'} if legacy else {'sources'}
        # Older reviews predate display counts. Still compare every original binding and file digest.
        if reviewed.get('csv_inputs') and 'row_counts' not in reviewed['csv_inputs'][0]:
            for item in current.get('csv_inputs', []):
                item.pop('row_counts', None)
        if ({k:v for k,v in reviewed.items() if k not in ignored} !=
                {k:v for k,v in current.items() if k not in ignored}
                or any(reviewed['sources'].get(k) != v for k,v in current['sources'].items())):
            raise DataError('INFERENCE_SOURCE_CHANGED', '输入文件、目录成员或模型在审阅后发生变化，请重新核对。')
        extra = set(reviewed['sources']) - set(current['sources'])
        images = {item['path'] for item in current['images'].values()
                  if legacy or item['snapshot']['change_time'] is None}
        if extra != images - set(current['sources']):
            raise DataError('INFERENCE_SOURCE_CHANGED', '推理输入摘要与审阅记录不一致，请重新核对。')
        if extra and before_claim:
            check_sources({path: reviewed['sources'][path] for path in extra}, check)
        return current

    def _transition(self, claim, state, *, publish=None, evidence=None):
        with connect_database(self.experiments.paths.database) as db:
            db.execute('BEGIN IMMEDIATE')
            changed = claim.transition(db, state, publish=publish)
            if changed and publish and state['status'] == 'succeeded' and evidence:
                from .sources import prediction
                prediction(db, claim, state, evidence)
            return changed

    def _finish(self, claim, state, folder, evidence=None):
        try:
            return self._transition(claim, state, evidence=evidence, publish=lambda: write_json(folder / 'status.json', state))
        except Exception:
            # The file may already have been replaced. A failed commit must
            # never release the step or overwrite a committed terminal row.
            logging.getLogger(__name__).warning('INFERENCE_STATUS_PUBLISH_FAILED')
            fallback = dict(state)
            if state['status'] == 'succeeded':
                fallback.update(status='interrupted', error='INFERENCE_INTERRUPTED', finished_at=time())
            return self._transition(claim, fallback)

    def submit(self, owner, config, reviewed, *, claim=None):
        from .inference_dialogue import InferenceApproval
        if (not isinstance(claim, InferenceApproval) or claim.dialogue.service is not self
                or claim.submission.owner != owner or claim.submission.flow != 'inference'):
            raise DataError('INFERENCE_CONFIRMATION_REQUIRED', '请先审阅推理方案，再单独确认推理。')
        submission = claim.submission
        control = submission.request and submission.request.control
        with self.lock:
            with connect_database(self.experiments.paths.database) as db:
                if receipt := claim.receipt(db):
                    return receipt
                claim.check(db)
            run_id = str(uuid4())
            folder = self.folder(config.model_id, run_id)
            self.experiments.acquire_compute()
            worker_claim = None
            staged = []
            status_written = False
            try:
                # Recheck external inputs outside SQLite. The worker repeats this at use.
                try:
                    self._inspect_review(config, reviewed, check=control.check if control else None, before_claim=True)
                except (DataError, OSError, ValueError, KeyError):
                    claim.dialogue._invalidate(owner, claim.snapshot[1])
                    raise
                state = {'run_id': run_id, 'model_id': config.model_id, 'kind': config.input.kind, 'owner_session_id': owner,
                         'project_id': submission.project, 'revision': claim.snapshot[1]['revision'],
                         'status': 'queued', 'phase': 'checking', 'checked_files': 0, 'completed_files': 0, 'total_files': len(reviewed['files']),
                         'completed_rows': 0, 'total_rows': 0, 'started_at': time(), 'finished_at': None, 'error': None}
                with connect_database(self.experiments.paths.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    receipt = claim.receipt(db)
                    if not receipt:
                        revision, review_turn = claim.consume(db, config, reviewed, state)
                        submission.enqueue(db, run_id)
                        worker_claim = InferenceClaim(submission, run_id, revision, state['started_at'], config.model_id, review_turn)
                        from spectrumagent.provenance import Sources, ref
                        Sources(db, submission.project, owner=owner).record(ref('inference_task', run_id),
                            dict(revision=revision, model_sha256=reviewed.get('model_sha256')), private=True)
                if receipt:
                    self.experiments.lock.release()
                    return receipt
                storage.mkdir(folder, parents=True)
                write_json(folder / 'config.json', config.model_dump(mode='json'))
                staged.append(folder / 'config.json')
                write_json(folder / 'review.json', reviewed)
                staged.append(folder / 'review.json')
                write_json(folder / 'status.json', state)
                status_written = True
                self.active[(config.model_id, run_id)] = (owner, Event())
                with projects.bind(submission.project):
                    Thread(target=projects.worker(self._work),
                           args=(config, run_id, reviewed, state, worker_claim, folder), daemon=True).start()
            except BaseException as error:
                self.active.pop((config.model_id, run_id), None)
                try:
                    if worker_claim is not None:
                        failed = isinstance(error, Exception)
                        state.update(status='failed' if failed else 'interrupted', finished_at=time(),
                                     error='INFERENCE_FAILED' if failed else 'INFERENCE_INTERRUPTED')
                        if status_written:
                            self._finish(worker_claim, state, folder)
                        else:
                            with connect_database(self.experiments.paths.database) as db:
                                db.execute('BEGIN IMMEDIATE')
                                settled = worker_claim.transition(db, state)
                                if settled and failed:
                                    reopened = db.execute("""UPDATE inference_draft SET active=1,run_id=NULL,
                                        reviewed_revision=NULL,review_turn=NULL,review_json=NULL
                                        WHERE session_id=? AND run_id=? AND revision=? AND review_turn=?
                                        AND reviewed_revision=revision AND active=0 AND json_extract(document_json,'$.model_id')=?
                                        AND NOT EXISTS (SELECT 1 FROM experiment_confirmation WHERE session_id=? AND flow='inference')""",
                                        (owner, run_id, revision, review_turn, config.model_id, owner))
                                    if reopened.rowcount:
                                        db.execute("""DELETE FROM experiment_result_focus
                                            WHERE session_id=? AND flow='inference' AND model_id=? AND run_id=?""",
                                            (owner, config.model_id, run_id))
                            if settled and failed:
                                for path in staged:
                                    storage.discard_uncommitted(path)
                except Exception:
                    logging.getLogger(__name__).warning('INFERENCE_FAILURE_STATUS_WRITE_FAILED')
                finally:
                    self.experiments.lock.release()
                raise
        return {'inference_run_id': run_id, 'model_id': config.model_id, 'status': 'queued'}

    def _state(self, model_id, run_id, *, recovering=False, observing_owner=None, reading_result=False):
        folder = storage.resolved_path(self.folder(model_id, run_id))
        try:
            status_path = inference_report.archive_path(folder, 'status.json')
            if observing_owner is not None and storage.io_path(status_path).stat().st_size > 256*1024:
                raise ValueError()
            disk = read_json(status_path)
        except (DataError, OSError, ValueError):
            disk = None
        if not isinstance(disk, dict) or disk.get('run_id') != run_id or disk.get('model_id') != model_id:
            disk = None

        with connect_database(self.experiments.paths.database) as db:
            project = projects.current(db)
            row = db.execute("""SELECT session_id,model_id,status,project_id,started_at,state_json,revision
                FROM experiment_inference_task WHERE run_id=?""", (run_id,)).fetchone()
            if row and (row[1] != model_id or row[3] not in (None, project)):
                raise projects.denied()
            sid = row[0] if row else (disk or {}).get('owner_session_id')
            if observing_owner is not None and (sid != observing_owner or not row or row[3] != project):
                raise projects.denied()
            if not isinstance(sid, str) or not db.execute(
                    'SELECT 1 FROM agent_session WHERE id=? AND project_id=?', (sid,project)).fetchone():
                raise projects.denied()
            projects.require(db, 'experiment', model_id)

        if recovering and row and row[2] not in ('queued','running'):
            return None
        started = row[4] if row else None
        def matches(value):
            return (isinstance(value, dict) and value.get('model_id') == model_id and value.get('run_id') == run_id
                    and value.get('owner_session_id', sid if row else None) == sid
                    and value.get('project_id', project) == project
                    and (not row or row[6] is None or value.get('revision', row[6]) == row[6])
                    and (started is None or value.get('started_at') == started)
                    and value.get('status') in ('queued','running','succeeded','failed','cancelled','interrupted'))

        disk = disk if matches(disk) else None
        if not row and not disk:
            raise projects.denied()
        try:
            saved = json.loads(row[5]) if row and row[5] else None
        except ValueError:
            saved = None
        saved = saved if matches(saved) and saved['status'] == row[2] else None
        if disk and saved and disk.get('kind', saved.get('kind')) != saved.get('kind'):
            disk = None
        status = row[2] if row else disk['status']
        live = status in ('queued','running')
        # A terminal receipt wins over a stale progress file. A file written
        # before commit cannot by itself certify success of a claimed run.
        source = saved or {}
        if disk and disk['status'] == status and (live or not saved):
            source = disk
        if (recovering or not row) and live:
            if (disk and disk['status'] in ('failed','cancelled','interrupted')
                    and type(disk.get('finished_at')) in (int, float)
                    and type(disk.get('started_at')) in (int, float)
                    and 0 < disk['started_at'] <= disk['finished_at'] < 253402300799
                    and disk.get('owner_session_id') == sid):
                source, status = disk, disk['status']
            else:
                status = 'interrupted'
        if not row and status == 'succeeded':
            try:
                if not disk.get('finished_at') or disk.get('error'):
                    raise ValueError()
                if not reading_result:
                    self._checked_result(folder, model_id, run_id, disk, legacy=True)
            except (DataError, OSError, KeyError, TypeError, ValueError, AttributeError):
                # Leave the archive untouched. Missing evidence is not a
                # terminal SQLite fact and may be supplied by a later repair.
                if recovering:
                    return None
                status = 'interrupted'

        def timestamp(value):
            return value if type(value) in (int, float) and 0 < value < 253402300799 and isfinite(value) else None

        start = timestamp(started) or timestamp(source.get('started_at')) or 0
        finish = timestamp(source.get('finished_at')) if status not in ('queued','running') else None
        if status == 'interrupted' and not finish:
            finish = time()
        kind = source.get('kind')
        phase = source.get('phase')
        error = source.get('error')
        if not isinstance(error, str) or not error.isascii() or not error.replace('_','').isalnum() or len(error)>80:
            error = None
        if status == 'interrupted':
            error = 'INFERENCE_INTERRUPTED'
        elif status == 'failed':
            error = error or 'INFERENCE_FAILED'
        elif status == 'cancelled':
            error = 'INFERENCE_CANCELLED'
        else:
            error = None
        state = dict(run_id=run_id, model_id=model_id, owner_session_id=sid, status=status,
                     started_at=start, finished_at=finish, error=error,
                     kind=kind if kind in ('csv','npz','envi') else None,
                     phase=phase if phase in ('checking','preparing','predicting','reporting') else 'checking')
        if error in FAILURE_REASONS:
            state['error_reason'] = FAILURE_REASONS[error]
        for field in ('checked_files','completed_files','total_files','completed_rows','total_rows'):
            count = source.get(field)
            if type(count) is int and count >= 0:
                state[field] = count
            elif observing_owner is None:
                state[field] = 0
        if observing_owner is not None:
            # Do not report the public API's compatibility defaults as observed progress.
            if phase != state['phase']:
                state.pop('phase')
        state['cancel_requested'] = live and bool(
            saved and saved.get('cancel_requested') is True or source.get('cancel_requested') is True)
        if status == 'succeeded' and source.get('result_sha256'):
            state['result_sha256'] = source['result_sha256']
        if reading_result:
            # _saved_result verifies the full manifest immediately, using this same receipt.
            state['legacy'] = not row
            if not row:
                state.update(kind=disk.get('kind'), total_files=disk.get('total_files'))
        elif status == 'succeeded' and row and observing_owner is None:
            try:
                result = read_json(inference_report.archive_path(folder, 'result.json'))
                if (result.get('model_id') != model_id or result.get('run_id') != run_id or not result.get('files')
                        or state.get('result_sha256') and inference_report.result_digest(result) != state['result_sha256']):
                    raise ValueError()
            except (DataError, OSError, ValueError, AttributeError, TypeError):
                state['error'] = 'INFERENCE_RESULT_NEEDS_REVIEW'
        if recovering and row:
            state['revision'] = row[6]
        return state

    def observe(self, owner, model_id, run_id, *, bounded=False):
        """Session-only observation. No report generation, recovery or focus change."""
        from spectrumagent.agent.workflow_rules import task_phase
        with self.lock:
            state = self._state(model_id, run_id, observing_owner=owner)
            active = self.active.get((model_id, run_id))
            if active and active[0] != owner:
                raise projects.denied()
            cancel = state['cancel_requested'] or bool(active and active[1].is_set())
            status = task_phase(state['status'], cancel)
        summary = dict(status=status)
        if status in ('failed', 'interrupted', 'cancelled'):
            summary['error'] = state['error'] if state['error'] in FAILURE_REASONS else 'INFERENCE_FAILED'
        if bounded:
            summary['worker'] = bool(active and (not cancel or active[1].is_set()))
        if status in ('queued', 'running', 'cancel_requested'):
            if 'phase' in state:
                summary['phase'] = state['phase']
            for key, total in (('checked_files', 'total_files'), ('completed_files', 'total_files'),
                               ('completed_rows', 'total_rows')):
                if state.get(total) and key in state and state[key] <= state[total]:
                    summary.update({key: state[key], total: state[total]})
        elif status == 'succeeded':
            try:
                folder = storage.resolved_path(self.folder(model_id, run_id))
                if bounded and (not state.get('result_sha256') or storage.io_path(
                        inference_report.archive_path(folder, 'result.json')).stat().st_size > 8*1024*1024):
                    raise ValueError()
                result = self._checked_result(folder, model_id, run_id, state)
                rows = result['files']
                if bounded and len(rows)>1024:
                    raise ValueError()
                for index, item in enumerate(rows):
                    if (item['file_index'] != index or
                            any(type(item[k]) is not int or item[k] < 0 for k in ('classified', 'excluded', 'total'))
                            or item['classified'] + item['excluded'] != item['total']):
                        raise ValueError()
                    name = f'{index}.npz'
                    path = inference_report.archive_path(folder, name)
                    if (not result['artifacts'][name]['sha256'] or not storage.io_path(path).is_file()
                            or storage.io_path(path).stat().st_size != result['artifacts'][name]['bytes']):
                        raise ValueError()
                from .inference_presentation import prediction_summary
                summary.update(result_verified=True, prediction_summary=prediction_summary(result),
                               file_count=len(rows), evaluated=(result.get('metrics') or {}).get('n',0),
                               predictions=sum(r['classified'] for r in rows),
                               excluded=sum(r['excluded'] for r in rows))
            except (DataError, OSError, ValueError, KeyError, TypeError, AttributeError):
                summary['result_verified'] = False
        return summary

    def status(self, model_id, run_id, owner=None):
        with self.lock:
            return self._public_state(self._state(model_id, run_id), owner)

    def _public_state(self, value, owner=None):
        with self.lock:
            model_id, run_id = value['model_id'], value['run_id']
            sid = value.pop('owner_session_id')
            value.pop('result_sha256', None)
            active = self.active.get((model_id,run_id))
            live = bool(active and active[0] == sid and value['status'] in ('queued','running'))
            value['cancel_requested'] = (value['status'] in ('queued','running')
                                         and bool(value.get('cancel_requested') or live and active[1].is_set()))
            value['can_cancel'] = live and sid == owner and not value['cancel_requested']
        end = value['finished_at'] or (time() if live else value['started_at'])
        value['elapsed_seconds'] = max(0, end - value['started_at']) if value['started_at'] else 0
        return value

    def has_active(self, owner):
        with self.lock:
            return any(session_id == owner for session_id, _ in self.active.values())

    def cancel(self, owner, model_id, run_id, *, guard=None):
        with self.lock:
            state = self._state(model_id, run_id)
            active = self.active.get((model_id, run_id))
            if state['owner_session_id'] != owner or active and active[0] != owner:
                raise DataError('INFERENCE_OWNER_MISMATCH', '只能取消本会话提交的推理任务')
            if active and not active[1].is_set() and state['status'] in ('queued','running'):
                with connect_database(self.experiments.paths.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    if guard:
                        guard(db, state)
                    changed = db.execute("""UPDATE experiment_inference_task
                        SET state_json=json_set(state_json,'$.cancel_requested',json('true'))
                        WHERE run_id=? AND model_id=? AND session_id=? AND project_id=? AND started_at=?
                        AND json_valid(state_json) AND coalesce(json_extract(state_json,'$.cancel_requested'),0)=0
                        AND status IN ('queued','running')""",
                        (run_id, model_id, owner, projects.current(db), state['started_at']))
                if changed.rowcount:
                    active[1].set()
            return self.status(model_id, run_id, owner)

    def recover(self):
        database = self.experiments.paths.database
        with connect_database(database) as db:
            project_ids = ([r[0] for r in db.execute('SELECT id FROM project')] if projects._maintenance.get()
                           else [projects.current(db)])
        # Restrict even the startup scan to the owning project's archive root.
        with projects.maintenance(enabled=False):
            for project in project_ids:
                with projects.bind(project):
                    with connect_database(database) as db:
                        pending = set(db.execute("""SELECT model_id,run_id FROM experiment_inference_task t
                            JOIN agent_session s ON s.id=t.session_id WHERE s.project_id=?
                            AND (t.project_id IS NULL OR t.project_id=?) AND t.status IN ('queued','running')""",
                            (project, project)))
                    try:
                        for model in self.experiments.archive.folders():
                            pending.update((model.name, path.parent.name) for path in _status_files(model))
                    except (OSError, DataError):
                        logging.getLogger(__name__).warning('INFERENCE_ARCHIVE_SCAN_INCOMPLETE')
                    for model_id, run_id in pending:
                        try:
                            with self.lock:
                                if (model_id, run_id) in self.active:
                                    continue
                                from spectrumagent.execution_owner import may_be_active
                                with connect_database(database) as db:
                                    saved = db.execute('SELECT executor FROM experiment_inference_task WHERE run_id=?',
                                                       (run_id,)).fetchone()
                                if saved and may_be_active(saved[0]):
                                    continue
                                state = self._state(model_id, run_id, recovering=True)
                                if state and run_id in restore_tasks(database, [state]) and state['status']=='interrupted':
                                    self._mark_interrupted(state, project)
                        except (DataError, OSError, ValueError, KeyError, TypeError):
                            logging.getLogger(__name__).warning('INFERENCE_ARCHIVE_NEEDS_REVIEW')

    def _mark_interrupted(self, state, project):
        # Only repair the matching live snapshot. Never replace malformed
        # evidence, other owners' files or a terminal archive.
        folder = storage.resolved_path(self.folder(state['model_id'],state['run_id']))
        path = inference_report.archive_path(folder, 'status.json')
        try:
            previous = read_json(path)
        except (FileNotFoundError, ValueError):
            return
        if (isinstance(previous, dict) and previous.get('status') in ('queued','running')
                and previous.get('project_id', project) == project
                and previous.get('revision', state.get('revision')) == state.get('revision')
                and all(previous.get(key) == state[key] for key in ('run_id','model_id','owner_session_id','started_at','kind'))):
            previous.update(status='interrupted', finished_at=state['finished_at'], error='INFERENCE_INTERRUPTED')
            write_json(path, previous)

    def history_states(self, model_id):
        model = self.experiments.folder(model_id)
        with connect_database(self.experiments.paths.database) as db:
            projects.require(db, 'experiment', model_id)
            runs = {r[0] for r in db.execute("""SELECT run_id FROM experiment_inference_task t
                JOIN agent_session s ON s.id=t.session_id WHERE model_id=? AND s.project_id=?
                AND (t.project_id IS NULL OR t.project_id=s.project_id)""", (model_id, projects.current(db)))}
        try:
            runs.update(path.parent.name for path in _status_files(model))
        except OSError:
            logging.getLogger(__name__).warning('INFERENCE_ARCHIVE_SCAN_INCOMPLETE')
        for run_id in runs:
            try:
                yield self._state(model_id, run_id)
            except (DataError, OSError, ValueError):
                continue

    def history(self, model_id):
        rows = [self._public_state(state) for state in self.history_states(model_id)]
        return sorted(rows, key=lambda row: (row['started_at'],row['run_id']), reverse=True)[:20]

    @worker_context()
    def _work(self, config, run_id, reviewed, state, claim, folder):
        evidence = None
        with self.lock:
            active = self.active.get((config.model_id, run_id))
            if not active or active[0] != claim.submission.owner:
                return
            cancel = active[1]
        last_update = 0.
        def check():
            if cancel.is_set():
                raise DataError('INFERENCE_CANCELLED', '推理已在数据批次边界取消')

        def progress(**fields):
            nonlocal last_update
            check()
            phase_changed = fields.get('phase',state['phase']) != state['phase']
            if state['status'] == 'queued':
                if not self._transition(claim, {**state, 'status':'running'}):
                    raise DataError('INFERENCE_INTERRUPTED', '原推理任务已结束。')
            state.update(status='running', **fields)
            now = monotonic()
            checked = fields.get('checked_files')
            if phase_changed or now-last_update>=.15 or checked in (1,state['total_files']):
                write_json(folder / 'status.json', state)
                last_update = now

        def verify_image(info, fallback_digest=None):
            binary = info['path']
            try:
                matches = file_snapshot(binary,check) == info['snapshot']
                if matches and fallback_digest and info['snapshot']['change_time'] is None:
                    matches = sha256(binary,check) == fallback_digest
            except OSError:
                matches = False
            if not matches:
                raise DataError('INFERENCE_SOURCE_CHANGED', 'IMG 在审阅后或读取期间发生变化，请重新核对。')

        try:
            claim.start(claim=True, cancelled=cancel)
            claim.start(cancelled=cancel)
            progress(phase='checking')
            current = self._inspect_review(config, reviewed, check=check,
                                           on_file=lambda count:progress(checked_files=count))
            sources = dict(current['sources'])
            images = current['images']
            check()
            model = self.experiments.archive.load_model(config.model_id,check=check)
            spatial = None
            if config.input.kind == 'envi' and model.config.train.kind == 'managed_v1':
                spatial = self.experiments.archive.managed_evidence(config.model_id, check=check)['spatial']
            model.config = model.config.model_copy(update={'class_colors': model_colors(self.experiments.paths.database, model.config)})
            check()
            rows, evaluated, predictions = [], [], []
            model_info = model.config.model_dump(mode='json', include={
                'task_type','target_name','target_unit','classes','preprocessing','wavelengths_nm','resample_method','excluded_ranges_nm'})
            task_type = model_info.setdefault('task_type', 'classification')
            regression = task_type == 'regression'
            relative = inference_report.relative_paths(current['files'],config.input.paths or current['files'])
            with threadpool_limits(limits=2):
                for index, value in enumerate(current['files']):
                    progress(phase='predicting', completed_files=index, completed_rows=0, total_rows=0)
                    path = Path(value)
                    name = path.name
                    if config.input.kind != 'envi':
                        identifiers, records, truth = (), (), None
                        if config.input.kind == 'csv':
                            from . import csv_inference
                            table_id = config.input.table_ids[index] if config.input.table_ids else None
                            X, records, identifiers, name, _, truth = csv_inference.values(
                                self.experiments.paths, path, table_id, config.input, model_info, check)
                        else:
                            X = npz_values(path, config.input, model.config.wavelengths_nm, check, **model.config.mask_options)
                        responses = []
                        for start in range(0, len(X), 8192):
                            progress(completed_rows=start, total_rows=len(X))
                            responses.append(model.decision_function(X[start:start+8192], model.config.wavelengths_nm))
                        responses = np.concatenate(responses)
                        prediction = model.classes_[responses.argmax(axis=1)] if len(model.classes_) else responses[:,0]
                        if regression:
                            predictions.append((prediction, truth))
                        if truth is not None:
                            evaluated.append((truth, prediction))
                        save_arrays(folder / f'{index}.npz', check=check, prediction=prediction, responses=responses,
                                    **({'truth': truth} if truth is not None else {}))
                        with storage.atomic_output(folder / f'{index}.csv', kind='INFERENCE_CSV', encoding='utf-8-sig', newline='') as stream:
                            writer = csv.writer(CheckedStream(stream,check))
                            scores = [f'response_{int(label)}' for label in model.classes_] if config.input.kind == 'csv' else []
                            if regression:
                                writer.writerow([*identifiers, 'index', 'prediction', 'target_name', 'target_unit',
                                                 *(['measured', 'residual'] if truth is not None else [])])
                                for i, v in enumerate(prediction):
                                    writer.writerow([*(records[i].get(k) for k in identifiers), i, float(v),
                                                     model.config.target_name, model.config.target_unit,
                                                     *([truth[i], v-truth[i]] if truth is not None else [])])
                            else:
                                writer.writerow([*identifiers, 'index', 'class_id', 'class_name', *scores,
                                                 *(['true_class'] if truth is not None else [])])
                                for i, label in enumerate(prediction):
                                    writer.writerow([*(records[i].get(key) for key in identifiers),
                                                     i, int(label), model.config.classes[int(label)],
                                                     *(responses[i] if scores else ()),
                                                     *([model.config.classes[int(truth[i])]] if truth is not None else [])])
                        excluded, total = 0, len(prediction)
                    else:
                        info = images[value]
                        binary = info['path']
                        verify_image(info)
                        if binary not in sources:
                            record_source(binary,sources,check)
                        original = reviewed['sources'].get(binary)
                        if original and original['sha256'] != sources[binary]['sha256']:
                            raise DataError('INFERENCE_SOURCE_CHANGED', 'IMG 内容与审阅时的摘要不同。')
                        verify_image(info)
                        prediction, excluded, total, image_info = self._image(
                            path, config.input, model, folder, index, progress, check, region_info=info.get('region'), **({'spatial':spatial} if spatial else {}))
                        verify_image(info,sources[binary]['sha256'])
                        check_sources({value:sources[value]},check)
                    rows.append({'file_index': index, 'name': name, 'relative_path': name if config.input.kind=='csv' and config.input.table_ids else relative[index], 'classified': len(prediction), 'excluded': excluded, 'total': total,
                                 'counts': {str(label): int((prediction == label).sum()) for label in model.classes_}})
                    if regression:
                        rows[-1]['prediction_mean'] = float(prediction.mean())
                    if config.input.kind=='envi':
                        rows[-1].update(image_info)
                    progress(completed_files=index+1, completed_rows=state['total_rows'])
            progress(phase='reporting')
            write_json(folder / 'sources.json', sources)
            score_definition = getattr(model, 'score_definition', SCORE_DEFINITIONS['plsda'])
            train_meta = {
                'input_stage': getattr(model.config.train, 'input_stage', 'roi_images'),
                'evaluation_unit': model.config.train.evaluation_unit,
                **({'region_sampling': region_description(
                    model.config.train.region_method, model.config.train.erosion_radius)}
                   if getattr(model.config.train, 'region_method', None) else {}),
            }
            training_unit_note = region_pixel_inference_note(train_meta, config.input.neighborhood) if config.input.kind == 'envi' else None
            result = {'run_id': run_id, 'model_id': config.model_id, 'kind': config.input.kind,
                      'created_at': datetime.now(timezone.utc).isoformat(), 'model_sha256': current['model_sha256'],
                      'classes': {str(label): name for label, name in model.config.classes.items()}, 'files': rows,
                      'colors': {key:'#%02x%02x%02x' % color for key,color in class_palette(model.classes_, model.config.classes, model.config.class_colors).items()},
                      'background_colors': {key:'#%02x%02x%02x' % color for key,color in BACKGROUND_COLORS.items()}
                      if config.input.kind == 'envi' else None,
                      'evaluation_unit': config.input.evaluation_unit if config.input.kind=='csv' else model.config.train.evaluation_unit,
                      'score_definition': score_definition,
                      'foreground': config.input.foreground.model_dump(mode='json') if config.input.kind=='envi' else None,
                      'region': (config.input.region.model_dump(mode='json')
                                 if config.input.kind == 'envi' and config.input.region and config.input.region.mode != 'full' else None),
                      'excluded_files': current['excluded_files'],
                      **({'training_unit_note': training_unit_note} if training_unit_note else {}),
                      'task_type': task_type, 'note': SCORE_NOTES[score_definition]}
            if config.input.kind == 'envi':
                result['note'] += '未分类像元含边界、质量或已声明前景规则排除，均不代表已识别背景或未知类。'
            result['note'] += ''.join(dict.fromkeys(info['input_note'] for info in current.get('csv_inputs', [])
                                                    if info.get('input_note')))
            if evaluated:
                from .report import metrics
                actual, estimates = (np.concatenate(parts) for parts in zip(*evaluated))
                result['metrics'] = metrics(actual, estimates, model.config.classes, [])
                result['metrics'].update(purpose='prediction', evaluation_unit='spectrum')
                result['note'] += f'仅按有匹配真值的 {len(actual)} 条光谱评价，未核实与训练集独立。'
            else:
                result['note'] += '无匹配真值，仅展示预测结果。'
            if regression:
                with storage.atomic_output(folder/'predictions.csv',kind='INFERENCE_CSV',encoding='utf-8-sig',newline='') as stream:
                    writer=csv.writer(CheckedStream(stream,check))
                    writer.writerow(['file_index','index','prediction','target_name','target_unit',
                                     *(['measured','residual'] if evaluated else [])])
                    for idx, (y, measured) in enumerate(predictions):
                        check()
                        for i,v in enumerate(y):
                            pair = (measured[i],v-measured[i]) if measured is not None else ('','')
                            writer.writerow([idx,i,v,model.config.target_name,model.config.target_unit,
                                             *(pair if evaluated else ())])
                y=np.concatenate([values for values, _ in predictions])
                result.update(target_name=model.config.target_name, target_unit=model.config.target_unit,
                    distribution=dict(n=len(y),min=float(y.min()),max=float(y.max()),mean=float(y.mean()),std=float(y.std()),
                                      **dict(zip(['p5','median','p95'],np.percentile(y,[5,50,95]).tolist()))))
            if config.input.kind != 'envi':
                values = getattr(model.config.train, 'spectrum', None)
                result['model_spectrum'] = values.model_dump(mode='json') if values else None
            if config.input.kind == 'csv':
                methods = current.get('input_resampling', [None]*len(rows))
                for row, method, info in zip(rows, methods, current['csv_inputs']):
                    row.update(info)
                    if info['conflict']:
                        result['note'] += f" {row['name']} 与模型的{info['conflict']}不一致，未自动转换。"
                    row['input_resampling'] = method
                result['note'] += '输入重采样：' + inference_report.resampling_label(methods)
            if config.input.kind != 'envi':
                with storage.atomic_output(folder/'report.html', kind='INFERENCE_REPORT', encoding='utf-8') as stream:
                    stream.write(inference_report.spectra_html(result))
            result['artifacts'] = {path.name: {'sha256': sha256(path,check), 'bytes': path.stat().st_size}
                                   for path in storage.io_path(folder).iterdir() if path.is_file()
                                   and path.name not in {'status.json', 'result.json'} and not path.name.endswith('.tmp')}
            for info in images.values():
                verify_image(info,sources[info['path']]['sha256'])
            if config.input.kind == 'csv':
                files = [path for path, _ in csv_inference.inputs(self.experiments.paths, config.input, check)]
                excluded = []
            else:
                files, excluded = filtered_files(config.input,check)
            if [str(path) for path in files]!=current['files'] or excluded!=current['excluded_files']:
                raise DataError('INFERENCE_SOURCE_CHANGED', '推理期间输入目录成员发生变化。')
            check_sources(sources if config.input.kind=='csv' else {key:sources[key] for key in current['files']},check)
            self.experiments.artifact(config.model_id, 'model.joblib',check=check)
            check()
            if config.input.kind=='envi':
                try:
                    inference_report.build_report(storage.resolved_path(folder), result, config.model_dump(mode='json'),
                                                  current['files'], check)
                except (OSError, DataError) as error:
                    if isinstance(error,DataError) and error.code=='INFERENCE_CANCELLED':
                        raise
                    # The comparison is derived and may be retried after the numerical result is saved.
                    logging.getLogger(__name__).warning('INFERENCE_REPORT_NOT_GENERATED')
            check()
            write_json(folder / 'result.json', result)
            digest = inference_report.result_digest(json.loads(json.dumps(result)))
            from .sources import prediction_inputs
            evidence = (result['model_sha256'], prediction_inputs(config.input, current, sources))
            state.update(status='succeeded', finished_at=time(), result_sha256=digest)
        except Exception as error:
            code = error.code if isinstance(error, DataError) else 'INFERENCE_FAILED'
            state.update(status='cancelled' if code == 'INFERENCE_CANCELLED' else 'failed', error=code, finished_at=time())
            if code in FAILURE_REASONS:
                state['error_reason'] = FAILURE_REASONS[code]
        finally:
            try:
                with self.lock:
                    if state['status'] in ('running','queued'):
                        state.update(status='interrupted', error='INFERENCE_INTERRUPTED', finished_at=time())
                    # Only check() can acknowledge cancellation. A late event after
                    # the last checkpoint cannot replace the computed verdict.
                    self._finish(claim, state, folder, evidence)
            finally:
                with self.lock:
                    self.active.pop((config.model_id, run_id), None)
                self.experiments.lock.release()

    def _image_context(self,dataset,spec,target,progress):
        height, width = dataset.shape[:2]
        wave=np.asarray(dataset.wavelengths)*(1000 if spec.wavelength_unit=='um' else 1)
        preview_ids=np.abs(wave[:,None]-np.asarray([target[-1],target[len(target)//2],target[0]])).argmin(axis=0)
        preview=np.empty((height,width,3),np.float32)
        foreground=spec.foreground
        level=np.empty((height,width),np.float32) if foreground.mode!='none' else None
        if level is not None:
            ids = probe_channels(wave, foreground, spec.nearest_tolerance_nm)
        for first in range(0,height,32):
            last=min(first+32,height)
            progress(phase='preparing',completed_rows=first,total_rows=height)
            raw=dataset.read_region(first,last,0,width)
            preview[first:last]=raw[:,:,preview_ids].astype(np.float32)
            if level is not None:
                level[first:last] = brightness(raw, ids, dataset)
        left, right = side_widths(level, foreground, width)
        # Display-only stretch; these values never enter classifier or mask decisions.
        display=preview[:,left:width-right if right else width]
        low,high=np.nanpercentile(display,[2,99.7],axis=(0,1))
        rgb=np.uint8(np.nan_to_num(np.clip((preview-low)/np.maximum(high-low,1),0,1))*255)
        return level,left,right,rgb,wave[preview_ids].tolist()

    def _image(self, path, spec, model, folder, index, progress, check, *, region_info=None, spatial=None):
        from .managed import guard_images, digest
        from .csv_training import _axis_replay, _replay_spectra
        train = model.config.train
        if model.config.task_type == 'regression':
            raise DataError('INFERENCE_INPUT_INVALID', '回归不支持整图染色。', reason_code='inference_regression_no_envi')
        if train.kind == 'managed_v1':
            if (not spatial or spatial['binding'] != train.binding or spatial['window'] != train.neighborhood
                    or spatial['operations'] != train.operations or spatial['boundary'] != 'full_window_only'
                    or spatial['preprocessing'] != digest(model.config.model_dump(mode='json')['preprocessing'])):
                raise DataError('INFERENCE_STAGE_MISMATCH', '模型与已归档的空间依据不匹配。',
                                reason_code='inference_spatial_mismatch')
            guard_images(self.experiments.paths, path)
        dataset, weights = envi_mapping(path, spec, model.config.wavelengths_nm, spatial=spatial,
                                        **model.config.mask_options)
        if spatial:
            guard_images(self.experiments.paths, dataset.data_path)
            operations = _axis_replay(np.asarray(spatial['axis_nm']), np.asarray(model.config.wavelengths_nm),
                                      spatial['operations'])
        if region_info:
            dataset = EnviWindow(dataset, region_info)
        height, width = dataset.shape[:2]
        k, q = spec.neighborhood or train.neighborhood, spec.quality
        radius = k // 2
        level,left,right,preview,preview_waves=self._image_context(dataset,spec,model.config.wavelengths_nm,progress)
        preview_image=Image.fromarray(preview)
        preview_image.thumbnail((1200,1200),Image.Resampling.NEAREST)
        with storage.atomic_output(folder/f'{index}_input.png',kind='INFERENCE_PREVIEW') as stream:
            preview_image.save(CheckedStream(stream,check),format='PNG')
        reasons = exclusion_map(height, width, radius, level, spec.foreground, left, right)
        progress(phase='predicting',completed_rows=0,total_rows=height)
        labels, accepted = np.zeros((height, width), np.int64), np.zeros((height, width), bool)
        for first in range(0, height, 32):
            last = min(first+32, height)
            low, high = max(0, first-radius), min(height, last+radius)
            mapped, valid = quality_block(dataset, weights, q, low, high, width, masked=bool(model.config.mask_options))
            safe = valid_centers(valid, k, low, first, last, level, spec.foreground, left, right)
            if not safe.any():
                progress(completed_rows=last, total_rows=height)
                continue
            padded = np.pad(mapped, ((radius, radius), (radius, radius), (0, 0)))
            total = np.zeros((last-first, width, mapped.shape[-1]), np.float64)
            for dr in range(-radius, radius+1):
                for dc in range(-radius, radius+1):
                    r, c = first-low+radius+dr, radius+dc
                    total += padded[r:r+last-first, c:c+width]
            X = total[safe] / k**2
            X = _replay_spectra(X / spatial['divisor'], operations) if spatial else X.astype(np.float32)
            predictions = []
            kept = np.empty(len(X), bool)
            for start in range(0, len(X), 8192):
                progress(completed_rows=first, total_rows=height)
                chunk = slice(start, start+8192)
                values, valid_rows = model.predict_pixels(X[chunk], model.config.wavelengths_nm)
                kept[chunk] = valid_rows
                predictions.append(values)
            safe[safe] = kept
            labels[first:last][safe] = np.concatenate(predictions)
            accepted[first:last] = safe
            progress(completed_rows=last, total_rows=height)
        reasons[accepted]=0
        extra = ({'crop_box': np.asarray(dataset.bounds, dtype=np.int64),
                  'full_shape': np.asarray(dataset.full_shape[:2], dtype=np.int64)} if region_info else {})
        save_arrays(folder / f'{index}.npz', check=check, prediction_map=labels, valid_mask=accepted, exclusion_reason=reasons, **extra)
        palette = class_palette(model.classes_, model.config.classes, model.config.class_colors)
        image = classification_preview(labels, accepted, reasons, palette)
        with storage.atomic_output(folder/f'{index}.png',kind='INFERENCE_MAP') as stream:
            image.save(CheckedStream(stream,check),format='PNG')
        counts={name:int((reasons==code).sum()) for code,name in ((1,'brightness'),(2,'side_edges'),(3,'quality_or_neighborhood'),(4,'image_boundary'))}
        return labels[accepted], int((~accepted).sum()), height*width, {'shape':[height,width],'edges':{'left':left,'right':right,
                'top':getattr(spec.foreground,'top_min',0),'bottom':getattr(spec.foreground,'bottom_min',0)},
                'neighborhood':k,
                **({'region': region_info} if region_info else {}),
                'exclusion_counts':counts,'preview_wavelengths_nm':preview_waves}

    def _checked_result(self, folder, model_id, run_id, state, *, legacy=False, verified_bytes=None):
        result = read_json(inference_report.archive_path(folder,'result.json'))
        if (result.get('run_id') != run_id or result.get('model_id') != model_id
                or not result.get('files') or not isinstance(result['files'], list)
                or state.get('kind') and result.get('kind') != state['kind']
                or state.get('total_files') and len(result['files']) != state['total_files']):
            raise ValueError()
        digest = state.get('result_sha256')
        if digest:
            if digest != inference_report.result_digest(result):
                raise ValueError()
        if legacy or not digest:
            # Older workers did not pin the result digest. Require the
            # archived configuration, model and ordered output manifest.
            config = inference_report.verified_json(folder, result, 'config.json', verified_bytes=verified_bytes)
            model = self.experiments.get(model_id)
            if (config['model_id'] != model_id or config['input']['kind'] != result['kind']
                    or not result.get('model_sha256') or result['model_sha256'] != model['model_sha256']):
                raise ValueError()
            for index, item in enumerate(result['files']):
                name = f'{index}.npz'
                if item['file_index'] != index or not result['artifacts'][name]['sha256']:
                    raise ValueError()
                path = inference_report.archive_path(folder, name)
                if storage.io_path(path).stat().st_size != result['artifacts'][name]['bytes']:
                    raise ValueError()
        return result

    def _saved_result(self, folder, model_id, run_id, verified_bytes=None):
        state = self._state(model_id,run_id,reading_result=True)
        if state['status'] != 'succeeded' or state.get('error'):
            raise DataError('INFERENCE_NOT_READY', '推理尚未成功完成')
        try:
            return self._checked_result(folder, model_id, run_id, state, legacy=state['legacy'],
                                        verified_bytes=verified_bytes)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise DataError('INFERENCE_ARTIFACT_CHANGED', '原推理结果缺失或与任务不符，请核对归档。') from None

    def result(self, model_id, run_id):
        folder = storage.resolved_path(self.folder(model_id,run_id))
        result = self._saved_result(folder,model_id,run_id)
        if result.get('kind')=='envi' and any('relative_path' not in row for row in result['files']):
            config, files = inference_report.archived_inputs(folder,result)
            for row, path in zip(result['files'],inference_report.relative_paths(files,config['input']['paths'])):
                row.setdefault('relative_path',path)
        return result

    def artifact(self, model_id, run_id, name):
        folder = storage.resolved_path(self.folder(model_id,run_id))
        result = self._saved_result(folder,model_id,run_id)
        item = result['artifacts'].get(name)
        path = inference_report.archive_path(folder,name)
        physical = storage.io_path(path)
        if not item or not physical.is_file() or sha256(physical) != item['sha256']:
            raise DataError('INFERENCE_ARTIFACT_CHANGED', '推理产物缺失或校验失败')
        return path

    def plot(self, model_id, run_id, index, kind='prediction'):
        if kind not in {'prediction','input'}:
            raise DataError('INFERENCE_ARTIFACT_CHANGED','不支持的预览类型')
        name=f'{index}.png' if kind=='prediction' else f'{index}_input.png'
        data = storage.io_path(self.artifact(model_id, run_id, name)).read_bytes()
        if len(data) > 4*1024*1024:
            raise DataError('INFERENCE_RESULT_TOO_LARGE', '分类预览超过显示上限')
        return {'png_base64': base64.b64encode(data).decode('ascii')}

    def _ensure_report(self, folder, result):
        with self.report_lock:
            cached = inference_report.report_cache(folder,result)
            if cached is not None:
                return cached
            config, files = inference_report.archived_inputs(folder,result)
            return inference_report.build_report(folder,result,config,files)

    @staticmethod
    def _verify_report(folder, items):
        name = inference_report.REPORT
        if name not in items:
            raise DataError('INFERENCE_REPORT_UNAVAILABLE', '此历史预测没有保存 HTML 报告。')
        try:
            path = storage.io_path(inference_report.archive_path(folder,name))
            inference_report.verify_digest(sha256(path),path.stat().st_size,items[name])
        except (OSError,KeyError,TypeError) as error:
            raise DataError('INFERENCE_ARTIFACT_CHANGED', '对比报告缺失或校验失败') from error

    def _comparison(self, owner, folder, result, items):
        if owner and result.get('kind') == 'envi' and result.get('task_type') == 'classification':
            from .vote_archive import RegionVotes
            return RegionVotes(self).comparison(owner, folder, result, items)
        return inference_report.REPORT, {}

    def prepare_report(self, model_id, run_id, *, owner=None):
        folder = storage.resolved_path(self.folder(model_id,run_id))
        result = self._saved_result(folder,model_id,run_id)
        items = self._ensure_report(folder,result) if result['kind']=='envi' else result['artifacts']
        self._verify_report(folder,items)
        name, derived = self._comparison(owner, folder, result, items)
        if owner and derived:
            from spectrumagent.provenance import Sources, ref, Use
            from .vote_archive import scope
            with connect_database(self.experiments.paths.database) as db:
                db.execute('BEGIN IMMEDIATE')
                project, _, parent = scope(db, owner, model_id, run_id)
                Sources(db, project, owner=owner).record(
                    ref('inference_report', run_id, derived[name]['sha256']), dict(parent=parent),
                    [Use('result', ref('experiment_result', run_id))], private=True)
        if derived:
            return {'ready':True, 'report_sha256':derived[name]['sha256']}
        return {'ready':True}

    def export(self, model_id, run_id, *, output=None, owner=None, model_report=None):
        folder = storage.resolved_path(self.folder(model_id,run_id))
        verified = {}
        result = self._saved_result(folder,model_id,run_id,verified)
        artifacts = result['artifacts']
        report_name = inference_report.REPORT
        if result.get('kind')=='envi':
            with self.report_lock:
                report_items = inference_report.report_cache(folder,result) or {}
            if artifacts.keys() & report_items.keys():
                raise DataError('INFERENCE_ARTIFACT_CHANGED', '对比报告和原推理产物重名')
            if owner and report_items:
                self._verify_report(folder,report_items)
            report_name, derived = self._comparison(owner, folder, result, report_items)
            if derived:
                if artifacts.keys() & (derived.keys() | {inference_report.REPORT}):
                    raise DataError('INFERENCE_ARTIFACT_CHANGED', '对比报告和原推理产物重名')
                report_items = {**report_items, **derived}
                report_items.pop(inference_report.REPORT,None)
            artifacts = {**artifacts, **report_items}
        target = output if output is not None else BytesIO()
        paths = inference_report.export_paths(folder,artifacts)
        summary = None
        if owner and model_report and result.get('kind') == 'csv':
            if 'B-model-report.html' in artifacts:
                raise DataError('INFERENCE_ARTIFACT_CHANGED', '预测文件与模型报告重名')
            summary = model_report(result)
        with ZipFile(target,'w',compression=ZIP_DEFLATED) as archive, ThreadPoolExecutor(max_workers=8) as readers:
            archive.writestr('result.json',json.dumps(result,ensure_ascii=False,indent=2))
            if summary:
                archive.writestr('B-model-report.html', summary)
            # Read small files in bounded batches (at most 16 MiB). Large
            # members still stream into the ZIP even if their size is unknown.
            while batch := list(islice(paths,16)):
                pending = {}
                for name, path in batch:
                    if name in ('result.json','status.json',inference_report.MANIFEST):
                        raise DataError('INFERENCE_ARTIFACT_CHANGED', '推理产物名称不合法')
                    item = artifacts[name]
                    size = item.get('bytes')
                    if name not in verified and isinstance(size,int) and 0<=size<=_EXPORT_BLOCK:
                        pending[name] = readers.submit(_read_small_export_file,path,item)
                for name, path in batch:
                    member = ZipInfo(inference_report.REPORT if name == report_name else name)
                    member.compress_type = ZIP_DEFLATED if path.suffix.lower() in ('.json','.csv','.html') else ZIP_STORED
                    if name in verified:
                        archive.writestr(member,verified.pop(name))
                        continue
                    if name in pending:
                        archive.writestr(member,pending[name].result())
                        continue
                    digest, size = hashlib.sha256(), 0
                    try:
                        with storage.io_path(path).open('rb') as source, archive.open(member,'w',force_zip64=True) as destination:
                            while block := source.read1(_EXPORT_BLOCK):
                                digest.update(block)
                                size += len(block)
                                destination.write(block)
                        inference_report.verify_digest(digest.hexdigest(),size,artifacts[name])
                    except (OSError,KeyError,TypeError) as error:
                        raise DataError('INFERENCE_ARTIFACT_CHANGED', '推理产物缺失或校验失败') from error
        return target.getvalue() if output is None else None
