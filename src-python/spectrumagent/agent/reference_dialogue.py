"""Bounded dialogue projections over the existing reference service."""
from collections import Counter
import re
import json
from time import monotonic
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import folders, class_binding, references as refs
from spectrumagent.data import DataError
from .annotation_dialogue import LOCK, TTL, Review, scope_ref, session_state
from .annotation_selection import invalid, same_selection, resolve_selection
from .mapping_tools import clean
from .authorization import annotation_text


def allowed(db,sid):
    project = projects.current(db)
    row = db.execute("""SELECT a.scope_kind FROM agent_session_scope a JOIN agent_session s ON s.id=a.session_id
        LEFT JOIN agent_session_archive x ON x.session_id=s.id
        WHERE s.id=? AND s.project_id=? AND x.session_id IS NULL""",(sid,project)).fetchone()
    if not row or row[0] not in ('global','dataset_version'):
        raise projects.denied()
    if row[0]=='dataset_version':
        return {r[0] for r in db.execute("""SELECT m.cube_id FROM agent_session_member m
            JOIN dataset_registry d ON d.id=m.cube_id AND d.project_id=? WHERE m.session_id=?""",(project,sid))}
    return {r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=?',(project,))}


def check_sources(service, db, sid, cubes, check):
    if service._scope_in(db, sid)['scope_kind'] != 'dataset_version':
        return
    bindings = dict(db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=?', (sid,)))
    for cube in cubes:
        check()
        if cube not in bindings or service.preparation.batch.engine.source_identity(cube, full=True)[0] != bindings[cube]:
            raise invalid('参考或目标图片与会话绑定版本不一致，请核对来源。')


def read(turn,grouping='object'):
    with connect_database(turn.service.database) as db:
        members = allowed(db,turn.sid)
    if not members:
        return dict(rows=[],skipped=[],history=[])
    return refs.request(turn.service.automatic,min(members),refs.ReferenceRequest(action='catalog',
        remaining_only=True,grouping=grouping),guard=lambda db:allowed(db,turn.sid),check=turn.check)


def authorized(row):
    return row['allowed'] and row['purpose']=='reference'


def eligible(row):
    return (authorized(row) and not row['reason'] and not row['reserved']
            and not row.get('mapping_excluded') and row.get('reference_eligible', True))


def number(row):
    return 'R'+row['key'][:10]


def round_number(token):
    return 'B'+token[:10]


def declared(row):
    value = refs.group_id(row['object_id'])
    return value if not re.fullmatch(r'样本-[0-9a-f]{10}',value) else ''


def missing(row):
    if row['reason']:
        return row['reason']
    if row['purpose']=='test' or row['reserved']:
        return '保留为独立测试' if row['purpose']=='test' else '与独立测试重叠'
    if row.get('mapping_excluded'):
        return '所在图片已跳过'
    return '' if authorized(row) else '暂不用'


def source_name(row):
    return {'image': '自动轮廓，按整图类别采纳', 'batch': '自动轮廓，批量采纳',
            'folder': '自动轮廓，按目录采纳', 'reclassified': '人工改类',
            'manual_l2': '人工核查', 'sam_manual': 'SAM 选区人工赋类',
            'manual': '人工绘制', 'algorithm': '辅助选区'}.get(row['origin'], '已保存')


def describe(row):
    group = (f" · 实物 {row['object_id']}" if declared(row) else '')
    group += f" · 批次 {row['batch']}" if row['batch'] else ''
    return (f"{number(row)} · {row['name']} · {row['image'][:60]} / {row['region_id'][:40]} · "
            f"{source_name(row)} · {missing(row) or '可用'}{group}")


def saved_summary(rows, skipped):
    images = len({r['cube_id'] for r in rows})
    note = f'{images} 张图片已保存，共 {len(rows)} 个区域。' if rows else '当前范围没有可核实的已保存区域。'
    issues = Counter(why for r in rows if (why := missing(r)))
    if rows and not issues:
        note += '已保存的标注可直接使用。'
    elif issues:
        note += '其中' + '，'.join(f'{n} 个区域{clean(why)}' for why,n in issues.items()) + '。'
    for why,n in Counter(r['reason'] for r in skipped).items():
        note += f'另有 {n} 张图片{clean(why)}，未计入。'
    return note


def catalog(turn,args):
    if args.show=='rounds':
        return list_rounds(turn,args)
    data = read(turn,args.grouping)
    rows = data['rows']
    if args.category:
        rows = [r for r in rows if r['name'].casefold()==args.category.casefold()]
    selection = dict(all=lambda r:True,unauthorized=lambda r:not authorized(r),missing=lambda r:not declared(r),
                     test=lambda r:r['purpose']=='test',eligible=eligible)[args.show]
    filtered = [r for r in rows if selection(r)]
    start = (args.page-1)*8
    page = filtered[start:start+8]
    if start and not page:
        raise invalid('没有该页参考区域。')
    # Keep only the handles that have actually been shown, never the spectra.
    handles = turn.state.samples
    now = monotonic()
    for key in list(handles):
        if handles[key][2]<=now:
            del handles[key]
    for r in page:
        handles[number(r)] = (r['key'],refs.digest(r),now+TTL)
    while len(handles)>256:
        handles.pop(next(iter(handles)))
    counts = Counter(r['name'] for r in rows)
    total = len(rows)
    manual = sum(refs.manual_source(r) for r in rows)
    images = len({r['cube_id'] for r in rows})
    objects = len({declared(r) for r in rows}-{''})
    permitted = sum(authorized(r) for r in rows)
    usable = sum(eligible(r) for r in rows)
    tests = sum(r['purpose']=='test' for r in rows)
    missing_ids = sum(not declared(r) for r in rows)
    note = saved_summary(rows, data['skipped'])
    if args.show == 'missing':
        note += f'未登记实物编号的区域有 {missing_ids} 个。'
    if turn.state.chosen_round:
        note += ' 上次选择 '+round_number(turn.state.chosen_round['token'])+'，可查看轮次核实当前适用性。'
    workbench = []
    if not usable:
        try:
            with connect_database(turn.service.database) as db:
                db.execute('BEGIN')
                ref,_ = scope_ref(db,turn.service,turn.sid,turn.check,required=True)
                _,targets = resolve_selection(db,turn.service.selections,turn.sid,ref,check=turn.check)
                from .annotation_status import _names
                available = [r for r in targets if r['available'] and r['status']!='processing']
                names = _names(db,available[:8])
                workbench = [dict(id=r['cube_id'],name=names[r['cube_id']]) for r in available[:8]]
                note += (f' 已选范围有 {len(available)} 张可打开，显示前 {len(workbench)} 张。' if workbench
                         else '已选范围没有可打开的图片，请检查来源或等待处理结束。')
        except DataError as error:
            note += ' '+error.payload.detail
    card = dict(kind='catalog',view_ref=uuid4().hex,title='绑定版本参考区域' if turn.machine.tools.work else '项目参考区域',
                total=len(filtered),page=args.page,more=start+len(page)<len(filtered),
                note=note,lines=[describe(r) for r in page],issues=[],
                classes=[f'{n} {v} 个' for n,v in counts.most_common(12)],
                workbench=workbench,cube_id=page[0]['cube_id'] if usable and page else None,
                samples=[number(r) for r in page],usable=usable)
    turn.state.card = card
    turn.state.view = dict(tool='references.catalog',args=args.model_dump())
    message = note if args.show == 'all' else note+f' 当前筛选共 {len(filtered)} 个。'
    return dict(stage='catalog',kind='catalog',total=total,manual=manual,images=images,objects=objects,authorized=permitted,
                tests=tests,missing_ids=missing_ids,candidates=usable,message=message)


def region_codes(text):
    """Region handles are explicit user input, never inferred from image numbers."""
    return [m.upper()[:1]+m[1:].lower() for m in re.findall(r'(?<![a-z0-9])R[a-f0-9]{10}(?![a-z0-9])',text,re.I)]


def round_codes(text):
    return re.findall(r'(?<![a-z0-9])B([0-9a-f]{10})(?![a-z0-9])', text, re.I)


def round_token(db, sid, code):
    hits = db.execute('SELECT id FROM annotation_reference_round WHERE project_id=? AND id LIKE ? LIMIT 2',
                      (projects.current(db), code+'%')).fetchall()
    if len(hits) != 1:
        raise invalid('请在轮次列表指定一个有效轮次。')
    token = hits[0][0]
    prior = refs.load(db, token)
    if not (set(prior['targets']) | {r['cube_id'] for r in prior['examples']}) <= allowed(db, sid):
        raise projects.denied()
    if 'external' in prior:
        raise invalid('外部标准库请在原参考管理界面核对。')
    return token, prior


def round_available(service, sid, code):
    try:
        with connect_database(service.database) as db:
            db.execute('BEGIN')
            round_token(db, sid, code)
        return True
    except (DataError, ValueError, KeyError):
        return False


def registration_requested(text):
    return bool(re.search(r'登记|授权|撤销|排除|用作参考|作为参考|设为参考|保留为独立测试|'
                          r'(?:实物|批次)(?:编号|号)?.{0,4}(?:为|改成|设成|[:：])', text))


def use_all(text):
    return bool(re.fullmatch(r'(?:使用|用)之前的参考样本|使用已授权参考样本', text.strip(' 。！!')))


def handles(turn):
    return turn.ui_action.get('samples', []) if turn.ui_action else region_codes(annotation_text(turn.text))


def selected(turn,rows):
    codes = handles(turn)
    if not codes:
        return []
    if len(codes)>256 or len(set(codes))!=len(codes):
        raise invalid('一次最多选择 256 个区域，请去掉重复项或缩小范围。')
    result = []
    for code in codes:
        record = turn.state.samples.get(code)
        match = [r for r in rows if number(r)==code]
        if (not record or record[2]<=monotonic() or len(match)!=1 or record[:2]!=(match[0]['key'],refs.digest(match[0]))):
            raise invalid('区域不存在、已更改或未在本次会话中查看，请重新查询。')
        result.append(match[0])
    return result


def stamp(db,project,cubes):
    proof = list(db.execute('''SELECT p.cube_id,p.operation,p.source_hash,p.parts,c.document_sha256,
                 c.draft_revision,d.revision FROM annotation_reference_proof p
                 JOIN annotation_confirmation_state c USING(cube_id) JOIN annotation_draft d USING(cube_id)
                 WHERE p.cube_id IN (SELECT value FROM json_each(?)) ORDER BY p.cube_id''',
                 (json.dumps(sorted(cubes)),)))
    return refs.digest([project,proof,refs.permissions(db,project),folders.catalog(db,project)])


def configure(turn,args):
    if not turn.ui_action and (not registration_requested(annotation_text(turn.text)) or round_codes(turn.text)
                               or region_codes(turn.text) != handles(turn)):
        raise invalid('请明确指定要登记的 R 区域和用途。')
    data = read(turn)
    rows = selected(turn,data['rows'])
    if not rows:
        raise invalid('请先查看参考样本，并写明要更改的区域引用。多个区域共用同一实物时请明确提供相同的真实编号。')
    if not (args.purpose or args.object_id or args.batch):
        raise invalid('请提供真实实物编号、批次或参考用途。')
    text = turn.text
    for name,value in (('实物',args.object_id),('批次',args.batch)):
        if value is None:
            continue
        prefix = name+r'\s*(?:编号|ID|号)?\s*(?:改为|改成|设为|填为|为|是|[:：])?\s*'
        if (not value.strip() or value.strip().casefold() in {'编号','id','同一实物','同一个','未知','未登记'}
                or not turn.ui_action and not re.search(prefix+r'[“"]?'+re.escape(value)+r'(?![A-Za-z0-9_-])',text,re.I)
                or re.fullmatch(r'样本-[0-9a-f]{10}',value,re.I) or re.search(r'[\x00-\x1f“”"]',value)):
            raise invalid(f'请直接提供真实{name}编号，不根据区域、图片或文件名推测。')
        if len(re.findall(name+r'\s*(?:编号|ID|号)?\s*(?:改为|改成|设为|填为|为|是|[:：])',text,re.I))>1 or (
                len(rows)>1 and re.search('分别|不同实物|各自|依次',text)):
            raise invalid('一次只登记一个实物和批次。请分别选择同一实物的区域再登记。')
    if not turn.ui_action and args.purpose=='reference' and (not re.search('授权|允许|用作参考|作为参考|设为参考',text)
            or re.search('测试|排除|撤销|取消|不授权|不允许|禁止',text)):
        raise invalid('请明确指定要恢复参考用途的区域。')
    if not turn.ui_action and (args.purpose=='test' and '测试' not in text or args.purpose in ('exclude','revoke')
            and not re.search('排除|撤销|取消|停用|禁用|不再',text)):
        raise invalid('请明确指定区域用途。')
    changes,lines = [],[]
    for r in rows:
        purpose = ('exclude' if args.purpose=='revoke' else args.purpose) or r['purpose']
        permit = args.purpose=='reference' if args.purpose else r['allowed']
        if r['purpose']=='test' and purpose!='test' or permit and (r['reason'] or r['reserved']):
            raise invalid('独立测试或受限区域不能改作参考。请在参考管理中核对。')
        obj,batch = args.object_id or r['object_id'],args.batch or r['batch']
        if args.object_id and re.fullmatch(r'样本-[0-9a-f]{10}',obj,re.I):
            raise invalid('请为所选区域提供真实实物编号，同一实物请填写同一编号。')
        change = refs.Permission(key=r['key'],revision=r['revision'],purpose=purpose,allowed=permit,
                                 object_id=obj,batch=batch)
        if all(getattr(change,k)==r[k] for k in ('object_id','batch','purpose','allowed')):
            continue
        changes.append(change)
        use = '参考' if permit else '独立测试' if purpose=='test' else '暂不用'
        lines.append(describe(r)+f" → {use}，实物 {obj or '未登记'}，批次 {batch or '未登记'}")
    if not changes:
        raise invalid('所选区域已是该设置，无需重复修改。')
    cubes = {r['cube_id'] for r in rows}
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        fingerprint = stamp(db,project,cubes)
        proposed = [dict(r, **change.model_dump()) for change in changes if change.purpose == 'test'
                    for r in rows if r['key'] == change.key]
        binaries = {}
        for item in proposed:
            turn.check()
            cube = item['cube_id']
            if cube not in binaries:
                ds, _ = turn.service.registry.readable(cube, db=db)
                binaries[cube] = refs.file_digest(ds.data_path)
            item['binary'] = binaries[cube]
        use_binding = refs.test_binding(db, proposed, 'object') if proposed else None
    req = refs.ReferenceRequest(action='configure',changes=changes)
    card = dict(title='核对参考用途及实物身份',lines=lines,total=len(lines),
                note=f'将修改 {len(lines)} 个区域。请逐项核对实物编号、批次及用途。修改后旧轮次需重新核验。')
    turn.state.publish(Review('permission',dict(cubes=cubes,handles=handles(turn),stamp=fingerprint,project=project,request=req,
                                                proposed=proposed,use_binding=use_binding,
                                                intake=turn.intake.get('id')),card))
    return dict(stage='preview',kind='permission',total=len(lines),message=card['note']+'确认无误后回复“确认参考用途”。')


def mapping_stamp(db,targets):
    checked,items = {},[]
    for cube in targets:
        item = class_binding.mapping(db,cube,checked)
        if item and not class_binding.available(item):
            raise invalid('目标包含已跳过或映射已失效的图片，请重新查询选择。')
        items.append((cube,item))
    return refs.digest(items)


def validate_round(service,db,sid,token,targets,*,check=lambda:None,preview=False):
    """Return verified frozen data only to local business code, never to a tool."""
    data = refs.load(db,token)
    if list(data['targets'])!=targets or not targets or len(targets)>1000 or len(data['examples'])>256:
        raise invalid('目标范围、顺序或数量与轮次不一致，请重新预览。')
    if not (set(targets)|{r['cube_id'] for r in data['examples']}) <= allowed(db,sid):
        raise projects.denied()
    if 'external' in data:
        raise invalid('外部标准库请在原参考管理界面核对。')
    check_sources(service, db, sid, set(targets) | {r['cube_id'] for r in data['examples']}, check)
    if 'dialogue_mapping' not in data:
        refs.dialogue_mapping(db,data,check)
    refs.check_permissions(db,data,targets)
    cache = {} if preview else None
    verified = {}
    for cube in targets:
        check()
        refs.verify_inputs(service.automatic,db,cube,data,starting=True,token=token,preview_cache=cache,
                           verified_examples=verified)
    if data.get('material'):
        refs.material_library(data)
    return data


def qualification(q):
    edge = '可用于轮廓提纯' if q['purification'] else '本轮未启用样本提纯'
    return edge+'。'


def list_rounds(turn,args):
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        members = allowed(db,turn.sid)
        try:
            _,targets = scope_ref(db,turn.service,turn.sid,turn.check,required=True)
        except DataError as error:
            targets,why = [],error.payload.detail
        lines,valid,renew = [],[],[]
        page_size = 4
        start = (args.page-1)*page_size
        query = 'SELECT id,created_at FROM annotation_reference_round WHERE project_id=? ORDER BY rowid DESC'
        if turn.machine.tools.work:
            # Legacy bound sessions count only rounds with authorized members.
            count = 0
            records = db.execute(query,(project,))
        else:
            count = db.execute('SELECT count(*) FROM annotation_reference_round WHERE project_id=?',(project,)).fetchone()[0]
            records = db.execute(query+' LIMIT ? OFFSET ?',(project,page_size,start))
        for token,date in records:
            turn.check()
            try:
                data = refs.load(db,token)
                if not (set(data['targets'])|{r['cube_id'] for r in data['examples']})<=members:
                    if turn.machine.tools.work:
                        continue
                    data = None
            except (DataError,OSError,ValueError,KeyError,TypeError):
                if turn.machine.tools.work:
                    continue
                data = None
            if turn.machine.tools.work:
                count += 1
                if count<=start or count>start+page_size:
                    continue
            if not data:
                lines.append(f'{round_number(token)} · '+refs.STALE)
                continue
            if targets and 'external' not in data:
                renew.append(round_number(token))
            try:
                if not targets:
                    reason = why
                else:
                    validate_round(turn.service,db,turn.sid,token,targets,check=turn.check,preview=True)
                    valid.append(round_number(token))
                    reason = qualification(refs.qualification(data))
                lines.append(f"{round_number(token)} · {date} · {len(data['targets'])} 张目标 · {reason}")
            except (DataError,OSError,ValueError,KeyError,TypeError) as exc:
                lines.append(f'{round_number(token)} · '+(exc.payload.detail if isinstance(exc,DataError) else refs.STALE))
    note = f'共 {count} 个轮次，本页 {len(valid)} 个与当前目标匹配。'+('' if targets else why)
    current = turn.state.chosen_round
    if current:
        note += ' 上次选择 '+round_number(current['token'])+'，使用前必须重新验证。'
    turn.state.card = dict(kind='rounds',view_ref=uuid4().hex,title='参考轮次',note=note,lines=lines,rounds=valid,renew=renew,
                           total=count,page=args.page,more=count>start+page_size)
    turn.state.view = dict(tool='references.catalog',args=args.model_dump())
    return dict(stage='catalog',kind='rounds',total=count,usable=len(valid),message=note)

def round_guard(turn,data):
    def guard(db):
        turn.check()
        ref,targets = scope_ref(db,turn.service,turn.sid,turn.check,required=True)
        if (data['project']!=projects.current(db) or targets!=data['targets']
                or ref!=data['selection'] and not same_selection(db,turn.service.selections,turn.sid,data['selection'],ref,turn.check)
                or data['mapping']!=mapping_stamp(db,targets) or turn.intake.get('id')!=data['intake']):
            raise invalid('目标范围、顺序、映射或批次已变化，请重新预览。')
        check_sources(turn.service, db, turn.sid, set(targets) | data.get('sources', set()), turn.check)
        return allowed(db,turn.sid)
    return guard


def round_plan(turn,args):
    if args.cross_acquisition and not turn.ui_action and not re.search('跨采集|跨批次', turn.text):
        raise invalid('请明确是否允许跨采集使用参考样本。')
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        ref,targets = scope_ref(db,turn.service,turn.sid,turn.check,required=True)
        if len(targets)>1000:
            raise invalid(f'当前有 {len(targets)} 张目标，单轮最多 1000 张。请缩小范围。')
        project = projects.current(db)
        data = dict(project=project,selection=ref,targets=targets,handles=handles(turn),mapping=mapping_stamp(db,targets),
                    intake=turn.intake.get('id'))
        code = round_codes(turn.text)
        if not turn.ui_action and (code != round_codes(annotation_text(turn.text)) or region_codes(turn.text) != handles(turn)):
            raise invalid('请在本条指令中直接指定参考对象。')
        if not turn.ui_action and code and region_codes(turn.text):
            raise invalid('请分别指定 R 区域或一个 B 轮次。')
        if turn.ui_action:
            code = [turn.ui_action['code'][1:]] if turn.ui_action.get('code') else []
        if not code and turn.text.strip(' 。！!') in ('重新冻结参考轮次', '重新预览这个参考轮次') and turn.state.chosen_round:
            code = [turn.state.chosen_round['token'][:10]]
        if code:
            if len(code) != 1:
                raise invalid('请指定唯一的参考轮次。')
            token, prior = round_token(db, turn.sid, code[0])
            if args.operation!='reuse' and ((turn.ui_action or {}).get('operation')=='renew' or turn.text.startswith('重新预览参考轮次') or
                                            turn.text.strip(' 。！!') in ('重新冻结参考轮次', '重新预览这个参考轮次')):
                args = args.model_copy(update=dict(grouping=prior['params']['grouping'],
                    edge_mode='purify' if prior.get('refinement')==refs.PURIFICATION else 'sam',
                    cross_acquisition=prior.get('cross_acquisition',False)))
        if args.operation=='reuse':
            if not code:
                raise invalid('请查看参考轮次并指定唯一轮次。')
            verified = validate_round(turn.service,db,turn.sid,token,targets,check=turn.check,preview=True)
            data['token'] = token
            q = refs.qualification(verified)
            samples = verified['examples']
    if args.operation!='reuse':
        catalog_data = read(turn,args.grouping)
        rows = catalog_data['rows']
        samples = selected(turn,rows)
        if not samples and code:
            keys = {r['key'] for r in prior['examples']}
            samples = [r for r in rows if r['key'] in keys]
            if len(samples)!=len(keys):
                raise invalid('原轮次部分参考区域已失效，请重新选择。')
        if not samples and ((turn.ui_action or {}).get('operation')=='use_all' or
                            use_all(turn.text)):
            samples = [r for r in rows if eligible(r)]
        if not samples:
            raise invalid('请在参考样本列表选择可用区域，或指定原轮次重新预览。无参考时仍可使用原始轮廓。')
        if len(samples)>256:
            raise invalid(f'已选 {len(samples)} 个区域，单轮最多 256 个。请缩小范围。')
        if not all(eligible(r) for r in samples):
            raise invalid('所选区域包含测试、已排除或不适用的样本，请先核对用途。')
        req = refs.ReferenceRequest(action='preview',selected=[r['key'] for r in samples],targets=targets,
                grouping=args.grouping,remaining_only=True,cross_acquisition=args.cross_acquisition,edge_mode=args.edge_mode)
        data['sources'] = {r['cube_id'] for r in samples}
        with connect_database(turn.service.database) as db:
            data['stamp'] = stamp(db, project, data['sources'])
        preview = refs.request(turn.service.automatic,targets[0],req,guard=round_guard(turn,data),check=turn.check)
        if not preview['examples']:
            raise invalid(preview['params']['reason'] or '没有合格参考区域。仍可使用原始轮廓。')
        data['request'] = req.model_copy(update=dict(action='freeze',preview=preview['preview']))
        q = preview['qualification']
        exclusions = preview['skipped']
    else:
        exclusions = verified.get('skipped')
    skipped = {r['key']:r['reason'] for r in exclusions or ()}
    exclusion_note = f'质量排除 {len(exclusions)} 个。' if exclusions is not None else '原轮次未记录质量排除数量。'
    kind = 'reuse' if args.operation=='reuse' else 'freeze'
    grouping = verified['params']['grouping'] if kind=='reuse' else args.grouping
    note = (f"已选目标 {len(targets)} 张，合格参考 {q['examples']} 个，"+exclusion_note
            +('核对已登记的实物和批次。' if grouping=='batch' else '核对已登记的实物。')+qualification(q))
    lines = [f"{number(r)} · {r['name']} · {r['image'][:48]} · 实物 {r['object_id'] or '未登记'} · 批次 {r['batch'] or '未登记'}"
             +(' · '+skipped[r['key']] if r['key'] in skipped else '') for r in samples]
    title = '使用参考轮次 '+round_number(data['token']) if kind=='reuse' else '冻结参考轮次'
    turn.state.publish(Review(kind,data,dict(title=title,note=note,lines=lines,total=len(lines))))
    return dict(stage='preview',kind=kind,total=len(samples),target_count=len(targets),
                purification=q['purification'],message=note+'请核对本轮目标与样本。')


def apply(turn,review):
    data = review.data
    if review.kind=='permission':
        def guard(db):
            turn.check()
            project = projects.current(db)
            members = allowed(db,turn.sid)
            check_sources(turn.service, db, turn.sid, data['cubes'], turn.check)
            if data.get('proposed') and refs.test_binding(db, data['proposed'], 'object') != data['use_binding']:
                raise invalid('图片用途或关联组已变化，请重新预览独立测试登记。')
            if (data['project']!=project or not data['cubes']<=members or data['intake']!=turn.intake.get('id')
                    or stamp(db,project,data['cubes'])!=data['stamp']):
                raise invalid('区域内容、登记、批次或权限已改变，请重新预览。')
            return members
        req = data['request']
        result = refs.request(turn.service.automatic,min(data['cubes']),req,guard=guard,check=turn.check)
        revisions = {r['key']:r['revision'] for r in result['rows']}
        turn.state.samples.clear()
        turn.state.chosen_round = None
        return dict(stage='completed',kind='permission',total=len(req.changes),
                    receipt_ref=refs.digest([(c.key,revisions.get(c.key)) for c in req.changes])[:24],
                    message=f'已更新 {len(req.changes)} 个区域的参考登记。原轮次需重新核验，可重新查看参考样本。')
    guard = round_guard(turn,data)
    if review.kind=='freeze':
        result = refs.request(turn.service.automatic,data['targets'][0],data['request'],guard=guard,check=turn.check)
        token = result['preview']
        q = result['qualification']
    else:
        with connect_database(turn.service.database) as db:
            db.execute('BEGIN')
            guard(db)
            token = data['token']
            verified = validate_round(turn.service,db,turn.sid,token,data['targets'],check=turn.check)
            q = refs.qualification(verified)
    store = turn.service.selections
    store.protect(store.get(data['selection'],turn.sid,data['project']),'round')
    turn.state.chosen_round = dict(token=token,selection=data['selection'],mapping=data['mapping'])
    return dict(stage='completed',kind=review.kind,receipt_ref=round_number(token),total=q['examples'],
                purification=q['purification'],
                message=('已冻结并选择' if review.kind=='freeze' else '已选择')+'轮次 '+round_number(token)+'。'
                        +qualification(q)+'未启动自动标注。')


def selected_round(service,sid,selection_ref,*,check=lambda:None,candidate=None):
    """Revalidate a session choice at point of use. It conveys no permission to start."""
    with LOCK:
        chosen = session_state(service,sid).chosen_round
    with connect_database(service.database) as db:
        db.execute('BEGIN')
        if candidate is not None:
            from .annotation_selection import resolve_selection
            if not chosen:
                raise invalid('请先选择适用的参考轮次。')
            original, _ = resolve_selection(db, service.selections, sid, chosen['selection'], check=check)
            if candidate.members != original.members:
                raise invalid('本次可执行范围与参考目标不符，请重新预览轮次。')
            ref, targets = candidate.ref, [cube for cube, _ in candidate.members]
        else:
            ref, targets = scope_ref(db, service, sid, check, required=True)
        if (not chosen or ref!=selection_ref or not candidate and ref!=chosen['selection'] and
                not same_selection(db,service.selections,sid,chosen['selection'],ref,check)
                or mapping_stamp(db,targets)!=chosen['mapping']):
            raise invalid('未选择适用的参考轮次，或目标和映射已变化。')
        data = validate_round(service,db,sid,chosen['token'],targets,check=check)
        check()
        if session_state(service,sid).chosen_round is not chosen:
            raise invalid('参考轮次已更换，请重新预览。')
        return dict(reference_id=chosen['token'],qualification=refs.qualification(data),target_count=len(targets),
                    objects=len({declared(r) for r in data['examples']}-{''}))
