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
  let latestDraft = -1, latestStudyPreview = -1, latestIntake = -1;
  let experimentId: string | undefined, modelId: string | undefined, studyId: string | undefined;
  const running = new Set<string>();
  entries.forEach((entry, index) => {
    if (entry.event === 'done' && entry.data.data_intake) latestIntake = index;
    if (entry.event !== 'step' || entry.data.status !== 'ok') return;
    const { tool, result_summary: summary } = entry.data;
    if (tool === 'experiments.draft_presentation' || tool === 'experiments.inference_presentation') latestDraft = index;
    if (['experiments.run', 'experiments.inference_run', 'experiments.draft_cancelled',
      'experiments.inference_draft_cancelled'].includes(tool)) latestDraft = -1;
    if (tool === 'experiments.study_preview') latestStudyPreview = index;
    if (summary.study_preview_invalidated === true ||
      ['experiments.study', 'experiments.study_preview_cancelled', 'experiments.run'].includes(tool)) latestStudyPreview = -1;
    if (typeof summary.archived_experiment_id === 'string' && (summary.status === undefined || summary.status === 'succeeded')) {
      experimentId = summary.archived_experiment_id;
      modelId = typeof summary.model_id === 'string' ? summary.model_id : experimentId;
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
      experimentId = id;
      modelId = typeof summary.model_id === 'string' ? summary.model_id : id;
    }
    if (tool === 'experiments.study' && typeof taskId === 'string') studyId = taskId;
  });
  return { latestDraft, latestStudyPreview, latestIntake, experimentId, modelId, studyId, running: running.size > 0 };
}

export type GuideAction = { label: string; prompt: string; badge?: '即填即用' | '可追问参数' };
const action = (label: string, prompt = label): GuideAction => ({ label, prompt });
const operator = (label: string, prompt: string, asks = false): GuideAction =>
  ({ label, prompt, badge: asks ? '可追问参数' : '即填即用' });

export const operatorGroups = [
  { title: '波段与取谱', actions: [
    operator('裁剪波段范围', '波段范围改成 1210–1675 nm'),
    operator('采样步长', '采样步长改成 4'),
    operator('空间邻域', '空间邻域改成 3×3'),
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
const training = action('用当前已保存标注建立分类训练方案', '使用当前已标注数据新建训练方案');
const annotate = action('开始标注尚未标注的数据');
const multistudy = operatorGroups[4].actions[0];
const backToTraining = action('返回修改训练方案', '回到训练方案编辑');

function deriveStage(records: readonly GuideRecord[], catalogPhase: string | undefined,
  entries: readonly ChatEntry[], tasks: GuideTaskStatuses): Guide {
  const cards = guideCards(entries, tasks);
  const draft = entries[cards.latestDraft];
  const study = entries[cards.latestStudyPreview];
  const intake = entries[cards.latestIntake];
  if (draft?.event === 'step' && draft.data.tool === 'experiments.inference_presentation') {
    const inference = inferenceDraft(draft.data.result_summary);
    if (inference?.editable === true) {
      const inputs = action('补充推理数据目录', '推理数据目录为 ');
      const actions = inference.ready ? [action('确认推理'), inputs] : [inputs];
      if (inference.envi) actions.push(action('重新探查前景', '探查前景'));
      return guide('inference_draft', 4, firstLine(inference.todo), ...actions, backToTraining, action('取消推理'));
    }
  }
  if (study?.event === 'step') {
    const { study_confirm, study_overview } = study.data.result_summary;
    const actions = typeof study_confirm === 'string' && study_confirm ? [action(study_confirm)] : [];
    return guide('study_preview', 3, firstLine(study_overview) || '请审阅当前寻优方案。', ...actions,
      action('调整折数与潜变量', '调整寻优，折数 3，潜变量 2–8'), multistudy, backToTraining, action('取消寻优'));
  }
  if (draft?.event === 'step' && draft.data.tool === 'experiments.draft_presentation') {
    const { draft_ready, draft_todo, draft_revision, wavelength_label, study_folds } = draft.data.result_summary;
    const todo = firstLine(draft_todo);
    const folds = typeof study_folds === 'number' ? study_folds : 3;
    const tune = action('在训练集内发起 ' + folds + ' 折交叉验证寻优', '在训练集内发起 ' + folds + ' 折交叉验证寻优');
    if (draft_ready === true) return guide('training_draft_ready', 2, todo || '方案已就绪，请审阅后确认。',
      action('确认执行训练', '确认训练'), tune);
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
  if (cards.experimentId) return guide('archived_result', 4, '归档实验 ' + cards.experimentId.slice(0, 8) + ' 可供分析。',
    action('解读关键波段与模型权重', '解读刚才实验的关键波段重要性和模型权重'),
    action('调整方案并重新训练', backToTraining.prompt),
    action('打开实物级评价表单', '打开上次实验的实物级评价表单'),
    action('解释测试集混淆情况', '解释刚才实验的测试集混淆情况'),
    action('基于归档实验数据寻优', '基于此数据寻优 ' + cards.experimentId),
    action('使用已归档模型推理', '使用模型 ' + cards.modelId + ' 进行推理，数据目录为 '));
  if (cards.studyId) return guide('archived_result', 4, '寻优结果已保存。可核对候选后配置正式训练。',
    action('查询寻优结果'), action('采用最高分方案新建正式训练'));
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
    return guide('ready_for_training', cards.running ? 3 : 2, cards.running ? '请在任务卡查看寻优或训练进度。' : '本项目已有保存的标注。',
      ...(cards.running ? [action('查询实验结果')] : [training,
        action('按名称挑选训练数据', '列出已导入数据，我按名称挑一部分建立分类训练方案'),
        ...(records.some(record => record.workflow_status === 'need_annotation') ? [annotate] : [])]));
  }
  if (cards.running) return guide('ready_for_training', 3, '请在任务卡核对寻优或训练状态。', action('查询实验结果'));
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
export function workflowGuide({ projectId, records, catalogPhase, state }: {
  projectId?: string | null;
  records: readonly GuideRecord[];
  catalogPhase?: string;
  state: { entries: readonly ChatEntry[]; pending: unknown };
}, tasks: GuideTaskStatuses = {}) {
  const stage = projectId ? deriveStage(records, catalogPhase, state.entries, tasks)
    : guide('no_project', -1, '请先在左侧新建项目。');
  const steps = progressLabels.map((label, index) => ({
    label, status: index < stage.progress ? 'done' : index === stage.progress ? 'current' : 'upcoming',
  }));
  if (projectId && state.pending) return {
    ...guide('pending_approval', stage.progress, '请先在对话区批准或拒绝确认卡。'), steps,
  };
  return { ...stage, steps };
}

export type GuideFill = { prompt: string; previous?: string };
export function guideFill(current: string, prompt: string, last: GuideFill | null): GuideFill {
  const previous = current === last?.prompt ? last.previous : current.trim() ? current : undefined;
  return { prompt, previous };
}

export function guideUndo(current: string, last: GuideFill | null): string | undefined {
  return current === last?.prompt ? last.previous : undefined;
}

// The CSV workflow uses current trusted projections, never old chat cards or
// image workflow_status as evidence that a CSV training input is ready.
export function currentWorkflowGuide(facts:{mode:'chat'|'extraction'|'csv'|'modeling';savedInput:boolean;csvInput:boolean;taskStatus?:string;ready?:boolean}){
  const progress=facts.mode==='modeling'?(facts.taskStatus==='succeeded'?3:facts.taskStatus||facts.ready?2:facts.csvInput?1:0):facts.mode==='csv'?(facts.taskStatus==='succeeded'?3:2):facts.mode==='extraction'?(facts.taskStatus==='succeeded'?3:facts.savedInput?2:1):0;
  const labels=facts.mode==='modeling'?['选择 CSV','核验输入与目标','配置、冻结划分与训练','评价与逐行结果','新数据预测（未适配）']:facts.mode==='csv'?['导入／选择 CSV','核验 CSV','有序预处理','新 CSV','基础分类／回归建模','结果（预测未适配）']:['导入','保存标注 JSON','光谱提取','CSV','可选预处理 → 新 CSV','基础分类／回归建模','结果（预测未适配）'];
  const note=facts.taskStatus?`原任务状态：${facts.taskStatus}。请查询或核对原任务，不自动重新计算。`:
    facts.mode==='modeling'?(facts.csvInput?'使用指定 CSV 当前特征建模。先补参并审阅服务端冻结划分，再明确训练；无需先执行预处理或影像 B01。':'请选择本项目已登记的规范 CSV；提取、预处理和合规外部 CSV 共用此入口。'):
    facts.mode==='csv'?(facts.csvInput?'当前为指定 CSV 的无拟合预处理；原数据不覆盖。':'请选择本项目已登记的规范 CSV。外部 CSV 可直接从表格阶段接入，无需影像 B01。'):
    facts.mode==='extraction'?(facts.savedInput?'从当前选定源影像和固定的已保存标注提取光谱，保存为 CSV。':'请选择源影像与已保存标注；没有保存标注时请先在标注工作台保存。'):
    '普通对话与历史实验兼容入口。新流程可选择光谱提取、CSV 无拟合预处理或基础分类／回归建模；新数据预测尚未适配。';
  return {note:note+(facts.ready?' 参数完整仍需核对并明确执行。':''),steps:labels.map((label,index)=>({label,status:index===progress?'current':index<progress?'done':'upcoming'}))};
}
