"""Pure draft comparison and the three distinct transactional persistence targets."""
from copy import deepcopy
from itertools import zip_longest
import json
from uuid import uuid4

from spectrumagent import projects
from spectrumagent.csv_preprocessing import adoption as csv
from spectrumagent.experiments import (admission, csv_usage, image_preview, workspace_evidence,
                                       workspace_parameters, workspace_plan, workspace_training)
from spectrumagent.experiments.source_use import digest
from spectrumagent.preprocess import drafts, preview, spectral_preview, submissions
from .spectral_snapshot import require
from .tools.experiments import DraftUpdate

LABEL = {'training':'实验训练草稿', 'image':'影像配方草稿', 'table':'独立 CSV 预处理配置草稿'}
LIMITS = {'training':'保留划分、取谱与模型，未启动训练或寻优。',
          'image':'未保存正式配方或处理图片。', 'table':'原表未变，未执行或发布新表。'}
OPS = {**spectral_preview.NAMES, 'sg_smooth':'SG 平滑', 'sg_derivative':'SG 导数',
       'standardize':'标准化', 'band_select':'选带', 'band_aggregate':'波段聚合'}
FIELDS = dict(window='窗口', polyorder='多项式阶', order='求导阶', derivative='求导阶',
              method='方法', mode='边界', zero_std='零分母', n_components='分量数',
              delta_nm='间距(nm)', range='范围', target='网格', clip='截断')


def display(value):
    if isinstance(value, list):
        if not all(type(item) in (int,float) for item in value):
            return f'已设置 {len(value)} 项'
        if len(value) > 8:
            return f'{value[0]}…{value[-1]}（{len(value)} 项）'
        return str(value)
    if isinstance(value, str) and (len(value) > 32 or any(c in value for c in ('/', chr(92), ':'))):
        return '已设置'
    return '清空' if value is None else str(value)


def describe(step):
    return OPS.get(step['op'], '其他步骤') + ' ' + '、'.join(
        FIELDS.get(k,k)+'='+display(v) for k,v in step['params'].items()
        if k != 'source' and k.isidentifier() and len(k)<=32 and not isinstance(v, dict))


def summary(chain):
    return ' → '.join(describe(s).strip() for s in chain) or '无附加步骤'


def differences(before, after):
    changes = []
    for i,(a,b) in enumerate(zip_longest(before,after),1):
        prefix = f'第{i}步'
        if not a or not b or (a['op'],a['version']) != (b['op'],b['version']):
            changes.append(('steps',prefix+('追加 '+describe(b) if not a else
                           '删除 '+describe(a) if not b else describe(a)+' → '+describe(b))))
            continue
        left,right = a['params'],b['params']
        for k in sorted(left.keys() | right.keys()):
            if k not in left or k not in right or left[k] != right[k]:
                old = display(left[k]) if k in left else '未设'
                new = display(right[k]) if k in right else '移除'
                if (old == new and isinstance(right.get(k),list) and isinstance(left.get(k),list)
                        and len(left[k])==len(right[k]) and all(type(x) in (int,float) for x in right[k])):
                    j = next(j for j,(x,y) in enumerate(zip(left[k],right[k]),1) if x!=y)
                    new += f'，第{j}项 {left[k][j-1]} → {right[k][j-1]}'
                changes.append((k,prefix+OPS.get(a['op'],'')+FIELDS.get(k,k)+f' {old} → {new}'))
    return changes


def permission(db, tools, source, *, create=False):
    sid = tools.session_id
    tools.service.require_active(sid,tools.annotation_epoch)
    admission.Submission.capture(db,sid,'experiment' if source=='training' else 'preprocess').check_session(db)
    project = projects.current(db)
    require(admission.desktop(db) == project and not db.execute(
        'SELECT 1 FROM agent_session_archive WHERE session_id=?',(sid,)).fetchone())
    if source == 'image':
        tools.resolve('preprocess.draft_update')
        if create:
            tools.resolve('preprocess.draft_get')
    elif source == 'training':
        tools.resolve('experiments.draft_update')
        tools.experiment_dialogue._check_training_change(db,sid)
    else:
        from spectrumagent.tasks import Caller
        protocol = getattr(tools.service,'csv_draft_protocol',None)
        require(source == 'table' and not tools.work and protocol and protocol.drafts is tools.clarification_drafts
                and protocol.drafts.registry.supports(csv.PROVIDER,1),
                '此通道未开放独立 CSV 配置编辑，请在有权限的项目全局会话操作。')
        protocol._scope(db,Caller(project_id=project,session_id=sid,
                        principal='authenticated-desktop-user',channel='agent-chat'))
    return project


def recipe(db,tools):
    row = db.execute("""SELECT d.draft_id,d.revision,d.pipeline,d.source_recipe_version_id,d.metadata
        FROM recipe_current_draft c JOIN recipe_draft d USING(owner_session_id,draft_id)
        WHERE c.owner_session_id=?""",(tools.session_id,)).fetchone()
    if row:
        tools._draft_in(db,row[0])
        if row[3]:
            drafts.assert_available(db,version_id=row[3])
    return row


def image_edit(db, tools, meta, entry, letter, ids):
    row = recipe(db,tools)
    registry = tools.base.preview_runner.operators
    source = meta['recipe_version']
    if source:
        projects.require(db,'recipe_version',source)
        drafts.assert_available(db,version_id=source)
    def normalize(steps):
        return preview.validate(registry,{'原链':steps},meta['bands'])['原链'] if steps else []
    current = json.loads(row[2])['steps'] if row else meta['steps']
    before = normalize(current)
    if row:
        require(before == normalize(meta['steps']) and (not source or row[3] == source),
                '当前配方草稿与试算基线不同，已保留未保存修改。请以当前草稿重新试算。')
    else:
        permission(db,tools,'image',create=True)
    chain = deepcopy(current)
    for i,step in enumerate(entry['requested'][letter]):
        if i >= len(chain):
            chain.append(deepcopy(step))
        else:
            require((chain[i]['op'],chain[i]['version']) == (step['op'],step['version']))
            for k,v in step['params'].items():
                if before[i]['params'].get(k) != v:
                    chain[i]['params'][k] = v
    final = normalize(chain)
    pipeline = dict(steps=chain)
    validation = drafts.validate_draft(pipeline,registry)
    require(final == entry['plans'][letter] and validation['valid']
            and len(submissions.encode(pipeline).encode()) <= 65536, '最终配方无法完整验证，请重新核对。')
    confirmation = db.execute("""SELECT confirmation_id FROM recipe_execution_confirmation
        WHERE draft_id=? AND status='valid' ORDER BY confirmation_id""",(row[0],)).fetchall() if row else []
    return dict(before=before, final=final, chain=chain, validation=validation, original=row, version=source,
                ids=(row[0] if row else ids[0] if ids else str(uuid4()),), revision=row[1] if row else 0,
                guard=digest([row,confirmation]), notice='原执行确认将失效。' if confirmation else '')


def training_steps(steps, *, normalize=False):
    result = []
    for step in steps:
        if normalize:
            try:
                step = workspace_plan.STEP.validate_python(step).model_dump(mode='json')
            except ValueError:
                pass  # An incomplete current field remains visible in the delta.
        result.append(dict(op=step['op'],version=1,params={k:v for k,v in step.items() if k!='op'}))
    return result


def training_edit(db, tools, meta, entry, letter):
    owner, dialogue = tools.session_id, tools.experiment_dialogue
    record, claimed, study, confirmation = dialogue._training_state(owner,db)
    require(not claimed and record == meta['record'], '训练修订已被认领或改变，请先核对任务。')
    original = record['document']
    current = original.get('preprocessing',[])
    prefix = entry['spec'].get('prefix')
    suffix = current[prefix:] if prefix else []
    requested, effective = entry['plans'][letter],entry['effective'][letter]
    notice = ''
    if prefix and (suffix or len(meta['full_chain'])>prefix):
        require(len(requested)==prefix and meta['full_chain'][prefix:]==suffix
                and len(current)>=prefix, '候选后段或新增位置无法与原链对齐，请按全链重新试算。')
        require([s.get('n_components') for s in current[:prefix] if s['op']=='pca'] ==
                [s['params']['n_components'] for s in effective if s['op']=='pca'],
                '前缀改变了输出维数，请先进行全链试算。')
        notice += '原后段保留，未参与本次试算。'
    chain = []
    for raw,actual in zip(requested,effective,strict=True):
        step = dict(op=raw['op'],**raw['params'])
        if raw['op']=='savgol':
            for k in ('derivative','delta_nm'):
                step[k] = actual['params'][k]
        chain.append(step)
    chain.extend(deepcopy(suffix))
    draft = deepcopy(original)
    draft['preprocessing'] = chain
    try:
        DraftUpdate.model_validate(dict(expected_revision=record['revision'], preprocessing=chain))
        if original.get('workspace_selection'):
            audit = workspace_evidence.recheck(db,deepcopy(original))
            require(audit['goal']==original.get('isolation_goal','object'))
            checks = workspace_parameters.inspect(deepcopy(draft),original,{},candidate=True)
            require(not checks.issues, '保留原模型或后段后，训练配置不合法，请先核对完整训练方案。')
        else:
            csv_usage.check_experiment(db,dialogue,record)
        config = dialogue._config({**record,'document':draft},metadata_only=True)
        final = training_steps([s.model_dump(mode='json') for s in config.preprocessing])
        require(final[:len(effective)] == effective and len(final)==len(chain))
        if getattr(config.model,'kind','') in ('plsda','plsr'):
            width = entry.get('width') or entry['stages'][letter][-1][0].shape[1]
            require(config.model.n_components <= width,'原模型潜变量超过处理后维数，请核对全链。')
    except preview.Invalid:
        raise
    except ValueError as exc:
        raise preview.Invalid('最终训练配置未通过完整校验，请先补齐草稿或重新试算全链。') from exc
    if meta.get('candidate'):
        relative = differences(training_steps(meta['full_chain'][:prefix],normalize=True),effective)
        notice += '相对 P 候选'+('、'.join(v for _,v in relative) or '无变化')+'。不带入候选模型，整套候选须回组合预检。'
    card = image_preview.latest(db,owner)
    if card.get('plan_ref'):
        notice += '旧候选将失效。'
    if study or confirmation or record['reviewed_revision']:
        notice += '旧训练审阅及寻优预览将失效。'
    return dict(before=training_steps(current,normalize=True),final=final,chain=training_steps(chain),
                document=draft, original=record, ids=(owner,),revision=record['revision'],
                guard=digest([record,study and study['id'],dialogue.confirmations(owner,db),card]),notice=notice)


def compare(db,tools,meta,entry,letter,name,ids=None):
    source = entry['source']
    project = permission(db,tools,source)
    if source=='image':
        edit = image_edit(db,tools,meta,entry,letter,ids)
    elif source=='training':
        edit = training_edit(db,tools,meta,entry,letter)
    else:
        table = csv.prepare(db,tools.clarification_drafts,meta,tools.session_id,
                            entry['effective'][letter],entry['plans'][letter],name,ids)
        d, old = table['document'], table['original']
        edit = dict(**table,final=entry['effective'][letter],chain=csv.steps(d),
                    ids=(d.scope.draft_id,d.inputs[0].reference_id),revision=old.revision if old else 0,
                    guard=digest([table['binding'],old.model_dump(mode='json') if old else None]))
    changes = differences(edit['before'],edit['final'])
    if changes and edit.get('obsolete'):
        changes.append(('steps','清理已失配的步骤参数'))
    edit.update(project=project,source=source,changes=changes)
    if source=='image':
        edit['image_files'] = meta['image_files']
    return edit


def persist(db,tools,edit):
    owner,source = tools.session_id,edit['source']
    permission(db,tools,source,create=not edit['revision'])
    if source=='training':
        dialogue = tools.experiment_dialogue
        require(dialogue._read(owner,db)==edit['original'])
        workspace_training.persist_edit(dialogue,db,owner,edit['original'],edit['document'])
    elif source=='table':
        csv.persist(db,tools.clarification_drafts,edit,tools.request_id)
    else:
        require(recipe(db,tools)==edit['original'])
        pipeline = dict(steps=edit['chain'])
        identifier, = edit['ids']
        if edit['revision']:
            result = db.execute("""UPDATE recipe_draft SET pipeline=?,validation_result=?,revision=revision+1,
                updated_at=? WHERE draft_id=? AND owner_session_id=? AND revision=?""",
                (submissions.encode(pipeline),submissions.encode(edit['validation']),submissions.now(),
                 identifier,owner,edit['revision']))
            require(result.rowcount==1)
            db.execute("UPDATE recipe_execution_confirmation SET status='invalid' WHERE draft_id=? AND status='valid'",
                       (identifier,))
        else:
            tools.base.preview_runner.drafts.insert_in(db,owner,edit['version'],pipeline,
                                                       only_if_absent=True,identifier=identifier)


def current(db,owner,project,source):
    """Only return the actual current pointer, including later manual changes."""
    if source=='image':
        row = db.execute("""SELECT d.draft_id,d.revision,d.pipeline,d.source_recipe_version_id
            FROM recipe_current_draft c JOIN recipe_draft d USING(owner_session_id,draft_id)
            WHERE c.owner_session_id=?""",(owner,)).fetchone()
        if row:
            if row[3]:
                projects.require(db,'recipe_version',row[3])
            return row[0],row[1],json.loads(row[2])['steps']
    elif source=='training':
        row = db.execute('SELECT revision,document_json FROM experiment_dialogue WHERE session_id=? AND active=1',
                         (owner,)).fetchone()
        if row:
            return owner,row[0],training_steps(json.loads(row[1]).get('preprocessing',[]))
    else:
        from spectrumagent.clarification.store import DraftService
        d = DraftService.read_active_in(db,project,owner)
        if d and d.provider_id==csv.PROVIDER and d.operation==csv.OP:
            return d.scope.draft_id,d.revision,csv.steps(d)
    return None
