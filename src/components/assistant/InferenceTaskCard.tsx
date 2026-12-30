import { useEffect, useState } from 'react';
import './prediction.css';
import {predictionCounts} from './prediction-guide';
import { invoke } from '@tauri-apps/api/core';
import { InferenceFileTable, InferenceSummary, type OpenInferenceView } from './InferenceResultsView';
import { save } from '@tauri-apps/plugin-dialog';
import { agent, type InferenceStatus, type InferenceResult } from './api';
import type { GuideTaskUpdate } from './workflow-guide';

export function PredictionOverview({result}:{result:InferenceResult}){
  const files=result.files;
  const n=files.reduce((sum,row)=>sum+row.classified,0);
  const skipped=files.reduce((sum,row)=>sum+row.excluded,0);
  const measured=files.reduce((sum,row)=>sum+(row.row_counts?.matched_truth_rows??0),0);
  const score=measured&&measured<=n&&measured===result.metrics?.n?result.metrics:undefined;
  const classes=score?.per_class??[];
  const weak=score&&classes.reduce((sum,row)=>sum+row.support,0)===measured&&
    classes.every(row=>!row.support||row.recall!=null&&row.recall>=0&&row.recall<=1)
    ?classes.filter(row=>row.support>0&&row.recall!==1).sort((a,b)=>a.recall!-b.recall!)[0]:undefined;
  const entries=predictionCounts(result.classes,files);
  const warnings=[...new Set(files.flatMap(file=>file.input_note?[file.input_note]:[]))];
  return <section className="prediction-overview" aria-label="预测概览">
    <p>共预测 <strong>{n.toLocaleString('zh-CN')}</strong> 条光谱{skipped>0&&'，另有 '+skipped+' 条未分类'}。</p>
    {entries.slice(0,5).map(row=><div key={row.id}>
      <span title={row.label}>{row.label}</span>
      <progress value={row.count} max={Math.max(1,n)} aria-label={row.label}/>
      <span>{row.count.toLocaleString('zh-CN')} 条 · {n?(row.count*100/n).toFixed(1)+'%':'—'}</span>
    </div>)}
    {entries.length>5&&<small>其余 {entries.length-5} 类见下方明细。</small>}
    {warnings.map(note=><p key={note} className="draft-advice">{note}</p>)}
    {files.some(file=>file.conflict)&&<p role="alert">输入光谱与建模声明不一致，请先查看明细。</p>}
    {score&&score.accuracy!=null?<p>与 {measured} 条已知标签对照，准确率 {(score.accuracy*100).toFixed(2)}%。仅供复核。</p>:
      <p>类别占比按光谱条数计算。{measured?'已匹配部分标签，请在明细中核对评价结果。':'没有匹配的真实标签，无法评价精度。'}</p>}
    {weak&&weak.recall!=null&&<p className="draft-advice">建议先核对{weak.name}，实际 {weak.support} 条，识别出 {Math.round(weak.recall*weak.support)} 条（召回率 {(weak.recall*100).toFixed(2)}%）。</p>}
  </section>;
}

const labels:Record<string,string>={queued:'等待执行',running:'执行中',succeeded:'已完成',failed:'失败',cancelled:'已停止',interrupted:'已中断'};
const phases:Record<string,string>={checking:'核对输入与归档模型',preparing:'准备前景与输入预览',predicting:'预处理与预测',reporting:'保存结果与来源核验'};
const terminal=new Set(['succeeded','failed','cancelled','interrupted']);
export default function InferenceTaskCard({sessionId,modelId,runId,enabled,onView,onStatus}:{sessionId:string;modelId:string;runId:string;enabled:boolean;onView?:OpenInferenceView;onStatus?:GuideTaskUpdate}) {
  const [status,setStatus]=useState<InferenceStatus|null>(null),[result,setResult]=useState<InferenceResult|null>(null);
  const [stopping,setStopping]=useState(false);
  const [error,setError]=useState(''),[refresh,setRefresh]=useState(0);
  useEffect(()=>{
    if(!enabled)return;
    let active=true;let timer:ReturnType<typeof setTimeout>;
    setError('');setStatus(null);setResult(null);
    const poll=async()=>{
      try {
        const value=await agent.inferenceStatus(sessionId,modelId,runId);
        if(!active)return;
        if(value.run_id!==runId||value.model_id!==modelId)throw new Error('任务身份不一致');
        setStatus(value);
        if(value.cancel_requested||terminal.has(value.status)){setStopping(false);setError('');}
        onStatus?.(sessionId,runId,value.status);
        if(value.status==='succeeded'&&!value.error) {
          const saved=await agent.inferenceResult(sessionId,modelId,runId);
          if(active){if(saved.run_id!==runId||saved.model_id!==modelId)throw new Error('结果身份不一致');setResult(saved);}
        } else if(!terminal.has(value.status))timer=setTimeout(()=>void poll(),750);
      } catch {if(active)setError('推理任务或结果读取失败，请重试；不会重复提交。');}
    };
    void poll();return()=>{active=false;clearTimeout(timer);};
  },[sessionId,modelId,runId,enabled,refresh,onStatus]);
  const compact=result?.kind==='csv'&&result.task_type==='classification';
  const detail=result&&<>
    <details><summary>模型校验值</summary><code>{result.model_sha256}</code></details>
    <InferenceSummary result={result}/>
    <InferenceFileTable result={result} rows={result.files.slice(0,10)}
      onSelect={onView?row=>onView(result,row.file_index):undefined}/>
  </>;
  return <section className="experiment-task-card" aria-label="推理任务">
    <h3>{!result?'模型预测':result.task_type==='regression'?'回归预测':'分类预测'} · {status?labels[status.status]:'正在查询'}</h3>
    {!result&&<p>已用时 {Math.floor(status?.elapsed_seconds??0)} 秒</p>}
    {status&&!result&&<p>{phases[status.phase]??status.phase}；{status.phase==='checking'?'已核对':'已完成'} {status.phase==='checking'?(status.checked_files??0):status.completed_files}/{status.total_files} 个文件。
      {status.total_rows>0&&`当前文件已处理 ${status.completed_rows}/${status.total_rows} ${status.kind==='envi'?'图像行':'条光谱'}。`}</p>}
    {status?.cancel_requested&&!terminal.has(status.status)&&<p role="status">已请求停止，等待当前数据批次结束。</p>}
    {status?.status==='interrupted'&&<p role="alert">原任务已中断，请核对归档。系统不会自动重算，重试需重新审阅并确认。</p>}
    {status?.error==='INFERENCE_RESULT_NEEDS_REVIEW'&&<p role="alert">原任务已完成，但结果文件缺失或与回执不符，请核对归档。</p>}
    {status?.status==='failed'&&<p role="alert">推理失败（{status.error}）。已保存的产物保留，重试需重新审阅并确认。</p>}
    {status?.status==='cancelled'&&<p role="status">后台任务已停止，已保存的产物保留。</p>}
    {error&&<p role="alert">{error}<button disabled={!enabled} onClick={()=>setRefresh(x=>x+1)}>重新查询</button></p>}
    {status?.can_cancel&&!terminal.has(status.status)&&<button disabled={!enabled||stopping||status.cancel_requested} onClick={async event=>{
      event.currentTarget.disabled=true;
      setStopping(true);
      try{
        const receipt=await agent.cancelInference(sessionId,modelId,runId);
        if(receipt.run_id!==runId||receipt.model_id!==modelId)throw Error();
        if(!receipt.cancel_requested&&['running','queued'].includes(receipt.status))throw Error();
        setRefresh(x=>x+1);
      }catch{setStopping(false);setError('停止请求未确认，请重新查询。');}
    }}>{stopping?'正在请求停止…':'请求停止推理'}</button>}
    {result&&<>
      {Boolean(result.excluded_files?.length)&&<details><summary>按范围排除 {result.excluded_files?.length} 幅原图</summary>
        <ul>{result.excluded_files?.map((item,index)=><li key={index}>{item.file} · {item.reason}</li>)}</ul>
      </details>}
      {result.task_type==='regression'&&<p>导出包中的 predictions.csv 包含每条光谱的连续预测值。</p>}
      {compact?<><PredictionOverview result={result}/>
        <details className="draft-details"><summary>查看各表明细和评价依据</summary>{detail}</details></>:
        <><p>评价单位：{result.evaluation_unit==='region'?(result.kind==='envi'?'标注区域（训练）→ 单像元染色（推理）':'标注区域'):result.evaluation_unit==='center_pixel'?'中心像元':'光谱记录'}</p>{detail}</>}
      <div className="work-actions">
        {onView&&<button onClick={()=>onView(result)}>{compact?'查看逐条预测':'查看全部文件（'+result.files.length+'）'}</button>}
      </div>
      <InferenceExports result={result} enabled={enabled} ensureSession={async()=>sessionId}/>
    </>}
    {status&&!terminal.has(status.status)&&<p>停止回复后，推理仍会继续。</p>}
  </section>;
}

export function InferenceExports({result,enabled,ensureSession}:{
  result:InferenceResult;enabled:boolean;ensureSession:()=>Promise<string>;
}){
  const {model_id:modelId,run_id:runId}=result;
  const [saving,setSaving]=useState(false),[message,setMessage]=useState('');
  async function openReport(){
    setSaving(true);setMessage(result.kind==='envi'?'正在核验报告并准备区域投票图…':'正在核验报告。');
    try{
      const sessionId=await ensureSession();
      const prepared=await agent.prepareInferenceReport(sessionId,modelId,runId);
      if(!prepared.ready)throw new Error('报告尚未就绪');
      await invoke('open_inference_report',{sessionId,modelId,runId});
      setMessage('');
    }catch(error){
      setMessage(typeof error==='string'?error:error&&typeof error==='object'&&'detail' in error
        ?String(error.detail):'无法生成或打开报告。');
    }finally{setSaving(false);}
  }
  async function exportResults(){
    setSaving(true);setMessage('');
    try{
      const path=await save({title:'保存推理结果包',defaultPath:`inference-${runId.slice(0,8)}.zip`,filters:[{name:'ZIP',extensions:['zip']}]});
      if(!path)return;
      await agent.inferenceExport(await ensureSession(),modelId,runId,path);
      setMessage('已保存推理结果包。');
    }catch(e){setMessage(e&&typeof e==='object'&&'detail' in e?String(e.detail):'导出失败，请选择新的文件名后重试。');}
    finally{setSaving(false);}
  }
  return <div className="work-actions">
      {(result.kind==='envi'||!!result.artifacts?.['report.html'])&&<button disabled={!enabled||saving} onClick={()=>void openReport()}>
        {result.kind==='envi'?'打开对比报告（HTML）':'打开预测报告（HTML）'}</button>}
      <button data-chat-step="export" data-chat-id={runId} disabled={!enabled||saving} onClick={()=>void exportResults()}>导出预测结果包</button>
      {result.kind!=='csv'&&!!result.artifacts?.['report.html']&&<p>结果包包含光谱预测报告 report.html。</p>}
      <p>{result.kind==='csv'?'导出包包含逐条预测、预测报告和对应模型的 B 报告。':result.task_type==='regression'?'包含逐光谱预测值 CSV 与原始输出 NPZ。':result.kind==='npz'?'包含逐光谱分类 CSV 与各类模型分数 NPZ。':'在原推理会话中，报告会自动对比输入伪彩、逐像元分类和可核验的区域投票图。结果包保留原始 NPZ 和 PNG，解压后双击 report.html 查看。'}</p>
      {message&&<p role="status">{message}</p>}
  </div>;
}

export function InferenceHistory({sessionId,modelId,enabled,onView}:{sessionId:string;modelId:string;enabled:boolean;onView?:OpenInferenceView}) {
  const [rows,setRows]=useState<InferenceStatus[]>([]),[open,setOpen]=useState(false),[selected,setSelected]=useState(''),[error,setError]=useState(''),[refresh,setRefresh]=useState(0);
  const [selecting,setSelecting]=useState(false);
  async function focus(runId:string){
    setSelecting(true);setError('');
    try{
      const state=await agent.focusInference(sessionId,modelId,runId);
      if(state.run_id!==runId||state.model_id!==modelId)throw new Error('推理记录身份不一致');
      setSelected(runId);
    }catch{setError('无法选中该次推理，请重试。');}
    finally{setSelecting(false);}
  }
  useEffect(()=>{
    let active=true;
    if(open&&enabled){setError('');void agent.inferenceHistory(sessionId,modelId).then(value=>{if(active)setRows(value.items);}).catch(()=>{if(active)setError('推理历史读取失败，请刷新。');});}
    return()=>{active=false;};
  },[open,sessionId,modelId,enabled,refresh]);
  return <details open={open} onToggle={e=>setOpen(e.currentTarget.open)}><summary>该模型的推理记录（最近20条）</summary>
    {open&&<><button disabled={!enabled} onClick={()=>setRefresh(x=>x+1)}>刷新推理记录</button>{error&&<p role="alert">{error}</p>}
      {!rows.length&&<p>暂无推理记录。</p>}{rows.map(row=><button key={row.run_id} disabled={!enabled||selecting}
        aria-pressed={selected===row.run_id} onClick={()=>void focus(row.run_id)}>{row.run_id.slice(0,8)} · {row.cancel_requested&&!terminal.has(row.status)?'已请求停止':labels[row.status]}{row.error==='INFERENCE_RESULT_NEEDS_REVIEW'?' · 待核对':''}</button>)}
      {selected&&<InferenceTaskCard key={selected} sessionId={sessionId} modelId={modelId} runId={selected} enabled={enabled} onView={onView}/>}</>}
  </details>;
}
