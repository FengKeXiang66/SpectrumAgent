"""Prediction adapter on the existing native CSV actions, N02 and N07a."""
from pathlib import Path
from uuid import uuid4, uuid5, NAMESPACE_URL
from typing import Literal
import numpy as np
from backend.database import connect_database
from spectrumagent.clarification import Field, Provider, InputRef, evaluate
from spectrumagent.clarification.schema import Draft, Scope
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.csv_store.intake import CsvIntake
from spectrumagent.csv_preprocessing.service import CsvPreprocessing
from spectrumagent.csv_store.store import fail, json_value
from spectrumagent.preprocess import submissions
from spectrumagent.tasks import Adapter, Caller, InputEvidence, Resolution
from spectrumagent.tasks import ledger
from spectrumagent.tasks.service import digest
from spectrumagent.storage import guard
from spectrumagent.data import DataError
from .models import Prepare, Mapping
from .adapter import Models
from . import inputs
from .results import Artifacts

OP=OperationIdentity(canonical_id='model.saved.predict',adapter='prediction.csv_model',implementation_version='1')
PROVIDER='model.prediction'


def model_requirements(database,draft):
    """Known, non-path model facts for clarification, never an execution grant."""
    with connect_database(database) as db:
        row=db.execute('''SELECT s.document_json FROM csv_user_operation u
            JOIN csv_intake_source s ON s.id=u.source_id
            WHERE u.draft_id=? AND u.project_id=? AND u.session_id=?''',
            (draft.scope.draft_id,draft.scope.project_id,draft.scope.session_id)).fetchone()
    if not row:fail('原预测绑定不可用','PREDICTION_SCOPE')
    binding=json_value(row[0].encode())
    if binding.get('kind')!='saved-model-prediction':fail('不是预测草稿','PREDICTION_SCOPE')
    model=binding['model']
    return {key:model[key] for key in ('task','model','classes','input_axis','raw_axis','input_values','raw_values',
        'input_transform','raw_transform','raw_read','frozen_state_sha256','score_definition')}


def present(document,registry):
    from spectrumagent.extraction.presentation import present as project,question
    result=project(document,registry)
    result['question']=question(document,result['issues'],pending='请核对本轮更新并接受；尚未预测。',
        ready='输入、完整处理链和模型已核验，请明确执行预测。',cancelled='本次预测草稿已取消，历史结果保留。')
    return result


class Prediction(CsvPreprocessing):
    authorization_source='native_prediction_user_action'
    operation=OP

    def __init__(self,intake,modeling):
        self.paths,self.database,self.protocol,self.drafts,self.store=intake.paths,intake.database,intake.protocol,intake.drafts,intake.store
        self.models=Models(modeling);self.artifacts=Artifacts(self)
        self.drafts.registry.register(Provider(PROVIDER,1,(
            Field('name',str,'请给预测任务命名。',validate=lambda v,_:None if 0<len(v)<=100 else '名称长度为1至100。'),
            Field('input_kind',Literal['csv','table','envi'],'请重新核验输入种类。'),
            Field('mapping',Mapping,'请声明新 CSV 的有序特征列、轴、数值语义、raw/model_entry 入口及变换指纹；不需要目标、样品或批次。',
                dependencies=('input_kind',),active=lambda v:v['input_kind']=='csv'),
            Field('wavelength_unit',Literal['nm','um','µm','μm']|None,'仅在头文件缺少单位时声明波长单位。',required=False,
                dependencies=('input_kind',),active=lambda v:v['input_kind']=='envi'),
        )))
        self.protocol.registry.register(Adapter(OP,'prediction.execute','1',self.verify_inputs,self.execute,self.verify_result,self.artifacts.reconcile))
        self.protocol.prediction = self

    def _binding(self,caller,identifier):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('SELECT document_json,input_sha256 FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (identifier,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('预测绑定不属于当前项目对话','PREDICTION_SCOPE')
        value=json_value(row[0].encode())
        if value.get('kind')!='saved-model-prediction' or digest(value)!=row[1]:fail('不是原预测输入绑定','PREDICTION_INPUT_CHANGED')
        return value,row[1]

    def prepare(self,caller,body):
        body=Prepare.model_validate(body)
        if body.session_id!=caller.session_id:fail('预测会话不符','PREDICTION_SCOPE')
        model=self.models.describe(caller,body.model_id)
        source=inputs.capture(body.source,self.store)
        request=body.model_dump(mode='json');request.pop('client_request_id');request.pop('new_prediction_intent')
        requested=digest(request);identity=digest([requested,body.client_request_id]) if body.new_prediction_intent else requested
        identifier=str(uuid5(NAMESPACE_URL,caller.project_id+':'+caller.session_id+':predict:'+identity));reference='csv-ui:'+identifier
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE');self.protocol._scope(db,caller)
            prior_key=db.execute('SELECT reference,request_sha256 FROM csv_intake_request WHERE project_id=? AND session_id=? AND client_request_id=?',
                (caller.project_id,caller.session_id,body.client_request_id)).fetchone()
            if prior_key and tuple(prior_key)!=(reference,requested):fail('原请求键绑定另一预测意图','CSV_OPERATION_CONFLICT')
            prior=db.execute('SELECT draft_id FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if not prior:
                active=db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id)).fetchone()
                if active:
                    done=db.execute('''SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i ON i.execution_ref=u.reference
                        JOIN business_operation o ON o.operation_id=i.operation_id WHERE u.draft_id=? AND o.status IN ('succeeded','failed')''',(active[0],)).fetchone()
                    if not done:fail('请继续或明确取消原草稿／核对原任务','DRAFT_ACTIVE_EXISTS')
                    db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id))
                binding=dict(kind='saved-model-prediction',model=model,source=source)
                scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=str(uuid4()))
                document=evaluate(Draft(scope=scope,provider_id=PROVIDER,field_version=1,operation=OP,
                    inputs=[InputRef(reference_id=identifier,kind='saved-model-prediction-input',content_sha256=digest(binding))]),self.drafts.registry)
                db.execute('INSERT INTO csv_intake_source VALUES(?,?,?,?,?)',(identifier,caller.project_id,caller.session_id,digest(binding),submissions.encode(binding)))
                db.execute('INSERT INTO configuration_draft VALUES(?,?,?,?,?)',(scope.draft_id,caller.project_id,caller.session_id,document.revision,self.drafts._raw(document)))
                db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)',(caller.project_id,caller.session_id,scope.draft_id))
                db.execute('INSERT INTO csv_user_operation(reference,project_id,session_id,source_id,draft_id,request_sha256) VALUES(?,?,?,?,?,?)',
                    (reference,caller.project_id,caller.session_id,identifier,scope.draft_id,requested));prior=(scope.draft_id,)
            db.execute('INSERT OR IGNORE INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,requested))
        try:return self.query(caller,reference)
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=prior[0]))
        values=dict(name=body.name,input_kind=source['kind'])
        if body.mapping:values['mapping']=body.mapping.model_dump(mode='json')
        if body.wavelength_unit:values['wavelength_unit']=body.wavelength_unit
        values={k:v for k,v in values.items() if k not in document.parameters}
        if values:self._patch(document,values,source='user',evidence='native prediction configuration, not execution authorization')
        return self.review(caller,reference)

    def describe(self,caller,result):
        source,d,_,_=self._operation(caller,result['operation_ref']);binding,_=self._binding(caller,source)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d))
        return {**result,'model':binding['model'],'source':binding['source'],'draft':present(document,self.drafts.registry)}

    def accept_answer(self,caller,reference,token,**kwargs):return CsvIntake.accept_answer(self,caller,reference,token)

    def verify_inputs(self,intent):
        caller=Caller.model_validate(intent['caller']);ref=intent['inputs'][0]
        binding,sha=self._binding(caller,ref['reference_id']);params=intent['parameters'];source=binding['source']
        if sha!=ref['content_sha256'] or params['input_kind']!=source['kind']:fail('预测输入声明变化','PREDICTION_INPUT_CHANGED')
        with self.models.locked(caller,binding['model']['id']) as loaded,inputs.locked(source,self.store):
            if loaded.descriptor!=binding['model']:fail('原模型身份或处理定义变化','PREDICTION_MODEL_CHANGED')
            if source['kind']!='envi':
                for X,_,_,_ in inputs.table_batches(source,params,loaded.descriptor,self.store,lambda:None):
                    if not np.isfinite(X).all():fail('预测输入含非有限值，不填补或删除','PREDICTION_NONFINITE')
            else:
                if not loaded.descriptor['capabilities']['envi']:fail(loaded.descriptor['capabilities']['envi_reason'],'PREDICTION_ENVI_UNAVAILABLE')
                for path in source['paths']:
                    ds=inputs.open_envi(path,raw=True)
                    if loaded.descriptor['extraction']['method'] not in ('specified_pixels','stride'):
                        inputs.region_document(source,path,ds.shape[:2])
                    # Axis/dtype checks occur before computation too.
                    unit=inputs.wavelength_unit(ds,params.get('wavelength_unit'))
                    from spectrumagent.contracts.schema_v2 import Axis
                    from .adapter import same_axis
                    same_axis(Axis(axis_kind='wavelength',feature_count=ds.shape[2],wavelengths=ds.wavelengths,wavelength_unit=unit,names=None,units=None,
                        fingerprint_policy='definition_only',implementation=None,axis_sha256=None),Axis.model_validate(loaded.descriptor['raw_axis']))
                    if ds.dtype!=loaded.descriptor['source_dtype']:fail('新影像原始 dtype 与训练证据不符','PREDICTION_DTYPE')
        return [InputEvidence(reference_id=ref['reference_id'],kind=ref['kind'],content_sha256=sha,verifier='saved-prediction:1',
            size_bytes=sum(f['bytes'] for f in source['files']),evidence='registered model, original task, hashes, frozen state, dependencies and new input declarations verified')]

    def check(self,context,db=None):
        if db is None:
            with connect_database(self.database) as connection:return self.check(context,db=connection)
        caller=Caller.model_validate(context['intent']['caller']);record=self.protocol._record(db,caller,context['task_id'])
        if record['status']!='running' or any(e['stage']=='prediction_cancel_requested' for e in ledger.events(db,context['task_id'])):
            fail('原预测已请求停止；不会自动重新计算','PREDICTION_CANCELLED')

    def execute(self,context):
        caller=Caller.model_validate(context['intent']['caller']);binding,_=self._binding(caller,context['intent']['inputs'][0]['reference_id'])
        from .execute import compute
        try:
            with self.models.locked(caller,binding['model']['id']) as loaded,inputs.locked(binding['source'],self.store):
                if loaded.descriptor!=binding['model']:fail('原模型定义变化','PREDICTION_MODEL_CHANGED')
                root=self.artifacts.folder(context).parent;guard.mkdir(root,parents=True,exist_ok=True)
                with guard.temporary_directory(dir=root,prefix='.prediction-') as container:
                    temporary=Path(container)/'bundle';guard.mkdir(temporary)
                    record=compute(self,context,binding,loaded,temporary)
                    self.check(context)
                    from .results import FILES
                    for path in temporary.iterdir():
                        if path.is_file() and path.name not in FILES:path.unlink()
                    return self.artifacts.publish(context,temporary,record)
        except DataError as error:
            if error.code=='PREDICTION_CANCELLED':
                with connect_database(self.database) as db:ledger.event(db,context['task_id'],'prediction_stopped',code=error.code,detail=error.payload.detail)
            raise

    def verify_result(self,context,result):return self.artifacts.verify(context)==result

    def response(self,caller,reference,receipt):
        prediction=None;error=None
        if receipt['status']=='succeeded':
            try:prediction=self.artifacts.read(caller,receipt['task_id'])
            except (DataError,OSError,ValueError) as exc:error=exc.as_dict() if isinstance(exc,DataError) else str(exc)
        return self.describe(caller,dict(operation_ref=reference,task=receipt,prediction=prediction,result_error=error))

    def current(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('''SELECT u.reference FROM configuration_draft_active a JOIN csv_user_operation u ON u.draft_id=a.draft_id
                JOIN csv_intake_source s ON s.id=u.source_id WHERE a.project_id=? AND a.session_id=? AND json_extract(s.document_json,'$.kind')='saved-model-prediction' ''',
                (caller.project_id,caller.session_id)).fetchone()
        if not row:return dict(current=None)
        try:value=self.query(caller,row[0])
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
            value=self.review(caller,row[0])
        return dict(current=value)

    def locate(self,caller,client_request_id):
        """Resolve a lost prepare response without re-preparing or executing."""
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('''SELECT reference FROM csv_intake_request
                WHERE project_id=? AND session_id=? AND client_request_id=?''',
                (caller.project_id,caller.session_id,client_request_id)).fetchone()
        if not row:return dict(current=None)
        self._operation(caller,row[0])
        try:value=self.query(caller,row[0])
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
            value=self.review(caller,row[0])
        return dict(current=value)

    def history(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            rows=db.execute('''SELECT i.execution_ref,o.operation_id,o.status FROM business_operation_intent i
                JOIN business_operation o ON o.operation_id=i.operation_id WHERE i.project_id=? AND i.session_id=?
                AND json_extract(i.document_json,'$.intent.operation.adapter')='prediction.csv_model' ORDER BY o.created_at''',
                (caller.project_id,caller.session_id)).fetchall()
        return dict(tasks=[dict(operation_ref=r[0],task_id=r[1],status=r[2]) for r in rows])

    def cancel(self,caller,reference,*,guard=None):
        self._operation(caller,reference);receipt=self.protocol.by_reference(caller,reference)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            row=self.protocol._record(db,caller,receipt['task_id'])
            if row['status']=='registered':fail('未开始任务请取消草稿','PREDICTION_NOT_RUNNING')
            if guard:
                guard(db,row)
            if row['status']=='running' and not db.execute("""SELECT 1 FROM business_operation_event
                    WHERE operation_id=? AND stage='prediction_cancel_requested'""",(receipt['task_id'],)).fetchone():
                ledger.event(db,receipt['task_id'],'prediction_cancel_requested',reason='explicit user action')
        if guard:
            return self.protocol.query(caller,receipt['task_id'])
        return self.response(caller,reference,self.protocol.query(caller,receipt['task_id']))

    def abandon(self,caller,reference,reason=''):
        task=self.protocol.by_reference(caller,reference)
        return self.response(caller,reference,self.protocol.abandon(caller,task['task_id'],reason))
