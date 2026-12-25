"""Experiment-only argument checks, after schema validation and before reference resolution."""
import json
import re

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments.language import PATHS
from .llm import _json

IMAGE_PREVIEW = 'experiments.workspace_split_preview'
IMAGE_READS = frozenset({IMAGE_PREVIEW, 'experiments.draft_get'})


def parameter_call(call):
    """Detect a query even in mixed batches before dispatching annotation previews.

    This check can only remove capabilities. The normal typed validation still runs.
    """
    if call.name != 'experiments.draft_get':
        return False
    try:
        args = json.loads(call.arguments_json)
    except ValueError:
        return True
    return isinstance(args, dict) and args.get('query') is not None


def preview_call(call):
    if call.name != IMAGE_PREVIEW:
        return False
    try:
        args = json.loads(call.arguments_json)
    except ValueError:
        return True
    return not isinstance(args, dict) or args.get('mode') != 'discard'


RESULT_TOPIC_HINT = ('训练归档的成绩、过拟合或可靠性请用 topic="result" 并保留 experiment_id。'
                     '查询会话推理请用 topic="inference" 并省略 experiment_id。')
MODEL_HINT = 'model_id 需要本项目已成功归档的完整模型编号。请核对 model_references 或 experiments.history_list，勿使用表或任务编号。'
TABLE_HINT = 'input.table_ids 需要本项目已有光谱表的完整编号。请用 experiments.tables_list 核对，勿使用模型编号。'


def validate_result_topic(topic, experiment_id):
    if topic == 'inference' and experiment_id:
        raise DataError('TOOL_ARGS_INVALID', RESULT_TOPIC_HINT)


def validate_arguments(context, name, arguments, raw):
    if name in ('experiments.inference_update','experiments.inference_cancel','experiments.inference_inspect'):
        from .foreground_intent import trial_request
        if trial_request(raw) or raw and re.search(r'(?:采用|带入|就用|选用).{0,12}(?:前景方案|前景试算|推理候选)',raw):
            raise DataError('OPERATION_NOT_AUTHORIZED','前景试算不允许编辑、替换输入或取消推理。')
    if name == 'experiments.explain_result':
        validate_result_topic(arguments.get('topic'), arguments.get('experiment_id'))
    if name == 'experiments.draft_get' and (query := arguments.get('query')):
        if query.get('expected_revision') is None and context.workspace_revision is not None:
            query['expected_revision'] = context.workspace_revision
        if query.get('target') == 'candidate' and (
                not query.get('plan_ref') or query['plan_ref'] != (context.pending_split or {}).get('plan_ref')):
            raise DataError('WORKSPACE_PLAN_EXPIRED', '候选已失效，请核对当前预览。')
    if name == IMAGE_PREVIEW:
        pending = context.pending_split or {}
        if context.workspace_revision is not None and arguments.get('expected_revision') is None:
            arguments['expected_revision'] = context.workspace_revision
        if arguments.get('based_on') and arguments['based_on'] != pending.get('plan_ref'):
            raise DataError('WORKSPACE_PLAN_EXPIRED', '候选已失效，请基于当前草稿重新预览。')
        if pending.get('expired') and re.search(r'不变|刚才|继续|上次|照旧|^(?:那就|就)?(?:改成|改为|用|选)\s*\d', raw):
            raise DataError('WORKSPACE_PLAN_EXPIRED', '上一份候选已过期，请基于当前草稿重新预览完整要求。')
        if arguments.get('mode') not in ('mapping', 'audit', 'discard'):
            _check_explicit_values(raw, arguments, pending)
        if pending.get('plan_ref') and not arguments.get('based_on') and arguments.get('mode') != 'audit':
            if arguments.get('mode') == 'mapping':
                raise DataError('WORKSPACE_PLAN_REFERENCE_REQUIRED', '当前还有划分候选，请先处理后再预览映射。')
            raise DataError('TOOL_ARGS_INVALID', '续改请引用当前候选。')
        if arguments.get('mode') == 'discard' and not arguments.get('based_on'):
            raise DataError('WORKSPACE_PLAN_REFERENCE_REQUIRED', '请指定当前预览。')
    if name == 'experiments.workspace_split' and arguments.get('test_numbers') is not None:
        _check_explicit_values(raw, arguments, {})
    identifiers = [arguments.get(key) for key in ('experiment_id', 'base_experiment_id') if arguments.get(key)]
    if identifiers:
        with connect_database(context.dialogue.database) as db:
            projects.require(db, 'session', context.owner)
            for identifier in identifiers:
                task = db.execute("""SELECT status, json_extract(snapshot, '$.experiment_id')
                    FROM experiment_task WHERE task_id=? AND session_id=? AND NOT EXISTS
                    (SELECT 1 FROM project_resource WHERE kind='experiment' AND resource_id=?)""",
                    (identifier, context.owner, identifier)).fetchone()
                if task:
                    detail = '请勿将 experiment_task_id 当作实验编号。'
                    if task[0] == 'succeeded' and projects.owned(db, 'experiment', task[1]):
                        detail += f'对应的 experiment_id 为 {task[1]}，解读当前实验也可省略 experiment_id。'
                    else:
                        detail += '请通过 experiments.history_list 核对已归档实验。'
                    raise DataError('TOOL_ARGS_INVALID', detail)
    packed = _json(arguments)
    if context.scrub_json(packed) != packed:
        raise DataError('TOOL_ARGS_INVALID', '工具参数只接受本机引用，请使用本轮已绑定的 S 或 I 编号。')
    if name == 'experiments.inference_update':
        from spectrumagent.experiments.inference_dialogue import READ_ONLY
        draft = context.inference.read(context.owner)
        if draft and (draft['run_id'] or not draft['active']):
            raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        if arguments.get('model_id') and not context.inference.archived_model(context.owner, arguments['model_id']):
            raise DataError('TOOL_ARGS_INVALID', MODEL_HINT)
        if table_ids := (arguments.get('input') or {}).get('table_ids'):
            with connect_database(context.dialogue.database) as db:
                projects.require(db, 'session', context.owner)
                project = projects.current(db)
                if any(not db.execute('SELECT 1 FROM spectral_table WHERE project_id=? AND id=?',
                                      (project, identifier)).fetchone() for identifier in table_ids):
                    raise DataError('TOOL_ARGS_INVALID', TABLE_HINT)
    if name == 'experiments.draft_update':
        if context.workspace_revision is not None and not arguments.get('reset'):
            # A mixed write is never an acceptable substitute for a single preview.
            parts = ('model' in arguments,
                     any(key in arguments for key in ('preprocessing', 'preprocessing_edit', 'preprocessing_edits')),
                     'train' in arguments or 'test' in arguments and not (
                         arguments.get('test_usage') == 'none' and arguments['test'] is None))
            if sum(parts) > 1 or len(arguments.get('preprocessing_edits') or []) > 1 or (
                    arguments.get('test_usage') is not None and any(parts)):
                context.image_read_only = True
                raise DataError('TOOL_ARGS_INVALID', '工作台组合修改必须先预检。')
        changes = dict(arguments)
        if edit := arguments.get('preprocessing_edit'):
            changes['preprocessing_edits'] = [edit]
        elif arguments.get('preprocessing'):
            changes['preprocessing_edits'] = [dict(step=step) for step in arguments['preprocessing']]
        _check_explicit_values(raw, {'changes': changes}, {})
        from .experiment_flow import validate_preprocessing_edit
        validate_preprocessing_edit(context.dialogue, context.owner, context.redact(raw), [
            {'name': name, 'arguments': arguments}])
    if name == 'experiments.study_prepare':
        from spectrumagent.experiments.study import check_extraction_request
        try:
            check_extraction_request(context.redact(raw))
        except ValueError as error:
            raise DataError('STUDY_PREPARE_INVALID', str(error)) from None


def _check_explicit_values(raw, arguments, pending):
    """Reject incomplete proposals for explicit numeric choices. Never infer a patch."""
    from .authorization import unquoted
    text = unquoted(PATHS.sub(' ', raw))
    changes = arguments.get('changes') or {}
    edits = changes.get('preprocessing_edits') or []
    windows = [s.get('window') for edit in edits if (s := edit.get('step')) and s['op'] == 'savgol']
    model = changes.get('model') or {}
    inherited = pending.get('parameters', {}) if arguments.get('based_on') else {}
    if 'model' not in changes.get('restore', []):
        model = {**inherited.get('model', {}), **model}
    # Only enforce an unambiguous assignment, not comparisons, ranges or step indices.
    window = re.findall(r'窗口(?:大小|长度)?\s*(?:改成|改为|调到|换成|设为|设置为|=|到|用)\s*([+-]?\d{1,12})(?![\d.])', text)
    if arguments.get('based_on') and (choice := re.fullmatch(
            r'(?:那就|就)?(?:改成|改为|用|选)\s*([+-]?\d{1,12})(?:[，, ]*其他不变)?[。！ ]*', text.strip())):
        issues = pending.get('parameter_issues') or []
        if len(issues) == 1 and issues[0].get('code') == 'sg_window':
            # Only accept a delta for the same step. Do not let a model replace the split or model.
            if (len(edits) != 1 or edits[0]['action'] != 'update' or
                    issues[0]['field'] != f"preprocessing[{edits[0].get('index')}].window" or
                    edits[0].get('step') != {'op': 'savgol', 'window': int(choice[1])} or
                    any(changes.get(k) for k in ('model', 'extraction', 'restore')) or
                    arguments.get('mode') is not None or arguments.get('test_numbers') is not None):
                raise DataError('TOOL_ARGS_INVALID', '请只修正原候选的窗口。')
    trees = re.findall(r'(?<![\d.])([+-]?\d{1,12})\s*棵', text)
    fixed = re.findall(r'第\s*(\d{1,9}|[一二三四五六七八九])\s*[张幅](?:图片|图像|图)?\s*(?:设为|作为|做|用作|用于)\s*测试', text)
    fixed = [n if n.isdecimal() else str('一二三四五六七八九'.index(n) + 1) for n in fixed]
    if (len(fixed) == 1 and (any(word in text for word in ('其余', '其他', '剩下')) or (window or trees)
            and not re.search(r'加上|也|追加|一起|保留', text))
            and not re.search(r'不(?:要)?(?:把|将)?第|别(?:把|将)?第|[、和与]\s*(?:第|\d)', text)
            and not (arguments.get('based_on') and arguments.get('mode') is None
                     and arguments.get('test_numbers') is None and pending.get('requested_test') == fixed[0])
            and arguments.get('test_numbers') != [int(fixed[0])]):
        raise DataError('TOOL_ARGS_INVALID', '预检遗漏或改变了用户指定的测试图片。')
    if ((len(window) == 1 and int(window[0]) not in windows)
            or (len(trees) == 1 and int(trees[0]) != model.get('n_estimators'))):
        raise DataError('TOOL_ARGS_INVALID', '预检遗漏或改变了用户指定的窗口或树数。')
