"""Adopt only displayed, completed paired trials. No executable model tool."""
import json
import re
import sqlite3
from itertools import zip_longest
from time import monotonic, time

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.mapping_store import preview_lock
from spectrumagent.data import DataError
from spectrumagent.experiments import image_preview, source_use, inputs
from spectrumagent.experiments.confirmation import command
from spectrumagent.preprocess import preview, spectral_preview
from . import preprocess_snapshot as image, spectral_snapshot as spectra, preprocess_targets as targets
from .band_eligibility import previous
from .band_trials import checker
from .sam_snapshot import reading
from .spectral_snapshot import require, digest
from .tools.preprocess_preview import TOOL

APPLIED = 'preprocess.adoption'
STALE = '试算、选择或草稿依据已变化，请重新核对方案。'
SELECT = re.compile(r'就用|采用|(?<!候)选[定择]?|换[为成]?(?=\s*(?:方案|[ABC]|第))|写[进入到]|带[入到回]|应用|用到|放进|更新到|改到|套用', re.I)
REFERENCE = re.compile(r'刚才|试算|对比结果|这个方案|这组|第二个|上轮|那组|这次变更')
CANCEL = command(r'(?:算了(?:[，, ]*先放着)?|先放着|取消|(?:取消|撤掉|撤销|放弃)(?:这次|本次|当前的?)?(?:预处理)?(?:采用|变更|写入)(?:预览)?(?:[，, ]*保留(?:对比|试算)结果)?)')
STATUS = re.compile(r'生效了|写入了吗|写进去了吗|写好了吗|采用了吗|断[线流]|读回|当前设置|现在的设置|刚才写[了的]|采用结果|写入结果|现在什么设置')
SHORT = {'好','好的','确认','可以','同意','行','就这样','是','是的','继续','确定','可以了'}
# Closed, whole-utterance consent. Extra qualifiers, reported speech and changed
# parameters cannot be discarded while looking for an affirmative substring.
TARGET = r'(?:当前|这个|这份|原)?(?:实验训练|训练|影像配方|配方|独立CSV预处理配置|CSV预处理配置|CSV配置|预处理配置|配置)?草稿'
ITEM = r'(?:刚才的?|这个|这次的?|该|当前的?)?(?:预处理)?(?:方案|参数|改动|变更|窗口|设置|它|这一项|[ABC](?:方案|的参数)?|第[一二三123]个(?:方案)?)'
WRITE = r'(?:写入|写进|写到|更新到|应用到|带入|放进|改到|更新|修改)'
CONSENT = command(
    rf'(?P<yes>确认|确定|同意|批准|明确同意)?(?:只|仅|就|只需|仅需)?'
    rf'(?:(?:把|将)?(?:{ITEM})?{WRITE}(?:{TARGET})?|(?:采用|使用|用|应用|带入)(?:{ITEM})?'
    rf'(?:[，,]?(?:只|仅)?{WRITE}{TARGET})?|替换{TARGET}的?(?:全部|所有)步骤|(?:新建|创建){TARGET}(?:并|再)?(?:带入|写入|采用|应用)(?:{ITEM})?)'
    r'(?:[，,]?(?:先)?(?:别|不要|不)(?:开始|启动|执行)?(?:训练|寻优|发布|处理|执行|保存(?:配方)?))*')


def letters(text):
    result = re.findall(r'(?<![A-Za-z])[ABC](?![A-Za-z])',text.upper())
    result += ['ABC'['一二三123'.index(x)%3] for x in re.findall(r'第\s*([一二三123])\s*(?:个|种|项|组)',text)]
    return set(result)


def hint(text):
    from .preprocess_intent import source_hint
    # A limitation on execution does not select a training adapter.
    target = re.sub(r'(?:先)?(?:不要|别|不)(?:开始|启动)?训练|(?:并|再)?(?:开始|启动)训练','',text)
    source = source_hint(target)
    if source == 'native':
        return source
    if '配置草稿' in target or '独立CSV' in target.upper().replace(' ', ''):
        return 'mixed' if source in ('training','image') else 'table'
    if source in ('training','table') and ('配方' in target or '影像方案' in target):
        return 'mixed'
    return source


def adjacent(db,tools):
    row = db.execute("""SELECT request_id FROM agent_session_event
        WHERE session_id=? AND kind IN ('user','decision') AND request_id<>?
        ORDER BY seq DESC LIMIT 1""",(tools.session_id,tools.request_id)).fetchone()
    return row and row[0]


def displayed(db,tools,request,group,*,answer=None,tool=TOOL,field='preprocess_group',outcome='observed'):
    row = db.execute("""SELECT json_extract(d.payload_json,'$.content') FROM agent_session_request r
        JOIN agent_session_event s USING(session_id,request_id) JOIN agent_session_event d USING(session_id,request_id)
        WHERE r.session_id=? AND r.request_id=? AND r.input_kind='content' AND r.status='completed'
        AND r.events_complete=1 AND r.boot_id=? AND s.origin='live' AND s.kind='step'
        AND json_extract(s.payload_json,'$.tool')=? AND json_extract(s.payload_json,'$.status')='ok'
        AND json_extract(s.payload_json,?)=?
        AND d.origin='live' AND d.kind='done' AND d.seq>s.seq
        AND json_extract(d.payload_json,'$.task_result')=?""",
        (tools.session_id,request,tools.service.boot_id,tool,'$.result_summary.'+field,group,outcome)).fetchone()
    return bool(row and row[0] and (answer is None or answer == digest(row[0])))


def usage(db,entry,meta):
    rows = meta.get('rows') if entry['source']!='image' else [source_use.image(meta['cube'],entry['origin']['binary'])]
    if meta.get('record'):
        rows = meta['record']['document'].get('workspace_selection') or rows
    graph = source_use.Graph(db,rows)
    keys = set().union(*(graph.group(r) for r in rows))
    csv = []
    if 'access' in meta:
        from spectrumagent.experiments.csv_usage import overlaps
        csv = [digest(row) for row in db.execute("""SELECT operation,scope_json,verified,accessed_at
            FROM csv_preprocess_use WHERE project_id=? ORDER BY operation""",(meta['project'],))
            if overlaps(json.loads(row[1]),meta['access'])]
    return digest([graph.validation_binding(keys),sorted(keys & graph.held),csv])


def seal(db,tools,entry,meta):
    require(displayed(db,tools,tools.request_id,entry['group']))
    entry.update(trial_request=tools.request_id,usage=usage(db,entry,meta),
                 order=list(entry['plans']),adapter=meta.get('adapter','preprocess.image_run'))
    entry['proof'] = proof(entry)


def proof(entry):
    return digest([entry[k] for k in ('trial_request','group','order','source','adapter','binding',
                  'spec','baseline','plans','operation','members','usage')] +
                  [entry.get('requested'),entry.get('effective'),entry.get('own_access')])


def publish(tools):
    """Called only after successful stream exhaustion. History cannot recreate a selection."""
    choice = getattr(tools,'pending_adoption',None)
    if not choice:
        return
    entry = tools.service.preprocess_trials.latest(tools,source=choice['source'])
    if entry and entry['group']==choice['group'] and monotonic()<choice['expires']:
        with reading(tools) as db:
            if displayed(db,tools,tools.request_id,entry['group'],answer=choice['answer']):
                entry['selection'] = choice


def admit(machine, original):
    """Narrow the existing loop before generic confirmation, CSV and execution capture."""
    tools = machine.tools
    from .preprocessing_editor import PREFIX
    from .clarification_flow import bound_reply
    from .preprocess_intent import OTHER, DOMAIN
    if (not original or not getattr(tools,'request_id',None) or original.startswith(PREFIX)
            or bound_reply(original) or OTHER.search(original)):
        return False
    text = original.strip().strip('。！! ')
    prior = previous(tools,TOOL)
    named = hint(text)
    source = prior.get('preview_source','image' if prior.get('preprocess_group') else None)
    focus = {}
    if source:
        entry = tools.service.preprocess_trials.latest(tools,source=source)
        choice = entry and entry.get('selection')
        if choice and choice['group']==prior.get('preprocess_group'):
            with reading(tools) as db:
                if choice['request']==adjacent(db,tools) and monotonic()<choice['expires']:
                    focus = choice
    refs = letters(text)
    if not refs and not REFERENCE.search(text) and '草稿' in text and re.search('直接修改|直接更新|直接把',text):
        return False
    linked = bool(source or prior)
    if not linked and refs and SELECT.search(text) and not named:
        cache = tools.service.preprocess_trials
        # Never infer a domain from a letter shared with live SAM or band work.
        if (any(cache.latest(tools,source=s) for s in ('image','training','table'))
                and not previous(tools,'annotations.sam_preview')
                and not previous(tools,'annotations.band_preview')
                and not previous(tools,'band_trial_select')):
            linked = True
    control = None
    status = STATUS.search(text)
    last = None
    if status or not focus and consent(text):
        # A commit may precede the first SSE step.
        with reading(tools) as db:
            last = db.execute("""SELECT source FROM preprocess_adoption
                WHERE session_id=? AND request_id=?""",(tools.session_id,adjacent(db,tools))).fetchone()
            if status and not last and not source and not named:
                # After a restart a prior preview can only narrow a read, never authorize.
                history = db.execute("""SELECT json_extract(payload_json,'$.result_summary.preview_source')
                    FROM agent_session_event WHERE session_id=? AND kind='step'
                    AND json_extract(payload_json,'$.tool') IN (?,?) AND seq=(
                        SELECT max(seq) FROM agent_session_event WHERE session_id=? AND kind='step')""",
                    (tools.session_id,TOOL,APPLIED,tools.session_id)).fetchone()
                source = history and history[0]
    if not (linked or last or source or status and previous(tools, APPLIED)):
        return False
    if last and (not named or named==last[0]):
        source, control = last[0], 'status'
    elif status and (source or '预处理' in text or named or previous(tools,APPLIED)):
        control = 'status'
    elif linked and CANCEL.fullmatch(text):
        control = 'cancel'
    elif linked and text in SHORT:
        control = 'repeat'
    elif focus and consent(text):
        control = 'confirm'
    elif not focus and consent(text) and not refs and '草稿' in text and not source:
        control = 'repeat'
    elif focus and re.search('先别写|不要写|先不写',text):
        control = 'repeat'
    elif focus and re.search(r'确认的是|后面|还在|保留|改动|差异|变了|写什么|哪些|会改',text) and not (
            SELECT.search(text) or re.search(r'改成|改为|比较|试算|曲线|再比',text)):
        control = 'repeat'
    selection = bool((SELECT.search(text) or consent(text)) and (linked or refs and ('草稿' in text or '预处理' in text)
                     or '试算' in text or '预处理方案' in text))
    if (not control and not selection and not focus.get('needs_name') and not (focus and (
            DOMAIN.search(text) or refs or re.search(r'草稿|方案|改成|换成|再比|确认|同意|参数|命名|叫|取名',text)))):
        return False
    if not control and not refs and not REFERENCE.search(text) and re.search(
            r'^(?:请)?(?:确认训练|开始训练|启动训练|确认寻优|保存配方|执行预处理|确认执行|确认自动标注)',text):
        return False
    if named=='mixed' or selection and (not (named or source) or
            named and source and named!=source and REFERENCE.search(text)):
        control = 'target'
    tools.adoption_turn = True
    tools.adoption_focus = focus
    tools.adoption_control = control
    tools.adoption_source = named or source
    tools.adoption_select = selection
    return True


def consent(text):
    compact = re.sub(r'\s+', '',text)
    match = CONSENT.fullmatch(compact)
    return bool(match and (match['yes'] and ('草稿' in compact or letters(compact)
                or '采用' in compact or '写' in compact or '变更' in compact)
                or '草稿' in compact and re.search('只|仅|请|新建|创建',compact)))


def instructions(request, tools, domain):
    focus = getattr(tools,'adoption_focus',{})
    request.add('recipe.adopt',
        '选定预处理试算（就用B、换A、带入草稿）仅用 preprocess.preview mode=prepare，plan按显示次序，'
        '来源必须一致，独立表新建才传原话输出名 output_name，待命名时回答名称沿用同一方案再 prepare。偏好、询问依据只 inspect。'
        '续改参数用 revise，窗口再大或小一点在唯一 SG 上只试相邻奇数（±2），纠错 correct，不能直接改草稿。用户确认和取消由服务端处理。'
        '无明确来源或方案用 clarify 只问一个问题。不可执行训练、保存或发布。')
    if focus:
        request.fact('recipe.adopt.focus',dict(selected=focus['plan'],source=focus['source'],
                     needs_name=focus.get('needs_name',False)))
    return getattr(tools,'adoption_source',None) or domain


def validate_selection(tools,text,args):
    source = args.get('source','image')
    focus = getattr(tools,'adoption_focus',{})
    named = letters(text)
    name = args.get('output_name')
    if (not getattr(tools,'adoption_turn',False) or source != tools.adoption_source
            or not (tools.adoption_select or focus.get('needs_name') and name)
            or re.search('假如|如果|他说|引用|别写|不要写|先不写|是否|能否|吗|[?？]',text)):
        raise DataError('OPERATION_NOT_AUTHORIZED','请明确要预览哪个来源的预处理方案，未写入。')
    if name:
        supplied = text.strip(' 。！!').strip('“”「」"')
        parts = re.split(r'(?:命名为|取名为?|叫做?|名为|名字用|名称是)', supplied)
        if name != parts[-1].strip(' “'+'”「」"') or len(parts)==1 and not focus.get('needs_name'):
            raise DataError('OPERATION_NOT_AUTHORIZED','请单独给出要使用的输出名。')
    if (len(named)>1 or named and args.get('plan') and args['plan'] not in named
            or name and (name not in text or not name.strip() or re.search(r'[/\\:\r\n]',name))):
        raise DataError('OPERATION_NOT_AUTHORIZED','请按展示顺序明确一个方案和所需的新名称。')
    if re.search('改成|改为|再调|加大|减小|[大小]一?点|换表|换图|另一个|另一张', text):
        raise DataError('OPERATION_NOT_AUTHORIZED','先重新试算修改后的方案，原授权不能沿用。')
    if source=='table':
        from .spectral_snapshot import inventory
        with reading(tools) as db:
            tables,_,_ = inventory(db,tools)
        entry = tools.service.preprocess_trials.latest(tools,source=source)
        phrase = text.removesuffix(name) if name else text
        numbers = [int(i) for i in re.findall(r'第\s*(\d{1,6})\s*张表',phrase)]
        numbers += [i for i,(_,label) in enumerate(tables,1) if label and label in phrase and label not in ('A','B','C')]
        if not entry or any(i!=entry['table_number'] for i in numbers):
            raise DataError('OPERATION_NOT_AUTHORIZED','换表需要重新试算，请明确开发表。')


def live(tools,entry):
    cache = tools.service.preprocess_trials
    require(entry and cache.latest(tools,source=entry['source']) is entry
            and 'outputs' in entry and not entry.get('blocked')
            and not cache.latest(tools,source=entry['source'],correction=True)
            and monotonic()<entry['expires'], '当前组失效或仍有未成功的修改，请修正后重新试算。')


def checked(db,tools,entry,letter,name,ids=None):
    check = checker(tools)
    check()
    live(tools,entry)
    require(entry['proof']==proof(entry) and entry['order']==list(entry['plans'])
            and letter in entry['plans'] and entry.get('operation')
            and displayed(db,tools,entry['trial_request'],entry['group']))
    if entry['source']=='image':
        meta = image.verify(db,tools,tools.annotation_workspace or {},entry,check)
        require(entry['adapter']=='preprocess.image_run' and letter in entry['outputs']
                and entry['common'].any() and entry['outputs'][letter].shape==entry['outputs']['输入'].shape)
        require(preview.validate(tools.base.preview_runner.operators,entry['requested'],meta['bands'])==entry['plans'])
    else:
        meta = spectra.verify(db,tools,entry,check)
        require(meta['adapter']==entry['adapter'] and meta['steps']==entry['baseline'])
        stages = entry['stages'][letter]
        require(len(stages)==len(entry['plans'][letter])+1 and len(stages[-1][0])==entry['stats']['sampled']>0)
        _,actual,_ = spectral_preview.compile_steps(meta,entry['plans'])
        require(actual==entry['effective'])
        if card := meta.get('candidate'):
            prior = entry.get('own_access')
            require(not prior or prior==entry['operation'])
            state = image_preview._state(tools.experiment_dialogue,db,tools.session_id,
                                         inspect=True,querying=True,prior_to_preview=prior)
            details = json.loads(card['split_details_json'])
            require(card['split_binding']==image_preview._binding(state,meta['files'],details),
                    '候选或数据用途已改变，请重新组合预检。')
    require(entry['usage']==usage(db,entry,meta), '试算后的数据用途发生变化，请重新核对。')
    check()
    edit = targets.compare(db,tools,meta,entry,letter,name,ids)
    edit['expiry'] = meta.get('candidate',{}).get('expires_at')
    edit['fingerprint'] = digest([entry['proof'],edit['project'],edit['ids'],edit['guard'],edit['revision'],
                              letter,name,edit['changes'],edit['final'],edit['chain'],edit['notice']])
    # Input file identities are rechecked after acquiring the write lock.
    edit['files'] = {path:stamp for path,(stamp,_) in meta.get('files',{}).items()}
    edit['files'].update(meta.get('pins',{}))
    require(all(inputs.file_snapshot(p,check)==stamp for p,stamp in edit['files'].items()))
    return edit


def propose(tools,entry,letter,name,inspection=None,prior=None):
    live(tools,entry)
    require(letter in entry['plans'],'要采用刚才展示的哪一个预处理方案？')
    source = entry['source']
    choice = dict(source=source,group=entry['group'],plan=letter,name=name,request=tools.request_id,
                  expires=min(entry['expires'],prior['expires'] if prior else monotonic()+600))
    with reading(tools) as db:
        if source=='table' and not name and not tools.clarification_drafts.read_active_in(
                db,projects.current(db),tools.session_id):
            targets.permission(db,tools,source,create=True)
            spectra.verify(db,tools,entry,checker(tools))
            choice['needs_name'] = True
            message = f'已选 {letter}，尚未写入。新建独立 CSV 配置时，输出数据集叫什么？'
        else:
            edit = checked(db,tools,entry,letter,name,prior and prior.get('ids'))
            if prior:
                require(not prior.get('needs_name') and prior['binding']==edit['fingerprint'])
            new = not edit['revision']
            label = ('新建' if new else '更新')+targets.LABEL[source]
            revision = '' if new else f"（当前修订 {edit['revision']}）"
            if source=='table' and new:
                label += '“'+name+'”'
            if not new and not edit['changes']:
                return dict(local_answer=targets.LABEL[source]+'已经是这个设置，修订和确认未变。',
                            preview_source=source,preprocess_group=entry['group'])
            if edit['expiry']:
                choice['expires'] = min(choice['expires'],monotonic()+edit['expiry']-time())
            choice.update(binding=edit['fingerprint'],ids=edit['ids'],new=new,
                          replace=any(b is None or a['op']!=b['op'] for a,b in
                              zip_longest(edit['before'],edit['final']) if a), fields=[k for k,_ in edit['changes']])
            delta = '，'.join(v for _,v in edit['changes']) or '沿用原链'
            if source=='image' and new and edit['version']:
                delta = '从已保存版本派生，'+delta
            chain = targets.summary(edit['final'])
            message = f"{entry['label']} {letter} 拟{label}{revision}。{delta}。"
            if new or prior or inspection or len(edit['final'])>1:
                message += '写入后为 '+chain+'。'
            message += edit['notice']
            if source=='training':
                message += '划分、取谱、模型不变，不转移拟合状态。'
            elif source=='image':
                message += '保留其他参数，不保存正式配方。'
            if choice['replace']:
                message += '这会替换原步骤，尚未写入。确认替换'+targets.LABEL[source]+'的全部步骤吗？'
            else:
                message += '尚未写入。确认'+label.split('“')[0]+('并带入' if new else '')+'吗？'
    if inspection:
        message = inspection['local_answer']+'\n'+message
    require(monotonic()<choice['expires'])
    choice['answer'] = digest(message)
    tools.pending_adoption = choice
    return dict(inspection or {},local_answer=message,preprocess_group=entry['group'],preview_source=source,
                adoption_plan=letter,adoption_ready=not choice.get('needs_name',False))


def prepare(tools,args,inspection=None):
    source = getattr(args,'source','image')
    entry = tools.service.preprocess_trials.latest(tools,source=source)
    focus = getattr(tools,'adoption_focus',{})
    if inspection and (source!=focus['source'] or args.plan and args.plan!=focus['plan']):
        return inspection
    live(tools,entry)
    require(tools.preview_focus.get(source)==entry['group'])
    text = tools.annotation_original
    refs = letters(text)
    if inspection and refs - {focus['plan']}:
        return inspection
    letter = next(iter(refs)) if len(refs)==1 else focus.get('plan') if focus.get('source')==source else None
    if not letter and len(entry['order'])==1:
        letter = entry['order'][0]
    require(letter and (not args.plan or args.plan==letter),'想选刚才展示的哪个方案？')
    if inspection:
        return propose(tools,entry,letter,focus['name'],inspection,focus)
    name = getattr(args,'output_name',None)
    if focus.get('needs_name') and name:
        require(focus['group']==entry['group'])
        with reading(tools) as db:
            require(not tools.clarification_drafts.read_active_in(db,projects.current(db),tools.session_id),
                    '命名期间已有活动配置，请重新核对。')
    return propose(tools,entry,letter,name)


def authorization(db,machine,entry,choice,text):
    tools = machine.tools
    live(tools,entry)
    owner = tools.session_id
    require(choice and entry.get('selection') is choice and not choice.get('needs_name')
            and choice['request']==adjacent(db,tools) and choice['group']==entry['group']
            and displayed(db,tools,choice['request'],entry['group'],answer=choice['answer'])
            and monotonic()<choice['expires'],STALE)
    row = db.execute("""SELECT json_extract(e.payload_json,'$.content') FROM agent_session_request r
        JOIN agent_session_event e USING(session_id,request_id)
        WHERE r.session_id=? AND r.request_id=? AND r.boot_id=? AND r.status='running' AND r.input_kind='content'
        AND e.kind='user' AND e.origin='live'""",(owner,tools.request_id,tools.service.boot_id)).fetchone()
    require(row and row[0]==text==tools.annotation_original and consent(text))
    source = choice['source']
    require((not hint(text) or hint(text)==source) and not letters(text)-{choice['plan']},
            '指向的方案或草稿不同，请重新选择。')
    require(bool(re.search('新建|创建',text))==choice['new'],
            '请明确确认新建草稿并带入，已有草稿只能确认更新。')
    require(choice['replace']==('替换' in text),'请明确是否替换原步骤。')
    require('窗口' not in text or choice['fields']==['window'],
            '本次还涉及其他修改。请先只试算窗口，或明确采用全部预处理差异。')
    if not hint(text):
        dialogue = tools.experiment_dialogue
        other = (machine.store.pending_candidates(owner,db) or dialogue and dialogue.confirmations(owner,db)
                 or tools.service.annotation_dialogue.get(owner) and tools.service.annotation_dialogue[owner].peek()
                 or tools.clarification_drafts.read_active_in(db,projects.current(db),owner))
        require(not other,'还有其他待办，请明确要写入哪种草稿。')


def commit(machine,entry,choice,text):
    tools = machine.tools
    sid,request = tools.session_id,tools.request_id
    with connect_database(tools.service.database) as db:
        # Slow metadata, provenance, grid and schema work runs on a read snapshot.
        db.execute('BEGIN')
        version = db.execute('PRAGMA data_version').fetchone()
        authorization(db,machine,entry,choice,text)
        edit = checked(db,tools,entry,choice['plan'],choice['name'],choice['ids'])
        require(edit['fingerprint']==choice['binding'] and (not edit['revision'] or edit['changes']),STALE)
        db.rollback()
        with preview_lock:
            db.execute('BEGIN IMMEDIATE')
            # Same connection, fail closed even on an unrelated concurrent DB commit.
            require(version==db.execute('PRAGMA data_version').fetchone(),STALE)
            authorization(db,machine,entry,choice,text)
            require(not edit['expiry'] or time()<edit['expiry'])
            require(all(inputs.file_snapshot(p)==stamp for p,stamp in edit['files'].items()))
            if edit['source']=='image':
                image.verify_files(edit['image_files'])
            checker(tools)()
            targets.persist(db,tools,edit)
            source,project = edit['source'],edit['project']
            target,revision,chain = targets.current(db,sid,project,source)
            require(target==edit['ids'][0] and revision==edit['revision']+1 and chain==edit['chain'])
            db.execute("""INSERT INTO preprocess_adoption(session_id,request_id,project_id,preview_request,
                trial_request,evidence,source,target,revision,plan,configuration,summary)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(sid,request,project,choice['request'],entry['trial_request'],
                edit['fingerprint'],source,target,revision,choice['plan'],digest(chain),targets.summary(edit['final'])))
            db.commit()


def receipt(db,sid,*,request=None,source=None):
    sql = """SELECT request_id,project_id,source,target,revision,plan,configuration,summary
             FROM preprocess_adoption WHERE session_id=?"""
    params = [sid]
    if request:
        sql += ' AND request_id=?'
        params.append(request)
    if source:
        sql += ' AND source=?'
        params.append(source)
    result = db.execute(sql+' ORDER BY rowid DESC LIMIT 1',params).fetchone()
    if not result:
        return None
    _,project,kind,target,revision,plan,fingerprint,summary = result
    require(project==projects.current(db))
    projects.require(db,'session',sid)
    live_draft = targets.current(db,sid,project,kind)
    message = f'{plan} 已写入{targets.LABEL[kind]}修订 {revision}，{summary}。'
    if not live_draft or live_draft[0]!=target:
        message += '原草稿已不在当前编辑位置。'
    elif live_draft[1]!=revision:
        message += f'后来已修改，当前修订 {live_draft[1]} 为 '+targets.summary(live_draft[2])+'。'
    else:
        require(digest(live_draft[2])==fingerprint,'写入记录与当前内容不一致，请核对原草稿。')
    return message+'本次'+targets.LIMITS[kind],dict(preview_source=kind,revision=revision,adoption_plan=plan)


def recovered(database,sid,request):
    with projects.bind(projects.session_project(database,sid)),connect_database(database) as db:
        db.execute('BEGIN')
        found = receipt(db,sid,request=request)
        if found:
            message,result = found
            return [('step',dict(seq=1,tool=APPLIED,status='ok',operation_receipt=True,
                                 result_summary=dict(result,recovered=True))),
                    ('done',dict(content=message,topic='preprocess_trial',step_count=1,request_status='finished',reply_status='replied'))]


def respond(machine,text):
    """A deterministic control turn in workflow.generate, never a replayable tool call."""
    tools,store = machine.tools,machine.store
    control = tools.adoption_control
    choice = tools.adoption_focus
    source = tools.adoption_source or choice.get('source')
    entry = tools.service.preprocess_trials.latest(tools,source=source)
    row = store.new_round(tools.session_id,text,[],'running')
    tool, result, outcome = TOOL, {}, 'observed'
    try:
        if control=='target':
            message = '要采用影像配方、实验训练还是独立 CSV 配置的试算方案？'
            outcome = 'needs_input'
        elif control=='cancel':
            if entry and choice and entry.get('selection') is choice:
                entry.pop('selection')
                message = '已取消本次采用，草稿未改，原对比仍可在有效期内查看。'
            else:
                message = '没有可取消的预处理采用预览，未修改草稿。'
        elif control=='status':
            with reading(tools) as db:
                found = receipt(db,tools.session_id,source=source)
                if found:
                    message,result = found
                    message = '最近一次成功记录显示，'+message
                    tool = APPLIED
                    result['readback'] = True
                else:
                    message = '没有查到这次预处理采用的写入回执，未重发。'
            if choice and choice['source']==source:
                message = '待采用的方案尚未写入。'+message
        elif not choice:
            message = '尚未写入。请先选定一个有效的预处理试算方案，核对草稿差异。'
        elif control=='repeat' or choice.get('needs_name'):
            require(source==choice['source'],'草稿目标有变化，请重新指定试算方案。')
            result = propose(tools,entry,choice['plan'],choice['name'],prior=choice)
            message = result.pop('local_answer')
        elif choice['replace'] != ('替换' in text) or '窗口' in text and choice['fields'] != ['window']:
            result = propose(tools,entry,choice['plan'],choice['name'],prior=choice)
            message = '确认范围与实际差异不一致。'+result.pop('local_answer')
            tools.pending_adoption['answer'] = digest(message)
        else:
            with tools.service.registry.recycle.coordinator.job():
                commit(machine,entry,choice,text)
            with reading(tools) as db:
                message,result = receipt(db,tools.session_id,request=tools.request_id)
            tool = APPLIED
    except (DataError,ValueError,TypeError,KeyError,IndexError,sqlite3.Error,OSError,RuntimeError) as exc:
        outcome = 'needs_input'
        message = str(exc) if isinstance(exc,preview.Invalid) else '采用依据暂时无法核实，请核对当前草稿与来源。'
        if control=='confirm':
            try:
                with reading(tools) as db:
                    found = receipt(db,tools.session_id,request=tools.request_id)
                if found:
                    message,result = found
                    message += '提交后的同步或回执异常，请核对当前草稿，无需重发。'
                    tool,outcome = APPLIED,'observed'
                else:
                    message += '未写入。'
            except (DataError,ValueError,TypeError,KeyError,sqlite3.Error,OSError,RuntimeError):
                message = '写入结果暂时无法核对，请稍后查询采用结果，不会自动重发。'
    if entry and tool==TOOL and control!='target':
        result.update(preview_source=source,preprocess_group=entry['group'])
    if control=='target':
        result = dict(issue_code='preview_choice')
    step = store.add_step(row,tool,{},'ok',result,0)
    store.save_answer(row['id'],message)
    store.round_status(row['id'],'done')
    yield machine._step_event(step)
    yield 'done',dict(content=message,step_count=1,topic='preprocess_trial',request_status='finished',
                      reply_status='needs_input' if outcome=='needs_input' else 'replied',task_result=outcome)
