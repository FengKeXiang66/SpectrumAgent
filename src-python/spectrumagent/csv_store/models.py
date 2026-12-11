from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from spectrumagent.contracts.schema_v2 import Axis, Matrix, ValueSemantics

CsvEncoding = Literal['utf-8-sig', 'gb18030']
CsvDelimiter = Literal[',', '\t', ';']


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Mapping(Closed):
    encoding: CsvEncoding
    delimiter: CsvDelimiter = ','
    header_row: Annotated[int, Field(ge=0)] = 0
    feature_columns: Annotated[list[str], Field(min_length=1)]
    storage_dtype: Literal['uint8','uint16','uint32','uint64','int8','int16','int32','int64','float64','float32']
    precision: Literal['preserve','float32_lossy']
    target_column: str | None
    target_kind: Literal['classification','regression','none']
    target_dtype: Literal['integer','float64','utf8','none']
    target_unit: str | None
    sample_column: str | None
    batch_column: str | None
    source_column: str | None
    grouping_basis: Literal['source','sample','batch','unknown']
    grouping_scope_id: str | None
    axis: Axis
    values: ValueSemantics
    missing_tokens: list[str]

    def request_fields(self):
        """Preserve the identity of retries from before CSV layout fields existed."""
        fields = self.model_dump(mode='json')
        for field, default in (('delimiter', ','), ('header_row', 0)):
            if fields[field] == default:
                del fields[field]
        return fields

    @model_validator(mode='after')
    def constraints(self):
        selected = [*self.feature_columns,*[v for v in (self.target_column,self.sample_column,self.batch_column,self.source_column) if v is not None]]
        if len(selected)!=len(set(selected)) or self.axis.feature_count!=len(self.feature_columns):
            raise ValueError('Mapping columns must be disjoint and match the explicit axis')
        if (self.target_kind=='none') != (self.target_column is None) or (self.target_kind=='none') != (self.target_dtype=='none'):
            raise ValueError('Explicit target kind/column/type must agree')
        if self.storage_dtype=='float32' and self.precision!='float32_lossy':
            raise ValueError('float32 conversion must explicitly declare float32_lossy')
        if self.precision=='float32_lossy' and self.storage_dtype!='float32':
            raise ValueError('float32_lossy requires float32 storage')
        if self.values.declaration_source!='user':
            raise ValueError('External values must be an explicit user declaration')
        if any(t.strip().lower().lstrip('+-') in ('inf','infinity') for t in self.missing_tokens):
            raise ValueError('Inf is an infinite value, not a NaN/missing token')
        return self


class Source(Closed):
    mode: Literal['external','canonical','legacy']
    path: str | None
    source_sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    metadata_path: str | None = None
    evidence_path: str | None = None
    legacy_id: str | None = None

    @model_validator(mode='after')
    def complete_source(self):
        if self.mode=='legacy':
            if not self.legacy_id or any(v is not None for v in (self.path,self.metadata_path,self.evidence_path)):
                raise ValueError('Legacy source requires only its registered identity')
        elif not self.path or self.legacy_id is not None:
            raise ValueError('CSV source needs an explicit original path')
        elif self.mode=='canonical' and (not self.metadata_path or not self.evidence_path):
            raise ValueError('Canonical CSV needs metadata and declaration evidence files')
        elif self.mode=='external' and (self.metadata_path is not None or self.evidence_path is not None):
            raise ValueError('External CSV uses explicit mapping, not canonical metadata paths')
        return self


class Prepare(Closed):
    session_id: str
    client_request_id: Annotated[str, Field(pattern=r'^[0-9a-f-]{36}$')]
    source: Source
    name: Annotated[str, Field(min_length=1,max_length=100)]
    mapping: Mapping | None
    ordinary_without_complete_batches: bool | None = None
    new_import_intent: bool = False


class Commit(Closed):
    session_id: str
    operation_ref: str
    review_token: str


class TaskQuery(Closed):
    session_id: str
    operation_ref: str


class Abandon(TaskQuery):
    """Explicit user retirement of an unrecoverable task; never an execution request."""
    reason: Annotated[str, Field(max_length=2000)] = ''


class Download(Closed):
    table_id: str
    filename: Literal['data.csv','metadata.json','evidence.json','original.csv','data.npz']


class DatasetQuery(Closed):
    table_id: str
