"""Request-local observation plan. Only individually admitted reads reach a handler."""
from dataclasses import replace
import json

from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from . import observations as obs, route_trace
from .effects import decide_group
from .experiment_receipts import observation_reply
from .tool_policy import ENABLE_KIT, TRIAL_READS, validated_arguments

LABELS = {obs.DRAFT:'训练草稿', obs.WORKSPACE:'工作台', obs.TASKS:'任务', obs.ANNOTATION:'标注',
          obs.INFERENCE:'推理', obs.SUMMARY:'会话'}
# Only catalogue reads with no input binding or draft effects can share an observation batch.
CATALOG_READS = {'datasets.list': '数据集清单', 'experiments.tables_list': '光谱表清单',
                 'experiments.history_list': '实验清单', 'preprocess.operators': '预处理算子',
                 ENABLE_KIT: '工具目录'}
LABELS.update(CATALOG_READS)
# These tools have no selection, mutation or execution effect. Keep their
# observations provisional until the model chooses a concrete operation.
DISCOVERY_READS = frozenset(CATALOG_READS) | {'datasets.describe'}
# Standalone operations that can follow a verified read. Keep cancellation,
# submission and approval out of this path. Normal preflight still applies.
FOLLOW_UP = frozenset({
    'experiments.inspect', 'experiments.inference_inspect', 'experiments.inference_update',
    'experiments.sampling_draft', 'experiments.data_profile',
    'experiments.workspace_training_prepare', 'experiments.csv_training_prepare',
    'experiments.paired_training_prepare', 'experiments.pairing_preview',
    'experiments.group_split_preview', 'automatic.plan', 'annotation.guide',
    'labels.plan', 'mapping.plan',
}) | TRIAL_READS
FOLLOW = ('已核实项无需重查。按原目标补充必要查询，纠正缺参。未执行同批其他操作。'
          '原请求明确要求预览、建稿或修改时，可根据回执单独提出对应操作。没有现成草稿不妨碍新建。查询不授权执行。')


def tool_progress(call):
    name, args = call['name'], call['arguments']
    event = dict(phase='tool', tool=name)
    if name == 'experiments.tables_list' and args.get('model_id'):
        event['activity'] = 'compatibility'
    if name == 'experiments.pairing_preview' and args.get('verify_preview_id'):
        event['activity'] = 'center_replay'
    return event


def _task_query(machine, args, previous):
    """Resolve model filters against the displayed receipt, never a freshly sorted ordinal."""
    domain = args.get('domain', 'any')
    domain = '' if domain == 'any' else domain
    basis = args.get('basis', 'active')
    if args.get('ordinal') is not None:
        basis = 'ordinal'
    elif args.get('revision') is not None:
        basis = 'revision'
    elif basis == 'active' and domain:
        basis = 'adoption' if domain == 'adoption' else 'domain'
    follow = basis in ('prior', 'ordinal') or basis in ('earlier', 'original', 'retry') and previous
    prior = previous if follow else {}
    if follow:
        if not prior.get('task_window') or prior.get('expired') or prior.get('ambiguous'):
            obs.deny('target')
        if basis == 'ordinal':
            if not prior.get('choices'):
                obs.deny('target')
            from .task_query import competing_choice
            if not domain and competing_choice(machine.tools):
                obs.deny('target')
        elif basis == 'prior':
            if args.get('page', 1) > prior.get('pages', 1):
                obs.deny('target')
        elif prior.get('choices') or domain and prior.get('query_domain') != domain:
            obs.deny('target')
    return obs.Inquiry('model', 'task', domain, tool=obs.TASKS, previous=prior, basis=basis,
                       detail=args.get('detail', 'progress' if prior.get('control_offer') else prior.get('detail', 'progress')),
                       page=args.get('page', 1), ordinal=args.get('ordinal'), revision=args.get('revision'),
                       source_hint=args.get('source') or '', letter=args.get('letter') or '')


def bind(machine, name, args, content, primary, facts, names, previous=None):
    """Keep pinned selectors even if the provider changes its choice of task reader."""
    if name in CATALOG_READS and not primary:
        return obs.Inquiry('model', 'workspace', tool=name, params=args)
    if not obs.allowed(name, args):
        obs.deny('arguments')
    if name == obs.WORKSPACE or name == obs.DRAFT or name == obs.INFERENCE and args.get('query','draft') == 'draft':
        topic = {obs.WORKSPACE:'workspace', obs.DRAFT:'draft', obs.INFERENCE:'inference_draft'}[name]
        q = obs.Inquiry('model', topic, tool=name, params=args)
    elif primary and name == primary.required_tool and not (
            name == obs.SUMMARY and primary.tool and primary.topic == 'task'):
        q = primary
        if name == obs.TASKS and args.keys() - {'domain', 'detail'}:
            obs.deny('target')  # A local or restored selection is already bound.
        if name == obs.TASKS and not (q.previous or q.ordinal or q.revision or q.basis not in ('domain','active')):
            domain = args.get('domain','any')
            if domain not in ('any',q.domain) or args.get('detail','progress') not in ('progress',q.detail):
                q = replace(q, domain=q.domain if domain=='any' else domain, detail=args.get('detail',q.detail),
                            target='', records=(), options=(), selector='', note='')
        if name == obs.ANNOTATION and not (q.previous or q.params) and (
                args.get('topic') != q.topic or args.get('page',1)!=q.page):
            q = None
    elif name == obs.SUMMARY:
        q = obs.Inquiry('model','session')
    else:
        q = None
    if q is None:
        if name == obs.TASKS:
            q = _task_query(machine, args, previous or {})
        elif name == obs.INFERENCE:
            q = obs.Inquiry('model',args['query'])
        else:
            topic = args['topic']
            prior = {}
            if args.get('follow_up'):
                if not previous or previous.get('topic') != topic or previous.get('expired'):
                    obs.deny('target')
                prior = previous
                if args.get('page', 1) > prior.get('pages', 1):
                    obs.deny('target')
                for key in ('category', 'show', 'grouping'):
                    if key in prior['arguments']:
                        args.setdefault(key, prior['arguments'][key])
            if (args.get('category') and args['category'] not in content
                    and args['category'] != prior.get('arguments', {}).get('category')):
                obs.deny('target')
            q = obs.Inquiry('model', topic, params={k:v for k,v in args.items() if k!='topic'},
                            previous=prior, page=args.get('page',1), tool=name if topic in obs.AUTOMATIC else '')
        if primary and (primary.previous or primary.revision or primary.ordinal or
                        primary.basis in ('original','retry','request','earlier','history')) and (
                name == obs.TASKS or name == obs.INFERENCE or q.topic in obs.AUTOMATIC):
            obs.deny('target')
    if not q.target:
        q = obs.resolve(machine,q,facts,names)
    if q.blocked:
        obs.deny('target')
    q.validate(name,args,content)
    if name == obs.INFERENCE and args.get('export_card') is True:
        q = replace(q, params={'export_card': True})
    return q


def version(machine, q, facts):
    w = facts.workflow
    if q.tool in CATALOG_READS:
        # Catalogue membership may change independently of the active draft.
        return getattr(machine.tools, 'request_id', None)
    if q.topic == 'workspace':
        from .task_index import session_reading
        with session_reading(machine.tools) as (db,project):
            return db.execute("""SELECT d.id,a.revision,c.annotation_version_id,c.document_sha256,o.cube_id,
                (SELECT id FROM preprocess_run WHERE cube_id=d.id AND status='succeeded'
                 ORDER BY created_at DESC,rowid DESC LIMIT 1)
                FROM dataset_registry d LEFT JOIN annotation_draft a ON a.cube_id=d.id
                LEFT JOIN annotation_confirmation_state c ON c.cube_id=d.id
                LEFT JOIN annotation_review_open o ON o.cube_id=d.id
                WHERE d.project_id=? ORDER BY d.id""",(project,)).fetchall()
    if q.records:
        return [repr(r.fact) for r in q.records]
    if q.topic in ('references','rounds') or q.topic=='draft' and q.params.get('query'):
        # External evidence and expiring candidate references must be revalidated after a disconnect.
        return [q.target, machine.tools.request_id]
    return [w.training_revision, repr(w.training), repr(w.inference), repr(w.training_task),
            repr(w.inference_task), repr(w.preview), repr(facts.plan), repr(facts.annotation)]


class ReadPlan:
    def __init__(self, machine):
        self.machine = machine
        self.cache = {}
        self.diagnostics = {}
        self.answers = {}
        self.issues = {}
        self.argument_errors = set()
        self.stalls = 0
        self.primary_done = False
        self.local = False
        self.prediction_read = None
        self.split = set()
        self.previous = {}
        self.target_changed = False

    def prior_summary(self):
        # This is the only part of the prior local selection sent to the model.
        return {k: v for k, v in self.previous.items()
                if k in ('topic', 'query_domain', 'detail', 'page', 'pages', 'choices', 'expired', 'ambiguous')
                and type(v) in (str, int, bool)}

    def prepare(self, calls, offer, facts, primary, content, single):
        batch, bindings = [], {}
        for raw in calls:
            name = raw.name
            if name not in obs.READS and not (
                    not primary and not offer.observation and name in CATALOG_READS and name in offer.names):
                self.split.add(name)
                route_trace.observation('split', reason='mixed')
                continue
            args = {}
            try:
                if name not in offer.names:
                    obs.deny('scope')
                args = validated_arguments(self.machine.tools, name, raw.arguments_json)
                if name == ENABLE_KIT:
                    # Expand only against the original offer. Sibling calls
                    # cannot acquire capabilities from this same batch.
                    _, group = offer.expansion(args)
                    if group:
                        args['group'] = group
                if name == 'preprocess.operators' and single:
                    single.prepare(name, args, content, offer)
                if name == obs.DRAFT and args.get('query') and single:
                    from .experiment_arguments import validate_arguments
                    validate_arguments(single.context, name, args, content)
                names = {t['function']['name'] for t in self.machine.tools.snapshot()}
                q = bind(self.machine, name, args, content, primary, facts, names, self.previous)
                call = dict(name=name,arguments=args,id=raw.id)
                decide_group(self.machine.tools,[call],experiment=True)
                bindings[raw.id] = q
            except (DataError, ValueError) as error:
                code = getattr(error, 'code', 'TOOL_ARGS_INVALID')
                if isinstance(error, DataError):
                    from .argument_debug import record_rejection
                    record_rejection(raw, error)
                    self.diagnostics[raw.id] = safe_error(error)
                if isinstance(error, DataError) and error.payload.detail == obs.CHANGED:
                    self.target_changed = True
                # Never put unvalidated input into model history or executable plans.
                call = dict(name=name,arguments={},id=raw.id)
                bindings[raw.id] = code
            batch.append(call)
        return batch, bindings

    def restore(self,offer,facts,primary,content,single):
        """Revalidate the original read list. Only use receipts with the same target and version."""
        from hashlib import sha256
        from types import SimpleNamespace
        from .task_index import reading
        from .open_access import MAX_WORKFLOW_BATCHES, MAX_WORKFLOW_STEPS, MAX_TOOL_CALLS
        tools = self.machine.tools
        with reading(tools) as (db,_):
            rows = db.execute("""SELECT r.id,r.calls_json,p.bindings_json FROM agent_request_read p
                JOIN agent_round r ON r.id=p.round_id AND r.session_id=p.session_id
                WHERE p.session_id=? AND p.request_id=? ORDER BY r.seq LIMIT ?""",
                (tools.session_id,tools.recovery_root,MAX_WORKFLOW_BATCHES)).fetchall()
        remaining = MAX_WORKFLOW_STEPS
        for rid,raw,snapshot in rows:
            saved = json.loads(snapshot)
            calls = [SimpleNamespace(id=c['id'],name=c['name'],arguments_json=json.dumps(c['arguments']))
                     for c in json.loads(raw) if c['name'] in obs.READS and c['id'] in saved]
            if not calls or len(calls)>min(remaining,MAX_TOOL_CALLS):
                continue
            remaining -= len(calls)
            batch,bindings = self.prepare(calls,offer,facts,primary,content,single)
            steps = {s['tool_call_id']:s for s in self.machine.store.steps(tools.session_id,rid)}
            for call in batch:
                cid = call['id']
                q = bindings[cid]
                if isinstance(q,str):
                    continue
                target,key = saved[cid]
                if target!=q.target:
                    bindings[cid]='SESSION_REFERENCE_INVALID'
                    continue
                step = steps.get(cid)
                if (step and step['status']=='ok' and step['tool']==call['name']
                        and json.loads(step['arguments_json'])==call['arguments']
                        and sha256(step['result_summary'].encode()).hexdigest()==step['result_digest']):
                    result = json.loads(step['result_summary'])
                    if result.get('query_request'):
                        result['query_request'] = tools.request_id
                    # Running tasks must be refreshed once for each new request.
                    if not q.records:
                        self.cache[key] = result
            yield batch, bindings

    def run(self, row, calls, bindings, primary, execute, facts, *, on_expand=None):
        machine = self.machine
        before = len(self.cache)
        self.prediction_read = None  # Only a receipt for this batch may close the question.
        failed = set()
        for call in calls:
            name, args, cid = call['name'], call['arguments'], call['id']
            q = bindings[cid]
            if getattr(machine,'control',None):
                machine.control.check()
            if isinstance(q,str):
                failed.add(name)
                if q == 'TOOL_ARGS_INVALID':
                    self.argument_errors.add(name)
                diagnostic = self.diagnostics.pop(cid, None) or safe_error(DataError(q, q))
                step = machine.store.add_step(row,name,{},'rejected',diagnostic,0,tool_call_id=cid)
                route_trace.observation('denied',tool=name,reason='arguments' if q=='TOOL_ARGS_INVALID' else 'target')
                self.issues[name] = LABELS[name] + '：' + diagnostic['reason']
                yield machine._step_event(step)
                continue
            try:
                q = obs.verify(machine,q)
                key = obs.digest([name,args,q.target,q.topic,q.detail,version(machine,q,facts)])
            except (DataError,ValueError,KeyError):
                failed.add(name)
                self.target_changed = True
                self.issues[name] = LABELS[name]+'的来源或范围已变化，请重新核对。'
                step = machine.store.add_step(row,name,args,'error',{'error':'SESSION_REFERENCE_INVALID'},0,tool_call_id=cid)
                yield machine._step_event(step)
                continue
            if key in self.cache:
                step = machine.store.add_step(row,name,args,'ok',self.cache[key],0,tool_call_id=cid)
                route_trace.observation('reused',tool=name,topic=q.topic)
                error = None
            else:
                yield 'progress', tool_progress(call)
                step,error = execute(call, query=q)
            if error:
                failed.add(name)
                self.issues[name] = LABELS[name] + '：' + safe_error(error)['reason']
                route_trace.observation('error',tool=name,reason='execution')
            else:
                result = json.loads(step['result_summary'])
                self.cache[key] = result
                if name == ENABLE_KIT and on_expand:
                    on_expand((args['kit'], args.get('group')))
                self.record(name, result, q, corrected=name not in failed)
                self.primary_done |= q == primary
            yield machine._step_event(step)
        self.stalls = self.stalls+1 if len(self.cache)==before else 0

    def record(self,name,result,q,*,corrected=True):
        if name in CATALOG_READS:
            text, outcome, conclusion = LABELS[name] + '已核对。', 'succeeded', 'observed'
        else:
            text,outcome,conclusion = observation_reply(name,result)
        if (name in (obs.INFERENCE, obs.TASKS) and result.get('query_domain') == 'inference'
                and result.get('result_verified') and result.get('local_answer') and conclusion == 'succeeded'):
            self.prediction_read = (text, outcome, conclusion)
        self.local |= bool(q.tool and q.topic not in ('workspace','draft','inference_draft','session'))
        self.answers[(name,q.topic,q.target,obs.digest(q.params),q.detail)] = (text,outcome)
        if corrected:
            self.issues.pop(name,None)
            self.argument_errors.discard(name)
        route_trace.observation('executed',tool=name,topic=q.topic,conclusion=conclusion)

    def final(self, note=''):
        lines = list(dict.fromkeys(text for text,_ in self.answers.values() if text))
        if self.issues:
            lines.extend(self.issues.values())
        if note:
            lines.append(note)
        if not lines:
            lines.append('还没有取得可核实的结果，请说明要查看的对象。')
        needs = note or self.issues or not self.answers or any(o=='needs_input' for _,o in self.answers.values())
        status = 'needs_input' if needs else 'observed'
        return '\n'.join(lines), status, status
