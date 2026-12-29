"""CSV stage over the existing native-action records, N02 and N07a ledger."""
from contextlib import ExitStack
from typing import Annotated,Literal
from uuid import uuid4,uuid5,NAMESPACE_URL
from pydantic import Field as Bound,FiniteFloat,ValidationError
from backend.database import connect_database
from spectrumagent.clarification import Field,Provider,InputRef,evaluate
from spectrumagent.clarification.schema import Draft,Scope,Issue
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.csv_store.intake import CsvIntake,input_errors
from spectrumagent.csv_store.store import fail,json_value
from spectrumagent.exports.common import safe_path
from spectrumagent.extraction.inputs import readonly_pin
from spectrumagent.preprocess import submissions
from spectrumagent.tasks import Adapter,Caller,InputEvidence
from spectrumagent.tasks.service import digest
from .models import MODELS,Method,MAX_STEPS,Prepare,key
from .engine import compile_plan,build

PROVIDER='csv.preprocessing'
OP=OperationIdentity(canonical_id='dataset.csv.preprocess',adapter='csv.preprocessing',implementation_version='1')

def conflicts(values):
    issues=[]
    for i,op in enumerate(values.get('order',[])):
        model=MODELS[op];raw={k:values[key(i,op,k)] for k in model.model_fields if key(i,op,k) in values}
        if any(f.is_required() and k not in ('source','op') and k not in raw for k,f in model.model_fields.items()):continue
        if 'source' in model.model_fields:raw['source']=[1.,2.]
        if 'op' in model.model_fields:raw['op']=op
        try:model.model_validate(raw)
        except ValidationError as error:
            issues.append(Issue(field='order',category='invalid',message=f'第{i+1}步 {op}：{str(error)[:450]}'))
    return issues

def fields():
    result=[Field('name',Annotated[str,Bound(min_length=1,max_length=100)],'请给输出数据集命名。'),
        Field('order',Annotated[list[Method],Bound(min_length=1,max_length=MAX_STEPS)],'请明确有序步骤；仅开放无拟合的 snv/l2/savgol/absorbance/continuum/crop/resample。',priority=0),
        Field('precision',Literal['float64','float32_lossy'],'计算默认float64；有损float32必须明确声明。'),
        Field('requires_reprocess_confirmation',bool,'请重新核验实际输入处理历史。',priority=0),
        Field('reprocess_confirmed',bool,'输入已处理或历史未知，是否明确继续在指定数据上叠加这些步骤？',
            dependencies=('requires_reprocess_confirmation',),active=lambda v:v['requires_reprocess_confirmation'],
            validate=lambda v,_:None if v is True else '再次处理需要明确意图。',priority=1)]
    for i in range(MAX_STEPS):
        for op,model in MODELS.items():
            for name,f in model.model_fields.items():
                if name in ('op','source'):continue
                annotation=Annotated[f.annotation,*f.metadata] if f.metadata else f.annotation
                if op=='crop' and name=='range':annotation=Annotated[list[FiniteFloat],Bound(min_length=2,max_length=2)]
                result.append(Field(key(i,op,name),annotation,f'第{i+1}步 {op}：请明确 {name}'+('（nm）' if op in ('crop','resample') else '。'),
                    required=f.is_required(),dependencies=('order',),active=lambda v,i=i,op=op:len(v['order'])>i and v['order'][i]==op,
                    invalidate_on=frozenset({'inputs'}),priority=2+i))
    return tuple(result)

def requires_confirmation(data):
    m=data.metadata
    return m.processing.path!='none' or m.processing.state!='known' or m.fitting.scope!='none' or m.values.stage in ('preprocessed','absorbance')

def content(data):
    r=data.record
    return dict(table_id=r['id'],csv_sha256=r['sha256'],metadata_sha256=r['metadata_sha256'],evidence_sha256=r['evidence_sha256'],
        data_fingerprint=r['data_fingerprint'],snapshot_id=r['snapshot_id'])

def register_draft_provider(drafts):
    if not drafts.registry.supports(PROVIDER, 1):
        drafts.registry.register(Provider(PROVIDER, 1, fields(), conflicts))


class CsvPreprocessing(CsvIntake):
    authorization_source='native_csv_preprocess_user_action'

    def __init__(self,intake,*,fault=None):
        self.paths,self.database,self.protocol,self.drafts,self.store=intake.paths,intake.database,intake.protocol,intake.drafts,intake.store
        self.fault=fault or (lambda _:None)
        register_draft_provider(self.drafts)
        self.protocol.registry.register(Adapter(OP,'csv_preprocessing.execute','1',self.verify_inputs,self.execute,self.verify_result,self.reconcile,
            read_result=self.store.result))

    def _binding(self,caller,identifier):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('SELECT document_json,input_sha256 FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (identifier,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('CSV 输入绑定不属于此项目或会话','CSV_SCOPE_MISMATCH')
        value=json_value(row[0].encode())
        if value.get('kind')!='csv-preprocessing' or digest(value)!=row[1]:fail('不是原 CSV 预处理绑定','CSV_SOURCE_CHANGED')
        return value,row[1]

    def _operation(self,caller,reference):
        row=super()._operation(caller,reference);self._binding(caller,row[0]);return row

    def _dataset(self,caller,identifier):
        binding,sha=self._binding(caller,identifier);data=self.store.read(binding['input']['table_id'],cache=False)
        if content(data)!=binding['input']:fail('指定 CSV/元数据/证据或内容身份已变化，不能改取最新输入','CSV_SOURCE_CHANGED')
        return binding,sha,data

    def _defaults(self,document):
        if document.proposal or document.status=='cancelled':return document
        order=document.parameters.get('order')
        if order is None or order.verification in ('proposed','stale') or not isinstance(order.value,list):return document
        values={}
        for i,op in enumerate(order.value):
            if op not in MODELS:continue
            for name,f in MODELS[op].model_fields.items():
                k=key(i,op,name)
                if name not in ('source','op') and not f.is_required() and k not in document.parameters:values[k]=f.get_default()
        return self._patch(document,values,source='deterministic',evidence='versioned existing parameter model defaults; displayed before execution') if values else document

    @input_errors
    def prepare(self,caller,body):
        body=Prepare.model_validate(body)
        if body.session_id!=caller.session_id:fail('会话绑定不符','CSV_SCOPE_MISMATCH')
        data=self.store.read(body.table_id,cache=False)
        request=body.model_dump(mode='json');request.pop('client_request_id');request.pop('new_processing_intent')
        requested=digest(request)
        identity=digest([requested,body.client_request_id]) if body.new_processing_intent else requested
        identifier=str(uuid5(NAMESPACE_URL,caller.project_id+':'+caller.session_id+':csv-preprocess:'+identity));reference='csv-ui:'+identifier
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE');self.protocol._scope(db,caller)
            previous=db.execute('SELECT reference,request_sha256 FROM csv_intake_request WHERE project_id=? AND session_id=? AND client_request_id=?',
                (caller.project_id,caller.session_id,body.client_request_id)).fetchone()
            if previous and tuple(previous)!=(reference,requested):fail('原请求键不能绑定不同处理意图','CSV_OPERATION_CONFLICT')
            prior=db.execute('SELECT draft_id FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if not prior:
                active=db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id)).fetchone()
                if active:
                    done=db.execute('''SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i ON i.execution_ref=u.reference
                        JOIN business_operation o ON o.operation_id=i.operation_id WHERE u.draft_id=? AND o.status IN ('succeeded','failed')''',(active[0],)).fetchone()
                    if not done:fail('会话已有草稿或未决任务，请继续或明确取消','DRAFT_ACTIVE_EXISTS')
                    db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id))
                binding=dict(kind='csv-preprocessing',input=content(data));scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=str(uuid4()))
                document=evaluate(Draft(scope=scope,provider_id=PROVIDER,field_version=1,operation=OP,
                    inputs=[InputRef(reference_id=identifier,kind='registered-csv-v3',content_sha256=digest(binding))]),self.drafts.registry)
                db.execute('INSERT INTO csv_intake_source VALUES(?,?,?,?,?)',(identifier,caller.project_id,caller.session_id,digest(binding),submissions.encode(binding)))
                db.execute('INSERT INTO configuration_draft VALUES(?,?,?,?,?)',(scope.draft_id,caller.project_id,caller.session_id,document.revision,self.drafts._raw(document)))
                db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)',(caller.project_id,caller.session_id,scope.draft_id))
                db.execute('INSERT INTO csv_user_operation(reference,project_id,session_id,source_id,draft_id,request_sha256) VALUES(?,?,?,?,?,?)',
                    (reference,caller.project_id,caller.session_id,identifier,scope.draft_id,requested))
                prior=(scope.draft_id,)
            db.execute('INSERT OR IGNORE INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,requested))
        try:return self.query(caller,reference)
        except Exception as error:
            from spectrumagent.data import DataError
            if not isinstance(error,DataError) or error.code!='TASK_NOT_FOUND':raise
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=prior[0]))
        values=dict(name=body.name,precision=body.precision)
        if body.steps is not None:
            values['order']=[s.op for s in body.steps]
            values.update({key(i,s.op,k):v for i,s in enumerate(body.steps) for k,v in s.params.items()})
        if body.reprocess_confirmed is not None:values['reprocess_confirmed']=body.reprocess_confirmed
        values={k:v for k,v in values.items() if k not in document.parameters}
        if values:document=self._patch(document,values,source='user',evidence='authenticated native ordered CSV processing configuration')
        if 'requires_reprocess_confirmation' not in document.parameters:
            self._patch(document,dict(requires_reprocess_confirmation=requires_confirmation(data)),source='trusted_metadata',evidence='actual immutable CSV processing/fitting/value history')
        return self.review(caller,reference)

    def review(self,caller,reference):
        _,d,_,_=self._operation(caller,reference)
        self._defaults(self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d)))
        from spectrumagent.data import DataError
        try:result=super().review(caller,reference)
        except DataError as error:
            # Keep failed real-input/plan validation visible and editable. This
            # token only binds the persisted draft, never authorizes execution.
            document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d))
            token=str(uuid4())
            with connect_database(self.database) as db:
                db.execute('INSERT INTO csv_intake_review VALUES(?,?,?,?,?)',
                    (token,reference,document.revision,'draft:'+digest(document.model_dump(mode='json')),caller.model_dump_json()))
            result=dict(operation_ref=reference,review_token=None,draft_token=token,input_error=error.as_dict())
        return self.describe(caller,result)

    def describe(self,caller,result):
        """Readable current binding; never substitutes for actual execution checks."""
        from .presentation import present
        source,draft_id,_,_=self._operation(caller,result['operation_ref'])
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id))
        binding,_=self._binding(caller,source)
        return {**result,'input':binding['input'],'draft':present(document,self.drafts.registry)}

    def response(self,caller,reference,receipt):
        return self.describe(caller,super().response(caller,reference,receipt))

    def accept_answer(self,caller,reference,token,*,adopt_suggestions=False):
        result=super().accept_answer(caller,reference,token)
        if adopt_suggestions:
            d=result['draft'];document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d['draft_id']))
            if document.revision!=d['revision']:fail('展示修订失效','CSV_REVIEW_STALE')
            _,fields=self.drafts.registry.get(PROVIDER,1)
            # Only suggestions in active fields displayed by this revision.
            values={};selected=[]
            for f in fields:
                if any(k not in values for k in f.dependencies) or not f.active(values):continue
                p=document.parameters.get(f.name)
                if p is None or p.verification=='stale':continue
                if p.verification=='proposed':selected.append(f.name);continue
                try:
                    value=f.adapter.validate_python(p.value,strict=True)
                    if f.validate(value,values) is None:values[f.name]=value
                except ValueError:pass
            if selected:self.drafts.update(document.scope,document.revision,accept_defaults=tuple(selected),evidence='native user accepted displayed CSV processing suggestions')
            result=self.review(caller,reference)
        return result

    def verify_inputs(self,intent):
        caller=Caller.model_validate(intent['caller']);ref=intent['inputs'][0]
        _,sha,data=self._dataset(caller,ref['reference_id'])
        if sha!=ref['content_sha256']:fail('原输入声明变化','CSV_SOURCE_CHANGED')
        params=intent['parameters']
        if params['requires_reprocess_confirmation']!=requires_confirmation(data):fail('处理历史事实不符','CSV_SOURCE_CHANGED')
        if requires_confirmation(data) and params.get('reprocess_confirmed') is not True:fail('缺少再次处理的明确意图','CSV_PREPROCESS_REPROCESS')
        compile_plan(data.metadata,params)
        return [InputEvidence(reference_id=ref['reference_id'],kind=ref['kind'],content_sha256=sha,verifier='csv-preprocess:1',
            size_bytes=len(self.store.download(data.record['id'],'data.csv')),evidence='registered actual CSV, metadata, evidence, parents, ordered models, axes and prerequisites verified')]

    def execute(self,context):
        intent=context['intent'];caller=Caller.model_validate(intent['caller']);identifier=intent['inputs'][0]['reference_id']
        binding,_=self._binding(caller,identifier);table=binding['input']['table_id']
        with ExitStack() as stack:
            for name in self.store.plan(table)['files']:
                stack.enter_context(readonly_pin(safe_path(self.store.root(),f'spectra/{table}/{name}')))
            _,_,data=self._dataset(caller,identifier);self.fault('before_computation')
            result=build(data,intent['parameters'],caller.project_id,context['task_id']);self.fault('after_computation')
            self._dataset(caller,identifier)
            self.store.validate(result)
            outcome=self.store.publish(context,result,intent['parameters']['name']);self.fault('after_publication')
            return outcome

    def query(self,caller,reference):self._operation(caller,reference);return super().query(caller,reference)

    def current(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('''SELECT u.reference FROM configuration_draft_active a JOIN csv_user_operation u ON u.draft_id=a.draft_id
                JOIN csv_intake_source s ON s.id=u.source_id WHERE a.project_id=? AND a.session_id=?
                AND json_extract(s.document_json,'$.kind')='csv-preprocessing' ''',(caller.project_id,caller.session_id)).fetchone()
        if row is None:return dict(current=None)
        from spectrumagent.data import DataError
        try:value=self.query(caller,row[0])
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
            value=self.review(caller,row[0])
        return dict(current=value)

    def resume(self,caller,reference):
        self._operation(caller,reference)
        task=self.protocol.by_reference(caller,reference)
        # Unlike intake recovery, never _build/execute to reconstruct missing files.
        return self.response(caller,reference,self.protocol.reconcile(caller,task['task_id']))
