"""Pure v2 declarations and validation: no arrays, persistence, clock, or execution.

Hashing and submission checks validate values supplied by the caller. They do
not load inputs, authenticate a request, claim a key, or create a task.
"""
from decimal import Decimal
from datetime import datetime
from hashlib import sha256
import json
import math
from typing import Annotated, Literal
import unicodedata

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, TypeAdapter, model_validator


def _relative_path(value: str) -> str:
    if value.startswith('/') or any(part in ('', '.', '..') for part in value.split('/')):
        raise ValueError('RELATIVE_PATH_INVALID')
    return value


def _strict_integer(value):
    if type(value) is not int:
        raise ValueError('INTEGER_LITERAL_TYPE_INVALID')
    return value


def _strict_boolean(value):
    if type(value) is not bool:
        raise ValueError('BOOLEAN_LITERAL_TYPE_INVALID')
    return value

Identifier = Annotated[str, Field(min_length=1, max_length=160, pattern=r'^[^\x00-\x1f\x7f]+$')]
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Index = Annotated[int, Field(ge=0, le=9007199254740991)]
Positive = Annotated[int, Field(gt=0, le=9007199254740991)]
Number = Annotated[int | float, Field(allow_inf_nan=False)]
RelativePath = Annotated[str, Field(min_length=1, pattern=r'^[^\\:\x00-\x1f\x7f]+$'), AfterValidator(_relative_path)]
IdempotencyKey = Annotated[str, Field(min_length=8, max_length=128, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:-]+$')]
VersionTwo = Annotated[Literal[2], BeforeValidator(_strict_integer)]
Zero = Annotated[Literal[0], BeforeValidator(_strict_integer)]
UnknownRegion = Annotated[Literal[-1], BeforeValidator(_strict_integer)]
FalseOnly = Annotated[Literal[False], BeforeValidator(_strict_boolean)]
DType = Literal['uint8', 'uint16', 'uint32', 'uint64', 'int8', 'int16', 'int32', 'int64',
                'float16', 'float32', 'float64', 'unknown']
Stage = Literal['raw_dn', 'reflectance', 'absorbance', 'preprocessed', 'unknown']


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)


def decimal_text(value: int | float) -> str:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('CANONICAL_NUMBER_INVALID')
    if abs(value) > 9007199254740991 and (type(value) is int or value.is_integer()):
        raise ValueError('CANONICAL_INTEGER_UNSAFE')
    number = Decimal(str(value))
    if not number:
        return '0'
    text = format(number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def canonical_json(value: JsonValue) -> str:
    """SA-CJSON-1: NFC strings, UTF-8 key ordering, plain finite decimals."""
    if value is None:
        return 'null'
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) in (int, float):
        return decimal_text(value)
    if isinstance(value, str):
        text = unicodedata.normalize('NFC', value)
        text.encode('utf-8')  # Reject unpaired surrogates.
        return json.dumps(text, ensure_ascii=False)
    if isinstance(value, list):
        return '[' + ','.join(canonical_json(item) for item in value) + ']'
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError('CANONICAL_KEY_INVALID')
            name = unicodedata.normalize('NFC', key)
            if name in normalized:
                raise ValueError('CANONICAL_KEY_COLLISION')
            normalized[name] = item
        keys = sorted(normalized, key=lambda key: key.encode('utf-8'))
        return '{' + ','.join(canonical_json(key) + ':' + canonical_json(normalized[key]) for key in keys) + '}'
    raise ValueError('CANONICAL_TYPE_INVALID')


def fingerprint(value: JsonValue) -> str:
    return sha256(canonical_json(value).encode('utf-8')).hexdigest()


class OperationIdentity(Contract):
    canonical_id: Identifier
    adapter: Identifier
    implementation_version: Identifier


class Axis(Contract):
    axis_kind: Literal['wavelength', 'component', 'feature', 'unknown']
    feature_count: Positive
    wavelengths: list[Number] | None
    wavelength_unit: Literal['nm', 'um', 'µm', 'μm'] | None
    names: list[Identifier] | None
    units: list[Identifier] | None
    fingerprint_policy: Literal['definition_only', 'implementation_bound']
    implementation: OperationIdentity | None
    axis_sha256: Digest | None

    @model_validator(mode='after')
    def axis_contract(self):
        if self.fingerprint_policy == 'implementation_bound' and self.implementation is None:
            raise ValueError('AXIS_IMPLEMENTATION_REQUIRED')
        if self.fingerprint_policy == 'definition_only' and self.implementation is not None:
            raise ValueError('AXIS_IMPLEMENTATION_EXCLUDED')
        if self.axis_kind == 'wavelength':
            waves = self.wavelengths
            if self.wavelength_unit is None or waves is None or len(waves) != self.feature_count:
                raise ValueError('AXIS_WAVELENGTH_REQUIRED')
            if any(value <= 0 for value in waves) or any(b <= a for a, b in zip(waves, waves[1:])):
                raise ValueError('AXIS_ORDER_INVALID')
            if self.names is not None or self.units is not None:
                raise ValueError('AXIS_FIELD_MISMATCH')
        elif self.axis_kind in ('component', 'feature'):
            if self.wavelengths is not None or self.wavelength_unit is not None:
                raise ValueError('AXIS_WAVELENGTH_FORBIDDEN')
            if self.names is None or self.units is None or len(self.names) != self.feature_count or len(self.units) != self.feature_count:
                raise ValueError('AXIS_FEATURE_DEFINITION_REQUIRED')
            if len({unicodedata.normalize('NFC', name) for name in self.names}) != len(self.names):
                raise ValueError('AXIS_NAMES_DUPLICATE')
        elif any(value is not None for value in (self.wavelengths, self.wavelength_unit, self.names, self.units, self.axis_sha256)):
            raise ValueError('AXIS_UNKNOWN_NOT_IDENTITY')
        if self.axis_sha256 is not None and self.axis_sha256 != axis_fingerprint(self):
            raise ValueError('AXIS_FINGERPRINT_MISMATCH')
        return self


def axis_definition(axis: Axis) -> dict:
    if axis.axis_kind == 'unknown':
        raise ValueError('AXIS_UNKNOWN_NOT_COMPARABLE')
    waves = None
    if axis.wavelengths is not None:
        multiplier = Decimal(1 if axis.wavelength_unit == 'nm' else 1000)
        waves = [format(Decimal(decimal_text(value)) * multiplier, 'f') for value in axis.wavelengths]
        waves = [text.rstrip('0').rstrip('.') if '.' in text else text for text in waves]
    return {'profile': 'SA-AXIS-1', 'axis_kind': axis.axis_kind, 'feature_count': axis.feature_count,
            'wavelengths_nm': waves, 'names': axis.names, 'units': axis.units,
            'fingerprint_policy': axis.fingerprint_policy,
            'implementation': axis.implementation.model_dump() if axis.implementation else None}


def axis_fingerprint(axis: Axis) -> str:
    return fingerprint(axis_definition(axis))


class Identity(Contract):
    project_id: Identifier
    artifact_id: Identifier
    snapshot_id: Identifier | None
    data_fingerprint: Digest | None
    origin: Literal['native_v2', 'legacy_readonly']


class Matrix(Contract):
    array_name: Literal['X', 'cube']
    shape: Annotated[list[Positive], Field(min_length=2, max_length=3)]
    source_dtype: DType
    storage_dtype: DType
    value_origin: Literal['source', 'computed', 'unknown']
    precision: Literal['preserve', 'float64', 'float32_lossy', 'unknown']

    @model_validator(mode='after')
    def precision_contract(self):
        if self.value_origin == 'source' and self.precision not in ('preserve', 'float32_lossy', 'unknown'):
            raise ValueError('SOURCE_PRECISION_INVALID')
        if self.value_origin == 'source' and self.precision == 'preserve' and self.source_dtype != self.storage_dtype:
            raise ValueError('SOURCE_DTYPE_NOT_PRESERVED')
        if self.value_origin == 'computed' and self.precision not in ('float64', 'float32_lossy', 'unknown'):
            raise ValueError('COMPUTED_PRECISION_INVALID')
        if self.precision == 'float64' and self.storage_dtype != 'float64':
            raise ValueError('STORAGE_DTYPE_MISMATCH')
        if self.precision == 'float32_lossy' and self.storage_dtype != 'float32':
            raise ValueError('STORAGE_DTYPE_MISMATCH')
        return self


class Targets(Contract):
    kind: Literal['classification', 'regression', 'none', 'unknown']
    array_name: Literal['y'] | None
    dtype: Literal['integer', 'float64', 'utf8', 'none', 'unknown']
    unit: Identifier | None
    classes: dict[str, str]
    missing_count: Index | None

    @model_validator(mode='after')
    def target_contract(self):
        if self.kind == 'none' and (self.array_name is not None or self.dtype != 'none' or self.classes or self.missing_count != 0):
            raise ValueError('TARGET_NONE_INVALID')
        if self.kind in ('classification', 'regression') and self.array_name is None:
            raise ValueError('TARGET_ARRAY_REQUIRED')
        if self.kind == 'regression' and (self.dtype not in ('integer', 'float64') or self.classes):
            raise ValueError('TARGET_REGRESSION_INVALID')
        if self.kind == 'classification' and (self.dtype not in ('integer', 'utf8') or not self.classes):
            raise ValueError('TARGET_CLASSES_REQUIRED')
        return self


class RowAlignment(Contract):
    row_ids: list[Identifier | None]
    source_ids: list[Identifier | None]
    region_ids: list[Identifier | UnknownRegion]
    sample_ids: list[Identifier | None]
    group_ids: list[Identifier | None]
    grouping_scope_id: Identifier | None
    grouping_basis: Literal['source', 'sample', 'unknown']
    sample_mapping_status: Literal['user_confirmed', 'unknown']

    @model_validator(mode='after')
    def grouping_contract(self):
        arrays = [self.row_ids, self.source_ids, self.region_ids, self.sample_ids, self.group_ids]
        if len({len(values) for values in arrays}) != 1:
            raise ValueError('ROW_ALIGNMENT_LENGTH')
        known = [(source, row) for source, row in zip(self.source_ids, self.row_ids) if source is not None and row is not None]
        if len(set(known)) != len(known):
            raise ValueError('ROW_ID_DUPLICATE')
        if any(sample is not None for sample in self.sample_ids) and self.sample_mapping_status != 'user_confirmed':
            raise ValueError('SAMPLE_MAPPING_NOT_CONFIRMED')
        if any(region != -1 and source is None for region, source in zip(self.region_ids, self.source_ids)):
            raise ValueError('REGION_SOURCE_REQUIRED')
        if self.grouping_basis == 'unknown':
            if self.grouping_scope_id is not None or any(group is not None for group in self.group_ids):
                raise ValueError('GROUP_UNKNOWN_NOT_IDENTITY')
        else:
            if self.grouping_scope_id is None:
                raise ValueError('GROUP_SCOPE_REQUIRED')
            identifiers = self.source_ids if self.grouping_basis == 'source' else self.sample_ids
            for identifier, group in zip(identifiers, self.group_ids):
                if identifier is None or group != self.grouping_basis + ':' + identifier:
                    raise ValueError('GROUP_DERIVATION_INVALID')
        return self


class SpatialCoordinates(Contract):
    coordinate_base: Zero
    rows: list[Index | None]
    cols: list[Index | None]
    source_shapes: dict[str, Annotated[list[Positive], Field(min_length=2, max_length=2)]]


class ValueSemantics(Contract):
    stage: Stage
    quantity: Literal['dn', 'reflectance', 'absorbance', 'intensity', 'transformed', 'unknown']
    unit: Identifier | None
    scale: Number | None
    offset: Number | None
    declaration_source: Literal['user', 'processing', 'legacy_unknown']
    warnings: list[str]

    @model_validator(mode='after')
    def scale_contract(self):
        if (self.scale is None) != (self.offset is None):
            raise ValueError('VALUE_SCALE_INCOMPLETE')
        if self.scale == 0:
            raise ValueError('VALUE_SCALE_ZERO')
        return self


class TransformStep(Contract):
    operation: OperationIdentity
    params: dict[str, JsonValue]
    fit_state: Literal['not_required', 'unfitted', 'frozen', 'unknown']
    fitted_state_sha256: Digest | None
    fitted_state_ref: RelativePath | None

    @model_validator(mode='after')
    def parameter_contract(self):
        canonical_json(self.params)
        def check_keys(value):
            if isinstance(value, dict):
                if {'tool', 'tool_name', 'handler'} & value.keys():
                    raise ValueError('PARAMETER_DISPATCH_FIELD_FORBIDDEN')
                for item in value.values():
                    check_keys(item)
            elif isinstance(value, list):
                for item in value:
                    check_keys(item)
        check_keys(self.params)
        if self.fit_state == 'frozen' and self.fitted_state_sha256 is None:
            raise ValueError('FITTED_STATE_DIGEST_REQUIRED')
        if self.fit_state != 'frozen' and (self.fitted_state_sha256 is not None or self.fitted_state_ref is not None):
            raise ValueError('FITTED_STATE_FORBIDDEN')
        if self.fitted_state_ref is not None and self.fitted_state_sha256 is None:
            raise ValueError('FITTED_STATE_DIGEST_REQUIRED')
        return self


class B01(TransformStep):
    fit_state: Literal['not_required']
    fitted_state_sha256: None
    fitted_state_ref: None
    branch: Literal['reference', 'scale', 'passthrough']


class Processing(Contract):
    path: Literal['image_run', 'table_run', 'none', 'unknown']
    input_values: ValueSemantics
    b01: B01 | None
    steps: list[TransformStep]
    state: Literal['known', 'unknown']
    transform_fingerprint: Digest | None

    @model_validator(mode='after')
    def processing_contract(self):
        if self.path == 'image_run' and self.state == 'known' and self.b01 is None:
            raise ValueError('B01_REQUIRED')
        if self.path in ('table_run', 'none') and self.b01 is not None:
            raise ValueError('B01_FORBIDDEN')
        if self.path == 'none' and self.steps:
            raise ValueError('PROCESSING_NONE_HAS_STEPS')
        if self.state == 'unknown' and self.transform_fingerprint is not None:
            raise ValueError('TRANSFORM_UNKNOWN_NOT_IDENTITY')
        chain = ([self.b01] if self.b01 else []) + self.steps
        if self.state == 'known' and any(step.fit_state in ('unfitted', 'unknown') for step in chain):
            raise ValueError('TRANSFORM_STATE_INCOMPLETE')
        if self.transform_fingerprint is not None and self.transform_fingerprint != transform_fingerprint(self):
            raise ValueError('TRANSFORM_FINGERPRINT_MISMATCH')
        return self


def transform_fingerprint(processing: Processing) -> str:
    if processing.state == 'unknown':
        raise ValueError('TRANSFORM_UNKNOWN_NOT_COMPARABLE')
    def step_value(step):
        value = step.model_dump(exclude={'fitted_state_ref'})
        return value
    values = processing.input_values.model_dump(exclude={'warnings', 'declaration_source'})
    return fingerprint({'profile': 'SA-TRANSFORM-1', 'path': processing.path, 'input_values': values,
                        'b01': step_value(processing.b01) if processing.b01 else None,
                        'steps': [step_value(step) for step in processing.steps]})


class FitInformation(Contract):
    scope: Literal['none', 'train', 'train_fold', 'exploratory', 'unknown']
    split_id: Identifier | None
    fold_id: Index | None
    training_fingerprint: Digest | None
    state_refs: list[RelativePath]

    @model_validator(mode='after')
    def fit_contract(self):
        if self.scope == 'unknown' and (self.split_id is not None or self.fold_id is not None or
                                        self.training_fingerprint is not None or self.state_refs):
            raise ValueError('FIT_UNKNOWN_INVALID')
        if self.scope in ('train', 'train_fold') and (self.split_id is None or self.training_fingerprint is None):
            raise ValueError('FIT_TRAIN_BINDING_REQUIRED')
        if self.scope == 'train_fold' and self.fold_id is None:
            raise ValueError('FIT_FOLD_REQUIRED')
        if self.scope != 'train_fold' and self.fold_id is not None:
            raise ValueError('FIT_FOLD_FORBIDDEN')
        if self.scope == 'none' and (self.split_id is not None or self.training_fingerprint is not None or self.state_refs):
            raise ValueError('FIT_NONE_INVALID')
        return self


class MissingStatistics(Contract):
    row_missing_storage: Literal['embedded', 'sidecar', 'summary_only'] | None
    row_missing_counts: list[Index] | None
    rows_with_missing: Index | None
    max_row_missing: Index | None
    row_missing_ref: RelativePath | None
    row_missing_sha256: Digest | None
    column_missing_counts: list[Index] | None
    all_missing_columns: list[Index] | None
    infinity_count: Index | None
    policy: Literal['preserve']
    target_policy: Literal['no_implicit_fill_or_drop']

    @model_validator(mode='after')
    def storage_contract(self):
        if self.row_missing_storage == 'embedded' and not self.row_missing_counts:
            raise ValueError('MISSING_ROW_COUNTS_REQUIRED')
        if self.row_missing_storage in ('sidecar', 'summary_only'):
            if self.row_missing_counts is not None:
                raise ValueError('MISSING_ROW_COUNTS_MUST_BE_EXTERNAL')
            if self.rows_with_missing is None or self.max_row_missing is None:
                raise ValueError('MISSING_ROW_SUMMARY_REQUIRED')
        if self.row_missing_storage == 'sidecar':
            if self.row_missing_ref is None or self.row_missing_sha256 is None:
                raise ValueError('MISSING_ROW_SIDECAR_REQUIRED')
        elif self.row_missing_ref is not None or self.row_missing_sha256 is not None:
            raise ValueError('MISSING_ROW_SIDECAR_FORBIDDEN')
        if self.row_missing_counts is not None:
            if self.rows_with_missing is not None and self.rows_with_missing != sum(n > 0 for n in self.row_missing_counts):
                raise ValueError('MISSING_ROW_SUMMARY_MISMATCH')
            if self.max_row_missing is not None and self.max_row_missing != max(self.row_missing_counts, default=0):
                raise ValueError('MISSING_ROW_SUMMARY_MISMATCH')
        return self


class ExportRecord(Contract):
    export_id: Identifier
    container: Literal['csv', 'npz', 'mat', 'envi']
    scope: Literal['table', 'full_cube']
    data_file: RelativePath
    metadata_file: RelativePath | None
    file_sha256: Digest | None
    created_at: Annotated[str, Field(pattern=r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$')]

    @model_validator(mode='after')
    def timestamp_contract(self):
        datetime.fromisoformat(self.created_at.replace('Z', '+00:00'))
        return self


class DataModelV2(Contract):
    kind: Literal['data_model_v2']
    schema_version: VersionTwo
    identity: Identity
    shape_kind: Literal['cube', 'spectral_table', 'feature_table']
    matrix: Matrix
    targets: Targets
    rows: RowAlignment | None
    spatial: SpatialCoordinates | None
    axis: Axis
    values: ValueSemantics
    processing: Processing
    fitting: FitInformation
    missing: MissingStatistics
    export: ExportRecord

    @model_validator(mode='after')
    def document_contract(self):
        cube = self.shape_kind == 'cube'
        allowed_axes = {'spectral_table': ('wavelength', 'unknown'),
                        'feature_table': ('component', 'feature', 'unknown')}
        if not cube and self.axis.axis_kind not in allowed_axes[self.shape_kind]:
            raise ValueError('SHAPE_AXIS_KIND_MISMATCH')
        if cube and self.export.container == 'csv':
            raise ValueError('CSV_CUBE_UNAVAILABLE: CSV only supports two-dimensional tables')
        if len(self.matrix.shape) != (3 if cube else 2) or self.matrix.array_name != ('cube' if cube else 'X'):
            raise ValueError('MATRIX_SHAPE_KIND_MISMATCH')
        if self.export.scope != ('full_cube' if cube else 'table'):
            raise ValueError('EXPORT_SCOPE_MISMATCH')
        if self.export.container == 'envi' and not cube:
            raise ValueError('ENVI_TABLE_UNAVAILABLE')
        if self.export.container == 'csv' and self.export.metadata_file is None:
            raise ValueError('CSV_METADATA_REQUIRED')
        if self.axis.feature_count != self.matrix.shape[-1]:
            raise ValueError('AXIS_FEATURE_COUNT_MISMATCH')
        features = self.matrix.shape[-1]
        count = self.matrix.shape[0] * self.matrix.shape[1] if cube else self.matrix.shape[0]
        if cube and (self.rows is not None or self.spatial is not None):
            raise ValueError('CUBE_ROW_ALIGNMENT_FORBIDDEN')
        if not cube:
            if self.rows is None or len(self.rows.row_ids) != count:
                raise ValueError('ROW_ALIGNMENT_REQUIRED')
            if self.spatial is not None:
                if len(self.spatial.rows) != count or len(self.spatial.cols) != count:
                    raise ValueError('COORDINATE_LENGTH')
                for source, row, col in zip(self.rows.source_ids, self.spatial.rows, self.spatial.cols):
                    if (row is None) != (col is None):
                        raise ValueError('COORDINATE_PAIR_REQUIRED')
                    if row is not None:
                        shape = self.spatial.source_shapes.get(source)
                        if shape is None or row >= shape[0] or col >= shape[1]:
                            raise ValueError('COORDINATE_OUT_OF_BOUNDS')
        missing = self.missing
        if self.identity.origin == 'legacy_readonly':
            if missing.row_missing_storage is not None:
                raise ValueError('LEGACY_MISSING_STORAGE_MUST_BE_UNKNOWN')
        elif cube:
            if missing.row_missing_storage not in ('sidecar', 'summary_only'):
                raise ValueError('CUBE_MISSING_STORAGE_INVALID')
        elif missing.row_missing_storage != 'embedded':
            raise ValueError('TABLE_MISSING_STORAGE_INVALID')
        if missing.row_missing_counts is not None and (len(missing.row_missing_counts) != count or any(n > features for n in missing.row_missing_counts)):
            raise ValueError('MISSING_ROW_COUNTS_INVALID')
        if ((missing.rows_with_missing is not None and missing.rows_with_missing > count) or
                (missing.max_row_missing is not None and missing.max_row_missing > features)):
            raise ValueError('MISSING_ROW_SUMMARY_OUT_OF_BOUNDS')
        if missing.all_missing_columns is not None and (missing.all_missing_columns != sorted(set(missing.all_missing_columns)) or any(i >= features for i in missing.all_missing_columns)):
            raise ValueError('ALL_MISSING_COLUMNS_INVALID')
        if missing.column_missing_counts is not None:
            if len(missing.column_missing_counts) != features or any(n > count for n in missing.column_missing_counts):
                raise ValueError('MISSING_COLUMN_COUNTS_INVALID')
            all_missing = [i for i, n in enumerate(missing.column_missing_counts) if n == count]
            if missing.all_missing_columns != all_missing:
                raise ValueError('ALL_MISSING_COLUMNS_INVALID')
            if missing.row_missing_counts is not None and sum(missing.row_missing_counts) != sum(missing.column_missing_counts):
                raise ValueError('MISSING_COUNTS_DISAGREE')
        if self.targets.missing_count is not None and self.targets.missing_count > count:
            raise ValueError('TARGET_MISSING_COUNT_INVALID')
        if self.identity.origin == 'native_v2':
            if self.identity.snapshot_id is None or self.identity.data_fingerprint is None:
                raise ValueError('NATIVE_SNAPSHOT_REQUIRED')
            if self.matrix.storage_dtype == 'unknown' or self.matrix.precision == 'unknown':
                raise ValueError('NATIVE_PRECISION_REQUIRED')
            required_missing = [missing.column_missing_counts, missing.all_missing_columns, missing.infinity_count]
            required_missing.extend([missing.rows_with_missing, missing.max_row_missing] if cube else [missing.row_missing_counts])
            if any(value is None for value in required_missing):
                raise ValueError('NATIVE_MISSING_STATISTICS_REQUIRED')
            if self.axis.axis_kind != 'unknown' and self.axis.axis_sha256 is None:
                raise ValueError('NATIVE_AXIS_DIGEST_REQUIRED')
            if self.processing.state == 'known' and self.processing.transform_fingerprint is None:
                raise ValueError('NATIVE_TRANSFORM_DIGEST_REQUIRED')
            if self.rows and any(value is None for value in [*self.rows.row_ids, *self.rows.source_ids]):
                raise ValueError('NATIVE_ROW_IDENTITY_REQUIRED')
        return self


class InputSnapshot(Contract):
    resource_id: Identifier
    snapshot_id: Identifier
    data_fingerprint: Digest


class PlanVariant(Contract):
    variant_id: Identifier
    baseline: bool
    recipe_version_id: Identifier | None
    steps: list[TransformStep]

    @model_validator(mode='after')
    def baseline_contract(self):
        if self.baseline and (self.steps or self.recipe_version_id is not None):
            raise ValueError('BASELINE_REQUIRES_EMPTY_STEPS_AND_NO_RECIPE')
        if not self.baseline and not self.steps:
            raise ValueError('NON_BASELINE_STEPS_REQUIRED')
        return self


class ActionBase(Contract):
    card_id: Identifier
    idempotency_key: IdempotencyKey
    plan_id: Identifier
    plan_revision: Index
    inputs: Annotated[list[InputSnapshot], Field(min_length=1)]

    @model_validator(mode='after')
    def input_contract(self):
        if len({item.resource_id for item in self.inputs}) != len(self.inputs):
            raise ValueError('ACTION_INPUT_DUPLICATE')
        return self

    def intent_sha256(self) -> str:
        return fingerprint(self.model_dump(exclude={'idempotency_key'}))


class AddToPlan(ActionBase):
    kind: Literal['operator_add_to_plan']
    steps: Annotated[list[TransformStep], Field(min_length=1)]
    insert_at: Index


class ExecuteOnce(ActionBase):
    kind: Literal['operator_execute_once']
    variant: PlanVariant


class ComparePlans(ActionBase):
    kind: Literal['operator_compare_plans']
    variants: Annotated[list[PlanVariant], Field(min_length=2)]
    split_id: Identifier | None
    seed: Index

    @model_validator(mode='after')
    def variants_contract(self):
        if len({item.variant_id for item in self.variants}) != len(self.variants):
            raise ValueError('ACTION_VARIANT_DUPLICATE')
        return self


UiActionV2 = Annotated[AddToPlan | ExecuteOnce | ComparePlans, Field(discriminator='kind')]


class ActionCard(Contract):
    kind: Literal['operator_action_card']
    project_id: Identifier
    session_id: Identifier
    card_id: Identifier
    idempotency_key: IdempotencyKey
    intent_sha256: Digest
    issued_at_ms: Index
    expires_at_ms: Index

    @model_validator(mode='after')
    def time_contract(self):
        if self.expires_at_ms <= self.issued_at_ms:
            raise ValueError('ACTION_TIME_RANGE_INVALID')
        return self


class PriorReceipt(Contract):
    idempotency_key: IdempotencyKey
    intent_sha256: Digest
    receipt_id: Identifier
    task_id: Identifier | None


class SubmissionCheck(Contract):
    """Server-only validation fixture; these trusted fields are not a request."""
    kind: Literal['operator_submission_check']
    action: UiActionV2
    card: ActionCard
    server_project_id: Identifier
    server_session_id: Identifier
    current_intent_sha256: Digest
    now_ms: Index
    prior: PriorReceipt | None

    @model_validator(mode='after')
    def submission_contract(self):
        action, card = self.action, self.card
        if card.project_id != self.server_project_id or card.session_id != self.server_session_id:
            raise ValueError('ACTION_SCOPE_MISMATCH')
        if action.card_id != card.card_id or action.idempotency_key != card.idempotency_key:
            raise ValueError('ACTION_CARD_MISMATCH')
        if self.now_ms < card.issued_at_ms or self.now_ms >= card.expires_at_ms:
            raise ValueError('ACTION_EXPIRED')
        digest = action.intent_sha256()
        if digest != card.intent_sha256 or digest != self.current_intent_sha256:
            raise ValueError('ACTION_STALE')
        if self.prior is not None and (self.prior.idempotency_key != action.idempotency_key or self.prior.intent_sha256 != digest):
            raise ValueError('ACTION_IDEMPOTENCY_CONFLICT')
        return self

    @property
    def disposition(self) -> Literal['new', 'replay']:
        return 'new' if self.prior is None else 'replay'


class RegionMapPolicy(Contract):
    """Declaration only; coverage/raster replay lives outside this package."""
    kind: Literal['region_map_policy']
    order: Literal['document_regions']
    add: Literal['last_add_wins']
    erase: Literal['clear']
    uncertain: Literal['clear']
    key: Literal['source_id+region_id']
    unknown_value: UnknownRegion
    changes_label_map: FalseOnly
    changes_raster_rule_version: FalseOnly


class RegionIndexEntry(Contract):
    source_id: Identifier
    region_id: Identifier


class RegionMap(Contract):
    """Output description only; does not read an array or replay regions."""
    kind: Literal['region_map']
    array_ref: RelativePath
    region_index: list[RegionIndexEntry]

    @model_validator(mode='after')
    def index_contract(self):
        keys = [(entry.source_id, entry.region_id) for entry in self.region_index]
        if len(set(keys)) != len(keys):
            raise ValueError('REGION_INDEX_DUPLICATE')
        return self


class PredictionCompatibility(Contract):
    """Compatibility assertion, not prediction or artifact verification."""
    kind: Literal['prediction_compatibility']
    expected_axis: Axis
    actual_axis: Axis
    expected_transform_fingerprint: Digest | None
    actual_transform_fingerprint: Digest | None

    @model_validator(mode='after')
    def compatibility_contract(self):
        axes = (self.expected_axis, self.actual_axis)
        if any(axis.axis_kind == 'unknown' or axis.axis_sha256 is None for axis in axes):
            raise ValueError('PREDICTION_AXIS_UNKNOWN')
        if self.expected_axis.axis_sha256 != self.actual_axis.axis_sha256:
            raise ValueError('PREDICTION_AXIS_MISMATCH')
        if self.expected_transform_fingerprint is None or self.actual_transform_fingerprint is None:
            raise ValueError('PREDICTION_TRANSFORM_UNKNOWN')
        if self.expected_transform_fingerprint != self.actual_transform_fingerprint:
            raise ValueError('PREDICTION_TRANSFORM_MISMATCH')
        return self


def export_schema() -> dict:
    """Return JSON Schema as a value; callers own any serialization or IO."""
    document = Annotated[DataModelV2 | AddToPlan | ExecuteOnce | ComparePlans | ActionCard |
                         SubmissionCheck | RegionMapPolicy | RegionMap | PredictionCompatibility, Field(discriminator='kind')]
    schema = TypeAdapter(document).json_schema()
    schema['$schema'] = 'https://json-schema.org/draft/2020-12/schema'
    schema['$id'] = 'urn:spectrumagent:contracts:v2'
    schema['title'] = 'SpectrumAgent data and execution contracts v2'
    return schema
