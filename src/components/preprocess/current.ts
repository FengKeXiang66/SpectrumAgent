import { invoke } from '@tauri-apps/api/core';
import type { Pipeline, PreprocessRun } from './types';

export type CurrentMember = { cube_id: string; annotation_id: string | null; run_id: string | null;
  recipe_id: string | null; recipe_input_id?: string; status: 'ready' | 'need_annotation' | 'need_preprocess' };
export type CurrentRecipe = { id: string; code: string; name: string; description: string | null; builtin: number; pipeline: Pipeline };
export type CurrentState = { members: CurrentMember[]; recipes: CurrentRecipe[] };
export type ImpactSummary = {
  count:number; coverage:'complete'|'partial'|'unknown'; truncated:boolean; notes:string[]; guidance:string;
  items:Array<{ name:string; state:string; label:string; status:string|null; availability:string; coverage:string;
    causes:Array<{reason:string; next_step:string; direct:boolean}>; more_reasons:boolean }>;
};
type ImpactRequest = {project_id:string; session_id?:string; id:string; mode?:'history'|'preview'} & (
  {kind:'annotation';revision:number;projected?:boolean} | {kind:'recipe';pipeline?:Pipeline} | {kind:'target';value?:number});
type ImpactResponse = {project_id:string; id:string; revision:number|null; impact:ImpactSummary};
export const currentWorkspace = {
  impact: async (body:ImpactRequest) => {
    const result = await invoke<ImpactResponse>('preprocess_forward',{request:{op:'current_impact',body}});
    if(result.project_id!==body.project_id || result.id!==body.id ||
        (body.kind==='annotation' && result.revision!==body.revision)) throw Error('影响预览范围已改变');
    return result.impact;
  },
  state: () => invoke<CurrentState>('preprocess_forward', { request: { op: 'current_state' } }),
  saveRecipe: (id: string, pipeline: Pipeline) => invoke<CurrentState>('preprocess_forward', {
    request: { op: 'save_current_recipe', id, body: { pipeline } } }),
  process: (dataset_id: string, recipe_id: string) => invoke<PreprocessRun>('preprocess_forward', {
    request: { op: 'run_current', dataset_id, recipe_id } }),
};
