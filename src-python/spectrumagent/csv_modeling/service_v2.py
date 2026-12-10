"""Versioned extension, retaining the v1 provider, adapter and artifacts reader."""
from backend.database import connect_database
from pydantic import TypeAdapter,ValidationError
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.clarification.schema import Scope
from spectrumagent.csv_store.intake import CsvIntake
from spectrumagent.csv_store.store import fail,json_value
from .service import CsvModeling
from .training_models import PrepareV2,MODELS,Order,fields,key,config
from .results import ArtifactsV2

class CsvModelingV2(CsvModeling):
    operation=OperationIdentity(canonical_id='dataset.csv.supervised_holdout',adapter='csv.modeling',implementation_version='2')
    field_version=2
    binding_kind='csv-modeling-v2'
    request_model=PrepareV2
    execution_path='csv_modeling.train_v2'
    record_protocol='csv-model/2'
    field_definitions=staticmethod(fields)
    split_config=staticmethod(config)
    @staticmethod
    def validate_split(data,values,plan):
        from .training_split import validate

        return validate(data,values,plan)

    def make_artifacts(self):return ArtifactsV2(self)
    def freeze_split(self,data,values,previous=None):
        from .training_split import freeze

        return freeze(data,values,previous)

    def train(self,data,values,context):
        from .engine_v2 import fit

        return fit(data,values,context)

    def _freeze(self,caller,reference):
        _,identifier,_,_=self._operation(caller,reference)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=identifier))
        if not document.proposal and document.status!='cancelled':
            order=document.parameters.get('training_order')
            defaults={}
            if order is None:defaults['training_order']=[]
            elif order.verification not in ('stale','proposed'):
                try:active_order=TypeAdapter(Order).validate_python(order.value,strict=True)
                except ValidationError:return super()._freeze(caller,reference)
                for i,op in enumerate(active_order):
                    for name,f in MODELS[op].model_fields.items():
                        k=key(i,op,name)
                        if name!='op' and not f.is_required() and k not in document.parameters:defaults[k]=f.get_default()
            if defaults:self._patch(document,defaults,source='deterministic',evidence='csv.modeling:2 empty-chain default and existing parameter model defaults; not authorization')
        return super()._freeze(caller,reference)

class ModelingService:
    """Fixed-version dispatch over the same records/ledger, never arbitrary handlers."""
    def __init__(self,intake):
        self.legacy=CsvModeling(intake)
        self.fitted=CsvModelingV2(intake)
        from .service_search import CsvModelingSearch
        self.search=CsvModelingSearch(intake)
        self.database=intake.database

    def version(self,caller,reference):
        source,_,_,_=CsvIntake._operation(self.legacy,caller,reference)
        with connect_database(self.database) as db:
            row=db.execute('SELECT document_json FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (source,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('模型操作不属于当前项目会话','CSV_MODEL_SCOPE')
        kind=json_value(row[0].encode()).get('kind')
        if kind=='csv-modeling':return self.legacy
        if kind=='csv-modeling-v2':return self.fitted
        if kind=='csv-modeling-search':return self.search
        fail('不是已注册版本的 CSV 建模操作','CSV_MODEL_SCOPE')

    def prepare(self,caller,body):
        from .search_models import PrepareSearch
        if isinstance(body,PrepareSearch) or isinstance(body,dict) and body.get('configuration_version')==3:return self.search.prepare(caller,body)
        fitted=isinstance(body,PrepareV2) or isinstance(body,dict) and body.get('configuration_version')==2
        return (self.fitted if fitted else self.legacy).prepare(caller,body)
    def current(self,caller):
        searched=self.search.current(caller)
        if searched['current']:return searched
        new=self.fitted.current(caller)
        return new if new['current'] else self.legacy.current(caller)
    def discover(self,caller):
        result=self.legacy.discover(caller)
        result['models']+=self.fitted.discover(caller)['models']
        result['models']+=self.search.discover(caller)['models']
        return result
    def review(self,caller,ref):return self.version(caller,ref).review(caller,ref)
    def accept_answer(self,caller,ref,token,**kwargs):return self.version(caller,ref).accept_answer(caller,ref,token,**kwargs)
    def commit(self,caller,ref,token):return self.version(caller,ref).commit(caller,ref,token)
    def cancel_draft(self,caller,ref,token):return self.version(caller,ref).cancel_draft(caller,ref,token)
    def query(self,caller,ref):return self.version(caller,ref).query(caller,ref)
    def resume(self,caller,ref):return self.version(caller,ref).resume(caller,ref)
    def abandon(self,caller,ref,reason=''):return self.version(caller,ref).abandon(caller,ref,reason)
    def artifacts_for(self,caller,run_id):
        with connect_database(self.database) as db:
            record=self.legacy.protocol._record(db,caller,run_id)
            intent,_=self.legacy.protocol._fixed(record)
        for service in (self.legacy,self.fitted,self.search):
            if intent['operation']==service.operation.model_dump(mode='json'):return service.artifacts
        fail('模型执行版本不支持读取','CSV_MODEL_SCOPE')
