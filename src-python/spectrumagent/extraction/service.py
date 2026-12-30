"""Production N02/N07b binding using N04a's native intake receipts and publisher.

No new task, grant or publication ledger. The shared native-action records keep
their existing table names; a binding kind and Caller channel separate stages.
"""
from typing import Annotated,Literal
from functools import wraps
import math
from uuid import UUID,uuid4,uuid5,NAMESPACE_URL
from pydantic import Field as Bound,TypeAdapter

from backend.database import connect_database
from spectrumagent.clarification import Field,Provider,InputRef
from spectrumagent.clarification.schema import Draft,Scope
from spectrumagent.clarification.engine import evaluate
from spectrumagent.contracts import schema_v3 as v3
from spectrumagent.csv_store.intake import CsvIntake, PROVIDER as CSV_PROVIDER
from spectrumagent.csv_store.store import json_value
from spectrumagent.csv_store.progress import stage
from spectrumagent.tasks import Adapter,Caller,InputEvidence,Resolution
from spectrumagent.tasks.service import digest
from spectrumagent.preprocess import submissions
from .kernel import METHODS,declaration,identity,selections,sampled_groups,versions,fail
from .inputs import inputs_for
from . import scope as read_scope
from .models import Prepare
from .result import bundle

PROVIDER='spectral.extraction.'
COMMON={'method','target_kind','regression_targets','target_unit','grouping_basis','grouping_scope_id','batches','precision'}
SAMPLERS={'patch_mean':v3.PatchParams,'region_cluster':v3.ClusterParams}
PARAMS={**{k:tuple(v.model_fields) for k,v in SAMPLERS.items()},'specified_pixels':('coordinates',),'region_center':(),'stride':('step',),'region_mean':(),'region_median':(),
        'eroded_mean':('radius','minimum_retained_pixels','quality_filter')}


def input_errors(function):
    @wraps(function)
    def checked(*args,**kwargs):
        try:return function(*args,**kwargs)
        except (ValueError,UnicodeError,OverflowError) as error:
            fail('提取输入或参数无效：'+str(error)[:600],'EXTRACTION_INVALID')
    return checked


def fields(method,*,include_method=False):
    result=[Field('method',Literal[*METHODS],'请明确希望使用的提取方法。',required=False,priority=-1,
        validate=lambda v,_:None if v==method else '提示词的方法与所选方法不符，请切换方法后重新发送，不能按另一方法执行。'),
        Field('source_ids',list[v3.Id],'固定源身份需重新核验。',priority=-2),
        Field('name',Annotated[str,Bound(min_length=1,max_length=100)],'请命名输出数据集。'),
        Field('target_kind',Literal['classification','regression','none'],'请选择分类标签、明确回归值或无目标。',priority=0),
        Field('regression_targets',dict[str,float|None],'请明确来源:区域到回归目标的映射；缺目标可明确为空。',
            dependencies=('target_kind',),active=lambda v:v['target_kind']=='regression',priority=1,
            validate=lambda v,_:None if all(t is None or math.isfinite(t) and (not isinstance(t,int) or abs(t)<=2**53) for t in v.values()) else '回归目标须有限；超出float64精确整数范围不能转换。'),
        Field('target_unit',str|None,'请明确回归单位或未知。',dependencies=('target_kind',),active=lambda v:v['target_kind']=='regression'),
        Field('grouping_basis',Literal['unknown','source','batch'],'请明确按来源/采集批次分组，或保存为未知分组。',priority=1),
        Field('grouping_scope_id',v3.Id,'请给出明确的分组命名空间。',dependencies=('grouping_basis',),active=lambda v:v['grouping_basis']!='unknown'),
        Field('batches',dict[v3.Id,v3.Id|None],'请重新核验采集批次，未知保留空。',dependencies=('source_ids',),
            validate=lambda v,d:None if set(v)==set(d['source_ids']) else '批次映射必须逐一对应固定来源。',invalidate_on=frozenset({'inputs'}),priority=1),
        Field('ordinary_without_complete_batches',bool,'采集批次不完整，是否明确暂按普通数据保存并保留未知批次？',
            dependencies=('batches',),active=lambda v:any(b is None for b in v['batches'].values()),validate=lambda v,_:None if v is True else '必须明确确认，不能代选。',
            invalidate_on=frozenset({'inputs','dependencies'}),priority=2),
        Field('precision',Literal['preserve','float64','float32_lossy'],'请明确精度。',validate=lambda v,_:None if v in
            (('float64','float32_lossy') if method in ('region_mean','region_median','eroded_mean','patch_mean','region_cluster') else ('preserve','float32_lossy')) else '原像元保留原值；聚合计算默认为float64。')]
    definitions={'coordinates':(Annotated[list[v3.Pixel],Bound(min_length=1)],'请按顺序给出来源和原图0基坐标。'),
        'step':(v3.Positive,'请给出原图全局网格的正整数步长。'),'radius':(v3.Positive,'请给出正方形腐蚀半径。'),
        'minimum_retained_pixels':(v3.Positive,'请给出腐蚀及质量过滤后最少保留像元数。'),
        'quality_filter':(Annotated[v3.QualityDisabled|v3.QualityEnabled,Bound(discriminator='mode')],'请明确质量过滤规则。')}
    if method in SAMPLERS:
        for name,field in SAMPLERS[method].model_fields.items():
            definitions[name]=(field.rebuild_annotation(),'请核对采样参数 '+name)
    for name in PARAMS[method]:
        annotation,question=definitions[name];result.append(Field(name,annotation,question,priority=0,invalidate_on=frozenset({'inputs'})))
    return tuple(result if include_method else result[1:])


class ExtractionService(CsvIntake):
    authorization_source='native_extraction_user_action'

    def __init__(self,sessions,native_intake,*,fault=None):
        self.sessions=sessions;self.paths=native_intake.paths;self.database=native_intake.database
        self.protocol=native_intake.protocol;self.drafts=native_intake.drafts;self.store=native_intake.store
        self.fault=fault or (lambda _:None)
        for method in METHODS:
            self.drafts.registry.register(Provider(PROVIDER+method,1,fields(method)))
            self.drafts.registry.register(Provider(PROVIDER+method,2,fields(method,include_method=True)))
            # Replays of committed v1 tasks keep the fixed top-left grid.
            for version in versions(method):
                self.protocol.registry.register(Adapter(identity(method,str(version)),'extraction.service.execute','1',
                    self.verify_inputs,self.execute,self.verify_result,self.reconcile,read_result=self.store.result))

    def _binding(self,caller,identifier):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('SELECT document_json,input_sha256 FROM csv_intake_source WHERE id=? AND project_id=? AND session_id=?',
                (identifier,caller.project_id,caller.session_id)).fetchone()
        if not row:fail('固定提取输入不属于此作用域','EXTRACTION_SCOPE')
        value=json_value(row[0].encode())
        if value.get('kind')!='spectral-extraction':fail('此引用不是提取操作','EXTRACTION_SCOPE')
        return value,row[1]

    def _operation(self,caller,reference):
        row=super()._operation(caller,reference);self._binding(caller,row[0]);return row

    def request_identity(self,caller,body):
        raw=body.model_dump(mode='json');raw.pop('client_request_id');raw.pop('ordinary_without_complete_batches');raw.pop('new_import_intent')
        if not raw['standalone']:
            raw.pop('standalone')
        requested=digest(raw);nonce=str(UUID(body.client_request_id))
        value=digest([requested,nonce]) if body.new_import_intent else requested
        identifier=str(uuid5(NAMESPACE_URL,caller.project_id+':'+caller.session_id+':extraction:'+value));reference='csv-ui:'+identifier
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller)
            previous=db.execute('SELECT reference,request_sha256 FROM csv_intake_request WHERE project_id=? AND session_id=? AND client_request_id=?',
                (caller.project_id,caller.session_id,body.client_request_id)).fetchone()
        if previous and tuple(previous)!=(reference,requested):fail('原请求键绑定不同提取意图','CSV_OPERATION_CONFLICT')
        return identifier,reference,requested

    @input_errors
    def prepare(self,caller,body,*,external=None,expected=None):
        body=Prepare.model_validate(body)
        if body.session_id!=caller.session_id:fail('会话绑定不符','EXTRACTION_SCOPE')
        identifier,reference,request_sha=self.request_identity(caller,body)
        with connect_database(self.database) as db:prior=db.execute('SELECT draft_id FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
        if prior:
            source = self._operation(caller,reference)[0]
            read_scope.check(self.store,caller.project_id,self._binding(caller,source)[0])
            try:return self.query(caller,reference)
            except Exception as error:
                from spectrumagent.data import DataError
                if not isinstance(error,DataError) or error.code!='TASK_NOT_FOUND':raise
            document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=prior[0]))
        else:
            unknown=set(body.parameters)-COMMON-set(PARAMS[body.method])
            if unknown:fail('未注册参数：'+','.join(sorted(unknown)))
            selected=[s.model_dump() for s in body.inputs]
            requested=dict(selections=selected,external=external,fixed=expected)
            with inputs_for(self.sessions,requested,self.store,caller.project_id) as (_,fixed):pass
            binding=dict(kind='spectral-extraction',selections=selected,fixed=fixed)
            if external:binding['external']=external
            if body.standalone:
                binding['standalone'] = True
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE');self.protocol._scope(db,caller)
                read_scope.check(self.store,caller.project_id,binding,db)
                if db.execute('SELECT 1 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone():fail('原请求准备中，请重读原请求','CSV_PREPARE_CONFLICT')
                active=self.drafts.active_slot(db, caller.project_id, caller.session_id, replacing=True)
                if active:
                    done=db.execute('''SELECT 1 FROM csv_user_operation u JOIN business_operation_intent i ON i.execution_ref=u.reference
                        JOIN business_operation o ON o.operation_id=i.operation_id WHERE u.draft_id=? AND o.status IN ('succeeded','failed')''',(active.scope.draft_id,)).fetchone()
                    if not done and active.provider_id == CSV_PROVIDER:
                        done = self._release_unsubmitted(db, caller, active.scope.draft_id)
                    if not done and body.standalone and active.provider_id.startswith(PROVIDER):
                        old = db.execute('''SELECT s.document_json FROM csv_user_operation u
                            JOIN csv_intake_source s ON s.id=u.source_id
                            WHERE u.draft_id=? AND u.authorized_sha256 IS NULL''',
                            (active.scope.draft_id,)).fetchone()
                        if old and json_value(old[0].encode()).get('standalone') is True:
                            done = self._release_unsubmitted(db, caller, active.scope.draft_id)
                    if not done:fail('会话已有草稿或未决任务，请继续或明确取消','DRAFT_ACTIVE_EXISTS')
                    db.execute('DELETE FROM configuration_draft_active WHERE project_id=? AND session_id=? AND draft_id=?',
                               (caller.project_id,caller.session_id,active.scope.draft_id))
                scope=Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=str(uuid4()))
                document=evaluate(Draft(scope=scope,provider_id=PROVIDER+body.method,field_version=2,operation=identity(body.method),
                    inputs=[InputRef(reference_id=identifier,kind='saved-annotation-source',content_sha256=digest(binding))]),self.drafts.registry)
                db.execute('INSERT INTO csv_intake_source VALUES(?,?,?,?,?)',(identifier,caller.project_id,caller.session_id,digest(binding),submissions.encode(binding)))
                db.execute('INSERT INTO configuration_draft VALUES(?,?,?,?,?)',(scope.draft_id,caller.project_id,caller.session_id,document.revision,self.drafts._raw(document)))
                db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)',(caller.project_id,caller.session_id,scope.draft_id))
                db.execute('INSERT INTO csv_user_operation(reference,project_id,session_id,source_id,draft_id,request_sha256) VALUES(?,?,?,?,?,?)',
                    (reference,caller.project_id,caller.session_id,identifier,scope.draft_id,request_sha))
                db.execute('INSERT INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,request_sha))
        try:
            return self._finish_prepare(caller, body, document, identifier, reference, request_sha)
        except Exception:
            if not prior:
                with connect_database(self.database,timeout=30) as db:
                    db.execute('BEGIN IMMEDIATE')
                    self._release_unsubmitted(db, caller, scope.draft_id)
            raise

    def _finish_prepare(self, caller, body, document, identifier, reference, request_sha):
        # Recover an interrupted initial parameter save, preserving accepted answers.
        defaults=dict(source_ids=[s.cube_id for s in body.inputs],name=body.name,target_unit=None,
            precision='float64' if body.method in ('region_mean','region_median','eroded_mean','patch_mean','region_cluster') else 'preserve',
            batches={s.cube_id:None for s in body.inputs})
        if body.method in SAMPLERS:
            defaults.update(declaration(body.method,body.parameters).params.model_dump())
        if document.field_version>=2:defaults['method']=body.method
        if body.method=='eroded_mean':defaults['quality_filter']=dict(mode='disabled')
        deterministic={k:v for k,v in defaults.items() if k not in document.parameters and k not in body.parameters and k!='name'}
        if deterministic:document=self._patch(document,deterministic,source='deterministic',evidence='contract constants/resource defaults; absent verified batch remains null, no inferred identity')
        supplied=dict(body.parameters,name=body.name)
        if body.ordinary_without_complete_batches is not None:supplied['ordinary_without_complete_batches']=body.ordinary_without_complete_batches
        supplied={k:v for k,v in supplied.items() if k not in document.parameters or k=='ordinary_without_complete_batches' and document.parameters[k].value!=v}
        if supplied:document=self._patch(document,supplied,source='user',evidence='authenticated native extraction configuration')
        with connect_database(self.database) as db:
            db.execute('INSERT OR IGNORE INTO csv_intake_request VALUES(?,?,?,?,?)',(caller.project_id,caller.session_id,body.client_request_id,reference,request_sha))
        return self.review(caller,reference)

    def inputs(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller)
            rows=db.execute('''SELECT d.id,a.id,a.created_at FROM dataset_registry d
                LEFT JOIN annotation_version a ON a.cube_id=d.id WHERE d.project_id=?
                AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=d.id) ORDER BY d.rowid''',(caller.project_id,)).fetchall()
        names=self.sessions.registry.display_names()
        return dict(inputs=[dict(cube_id=c,display_name=names[c],annotation_version_id=v,saved_at=t) for c,v,t in rows])

    def current(self,caller):
        with connect_database(self.database) as db:
            self.protocol._scope(db,caller,writing=False)
            row=db.execute('''SELECT u.reference FROM configuration_draft_active a JOIN csv_user_operation u ON u.draft_id=a.draft_id
                JOIN csv_intake_source s ON s.id=u.source_id WHERE a.project_id=? AND a.session_id=?
                AND json_extract(s.document_json,'$.kind')='spectral-extraction' ''',(caller.project_id,caller.session_id)).fetchone()
        if row is None:return dict(current=None)
        from spectrumagent.data import DataError
        try:result=self.query(caller,row[0])
        except DataError as error:
            if error.code!='TASK_NOT_FOUND':raise
            result=self.review(caller,row[0])
        return dict(current=result)

    def describe(self,caller,result):
        from .presentation import present
        source,draft_id,_,_=self._operation(caller,result['operation_ref'])
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id))
        binding,_=self._binding(caller,source);names=self.sessions.registry.display_names()
        if result.get('task'):
            from spectrumagent.tasks import ledger
            with connect_database(self.database) as db:
                history=ledger.events(db,result['task']['task_id'])
            errors=[e['detail']['error'] for e in history if e['detail'].get('error')]
            if errors:result={**result,'task':{**result['task'],'error':errors[-1]}}
        return {**result,'session_id':caller.session_id,'method':document.operation.canonical_id.removeprefix('spectral.extract.'),
            'inputs':[{**s,'display_name':names.get(s['cube_id'],'源影像')} for s in binding['selections']],
            'draft':present(document,self.drafts.registry)}

    def review(self,caller,reference):return self.describe(caller,super().review(caller,reference))

    def accept_answer(self,caller,reference,token,*,adopt_suggestions=False):
        result=super().accept_answer(caller,reference,token)
        if adopt_suggestions:
            _,draft_id,_,_=self._operation(caller,reference)
            d=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=draft_id))
            if d.revision!=result['draft']['revision']:fail('参数展示已过期，请重新读取','CSV_REVIEW_STALE')
            names=tuple(f['field'] for f in result['draft']['fields'] if f['verification']=='proposed')
            if names:self.drafts.update(d.scope,d.revision,accept_defaults=names,evidence='native user explicitly adopted displayed extraction suggestions')
            result=self.review(caller,reference)
        return result

    def _plan(self,intent):
        caller=Caller.model_validate(intent['caller']);ref=intent['inputs'][0]
        binding,sha=self._binding(caller,ref['reference_id'])
        if sha!=ref['content_sha256'] or digest(binding)!=sha:fail('固定输入绑定不符','EXTRACTION_SOURCE_CHANGED')
        method=intent['operation']['canonical_id'].removeprefix('spectral.extract.')
        params=intent['parameters'];extract=declaration(method,params,version=intent['operation']['implementation_version'])
        if params['target_kind']=='regression' and any(type(v) is int and abs(v)>2**53 for v in params['regression_targets'].values()):
            fail('回归目标整数不能经float64损失转换')
        if params['source_ids']!=[s['cube_id'] for s in binding['selections']]:fail('来源参数不能替换固定输入','EXTRACTION_SOURCE_CHANGED')
        if params['grouping_basis']=='batch' and any(v is None for v in params['batches'].values()):fail('批次分组需要完整真实批次')
        if any(v is None for v in params['batches'].values()) and params.get('ordinary_without_complete_batches') is not True:fail('未知批次须明确普通数据保存')
        return binding,extract

    def verify_inputs(self,intent):
        binding,extract=self._plan(intent)
        with inputs_for(self.sessions,binding,self.store,intent['caller']['project_id']) as (rasters,_):
            groups=selections(rasters,extract)
            if intent['parameters']['target_kind']=='regression':
                if extract.method=='patch_mean' and extract.implementation.implementation_version=='2':
                    groups=sampled_groups(groups,extract)
                expected={g.raster.source_id+':'+g.region_id for g in groups}
                if set(intent['parameters']['regression_targets'])!=expected:
                    fail('回归映射须逐一对应最终输出区域；缺目标请明确设为空')
            if extract.method=='specified_pixels' and len({(p.source_id,p.row,p.col) for p in extract.params.coordinates})!=len(extract.params.coordinates):fail('重复坐标')
        ref=intent['inputs'][0]
        return [InputEvidence(reference_id=ref['reference_id'],kind=ref['kind'],content_sha256=ref['content_sha256'],
            verifier='extraction.image:1',evidence='fixed saved JSON, raw source parts and final RegionMap verified',
            size_bytes=sum(len(submissions.encode(g.pixels)) for g in groups))]

    def execute(self,context):
        intent=context['intent'];binding,extract=self._plan(intent)
        with inputs_for(self.sessions,binding,self.store,intent['caller']['project_id']) as (rasters,_):
            groups=selections(rasters,extract);self.fault('before_raw_read')
            def guard(db=None):
                read_scope.check(self.store,intent['caller']['project_id'],binding,db)
            guard()
            stage('extract','准备取谱')
            result=bundle(rasters,groups,extract,intent['parameters'],intent['caller']['project_id'],context['task_id'],
                          temporary_root=self.store.root()/'cache'/'extraction')
            self.fault('after_computation')
            guard()
            stage('publish','校验并保存光谱表')
            # Recheck DB version refs before any publication side effects.
            from spectrumagent.exports import snapshots
            for raster in rasters:
                if raster.ownership is None:snapshots.check(self.sessions,raster.snapshot)
            from spectrumagent.exports.common import digest as file_digest
            if any(file_digest(path)!=r.parts[key] for r in rasters for key,path in r.paths.items()):
                fail('计算后原输入已变化，不能发布','EXTRACTION_SOURCE_CHANGED')
            self.store.validate(result)
            outcome=self.store.publish(context,result,intent['parameters']['name'],check_scope=guard)
            self.fault('after_publication')
            return outcome

    def query(self,caller,reference):
        self._operation(caller,reference)
        return self.describe(caller,super().query(caller,reference))

    def reconcile(self,context):
        # Shared final-directory verification only. Incomplete evidence never
        # calls _build, compute, execute or an extraction retry.
        def guard(db):
            binding,_ = self._plan(context['intent'])
            read_scope.check(self.store,context['intent']['caller']['project_id'],binding,db)
        return super().reconcile(context,check_scope=guard)

    def resume(self,caller,reference):
        self._operation(caller,reference)
        task=self.protocol.by_reference(caller,reference)
        return self.response(caller,reference,self.protocol.reconcile(caller,task['task_id']))
