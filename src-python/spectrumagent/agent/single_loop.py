"""Experiment and inference tools for the workflow loop."""
import json
import re
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments.classifiers import MODEL_NAMES
from spectrumagent.experiments.conversation import PATHS, describe, saved_native_wavelengths_nm
from spectrumagent.experiments.inputs import split_check_text
from .llm import ABSOLUTE_FRAGMENT, _json
from .session_summary import draft_status, workflow_state
from .tool_context import owner_session
from .tools import NoArguments, Reference, ToolInput
from .tools.experiments import ExperimentId

EXPERIMENT_READS = frozenset({
    'experiments.tables_list', 'experiments.csv_probe', 'experiments.draft_get', 'experiments.input_inspect', 'experiments.history_list', 'datasets.list', 'datasets.resolve',
    'experiments.study_result', 'experiments.session_summary', 'experiments.data_profile', 'preprocess.operators',
})
EXPERIMENT_WRITES = frozenset({
    'experiments.draft_cancel', 'experiments.csv_training_prepare',
    'experiments.sampling_draft', 'experiments.csv_import_draft', 'experiments.draft_update', 'experiments.workspace_split', 'experiments.csv_split',
    'experiments.archive_split', 'experiments.study_prepare',
    'experiments.pairing_preview', 'experiments.draft_resume', 'experiments.study_cancel', 'experiments.study_adopt',
    'experiments.paired_training_prepare', 'experiments.group_split_preview', 'experiments.workspace_training_prepare',
})
RESULTS_READS = frozenset({
    'experiments.history_list', 'experiments.history_select', 'experiments.history_compare',
    'experiments.sample_evaluation_get', 'experiments.explain_result', 'experiments.session_summary',
})
RESULTS_WRITES = frozenset({'experiments.sample_evaluation_update'})
INFERENCE_TOOLS = frozenset({
    'experiments.inference_get', 'experiments.inference_inspect', 'experiments.inference_update', 'experiments.inference_cancel',
    'experiments.history_list', 'experiments.tables_list', 'experiments.session_summary',
})
WRITES = EXPERIMENT_WRITES | RESULTS_WRITES | {'experiments.inference_update', 'experiments.inference_cancel'}
READS = EXPERIMENT_READS | RESULTS_READS | (INFERENCE_TOOLS - WRITES)
KITS = {
    'experiment': EXPERIMENT_READS | EXPERIMENT_WRITES,
    'results': RESULTS_READS | RESULTS_WRITES,
    'inference': INFERENCE_TOOLS,
}
WORKSPACE_ADDITIONS = {
    'annotation': frozenset({
        'annotations.open', 'labels.create', 'labels.update', 'labels.delete', 'labels.merge',
        'labels.samples', 'ui.show',
    }),
    'preprocess_recipe': frozenset({'ui.show'}),
    'regression': frozenset({'ui.show'}),
    'admin': frozenset({
        'sources.list', 'sources.scan', 'datasets.import', 'datasets.delete_preview', 'datasets.delete',
    }),
}

def plain_csv_request(text, paths):
    """Match a CSV attachment for ordinary import, excluding explicit auxiliary requests."""
    return (bool(paths) and all(Path(path).suffix.lower() == '.csv' for path in paths)
            and not re.search(r'不要|不用', text)
            and not re.search(r'清单|manifest|实物|目标值|连续量|测量值|排除|配对|中心|原图|推理', text, re.I))


def source_path_key(path):
    windows = PureWindowsPath(path)
    return windows if windows.is_absolute() else path


CORE_PROMPT = """连续量预测用 experiment 套件统一回归，回归残差为预测减实测，正 Bias 表示平均高估。
你是高光谱分析助手。只用提供的原生工具和核验事实，不编造数值或编号。会话绑定当前项目，不切换项目，不发送本地绝对路径、光谱矩阵或密钥。
按需调用 tools.enable_kit 展开套件并在同轮继续：experiment 分类与回归训练草稿、配对、划分和 Study；results 归档查询、比较、实物评价和结果解读；inference 分类与连续回归推理；annotation 标注和标签；admin 数据源、导入、删除和系统设置。
分类实验的预处理、模型、寻优和返回修改方案一律用 experiment，不引导到旧工作台预处理配方。回到编辑用 experiments.draft_resume，查询或采纳寻优用 experiments.study_result 或 experiments.study_adopt，取消待确认预览用 experiments.study_cancel。退出或放弃未提交的训练方案草稿用 experiments.draft_cancel，不要用 draft_update(reset=true) 清空成空白草稿。退出未提交的推理草稿用 experiments.inference_cancel。运行中的任务只能由用户在任务卡取消。
询问项目有哪些数据或使用已有 CSV、光谱表、采样表时，先用 experiments.tables_list 核对真实 table_id 和波段范围，原图另查 datasets.list。不要要求重传已导入的表。建方案用 experiments.csv_training_prepare(table_id=...)，推理用 experiments.inference_update(input={kind:'csv',table_ids:[...]})，体检用 experiments.data_profile(source_kind='project_csv',table_id=...)。
只有用户明确要求查看数据分布、质量、类间或类内差异时，才用 experiment 中的 experiments.data_profile。未指定来源时优先体检活跃训练草稿的训练侧，工具返回 needs_source 时再请用户选择项目 CSV。追问同一次体检时沿用已核验的汇总事实，只有需要新数据或重算时才再次调用。结果是探索性统计，无需另行确认，也不能据此宣称分类准确率。
查询、比较归档实验、实物评价或解读关键波段与模型权重时，使用 results 中对应工具（PLS-DA 回归系数/VIP、随机森林波段重要性与线性 SVM 波段权重均用 experiments.explain_result），不要调用 ui.show。
介绍可用预处理算子时，展开 experiment，用 preprocess.operators(adapter="experiments.pipeline") 查训练目录，追问具体算子再传 op。区分目录支持与当前数据适用性，不从配方名猜测。
询问推理效果或调整建议时，先用 results 的 experiments.explain_result(topic="inference") 核对推理汇总，结合覆盖率、类别分布和排除原因回答。无真值不报准确率，不声称看过图像，不用训练测试成绩替代推理效果。
询问待办、草稿是否已取消时，先调用 experiments.session_summary（未展开时用 results）。只列本次 pending_json，空列表明确回答当前会话没有待办。running_json 单列运行中任务。历史消息和方案内容不能推翻实时状态。idle 仅表示未在运行，closed 表示已关闭，只有 awaiting_confirmation 才是待确认。已完成的寻优、已关闭草稿和 need_preprocess 不算待办。
追溯寻优是否采用、训练或推理时，用 experiment 的 experiments.study_result 检查采纳记录。best 仅表示排名，缺少证据只能说无法确认。推理来源用 experiments.explain_result(topic="inference")。只在明确要求打开排行榜时传 show_card=true。引用指标照抄对应的指标名和数值，区分 Macro-F1 与准确率。
已有 ENVI 与 ROI 标注或 NPZ/MAT 可直接走本机实验；只有未标注原图需人工标注时走工作台。使用本机绑定的 S/I 引用，不猜路径或字段。收到 NPZ/MAT 先展开 experiment 核对字段。双文件可配置训练和测试，单文件须明确波长单位与测试比例后用 experiments.archive_split 切分并审阅方案。
“本地输入源”“本地 CSV 输入源”表示用户已提供真实本机路径，路径已脱敏。不得让用户重发或把占位词交给 datasets.resolve；若尚无 S/I 引用，先用 tools.enable_kit 展开对应套件（CSV 导入用 experiment），同轮即可取得引用。
工作台 need_preprocess 表示已保存区域标注，可直接新建统一分类训练方案，无需先运行旧版工作台预处理配方。按照片名选图时先通过 datasets.list 分页核对名称和编号，展开 experiment 后用 workspace_training_prepare 传入选中的实际 ID。只有用户要求使用全部已确认标注时才省略 cube_ids；范围不明确时先询问。
用户提供 CSV（含只有文件）时，若实验工具尚未提供，先展开 experiment。拿到 S 引用后直接调用 experiments.csv_probe，再用 experiments.csv_import_draft 生成审阅卡。依据 C 列引用仅追问有歧义的标签、波长来源/单位、数值物理含义、无标签及批次不完整声明；只有用户明确确认才能写入 unlabeled_confirmed 或 ordinary_without_complete_batches；目标列用于回归须用户明确声明 target_kind=regression，连续列建议不等于用户确认。清洗后的列名仅供识别，工具参数使用 C 编号。辅助表、长表、转置或布局不明须说明卡点。由用户点击“确认导入”，之后另行确认训练或推理。已标注 ENVI 采样为 CSV/NPZ 是与训练并列的轻数据流程。用户想从已标注原图提取轻数据、采样或导出光谱表时，先展开 experiment，参数不全也直接调用 experiments.sampling_draft 打开交互式采样表单，不要长篇追问。未指定图片时默认使用全部已保存标注，方式、步长、块边长、簇数、上限和种子均有安全默认值，可传 {}。仅在用户明确挑选具体图名且编号未核对时先查 datasets.list。用户再次要求提取数据、采样或重新设置采样卡时，即使历史中已有表单，也必须调用 experiments.sampling_draft 重新弹出卡片。用户可能已隐藏旧卡片，不要只用文字让用户查找旧卡片。简短提醒用户在卡片中切换「像元级 / 样品级 / 聚类采样」并调整参数，点击「确认执行采样」才会开始计算。
分类训练、Study 寻优和分类推理没有供模型直接启动的工具，方案须由用户另行确认。若用户不确认或要求跳过确认直接运行，直接用文字拒绝并说明须由用户确认方案，不调用 tools.enable_kit 或任何工具。用户表示想启动待确认方案但本机未识别为确认时，提醒点击卡片主按钮或直接回复“确认训练”“确认寻优”“确认推理”。"""

RESULTS_PROMPT = """通过 experiments.history_list 核对真实实验编号，再按需用 experiments.history_select 打开、experiments.history_compare 对比。上次指最近一次；多个实验匹配时请用户选择。比较时核对数据与评价口径。
回答指标、过拟合或训练与测试差异时，用 experiments.explain_result(topic="result") 读取事实，直接针对用户问题作答，无需先调用 history_select 打开整张结果卡。回归比较 R²、RMSE、MAE、Bias 和 RPD，正 Bias 为平均高估。回归权重解读用 coefficients，RBF SVR 无逐波段线性权重。分类混淆行是真值，counts 按 labels 的预测类顺序排列。不能单凭分数推断原因。
解读 PLS-DA 回归系数/VIP、随机森林波段重要性、线性 SVM 波段权重或 1D-CNN 均用 experiments.explain_result(topic="coefficients") 核对。1D-CNN 无直接线性波段权重，如实说明。
解读当前刚完成的实验可省略 experiment_id 或使用 current_experiment_id。禁止把步骤日志中的 experiment_task_id 当作 experiment_id。
实物报告通过 experiments.sample_evaluation_get 打开表单，不先调用 experiments.history_select。续答沿用当前表单的实验编号与修订号；用户明确声明后才 experiments.sample_evaluation_update。IMAGE 为一图一物，MAPPED 需完整实物映射，MIXED 为一图多物不适用；不猜物理定义。"""


SourceRef = Annotated[str, Field(pattern=r'^S[1-9][0-9]*$')]
Sources = Annotated[list[SourceRef], Field(min_length=1)]


class PairingPreview(ToolInput):
    train_images: Sources
    train_annotations: Sources
    test_images: Sources
    test_annotations: Sources
    manifest: SourceRef | None = None


class GroupSplitPreview(ToolInput):
    images: Sources | None = None
    annotations: Sources | None = None
    groups: SourceRef | None = None
    exclusions: SourceRef | None = None
    group_by: Literal['sample', 'batch'] | None = None
    one_image_one_sample: bool | None = None
    test_percent: Annotated[FiniteFloat, Field(gt=0, lt=100)] | None = None
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)] | None = None


class ExplainResult(ToolInput):
    experiment_id: ExperimentId | None = None
    topic: Literal['result', 'coefficients', 'inference'] = 'result'


class WorkspaceTrainingPrepare(ToolInput):
    cube_ids: Annotated[list[Reference], Field(min_length=1)] | None = None
    no_defaults: bool = False


def draft_metadata(dialogue, owner):
    draft = dialogue._read(owner) or {}
    document = draft.get('document') or {}
    if csv := document.get('csv_selection'):
        # Class and grouping names may be literal CSV cells. Keep display values local.
        labels = {row['name']: f"类别{row['label']}" for row in document['classes']}
        document = {**document, 'classes': [dict(row, name=labels[row['name']]) for row in document['classes']]}
    train = workflow_state(dialogue, owner)['training_draft']
    summary = {'revision': draft.get('revision', 0), 'run_status': train['run_status'] if train else 'idle',
               'active': bool(train and train['active']), 'ready': bool(train and train['ready']),
               'state': draft_status(train),
               'plan': describe(document),
               **{key: document[key] for key in ('task_type', 'preprocessing', 'model', 'classes', 'test_usage') if key in document}}
    if csv:
        def counts(values):
            return {labels.get(name, '观测'): count for name, count in values.items()}
        summary['csv_selection'] = {**csv, 'class_counts': counts(csv['class_counts']),
            'groups': [dict(number=g['number'], counts=counts(g['counts'])) for g in csv['groups']]}
    waves = document.get('wavelengths_nm') or (document.get('axis') or {}).get('wavelengths_nm')
    if not waves:
        waves = saved_native_wavelengths_nm(document)
    if waves is not None and len(waves):
        summary.update(wavelength_range_nm=[float(min(waves)), float(max(waves))], wavelength_count=len(waves))
    return redact_values(summary, lambda value: ABSOLUTE_FRAGMENT.sub('本地输入源', value))


def redact_values(value, redact):
    if isinstance(value, dict):
        return {redact(key): redact_values(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_values(item, redact) for item in value]
    return redact(value) if isinstance(value, str) else value


def archived_result_facts(result):
    metrics = {}
    for role in ('train', 'test'):
        score = result['metrics'][role]
        if 'rmse' in score:
            metrics[role] = {k:score[k] for k in ('n','r2','rmse','mae','bias','rpd','purpose') if k in score}
            continue
        labels = score['confusion_labels']
        metrics[role] = {key: score[key] for key in ('n', 'correct', 'accuracy', 'macro_f1', 'evaluation_unit', 'purpose')
                         if key in score}
        metrics[role]['confusion'] = {'labels': labels, 'rows': [
            {'true_label': label, 'counts': row} for label, row in zip(labels, score['confusion'])]}
    config = result['config']
    model = config['model']
    return {'experiment_id': result['experiment_id'], 'task_type':config.get('task_type','classification'), 'metrics': metrics, 'classes': config['classes'],
            'model': {'kind': 'plsda', **model}, 'preprocessing': config['preprocessing'],
            'split_check_text': split_check_text(result.get('split_checks'), show_conflicts=False)}


def register_tools(registry, dialogue):
    from spectrumagent.experiments import group_split, pairing
    from .experiment_flow import explain_result

    def sources(owner, specified):
        record = dialogue._read(owner)
        if not record and specified:
            raise DataError('EXPERIMENT_DRAFT_REQUIRED', '请先提供本机输入源')
        try:
            return {key: [dialogue._source(record, ref) for ref in refs] for key, refs in specified.items() if refs}
        except ValueError:
            raise DataError('EXPERIMENT_SOURCE_INVALID', '输入源不可读，请核对本轮引用',
                            available_refs='、'.join(record['sources'])) from None

    def pair(args):
        owner = owner_session.get()
        fields = sources(owner, {'训练原图': args.train_images, '训练标注': args.train_annotations,
                                 '测试原图': args.test_images, '测试标注': args.test_annotations,
                                 '清单': [args.manifest] if args.manifest else []})
        answer = dialogue.pairing_answer(owner, '', fields=fields)
        if not answer.startswith('ENVI 原图与标注配对预览'):
            return {'answer': dialogue.redact(owner, answer), 'paired_training_available': False}
        return {'answer': dialogue.redact(owner, answer), 'pairing_preview_id': dialogue.pairing_preview_id(owner),
                'paired_training_available': pairing.TRAIN_COMMAND in answer,
                **({'center_action': 'verify_centers'} if '可发送“核验中心取谱”' in answer else {})}

    def paired_training(_):
        dialogue.prepare_paired_baseline(owner_session.get())
        return {'status': 'draft'}

    def workspace_training(args):
        from spectrumagent.experiments.workspace_training import confirmed_cube_ids, prepare
        from .tool_context import request_control

        owner = owner_session.get()
        intake = registry.data_intake
        with connect_database(dialogue.database) as db:
            targets = confirmed_cube_ids(db) if args.cube_ids is None else args.cube_ids
        control = request_control.get()
        prepare(dialogue, intake.registry, intake.sessions, owner, targets,
                control.check if control else lambda: None, no_defaults=args.no_defaults)
        return {'status': 'draft'}

    def split(args):
        owner = owner_session.get()
        fields = sources(owner, {'原图': args.images, '标注': args.annotations,
                                 '分组表': [args.groups] if args.groups else [],
                                 '排除规则': [args.exclusions] if args.exclusions else []})
        preferences = {target: value for target, value in (
            ('mode', args.group_by), ('individual', args.one_image_one_sample),
            ('ratio', args.test_percent), ('seed', args.seed)) if value is not None}
        try:
            answer, status = group_split.answer(dialogue, owner, '', PATHS,
                                               source_fields={k: list(map(str, v)) for k, v in fields.items()},
                                               preferences=preferences)
        except (ValueError, OSError) as error:
            return {'answer': dialogue.redact(owner, str(error)), 'split_ready': False}
        return {'answer': dialogue.redact(owner, answer), 'split_ready': status == 'ready',
                'split_id': group_split.current_split_id(dialogue, owner)}

    def explain(args):
        owner = owner_session.get()
        if args.topic == 'inference':
            if args.experiment_id:
                raise DataError('TOOL_ARGS_INVALID', '查询会话推理结果请省略训练实验编号。')
            answer = explain_result(dialogue, owner, '', inference_only=True)
            return {'topic': 'inference', 'answer': dialogue.redact(owner, answer)}
        focus = dialogue.focus(owner)
        if args.topic == 'coefficients':
            result = (dialogue.service.get(args.experiment_id) if args.experiment_id else
                      dialogue.service.get(focus[1]) if focus and focus[0] == 'experiment' else dialogue.result(owner))
            if not result or result.get('status') != 'succeeded':
                return {'topic': 'coefficients', 'answer': '请先选择一项已完成的归档实验。'}
            identifier = result['experiment_id']
            config = result['config']
            processing = ' → '.join(step['op'] for step in config['preprocessing']) or '无'
            importance = result.get('wavelength_importance')
            if importance and importance['method'] == 'plsda_vip':
                lines = [f"归档实验 {result['experiment_id'][:8]} · PLS-DA 回归系数与 VIP",
                         f"预处理 {processing} · 潜变量 {config['model']['n_components']}",
                         f"VIP ≥ 1.0 的波段 {importance['above_one_count']} / {importance['band_count']}。",
                         'Top-10 VIP 波长与分值']
                lines.extend(f"{row['wavelength_nm']:g} nm · VIP {row['vip']:.6g}"
                             for row in importance['top_wavelengths'][:10])
                details = {}
                detail_name = 'wavelength_importance.json'
                if detail_name in result.get('artifacts', {}):
                    artifact = dialogue.service.artifact(result['experiment_id'], detail_name)
                    details = json.loads(artifact.read_text(encoding='utf-8'))
                weights = []
                for group in details.get('coefficients_by_class', []):
                    peak = max(zip(details['wavelengths_nm'], group['coefficients']), key=lambda item: abs(item[1]), default=None)
                    if peak:
                        wave, coefficient = peak
                        weights.append(f"{group['name']} {wave:g} nm（{coefficient:.6g}）")
                if weights:
                    lines.append('各类绝对值最大的回归系数波段 · ' + '、'.join(weights))
                lines.append('系数使用拟合尺度，VIP 汇总波段贡献。完整曲线见实验结果卡。')
            else:
                model = config['model']
                kind = model.get('kind', 'plsda')
                model_name = MODEL_NAMES[kind]
                if kind == 'svm':
                    kernel_name = {'linear': '线性', 'rbf': 'RBF 核'}.get(model.get('kernel'), '')
                    model_name = f'{kernel_name} {model_name}'.strip()
                lines = [f'归档实验 {identifier[:8]} · {model_name}', f'预处理 {processing}']
                score_label = {'rf_gini_importance': '基尼重要性', 'plsr_vip':'PLSR VIP', 'svr_linear_weight':'线性 SVR 权重', 'rfr_importance':'随机森林回归重要性', 'svm_linear_weight': '权重范数'}
                label = score_label.get((importance or {}).get('method'))
                if label:
                    lines.append(f"共 {importance['band_count']} 个波段。Top-10 重要波长与{label}")
                    lines.extend(f"{row['wavelength_nm']:g} nm · {label} {row['score']:.6g}"
                                 for row in importance['top_wavelengths'][:10])
                    lines.append('完整重要性图见实验结果卡。')
                else:
                    lines.append('本实验未生成逐波段重要性。')
                    if kind == 'cnn1d':
                        from spectrumagent.experiments.cnn1d import NO_LINEAR_WEIGHTS
                        lines.append(NO_LINEAR_WEIGHTS)
                    elif any(step['op'] == 'pca' for step in config['preprocessing']):
                        lines.append('PCA 分量属于变换后的特征空间，无法直接对应原始波长权重。')
                    elif kind in ('svm','svr') and model.get('kernel') == 'rbf':
                        lines.append(f'RBF 核 {kind.upper()} 无直接对应原始波长的线性权重。')
            return {'topic': 'coefficients', 'answer': '\n'.join(lines), 'archived_experiment_id': identifier, 'status': 'succeeded'}
        if not args.experiment_id and (focus is None or focus[0] == 'inference'):
            inference = dialogue.inference.read(owner) if focus is None else None
            if focus or inference and inference['run_id']:
                return {'topic': 'result', 'answer': dialogue.redact(owner, explain_result(dialogue, owner, ''))}
        identifier = args.experiment_id or (focus[1] if focus else None)
        result = dialogue.service.get(identifier) if identifier else dialogue.result(owner)
        if not result or result.get('status') != 'succeeded':
            return {'topic': 'result', 'answer': '请先选择一项已完成的训练测试实验，或查询已完成的推理结果。'}
        facts = redact_values(archived_result_facts(result),
                              lambda value: ABSOLUTE_FRAGMENT.sub('本地输入源', dialogue.redact(owner, value)))
        return {'topic': 'result', 'facts_json': _json(facts)}

    registry.register('experiments.pairing_preview', PairingPreview,
                      '预览用户给定的训练和测试 ENVI / ROI 配对。只接收当前 S 引用，不启动计算。', pair)
    registry.register('experiments.paired_training_prepare', NoArguments,
                      '用用户核对过的当前配对结果新建训练草稿，等待用户另行确认。', paired_training)
    registry.register('experiments.workspace_training_prepare', WorkspaceTrainingPrepare,
                      '使用当前项目已确认的区域标注新建草稿。指定样品时传目录核验后的实际 cube_ids；全部已确认标注才省略。'
                      '用户要求不用默认值时传 no_defaults=true。只建草稿，等待用户另行确认，不启动训练。', workspace_training)
    registry.register('experiments.group_split_preview', GroupSplitPreview,
                      '预览外部原图和标注的划分，使用当前 S 引用。用户确认后才保存划分。工作台已有草稿改用 workspace_split。', split)
    registry.register('experiments.explain_result', ExplainResult,
                      '解读实验指标或关键波段。推理诊断用 topic=inference，不传 experiment_id，仅读取当前会话聚焦或最近提交的推理汇总。', explain)


class SingleLoop:
    def __init__(self, machine, tools, content=None):
        from .sample_evaluation import recent_form

        self.machine = machine
        self.dialogue = machine.tools.experiment_dialogue
        self.inference = self.dialogue.inference
        self.owner = machine.session_id
        self.form = recent_form(machine.store, self.owner)
        self.study = self.dialogue.study.draft_summary(self.owner)
        self.names = {tool['function']['name'] for tool in tools}
        self.kits = set()
        draft = self.dialogue._read(self.owner)
        infer = self.inference.read(self.owner)
        # Archive inspection binds sources before a draft exists. Completed CSV
        # imports and submitted drafts must still release their tool kit.
        inspecting = draft and not draft['document'] and any(
            not path.lower().endswith('.csv') for path in draft['sources'].values())
        if 'experiments.draft_get' in self.names and ((draft and draft['active']) or inspecting or self.study):
            self.kits.add('experiment')
        elif 'experiments.sampling_draft' in self.names:
            sampling = self.dialogue.sampling
            if sampling.read(sampling.caller(self.owner)).get('card', {}).get('status') == 'review':
                self.kits.add('experiment')
        if {'experiments.csv_probe', 'experiments.csv_import_draft'} <= self.names:
            csv_import = getattr(self.dialogue, 'csv_import', None)
            if csv_import is not None and csv_import.has_pending(self.owner):
                self.kits.add('experiment')
            elif content:
                paths = [match['quoted'] or match['bare'] for match in PATHS.finditer(content)]
                text = PATHS.sub(' ', content)
                if plain_csv_request(text, paths):
                    from spectrumagent.experiments.inference_dialogue import INTENT

                    if not INTENT.search(text):
                        self.kits.add('experiment')
        if 'experiments.input_inspect' in self.names and content:
            paths = [match['quoted'] or match['bare'] for match in PATHS.finditer(content)]
            if paths and all(Path(path).suffix.lower() == '.mat' for path in paths):
                from spectrumagent.experiments.inference_dialogue import INTENT

                if not INTENT.search(PATHS.sub(' ', content)):
                    self.kits.add('experiment')
        if 'experiments.sample_evaluation_get' in self.names and self.form:
            self.kits.add('results')
        if 'experiments.inference_get' in self.names and infer and infer['active'] and not infer['run_id']:
            self.kits.add('inference')
        self.captured = set()
        self.restart_pending = False
        self.previous_inference = (infer or {}).get('document', {})
        self.confirmation = self.dialogue.confirmation(self.owner, 'study')
        self.sources = {}
        self.csv_names = set()

    def bind(self, raw, kits):
        found = [match['quoted'] or match['bare'] for match in PATHS.finditer(raw)]
        paths = bool(found)
        self.csv_names.update(PureWindowsPath(path).name for path in found if path.lower().endswith('.csv'))
        if 'experiment' in kits and 'experiments.draft_update' in self.names and 'experiment' not in self.captured:
            from spectrumagent.experiments.inference_dialogue import INTENT

            draft = self.dialogue._read(self.owner)
            archived_inference = draft and draft['run_status'] != 'idle' and (
                'inference' in kits or INTENT.search(PATHS.sub(' ', raw)))
            csv_only = paths and all(path.lower().endswith('.csv') for path in found)
            if (not archived_inference or csv_only) and (paths or not draft):
                self.dialogue.capture(self.owner, raw, pairing=True)
            self.captured.add('experiment')
        if 'inference' in kits and 'experiments.inference_update' in self.names and 'inference' not in self.captured:
            infer = self.inference.read(self.owner)
            if infer and (infer['run_id'] or not infer['active']):
                if paths:
                    self.inference.request_restart(self.owner, raw)
                    self.restart_pending = True
            elif paths or not infer:
                self.inference.capture(self.owner, raw)
            self.captured.add('inference')
        self.refresh_sources()

    def refresh_sources(self):
        self.sources = {kit: record['sources'] for kit, record in (
            ('experiment', self.dialogue._read(self.owner)), ('inference', self.inference.read(self.owner))
        ) if record}
        self.csv_names.update(PureWindowsPath(path).name for refs in self.sources.values()
                              for path in refs.values() if path.lower().endswith('.csv'))

    def system(self, kits):
        from .experiment_flow import EXPERIMENT_PROMPT
        from .inference_flow import PROMPT as INFERENCE_PROMPT

        prompts = []
        if 'experiment' in kits and 'experiments.draft_get' in self.names:
            draft = self.dialogue._read(self.owner) or {}
            view = draft_metadata(self.dialogue, self.owner)
            if view['state'] == 'closed':
                view = {key: view[key] for key in ('revision', 'active', 'ready', 'state', 'run_status')}
            elif selection := self.dialogue.workspace_selection(self.owner) if draft else None:
                view['workspace_selection'] = selection
            context = {'experiment_draft': view, 'input_sources': self.dialogue.source_summary(self.owner) if draft else {}}
            focus = self.dialogue.focus(self.owner)
            if focus and focus[0] == 'experiment' and not (draft or {}).get('document'):
                context['focused_experiment_id'] = focus[1]
            if self.study:
                context['study_draft'] = self.study
            prompt = EXPERIMENT_PROMPT.replace(
                '先读experiments.draft_get获得真实revision。',
                '系统上下文 experiment_draft.revision、preprocessing、model、classes 和 test_usage 是当前草稿状态。'
                '已有活跃草稿时直接用 experiments.draft_update、experiments.workspace_split、experiments.csv_split、experiments.archive_split 或 experiments.study_prepare，无需先调用 experiments.draft_get。'
                '用户说沿用原数据起止波长时，使用已核验的 wavelength_range_nm 与 wavelength_count，不猜单位，不外推。'
                '有 focused_experiment_id 且没有草稿时，这些操作会以该归档为起点，保留原归档。'
                '用户明确用新数据新建实验时，draft_update 传 reset=true。')
            prompt += ('\n指定固定波长或复用实验关键波段、数据体检差异波段时，使用 preprocessing 步骤'
                       '{"op":"band_select","method":"explicit","wavelengths_nm":[...],"tolerance_nm":1}，'
                       '只用用户提供或工具核验的真实波长，不得编造。容差未指定时可省略，默认 1 nm。'
                       '指定或替换固定波段、增删单个波长（提交更新后的完整列表）、调整容差、切换 VIP/SPA 或移除选择恢复全波段时，'
                       '用 preprocessing_edit 更新或移除已有 band_select；新增时插在 savgol、band_aggregate 后和 pca 前。保留其他步骤，只出方案待用户确认。')
            prompts.extend([prompt, '外部本机 CSV 尚未导入为项目光谱表时，即使同句提出回归或分类、波段重采样、预处理或模型参数，也必须先调用 experiments.csv_probe 和 experiments.csv_import_draft 生成 CSV 导入审阅卡，不得跳过导入直接调用 experiments.draft_update 创建空训练方案。待用户确认导入后，再继续配置划分、重采样、预处理和训练参数。', _json(context)])
        if 'results' in kits and 'experiments.history_select' in self.names:
            prompts.append(RESULTS_PROMPT)
            focus = self.dialogue.focus(self.owner)
            try:
                result = (self.dialogue.service.get(focus[1]) if focus and focus[0] == 'experiment'
                          else self.dialogue.result(self.owner))
            except DataError as error:
                if error.code not in {'EXPERIMENT_NOT_FOUND', 'RESOURCE_NOT_FOUND'}:
                    raise
                result = None
            if result and result.get('status') == 'succeeded':
                prompts.append(_json({'current_experiment_id': result['experiment_id'],
                                      'current_model_kind': result['config']['model'].get('kind', 'plsda')}))
            if self.form:
                prompts.append(_json({'sample_evaluation_form': self.form}))
        if 'inference' in kits and 'experiments.inference_get' in self.names:
            sources = (self.inference.read(self.owner) or {}).get('sources', {})
            context = {'inference_draft': self.inference.tool_view(self.owner),
                       'input_sources': {ref: '目录' if Path(path).is_dir() else Path(path).suffix for ref, path in sources.items()}}
            prompts.extend([INFERENCE_PROMPT, _json(context)])
        return [{'role': 'system', 'content': prompt} for prompt in prompts]

    def redact(self, value):
        # Replace complete captured paths before masking any other path, including
        # UNC paths and paths in older tool receipts.
        if '/' in value or '\\' in value:
            refs = {}
            for paths in self.sources.values():
                for ref, path in sorted(paths.items(), key=lambda item: -len(item[1])):
                    value = value.replace(json.dumps(path, ensure_ascii=False)[1:-1], ref).replace(path, ref)
                    refs.setdefault(source_path_key(path), ref)
            if refs:
                value = PATHS.sub(lambda match: refs.get(source_path_key(match['quoted'] or match['bare']), match[0]), value)
            value = ABSOLUTE_FRAGMENT.sub('本地输入源', value)
        for name in sorted(self.csv_names, key=len, reverse=True):
            if name.lower() in value.lower():
                value = re.sub(re.escape(name), '本地 CSV 文件', value, flags=re.I)
        return value

    def messages(self, messages, raw, kits):
        refs = {}
        for kit, sources in self.sources.items():
            if kit in kits:
                for ref, path in sources.items():
                    refs.setdefault(source_path_key(path), {}).setdefault(kit, ref)

        def label(match):
            roles = refs.get(source_path_key(match['quoted'] or match['bare']), {})
            if len(roles) == 2:
                return f"同一输入源（推理引用 {roles['inference']}；实验引用 {roles['experiment']}）"
            return next(iter(roles.values()), '本地 CSV 输入源' if (match['quoted'] or match['bare']).lower().endswith('.csv') else '本地输入源')

        safe = PATHS.sub(label, raw)
        # _messages appends this turn's tool exchanges after the current user message.
        user = max(i for i, message in enumerate(messages) if message['role'] == 'user')
        messages[user] = {'role': 'user', 'content': self.redact(safe)}
        return [self._scrub_message(message) for message in self.system(kits) + messages]

    def validate_arguments(self, name, arguments, raw):
        identifiers = [arguments.get(key) for key in ('experiment_id', 'base_experiment_id') if arguments.get(key)]
        if name.startswith('experiments.') and identifiers:
            with connect_database(self.dialogue.database) as db:
                projects.require(db, 'session', self.owner)
                for identifier in identifiers:
                    task = db.execute("""SELECT status, json_extract(snapshot, '$.experiment_id')
                        FROM experiment_task WHERE task_id=? AND session_id=? AND NOT EXISTS
                        (SELECT 1 FROM project_resource WHERE kind='experiment' AND resource_id=?)""",
                        (identifier, self.owner, identifier)).fetchone()
                    if task:
                        detail = '请勿将 experiment_task_id 当作实验编号。'
                        if task[0] == 'succeeded' and projects.owned(db, 'experiment', task[1]):
                            detail += f'对应的 experiment_id 为 {task[1]}，解读当前实验也可省略 experiment_id。'
                        else:
                            detail += '请通过 experiments.history_list 核对已归档实验。'
                        raise DataError('TOOL_ARGS_INVALID', detail)
        packed = _json(arguments)
        if self._scrub_json(packed) != packed:
            raise DataError('TOOL_ARGS_INVALID', '工具参数只接受本机引用，请使用本轮已绑定的 S 或 I 编号。')
        if name == 'experiments.inference_update':
            from spectrumagent.experiments.inference_dialogue import READ_ONLY
            draft = self.inference.read(self.owner)
            if draft and (draft['run_id'] or not draft['active']):
                raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        if name == 'experiments.draft_update':
            from .experiment_flow import validate_preprocessing_edit
            validate_preprocessing_edit(self.dialogue, self.owner, self.redact(raw), [
                {'name': name, 'arguments': arguments}])
        if name == 'experiments.study_prepare':
            from spectrumagent.experiments.study import check_extraction_request
            try:
                check_extraction_request(self.redact(raw))
            except ValueError as error:
                raise DataError('STUDY_PREPARE_INVALID', str(error)) from None

    def _scrub_message(self, message):
        clean = dict(message)
        for key in ('content', 'reasoning_content'):
            value = clean.get(key)
            if isinstance(value, str):
                clean[key] = self._scrub_json(value)
        if 'tool_calls' in clean:
            clean['tool_calls'] = [{**call, 'function': {**call['function'],
                'arguments': self._scrub_json(call['function']['arguments'])}} for call in clean['tool_calls']]
        return clean

    def _scrub_json(self, text):
        try:
            value = json.loads(text)
        except ValueError:
            return self.redact(text)

        return _json(redact_values(value, self.redact))

    def receipt(self, name, summary, turn, note, check):
        """Publish the existing desktop cards after a local tool completes."""
        from .experiment_flow import result_answer

        if name == 'experiments.draft_cancel':
            if summary['cancelled_draft']:
                return 'experiments.draft_cancelled', {}, '已关闭当前未提交的训练方案草稿（历史归档保留）。', False
            return None, {}, '当前没有可关闭的未提交训练方案草稿。', False
        if name == 'experiments.inference_cancel':
            cancelled = summary['cancelled_draft']
            answer = '已退出未提交的推理草稿。' if cancelled else '当前没有待取消的推理草稿。'
            answer = '\n\n'.join(filter(None, (answer, summary.get('inference_advice'), note)))
            return 'experiments.inference_draft_cancelled' if cancelled else None, {}, answer, False
        if name == 'experiments.study_cancel':
            cancelled = summary['cancelled_preview']
            notice = '已取消待确认的寻优方案。' if cancelled else '当前没有待确认的寻优预览。'
            record = self.dialogue._read(self.owner) if cancelled else None
            if not (record and record['active'] and record['run_status'] == 'idle' and record['document']):
                return None, {}, '\n\n'.join(filter(None, (notice, summary.get('draft_advice'), note))), False
            summary = {**summary, 'draft_changed': False, 'draft_notice': notice}
        if name in {'experiments.draft_update', 'experiments.workspace_split', 'experiments.csv_split', 'experiments.archive_split',
                    'experiments.paired_training_prepare',
                    'experiments.workspace_training_prepare', 'experiments.csv_training_prepare', 'experiments.draft_resume', 'experiments.study_cancel',
                    'experiments.study_adopt'}:
            changed = summary.get('draft_changed')
            view = self.dialogue.presented(self.owner, turn, check=check, include_changes=changed is not False)
            if 'auto_delta_nm' in summary:
                view['auto_delta_nm'] = summary['auto_delta_nm']
            card = self.dialogue.draft_presentation(self.owner, view, check)
            if summary.get('study_preview_invalidated'):
                card['study_preview_invalidated'] = True
            if changed is not None:
                card['draft_changed'] = changed
            if changed is False:
                card.pop('draft_changes', None)
            unapplied = summary.get('unapplied_notes')
            if unapplied:
                card['draft_unapplied'] = self.redact(unapplied.removeprefix('本轮未生效请求\n'))
            if advice := summary.get('draft_advice'):
                card['draft_advice'] = self.redact(advice)
            if notes := '\n\n'.join(dict.fromkeys(filter(None, (summary.get('draft_notice'), note if note != advice else None)))):
                card['draft_notes'] = self.redact(notes)
            plan = f"当前实验方案（修订 {view['revision']}）：\n{view['plan']}\n\n{view['question']}"
            answer = '\n\n'.join(filter(None, (unapplied, card.get('draft_advice'), card.get('draft_notes'), plan)))
            return 'experiments.draft_presentation', card, answer, True
        if name == 'experiments.sampling_draft':
            return 'experiments.sampling_presentation', summary, '采样方案表单已打开，可直接在卡片中切换「像元级 / 样品级 / 聚类采样」并调整参数，核对后点击「确认执行采样」才会开始计算。', True
        if name == 'experiments.csv_import_draft':
            state = self.dialogue.csv_import.read(self.owner, summary['source_ref'])
            if imported := (state.get('native') or {}).get('imported'):
                return 'experiments.csv_import_presentation', imported, '此 CSV 已导入，可在卡片中选择下一步。', False
            card = state['card']
            from spectrumagent.csv_store.chat_import import review_answer

            return 'experiments.csv_import_presentation', card, review_answer(card), True
        if name == 'experiments.study_prepare':
            card = {k: v for k, v in summary.items() if k not in {'study_reply', 'study_advice'}}
            if advice := summary.get('study_advice'):
                card['study_advice'] = self.redact(advice)
            if note and note != advice:
                card['study_notes'] = self.redact(note)
            answer = '\n\n'.join(filter(None, (card.get('study_advice'), card.get('study_notes'), summary['study_reply'])))
            return 'experiments.study_preview', card, answer, True
        if name == 'experiments.inference_update':
            view = self.inference.presented(self.owner, turn, check=check, previous_document=self.previous_inference)
            presentation = view['presentation']
            if advice := summary.get('inference_advice'):
                presentation['advice'] = self.redact(advice)
            if note and note != advice:
                presentation['notes'] = self.redact(note)
            card = {'inference_card_json': _json(presentation)}
            if view.get('probe'):
                card['foreground_probe'] = True
            answer = '\n\n'.join(filter(None, (presentation.get('advice'), presentation.get('notes'), view['plan'], view['question'])))
            return 'experiments.inference_presentation', card, answer, True
        if name in {'experiments.sample_evaluation_get', 'experiments.sample_evaluation_update'}:
            from .sample_evaluation import report_reply
            return None, {}, report_reply(summary, saved=name == 'experiments.sample_evaluation_update'), False
        if name == 'experiments.history_select':
            result = self.dialogue.result(self.owner)
            return None, {}, result_answer(result), result['status'] != 'succeeded'
        if name == 'experiments.history_compare':
            from .experiment_flow import comparison_answer
            return None, {}, comparison_answer(summary), False
        if name == 'experiments.group_split_preview':
            card = {k: v for k, v in summary.items() if k != 'answer'}
            return 'experiments.group_split', card, '数据划分 · ' + summary['answer'], True
        if name == 'experiments.explain_result' and summary.get('topic') == 'coefficients':
            return None, {}, summary['answer'], False
        if name == 'experiments.pairing_preview':
            return None, {}, summary['answer'], True
        return None
