import {invoke} from '@tauri-apps/api/core';
import type {SpectralTable} from './spectral-table-api';

export const extractionMethods = {
  specified_pixels:'指定像元',region_center:'区域中心像元',stride:'步长采样',
  region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值',
} as const;
export type ExtractionMethod=keyof typeof extractionMethods;
export type ExtractionInput={cube_id:string;display_name:string;annotation_version_id:string|null;saved_at?:string};
type FieldValue={field:string;label:string;value:unknown;verification:string;source?:string};
export type ExtractionReview={operation_ref:string;session_id?:string;method?:ExtractionMethod;inputs?:ExtractionInput[];
  review_token?:string|null;draft_token?:string;draft?:{draft_id:string;revision:number;status:string;question:string;
    fields:FieldValue[];issues:{field:string;label:string;message:string;category:string}[];
    proposal:{field:string;label:string;action:string;value?:unknown}[]};
  task?:{task_id:string;status:string;result?:unknown;error?:{detail?:string;error?:string;type?:string}};dataset?:SpectralTable|null};
export type ExtractionAction='methods'|'inputs'|'current'|'prepare'|'execute'|'review'|'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft';
export const extractions={call:<T>(action:ExtractionAction,body?:Record<string,unknown>)=>
  invoke<T>('agent_forward',{request:{op:'extractions',action,...(body?{body}:{})}})};
export function extractionPrompt(method:ExtractionMethod){
  const verb={specified_pixels:'按我指定的原图坐标顺序提取有效像元光谱',region_center:'提取各区域中心实际像元的光谱',
    stride:'按固定步长提取有效区域内的像元光谱',region_mean:'提取各区域的均值光谱',region_median:'提取各区域的中位数光谱',
    eroded_mean:'腐蚀各有效区域后提取均值光谱'}[method];
  return `请从所选源影像的已保存标注${verb}，保留标注分类标签，分组未知，保存为 CSV。缺少必要参数或批次信息时请询问我。`;
}
export function boundExtractionAnswer(text:string,draft:{draft_id:string;revision:number}){
  return `草稿 ${draft.draft_id} 修订 ${draft.revision}：${text}`;
}

// Only a completed resource rejection with a successful empty readback proves
// that the selection can be edited. Transport/identity failures remain unknown.
export async function rejectedPreparationIsUnbound(error:unknown,readCurrent:()=>Promise<{current:unknown|null}>):Promise<boolean>{
  if(!error||typeof error!=='object'||!('error' in error)||error.error!=='EXTRACTION_RESOURCE_LIMIT')return false;
  try{return (await readCurrent()).current===null;}catch{return false;}
}
export function extractionValue(value:unknown):string {
  if(value===null||value===undefined)return '未知／空';
  if(typeof value==='boolean')return value?'是':'否';
  if(typeof value==='object')return Array.isArray(value)?value.map(extractionValue).join('；'):Object.entries(value).map(([k,v])=>`${k}：${extractionValue(v)}`).join('；');
  const names:Record<string,string>={...extractionMethods,classification:'分类标签',regression:'回归值',none:'无目标',unknown:'未知',source:'按来源',batch:'按采集批次',preserve:'保留原值',float64:'float64',float32_lossy:'显式 float32 有损',disabled:'关闭',enabled:'启用'};
  return names[String(value)]??String(value);
}

// Synchronous gates also protect the interval before React commits disabled.
export class ExtractionGate {
  private serial=0;private flight:number|null=null;
  invalidate(){this.serial++;this.flight=null;}
  begin(){if(this.flight!==null)return null;this.flight=++this.serial;return this.flight;}
  current(ticket:number){return ticket===this.serial;}
  finish(ticket:number){if(this.flight===ticket)this.flight=null;}
}
