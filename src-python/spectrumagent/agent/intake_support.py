"""Local-only discovery and presentation for the ENVI import conversation."""
from collections import Counter
import json
import os
from pathlib import Path
import re

from backend.database import connect_database
from spectrumagent.api.relink import source_signature
from spectrumagent.api.registry import read_header
from spectrumagent.data import DataError


def discover(images, headers, check):
    """Only inspect sibling sidecars for individual files, never broaden image scope."""
    candidates = set()
    for value in images:
        root = Path(value)
        if root.is_dir():
            def failed(error):
                raise DataError("DIRECTORY_UNREADABLE", "标注目录未能检查完，请检查权限") from error
            for folder, dirs, names in os.walk(root, onerror=failed, followlinks=False):
                check()
                dirs[:] = [d for d in dirs if not (Path(folder)/d).is_junction()
                           and not (Path(folder)/d).is_symlink()]
                candidates.update(Path(folder)/n for n in names if n.lower().endswith('.json'))
        else:
            for h in headers:
                if h.parent == root.parent and h.stem.casefold() in (root.stem.casefold(), root.name.casefold()):
                    candidates.update([h.with_suffix('.json'), h.with_suffix('.roi.json')])
    found = []
    for p in sorted(candidates):
        check()
        if not p.is_file() or p.is_symlink() or p in headers:
            continue
        try:
            doc = json.loads(p.read_text('utf-8-sig'))
        except (ValueError, OSError):
            if p.with_suffix('.hdr') in headers or p.name.lower().endswith('.roi.json'):
                found.append(str(p))
            continue
        if isinstance(doc, dict) and 'shapes' in doc:
            found.append(str(p))
    return found


def check_existing(db, header, project):
    row = db.execute("""SELECT d.project_id,s.signature FROM dataset_registry d
        LEFT JOIN dataset_source_signature s ON s.cube_id=d.id
        WHERE d.header_key=? AND d.raw=0""", (os.path.normcase(str(header.resolve())),)).fetchone()
    if row:
        if row[0] != project:
            raise DataError('PROJECT_CONFLICT', '此路径已在其他项目登记，请切换到原项目或另选来源')
        if row[1] and row[1] != source_signature(read_header(header), full=row[1].startswith('full:')):
            raise DataError('SOURCE_CHANGED', '原图与登记版本不同，已保留原记录，请核对来源')


FOLDER_LABELS = re.compile(
    r'(?:请|帮我|请帮我)?(?:按(?:照)?|使用|用)(?:文件夹|目录)(?:名称|名)?'
    r'(?:自动)?(?:设置标签|创建标签|新建标签|建标签|分类|分|作为标签|打标签)'
)


def numbered_folders(paths):
    return bool(paths) and all(re.fullmatch(r'[0-9._ -]+', Path(p).parent.name) for p in paths)


def folder_hint(paths):
    counts = Counter(Path(p).parent.name for p in paths)
    if not counts:
        return ''
    if numbered_folders(paths):
        return f'{len(counts)} 个文件夹只有编号，可按文件夹创建标签。'
    if len(counts) == 1:
        return '可直接说“创建标签：类别名”。'
    return f'共 {len(counts)} 个文件夹，可按文件夹分类。'


def groups(database, state, only_unassigned=False):
    from spectrumagent.annotation.mapping_store import expectation
    ids = state['imported_ids']
    project = state['label_project_id']
    counts = Counter()
    with connect_database(database) as db:
        db.execute('BEGIN')
        rows = db.execute("""SELECT d.id,l.name FROM dataset_registry d
            LEFT JOIN sample_label s ON s.cube_id=d.id AND s.project_id=d.project_id
            LEFT JOIN label l ON l.id=s.label_id AND l.project_id=d.project_id AND l.deleted_at IS NULL
            WHERE d.project_id=? AND d.id IN (SELECT value FROM json_each(?))
            ORDER BY d.rowid""", (project,json.dumps(ids))).fetchall()
        grouped = {}
        for cube,name in rows:
            names = grouped.setdefault(cube,set())
            if name:
                names.add(name)
        checked = {}
        for cube,names in grouped.items():
            if names:
                key = '、'.join(sorted(names))
            else:
                expected = expectation(db,cube,checked)
                key = ('预期 ' + expected['name'] if expected and expected['status']=='mapped' else None)
            if not only_unassigned or not key:
                counts[key] += 1
    if not grouped:
        return '本批还没有图片。'
    if not counts:
        return '本批没有未分类图片。'
    if list(counts)==[None]:
        return f'还有 {counts[None]} 张未分类。可以说“按文件夹创建标签”。'
    if (3 <= len(counts) <= 12 and all(key and key.startswith('预期 ') for key in counts)
            and len(set(counts.values()))==1 and sum(map(len,counts))<95):
        names = '、'.join(key[3:] for key in counts)
        return f'预期类别 {names}，各 {next(iter(counts.values()))} 张。'
    lines = [f'{name or "未分类"}：{n} 张' for name,n in counts.items()]
    return '\n'.join(lines)


RENAME = re.compile(r'(?:请|帮我|请帮我)?(?:把|将)?(?:标签(?:名称|名)?\s*)?[“"]?([^“”"。？！?，,]{0,100}?)[”"]?\s*(?:修改为|改为|改成|重命名为)\s*[“"]?([^“”"。？！?，,]{1,100})[”"]?')
CONFIRM = re.compile(r'确认改名(?:\s*#([0-9a-f]{10}))?')


def rename_request(text):
    if '标签' not in text or re.search(r'如何|怎么|能否|不要|别把|是否|可不可以|不想|不改|取消|[？?]',text):
        return None
    match = RENAME.fullmatch(text)
    if match and (text.startswith(('把','将','标签','请把','请将','帮我把','帮我将','请帮我把','请帮我将'))):
        return match[1].strip().removeprefix('标签').strip(), match[2].strip()
    return None


def rename(machine, state, text, request):
    """Only a live, original confirmation can commit the exact preview in this intake."""
    from time import time
    from uuid import uuid4
    from .annotation_dialogue import Turn, labels_snapshot
    from spectrumagent.annotation.labels import LabelStore
    from spectrumagent import projects

    if not hasattr(machine.tools,'annotation_epoch') or machine.tools.work:
        return '请在当前项目的全局对话里管理标签。'
    turn = Turn(machine,text.strip())
    turn.require_user()
    project = state['label_project_id']
    store = LabelStore(turn.service.database)
    if request:
        old,new = request
        state.pop('rename_preview', None)
        with connect_database(store.database) as db:
            db.execute('BEGIN')
            rows = db.execute('SELECT id,name,code FROM label WHERE project_id=? AND deleted_at IS NULL AND is_background=0',(project,)).fetchall()
            found = [r for r in rows if not old or r[1].casefold()==old.casefold()]
            if len(found)!=1:
                return '请指明一个已有标签，例如“把标签 PE 改为 聚乙烯”。'
            key,old,code=found[0]
            if not new or any(r[1].casefold()==new.casefold() for r in rows):
                return '新名称为空或已存在，没有更改或合并标签。'
            used = store._draft_references(db,code,project)
            samples = db.execute('SELECT count(*) FROM sample_label WHERE label_id=?',(key,)).fetchone()[0]
            ref = uuid4().hex[:10]
            state['rename_preview'] = dict(id=key,old=old,name=new,ref=ref,stamp=labels_snapshot(db,project),
                expires=time()+300,boot=turn.service.boot_id,epoch=turn.epoch,used=used,samples=samples)
        return (f'把“{old}”改为“{new}”？涉及 {samples} 个图片关联、{used} 张草稿。'
                f'保留标签 ID、区域与历史快照。请回复“确认改名 #{ref}”，或说“取消改名”。')
    draft = state.pop('rename_preview',None)
    confirm = CONFIRM.fullmatch(text.strip(' 。！!'))
    if not draft or not confirm or confirm[1] != draft['ref']:
        if draft:
            state['rename_preview']=draft
            return f"请核对名称后回复“确认改名 #{draft['ref']}”。"
        return '当前没有有效的改名预览，请重新说明原名和新名。'
    def guard(db):
        turn.check()
        document = db.execute('SELECT document_json FROM dataset_intake WHERE session_id=?',(machine.session_id,)).fetchone()
        current = json.loads(document[0]) if document else {}
        label = db.execute('SELECT code FROM label WHERE id=? AND project_id=? AND deleted_at IS NULL',
                           (draft['id'],project)).fetchone()
        if (not label or current.get('id')!=state['id'] or current.get('rename_preview')!=draft
                or draft['expires'] < time() or draft['boot']!=turn.service.boot_id or draft['epoch']!=turn.epoch
                or projects.current(db)!=project or labels_snapshot(db,project)!=draft['stamp']
                or store._draft_references(db,label[0],project)!=draft['used']
                or db.execute('SELECT count(*) FROM sample_label WHERE label_id=?',(draft['id'],)).fetchone()[0]!=draft['samples']):
            raise DataError('STALE_PREVIEW','标签、关联或会话已更改，请重新预览')
    updated = store.update(draft['id'],name=draft['name'],guard=guard)
    for label in state.get('labels',[]):
        if label['id']==updated['id']:
            label['name']=updated['name']
    return f"已将“{draft['old']}”改为“{updated['name']}”。已有区域和历史快照已保留。"
