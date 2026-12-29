import {schemaValues, type PromptSchema} from './operator-prompt-types';
import type {AssistantSession} from './useSession';
import {reviewLinks} from './ProjectWelcome';

export const destinations={
  data:'打开数据', annotation:'打开标注', tables:'查看光谱表', train:'选择训练数据',
  training:'查看训练方案', recipe:'打开配方', regression:'查看回归方案',
  study:'查看寻优方案', inference:'查看推理方案', history:'查询历史实验',
  results:'查看项目结果', ledger:'查看实验台账', context:'查看上下文',
  workbench:'打开工作台', search:'检索数据', settings:'打开设置', sampling:'查看采样卡',
} as const;
export type Destination=keyof typeof destinations;
export const pages={annotation:'s05',workbench:'s02',ledger:'s09',search:'s10',settings:'s11'} as const;
type Policy={destination:Destination|null;tools:string[];model:boolean;confirm:boolean};
export type Variant=Policy & {
  canonical_id:string; adapter:string; registration:string; implementation_version:string; selector:Record<string,unknown>;
  scene:string; path:string; requires:string; schema:PromptSchema; principle:string;
  fit:string; output:string; checks:string[]; reasons:string[]; note:string;
};
export type Entry={id:string;group:string;title:string;summary:string} & (
  {variants:Variant[]} | (Policy & {task?:'classification'|'regression';schema?:PromptSchema;version?:number;requires?:string;parameter_source?:string})
);
export type Catalog={version:1;authority:'advisory_only';groups:string[];items:Entry[]};
export const filters=['全部','当前可用','AI 可用','本机直达','收藏'] as const;
export type Filter=typeof filters[number];

export function sceneName(v:Variant){
  const selector=Object.entries(v.selector).map(([key,value])=>key==='derivative'?value+' 阶':String(value));
  return [v.scene,...selector].join(' · ');
}
export function variantId(v:Variant){
  return JSON.stringify([v.canonical_id,v.adapter,v.implementation_version,v.selector]);
}
function normalize(text:string){return text.toLowerCase().replace(/[\s_·-]/g,'');}
export function matches(item:Entry,query:string){
  const extra='variants' in item?item.variants.flatMap(v=>[v.registration,sceneName(v),...v.tools]):item.tools;
  const index=normalize([item.id,item.title,item.summary,item.group,...extra].join(' '));
  return query.trim().split(/\s+/).every(term=>index.includes(normalize(term)));
}
export function contextOf(session:AssistantSession){
  const project=!!session.projectId;
  const current=project && !!session.active && session.active.project_id===session.projectId
    && session.active.id===session.activeSessionId;
  const workflow=current?session.active?.workflow_state:undefined;
  const draft=workflow?.training_draft;
  const image=session.records.find(r=>r.id===session.workspace?.cube_id&&(!('available' in r)||r.available));
  const tables=session.projects?.find(p=>p.id===session.projectId)?.table_count;
  const recommended=draft?.active?'experiments.pipeline':image?'preprocess.image_run':
    workflow?.stage==='csv_imported'?'csv.preprocess':null;
  const blocked=!session.enabled||session.loading||session.annotationLocked||session.bandApplying||
    session.chatScope||session.state.busy||session.state.pending||session.sessionControlsDisabled&&project;
  return {project,current,draft,image,tables,recommended,links:reviewLinks(session),blocked:!!blocked,
    sampling:workflow?.sampling==='review'&&session.canSend,hasRecords:session.records.length>0};
}
export type Context=ReturnType<typeof contextOf>;

// These are page links, never permissions to apply an operator or call an agent tool.
export function availability(policy:Policy,context:Context,task?:string){
  const {project,current,draft,image,tables,links,blocked}=context;
  const dest=policy.destination;
  const status=(reason:string,link:Destination|null=null,ready=false)=>({reason,link,ready});
  if(!dest||!Object.hasOwn(destinations,dest))return status('当前仅供查看');
  if(blocked)return status('请先完成当前操作或等待会话就绪');
  if(!project&&!['workbench','settings'].includes(dest))return status('需选择项目','workbench');
  if(dest==='sampling'&&!context.sampling)return status('需已有采样卡',context.hasRecords?'annotation':'data');
  if(['history','regression','recipe'].includes(dest)&&!current)
    return status('需打开已有对话',dest==='history'?'results':null);
  if(dest==='training'||dest==='study'||dest==='inference'){
    if(!links.includes(dest)){
      if(dest==='inference')return status('需建立推理方案','results');
      if(dest==='study')return status('需准备寻优方案',links.includes('training')?'training':null);
      if(draft?.active)return status('当前草稿暂不可编辑');
      return status('需建立训练草稿',tables?'tables':context.hasRecords?'train':'data');
    }
    if(task&&draft?.task_type!==task)return status('当前草稿任务类型不匹配','training');
  }
  if(dest==='recipe'&&!image)return status('需选择图像','recipe');
  if(dest==='train'&&!context.hasRecords)return status('需选择训练数据',tables?'tables':'data');
  if(dest==='annotation'&&!context.hasRecords)return status('需导入图像','data');
  return status(policy.confirm?'需确认 · 可查阅':'可打开',dest,true);
}
export function optionState(item:Entry,ctx:Context){
  const options='variants' in item?item.variants:[item];
  const states=options.map(p=>availability(p,ctx,'task' in item?item.task:undefined));
  const reasons=new Set(states.map(s=>s.reason));
  return {ai:options.some(p=>p.model),direct:states.some((s,index)=>s.link&&s.link===options[index].destination),ready:states.some(s=>s.ready),
    reason:reasons.size>1?'选择场景':states[0]?.reason??'当前仅供查看'};
}
export function sections(catalog:Catalog,ctx:Context,query:string,filter:Filter,stars:string[],recent:string[]){
  const items=catalog.items.filter(item=>{
    if(!matches(item,query))return false;
    const info=optionState(item,ctx);
    switch(filter){
      case '收藏':return stars.includes(item.id);
      case 'AI 可用':return info.ai;
      case '本机直达':return info.direct;
      case '当前可用':return info.ready;
      default:return true;
    }
  });
  const groups=new Map<string,Entry[]>();
  const seen=new Set<string>();
  function add(group:string,rows:Entry[]){
    const unique=rows.filter(row=>!seen.has(row.id));
    if(unique.length)groups.set(group,unique);
    unique.forEach(row=>seen.add(row.id));
  }
  if(!query.trim()&&filter==='全部'){
    const suggested=items.filter(i=>'variants' in i?i.variants.some(v=>v.path===ctx.recommended&&v.destination)
      :i.task?!!ctx.draft?.active&&i.task===ctx.draft.task_type:
      ctx.project?i.destination==='data'&&!ctx.hasRecords||i.destination==='inference'&&ctx.links.includes('inference')
        ||i.destination==='study'&&ctx.links.includes('study'):i.destination==='workbench');
    add('当前推荐',suggested.slice(0,3));
    add('最近使用',recent.flatMap(id=>items.filter(i=>i.id===id)));
  }
  for(const group of catalog.groups)add(group,items.filter(i=>i.group===group));
  return groups;
}
export function intent(item:Entry,selected?:Variant,configured?:Record<string,string>){
  if('variants' in item&&(!selected||!item.variants.includes(selected)||!selected.destination))return '';
  const scene=selected?sceneName(selected):'task' in item&&item.task?(item.task==='regression'?'实验回归':'实验分类'):'';
  const schema=selected?.schema??('task' in item?item.schema:undefined);
  const fields=configured??(schema?schemaValues(schema,selected?.selector??{}):{});
  const params=Object.entries(fields).filter(([key,v])=>!['op','kind'].includes(key)&&v&&v!=='null')
    .map(([key,v])=>key+'='+v).join('，');
  return '请说明'+(scene?'在「'+scene+'」中使用':'')+item.title+'的适用条件和步骤'+
    (params?'（参考参数 '+params+'）':'')+'，先不要执行。';
}
export function fillIntent(session:AssistantSession,line:string,onFill:(text:string)=>void){
  if(!session.canSend||contextOf(session).blocked||!session.isCurrentEpoch(session.selectionEpoch))return;
  const previous=session.content;
  if(!line||previous.split('\n').at(-1)===line)return;
  const prompt=previous+(previous&&!previous.endsWith('\n')?'\n':'')+line;
  onFill(prompt);
  return {previous,prompt};
}
