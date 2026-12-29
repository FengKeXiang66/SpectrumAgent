import { invoke } from '@tauri-apps/api/core';
import type { Catalog } from '../assistant/sidebar-catalog';
import type { BinaryArtifact, PreprocessRun, Recipe, RecipeBody, Report, RunSummary } from './types';
import type { ExportFilename, ExportManifest } from './export-types';

export type ExportOptions = { scope?: 'full_cube' | 'table'; format?: 'envi' | 'csv' | 'npz' | 'mat'; precision?: 'float64' | 'float32_lossy' };
export type ExportResult = { export_id: string; scope: 'table' | 'full_cube'; format: string };

import type {OperatorAction, IssuedAction, ActionReceipt, TransformStep, PlanVariant} from './operator-action-types';
export type Proposal={plan_id:string;plan_revision:number;inputs:[{cube_id:string;annotation_version_id:string}]} & (
  {kind:'operator_add_to_plan';steps:TransformStep[];insert_at:number} |
  {kind:'operator_execute_once';variant:PlanVariant} |
  {kind:'operator_compare_plans';variants:PlanVariant[];split_id:null;seed:number});
export type Receipt=Pick<ActionReceipt,'receipt_id'|'project_id'|'session_id'|'card_id'|'kind'|'status'|'task_id'|'plan_revision'> & {
  members:(Pick<ActionReceipt['members'][number],'member_id'|'variant_id'|'status'|'run_id'> & {snr_mean:number|null;code:string|null})[];
};
type Request = {op:'operator_issue';session_id:string;request_id:string;body:Proposal}
  | {op:'operator_submit';session_id:string;body:OperatorAction}
  | {op:'operator_card'|'operator_by_card'|'operator_task'|'operator_receipt';session_id:string;id:string}
  | { op: 'sidebar_catalog' } | { op: 'export'; run_id: string } & ExportOptions | { op: 'create_recipe'; body: RecipeBody } | { op: 'submit'; submission_ref: string; request: Request }
  | { op: 'get_run'; id: string } | { op: 'list_runs'; dataset_id: string }
  | { op: 'get_artifact'; run_id: string; kind: 'report' | 'sample_spectra' | 'processed_cube' }
  | { op: 'download_export'; run_id: string; filename: 'processed_cube.img' | 'processed_cube.hdr' | 'export_manifest.json'; destination: string }
  | { op:'get_export'; export_id:string }
  | { op:'download_export_instance'; export_id:string; filename:ExportFilename; destination:string };
export function preprocessClient(send: <T>(command: string, args: {request: Request}) => Promise<T> = invoke) {
  const forward = <T>(request: Request) => send<T>('preprocess_forward', {request});
  function getArtifact(run: string, kind: 'report'): Promise<Report>;
  function getArtifact(run: string, kind: 'sample_spectra' | 'processed_cube'): Promise<BinaryArtifact>;
  function getArtifact(run: string, kind: 'report' | 'sample_spectra' | 'processed_cube'): Promise<Report | BinaryArtifact> {
    return forward({op:'get_artifact',run_id:run,kind});
  }
  return {
    issue: (session_id:string,body:Proposal,request_id:string)=>forward<IssuedAction>({op:'operator_issue',session_id,request_id,body}),
    submitAction: (session_id:string,body:OperatorAction)=>forward<Receipt>({op:'operator_submit',session_id,body}),
    card: (session_id:string,id:string)=>forward<IssuedAction>({op:'operator_card',session_id,id}),
    byCard: (session_id:string,id:string)=>forward<Receipt>({op:'operator_by_card',session_id,id}),
    receipt: (session_id:string,id:string)=>forward<Receipt>({op:'operator_receipt',session_id,id}),
    task: (session_id:string,id:string)=>forward<Receipt>({op:'operator_task',session_id,id}),
    sidebarCatalog: () => forward<Catalog>({op:'sidebar_catalog'}),
    createRecipe: (body: RecipeBody) => forward<Recipe>({op:'submit',submission_ref:crypto.randomUUID(),request:{op:'create_recipe',body}}),
    listRuns: (dataset_id: string) => forward<RunSummary[]>({op:'list_runs',dataset_id}),
    getRun: (id: string) => forward<PreprocessRun>({op:'get_run',id}),
    getArtifact,
    exportRun: (run_id: string, options: ExportOptions = {}) => forward<ExportResult>({op:'export', run_id, ...options}),
    getExport: (export_id:string) => forward<ExportManifest>({op:'get_export',export_id}),
    downloadExportInstance: (export_id:string,filename:ExportFilename,destination:string) =>
      forward<{saved:boolean;bytes:number}>({op:'download_export_instance',export_id,filename,destination}),
    downloadExport: (run_id: string, filename: 'processed_cube.img' | 'processed_cube.hdr' | 'export_manifest.json', destination: string) =>
      forward<{saved:boolean;bytes:number}>({op:'download_export',run_id,filename,destination}),
  };
}
export const preprocessing = preprocessClient();
