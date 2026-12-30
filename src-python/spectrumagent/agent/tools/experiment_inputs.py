"""Bindings and argument schemas for the experiment tools used in conversations."""
import json
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.experiments.language import PATHS
from ..experiment_context import redact_values
from ..experiment_arguments import validate_result_topic
from ..llm import ABSOLUTE_FRAGMENT, _json
from ..tool_context import owner_session
from . import NoArguments, Reference, ToolInput
from .experiments import CropAxis, DraftUpdate, ExperimentId, ImageExtraction, ImageGrid, ModelDraft, PreprocessingStep


SourceRef = Annotated[str, Field(pattern=r'^S[1-9][0-9]*$')]
Sources = Annotated[list[SourceRef], Field(min_length=1)]


class PairingPreview(ToolInput):
    train_images: Sources | None = None
    train_annotations: Sources | None = None
    test_images: Sources | None = None
    test_annotations: Sources | None = None
    manifest: SourceRef | None = None
    verify_preview_id: ExperimentId | None = Field(None, description='单独传已配对预览编号，按冻结中心重放核验。')

    @model_validator(mode='after')
    def validate_sources(self):
        sources = (self.train_images, self.train_annotations, self.test_images, self.test_annotations)
        if self.verify_preview_id and (any(sources) or self.manifest):
            raise ValueError('重放仅传预览编号。')
        if not self.verify_preview_id and not all(sources):
            raise ValueError('配对需四类来源，重放仅传预览编号。')
        return self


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
    topic: Literal['result', 'coefficients', 'inference', 'errors'] = 'result'
    role: Literal['train', 'test'] | None = Field(None, description='逐图错分统计用，默认查看测试集。无测试集时默认查看训练拟合。')


class PairedTrainingPrepare(ToolInput):
    replay_id: ExperimentId | None = Field(None, description='从中心重放结果建稿时与 preview_id 一起传。')
    preview_id: ExperimentId | None = None
    continue_planning: bool = Field(default=False, strict=True,
        description='同一请求还要求调整预处理、波段或模型时设为 true，建稿后读取新修订继续配置。')


class WorkspaceTrainingPrepare(ToolInput):
    expected_count: int | None = Field(default=None, strict=True, ge=1, le=1000, description='用户指定的图片数量，须与所选范围一致。')
    saved_images: bool = Field(default=False, strict=True, description='使用项目中所有有效已保存标注图。与其他范围互斥。')
    class_source: Literal['annotation', 'folder'] = Field(default='annotation', description='按文件夹分类选 folder，核对现有类别映射。')
    extraction: ImageExtraction | None = Field(default=None, description='区域均值用 region_method=region_mean。')
    model: ModelDraft | None = None
    axis: Annotated[ImageGrid | CropAxis, Field(discriminator='kind')] | None = None
    preprocessing: list[PreprocessingStep] | None = None
    continue_planning: bool = Field(default=False, strict=True,
        description='仅需取得新图片编号后继续划分等操作时启用。已知配置同次传入。')
    test_numbers: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(default=None,
        min_length=1, max_length=1000, description='新方案所选图片按顺序从 1 编号。整图测试编号，除测试和仅推理图片外，其余训练。')
    inference_numbers: list[Annotated[int, Field(strict=True, ge=1)]] | None = Field(default=None,
        min_length=1, max_length=1000, description='新方案内仅推理的整图编号，不得与测试编号重复。')
    test_usage: Literal['none', 'development_regression', 'independent_test'] | None = Field(default=None,
        description='仅训练定型传 none；有测试编号时可指定开发验证或独立测试，省略按审计确定。')
    cube_ids: Annotated[list[Reference], Field(min_length=1, description='指定图片时用 datasets.list 返回的 D 引用。与类别、文件夹、全项目选择互斥。')] | None = None
    class_names: list[str] | None = Field(default=None, min_length=1, description='按已保存标注的前景类别名选图，分类至少需要两个类别。')
    folder_names: list[str] | None = Field(default=None, min_length=1, description='用选图界面显示的相对目录、唯一末级目录名或 directory_ref 选择已登记图片。不要传本机绝对路径。')
    all_project_images: bool = Field(default=False, strict=True, description='仅当用户明确要求使用整个项目全部已保存标注图片时设为 true；与 cube_ids、class_names、folder_names 互斥。')
    no_defaults: bool = Field(default=False, strict=True, description='只接入数据、暂不选模型时为 true。显式选模型时使用该模型基础参数并应用用户设置。')

    @model_validator(mode='after')
    def check_partition(self):
        if self.test_usage and (self.test_usage == 'none') == bool(self.test_numbers):
            raise ValueError('测试用途须与测试图片清单一致。')
        numbers = (self.test_numbers or []) + (self.inference_numbers or [])
        if len(set(numbers)) != len(numbers):
            raise ValueError('测试、仅推理图片编号不能重复或重叠。')
        return self


def archived_result_facts(result):
    from spectrumagent.experiments.inputs import split_check_text
    metrics = {}
    for role in ('train', 'test'):
        if role not in result['metrics']:
            continue
        score = result['metrics'][role]
        metrics[role] = {key: score[key] for key in ('n', 'correct', 'accuracy', 'macro_f1', 'kappa',
                         'r2', 'rmse', 'mae', 'bias', 'rpd', 'evaluation_unit', 'purpose') if key in score}
        if 'rmse' in score:
            continue
        labels = score['confusion_labels']
        metrics[role]['confusion'] = {'labels': labels, 'rows': [
            {'true_label': label, 'counts': row} for label, row in zip(labels, score['confusion'])]}
    config = result['config']
    model = config['model']
    # Do not infer independence from a high score or from filenames.
    if 'test' in metrics and (group := (config.get('train') or {}).get('csv_group_kind')):
        metrics['test']['csv_group_kind'] = group
        if group == 'row':
            metrics['test']['independence_note'] = '训练侧未分组，不能据此认定测试来源或实物独立。'
    checks = result.get('split_checks') or {}
    split = {key: checks[key] for key in ('status', 'physical_sample_independence', 'region_holdout')
             if key in checks}
    split['conflict_count'] = len(checks.get('conflicts') or [])
    # Retain only the aggregate count if it describes this exact evaluated cohort.
    duplicates = checks.get('duplicate_test_spectra')
    if (type(duplicates) is int and 'test' in metrics and checks.get('test_spectra') == metrics['test']['n']
            and 0 <= duplicates <= metrics['test']['n']):
        split['duplicate_count'] = duplicates
    classes = config['classes']
    if (config.get('train') or {}).get('csv_group_kind'):
        classes = {key: f'类别{key}' for key in classes}
    return {'experiment_id': result['experiment_id'], 'model_id': result.get('model_id', result['experiment_id']),
            'archived_partition': result.get('csv_partition'), 'test_usage': config.get('test_usage'),
            'task_type':config.get('task_type','classification'), 'metrics': metrics, 'classes': classes,
            **{k: config[k] for k in ('target_name', 'target_unit') if config.get(k)},
            'model': {'kind': 'plsda', **model}, 'preprocessing': config['preprocessing'],
            'split_checks': split, 'split_check_text': split_check_text(checks, show_conflicts=False)}


def register_tools(registry, dialogue):
    from spectrumagent.experiments import group_split, pairing
    from ..experiment_flow import explain_result

    def sources(owner, specified):
        record = dialogue._read(owner)
        if not record and specified:
            raise DataError('EXPERIMENT_DRAFT_REQUIRED', '请先提供本机输入源')
        try:
            return {key: [dialogue._source(record, ref) for ref in refs] for key, refs in specified.items() if refs}
        except ValueError:
            raise DataError('EXPERIMENT_SOURCE_INVALID', '输入源不可读，请核对本轮引用',
                            available_refs='、'.join(record['sources']), reason_code='experiment_source_ref_invalid') from None

    def pair(args):
        owner = owner_session.get()
        if args.verify_preview_id:
            from ..tool_context import request_control
            control = request_control.get()
            return dialogue.verify_centers(owner, args.verify_preview_id, control.check if control else lambda: None)
        fields = sources(owner, {'训练原图': args.train_images, '训练标注': args.train_annotations,
                                 '测试原图': args.test_images, '测试标注': args.test_annotations,
                                 '清单': [args.manifest] if args.manifest else []})
        try:
            report = dialogue.preview_pairs(owner, pairing.validate_directories(fields))
        except (OSError, ValueError) as error:
            raise DataError('PAIRING_PREVIEW_INVALID', dialogue.redact(owner, str(error))) from None
        return dict(answer=dialogue.redact(owner, pairing.overview(report)), **pairing.preview_summary(report))

    def paired_training(args):
        from ..tool_context import request_control, experiment_inputs
        control = request_control.get()
        edit = experiment_inputs.get().edit
        if args.replay_id:
            revision = dialogue.prepare_replay(owner_session.get(), edit=edit, preview_id=args.preview_id,
                                               replay_id=args.replay_id)
        else:
            revision = dialogue.prepare_paired_baseline(owner_session.get(), control.check if control else None,
                                                        edit=edit, preview_id=args.preview_id)
        return {'status': 'draft', 'revision': revision}

    def workspace_training(args):
        from spectrumagent.experiments.workspace_training import prepare
        from ..tool_context import request_control, experiment_inputs
        owner = owner_session.get()
        intake = registry.data_intake
        control = request_control.get()
        edit = experiment_inputs.get().edit
        patch = args.model_dump(mode='json', exclude_unset=True, include={'model', 'axis', 'preprocessing'})
        patch = {key: value for key, value in patch.items() if value is not None}
        if args.extraction:
            patch['train'] = dict(kind='roi_images', **args.extraction.model_dump(mode='json', exclude_unset=True))
        initial = DraftUpdate(expected_revision=edit.revision, **patch) if patch else None
        no_defaults = args.no_defaults or bool(edit.plan and edit.plan['document'].get('no_defaults'))
        prepare(dialogue, intake.registry, intake.sessions, owner, edit.handoff_ids,
                control.check if control else lambda: None, no_defaults=no_defaults,
                fit_only=args.test_usage == "none", authorize=edit.verify, checkpoint=edit.checkpoint_draft,
                test_numbers=args.test_numbers, inference_numbers=args.inference_numbers, test_usage=args.test_usage,
                initial=initial, class_source=args.class_source)
        return {'status': 'draft', 'revision': edit.revision+1, 'draft_changed': True}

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
        validate_result_topic(args.topic, args.experiment_id)
        if args.topic == 'inference':
            public = {}
            answer = explain_result(dialogue, owner, '', inference_only=True, public=public)
            return {'topic': 'inference', 'answer': dialogue.redact(owner, answer), 'origin_json': _json(public)}
        focus = dialogue.focus(owner)
        if args.topic in ('coefficients', 'errors'):
            result = (dialogue.service.get(args.experiment_id) if args.experiment_id else
                      dialogue.service.get(focus[1]) if focus and focus[0] == 'experiment' else dialogue.result(owner))
            if not result or result.get('status') != 'succeeded':
                return {'topic': args.topic, 'answer': '请先选择一项已完成的归档实验。'}
            if args.topic == 'errors':
                from ..experiment_flow import image_error_answer
                return {'topic': 'errors', 'archived_experiment_id': result['experiment_id'],
                        'answer': image_error_answer(dialogue.service, result, args.role)}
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
                from spectrumagent.experiments.classifiers import MODEL_NAMES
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
                return {'topic': 'result', 'answer': dialogue.redact(owner, explain_result(dialogue, owner, '', inference_only=True))}
        identifier = args.experiment_id or (focus[1] if focus else None)
        result = dialogue.service.get(identifier) if identifier else dialogue.result(owner)
        if not result or result.get('status') != 'succeeded':
            return {'topic': 'result', 'answer': '请先选择一项已完成的训练测试实验，或查询已完成的推理结果。'}
        bindings = (dialogue._read(owner) or {}).get('sources', {})
        facts = redact_values(archived_result_facts(result), lambda value:
                              ABSOLUTE_FRAGMENT.sub('本地输入源', dialogue.redact(owner, value, sources=bindings)))
        return {'topic': 'result', 'experiment_id': facts['experiment_id'], 'facts_json': _json(facts)}

    registry.register('experiments.pairing_preview', PairingPreview,
                      '按 S 引用预览 ENVI / ROI 配对，或按已有预览核验中心取谱。不训练。', pair)
    registry.register('experiments.paired_training_prepare', PairedTrainingPrepare,
                      '用用户核对过的当前配对结果新建训练草稿，等待用户另行确认。', paired_training)
    registry.register('experiments.workspace_training_prepare', WorkspaceTrainingPrepare,
                      '从已保存标注的原图 ROI 一次建立训练方案，直接传范围、整图测试和仅推理编号、取谱、模型、波长和预处理。'
                      '只保存，不启动训练。', workspace_training)
    registry.register('experiments.group_split_preview', GroupSplitPreview,
                      '预览外部原图和标注的划分，使用当前 S 引用。用户确认后才保存划分。工作台已有草稿改用 workspace_split。', split)
    registry.register('experiments.explain_result', ExplainResult,
                      '训练或测试成绩、过拟合与可靠性用 topic=result，指定实验时传 experiment_id。关键波段用 topic=coefficients。'
                      '类别召回和错分方向用 topic=result 的混淆矩阵。只有定位具体原图时才用 topic=errors。'
                      '推理模型如何训练、寻优来源或推理诊断用 topic=inference，不传 experiment_id，读取当前会话聚焦或最近提交的推理及关联训练归档。', explain)
