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
    # Show every adapter in scope. Adjacent results are context, not a source selection.
    domain = 'image' if tools.work or not tools.experiment_dialogue else None
    if not hasattr(tools, 'preview_focus'):
        tools.preview_focus = {s:entry and entry['group'] for s in ('image','training','table')
                               for entry in [cache.latest(tools, source=s)]}
    tools.preview_domain = domain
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
    # Do not repeat a displayed candidate chain in both trial and adoption facts.
    offered = getattr(tools, 'adoption_groups', {}) if 'preprocess.adoption' in request.names else {}
    tools.spectral_preview_only = bool(
        domain is None and offered and 'image' not in offered and not tools.preview_focus['image']
        and not tools.preview_draft and not (tools.annotation_workspace or {}).get('cube_id')
        and not any(tools.sam_lists['counts'].values()))
    if domain != 'image':
        request.add('recipe.preview.spectra',
            'preprocess.preview 仅试算。实验草稿 source=training（含 CSV 训练），独立项目开发表 source=table，原生 CSV 建模冻结计划 native 只解释限制。'
            '算子能力与参数查 preprocess.operators，adapter 分别 experiments.pipeline、csv.preprocess。仅新方案用 compare，必填 plans，每项 changes=[] 继承完整原链，或只传用户修改，按一基 step 区分同名。'
            '改试算用 revise、plan 和 changes。SG 为 savgol，平滑 derivative=0，delta_nm 自动核实。'
            '表名 table 用原文或明确项目清单编号，裁剪 crop.range，重采样 resample.target 或 grid_nm=[起,止,间隔] 及 method。不要猜补或跳步。candidate=true 只指明确活动训练候选。prefix 仅明确只计算前缀。'
            '续改、纠错 correct、回看 inspect 必须同来源。参数解释 show=parameters，拟合和测试侧追问 fit，分组 details，曲线 curves，指定中间步 view_step，局部查看 nm。'
            '回看仅传 mode=inspect、source、plan，核对差异用 prepare。多对象、步骤或追加位置不清用 clarify，只问一句。')
        focus = domain or adjacent
        if focus and focus != 'image':
            current = cache.latest(tools, source=focus)
            pending = cache.latest(tools, source=focus, correction=True)
            request.fact('recipe.preview.focus', dict(spectral_trial=dict(source=focus, **({} if focus in offered else dict(plans=projected(current))),
                issue_code=prior.get('issue_code'), issue_field=prior.get('issue_field'),
                ambiguous_op=prior.get('ambiguous_op'), last_curves=prior.get('show_curves'),
                correction=projected(pending) if pending and prior.get('preprocess_group')==pending['group'] else {})))
        if tools.spectral_preview_only:
            return
    current = cache.latest(tools, source='image')
    pending = cache.latest(tools, source='image', correction=True)
    if adjacent != 'image':
        prior = {}
    request.add('recipe.preview', '影像试算单独用 preprocess.preview，不读写草稿工具。问算子用 preprocess.operators，显式 adapter=preprocess.image_run。'
        '影像与训练意图不明用 mode=clarify,question=target。只看用户指定的一张，清单不明问 image。'
        'compare 从校正输入 input、已有草稿 draft、明确名称 saved 或已选配方 selected 开始。要求和完整原链比时首项 changes=[]。标注默认 labeled，明确无标签才 unlabeled。'
        'plans 按原文顺序，SG 用 sg_smooth。'
        '每项继承完整链，仅传用户明确的值，缺失值省略，禁止补猜或代改。polyorder 多项式阶，order 求导阶，step 从1起。'
        '续改用 revise、plan 和 changes。'
        '上轮错误用 correct，只传 issue_field 所指方案、步骤和用户补充项。若有 ambiguous_op 则只提交 op 与 step。PCA、MNF、ICA 仅查算子。'
        '回看仅传 mode=inspect、plan，核对差异用 prepare。show 默认 summary，曲线 curves，明细 details，参数 parameters，改动小 closest。局部 nm=[700,850]。'
        '跨领域或不确定字母用 clarify，禁止推断精度、最优或真实信号损失。')
    request.fact('recipe.preview.facts', dict(image_trial=dict(
        current_image=bool((tools.annotation_workspace or {}).get('cube_id')),
        lists=tools.sam_lists['counts'], training=tools.preview_training, image_draft=bool(tools.preview_draft),
        adjacent=bool(prior), **({} if 'image' in offered else dict(plans=projected(current))), issue_field=prior.get('issue_field'),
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
    """Keep real session-scope checks; leave parameter bounds to Pydantic and backend evaluators."""
    mode = arguments['mode']
    if mode == 'clarify':
        return
    source = arguments.get('source', 'image')
    if source != 'image' and (tools.work or not getattr(tools, 'preview_sources', None)):
        raise DataError('OPERATION_NOT_AUTHORIZED', '请在对应项目的全局会话核对来源。')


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
        # A malformed read with no proposal cannot supersede a displayed group.
        if raw.get('mode') == 'compare' and raw.keys() <= {'source', 'mode', 'show', 'plan', 'nm', 'view_step'}:
            continue
        source = raw.get('source') or getattr(tools,'preview_domain',None) or 'image'
        if source in ('training','table','image'):
            if entry := tools.service.preprocess_trials.latest(tools,source=source):
                entry['blocked'] = True


def narrow(offered, tools):
    """Project one adapter's public request model. The registry still validates the full contract."""
    source = getattr(tools, 'preview_domain', None)
    from copy import deepcopy
    from spectrumagent.preprocess.spectral_preview import TRAIN
    from spectrumagent.csv_preprocessing.models import MODELS
    for i, item in enumerate(offered):
        if item['function']['name'] == 'preprocess.adoption':
            groups = tools.adoption_groups
            if groups:
                offered[i] = deepcopy(item)
                props = offered[i]['function']['parameters']['properties']
                props['group']['enum'] = list(groups.values())
                props['source']['enum'] = list(groups)
                props['plan']['enum'] = tools.adoption_plans
                if 'table' not in groups:
                    props.pop('output_name', None)
            continue
        if item['function']['name'] != TOOL:
            continue
        offered[i] = deepcopy(item)
        fn = offered[i]['function']
        image, spectral = fn['parameters']['anyOf']
        if getattr(tools, 'spectral_preview_only', False):
            fn['parameters'] = spectral
            continue
        if not source:
            # Make the common discriminator visible even to providers that
            # cannot infer the top-level properties of a union.
            fn['parameters'].update(type='object', properties={
                'mode': spectral['properties']['mode'],
                'source': dict(type='string', enum=['training','table','native'], description='影像省略'),
                'plan': dict(type='string', enum=['A','B','C']),
            }, required=['mode'])
            fn['description'] += ' 回看已有候选只传 mode=inspect、plan 和原 source，不传 plans 或 group。'
            continue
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
