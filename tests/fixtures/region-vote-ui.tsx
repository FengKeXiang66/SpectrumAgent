// Synthetic integration mount. The local fixture only forwards this run's fixed routes.
import {useState} from 'react';
import {createRoot} from 'react-dom/client';
import '../../src/ui/tokens.css';
import '../../src/ui/components.css';
import '../../src/screen-styles';
import '../../src/style.css';
import '../../src/components/assistant/assistant.css';
import '../../src/components/assistant/tool-panel.css';
import InferenceTaskCard from '../../src/components/assistant/InferenceTaskCard';
import InferenceViewer from '../../src/components/assistant/InferenceResultsView';
import {ToolBrowser} from '../../src/components/assistant/ToolPanel';

async function start(){
  const {sid,model,run,project,catalog}=await (await fetch('/fixture')).json();
  window.__TAURI_INTERNALS__={invoke:async(cmd,{request,sessionId,modelId,runId})=>{
    if(cmd==='plugin:dialog|save')return 'synthetic.zip';
    if(cmd==='open_inference_report'){
      request={op:'inference_report_location',id:sessionId,model_id:modelId,run_id:runId};
    }else if(cmd!=='agent_forward')throw Error(cmd);
    const response=await fetch('/invoke',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(request)});
    const data=await response.json();
    if(!response.ok)throw data;
    if(cmd==='open_inference_report')document.body.dataset.report=data.report_sha256;
    return data;
  }};
  const session={projectId:project,enabled:true,active:{id:sid,project_id:project},activeSessionId:sid,
    content:'',records:[],state:{entries:[]},isCurrentEpoch:()=>true};
  function App(){
    const [view,open]=useState(null);
    const show=(result,fileIndex,voting)=>open({result,fileIndex,voting});
    return <div className="app-main"><div className="assistant-s01" style={{display:'grid',gridTemplateColumns:'minmax(0,1fr) 330px',gap:16,padding:16,height:'100vh',background:'#f0f4f6'}}>
      <main className="work-panel assistant-s01-center" style={{background:'white',borderRadius:12,padding:18,overflow:'auto'}}>
        <h2>分类推理 · 合成影像</h2>
        {view?<InferenceViewer sessionId={sid} {...view}/>:<InferenceTaskCard sessionId={sid} modelId={model} runId={run} enabled onView={show}/>}
      </main>
      <aside className="assistant-s01-right" style={{background:'white',borderRadius:12,padding:12,overflow:'auto'}}><h3>算子与工具</h3>
        <ToolBrowser active session={session} catalog={catalog} onVote={show}/>
      </aside>
    </div></div>;
  }
  createRoot(document.getElementById('root')).render(<App/>);
}
void start();
