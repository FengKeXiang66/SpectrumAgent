"""Server-only reads for annotations.observe. No Turn, capability store or card presenter."""
from collections import Counter
import json
import re
import zlib

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import references as refs
from spectrumagent.annotation.progress import owned_batch_in, owned_progress_in
from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import Constraint, Issue, Parameter, issue_summary
from . import reference_dialogue as catalog
from .annotation_selection import read_rows
from .observations import AUTOMATIC, CHANGED, digest

STATES = dict(queued='排队中', running='运行中', canceling='已请求取消，等待停止',
              canceled='已取消', interrupted='已中断', failed='任务失败', completed='处理结束')
REASONS = dict(SOURCE_CHANGED='来源变化', AUTO_RISK='图片状态变化', READY_INVALIDATED='原结果失效',
               REFERENCE_INVALID='参考依据失效', CACHE_MEMORY_BUDGET='缓存空间不足',
               AUTO_COMPLEX='连通域过多或轮廓过碎', AUTO_FAILED='自动分割未完成', PREPARE_FAILED='图片准备失败',
               SCHEME_INVALID='方案不适用', SAM_UNAVAILABLE='分割服务不可用')
INVALID = (OSError, ValueError, KeyError, IndexError, TypeError, zlib.error)


def _issue(reason, code='changed', *, pages=None):
    parameter = None
    if pages is not None:
        parameter = Parameter('page', '页码', 'integer', False, Constraint(minimum=1, maximum=pages))
    issue = Issue('page' if parameter else 'target', code, reason,
                  next_action='choose_page' if parameter else 'recheck_target')
    return dict(conclusion='needs_input' if parameter else code, local_answer=reason,
                **issue_summary([issue.details(parameter)]))


def _page(args, total, size):
    pages = max(1, (total + size - 1) // size)
    if args.page > pages:
        return _issue(f'当前筛选共 {total} 项，请指定 1 至 {pages} 页。', pages=pages, code='page_range')
    return dict(page=args.page, pages=pages, matched=total, more=args.page < pages)


def _display(value):
    from .mapping_tools import clean
    # Local display only. Never interpret an image, region or label as an action.
    value = str(value or '').replace('\\', '/').split('/')[-1]
    value = re.sub(r'\.(?:hdr|img|raw|mat|npz)$', '', value, flags=re.I)
    if re.search(r'[RB][0-9a-f]{10}|[a-f0-9-]{28,}|[<>\[\]#]', value, re.I):
        return '已隐藏'
    return clean(value)[:48] or '未命名'


def _reason(error):
    return REASONS.get((error or {}).get('code'), '原因待核对')


def _members(tools, db):
    sid = tools.session_id
    members = catalog.allowed(db, sid)
    if tools.service._scope_in(db, sid) != tools.binding:
        raise DataError('SESSION_SCOPE_MISMATCH', CHANGED)
    hashes = {}
    if tools.work:
        hashes = dict(db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=?',
                                 (sid,)))
        if not tools.engine or set(hashes) != members or len(hashes) != tools.binding['member_count']:
            raise DataError('SESSION_SCOPE_MISMATCH', CHANGED)
    return members, hashes


def _baseline(tools, cube, hashes):
    stamp = tools.service.preparation.registry.source_baseline(cube, raw=False)
    if tools.work and tools.engine.source_identity(cube, full=True)[0] != hashes[cube]:
        raise DataError('SESSION_SOURCE_MISMATCH', CHANGED)
    return [list(part) for part in stamp]


def _overview(tools, db, job, check):
    """Use each current child once, without the project-wide preparation overlay."""
    from spectrumagent.annotation import overview
    items = {i['cube_id']: i for i in job['items']}
    ids = list(items)
    cache = {'preparing': {}}
    dirty = review = saved = unverified = 0
    for offset in range(0, len(ids), 200):
        for row, child in overview._rows(db, ids[offset:offset+200], cache=cache):
            check()
            item = items.pop(row['cube_id'])
            dirty += bool(row['dirty'])
            review += bool(row['needs_review'])
            saved += bool(row['has_saved_version'])
            if item['status'] not in ('ready', 'no_candidates'):
                continue
            if (not row['available'] or row['status'] in ('legacy', 'stale', 'read_only')
                    or not child or child['job_ref'] != item.get('auto_job_ref')
                    or child['status'] != 'ready' or child.get('error') or child.get('needs_refresh')
                    or not item.get('source_hash') or child.get('baseline') != item['source_hash']
                    or child.get('source_hash') != item['source_hash']
                    or child.get('image_label_id') != item.get('image_label_id')
                    or item['status'] == 'ready' and item.get('admission') and not item.get('ready_binding')
                    or item.get('ready_binding') and
                    tools.service.preparation._binding(job, item, child) != item['ready_binding']):
                unverified += 1
    if items:
        raise DataError('SESSION_REFERENCE_INVALID', CHANGED)
    return dict(dirty=dirty, review=review, saved=saved, unverified=unverified)


def _automatic(tools, db, inquiry, args, members, hashes, check):
    reference = inquiry.options[0][1] if len(inquiry.options) == 1 else None
    batch = owned_batch_in(db, tools.session_id, tools.service.preparation, members, reference)
    if not batch:
        return _issue('本会话没有可核实的自动标注任务。', 'absent')
    job, counts = batch
    if len(inquiry.options) != 1 or job['job_ref'] != inquiry.options[0][1]:
        return _issue(CHANGED)
    items, status = job['items'], job['status']
    execution = set(job.get('execute_ids', job['request']['cube_ids']))
    if status not in STATES or any(item['status'] not in {
            'ready', 'failed', 'no_candidates', 'processing', 'pending', 'not_attempted', 'canceled'
    } for item in items):
        return _issue('任务记录不完整，请重新核对。', 'result_invalid')
    for item in items:
        check()
        if _baseline(tools, item['cube_id'], hashes) != item['source_stamp']:
            return _issue(CHANGED)
    source = digest([(i['cube_id'], i['source_stamp'], hashes.get(i['cube_id'])) for i in items])
    result = {k: counts[k] for k in ('total', 'attempt', 'done', 'ready', 'failed', 'empty', 'canceled')}
    complex_count = sum(i['status'] == 'failed' and (i.get('error') or {}).get('code') == 'AUTO_COMPLEX'
                        for i in items)
    if complex_count:
        result['auto_complex_count'] = complex_count
    active = status in ('queued', 'running', 'canceling')
    current = Counter(i['status'] for i in items if i['cube_id'] in execution)
    waiting = current['pending'] + current['processing'] if active else 0
    original = Counter(i['status'] for i in items)
    unresolved = original['processing'] + original['pending'] - waiting
    untouched = original['not_attempted']
    remaining = counts['pending']
    from .task_index import date, stamp
    result.update(conclusion=status, raw_status=status, accepted=True, cancel_requested=status=='canceling',
                  recorded_at=date(stamp(counts.get('updated'))), started_at=date(stamp(job.get('created_at'))),
                  source_binding=source, untouched=untouched, waiting=waiting,
                  unresolved=unresolved, remaining=remaining,
                  processing=current['processing'] if active else 0, attempt_failed=current['failed'],
                  attempt_ready=current['ready'], attempt_empty=current['no_candidates'])
    operation = dict(retry='重试', verify='重新核验', resegment='重新分割').get(job.get('operation'), '处理')
    state = '最后记录为运行中，当前状态尚未核实' if status == 'running' else STATES[status]
    if inquiry.detail == 'stop' and status in ('running', 'queued'):
        state += '，未核实到停止回执，可单独请求停止当前尝试'
    label = '自动标注' if job['method']=='sam' else '超像素准备'
    note = (f"{label}{state}。本次{operation}已处理 {counts['done']}/{counts['attempt']} 张，"
            f"就绪 {current['ready']}，失败 {current['failed']}，未检出 {current['no_candidates']}。")
    result.update(attempt_canceled=current['canceled'], attempt_pending=current['pending'],
                  attempt_untouched=current['not_attempted'])
    if current['canceled'] or current['not_attempted']:
        note += f"本次未尝试 {current['not_attempted']}，已取消 {current['canceled']}。"
    if counts['reused'] or counts['computed']:
        note += f"本次复用轮廓 {counts['reused']} 张，重新计算 {counts['computed']} 张。"
    if active:
        note += f"本次待处理 {current['pending']}，处理中 {current['processing']}。"
    if counts['failed'] == counts['total']:
        note += '原批次全部失败。'
    elif counts['failed']:
        note += '原批次有部分失败。'
    if job.get('retry_of') or args.topic == 'results':
        note += (f"\n原批次 {counts['total']} 张，就绪 {counts['ready']}，失败 {counts['failed']}，"
                 f"未检出 {counts['empty']}。")
    if untouched or counts['canceled'] or unresolved:
        note += f"原批次未尝试 {untouched}，取消 {counts['canceled']}，待核对 {unresolved}。"
    if not active and counts['ready']:
        note += "可在画布核对，正式保存需另行操作。"
    if job.get('error'):
        note += '任务异常 · ' + _reason(job['error']) + '。'
    if args.topic == 'results':
        result.update(_overview(tools, db, job, check))
        note += (f"\n当前图片状态（可重叠）· 草稿变更 {result['dirty']} 张，需核查 {result['review']} 张，"
                 f"已有正式版本 {result['saved']} 张，含以往保存。")
        if result['unverified']:
            result['conclusion'] = 'result_invalid'
            note += f"其中 {result['unverified']} 张原结果无法核实，以上任务数按处理回执统计。"
    if args.topic in ('errors', 'empty'):
        failed = args.topic == 'errors'
        rows = [(n, i) for n, i in enumerate(items, 1)
                if i['status'] == ('failed' if failed else 'no_candidates')]
        page = _page(args, len(rows), 6)
        if 'issue_code' in page:
            return page
        start = (args.page - 1) * 6
        result.update(page, page_binding=digest([(n, i['cube_id'], _reason(i.get('error'))) for n, i in rows]))
        label = '失败' if failed else '未检出'
        note += f"\n原批次{label} {len(rows)} 张 · 第 {args.page}/{page['pages']} 页"
        for n, item in rows[start:start+6]:
            note += f"\n第 {n} 张 · {_display(item['display_name'])}"
            if failed:
                note += ' · ' + _reason(item.get('error'))
    return dict(result, local_answer=note)


def _references(tools, db, args, members, hashes, check):
    project = projects.current(db)
    # browse=False avoids populating the interactive catalog preview cache.
    rows, skipped, _ = refs.catalog(tools.service.automatic, db, project, allowed_cubes=members, check=check)
    usage = refs.permissions(db, project)
    invalid = set()
    for r in rows:
        if tools.work and r['source_hash'] != hashes[r['cube_id']]:
            invalid.add(r['cube_id'])
        r['reserved'] = refs.reserved(usage, r, args.grouping)
    rows = [r for r in rows if r['cube_id'] not in invalid]
    refs.catalog_eligibility(db, project, rows)
    source = digest([[(r['key'], r['revision'], r['source_hash'], r['document_hash'], r['operation'],
                       r['name'], r['reason'], r['object_id'], r['batch'], r['allowed'], r['purpose'],
                       r['mapping_excluded']) for r in rows], sorted(invalid), [r['cube_id'] for r in skipped]])
    if args.category:
        rows = [r for r in rows if r['name'].casefold() == args.category.casefold()]

    def candidate(row):
        return catalog.eligible(row) and row['reference_eligible'] and bool(catalog.declared(row))

    filters = dict(all=lambda r: True, authorized=catalog.authorized,
                   unauthorized=lambda r: not catalog.authorized(r), missing=lambda r: not catalog.declared(r),
                   test=lambda r: r['purpose'] == 'test', eligible=candidate,
                   excluded=lambda r: r['purpose'] == 'exclude' and r['key'] in usage)
    filtered = [r for r in rows if filters[args.show](r)]
    page = _page(args, len(filtered), 8)
    if 'issue_code' in page:
        return page
    stats = dict(total=len(rows), images=len({r['cube_id'] for r in rows}),
                 objects=len({catalog.declared(r) for r in rows} - {''}),
                 unreadable=len(skipped) + len(invalid), manual=sum(refs.manual_source(r) for r in rows),
                 **{k: sum(bool(predicate(r)) for r in rows)
                    for k, predicate in filters.items() if k != 'all'})
    scope = '绑定版本' if tools.work else '当前项目'
    grouping = '实物和批次' if args.grouping == 'batch' else '实物'
    category = ' · ' + _display(args.category) if args.category else ''
    note = (f"{scope}{category} · 可核实的已保存区域 {len(rows)} 个，来自 {stats['images']} 张图片，"
            f"人工来源 {stats['manual']} 个，去重实物 {stats['objects']} 个。"
            f"\n已授权 {stats['authorized']}，未授权 {stats['unauthorized']}，缺实物编号 {stats['missing']}，"
            f"已登记排除 {stats['excluded']}，独立测试 {stats['test']}（各项可重叠）。"
            f"按{grouping}隔离后提纯候选 {stats['eligible']}，实际适用性还需按目标校验。"
            f"范围内另有 {stats['unreadable']} 张未确认保存或无法验证，未计入区域数。")
    start = (args.page - 1) * 8
    note += f"\n筛选匹配 {len(filtered)} 个 · 第 {args.page}/{page['pages']} 页"
    for index, r in enumerate(filtered[start:start+8], start+1):
        use = ('独立测试' if r['purpose'] == 'test' else '已授权' if catalog.authorized(r)
               else '已排除' if filters['excluded'](r) else '未授权')
        why = catalog.missing(r) or '提纯候选'
        note += (f"\n第 {index} 项 · {_display(r['image'])} · {_display(r['name'])} · 区域 {_display(r['region_id'])}"
                 f" · {use} · {why}")
    return dict(stats, **page, conclusion='observed', local_answer=note, source_binding=source,
                page_binding=digest([r['key'] for r in filtered]))


def selection_context(db, sid):
    memory = json.loads(db.execute('SELECT context_json FROM agent_session WHERE id=?', (sid,)).fetchone()[0])
    if not memory.get('annotation_scope_expired'):
        return memory.get('annotation_chosen') or memory.get('annotation_selection')


def _targets(tools, db, check):
    selection = selection_context(db, tools.session_id)
    if not selection:
        return None
    try:
        item = tools.service.selections.peek(selection['selection_ref'], tools.session_id, projects.current(db))
        if not item.choice or not 0 < len(item.members) <= 1000:
            return None
        _, rows = read_rows(db, tools.session_id, parent=item, check=check)
        if all(r['available'] for r in rows):
            return item
    except (DataError, *INVALID):
        pass
    return None


def _rounds(tools, db, args, members, hashes, check):
    item = _targets(tools, db, check)
    targets = [cube for cube, _ in item.members] if item else []
    tokens, lines = [], []
    matched = unreadable = 0
    start = (args.page - 1) * 4
    for token, date in db.execute("""SELECT id,created_at FROM annotation_reference_round
            WHERE project_id=? ORDER BY rowid DESC""", (projects.current(db),)):
        check()
        if not tools.work and not start <= len(tokens) < start + 4:
            tokens.append(token)
            continue
        try:
            data = refs.load(db, token)
            cubes = set(data['targets']) | {r['cube_id'] for r in data['examples']}
            if not cubes <= members:
                data = None
        except (DataError, *INVALID):
            data = None
        if not data and tools.work:
            continue
        tokens.append(token)
        if not start < len(tokens) <= start + 4:
            continue
        if not data:
            unreadable += 1
            reason = '记录无法核实'
        elif not targets:
            reason = '适用性未知'
        elif list(data['targets']) != targets:
            reason = '目标范围或顺序不同'
        elif 'external' in data:
            reason = '外部标准库，请在原界面核对'
        else:
            try:
                if tools.work and (any(hashes[k] != v['source'] for k, v in data['targets'].items())
                        or any(hashes[r['cube_id']] != r['source_hash'] for r in data['examples'])):
                    raise DataError('SESSION_SOURCE_MISMATCH', CHANGED)
                verified = catalog.validate_round(tools.service, db, tools.session_id, token, targets,
                                                  check=check, preview=True)
                reason = '匹配 · ' + catalog.qualification(refs.qualification(verified))
                matched += 1
            except (DataError, *INVALID):
                reason = '来源、授权或目标状态未通过核验'
        lines.append(f"第 {len(tokens)} 轮记录 · {_display(str(date)[:10])} · {reason}")
    page = _page(args, len(tokens), 4)
    if 'issue_code' in page:
        return page
    page.pop('matched')
    note = (f"可见参考轮次共 {len(tokens)} 个 · 第 {args.page}/{page['pages']} 页，按新到旧排列。"
            + (f"本页与当前目标匹配 {matched} 个。" if targets else '未明确选择或原范围已失效，适用性未知。'))
    return dict(page, total=len(tokens), page_matches=matched if targets else None, unreadable=unreadable,
                conclusion='observed', local_answer='\n'.join([note, *lines]),
                page_binding=digest(tokens), source_binding=digest([digest(tokens), item.ref if item else None, hashes]))


def _catalog_stamp(db, members, rounds):
    """Recheck the saved sources and authorization ledger across a long catalog read."""
    project = projects.current(db)
    permissions = db.execute("""SELECT identity,revision FROM annotation_reference_usage
        WHERE project_id=? ORDER BY identity""", (project,)).fetchall()
    proofs = db.execute("""SELECT p.cube_id,p.operation,p.source_hash,c.document_sha256,d.revision
        FROM annotation_reference_proof p LEFT JOIN annotation_confirmation_state c USING(cube_id)
        LEFT JOIN annotation_draft d USING(cube_id)
        WHERE p.cube_id IN (SELECT value FROM json_each(?)) ORDER BY p.cube_id""",
        (json.dumps(sorted(members)),)).fetchall()
    history = db.execute("""SELECT id FROM annotation_reference_round
        WHERE project_id=? ORDER BY rowid""", (project,)).fetchall() if rounds else []
    return digest([permissions, proofs, history])


def read(tools, inquiry, args):
    service, sid = tools.service, tools.session_id

    def check():
        service.require_active(sid, tools.annotation_epoch)
        if control := getattr(tools, 'control', None):
            control.check()

    def inspect():
        check()
        with connect_database(service.database) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            members, hashes = _members(tools, db)
            if args.topic in AUTOMATIC:
                result = _automatic(tools, db, inquiry, args, members, hashes, check)
            else:
                stamp = _catalog_stamp(db, members, args.topic == 'rounds')
                query = _rounds if args.topic == 'rounds' else _references
                result = query(tools, db, args, members, hashes, check)
            db.commit()
            db.execute('BEGIN')
            if (members, hashes) != _members(tools, db):
                return _issue(CHANGED)
            if args.topic in AUTOMATIC:
                latest = owned_progress_in(db, sid, inquiry.options[0][1] if inquiry.options else None)
                if (latest or {}).get('job_ref') != (inquiry.options[0][1] if inquiry.options else None):
                    return _issue(CHANGED)
            elif stamp != _catalog_stamp(db, members, args.topic == 'rounds'):
                return _issue(CHANGED)
            elif args.topic == 'rounds':
                item = _targets(tools, db, check)
                if result.get('source_binding') and result['source_binding'] != digest(
                        [result['page_binding'], item.ref if item else None, hashes]):
                    return _issue(CHANGED)
            if args.topic not in AUTOMATIC and result.get('source_binding'):
                result['source_binding'] = digest([stamp, result['source_binding']])
        check()
        if 'issue_code' in result:
            return result
        previous = {} if inquiry.basis in ('earlier','original','retry') else inquiry.previous
        if previous.get('source_binding') and previous['source_binding'] != result.get('source_binding'):
            return _issue(CHANGED)
        if (previous.get('page_binding') and args.page != previous.get('page')
                and previous['topic'] == args.topic and all(
                    previous['arguments'].get(k, default) == getattr(args, k)
                    for k, default in (('show', 'all'), ('grouping', 'object'), ('category', '')))
                and previous['page_binding'] != result.get('page_binding')):
            return _issue('列表已变化，请从第一页重新查询。')
        result.update(query_binding=inquiry.target, query_domain=inquiry.domain,
                      filter_binding=digest(args.model_dump(exclude_unset=True)))
        if result.get('more'):
            result['local_answer'] += '\n还有更多，可继续查询下一页。'
        return result

    try:
        result = inspect()
    except DataError:
        result = _issue(CHANGED)
    except INVALID:
        result = _issue('无法验证任务或目录记录，请核对来源后重新查询。', 'result_invalid')
    result['local_answer'] = '标注查询 · ' + result['local_answer']
    return dict(topic=args.topic, **result)
