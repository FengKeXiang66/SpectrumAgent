"""Read saved workspace evidence, then (only with a live edit grant) enter configuration."""
from collections import Counter
from dataclasses import dataclass
import json
import re

from spectrumagent.data import DataError
from spectrumagent.experiments import workspace_evidence
from spectrumagent.experiments.workspace_training import confirmed_cube_ids
from .observations import digest
from .task_index import reading

PREPARE = 'experiments.workspace_training_prepare'


def intent(content):
    """Small offline admission grammar. Other wording stays with the main planner."""
    text = (content or '').strip(' 。！!').replace(' ', '').replace(',', '，')
    if not text or len(text)>100:
        return None
    if re.fullmatch(r'(?:请)?继续(?:之前|上次|原来|刚才)?的?训练方案(?:继续)?|接着上次的训练方案继续', text):
        return 'resume'
    if text in ('打开训练草稿卡开始配置', '请打开训练草稿卡开始配置'):
        return 'prepare'
    parts = text.split('，')
    status = re.fullmatch(r'(?:现在|我|已经|已|都|全部|全都)*(?:对(?:这批)?数据)?标注?(?:完成|完毕|完|好)了?|(?:请)?(?:检查|核对|看看)(?:一下)?标注情况',parts[0])
    if status and (len(parts)==1 or len(parts)==2 and parts[1].rstrip('？?') in ('接下来呢','下一步呢')):
        return 'observe'
    # Every clause must be accounted for before granting a direct draft edit.
    action = parts[-1] if len(parts)==1 or status and len(parts)==2 else ''
    if re.fullmatch(r'(?:如果没问题就|符合条件就)?(?:请|帮我|请帮我)?(?:(?:用|使用)(?:整个项目|本次标注范围|当前导入批次|这批数据))?(?:开始配置模型|(?:准备|开始)?训练|(?:建立|创建|准备|建)(?:分类)?训练方案|使用刚才标注的数据进行分类)', action):
        return 'prepare'
    return None


def configuration(record):
    doc = record.get('document') or {}
    rows = doc.get('workspace_selection') or []
    model = doc.get('model') or {}
    kind = model.get('kind','PLS-DA' if model else '待选')
    split = ('已配置测试集' if doc.get('test') else '仅训练' if doc.get('test_usage')=='none'
             else '未设置独立测试集')
    prep = '、'.join(str(p.get('op') or p.get('kind') or '已配置') for p in
                    (doc.get('preprocessing') or []) if isinstance(p,dict)) or '无附加步骤'
    return (f'训练草稿第 {record["revision"]} 版' + (f'，{len(rows)} 张' if rows else '') +
            f'，{split}，预处理为{prep}，模型为 {kind}。')


def draft_answer(name,result):
    if result.get('outcome'):
        names = {'current':'当前值','candidate':'候选值','default':'默认值','choices':'可选值',
                 'minimum':'下限','maximum':'上限','increment':'步长','unit':'单位','specified':'指定值'}
        fields = [str(v) for k,v in result.items() if k.startswith('param_') or
                  k in ('label','detail','supported','reason','recommendation','basis')]
        fields.extend(f'{label} {result[key]}' for key,label in names.items() if key in result)
        return '；'.join(fields) or '请指定要核对的参数。'
    if result.get('state')=='absent' or not result.get('revision'):
        return '当前没有训练草稿。' if name.endswith('draft_get') else '当前没有推理草稿。'
    label = '训练' if name.endswith('draft_get') else '推理'
    return f'{label}草稿第 {result["revision"]} 版。' + ('已关闭。' if result.get('state')=='closed' else '') + (
        result.get('plan') or result.get('next_step') or '尚未提交新的执行。')


@dataclass
class Assessment:
    ids: list
    stamp: str
    summary: dict
    answer: str
    ready: bool = False
    reuse: bool = False
    refresh_candidate: dict | None = None


def named_selection(db, project, *, class_names=None, folder_names=None):
    """Resolve names only against this project's registered images, never scan the filesystem."""
    from spectrumagent.annotation.folders import directory_identity, norm
    from .experiment_authorization import require

    names = class_names if class_names is not None else folder_names
    def key(name):
        value = norm(name)
        return value if class_names is not None else value.replace('\\', '/')
    wanted = {key(name): set() for name in names}
    require(bool(wanted) and '' not in wanted and len(wanted) == len(names), '请提供非空、不重复的类别或文件夹名称。')
    ids = {}
    if class_names is not None:
        rows = db.execute("""SELECT d.id,l.name,l.id FROM dataset_registry d
            JOIN annotation_confirmation_state c ON c.cube_id=d.id
            JOIN annotation a ON a.version_id=c.annotation_version_id AND a.pixel_count>0
            JOIN label l ON l.id=a.label_id AND l.project_id=d.project_id AND l.deleted_at IS NULL AND l.is_background=0
            WHERE d.project_id=? ORDER BY d.rowid""", (project,))
        for cube, name, identity in rows:
            if norm(name) in wanted:
                wanted[norm(name)].add(identity)
                ids[cube] = None
    else:
        from spectrumagent.storage.guard import for_database
        sources = for_database(db.execute('PRAGMA database_list').fetchone()[2]).sources
        headers = db.execute("""SELECT id,json_extract(payload,'$.header_path') FROM dataset_registry
            WHERE project_id=? AND json_valid(payload) ORDER BY rowid""", (project,))
        for cube, header in headers:
            if not isinstance(header, str) or not header:
                continue
            ref, display = directory_identity(project, header, sources)
            for alias in {key(display), key(display.rsplit('/', 1)[-1]), norm(ref)} & wanted.keys():
                wanted[alias].add(ref)
                ids[cube] = None
    require(all(wanted.values()), '所选类别或文件夹未全部匹配当前项目，请核对名称或逐张选图。')
    require(all(len(matches)==1 for matches in wanted.values()), '存在同名类别或文件夹，请使用选图界面的完整目录名或图片编号明确范围。')
    return list(ids)


def inspect(db, tools, project, text, *, selected=None, resume=False, class_names=None, folder_names=None, all_project=False, saved_images=False):
    from spectrumagent.experiments.session_state import _intake_document
    from .experiment_authorization import snapshot
    if getattr(tools, 'online', False):
        text = ''  # Model-selected scope fields and real session objects only.
    sid = tools.session_id
    existing = {} if tools.work else snapshot(db,tools.experiment_dialogue,sid)
    record = existing.get('record') or {}
    doc = record.get('document') or {}
    prior = [r['cube_id'] for r in doc.get('workspace_selection',[])]
    intake = _intake_document(db,sid) or {}
    imported = intake.get('imported_ids') if intake.get('stage')!='cancelled' else []
    context = json.loads(db.execute('SELECT context_json FROM agent_session WHERE id=?',(sid,)).fetchone()[0] or '{}')
    flow = context.get('annotation_flow_request') or {}
    grant = tools.service.authorization_records.get(flow.get('authorization_id'),{})
    batch = grant.get('cube_ids') if grant.get('session_id')==sid and grant.get('boot_id')==tools.service.boot_id else []
    project_ids = [] if tools.work else [r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=? ORDER BY rowid',(project,))]
    uncertain = False
    if tools.work:
        source = '本工作会话'
        members = db.execute('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal',(sid,)).fetchall()
        if any(not tools.service.availability(c)['available'] or not tools.engine or
               tools.engine.source_identity(c)[0]!=key for c,key in members):
            raise DataError('SESSION_SOURCE_MISMATCH','工作会话的图片来源已变化，请先核对原范围。')
        ids = project_ids = [c for c,_ in members]
    elif class_names is not None or folder_names is not None:
        source = '指定类别' if class_names is not None else '指定文件夹'
        ids = named_selection(db, project, class_names=class_names, folder_names=folder_names)
    elif selected is not None:
        source,ids = '所选范围',list(selected)
    elif saved_images:
        source, ids = '项目已保存标注', confirmed_cube_ids(db)
    elif resume:
        source,ids = '原方案',prior
    elif all_project or re.search(r'整个项目|当前项目(?:中|内)?的?(?:全部|所有)', re.sub(r'\s+', '', text)):
        source,ids = '当前项目',project_ids
    elif batch and '本次标注范围' in text:
        source,ids = '本次标注',batch
    elif imported and '当前导入批次' in text:
        source,ids = '当前导入批次',imported
    elif '当前导入批次' in text or '本次标注范围' in text:
        raise DataError('SESSION_REFERENCE_INVALID','未能定位原批次，请明确指定要使用的图片。')
    elif batch or imported:
        source,ids = ('本次标注',batch) if batch else ('当前导入批次',imported)
        uncertain = bool(batch and imported and set(batch)!=set(imported))
    elif prior:
        source,ids = '现有训练方案',prior
    else:
        source,ids = '当前项目',project_ids
        uncertain = len(ids)>1
    if len(set(ids))!=len(ids) or not set(ids)<=set(project_ids):
        raise DataError('SESSION_SCOPE_MISMATCH','原图片范围已变化，请重新指定本项目的数据。')
    issues = {}
    if not tools.work and (class_names is not None or folder_names is not None or selected is not None):
        from spectrumagent.annotation.overview import training_rows
        issues = {item['cube_id']: item['training_issue'] for item in training_rows(db, ids)}
        saved = {cube for cube, issue in issues.items() if not issue}
    else:
        saved = set(confirmed_cube_ids(db,only=set(ids))) if not tools.work else set()
    rows = []
    labels = set()
    for cube in ids:
        if tools.work:
            from spectrumagent.annotation.image_class import eligible
            if not eligible(db,cube):
                continue
        elif cube not in saved:
            continue
        row = db.execute("""SELECT c.annotation_version_id,c.document_sha256,c.draft_revision,l.id,l.name
            FROM annotation_confirmation_state c JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
            JOIN annotation_version v ON v.id=c.annotation_version_id AND v.cube_id=c.cube_id AND v.labeled_pixels>0
            JOIN annotation a ON a.version_id=v.id AND a.pixel_count>0
            JOIN label l ON l.id=a.label_id AND l.project_id=? AND l.deleted_at IS NULL AND l.is_background=0
            WHERE c.cube_id=? AND NOT EXISTS(SELECT 1 FROM annotation_review_open WHERE cube_id=c.cube_id)
            AND v.id=(SELECT id FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1)""",
            (project,cube,cube)).fetchone()
        if row:
            labels.add(row[4])
            rows.append((cube,tuple(row),workspace_evidence.registry_version(db,cube)))
    busy = not tools.work and db.execute("""SELECT 1 FROM experiment_task WHERE session_id=? AND status IN ('queued','running')
            UNION ALL SELECT 1 FROM study_task WHERE session_id=? AND status IN ('queued','running')""",(sid,sid)).fetchone()
    stamp = digest([project,sid,tools.binding,tools.annotation_epoch,source,ids,rows,existing, bool(busy),uncertain])
    summary = dict(sample_count=len(ids),annotated_count=len(rows),class_count=len(labels),
                   training_revision=record.get('revision',0),busy=bool(busy))
    prefix = f'{source}共 {len(ids)} 张，已保存有效标注 {len(rows)} 张，有效前景类别 {len(labels)} 个。'
    def reply(note,**flags):
        return Assessment(ids,stamp,summary,prefix+note,**flags)
    if tools.work:
        return reply('工作会话不能建立工作台训练方案，请在同项目全局会话指定原图片范围。')
    if resume and not prior:
        return reply(configuration(record) if doc else '本会话没有原工作台训练方案，请指定要继续的方案。')
    if not ids:
        return reply('请指定含有已登记图片的工作台范围。')
    if busy:
        return reply('本会话已有训练或寻优任务在进行，未重复提交。')
    if uncertain and source!='当前项目':
        return reply('要使用本次标注范围，还是当前导入批次？')
    if len(rows)!=len(ids):
        missing = set(ids)-{r[0] for r in rows}
        if issues:
            counts = Counter(issues.get(c) or '标注版本需核对' for c in ids if c in missing)
            reasons = '、'.join(f'{reason} {count} 张' for reason, count in counts.items())
            return reply(f'需排除 {len(missing)} 张（{reasons}）。未自动缩小范围，请核对后保存或在选图界面只选可用图片。')
        numbers = '、'.join(str(i) for i,c in enumerate(ids,1) if c in missing) if len(missing)<=8 else ''
        return reply(f'还有 {len(missing)} 张未保存、已变化或标注无效'+(f'（范围内第 {numbers} 张）' if numbers else '')+'，请先核对并保存这些图片。')
    if len(labels)<2:
        return reply('分类至少需要两个不同的有效前景类别，请补充并保存另一类。')
    if uncertain:
        return reply('满足建稿的标注条件。要用整个项目建立训练方案，还是指定一批图片？')
    if doc:
        if set(prior)!=set(ids):
            return reply('当前草稿使用其他来源，已保留原配置。要继续原方案还是另选会话准备这批数据？')
        try:
            workspace_evidence.check_versions(db,doc)
            workspace_evidence.check_stamps(record)
            if not all(r.get('annotation_version') and r.get('registry_version') for r in doc['workspace_selection']):
                raise ValueError()
        except (DataError,OSError,KeyError,ValueError):
            # Only an explicit annotation-complete action can consume this candidate.
            # General chat, old plans, changed files and held-out samples stay read-only.
            candidate = None
            if (selected is not None and len(prior)==len(ids) and record.get('active')
                    and record.get('run_status')=='idle' and not record.get('base_experiment_id')
                    and not any(existing.get(k) for k in ('claimed','study','review','preview'))
                    and not doc.get('test') and len(doc.get('train',{}).get('members',[]))==len(ids)):
                versions = {cube: state[:2] for cube,state,_ in rows}
                registry = {cube: version for cube,_,version in rows}
                members = doc['workspace_selection']
                same_sources = all(m.get('annotation_version') and m.get('annotation_sha256') and m.get('stamps')
                                   and m.get('registry_version') == registry[m['cube_id']] for m in members)
                changed_masks = any((m.get('annotation_version'),m.get('annotation_sha256')) != versions[m['cube_id']]
                                    for m in members)
                if same_sources and changed_masks:
                    try:
                        workspace_evidence.check_stamps(record)
                        candidate = record
                    except (DataError,OSError,KeyError,ValueError):
                        pass
            return reply('原草稿的标注或来源已变化，已保留原方案。可在新对话中用最新标注创建训练方案。',
                         refresh_candidate=candidate)
        if not record.get('active') or record.get('run_status')!='idle' or existing['claimed']:
            return reply(configuration(record)+'原方案已关闭或曾提交，可先查看原结果或明确要求恢复方案。')
        return reply(configuration(record)+'已保留原设置，可继续调整划分、取谱、预处理或模型。正式训练需另行确认。',reuse=True)
    if any(existing.get(k) for k in ('claimed','study','review','preview')):
        return reply('已有待处理方案，请先核对原方案。')
    return reply('满足建稿的标注条件。要用这批图片建立分类训练方案吗？',ready=True)


def respond(machine,content,mode,*,recovery=False):
    from .workflow import generate
    from .request_recovery import checkpoint
    tools, sid, store = machine.tools,machine.session_id,machine.store
    with reading(tools) as (db,project):
        result = inspect(db,tools,project,content,resume=mode=='resume')
    allowed = mode=='prepare' and result.ready and not recovery and not store.pending(sid)
    if mode=='prepare' and result.ready and not allowed:
        result.answer = ('当前有待确认步骤，请先核对原方案。' if store.pending(sid)
                         else '已重新核对标注。原请求的写入授权需重新确认，是否用这批图片建立训练方案？')
    checkpoint(machine,'checked' if allowed else 'inspected',stamp=result.stamp)
    row = store.new_round(sid,content,[],'running')
    step = store.add_step(row,'workspace.annotation_check',{},'ok',result.summary,0)
    if not allowed:
        store.save_answer(row['id'],result.answer)
    store.round_status(row['id'],'done')
    yield machine._step_event(step)
    if allowed:
        tools.handoff_stamp = result.stamp
        yield from generate(machine,content=content, edit_action=(PREPARE,dict(cube_ids=result.ids)))
        return
    yield 'done',dict(content=result.answer,step_count=1,request_status='finished',
                      reply_status='replied' if result.reuse else 'needs_input',task_result='observed')
