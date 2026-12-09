"""Real CSV modeling adapter over CsvIntake records, N02 and N07a."""
from contextlib import ExitStack
from typing import Annotated
from uuid import uuid4,uuid5,NAMESPACE_URL
from pydantic import Field as Bound,FiniteFloat
from backend.database import connect_database
from spectrumagent.clarification import Field,Provider,InputRef,evaluate
from spectrumagent.clarification.schema import Draft,Scope
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.csv_preprocessing.service import CsvPreprocessing,content
from spectrumagent.csv_store.intake import CsvIntake
from spectrumagent.csv_store.store import fail,json_value,json_bytes
from spectrumagent.preprocess import submissions
from spectrumagent.tasks import Adapter,Caller,InputEvidence
from spectrumagent.tasks.service import digest
from spectrumagent.exports.common import safe_path
from spectrumagent.extraction.inputs import readonly_pin
from spectrumagent.data import DataError
from .models import Prepare,Task,Model,Mode,Grouping,Seed,Fraction,BatchList
from .split import freeze,validate,config
from .engine import fit
from .results import Artifacts

PROVIDER='csv.modeling'
OP=OperationIdentity(canonical_id='dataset.csv.supervised_holdout',adapter='csv.modeling',implementation_version='1')

def fields():
    common=(Field('name',Annotated[str,Bound(min_length=1,max_length=100)],'请给模型命名。'),
        Field('task',Task,'请明确分类或回归，须与 CSV 目标声明一致。',priority=0),
        Field('model',Model,'请选择 pls / svm / rf。',priority=1),
        Field('split_mode',Mode,'请选择普通固定留出 holdout 或跨采集批次 batch。',priority=0),
        Field('grouping',Grouping,'请选择已确认实物 sample、按来源保守分组 source 或适用表格的 independent。',priority=0),
        Field('seed',Seed,'请明确随机种子；用于留出及有随机行为的模型。',priority=1),
        Field('test_fraction',Fraction,'请明确测试比例（0至1之间）。',dependencies=('split_mode',),active=lambda v:v['split_mode']=='holdout',priority=2),
        Field('train_batches',BatchList,'请明确训练采集批次。',dependencies=('split_mode',),active=lambda v:v['split_mode']=='batch',priority=2),
        Field('test_batches',BatchList,'请明确测试采集批次。',dependencies=('split_mode',),active=lambda v:v['split_mode']=='batch',priority=2),
        Field('independent_rows_confirmed',bool,'是否明确确认此适用表格每条观测独立？不能绕过已知重复实物或影像依赖。',
            dependencies=('grouping',),active=lambda v:v['grouping']=='independent',validate=lambda x,_:None if x is True else '未取得逐行独立声明。',priority=2),
        Field('n_components',Annotated[int,Bound(ge=1,le=256)],'请明确 PLS 潜变量数。',dependencies=('model',),active=lambda v:v['model']=='pls',priority=3),
        Field('C',Annotated[FiniteFloat,Bound(gt=0,le=1000000)],'请明确 SVM/SVR 的 C。',dependencies=('model',),active=lambda v:v['model']=='svm',priority=3),
        Field('n_estimators',Annotated[int,Bound(ge=1,le=1000)],'请明确随机森林树数。',dependencies=('model',),active=lambda v:v['model']=='rf',priority=3))
    return common+(Field('frozen_split',dict,'配置完整后由可信服务冻结实际行划分，无需用户填写。',
        dependencies=('task','model','split_mode','grouping','seed'),invalidate_on=frozenset({'inputs','operation','definition','dependencies'}),priority=1000),)

class CsvModeling(CsvPreprocessing):
    authorization_source='native_csv_modeling_user_action'
    operation=OP
    field_version=1
    binding_kind='csv-modeling'
    request_model=Prepare
    execution_path='csv_modeling.train'
    record_protocol='csv-model/1'
    field_definitions=staticmethod(fields)
    split_config=staticmethod(config)
    validate_split=staticmethod(validate)

    def freeze_split(self,data,values,previous=None):return freeze(data,values)
    def train(self,data,values,context):return fit(data,values)
    def make_artifacts(self):return Artifacts(self)

    def __init__(self,intake,*,fault=None):
        self.paths,self.database,self.protocol,self.drafts,self.store=intake.paths,intake.database,intake.protocol,intake.drafts,intake.store
        self.fault=fault or (lambda _:None)
        from spectrumagent.spectral_tables import SpectralTables
        self.tables=SpectralTables(self.paths)
        self.artifacts=self.make_artifacts()
        self.drafts.registry.register(Provider(PROVIDER,self.field_version,self.field_definitions()))
        self.protocol.registry.register(Adapter(self.operation,self.execution_path,self.operation.implementation_version,self.verify_inputs,self.execute,self.verify_result,self.artifacts.reconcile))

    def _binding(self,caller,identifier):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('SELECT document_json,input_sha256 FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (identifier,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('模型输入不属于当前项目会话','CSV_MODEL_SCOPE')
        value=json_value(row[0].encode())
        if value.get('kind')!=self.binding_kind or digest(value)!=row[1]:fail('不是原 CSV 建模绑定','CSV_MODEL_INPUT_CHANGED')
        return value,row[1]

    def _history(self,data,grouping):
        """Do not let a derived declaration erase fitted or image ancestry."""
        from spectrumagent.contracts.versions import parse_data_document
        from spectrumagent.exports.common import export_file
        from spectrumagent.csv_store.store import bounded,MAX_META
        pending=[data.metadata];seen=set();current=data.metadata.rows
        actual={rid:i for i,rid in enumerate(current.row_ids)}
        while pending:
            document=pending.pop();key=(document.schema_version,document.identity.artifact_id)
            if key in seen:continue
            seen.add(key)
            if len(seen)>128:fail('模型输入父图超过128个文档上限','CSV_MODEL_RESOURCE_LIMIT')
            if document.processing.state!='known' or document.fitting.scope!='none' or any(s.fit_state!='not_required' for s in document.processing.steps):
                fail('当前或上游存在未知/已拟合历史，不能包装成独立留出评价','CSV_MODEL_FIT_SCOPE')
            if grouping=='independent' and (document.schema_version!=3 or document.sources or document.extraction is not None or document.spatial.source_shapes or any(v is not None for v in document.spatial.rows)):
                fail('上游包含影像来源，不能以逐行声明绕过依赖','CSV_MODEL_GROUPING')
            if key!=(data.metadata.schema_version,data.metadata.identity.artifact_id) and document.rows is not None:
                for rid,sample in zip(document.rows.row_ids,document.rows.sample_ids):
                    if rid in actual and sample is not None and current.sample_ids[actual[rid]]!=sample:
                        fail('当前声明丢失或改变上游已确认样品身份，不能据此忽略重复实物','CSV_MODEL_GROUPING')
            for parent in getattr(document,'parents',[]):
                if parent.kind=='legacy_dataset':fail('历史载体缺少可验证的拟合范围，不能凭新声明消除未知历史','CSV_MODEL_FIT_SCOPE')
                if parent.kind=='data_model_v3':pending.append(self.store.read(parent.artifact_id,cache=False).metadata)
                else:pending.append(parse_data_document(bounded(export_file(self.paths,self.database,parent.artifact_id,'meta.json'),MAX_META)))

    def prepare(self,caller,body):
        body=self.request_model.model_validate(body)
        if body.session_id!=caller.session_id:fail('会话绑定不符','CSV_MODEL_SCOPE')
        data=self.store.read(body.table_id,cache=False)
        request=body.model_dump(mode='json');request.pop('client_request_id');request.pop('new_modeling_intent')
        request['parameters']=body.parameters.model_dump(mode='json',exclude_unset=True)
        requested=digest(request);identity=digest([requested,body.client_request_id]) if body.new_modeling_intent else requested
        identifier=str(uuid5(NAMESPACE_URL,caller.project_id+':'+caller.session_id+':csv-model:'+identity));reference='csv-ui:'+identifier
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE');self.protocol._scope(db,caller)
            previous=db.execute('SELECT reference,request_sha256 FROM csv_intake_request WHERE project_id=? AND session_id=? AND client_request_id=?',
                (caller.project_id,caller.session_id,body.client_request_id)).fetchone()
            if previous and tuple(previous)!=(reference,requested):fail('原请求键不能绑定另一个建模意图','CSV_OPERATION_CONFLICT')
            prior=db.execute('SELECT draft_id FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
            if not prior:
                active=db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id)).fetchone()
                if active:
                    done=db.execute('''SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i ON i.execution_ref=u.reference
                        JOIN business_operation o ON o.operation_id=i.operation_id WHERE u.draft_id=? AND o.status IN ('succeeded','failed')''',(active[0],)).fetchone()
                    if not done:fail('当前会话已有草稿或未决任务，请继续或明确取消原草稿','DRAFT_ACTIVE_EXISTS')
                    db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=?',(caller.project_id,caller.session_id))
                binding=dict(kind=self.binding_kind,input=content(data));scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=str(uuid4()))
                document=evaluate(Draft(scope=scope,provider_id=PROVIDER,field_version=self.field_version,operation=self.operation,
                    inputs=[InputRef(reference_id=identifier,kind='registered-csv-v3',content_sha256=digest(binding))]),self.drafts.registry)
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
        values=dict(name=body.name,**body.parameters.model_dump(exclude_unset=True))
        values={k:v for k,v in values.items() if k not in document.parameters}
        if values:self._patch(document,values,source='user',evidence='authenticated native CSV model configuration; not execution authorization')
        return self.review(caller,reference)

    def _freeze(self,caller,reference):
        source,d,_,_=self._operation(caller,reference)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d))
        if document.proposal or document.status=='cancelled':return document
        _,definitions=self.drafts.registry.get(PROVIDER,self.field_version);values={}
        for f in definitions:
            if f.name=='frozen_split':continue
            if any(k not in values for k in f.dependencies):return document
            if not f.active(values):continue
            p=document.parameters.get(f.name)
            if p is None or p.verification in ('stale','proposed'):return document
            try:value=f.adapter.validate_python(p.value,strict=True)
            except ValueError:return document
            if f.validate(value,values) is not None:return document
            values[f.name]=value
        _,_,data=self._dataset(caller,source);self._history(data,values['grouping']);old=document.parameters.get('frozen_split')
        if old and old.verification not in ('stale','proposed') and old.source=='deterministic' and old.value.get('config_sha256')==digest(self.split_config(values)) and old.value.get('input')==content(data):
            self.validate_split(data,values,old.value);return document
        plan=self.freeze_split(data,values,old.value if old and old.source=='deterministic' else None)
        if len(json_bytes(plan))>4*1024*1024:fail('冻结划分超过4MiB上限','CSV_MODEL_RESOURCE_LIMIT')
        return self._patch(document,dict(frozen_split=plan),source='deterministic',evidence=plan['profile']+' actual row IDs, group closure, batch/class checks; '+digest(plan))

    def review(self,caller,reference):
        self._operation(caller,reference)
        try:self._freeze(caller,reference);result=CsvIntake.review(self,caller,reference)
        except DataError as error:
            _,d,_,_=self._operation(caller,reference)
            document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d));token=str(uuid4())
            with connect_database(self.database) as db:
                db.execute('INSERT INTO csv_intake_review VALUES(?,?,?,?,?)',(token,reference,document.revision,'draft:'+digest(document.model_dump(mode='json')),caller.model_dump_json()))
            result=dict(operation_ref=reference,review_token=None,draft_token=token,input_error=error.as_dict())
        return self.describe(caller,result)

    def describe(self,caller,result):
        from .presentation import present
        source,d,_,_=self._operation(caller,result['operation_ref']);binding,_=self._binding(caller,source)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d))
        if result.get('task'):
            from spectrumagent.tasks import ledger
            with connect_database(self.database) as db:
                errors=[e['detail']['error'] for e in ledger.events(db,result['task']['task_id']) if e['detail'].get('error')]
            if errors:result={**result,'task':{**result['task'],'error':errors[-1]}}
        return {**result,'input':binding['input'],'draft':present(document,self.drafts.registry)}

    def accept_answer(self,caller,reference,token,*,adopt_suggestions=False):
        result=CsvIntake.accept_answer(self,caller,reference,token)
        if adopt_suggestions:
            _,d,_,_=self._operation(caller,reference);document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=d))
            if document.revision!=result['draft']['revision']:fail('展示修订失效','CSV_REVIEW_STALE')
            _,definitions=self.drafts.registry.get(PROVIDER,self.field_version);values={};selected=[]
            for f in definitions:
                if f.name=='frozen_split' or any(k not in values for k in f.dependencies) or not f.active(values):continue
                p=document.parameters.get(f.name)
                if p is None or p.verification=='stale':continue
                if p.verification=='proposed':selected.append(f.name);continue
                try:values[f.name]=f.adapter.validate_python(p.value,strict=True)
                except ValueError:pass
            if selected:self.drafts.update(document.scope,document.revision,accept_defaults=tuple(selected),evidence='native user accepted displayed model suggestions')
            result=self.review(caller,reference)
        return result

    def verify_inputs(self,intent):
        caller=Caller.model_validate(intent['caller']);ref=intent['inputs'][0]
        _,sha,data=self._dataset(caller,ref['reference_id']);p=intent['parameters']
        self._history(data,p['grouping'])
        if sha!=ref['content_sha256'] or intent['parameter_sources']['frozen_split']['source']!='deterministic':
            fail('输入证据或冻结划分来源不符','CSV_MODEL_INPUT_CHANGED')
        train,_=self.validate_split(data,p,p['frozen_split'])
        if len(train)>10000 or p['model']=='svm' and len(train)>3000 or p['model']=='rf' and len(train)*p['n_estimators']>2000000:
            fail('超过本轮整体训练预算：最多1万训练行，SVM最多3000行，RF训练行×树数最多200万','CSV_MODEL_RESOURCE_LIMIT')
        if p['task']=='classification':
            classes=len({data.table.y[i] for i in train})
            if classes>256 or classes*len(data.X)>2000000 or p['model']=='rf' and classes*len(train)*p['n_estimators']>4000000:
                fail('超过分类资源预算：最多256类、200万行×类别分数、RF训练行×树数×类别最多400万','CSV_MODEL_RESOURCE_LIMIT')
        return [InputEvidence(reference_id=ref['reference_id'],kind=ref['kind'],content_sha256=sha,verifier='csv-model:'+self.operation.implementation_version,
            size_bytes=len(self.store.download(data.record['id'],'data.csv')),evidence='actual CSV/metadata/evidence/parents, target and fit history, frozen row partition and leakage checks')]

    def execute(self,context):
        caller=Caller.model_validate(context['intent']['caller']);identifier=context['intent']['inputs'][0]['reference_id']
        binding,_=self._binding(caller,identifier);table=binding['input']['table_id']
        with ExitStack() as stack:
            for name in self.store.plan(table)['files']:
                stack.enter_context(readonly_pin(safe_path(self.store.root(),f'spectra/{table}/{name}')))
            self.verify_inputs(context['intent']);_,_,data=self._dataset(caller,identifier)
            self.fault('before_training');files,evaluation,training=self.train(data,context['intent']['parameters'],context);self.fault('after_training')
            self.verify_inputs(context['intent'])
            return self.artifacts.publish(context,data,files,evaluation,training)

    def verify_result(self,context,result):return self.artifacts.verify(context)==result

    def response(self,caller,reference,receipt):
        run=None;result_error=None
        if receipt['status']=='succeeded':
            try:run=self.artifacts.read(caller,receipt['task_id'])['record']
            except DataError as error:result_error=error.as_dict()
            except OSError as error:result_error=dict(error='CSV_MODEL_OUTPUT_UNAVAILABLE',detail=str(error),original_type=type(error).__name__)
        # A damaged projection/file never hides the authoritative original receipt.
        # Result/download remain strict; this field explicitly reports failed verification.
        return self.describe(caller,dict(operation_ref=reference,task=receipt,run=run,result_error=result_error))

    def current(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('''SELECT u.reference FROM configuration_draft_active a JOIN csv_user_operation u ON u.draft_id=a.draft_id
                JOIN csv_intake_source s ON s.id=u.source_id WHERE a.project_id=? AND a.session_id=? AND json_extract(s.document_json,'$.kind')=? ''',
                (caller.project_id,caller.session_id,self.binding_kind)).fetchone()
        if not row:return dict(current=None)
        try:value=self.query(caller,row[0])
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
            value=self.review(caller,row[0])
        return dict(current=value)

    def discover(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            runs=[json_value(r[0].encode()) for r in db.execute('SELECT document FROM spectral_table_run WHERE project_id=? AND session_id=? ORDER BY created_at,id',(caller.project_id,caller.session_id))]
        return dict(inputs=[t for t in self.tables.list()['tables'] if t['storage_kind']=='csv_v3'],models=[r for r in runs if r.get('protocol')==self.record_protocol])
