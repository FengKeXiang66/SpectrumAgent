// Browser fixture: real React controls, scripted transport. No external model.
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import OperatorPromptTemplate from '../../src/components/assistant/OperatorPromptTemplate';
import {agent} from '../../src/components/assistant/api';
import type {AssistantSession} from '../../src/components/assistant/useSession';
const options=await (await fetch('/.runtime/prompt-options.json')).json();
const ids={project:'11111111-1111-4111-8111-111111111111',session:'22222222-2222-4222-8222-222222222222',cube:'33333333-3333-4333-8333-333333333333'};
let state:any=null;
const log:any[]=[];
(window as any).testLog=log;
agent.operatorPromptOptions=async(id,cube)=>{
  log.push({action:'options',id,cube});
  if((window as any).holdNext){(window as any).holdNext=false;await new Promise(resolve=>{(window as any).releaseOptions=resolve;});}
  return {...options,source:{cube_id:cube,annotation_version_id:'44444444-4444-4444-8444-444444444444'}};
};
agent.operatorPromptPreview=async(id,body)=>{
  log.push({action:'preview',id,body});
  if(body.params.zero_std==='invalid')throw {detail:'参数不符合共用目录 schema'};
  const row=options.operators.find((r:any)=>r.op===body.op&&r.identity.adapter.startsWith(body.adapter+'.'));
  const definition={template_version:options.template_version,project_id:ids.project,session_id:id,input:{cube_id:body.cube_id,annotation_version_id:body.annotation_version_id},operation:row.identity,params:body.params,purpose:body.purpose,execution_scope:'one_saved_image;no_training;baseline_plus_step_if_compare'};
  state={prompt_id:'55555555-5555-4555-8555-555555555555',original:definition,text:JSON.stringify(definition,null,2),verified:false,verification_id:null,final_definition:null,differences:[],semantics:row.semantics,conditions:{b01:'automatic'},schema:row.params_schema};
  return state;
};
agent.operatorPromptVerify=async(id,prompt,text)=>{
  log.push({action:'verify',id,prompt,text});
  let definition;
  try{definition=JSON.parse(text);}catch{throw {detail:'自由文字未核验'};}
  if(definition.handler||definition.operation.adapter!==state.original.operation.adapter)throw {detail:'意图冲突'};
  state={...state,text,verified:true,verification_id:'66666666-6666-4666-8666-666666666666',final_definition:definition,differences:definition.params.zero_std===state.original.params.zero_std?[]:[{field:'params.zero_std',before:state.original.params.zero_std,after:definition.params.zero_std}]};
  return state;
};
function App(){
  const [project,setProject]=useState(ids.project),[sid,setSid]=useState(ids.session),[cube,setCube]=useState(ids.cube);
  const epoch=project+sid+cube;
  (window as any).fixtureEpoch=epoch;
  const session={projectId:project,activeSessionId:sid,active:{id:sid},bootId:'fixture',canSend:true,
    workspace:{cube_id:cube},records:[{id:ids.cube,display_name:'测试影像'},{id:'77777777-7777-4777-8777-777777777777',display_name:'第二影像'}],
    state:{pending:null,entries:[]},ensureSession:async()=>sid,currentEpoch:()=>epoch,isCurrentEpoch:(e:any)=>e===(window as any).fixtureEpoch,
    request:async(body:any)=>{log.push({action:'send',project,sid,body});}} as unknown as AssistantSession;
  return <><button onClick={()=>setSid('88888888-8888-4888-8888-888888888888')}>切换会话</button>
    <button onClick={()=>setProject('99999999-9999-4999-8999-999999999999')}>切换项目</button>
    <button onClick={()=>setCube('77777777-7777-4777-8777-777777777777')}>切换工作区输入</button>
    <OperatorPromptTemplate key={project+sid} session={session} onClose={()=>log.push({action:'close'})}/></>;
}
createRoot(document.getElementById('root')!).render(<App/>);
