"""Versioned, data-only automatic annotation plans. No draft or label writes."""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Annotated, Callable, Literal, TypedDict

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from spectrumagent.data import DataError
from . import spectral_index, spectral_quality as quality
from .spectral_presets import TRANSMISSION_EGG, TRANSMISSION_EGG_V1
from .spectral_units import length_unit


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class DatasetProfile(BaseModel):
    model_config = ConfigDict(frozen=True)
    shape: tuple[int, int, int]
    dtype: str
    imaging: str
    quantity: str
    calibration: str
    processing: str
    instrument: str
    conditions: str
    acquisition_batch: str
    measurement_revision: int
    selection_revision: int
    scale_applied: bool
    scale_factor: float | None
    wavelengths: tuple[float, ...]
    unit: str | None
    valid_indices: tuple[int, ...]
    bad_indices: tuple[int, ...]


def profile(db, cube, ds, source):
    meta = ds.metadata
    measurement = meta.get('measurement') or {}
    values = measurement.get('values', {})
    try:
        unit = length_unit(meta)
    except ValueError:
        unit = None  # An explicitly numbered channel still works without a wavelength axis.
    row = quality.selection(db, str(cube))
    if row:
        indices, _ = quality.current(db, str(cube), ds, source if source is not None else row[1])
    else:
        indices = range(ds.shape[2])
    flags = quality.bad_band_list(ds) or ()
    bad = {i for i, flag in enumerate(flags) if str(flag).strip() == '0'}
    return DatasetProfile(
        shape=ds.shape, dtype=str(ds.dtype), wavelengths=ds.wavelengths or (), unit=unit,
        measurement_revision=measurement.get('revision', 0), selection_revision=row[0] if row else 0,
        scale_applied=bool(meta.get('scale_applied')), scale_factor=meta.get('scale_factor'),
        valid_indices=tuple(i for i in indices if i not in bad), bad_indices=tuple(sorted(bad)),
        **{k: values.get(k, 'unknown') for k in ('imaging', 'quantity', 'calibration', 'processing')},
        **{k: values.get(k, '') for k in ('instrument', 'conditions', 'acquisition_batch')})


def revisions(db, cube):
    row = db.execute('SELECT revision FROM dataset_measurement WHERE cube_id=?', (str(cube),)).fetchone()
    selection = quality.selection(db, str(cube))
    return [row[0] if row else 0, selection[0] if selection else 0]


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Purification(Contract):
    source: Literal['interior', 'brush', 'samples']
    cube_id: str | None = Field(default=None, max_length=64)
    configuration: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    runs: list[list[int]] = Field(default_factory=list, max_length=2048)


class Step(Contract):
    id: str
    version: str
    params: dict = Field(default_factory=dict)


class Example(Contract):
    cube_id: str = Field(max_length=64)
    source_hash: str = Field(max_length=128)
    profile_hash: str = Field(max_length=128)


class Calibration(Contract):
    basis: str = Field(max_length=1024)
    assumptions: str = Field(max_length=1024)
    condition_hash: str | None = Field(default=None, pattern='^[a-f0-9]{64}$')
    examples: list[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=12)
    images: list[Example] = Field(default_factory=list, max_length=3)
    trial_images: list[Example] = Field(default_factory=list, max_length=3)


class Scheme(Contract):
    id: str = Field(min_length=1, max_length=96)
    based_on: str | None = Field(default=None, min_length=1, max_length=96)
    version: Literal[1]
    name: str = Field(min_length=1, max_length=100)
    steps: list[Step] = Field(min_length=4, max_length=4)
    class_source: str
    recommended_single: bool | None = None
    calibration: Calibration | None = None


class Evidence(TypedDict, total=False):
    id: str
    version: str
    threshold: float
    indices: list[int]
    bright_edge: bool
    refinement: str
    refinement_version: str


class Candidate(TypedDict, total=False):
    segmentation: np.ndarray
    area: int
    predicted_iou: float
    stability_score: float
    evidence: Evidence


@dataclass(frozen=True)
class Capability:
    id: str
    stage: str
    accepts: str
    produces: str
    run: Callable
    parameters: type[BaseModel] = Contract
    version: str = '1'
    requires_sam: bool = False
    requires_reference: bool = False
    cpu: str = 'low'
    gpu: str = 'none'

    def describe(self):
        return dict(id=self.id, stage=self.stage, version=self.version, input=self.accepts,
                    output=self.produces, parameter_schema=self.parameters.model_json_schema(),
                    requires_sam=self.requires_sam, requires_reference=self.requires_reference,
                    cpu=self.cpu, gpu=self.gpu)


def _image(**_):
    # The last stage inherits the frozen image target. It never classifies pixels.
    return None


def _sam_points(rgb, density, seeds):
    from sam2.utils.amg import build_point_grid
    return np.concatenate([build_point_grid(density), seeds])


def _sam_masks(generate, *args):
    return generate(*args)


def _filter_masks(*args, **kwargs):
    from .contours import filter_masks
    return filter_masks(*args, **kwargs)


# Each implementation has a named input and output. Invalid joins are rejected
# before a worker can touch the previous proposal. Never import code named by a client.
_CAPABILITIES = (
    Capability('sam_grid', 'propose', 'image', 'points', _sam_points, requires_sam=True),
    Capability('sam_amg', 'segment', 'points', 'sam_masks', _sam_masks,
               requires_sam=True, cpu='high', gpu='optional'),
    Capability('sam_filter', 'refine', 'sam_masks', 'candidates', _filter_masks),
    Capability('sam_purify', 'refine', 'sam_masks', 'candidates', _filter_masks, Purification,
               requires_sam=True, cpu='medium'),
    Capability('auto_single_threshold', 'propose', 'image', 'index_mask',
               spectral_index.screen_single, spectral_index.ScreenParameters, version='2', cpu='medium'),
    Capability('spectral_index_threshold', 'propose', 'image', 'index_mask',
               spectral_index.propose, spectral_index.IndexParameters, version=spectral_index.VERSION, cpu='medium'),
    Capability('connected_components', 'segment', 'index_mask', 'components', spectral_index.segment,
               spectral_index.ComponentParameters),
    Capability('spatial_check', 'refine', 'components', 'candidates', spectral_index.refine,
               spectral_index.SpatialParameters, cpu='medium'),
    Capability('relative_inset', 'refine', 'components', 'candidates', spectral_index.relative_inset,
               spectral_index.InsetParameters, cpu='medium'),
    *(Capability(key, 'assign', 'candidates', 'image_class', _image)
      for key in ('manual', 'folder', 'folder_spectral')),
)
REGISTRY = {(c.id, c.version): c for c in _CAPABILITIES}
# Previously confirmed plans keep their original algorithm and cache identity.
REGISTRY['auto_single_threshold', '1'] = Capability(
    'auto_single_threshold', 'propose', 'image', 'index_mask',
    spectral_index.screen_single_v1, spectral_index.ScreenParameters, cpu='medium')
EGG_ID = TRANSMISSION_EGG['id']


def capability(scheme, stage):
    step = scheme['steps'][stage]
    result = REGISTRY.get((step['id'], step['version']))
    if result is None:
        raise DataError('SCHEME_VERSION', '方案能力或版本不可用，请重新选择方案')
    return result


def freeze(scheme: dict, class_source: str) -> dict:
    """Resolve defaults now. The exact version and full parameters travel with the task."""
    try:
        model = Scheme.model_validate(scheme)
        value = model.model_dump(mode='json', exclude_none=True)
        port = 'image'
        for i, stage in enumerate(('propose', 'segment', 'refine', 'assign')):
            cap = capability(value, i)
            if cap.stage != stage or cap.accepts != port:
                raise DataError('SCHEME_INVALID', '标注方案的步骤顺序或输入输出不兼容')
            params = cap.parameters.model_validate(model.steps[i].params)
            value['steps'][i]['params'] = params.model_dump(mode='json')
            port = cap.produces
        if value['class_source'] != class_source or value['steps'][3]['id'] != class_source:
            raise DataError('SCHEME_INVALID', '类别来源与方案不一致，请重新确认')
        if params := purification(value):
            if class_source != 'folder_spectral':
                raise DataError('SCHEME_INVALID', 'SAM 光谱提纯需要按文件夹赋类')
            if params['source'] != 'brush' and (params['cube_id'] or params['runs'] or params['configuration']):
                raise DataError('SCHEME_INVALID', '仅目标笔画模式可指定取样区域')
        return value
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_url=False)[0]
        raise DataError('SCHEME_INVALID', '请检查方案参数 ' + '.'.join(map(str, issue['loc'])) +
                        '（' + issue['msg'] + '）') from exc


def source_for(request, *, folder=False, combined=False):
    if combined:
        return 'folder_spectral'
    if folder:
        return 'folder'
    return 'manual'


def template(source, *, key='sam_default', name='SAM 自动选区', params=None):
    ids = (('sam_grid', 'sam_amg', 'sam_filter') if params is None else
           ('spectral_index_threshold', 'connected_components', 'spatial_check'))
    steps = [dict(id=s, version='1', params={}) for s in (*ids, source)]
    if params is not None:
        # Legacy presets are flat. Split once into the exact schema of each capability.
        flat = spectral_index.Parameters.model_validate(params).model_dump(mode='json')
        for step in steps[:3]:
            fields = REGISTRY[step['id'], step['version']].parameters.model_fields
            step['params'] = {key: flat[key] for key in fields if key in flat}
    return freeze(dict(id=key, name=name, version=1, class_source=source, steps=steps), source)


def screened(source, *, polarity='auto', minimum=16, single=False):
    steps = [dict(id=key,version='1',params=params) for key,params in (
        ('auto_single_threshold',dict(polarity=polarity)),
        ('connected_components',dict(min_area=minimum,components='largest' if single else 'all')),
        ('spatial_check',{}),(source,{}))]
    steps[0]['version'] = '2'
    return freeze(dict(id='auto_single',version=1,name='自动筛选单波段阈值',
                       class_source=source,steps=steps),source)


def preset(source='folder'):
    """Resolve the legacy inner_dark flag when reading older requests."""
    scheme = template(source, key=EGG_ID, name=TRANSMISSION_EGG['name'], params=TRANSMISSION_EGG_V1)
    return freeze({**scheme, **TRANSMISSION_EGG}, source)


def catalog():
    plans = [template('folder')]
    for key, name in [('single', '单波段阈值'), ('ratio', '波段比值'), ('normalized_difference', '归一化差值')]:
        params = dict(operator=key, unit='index', bands=[0] if key == 'single' else [0, 1], min_area=16)
        plans.append(template('folder', key=key, name=name, params=params))
    return dict(capabilities=[c.describe() for c in _CAPABILITIES], schemes=plans)


def purification(scheme):
    if scheme and scheme['steps'][2]['id'] == 'sam_purify':
        return scheme['steps'][2]['params']
    return None


def target_mask(scheme, shape):
    params = purification(scheme)
    if params and params['source'] == 'brush':
        from .raster import decode_rle
        return decode_rle(params['runs'], shape)
    return None


def check_brush_context(db, sessions, project, cube, params):
    if params and params['source'] == 'brush':
        from types import SimpleNamespace
        from spectrumagent.api.band_selection import BandSelection
        _, info = BandSelection(sessions).context(db, cube, SimpleNamespace(project_id=project))
        if params['configuration'] != info['configuration']:
            raise DataError('SCHEME_CHANGED', '目标笔画对应的图片或波段已变化，请重新取样')


def check_brush(params, cube, shape):
    if not params or params['source'] != 'brush':
        return
    h, w = shape[:2]
    runs = params['runs']
    if (params['cube_id'] != str(cube) or not runs
            or any(len(r) != 3 or not 0 <= r[0] < h or r[1] < 0 or r[2] <= 0 or r[1]+r[2] > w for r in runs)
            or not 4 <= sum(r[2] for r in runs) <= 65536
            or any(y < py or y == py and x < px+n for (py, px, n), (y, x, _) in zip(runs, runs[1:]))):
        raise DataError('SCHEME_INVALID', '请在当前图片重新绘制目标笔画，取样 4 至 65536 像素')


def uses_index(scheme):
    return bool(scheme and capability(scheme, 0).produces == 'index_mask')


def mask_limit(scheme):
    if uses_index(scheme):
        return scheme['steps'][2]['params'].get('max_mask_fraction')


def conditions(info, unit):
    # Original channel numbers are meaningful only on the same spectral axis.
    # Wavelength plans instead resolve their own tolerance on each image.
    axis = [info.shape[2], info.unit, info.wavelengths] if unit == 'index' else None
    return digest([unit, axis, info.dtype, info.scale_applied, info.scale_factor, info.imaging,
                   info.quantity, info.calibration, info.processing, info.instrument, info.conditions,
                   info.acquisition_batch if info.quantity in ('unknown', 'dn', 'intensity') else None])


def check(scheme, profile, ds, *, sam_available, references_available):
    caps = [capability(scheme, i) for i in range(4)]
    if not sam_available and any(c.requires_sam for c in caps):
        raise DataError('SAM_NOT_INSTALLED', '此方案需要 SAM 运行库和模型权重')
    params = purification(scheme)
    if params:
        if params['source'] == 'samples' and not references_available:
            raise DataError('REFERENCE_INVALID', '请选择已确认的人工前景样本')
        bad = set(profile.bad_indices)
        indices = [i for i in profile.valid_indices if i not in bad]
        if len(indices) < 2 or np.dtype(profile.dtype).kind == 'c':
            raise DataError('SCHEME_INVALID', '光谱提纯需要至少两个有效实数波段')
        return indices
    # The directory step can emit unassigned material candidates. Preparation
    # separately validates the frozen round whenever a reference is supplied.
    if not references_available and any(c.requires_reference and c.id != 'folder_spectral' for c in caps):
        raise DataError('REFERENCE_INVALID', '此方案需要有效的参考谱')
    if not uses_index(scheme):
        return []
    if np.dtype(profile.dtype).kind == 'c':
        raise DataError('SCHEME_INVALID', '光谱指数需要实数信号')
    if caps[0].id=='auto_single_threshold':
        bad = set(profile.bad_indices)
        valid = [i for i in profile.valid_indices if i not in bad]
        if not valid:
            raise DataError('SCHEME_INVALID','没有可用于筛选的有效波段')
        return valid
    params = caps[0].parameters.model_validate(scheme['steps'][0]['params'])
    expected = (scheme.get('calibration') or {}).get('condition_hash')
    if expected and expected != conditions(profile, params.unit):
        raise DataError('SCHEME_CHANGED', '与校准时的波段单位、波长轴或采集条件不一致，请从模板重新校准')
    return spectral_index.resolve(ds, params, profile.valid_indices)


def bind(db, cube, ds, source, scheme, references_available):
    info = profile(db, cube, ds, source)
    check_brush(purification(scheme), cube, info.shape)
    indices = check(scheme, info, ds, sam_available=bool(purification(scheme)), references_available=references_available)
    binding = dict(profile_hash=digest(info.model_dump(mode='json')), indices=indices,
                   revisions=[info.measurement_revision, info.selection_revision])
    if purification(scheme):
        from pathlib import Path
        binding['source_stamp'] = [[s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]
                                   for s in (Path(ds.header_path).stat(), Path(ds.data_path).stat())]
    return binding


def geometry(scheme):
    # Reassigning a class must not change a segmentation. Each stage of
    # geometry, including its frozen parameters, participates in cache identity.
    return digest([scheme['version'], scheme['steps'][:3]]) if uses_index(scheme) or purification(scheme) else None


def generator(plan, sam_version, legacy):
    if purification(plan):
        from .purification import VERSION
        return sam_version + '+' + VERSION
    if not uses_index(plan):
        return sam_version
    return EGG_ID if legacy else 'spectral-index-v' + plan['steps'][0]['version']


def stale(db, cube, job):
    binding = job.get('scheme_input')
    return binding and revisions(db, cube) != binding['revisions']


CHANGED = '方案依赖的有效波段或测量信息已变化，请重新准备'


def generate(scheme, ds, indices, check) -> list[Candidate]:
    first, second, third = (capability(scheme, i) for i in range(3))
    params = [cap.parameters.model_validate(step['params'])
              for cap, step in zip((first, second, third), scheme['steps'])]
    proposed = first.run(ds, params[0], indices, check)
    segments = second.run(proposed, params[1], check)
    items = third.run(segments, params[2], check)
    for item in items:
        item['evidence'] = dict(item.get('evidence') or {}, id=first.id, version=first.version,
                                indices=proposed.evidence['indices'] if first.id=='auto_single_threshold' else indices,
                                bright_edge=bool(item.get('bright_edge')),
                                refinement=third.id, refinement_version=third.version)
    return items


def subject(masks, single_object, legacy=False):
    if single_object and len(masks) == 1:
        return dict(index=0, enclosed=False, **({'inner_dark': True} if legacy else {'index_mask': True}),
                    bright_edge=bool(masks[0].get('bright_edge')))
