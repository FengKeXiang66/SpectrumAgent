"""SA-SAMPLE-SET-1. Pure declarations, independent of CSV and storage."""
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from spectrumagent.contracts import schema_v2 as v2, schema_v3 as v3
from spectrumagent.contracts.schema_v2 import Contract, Digest, Index, Positive
from spectrumagent.contracts.schema_v3 import Id


def require(condition):
    if not condition:
        raise ValueError('SAMPLE_SET_INCONSISTENT')


class Identity(Contract):
    project_id: Id
    asset_id: Id
    snapshot_id: Id
    role: Literal['unassigned', 'train', 'test'] = 'unassigned'
    split_id: Id | None = None

    @model_validator(mode='after')
    def role_binding(self):
        require((self.role == 'unassigned') == (self.split_id is None))
        return self


class Parent(Contract):
    identity: Identity
    fingerprint: Digest
    row_count: Positive
    indices: list[Index]


class V3Origin(Contract):
    identity: v3.Identity
    csv_sha256: Digest
    metadata_sha256: Digest
    evidence_sha256: Digest
    parents: list[v3.ParentArtifact]
    batch: v3.BatchDeclaration
    protocol_ref: v3.ProtocolReference | None
    protocol: dict[str, JsonValue] | None


class FoldGroups(Contract):
    scope_id: Id
    group_ids: list[Id]


def mapping_digest(rows):
    return v2.fingerprint(dict(profile='SA-MAPPING-1', row_ids=rows.row_ids,
                               source_ids=rows.source_ids, sample_ids=rows.sample_ids))


class MappingEvidence(Contract):
    # A V3 declaration is traceable, but not an independent confirmation.
    source: Literal['v3_declaration', 'local_confirmation']
    reference: Id
    evidence_sha256: Digest
    rows_sha256: Digest


class Confirmation(Contract):
    """Independent local record. Its contents are never looked up by a path in a snapshot."""
    project_id: Id
    reference: Id
    revision: Positive
    # row_id -> [source_id, sample_id]
    assignments: dict[Id, Annotated[list[Id], Field(min_length=2, max_length=2)]]

    def evidence(self, rows):
        require(any(rows.sample_ids))
        for rid, source, sample in zip(rows.row_ids, rows.source_ids, rows.sample_ids):
            require(self.assignments.get(rid) == (None if sample is None else [source, sample]))
        return MappingEvidence(source='local_confirmation', reference=self.reference,
                               evidence_sha256=v2.fingerprint(self.model_dump()), rows_sha256=mapping_digest(rows))


class LossRequest(Contract):
    precision: Literal['float32_lossy']
    requested_by: Literal['caller', 'user']
    max_absolute_error: Annotated[float, Field(ge=0)]


class Conversion(Contract):
    request: LossRequest
    baseline_dtype: v2.DType
    baseline_sha256: Digest
    baseline_rows_sha256: Digest
    measured_max: Annotated[float, Field(ge=0)]
    result: Literal['within_bound']

    @model_validator(mode='after')
    def limit(self):
        require(self.baseline_dtype != 'unknown' and self.measured_max <= self.request.max_absolute_error)
        return self


class Neighborhood(Contract):
    method: Literal['neighborhood_mean']
    window: Annotated[int, Field(ge=3)]
    boundary: Literal['full_window_only']
    quality_filter: Literal['disabled', 'finite_spectrum']
    accumulation_dtype: Literal['float64']
    aggregation: Literal['mean']


class Geometry(Contract):
    spatial: v2.SpatialCoordinates
    sources: list[v3.SourceEvidence]
    region_map_policy: v2.RegionMapPolicy | None
    extraction: v3.Extraction | Neighborhood | None
    support: list[v3.ClusterSupport | v3.Support | None]
    pixels: list[list[list[Index]]] | None

    def check(self, rows, matrix, *, derived):
        n, b = matrix.shape
        s, method = self.spatial, self.extraction
        require(len(s.rows) == len(s.cols) == len(self.support) == n)
        if method is None:
            require(not self.sources and not s.source_shapes and self.region_map_policy is None
                    and self.pixels is None and all(x is None for x in self.support + s.rows + s.cols))
            return
        sources = {src.source_id: src for src in self.sources}
        require(len(sources) == len(self.sources) and set(sources) == set(rows.source_ids)
                == set(s.source_shapes) and self.region_map_policy is not None
                and self.pixels is not None and len(self.pixels) == n)
        for src in self.sources:
            require(derived or src.feature_count == b)
            require(src.source_parts.get('annotation/annotation.json', src.annotation_sha256)
                    == src.annotation_sha256)
        keys, points = set(), set()
        for i, sid in enumerate(rows.source_ids):
            region, r, c = rows.region_ids[i], s.rows[i], s.cols[i]
            support, pixels = self.support[i], self.pixels[i]
            height, width = s.source_shapes[sid]
            require(region and support and support.original_pixels <= height * width
                    and support.participating_pixels == len(pixels)
                    and v3.support_fingerprint(sid, region, pixels) == support.support_sha256
                    and all(y < height and x < width for y, x in pixels))
            require(isinstance(support, v3.ClusterSupport) == isinstance(method, v3.RegionCluster))
            if isinstance(method, Neighborhood):
                require(matrix.value_origin == 'computed' and r is not None and c is not None
                        and method.window % 2 and len(pixels) == method.window ** 2)
                self.square(pixels, r, c, method.window)
                key = sid, r, c
            elif method.row_semantics == 'pixel':
                require(r is not None and c is not None and pixels == [[r, c]]
                        and (derived or matrix.value_origin == 'source'))
                require((sid, r, c) not in points)
                points.add((sid, r, c))
                if isinstance(method, v3.Stride):
                    require(r % method.params.step == c % method.params.step == 0)
                key = (sid, region) if isinstance(method, v3.RegionCenter) else (sid, r, c)
            else:
                require(matrix.value_origin == 'computed' and r is None and c is None)
                key = sid, region
                p = method.params
                if isinstance(method, (v3.RegionMean, v3.RegionMedian)):
                    require(support.original_pixels == len(pixels))
                elif isinstance(method, v3.ErodedMean):
                    require(support.filtered_pixels == len(pixels) >= p.minimum_retained_pixels
                            and all(p.radius <= y < height-p.radius and p.radius <= x < width-p.radius
                                    for y, x in pixels))
                    if isinstance(p.quality_filter, v3.QualityEnabled):
                        require(all(not isinstance(rule, v3.BandRangeRule)
                                    or rule.band_index < sources[sid].feature_count
                                    for rule in p.quality_filter.rules))
                elif isinstance(method, v3.PatchMean):
                    k = p.patch_size
                    require(len(pixels) == k ** 2)
                    self.square(pixels, pixels[0][0]+k//2, pixels[0][1]+k//2, k)
                    key = sid, region, tuple(pixels[0])
                elif isinstance(method, v3.RegionCluster):
                    require(support.cluster_size == len(pixels) and support.cluster_id <= p.n_clusters)
                    key = sid, region, support.cluster_id
            require(key not in keys)
            keys.add(key)
        if isinstance(method, v3.SpecifiedPixels):
            require([(p.source_id, p.row, p.col) for p in method.params.coordinates]
                    == list(zip(rows.source_ids, s.rows, s.cols)))

    @staticmethod
    def square(pixels, r, c, k):
        require(all(pt == [r-k//2+i//k, c-k//2+i%k] for i, pt in enumerate(pixels)))


class Metadata(Contract):
    profile: Literal['SA-SAMPLE-SET']
    schema_version: v3.One
    identity: Identity
    parent: Parent | None
    origin: V3Origin | None
    memory_source: Id | None
    shape_kind: Literal['spectral_table', 'feature_table']
    matrix: v2.Matrix
    upstream_lossy: bool
    conversion: Conversion | None
    targets: v3.Targets
    rows: v3.RowAlignment
    mapping: MappingEvidence | None
    fold_groups: FoldGroups | None
    axis: v2.Axis
    values: v2.ValueSemantics
    processing: v2.Processing
    fitting: v2.FitInformation
    missing: v2.MissingStatistics
    geometry: Geometry
    input_stage: Literal['spectra', 'pixel', 'region_center', 'neighborhood_mean', 'region_aggregate']
    prediction_mode: Literal['unspecified', 'record', 'pixel', 'sliding_window', 'region']
    scoring_unit: Literal['unspecified', 'record', 'region', 'sample']

    @property
    def mapping_coverage(self):
        ids = self.rows.sample_ids
        return 'complete' if all(ids) else 'partial' if any(ids) else 'none'

    @model_validator(mode='after')
    def check(self):
        m, rows, axis = self.matrix, self.rows, self.axis
        require(m.array_name == 'X' and len(m.shape) == 2 and m.value_origin != 'unknown'
                and m.precision != 'unknown' and m.storage_dtype != 'unknown')
        n, b = m.shape
        require(n == len(rows.row_ids) and b == axis.feature_count and self.targets.missing_count <= n)
        require((axis.axis_kind == 'unknown' or axis.axis_sha256 is not None)
                and (axis.axis_kind in ('wavelength', 'unknown') if self.shape_kind == 'spectral_table'
                     else axis.axis_kind in ('feature', 'component', 'unknown')))
        require(m.precision != 'float32_lossy' or self.upstream_lossy or self.conversion is not None)
        require(not self.upstream_lossy or m.precision in ('float32_lossy', 'float64'))
        if self.conversion:
            require(m.precision == 'float32_lossy' and self.conversion.baseline_dtype ==
                    (m.source_dtype if m.value_origin == 'source' else 'float64'))
            if not self.parent:
                require(self.conversion.baseline_rows_sha256 == v2.fingerprint(rows.row_ids))
        p = self.processing
        require(p.state != 'known' or p.transform_fingerprint is not None)
        if self.values.stage == 'raw_dn':
            require(p.path == 'none' and p.state == 'known' and p.input_values.stage == 'raw_dn'
                    and self.values.quantity == 'dn' and self.fitting.scope == 'none'
                    and axis.axis_kind != 'component')
        if p.path == 'none':
            require(p.input_values == self.values)
        frozen = [step for step in p.steps if step.fit_state == 'frozen']
        require(set(self.fitting.state_refs) == {step.fitted_state_ref for step in frozen if step.fitted_state_ref})
        require(not frozen or self.fitting.scope != 'none')
        if self.parent:
            parent = self.parent
            require(parent.identity.project_id == self.identity.project_id
                    and (parent.identity.asset_id, parent.identity.snapshot_id)
                    != (self.identity.asset_id, self.identity.snapshot_id)
                    and len(parent.indices) == len(set(parent.indices)) == n
                    and max(parent.indices) < parent.row_count)
            require(parent.identity.role == 'unassigned' or
                    (parent.identity.role, parent.identity.split_id) == (self.identity.role, self.identity.split_id))
        require((self.origin is None) != (self.memory_source is None))
        if self.origin:
            o = self.origin
            require(o.identity.project_id == self.identity.project_id
                    and all(ref.project_id == self.identity.project_id for ref in o.parents))
            if o.protocol_ref:
                v3.verify_protocol_reference(o.protocol_ref, o.protocol)
            else:
                require(o.protocol is None)
            if not self.parent:
                batch = o.batch.model_dump(exclude={'evidence_sha256'})
                require(batch['ordinary_without_complete_batches_confirmed'] == (None in rows.batch_ids)
                        and v2.fingerprint(dict(batch, row_ids=rows.row_ids, source_ids=rows.source_ids,
                                                batch_ids=rows.batch_ids)) == o.batch.evidence_sha256)
        if self.fold_groups:
            require(len(self.fold_groups.group_ids) == n)
        if self.mapping:
            require(rows.sample_mapping_status == 'user_confirmed' and any(rows.sample_ids)
                    and self.mapping.rows_sha256 == mapping_digest(rows))
            if self.mapping.source == 'v3_declaration':
                require(self.origin and self.mapping.reference == self.origin.identity.snapshot_id
                        and self.mapping.evidence_sha256 == self.origin.metadata_sha256)
        else:
            require(rows.sample_mapping_status == 'unknown' and not any(rows.sample_ids))
        stats = self.missing
        rc, cc = stats.row_missing_counts, stats.column_missing_counts
        require(stats.row_missing_storage == 'embedded' and rc and cc and len(rc) == n and len(cc) == b
                and max(rc) <= b and max(cc) <= n and sum(rc) == sum(cc)
                and stats.all_missing_columns == [i for i, count in enumerate(cc) if count == n]
                and stats.infinity_count is not None and stats.infinity_count + sum(rc) <= n*b
                and (m.storage_dtype.startswith('float') or not (sum(rc) or stats.infinity_count)))
        self.geometry.check(rows, m, derived=p.path in ('table_run', 'image_run'))
        method = self.geometry.extraction
        require(self.input_stage == input_stage(method))
        if self.prediction_mode == 'pixel':
            require(getattr(method, 'row_semantics', None) == 'pixel')
        if self.prediction_mode == 'sliding_window':
            require(isinstance(method, Neighborhood))
        if self.prediction_mode == 'region' or self.scoring_unit == 'region':
            require(method is not None)
        if self.scoring_unit == 'sample':
            require(self.mapping_coverage == 'complete')
        return self


def input_stage(method):
    if method is None:
        return 'spectra'
    if isinstance(method, (Neighborhood, v3.RegionCenter)):
        return method.method
    return method.row_semantics
