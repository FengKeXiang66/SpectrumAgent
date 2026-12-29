"""Trusted cards, atomic admission and exact business-operation reconciliation."""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from threading import Thread
from time import time
from uuid import uuid4

from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.contracts import fingerprint
from spectrumagent.contracts.schema_v2 import ActionCard
from spectrumagent.data import DataError
from spectrumagent.exports import snapshots
from spectrumagent.preprocess import submissions
from spectrumagent.preprocess.drafts import (_draft, assert_available, validate_draft,
    ConfirmationContext, current_confirmation)
from spectrumagent.preprocess.recipes import pipeline_identity

from . import evidence, image, ledger
from .schema import ACTION, PROPOSAL, IssuedAction


def parse(adapter, value):
    try:
        return adapter.validate_python(value)
    except (ValidationError,TypeError,ValueError):
        image.reject('动作结构或参数不合法','ACTION_INVALID')


class OperatorActions:
    ttl_ms=10*60*1000

    def __init__(self,runner,sessions, *, clock=None, fault=None):
        self.runner,self.sessions,self.database,self.paths=runner,sessions,runner.database,runner.paths
        self.clock=clock or (lambda:int(time()*1000))
        self.fault=fault or (lambda _:None)
        self.executor=str(os.getpid())+':'+uuid4().hex
        with connect_database(self.database) as db:
            ledger.migrate(db)

    @staticmethod
    def _scope(db,owner, *, writing=True):
        project=projects.current(db)
        projects.require_project(db,project)
        if not db.execute('SELECT 1 FROM agent_session WHERE id=? AND project_id=?',(owner,project)).fetchone():
            image.reject('动作不属于当前项目或会话','ACTION_SCOPE_MISMATCH')
        if writing and db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?',(owner,)).fetchone():
            image.reject('会话已归档，不能受理动作','ACTION_SCOPE_MISMATCH')
        return project

    @staticmethod
    def _input_scope(db,owner,inputs):
        scope=db.execute('SELECT scope_kind FROM agent_session_scope WHERE session_id=?',(owner,)).fetchone()
        if scope is None or scope[0] not in ('global','dataset_version'):
            image.reject('会话范围未初始化','ACTION_SCOPE_MISMATCH')
        for item in inputs:
            projects.require(db,'cube',item['cube_id'])
            projects.require(db,'annotation',item['annotation_version_id'])
            if scope[0]!='global' and not db.execute('SELECT 1 FROM agent_session_member WHERE session_id=? AND cube_id=?',
                                                    (owner,item['cube_id'])).fetchone():
                image.reject('成员不在卡片会话的固定范围内','ACTION_SCOPE_MISMATCH')

    @classmethod
    def preflight(cls, db, owner, inputs):
        """Whole-image development reads. Only DB references or server bindings enter here."""
        from spectrumagent.annotation.references import skipped_members
        from spectrumagent.experiments import source_use, workspace_evidence
        project=cls._scope(db,owner)
        cls._input_scope(db,owner,inputs)
        for item in inputs:
            row=db.execute("""SELECT c.annotation_version_id,c.document_sha256,c.draft_revision,
                v.snapshot_ref,r.payload FROM annotation_confirmation_state c
                JOIN annotation_version v ON v.id=c.annotation_version_id AND v.cube_id=c.cube_id
                JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
                JOIN dataset_registry r ON r.id=c.cube_id
                WHERE c.cube_id=? AND c.annotation_version_id=?
                AND NOT EXISTS (SELECT 1 FROM annotation_review_open WHERE cube_id=c.cube_id)""",
                (item['cube_id'],item['annotation_version_id'])).fetchone()
            if not row:
                image.reject('请先保存当前影像的标注')
            if 'confirmation' in item and (list(row[:3])!=item['confirmation'] or
                    row[3]!=item['snapshot_ref'] or json.loads(row[4])!=item['registration']):
                image.reject('标注或来源登记已变化','ACTION_STALE')
        rows=[source_use.image(item['cube_id'],item.get('binary_sha256')) for item in inputs]
        graph=workspace_evidence.read_graph(db,rows)
        cubes={key[5:] for row in rows for key in graph.group(row) if key.startswith('cube:')}
        workspace_evidence.check_profile_holdouts(db,cubes)
        if skipped_members(db,project,cubes) or any(
                r['cube_id'] in cubes and not r.get('retired') and r['purpose']=='exclude'
                for r in graph.reference_rows.values()):
            image.reject('已排除的影像不能用于本次操作')
        for row in rows:
            graph.protect(row)
        return project

    @classmethod
    def _guard(cls,db,binding):
        cls._verify_goal(db,binding)
        if cls.preflight(db,binding['session_id'],binding['inputs'])!=binding['project_id']:
            image.reject('作用域变化','ACTION_SCOPE_MISMATCH')

    @contextmanager
    def _locks(self):
        # Matches SessionStore publication order and existing recipe processing.
        with self.sessions._lock,snapshots.publication_lock(),self.runner.recipes.lock:
            yield

    def _plan(self,db,owner,action):
        draft=_draft(db,action.plan_id,owner)
        if draft['revision']!=action.plan_revision:
            image.reject('方案修订已变化','ACTION_STALE')
        if draft['source_recipe_version_id']:
            assert_available(db,version_id=draft['source_recipe_version_id'])
        return draft

    @staticmethod
    def _goal(db, owner):
        from spectrumagent.agent import goals
        if goals.pending(db, owner):
            image.reject('插话待处理，请重新核对目标', 'GOAL_PENDING')
        return list(goals.latest(db, owner)[:2])

    @classmethod
    def _verify_goal(cls, db, binding):
        # A missing binding on a legacy card cannot grant a new write.
        if cls._goal(db, binding['session_id']) != binding.get('goal'):
            image.reject('目标已变化，请重新核对方案', 'GOAL_CHANGED')

    def issue(self,owner,proposal,*,request_id=None):
        proposal=parse(PROPOSAL,proposal)
        body=proposal.model_dump()
        proposal_hash=fingerprint(body)
        if len({r['cube_id'] for r in body['inputs']})!=len(body['inputs']):
            image.reject('输入资源重复','ACTION_INVALID')
        with self._locks():
            with connect_database(self.database) as db:
                project=self.preflight(db,owner,body['inputs'])
                goal=self._goal(db,owner)
            root=evidence.output_root(self.paths,project)
            evidence.probe(root)
            bindings=[]
            for reference in body['inputs']:
                with connect_database(self.database) as db:
                    self.preflight(db,owner,body['inputs'])
                bindings.append(image.input_binding(self.runner,self.sessions,reference))
            with connect_database(self.database) as db:
                self.preflight(db,owner,bindings)
            body['inputs']=[dict(resource_id=b['cube_id'],snapshot_id=b['snapshot_id'],data_fingerprint=b['data_fingerprint']) for b in bindings]
            body.update(card_id=str(uuid4()),idempotency_key=uuid4().hex)
            if proposal.kind=='operator_add_to_plan':
                _,steps=image.compile_steps(proposal.steps,normalize=True)
                body['steps']=[s.model_dump() for s in steps]
            else:
                variants=[body['variant']] if proposal.kind=='operator_execute_once' else body['variants']
                for variant in variants:
                    from spectrumagent.contracts.schema_v2 import TransformStep
                    _,steps=image.compile_steps([TransformStep.model_validate(s) for s in variant['steps']],normalize=True)
                    variant['steps']=[s.model_dump() for s in steps]
            action=parse(ACTION,body)
            binding=self._prepare(owner,project,action,bindings,str(root))
            binding['goal']=goal
            if request_id:
                binding.update(issue_request=request_id,proposal_hash=proposal_hash)
            now=self.clock()
            card=ActionCard.model_validate(dict(kind='operator_action_card',project_id=project,session_id=owner,
                card_id=action.card_id,idempotency_key=action.idempotency_key,intent_sha256=action.intent_sha256(),
                issued_at_ms=now,expires_at_ms=now+self.ttl_ms))
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                self._check_db(db,owner,project,action,binding)
                if request_id:
                    # Correlation only. Neither the card nor its fixed submission
                    # identity is supplied by the caller. Serialize concurrent retries.
                    old=db.execute("""SELECT card_json,action_json,binding_json FROM operator_action_card
                        WHERE project_id=? AND session_id=? AND json_extract(binding_json,'$.issue_request')=?""",
                        (project,owner,request_id)).fetchone()
                    if old:
                        saved=json.loads(old[2])
                        if saved.get('proposal_hash')!=proposal_hash:
                            image.reject('签卡请求与原意图不同','ACTION_IDEMPOTENCY_CONFLICT')
                        if saved!=binding:
                            image.reject('原输入或目标已变化','ACTION_STALE')
                        issued=IssuedAction.model_validate(dict(card=json.loads(old[0]),action=json.loads(old[1])))
                        self._time(issued.card)
                        return issued.model_dump()
                db.execute('INSERT INTO operator_action_card VALUES(?,?,?,?,?,?,?,?)',
                    (card.card_id,project,owner,submissions.encode(action.model_dump()),submissions.encode(card.model_dump()),
                     submissions.encode(binding),now,card.expires_at_ms))
            return IssuedAction(card=card,action=action).model_dump()

    def _prepare(self,owner,project,action,inputs,root):
        with connect_database(self.database) as db:
            draft=self._plan(db,owner,action)
        binding=dict(project_id=project,session_id=owner,inputs=inputs,output_root=root,
                     plan_sha256=pipeline_identity(draft['pipeline'],self.runner.operators)[1],variants=[])
        if action.kind=='operator_compare_plans' and action.split_id is not None:
            image.reject('当前动作仅比较影像预处理；训练评价尚未接入实际冻结 split，不能用 seed 或 split 名称代替')
        if action.kind=='operator_add_to_plan':
            pipeline,_=image.compile_steps(action.steps)
            if action.insert_at>len(draft['pipeline']['steps']):
                image.reject('插入位置超出当前草稿')
            combined=deepcopy(draft['pipeline'])
            combined['steps'][action.insert_at:action.insert_at]=pipeline['steps']
            validated=validate_draft(combined,self.runner.operators)
            if not validated['valid']:
                image.reject('插入后的草稿定义不合法')
            binding['add_pipeline']=combined
            binding['post_plan_sha256']=pipeline_identity(combined,self.runner.operators)[1]
            pipelines=[combined]
        else:
            variants=[action.variant] if action.kind=='operator_execute_once' else action.variants
            pipelines=[]
            with connect_database(self.database) as db:
                for variant in variants:
                    pipeline,_=image.compile_steps(variant.steps)
                    if variant.recipe_version_id:
                        assert_available(db,version_id=variant.recipe_version_id)
                        row=db.execute('SELECT pipeline FROM preprocess_recipe_version WHERE id=?',(variant.recipe_version_id,)).fetchone()
                        if row is None or pipeline_identity(row[0],self.runner.operators)!=pipeline_identity(pipeline,self.runner.operators):
                            image.reject('步骤与所选配方版本的完整内容不一致','ACTION_STALE')
                    binding['variants'].append(dict(variant_id=variant.variant_id,baseline=variant.baseline,
                        recipe_version_id=variant.recipe_version_id,pipeline=pipeline,
                        pipeline_sha256=pipeline_identity(pipeline,self.runner.operators)[1]))
                    pipelines.append(pipeline)
        binding['input_checks']=[]
        for item in inputs:
            with connect_database(self.database) as db:
                self.preflight(db,owner,inputs)
            facts,numeric=image.facts_for(self.runner,self.sessions,item)
            checks=[image.check_pipeline(p,facts,numeric,executing=action.kind!='operator_add_to_plan') for p in pipelines]
            binding['input_checks'].append(dict(cube_id=item['cube_id'],facts=facts,numeric=numeric,checks=checks))
        self._registered(pipelines)
        return binding

    def _registered(self,pipelines):
        from spectrumagent.preprocess import builtin_registry
        original=builtin_registry()
        for pipeline in pipelines:
            for step in pipeline['steps']:
                actual=self.runner.operators.resolve(step['op'],step['version'])
                expected=original.resolve(step['op'],step['version'])
                if actual.model is not expected.model or actual.impl is not expected.impl:
                    image.reject('当前注册实现与目录登记版本不一致，不能用相同身份签发动作')

    def _check_db(self,db,owner,project,action,binding,prior=None):
        if self._scope(db,owner)!=project:
            image.reject('作用域变化','ACTION_SCOPE_MISMATCH')
        self._verify_goal(db,binding)
        if not db.execute('SELECT 1 FROM recipe_current_draft WHERE owner_session_id=? AND draft_id=?',
                          (owner,action.plan_id)).fetchone():
            image.reject('当前配方草稿已切换','ACTION_STALE')
        self.preflight(db,owner,binding['inputs'])
        if prior is None:
            from spectrumagent.provenance import Sources, digest as source_digest
            book = Sources(db, project, owner=owner)
            saves = source_digest([
                [book.head('annotation', item['annotation_version_id']) for item in binding['inputs']],
                [book.head('recipe', item['recipe_version_id']) for item in binding['variants']
                 if item['recipe_version_id']]])
            if binding.setdefault('review_saves', saves) != saves:
                image.reject('卡片上的标注或配方已重新保存，请重新审阅','ACTION_STALE')
        draft=_draft(db,action.plan_id,owner)
        own_add=prior is not None and action.kind=='operator_add_to_plan'
        revision=action.plan_revision+(1 if own_add else 0)
        digest=binding['post_plan_sha256'] if own_add else binding['plan_sha256']
        if draft['revision']!=revision or pipeline_identity(draft['pipeline'],self.runner.operators)[1]!=digest:
            image.reject('方案修订或实际内容已变化','ACTION_STALE')
        for variant in binding['variants']:
            if variant['recipe_version_id']:
                assert_available(db,version_id=variant['recipe_version_id'])
                row=db.execute('SELECT pipeline FROM preprocess_recipe_version WHERE id=?',(variant['recipe_version_id'],)).fetchone()
                if pipeline_identity(row[0],self.runner.operators)[1]!=variant['pipeline_sha256']:
                    image.reject('配方版本 ID 对应的实际内容已变化','ACTION_STALE')

    def _stamps(self,binding):
        from spectrumagent.experiments.inputs import file_snapshot
        from spectrumagent.exports.common import safe_path
        stamps=[]
        for item in binding['inputs']:
            directory=safe_path(self.sessions.paths.snapshots,item['snapshot_ref'])
            paths=[*item['source_hashes'],*(directory/name for name in snapshots.PARTS)]
            try:
                stamps.extend(file_snapshot(path) for path in paths)
            except OSError:
                image.reject('输入文件不可用','ACTION_STALE')
        return stamps

    def _check_inputs(self,binding):
        with connect_database(self.database) as db:
            self._guard(db,binding)
        root=evidence.output_root(self.paths,binding['project_id'])
        if str(root)!=binding['output_root']:
            image.reject('卡片签发后的项目保存位置已变化','ACTION_STALE')
        evidence.probe(root)
        stamps=self._stamps(binding)
        for item in binding['inputs']:
            with connect_database(self.database) as db:
                self._guard(db,binding)
            if image.input_binding(self.runner,self.sessions,item)!=item:
                image.reject('卡片绑定的源或显式标注内容已变化','ACTION_STALE')
        return stamps

    def submit(self,owner,value):
        action=parse(ACTION,value)
        with self._locks():
            with connect_database(self.database) as db:
                project=self._scope(db,owner)
                found=db.execute('SELECT card_json,binding_json FROM operator_action_card WHERE card_id=? AND project_id=? AND session_id=?',
                                 (action.card_id,project,owner)).fetchone()
                if found is None:
                    image.reject('卡片未由当前项目会话签发','ACTION_CARD_MISMATCH')
                card=ActionCard.model_validate(json.loads(found[0]))
                binding=json.loads(found[1])
            if action.idempotency_key!=card.idempotency_key:
                image.reject('固定幂等键与卡片不一致','ACTION_CARD_MISMATCH')
            self._time(card)
            digest=action.intent_sha256()
            # Read conflicts before expensive source checks; expiration always
            # precedes replay/conflict. Recheck atomically in admission below.
            with connect_database(self.database) as db:
                old=db.execute('SELECT action_id,intent_sha256 FROM operator_action WHERE project_id=? AND session_id=? AND idempotency_key=?',
                               (project,owner,action.idempotency_key)).fetchone()
            if old and old[1]!=digest:
                image.reject('相同幂等键已经绑定不同意图','ACTION_IDEMPOTENCY_CONFLICT')
            if digest!=card.intent_sha256:
                image.reject('动作参数、范围或分支与可信卡片不同','ACTION_STALE')
            self._check_inputs(binding)
            # Re-read actual facts. Never use submitted catalog facts as grants.
            for item,expected in zip(binding['inputs'],binding['input_checks']):
                with connect_database(self.database) as db:
                    self._guard(db,binding)
                facts,numeric=image.facts_for(self.runner,self.sessions,item)
                if facts!=expected['facts'] or numeric!=expected['numeric']:
                    image.reject('实际输入条件已变化','ACTION_STALE')
                pipelines=[binding['add_pipeline']] if action.kind=='operator_add_to_plan' else [v['pipeline'] for v in binding['variants']]
                for pipeline in pipelines:
                    image.check_pipeline(pipeline,facts,numeric,executing=action.kind!='operator_add_to_plan')
            self._registered(pipelines)
            self.fault('before_accept')
            self._time(card)
            stamps=self._check_inputs(binding)
            with connect_database(self.database,timeout=30) as db:
                db.execute('BEGIN IMMEDIATE')
                self._time(card)
                prior=db.execute('SELECT action_id,intent_sha256 FROM operator_action WHERE project_id=? AND session_id=? AND idempotency_key=?',
                                 (project,owner,action.idempotency_key)).fetchone()
                if prior and prior[1]!=digest:
                    image.reject('相同幂等键已经绑定不同意图','ACTION_IDEMPOTENCY_CONFLICT')
                self._check_db(db,owner,project,action,binding,prior)
                if stamps!=self._stamps(binding):
                    image.reject('受理时输入已变化','ACTION_STALE')
                self._time(card)
                if prior:
                    identifier=prior[0]
                else:
                    identifier=str(uuid4())
                    submission=submissions.explicit_submission(identifier,owner=owner,source='ui_operator_action')
                    db.execute('INSERT INTO business_submission VALUES(?,?,?,?)',
                               (identifier,owner,'operator_action:'+identifier,card.card_id))
                    operation,_=submissions.begin(db,submission,'operator.'+action.kind.removeprefix('operator_'),action.model_dump())
                    stored_intent=dict(action=action.model_dump(),card=card.model_dump(),binding=binding)
                    db.execute('''INSERT INTO operator_action(action_id,project_id,session_id,idempotency_key,card_id,intent_sha256,
                        kind,status,operation_id,intent_json,binding_json,output_root,plan_revision,updated_at)
                        VALUES(?,?,?,?,?,?,?,'accepted',?,?,?,?,?,?)''',
                        (identifier,project,owner,action.idempotency_key,action.card_id,digest,action.kind,operation['operation_id'],
                         submissions.encode(stored_intent),submissions.encode(binding),binding['output_root'],action.plan_revision,submissions.now()))
                    ledger.event(db,identifier,'accepted',operation_id=operation['operation_id'])
                    if action.kind=='operator_add_to_plan':
                        pipeline=binding['add_pipeline']
                        db.execute('UPDATE recipe_draft SET pipeline=?,validation_result=?,revision=revision+1,updated_at=? WHERE draft_id=? AND revision=?',
                            (submissions.encode(pipeline),submissions.encode(validate_draft(pipeline,self.runner.operators)),submissions.now(),action.plan_id,action.plan_revision))
                        db.execute("UPDATE recipe_execution_confirmation SET status='invalid' WHERE draft_id=?",(action.plan_id,))
                        db.execute("UPDATE operator_action SET status='succeeded',plan_revision=plan_revision+1 WHERE action_id=?",(identifier,))
                        result=ledger.receipt(db,ledger.row(db,identifier))
                        submissions.finish(db,operation['operation_id'],'succeeded',result)
                        ledger.event(db,identifier,'draft_updated',plan_id=action.plan_id,revision=action.plan_revision+1)
                    else:
                        self._members(db,identifier,binding)
                self.fault('before_commit')
            self.fault('after_accept')
            return evidence.publish(self.paths,identifier)

    def _time(self,card):
        if not card.issued_at_ms<=self.clock()<card.expires_at_ms:
            image.reject('卡片已过期或尚未生效；旧回执可独立查询','ACTION_EXPIRED')

    def _members(self,db,identifier,binding):
        ordinal=0
        for variant in binding['variants']:
            recipe,version=str(uuid4()),str(uuid4())
            encoded,digest=pipeline_identity(variant['pipeline'],self.runner.operators)
            self.runner.recipes._create(db,recipe,version,submissions.now(),'action-'+version,'动作固定执行方案',None,encoded,None,digest)
            from spectrumagent.preprocess.recipes import record_save
            record_save(db, recipe, version, version, digest)
            execution_draft,confirmation=str(uuid4()),str(uuid4())
            db.execute('''INSERT INTO recipe_draft(draft_id,owner_session_id,revision,source_recipe_version_id,pipeline,validation_result,updated_at)
                VALUES(?,?,1,?,?,?,?)''',(execution_draft,binding['session_id'],version,encoded,
                    submissions.encode(validate_draft(variant['pipeline'],self.runner.operators)),submissions.now()))
            fixed_inputs=[dict(cube_id=b['cube_id'],annotation_version_id=b['annotation_version_id'],recipe_version_id=version) for b in binding['inputs']]
            # Explicit v2 submission is the reviewed execution confirmation. Reuse
            # the existing confirmation validator and frozen input protocol rather
            # than bypassing it with a fabricated BatchAdmission context.
            db.execute('''INSERT INTO recipe_execution_confirmation(confirmation_id,owner_session_id,draft_id,revision,
                recipe_version_id,pipeline_sha256,inputs_json,input_fingerprints,authorization_source,status,created_at)
                VALUES(?,?,?,1,?,?,?,?,?,'valid',?)''',
                (confirmation,binding['session_id'],execution_draft,version,digest,submissions.encode(fixed_inputs),
                 submissions.encode({b['cube_id']:b['run_input_fingerprint'] for b in binding['inputs']}),
                 'ui_operator_action:'+identifier,submissions.now()))
            from spectrumagent.review_sources import bind_preprocess
            bind_preprocess(db,binding['session_id'],confirmation,1,fixed_inputs)
            for item in binding['inputs']:
                ordinal+=1
                db.execute('''INSERT INTO operator_action_member(action_id,member_id,ordinal,variant_id,resource_id,recipe_version_id,confirmation_id,status)
                    VALUES(?,?,?,?,?,?,?,'pending')''',(identifier,str(ordinal),ordinal,variant['variant_id'],item['cube_id'],version,confirmation))
                ledger.event(db,identifier,'member_bound',member_id=str(ordinal),variant_id=variant['variant_id'],
                    resource_id=item['cube_id'],recipe_version_id=version,confirmation_id=confirmation)

    @classmethod
    def read_in(cls, db, owner, identifier):
        """Ownership and committed row only. No executor, reconciliation or publication."""
        project = cls._scope(db, owner, writing=False)
        record = ledger.row(db, identifier)
        if not record or record['project_id'] != project or record['session_id'] != owner:
            image.reject('回执不属于当前项目会话','ACTION_SCOPE_MISMATCH')
        return record

    def query(self,owner,identifier):
        with connect_database(self.database) as db:
            self.read_in(db, owner, identifier)
        self.reconcile(identifier)
        return evidence.publish(self.paths,identifier)

    def by_card(self,owner,card_id):
        with connect_database(self.database) as db:
            project=self._scope(db,owner,writing=False)
            row=db.execute('SELECT action_id FROM operator_action WHERE project_id=? AND session_id=? AND card_id=?',
                           (project,owner,card_id)).fetchone()
        if row is None:
            error=DataError('ACTION_RECEIPT_NOT_FOUND','此卡片在当前项目会话中尚无受理回执')
            error.status_code=404
            raise error
        return self.query(owner,row[0])

    def start(self,identifier):
        def work():
            with connect_database(self.database) as db:
                record=ledger.row(db,identifier)
            if record is None:
                return  # The project may have been deleted before this worker started.
            try:
                with projects.bind(record['project_id']),projects.activity(self.database,record['project_id']):
                    self.dispatch(identifier)
            except (DataError,OSError):
                # Durable acceptance/claim is retained; query/recovery reports it.
                return
        worker=Thread(target=work,daemon=True,name='operator-action-'+identifier)
        worker.start()
        return worker

    def dispatch(self,identifier):
        self.fault('before_dispatch')
        with connect_database(self.database) as db:
            if not self._unclaimed(db, ledger.row(db,identifier)):
                return
        # Publication is a barrier before the atomic claim, not an afterthought.
        evidence.publish(self.paths,identifier)
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            record=ledger.row(db,identifier)
            if not self._unclaimed(db,record):
                return
            binding=json.loads(record['binding_json'])
            try:
                self._guard(db,binding)
            except DataError as error:
                # No member has been claimed. Record a definitive refusal,
                # so restart recovery cannot resurrect a superseded task.
                for member in ledger.members(db,identifier):
                    self._refuse_member(db,identifier,member,error.code)
                db.execute("UPDATE operator_action SET status='failed',updated_at=? WHERE action_id=?",
                           (submissions.now(),identifier))
                submissions.finish(db,record['operation_id'],'failed',ledger.receipt(db,ledger.row(db,identifier)))
                ledger.event(db,identifier,'completed',status='failed',error=error.code)
                return
            if not submissions.claim_in_transaction(db,record['operation_id'],self.executor):
                return
            db.execute("UPDATE operator_action SET status='running',executor=?,updated_at=? WHERE action_id=?",
                       (self.executor,submissions.now(),identifier))
            ledger.event(db,identifier,'dispatched',task_id=record['operation_id'],executor=self.executor)
        self.fault('after_dispatch')
        try:
            with self._locks():
                self._execute_members(identifier)
            self.reconcile(identifier,_worker=True)
        except BaseException:
            # A call may have committed business success. Never classify the
            # action as unexecuted or fabricate failure/repeat after this point.
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE operator_action SET status='needs_reconciliation' WHERE action_id=? AND status='running'",(identifier,))
                db.execute("UPDATE business_operation SET status='needs_reconciliation' WHERE operation_id=? AND status='running'",(record['operation_id'],))
                ledger.event(db,identifier,'interrupted',executor=self.executor)
            raise
        self.fault('before_publish')
        evidence.publish(self.paths,identifier)

    @staticmethod
    def _refuse_member(db,identifier,member,code):
        db.execute("""UPDATE operator_action_member SET status='failed',error_json=?
            WHERE action_id=? AND member_id=? AND status='pending'""",
            (submissions.encode(dict(error=code)),identifier,member['member_id']))
        db.execute("UPDATE recipe_execution_confirmation SET status='invalid' WHERE confirmation_id=? AND status='valid'",
                   (member['confirmation_id'],))
        ledger.event(db,identifier,'member_failed',member_id=member['member_id'],error=code)

    def _execute_members(self,identifier):
        with connect_database(self.database) as db:
            record=ledger.row(db,identifier)
            members=ledger.members(db,identifier)
        binding=json.loads(record['binding_json'])
        for member in members:
            if member['status']!='pending':
                continue
            item=next(b for b in binding['inputs'] if b['cube_id']==member['resource_id'])
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                try:
                    self._guard(db,binding)
                except DataError as error:
                    self._refuse_member(db,identifier,member,error.code)
                    continue
                db.execute("UPDATE operator_action_member SET status='calling' WHERE action_id=? AND member_id=? AND status='pending'",(identifier,member['member_id']))
                ledger.event(db,identifier,'member_calling',member_id=member['member_id'])
            self.fault('before_business')
            try:
                self._check_inputs(binding)
                variant=next(v for v in binding['variants'] if v['variant_id']==member['variant_id'])
                with connect_database(self.database) as db:
                    frozen=db.execute('SELECT pipeline FROM preprocess_recipe_version WHERE id=?',(member['recipe_version_id'],)).fetchone()
                if frozen is None or pipeline_identity(frozen[0],self.runner.operators)[1]!=variant['pipeline_sha256']:
                    image.reject('固定执行方案的实际内容已改变','ACTION_STALE')
                self._registered([variant['pipeline']])
                context=submissions.explicit_submission(identifier,action='0.member:'+member['member_id'],owner=record['session_id'],source='ui_operator_action')
                with connect_database(self.database) as db:
                    self._guard(db,binding)
                    confirmed=db.execute('SELECT inputs_json FROM recipe_execution_confirmation WHERE confirmation_id=? AND owner_session_id=?',
                                         (member['confirmation_id'],record['session_id'])).fetchone()
                if confirmed is None:
                    image.reject('原业务执行确认缺失，不能执行卡片','ACTION_STALE')
                token=current_confirmation.set(ConfirmationContext(member['confirmation_id'],record['session_id'],confirmed[0]))
                try:
                    with submissions.execution_context(context):
                        result=self.runner.run(member['resource_id'],item['annotation_version_id'],member['recipe_version_id'])
                finally:
                    current_confirmation.reset(token)
                self.fault('after_business')
                # Read the original ledger and artifacts, never derive success
                # from the returned dict alone. Late input changes retain a run.
                try:
                    self._check_inputs(binding)
                except DataError:
                    # A late restriction cannot erase a committed child receipt.
                    self._reconcile_member(identifier,member,record)
                    continue
                self._reconcile_member(identifier,member,record)
            except DataError as error:
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    op=db.execute('SELECT operation_id,run_id,status FROM business_operation WHERE submission_ref=? AND action_ref=?',
                                  (identifier,'0.member:'+member['member_id'])).fetchone()
                    uncertain=op is not None and op[2] not in ('succeeded','failed')
                    status='needs_reconciliation' if uncertain else 'failed'
                    db.execute('''UPDATE operator_action_member SET status=?,operation_id=?,run_id=?,error_json=? WHERE action_id=? AND member_id=?''',
                        (status,op[0] if op else None,op[1] if op else None,submissions.encode(dict(error=error.code,detail=error.payload.detail)),identifier,member['member_id']))
                    ledger.event(db,identifier,'member_'+status,member_id=member['member_id'],error=error.code)
            self.fault('after_member_record')

    @staticmethod
    def _linked(db, record):
        from hashlib import sha256
        binding = json.loads(record['binding_json'])
        intent = json.loads(record['intent_json'])
        action = parse(ACTION,intent['action'])
        if (intent['binding']!=binding or action.intent_sha256()!=record['intent_sha256']
                or binding['session_id']!=record['session_id'] or binding['project_id']!=record['project_id']
                or record['kind']!=action.kind or record['card_id']!=action.card_id):
            return False
        expected = [(v['variant_id'], i['cube_id']) for v in binding['variants'] for i in binding['inputs']]
        members = ledger.members(db,record['action_id'])
        if (not expected or [(m['variant_id'],m['resource_id']) for m in members]!=expected
                or any(m['ordinal']!=n or m['member_id']!=str(n) for n,m in enumerate(members,1))):
            return False
        bound = [json.loads(r[0]) for r in db.execute("""SELECT detail_json FROM operator_action_event
            WHERE action_id=? AND stage='member_bound' ORDER BY seq""",(record['action_id'],))]
        fields = ('member_id','variant_id','resource_id','recipe_version_id','confirmation_id')
        if bound != [{k:m[k] for k in fields} for m in members]:
            return False
        events = [json.loads(r[0]) for r in db.execute("""SELECT detail_json FROM operator_action_event
            WHERE action_id=? AND stage='accepted'""",(record['action_id'],))]
        if events != [dict(operation_id=record['operation_id'])]:
            return False
        row = db.execute("""SELECT status,executor_id,payload_sha256 FROM business_operation WHERE operation_id=?
            AND owner_session_id=? AND submission_ref=? AND action_ref='0' AND kind=?
            AND authorization_source='ui_operator_action'""",
            (record['operation_id'],record['session_id'],record['action_id'],
             'operator.'+action.kind.removeprefix('operator_'))).fetchone()
        return row == ('registered' if record['status']=='accepted' else record['status'], record['executor'],
                       sha256(submissions.encode(intent['action']).encode()).hexdigest())

    @classmethod
    def _unclaimed(cls,db,record):
        if not record or record['status']!='accepted' or record['executor'] or not cls._linked(db,record):
            return False
        ref = record['action_id']
        events = [e[0] for e in db.execute('SELECT stage FROM operator_action_event WHERE action_id=?',(ref,))]
        members = ledger.members(db,ref)
        return (events.count('accepted')==1 and events.count('member_bound')==len(members)
                and set(events)=={'accepted','member_bound'}
                and all(m['status']=='pending' and not any(m[k] for k in
                    ('operation_id','run_id','result_json','error_json')) for m in members)
                and not db.execute("""SELECT 1 FROM business_operation WHERE submission_ref=?
                    AND (operation_id<>? OR run_id IS NOT NULL OR receipt_json IS NOT NULL)""",
                    (ref,record['operation_id'])).fetchone())

    def _reconcile_member(self,identifier,member,record,*,guard=None,verify_only=False):
        with connect_database(self.database) as db:
            op=db.execute('SELECT operation_id,run_id,status FROM business_operation WHERE submission_ref=? AND action_ref=? AND owner_session_id=? AND kind=?',
                          (identifier,'0.member:'+member['member_id'],record['session_id'],'preprocess.run')).fetchone()
            if verify_only and op is None and member['status']=='failed' and not member['operation_id'] and not member['run_id']:
                return bool(member['error_json'] and db.execute("""SELECT 1 FROM operator_action_event
                    WHERE action_id=? AND stage='member_failed' AND json_extract(detail_json,'$.member_id')=?
                    AND json_extract(detail_json,'$.error')=?""",
                    (identifier,member['member_id'],json.loads(member['error_json']).get('error'))).fetchone())
        if (op is None or not op[1] or member['operation_id'] not in (None,op[0])
                or member['run_id'] not in (None,op[1])):
            return
        with connect_database(self.database) as db:
            child = db.execute("""SELECT r.cube_id,r.recipe_version_id,r.status,o.authorization_source
                FROM preprocess_run r JOIN business_operation o ON r.id=o.run_id
                WHERE o.operation_id=? AND r.id=?""",(op[0],op[1])).fetchone()
            if child!=(member['resource_id'],member['recipe_version_id'],op[2],'ui_operator_action'):
                return
        status='needs_reconciliation'
        result=error=None
        if op[2]=='succeeded':
            proof=self.runner.check_operation(op[0],record['session_id'])
            if proof['success_verified']:
                run=self.runner.get(op[1])
                binding=json.loads(record['binding_json'])
                item=next(b for b in binding['inputs'] if b['cube_id']==member['resource_id'])
                variant=next(v for v in binding['variants'] if v['variant_id']==member['variant_id'])
                artifact=next(a for a in run['artifacts'] if a['kind']=='report')
                report=json.loads((self.paths.artifact_root/artifact['relative_path']).read_text('utf-8'))
                if (run['cube_id']==member['resource_id'] and run['recipe_version_id']==member['recipe_version_id']
                        and run['annotation_version_id']==item['annotation_version_id']
                        and run['input_fingerprint']==item['run_input_fingerprint']
                        and report.get('annotation_input')==dict(version_id=item['annotation_version_id'],snapshot_ref=item['snapshot_ref'],parts=item['annotation_parts'])
                        and report.get('source_hashes')==item['run_source_hashes']
                        and report.get('recipe_pipeline_sha256')==variant['pipeline_sha256']):
                    status='succeeded'
                    result=dict(run_id=run['id'],operation_id=op[0],metrics=run['metrics'],artifacts=run['artifacts'])
                else:
                    error=dict(error='ACTION_RESULT_MISMATCH',detail='原任务终态存在，但产物输入/方案内容证据与卡片不一致')
        elif op[2]=='failed':
            status='failed'
            run=self.runner.get(op[1])
            result=dict(run_id=run['id'],operation_id=op[0],artifacts=run['artifacts'])
            error=run['error'] or dict(error='ACTION_EXECUTION_FAILED')
        if verify_only:
            return (member['status']==status and member['operation_id']==op[0] and member['run_id']==op[1]
                    and (status=='failed' or json.loads(member['result_json'])==result))
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if guard:
                guard(db,ledger.row(db,identifier))
            if not db.execute("""SELECT 1 FROM business_operation WHERE operation_id=? AND run_id=?
                    AND status=? AND owner_session_id=? AND submission_ref=? AND action_ref=?""",
                    (*op[:2],op[2],record['session_id'],identifier,'0.member:'+member['member_id'])).fetchone():
                return
            current=db.execute('SELECT status,operation_id,run_id,result_json,error_json FROM operator_action_member WHERE action_id=? AND member_id=?',(identifier,member['member_id'])).fetchone()
            if current[0] in ('succeeded','failed'):
                return
            payload=(status,op[0],op[1],submissions.encode(result) if result else None,submissions.encode(error) if error else None)
            if tuple(current)==payload:
                return
            db.execute('UPDATE operator_action_member SET status=?,operation_id=?,run_id=?,result_json=?,error_json=? WHERE action_id=? AND member_id=?',
                       (*payload,identifier,member['member_id']))
            ledger.event(db,identifier,'member_'+status,member_id=member['member_id'],operation_id=op[0],run_id=op[1])

    def reconcile(self,identifier, *, interrupted=False, guard=None, _worker=False):
        from spectrumagent.execution_owner import may_be_active
        with connect_database(self.database) as db:
            record=ledger.row(db,identifier)
            if (record is None or record['kind']=='operator_add_to_plan'
                    or record['status'] not in ('running','needs_reconciliation') or not self._linked(db,record)):
                return
            if (not record['executor'] or (_worker and record['executor']!=self.executor)
                    or (not _worker and may_be_active(record['executor']))):
                return
            dispatched = [json.loads(r[0]) for r in db.execute("""SELECT detail_json FROM operator_action_event
                WHERE action_id=? AND stage='dispatched'""",(identifier,))]
            if dispatched != [dict(executor=record['executor'],task_id=record['operation_id'])]:
                return
            if guard:
                guard(db,record)
            if self._scope(db,record['session_id'],writing=bool(guard))!=record['project_id']:
                return
            self._input_scope(db,record['session_id'],json.loads(record['binding_json'])['inputs'])
            members=ledger.members(db,identifier)
        if not _worker:
            for member in members:
                if (member['status'] in ('succeeded','failed') and
                        not self._reconcile_member(identifier,member,record,verify_only=True)):
                    return
        for member in members:
            if member['status'] in ('calling','needs_reconciliation'):
                self._reconcile_member(identifier,member,record,guard=guard)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            record=ledger.row(db,identifier)
            members=ledger.members(db,identifier)
            if guard:
                guard(db,record)
            if not members or not self._linked(db,record):
                return
            statuses={m['status'] for m in members}
            if record['status'] in ('succeeded','failed'):
                return
            if statuses<={'succeeded','failed'}:
                status='failed' if 'failed' in statuses else 'succeeded'
                db.execute('UPDATE operator_action SET status=?,updated_at=? WHERE action_id=?',(status,submissions.now(),identifier))
                result=ledger.receipt(db,ledger.row(db,identifier))
                submissions.finish(db,record['operation_id'],status,result)
                ledger.event(db,identifier,'completed',status=status)
            elif record['status']!='needs_reconciliation' and (interrupted or 'needs_reconciliation' in statuses):
                db.execute("UPDATE operator_action SET status='needs_reconciliation',updated_at=? WHERE action_id=?",(submissions.now(),identifier))
                db.execute("UPDATE business_operation SET status='needs_reconciliation' WHERE operation_id=? AND status NOT IN ('succeeded','failed')",(record['operation_id'],))
                if record['status']!='needs_reconciliation':
                    ledger.event(db,identifier,'needs_reconciliation',reason='Original task has no verified terminal evidence; no automatic repeat')

    def recover(self):
        """Only known undispatched work resumes. Claimed work is reconciled."""
        with connect_database(self.database) as db:
            records=[ledger.row(db,r[0]) for r in db.execute("SELECT action_id FROM operator_action WHERE status NOT IN ('succeeded','failed')").fetchall()]
        queued=[]
        for record in records:
            with projects.bind(record['project_id']):
                from spectrumagent.execution_owner import may_be_active
                try:
                    if record['status']=='accepted':
                        with connect_database(self.database) as db:
                            if self._unclaimed(db,record):
                                queued.append(record['action_id'])
                    elif record['executor'] and not may_be_active(record['executor']):
                        self.reconcile(record['action_id'],interrupted=True)
                except (DataError,ValueError,KeyError,TypeError,OSError,StopIteration):
                    continue
        return queued


def process_alive(executor):
    if not executor:
        return False
    try:
        pid=int(executor.split(':')[0])
        if os.name=='nt':
            import ctypes
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.OpenProcess.restype=ctypes.c_void_p
            handle=kernel.OpenProcess(0x1000,False,pid)
            if not handle:
                return ctypes.get_last_error()!=87  # Only ERROR_INVALID_PARAMETER proves a missing PID.
            try:
                code=ctypes.c_ulong()
                return not kernel.GetExitCodeProcess(ctypes.c_void_p(handle),ctypes.byref(code)) or code.value==259
            finally:
                kernel.CloseHandle(ctypes.c_void_p(handle))
        os.kill(pid,0)
        return True
    except PermissionError:
        return True
    except (ValueError,OSError):
        return False
