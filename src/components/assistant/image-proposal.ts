import type {Step} from '../preprocess/types';
import type {IssuedAction,TransformStep} from '../preprocess/operator-action-types';
import type {Proposal,Receipt} from '../preprocess/api';
import type {Catalog,Variant} from './sidebar-catalog';
import type {EditorState} from './preprocessing-form';
import type {Values} from './tool-parameters';

export const actions={
  operator_add_to_plan:'加入方案',
  operator_execute_once:'执行一次（保存结果）',
  operator_compare_plans:'比较方案（保存结果）'
} as const;
export type Target={draft:EditorState;source:Proposal['inputs'][0]};
export function compile(catalog:Catalog,target:Target,variant:Variant,params:Values){
  const {draft,source}=target;
  const previous=draft.steps as Step[];
  const op=variant.adapter.slice(variant.path.length+1);
  const step={op,version:Number(variant.implementation_version),params};
  const same=previous.some(s=>s.op===op&&s.version===step.version&&
    Object.entries(params).every(([k,v])=>(s.params[k]??variant.schema.properties?.[k]?.default)===v));
  const chain=same?previous:[...previous,step];
  const available=catalog.items.flatMap(i=>'variants' in i?i.variants:[]).filter(v=>v.path==='preprocess.image_run');
  function transform(s:Step):TransformStep{
    const found=available.find(v=>v.adapter===v.path+'.'+s.op&&v.implementation_version===String(s.version)
      &&Object.entries(v.selector).every(([key,value])=>s.params[key]===value));
    if(!found)throw Error('当前步骤没有匹配的影像实现，请到配方页核对。');
    const {adapter,implementation_version,canonical_id}=found;
    return {operation:{adapter,implementation_version,canonical_id},params:s.params,
      fit_state:['pca','ica','mnf'].includes(s.op)||s.op==='standardize'&&['standard','minmax'].includes(String(s.params.method))?'unfitted':'not_required',
      fitted_state_ref:null,fitted_state_sha256:null};
  }
  function proposal(kind:Proposal['kind']):Proposal{
    if(!draft.draft_id||draft.revision==null||same&&kind==='operator_add_to_plan')throw Error();
    const base={plan_id:draft.draft_id,plan_revision:draft.revision,inputs:[source] as Proposal['inputs']};
    if(kind==='operator_add_to_plan')return {...base,kind,steps:[transform(step)],insert_at:previous.length};
    const processed={variant_id:'processed',baseline:false,recipe_version_id:null,steps:chain.map(transform)};
    if(kind==='operator_execute_once')return {...base,kind,variant:processed};
    return {...base,kind,split_id:null,seed:0,variants:[
      {variant_id:'baseline',baseline:true,recipe_version_id:null,steps:[]},processed]};
  }
  return {same,chain,proposal};
}
export function checkCard(issued:IssuedAction,p:Proposal,project:string,sid:string){
  const {card,action}=issued;
  if(card.session_id!==sid||card.project_id!==project||card.card_id!==action.card_id||
     card.idempotency_key!==action.idempotency_key||action.plan_id!==p.plan_id||
     action.plan_revision!==p.plan_revision||action.kind!==p.kind||action.inputs.length!==1||
     action.inputs[0].resource_id!==p.inputs[0].cube_id||Date.now()>=card.expires_at_ms)throw Error();
  // The engine may fill missing defaults. Every submitted field must survive.
  function matches(a:unknown,b:unknown):boolean{
    if(Array.isArray(a))return Array.isArray(b)&&a.length===b.length&&a.every((v,i)=>matches(v,b[i]));
    if(a&&typeof a==='object')return !!b&&typeof b==='object'&&Object.entries(a).every(([k,v])=>matches(v,(b as Values)[k]));
    return a===b;
  }
  const {inputs:_,...request}=p;
  if(!matches(request,action))throw Error();
}
export function checkReceipt(r:Receipt,project:string,sid:string,card:string){
  if(r.project_id!==project||r.session_id!==sid||r.card_id!==card||!Object.hasOwn(actions,r.kind))throw Error();
  const add=r.kind==='operator_add_to_plan';
  if(add?(r.task_id!==null||r.members.length!==0):(!r.task_id||r.members.length!==(r.kind==='operator_execute_once'?1:2)))throw Error();
  if(r.status==='succeeded'&&r.members.some(m=>m.status!=='succeeded'||!m.run_id))throw Error();
  return r;
}
