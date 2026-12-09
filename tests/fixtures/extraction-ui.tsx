// Real production component -> real authenticated HTTP; IPC/dialog only adapted.
import {useRef,useState} from 'react';
import {createRoot} from 'react-dom/client';
import ExtractionPanel from '../../src/components/assistant/ExtractionPanel';
import {extractions} from '../../src/components/assistant/extraction-api';
import {spectralTables} from '../../src/components/assistant/spectral-table-api';
import type {AssistantSession} from '../../src/components/assistant/useSession';
import {parseSse} from '../../src/components/assistant/sse';
import '../../src/components/assistant/assistant.css';
const config=await (await fetch('/.runtime/n06a-ui.json')).json();
async function http(path:string,body?:unknown){
  const r=await fetch(config.base+path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer '+config.token,'Content-Type':'application/json'},...(body===undefined?{}:{body:JSON.stringify(body)})});
  if(!r.ok)throw await r.json();return r;
}
extractions.call=async(action,body)=>(await http('/api/v1/agent/extractions/'+action,body)).json();
spectralTables.call=async(action,body)=>(await http('/api/v1/agent/spectral-tables'+(action==='list'?'':'/'+action),body)).json();
(window as any).__TAURI_INTERNALS__={invoke:async(command:string,args:any)=>{
  if(command==='plugin:dialog|save')return '/browser-test/'+args.options.defaultPath;
  throw Error('Unsupported fixture command '+command);
}};
spectralTables.download=async(id,filename)=>{
  const response=await http(`/api/v1/agent/spectral-tables/${id}/files/${filename}`);
  const raw=await response.arrayBuffer();
  await fetch(config.base+'/__smoke/download/'+filename,{method:'POST',headers:{Authorization:'Bearer '+config.token},body:raw});
  return {saved:true,bytes:raw.byteLength};
};
function Fixture(){
  const [index,setIndex]=useState(0),[epoch,setEpoch]=useState(0),[entries,setEntries]=useState<any[]>([]),[busy,setBusy]=useState(false);
  const scope=useRef(0);scope.current=epoch;
  const session={projectId:config.project,activeSessionId:config.sessions[index],active:{id:config.sessions[index],title:'提取验证'},
    enabled:true,canSend:!busy,loading:false,state:{pending:null,busy,entries},bootId:'isolated-ui',selectionEpoch:epoch,
    workspace:{cube_id:config.cube},ensureSession:async()=>config.sessions[index],currentEpoch:()=>scope.current,isCurrentEpoch:(e:number)=>scope.current===e,
    request:async(body:any)=>{
      const ticket=scope.current;setBusy(true);
      try{
        const response=await http('/api/v1/agent/sessions/'+config.sessions[index]+'/messages',{content:body.content,request_id:crypto.randomUUID(),...(body.workspace?.cube_id?{workspace:body.workspace}:{})});
        const events=parseSse(await response.text());if(scope.current===ticket)setEntries(v=>[...v,...events]);
      }finally{if(scope.current===ticket)setBusy(false);}
    }} as unknown as AssistantSession;
  return <main style={{maxWidth:780,margin:'24px auto',fontFamily:'system-ui',color:'#203448'}}>
    <header><h1>编排助手</h1><p>项目：N06a 浏览器验证 · 当前对话 {index+1}</p>
      <button onClick={()=>{setIndex(v=>(v+1)%config.sessions.length);scope.current++;setEpoch(scope.current);setEntries([]);setBusy(false);}}>切换验证会话</button></header>
    <section className="assistant-bar" style={{height:'75vh'}}><div className="assistant-content">
      <ExtractionPanel session={session}/>
      <section aria-label="助手对话">{entries.filter(e=>['clarify','done','error'].includes(e.event)).map((e,i)=><p key={i}>{e.data.question??e.data.content??e.data.detail}</p>)}</section>
    </div><footer style={{padding:12}}>正常对话输入栏所在区域（验证页仅使用上方提取输入）</footer></section>
    <small>验证环境：真实本地后端与文件；ScriptedModel；浏览器替代原生 IPC／保存对话框。</small>
  </main>;
}
createRoot(document.getElementById('root')!).render(<Fixture/>);
