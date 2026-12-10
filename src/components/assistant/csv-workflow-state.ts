import type {WorkflowMode, WorkflowReview} from './csv-workflow';

export const workflowNames:Record<WorkflowMode,string>={chat:'普通对话',extraction:'光谱提取',csv:'CSV 预处理',modeling:'CSV 建模'};

// Each backend keeps its own current operation. An unfinished earlier step
// must survive restoration even when a later step has an older saved result.
export function restoredWorkflowBinding(reviews:{mode:Exclude<WorkflowMode,'chat'>;review:WorkflowReview|null}[]){
  const available=reviews.filter((r):r is {mode:Exclude<WorkflowMode,'chat'>;review:WorkflowReview}=>!!r.review&&r.review.draft?.status!=='cancelled');
  return available.find(({review:r})=>!['succeeded','failed'].includes(r.task?.status??''))??available[0]??null;
}

type Facts={sources?:unknown[];extraction?:unknown;spatial?:{source_shapes?:Record<string,unknown>;rows?:(number|null)[]};
  rows:{sample_ids:(string|null)[]}};
export function independentRowsReason(facts:Facts|null):string {
  if(!facts)return '读取 CSV 元数据后才能核对是否适用逐行划分。';
  const samples=facts.rows.sample_ids.filter(s=>s!==null);
  if(facts.sources?.length||facts.extraction||Object.keys(facts.spatial?.source_shapes??{}).length||facts.spatial?.rows?.some(v=>v!==null))
    return '该 CSV 含影像来源，不能使用逐行独立划分；请按来源分组，或补全实物样品映射后按样品分组。';
  if(new Set(samples).size!==samples.length)return '该 CSV 存在重复实物样品，不能使用逐行独立划分。';
  return '';
}

export function workflowNextStep({mode,binding,dirty,inputDirty,textDirty,hasText,uncertain,groupingReason}: {
  mode:WorkflowMode;binding:{mode:Exclude<WorkflowMode,'chat'>;review:WorkflowReview}|null;
  dirty:boolean;inputDirty:boolean;textDirty:boolean;hasText:boolean;uncertain:boolean;groupingReason?:string;
}):{title:string;note:string;resume?:boolean} {
  if(!binding)return {title:'下一步：选择输入与处理方式',note:'在右侧选择输入和方法，将需求填入下方对话框后发送。'};
  const r=binding.review,name=workflowNames[binding.mode];
  if(uncertain||r.task&&!['succeeded','failed'].includes(r.task.status))return {title:'下一步：查看原任务',note:'任务已提交或响应尚未确认，请查询原任务状态。'};
  if(r.task)return {title:r.task.status==='succeeded'?'本步已完成':'本步执行失败',note:r.task.status==='succeeded'?'在下方查看结果，使用结果继续下一步。':'查看原任务错误后再决定后续操作。'};
  if(mode!==binding.mode)return {title:`当前仍有${name}配置待完成`,note:`新的处理请求尚未绑定。可返回继续${name}，或明确放弃未执行配置后建立新配置。`,resume:true};
  if(inputDirty)return {title:'输入或提取方法已更换',note:'可返回原配置继续；要使用新输入，请先放弃原未执行配置，再发送当前需求。',resume:true};
  if(dirty||hasText)return {title:'下一步：发送下方的补充或修改',note:'修改会整理为当前配置的待接受更新，无需取消重建。'};
  if(textDirty)return {title:'下一步：重新核验当前配置',note:'输入框的文字已清除，请点击“重新核验当前配置”恢复当前配置的审阅状态。'};
  if(groupingReason)return {title:'下一步：核对适用的分组方式',note:groupingReason};
  if(r.input_error)return {title:'下一步：修正输入或划分问题',note:'下方保留实际核验原因，修正相关配置后再继续。'};
  if(r.draft?.proposal.length||r.draft?.fields.some(f=>f.verification==='proposed'))return {title:'下一步：接受本轮参数更新',note:'核对下方“本轮待接受更新”，然后点击“接受以上回答与建议”。接受参数后才会核验配置，不会开始计算。'};
  if(r.draft?.status==='ready'&&r.review_token)return {title:binding.mode==='modeling'?'下一步：核对划分并开始训练':'下一步：执行并保存 CSV',note:binding.mode==='modeling'?'查看实际训练／测试划分，确认后点击“明确训练并保存模型与评价”。':'参数已完整，点击“明确执行并保存新 CSV”。'};
  return {title:'下一步：补充下方列出的信息',note:'只需回答仍缺少的内容；已有参数会保留。'};
}
