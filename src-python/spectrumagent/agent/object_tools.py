"""Request-local tool offer. The model can name only aliases admitted on this lease."""
import json
from time import perf_counter_ns
import re
from typing import Literal

from pydantic import Field
from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.experiments import admission, source_use, workspace_evidence
from . import goals, model_facts, model_views, step_plan
from .llm import validate_tool_response, _json, _Replay
from .object_catalog import check_bound_inputs, source_stamp, ID, MENTION, public_refs, reject, resolve, saved
from .tools import ToolInput, ToolRegistry


class Inspect(ToolInput):
    alias: str = Field(max_length=32)


class Counts(Inspect):
    scope: Literal['ties','all','region']
    region: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0, le=1000000)


class Prepare(ToolInput):
    model: str = Field(max_length=32)
    images: list[str] = Field(min_length=1, max_length=32)


class BoundObjects:
    def __init__(self, machine, content, refs):
        self.machine = machine
        self.sid = machine.session_id
        self.db = machine.store.database
        self.project = machine.tools.project
        self.dialogue = machine.tools.experiment_dialogue
        self.control = machine.control
        self.content, self.refs = content, refs
        self.submitted = False
        with connect_database(self.db) as db:
            db.execute('BEGIN')
            self.lease = admission.Submission.capture(db, self.sid, 'inference', draft=True)
            self.rows = self.current(db)
            self.before = self.dialogue.inference.read(self.sid, db)
        self.objects = {row['alias']:row for row in self.rows}
        self.models = [k for k,v in self.objects.items() if v['kind']=='model']
        self.images = [k for k,v in self.objects.items() if v['kind'] in ('image','group') and not v.get('frozen')]

    def current(self, db):
        self.lease.check_session(db)
        self.machine.tools.service.require_active(self.sid)
        self.machine.tools._check_in(db,'objects.inspect',{})
        if saved(db, self.sid, self.control.request_id) != self.refs:
            reject()
        return resolve(db, self.sid, self.project, self.content, self.refs)

    def recheck(self):
        self.control.check_goal()
        with connect_database(self.db) as db:
            db.execute('BEGIN')
            self.current(db)

    def registry(self):
        registrations = []
        registrations.append(('objects.inspect', Inspect, '按本条消息的别名核对已保存事实。别名不带 @。', self.inspect))
        if any(r['kind']=='vote' for r in self.rows):
            registrations.append(('objects.votes', Counts, '只读投票计数。ties 查平票，region 按编号，all 分页。每页 12 条。', self.counts))
        if len(self.models)==1 and self.images and not self.machine.tools.work and not self.lease.record:
            registrations.append(('objects.inference_draft', Prepare,
                '仅在明确要求建推理方案时调用。model 和 images 必须为本条引用的唯一模型与全部影像别名，按出现顺序。不执行推理。',
                self.prepare))
        return ToolRegistry.references(registrations)

    def target(self, alias, kind=None):
        self.recheck()
        row = self.objects.get(alias)
        if not row or kind and row['kind'] != kind:
            reject()
        return row

    def inspect(self, args):
        row = self.target(args.alias)
        kind = row['kind']
        facts = dict(alias=args.alias, kind=kind)
        if row.get('revision') is not None:
            facts['revision'] = row['revision']
        if kind=='training':
            from .experiment_context import draft_metadata
            from .experiment_receipts import saved_configuration
            record = self.dialogue._read(self.sid)
            if not record or record['revision'] != row['revision']:
                reject()
            draft = draft_metadata(self.dialogue, self.sid, compact=True)
            public = model_views.project(draft, model_facts.draft)
            keys = ('revision','active','ready','validation_issues','missing','model','preprocessing',
                    'test_usage','excluded_ranges_nm','wavelength_range_nm','task_type')
            facts['configuration'] = _json({k:public[k] for k in keys if k in public})
            facts.update(model_views.project(saved_configuration(record), model_views.configuration))
        elif kind=='model':
            record = self.dialogue.service.get(row['id'])
            if record['model_sha256'] != row['fingerprint'] or record['status']!='succeeded':
                reject()
            facts['configuration'] = _json(model_views.project(record['config'], model_views.origin_config))
        elif kind=='inference':
            from spectrumagent.experiments.inference_report import result_digest
            service = self.dialogue.inference.service
            result = service._saved_result(service.folder(row['parent'],row['id']),row['parent'],row['id'])
            if result_digest(result) != row['fingerprint']:
                reject()
            facts.update(files=len(result['files']), has_truth=bool(result.get('metrics')))
            if result.get('kind')=='envi' and result.get('task_type')=='classification':
                for key in ('total','classified'):
                    facts[key] = sum(int(item[key]) for item in result['files'])
        elif kind=='group':
            facts['images'] = len(row['members'])
        else:
            facts['metadata_only'] = True
        self.recheck()
        return facts

    def counts(self, args):
        from spectrumagent.experiments.vote_archive import RegionVotes
        row = self.target(args.alias, 'vote')
        if (args.scope=='region') != (args.region is not None):
            reject()
        result = RegionVotes(self.dialogue.inference.service).counts(self.sid, row['model'], row['parent'],
            row['index'], row['id'], ties=args.scope=='ties', region=args.region, offset=args.offset)
        self.recheck()
        return dict(alias=args.alias, scope=args.scope, total=result['total'], offset=args.offset,
                    counts_json=_json(result['items']))

    def verify(self, db):
        self.current(db)
        if (self.machine.tools.work or self.lease.record or step_plan.read_in(db,self.sid)
                or self.dialogue.inference.read(self.sid,db) != self.before
                or db.execute('SELECT 1 FROM experiment_confirmation WHERE session_id=?',(self.sid,)).fetchone()
                or db.execute("""SELECT 1 FROM agent_round WHERE session_id=?
                    AND status IN ('human_check','plan_check')""", (self.sid,)).fetchone()
                or db.execute("""SELECT 1 FROM experiment_inference_task WHERE session_id=?
                    AND status IN ('queued','running')""",(self.sid,)).fetchone()):
            reject()
        workspace_evidence.check_profile_holdouts(db, self.cubes)
        graph = source_use.Graph(db, self.sources)
        for source in self.sources:
            graph.protect(source)
            if graph.group(source) & graph.sealed:
                reject()

    def record(self, db, revision):
        infer = self.dialogue.inference
        row = infer.read(self.sid,db)
        if row['revision']!=revision:
            reject()
        if check_bound_inputs(db,self.sid,row,infer.registry,self.fingerprint):
            previous = db.execute('SELECT inputs FROM agent_inference_binding WHERE session_id=? AND revision=?',
                                  (self.sid,revision)).fetchone()
            if json.loads(previous[0])!=self.cubes:
                reject()
            return
        db.execute('INSERT INTO agent_inference_binding VALUES (?,?,?,?,?,?)',
            (self.sid,revision,self.control.request_id,self.model,self.fingerprint,_json(self.cubes)))

        db.execute('UPDATE inference_draft SET reference_stamp=? WHERE session_id=? AND revision=?',
                   (self.stamp,self.sid,revision))
        check_bound_inputs(db,self.sid,row,infer.registry,self.fingerprint)

    def prepare(self, args):
        if self.submitted or [args.model]!=self.models or args.images!=self.images:
            reject()
        model = self.target(args.model, 'model')
        self.model, self.fingerprint = model['id'], model['fingerprint']
        self.cubes = [cube for alias in args.images for row in [self.objects[alias]]
                      for cube in row.get('members',[row['id']])]
        if not self.cubes or len(set(self.cubes))!=len(self.cubes):
            reject()
        infer = self.dialogue.inference
        self.sources = [source_use.image(c,None) for c in self.cubes]
        with connect_database(self.db) as db:
            db.execute('BEGIN')
            self.verify(db)
            paths,self.stamp = source_stamp(db,infer.registry,self.cubes)
        changed = infer.prepare_files(self.sid, self.model, paths, check=self.control.check_goal, binding=self)
        self.submitted = True
        revision = (self.before or {}).get('revision',0) + int(changed)
        return dict(model=args.model, images=len(paths), revision=revision, committed=changed, submitted=False)

    def arguments(self, registry, call):
        # Only structural errors are recoverable. Never look up an unbound alias.
        try:
            parsed = registry.validate(call.name,call.arguments_json)
        except DataError as exc:
            if exc.code=='TOOL_ARGS_INVALID':
                return None
            raise
        if isinstance(parsed,Prepare):
            if [parsed.model]!=self.models or parsed.images!=self.images:
                return None
        elif parsed.alias not in self.objects:
            return None
        elif isinstance(parsed,Counts) and (self.objects[parsed.alias]['kind']!='vote'
                or (parsed.scope=='region') != (parsed.region is not None)):
            return None
        return parsed.model_dump(mode='json',exclude_unset=True)

    def invoke(self, registry, call):
        machine = self.machine
        args = self.arguments(registry,call)
        safe = dict(id=call.id,name=call.name,arguments=args or {})
        row = machine.store.new_round(self.sid,'',[safe],turn_id=self.control.request_id)
        start = perf_counter_ns()
        status, summary = 'error', dict(error='REFERENCE_UNAVAILABLE')
        try:
            machine.tools.begin_call(row,safe)
            if args is None:
                status = 'rejected'
                summary = dict(error='TOOL_ARGS_INVALID',draft_changed=False)
            else:
                summary = machine.tools.invoke_reference(registry,call.name,args)
                status = 'ok'
        finally:
            try:
                step = machine.store.add_step(row,call.name,safe['arguments'],status,summary,
                    (perf_counter_ns()-start)//1_000_000,tool_call_id=call.id)
            finally:
                # Interrupted goals may no longer write through their old lease.
                if status=='error':
                    machine.store.cancel_running(row['id'])
                else:
                    try:
                        machine.store.round_status(row['id'],'done')
                    except Exception:
                        machine.store.cancel_running(row['id'])
                        raise
        return safe,step,summary


def answer(evidence):
    lines = []
    for receipt in evidence:
        name = '@'+receipt['alias']
        if 'counts_json' in receipt:
            scope = {'ties':'平票区域','all':'投票区域','region':'匹配区域'}[receipt['scope']]
            lines.append(f"{name} 的{scope}共 {receipt['total']} 个。")
            for item in json.loads(receipt['counts_json']):
                counts = '，'.join(f'类别 {label} {n} 票' for label,n in item['counts'].items())
                lines.append(f"区域 {item['region']} · {counts}")
            if receipt['offset']+12 < receipt['total']:
                lines.append('本页仅列出 12 个区域，可继续分页核对。')
        elif receipt['kind']=='inference':
            lines.append(f"{name} 的归档结果包含 {receipt['files']} 个文件。")
            if 'classified' in receipt:
                lines.append(f"共 {receipt['total']} 个像元，其中 {receipt['classified']} 个已分类。")
            if not receipt['has_truth']:
                lines.append('没有可核验的真值，无法计算准确率。')
        elif 'configuration' in receipt:
            config = json.loads(receipt['configuration'])
            rev = f" · 修订 {receipt['revision']}" if 'revision' in receipt else ''
            lines.append(f"{name}{rev} 已核对配置。")
            if model := config.get('model'):
                lines.append('模型参数 '+ '，'.join(f'{k}={v}' for k,v in model.items()))
            if train := config.get('train'):
                if unit := train.get('evaluation_unit'):
                    lines.append('训练评价单位为 '+unit+'。')
            if config.get('preprocessing'):
                lines.append(f"预处理共 {len(config['preprocessing'])} 步。")
        elif 'images' in receipt:
            lines.append(f"{name} 包含 {receipt['images']} 张影像。")
        else:
            rev = f" · 修订 {receipt['revision']}" if 'revision' in receipt else ''
            lines.append(f"{name}{rev} 已核对登记信息。")
    if lines:
        lines.append('本轮仅查询，未执行新任务。')
    return '\n'.join(lines) or '本轮未查询到对象事实，也未修改方案。请说明要核对的内容。'


def referenced_turn(machine, content, refs):
    """The model selects tools. Only verified receipts determine the public answer."""
    evidence = []
    replay_scope = object()
    ids = set()
    errors = 0
    try:
        bound = BoundObjects(machine,content,refs)
        if not MENTION.sub('',content).strip():
            yield 'done',dict(content='已记录本条引用。请说明要核对的内容或需要建立的方案。',step_count=0)
            return
        registry = bound.registry()
        messages = [dict(role='system', content='本轮仅可使用明确引用的对象。按用户要求自主决定工具和顺序。'
            '引用不是授权。不要猜测事实、文件名或缺失票数。只能新建草稿，不可执行或确认。'
            '一次调用一个工具，按回执作答。对象别名和位置：'+public_refs(bound.rows)),
            dict(role='user',content=goals.safe_text(ID.sub('[本机编号]',content)))]
        for seq in range(1,9):
            bound.recheck()
            reply = yield from machine._chat(list(messages), registry.snapshot(), input_start=1,
                                             replay_scope=replay_scope, stream_reply=False)
            bound.recheck()
            validate_tool_response(reply)
            if not reply.tool_calls:
                if errors and not evidence:
                    reject()
                yield 'done',dict(content=answer(evidence),step_count=seq-1)
                return
            if len(reply.tool_calls)!=1 or reply.finish_reason!='tool_calls':
                reject()
            call, = reply.tool_calls
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',call.id) or call.id in ids:
                reject()
            ids.add(call.id)
            safe,step,summary = bound.invoke(registry,call)
            ok = step['status']=='ok'
            if ok:
                evidence.append(summary)
            else:
                errors += 1
            yield 'step',dict(seq=step['seq'],tool=call.name,status=step['status'],result_summary=summary)
            if bound.submitted:
                changed = summary['committed']
                if changed:
                    view = bound.dialogue.inference.view(bound.sid,structured=True)
                    if view['revision'] != summary['revision']:
                        reject()
                    yield 'step',dict(seq=step['seq']+1,tool='experiments.inference_presentation',status='ok',
                        result_summary=dict(inference_card_json=_json(view['presentation']), submitted=False))
                note = '已保存' if changed else '配置一致，保留原'
                yield 'done',dict(content=f"{note}推理草稿 · 修订 {summary['revision']}。使用 @{summary['model']}，"
                    f"共 {summary['images']} 张影像。尚未执行，请核对参数后再预检和确认。",step_count=seq+int(changed))
                return
            if errors>=3:
                reject()
            feedback = summary if ok else dict(summary,candidates=json.loads(public_refs(bound.rows)))
            reasoning = reply.reasoning_content
            messages.append(machine._assistant_tool_message([safe],
                reasoning if ok and isinstance(reasoning,_Replay) else None))
            messages.append(dict(role='tool',tool_call_id=call.id,content=_json(feedback)))
        yield 'done',dict(content=answer(evidence)+'\n已达到本轮查询上限，请缩小范围。',step_count=8)
    except (DataError, ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
        yield 'error',dict(code=getattr(exc,'code','INVALID_REQUEST'),
            detail='本次引用未能完成。请核对待审方案、权限和归档版本后重新选择。已记录的回执保留。')
