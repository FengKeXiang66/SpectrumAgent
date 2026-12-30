"""Closed desktop action contract and deterministic dispatch."""
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, StringConstraints, ValidationError, model_validator

from spectrumagent.data import DataError
from spectrumagent.experiments.sampling_preset import Preset, LABELS as PRESET_LABELS
from . import annotation_actions
from .annotation_actions import AnnotationCardAction, AnnotationCatalog, AnnotationRegions, AnnotationRound, AnnotationTask
from .sample_evaluation import Form, MappingRow
from .tools.experiments import DataProfileQuery
from spectrumagent.experiments.data_profile import SourceKind
from .tools import ToolInput
from .tools.inference import BrightnessDraft, InlineInferenceAdjustment, NoForeground, QualityDraft

Uuid = Annotated[str, Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]
Revision = Annotated[int, Field(ge=0, le=2**53-1)]
Positive = Annotated[int, Field(ge=1, le=2**53-1)]
LabelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100,
                                             pattern=r'^[^\x00-\x1f\x7f]+$')]


class TaskConfirmation(ToolInput):
    kind: Literal['task_stop_confirm', 'task_reconcile_confirm']
    offer_id: Uuid


class IntakeAction(ToolInput):
    kind: Literal['intake_check_same_dir', 'intake_use_paired', 'intake_adjust_annotations', 'intake_view_issues',
                  'intake_enter_annotation', 'intake_start_training', 'intake_cancel', 'intake_retry_failed', 'intake_resume',
                  'intake_preview_auto', 'intake_preview_chosen', 'intake_preview_folders']
    intake_id: Uuid


class IntakeSelect(ToolInput):
    kind: Literal['intake_select_mode']
    intake_id: Uuid
    mode: Literal['unlabeled', 'labeled']


class AttachAnnotations(ToolInput):
    kind: Literal['attach_annotations']
    cube_id: Uuid


class AnnotationComplete(ToolInput):
    kind: Literal['annotation_complete']
    preset: Preset | None = None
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


class EditConfirmation(ToolInput):
    kind: Literal['experiment_edit_confirm']
    offer_id: Uuid
    revision: Revision


class ExperimentCancel(ToolInput):
    kind: Literal['experiment_cancel']
    revision: Revision | None = None


class ExperimentResume(ToolInput):
    kind: Literal['experiment_resume']
    revision: Revision | None = None


class StudyCancel(ToolInput):
    kind: Literal['study_cancel']
    study_preview_id: Uuid | None = None


class InferenceCancel(ToolInput):
    kind: Literal['inference_cancel']
    revision: Revision | None = None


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


class WorkspaceRepreview(ToolInput):
    kind: Literal['workspace_repreview']
    preview_id: Uuid
    mode: Literal['mapping', 'group', 'images']
    csv_text: Annotated[str, Field(max_length=200000)] | None = None
    replace: bool = False
    goal: Literal['object', 'batch'] | None = None
    test_numbers: Annotated[list[Positive], Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode='after')
    def coherent(self):
        if ((self.mode == 'mapping') != (self.csv_text is not None)
                or (self.mode == 'images') != (self.test_numbers is not None)
                or self.mode != 'mapping' and self.replace or self.mode == 'mapping' and self.goal):
            raise ValueError('一次只预览一个操作。')
        return self


class BandValidationStart(ToolInput):
    kind: Literal['band_validation_start']
    preparation: Uuid
    manual: list[Positive] = Field(max_length=6)
    background: list[Positive] = Field(max_length=6)


class BandTrialSelect(ToolInput):
    kind: Literal['band_trial_select']
    group: Uuid
    letter: Literal['A', 'B', 'C']


class BandTrialApply(ToolInput):
    kind: Literal['band_trial_apply']
    group: Uuid
    letter: Literal['A', 'B', 'C']
    apply_ref: Uuid


class ImageSplitAction(ToolInput):
    kind: Literal['workspace_split_apply', 'workspace_split_discard']
    preview_id: Uuid


class SpatialApply(ToolInput):
    kind: Literal['spatial_apply']
    preview_id: Uuid


class SpatialMove(ToolInput):
    kind: Literal['spatial_move']
    preview_id: Uuid
    position: Annotated[FiniteFloat, Field(gt=0, lt=1)]
    image_number: Positive | None = None


class ApplyExplicitBandsAction(ToolInput):
    kind: Literal['apply_explicit_bands']
    wavelengths_nm: Annotated[list[Annotated[FiniteFloat, Field(gt=0)]], Field(min_length=2, max_length=256)]
    tolerance_nm: Annotated[FiniteFloat, Field(ge=0)] | None = None
    source_experiment_id: Uuid | None = None
    source_label: Literal['key_bands', 'frozen_bands', 'diff_bands'] | None = None

    @model_validator(mode='after')
    def unique_bands(self):
        waves = sorted(self.wavelengths_nm)
        if any(b - a <= 1e-9 for a, b in zip(waves, waves[1:])):
            raise ValueError('固定波段选择不能有重复波长')
        return self


class WorkspaceImageRoles(ToolInput):
    kind: Literal['workspace_image_roles']
    revision: Positive
    test_numbers: Annotated[list[Positive], Field(max_length=1000)]
    inference_numbers: Annotated[list[Positive], Field(max_length=1000)]

    @model_validator(mode='after')
    def distinct(self):
        numbers = self.test_numbers + self.inference_numbers
        if len(numbers) != len(set(numbers)) or len(numbers) > 1000:
            raise ValueError('图片用途不得重复或超出范围')
        return self


class ArchiveAction(ToolInput):
    kind: Literal['experiment_explain', 'study_from_archive', 'inference_from_reserve']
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
    probe_id: Uuid | None = None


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
    top_min: Revision | None = None
    bottom_min: Revision | None = None
    left_min: Revision | None = None
    right_min: Revision | None = None
    edge_search_columns: Revision | None = None
    edge_bad_fraction: Annotated[FiniteFloat, Field(gt=0, le=1)] | None = None
    edge_low: FiniteFloat | None = None
    edge_high: FiniteFloat | None = None


class InferenceAdjustment(InlineInferenceAdjustment):
    kind: Literal['inference_adjust']
    probe_id: Uuid | None = None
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
    preview_id: Uuid
    replay_id: Uuid | None = None

    @model_validator(mode='after')
    def bind_replay(self):
        if (self.action == 'train') != bool(self.replay_id):
            raise ValueError('请从本次中心核验结果建立训练草稿。')
        return self


class CsvImportUpdateAction(ToolInput):
    target_kind: Literal['classification', 'regression'] | None = None
    kind: Literal['csv_import_update']
    source_ref: Annotated[str, Field(pattern=r'^S[1-9][0-9]*$')]
    expected_sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    target_col_ref: Annotated[str, Field(pattern=r'^C[1-9][0-9]*$')] | None = None
    unlabeled_confirmed: bool | None = None
    wavelength_unit: Literal['nm', 'um'] | None = None
    values_stage: Literal['raw_dn', 'reflectance', 'absorbance', 'preprocessed', 'unknown'] | None = None
    ordinary_without_complete_batches: bool | None = None
    next_intent: Literal['training', 'inference'] | None = None

    def declarations(self):
        return self.model_dump(exclude_none=True, exclude={'kind', 'source_ref', 'expected_sha256'})

    @model_validator(mode='after')
    def valid_declarations(self):
        if not self.declarations():
            raise ValueError('请至少选择一项 CSV 声明。')
        if (self.target_col_ref is not None or self.target_kind is not None) and self.unlabeled_confirmed is True:
            raise ValueError('目标列、目标类型不能与无标签声明同时使用。')
        return self


class CsvImportConfirmAction(ToolInput):
    kind: Literal['csv_import_confirm']
    operation_ref: Annotated[str, Field(pattern=r'^csv-ui:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]
    review_token: Uuid
    next_intent: Literal['training','inference'] | None = None


class CsvGroupSplit(ToolInput):
    kind: Literal['csv_group_split']
    revision: Positive
    table_id: Uuid
    test_numbers: Annotated[list[Positive], Field(min_length=1, max_length=1000)]

    @model_validator(mode='after')
    def distinct(self):
        if len(set(self.test_numbers)) != len(self.test_numbers):
            raise ValueError('测试组编号不能重复')
        return self


class CsvTrainingAction(ToolInput):
    kind: Literal['csv_start_training']
    preset: Preset | None = None
    table_id: Uuid
    test_table_id: Uuid | None = None
    revision: Positive | None = None

    @model_validator(mode='after')
    def replace_test(self):
        if self.preset and (self.revision is not None or self.test_table_id):
            raise ValueError('预处理只适用于新建方案')
        if self.revision is not None and not self.test_table_id:
            raise ValueError('更换测试表需要指定测试表')
        return self


class InferenceFromFilesAction(ToolInput):
    kind: Literal['inference_from_files']
    model_id: Uuid
    paths: Annotated[list[Annotated[str, Field(min_length=1, max_length=32768, pattern=r'^[^\x00-\x1f\x7f]+$')]],
                     Field(min_length=1, max_length=20)]


class InferenceFromHoldoutAction(ToolInput):
    kind: Literal['inference_from_holdout']
    model_id: Uuid


class InferenceFromCsvAction(ToolInput):
    kind: Literal['inference_from_csv']
    table_id: Uuid
    model_id: Uuid | None = None


class DataProfileAdvice(ToolInput):
    kind: Literal['data_profile_advice', 'study_profile_preview', 'study_model_preview']
    profile_id: Uuid
    revision: Positive


class DataProfileRunAction(DataProfileQuery):
    kind: Literal['data_profile_run']
    source_kind: SourceKind


UiAction = Annotated[
    BandTrialSelect | BandTrialApply | BandValidationStart |
    AnnotationCardAction | AnnotationCatalog | AnnotationRegions | AnnotationRound | AnnotationTask |
    TaskConfirmation | EditConfirmation | ExperimentCancel | ExperimentResume | StudyCancel | InferenceCancel |
    IntakeAction | IntakeSelect | IntakeLabels | AttachAnnotations | AnnotationComplete | ConfirmAction | WavelengthAdopt | PairingAction |
    WorkspaceRepreview | WorkspaceImageRoles | ImageSplitAction | SpatialApply | SpatialMove | ApplyExplicitBandsAction | ArchiveAction | StudyAutoStart | StudySwitchTarget | StudyConfirm | StudyAdopt | InferenceProbe |
    InferenceView | InferenceRestart | InferenceAdjustment | SampleEvaluationSubmit | SplitAction | CenterAction |
    CsvImportUpdateAction | CsvImportConfirmAction | CsvTrainingAction | CsvGroupSplit | InferenceFromCsvAction |
    InferenceFromFilesAction | InferenceFromHoldoutAction | DataProfileRunAction | DataProfileAdvice,
    Field(discriminator='kind'),
]

INTAKE_COMMANDS = {
    'intake_check_same_dir': '检查同目录标注', 'intake_use_paired': '使用已配对标注',
    'intake_preview_chosen': '预览已选图片自动标注', 'intake_preview_auto': '预览本批自动标注', 'intake_preview_folders': '按文件夹创建标签',
    'intake_adjust_annotations': '调整标注路径', 'intake_view_issues': '查看导入异常',
    'intake_enter_annotation': '进入人工标注', 'intake_start_training': '配置预处理与训练',
    'intake_resume': 'resume', 'intake_retry_failed': 'retry_failed',
    'intake_cancel': '取消数据导入', 'intake_select_mode': '选择导入方式', 'intake_create_labels': 'create_labels',
}
LABELS = {
    'experiment_edit_confirm': '确认卡片中的方案操作',
    'inference_from_files': '用所选文件建推理方案', 'inference_from_holdout': '用模型的空间留出区域建推理方案',
    'workspace_image_roles': '更新训练、测试与仅推理图片', 'inference_from_reserve': '用本模型的仅推理图片建方案',
    'workspace_repreview': '重新预览工作台分组', 'workspace_split_apply': '确认应用工作台预览', 'workspace_split_discard': '放弃工作台预览',
    'experiment_cancel': '关闭训练方案', 'experiment_resume': '回到训练方案编辑',
    'study_cancel': '关闭寻优方案', 'inference_cancel': '关闭推理方案',
    'attach_annotations': '接入已有标注', 'annotation_complete': '标注完成，配置预处理与训练',
    **INTAKE_COMMANDS, 'intake_retry_failed': '重试登记失败项', 'intake_resume': '继续上次导入',
    'intake_create_labels': '创建标签', 'experiment_confirm': '确认执行训练',
    'wavelength_adopt': '采用波长建议', 'experiment_explain': '解释实验结果',
    'study_profile_preview': '预览 A 报告建议的对比方案', 'study_model_preview': '预览建模与寻优方案',
    'study_auto_start': '训练集内自动寻优', 'study_from_archive': '基于归档实验数据寻优',
    'study_confirm': '确认寻优', 'inference_confirm': '确认推理',
    'inference_view_latest': '查看上次推理结果', 'inference_restart': '新建推理方案',
    'inference_adjust': '应用推理参数微调', 'sample_evaluation_submit': '声明实物评价并生成报告',
    'csv_import_update': '更新 CSV 导入声明', 'data_profile_run': '查看数据分布',
    'data_profile_advice': '请 AI 解读 A 报告，给我建模建议',
    'csv_import_confirm': '确认导入 CSV', 'inference_from_csv': '用已归档模型预测此表',
}


def label(action):
    kind = action['kind']
    if kind in ('csv_start_training', 'annotation_complete') and action.get('preset'):
        source = '采样表' if kind == 'csv_start_training' else '标注原图'
        return f"用{source}建方案，{PRESET_LABELS[action['preset']]}"
    if kind == 'csv_group_split':
        return f"确认留出 {len(action['test_numbers'])} 组测试，其余训练"
    if kind == 'csv_start_training':
        if action.get('revision') is not None:
            return '更换测试表 · ' + action['test_table_id'][:8]
        return '新建训练方案 · ' + action['table_id'][:8]
    if kind == 'task_stop_confirm':
        return '确认停止后台任务'
    if kind == 'task_reconcile_confirm':
        return '仅核对原执行记录'
    if kind == 'band_validation_start':
        return '开始开发验证'
    if kind == 'band_trial_select':
        return f"基于波段方案 {action['letter']} 调整"
    if kind == 'band_trial_apply':
        return f"应用波段方案 {action['letter']} 到当前草稿"
    if kind in annotation_actions.KINDS:
        return annotation_actions.label(action)
    if kind == 'spatial_apply':
        return '应用空间划分'
    if kind == 'spatial_move':
        return '调整空间分界线'
    if kind == 'apply_explicit_bands':
        n = len(action['wavelengths_nm'])
        return {'key_bands': f'用前 {n} 个关键波段更新训练方案',
                'frozen_bands': f'用冻结入选波段（{n} 个）更新训练方案',
                'diff_bands': f'用前 {n} 个差异波段更新训练方案'}.get(action.get('source_label'), f'用 {n} 个固定波段更新训练方案')
    if kind == 'intake_create_labels':
        names = action['names']
        suffix = f" 等 {len(names)} 个" if len(names) > 10 else ''
        return '创建标签：' + '、'.join(names[:10]) + suffix
    index = action.get('candidate_id')
    if kind == 'study_adopt':
        return '采用最高分候选并审阅训练方案' if index is None else f'采用候选 {index}'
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


def update_csv_import(machine, content, action):
    from spectrumagent.csv_store.chat_import import review_answer
    from .tools.experiments import CsvImportDraft

    owner = machine.session_id
    service = machine.tools.experiment_dialogue.csv_import
    try:
        args = CsvImportDraft(source_ref=action.source_ref, **action.declarations())
        service.inspect(owner, args, draft=True, expected_sha256=action.expected_sha256)
    except DataError as error:
        detail = (error.payload.detail if error.code == 'CSV_REVIEW_STALE'
                  else '无法核验当前 CSV，请重新探查后再应用选择。')
        yield 'error', {'code': error.code, 'detail': detail}
        return
    except ValidationError:
        yield 'error', {'code': 'TOOL_ARGS_INVALID', 'detail': 'CSV 引用不合法，请重新探查。'}
        return
    card = service.read(owner, action.source_ref)['card']
    answer = review_answer(card)
    row = machine.store.new_round(owner, content, [], 'running')
    yield machine._step_event(machine.store.add_step(row, 'experiments.csv_import_presentation', {}, 'ok', card, 0))
    machine.store.save_answer(row['id'], answer)
    machine.store.round_status(row['id'], 'done')
    if card['ready']:
        yield 'done', {'content': answer, 'step_count': 1}
    else:
        yield 'clarify', {'question': answer, 'step_count': 1, 'task_result': 'needs_input'}


def run_data_profile(machine, content, action):
    from spectrumagent.data.validation import local_error

    owner = machine.session_id
    row = machine.store.new_round(owner, content, [], 'running')
    control = getattr(machine, 'control', None)
    try:
        yield 'progress', {'phase': 'tool', 'tool': 'experiments.data_profile'}
        try:
            service = machine.tools.experiment_dialogue.data_profiles
            check = control.check if control else lambda: None
            scope = service.report_scope(owner) if action.source_kind == 'active_draft' else None
            doc = ((scope.initial_training.get('record') or {}).get('document') or {}) if scope else {}
            if doc.get('csv_selection') and (doc.get('train') or {}).get('kind') == 'managed_v1':
                result = service.training_profile(owner, scope, 'active_draft', check=check)
            else:
                result = service.run(owner, action.source_kind, action.table_id, check=check)
        except DataError as error:
            machine.store.cancel_running(row['id'])
            yield 'error', {'code': error.code, 'detail': local_error(
                error, {}, lambda text: machine.tools.experiment_dialogue.redact(owner, text))}
            return
        if result['status'] == 'succeeded':
            from .draft_actions import profile_card
            card = profile_card(result)
            yield machine._step_event(machine.store.add_step(row, 'experiments.data_profile_presentation', {}, 'ok', card, 0))
            answer = '训练集体检已完成。可查看 A 报告或请 AI 解读。' if result.get('revision') else '数据体检已完成，请查看分布、质量与差异分析。'
            event, payload = 'done', {'content':answer, 'step_count':1}
        else:
            answer = result.get('reason') or result['message'] + ' 可在「项目光谱表」中为目标表点击「查看数据分布」。'
            event, payload = 'clarify', {'question':answer, 'step_count':0}
        machine.store.save_answer(row['id'], answer)
        machine.store.round_status(row['id'], 'done')
        yield event, payload
    except BaseException:
        machine.store.cancel_running(row['id'])
        raise


def dispatch(machine, action):
    from .experiment_flow import generate as experiment
    from .inference_flow import INPUT_ACTIONS, generate as inference
    from .sample_evaluation import generate as sample_evaluation

    kind = action['kind']
    if kind == 'experiment_edit_confirm':
        from .experiment_authorization import reviewed_edit, EditDenied
        from .router import _answer
        from .workflow import generate
        try:
            proposal = reviewed_edit(machine, action)
        except EditDenied as error:
            return _answer(machine, label(action), error.payload.detail)
        return generate(machine, content=label(action), proposal=proposal)
    if kind in ('task_stop_confirm', 'task_reconcile_confirm'):
        from .task_control import confirm
        return confirm(machine, label(action), action)
    if kind == 'band_validation_start':
        from .band_validation import dispatch as start_validation
        return start_validation(machine.tools, action)
    if kind in ('band_trial_apply', 'band_trial_select'):
        from .band_application import dispatch as band_action
        return band_action(machine, action)
    if kind in {'csv_import_update', 'csv_import_confirm', 'csv_start_training', 'csv_group_split', 'inference_from_csv'} and getattr(machine.tools, 'work', False):
        raise DataError('WORKSPACE_SCOPE', '项目 CSV 的训练与推理请在项目全局会话操作。')
    inference_entry = kind in INPUT_ACTIONS
    if (inference_entry or kind in {'experiment_cancel', 'experiment_resume', 'study_cancel', 'inference_cancel'}) and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话操作方案草稿。')
    content = label(action)
    if kind == 'center_action' and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话操作中心取谱。')
    if kind in ('pairing_action', 'center_action') and action['action'] == 'train':
        from .workflow import generate
        from .experiment_authorization import PAIRED
        if not action.get('preview_id'):
            from .router import _answer
            return _answer(machine, content, '请从已核对的配对预览卡建立训练草稿。')
        args = {key: action[key] for key in ('preview_id', 'replay_id') if action.get(key)}
        return generate(machine, content=content, edit_action=(PAIRED, args))
    if kind in annotation_actions.KINDS:
        from .annotation_dialogue import generate
        return generate(machine, content, ui_action=action)
    if inference_entry or kind in ('csv_start_training', 'intake_start_training', 'study_from_archive'):
        from .session_facts import machine_facts
        from .workflow_rules import decide, subjects
        from .workflow_display import describe
        from .router import _answer
        domain, source = ('inference', 'archive') if inference_entry else {
            'csv_start_training': ('training', 'csv'), 'intake_start_training': ('training', 'workspace'),
            'study_from_archive': ('study', 'archive')}[kind]
        facts = machine_facts(machine)
        entry = next(n.target for n in subjects(facts) if n.target.kind == 'entry'
                     and n.target.domain == domain and n.target.reference == source)
        gate = decide(facts, 'prepare', entry)
        if gate.phase in ('blocked', 'needs_input', 'choose'):
            return _answer(machine, content, describe(gate))
    if kind in ('workspace_image_roles', 'apply_explicit_bands', 'spatial_apply', 'spatial_move', 'workspace_split_apply',
                'workspace_split_discard', 'workspace_repreview') and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话更新训练方案。')
    if kind == 'csv_group_split':
        from .workflow import generate
        return generate(machine, content=content, edit_action=('experiments.csv_split', action))
    if kind == 'workspace_image_roles':
        from .experiment_authorization import UPDATE
        from .workflow import generate
        args = dict(expected_revision=action['revision'], test_numbers=action['test_numbers'],
                    inference_numbers=action['inference_numbers'])
        return generate(machine, content=content, edit_action=(UPDATE, args))
    if kind in ('study_profile_preview', 'study_model_preview') and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局对话预览对比方案。')
    if kind == 'data_profile_advice':
        if getattr(machine.tools, 'work', False):
            raise DataError('SESSION_SCOPE_MISMATCH', '请在本项目的全局对话解读报告。')
        from .profile_advice import generate
        return generate(machine, content, action)
    if kind == 'data_profile_run':
        if getattr(machine.tools, 'work', False):
            raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话查看数据体检。')
        return run_data_profile(machine, content, DataProfileRunAction.model_validate(action))
    if kind == 'attach_annotations':
        intake = machine.tools.data_intake
        if not intake or machine.tools.work:
            raise DataError('SESSION_SCOPE_MISMATCH', '请在本项目的全局对话接入标注。')
        return intake.attach(machine, content, action['cube_id'])
    if kind == 'annotation_complete':
        intake = machine.tools.data_intake
        if not intake: raise DataError('TOOL_NOT_IMPLEMENTED', '数据接入暂不可用')
        return intake.generate(machine, content, '标注后配置', intake.read(machine.session_id),
                               completed_cube_ids=action['cube_ids'], preset=action.get('preset'))
    if kind == 'csv_import_update':
        return update_csv_import(machine, content, CsvImportUpdateAction.model_validate(action))
    if kind == 'csv_import_confirm':
        def confirmed():
            try:
                card = machine.tools.experiment_dialogue.csv_import.confirm(
                    machine.session_id, action['operation_ref'], action['review_token'])
            except DataError as error:
                detail = (error.payload.detail if error.code in {'CSV_REVIEW_STALE', 'CSV_IMPORT_PENDING'}
                          else '本机导入校验失败。请重新探查并核对源文件、映射及确认卡。')
                yield 'error', {'code': error.code, 'detail': detail}
                return
            row = machine.store.new_round(machine.session_id, content, [], 'running')
            yield machine._step_event(machine.store.add_step(row, 'experiments.csv_import_presentation', {}, 'ok', card, 0))
            answer = 'CSV 已导入，可在卡片中选择下一步。'
            machine.store.save_answer(row['id'], answer)
            machine.store.round_status(row['id'], 'done')
            yield 'done', {'content': answer, 'step_count': 1}
        return confirmed()
    if kind in INTAKE_COMMANDS:
        intake = machine.tools.data_intake
        if not intake:
            raise DataError('TOOL_NOT_IMPLEMENTED', '数据接入暂不可用')
        if kind in {'intake_preview_auto','intake_preview_chosen','intake_preview_folders'}:
            from .annotation_dialogue import generate
            if machine.tools.work:
                raise DataError('SESSION_SCOPE_MISMATCH','请在原项目的全局会话预览导入批次。')
            return generate(machine, content, expected_intake=action['intake_id'], ui_action=action)
        if kind=='intake_create_labels':
            from .annotation_dialogue import generate
            current = intake.read(machine.session_id)
            if not current or current['id']!=action['intake_id'] or current['stage']=='cancelled':
                raise DataError('SESSION_REFERENCE_INVALID','导入卡片已失效，请重新查看项目标签。')
            return generate(machine, content, explicit_labels=action['names'], expected_intake=action['intake_id'])
        return intake.generate(machine, content, INTAKE_COMMANDS[kind], intake.read(machine.session_id),
                               expected_id=action['intake_id'], choice=action.get('mode'))
    if kind == 'sample_evaluation_submit':
        return sample_evaluation(machine, command=Form.model_validate({k: v for k, v in action.items() if k != 'kind'}))
    if kind in {'experiment_confirm', 'inference_confirm', 'study_confirm'}:
        from .router import confirmation_route
        return confirmation_route(machine, machine.tools.experiment_dialogue, content,
                                  kind.removesuffix('_confirm'), action=action)
    if kind in {'experiment_cancel', 'experiment_resume', 'inference_cancel', 'study_cancel',
                'study_switch_target', 'study_auto_start', 'study_profile_preview', 'study_model_preview', 'study_adopt'}:
        from .session_facts import machine_facts
        from .workflow_rules import decide, subjects
        from .workflow_display import describe
        from .router import _answer
        facts = machine_facts(machine)
        domain = 'training' if kind.startswith('experiment') else kind.split('_')[0]
        category, operation = 'draft', 'close'
        if kind in ('study_auto_start', 'study_profile_preview', 'study_model_preview'):
            category, operation = 'entry', 'prepare'
        elif kind == 'study_adopt':
            category, operation = 'task', 'adopt'
        elif kind == 'study_switch_target':
            operation = 'edit'
        elif kind == 'experiment_resume':
            operation = 'edit' if facts.workflow.training and facts.workflow.training.active else 'resume'
        ref = 'training' if category == 'entry' else action.get('study_preview_id') or action.get('study_id')
        target = next((n.target for n in subjects(facts) if n.target.domain == domain
                       and n.target.kind == category and (ref is None or ref == n.target.reference)), None)
        explicit_revision = action.get('revision')
        if target:
            if explicit_revision is not None and explicit_revision != target.revision:
                return _answer(machine, content, '原修订已变化，请重新查看对应方案。')
            gate = decide(facts, operation, target)
            if gate.phase in ('blocked', 'needs_input', 'choose'):
                return _answer(machine, content, describe(gate))
            if category == 'draft':
                action = {**action, 'revision': target.revision}
                if domain == 'study':
                    action['study_preview_id'] = target.reference
        elif not (kind == 'study_adopt' or kind == 'experiment_resume' and explicit_revision is None):
            return _answer(machine, content, '原方案已变化或关闭，请核对当前卡片。')
        if kind in ('experiment_resume', 'study_adopt'):
            from .workflow import generate
            from .experiment_authorization import RESUME, ADOPT
            resume_args = {'revision': explicit_revision} if explicit_revision is not None else {}
            edit = (RESUME, resume_args) if kind == 'experiment_resume' else (ADOPT, {
                'study_id': action['study_id'], 'candidate_id': action.get('candidate_id')})
            return generate(machine, content=content, edit_action=edit)
        # Older Study archives are outside the live window. Their exact ID
        # still goes through result ownership and candidate verification.
    if kind == 'inference_cancel':
        draft = machine.tools.experiment_dialogue.inference.read(machine.session_id)
        if not draft or draft['revision'] != action.get('revision'):
            return _answer(machine, content, '推理方案已变化，请核对当前卡片。')
        return inference(machine, content, ui_action=action, expected_draft=draft)
    if kind.startswith('inference_'):
        return inference(machine, content, ui_action=action)
    return experiment(machine, content, ui_action=action)
