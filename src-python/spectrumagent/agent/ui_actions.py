"""Closed desktop action contract and deterministic dispatch."""
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, StringConstraints, ValidationError, model_validator

from spectrumagent.data import DataError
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


class ExperimentCancel(ToolInput):
    kind: Literal['experiment_cancel']


class ExperimentResume(ToolInput):
    kind: Literal['experiment_resume']


class StudyCancel(ToolInput):
    kind: Literal['study_cancel']


class InferenceCancel(ToolInput):
    kind: Literal['inference_cancel']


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


class CsvTrainingAction(ToolInput):
    kind: Literal['csv_start_training']
    table_id: Uuid
    test_table_id: Uuid | None = None


class InferenceFromCsvAction(ToolInput):
    kind: Literal['inference_from_csv']
    table_id: Uuid
    model_id: Uuid | None = None


class DataProfileRunAction(DataProfileQuery):
    kind: Literal['data_profile_run']
    source_kind: SourceKind


UiAction = Annotated[
    ExperimentCancel | ExperimentResume | StudyCancel | InferenceCancel |
    IntakeAction | IntakeSelect | IntakeLabels | AnnotationComplete | ConfirmAction | WavelengthAdopt | PairingAction |
    ApplyExplicitBandsAction | ArchiveAction | StudyAutoStart | StudySwitchTarget | StudyConfirm | StudyAdopt | InferenceProbe |
    InferenceView | InferenceRestart | InferenceAdjustment | SampleEvaluationSubmit | SplitAction | CenterAction |
    CsvImportUpdateAction | CsvImportConfirmAction | CsvTrainingAction | InferenceFromCsvAction | DataProfileRunAction,
    Field(discriminator='kind'),
]

INTAKE_COMMANDS = {
    'intake_check_same_dir': '检查同目录标注', 'intake_use_paired': '使用已配对标注',
    'intake_adjust_annotations': '调整标注路径', 'intake_view_issues': '查看导入异常',
    'intake_enter_annotation': '进入人工标注', 'intake_start_training': '配置预处理与训练',
    'intake_cancel': '取消数据导入', 'intake_select_mode': '选择导入方式', 'intake_create_labels': 'create_labels',
}
LABELS = {
    'experiment_cancel': '取消训练草稿', 'experiment_resume': '回到训练方案编辑',
    'study_cancel': '取消寻优', 'inference_cancel': '取消推理草稿',
    'annotation_complete': '标注完成，配置预处理与训练',
    **INTAKE_COMMANDS, 'intake_create_labels': '创建标签', 'experiment_confirm': '确认执行训练',
    'wavelength_adopt': '采用波长建议', 'experiment_explain': '解释实验结果',
    'study_auto_start': '训练集内自动寻优', 'study_from_archive': '基于归档实验数据寻优',
    'study_confirm': '确认寻优', 'inference_confirm': '确认推理',
    'inference_view_latest': '查看上次推理结果', 'inference_restart': '新建推理方案',
    'inference_adjust': '应用推理参数微调', 'sample_evaluation_submit': '声明实物评价并生成报告',
    'csv_import_update': '更新 CSV 导入声明', 'data_profile_run': '查看数据分布与类间差异',
    'csv_import_confirm': '确认导入 CSV', 'csv_start_training': '用此 CSV 新建训练方案', 'inference_from_csv': '用已归档模型预测此表',
}


def label(action):
    kind = action['kind']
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
    from spectrumagent.data.validation import safe_error

    owner = machine.session_id
    row = machine.store.new_round(owner, content, [], 'running')
    control = getattr(machine, 'control', None)
    yield 'progress', {'phase': 'tool', 'tool': 'experiments.data_profile'}
    try:
        result = machine.tools.experiment_dialogue.data_profiles.run(
            owner, action.source_kind, action.table_id, check=control.check if control else lambda: None)
    except DataError as error:
        machine.store.round_status(row['id'], 'error')
        yield 'error', {'code': error.code, 'detail': safe_error(error).get('detail', '无法读取所选数据。')}
        return
    if result['status'] == 'succeeded':
        card = {key:result[key] for key in ('profile_id', 'source_kind', 'total_count', 'valid_count')}
        yield machine._step_event(machine.store.add_step(row, 'experiments.data_profile_presentation', {}, 'ok', card, 0))
        answer = '数据体检已完成，请查看分布、质量与差异分析。'
        event, payload = 'done', {'content':answer, 'step_count':1}
    else:
        answer = result['message'] + ' 可在「项目 CSV」中为目标表点击「查看数据分布与类间差异」。'
        event, payload = 'clarify', {'question':answer, 'step_count':0}
    machine.store.save_answer(row['id'], answer)
    machine.store.round_status(row['id'], 'done')
    yield event, payload


def dispatch(machine, action):
    from .experiment_flow import generate as experiment
    from .inference_flow import generate as inference
    from .sample_evaluation import generate as sample_evaluation

    kind = action['kind']
    if kind in {'csv_import_update', 'csv_import_confirm', 'csv_start_training', 'inference_from_csv'} and getattr(machine.tools, 'work', False):
        raise DataError('WORKSPACE_SCOPE', '项目 CSV 的分类训练与推理请在项目全局会话操作。')
    if kind in {'experiment_cancel', 'experiment_resume', 'study_cancel', 'inference_cancel'} and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话操作方案草稿。')
    content = label(action)
    if kind == 'apply_explicit_bands' and getattr(machine.tools, 'work', False):
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话更新训练方案。')
    if kind == 'data_profile_run':
        if getattr(machine.tools, 'work', False):
            raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话查看数据体检。')
        return run_data_profile(machine, content, DataProfileRunAction.model_validate(action))
    if kind == 'annotation_complete':
        intake = machine.tools.data_intake
        if not intake: raise DataError('TOOL_NOT_IMPLEMENTED', '数据接入暂不可用')
        return intake.generate(machine, content, '标注后配置', intake.read(machine.session_id),
                               completed_cube_ids=action['cube_ids'])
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
        # Older buttons can omit a reference. Bind the server selection now,
        # while still requiring any supplied revision and token to match.
        flow = kind.removesuffix('_confirm')
        target = machine.tools.experiment_dialogue.confirmation(machine.session_id, flow)
        handler = inference if flow == 'inference' else experiment
        return handler(machine, content, ui_action=action, confirmation=target)
    if kind.startswith('inference_'):
        return inference(machine, content, ui_action=action)
    return experiment(machine, content, ui_action=action)
