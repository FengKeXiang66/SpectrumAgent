"""Scalar, paged observations of the gallery. No implicit canvas or write target."""
from collections import Counter
import json
from pathlib import Path
import re

from backend.database import connect_database
from .annotation_selection import invalid, read_rows, resolve_selection
from .mapping_tools import clean
from .tool_context import owner_session, request_control, selection_store


FLAGS = ('status','risk','available','needs_review','incomplete','deferred','has_saved_version',
         'preparation_status')
FILTERS = (*FLAGS,'directory','directory_ref','expected','detected','all_same_name')


def _directory(value):
    value = value.strip().replace('\\','/').replace('／','/')
    if ':' in value or any(p in ('','.','..') for p in value.split('/')):
        raise invalid('请使用登记目录的相对名称或目录引用')
    return value.casefold()


def _directories(rows, args, scope):
    if not args.directory:
        return ({args.directory_ref} if args.directory_ref else None), None
    query = _directory(args.directory)
    matches = {}
    for row in rows:
        name = row['directory']
        if name.casefold() == query or name.casefold().endswith('/'+query):
            ref = row['directory_ref']
            matches.setdefault(ref, [name,0])[1] += 1
    if len(matches) < 2 or args.all_same_name:
        return set(matches), None
    page = args.page or 1
    start = (page-1)*5
    options = sorted(matches.items(), key=lambda item:(item[1][0].casefold(),item[0]))[start:start+5]
    if not options:
        raise invalid('没有该页同名目录')
    result = dict(scope=scope, ambiguous=True, directory_count=len(matches), page=page,
                  page_count=len(options), has_more=start+len(options)<len(matches),
                  clarification='请选择一个目录或明确选择全部同名目录，当前尚未合并或选择图片')
    for i,(ref,(name,count)) in enumerate(options,1):
        result[f'directory_{i}'] = clean(name)
        result[f'directory_{i}_ref'] = ref
        result[f'directory_{i}_count'] = count
    return None, result


def _matches(row, args, directories):
    if directories is not None and row['directory_ref'] not in directories:
        return False
    if any(getattr(args,k) is not None and getattr(args,k) != row[k] for k in FLAGS):
        return False
    expected = (row['folder'] or {}).get('name','')
    if args.expected and expected.casefold() != args.expected.strip().casefold():
        return False
    if args.detected and not any(b.casefold() == args.detected.strip().casefold()
            and (not args.expected or a.casefold() == args.expected.strip().casefold())
            for a,b in row['conflicts']):
        return False
    return True


def _names(db, rows):
    from spectrumagent import projects
    ids = json.dumps([r['cube_id'] for r in rows])
    return {cube: clean(Path(str(header or '')).stem)[:40] for cube,header in db.execute("""
        SELECT id,CASE WHEN json_valid(payload) THEN json_extract(payload,'$.header_path') END FROM dataset_registry
        WHERE project_id=? AND id IN (SELECT value FROM json_each(?))""",(projects.current(db),ids))}


def _summary(db, item, rows, args):
    page, size = item.page, item.page_size
    visible = rows[(page-1)*size:page*size]
    counts, reasons, groups, pairs = Counter(), Counter(), Counter(), Counter()
    directories = {}
    for row in rows:
        state, risk = row['status'], row['risk']
        counts[state] += 1
        if risk:
            counts[risk] += 1
        for key in ('needs_review','deferred','incomplete','available','has_saved_version'):
            counts[key] += int(row[key])
        pairs.update(tuple(pair) for pair in row['conflicts'])
        if risk in ('mixed','conflict','unverified'):
            groups[row['directory_ref']] += 1
            directories[row['directory_ref']] = row['directory']
        reason = row['reason'] or {'whole':'尚需整图核查','empty':'未检出目标','failed':'准备失败',
            'stale':'来源失效','legacy':'旧任务待核查','draft':'人工草稿待保存',
            'pending':'稍后处理' if row['deferred'] else '待核查候选'}.get(state,'')
        if reason:
            reasons[reason] += 1
    total = len(rows)
    description = ' · '.join(f'{key}={clean(value)}' for key,value in item.filters[-6:])
    result = dict(scope=item.origin.description, scope_kind=item.origin.kind, selection_ref=item.ref,
                  description=description[:160] or item.origin.description,
                  parent_ref=item.parent, choice=item.choice, total_count=total, page=page,
                  page_size=size, page_count=len(visible), total_pages=(total+size-1)//size,
                  has_more=page*size<total, previous_page=page-1 if page>1 else None,
                  next_page=page+1 if page*size<total else None,
                  ambiguous=not item.choice and total>len(visible), empty=not total,
                  candidate_count=sum(r['candidate_count'] for r in rows),
                  pending_candidate_count=sum(r['pending'] for r in rows),
                  unsaved=total-counts['saved'], without_saved_version_count=total-counts['has_saved_version'],
                  unavailable_count=total-counts['available'], preparation_limit=1000, save_limit=1000,
                  exceeds_batch_limit=total>1000, expires_at=int(item.expires),
                  basis='按图片去重。主要风险互斥，可用性和历史保存版本单列。仅供查询，不授权操作')
    if item.origin.kind == 'preparation':
        result['preparation_ref'] = item.origin.source
    if not total:
        result['notice'] = '没有匹配图片，停止操作，不得回退到其他范围'
    elif result['ambiguous']:
        result['notice'] = '后续指代不明确时请确认当前页、全部结果或指定成员'
    for key in ('saved','needs_review','mixed','conflict','unverified','verified','incomplete','available',
                'has_saved_version','deferred','new','whole','checked','draft','failed','empty','no_target',
                'processing','canceled','skipped','stale','legacy','pending'):
        result[key+'_count'] = counts[key]
    examples = sorted((r for r in rows if r['needs_review'] and (
        not args.example_risk or r['risk']==args.example_risk)),key=lambda r:r['priority'])[:5]
    names = _names(db,visible+examples)
    for i,row in enumerate(visible,1):
        prefix = f'item_{i}_'
        for key in ('cube_id','directory_ref','status','risk','available','has_saved_version','needs_review'):
            result[prefix+key] = row[key]
        for key in ('availability_reason','preparation_status'):
            if row[key]:
                result[prefix+key] = row[key]
        result[prefix+'name'] = names[row['cube_id']]
        result[prefix+'directory'] = clean(row['directory'])[:56]
        result[prefix+'expected'] = clean((row['folder'] or {}).get('name',''))[:32]
    # Optional compatibility observations come after the complete page.
    for prefix,counter in [('directory',groups),('conflict_pair',pairs),('reason',reasons)]:
        for i,(key,n) in enumerate(counter.most_common(5),1):
            if prefix == 'directory':
                label = clean(directories[key])[:56]
                result[f'directory_{i}_ref'] = key
            else:
                label = ' → '.join(clean(v)[:36] for v in key) if isinstance(key,tuple) else clean(key)[:72]
            result[f'{prefix}_{i}'] = label
            result[f'{prefix}_{i}_count'] = n
    for i,row in enumerate(examples,1):
        result[f'example_{i}_cube_id'] = row['cube_id']
        result[f'example_{i}_data'] = ' · '.join((names[row['cube_id']],clean(row['directory'])[:40],
                                                row['directory_ref'],row['risk'] or row['status']))
    compact_fields = iter(('availability_reason','directory','expected','name'))
    while len(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()) > 8192:
        key = next((k for k in reversed(result) if re.match(r'(example|directory|conflict_pair|reason)_\d+',k)),None)
        if not key:
            # Keep IDs, directory references and states for the complete page.
            field = next(compact_fields,None)
            if not field:
                raise invalid('本页摘要过长，请缩小每页图片数量')
            for i in range(1,len(visible)+1):
                key = f'item_{i}_'+field
                if key in result:
                    if field == 'availability_reason':
                        result.pop(key)
                    else:
                        result[key] = result[key][:12]
            result['truncated'] = True
            continue
        prefix = re.match(r'\w+?_\d+',key)[0]
        result = {k:v for k,v in result.items() if k!=prefix and not k.startswith(prefix+'_')}
        result['truncated'] = True
    return result


def aggregate(database, args):
    session, store = owner_session.get(), selection_store.get()
    if not session or not store:
        raise invalid()
    control = request_control.get()
    check = control.check if control else lambda: None
    with connect_database(database) as db:
        db.execute('BEGIN')
        check()
        requested = args.member_ids or None
        if args.select == 'current':
            record = db.execute('SELECT context_json FROM agent_session WHERE id=?',(session,)).fetchone()
            current = json.loads(record[0]).get('selected_cube_id') if record else None
            if not current:
                raise invalid('没有当前图片，请先明确图片')
            requested = [current]
        parent = None
        if args.selection_ref:
            parent, rows = resolve_selection(db,store,session,args.selection_ref,require_choice=False,check=check)
            origin = parent.origin
            if args.select == 'page':
                requested = [cube for cube,_ in parent.page_members]
            if requested is not None:
                by_id = {r['cube_id']:r for r in rows}
                if not set(requested).issubset(by_id):
                    raise invalid('所选图片不在原范围内')
                rows = [by_id[cube] for cube in requested]
        else:
            origin, rows = read_rows(db,session,kind=args.scope,preparation_ref=args.preparation_ref,
                                     requested=requested,check=check)
        if args.preparation_status and origin.kind != 'preparation':
            raise invalid('请指定准备任务范围')
        directories, ambiguity = _directories(rows,args,origin.description)
        if ambiguity:
            return ambiguity
        filters = tuple((k,getattr(args,k)) for k in FILTERS if getattr(args,k) is not None
                        and (k != 'all_same_name' or args.all_same_name))
        if filters:
            rows = [r for r in rows if _matches(r,args,directories)]
        if args.select and not rows:
            raise invalid('当前范围为空，无法选择图片')
        browsing = parent and not filters and not args.select
        page = args.page or (parent.page if browsing and not args.page_size else 1)
        size = args.page_size or (parent.page_size if parent else 5)
        check()
        item = store.freeze(origin,rows,filters=((parent.filters if parent else ()) + filters)[-32:],
                            parent=parent,choice=parent.choice if browsing else args.select,
                            page=page,page_size=size)
        if args.select:
            store.pin(item)
        return dict(_summary(db,item,rows,args),browse_only=not bool(args.select))
