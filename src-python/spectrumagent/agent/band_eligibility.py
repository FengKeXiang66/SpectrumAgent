"""A read of one live trial and an explicitly numbered, authorized selection."""
import json
import re
import sqlite3
import zipfile

from backend.database import connect_database
from spectrumagent.annotation import band_validation as validation, image_class, references
from spectrumagent.annotation.band_trials import Problem
from spectrumagent.data import DataError
from spectrumagent.experiments import source_use
from . import band_snapshot
from .annotation_observation import _display, _members
from .annotation_selection import _scope
from .authorization import annotation_text

TOOL = 'annotations.band_eligibility'
SCOPES = {'session': '会话清单', 'workspace': '训练清单', 'intake': '导入清单'}
STATES = {'eligible': '可进入后续开发验证', 'missing': '需补信息', 'excluded': '排除'}
STALE = '清单、方案、来源、标注或用途已变化，请重新指定方案和图片核验。'
DECLARATION = re.compile(r'我确认第\s*(\d+)\s*张\s*(V[0-9a-f]{10})\s*独立手绘[，、,]\s*目标完整[，、,]\s*未参与本方案调参[。！!]?')
NUMBERS = re.compile(r'(?:第\s*)?(\d+(?:\s*(?:、|,|，|和|及)\s*(?:第\s*)?\d+)*)\s*张')


def previous(tools, tool=TOOL):
    """Only bridge the immediately preceding completed read. This grants no access."""
    if not tools or not getattr(tools, 'service', None):
        return {}
    with connect_database(tools.service.database) as db:
        row = db.execute("""SELECT e.payload_json FROM agent_session_event e
            JOIN agent_session_request r USING(session_id,request_id)
            WHERE e.session_id=? AND e.request_id=(SELECT request_id FROM agent_session_event
              WHERE session_id=? AND request_id<>? AND kind='user' ORDER BY seq DESC LIMIT 1)
            AND r.status='completed' AND r.events_complete=1 AND r.boot_id=?
            AND e.kind='step' AND e.origin=CASE WHEN json_extract(e.payload_json,'$.tool')='band_validation_start'
                THEN 'business_receipt' ELSE 'live' END AND json_extract(e.payload_json,'$.status')='ok'
            AND json_extract(e.payload_json,'$.tool')=? ORDER BY e.seq DESC LIMIT 1""",
            (tools.session_id, tools.session_id, tools.request_id or '', tools.service.boot_id, tool)).fetchone()
    return json.loads(row[0]).get('result_summary', {}) if row else {}


def relevant(text, machine=None, *, tools=None):
    """Narrow permissions for a qualification question, never select or run a plan."""
    if not text:
        return False
    from .band_validation import relevant as quantitative
    if quantitative(text, tools or getattr(machine, 'tools', None)):
        return True
    if re.search(r'能否用|能用|可以用|能不能用|符合条件|能否验证|能验证吗|可不可以', text) and re.search(
            r'(?<![a-zA-Z0-9])[ABC](?![a-zA-Z0-9])', text, re.I):
        return True
    if (DECLARATION.fullmatch(text.strip()) or '开发验证资格' in text or
            re.search('验证|核验|能用|可以用|资格', text) and
            re.search(r'方案\s*[ABC]|波段|试算|保存的?标注', text, re.I)):
        return True
    if re.search('划分|执行训练|训练集|设为测试|修改草稿|调整阈值|重新试算', text):
        return False
    if re.search(r'第\s*\d+\s*张|验证清单|会话清单|训练清单|导入清单|为什么|换成|第\s*\d+\s*页', text):
        return bool(previous(tools or getattr(machine, 'tools', None)).get('scheme_key'))
    return False


def validate(content, call, arguments):
    text = annotation_text(content).strip()
    if len(call.arguments_json.encode()) > 4096 or len(text) > 4096 or re.search(r'\d{12}', text):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请缩短问题并逐项指定图片编号。')
    numbers = [int(n) for block in NUMBERS.findall(text) for n in re.findall(r'\d+', block)]
    letters = set(re.findall(r'(?<![a-zA-Z0-9])[ABC](?![a-zA-Z0-9])', text.upper()))
    page = re.findall(r'第\s*(\d+)\s*页', text)
    scopes = [kind for kind, words in (
        ('session', '会话清单|会话图片|项目清单|绑定版本'), ('workspace', '训练清单|训练草稿|工作台清单'),
        ('intake', '导入清单|本次导入|导入批次')) if re.search(words, text)]
    if (re.search(
            r'(?<![a-z0-9])[DR]\d+|旧组|上一组|第\s*\d+组|不要|除了|别用|排除第|[0-9]\s*[-至到]\s*[0-9]', text, re.I)
            or len(letters) > 1 or letters and arguments.get('scheme') not in letters
            or not letters and arguments.get('scheme') or numbers != arguments.get('images', [])
            or len(scopes) > 1 or (scopes or [None])[0] != arguments.get('scope')
            or len(page) > 1 or int((page or ['1'])[0]) != arguments.get('page', 1)
            or '张' in text and not numbers and re.search('第|换成', text)):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请按原文指定一个方案和清单，逐项列出图片编号，如“验证方案 B 的第2、4、6张”。')


def instructions(request, tools):
    prior = previous(tools)
    request.add('annotation.band_eligibility',
        '已保存图片能否验证波段方案、开发验证资格、补充声明、追问某张原因或换图，用 annotations.band_eligibility 单独核验。'
        '验证方案B第2、4、6张传 {"scheme":"B","images":[2,4,6]}。只传本轮明确的字母、清单与编号。'
        '第4张为什么不行传 {"images":[4]}。用户确认第4张V版本也只传 images。不要代用户声明。'
        '会话清单 session、训练清单 workspace、导入清单 intake，清单未指明省略 scope。'
        '不传图片列清单，指定第几页用 page。不能用 R 区域号。资格不计算分数、不重算方案。')
    if prior.get('scheme_key'):
        request.fact('annotation.validation', {k: prior[k] for k in ('scheme', 'scope', 'page', 'pages') if k in prior})


def lists(db, tools):
    members, hashes = _members(tools, db)
    sid = tools.session_id
    origin, ids, _, _ = _scope(db, sid, 'session', None)
    result = {'session': (ids, origin.revision, {})}
    if not tools.work:
        row = db.execute("""SELECT document_json,revision FROM experiment_dialogue
                         WHERE session_id=? AND active=1""", (sid,)).fetchone()
        if row and row[0] and (selection := json.loads(row[0]).get('workspace_selection')):
            rows = sorted(selection, key=lambda r: r['number'])
            if [r['number'] for r in rows] == list(range(1, len(rows)+1)):
                result['workspace'] = ([r['cube_id'] for r in rows], row[1], {r['cube_id']: r for r in rows})
        try:
            batch, ids, _, _ = _scope(db, sid, 'intake', None)
            result['intake'] = (ids, [batch.source, batch.revision], {})
        except DataError as error:
            if error.code != 'SESSION_REFERENCE_INVALID':
                raise
    return {name: data for name, data in result.items()
            if data[0] and len(set(data[0])) == len(data[0]) and set(data[0]) <= members}, hashes


def resolve(tools, args, prior):
    cache = tools.service.band_trials
    letter = args.scheme or prior.get('scheme')
    if not cache.context(tools)[0]:
        raise Problem('没有当前有效的波段对比组。请核对原画布、笔画和会话，再重新试算。', 'scheme')
    if not letter:
        raise Problem('请指定对比卡上的成功方案 A、B 或 C。', 'scheme')
    if prior.get('scheme_key') and prior.get('scheme') == letter and not args.scheme:
        from .band_trials import continuing
        group = cache.context(tools)[0]
        entry = cache.get(tools, group)
        if not continuing(tools) or letter not in entry.parameters['schemes']:
            raise Problem(STALE, 'scheme')
    else:
        group, entry, letter = cache.parent(tools, letter)
    if not entry.current:
        raise Problem('请选择当前最新组，旧卡只能回看或重新试算。', 'scheme')
    cache.check_strokes(entry, tools.annotation_workspace)
    result = scheme_evidence(group, entry, letter)
    if not args.scheme and prior.get('scheme_key') != result[3]:
        raise Problem(STALE, 'scheme')
    return result


def scheme_evidence(group, entry, letter):
    if not entry.current or letter not in entry.parameters['schemes']:
        raise Problem(STALE, 'scheme')
    proof = entry.parameters['schemes'][letter]
    key = source_use.digest([group, letter, proof, entry.snapshot, entry.parameters.get('lineage')])[:20]
    return group, entry, letter, key, proof


def query(tools, args, check):
    try:
        return _query(tools, args, check)
    except (DataError, sqlite3.Error, OSError, IndexError, KeyError, TypeError, ValueError):
        raise Problem(STALE, 'images') from None


def _query(tools, args, check, *, preparation=None):
    prior = previous(tools)
    if preparation:
        group, entry, letter, key, proof = preparation['resolved']
    else:
        group, entry, letter, key, proof = resolve(tools, args, prior)
    service, workspace = tools.service, tools.annotation_workspace
    if prior.get('scheme_key') != key:
        prior = {}
    check()
    with connect_database(service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        if not entry.published(db, group, service.boot_id):
            raise Problem(STALE, 'scheme')
        snap = band_snapshot.read(tools, workspace, check, entry.snapshot, transaction=db)
        available, hashes = lists(db, tools)
        scope = args.scope or (prior.get('scope') if not preparation else None)
        numbers = args.images
        if not preparation and not numbers and args.scope and prior.get('pending_numbers'):
            numbers = json.loads(prior['pending_numbers'])
        summary = dict(scheme=letter, scheme_key=key)
        choices_key = source_use.digest([[k, data[0], data[1]] for k, data in available.items()])[:20]
        if prior.get('pending_numbers') and prior.get('choices_key') != choices_key:
            raise Problem(STALE, 'scope')
        if preparation and preparation.get('choices_key') not in (None, choices_key):
            raise Problem(STALE, 'scope')
        if preparation:
            summary.update(schemes=''.join(preparation['letters']), trial_id=group,
                           pending_config=json.dumps(preparation['config']), same_images=json.dumps(preparation['same']),
                           **({'focus': preparation['focus']} if preparation.get('focus') else {}))
        if not scope and len({tuple(item[0]) for item in available.values()}) > 1:
            choices = '、'.join(f'{SCOPES[k]}（1–{len(v[0])}）' for k, v in available.items())
            return dict(summary, pending_numbers=json.dumps(numbers), choices_key=choices_key,
                        issue_field='scope', next_action='choose_scope',
                        scope_options=','.join(available),
                        local_answer=f"方案 {summary.get('schemes', letter)} 的图片编号来自哪份清单？{choices}。回复清单名即可。")
        scope = scope or 'session'
        if scope not in available:
            raise Problem('当前会话没有这份有效清单，请改选会话清单。', 'scope')
        ids, revision, pinned = available[scope]
        binding = source_use.digest([key, scope, revision, ids, hashes])[:20]
        if not preparation and prior.get('scope') == scope and prior.get('list_key') != binding:
            raise Problem(STALE, 'scope')
        if preparation and not numbers:
            raise Problem(f'请明确指定{SCOPES[scope]}图片编号 1–{len(ids)}，最多 6 张。', 'images')
        pages = (len(ids)+5)//6
        page = getattr(args, 'page', 1)
        if page > pages or any(n > len(ids) for n in numbers):
            raise Problem(f'{SCOPES[scope]}图片编号 1–{len(ids)}，共 {pages} 页。请重新指定。', 'images')
        selected = numbers or list(range((page-1)*6+1, min(page*6, len(ids))+1))
        graph = source_use.Graph(db)
        generation = source_use.image(workspace['cube_id'], entry.snapshot['binary'])
        target = snap['canvas'].get('label_id')
        current = image_class.inspect(db, workspace['cube_id'])
        if (target not in image_class.palette(db, workspace['cube_id']).values()
                or current['read_only'] or current['conflict'] or current['label_id'] not in (None, target)
                or snap['job'] and snap['job'].get('image_label_id') != target):
            target = None
        source_binding = graph.validation_binding(graph.group(generation))
        rows = {}
        if preparation and (not target or snap['canvas'].get('unfinished', True)):
            raise Problem('请先完成画布操作，选定一致的前景类别并重新试算。', 'schemes')
        for number in selected:
            check()
            cube = ids[number-1]
            try:
                rows[number] = validation.inspect(tools.annotations, db, graph, cube, hashes.get(cube),
                    generation, target, [binding, source_binding], check, band_snapshot.file_hash,
                    list_only=not numbers, pinned=pinned.get(cube), scoring=bool(preparation))
                if (rows[number]['status'] == 'manual' and
                        rows[number]['row']['source_hash'] in entry.parameters.get('feedback_sources', ())):
                    rows[number].update(status='excluded', reason='复用开发数据，已参与后继方案反馈调参，不能作为独立真值，请换图')
                if preparation and rows[number]['status'] == 'manual':
                    from .band_validation import transferable
                    transferable(db, tools, snap, preparation, rows[number])
            except Problem as error:
                rows[number] = dict(status='missing', reason=str(error))
            except (DataError, OSError, KeyError, IndexError, ValueError, TypeError, zipfile.BadZipFile) as exc:
                reason = ('资源预算不足，请释放内存或换图' if getattr(exc, 'code', '') == 'CACHE_MEMORY_BUDGET'
                          else '来源或保存快照无法核实，请核对登记和正式版本')
                rows[number] = dict(status='missing', reason=reason)
        db.commit()
        db.execute('BEGIN')
        check()
        band_snapshot.read(tools, workspace, check, entry.snapshot, transaction=db)
        if lists(db, tools) != (available, hashes) or service.band_trials.get(tools, group) is not entry or not entry.current:
            raise Problem(STALE, 'images')
        fresh = source_use.Graph(db)
        if fresh.validation_binding(fresh.group(generation)) != source_binding:
            raise Problem(STALE, 'scheme')
        for item in rows.values():
            if 'row' in item:
                row = item['row']
                ds, _ = service.registry.readable(row['cube_id'], db=db)
                if (validation.fingerprint(db, fresh, row) != item['proof']
                        or references._file_stamp(ds) != item['stamp']):
                    raise Problem(STALE, 'images')
        check()
        if preparation:
            from .band_validation import prepare
            return prepare(tools, preparation, rows, scope, choices_key, hashes, source_binding, prior, snap, db, fresh, check)
    summary.update(scope=scope, list_key=binding, total=len(ids), page=args.page, pages=pages)
    return render(tools, summary, proof, rows, prior, bool(numbers), entry)


def render(tools, summary, proof, rows, prior, evaluating, entry):
    params = proof['params']
    origin = entry.result.get('parent') or entry.result.get('inherited_channel')
    lines = [f"方案 {summary['scheme']} · #{params['band']} · 阈值 {proof['threshold']} · "
             f"{entry.result.get('evidence', 'L0')} · {SCOPES[summary['scope']]} 1–{summary['total']}"]
    if evaluating:
        lines.append(f"生成图 {_display(entry.result.get('image'))}，前景 {_display(entry.result.get('label')) if entry.result.get('label') else '未指定'}，"
                     f"{'亮目标' if params['polarity'] == 'bright' else '暗目标'}，最小面积 {params['min_area']}，"
                     f"{'填孔' if params['fill'] else '不填孔'}，点选 {len(params['picks'])} 次。")
    if origin:
        lines.append(f'沿用上组 {origin}，已复核生成图及继承依据。')
    declaration = DECLARATION.fullmatch(tools.annotation_original.strip())
    if declaration and (len(rows) != 1 or int(declaration[1]) not in rows or
                        rows[int(declaration[1])].get('ref') != declaration[2] or
                        prior.get(f'v{declaration[1]}') != declaration[2]):
        raise Problem('声明引用已失效或与所选版本不一致，请先重新核验该图。', 'images')
    # Carry only a bounded set of checks from the same numbered list. Recompute every ref before use.
    if prior.get('list_key') == summary['list_key']:
        retained = [int(k[1:]) for k in prior if re.fullmatch(r'v\d+', k) and int(k[1:]) not in rows]
        for number in retained[:6-len(rows)]:
            for prefix in ('v', 'd'):
                if value := prior.get(f'{prefix}{number}'):
                    summary[f'{prefix}{number}'] = value
    counts = dict.fromkeys(STATES, 0)
    example = ''
    for n, item in rows.items():
        status, ref = item['status'], item.get('ref')
        prefix = f'第{n}张'
        if ref:
            summary[f'v{n}'] = ref
            prefix += f" {_display(item['name'])} · " + (f"版本 {item['version']}" if item['version'] else '未保存')
        if not evaluating:
            if ref:
                summary[f'choice_{n}'] = True
            lines.append(prefix + (' · ' + item['reason'] if not ref else ''))
            continue
        reason = item['reason']
        if ref and prior.get(f'v{n}') and prior[f'v{n}'] != ref:
            reason += '。上次依据已变化，已重新核验，旧声明失效'
        if status == 'manual':
            if declaration or (prior.get(f'd{n}') == ref and not re.search(
                    '撤回|撤销|不完整|没标全|未标全|自动|不是手绘|不独立|参与过|用过', tools.annotation_original)):
                status = 'eligible'
                summary[f'd{n}'] = ref
                reason += '。用户声明独立手绘、目标完整且未参与本方案调参'
            else:
                status = 'missing'
                reason += '。待声明人工独立性、目标完整性和未参与本方案调参'
                example = example or f'我确认第{n}张 {ref} 独立手绘、目标完整、未参与本方案调参'
                prefix += ' · ' + ref
        counts[status] += 1
        summary[f'image_{n}'] = status
        if ref:
            summary[f'choice_{n}'] = True
        lines.append(f'{prefix} · {STATES[status]}。{reason}。')
    if not evaluating:
        lines.append(f"第{summary['page']}/{summary['pages']}页。请逐个指定编号，如“第2、4张”，每次最多6张。")
    else:
        summary.update(counts)
        lines.insert(1, '，'.join(f'{STATES[k]} {v} 张' for k, v in counts.items()) + '。仅限逐图开发，未评分。')
        if example:
            lines.append('仅在确实符合时，按图回复“' + example + '”。')
        lines.append('升级前和外部使用史未知，分组与盲测资格另核。不确定和未选区域不算背景。')
    return dict(summary, local_answer='\n'.join(lines))
