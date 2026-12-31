import type { ModelingScalarSummary } from './modeling-summary.ts';
import type { DataIntake } from './DataIntakeCard.tsx';

export type Scalars = ModelingScalarSummary;
type StepProgress = {step:number; total:number; waiting:boolean; revision:number; advanced?:boolean;
  draft_revision?:number|null; note?:string};
export type PlanEventData = { blocked?: boolean; plan_id: string; steps: { seq: number; tool: string; summary: Scalars; gpu: boolean; estimate_ms: number | null }[]; reason: string };
export type PlanDecision = { action: 'approve' } | { action: 'reject'; reason: string }
  | { action: 'skip' | 'rollback'; step_ref: number; reason: string };
export type WorkspaceEventData = { cube_id: string; gesture_ref?: string; display_name?: string; stage?: 'annotation' | 'preprocess'; revision?: number };
export type PreviewEvent =
  | {event:'reply_delta'; data:{seq:number;text:string}}
  | {event:'round_state'; data:{seq:number;state:'answer'|'process'}};
export type AgentEvent = PreviewEvent
  | { event: 'progress'; data: {phase:'model'|'tool';tool?:string;activity?:string} }
  | { event: 'step'; data: { seq: number; tool: string; status: string; result_summary: Scalars } }
  | { event: 'clarify'; data: { question: string; step_plan?:StepProgress; topic?: 'band_trial'|'sam_trial'|'preprocess_trial'|'foreground_trial'; keep_pending?: boolean; request_status?:'finished'; reply_status?:'needs_input' } }
  | { event: 'human_check'; data: { blocked?: boolean; check_id: string; tool: string; summary: Scalars; reason: string } }
  | { event: 'plan'; data: PlanEventData }
  | { event: 'workspace'; data: WorkspaceEventData }
  | { event: 'done'; data: { content: string; step_count: number; task_result?: string; topic?:'sam_trial'|'preprocess_trial'|'foreground_trial'|'task_query'|'task_control';
      step_plan?:StepProgress; request_status?:'finished'; reply_status?:'replied'|'needs_input'|'needs_confirmation';
      annotation_task_id?:string;annotation_flow_id?:string;annotation_mode?:'per_image'|'all';annotation_member_count?:number;
      canvas_command?:import('./chat-annotation').CanvasReceipt;
      annotation_target_cube_ids?:string[]; data_intake?: DataIntake } }
  | { event: 'error'; data: { code: string; detail: string;step_plan?:StepProgress;annotation_target_cube_ids?:string[] } };

// Same framing as the Rust collector. No event-count cutoff: rejected calls
// also produce step events; the forwarder's 8MiB body cap is the hard limit.
export function parseSse(text: string): AgentEvent[] {
  const events: AgentEvent[] = [];
  let event = '', data: string[] = [];
  const flush = () => {
    if (data.length) {
      if (!['step', 'clarify', 'human_check', 'plan', 'workspace', 'done', 'error', 'progress','reply_delta','round_state'].includes(event)) throw new Error('SSE 事件类型非法');
      const value: unknown = JSON.parse(data.join('\n'));
      if (value === null || Array.isArray(value) || typeof value !== 'object') throw new Error('SSE 数据必须为对象');
      if (event === 'workspace') validateWorkspaceEvent(value);
      const fields=Object.keys(value);
      if (event==='reply_delta'||event==='round_state') {
        if(fields.length!==2||!('seq' in value)||typeof value.seq!=='number'||!Number.isSafeInteger(value.seq)||value.seq<0||
            (event==='reply_delta' ? !('text' in value)||typeof value.text!=='string'||!value.text||[...value.text].length>200
              : !('state' in value)||value.state!=='process'&&value.state!=='answer'))throw new Error('SSE 回复增量非法');
      }
      if (event === 'progress' && (!('phase' in value) || value.phase!=='model'&&value.phase!=='tool'
        || fields.some(k=>!['phase','tool','activity'].includes(k)) || 'tool' in value&&typeof value.tool!=='string'
        || 'activity' in value&&value.activity!=='compatibility'&&value.activity!=='center_replay')) throw new Error('SSE 阶段非法');
      if (event === 'clarify' && 'keep_pending' in value && typeof value.keep_pending !== 'boolean') throw new Error('SSE 确认保留标志非法');
      events.push({ event, data: value } as AgentEvent);
    }
    event = ''; data = [];
  };
  for (const raw of text.split('\n')) {
    const line = raw.replace(/\r$/, '');
    if (!line) { flush(); continue; }
    const colon = line.indexOf(':');
    if (colon < 0) continue;
    const field = line.slice(0, colon), value = line.slice(colon + 1).replace(/^ /, '');
    if (field === 'event') event = value;
    if (field === 'data') data.push(value);
  }
  flush();
  return events;
}

export function validateWorkspaceEvent(value: object): asserts value is WorkspaceEventData {
  const data = value as Record<string, unknown>;
  const valid = Object.keys(data).every(key => ['cube_id', 'gesture_ref', 'display_name', 'stage', 'revision'].includes(key))
    && typeof data.cube_id === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(data.cube_id)
    && (data.gesture_ref === undefined || typeof data.gesture_ref === 'string' && /^g-[0-9a-f]{32}$/.test(data.gesture_ref))
    && (data.display_name === undefined || typeof data.display_name === 'string')
    && (data.stage === undefined || data.stage === 'annotation' || data.stage === 'preprocess')
    && (data.revision === undefined || typeof data.revision === 'number' && Number.isInteger(data.revision) && data.revision >= 0);
  if (!valid) throw new Error('SSE 工作区引用非法');
}

export type ChatEntry = (Exclude<AgentEvent, PreviewEvent | { event: 'plan' }> | { event: 'plan'; data: PlanEventData; decision?: PlanDecision }
  | { event: 'user'; data: { content: string; references?:import('./object-refs').MessagePin[] } }) & { at?:number; requestId?: string | null; stoppedText?:string };
export type PendingCheck = Extract<AgentEvent, { event: 'human_check' }>['data'];
export type PendingPlan = PlanEventData;
export type ChatState = { entries: ChatEntry[]; pending: PendingCheck | PendingPlan | null; busy: boolean; executing: boolean; error: string | null; phase?:string;preExecution?:boolean; delivered?:boolean };
export const initialChat: ChatState = { entries: [], pending: null, busy: false, executing: false, error: null };
export const TOOL_PHASES:Record<string,string> = {
  'labels.plan':'正在预览标签方案', 'labels.create':'正在创建标签', 'labels.samples':'正在按标签查看图片',
  'labels.tree_preview':'正在核对文件夹与标签', 'labels.tree_apply':'正在按文件夹设置标签',
  'labels.update':'正在修改标签', 'labels.delete':'正在删除标签', 'labels.merge':'正在合并标签',
  'mapping.plan':'正在核对文件夹映射', 'labels.continuous_create':'正在创建多组标签',
  'experiments.workspace_split':'正在核对并保存整图划分', 'experiments.workspace_split_preview':'正在预览整图划分',
  'experiments.session_summary':'正在核对会话进度', 'experiments.inference_get':'正在读取推理方案',
  'annotations.observe':'正在核对标注任务', 'annotations.task':'正在处理超像素任务',
  'experiments.inference_foreground_preview':'正在验证推理前景',
  'annotation.band_canvas':'正在查看波段画布', 'annotation.band_eligibility':'正在检查波段适用性',
  'annotation.candidate':'正在核对候选区域', 'annotation.boundary':'正在核对边界',
  'datasets.import':'正在导入图片', 'annotations.external_import':'正在导入已有标注',
  'workspace.annotation_check':'正在核对标注与训练条件', 'workspace.save_annotation':'正在保存标注',
  'automatic.plan':'正在核对自动标注方案', 'automatic.task':'正在处理自动标注任务',
  'automatic.adjust':'正在调整自动标注方案', 'automatic.retry':'正在重试自动标注',
  'annotation.review':'正在核对标注结果', 'annotation.status':'正在查看标注进度',
  'annotation.preview':'正在预览标注', 'annotation.bands':'正在核对波段',
  'annotation.band_validation':'正在验证波段', 'annotation.band_report':'正在读取波段报告',
  'annotation.guide':'正在查看标注指引', 'annotation.facts':'正在核对图片与标签',
  'annotation.open':'正在打开标注', 'annotation.canvas':'正在查看标注画布',
  'annotation.sam':'正在试算 SAM 选区', 'annotations.band_preview':'正在试算单波段阈值',
  'annotations.sam_preview':'正在预览 SAM 选区', 'experiments.draft_presentation':'正在核对训练方案',
  'experiments.input_inspect':'正在检查训练输入', 'experiments.csv_training_created':'正在另建训练方案',
  'experiments.csv_import_presentation':'正在核对光谱表', 'preprocess.draft_execute':'正在执行预处理',
  'tools.enable_kit':'正在展开工具目录', 'tasks.observe':'正在查询任务状态',
  'workspace.current':'正在核对项目数据', 'experiments.tables_list':'正在查询项目光谱表',
  'experiments.draft_get':'正在读取训练方案', 'experiments.csv_training_prepare':'正在从光谱表建立训练方案',
  'experiments.sampling_draft':'正在核对标注范围和取谱方式',
  'experiments.sampling_presentation':'正在整理采样预览',
  'experiments.workspace_training_prepare':'正在从已保存标注建立训练方案',
  'experiments.csv_start_training':'正在核验光谱表并建立方案，大表可能需要几分钟',
  'experiments.csv_split':'正在核对并保存划分，大表可能需要几分钟',
  'experiments.pairing_preview':'正在核对配对预览', 'experiments.center_replay':'正在核验中心取谱',
  'experiments.paired_training_prepare':'正在根据配对结果建立训练方案',
  'experiments.draft_update':'正在保存训练参数', 'experiments.inspect':'正在预检训练方案',
  'experiments.request_run':'正在核对运行条件', 'experiments.study_prepare':'正在预览寻优方案',
  'experiments.history_list':'正在查询实验记录', 'experiments.explain_result':'正在读取归档指标',
  'experiments.inference_inspect':'正在核验推理输入', 'experiments.inference_update':'正在保存推理方案',
  'preprocess.preview':'正在试算预处理方案', 'preprocess.operators':'正在查询算子参数',
  'datasets.list':'正在读取数据目录', 'datasets.resolve':'正在核对数据范围',
  'datasets.describe':'正在读取数据概况', 'preprocess.recipes':'正在读取预处理配方',
  'preprocess.recipe_ensure':'正在准备预处理配方', 'preprocess.run':'正在预处理数据',
  'preprocess.run_default':'正在预处理数据', 'preprocess.run_batch':'正在批量预处理数据',
  'preprocess.run_get':'正在核对预处理结果', 'annotations.prepare':'正在准备超像素',
  'annotations.prepare_batch':'正在提交超像素任务', 'annotations.context':'正在核对标注状态',
};
export type ChatAction =
  | { type: 'recover' }
  | { type: 'send'; at?:number; content: string; requestId?: string }
  | { type: 'decision'; decision: 'approve' | 'reject' }
  | ({ type: 'plan' } & PlanDecision)
  | { type: 'reset' }
  | { type: 'hydrate'; entries: ChatEntry[]; pending: PendingCheck | PendingPlan | null; busy?:boolean; automatic?:boolean }
  | { type: 'prepend'; entries: ChatEntry[] }
  | { type: 'events'; at?:number; events: AgentEvent[]; requestId?: string; streaming?:boolean; stoppedText?:string }
  | { type: 'failed'; detail: string; preExecution?:boolean };

export function reduceChat(state: ChatState, action: ChatAction): ChatState {
  if (action.type === 'reset') return initialChat;
  if (action.type==='recover') return {...state,busy:true,phase:'正在核对原请求',error:null,preExecution:false};
  // Display-only recovery: never route these through the live event callbacks.
  if (action.type === 'hydrate') {
    const last=action.entries.at(-1);
    const entries=action.automatic?action.entries.map(entry=>{
      if(entry.event!=='error'||entry.data.code!=='REQUEST_STOPPED'||!entry.requestId)return entry;
      const prior=state.entries.find(e=>e.requestId===entry.requestId&&e.stoppedText);
      return prior?{...entry,stoppedText:prior.stoppedText}:entry;
    }):action.entries;
    return { ...initialChat, entries, pending: action.pending, busy:!!action.busy,
      error:last?.event==='error'?friendlyError(last.data.code,last.data.detail):null };
  }
  if (action.type === 'prepend') return {...state, entries:[...action.entries,...state.entries]};
  if (action.type === 'send') {
    if (state.busy) return state;
    return { ...state, busy: true, preExecution:false, phase:'正在连接助手', error: null, entries: [...state.entries, { event: 'user', ...(action.at ? {at:action.at} : {}), data: { content: action.content }, ...(action.requestId ? {requestId:action.requestId} : {}) }] };
  }
  if (action.type === 'decision') {
    if (state.busy || !state.pending || !('check_id' in state.pending)) return state;
    return { ...state, pending: action.decision === 'reject' ? null : state.pending,
      busy: true, preExecution:false, phase:'正在核对确认结果', executing: action.decision === 'approve', error: null };
  }
  if (action.type === 'plan') {
    if (state.busy || !state.pending || !('plan_id' in state.pending)) return state;
    const planId = state.pending.plan_id;
    const { type: _type, ...decision } = action;
    return { ...state, pending: action.action === 'reject' ? null : state.pending,
      busy: true, preExecution:false, phase:'正在核对确认结果', executing: action.action !== 'reject', error: null,
      entries: state.entries.map(entry => entry.event === 'plan' && entry.data.plan_id === planId ? { ...entry, decision } : entry) };
  }
  if (action.type === 'failed') return { ...state, delivered:false, busy: false, executing: false, error: action.detail, preExecution:action.preExecution };
  let next: ChatState = { ...state, busy: action.streaming ? state.busy : false, executing: false, error: state.error };
  for (const event of action.events) {
    if (isPreview(event)) continue;
    if (event.event === 'progress') {
      delete next.delivered;
      const previous=next.entries.at(-1);
      const retry=previous?.event==='step'&&['error','rejected'].includes(previous.data.status);
      next.phase = event.data.phase === 'model' ? (retry?'正在核对失败原因并重新规划':'正在分析请求与规划下一步') :
        event.data.activity==='compatibility'?'正在核对模型与光谱表的兼容性':
        event.data.activity==='center_replay'?'正在核验中心取谱':TOOL_PHASES[event.data.tool??'']??'正在执行本地操作';
      next.executing = event.data.phase === 'tool';
      continue;
    }
    const stopped=event.event==='error'&&event.data.code==='REQUEST_STOPPED'&&action.stoppedText;
    next = { ...next, entries: [...next.entries, { ...event, ...(action.at ? {at:action.at} : {}), ...(action.requestId ? {requestId:action.requestId} : {}),
      ...(stopped?{stoppedText:stopped}:{}) }] };
    if (action.streaming && ['done','error','plan','clarify','human_check'].includes(event.event))
      next.delivered=true;
    if (event.event === 'human_check') next.pending = event.data;
    if (event.event === 'plan') next.pending = event.data;
    // A reply can finish while an earlier approval is still open. Only session hydration can resolve it.
    if (event.event === 'error') next.error = friendlyError(event.data.code, event.data.detail);
  }
  if (!next.busy && next.delivered) delete next.delivered;
  return next;
}

export function isPreview(event:AgentEvent):event is PreviewEvent {
  return event.event==='reply_delta'||event.event==='round_state';
}

// Only the live text subscribes. Token arrival never rebuilds history or cards.
export function createReplyStream() {
  const listeners=new Set<()=>void>();
  let owner:string|undefined, seq=-1, closed=-1, frame:number|undefined;
  let visible='', pending='';
  function publish(text:string) {
    if(text===visible)return;
    visible=text;
    listeners.forEach(notify=>notify());
  }
  function discard() {
    if(frame!==undefined)cancelAnimationFrame(frame);
    frame=undefined;
    pending='';
  }
  function clearText() {
    discard();
    publish('');
  }
  function reset(id?:string) {
    owner=id;
    seq=closed=-1;
    clearText();
  }
  function receive(id:string,event:PreviewEvent) {
    const n=event.data.seq;
    if(id!==owner||n<seq||n<=closed)return;
    if(n!==seq){clearText();seq=n;}
    if(event.event==='round_state'){
      closed=n;
      // Tool notes are already owned by the appropriate business receipt.
      if(event.data.state==='process')clearText();
      return;
    }
    pending+=event.data.text;
    frame??=requestAnimationFrame(()=>{
      frame=undefined;
      publish(visible+pending);
      pending='';
    });
  }
  return {
    subscribe(fn:()=>void){listeners.add(fn);return ()=>{listeners.delete(fn);};},
    snapshot:()=>visible, reset, receive, discard,
    finish(id:string){
      if(id!==owner)return '';
      const text=visible;
      reset();
      return text;
    },
  };
}

export function scalarText(summary: Scalars): string {
  const truncate = (value: string) => value.length > 50 ? value.slice(0, 47) + '…' : value;
  return Object.entries(summary).filter(([key, value]) => !['band_group','sam_group','preprocess_group','apply_ref','apply_refs'].includes(key)
    && (value === null || ['string', 'number', 'boolean'].includes(typeof value)))
    .map(([key, value]) => `${key}: ${typeof value === 'string' ? truncate(value) : String(value)}`).join(' · ');
}

// TASK-07b R4: map internal error codes to user-facing Chinese; unknown codes fall back.
const ERROR_MESSAGES: Record<string, string> = {
  INTERNAL_ERROR: '本机服务处理请求失败，已完成结果保留，请核对会话状态',
  SESSION_IDENTITY_MISMATCH: '会话身份校验失败，请核对当前会话与引擎状态',
  STORAGE_SELF_CHECK_FAILED: '存储安全检查未通过，已暂停写入；请核对存储状态，已保存结果保留',
  LLM_HTTP: '模型服务返回异常，请稍后重试',
  LLM_TRANSPORT: '无法连接模型服务，请检查网络或网关设置',
  http_error: '模型服务返回异常，请稍后重试',
  transport_error: '无法连接模型服务，请检查网络或网关设置',
  TOOL_FAILED: '工具执行失败',
  AGENT_FAILED: '编排执行失败',
  AGENT_STORAGE: '编排留痕存储失败',
  SESSION_NOT_FOUND: '会话不存在',
  INVALID_REQUEST: '请求不合法',
  LLM_AUTH: '模型服务鉴权失败，请检查设置中的 API 密钥',
  LLM_RATE_LIMIT: '模型服务请求过于频繁，请稍后重试',
  LLM_UNAVAILABLE: '模型服务暂时不可用，请稍后重试',
  LLM_PROTOCOL: '未收到完整答复，已保留已核实的结果。',
  LLM_PROTOCOL_ERROR: '未收到完整答复，已保留已核实的结果。',
  LLM_TOOL_PROTOCOL: '助手未能完成下一步，可核对原请求。',
  LLM_TRUNCATED: '模型回复不完整，请重试或调整回复长度限制',
  LLM_OUTPUT_TRUNCATED: '模型回复达到长度上限，请提高回复长度上限后重试',
  LLM_NOT_CONFIGURED: '请先在设置中配置模型服务',
  LLM_EGRESS_DISABLED: '模型联网已关闭，可在设置中开启',
  EGRESS_BLOCKED: '消息包含不能发送给模型的数据，请使用平台内的数据引用',
  SENSITIVE_RESPONSE: '回复包含敏感信息，已停止显示。请核对会话状态。',
  ENGINE_NOT_READY: '引擎尚未就绪，请稍后重试',
  TRANSPORT: '无法连接本机引擎，请检查引擎状态后重试',
  AGENT_NO_PROGRESS: '助手重复了相同操作，已停止并保留进度。请查看执行日志后继续。',
  AGENT_BUDGET_EXCEEDED: '本轮已达到连续执行上限，进度已保留，请查看执行日志后继续。',
  REQUEST_INTERRUPTED: '本次回复中断，已完成操作保留。',
  REQUEST_STOPPED: '已停止本次回复，已完成操作保留。',
  ASSISTANT_ACTION_REJECTED: '桌面程序未发送这次操作。请使用当前批次的最新卡片重试。',
  ASSISTANT_RUNTIME_MISMATCH: '助手前端、桌面程序与 Python 后端版本不匹配。请使用配套更新后的程序重新启动；本次请求未执行。',
  ASSISTANT_RUNTIME_UNAVAILABLE: '无法核对助手运行版本，请检查引擎状态后重试；本次请求尚未发送。',
  ASSISTANT_COMMAND_UNAVAILABLE: '当前桌面程序不支持新版助手接口，请重新构建并启动配套程序；本次请求未执行。',
  REQUEST_NOT_SENT: '请求已停止，尚未提交执行。',
};

const SYSTEM_ERRORS = new Set(['INTERNAL_ERROR', 'STORAGE_SELF_CHECK_FAILED', 'EGRESS_BLOCKED',
  'SENSITIVE_RESPONSE', 'ENGINE_NOT_READY', 'TRANSPORT', 'AGENT_STORAGE', 'AGENT_FAILED', 'TOOL_FAILED',
  'http_error', 'transport_error']);

export function friendlyError(code: string, detail: string): string {
  const system = SYSTEM_ERRORS.has(code) || code.startsWith('LLM_') || code.startsWith('ASSISTANT_');
  if (!system && typeof detail === 'string' && /[\u3400-\u9fff]/.test(detail)) return detail;
  return Object.hasOwn(ERROR_MESSAGES, code) ? ERROR_MESSAGES[code] : '请求未完成，已保留当前结果。请重试或查看执行日志。';
}

export function requestError(error: unknown): string {
  const message=typeof error==='string'?error:error instanceof Error?error.message:'';
  if(/command\s+[`'"]?agent_stream[`'"]?\s+not found|agent_stream.*(?:not allowed|denied)/i.test(message))return ERROR_MESSAGES.ASSISTANT_COMMAND_UNAVAILABLE;
  if (error && typeof error === 'object') {
    const failure = error as { error?: unknown; code?: unknown; detail?: unknown };
    const code = typeof failure.error === 'string' ? failure.error : typeof failure.code === 'string' ? failure.code : '';
    return friendlyError(code, typeof failure.detail === 'string' ? failure.detail : error instanceof Error ? error.message : '');
  }
  return friendlyError(typeof error === 'string' ? error : '', '');
}
