import type { OperationIdentity } from '../preprocess/operator-action-types';
export type PromptReference = {prompt_id:string;verification_id:string};
export type PromptPurpose = 'add_to_plan'|'execute_once'|'compare_plans';
export type PromptSchema = {type?:string;title?:string;default?:unknown;enum?:unknown[];const?:unknown;anyOf?:PromptSchema[];properties?:Record<string,PromptSchema>;required?:string[]};
export type PromptOperator = {op:string;version:number;adapter:string;identity:OperationIdentity;selector:Record<string,unknown>;
  params_schema:PromptSchema;semantics:{mathematics:string;fit_scope:string;b01:string};template_available:boolean;template_reason:string;
  capabilities:Record<'plan'|'execute',{available:boolean;applicable:boolean|null;reasons:string[];pending:string[]}>};
export type PromptOptions = {template_version:string;purposes:PromptPurpose[];operators:PromptOperator[];source:{cube_id:string;annotation_version_id:string}|null};
export type PromptRecord = {prompt_id:string;text:string;verified:boolean;verification_id:string|null;original:Record<string,unknown>;
  final_definition:Record<string,unknown>|null;differences:{field:string;before:unknown;after:unknown}[];
  semantics:PromptOperator['semantics'];conditions:Record<string,unknown>;schema:PromptSchema};
export type PromptPreview = {cube_id:string;annotation_version_id:string;adapter:string;op:string;version:number;params:Record<string,unknown>;purpose:PromptPurpose};

// Populate only defaults supplied by the shared server schema. Required fields stay blank.
export function schemaValues(schema:PromptSchema, selector:Record<string,unknown>):Record<string,string> {
  return Object.fromEntries(Object.entries(schema.properties??{}).map(([key,field])=>[key,
    JSON.stringify(key in selector?selector[key]:'default' in field?field.default:field.const)??'']));
}
export function fieldValues(fields:Record<string,string>):Record<string,unknown> {
  return Object.fromEntries(Object.entries(fields).filter(([,value])=>value.trim()).map(([key,value])=>[key,JSON.parse(value)]));
}
