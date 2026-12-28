"""Single original attempt, with independent checks at the actual mutation boundary."""
import json

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.execution_owner import EXECUTOR, may_be_active
from .observations import digest
from .task_index import reading


def require(value):
    if not value:
        raise ValueError('task binding changed')


def check_input(db, tools, text, ui_action=None):
    from spectrumagent.experiments.admission import desktop
    sid, request = tools.session_id, tools.request_id
    tools.control.check()
    tools.service.require_active(sid,tools.annotation_epoch)
    project = projects.current(db)
    projects.require(db,'session',sid)
    require(project==desktop(db) and tools.service._scope_in(db,sid)==tools.binding)
    event = db.execute("""SELECT json_extract(e.payload_json,'$.content'),r.payload_hash FROM agent_session_event e
        JOIN agent_session_request r USING(session_id,request_id)
        JOIN agent_session s ON s.id=r.session_id
        WHERE r.session_id=? AND r.request_id=? AND r.status='running' AND r.input_kind=?
          AND s.project_id=? AND r.boot_id=? AND e.origin='live' AND e.kind='user' AND e.source_key=?
          AND NOT EXISTS(SELECT 1 FROM agent_session_archive WHERE session_id=r.session_id)""",
        (sid,request,'ui_action' if ui_action else 'content',project,tools.service.boot_id,request+':input')).fetchone()
    require(event and event[0]==text and tools.control.request_id==request)
    if ui_action:
        from .sessions import digest as payload_digest
        require(event[1] == payload_digest({'ui_action': ui_action}))
    else:
        require(text == tools.annotation_original)


class Control:
    def __init__(self, tools, text, action, item, scope, ui_action=None):
        self.tools, self.text, self.action = tools,text,action
        self.item, self.scope, self.sid = item,scope,tools.session_id
        self.fact, self.ref = item.fact,item.fact.reference
        self.service = tools.service
        self.ui_action = ui_action
        self.signaled = False

    def check(self, db):
        check_input(db,self.tools,self.text,self.ui_action)
        from .task_index import inventory
        names = {t['function']['name'] for t in self.tools.snapshot()}
        # Re-evaluate the scope hash, not the current display order.
        scope, rows = inventory(self.tools,names,self.fact.domain)
        require(scope==self.scope and any(r.key==self.item.key for r in rows))

    def record(self,phase):
        from .state import _now
        with connect_database(self.service.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if phase=='accepted':
                self.check(db)
            else:
                require(db.execute("""SELECT 1 FROM agent_task_control WHERE session_id=? AND request_id=?
                    AND project_id=? AND target_key=? AND phase='accepted'""",
                    (self.sid,self.tools.request_id,projects.current(db),self.item.key)).fetchone())
            db.execute("""INSERT INTO agent_task_control
                (session_id,request_id,project_id,action,target_key,domain,scope_hash,phase,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",(self.sid,self.tools.request_id,projects.current(db),self.action,
                self.item.key,self.fact.domain,self.scope,phase,_now()))

    def numerical(self,db,state):
        self.check(db)
        require(state.get('started_at')==self.item.start and state['status'] in ('queued','running'))
        if self.item.kind=='inference':
            require(state['run_id']==self.ref and state['owner_session_id']==self.sid)
            require(db.execute("""SELECT 1 FROM experiment_inference_task
                WHERE session_id=? AND run_id=? AND revision IS ? AND executor=? AND started_at=?
                AND model_id=? AND project_id=? AND status IN ('queued','running')""",
                (self.sid,self.ref,self.fact.revision,EXECUTOR,self.item.start,state['model_id'],projects.current(db))).fetchone())
        else:
            require(state['revision']==self.fact.revision and state['session_id']==self.sid
                    and state.get('task_id',state.get('study_id'))==self.ref)

    def classification(self,job):
        with reading(self.tools) as (db,_):
            self.check(db)
            saved = db.execute('SELECT boot_id,snapshot FROM training_job WHERE id=? AND owner=?',
                               (self.ref,self.sid)).fetchone()
            state = job['receipt']
            require(saved and job['owner']==self.sid and state['job_id']==self.ref
                    and saved[0]==state['engine_boot_id']==self.service.registry._training_jobs.boot_id
                    and state['cancelable'] and not job['cancel'].is_set())
            old = json.loads(saved[1])
            require(old['snapshot_version']<=state['snapshot_version'] and old['status'] in ('queued','running')
                    and old['cancelable'] and not old['cancel_requested'] and old['job_id']==self.ref
                    and old.get('retry_of')==state.get('retry_of') and old['cube_ids']==state['cube_ids'])

    def batch(self,task):
        with reading(self.tools) as (db,_):
            self.check(db)
            grant = self.tools._task_grant({'task_id':self.ref,'action':'get'})
            require(task['grant'] is grant and self.tools.tasks._authorized(grant)
                    and task['authorization_id']==grant['authorization_id']
                    and task['task_id']==self.ref and grant['boot_id']==self.service.boot_id)

    def annotation(self,machine):
        from . import automatic_dialogue as auto
        from .annotation_dialogue import Turn
        from .annotation_observation import _baseline, _members
        turn = Turn(machine,self.text.strip(),control_only=True)
        turn.ui_action = self.ui_action
        turn.require_user()
        progress = auto.progress(self.service,self.sid)
        require(progress and progress['job_ref']==self.ref)
        token = (self.ref,progress['control_ref'])
        job = auto.owned_job(turn)
        require(job['job_ref']==self.ref and job.get('retry_of')==self.item.parent)
        def guard():
            turn.check()
            require(turn.state.control==token)
            with reading(self.tools) as (db,_):
                self.check(db)
                _,hashes = _members(self.tools,db)
                for m in job['items']:
                    turn.check()
                    require(_baseline(self.tools,m['cube_id'],hashes)==m['source_stamp'])
        receipt = self.service.preparation.cancel(None,self.ref,owner=self.sid,guard=guard)
        self.signaled = receipt.get('status')=='canceling'

    def operation(self,db):
        return db.execute("""SELECT submission_ref,status,executor_id,kind FROM business_operation
            WHERE operation_id=? AND owner_session_id=?""",(self.ref,self.sid)).fetchone()

    def stage(self,db):
        from .operation_observation import _stage
        from spectrumagent.tasks import Caller
        channel,_,signature = _stage(db,self.tools,projects.current(db),self.ref)
        caller = Caller(project_id=projects.current(db),session_id=self.sid,
                        principal='authenticated-desktop-user',channel=channel)
        protocol = self.service.csv_draft_protocol
        row = protocol._record(db,caller,self.ref,writing=True)
        require(row['intent_sha256']==signature)
        document = json.loads(row['document_json'])
        require(protocol._authorize(db,caller,row['execution_ref'],document['intent'])==document['authorization'])
        return protocol,caller,row

    def prediction(self):
        with reading(self.tools) as (db,_):
            protocol,caller,row = self.stage(db)
            require(caller.channel=='native-prediction')
        def guard(db,current):
            self.check(db)
            require(current['operation_id']==self.ref and current['intent_sha256']==row['intent_sha256']
                    and current['executor_id']==row['executor_id'] and current['status']=='running')
        protocol.prediction.cancel(caller,row['execution_ref'],guard=guard)
        with reading(self.tools) as (db,_):
            self.signaled = bool(db.execute("""SELECT 1 FROM business_operation_event
                WHERE operation_id=? AND stage='prediction_cancel_requested'""",(self.ref,)).fetchone())

    def stop(self,machine):
        dialogue = self.tools.experiment_dialogue
        kind = self.item.kind
        if kind=='training':
            manager = dialogue.tasks
            with manager.lock:
                manager.cancel(self.sid,self.ref,guard=self.numerical)
                self.signaled = manager.rows[self.ref]['cancel'].is_set()
        elif kind=='classification':
            jobs = self.service.registry._training_jobs
            with jobs.lock:
                jobs.cancel(self.ref,owner=self.sid,guard=self.classification)
                self.signaled = jobs.jobs[self.ref]['cancel'].is_set()
        elif kind=='study':
            manager = dialogue.study
            with manager.lock:
                manager.cancel(self.sid,self.ref,guard=self.numerical)
                self.signaled = manager.active[self.ref][1].is_set()
        elif kind=='inference':
            manager = dialogue.inference.service
            with reading(self.tools) as (db,project):
                model = db.execute("""SELECT model_id FROM experiment_inference_task WHERE session_id=?
                    AND project_id=? AND run_id=?""",(self.sid,project,self.ref)).fetchone()[0]
            with manager.lock:
                manager.cancel(self.sid,model,self.ref,guard=self.numerical)
                self.signaled = manager.active[(model,self.ref)][1].is_set()
        elif kind=='batch':
            receipt = self.tools.tasks.cancel(self.sid,self.ref,guard=self.batch)
            self.signaled = receipt['cancel_requested']
        elif kind=='annotation':
            self.annotation(machine)
        elif kind=='prediction':
            self.prediction()
        else:
            raise ValueError()

    def reconciliation(self,db):
        """Bind the approved executor and fixed evidence. Progress alone is not identity."""
        from .operation_observation import _action
        submission,status,executor,kind = self.operation(db)
        require(status in ('running','needs_reconciliation') and executor and not may_be_active(executor))
        if self.item.kind=='operator':
            manager = self.service.operator_actions
            row = _action(db,self.tools,self.ref,submission)
            require(row['executor']==executor and manager._linked(db,row))
            require(db.execute("""SELECT 1 FROM operator_action_event WHERE action_id=? AND stage='dispatched'
                AND json_extract(detail_json,'$.executor')=? AND json_extract(detail_json,'$.task_id')=?""",
                (submission,executor,self.ref)).fetchone())
            proof = row['intent_sha256']
        else:
            require(kind.startswith('stage.'))
            protocol,caller,row = self.stage(db)
            protocol._fixed(row)
            require(db.execute("""SELECT 1 FROM business_operation_event WHERE operation_id=?
                AND stage='execution_started' AND json_extract(detail_json,'$.executor')=?""",
                (self.ref,executor)).fetchone())
            proof = row['intent_sha256']
        return digest([self.scope,self.item.key,executor,proof,status])

    def reconcile(self,approved):
        with reading(self.tools) as (db,_):
            require(self.reconciliation(db)==approved)
            submission,status,executor,kind = self.operation(db)
            if self.item.kind!='operator':
                protocol,caller,row = self.stage(db)
        def guard(db,current):
            self.check(db)
            require(current['operation_id']==self.ref and current['session_id']==self.sid
                    and current['project_id']==projects.current(db)
                    and current['status'] in (status,'needs_reconciliation')
                    and current.get('executor',current.get('executor_id'))==executor and not may_be_active(executor))
            if self.item.kind=='operator':
                require(current['action_id']==submission and self.service.operator_actions._linked(db,current))
            else:
                require(current['intent_sha256']==row['intent_sha256'])
                self.stage(db)
        if self.item.kind=='operator':
            self.service.operator_actions.reconcile(submission,interrupted=True,guard=guard)
        else:
            protocol.reconcile(caller,self.ref,guard=guard)
