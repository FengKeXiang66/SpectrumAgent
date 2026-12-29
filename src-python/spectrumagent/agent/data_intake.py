"""Session-owned dataset intake. Local paths never enter model task context.

The entry point precedes model routing; choice cards and typed answers therefore
share the same state transitions, including after a session is restored.
"""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import numpy as np

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.api.registry import candidates, read_header
from spectrumagent.annotation.labels import now
from spectrumagent.annotation.raster import encode_rle
from spectrumagent.experiments.language import PATHS, plain_csv_request
from spectrumagent.experiments.inputs import roi_maps, sha256
from spectrumagent.experiments.pairing import resolve_annotation_header
from .llm import ABSOLUTE_FRAGMENT
from .workflow_rules import check_inputs
from . import intake_support as support


IMPORT_PREVIEW = 50
COMMAND = re.compile(r'^(选择导入方式|检查同目录标注|使用已配对标注|调整标注路径|进入预处理|配置预处理与训练|进入人工标注|查看导入异常|取消数据导入)\s+([0-9a-f-]{36})(?:\s+(未标注|已有标注))?[。！!\s]*$')
UNLABELED = re.compile(r'未标注|尚未标注|没有标注|不带标注|不含标注|无标注|没有标签|不带标签')
LABELED = re.compile(r'已有标注|带有标注|带标注|有标注|标注好|已标注|带标签|有标签')
VIEW = re.compile(r'(?:请|帮我)?(?:查看|列出|显示)(?:全部|所有)?(?:已导入|已登记)(?:的)?(?:数据|数据集|样品)[。！!\s]*$')
TRAIN_ACTIONS = {'统一训练', '配置预处理与训练', '进入预处理', '标注后配置'}
DATASET_REF = re.compile(r'(?<![a-zA-Z0-9_-])D[0-9]+(?:\s*[-–—~～至到]\s*D?[0-9]+)?(?![a-zA-Z0-9_-])', re.I)
IMPORTED_DIRECTORY = re.compile(r'已导入(?:的)?\s*([A-Za-z][A-Za-z0-9_-]*)\s*数据')
CURRENT_TRAINING = re.compile(r'(?:请|帮我)?(?:使用|用|基于)(?:当前已导入数据|当前已标注数据|这批数据|当前项目数据)'
                              r'(?:新建|创建|建立)(?:分类(?:训练)?方案|训练方案)')
IMPORT_REQUEST = re.compile(r'^(?:(?:请你|请|帮我|麻烦|我想|我要|需要|希望|现在)\s*)*(?:导入|接入|重新导入|开始导入)')
LABEL_COMMAND = re.compile(r'^创建导入标签\s+([0-9a-f-]{36})\s+([\s\S]+)$')
LABEL_NAMES = re.compile(r'^(?:(?:请|帮我|我要|我想|需要)\s*)*(?:为(?:刚导入|本次导入|这批|当前)(?:的)?数据)?'
                         r'(?:创建|新建|建立|添加|增加|建)标签(?:[，,]\s*标签名称(?:为|是)?)?\s*[:：]?\s*([\s\S]*)$')


def snapshot(path):
    stat = Path(path).stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def workspace_training_requested(text, *, explicit_only=False):
    """An action clause may be followed by questions about the created draft."""
    explicit_reference = DATASET_REF.search(text)
    if not explicit_reference and not re.search(r'已导入|已标注|当前项目|当前.*数据|这批数据', text):
        return False
    for clause in re.split(r'[，,。；;\n]', text):
        if (re.search(r'(?:新建|创建|建立).*(?:分类(?:训练)?方案|训练方案)', clause)
                and not re.search(r'不要|不用|不需要|不想|先不|暂不|怎么|如何|是否|是不是|能否|为什么|有什么|[?？]', clause)):
            if not explicit_only or explicit_reference or IMPORTED_DIRECTORY.search(clause) or CURRENT_TRAINING.fullmatch(clause.strip()):
                return True
    return False


def issue_summary(state):
    groups = {}
    for issue in state['issues']:
        name, separator, detail = issue.partition('：')
        if not separator:
            name, detail = '', issue
        if detail.startswith('登记失败，'):
            detail = '原图登记失败，' + detail.removeprefix('登记失败，')
        elif match := re.match('尚未创建标签“(.+?)”', detail):
            detail = f'缺少项目标签“{match[1]}”'
        groups.setdefault(detail, []).append(name)
    if state.get('unused'):
        groups['未配对原图'] = [Path(path).name for path in state['unused']]
    lines = []
    for reason, names in groups.items():
        files = '、'.join(filter(None, names[:5]))
        count = f'等共 {len(names)} 个' if len(names) > 5 else f'（共 {len(names)} 个）'
        lines.append(f'{reason}：{files}{count}' if files else reason)
    return '\n'.join(lines) or '本次没有配对异常。'


class DatasetIntake:
    def __init__(self, registry, sessions, runner):
        self.registry, self.sessions, self.runner = registry, sessions, runner
        self.database = registry.database

    def read(self, sid):
        from spectrumagent.experiments.session_state import _intake_document
        with connect_database(self.database) as db:
            return _intake_document(db, sid)

    def save(self, sid, state):
        with connect_database(self.database) as db:
            db.execute('INSERT INTO dataset_intake VALUES (?,?) ON CONFLICT(session_id) DO UPDATE SET document_json=excluded.document_json',
                       (sid, json.dumps(state, ensure_ascii=False)))

    def route(self, machine, content):
        # Resolve a single unquoted Windows path with spaces only as a whole.
        raw = re.fullmatch(r'([^"\r\n]*?)([A-Za-z]:[\\/][^"\r\n]+)', content.strip())
        if raw and ' ' in raw[2] and Path(raw[2]).exists():
            content = raw[1] + '"' + raw[2] + '"'
        text = PATHS.sub(' ', content).strip(' ，,。！!\n')
        command = COMMAND.fullmatch(content.strip())
        paths = [str(Path(m['quoted'] or m['bare']).resolve()) for m in PATHS.finditer(content)]
        csv_request = bool(paths and plain_csv_request(text, paths))
        # Give explicit workbench actions priority over generic CSV intake.

        state = self.read(machine.session_id)
        from spectrumagent.experiments.workspace_training import OPEN
        dialogue = getattr(machine.tools, 'experiment_dialogue', None)
        local = not machine.tools.online
        if not local and not command and ('？' in text or '?' in text):
            return None
        request = IMPORT_REQUEST.match(text)
        picker = bool(not state and request and text[request.end():].strip() in
                      {'', '原图', '数据', '原始数据', '数据目录', 'ENVI'})
        # Opening the empty label editor is a local action, not an import.
        label_names = LABEL_NAMES.fullmatch(content.strip())
        open_form = label_names is not None and not label_names[1].strip()
        # Without an attachment only a complete picker command can start a collection.
        if not local and not paths and not (picker or open_form or command or LABEL_COMMAND.fullmatch(content.strip()) or state):
            return None
        current = dialogue._read(machine.session_id) if local and dialogue else None
        if local and (text == OPEN or workspace_training_requested(text, explicit_only=True)):
            return self.generate(machine, content, '统一训练', state)
        if (local and state and state['imported_ids'] and not (current and current['active'] and current['document'])
                and re.fullmatch(r'(?:接下来|下一步|然后)?(?:请|帮我)?(?:对(?:这批)?数据)?(?:进行|开始)?预处理', text)):
            return self.generate(machine, content, '统一训练', state)
        if state and not paths and not command:
            if local and text in {'放弃导入','结束导入','取消本次导入','取消数据导入','取消导入','停止导入','不导了'}:
                return self.generate(machine,content,'取消数据导入',state)
            if state['stage'] != 'cancelled':
                if text=='取消改名':
                    return self.generate(machine,content,'cancel_rename',state)
                if ((local and support.rename_request(content.strip(' 。！!')))
                        or support.CONFIRM.fullmatch(content.strip(' 。！!'))):
                    return self.generate(machine,content,'rename',state)
                if (state['stage'] in {'need_images','choose_mode','need_annotations','review'}
                        and text in {'只导原图','只导入原图','不使用这些标注','不用这些标注','跳过标注导入','按未标注直接导入'}):
                    return self.generate(machine,content,'选择导入方式',state,choice='unlabeled')
                if text in {'沿用','沿用已有标注','使用已配对标注','使用已有标注','重新接入标注'} and state.get('pairs'):
                    return self.generate(machine,content,'使用已配对标注',state)
                if text in {'补充标注','补充标注路径','另选标注目录','标注在其他目录'} and state.get('images'):
                    return self.generate(machine,content,'调整标注路径',state)
                label_form = state.get('label_form_open')
                if ((local or label_form) and text == '以后再说'
                        or (local or label_form or state['stage']=='imported') and text in {
                            '先不分','先不分类','稍后再分','跳过标签','标签以后再说','放弃创建标签','取消创建标签','先不建标签'}):
                    return self.generate(machine,content,'skip_labels',state)
                if text in {'查看导入异常','查看接入异常'}:
                    return self.generate(machine,content,'查看导入异常',state)
                if state['imported_ids'] and text in {'按标签查看','查看分类结果','只看未分类','查看未分类'}:
                    return self.generate(machine,content,'unassigned' if '未分类' in text else 'groups',state)
                if local and state['stage']=='imported' and support.FOLDER_LABELS.fullmatch(text):
                    if getattr(machine,'allow_annotation_planning',False) and state.get('mode')=='unlabeled':
                        from .annotation_dialogue import generate
                        return generate(machine,content)
                    return self.generate(machine,content,'suggest',state)
                if local and state['stage']=='imported' and text in {'帮我自动分类','AI自动创建标签','建议标签','帮我建议标签'}:
                    return self.generate(machine,content,'suggest',state)
            if local and state.get('images'):
                if text in {'继续上次导入','重试导入'}:
                    return self.generate(machine,content,'resume',state)
                if text in {'只重试失败项','重试失败项'}:
                    return self.generate(machine,content,'retry_failed',state)
        if state and state['stage']=='choose_mode' and not paths and state.get('preview_only') and text in {'确认导入','开始导入','导入'}:
            state['preview_only']=False
            state['mode']=None
            return self.generate(machine,content,'collect',state)
        annotation_path = paths and re.fullmatch(r'(?:补充)?标注(?:文件|目录|位置|路径)?(?:在|为)?[：:]?',text)
        if state and state['stage']=='imported' and annotation_path:
            state.update(stage='need_annotations',mode='labeled',annotations=[],pairs=[],issues=[])
            return self.generate(machine,content,'collect',state,paths=paths)
        label_command = LABEL_COMMAND.fullmatch(content.strip())
        planning = getattr(machine, 'allow_annotation_planning', False)
        if label_names and label_names[1].strip():
            if local and planning and state and state['stage']!='cancelled' and not re.search(
                    r'按|依据|根据|对应表|[?？]|不要|如何|是否|怎么|[/\\]',label_names[1]):
                from .annotation_dialogue import generate
                names=[n.strip(' “”—"‘’') for n in re.split(r'[、,，;；\r\n]+',label_names[1].strip('。！! ')) if n.strip()]
                if 0<len(names)<=100:
                    return generate(machine,content,explicit_labels=names,expected_intake=state['id'])
        if label_command:
            from .annotation_dialogue import generate
            from .ui_actions import IntakeLabels
            if not state or state['id'] != label_command[1] or state['stage'] == 'cancelled':
                return self.generate(machine, content, 'stale_labels', state)
            try:
                action = IntakeLabels(kind='intake_create_labels', intake_id=label_command[1],
                                      names=json.loads(label_command[2]))
            except ValueError:
                return self.generate(machine, content, 'invalid_labels', state, expected_id=label_command[1])
            return generate(machine, content, explicit_labels=action.names, expected_intake=action.intake_id)
        if open_form:
            if not state or state['stage'] not in {'imported', 'labels'}:
                # Labels can be prepared before importing images. Use a real
                # current project, and never guess when several are available.
                context = json.loads(machine.store.session(machine.session_id)['context_json'] or '{}')
                from spectrumagent.projects import current as current_project
                with connect_database(self.database) as db:
                    selected = db.execute('SELECT project_id FROM dataset_registry WHERE id=?', (context.get('selected_cube_id'),)).fetchone()
                    project = selected[0] if selected else current_project(db)
                if state and state['stage'] in {'review', 'need_annotations', 'need_images', 'choose_mode'}:
                    state['label_project_id'] = project
                else:
                    state = dict(id=str(uuid4()), stage='labels', mode=None, images=[], annotations=[], created_at=now(),
                        issues=[], pairs=[], imported_ids=[], ready_ids=[], label_project_id=project)
            return self.generate(machine,content,'open_labels',state)
        if local and VIEW.fullmatch(text) and not paths:
            return self.generate(machine, content, 'list', state)
        if command:
            return self.generate(machine, content, command[1], state, command=command)
        # Match the desktop's explicit manual entry even with a planner. Bind
        # only the current intake, never a guessed selection from a paged catalog.
        if (not paths and state and state['stage'] != 'cancelled' and state['imported_ids']
                and text in {'进入人工标注','开始人工标注','进入手动标注','开始手动标注','下一步进入人工标注','下一步：超像素人工标注'}):
            return self.generate(machine, content, '进入人工标注', state)
        if not local and (csv_request or not paths and state and state['stage'] in ('imported', 'cancelled', 'labels')):
            return None
        explicit_experiment = bool(re.search(r'采样|提取.*(?:光谱|CSV|NPZ)',text,re.I) or workspace_training_requested(text)
                                   or re.search(r'训练(?:集)?(?:原图|标注|数据)|测试(?:集)?(?:原图|标注|数据)|推理|寻优|划分|npz|导入(?:已有)?模型', text, re.I)
                                   or any(Path(path).suffix.lower() in {'.npz', '.mat'} for path in paths))
        active = state and state['stage'] not in {'imported', 'cancelled', 'labels'}
        preview_only = bool(paths and re.search('先看看|先检查|只检查|仅检查|只预览|仅预览',text))
        if local or paths:
            new_request = bool(request or preview_only or
                               re.match('^(?:再加一批|再导一批|追加数据|继续导入|再导入|追加导入)', text))
        else:
            new_request = picker
        discussion = bool(re.search(r'为什么|为何|如何|怎么|是否|能否|能不能|不要(?:再)?导入|先不导入', text))
        source = False
        if paths and local:
            source = re.search(r'原图|ENVI|已有标注|已标注|导入|原数据|原始数据|数据目录|未标注', text, re.I)
        elif paths and not new_request:
            # An attached directory can also be the subject of a question.
            field = text.rstrip('：:').removesuffix('为').removesuffix('在').strip()
            source = (field.upper() in {'原图','原图位置','原图目录','原图路径','ENVI','原数据','原始数据','数据目录'}
                      or UNLABELED.fullmatch(text) or LABELED.fullmatch(text)
                      or PATHS.match(content.strip()) and field.endswith('数据目录'))
        path_input = paths and (local or not text or source or annotation_path)
        start = bool((new_request or source)
                     and not explicit_experiment and not discussion)
        choice = ('unlabeled' if UNLABELED.search(text) else 'labeled' if LABELED.search(text) else None)
        if active and not new_request and (state['stage'] != 'choose_mode'
                or not (UNLABELED.fullmatch(text) or LABELED.fullmatch(text))):
            choice = None
        if state and state['imported_ids'] and not paths and (text == '开始预处理'
                or not planning and text in {'进入标注', '下一步进入标注', '开始数据标注'}):
            return self.generate(machine, content, '进入预处理' if '预处理' in text else '进入人工标注', state)
        if csv_request:
            return None  # Let the main loop inspect the CSV.
        same_dir = text in {'与原图同目录', '标注与原图同目录', '检查同目录标注'}
        if active and not new_request and not explicit_experiment and not discussion and (path_input or choice or same_dir):
            action = '检查同目录标注' if same_dir else 'collect'
            return self.generate(machine, content, action, state, paths=paths, choice=choice)
        if start or (paths and not explicit_experiment and (not text or preview_only)):
            # Supplying an annotation path to the active intake must not discard
            # the already supplied image directory.
            if active and '标注' in text and not choice:
                return self.generate(machine, content, 'collect', state, paths=paths)
            state = dict(id=str(uuid4()), stage='need_images', mode=None, images=[], annotations=[],
                         preview_only=preview_only or not paths,
                         created_at=now(), issues=[], pairs=[], imported_ids=[], ready_ids=[])
            return self.generate(machine, content, 'start', state, paths=paths, choice=choice)
        return None

    def catalog_rows(self):
        offset = 0
        while True:
            page = self.registry.catalog(limit=100, offset=offset)
            yield from page['datasets']
            offset += len(page['datasets'])
            if offset >= page['total'] or not page['datasets']:
                break

    def refresh_annotations(self, state):
        # A saved manual annotation is as usable as an imported ROI. Intake's
        # original ready_ids must not remain a snapshot of external imports.
        with connect_database(self.database) as db:
            ready = {row[0] for row in db.execute(
                'SELECT c.cube_id FROM annotation_confirmation_state c '
                'JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision '
                'JOIN annotation_version v ON v.id=c.annotation_version_id WHERE v.labeled_pixels>0 '
                'AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)')}
        state['ready_ids'] = [cube for cube in state['imported_ids'] if cube in ready]

    def card(self, state):
        from spectrumagent.experiments.session_state import missing_labels
        missing = []
        if state['stage'] in ('review', 'imported') and state.get('pairs'):
            with connect_database(self.database) as db:
                missing = missing_labels(db, state['label_project_id'], state['pairs'])
        return self.present_card(state, missing, len(state['ready_ids']))

    @staticmethod
    def present_card(state, missing, ready_count):
        return {key: state[key] for key in ('id', 'stage', 'mode')} | {
            'missing_labels': missing,
            'image_names': [Path(path).name for path in state['images'][:20]],
            'mapping_revision': state.get('mapping_revision'),
            'annotation_names': [Path(path).name for path in state['annotations']],
            'image_count': len(state.get('headers', [])), 'paired_count': len(state['pairs']),
            'missing_count': len(state.get('unused', [])), 'issue_count': len(state['issues']),
            'classes': sorted({label for pair in state['pairs'] for label in pair['labels']}),
            'imported_count': len(state['imported_ids']), 'ready_count': ready_count,
            'labels': state.get('labels', []),
            'label_form_open': state.get('label_form_open', False),
            'label_draft': state.get('label_draft', []),
            'annotation_retry': state.get('annotation_retry', False),
            'pairs': [dict(image_name=Path(p['hdr']).name, annotation_name=Path(p['annotation']).name,
                           region_count=p['region_count'], labels=p['labels']) for p in state['pairs']],
        }

    def headers(self, paths, check=lambda: None):
        headers = set()
        for value in paths:
            root = Path(value)
            if root.parent == root:
                raise DataError('INVALID_PATH','请选择具体数据目录，避免扫描整个磁盘')
            if root.is_file() and root.suffix.lower() in {'.spe','.img','.dat','.raw'}:
                possible = {p.resolve() for p in (root.with_suffix('.hdr'),Path(str(root)+'.hdr')) if p.is_file()}
                if len(possible)>1:
                    raise DataError('INVALID_PATH','存在多个头文件，请直接选择对应的 .hdr 文件')
                if possible and Path(read_header(next(iter(possible))).data_path).resolve()!=root.resolve():
                    raise DataError('INVALID_PATH','头文件声明的数据文件与所选文件不一致，请核对')
            for path in candidates(root):
                check()
                if root.is_dir() and not path.resolve().is_relative_to(root.resolve()):
                    continue
                if root.is_dir() and not path.is_relative_to(root):
                    continue
                # A LabelMe sidecar with a sibling IMG is not an ENVI JSON header.
                if path.suffix.lower() == '.json':
                    try:
                        doc = json.loads(path.read_text('utf-8-sig'))
                    except (OSError, ValueError):
                        # A damaged sidecar must not hide a valid ENVI pair.
                        # Discovery reports it separately during ROI review.
                        if path.with_suffix('.hdr').is_file():
                            continue
                        doc = None
                    if isinstance(doc,dict) and 'shapes' in doc:
                        continue
                headers.add(path)
        if not headers:
            raise DataError('EMPTY_DIRECTORY', '指定位置没有可接入的 ENVI 数据头')
        return sorted(headers)

    def preview(self, state, check, headers=None):
        headers = headers if headers is not None else self.headers(state['images'],check)
        state['headers'] = list(map(str, headers))
        image_roots = [Path(p) if Path(p).is_dir() else Path(p).parent for p in state['images']]
        annotation_roots = [Path(p) if Path(p).is_dir() else Path(p).parent for p in state['annotations']]
        by_relative, by_name = defaultdict(set), defaultdict(set)
        for header in headers:
            by_name[header.name.casefold()].add(header)
            for root in image_roots:
                if header.is_relative_to(root):
                    by_relative[tuple(p.casefold() for p in header.relative_to(root).parts)].add(header)
        annotations = set()
        for value in state['annotations']:
            root = Path(value)
            if root.is_file() and root.suffix.lower() == '.json':
                annotations.add(root)
            elif root.is_dir():
                annotations.update(p.resolve() for p in root.rglob('*') if p.is_file()
                                   and p.suffix.lower() == '.json' and p.resolve().is_relative_to(root))
            else:
                raise DataError('ANNOTATION_PATH_INVALID', '标注路径须为 JSON 文件或目录')
        state.update(pairs=[], issues=[], unused=[])
        bound = defaultdict(list)
        references = defaultdict(list)
        roi_count = 0
        for annotation in sorted(annotations):
            check()
            try:
                annotation_hash = sha256(annotation, check)
                doc = json.loads(annotation.read_text('utf-8-sig'))
                if not isinstance(doc, dict) or 'shapes' not in doc:
                    continue
                roi_count += 1
                header, fallback = resolve_annotation_header(doc, annotation, annotation_roots, image_roots,
                                                      set(headers), by_relative, by_name)
                references[header].append(annotation)
                signature = doc.get('source_signature', {})
                if not isinstance(signature, dict):
                    raise ValueError('source_signature 须为对象')
                if fallback and 'source_signature' in doc and (not signature.get('hdr_sha256') or signature.get('img_bytes') is None):
                    raise ValueError('回退配对的来源签名需要 hdr_sha256 和 img_bytes')
                header_hash = sha256(header, check)
                dataset = read_header(header, raw=True)
                labels = sorted({shape['label'] for shape in doc['shapes']})
                if not labels or any(not isinstance(label, str) or not label.strip() for label in labels):
                    raise ValueError('标注缺少有效类别名称')
                if len(labels) != 1:
                    raise ValueError('同一图片的全部区域必须使用同一类别，请核对外部标注')
                regions, _ = roi_maps(annotation, dataset.shape[:2], dict(enumerate(labels, 1)), header_hash)
                if not np.any(regions > 0):
                    raise ValueError('标注没有覆盖有效像素')
                if not fallback and signature.get('img_path') and Path(signature['img_path']).resolve() != Path(dataset.data_path).resolve():
                    raise ValueError('数据文件路径与标注签名不一致')
                if signature.get('img_bytes') is not None:
                    size = signature['img_bytes']
                    if not (type(size) is int or isinstance(size, str) and size.isdecimal()) or int(size) != Path(dataset.data_path).stat().st_size:
                        raise ValueError('数据文件大小与标注签名不一致')
                if sha256(annotation, check) != annotation_hash or sha256(header, check) != header_hash:
                    raise ValueError('扫描期间来源发生变化，请重新检查')
                bound[header].append(dict(hdr=str(header), annotation=str(annotation), labels=labels, region_count=len(doc['shapes']),
                    annotation_sha256=annotation_hash, header_sha256=header_hash,
                    data_path=dataset.data_path, data_snapshot=snapshot(dataset.data_path)))
            except (DataError, OSError, ValueError, KeyError, TypeError) as error:
                detail = error.payload.detail if isinstance(error, DataError) else str(error)
                state['issues'].append(f'{annotation.name}：{detail}')
        for header, pairs in sorted(bound.items()):
            if len(references[header]) > 1:
                state['issues'].append(f'{header.name}：多份标注指向同一原图，未选择其中任何一份')
            else:
                state['pairs'].extend(pairs)
        matched = {p['hdr'] for p in state['pairs']}
        state['unused'] = [str(p) for p in headers if str(p) not in matched]
        if not annotations:
            state['issues'].append('指定位置没有 JSON 标注文件')
        elif not roi_count:
            state['issues'].append('未找到包含 shapes 的 ROI JSON 标注')
        state['preview_issues'] = list(state['issues'])
        state['stage'] = 'review'

    def import_images(self, state, check, persist):
        records = []
        # Labeled imports use the exact preview membership. Newly appearing
        # files require another preview rather than widening a reviewed batch.
        if state['stage'] == 'review' or state.get('frozen_headers'):
            # Pre-upgrade previews mixed registration failures into the same list.
            if 'preview_issues' not in state:
                old = state.pop('annotation_label_issues', [])
                state['preview_issues'] = [s for s in state['issues'] if '：登记失败，' not in s and s not in old]
            state['issues'] = list(state['preview_issues'])
            headers = list(map(Path, state['headers']))
        else:
            state['issues'] = []
            headers = self.headers(state['images'],check)
        state['failed_headers'] = []
        for header in headers:
            check()
            try:
                with connect_database(self.database) as db:
                    support.check_existing(db, header, state['label_project_id'])
                record = self.registry.import_path(str(header), result='batch')[0]
            except (DataError, OSError, ValueError) as error:
                state['failed_headers'].append(str(header))
                detail = error.payload.detail if isinstance(error, DataError) else str(error)
                if isinstance(error, DataError) and error.code == 'IMPORT_BATCH_INVALID':
                    # Each registry call above imports exactly one header.
                    items = error.payload.context.get('items')
                    if items:
                        detail = items[0]['detail']
                detail = ABSOLUTE_FRAGMENT.sub('本地文件', detail).rstrip('。 \t\r\n')
                state['issues'].append(f'{header.name}：登记失败，{detail}')
                continue
            cube = str(record.id)
            if cube not in state['imported_ids']:
                state['imported_ids'].append(cube)
            with connect_database(self.database) as db:
                confirmed = db.execute('SELECT 1 FROM annotation_confirmation_state c JOIN annotation_draft d ON d.cube_id=c.cube_id '
                                       'WHERE c.cube_id=? AND c.draft_revision=d.revision AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)', (cube,)).fetchone()
            if confirmed and cube not in state['ready_ids']:
                state['ready_ids'].append(cube)
            persist()
            records.append(record)
        if not records:
            if state['stage']!='review':
                state['stage']='need_images'
            issues = state['issues']
            detail = '没有成功登记的原图'
            if issues:
                detail += f'。首条异常：{issues[0]}'
                if len(issues) > 1:
                    detail += f'（共 {len(issues)} 条异常）'
                detail += '。可点击“查看接入异常”核对明细'
            raise DataError('DATASET_IMPORT_FAILED', detail)
        # Per-header imports register the leaf folders only. Never infer a wider
        # source from their common prefix or from an unsuccessful input.
        registered = [Path(r.dataset.header_path).resolve() for r in records]
        roots = set()
        for path in map(Path, state['images']):
            if (not path.is_absolute() or path.parent == path or not path.is_dir()
                    or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))):
                continue
            root = path.resolve(strict=True)
            if root.parent != root and any(header.is_relative_to(root) for header in registered):
                roots.add(root)
        if roots:
            self.registry.storage_guard.add_sources(roots)
        return records

    def remember(self, machine, records, round_id):
        from . import context as memory
        context = machine.store.context(machine.session_id)
        # Never leave a previous batch's IDs, or a partial list masquerading
        # as the full batch. Annotation and training read dataset_intake.
        context.pop('last_imported_cube_ids', None)
        context.pop('current_datasets', None)  # Rebuilt from the registry on the next turn.
        if len(records) <= IMPORT_PREVIEW:
            context['last_imported_cube_ids'] = [str(record.id) for record in records]
        listing = {'dataset_count': len(records), 'page_count': min(len(records), IMPORT_PREVIEW)}
        for index, record in enumerate(records[:IMPORT_PREVIEW], 1):
            listing.update({f'dataset_{index}_id': str(record.id), f'dataset_{index}_name': record.display_name})
        context = memory.observe(context, 'datasets.list', {}, listing, round_id=round_id)
        if not context.get('dataset_catalog'):
            context.pop('last_imported_cube_ids', None)
        machine.store.save_context(machine.session_id, context)

    def apply_pair(self, pair, record, state):
        cube = str(record.id)
        if (sha256(Path(pair['annotation'])) != pair['annotation_sha256']
                or sha256(Path(pair['hdr'])) != pair['header_sha256']
                or snapshot(pair['data_path']) != pair['data_snapshot']):
            raise DataError('SOURCE_CHANGED', '配对预览后来源发生变化，请重新检查')
        with connect_database(self.database) as db:
            prior = db.execute('SELECT source_sha256,header_sha256 FROM dataset_external_annotation WHERE cube_id=?', (cube,)).fetchone()
            confirmed = db.execute('SELECT 1 FROM annotation_confirmation_state c JOIN annotation_draft d ON d.cube_id=c.cube_id '
                                   'WHERE c.cube_id=? AND c.draft_revision=d.revision', (cube,)).fetchone()
        if prior == (pair['annotation_sha256'], pair['header_sha256']) and confirmed:
            return
        if len(pair['labels']) != 1:
            raise DataError('IMAGE_CLASS_CONFLICT', '外部标注必须一图一类')
        labels = self.sessions.drafts.labels(cube)
        positions = {}
        for name in pair['labels']:
            matches = [i for i, row in enumerate(labels) if row[1].casefold() == name.casefold() or row[2].casefold() == name.casefold()]
            if len(matches) > 1:
                raise DataError('LABEL_AMBIGUOUS', '外部类别对应多个项目标签，请先调整标签名称')
            if not matches:
                raise DataError('LABEL_REQUIRED', f'尚未创建标签“{name}”，请先在 AI 对话中明确创建，再重新接入标注。导入不会自动创建标签。')
            positions[name] = matches[0]
        # Reuse the external ROI rasterizer, then encode exact pixel runs. This
        # avoids a change in polygon edge semantics between the two backends.
        regions, _ = roi_maps(Path(pair['annotation']), record.dataset.shape[:2],
                              dict(enumerate(pair['labels'], 1)), pair['header_sha256'])
        source_doc = json.loads(Path(pair['annotation']).read_text('utf-8-sig'))
        if (sha256(Path(pair['annotation'])) != pair['annotation_sha256']
                or sha256(Path(pair['hdr'])) != pair['header_sha256']
                or snapshot(pair['data_path']) != pair['data_snapshot']):
            raise DataError('SOURCE_CHANGED', '读取标注期间来源发生变化，请重新检查')
        document = self.sessions.drafts.empty(cube)
        for index, shape in enumerate(source_doc['shapes'], 1):
            document['regions'].append(dict(region_id=f'r-{index:04d}', op='add', class_index=positions[shape['label']],
                geometry=dict(type='pixel_set', rows=encode_rle(regions == index), segments_fingerprint=None),
                source='migration', confidence='high', created_at=state['created_at']))
        self.sessions.import_external(cube, document)
        with connect_database(self.database) as db:
            db.execute('INSERT INTO dataset_external_annotation VALUES (?,?,?,?) ON CONFLICT(cube_id) DO UPDATE SET '
                       'source_path=excluded.source_path,source_sha256=excluded.source_sha256,header_sha256=excluded.header_sha256',
                       (cube, pair['annotation'], pair['annotation_sha256'], pair['header_sha256']))

    def attach(self, machine, content, cube):
        from spectrumagent import projects
        with connect_database(self.database) as db:
            projects.require(db, 'cube', cube)
        record, _ = self.registry.get(cube)
        state = self.read(machine.session_id)
        if state and state['stage'] not in ('imported', 'cancelled'):
            raise DataError('INVALID_REQUEST', '请先完成或关闭本对话中正在核对的导入。')
        state = dict(id=str(uuid4()), stage='need_annotations', mode='labeled',
                     images=[str(record.header_path)], annotations=[], created_at=now(),
                     preview_only=False, issues=[], pairs=[], imported_ids=[], ready_ids=[])
        return self.generate(machine, content, 'collect', state)

    def generate(self, machine, content, action, state, *, paths=None, choice=None, command=None, expected_id=None, completed_cube_ids=None, preset=None):
        from spectrumagent.projects import session_project
        sid, store = machine.session_id, machine.store
        if state:
            state['label_project_id'] = session_project(self.database, sid)
        row = store.new_round(sid, PATHS.sub('本地输入源', content), [], 'running')
        control = getattr(machine, 'control', None)
        check = control.check if control else lambda: None
        step_count = 0
        def step(tool, summary):
            nonlocal step_count
            step_count += 1
            return machine._step_event(store.add_step(row, tool, {}, 'ok', summary, 0))
        def finish(answer, *, card=True, imported=None):
            answer = PATHS.sub('本地文件', answer)
            if state and card:
                self.refresh_annotations(state)
                self.save(sid, state)
            if imported is not None:
                # The durable batch is already complete. A cache failure must
                # never send the user back to the mode picker.
                try:
                    self.remember(machine, imported, row['id'])
                except (DataError, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
                    answer += '本次登记已保存，但会话中的数据目录未更新。无需重新导入，可回复“查看已导入的数据”刷新目录。'
            store.save_answer(row['id'], answer)
            store.round_status(row['id'], 'done')
            return 'done', dict(content=answer, step_count=step_count, request_status='finished', reply_status='replied',
                                **({'data_intake': self.card(state)} if state and card else {}))
        try:
            check()
            if action in TRAIN_ACTIONS:
                if (expected_id or command) and (not state or (expected_id or command[2]) != state['id']):
                    yield finish('这张导入卡片已失效，请使用当前会话最新的导入卡片。', card=False)
                    return
                if state and state['stage'] == 'cancelled' and action != '标注后配置':
                    yield finish('本次导入已经取消，请重新发起导入。', card=False)
                    return
                from spectrumagent.experiments.workspace_training import prepare
                if action == '标注后配置':
                    targets = list(completed_cube_ids or [])
                    if not targets or len(set(targets)) != len(targets):
                        raise DataError('INVALID_REQUEST', '本次标注范围必须非空且不能重复')
                    from spectrumagent.experiments.workspace_training import confirmed_cube_ids
                    with connect_database(self.database) as db:
                        from spectrumagent import projects
                        for cube in targets: projects.require(db, 'cube', cube)
                        confirmed = set(confirmed_cube_ids(db, only=set(targets)))
                    missing = len(set(targets) - confirmed)
                    if missing:
                        raise DataError('ANNOTATION_REQUIRED', f'本次标注范围仍有 {missing} 张未保存或标注已修改，请保存后再配置预处理。')
                elif state and state['imported_ids']:
                    targets = list(state['imported_ids'])
                else:
                    with connect_database(self.database) as db:
                        from spectrumagent.projects import current
                        targets = [r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=? ORDER BY rowid', (current(db),))]
                from spectrumagent.agent.authorization import dataset_references
                if DATASET_REF.search(content):
                    catalog = [{'id': row['id'], 'ref': f'D{index}'}
                               for index, row in enumerate(self.catalog_rows(), 1)]
                    selected = dataset_references(content, catalog)
                    if not selected:
                        raise DataError('DATASET_SCOPE_REQUIRED','未能核实指定的图片范围，未建立草稿。')
                    targets = selected
                from .step_plan import read as read_plan
                plan = read_plan(self.database, sid)
                scope_text = content + ('\n'+plan['document']['preamble'] if plan and plan['step'] == 0 else '')
                named = IMPORTED_DIRECTORY.search(scope_text)
                if named and action != '标注后配置':
                    key = named[1].casefold()
                    targets = [cube for cube in targets if key in {p.casefold() for p in Path(self.registry.get(cube)[0].header_path).parts}]
                    if not targets:
                        raise DataError('DATASET_SCOPE_REQUIRED', '当前项目中没有唯一匹配的这批数据，请选择项目或明确样品范围；未建立方案。')
                dialogue = machine.tools.experiment_dialogue
                no_defaults = bool(plan and plan['document'].get('no_defaults') or re.search(r'不要.*默认|不用默认|不使用默认', content))
                from .training_handoff import inspect, configuration
                from .task_index import reading
                # A deictic batch reference does not authorize a project-wide fallback.
                selection = targets if (action == '标注后配置' or state and state['imported_ids']
                                        or DATASET_REF.search(content) or named or '当前项目' in content) else None
                with reading(machine.tools) as (db,project):
                    checked = inspect(db,machine.tools,project,content,selected=selection)
                refresh = checked.refresh_candidate if action == '标注后配置' else None
                if not checked.ready and not refresh:
                    yield finish(checked.answer,card=False)
                    return
                def authorize(db):
                    from spectrumagent.projects import current
                    from spectrumagent.experiments.admission import desktop
                    from .step_plan import read_in
                    check()
                    machine.tools.service.require_active(sid,machine.tools.annotation_epoch)
                    if (desktop(db)!=project or current(db)!=project or machine.tools.service._scope_in(db,sid)!=machine.tools.binding
                            or read_in(db,sid)!=plan or inspect(db,machine.tools,project,content,selected=selection).stamp!=checked.stamp):
                        raise DataError('EXPERIMENT_DRAFT_CONFLICT','标注、权限或草稿已变化，请重新核对。')
                prepare(dialogue,self.registry,self.sessions,sid,checked.ids,check,no_defaults=no_defaults,
                        authorize=authorize,request_id=machine.tools.request_id,refresh=refresh, preset=preset)
                record = dialogue._read(sid)
                view = dialogue.presented(sid, row['turn_id'], check=check)
                yield step('experiments.draft_presentation',dialogue.draft_presentation(sid,view,check))
                note = '已更新标注并保留原参数。' if refresh else ''
                yield finish(note+configuration(record)+'仅建立方案，未执行训练。\n'+view['question'],card=False)
                return
            if action == 'list':
                from . import context as memory
                lines = []
                listing = {}
                titles = {'need_annotation': '待标注', 'need_preprocess': '已标注，可配置训练', 'ready': '已标注，有配方结果'}
                for index, record in enumerate(self.catalog_rows(), 1):
                    if index <= memory.DATASET_PREVIEW_LIMIT:
                        listing.update({f'dataset_{index}_id': record['id'], f'dataset_{index}_name': record['display_name']})
                    lines.append(f"D{index} · {record['display_name']} · {titles.get(record.get('workflow_status'), '待标注')}")
                listing.update(count=len(lines), truncated=len(lines) > memory.DATASET_PREVIEW_LIMIT)
                context = store.context(sid)
                context = memory.observe(context, 'datasets.list', {}, listing, round_id=row['id'])
                store.save_context(sid, context)
                yield step('datasets.list', listing)
                yield finish(f'已登记 {len(lines)} 个数据集。\n'+'\n'.join(lines), card=False)
                return
            if not state or command and command[2] != state['id'] or expected_id and expected_id != state['id']:
                yield finish('这张导入卡片已失效，请使用当前会话最新的导入卡片。', card=False)
                return
            if expected_id and self.read(sid) != state:
                yield finish('原导入批次已更新，请使用最新卡片。', card=False)
                return
            self.refresh_annotations(state)
            # A new import supersedes the old directory-role draft, but never
            # discards its local source references or any completed results.
            if action == 'start':
                with connect_database(self.database) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_pairing_intake'").fetchone():
                        db.execute('DELETE FROM experiment_pairing_intake WHERE session_id=?', (sid,))
            if action in ('resume', 'retry_failed'):
                retry = state.get('failed_headers') if action == 'retry_failed' else None
                if action == 'retry_failed' and not retry:
                    yield finish('没有需要重试的登记失败项。')
                    return
                sources = retry or state.get('headers') or state['images']
                if not sources:
                    yield finish('原导入批次不可用，请重新选择数据。', card=False)
                    return
                state = dict(id=str(uuid4()), stage='need_images', mode=None, images=list(sources),
                             annotations=[],created_at=now(), issues=[], pairs=[], imported_ids=[],
                             ready_ids=[], label_project_id=state['label_project_id'])
                action = 'start'
            if action == '取消数据导入':
                state['stage'] = 'cancelled'
                state.pop('rename_preview',None)
                yield finish(f"已停止本次导入。已登记 {len(state['imported_ids'])} 张，原图、标签和已完成的标注均保留。")
                return
            if state['stage'] == 'cancelled':
                yield finish('本次导入已经取消，请重新发起导入。', card=False)
                return
            if action == 'stale_labels':
                yield finish('这张导入卡片已失效，请使用最新的导入卡片。', card=False)
                return
            if action == 'invalid_labels':
                state = self.read(sid)
                if not state or state['id'] != expected_id or state['stage'] == 'cancelled':
                    yield finish('这张导入卡片已失效，请使用最新的导入卡片。', card=False)
                else:
                    state['label_form_open'] = True
                    yield finish('标签创建未完成，请检查名称和格式后重新预览。')
                return
            if action=='cancel_rename':
                state.pop('rename_preview',None)
                yield finish('已取消改名，原标签保持不变。')
                return
            if action=='rename':
                request = support.rename_request(content.strip(' 。！!'))
                answer = support.rename(machine,state,content,request)
                yield finish(answer)
                return
            if action == 'skip_labels':
                state.update(label_form_open=False, label_draft=[])
                yield finish('可以稍后分类。已有标签、原图和标注保持不变。')
                return
            if action in {'groups','unassigned'}:
                yield finish(support.groups(self.database,state,action=='unassigned'))
                return
            if action == 'suggest':
                from .mapping_tools import propose
                hint = support.folder_hint(state.get('headers',[]))
                if not support.numbered_folders(state.get('headers',[])):
                    hint = propose(machine,state,'按文件夹名分类',check) or hint
                yield finish(hint)
                return
            if action == 'open_labels':
                state['label_form_open'] = True
                yield finish('请填写标签名称，先预览新增与复用情况，再确认创建。')
                return
            if action == '进入人工标注':
                targets = state['imported_ids']
                missing, _ = check_inputs('annotation', 'workspace', images=bool(targets))
                if missing:
                    yield finish('本次尚无可进入该步骤的样品，请先完成数据接入。')
                    return
                # Opening the workbench resolves scope only; no segmentation
                # or annotation preparation is started by this action.
                context = store.context(sid)
                machine.tools.select_annotation_targets(targets, context)
                store.save_context(sid, context)
                state['stage'] = 'imported'
                state['label_form_open'] = False
                answer = finish(f'本批 {len(targets)} 张图片。可在对话工作台补画、擦除并保存，也可先预览自动标注方案。')
                yield answer[0], {**answer[1], 'annotation_target_cube_ids': targets,
                                  'reply_status': 'needs_input', 'task_result': 'needs_input'}
                return
            if action == '查看导入异常':
                yield finish(issue_summary(state))
                return
            if action == '调整标注路径':
                state.update(stage='need_annotations', mode='labeled', pairs=[], issues=[], annotations=[],preview_only=False)
                yield finish('请选择或输入对应的标注目录或 JSON 文件路径。')
                return
            if action == '使用已配对标注':
                if state['stage'] == 'imported' and not state.get('annotation_retry'):
                    yield finish('这批数据已经接入，可直接进入后续步骤。')
                    return
                if state.get('annotation_retry') and state['stage'] == 'imported':
                    state['stage'] = 'review'
                if state['stage'] != 'review' or not state['pairs']:
                    yield finish('请先提供标注路径并完成有效配对。')
                    return
                # Revalidate the complete preview before any imports or labels.
                for pair in state['pairs']:
                    check()
                    if (sha256(Path(pair['annotation']), check) != pair['annotation_sha256']
                            or sha256(Path(pair['hdr']), check) != pair['header_sha256']
                            or snapshot(pair['data_path']) != pair['data_snapshot']):
                        raise DataError('SOURCE_CHANGED', '配对预览后来源发生变化，请重新检查标注路径')
                records = self.import_images(state, check, lambda: self.save(sid, state))
                self.save(sid, state)
                yield step('datasets.import', {'status': 'imported', 'dataset_count': len(records)})
                indexed = {os.path.normcase(str(Path(r.dataset.header_path).resolve())): r for r in records}
                state['annotation_retry'] = len(records) < len(state['headers'])
                for pair in state['pairs']:
                    check()
                    record = indexed.get(os.path.normcase(pair['hdr']))
                    if record is None:
                        continue  # Its registration error is already in issues.
                    try:
                        self.apply_pair(pair, record, state)
                        cube = str(record.id)
                        if cube not in state['ready_ids']:
                            state['ready_ids'].append(cube)
                        self.save(sid, state)
                        yield step('annotations.external_import', {'status': 'saved', 'cube_id': cube})
                    except (DataError, OSError, ValueError) as error:
                        detail = error.payload.detail if isinstance(error, DataError) else str(error)
                        detail = ABSOLUTE_FRAGMENT.sub('本地文件', detail)
                        state['issues'].append(f"{Path(pair['hdr']).name}：{detail}")
                        state['annotation_retry'] = True
                state['stage'] = 'imported'
                yield finish(f"已登记 {len(state['imported_ids'])} 个数据集，其中 {len(state['ready_ids'])} 个具备可用标注。"
                    + ('请查看接入异常，按提示补齐标签或修正原图后点击“重新接入标注”。' if state['annotation_retry'] else
                       '可在对话中配置预处理与训练。其余样品可补充标注。'), imported=records)
                return
            if action == '选择导入方式':
                mode = choice if command is None else {'未标注': 'unlabeled', '已有标注': 'labeled'}.get(command[3])
                if mode=='unlabeled' and state['stage'] in {'review','need_annotations'} and state.get('imported_ids'):
                    state.update(mode='unlabeled',stage='imported',annotations=[],pairs=[],unused=[],annotation_retry=False)
                    state['issues']=[i for i in state['issues'] if '：登记失败，' in i]
                    yield finish(f"已保留 {len(state['imported_ids'])} 张原图，没有接入新的区域标注。")
                    return
                switch_to_unlabeled = (mode == 'unlabeled' and state['stage'] in {'review', 'need_annotations'}
                                       and not state['imported_ids'])
                if mode is None or (not switch_to_unlabeled and state['stage'] not in {'choose_mode', 'need_images'}):
                    yield finish('导入方式已经确定，请使用当前步骤的操作。')
                    return
                if switch_to_unlabeled:
                    state.update(stage='need_images', annotations=[], pairs=[], issues=[], unused=[])
                    for key in ('headers','frozen_headers','preview_issues','annotation_retry', 'annotation_label_issues'):
                        state.pop(key, None)
                choice = mode
            if choice:
                state['preview_only'] = False
                state['mode'] = choice
            from .mapping_tools import INTENT
            intent = PATHS.sub(' ', content).strip()
            if INTENT.search(intent):
                state['mapping_intent'] = intent[:1000]
            if paths:
                # Bind every path to the nearest explicit field. A path-only
                # reply belongs to the field currently being requested.
                matches = list(PATHS.finditer(content))
                groups = defaultdict(list)
                role = 'annotations' if state['images'] and state['mode'] == 'labeled' and action != 'start' else 'images'
                cursor = 0
                for match, path in zip(matches, paths):
                    fields = list(re.finditer(r'原图|原始数据|标注(?=目录|文件|路径|位置|在|为|\s*[：:]|\s*$)', content[cursor:match.start()]))
                    if fields:
                        role = 'annotations' if fields[-1][0] == '标注' else 'images'
                    # route() resolves paths before dispatch. Check the original
                    # spelling too, before a linked image directory loses its identity.
                    if role == 'images' and Path(path).is_dir():
                        original = Path(match['quoted'] or match['bare'])
                        if any(p.is_symlink() or p.is_junction() for p in (original, *original.parents)):
                            raise DataError('INVALID_PATH', '原图目录不能包含符号链接或联结，请选择实际目录')
                    groups[role].append(path)
                    cursor = match.end()
                state.update(groups)
                if groups.get('annotations'):
                    state['mode']='labeled'
                if groups.get('images') and not state['imported_ids']:
                    for key in ('frozen_headers','headers','preview_issues','failed_headers'):
                        state.pop(key,None)
            if action == '检查同目录标注':
                state['preview_only']=False
                state['mode'] = 'labeled'
                state['annotations'] = list(dict.fromkeys(str(Path(p) if Path(p).is_dir() else Path(p).parent) for p in state['images']))
            if not state['images']:
                state['stage'] = 'need_images'
                yield finish('数据放在哪里？贴上路径，或选择目录、文件。随时可以说“放弃导入”。')
                return
            if state.get('preview_only') and not state['mode']:
                headers = self.headers(state['images'],check)
                state.update(stage='choose_mode',headers=list(map(str,headers)),frozen_headers=True)
                yield finish(f'找到 {len(headers)} 个原图头文件，尚未登记。可以说“只导原图”或检查已有标注。')
                return
            if not state['mode']:
                headers = (list(map(Path,state['headers'])) if state.get('frozen_headers')
                           else self.headers(state['images'],check))
                state.update(headers=list(map(str,headers)),frozen_headers=True)
                self.save(sid,state)
                sidecars = support.discover(state['images'],headers,check)
                if sidecars:
                    state.update(mode='labeled',annotations=sidecars)
                    self.preview(state,check,headers)
                else:
                    state['mode']='unlabeled'
            if state['mode']=='unlabeled' or (state['stage']=='review' and state.get('frozen_headers')):
                records = self.import_images(state,check,lambda: self.save(sid,state))
                count = len(records)
                existing = sum(bool(r.existing) for r in records)
                failed = len(state['failed_headers'])
                state['stage'] = 'review' if state['mode']=='labeled' else 'imported'
                self.save(sid,state)
                yield step('datasets.import', {'status':'imported','dataset_count':count})
                note = (f'新增 {count} 张。' if not existing else
                        f'新增 {count-existing} 张，已有 {existing} 张。')
                if failed:
                    note += f'另有 {failed} 张登记失败，可说“只重试失败项”。'
                if state['stage']=='review':
                    paired=len(state['pairs'])
                    if paired:
                        note += f'找到 {paired} 份匹配的区域标注。要沿用吗？也可以说“只导原图”。'
                    else:
                        note += '发现标注文件，但没有可靠配对。可查看异常或说“只导原图”。'
                else:
                    from .mapping_tools import propose
                    intent = state.pop('mapping_intent','')
                    registered = [r.dataset.header_path for r in records]
                    hint = support.folder_hint(registered)
                    self.refresh_annotations(state)
                    if state['ready_ids']:
                        note += f"其中 {len(state['ready_ids'])} 张已有保存的标注。"
                    if re.search('先不分|不建标签|暂不分类|只导原图',content):
                        note += '暂不分类。'
                    elif len(state['ready_ids'])<count:
                        note += (propose(machine,state,intent,check) if intent and not support.numbered_folders(registered) else '') or hint
                yield finish(note,imported=records)
            elif not state['annotations']:
                state['stage'] = 'need_annotations'
                yield finish('标注放在哪里？可以选 ROI JSON、目录，或说“与原图同目录”“只导原图”。')
            else:
                frozen = list(map(Path,state['headers'])) if state.get('imported_ids') and state.get('headers') else None
                self.preview(state,check,frozen)
                yield finish(f"原图 {len(state['headers'])} 个，成功配对 {len(state['pairs'])} 个，未配对 {len(state['unused'])} 个，异常 {len(state['issues'])} 条。请核对类别与异常后接入标注。")
        except (DataError, OSError, ValueError, KeyError, TypeError) as error:
            detail = error.payload.detail if isinstance(error, DataError) else str(error)
            if isinstance(error, DataError) and action in TRAIN_ACTIONS:
                detail = detail.rstrip('。 \t\r\n')
                if error.code == 'INSUFFICIENT_CLASSES':
                    detail += '。请在画布补标不同的前景类并保存，再点击“配置预处理与训练”'
                yield finish('暂无法建立训练方案：'+detail+'。', card=bool(state and state['imported_ids']))
                return
            # This local reply is rendered directly; never included in a model
            # prompt. Redact paths nevertheless to keep history summaries safe.
            detail = PATHS.sub('本地文件', detail).rstrip('。 \t\r\n')
            if action == 'list':
                yield finish(f"未能刷新数据目录：{detail}。已登记的样品保留。", card=False)
                return
            if action == '进入人工标注' and state and state['imported_ids']:
                yield finish(f"已登记 {len(state['imported_ids'])} 个数据集，未能进入人工标注：{detail}。无需重新导入。")
                return
            yield finish('数据接入未完成：'+detail+'。请调整路径或重新检查；已完成的样品保留。')
