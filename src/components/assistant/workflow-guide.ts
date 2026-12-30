import type { AnnotationBrief, WorkflowActions, WorkflowState } from './api';
import {analysisGuide,reportPreview} from './analysis-guide.ts';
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

/** Restore only the user's own message to the editor. Never replay an operation or copy a model proposal. */
export function unsavedWorkspacePrompt(entries: readonly ChatEntry[], workflow?: WorkflowState | null) {
  if (!workflow || workflow.training_draft || workflow.active_confirmation || workflow.stage.endsWith('_running')) return;
  const reply = entries.at(-1);
  const text = reply?.event === 'done' ? reply.data.content : reply?.event === 'clarify' ? reply.data.question : '';
  if (!/尚未建立训练草稿|上一轮只有文字方案|本轮没有对应的操作回执/.test(text)) return;
  let checked = false, skippedContinuation = false;
  for (let i = entries.length - 2; i >= 0; i--) {
    const row = entries[i];
    if (row.event === 'user') {
      if (!skippedContinuation && /^继续[。！!、\s]*$/.test(row.data.content.trim())) {
        skippedContinuation = true;
        continue;
      }
      if (checked && /训练(?:草稿|方案)/.test(row.data.content)) return row.data.content;
      return;
    }
    if (row.event === 'step') {
      if (row.data.status !== 'ok' || !['workspace.current', 'datasets.list', 'experiments.draft_get',
        'experiments.session_summary', 'tools.enable_kit'].includes(row.data.tool)) return;
      if (row.data.tool === 'workspace.current') checked = true;
    } else if (row.event !== 'done' && row.event !== 'clarify' && row.event !== 'progress') return;
  }
}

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

export type Destination='data'|'train'|'auto'|'manual'|'training'|'inference'|'study'|'result'|'prediction'|'task'|'models';
export type GuideAction = { destination?:Destination; label: string; prompt: string; badge?: '即填即用' | '可追问参数' };
const action = (label: string, prompt = label): GuideAction => ({ label, prompt });
const link=(destination:Destination,label:string,prompt=label):GuideAction=>({destination,label,prompt});
const operator = (label: string, prompt: string, asks = false): GuideAction =>
  ({ label, prompt, badge: asks ? '可追问参数' : '即填即用' });

export const foregroundGuide = [
  '需要活动、未提交的 ENVI 整图推理草稿和按中心像元评价的归档分类模型。CSV、NPZ、MAT 和回归不能做整图前景试算。使用开发图，抽样与比较会登记调参用途，独立测试图及关联组不可用。',
  '可问“推理前景能调什么”“分别给第 1、2 张估个阈值”。建议最多均匀抽 128 行。整图比较按排除后序号，最多 3 张、3 个候选加当前设置，逐图统计有效中心。',
  '原始探测通道按 nm 就近匹配，除以原图缩放因子后取中位数，中心亮度须严格大于有限阈值。左右最少列数和搜索列数可为 0，异常比例大于 0 且不超过 1，下界须低于上界。关闭前景仍检查质量、邻域与边界。',
  '可以说“第 2 张推理前景阈值 0.10 和 0.15 比一下”“B 换成 0.13”“看 B 比 A 多过滤的区域”“同一组换第 3 张”。仅试算，未改草稿或启动推理，保留率不能说明准确率。',
  '说“按第 2 张建议统一比较”可先固定一套参数。说“就用前景 B”会核对排除后整批输入，分列整图试算、仅核验兼容性和排除范围。已知失败不能采用，零保留须明确知情。未试算图的动态边缘和保留率未知。',
  '可以追问“第 3 张也试过吗”，改选或说“取消采用”。核对后可说“确认把这套前景参数写进当前推理草稿，先不执行”。可问“前景参数生效了吗”。正式执行还要另行查看推理方案并确认推理。',
];

export const spectralPreviewGuide = [
  '实验训练草稿 · 只取工作台训练区域或 CSV 冻结训练快照，保留原链和取谱规则。SG、SNV、L2 逐谱处理。中心化、标准化、MSC、PCA 只在同一训练子集上分别拟合。PCA 分量受列数、训练条数减一和中心化秩限制。',
  '可以说“训练草稿只用训练集对比第一步 SG 窗口 9 和 11，后面照旧”，再说“第二个改为 13，看第一步曲线”“标准化用了哪些数据”。最多三个方案、2048 条，抽样变化不能预测精度。',
  '项目 CSV 开发表 · 仅限已授权、历史可核验且没有封存关联或既有拟合的 V3 表。整表读取会记为开发用途。除 SG、SNV、L2 外可用吸光度（未缩放反射率）、连续统去除、裁剪和重采样（线性或样条，不外推）。已处理表需明确再次试算。',
  '可以说“咖啡开发表先裁到 700–850 纳米，再比较二阶多项式 SG 9 和 11”。SG 须等距，按当前 nm 间距求导，阶数 0–2 且不高于多项式阶，窗口取大于多项式阶的奇数。SNV 的 ddof 可为 0 或 1，零方差停止。',
  '仅试算，不改表或草稿，不训练。含留出行的混合表请指定实验草稿训练侧。原生 CSV 建模冻结计划须整表核验，不能当作训练快照。历史 NPZ 不走表格试算。',
  '只看差异可问“第二个方案改了哪些参数”。确定后可直接说“用 B 的窗口，阶数别动”。局部组合未单独试算。只改预处理，原划分和模型保留，正式运行会重新拟合。P 候选的其他修改不会一并采用。',
  '独立表只写同一张表的预处理配置。可以说“采用 B，新建配置，输出名叫咖啡平滑”，直接保存配置。有其他活动配置时先处理原配置。再次处理需另作声明，不生成新表。',
];

export const imagePreviewGuide = [
  '用一张有权限、标注已保存的开发图做配对试算。已标区域按类别抽样，无标签图需明确指定有效区域，不确定像素不参与。最多 2048 条、3 个方案。',
  'SG 平滑可调奇数窗口（试算最多 513）、多项式阶数（0–32 且小于窗口）和边界模式。默认 interp 要求窗口不超过波段数。导数另选一阶或二阶，按波段序号求导，训练侧另用 delta_nm。',
  'SNV 按每条谱的均值和标准差校正。标准化可按面积或向量长度逐谱处理，也可用同一批样本分别拟合标准分数或最小最大值。零分母默认置零，可改为缺失值或报错。',
  '可以说“对这张图已标区域，用二阶多项式比较 SG 窗口 9 和 11”，再说“第二个换成 13”“看 700 到 850 nm 的曲线”。仅试算，不写配方，不代表训练精度。',
  '可以说“把 B 带到配方草稿”，只看差异时请说明暂不修改。原草稿与基线不一致时先按草稿重算，正式保存和执行另行确认。',
  '也可以说“换 A”“取消这次采用，保留对比结果”或“刚才写入的预处理现在生效了吗”。试算过期、来源变化或换会话后需重新核实。',
];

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
const listData = link('data','查看已导入的数据');
export const samplingExample='我想从项目全部已保存的标注中提取光谱表，先帮我按分析目标选择取谱方式。';
export const samplingLabel='从已保存标注提取光谱';
const training = link('train','用当前已保存标注建立分类训练方案', '使用当前已标注数据新建训练方案');
const annotate = link('auto','预览自动标注', '开始自动标注');
const manual = link('manual','进入人工标注');
export function isManualIntakeReply(reply:ChatEntry|undefined, intakeId?:string) {
  return !!intakeId && reply?.event==='done' && reply.data.data_intake?.id===intakeId &&
    reply.data.task_result==='needs_input' && !!reply.data.annotation_target_cube_ids?.length;
}
export function annotationPreview(facts?:AnnotationBrief|null) {
  if (facts?.expired || !facts?.selected && facts?.browsed!=null)
    return link('auto','预览整个导入批次', '自动标注当前导入批次');
  return facts?.selected ? link('auto',`预览已选 ${facts.selected} 张`, '处理刚才选择的数据') : annotate;
}

function annotationGuide(facts:AnnotationBrief):Guide {
  if (facts.card) {
    const note = facts.card==='automatic' ? '请在对话里核对自动标注方案，确认后才会启动。'
      : facts.card==='mapping' ? '请先核对映射。确认后可预览自动标注。'
      : '请在对话中核对当前标签或参考设置。';
    return guide('awaiting_annotation',1,note);
  }
  if (facts.task && ['queued','running','canceling'].includes(facts.task.status))
    return guide('awaiting_annotation',1,'可直接问自动标注进度，或要求停止当前自动标注。',link('task','查看任务进度'));
  const scope = facts.expired || !facts.selected && facts.browsed!=null
    ? '请重新指定范围，或明确选择整个导入批次。'
    : facts.selected ? `已选 ${facts.selected} 张，预览时会核实可处理范围。`
    : `本批 ${facts.remaining} 张尚未保存标注。`;
  const hint = facts.round_selected ? '已选择参考轮次，预览时会检查适用性。'
    : facts.mapping_record ? '已有映射记录，预览时会核对预期类别。'
    : facts.label_count ? '已有 '+facts.label_count+' 个前景标签。自动标注前，请核对每张图对应的类别。'
    : '标签可稍后再建。可以说“按文件夹分类”或“创建标签：黄芪切片”。';
  return guide('awaiting_annotation',1,scope+hint,annotationPreview(facts),manual,
    ...(facts.task?[link('task','查看本次自动标注结果')]:[]),listData,...(facts.saved?[training]:[]));
}
export const regressionStudy=operator('回归 Study 寻优','在训练集内比较 PLSR、SVR 与随机森林回归，按 CV RMSE 排名');
export const regressionGroups = [...operatorGroups.slice(0,3),{title:'回归模型',actions:[
  operator('PLSR','模型改用 PLSR',true), operator('SVR','模型改用 SVR',true),
  operator('随机森林回归','模型改用随机森林回归',true),regressionStudy,
]}];

const multistudy = operatorGroups[4].actions[0];
const backToTraining = link('training','返回修改预处理与训练方案', '回到训练方案编辑');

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
      if (inference.envi) actions.push(link('inference','查看推理方案'));
      return guide('inference_draft', 4, firstLine(inference.todo), ...actions, backToTraining);
    }
  }
  if (study?.event === 'step') {
    const { study_overview } = study.data.result_summary;
    return guide('study_preview', 3, firstLine(study_overview) || '请审阅当前寻优方案。',
      action('调整折数与潜变量', '调整寻优，折数 3，潜变量 2–8'), multistudy, backToTraining);
  }
  if (draft?.event === 'step' && draft.data.tool === 'experiments.draft_presentation') {
    const { draft_ready, draft_todo, draft_revision, wavelength_label, study_folds } = draft.data.result_summary;
    if (draft.data.result_summary.draft_active===false)
      return guide('archived_result', 4, firstLine(draft_todo) || '训练方案已停用。', backToTraining);
    const todo = firstLine(draft_todo);
    const folds = typeof study_folds === 'number' ? study_folds : 3;
    const tune = action('在训练集内发起 ' + folds + ' 折交叉验证寻优', '在训练集内发起 ' + folds + ' 折交叉验证寻优');
    if (draft.data.result_summary.csv_selection === true && draft.data.result_summary.needs_test === true) {
      if (draft.data.result_summary.csv_group_guide)
        return guide('training_draft_incomplete', 2, '先预览分组，再确认哪些数据用于测试。',
          link('training','查看分组'), action('推荐划分'), action('每类留 1 组测试'));
      return guide('training_draft_incomplete', 2, todo || '项目 CSV 已接入，正式训练前请划分测试集。',
        action('按 20% 划分测试集', '将当前项目 CSV 按 20% 划分测试集'),
        ...(draft.data.result_summary.csv_grouped === true
          ? [action('按分组编号划分测试集', '其余分组用于训练。用于测试的分组编号：')] : []),
        action('发起 Study 寻优', '用当前项目 CSV 的训练数据发起 Study 寻优'));
    }
    if (draft_ready === true) return reviewed || !!draft.data.result_summary.draft_review_token
      ? guide('training_draft_ready', 2, todo || '请在原卡核对方案。', link('training','查看训练方案'), tune)
      : guide('training_draft_incomplete', 2, '请重新审阅当前训练方案。', backToTraining);
    const suggestions: GuideAction[] = [];
    const wavelengthProposal = typeof wavelength_label === 'string' && typeof draft_revision === 'number';
    if (wavelengthProposal || /波长|网格|nm/.test(todo)) {
      suggestions.push(wavelengthProposal ? link('training','查看波长建议')
        : action('对齐波长','请帮我对齐训练和测试数据的波长'));
    }
    if (/测试|划分/.test(todo)) suggestions.push(action('指定测试集', '我想指定测试集，测试数据为 '));
    if (typeof study_folds === 'number') suggestions.push(tune);
    if (!suggestions.length) suggestions.push(action('补齐训练方案', '请告诉我当前训练方案还需要补充哪些信息'));
    return guide('training_draft_incomplete', 2, todo || '请核对训练方案缺项。', ...suggestions);
  }
  if (cards.studyId) return guide('archived_result', 4, '寻优结果已保存。可核对候选后配置正式训练。',
    link('result','查询寻优结果'), action('采用最高分候选，先不要训练'), backToTraining);
  if (cards.experimentId) return guide('archived_result', 4, '归档实验 ' + cards.experimentId.slice(0, 8) + ' 可供分析。',
    action('解读关键波段与模型权重', '解读刚才实验的关键波段重要性和模型权重'),
    backToTraining,
    action('打开实物级评价表单', '打开上次实验的实物级评价表单'),
    action('解释测试集混淆情况', '解释刚才实验的测试集混淆情况'),
    action('基于归档实验数据寻优', '基于此数据寻优 ' + cards.experimentId),
    link('models','使用已归档模型推理', '使用模型 ' + cards.modelId + ' 进行推理，数据目录为 '));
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
      link('train','按名称挑选训练数据', '列出已导入数据，我按名称挑一部分建立分类训练方案'),
      ...(records.some(record => record.workflow_status === 'need_annotation') ? [annotate] : []));
  }
  if (receipt?.stage === 'imported' && receipt.imported_count > 0 && receipt.ready_count === 0) {
    return guide('awaiting_annotation', 1, '本次导入的数据尚未保存标注。', listData, annotate);
  }
  if (catalogPhase === 'ready' && !records.length) return guide('empty_project', 0, '项目目录中暂无已导入的数据。',
    listData, link('data','导入数据目录', '导入数据目录 '));
  if (catalogPhase === 'ready' && records.every(record => record.workflow_status === 'need_annotation')) {
    return guide('awaiting_annotation', 1, '已核对的数据尚未保存标注。', listData, annotate);
  }
  return guide('awaiting_annotation', 0, '标注状态待核对。可查看数据或新建训练方案。', listData, training);
}

const progressLabels = ['导入', '标注', '配方案', '寻优/训练', '解读/推理'];
function snapshotGuide(snapshot: WorkflowState, records: readonly GuideRecord[], phase: string | undefined,
  entries: readonly ChatEntry[]): Guide {
  const {stage, training_draft:train, study, inference, data_intake:intake, latest_experiment_id:id} = snapshot;
  // Navigation only. Confirmation stays on the original versioned card.
  const auth=snapshot.active_confirmation;
  const trainingReady=auth?.kind==='experiment' && train?.active && train.ready && train.run_status==='idle'
    && auth.revision===train.revision && !!auth.review_token && auth.review_token===train.review_token;
  if (study&&train?.active&&train.run_status==='idle'&&
      (stage==='study_preview'||(stage==='training_draft_incomplete'&&study.status==='succeeded'&&!train.needs_test))) {
    const fromReport=entries.some(e=>e.event==='step'&&e.data.status==='ok'&&e.data.tool==='experiments.study_preview'&&
      e.data.result_summary.study_preview_id===study.study_id&&e.data.result_summary.training_revision===train.revision&&
      reportPreview(e.data.result_summary));
    if(fromReport&&stage==='study_preview'&&study.preview_pending&&auth?.kind==='study'&&
       auth.review_token===study.study_id&&auth.revision===train.revision)
      return guide(stage,3,'核对分组和候选方案，确认后只用训练集验证。',link('study','查看寻优方案'));
    if(fromReport&&stage==='training_draft_incomplete'&&!study.preview_pending&&guideCards(entries).latestTrainingDraft<0)
      return guide('archived_result',3,'对比已完成。查看推荐结果，采用后再确认训练。',link('result','查询寻优结果'));
  }
  switch (stage) {
    case 'sampling_review':
      return guide('intake_active',2,'核对采样预览。可以说“改成 13×13”，合适后点“确认采样”。');
    case 'sampling_running':
      return guide('intake_active',2,'正在从标注区域提取光谱，完成后可以选择预处理方式。');
    case 'training_running':
    case 'study_running':
      return guide('ready_for_training', 3, stage === 'study_running' ? '正在寻优，请在任务卡查看进度。' : '正在训练，请在任务卡查看进度。');
    case 'inference_running':
      return guide('inference_draft', 4, inference?.cancel_requested ? '已请求停止推理，可追问“停下来了吗？”' : '正在推理，可直接查询进度或要求停止这次推理。');
    case 'study_preview':
      return guide('study_preview', 3, '请审阅当前寻优方案。' + (study?.candidate_count ? '共 ' + study.candidate_count + ' 个候选。' : ''),
        ...(auth?.kind==='study' && study?.preview_pending && auth.review_token===study.study_id
          && auth.revision===train?.revision ? [link('study','查看寻优方案')] : []),
        action('调整折数与潜变量', '调整寻优，折数 3，潜变量 2–8'), train?.task_type==='regression'?regressionStudy:multistudy, backToTraining);
    case 'study_completed':
      return guide('archived_result', 4, '原训练方案已停用。可恢复原方案或在寻优结果中采用有效候选，核对后再单独确认训练。',
        link('result','查询寻优结果'), link('training','恢复原训练方案'));
    case 'experiment_archived':
      return guide('archived_result', 4, '归档实验 ' + id?.slice(0, 8) + ' 可供分析。',
        action('解读关键波段与模型权重', '解读刚才实验的关键波段重要性和模型权重'), backToTraining,
        action('打开实物级评价表单', '打开上次实验的实物级评价表单'),
        action('解释测试集混淆情况', '解释刚才实验的测试集混淆情况'),
        action('基于归档实验数据寻优', '基于此数据寻优 ' + id),
        link('models','使用已归档模型推理', '使用模型 ' + id + ' 进行推理，数据目录为 '));
    case 'inference_completed':
      return guide('archived_result', 4, '推理已完成，可查看结果或继续调整训练方案。',
        link('prediction','查看推理结果'), backToTraining);
    case 'inference_draft_ready':
    case 'inference_draft_incomplete': {
      const inputs = action('补充推理数据目录', '推理数据目录为 ');
      const ready = stage === 'inference_draft_ready';
      return guide('inference_draft', 4, ready ? '请审阅推理方案，确认后开始推理。' : '请补充推理输入或筛选参数。',
        ...(ready && inference?.active && inference.ready && inference.run_status==='idle'
            && auth?.kind==='inference' && auth.revision===inference.revision
            && !!auth.review_token && auth.review_token===inference.review_token ? [link('inference','查看推理方案')] : []),
        inputs,
        backToTraining);
    }
    case 'training_draft_ready':
    case 'training_draft_incomplete': {
      if (train?.active && (train.awaiting_edit || train.experiment_id) && train.run_status==='idle') {
        const actions = train.experiment_id
          ? [link('result','查看原实验结果', '查看实验 '+train.experiment_id+' 的结果'), link('training','查看训练方案')]
          : [link('training','查看训练方案')];
        return guide(stage, 2, '原实验已完成，恢复后尚未修改。可查看原结果，或修改方案后再确认训练。', ...actions);
      }
      // Keep revision-specific wavelength and fold suggestions when their card is still visible.
      const latest = guideCards(entries).latestTrainingDraft;
      const entry = entries[latest];
      if (entry?.event === 'step' && entry.data.tool === 'experiments.draft_presentation' &&
          train?.active && train.run_status==='idle' && entry.data.result_summary.draft_active!==false &&
          entry.data.result_summary.draft_revision === train.revision && entry.data.result_summary.draft_ready === train.ready &&
          (!train.ready || (!!train.review_token && entry.data.result_summary.draft_review_token===train.review_token)))
      {
        const card=entry.data.result_summary;
        if(trainingReady&&card.adopted_study_id&&!card.draft_unapplied)
          return guide(stage,3,'已采用方案。核对数据划分和参数后再确认训练。',link('training','查看训练方案'));
        if(card.csv_selection===true&&!card.study_preview_retained&&!study?.preview_pending&&(!train.ready||trainingReady)){
          if(train.needs_test&&card.needs_test===true&&card.csv_group_guide)
            return guide(stage,2,'先按来源分组，留出测试集。',action('推荐划分'),action('按 8:2 划分'));
          const report=card.needs_test===false&&!train.needs_test&&analysisGuide(entries,latest,train.revision);
          if(report)return report.folds
            ?guide(stage,2,'已留出测试集。接下来用训练集比较模型。',action('预览建模与寻优方案'),action('只对比预处理'))
            :guide(stage,2,'先核对 A 报告中的数据和分组提示。',link('training','查看训练方案'));
        }
        return deriveLegacyStage(records, phase, [entry], {}, !!trainingReady);
      }
      if (stage==='training_draft_ready' && trainingReady)
        return guide(stage,2,'请在当前对话核对训练方案。',link('training','查看训练方案'),backToTraining);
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
      suggestions.push(link('training','查看训练方案'));
      if(stage.stage==='training_draft_incomplete')
        suggestions.push(...stage.actions.filter(item=>item!==backToTraining&&item.label!=='查看训练方案'));
    }
    if (showInteraction(objectFor(view,'inference','draft',snapshot.inference?.revision),'edit'))
      suggestions.push(link('inference','查看推理方案'));
    if (showInteraction(objectFor(view,'study','draft',snapshot.training_draft?.revision),'edit'))
      suggestions.push(action('调整寻优参数','调整寻优方案，'));
    if (view.objects.some(row=>row.domain==='study'&&showInteraction(row,'result')))
      suggestions.push(link('result','查询寻优结果'));
    if (view.objects.some(row=>row.domain==='inference'&&showInteraction(row,'result')))
      suggestions.push(link('prediction','查看推理结果'));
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
export const experimentGuide = [
  '有训练草稿时，可直接说明要修改的模型、预处理、波段、取谱或测试图片编号（支持一次调整多项），草稿校验通过后会直接更新并展示变更摘要，不会自动开始训练。',
  '如需先看划分效果而不改草稿，可说“先把第 2 张设为测试看看效果”或“按空间分界线划分”。仅训练定型可说“不设测试集，仅训练”，不会产生留出测试成绩。',
  '寻优结果可问“刚才最佳模型怎么样”。最佳和推荐可能不同。采用候选会带入原寻优数据与配置，恢复原方案不会采用候选。训练、寻优和推理需要分别确认。',
  '关闭或重置草稿等高影响操作按提示确认即可；普通参数调整无需额外确认口令，正式执行仍以卡片上的确认按钮或明确确认指令为准。',
];

export const taskQueryGuide = [
  '在原项目和会话中问“刚才断线了，跑到哪了？”或“列出历史任务”。按上次列出的顺序说“第二个任务”“早一点那个”或“任务下一页”。切换会话、重启或编号过期后请重新查询。',
  '训练可查修订和阶段，寻优可查候选与折次，推理可查文件检查、预测和报告进度。可以问“第 8 版训练完成了吗？”或“刚才那次推理成功了吗？”',
  'SAM、算子批处理和光谱预处理可按已有成员回执追问“哪些失败了？”“原批次呢？”“查询下一页”。未检出单列。其他业务操作需有本会话的受理记录。',
  '“停止成功了吗？”只核对请求和最终回执。“刚才采用的方案执行了吗？”会分开说明草稿和执行记录。查询不会停止、重发或修复任务，缺少依据时无法确认剩余时间或结果。',
  '要停止后台任务可说“训练继续，只停止寻优”“停第二个任务”。停止回复只中断当前请求。任务编号按上次展示页定位，单说序号只选中或查看。',
  '实验训练、寻优、正式推理、SAM 和超像素准备按原执行检查点停止。分类训练仅在可取消阶段接受请求。已发出信号仍可能正常完成，可追问“停下来了吗？”',
  '独立预测需原预测服务和本会话控制权，当前桌面应用未接入该服务。算子批处理、光谱预处理和其他无停止协议的操作无法强制停止。停止不保证能续跑。',
  '可说“帮我核对原来的执行记录，别重新运行”。可对账时会先说明目标，明确确认后才更新原操作或成员状态。执行者仍活跃或证据不足时不结算，不重算。'
];
