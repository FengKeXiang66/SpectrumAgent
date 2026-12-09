import {createContext,useContext,useEffect,useRef,useState,type ReactNode} from 'react';
import type {AssistantSession} from './useSession';
import {extractions,extractionMethods,extractionPrompt,boundExtractionAnswer,ExtractionGate,type ExtractionMethod,type ExtractionInput,type ExtractionReview} from './extraction-api';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import {invoke} from '@tauri-apps/api/core';
import {requestError} from './sse';

export const csvOperators={snv:'SNV',l2:'L2 归一化',savgol:'SG 平滑／导数',absorbance:'吸光度',continuum:'连续统去除',crop:'波长裁剪',resample:'重采样'} as const;
export type CsvOp=keyof typeof csvOperators;
export type WorkflowMode='chat'|'extraction'|'csv';
type Step={op:CsvOp;params:Record<string,unknown>};
export function csvStepLabel(step:Step){return step.op==='savgol'&&typeof step.params.derivative==='number'?['SG 平滑','SG 一阶导数','SG 二阶导数'][step.params.derivative]??csvOperators.savgol:csvOperators[step.op];}
export type WorkflowReview=ExtractionReview & {input?:{table_id:string;csv_sha256:string;metadata_sha256:string;data_fingerprint:string};input_error?:unknown};
type Bound={mode:'extraction'|'csv';review:WorkflowReview};
type InputFacts={axis:{axis_kind:string;wavelengths:number[]|null;wavelength_unit:string|null};values:{quantity:string;stage:string;scale:number|null;offset:number|null}};
const processing={call:<T,>(action:string,body:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'csv_preprocessing',action,body}})};
type Controls={mode:WorkflowMode;setMode:(m:WorkflowMode)=>void;session:AssistantSession;sources:ExtractionInput[];selected:string[];select:(ids:string[])=>void;
  tables:SpectralTable[];tableId:string;selectTable:(id:string)=>void;method:ExtractionMethod;chooseMethod:(m:ExtractionMethod)=>string;
  steps:Step[];addStep:(op:CsvOp,derivative?:number)=>string;changeSteps:(s:Step[])=>void;prompt:()=>string;bound:Bound|null;busy:boolean;error:string;notice:string;
  dirty:boolean;uncertain:boolean;inputFacts:InputFacts|null;submit:()=>Promise<void>;action:(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft')=>Promise<void>;
  fresh:()=>void;useCsv:(id:string)=>void;refresh:()=>Promise<void>};
const Context=createContext<Controls|null>(null);
export function useCsvWorkflow(){const value=useContext(Context);if(!value)throw Error('CSV workflow scope missing');return value;}

export function CsvWorkflowProvider({session,children}:{session:AssistantSession;children:ReactNode}){
  const [mode,setModeState]=useState<WorkflowMode>('chat'),[sources,setSources]=useState<ExtractionInput[]>([]),[selected,setSelected]=useState<string[]>([]);
  const [tables,setTables]=useState<SpectralTable[]>([]),[tableId,setTableId]=useState(''),[method,setMethod]=useState<ExtractionMethod>('region_mean'),[steps,setSteps]=useState<Step[]>([]);
  const [bound,setBound]=useState<Bound|null>(null),[busy,setBusy]=useState(false),[dirty,setDirty]=useState(false),[uncertain,setUncertain]=useState(false);
  const [error,setError]=useState(''),[notice,setNotice]=useState('');
  const [inputFacts,setInputFacts]=useState<InputFacts|null>(null);
  const gate=useRef(new ExtractionGate()),owner=useRef(session),live=useRef(true),request=useRef({id:crypto.randomUUID(),fresh:false});owner.current=session;
  const api=(m:WorkflowMode)=>m==='csv'?processing:extractions;
  // A prepare with a lost response retains its exact body/key until current/query resolves it.
  const pendingPrepare=useRef<{mode:'extraction'|'csv';body:Record<string,unknown>}|null>(null);
  const lastMessage=useRef<string|null>(null);
  async function run(work:(sid:string,current:()=>boolean)=>Promise<void>){
    const ticket=gate.current.begin();if(ticket===null)return;
    const epoch=owner.current.currentEpoch();const current=()=>live.current&&gate.current.current(ticket)&&owner.current.isCurrentEpoch(epoch);
    setBusy(true);setError('');
    try{const sid=await owner.current.ensureSession();if(current())await work(sid,current);}
    catch(e){if(current())setError(requestError(e));}
    finally{gate.current.finish(ticket);if(current())setBusy(false);}
  }
  function remember(m:'extraction'|'csv',r:WorkflowReview){
    setBound({mode:m,review:r});setUncertain(false);
    if(r.dataset)window.dispatchEvent(new CustomEvent('spectrumagent:spectral-tables-changed',{detail:{projectId:owner.current.projectId,id:r.dataset.id}}));
  }
  async function load(sid:string,current:()=>boolean){
    const [options,list,a,b]=await Promise.all([
      extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid}),spectralTables.call<{tables:SpectralTable[]}>('list'),
      extractions.call<{current:WorkflowReview|null}>('current',{session_id:sid}),processing.call<{current:WorkflowReview|null}>('current',{session_id:sid})]);
    if(!current())return;
    setSources(options.inputs);setTables(list.tables);
    const m=b.current?'csv':a.current?'extraction':null,r=b.current??a.current;
    if(m&&r){remember(m,r);setModeState(m);setDirty(false);
      if(m==='csv'){setTableId(r.input?.table_id??'');restoreSteps(r);}
      else{setMethod(r.method??'region_mean');setSelected(r.inputs?.map(i=>i.cube_id)??[]);}
    }else{
      setSelected(options.inputs.filter(i=>i.cube_id===owner.current.workspace.cube_id&&i.annotation_version_id).map(i=>i.cube_id));
      setModeState(owner.current.workspace.cube_id?'extraction':'chat');
    }
  }
  function restoreSteps(r:WorkflowReview){
    const fields=r.draft?.fields??[];const order=fields.find(f=>f.field==='order')?.value;
    if(Array.isArray(order))setSteps(order.filter((op):op is CsvOp=>typeof op==='string'&&op in csvOperators).map((op,i)=>({op,params:Object.fromEntries(fields.filter(f=>f.field.startsWith(`s${i}_${op}_`)&&f.verification!=='stale'&&f.verification!=='proposed').map(f=>[f.field.slice(`s${i}_${op}_`.length),f.value]))})));
  }
  useEffect(()=>{live.current=true;return()=>{live.current=false;gate.current.invalidate();};},[]);
  useEffect(()=>{
    gate.current.invalidate();setBusy(false);setBound(null);setTables([]);setSources([]);setSelected([]);setTableId('');setSteps([]);setDirty(false);setUncertain(false);setError('');setNotice('');
    pendingPrepare.current=null;lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:false};
    if(session.enabled&&!session.loading)void run(load);
  },[session.projectId,session.selectionEpoch,session.enabled,session.loading]);
  useEffect(()=>{
    let active=true;const epoch=session.currentEpoch();
    const changed=(e:Event)=>{if((e as CustomEvent).detail?.projectId!==session.projectId)return;
      void spectralTables.call<{tables:SpectralTable[]}>('list').then(v=>{if(active&&session.isCurrentEpoch(epoch))setTables(v.tables);}).catch(e=>{if(active&&session.isCurrentEpoch(epoch))setError(requestError(e));});};
    window.addEventListener('spectrumagent:spectral-tables-changed',changed);return()=>{active=false;window.removeEventListener('spectrumagent:spectral-tables-changed',changed);};
  },[session.projectId,session.selectionEpoch]);
  useEffect(()=>{
    let active=true;const epoch=session.currentEpoch();setInputFacts(null);
    if(tableId&&session.enabled)void spectralTables.call<{metadata:InputFacts}>('read',{table_id:tableId}).then(v=>{
      if(active&&session.isCurrentEpoch(epoch))setInputFacts(v.metadata);
    }).catch(e=>{if(active&&session.isCurrentEpoch(epoch))setError(requestError(e));});
    return()=>{active=false;};
  },[tableId,session.projectId,session.selectionEpoch,session.enabled]);
  function edit(work:()=>void){
    if(busy)return;
    if(pendingPrepare.current){setError('准备响应尚未确认，请先刷新原配置，不能改变请求绑定。');return;}
    if(bound?.review.task&&['succeeded','failed'].includes(bound.review.task.status)){
      setBound(null);request.current={id:crypto.randomUUID(),fresh:true};
    }
    setDirty(true);setError('');lastMessage.current=null;work();
  }
  function setMode(m:WorkflowMode){if(busy)return;if(pendingPrepare.current){setError('请先刷新原准备请求，确认其状态。');return;}setModeState(m);setNotice(bound&&bound.mode!==m?'原草稿或任务已保留。新阶段发送前须明确取消未执行草稿；未决任务只能查询或核对。':'');}
  function prompt(){return mode==='extraction'?extractionPrompt(method):`请对所选 CSV 按以下顺序处理：${steps.map((s,i)=>`${i+1}. ${csvStepLabel(s)}`).join(' → ')}，保存为新的 CSV，不覆盖原数据。缺少参数请询问我。`;}
  function chooseMethod(m:ExtractionMethod){if(m!==method)edit(()=>setMethod(m));setMode('extraction');return extractionPrompt(m);}
  function addStep(op:CsvOp,derivative?:number){const next=[...steps,{op,params:derivative===undefined?{}:{derivative}}];edit(()=>{setSteps(next);setModeState('csv');});return `请对所选 CSV 按以下顺序处理：${next.map((s,i)=>`${i+1}. ${csvStepLabel(s)}`).join(' → ')}，缺少必要参数请询问我，保存为新 CSV。`;}
  async function submit(){
    if(!session.content.trim()||!session.canSend||session.state.pending)return;
    if(mode==='chat'){await run(async(_sid,current)=>{if(current())await owner.current.request({content:'切换到普通对话：'+owner.current.content});});return;}
    const text=session.content;const targetMode=mode;
    await run(async(sid,current)=>{
      let r=bound?.review;
      if(bound&&(bound.mode!==targetMode||dirty))throw Error('输入、方法或步骤已变化。请先明确取消原未执行草稿；已有任务须查询／核对，完成后再新建。');
      if(r?.task||uncertain)throw Error('请查询或核对原任务；不会重新计算。');
      if(!r){
        const body=pendingPrepare.current?.body??(targetMode==='csv'?{
          session_id:sid,client_request_id:request.current.id,new_processing_intent:request.current.fresh,table_id:tableId,
          name:(tables.find(t=>t.id===tableId)?.name??'CSV').slice(0,90)+' · 预处理',steps:steps.length?steps:undefined,
        }:{session_id:sid,client_request_id:request.current.id,new_import_intent:request.current.fresh,
          inputs:sources.filter(s=>selected.includes(s.cube_id)&&s.annotation_version_id).map(s=>({cube_id:s.cube_id,annotation_version_id:s.annotation_version_id})),
          method,name:extractionMethods[method]+'光谱',parameters:{}});
        if(targetMode==='csv'&&!tables.some(t=>t.id===tableId&&t.storage_kind==='csv_v3'))throw Error('请选择已登记的规范 CSV；历史 NPZ 请先明确另存为 CSV。');
        if(targetMode==='extraction'&&!selected.length)throw Error('请选择有已保存标注的源影像。');
        if(targetMode==='extraction'&&selected.length>8)throw Error('单次最多选择 8 个源影像；请减少所选输入后发送。');
        pendingPrepare.current={mode:targetMode,body};
        r=await api(targetMode).call<WorkflowReview>('prepare',body);if(!current())return;
        pendingPrepare.current=null;remember(targetMode,r);setDirty(false);
      }
      if(!r.draft)throw Error('请先刷新原配置。');
      if(lastMessage.current===text)throw Error('这条消息已经发送，请查看回答或刷新原配置，不自动重复提交。');
      lastMessage.current=text;
      await owner.current.request({content:boundExtractionAnswer(text,r.draft),workspace:{}},{preserveComposer:true});
      if(!current())return;
      const latest=await api(targetMode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});
      if(current()){remember(targetMode,latest);if(targetMode==='csv')restoreSteps(latest);if(owner.current.content===text)owner.current.setContent('');}
    });
  }
  async function action(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'){
    if(!bound)return;const fixed=bound;
    await run(async(sid,current)=>{
      let r=fixed.review;
      if(a==='commit'&&(dirty||fixed.mode!==mode||uncertain||r.task||owner.current.content.trim()))throw Error('请先发送或清除主输入框中未提交的修改，并重新核验当前配置；已有任务请查询。');
      if(a==='commit'){setUncertain(true);}
      if(a==='cancel-draft'&&r.task&&!['succeeded','failed'].includes(r.task.status))throw Error('未决任务不能取消或重新计算。');
      if(a==='cancel-draft'){
        r=await api(fixed.mode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});if(!current())return;
      }
      try{const value=await api(fixed.mode).call<WorkflowReview>(a,{session_id:sid,operation_ref:r.operation_ref,
          review_token:a==='accept-answer'?r.draft_token:r.review_token??r.draft_token,...(a==='accept-answer'?{adopt_suggestions:true}:{})});
        if(!current())return;
        if(a==='cancel-draft'){setBound(null);setDirty(false);setUncertain(false);lastMessage.current=null;pendingPrepare.current=null;request.current={id:crypto.randomUUID(),fresh:true};setNotice('原未执行草稿已明确取消。当前输入、方法和步骤将在下次发送时重新绑定。');}
        else{remember(fixed.mode,{...r,...value});if(fixed.mode==='csv')restoreSteps(value);}
      }catch(e){
        if(a==='task'&&typeof e==='object'&&e&&'error' in e&&e.error==='TASK_NOT_FOUND'){
          const latest=await api(fixed.mode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});
          if(current()){remember(fixed.mode,latest);setNotice('已确认尚未受理，请核对后明确执行。');}
        }else throw e;
      }
    });
  }
  function fresh(){if(busy||uncertain||bound?.review.task&&!['succeeded','failed'].includes(bound.review.task.status))return;
    if(bound&&!bound.review.task){setNotice('请先点击“取消原未执行草稿”。');return;}
    setBound(null);setDirty(false);lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:true};}
  return <Context.Provider value={{mode,setMode,session,sources,selected,select:ids=>edit(()=>setSelected(ids)),tables,tableId,selectTable:id=>edit(()=>setTableId(id)),method,chooseMethod,steps,
    addStep,changeSteps:s=>edit(()=>setSteps(s)),prompt,bound,busy,error,notice,dirty,uncertain,inputFacts,submit,action,fresh,
    useCsv:id=>{setMode('csv');edit(()=>{setTableId(id);setSteps([]);});},refresh:()=>run(async(sid,current)=>{if(pendingPrepare.current){const p=pendingPrepare.current;const r=await api(p.mode).call<WorkflowReview>('prepare',p.body);if(current()){pendingPrepare.current=null;remember(p.mode,r);setModeState(p.mode);setDirty(false);}}else await load(sid,current);})}}>{children}</Context.Provider>;
}
