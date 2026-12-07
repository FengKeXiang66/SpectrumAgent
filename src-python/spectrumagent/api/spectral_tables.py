from typing import Literal
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from spectrumagent.experiments.schema import Step
from spectrumagent.spectral_tables import SpectralTables
from spectrumagent.data import DataError


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Inspect(Input):
    path: str
    encoding: Literal['utf-8-sig','gb18030'] = 'utf-8-sig'


class Import(Inspect):
    session_id: str
    source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    name: str = Field(default='',max_length=100)
    spectral_columns: list[str]
    target_column: str | None = None
    sample_column: str | None = None
    wavelength_unit: Literal['nm','um']
    wavelengths_nm: list[float] | None = None
    stage: Literal['raw_dn','reflectance','preprocessed']


class Transform(Input):
    session_id: str
    table_id: str
    name: str = Field(default='',max_length=100)
    steps: list[Step] = Field(default_factory=list)
    allow_reprocess: bool = False


class Train(Transform):
    task: Literal['classification','regression']
    model: Literal['pls','svm','rf']
    test_fraction: float = Field(gt=0,lt=0.6)
    seed: int = Field(ge=0,le=2**32-1)
    independent_rows: bool = False
    n_components: int = Field(default=2,ge=1,le=1000)
    C: float = Field(default=1,gt=0)
    n_estimators: int = Field(default=100,ge=1,le=500)


class Predict(Input):
    session_id: str
    table_id: str
    run_id: str


def make_router(paths):
    service=SpectralTables(paths)
    router=APIRouter(prefix='/api/v1/agent/spectral-tables',tags=['spectral-tables'])
    router.add_api_route('',service.list,methods=['GET'])
    def execute(operation,body):
        try:
            return operation(body)
        except ValueError:
            raise DataError('SPECTRAL_TABLE_PARAMETERS','参数与当前样本、波段或类别数量不兼容，请核对预处理和模型参数') from None
    @router.post('/inspect')
    def inspect(body:Inspect): return service.inspect(body)
    @router.post('/import')
    def import_csv(body:Import): return service.import_csv(body)
    @router.post('/preprocess')
    def preprocess(body:Transform): return execute(service.preprocess,body)
    @router.post('/train')
    def train(body:Train): return execute(service.train,body)
    @router.post('/predict')
    def predict(body:Predict): return execute(service.predict,body)
    return router
