import type { AnnotationBrief, WorkflowActions, WorkflowState } from './api';
import {liveTask,objectFor,showInteraction} from './workflow-actions.ts';
import type { CatalogRecord } from '../datasets/types';
import type { InferenceDraft } from './InferenceDraftCard';
import type { ChatEntry, Scalars } from './sse';

export function inferenceDraft(summary: Scalars): InferenceDraft | undefined {
  if (typeof summary.inference_card_json !== 'string') return;
  try {
    const value = JSON.parse(summary.inference_card_json) as InferenceDraft | null;
    if (value && typeof value.revision === 'number' && typeof value.todo === 'string'
      && Array.isArray(value.groups) && Array.isArray(value.changes)) return value;
  } catch { /* Older or unreadable cards retain the plain text reply. */ }
}

type TaskStatus = { status: string; experimentId?: string };
export type GuideTaskStatuses = Record<string, TaskStatus>;
export type GuideTaskUpdate = (sessionId: string, taskId: string, status: string, experimentId?: string | null) => void;

export function guideCards(entries: readonly ChatEntry[], tasks: GuideTaskStatuses = {}) {
  let latestTrainingDraft = -1, latestInferenceDraft = -1, latestStudyPreview = -1, latestIntake = -1;
  let experimentId: string | undefined, modelId: string | undefined, studyId: string | undefined;
  const running = new Set<string>();
  const runningInference = new Set<string>();
  entries.forEach((entry, index) => {
    if (entry.event === 'done' && entry.data.data_intake) latestIntake = index;
    if (entry.event !== 'step' || entry.data.status !== 'ok') return;
    const { tool, result_summary: summary } = entry.data;
    const studySubmitted = tool === 'experiments.study' && summary.study_query !== true;
    if (tool === 'experiments.draft_presentation') {
      latestTrainingDraft = index;
      if (summary.study_preview_retained !== true) latestStudyPreview = -1;
    }
    if (tool === 'experiments.inference_presentation') latestInferenceDraft = index;
    if ((tool === 'experiments.inference_run' && !summary.recovered) || tool === 'experiments.inference_draft_cancelled') latestInferenceDraft = -1;
    if (tool === 'experiments.run' || tool === 'experiments.draft_cancelled' ||
        tool === 'experiments.study_preview' || studySubmitted) latestTrainingDraft = -1;
    if (tool === 'experiments.study_preview') latestStudyPreview = index;
    if (summary.study_preview_invalidated === true || studySubmitted ||
      ['experiments.study_preview_cancelled', 'experiments.draft_cancelled', 'experiments.run'].includes(tool)) latestStudyPreview = -1;
    if (typeof summary.archived_experiment_id === 'string' && (summary.status === undefined || summary.status === 'succeeded')) {
      studyId = undefined;
      experimentId = summary.archived_experiment_id;
      modelId = typeof summary.model_id === 'string' ? summary.model_id : experimentId;
    }
    if ((tool === 'experiments.inference_run' || tool === 'experiments.inference_status') && typeof summary.inference_run_id === 'string') {
      const id = summary.inference_run_id;
      const status = tasks[id]?.status ?? summary.status;
      if (status === 'queued' || status === 'running' || status === undefined) runningInference.add(id);
      else runningInference.delete(id);
    }
    if (tool !== 'experiments.run' && tool !== 'experiments.study') return;
    const taskId = tool === 'experiments.run' ? summary.experiment_task_id : summary.study_id;
    const observed = typeof taskId === 'string' ? tasks[taskId] : undefined;
    const status = observed?.status ?? summary.status;
    if (typeof taskId === 'string') {
      if (status === 'queued' || status === 'running' || status === undefined) running.add(taskId);
      else running.delete(taskId);
    }
    if (status !== 'succeeded') return;
    const id = observed?.experimentId ?? summary.experiment_id;
    if (typeof id === 'string') {
      studyId = undefined;
      experimentId = id;
      modelId = typeof summary.model_id === 'string' ? summary.model_id : id;
    }
    if (tool === 'experiments.study' && typeof taskId === 'string') studyId = taskId;
  });
  const latestDraft = Math.max(latestTrainingDraft, latestInferenceDraft);
  return { latestDraft, latestTrainingDraft, latestInferenceDraft, latestStudyPreview, latestIntake, experimentId, modelId, studyId,
    running: running.size > 0, runningInference: runningInference.size > 0 };
}

export type GuideAction = { label: string; prompt: string; badge?: '即填即用' | '可追问参数' };
const action = (label: string, prompt = label): GuideAction => ({ label, prompt });
const operator = (label: string, prompt: string, asks = false): GuideAction =>
  ({ label, prompt, badge: asks ? '可追问参数' : '即填即用' });

export const operatorGroups = [
  { title: '波段与取谱', actions: [
    operator('波段聚合', '添加波段聚合，按宽度 20 nm 取均值'),
    operator('裁剪波段范围', '波段范围改成 1210–1675 nm'),
    operator('重采样为等距波长', '按原数据最小到最大波长重采样，步长 2 nm'),
    operator('单像元', '保持现有划分，训练与测试恢复单像元取谱，步长 1'),
    operator('空间邻域', '空间邻域改成 3×3'),
    operator('区域均值', '保持现有划分，训练与测试改用区域均值，每个标注区域一条光谱'),
    operator('区域中位数', '保持现有划分，训练与测试改用区域中位数，每个标注区域一条光谱'),
    operator('腐蚀后均值', '保持现有划分，训练与测试按区域腐蚀 1 像元后取均值，每个标注区域一条光谱'),
    operator('划分测试集', '把第 4、8、12 张拿来测试，其余用于训练'),
    operator('测试用途', '测试用途设为独立测试'),
  ] },
  { title: '预处理算子', actions: [
    operator('吸光度变换', '在预处理中添加吸光度变换'),
    operator('连续统去除', '在预处理中添加连续统去除'),
    operator('SNV', '在预处理中添加 SNV'),
    operator('MSC', '在预处理中添加 MSC'),
    operator('L2 归一化', '在预处理中添加 L2 归一化'),
    operator('SG 平滑/导数', '在预处理中添加 SG 一阶导数', true),
    operator('训练集均值中心化', '在预处理中添加训练集均值中心化'),
    operator('训练集标准化', '在预处理中添加训练集标准化'),
    operator('清空预处理', '不使用附加预处理步骤'),
  ] },
  { title: '波段选择与降维', actions: [
    operator('VIP 特征波段选择', '在预处理中添加 VIP 特征波段选择', true),
    operator('SPA 特征波段选择', '在预处理中添加 SPA 特征波段选择', true),
    operator('PCA 降维', '在预处理中添加 PCA 降维', true),
  ] },
  { title: '分类模型', actions: [
    operator('PLS-DA', '模型改用 PLS-DA', true),
    operator('SVM', '模型改用 SVM', true),
    operator('1D-CNN（深度学习）', '模型改用 1D-CNN', true),
    operator('随机森林', '模型改用随机森林', true),
  ] },
  { title: '寻优与分析', actions: [
    operator('多模型 Study 寻优', '做多模型 Study 寻优：比较 PLS-DA、线性 SVM 和随机森林，预处理对比原谱、吸光度和 SNV，3 折交叉验证'),
    operator('附加指标', '额外输出 kappa 和 balanced_accuracy 指标'),
    operator('历史实验列表', '列出历史实验列表'),
  ] },
];

type GuideStage = 'no_project' | 'pending_approval' | 'inference_draft' | 'study_preview' |
  'training_draft_incomplete' | 'training_draft_ready' | 'archived_result' | 'intake_active' |
  'awaiting_annotation' | 'ready_for_training' | 'empty_project';

type Guide = { stage: GuideStage; progress: number; note: string; actions: GuideAction[] };
type GuideRecord = Pick<CatalogRecord, 'id' | 'workflow_status'>;
const guide = (stage: GuideStage, progress: number, note: string, ...actions: GuideAction[]): Guide =>
  ({ stage, progress, note, actions });
const firstLine = (value: unknown) => typeof value === 'string' ? value.trim().split(/\r?\n/, 1)[0] : '';
const listData = action('查看已导入的数据');
export const samplingLabel='采样提取为轻数据（CSV / NPZ）';
const training = action('用当前已保存标注建立分类训练方案', '使用当前已标注数据新建训练方案');
const annotate = action('预览自动标注', '开始自动标注');
const manual = action('进入人工标注');
export function isManualIntakeReply(reply:ChatEntry|undefined, intakeId?:string) {
  return !!intakeId && reply?.event==='done' && reply.data.data_intake?.id===intakeId &&
    reply.data.task_result==='needs_input' && !!reply.data.annotation_target_cube_ids?.length;
}
export function annotationPreview(facts?:AnnotationBrief|null) {
  if (facts?.expired || !facts?.selected && facts?.browsed!=null)
    return action('预览整个导入批次', '自动标注当前导入批次');
  return facts?.selected ? action(`预览已选 ${facts.selected} 张`, '处理刚才选择的数据') : annotate;
}

function annotationGuide(facts:AnnotationBrief):Guide {
  if (facts.card) {
    const note = facts.card==='automatic' ? '请在对话里核对自动标注方案，确认后才会启动。'
      : facts.card==='mapping' ? '请先核对映射。确认后可预览自动标注。'
      : '请在对话中核对当前标签或参考设置。';
    return guide('awaiting_annotation',1,note);
  }
  if (facts.task && ['queued','running','canceling'].includes(facts.task.status))
    return guide('awaiting_annotation',1,'请在自动标注任务卡查看实时进度。',action('查看任务进度'));
  const scope = facts.expired || !facts.selected && facts.browsed!=null
    ? '请重新指定范围，或明确选择整个导入批次。'
    : facts.selected ? `已选 ${facts.selected} 张，预览时会核实可处理范围。`
    : `本批 ${facts.remaining} 张尚未保存标注。`;
  const hint = facts.round_selected ? '已选择参考轮次，预览时会检查适用性。'
    : facts.mapping_record ? '已有映射记录，预览时会核对预期类别。'
    : facts.label_count ? '已有 '+facts.label_count+' 个前景标签。自动标注前，请核对每张图对应的类别。'
    : '先创建标签。若文件夹名就是类别，可在“更多操作”中批量创建。';
  return guide('awaiting_annotation',1,scope+hint,annotationPreview(facts),manual,
    ...(facts.task?[action('查看本次自动标注结果')]:[]),listData,...(facts.saved?[training]:[]));
}
export const regressionStudy=operator('回归 Study 寻优','在训练集内比较 PLSR、SVR 与随机森林回归，按 CV RMSE 排名');
export const regressionGroups = [...operatorGroups.slice(0,3),{title:'回归模型',actions:[
  operator('PLSR','模型改用 PLSR',true), operator('SVR','模型改用 SVR',true),
  operator('随机森林回归','模型改用随机森林回归',true),regressionStudy,
]}];

const multistudy = operatorGroups[4].actions[0];
const backToTraining = action('返回修改预处理与训练方案', '回到训练方案编辑');

function deriveLegacyStage(records: readonly GuideRecord[], catalogPhase: string | undefined,
  entries: readonly ChatEntry[], tasks: GuideTaskStatuses, reviewed=false): Guide {
  const cards = guideCards(entries, tasks);
  const draft = entries[cards.latestDraft];
  const study = entries[cards.latestStudyPreview];
  const intake = entries[cards.latestIntake];
  if (cards.runningInference) return guide('inference_draft', 4, '请在推理任务卡查看进度和结果。');
  if (cards.running) return guide('ready_for_training', 3, '请在任务卡查看寻优或训练进度。');
  if (draft?.event === 'step' && draft.data.tool === 'experiments.inference_presentation') {
    const inference = inferenceDraft(draft.data.result_summary);
    if (inference?.editable === true) {
      const inputs = action('补充推理数据目录', '推理数据目录为 ');
      const actions = [inputs];
      if (inference.envi) actions.push(action('重新探查前景', '探查前景'));
      return guide('inference_draft', 4, firstLine(inference.todo), ...actions, backToTraining, action('取消推理'));
    }
  }
  if (study?.event === 'step') {
    const { study_overview } = study.data.result_summary;
    return guide('study_preview', 3, firstLine(study_overview) || '请审阅当前寻优方案。',
      action('调整折数与潜变量', '调整寻优，折数 3，潜变量 2–8'), multistudy, backToTraining, action('取消寻优'));
  }
  if (draft?.event === 'step' && draft.data.tool === 'experiments.draft_presentation') {
    const { draft_ready, draft_todo, draft_revision, wavelength_label, study_folds } = draft.data.result_summary;
    if (draft.data.result_summary.draft_active===false)
      return guide('archived_result', 4, firstLine(draft_todo) || '训练方案已停用。', backToTraining);
    const todo = firstLine(draft_todo);
    const folds = typeof study_folds === 'number' ? study_folds : 3;
    const tune = action('在训练集内发起 ' + folds + ' 折交叉验证寻优', '在训练集内发起 ' + folds + ' 折交叉验证寻优');
    if (draft.data.result_summary.csv_selection === true && draft.data.result_summary.needs_test === true) {
      return guide('training_draft_incomplete', 2, todo || '项目 CSV 已接入，正式训练前请划分测试集。',
        action('按 20% 划分测试集', '将当前项目 CSV 按 20% 划分测试集'),
        ...(draft.data.result_summary.csv_grouped === true
          ? [action('按分组编号划分测试集', '其余分组用于训练。用于测试的分组编号：')] : []),
        action('发起 Study 寻优', '用当前项目 CSV 的训练数据发起 Study 寻优'));
    }
    if (draft_ready === true) return reviewed
      ? guide('training_draft_ready', 2, todo || '请在原卡核对方案。', action('查看训练方案'), tune)
      : guide('training_draft_incomplete', 2, '请重新审阅当前训练方案。', backToTraining);
    const suggestions: GuideAction[] = [];
    const wavelengthProposal = typeof wavelength_label === 'string' && typeof draft_revision === 'number';
    if (wavelengthProposal || /波长|网格|nm/.test(todo)) {
      suggestions.push(action('对齐波长', wavelengthProposal
        ? '采用波长建议 ' + draft_revision : '请帮我对齐训练和测试数据的波长'));
    }
    if (/测试|划分/.test(todo)) suggestions.push(action('指定测试集', '我想指定测试集，测试数据为 '));
    if (typeof study_folds === 'number') suggestions.push(tune);
    if (!suggestions.length) suggestions.push(action('补齐训练方案', '请告诉我当前训练方案还需要补充哪些信息'));
    return guide('training_draft_incomplete', 2, todo || '请核对训练方案缺项。', ...suggestions);
  }
  if (cards.studyId) return guide('archived_result', 4, '寻优结果已保存。可核对候选后配置正式训练。',
    action('查询寻优结果'), action('采用最高分方案新建正式训练'), backToTraining);
  if (cards.experimentId) return guide('archived_result', 4, '归档实验 ' + cards.experimentId.slice(0, 8) + ' 可供分析。',
    action('解读关键波段与模型权重', '解读刚才实验的关键波段重要性和模型权重'),
    backToTraining,
    action('打开实物级评价表单', '打开上次实验的实物级评价表单'),
    action('解释测试集混淆情况', '解释刚才实验的测试集混淆情况'),
    action('基于归档实验数据寻优', '基于此数据寻优 ' + cards.experimentId),
    action('使用已归档模型推理', '使用模型 ' + cards.modelId + ' 进行推理，数据目录为 '));
  const receipt = intake?.event === 'done' ? intake.data.data_intake : undefined;
  if (receipt && ['choose_mode', 'need_images', 'need_annotations', 'review', 'labels'].includes(receipt.stage)) {
    const notes = {choose_mode:'请在对话卡中选择导入方式。', need_images:'请补充原图位置。',
      need_annotations:'请补充标注文件或目录。', review:'请核对对话中的配对结果。', labels:'请在对话卡中核对或创建标签。'};
    const stage = receipt.stage as keyof typeof notes;
    return guide('intake_active', 0, notes[stage],
      ...(stage === 'need_images' ? [action('补充原图目录', '原图目录为 ')]
        : stage === 'need_annotations' ? [action('补充标注目录', '标注目录为 ')] : []));
  }
  const savedLabels = records.some(record => record.workflow_status === 'need_preprocess' || record.workflow_status === 'ready');
  if ((receipt?.ready_count ?? 0) > 0 || catalogPhase === 'ready' && savedLabels) {
    return guide('ready_for_training', 2, '本项目已有保存的标注。', training,
      action('按名称挑选训练数据', '列出已导入数据，我按名称挑一部分建立分类训练方案'),
      ...(records.some(record => record.workflow_status === 'need_annotation') ? [annotate] : []));
  }
  if (receipt?.stage === 'imported' && receipt.imported_count > 0 && receipt.ready_count === 0) {
    return guide('awaiting_annotation', 1, '本次导入的数据尚未保存标注。', listData, annotate);
  }
  if (catalogPhase === 'ready' && !records.length) return guide('empty_project', 0, '项目目录中暂无已导入的数据。',
    listData, action('导入数据目录', '导入数据目录 '));
  if (catalogPhase === 'ready' && records.every(record => record.workflow_status === 'need_annotation')) {
    return guide('awaiting_annotation', 1, '已核对的数据尚未保存标注。', listData, annotate);
  }
  return guide('awaiting_annotation', 0, '标注状态待核对。可查看数据或新建训练方案。', listData, training);
}

const progressLabels = ['导入', '标注', '配方案', '寻优/训练', '解读/推理'];
function snapshotGuide(snapshot: WorkflowState, records: readonly GuideRecord[], phase: string | undefined,
  entries: readonly ChatEntry[]): Guide {
  const {stage, training_draft:train, study, inference, data_intake:intake, latest_experiment_id:id} = snapshot;
  switch (stage) {
    case 'sampling_review':
      return guide('intake_active',2,'请在采样卡中核对来源与普通表声明，确认后才会开始采样。');
    case 'sampling_running':
      return guide('intake_active',2,'正在从标注区域采样，完成后可下载或直接建模。');
    case 'training_running':
    case 'study_running':
      return guide('ready_for_training', 3, stage === 'study_running' ? '正在寻优，请在任务卡查看进度。' : '正在训练，请在任务卡查看进度。');
    case 'inference_running':
      return guide('inference_draft', 4, inference?.cancel_requested ? '已请求取消推理，请等待任务卡确认停止。' : '正在推理，请在任务卡查看进度。');
    case 'study_preview':
      return guide('study_preview', 3, '请审阅当前寻优方案。' + (study?.candidate_count ? '共 ' + study.candidate_count + ' 个候选。' : ''),
        action('调整折数与潜变量', '调整寻优，折数 3，潜变量 2–8'), train?.task_type==='regression'?regressionStudy:multistudy, backToTraining, action('取消寻优'));
    case 'study_completed':
      return guide('archived_result', 4, '原训练方案已停用。可恢复原方案或在寻优结果中采用有效候选，核对后再单独确认训练。',
        action('查询寻优结果'), action('恢复原训练方案'));
    case 'experiment_archived':
      return guide('archived_result', 4, '归档实验 ' + id?.slice(0, 8) + ' 可供分析。',
        action('解读关键波段与模型权重', '解读刚才实验的关键波段重要性和模型权重'), backToTraining,
        action('打开实物级评价表单', '打开上次实验的实物级评价表单'),
        action('解释测试集混淆情况', '解释刚才实验的测试集混淆情况'),
        action('基于归档实验数据寻优', '基于此数据寻优 ' + id),
        action('使用已归档模型推理', '使用模型 ' + id + ' 进行推理，数据目录为 '));
    case 'inference_completed':
      return guide('archived_result', 4, '推理已完成，可查看结果或继续调整训练方案。',
        action('查看推理结果'), backToTraining);
    case 'inference_draft_ready':
    case 'inference_draft_incomplete': {
      const inputs = action('补充推理数据目录', '推理数据目录为 ');
      const ready = stage === 'inference_draft_ready';
      return guide('inference_draft', 4, ready ? '请审阅推理方案，确认后开始推理。' : '请补充推理输入或筛选参数。',
        inputs,
        ...(inference?.envi ? [action('重新探查前景', '探查前景')] : []), backToTraining, action('取消推理'));
    }
    case 'training_draft_ready':
    case 'training_draft_incomplete': {
      if (train?.active && (train.awaiting_edit || train.experiment_id) && train.run_status==='idle') {
        const actions = train.experiment_id
          ? [action('查看原实验结果', '查看实验 '+train.experiment_id+' 的结果'), action('查看训练方案')]
          : [action('查看训练方案')];
        return guide(stage, 2, '原实验已完成，恢复后尚未修改。可查看原结果，或修改方案后再确认训练。', ...actions);
      }
      // Keep revision-specific wavelength and fold suggestions when their card is still visible.
      const entry = entries[guideCards(entries).latestTrainingDraft];
      if (entry?.event === 'step' && entry.data.tool === 'experiments.draft_presentation' &&
          train?.active && train.run_status==='idle' && entry.data.result_summary.draft_active!==false &&
          entry.data.result_summary.draft_revision === train.revision && entry.data.result_summary.draft_ready === train.ready &&
          (!train.ready || (!!train.review_token && entry.data.result_summary.draft_review_token===train.review_token)))
        return deriveLegacyStage(records, phase, [entry], {}, train.ready);
      if (stage === 'training_draft_ready')
        return guide(stage, 2, '请重新打开当前训练方案，核对后再确认。', backToTraining);
      if (train?.needs_test && train.input_kind === 'csv')
        return guide(stage, 2, '项目 CSV 已接入，请先划分测试集。', action('按 20% 划分测试集', '将当前项目 CSV 按 20% 划分测试集'));
      return guide(stage, 2, train?.needs_test ? '请指定测试集。' : '请核对训练方案缺项。',
        action('补齐训练方案', '请告诉我当前训练方案还需要补充哪些信息'));
    }
    case 'csv_review':
      return guide('intake_active', 0, snapshot.csv_import?.ready ? '请在 CSV 审阅卡核对后确认导入。' : '请补充 CSV 导入卡中的待确认项。');
    case 'csv_imported':
      return guide('ready_for_training', 2, 'CSV 已导入，请在项目光谱表中选择数据用于训练或推理。');
    case 'data_intake':
      if (intake?.stage === 'imported')
        return intake.ready_count > 0 ? guide('ready_for_training', 2, '本批已有保存的标注。', training, listData)
          : guide('awaiting_annotation', 1, '本次导入的数据尚未保存标注。', listData, annotate);
      if (intake?.stage === 'need_images') return guide('intake_active', 0, '请补充原图位置。', action('补充原图目录','原图目录为 '));
      if (intake?.stage === 'need_annotations') return guide('intake_active', 0, '请补充标注位置。', action('补充标注目录','标注目录为 '));
      return guide('intake_active', 0, intake?.missing_labels.length ? '请在接入卡核对缺少的项目标签。' : '请在对话卡中核对接入方式、配对或标签。');
    case 'empty':
      return deriveLegacyStage(records, phase, [], {});
  }
}

export function workflowGuide({ projectId, records, catalogPhase, state, active }: {
  active?: {workflow_state?:WorkflowState;workflow_actions?:WorkflowActions|null;annotation_brief?:AnnotationBrief|null} | null;
  projectId?: string | null;
  records: readonly GuideRecord[];
  catalogPhase?: string;
  state: { entries: readonly ChatEntry[]; pending: unknown };
}, tasks: GuideTaskStatuses = {}) {
  const snapshot = active?.workflow_state;
  const facts = active?.annotation_brief;
  const stage = projectId ? facts?.stage==='imported' && (facts.remaining || facts.card) &&
    (!snapshot || snapshot.stage==='data_intake') ? annotationGuide(facts)
    : snapshot ? snapshotGuide(snapshot, records, catalogPhase, state.entries)
    : deriveLegacyStage(records, catalogPhase, state.entries, tasks)
    : guide('no_project', -1, '请先在左侧新建项目。');
  const current = state.entries[guideCards(state.entries, tasks).latestTrainingDraft];
  const draft = current?.event === 'step' && current.data.tool === 'experiments.draft_presentation'
    ? current.data.result_summary : undefined;
  const source = snapshot?.training_draft?.input_kind;
  const projectCsv = snapshot ? source === 'csv' || snapshot.stage === 'csv_imported' : draft?.csv_selection === true;
  const table = projectCsv || (snapshot ? source === 'npz' : draft?.input_kind === 'npz');
  const steps = progressLabels.map((label, index) => ({
    ...(index===1&&table?{label:'标注／选表'}:{label}),
    status: index < stage.progress || index===1&&table ? 'done' : index === stage.progress ? 'current' : 'upcoming',
  }));
  const view=active?.workflow_actions;
  if (projectId && view && snapshot) {
    const current=view.objects.filter(row=>row.kind==='draft'||row.kind==='approval'||row.kind==='step'||
      liveTask(row)||row.status==='needs_reconciliation');
    const rows=current.filter(row=>row.kind!=='draft'||!['closed','cancelled','imported'].includes(row.status??'')
      ||showInteraction(row,'resume'));
    const note=view.selection?.phase==='choose' ? view.selection.note+' '+view.choices.map(item=>item.label).join('、')
      : rows.length>1 ? '可分别处理下列方案和任务，也可继续提问。' : rows[0]?.note;
    const suggestions:GuideAction[]=[];
    if (showInteraction(objectFor(view,'training','draft',snapshot.training_draft?.revision),'edit')) {
      suggestions.push(action('查看训练方案'));
      if(stage.stage==='training_draft_incomplete')
        suggestions.push(...stage.actions.filter(item=>item!==backToTraining&&item.label!=='查看训练方案'));
    }
    if (showInteraction(objectFor(view,'inference','draft',snapshot.inference?.revision),'edit'))
      suggestions.push(action('查看推理方案'));
    if (showInteraction(objectFor(view,'study','draft',snapshot.training_draft?.revision),'edit'))
      suggestions.push(action('调整寻优参数','调整寻优方案，'));
    if (view.objects.some(row=>row.domain==='study'&&showInteraction(row,'result')))
      suggestions.push(action('查询寻优结果'));
    if (view.objects.some(row=>row.domain==='inference'&&showInteraction(row,'result')))
      suggestions.push(action('查看推理结果'));
    if (!rows.length) {
      if (stage.stage==='archived_result' && snapshot.stage==='experiment_archived')
        suggestions.push(...stage.actions.filter(item=>item!==backToTraining));
      else if (stage.stage==='awaiting_annotation'||stage.stage==='empty_project'||stage.stage==='ready_for_training'||stage.stage==='intake_active')
        suggestions.push(...stage.actions.filter(item=>item!==training||showInteraction(objectFor(view,'training','entry',undefined,'workspace'),'prepare')));
    }
    return {...stage,note:note??stage.note,actions:suggestions,steps,table,projectCsv};
  }
  if (projectId && state.pending) return {
    ...guide('pending_approval', stage.progress, '请先在对话区批准或拒绝确认卡。'), steps, table, projectCsv,
  };
  return { ...stage, steps, table, projectCsv };
}

export type GuideFill = { prompt: string; previous?: string };
export function guideFill(current: string, prompt: string, last: GuideFill | null): GuideFill {
  const previous = current === last?.prompt ? last.previous : current.trim() ? current : undefined;
  return { prompt, previous };
}

export function guideUndo(current: string, last: GuideFill | null): string | undefined {
  return current === last?.prompt ? last.previous : undefined;
}
