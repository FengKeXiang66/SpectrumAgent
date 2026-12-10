import type {PipelineStage} from './workflow-guide';
import type {UiAction} from './ui-actions';
import type {SearchChain} from './csv-modeling-api';

export type PipelineProgress={version:1;stage:Exclude<PipelineStage,'unknown'>;tableId?:string;csvTableId?:string;preprocessing?:'unchanged'|'processed'|'search';preprocessingCandidates?:SearchChain[]};
const stages=['import','annotation','extraction','csv','preprocessing','modeling','results'];
const key=(projectId:string,sessionId:string)=>`spectrumagent.pipeline.1:${projectId}:${sessionId}`;

// A navigation checkpoint is never an execution grant. Every calculation still
// needs its original server draft, review token and explicit commit action.
export function readPipelineProgress(storage:Pick<Storage,'getItem'>,projectId:string,sessionId:string):PipelineProgress|null {
  const raw=storage.getItem(key(projectId,sessionId));if(!raw)return null;
  const value=JSON.parse(raw);
  if(value?.version!==1||!stages.includes(value.stage)||['tableId','csvTableId'].some(k=>value[k]!==undefined&&typeof value[k]!=='string')||
    value.preprocessing!==undefined&&!['unchanged','processed','search'].includes(value.preprocessing)||
    value.preprocessingCandidates!==undefined&&(!Array.isArray(value.preprocessingCandidates)||value.stage!=='preprocessing'&&!value.preprocessingCandidates.length||value.preprocessingCandidates.some((c:unknown)=>!Array.isArray(c)||c.some((s:unknown)=>!s||typeof s!=='object'||!('op' in s)||!['snv','l2','savgol','absorbance','continuum','crop','resample'].includes(String(s.op))||!('params' in s)||!s.params||typeof s.params!=='object'||Array.isArray(s.params)))))throw Error('流程进度不可读，请核对原对话；不会回到前面的步骤。');
  return value;
}
export function savePipelineProgress(storage:Pick<Storage,'setItem'>,projectId:string,sessionId:string,previous:PipelineProgress|null,next:PipelineProgress){
  if(previous&&stages.indexOf(next.stage)<stages.indexOf(previous.stage))throw Error('本流程只能向下一步推进。');
  storage.setItem(key(projectId,sessionId),JSON.stringify(next));
  return next;
}

export function pipelineCardActionAllowed(stage:PipelineStage,action:UiAction){
  if(action.kind==='experiment_explain'||action.kind==='inference_view_latest'||action.kind==='intake_view_issues'||action.kind==='split_action'&&action.action==='view')return true;
  if(stage==='results'&&action.kind.startsWith('inference_'))return true;
  if(action.kind==='intake_start_training')return false;
  return ['import','annotation'].includes(stage)&&(action.kind.startsWith('intake_')||action.kind==='pairing_action'&&action.action!=='train');
}

export function csvHandoffIssue(metadata:{targets:{kind:string}}|null){
  if(!metadata)return '请先读取并核对 CSV 元数据。';
  return ['classification','regression'].includes(metadata.targets.kind)?'':'当前 CSV 没有分类标签或回归目标，无法完成后续建模。请在本步选择包含目标的 CSV。';
}
