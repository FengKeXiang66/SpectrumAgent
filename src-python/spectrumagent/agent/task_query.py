"""Stable, server-only task choices. A journal receipt is a read filter, never consent."""
from dataclasses import replace
import json
from time import monotonic, time

from . import route_trace
from .observations import (ANNOTATION, AUTOMATIC, CHANGED, INFERENCE, SUMMARY, TASKS,
                           digest, verify)
from .task_index import INVALID, LIVE, date, inventory, reading

SIZE = 5


def competing_choice(tools):
    service = tools.service
    state = service.annotation_dialogue.get(tools.session_id)
    if state and (state.peek() or state.view):
        return True
    # Cache.latest() prunes entries. Even expired entries are left alone on a query.
    sid, epoch = tools.session_id, tools.annotation_epoch
    for cache in (service.foreground_trials, service.sam_trials):
        with cache.lock:
            if any(v['owner']==sid and v['epoch']==epoch and v['current'] and v['expires']>monotonic()
                   for v in cache.groups.values()):
                return True
    with service.preprocess_trials.lock:
        if any(k[:2]==(sid,epoch) and v['expires']>monotonic()
               for k,v in service.preprocess_trials.entries.items()):
            return True
    with service.band_trials.lock:
        if any(v.owner==sid and v.snapshot['epoch']==epoch and v.current and v.expires>monotonic()
               for v in service.band_trials.entries.values()):
            return True
    if not tools.work:
        from spectrumagent.experiments import image_preview
        with reading(tools) as (db,_):
            return image_preview.latest(db,sid).get('expires_at',0)>time()
    return False


def _last_request(tools, rows):
    with reading(tools) as (db, _):
        root = getattr(tools,'recovery_root',None)
        prior = (root,) if root else db.execute("""SELECT COALESCE(p.root,r.request_id)
             FROM agent_session_request r LEFT JOIN agent_request_progress p USING(session_id,request_id)
             WHERE r.session_id=? AND r.request_id<>? ORDER BY r.rowid DESC LIMIT 1""",
              (tools.session_id, tools.request_id or '')).fetchone()
        if not prior:
            return []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_task_control'").fetchone():
            ref = db.execute("""SELECT target_key FROM agent_task_control
                WHERE session_id=? AND request_id=? AND phase='accepted'""",(tools.session_id,prior[0])).fetchone()
            if ref:
                exact = [r for r in rows if r.key==ref[0]]
                if len(exact)!=1:
                    raise ValueError(CHANGED)
                return exact
        steps = db.execute("""SELECT json_extract(payload_json,'$.tool'),
            json_extract(payload_json,'$.result_summary') FROM agent_session_event
            WHERE session_id=? AND request_id=? AND kind='step' ORDER BY seq DESC LIMIT 12""",
            (tools.session_id, prior[0]))
        ids = set()
        for name, raw in steps:
            field = {'experiments.run':'experiment_task_id', 'experiments.study':'study_id',
                     'experiments.inference_run':'inference_run_id'}.get(name)
            if field and raw and (ref := json.loads(raw).get(field)):
                ids.add(ref)
        return [r for r in rows if r.request == prior[0] or r.fact.reference in ids]


def _latest(rows):
    if not rows or any(not r.start for r in rows):
        return rows
    return [r for r in rows if r.start == rows[0].start]


def _choose(q, tools, facts, rows, scope):
    prior = q.previous
    if prior.get('expired'):
        raise ValueError()
    old = []
    if prior:
        keys = json.loads(prior['task_window'])
        available = {r.key:r for r in rows}
        old = [available[key] for key in keys]
        if digest([scope, keys, prior['page']]) != prior['query_binding']:
            raise ValueError()
        if q.ordinal is not None:
            if not prior.get('choices') or not 1 <= q.ordinal <= SIZE:
                raise ValueError()
            chosen = old[(prior['page']-1)*SIZE + q.ordinal-1]
            if (q.domain and chosen.fact.domain != q.domain or q.source_hint and chosen.kind!=q.source_hint
                    or q.revision is not None and chosen.fact.revision != q.revision):
                raise ValueError()
            return [chosen]
        if q.basis in ('prior','clarify'):
            return [r for r in old if (not q.domain or r.fact.domain == q.domain)
                    and (not q.source_hint or r.kind == q.source_hint)
                    and (not q.letter or r.extra == f'（{q.letter}）')]
        if q.basis=='earlier' and len(old)==1:
            rows = [r for r in rows if r.fact.domain==old[0].fact.domain and 0<r.start<old[0].start]
            return _latest(rows)
        if q.basis=='original' and len(old)==1:
            target = old[0]
            visited = set()
            while target.parent:
                if target.key in visited:
                    raise ValueError()
                visited.add(target.key)
                if target.kind=='preprocess':
                    with reading(tools) as (db, _):
                        matches = {row[0] for row in db.execute("""SELECT operation_id FROM business_operation
                            WHERE owner_session_id=? AND submission_ref=? AND kind IN
                            ('preprocess.draft_execute','preprocess.run_batch')""",(tools.session_id,target.parent))}
                    parents = [r for r in rows if r.fact.reference in matches]
                else:
                    parents = [r for r in rows if r.kind==target.kind and r.fact.reference==target.parent]
                if len(parents)!=1:
                    raise ValueError()
                target = parents[0]
            return [target]
        if q.basis=='retry' and len(old)==1:
            target = old[0]
            if target.kind=='preprocess':
                with reading(tools) as (db, _):
                    root = target.parent or db.execute("""SELECT submission_ref FROM business_operation
                        WHERE owner_session_id=? AND operation_id=?""",(tools.session_id,target.fact.reference)).fetchone()[0]
                return _latest([r for r in rows if r.kind==target.kind and r.parent==root])
            related = {target.fact.reference}
            if target.parent:
                related.add(target.parent)
            for r in reversed(rows):
                if r.kind==target.kind and r.parent in related:
                    related.add(r.fact.reference)
            return _latest([r for r in rows if r.kind==target.kind and r.parent and r.fact.reference in related])
        rows = old
    if q.domain:
        rows = [r for r in rows if r.fact.domain == q.domain]
    elif not prior and q.basis!='request':
        rows = [r for r in rows if r.fact.domain!='adoption']
    if q.letter:
        rows = [r for r in rows if r.extra==f'（{q.letter}）']
    if q.source_hint:
        rows = [r for r in rows if r.kind==q.source_hint]
    if q.revision is not None:
        return [r for r in rows if r.fact.revision == q.revision]
    if q.basis=='earlier':
        if len(rows)<2:
            return []
        if any(not r.start for r in rows) or rows[0].start==rows[1].start:
            return rows
        return [r for r in rows if r.start==rows[-1].start] if len(rows)==2 else rows[1:]
    if prior:
        return rows
    if q.basis=='request':
        exact = _last_request(tools, rows)
        if exact or getattr(tools,'recovery_root',None):
            return exact
        # Never associate an arbitrary prior success with a missing submission.
        live = [r for r in rows if r.fact.status in LIVE]
        return live or rows
    if q.basis=='retry':
        return _latest([r for r in rows if r.parent])
    if q.basis=='original':
        return [r for r in rows if not r.parent and r.kind in ('annotation','classification','preprocess')]
    if q.domain=='adoption' and q.basis=='adoption':
        return _last_request(tools, rows) or rows
    if q.basis=='history' or q.domain=='adoption' and q.basis!='latest':
        return rows
    if q.basis=='latest':
        return _latest(rows)
    w = facts.workflow
    if q.basis=='current':
        if q.domain=='inference':
            pointer = tools.experiment_dialogue.inference.run_target(tools.session_id, 'current')
            return [r for r in rows if r.fact.reference==pointer[2]]
        if q.domain=='training' and w.training:
            return [r for r in rows if r.kind=='training' and r.fact.revision==w.training.revision]
        if q.domain=='study' and w.preview:
            return []
    live = [r for r in rows if r.fact.status in LIVE]
    if q.basis=='current' and not live:
        return _latest(rows) if q.domain=='annotation' else []
    return live or rows


def _absent(q, facts, tools):
    w = facts.workflow
    if q.domain=='adoption':
        return '没有找到对应方案的采用回执。试算或预览不能证明已写入或执行。'
    if q.basis in ('retry','original','earlier'):
        return '没有找到能核实关联的历史尝试。'
    notes = []
    if not tools.work:
        from .workflow_rules import training_inspectable
        if (w.training and training_inspectable(active=w.training.active, status=w.training.run_status)
                and q.domain in ('','training') and q.revision in (None, w.training.revision)):
            label = '待确认' if w.training.ready else ('已恢复待修改' if w.training.awaiting_edit else '已保存')
            notes.append(f'训练草稿第 {w.training.revision} 版' + label)
        if w.preview and q.domain in ('','study'):
            notes.append('寻优方案待确认')
        if (w.inference and w.inference.active and not w.inference.run_id
                and q.domain in ('','inference') and q.revision in (None, w.inference.revision)):
            notes.append(f'推理草稿第 {w.inference.revision} 版未提交')
    if q.domain in ('','annotation'):
        state = tools.service.annotation_dialogue.get(tools.session_id)
        if state and state.peek() and state.peek().kind=='automatic':
            notes.append('自动标注方案待确认')
    if q.domain in ('','preprocess'):
        with reading(tools) as (db, project):
            if 'recipe_current_draft' in w.tables and db.execute(
                    'SELECT 1 FROM recipe_current_draft WHERE owner_session_id=?',(tools.session_id,)).fetchone():
                notes.append('有影像配方草稿')
            if not tools.work and 'configuration_draft_active' in w.tables and db.execute(
                    'SELECT 1 FROM configuration_draft_active WHERE session_id=? AND project_id=?',
                    (tools.session_id,project)).fetchone():
                notes.append('有配置草稿')
    target = f'第 {q.revision} 版' if q.revision is not None else '对应任务'
    return ('，'.join(notes)+'。' if notes else '')+f'本会话未查到{target}的受理凭据，不能据此判定失败或安全重跑。'


def resolve(machine, inquiry, facts, names):
    tools = machine.tools
    q = inquiry
    try:
        if not q.target and q.topic in AUTOMATIC:
            q = replace(q, domain=q.domain or ('' if q.generic else 'annotation'), detail=q.topic)
        elif q.topic in ('current','latest'):
            q = replace(q, domain='inference', basis=q.topic)
        selector = q.selector if q.target else q.domain
        scope, rows = inventory(tools, names, '' if q.previous.get('choices') else selector)
        if q.target:
            lookup = {r.key:r for r in rows}
            selected = [lookup[r.key] for r in q.records]
            if not selected and _choose(q,tools,facts,rows,scope):
                raise ValueError()
            if q.basis=='current' and [r.key for r in _choose(
                    replace(q, domain=selector),tools,facts,rows,scope)] != [r.key for r in selected]:
                raise ValueError()
        else:
            selected = _choose(q, tools, facts, rows, scope)
        if q.previous and not selected:
            raise ValueError()
        keys = [r.key for r in selected]
        options = tuple((r.fact.domain, r.fact.reference, r.fact.status, r.fact.cancel_requested)
                        for r in selected)
        target = digest([scope, keys, q.page])
        domain = selected[0].fact.domain if len(selected)==1 else q.domain
        note = '' if selected else _absent(q, facts, tools)
        if q.basis=='request' and selected:
            note = ('已核实上条请求的关联回执。' if _last_request(tools, selected)
                    else '没有上条请求的直接关联凭据，以下仅为会话记录。')
        if selected and not q.previous and q.basis in ('domain','request','latest') and not tools.work:
            w = facts.workflow
            if (domain=='inference' and w.inference and w.inference.active and not w.inference.run_id):
                note += f'当前推理草稿第 {w.inference.revision} 版未提交。以下是已受理记录。'
            elif (domain=='training' and w.training and w.training.active and w.training.run_status=='idle'
                  and all(r.fact.revision != w.training.revision for r in selected)):
                note += f'当前训练草稿第 {w.training.revision} 版尚无对应受理记录。以下是其他任务。'
            elif domain=='study' and w.preview:
                note += '当前寻优预览待确认。以下是已受理记录。'
        if q.basis=='clarify':
            note = '也有可选方案。'
        if not q.target:
            route_trace.observation('resolved', topic='task', count=len(selected), basis=q.basis,
                                    reason='multiple' if len(selected)>1 else 'unique' if selected else 'absent')
        # A discovered call cannot be replaced by a different tool mid-batch.
        tool = q.tool
        topic, params = 'task', {}
        if not tool and len(selected)==1 and selected[0].kind=='annotation':
            tool = ANNOTATION
        if tool==ANNOTATION:
            topic = q.detail if q.detail in AUTOMATIC else 'progress'
            params = q.params or ({'page':q.page} if q.page!=1 and topic in ('errors','empty') else {})
        elif q.topic in ('current','latest') and tool in ('',INFERENCE):
            tool, topic, params = INFERENCE, q.topic, q.params
        elif not tool and domain=='inference' and q.basis in ('current','latest'):
            tool, topic = INFERENCE, q.basis
        if not tool:
            tool = SUMMARY if domain in ('training','study') and SUMMARY in names else TASKS
        if q.target and (target != q.target or note != q.note):
            raise ValueError()
        return replace(q, options=options, target=target, records=tuple(selected), domain=domain,
                       topic=topic, params=params, tool=tool, note=note, selector=selector)
    except INVALID:
        return replace(q, blocked=CHANGED)


def read(machine, inquiry):
    from .task_status import render
    q = verify(machine, inquiry)
    rows = q.records
    result = dict(topic=q.topic, query_domain=q.domain, detail=q.detail, page=q.page, pages=1)
    if not rows:
        return dict(result, conclusion='absent', local_answer=q.note)
    if len(rows)>1:
        pages = (len(rows)+SIZE-1)//SIZE
        if not 1<=q.page<=pages:
            return dict(result, conclusion='changed', local_answer=CHANGED)
        question = '请说明是第几个任务，还是试算方案？' if q.basis=='clarify' else '你问哪一个？'
        lines = [q.note+f'可核实 {len(rows)} 项'+(f'，第 {q.page}/{pages} 页' if pages>1 else '')+'。'+question]
        for index,r in enumerate(rows[(q.page-1)*SIZE:q.page*SIZE],1):
            lines.append(f'{index}. {r.title}  {date(r.start) or "时间不详"}')
        if pages>q.page:
            lines.append('可说“任务下一页”。')
        result.update(choices=True, pages=pages, conclusion='ambiguous', local_answer='\n'.join(lines))
    elif q.detail in ('propose_stop', 'reconcile'):
        from .task_control import preview
        preview(machine, q, rows[0], result)
    elif rows[0].kind=='annotation':
        from .annotation_observation import read as observe
        from .tools.annotation_observe import AnnotationObserve
        topic = q.detail if q.detail in AUTOMATIC else 'progress'
        params = q.params or ({'page':q.page} if topic in ('errors','empty') else {})
        data = observe(machine.tools, q, AnnotationObserve(topic=topic, **params))
        if not data.get('query_binding'):
            return dict(data, topic=q.topic)
        result.update(data)
        result.update(topic=q.topic, local_answer=q.note+result['local_answer'])
    else:
        render(machine.tools, q, rows[0], result)
    if q.detail=='retry':
        result['local_answer'] += '未发起重试，能否重试还需按原操作核验。'
    if result.get('page_changed'):
        return result
    result.update(query_binding=q.target, task_window=json.dumps([r.key for r in rows]),
                  query_request=machine.tools.request_id)
    if q.topic in ('latest','current'):
        result['query'] = q.topic
    refreshed = verify(machine, q)
    if len(rows)==1 and refreshed.records[0].fact != rows[0].fact:
        return dict(topic=q.topic, conclusion='changed', local_answer='读取期间任务状态已变化，请再查一次。')
    return result
