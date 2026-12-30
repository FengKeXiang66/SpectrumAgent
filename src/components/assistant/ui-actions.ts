import { labelListText } from './label-names.ts';
/** Desktop card actions have a separate wire format. */
export type IntakeCardAction = 'intake_check_same_dir' | 'intake_use_paired' | 'intake_adjust_annotations'
  | 'intake_view_issues' | 'intake_enter_annotation' | 'intake_start_training' | 'intake_cancel' | 'intake_retry_failed' | 'intake_resume'
  | 'intake_preview_auto' | 'intake_preview_chosen' | 'intake_preview_folders';

export type InlineAdjustment = {
  neighborhood?: number;
  probe_id?: string;
  expected_revision: number;
  quality?: { min_mean?: number; min_std?: number; max_zero_fraction?: number; saturation?: number | null };
  foreground?: { mode: 'none' } | { mode: 'brightness_edges'; wavelengths_nm?: number[]; threshold?: number;
    top_min?: number; bottom_min?: number; left_min?: number; right_min?: number; edge_search_columns?: number; edge_bad_fraction?: number;
    edge_low?: number; edge_high?: number };
};

export type ApplyExplicitBandsAction = {
  kind: 'apply_explicit_bands';
  wavelengths_nm: number[];
  tolerance_nm?: number;
  source_experiment_id?: string;
  source_label?: 'key_bands' | 'frozen_bands' | 'diff_bands';
};

export type AnnotationOperation = 'labels'|'permission'|'freeze'|'reuse'|'cancel'|'cancel_auto'
  |'start'|'verify'|'resegment'|'retry'|'single'|'multiple'|'interior'|'samples'|'expected'|'defaults'
  |'scope'|'intake'|'chosen'|'project'|'screen'|'sam'|'bright'|'dark'|'auto'|'trim'
  |'previous'|'next'|'use_all'|'replace'|'close';
export type TaskOperation = 'progress'|'stop'|'errors'|'results'|'retry_failed'|'resume'|'retry_empty'|'verify_task';
export type ReferencePurpose = 'reference'|'exclude'|'test'|'revoke';
export type AnnotationAction =
  | {kind:'annotation_card'; card_ref:string; operation:AnnotationOperation; declare?:boolean; radius?:number}
  | {kind:'annotation_catalog'; operation:'catalog'|'rounds'}
  | {kind:'task_stop_confirm'|'task_reconcile_confirm'; offer_id:string}
  | {kind:'annotation_task'; control_ref:string; operation:TaskOperation}
  | {kind:'annotation_regions'; card_ref:string; samples:string[]; batch?:string; object_id?:string; purpose?:ReferencePurpose}
  | {kind:'annotation_round'; card_ref:string; operation:'use'|'renew'; code:string};

export type UiAction =
  | {kind:'workspace_image_roles';revision:number;test_numbers:number[];inference_numbers:number[]}
  | {kind:'inference_from_reserve';experiment_id:string}
  | {kind:'inference_from_holdout';model_id:string}
  | {kind:'inference_from_files';model_id:string;paths:string[]}
  | {kind:'band_validation_start';preparation:string;manual:number[];background:number[]}
  | {kind:'band_trial_select';group:string;letter:'A'|'B'|'C'}
  | {kind:'band_trial_apply';group:string;letter:'A'|'B'|'C';apply_ref:string}
  | AnnotationAction
  | {kind:'spatial_move';preview_id:string;position:number;image_number?:number}
  | {kind:'workspace_repreview';preview_id:string;mode:'mapping'|'group'|'images';csv_text?:string;replace?:boolean;goal?:'object'|'batch';test_numbers?:number[]}
  | {kind:'workspace_split_apply'|'workspace_split_discard';preview_id:string}
  | {kind:'spatial_apply';preview_id:string}
  | ApplyExplicitBandsAction
  | { kind: 'attach_annotations'; cube_id:string }
  | { kind: 'annotation_complete'; cube_ids: string[]; preset?:Preset }
  | { kind: IntakeCardAction; intake_id: string }
  | { kind: 'intake_select_mode'; intake_id: string; mode: 'unlabeled' | 'labeled' }
  | { kind: 'intake_create_labels'; intake_id: string; names: string[] }
  | { kind: 'experiment_edit_confirm'; offer_id:string; revision:number }
  | { kind: 'experiment_cancel' | 'experiment_resume' | 'inference_cancel'; revision?:number }
  | { kind: 'study_cancel'; study_preview_id?:string }
  | { kind: 'experiment_confirm' | 'inference_confirm'; revision?: number; review_token?: string }
  | { kind: 'wavelength_adopt'; revision: number }
  | { kind: 'pairing_action'; action: 'approve' | 'edit' | 'train'; preview_id?: string }
  | { kind: 'experiment_explain' | 'study_from_archive'; experiment_id: string }
  | { kind: 'study_auto_start'; revision: number; folds: number }
  | { kind: 'study_switch_target'; evaluation_target: 'sample' | 'pixel'; study_preview_id?: string }
  | { kind: 'study_confirm'; study_preview_id: string }
  | { kind: 'study_adopt'; study_id: string; candidate_id?: number | null }
  | { kind: 'inference_probe'; action: 'probe' | 'adopt' | 'disable'; revision?: number; probe_id?: string }
  | { kind: 'inference_view_latest' }
  | { kind: 'inference_restart'; revision: number; token?: string | null }
  | ({ kind: 'inference_adjust' } & InlineAdjustment)
  | { kind: 'sample_evaluation_submit'; experiment_id: string; expected_revision: number; form_id: string;
      mode: 'IMAGE' | 'MAPPED' | 'MIXED'; minimum_valid: number;
      mapping: { source_ref: string; sample_id: string }[]; mapping_csv?: string | null }
  | { kind: 'split_action'; action: 'view' | 'confirm' | 'baseline'; split_id?: string }
  | { kind: 'center_action'; action: 'verify' | 'train'; preview_id: string; replay_id?: string }
  | { kind: 'csv_import_update'; source_ref: string; expected_sha256: string; target_col_ref?: string; target_kind?: 'classification' | 'regression';
      unlabeled_confirmed?: boolean; wavelength_unit?: 'nm'|'um';
      values_stage?: 'raw_dn'|'reflectance'|'absorbance'|'preprocessed'|'unknown';
      ordinary_without_complete_batches?: boolean; next_intent?: 'training'|'inference' }
  | { kind: 'csv_import_confirm'; operation_ref: string; review_token: string; next_intent?: 'training'|'inference' }
  | { kind: 'data_profile_advice'|'study_profile_preview'|'study_model_preview'; profile_id:string; revision:number }
  | { kind: 'data_profile_run'; source_kind: 'project_csv'; table_id?: string }
  | { kind: 'data_profile_run'; source_kind: 'workspace_annotations'|'active_draft'; table_id?: never }
  | { kind: 'csv_group_split'; table_id:string; revision:number; test_numbers:number[] }
  | { kind: 'csv_start_training'; table_id: string; test_table_id?: string; revision?: never; preset?:Preset }
  | { kind: 'csv_start_training'; table_id: string; test_table_id: string; revision: number; preset?:never }
  | { kind: 'inference_from_csv'; table_id: string; model_id?: string };

export const presetLabels={raw:'保留原谱',snv:'SNV 标准化',l2:'L2 归一化'};
export type Preset=keyof typeof presetLabels;
export type SendAction = (action: UiAction) => void | Promise<void>;

// Optimistic bubble only. The persisted history is labeled by the server.
export function actionLabel(action: UiAction): string {
  if((action.kind==='annotation_complete'||action.kind==='csv_start_training'&&action.revision===undefined)&&action.preset){
    return '用'+(action.kind==='annotation_complete'?'标注原图':'采样表')+'建方案，'+presetLabels[action.preset];
  }
  switch (action.kind) {
    case 'csv_group_split': return '确认留出 '+action.test_numbers.length+' 组测试，其余训练';
    case 'csv_start_training': return action.revision===undefined
      ? '新建训练方案 · '+action.table_id.slice(0,8) : '更换测试表 · '+action.test_table_id.slice(0,8);
    case 'band_validation_start': return '开始开发验证';
    case 'band_trial_select': return '基于波段方案 '+action.letter+' 调整';
    case 'band_trial_apply': return '应用波段方案 '+action.letter+' 到当前草稿';
    case 'annotation_catalog': return action.operation==='catalog'?'查看参考样本':'查看参考轮次';
    case 'annotation_regions': return action.purpose||action.object_id||action.batch?'预览登记参考区域':'预览所选区域的参考轮次';
    case 'annotation_round': return action.operation==='use'?'使用参考轮次':'重新预览参考轮次';
    case 'task_stop_confirm': return '确认停止后台任务';
    case 'task_reconcile_confirm': return '仅核对原执行记录';
    case 'annotation_task': return {progress:'查看当前任务',stop:'停止当前自动标注',errors:'查看失败原因',results:'查看本次自动标注结果',
      retry_failed:'重试失败项',resume:'继续未尝试图片',retry_empty:'重新处理未检出图片',verify_task:'重新核验本次自动标注结果'}[action.operation];
    case 'annotation_card': return (action.declare?'确认参考实物编号真实，待处理图片中没有参考实物的重复采集，':'') + {
      labels:'确认创建标签',permission:'确认参考用途',freeze:'确认生成参考轮次',reuse:'确认使用参考轮次',cancel:'取消当前方案',
      cancel_auto:'取消当前自动标注方案',start:'确认开始自动标注',verify:'确认重新核验',resegment:'确认重新分割',retry:'确认重试',
      scope:'修改标注范围',intake:'自动标注当前导入批次',chosen:'自动标注已选图片',project:'自动标注整个项目',
      screen:'自动筛选单波段阈值',sam:'使用 SAM 自动分割',bright:'亮目标',dark:'暗目标',auto:'自动判断明暗',trim:'剪边 '+action.radius+' 像素',
      single:'每张图只有一个主体',multiple:'一张图可能有多个物体',interior:'使用内部取样提纯',samples:'使用人工参考样本提纯',
      expected:'使用已确认的图片类别',defaults:'恢复默认设置',previous:'上一页',next:'下一页',use_all:'使用可用参考样本',
      replace:'更换参考样本',close:'关闭参考目录'}[action.operation];
    case 'workspace_repreview': return '重新预览工作台分组';
    case 'workspace_image_roles': return '更新训练、测试与仅推理图片';
    case 'inference_from_holdout': return '用模型的空间留出区域建推理方案';
    case 'inference_from_files': return '用所选文件建推理方案';
    case 'inference_from_reserve': return '用本模型的仅推理图片建方案';
    case 'workspace_split_apply': return '确认应用工作台预览';
    case 'workspace_split_discard': return '放弃工作台预览';
    case 'spatial_apply': return '应用空间划分';
    case 'spatial_move': return '调整空间分界线';
    case 'apply_explicit_bands': {
      const n = action.wavelengths_nm.length;
      if (action.source_label === 'frozen_bands') return `用冻结入选波段（${n} 个）更新训练方案`;
      if (action.source_label === 'key_bands') return `用前 ${n} 个关键波段更新训练方案`;
      if (action.source_label === 'diff_bands') return `用前 ${n} 个差异波段更新训练方案`;
      return `用 ${n} 个固定波段更新训练方案`;
    }
    case 'intake_create_labels': return labelListText(action.names);
    case 'intake_select_mode': return action.mode === 'unlabeled' ? '按未标注直接导入' : '按已有标注导入';
    case 'study_adopt': return action.candidate_id == null ? '采用最高分候选并审阅训练方案' : '采用候选 ' + action.candidate_id;
    case 'study_switch_target': return action.evaluation_target === 'sample' ? '改为实物评分' : '改为观测评分';
    case 'pairing_action': return {approve:'检查配对关系',edit:'调整目录用途',train:'用配对结果新建训练方案'}[action.action];
    case 'inference_probe': return {probe:'探查前景',adopt:'采用前景建议',disable:'关闭前景筛选'}[action.action];
    case 'split_action': return {view:'查看逐图明细',confirm:'确认保存划分',baseline:'用已保存划分新建基线训练方案'}[action.action];
    case 'center_action': return {verify:'核验中心取谱',train:'用本次取谱结果新建训练方案'}[action.action];
    default: return {
      intake_check_same_dir:'检查同目录标注',intake_use_paired:'使用已配对标注',intake_adjust_annotations:'调整标注路径',
      intake_view_issues:'查看导入异常',intake_enter_annotation:'进入人工标注',intake_start_training:'配置预处理与训练',
      intake_preview_chosen:'预览已选图片自动标注',intake_preview_auto:'预览本批自动标注',intake_preview_folders:'按文件夹创建标签',
      intake_cancel:'取消数据导入',intake_resume:'继续上次导入',intake_retry_failed:'重试登记失败项',experiment_confirm:'确认执行训练',wavelength_adopt:'采用波长建议',
      attach_annotations:'接入已有标注',annotation_complete:'标注完成，配置预处理与训练',
      experiment_explain:'解释实验结果',study_auto_start:'训练集内自动寻优',study_from_archive:'基于归档实验数据寻优',
      experiment_edit_confirm:'确认卡片中的方案操作',
      experiment_cancel:'关闭训练方案',experiment_resume:'回到训练方案编辑',study_cancel:'关闭寻优方案',inference_cancel:'关闭推理方案',
      study_confirm:'确认寻优',inference_confirm:'确认推理',inference_view_latest:'查看上次推理结果',inference_restart:'新建推理方案',
      inference_adjust:'应用推理参数微调',sample_evaluation_submit:'声明实物评价并生成报告',
      study_profile_preview:'预览 A 报告建议的对比方案',study_model_preview:'预览建模与寻优方案',
      data_profile_advice:'请 AI 解读 A 报告，给我建模建议',
      data_profile_run:'查看数据分布',csv_import_update:'更新 CSV 导入声明',csv_import_confirm:'确认导入 CSV',inference_from_csv:'用已归档模型预测此表',
    }[action.kind];
  }
}
