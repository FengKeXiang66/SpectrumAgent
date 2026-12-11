"""Closed desktop action contract and deterministic dispatch."""
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, StringConstraints, model_validator

from spectrumagent.data import DataError
from .sample_evaluation import Form, MappingRow
from .tools import ToolInput
from .tools.inference import BrightnessDraft, InlineInferenceAdjustment, NoForeground, QualityDraft

Uuid = Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]
Revision = Annotated[int, Field(ge=0, le=2**53-1)]
Positive = Annotated[int, Field(ge=1, le=2**53-1)]
LabelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100,
                                             pattern=r'^[^\x00-\x1f\x7f]+$')]


class IntakeAction(ToolInput):
    kind: Literal['intake_check_same_dir', 'intake_use_paired', 'intake_adjust_annotations', 'intake_view_issues',
                  'intake_enter_annotation', 'intake_start_training', 'intake_cancel']
    intake_id: Uuid


class IntakeSelect(ToolInput):
    kind: Literal['intake_select_mode']
    intake_id: Uuid
    mode: Literal['unlabeled', 'labeled']


class AnnotationComplete(ToolInput):
    kind: Literal['annotation_complete']
    cube_ids: Annotated[list[Uuid], Field(min_length=1, max_length=1000)]

    @model_validator(mode='after')
    def unique_cubes(self):
        if len(set(self.cube_ids)) != len(self.cube_ids):
            raise ValueError('本次标注范围不能重复')
        return self


class IntakeLabels(ToolInput):
    kind: Literal['intake_create_labels']
    intake_id: Uuid
    names: Annotated[list[LabelName], Field(min_length=1, max_length=100)]


class ConfirmAction(ToolInput):
    kind: Literal['experiment_confirm', 'inference_confirm']
    revision: Revision | None = None
    review_token: Uuid | None = None


class WavelengthAdopt(ToolInput):
    kind: Literal['wavelength_adopt']
    revision: Revision


class PairingAction(ToolInput):
    kind: Literal['pairing_action']
    action: Literal['approve', 'edit', 'train']
    preview_id: Uuid | None = None


class ArchiveAction(ToolInput):
    kind: Literal['experiment_explain', 'study_from_archive']
    experiment_id: Uuid


class StudyAutoStart(ToolInput):
    kind: Literal['study_auto_start']
    revision: Revision
    folds: Annotated[int, Field(ge=2, le=10)]


class StudySwitchTarget(ToolInput):
    kind: Literal['study_switch_target']
    evaluation_target: Literal['sample', 'pixel']
    study_preview_id: Uuid | None = None


class StudyConfirm(ToolInput):
    kind: Literal['study_confirm']
    study_preview_id: Uuid


class StudyAdopt(ToolInput):
    kind: Literal['study_adopt']
    study_id: Uuid
    candidate_id: Positive | None = None


class InferenceProbe(ToolInput):
    kind: Literal['inference_probe']
    action: Literal['probe', 'adopt', 'disable']
    revision: Revision | None = None


class InferenceView(ToolInput):
    kind: Literal['inference_view_latest']


class InferenceRestart(ToolInput):
    kind: Literal['inference_restart']
    revision: Revision
    token: Uuid | None = None


class ActionQuality(QualityDraft):
    min_std: Annotated[FiniteFloat, Field(ge=0)] | None = None
    max_zero_fraction: Annotated[FiniteFloat, Field(ge=0, le=1)] | None = None


class ActionBrightness(BrightnessDraft):
    wavelengths_nm: Annotated[list[Annotated[FiniteFloat, Field(gt=0)]], Field(min_length=1, max_length=10000)] | None = None
    threshold: FiniteFloat | None = None
    left_min: Revision | None = None
    right_min: Revision | None = None
    edge_search_columns: Revision | None = None
    edge_bad_fraction: Annotated[FiniteFloat, Field(gt=0, le=1)] | None = None
    edge_low: FiniteFloat | None = None
    edge_high: FiniteFloat | None = None


class InferenceAdjustment(InlineInferenceAdjustment):
    kind: Literal['inference_adjust']
    expected_revision: Revision
    quality: ActionQuality | None = None
    foreground: Annotated[NoForeground | ActionBrightness, Field(discriminator='mode')] | None = None


class ActionMappingRow(MappingRow):
    sample_id: Annotated[str, Field(min_length=1, max_length=160, pattern=r'^[^\x00-\x1f\x7f]+$')]


class SampleEvaluationSubmit(Form):
    kind: Literal['sample_evaluation_submit']
    experiment_id: Uuid
    expected_revision: Revision
    mapping: Annotated[list[ActionMappingRow], Field(max_length=4096)] = []
    mapping_csv: Annotated[str, Field(min_length=1, max_length=32768, pattern=r'^[^\x00-\x1f\x7f]+$')] | None = None

    @model_validator(mode='after')
    def valid_mapping_input(self):
        if self.mapping_csv is not None and (self.mode != 'MAPPED' or self.mapping):
            raise ValueError('CSV 分组表仅用于 MAPPED，不能同时传两份映射')
        return self


class SplitAction(ToolInput):
    kind: Literal['split_action']
    action: Literal['view', 'confirm', 'baseline']
    split_id: Uuid | None = None


class CenterAction(ToolInput):
    kind: Literal['center_action']
    action: Literal['verify', 'train']
    preview_id: Uuid | None = None


class CsvTrainingAction(ToolInput):
    kind: Literal['csv_start_training']
    table_id: Uuid
    test_table_id: Uuid | None = None


class InferenceFromCsvAction(ToolInput):
    kind: Literal['inference_from_csv']
    table_id: Uuid
    model_id: Uuid | None = None


UiAction = Annotated[
    IntakeAction | IntakeSelect | IntakeLabels | AnnotationComplete | ConfirmAction | WavelengthAdopt | PairingAction |
    ArchiveAction | StudyAutoStart | StudySwitchTarget | StudyConfirm | StudyAdopt | InferenceProbe |
    InferenceView | InferenceRestart | InferenceAdjustment | SampleEvaluationSubmit | SplitAction | CenterAction |
    CsvTrainingAction | InferenceFromCsvAction,
    Field(discriminator='kind'),
]

INTAKE_COMMANDS = {
    'intake_check_same_dir': '检查同目录标注', 'intake_use_paired': '使用已配对标注',
    'intake_adjust_annotations': '调整标注路径', 'intake_view_issues': '查看导入异常',
    'intake_enter_annotation': '进入人工标注', 'intake_start_training': '配置预处理与训练',
    'intake_cancel': '取消数据导入', 'intake_select_mode': '选择导入方式', 'intake_create_labels': 'create_labels',
}
LABELS = {
    'annotation_complete': '标注完成，配置预处理与训练',
    **INTAKE_COMMANDS, 'intake_create_labels': '创建标签', 'experiment_confirm': '确认执行训练',
    'wavelength_adopt': '采用波长建议', 'experiment_explain': '解释实验结果',
    'study_auto_start': '训练集内自动寻优', 'study_from_archive': '基于归档实验数据寻优',
    'study_confirm': '确认寻优', 'inference_confirm': '确认推理',
    'inference_view_latest': '查看上次推理结果', 'inference_restart': '新建推理方案',
    'inference_adjust': '应用推理参数微调', 'sample_evaluation_submit': '声明实物评价并生成报告',
    'csv_start_training': '用此 CSV 新建训练方案', 'inference_from_csv': '用已归档模型预测此表',
}


def label(action):
    kind = action['kind']
    if kind == 'intake_create_labels':
        names = action['names']
        suffix = f" 等 {len(names)} 个" if len(names) > 10 else ''
        return '创建标签：' + '、'.join(names[:10]) + suffix
    index = action.get('candidate_id')
    if kind == 'study_adopt':
        return '采用最高分方案新建正式训练' if index is None else f'采用候选 {index}'
    if kind == 'intake_select_mode':
        return '按未标注直接导入' if action['mode'] == 'unlabeled' else '按已有标注导入'
    if kind == 'study_switch_target':
        return '改为实物评分' if action['evaluation_target'] == 'sample' else '改为观测评分'
    options = {
        'pairing_action': {'approve': '检查配对关系', 'edit': '调整目录用途', 'train': '用配对结果新建训练方案'},
        'inference_probe': {'probe': '探查前景', 'adopt': '采用前景建议', 'disable': '关闭前景筛选'},
        'split_action': {'view': '查看逐图明细', 'confirm': '确认保存划分', 'baseline': '用已保存划分新建基线训练方案'},
        'center_action': {'verify': '核验中心取谱', 'train': '用本次取谱结果新建训练方案'},
    }
    return options[kind][action['action']] if kind in options else LABELS[kind]


def dispatch(machine, action):
    from .experiment_flow import generate as experiment
    from .inference_flow import generate as inference
    from .sample_evaluation import generate as sample_evaluation

    kind = action['kind']
    if kind in {'csv_start_training', 'inference_from_csv'} and getattr(machine.tools, 'work', False):
        raise DataError('WORKSPACE_SCOPE', '项目 CSV 的分类训练与推理请在项目全局会话操作。')
    content = label(action)
    if kind == 'annotation_complete':
        intake = machine.tools.data_intake
        if not intake: raise DataError('TOOL_NOT_IMPLEMENTED', '数据接入暂不可用')
        return intake.generate(machine, content, '标注后配置', intake.read(machine.session_id),
                               completed_cube_ids=action['cube_ids'])
    if kind in INTAKE_COMMANDS:
        intake = machine.tools.data_intake
        if not intake:
            raise DataError('TOOL_NOT_IMPLEMENTED', '数据接入暂不可用')
        return intake.generate(machine, content, INTAKE_COMMANDS[kind], intake.read(machine.session_id),
                               expected_id=action['intake_id'], choice=action.get('mode'), label_names=action.get('names'))
    if kind == 'sample_evaluation_submit':
        return sample_evaluation(machine, command=Form.model_validate({k: v for k, v in action.items() if k != 'kind'}))
    if kind.startswith('inference_'):
        return inference(machine, content, ui_action=action)
    return experiment(machine, content, ui_action=action)
