import {useEffect,useRef,useState} from 'react';
import type {AssistantSession} from './useSession';
import {predictionApi,type PredictionAction,type PredictionModel,type PredictionReview} from './prediction-api';
import {boundExtractionAnswer} from './extraction-api';
import {requestError} from './sse';

export function usePrediction(session:AssistantSession,enabled:boolean){
 const [models,setModels]=useState<PredictionModel[]>([]),[unavailable,setUnavailable]=useState<{id:string;reason:string}[]>([]);
 const [modelId,setModelId]=useState(''),[kind,setKind]=useState<'csv'|'table'|'envi'>('csv'),[path,setPath]=useState(''),[tableId,setTableId]=useState('');
 const [paths,setPaths]=useState<string[]>([]),[regionsPath,setRegionsPath]=useState(''),[mapping,setMapping]=useState(''),[unit,setUnit]=useState('');
 const [binding,setBinding]=useState<PredictionReview|null>(null),[busy,setBusy]=useState(false),[uncertain,setUncertain]=useState(false),[error,setError]=useState('');
 const [history,setHistory]=useState<{operation_ref:string;task_id:string;status:string}[]>([]);
 const owner=useRef(session);owner.current=session;
 const flight=useRef(false),serial=useRef(0),last=useRef(''),pending=useRef<Record<string,unknown>|null>(null),client=useRef(crypto.randomUUID());
 const initialText=useRef(''),[textDirty,setTextDirty]=useState(false);
 useEffect(()=>{if(binding&&!binding.task&&session.content!==initialText.current)setTextDirty(true);},[session.content,binding]);
 function remember(value:PredictionReview){
  setBinding(value);setModelId(value.model.id);setKind(value.source.kind);setPath(value.source.path??'');setTableId(value.source.table_id??'');setPaths(value.source.paths);setRegionsPath(value.source.regions_path??'');setUncertain(false);
  const accepted=value.draft?.fields.filter(f=>!['stale','proposed'].includes(f.verification))??[];
  const map=accepted.find(f=>f.field==='mapping')?.value,declaredUnit=accepted.find(f=>f.field==='wavelength_unit')?.value;
  setMapping(map?JSON.stringify(map,null,2):'');setUnit(typeof declaredUnit==='string'?declaredUnit:'');
 }
 async function run(work:(sid:string,current:()=>boolean)=>Promise<void>){
  if(flight.current)return;flight.current=true;const ticket=serial.current,epoch=owner.current.currentEpoch();
  const current=()=>ticket===serial.current&&owner.current.isCurrentEpoch(epoch);
  setBusy(true);setError('');
  try{const sid=await owner.current.ensureSession();if(current())await work(sid,current);}
  catch(e){if(current())setError(requestError(e));}
  finally{if(current()){flight.current=false;setBusy(false);}}
 }
 async function refresh(){await run(async(sid,current)=>{
  const preparing=pending.current;
  const [list,active,tasks]=await Promise.all([predictionApi.call<{models:PredictionModel[];unavailable:{id:string;reason:string}[]}>('models',{session_id:sid}),
   predictionApi.call<{current:PredictionReview|null}>(preparing?'locate':'current',{session_id:sid,...(preparing?{client_request_id:preparing.client_request_id}:{})}),predictionApi.call<{tasks:typeof history}>('history',{session_id:sid})]);
  if(current()){
   setModels(list.models);setUnavailable(list.unavailable);setHistory(tasks.tasks);
   if(active.current){pending.current=null;remember(active.current);}
   else if(preparing){pending.current=null;client.current=crypto.randomUUID();setError('已查询原请求键，尚无已受理配置。请核对输入后重新发送；没有执行预测。');}
  }
 });}
 useEffect(()=>{serial.current++;flight.current=false;setBusy(false);setBinding(null);setModels([]);setHistory([]);setModelId('');setError('');setUncertain(false);setTextDirty(false);pending.current=null;last.current='';client.current=crypto.randomUUID();
  if(session.enabled&&!session.loading&&session.projectId)void refresh();
  return()=>{serial.current++;};
 },[session.projectId,session.selectionEpoch,session.enabled,session.loading]);
 const model=models.find(m=>m.id===modelId)??(binding?.model.id===modelId?binding.model:undefined);
 const fixed=!!binding||!!pending.current||uncertain;
 function choose(id:string){
  if(busy||uncertain||pending.current||binding&&!['succeeded','failed'].includes(binding.task?.status??''))return;
  setBinding(null);client.current=crypto.randomUUID();last.current='';setTextDirty(false);setModelId(id);
  if(id!==modelId){setMapping('');setPath('');setTableId('');setPaths([]);setRegionsPath('');setUnit('');setKind('csv');}
  // A model may have just finished training after the initial project discovery.
  // Refresh read capabilities only; do not restore the old active terminal task
  // over this explicit new prediction selection.
  if(id&&!models.some(m=>m.id===id))void run(async(sid,current)=>{
   const list=await predictionApi.call<{models:PredictionModel[];unavailable:{id:string;reason:string}[]}>('models',{session_id:sid});
   if(current()){setModels(list.models);setUnavailable(list.unavailable);}
  });
 }
 async function submit(){
  if(!enabled||!session.canSend||session.state.pending||!session.content.trim())return;
  if(!modelId){setError('请先选择项目内已保存模型和新输入。');return;}
  const text=session.content;
  await run(async(sid,current)=>{
   if(binding?.task||uncertain)throw Error('请查询或核对原预测任务，不重复执行。');
   let r=binding;
   if(!r){
    const body=pending.current??{session_id:sid,client_request_id:client.current,model_id:modelId,name:(model?.name??'模型').slice(0,80)+' · 新数据预测',
     new_prediction_intent:true,source:{kind,path:kind==='csv'?path:null,table_id:kind==='table'?tableId:null,paths:kind==='envi'?paths:[],regions_path:kind==='envi'?regionsPath||null:null},
     ...(kind==='csv'&&mapping.trim()?{mapping:JSON.parse(mapping)}:{}),...(kind==='envi'&&unit?{wavelength_unit:unit}:{})};
    pending.current=body;r=await predictionApi.call<PredictionReview>('prepare',body);if(!current())return;pending.current=null;remember(r);
   }
   if(!r.draft)throw Error('原预测草稿不可读，请刷新。');
   const message=JSON.stringify([r.operation_ref,r.draft.revision,text]);if(last.current===message)throw Error('本条已发送，请接受参数更新或刷新原草稿。');
   last.current=message;let replied=false;
   await owner.current.request({content:boundExtractionAnswer(text,r.draft),workspace:{}},{preserveComposer:true,onReply:()=>{replied=true;}});
   if(!current())return;
   if(!replied){last.current='';throw Error('回复状态不确定，先核对原请求；未自动重发。');}
   if(owner.current.content===text){initialText.current='';owner.current.setContent('');setTextDirty(false);}
   else setTextDirty(true);
   const next=await predictionApi.call<PredictionReview>('review',{session_id:sid,operation_ref:r.operation_ref});if(current())remember(next);
  });
 }
 async function action(action:PredictionAction){
  if(!binding)return;const fixedBinding=binding;
  await run(async(sid,current)=>{
   if(['commit','accept-answer'].includes(action)&&(owner.current.content.trim()||textDirty||owner.current.state.pending))throw Error('请先发送并接受未发送修改，或清空后重新核验。');
   if(action==='commit'&&(!enabled||uncertain||fixedBinding.task||!fixedBinding.review_token))throw Error('只能明确执行当前已核验预测；已有任务请查询。');
   if(action==='commit')setUncertain(true);
   const body:Record<string,unknown>={session_id:sid,operation_ref:fixedBinding.operation_ref};
   if(['commit','cancel-draft','accept-answer'].includes(action))body.review_token=action==='accept-answer'?fixedBinding.draft_token:fixedBinding.review_token??fixedBinding.draft_token;
   if(action==='abandon')body.reason='用户明确放弃无法核对的原预测任务';
   const value=await predictionApi.call<PredictionReview>(action,body);if(!current())return;
   if(action==='cancel-draft'){setBinding(null);pending.current=null;client.current=crypto.randomUUID();last.current='';setTextDirty(false);setUncertain(false);}
   else{remember(value);if(action==='review'&&!owner.current.content.trim())setTextDirty(false);}
   const tasks=await predictionApi.call<{tasks:typeof history}>('history',{session_id:sid});if(current())setHistory(tasks.tasks);
  });
 }
 async function cancel(){
  // A separate request can signal the executing task while commit awaits its response.
  if(!binding)return;const epoch=session.currentEpoch();try{const sid=await session.ensureSession();await predictionApi.call('cancel',{session_id:sid,operation_ref:binding.operation_ref});if(session.isCurrentEpoch(epoch))setError('已请求停止；请查询或核对原任务确认停止结果。');}catch(e){if(session.isCurrentEpoch(epoch))setError(requestError(e));}
 }
 function newPrediction(){if(busy||uncertain||pending.current||binding&&!['succeeded','failed'].includes(binding.task?.status??''))return;setBinding(null);client.current=crypto.randomUUID();last.current='';setTextDirty(false);}
 async function view(reference:string){await run(async(sid,current)=>{const value=await predictionApi.call<PredictionReview>('task',{session_id:sid,operation_ref:reference});if(current())remember(value);});}
 return {models,unavailable,modelId,choose,model,kind,setKind,path,setPath,tableId,setTableId,paths,setPaths,regionsPath,setRegionsPath,mapping,setMapping,unit,setUnit,
  binding,busy,error,uncertain,textDirty,fixed,history,refresh,submit,action,cancel,newPrediction,view};
}
