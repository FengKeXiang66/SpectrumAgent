import { TOOL_PHASES, type ChatEntry, type Scalars } from './sse';
import { parseBatchSummary, preprocessingBusiness } from './presentation';
import { batchBusinessLabel } from './BatchPrepareCard';

export type WorkItem = {
  kind: 'model'|'files'|'run'|'review'|'chart';
  title: string;
  note?: string;
  status?: string;
  attention?: boolean;
};
export type Trace = { items: WorkItem[]; started?: number; elapsed?: number };

function quantity(data: Scalars, key:string, unit:string) {
  const value = data[key];
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value+' '+unit : undefined;
}

// Only show public business facts. Never expand arbitrary result fields, arguments or model text.
function toolItem({tool,status,result_summary:s}:Extract<ChatEntry,{event:'step'}>['data']):WorkItem {
  const kind = /^(datasets|workspace)\./.test(tool) ? 'files' : /^(annotation|automatic|labels|mapping)/.test(tool)
    ? 'review' : /^(experiments|preprocess)\./.test(tool) ? 'chart' : 'run';
  const domain = s.kind==='automatic' ? '自动标注任务' : s.kind==='mapping'?'文件夹与标签':s.kind==='labels'?'标签方案':undefined;
  const title = tool==='annotation.review' && domain ? '核对'+domain : Object.hasOwn(TOOL_PHASES, tool) ? TOOL_PHASES[tool].replace(/^正在/,'') :
    /^[a-z][a-z0-9_.]{1,60}$/.test(tool) ? tool : '本地操作';
  if (status !== 'ok') {
    const reason = [s.reason, s.detail].find((value): value is string =>
      typeof value === 'string' && value.length <= 1024 && /[\u3400-\u9fff]/.test(value));
    const note = reason && (reason.length > 48 ? reason.slice(0, 48) + '…' : reason);
    return {kind,title,attention:true,note,status:status==='rejected'?'未通过校验':status==='error'?'执行失败':
      status==='skipped'?'已跳过':status==='cancelled'?'已取消':'未完成'};
  }
  const item:WorkItem = {kind,title,status:'完成'};
  if (tool==='workspace.current') {
    const count = quantity(s,'sample_count','张');
    if (count) item.note = count+(s.truncated?'（分页）':'');
  } else if (tool==='datasets.import') item.note = quantity(s,'dataset_count','张');
  else if (tool==='experiments.sampling_presentation') {
    item.note=[quantity(s,'images','张'),quantity(s,'regions','个区域')].filter(Boolean).join(' · ');
    item.status=s.missing?'待补充':'待确认';
  } else if (tool==='annotations.prepare_batch') {
    const batch = parseBatchSummary(s);
    item.status = s.status==='accepted'?'已受理':batchBusinessLabel(batch);
    item.attention = batch?.status!=='ready' && s.status!=='accepted';
  } else if (tool==='preprocess.run_batch'||tool==='preprocess.draft_execute') {
    const result = preprocessingBusiness(s);
    item.status = result.label;
    item.attention = !result.complete;
  } else if (tool==='experiments.input_inspect' && s.available===false) {
    item.status='输入未识别'; item.attention=true;
  } else if (tool==='experiments.draft_get' && s.status==='needs_input') {
    item.status='草稿待补充'; item.attention=true;
  } else if (kind==='review') {
    const unit = s.kind==='labels'||tool.startsWith('labels.')?'个标签':s.kind==='mapping'?'个文件夹':'张';
    const facts = [quantity(s,'total',unit) ?? quantity(s,'review_images','张')];
    if (s.kind==='automatic') {
      if (s.failed) facts.push(quantity(s,'failed','张失败'));
      if (s.empty) facts.push(quantity(s,'empty','张无目标'));
    }
    item.note = facts.filter(Boolean).join(' · ');
    const stage = s.stage ?? s.status;
    const stages:Record<string,string> = {preview:'待确认',queued:'已排队',running:'进行中',accepted:'已受理',
      submitted:'已提交',canceling:'取消中',canceled:'已取消',stopped:'已停止',
      failed:'执行失败',cancelled:'已取消',blocked:'待处理',partial:'部分完成',empty:'无结果',ready:'已就绪'};
    if (typeof stage==='string' && Object.hasOwn(stages,stage)) {
      item.status = stages[stage];
      item.attention = ['failed','blocked','partial','empty'].includes(stage);
    }
  } else {
    const revision = s.draft_revision ?? s.revision;
    if (typeof revision==='number') item.note = '修订 '+revision;
  }
  return item;
}

export function workByReply(entries:ChatEntry[]) {
  const replies = new Map<number,Trace>();
  let trace:Trace = {items:[]};
  let requestId:string|undefined;
  for (const [index,entry] of entries.entries()) {
    if (entry.event==='user'||(entry.requestId && requestId && entry.requestId!==requestId)) {
      trace = {items:[],started:entry.event==='user'?entry.at:undefined};
      requestId = entry.requestId ?? undefined;
    }
    requestId ??= entry.requestId ?? undefined;
    if (entry.event==='user'||entry.event==='workspace'||entry.event==='progress') continue;
    if ('model_activity' in entry.data && entry.data.model_activity === true) {
      const previous = trace.items.at(-1);
      trace.items.push({kind:'model', title: !previous?'分析请求':previous.attention?'核对异常与下一步':'分析执行结果'});
    }
    if (entry.event==='step') {
      trace.items.push(toolItem(entry.data));
      continue;
    }
    if (entry.event==='done' && entry.data.data_intake) {
      const intake=entry.data.data_intake;
      if (intake.stage==='labels' && intake.labels?.length)
        trace.items.push({kind:'review',title:'核对标签',note:intake.labels.length+' 个',status:'待确认'});
      else if (intake.stage==='imported' && intake.imported_count>0 && !trace.items.length)
        trace.items.push({kind:'files',title:'核对导入批次',note:intake.imported_count+' 张'});
    }
    if (entry.at && trace.started && entry.at>=trace.started) trace.elapsed=entry.at-trace.started;
    if (trace.items.length || trace.elapsed) replies.set(index,trace);
    trace={items:[]};
    requestId=undefined;
  }
  return {replies,tail:trace};
}

export function displayTime(ms:number) {
  const seconds = Math.floor(ms/1000);
  if (seconds<1) return '不到 1 秒';
  return seconds<60 ? seconds+' 秒' : Math.floor(seconds/60)+' 分 '+seconds%60+' 秒';
}
