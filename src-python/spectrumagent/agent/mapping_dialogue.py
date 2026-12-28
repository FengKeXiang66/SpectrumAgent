"""Incremental changes against the live editor plan. No project label mutations."""
from collections import Counter
import json
import re

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.folders import norm
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.annotation.mapping import MappingPlan, Merge, Override, problem
from spectrumagent.annotation.mapping_tables import role
from spectrumagent.annotation.mapping_store import Scope, current_preview
from spectrumagent.data import DataError
from .annotation_dialogue import full_batch, mapping_request
from .annotation_selection import invalid
from .mapping_tools import _directory_targets, clean
from .intake_support import FOLDER_LABELS

REASONS = dict(unmatched='未匹配', missing='空值或未知', multiple='多值', conflict='冲突',
               invalid='无效', uncertain='待核对', excluded='排除', protected='人工设置失效')


def mentioned(text, candidates):
    """Match complete identifiers and prefer the longest overlapping name."""
    text = norm(text)
    spans = []
    for name in {norm(n) for n in candidates if n}:
        if not name:
            continue
        left = r'(?<![a-z0-9_])' if re.match('[a-z0-9_]',name) else ''
        right = r'(?![a-z0-9_])' if re.search('[a-z0-9_]$',name) else ''
        for match in re.finditer(left+re.escape(name)+right,text):
            spans.append((match.start(),match.end(),name))
    chosen = []
    for start,end,name in sorted(spans,key=lambda item:item[0]-item[1]):
        if any(a<=start and b>=end for a,b,_ in chosen):
            continue
        if any(a<end and b>start for a,b,_ in chosen):
            raise invalid('类别名称有重叠，请分隔列出完整类别名称。')
        chosen.append((start,end,name))
    return {name for _,_,name in chosen}


def seed(scope,sid,database):
    live = current_preview(database,scope.project,sid,scope.intake)
    if live:
        return MappingPlan.model_validate(live.plan)
    prior = scope.state.get('mapping_plan')
    if scope.latest:
        config = json.loads(scope.latest[3])
        if config.get('proposal') == scope.state.get('mapping_revision'):
            prior = None if scope.latest[1] else config['plan']
    return MappingPlan.model_validate(prior) if prior else scope.suggest()


def choose_basis(turn,scope,old,goal):
    if goal=='directory':
        return MappingPlan()
    if not scope.tables and goal in ('table','material','category','code','sheet'):
        raise invalid('本批没有可核实的对应表。可以按文件夹名称设置预期，或手动创建标签。')
    if goal=='sheet':
        if not old.table:
            raise invalid('请先指定对应表。')
        sheets = scope.table(old.table,old.sheet).sheets
        found = [s for s in sheets if s!=old.sheet and s in turn.text]
        if not found and len(sheets)==2:
            found = [s for s in sheets if s!=old.sheet]
        if len(found)!=1:
            raise invalid('请选择工作表。'+'、'.join(clean(s) for s in sheets[:8]))
        return scope.suggest(old.table,found[0])
    if goal in ('material','category','code'):
        selected = old if old.table else scope.suggest(goal=goal)
        columns = scope.table(selected.table,selected.sheet).columns(selected.header,selected.height)
        matches = [i for i,n in enumerate(columns,1) if role(n)==('key' if goal=='code' else goal)]
        if len(matches)!=1:
            raise invalid('没有唯一匹配的分类字段，请在映射详情中选择列。')
        return selected.model_copy(update={'target':matches[0]})
    if goal == 'file':
        from spectrumagent.annotation.mapping import Rule
        return MappingPlan(rule=Rule(source='file'))
    if goal == 'table':
        matches = [ref for ref, path in scope.tables.items() if path.name in turn.text]
        if not matches and len(scope.tables) == 1:
            matches = list(scope.tables)
        if len(matches) == 1:
            return scope.suggest(matches[0])
        raise invalid('请在映射详情中指定唯一的对应表。')
    raise invalid('请指定按目录名、文件名或对应表的哪个字段设置预期类别。')


def view(turn,args,rows):
    names = {norm(n) for n in args.names}
    def include(row):
        if names and norm(row['name'] or row['raw']) not in names:
            return False
        if args.status=='issues':
            return row['status'] not in ('mapped','excluded')
        if args.status=='multiple_conflict':
            return row['status'] in ('multiple','conflict')
        return not args.status or args.status==row['status']
    found = [r for r in rows if include(r)]
    counts = Counter(r['name'] or REASONS.get(r['status'],'未确定') for r in found)
    groups = Counter((r['directory'],r['group'],r['name'] or REASONS.get(r['status'],'未确定')) for r in found)
    start = (args.page-1)*6
    page = list(groups.items())[start:start+6]
    turn.state.view = dict(tool='mapping.plan',args=args.model_dump(),groups=list({k[1] for k,n in page}))
    message = (f'只读筛选，共 {len(found)} 张，{len(groups)} 项。'
               +'、'.join(f'{clean(k)} {v} 张' for k,v in counts.most_common(8))
               +f'\n第 {args.page} 页\n'+'\n'.join(f'{clean(d)}（{ref}）· {clean(n)} {count} 张'
                                                    for (d,ref,n),count in page))
    if start+6<len(groups):
        message += '\n可回复“下一页”。'
    return dict(stage='view',kind='mapping',total=len(found),message=message)


def edit(turn,scope,old,args,rows):
    op,text = args.operation,turn.text
    reset_all = op=='reset'
    if op=='reset':
        if not re.search('完整重置|全部重置|重置.*方案',text):
            raise invalid('请说明要取消合并、恢复全部类别、清除人工覆盖，还是完整重置方案。')
        base = scope.suggest()
        if scope.basis(base)!=old.basis:
            return base
        old = base.model_copy(update=dict(basis=old.basis,overrides=old.overrides))
        op = 'automatic'
    if op=='undo':
        if not turn.state.previous:
            raise invalid('没有可恢复的上一步预览。已保存映射可在接入卡中查看或撤销。')
        prior = MappingPlan.model_validate(turn.state.previous[-1])
        if scope.basis(prior)!=prior.basis:
            raise invalid('原方案的来源或范围已改变，请重新预览。')
        if '合并' in text and prior.merge==old.merge:
            raise invalid('上一步并未修改合并。请说明要恢复的原类别。')
        return prior
    if op=='basis':
        selected = choose_basis(turn,scope,old,args.basis)
        basis = scope.basis(selected)
        # Use a directory override only on an explicit user request. Discovery
        # still treats sample numbers as ambiguous. Preserve edits and exclusions.
        if args.basis=='directory' and FOLDER_LABELS.fullmatch(text.strip(' 。！!')):
            base = old if basis==old.basis else selected.model_copy(update=dict(basis=basis))
            overrides = {o.ref:o for o in base.overrides}
            protected = {i.group for i in scope.items if i.cube in scope.protected or i.ref in overrides}
            for item in scope.items:
                name = item.folder(0)
                if (name.isdecimal() and len(name)<=100 and item.group not in protected
                        and item.group not in overrides and not base.keep and not base.merge):
                    overrides[item.group] = Override(ref=item.group,basis=basis,name=name)
            if len(overrides)>1000:
                raise invalid('目录过多，请分批设置标签。')
            return base.model_copy(update=dict(overrides=list(overrides.values())))
        if basis==old.basis:
            return old
        return selected.model_copy(update=dict(basis=basis,overrides=[],merge=[],keep=[],unresolved='review'))
    if op in ('skip','review'):
        if op=='skip' and (not re.search('跳过|略过',text) or re.search('不(?:再|要|用|应|能)?(?:跳过|略过)|别跳过|别略过|取消|保留|[?？]',text)):
            raise invalid('未启用跳过。请说明未知项目需要保留还是跳过。')
        return old.model_copy(update={'unresolved':op})
    if op in ('exclude','correct','restore','automatic'):
        if op=='exclude' and ('排除' not in text or re.search('不(?:再|要|用|应|能)?排除|别排除|取消|撤销|恢复|[?？]',text)):
            raise invalid('未排除目录，请明确需要调整的目录和操作。')
        overrides = {o.ref:o for o in old.overrides}
        # A label on the right of “这个目录应该是 …” can itself be the
        # name of an unrelated directory. Never select it as the source.
        source = text
        if op=='correct' and args.name and args.name in text:
            source = text.rsplit(args.name,1)[0]
        targets,question = _directory_targets(scope.items,source)
        if question:
            raise invalid(question)
        if op=='automatic':
            if not targets and not reset_all and re.search('目录|文件夹|这个|该项',text):
                options = turn.state.view.get('groups',[])
                if len(options)!=1:
                    raise invalid('请注明要恢复自动识别的唯一目录。')
                targets = set(options)
            if not targets:
                targets = {o.ref for o in old.overrides if reset_all or not o.exclude}
                targets |= {r['ref'] for r in rows if r['manual'] and (reset_all or r['status']!='excluded')}
            if not reset_all and any(overrides.get(ref) and overrides[ref].exclude for ref in targets):
                raise invalid('该目录已明确排除。如需恢复，请先取消排除。')
        elif not targets:
            options = turn.state.view.get('groups',[])
            if op=='restore':
                options = [o.ref for o in old.overrides if o.exclude]
            if len(options)==1 and (op=='restore' or re.search('这个|该目录|此目录',text)):
                targets = set(options)
            elif len({r['group'] for r in rows})==1 and re.search('这个|该目录|此目录',text):
                targets = {rows[0]['group']}
            else:
                raise invalid('请指定唯一相对目录名或目录引用，其他设置保留。')
        for ref in targets:
            if op=='correct' and (not args.name or args.name not in text or problem(args.name)):
                raise invalid('请明确提供要改成的单一类别。')
            if op=='restore' and not (overrides.get(ref) and overrides[ref].exclude):
                raise invalid('请指定已排除的目录。')
            overrides[ref] = Override(ref=ref,basis=old.basis,exclude=op=='exclude',
                                      name=args.name if op=='correct' else None,reset=op in ('restore','automatic'))
        return old.model_copy(update=dict(overrides=list(overrides.values())))
    if op=='all':
        return old.model_copy(update=dict(keep=[]))
    names = args.names
    if not names and '这些' in text:
        names = turn.state.view.get('args',{}).get('names') or old.keep
    raw = {norm(r['raw']):r['raw'].strip() for r in rows if r['raw'] and not problem(r['raw'],True)}
    merges = {norm(m.raw):m for m in old.merge}
    if op in ('keep','add'):
        actual = {norm(r['name']):r['name'] for r in rows if r['name']}
        actual.update({norm(m.name):m.name for m in old.merge})
        if not names or any(norm(n) not in raw and norm(n) not in actual for n in names):
            raise invalid('请指定本批已有的明确单一类别。')
        if op=='add' and not old.keep:
            raise invalid('当前没有类别限制，请指定要保留的类别。')
        values = [merges[norm(n)].name if norm(n) in merges else actual.get(norm(n),n) for n in names]
        return old.model_copy(update=dict(keep=list(dict.fromkeys((old.keep if op=='add' else [])+values))))
    if op not in ('merge','unmerge'):
        raise invalid('请明确需要调整哪一项。')
    if op=='merge':
        if not names or not args.name or args.name not in text or problem(args.name):
            raise invalid('请提供原类别和一个新的合并名称。')
        for n in names:
            if norm(n) not in raw:
                raise invalid('无法识别原始单一类别，请核对原字段名称。')
            merges[norm(n)] = Merge(raw=raw[norm(n)],name=args.name)
    else:
        removing = {norm(n) for n in names}
        if not removing and not re.search(r'原始?字段|原始名称|全部|所有|取消合并',text):
            raise invalid('请说明要恢复的原类别，或明确恢复全部原始字段名称。')
        if removing and not removing <= set(merges):
            raise invalid('请提供要恢复的原始类别名称。')
        merges = {k:v for k,v in merges.items() if removing and k not in removing}
    # keep matches the resulting names. Translate through the original values
    # so renaming and reverting a kept class does not silently drop it.
    kept = {norm(k) for k in old.keep}
    before = {norm(m.raw):m.name for m in old.merge}
    after = {k:m.name for k,m in merges.items()}
    updated = [after.get(k,n) for k,n in raw.items() if norm(before.get(k,n)) in kept]
    retained = {norm(n) for n in updated}
    if any(norm(before.get(k,n)) not in kept and norm(after.get(k,n)) in retained for k,n in raw.items()):
        raise invalid('合并会把其他类别带入本次范围。请先明确调整保留类别。')
    if kept and not updated:
        raise invalid('调整后原筛选无法可靠保留，请先核对类别。')
    return old.model_copy(update=dict(merge=list(merges.values()),keep=list(dict.fromkeys(updated))))


def plan(turn,args):
    from spectrumagent.api.annotations import MappingRequest
    from .authorization import annotation_text, explicit_scope
    if turn.machine.tools.work or not turn.intake.get('imported_ids') or turn.intake.get('mode')!='unlabeled':
        raise invalid('批次映射需要全局会话中已导入的未标注批次。手动创建项目标签可单独进行。')
    if args.operation=='clarify':
        raise invalid('请明确分类依据或需要调整的类别。')
    direct = annotation_text(turn.text)
    if args.operation!='view':
        scope_name = explicit_scope(direct)
        if not direct.strip() or scope_name in ('current','page'):
            raise invalid('映射只能预览整个导入批次，请明确要处理的批次。')
        if scope_name=='chosen' and not turn.memory.get('annotation_chosen'):
            raise invalid('请先明确选择图片，不能用浏览结果代替已选范围。')
        if scope_name=='matches':
            displayed = turn.memory.get('annotation_selection') or {}
            chosen = turn.memory.get('annotation_chosen') or {}
            if not displayed or chosen and displayed['selection_ref']!=chosen['selection_ref']:
                raise invalid('请先选择全部匹配结果，再核对是否为完整导入批次。')
    if re.search(r'只看|仅查看|看看|查看|显示|查询|列出|有哪些|多少|[?？]',turn.text) and args.operation!='view':
        raise invalid('本次只查看。请指定类别或异常类型。')
    if (args.scope in ('subset','project') or re.search(
            r'本页|当前页|部分图片|(?:前|后|第|仅|只).{1,6}张|这些图|仅.*目录|只.*(?:文件夹|目录|图片)|整个项目|全项目|'
            r'(?<![A-Za-z0-9])D\d+(?![A-Za-z0-9])',turn.text,re.I)) and args.operation!='view':
        raise invalid('映射仅支持当前完整导入批次，不能扩大所选图片、目录或项目范围。')
    if (args.scope=='selection' or re.search('当前选择|选中|所选|刚才查询|匹配结果',turn.text)) and not (
            turn.memory.get('annotation_chosen') or turn.memory.get('annotation_selection')):
        raise invalid('请先重新查询并明确选择目标图片。')
    if args.operation not in ('view','review','restore','unmerge','undo') and re.search(
            r'不要|不用|禁止|先别|取消|不想|别再|暂不|不处理',turn.text):
        raise invalid('已保留原设置。请说明希望调整的项目。')
    store = LabelStore(turn.service.database)
    intake = turn.intake['id']
    with connect_database(store.database) as db:
        db.execute('BEGIN')
        project = projects.current(db)
        if turn.intake.get('label_project_id',project)!=project:
            raise projects.denied()
        # Session activation retires all image selections, including when a
        # user simply reopens the app. Only a new, explicit full-intake preview
        # may start here. Subsets, pending edits and old confirmations stay closed.
        turn.fresh_batch = bool(args.operation=='basis' and args.basis=='directory'
            and turn.intake.get('stage')=='imported' and turn.memory.get('annotation_scope_expired')
            and not turn.memory.get('annotation_chosen') and not turn.memory.get('annotation_selection')
            and FOLDER_LABELS.fullmatch(turn.text.strip(' 。！!')))
        full_batch(db,turn.service,turn.sid,turn.intake,turn.check,preview=turn)
        scope = Scope(db,store,project,turn.sid,intake,turn.check)
    try:
        old = seed(scope,turn.sid,store.database)
        config,rows,stats,_ = scope.run(old)
    except DataError:
        turn.check()
        if args.operation!='basis' or args.basis!='directory':
            raise
        config,rows,stats,_ = scope.run(MappingPlan())
    old = MappingPlan.model_validate(config['plan'])
    if args.operation in ('view','keep','add','merge','unmerge'):
        known = turn.state.view.get('args',{}).get('names') or old.keep
        candidates = {r[k] for r in rows for k in ('name','raw') if r[k]} | {m.name for m in old.merge}
        source = turn.text.rsplit(args.name,1)[0] if args.operation=='merge' and args.name else turn.text
        allowed = mentioned(source,candidates)
        if args.names and '这些' in source and not allowed:
            allowed = {norm(n) for n in known}
        if {norm(n) for n in args.names}!=allowed:
            raise invalid('请明确指定要调整的原始类别，其他设置保留。')
        if args.operation=='unmerge' and not args.names and not re.fullmatch(
                r'(?:请|帮我)?(?:取消(?:刚才的|所有|全部)?合并|恢复(?:全部|所有)?(?:原始?字段(?:名称)?|原始名称))[。！! ]*',source):
            raise invalid('请列出需要恢复的原始类别，或明确恢复全部原始字段。')
    if args.operation=='view':
        return view(turn,args,rows)
    if (stats['detached'] or stats['basis_changed']) and args.operation not in ('reset','basis'):
        raise invalid('原依据或来源已变化，请重新指定分类依据并核对人工设置。')
    new = MappingPlan.model_validate(edit(turn,scope,old,args,rows).model_dump())
    _,changed,_,_ = scope.run(new)
    affected = sum(any(a[k]!=b[k] for k in ('status','handling','name','manual')) for a,b in zip(rows,changed))
    turn.state.mapping_paused = False
    previous = list(turn.state.previous)
    result = mapping_request(turn.service,store,MappingRequest(project_id=project,session_id=turn.sid,
        intake_id=intake,action='preview',plan=new.model_dump()),check=turn.check, staged=turn)
    if args.operation=='undo':
        turn.state.previous = previous[:-1]
    elif turn.state.previous==previous and new!=old:
        turn.state.previous = (previous+[old.model_dump()])[-8:]
    turn.state.view.clear()
    stats = result['stats']
    basis = clean(result['inspection']['fields'][new.target-1]['name']) if new.table else (
        '文件名' if new.rule.source=='file' else '目录名')
    note = '请核对人工设置。' if turn.state.pending.card['manual'] else '核对后可说“确认设置标签”。'
    if not stats['matched']:
        note = '没有匹配的类别，请调整分类方式。'
    elif stats['pending']:
        note = f"另有 {stats['pending']} 张待核对。" + note
    return dict(stage='preview',kind='mapping',basis_name=basis,total=stats['total'],matched=stats['matched'],
        pending=stats['pending'],affected=affected,
        message=(f"按{basis}预览：{len(result['categories'])} 个标签，匹配 {stats['matched']} 张。" + note))
