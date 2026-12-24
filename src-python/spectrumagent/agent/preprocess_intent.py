"""Restrict the turn before intent capture. The main planner chooses all business arguments."""
import re

from spectrumagent.data import DataError
from spectrumagent.operator_catalog import LEGACY_AI, ai_operators, describe
from .band_eligibility import previous
from .sam_snapshot import freeze, reading
from .tools.preprocess_preview import TOOL

CATALOG = 'preprocess.operators'
READS = {TOOL, CATALOG}
IMAGE = re.compile(r'这张|当前图|图片|影像|标注区域|已标注|工作台配方|配方草稿|第\s*\d+\s*张')
DOMAIN = re.compile(r'SG|平滑|导数|SNV|标准化|预处理|光谱曲线|降噪|多项式|归一化|PCA|MSC|L2|中心化|吸光度|连续统|重采样|裁剪|拟合|均值|窗口|ddof|主成分', re.I)
TRIAL = re.compile(r'试算|试试|比较|对比|看看|先看|细节|曲线|改动|损失|能调|参数|哪些|能用|怎么选|能试|起伏|不改|别改|能不能|可以用|能做|能设|范围|用测试集|用过测试|回到|加个')
OTHER = re.compile(r'SAM|轮廓|内缩|阈值|填孔|笔画|自动标注|分割|推理|波段方案|波段试算', re.I)
CAPABILITY = re.compile(r'哪些|可用|能用|怎么调|怎么选|含义|什么意思|解释参数|参数范围|有什么|能调|能设|能不能|可以用|能做')
FOLLOW = re.compile(r'[ABC](?![a-z])|第[一二三123]|窗口|参数|曲线|哪[个种]|最初|原始|细节|差异|起伏|改成|改为|换成|不变|对照|明细|详情|nm|纳米|方案|可调|损失|更好|准确率|^[\d一二三]+[。！! ]*$', re.I)


TRAIN = re.compile(r'训练|分类草稿|回归草稿|实验候选|当前候选|活动候选')
TABLE = re.compile(r'CSV|表格|开发表|光谱表|这[个张份]表|第\s*\d+\s*张表|项目.*表|换表', re.I)
NATIVE = re.compile(r'原生.*建模|建模.*冻结|冻结.*建模', re.I)
ACTION = re.compile(r'试算|试试|比较|对比|曲线|平滑了多少|细节损失|看看效果')


def source_hint(text):
    if NATIVE.search(text):
        return 'native'
    if TRAIN.search(text) and not ((TABLE.search(text) or IMAGE.search(text)) and '训练草稿' not in text
                                   and any(s in text for s in ('不训练','别训练','不要训练'))):
        return 'training'
    if TABLE.search(text):
        return 'table'
    if IMAGE.search(text) or '配方' in text:
        return 'image'


def relevant(text, tools=None):
    from .preprocessing_editor import PREFIX
    if not text or text.startswith(PREFIX):
        return False
    if getattr(tools, 'adoption_turn', False):
        return True
    domain = source_hint(text)
    if OTHER.search(text) and not (domain and DOMAIN.search(text) and ACTION.search(text)):
        return False
    if '预检' in text and not ('试算' in text or '光谱曲线' in text):
        return False
    if domain in ('training', 'table', 'native'):
        if domain=='training' and tools and previous(tools, TOOL).get('preview_source')=='training' and (
                '用了' in text or '拟合' in text or '样本' in text) and not re.search('修改|执行|启动|确认|保存|划分', text):
            return True
        if not ACTION.search(text) and re.search('预检|是否合法|合法性|预览划分|方案预览|修改草稿|更新草稿|开始训练|确认训练|启动训练|寻优|执行|保存|导入', text):
            return False
        if ACTION.search(text) and (DOMAIN.search(text) or '试算' in text or '光谱' in text):
            return True
        if ('回到' in text or '刚才' in text) and '方案' in text:
            return True
        if domain == 'training' and not (DOMAIN.search(text) and (CAPABILITY.search(text) or TRIAL.search(text))):
            return False
    if not ACTION.search(text) and re.search('划分|取谱|寻优|预检|仅检查|是否合法|确认执行|写入草稿|添加到草稿|应用到草稿', text):
        return False
    trial = TRIAL.search(text)
    if (DOMAIN.search(text) or '配方' in text or '算子' in text or IMAGE.search(text)
            and re.search('PCA|MNF|ICA',text,re.I)) and trial:
        if not re.search('试算|试试|比较|对比|曲线|先看|别改',text) and re.search(
                '保存配方|修改配方|更新草稿|新建配方|添加|删除配方|执行预处理',text):
            return False
        if '配方' in text and not DOMAIN.search(text) and '试算' not in text and '算子' not in text:
            return False
        return True
    if IMAGE.search(text) and DOMAIN.search(text) and not re.search('执行|正式|保存配方|写入|创建|按.*配方|用.*配方', text):
        return True
    if tools and getattr(getattr(tools,'service',None),'preprocess_trials',None) and (
            FOLLOW.search(text) or DOMAIN.search(text) or text.endswith(('阶','阶。','当前图片'))
            or re.search('zeros|nan|error|standard|minmax|vector|area|面积|向量|极差|报错',text,re.I)):
        if previous(tools, TOOL) or previous(tools,CATALOG).get('image_preview_catalog') or previous(tools,CATALOG).get('preview_source'):
            return not re.search('正式执行|保存配方|创建配方|修改草稿|运行配方',text)
    return False


def projected(entry):
    """Do not expose arbitrary recipe parameters, such as a reference spectrum."""
    if not entry:
        return {}
    if entry.get('source') != 'image':
        return {k:[dict(op=s['op'], **{name:v for name,v in s['params'].items()
                    if name in ('window','polyorder','derivative','ddof','n_components','delta_nm','epsilon')
                    and type(v) in (int,float)}) for s in chain] for k,chain in entry['plans'].items()}
    return {letter:[dict(op=step['op'], **{k:v for k,v in step['params'].items()
                    if k in ('window','polyorder','order','mode','zero_std','method')
                    and (type(v) is int or isinstance(v,str) and v in CHOICE_WORDS)})
                    for step in steps if step['op'] in LEGACY_AI] for letter,steps in entry['plans'].items()}


def instructions(request, tools, facts):
    if not hasattr(tools,'sam_lists'):
        tools.sam_lists = freeze(tools)
    cache = tools.service.preprocess_trials
    prior = previous(tools,TOOL)
    adjacent = prior.get('preview_source', 'image' if prior.get('preprocess_group') else None)
    prior_catalog = previous(tools,CATALOG)
    domain = source_hint(tools.annotation_original or '') or adjacent or prior_catalog.get('preview_source')
    from .preprocess_adoption import instructions as adoption_instructions
    domain = adoption_instructions(request, tools, domain)
    if not hasattr(tools, 'preview_focus'):
        tools.preview_focus = {s:entry and entry['group'] for s in ('image','training','table')
                               for entry in [cache.latest(tools, source=s)]}
    tools.preview_domain = domain
    current = cache.latest(tools, source=domain or 'image')
    pending = cache.latest(tools, source=domain or 'image', correction=True)
    if domain != 'image' and not tools.work and tools.experiment_dialogue and not hasattr(tools, 'preview_sources'):
        from .spectral_snapshot import freeze as freeze_sources
        with reading(tools) as db:
            tools.preview_sources = freeze_sources(db, tools)
    with reading(tools) as db:
        draft = db.execute("""SELECT d.draft_id,d.revision FROM recipe_current_draft c
            JOIN recipe_draft d USING(draft_id,owner_session_id) WHERE c.owner_session_id=?""",
            (tools.session_id,)).fetchone()
        if not hasattr(tools, 'preview_draft'):
            tools.preview_draft = draft
    tools.preview_training = bool(facts.workflow.training and facts.workflow.training.active)
    sources = getattr(tools, 'preview_sources', {})
    request.fact('recipe.preview.sources', dict(preview=dict(
        adjacent=adjacent, last_catalog=prior_catalog.get('preview_source'),
        groups=[s for s,v in tools.preview_focus.items() if v], training=tools.preview_training,
        training_ops=sources.get('chain'), csv_training=sources.get('csv'), tables=sources.get('count',0),
        candidate=bool(sources.get('candidate')), last_view_step=prior.get('view_step'))))
    if domain != 'image':
        request.add('recipe.preview.spectra',
            'preprocess.preview 仅试算。实验草稿 source=training（含 CSV 训练），独立项目开发表 source=table，原生 CSV 建模冻结计划 native 只解释限制。'
            '算子能力与参数查 preprocess.operators，adapter 分别 experiments.pipeline、csv.preprocess。仅试算用 compare，plans 每项 changes=[] 继承完整原链，或只传用户修改，按一基 step 区分同名。'
            '例如训练第二个改 13 用 source=training mode=revise plan=B changes=[{"op":"savgol","window":13}]。SG 为 savgol，平滑 derivative=0，delta_nm 自动核实。'
            '表名 table 用原文或明确项目清单编号，裁剪 crop.range，重采样 resample.target 或 grid_nm=[起,止,间隔] 及 method。不要猜补或跳步。candidate=true 只指明确活动训练候选。prefix 仅明确只计算前缀。'
            '续改、纠错 correct、回看 inspect 必须同来源。参数解释 show=parameters，拟合和测试侧追问 fit，分组 details，曲线 curves，指定中间步 view_step，局部查看 nm。'
            '偏好只 inspect，选定采用用 prepare。多对象、步骤或追加位置不清用 clarify，只问一句。')
        if domain:
            request.fact('recipe.preview.focus', dict(spectral_trial=dict(source=domain, plans=projected(current),
                issue_code=prior.get('issue_code'), issue_field=prior.get('issue_field'),
                ambiguous_op=prior.get('ambiguous_op'), last_curves=prior.get('show_curves'),
                correction=projected(pending) if pending and prior.get('preprocess_group')==pending['group'] else {})))
            return
    request.add('recipe.preview', '影像试算单独用 preprocess.preview，不读写草稿工具。问算子用 preprocess.operators，显式 adapter=preprocess.image_run。'
        '影像与训练意图不明用 mode=clarify,question=target。只看用户指定的一张，清单不明问 image。'
        'compare 从校正输入 input、已有草稿 draft、明确名称 saved 或已选配方 selected 开始。要求和完整原链比时首项 changes=[]。标注默认 labeled，明确无标签才 unlabeled。'
        '按原文顺序给 plans，例如二阶多项式 SG 9、11 为 [{"changes":[{"op":"sg_smooth","window":9,"polyorder":2}]},{"changes":[{"op":"sg_smooth","window":11,"polyorder":2}]}]。'
        '每项继承完整链，仅传用户明确的值，缺失值省略，禁止补猜或代改。polyorder 多项式阶，order 求导阶，step 从1起。'
        '改第二个窗口只传 {"mode":"revise","plan":"B","changes":[{"op":"sg_smooth","window":13}]}。'
        '上轮错误用 correct，只传 issue_field 所指方案、步骤和用户补充项。若有 ambiguous_op 则只提交 op 与 step。PCA、MNF、ICA 仅查算子。'
        '回看、偏好只 inspect，选定采用用 prepare。show 默认 summary，曲线 curves，明细 details，参数 parameters，改动小 closest。局部 nm=[700,850]。'
        '跨领域或不确定字母用 clarify，禁止推断精度、最优或真实信号损失。')
    request.fact('recipe.preview.facts', dict(image_trial=dict(
        current_image=bool((tools.annotation_workspace or {}).get('cube_id')),
        lists=tools.sam_lists['counts'], training=tools.preview_training, image_draft=bool(tools.preview_draft),
        adjacent=bool(prior), plans=projected(current), issue_field=prior.get('issue_field'),
        issue_code=prior.get('issue_code'), last_curves=bool(prior.get('show_curves')),
        correction=projected(pending) if pending and prior.get('preprocess_group')==pending['group'] else {},
        ambiguous_op=prior.get('ambiguous_op'),
        other_trials=bool(tools.service.sam_trials.latest(tools) or tools.service.band_trials.context(tools)[0]
                          or tools.sam_lists['training']))))


CHOICE_WORDS = {
    'mirror':'镜像', 'interp':'插值', 'nearest':'最近', 'constant':'常数', 'wrap':'周期',
    'standard':'标准分数|均值方差|z.score', 'minmax':'极差|最大最小|最小最大|0到1',
    'area':'面积', 'vector':'向量|模长', 'zeros':'设零|置零|填零|填0|置0|设为0',
    'linear':'线性', 'spline':'样条', 'convex_hull':'凸包', 'endpoints':'端点',
    'nan':'缺失|非数', 'error':'报错|抛错',
}


def validate(text, arguments, tools):
    def reject(message):
        raise DataError('OPERATION_NOT_AUTHORIZED',message)
    mode = arguments['mode']
    if mode == 'clarify':
        return
    if mode in ('compare','revise','correct') and (CAPABILITY.search(text) and not re.search(r'比较|对比|试算一下|试试|改成|换成', text)
            or re.search(r'不要试算|别试算|不试算|不计算|仅查询|仅回看|只看曲线|就用\s*[ABC]', text, re.I)):
        reject('查询和回看不会启动新计算。可询问算子参数或查看上轮曲线。')
    source = arguments.get('source', 'image')
    if mode == 'prepare':
        from .preprocess_adoption import validate_selection
        validate_selection(tools,text,arguments)
        return
    named_source = source_hint(text)
    prior = previous(tools, TOOL)
    last = prior.get('preview_source','image' if prior.get('preprocess_group') else None)
    if named_source and source != named_source:
        reject('要用当前图片、实验训练侧还是项目开发表？')
    catalog_source = previous(tools,CATALOG).get('preview_source')
    if not named_source and (source != (last or catalog_source or 'image')):
        reject('要继续哪个来源的预处理试算？')
    if source != 'image':
        if tools.work or not getattr(tools,'preview_sources',None):
            reject('请在对应项目的全局会话核对来源。')
        if mode in ('compare','revise','correct') and re.search('只查|仅查|只问|就用|先别改|回到|用了.*吗|用测试集.*吗',text) and not ACTION.search(text):
            reject('回看不会改变试算或草稿，请指定要看的结果。')
        if named_source and named_source != last:
            prior = {}
        if mode == 'compare':
            if not last and not named_source and source != 'image':
                reject('本次要实际比较哪份训练草稿或开发表？')
            if not ACTION.search(text) and not ('看看' in text and DOMAIN.search(text)):
                reject('要实际试算还是只看参数？')
            if source == 'training' and bool(arguments.get('candidate')) != ('候选' in text):
                reject('要比较当前训练候选还是正式草稿？')
            if arguments.get('candidate') and any(ref != tools.preview_sources['candidate']
                    for ref in re.findall(r'P[0-9a-f]{12}',text)):
                reject('要比较当前训练候选还是正式草稿？')
            if arguments.get('prefix') and str(arguments['prefix']) not in text and (
                    arguments['prefix'] > 10 or '一二三四五六七八九十'[arguments['prefix']-1] not in text):
                reject('请明确要计算到第几步。')
            if arguments.get('prefix') and not re.search('只算|只看|只比较|前缀|仅算|仅比较|仅看', text):
                reject('是否只计算指定前缀？默认保留后续步骤。')
            if source == 'table':
                choice = arguments.get('table')
                if choice is None and not any(word in text for word in ('唯一','这张表','这个表','当前表')):
                    reject('请给出要用作开发的项目表原名或项目 CSV 清单编号。')
                if isinstance(choice,str) and (not choice or len(choice)>100 or choice not in text or '/' in choice or chr(92) in choice):
                    reject('请指定项目清单中的表名或编号。')
                if type(choice) is int and not re.search(rf'(?:第|表|编号)\s*{choice}(?!\d)', text):
                    reject('请明确项目 CSV 的清单编号。')
                if not re.search('开发|调参|已授权',text) or re.search('封存|测试表|盲测|未授权|不要|不允许|不能用',text):
                    reject('整表试算会将该表用于开发，影响后续盲测。请明确哪张表可整表用于开发，并说明步骤。')
                tools.preview_repeat = bool(re.search('再次试算|重复处理|继续处理|再次处理', text)
                                            and not re.search('不|别|禁止|避免|是否',text))
        if mode in ('inspect','revise','correct') and source=='table':
            with reading(tools) as db:
                from .spectral_snapshot import inventory
                tables, _, _ = inventory(db, tools)
            latest = tools.service.preprocess_trials.latest(tools, source='table', correction=mode=='correct')
            mentioned = [i for i,(_,name) in enumerate(tables,1) if name and name in text]
            numbers = [int(v) for pair in re.findall(r'(?:第\s*(\d+)\s*张表|(?:表|编号)\s*(\d+))', text)
                       for v in pair if v]
            if '换表' in text or any(not latest or n != latest['table_number'] for n in mentioned + numbers):
                reject('换表需要单独比较，请说明新开发表和完整步骤。')
        if mode in ('inspect','revise') and not named_source and not prior.get('preprocess_group') and source != catalog_source:
            reject('想继续哪个来源的方案？')
    if mode == 'compare' and not (DOMAIN.search(text) or '配方' in text or IMAGE.search(text) or named_source and '试算' in text):
        reject('请明确要试算的影像、范围和预处理步骤。')
    if mode != 'compare' and source == 'image' and not (prior or previous(tools,CATALOG).get('image_preview_catalog')
                                  or DOMAIN.search(text)):
        reject('请明确指的是影像预处理、SAM、波段还是训练方案。')
    if mode == 'compare' and source == 'image':
        if re.search(r'PCA|MNF|ICA', text, re.I):
            reject('PCA、MNF、ICA 暂不可抽样试算，不能跳过这些步骤评价全链。')
        if tools.preview_training and not IMAGE.search(text) and '配方' not in text and not previous(tools, TOOL):
            reject('想比较当前图片的处理效果，还是训练样本的预处理？')
        if '草稿' in text and not re.search('不改|别改|不要改|不写|不动',text) and arguments.get('baseline') != 'draft':
            reject('是否以当前影像配方草稿为起点？')
        if arguments.get('recipe') and arguments['recipe'] not in text:
            reject('请给出已保存配方的准确名称或代码。')
        if ('已选' in text and '配方' in text) != (arguments.get('baseline') == 'selected'):
            reject('是否从项目已选的唯一配方开始试算？')
        if arguments.get('baseline') == 'draft' and '草稿' not in text:
            reject('要从当前影像配方草稿还是校正后输入开始？')
        if arguments.get('region') == 'unlabeled' and not re.search('无标签|无标注|未标注',text):
            reject('请明确是否使用无标签有效区域。')
        image = arguments.get('image')
        if image and not re.search(rf'(?:第\s*{image}\s*张|(?:清单|图片|图号)\s*{image}(?!\d))',text):
            reject('请说明清单和图片编号。')
        if image and tools.sam_lists['counts'].get('intake') and not re.search('会话|导入|项目',text):
            reject('要使用会话清单还是导入清单？')
        if image and (('导入' in text) != (arguments['scope']=='intake')):
            reject('指定清单与图片来源不一致，请明确会话或导入清单。')
        if not image and re.search(r'第\s*\d+\s*张',text):
            reject('请明确是会话还是导入清单中的图片。')
    if mode in ('revise','correct','inspect'):
        if prior.get('issue_code') not in (None,'preview_choice') and prior.get('issue_field')!='nm' and mode != 'correct' and not re.search('上次成功|上次有效|之前成功|原方案',text):
            reject('上轮没有发布新结果。请补充缺项，或明确要回看上次成功的方案。')
        if mode == 'correct' and not prior.get('issue_field','').startswith(arguments['plan']+'.'):
            reject('请针对上轮提示的方案和步骤补充参数。')
        if mode == 'correct':
            tools.preview_shared = prior.get('issue_code') == 'required' and bool(
                re.search('都用|都是|统一|全部|均用|一样|相同',text))
            target = prior['issue_field'].split('.')
            if len(target)==3:
                correction = tools.service.preprocess_trials.latest(tools,source=source,correction=True)
                if not correction or correction['group']!=prior.get('preprocess_group'):
                    reject('待补参数已失效，请重新提出比较。')
                args_plan = arguments['plan']
                step = correction['plans'][args_plan][int(target[1])-1]
                if not any(edit['op']==step['op'] and edit.get('step',int(target[1]))==int(target[1])
                           for edit in arguments['changes']):
                    reject(f'请核对 {args_plan} 第{target[1]}步的参数。')
        named = re.findall(r'(?<![a-zA-Z])[ABC](?![a-zA-Z])',text.upper())
        if not prior.get('ambiguous_op'):
            named += ['ABC'['一二三123'.index(x)%3] for x in re.findall(r'第\s*([一二三123])\s*(?:个|种|项|组)',text)]
        if len(set(named)) > 1 and mode != 'inspect':
            reject('一次只续改一个方案，请指定字母。')
        if len(set(named)) == 1 and named[0] != arguments.get('plan') and (
                mode != 'inspect' or arguments.get('plan') or '就用' in text):
            reject('所指方案与展示顺序不一致，请明确 A、B 或 C。')
        if mode == 'revise' and not named and arguments.get('plan') != getattr(tools, 'adoption_focus', {}).get('plan'):
            latest = tools.service.preprocess_trials.latest(tools,source=source)
            if latest and len(latest['plans']) > 1:
                reject('想改预处理的哪个方案？')
        if mode == 'revise':
            latest = tools.service.preprocess_trials.latest(tools,source=source)
            if latest:
                existing = {step['op'] for step in latest['plans'].get(arguments['plan'], [])}
                for edit in arguments['changes']:
                    if source != 'image' and (edit['op'] not in existing or edit.get('append')) and existing and not re.search('末尾|最后|追加|后面|链尾|接着',text):
                        reject('新步骤要追加到链尾吗？')
                    if (edit['op'] not in existing or edit.get('append')) and not DOMAIN.search(text):
                        reject('续改默认保留原算子。要新增哪一步？')
    if arguments.get('nm') and not all(re.search(rf'(?<![\d.]){re.escape(f"{v:g}")}(?![\d.])',text)
                                        for v in arguments['nm']):
        reject('请明确要查看的波长上下限，单位 nm。')
    if mode != 'inspect':
        evidence = re.sub(r'第\s*[一二三四五六七八九十\d]+\s*[张个种项组步]|\d+(?:\.\d+)?\s*(?:nm|纳米)', '', text, flags=re.I)
        numbers = {int(n) for n in re.findall(r'(?<![\d.])-?\d+(?![\d.])',evidence) if len(n)<10}
        digits = '零一二三四五六七八九'
        for token in re.findall('[零一二三四五六七八九十]+',evidence):
            left, tens, right = token.partition('十')
            if len(left)<=1 and len(right)<=1 and '十' not in right:
                numbers.add((digits.index(left or '一')*10 + digits.index(right)) if tens else digits.index(left))
        real = {float(n) for n in re.findall(r'(?<![\d.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?',text)}
        relative = re.search(r'窗口(?:再|调|稍微|稍|加|减)*([大小])一?点',text)
        if mode=='revise' and relative and not re.search('别|不|禁止|如果|假设',text):
            chain = latest and latest['plans'].get(arguments['plan'],[])
            windows = [s for s in chain or [] if 'window' in s['params']]
            edit = arguments['changes'][0]
            if (len(windows)!=1 or len(arguments['changes'])!=1 or set(edit)!={'op','window'}
                    or edit['op']!=windows[0]['op'] or edit['window']!=windows[0]['params']['window']
                        + (2 if relative[1]=='大' else -2)):
                reject('请明确要改的步骤和窗口值，默认只试算相邻奇数窗口。')
            numbers.add(edit['window'])
        for plan in arguments.get('plans', [arguments]):
            for edit in plan['changes']:
                if edit.get('step') and not prior.get('issue_field','').startswith(
                        f"{arguments.get('plan')}.{edit['step']}."):
                    n = edit['step']
                    if not re.search(rf'(?<!\d){n}(?!\d)',text) and (n>=len(digits) or digits[n] not in text):
                        reject('同名步骤需要明确位置，请说明要改第几步。')
                if 'order' in edit and edit.get('polyorder') == edit['order'] and not re.search(
                        '多项式|拟合阶|polyorder|都用|均为', text, re.I):
                    reject('求导阶数和多项式阶数是两个参数，请明确多项式阶数。')
                if source != 'image' and edit.get('derivative',0) and edit.get('derivative') == edit.get('polyorder') and not re.search('多项式|拟合阶|polyorder|都用|均为',text,re.I):
                    reject('请区分多项式阶数和求导阶数。')
                for key in ('method','mode','zero_std'):
                    value = edit.get(key)
                    if value and not re.search(rf'\b{value}\b|{CHOICE_WORDS[value]}', evidence, re.I | re.ASCII):
                        reject('请明确指定方法、边界或零分母规则。未改动的参数会自动沿用。')
                for key in ('range','target','grid_nm','delta_nm','epsilon'):
                    if key in edit and not all(v in real for v in (edit[key] if isinstance(edit[key],list) else [edit[key]])):
                        reject('波长、间距与精度参数须有明确依据。')
                if 'clip' in edit and '截断' not in text and 'clip' not in text:
                    reject('请明确吸光度是否截断。')
                for key in ('window','order','polyorder','derivative','ddof','n_components'):
                    if key == 'derivative' and edit.get(key) == 0 and '平滑' in text:
                        continue
                    if key in edit and edit[key] not in numbers:
                        reject('数值参数须有明确依据，请保留原值或补充缺项。')


def block_rejected(tools,calls):
    """A schema-rejected revision must not leave an older B available for adoption."""
    import json
    for call in calls:
        if call.name != TOOL:
            continue
        try:
            raw = json.loads(call.arguments_json)
        except ValueError:
            continue
        if not isinstance(raw,dict) or raw.get('mode') not in ('compare','revise','correct'):
            continue
        source = raw.get('source') or getattr(tools,'preview_domain',None) or 'image'
        if source in ('training','table','image'):
            if entry := tools.service.preprocess_trials.latest(tools,source=source):
                entry['blocked'] = True


def narrow(offered, tools):
    """Project one adapter's public request model. The registry still validates the full contract."""
    source = getattr(tools, 'preview_domain', None)
    if not source:
        return
    from copy import deepcopy
    from spectrumagent.preprocess.spectral_preview import TRAIN
    from spectrumagent.csv_preprocessing.models import MODELS
    for i, item in enumerate(offered):
        if item['function']['name'] != TOOL:
            continue
        offered[i] = deepcopy(item)
        fn = offered[i]['function']
        image, spectral = fn['parameters']['anyOf']
        if source == 'image':
            fn['parameters'] = image
            continue
        fn['parameters'] = spectral
        props = spectral['properties']
        props['source'] = {'type':'string', 'enum':[source]}
        if source != 'table':
            props.pop('table')
            props.pop('output_name')
        if source != 'training':
            props.pop('candidate')
            props.pop('prefix')
        available = TRAIN if source == 'training' else MODELS
        valid = {'step','append','op'} | {k for model in available.values() for k in model.model_fields}
        if source == 'table':
            valid.add('grid_nm')
        for changes in (props['changes'], props['plans']['items']['properties']['changes']):
            fields = changes['items']['properties']
            fields['op']['enum'] = sorted(available)
            for key in set(fields) - valid:
                del fields[key]


def adapter(text, tools=None):
    source = source_hint(text or '')
    if not source and tools:
        prior = previous(tools, TOOL)
        source = prior.get('preview_source') or previous(tools, CATALOG).get('preview_source')
    return {'training':'experiments.pipeline','table':'csv.preprocess','image':'preprocess.image_run'}.get(source)


def catalogue(query, tools=None):
    if query.adapter != 'preprocess.image_run':
        from spectrumagent.preprocess.spectral_preview import TRAIN, FIT
        from spectrumagent.csv_preprocessing.models import MODELS
        from spectrumagent.experiments.conversation import draft_wavelengths
        from spectrumagent.experiments.csv_usage import metadata
        from .spectral_snapshot import inventory
        import numpy as np
        training = query.adapter == 'experiments.pipeline'
        source = 'training' if training else 'table'
        ops = TRAIN if training else MODELS
        op = query.op
        if op and (op not in ops or query.version != 1 or not describe(query.adapter,op)['implemented']):
            answer = ('该算子须用训练侧拟合，不能对独立表全表拟合。可明确指定已有实验训练草稿。'
                      if not training and op in FIT else '该算子不在当前适配器的试算范围。')
        else:
            answer = '训练侧' if training else '独立项目表'
            answer += '可试算 '+(op or '、'.join(ops))+'。'
            if training:
                answer += '中心化、标准化、MSC、PCA 逐方案只在固定训练子集拟合，PCA 分量上限取当前列数、样本数减一和中心化秩的最小值。'
            else:
                answer += '只允许可核实的开发表逐谱处理。裁剪为闭区间，重采样须给递增目标和 linear 或 spline，不外推。吸光度需要未缩放反射率。'
            if op in (None,'snv','l2'):
                answer += 'SNV 的 ddof 可为 0 或 1（默认 1），零方差停止。L2 按谱向量长度归一。'
            if op in (None,'savgol'):
                answer += 'SG 窗口为奇数，不超过当前列数及 513，0–2 阶导数不高于多项式阶（最多 32）且多项式阶小于窗口。平滑为零阶，间距取实际等距 nm 轴。'
            if tools and not tools.work and tools.experiment_dialogue:
                try:
                    with reading(tools) as db:
                        tables, record, _ = inventory(db, tools)
                        if training:
                            waves = draft_wavelengths(record['document']) if record and record['active'] else None
                        else:
                            from spectrumagent.csv_preprocessing.engine import physical
                            waves = physical(metadata(tools.experiment_dialogue.data_profiles.csv_store,tables[0][0])[1].axis) if len(tables)==1 else None
                    if waves is None:
                        answer += '尚需确定草稿或唯一输入表及光谱轴。'
                    elif op in (None,'savgol'):
                        gaps = np.diff(waves)
                        if len(gaps) and np.allclose(gaps, gaps[0], rtol=1e-8, atol=1e-10):
                            high = min(513,len(waves))
                            answer += f'当前输入间距 {gaps[0]:g} nm，最大奇数窗口 {high-(high%2==0)}，前序改变轴后需重核。'
                        else:
                            answer += '当前输入轴不等距或不足两列，不能直接做 SG。'
                except (DataError, ValueError, KeyError, OSError):
                    answer += '输入范围尚未核实。'
        return dict(preview_source=source, adapter=query.adapter, local_answer=answer+' 仅查能力，未读取光谱。')
    available = [op for op in LEGACY_AI if op in ai_operators()]
    op = query.op
    notes = []
    if op and (op not in available or query.version != 1):
        info = describe('preprocess.image_run',op,version=query.version)
        notes.append('该算子不在影像抽样试算范围。' + (
            info['semantics']['mathematics'] if info['implemented'] else '此影像版本未登记。'))
    elif not op or op.startswith('sg_'):
        notes.append('SG 平滑与导数需奇数窗口（试算上限 513）和更低的非负多项式阶数（最高 32）。窗口越宽越可能削弱窄峰。'
                     '边界默认 interp，窗口不能超过输入波段数，另有 mirror、constant、nearest、wrap。'
                     '导数另选 1 或 2 阶，按波段序号，训练侧另用 delta_nm。')
    if not op or op in ('snv','standardize') and op in available and query.version == 1:
        notes.append('SNV 逐谱中心化并除以标准差。标准化可逐谱按面积 area、向量长度 vector，或在固定开发样本逐波段拟合 standard、minmax。'
                     '零分母默认 zeros，可选 nan 或 error。')
    return dict(image_preview_catalog=True,adapter='preprocess.image_run',local_answer=''.join(notes)+
                ' 试算需一张获准开发图和已保存区域，支持明确指定无标签图的有效区域，不写入。')
