"""Reviewed training-only model selection and durable Study results."""
from copy import deepcopy
from pathlib import Path
import json
import re
import warnings
from threading import Event, RLock, Thread
from time import monotonic, time
from uuid import UUID, uuid4

import numpy as np
from pydantic import ValidationError
from threadpoolctl import threadpool_limits

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import review_issue, study_exploratory, training_editable, valid_study_candidate
from spectrumagent.projects import worker as project_worker
from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import DiagnosticValueError
from spectrumagent.storage import guard
from spectrumagent.agent.goals import worker_context
from .admission import Submission, TaskClaim
from .confirmation import UNBOUND, command as confirmation_command, matches
from .session_state import candidate_count, record_task, restore_tasks, update_task
from .classifiers import MODEL_NAMES, SVM_MAX_ITER, fit_estimator, make_estimator, responses_for, svm_convergence_warning, svm_not_converged
from .inputs import check_sources, load_input, sha256
from .mat_io import archive_files, archive_groups, archive_labels, load_archive_arrays
from .pipeline import SpectralPipeline
from .sample_evaluation import FIXED_COHORT_SCORING
from .study_confusion import observation_confusion
from .schema import exclusion_summary, segment_edges, segment_steps
from .schema import CNN1DConfig, ExperimentConfig, PLSDAConfig, RandomForestConfig, SVMConfig, StudySpec, grid_hint
from .service import read_json, save_arrays, write_json

CONFIRM = confirmation_command(r'确认(?P<exploratory>探索性)?(?:运行)?\s*(?:寻优|Study)')
ADOPT = re.compile(r'采用(?:(推荐方案|最高分方案)|候选\s*(\d+))(?:\s*新建正式训练)?(?:\s+([0-9a-f-]{36}))?[。！!\s]*')
QUERY = re.compile(r'(?:查看|查询)(?:本次|最近)?(?:(?:Study|寻优)(?:结果|进度|推荐)?|推荐)[。！!\s]*', re.I)
INTENT = re.compile(r'寻优|\bStudy\b|交叉验证|(?:哪种|选|寻找).{0,24}预处理.{0,24}潜变量', re.I)
TERMINAL = {'succeeded','failed','cancelled','interrupted'}
UPPER_BOUND_HINT = '最高分潜变量已触及本次上界，可扩宽潜变量范围继续寻优。'


def requested(text):
    return bool(ADOPT.fullmatch(text) or QUERY.fullmatch(text) or CONFIRM.fullmatch(text) or INTENT.search(text))


FOLDS = re.compile(r"(?:折数\s*[:：为=]?\s*(\d+)|(\d+)\s*折)")
EDIT = re.compile(r'^(?:调整|修改|调|改|整|修)寻优')
EXTRACTION_OPTIONS = re.compile(r'步长|每类(?:的)?(?:(?:抽样|采样)?上限|最多|最大)|(?:抽样|采样)种子|'
                                r'\b(?:sampling_stride|max_per_class|sampling_seed)\b', re.I)


SCORE_SHORTCUT = re.compile(r'调整寻优[，,]\s*按(?:实物|观测)评分[。！!]*')


def check_extraction_request(text):
    for match in EXTRACTION_OPTIONS.finditer(text):
        if (re.match(r'^\s*[：:=]?\s*(?:(?:(?:保持|维持)\s*)?不变|不改(?:动)?|沿用(?:原值|现有设置)?)', text[match.end():])
                or re.search(r'(?:保留|沿用|保持|不改(?:动)?|不修改)\s*(?:当前|原有|原先)?\s*$', text[:match.start()])):
            continue
        raise DiagnosticValueError('study_sampling_inherited', '采样步长、每类上限和抽样种子需要在训练方案中修改，寻优会继承这些设置。'
                         '如指波长网格步长，也请在训练方案中修改。本轮未应用改动。'
                         '修改后可发“调整寻优，折数 2”或重新发起寻优。')


def study_input(record, sampling):
    """Apply a single extraction policy to a private copy, also used when adopting."""
    if not sampling or sampling == 'inherit':
        return record
    from .conversation import apply_draft_patch
    doc = record['document']
    if (doc.get('train') or {}).get('kind') != 'roi_images':
        raise DiagnosticValueError('study_sampling_requires_images', '仅原图与标注区域支持重新取谱，光谱表和矩阵只能沿用输入。')
    if any(m.get('centers_ref') for side in ('train', 'test')
           for m in (doc.get(side) or {}).get('members', [])):
        raise DiagnosticValueError('study_fixed_centers', '已指定中心清单，不能覆盖取谱方式。')
    size = {'pixel': 1, 'block_3x3': 3, 'block_5x5': 5}.get(sampling)
    shared = dict(kind='roi_images', region_method=None if size else sampling,
                  neighborhood=size or 1, non_overlapping=bool(size and size > 1), sampling_stride=1)
    patch = {side: shared.copy() for side in ('train', 'test') if doc.get(side)}
    if not size:
        patch['train'].update(max_per_class=None, sampling_seed=None)
    updated = apply_draft_patch(doc, patch, [], strict=True)
    updated.pop('study_selection', None)
    return dict(record, document=updated)


def sampling_text(spec):
    if getattr(spec, 'csv_group_kind', None):
        from .csv_training import sampling_label
        source = sampling_label(spec.spectrum.model_dump()) if spec.spectrum and spec.spectrum.sampling else ''
        return '沿用项目 CSV 光谱（已冻结快照）' + (' · ' + source if source else '')
    if spec.kind == 'npz':
        return '采样步长沿用已取谱 NPZ · 每类上限不限（沿用输入）'
    if spec.region_method:
        from .schema import region_description
        return region_description(spec.region_method, spec.erosion_radius)
    limit = spec.max_per_class
    if spec.non_overlapping:
        geometry = f'空间邻域：{spec.neighborhood}×{spec.neighborhood}（各标注区域内互不重叠，能取尽取）'
    elif spec.sampling_stride > 1:
        geometry = f'采样步长 {spec.sampling_stride} 像元'
    else:
        geometry = '单像元取谱' if spec.neighborhood == 1 else f'空间邻域：{spec.neighborhood}×{spec.neighborhood}'
    text = f'{geometry} · 每类上限 {limit if limit is not None else "不限"}'
    return text + (f' · 抽样种子 {spec.sampling_seed}' if limit is not None else '')


MODEL_ALIASES = {'lda': 'lda', 'pls-da': 'plsda', 'plsda': 'plsda', 'svm': 'svm', 'rf': 'rf', '随机森林': 'rf',
                 'cnn1d': 'cnn1d', '1d-cnn': 'cnn1d', '1dcnn': 'cnn1d', 'cnn': 'cnn1d', '一维卷积': 'cnn1d'}
PROFILES = {'raw': '原谱', 'sg1': 'SG1', 'sg2': 'SG2', 'absorbance': '吸光度', 'continuum': '连续统'}
NORMALIZATIONS = {'none': '无', 'l2': 'L2', 'snv': 'SNV', 'msc': 'MSC', 'standard_scale': '标准化'}
SVM_RBF_LARGE_SAMPLE_THRESHOLD = 10_000


def svm_rbf_sample_warning(train_spec, *, workspace_selection=None, train_refs=None, class_count=0):
    """Estimate training pixel scale from metadata only and warn when RBF SVM will be slow."""
    data = train_spec.model_dump() if hasattr(train_spec, 'model_dump') else (train_spec or {})
    if data.get('kind') != 'roi_images' or data.get('region_method'):
        return ''
    max_per_class = data.get('max_per_class')
    neighborhood = max(1, int(data.get('neighborhood') or 1))
    stride = max(1, int(data.get('sampling_stride') or 1))
    factor = neighborhood * neighborhood if data.get('non_overlapping') and neighborhood > 1 else stride * stride
    members = data.get('members') or []
    estimated = None
    from_cap_only = False
    if workspace_selection:
        refs = set(train_refs) if train_refs is not None else {m.get('roi_ref') for m in members if m.get('roi_ref')}
        split_by_ref = {m.get('roi_ref'): m.get('region_split') for m in members if m.get('roi_ref')}
        per_class = {}
        for item in workspace_selection:
            ref = item.get('roi_ref')
            if refs and ref not in refs:
                continue
            region_split = split_by_ref.get(ref)
            keep = 1.0 - float(region_split['fraction']) if isinstance(region_split, dict) and region_split.get('fraction') else 1.0
            for name, count in (item.get('counts') or {}).items():
                per_class[name] = per_class.get(name, 0.0) + max(0, int(count)) * keep / factor
        if per_class:
            estimated = sum(min(int(total), int(max_per_class)) if max_per_class is not None else int(total)
                            for total in per_class.values())
    elif max_per_class is not None and class_count >= 2:
        estimated = int(max_per_class) * int(class_count)
        from_cap_only = True
    if estimated is None or estimated <= SVM_RBF_LARGE_SAMPLE_THRESHOLD:
        return ''
    scale_text = f'训练每类上限合计可达 {estimated:,} 条像元' if from_cap_only else f'估算训练像元约 {estimated:,} 条'
    return (f'当前{scale_text}，RBF 核 SVM 在大像元量下训练及后续整图推理均较慢；'
            '建议优先使用线性核、区域均值取谱，或先调小每类上限（如 2000–5000）／增大采样步长。')


def classifier_spec(text, inherited_kinds=None):
    def values(field):
        matches = re.findall(field+r'[^\S\n]*[:：][^\S\n]*([^；;。\n]*)', text, re.I)
        if not matches:
            return None
        items = [item.strip().casefold() for item in re.split(r'[、,，]', matches[-1])]
        if not all(items):
            raise ValueError('请用顿号分隔模型候选参数，用分号分隔不同参数项')
        return list(dict.fromkeys(items))

    spec = {}
    names = values('模型候选')
    if names is not None:
        if any(name not in MODEL_ALIASES for name in names):
            raise DiagnosticValueError('study_model_unsupported', '模型候选可用 PLS-DA、SVM、RF（随机森林）、1D-CNN')
        spec['model_kinds'] = list(dict.fromkeys(MODEL_ALIASES[name] for name in names))
    kinds = spec.get('model_kinds', inherited_kinds or ['plsda'])

    def parse(key, field, convert, valid, message):
        items = values(field)
        if items is None:
            return
        try:
            parsed = list(dict.fromkeys(convert(value) for value in items))
        except (TypeError, ValueError, OverflowError):
            raise ValueError(message) from None
        if not all(valid(value) for value in parsed):
            raise ValueError(message)
        spec[key] = parsed

    if 'svm' in kinds:
        parse('svm_kernels', r'SVM\s*核函数', str, lambda value: value in ('linear','rbf'),
              'SVM 核函数只支持 linear 或 rbf。')
        parse('svm_c', r'SVM\s*C', float, lambda value: np.isfinite(value) and value > 0,
              'SVM C 须为大于 0 的有限数。')
    if 'rf' in kinds:
        parse('rf_n_estimators', r'RF\s*树数', int, lambda value: 1 <= value <= 1000,
              '随机森林树数须为 1–1000 的整数。')
        parse('rf_max_depths', r'RF\s*最大深度', lambda value: None if value == '不限' else int(value),
              lambda value: value is None or value > 0, '随机森林最大深度须为正整数或“不限”。')
    return spec


def classifier_settings(spec, *, current_model=None):
    kinds = list(dict.fromkeys(spec.get('model_kinds', ['plsda'])))
    other_models = []
    from .schema import SVRConfig, RandomForestRegressorConfig
    current=current_model or {}
    if 'lda' in kinds:
        from .schema import ShrinkageLDAConfig
        other_models.append(ShrinkageLDAConfig().model_dump())
    if 'svr' in kinds:
        base=current if current.get('kind')=='svr' else {}
        for kernel in dict.fromkeys(spec.get('svm_kernels',[base['kernel']] if 'kernel' in base else ['linear','rbf'])):
            for cost in dict.fromkeys(spec.get('svm_c',[base['C']] if 'C' in base else [0.1,1.,10.])):
                other_models.append(SVRConfig(kind='svr',kernel=kernel,C=cost,gamma=base.get('gamma','scale'),
                    epsilon=spec.get('svr_epsilon',base.get('epsilon',.1)),
                    max_iter=spec.get('svr_max_iter',base.get('max_iter',20000))).model_dump())
    if 'rfr' in kinds:
        base=current if current.get('kind')=='rfr' else {}
        for trees in dict.fromkeys(spec.get('rf_n_estimators',[base.get('n_estimators',100)])):
            for depth in dict.fromkeys(spec.get('rf_max_depths',[base.get('max_depth')])):
                other_models.append(RandomForestRegressorConfig.model_validate({**base,'kind':'rfr',
                    'n_estimators':trees,'max_depth':depth}).model_dump())
    if 'svm' in kinds:
        kernels = dict.fromkeys(spec.get('svm_kernels', ['linear', 'rbf']))
        costs = dict.fromkeys(spec.get('svm_c', [0.1, 1., 10.]))
        other_models.extend(SVMConfig(kind='svm', kernel=kernel, C=cost).model_dump()
                            for kernel in kernels for cost in costs)
    if 'rf' in kinds:
        trees = dict.fromkeys(spec.get('rf_n_estimators', [100, 200]))
        depths = dict.fromkeys(spec.get('rf_max_depths', [None]))
        other_models.extend(RandomForestConfig(kind='rf', n_estimators=count, max_depth=depth).model_dump()
                            for count in trees for depth in depths)
    if 'cnn1d' in kinds:
        current = current_model or {}
        base = {key: value for key, value in current.items()
                if key in CNN1DConfig.model_fields and value is not None} if current.get('kind') == 'cnn1d' else {}
        epochs = dict.fromkeys(spec.get('cnn_epochs', [20]))
        rates = dict.fromkeys(spec.get('cnn_learning_rates', [1e-3]))
        other_models.extend(CNN1DConfig.model_validate({
            **base, 'kind': 'cnn1d', 'epochs': count, 'learning_rate': rate,
        }).model_dump() for count in epochs for rate in rates)
    return kinds, other_models


def classifier_options(text):
    return classifier_settings(classifier_spec(text))


def model_candidates(config, options):
    # Existing Study plans only stored the PLS component range.
    models = []
    if 'plsr' in options.get('model_kinds',[]):
        from .schema import PLSRConfig
        base=config.model.model_dump() if config.model.kind=='plsr' else dict(scale=False,max_iter=1000)
        models.extend(PLSRConfig.model_validate({**base,'n_components':n}).model_dump() for n in options['components'])
    if 'plsda' in options.get('model_kinds', ['plsda']):
        params = config.model.model_dump() if getattr(config.model, 'kind', 'plsda') == 'plsda' else {}
        base = PLSDAConfig.model_validate({'scale':False,'max_iter':1000,**params,'n_components':1}).model_dump()
        models.extend({**base,'n_components':count} for count in options['components'])
    return models + options.get('other_models', [])


def effective_grid(settings):
    """Read the expanded grid, excluding an optional extra current pipeline."""
    profiles, norms, windows = {}, {}, {}
    for item in settings['preparations']:
        if item['name'] == '当前预处理':
            continue
        steps = {step['op']: step for step in item['steps']}
        if sg := steps.get('savgol'):
            profiles[f"sg{sg['derivative']}"] = None
            windows[sg['window']] = None
        else:
            profiles[next((op for op in ('absorbance', 'continuum') if op in steps), 'raw')] = None
        norms[next((op for op in NORMALIZATIONS if op in steps), 'none')] = None
    return dict(profiles=list(profiles), normalizations=list(norms), sg_windows=list(windows),
                model_kinds=settings['model_kinds'])


def preview_grid(settings, models):
    """Summarise the actual search grid, keeping any extra current pipeline separate."""
    preparations = settings['preparations']
    standard = [p for p in preparations if p['name'] != '当前预处理']
    effective = effective_grid(settings)
    transforms = [f'SG {k[-1]} 阶导' if k in ('sg1', 'sg2') else PROFILES[k] for k in effective['profiles']]
    norms = [NORMALIZATIONS[k] for k in effective['normalizations']]
    windows = list(map(str, effective['sg_windows']))
    degrees = [f'{s["polyorder"]} 阶多项式' for p in standard for s in p['steps'] if s['op'] == 'savgol']
    rows = []
    if standard:
        rows.append(['光谱变换', list(dict.fromkeys(transforms))])
        if windows:
            rows.append(['SG 参数', ['窗口 ' + '、'.join(dict.fromkeys(windows)), *dict.fromkeys(degrees)]])
        rows.append(['归一化', list(dict.fromkeys(norms))])
        if any(step['op']=='center' for item in standard for step in item['steps']):
            rows.append(['统一处理', ['训练折均值中心化']])
    if len(standard) != len(preparations):
        rows.append(['另行比较', ['当前预处理方案']])
    grid = []
    for kind in dict.fromkeys(m['kind'] for m in models):
        group = [m for m in models if m['kind']==kind]
        name = MODEL_NAMES[kind]
        if kind in ('plsda','plsr'):
            counts = [m['n_components'] for m in group]
            grid.append([name, ['潜变量 '+(str(counts[0]) if len(counts)==1 else f'{counts[0]}–{counts[-1]}')]])
        elif kind in ('svm','svr'):
            for kernel in dict.fromkeys(m['kernel'] for m in group):
                costs = [f'C = {m["C"]:g}' for m in group if m['kernel']==kernel]
                grid.append([name + (' 线性核' if kernel=='linear' else ' RBF 核'), costs])
        else:
            grid.append([name, [model_description(m)[0].split(' · ', 1)[1] for m in group]])
    return dict(preparations=rows, models=grid, prepCount=len(preparations), modelCount=len(models),
                folds=settings['folds'], seed=settings['seed'])


def model_description(params):
    kind = params['kind']
    if kind in ('svr','rfr','plsr'):
        key={'svr':'svm','rfr':'rf','plsr':'plsda'}[kind]
        label,complexity=model_description({**params,'kind':key})
        return kind.upper()+' · '+label.split(' · ',1)[1],complexity
    if kind == 'lda':
        return '收缩 LDA · 自动收缩', [0, 0]
    if kind == 'plsda':
        components = params['n_components']
        return f'PLS-DA · LV {components}', [0, components]
    if kind == 'svm':
        kernel, cost = params['kernel'], params['C']
        return f'SVM · {kernel} · C={cost:g}', [1, int(kernel=='rbf'), cost]
    if kind == 'cnn1d':
        epochs, rate = params['epochs'], params['learning_rate']
        return f'1D-CNN · {epochs} 轮 · lr={rate:g}', [3, epochs]
    count, depth = params['n_estimators'], params['max_depth']
    label = f'RF · {count}树'
    if depth is not None:
        label += f' · 深度 {depth}'
    return label, [2, count, int(depth is None), depth or 0]


def legacy_spec(text, inherited_kinds=None):
    """Parse deterministic shortcuts and older offline text into a sparse patch."""
    spec = classifier_spec(text, inherited_kinds)
    matches = FOLDS.findall(text)
    if matches:
        spec['folds'] = int(matches[-1][0] or matches[-1][1])
    for field, pattern in (
        ('seed', r'(?:随机)?种子\s*[:：为=]?\s*(\d+)'),
        ('sample_minimum_valid', r'(?:有效观测阈值|最少有效观测)\s*(?:N\s*)?[:：=为]?\s*(\d+)'),
    ):
        if values := re.findall(pattern, text, re.I):
            spec[field] = int(values[-1])
    if ranges := re.findall(r'潜变量\s*(?:范围)?\s*[:：为=]?\s*(\d+)\s*(?:\.\.|[-–~～到至])\s*(\d+)', text):
        spec['components_min'], spec['components_max'] = map(int, ranges[-1])
    if windows := re.findall(r'SG\s*(?:窗口|窗长)\s*[:：为=]?\s*(\d+(?:\s*[、，,]\s*\d+)*)', text, re.I):
        spec['sg_windows'] = list(map(int, re.findall(r'\d+', windows[-1])))

    for field, pattern, labels in (
        ('profiles', r'(?:预处理候选|光谱候选)\s*[:：]\s*([^；;。\n]+)', PROFILES),
        ('normalizations', r'归一化候选\s*[:：]\s*([^；;。\n]+)', NORMALIZATIONS),
    ):
        if matches := re.findall(pattern, text, re.I):
            lookup = {name.casefold(): key for key, name in labels.items()}
            names = [item.strip().casefold() for item in re.split(r'[、,，/]', matches[-1]) if item.strip()]
            if not names or any(name not in lookup for name in names):
                raise DiagnosticValueError('study_candidates_invalid', '候选取值可用 '+ '、'.join(labels.values()))
            spec[field] = [lookup[name] for name in names]
    if center := re.findall(r'不中心化|(?:启用|使用|加入|做|保留)中心化', text):
        spec['center'] = center[-1] != '不中心化'
    if include := re.findall(r'不?加入当前预处理', text):
        spec['include_current_preprocessing'] = not include[-1].startswith('不')
    groups = re.findall(r'(按原图|按图像|按图片)|(按批次|分组方式\s*[:：]\s*批次)|(按(?:实物|样品)(?!(?:级)?(?:评分|排序|选优)))', text)
    if groups:
        spec['grouping'] = next(key for key, match in zip(('image','batch','sample'), groups[-1]) if match)
    targets = re.findall(r'(?:评价目标|评分目标)\s*[:：=]\s*(sample|pixel)|按(实物|像元|像素|观测)(?:级)?(?:评分|排序|选优)', text, re.I)
    if targets:
        spec['evaluation_target'] = 'sample' if targets[-1][0].lower()=='sample' or targets[-1][1]=='实物' else 'pixel'
    modes = re.findall(r'(?:实物定义|数据关系|声明|模式)\s*[:：=]?\s*(IMAGE|MAPPED|MIXED)|(?<!多)(一图一物)|多图一物|(一图多物)', text, re.I)
    if modes:
        named, image, mixed = modes[-1]
        spec['sample_mode'] = named.upper() if named else 'IMAGE' if image else 'MIXED' if mixed else 'MAPPED'
    return spec


def options(text, waves, current, default_target='pixel'):
    return structured_options(legacy_spec(text), waves, current, default_target)


def structured_options(spec, waves, current, default_target='pixel', *, current_model=None, excluded_ranges_nm=()):
    folds = spec.get('folds', 3)
    if not 2 <= folds <= 10:
        raise DiagnosticValueError('study_fold_range', '折数须为 2 至 10')
    seed = spec.get('seed', 42)
    model_kinds, other_models = classifier_settings(spec, current_model=current_model)
    low = spec.get('components_min', 2)
    high = spec.get('components_max', min(16, len(waves)))
    if (any(k in model_kinds for k in ('plsda','plsr')) and not 1 <= low <= high <= min(64, len(waves))) or not 0 <= seed < 2**32:
        raise DiagnosticValueError('study_component_range', '请指定合法的潜变量范围和 32 位非负随机种子')
    delta = segment_steps(waves, excluded_ranges_nm)
    shortest = int(min(np.diff(segment_edges(waves, excluded_ranges_nm))))
    uniform = len(delta) and np.allclose(delta, delta[0], rtol=1e-8, atol=1e-10)
    if 'sg_windows' in spec:
        windows = list(dict.fromkeys(spec['sg_windows']))
        if any(window < 3 or window > shortest or window % 2 == 0 for window in windows):
            raise DiagnosticValueError('study_sg_windows', f'SG 窗口必须为奇数，至少 3，不能超过最短连续区间的 {shortest} 个波段')
    else:
        windows = [9,15] if shortest >= 15 else [min(9, shortest if shortest % 2 else shortest-1)]
    variants = {'raw': []}
    if shortest >= 3 and uniform:
        for derivative in (1,2):
            variants[f'sg{derivative}'] = [dict(op='savgol', polyorder=2,
                                               derivative=derivative, delta_nm=float(delta[0]))]
    default_profiles = list(variants)
    variants.update({'absorbance': [{'op':'absorbance'}], 'continuum': [{'op':'continuum'}]})
    norms = {'none': [], 'l2': [{'op':'l2'}], 'snv': [{'op':'snv'}], 'msc': [{'op':'msc'}],
             'standard_scale': [{'op':'standard_scale'}]}
    profiles = dict.fromkeys(spec.get('profiles', default_profiles))
    if excluded_ranges_nm and shortest < 3 and profiles.keys() & {'sg1', 'sg2'}:
        raise DiagnosticValueError('study_sg_windows', '屏蔽后最短连续区间不足 3 个波段，无法使用 SG 候选。')
    if profiles.keys() - variants.keys():
        raise DiagnosticValueError('study_candidates_invalid', '候选取值可用 ' + '、'.join(PROFILES[key] for key in variants))
    default_norms = ['none', 'l2', 'snv', 'standard_scale'] if any(k in model_kinds for k in ('svm', 'svr')) else ['none', 'l2', 'snv']
    normalization = dict.fromkeys(spec.get('normalizations', default_norms))
    center = [{'op':'center'}] if spec.get('center', True) else []
    preparations = []
    for key in profiles:
        name, variant = PROFILES[key], variants[key]
        variant_windows = windows if key in ('sg1', 'sg2') else [None]
        for window in variant_windows:
            steps = [dict(step, window=window) if step['op']=='savgol' else step.copy() for step in variant]
            label = f'{name}(W{window})' if window and len(windows)>1 else name
            preparations.extend({'name':label+' / '+NORMALIZATIONS[norm],
                                 'steps':steps+norms[norm]+([] if norm == 'standard_scale' else center)}
                                for norm in normalization)
    if spec.get('include_current_preprocessing'):
        preparations.append({'name':'当前预处理', 'steps':current})
    components = list(range(low,high+1)) if any(k in model_kinds for k in ('plsda','plsr')) else []
    return dict(folds=folds, seed=seed, components=components, preparations=preparations,
                grouping=spec.get('grouping', 'auto'), evaluation_target=spec.get('evaluation_target', default_target),
                model_kinds=model_kinds, other_models=other_models)


def workspace_groups(config, kind):
    saved = config.workspace_evidence
    if not saved:
        return None
    from .workspace_audit import components, identities
    from functools import lru_cache
    rows = {r['roi_ref']: r for r in saved['selection']}
    train = [rows[ref] for ref in saved['sides']['train']]
    goal = 'batch' if kind == 'batch' else saved['audit']['goal']
    groups, edges = components(train, goal)
    by_number = {n: group[0] for group in groups for n in group}
    by_source = {str(Path(m.header_path).resolve()): r for m, r in zip(config.train.members, train, strict=True)}

    @lru_cache(maxsize=16384)
    def group(source, region=None):
        row = by_source[source]
        if kind != 'region':
            return str(by_number[row['number']])
        # Unknown ROIs retain the existing exploratory region fold policy.
        # Never split a known object, or duplicate imagery, between folds.
        if len(edges.get(('source', row.get('source_hash') or row['cube_id']), [])) > 1:
            return 'group:' + str(by_number[row['number']])
        obj = identities(row, {region})['object_id']
        if obj:
            return 'group:' + str(by_number[row['number']])
        return f"region:{row['number']}:{region}"
    return group


def group_kind(config, settings):
    spec = config.train
    definition = config.sample_evaluation
    if spec.kind == 'roi_images' and any(m.region_split for m in spec.members):
        if (settings.get('evaluation_target') == 'sample' or settings['grouping'] != 'auto'
                or definition and definition.mode != 'MIXED'):
            raise DiagnosticValueError('study_grouping_invalid', '图内留出仅支持按训练区域分折的探索性观测评分，请使用自动分组。')
        return 'region'
    if config.workspace_evidence:
        report = config.workspace_evidence['audit']
        if settings.get('evaluation_target') == 'sample' and (not definition or definition.mode != 'MAPPED'):
            raise DiagnosticValueError('study_grouping_invalid', '实物投票需完整的一图一物映射，多实物图请按观测评分。')
        if report['goal'] == 'batch' or settings['grouping'] == 'batch':
            if report['counts']['train']['no_batch']:
                raise DiagnosticValueError('study_grouping_invalid', '请先补齐训练侧批次编号。')
            return 'batch'
        if report['counts']['train']['unknown']:
            if settings['grouping'] == 'sample':
                raise DiagnosticValueError('study_grouping_invalid', '实物编号不完整，请补录或使用自动探索分组。')
            if (settings['grouping'] == 'auto' and settings.get('evaluation_target') != 'sample'
                    and spec.kind == 'roi_images' and config.classes):
                by_image = roi_group_support(config, None, 'image')
                if by_image and min(by_image.values()) < 2:
                    if all(m.roi_path.lower().endswith('.npz') for m in spec.members):
                        def has_regions(member):
                            with np.load(member.roi_path, allow_pickle=False) as archive:
                                return 'annotation_regions' in archive
                        if all(has_regions(m) for m in spec.members):
                            return 'region'
            return 'image'
        return 'sample'
    if settings.get('evaluation_target') == 'sample':
        if spec.kind == 'managed_v1':
            from .evaluation_definition import definition_for
            definition_for(config, training_only=True)
        elif spec.kind!='roi_images':
            raise DiagnosticValueError('study_grouping_invalid', 'NPZ不能启用实物排序；groups字段语义不明')
        if not definition or definition.mode=='MIXED': raise DiagnosticValueError('study_grouping_invalid', '实物排序需要明确IMAGE（一图一物）或MAPPED（完整sample_id表）；MIXED不适用')
        kind='image' if definition.mode=='IMAGE' else 'sample'
        if settings['grouping'] not in ('auto',kind): raise DiagnosticValueError('study_grouping_invalid', '实物排序的划分须沿用已声明的实物定义，不能改用批次或另一套分组')
        return kind
    if definition and definition.mode!='MIXED' and settings['grouping']=='auto':
        return 'image' if definition.mode=='IMAGE' else 'sample'
    if spec.kind == 'managed_v1':
        if settings['grouping'] != 'auto':
            raise DiagnosticValueError('study_grouping_invalid', '受管样本沿用已核验的训练分组，请使用自动分组。')
        return 'exploratory' if spec.csv_group_kind == 'row' else 'npz_group'
    if spec.kind == 'npz':
        return 'npz_group' if spec.groups_key else 'exploratory'
    manifest = config.split_manifest
    kind = (manifest.group_by if manifest else 'sample') if settings['grouping']=='auto' else settings['grouping']
    unknown = any(not m.sample_id or m.sample_id == m.header_path for m in spec.members)
    if kind == 'sample' and unknown and not (manifest and manifest.one_image_one_sample):
        if settings['grouping']=='sample':
            raise DiagnosticValueError('study_grouping_invalid', '缺少真实实物编号。请补充编号，或明确按原图分组作探索性寻优。')
        return 'batch' if all(m.batch for m in spec.members) else 'image'
    return kind


def image_group(source, sample_id):
    # Keep repeated known objects together even when some other images lack IDs.
    return 'sample:'+sample_id if sample_id and sample_id != source else 'image:'+source


def roi_group_support(config, rows, kind):
    if config.train.kind != 'roi_images':
        return None
    support = {name:set() for name in config.classes.values()}
    batch_by_sample = {}
    complete_labels = True
    workspace = workspace_groups(config, kind)
    physical=None
    if not workspace and config.sample_evaluation and config.sample_evaluation.mode!='MIXED' and kind in ('sample','image'):
        from .study_metrics import physical_ids
        physical=physical_ids(config,[{'source':member.header_path} for member in config.train.members])
    for index, member in enumerate(config.train.members):
        if kind == 'region':
            with np.load(member.roi_path, allow_pickle=False) as archive:
                regions = archive['annotation_regions']
                held = member.region_split.test_ids if member.region_split else ()
                mask = (regions > 0) & ~np.isin(regions, held)
                labels = archive['label_map']
                for label in np.unique(labels[mask]):
                    ids = np.unique(regions[mask & (labels == label)])
                    support[config.classes[int(label)]].update(
                        workspace(str(Path(member.header_path).resolve()), int(r)) if workspace else (index, int(r))
                        for r in ids)
            continue
        if workspace:
            group = workspace(str(Path(member.header_path).resolve()))
        elif physical is not None:
            group=physical[index]
        elif kind == 'batch':
            group = member.batch
            if not group:
                raise DiagnosticValueError('study_grouping_invalid', '缺少批次编号，请补充批次或更改分组方式。')
            if (member.sample_id and member.sample_id != member.header_path and
                    batch_by_sample.setdefault(member.sample_id,group) != group):
                raise DiagnosticValueError('study_grouping_invalid', '同一实物跨批次，请改为按实物分组。')
        elif kind == 'image':
            group = image_group(member.header_path, member.sample_id)
        else:
            group = member.sample_id
        if rows:
            labels = rows[index]['labels']
        elif member.roi_path.lower().endswith('.json'):
            annotation = json.loads(Path(member.roi_path).read_text('utf-8-sig'))
            labels = {region['label'] for region in annotation['shapes']}
        elif member.roi_path.lower().endswith('.npz'):
            with np.load(member.roi_path, allow_pickle=False) as archive:
                labels = {config.classes[int(value)] for value in np.unique(archive['label_map'][archive['region_map'] > 0])}
        else:
            complete_labels = False
            continue
        for label in labels:
            if label in support:
                support[label].add(group)
    return {label:len(groups) for label, groups in support.items()} if complete_labels else None



def study_group_support(config, rows, kind, *, local=None, sample=False):
    if not config.classes:return None
    if kind != 'npz_group' and config.train.kind != 'managed_v1':
        return roi_group_support(config,rows,kind)
    spec = config.train
    support = {label:set() for label in config.classes}
    if spec.kind == 'managed_v1':
        data = load_input(spec, config.wavelengths_nm, config.classes, local=local, **config.mask_options)
        if sample:
            from .study_metrics import SampleScorer
            scorer = SampleScorer(config,data)
            support = scorer.support(components=dict(zip(scorer.groups, (r['group_id'] for r in data.origins))))
            return {config.classes[int(k)]:v for k,v in support.items()}
        if kind == 'exploratory':
            return None
        for label, row in zip(data.y, data.origins):
            support[label].add(row['group_id'])
        return {config.classes[k]:len(v) for k,v in support.items()}
    # Use only label and group metadata. Spectral arrays remain unopened.
    for path in (file for source in spec.paths for file in archive_files(source)):
        archive = load_archive_arrays(path, [spec.labels_key, spec.groups_key])
        labels = archive_labels(archive[spec.labels_key], config.classes)
        groups = archive_groups(archive[spec.groups_key], len(labels))
        for label in support:
            support[label].update(np.unique(groups[labels==label]))
    return {config.classes[label]:len(values) for label,values in support.items()}

def check_group_support(support, folds):
    if support and (limit := min(support.values())) < folds:
        limited = '、'.join(f'{label} {count} 组' for label, count in support.items() if count<folds)
        suggestion = f'请将折数改为 {limit}（可发送“调整寻优，折数 {limit}”）或补充训练组。' if limit>=2 else '至少需要每类两个训练组，请补充数据。'
        raise DiagnosticValueError('study_insufficient_groups', f'拟用 {folds} 折，训练标注可用分组不足（{limited}）。'+suggestion)


def managed_components(data, physical):
    groups = np.asarray([row['group_id'] for row in data.origins])
    seen = {}
    if any(not g or seen.setdefault(s, g) != g for s,g in zip(physical,groups)):
        raise DiagnosticValueError('study_grouping_invalid', '受管不可拆分组与实物定义冲突')
    return groups


def make_folds(data, kind, opts, config):
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold

    groups = None
    physical = config.sample_evaluation and config.sample_evaluation.mode!='MIXED' and kind in ('sample','image')
    workspace = workspace_groups(config, kind)
    if workspace:
        groups = np.asarray([workspace(row['source'], row.get('region')) for row in data.origins])
    elif physical:
        from .study_metrics import physical_ids
        groups=physical_ids(config,data.origins)
        if config.train.kind == 'managed_v1':
            groups = managed_components(data, groups)
    elif kind == 'region':
        sources = {m.header_path: i for i, m in enumerate(config.train.members)}
        groups = np.asarray([f"{sources[row['source']]}:{row['region']}" for row in data.origins])
    elif kind != 'exploratory':
        use_group = config.train.kind == 'managed_v1' or (
            kind == 'npz_group' and getattr(config.train,'csv_group_kind',None) in ('source', 'batch'))
        key = 'group_id' if use_group else 'batch' if kind == 'batch' else 'sample_id'
        groups = ([image_group(row['source'], row.get('sample_id')) for row in data.origins]
                  if kind=='image' else [row.get(key) for row in data.origins])
        if any(not value for value in groups):
            raise DiagnosticValueError('study_grouping_invalid', '存在缺失的分组编号，请为训练图像补充已选的实物或批次分组')
        if kind == 'sample' and not (config.split_manifest and config.split_manifest.one_image_one_sample):
            if any(value == row['source'] for value,row in zip(groups,data.origins)):
                raise DiagnosticValueError('study_grouping_invalid', '存在未知实物编号，请补充分组或明确每幅图是独立实物')
        if kind == 'batch':
            batches = {}
            for group,row in zip(groups,data.origins):
                item = row.get('sample_id')
                if item and item != row['source'] and batches.setdefault(item,group) != group:
                    raise DiagnosticValueError('study_grouping_invalid', '同一实物出现在多个批次，请改为按实物分组')
        groups = np.asarray(groups,dtype=str)
    n = opts['folds']
    if not config.classes:
        from sklearn.model_selection import KFold, GroupKFold
        if groups is not None:
            folds=list(GroupKFold(n).split(data.X,groups=groups))
        else:
            folds=list(KFold(n,shuffle=True,random_state=opts['seed']).split(data.X))
        return groups,folds,{},opts['seed']
    labels = sorted(config.classes)
    support = {str(label):int(len(np.unique(groups[data.y == label])) if groups is not None
                              else np.count_nonzero(data.y == label)) for label in labels}
    if workspace and min(support.values()) < n:
        raise DiagnosticValueError('study_insufficient_groups', '按不可拆分组计算，每个类别都须有足够的训练组，请补充数据或减少折数。')
    structural = None
    if opts.get('evaluation_target')=='sample':
        from .study_metrics import SampleScorer
        structural = SampleScorer(config,data)
        support = structural.support(components=dict(zip(structural.groups, groups)))
    if min(support.values()) < n:
        if opts.get('evaluation_target')=='sample':
            raise DiagnosticValueError('study_insufficient_groups', f'折数 {n} 过多：实物评分需每类至少 {n} 个可评价实物；排除真值冲突和观测不足后数量 {support}。请补数据或明确修改折数，不会自动降折。')
        raise DiagnosticValueError('study_insufficient_groups', f'折数 {n} 过多。各类可用{"分组" if groups is not None else "样本"}数 {support}，请减少折数或补充数据')
    for attempt in range(16 if groups is not None else 1):
        seed = (opts['seed']+attempt) % 2**32
        splitter = (StratifiedGroupKFold(n, shuffle=True, random_state=seed) if groups is not None
                    else StratifiedKFold(n, shuffle=True, random_state=seed))
        folds = list(splitter.split(data.X,data.y,groups))
        if any(set(data.y[train]) != set(labels) or set(data.y[validation]) != set(labels)
               for train,validation in folds):
            continue
        if groups is not None and any(set(groups[train]) & set(groups[validation]) for train,validation in folds):
            raise DiagnosticValueError('study_grouping_invalid', '发现同组跨折，已停止寻优')
        if structural and any(min(structural.support(validation).values()) == 0 for _,validation in folds):
            continue
        return groups, folds, support, seed
    raise DiagnosticValueError('study_insufficient_groups', '分组交叉验证未能使每折覆盖所有类别，请减少折数或修改随机种子')


def check_managed_preparations(config, options):
    if config.train.kind == 'managed_v1':
        for candidate in options['preparations']:
            if any(step['op'] == 'absorbance' for step in candidate['steps']):
                ExperimentConfig.model_validate(dict(config.model_dump(), preprocessing=candidate['steps']))


def evaluate(config, data, folds, opts, progress, groups=None):
    check_managed_preparations(config, opts)
    from sklearn.metrics import accuracy_score, f1_score, precision_recall_fscore_support

    labels = np.array(sorted(config.classes))
    classifiers = model_candidates(config, opts)
    total = len(opts['preparations'])*len(classifiers)
    check_rank = any(params['kind'] in ('plsda','plsr') for params in classifiers)
    rows = []
    target=opts.get('evaluation_target','pixel')
    scorer=None
    fixed_cohort=False
    if target=='sample':
        from .study_metrics import SampleScorer
        fixed_cohort = not config.study_selection or config.study_selection.scoring == FIXED_COHORT_SCORING
        scorer=SampleScorer(config,data,fixed_cohort=fixed_cohort)
        expected = managed_components(data, scorer.groups) if config.train.kind == 'managed_v1' else scorer.groups
        if groups is None or (not config.workspace_evidence and not np.array_equal(groups, expected)):
            raise ValueError('Study实物编号与评分定义不一致')
        if any(set(scorer.groups[t]) & set(scorer.groups[v]) or set(groups[t]) & set(groups[v]) for t, v in folds):
            raise ValueError('发现同实物或同一不可拆分组跨折，停止评分')
    def prepare_folds(steps, candidate_id, components, model_label):
        transformed = []
        for fold, (train, validation) in enumerate(folds, 1):
            progress(fold_stage='preprocessing', candidate=candidate_id, total=total, component=components, model_label=model_label, fold=fold, folds=len(folds))
            pipe = SpectralPipeline(steps, **config.mask_options)
            X = pipe.fit_transform(data.X[train], data.y[train], default_components=components,
                                   wavelengths_nm=config.wavelengths_nm)
            V = pipe.transform(data.X[validation])
            rank = np.linalg.matrix_rank(X-X.mean(axis=0)) if check_rank else None
            transformed.append((X, V, data.y[train], data.y[validation], rank))
        return transformed

    for prep in opts['preparations']:
        transformed, prep_error, fitted_key = None, None, None
        try:
            candidate = ExperimentConfig.model_validate({**config.model_dump(), 'preprocessing':prep['steps']})
            steps = candidate.preprocessing
            depends_on_components = any(step.op=='band_select' and step.method=='vip' and step.n_components is None
                                        for step in steps)
        except ValueError:
            prep_error = '预处理方案无效'
        for params in classifiers:
            kind, components = params['kind'], params.get('n_components')
            label, complexity = model_description(params)
            row = dict(id=len(rows)+1, preprocessing=prep['steps'], name=prep['name'],
                       n_components=components, evaluation_target=target, model_kind=kind,
                       model_params=params, model_label=label, model_complexity=complexity)
            rows.append(row)
            fold_error = prep_error
            key = components if not prep_error and depends_on_components else None
            if not prep_error and (transformed is None or fitted_key != key):
                try:
                    transformed = prepare_folds(steps, row['id'], components, label)
                    fitted_key = key
                except (ValueError, DataError, np.linalg.LinAlgError) as error:
                    if isinstance(error, DataError) and error.code == 'STUDY_CANCELLED':
                        raise
                    fold_error = '预处理无法在全部折计算'
                    if not depends_on_components:
                        prep_error = fold_error
            if fold_error or (components is not None and any(components > fold[-1] for fold in transformed)):
                row['error'] = fold_error or '潜变量超出至少一折的训练特征秩'
                row['error_code'] = ('preprocessing_failed' if fold_error else 'rank_exceeded')
                continue
            scores = []
            oof=np.empty(len(data.y),dtype=data.y.dtype)
            assigned=np.zeros(len(data.y),dtype=np.int16)
            object_folds=[]
            for index,(X,V,y,v,_) in enumerate(transformed,1):
                progress(fold_stage='fitting',candidate=row['id'],total=total,component=components,model_label=label,fold=index,folds=len(folds))
                try:
                    model = make_estimator(kind, params)
                    if kind in ('svm','svr'):
                        from sklearn.exceptions import ConvergenceWarning
                        with warnings.catch_warnings(record=True) as caught:
                            warnings.simplefilter('always', ConvergenceWarning)
                            fit_estimator(model, kind, X, y, labels)
                        if svm_not_converged(model, caught):
                            if kind=='svr':
                                row.update(error_code='svr_not_converged',error=f'第 {index} 折 SVR 达到迭代上限未收敛')
                                break
                            row['error_code'] = 'svm_not_converged'
                            row['error'] = f"第 {index} 折的 " + svm_convergence_warning(params.get('max_iter', SVM_MAX_ITER))
                            break
                    else:
                        fit_estimator(model, kind, X, y, labels, check=progress)
                    if not config.classes:
                        from .report import regression_metrics
                        scores.append([regression_metrics(truth,responses_for(model,kind,matrix,labels)[:,0])
                                       for matrix,truth in ((X,y),(V,v))])
                        continue
                    estimations = [labels[responses_for(model, kind, samples, labels).argmax(axis=1)] for samples in (X,V)]
                except (ValueError, DataError, FloatingPointError, np.linalg.LinAlgError) as error:
                    if isinstance(error, DataError) and error.code == 'STUDY_CANCELLED':
                        raise
                    if isinstance(error, DataError) and kind == 'cnn1d':
                        row.update(error=error.payload.detail, error_code=error.code)
                        break
                    row.update(error_code='fit_or_predict_failed',
                               error=f'第 {index} 折的 {MODEL_NAMES[kind]} 拟合或预测无效')
                    break
                precision, recall, f1, _ = precision_recall_fscore_support(
                    v, estimations[1], labels=labels, average="macro", zero_division=0)
                scores.append([f1_score(y,estimations[0],labels=labels,average='macro',zero_division=0),
                               accuracy_score(y,estimations[0]),
                               f1, accuracy_score(v,estimations[1]), precision, recall])
                validation=folds[index-1][1]
                oof[validation]=estimations[1]; np.add.at(assigned,validation,1)
                if scorer:
                    objects=scorer.score(estimations[1],validation)
                    object_folds.append(dict(fold=index,**objects))
            if 'error' in row:
                continue
            if not config.classes:
                for j, prefix in enumerate(('train_', 'cv_')):
                    for metric in ('rmse','r2','mae','rpd'):
                        values=[pair[j][metric] for pair in scores]
                        row[prefix+metric]=None if None in values else float(np.mean(values))
                        row[prefix+metric+'_sd']=None if None in values else float(np.std(values,ddof=1))
                continue
            means, stds = np.mean(scores,axis=0), np.std(scores,axis=0,ddof=1)
            if not np.all(assigned==1): raise ValueError('OOF验证预测须恰好覆盖每条训练观测一次')
            precision, recall, f1, _ = precision_recall_fscore_support(
                data.y, oof, labels=labels, average="macro", zero_division=0)
            row.update(train_f1=float(means[0]),train_accuracy=float(means[1]),pixel_fold_f1=float(means[2]),
                       pixel_fold_accuracy=float(means[3]),pixel_fold_f1_sd=float(stds[2]),pixel_fold_accuracy_sd=float(stds[3]),
                       pixel_fold_precision=float(means[4]),pixel_fold_precision_sd=float(stds[4]),
                       pixel_fold_recall=float(means[5]),pixel_fold_recall_sd=float(stds[5]),
                       pixel_oof_f1=float(f1),pixel_oof_precision=float(precision),pixel_oof_recall=float(recall),
                       pixel_oof_accuracy=float(accuracy_score(data.y,oof)))
            if scorer:
                pooled=scorer.score(oof)
                row.update(sample_oof=pooled,sample_folds=object_folds)
                if not pooled['defined'] or any(not fold['defined'] for fold in object_folds):
                    row.update(error='sample_metric_undefined：至少一折在排除后缺少某类有效实物，不能进入实物排名',error_code='sample_metric_undefined')
                    continue
                fs=[fold['metrics']['macro_f1'] for fold in object_folds]
                ac=[fold['metrics']['accuracy'] for fold in object_folds]
                row.update(cv_precision=pooled['metrics']['macro_precision'],cv_recall=pooled['metrics']['macro_recall'],
                           cv_f1=pooled['metrics']['macro_f1'],cv_accuracy=pooled['metrics']['accuracy'],
                           fold_f1_mean=float(np.mean(fs)),fold_f1_sd=float(np.std(fs,ddof=1)),
                           fold_accuracy_mean=float(np.mean(ac)),fold_accuracy_sd=float(np.std(ac,ddof=1)))
            else:
                row['oof_confusion'] = observation_confusion(data.y, oof, labels)
                row.update(cv_precision=row['pixel_fold_precision'],cv_precision_sd=row['pixel_fold_precision_sd'],
                           cv_recall=row['pixel_fold_recall'],cv_recall_sd=row['pixel_fold_recall_sd'],
                           cv_f1=float(means[2]),cv_accuracy=float(means[3]),cv_f1_sd=float(stds[2]),cv_accuracy_sd=float(stds[3]))
    if not config.classes:
        def complexity(row):
            return row['model_complexity'],len(row['preprocessing']),row['id']
        valid=sorted((r for r in rows if 'cv_rmse' in r),key=lambda r:(r['cv_rmse'],complexity(r)))
        if not valid:raise DiagnosticValueError('study_candidates_invalid', '无有效回归候选：'+rows[0]['error'])
        for i,row in enumerate(valid,1):row['rank']=i
        best=valid[0]
        limit=best['cv_rmse']+best['cv_rmse_sd']/np.sqrt(len(folds))
        simple=min((r for r in valid if r['cv_rmse']<=limit),key=complexity)
        return dict(task_type='regression',evaluation_target='pixel',protocol='regression_cv_v1',
                    scoring='fold_mean_rmse',recommendation_rule='one_se',one_se_threshold=float(limit),
                    best=best['id'],recommended=simple['id'],ranking_status='ready',component_upper_reached=False,
                    candidates=valid+[r for r in rows if 'error' in r])
    valid = [row for row in rows if 'cv_f1' in row]
    if not valid:
        if any(row.get('error_code') == 'CNN1D_RUNTIME_UNAVAILABLE' for row in rows):
            from .cnn1d import RUNTIME_UNAVAILABLE
            raise DataError('CNN1D_RUNTIME_UNAVAILABLE', RUNTIME_UNAVAILABLE)
        if target!='sample':
            warning = next((row['error'] for row in rows if row.get('error_code') == 'svm_not_converged'
                            or row['model_kind'] == 'cnn1d' and 'error_code' in row), '')
            raise DiagnosticValueError('study_candidates_invalid', '没有能在全部折评测的候选，请调整范围' + ('。'+warning if warning else ''))
    ranked = sorted(valid,key=lambda row:(-row['cv_f1'],row['model_complexity'],len(row['preprocessing']),row['id']))
    best = ranked[0] if ranked else None
    pixel_ranked=sorted((row for row in rows if 'pixel_oof_f1' in row),key=lambda row:(-row['pixel_oof_f1'] if target=='sample' else -row['pixel_fold_f1'],row['model_complexity'],len(row['preprocessing']),row['id']))
    for rank,row in enumerate(pixel_ranked,1):row['pixel_rank']=rank
    for rank,row in enumerate(ranked,1):row['sample_rank' if target=='sample' else 'rank']=rank
    for row in rows:
        if target=='sample' and 'pixel_rank' in row:
            row['rank_change']=row['pixel_rank']-row['sample_rank'] if 'sample_rank' in row else None
    upper = opts['components'][-1] if opts['components'] else None
    return dict(candidates=ranked+[row for row in rows if 'error' in row],best=best['id'] if best else None,
                recommended=best['id'] if best else None,one_se_threshold=None,
                scoring_unit='sample' if target=='sample' else 'observation',
                aggregation='pooled_oof' if target=='sample' else 'fold_mean',
                evaluation_target=target,scoring=(FIXED_COHORT_SCORING if fixed_cohort else 'pooled_oof_sample_macro_f1') if target=='sample' else 'fold_mean_macro_f1',
                protocol=('study_sample_oof_v2' if fixed_cohort else 'study_sample_oof_v1') if target=='sample' else 'study_pixel_fold_v1',
                recommendation_rule='best_pooled_oof' if target=='sample' else 'best_cv_f1',pixel_ranking=[row['id'] for row in pixel_ranked],
                ranking_status='ready' if best else 'sample_metric_undefined',component_upper=upper,
                component_upper_reached=bool(best and best['model_kind']=='plsda' and best['n_components']==upper and upper<min(64,len(config.wavelengths_nm))))


class StudyService:
    def __init__(self, dialogue):
        self.dialogue, self.service = dialogue, dialogue.service
        self.active = {}
        self.lock = RLock()
        with connect_database(dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS study_draft (session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document TEXT NOT NULL)')
            self._restore_ownership(db)

    @property
    def root(self):
        return self.service.root / 'studies'

    def _restore_ownership(self, db):
        """Index legacy drafts and archives from sessions, never the desktop.

        Existing index entries win. Invalid or ambiguous legacy documents are
        left unclaimed, so confirmation cannot silently assign them elsewhere.
        No numerical artifacts, revisions or confirmation receipts are changed.
        """
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_resource'").fetchone():
            return
        claims = {}
        def claim(project, identifier):
            try:
                if not isinstance(identifier, str) or str(UUID(identifier)) != identifier:
                    return
            except ValueError:
                return
            claims.setdefault(identifier, set()).add(project)

        sessions = dict(db.execute('SELECT id,project_id FROM agent_session').fetchall())
        for session, raw in db.execute('SELECT session_id,document FROM study_draft').fetchall():
            try:
                document = json.loads(raw)
                claim(sessions.get(session), document['id'])
            except (ValueError, KeyError, TypeError):
                continue
        # Older completed studies may no longer be the session's current draft.
        # Their receipt still identifies the immutable owning session. Reading
        # these files is metadata migration only; their contents are not rewritten.
        for path in (path for root in self.service.archive_roots() for path in (root / 'studies').glob('*/status.json')):
            try:
                state = read_json(path)
                if state.get('study_id', path.parent.name) != path.parent.name:
                    continue
                claim(sessions.get(state['session_id']), path.parent.name)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        for identifier, owners in claims.items():
            if len(owners) != 1 or None in owners:
                continue
            if db.execute("SELECT 1 FROM project_resource WHERE kind='study' AND resource_id=?",
                          (identifier,)).fetchone():
                continue
            with projects.bind(next(iter(owners))):
                projects.register(db, 'study', identifier)

    def folder(self, identifier):
        with connect_database(self.dialogue.database) as db:
            projects.require(db, 'study', identifier)
        self.service.folder(identifier)  # canonical UUID
        path = self.root / identifier
        if path.resolve().parent != self.root.resolve():
            raise DataError('STUDY_NOT_FOUND', '寻优记录不存在')
        return path

    def _draft(self, owner, db):
        row = db.execute('SELECT document FROM study_draft WHERE session_id=?', (owner,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _draft_spec(draft):
        return draft['spec'] if 'spec' in draft else legacy_spec(draft.get('text', ''))

    def _active_preview(self, owner, db):
        draft = self._draft(owner, db)
        current = self.dialogue._read(owner, db)
        if (draft and current and current['revision'] == draft['revision']
                and self.dialogue.confirmation(owner, 'study', db) == ('study', draft['revision'], draft['id'])):
            return draft
        return None

    def discard_preview(self, db, owner):
        deleted = db.execute('DELETE FROM study_draft WHERE session_id=?', (owner,)).rowcount
        self.dialogue.clear_confirmation(db, owner, 'study')
        return bool(deleted)

    def cancel_preview(self, owner, *, expected_id=None, verify=None):
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            projects.require(db, 'session', owner)
            preview = self._active_preview(owner, db)
            if verify:
                verify(db)
            if preview and (expected_id is None or preview['id'] == expected_id):
                return self.discard_preview(db, owner)
        return False

    def draft_summary(self, owner):
        with connect_database(self.dialogue.database) as db:
            projects.require(db, 'session', owner)
            draft = self._active_preview(owner, db)
        if draft is None:
            return None
        opts = draft['options']
        return dict(study_preview_id=draft['id'], training_revision=draft['revision'],
                    archive_id=draft.get('snapshot', {}).get('base_experiment_id'), spec={**self._draft_spec(draft), **effective_grid(opts)},
                    folds=opts['folds'], grouping=draft['grouping'], evaluation_target=opts.get('evaluation_target', 'pixel'))

    def prepare(self, owner, turn, text, *, structured=False):
        check_extraction_request(text)
        edit = bool(EDIT.match(text))
        inherited_kinds = None
        if edit:
            with connect_database(self.dialogue.database) as db:
                projects.require(db, 'session', owner)
                previous = self._active_preview(owner, db)
            if previous:
                inherited_kinds = previous['options'].get('model_kinds')
        spec = legacy_spec(text, inherited_kinds)
        if archive := re.search(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b', text):
            spec['archive_id'] = archive[0]
        if 'folds' in spec and not 2 <= spec['folds'] <= 10:
            raise DiagnosticValueError('study_fold_range', '折数须为 2 至 10')
        return self.prepare_structured(owner, turn, {**spec, 'edit': edit}, structured=structured)

    def prepare_structured(self, owner, turn, spec, *, structured=False, expected_preview=None, expected_revision=None, verify=None):
        spec = StudySpec.model_validate(spec)
        if not turn:
            raise DataError('STUDY_CONFIRMATION_REQUIRED', '缺少当前会话回合，无法生成寻优确认方案。')
        with connect_database(self.dialogue.database) as db:
            projects.require(db, 'session', owner)
            previous = self._active_preview(owner, db)
            original = self.dialogue._read(owner, db)
            if (expected_preview is not None and (not previous or previous['id'] != expected_preview)
                    or expected_revision is not None and (not original or original['revision'] != expected_revision)):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练草稿或寻优预览已变化，请核对原卡。')
        changing = spec.edit
        patch = spec.model_dump(mode='json', exclude={'edit', 'advice', 'reuse_study_id'}, exclude_none=True)
        supplied = set(patch)
        if spec.reuse_study_id:
            if changing or spec.archive_id:
                raise DiagnosticValueError('study_reuse_conflict', '复用历史寻优请单独指定任务，不同时编辑预览或切换归档。')
            source = spec.reuse_study_id
            state = self.status(owner, source)
            path = self.folder(source) / 'plan.json'
            if (state['status'] not in TERMINAL or not state.get('plan_sha256')
                    or not path.is_file() or sha256(path) != state['plan_sha256']):
                raise DataError('STUDY_RESULT_CHANGED', '该任务未结束或原寻优方案无法核验。')
            saved = read_json(path)
            if saved['id'] != source:
                raise DataError('STUDY_RESULT_CHANGED', '寻优任务编号与原方案不一致。')
            inherited_spec = StudySpec.model_validate(self._draft_spec(saved)).model_dump(
                exclude_none=True, exclude={'edit', 'archive_id', 'advice', 'reuse_study_id'})
            inherited_spec.setdefault('folds', saved['options']['folds'])
            inherited_spec.setdefault('model_kinds', saved['options']['model_kinds'])
            inherited_spec.setdefault('evaluation_target', saved['options']['evaluation_target'])
            patch = {**inherited_spec, **patch}
        archive_id = patch.get('archive_id')
        if changing:
            if not previous:
                raise DiagnosticValueError('study_preview_required', '当前还没有可调整的寻优方案。请先发起寻优，例如“发起寻优，折数 2，潜变量 2-8”。')
            patch = {**self._draft_spec(previous), **patch}

        resumed = bool(archive_id or not original or not original['document'] or original['run_status'] != 'idle')
        reopening = resumed and not archive_id and training_editable(original)
        if reopening:
            # Keep the reopened draft's exact workspace/CSV selection, even after viewing another archive.
            revision = original['revision'] + 1
            document = dict(original['document'])
            if original['run_status'] == 'succeeded' or document.get('resume_pending_revision') == original['revision']:
                document['resume_pending_revision'] = revision
            else:
                document.pop('resume_pending_revision', None)
            record = dict(original, revision=revision, run_status='idle', experiment_id=None,
                          reviewed_revision=None, review_turn=None, review_sources_json=None,
                          previous_document_json=None, document=document)
        else:
            record = self.dialogue._resumed_training(owner, original, archive_id=archive_id, study_only=True) if resumed else original
        rows = []
        sampled = study_input(record, patch.get('sampling'))
        # Managed inputs can only be read against the currently committed revision.
        # Reopening changes only the pending revision marker, never the data selection.
        from . import managed
        rebound = reopening and managed.marked(record['document'])
        source = original if rebound else sampled
        config = self.dialogue._config(source, training_only=True, train_manifest_rows=rows, normalize_evaluation=False)
        from spectrumagent.data.validation import STUDY_FAMILIES, configuration_issue
        explicit_models = {'model_kinds', *STUDY_FAMILIES}
        model = record['document'].get('model') or {}
        grid = record['document'].get('comparison') if not spec.reuse_study_id else None
        if grid and explicit_models.isdisjoint(patch):
            patch['model_kinds'] = grid['models']
            if 'svm' in grid['models']:
                patch.update(svm_kernels=['rbf'], svm_c=[1.])
            if 'plsda' in grid['models']:
                patch.update(components_min=1, components_max=1)
            if 'rf' in grid['models']:
                patch['rf_n_estimators'] = [100]
        if patch.get('task_type',config.task_type)!=config.task_type:
            raise DiagnosticValueError('study_task_mismatch', '寻优任务类型须与训练草稿一致')
        if not config.classes:
            patch.setdefault('model_kinds',[model.get('kind','plsr')])
            if patch.get('evaluation_target')=='sample' or patch.get('sample_mode') or patch.get('sample_minimum_valid'):raise DiagnosticValueError('study_task_mismatch', '回归不使用分类投票')
        if any((k in ('plsr','svr','rfr'))!= (not config.classes) for k in patch.get('model_kinds',[])):
            raise DiagnosticValueError('study_task_mismatch', '回归与分类候选不可混用')
        if not changing and explicit_models.isdisjoint(patch):
            # The training-only config uses a PLS placeholder. Read the actual model from the draft.
            if model.get('kind') == 'lda':
                patch['model_kinds'] = ['lda']
            elif model.get('kind') == 'rf':
                patch['model_kinds'] = ['rf']
                if (trees := model.get('n_estimators')) is not None:
                    patch['rf_n_estimators'] = sorted({100, 200, trees})
            elif model.get('kind') == 'svm':
                patch['model_kinds'] = ['svm']
                if (kernel := model.get('kernel')) is not None:
                    patch['svm_kernels'] = list(dict.fromkeys(('linear', 'rbf', kernel)))
                if (cost := model.get('C')) is not None:
                    patch['svm_c'] = sorted({0.1, 1.0, 10.0, cost})
        if model.get('kind') == 'cnn1d' and not changing and not (explicit_models - {'cnn_epochs', 'cnn_learning_rates'}) & patch.keys():
            patch.setdefault('model_kinds', ['cnn1d'])
            patch.setdefault('cnn_epochs', sorted({20, model.get('epochs') or 20}))
            patch.setdefault('cnn_learning_rates', sorted({1e-3, model.get('learning_rate') or 1e-3}))
        kinds = set(patch.get('model_kinds', ['plsda']))
        for key, family in STUDY_FAMILIES.items():
            if key in supplied and kinds.isdisjoint(family):
                context = dict(study_parameter=key, required_model=family[0] if config.classes else family[-1])
                raise DataError('STUDY_PREPARE_INVALID', **configuration_issue('STUDY_PREPARE_INVALID', context))
        if any(window % 2 == 0 for window in patch.get('sg_windows', [])):
            raise DataError('STUDY_PREPARE_INVALID', **configuration_issue(
                'STUDY_PREPARE_INVALID', dict(study_parameter='sg_windows')))
        from .evaluation_definition import normalize_config, training_digest
        from .schema import SampleDefinition, StudySelection
        inherited = self.service.sample_evaluations.declared(record['base_experiment_id']) if resumed and record['base_experiment_id'] else None
        if changing and previous['revision'] == record['revision'] and previous.get('sample_specification') is not None:
            inherited = previous['sample_specification']
        if config.workspace_evidence:
            from .workspace_evidence import check_files
            check_files(record, training_only=True)
            inherited = None
            if patch.get('sample_mode') and (not config.sample_evaluation or
                    config.sample_evaluation.mode != patch['sample_mode']):
                raise DiagnosticValueError('study_grouping_invalid', '请先通过工作台映射卡确认实物定义，寻优不能重定义实物。')
        if inherited:
            config = config.model_copy(update={'sample_evaluation': SampleDefinition.model_validate(inherited)})
        prior = config.sample_evaluation
        if mode := patch.get('sample_mode'):
            prior = SampleDefinition(mode=mode, minimum_valid=prior.minimum_valid if prior else 100,
                                     mapping=prior.mapping if prior and mode == prior.mode else [])
        if not prior and config.train.kind == 'managed_v1' and config.train.roster and patch.get('evaluation_target') == 'sample':
            prior = SampleDefinition(mode=config.train.roster.mode)
        if 'sample_minimum_valid' in patch:
            if prior is None:
                raise DiagnosticValueError('study_grouping_invalid', '请先明确IMAGE或MAPPED实物定义')
            prior = SampleDefinition.model_validate({**prior.model_dump(), 'minimum_valid': patch['sample_minimum_valid']})
        config = config.model_copy(update={'sample_evaluation': prior})
        sample_specification=config.sample_evaluation.model_dump(mode='json') if config.sample_evaluation else None
        config=normalize_config(config,training_only=True)
        hint = grid_hint(config.wavelengths_nm, config.excluded_ranges_nm)
        if config.excluded_ranges_nm:
            mask = exclusion_summary(config.excluded_ranges_nm, len(config.wavelengths_nm), len(config.unmasked_wavelengths_nm))
            hint = ' '.join(filter(None, [mask, hint]))
        grouping, fold_note = None, ''
        try:
            settings = structured_options(patch, config.wavelengths_nm, record['document'].get('preprocessing', []),
                               config.study_selection.evaluation_target if config.study_selection else 'pixel',
                               current_model=model, **config.mask_options)
            if grid and not patch.keys() & {'profiles', 'normalizations', 'sg_windows', 'center', 'include_current_preprocessing'}:
                # Parallel alternatives do not imply a Cartesian product of operators.
                from .schema import Comparison
                choice = Comparison.model_validate(grid)
                waves = config.wavelengths_nm
                preparations = []
                gaps = segment_steps(waves, config.excluded_ranges_nm)
                delta = float(gaps[0]) if len(gaps) else None
                for op, steps in choice.pipelines(delta):
                    ExperimentConfig.model_validate({**config.model_dump(), 'preprocessing': steps})
                    preparations.append(dict(name=op.upper(), steps=steps))
                settings['preparations'] = preparations
            if spec.reuse_study_id and spec.model_fields_set <= {'reuse_study_id', 'edit', 'advice', 'sampling'}:
                if settings != saved['options']:
                    raise DiagnosticValueError('study_reuse_changed', '当前输入或模型默认值会改变原候选配置，请核对后另建寻优。')
            check_managed_preparations(config, settings)
            grouping = group_kind(config, settings)
            support = study_group_support(config, rows, grouping, local=self.dialogue.service.paths,
                                          sample=settings['evaluation_target']=='sample')
            if settings['evaluation_target']=='pixel' and 'folds' not in patch and support and min(support.values()) == 2:
                settings['folds'] = 2
                limited = '、'.join(name for name,count in support.items() if count==2)
                fold_note = f'未指定折数，{limited} 仅有 2 个训练组，采用 2 折。'
            check_group_support(support,settings['folds'])
        except ValidationError:
            raise  # Keep validation inputs out of the local hint and model history.
        except ValueError as error:
            notes = [hint] if hint else []
            if grouping == 'image':
                notes.append('缺少完整实物编号，按原图探索性分组，同图不跨折，实物独立性未知。')
            raise DiagnosticValueError(getattr(error, 'reason_code', 'study_input_invalid'),
                                       '\n'.join([str(error), *notes])) from error
        if (changing and previous['revision']==record['revision'] and previous['options']==settings
                and self._draft_spec(previous).get('sampling', 'inherit') == patch.get('sampling', 'inherit')
                and previous['grouping']==grouping and previous['config'].get('sample_evaluation')==(
                    config.sample_evaluation.model_dump(mode='json') if config.sample_evaluation else None)):
            raise DiagnosticValueError('study_unchanged', '设置与当前方案一致，未重发寻优方案。')
        if rebound:
            # The transaction below rechecks the original before publishing both revisions.
            train = managed.spec_for(record['document'], record['revision'])
            config = config.model_copy(update={'train': train})
        identifier = str(uuid4())
        config=config.model_copy(update={'study_selection':StudySelection(study_id=identifier,
            evaluation_target=settings['evaluation_target'],grouping=grouping,
            scoring='fold_mean_rmse' if not config.classes else FIXED_COHORT_SCORING if settings['evaluation_target']=='sample' else 'fold_mean_macro_f1',
            definition_digest=training_digest(config,config.sample_evaluation.model_dump() if config.sample_evaluation else None))})
        document = dict(id=identifier, turn=turn, revision=record['revision'], snapshot=record,
                        config=config.model_dump(mode='json', exclude={'test'}), options=settings, grouping=grouping,
                        sample_specification=sample_specification,
                        spec=patch, expected_hashes={r[key]:r[key+'_sha256'] for r in rows
                                                    for key in ('hdr','img','annotation') if r.get(key+'_sha256')})
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            projects.require(db, 'session', owner)
            if verify:
                verify(db)
            if self._active_preview(owner, db) != previous:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '寻优方案已更新，请查看最新方案再修改。')
            if resumed:
                self.dialogue._save_resumed_training(db, owner, original, record)
            elif self.dialogue._read(owner, db) != original:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练草稿已更新，请查看最新方案再发起寻优。')
            projects.register(db, 'study', identifier)
            db.execute('INSERT OR REPLACE INTO study_draft VALUES (?,?)',(owner,json.dumps(document,ensure_ascii=False)))
            self.dialogue.clear_confirmation(db, owner, 'experiment')
            self.dialogue.set_confirmation(db,owner,'study',record['revision'],identifier)
        base = '基于归档实验 '+record['base_experiment_id']+'。\n' if record['base_experiment_id'] else ''
        candidates = '、'.join(item['name'] for item in settings['preparations'])
        windows = list(dict.fromkeys(step['window'] for item in settings['preparations'] for step in item['steps'] if step['op']=='savgol'))
        grouping_text = {'region':'图内按训练区域探索性分组（同一区域不跨折，同图非独立）',
                         'sample':'按实物分组','batch':'按批次分组','npz_group':f'按 NPZ 字段 {getattr(config.train,"groups_key",None)} 分组',
                         'image':'按原图分组（探索性，同图不跨折，已知同一实物保持同组，其余实物独立性未知）',
                         'exploratory':'缺少实物／批次分组，仅能作探索性分层 CV，同源邻域可能泄漏'}[grouping]
        if grouping == 'npz_group' and (csv_group := getattr(config.train, 'csv_group_kind', None)):
            grouping_text = {'confirmed_sample': '按项目 CSV 样品编号列分组',
                             'source': '按项目 CSV 来源分组',
                             'batch': '按项目 CSV 采集批次分组',
                             'external': '按已绑定的防重复组分折',
                             'row': '按项目 CSV 记录分组'}[csv_group]
        exploratory = (study_exploratory(grouping, config.sample_evaluation.mode if config.sample_evaluation else None)
                       or bool(config.workspace_evidence and config.workspace_evidence['audit']['counts']['train']['unknown']))
        confirmation = '确认探索性寻优' if exploratory else '确认寻优'
        notice = '所有候选仅使用训练集。在每折训练侧拟合；留出测试集用于之后单独确认的正式实验。'
        if config.sample_evaluation and config.sample_evaluation.mode!='MIXED' and grouping in ('sample','image'):
            grouping_text=f'按已声明 {config.sample_evaluation.mode} 实物分组'
        if config.workspace_evidence:
            notice += ' ' + config.workspace_evidence['audit']['summary']
            if grouping != 'region':
                grouping_text = '按不可拆分组分折（重复源、实物' + ('、批次' if grouping == 'batch' else '') + '）'
        if settings['evaluation_target']=='sample':
            notice += (f' 有效观测阈值 N={config.sample_evaluation.minimum_valid}，作用于质量筛选／抽样后保存的观测，不等于原图全部前景。真值须唯一，所有视图观测合并投票，平票保留并计识别失败，不猜类别。'
                       ' 排序目标为固定评价总体的实物级 pooled OOF Macro-F1；真值冲突和观测不足统一排除，每折须覆盖全部类别，否则候选无效，绝不降级。'
                       '同时展示观测级 pooled OOF 排名与逐实物投票。小样本排名差异不代表显著优劣。')
        notice += ' 折间标准差仅作波动参考；最高分优先，同分依次比较模型复杂度、算子数及候选编号。'
        if len(settings['model_kinds']) > 1:
            priority = 'PLS-DA、SVM、随机森林'
            if 'cnn1d' in settings['model_kinds']:
                priority += '、1D-CNN'
            notice += f' 跨模型同分按 {priority} 顺序；各模型内部按参数复杂度升序。'
        sampling = sampling_text(config.train)
        if sampled is not record:
            sampling += '（本次寻优单独设置，采纳后同步到训练方案）'
        if spec.reuse_study_id:
            sampling += f' · 复用寻优 {spec.reuse_study_id[:8]} 的候选配置，按当前训练数据重新预览'
        models = model_candidates(config, settings)
        if any(m['kind'] in ('svm', 'svr') and m.get('kernel') == 'rbf' for m in models):
            rbf_warn = svm_rbf_sample_warning(
                sampled['document'].get('train') or config.train,
                workspace_selection=sampled['document'].get('workspace_selection'),
                train_refs=(config.workspace_evidence or {}).get('sides', {}).get('train'),
                class_count=len(config.classes),
            )
            if rbf_warn:
                hint = '\n'.join(part for part in (hint, rbf_warn) if part)
        axis_notice = hint+'\n' if hint else ''
        if not config.classes:
            grouping_text = grouping_text.replace('分层 CV','KFold')
        overview = f'{settings["folds"]} 折 · {grouping_text} · {len(settings["preparations"])*len(models)} 个候选'
        model_notes = []
        if settings['components']:
            model_notes.append(f'PLS-DA 潜变量 {settings["components"][0]} 至 {settings["components"][-1]}')
        model_notes.extend(model_description(params)[0] for params in models if params['kind']!='plsda')
        overview += ' · '+('实物 pooled OOF' if settings['evaluation_target']=='sample' else '观测级折均值')
        if not config.classes:
            from .archive import prediction_goal
            notice=prediction_goal(config.model_dump())+'。仅训练集内交叉验证，按 RMSE 从低到高排名，1-SE 内推荐最简模型。'
            model_notes=[model_description(m)[0] for m in models]
        from spectrumagent.agent.workflow_display import plan_notice
        plan_hint = plan_notice(owner, 'study')
        instruction = plan_hint or f'核对方案后点击「{confirmation}」。'
        reply = (f'{base}寻优方案 · {settings["folds"]} 折，{grouping_text}，分折种子 {settings["seed"]}。\n'
                + (fold_note+'\n' if fold_note else '') + f'预处理候选 {candidates}。'+ ('SG 窗口 '+'、'.join(map(str,windows))+'，二阶多项式。' if windows else '') +
                ('包含中心化。' if patch.get('center', True) else '') +
                f'模型候选 {"、".join(model_notes)}。\n{sampling}。\n{axis_notice}{notice}\n'
                f'可说“调整寻优，折数 3，潜变量 2-8”，也可以直接说明要比较哪些预处理或模型。{instruction}')

        if not structured:
            return reply
        grid = preview_grid(settings, models)
        grid.update(**effective_grid(settings), grouping=grouping_text, scoring='RMSE' if not config.classes else
                    '实物 pooled OOF' if settings['evaluation_target']=='sample' else '观测级折均值',
                    notice=notice, hint=hint, source=(record['base_experiment_id'] or '')[:8])
        if plan_hint:
            grid['planNotice'] = plan_hint
        return (reply, {'study_preview_id':identifier,'study_confirm':confirmation,'study_overview':overview,'study_fold_note':fold_note,
                         'study_grid_json':json.dumps(grid, ensure_ascii=False, separators=(',', ':')),
                         'training_revision':record['revision'], 'study_sampling':sampling, 'task_type':config.task_type})

    def submit(self, owner, turn, content, *, confirmation=UNBOUND):
        from .conversation import CONFIRM as train_confirm
        from .inference_dialogue import CONFIRM as infer_confirm
        match = CONFIRM.fullmatch(content.strip())
        if not match and not (train_confirm.fullmatch(content.strip()) and infer_confirm.fullmatch(content.strip())):
            raise DataError('STUDY_CONFIRMATION_REQUIRED', '请单独确认当前寻优方案')
        return self._submit(owner, turn, command=match, confirmation=confirmation)

    def submit_action(self, owner, turn, preview_id, *, confirmation=UNBOUND):
        if not preview_id:
            raise DataError('STUDY_CONFIRMATION_REQUIRED', '请先审阅当前寻优方案')
        return self._submit(owner, turn, preview_id=preview_id, confirmation=confirmation)

    def _submit(self, owner, turn, *, command=None, preview_id=None, confirmation=UNBOUND):
        def review(db, submission):
            submission.check_session(db)
            draft = self._draft(owner, db)
            target = self.dialogue.confirmation(owner, 'study', db)
            current = self.dialogue._read(owner, db)
            if (confirmation is UNBOUND and submission.request is not None
                    or not matches(db, self.dialogue, owner, confirmation, target)
                    or not draft or not current or draft['revision'] != current['revision']
                    or preview_id is not None and draft['id'] != preview_id
                    or review_issue(('study', draft['revision'], draft['id']), target,
                        active=current['run_status'] == 'idle', independent=draft['turn'] != turn,
                        consumed=bool(db.execute('SELECT 1 FROM study_task WHERE study_id=?',
                                                 (draft['id'],)).fetchone()))):
                raise DataError('STUDY_CONFIRMATION_REQUIRED', '请先审阅当前寻优方案')
            submission.check_step(db)
            exploratory = command and command['exploratory']
            definition = draft['config'].get('sample_evaluation')
            saved = draft['config'].get('workspace_evidence')
            if (study_exploratory(draft['grouping'], definition['mode'] if definition else None)
                    or saved and saved['audit']['counts']['train']['unknown']) and not (
                    exploratory or preview_id is not None):
                raise DataError('STUDY_CONFIRMATION_REQUIRED','此方案使用探索性分组或分层，请单独回复“确认探索性寻优”')
            # The preview already owns its study ID. Never register it here.
            projects.require(db, 'study', draft['id'])
            return draft, current

        with self.lock:
            with connect_database(self.dialogue.database) as db:
                db.execute('BEGIN')
                submission = Submission.capture(db, owner, 'study')
                draft, current = review(db, submission)
            if current['document'].get('workspace_selection'):
                from .workspace_evidence import check_files, recheck
                check_files(current, training_only=True)
                with connect_database(self.dialogue.database) as db:
                    report = recheck(db, deepcopy(current['document']))
                if report != (draft['config'].get('workspace_evidence') or {}).get('audit'):
                    raise DataError('STUDY_CONFIRMATION_REQUIRED', '工作台审计依据变化，请重新预览寻优。')
            identifier = draft['id']
            self.service.acquire_compute()
            try:
                with connect_database(self.dialogue.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    if current['document'].get('workspace_selection') and recheck(db, deepcopy(current['document'])) != report:
                        raise DataError('STUDY_CONFIRMATION_REQUIRED', '用途或映射变化，请重新预览寻优。')
                    if review(db, submission) != (draft, current):
                        raise DataError('EXPERIMENT_DRAFT_CONFLICT', '寻优方案已变化，请重新核对。')
                    folder = self.folder(identifier)
                    guard.mkdir(folder,parents=True)
                    state = dict(study_id=identifier,session_id=owner,status='queued',phase='checking',
                                 revision=draft['revision'],candidate_count=candidate_count(draft['options']),
                                 started_at=time(),finished_at=None,evaluation_target=draft['options'].get('evaluation_target','pixel'))
                    write_json(folder/'plan.json',draft)
                    state['plan_sha256'] = sha256(folder/'plan.json')
                    write_json(folder/'status.json',state)
                    submission.enqueue(db, identifier)
                    record_task(db, state)
                    from spectrumagent.execution_owner import EXECUTOR
                    db.execute('UPDATE study_task SET executor=? WHERE study_id=? AND session_id=? AND started_at=?',
                               (EXECUTOR, identifier, owner, state['started_at']))
                    from spectrumagent.provenance import Sources, ref
                    Sources(db, owner=owner).record(ref('study_task', identifier),
                        dict(revision=state['revision'], plan_sha256=state['plan_sha256']), private=True)
                    self.discard_preview(db, owner)
                    # A managed snapshot is readable only while its owner draft
                    # is active. Revoke confirmation without revoking that input.
                    managed_input = draft['config']['train']['kind'] == 'managed_v1'
                    db.execute('''UPDATE experiment_dialogue SET active=?,reviewed_revision=NULL,
                                  review_turn=NULL,review_sources_json=NULL WHERE session_id=?''',
                               (int(managed_input), owner))
                    self.dialogue.clear_confirmation(db, owner, 'experiment')
                event = Event()
                self.active[identifier] = (owner,event)
                try:
                    claim = TaskClaim(submission, identifier, draft['revision'], state['started_at'])
                    with projects.bind(submission.project):
                        Thread(target=project_worker(self.run), args=(draft, state, event, claim, folder), daemon=True).start()
                except Exception:
                    self.active.pop(identifier,None)
                    state.update(status='failed', finished_at=time(), error='寻优任务启动失败')
                    write_json(folder/'status.json',state)
                    update_task(self.dialogue.database, state)
                    raise
            except BaseException:  # RequestCancelled also releases this reservation.
                self.service.lock.release()
                raise
        return dict(state)

    def prepare_evaluation(self, draft, config, progress):
        """Resolve and split before any candidate can fit a transform or a model."""
        if config.train.kind == 'managed_v1':
            from .managed import require
            require(draft['revision'] == config.train.revision and draft['grouping'] == group_kind(config, draft['options']))
            if draft['options'].get('evaluation_target') == 'sample':
                from .evaluation_definition import training_digest
                selection = config.study_selection
                require(selection and selection.scoring == FIXED_COHORT_SCORING and selection.evaluation_target == 'sample'
                        and selection.definition_digest == training_digest(config, config.sample_evaluation.model_dump()))
        data = load_input(config.train, config.wavelengths_nm, config.classes, progress=progress,
                          local=self.dialogue.service.paths, **config.mask_options)
        for path, expected in draft.get('expected_hashes', {}).items():
            if data.sources[path]['sha256'] != expected:
                raise ValueError('训练来源内容与清单不一致，请重新核对配对或划分。')
        return data, make_folds(data, draft['grouping'], draft['options'], config)

    @worker_context()
    def run(self, draft, state, cancelled, claim, folder):
        identifier = state['study_id']
        members = None
        last_write = None

        def progress(**changes):
            nonlocal last_write
            if cancelled.is_set():
                raise DataError('STUDY_CANCELLED','寻优已在安全边界取消')
            if changes:
                phase_changed = any(changes[k] != state.get(k) for k in ('phase', 'fold_stage') if k in changes)
                state.update(status='running',**changes)
                now = monotonic()
                if phase_changed or last_write is None or now-last_write >= .25:
                    # A startup recovery may already have closed the row.
                    with self.lock:
                        if not update_task(self.dialogue.database, state, claim=claim,
                                           publish=lambda: write_json(folder/'status.json', state)):
                            raise DataError('STUDY_INTERRUPTED', '原寻优任务已中断')
                    last_write = now

        try:
            claim.start(claim=True, cancelled=cancelled)
            claim.start(cancelled=cancelled)
            progress(phase='preparing')
            raw = deepcopy(draft['config'])
            if raw['train']['kind'] != 'managed_v1':
                raw['test'] = deepcopy(raw['train'])
                raw['test'].pop('max_per_class',None)
            config = ExperimentConfig.model_validate(raw)
            opts = draft['options']
            with threadpool_limits(limits=2):
                if config.workspace_evidence:
                    from .workspace_evidence import validate_config, record_access, check_stamps
                    check_stamps(draft['snapshot'])
                    validate_config(config, training_only=True)
                    access = record_access(self.dialogue.database, config.workspace_evidence, identifier, 'study')
                data, (groups, folds, support, seed) = self.prepare_evaluation(draft, config, progress)
                save_arrays(folder/'training_cache.npz', X=data.X,y=data.y,
                            groups=groups if groups is not None else np.array([],dtype=str),
                            fold_assignment=np.sum([np.isin(np.arange(len(data.y)),v)*i
                                                    for i,(_,v) in enumerate(folds,1)],axis=0))
                write_json(folder/'sources.json',data.sources)
                progress(phase='evaluating')
                result = evaluate(config,data,folds,opts,progress,groups=groups)
                if config.workspace_evidence:
                    result.update(workspace_audit=config.workspace_evidence['audit'], access=access,
                                  validation_groups=[sorted(set(groups[v].tolist())) for _, v in folds])
                check_sources(data.sources,progress)
            if config.task_type == 'regression':
                from .archive import prediction_goal
                result.update(goal=prediction_goal(draft['config']), target_name=config.target_name, target_unit=config.target_unit)
            result.update(study_id=identifier,folds=opts['folds'],grouping=draft['grouping'],
                          group_count=len(set(groups)) if groups is not None else None,
                          samples=len(data.y),evaluation_unit=data.unit,class_group_support=support,
                          sampling=data.sampling,seed=seed,requested_seed=opts['seed'])
            if draft['grouping'] == 'npz_group' and groups is not None:
                # Grouped folds need not have equal sizes. Only publish aggregate counts.
                result['validation_group_counts'] = [len(set(groups[valid].tolist())) for _, valid in folds]
                if config.train.kind == 'managed_v1':
                    result['validation_group_basis'] = config.train.csv_group_kind
            result.update(sample_evaluation=draft['config'].get('sample_evaluation'),study_selection=draft['config'].get('study_selection'),
                          classes=draft['config']['classes'])
            write_json(folder/'result.json',result)
            from .sources import inputs
            members = inputs(self.dialogue.service.paths, config.train, data.sources, 'optimization', data.member_data)
            state.update(status='succeeded',phase='reporting',result_sha256=sha256(folder/'result.json'))
        except (DataError,ValueError,OSError,KeyError) as error:
            code = error.code if isinstance(error,DataError) else 'STUDY_FAILED'
            state.update(status='cancelled' if code=='STUDY_CANCELLED' else 'failed',
                         error_code=code, error=error.payload.detail if isinstance(error,DataError) else str(error))
        except Exception:
            state.update(status='failed',error='寻优计算失败，请核验训练输入')
        finally:
            try:
                state['finished_at'] = time()
                with self.lock:
                    try:
                        update_task(self.dialogue.database, state, claim=claim, members=members,
                                    publish=lambda: write_json(folder/'status.json', state))
                    except Exception:
                        # Uncertain publication cannot release a step. Preserve a
                        # queryable interruption if the status store recovers.
                        state.update(status='interrupted', error='寻优结果发布中断，请核对原任务')
                        if update_task(self.dialogue.database, state, claim=claim):
                            write_json(folder/'status.json', state)
            finally:
                with self.lock:
                    self.active.pop(identifier,None)
                    self.service.lock.release()

    def status(self, owner, identifier):
        # Read the archive and its DB row under the same lock used to publish both.
        with self.lock:
            try:
                state = read_json(self.folder(identifier)/'status.json')
            except FileNotFoundError:
                state = None
            if not state or state['session_id'] != owner:
                error = DataError('STUDY_NOT_FOUND','当前会话没有该寻优任务')
                error.status_code = 404
                raise error
            with connect_database(self.dialogue.database) as db:
                row = db.execute("""SELECT status,cancel_requested FROM study_task
                    WHERE study_id=? AND session_id=? AND started_at=? AND revision IS ?""",
                    (identifier,owner,state['started_at'],state.get('revision'))).fetchone()
            if row:
                if state['status'] != row[0]:
                    raise DataError('STUDY_STATE_CONFLICT','寻优归档与任务记录不一致，请重新核实。')
                state['cancel_requested'] = bool(row[1])
            return state

    def has_active(self, owner):
        with self.lock:
            return any(session_id == owner for session_id, _ in self.active.values())

    def cancel(self, owner, identifier, *, guard=None):
        from spectrumagent.execution_owner import EXECUTOR
        with self.lock:
            state = self.status(owner,identifier)
            active = self.active.get(identifier)
            if (active and active[0]==owner and not active[1].is_set()
                    and state['status'] in ('queued','running')):
                with connect_database(self.dialogue.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    projects.require(db,'study',identifier)
                    if guard:
                        guard(db,state)
                    changed = db.execute("""UPDATE study_task SET cancel_requested=1
                        WHERE study_id=? AND session_id=? AND started_at=? AND revision=?
                        AND status IN ('queued','running') AND executor=? AND cancel_requested=0""",
                        (identifier, owner, state['started_at'], state['revision'], EXECUTOR))
                if changed.rowcount:
                    active[1].set()
            return self.status(owner,identifier)

    def recover(self):
        recovered = []
        for path in (path for root in self.service.archive_roots() for path in (root / 'studies').glob('*/status.json')):
            try:
                state = read_json(path)
                from spectrumagent.execution_owner import may_be_active
                if state.get('study_id')!=path.parent.name or state['study_id'] in self.active:
                    continue
                with connect_database(self.dialogue.database) as db:
                    saved = db.execute("""SELECT session_id,started_at,revision,status,executor FROM study_task
                        WHERE study_id=?""",(state['study_id'],)).fetchone()
                if saved and (saved[:3] != (state.get('session_id'),state.get('started_at'),state.get('revision'))
                              or saved[3] in TERMINAL or may_be_active(saved[4])):
                    continue
                if state['status'] not in TERMINAL:
                    state.update(status='interrupted',finished_at=time(),error='引擎退出时寻优尚未完成')
                    write_json(path,state)
                if state['study_id'] == path.parent.name and state.get('session_id') and state.get('started_at') is not None:
                    recovered.append(state)
            except (OSError,ValueError,KeyError):
                continue
        restore_tasks(self.dialogue.database, recovered)

    def latest(self, owner, *, succeeded=False):
        states = []
        for path in self.root.glob('*/status.json'):
            try:
                state = self.status(owner,path.parent.name)
                if not succeeded or state['status'] == 'succeeded':
                    states.append(state)
            except (DataError,OSError,ValueError):
                continue
        return max(states,key=lambda state:state['started_at'],default=None)

    def result(self, owner, identifier):
        state = self.status(owner,identifier)
        if state['status']!='succeeded':
            raise DataError('STUDY_NOT_READY','寻优尚无完整结果')
        path = self.folder(identifier)/'result.json'
        if state.get('result_sha256') and sha256(path) != state['result_sha256']:
            raise DataError('STUDY_RESULT_CHANGED','归档的寻优结果校验失败')
        result=read_json(path)
        # Projection only. Never rewrite the checked legacy archive or convert
        # old scores into an object ranking.
        # Keep documented legacy pixel defaults for local consumers. The
        # conversational receipt must distinguish defaults from recorded facts.
        defaults = dict(evaluation_target='pixel')
        if (result.get('evaluation_target', 'pixel') == 'pixel' and result.get('protocol') != 'regression_cv_v1'
                and result.get('task_type') != 'regression' and result.get('scoring') != 'fold_mean_rmse'
                and not any('cv_rmse' in row for row in result['candidates'])):
            defaults.update(scoring='fold_mean_macro_f1', protocol='study_pixel_fold_v1')
        missing = sorted(defaults.keys() - result.keys())
        if missing:
            result['legacy_defaults'] = missing
            result.update({k: defaults[k] for k in missing})
        if result['evaluation_target'] == 'sample':
            for row in result['candidates']:
                metrics = (row.get('sample_oof') or {}).get('metrics') or {}
                for metric in ('precision', 'recall'):
                    if 'macro_' + metric in metrics:
                        row.setdefault('cv_' + metric, metrics['macro_' + metric])
        return result

    def adopt(self, owner, identifier, choice, *, edit=None):
        from .inputs import file_snapshot, pin_reviewed_inputs, verify_input_stamps
        previous = self.dialogue._training_state(owner)
        folder = self.folder(identifier)
        try:
            stamps = {folder / name: file_snapshot(folder / name)
                      for name in ('status.json', 'result.json', 'plan.json', 'sources.json')}
        except OSError as exc:
            raise DataError('STUDY_RESULT_CHANGED', '寻优归档不完整，请重新核对。') from exc
        result = self.result(owner,identifier)
        if choice is None:
            choice = result.get('best')
            if choice is None:
                raise DataError('STUDY_CHOICE_INVALID', '本次寻优没有有效候选可供采用。')
        candidate = next((row for row in result['candidates'] if row['id'] == choice
                          and valid_study_candidate(row, result['evaluation_target'])), None)
        if not candidate:
            raise DataError('STUDY_CHOICE_INVALID','请选择有效的已评测候选')
        if self.dialogue.tasks.active(owner):
            raise DataError('EXPERIMENT_BUSY','当前训练尚未结束')
        pinned = None
        sources = read_json(folder/'sources.json')
        state = self.status(owner,identifier)
        if state.get('plan_sha256') and sha256(folder/'plan.json') != state['plan_sha256']:
            raise DataError('STUDY_RESULT_CHANGED','归档的寻优方案校验失败')
        plan = read_json(folder/'plan.json')
        snapshot = plan['snapshot']
        if snapshot['document'].get('workspace_selection'):
            from .workspace_evidence import check_files
            pinned = check_files(snapshot, training_only=True)
            current = (previous[0] or {}).get('document', {})
            if current.get('workspace_selection') and any(current.get(k) != snapshot['document'].get(k)
                    for k in ('workspace_selection', 'mapping_version', 'isolation_goal', 'train', 'test')):
                raise DataError('STUDY_SOURCE_CHANGED', '工作台映射、划分或取谱设置已变化，请重新寻优。')
        from .evaluation_definition import normalize_config
        from .schema import SampleDefinition
        snapshot = study_input(snapshot, plan.get('spec', {}).get('sampling'))
        current_config=self.dialogue._config(snapshot,training_only=True,normalize_evaluation=False)
        if plan['config'].get('sample_evaluation'):
            current_config=current_config.model_copy(update={'sample_evaluation':SampleDefinition.model_validate(plan['config']['sample_evaluation'])})
        current_train = normalize_config(current_config,training_only=True).train.model_dump(mode='json')
        saved_train = plan['config']['train']
        if saved_train['kind'] == 'roi_images':
            saved_train = {'non_overlapping': False, **saved_train}
        if current_train != saved_train:
            raise DataError('STUDY_SOURCE_CHANGED','训练目录成员已变化，请重新寻优')
        # Archive labels are not identities. Bind each recorded path to the
        # actual training members, including implicit ENVI binaries.
        reviewed = {str(Path(item['path']).resolve()): item['sha256'] for item in sources.values()}
        if not reviewed or len(reviewed) != len(sources):
            raise DataError('STUDY_SOURCE_CHANGED', '训练来源记录不完整，请重新寻优。')
        training = current_config.model_copy(update={'test': None})
        inputs = pin_reviewed_inputs(training, reviewed, pinned=pinned, local=self.dialogue.service.paths)
        if any(inputs[str(Path(item['path']).resolve())]['size'] != item['size'] for item in sources.values()):
            raise DataError('STUDY_SOURCE_CHANGED', '训练来源大小已变化，请重新寻优。')
        stamps.update(inputs)
        document = deepcopy(snapshot['document'])
        document.pop('resume_pending_revision', None)
        if document.get('workspace_selection'):
            from .workspace_evidence import recheck
            if snapshot.get('base_experiment_id') and any(not r['counts'] for r in document['workspace_selection']):
                from .workspace_training import restore_selection
                document['workspace_selection'] = restore_selection(self.dialogue, snapshot)
            with connect_database(self.dialogue.database) as db:
                recheck(db, document)
        if 'sample_specification' in plan:
            if plan['sample_specification'] is not None: document['sample_evaluation']=plan['sample_specification']
            else: document.pop('sample_evaluation',None)
        if selection := plan['config'].get('study_selection'):
            document['study_selection'] = {**selection, 'candidate_id': choice}
        else:
            document.pop('study_selection', None)
        params = candidate.get('model_params')
        if params is None:
            params = {**plan['config']['model'], 'n_components':candidate['n_components']}
        document.pop('comparison', None)
        document.update(preprocessing=candidate['preprocessing'], model=params)
        from .conversation import sync_default_model_name
        sync_default_model_name(document)
        document['notes'] = (document.get('notes','') + f'\n参数来自训练集内寻优 {identifier}，候选 {choice}。').strip()
        notice = f'已加载寻优 {identifier[:8]} 的候选 {choice}。请核对输入和划分，正式训练仍需单独确认。'
        counts = (result.get('sampling') or {}).get('class_counts')
        if counts:
            classes = {str(item['label']): item['name'] for item in document.get('classes', [])}
            notice += '\n寻优训练缓存各类抽样数／合格数为 ' + '、'.join(
                f'{classes.get(label, label)} {count["selected"]}/{count["eligible"]}'
                for label, count in counts.items()) + '。'
        with connect_database(self.dialogue.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self.dialogue._check_training_change(db, owner)
            projects.require(db, 'study', identifier)
            if edit:
                edit.verify_candidate(db, state, result, plan)
            # The archived revision identifies its own snapshot. The target
            # may have advanced since then, but must still match admission.
            revision = plan.get('revision')
            if (type(revision) is not int or state.get('revision') != revision
                    or plan['snapshot'].get('revision') != revision or plan.get('id') != identifier
                    or state.get('study_id') != identifier or state.get('session_id') != owner
                    or result.get('study_id', identifier) != identifier or result.get('session_id', owner) != owner
                    or any(item.get('study_selection') and item['study_selection'].get('study_id') != identifier
                           for item in (state, result, plan['config']))):
                raise DataError('STUDY_RESULT_CHANGED', '归档的寻优任务、修订或候选来源不一致。')
            verify_input_stamps(stamps)
            if self.dialogue._training_state(owner, db) != previous:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练方案已更新，请重新核对后采用候选。')
            current, claimed, preview, _ = previous
            if (current and current['active'] and current['run_status'] == 'idle' and not claimed and not preview
                    and current['document'] == document and current['sources'] == snapshot['sources']
                    and current['base_experiment_id'] == snapshot['base_experiment_id']):
                return dict(adopted_study_id=identifier, adopted_candidate_id=choice,
                            revision=current['revision'], draft_changed=False)
            db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)',(owner,))
            db.execute("UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=revision+1,active=1,"
                       "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,run_status='idle',"
                       "experiment_id=NULL,base_experiment_id=?,previous_document_json=? WHERE session_id=?",
                       (json.dumps(document,ensure_ascii=False),json.dumps(snapshot['sources'],ensure_ascii=False),
                        snapshot['base_experiment_id'],json.dumps(plan['snapshot']['document'],ensure_ascii=False),owner))
            self.discard_preview(db, owner)
            self.dialogue.clear_confirmation(db, owner, ('experiment', 'study'))
            revision = self.dialogue._read(owner, db)['revision']
            from .sources import adoption
            adoption(db, owner, revision, identifier, choice, document, state)
            if edit:
                edit.checkpoint_draft(db, revision)
        return {'adopted_study_id': identifier, 'adopted_candidate_id': choice, 'draft_notice': notice,
                'revision': revision}
