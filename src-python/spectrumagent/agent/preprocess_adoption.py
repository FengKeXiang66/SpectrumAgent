"""Adopt only displayed, completed paired trials. Only the separate adoption tool may write."""
import json
import sqlite3
from copy import deepcopy
from time import monotonic, time

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.mapping_store import preview_lock
from spectrumagent.data import DataError
from spectrumagent.experiments import image_preview, source_use, inputs
from spectrumagent.preprocess import preview, spectral_preview
from . import preprocess_snapshot as image, spectral_snapshot as spectra, preprocess_targets as targets
from .band_trials import checker
from .sam_snapshot import reading
from .spectral_snapshot import require, digest
from .tools.preprocess_preview import ADOPT as APPLIED, TOOL

STALE = '试算、选择或草稿依据已变化，请重新核对方案。'


def adjacent(db,tools):
    row = db.execute("""SELECT request_id FROM agent_session_event
        WHERE session_id=? AND kind IN ('user','decision') AND request_id<>?
        ORDER BY seq DESC LIMIT 1""",(tools.session_id,tools.request_id)).fetchone()
    return row and row[0]


def displayed(db,tools,request,group,*,answer=None,tool=TOOL,field='preprocess_group',outcome='observed'):
    row = db.execute("""SELECT json_extract(d.payload_json,'$.content') FROM agent_session_request r
        JOIN agent_session_event s USING(session_id,request_id) JOIN agent_session_event d USING(session_id,request_id)
        WHERE r.session_id=? AND r.request_id=? AND r.input_kind='content' AND r.status='completed'
        AND r.events_complete=1 AND r.boot_id=? AND s.origin='live' AND s.kind='step'
        AND json_extract(s.payload_json,'$.tool')=? AND json_extract(s.payload_json,'$.status')='ok'
        AND json_extract(s.payload_json,?)=?
        AND d.origin='live' AND d.kind='done' AND d.seq>s.seq
        AND json_extract(d.payload_json,'$.task_result')=?""",
        (tools.session_id,request,tools.service.boot_id,tool,'$.result_summary.'+field,group,outcome)).fetchone()
    return bool(row and row[0] and (answer is None or answer == digest(row[0])))


def usage(db,entry,meta):
    rows = meta.get('rows') if entry['source']!='image' else [source_use.image(meta['cube'],entry['origin']['binary'])]
    if meta.get('record'):
        rows = meta['record']['document'].get('workspace_selection') or rows
    graph = source_use.Graph(db,rows)
    keys = set().union(*(graph.group(r) for r in rows))
    csv = []
    if 'access' in meta:
        from spectrumagent.experiments.csv_usage import overlaps
        csv = [digest(row) for row in db.execute("""SELECT operation,scope_json,verified,accessed_at
            FROM csv_preprocess_use WHERE project_id=? ORDER BY operation""",(meta['project'],))
            if overlaps(json.loads(row[1]),meta['access'])]
    return digest([graph.validation_binding(keys),sorted(keys & graph.held),csv])


def seal(db,tools,entry,meta):
    require(displayed(db,tools,tools.request_id,entry['group']))
    target = targets.current(db, tools.session_id, projects.current(db), entry['source'])
    entry.update(target=target and target[:2], trial_request=tools.request_id,usage=usage(db,entry,meta),
                 order=list(entry['plans']),adapter=meta.get('adapter','preprocess.image_run'))
    entry['proof'] = proof(entry)


def proof(entry):
    return digest([entry[k] for k in ('trial_request','target','group','order','source','adapter','binding',
                  'spec','baseline','plans','operation','members','usage')] +
                  [entry.get('requested'),entry.get('effective'),entry.get('own_access')])


def available(tools):
    cache = getattr(getattr(tools, 'service', None), 'preprocess_trials', None)
    if not cache or not getattr(tools, 'request_id', None):
        return {}
    entries = {}
    for source in targets.LABEL:
        entry = cache.latest(tools, source=source)
        if (entry and entry.get('proof') and not entry.get('blocked')
                and not cache.latest(tools, source=source, correction=True)):
            entries[source] = entry
    return entries


def instructions(request, tools):
    from .preprocess_intent import projected
    entries = available(tools)
    request.add('recipe.adopt.scope', '采纳预处理候选用 preprocess.adoption，引用部分参数时 scope=fields、step 从 1 起、fields 如 ["window"]。'
                '只看已有候选用 inspect；转述、尚未决定或询问区别可直接解释，不发起新的比较。')
    tools.adoption_groups = {key: e['group'] for key, e in entries.items()}
    tools.adoption_plans = sorted({letter for entry in entries.values() for letter in entry['plans']})
    request.fact('recipe.adopt', dict(preprocess_candidates=[
        dict(source=key, group=e['group'], revision=e['target'][1] if e['target'] else 0,
             plans=projected(e)) for key, e in entries.items()]))


def live(tools,entry):
    cache = tools.service.preprocess_trials
    require(entry and cache.latest(tools,source=entry['source']) is entry
            and 'outputs' in entry and not entry.get('blocked')
            and not cache.latest(tools,source=entry['source'],correction=True)
            and monotonic()<entry['expires'], '当前组失效或仍有未成功的修改，请修正后重新试算。')


def checked(db,tools,entry,letter,name,*,step=None,fields=None):
    check = checker(tools)
    check()
    live(tools,entry)
    require(entry['proof']==proof(entry) and entry['order']==list(entry['plans'])
            and letter in entry['plans'] and entry.get('operation')
            and displayed(db,tools,entry['trial_request'],entry['group']))
    if entry['source']=='image':
        meta = image.verify(db,tools,tools.annotation_workspace or {},entry,check)
        require(entry['adapter']=='preprocess.image_run' and letter in entry['outputs']
                and entry['common'].any() and entry['outputs'][letter].shape==entry['outputs']['输入'].shape)
        require(preview.validate(tools.base.preview_runner.operators,entry['requested'],meta['bands'])==entry['plans'])
    else:
        meta = spectra.verify(db,tools,entry,check)
        require(meta['adapter']==entry['adapter'] and meta['steps']==entry['baseline'])
        stages = entry['stages'][letter]
        require(len(stages)==len(entry['plans'][letter])+1 and len(stages[-1][0])==entry['stats']['sampled']>0)
        _,actual,_ = spectral_preview.compile_steps(meta,entry['plans'])
        require(actual==entry['effective'])
        if card := meta.get('candidate'):
            prior = entry.get('own_access')
            require(not prior or prior==entry['operation'])
            state = image_preview._state(tools.experiment_dialogue,db,tools.session_id,
                                         inspect=True,querying=True,prior_to_preview=prior)
            details = json.loads(card['split_details_json'])
            require(card['split_binding']==image_preview._binding(state,meta['files'],details),
                    '候选或数据用途已改变，请重新组合预检。')
    require(entry['usage']==usage(db,entry,meta), '试算后的数据用途发生变化，请重新核对。')
    check()
    target = targets.current(db, tools.session_id, projects.current(db), entry['source'])
    require((target and target[:2]) == entry['target'], STALE)
    scoped = subset(tools, meta, entry, letter, target, step, fields) if fields else entry
    edit = targets.compare(db,tools,meta,scoped,letter,name)
    if fields:
        require(all(k in fields for k,_ in edit['changes']), STALE)
        edit['notice'] += '仅采纳指定字段，组合未单独试算。'
    edit['expiry'] = meta.get('candidate',{}).get('expires_at')
    edit['fingerprint'] = digest([entry['proof'],edit['project'],edit['ids'],edit['guard'],edit['revision'],
                              letter,name,edit['changes'],edit['final'],edit['chain'],edit['notice']])
    # Input file identities are rechecked after acquiring the write lock.
    edit['files'] = {path:stamp for path,(stamp,_) in meta.get('files',{}).items()}
    edit['files'].update(meta.get('pins',{}))
    require(all(inputs.file_snapshot(p,check)==stamp for p,stamp in edit['files'].items()))
    return edit


def receipt(db,sid,*,request=None,source=None):
    sql = """SELECT request_id,project_id,source,target,revision,plan,configuration,summary
             FROM preprocess_adoption WHERE session_id=?"""
    params = [sid]
    if request:
        sql += ' AND request_id=?'
        params.append(request)
    if source:
        sql += ' AND source=?'
        params.append(source)
    result = db.execute(sql+' ORDER BY rowid DESC LIMIT 1',params).fetchone()
    if not result:
        return None
    _,project,kind,target,revision,plan,fingerprint,summary = result
    require(project==projects.current(db))
    projects.require(db,'session',sid)
    live_draft = targets.current(db,sid,project,kind)
    message = f'{plan} 已写入{targets.LABEL[kind]}修订 {revision}，{summary}。'
    if not live_draft or live_draft[0]!=target:
        message += '原草稿已不在当前编辑位置。'
    elif live_draft[1]!=revision:
        message += f'后来已修改，当前修订 {live_draft[1]} 为 '+targets.summary(live_draft[2])+'。'
    else:
        require(digest(live_draft[2])==fingerprint,'写入记录与当前内容不一致，请核对原草稿。')
    return message+'本次'+targets.LIMITS[kind],dict(preview_source=kind,revision=revision,adoption_plan=plan)


def recovered(database,sid,request):
    with projects.bind(projects.session_project(database,sid)),connect_database(database) as db:
        db.execute('BEGIN')
        found = receipt(db,sid,request=request)
        if found:
            message,result = found
            return [('step',dict(seq=1,tool=APPLIED,status='ok',operation_receipt=True,
                                 result_summary=dict(result,recovered=True))),
                    ('done',dict(content=message,topic='preprocess_trial',step_count=1,request_status='finished',reply_status='replied'))]



def subset(tools, meta, entry, letter, target, step, fields):
    # Start from the actual target. Never copy a candidate's unrelated defaults or suffix.
    require(target and step, '局部采纳需要指定现有步骤。')
    chain = deepcopy(target[2])
    image_source = entry['source'] == 'image'
    if entry['source'] == 'training':
        chain = chain[:entry['spec'].get('prefix')]
    plan = entry['plans'][letter] if image_source else entry['effective'][letter]
    require(step <= min(len(chain), len(plan)), '原方案或候选没有指定步骤。')
    dest, selected = chain[step-1], plan[step-1]
    require(dest['op'] == selected['op'] and dest['version'] == selected['version']
            and set(fields) <= selected['params'].keys(), '候选与原步骤或参数不匹配。')
    dest['params'].update({key: selected['params'][key] for key in fields})
    if image_source:
        normalized = preview.validate(tools.base.preview_runner.operators, {letter:chain}, meta['bands'])
        return dict(entry, requested={letter:chain}, plans=normalized)
    compiled, effective, _ = spectral_preview.compile_steps(meta, {letter:chain})
    return dict(entry, plans={letter:chain}, effective=effective, width=compiled[letter][-1][-1])


def prepare(tools, args):
    source = getattr(args, 'source', 'image')
    entry = tools.service.preprocess_trials.latest(tools, source=source)
    live(tools, entry)
    require(tools.preview_focus.get(source) == entry['group'] and args.plan in entry['order'],
            '要核对哪个预处理方案？')
    with reading(tools) as db:
        edit = checked(db, tools, entry, args.plan, getattr(args, 'output_name', None))
    delta = '，'.join(v for _,v in edit['changes']) or '无变化'
    return dict(preview_source=source, preprocess_group=entry['group'], adoption_plan=args.plan,
                local_answer=f"{args.plan} 与{targets.LABEL[source]}的差异为{delta}。{edit['notice']}尚未写入。")


def authorization(db, tools, entry, args):
    live(tools, entry)
    require(getattr(tools, 'adoption_groups', {}).get(args.source) == args.group == entry['group']
            and args.plan in entry['order'] and args.revision == (entry['target'][1] if entry['target'] else 0), STALE)
    from .task_control_service import check_input
    require(getattr(tools, 'control', None), STALE)
    check_input(db, tools, tools.annotation_original)


def commit(tools, args):
    entry = tools.service.preprocess_trials.latest(tools, source=args.source)
    sid, request = tools.session_id, tools.request_id
    with connect_database(tools.service.database) as db:
        db.execute('BEGIN')
        version = db.execute('PRAGMA data_version').fetchone()
        authorization(db, tools, entry, args)
        edit = checked(db, tools, entry, args.plan, args.output_name, step=args.step, fields=args.fields)
        require(edit['revision'] == args.revision, STALE)
        if args.revision and not edit['changes']:
            return dict(preview_source=args.source, revision=args.revision, changed=False,
                        local_answer=f"当前修订 {args.revision} 已是这个设置，审阅和确认未变。")
        db.rollback()
        with preview_lock:
            db.execute('BEGIN IMMEDIATE')
            # Same connection, fail closed even on an unrelated concurrent DB commit.
            require(version==db.execute('PRAGMA data_version').fetchone(),STALE)
            authorization(db, tools, entry, args)
            require(not edit['expiry'] or time()<edit['expiry'])
            require(all(inputs.file_snapshot(p)==stamp for p,stamp in edit['files'].items()))
            if edit['source']=='image':
                image.verify_files(edit['image_files'])
            checker(tools)()
            targets.persist(db,tools,edit)
            source,project = edit['source'],edit['project']
            target,revision,chain = targets.current(db,sid,project,source)
            require(target==edit['ids'][0] and revision==edit['revision']+1 and chain==edit['chain'])
            delta = '，'.join(v for _,v in edit['changes'])
            summary = edit['notice'] + delta + '。当前为 ' + targets.summary(edit['final'])
            db.execute("""INSERT INTO preprocess_adoption(session_id,request_id,project_id,preview_request,
                trial_request,evidence,source,target,revision,plan,configuration,summary)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(sid,request,project,entry['trial_request'],entry['trial_request'],
                edit['fingerprint'],source,target,revision,args.plan,digest(chain),summary))
            db.commit()
            entry['blocked'] = True
        message, result = receipt(db, sid, request=request)
        return dict(result, changed=True, local_answer=message)


def adopt(tools, args):
    try:
        with tools.service.registry.recycle.coordinator.job():
            return commit(tools, args)
    except (DataError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error, OSError, RuntimeError) as exc:
        with reading(tools) as db:
            found = receipt(db, tools.session_id, request=tools.request_id)
        if found:
            return dict(found[1], local_answer=found[0], changed=True)
        raise DataError('OPERATION_NOT_AUTHORIZED', str(exc) if isinstance(exc, preview.Invalid) else STALE) from exc
