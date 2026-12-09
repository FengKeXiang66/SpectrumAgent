from typing import Annotated,Literal
from pydantic import Field,FiniteFloat
from spectrumagent.csv_store.models import Closed,Commit
from spectrumagent.contracts.schema_v3 import Id

Task=Literal['classification','regression']
Model=Literal['pls','svm','rf']
Mode=Literal['holdout','batch']
Grouping=Literal['sample','source','independent']
Seed=Annotated[int,Field(ge=0,le=2147483647)]
Fraction=Annotated[FiniteFloat,Field(gt=0,lt=1)]
BatchList=Annotated[list[Id],Field(min_length=1,max_length=50000)]

class Parameters(Closed):
    task:Task|None=None
    model:Model|None=None
    split_mode:Mode|None=None
    grouping:Grouping|None=None
    seed:Seed|None=None
    test_fraction:Fraction|None=None
    train_batches:BatchList|None=None
    test_batches:BatchList|None=None
    independent_rows_confirmed:bool|None=None
    n_components:Annotated[int,Field(ge=1,le=256)]|None=None
    C:Annotated[FiniteFloat,Field(gt=0,le=1000000)]|None=None
    n_estimators:Annotated[int,Field(ge=1,le=1000)]|None=None

class Prepare(Closed):
    session_id:Id
    client_request_id:Id
    table_id:Id
    name:Annotated[str,Field(min_length=1,max_length=100)]
    parameters:Parameters=Field(default_factory=Parameters)
    new_modeling_intent:bool=False

class SessionQuery(Closed):
    session_id:Id

class ResultQuery(SessionQuery):
    run_id:Id

class AcceptAnswer(Commit):
    adopt_suggestions:bool=False

FILES=('model.joblib','split.json','evaluation.json','predictions.csv','training.json','result.json')

def methods():
    return dict(protocol='csv-model/1',implementation_version='1',tasks={
        'classification':{'pls':'PLS-DA','svm':'SVM','rf':'随机森林分类'},
        'regression':{'pls':'PLS','svm':'SVR','rf':'随机森林回归'}},
        split_modes=['holdout','batch'],grouping=['sample','source','independent'],
        limitations=['no additional preprocessing','no fitted upstream history','no missing targets/features','closed set only','no new-data prediction'])
