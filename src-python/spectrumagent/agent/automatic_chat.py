"""Deterministic, non-executing chat shortcuts for automatic annotation."""
import re
import json

from .annotation_dialogue import Review
RESULTS = {'保存本批自动标注','核对并保存','保存自动标注结果','查看自动标注结果','查看本次自动标注结果','查看已保存标注','查看已保存的标注','查看标注结果'}
PROGRESS = {'自动标注进度','查看自动标注进度','自动标注完成了吗'}

START = {'自动标注','开始自动标注','帮我自动标注','帮我开始自动标注','预览自动标注','修改标注范围','选择标注范围'}
SCOPE = {'自动标注本批':'intake','自动标注本批图片':'intake','本批自动标注':'intake','自动标注当前导入批次':'intake','自动标注剩余图片':'intake','自动标注整个项目':'project',
         '自动标注已选图片':'chosen','处理刚才选择的数据':'chosen','自动标注当前图片':'current',
         '本批待标注图片':'intake','本批全部':'intake','整个项目':'project','已选图片':'chosen',
         '本批图片':'intake','本批':'intake','这批图片':'intake'}
METHOD = {'使用 SAM 自动分割':'sam','SAM':'sam','SAM 自动选区':'sam','使用内部取样提纯':'interior',
          'SAM 提纯':'interior','单波段阈值':'screen','自动筛选单波段阈值':'screen',
          '使用自动筛选单波段阈值':'screen','单波段自动标注':'screen','自动选波段':'screen','自动选择单波段阈值':'screen','用单波段阈值':'screen',
          '用单波段':'screen','用自动筛选单波段阈值':'screen','使用单波段阈值':'screen','单波段':'screen','用 SAM':'sam','用SAM':'sam'}
OTHER = {'每张图只有一个主体':dict(single=True),'一张图可能有多个物体':dict(single=False),
         '单主体':dict(single=True),'多目标':dict(single=False),'不剪边':dict(radius=0),
         '保留多个目标':dict(single=False),'只保留主体':dict(single=True),'不去边':dict(radius=0),
         '目标比背景亮':dict(polarity='bright'),'目标比背景暗':dict(polarity='dark'),
         '亮目标':dict(polarity='bright'),'暗目标':dict(polarity='dark'),'自动判断明暗':dict(polarity='auto')}
FOLDER = re.compile(r'(?:只|仅)?(?:自动标注|标注|处理)?(?:文件夹|目录)\s*[:：]?\s*([^\s，,。？！?、/\\]{1,80})')
NUMBERS = re.compile(r'(?:只|仅)?(?:自动标注|标注|处理)?\s*(D\d+(?:[、，, ]+D\d+)*)',re.I)
TRIM = re.compile(r'(剪边|去边|裁边|内缩|边缘内缩|最小面积|最小区域)(?:设置为|改为|改成|设为)?\s*(\d{1,6})\s*(?:px|像素)?',re.I)

def parse(content, state):
    """Recognize complete instructions only. No execution command is produced here."""
    text = content.strip(' 。！!')
    pending = state.peek() if state else None
    editing = pending and pending.kind=='automatic' and not pending.data.get('retry') and not pending.data.get('sam')
    if text in START:
        return dict(operation='start')
    if text in SCOPE and (editing or text.startswith('自动标注')):
        return dict(operation='start',scope=SCOPE[text])
    if text in METHOD and (editing or '单波段' in text or text=='使用 SAM 自动分割'):
        return dict(method=METHOD[text],use_reference=False)
    if editing and text in OTHER:
        return OTHER[text]
    if editing and re.fullmatch(r'整批(?:类别为|标为|设为|指定为)\s*[^、，,。？！?]+',text):
        return dict(source='manual',image_class=re.split('类别为|标为|设为|指定为',text,maxsplit=1)[1].strip())
    if editing or text.startswith('自动标注'):
        if match:=FOLDER.fullmatch(text):
            return dict(operation='start',scope='intake',directory=match[1])
        if match:=NUMBERS.fullmatch(text):
            return dict(operation='start',scope='intake',images=re.findall(r'D\d+',match[1],re.I))
    args={}
    parts = re.split('[，,。；;]',text)
    # Only parse a complete sequence of known clauses. Never turn a partial
    # match (especially a negation or an approval) into a plan.
    if len(parts)>1 and parts[0].strip() in START:
        parts=parts[1:]
    for part in parts:
        key = part.strip()
        if key in METHOD and 'method' not in args:
            args.update(method=METHOD[key],use_reference=False)
        elif key in SCOPE and 'scope' not in args:
            args['scope']=SCOPE[key]
        elif 'scope' not in args and (folder:=FOLDER.fullmatch(key)):
            args.update(scope='intake',directory=folder[1])
        elif key in OTHER and not args.keys() & OTHER[key].keys():
            args.update(OTHER[key])
        elif match:=TRIM.fullmatch(key):
            name = 'minimum' if match[1].startswith('最小') else 'radius'
            if name in args:
                return None
            args[name]=int(match[2])
        else:
            return None
    if editing or 'method' in args and ('单波段' in text or '自动标注' in text):
        if 'scope' in args and not args.get('method') and len(parts)>1:
            return None
        return args


def guiding(turn, args):
    if turn.ui_action:
        op = turn.ui_action.get('operation')
        if op == 'scope':
            return 'scope'
        return 'method' if args.scope in ('intake', 'chosen', 'project') and not args.method else None
    if getattr(turn, 'model_planned', False):
        return None
    raw = turn.text.strip(' 。！!')
    if raw in START:
        return 'scope'
    if raw in SCOPE or args.scope=='intake' and (args.directory or args.images):
        if not args.method and parse(raw,turn.state):
            return 'method'
    return None


def prompt(turn,stage,project,total=0,description=''):
    if stage=='scope':
        turn.state.auto_draft = None
        question = '要标注哪些图片？'
        note = '可输入“文件夹 1”只选本批某个文件夹。' if turn.intake.get('stage')=='imported' else '已保存的图片会跳过。'
        if turn.memory.get('dataset_catalog') and turn.intake.get('stage')=='imported':
            note += '也可用列表编号，如“D1、D2”。'
    else:
        question = f'选中 {total} 张，用哪种方案？'
        note = f'{description}。背景较均匀可选单波段，背景复杂可选 SAM。'
    data = dict(project=project,guide=stage,blocked=False,epoch=turn.epoch,boot=turn.service.boot_id,
                independent=False,prior_task=(turn.expected_task or {}).get('job_ref'))
    card = dict(title=question,note=note,guide=stage,total=total,operation='start',blocked=True,
                lines=[],issues=[],workbench=[],independent=False)
    turn.state.publish(Review('automatic',data,card))
    return dict(stage='preview',kind='automatic',total=total,message=question)


def review_images(service,sid,row):
    """Bind candidates and confirmed images to the session's latest verified job."""
    from backend.database import connect_database
    from spectrumagent.annotation.progress import owned_batch_in
    from spectrumagent.experiments.workspace_training import confirmed_cube_ids
    from spectrumagent.data import DataError
    from .reference_dialogue import allowed
    if row['status'] in ('queued','running','canceling'):
        return [], [], []
    try:
        with connect_database(service.database) as db:
            db.execute('BEGIN')
            bound = owned_batch_in(db,sid,service.preparation,allowed(db,sid))
            if not bound or bound[0]['job_ref']!=row['job_ref']:
                return [], [], []
            job,_ = bound
            saved = {r[0] for r in db.execute(
                'SELECT cube_id FROM annotation_version WHERE cube_id IN (SELECT value FROM json_each(?))',
                (json.dumps(job['request']['cube_ids']),))}
            confirmed = set(confirmed_cube_ids(db, only=saved)) if saved else set()
            # A corrected draft can coexist with the previous published version.
            # Only resume edits for this exact round. Never substitute a later job.
            rows = db.execute("""SELECT j.cube_id,j.ref,d.revision<>c.draft_revision
                FROM annotation_auto_job j
                LEFT JOIN annotation_draft d ON d.cube_id=j.cube_id
                LEFT JOIN annotation_confirmation_state c ON c.cube_id=j.cube_id
                WHERE j.cube_id IN (SELECT value FROM json_each(?))
                AND j.rowid=(SELECT MAX(rowid) FROM annotation_auto_job WHERE cube_id=j.cube_id)""",
                (json.dumps(job['request']['cube_ids']),))
            latest = {cube: (ref,dirty) for cube,ref,dirty in rows}
            ready, missing, published = [], [], []
            for item in job['items']:
                cube = item['cube_id']
                ref, dirty = latest.get(cube,(None,False))
                if (not ref or ref != item.get('auto_job_ref')
                        or item['status'] not in ('ready','no_candidates')):
                    continue
                image = dict(id=cube,name=item['display_name'],ref=ref)
                if cube in confirmed:
                    published.append(image)
                elif cube not in saved or dirty:
                    (ready if item['status']=='ready' else missing).append(image)
            return ready, missing, published
    except DataError:
        return [], [], []
