import {useEffect,useRef,useState} from 'react';
import {agent} from './api';
import type {AssistantSession} from './useSession';
import {formCommand,type EditorState} from './preprocessing-form';
import type {Values} from './tool-parameters';

type Props={
  session:AssistantSession;ready:boolean;scope:string;params:Values;invalid:boolean;
  edits:Record<string,string>;setEdits(edits:Record<string,string>):void;modelKind?:string;
};
export function trainingCommand(data:EditorState,params:Values,index:number,form_id:string){
  const mode=data.comparison?'candidate':params.kind?'model':index?'replace':'append';
  return formCommand({kind:'classification',action:'update',form_id,draft_id:data.draft_id,
    expected_revision:data.revision,change:{goal_version:data.goal_version,mode,...(index?{index}:{}),value:params}});
}

export default function TrainingChange({session,ready,scope,params,invalid,modelKind,edits,setEdits}:Props){
  const [data,setData]=useState<EditorState>();
  const [index,position]=useState(0);
  const [message,note]=useState('');
  const [busy,setBusy]=useState(false);
  const running=useRef(false),live=useRef(false);
  const loaded=useRef('');
  const latest=useRef(scope);latest.current=scope;
  const hydrated=useRef<Record<string,string>>({});
  const sid=session.activeSessionId;
  const grid=data?.comparison;
  const revision=session.active?.workflow_state?.training_draft?.revision;
  const valid=data&&ready&&loaded.current===scope&&revision===data.revision;
  const dirty=()=>session.editorBuffers?.current.has(JSON.stringify([session.projectId,sid,'classification']));
  useEffect(()=>{live.current=true;return ()=>{live.current=false;};},[]);
  const current=()=>live.current&&session.isCurrentEpoch(session.selectionEpoch);
  async function read(){
    if(!sid||!ready||running.current||!current())return;
    if(dirty())return note('训练表单有未提交的修改，请先处理。');
    running.current=true;setBusy(true);setData(undefined);note('');position(0);
    try{
      const row=await agent.preprocessingEditor(sid,'classification');
      if(!current()||latest.current!==scope)return;
      if(row.draft_id!==sid||row.busy||row.revision!==revision||row.goal_version==null||
        row.task_type!==session.active?.workflow_state?.training_draft?.task_type)
        return note('草稿已切换、忙碌或修订不符，请刷新会话。');
      if(modelKind&&row.model&&(row.model.kind??'plsda')===modelKind){
        const existing=Object.fromEntries(Object.entries(row.model).map(([k,v])=>[k,JSON.stringify(v)]));
        const modified=Object.fromEntries(Object.entries(edits).filter(([k,v])=>hydrated.current[k]!==v));
        hydrated.current=existing;
        setEdits({...existing,...modified});
      }
      loaded.current=scope;setData(row);
    }catch{if(current())note('读取草稿失败，请重试。');}
    finally{running.current=false;if(current())setBusy(false);}
  }
  async function apply(){
    if(!sid||!valid||invalid||running.current||!current())return;
    if(dirty())return note('训练表单有未提交的修改，请先处理。');
    running.current=true;setBusy(true);note('');
    const form=crypto.randomUUID();
    try{
      await session.request({content:trainingCommand(data,params,index,form)});
      if(!current())return;
      const after=await agent.preprocessingEditor(sid,'classification');
      if(!current())return;
      if(after.draft_id!==sid||!after.last_form_ok||after.last_form_id!==form||after.revision==null||
         after.preflight_ready==null||data.revision==null||![data.revision,data.revision+1].includes(after.revision))
        return note('未核实本次写入，请检查对话回执并重新读取草稿。');
      note((after.revision===data.revision?'无变更，仍为修订 '+after.revision:'草稿修订 '+data.revision+' → '+after.revision)+
        (after.preflight_ready?'。预检可核对。':'。预检有待补项，请查看对话方案。')+'未启动训练。');
    }catch{if(current())note('提交结果未知，请核对会话和最新草稿，不自动重发。');}
    finally{running.current=false;if(current()){setData(undefined);setBusy(false);}}
  }
  const impact=modelKind?(data?.model?.kind??'plsda')===modelKind?'更新当前模型参数':'替换模型':
    index?'替换第 '+index+' 步':'追加第 '+((data?.steps.length??0)+1)+' 步';
  const unsupported=grid&&(modelKind?!['lda','plsda','svm','rf'].includes(modelKind):
    params.op==='savgol'&&(!params.derivative||params.mode!=='interp'||params.window!==(grid.window??5)||params.polyorder!==(grid.polyorder??2))
    ||params.op==='snv'&&params.ddof!==1);
  return <fieldset disabled={busy}><legend>实验训练草稿</legend>
    <button type="button" disabled={!ready} onClick={()=>void read()}>读取当前草稿</button>
    {!ready&&!busy&&<p>需当前任务类型匹配且草稿可编辑。</p>}
    {busy&&<p role="status">正在核对草稿…</p>}
    {message&&<p role="status">{message}</p>}
    {data&&!valid&&!busy&&<p>会话或修订已变化，请重新读取。</p>}
    {valid&&<>
      <p>修订 {data.revision} · {data.task_type==='regression'?'回归':'分类'}</p>
      <small>当前模型 {JSON.stringify(data.model)}</small>
      <ol>{data.steps.map((s,i)=><li key={i}>{s.op}{index===i+1&&<small>{JSON.stringify(s)}</small>}</li>)}</ol>
      {!modelKind&&!grid&&<label>修改位置<select value={index} onChange={e=>position(Number(e.target.value))}>
        <option value={0}>追加至末尾</option>
        {data.steps.map((s,i)=><option key={i} value={i+1}>替换第 {i+1} 步 · {s.op}</option>)}
      </select></label>}
      {grid?<div className="tool-note">当前候选 {grid.preprocessing.join(' / ')} × {grid.models.join(' / ')}
        <p>将{modelKind?'模型':'预处理'}候选收为所选一项，保留另一维度。仅接受现有候选预设，参数不符会拒绝。</p>
        {unsupported&&<p role="alert">候选仅支持默认 SNV、SG 一或二阶导（窗口 {grid.window??5}，阶数 {grid.polyorder??2}）及预设分类模型。请在对话方案中调整候选。</p>}</div>:
        <strong>{impact}，保留{modelKind?'原预处理链':'模型及其他步骤'}。</strong>}
      {!invalid&&<p>本次配置 {JSON.stringify(params)}</p>}
      <p>保留数据来源、分组、划分和封存。变更后旧确认失效，重新预检。拟合仅限训练折或训练集。</p>
      <button type="button" className="tool-fill" disabled={invalid||!!unsupported} onClick={()=>void apply()}>确认修改并重新预检</button>
    </>}
  </fieldset>;
}
