"""Outbound contracts. A rule returns a fresh public value or None (omit).

No model projection is ever used to invoke a handler or to persist a receipt.
Lists, JSON strings and numbered legacy fields have independent bounds.
"""
import json
import math
import re

from spectrumagent.data.error_catalog import (
    CODE_DIAGNOSTICS, REASON_DIAGNOSTICS, NEXT_ACTIONS, OUTCOMES, STUDY_FAMILIES, resolve_diagnostic,
)
from spectrumagent.data.validation import FIELD_RULES, field_diagnostic
from spectrumagent.experiments.inference_errors import TASK_REASONS
from spectrumagent.experiments.foreground_sources import HOLDOUT_NOTICE
from .egress import _DECODER
from . import study_receipt
from .tool_policy import KIT_NAMES, EXPERIMENT_GROUPS

ENCODED_LIMIT = 32768


def decode(value):
    for _ in range(3):
        if not isinstance(value, str):
            return value
        if len(value) > 256_000:
            return None
        try:
            value = _DECODER.decode(value)
        except (ValueError, RecursionError, OverflowError):
            return None
    return value if isinstance(value, (dict, list)) else None


def project(data, schema):
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, rule in schema.items():
        if key not in data:
            continue
        result = rule(data[key])
        if result is not None:
            out[key] = result
    return out


def obj(schema):
    return lambda value: project(value, schema) or None


def many(rule, limit=16, *, keep_null=False):
    def items(value):
        if isinstance(value, list):
            return [item for v in value[:limit] if (item := rule(v)) is not None or (keep_null and v is None)]
    return items


def encoded(rule):
    def nested(value):
        result = rule(decode(value))
        if result is not None:
            text = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if len(text) <= ENCODED_LIMIT:
                return text
    return nested


def enum(words):
    allowed = frozenset(words.split() if isinstance(words, str) else words)
    return lambda v: v if isinstance(v, str) and v in allowed else None


def pattern(expr, size=64):
    match = re.compile(expr).fullmatch
    return lambda v: v if isinstance(v, str) and len(v) <= size and match(v) else None


def either(*rules):
    def choose(value):
        for rule in rules:
            result = rule(value)
            if result is not None:
                return result
    return choose


def boolean(v):
    if type(v) is bool:
        return v


def count(v):
    if type(v) is int and 0 <= v <= 10**15:
        return v


def number(v):
    if type(v) in (float, int) and abs(v) <= 10**15 and math.isfinite(v):
        return v


def interval(v):
    if isinstance(v, list) and len(v) == 2 and all(number(x) is not None for x in v):
        return v.copy()


def fields(rule, names):
    return dict.fromkeys(names.split(), rule)


def numbered(data, prefix, schema, limit=32, start=1):
    out = {}
    for i in range(start, start + limit):
        base = f'{prefix}_{i}_'
        for suffix, rule in schema.items():
            key = base + suffix
            if key in data and (result := rule(data[key])) is not None:
                out[key] = result
    return out


uid = pattern(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
ref = pattern(r'(?:[SIDC][1-9]\d{0,6}|(?:SRC|C)-[1-9]\d{0,6})')
letter = pattern('[A-Z]')
status = enum('absent idle closed editing active ready pending awaiting_confirmation queued running succeeded '
              'cancelled interrupted failed unknown completed canceled canceling stopping stopped unavailable '
              'ok rejected error skipped partial empty blocked observed needs_confirmation needs_input needs_source available missing invalid '
              'not_found ambiguous found resolved imported review saved created updated deleted configured '
              'need_confirm need_annotation need_preprocess draft submitted paused input confirmed expired '
              'preview unverified changed result_invalid verified working approved finished no_test')
task = enum('classification regression')
target = enum('classification regression none')
usage = enum('none independent development development_test development_regression independent_test validation test exploratory')
unit = enum('spectrum region center_pixel image sample pixel observation')
group = enum('auto confirmed_sample row batch source image sample region object group none')
models = enum('plsda lda svm rf cnn1d plsr svr rfr pls')
operator = enum('raw sg1 sg2 snv savgol sg_smooth sg_derivative smooth derivative msc center standard_scale '
                'standardize normalize minmax standard l2 pca ica absorbance continuum band_select band_aggregate '
                'resample baseline detrend none unsupported')
operation = enum('read write preflight')
source = enum('image training table native recipe workspace project csv draft current selection experiment inference')
kit = enum(KIT_NAMES)
kind = enum('answer query draft experiment regression study inference')
method = enum('pixel block block_3x3 block_5x5 region_mean region_median eroded_mean cluster clustering '
              'kmeans sam screen automatic manual threshold band superpixel reference brightness_edges '
              'nearest linear spline convex_hull endpoints vip spa explicit snv standard minmax vector area none')
mode = enum('compare revise correct inspect prepare clarify view apply preview edit create replace cancel '
            'advance resume together images group mapping audit keep discard none brightness_edges full split '
            'model_holdout box IMAGE MAPPED MIXED count width_nm intervals interp mirror nearest constant wrap')
op_fields = dict(op=operator, method=method, mode=mode, reducer=enum('mean median'),
                 **fields(count, 'version window window_length polyorder derivative deriv order ddof n_components '
                                 'top_k n_bands random_state bands_per_group polynomial_order'),
                 **fields(number, 'delta delta_nm epsilon threshold width_nm start_nm stop_nm step_nm'),
                 intervals=many(obj(dict(start_nm=number, stop_nm=number)), 16))
pipeline = many(obj(op_fields), 24)
model = dict(scale=boolean, kind=models, kernel=enum('linear rbf poly sigmoid'), solver=enum('lsqr svd eigen'),
             gamma=either(number, enum('auto scale')), shrinkage=either(number, enum('auto')),
             **fields(count, 'n_components max_components n_estimators max_depth min_samples_leaf epochs batch_size max_iter '
                             'seed random_state cv_folds folds n_neighbors'),
             **fields(number, 'C c epsilon learning_rate alpha confidence_threshold dropout'))
comparison = dict(window=count, polyorder=count, preprocessing=many(operator, 8), models=many(models, 8), seed=count, folds=count)
split = fields(either(count, boolean), 'train test')
scope_note = enum(['按行留出，未验证跨独立样品、来源或批次的泛化。', '另一张表，未重划训练行。分组编号或表不同本身不能证明实物独立。',
                   '独立测试', '开发复现核验', '按行留出', '同表留出', '另一张表'])
partition = dict(external_test=boolean, group_kind=group, evaluation_scope=scope_note,
                 split_method=enum('external_table same_table train_only random stratified group tail tail_per_class '
                                   'random_rows random_groups manual manual_groups stratified_random specified_groups class_tail'),
                 **fields(count, 'train_rows test_rows train_groups test_groups'),
                 **fields(uid, 'train_source_table_id test_source_table_id'))
page = dict(**fields(count, 'total count page pages page_size page_count total_count offset next_offset first_items shown'),
            **fields(boolean, 'truncated has_more empty'))
metric = dict(**fields(count, 'n correct'), **fields(number, 'accuracy macro_f1 kappa r2 rmse mae bias rpd '
                                                         'precision recall f1 balanced_accuracy weighted_f1'),
              evaluation_unit=unit, purpose=usage, csv_group_kind=group)
score = dict(**fields(number, 'cv_f1 cv_accuracy cv_precision cv_recall cv_rmse cv_r2 train_accuracy '
                              'test_accuracy test_rmse test_r2'))
capabilities = dict(model_holdout_available=boolean, spatial_holdout_regions=count,
                    reserved_images_available=boolean, reserved_image_count=count)
archive = dict(status=status, task_type=task, model_kind=models, evaluation_unit=unit, test_usage=usage, grouping=group,
               **fields(uid, 'experiment_id model_id source_table_id'), **partition, **score, **capabilities)
column = pattern(r'C[1-9][0-9]{0,5}')
sampling_method = enum('patch_mean neighborhood_mean region_mean region_median eroded_mean region_center stride region_cluster specified_pixels')
table = dict(table_id=uid, target_kind=target, group_kind=group, wavelength_range_nm=interval,
             **fields(count, 'n_bands spectrum_rows distinct_sample_ids source_count missing_targets class_count '
                             'batch_count distinct_batch_ids region_count'), sample_grouped=boolean, has_target=boolean,
             storage_kind=enum('csv_v3 legacy_readonly'), origin=enum('project_csv extraction'),
             quantity=enum('dn reflectance absorbance radiance transmittance intensity transformed unknown'),
             processing=enum('known unknown'),
             input_check=enum('元数据不可核实 该表已拟合或处理历史未知 输入组织方式或邻域不符 波长缺失或不匹配 表格取谱方式或参数与训练时不一致。 exact_bands linear nearest spline'),
             stage=enum('raw raw_dn reflectance absorbance calibrated preprocessed processed unknown'),
             fit_scope=enum('none train train_fold exploratory training train_only unknown'),
             sampling_method=sampling_method, patch_size=count, shared_images=count, shared_source_ids=count,
             prediction_scope=enum('reserved candidate unverified'),
             archived_roles=many(enum('train test independent_test development_regression'), 4))
csv = dict(source_ref=ref, table_id=uid, target_kind=target, stage=enum('probe review imported input'),
           **fields(count, 'n_samples n_bands rows row_count column_count feature_count header_row'),
           **fields(boolean, 'ready has_target unlabeled_confirmed'),
           **fields(column, 'target_col_ref batch_col_ref sample_col_ref source_col_ref feature_col_start feature_col_end'),
           columns_json=encoded(many(obj(dict(ref=column, **fields(count, 'empty_count unique_count numeric_count'),
                                              numeric=boolean)), 64)))
axis = dict(kind=enum('grid saved_native native train resample archive archived_axis crop'), method=enum('linear spline'),
            role=enum('train test'), start_nm=number, stop_nm=number, step_nm=number,
            declared_unit=enum('nm um'), train_only=boolean)
extraction = dict(region_method=enum('region_mean region_median eroded_mean'), evaluation_unit=unit,
                  non_overlapping=boolean, **fields(count, 'neighborhood erosion_radius sampling_stride max_per_class sampling_seed'))
ranges = many(obj(dict(start_nm=number, stop_nm=number)), 64)
configuration = dict(axis=encoded(obj(axis)), extraction=encoded(obj(extraction)), excluded_ranges_nm=encoded(ranges))
changed = enum('name csv_selection train test axis excluded_ranges_nm preprocessing model comparison additional_metrics test_usage '
               'sample_evaluation inference_numbers classes task_type')
header = dict(**fields(count, 'revision previous_revision latest_revision training_revision missing_count'),
              **fields(boolean, 'submitted ready active can_review can_run committed draft_changed turn_draft_changed fields_complete'),
              operation=operation, object_ref=enum('training new_training'), flow=enum('training inference study'),
              state=status, status=status, run_status=status, task_type=task, preflight=enum('existing requested rechecked'),
              test_usage=usage, experiment_id=uid, changed_fields=encoded(many(changed)))
write = dict(**header, **configuration, **partition, table_id=uid, test_table_id=uid, destination=enum('new replace'),
             split_counts=encoded(obj(split)), preprocessing=encoded(pipeline), model=encoded(obj(model)),
             comparison=encoded(obj(comparison)), adopted_study_id=uid, adopted_candidate_id=count)
issue_code = enum(CODE_DIAGNOSTICS)
reason_code = enum(REASON_DIAGNOSTICS)
parameter = enum('configuration undo study arguments field params version pipeline steps step action query target source source_ref source_refs '
                 'operation expected_revision revision draft_id task_type table_id table_ids test_table_id test_numbers '
                 'inference_numbers model_id experiment_id archive_id study_id candidate_id split_method scope '
                 'preprocessing preprocessing_edits preprocessing_edit replace_preprocessing comparison models model '
                 'shrinkage_mode test_usage test_fraction test_tail_per_class region_test_fraction axis input train '
                 'test quality foreground region wavelength_unit mapping_window_nm nearest_tolerance_nm classes '
                 'kind names name label mode operation method minimum radius density polarity edge_mode threshold '
                 'grouping evaluation_target folds task_type sampling n_clusters patch_size index based_on changes '
                 'page page_size limit offset kit group plans plan letter show detail topic status cube_id cube_ids '
                 'additional_metrics parameters extraction input_stage neighborhood evaluation_unit sg_order delta_nm '
                 'spectra_key wavelengths_key labels_key groups_key class_code key max_per_class sampling_stride '
                 'feature_col_start feature_col_end target_col_ref sample_col_ref batch_col_ref source_col_ref '
                 'training_draft draft_edit target_kind encoding values_stage values_quantity excluded_ranges_nm '
                 'min_mean min_std max_zero_fraction saturation region_method erosion_radius non_overlapping sampling_seed '
                 'top_min bottom_min left_min right_min profiles normalizations model_kinds sg_windows '
                 + ' '.join(STUDY_FAMILIES) + ' ' + ' '.join(op_fields) + ' ' + ' '.join(model))


def location(value):
    if isinstance(value, str) and len(value) <= 128 and re.fullmatch(
            r'preprocessing\[[0-9]{1,3}\](?:\.[a-z_]+)?', value) and ('.' not in value or parameter(value.split('.')[-1])):
        return value
    if isinstance(value, str) and len(value) <= 128 and all(
            parameter(s) or pattern(r'[0-9]{1,4}')(s) for s in value.split('.')):
        return value


error_fields = dict(error=issue_code, code=issue_code, issue_code=issue_code, issue_field=location, field=location,
                    **fields(boolean, 'retryable handler_completed effects_rolled_back committed draft_changed'),
                    **fields(count, 'revision latest_revision previous_revision completed_count'),
                    write_status=enum('unknown'), operation=operation, object_ref=header['object_ref'],
                    reason_code=reason_code, outcome=enum(OUTCOMES), next_action=enum(NEXT_ACTIONS))
rule = enum(FIELD_RULES)


def error_view(data):
    if not isinstance(data, dict):
        return {'error': 'TOOL_FAILED'}
    out = project(data, error_fields)
    if 'error' in data:
        # Rebuild even for old or tampered journal rows. No prose from the row crosses the boundary.
        out.pop('reason_code', None)
        out.update(resolve_diagnostic(out.get('error'), data))
    out.update(numbered(data, 'field', dict(location=location, rule=rule), 8))
    for index in range(1, 9):
        prefix = f'field_{index}_'
        diagnostic = field_diagnostic(out.get(prefix+'rule'), data.get(prefix+'expected'))
        if diagnostic:
            out[prefix+'expected'], out[prefix+'message'] = diagnostic
            if index == 1 and out.get('error') in ('TOOL_ARGS_INVALID', 'INVALID_OPERATOR_PARAMS'):
                out['reason'] = out['detail'] = diagnostic[1]
    if out.get('available_refs'):
        out['detail'] = out['reason'] + '可用引用包含 ' + out['available_refs']
    if out.get('error') == 'EXPERIMENT_DRAFT_CONFLICT':
        out.update(project(data, {key: write[key] for key in ('comparison', 'model', 'preprocessing', 'split_counts')}))
    if out.get('write_status') == 'unknown' or out.get('error') == 'WRITE_RESULT_UNKNOWN':
        out.update(write_status='unknown', retryable=False, next_action='check_request')
        out.pop('committed', None)
    return out


def keyed(key_rule, value_rule, limit=24):
    def clean(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if key_rule(key) and (safe := value_rule(item)) is not None:
                    result[key] = safe
                    if len(result) == limit:
                        break
            return result
    return clean


sample_status = {'need_annotation': '待保存标注', 'need_preprocess': '已标注，可配置训练',
                 'ready': '已标注，有当前有效配方结果'}
topic = enum('task annotation training inference study sampling task_query results progress errors empty '
             'references rounds stop summary overview current latest result coefficients parameters field '
             'model preprocessing extraction split status plan draft adoption batch classification foreground prediction')
observe = dict(error=issue_code, raw_status=status, topic=topic, detail=topic, query_domain=topic, status=status, conclusion=status, **page,
               **fields(count, 'ready failed completed running choices'))
planning = dict(stage=status, kind=enum('automatic labels references permission mapping freeze reuse task guide'),
                **fields(count, 'total affected target_count skipped failed empty'), ready=boolean,
                purification=boolean, recovered=boolean, outcome=status, issue_field=location, issue_code=issue_code)
task_state = dict(status=status, task_status=status, task_id=uid, complete=boolean, cancel_requested=boolean,
                  **fields(count, 'total completed succeeded failed skipped pending running event_count cursor '
                                  'completed_folds cv_folds progress processed'))
holdout_notice = enum([HOLDOUT_NOTICE])
trial = dict(stage=status, preview_source=source, preferred=letter, evidence=enum('L0 L1 L2 L3'),
             issue_field=location, issue_code=issue_code, outcome=status, mode=mode, ambiguous_op=operator,
             **fields(count, 'total common drawn_target drawn_background common_target common_background '
                             'paired sampled view_step groups count eligible included excluded missing page pages'),
             **fields(boolean, 'show_curves available truncated'))
for candidate in 'ABC':
    trial.update({candidate + '_' + k: number for k in
                  'threshold valid pixels coverage kept index score contrast hits false hits_delta false_delta '
                  'minimum radius density count mean std min max'.split()})
dimensions = fields(count, 'n_bands n_lines n_samples')
dataset = dict(**dimensions, id=uid, ref=ref, available=boolean,
               workflow_status=lambda v: sample_status.get(v) if isinstance(v, str) else None)
dataset_page = dict(**page, dataset_count=count, status=status)
workspace = dict(**fields(count, 'sample_count annotated_count current_recipe_result_count next_offset offset'),
                 requires_recipe_before_training=boolean, truncated=boolean)
selection = dict(**page, selection_ref=uid, ambiguous=boolean, checked_count=count, member_count=count, error_count=count)
canvas = dict(cube_id=uid, revision=count, status=status, annotation_method=method,
              **fields(count, 'n_classes n_regions blank_pixels labeled_pixels uncertain_pixels latest_annotation_version_no '
                              'effective_label_count restored_label_count latest_candidate_class_code latest_candidate_revision'),
              **fields(uid, 'latest_annotation_version_id latest_candidate_ref last_gesture_ref'),
              **fields(boolean, 'annotation_saved sam_available segmentation_ready regions_truncated'))
region = dict(cube_id=uid, revision=count, status=status, region_id=uid, class_code=count, marked_pixels=count,
              deleted=boolean, candidate_ref=uid, method=method, threshold=number, pixel_count=count, superpixels=count,
              below_queue_floor=boolean, queue_min_similarity=number, min_similarity=number)
recipe = dict(**fields(uid, 'draft_id source_recipe_version_id recipe_id recipe_version_id'),
              **fields(count, 'revision recipe_version_no version_count step_count'), selected=boolean,
              status=status, validation_valid=boolean, deleted=boolean)
run = dict(**fields(uid, 'run_id recipe_id recipe_version_id cube_id annotation_version_id submission_ref'),
           **fields(count, 'recipe_version_no succeeded failed retained_succeeded remaining_failed unknown_count'),
           status=status, error_code=issue_code)
adapter = enum('experiments.pipeline preprocess.image_run preprocess.matrix modeling.regression modeling.classification '
               'csv.preprocess spectral_tables.preprocess spectral_tables.modeling')
catalog_parameter = either(parameter, enum('clip wavelengths_nm tolerance_nm target_bands zero_std'))
selector = obj(dict(method=method, mode=mode, derivative=lambda n: n if count(n) in (0, 1, 2) else None))
operators = dict(adapter=adapter, count=count, operators_json=encoded(keyed(operator, obj(dict(
    parameters=many(catalog_parameter, 32), variants=many(either(selector, mode, method, operator)))))))


def operator_adapter(value):
    if isinstance(value, str):
        family, _, op = value.rpartition('.')
        if adapter(family) and operator(op):
            return value
    return adapter(value)


operator_defaults = {'default_' + key: rule for key, rule in op_fields.items() if key not in ('op', 'intervals')}
operator_defaults.update(default_clip=boolean, default_zero_std=enum('zeros error'))
training = dict(status=status, task_status=status, **fields(uid, 'run_id model_id training_run_id model_artifact_id '
                'dataset_version_id job_id plan_id'), **fields(count, 'revision member_count cv_folds n_components '
                'max_components seed completed_folds'), **fields(boolean, 'complete binding_complete ready'),
                test_ratio=number, split_strategy=enum('ks random'), cv_strategy=enum('kfold loo'), **score)
metrics = {prefix + k: rule for prefix in ('train_', 'test_', 'cv_') for k, rule in metric.items()}
model_info = dict(model_id=uid, run_id=uid, stage=enum('draft candidate production staging retired archived active'),
                  status=status, task_type=task, model_kind=models)
inference = dict(status=status, model_id=uid, inference_run_id=uid,
                 **fields(count, 'n_foreground n_pixels out_of_domain_count n_predictions'))
sampling = dict(preset=enum('raw snv l2'), current_batch=boolean, status=status, revision=count, method=method, target_kind=target, missing=parameter, ready=boolean,
                purpose=enum('classify inspect export'), auto_size=boolean, meets_goal=boolean,
                estimated_rows=count, covered=count, recommended=count,
                **fields(count, 'images regions step patch_size n_clusters radius seed max_per_class max_per_region '
                                'minimum_retained_pixels cube_count'), export_npz=boolean)
split_preview = dict(plan_ref=pattern('P[a-f0-9]{12}'), can_apply=boolean, parameters_valid=boolean,
                     no_change=boolean, inspect_only=boolean, test_numbers=many(count, 64), seed=count, fraction=number,
                     preview_mode=mode, discarded=boolean, combined=boolean, issue_code=issue_code, issue_field=location,
                     **fields(count, 'revision proposed_test proposed_train change_count matched candidate_trees issue_count'),
                     coverage=number, expired=boolean)
def study_pipeline(steps):
    # Never silently project a partially unknown pipeline as raw or as a shorter pipeline.
    if isinstance(steps, list) and len(steps) <= 16 and all(operator(step) is not None for step in steps):
        return list(steps)


study_row = dict(**fields(count, 'id rank sample_rank n_components'), model_kind=models,
                 preprocessing_ops=study_pipeline)
study = dict(grouping=enum('npz_group'), group_count=count, archive_check_partial=boolean, adopted_candidates_json=encoded(many(count, 32)),
             lineage_json=encoded(many(obj(dict(candidate_id=count, draft_revision=count, draft_active=boolean,
                         training_revision=count, experiment_id=uid, successful_inferences=count)), 21)), study_id=uid, status=status, training_revision=count, candidate_count=count, best=count,
             recommended=count, show_card=boolean, evaluation_target=enum('pixel sample'))


def study_view(data):
    """Apply the same score contract to live, replayed and system summaries."""
    if not isinstance(data, dict):
        return None
    out = project(data, study)
    if 'status' in data and data['status'] != 'succeeded':
        if data['status'] in ('failed', 'cancelled', 'interrupted'):
            out['error_code'] = study_receipt.failure_code(data)
        out.setdefault('status', 'unavailable')
        out.pop('best', None)
        out.pop('recommended', None)
        return out
    if 'candidates_json' not in data:
        out.pop('best', None)
        out.pop('recommended', None)
    if 'candidates_json' not in data and not any(k in data for k in ('scoring', 'protocol', 'evaluation_target')):
        return out or None
    meta = study_receipt.metadata(data)
    out.update(meta)
    sizes = data.get('validation_group_counts')
    if sizes is None:
        sizes = decode(data.get('validation_group_counts_json'))
    if checked := study_receipt.validation_group_counts(dict(out, validation_group_counts=sizes)):
        out['validation_group_counts'] = checked
    out['comparison_note'] = ('仅训练侧内部验证。单位、汇总口径或协议不同或未核实，不直接判优。'
                              'SD 为折间标准差，不能当标准误或合并分数的误差。误判对按匿名类别序号从真值指向预测。'
                              'best 为指标最佳编号，recommended 为规则推荐编号。仅按可用分数解读，未展示不代表不存在。')
    if 'candidates_json' not in data:
        return out
    rows = decode(data['candidates_json'])
    if not isinstance(rows, list):
        out.pop('best', None)
        out.pop('recommended', None)
        return dict(out, candidates_status='unavailable', candidates_shown=0, candidates_truncated=True)
    study_receipt.check_ranking(out, rows, meta, truncated=data.get('candidates_truncated') is True
                                or out.get('candidate_count', 0) > len(rows))
    # Fit a prefix into the existing encoded() budget even for rich old receipts.
    items, length = [], 2
    for row in rows[:32]:
        if not isinstance(row, dict) or not (item := project(row, study_row)):
            continue
        study_receipt.update_candidate(item, row, meta)
        text = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        length += len(text) + bool(items)
        if length > ENCODED_LIMIT:
            break
        items.append(text)
    total = out.get('candidate_count')
    truncated = len(items) < len(rows) or (total is not None and len(items) < total)
    if total is not None and total < len(rows):
        out.pop('candidate_count')
        total = None
    out.update(candidates_json='[' + ','.join(items) + ']', candidates_shown=len(items),
               candidates_status='available' if items or not rows else 'unavailable')
    if truncated or data.get('candidates_truncated') is True or total is not None:
        out['candidates_truncated'] = truncated or data.get('candidates_truncated') is True
    return out


label = pattern(r'(?:训练|分类训练|推理|寻优|采样|CSV 导入|数据接入|配置草稿|业务任务|回归方案|自动标注|操作审批|计划审批)'
                r'(?: · 修订 [0-9]{1,10})?(?: · (?:待补充|待审阅|待确认|待人工核对|已阻断|已训练，等待修改|已请求取消))?')
session = dict(**fields(count, 'pending_count confirmation_count training_draft_revision inference_revision plan_step'),
               **fields(status, 'training_draft_state inference_state latest_study_status training_task_status annotation_task_status'),
               plan_waiting=boolean, pending_json=encoded(many(label)), running_json=encoded(many(label)))
input_kind = enum('csv envi mat mat_v5 mat_v73 npz roi_images directory envi_directory reserved_images archive workspace project_csv '
                  'hdr img json dat raw 目录 不可读')
archive_field = dict(name=enum('X y Y x X_train X_test y_train y_test labels spectra wavelengths wavelengths_nm '
                               'groups group_ids sample_ids data features targets wavelength wave bands'),
                     dtype=pattern(r'(?:u?int|float|complex)(?:8|16|32|64|128)|bool'),
                     shape=pattern(r'[0-9]{1,10}(?: × [0-9]{1,10}){0,3}'), is_3d_cube=boolean, supported=boolean)
spatial = dict(axis=enum('vertical horizontal'), basis=enum('annotations image'), position=number,
               test_side=enum('before after'))
spatial_preview = obj(dict(**spatial, has_overrides=boolean, override_count=count))
foreground_input = dict(mode=enum('none brightness_edges'), wavelengths_nm=many(number, 32),
                        **fields(count, 'left_min right_min top_min bottom_min edge_search_columns'),
                        **fields(number, 'threshold edge_bad_fraction edge_low edge_high'))
spectrum_input = dict(kind=input_kind, wavelength_unit=enum('nm um'), input_stage=enum('spectra neighborhood_mean'),
                      **extraction, quality=obj(fields(number, 'min_mean min_std max_zero_fraction saturation')),
                      **fields(number, 'mapping_window_nm nearest_tolerance_nm'),
                      **fields(archive_field['name'], 'spectra_key wavelengths_key labels_key groups_key'))
inference_input = dict(**spectrum_input, foreground=obj(foreground_input), wavelengths_nm=many(number, 64),
                       encoding=enum('utf-8-sig gb18030'),
                       region=obj(dict(mode=enum('full model_holdout split box'), axis=spatial['axis'],
                                       position=number, side=spatial['test_side'],
                                       **fields(count, 'row_start row_end col_start col_end'))))
additional_metrics = many(enum('kappa weighted_f1 balanced_accuracy'))
inspect_input = dict(source_ref=either(ref, uid), kind=input_kind, available=boolean, file_count=count,
                     inspected_files=count, truncated=boolean)
inspect_inference = dict(source_ref=either(ref, uid), archive_format=input_kind, envi_metadata_available=boolean,
                         **fields(count, 'csv_files csv_rows npz_files mat_files envi_files envi_bands draft_revision'),
                         envi_wavelength_min=number, envi_wavelength_max=number, envi_wavelength_unit=enum('nm um'),
                         csv_has_metadata=boolean, restart_requested=boolean)


def confusion_counts(value):
    if not isinstance(value, dict):
        return None
    labels, rows = value.get('labels'), value.get('rows')
    if not (isinstance(labels, list) and 0 < len(labels) <= 32 and all(count(n) is not None for n in labels)
            and len(set(labels)) == len(labels) and isinstance(rows, list) and len(rows) == len(labels)):
        return None
    result = []
    for label, row in zip(labels, rows):
        if not isinstance(row, dict) or count(row.get('true_label')) != label:
            return None
        cells = row.get('counts')
        if not isinstance(cells, list) or len(cells) != len(labels) or any(count(n) is None for n in cells):
            return None
        result.append(dict(true_label=label, counts=cells.copy()))
    return dict(labels=labels.copy(), rows=result)


split_checks = dict(status=enum('skipped unavailable no_test preflight completed'), managed_holdout=boolean,
                    region_holdout=boolean, duplicate_test_spectra=count, test_spectra=count, conflict_count=count,
                    duplicate_count=count,
                    physical_sample_independence=enum('unknown known_ids_disjoint declared_one_image_one_sample overlap'))

def result_metric(value):
    score = project(value, metric)
    matrix = confusion_counts(value.get('confusion')) if isinstance(value, dict) else None
    if matrix:
        counts = [row['counts'] for row in matrix['rows']]
        total = sum(map(sum, counts))
        correct = sum(row[i] for i, row in enumerate(counts))
        if total == score.get('n') and correct == score.get('correct', correct):
            score['confusion'] = matrix
    return score or None


facts = dict(experiment_id=uid, model_id=uid, task_type=task, test_usage=usage, archived_partition=obj(partition),
             model=obj(model), preprocessing=pipeline, metrics=obj(dict(train=result_metric, test=result_metric)),
             split_checks=obj(split_checks))


def result_facts(value):
    from spectrumagent.experiments.inputs import split_check_text
    result = project(value, facts)
    checks = result.pop('split_checks', None)
    if checks and checks.get('status') in ('completed', 'preflight') and 'conflict_count' in checks:
        # Only the aggregate for the evaluated cohort may survive a second projection.
        n = result.get('metrics', {}).get('test', {}).get('n')
        duplicates = checks.pop('duplicate_test_spectra', None)
        total = checks.pop('test_spectra', None)
        previous = checks.pop('duplicate_count', None)
        if total is None and duplicates is None:
            total, duplicates = n, previous
        if n is not None and n == total and duplicates is not None and duplicates <= n:
            checks['duplicate_count'] = duplicates
        safe = dict(checks, test_spectra=n, duplicate_test_spectra=checks.get('duplicate_count'))
        safe.setdefault('physical_sample_independence', 'unknown')
        result['split_check_text'] = split_check_text(safe, show_conflicts=False)
    elif checks and checks.get('status') in ('no_test', 'skipped', 'unavailable'):
        result['split_check_text'] = split_check_text(checks, show_conflicts=False)
    if 'split_check_text' in result:
        result['split_checks'] = {k: v for k, v in checks.items() if k not in ('test_spectra', 'duplicate_test_spectra')}
    return result or None


origin_config = dict(train=obj(dict(kind=enum('roi_images npz managed_v1'), **extraction)),
                     model=obj(model), preprocessing=pipeline)
origin = dict(**origin_config, model_id=uid, run_id=uid, study_id=uid, candidate_id=count,
              study_origin=enum('无法确认 已找到来源'), model_and_preprocessing=enum('一致 有改动 无法核对'),
              total=count, classified=count, has_truth=boolean, distribution=many(count, 64),
              exclusions=obj(fields(count, 'brightness side_edges quality_or_neighborhood image_boundary')))


def inference_answer(facts):
    """Rebuild the explanation from typed fields. The local answer may contain user labels."""
    from .study_lineage import training_method
    if not facts.get('model_id') or not facts.get('run_id'):
        return None
    lines = [f"推理 {facts['run_id']} · 模型 {facts['model_id']}"]
    try:
        lines.append(training_method(facts))
    except (KeyError, TypeError, ValueError):
        # Some operators require local arrays for formatting, e.g. explicit bands.
        pass
    if facts.get('has_truth') is False:
        lines.append('无真值推理，覆盖率不代表准确率。')
    if facts.get('total') and 'classified' in facts:
        lines.append(f"覆盖率 {facts['classified'] / facts['total']:.2%}。")
    if facts.get('distribution'):
        lines.append('按归档类别顺序的预测分布（条数）' + '、'.join(map(str, facts['distribution'])))
    if excluded := facts.get('exclusions'):
        labels = dict(brightness='亮度', side_edges='侧边', quality_or_neighborhood='质量或邻域', image_boundary='图像边界')
        lines.append('未分类原因 ' + '、'.join(f'{labels[k]} {v}' for k,v in excluded.items()))
    return '\n'.join(lines)


evaluate = dict(status=status, revision=count, experiment_id=uid, mode=mode, minimum_valid=count,
                **fields(count, 'group_count image_count sample_count valid_count'), ready=boolean)
value_option = either(models, operator, mode, method, model['kernel'], model['solver'],
                      enum('auto scale true false 是 否 linear rbf poly shrinkage'))


def options(value):
    if isinstance(value, str) and len(value) <= 512:
        parts = value.split('、')
        if len(parts) <= 24 and all(value_option(p) for p in parts):
            return value


query = dict(**extraction, explicit_centers=boolean, step=count, op=operator, kernel=model['kernel'],
             current_values=encoded(obj({**model, **op_fields, **extraction})), choices=options, retryable=boolean, issue_field=location, issue_count=count, can_apply=boolean,
             next_action=enum('choose_step choose_field fix_arguments_and_retry'),
             scope=enum('假设切换或末尾追加 当前配置'),
             target=enum('candidate draft current saved'), topic=topic, field=location, current_model=models, issue_code=issue_code, outcome=status,
             **fields(number, 'minimum maximum increment'), value_type=enum('int float bool integer number string enum'),
             required=boolean, clearable=boolean, current=either(number, boolean, value_option),
             default=either(number, boolean, value_option))
band = dict(**trial, grouping=group, group_count=count, scheme=letter, objective=enum('object batch sample image'))
launch = dict(**header, **configuration, validation_issues=encoded(many(location)), preprocessing=encoded(pipeline), model=encoded(obj(model)), comparison=encoded(obj(comparison)), input_kind=input_kind, partition=encoded(obj(partition)), evaluation_scope=scope_note)
csv.update(feature_sections_json=encoded(many(obj(dict(col_start=column, col_end=column, count=count,
               wavelength_unit_candidate=enum('nm um'), **fields(boolean, 'strictly_increasing uniform_step wavelength_source_missing'),
               **fields(count, 'empty_count non_finite_count non_numeric_count'))))),
           group_candidates_json=csv['columns_json'], unlabeled_candidate=boolean,
           encoding=enum('utf-8 utf-8-sig gb18030'), needs_confirmation_json=encoded(many(parameter)), feature_wavelength_start=number,
           feature_wavelength_end=number, wavelength_unit=enum('nm um'), values_quantity=table['quantity'],
           layout_kind=enum('wide_spectral canonical_sa_csv_3'), target_candidates_json=csv['columns_json'],
           identifier_candidates_json=csv['columns_json'])
# Independent inventory. Adding a policy never grants an implicit model view.
VIEWS = {
    'goals.intent': dict(intent=enum('question clarify revise'), goal_version=count),
    'datasets.describe': dict(**dimensions, cube_id=uid, dataset_id=uid, dtype=archive_field['dtype'],
                              interleave=enum('bil bip bsq BIL BIP BSQ')),
    'datasets.list': dataset_page,
    'datasets.resolve': dict(match_count=count, status=status, cube_id=uid, dataset_ref=ref),
    'tools.enable_kit': dict(kit=kit, group=enum(EXPERIMENT_GROUPS), enabled=boolean),
    'workspace.current': workspace,
    'tasks.observe': observe,
    'ui.show': dict(status=status, version_count=count, view_kind=topic),
    'datasets.delete_preview': dict(status=status, **fields(count, 'cube_count directory_count total_bytes training_runs')),
    'datasets.import': dict(**dataset_page, existing_count=count, imported_count=count),
    'projects.paths_get': fields(boolean, 'output_configured output_set source_configured source_set'),
    'settings.llm_get': dict(configured=boolean, egress_enabled=boolean),
    'sources.list': dict(status=status, source_count=count),
    'sources.scan': dict(**page, status=status),
    'annotation.guide': planning,
    'automatic.plan': planning,
    'automatic.task': planning,
    'mapping.plan': planning,
    'labels.plan': planning,
    'references.plan': planning,
    'references.round': planning,
    'annotations.apply_candidate': region,
    'annotations.configure': canvas,
    'annotations.context': canvas,
    'annotations.draft_get': canvas,
    'annotations.edit_region': region,
    'annotations.mark_region': region,
    'annotations.open': canvas,
    'annotations.prepare': dict(cube_id=uid, status=status, superpixel_count=count, n_segments=count,
                                pca_components=count, compactness=number, threshold=number),
    'annotations.prepare_batch': task_state,
    'annotations.propose': region,
    'annotations.reject_candidate': region,
    'annotations.review': dict(cube_id=uid, superpixels=count, suspicious_count=count),
    'annotations.band_validation': band,
    'annotations.band_eligibility': band,
    'annotations.band_options': band,
    'annotations.band_preview': band,
    'annotations.sam_preview': trial,
    'annotations.observe': dict(**observe, **fields(count, 'saved dirty review unverified auto_complex_count')),
    'annotations.status_batch': selection,
    'annotations.task': task_state,
    'annotations.undo': region,
    'workspace.save_annotation': dict(status=status, annotation_method=method, cube_id=uid),
    'preprocess.adoption': dict(preview_source=source, adoption_plan=letter, revision=count, status=status),
    'preprocess.preview': trial,
    'preprocess.draft_get': recipe,
    'preprocess.draft_save': recipe,
    'preprocess.draft_update': recipe,
    'preprocess.operators': operators,
    'preprocess.recipe_create': recipe,
    'preprocess.recipe_delete': recipe,
    'preprocess.recipe_ensure': recipe,
    'preprocess.recipe_restore': recipe,
    'preprocess.recipe_select': recipe,
    'preprocess.recipes': dict(recipe_count=count, truncated=boolean),
    'preprocess.run_export': dict(status=status, run_id=uid, format=enum('mat npz csv')),
    'preprocess.run_get': run,
    'preprocess.runs': dict(**page, unknown_count=count, submission_ref=uid,
                            query_scope=enum(('指定运行编号', '指定样品的预处理记录', '本会话最近一次预处理提交', '本会话指定预处理提交'))),
    'workspace.preprocess': dict(**run, count=count, truncated=boolean),
    'workspace.recipe_edit': recipe,
    'labels.continuous_create': dict(id=uid, field_type=enum('continuous')),
    'modeling.coefficients': dict(model_id=uid, run_id=uid, n_bands=count, n_components=count),
    'modeling.infer': inference,
    'modeling.inference': inference,
    'modeling.metrics': {**training, **metrics},
    'modeling.register': model_info,
    'modeling.registry': page,
    'modeling.regress': training,
    'modeling.regression_plan_execute': training,
    'modeling.regression_plan_get': training,
    'modeling.regression_plan_review': training,
    'modeling.regression_plan_update': training,
    'modeling.run': {**training, **metrics},
    'modeling.runs': page,
    'modeling.set_stage': model_info,
    'modeling.target_set': dict(schema_id=uid, status=status),
    'modeling.targets': dict(count=count),
    'modeling.targets_import': fields(count, 'imported imported_count failed_count skipped_count'),
    'modeling.training_task': task_state,
    'experiments.session_summary': session,
    'experiments.archive_split': write,
    'experiments.csv_import_draft': csv,
    'experiments.csv_probe': csv,
    'experiments.csv_split': write,
    'experiments.csv_training_prepare': write,
    'experiments.data_profile': {},  # Dedicated profile_view
    'experiments.draft_cancel': dict(cancelled_draft=boolean, revision=count),
    'experiments.draft_get': {**launch, **query},
    'experiments.inspect': launch,
    'experiments.request_run': launch,
    'experiments.draft_resume': write,
    'experiments.draft_update': write,
    'experiments.group_split_preview': dict(split_id=uid, split_ready=boolean, train_count=count, test_count=count),
    'experiments.history_list': page,
    'experiments.input_inspect': inspect_input,
    'experiments.paired_training_prepare': write,
    'experiments.pairing_preview': dict(pairing_preview_id=uid, paired_training_available=boolean, replay_id=uid),
    'experiments.reuse_bands': write,
    'experiments.sampling_draft': sampling,
    'experiments.study_adopt': write,
    'experiments.study_cancel': dict(cancelled_preview=boolean),
    'experiments.study_prepare': dict(study_grid_json=encoded(obj(dict(
        profiles=many(enum('raw sg1 sg2 absorbance continuum')), normalizations=many(enum('none l2 snv msc standard_scale')),
        sg_windows=many(count), model_kinds=many(models),
        **fields(count, 'folds seed prepCount modelCount'), scoring=enum(['RMSE', '实物 pooled OOF', '观测级折均值'])))),
                                      training_revision=count, task_type=task, candidate_count=count, folds=count),
    'experiments.study_result': study,
    'experiments.tables_list': dict(checked_model_id=uid, model_sampling=sampling_method, model_patch_size=count,
                                    model_bands=count, tables_json=encoded(many(obj(table), 64))),
    'experiments.workspace_split_preview': split_preview,
    'experiments.workspace_split': write,
    'experiments.workspace_training_prepare': write,
    'experiments.explain_result': dict(archived_experiment_id=uid, experiment_id=uid, topic=topic,
                                       facts_json=encoded(result_facts), origin_json=encoded(obj(origin))),
    'experiments.history_compare': dict(first=uid, second=uid, comparable=boolean,
                                        **{p + k: v for p in ('first_', 'second_') for k, v in metrics.items()}),
    'experiments.history_select': dict(**archive, archived_experiment_id=uid),
    'experiments.sample_evaluation_get': evaluate,
    'experiments.sample_evaluation_update': evaluate,
    'experiments.inference_foreground_preview': dict(**trial, holdout_notice=holdout_notice),
    'experiments.inference_cancel': dict(cancelled_draft=boolean),
    'experiments.inference_get': dict(**launch, holdout_notice=holdout_notice, error=issue_code, query=topic, topic=topic, result_verified=boolean,
                                      model_id=uid, run_id=uid, target=either(status, topic)),
    'experiments.inference_inspect': inspect_inference,
    'experiments.inference_update': dict(**launch, holdout_notice=holdout_notice, model_id=uid, model_neighborhood=count, model_evaluation_unit=unit),
}
LOCAL = frozenset({'workspace.preflight', 'annotations.draft_add_region', 'annotations.draft_select_candidates',
                   'modeling.classification_infer', 'modeling.classification_result', 'modeling.classification_task'})
# Only in explicitly cited requests. Ordinary tool discovery never offers these.
alias = pattern(r'(?:模型|推理|投票|报告|训练方案|推理方案|训练|寻优|候选|影像组|影像|标注|光谱表|快照|预处理|处理|体检|方案)[1-9][0-9]*',32)
vote_scope = enum('ties all region')
reference_args = {
    'objects.inspect': dict(alias=alias),
    'objects.votes': dict(alias=alias,scope=vote_scope,region=count,offset=count),
    'objects.inference_draft': dict(model=alias,images=many(alias,32)),
}
reference_config = dict(**origin_config, revision=count,active=boolean,ready=boolean,task_type=task,
                        test_usage=usage,wavelength_range_nm=interval,excluded_ranges_nm=ranges,
                        missing=many(parameter),validation_issues=many(location))
EVENTS = {
    'objects.inspect': dict(alias=alias,kind=enum('model inference vote report training prediction task study candidate '
                            'group image annotation table snapshot preprocess operation profile plan'),
                            configuration=encoded(obj(reference_config)),**configuration,has_truth=boolean,
                            metadata_only=boolean,**fields(count,'revision images files total classified')),
    'objects.votes': dict(alias=alias,scope=vote_scope,total=count,offset=count,
                          counts_json=encoded(many(obj(dict(region=count,counts=keyed(pattern(r'[0-9]+'),count,512))),12))),
    'objects.inference_draft': dict(model=alias,images=count,revision=count,committed=boolean,submitted=boolean),
    'steps.change': dict(step=count, total=count, revision=count, waiting=boolean, advanced=boolean, draft_revision=count),
    'experiment.edit_review': dict(revision=count),
    'experiments.data_profile_presentation': {},
    'experiments.foreground_probe': dict(foreground_probe=boolean, holdout_notice=holdout_notice),
    'experiments.csv_import_presentation': csv,
    'experiments.run': dict(revision=count, status=status, recovered=boolean, experiment_task_id=uid),
    'band_trial_apply': dict(letter=letter, revision=count, added=count, before=count, evidence=trial['evidence']),
    'band_trial_select': dict(letter=letter, revision=count, added=count, before=count, evidence=trial['evidence']),
    'band_validation_start': band,
    'annotation.review': planning,
    'references.catalog': planning,
}


PAGES = {
    'datasets.list': ('dataset', dataset), 'datasets.resolve': ('match', dataset),
    'datasets.import': ('dataset', dict(id=uid, existing=boolean, lines=count, bands=count, samples=count)),
    'sources.list': ('source', dict(ref=ref, children=count)),
    'sources.scan': ('entry', dict(ref=ref, kind=input_kind, has_header=boolean)),
    'preprocess.operators': ('operator', dict(name=operator, version=count, adapter=operator_adapter,
                                             **operator_defaults,
                                             implemented=boolean, ai_enabled=boolean,
                                             fit_scope=enum('none train training train_only per_sample'))),
    'preprocess.runs': ('item', run), 'workspace.preprocess': ('item', run),
    'modeling.registry': ('item', model_info), 'modeling.runs': ('item', training),
    'experiments.history_list': ('item', archive),
    'annotations.context': ('class', dict(code=count, pixel_count=count)),
    'annotations.status_batch': ('item', dict(dataset_ref=ref, status=status, annotation_saved=boolean)),
}
for name in ('preprocess.draft_get', 'preprocess.draft_update', 'workspace.recipe_edit'):
    PAGES[name] = ('step', op_fields)


def record(raw):
    data = decode(raw)
    return data if isinstance(data, dict) else {}


def canonical(name):
    if not isinstance(name, str):
        return 'unavailable'
    if name.startswith('sa_'):
        name = name[3:].replace('__', '.')
    return name if name in VIEWS or name in EVENTS else 'unavailable'


def receipt(name, raw):
    name = canonical(name)
    data = decode(raw)
    if name == 'unavailable' or not isinstance(data, dict):
        return {'status': 'unavailable'}
    if (name in ('tasks.observe', 'experiments.inference_get')
            and data.get('status', data.get('raw_status')) in ('failed', 'interrupted', 'cancelled')
            and isinstance(data.get('error'), str) and data['error'] in TASK_REASONS
            and data.get('write_status') != 'unknown'):
        return {**project(data, VIEWS[name]), 'reason': TASK_REASONS[data['error']]}
    if data.get('error') or data.get('write_status') == 'unknown':
        return error_view(data)
    if name == 'experiments.study_result':
        return study_view(data) or {'status': 'unavailable'}
    if name in ('experiments.data_profile', 'experiments.data_profile_presentation'):
        from .profile_view import profile_view
        return profile_view(data)
    out = project(data, VIEWS.get(name, EVENTS.get(name)))
    if name == 'experiments.explain_result' and out.get('topic') == 'inference':
        if answer := inference_answer(record(out.get('origin_json'))):
            out['answer'] = answer
    if name in PAGES:
        start = 1 + out.get('offset', 0) if name == 'datasets.list' else 1
        out.update(numbered(data, *PAGES[name], limit=64, start=start))
    if name == 'workspace.current':
        out.update(numbered(data, 'sample', {'status': dataset['workflow_status']}, 128))
        if 'training_entry' in data:
            out['training_entry'] = ('建稿时核验标注和前景类别，回归需关联连续目标'
                                     if out.get('annotated_count') else '当前没有已确认标注的工作台样品')
    elif name == 'annotations.observe':
        if 0 < out.get('auto_complex_count', 0) <= 1000:
            out.update(issue_code='AUTO_COMPLEX', reason='连通域过多或轮廓过碎，调整参数仅预览失败图片，启动仍需确认。')
        if 'saved' in out:
            out['saved_basis'] = '本批已有正式版本的图片数，含以往保存。可用性由采样或建稿工具核实。'
    elif name == 'experiments.tables_list' and 'tables_json' in out:
        out['group_kind_note'] = '光谱行数、样品编号数和来源数不代表独立实物数。'
        if out.get('checked_model_id'):
            out['check_scope'] = '仅预检声明、波长及来源。只有 prediction_scope=candidate 可进一步核对，reserved 涉及留出，unverified 未核实。shared_images / shared_source_ids 为与建模来源重合的原图数 / 来源编号数，缺失不代表独立。'
    elif name == 'preprocess.recipes':
        for i in range(1, 33):
            prefix = f'recipe_{i}'
            if data.get(prefix + '_is_default') is True:
                out[prefix + '_source'] = '系统内置'
            if identifier := uid(data.get(prefix + '_id')):
                out[prefix + '_id'] = identifier
            out.update(numbered(data, prefix + '_step', dict(op=operator, version=count), 12))
    elif name == 'experiments.input_inspect':
        for i in range(1, 4):
            out.update(numbered(data, f'file_{i}_field', archive_field, 12))
            if fmt := input_kind(data.get(f'file_{i}_format')):
                out[f'file_{i}_format'] = fmt
    elif name == 'experiments.inference_inspect':
        out.update(numbered(data, 'field', archive_field, 12))
        columns = decode(data.get('csv_columns_json'))
        if isinstance(columns, list) and all(isinstance(c, str) for c in columns):
            out['csv_column_count'] = len(columns)
            # Project tables already bind columns through the validated metadata.
            if columns and len(columns) <= 512 and not (data.get('csv_has_metadata') and uid(data.get('source_ref'))):
                out['csv_columns_json'] = json.dumps([f'@C{i}' for i in range(1, len(columns)+1)])
            if data.get('csv_encoding') in ('utf-8-sig', 'gb18030'):
                out['csv_encoding'] = data['csv_encoding']
            if columns and all(c == f'f{i:06d}' for i, c in enumerate(columns, 1)):
                out.update(first_column=columns[0], last_column=columns[-1])
    elif name == 'experiments.inference_get' and out.get('fields_complete') and (
            out.get('can_run') is False and out.get('ready') is False):
        out['verification'] = '字段齐全，但尚未通过可执行性核验。请先核对模型与输入，不可请求确认执行。'
    elif name == 'experiments.draft_get' and out.get('state') == 'absent':
        from .experiment_context import EMPTY_PLAN
        out['plan_summary'] = EMPTY_PLAN
    elif name == 'experiment.edit_review':
        out['proposed'] = True
    if name in ('experiments.input_inspect', 'experiments.inference_inspect'):
        prefix = 'file_1_' if name == 'experiments.input_inspect' else ''
        for i in range(1, 13):
            key = f'{prefix}field_{i}_name'
            if key not in out and isinstance(data.get(key), str):
                out[key] = f'@F{i}'
    if name in VIEWS and VIEWS[name] is write and out.get('group_kind'):
        from spectrumagent.experiments.csv_training import GROUP_NAMES
        if basis := GROUP_NAMES.get(out['group_kind']):
            out['split_basis'] = basis
    return out or {'status': 'unavailable'}


def historical(name, raw):
    name = canonical(name)
    out = receipt(name, raw)
    if 'error' in out or out.get('write_status') == 'unknown':
        # Already projected by error_view. Success-specific filters would lose the diagnosis.
        return dict(out, historical=True)
    if name == 'workspace.current':
        return dict(historical=True, refresh=name)
    if name == 'experiments.tables_list' and 'tables_json' in out:
        rows = decode(out['tables_json'])
        original = decode(record(raw).get('tables_json'))
        length = len(original) if isinstance(original, list) else len(rows)
        out.update(refresh=name, count=length, truncated=length > 32,
                   tables_json=encoded(many(obj({k: table[k] for k in (
                       'table_id', 'target_kind', 'spectrum_rows', 'distinct_sample_ids', 'source_count')}), 32))(rows))
    if name in ('experiments.input_inspect', 'experiments.inference_inspect'):
        out = {key: value for key, value in out.items() if not key.endswith('_name') and key != 'csv_columns_json'}
        out['refresh'] = name
    if name == 'experiments.history_list':
        out = {k: v for k, v in out.items() if k in page or k in error_fields or k.endswith(
            ('_experiment_id', '_task_type', '_source_table_id', '_evaluation_scope'))}
        out['refresh'] = name
    if name == 'experiments.explain_result':
        out.pop('facts_json', None)
        out.pop('origin_json', None)
        out.pop('answer', None)
        out['refresh'] = name
    if name == 'annotations.observe':
        for key in ('saved', 'saved_basis', 'dirty', 'review', 'unverified'):
            out.pop(key, None)
    if name == 'datasets.list':
        out = {k: v for k, v in out.items() if not k.endswith('_workflow_status')}
    if name == 'preprocess.recipes':
        return out  # legacy envelope marks the entire event as recorded
    if out.get('operation') in ('write', 'read', 'preflight'):
        out = {k: v for k, v in out.items() if k in header or k in error_fields or k.startswith('field_')}
    # A previous lookup must not re-offer a transient selection or source binding.
    for key in ('plan_ref', 'selection_ref', 'candidate_ref', 'latest_candidate_ref', 'last_gesture_ref', 'pairing_preview_id'):
        out.pop(key, None)
    return dict(out, historical=True)


# Argument echoes are explanations of an attempted operation. Never echo arbitrary
# model text, local defaults, source identities or raw invalid arguments.
def arguments(call):
    name = canonical(call.get('name'))
    args = call.get('arguments')
    schema = VIEWS.get(name, EVENTS.get(name))
    if schema is None or not isinstance(args, dict):
        return {}
    if name in reference_args:
        return project(args, reference_args[name])
    if name == 'tools.enable_kit':
        return project(args, dict(kit=kit, group=enum(EXPERIMENT_GROUPS)))
    if name == 'steps.change':
        return project(args, dict(action=mode, revision=count, step=count, kind=kind, kinds=many(kind)))
    if name == 'experiments.draft_get':
        return project(args, dict(query=obj(dict(topic=topic, field=location, step=count))))
    if schema is write or name in ('experiments.request_run', 'experiments.inspect', 'experiments.inference_update'):
        allowed = dict(expected_revision=count, flow=header['flow'], preprocessing=pipeline,
                       model=obj(model), comparison=obj(comparison), task_type=task, test_usage=usage,
                       seed=count, test_fraction=number, continue_planning=boolean)
        if name == 'experiments.draft_update':
            edit = dict(action=enum('update insert remove append move'), index=count, to_index=count, step=obj(op_fields))
            allowed.update(train=obj(spectrum_input), test=obj(spectrum_input), additional_metrics=additional_metrics,
                           replace_preprocessing=boolean, reset=boolean, undo=boolean, isolation_goal=enum('object batch'),
                           sample_evaluation=obj(dict(mode=enum('IMAGE MAPPED MIXED'), minimum_valid=count)),
                           axis=obj(axis), excluded_ranges_nm=ranges, preprocessing_edits=many(obj(edit), 24),
                           test_numbers=many(count, 1000), inference_numbers=many(count, 1000))
        elif name == 'experiments.inference_update':
            allowed.update(model_id=uid, reset=boolean, clone_closed=boolean, probe_id=uid, input=obj(inference_input))
        elif name == 'experiments.workspace_split':
            allowed.update(test_numbers=many(count, 1000), region_test_fraction=number, goal=enum('object batch'),
                           spatial=obj(dict(**spatial, shift=number, image_number=count)))
        return project(args, allowed)
    if name == 'preprocess.operators':
        return project(args, dict(adapter=adapter, op=operator, version=count, params=obj(op_fields)))
    if schema in (trial, band, planning):
        return project(args, dict(mode=mode, source=source, method=method, plan=letter, view_step=count,
                                  operation=enum('start adjust capabilities clarify verify view'),
                                  minimum=number, radius=number, density=number, sam_trial_letter=letter))
    if schema is recipe:
        return project(args, dict(expected_revision=count, steps=pipeline))
    if name == 'experiments.study_prepare':
        return project(args, study_spec)
    if name == 'experiments.sampling_draft':
        return project(args, sampling)
    return project(args, dict(page=count, offset=count, limit=count, query=topic, topic=topic, detail=topic,
                              action=enum('get events cancel retry_failed continue_remaining'), mode=mode))


study_spec = dict(edit=boolean, edit_study=boolean, reuse_study_id=uid, archive_id=uid,
                  folds=count, seed=count, grouping=group, task_type=task, evaluation_target=study['evaluation_target'],
                  profiles=many(operator), normalizations=many(operator), model_kinds=many(models),
                  components_min=count, components_max=count, center=boolean, include_current_preprocessing=boolean,
                  sg_windows=many(count, 8), svm_kernels=many(model['kernel']), svm_c=many(number, 8),
                  rf_n_estimators=many(count, 8), rf_max_depths=many(count, 8, keep_null=True),
                  cnn_epochs=many(count, 8), cnn_learning_rates=many(number, 8), svr_epsilon=number, svr_max_iter=count,
                  sample_minimum_valid=count, sample_mode=mode,
                  sampling=enum('inherit pixel block_3x3 block_5x5 region_mean region_median eroded_mean'))
event = dict(**error_fields, step_count=count, status=status, action=enum('approve reject skip rollback confirm cancel'),
             decision=enum('approve reject confirm cancel'), phase=enum('acting dispatch draft sampling csv_branch '
             'planning review committed query reading pending plan_edit'), stopped=boolean, prior_request_status=status,
             separate_draft=obj(dict(saved_revision=count)), verified_draft=obj(dict(source=source, revision=count)))
progress = dict(domain=enum('sampling'), status=status, request_status=status, table_id=uid,
                next=enum('ask_sampling_parameters await_user_review wait_for_task check_project_tables verify_table'))

