"""In-memory arrays and deterministic projections. No storage or CSV round trip."""
from dataclasses import dataclass, replace
from functools import wraps
from hashlib import sha256
import json
import math

import numpy as np

from spectrumagent.contracts import schema_v2 as v2, schema_v3 as v3
from spectrumagent.data import DataError
from .schema import Confirmation, Geometry, Identity, LossRequest, Metadata, Parent, input_stage, mapping_digest, require


def boundary(code, message):
    """Keep validation inputs, filesystem details and evidence out of error payloads."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception:
                raise DataError(code, message) from None
        return wrapped
    return decorate


invalid = boundary('SAMPLE_SET_INVALID', '样本集声明、精度或数据不一致')


def _metadata_fields(value, *, identity_exclude=None):
    # Coordinates are plain lists of integers. Let strict validation make the
    # independent copy, or encode them immediately, without another full copy.
    exclude = {'geometry': {'pixels'}}
    if identity_exclude:
        exclude['identity'] = identity_exclude
    fields = value.model_dump(exclude=exclude)
    fields['geometry']['pixels'] = value.geometry.pixels
    return fields


@invalid
def validate_metadata(value):
    return Metadata.model_validate(_metadata_fields(value) if isinstance(value, Metadata) else value)


@invalid
def verify_mapping(samples, trusted: Confirmation):
    samples.verify()
    m = samples.metadata
    proof = Confirmation.model_validate(trusted.model_dump())
    require(m.identity.project_id == proof.project_id and m.mapping == proof.evidence(m.rows))
    return m.mapping_coverage


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def digest(array):
    return sha256(memoryview(np.ascontiguousarray(array)).cast('B')).hexdigest()


def missing(X):
    mask = np.isnan(X)
    rows, cols = mask.sum(axis=1).tolist(), mask.sum(axis=0).tolist()
    return v2.MissingStatistics(row_missing_storage='embedded', row_missing_counts=rows,
        rows_with_missing=sum(v > 0 for v in rows), max_row_missing=max(rows),
        row_missing_ref=None, row_missing_sha256=None, column_missing_counts=cols,
        all_missing_columns=[i for i, count in enumerate(cols) if count == len(X)],
        infinity_count=int(np.isinf(X).sum()), policy='preserve', target_policy='no_implicit_fill_or_drop')


def wavelengths(axis):
    if axis.axis_kind != 'wavelength':
        return None
    values = np.array(v2.axis_definition(axis)['wavelengths_nm'], dtype='<f8')
    require(np.isfinite(values).all() and values[0] > 0 and np.all(np.diff(values) > 0))
    return values


def target_dtype(targets):
    if targets.dtype == 'utf8':
        return np.dtype('<U' + str(max(map(len, targets.classes))))
    return np.dtype('<i8' if targets.dtype == 'integer' else '<f8')


def labels(y, targets, n):
    if targets.kind == 'none':
        require(y is None)
        return None, None
    if isinstance(y, np.ndarray):
        require(not y.dtype.hasobject and y.ndim == 1)
        y = y.tolist()
    require(type(y) in (list, tuple) and len(y) == n)
    for value in y:
        if value is None:
            continue
        if targets.dtype == 'integer':
            require(type(value) is int and -(2**63) <= value < 2**63)
        elif targets.dtype == 'float64':
            require(type(value) in (int, float) and math.isfinite(value) and float(value) == value)
        else:
            require(type(value) is str)
        if targets.kind == 'classification':
            require(str(value) in targets.classes)
    mask = np.array([v is None for v in y], dtype=bool)
    require(int(mask.sum()) == targets.missing_count)
    fill = '' if targets.dtype == 'utf8' else 0
    return np.array([fill if v is None else v for v in y], dtype=target_dtype(targets)), mask


def convert(X, row_ids, request):
    request = LossRequest.model_validate(request.model_dump() if isinstance(request, LossRequest) else request)
    with np.errstate(over='raise', invalid='raise'):
        stored = X.astype('<f4')
    require(np.array_equal(np.isfinite(X), np.isfinite(stored)))
    if X.dtype.kind in 'iu':
        # Never coerce uint64/int64 to double before checking the actual distance.
        error = max(abs(int(a) - int(b)) for a, b in zip(X.flat, stored.flat))
        require(error <= request.max_absolute_error)
        measured = float(error)
        if measured < error:
            measured = math.nextafter(measured, math.inf)
    else:
        finite = np.isfinite(X)
        measured = float(np.max(np.abs(X[finite].astype('float64') - stored[finite]), initial=0.0))
    require(measured <= request.max_absolute_error)
    return stored, dict(request=request, baseline_dtype=X.dtype.name, baseline_sha256=digest(X),
                        baseline_rows_sha256=v2.fingerprint(row_ids), measured_max=measured, result='within_bound')


def _fingerprint(metadata, arrays):
    # Allocation names are checked separately against the externally held receipt.
    body = _metadata_fields(metadata, identity_exclude={'asset_id', 'snapshot_id'})
    layouts = {k: [list(v.shape), v.dtype.str, digest(v)] for k, v in arrays.items()}
    return sha256(encoded(dict(metadata=body, arrays=layouts))).hexdigest()


@dataclass(frozen=True, repr=False)
class SampleSet:
    metadata: Metadata
    X: np.ndarray
    y: np.ndarray | None
    y_missing: np.ndarray | None
    wavelengths_nm: np.ndarray | None
    fingerprint: str
    _allocation: tuple[str, str]
    # Process-local provenance. Never restored from a file or its receipt.
    _from_input: bool

    def arrays(self):
        return {'sa1_' + key: value for key, value in
                (('X', self.X), ('y', self.y), ('y_missing', self.y_missing),
                 ('wavelengths_nm', self.wavelengths_nm)) if value is not None}

    def verify(self):
        self._verified_metadata()

    @invalid
    def _verified_metadata(self):
        m = validate_metadata(self.metadata)
        self._check_arrays(m)
        require(_fingerprint(m, self.arrays()) == self.fingerprint)
        return m

    def _check_arrays(self, m):
        require(self._allocation == (m.identity.asset_id, m.identity.snapshot_id))
        require(self.X.shape == tuple(m.matrix.shape) and self.X.dtype == np.dtype(m.matrix.storage_dtype)
                and missing(self.X) == m.missing)
        waves = wavelengths(m.axis)
        if waves is None:
            require(self.wavelengths_nm is None)
        else:
            require(self.wavelengths_nm.dtype == waves.dtype and np.array_equal(waves, self.wavelengths_nm))
        if m.targets.kind == 'none':
            require(self.y is None and self.y_missing is None)
        else:
            require(self.y.shape == self.y_missing.shape == (len(self.X),)
                    and self.y.dtype == target_dtype(m.targets) and self.y_missing.dtype == np.dtype(bool))
            expected, mask = labels([None if gap else v for v, gap in zip(self.y.tolist(), self.y_missing)],
                                    m.targets, len(self.X))
            require(digest(self.y) == digest(expected) and digest(mask) == digest(self.y_missing))

    @invalid
    def take(self, indices, identity):
        """Select by original positions, never synthesize replacement observation IDs."""
        m = self._verified_metadata()
        if isinstance(indices, np.ndarray):
            require(indices.ndim == 1 and indices.dtype.kind in 'iu')
            indices = indices.tolist()
        require(type(indices) in (list, tuple) and indices and len(set(indices)) == len(indices)
                and all(type(i) is int and 0 <= i < len(self.X) for i in indices))
        ids = list(indices)

        def select(items):
            return [items[i] for i in ids]

        m.parent = Parent(identity=m.identity, fingerprint=self.fingerprint, row_count=len(self.X), indices=ids)
        m.identity = Identity.model_validate(identity)
        rows, geo = m.rows, m.geometry
        for name in ('row_ids', 'source_ids', 'sample_ids', 'batch_ids', 'region_ids', 'group_ids'):
            setattr(rows, name, select(getattr(rows, name)))
        if m.mapping and any(rows.sample_ids):
            m.mapping.rows_sha256 = mapping_digest(rows)
        else:
            m.mapping = None
            rows.sample_mapping_status = 'unknown'
        if m.fold_groups:
            m.fold_groups.group_ids = select(m.fold_groups.group_ids)
        used = set(rows.source_ids)
        geo.sources = [s for s in geo.sources if s.source_id in used]
        s = geo.spatial
        s.rows, s.cols = select(s.rows), select(s.cols)
        s.source_shapes = {k: v for k, v in s.source_shapes.items() if k in used}
        geo.support = select(geo.support)
        if geo.pixels is not None:
            geo.pixels = select(geo.pixels)
        if isinstance(geo.extraction, v3.SpecifiedPixels):
            geo.extraction.params.coordinates = select(geo.extraction.params.coordinates)
        X = self.X[ids]
        y, mask = (None, None) if self.y is None else (self.y[ids], self.y_missing[ids])
        m.targets.missing_count = 0 if mask is None else int(mask.sum())
        m.matrix.shape = list(X.shape)
        m.missing = missing(X)
        return assemble(m, X, y, mask, from_input=self._from_input)


@invalid
def assemble(metadata, X, y, mask, fingerprint=None, waves=None, *, from_input=False):
    m = validate_metadata(metadata)
    if fingerprint is None:
        waves = wavelengths(m.axis)
    result = SampleSet(m, X, y, mask, waves, fingerprint or '',
                       (m.identity.asset_id, m.identity.snapshot_id), from_input)
    for array in result.arrays().values():
        array.setflags(write=False)
    # The new metadata was validated just above. Check the arrays and compute
    # one digest for both newly created and externally supplied snapshots.
    result._check_arrays(m)
    computed = _fingerprint(m, result.arrays())
    require(fingerprint is None or computed == fingerprint)
    return replace(result, fingerprint=computed)


def _build(X, *, identity, rows, memory_source, y=None, targets=None, axis=None, values=None,
           processing=None, fitting=None, shape_kind=None, geometry=None, mapping=None, fold_groups=None,
           value_origin='source', source_dtype=None, upstream_lossy=False, loss=None, origin=None,
           prediction_mode='unspecified', scoring_unit='unspecified'):
    require(type(X) is np.ndarray and X.ndim == 2 and min(X.shape) > 0
            and X.dtype.kind in 'iuf' and X.dtype.isnative and X.dtype.metadata is None)
    X = X.copy(order='C')
    n, b = X.shape
    rows = v3.RowAlignment.model_validate(rows)
    if targets is None:
        targets = dict(kind='none', dtype='none', unit=None, classes={}, missing_count=0)
    targets = v3.Targets.model_validate(targets)
    y, mask = labels(y, targets, n)
    if axis is None:
        axis = dict(axis_kind='unknown', feature_count=b, wavelengths=None, wavelength_unit=None,
                    names=None, units=None, fingerprint_policy='definition_only', implementation=None, axis_sha256=None)
    axis = v2.Axis.model_validate(axis.model_dump() if isinstance(axis, v2.Axis) else axis)
    if axis.axis_kind != 'unknown':
        axis.axis_sha256 = v2.axis_fingerprint(axis)
    if shape_kind is None:
        shape_kind = 'spectral_table' if axis.axis_kind == 'wavelength' else 'feature_table'
    if values is None:
        values = dict(stage='unknown', quantity='unknown', unit=None, scale=None, offset=None,
                      declaration_source='legacy_unknown', warnings=[])
    if processing is None:
        processing = dict(path='unknown', state='unknown', input_values=values, b01=None, steps=[],
                          transform_fingerprint=None)
    if fitting is None:
        fitting = dict(scope='unknown', split_id=None, fold_id=None, training_fingerprint=None, state_refs=[])
    if geometry is None:
        geometry = Geometry(spatial=dict(coordinate_base=0, rows=[None]*n, cols=[None]*n, source_shapes={}),
                            sources=[], region_map_policy=None, extraction=None, support=[None]*n, pixels=None)
    else:
        geometry = Geometry.model_validate(geometry)
    if source_dtype is None:
        source_dtype = X.dtype.name if value_origin == 'source' and not upstream_lossy else 'unknown'
    precision = 'float64' if value_origin == 'computed' else 'preserve'
    if upstream_lossy and X.dtype == np.float32:
        precision = 'float32_lossy'
    matrix = v2.Matrix(array_name='X', shape=[n, b], source_dtype=source_dtype,
                       storage_dtype=X.dtype.name, value_origin=value_origin, precision=precision)
    conversion = None
    if loss is not None:
        require(precision != 'float32_lossy')
        X, conversion = convert(X, rows.row_ids, loss)
        matrix.storage_dtype, matrix.precision = 'float32', 'float32_lossy'
    m = Metadata(profile='SA-SAMPLE-SET', schema_version=1, identity=identity, parent=None, origin=origin,
                 memory_source=memory_source, shape_kind=shape_kind, matrix=matrix, upstream_lossy=upstream_lossy,
                 conversion=conversion, targets=targets, rows=rows, mapping=mapping, fold_groups=fold_groups,
                 axis=axis, values=values, processing=processing, fitting=fitting, missing=missing(X),
                 geometry=geometry, input_stage=input_stage(geometry.extraction),
                 prediction_mode=prediction_mode, scoring_unit=scoring_unit)
    return assemble(m, X, y, mask, from_input=True)


@invalid
def from_memory(X, *, identity, rows, memory_source, confirmation=None, **options):
    require(memory_source is not None and 'origin' not in options and 'mapping' not in options)
    identity = Identity.model_validate(identity)
    rows = v3.RowAlignment.model_validate(rows)
    mapping = None
    if confirmation is not None:
        proof = Confirmation.model_validate(confirmation)
        require(proof.project_id == identity.project_id)
        mapping = proof.evidence(rows)
    return _build(X, identity=identity, rows=rows, memory_source=memory_source, mapping=mapping, **options)
