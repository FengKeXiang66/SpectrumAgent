"""Server-owned annotation intent; model arguments never mint consent."""
from hashlib import sha256
import json
import re
from uuid import UUID, uuid4

from spectrumagent.data import DataError

NEGATION = r'不要|不需要|不用|无需|暂不|先不|不能|禁止|别(?=再|对|给|用|做|生成|准备|执行|分割|开始)|勿|取消|停止|不(?:对|给|生成|准备|执行|分割)'
QUERY = r'查看|查询|列出|检查|核对|解释|介绍'
QUESTION = r'怎么|如何|是否|是不是|能否|能不能|为什么|什么|怎样|多久|哪里|哪种|多少|有没有|举例|例如|假如|如果|吗|[？?]'
EXCLUSION = re.compile(r'(?<![删清移去消剔扣])除(?:了|[^，,。；;\n]*?外)|排除|不包括|不包含|不含')
ACTION_TEXT = {'prepare': '超像素分割', 'save': '核查标注', 'diffuse': '扩散', 'sam': 'SAM 视觉分割',
               'open': '打开画布', 'apply': '采纳候选', 'reject': '拒绝候选', 'erase': '擦除',
               'uncertain': '标为不确定', 'delete': '删除区域', 'undo': '撤销标注', 'add':'添加标注区域'}
SAM = r'(?<![A-Za-z])SAM(?![A-Za-z])|智能选物|视觉分割'
CURRENT = r'当前(?:这)?(?:张|幅|图|样品|数据)|这张(?:图|照片)?|本图'
PAGE = r'本页|这(?:一)?页|当前页|当页|当前显示'
MATCHES = r'全选|(?:全部|所有)(?:的)?(?:匹配|结果|查询结果|页)|(?:查询|匹配|筛选)结果(?:全部|都)'
CHOSEN = r'已选|所选|刚才选|刚刚选|选中的?(?:图片|图像|数据|样品)'
DENY = NEGATION + r'|不想|不再|不使用|不执行|不保存|不接受|不采纳|不应用|不撤销|不打开|不删除|不擦除|不拒绝|不丢弃|不重试|不继续|(?<!类)别(?=保存|打开|接受|应用|撤销|删除|擦除|重试|继续)'


def annotation_text(content):
    """Only direct, unquoted instructions can supply actions or selectors."""
    text = unquoted(content or '')
    text = re.sub(r'\x60[^\x60]*\x60|‘[^’]*’|(?m:^\s*>[^\n]*)', ' ', text)
    return re.sub(r'(?:历史消息|之前说过|上次(?:说|用|使用)|工具(?:返回|输出)|(?:模型|助手)(?:建议|推荐|说)|示例|举例|例如)[：:，, ]*[^。\n]*', ' ', text)


def current_image(workspace, state):
    cube = (workspace or {}).get('cube_id')
    if cube:
        return cube
    if state.get('task_selection_source') == 'user':
        return state.get('selected_cube_id')


def canvas_requested(content):
    from spectrumagent.experiments.language import PATHS
    return bool(re.search(r'画布|选区|超像素|扩散|'+SAM, PATHS.sub(' ', annotation_text(content)), re.I))


def explicit_scope(text):
    if re.search(PAGE,text):
        text = text.replace('全选','选择')
    scopes = [key for key, pattern in (('page', PAGE), ('matches', MATCHES), ('chosen', CHOSEN),
                                       ('current', CURRENT)) if re.search(pattern, text)]
    if len(scopes)>1:
        raise DataError('TASK_TARGET_REQUIRED', '请单独指定当前图片、当前页、已选范围或全部匹配结果')
    return scopes[0] if scopes else None


def tool_operation(name, args):
    if name == 'annotations.draft_add_region':
        return args.get('op','add')
    if name == 'annotations.draft_select_candidates':
        # The legacy handler writes a candidate region directly to the draft.
        return 'add'
    if name == 'annotations.propose':
        return 'sam' if args.get('method') == 'sam' else 'diffuse'
    if name == 'annotations.mark_region':
        return args['action']
    if name == 'annotations.review' and args.get('erase_superpixel') is not None:
        return 'erase'
    return {'annotations.open':'open', 'workspace.save_annotation':'save',
            'annotations.prepare':'prepare', 'annotations.prepare_batch':'prepare',
            'annotations.configure':'prepare', 'annotations.apply_candidate':'apply',
            'annotations.reject_candidate':'reject', 'annotations.edit_region':'delete',
            'annotations.undo':'undo'}.get(name)


def task_target_hash(pairs):
    normalized = [(str(UUID(cube)), content.lower()) for cube, content in pairs]
    if (not normalized or len({cube for cube, _ in normalized}) != len(normalized)
            or any(not re.fullmatch('[0-9a-f]{64}', content) for _, content in normalized)):
        raise DataError('INVALID_REQUEST', '任务目标需要唯一数据 ID 和完整内容哈希')
    body = json.dumps({'version': 1, 'members': sorted(normalized)}, sort_keys=True, separators=(',', ':'))
    return sha256(body.encode()).hexdigest()


def source_baseline(registry, cube):
    """Cheap registration/source identity captured before queueing, never spectra."""
    return registry.source_baseline(cube, raw=False)


def scope_query(name, args):
    return name == 'annotations.status_batch' and bool(args.get('scope') or args.get('selection_ref'))


def request_refusal(state, call):
    """Only recorded decisions about the actual object survive across turns."""
    name, args = call['name'], call['arguments']
    if name == 'annotations.apply_candidate' and state.get('rejected_candidate_ref') == args.get('candidate_ref'):
        return '已遵从你的要求，未接受候选、未保存新版本。'
    if name == 'annotations.apply_candidate':
        candidate = args.get('candidate_ref')
        if state.get('accepted_candidate_ref') != candidate:
            return '候选尚未接受，请先在画布核对对应的候选。'
    return None


def unquoted(content):
    return re.sub(r'```[\s\S]*?```|[“「『"\'][^”」』"\']*[”」』"\']', '', content)


def annotation_mode(content):
    """Closed replies to the annotation mode question, never questions/examples."""
    text = content.strip().rstrip('。！!').strip()
    refs = r'D\d+(?:\s*(?:[-–—~～至到]\s*D?\d+|[、,，]\s*D\d+))*'
    scope = rf'(?:(?:对)?(?:{refs}|(?:所有|全部)(?:已导入的?|的)?数据)(?:进行|开始)?\s*[，,：:]?\s*)?'
    prefix = r'(?:请)?(?:选择)?' + scope
    if re.fullmatch(prefix + r'(?:从第[一1]张(?:图像|图片)?开始)?逐张生成(?:超像素)?', text, re.I):
        return 'per_image'
    if re.fullmatch(prefix + r'提前(?:批量生成(?:全部)?|生成全部)(?:超像素)?', text, re.I):
        return 'all'
    return None


def dataset_references(text, catalog):
    """Expand inclusive D ranges against the actual displayed catalogue only."""
    # UUIDs can begin with d + decimal digits + '-'. They are complete IDs,
    # never malformed catalogue ranges (for example d1234567-abcd-...).
    text = re.sub(r'(?<![a-zA-Z0-9_-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![a-zA-Z0-9_-])',
                  ' ', text, flags=re.I)
    refs = []
    ranges = r'(?<![a-zA-Z0-9_-])D(\d+)\s*[-–—~～至到]\s*D?(\d+)(?![a-zA-Z0-9_-])'
    def expand(match):
        start, end = map(int, match.groups())
        if not 0 < start <= end or end - start + 1 > len(catalog):
            raise DataError('TASK_TARGET_REQUIRED', '数据范围无效，请使用已展示目录中的连续 D 编号')
        refs.extend('D'+str(index) for index in range(start, end+1))
        return ' '
    remainder = re.sub(ranges, expand, text, flags=re.I)
    if re.search(r'(?<![a-zA-Z0-9_-])D\d+\s*[-–—~～至到]', remainder, re.I):
        raise DataError('TASK_TARGET_REQUIRED', '数据范围不完整，请明确起止 D 编号')
    refs.extend(re.findall(r'(?<![a-zA-Z0-9_-])D\d+(?![a-zA-Z0-9_-])', remainder, flags=re.I))
    by_ref = {row['ref'].upper(): row['id'] for row in catalog}
    if any(ref.upper() not in by_ref for ref in refs):
        raise DataError('TASK_TARGET_REQUIRED', '请先列出数据，再使用目录中的 D 编号指定范围')
    return list(dict.fromkeys(by_ref[ref.upper()] for ref in refs))


def regression_configuration(content):
    text = unquoted(content)
    return bool(re.search(r'(?:回归|PLS).*(?:方案|模板|参数)|(?:回归|训练)方案', text, re.I)
                and not re.search(r'标注|画布|超像素|分割|扩散', text))


def clauses(text):
    return re.split(r'[，,。；;\n]|但是|但|不过|(?:并且|并|同时)?(?=不要保存|别保存|不保存|暂不保存|先不保存)',text)


def annotation_intent(content):
    text = annotation_text(content).strip()
    allowed, denied = set(), set()
    if re.search(QUESTION, text):
        return allowed, denied
    if annotation_mode(content):
        return {'prepare'}, denied
    for clause in clauses(text):
        if not clause.strip():
            continue
        negative = bool(re.search(DENY+r'|无法接受|不必|不允许|不希望|不打算|不考虑', clause))
        if not negative and re.search(QUERY, clause):
            continue
        actions = denied if negative else allowed
        sam = bool(re.search(SAM, clause, re.I))
        if negative and re.search(r'生成(?:任何)?候选|生成轮廓',clause):
            denied.update(('sam','diffuse'))
        opening = re.search(r'打开|进入|切换到|启动', clause)
        if sam and (negative or re.search(r'(?<!应)用\s*(?:'+SAM+r')|生成|执行|进行|开始|重试|选中',clause,re.I)
                    or not opening and re.search(r'分割|标注', clause) and '候选' not in clause):
            actions.add('sam')
        if not sam and (re.search(r'超像素|分割|逐张', clause) and
                        (negative or re.search(r'生成|准备|执行|进行|开始|重试|重新分割|逐张|配置|调整', clause))
                        or '默认' in text and re.search(r'准备(?:当前|这张).*标注', clause)):
            actions.add('prepare')
        if '扩散' in clause and not re.search(r'接受|拒绝|应用|采纳|丢弃',clause) and (
                not opening or re.search(r'生成|执行|进行|开始|重试',clause)):
            actions.add('diffuse')
        if opening and re.search(r'画布|标注|工作台|'+SAM, clause, re.I) or re.search(
                r'人工点选|手动点选|在画布上编辑|进入人工核查',clause):
            actions.add('open')
        if re.search(r'(?<!已)保存', clause) and not re.search(r'配方|预处理|提取|方案|训练|模型|参数|表格|CSV', clause, re.I):
            if negative or re.search(r'标注|画布|选区', clause):
                actions.add('save')
        if (re.search(r'接受|采纳|保留(?:这个|该|当前)?候选|(?:应用|确认)(?:这个|该|当前)?候选|就用这个', clause)
                and not re.search(r'建议|方案|配方|参数|映射|训练|推理|预处理',clause)):
            actions.add('apply')
        if re.search(r'拒绝|丢弃|放弃',clause) and re.search(r'候选|这个轮廓',clause):
            actions.add('reject')
            if not negative:
                denied.add('apply')
        if re.search(r'擦除|擦掉|剔除',clause):
            actions.add('erase')
        if re.search(r'标(?:记)?为不确定',clause):
            actions.add('uncertain')
        if re.search(r'(?:添加|新增|画出).*标注区域|把.*(?:选区|区域|笔画)标为(?!不确定)',clause):
            actions.add('add')
        if re.search(r'删除.*(?:区域|轮廓|标注块|R\d+)',clause,re.I):
            actions.add('delete')
        if '撤销' in clause and not re.search(r'映射|配方|导入|保存|训练|任务|方案',clause):
            actions.add('undo')
        if negative and re.search(r'取消标注|停止标注|不(?:再)?标注',clause):
            denied.update(ACTION_TEXT)
    return allowed - denied, denied


def operations(content):
    return annotation_intent(content)[0]


class AnnotationAuthorization:
    def __init__(self, service):
        self.service = service

    def pending_target(self, sid, state):
        target = self.service.annotation_targets.get(sid)
        if (target and target['boot_id'] == self.service.boot_id
                and target['target_id'] == (state.get('annotation_pending_target') or {}).get('target_id')):
            return target
        return None

    def capture(self, sid, content, workspace, request_id, state, *, selected_cube_ids=None, denials_only=False, training_active=False, batch=None, canvas_operations=None):
        from backend.database import connect_database
        registry = self.service.registry
        if registry is None:
            return
        user_digest = sha256(content.encode()).hexdigest()
        if canvas_operations is not None:
            # The attachment identifies one real canvas. It does not grant
            # deletion, overwrite, label assignment or batch authority.
            if not canvas_operations <= {'open', 'sam', 'prepare', 'reject'}:
                raise DataError('OPERATION_NOT_AUTHORIZED', '请在画布上核对并操作该候选或区域。')
            content = ''
            ops, denied = canvas_operations, set()
        else:
            ops, denied = annotation_intent(content)
        if denied:
            if 'prepare' in denied:
                self.service.annotation_targets.pop(sid, None)
                state.pop('annotation_pending_target', None)
            old = state.get('operation_authorization')
            if old:
                record = self.service.authorization_records.get(old['authorization_id'])
                while record:
                    record['operations'] = [op for op in record['operations'] if op not in denied]
                    if not record['operations']:
                        record['status'] = 'revoked'
                    record = self.service.authorization_records.get(record.get('parent_authorization_id'))
                state['operation_authorization'] = {**old, 'operations': [op for op in old['operations'] if op not in denied]}
                if state.get('task_target'):
                    state['task_target']['operations'] = state['operation_authorization']['operations']
        clean = annotation_text(content)
        if re.search(r'取消标注|停止标注|不(?:再)?标注', clean):
            self.service.annotation_targets.pop(sid, None)
            state.pop('annotation_pending_target', None)
        # Preserve explicit revocations even when a read-only/general handoff
        # must not create a canvas target or grant a new operation.
        if denials_only:
            return
        if batch is not None:
            # A planning turn can only request permissions for an actual canvas
            # operation. A tool selection alone never grants an operation.
            if not any(tool_operation(c['name'], c['arguments']) for c in batch):
                return
        pending = self.pending_target(sid, state)
        if not ops and not re.search(r'标注|分割|超像素|SAM|画布|选区', clean, re.I) and re.search(
                r'(?:创建|新建|新增|添加|删除|清除|移除|修改|编辑|更新|合并|查询|查看|列出)[^，,。；;\n]*标签', clean):
            return
        if not ops and re.search(r'预处理|配方|建模|训练|模型|推理',clean):
            return  # A later processing request does not amend an annotation target.
        # A range/label answer is task selection, not permission to prepare/save.
        selecting = not re.search(QUESTION, clean) and any(
            clause.strip() and not re.search(DENY + '|' + QUERY, clause)
            and (pending is not None and re.search(r'D\d+|图片|图像|数据|本页|已选',clause,re.I)
                 or bool(re.search(r'标注|标签', clause)))
            for clause in re.split(r'[，,。；;\n]', clean))
        if not ops and not selecting:
            return
        # Read complete ledger order; D references use the catalogue last shown
        # to the user, not a freshly sorted provider-generated list.
        selector_text = '，'.join(c for c in clauses(clean)
                                 if not re.search(DENY + '|' + QUERY, c))
        scope = explicit_scope(selector_text) if selected_cube_ids is None else None
        selection_ref = None
        scoped_ids = []
        with connect_database(self.service.database) as db:
            from spectrumagent.projects import current
            db.execute('BEGIN')
            project = current(db)
            from .goals import latest
            goal_version = latest(db, sid)[1]
            binding = self.service.scope(sid)
            if binding['scope_kind'] == 'dataset_version':
                rows = db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal',
                                  (sid,)).fetchall()
            else:
                rows = db.execute('SELECT id,NULL FROM dataset_registry WHERE project_id=? ORDER BY rowid', (project,)).fetchall()
            if scope in ('page','matches','chosen'):
                from .annotation_selection import selected_range
                selection, selected = selected_range(db,self.service,sid,state,scope)
                selection_ref = selection.ref
                scoped_ids = [r['cube_id'] for r in selected]
        all_ids = [r[0] for r in rows]
        catalog_snapshot_id = sha256(json.dumps(all_ids, separators=(',', ':')).encode()).hexdigest()
        names = registry.display_names()
        ids = []
        expected_hashes = {}
        # “全部使用默认参数” describes parameters, not a member selection.
        all_targets = bool(re.search(r'(?:所有|全部)(?:(?:已)?导入的?|的|已登记的?)?(?:数据(?:集)?|样品|图片|图像)|(?:数据(?:集)?|样品|图片|图像)(?:中的?)?(?:所有|全部)', selector_text))
        excluded = [c for c in clauses(clean) if re.search(DENY, c)]
        if EXCLUSION.search(selector_text) or (all_targets or scoped_ids) and any(
                re.search(r'(?<![a-zA-Z0-9_-])D\d+(?![a-zA-Z0-9_-])', c, re.I)
                or any(cube in c or names.get(cube) and names[cube] in c for cube in all_ids) for c in excluded):
            raise DataError('TASK_TARGET_REQUIRED', '当前范围包含排除条件，请明确列出要处理的数据，避免扩大范围')
        if re.search(r'冻结版本|dataset_version_id', selector_text) and self.service.versions:
            for version in re.findall(r'(?:冻结版本|dataset_version_id)\s*[:：=]?\s*([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})', selector_text):
                if version not in all_ids:
                    for member in self.service.versions.get_frozen(version)['members']:
                        ids.append(member['cube_id'])
                        expected_hashes[member['cube_id']] = member['content_hash']
        if selected_cube_ids is not None:
            # Structured UI selections and session-owned intake batches supply
            # this server-side argument; model tools cannot create this evidence.
            if type(selected_cube_ids) is not tuple or not selected_cube_ids or len(set(selected_cube_ids)) != len(selected_cube_ids):
                raise DataError('TASK_TARGET_REQUIRED','请选择非空且不重复的实际数据集范围')
            ids=list(selected_cube_ids)
        else:
            direct = dataset_references(selector_text, state.get('dataset_catalog', []))
            if not direct and not ids:
                direct = [cube for cube in all_ids if cube in selector_text or names.get(cube) and re.search(
                    r'(?<![a-zA-Z0-9_])'+re.escape(names[cube])+r'(?![a-zA-Z0-9_])', selector_text)]
            if scope == 'current':
                current_cube = current_image(workspace,state)
                if not current_cube:
                    raise DataError('TASK_TARGET_REQUIRED', '请在画布指定当前图片，或明确提供数据编号')
                scoped_ids = [current_cube]
            if scoped_ids and (ids or direct) and set(ids or direct) != set(scoped_ids):
                raise DataError('TASK_TARGET_REQUIRED','指定图片与所选范围不一致，请明确单一范围')
            if all_targets and (scoped_ids or ids or direct) and set(scoped_ids or ids or direct) != set(all_ids):
                raise DataError('TASK_TARGET_REQUIRED','全部图片与指定成员不一致，请明确处理范围')
            ids = scoped_ids or ids or direct or (all_ids if all_targets else [])
            if not ids and annotation_mode(content) and pending and pending['cube_ids']:
                ids = pending['cube_ids'].copy()
                selection_ref = pending.get('selection_ref')
            if not ids and ops and not annotation_mode(content):
                if re.search(r'这几张|这些|那几张|这批|整批|全部|所有|批量|剩余|上一张|下一张',selector_text):
                    raise DataError('TASK_TARGET_REQUIRED', '请明确指定当前页、已选图片或完整成员范围')
                selected = state.get('selected_cube_id')
                if workspace and workspace.get('cube_id') and (not selected or selected == workspace['cube_id']):
                    ids = [workspace['cube_id']]
                elif selected and state.get('task_selection_source') == 'user' and not workspace:
                    ids = [selected]
        ids = list(dict.fromkeys(ids))
        if not ops and not ids:
            if pending is None:
                target = {'target_id': str(uuid4()), 'boot_id': self.service.boot_id, 'cube_ids': [],
                          'baselines': {}, 'expected_content_hashes': {}, 'source_request_id': request_id,
                          'awaiting_mode':bool(re.search(r'标注|逐张',clean))}
                self.service.annotation_targets[sid] = target
                state['annotation_pending_target'] = {'target_id': target['target_id'], 'member_count': 0}
            return
        if not ids or any(cube not in all_ids for cube in ids):
            if training_active and ops == {'undo'} and not ids and not canvas_requested(content):
                return
            actions = '、'.join(ACTION_TEXT[op] for op in sorted(ops) if op in ACTION_TEXT)
            message = f'请明确要{actions}的数据范围' if actions else '请明确要处理的数据范围'
            raise DataError('TASK_TARGET_REQUIRED', message)
        baselines = {}
        bound = dict(rows)
        for cube in ids:
            if bound[cube]:
                expected_hashes[cube] = bound[cube]
            try:
                baselines[cube] = source_baseline(registry, cube)
            except (DataError, OSError):
                baselines[cube] = None  # Unavailable members fail in isolation, never rebound later.
        if annotation_mode(content) and pending and pending['cube_ids']:
            if pending['cube_ids'] != ids:
                raise DataError('TASK_TARGET_REQUIRED','生成方式与原标注范围不符，请重新选择目标')
            # Mode selection must use the scope captured in the range answer:
            # neither a later import nor a source replacement can inherit it.
            baselines = pending['baselines'].copy()
            expected_hashes = pending['expected_content_hashes'].copy()
            catalog_snapshot_id = pending['catalog_snapshot_id']
            selection_ref = pending.get('selection_ref')
        selection_id = pending['target_id'] if pending and annotation_mode(content) else None
        selection_request = pending['source_request_id'] if selection_id else request_id
        if not ops or 'prepare' in ops:
            target = {'target_id': str(uuid4()), 'boot_id': self.service.boot_id, 'cube_ids': ids,
                      'baselines': baselines, 'expected_content_hashes': expected_hashes,
                      'source_request_id': selection_request, 'catalog_snapshot_id': catalog_snapshot_id,
                      'selection_ref':selection_ref}
            target['awaiting_mode'] = not ops and bool((pending or {}).get('awaiting_mode') or re.search(r'标注|逐张',clean))
            self.service.annotation_targets[sid] = target
            state['annotation_pending_target'] = {'target_id': target['target_id'], 'member_count': len(ids)}
            selection_id = target['target_id']
        if not ops:
            return
        if len(ids)>1 and ops - {'prepare'}:
            raise DataError('TASK_TARGET_REQUIRED','画布操作一次只针对一张图片，请明确指定目标')
        revisions = {}
        labels = {}
        if ops - {'open','save','prepare'}:
            with connect_database(self.service.database) as db:
                if ops & {'apply','add','diffuse'}:
                    for label_id,code,name in db.execute(
                            'SELECT id,code,name FROM label WHERE project_id=? AND deleted_at IS NULL',(project,)):
                        if any(re.search(r'(?<![A-Za-z0-9_])'+re.escape(v)+r'(?![A-Za-z0-9_])',selector_text)
                               for v in (code,name) if v):
                            labels[code] = (label_id,name)
                for cube in ids:
                    row = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?',(cube,)).fetchone()
                    revisions[cube] = row[0] if row else 0
        region_ids = []
        if 'delete' in ops:
            from .context import resolve_arguments
            references = re.findall(r'(?<![a-zA-Z0-9])R\d+(?![a-zA-Z0-9])|第\s*[一二三四五六七八九十百\d]+\s*个?(?=区域)',
                                    selector_text,re.I)
            region_ids = [resolve_arguments(state,'annotations.edit_region',{'region_id':ref.strip()})['region_id']
                          for ref in references]
            if not references:
                region_ids = [item['id'] for item in state.get('catalogs',{}).get('region',{}).get('items',[])
                              if item['id'] in selector_text]
        record = {
            'authorization_id': str(uuid4()), 'session_id': sid, 'boot_id': self.service.boot_id,
            'source_request_id': request_id, 'source_user_message_id': (request_id + ':input') if request_id else None,
            'goal_version': goal_version, 'source_digest': user_digest, 'cube_ids': ids,
            'target_selection_id': selection_id, 'target_source_request_id': selection_request,
            'catalog_snapshot_id': catalog_snapshot_id,
            'selector': 'ui_selection' if selected_cube_ids is not None else 'all' if all_targets else 'explicit_or_resolved_reference',
            'operations': sorted(ops), 'baselines': baselines, 'profile': 'annotation-default-v1',
            'expected_content_hashes': expected_hashes,
            'status': 'pending_verification', 'verified_targets': {},
            'project': project, 'selection_ref':selection_ref, 'revisions':revisions,
            'candidate_ref':(workspace if canvas_operations else state).get('candidate_ref'),
            'gesture_ref':(workspace if canvas_operations else state).get('gesture_ref'),
            'view_ref':(workspace if canvas_operations else state).get('view_ref'), 'labels':labels, 'regions':region_ids,
            'erase_ids':re.findall(r'超像素\s*(?:编号|ID|#)?\s*(\d+)',selector_text,re.I),
            'force':bool(re.search(r'强制|重新生成|重新分割|重做',selector_text)),
        }
        self.service.authorization_records[record['authorization_id']] = record
        state['operation_authorization'] = {k:v for k,v in record.items() if k not in {
            'cube_ids','baselines','expected_content_hashes','revisions','candidate_ref','gesture_ref','view_ref',
            'labels','erase_ids','regions','force'}}
        state['task_target'] = {'authorization_id': record['authorization_id'], 'member_count': len(ids),
                                'operations': sorted(ops), 'identity_status': 'pending'}

    def require(self, sid, state, name, args, batch=None):
        operation = tool_operation(name,args)
        if operation is None:
            return None
        grant = self.service.authorization_records.get((state.get('operation_authorization') or {}).get('authorization_id'), {})
        if (grant.get('session_id') != sid or grant.get('boot_id') != self.service.boot_id
                or grant.get('status') in {'invalid','revoked'} or operation not in grant.get('operations', [])):
            raise DataError('OPERATION_NOT_AUTHORIZED', '该操作没有对应的明确用户指令，请指定操作和数据范围')
        if name == 'annotations.prepare_batch':
            if args.get('retry_of'):
                receipt = batch.receipts.get(args['retry_of']) if batch else None
                if not receipt or receipt.get('owner_session_id') != sid:
                    raise DataError('OPERATION_NOT_AUTHORIZED', '父任务不属于本会话')
                ids = [m['cube_id'] for m in receipt['items'] if m['status']!='ready']
                if args.get('cube_ids') and args['cube_ids']!=ids:
                    raise DataError('OPERATION_NOT_AUTHORIZED','重试范围与原批次未就绪成员不一致')
            elif args.get('dataset_version_id'):
                ids = [m['cube_id'] for m in self.service.versions.get_frozen(args['dataset_version_id'])['members']]
            else:
                ids = args.get('cube_ids') or []
        else:
            ids = [args.get('cube_id')]
        if not ids or not set(ids).issubset(grant['cube_ids']):
            raise DataError('OPERATION_NOT_AUTHORIZED', '工具目标超出用户明确指定的范围')
        self.check_scope(grant, ids, args)
        for cube in ids:
            if grant['baselines'].get(cube) is None:
                continue
            actual = source_baseline(self.service.registry, cube)
            expected = tuple(tuple(p) for p in grant['baselines'].get(cube, []))
            if actual != expected:
                grant['status'] = 'invalid'
                raise DataError('SOURCE_CHANGED', '源身份与授权时不一致，请重新明确准备任务')
        return grant

    def check_scope(self, grant, ids, args, db=None):
        from backend.database import connect_database
        from spectrumagent import projects
        if db is None:
            with connect_database(self.service.database) as connection:
                connection.execute('BEGIN')
                return self.check_scope(grant, ids, args, connection)
        from .goals import latest
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_goal_binding'").fetchone():
            original = db.execute("SELECT goal_version FROM agent_goal_binding WHERE session_id=? AND request_id=?",
                                  (grant['session_id'],grant.get('source_request_id'))).fetchone()
            if (original or (grant.get('goal_version', 0),))[0] != latest(db, grant['session_id'])[1]:
                raise DataError('GOAL_CHANGED','标注授权对应的目标已变更。')
        if grant['project'] != projects.current(db):
            raise projects.denied()
        if args.get('erase_superpixel') is not None and grant.get('erase_ids')!=[str(args['erase_superpixel'])]:
            raise DataError('OPERATION_NOT_AUTHORIZED','请明确指定要剔除的一个超像素编号')
        if args.get('region_id') and grant.get('regions')!=[args['region_id']]:
            raise DataError('OPERATION_NOT_AUTHORIZED','请用当前画布的区域编号明确指定一个待删除区域')
        if args.get('force') and not grant.get('force'):
            raise DataError('OPERATION_NOT_AUTHORIZED','请明确是否重新生成超像素')
        if args.get('class_code') and (args.get('candidate_ref') or args.get('geometry') or
                                       args.get('params') or args.get('method')=='diffusion'):
            code = args['class_code']
            label = db.execute('SELECT id,name FROM label WHERE project_id=? AND code=? AND deleted_at IS NULL',
                               (grant['project'],code)).fetchone()
            if not label or grant['labels']!={code:label}:
                raise DataError('OPERATION_NOT_AUTHORIZED','请明确指定当前候选的唯一已有类别')
        if grant.get('selection_ref'):
            from .annotation_selection import resolve_selection
            item,_ = resolve_selection(db,self.service.selections,grant['session_id'],
                                       grant['selection_ref'],require_choice=False)
            if not set(ids) <= dict(item.members).keys():
                raise DataError('SESSION_REFERENCE_INVALID','目标已离开原选择范围')
        for cube in ids:
            if cube in grant['revisions']:
                row = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?',(cube,)).fetchone()
                revision = row[0] if row else 0
                if revision != grant['revisions'][cube] or args.get('revision',revision) != revision:
                    raise DataError('SESSION_REFERENCE_INVALID','标注草稿已更改，请重新核对目标和候选')
        for key in ('candidate_ref','gesture_ref','view_ref'):
            value = args.get(key) or (args.get('geometry') or args.get('params') or {}).get(key)
            if value and grant.get(key) != value:
                raise DataError('SESSION_REFERENCE_INVALID','画布手势、视图或候选已变化，请重新指认')

    def verify_target(self, grant, engine, cube):
        """Bind a single write to content identity before invoking its handler."""
        baseline = grant['baselines'].get(cube)
        if grant['status'] in ('invalid','revoked') or engine is None or baseline is None:
            raise DataError('SOURCE_CHANGED', '源身份尚未核验，未执行操作')
        identity, signature = engine.source_identity(cube)
        if (signature != tuple(map(tuple, baseline))
                or grant['expected_content_hashes'].get(cube, identity) != identity):
            grant['status'] = 'invalid'
            raise DataError('SOURCE_CHANGED', '源内容与授权目标不同')
        target = task_target_hash([(cube, identity)])
        if grant['status'] in ('invalid','revoked'):
            raise DataError('OPERATION_NOT_AUTHORIZED','原标注授权已失效')
        grant['expected_content_hashes'][cube] = identity
        grant['verified_targets'][target] = [cube]
        grant['status'] = 'active'
        return target
