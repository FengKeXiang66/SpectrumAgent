from typing import Annotated,Literal
from pydantic import Field,FiniteFloat,JsonValue,model_validator
from spectrumagent.csv_store.models import Closed,Commit
from spectrumagent.contracts.schema_v3 import Id
from spectrumagent.experiments.schema import SNV,L2,SG,Absorbance,Continuum
from spectrumagent.preprocess.schema import CropParams,ResampleParams,AxisVector

MODELS=dict(snv=SNV,l2=L2,savgol=SG,absorbance=Absorbance,continuum=Continuum,crop=CropParams,resample=ResampleParams)
Method=Literal['snv','l2','savgol','absorbance','continuum','crop','resample']
MAX_STEPS=12

class Crop(Closed):
    range:Annotated[list[FiniteFloat],Field(min_length=2,max_length=2)]
    @model_validator(mode='after')
    def original_rules(self):
        CropParams.model_validate(dict(source=[1.,2.],range=self.range));return self

class Resample(Closed):
    target:AxisVector
    method:Literal['linear','spline']
    @model_validator(mode='after')
    def original_rules(self):
        ResampleParams.model_validate(dict(source=[1.,2.],target=self.target,method=self.method));return self

REQUEST_MODELS={**MODELS,'crop':Crop,'resample':Resample}

class PartialStep(Closed):
    op:Method
    params:dict[str,JsonValue]=Field(default_factory=dict)

    @model_validator(mode='after')
    def registered_parameters(self):
        if set(self.params)-(set(MODELS[self.op].model_fields)-{'source','op'}):
            raise ValueError('Only registered parameters; source axis is supplied by the verified CSV')
        return self

class Prepare(Closed):
    session_id:Id
    client_request_id:Id
    table_id:Id
    name:Annotated[str,Field(min_length=1,max_length=100)]
    steps:Annotated[list[PartialStep],Field(min_length=1,max_length=MAX_STEPS)]|None=None
    precision:Literal['float64','float32_lossy']='float64'
    reprocess_confirmed:bool|None=None
    new_processing_intent:bool=False

class SessionQuery(Closed):
    session_id:Id

class AcceptAnswer(Commit):
    adopt_suggestions:bool=False

def key(index,op,parameter):return f's{index}_{op}_{parameter}'
