"""Experiment-only argument checks, after schema validation and before reference resolution."""
import re

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments.language import PATHS
from .llm import _json


RESULT_TOPIC_HINT = ('训练归档的成绩、过拟合或可靠性请用 topic="result" 并保留 experiment_id。'
                     '查询会话推理请用 topic="inference" 并省略 experiment_id。')


def validate_result_topic(topic, experiment_id):
    if topic == 'inference' and experiment_id:
        raise DataError('TOOL_ARGS_INVALID', RESULT_TOPIC_HINT)


def validate_arguments(context, name, arguments, raw):
    if name == 'experiments.explain_result':
        validate_result_topic(arguments.get('topic'), arguments.get('experiment_id'))
    if name in {'experiments.draft_resume', 'experiments.study_adopt'}:
        from .authorization import unquoted
        text = unquoted(PATHS.sub(' ', raw))
        if name == 'experiments.draft_resume':
            intent = r'恢复|继续编辑|回到|返回|切回|重新打开|重新审阅|重新核对|重新编辑|重开|重新激活|回去改'
        else:
            intent = r'采用|采纳|选用|应用|就用|选择|换用|使用|加载|(?:选|用|按)(?=.{0,12}(?:候选|最佳|最优|最高分|第?\d+号))'
        directives = re.split(r'[，,。；;\n]', text)
        if not any(re.search(intent, part) and not re.search(
                r'是否|如何|怎么|哪个|哪些|哪一|有没有|了吗|[？?]|查询|查看|展示|查一下|回顾|解释|告诉我|'
                r'(?:不|别|勿|未)(?:要|用|再)?(?:' + intent + ')', part) for part in directives):
            raise DataError('TOOL_ARGS_INVALID', '查询不会恢复训练或采用候选。请明确选择恢复原训练方案或采用指定候选。')
        if name == 'experiments.study_adopt':
            best = re.search(r'最高分|最佳|最优|最好|第一名|排名第一|最低误差|best', text, re.I)
            if not best and (arguments.get('candidate_id') is None or not re.search(
                    r'候选|方案|推荐|第[一二三四五六七八九十\d]+|#\d+|\d+号', text)):
                raise DataError('TOOL_ARGS_INVALID', '请指定有效候选编号，或明确采用最高分候选。')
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
    if name == 'experiments.draft_update':
        from .experiment_flow import validate_preprocessing_edit
        validate_preprocessing_edit(context.dialogue, context.owner, context.redact(raw), [
            {'name': name, 'arguments': arguments}])
    if name == 'experiments.study_prepare':
        from spectrumagent.experiments.study import check_extraction_request
        try:
            check_extraction_request(context.redact(raw))
        except ValueError as error:
            raise DataError('STUDY_PREPARE_INVALID', str(error)) from None
