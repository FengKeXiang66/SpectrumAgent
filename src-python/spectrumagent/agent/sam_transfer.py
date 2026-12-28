"""Direct-language selectors for a SAM plan. No execution authority in tool arguments."""
import re
from copy import deepcopy
from time import monotonic

from .annotation_selection import invalid
from .authorization import annotation_text, explicit_scope
from .band_eligibility import previous
from .sam_intent import LETTER, TOOL

CAPABILITIES = ('已有 SAM 原始轮廓时，可比较内缩 0–10 像素和最小面积 4–10000 平方像素，'
                '每次最多 3 张、4 个方案。可以说“把 B 带入已选图片，先看方案”。'
                '改密度要另行搜索。正式处理需单独确认，保存另行操作。其他能力可直接问我或查看右栏速查。')
ORDINAL = re.compile(r'第\s*([一二三四1234])\s*(?:个|项|种|套)(?:方案)?')
DOMAIN = re.compile('SAM|轮廓|自动标注', re.I)
ADOPT = re.compile('带入|代入|套用|用到|用于|应用到|采用|正式方案|准备方案|按.+(?:处理|标注|准备)|就用|换成|拿.+处理|使用.+(?:图|那批)|用.+(?:标注|处理|预览|方案$)|带到|正式标注|用.*这张|用.*那批')
REUSE = re.compile('能复用|可复用|已有轮廓|(?<!没)有(?:原始)?(?:轮廓|缓存)|复用(?:原始|已有|原)?轮廓|只复用|仅复用')
FIRST = re.compile('首次|新图|新图片|第一次|没有原请求|未生成')
RESCAN = re.compile('重新分割|重搜|重新搜索|重新生成轮廓')
TRIAL = re.compile('代表图|试算(?:过)?的?(?:图|这|那|几|范围|成员)|参与试算')
INTAKE = re.compile('导入(?:的|批次|清单|这批|那批)|刚导入')
DETAIL = re.compile('明细|详情|逐图|哪些图|哪几张|哪批|不可处理|不能处理|为什么|什么原因|参数是多少|改了什么|哪些参数|什么范围|哪一批|看.*参数|范围是|第[0-9]+页|下一页')
DENSITY = re.compile(r'(?:密度|每边点数)[改换调设为到成是用\s]*(\d+)(?![\d.])')
OTHER = re.compile('训练|推理|波段|阈值|预处理|划分|开发验证')
CAPABILITY = re.compile('能调|可调|能做什么|支持什么|哪些(?:工具|功能|参数|能力)|有什么功能|怎样调|怎么调')
COPY = re.compile(r'(?:以|复制|沿用)(?:原|刚才的)?试算(?:清单)?第\s*(\d{1,5})\s*张(?:图)?(?:的实际参数|为准)')


def context(tools):
    service = getattr(tools, 'service', None)
    state = getattr(service, 'annotation_dialogue', {}).get(getattr(tools, 'session_id', None))
    choice = state.sam_choice if state else None
    # A live cache alone does not make this turn an answer to a SAM question.
    if (choice and choice['source']['expires'] > monotonic() and choice.get('request')
            and previous(tools, 'automatic.plan', request_id=choice['request']).get('stage')
            in ('scope', 'preview', 'details')):
        return choice


def requested(text, tools=None):
    """Only an explicit SAM reference or the preceding receipt can focus planning."""
    if not text or OTHER.search(text) or re.search('重试|进度|失败原因|未尝试|未检出', text):
        return False
    choice = context(tools)
    if choice and (DETAIL.search(text) or COPY.search(text) or DENSITY.search(text) or REUSE.search(text) or
                   re.search('只用|仅用|只处理|仅处理|剩下的先不动|换成|就用|换到|改用|首次生成|重新分割', text)
                   or re.fullmatch(r'(?:就|那就|用|选|只要|只看|仅|只)?(?:当前图(?:片)?|这张图?|已选.*|刚才选.*|刚导入.*|导入批次|代表图.*|试算图.*|有缓存.*|可复用.*|新图.*|首次.*|重新分割.*|[A-D])', text.strip(' 。！!'), re.I)):
        if not re.search(r'(?:面积|内缩|半径).{0,8}\d|再试算|再看看|再比|比较|比.*少', text):
            return True
    has_group = getattr(getattr(tools, 'service', None), 'sam_trials', None)
    return bool((LETTER.search(text) or ORDINAL.search(text) or choice or '刚才的方案' in text)
                and ADOPT.search(text) and (choice or has_group and has_group.latest(tools)
                    and (DOMAIN.search(text) or previous(tools, TOOL).get('sam_group')))
                and not re.search('少多少|少了|再看看|再试算|再比|比较|对比', text))


def selectors(turn, args, entry, prior):
    text = annotation_text(turn.text).strip()
    instruction = re.sub(r'(?:不要|不用|别|先不|暂不)(?:运行|执行|开始|启动|跑|提交|保存)', '', COPY.sub('',text))
    if (text != turn.text or re.search(r'上[一次]组|旧组|之前那组|历史|他说|假如|如果|是否|能否|[?？#]|'
            r'不(?:要|用|想|采用|带入|处理|选|同意|复用|重新)|别(?:用|选|带入|采用|处理|复用|重新)|禁止|取消|保存|写入|删除|排除|除了|没有(?:原始)?(?:轮廓|缓存)|'
            r'单物|单主体|提纯|参考|视图|生成器|权重|伪彩|目录|类别|(?:前|第)[一二三四五六七八九十\d]+张', instruction)
            or OTHER.search(text)):
        raise invalid('未更改方案。请单独指定最新 SAM 方案和目标范围。')
    if re.search(r'内缩|半径|去边|面积|像素', text):
        raise invalid('要改内缩或面积，请先试算新值，再带入新方案。')
    if args.model_fields_set - {'operation', 'scope', 'sam_trial_letter', 'density', 'images'}:
        raise invalid('带入时只接受方案和范围，不能叠加其他参数。')
    tools = turn.machine.tools
    last = previous(tools, TOOL)
    focused = last.get('sam_group') == entry['group']
    if last.get('sam_group') and not focused:
        raise invalid('刚才的试算组已经失效，请重新试算。')
    if not prior and not ADOPT.search(text):
        raise invalid('请明确要带入的 SAM 方案。')
    if not prior and not focused and not re.search('最新组|最新一组|最近一组', text):
        with tools.service.sam_trials.lock:
            groups = tools.service.sam_trials.owned(tools)
            if any(g is not entry and any(k in g['letters'] for k in LETTER.findall(text.upper()))
                   for g in groups.values()):
                raise invalid('有多组同名字母。你要带入最新一组 SAM 的哪个方案？')
    if not DOMAIN.search(text) and not prior:
        if not focused or tools.service.band_trials.context(tools)[0] or tools.sam_lists.get('training'):
            raise invalid('你指的是最新一组 SAM 轮廓方案吗？请说明要带入的方案。')
    if re.search('旧|上一个|前一|第.{1,4}组|上组|上轮|原来的|之前的', text):
        raise invalid('只能带入最新一组 SAM 试算，请重新核对组和字母。')
    letters = LETTER.findall(text.upper())
    ordinals = ORDINAL.findall(text)
    if ordinals:
        order = (last.get('inspected') or last.get('schemes')) if focused else ''
        index = '一二三四1234'.index(ordinals[0]) % 4
        if len(ordinals) != 1 or not order or index >= len(order):
            raise invalid('请直接指定最新 SAM 组中要用的字母。')
        letters.append(order[index])
    if len(letters) > 1:
        raise invalid('这次要带入哪个 SAM 方案？')
    letter = letters[0] if letters else prior['source']['letter'] if prior else None
    if (not letter or letter not in entry['letters'] or
            args.sam_trial_letter and (not letters or args.sam_trial_letter != letter)):
        raise invalid('请指定最新 SAM 组中的一个方案（' + '、'.join(entry['letters']) + '）。')
    scope = explicit_scope(text)
    scopes = [s for s, present in ((scope, scope), ('intake', INTAKE.search(text)),
                                    ('trial', TRIAL.search(text))) if present]
    if len(scopes) > 1:
        raise invalid('本次要处理代表图、当前图、已选范围还是导入批次？')
    scope = scopes[0] if scopes else 'keep'
    if scope=='keep' and not prior and '那批' in text and turn.memory.get('annotation_chosen'):
        scope='chosen'
    if args.scope not in ('keep', scope):
        raise invalid('请明确目标范围，不能由助手扩大或替换。')
    density = DENSITY.findall(text)
    if ('密度' in text or '每边点数' in text or args.density is not None) and (
            len(density) != 1 or int(density[0]) not in (8,16,24,48,64)
            or args.density is not None and int(density[0]) != args.density):
        raise invalid('新搜索密度可选 8、16、24、48、64。32 仅能复用历史缓存。')
    if re.search(r'\d', ORDINAL.sub('', DENSITY.sub('', re.sub(r'(?<![a-zA-Z0-9])[Dd]\d+(?![a-zA-Z0-9])', '', instruction)))):
        raise invalid('请用当前图、代表图或已选范围指定目标，调整数值请先试算。')
    reuse = REUSE.search(text)
    first = FIRST.search(text)
    rescan = RESCAN.search(text)
    if sum(map(bool, (reuse, first, rescan))) > 1 or reuse and density:
        raise invalid('复用、首次生成和重新分割要分别确认。这次选哪一种？')
    path = 'verify' if reuse else 'start' if first else 'resegment' if rescan else None
    if not path and prior and '剩下的先不动' in text:
        options = {r['path'] for r in prior['results'].values()} - {'blocked'}
        if len(options)==1:
            path = options.pop()
    if args.operation not in ('adjust','verify',path) and not (density and args.operation == 'resegment'):
        raise invalid('新搜索需要明确指定首次生成或重新分割。')
    return letter, scope, path, int(density[0]) if density else None


def evidence(turn, db, group, letter, copy_number=None):
    """Reopen the live proof, including actual bytes. Never replay or renew a trial."""
    from spectrumagent.annotation import contours, sam_replay, review
    from . import sam_snapshot, sam_trials
    tools = turn.machine.tools
    cache = turn.service.sam_trials
    entry = cache.latest(tools)
    if not entry or entry['group'] != group or letter not in entry['letters']:
        raise invalid(sam_snapshot.EXPIRED)
    workspace = tools.annotation_workspace or {}
    # A detached assistant may use the same frozen image, never a changed focus.
    # The original cube and focus timestamp remain part of the selection key.
    sam_trials.recheck(db, tools, workspace, entry, turn.check, frozen_plan=True)
    selection = entry['selection']
    patch = entry['plans'][entry['letters'].index(letter)]
    proven = {}
    for i, cube in enumerate(selection['cubes']):
        proof = entry['proofs'][i].get(letter)
        origin = entry['origins'][i]
        if not proof or not origin:
            continue
        ds, _, actual = sam_snapshot.context(db, tools, selection, i, turn.check)
        if not origin.get('operation') or any(origin[k] != v for k,v in actual.items()):
            raise invalid(sam_snapshot.EXPIRED)
        job = review.latest(db, cube)
        raw = contours.load_bound(db, cube, job, ds.shape[:2])
        req = job['request']
        base = dict(radius=req['edge_trim_radius'], minimum=req['min_pixels'])
        if (origin['raw_key'] != contours.bound_key(job) or origin['search'] != job['search_key']
                or raw['density'] != job['statistics']['density']
                or any(proof[k] != v for k, v in (base | patch).items()) or not proof['digest']):
            raise invalid(sam_snapshot.EXPIRED)
        item = next((r for r in entry['view']['images'][i]['rows'] if r['letter']==letter), None)
        if not item or 'pixels' not in item:
            raise invalid(sam_snapshot.EXPIRED)
        proven[cube] = dict(proof=proof, origin=origin, job=job['job_ref'], empty=item['pixels']==0)
    if not proven:
        raise invalid(f'没有图片成功试算 {letter}，请重新试算。')
    if copy_number is not None:
        if patch or copy_number not in selection['numbers']:
            raise invalid('仅未指定变更的原配置可按试算清单中的一张图复制，请核对来源。')
        base = proven.get(selection['cubes'][selection['numbers'].index(copy_number)])
        if not base:
            raise invalid('所指图片没有成功证明，请重新试算。')
        patch = {k:base['proof'][k] for k in ('radius','minimum')}
    stamp, weight = sam_replay.weights(tools.annotations.sam_engine, turn.check)
    if any(p['origin']['weight'] != weight or p['origin']['stamp'] != stamp for p in proven.values()):
        raise invalid(sam_snapshot.EXPIRED)
    if cache.latest(tools) is not entry:
        raise invalid(sam_snapshot.EXPIRED)
    return deepcopy(dict(group=group, letter=letter, selection=selection, patch=patch,
                         proven=proven, copy_number=copy_number, expires=entry['expires'],
                         weights=weight, weight_stamp=list(stamp)))


def focus(turn, db):
    workspace = turn.machine.tools.annotation_workspace or {}
    row = db.execute('SELECT cube_id,updated_at FROM agent_canvas_focus WHERE session_id=?', (turn.sid,)).fetchone()
    return (row, workspace.get('cube_id'))


def member(turn, db, row, source, density, path, defaults, graph):
    from spectrumagent.annotation import automatic_preflight as pf, review, schemes, image_class, class_binding
    from spectrumagent.experiments import source_use
    from . import automatic_dialogue as auto
    from .band_snapshot import file_hash
    cube = row['cube_id']
    prep = turn.service.preparation
    engine = prep.automatic
    proof = source['proven'].get(cube)
    if not proof and cube in source['selection']['cubes']:
        raise invalid('该图所选字母试算失败，请在原图重新试算')
    if not row['available'] or row['status']=='processing':
        raise invalid('正在处理' if row['status']=='processing' else '源文件不可用')
    if row['status'] in ('failed','canceled','skipped') and not row.get('job_ref'):
        raise invalid('上次失败或未尝试，请从原任务重试')
    workspace = turn.machine.tools.annotation_workspace or {}
    canvas = workspace.get('band_canvas') or {}
    if workspace.get('cube_id') == cube and (canvas.get('unfinished') or canvas.get('strokes')
            or canvas.get('revision',row['revision']) != row['revision']):
        raise invalid('工作台正在编辑或版本已变化，请先核对画布')
    graph.protect(source_use.image(cube, None))
    state = pf.eligible(engine, db, cube)
    prev = review.latest(db, cube)
    if (prev is None) != (state == 'new'):
        raise invalid('原任务需单独核对或重试')
    if not source['patch'] and not proof:
        raise invalid('此方案没有可迁移的改动，请先明确以哪张图的实际参数为准')
    if prev:
        req = prev['request']
        if (req.get('reference_id') or prev.get('scheme_input') or schemes.purification(prev['scheme'])
                or schemes.uses_index(prev['scheme']) or prev.get('inner_dark')):
            raise invalid('原图使用提纯、参考或指数方案，请从工作台原方案处理')
        if prev.get('mode') not in (None, 'expected') or bool(prev.get('folder_check')) != bool(prev.get('mode')):
            raise invalid('需保留原目录批次，请在工作台按原关联范围处理')
        image_class.verify_job(db, cube, prev, engine)
        if prev.get('needs_refresh') or prev.get('refresh') or prev.get('error'):
            raise invalid('原任务已变化，请先核对原结果')
        base = dict(radius=req['edge_trim_radius'], minimum=req['min_pixels'], density=req['points_per_side'])
        mode = prev.get('mode')
        single = bool(prev.get('single_object'))
        label = prev['image_label_id']
        actual = prev['statistics']['density']
        if not (actual == base['density'] or base['density']==8 and actual==16):
            raise invalid('历史密度依据异常，请核对原任务')
        op = 'resegment' if path=='resegment' or density and density != base['density'] else 'verify'
        if op == 'resegment' and (single or base['density']==32 and not density):
            raise invalid('单主体或历史密度不能直接重搜，请核对工作台设置或明确新的合法密度')
    else:
        base = {k: defaults[k] for k in auto.PARAMETERS}
        single = defaults['single']
        mode = None if defaults['source']=='manual' else 'expected'
        label = defaults.get('image_label_id')
        actual, op = None, 'start'
    plan = schemes.template('folder_spectral' if mode else 'manual')
    if prev and (prev['scheme'] != plan or prev.get('single_object') and not mode):
        raise invalid('原分割条件与普通 SAM 不同，请在工作台保留原配置')
    if mode:
        mapping = class_binding.mapping(db, cube)
        if not mapping or not mapping.get('label_id') or label and mapping['label_id'] != label:
            raise invalid('请先核对图片的预期类别和映射')
        label = mapping['label_id']
    if not label:
        raise invalid('缺少有效前景类别，请先指定')
    proposed = base | source['patch']
    if proof and source['copy_number'] is None:
        proposed.update({k: proof['proof'][k] for k in ('radius','minimum')})
    if density:
        proposed['density'] = density
    if op=='verify' and proposed==base:
        raise invalid('参数无变化，不重复处理')
    ds, _ = prep.registry.readable(cube, raw=False, db=db)
    from spectrumagent.dataset_version.store import cube_content_hash
    binary = file_hash(ds.data_path, turn.check)
    content = cube_content_hash(file_hash(ds.header_path, turn.check),binary)
    isolation = pf.isolation(db, cube, binary, graph)
    config = dict(**proposed, operation=op, source='expected' if mode else 'manual',
                  image_label_id=None if mode else label, radius_set=True, minimum_set=True,
                  density_set=True, single=single, use_reference=False, transfer=True)
    report = pf.collect(prep, db, [row], config, plan, turn.check, views=turn.views,
                        bindings=turn.sam_bindings, weights=source['weights'])
    if not report['members']:
        raise invalid(next(iter(report['skips'])))
    m = report['members'][cube]
    if m['hash'] != content:
        raise invalid('图片来源发生变化，请核对后再试')
    if proof and (m['hash'] != proof['origin']['source'] or op=='verify' and m['cache'] != proof['origin']['raw_key']):
        raise invalid('试算来源或原始缓存变化，请重新试算')
    if mode and prev:
        bound = class_binding.scope(db, [cube], mode, None, None, None)
        if class_binding.bind(db, cube, None, m['hash'], bound[cube]) != prev['folder_check']:
            raise invalid('原类别绑定已变化，请核对预期类别')
    m.update(isolation=isolation, binary=binary, single=single, label=label, mode=mode,
             weight_stamp=source['weight_stamp'],
             operation=op, original=base if prev else None, actual=actual,
             trial=bool(proof and op=='verify' and source['copy_number'] is None), source_proof=turn.sam_digest)
    return m


def classify(turn, db, rows, source, density, path, defaults):
    from spectrumagent.data import DataError
    from spectrumagent.experiments import source_use
    from .mapping_tools import clean
    from .annotation_status import _names
    from .annotation_observation import _display
    turn.sam_bindings = {cube: digest for _,cube,digest in turn.members} if turn.machine.tools.work else None
    turn.sam_digest = source_use.digest(source)
    graph = source_use.Graph(db)
    names = _names(db, rows)
    results = {}
    for row in rows:
        turn.check()
        cube = row['cube_id']
        try:
            m = member(turn, db, row, source, density, path, defaults, graph)
            item = dict(member=m, path=m['operation'])
        except DataError as exc:
            turn.check()
            item = dict(path='blocked', reason=clean(exc.payload.detail)[:115])
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            item = dict(path='blocked', reason='原图、配置或缓存无法核验，请在工作台检查')
        results[cube] = dict(item, name=_display(names[cube]))
    return results


LABEL = dict(verify='仅复用轮廓', start='首次生成', resegment='重新分割', blocked='不可处理')
SCOPE = dict(chosen='已选范围', current='当前图片', intake='当前导入批次', trial='原试算图',
             page='当前页', matches='全部匹配')


def describe(m):
    old = m['original']
    def change(k):
        return f"{old[k]}→{m[k]}" if old and old[k]!=m[k] else str(m[k])
    actual = (f"/{m['actual']}" if m['operation']=='verify' else
              f"（原实际 {m['actual']}，新值待搜索）" if old else '（实际待搜索）')
    return (f"内缩 {change('radius')} px、最小面积 {change('minimum')} px²，"
            f"密度{'请求/实际' if m['operation']=='verify' else ''} {change('density')}{actual}")


def summary(choice, ids):
    from collections import Counter
    results = choice['results']
    counts = Counter(r['path'] for r in results.values())
    source = choice['source']
    head = f"SAM {source['letter']} · {choice['description']} {len(results)} 张，"
    head += '、'.join(f"{v} {counts[k]}" for k,v in LABEL.items()) + '。'
    sample = [results[c]['member'] for c in ids] or [r['member'] for r in results.values() if 'member' in r]
    changes = list(dict.fromkeys(describe(m) for m in sample))
    if changes:
        if source['copy_number'] is not None:
            head += f"以试算第 {source['copy_number']} 张为准。"
        head += '。'.join(changes[:2]) + ('等，按图保留未改项。' if len(changes)>2 else '。')
    if len(source['proven']) < len(source['selection']['cubes']):
        head += f"该字母仅在 {len(source['proven'])}/{len(source['selection']['cubes'])} 张代表图试算成功。"
    empty = sum(p['empty'] for p in source['proven'].values())
    if empty:
        head += f"其中 {empty} 张试算前景为空。"
    if not ids:
        reasons = Counter(r['reason'] for r in results.values() if r['path']=='blocked')
        if reasons:
            head += '、'.join(f"{k} {v} 张" for k,v in reasons.most_common(2)) + '。'
        options = [LABEL[k] for k in LABEL if k!='blocked' and counts[k]]
        if len({m['mode'] for m in sample})>1 and len(options)==1:
            return head+'未提交。原图分别使用手动类别和预期映射，请分开选择。'
        return head+'未提交。'+('这次要处理哪一类？' if len(options)>1 else
            f'这次只选“{options[0]}”这组吗？' if options else '可追问逐图原因。')
    unseen = sum(not m['trial'] for m in sample)
    op = sample[0]['operation']
    head += f"本次{LABEL[op]} {len(ids)} 张，" + ('沿用原视图' if op!='start' else '自动选择伪彩波段')
    if op=='start':
        head += '，未改项沿用目标方案' if choice['inherited'] else '，新图默认内缩 1、面积 16、密度 8'
    head += '，使用' + ('每图预期类别' if sample[0]['mode'] else '已指定前景类别')
    head += f"，单主体 {sum(int(m['single']) for m in sample)} 张。"
    if unseen:
        head += f"{unseen} 张仅迁移参数，效果未试算。"
    if op!='verify':
        head += '将运行 SAM 搜索，耗时增加。' + ('会更新原轮廓。' if op=='resegment' else '')
    action = '复用轮廓处理' if op=='verify' else LABEL[op]
    return head+'尚未提交，处理后仍需另行保存。确认按此范围开始'+action+'吗？'


def details(turn, choice):
    results = list(choice['results'].values())
    blocked_only = bool(re.search('不能|不可|原因|为什么',turn.text)) or (
        '下一页' in turn.text and choice.get('blocked_only',False))
    if blocked_only:
        results = [r for r in results if r['path']=='blocked']
    page_match = re.search(r'第(\d{1,5})页', turn.text)
    page = int(page_match[1]) if page_match else choice.get('page',1)+1 if '下一页' in turn.text else 1
    lines = []
    for r in results[(page-1)*6:page*6]:
        info = r.get('reason')
        if not info:
            m = r['member']
            info = describe(m) + ('，单主体' if m['single'] else '，多物体')
            info += '，预期类别' if m['mode'] else '，手动类别'
            info += '，视图波段索引 ' + '/'.join(map(str,m['view']['bands']))
            info += '，已试算' if m['trial'] else '，未试算'
        lines.append(r['name']+' · '+LABEL[r['path']]+' · '+info)
    if page*6<len(results):
        lines.append(f'第 {page} 页，可继续问下一页。')
    turn.state.sam_choice = dict(choice, page=page, blocked_only=blocked_only, request=str(turn.machine.request_id))
    return dict(stage='details', kind='automatic', message=choice['note']+'\n'+
                ('\n'.join(lines) if lines else '没有符合条件的图片。'))


def validate(turn, db, choice, *, full=True):
    from spectrumagent.annotation import automatic_preflight as pf, contours, review
    from spectrumagent.experiments import source_use
    from .annotation_selection import read_rows
    src = choice['source']
    if (focus(turn,db) != choice['focus'] or
            evidence(turn,db,src['group'],src['letter'],src['copy_number']) != src):
        raise invalid('试算组或画布焦点已变化，请重新预览。')
    root = choice['root']
    if not root:
        return
    if root.expires <= turn.service.selections.clock():
        raise invalid()
    _, rows = read_rows(db,turn.sid,parent=root,check=turn.check)
    if full:
        turn.views = dict(choice['views'])
        if classify(turn,db,rows,src,choice['density'],choice['path'],choice['defaults']) != choice['results']:
            raise invalid('目标、来源、处理条件或可用范围已变化，请重新预览。')
    else:
        graph = source_use.Graph(db)
        for cube in choice['ids']:
            turn.check()
            m = choice['results'][cube]['member']
            pf.check_isolation(db,cube,m,graph)
            if m['cache']:
                job = review.latest(db,cube)
                if not job or contours.bound_key(job)!=m['cache']:
                    raise invalid('原始轮廓已变化，请重新试算。')
                ds,_ = turn.service.registry.readable(cube,raw=False,db=db)
                contours.load_bound(db,cube,job,ds.shape[:2])
    latest = turn.service.sam_trials.latest(turn.machine.tools)
    if not latest or latest['group'] != src['group'] or root.expires <= turn.service.selections.clock():
        raise invalid('试算组或选择已失效，请重新核对。')


def targets(turn, db, scope, args, source, prior, subset):
    from . import automatic_dialogue as auto
    from .annotation_selection import read_rows
    if scope=='keep' and prior and prior['root']:
        root = prior['root']
        turn.selections.restore_scope(root)
        _, rows = read_rows(db,turn.sid,parent=root,check=turn.check)
        if subset:
            rows = [r for r in rows if r['cube_id'] in subset]
        desc = prior['description']
    elif scope=='trial':
        origin,rows = read_rows(db,turn.sid,kind='session',requested=source['selection']['cubes'],check=turn.check)
        root = turn.selections.freeze(origin,rows,filters=(),parent=None,choice='members',page=1,page_size=5)
        desc = SCOPE[scope]
    else:
        if scope=='keep':
            if not turn.memory.get('annotation_chosen') or not re.search('那批|这批|刚才选|已选|所选', turn.text):
                return None, [], ''
            scope='chosen'
        root,rows = auto.resolve_root(turn,db,args.model_copy(update={'scope':scope}),None)
        desc = SCOPE[scope]
    rows = auto.select_rows(turn,db,rows,args)
    if args.images:
        desc += '中指定的图片'
    if len(root.members)!=len(rows):
        root = turn.selections.freeze(root.origin,rows,filters=(),parent=root,
                                      choice='members',page=1,page_size=5)
    return root,rows,desc


def preview(turn, args):
    from uuid import uuid4
    from backend.database import connect_database
    from . import automatic_dialogue as auto, sam_snapshot
    from .annotation_dialogue import Review
    turn.require_user()
    tools = turn.machine.tools
    tools.resolve('automatic.plan')
    entry = turn.service.sam_trials.latest(tools)
    prior = turn.state.sam_choice
    text = turn.text
    if CAPABILITY.search(text) and DOMAIN.search(text) and not re.search('刚才|这个方案|逐图',text):
        available = turn.service.automatic.sam.status()['available']
        return dict(stage='catalog',kind='automatic',message=('本地 SAM 可用。' if available else '本地 SAM 权重或运行库不可用。')+CAPABILITIES)
    if not entry:
        raise invalid(sam_snapshot.EXPIRED)
    if not hasattr(tools,'sam_lists'):
        tools.sam_lists = sam_snapshot.freeze(tools)
    if turn.before and turn.before.data.get('retry'):
        raise invalid('请先取消当前重试方案。')
    if turn.before and turn.before.kind!='automatic':
        raise invalid('请先完成或取消当前待确认方案。')
    if prior and (prior['source']['group']!=entry['group'] or previous(tools,TOOL)):
        prior = None
    if prior and not context(tools) and not (
            DETAIL.search(text) and turn.before and turn.before.data.get('sam') and prior['ids']):
        prior = None
    with connect_database(turn.service.database) as db:
        db.execute('BEGIN')
        if prior and DETAIL.search(text) and not ADOPT.search(text) and prior['root']:
            validate(turn,db,prior)
            return details(turn,prior)
        letter, scope, path, density = selectors(turn,args,entry,prior)
        copy_numbers = COPY.findall(text)
        if len(copy_numbers)>1:
            raise invalid('请只指定一张试算图作为复制来源。')
        copy_number = int(copy_numbers[0]) if copy_numbers else (
            prior['source']['copy_number'] if prior and prior['source']['letter']==letter else None)
        src = evidence(turn, db, entry['group'], letter, copy_number)
        subset = set()
        if prior and (scope=='keep' or prior['root'] is None):
            validate(turn,db,prior)
            if prior['chosen'] != (turn.memory.get('annotation_chosen') or {}).get('selection_ref'):
                raise invalid('已选范围已变化，请明确指定新范围。')
            subset = set(prior['ids'])
            if not subset and path and density is None:
                # Select the group just shown before reclassifying. A density
                # change may have left some images eligible for reuse.
                subset = {c for c,r in prior['results'].items() if r['path']==path}
            if not path and not density:
                path = prior['path']
            if density is None and path!='verify':
                density = prior['density']
        root, rows, desc = targets(turn,db,scope,args,src,prior,subset)
        draft = turn.state.auto_draft if turn.before else None
        defaults = auto.DEFAULTS.copy()
        inherited = False
        turn.views = {}
        if prior and scope=='keep':
            defaults = prior['defaults']
            inherited = prior['inherited']
            turn.views = dict(prior['views'])
        elif draft and root and (draft['selection']==root.ref or draft['root']==root.ref):
            config = draft['config']
            if config.get('use_reference') or config['method']!='sam' or config['source']=='directory':
                raise invalid('当前方案含参考、提纯或目录条件，请先核对原方案。')
            if not turn.before.data.get('sam'):
                defaults = deepcopy(config)
                inherited = True
                turn.views = dict(draft['views'])
        results = classify(turn,db,rows,src,density,path,defaults) if rows else {}
        ids = [c for c,r in results.items() if r['path']!='blocked' and (not path or r['path']==path)]
        mixed = len({r['path'] for r in results.values()}) > 1
        if (mixed and (not path or not re.search('只|仅|剩下的先不动',text))
                or len({results[c]['member']['mode'] for c in ids})>1):
            ids = []
        if ids and not path and results[ids[0]]['path']=='resegment' and not density:
            ids = []
        if subset and ids and not args.images and not density and not copy_numbers and letter==prior['source']['letter']:
            if set(ids) != subset:
                raise invalid('可执行范围已变化，请重新指定范围。')
        choice = dict(source=src,root=root,focus=focus(turn,db),description=desc,defaults=defaults,inherited=inherited,
                      path=path,density=density,results=results,ids=ids,views=dict(turn.views),
                      chosen=(turn.memory.get('annotation_chosen') or {}).get('selection_ref'),
                      request=str(turn.machine.request_id))
        turn.state.sam_choice = choice
        note = choice['note'] = summary(choice,ids) if rows else f'SAM {letter} 尚未提交。要处理当前图、代表图、已选范围还是刚导入的批次？'
        if not ids:
            if turn.before:
                note = choice['note'] = note+'原预览仍保留。'
            return dict(stage='scope', kind='automatic', total=len(rows), message=note)
        op = results[ids[0]]['path']
        members = {c:results[c]['member'] for c in ids}
        config = dict(auto.DEFAULTS,operation=op,single_set=True)
        turn.last_parameter = None
        actual = auto.remember_range(turn,root,rows,members,config,desc)
        choice['chosen'] = actual.ref
        choice['preview_request'] = choice['request']
        report, request = build(turn,db,choice,str(uuid4()))
        data = dict(project=src['selection']['project'],epoch=turn.epoch,boot=turn.service.boot_id,
                    prior_task=(turn.expected_task or {}).get('job_ref'),root=root.ref,selection=actual.ref,
                    config=config,request=request,reference=None,report=report,blocked=False,
                    independent=False,declared=False,sam=choice)
        card = dict(title=f'SAM {letter} · '+LABEL[op],note=note,lines=[],issues=[],total=len(ids),
                    independent=False,blocked=False,operation=op)
        expires = min(src['expires'], monotonic() + (root.expires-turn.service.selections.clock()))
        review = Review('automatic', data, card, expires=expires)
        turn.state.publish(review)
        turn.state.sam_choice = choice
        return dict(stage='preview',kind='automatic',total=len(ids),skipped=len(rows)-len(ids),message=note)


def build(turn, db, choice, request_id):
    from spectrumagent.annotation import schemes
    from . import automatic_dialogue as auto
    members = {c:choice['results'][c]['member'] for c in choice['ids']}
    first = next(iter(members.values()))
    mode = first['mode']
    plan = schemes.template('folder_spectral' if mode else 'manual')
    report = dict(members=members, reused=sum(bool(m['cache']) for m in members.values()))
    config = dict(auto.DEFAULTS,operation=first['operation'],single_set=True,single=all(m['single'] for m in members.values()))
    return auto.prepare_request(db,config,request_id,report,mode,None,plan,None)


def check_consent(turn, review):
    """The immediately preceding completed receipt must describe this preview."""
    from backend.database import connect_database
    data = review.data
    expected = data.get('preview_request')
    choice = turn.state.sam_choice
    if choice and choice.get('preview_request')==expected and data.get('sam'):
        expected = choice['request']
    with connect_database(turn.service.database) as db:
        row = db.execute("""SELECT r.request_id,r.status,r.events_complete,r.boot_id
            FROM agent_session_event e JOIN agent_session_request r USING(session_id,request_id)
            WHERE e.session_id=? AND e.kind='user' AND e.request_id<>?
            ORDER BY e.seq DESC LIMIT 1""",(turn.sid,str(turn.machine.request_id))).fetchone()
    if not row or row[1:] != ('completed',1,turn.service.boot_id) or row[0] not in (expected,data.get('declared')):
        raise invalid('尚未执行。请先重新核对当前预览的范围和处理方式。')
    if data.get('sam') and not choice:
        raise invalid('试算选择已更换，请重新预览。')
