import numpy as np
from pydantic import ValidationError

from spectrumagent.contracts import DataModelV2, axis_fingerprint, fingerprint, transform_fingerprint
from spectrumagent.contracts.schema_v2 import Axis, Processing
from spectrumagent.data import DataError
from spectrumagent.data.readers.header import key_name
from .common import digest, write_json


CANONICAL = {'reflectance': 'reflectance', 'snv': 'snv', 'sg_smooth': 'savgol_smooth',
             'sg_derivative': 'savgol_derivative', 'crop': 'wavelength_crop',
             'resample': 'wavelength_resample', 'pca': 'pca', 'mnf': 'mnf', 'ica': 'ica',
             'continuum': 'continuum_removal'}
STANDARD = {'standard': 'standard_scale', 'minmax': 'minmax_scale',
            'area': 'area_normalize', 'vector': 'vector_normalize'}


def values(stage='unknown', quantity='unknown', *, processing=False):
    return dict(stage=stage, quantity=quantity, unit=None,
                scale=1 if stage == 'reflectance' else None,
                offset=0 if stage == 'reflectance' else None,
                declaration_source='processing' if processing else 'legacy_unknown',
                warnings=[] if processing else ['数值含义未声明'])


def operation(op, version, method=None):
    if type(version) is not int or version != 1:
        raise DataError('EXPORT_CALIBRATION_MISMATCH', '无法映射 report 算子实现版本')
    name = STANDARD[method] if op == 'standardize' else CANONICAL[op]
    return dict(canonical_id='spectral.' + name, adapter='preprocess.image_run.' + op,
                implementation_version=str(version))


def processing_none():
    result = Processing(path='none', input_values=values(), b01=None, steps=[], state='known', transform_fingerprint=None)
    return {**result.model_dump(), 'transform_fingerprint': transform_fingerprint(result)}


def processing_report(instance, report):
    b01 = report['b01']
    branch = b01['meta']['branch']
    normalized = {key_name(k): v for k, v in b01['params']['hdr'].items()}
    # Header filenames, shape, wavelength and unrelated extensions cannot alter
    # a mathematical transform identity. Reference vectors remain explicit.
    hdr = {k: normalized[k] for k in ('whitereference', 'darkreference', 'scale_factor', 'data_type') if k in normalized}
    for key in ('whitereference', 'darkreference'):
        if key in hdr:
            hdr[key] = bool(hdr[key])  # Criterion presence, never a reference filename.
    params = {**b01['params'], 'hdr': hdr}
    inp = values('reflectance', 'reflectance', processing=True) if branch == 'passthrough' else values('raw_dn', 'dn', processing=True)
    bstep = dict(operation=operation('reflectance', b01['version']), params=params, fit_state='not_required',
                 fitted_state_sha256=None, fitted_state_ref=None, branch=branch)
    steps, states = [], []
    for i, record in enumerate(report['steps']):
        op, params, meta = record['op'], record['params'], record['meta']
        identity = operation(op, record['version'], params.get('method'))
        arrays = None
        if op == 'standardize' and params['method'] in ('standard', 'minmax'):
            keys = ('mean', 'std') if params['method'] == 'standard' else ('min', 'max')
            arrays = {key: [row[key] for row in meta['fitted']] for key in keys}
        elif op in ('pca', 'mnf', 'ica'):
            arrays = {key: meta[key] for key in ('mean', 'loadings')}
        state_sha = None
        if arrays is not None:
            described = {}
            for key, array in arrays.items():
                array = np.asarray(array, dtype=np.float64)
                if not np.isfinite(array).all():
                    raise DataError('EXPORT_CALIBRATION_MISMATCH', '冻结拟合状态包含非有限值')
                described[key] = dict(shape=list(array.shape), dtype='float64', unit='unknown', values=array.tolist())
            state = dict(state_schema='SA-FIT-1', operation=identity, arrays=described)
            state_sha = fingerprint(state)
            states.append(dict(step_index=i, state_sha256=state_sha, state=state))
        steps.append(dict(operation=identity, params=params, fit_state='frozen' if arrays is not None else 'not_required',
                          fitted_state_sha256=state_sha,
                          fitted_state_ref=instance.ref('fitted_states.json') if arrays is not None else None))
    if states:
        write_json(instance.folder / 'fitted_states.json', {'states': states})
    result = Processing(path='image_run', input_values=inp, b01=bstep, steps=steps, state='known', transform_fingerprint=None)
    return ({**result.model_dump(), 'transform_fingerprint': transform_fingerprint(result)},
            dict(scope='exploratory', split_id=None, fold_id=None, training_fingerprint=None,
                 state_refs=[instance.ref('fitted_states.json')] if states else []))


def report_values(report):
    only_axis = all(step['op'] in ('crop', 'resample') for step in report['steps'])
    return values('reflectance' if only_axis else 'preprocessed',
                  'reflectance' if only_axis else 'transformed', processing=True)


def axis(bands, wavelengths=None, report=None):
    names = None
    component_seen = False
    if report:
        for step in report['steps']:
            op = step['op']
            if op in ('pca', 'mnf', 'ica'):
                component_seen = True
                names = [f'{op.upper()}{i+1}' for i in range(step['params']['n_components'])]
            elif op == 'crop' and names is not None:
                source = step['params']['source']
                lo, hi = step['params']['range']
                if len(source) != len(names):
                    raise DataError('EXPORT_CALIBRATION_MISMATCH', '组件裁剪轴长度不匹配')
                names = [name for name, value in zip(names, source) if lo <= value <= hi]
            elif op == 'resample' and component_seen:
                # A resampled component sequence has no declared new component
                # definition. Preserve unknown rather than invent wavelengths.
                names = None
    kwargs = dict(axis_kind='unknown', feature_count=bands, wavelengths=None, wavelength_unit=None,
                  names=None, units=None, fingerprint_policy='definition_only', implementation=None, axis_sha256=None)
    if names is not None:
        kwargs.update(axis_kind='component', names=names, units=['unknown'] * bands)
    elif not component_seen and wavelengths is not None and len(wavelengths) == bands:
        kwargs.update(axis_kind='wavelength', wavelengths=[float(w) for w in wavelengths], wavelength_unit='nm')
    model = Axis(**kwargs)
    return {**model.model_dump(), 'axis_sha256': axis_fingerprint(model) if model.axis_kind != 'unknown' else None}


def build(instance, *, shape, source_dtype, dtype, precision, data_fingerprint, axis,
          missing, container, filename, rows=None, spatial=None, targets=None,
          processing=None, fitting=None, output_values=None, value_origin=None):
    cube = len(shape) == 3
    value = dict(kind='data_model_v2', schema_version=2,
        identity=dict(project_id=instance.project, artifact_id=instance.export_id, snapshot_id=instance.snapshot_id,
                      data_fingerprint=data_fingerprint, origin='native_v2'),
        shape_kind='cube' if cube else ('feature_table' if axis['axis_kind'] in ('component', 'feature') else 'spectral_table'),
        matrix=dict(array_name='cube' if cube else 'X', shape=list(shape), source_dtype=source_dtype,
                    storage_dtype=dtype, value_origin=value_origin or ('computed' if cube else 'source'), precision=precision),
        targets=targets or dict(kind='none', array_name=None, dtype='none', unit=None, classes={}, missing_count=0),
        rows=rows, spatial=spatial, axis=axis, values=output_values or values(),
        processing=processing or processing_none(),
        fitting=fitting or dict(scope='none', split_id=None, fold_id=None, training_fingerprint=None, state_refs=[]),
        missing=missing, export=dict(export_id=instance.export_id, container=container, scope='full_cube' if cube else 'table',
            data_file=instance.ref(filename), metadata_file=instance.ref('meta.json'),
            file_sha256=digest(instance.folder / filename), created_at=instance.created_at))
    try:
        return DataModelV2.model_validate(value).model_dump()
    except ValidationError:
        raise DataError('EXPORT_METADATA_INVALID', '导出描述无法通过 v2 契约校验，未发布实例') from None
