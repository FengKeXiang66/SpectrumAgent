import { invoke } from '@tauri-apps/api/core';
import type {Project} from '../assistant/api';

export type ResultKind = 'experiment'|'experiment_task'|'study'|'inference'|'extraction'|'legacy_model';
export type Category = 'training'|'study'|'inference'|'extraction';
export type ResultRef = {kind: ResultKind; id: string};
export type ProjectResult = ResultRef & {key:string; category:Category; name:string; status:string; created_at:string;
  session_id:string|null; session_title:string; session_archived:boolean; parent_id?:string; phase?:string|null;
  metrics?:Record<string,number|null>; model?:string|null; protocol?:string};
export type ProjectResultPage = {single_active?:ResultRef|null;active_statuses?:Record<string,number>;model_count?:number;
  project_id:string; items:ProjectResult[]; total:number; offset:number; limit:number;
  counts:{total:number;succeeded:number;active:number;attention:number}; categories:Partial<Record<Category,number>>};
export type ResultDetail = {project_id:string; item:ProjectResult; data:unknown; impact?:import('../preprocess/current').ImpactSummary};
export type ResultQuery = {offset?:number;limit?:number;category?:Category;status?:string;search?:string};
export type ProjectOverview = Project & {model_count:number|null;active_count:number|null;attention_count:number|null;updated_at:string;error:string|null};
export type ProjectsOverview = {projects:ProjectOverview[];current_project_id:string|null};
export const categoryNames:Record<Category,string>={training:'模型训练',study:'自动寻优',inference:'新数据推理',extraction:'光谱提取'};
export const statusNames:Record<string,string>={succeeded:'已完成',running:'运行中',queued:'排队中',registered:'待执行',failed:'失败',
  cancelled:'已取消',interrupted:'已中断',unreadable:'不可读',needs_reconciliation:'待核对'};
export const resultTime=(value:string)=>value?new Date(value).toLocaleString():'时间未知';
const call=<T>(request:Record<string,unknown>)=>invoke<T>('agent_forward',{request});
export const projectResults={
  overview:()=>call<ProjectsOverview>({op:'projects_overview'}),
  list:(project_id:string,query:ResultQuery={})=>call<ProjectResultPage>({op:'project_results',project_id,...query}),
  detail:(project_id:string,ref:ResultRef)=>call<ResultDetail>({op:'project_result',project_id,...ref}),
  plot:(project_id:string,id:string,name:string,kind:'experiment'|'inference'='experiment')=>call<{name:string;png_base64:string}>({op:'project_result_plot',project_id,kind,id,name}),
};
