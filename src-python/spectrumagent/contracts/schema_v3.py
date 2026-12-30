"""Pure CSV dataset v3 declarations. No IO, clocks, migration or execution."""
from hashlib import sha256
import json
from typing import Annotated, Literal
import unicodedata

from pydantic import AfterValidator, BeforeValidator, Field, StrictBool, TypeAdapter, model_validator

from .schema_v2 import (
    Axis, Contract, Digest, FitInformation, Index, Matrix, MissingStatistics, OperationIdentity,
    Number, Positive, Processing, RegionMapPolicy, SpatialCoordinates,
    ValueSemantics, VersionTwo, axis_fingerprint, fingerprint,
)


def strict_integer(value):
    if type(value) is not int:
        raise ValueError('INTEGER_LITERAL_TYPE_INVALID')
    return value


def identifier(value):
    value.encode('utf-8')
    if value != unicodedata.normalize('NFC', value) or value != value.strip() or value == 'unknown':
        raise ValueError('IDENTIFIER_NOT_CANONICAL')
    return value


Id = Annotated[str, Field(min_length=1, max_length=160, pattern=r'^[^\x00-\x1f\x7f]+$'), AfterValidator(identifier)]
_ID_ADAPTER = TypeAdapter(Id)
VersionThree = Annotated[Literal[3], BeforeValidator(strict_integer)]
Zero = Annotated[Literal[0], BeforeValidator(strict_integer)]
One = Annotated[Literal[1], BeforeValidator(strict_integer)]


class Identity(Contract):
    project_id: Id
    artifact_id: Id
    snapshot_id: Id
    data_fingerprint: Digest
    origin: Literal['native_v3']


class ParentBase(Contract):
    project_id: Id
    artifact_id: Id
    snapshot_id: Id | None
    data_fingerprint: Digest | None
    content_sha256: Digest

class ParentV2(ParentBase):
    kind: Literal['data_model_v2']
    schema_version: VersionTwo


class ParentV3(ParentBase):
    kind: Literal['data_model_v3']
    schema_version: VersionThree
    snapshot_id: Id
    data_fingerprint: Digest


class LegacyParent(ParentBase):
    kind: Literal['legacy_dataset']
    schema_version: None
    snapshot_id: None
    data_fingerprint: None


ParentArtifact = Annotated[ParentV2 | ParentV3 | LegacyParent, Field(discriminator='kind')]


class ProtocolReference(Contract):
    protocol_id: Id
    protocol_version: Positive
    sha256: Digest


def verify_protocol_reference(reference: ProtocolReference, payload: dict) -> None:
    """Check caller-supplied protocol identity and bytes-independent canonical digest."""
    reference = ProtocolReference.model_validate(reference.model_dump())
    if (type(payload) is not dict or payload.get('protocol_id') != reference.protocol_id or
            type(payload.get('protocol_version')) is not int or
            payload['protocol_version'] != reference.protocol_version or fingerprint(payload) != reference.sha256):
        raise ValueError('PROTOCOL_REFERENCE_MISMATCH')


class Targets(Contract):
    kind: Literal['classification', 'regression', 'none']
    dtype: Literal['integer', 'float64', 'utf8', 'none']
    unit: Id | None
    classes: dict[str, str]
    missing_count: Index

    @model_validator(mode='after')
    def target_contract(self):
        if self.kind == 'none':
            if self.dtype != 'none' or self.unit is not None or self.classes or self.missing_count != 0:
                raise ValueError('TARGET_NONE_INVALID')
        elif self.kind == 'regression':
            if self.dtype not in ('integer', 'float64') or self.classes:
                raise ValueError('TARGET_REGRESSION_INVALID')
        elif self.dtype not in ('integer', 'utf8') or not self.classes or self.unit is not None:
            raise ValueError('TARGET_CLASSES_REQUIRED')
        for key, display in self.classes.items():
            if not key or any(ord(c) < 32 or ord(c) == 127 for c in key) or not display or unicodedata.normalize('NFC', key) != key:
                raise ValueError('TARGET_CLASS_TEXT_INVALID')
            if self.dtype == 'integer':
                try:
                    value = int(key)
                except ValueError as error:
                    raise ValueError('TARGET_CLASS_INTEGER_INVALID') from error
                if str(value) != key or not -(2**63) <= value < 2**63:
                    raise ValueError('TARGET_CLASS_INTEGER_INVALID')
        return self


class RowAlignment(Contract):
    row_ids: list[Id]
    source_ids: list[Id]
    region_ids: list[Id | None]
    sample_ids: list[Id | None]
    batch_ids: list[Id | None]
    group_ids: list[Id | None]
    grouping_basis: Literal['source', 'sample', 'batch', 'unknown']
    grouping_scope_id: Id | None
    sample_mapping_status: Literal['user_confirmed', 'unknown']

    @model_validator(mode='after')
    def alignment_contract(self):
        arrays = [self.row_ids, self.source_ids, self.region_ids, self.sample_ids, self.batch_ids, self.group_ids]
        if len({len(a) for a in arrays}) != 1 or not self.row_ids:
            raise ValueError('ROW_ALIGNMENT_LENGTH')
        if len(set(self.row_ids)) != len(self.row_ids):
            raise ValueError('ROW_ID_DUPLICATE')
        if any(s is not None for s in self.sample_ids) and self.sample_mapping_status != 'user_confirmed':
            raise ValueError('SAMPLE_MAPPING_NOT_CONFIRMED')
        if self.grouping_basis == 'unknown':
            if self.grouping_scope_id is not None or any(g is not None for g in self.group_ids):
                raise ValueError('GROUP_UNKNOWN_NOT_IDENTITY')
        else:
            if self.grouping_scope_id is None:
                raise ValueError('GROUP_SCOPE_REQUIRED')
            values = {'source': self.source_ids, 'sample': self.sample_ids, 'batch': self.batch_ids}[self.grouping_basis]
            if any(v is None or g != self.grouping_basis + ':' + v for v, g in zip(values, self.group_ids)):
                raise ValueError('GROUP_DERIVATION_INVALID')
        return self


class BatchDeclaration(Contract):
    kind: Literal['acquisition']
    declaration_source: Literal['user', 'verified_metadata']
    declaration_id: Id
    revision: Positive
    evidence_sha256: Digest
    ordinary_without_complete_batches_confirmed: StrictBool


class Pixel(Contract):
    source_id: Id
    row: Index
    col: Index


class SpecifiedParams(Contract):
    coordinates: Annotated[list[Pixel], Field(min_length=1)]
    duplicate_policy: Literal['reject']
    invalid_policy: Literal['reject']

    @model_validator(mode='after')
    def unique_coordinates(self):
        keys = [(p.source_id, p.row, p.col) for p in self.coordinates]
        if len(keys) != len(set(keys)):
            raise ValueError('EXTRACTION_DUPLICATE_PIXEL')
        return self


class CenterParams(Contract):
    distance: Literal['squared_euclidean_to_geometric_centroid']
    tie_break: Literal['row_then_col']
    selection_domain: Literal['final_valid_region']


class StrideParams(Contract):
    step: Positive
    origin_row: Zero
    origin_col: Zero
    grid_scope: Literal['original_image']


class MeanParams(Contract):
    accumulation_dtype: Literal['float64']
    nonfinite_policy: Literal['propagate']


class MedianParams(Contract):
    statistic: Literal['exact_global_median']
    even_count: Literal['mean_of_middle_two']
    nonfinite_policy: Literal['propagate']


class FiniteRule(Contract):
    kind: Literal['finite_spectrum']


class BandRangeRule(Contract):
    kind: Literal['band_range']
    band_index: Index
    minimum: Number | None
    maximum: Number | None

    @model_validator(mode='after')
    def range_contract(self):
        if (self.minimum is None and self.maximum is None or
                self.minimum is not None and self.maximum is not None and self.minimum > self.maximum):
            raise ValueError('QUALITY_RANGE_INVALID')
        return self


QualityRule = Annotated[FiniteRule | BandRangeRule, Field(discriminator='kind')]


class QualityDisabled(Contract):
    mode: Literal['disabled']


class QualityEnabled(Contract):
    mode: Literal['enabled']
    rules: Annotated[list[QualityRule], Field(min_length=1)]
    combination: Literal['all']


class ErodedParams(MeanParams):
    radius: Positive
    structure: Literal['square']
    iterations: One
    outside_image: Literal['invalid']
    region_policy: Literal['separate_final_regions_preserve_holes']
    minimum_retained_pixels: Positive
    insufficient_policy: Literal['fail_region_no_fallback']
    quality_filter: Annotated[QualityDisabled | QualityEnabled, Field(discriminator='mode')]


class ExtractionBase(Contract):
    definition_version: One
    implementation: OperationIdentity | None

    @model_validator(mode='after')
    def identity_contract(self):
        if self.implementation is not None:
            if (self.implementation.canonical_id != 'spectral.extract.' + self.method or
                    self.implementation.adapter != 'extraction.image'):
                raise ValueError('EXTRACTION_IDENTITY_MISMATCH')
            _ID_ADAPTER.validate_python(self.implementation.implementation_version)
        return self


class SpecifiedPixels(ExtractionBase):
    method: Literal['specified_pixels']
    params: SpecifiedParams
    row_semantics: Literal['pixel']


class RegionCenter(ExtractionBase):
    method: Literal['region_center']
    params: CenterParams
    row_semantics: Literal['pixel']


class Stride(ExtractionBase):
    method: Literal['stride']
    params: StrideParams
    row_semantics: Literal['pixel']


class RegionMean(ExtractionBase):
    method: Literal['region_mean']
    params: MeanParams
    row_semantics: Literal['region_aggregate']


class RegionMedian(ExtractionBase):
    method: Literal['region_median']
    params: MedianParams
    row_semantics: Literal['region_aggregate']


class ErodedMean(ExtractionBase):
    method: Literal['eroded_mean']
    params: ErodedParams
    row_semantics: Literal['region_aggregate']


class PatchParams(Contract):
    patch_size: Annotated[int, Field(ge=3)]
    max_per_class: Positive | None
    max_per_region: Positive | None
    seed: Annotated[int, Field(ge=0, le=2**32-1)]
    finite_spectrum: StrictBool

    @model_validator(mode='after')
    def odd(self):
        if self.patch_size % 2 == 0:
            raise ValueError('采样块边长须为奇数')
        return self


class ClusterParams(Contract):
    n_clusters: Annotated[int, Field(ge=2)]
    metric: Literal['cosine','euclidean']
    representative: Literal['mean','median']
    seed: Annotated[int, Field(ge=0, le=2**32-1)]
    finite_spectrum: StrictBool


class PatchMean(ExtractionBase):
    method: Literal['patch_mean']
    params: PatchParams
    row_semantics: Literal['region_aggregate']


class RegionCluster(ExtractionBase):
    method: Literal['region_cluster']
    params: ClusterParams
    row_semantics: Literal['region_aggregate']


Extraction = Annotated[PatchMean | RegionCluster | SpecifiedPixels | RegionCenter | Stride | RegionMean | RegionMedian | ErodedMean, Field(discriminator='method')]


class SourceEvidence(Contract):
    source_id: Id
    source_parts: dict[Id, Digest]
    feature_count: Positive
    annotation_version_id: Id
    annotation_sha256: Digest
    raster_rule_version: One

    @model_validator(mode='after')
    def parts_required(self):
        if not self.source_parts:
            raise ValueError('SOURCE_PARTS_REQUIRED')
        return self


class Support(Contract):
    original_pixels: Positive
    filtered_pixels: Positive
    participating_pixels: Positive
    support_sha256: Digest

    @model_validator(mode='after')
    def counts_contract(self):
        if not self.original_pixels >= self.filtered_pixels >= self.participating_pixels:
            raise ValueError('SUPPORT_COUNTS_INVALID')
        return self


class ClusterSupport(Support):
    cluster_id: Positive
    cluster_size: Positive
    zero_norm_removed: Index


PREFIX_COLUMNS = ('row_id', 'source_id', 'region_id', 'sample_id', 'batch_id', 'group_id', 'row', 'col', 'y')


def feature_columns(count: int) -> list[str]:
    if type(count) is not int or count < 1:
        raise ValueError('CSV_FEATURE_COUNT_INVALID')
    return [f'f{i:06d}' for i in range(1, count + 1)]


class CsvDescription(Contract):
    profile: Literal['SA-CSV-3']
    feature_columns: Annotated[list[str], Field(min_length=1)]
    sha256: Digest


class DataModelV3(Contract):
    kind: Literal['data_model_v3']
    schema_version: VersionThree
    identity: Identity
    creation: Literal['extraction', 'external_csv', 'derived']
    parents: list[ParentArtifact]
    protocol_ref: ProtocolReference | None
    shape_kind: Literal['spectral_table', 'feature_table']
    matrix: Matrix
    targets: Targets
    rows: RowAlignment
    spatial: SpatialCoordinates
    axis: Axis
    values: ValueSemantics
    processing: Processing
    fitting: FitInformation
    missing: MissingStatistics
    csv: CsvDescription
    batch_declaration: BatchDeclaration
    extraction: Extraction | None
    sources: list[SourceEvidence]
    region_map_policy: RegionMapPolicy | None
    support: list[ClusterSupport | Support | None]

    @model_validator(mode='after')
    def document_contract(self):
        n, b = self.matrix.shape if len(self.matrix.shape) == 2 else (0, 0)
        if self.matrix.array_name != 'X' or not n or b != self.axis.feature_count:
            raise ValueError('TABLE_SHAPE_INVALID')
        if self.csv.feature_columns != feature_columns(b):
            raise ValueError('CSV_FEATURE_ORDER_INVALID')
        if self.shape_kind == 'spectral_table' and self.axis.axis_kind not in ('wavelength', 'unknown'):
            raise ValueError('SHAPE_AXIS_KIND_MISMATCH')
        if self.shape_kind == 'feature_table' and self.axis.axis_kind not in ('component', 'feature', 'unknown'):
            raise ValueError('SHAPE_AXIS_KIND_MISMATCH')
        if self.axis.axis_kind != 'unknown' and self.axis.axis_sha256 != axis_fingerprint(self.axis):
            raise ValueError('AXIS_DIGEST_REQUIRED')
        if self.processing.state == 'known' and self.processing.transform_fingerprint is None:
            raise ValueError('TRANSFORM_DIGEST_REQUIRED')
        if self.matrix.storage_dtype == 'unknown' or self.matrix.precision == 'unknown' or self.matrix.value_origin == 'unknown':
            raise ValueError('CSV_PRECISION_REQUIRED')
        if self.matrix.value_origin == 'computed' and self.matrix.precision not in ('float64', 'float32_lossy'):
            raise ValueError('COMPUTED_PRECISION_INVALID')
        if len(self.rows.row_ids) != n or len(self.spatial.rows) != n or len(self.spatial.cols) != n or len(self.support) != n:
            raise ValueError('ROW_ALIGNMENT_LENGTH')
        if self.targets.missing_count > n:
            raise ValueError('TARGET_MISSING_COUNT_INVALID')
        missing_batch = any(v is None for v in self.rows.batch_ids)
        if self.batch_declaration.ordinary_without_complete_batches_confirmed != missing_batch:
            raise ValueError('BATCH_MISSING_DECLARATION_REQUIRED')
        keys = [(p.project_id, p.artifact_id, p.snapshot_id) for p in self.parents]
        if len(set(keys)) != len(keys) or any(p.project_id != self.identity.project_id for p in self.parents):
            raise ValueError('PARENT_REFERENCE_INVALID')
        if (self.identity.project_id, self.identity.artifact_id, self.identity.snapshot_id) in keys:
            raise ValueError('PARENT_SELF_REFERENCE')
        if (self.creation == 'derived') != bool(self.parents):
            raise ValueError('PARENT_LINEAGE_REQUIRED')
        if self.creation == 'extraction' and self.extraction is None:
            raise ValueError('EXTRACTION_DECLARATION_REQUIRED')
        if self.creation == 'external_csv' and self.extraction is not None:
            raise ValueError('EXTERNAL_EXTRACTION_NOT_INVENTED')
        source_ids = [s.source_id for s in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError('SOURCE_EVIDENCE_DUPLICATE')
        if self.extraction is None:
            if self.sources or self.region_map_policy is not None or any(s is not None for s in self.support):
                raise ValueError('EXTRACTION_EVIDENCE_FORBIDDEN')
        elif set(source_ids) != set(self.rows.source_ids) or self.region_map_policy is None:
            raise ValueError('EXTRACTION_SOURCE_EVIDENCE_REQUIRED')
        if self.creation == 'extraction':
            if any(s.feature_count != b for s in self.sources) or self.processing.path != 'none':
                raise ValueError('EXTRACTION_IMPLICIT_TRANSFORM_FORBIDDEN')
        source_features = {s.source_id: s.feature_count for s in self.sources}
        pixel_keys = []
        for i, (source, region, row, col, support) in enumerate(zip(self.rows.source_ids, self.rows.region_ids, self.spatial.rows, self.spatial.cols, self.support)):
            if (row is None) != (col is None):
                raise ValueError('COORDINATE_PAIR_REQUIRED')
            if row is not None:
                shape = self.spatial.source_shapes.get(source)
                if shape is None or row >= shape[0] or col >= shape[1]:
                    raise ValueError('COORDINATE_OUT_OF_BOUNDS')
            if self.extraction is None:
                continue
            if support is None or region is None or source not in self.spatial.source_shapes:
                raise ValueError('EXTRACTION_SUPPORT_REQUIRED')
            shape = self.spatial.source_shapes[source]
            if support.original_pixels > shape[0]*shape[1]:
                raise ValueError('SUPPORT_EXCEEDS_SOURCE')
            if self.extraction.row_semantics == 'pixel':
                if row is None or support.participating_pixels != 1:
                    raise ValueError('PIXEL_COORDINATE_REQUIRED')
                if isinstance(self.extraction, Stride) and (row % self.extraction.params.step or col % self.extraction.params.step):
                    raise ValueError('STRIDE_GLOBAL_GRID_MISMATCH')
                pixel_keys.append((source, row, col))
            elif row is not None or self.matrix.value_origin != 'computed':
                raise ValueError('AGGREGATE_COORDINATE_OR_PRECISION_INVALID')
            if isinstance(self.extraction, RegionCluster):
                if (not isinstance(support, ClusterSupport) or support.cluster_size != support.participating_pixels
                        or support.cluster_id > self.extraction.params.n_clusters):
                    raise ValueError('CLUSTER_SUPPORT_INVALID')
            elif isinstance(support, ClusterSupport):
                raise ValueError('UNEXPECTED_CLUSTER_SUPPORT')
            if isinstance(self.extraction, PatchMean) and support.participating_pixels != self.extraction.params.patch_size**2:
                raise ValueError('PATCH_SUPPORT_INVALID')
            if isinstance(self.extraction, (RegionMean, RegionMedian)) and not support.original_pixels == support.filtered_pixels == support.participating_pixels:
                raise ValueError('AGGREGATE_IMPLICIT_FILTER_FORBIDDEN')
            if isinstance(self.extraction, ErodedMean):
                if (support.participating_pixels < self.extraction.params.minimum_retained_pixels or support.filtered_pixels != support.participating_pixels or
                        min(shape) < 2*self.extraction.params.radius+1):
                    raise ValueError('ERODED_SUPPORT_INSUFFICIENT')
                quality = self.extraction.params.quality_filter
                if isinstance(quality, QualityEnabled) and any(isinstance(r, BandRangeRule) and r.band_index >= source_features[source] for r in quality.rules):
                    raise ValueError('QUALITY_BAND_OUT_OF_BOUNDS')
        if len(set(pixel_keys)) != len(pixel_keys):
            raise ValueError('EXTRACTION_DUPLICATE_PIXEL')
        if isinstance(self.extraction, SpecifiedPixels):
            actual = [(s, r, c) for s, r, c in zip(self.rows.source_ids, self.spatial.rows, self.spatial.cols)]
            expected = [(p.source_id, p.row, p.col) for p in self.extraction.params.coordinates]
            if actual != expected:
                raise ValueError('SPECIFIED_PIXEL_ORDER_MISMATCH')
        if isinstance(self.extraction, (RegionCenter, RegionMean, RegionMedian, ErodedMean)):
            regions = list(zip(self.rows.source_ids, self.rows.region_ids))
            if len(regions) != len(set(regions)):
                raise ValueError('EXTRACTION_REGION_DUPLICATE')
        m = self.missing
        if (m.row_missing_storage != 'embedded' or m.row_missing_counts is None or len(m.row_missing_counts) != n or
                m.column_missing_counts is None or len(m.column_missing_counts) != b or
                m.rows_with_missing is None or m.max_row_missing is None or m.infinity_count is None):
            raise ValueError('MISSING_STATISTICS_REQUIRED')
        if (any(c > b for c in m.row_missing_counts) or any(c > n for c in m.column_missing_counts) or
                sum(m.row_missing_counts) != sum(m.column_missing_counts) or
                m.all_missing_columns != [i for i, c in enumerate(m.column_missing_counts) if c == n] or
                m.infinity_count > n*b or m.rows_with_missing > n or m.max_row_missing > b):
            raise ValueError('MISSING_STATISTICS_INVALID')
        if self.matrix.storage_dtype.startswith(('int', 'uint')) and (sum(m.row_missing_counts) or m.infinity_count):
            raise ValueError('INTEGER_NONFINITE_STATISTICS_INVALID')
        if self.identity.data_fingerprint != dataset_fingerprint(self):
            raise ValueError('DATASET_FINGERPRINT_MISMATCH')
        return self


def dataset_fingerprint(document: DataModelV3 | dict) -> str:
    """SA-DATASET-3: all declared content except allocation identity; includes CSV SHA."""
    value = document.model_dump() if isinstance(document, DataModelV3) else dict(document)
    value.pop('identity', None)
    return fingerprint({'profile': 'SA-DATASET-3', 'content': value})


def require_complete_batches(document: DataModelV3, row_ids: list[str]) -> dict[str, str]:
    """Pure precondition for caller-selected rows, NOT experiment acceptance or a split."""
    document = DataModelV3.model_validate(document.model_dump())
    known = dict(zip(document.rows.row_ids, document.rows.batch_ids))
    if (type(row_ids) is not list or not row_ids or any(type(r) is not str for r in row_ids) or
            len(set(row_ids)) != len(row_ids) or any(r not in known or known[r] is None for r in row_ids)):
        raise ValueError('CROSS_BATCH_IDENTITY_INCOMPLETE')
    return {r: known[r] for r in row_ids}


def verify_batch_declaration(document: DataModelV3, evidence: dict) -> None:
    """Verify supplied declaration content, not its authority or any experiment task."""
    document = DataModelV3.model_validate(document.model_dump())
    declaration = document.batch_declaration
    expected = {'kind': 'acquisition', 'declaration_id': declaration.declaration_id,
                'revision': declaration.revision, 'declaration_source': declaration.declaration_source,
                'row_ids': document.rows.row_ids, 'source_ids': document.rows.source_ids,
                'batch_ids': document.rows.batch_ids,
                'ordinary_without_complete_batches_confirmed': declaration.ordinary_without_complete_batches_confirmed}
    if (type(evidence) is not dict or set(evidence) != set(expected) or
            any(type(evidence.get(k)) is not type(v) or evidence[k] != v for k, v in expected.items()) or
            fingerprint(evidence) != declaration.evidence_sha256):
        raise ValueError('BATCH_DECLARATION_MISMATCH')


def support_fingerprint(source_id: str, region_id: str, pixels: list[list[int]]) -> str:
    """Hash supplied participating coordinates; never select, erode, sort or sample."""
    _ID_ADAPTER.validate_python(source_id)
    _ID_ADAPTER.validate_python(region_id)
    if not isinstance(source_id, str) or not isinstance(region_id, str):
        raise ValueError('CANONICAL_TYPE_INVALID')
    if type(pixels) is not list or not pixels:
        raise ValueError('SUPPORT_COORDINATES_INVALID')
    # A patch table can contain millions of pairs. Validate without a generator per point
    # or a second list slice, retaining the type/range error priority for malformed rows.
    previous = None
    unordered = False
    for point in pixels:
        if type(point) is not list or len(point) != 2:
            raise ValueError('SUPPORT_COORDINATES_INVALID')
        y, x = point
        if (type(y) is not int or type(x) is not int
                or not 0 <= y <= 9007199254740991 or not 0 <= x <= 9007199254740991):
            raise ValueError('SUPPORT_COORDINATES_INVALID')
        if previous is not None and point <= previous:
            unordered = True
        previous = point
    if unordered:
        raise ValueError('SUPPORT_COORDINATES_ORDER_OR_DUPLICATE')
    # This fixed schema has only ASCII keys, canonical NFC identifiers and
    # bounded integer coordinates. Compact sorted JSON is byte-for-byte
    # SA-CJSON-1 here, without Decimal conversion for millions of pixel indices.
    payload = dict(profile='SA-SUPPORT-1', source_id=source_id, region_id=region_id,
                   coordinate_base=0, pixels=pixels)
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return sha256(canonical.encode('utf-8')).hexdigest()


def verify_support(document: DataModelV3, evidence: list[dict]) -> None:
    """Match caller-supplied support to declared rows/counts; geometry remains external."""
    document = DataModelV3.model_validate(document.model_dump())
    if type(evidence) is not list or document.extraction is None or len(evidence) != len(document.rows.row_ids):
        raise ValueError('SUPPORT_EVIDENCE_LENGTH')
    for i, value in enumerate(evidence):
        if type(value) is not dict or set(value) != {'row_id','source_id','region_id','pixels'} or any(value[k] != expected for k, expected in [
                ('row_id',document.rows.row_ids[i]),('source_id',document.rows.source_ids[i]),('region_id',document.rows.region_ids[i])]):
            raise ValueError('SUPPORT_ROW_IDENTITY_MISMATCH')
        digest = support_fingerprint(value['source_id'],value['region_id'],value['pixels'])
        shape = document.spatial.source_shapes[value['source_id']]
        if (digest != document.support[i].support_sha256 or len(value['pixels']) != document.support[i].participating_pixels or
                any(r >= shape[0] or col >= shape[1] for r,col in value['pixels'])):
            raise ValueError('SUPPORT_CONTENT_MISMATCH')
        if document.extraction.row_semantics == 'pixel' and value['pixels'] != [[document.spatial.rows[i],document.spatial.cols[i]]]:
            raise ValueError('SUPPORT_PIXEL_MISMATCH')


def export_schema() -> dict:
    schema = DataModelV3.model_json_schema()
    schema.update({'$schema': 'https://json-schema.org/draft/2020-12/schema',
                   '$id': 'urn:spectrumagent:contracts:v3', 'title': 'SpectrumAgent CSV dataset v3'})
    return schema
