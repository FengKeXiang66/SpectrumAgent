"""Session-local copies. Only RecipeDrafts and RegressionPlans execute work."""
import json
import re
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.preprocess import submissions
from spectrumagent.provenance import Sources, Use, digest, ref
from . import rebuild_inputs as inputs, step_plan
from .regression_admission import require_session
from .regression_plan import encode


def initialize(database):
    with connect_database(database) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS regression_rebuild(
            id TEXT PRIMARY KEY, project TEXT NOT NULL, owner TEXT NOT NULL, source TEXT NOT NULL,
            source_stamp TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
            mapping TEXT, plan_revision INTEGER, created_at TEXT NOT NULL)""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS open_regression_rebuild
            ON regression_rebuild(owner) WHERE status IN ('draft','assembled')""")
        db.execute("""CREATE TABLE IF NOT EXISTS rebuild_action(
            request TEXT PRIMARY KEY, project TEXT NOT NULL, owner TEXT NOT NULL, action TEXT NOT NULL,
            request_hash TEXT NOT NULL, rebuild TEXT NOT NULL, revision INTEGER NOT NULL, scope TEXT NOT NULL,
            submission TEXT UNIQUE, created_at TEXT NOT NULL, UNIQUE(rebuild, revision))""")


def active(db, sid):
    row = db.execute("""SELECT id,source,revision,status,source_stamp,plan_revision FROM regression_rebuild
        WHERE owner=? AND project=? AND status IN ('draft','assembled')""", (sid,projects.current(db))).fetchone()
    if row:
        return dict(zip(('id','source','revision','status','stamp','plan_revision'),row))


def link(db, sid):
    item = active(db,sid)
    if item and projects.owned(db,'training',item['source']):
        return {key:item[key] for key in ('source','revision','status')}


def guard(ok, detail='重建范围、修订或操作状态已变化，请重新核对'):
    if not ok:
        raise DataError('REBUILD_CONFLICT', detail)


def idle(db, sid):
    guard(not db.execute("""SELECT 1 FROM agent_session_request WHERE session_id=? AND status='running'
        UNION ALL SELECT 1 FROM agent_round WHERE session_id=? AND status IN
        ('running','human_check','plan_check') LIMIT 1""",(sid,sid)).fetchone(),
        '请先处理当前会话中的请求或待确认事项')


def pending_batch(db, *, sid=None, project=None, members=()):
    """Covers the gap between batch admission and the first per-cube run."""
    condition = 'a.owner=?' if sid else """a.project=? AND EXISTS(
        SELECT 1 FROM json_each(a.scope) m JOIN json_each(?) c
        ON json_extract(m.value,'$.cube')=c.value)"""
    return db.execute("""SELECT 1 FROM rebuild_action a JOIN business_operation b
        ON b.submission_ref=a.submission AND b.owner_session_id=a.owner
        WHERE b.status IN ('registered','running','needs_reconciliation') AND """
        + condition + ' LIMIT 1', (sid,) if sid else (project,encode(members))).fetchone() is not None


def progress(db, sid, item):
    replacements, failures, history = {}, {}, []
    if item:
        rows = db.execute("""SELECT a.submission,a.scope,b.status,b.receipt_json,a.action
            FROM rebuild_action a LEFT JOIN business_operation b ON b.owner_session_id=a.owner
            AND b.submission_ref=a.submission AND b.action_ref='0'
            AND b.kind IN ('preprocess.draft_execute','preprocess.draft_retry')
            WHERE a.rebuild=? AND a.owner=? AND a.project=? AND (a.submission IS NOT NULL OR a.action='select_run')
            ORDER BY a.revision""", (item['id'],sid,projects.current(db))).fetchall()
        for submission, raw, status, receipt, action in rows:
            if action=='select_run':
                selected = json.loads(raw)
                if not inputs.acknowledged(db,sid,selected):
                    return None
                replacements[selected['cube']] = selected
                failures.pop(selected['cube'],None)
                continue
            if status not in ('succeeded','failed') or not receipt:
                return None
            batch = json.loads(receipt)
            if batch.get('rejected'):
                continue
            scope = json.loads(raw)
            if len(scope) != len(batch.get('items',[])) or batch.get('truncated'):
                return None
            history.append(dict(succeeded=batch['succeeded'],failed=batch['failed']))
            for expected, result in zip(scope,batch['items']):
                cube, run = expected['cube'],result.get('run_id')
                if result['cube_id'] != cube or result['status'] not in ('failed','succeeded'):
                    return None
                if result['status']=='succeeded':
                    if not inputs.acknowledged(db,sid,dict(expected,run=run)):
                        return None
                    if not run or not db.execute("""SELECT 1 FROM business_operation b JOIN preprocess_run p
                        ON p.id=b.run_id AND p.status='succeeded' AND p.cube_id=? AND p.annotation_version_id=?
                        AND p.recipe_version_id=? AND p.input_fingerprint=?
                        WHERE b.submission_ref=? AND b.owner_session_id=? AND b.run_id=?
                        AND b.status='succeeded' AND b.kind='preprocess.run'""",
                        (cube,expected['annotation'],expected['recipe'],expected['fingerprint'],submission,sid,run)).fetchone():
                        return None
                    replacements[cube] = dict(expected,run=run)
                    failures.pop(cube,None)
                else:
                    if result.get('error_code') in ('OPERATION_IN_PROGRESS','OPERATION_RECONCILIATION_REQUIRED',
                                                   'OPERATION_NEEDS_RECONCILIATION'):
                        return None
                    if run and not db.execute("SELECT 1 FROM preprocess_run WHERE id=? AND cube_id=? AND status='failed'",
                                              (run,cube)).fetchone():
                        return None
                    failures[cube] = submission,expected
    return replacements,failures,history


class Rebuild:
    def __init__(self, store, body):
        self.store, self.body = store, body
        self.sid, self.project, self.run = map(str,(body.session_id,body.project_id,body.source_id))
        self.epoch = store.annotation_epoch
        self.plans = store.regression_plans
        self.database = store.database
        self.request = str(body.request_id)
        self.request_hash = digest(body.model_dump(mode='json'))

    def authorize(self, db):
        self.store.require_active(self.sid,self.epoch)
        require_session(db,self.sid)
        guard(projects.current(db)==self.project)
        return Sources(db,self.project,owner=self.sid)

    def receipt(self, db):
        row = db.execute("""SELECT a.request_hash,a.action,a.revision,a.submission,b.status,b.receipt_json
            FROM rebuild_action a LEFT JOIN business_operation b ON b.submission_ref=a.submission
            AND b.action_ref='0' AND b.owner_session_id=a.owner WHERE a.request=? AND a.project=? AND a.owner=?""",
            (self.request,self.project,self.sid)).fetchone()
        if row:
            guard(row[0]==self.request_hash, '请求身份已绑定其他操作')
            result = dict(request_id=self.request, action=row[1],revision=row[2],status=row[4] if row[3] else 'succeeded')
            if row[5]:
                batch = json.loads(row[5])
                result['receipt'] = {k:batch[k] for k in ('items','succeeded','failed','rejected') if k in batch}
            return result

    def record(self, db, identifier, revision, scope=(), submission=None):
        self.store.require_active(self.sid,self.epoch)
        title = '归档训练副本' if self.body.action=='resume_archive' else '回归重建'
        db.execute("""UPDATE agent_session SET updated_at=?,title=CASE WHEN title='' THEN ? ELSE title END
            WHERE id=? AND project_id=?""",(submissions.now(),title+' · '+self.run[:8],self.sid,self.project))
        db.execute('INSERT INTO rebuild_action VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (self.request,self.project,self.sid,self.body.action,self.request_hash,identifier,
                    revision,encode(scope),submission,submissions.now()))

    def selection(self, db):
        return db.execute("""SELECT json_extract(context_json,'$.selected_cube_id') FROM agent_session
            WHERE id=? AND project_id=?""",(self.sid,self.project)).fetchone()[0]

    def preview(self, db, book):
        self.item = active(db,self.sid)
        self.selected = self.selection(db)
        self.step = step_plan.read_in(db,self.sid)
        self.plan = db.execute('SELECT revision,status FROM agent_regression_plan WHERE session_id=?',
                               (self.sid,)).fetchone()
        item = self.item
        same = item and item['source']==self.run
        conflict = bool((item and not same) or (self.plan and not (same and item['status']=='assembled')))
        result = dict(source=self.run,revision=item['revision'] if same else 0,
                      status=item['status'] if same else 'preview',conflict=conflict,members=[],batch=[])
        result['token'] = digest([self.sid,self.project,self.epoch,self.selected,self.run,item,self.plan,self.step])
        if same and item['status']=='assembled':
            return result
        status = None if same and pending_batch(db,sid=self.sid) else progress(db,self.sid,item if same else None)
        if status is None:
            return dict(result,busy=True,reason='批次运行中或回执待核对，请稍后刷新。不会自动重算。')
        replacements,failed,result['history'] = status
        try:
            self.source = source = inputs.recover(self.plans,book,self.run)
        except DataError as error:
            return dict(result,reason=str(error) if error.code=='REBUILD_INCOMPLETE' else
                        '训练快照或成员引用无法核对，请重新选择来源。')
        except (ValueError, KeyError, IndexError, TypeError, OSError):
            return dict(result,reason='缺少完整可信的训练输入、划分或归档参数。请重新选择数据和方案。')
        if same and source['stamp'] != item['stamp']:
            return dict(result,reason='原方案证据已变化，请重新选择来源')
        result.update(schema=source['schema'],parameters={k:v for k,v in source['document'].items()
                      if k not in ('preprocess_run_ids','target_schema_id')})
        self.checked, self.alternatives = [], {}
        result['recipe_changes'] = {}
        for member in source['members']:
            cube = member['cube_id']
            view, checked = inputs.inspect_member(self.plans,book,source,member,replacements.get(cube),failed.get(cube))
            if same and not conflict and not checked:
                options = dict(inputs.alternatives(self.plans,book,source,member))
                view['choices'] = list(options)
                self.alternatives.update(options)
            result['members'].append(view)
            self.checked.append(checked)
            if checked and checked['parameters'] is not None:
                result['recipe_changes'][view['recipe_id']] = checked['parameters']
        if result['recipe_changes']:
            result['original_pipeline'] = source['pipeline']
        result['token'] = digest([result['token'],source,self.checked,result['members'],self.alternatives])
        if conflict:
            return result
        if not same:
            return dict(result,next='create')
        if None in self.checked:
            return dict(result,reason='请先补齐标注、目标或来源证据，再核对全部成员')
        compatible = len({c['scope']['pipeline'] for c in self.checked}) == 1
        if not compatible:
            result['reason'] = '各成员配方内容不一致。可以单独确认受影响的批次，组装前请统一有效步骤和参数。'
        self.group = []
        for view, check in zip(result['members'],self.checked):
            if view['state']=='reuse':
                continue
            key = (check['scope']['recipe'],check['retry'])
            if not self.group:
                self.group_key = key
            if key == self.group_key and len(self.group)<32:
                self.group.append(check['scope'])
                result['batch'].append(view['index'])
        if self.group:
            return dict(result,next='compute',retry=bool(self.group_key[1]))
        if not compatible:
            return result
        self.document = dict(source['document'],preprocess_run_ids=[v['run'] for v in result['members']])
        return dict(result,next='assemble')

    def admit(self, db):
        book = self.authorize(db)
        idle(db,self.sid)
        guard(active(db,self.sid)==self.item and step_plan.read_in(db,self.sid)==self.step
              and self.selection(db)==self.selected)
        action = self.body.action
        if action=='abandon':
            guard(self.item and self.item['source']==self.run and self.item['status']=='draft'
                  and not pending_batch(db,sid=self.sid) and progress(db,self.sid,self.item) is not None)
            return book
        if self.step:
            text = self.step['document']['steps'][self.step['step']]
            guard(not self.step['waiting'] and not re.search('禁止|不|暂停|暂缓|取消|勿|查看|仅|只|如果|能否|是否|[？?]',text)
                  and (re.fullmatch(r'(?:请)?(?:执行|开始|重新执行|重算|运行)(?:本次|受影响的?)?预处理[。！! ]*',text)
                       if action=='compute' else re.search('回归|重建|重训',text)),
                  '当前步骤未放行本次操作，请核对逐步计划')
        if action=='compute':
            step_plan.validate_tool_in(db,self.sid,'workspace.preprocess')
            guard(not pending_batch(db,project=self.project,members=[m['cube'] for m in self.group]),
                  '所选成员已有批次在执行或等待核对，请先查看原回执')
        guard(not db.execute('SELECT 1 FROM agent_regression_plan WHERE session_id=?',(self.sid,)).fetchone(),
              '会话已有回归方案，请保留原方案并另建会话')
        source = self.source
        schema = source['document']['target_schema_id']
        selected_index = None
        if action=='select_run':
            option = self.alternatives[str(self.body.run_id)]
            selected = option['replacement']
            guard(inputs.acknowledged(db,self.sid,selected))
            selected_index = selected['index']
            self.checked[selected_index] = option
        guard(inputs.source_stamp(db,self.run)[1]==source['stamp']
              and inputs.definition(book,schema)[0]==source['definition'])
        for member, checked in zip(source['members'],self.checked):
            if not checked:
                guard(action in ('create','select_run'))
                continue
            now = inputs.current(book,member,schema,checked['replacement'])
            guard(digest(now)==checked['evidence'])
            if action=='compute' and checked['scope'] in self.group:
                guard(not db.execute("""SELECT 1 FROM preprocess_run
                    WHERE cube_id=? AND status IN ('pending','running','cancel_requested')""",
                    (member['cube_id'],)).fetchone(),'成员已有运行中或等待取消的任务，请先核对原运行')
            if action=='assemble' or member['index']==selected_index:
                guard(inputs.registered_run(db,**now['inputs'],run_id=now['active'],
                                            fingerprint=checked['scope']['fingerprint']))
        return book

    def compute(self):
        runner = self.plans.runner
        drafts = runner.drafts
        version,parent = self.group_key
        members = [dict(cube_id=s['cube'],annotation_version_id=s['annotation'],recipe_version_id=version)
                   for s in self.group]
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            self.admit(db)
        draft = drafts.create(self.sid,version,detached=True)
        confirmation = drafts.confirm(self.sid,draft['draft_id'],draft['revision'],version,members,
                                      'regression_rebuild')['confirmation_id']
        submission = submissions.explicit_submission(owner=self.sid,source='regression_rebuild')

        def claim(db):
            from spectrumagent.review_sources import preprocess_current
            self.admit(db)
            row = db.execute("""SELECT pipeline_sha256,input_fingerprints FROM recipe_execution_confirmation
                WHERE confirmation_id=? AND owner_session_id=? AND accepted_submission_ref=?""",
                (confirmation,self.sid,submission.submission_ref)).fetchone()
            guard(row and row[0]==self.group[0]['pipeline']
                  and json.loads(row[1])=={s['cube']:s['fingerprint'] for s in self.group}
                  and all(preprocess_current(db,self.sid,confirmation,m) is True for m in members))
            self.advance(db,'draft',self.group,submission.submission_ref)
            Sources(db,self.project,owner=self.sid).record(ref('regression_recompute',submission.submission_ref),
                dict(revision=self.item['revision'],scope_sha256=digest(self.group)),
                [Use('copied_from',ref('regression_rebuild',self.item['id'])),
                 Use('reviewed_plan',ref('preprocess_review',confirmation))],private=True)

        with submissions.execution_context(submission):
            if parent:
                drafts.retry(runner,self.sid,confirmation,members,parent,on_admit=claim)
            else:
                drafts.execute(runner,self.sid,confirmation,members,on_admit=claim)

    def advance(self, db, status, scope=(), submission=None):
        item = self.item
        guard(db.execute("""UPDATE regression_rebuild SET status=?,revision=revision+1
              WHERE id=? AND owner=? AND revision=? AND status='draft'""",
              (status,item['id'],self.sid,item['revision'])).rowcount==1)
        self.record(db,item['id'],item['revision']+1,scope,submission)

    def change(self, db):
        book = self.admit(db)
        if self.body.action=='create':
            identifier = str(uuid4())
            db.execute("""INSERT INTO regression_rebuild(id,project,owner,source,source_stamp,revision,status,created_at)
                VALUES(?,?,?,?,?,1,'draft',?)""",
                (identifier,self.project,self.sid,self.run,self.source['stamp'],submissions.now()))
            book.record(ref('regression_rebuild',identifier),dict(source_stamp=self.source['stamp']),
                        [Use('copied_from',ref('training',self.run))],private=True)
            self.record(db,identifier,1,dict(members=self.source['members'],document=self.source['document']))
        elif self.body.action=='select_run':
            selected = self.alternatives[str(self.body.run_id)]['replacement']
            self.advance(db,'draft',selected)
        elif self.body.action=='assemble':
            mapping = [dict(index=m['index'],cube=m['cube_id'],role=m['role'],original=m['original'],run=run)
                       for m,run in zip(self.source['members'],self.document['preprocess_run_ids'],strict=True)]
            self.plans.install_rebuild(db,self.sid,self.document)
            self.advance(db,'assembled',mapping)
            db.execute('UPDATE regression_rebuild SET mapping=?,plan_revision=1 WHERE id=?',
                       (encode(mapping),self.item['id']))
        else:
            self.advance(db,'abandoned')

    def archive(self, db):
        from spectrumagent.experiments.service import read_json
        dialogue = self.store.rebuild_dialogue
        def resolve(connection):
            archive = self.run
            if self.body.kind=='experiment_task':
                row = connection.execute("""SELECT t.snapshot FROM experiment_task t JOIN agent_session s
                    ON s.id=t.session_id WHERE t.task_id=? AND s.project_id=?""",(self.run,self.project)).fetchone()
                guard(row)
                task = json.loads(row[0])
                guard(task['task_id']==self.run and task['status']=='succeeded' and task.get('experiment_id'))
                archive = task['experiment_id']
            projects.require(connection,'experiment',archive)
            return archive

        archive = resolve(db)
        guard(not step_plan.read_in(db,self.sid),'请在没有逐步计划的全局会话建立归档副本')
        idle(db,self.sid)
        db.commit()
        service = dialogue.service
        config = read_json(service.artifact(archive,'config.json'))
        from spectrumagent.experiments.inputs import check_sources
        try:
            check_sources(read_json(service.artifact(archive,'sources.json')))
        except (OSError,KeyError,ValueError,TypeError,DataError):
            raise DataError('SOURCE_CHANGED','归档输入已变化或缺失，请重新选择当前工作台数据或 ROI') from None
        result = service.get(archive)
        guard(result.get('experiment_id')==archive and result.get('status')=='succeeded'
              and result.get('config')==config,'归档无法核对，请重新选择输入')

        def claim(connection, record):
            book = self.authorize(connection)
            idle(connection,self.sid)
            guard(resolve(connection)==archive and not step_plan.read_in(connection,self.sid))
            self.record(connection,self.request,record['revision'],dict(experiment=archive,config=digest(config)))
            book.record(ref('experiment_copy',self.request),dict(revision=record['revision'],config=digest(config)),
                        [Use('copied_from',ref('experiment',archive))],private=True)

        try:
            dialogue.resume_training(self.sid,archive_id=archive,on_copy=claim,archive_config=config)
        except DataError:
            self.authorize(db)
            if receipt := self.receipt(db):
                return receipt
            raise
        self.authorize(db)
        return self.receipt(db)

    def handle(self):
        with projects.activity(self.database,self.project):
            with connect_database(self.database) as db:
                db.execute('BEGIN')
                book = self.authorize(db)
                if receipt := self.receipt(db):
                    return receipt
                if self.body.action=='resume_archive':
                    guard(self.body.kind in ('experiment','experiment_task'))
                    return self.archive(db)
                guard(self.body.kind=='legacy_model')
                projects.require(db,'training',self.run)
                preview = self.preview(db,book)
            self.store.require_active(self.sid,self.epoch)
            if self.body.action=='preview':
                return preview
            guard(self.body.token==preview['token'] and self.body.revision==preview['revision']
                  and (self.body.action==preview.get('next') or self.body.action=='abandon'
                       or self.body.action=='select_run' and str(self.body.run_id) in getattr(self,'alternatives',{})))
            try:
                if self.body.action=='compute':
                    self.compute()
                else:
                    with connect_database(self.database) as db:
                        db.execute('BEGIN IMMEDIATE')
                        self.change(db)
            except DataError:
                with connect_database(self.database) as db:
                    self.authorize(db)
                    if receipt := self.receipt(db):
                        return receipt
                raise
            with connect_database(self.database) as db:
                self.authorize(db)
                return self.receipt(db)
