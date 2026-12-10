import {createContext,useContext,useEffect,useRef,useState,type ReactNode} from 'react';
import type {AssistantSession} from './useSession';
import {extractions,extractionMethods,extractionPrompt,boundExtractionAnswer,rejectedPreparationIsUnbound,ExtractionGate,type ExtractionMethod,type ExtractionInput,type ExtractionReview} from './extraction-api';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import {invoke} from '@tauri-apps/api/core';
import {requestError} from './sse';
import {csvModeling,type ModelingParameters,type ModelingMethods,type CsvModelRun,type SplitSummary,type TrainingStep,type TrainingOp,type SearchChain} from './csv-modeling-api';
import {searchDefaults,modelingPreparation} from './csv-search';
import {independentRowsReason,restoredWorkflowBinding,workflowNextStep} from './csv-workflow-state';
import {currentWorkflowGuide,type PipelineFacts,type PipelineStage} from './workflow-guide';
import {modelingPrompt,preprocessingPrompt} from './workflow-prompts';
import {csvHandoffIssue,readPipelineProgress,savePipelineProgress,type PipelineProgress} from './pipeline-progress';

import {usePrediction} from './usePrediction';

export const csvOperators={snv:'SNV',l2:'L2 归一化',savgol:'SG 平滑／导数',absorbance:'吸光度',continuum:'连续统去除',crop:'波长裁剪',resample:'重采样'} as const;
export type CsvOp=keyof typeof csvOperators;
export type WorkflowMode='chat'|'extraction'|'csv'|'modeling';
type Stage=Exclude<WorkflowMode,'chat'>;
type Step={op:CsvOp;params:Record<string,unknown>};
export function csvStepLabel(step:Step){return step.op==='savgol'&&typeof step.params.derivative==='number'?['SG 平滑','SG 一阶导数','SG 二阶导数'][step.params.derivative]??csvOperators.savgol:csvOperators[step.op];}
export type WorkflowReview=Omit<ExtractionReview,'draft'> & {draft?:(NonNullable<ExtractionReview['draft']>&{split_summary?:SplitSummary|null;configuration_version?:number;fit_scope?:string;fit_note?:string;search_summary?:{candidate_count:number;folds:number|null;selection_scope:string}});
  input?:{table_id:string;csv_sha256:string;metadata_sha256:string;data_fingerprint:string;evidence_sha256?:string;snapshot_id?:string};input_error?:unknown;run?:CsvModelRun|null;result_error?:unknown};
type Bound={mode:Stage;review:WorkflowReview};
type InputFacts={axis:{axis_kind:string;wavelengths:number[]|null;wavelength_unit:string|null};values:{quantity:string;stage:string;scale:number|null;offset:number|null};
  matrix:{shape:number[];precision:string};targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;sample_ids:(string|null)[];source_ids:string[];batch_ids:(string|null)[]};missing:unknown;
  sources?:unknown[];extraction?:unknown;spatial?:{source_shapes?:Record<string,unknown>;rows?:(number|null)[]}};
const processing={call:<T,>(action:string,body:Record<string,unknown>)=>invoke<T>('agent_forward',{request:{op:'csv_preprocessing',action,body}})};
type Controls={prediction:ReturnType<typeof usePrediction>;enterPrediction:(modelId?:string)=>void;enterExtraction:()=>void;enterCsv:(table:SpectralTable)=>void;progress:PipelineProgress|null;stage:PipelineStage;guide:ReturnType<typeof currentWorkflowGuide>;bindingMatches:boolean;session:AssistantSession;sources:ExtractionInput[];selected:string[];select:(ids:string[])=>void;
  tables:SpectralTable[];tableId:string;selectTable:(id:string)=>void;method:ExtractionMethod;chooseMethod:(m:ExtractionMethod)=>string;
  steps:Step[];addStep:(op:CsvOp,derivative?:number)=>string;changeSteps:(s:Step[])=>void;prompt:()=>string;binding:Bound|null;busy:boolean;error:string;notice:string;
  dirty:boolean;inputDirty:boolean;textDirty:boolean;uncertain:boolean;inputFacts:InputFacts|null;resume:()=>void;submit:()=>Promise<void>;action:(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'review'|'abandon')=>Promise<void>;
  modelParameters:ModelingParameters;modelMethods:ModelingMethods|null;modelRuns:CsvModelRun[];chooseModeling:(patch:ModelingParameters)=>string;
  trainingSteps:TrainingStep[];changeTrainingSteps:(steps:TrainingStep[])=>string;
  preprocessingSearch:boolean;preprocessingCandidates:SearchChain[];choosePreprocessingMode:(automatic:boolean)=>void;choosePreprocessingCandidates:(chains:SearchChain[])=>void;
  modelSearch:boolean;chooseModelingMode:(automatic:boolean)=>string;
  nextStep:ReturnType<typeof workflowNextStep>;retryStep:()=>void;completeAnnotation:()=>Promise<void>;confirmCsv:()=>Promise<void>;completePreprocessing:()=>Promise<void>;refresh:()=>Promise<void>};
const Context=createContext<Controls|null>(null);
export function useCsvWorkflow(){const value=useContext(Context);if(!value)throw Error('CSV workflow scope missing');return value;}

export function CsvWorkflowProvider({session,children}:{session:AssistantSession;children:ReactNode}){
  const [mode,setModeState]=useState<WorkflowMode>('chat'),[sources,setSources]=useState<ExtractionInput[]>([]),[selected,setSelected]=useState<string[]>([]);
  const [tables,setTables]=useState<SpectralTable[]>([]),[tableId,setTableId]=useState(''),[method,setMethod]=useState<ExtractionMethod>('region_mean'),[steps,setSteps]=useState<Step[]>([]);
  const [binding,setBound]=useState<Bound|null>(null),[busy,setBusy]=useState(false),[dirty,setDirty]=useState(false),[uncertain,setUncertain]=useState(false);
  const [inputDirty,setInputDirty]=useState(false);
  const [dataPhase,setDataPhase]=useState<PipelineFacts['phase']>('loading');
  const [progress,setProgress]=useState<PipelineProgress|null>(null);
  const progressRef=useRef<PipelineProgress|null>(null),workflowSession=useRef('');
  function checkpoint(next:PipelineProgress){
    const saved=savePipelineProgress(localStorage,owner.current.projectId!,workflowSession.current,progressRef.current,next);
    progressRef.current=saved;setProgress(saved);
  }
  const [error,setError]=useState(''),[notice,setNotice]=useState('');
  const [inputFacts,setInputFacts]=useState<InputFacts|null>(null);
  const [modelParameters,setModelParameters]=useState<ModelingParameters>({}),[modelMethods,setModelMethods]=useState<ModelingMethods|null>(null),[modelRuns,setModelRuns]=useState<CsvModelRun[]>([]);
  const [preprocessingSearch,setPreprocessingSearch]=useState(false),[preprocessingCandidates,setPreprocessingCandidates]=useState<SearchChain[]>([]);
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
    setBusy(true);setError('');setNotice('');
    try{const sid=await owner.current.ensureSession();if(current())await work(sid,current);}
    catch(e){if(current())setError(requestError(e));}
    finally{gate.current.finish(ticket);if(current())setBusy(false);}
  }
  function remember(m:Stage,r:WorkflowReview){
    setBound({mode:m,review:r});setModeState(m);setUncertain(false);
    if(m==='extraction'&&r.method&&!dirty)setMethod(r.method);
    if(m==='modeling'){
      restoreModel(r);
      const chains=r.draft?.fields.find(f=>f.field==='search_preprocessing'&&!['stale','proposed'].includes(f.verification))?.value;
      if(Array.isArray(chains)&&(chains.length>1||chains.some(c=>Array.isArray(c)&&c.length))){setPreprocessingSearch(true);setPreprocessingCandidates(chains as SearchChain[]);}
      if(r.run)setModelRuns(rows=>[...rows.filter(v=>v.id!==r.run!.id),r.run!]);
    }
    if(r.dataset){
      setTables(rows=>[...rows.filter(t=>t.id!==r.dataset!.id),r.dataset!]);
      if(r.task?.status==='succeeded')setTableId(r.dataset.id);
      window.dispatchEvent(new CustomEvent('spectrumagent:spectral-tables-changed',{detail:{projectId:owner.current.projectId,id:r.dataset.id,operation_ref:r.operation_ref}}));
    }
  }
  async function load(sid:string,current:()=>boolean,initial=true){
    try {
    const [options,list,a,b,c,methods,models]=await Promise.all([
      extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid}),spectralTables.call<{tables:SpectralTable[]}>('list'),
      extractions.call<{current:WorkflowReview|null}>('current',{session_id:sid}),processing.call<{current:WorkflowReview|null}>('current',{session_id:sid}),
      csvModeling.call<{current:WorkflowReview|null}>('current',{session_id:sid}),csvModeling.call<ModelingMethods>('methods').catch(()=>null),
      csvModeling.call<{models:CsvModelRun[]}>('inputs',{session_id:sid})]);
    if(!current())return;
    workflowSession.current=sid;
    const saved=readPipelineProgress(localStorage,owner.current.projectId!,sid);progressRef.current=saved;setProgress(saved);
    setPreprocessingSearch(saved?.preprocessing==='search');setPreprocessingCandidates(saved?.preprocessingCandidates??[]);
    setSources(options.inputs);setTables(list.tables);setModelMethods(methods);setModelRuns(models.models);setDataPhase('ready');
    const restored=restoredWorkflowBinding([{mode:'modeling',review:c.current},{mode:'csv',review:b.current},{mode:'extraction',review:a.current}]);
    const m=restored?.mode,r=restored?.review;
    if(m&&r){remember(m,r);setModeState(m);setDirty(false);setInputDirty(false);
      if(m==='csv'||m==='modeling'){setTableId(r.task?.status==='succeeded'&&r.dataset?r.dataset.id:r.input?.table_id??'');if(m==='csv')restoreSteps(r);}
      else{setMethod(r.method??'region_mean');setSelected(r.inputs?.map(i=>i.cube_id)??[]);}
    }else{
      setBound(null);
      if(initial){
      setSelected(options.inputs.filter(i=>i.cube_id===owner.current.workspace.cube_id&&i.annotation_version_id).map(i=>i.cube_id));
      setTableId(list.tables.filter(t=>t.storage_kind==='csv_v3').at(-1)?.id??'');
      }
    }
    if(saved?.tableId&&!(saved.stage==='preprocessing'&&m==='csv'&&r?.task?.status==='succeeded'&&r.dataset))setTableId(saved.tableId);
    }catch(error){if(current())setDataPhase('error');throw error;}
  }
  function restoreSteps(r:WorkflowReview){
    const fields=r.draft?.fields??[];const order=fields.find(f=>f.field==='order')?.value;
    if(Array.isArray(order))setSteps(order.filter((op):op is CsvOp=>typeof op==='string'&&op in csvOperators).map((op,i)=>({op,params:Object.fromEntries(fields.filter(f=>f.field.startsWith(`s${i}_${op}_`)&&f.verification!=='stale'&&f.verification!=='proposed').map(f=>[f.field.slice(`s${i}_${op}_`.length),f.value]))})));
  }
  function restoreModel(r:WorkflowReview){
    const keys=['task','model','split_mode','grouping','seed','test_fraction','train_batches','test_batches','independent_rows_confirmed','n_components','C','n_estimators','training_order'];
    const restored=Object.fromEntries((r.draft?.fields??[]).filter(f=>(keys.includes(f.field)||f.field.startsWith('search_')||/^t\d+_(pca|msc)_/.test(f.field))&&!['stale','proposed'].includes(f.verification)).map(f=>[f.field,f.value])) as ModelingParameters;
    if(restored.search_model_mode==='manual'){restored.model=restored.search_models?.[0];restored.n_components=restored.search_components?.[0];restored.C=restored.search_C?.[0];restored.n_estimators=restored.search_trees?.[0];}
    setModelParameters(restored);
  }
  useEffect(()=>{live.current=true;return()=>{live.current=false;gate.current.invalidate();};},[]);
  useEffect(()=>{
    if(observedText.current!==session.content&&mode==='modeling'&&binding?.mode==='modeling'&&!binding.review.task)setTextDirty(true);
    observedText.current=session.content;
  },[session.content,mode,binding?.mode,binding?.review.task]);
  useEffect(()=>{
    gate.current.invalidate();setBusy(false);setBound(null);setTables([]);setSources([]);setSelected([]);setTableId('');setSteps([]);setDirty(false);setUncertain(false);setError('');setNotice('');
    setModelMethods(null);setModelRuns([]);setModelParameters({});setTextDirty(false);setInputDirty(false);setDataPhase('loading');setProgress(null);progressRef.current=null;workflowSession.current='';observedText.current=session.content;pendingPrepare.current=null;lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:false};
    setPreprocessingSearch(false);setPreprocessingCandidates([]);
    if(session.enabled&&!session.loading&&session.projectId)void run(load);
  },[session.projectId,session.selectionEpoch,session.enabled,session.loading]);
  useEffect(()=>{
    let active=true;const epoch=session.currentEpoch();
    const changed=(e:Event)=>{if((e as CustomEvent).detail?.projectId!==session.projectId)return;
      void spectralTables.call<{tables:SpectralTable[]}>('list').then(v=>{if(active&&session.isCurrentEpoch(epoch)){
        setTables(v.tables);
        if((!progressRef.current||['import','csv'].includes(progressRef.current.stage))&&!pendingPrepare.current&&!(e as CustomEvent).detail.operation_ref&&(!binding||binding.review.task?.status==='succeeded'||binding.review.task?.status==='failed')){
          setBound(null);setDirty(false);setInputDirty(false);setTextDirty(false);request.current={id:crypto.randomUUID(),fresh:true};
          setTableId((e as CustomEvent).detail.id);
        }
      }}).catch(e=>{if(active&&session.isCurrentEpoch(epoch)){setDataPhase('error');setError(requestError(e));}});};
    window.addEventListener('spectrumagent:spectral-tables-changed',changed);return()=>{active=false;window.removeEventListener('spectrumagent:spectral-tables-changed',changed);};
  },[session.projectId,session.selectionEpoch,binding?.review.task?.status,binding?.review.operation_ref]);
  const sourceRevision=JSON.stringify(session.records.map(r=>[r.id,'workflow_status' in r?r.workflow_status:null]));
  useEffect(()=>{
    if(!session.enabled||session.loading||!session.projectId)return;
    if(progressRef.current&&['csv','preprocessing','modeling','results'].includes(progressRef.current.stage))return;
    let active=true;const epoch=session.currentEpoch();
    void session.ensureSession().then(sid=>extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid})).then(page=>{
      if(active&&session.isCurrentEpoch(epoch))setSources(page.inputs);
    }).catch(e=>{if(active&&session.isCurrentEpoch(epoch)){setDataPhase('error');setError(requestError(e));}});
    return()=>{active=false;};
  },[sourceRevision,session.catalogPhase,session.workspace.cube_id,session.projectId,session.selectionEpoch,session.enabled,session.loading]);
  useEffect(()=>{
    let active=true;const epoch=session.currentEpoch();setInputFacts(null);
    if(tableId&&session.enabled)void spectralTables.call<{metadata:InputFacts}>('read',{table_id:tableId}).then(v=>{
      if(active&&session.isCurrentEpoch(epoch)&&tableRef.current===tableId)setInputFacts(v.metadata);
    }).catch(e=>{if(active&&session.isCurrentEpoch(epoch)&&tableRef.current===tableId)setError(requestError(e));});
    return()=>{active=false;};
  },[tableId,session.projectId,session.selectionEpoch,session.enabled]);
  function edit(work:()=>void,changesInput=true){
    if(busy)return;
    if(pendingPrepare.current){setError('准备响应尚未确认，请先刷新原配置，不能改变请求绑定。');return;}
    if(binding?.review.task&&['succeeded','failed'].includes(binding.review.task.status)){
      setBound(null);request.current={id:crypto.randomUUID(),fresh:true};
    }
    setDirty(!!binding&&!binding.review.task);setInputDirty(previous=>!!binding&&!binding.review.task&&(previous||changesInput));setError('');lastMessage.current=null;work();
  }
  function resume(){
    if(!binding||busy||pendingPrepare.current)return;
    const {mode:m,review:r}=binding;
    setModeState(m);setDirty(false);setInputDirty(false);setError('');
    if(m==='extraction'){setMethod(r.method??'region_mean');setSelected(r.inputs?.map(i=>i.cube_id)??[]);}
    else{setTableId(r.input?.table_id??'');if(m==='csv')restoreSteps(r);else restoreModel(r);}
    setNotice('已返回当前配置。下方未发送的文字仍保留，可继续补充或修改。');
  }
  function setMode(m:WorkflowMode){if(busy)return;if(pendingPrepare.current){setError('请先刷新原准备请求，确认其状态。');return;}setModeState(m);setNotice('');setError('');}
  function modelPrompt(p:ModelingParameters){
    const model=p.task&&p.model?modelMethods?.tasks[p.task]?.[p.model]:undefined;
    const chain=trainingStepsOf(p).map((s,i)=>`${i+1}. ${modelMethods?.training_operators?.[s.op]?.label??s.op}${Object.entries(s.params).map(([k,v])=>`，${k} 为 ${String(v)}`).join('')}`).join(' → ');
    const text=modelingPrompt({task:p.task==='classification'?'分类建模':p.task==='regression'?'回归建模':'建模',model,
      split:p.split_mode?(p.split_mode==='batch'?'跨批次留出':'固定留出'):undefined,
      grouping:p.grouping?({sample:'按样品分组',source:'按来源分组',independent:'独立性待本人确认'}[p.grouping]):undefined,training:chain});
    return p.search_model_mode!=='manual'&&p.search_models!==undefined?'对当前 CSV 自动寻优并建模，按右侧候选范围，仅在训练集内交叉验证。缺参请询问。':text;
  }
  function trainingStepsOf(p:ModelingParameters):TrainingStep[]{
    return (Array.isArray(p.training_order)?p.training_order:[]).filter((op):op is TrainingOp=>['center','standard_scale','pca','msc'].includes(op)).map((op,i)=>({op,
      params:Object.fromEntries(Object.entries(p).filter(([k])=>k.startsWith(`t${i}_${op}_`)).map(([k,v])=>[k.slice(`t${i}_${op}_`.length),v]))}));
  }
  function changeTrainingSteps(steps:TrainingStep[]){
    if(!canEdit('modeling'))return '';
    const next:ModelingParameters={...modelParameters,training_order:steps.map(s=>s.op)};
    for(const k of Object.keys(next))if(/^t\d+_/.test(k))delete next[k as `t${number}_${TrainingOp}_${string}`];
    steps.forEach((s,i)=>Object.entries(s.params).forEach(([k,v])=>{next[`t${i}_${s.op}_${k}`]=v;}));
    edit(()=>{setModelParameters(next);setModeState('modeling');},false);return modelPrompt(next);
  }
  function prompt(){return stage==='modeling'?modelPrompt(modelParameters):stage==='extraction'?extractionPrompt(method):preprocessingPrompt(steps.map(csvStepLabel));}
  function chooseModeling(patch:ModelingParameters){
    if(!canEdit('modeling'))return '';
    const next={...modelParameters,...patch};
    if(patch.task&&patch.task!==modelParameters.task){delete next.model;delete next.n_components;delete next.C;delete next.n_estimators;}
    if(patch.model&&patch.model!==modelParameters.model){delete next.n_components;delete next.C;delete next.n_estimators;}
    if(patch.split_mode&&patch.split_mode!==modelParameters.split_mode){delete next.test_fraction;delete next.train_batches;delete next.test_batches;}
    if(patch.grouping&&patch.grouping!==modelParameters.grouping)delete next.independent_rows_confirmed;
    if(JSON.stringify(next)!==JSON.stringify(modelParameters))edit(()=>{setModelParameters(next);setModeState('modeling');},false);
    return modelPrompt(next);
  }
  function chooseModelingMode(automatic:boolean){
    if(!canEdit('modeling')||binding&&!binding.review.task){setError('请先完成或取消当前未执行配置，再切换建模方式。');return '';}
    const next:ModelingParameters={...modelParameters};
    for(const k of Object.keys(next))if(k.startsWith('search_'))delete (next as Record<string,unknown>)[k];
    if(automatic)Object.assign(next,searchDefaults);
    else if(progressRef.current?.preprocessing==='search')next.search_folds=modelParameters.search_folds??3;
    edit(()=>{setModelParameters(next);setModeState('modeling');},false);return modelPrompt(next);
  }
  function choosePreprocessingCandidates(chains:SearchChain[]){
    if(!canEdit('preprocessing')||busy||pendingPrepare.current||binding?.mode==='csv'){setError('请先完成或取消当前预处理草稿。');return;}
    setPreprocessingCandidates(chains);
    checkpoint({version:1,...progressRef.current,stage:'preprocessing',tableId,preprocessing:'search',preprocessingCandidates:chains});
  }
  function choosePreprocessingMode(automatic:boolean){
    if(!canEdit('preprocessing')||busy||pendingPrepare.current||binding?.mode==='csv'){setError('请先完成或取消当前预处理草稿。');return;}
    setPreprocessingSearch(automatic);
    const chains=automatic?(preprocessingCandidates.length?preprocessingCandidates:modelMethods?.search?.preprocessing_presets.map(p=>p.steps)??[]):[];
    setPreprocessingCandidates(chains);
    checkpoint({version:1,...progressRef.current,stage:'preprocessing',tableId,preprocessing:automatic?'search':'unchanged',preprocessingCandidates:automatic?chains:undefined});
    setNotice(automatic?'请核对对话中的候选链，再确认交给建模。此步骤不会训练或使用测试集选优。':'已选择手动预处理。');
  }
  function chooseMethod(m:ExtractionMethod){if(!canEdit('extraction'))return '';if(m!==method)edit(()=>setMethod(m));setMode('extraction');return extractionPrompt(m);}
  function addStep(op:CsvOp,derivative?:number){if(!canEdit('preprocessing'))return '';const next=[...steps,{op,params:derivative===undefined?{}:{derivative}}];edit(()=>{setSteps(next);setModeState('csv');},false);return preprocessingPrompt(next.map(csvStepLabel));}
  async function submit(){
    if(!session.content.trim()||!session.canSend||session.state.pending)return;
    if(stage==='results'){
      if(prediction.modelId||prediction.binding){await prediction.submit();return;}
      await run(async(_sid,current)=>{if(current())await owner.current.request({content:owner.current.content});});return;
    }
    if(stage==='csv'){setNotice('请先核对 CSV 并确认进入预处理。');return;}
    if(stage==='unknown'){setError('当前数据状态未知，请先刷新项目状态；原配置仍保留。');return;}
    if(stage==='preprocessing'&&preprocessingSearch){setNotice('请在对话卡片核对候选预处理链，确认后进入建模；寻优在训练折内执行。');return;}
    const continuing=!!binding&&!['succeeded','failed'].includes(binding.review.task?.status??'');
    const targetMode=continuing?mode:stage==='extraction'?'extraction':stage==='preprocessing'?'csv':stage==='modeling'?'modeling':'chat';
    if(targetMode==='chat'){await run(async(_sid,current)=>{if(current())await owner.current.request({content:'切换到普通对话：'+owner.current.content});});return;}
    const text=session.content;
    await run(async(sid,current)=>{
      let r=continuing?binding?.review:undefined;
      if(continuing&&binding&&(binding.mode!==targetMode||inputDirty))throw Error('当前仍有配置待完成。请先返回当前配置；如要更换输入，请明确放弃原未执行配置，再发送当前需求。');
      if(r?.task||uncertain)throw Error('请查询或核对原任务；不会重新计算。');
      if(!r){
        if(binding&&!pendingPrepare.current){setBound(null);setModeState(targetMode);request.current={id:crypto.randomUUID(),fresh:true};}
        if(targetMode==='modeling'&&!modelMethods)throw Error('请先刷新并取得后端建模能力，再准备配置。');
        const body=pendingPrepare.current?.body??(targetMode==='modeling'?{
          ...modelingPreparation(modelParameters,progressRef.current?.preprocessing==='search'?progressRef.current.preprocessingCandidates:undefined),
          session_id:sid,client_request_id:request.current.id,new_modeling_intent:request.current.fresh,table_id:tableId,
          name:(tables.find(t=>t.id===tableId)?.name??'CSV').slice(0,90)+' · 建模',
        }:targetMode==='csv'?{
          session_id:sid,client_request_id:request.current.id,new_processing_intent:request.current.fresh,table_id:tableId,
          name:(tables.find(t=>t.id===tableId)?.name??'CSV').slice(0,90)+' · 预处理',steps:steps.length?steps:undefined,
        }:{session_id:sid,client_request_id:request.current.id,new_import_intent:request.current.fresh,
          inputs:sources.filter(s=>selected.includes(s.cube_id)&&s.annotation_version_id).map(s=>({cube_id:s.cube_id,annotation_version_id:s.annotation_version_id})),
          method,name:extractionMethods[method]+'光谱',parameters:{}});
        if((targetMode==='csv'||targetMode==='modeling')&&!tables.some(t=>t.id===tableId&&t.storage_kind==='csv_v3'))throw Error('请选择已登记的规范 CSV；历史 NPZ 请先明确另存为 CSV。');
        if(targetMode==='extraction'&&!selected.length)throw Error('请选择有已保存标注的源影像。');
        pendingPrepare.current={mode:targetMode,body};
        try{r=await api(targetMode).call<WorkflowReview>('prepare',body);}
        catch(error){
          if(await rejectedPreparationIsUnbound(error,()=>api(targetMode).call<{current:WorkflowReview|null}>('current',{session_id:sid}))&&current()){
            pendingPrepare.current=null;request.current={id:crypto.randomUUID(),fresh:request.current.fresh};
          }
          throw error;
        }
        if(!current())return;
        pendingPrepare.current=null;remember(targetMode,r);setDirty(false);setInputDirty(false);
      }
      if(!r.draft)throw Error('请先刷新原配置。');
      const messageKey=JSON.stringify([r.operation_ref,r.draft.revision,text]);
      if(lastMessage.current===messageKey)throw Error('这条消息已发送到当前修订，请先在对话卡片中接受参数更新或刷新原配置；后续问题可以继续在主输入框回答。');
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
      if(current()){remember(targetMode,latest);setDirty(false);setInputDirty(false);if(targetMode==='csv')restoreSteps(latest);
        setNotice('本轮回复已保存。请在对话卡片中接受参数更新，或在主输入框补充仍缺少的信息。');}
    });
  }
  async function action(a:'accept-answer'|'commit'|'task'|'reconcile'|'cancel-draft'|'review'|'abandon'){
    if(!binding)return;const fixed=binding;
    await run(async(sid,current)=>{
      let r=fixed.review;
      if(['accept-answer','commit','review','cancel-draft','abandon'].includes(a)&&stage!==(fixed.mode==='csv'?'preprocessing':fixed.mode))throw Error('只能操作当前步骤的配置。');
      if(a==='abandon'&&fixed.mode==='extraction')throw Error('影像提取任务请在原入口核对；这里只放弃 CSV 建模／预处理任务。');
      if(a==='abandon'&&(uncertain||r.task?.status!=='needs_reconciliation'))throw Error('只有等待核对的原任务可以确认放弃；请先查询原任务状态。');
      if(a==='commit'&&(dirty||textDirty||fixed.mode!==mode||uncertain||r.task||r.draft?.proposal.length||r.draft?.fields.some(f=>f.verification==='proposed')||owner.current.content.trim()))throw Error('请先发送并接受当前修改，再核对执行。已有任务请查询／核对，不重算。');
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
      if(a==='abandon')body.reason='用户确认放弃原任务：执行已停止且证据无法验证';
      try{const value=a==='abandon'?await (fixed.mode==='modeling'?csvModeling:processing).call<WorkflowReview>(a,body):await api(fixed.mode).call<WorkflowReview>(a,body);
        if(!current())return;
        if(a==='cancel-draft'){setBound(null);setDirty(false);setInputDirty(false);setTextDirty(false);setUncertain(false);lastMessage.current=null;pendingPrepare.current=null;request.current={id:crypto.randomUUID(),fresh:true};setNotice('原未执行草稿已明确取消。当前输入及配置将在下次发送时重新绑定。');}
        else if(a==='abandon'){remember(fixed.mode,value);setUncertain(false);setNotice('原任务已确认放弃并标记为失败，不重算、不补训练；现在可以移除本会话或删除项目。');}
        else{remember(fixed.mode,value);if(fixed.mode==='csv')restoreSteps(value);if(a==='review'&&!owner.current.content.trim()){setTextDirty(false);if(!inputDirty)setDirty(false);}}
      }catch(e){
        if(a==='task'&&typeof e==='object'&&e&&'error' in e&&e.error==='TASK_NOT_FOUND'){
          const latest=await api(fixed.mode).call<WorkflowReview>('review',{session_id:sid,operation_ref:r.operation_ref});
          if(current()){remember(fixed.mode,latest);setNotice('已确认尚未受理，请核对后明确执行。');}
        }else throw e;
      }
    });
  }
  const guide=currentWorkflowGuide({phase:session.projectId?dataPhase:'ready',sources,tables,modelRuns,selectedTableId:tableId,progress,
    review:binding?{kind:binding.mode==='csv'?'preprocessing':binding.mode,status:binding.review.draft?.status,taskStatus:binding.review.task?.status,
      hasDataset:binding.review.dataset?.storage_kind==='csv_v3',hasModel:!!binding.review.run}:pendingPrepare.current?{kind:pendingPrepare.current.mode==='csv'?'preprocessing':pendingPrepare.current.mode}:null});
  const stage=guide.stage;
  const prediction=usePrediction(session,stage==='results');
  function enterPrediction(modelId?:string){
    if(busy||uncertain||pendingPrepare.current||binding&&!['succeeded','failed'].includes(binding.review.task?.status??'')){setError('请先完成或取消当前草稿，未决任务须先核对。');return;}
    if(modelId&&(prediction.uncertain||prediction.binding&&!['succeeded','failed'].includes(prediction.binding.task?.status??''))){
      setError('请先完成或取消当前预测草稿，未决预测须先核对。');return;
    }
    checkpoint({version:1,...progressRef.current,stage:'results'});
    if(modelId)prediction.choose(modelId);
  }
  function enterExtraction(){
    if(busy||uncertain||pendingPrepare.current||binding||prediction.binding){
      setError('当前 CSV 流程已有草稿或任务，请先在对话中核对。');return;
    }
    if(progressRef.current&&!['import','annotation','extraction'].includes(progressRef.current.stage)){
      setError('当前 CSV 流程已进入后续步骤。若要重新提取光谱，请新建对话。');return;
    }
    if(!sources.some(source=>source.annotation_version_id))return;
    setError('');
    checkpoint({version:1,stage:'extraction'});
  }
  function enterCsv(table:SpectralTable){
    if(table.storage_kind!=='csv_v3')return;
    const id=table.id;
    if(busy||uncertain||pendingPrepare.current||binding&&!['succeeded','failed'].includes(binding.review.task?.status??'')||
       prediction.binding&&!['succeeded','failed'].includes(prediction.binding.task?.status??'')){
      setError('请先完成或取消当前草稿，未决任务须先核对。');return;
    }
    if(progressRef.current&&!['import','annotation','extraction','csv'].includes(progressRef.current.stage)){
      if(tableId!==id)setError('当前流程已有固定输入。请新建对话使用其他 CSV。');
      return;
    }
    setBound(null);setDirty(false);setInputDirty(false);setTextDirty(false);setError('');
    setTables(rows=>rows.some(row=>row.id===id)?rows:[...rows,table]);
    request.current={id:crypto.randomUUID(),fresh:true};setTableId(id);
    checkpoint({version:1,stage:'csv',tableId:id,csvTableId:id});
  }
  useEffect(()=>{
    if(binding||pendingPrepare.current||stage==='unknown')return;
    setModeState(stage==='extraction'?'extraction':stage==='preprocessing'?'csv':stage==='modeling'?'modeling':'chat');
  },[stage,binding]);
  const grouping=binding?.review.draft?.proposal.find(p=>p.field==='grouping'&&p.action!=='clear')?.value??binding?.review.draft?.fields.find(f=>f.field==='grouping')?.value;
  const nextStep=stage==='results'?{title:'流程已完成',note:guide.note}:stage==='unknown'?{title:'当前阶段：状态未知',note:guide.note}:!binding||binding.review.task?.status==='succeeded'
    ?{title:'下一步：'+guide.label,note:guide.note}:workflowNextStep({mode,binding,dirty,inputDirty,textDirty,hasText:!!session.content.trim(),uncertain,
    groupingReason:binding?.mode==='modeling'&&grouping==='independent'?independentRowsReason(inputFacts):''});
  useEffect(()=>{
    if(stage==='unknown'||!workflowSession.current||!session.projectId||(!progressRef.current&&!binding))return;
    if(progressRef.current?.stage===stage)return;
    try{checkpoint({version:1,...progressRef.current,stage,...(['csv','preprocessing','modeling','results'].includes(stage)&&tableId?{tableId}:{}),
      ...(stage==='modeling'&&binding?.mode==='csv'&&binding.review.task?.status==='succeeded'?{preprocessing:'processed' as const}:{})});}
    catch(e){setDataPhase('error');setError(requestError(e));}
  },[stage,tableId,session.projectId,binding]);
  function canEdit(expected:PipelineStage){
    if(stage!==expected){setError('当前步骤仅处理'+guide.label+'，不能切换到其他步骤。');return false;}return true;
  }
  function retryStep(){
    if(busy||uncertain||pendingPrepare.current||binding?.review.task?.status!=='failed'||stage!==(binding.mode==='csv'?'preprocessing':binding.mode))return;
    setBound(null);setDirty(false);setInputDirty(false);setTextDirty(false);lastMessage.current=null;request.current={id:crypto.randomUUID(),fresh:true};
    setNotice('仍在当前步骤。修正配置后发送，原失败记录保留。');
  }
  async function completeAnnotation(){
    if(stage!=='annotation'||busy||session.content.trim())return;
    await run(async(sid,current)=>{
      const value=await extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid});if(!current())return;
      if(!value.inputs.some(s=>s.annotation_version_id))throw Error('请先保存区域标注。');
      setSources(value.inputs);checkpoint({version:1,stage:'extraction'});
      setNotice('标注准备已确认。下一步只使用已保存版本提取光谱。');
    });
  }
  async function confirmCsv(){
    if(stage!=='csv'||busy||pendingPrepare.current||session.content.trim())return;
    await run(async(_sid,current)=>{
      if(!tables.some(t=>t.id===tableId&&t.storage_kind==='csv_v3'))throw Error('请先选择规范 CSV。');
      const value=await spectralTables.call<{metadata:InputFacts}>('read',{table_id:tableId});if(!current())return;
      const issue=csvHandoffIssue(value.metadata);if(issue)throw Error(issue);
      setInputFacts(value.metadata);checkpoint({version:1,stage:'preprocessing',tableId,csvTableId:tableId});
      setSteps([]);setNotice('CSV 已核对。现在只配置预处理。');
    });
  }
  async function completePreprocessing(){
    if(stage!=='preprocessing'||busy||pendingPrepare.current||session.content.trim())return;
    if((!preprocessingSearch&&steps.length)||binding?.mode==='csv'){setError('请先完成当前预处理配置和执行。');return;}
    if(preprocessingSearch&&!preprocessingCandidates.length){setError('请至少选择一个预处理候选链。');return;}
    await run(async(_sid,current)=>{
      await spectralTables.call('read',{table_id:tableId});if(!current())return;
      checkpoint({version:1,...progressRef.current,stage:'modeling',tableId,preprocessing:preprocessingSearch?'search':'unchanged',preprocessingCandidates:preprocessingSearch?preprocessingCandidates:undefined});
      setModelParameters(preprocessingSearch?{search_folds:3}:{});setNotice(preprocessingSearch?'候选链已固定交给建模。在训练折内选优后保存最佳模型，不另存全表拟合 CSV。':'预处理已确认为不添加处理。现在只配置建模。');
    });
  }
  return <Context.Provider value={{prediction,enterPrediction,enterExtraction,enterCsv,progress,stage,guide,bindingMatches:mode===binding?.mode,session,sources,selected,select:ids=>{if(!canEdit('extraction'))return;if(ids.length!==selected.length||ids.some((id,i)=>id!==selected[i]))edit(()=>setSelected(ids));},tables,tableId,selectTable:id=>{if(!canEdit('csv'))return;if(id!==tableId)edit(()=>{setInputFacts(null);setTableId(id);});},method,chooseMethod,steps,nextStep,
    addStep,changeSteps:s=>{if(canEdit('preprocessing'))edit(()=>setSteps(s),false);},prompt,binding,busy:busy||prediction.busy,error,notice,dirty,inputDirty,textDirty,uncertain,inputFacts,resume,modelParameters,modelMethods,modelRuns,chooseModeling,trainingSteps:trainingStepsOf(modelParameters),changeTrainingSteps,submit,action,retryStep,completeAnnotation,confirmCsv,completePreprocessing,
    preprocessingSearch,preprocessingCandidates,choosePreprocessingMode,choosePreprocessingCandidates,modelSearch:modelParameters.search_model_mode!=='manual'&&modelParameters.search_models!==undefined,chooseModelingMode,
    refresh:()=>run(async(sid,current)=>{if(pendingPrepare.current){const p=pendingPrepare.current;const r=await api(p.mode).call<WorkflowReview>('prepare',p.body);if(current()){pendingPrepare.current=null;remember(p.mode,r);setModeState(p.mode);setDirty(false);}}else await load(sid,current,false);})}}>{children}</Context.Provider>;
}
