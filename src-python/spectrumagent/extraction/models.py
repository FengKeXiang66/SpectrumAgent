from typing import Annotated,Literal
from pydantic import Field,JsonValue,model_validator
from spectrumagent.csv_store.models import Closed
from spectrumagent.contracts.schema_v3 import Id


class SavedInput(Closed):
    cube_id:Id
    annotation_version_id:Id


class SessionQuery(Closed):
    session_id:str


from spectrumagent.csv_store.models import Commit
class AcceptAnswer(Commit):
    adopt_suggestions:bool=False


class Prepare(Closed):
    session_id:str
    client_request_id:Annotated[str,Field(pattern=r'^[0-9a-f-]{36}$')]
    inputs:Annotated[list[SavedInput],Field(min_length=1)]
    method:Literal['specified_pixels','region_center','stride','region_mean','region_median','eroded_mean','patch_mean','region_cluster']
    name:Annotated[str,Field(min_length=1,max_length=100)]
    parameters:dict[str,JsonValue]=Field(default_factory=dict)
    ordinary_without_complete_batches:bool|None=None
    new_import_intent:bool=False
    standalone:bool=False

    @model_validator(mode='after')
    def unique_sources(self):
        if len({i.cube_id for i in self.inputs})!=len(self.inputs):raise ValueError('每个来源只能绑定一个明确保存版本')
        return self
