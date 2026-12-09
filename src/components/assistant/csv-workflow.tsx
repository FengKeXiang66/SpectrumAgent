import {createContext,useContext,useEffect,useRef,useState,type ReactNode} from 'react';
import type {AssistantSession} from './useSession';
import {extractions,extractionMethods,extractionPrompt,boundExtractionAnswer,rejectedPreparationIsUnbound,ExtractionGate,type ExtractionMethod,type ExtractionInput,type ExtractionReview} from './extraction-api';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import {invoke} from '@tauri-apps/api/core';
import {requestError} from './sse';
import {csvModeling,type ModelingParameters,type ModelingMethods,type CsvModelRun,type SplitSummary,type TrainingStep,type TrainingOp} from './csv-modeling-api';

export const csvOperators={snv:'SNV',l2:'L2 归一化',savgol:'SG 平滑／导数',absorbance:'吸光度',continuum:'连续统去除',crop:'波长裁剪',resample:'重采样'} as const;
export type CsvOp=keyof typeof csvOperators;
export type WorkflowMode='chat'|'extraction'|'csv'|'modeling';
type Stage=Exclude<WorkflowMode,'chat'>;
type Step={op:CsvOp;params:Record<string,unknown>};
export function csvStepLabel(step:Step){return step.op==='savgol'&&typeof step.params.derivative==='number'?['SG 平滑','SG 一阶导数','SG 二阶导数'][step.params.derivative]??csvOperators.savgol:csvOperators[step.op];}
export type WorkflowReview=Omit<ExtractionReview,'draft'> & {draft?:(NonNullable<ExtractionReview['draft']>&{split_summary?:SplitSummary|null;configuration_version?:number;fit_scope?:string;fit_note?:string});
  input?:{table_id:string;csv_sha256:string;metadata_sha256:string;data_fingerprint:string;evidence_sha256?:string;snapshot_id?:string};input_error?:unknown;run?:CsvModelRun|null;result_error?:unknown};
type Bound={mode:Stage;review:WorkflowReview};
type InputFacts={axis:{axis_kind:string;wavelengths:number[]|null;wavelength_unit:string|null};values:{quantity:string;stage:string;scale:number|null;offset:number|null};
  matrix:{shape:number[];precision:string};targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;sample_ids:(string|null)[];source_ids:string[];batch_ids:(string|null)[]};missing:unknown};
const processing={call:<T,>(action:string,body:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'csv_preprocessing',action,body}})};
type Controls={mode:WorkflowMode;setMode:(m:WorkflowMode)=>void;session:AssistantSession;sources:ExtractionInput[];selected:string[];select:(ids:string[])=>void;
  tables:SpectralTable[];tableId:string;selectTable:(id:string)=>void;method:ExtractionMethod;chooseMethod:(m:ExtractionMethod)=>string;
  steps:Step[];addStep:(op:CsvOp,derivative?:number)=>string;changeSteps:(s:Step[])=>void;prompt:()=>string;bound:Bound|null;busy:boolean;error:string;notice:string;
  dirty:boolean;textDirty:boolean;uncertain:boolean;inputFacts:InputFacts|null;submit:()=>Promise<void>;action:(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'review')=>Promise<void>;
  modelParameters:ModelingParameters;modelMethods:ModelingMethods|null;modelRuns:CsvModelRun[];chooseModeling:(patch:ModelingParameters)=>string;
  trainingSteps:TrainingStep[];changeTrainingSteps:(steps:TrainingStep[])=>string;
  fresh:()=>void;useCsv:(id:string)=>void;useModeling:(id:string)=>void;refresh:()=>Promise<void>};
const Context=createContext<Controls|null>(null);
export function useCsvWorkflow(){const value=useContext(Context);if(!value)throw Error('CSV workflow scope missing');return value;}

export function CsvWorkflowProvider({session,children}:{session:AssistantSession;children:ReactNode}){
  const [mode,setModeState]=useState<WorkflowMode>('chat'),[sources,setSources]=useState<ExtractionInput[]>([]),[selected,setSelected]=useState<string[]>([]);
  const [tables,setTables]=useState<SpectralTable[]>([]),[tableId,setTableId]=useState(''),[method,setMethod]=useState<ExtractionMethod>('region_mean'),[steps,setSteps]=useState<Step[]>([]);
  const [bound,setBound]=useState<Bound|null>(null),[busy,setBusy]=useState(false),[dirty,setDirty]=useState(false),[uncertain,setUncertain]=useState(false);
  const [error,setError]=useState(''),[notice,setNotice]=useState('');
  const [inputFacts,setInputFacts]=useState<InputFacts|null>(null);
  const [modelParameters,setModelParameters]=useState<ModelingParameters>({}),[modelMethods,setModelMethods]=useState<ModelingMethods|null>(null),[modelRuns,setModelRuns]=useState<CsvModelRun[]>([]);
  const [textDirty,setTextDirty]=useState(false),observedText=useRef(session.content);
  const tableRef=useRef(tableId);tableRef.current=tableId;
  const gate=useRef(new ExtractionGate()),owner=useRef(session),live=useRef(true),request=useRef({id:crypto.randomUUID(),fresh:false});owner.current=session;
  const api=(m:Stage)=>m==='modeling'?csvModeling:m==='csv'?processing:extractions;
  // A prepare with a lost response retains its exact body/key until current/query resolves it.
  const pendingPrepare=useRef<{mode:Stage;body:Record<string,unknown>}|null>(null);
  const lastMessage=useRef<string|null>(null);
  async function run(work:(sid:string,current:()=>boolean)=>Promise<void>){
    const ticket=gate.current.begin();if(ticket===null)return;
    const epoch=owner.current.currentEpoch();const current=()=>live.current&&gate.current.current(ticket)&&owner.current.isCurrentEpoch(epoch);
    setBusy(true);setError('');
    try{const sid=await owner.current.ensureSession();if(current())await work(sid,current);}
    catch(e){if(current())setError(requestError(e));}
    finally{gate.current.finish(ticket);if(current())setBusy(false);}
  }
  function remember(m:Stage,r:WorkflowReview){
    setBound({mode:m,review:r});setUncertain(false);
    if(m==='extraction'&&r.method&&!dirty)setMethod(r.method);
    if(m==='modeling'){
      restoreModel(r);
      if(r.run)setModelRuns(rows=>[...rows.filter(v=>v.id!==r.run!.id),r.run!]);
    }
    if(r.dataset)window.dispatchEvent(new CustomEvent('spectrumagent:spectral-tables-changed',{detail:{projectId:owner.current.projectId,id:r.dataset.id}}));
  }
  async function load(sid:string,current:()=>boolean,initial=true){
    const [options,list,a,b,c,methods,models]=await Promise.all([
      extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid}),spectralTables.call<{tables:SpectralTable[]}>('list'),
      extractions.call<{current:WorkflowReview|null}>('current',{session_id:sid}),processing.call<{current:WorkflowReview|null}>('current',{session_id:sid}),
      csvModeling.call<{current:WorkflowReview|null}>('current',{session_id:sid}),csvModeling.call<ModelingMethods>('methods'),
      csvModeling.call<{models:CsvModelRun[]}>('inputs',{session_id:sid})]);
    if(!current())return;
    setSources(options.inputs);setTables(list.tables);setModelMethods(methods);setModelRuns(models.models);
    const m=c.current?'modeling':b.current?'csv':a.current?'extraction':null,r=c.current??b.current??a.current;
    if(m&&r){remember(m,r);setModeState(m);setDirty(false);
      if(m==='csv'||m==='modeling'){setTableId(r.input?.table_id??'');if(m==='csv')restoreSteps(r);}
      else{setMethod(r.method??'region_mean');setSelected(r.inputs?.map(i=>i.cube_id)??[]);}
    }else if(initial){
      setSelected(options.inputs.filter(i=>i.cube_id===owner.current.workspace.cube_id&&i.annotation_version_id).map(i=>i.cube_id));
      setModeState(owner.current.workspace.cube_id?'extraction':'chat');
    }
  }
  function restoreSteps(r:WorkflowReview){
    const fields=r.draft?.fields??[];const order=fields.find(f=>f.field==='order')?.value;
    if(Array.isArray(order))setSteps(order.filter((op):op is CsvOp=>typeof op==='string'&&op in csvOperators).map((op,i)=>({op,params:Object.fromEntries(fields.filter(f=>f.field.startsWith(`s${i}_${op}_`)&&f.verification!=='stale'&&f.verification!=='proposed').map(f=>[f.field.slice(`s${i}_${op}_`.length),f.value]))})));
  }
  function restoreModel(r:WorkflowReview){
    const keys=['task','model','split_mode','grouping','seed','test_fraction','train_batches','test_batches','independent_rows_confirmed','n_components','C','n_estimators','training_order'];
    setModelParameters(Object.fromEntries((r.draft?.fields??[]).filter(f=>(keys.includes(f.field)||/^t\d+_(pca|msc)_/.test(f.field))&&!['stale','proposed'].includes(f.verification)).map(f=>[f.field,f.value])) as ModelingParameters);
  }
  useEffect(()=>{live.current=true;return()=>{live.current=false;gate.current.invalidate();};},[]);
  useEffect(()=>{
    if(observedText.current!==session.content&&mode==='modeling'&&bound?.mode==='modeling'&&!bound.review.task)setTextDirty(true);
    observedText.current=session.content;
  },[session.content,mode,bound?.mode,bound?.review.task]);
  useEffect(()=>{
    gate.current.invalidate();setBusy(false);setBound(null);setTables([]);setSources([]);setSelected([]);setTableId('');setSteps([]);setDirty(false);setUncertain(false);setError('');setNotice('');
    setModelMethods(null);setModelRuns([]);setModelParameters({});setTextDirty(false);observedText.current=session.content;pendingPrepare.current=null;lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:false};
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
      if(active&&session.isCurrentEpoch(epoch)&&tableRef.current===tableId)setInputFacts(v.metadata);
    }).catch(e=>{if(active&&session.isCurrentEpoch(epoch)&&tableRef.current===tableId)setError(requestError(e));});
    return()=>{active=false;};
  },[tableId,session.projectId,session.selectionEpoch,session.enabled]);
  function edit(work:()=>void){
    if(busy)return;
    if(pendingPrepare.current){setError('准备响应尚未确认，请先刷新原配置，不能改变请求绑定。');return;}
    if(bound?.review.task&&['succeeded','failed'].includes(bound.review.task.status)){
      setBound(null);request.current={id:crypto.randomUUID(),fresh:true};
    }
    setDirty(!!bound&&!bound.review.task);setError('');lastMessage.current=null;work();
  }
  function setMode(m:WorkflowMode){if(busy)return;if(pendingPrepare.current){setError('请先刷新原准备请求，确认其状态。');return;}setModeState(m);setNotice(bound&&bound.mode!==m?'原草稿或任务已保留。新阶段发送前须明确取消未执行草稿；未决任务只能查询或核对。':'');}
  function modelPrompt(p:ModelingParameters){
    const model=p.task&&p.model?modelMethods?.tasks[p.task]?.[p.model]:undefined;
    const chain=trainingStepsOf(p).map((s,i)=>`${i+1}. ${modelMethods?.training_operators?.[s.op]?.label??s.op}${Object.entries(s.params).map(([k,v])=>`，${k} 为 ${String(v)}`).join('')}`).join(' → ');
    return `请使用所选 CSV${p.task==='classification'?'进行闭集分类':p.task==='regression'?'进行回归':'建立分类或回归模型'}${model?'，模型选择'+model:''}${p.split_mode?'，采用'+(p.split_mode==='batch'?'跨采集批次留出':'普通固定留出'):''}${p.grouping?'，'+({sample:'按已确认样品分组',source:'按来源保守分组（不证明实物独立）',independent:'请先询问并核验观测独立声明，不代替我确认'}[p.grouping]):''}。${chain?'仅在训练集按以下顺序拟合：'+chain+'；测试集只使用同一冻结链变换。':'空处理链，直接使用当前特征。'}缺少所选步骤参数、模型参数、划分或种子时请询问我。若使用 PCA，其分量数与 PLS 潜变量数分别核对。先展示真实冻结划分供审阅，不自动训练。`;
  }
  function trainingStepsOf(p:ModelingParameters):TrainingStep[]{
    return (Array.isArray(p.training_order)?p.training_order:[]).filter((op):op is TrainingOp=>['center','standard_scale','pca','msc'].includes(op)).map((op,i)=>({op,
      params:Object.fromEntries(Object.entries(p).filter(([k])=>k.startsWith(`t${i}_${op}_`)).map(([k,v])=>[k.slice(`t${i}_${op}_`.length),v]))}));
  }
  function changeTrainingSteps(steps:TrainingStep[]){
    const next:ModelingParameters={...modelParameters,training_order:steps.map(s=>s.op)};
    for(const k of Object.keys(next))if(/^t\d+_/.test(k))delete next[k as `t${number}_${TrainingOp}_${string}`];
    steps.forEach((s,i)=>Object.entries(s.params).forEach(([k,v])=>{next[`t${i}_${s.op}_${k}`]=v;}));
    edit(()=>setModelParameters(next));return modelPrompt(next);
  }
  function prompt(){return mode==='modeling'?modelPrompt(modelParameters):mode==='extraction'?extractionPrompt(method):`请对所选 CSV 按以下顺序处理：${steps.map((s,i)=>`${i+1}. ${csvStepLabel(s)}`).join(' → ')}，保存为新的 CSV，不覆盖原数据。缺少参数请询问我。`;}
  function chooseModeling(patch:ModelingParameters){
    const next={...modelParameters,...patch};
    if(patch.task&&patch.task!==modelParameters.task){delete next.model;delete next.n_components;delete next.C;delete next.n_estimators;}
    if(patch.model&&patch.model!==modelParameters.model){delete next.n_components;delete next.C;delete next.n_estimators;}
    if(patch.split_mode&&patch.split_mode!==modelParameters.split_mode){delete next.test_fraction;delete next.train_batches;delete next.test_batches;}
    if(patch.grouping&&patch.grouping!==modelParameters.grouping)delete next.independent_rows_confirmed;
    edit(()=>{setModelParameters(next);setModeState('modeling');});return modelPrompt(next);
  }
  function chooseMethod(m:ExtractionMethod){if(m!==method)edit(()=>setMethod(m));setMode('extraction');return extractionPrompt(m);}
  function addStep(op:CsvOp,derivative?:number){const next=[...steps,{op,params:derivative===undefined?{}:{derivative}}];edit(()=>{setSteps(next);setModeState('csv');});return `请对所选 CSV 按以下顺序处理：${next.map((s,i)=>`${i+1}. ${csvStepLabel(s)}`).join(' → ')}，缺少必要参数请询问我，保存为新 CSV。`;}
  async function submit(){
    if(!session.content.trim()||!session.canSend||session.state.pending)return;
    if(mode==='chat'){await run(async(_sid,current)=>{if(current())await owner.current.request({content:'切换到普通对话：'+owner.current.content});});return;}
    const text=session.content;const targetMode=mode;
    await run(async(sid,current)=>{
      let r=bound?.review;
      if(bound&&(bound.mode!==targetMode||dirty))throw Error('输入、方法、步骤或建模配置已变化。请点击上方“取消原未执行草稿”，然后重新发送当前消息；消息会保留，已受理任务只能查询／核对。');
      if(r?.task||uncertain)throw Error('请查询或核对原任务；不会重新计算。');
      if(!r){
        if(targetMode==='modeling'&&!modelMethods)throw Error('请先刷新并取得后端建模能力，再准备配置。');
        const body=pendingPrepare.current?.body??(targetMode==='modeling'?{
          ...(modelMethods?.configuration_version===2?{configuration_version:2}:{}),
          session_id:sid,client_request_id:request.current.id,new_modeling_intent:request.current.fresh,table_id:tableId,
          name:(tables.find(t=>t.id===tableId)?.name??'CSV').slice(0,90)+' · 建模',parameters:modelParameters,
        }:targetMode==='csv'?{
          session_id:sid,client_request_id:request.current.id,new_processing_intent:request.current.fresh,table_id:tableId,
          name:(tables.find(t=>t.id===tableId)?.name??'CSV').slice(0,90)+' · 预处理',steps:steps.length?steps:undefined,
        }:{session_id:sid,client_request_id:request.current.id,new_import_intent:request.current.fresh,
          inputs:sources.filter(s=>selected.includes(s.cube_id)&&s.annotation_version_id).map(s=>({cube_id:s.cube_id,annotation_version_id:s.annotation_version_id})),
          method,name:extractionMethods[method]+'光谱',parameters:{}});
        if((targetMode==='csv'||targetMode==='modeling')&&!tables.some(t=>t.id===tableId&&t.storage_kind==='csv_v3'))throw Error('请选择已登记的规范 CSV；历史 NPZ 请先明确另存为 CSV。');
        if(targetMode==='extraction'&&!selected.length)throw Error('请选择有已保存标注的源影像。');
        if(targetMode==='extraction'&&selected.length>8)throw Error('单次最多选择 8 个源影像；请减少所选输入后发送。');
        pendingPrepare.current={mode:targetMode,body};
        try{r=await api(targetMode).call<WorkflowReview>('prepare',body);}
        catch(error){
          if(await rejectedPreparationIsUnbound(error,()=>api(targetMode).call<{current:WorkflowReview|null}>('current',{session_id:sid}))&&current()){
            pendingPrepare.current=null;request.current={id:crypto.randomUUID(),fresh:request.current.fresh};
          }
          throw error;
        }
        if(!current())return;
        pendingPrepare.current=null;remember(targetMode,r);setDirty(false);
      }
      if(!r.draft)throw Error('请先刷新原配置。');
      const messageKey=JSON.stringify([r.operation_ref,r.draft.revision,text]);
      if(lastMessage.current===messageKey)throw Error('这条消息已发送到当前修订，请先接受上方参数更新或刷新原配置；后续问题可以继续在主输入框回答。');
      lastMessage.current=messageKey;
      let replied=false;
      await owner.current.request({content:boundExtractionAnswer(text,r.draft),workspace:{}},{preserveComposer:true,onReply:()=>{replied=true;}});
      if(!current())return;
      if(!replied){lastMessage.current=null;setError('未收到完整回复，输入已保留。请先点击“核对会话状态”确认原请求；不会自动重新发送。');return;}
      // A received reply consumes only its own text. A failed configuration
      // readback must not leave that sent text blocking parameter acceptance.
      setTextDirty(owner.current.content!==text);
      if(owner.current.content===text){observedText.current='';owner.current.setContent('');}
      const latest=await api(targetMode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});
      if(current()){remember(targetMode,latest);if(targetMode==='csv')restoreSteps(latest);
        setNotice('本轮回复已保存。请接受上方参数更新，或在主输入框补充仍缺少的信息。');}
    });
  }
  async function action(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'review'){
    if(!bound)return;const fixed=bound;
    await run(async(sid,current)=>{
      let r=fixed.review;
      if(a==='commit'&&(dirty||textDirty||fixed.mode!==mode||uncertain||r.task||owner.current.content.trim()))throw Error('请先发送主输入框的修改并审阅；清除文字后须重新核验。已有任务请查询／核对，不重算。');
      if(a==='accept-answer'&&(dirty||textDirty||fixed.mode!==mode||owner.current.content.trim()))throw Error('请先发送当前修改或清除后重新核验，再接受对应修订的参数。');
      if(a==='review'&&(r.task||uncertain))throw Error('已有或未确认任务请查询／核对原任务。');
      if(a==='commit'){setUncertain(true);}
      if(a==='cancel-draft'&&r.task&&!['succeeded','failed'].includes(r.task.status))throw Error('未决任务不能取消或重新计算。');
      if(a==='cancel-draft'){
        r=await api(fixed.mode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});if(!current())return;
      }
      const body:Record<string,unknown>={session_id:sid,operation_ref:r.operation_ref};
      if(a==='commit'||a==='cancel-draft'||a==='accept-answer')body.review_token=a==='accept-answer'?r.draft_token:r.review_token??r.draft_token;
      if(a==='accept-answer')body.adopt_suggestions=true;
      try{const value=await api(fixed.mode).call<WorkflowReview>(a,body);
        if(!current())return;
        if(a==='cancel-draft'){setBound(null);setDirty(false);setTextDirty(false);setUncertain(false);lastMessage.current=null;pendingPrepare.current=null;request.current={id:crypto.randomUUID(),fresh:true};setNotice('原未执行草稿已明确取消。当前输入及配置将在下次发送时重新绑定。');}
        else{remember(fixed.mode,value);if(fixed.mode==='csv')restoreSteps(value);if(a==='review'&&!owner.current.content.trim())setTextDirty(false);}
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
    setBound(null);setDirty(false);setTextDirty(false);lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:true};}
  return <Context.Provider value={{mode,setMode,session,sources,selected,select:ids=>{if(ids.length!==selected.length||ids.some((id,i)=>id!==selected[i]))edit(()=>setSelected(ids));},tables,tableId,selectTable:id=>{if(id!==tableId)edit(()=>{setInputFacts(null);setTableId(id);});},method,chooseMethod,steps,
    addStep,changeSteps:s=>edit(()=>setSteps(s)),prompt,bound,busy,error,notice,dirty,textDirty,uncertain,inputFacts,modelParameters,modelMethods,modelRuns,chooseModeling,trainingSteps:trainingStepsOf(modelParameters),changeTrainingSteps,submit,action,fresh,
    useCsv:id=>{setMode('csv');edit(()=>{if(id!==tableId)setInputFacts(null);setTableId(id);setSteps([]);});},
    useModeling:id=>{setMode('modeling');edit(()=>{if(id!==tableId)setInputFacts(null);setTableId(id);setModelParameters({});});},
    refresh:()=>run(async(sid,current)=>{if(pendingPrepare.current){const p=pendingPrepare.current;const r=await api(p.mode).call<WorkflowReview>('prepare',p.body);if(current()){pendingPrepare.current=null;remember(p.mode,r);setModeState(p.mode);setDirty(false);}}else await load(sid,current,false);})}}>{children}</Context.Provider>;
}
