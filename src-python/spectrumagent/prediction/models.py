from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from spectrumagent.contracts.schema_v2 import Axis, ValueSemantics


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Mapping(Closed):
    feature_columns: list[str] = Field(min_length=1)
    axis: Axis
    values: ValueSemantics
    input_level: Literal['raw', 'model_entry']
    transform_fingerprint: str | None
    encoding: Literal['utf-8-sig', 'gb18030'] = 'utf-8-sig'


class Source(Closed):
    kind: Literal['csv', 'table', 'envi']
    path: str | None = None
    table_id: str | None = None
    paths: list[str] = Field(default_factory=list)
    regions_path: str | None = None


class Prepare(Closed):
    session_id: str
    client_request_id: str
    model_id: str
    source: Source
    name: str = Field(min_length=1, max_length=100)
    mapping: Mapping | None = None
    wavelength_unit: Literal['nm', 'um', 'µm', 'μm'] | None = None
    new_prediction_intent: bool = False


class Locate(Closed):
    session_id: str
    client_request_id: str
