"""Experiment-only argument checks, after schema validation and before reference resolution."""
import json

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from .llm import _json

IMAGE_PREVIEW = 'experiments.workspace_split_preview'
IMAGE_READS = frozenset({IMAGE_PREVIEW, 'experiments.draft_get'})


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
IMAGE_HINT = ('图片引用无效，指定图片请使用当前 datasets.list 清单中的 D 引用。'
              '测试和仅推理编号分别放入 test_numbers 和 inference_numbers。')


def validate_result_topic(topic, experiment_id):
    if topic == 'inference' and experiment_id:
        raise DataError('TOOL_ARGS_INVALID', RESULT_TOPIC_HINT, reason_code='result_topic_mismatch')


def bind_revision(context, call, *, inherit_grid=True):
    """Supply an omitted lock from the same snapshot used to build this offer."""
    raw = call.arguments_json
    if call.name == 'experiments.draft_update' and context.initial_training:
        record = context.initial_training['record']
    elif call.name == 'experiments.inference_update':
        record = context.projected or context.infer or {}
    else:
        return raw
    try:
        args = json.loads(raw)
    except ValueError:
        return raw  # Report malformed input through the strict registry adapter.
    if not isinstance(args, dict):
        return raw
    revision = record.get('revision', 0)
    args.setdefault('expected_revision', revision)
    # An explicit edit to one comparison dimension is a patch against the
    # same pinned record. Never borrow candidates across steps or resets.
    grid = (record.get('document') or {}).get('comparison')
    changed = args.get('comparison')
    if (call.name == 'experiments.draft_update' and inherit_grid and grid and record.get('active')
            and not args.get('reset') and args['expected_revision'] == revision
            and isinstance(changed, dict) and changed.keys() & {'preprocessing', 'models'}):
        args['comparison'] = {**grid, **changed}
    return args


def validate_arguments(context, name, arguments, raw):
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
        if pending.get('plan_ref') and not arguments.get('based_on') and arguments.get('mode') != 'audit':
            if arguments.get('mode') == 'mapping':
                raise DataError('WORKSPACE_PLAN_REFERENCE_REQUIRED', '当前还有划分候选，请先处理后再预览映射。')
            raise DataError('TOOL_ARGS_INVALID', '续改请引用当前候选。', reason_code='plan_reference_required')
        if arguments.get('mode') == 'discard' and not arguments.get('based_on'):
            raise DataError('WORKSPACE_PLAN_REFERENCE_REQUIRED', '请指定当前预览。')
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
                    verified = None
                    detail = '请勿将 experiment_task_id 当作实验编号。'
                    if task[0] == 'succeeded' and projects.owned(db, 'experiment', task[1]):
                        verified = task[1]
                        detail += f'对应的 experiment_id 为 {task[1]}，解读当前实验也可省略 experiment_id。'
                    else:
                        detail += '请通过 experiments.history_list 核对已归档实验。'
                    failure = DataError('TOOL_ARGS_INVALID', detail, reason_code='task_not_experiment')
                    # Only the live correction may use the session- and project-checked ID.
                    failure.verified_experiment_id = verified
                    raise failure
    packed = _json(arguments)
    if context.scrub_json(packed) != packed:
        raise DataError('TOOL_ARGS_INVALID', '工具参数只接受本机引用，请使用本轮已绑定的 S 或 I 编号。',
                        reason_code='local_reference_required')
    if name == 'experiments.inference_update':
        from spectrumagent.experiments.inference_dialogue import READ_ONLY
        draft = context.inference.read(context.owner)
        if arguments.get('clone_closed'):
            if (not context.closed_inference or context.paths or not draft or draft != context.infer
                    or draft['revision'] != arguments['expected_revision']):
                raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        elif draft and (draft['run_id'] or not draft['active']):
            raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        if arguments.get('model_id') and not context.inference.archived_model(context.owner, arguments['model_id']):
            raise DataError('TOOL_ARGS_INVALID', MODEL_HINT, reason_code='invalid_model_reference')
        if table_ids := (arguments.get('input') or {}).get('table_ids'):
            with connect_database(context.dialogue.database) as db:
                projects.require(db, 'session', context.owner)
                project = projects.current(db)
                if any(not db.execute('SELECT 1 FROM spectral_table WHERE project_id=? AND id=?',
                                      (project, identifier)).fetchone() for identifier in table_ids):
                    raise DataError('TOOL_ARGS_INVALID', TABLE_HINT, reason_code='invalid_table_reference')
    if (name == 'experiments.draft_update' and 'preprocessing' in arguments
            and not arguments.get('reset') and not arguments.get('replace_preprocessing')):
        document = ((context.initial_training or {}).get('record') or {}).get('document') or {}
        existing = document.get('preprocessing') or []
        if existing and not document.get('comparison'):
            steps_text = '、'.join(f'{i}:{step.get("op", "?")}' for i, step in enumerate(existing, 1))
            raise DataError(
                'TOOL_ARGS_INVALID',
                f'当前草稿已有 {len(existing)} 步预处理（{steps_text}）。局部修改、新增、移除或调整顺序请用 '
                'preprocessing_edits 保留其他步骤；仅在明确替换完整处理链或清空预处理时传 replace_preprocessing=true。',
                reason_code='replace_preprocessing_required',
            )
