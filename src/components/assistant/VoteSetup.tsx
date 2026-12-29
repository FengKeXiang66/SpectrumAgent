import {useEffect,useState} from 'react';
import {projectResults,type ProjectResult} from '../project-results/api';
import {agent,type InferenceResult} from './api';
import type {OpenInferenceView} from './InferenceResultsView';
import type {Context,Destination,Entry} from './sidebar-catalog';
import type {AssistantSession} from './useSession';
import type {VoteMode} from './RegionVote';

export default function VoteSetup({session,ctx,onOpen,onVote,item}:{
  session:AssistantSession;ctx:Context;onOpen:(target:Destination)=>void;onVote?:OpenInferenceView;item:Entry;
}){
  const [runs,setRuns]=useState<ProjectResult[]>([]);
  const [result,setResult]=useState<InferenceResult>();
  const [run,chooseRun]=useState('');
  const [file,chooseFile]=useState(0);
  const [mode,chooseMode]=useState<VoteMode>('whole');
  const [message,setMessage]=useState('');
  const project=session.projectId,sid=session.activeSessionId;
  useEffect(()=>{
    if(!project||!sid||!ctx.current||ctx.blocked)return;
    let active=true;
    setMessage('正在读取推理记录…');
    void projectResults.list(project,{category:'inference',status:'succeeded',limit:20}).then(page=>{
      if(!active||page.project_id!==project)return;
      const rows=page.items.filter(r=>r.kind==='inference'&&r.session_id===sid&&r.parent_id);
      setRuns(rows);
      setMessage(rows.length?'':'最近记录中没有本会话已完成的推理，请从项目结果回到来源对话。');
    }).catch(()=>{if(active)setMessage('推理记录读取失败，请打开项目结果核对。');});
    return ()=>{active=false;};
  },[project,sid,ctx.current,ctx.blocked]);
  useEffect(()=>{
    const row=runs.find(r=>r.id===run);
    if(!sid||!row?.parent_id)return;
    let active=true;
    void agent.inferenceResult(sid,row.parent_id,run).then(r=>{
      if(!active)return;
      if(r.kind!=='envi'||r.task_type!=='classification'||r.run_id!==run||r.model_id!==row.parent_id)
        return setMessage('请选择 ENVI 分类结果。');
      setResult(r);chooseFile(r.files[0].file_index);setMessage('');
    }).catch(()=>{if(active)setMessage('无法核对推理归档。');});
    return ()=>{active=false;};
  },[sid,run,runs]);
  return <article className="tool-detail">
    <small>{item.group} · 本机计算</small><h3>{item.title}</h3><p>{item.summary}</p>
    <p>每个有效像元一票，无需过半。选定文件后在结果卡核对轮廓，再点击生成。</p>
    {message&&<p role="status">{message}</p>}
    {runs.length>0&&<label>本会话的推理记录<select value={run} onChange={e=>{chooseRun(e.target.value);setResult(undefined);setMessage('');}}>
      <option value="">选择 ENVI 分类记录</option>
      {runs.map(r=><option key={r.id} value={r.id}>{r.name} · {r.id.slice(0,8)}</option>)}
    </select></label>}
    {result&&<label>当前文件<select value={file} onChange={e=>chooseFile(Number(e.target.value))}>
      {result.files.map(f=><option key={f.file_index} value={f.file_index}>{f.relative_path??f.name}</option>)}
    </select></label>}
    <label>生成后显示<select value={mode} onChange={e=>chooseMode(e.target.value as VoteMode)}>
      <option value="whole">整区投票染色</option><option value="valid">仅有效像元区域染色</option>
    </select></label>
    <div className="tool-actions">
      <button disabled={ctx.blocked||!ctx.current||!result||!onVote} onClick={()=>result&&onVote?.(result,file,mode)}>打开结果并核对轮廓</button>
      <button disabled={ctx.blocked||!project} onClick={()=>onOpen('results')}>查看项目结果</button>
    </div>
  </article>;
}
