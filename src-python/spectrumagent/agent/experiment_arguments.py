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
    return isinstance(args, dict) and 'query' in args


def parameter_question(raw, pending):
    """Narrow inquiry turns to reads. Never derive parameter values or grant an edit."""
    text = PATHS.sub(' ', raw or '').lower()
    if re.search(r'寻优|归档|推理|配方|试算|重新预览|改成|改为|设为|换成|作为测试|做测试|预检|'
                 r'(?:窗口|步长|树数|半径|深度|叶节点)\s*(?:用|=|调到)?\s*\d+.*(?:先看|预览)', text):
        return False
    topic = re.search(r'窗口|sg|阶数|导数|间距|主成分|pca|选带|波段选择|top_k|随机森林|树数|树深|'
                      r'svm|核函数|gamma|参数|取谱|腐蚀|步长|邻域|无重叠|每类上限', text)
    return bool((topic or pending and re.search(r'这两个|这俩|这两种|两个值|选项|修正', text)) and re.search(
        r'最大|最小|多少|范围|支持|合法|为什么|为何|哪些|区别|差别|怎么选|如何选|能否|能一起|'
        r'可以.*吗|默认值|上限是多少|下限是多少|有什么不同|解释|能用吗', text))


def image_read_only(raw, *, workspace, pending=False):
    """A negative permission boundary, never a parser for members or a write grant."""
    text = PATHS.sub(' ', raw or '').strip().lower()
    if not text or any(word in text for word in ('csv', 'npz', '.mat', '外部目录')):
        return False
    # This gate only removes write access. The model supplies all actual edits.
    groups = (('窗口', 'sg', '阶数', '导数', '预处理', '平滑', '标准化', 'snv', 'pca', '聚合'),
              ('模型', '随机森林', '棵', '树深', 'svm', '核函数', '潜变量', 'pls', 'cnn', '超参数'),
              ('取谱', '邻域', '步长', '采样', '区域均值', '区域中位数', '腐蚀均值'))
    fields = sum(any(term in text for term in group) for group in groups)
    partition = any(term in text for term in ('划分', '测试', '留出', '分组', 'test', 'split'))
    if pending and ('不变' in text or '刚才' in text or '放弃' in text or '算了' in text):
        return True
    if not partition and any(term in text for term in ('寻优', 'study', '历史实验', '归档', '推理')):
        return False
    if pending and fields:
        return True
    if isinstance(pending, dict) and pending.get('combined') and not any(
            term in text for term in ('历史', '归档', '推理', '标注', '寻优结果', '其他任务')):
        return True
    if fields and (workspace or partition and ('张' in text or '图片' in text)) and (
            fields > 1 or partition or any(term in text for term in (
                '先看', '看看', '预览', '预检', '试算', '试试', '比较', '对比', '不改', '别改',
                '不保存', '不要保存', '先别', '暂不', '怎么样', '能否', '？', '?', 'preview'))):
        return True
    if any(word in text for word in ('空间', '分界线', '区域划分', '图内', '随机区域', 'roi')):
        return False
    image = bool(re.search(r'图片|整图|[\d一二三四五六七八九十两]+\s*(?:张|幅|号图)|\bimages?\b', text))
    split = any(term in text for term in ('划分', '留出', '测试', '训练集', 'split', 'test'))
    if pending and not split and (image or re.fullmatch(r'(?:好[的啊]?|可以|就这个|应用|确认)[。！! ]*', text)):
        return True
    if pending and not image and ('划分' in text or '预览' in text):
        return True
    if not (image and split or workspace and ('划分' in text or '留出' in text or
            image and '换' in text or split and not any(w in text for w in ('指标', '结果', '寻优', '精度')))):
        return False
    return bool(re.search(r'只读|预览|试算|试试|试一|看看|先看|看下|看一下|比较|对比|假设|如果|会怎样|怎么样|'
                          r'(?:不(?:要|用)?|别|勿)(?:直接|先|再)?(?:改|动|保存|写|应用|提交)|'
                          r'查看|查询|当前.{0,8}(?:怎么|哪些|几张)|[？?]|preview|what if|compare|dry run', text))


RESULT_TOPIC_HINT = ('训练归档的成绩、过拟合或可靠性请用 topic="result" 并保留 experiment_id。'
                     '查询会话推理请用 topic="inference" 并省略 experiment_id。')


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
        if (query.get('target', 'draft') == 'draft' and '正式' not in raw and
                (re.search(r'刚才.*预览|预览里|候选里|上次.*预览', raw) or
                 context.pending_split and re.search(r'这两个|这俩|这两种|刚才|上次|候选', raw))):
            raise DataError('WORKSPACE_PLAN_REFERENCE_REQUIRED', '请明确引用当前候选。')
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
        if pending.get('plan_ref') and (pending.get('combined') or arguments.get('changes')) and (
                not arguments.get('based_on') and arguments.get('mode') not in ('audit', 'mapping')):
            raise DataError('TOOL_ARGS_INVALID', '续改请引用当前候选。')
        if arguments.get('mode') == 'discard':
            from .authorization import unquoted
            text = unquoted(raw)
            if not re.search(r'放弃|算了|取消|丢弃|discard', text, re.I) or re.search(
                    r'别|不|不要|[?？]|是否', text):
                raise DataError('INVALID_SPLIT', '请在当前卡片明确选择放弃预览。')
    if name == 'experiments.workspace_split' and arguments.get('test_numbers') is not None:
        from .authorization import unquoted
        text = unquoted(PATHS.sub(' ', raw))
        if (image_read_only(text, workspace=True, pending=bool(context.pending_split)) or
                context.pending_split and not re.search(r'测试|训练|留出|\b(?:test|train|holdout)\b', text, re.I)):
            raise DataError('TOOL_ARGS_INVALID', '未授权直接改写整图划分。请单独试算，应用已有预览须点击卡片。')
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
        if context.workspace_revision is not None and not arguments.get('reset'):
            # A mixed write is never an acceptable substitute for a single preview.
            parts = (bool(arguments.get('model')),
                     any(key in arguments for key in ('preprocessing', 'preprocessing_edit', 'preprocessing_edits')),
                     any(key in arguments for key in ('train', 'test')))
            if sum(parts) > 1 or len(arguments.get('preprocessing_edits') or []) > 1:
                context.image_read_only = True
                raise DataError('TOOL_ARGS_INVALID', '工作台组合修改必须先预检。')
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
