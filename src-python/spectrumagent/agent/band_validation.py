"""L2 and L3 share the live trial, paired scores and desktop-only execution receipt."""
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import re
import sqlite3
from time import monotonic
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import band_scoring as scoring, band_trials as trials, band_validation as evidence, references
from spectrumagent.annotation import group_evidence as grouping, group_scoring
from spectrumagent.annotation.band_trials import Problem
from spectrumagent.api.band_selection import band_context, compatible
from spectrumagent.data import DataError
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.experiments import source_use as use
from spectrumagent.exports import snapshots
from . import band_eligibility as eligibility, band_snapshot
from .annotation_observation import _members
from .authorization import annotation_text
from .band_trials import checker
from .execution import RequestCancelled
from .sessions import digest
from .tools.band_trials import BandEligibility

TOOL = 'annotations.band_validation'
START = 'band_validation_start'
STALE = '准备已过期或依据已变化，请重新指定当前组、清单和图片。'
LIMIT = '仅限逐图开发，独立手绘与完整性依据用户声明，不能推断实物泛化或最终测试性能。'
IMAGES = 32 * 1024**2


def inherit_feedback(tools, parent, parameters, result, check):
    """Follow only comparisons of the explicit parent, including its inherited evidence."""
    group, entry, letter = parent
    sources = set(entry.parameters.get('feedback_sources', []))
    reports = set(entry.parameters.get('feedback_reports', []))
    try:
        with connect_database(tools.service.database) as db:
            db.execute('BEGIN IMMEDIATE')
            graph = use.Graph(db)
            tools.resolve(TOOL)
            members, _ = _members(tools, db)
            check()
            for ref, proof, raw in db.execute("""SELECT id,evidence,report FROM band_validation_report
                    WHERE project_id=? AND session_id=? AND group_id=?""", (graph.project,tools.session_id,group)):
                report = json.loads(raw)
                if letter not in {p['letter'] for p in report['plans']} or not report['summary']['included']:
                    continue
                reports.add(ref)
                for source, row in zip(json.loads(proof)['sources'], report['rows'], strict=True):
                    if source.get('number', row['number']) != row['number']:
                        raise Problem(STALE)
                    if row.get('error'):
                        continue
                    if source['cube_id'] not in members:
                        raise Problem(STALE)
                    graph.protect(source)
                    sources.add(source['source_hash'])
                    operation = use.digest([ref,group,letter,parameters['operation'],parameters['lineage']])
                    keys = use.tokens(source) | {k for k in graph.direct[source['cube_id']]
                                                 if k.startswith(('batch:', 'object_id:'))}
                    use.insert(db,graph.project,operation,source,'band_feedback',use.digest(source),keys)
            if reports:
                parameters.update(feedback_reports=sorted(reports), feedback_sources=sorted(sources))
                result['notes'].append('该基准已有逐图报告，后继方案保守计为利用验证反馈调参。原验证图不能作为新独立证据。')
                for ref in reports:
                    db.execute('INSERT OR IGNORE INTO band_validation_feedback VALUES (?,?,?,?,?)',
                               (ref,group,letter,parameters['operation'],parameters['lineage']))
            check()
    except sqlite3.Error:
        raise Problem(use.UNRECORDED) from None


OBJECT = r'(?:按(?:照)?|以|改成?|切换到?)\s*(?:同一)?实物|实物(?:级|分组|组)|同一颗'
BATCH = r'(?:按(?:照)?|以|改成?|切换到?)\s*(?:采集)?批次|批次(?:级|分组|隔离)'
LEAVE = r'逐组留出|每次留出|其他组.*(?:挑|选).*留出|留一组|leave.one.group.out'
SAME = re.compile(r'第\s*(\d+)\s*张?\s*[和与、,，及]\s*第?\s*(\d+)\s*张[^。；，,]{0,8}?(?:同一颗|同一个实物|同一实物|同一粒)')
METRIC_WORDS = dict(recall='召回|recall', iou='iou|交并比', miss_rate='完全漏选|漏选率',
                    precision='精确率|precision', false_rate='背景误选|误选率')


def prior_read(tools):
    return eligibility.previous(tools, TOOL) or eligibility.previous(tools, START)


def relevant(text, tools):
    if not text or eligibility.DECLARATION.fullmatch(text.strip()) or re.search(
            r'调低|调高|调整阈值|重新试算|训练模型|修改草稿|划分|训练集|测试集|设为测试|寻优|study|启动训练|训练参数|工作台分组', text, re.I):
        return False
    if re.search(f'{OBJECT}|{BATCH}|{LEAVE}|独立组|不可拆|归在一起|影响最大|哪个组|第几折|哪一折|去掉.*组|组等权|组间|G[1-6]', text, re.I):
        if (re.search('波段|标注|方案|验证报告', text) or tools and prior_read(tools)
                or tools and getattr(tools, 'service', None) and re.search('比较|对比', text)
                and tools.service.band_trials.context(tools)[0]):
            return True
    if re.search('资格|能用|可以用|能不能用|哪些可|能否用|能否验证|能验证吗|可不可以|可以吗|核验|符合条件|适合吗|允许吗', text):
        return False
    if re.search('波段验证报告|最近验证报告|逐图结果|定量验证', text) or (
            '开发验证' in text and '留出' not in text):
        return True
    if (re.search(r'标注|第\s*\d+\s*张|清单', text) and re.search(
            r'比较|对比|漏选|漏掉|准确率|召回|IoU|误选|评分|验证方案', text, re.I)
            and re.search(r'波段|阈值|(?<![a-z0-9])[ABC](?![a-z0-9])', text, re.I)):
        return True
    if tools and re.search(r'比较|对比', text) and eligibility.previous(tools).get('scheme_key'):
        return bool(re.search(r'(?<![a-z0-9])[ABC](?![a-z0-9])', text, re.I))
    if tools and re.search(r'第\s*\d+\s*张|清单|为什么|差在哪|漏|误选|忽略|小目标|IoU|精确率|召回|误差|不可比|验证报告|稳定|留出|哪一折', text, re.I):
        return bool(prior_read(tools))
    return False


def instructions(request, tools):
    request.add('annotation.band_validation',
        '冻结方案和已保存标注定量比较用 annotations.band_validation 单独调用。'
        '按实物比较方案A和B在会话清单第2、3、4张传 {"schemes":["A","B"],"scope":"session","images":[2,3,4],"grouping":"object"}。'
        '按批次传 grouping=batch。重复提及同物的图片只列一次，不传身份。换目标只传本轮选项，沿用刚展示的候选和清单。'
        '用户明确每次用其他组挑方案再看留出组才传 protocol=leave_one_group_out，主指标按原文传 objective，不明确省略。'
        '清单未指明省略 scope，消歧只传本轮 scope。不补字母和编号。仅单方案逐图资格用 band_eligibility。'
        '报告追问第4张用 {"mode":"report","images":[4]}，去掉G2用 {"mode":"report","group":"G2"}，'
        '为什么只有三组、哪个组影响最大、哪一折不可算用 {"mode":"report"}。准备卡的分组依据也用 report。禁止代填声明、启动或应用。')
    prior = prior_read(tools)
    if prior:
        request.fact('annotation.band_report', {k:prior[k] for k in (
            'stage','schemes','total','included','next_action','grouping','protocol','objective','group_count') if k in prior})


def validate(content, call, arguments, tools):
    text = annotation_text(content).strip()
    if len(call.arguments_json.encode()) > 4096 or len(text) > 4096 or re.search(
            r'\d{12}|[DR][0-9a-f]{10}|[DR]\d+|旧组|上一组|第\s*\d+\s*组|不要|除了|别用|排除第|\d\s*[-至到]\s*\d', text, re.I):
        raise DataError('OPERATION_NOT_AUTHORIZED', STALE)
    letters = re.findall(r'(?<![a-zA-Z0-9])[ABC](?![a-zA-Z0-9])', text.upper())
    numbers = [int(n) for block in eligibility.NUMBERS.findall(text) for n in re.findall(r'\d+', block)]
    if SAME.search(text):
        # An explicit same-object clarification may repeat the two already selected numbers.
        main = SAME.sub('', text)
        selected = [int(n) for block in eligibility.NUMBERS.findall(main) for n in re.findall(r'\d+', block)]
        if selected and all(int(n) in selected for pair in SAME.findall(text) for n in pair):
            numbers = selected
    scopes = [kind for kind, words in (
        ('session', '会话清单|会话图片|项目清单|绑定版本'), ('workspace', '训练清单|训练草稿|工作台清单'),
        ('intake', '导入清单|本次导入|导入批次')) if re.search(words, text)]
    report = arguments.get('mode') == 'report'
    groups = re.findall(r'(?<![A-Z0-9])G\d+', text.upper())
    goals = [k for k, pattern in [('object', OBJECT), ('batch', BATCH)] if re.search(pattern, text)]
    if 'batch' in goals and not re.search(r'按(?:照)?实物', text):
        goals = ['batch']
    leaving = bool(re.search(LEAVE, text, re.I))
    metrics = [m for m, pattern in METRIC_WORDS.items() if re.search(pattern, text, re.I)]
    if (not relevant(text, tools) or letters != arguments.get('schemes', [])
            or numbers != arguments.get('images', []) or len(scopes)>1
            or (scopes or [None])[0] != arguments.get('scope') or '第' in text and '张' in text and not numbers
            or len(groups)>1 or (groups or [None])[0] != arguments.get('group')
            or report and (re.search(r'按(?:照)?(?:实物|(?:采集)?批次).*分组|准备', text) or
                           leaving and not re.search('报告|哪一折|为什么|不可算', text) or
                           not re.search('报告|逐图结果', text) and prior_read(tools).get('stage') not in ('prepare', 'report'))
            or not report and (len(goals)>1 or (goals or [None])[0] != arguments.get('grouping')
                               or leaving != (arguments.get('protocol') == 'leave_one_group_out')
                               or leaving and (len(metrics)>1 or (metrics or [None])[0] != arguments.get('objective')))):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请按原文列出分组方式、清单、字母和图片。报告追问用 G2 表示组号，第2张表示图片。')


def query(tools, args, check):
    cache = tools.service.band_trials
    if args.mode == 'report':
        try:
            return recall(tools, args)
        except sqlite3.Error:
            raise Problem('报告暂不可读，请核对本地存储。', 'mode') from None
    if not cache.compute_lock.acquire(blocking=False):
        raise Problem('正在处理另一组，请稍后重试。', 'images')
    try:
        pending = prior_read(tools)
        letters = args.schemes
        config = args.model_dump(include={'grouping', 'protocol', 'objective'}, exclude_none=True)
        original = annotation_text(tools.annotation_original)
        focus = next((m for m, pattern in METRIC_WORDS.items() if re.search(pattern, original, re.I)), None)
        prep = dict(same=[[int(a), int(b)] for a, b in SAME.findall(original)], focus=focus)
        choosing = args.scope and not letters and not args.images and pending.get('next_action') == 'choose_scope'
        continuation = (args.grouping or args.protocol != 'fixed') and pending.get('pending_numbers')
        if choosing and (args.grouping or args.protocol != 'fixed'):
            raise Problem('清单消歧只需回复清单名。如需改条件，请完整列出方案和编号。', 'scope')
        if choosing or not letters and continuation:
            letters = list(pending['schemes'])
            prep['choices_key'] = pending['choices_key']
            args = args.model_copy(update={'images':args.images or json.loads(pending['pending_numbers']),
                                           'scope':args.scope or pending.get('scope')})
            if choosing:
                config = json.loads(pending['pending_config'])
                prep['focus'] = pending.get('focus')
            if not prep['same'] and pending.get('same_images'):
                prep['same'] = json.loads(pending['same_images'])
        if config['protocol'] != 'fixed' and not config.get('grouping'):
            if not pending.get('grouping'):
                raise Problem('请明确按实物还是按采集批次逐组留出。', 'grouping')
            config['grouping'] = pending['grouping']
        prep['config'] = config
        if not letters:
            raise Problem('请明确指定当前组的成功字母，如“用会话清单第2、4张比较方案A和B”。', 'schemes')
        if 'choices_key' in prep:
            group = cache.context(tools)[0]
            if not group or pending['trial_id'] != group:
                raise Problem(STALE, 'schemes')
            entry = cache.get(tools, group)
            cache.check_strokes(entry, tools.annotation_workspace)
            resolved = [eligibility.scheme_evidence(group, entry, l) for l in letters]
        else:
            resolved = [eligibility.resolve(tools, BandEligibility(scheme=l), {}) for l in letters]
        group, entry = resolved[0][:2]
        if any(r[0] != group for r in resolved):
            raise Problem(STALE, 'schemes')
        schemes = {r[2]:r[4] for r in resolved}
        for letter, proof in schemes.items():
            if proof['params']['picks']:
                raise Problem(f'{letter} 含原图点选，无法迁移。请先生成无点选方案。', 'schemes')
        prep.update(resolved=resolved[0], letters=letters, schemes=schemes)
        return eligibility._query(tools, args, check, preparation=prep)
    except (sqlite3.Error, IndexError):
        raise Problem(STALE, 'images') from None
    finally:
        cache.compute_lock.release()


def transferable(db, tools, snap, preparation, item):
    cube = item['row']['cube_id']
    try:
        ds, info = band_context(tools.service.registry, db, cube, snap['project'])
        compatible(ds, info, snap['ds'], snap['info'])
        if not info['reading'] or info['reading'] != snap['info']['reading']:
            raise Problem('读数单位或读数说明不一致，不能迁移')
        enabled = trials.channels(ds, info)
        for letter, proof in preparation['schemes'].items():
            if proof['params']['band'] not in enabled:
                raise Problem(f'{letter} 所需的原始通道已禁用')
        saved = evidence.version(db, cube)
        if info['expected'] and info['expected'] != saved[3]:
            raise Problem('波段设置绑定的原图版本不一致')
        item.update(info=use.digest(info), saved=saved)
    except (DataError, Problem) as exc:
        message = str(exc) if isinstance(exc, Problem) else (
            exc.payload.detail if exc.code in ('BAND_AXIS', 'BAND_SELECTION') else '波段配置或读取规则无法核实')
        item.update(status='excluded', reason=message)


def freeze(prep, entry, workspace):
    return use.digest([entry.parameters, entry.snapshot, prep['card'], workspace, prep.get('records'),
                       prep.get('chain'), prep.get('same')])


def configure(db, prep, entry, workspace, config, edits):
    plan, records = grouping.preview(db, prep, config, edits)
    prep.update(card=dict(prep['card'], grouping=plan), records=records, edits=edits, config=config,
                grant=str(uuid4()))
    prep['frozen'] = freeze(prep, entry, workspace)


def prepare(tools, prep, rows, scope, choices, hashes, binding, prior, snap, db, graph, check):
    group, entry, _, key, _ = prep.pop('resolved')
    cache = tools.service.band_trials
    seen, display = {}, []
    ref = str(uuid4())
    public = ('version','reason','foreground','pixels','candidate')
    for n, item in rows.items():
        binary = item.get('row', {}).get('source_hash')
        if binary and binary in seen:
            item.update(status='excluded', reason=f'与第{seen[binary]}张二进制重复，请明确保留一张')
        elif binary:
            seen[binary] = n
        reuse = bool(len(prep['letters']) == 1 and item.get('ref') and prior.get('scheme_key') == key
                     and prior.get(f'd{n}') == item['ref'] and not re.search(
                        '撤回|撤销|不完整|没标全|未标全|自动|不是手绘|不独立|参与过|用过', tools.annotation_original))
        display.append(dict(number=n, ready=item['status']=='manual', declared=reuse,
                            **{k:item[k] for k in public if k in item}))
    blocked = sum(not r['ready'] for r in display)
    info = snap['info']
    plans = []
    for letter, proof in prep['schemes'].items():
        p = proof['params']
        plans.append(dict(letter=letter, source=proof['source'], **{k:p[k] for k in (
            'band','threshold','polarity','min_area','fill')},
            wavelength=snap['ds'].wavelengths[p['band']] if snap['ds'].wavelengths else None))
    card = dict(stage='prepare', scope=scope, plans=plans, rows=display, rule=scoring.RULE,
                limit=entry.result['small_limit'], label=snap['label'], reading=info['reading'],
                mode=info['mode'], unit=info['unit'], scale=info['scale'],
                origin=entry.result.get('parent') or entry.result.get('inherited_channel'),
                level=entry.result.get('evidence','L0'))
    prep.update(ref=ref, grant=str(uuid4()), group=group, rows=rows, project=snap['project'], choices=choices,
                generation=use.image(tools.annotation_workspace['cube_id'], snap['binary']),
                workspace=use.digest(tools.annotation_workspace),
                lineage=entry.parameters.get('lineage'), axis=info['axis_hash'],
                trial_operation=entry.parameters['operation'], membership=use.digest(hashes), binding=binding, card=card, request=tools.request_id,
                target=snap['canvas']['label_id'], expires=entry.expires, owner=tools.session_id,
                visited={}, completed=[], ancestors=entry.parameters.get('ancestors', []),
                feedback_reports=entry.parameters.get('feedback_reports', []),
                feedback_sources=entry.parameters.get('feedback_sources', []))
    if prep['config'].get('grouping'):
        try:
            grouping.capture(db, prep, tools.annotations, graph, _members(tools, db)[0], check,
                             band_snapshot.file_hash, snap['source'])
            configure(db, prep, entry, tools.annotation_workspace, prep['config'], [])
        except (DataError, OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, DataError) and exc.payload.detail == use.RESERVED:
                raise Problem(use.RESERVED) from None
            raise Problem('无法核对调参来源及版本。请核查生成和反馈图，或明确选择仅逐图开发验证。') from None
    else:
        prep['frozen'] = freeze(prep, entry, tools.annotation_workspace)
    with cache.lock:
        cache.preparations[tools.session_id] = prep
        if len(cache.preparations)>12:
            cache.preparations.popitem(last=False)
    title = '、'.join(prep['letters'])
    action = (f'有 {blocked} 张不可用，请按原因处理或明确重新列出图片。' if blocked else
              '请核对逐图声明后点击“开始开发验证”。')
    plan = prep['card'].get('grouping')
    if plan:
        action = describe(plan) + (' 请在卡片核对身份、声明及分组，再点击开始分组验证。' if not plan['errors'] else
                                   ' 请补齐后预览，或明确另做逐图验证。')
    return dict(stage='prepare', trial_id=group, trial_level=card['level'], schemes=''.join(prep['letters']),
                validation_id=ref, total=len(rows), scope=scope, choices_key=choices,
                pending_numbers=json.dumps(list(rows)), same_images=json.dumps(prep['same']),
                **facts(plan), local_answer=f'{title} · {eligibility.SCOPES[scope]} {len(rows)} 张。尚未评分或登记验证。{action}')


def access_rows(db, prep):
    return {(op, cube):(stamp, binary, version, keys, verified) for op,cube,stamp,binary,version,keys,verified
            in db.execute("""SELECT operation,cube_id,accessed_at,binary_hash,version_digest,tokens_json,verified
                FROM image_source_use WHERE project_id=? AND operation=? AND purpose='band_validation'""",
                (prep['project'], prep['operation']))}


def recheck(db, tools, prep, check, *, executing=False):
    tools.resolve(TOOL)
    cache, sid = tools.service.band_trials, tools.session_id
    entry = cache.get(tools, prep['group'])
    check()
    if (not entry.current or not entry.published(db, prep['group'], tools.service.boot_id)
            or prep['owner'] != sid or prep['project'] != projects.current(db)
            or prep['workspace'] != use.digest(tools.annotation_workspace)
            or freeze(prep, entry, tools.annotation_workspace) != prep['frozen']):
        raise Problem(STALE)
    cache.check_strokes(entry, tools.annotation_workspace)
    snap = band_snapshot.read(tools, tools.annotation_workspace, check, entry.snapshot, transaction=db)
    if not db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event e USING(session_id,request_id)
            WHERE r.session_id=? AND r.request_id=? AND r.boot_id=? AND r.events_complete=1
            AND r.status='completed' AND e.kind='step' AND e.origin='live'
            AND json_extract(e.payload_json,'$.tool')=? AND json_extract(e.payload_json,'$.status')='ok'
            AND json_extract(e.payload_json,'$.result_summary.validation_id')=?""",
            (sid,prep['request'],tools.service.boot_id,TOOL,prep['ref'])).fetchone():
        raise Problem(STALE)
    # A different intervening user request withdraws this preparation. A bare clarification grants nothing.
    if db.execute("""SELECT 1 FROM agent_session_event u WHERE u.session_id=? AND u.kind='user'
            AND u.request_id<>? AND u.seq>(SELECT max(seq) FROM agent_session_event
            WHERE session_id=? AND request_id=?) AND NOT EXISTS (
                SELECT 1 FROM agent_session_event c WHERE c.session_id=u.session_id AND c.request_id=u.request_id
                AND c.kind='clarify' AND json_extract(c.payload_json,'$.topic')='band_trial')
            AND NOT EXISTS (SELECT 1 FROM agent_session_event e JOIN agent_session_request r USING(session_id,request_id)
                WHERE e.session_id=u.session_id AND e.request_id=u.request_id AND e.kind='step' AND e.origin='live'
                AND r.events_complete=1 AND r.status='completed' AND r.boot_id=?
                AND json_extract(e.payload_json,'$.tool')=? AND json_extract(e.payload_json,'$.status')='ok'
                AND json_extract(e.payload_json,'$.result_summary.stage')='prepare'
                AND json_extract(e.payload_json,'$.result_summary.validation_id')=?) LIMIT 1""",
            (sid,tools.request_id or '',sid,prep['request'],tools.service.boot_id,TOOL,prep['ref'])).fetchone():
        raise Problem(STALE)
    if executing:
        if not db.execute("""SELECT 1 FROM agent_session_request WHERE session_id=? AND request_id=?
                AND boot_id=? AND status='running' AND input_kind='ui_action' AND payload_hash=?""",
                (sid,tools.request_id,tools.service.boot_id,prep['claim'])).fetchone():
            raise Problem(STALE)
        if access_rows(db, prep) != prep['visited']:
            raise Problem(use.UNRECORDED)
    available, hashes = eligibility.lists(db, tools)
    choices = use.digest([[k, data[0], data[1]] for k, data in available.items()])[:20]
    if choices != prep['choices'] or use.digest(hashes) != prep['membership']:
        raise Problem(STALE)
    # Ignore precisely this run's independently checked rows for the D-1 fingerprint.
    # Full graph isolation remains enforced, including associations added by this run.
    actual = use.Graph(db)
    graph = use.Graph(db, own_validation=prep['visited']) if prep['visited'] else actual
    if 'inputs' in prep:
        grouping.verify_records(db, prep)
        grouping.check_sources(db, prep, graph, tools.service.registry, _members(tools, db)[0])
        plan, records = grouping.preview(db, prep, prep['config'], prep['edits'])
        if plan != prep['card']['grouping'] or records != prep['records']:
            raise Problem(STALE)
    actual.protect(prep['generation'])
    if graph.validation_binding(graph.group(prep['generation'])) != prep['binding']:
        raise Problem(STALE)
    for item in prep['rows'].values():
        if 'row' not in item:
            continue
        row = item['row']
        actual.protect(row)
        cube = row['cube_id']
        ds, _ = tools.service.registry.readable(cube, db=db)
        if (evidence.fingerprint(db, graph, row) != item['proof'] or references._file_stamp(ds) != item['stamp']):
            raise Problem(STALE)
        if item['status'] == 'manual':
            _, info = band_context(tools.service.registry, db, cube, prep['project'])
            if use.digest(info) != item['info']:
                raise Problem(STALE)
    check()
    return snap, actual


def audit(tools, prep, check, *, begin=None, finish=None, publish=None):
    with connect_database(tools.service.database) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('PRAGMA query_only=ON')
        _, graph = recheck(db, tools, prep, check, executing=True)
        db.execute('PRAGMA query_only=OFF')
        if begin is not None:
            item = prep['rows'][begin]
            row = item['row']
            keys = use.tokens(row) | {k for k in graph.direct[row['cube_id']] if k.startswith(('batch:', 'object_id:'))}
            if 'inputs' in prep:
                grouping.persist(db, prep, begin)
                keys.update(prep['records'][row['cube_id']]['keys'])
            use.insert(db, prep['project'], prep['operation'], row, 'band_validation',
                       use.digest([prep['frozen'],item['saved'],item['proof'],prep['claim']]), keys, verified=False)
        if finish is not None:
            cube = prep['rows'][finish]['row']['cube_id']
            if db.execute("""UPDATE image_source_use SET verified=1 WHERE project_id=? AND operation=?
                    AND cube_id=? AND purpose='band_validation' AND verified=0""",
                    (prep['project'], prep['operation'],cube)).rowcount != 1:
                raise Problem(use.UNRECORDED)
        visited = access_rows(db, prep)
        if publish is not None:
            if len(visited) != len(prep['rows']) or not all(r[-1] for r in visited.values()):
                raise Problem(use.UNRECORDED)
            report, events = publish
            proof = dict(operation=prep['operation'], frozen=prep['frozen'], generation=prep['generation'],
                         declarations=prep['declarations'], scope_digest=prep['choices'], schemes=prep['letters'],
                         lineage=prep['lineage'], axis=prep['axis'], trial_operation=prep['trial_operation'],
                         target=prep['target'], sources=[dict(item['row'], number=n, version=item['saved'][0],
                         proof=item['proof'], configuration=item['info']) for n, item in prep['rows'].items()])
            if 'inputs' in prep:
                proof.update(chain=prep['chain'], ancestors=prep['ancestors'], feedback_reports=prep['feedback_reports'],
                             feedback_sources=prep['feedback_sources'], owner=prep['owner'], normalized=prep['schemes'],
                             records=prep['records'], same=prep['same'],
                             origins=[i['row'] for i in prep['inputs'] if not i['number']],
                             mapping=grouping.history_binding(db, graph, prep['records']))
            db.execute('INSERT INTO band_validation_report VALUES (?,?,?,?,?,?,?,?)',
                       (prep['ref'],prep['project'],tools.session_id,tools.request_id,prep['group'],
                        report['created'],json.dumps(proof),json.dumps(report, allow_nan=False)))
            from .session_history import SessionHistory
            from .llm import sensitive
            for i, (kind, payload) in enumerate(events):
                if sensitive(payload):
                    raise Problem('报告未能安全发布。')
                SessionHistory._append(db,tools.session_id,kind,payload,tools.request_id,origin='business_receipt',
                                       source_key=f'{tools.request_id}:{i}')
        check()
        db.commit()
        prep['visited'] = visited


def verify_files(ds, item, check):
    binary = band_snapshot.file_hash(ds.data_path, check)
    if (binary != item['row']['source_hash'] or references._file_stamp(ds) != item['stamp']
            or cube_content_hash(band_snapshot.file_hash(ds.header_path, check),binary) != item['saved'][3]):
        raise Problem(STALE)


def compute_image(tools, prep, n, background, check):
    item = prep['rows'][n]
    cube, sessions = item['row']['cube_id'], tools.annotations
    resources = sessions.resources
    amount = item['pixels']*80 + 32*1024**2
    with resources.validation_budget(amount) if resources else nullcontext():
        with connect_database(tools.service.database) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            recheck(db, tools, prep, check, executing=True)
            ds, _ = tools.service.registry.readable(cube, db=db)
            verify_files(ds, item, check)
            with sessions._lock, snapshots.publication_lock():
                snap = references.confirmed_snapshot(sessions, db, cube, item['saved'][2:5])
                if snap.version_id != item['saved'][0]:
                    raise Problem(STALE)
                snapshots.check(sessions, snap)

        def first_read():
            if (prep['operation'],cube) not in prep['visited']:
                audit(tools, prep, check, begin=n)

        prediction, images = scoring.predict(ds, prep['schemes'], check, first_read)
        if isinstance(prediction, dict):
            result = prediction
        else:
            masks = scoring.truth(snap)
            if (int(masks[0].sum()), int(masks[1].sum())) != (item['foreground'], item['candidate']):
                raise Problem(STALE)
            result, images = scoring.score(prediction, images, masks, background, prep['card']['limit'], check)
        snapshots.check(sessions, snap)
        verify_files(ds, item, check)
        audit(tools, prep, check, finish=n)
        prep['completed'].append(n)
        return result, images


def facts(plan):
    if not plan:
        return {}
    return dict(grouping=plan['grouping'], protocol=plan['protocol'], group_count=len(plan['groups']),
                **({'objective': plan['objective']} if plan['objective'] else {}))


def describe(plan, group=None):
    goal = '实物' if plan['grouping'] == 'object' else '批次及实物'
    lines = [f"按{goal}关联，已知 {plan['objects']} 个实物、{plan['batches']} 个批次，"
             f"{len(plan['groups'])} 个{'暂定' if plan['errors'] else '不可拆'}组。"]
    for g in plan['groups']:
        if not group or group == g['id']:
            lines.append(g['id']+' · 第'+'、'.join(map(str, g['numbers']))+'张。'+'；'.join(g['basis']))
    return '\n'.join(lines+[re.split(r'[， ]区域 ', e)[0] for e in plan['errors'][:5]])


def explain(report, letters, text, group, numbers):
    plan, stats = report['grouping'], report['statistics']
    chosen = [g for g in plan['groups'] if not group or g['id'] == group]
    if not chosen or group and not set(numbers) <= set(chosen[0]['numbers']):
        raise Problem('组号或图片不在该报告对应组内，请对照原报告。', 'group')
    if re.search('为什么只有.*组|归在一起|分在一起|独立组|不可拆|分组依据', text):
        return [describe(plan, group)]
    if numbers:
        return []
    metric = next((k for k, words in METRIC_WORDS.items() if re.search(words, text, re.I)),
                  plan['objective'] or plan.get('focus') or 'recall')
    title = group_scoring.NAMES[metric]
    data = stats['metrics'][metric]
    count = len(data['groups'])
    base = report['plans'][0]['letter']
    lines = [f"固定方案 · {title}可比 {count}/{len(plan['groups'])} 组。"]
    if group and '去掉' not in text:
        lines.append(describe(plan, group))
        for m, name in group_scoring.NAMES.items():
            detail = stats['groups'][group]['metrics'][m]
            scores = '、'.join(f"{l} {v:.2%}" for l, v in detail['rates'].items() if l in letters)
            lines.append(name+' '+(scores or '不可算')+
                         ''.join(f" 第{n}张{why}" for n, why in detail['excluded'].items()))
    if count < 2:
        lines.append('证据不足，不作跨组判断。')
        for gid in data['groups']:
            values = stats['groups'][gid]['metrics'][metric]['rates']
            lines.append(gid+' '+ '、'.join(f"{l} {values[l]:.2%}" for l in letters))
    else:
        if len(letters) > 1 and len(data['numbers']) == len(report['rows']):
            deviations = {l: data['values'][l]['sd'] for l in letters}
            smallest = min(deviations.values())
            stable = [l for l in letters if deviations[l] == smallest]
            lines.append('、'.join(stable)+' 的组间样本标准差'+('并列最小' if len(stable)>1 else '最小')+
                         '，仅描述本次该指标的波动。')
        for l in letters:
            item = data['values'][l]
            lines.append(f"{l} 组等权 {item['mean']:.2%}，组间样本标准差 {item['sd']:.2%}。")
            if l == base:
                continue
            d = data['differences'][l]
            lines.append(f"{l} − {base} 平均 {d['mean']:+.2f} 个百分点，改善 {d['better']}、持平 {d['same']}、下降 {d['worse']} 组。")
            if 'without' in d:
                lines.append(f"去掉一组后的差异范围 {d['low']:+.2f} 至 {d['high']:+.2f} 个百分点，"
                             f"影响最大 {'、'.join(d['influential'])}，{'有' if d['reversal'] else '无'}方向反转。")
                if group:
                    change = d['without'].get(group)
                    lines.append(f"去掉 {group} 后 {change['mean']:+.2f} 个百分点，"
                                 f"{'方向反转' if change['reversed'] else '未反转'}。" if change else group+' 未参与该项。')
            elif re.search('去掉|影响', text):
                lines.append('至少三个可比组才分析逐一移除的影响。')
    if selection := stats.get('selection'):
        result = selection['metrics'][metric]
        score = f"{result['mean']:.2%}" if result['n'] else '不可算'
        lines.insert(0, f"逐组重选规则 · 留出{title} {score}，{result['n']}/{len(selection['folds'])} 折。仅评价选择规则。")
        for fold in selection['folds']:
            if group and fold['held'] != group:
                continue
            outcome = fold.get('reason') or fold['missing'].get(metric) or f"{fold['held_scores'][metric]['score']:.2%}"
            lines.append(f"留出 {fold['held']}，选 {fold['selected'] or '无'}，{title} {outcome}。")
    if count < 2 or re.search('为什么|不可比|不可算|没法算|没有', text):
        for gid, detail in stats['groups'].items():
            lines.extend(f"{gid} 第{n}张 {why}" for n, why in detail['metrics'][metric]['excluded'].items())
    return lines


def receipt(ref, report, numbers=(), schemes=(), text='', group=None):
    letters = schemes or [p['letter'] for p in report['plans']]
    rows = [r for r in report['rows'] if not numbers or r['number'] in numbers]
    if (numbers and len(rows)!=len(numbers)) or not set(letters) <= {p['letter'] for p in report['plans']}:
        raise Problem('最近报告不含该编号或方案，请在原报告卡查看。', 'images')
    sums = scoring.aggregate(rows, letters)
    parts = []
    for letter, tiny in sums['small'].items():
        if tiny['small']:
            parts.append(f"{letter} 完全漏选 {tiny['missed']}/{tiny['small']}，部分漏选 {tiny['partial']}")
    answer = ['小标注区域 · '+'；'.join(parts) if parts else '没有完整可评的小标注区域。']
    if not sums['included']:
        answer = ['没有可比图片，无法判断漏选差异。']
    if sums['included'] == len(rows) and len(parts)>1:
        misses = {k: v['missed'] for k,v in sums['small'].items()}
        fewest = [k for k,v in misses.items() if v == min(misses.values())]
        answer.insert(0, '、'.join(fewest) + (' 完全漏选数并列最少。' if len(fewest)>1 else ' 完全漏选的小标注区域更少。'))
    if numbers or re.search('只看.*小|不可比|原因|为什么|误选|IoU|漏选|差在哪|召回|精确率', text, re.I):
        for r in rows:
            prefix = f"第{r['number']}张 v{r['version']} "
            if r.get('error'):
                answer.append(prefix+r['error'])
                continue
            for l in letters:
                s = r['scores'][l]
                if re.search('只看.*小', text):
                    answer.append(prefix + f"{l} 完全漏选 {s['missed']}/{s['small']}，部分 {s['partial']}，不可评 {s['unrated']}"
                                  if s['small'] else prefix + f"{l} 无完整可评小区域，不可评 {s['unrated']}")
                    continue
                values = f"{l} 阈值 {s['threshold']}，命中 {s['tp']}，漏选 {s['fn']}，召回 {s['recall']:.2%}"
                if s.get('fn_threshold') is not None:
                    values += f"（未通过阈值 {s['fn_threshold']}，通过后因面积过滤 {s['fn_area']}）"
                if s['fp'] is not None:
                    values += f"，误选 {s['fp']}，IoU {s['iou']:.2%}"
                    if s.get('fp_fill'):
                        values += f"（填孔引入 {s['fp_fill']}）"
                    values += f"，精确率 {s['precision']:.2%}" if s['precision'] is not None else '，无预测正例，精确率无分母'
                else:
                    values += ('，核实背景全部失效' if r['background_confirmed'] else '，缺少已核实背景')
                    values += '，无法计算 IoU、精确率和背景误选率'
                answer.append(prefix+values)
        if len(letters)>1 and not re.search('只看.*小', text):
            plans = [p for p in report['plans'] if p['letter'] in letters]
            changes = [name for k,name in (('band','波段'),('threshold','阈值规则'),('fill','填孔'),
                       ('min_area','最小面积'),('polarity','方向')) if len({p[k] for p in plans})>1]
            if changes:
                answer.append('方案差异为'+'、'.join(changes)+'。请对照同图漏选和误选位置，无法仅凭计数确定物理原因。')
    elif sums['included']:
        values = sums['metrics']['recall']['values']
        answer.append('合并召回 '+ '、'.join(f"{l} {values[l]['pooled']:.2%}" for l in letters)+'。')
    if sums['included'] != len(rows):
        answer.append(f"仅 {sums['included']}/{len(rows)} 张可比，不能据此判定整组优胜。")
    if any(r['reused'] for r in rows):
        answer.append('含复用开发数据，不作为新的独立验证。')
    plan = report.get('grouping')
    if group and not plan:
        raise Problem('原报告仅有逐图依据，按实物或批次比较请重新准备。', 'group')
    if plan:
        grouped = explain(report, letters, text, group, numbers)
        if grouped:
            answer = grouped
        answer.extend(plan['warnings'][:4])
        if sums['included'] != len(rows):
            answer.append('有图片不可比，不作整体优胜判断。')
        answer.append('仅限本次分组开发数据。手绘、身份和外部使用史依赖声明，组间波动不代表置信区间或最终性能。')
    else:
        answer.append(LIMIT)
    return dict(validation_id=ref, stage='report', schemes=''.join(p['letter'] for p in report['plans']),
                total=len(rows), scope=report['scope'], included=sums['included'], comparison=answer[0],
                **facts(plan), **report.get('context', {}), local_answer='\n'.join(answer))


def read_report(db, tools, ref=None):
    tools.resolve(TOOL)
    project = projects.current(db)
    if not db.execute('SELECT 1 FROM desktop_project WHERE singleton=1 AND project_id=?',(project,)).fetchone():
        raise Problem(STALE)
    saved = db.execute("""SELECT id,evidence,report,group_id FROM band_validation_report
        WHERE project_id=? AND session_id=? AND (? IS NULL OR id=?) ORDER BY rowid DESC LIMIT 1""",
        (project,tools.session_id,ref,ref)).fetchone()
    if not saved:
        return None
    key, proof, report, trial = saved
    data = json.loads(proof)
    members, _ = _members(tools, db)
    graph = use.Graph(db)
    logged = dict(db.execute("""SELECT cube_id,binary_hash FROM image_source_use WHERE project_id=?
        AND operation=? AND purpose='band_validation' AND verified=1""",(project,data['operation'])))
    if logged != {r['cube_id']:r['source_hash'] for r in data['sources']}:
        raise Problem(use.UNRECORDED)
    for row in [data['generation'], *data['sources']]:
        if row['cube_id'] not in members:
            raise Problem(STALE)
        graph.protect(row)
    result = json.loads(report)
    if ref is None:
        result['context'] = dict(trial_id=trial, choices_key=data['scope_digest'],
                                 pending_numbers=json.dumps([r['number'] for r in result['rows']]),
                                 same_images=json.dumps(data.get('same', [])))
    if 'grouping' in result:
        for row in data['origins']:
            if row['cube_id'] not in members:
                raise Problem(STALE)
            graph.protect(row)
        try:
            changed = (grouping.history_binding(db, graph, data['records']) != data['mapping']
                       or grouping.lineage(db, dict(data, project=project))[0] != data['chain'])
        except (Problem, DataError, ValueError, KeyError):
            changed = True
        if changed:
            result['grouping']['warnings'].insert(0, '映射、版本或继承依据已变化，历史独立性存疑，请重新准备。')
    return key, result


def recall(tools, args):
    previous = prior_read(tools)
    with connect_database(tools.service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        if previous.get('stage') == 'prepare' and not re.search('报告|逐图结果', tools.annotation_original):
            cache = tools.service.band_trials
            with cache.lock:
                prep = cache.preparations.get(tools.session_id)
            if not prep or prep.get('claim') or prep['ref'] != previous.get('validation_id'):
                raise Problem(STALE)
            recheck(db, tools, prep, checker(tools))
            plan = prep['card'].get('grouping')
            if not plan or not set(args.schemes) <= set(prep['letters']):
                raise Problem('当前仅有准备卡，请核对候选与分组方式。')
            chosen = [g for g in plan['groups'] if not args.group or g['id'] == args.group]
            if not chosen or not set(args.images) <= {n for g in chosen for n in g['numbers']}:
                raise Problem('当前预览中无此组或图片，请核对编号。', 'group')
            return dict(stage='prepare', trial_id=prep['group'], validation_id=prep['ref'],
                        schemes=''.join(prep['letters']), scope=prep['card']['scope'], total=len(prep['rows']),
                        choices_key=prep['choices'], pending_numbers=json.dumps(list(prep['rows'])),
                        same_images=json.dumps(prep['same']), **facts(plan),
                        local_answer='当前分组预览，尚未评分。'+describe(plan, args.group))
        saved = read_report(db, tools)
        if not saved:
            raise Problem('当前会话没有已发布的开发验证报告。请先准备并明确开始验证。','mode')
        summary = receipt(*saved, args.images, args.schemes, tools.annotation_original, args.group)
        summary['local_answer'] = '历史报告 · '+saved[1]['created'][:16]+' UTC\n'+summary['local_answer']
        return summary


def status(prep):
    visited = [n for n,r in prep['rows'].items() if r.get('row') and
               (prep.get('operation'),r['row']['cube_id']) in prep['visited']]
    names = lambda items: '、'.join(map(str,items)) or '无'
    return (f"已完成 {names(prep['completed'])}，已登记未完成 {names(n for n in visited if n not in prep['completed'])}，"
            f"未访问 {names(n for n in prep['rows'] if n not in visited)}。保留访问记录，请核对后重新准备。")


def view(tools, workspace, ref, number, review=None):
    cache = tools.service.band_trials
    tools.annotation_workspace = workspace
    with connect_database(tools.service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        saved = read_report(db, tools, ref)
        if saved:
            if review:
                raise Problem(STALE)
            if not number:
                return saved[1]
            with cache.lock:
                item = cache.validation_images.get((ref,number))
                if item and item[0] > monotonic():
                    return dict(images=item[1])
            raise Problem('本地差异图已过期，保留原图统计。')
        with cache.lock:
            prep = cache.preparations.get(tools.session_id)
        if not prep or prep['ref'] != ref or number or prep['expires'] <= monotonic():
            raise Problem(STALE)
        tools.resolve(TOOL)
        if prep['project'] != projects.current(db):
            raise Problem(STALE)
        if prep.get('claim'):
            _members(tools, db)
            return dict(interrupted=status(prep))
        recheck(db,tools,prep,checker(tools))
        if review:
            if ('inputs' not in prep or prep['grant'] != review['preparation']
                    or not cache.compute_lock.acquire(blocking=False)):
                raise Problem(STALE)
            try:
                updated = dict(prep)
                config = {k: review.get(k) for k in ('grouping', 'protocol', 'objective')}
                try:
                    configure(db, updated, cache.get(tools, prep['group']), workspace, config, review['edits'])
                except Problem as exc:
                    return dict(interrupted=str(exc))
                with cache.lock:
                    if cache.preparations.get(tools.session_id) is not prep or prep.get('claim'):
                        raise Problem(STALE)
                    prep = cache.preparations[tools.session_id] = updated
            finally:
                cache.compute_lock.release()
        return dict(prep['card'], preparation=prep['grant'], expires_in=max(0,int(prep['expires']-monotonic())))


def execute(tools, action, prep, check):
    manual, background = action['manual'], action['background']
    card = prep['card']
    if card.get('grouping', {}).get('errors'):
        raise Problem('有未解决的分组问题，请核对来源并重新预览。')
    if (not all(r['ready'] for r in card['rows']) or len(set(manual))!=len(manual)
            or set(manual) != {r['number'] for r in card['rows'] if not r['declared']}
            or len(set(background))!=len(background)
            or not set(background) <= {r['number'] for r in card['rows'] if r['candidate']}):
        raise Problem('请逐图核对声明、背景范围和排除原因，不能跳过图片。')
    prep['declarations'] = dict(manual=manual, background=background,
                                carried=[r['number'] for r in card['rows'] if r['declared']])
    prep['claim'] = digest(dict(ui_action=action,workspace=tools.annotation_workspace))
    prep['operation'] = use.digest([prep['ref'],prep['claim'],prep['frozen']])
    with connect_database(tools.service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        snap, graph = recheck(db,tools,prep,check,executing=True)
        fresh = band_snapshot.read(tools,tools.annotation_workspace,check,transaction=db,strokes=snap['strokes'])
        if fresh['binding'] != snap['binding']:
            raise Problem(STALE)
    details, drawings = [], {}
    for row in card['rows']:
        n = row['number']
        check()
        result, images = compute_image(tools,prep,n,n in background,check)
        keys = use.tokens(prep['rows'][n]['row'])
        details.append(dict(row, **result, reused=bool(keys & (graph.validated | graph.feedback | graph.tuned)),
                            background_confirmed=n in background))
        if images:
            drawings[(prep['ref'],n)] = (prep['expires'],images,sum(map(len,images.values())))
            while sum(v[2] for v in drawings.values()) > IMAGES:
                drawings.pop(next(iter(drawings)))
    report = dict(card,stage='report',created=datetime.now(timezone.utc).isoformat(),rows=details,
                  summary=scoring.aggregate(details,prep['letters']))
    report.update(context=dict(trial_id=prep['group'], pending_numbers=json.dumps(list(prep['rows'])),
                               choices_key=prep['choices'], same_images=json.dumps(prep['same'])))
    if 'grouping' in report:
        report['statistics'] = group_scoring.summarize(report['grouping'], details, prep['letters'])
    summary = receipt(prep['ref'],report)
    report.pop('context')
    summary['trial_id'] = prep['group']
    summary['trial_level'] = card['level']
    content = summary.pop('local_answer')
    events = [('step',dict(seq=1,tool=START,status='ok',operation_receipt=True,result_summary=summary)),
              ('done',dict(content=content,step_count=1,task_result='observed',
                           request_status='finished',reply_status='replied'))]
    audit(tools,prep,check,publish=(report,events))
    cache = tools.service.band_trials
    with cache.lock:
        cache.validation_images.update(drawings)
        size = sum(v[2] for v in cache.validation_images.values())
        while size > IMAGES:
            size -= cache.validation_images.popitem(last=False)[1][2]
    return events


def dispatch(tools, action):
    cache = tools.service.band_trials
    if not cache.compute_lock.acquire(blocking=False):
        yield 'error',dict(code='BAND_BUSY',detail='正在计算，请稍后读取报告。')
        return
    prep = None
    try:
        with cache.lock:
            prep = cache.preparations.get(tools.session_id)
        if not prep or prep['grant'] != action['preparation'] or prep.get('claim'):
            prep = None
            raise Problem('已处理或准备已失效，请回看报告或重新准备。')
        if control := getattr(tools, 'control', None):
            control.begin('tool')
        with tools.service.registry.recycle.coordinator.job():
            events = execute(tools,action,prep,checker(tools))
    except RequestCancelled:
        detail = '已停止开发验证。' + (status(prep) if prep else '未开始计算。')
        events = [('error',dict(code='BAND_VALIDATION_INTERRUPTED',detail=detail))]
    except Exception as exc:
        detail = str(exc) if isinstance(exc,Problem) else STALE
        if isinstance(exc, sqlite3.Error):
            detail = use.UNRECORDED
        if isinstance(exc, DataError) and exc.payload.detail == use.RESERVED:
            detail = use.RESERVED
        if isinstance(exc,MemoryError) or getattr(exc,'code',None)=='CACHE_MEMORY_BUDGET':
            detail = '内存预算不足，请减少图片或释放资源。'
        if prep and prep.get('claim'):
            detail += status(prep)
        events = [('error',dict(code='BAND_VALIDATION_FAILED',detail=detail))]
    finally:
        cache.compute_lock.release()
    yield from events
