"""Session-owned drafts and reviewed execution, independent of model prose."""
from copy import deepcopy
from difflib import SequenceMatcher
import json
from pathlib import Path
import re

import numpy as np
from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent.agent.workflow_rules import training_editable, training_reviewable
from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import DiagnosticValueError
from .confirmation import command as confirmation_command
from .class_order import class_key
from .session_state import inference_confirmation, training_confirmation
from .classifiers import MODEL_NAMES, SCORE_DEFINITIONS, SCORE_NOTES
from .schema import EVALUATION_UNITS, BandAggregate, ExperimentConfig, aggregate_bins, grid_hint, region_description, exclusion_summary, segment_steps
from .inference_presentation import band_aggregate_text, explicit_text
from .inputs import archive_files, enforce_split, sha256, split_check_text, split_preflight
from .mat_io import inspect_archive, is_archive_path, load_archive_arrays, wavelengths_nm


from .language import PATHS, source_aliases
CONFIRM = confirmation_command(r'(?:确认(?:方案)?(?:并)?(?:开始)?(?:执行|训练|运行)|按(?:此|这个|上述)方案(?:执行|训练)|开始训练)')
START = re.compile(r'PLS[-_ ]?DA|训练.*测试|train.*test|训练(?:数据|集)|测试(?:数据|集)|独立测试|数值实验', re.I)
CANCEL = re.compile(r'(?:取消|退出|停止)(?:本次|当前)?(?:数值)?实验[。！!\s]*')
HISTORY = re.compile(r'(?:历史|上次|最近|归档).{0,8}实验|(?:实验|训练测试)(?:结果|报告)|(?:比较|对比).{0,20}实验|实验.{0,8}(?:历史|归档)')
RETRAIN = re.compile(r'重训|重新训练|再训|调整.{0,20}(?:训练|实验)方案')
PARAMETER_EDIT = re.compile(r'(?:把|将|修改|调整|更改|改|换|增加|添加|删除)[^，,。；;\n]{0,32}(?:预处理|S\s*G|窗口|潜变量|第\s*\d+\s*步)|(?:预处理|S\s*G|窗口|潜变量)[^，,。；;\n]{0,20}(?:改成|设为|改为|调整)', re.I)
EXPLAIN_RESULT = re.compile(r'(?:为什么|为何|解释|分析|怎么会|如何理解|哪些).{0,70}(?:预测|误判|错分|混淆|准确率|召回率|分类结果)|(?:预测|分类|推理|测试)结果.{0,30}(?:原因|解释|怎么看)')


class DraftIssue(ValueError):
    """Controlled explanations, unlike exceptions from local file readers."""


RESUME_TRAINING = ('原训练方案已停用。可回复“恢复原训练方案”重新核对输入与划分，'
                   '也可在寻优结果中采用有效候选。两种操作都需要另行确认训练。')
CONFIRM_TRAINING = '请核对以上方案，点击卡片上的「确认训练」启动训练测试，或直接说明要修改的内容。'


def merge(old, patch):
    result = deepcopy(old)
    for key, value in patch.items():
        if key == 'model' and isinstance(value, dict):
            previous = result.get(key) or {}
            kind = value.get('kind')
            changes = {field: item for field, item in value.items() if field != 'kind' or item is not None}
            result[key] = merge(previous if kind in (None, previous.get('kind', 'plsda')) else {}, changes)
        elif key == 'quality' and value is None:
            continue
        elif key == 'quality' and isinstance(value, dict):
            # Only saturation has a meaningful explicit null (disable the filter).
            result[key] = merge(result.get(key) or {}, {
                k: v for k, v in value.items() if v is not None or k == 'saturation'})
        elif value is None and key == 'saturation':
            result[key] = None
        elif value is None:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict) and value.get('kind') in (None, result[key].get('kind')):
            result[key] = merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def sync_default_model_name(document):
    model_name = MODEL_NAMES.get((document.get('model') or {}).get('kind', 'plsda'), 'PLS-DA')
    name = document.get('name') or ''
    if table := (document.get('csv_selection') or {}).get('table_name'):
        if name in {f'{table} {known}' for known in MODEL_NAMES.values()}:
            document['name'] = f'{table} {model_name}'
        return
    if re.fullmatch(r'当前标注 (?:PLS-DA|SVM|随机森林)', name):
        document['name'] = f'当前标注 {model_name}'
    elif match := re.fullmatch(r'(分组划分 |显式配对 )(?:PLS-DA|SVM|随机森林)( 基线 .+)', name):
        document['name'] = f'{match[1]}{model_name}{match[2]}'


def edit_preprocessing(document, edits, *, clear_nulls=False):
    steps = deepcopy(document.get('preprocessing', []))
    for edit in edits:
        action = edit['action']
        if action == 'append':
            steps.append(edit['step'])
            continue
        index = edit['index'] - 1
        if index > len(steps) or action != 'insert' and index == len(steps):
            raise DataError('EXPERIMENT_STEP_NOT_FOUND', '预处理步骤序号超出当前清单，请先核对草稿。',
                            reason_code='step_index_out_of_range')
        if action == 'remove':
            steps.pop(index)
        elif action == 'move':
            to_index = edit['to_index'] - 1
            if to_index < 0 or to_index >= len(steps):
                raise DataError('EXPERIMENT_STEP_NOT_FOUND', '目标预处理步骤序号超出当前清单，请先核对草稿。',
                                reason_code='step_index_out_of_range')
            steps.insert(to_index, steps.pop(index))
        elif action == 'insert':
            steps.insert(index, edit['step'])
        else:
            step = edit['step']
            previous = steps[index] if step['op'] == steps[index]['op'] else {}
            if step['op'] == 'band_select' and previous.get('method') and step.get('method') not in (None, previous['method']):
                previous = {}
            elif step['op'] == 'band_aggregate' and previous.get('mode') and step.get('mode') not in (None, previous['mode']):
                previous = {key: previous[key] for key in ('reducer',) if key in previous}
            steps[index] = merge(previous, step if clear_nulls else {key:value for key,value in step.items() if value is not None})
    return steps


def apply_draft_patch(base, patch, edits, *, strict=False):
    """Compute a draft from immutable inputs. No I/O, review or persistence."""
    patch = deepcopy(patch)
    for role in ('train', 'test'):
        spec = patch.get(role)
        if not spec or spec.get('kind') != 'roi_images':
            continue
        neighborhood = spec.get('neighborhood')
        if strict and spec.get('non_overlapping') and neighborhood == 1:
            raise DataError('EXPERIMENT_SAMPLING_INVALID', '无重叠邻域要求 neighborhood 为大于 1 的奇数。',
                            reason_code='non_overlapping_requires_odd_gt1')
        if spec.get('region_method'):
            if spec.get('sampling_stride') is None:
                spec['sampling_stride'] = 1
            if (neighborhood not in (None, 1) or spec.get('sampling_stride', 1) != 1 or spec.get('max_per_class')
                    or spec.get('non_overlapping') or spec.get('evaluation_unit') == 'center_pixel'):
                raise DataError('EXPERIMENT_SAMPLING_INVALID', '区域取谱与像元抽样、邻域取谱不能同时使用。',
                                reason_code='region_conflicts_pixel_sampling')
            spec.update(neighborhood=1, sampling_stride=1, non_overlapping=False, evaluation_unit='region')
        elif neighborhood is not None or 'region_method' in spec:
            spec.update(region_method=None, evaluation_unit='center_pixel')
        if neighborhood == 1:
            spec['non_overlapping'] = False
        elif neighborhood is not None and neighborhood > 1 and 'sampling_stride' not in spec:
            spec.setdefault('non_overlapping', True)
            spec['sampling_stride'] = 1
        elif (spec.get('sampling_stride') or 1) > 1:
            spec.setdefault('non_overlapping', False)
    if base.get('split_id') or base.get('workspace_selection'):
        extraction = {}
        sampling = {}
        for role in ('train', 'test'):
            if role not in patch:
                continue
            spec = patch[role]
            if not spec or spec.get('kind') != 'roi_images' or 'members' in spec:
                raise DataError('SPLIT_MEMBERS_FIXED', '已保存划分决定训练和测试的图像，可修改共用取谱参数')
            for field in ('max_per_class', 'sampling_seed'):
                if field in spec:
                    if role != 'train':
                        raise DataError('EXPERIMENT_SAMPLING_INVALID', '类别抽样只用于训练侧',
                                        reason_code='max_per_class_train_only')
                    sampling[field] = spec.pop(field)
            if set(spec) == {'kind'}:
                continue
            extraction[role] = spec
        if len(extraction) == 2:
            merged = [merge({key:value for key,value in base[role].items()
                             if key not in ('members', 'max_per_class', 'sampling_seed')}, spec)
                      for role, spec in extraction.items()]
            if merged[0] != merged[1]:
                raise DataError('SPLIT_EXTRACTION_CONFLICT', '训练和测试须共用同一套取谱与采样规则')
        elif extraction:
            shared = next(iter(extraction.values()))
            patch.update({role: deepcopy(shared) for role in ('train', 'test') if base.get(role)})
        if sampling:
            patch['train'] = {**patch.get('train',{}), **sampling}
    if edits:
        patch['preprocessing'] = edit_preprocessing(base, edits, clear_nulls=strict)
    document = merge(base, patch)
    if selection := patch.get('comparison'):
        from .schema import Comparison
        Comparison.model_validate(selection).apply(document)
    elif patch.keys() & {'model', 'preprocessing', 'comparison'}:
        document.pop('comparison', None)
        # Keep a one-pair grid only for an exact subset. This preserves the
        # requested study scope without discarding explicit model parameters.
        if (old := base.get('comparison')) and not edits and 'comparison' not in patch:
            from .schema import Comparison
            grid = Comparison.model_validate(old)
            chain = document.get('preprocessing') or []
            delta = chain[0].get('delta_nm') if chain else None
            for op, steps in grid.pipelines(delta):
                if steps != chain:
                    continue
                for kind in grid.models:
                    subset = Comparison(preprocessing=[op], models=[kind],
                                        window=grid.window, polyorder=grid.polyorder)
                    if next(subset.combinations())['model'] == document.get('model'):
                        keep = subset.model_dump(exclude_defaults=True)
                        if not op.startswith('sg'):
                            keep.pop('window', None)
                            keep.pop('polyorder', None)
                        document['comparison'] = keep
                        break
    for role in ('train', 'test'):
        spec = document.get(role) or {}
        if spec.get('kind') != 'roi_images':
            continue
        if spec.get('region_method') != 'eroded_mean':
            if (patch.get(role) or {}).get('erosion_radius') is not None:
                raise DataError('EXPERIMENT_SAMPLING_INVALID', '仅腐蚀后均值可设置腐蚀半径。',
                                reason_code='erosion_requires_eroded_mean')
            spec.pop('erosion_radius', None)
        if spec.get('region_method'):
            if strict and (patch.get(role) or {}).get('sampling_seed') is not None:
                raise DataError('EXPERIMENT_SAMPLING_INVALID', '区域取谱不能同时指定像元抽样种子。',
                                reason_code='region_conflicts_sampling_seed')
            if ((strict and spec.get('max_per_class') is not None) or any(m.get('centers_ref') for m in spec.get('members', [])) or
                    (patch.get(role) or {}).get('max_per_class') or spec.get('sampling_stride', 1) != 1):
                raise DataError('EXPERIMENT_SAMPLING_INVALID', '区域取谱不能叠加像元上限、稀疏步长或中心坐标清单。',
                                reason_code='region_conflicts_pixel_limits')
            spec.pop('max_per_class', None)
    regression = document.get('task_type', 'classification') == 'regression'
    kind = (document.get('model') or {}).get('kind')
    if document.get('csv_selection') and document.get('task_type', 'classification') != base.get('task_type', 'classification'):
        raise DataError('EXPERIMENT_CONFIG_INVALID', '项目 CSV 的任务类型由导入时确认的目标列决定', reason_code='csv_task_type_fixed')
    if regression and any((document.get(role) or {}).get('kind') == 'roi_images' for role in ('train', 'test')):
        raise DataError('EXPERIMENT_CONFIG_INVALID', '回归请先采样为轻表并关联连续目标，或提供 CSV、NPZ、MAT',
                        reason_code='regression_requires_table')
    if kind and regression != (kind in ('plsr', 'svr', 'rfr')):
        raise DataError('EXPERIMENT_CONFIG_INVALID', '分类与回归模型不可混用', reason_code='task_model_mismatch')
    if document.get('split_preview') and not document.get('csv_selection'):
        if any(document.get(key) != base.get(key) for key in ('train', 'test', 'classes')):
            document.pop('split_preview')
    if 'name' not in patch:
        sync_default_model_name(document)
    return document


def saved_native_wavelengths_nm(document):
    axis = document.get('axis') or {}
    if axis.get('kind') == 'saved_native':
        unit = axis.get('declared_unit') or (document.get('train') or {}).get('wavelength_unit')
        if unit in ('nm', 'um'):
            return np.asarray(axis['wavelengths']) * (1000 if unit == 'um' else 1)
    return None


def prerequisite_hints(document, topic, *, proposal=None):
    axis = document.get('axis') or {}
    train = document.get('train') or {}
    if topic in {'wavelength_grid', 'wavelength_crop', 'savgol'}:
        has_suggested_grid = (topic == 'wavelength_crop' and axis.get('kind') in (None, 'saved_native')
                              and 'step' in (proposal or {}))
        hints = []
        if topic == 'savgol':
            waves = axis.get('wavelengths') or axis.get('wavelengths_nm') or []
            if not axis or axis.get('train_only') or grid_hint(waves):
                hint = '需先设置等间距目标波长网格（起点、终点、步长）'
                if train.get('kind') == 'roi_images':
                    hint += '，映射窗口和最近波长容差会自动推导，可手动覆盖'
                elif document.get('csv_selection'):
                    hint += '。项目 CSV 可直接重采样，例如说“按原数据最小到最大波长重采样，步长 2 nm”'
                hints.append(hint)
            steps = [s for s in document.get('preprocessing', []) if s['op'] == 'savgol']
            fields = ('window', 'polyorder', 'derivative', 'delta_nm')
            missing = [key for key in fields if not steps or any(s.get(key) is None for s in steps)]
            if missing:
                hints.append('待明确 SG 参数：'+'、'.join(missing))
                if 'delta_nm' in missing:
                    hints.append('目标波长轴等间隔且已确定时，波长步长可自动填入')
        elif not document.get('csv_selection'):
            if train.get('kind') != 'roi_images':
                hints.append('从 HDR 核验裁剪范围需要 ROI 原图输入')
            if not axis.get('step_nm') and not has_suggested_grid:
                hints.append('请指定网格步长 step_nm 或采用当前修订的波长建议')
        for role, name in (('train','训练'), ('test','测试')):
            spec = document.get(role) or {}
            if spec.get('kind') == 'roi_images':
                if not spec.get('wavelength_unit'):
                    hints.append(name+'侧待补：波长单位')
        return '；'.join(hints)
    if topic == 'metrics':
        return '支持的附加指标为 kappa、weighted_f1、balanced_accuracy；其他附加指标尚未实现。'
    if topic == 'sampling':
        return ('请先提供训练侧 ROI 原图。' if train.get('kind') != 'roi_images' else '')+'每类上限仅支持训练侧。'
    if topic == 'split':
        return '请明确训练与测试的数据来源。' if not train or not document.get('test') else '请核对划分用途与两侧成员。'
    if topic == 'preprocessing':
        steps = document.get('preprocessing')
        if steps:
            return '请指定步骤编号及要改的参数，或明确给出替换后的完整顺序。'
        return '当前草稿还没有预处理步骤，请明确算子及参数。'
    return ''


def _validate_explicit_values(document, patch, edits):
    """Reject explicitly illegal values atomically before persisting any combined edit."""
    if (patch.get('axis') or {}).get('kind') == 'grid':
        try:
            grid_intervals(patch['axis'])
        except DraftIssue as error:
            raise DataError('EXPERIMENT_AXIS_INVALID', str(error), field='axis', reason_code='grid_unaligned') from None
    if edits or 'preprocessing' in patch:
        for index, step in enumerate(document.get('preprocessing') or [], 1):
            op = step.get('op')
            if op == 'savgol':
                w, p, d, delta = step.get('window'), step.get('polyorder'), step.get('derivative'), step.get('delta_nm')
                def invalid_sg(field, detail):
                    return DataError('EXPERIMENT_CONFIG_INVALID', detail, sg_field=field, window=w,
                                     polyorder=p, derivative=d, reason_code='sg_param_invalid')
                if w is not None and (type(w) is not int or w < 3 or w > 513 or w % 2 == 0):
                    raise invalid_sg('window', f'预处理第 {index} 步 SG 的窗口须为 3 至 513 之间的奇数（当前 {w}）。')
                if p is not None and (type(p) is not int or p < 0 or p > 32):
                    raise invalid_sg('polyorder', f'预处理第 {index} 步 SG 的多项式阶数须为 0 至 32 的整数（当前 {p}）。')
                if w is not None and p is not None and p >= w:
                    raise invalid_sg('polyorder', f'预处理第 {index} 步 SG 的多项式阶数（{p}）须小于窗口长度（{w}）。')
                if d is not None and (type(d) is not int or d not in (0, 1, 2)):
                    raise invalid_sg('derivative', f'预处理第 {index} 步 SG 的导数阶数须为 0、1 或 2（当前 {d}）。')
                if d is not None and p is not None and d > p:
                    raise invalid_sg('derivative', f'预处理第 {index} 步 SG 的导数阶数（{d}）不能大于多项式阶数（{p}）。')
                if delta is not None and delta <= 0:
                    raise invalid_sg('delta_nm', f'预处理第 {index} 步 SG 的波长间距须大于 0。')
            elif op == 'pca':
                n = step.get('n_components')
                if n is not None and (type(n) is not int or n < 1):
                    raise DataError('EXPERIMENT_CONFIG_INVALID', f'预处理第 {index} 步 PCA 的主成分数须为正整数。',
                                    reason_code='pca_components_invalid')
    if model := patch.get('model'):
        n_comp = model.get('n_components')
        if n_comp is not None and (type(n_comp) is not int or n_comp < 1):
            raise DataError('EXPERIMENT_CONFIG_INVALID', '模型潜变量数须为正整数。', reason_code='model_param_invalid')
        max_iter = model.get('max_iter')
        if max_iter is not None and (type(max_iter) is not int or max_iter < 1):
            raise DataError('EXPERIMENT_CONFIG_INVALID', '最大迭代次数须为正整数。', reason_code='model_param_invalid')
        tol = model.get('tol')
        if tol is not None and tol <= 0:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '收敛容差须大于 0。', reason_code='model_param_invalid')


def draft_changes(previous, current):
    if previous is None:
        return []
    before, after = previous.get('preprocessing', []), current.get('preprocessing', [])
    key = lambda step: json.dumps(step, sort_keys=True, ensure_ascii=False)
    changes = []
    if previous.get('excluded_ranges_nm', []) != current.get('excluded_ranges_nm', []):
        changes.append(exclusion_summary(current.get('excluded_ranges_nm')) or '已取消波段屏蔽')
    for kind,a,b,c,d in SequenceMatcher(a=list(map(key,before)), b=list(map(key,after)), autojunk=False).get_opcodes():
        if kind == 'equal':
            continue
        if kind == 'replace' and b-a == d-c == 1 and before[a]['op'] == after[c]['op']:
            old, new = before[a], after[c]
            changes.extend(f'预处理第 {c+1} 步 {new["op"]} 的 {field} 从 {old.get(field, "未指定")} 改为 {new.get(field, "未指定")}'
                           for field in sorted(old.keys() | new.keys()) if old.get(field) != new.get(field))
            continue
        changes.extend(f'移除原第 {i+1} 步 {before[i]["op"]}' for i in range(a,b))
        changes.extend(f'加入第 {i+1} 步 {after[i]["op"]}' for i in range(c,d))
    def display(value):
        if value is None:
            return '未设置'
        if isinstance(value,bool):
            return '开启' if value else '关闭'
        return f'{value:g}' if isinstance(value,float) else str(value)

    def fields_changed(old, new, fields, defaults):
        for key,title in fields.items():
            default, missing = defaults.get(key,(None,'未设置'))
            before,after = old.get(key,default),new.get(key,default)
            if before!=after:
                left = missing if before is None else display(before)
                right = missing if after is None else display(after)
                changes.append(f'{title} · {left} → {right}')
        return ({key:value for key,value in old.items() if key not in fields}
                != {key:value for key,value in new.items() if key not in fields})

    for role,title in (('train','训练'),('test','测试')):
        old,new = previous.get(role) or {},current.get(role) or {}
        if old.get('kind')==new.get('kind')=='roi_images':
            fields = {'sampling_stride':f'{title}采样步长','neighborhood':f'{title}空间邻域',
                      'non_overlapping':f'{title}无重叠邻域',
                      'region_method':f'{title}区域取谱','erosion_radius':f'{title}腐蚀半径',
                      'evaluation_unit':f'{title}评价单位',
                      'wavelength_unit':f'{title}原图波长单位','mapping_window_nm':f'{title}映射窗口（nm）',
                      'nearest_tolerance_nm':f'{title}最近通道容差（nm）'}
            if role=='train':
                fields.update(max_per_class='每类上限',sampling_seed='抽样种子')
            defaults = {'sampling_stride':(1,'未设置'),'max_per_class':(None,'不限'),'sampling_seed':(42,'未设置'),
                        'non_overlapping':(False,'关闭'),'region_method':(None,'关闭'),'erosion_radius':(None,'未设置'),
                        'evaluation_unit':('center_pixel','中心像元')}
            fields_changed(old.get('quality') or {},new.get('quality') or {},
                           {key:title+label for key,label in {'min_mean':'最低均值','min_std':'最低标准差',
                              'max_zero_fraction':'零值比例上限','saturation':'饱和上限'}.items()},
                           {'saturation':(None,'关闭')})
            old = {key:value for key,value in old.items() if key!='quality'}
            new = {key:value for key,value in new.items() if key!='quality'}
            if fields_changed(old,new,fields,defaults):
                changes.append(title+'输入已更新')
        elif old!=new:
            changes.append(title+'输入已更新')

    if previous.get('workspace_selection') and current.get('workspace_selection'):
        before = [r['number'] for r in previous.get('inference_reserve', [])]
        after = [r['number'] for r in current.get('inference_reserve', [])]
        if before != after:
            changes.append('仅推理图片 · ' + ' → '.join('、'.join(map(str, nums)) or '无' for nums in (before, after)))
        def _side_nums(doc, role):
            refs = {row['roi_ref']: row['number'] for row in doc['workspace_selection']}
            return sorted(refs[m['roi_ref']] for m in (doc.get(role) or {}).get('members', []) if m['roi_ref'] in refs)
        before_train, after_train = _side_nums(previous, 'train'), _side_nums(current, 'train')
        before_test, after_test = _side_nums(previous, 'test'), _side_nums(current, 'test')
        if before_test != after_test or before != after:
            fmt = lambda nums: '、'.join(map(str, nums)) if nums else '无'
            if len(before_train) != len(after_train):
                changes.append(f'训练图片数 · {len(before_train)} → {len(after_train)}')
            if len(before_test) != len(after_test):
                changes.append(f'测试图片数 · {len(before_test)} → {len(after_test)}')
            moved_to_train = sorted(set(after_train) - set(before_train))
            moved_to_test = sorted(set(after_test) - set(before_test))
            if moved_to_train:
                changes.append(f'训练集新增 · {fmt(moved_to_train)}')
            if moved_to_test:
                changes.append(f'测试集新增 · {fmt(moved_to_test)}')
            if before_test != after_test:
                changes.append(f'测试图片 · {fmt(before_test)} → {fmt(after_test)}')
    labels = {'name':'实验名称', 'axis':'波长轴', 'classes':'类别映射', 'model':'模型参数',
              'test_usage':'测试用途', 'additional_metrics':'附加指标'}
    for field, title in labels.items():
        if previous.get(field) != current.get(field):
            changes.append(title + '已更新')
    return changes


def grid_intervals(axis):
    from spectrumagent.data.validation import GRID_ERROR
    start, stop, step = (axis.get(key) for key in ('start_nm', 'stop_nm', 'step_nm'))
    if not all(type(v) in (float, int) for v in (start, stop, step)) or not (start < stop and step > 0):
        raise DraftIssue(GRID_ERROR)
    intervals = (stop - start) / step
    if not 1 <= intervals <= 9999 or not np.isclose(intervals, round(intervals), rtol=0, atol=1e-8):
        raise DraftIssue(GRID_ERROR)
    return round(intervals)


def grid_wavelengths(axis):
    count = grid_intervals(axis)
    return axis['start_nm'] + np.arange(count + 1) * axis['step_nm']


def draft_wavelengths(document):
    waves = _unmasked_wavelengths(document)
    if waves is not None and document.get('excluded_ranges_nm'):
        from .schema import retained_bands
        return np.asarray(waves)[retained_bands(waves, document['excluded_ranges_nm'])]
    return waves


def _unmasked_wavelengths(document):
    axis = document.get('axis') or {}
    try:
        if axis.get('kind') == 'grid':
            return grid_wavelengths(axis)
        if axis.get('kind') == 'archived_axis':
            return axis['wavelengths_nm']
        return document.get('wavelengths_nm') if document.get('wavelengths_nm') is not None else saved_native_wavelengths_nm(document)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def step_output_axis(axis, step):
    if step['op'] in ('band_select', 'pca'):
        return None
    if axis is not None and step['op'] == 'band_aggregate':
        try:
            _, centers = aggregate_bins(axis, BandAggregate.model_validate(step))
            return np.asarray(centers)
        except ValueError:
            return None
    return axis


def describe(document, *, wavelengths_nm=None):
    """Human-readable plan; references replace local file locations."""
    lines = ['实验名称：' + document.get('name', '待补充')]
    if document.get('split_id'):
        lines.append('已保存划分：' + document['split_id'] + '，沿用原来的逐图用途与分组。')
        lines.append('ROI 取谱：只在标注区域内选中心，整个邻域须位于同一 ROI 且通过质量筛选。')
        uncovered = document.get('split_test_uncovered', [])
        if uncovered:
            lines.append('划分清单的测试侧未覆盖：' + '、'.join(uncovered) + '。')
    for role, title in (('train', '训练数据'), ('test', '测试数据')):
        spec = document.get(role)
        if not spec:
            lines.append(title + '：待补充')
            continue
        if spec.get('kind') == 'managed_v1':
            lines.append(title + '：已核验受管光谱，按观测记录计算')
            continue
        if spec.get('kind') == 'reserved':
            lines.append(title + '：已隔离，确认训练并完成拟合后才用于评价')
            continue
        if spec.get('kind') == 'npz':
            lines.append(title + '：光谱归档 ' + '、'.join(spec.get('source_refs', [])))
            lines.append('  光谱字段 ' + spec.get('spectra_key', '待补充') + '，标签字段 ' + spec.get('labels_key', '待补充')
                         + '，波长字段 ' + spec.get('wavelengths_key', '待补充')
                         + '（' + ('µm' if spec.get('wavelength_unit') == 'um' else 'nm') + '）')
            if spec.get('groups_key'):
                lines.append('  分组字段 ' + spec['groups_key'])
            stages = {'spectra': '未做空间平均的光谱矩阵', 'neighborhood_mean': '已完成邻域均值的光谱矩阵'}
            lines.append('  输入阶段：' + ('项目光谱表，直接使用已有光谱' if spec.get('csv_group_kind')
                                       else stages.get(spec.get('input_stage'), '待补充')))
        else:
            members = spec.get('members', [])
            count = document.get('split_counts', {}).get('训练' if role == 'train' else '测试', len(members))
            lines.append(title + '：原图与ROI，共 ' + str(count) + ' 个显式配对')
            for member in members:
                lines.append('  ' + member['sample_id'] + '：HDR ' + member['header_ref'] + '，ROI ' + member['roi_ref']
                             + ('，数据 ' + member['data_ref'] if member.get('data_ref') else '')
                             + ('，中心列表 ' + member['centers_ref'] if member.get('centers_ref') else ''))
            lines.append('  波长单位 ' + spec.get('wavelength_unit', '待补充') + '；映射窗口 ' + str(spec.get('mapping_window_nm', '待补充'))
                         + ' nm；最近通道容差 ' + str(spec.get('nearest_tolerance_nm', '待补充')) + ' nm')
            quality = spec.get('quality', {})
            lines.append('  质量筛选：' + '，'.join(key + '=' + str(value) for key, value in quality.items()))
            if spec.get('sampling_stride', 1) > 1 and not any(member.get('centers_ref') for member in members):
                lines.append(f"  采样步长：{spec['sampling_stride']} 像元，行列从图像左上角起按等间距取候选中心")
            if spec.get('max_per_class') is not None:
                lines.append(f"  每类最多抽样 {spec['max_per_class']} 个合格中心，种子 {spec.get('sampling_seed',42)}。实际数量取谱后统计。")
        neighborhood = spec.get('neighborhood')
        spatial = '空间邻域：' + str(neighborhood if neighborhood is not None else '待补充')
        if spec.get('csv_group_kind'):
            from .csv_training import sampling_label
            spatial = '来源取谱：' + sampling_label(spec.get('spectrum')) + '，本步不做空间平均'
        if spec.get('kind') == 'roi_images':
            if spec.get('region_method'):
                spatial = region_description(spec['region_method'], spec.get('erosion_radius', 1))
            elif neighborhood == 1 and spec.get('sampling_stride', 1) == 1:
                spatial = '单像元取谱'
            elif neighborhood and neighborhood > 1 and spec.get('non_overlapping'):
                spatial = f'空间邻域：{neighborhood}×{neighborhood}（各标注区域内互不重叠，能取尽取）'
        lines.append('  ' + spatial + '；评价单位：' + EVALUATION_UNITS.get(spec.get('evaluation_unit'), '待补充'))
    classes = document.get('classes', [])
    if document.get('csv_selection'):
        from .csv_training import training_spectra
        lines.extend(training_spectra(document))
    if document.get('task_type')=='regression':
        lines.append('回归目标：'+(document.get('target_name') or 'y')+' '+(document.get('target_unit') or ''))
    else:
        ordered = sorted(classes, key=lambda item: class_key(item['name']))
        lines.append('类别编号与名称：' + ('、'.join(str(item['label']) + '=' + item['name'] for item in ordered) or '待补充'))
    operations = {'savgol': 'SG', 'l2': 'L2归一化', 'center': '训练集均值中心化', 'standard_scale': '训练集标准化', 'snv': 'SNV', 'pca': 'PCA',
                  'absorbance': '吸光度变换', 'msc': '训练集参考MSC', 'continuum': '连续统去除',
                  'band_select': '训练集特征波段选择'}
    if 'preprocessing' not in document:
        lines.append('预处理：待补充（可明确选择不加步骤）')
    elif not document['preprocessing']:
        lines.append('预处理：不附加步骤')
    steps = document.get('preprocessing', [])
    step_axis = wavelengths_nm
    if step_axis is None and any(step['op'] == 'band_aggregate' for step in steps):
        step_axis = draft_wavelengths(document)
    for index, step in enumerate(steps, 1):
        step_axis = step_output_axis(step_axis, step)
        if step['op'] == 'band_aggregate':
            lines.append(f"预处理第{index}步：" + band_aggregate_text(step, None if step_axis is None else len(step_axis)))
            if step.get('intervals'):
                lines.append('  聚合区间：' + '、'.join(f'{low:g}–{high:g} nm' for low, high in step['intervals']))
            if step.get('start_nm') is not None or step.get('stop_nm') is not None:
                bounds = (f'{step[key]:g} nm' if step.get(key) is not None else '沿用输入轴端点'
                          for key in ('start_nm', 'stop_nm'))
                lines.append('  聚合范围：' + ' 至 '.join(bounds))
            continue
        if step['op'] == 'band_select' and step.get('method') == 'explicit':
            lines.append(f"预处理第{index}步：" + explicit_text(step))
            continue
        parameters = '，'.join(key + '=' + str(value) for key, value in step.items() if key != 'op')
        lines.append(f"预处理第{index}步：" + operations[step['op']] + ('，' + parameters if parameters else ''))
    model = document.get('model', {})
    kind = model.get('kind', 'plsda')
    for operation in (document.get('csv_selection') or {}).get('axis_operations', []):
        if operation['kind'] == 'resample':
            method = '线性' if operation['method'] == 'linear' else '样条'
            lines.append(f"CSV {method}重采样：{operation['start_nm']:g}–{operation['stop_nm']:g} nm，步长 {operation['step_nm']:.8g} nm")
    if grid := document.get('comparison'):
        from .classifiers import MODEL_NAMES
        labels = {'sg1': 'SG 一阶导', 'sg2': 'SG 二阶导', 'snv': 'SNV', 'msc': 'MSC', 'raw': '原谱'}
        lines.append('预处理候选 ' + '、'.join(labels[k] for k in grid['preprocessing'])
                     + ' × ' + '、'.join(MODEL_NAMES[k] for k in grid['models']))
        if len(grid['preprocessing']) * len(grid['models']) > 1:
            lines.append('逐项预检配置。单次训练仅使用首个组合，比较效果需另行确认寻优。')
    if kind == 'lda':
        lines.append('收缩 LDA · lsqr，自动收缩')
    elif kind == 'svm':
        kernel = model.get('kernel', '待补充')
        gamma = f"，gamma {model.get('gamma', 'scale')}" if kernel == 'rbf' else ''
        from .classifiers import SVM_MAX_ITER
        limit = model.get('max_iter', SVM_MAX_ITER)
        iterations = f'，最大迭代 {limit}' if limit != SVM_MAX_ITER else ''
        lines.append(f"SVM：核函数 {kernel}，C {model.get('C', '待补充')}{gamma}，类别权重 {model.get('class_weight') or '无'}{iterations}")
    elif kind == 'cnn1d':
        channels = '、'.join(map(str, model.get('conv_channels', [16, 32])))
        kernels = '、'.join(map(str, model.get('kernel_sizes', [5, 3])))
        lines.append(f"1D-CNN：训练轮数 {model.get('epochs', '待补充')}，学习率 {model.get('learning_rate', 1e-3):g}，"
                     f"卷积通道 {channels}，卷积核宽 {kernels}，Dropout {model.get('dropout', .2):g}，"
                     f"批大小 {model.get('batch_size', 64)}，权重衰减 {model.get('weight_decay', 1e-4):g}，"
                     f"设备 {model.get('device', 'auto')}，类别权重 {model.get('class_weight') or '无'}，"
                     f"随机种子 {model.get('random_state', 42)}")
    elif kind == 'rf':
        lines.append(f"随机森林：树数 {model.get('n_estimators', '待补充')}，最大深度 {model.get('max_depth') or '不限'}，"
                     f"叶节点最少样本 {model.get('min_samples_leaf', 1)}，类别权重 {model.get('class_weight') or '无'}，"
                     f"随机种子 {model.get('random_state', 42)}")
    else:
        if model.get('kind') in ('svr','rfr','plsr'):
            labels = dict(n_components='潜变量', scale='内部缩放', max_iter='最大迭代', tol='容差',
                          kernel='核函数', epsilon='不敏感区间', n_estimators='树数', max_depth='最大深度',
                          min_samples_leaf='叶节点最少样本', random_state='随机种子')
            lines.append(kind.upper()+'：'+'，'.join(f'{labels.get(k,k)} {v}' for k,v in model.items() if k!='kind'))
        else:lines.append('PLS-DA：潜变量 ' + str(model.get('n_components', '待补充')) + '，内部缩放 ' + str(model.get('scale', '待补充'))
                     + '，最大迭代 ' + str(model.get('max_iter', '待补充')) + '，收敛容差 ' + str(model.get('tol', 1e-6)))
    axis = document.get('axis', {})
    if axis.get('kind') == 'grid':
        lines.append(f"目标波长：{axis['start_nm']:g}至{axis['stop_nm']:g} nm，间隔{axis['step_nm']:g} nm")
    elif axis.get('kind') == 'saved_native':
        scope = '项目 CSV 共享' if document.get('csv_selection') else '训练原图共享' if axis.get('train_only') else '原图共享'
        waves = saved_native_wavelengths_nm(document)
        span = f'（{waves[0]:g}–{waves[-1]:g} nm）' if waves is not None and len(waves) else ''
        lines.append(f"目标波长：沿用{scope}的 {len(axis['wavelengths'])} 个波段{span}")
        hint = grid_hint(waves) if waves is not None else ''
        if hint:
            lines.append(hint)
        if axis.get('train_only'):
            lines.append('训练与测试 HDR 波长轴不同。训练侧原生通道可用于探索，正式评价前须指定共同目标网格及映射窗口／容差。')
    elif axis.get('kind') == 'archived_axis':
        lines.append(f"目标波长：沿用归档中的 {len(axis['wavelengths_nm'])} 个波段")
    else:
        lines.append('目标波长：' + ('读取' + ('训练' if axis['role'] == 'train' else '测试') + '归档波长字段并换算为 nm' if axis else '待补充'))
    lines.append('额外指标：' + '、'.join(document.get('additional_metrics', [])))
    if any(m.get('region_split') for m in (document.get('train') or {}).get('members', [])):
        lines.append('同图按完整标注区域留出，测试仅用于探索性验证。')
    if document.get('workspace_selection'):
        lines.append('独立性核验：' + document.get('workspace_audit', {}).get('summary', '数据独立性未验证。'))
        lines.append('测试用途：' + ('不设测试集（仅训练拟合定型，无留出测试评价）' if document.get('test_usage') == 'none'
                     else '独立留出评价' if document.get('test_usage') == 'independent_test'
                     and document.get('workspace_audit', {}).get('eligible') else '开发验证'))
    else:
        lines.append('测试用途：' + {'independent_test': '新的独立测试', 'development_regression': '既有数据开发复现核验',
                                   'none': '不设测试集（仅训练拟合定型，无留出测试评价）'}.get(document.get('test_usage'), '待补充'))
    return '\n'.join(lines)


def _preprocessing_summary_label(text):
    if text.startswith(('波段聚合', '固定波段')):
        return text.partition('：')[0]
    head, _, rest = text.partition('，')
    if not rest:
        return head
    kv = dict(item.split('=', 1) for item in rest.split('，') if '=' in item)
    if head == 'PCA' and 'n_components' in kv:
        return f"PCA({kv['n_components']}维)"
    if head == 'SG':
        parts = []
        if 'window' in kv:
            parts.append(f"w={kv['window']}")
        if 'polyorder' in kv:
            parts.append(f"p={kv['polyorder']}")
        if 'derivative' in kv:
            parts.append(f"d={kv['derivative']}")
        if 'delta_nm' in kv:
            parts.append(f"Δ={kv['delta_nm']}nm")
        if parts:
            return f"SG({', '.join(parts)})"
    if head == '训练集特征波段选择':
        parts = [kv['method']] if 'method' in kv else []
        if kv.get('top_k') not in (None, 'None'):
            parts.append(f"top_k={kv['top_k']}")
        if kv.get('threshold') not in (None, 'None'):
            parts.append(f"阈值={kv['threshold']}")
        if parts:
            return f"{head}({', '.join(parts)})"
    if head == 'SNV' and kv.get('ddof') == '0':
        return 'SNV(ddof=0)'
    if head == '连续统去除' and kv.get('method') == 'endpoints':
        return '连续统去除(endpoints)'
    return head


def field_name(location):
    names = {'name': '实验名称', 'train': '训练数据', 'test': '测试数据', 'paths': '输入源',
             'preprocessing': '预处理步骤', 'model': '模型参数', 'classes': '类别编号与名称',
             'wavelengths_nm': '目标波长（nm）', 'test_usage': '测试用途', 'spectra_key': '光谱字段',
             'labels_key': '标签字段', 'wavelengths_key': '波长字段', 'input_stage': '输入已完成的处理阶段',
             'neighborhood': '空间邻域大小', 'evaluation_unit': '评价单位', 'n_components': '潜变量或PCA分量数',
             'scale': '模型内部缩放', 'max_iter': '最大迭代次数', 'window': '窗口长度',
             'polyorder': '多项式阶数', 'derivative': '导数阶数', 'delta_nm': '波长步长（nm）',
             'band_select': '特征波段选择', 'method': '波段选择方法', 'top_k': '保留波段数', 'threshold': 'VIP 阈值',
             'cnn1d': '1D-CNN', 'epochs': '训练轮数', 'conv_channels': '卷积通道', 'kernel_sizes': '卷积核宽',
             'dropout': 'Dropout', 'batch_size': '批大小', 'learning_rate': '学习率', 'weight_decay': '权重衰减', 'device': '设备',
             'band_aggregate': '波段聚合', 'reducer': '聚合方式',
             'target_bands': '目标波段数', 'width_nm': '波段宽度（nm）', 'intervals': '自定义波段区间',
             'start_nm': '起点波长（nm）', 'stop_nm': '终点波长（nm）',
             'quality': '质量筛选', 'min_mean': '最小均值', 'min_std': '最小标准差',
             'max_zero_fraction': '最大零值比例', 'saturation': '饱和值或明确不筛选',
             'members': '原图与ROI配对', 'mapping_window_nm': '波长映射窗口（nm）',
             'nearest_tolerance_nm': '最近波长通道容差（nm）', 'wavelength_unit': '原始波长单位'}
    if 'band_aggregate' in location:
        names['mode'] = '波段聚合基准'
    return ' → '.join('第' + str(part + 1) + '项' if isinstance(part, int) else names.get(part, str(part))
                      for part in location if part not in {'npz', 'roi_images', 'savgol'}) or '配置'


class TrainingPreflight:
    """Request-local configuration check. No ticket or authority to execute."""

    def __init__(self, dialogue, owner):
        self.dialogue, self.owner = dialogue, owner
        self.state = self.view = None
        self.split_edit = False

    def inspect(self, *, include_changes, expected_revision, expected_record=None):
        self.state = self.dialogue._training_state(self.owner)
        record = self.state[0]
        if not record or record['revision'] != expected_revision or (
                expected_record is not None and record != expected_record):
            if expected_record is None:
                # The save transaction has already returned. A conflicting
                # readback cannot be treated as a rejected, retryable edit.
                raise DataError('WRITE_RESULT_UNKNOWN', '保存后修订已变化，请按请求号核对。')
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '输入或方案已变化，请重新核对。')
        self.view = self.dialogue.view(self.owner, include_changes=include_changes, _state=self.state)
        return dict(self.view)

    def take(self, dialogue, owner, state):
        if self.dialogue is not dialogue or self.owner != owner or self.state != state or self.view is None:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '预检后方案或待办已变化，请重新核对。')
        view, self.view = self.view, None
        return view


class ExperimentDialogue:
    # Keep the scientific dependencies behind the already assembled service.
    describe_plan = staticmethod(describe)
    native_wavelengths = staticmethod(saved_native_wavelengths_nm)
    resume_hint = RESUME_TRAINING

    def __init__(self, service):
        from .session_state import initialize
        self.service, self.database = service, service.paths.database
        with connect_database(self.database) as db:
            initialize(db)
            from . import managed
            managed.initialize(db)
            from .workspace_evidence import initialize as initialize_usage
            initialize_usage(db)
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_group_split (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_pairing_intake (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_pairing (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), report_json TEXT NOT NULL)''')
            if 'replay_id' not in {r[1] for r in db.execute('PRAGMA table_info(experiment_pairing)')}:
                db.execute('ALTER TABLE experiment_pairing ADD COLUMN replay_id TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_selection (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), experiment_id TEXT NOT NULL)''')
            db.execute('BEGIN IMMEDIATE')
            columns = db.execute('PRAGMA table_info(experiment_confirmation)').fetchall()
            migrate = any(row[1] == 'flow' and not row[5] for row in columns)
            if migrate:
                db.execute('ALTER TABLE experiment_confirmation RENAME TO experiment_confirmation_old')
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_confirmation (
                session_id TEXT NOT NULL REFERENCES agent_session(id),
                flow TEXT NOT NULL, revision INTEGER NOT NULL, plan_id TEXT NOT NULL,
                PRIMARY KEY (session_id, flow))''')
            if migrate:
                db.execute('''INSERT INTO experiment_confirmation
                              SELECT session_id, flow, revision, plan_id FROM experiment_confirmation_old''')
                db.execute('DROP TABLE experiment_confirmation_old')
            db.execute("""CREATE TABLE IF NOT EXISTS experiment_wavelength_proposal (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), revision INTEGER NOT NULL,
                document TEXT NOT NULL)""")
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_result_focus (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id),
                flow TEXT NOT NULL, model_id TEXT NOT NULL, run_id TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS experiment_dialogue (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id),
                revision INTEGER NOT NULL DEFAULT 0,
                document_json TEXT NOT NULL DEFAULT '{}',
                sources_json TEXT NOT NULL DEFAULT '{}',
                active INTEGER NOT NULL DEFAULT 1,
                reviewed_revision INTEGER,
                review_turn TEXT,
                review_sources_json TEXT,
                run_status TEXT NOT NULL DEFAULT 'idle',
                experiment_id TEXT)''')
            if 'review_sources_json' not in {row[1] for row in db.execute('PRAGMA table_info(experiment_dialogue)')}:
                db.execute('ALTER TABLE experiment_dialogue ADD COLUMN review_sources_json TEXT')
            columns = {row[1] for row in db.execute('PRAGMA table_info(experiment_dialogue)')}
            for column in ('previous_document_json', 'base_experiment_id'):
                if column not in columns:
                    db.execute(f'ALTER TABLE experiment_dialogue ADD COLUMN {column} TEXT')
        from .tasks import ExperimentTasks
        self.tasks = ExperimentTasks(self)
        from .inference_dialogue import InferenceDialogue
        self.inference = InferenceDialogue(self)
        from .study import StudyService
        self.study = StudyService(self)

    @staticmethod
    def set_confirmation(db, session_id, flow, revision, plan_id):
        db.execute('INSERT OR REPLACE INTO experiment_confirmation VALUES (?,?,?,?)',
                   (session_id, flow, revision, plan_id))

    @staticmethod
    def clear_confirmation(db, session_id, flow=None):
        if flow is None:
            db.execute('DELETE FROM experiment_confirmation WHERE session_id=?', (session_id,))
        else:
            for item in (flow,) if isinstance(flow, str) else flow:
                db.execute('DELETE FROM experiment_confirmation WHERE session_id=? AND flow=?', (session_id, item))

    def confirmations(self, session_id, db=None) -> list[tuple[str, int, str]]:
        if db is None:
            with connect_database(self.database) as connection:
                return self.confirmations(session_id, connection)
        items = [tuple(row) for row in db.execute(
            'SELECT flow, revision, plan_id FROM experiment_confirmation WHERE session_id=? ORDER BY flow',
            (session_id,))]
        return [item for item in items
                if (item[0] != 'experiment' or item == training_confirmation(db, session_id))
                and (item[0] != 'inference' or item == inference_confirmation(db, session_id))]

    def confirmation(self, session_id, flow=None, db=None):
        items = self.confirmations(session_id, db)
        if flow is not None:
            return next((item for item in items if item[0] == flow), None)
        return items[0] if len(items) == 1 else None

    @staticmethod
    def set_focus(db, session_id, flow, model_id, run_id=None):
        db.execute('INSERT OR REPLACE INTO experiment_result_focus VALUES (?,?,?,?)',
                   (session_id, flow, model_id, run_id))

    def focus(self, session_id):
        with connect_database(self.database) as db:
            row = db.execute('SELECT flow,model_id,run_id FROM experiment_result_focus WHERE session_id=?',
                             (session_id,)).fetchone()
        return tuple(row) if row else None

    def _read(self, session_id, db=None):
        if db is None:
            with connect_database(self.database) as connection:
                return self._read(session_id, connection)
        row = db.execute('SELECT revision,document_json,sources_json,active,reviewed_revision,review_turn,run_status,experiment_id,review_sources_json,previous_document_json,base_experiment_id '
                         'FROM experiment_dialogue WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            return None
        result = dict(zip(('revision', 'document', 'sources', 'active', 'reviewed_revision', 'review_turn', 'run_status', 'experiment_id', 'review_sources_json',
                         'previous_document_json', 'base_experiment_id'),
                        (row[0], json.loads(row[1]), json.loads(row[2]), *row[3:])))
        if ((result['document'] or {}).get('train') or {}).get('kind') == 'managed_v1':
            result['managed_owner'] = session_id
        return result

    def verify_centers(self, session_id, preview_id, check, release=None):
        from .center_replay import replay
        with connect_database(self.database) as db:
            row = db.execute('SELECT report_json FROM experiment_pairing WHERE session_id=?', (session_id,)).fetchone()
        if not row:
            raise DataError('CENTER_REPLAY_REQUIRED', '当前会话还没有配对预览。')
        report = json.loads(row[0])
        if self._pairing_id(report) != preview_id:
            raise DataError('PAIRING_PREVIEW_STALE', '配对预览已更新，请使用最新卡片。')
        if release is None:
            if not report.get('manifest_path'):
                raise DataError('CENTER_REPLAY_REQUIRED', '请提供发布目录或附来源清单重新进行配对预览。')
            release = Path(report['manifest_path']).parent
        if not self.service.lock.acquire(blocking=False):
            raise DataError('EXPERIMENT_BUSY', '已有数值任务运行，请在结束后再核验中心取谱。')
        try:
            with connect_database(self.database) as db:
                db.execute('UPDATE experiment_pairing SET replay_id=NULL WHERE session_id=? AND report_json=?',
                           (session_id, row[0]))
            run, stats = replay(report, release, self.service.paths.exports/'center-replays', check)
            with connect_database(self.database) as db:
                if not db.execute('UPDATE experiment_pairing SET replay_id=? WHERE session_id=? AND report_json=?',
                                  (run.name, session_id, row[0])).rowcount:
                    raise DataError('PAIRING_PREVIEW_STALE', '核验期间配对预览已更新，请重新核对。')
        except (OSError, KeyError, ValueError) as error:
            raise DataError('CENTER_REPLAY_FAILED', '中心取谱核验未完成：' + self.redact(session_id, str(error))) from None
        finally:
            self.service.lock.release()
        answer = '中心取谱核验通过。\n' + '\n'.join(
            f"{role}：{s['images']} 幅，{s['exact']}/{s['centers']} 条 X3 逐值一致，标签、波长轴一致。"
            for role, s in stats.items())
        return dict(answer=answer, pairing_preview_id=preview_id, replay_id=run.name, center_action='prepare_training')

    def preview_pairs(self, session_id, fields):
        from uuid import uuid4
        from .pairing import inventory
        report = inventory(fields)
        report['preview_id'] = str(uuid4())
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            report['draft_revision'] = (self._read(session_id, db) or {}).get('revision', 0)
            db.execute('INSERT INTO experiment_pairing(session_id,report_json) VALUES (?,?) ON CONFLICT(session_id) DO UPDATE '
                       'SET report_json=excluded.report_json,replay_id=NULL', (session_id, json.dumps(report, ensure_ascii=False)))
        return report

    @staticmethod
    def _pairing_id(report):
        if 'preview_id' in report:
            return report['preview_id']
        from uuid import NAMESPACE_OID, uuid5
        snapshot = {key: report[key] for key in ('roots', 'pairs', 'issues', 'unused') if key in report}
        return str(uuid5(NAMESPACE_OID, json.dumps(snapshot, sort_keys=True)))

    def pairing_report(self, session_id):
        with connect_database(self.database) as db:
            saved = db.execute('SELECT report_json FROM experiment_pairing WHERE session_id=?',
                               (session_id,)).fetchone()
        if not saved:
            return None
        report = json.loads(saved[0])
        report['preview_id'] = self._pairing_id(report)
        return report

    def pairing_preview_id(self, session_id):
        report = self.pairing_report(session_id)
        return report['preview_id'] if report else None

    def prepare_replay(self, session_id, *, edit=None, preview_id=None, replay_id=None):
        from .center_replay import CLASSES, verified_output
        from spectrumagent.agent.tools.experiments import DraftUpdate
        def binding(db):
            return db.execute('SELECT replay_id,report_json FROM experiment_pairing WHERE session_id=?',
                              (session_id,)).fetchone()
        with connect_database(self.database) as db:
            row = binding(db)
        if not row or not row[0]:
            raise DataError('CENTER_REPLAY_REQUIRED','请先在本会话完成中心取谱核验')
        report = json.loads(row[1])
        if edit and (row[0] != replay_id or self._pairing_id(report) != preview_id
                     or report.get('draft_revision', 0) != edit.revision):
            raise DataError('PAIRING_PREVIEW_STALE', '配对、核验结果或训练草稿已变化，请重新核对。')
        run = self.service.paths.exports/'center-replays'/row[0]
        specs = {}
        for role,title,filename in [('train','训练','训练光谱.npz'),('test','测试','测试V2光谱.npz')]:
            path = run/filename
            verified_output(path, sha256(path))
            self.capture(session_id, f'"{path}"', edit=edit)
            record = self._read(session_id)
            reference = next(ref for ref,value in record['sources'].items() if value == str(path))
            specs[role] = dict(kind='npz',source_refs=[reference],spectra_key='X3',labels_key='y',
                               wavelengths_key='wavelengths_nm',input_stage='neighborhood_mean',
                               neighborhood=3,evaluation_unit='center_pixel')
        revision = record['revision']
        preprocessing = DraftUpdate(expected_revision=revision,
            preprocessing=[dict(op='savgol',window=15,polyorder=2,derivative=2,delta_nm=5.,mode='interp'),
                           dict(op='l2'),dict(op='center')]).preprocessing
        draft = DraftUpdate(expected_revision=revision,reset=True,
            name='五分类中心取谱复现 '+run.name[:8], **specs, axis=dict(kind='archive',role='train'),
            classes=[dict(label=k,name=v) for k,v in CLASSES.items()], test_usage='development_regression',
            model=dict(n_components=12,scale=False,max_iter=1000),additional_metrics=['kappa'])
        # A verified replay seeds a fixed local baseline as one revision. Model
        # tool calls still cannot combine reset with a preprocessing edit.
        def verify(db, document):
            if edit:
                edit.verify_update(db, document)
            if binding(db) != row:
                raise DataError('PAIRING_PREVIEW_STALE', '中心取谱核验已更新，请重新核对。')
        return self.update(session_id, draft.model_copy(update={'preprocessing': preprocessing}),
                           verify=verify, checkpoint=edit.checkpoint_draft if edit else None)['revision']

    def handles(self, session_id, content):
        if HISTORY.search(content):
            return True
        record = self._read(session_id)
        if record and record['run_status'] == 'succeeded' and CONFIRM.fullmatch(content.strip()):
            return True
        if record and (CANCEL.fullmatch(content.strip()) or re.search(r'继续(?:数值)?实验|(?:实验|训练测试)(?:结果|报告)', content)):
            return True
        if record and record['active']:
            # The existing annotation and application-management routes keep working.
            return not re.search(r'标注|超像素|分割|删除数据|查看数据列表|模型设置', content)
        return bool(START.search(content) and (PATHS.search(content) or '数值实验' in content))

    def capture(self, session_id, content, *, pairing=False, expected_sources=None, edit=None, binding=None):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if binding:
                binding.verify_sources(db)
            if edit:
                edit.verify(db)
            db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id,active) VALUES (?,?)', (session_id,int(not pairing)))
            record = self._read(session_id, db)
            paths = (match['quoted'] or match['bare'] for match in PATHS.finditer(content))
            record['sources'] = source_aliases(record['sources'], paths, 'S')
            if expected_sources is not None and record['sources'] != expected_sources:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '本轮输入引用已变化，请重新核对来源。')
            # Source capture and history replay cannot reopen an existing plan.
            active = record['active'] or (not record['document'] and not pairing and
                                         bool(START.search(content) or re.search(r'继续(?:数值)?实验', content)))
            db.execute('UPDATE experiment_dialogue SET sources_json=?,active=? WHERE session_id=?',
                       (json.dumps(record['sources'], ensure_ascii=False), int(active), session_id))
            if edit:
                edit.sources_bound(db)
            if binding:
                binding.sources_bound(db)
        return self.redact(session_id, content)

    def redact(self, session_id, content, *, sources=None):
        if sources is None:
            sources = (self._read(session_id) or {}).get('sources', {})
        for reference, value in sorted(sources.items(), key=lambda pair: -len(pair[1])):
            content = content.replace(json.dumps(value, ensure_ascii=False)[1:-1], reference).replace(value, reference)
        return PATHS.sub('本地输入源', content)

    def _source(self, record, reference):
        value = record['sources'].get(reference)
        if not value:
            raise DraftIssue('输入源引用不存在，请重新提供或明确选择数据')
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.exists():
            raise DraftIssue('输入源不可读，请核对本机文件或目录')
        return path.resolve()

    @staticmethod
    def _archives(path):
        files = archive_files(path)
        if not files:
            raise ValueError('需要 NPZ 或 MAT 文件；原图请显式配对 HDR 与 ROI')
        return files

    def inspect(self, session_id, source_ref):
        record = self._read(session_id)
        try:
            path = self._source(record, source_ref)
            result = {'source_ref': source_ref, 'available': True, 'kind': 'directory' if path.is_dir() else path.suffix.lower().lstrip('.')}
            if path.is_dir() or is_archive_path(path):
                if path.is_dir() and not archive_files(path):
                    from itertools import islice
                    has_hdr = any(entry.is_file() and entry.suffix.lower() == '.hdr'
                                  for entry in islice(path.rglob('*'), 512))
                    if has_hdr:
                        return {
                            'source_ref': source_ref, 'available': False, 'kind': 'envi_directory',
                            'detail': '目录含 ENVI 头文件。推理用 inference 的 experiments.inference_inspect 核对 I 引用，配对训练用 experiment 的 sampling 组。',
                        }
                files = self._archives(path)
                result.update(file_count=len(files), inspected_files=min(3, len(files)), truncated=len(files) > 3)
                for index, file in enumerate(files[:3], 1):
                    archive = inspect_archive(file)
                    fields = archive['fields'][:12]
                    result[f'file_{index}_format'] = archive['format']
                    result[f'file_{index}_keys'] = self.redact(session_id, '、'.join(item['name'] for item in fields))
                    for number, item in enumerate(fields, 1):
                        prefix = f'file_{index}_field_{number}'
                        result[prefix + '_name'] = self.redact(session_id, item['name'])
                        result[prefix + '_shape'] = ' × '.join(map(str, item['shape']))
                        for field in ('dtype', 'is_3d_cube', 'supported', 'note'):
                            result[prefix + '_' + field] = item[field]
            return result
        except DataError as error:
            return {'source_ref': source_ref, 'available': False, 'detail': error.payload.detail}
        except (ValueError, OSError, KeyError, TypeError) as error:
            detail = str(error) if isinstance(error, DiagnosticValueError) else '输入不可读或不是受支持的 NPZ 或 MAT；请核对文件、目录及输入类型'
            return {'source_ref': source_ref, 'available': False, 'detail': detail}

    def source_summary(self, session_id, *, sources=None):
        record = self._read(session_id) if sources is None else {'sources': sources}
        result = {}
        for ref in record['sources']:
            # Capture itself does not read matrices or recursively scan directories.
            try:
                path = self._source(record, ref)
                result[ref] = '目录' if path.is_dir() else path.suffix.lower().lstrip('.')
            except ValueError:
                result[ref] = '不可读'
        return result

    def _axis_wavelengths(self, document, axis):
        kind = axis['kind']
        if kind == 'grid':
            return grid_wavelengths(axis)
        if kind == 'saved_native':
            if (document.get('train') or {}).get('kind') in ('npz', 'managed_v1') and axis.get('declared_unit') == 'nm':
                return np.asarray(axis['wavelengths'])
            unit = (document.get('train') or {}).get('wavelength_unit')
            if not unit:
                raise DraftIssue('部分 HDR 缺少波长单位，请确认原图波长使用 nm 还是 μm')
            if axis['declared_unit'] and unit != axis['declared_unit']:
                raise DraftIssue('原图波长单位与 HDR 声明冲突')
            return np.asarray(axis['wavelengths']) * (1000 if unit == 'um' else 1)
        if kind == 'archived_axis':
            return np.asarray(axis['wavelengths_nm'])
        spec = document.get(axis['role'], {})
        if spec.get('kind') != 'npz' or not spec.get('paths') or not spec.get('wavelengths_key'):
            raise DraftIssue('从 NPZ 或 MAT 读取波长轴需要先明确该角色的数据源与波长字段')
        waves = None
        for path in spec['paths']:
            for file in self._archives(Path(path)):
                key = spec['wavelengths_key']
                current = wavelengths_nm(load_archive_arrays(file, [key])[key], spec.get('wavelength_unit') or 'nm')
                if waves is not None and not np.array_equal(current, waves):
                    raise ValueError('所选输入源的波长轴不一致')
                waves = current
        if waves is None:
            raise DraftIssue('没有找到可读取波长轴的 NPZ 或 MAT 输入。')
        return waves.astype(float)

    def _raw_step(self, document, record, roles, check):
        """Use the original channel spacing, never the spacing of a previous grid."""
        from spectrumagent.data.readers import open_envi
        native = record['document'].get('axis') or {}
        spec = document[roles[0]]
        scale = 1000 if spec.get('wavelength_unit') == 'um' else 1
        if native.get('kind') == 'saved_native' and not native.get('train_only'):
            waves = native.get('source_wavelengths') or native.get('wavelengths')
            if waves and len(waves) > 1:
                return float(np.diff(waves).max()) * scale

        # Only read headers of participating images, never the inference reserve.
        maximum = 0.
        try:
            if document.get('split_id'):
                from .group_split import load_saved_plan, manifest_path
                path = manifest_path(self.service.paths.exports, document['split_id'])
                sides = load_saved_plan(path, document['split_sha256'], verify_test='test' in roles)
                pairs = {(row['hdr'], row['img']) for role in roles
                         for row in sides['训练' if role == 'train' else '测试']}
            else:
                pairs = {(self._source(record, m['header_ref']),
                          self._source(record, m['data_ref']) if m.get('data_ref') else None)
                         for role in roles for m in document[role].get('members', ())}
        except (OSError, ValueError, KeyError, DataError):
            return 0.  # Source validation still runs independently during preflight.
        for header, data in pairs:
            if check:
                check()
            try:
                info = open_envi(header, data, raw=True)
                waves = np.sort(np.asarray(info.wavelengths, dtype=float))
                if waves.size > 1 and np.isfinite(waves).all():
                    maximum = max(maximum, float(np.diff(waves).max()) * scale)
            except (OSError, ValueError, TypeError, DataError):
                continue
        return maximum

    def _fill_grid_mapping(self, document, record, patch, check=None, *, training_only=False):
        axis = document.get('axis') or {}
        step = axis.get('step_nm')
        previous = document.pop('grid_auto_fields', {})
        if axis.get('kind') != 'grid' or type(step) not in (float, int) or not 0 < step < np.inf:
            return
        sides = ('train',) if training_only else ('train', 'test')
        roles = tuple(r for r in sides if (document.get(r) or {}).get('kind') == 'roi_images')
        shared = document.get('workspace_selection') or document.get('split_id')
        # Explicit values pin each field separately, even if equal to its default.
        # Treat unmarked legacy values as manual. A new shared test side inherits train.
        gaps = {}
        for role in roles:
            spec = document[role]
            group = roles if shared else (role,)
            supplied = {k for side in group for k in (patch.get(side) or {})}
            refresh = 'axis' in patch or supplied.intersection({'members', 'wavelength_unit'})
            inherited = previous.get(role, previous.get(group[0], ()))
            for key in ('mapping_window_nm', 'nearest_tolerance_nm'):
                missing = spec.get(key) is None
                if not missing and (key in supplied or key not in inherited):
                    continue
                document.setdefault('grid_auto_fields', {}).setdefault(role, []).append(key)
                if not missing and not refresh:
                    continue
                value = float(step)
                if key == 'nearest_tolerance_nm':
                    if group not in gaps:
                        gaps[group] = self._raw_step(document, record, group, check)
                    half = gaps[group] / 2
                    if half > step:
                        value = max(value, round(half + 1e-4, 4))
                spec[key] = value

    def _fill_sg_delta(self, document, record):
        missing = [step for step in document.get('preprocessing', []) or []
                   if step['op'] == 'savgol' and step.get('delta_nm') is None]
        axis = document.get('axis')
        if not missing or not axis:
            return None
        try:
            axis_inputs = document
            if axis['kind'] == 'archive':
                role = axis['role']
                spec = document.get(role) or {}
                paths = [str(self._source(record, ref)) for ref in spec.get('source_refs', [])]
                axis_inputs = {role: {**spec, 'paths': paths}}
            # A managed CSV already has a canonical nm grid at preparation.
            # The training binding is only attached later by managed.register.
            if (document.get('csv_selection') and axis['kind'] == 'saved_native'
                    and axis.get('declared_unit') == 'nm' and axis['wavelengths'] == document.get('wavelengths_nm')):
                step_axis = np.asarray(axis['wavelengths'], dtype=float)
            else:
                step_axis = self._axis_wavelengths(axis_inputs, axis)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, DataError):
            return None
        excluded = document.get('excluded_ranges_nm', ())
        if excluded:
            from .schema import retained_bands
            step_axis = np.asarray(step_axis)[retained_bands(step_axis, excluded)]
        filled = set()
        for step in document['preprocessing']:
            step_axis = step_output_axis(step_axis, step)
            if step_axis is None:
                break
            if step['op'] != 'savgol' or step.get('delta_nm') is not None:
                continue
            delta = segment_steps(step_axis, excluded)
            if delta.size and np.isfinite(delta).all() and delta[0] > 0 and np.allclose(delta, delta[0], rtol=1e-8, atol=1e-10):
                step['delta_nm'] = float(delta[0])
                filled.add(step['delta_nm'])
        return filled.pop() if len(filled) == 1 else None

    def _config(self, record, *, training_only=False, train_manifest_rows=None, normalize_evaluation=True, metadata_only=False):
        from spectrumagent import projects
        with connect_database(self.database) as db:
            projects.check_document(db, record.get('document') or {})
        document = deepcopy(record['document'])
        document.pop('resume_pending_revision', None)
        if not metadata_only and (document.get('axis') or {}).get('kind') == 'grid':
            # Older, incomplete drafts can be inspected without changing their revision.
            self._fill_grid_mapping(document, record, {}, training_only=training_only)
        document.pop('grid_auto_fields', None)
        comparison = document.pop('comparison', None)
        document.pop('split_preview', None)
        no_test = training_only or (document.get('test_usage') == 'none' and not document.get('test'))
        from . import managed
        if managed.marked(document):
            for rule in reversed((document.get('csv_selection') or {}).get('axis_operations', [])):
                if isinstance(rule, dict) and rule.get('kind') == 'resample' and 'method' in rule:
                    document['resample_method'] = rule['method']
                    break
            try:
                document['train'] = managed.configuration(self.service.paths, record, training_only)
                if document.get('test') and not training_only:
                    # Both roles refer to one immutable split binding. The test
                    # receipt is private and is never a draft or model argument.
                    document['test'] = dict(document['train'], holdout=True)
            except DataError as error:
                raise DraftIssue(error.payload.detail) from None
            document.pop('csv_selection', None)
            document.pop('csv_snapshot', None)
        if csv_selection := document.pop('csv_selection', None):
            for rule in reversed(csv_selection.get('axis_operations', [])):
                if rule['kind'] == 'resample':
                    document['resample_method'] = rule['method']
                    break
            from .csv_training import verify_snapshot
            try:
                # Adoption validates the full configuration after the trial's frozen
                # manifest/partition checks. Never open the held-out archive here.
                from . import csv_usage
                with connect_database(self.database) as db:
                    csv_usage.guard_managed(db, csv_selection['table_id'])
                verify_snapshot(document, record['sources'], training_only=no_test)
                if not no_test and document.get('test_usage') == 'independent_test' and document.get('test'):
                    with connect_database(self.database) as db:
                        csv_usage.check_experiment(db, self, record)
            except DataError as error:
                raise DraftIssue(error.payload.detail) from None
            document.pop('csv_snapshot', None)
        from .workspace_training import region_holdout
        try:
            by_region = region_holdout(document)
        except DataError as error:
            raise DraftIssue(error.payload.detail) from None
        if document.get('workspace_selection'):
            from . import workspace_evidence
            document = workspace_evidence.legacy_sources(document, record['sources'], training_only=training_only)
            try:
                workspace_evidence.check_stamps(record)
                with connect_database(self.database) as db:
                    workspace_evidence.recheck(db, document)
            except DataError as error:
                raise DraftIssue(error.payload.detail) from None
            document['workspace_evidence'] = workspace_evidence.evidence(document)
            document.pop('inference_reserve', None)
            for key in ('workspace_audit', 'mapping_version', 'mapping_receipt', 'isolation_goal',
                        'split_seed', 'development_only'):
                document.pop(key, None)
        selection = document.pop('workspace_selection', None)
        roles = ('train',) if no_test else ('train', 'test')
        if selection:
            from .workspace_audit import identities
            by_ref = {r['roi_ref']: identities(r) for r in selection}
            used = {member['roi_ref'] for role in roles for member in document.get(role, {}).get('members', [])}
            for item in selection:
                if not metadata_only and item['roi_ref'] in used and sha256(self._source(record, item['roi_ref'])) != item['roi_sha256']:
                    raise DraftIssue('已保存的训练区域副本发生变化，请从当前标注重新建立方案。')
        axis = document.pop('axis', None)
        if training_only:
            document.pop('test', None)
            # Study candidates carry their own classifier parameters. Keep the
            # PLS defaults/base parameters for the legacy PLS-only search.
            current_model = document.get('model') or {}
            params = dict(n_components=1, scale=False, max_iter=1000)
            if document.get('task_type')=='regression':
                params['kind']='plsr'
            if current_model.get('kind', 'plsda') in ('plsda','plsr'):
                params.update({key: current_model[key] for key in ('scale', 'max_iter', 'tol')
                               if current_model.get(key) is not None})
            document.update(name=document.get('name') or '训练集寻优', preprocessing=[],
                            model=params, test_usage='development_regression')
            if axis and axis.get('role') == 'test':
                raise DraftIssue('寻优波长轴须来自训练输入或显式网格')
        split_id = document.pop('split_id', None)
        if split_id:
            from .group_split import load_saved_plan, manifest_path
            path = manifest_path(self.service.paths.exports, split_id)
            digest = document.pop('split_sha256')
            document.pop('split_counts')
            document.pop('split_test_uncovered')
            metadata = {}
            try:
                sides = load_saved_plan(path, digest, verify_test=not training_only, metadata=metadata)
            except (OSError, KeyError, TypeError):
                raise DraftIssue('已保存划分或其输入无法读取，请重新检查划分清单') from None
            except ValueError as error:
                raise DraftIssue(str(error)) from None
            if train_manifest_rows is not None:
                train_manifest_rows.extend(sides['训练'])
            expected_labels = {label for rows in sides.values() for row in rows for label in row['labels']}
            if {item['name'] for item in document.get('classes', [])} != expected_labels:
                raise DraftIssue('类别名称须与已保存划分的标注一致')
            document['split_manifest'] = dict(split_id=split_id, sha256=digest, **metadata)
            for role, title in (('train', '训练'), ('test', '测试')):
                if role not in roles:
                    continue
                document[role]['members'] = [
                    dict(header_path=row['hdr'], roi_path=row['annotation'], data_path=row['img'],
                         sample_id=row['sample_id'] or row['hdr'], batch=row['batch']) for row in sides[title]]
        for role in roles:
            spec = document.get(role)
            if not isinstance(spec, dict):
                continue
            if spec.get('kind') == 'npz':
                refs = spec.pop('source_refs', [])
                paths = [self._source(record, ref) for ref in refs]
                archive_root = (self.service.paths.exports / 'archive-splits').resolve()
                for path in paths:
                    if path.is_relative_to(archive_root):
                        from .archive_split import verify_snapshot

                        if path.parent.parent != archive_root or path.name != role + '.npz':
                            raise DraftIssue('请使用切分工具为当前训练或测试侧生成的文件引用。')
                        verify_snapshot(path, None, spec.get('archive_split_manifest_sha256'), self.database)
                spec['paths'] = [str(path) for path in paths]
            elif spec.get('kind') == 'roi_images':
                for member in spec.get('members', []):
                    if selection:
                        values = by_ref[member['roi_ref']]
                        obj = values['object_id']
                        member['sample_id'] = (next(iter(obj)) if len(obj) == 1 and not values['object_id_missing']
                                               else str(self._source(record, member['header_ref'])))
                        member['batch'] = (next(iter(values['batch'])) if len(values['batch']) == 1
                                           and not values['batch_missing'] else None)
                    for key in ('header', 'roi', 'data', 'centers'):
                        ref = member.pop(key + '_ref', None)
                        if ref is not None:
                            member[key + '_path'] = str(self._source(record, ref))
        if training_only and document.get('train'):
            train = document['train']
            if train.get('kind') == 'npz':
                declared = [Path(value) for value in train.get('paths',[])]
                sources = [file.resolve() for value in declared for file in archive_files(value)]
                train['paths'] = [str(file) for file in sources]
            else:
                declared = []
                sources = [Path(member['header_path']) for member in train.get('members',[]) if member.get('header_path')]
            if any(part.casefold()=='7t' for path in sources+declared for part in path.parts):
                raise DraftIssue('训练寻优不能使用 7t 推理目录')
            test = record['document'].get('test') or {}
            if split_id:
                test_paths = [Path(row['hdr']) for row in sides['测试']]
            else:
                refs = (test.get('source_refs',[]) if test.get('kind')=='npz' else
                        [member.get('header_ref') for member in test.get('members',[])])
                test_paths = [Path(record['sources'][ref]) for ref in refs if ref in record['sources']]
            if not by_region and any(path.is_relative_to(other) or other.is_relative_to(path)
                   for path in declared+sources for other in test_paths):
                raise DraftIssue('训练来源与已声明留出集路径交叉，无法在训练集内独立寻优')
        if 'classes' in document:
            entries = document['classes']
            if len({item['label'] for item in entries}) != len(entries):
                raise DraftIssue('类别编号重复')
            document['classes'] = {item['label']: item['name'] for item in entries}
        if axis:
            if axis['kind'] == 'saved_native' and axis.get('train_only') and not no_test:
                raise DraftIssue('训练与测试原图波长轴不同，请设置共同目标波长网格、映射窗口和最近波长容差。')
            if metadata_only and axis['kind'] not in ('saved_native','grid','archived_axis'):
                raise DraftIssue('采用需要原草稿已绑定的物理轴，不能通过读取归档补充。')
            waves = self._axis_wavelengths(document, axis)
            document['wavelengths_nm'] = waves.tolist()
            if axis['kind'] == 'saved_native':
                full = self._axis_wavelengths(document, dict(axis, wavelengths=axis.get('source_wavelengths', axis['wavelengths'])))
                for role in roles:
                    if document.get(role, {}).get('kind') == 'roi_images':
                        document[role].setdefault('mapping_window_nm', float(np.diff(full).min()))
                        document[role].setdefault('nearest_tolerance_nm', 0.)
        # Required scientific choices remain missing; solver tolerances retain the numerical contract defaults.
        for role in roles:
            if document.get(role, {}).get('kind') == 'npz':
                for key in ('labels_key', 'wavelengths_key'):
                    if not document[role].get(key):
                        raise DraftIssue(f'{role}.{key}：请明确归档标签与波长字段，或先检查输入源')
        if training_only and (document.get('train') or {}).get('kind') == 'managed_v1':
            document.update(test=None, test_usage='none')
        elif training_only and 'train' in document:
            document['test'] = deepcopy(document['train'])
            document['test'].pop('max_per_class', None)
            if document.get('test_usage') == 'none':
                document['test_usage'] = 'development_regression'
        elif no_test:
            document['test'] = None
        from .evaluation_definition import normalize_config
        if selection:
            from .sample_evaluation import source_ref
            images = [m for role in roles for m in (document.get(role) or {}).get('members', [])]
            definition = document.get('sample_evaluation') or {}
            if definition.get('mode') != 'MIXED' and not by_region and images and all(m['sample_id'] != m['header_path'] for m in images):
                mapping = {source_ref(m['header_path']): m['sample_id'] for m in images}
                if any(mapping[source_ref(m['header_path'])] != m['sample_id'] for m in images):
                    raise DraftIssue('同一来源有不同的实物声明，请先修正映射。')
                document['sample_evaluation'] = dict(mode='MAPPED', minimum_valid=definition.get('minimum_valid', 100),
                    mapping=[dict(source_ref=k, sample_id=v) for k, v in mapping.items()])
            elif definition.get('mode') in ('MAPPED', 'IMAGE'):
                document.pop('sample_evaluation')
        config=ExperimentConfig.model_validate(document)
        if comparison and not training_only:
            # Check all candidates against the same resolved wavelength axis. No fitting.
            from .schema import Comparison
            waves = config.wavelengths_nm
            steps = segment_steps(waves, config.excluded_ranges_nm)
            delta = float(steps[0]) if len(steps) else None
            for candidate in Comparison.model_validate(comparison).combinations(delta):
                ExperimentConfig.model_validate({**document, **candidate})
        return normalize_config(config, training_only=no_test) if normalize_evaluation else config

    def prepare_paired_baseline(self, session_id, check=None, *, edit=None, preview_id=None):
        from uuid import uuid4
        from spectrumagent.storage import guard
        from .group_split import manifest_path
        from .pairing import can_train, inventory
        from .service import write_json

        with connect_database(self.database) as db:
            saved = db.execute('SELECT report_json FROM experiment_pairing WHERE session_id=?',(session_id,)).fetchone()
        if not saved:
            raise DraftIssue('请先核对训练、测试原图与外部标注目录。')
        report = json.loads(saved[0])
        if preview_id and (self._pairing_id(report) != preview_id or not edit
                           or report.get('draft_revision') != edit.revision):
            raise DataError('PAIRING_PREVIEW_STALE', '配对预览或训练草稿已更新，请重新核对。')
        if not can_train(report):
            raise DraftIssue('需要训练和测试均有成功配对且无异常的预览，请先核对配对异常。')
        identifier = report.get('training_split_id')
        if identifier:
            current = self._read(session_id)
            if current and current['run_status']=='idle' and current['document'].get('split_id')==identifier:
                if edit:
                    with connect_database(self.database) as db:
                        db.execute('BEGIN IMMEDIATE')
                        edit.verify(db)
                        if not current['active'] or self._read(session_id, db) != current:
                            raise DataError('EXPERIMENT_DRAFT_CONFLICT','请重新核对当前配对草稿。')
                        edit.checkpoint_draft(db, current['revision'])
                return current['revision']
            path = manifest_path(self.service.paths.exports, identifier)
            if sha256(path) != report['training_split_sha256']:
                raise DraftIssue('已保存的配对来源清单发生变化，请重新配对。')
        else:
            pairs = report['pairs']
            if any('annotation_sha256' not in row for row in pairs):
                # Previous releases saved filenames and labels only. Verify them again before binding a draft.
                fields = {}
                for role, roots in report['roots'].items():
                    fields[role+'原图'] = list(map(Path, roots))
                    fields[role+'标注'] = sorted({Path(row['annotation']).parent for row in pairs if row['role']==role})
                if report.get('manifest_path'):
                    fields['清单'] = [Path(report['manifest_path'])]
                fresh = inventory(fields)
                def identities(rows):
                    return sorted((r['role'],r['hdr'],r['annotation'],r['labels'],r['regions']) for r in rows)
                if not can_train(fresh) or identities(fresh['pairs']) != identities(pairs):
                    raise DraftIssue('重新核验旧预览时发现来源或标注已变化，请重新预览。')
                pairs = fresh['pairs']
            rows = []
            for pair in pairs:
                img = Path(pair['img'])
                stat = img.stat()
                if (stat.st_size != pair['img_bytes'] or stat.st_mtime_ns != pair['img_mtime_ns']
                        or sha256(pair['hdr']) != pair['hdr_sha256'] or sha256(pair['annotation']) != pair['annotation_sha256']):
                    raise DraftIssue('原图或标注自配对后已变化，请重新预览。')
                img_hash = sha256(img,check)
                after = img.stat()
                if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                    raise DraftIssue('生成来源清单期间 IMG 有变化，请重新配对。')
                rows.append(dict(pair,split=pair['role'],group=pair['sample_id'] or pair['hdr'],img_sha256=img_hash))
            identifier = str(uuid4())
            path = manifest_path(self.service.paths.exports, identifier)
            guard.mkdir(path.parent,parents=True,exist_ok=True)
            write_json(path,dict(schema_version=1,split_id=identifier,source_kind='explicit_pairs',
                                 group_by='sample',one_image_one_sample=False,rows=rows))
            report.update(training_split_id=identifier,training_split_sha256=sha256(path))
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                if edit:
                    edit.verify(db)
                if not db.execute('UPDATE experiment_pairing SET report_json=? WHERE session_id=? AND report_json=?',
                                  (json.dumps(report,ensure_ascii=False),session_id,saved[0])).rowcount:
                    raise DraftIssue('配对预览已更新，请重新查看当前配对。')
        return self.prepare_split_baseline(session_id, f'"{path}"', paired=True, edit=edit,
                                           pairing_report=report)

    def prepare_split_baseline(self, session_id, location, *, paired=False, saved_id=None, edit=None,
                               pairing_report=None):
        from .group_split import baseline_draft
        document = baseline_draft(self, session_id, location, PATHS, expected_saved_id=saved_id)
        if paired:
            document['name'] = '显式配对 PLS-DA 基线 ' + document['split_id'][:8]
        if self.tasks.active(session_id):
            raise DataError('EXPERIMENT_BUSY', '实验已提交，暂不能新建基线方案')
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if edit:
                edit.verify(db)
            if pairing_report:
                row = db.execute('SELECT report_json FROM experiment_pairing WHERE session_id=?',
                                 (session_id,)).fetchone()
                if not row or json.loads(row[0]) != pairing_report:
                    raise DraftIssue('配对预览已更新，请重新查看当前配对。')
            db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)', (session_id,))
            if self._read(session_id, db)['run_status'] == 'running':
                raise DataError('EXPERIMENT_BUSY', '本次实验正在运行，暂不能新建基线方案')
            db.execute("UPDATE experiment_dialogue SET document_json=?,revision=revision+1,reviewed_revision=NULL,"
                       "review_turn=NULL,review_sources_json=NULL,run_status='idle',experiment_id=NULL,active=1,"
                       "previous_document_json=NULL,base_experiment_id=NULL WHERE session_id=?",
                       (json.dumps(document, ensure_ascii=False, allow_nan=False), session_id))
            self.clear_confirmation(db, session_id, ('experiment', 'study'))
            revision = self._read(session_id, db)['revision']
            if edit:
                edit.checkpoint_draft(db, revision)
            return revision

    def resolve_resume_target(self, session_id, record, *, archive_id=None, expected_revision=None,
                              focus=None, selected=None, study_only=False):
        """Resolve which training draft or archive to resume without letting viewer focus veto same-origin plans."""
        focus = self.focus(session_id) if focus is None else focus
        selected = self.selected(session_id) if selected is None else selected
        has_doc = bool(record and record.get('document'))
        editable = training_editable(record) if has_doc else False
        draft_archive = (record.get('experiment_id') or record.get('base_experiment_id')) if has_doc else None

        if archive_id:
            if expected_revision is not None and (
                    not has_doc or record['revision'] != expected_revision or draft_archive != archive_id):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '指定归档与训练修订不一致，请核对当前训练方案或历史归档。')
            if (not study_only and has_doc and record.get('experiment_id') == archive_id
                    and record.get('run_status') == 'succeeded'):
                return 'draft', archive_id
            return 'archive', archive_id

        if expected_revision is not None:
            if not has_doc or record['revision'] != expected_revision:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '指定训练修订与当前会话记录不一致，请核对当前训练方案或历史归档。')
            return 'draft', draft_archive

        if has_doc and editable and not study_only:
            return 'draft', draft_archive

        if has_doc:
            if record['run_status'] == 'idle':
                if focus and focus[0] == 'inference' and focus[1] != draft_archive:
                    archive_note = f'（归档 {draft_archive[:8]}）' if draft_archive else ''
                    raise DataError(
                        'OPERATION_NOT_AUTHORIZED',
                        f'当前查看的推理模型为 {focus[1][:8]}，与原训练方案（修订 {record["revision"]}{archive_note}）不同。'
                        '请明确要恢复原训练方案（可指定修订号），还是以该模型归档为起点新建训练方案。',
                    )
                return 'draft', draft_archive
            if focus and focus[0] == 'inference':
                if draft_archive and focus[1] == draft_archive:
                    return ('archive', draft_archive) if study_only else ('draft', draft_archive)
                archive_note = f'，归档 {draft_archive[:8]}' if draft_archive else ''
                raise DataError(
                    'OPERATION_NOT_AUTHORIZED',
                    f'当前查看的推理模型为 {focus[1][:8]}，与本会话原训练方案（修订 {record["revision"]}{archive_note}）不同。'
                    '请明确要恢复原训练方案（可指定修订号），还是以该模型归档为起点新建训练方案。',
                )
            if focus and focus[0] == 'experiment':
                if not study_only and focus[1] == record.get('experiment_id'):
                    return 'draft', focus[1]
                return 'archive', focus[1]
            if selected and record.get('experiment_id') and selected != record.get('experiment_id'):
                return 'archive', selected
            if study_only and draft_archive:
                return 'archive', draft_archive
            return 'draft', draft_archive

        if focus and focus[0] == 'experiment':
            return 'archive', focus[1]
        if focus and focus[0] == 'inference':
            if selected and selected == focus[1]:
                return 'archive', selected
            if selected and selected != focus[1]:
                raise DataError(
                    'OPERATION_NOT_AUTHORIZED',
                    f'当前查看的推理模型（{focus[1][:8]}）与本会话所选训练归档（{selected[:8]}）不同，请明确指定要恢复的归档编号。',
                )
            raise DataError(
                'EXPERIMENT_DRAFT_REQUIRED',
                '当前会话没有可恢复的训练方案。请新建训练方案，或明确指定要恢复的历史训练归档编号。',
            )
        if selected:
            return 'archive', selected
        raise DataError('EXPERIMENT_DRAFT_REQUIRED', '请先提供训练和测试数据，或选择一项已有实验作为起点。')

    def _verify_archive(self, model_id, *, study_only=False):
        from .service import read_json
        try:
            if study_only:
                self.service.get(model_id)
                return read_json(self.service.folder(model_id) / 'config.json')
            result = self.service.get(model_id)
        except DataError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise DataError('EXPERIMENT_ARTIFACT_CHANGED', '归档文件损坏或不完整，无法恢复为训练方案。') from error
        if not isinstance(result, dict):
            raise DataError('EXPERIMENT_ARTIFACT_CHANGED', '归档文件损坏或不完整，无法恢复为训练方案。')
        if result.get('status') == 'succeeded' and 'config' not in result:
            raise DataError('EXPERIMENT_ARTIFACT_CHANGED', '归档缺少有效配置，无法恢复为训练方案。')
        return deepcopy(result.get('config')) if 'config' in result else None

    def _resumed_training(self, session_id, record, *, archive_id=None, expected_revision=None, study_only=False, archive_config=None):
        if self.tasks.active(session_id) or self.study.has_active(session_id):
            raise DataError('EXPERIMENT_BUSY', '实验已提交，请在当前训练结束后修改方案。')
        mode, model_id = self.resolve_resume_target(
            session_id, record, archive_id=archive_id, expected_revision=expected_revision, study_only=study_only)
        if mode == 'draft':
            if model_id and (archive_id or record.get('run_status') == 'succeeded'):
                self._verify_archive(model_id, study_only=False)
            base = record['base_experiment_id'] if record['run_status'] == 'idle' else (record['experiment_id'] or record['base_experiment_id'])
            return {**record, 'active': 1, 'base_experiment_id': base}
        document = self._verify_archive(model_id, study_only=study_only)
        if not isinstance(document, dict) or 'wavelengths_nm' not in document or 'train' not in document:
            raise DataError('EXPERIMENT_ARTIFACT_CHANGED', '归档文件损坏或不完整，无法恢复为训练方案。')
        if archive_config is not None and document != archive_config:
            raise DataError('EXPERIMENT_ARTIFACT_CHANGED','归档配置已变化，请重新选择')
        if document['train']['kind'] == 'managed_v1':
            checked = self.service.archive.managed_evidence(model_id)
            message = ('训练快照与本机归档证据已核验。' if checked['status'] == 'verified'
                       else '缺少完整的受管快照证明。')
            raise DraftIssue(message + '此归档只读，不能恢复执行或复用原确认。')
        document.pop('training_sampling',None)
        declared = self.service.sample_evaluations.declared(model_id)
        if declared is not None and not document.get('workspace_evidence'):
            document['sample_evaluation'] = declared
        stored_split = document.pop('split_manifest', None)
        waves = document.pop('wavelengths_nm')
        waves = document.pop('unmasked_wavelengths_nm', None) or waves
        document.update(axis={'kind':'archived_axis', 'wavelengths_nm':waves},
                        classes=[{'label':int(key), 'name':name} for key,name in document['classes'].items()])
        if stored_split:
            from .group_split import load_saved_plan, manifest_path
            sides = load_saved_plan(manifest_path(self.service.paths.exports, stored_split['split_id']), stored_split['sha256'],
                                    verify_test=not study_only)
            document.update(split_id=stored_split['split_id'], split_sha256=stored_split['sha256'],
                            split_counts={title:len(rows) for title,rows in sides.items()},
                            split_test_uncovered=sorted({item['name'] for item in document['classes']} -
                                                        {label for row in sides['测试'] for label in row['labels']}))
        sources = {}
        def reference(path):
            if path not in sources:
                sources[path] = 'S'+str(len(sources)+1)
            return sources[path]
        for role in ('train', 'test'):
            spec = document.get(role)
            if not spec:
                continue
            if spec['kind'] == 'npz':
                spec['source_refs'] = [reference(path) for path in spec.pop('paths')]
            elif stored_split:
                spec.pop('members')
            else:
                for member in spec['members']:
                    for field in ('header','data','roi','centers'):
                        value = member.pop(field+'_path', None)
                        if value:
                            member[field+'_ref'] = reference(value)
        if document.get('workspace_evidence'):
            from . import workspace_evidence, workspace_audit
            workspace_evidence.restore(document, {ref: path for path, ref in sources.items()})
            with connect_database(self.database) as db:
                usage = document.get('test_usage')
                report = workspace_audit.refresh(document, exposed=workspace_evidence.history(db, document))
                if usage and report['band_tuned']:
                    # Restore the saved intent for inspection. Execution requires a valid new review.
                    document['test_usage'] = usage
        elif (not stored_split and (document.get('train') or {}).get('kind') == 'roi_images'
              and (document.get('test') is None or document['test'].get('kind') == 'roi_images')):
            from .workspace_training import restore_selection
            from .workspace_audit import refresh
            legacy = restore_selection(self, dict(document=document, base_experiment_id=model_id,
                                       sources={ref: path for path, ref in sources.items()}), training_only=study_only)
            if legacy:
                document['workspace_selection'] = legacy
                refresh(document)
        revision = (record['revision'] if record else 0) + 1
        if study_only:
            # Loading an archive solely for a search does not count as editing it.
            document['resume_pending_revision'] = revision
        return dict(revision=revision, document=document,
                    sources={ref: path for path, ref in sources.items()}, active=1, reviewed_revision=None,
                    review_turn=None, run_status='idle', experiment_id=None, review_sources_json=None,
                    previous_document_json=None, base_experiment_id=model_id)

    def _save_resumed_training(self, db, session_id, previous, record):
        current = self._read(session_id, db)
        if current != previous:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '草稿已更新，请重新选择要修改的实验。',
                            latest_revision=current['revision'] if current else 0,
                            reason_code='draft_revision_changed')
        doc = record['document']
        if doc.get('workspace_selection') and doc.get('test_usage') == 'independent_test':
            from .workspace_evidence import history
            fresh = history(db, doc)
            expected = doc.get('workspace_audit', {}).get('use_binding')
            if fresh.binding != expected and fresh.tuned:
                raise DataError('INVALID_SPLIT', '恢复期间波段使用或分组已变化，请重新打开并核对测试用途。',
                                reason_code='test_eligibility_changed')
        if previous and record['revision'] == previous['revision']:
            db.execute('UPDATE experiment_dialogue SET active=1,base_experiment_id=? WHERE session_id=?',
                       (record['base_experiment_id'], session_id))
            return
        db.execute('INSERT OR IGNORE INTO experiment_dialogue(session_id) VALUES (?)', (session_id,))
        db.execute("UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=?,active=1,"
                   "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,run_status='idle',"
                   "experiment_id=NULL,previous_document_json=NULL,base_experiment_id=? WHERE session_id=?",
                   (json.dumps(record['document'], ensure_ascii=False), json.dumps(record['sources'], ensure_ascii=False),
                    record['revision'], record['base_experiment_id'], session_id))
        self.clear_confirmation(db, session_id, ('experiment', 'study'))

    @staticmethod
    def _check_training_change(db, session_id):
        from .admission import Submission
        Submission.capture(db, session_id, 'experiment', draft=True).check_session(db)
        if db.execute("""SELECT 1 FROM experiment_task WHERE session_id=? AND status IN ('queued','running')
                         UNION ALL SELECT 1 FROM study_task WHERE session_id=? AND status IN ('queued','running')""",
                      (session_id, session_id)).fetchone():
            raise DataError('EXPERIMENT_BUSY', '训练或寻优尚未结束，请先查看任务卡。')

    def resume_training(self, session_id, *, archive_id=None, study_only=False, require_edit=False, summary=None,
                        expected_revision=None, on_copy=None, archive_config=None, verify=None):
        state = self._training_state(session_id)
        previous, claimed, preview, _ = state
        if on_copy and (not archive_id or any(state)):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT','会话已有训练方案或待办，请保留原方案并另建会话',
                            reason_code='draft_session_occupied')
        if expected_revision is not None and (not previous or previous['revision'] != expected_revision):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练修订已变化，请核对当前方案。')
        record = self._resumed_training(session_id, previous, archive_id=archive_id,
                                        expected_revision=expected_revision, study_only=study_only,
                                        archive_config=archive_config)
        if verify:
            # Compare the resolved target before adding the pending-edit flag.
            resolved = deepcopy(record)
        needs_edit = require_edit and record['base_experiment_id'] and (
            not previous or previous['run_status'] == 'succeeded' or previous['revision'] != record['revision'])
        if needs_edit:
            record['document'] = {**record['document'], 'resume_pending_revision': record['revision']}
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._check_training_change(db, session_id)
            if self._training_state(session_id, db) != state:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练方案或寻优预览已更新，请重新核对。')
            if verify:
                verify(db, resolved)
            if on_copy:
                on_copy(db,record)
            self._save_resumed_training(db, session_id, previous, record)
            invalidated = bool(require_edit and preview and self.study.discard_preview(db, session_id))
            if not claimed and record['run_status'] == 'idle':
                db.execute('''UPDATE experiment_dialogue SET reviewed_revision=NULL,review_turn=NULL,
                              review_sources_json=NULL WHERE session_id=?''', (session_id,))
            self.clear_confirmation(db, session_id, 'experiment')
            if needs_edit and previous and previous['revision'] == record['revision']:
                db.execute('UPDATE experiment_dialogue SET document_json=? WHERE session_id=?',
                           (json.dumps(record['document'], ensure_ascii=False), session_id))
        if summary is not None:
            summary.update(revision=record['revision'], study_preview_invalidated=invalidated, draft_changed=False)
        return record['base_experiment_id']

    def _training_state(self, session_id, db=None):
        if db is None:
            with connect_database(self.database) as connection:
                connection.execute('BEGIN')
                return self._training_state(session_id, connection)
        record = self._read(session_id, db)
        claimed = bool(record and db.execute(
            'SELECT 1 FROM experiment_task WHERE session_id=? AND revision=?',
            (session_id, record['revision'])).fetchone())
        preview = self.study._active_preview(session_id, db)
        return record, claimed, preview, training_confirmation(db, session_id)

    def view(self, session_id, *, include_changes=True, _state=None):
        record, claimed, preview, confirmed = _state or self._training_state(session_id)
        if record is None:
            raise DataError('EXPERIMENT_DRAFT_REQUIRED', '请先提供本次训练测试的输入或发起数值实验')
        awaiting_edit = record['document'].get('resume_pending_revision') == record['revision']
        editable = training_reviewable(active=record['active'], status=record['run_status'],
                                       claimed=claimed, preview=False, awaiting_edit=awaiting_edit)
        reviewable = editable and not preview
        issues, config = [], None
        try:
            config = self._config(record)
        except ValidationError as error:
            for item in error.errors(include_input=False, include_url=False):
                detail = '尚未提供' if item['type'] == 'missing' else item['msg'].removeprefix('Value error, ')
                if 'band_select' in item['loc']:
                    detail = re.sub(r'\b(?:top_k|threshold|n_components)\b', lambda match: field_name((match[0],)), detail)
                issues.append(field_name(item['loc']) + '：' + detail)
        except DraftIssue as error:
            issues = [str(error)]
        except (ValueError, OSError, KeyError, TypeError):
            # Never include exception strings from file readers in model context.
            issues = ['数据源、类别映射或波长轴尚未明确或不合法；请检查输入字段、波长网格和源引用']
        can_study = False
        train_config = None
        try:
            train_config = self._config(record, training_only=True)
            can_study = editable or (awaiting_edit and training_editable(record))
        except DataError as error:
            if error.code != 'INVALID_SPLIT':
                raise
        except (ValidationError, DraftIssue, ValueError, OSError, KeyError, TypeError):
            pass
        shown = deepcopy(record['document'])
        if shown.get('workspace_selection'):
            from .workspace_audit import refresh
            from .workspace_evidence import history
            with connect_database(self.database) as db:
                refresh(shown, exposed=history(db, shown))
        if config is not None:
            shown['preprocessing'] = [step.model_dump() for step in config.preprocessing]
            shown['model'] = config.model.model_dump()
            for role in ('train', 'test'):
                spec = getattr(config, role)
                if spec is None:
                    continue
                shown[role]['evaluation_unit'] = spec.evaluation_unit
                if spec.kind == 'roi_images' and (shown.get('split_id') or (shown.get('axis') or {}).get('kind') == 'grid'):
                    shown[role].update(mapping_window_nm=spec.mapping_window_nm, nearest_tolerance_nm=spec.nearest_tolerance_nm)
        display_config = config or train_config
        plan = describe(shown, wavelengths_nm=display_config.wavelengths_nm if display_config is not None else None)
        if shown.get('excluded_ranges_nm'):
            kept = total = None
            if display_config and display_config.unmasked_wavelengths_nm:
                kept, total = len(display_config.wavelengths_nm), len(display_config.unmasked_wavelengths_nm)
            plan += '\n' + exclusion_summary(shown['excluded_ranges_nm'], kept, total)
        if record['base_experiment_id']:
            plan = '基于归档实验 ' + record['base_experiment_id'] + ' 修改。\n' + plan
        previous = record['previous_document_json']
        changes = draft_changes(json.loads(previous) if previous else None, record['document'])
        if include_changes and changes and not awaiting_edit:
            plan += '\n本轮变更\n' + '\n'.join('• '+change for change in changes)
        if config is not None:
            waves = config.wavelengths_nm
            if config.sample_evaluation:
                from .sample_evaluation import FIXED_COHORT_SCORING
                fixed = config.train.kind == 'managed_v1' or (config.study_selection and config.study_selection.scoring == FIXED_COHORT_SCORING)
                tie = '平票保留并计识别失败' if fixed else '平票排除'
                plan += f'\n实物评价定义为 {config.sample_evaluation.mode}，有效观测阈值 {config.sample_evaluation.minimum_valid}，真值唯一，合并观测投票，{tie}。'
            if config.split_manifest and config.split_manifest.one_image_one_sample:
                plan += '\n实物口径：用户声明每幅图对应独立实物。'
            plan += f'\n已核验目标波长：{len(waves)}个，{waves[0]:g}至{waves[-1]:g} nm。'
            plan += ('\n仅训练拟合定型（无留出测试集）；将输出训练集拟合指标与归档模型，可供后续推理使用。'
                     if config.test is None else
                     '\n输出回归预测值、实测对照与残差，分别报告训练拟合和测试指标。' if config.task_type=='regression' else
                     '\n默认输出准确率、宏平均precision/recall/F1、各类指标、混淆矩阵、分类均值与标准差曲线。')
            plan += '\n'+SCORE_NOTES[SCORE_DEFINITIONS[config.model.kind]]+' 拟合型预处理仅使用训练集。'
        if issues:
            question = '请补充或修正：\n' + '\n'.join('• ' + item for item in issues[:16])
            if can_study and shown.get('workspace_selection') and not shown.get('test'):
                question = ('尚未指定测试集。建议先留出测试组，参与寻优的数据以后只能作开发验证。'
                            '正式训练前可按下方编号指定，例如“将第2、4张设为测试，其余用于训练”。')
            if can_study and shown.get('csv_selection') and not shown.get('test'):
                question = ('尚未划分测试集。可按比例、编号留出测试集，或明确不设测试集。也可先发起 Study，'
                            '但随后从同一表划出的测试只作开发复现核验。')
            if shown.get('split_id') and not shown.get('axis'):
                question += '\n原图没有可直接共用的已确认波长轴。请给出原图波长单位及目标波长网格（起止 nm、步长）。映射窗口及最近通道容差自动推导，可手动覆盖。'
        else:
            question = CONFIRM_TRAINING if confirmed else '请先重新审阅训练方案，核对输入和划分后再确认训练。'
        if not record['active'] and record['run_status'] == 'idle' and not claimed:
            question = RESUME_TRAINING
        elif awaiting_edit:
            source = record['base_experiment_id']
            question = ('已切回训练方案编辑（原归档结果保留）。'
                        + (f'原实验 {source[:8]} 已完成。' if source else '')
                        + '恢复后尚未修改。可查看原结果，或修改预处理、模型等设置生成新修订后再确认训练。')
        elif record['run_status'] != 'idle':
            question = {'succeeded': '本方案已经完成，可查询实验结果；如需重新实验，请明确新建实验。',
                        'running': '本方案已提交，尚无已核验终态；不会自动重复训练。',
                        'cancelled': '本方案已取消，已完成产物保留；请修改方案或明确新建实验后重新确认。',
                        'failed': '上次提交失败。可查询实验结果、修改参数，或明确新建实验后重新核对方案。'}[record['run_status']]
        elif claimed:
            question = '本修订已有训练任务，请查询原任务。修改方案后可重新审阅。'
        elif preview:
            question = '当前有待确认的寻优方案。请先处理寻优预览，或回到训练方案编辑。'
        can_review = bool(config is not None and reviewable)
        can_run = can_review and confirmed is not None
        return {'revision': record['revision'], 'active': bool(record['active']),
                'status': 'needs_confirmation' if can_run else 'needs_review' if can_review else 'needs_input',
                'plan': self.redact(session_id, plan), 'question': self.redact(session_id, question),
                'missing_count': len(issues), 'can_review': can_review, 'can_run': can_run,
                'review_token': confirmed[2] if can_run else None,
                'run_status': record['run_status'], 'experiment_id': record['experiment_id'], 'can_study': can_study}

    def workspace_selection(self, session_id, *, document=None):
        if document is None:
            document = (self._read(session_id) or {}).get('document') or {}
        rows = document.get('workspace_selection') or []
        if not rows:
            return []
        partitions = {m['roi_ref']: m['region_split'] for m in document.get('train', {}).get('members', [])
                      if m.get('region_split')}
        if partitions:
            selection = [dict(number=r['number'], class_counts=r['counts'], role='region_split',
                         regions=p['total'], test_regions=len(p['test_ids']), **({'spatial': p['spatial']} if p.get('spatial') else {'seed': p['seed']}))
                    for r in rows for p in [partitions[r['roi_ref']]]]
        else:
            test_refs = {item['roi_ref'] for item in (document.get('test') or {}).get('members', [])}
            selection = [{'number': item['number'], 'class_counts': item['counts'],
                          'role': 'test' if item['roi_ref'] in test_refs else 'train'} for item in rows]
        selection.extend(dict(number=r['number'], class_counts=r['counts'], role='inference')
                         for r in document.get('inference_reserve', []))
        return sorted(selection, key=lambda item: item['number'])

    def _saved_sides(self, document, session_id):
        if document.get('workspace_selection'):
            from .workspace_training import sides
            record = self._read(session_id)
            if not record or record['document'] != document:
                raise DraftIssue('当前工作台训练来源已更新，请重新查看方案。')
            return {'训练': sides(document, record['sources'])['训练']}
        from .group_split import load_saved_plan, manifest_path
        path = manifest_path(self.service.paths.exports, document['split_id'])
        return load_saved_plan(path, document['split_sha256'])

    def draft_presentation(self, session_id, view, check=None):
        from . import wavelength_proposal as wavelength
        from .study import group_kind, roi_group_support
        record, claimed, preview, confirmed = self._training_state(session_id)
        if not record or record['revision'] != view['revision']:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请重新审阅当前修订。')
        ready = bool(view['can_run'] and confirmed and confirmed[2] == view.get('review_token'))
        stale = view['can_run'] and not ready
        if not record['active'] and record['run_status'] == 'idle' and not claimed:
            view.update(active=False, can_run=False, can_review=False, can_study=False, status='needs_input',
                        review_token=None, question=RESUME_TRAINING)
        elif stale:
            view.update(can_run=False, can_review=False, can_study=False, status='needs_input',
                        review_token=None, question='原审阅已失效，请重新查看当前方案。')
        document = record['document']
        axis = document.get('axis') or {}
        counts = document.get('split_counts')
        train = document.get('train') or {}
        unit = '标注区域' if train.get('region_method') else '中心像元'
        summary = []
        pictures = []
        workspace_notes = ''
        csv = document.get('csv_selection')
        if csv:
            shown_managed = (document.get('train') or {}).get('kind') == 'managed_v1'
            sizes = csv['split_counts']
            groups = csv.get('split_group_counts') or {}
            def size(role):
                return f"{sizes[role]} 行" + (f" · {groups[role]} 组" if role in groups else '')
            summary.append(f"训练表：{csv['table_name']} · {size('train')} · {csv['table_id'][:8]}")
            if 'test' in sizes:
                from .csv_training import reviewed_split_method
                method = {'external_table': '另一张表', 'specified_groups': '同表指定分组留出',
                          'class_tail': '同表按类尾部留出', 'stratified': '同表分层随机留出',
                          'random': '同表随机留出', 'same_table': '同表留出'}.get(reviewed_split_method(csv))
                source = csv.get('test_table_name') or csv.get('test_table_id') or ''
                summary.append('测试：' + ' · '.join(filter(None, (source, method or '划分方式未记录', size('test'),
                                                           (csv.get('test_table_id') or '')[:8]))))
            else:
                summary.append('不设测试集' if document.get('test_usage') == 'none' else '测试待划分')
            from .csv_training import training_spectra
            spectra = training_spectra(document)
            if len(spectra) == 2 and spectra[0][2:] == spectra[1][2:]:
                spectra = ['训练与' + spectra[1]]
            summary.extend(spectra)
            summary.append(document['notes'])
            if document.get('task_type') != 'regression':
                summary.append(('训练类别：' if shown_managed else '原表类别：')+'、'.join(f'{name} {count} 行' for name,count in csv['class_counts'].items()))
            pictures = [f"第 {item['number']} 组 · {item['name']} · " + '、'.join(
                f'{name} {count} 行' for name,count in item['counts'].items()) for item in csv['groups']]
        if document.get('workspace_selection'):
            workspace_notes = document.get('notes', '')
            pictures = [f"第 {item['number']} 张 · {item['name']} · " + '、'.join(
                f'{name} {count} 像元' for name, count in item['counts'].items()) for item in document['workspace_selection']]
        if counts:
            summary.append(f"训练 {counts['训练']} 幅 · 测试 {counts['测试']} 幅 · {len(document.get('classes', []))} 类 · 按{unit}评价")
        elif not csv:
            sizes = []
            for key, title in (('train','训练'), ('test','测试')):
                spec = document.get(key) or {}
                if spec.get('kind') == 'roi_images' and spec.get('members'):
                    sizes.append(f"{title} {len(spec['members'])} 幅")
                elif spec.get('kind') == 'npz' and spec.get('source_refs'):
                    sizes.append(f"{title} {len(spec['source_refs'])} 个光谱归档来源")
                elif key == 'test' and pictures:
                    sizes.append('不设测试集' if document.get('test_usage') == 'none' else '测试待划分')
            if sizes:
                summary.append(' · '.join(sizes))
        detail = document.get('split_preview')
        if document.get('task_type')=='regression':
            summary.append('连续回归 · '+(document.get('target_name') or 'y')+' '+(document.get('target_unit') or ''))
            for role,title in [('train','训练'),('test','测试')]:
                if detail and role+'_range' in detail:
                    summary.append(f"{title} {detail[role+'_total']} 条 · 目标范围 {detail[role+'_range']}")
        workspace = bool(document.get('workspace_selection'))
        partitions = [m['region_split'] for m in document.get('train', {}).get('members', []) if m.get('region_split')]
        if partitions:
            original_numbers = {r['roi_ref']:r['number'] for r in document.get('workspace_selection', [])}
            display_partitions = [(original_numbers.get(m['roi_ref'], i), m['region_split'])
                                  for i, m in enumerate(document['train']['members'], 1) if m.get('region_split')]
            held = sum(len(p['test_ids']) for p in partitions)
            total = sum(p['total'] for p in partitions)
            policy = ('空间分界线 · 按区域重心整体归组' if partitions[0].get('spatial') else
                      f"每图留出约 {partitions[0]['fraction']:.1%} · 种子 {partitions[0].get('seed')}")
            if document.get('test_usage') == 'none' and not document.get('test'):
                summary = [f"图内空间分界线保留训练侧 · 训练 {total-held} 区域 · 留出 {held} 区域（不作测试评估，仅保留用于推理）",
                           f"{policy} · 仅训练拟合定型，按{unit}评价"]
                pictures = [f"第 {i} 张 · 训练 {p['total']-len(p['test_ids'])} 区域 · 留出推理 {len(p['test_ids'])} 区域"
                            for i, p in display_partitions]
            else:
                summary = [f"图内按完整标注区域固定划分 · 训练 {total-held} 区域 · 测试 {held} 区域",
                           f"{policy} · 同图探索性验证，非独立测试，按{unit}评价"]
                pictures = [f"第 {i} 张 · 训练 {p['total']-len(p['test_ids'])} 区域 · 测试 {len(p['test_ids'])} 区域"
                            for i, p in display_partitions]
        elif document.get('test') and (counts or workspace or detail):
            from .split_detail import describe_split, image_split
            if workspace:
                detail = image_split(document)
                test_refs = {m['roi_ref'] for m in document['test']['members']}
                covered = {name for item in document['workspace_selection'] if item['roi_ref'] in test_refs
                           for name, count in item['counts'].items() if count > 0}
                missing = sorted({item['name'] for item in document['classes']} - covered)
                if missing:
                    summary.append('测试集缺少' + '、'.join(missing) + '，无法评价这些类别的召回率。')
            elif counts:
                from hashlib import sha256 as digest
                from .group_split import manifest_path
                path = manifest_path(self.service.paths.exports, document['split_id'])
                try:
                    data = path.read_bytes()
                    if digest(data).hexdigest() == document['split_sha256']:
                        detail = image_split(document, json.loads(data))
                except OSError:
                    pass  # A missing manifest is reported by the draft validation.
            if detail:
                split_line, pictures = describe_split(detail, images=bool(counts or workspace), workspace=workspace)
                if not csv:
                    summary.append(split_line)
        usage = document.get('test_usage')
        warnings = []
        independence_text = ''
        if workspace:
            from .workspace_audit import brief_notices, independence_detail
            report = document.get('workspace_audit') or {}
            warnings = brief_notices(report, document)
            independence_text = independence_detail(report)
            if usage != 'none' and not partitions:
                summary.append('测试用途：' + ('独立留出评价' if usage == 'independent_test' and report.get('eligible') else '开发验证'))
        elif usage and not partitions and not (csv and not document.get('test') and usage != 'none'):
            summary.append({'development_regression': '测试用途：开发复现核验', 'independent_test': '测试用途：独立测试',
                            'none': '测试用途：不设测试集（仅训练拟合定型）'}.get(usage, '测试用途：待补充'))
        reserved = document.get('inference_reserve', [])
        if reserved:
            numbers = '、'.join(str(r['number']) for r in reserved)
            summary.append(f'仅推理 {len(reserved)} 幅（编号 {numbers}）· 不参与本方案体检、寻优、训练和测试')
        draft_model = document.get('model') or {}
        if draft_model.get('kind') in ('svm', 'svr') and draft_model.get('kernel') == 'rbf':
            from .study import svm_rbf_sample_warning
            rbf_warn = svm_rbf_sample_warning(
                train, workspace_selection=document.get('workspace_selection'),
                class_count=len(document.get('classes') or ()),
            )
            if rbf_warn:
                warnings.append(rbf_warn)
        if train.get('region_method'):
            if workspace:
                workspace_notes += '按最终有效标注区域取谱，区域不自动视为独立实物。'
            summary.append('取谱：' + region_description(train['region_method'], train.get('erosion_radius', 1)))
        if axis.get('kind') == 'grid':
            summary.append(f"波长范围：{axis['start_nm']:g}–{axis['stop_nm']:g} nm · {axis['step_nm']:g} nm")
            mappings = {}
            for role, title in (('train', '训练'), ('test', '测试')):
                spec = document.get(role) or {}
                if spec.get('kind') == 'roi_images':
                    values = (spec.get('mapping_window_nm'), spec.get('nearest_tolerance_nm'))
                    if None not in values:
                        mappings.setdefault(values, []).append(title)
            for (window, tolerance), titles in mappings.items():
                summary.append(f'{"与".join(titles)}映射窗口 {window:g} nm · 最近通道容差 {tolerance:g} nm')
        elif (waves := saved_native_wavelengths_nm(document)) is not None and len(waves):
            summary.append(f"波长范围：{float(waves[0]):g}–{float(waves[-1]):g} nm（{len(waves)} 波段）")
        plan_lines = view['plan'].splitlines()
        summary.extend(line for line in plan_lines if line.startswith('屏蔽波段（'))
        preprocessing = [line for line in plan_lines if line.startswith(('预处理第', '预处理：'))]
        if preprocessing:
            details = [line.partition('：')[2] for line in preprocessing]
            summary.append('预处理：' + ' → '.join(_preprocessing_summary_label(text) for text in details))
        summary.extend(line for line in plan_lines if line.startswith(('收缩 LDA ·', 'CSV 线性重采样：', 'CSV 样条重采样：')))
        model = next((line for line in plan_lines if line.startswith(('PLSR：','SVR：','RFR：','PLS-DA：', 'SVM：', '随机森林：', '1D-CNN：'))), '')
        if model:
            summary.append(model.split('，', 1)[0])
        for line in plan_lines:
            if line.startswith('预处理候选 '):
                summary.append('比较候选（单次训练仅用首个组合）：' + line.removeprefix('预处理候选 '))
        checks = view.get('split_checks')
        if checks and checks['conflicts'] and not partitions:
            summary.append(f"划分核验发现 {len(checks['conflicts'])} 项交叉，请展开核对。")
        if checks and checks['physical_sample_independence'] == 'unknown' and not any('实物编号' in w for w in warnings):
            summary.append('实物独立性未知。')
        todo = '方案已就绪。可确认训练，或修改当前方案。' if ready else view['question']
        previous = record['previous_document_json']
        awaiting_edit = document.get('resume_pending_revision') == record['revision']
        changes = [] if awaiting_edit else draft_changes(json.loads(previous) if previous else None, document)
        if (delta := view.get('auto_delta_nm')) is not None:
            changes.append(f'按当前等间隔波长轴自动填入波长步长 {delta:g} nm')
        result = dict(task_type=document.get('task_type','classification'), draft_revision=view['revision'],
                      draft_plan=view['plan'], draft_summary='\n'.join(summary),
                      draft_active=bool(record['active']), draft_ready=ready,
                      draft_images='\n'.join(pictures), draft_workspace_notes=workspace_notes, has_preprocessing=bool(document.get('preprocessing')),
                      draft_changes='\n'.join(self.redact(session_id,change) for change in changes))
        if warnings:
            result['draft_warnings'] = '\n'.join(warnings)
        if independence_text:
            result['draft_independence_detail'] = independence_text
        if awaiting_edit and record['active']:
            result['draft_awaiting_edit'] = True
        if preview:
            result['study_preview_retained'] = True
        if workspace:
            result['draft_workspace'] = True
            if not partitions:
                from .split_detail import display
                items = {r['number']: r for r in document['workspace_selection'] + reserved}
                roles = self.workspace_selection(session_id, document=document)
                result['draft_image_roles'] = [
                    dict(number=r['number'], name=display(items[r['number']]['name'])[:48],
                         label=display('、'.join(r['class_counts']))[:32], role=r['role'],
                         fixed=r['role']=='inference' and 'member' not in items[r['number']])
                    for r in roles]
        if detail and document.get('test'):
            result['draft_split_detail'] = detail
        result.update(input_kind='npz' if csv else (document.get('train') or {}).get('kind'),
                      has_holdout=bool(document.get('test')) and document.get('test_usage') != 'none',
                      needs_test=not document.get('test') and document.get('test_usage') != 'none')
        if csv:
            result.update(csv_selection=True, csv_grouped=bool(csv['groups']))
            if result['needs_test'] and not (preview or claimed or awaiting_edit) and training_editable(record):
                from .csv_training import group_guide
                if guide := group_guide(document):
                    result['csv_group_guide'] = guide
            if csv.get('test_table_id') and document.get('test'):
                result.update(csv_table_id=csv['table_id'], csv_test_table_id=csv['test_table_id'])
        if ready:
            result['draft_review_token'] = confirmed[2]
        allow_inspection = awaiting_edit and training_editable(record) and not preview and view.get('can_study')
        if (stale or not (allow_inspection or training_reviewable(active=record['active'], status=record['run_status'],
                claimed=claimed, preview=preview, awaiting_edit=awaiting_edit))
                or not counts and not document.get('workspace_selection')):
            return dict(result, draft_todo=todo)

        unit = document.get('train', {}).get('wavelength_unit')
        needs_grid = not axis or (axis.get('kind') == 'saved_native' and (
            axis.get('train_only') or grid_hint(axis['wavelengths'])))
        if needs_grid and unit and not awaiting_edit:
            try:
                proposal = wavelength.recommend(self._saved_sides(document, session_id), unit, check)
                if 'problem' in proposal:
                    todo = proposal['problem']
                else:
                    todo = ('建议使用训练侧波长网格，测试侧仅核验兼容性。' if workspace else '建议先把原图统一到等间距的共同波段。')
                    if proposal['bands'] >= 4:
                        step = proposal['step']
                        low, high = proposal['start']+step, proposal['stop']-step
                        todo += f'如需裁掉首尾噪声，可回复范围，例如“改为 {low:g}–{high:g} nm”。'
                    result['wavelength_label'] = wavelength.grid_label(proposal)
                payload = json.dumps(proposal, ensure_ascii=False, allow_nan=False)
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    current = self._read(session_id, db)
                    if current == record:
                        db.execute('INSERT OR REPLACE INTO experiment_wavelength_proposal VALUES (?,?,?)',
                                   (session_id, record['revision'], payload))
                        result['wavelength_details'] = payload
            except (OSError, ValueError, DataError):
                todo = '原图波长核验未完成，请检查草稿里的 HDR 和波长单位。'
        elif awaiting_edit or ((view['can_run'] or view.get('can_study')) and not document.get('preprocessing')
                               and document.get('model', {}).get('n_components') == 1):
            try:
                rows = []
                config = self._config(record, training_only=True, train_manifest_rows=rows)
                kind = group_kind(config, {'grouping':'auto'})
                support = roi_group_support(config, rows, kind)
                if support and (folds := min(3, min(support.values()))) >= 2:
                    grouping = {'region':'按训练区域分组（同图探索）', 'image':'按原图分组', 'sample':'按实物分组', 'batch':'按批次分组'}[kind]
                    sg = '' if grid_hint(config.wavelengths_nm, config.excluded_ranges_nm) or len(config.wavelengths_nm)<3 else ' · 含 SG1/SG2'
                    result.update(study_folds=folds, study_label=f'{folds} 折 · {grouping}{sg}')
                    todo = ('波长已对齐。可先在训练集内比较预处理和潜变量，或直接确认当前训练方案。'
                            if view['can_run'] else '波长已对齐。可先在训练集内比较预处理和潜变量。正式训练测试前须明确测试集。')
                elif support and ready:
                    todo = '波长已对齐。至少一个类别的训练分组不足两组。可调整方案，或先运行当前基线。'
            except (OSError, ValueError, KeyError, DataError):
                pass
        return dict(result, draft_todo=view['question'] if awaiting_edit else todo)

    def can_crop_wavelength(self, session_id):
        record = self._read(session_id)
        if training_editable(record) and record['document'].get('csv_selection'):
            return True
        if not training_editable(record) or not (record['document'].get('split_id') or record['document'].get('workspace_selection')):
            return False
        if (record['document'].get('axis') or {}).get('kind') in ('grid', 'saved_native'):
            return True
        with connect_database(self.database) as db:
            return bool(db.execute('SELECT 1 FROM experiment_wavelength_proposal WHERE session_id=? AND revision=?',
                                   (session_id,record['revision'])).fetchone())

    def apply_wavelength(self, session_id, revision=None, bounds=None, *, check=None):
        from spectrumagent.agent.tools.experiments import DraftUpdate
        record = self._read(session_id)
        if (not training_editable(record)
                or revision is not None and revision != record['revision']):
            raise DraftIssue('这份波长建议已过期，请先查看当前实验方案。')
        if bounds:
            patch = dict(axis=dict(kind='crop', start_nm=bounds[0], stop_nm=bounds[1]))
        else:
            with connect_database(self.database) as db:
                saved = db.execute('SELECT document FROM experiment_wavelength_proposal WHERE session_id=? AND revision=?',
                                   (session_id,record['revision'])).fetchone()
            if not saved:
                raise DraftIssue('这份波长建议已过期，请先查看当前实验方案。')
            proposal = json.loads(saved[0])
            if 'problem' in proposal:
                raise DraftIssue(proposal['problem'])
            patch = dict(axis=dict(kind='grid',start_nm=proposal['start'],stop_nm=proposal['stop'],step_nm=proposal['step']))
        return self.update(session_id, DraftUpdate(expected_revision=record['revision'], **patch), check=check)

    def _crop(self, session_id, document, record, crop, proposal, check):
        from .wavelength_proposal import recommend
        axis = document.get('axis') or {}
        if axis.get('kind') == 'saved_native' and document.get('workspace_selection'):
            raw = axis.get('source_wavelengths', axis['wavelengths'])
            waves = self._axis_wavelengths(document, dict(axis, wavelengths=raw))
            selected = [value for value, nm in zip(raw, waves)
                        if crop['start_nm'] - 1e-9 <= nm <= crop['stop_nm'] + 1e-9]
            if len(selected) < 2:
                raise DraftIssue('裁剪范围内不足两个原始波段，请核对范围和单位。')
            if selected != axis['wavelengths']:
                document['axis'] = dict(axis, source_wavelengths=raw, wavelengths=selected)
            return
        if axis.get('kind') == 'grid':
            step, origin = axis['step_nm'], axis['start_nm']
            defaults = {}
        elif axis.get('kind') in (None, 'saved_native') and proposal and 'step' in proposal:
            step, origin = proposal['step'], proposal['start']
            defaults = {'mapping_window_nm':proposal['window'], 'nearest_tolerance_nm':proposal['tolerance']}
        else:
            raise DraftIssue('请先指定网格起点、终点与步长，或查看当前修订的波长建议。')
        if (document.get('train') or {}).get('kind') != 'roi_images':
            raise DraftIssue('核验共同波长范围需要训练侧 ROI 原图。')
        if document.get('split_id'):
            sides = self._saved_sides(document, session_id)
        else:
            sides = {}
            for role, title in (('train','训练'), ('test','测试')):
                spec = document.get(role)
                if spec is None:
                    continue
                if spec.get('kind') != 'roi_images' or not spec.get('members'):
                    raise DraftIssue('请提供每一侧 ROI 原图的 HDR 来源，再校验共同范围。')
                sides[title] = [dict(hdr=self._source(record, m['header_ref']),
                                img=self._source(record,m['data_ref']) if m.get('data_ref') else None)
                                for m in spec['members']]
        # Validate each side with its own declared mapping rules. Only commit a grid
        # after all sides accept exactly the same aligned endpoints.
        settings = {}
        for role, title in (('train','训练'), ('test','测试')):
            if title not in sides:
                continue
            spec = dict(document[role])
            for field, value in defaults.items():
                if spec.get(field) is None:
                    spec[field] = value
            unit, window, tolerance = (spec.get(k) for k in ('wavelength_unit','mapping_window_nm','nearest_tolerance_nm'))
            if unit is None or window is None or tolerance is None or window <= 0 or tolerance < 0:
                raise DraftIssue('请明确原图波长单位、正数映射窗口及非负最近波长容差。')
            grid = (step, window, tolerance, origin, (crop['start_nm'],crop['stop_nm']))
            result = recommend({title:sides[title]}, unit, check, grid=grid)
            if 'problem' in result:
                raise DraftIssue(result['problem'])
            settings[role] = dict(mapping_window_nm=window,nearest_tolerance_nm=tolerance)
        document['axis'] = dict(kind='grid',start_nm=result['start'],stop_nm=result['stop'],step_nm=step)
        for role, values in settings.items():
            for field in values:
                if field not in document[role]:
                    document.setdefault('grid_auto_fields', {}).setdefault(role, []).append(field)
            document[role].update(values)

    @staticmethod
    def _check_update_revision(record, revision):
        if record is None or revision != record['revision']:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '实验草稿已更新，请读取最新修订后合并',
                            latest_revision=record['revision'] if record else 0, reason_code='draft_revision_changed')
        if record['run_status'] == 'running':
            raise DataError('EXPERIMENT_BUSY', '本次实验正在运行，不能修改其配置')

    def focused_training(self, session_id, record):
        if record and record['document']:
            return record
        focus = self.focus(session_id)
        return self._resumed_training(session_id, record, archive_id=focus[1]) if focus and focus[0] == 'experiment' else record

    def apply_explicit_bands(self, session_id, wavelengths_nm, *, source_experiment_id=None, tolerance_nm=None, check=None):
        from spectrumagent.agent.tools.experiments import DraftUpdate
        from .schema import BandSelect

        try:
            selection = BandSelect(op='band_select', method='explicit', wavelengths_nm=wavelengths_nm,
                                   tolerance_nm=1.0 if tolerance_nm is None else tolerance_nm)
        except ValueError:
            raise DataError('TOOL_ARGS_INVALID', '请核对固定波段，需 2–256 个不重复的正波长和非负容差。') from None
        if check:
            check()
        if source_experiment_id:
            self.resume_training(session_id, archive_id=source_experiment_id)
        record = self._read(session_id)
        if not record or not record['active'] or not record['document']:
            return None
        steps = [step for step in record['document'].get('preprocessing', []) if step['op'] != 'band_select']
        index = next((i for i, step in enumerate(steps) if step['op'] == 'pca'), len(steps))
        if any(step['op'] in ('savgol', 'band_aggregate') for step in steps[index:]):
            raise DataError('TOOL_ARGS_INVALID', '请先将 SG 和波段聚合移到 PCA 之前。')
        steps.insert(index, selection.model_dump(exclude_none=True))
        return self.update(session_id, DraftUpdate(expected_revision=record['revision'], preprocessing=steps), check=check)

    def can_undo_draft(self, record):
        """Return True only when previous_document_json can be restored reliably without broken snapshots."""
        if not (record and training_editable(record) and record.get('previous_document_json')):
            return False
        current = record.get('document') or {}
        if current.get('resume_pending_revision') == record['revision']:
            return False
        try:
            previous = json.loads(record['previous_document_json'])
        except (TypeError, ValueError):
            return False
        if not isinstance(previous, dict) or not previous or previous == current:
            return False
        if previous.get('csv_snapshot') != current.get('csv_snapshot'):
            old, new = previous.get('csv_selection') or {}, current.get('csv_selection') or {}
            if not (previous.get('csv_snapshot') or {}).get('directory') or not new:
                return False
            if any(old.get(key) != new.get(key) for key in (
                    'table_id', 'test_table_id', 'test_partition_sha256', 'test_mask_hex')):
                return False
        sources = record.get('sources') or {}
        for role in ('train', 'test'):
            spec = previous.get(role) or {}
            for ref in spec.get('source_refs') or ():
                if ref not in sources:
                    return False
            for member in spec.get('members') or ():
                for key in ('header_ref', 'data_ref', 'roi_ref', 'centers_ref'):
                    ref = member.get(key)
                    if ref and ref not in sources:
                        return False
        return True

    def persist_edit(self, db, owner, record, document, *, sources=None, reset=False, checkpoint=None):
        """Advance a validated draft and invalidate reviews in the caller's transaction."""
        changed = db.execute(
            "UPDATE experiment_dialogue SET document_json=?,sources_json=?,revision=revision+1,"
            "reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL,active=1,"
            "run_status='idle',experiment_id=NULL,previous_document_json=?,base_experiment_id=? "
            "WHERE session_id=? AND revision=?",
            (json.dumps(document, ensure_ascii=False, allow_nan=False),
             json.dumps(record['sources'] if sources is None else sources, ensure_ascii=False),
             json.dumps(record['document'], ensure_ascii=False) if record['document'] else None,
             None if reset else record['base_experiment_id'], owner, record['revision']))
        if changed.rowcount != 1:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '方案已更新，请读取当前方案。')
        invalidated = self.study.discard_preview(db, owner)
        self.clear_confirmation(db, owner, ('experiment', 'study'))
        if checkpoint:
            checkpoint(db, record['revision'] + 1)
        return invalidated

    def _undo_update(self, session_id, original, revision, *, advice=None, check=None, verify=None, checkpoint=None,
                     preflight=None):
        if not training_editable(original):
            raise DataError('EXPERIMENT_CONFIG_INVALID', '当前训练草稿不可编辑，无法撤销上一步修改。',
                            reason_code='draft_undo_unavailable')
        if (original.get('document') or {}).get('resume_pending_revision') == original['revision']:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '原实验恢复后尚未修改，没有可撤销的草稿变更。',
                            reason_code='draft_undo_unavailable')
        raw_previous = original.get('previous_document_json')
        if not raw_previous:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '当前草稿没有可撤销的上一版修改记录。', reason_code='draft_undo_unavailable')
        try:
            restored = json.loads(raw_previous)
        except (TypeError, ValueError):
            raise DataError('EXPERIMENT_CONFIG_INVALID', '上一版草稿记录不可读，无法撤销。', reason_code='draft_undo_unavailable') from None
        if not isinstance(restored, dict) or not restored:
            raise DataError('EXPERIMENT_CONFIG_INVALID', '当前草稿没有可撤销的上一版修改记录。', reason_code='draft_undo_unavailable')
        current_doc = original['document']
        sources = original['sources']
        if not self.can_undo_draft(original):
            raise DataError('EXPERIMENT_CONFIG_INVALID', '上一版草稿引用已不可用，无法直接撤销。', reason_code='draft_undo_unavailable')
        from . import managed
        if managed.marked(current_doc):
            managed.training_axis(self.service.paths, original, restore=restored)
        elif restored.get('csv_snapshot') != current_doc.get('csv_snapshot'):
            from .csv_training import snapshot_sources
            sources, _ = snapshot_sources(self, restored, restored['csv_snapshot'])
        # Restoring back to an unedited resumed archive preserves its edit-before-retrain guard.
        was_resumed_unmodified = bool(restored.get('resume_pending_revision') is not None)
        if was_resumed_unmodified:
            restored['resume_pending_revision'] = original['revision'] + 1
        else:
            restored.pop('resume_pending_revision', None)
        if restored.get('workspace_selection'):
            from . import workspace_audit, workspace_evidence
            workspace_evidence.check_stamps({**original, 'document': restored})
            with connect_database(self.database) as db:
                workspace_audit.refresh(restored, exposed=workspace_evidence.history(db, restored))
        if check:
            check()
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._check_training_change(db, session_id)
            if verify:
                verify(db, restored)
            current = self._read(session_id, db)
            self._check_update_revision(current, revision)
            if any(current[key] != original[key] for key in ('run_status', 'experiment_id', 'active', 'previous_document_json')):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '实验草稿状态已变化，请重新查看当前方案',
                                latest_revision=current['revision'], reason_code='draft_revision_changed')
            if restored.get('csv_selection'):
                from .csv_usage import check_experiment
                check_experiment(db, self, dict(document=restored, sources=sources))
            if restored.get('workspace_selection'):
                from .workspace_evidence import check_versions, recheck
                check_versions(db, restored)
                before = restored['workspace_audit']['use_binding']
                if recheck(db, restored)['use_binding'] != before:
                    raise DataError('INVALID_SPLIT', '分组或用途变化，请重新核对。', reason_code='test_eligibility_changed')
            invalidated_study = self.persist_edit(db, session_id, current, restored, sources=sources,
                                                   checkpoint=checkpoint)
        view = (preflight or TrainingPreflight(self, session_id)).inspect(
            include_changes=True, expected_revision=revision + 1)
        view.pop('review_token', None)
        view['draft_changed'] = True
        view['draft_notice'] = '已撤销上一步修改，恢复为上一版训练方案。未启动训练或寻优。'
        if advice:
            view['draft_advice'] = self.redact(session_id, advice)
        if invalidated_study:
            view['study_preview_invalidated'] = True
        return view

    def configure_workspace(self, session_id, base, sources, initial, check):
        """Validate the proposed first revision before publishing any plan or ticket."""
        patch = initial.model_dump(mode='json', exclude_unset=True, exclude={'expected_revision'})
        crop = patch.pop('axis') if (patch.get('axis') or {}).get('kind') == 'crop' else None
        document = apply_draft_patch(base, patch, [], strict=True)
        _validate_explicit_values(document, patch, [])
        self._fill_grid_mapping(document, dict(document=base, sources=sources), patch, check)
        record = dict(document=document, sources=sources, revision=initial.expected_revision)
        try:
            if crop:
                self._crop(session_id, document, record, crop, None, check)
            self._fill_sg_delta(document, record)
            # Check the actual classifier and pipeline without choosing a test split.
            self._config(dict(record, document=dict(document, test_usage='none')))
        except (DraftIssue, ValidationError) as exc:
            raise DataError('TOOL_ARGS_INVALID', str(exc) if isinstance(exc, DraftIssue)
                            else field_name(exc.errors()[0]['loc']) + ' 参数不完整或不适用，未保存。') from exc
        return document

    def update(self, session_id, arguments, *, check=None, resume_focused=False, verify=None, checkpoint=None,
               preflight=None):
        if self.tasks.active(session_id) or self.study.has_active(session_id):
            raise DataError('EXPERIMENT_BUSY', '实验已提交，不能修改正在运行的方案')
        patch = arguments.model_dump(mode='json', exclude_unset=True)
        revision = patch.pop('expected_revision')
        reset = patch.pop('reset', False)
        undo = patch.pop('undo', False)
        patch.pop('replace_preprocessing', False)
        test_numbers = patch.pop('test_numbers', None)
        inference_numbers = patch.pop('inference_numbers', None)
        isolation_goal = patch.pop('isolation_goal', None)
        edits = patch.pop('preprocessing_edits', None) or []
        unapplied = patch.pop('unapplied_requests', None) or []
        advice = patch.pop('advice', None)
        crop = patch.pop('axis') if (patch.get('axis') or {}).get('kind') == 'crop' else None
        with connect_database(self.database) as db:
            original = self._read(session_id, db)
            saved = (db.execute('SELECT document FROM experiment_wavelength_proposal WHERE session_id=? AND revision=?',
                                (session_id, revision)).fetchone() if crop and not reset and not undo else None)
        self._check_update_revision(original, revision)
        if undo:
            return self._undo_update(session_id, original, revision, advice=advice, check=check, verify=verify,
                                     checkpoint=checkpoint, preflight=preflight)
        record = self.focused_training(session_id, original) if resume_focused and not reset else original
        csv_grid = None
        grid = patch.get('axis') or {}
        if not reset and (record['document'].get('train') or {}).get('kind') == 'managed_v1':
            if 'target_unit' in patch and patch['target_unit'] != record['document'].get('target_unit'):
                raise DataError('CSV_TRAINING_INPUT_FIXED', '目标单位须与受管来源一致。', reason_code='managed_target_unit_fixed')
            if record['document'].get('test') and patch.get('test_usage') == 'none':
                raise DataError('MANAGED_HOLDOUT', '已绑定留出，不能删除测试用途。', reason_code='managed_holdout_no_drop_test')
            if not record['document'].get('csv_selection') and {'train','test','classes','axis'} & patch.keys():
                raise DataError('CSV_TRAINING_INPUT_FIXED', '受管内存来源不能替换输入或目标。', reason_code='managed_input_fixed')
        if not reset and record['document'].get('csv_selection'):
            if grid.get('kind') == 'grid':
                csv_grid = patch.pop('axis')
            if {'train','test','classes','axis'} & patch.keys():
                raise DataError('CSV_TRAINING_INPUT_FIXED', '项目 CSV 决定来源和目标。请用 CSV 划分工具指定测试集，可裁剪或重采样波段。',
                                reason_code='csv_input_fixed')
        elif 'method' in grid:
            raise DataError('TOOL_ARGS_INVALID', '只有项目 CSV 训练方案支持指定网格重采样方法。')
        if not reset and patch.get('test_usage') == 'independent_test':
            from .workspace_training import region_holdout
            if record['document'].get('csv_selection'):
                from .csv_usage import check_experiment
                with connect_database(self.database) as db:
                    check_experiment(db, self, record, independent=True)
            if region_holdout(record['document']):
                raise DataError('INVALID_SPLIT', '图内留出共用原图，不能改称独立测试，请按独立图片重新划分。',
                                reason_code='region_holdout_not_independent')
        if (not reset and patch.get('test_usage') == 'independent_test' and
                (record['document'].get('csv_selection') or {}).get('holdout_study_overlap')):
            from .csv_training import STUDY_OVERLAP
            raise DataError('INVALID_SPLIT', STUDY_OVERLAP+'请另选未参与寻优的测试表。', reason_code='study_overlap_test_table')
        base = deepcopy({} if reset else record['document'])
        split_files = None
        if inference_numbers is not None:
            if not training_editable(record):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '请先回到训练方案编辑，再修改图片用途。')
            if reset or not base.get('workspace_selection'):
                raise DataError('TOOL_ARGS_INVALID', '仅工作台整图方案支持预留推理图片。')
            from . import workspace_training, workspace_evidence
            workspace_training.reserve_images(base, inference_numbers, [] if patch.get('test_usage') == 'none' else test_numbers)
            if not test_numbers:
                test_numbers = None
                split_files = workspace_evidence.check_files({**record, 'document': base}, check=check,
                                                             trust_unchanged_stamps=True)
        if test_numbers is not None or isolation_goal is not None:
            if reset or not base.get('workspace_selection'):
                raise DataError('TOOL_ARGS_INVALID', '仅工作台训练草稿支持按整图编号直接划分。')
            from . import workspace_evidence, workspace_training
            split_files = workspace_evidence.check_files({**record, 'document': base}, check=check,
                                                         trust_unchanged_stamps=True)
            source_doc = workspace_evidence.legacy_sources(base, record['sources'], split_files)
            used = workspace_evidence.history_for_goal(self.database, source_doc, isolation_goal)
            candidate, details, reason = workspace_training.image_plan(
                source_doc, set(test_numbers), goal=isolation_goal, exposed=used)
            if reason:
                raise workspace_training.image_split_error(reason, details)
            if details['audit']['band_tuned'] and patch.get('test_usage') == 'independent_test':
                raise DataError('INVALID_SPLIT',
                                '当前划分不符合独立测试（independent_test）条件，未修改方案：'
                                + details['audit']['summary']
                                + '如按开发验证划分，请省略 test_usage 或设为 development_regression。',
                                reason_code='test_previously_used')
            if (source_doc.get('test_usage') == 'independent_test'
                    and details['audit']['band_tuned']
                    and patch.get('test_usage') != 'development_regression'
                    and not source_doc.get('development_only')):
                raise DataError('INVALID_SPLIT', details['audit']['summary'] + '原方案为独立测试，请先明确改为开发验证用途或另选未参与开发的测试图片。',
                                split_reason='downgrade')
            base = candidate
        if not reset and patch.get('test_usage') == 'none':
            if patch.get('test'):
                raise DataError('TOOL_ARGS_INVALID', '同时指定测试集时不能将测试用途设为 none。')
            if base.get('workspace_selection') and base.get('test'):
                from .workspace_training import region_holdout
                if not region_holdout(base):
                    order = {row['roi_ref']: row['number'] for row in base['workspace_selection']}
                    merged = {m['roi_ref']: m for m in base['train']['members'] + base['test']['members']}
                    base['train']['members'] = [merged[ref] for ref in sorted(merged, key=lambda ref: order.get(ref, 0))]
            for key in ('test', 'split_id', 'split_sha256', 'split_manifest', 'split_preview', 'split_counts', 'split_test_uncovered'):
                base.pop(key, None)
            base['test_usage'] = 'none'
        elif not reset and patch.get('test') and 'test_usage' not in patch and base.get('test_usage') == 'none':
            base['test_usage'] = 'development_regression'
        if base.get('workspace_selection'):
            from .workspace_audit import isolation_reason, refresh
            from .workspace_evidence import history
            if 'sample_evaluation' in patch and (patch.get('sample_evaluation') or {}).get('mode') in ('IMAGE', 'MAPPED'):
                raise DataError('INVALID_SPLIT', '工作台实物定义须先在分组映射卡预览并确认。',
                                reason_code='workspace_mapping_preview_required')
            if 'test_usage' in patch and patch['test_usage'] != 'none':
                base['development_only'] = patch['test_usage'] == 'development_regression'
            with connect_database(self.database) as db:
                report = refresh(base, exposed=history(db, base))
            if ('test_usage' not in patch and test_numbers is None and inference_numbers is None
                    and base.get('test_usage') != record['document'].get('test_usage')
                    and base.get('test')):
                raise DataError('INVALID_SPLIT', '测试资格已变化，请明确测试用途或重新预览。' + report['summary'],
                                reason_code='test_eligibility_changed')
            if patch.get('test_usage') == 'independent_test' and not report['eligible']:
                raise DataError('INVALID_SPLIT',
                                '当前划分不符合独立测试（independent_test）条件，未修改方案：'
                                + report['summary']
                                + '如按开发验证划分，请省略 test_usage 或设为 development_regression。',
                                reason_code=isolation_reason(report))
        if 'sample_evaluation' in patch:
            base.pop('sample_evaluation', None)
        document = apply_draft_patch(base, patch, edits)
        _validate_explicit_values(document, dict(patch, axis=csv_grid) if csv_grid else patch, edits)
        self._fill_grid_mapping(document, dict(record, document=base), patch, check)
        proposal = json.loads(saved[0]) if saved else None
        sources = record['sources']
        if crop:
            try:
                if document.get('csv_selection'):
                    from .csv_training import apply_crop
                    sources = apply_crop(self, document, sources, crop['start_nm'], crop['stop_nm'], record=record,
                                         awaiting_edit=record['document'].get('resume_pending_revision') == record['revision'])
                else:
                    self._crop(session_id, document, record, crop, proposal, check)
            except (OSError, DataError, ValueError) as error:
                reason = (str(error) if isinstance(error, DraftIssue) else error.payload.detail
                          if isinstance(error, DataError) and document.get('csv_selection') else '原图或波长元数据无法核验，请核对来源与单位。')
                unapplied.append(dict(topic='wavelength_crop', requested=f"裁剪 {crop['start_nm']:g}–{crop['stop_nm']:g} nm", reason=reason))
        elif csv_grid:
            from .csv_training import apply_resample
            start, stop, step = (csv_grid[key] for key in ('start_nm', 'stop_nm', 'step_nm'))
            try:
                from .csv_training import grid_method
                sources = apply_resample(self, document, sources, start, stop, step, grid_method(document, csv_grid),
                                         record=record)
            except (OSError, DataError, ValueError) as error:
                reason = error.payload.detail if isinstance(error, DataError) else '无法完成重采样，请核对波长范围、步长和数据。'
                unapplied.append(dict(topic='wavelength_grid', requested=f'重采样 {start:g}–{stop:g} nm，步长 {step:g} nm',
                                      reason=reason))
        axis = document.get('axis') or {}
        if document.get('excluded_ranges_nm') and (crop or csv_grid or 'axis' in patch or 'excluded_ranges_nm' in patch):
            from .schema import masked_axis
            waves = _unmasked_wavelengths(document)
            if waves is not None:
                try:
                    masked_axis(waves, document['excluded_ranges_nm'])
                except ValueError as error:
                    raise DataError('EXPERIMENT_AXIS_INVALID', str(error), field='excluded_ranges_nm',
                                    reason_code='excluded_ranges_invalid') from None
        if (edits or 'preprocessing' in patch) and axis.get('kind') == 'saved_native' and grid_hint(axis['wavelengths']):
            steps = document.get('preprocessing') or []
            first_aggregate = next((i for i, step in enumerate(steps) if step['op'] == 'band_aggregate'), len(steps))
            before = [step for step in steps[:first_aggregate] if step['op'] != 'savgol']
            if len(before) < first_aggregate:
                if verify:
                    raise DataError('TOOL_ARGS_INVALID', '当前波长轴非等距，无法应用 SG。本轮预处理未写入，请核对网格。',
                                    reason_code='native_axis_nonuniform')
                document['preprocessing'] = before + steps[first_aggregate:]
                unapplied.append(dict(topic='savgol', requested='应用 SG 步骤',
                                      reason='当前原生波长轴非等距，已保留本轮其余合法预处理步骤，SG 步骤未应用。'))
        auto_delta = self._fill_sg_delta(document, record) if (
            edits or patch.keys() & {'preprocessing', 'comparison', 'excluded_ranges_nm'} or csv_grid) else None
        sampling_changed = any((record['document'].get('train') or {}).get(key) != (document.get('train') or {}).get(key)
                               for key in ('region_method', 'erosion_radius', 'sampling_stride', 'non_overlapping', 'max_per_class', 'sampling_seed', 'neighborhood', 'quality',
                                           'mapping_window_nm', 'nearest_tolerance_nm', 'wavelength_unit'))
        if record['document'].get('resume_pending_revision') == record['revision']:
            def _effective(doc):
                return {k: v for k, v in doc.items() if k not in ('workspace_audit', 'resume_pending_revision')}
            changed = bool(_effective(document) != _effective(record['document']) or reset)
        else:
            changed = bool(document != record['document'] or reset)
        if changed:
            document.pop('resume_pending_revision', None)
        invalidated_study = False
        if check:
            check()
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._check_training_change(db, session_id)
            if verify:
                verify(db, document)
            current = self._read(session_id, db)
            self._check_update_revision(current, revision)
            if any(current[key] != original[key] for key in ('run_status', 'experiment_id', 'active')):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '实验草稿状态已变化，请重新查看当前方案',
                                latest_revision=current['revision'], reason_code='draft_revision_changed')
            if record is not original:
                self._save_resumed_training(db, session_id, original, record)
                revision = record['revision']
                current = record
            if changed and document.get('workspace_selection'):
                from .inputs import file_snapshot
                from .workspace_evidence import check_versions, recheck
                if split_files is not None:
                    check_versions(db, document)
                    if any(file_snapshot(path) != stamp for path, (stamp, _) in split_files.items()):
                        raise DataError('EXPERIMENT_INPUT_CHANGED', '原图或标注文件已变化，请重新核对方案。')
                before = document['workspace_audit']['use_binding']
                if recheck(db, document)['use_binding'] != before:
                    raise DataError('INVALID_SPLIT', '分组或用途变化，请重新核对。', reason_code='test_eligibility_changed')
            if changed:
                invalidated_study = self.persist_edit(db, session_id, current, document, sources=sources,
                                                       reset=reset, checkpoint=checkpoint)
        if preflight:
            preflight.split_edit = split_files is not None
        view = (preflight or TrainingPreflight(self, session_id)).inspect(
            include_changes=changed, expected_revision=revision + int(changed))
        view.pop('review_token', None)  # Tool summaries never carry a confirmation credential.
        view['draft_changed'] = changed
        if advice:
            view['draft_advice'] = self.redact(session_id, advice)
        if auto_delta is not None:
            view['auto_delta_nm'] = auto_delta
        if invalidated_study:
            view['study_preview_invalidated'] = True
        if invalidated_study and sampling_changed:
            view['draft_notice'] = '训练草稿采样设置已更新，原寻优方案已失效，可重新发起寻优。'
        if unapplied:
            lines = ['本轮未生效请求']
            for item in unapplied:
                hint = prerequisite_hints(document, item['topic'], proposal=proposal)
                lines.append(' · '.join(filter(None, [item['requested'], item['reason'], hint])))
            view['unapplied_notes'] = self.redact(session_id, '\n'.join(lines))
        return view

    def presented(self, session_id, turn, *, check=None, include_changes=True, expected_revision=None,
                  preflight=None, split_edit=False):
        state = self._training_state(session_id)
        record, claimed, preview, _ = state
        if expected_revision is not None and (not record or record['revision'] != expected_revision):
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '训练方案已更新，请重新核对最新修订。')
        view = (preflight.take(self, session_id, state) if preflight else
                self.view(session_id, include_changes=include_changes, _state=state))
        if not turn or not training_reviewable(active=record['active'], status=record['run_status'],
                claimed=claimed, preview=preview,
                awaiting_edit=record['document'].get('resume_pending_revision') == record['revision']):
            return view
        if view['can_review']:
            try:
                config = self._config(record)
                if config.workspace_evidence and not config.split_manifest and (split_edit or preflight and preflight.split_edit):
                    # The immediate card performs the same split checks without rehashing the images.
                    # Task admission independently hashes the full files against this review.
                    from .workspace_evidence import check_files
                    pins = check_files(record, check=check, trust_unchanged_stamps=True)
                    fingerprints = {str(Path(path).resolve()): {'sha256': digest} for path, (_, digest) in pins.items()}
                    # Optional explicit center lists have no workspace stamp.
                    for side in (config.train, config.test):
                        for member in side.members if side else ():
                            if member.centers_path:
                                path = Path(member.centers_path).resolve()
                                fingerprints[str(path)] = {'sha256': sha256(path, check)}
                    sources, checks = split_preflight(config, fingerprints, check=check, local=self.service.paths)
                else:
                    sources, checks = self.review_sources(config, check=check)
                view.update(split_checks=checks, plan=view['plan']+'\n'+self.redact(session_id, split_check_text(checks)))
                enforce_split(config.test_usage, checks)
                if config.workspace_evidence:
                    from .workspace_evidence import validate_config
                    validate_config(config, hashes=sources)
                    sources['workspace_review'] = config.workspace_evidence['audit']
            except (DataError, OSError, ValueError) as error:
                detail = ('请修正训练／测试划分，或改作开发复现核验。' if isinstance(error, DataError)
                          and error.code == 'EXPERIMENT_SPLIT_OVERLAP' else '无法读取方案中的文件，请核对文件清单。')
                view.update(can_review=False, can_run=False, review_token=None, status='needs_input', question=detail)
        if check:
            check()
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            from .admission import Submission
            Submission.capture(db, session_id, 'experiment', draft=True).check_session(db)
            if self._training_state(session_id, db) != state:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '审阅期间方案或待办已变化，请重新核对。')
            if view['can_review'] and config.workspace_evidence:
                from .workspace_evidence import recheck
                if recheck(db, deepcopy(record['document'])) != sources['workspace_review']:
                    raise DataError('INVALID_SPLIT', '用途证据变化，请重新审阅。', reason_code='test_eligibility_changed')
            if view['can_review']:
                db.execute('UPDATE experiment_dialogue SET reviewed_revision=?,review_turn=?,review_sources_json=? WHERE session_id=?',
                           (view['revision'], turn, json.dumps(sources, ensure_ascii=False), session_id))
                self.set_confirmation(db, session_id, 'experiment', view['revision'], turn)
                view.update(can_run=True, review_token=turn, status='needs_confirmation', question=CONFIRM_TRAINING)
            else:
                db.execute('UPDATE experiment_dialogue SET reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL WHERE session_id=?', (session_id,))
                self.clear_confirmation(db, session_id, 'experiment')
        return view

    def review_sources(self, config, *, check=None):
        if check:
            check()
        reference = config.split_manifest
        if not reference:
            return split_preflight(config, check=check, local=self.service.paths)
        from .group_split import load_saved_plan, manifest_path
        path = manifest_path(self.service.paths.exports, reference.split_id)
        sides = load_saved_plan(path, reference.sha256)
        rows = sides['训练'] + sides['测试']
        fingerprints = None
        if all(row.get('img_sha256') for row in rows):
            fingerprints = {str(Path(row[key]).resolve()): {'sha256':row[key+'_sha256']}
                            for row in rows for key in ('hdr','img','annotation')}
        sources, checks = split_preflight(config, fingerprints, check=check)
        sources[str(path.resolve())] = reference.sha256
        return sources, checks

    def cancel(self, session_id, *, expected_revision=None, verify=None) -> bool:
        if self.tasks.active(session_id):
            raise DataError('EXPERIMENT_BUSY', '后台训练正在运行，请使用任务卡取消。')
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if verify:
                verify(db)
            closed = db.execute("UPDATE experiment_dialogue SET active=0,reviewed_revision=NULL,review_turn=NULL,"
                                "review_sources_json=NULL WHERE session_id=? AND active=1 AND run_status!='running' "
                                "AND (? IS NULL OR revision=?)", (session_id, expected_revision, expected_revision))
            if not closed.rowcount:
                return False
            self.study.discard_preview(db, session_id)
            self.clear_confirmation(db, session_id, 'experiment')
            return True

    def invalidate_review(self, session_id):
        with connect_database(self.database) as db:
            db.execute('UPDATE experiment_dialogue SET reviewed_revision=NULL,review_turn=NULL,review_sources_json=NULL WHERE session_id=?', (session_id,))
            self.clear_confirmation(db, session_id, 'experiment')

    def run_confirmed(self, session_id, content, turn, *, progress=None, on_detail=None, expected_revision=None, accepted_plan=None):
        record = self._read(session_id)
        if (not record or (content is None and accepted_plan != ('experiment', record['revision'], record['review_turn']))
                or (content is not None and not CONFIRM.fullmatch(content.strip()))
                or record['reviewed_revision'] != record['revision']
                or record['review_turn'] == turn or not record['review_sources_json']
                or expected_revision is not None and expected_revision != record['revision']):
            raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '请先核对完整实验方案，再单独回复“确认执行”')
        if record['run_status'] == 'succeeded':
            return self.service.get(record['experiment_id'])
        if record['run_status'] != 'idle':
            raise DataError('EXPERIMENT_ALREADY_SUBMITTED', '本方案已提交，先查询已记录结果；不会自动重复训练')
        if not record['active'] or record['document'].get('resume_pending_revision') == record['revision']:
            raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '当前训练方案尚未重新审阅，不能执行。')
        target = ('experiment', record['revision'], record['review_turn'])
        if accepted_plan is not None:
            if accepted_plan != target:
                raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '训练方案已更新，请重新审阅。')
            return self._run_reviewed(session_id, record, progress, on_detail)
        if self.confirmation(session_id, 'experiment') != target:
            raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '当前训练方案没有等待确认，请重新审阅。')
        self.service.acquire_compute()
        try:
            return self._run_reviewed(session_id, record, progress, on_detail, claim=target)
        finally:
            self.service.lock.release()

    def _run_reviewed(self, session_id, record, progress, on_detail, *, claim=None):
        # File and manifest validation can be slow on network storage.
        try:
            config = self._config(record)
            reviewed = json.loads(record['review_sources_json'])
            if config.workspace_evidence and reviewed.pop('workspace_review', None) != config.workspace_evidence['audit']:
                raise DraftIssue('分组或测试使用记录有变化，请重新审阅。')
        except DraftIssue as error:
            raise DataError('EXPERIMENT_INPUT_CHANGED', str(error)) from error
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if self._read(session_id, db) != record:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', '实验方案已变更，请重新审阅后确认。')
            if config.workspace_evidence:
                from .workspace_evidence import recheck
                if recheck(db, deepcopy(record['document'])) != config.workspace_evidence['audit']:
                    raise DataError('INVALID_SPLIT', '用途依据变化，请重新审阅。', reason_code='test_eligibility_changed')
            if claim is not None:
                if self.confirmation(session_id, 'experiment', db) != claim:
                    raise DataError('EXPERIMENT_CONFIRMATION_REQUIRED', '当前训练方案没有等待确认，请重新审阅。')
                self.clear_confirmation(db, session_id, 'experiment')
            db.execute("UPDATE experiment_dialogue SET run_status='running' WHERE session_id=?", (session_id,))
            task = db.execute("""SELECT task_id FROM experiment_task WHERE session_id=? AND revision=?
                AND status IN ('queued','running')""", (session_id, record['revision'])).fetchone() if claim is None else None
            db.execute('DELETE FROM experiment_selection WHERE session_id=?', (session_id,))
        try:
            options = {'expected_sources': reviewed,
                       'source_claim': (session_id, record['revision'], task[0] if task else None)}
            if progress is not None:
                options['progress'] = progress
            if on_detail is not None:
                options['on_detail'] = on_detail
            result = self.service._run_reserved(config, **options)
        except Exception as error:
            identifier = error.payload.context.get('experiment_id') if isinstance(error, DataError) else None
            with connect_database(self.database) as db:
                status = 'cancelled' if isinstance(error, DataError) and error.code == 'EXPERIMENT_CANCELLED' else 'failed'
                db.execute('UPDATE experiment_dialogue SET run_status=?,experiment_id=? WHERE session_id=?', (status, identifier, session_id))
            raise
        with connect_database(self.database) as db:
            db.execute("UPDATE experiment_dialogue SET run_status='succeeded',experiment_id=?,active=0 WHERE session_id=?",
                       (result['experiment_id'], session_id))
        self.select(session_id, result['experiment_id'])
        return result

    def result(self, session_id):
        selected = self.selected(session_id)
        if selected:
            return self.service.get(selected)
        record = self._read(session_id)
        if record and record['experiment_id']:
            return self.service.get(record['experiment_id'])
        return None

    def selected(self, session_id):
        with connect_database(self.database) as db:
            row = db.execute('SELECT experiment_id FROM experiment_selection WHERE session_id=?', (session_id,)).fetchone()
        return row[0] if row else None

    def select(self, session_id, identifier):
        item = self.service.archive.item(identifier)
        with connect_database(self.database) as db:
            db.execute('INSERT INTO experiment_selection VALUES (?,?) ON CONFLICT(session_id) '
                       'DO UPDATE SET experiment_id=excluded.experiment_id', (session_id, identifier))
            self.set_focus(db, session_id, 'experiment', identifier)
        return {'archived_experiment_id': identifier, **{key: value for key, value in item.items() if key != 'experiment_id'}}

    def history_list(self, offset=0, limit=10):
        page = self.service.archive.list(offset=offset, limit=limit, include_input=True)
        summary = {'total': page['total'], 'offset': offset, 'count': len(page['items'])}
        for index, row in enumerate(page['items'], 1):
            summary.update({f'item_{index}_{key}': value for key, value in row.items() if value is not None})
        if page['items']:
            summary['scope'] = '归档成绩仅属各自实验。测试用途不证明实物独立，缺失来源不可推断。波段范围相同不证明兼容，逐表核对用 tables_list(model_id)。'
        return summary

    def compare(self, first, second):
        comparison = self.service.archive.compare(first, second)
        summary = {key: comparison[key] for key in ('first', 'second', 'comparable', 'note')}
        summary.update({'same_' + key: value for key, value in comparison['checks'].items()})
        for prefix, scores in zip(('first', 'second'), comparison['metrics']):
            for role in ('train', 'test'):
                if role not in scores:
                    continue
                for key in ('n', 'correct', 'accuracy', 'macro_f1', 'kappa', 'r2', 'rmse', 'mae', 'bias', 'rpd', 'evaluation_unit', 'purpose'):
                    if key in scores[role]:
                        summary[f'{prefix}_{role}_{key}'] = scores[role][key]
        return summary
