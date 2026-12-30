import ModelSearchResult,{recommendation} from './ModelSearchResult';
import type { SendAction } from './ui-actions';
import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { agent, type StudyCandidate, type StudyResult, type StudyStatus } from './api';
import { RegressionRanking, CandidateSort, CandidateTable, pct, topCandidates, StudyProtocol } from './StudyLeaderboard';
import { accuracyGap, compatibleCandidates, hasPrecisionRecall, modelLabel, sortCandidates, type CandidateSortKey } from './study-ranking';

const labels={queued:'排队中',running:'运行中',succeeded:'已完成',failed:'失败',cancelled:'已停止',interrupted:'已中断'};
const grouping:Record<string,string>={region:'图内按区域探索性分组（同图非独立）',image:'按原图探索性分组（实物独立性未知）',sample:'实物分组',batch:'批次分组',npz_group:'NPZ 分组字段',exploratory:'探索性分层，实物分组未知'};

type PlsCandidate = StudyCandidate & {n_components:number};
const plsCandidate=(row:StudyCandidate):row is PlsCandidate=>
  (row.model_kind??'plsda')==='plsda' && row.n_components!=null && row.cv_f1!==undefined && !row.error;

function Curve({rows}:{rows:PlsCandidate[]}) {
  const ref=useRef<HTMLCanvasElement>(null);
  useEffect(()=>{
    const ctx=ref.current?.getContext('2d');
    if(!ctx || !rows.length)return;
    const values=[...rows].sort((a,b)=>a.n_components-b.n_components);
    const left=56, right=616, top=16, bottom=174;
    ctx.clearRect(0,0,640,220);
    ctx.font='14px sans-serif';
    ctx.fillStyle='#3c4b58';
    for(const value of [0,.25,.5,.75,1]){
      const y=bottom-value*(bottom-top);
      ctx.strokeStyle='#d1dce5';ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();
      ctx.fillText(Math.round(value*100)+'%',7,y+5);
    }
    const first=values[0].n_components,last=values[values.length-1].n_components;
    const x=(value:number)=>first===last?(left+right)/2:left+(value-first)/(last-first)*(right-left);
    for(const item of values.filter((_,i)=>i===values.length-1||i%Math.max(1,Math.ceil(values.length/13))===0)){
      ctx.fillText(String(item.n_components),x(item.n_components)-4,bottom+19);
    }
    ctx.fillText('PLS-DA 潜变量',268,215);
    for(const [key,color] of [['train_f1','#b45309'],['cv_f1','#1260a1']] as const){
      ctx.strokeStyle=color;ctx.fillStyle=color;ctx.lineWidth=2.5;ctx.beginPath();
      values.forEach((row,i)=>{
        const px=x(row.n_components), py=bottom-(row[key]??0)*(bottom-top);
        if(i===0)ctx.moveTo(px,py);else ctx.lineTo(px,py);
      });
      ctx.stroke();
      values.forEach(row=>{
        ctx.beginPath();ctx.arc(x(row.n_components),bottom-(row[key]??0)*(bottom-top),3,0,Math.PI*2);ctx.fill();
      });
    }
  },[rows]);
  return <figure style={{margin:'0.8rem 0'}}>
    <figcaption>Macro-F1 · <span style={{color:'#1260a1'}}>验证折</span> · <span style={{color:'#b45309'}}>训练折拟合</span></figcaption>
    <canvas ref={ref} width={640} height={220} style={{width:'100%'}} aria-label="潜变量与训练折及验证折 Macro-F1 曲线"/>
  </figure>;
}

function ValidationSummary({best}:{best:StudyCandidate}) {
  const gap=accuracyGap(best);
  return <>
    <dl className="study-scores">
      <div><dt>交叉验证准确率</dt><dd>{pct(best.cv_accuracy)}</dd>
        {best.cv_accuracy_sd!=null&&<small>± {pct(best.cv_accuracy_sd)}</small>}</div>
      <div><dt>交叉验证 Macro-F1</dt><dd>{pct(best.cv_f1)}</dd>
        {best.cv_f1_sd!=null&&<small>± {pct(best.cv_f1_sd)}</small>}</div>
      <div><dt>训练准确率</dt><dd>{pct(best.train_accuracy)}</dd><small>训练折拟合</small></div>
      <div className={gap?.highlight?'study-gap-alert':''}><dt>泛化差距</dt><dd>{gap?.text??'—'}</dd>
        <small>{gap?'个百分点':'缺少可比数据'}</small></div>
    </dl>
    {gap?.highlight&&<p className="study-gap-note">训练准确率高出验证准确率 {gap.text.slice(1)} 个百分点。请关注过拟合风险，并检查各折的样本分布。</p>}
    <p>交叉验证精确率 {pct(best.cv_precision)} · 召回率 {pct(best.cv_recall)}</p>
  </>;
}

export function StudyHighlights({result,enabled=false,send}:{result:StudyResult;enabled?:boolean;send?:SendAction}) {
  const candidates=compatibleCandidates(result);
  const best = candidates.find(row=>row.id===result.best);
  const sample=result.evaluation_target==='sample';
  if(!best)return <p>没有有效候选，不能采用；请查看各折缺失类别与排除明细。</p>;
  return <section className="study-highlights"><h4>{sample?'实物 pooled OOF ':''}最高分候选 {best.id}</h4>
    <p>{best.name} · {modelLabel(best)}</p>
    {sample?<p>实物 OOF Macro-F1 {pct(best.cv_f1)} · 精确率 {pct(best.cv_precision)} · 召回率 {pct(best.cv_recall)} · 准确率 {pct(best.cv_accuracy)}</p>
      :<ValidationSummary best={best}/>}
    {sample&&<p>纳入 {best.sample_oof?.included} / {best.sample_oof?.total} 个实物。折间 F1 均值 {pct(best.fold_f1_mean)}，标准差 {pct(best.fold_f1_sd)}（辅助）。</p>}
    {send&&<button disabled={!enabled} onClick={()=>send({kind:'study_adopt',study_id:result.study_id,candidate_id:best.id})}>采用最高分候选并审阅训练方案</button>}
  </section>;
}

export function ReportComparison({result,variant,send,enabled,onView}:{result:StudyResult;variant:string;send:SendAction;enabled:boolean;onView:()=>void}){
  const best=compatibleCandidates(result).find(row=>row.id===result.best);
  const valid=compatibleCandidates(result).filter(r=>!r.error&&!r.error_code&&Number.isFinite(r.cv_f1)&&r.model_kind==='plsda');
  const rows=[false,true].map(processed=>valid.filter(r=>!!r.preprocessing.length===processed)
    .sort((a,b)=>b.cv_f1!-a.cv_f1!||Number(b.id===result.best)-Number(a.id===result.best)||a.id-b.id)[0]);
  const label=(row:StudyCandidate)=>row.preprocessing.length?variant:'原谱';
  if(!best||!rows.includes(best)||!rows.every(r=>r!==undefined))return <><p>两种处理方式未能全部完成验证，请检查候选详情。</p>
    <button onClick={onView}>查看对比详情</button></>;
  const different=rows.some(r=>r.cv_accuracy!=null&&best.cv_accuracy!=null&&r.cv_accuracy>best.cv_accuracy);
  return <div className="profile-comparison">
    <strong>建议先试{label(best)} · PLS-DA · {best.n_components} 个潜变量</strong>
    <p>按宏平均 F1 选择，各类同等重要。{different?'另一方案的准确率更高，建议再核对各类召回率。':''}</p>
    <div className="experiment-table"><table><thead><tr><th>方案</th><th>潜变量</th><th>宏平均 F1</th><th>准确率</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.id} aria-current={r.id===best.id}>
        <th scope="row">{label(r)}</th><td>{r.n_components}</td><td>{r.cv_f1!.toFixed(3)}</td><td>{pct(r.cv_accuracy)}</td>
      </tr>)}</tbody></table></div>
    <p>每种方案展示得分最高的参数。以上为训练集 {result.folds} 折验证结果，未使用测试集。</p>
    {result.component_upper_reached&&<p>最高分出现在本次潜变量上限，可扩大范围再比较。</p>}
    <div className="work-actions">
      <button className="draft-primary" disabled={!enabled} onClick={()=>send({kind:'study_adopt',study_id:result.study_id,candidate_id:best.id})}>采用并核对训练方案</button>
      <button onClick={onView}>查看全部候选</button>
    </div>
  </div>;
}

export type StudyPick=RefObject<{id:string;candidate:number}|null>;
export default function StudyCard({sessionId,id,enabled,send,onView,onStatus,canResume,revisionToResume,canAdopt=true,comparison,search,pickRef,onExpand}:{
  comparison?:string;search?:boolean;pickRef?:StudyPick;onExpand?:()=>void;sessionId:string;id:string;enabled:boolean;canResume?:boolean;
  revisionToResume?:number;canAdopt?:boolean;
  send:SendAction;onView:(result:StudyResult)=>void;onStatus?:import('./workflow-guide').GuideTaskUpdate}) {
  const [sort,setSort]=useState<CandidateSortKey>('balanced');
  const [state,setState]=useState<StudyStatus|null>(null),[result,setResult]=useState<StudyResult|null>(null);
  const [stopping,setStopping]=useState(false);
  const [choice,setChoice]=useState(''),[error,setError]=useState(''),[revision,setRevision]=useState(0);
  useEffect(()=>{
    if(!enabled)return;
    let active=true,timer:ReturnType<typeof setTimeout>;
    const poll=async()=>{
      try{
        const status=await agent.study(sessionId,id);
        if(!active)return;
        if(status.study_id!==id)throw new Error('寻优任务身份不一致');
        setState(status);
        if(status.cancel_requested||!['running','queued'].includes(status.status)){setStopping(false);setError('');}
        onStatus?.(sessionId, id, status.status);
        if(status.status==='succeeded'){
          const saved=await agent.studyResult(sessionId,id);
          if(active){
            setResult(saved);
            const plsRows=compatibleCandidates(saved).filter(plsCandidate);
            setChoice((plsRows.find(row=>row.id===saved.best)??plsRows[0])?.name??'');
          }
        }else if(status.status==='queued'||status.status==='running')timer=setTimeout(()=>void poll(),700);
      }catch{if(active)setError('无法读取寻优记录，请重试。');}
    };
    setError('');void poll();
    return()=>{active=false;clearTimeout(timer);};
  },[sessionId,id,enabled,revision,onStatus]);
  const pick=result&&id===result.study_id&&state?.status==='succeeded'&&enabled&&canAdopt?recommendation(result):undefined;
  useLayoutEffect(()=>{
    if(!pickRef||!pick)return;
    const current={id,candidate:pick.id};
    pickRef.current=current;
    return ()=>{if(pickRef.current===current)pickRef.current=null;};
  },[pickRef,id,pick]);
  const resume=canResume&&state&&!['queued','running'].includes(state.status)&&<>
    <p>原训练方案已停用。恢复原方案或采用有效候选后，请核对输入与划分，再单独确认训练。</p>
    <button disabled={!enabled} onClick={()=>send({kind:'experiment_resume',revision:revisionToResume})}>恢复编辑原训练方案</button>
  </>;
  if(result&&search&&comparison)return <ModelSearchResult result={result} variant={comparison} enabled={enabled&&canAdopt}
    send={send} onView={()=>onView(result)}/>;
  if(result?.task_type==='regression')return <section className="experiment-task-card">
    {resume}
    <RegressionRanking result={result} enabled={enabled&&canAdopt} send={send} limit={10}/>
    <button onClick={()=>onView(result)}>完整候选排行榜</button></section>;
  if(result&&comparison&&result.evaluation_target!=='sample'&&result.scoring==='fold_mean_macro_f1')
    return <section className="experiment-task-card" aria-label="预处理对比结果">
      <ReportComparison result={result} variant={comparison} send={send} enabled={enabled&&canAdopt} onView={()=>onView(result)}/>
      {onExpand&&<button type="button" disabled={!enabled} onClick={onExpand}>比较更多模型</button>}
      {resume&&<details className="draft-details"><summary>保留原训练方案</summary>{resume}</details>}
    </section>;
  const candidates=result?compatibleCandidates(result):[];
  const available=hasPrecisionRecall(candidates);
  const sortKey=available?sort:'balanced';
  const ranked=candidates.filter(plsCandidate);
  const curve=ranked.filter(row=>row.name===choice);
  return <section className="experiment-task-card" aria-label="训练集寻优">
    <h3>{search?'建模与寻优':'训练集寻优'} · {state?labels[state.status]:'正在查询'}</h3>
    {resume}
    {state?.started_at!=null&&<small>已用时 {Math.max(0,Math.floor((state.finished_at??Date.now()/1000)-state.started_at))} 秒</small>}
    {state?.status==='running'&&state.phase==='preparing'&&<p role="status">准备训练侧光谱
      {state.file_total!==undefined&&` · 第 ${state.file_index}／${state.file_total} 幅`}
      {state.rows_total!=null&&` · ${state.rows_done}／${state.rows_total} 行`}</p>}
    {state?.status==='running'&&state.phase==='evaluating'&&state.candidate!=null&&<p role="status">候选 {state.candidate}／{state.total}{state.model_label? ` · ${state.model_label}`:state.component!=null? ` · 潜变量 ${state.component}`:''} · {state.fold_stage==='preprocessing'?'预处理':state.fold_stage==='fitting'?'模型拟合':'交叉验证'} · 第 {state.fold}／{state.folds} 折</p>}
    {(state?.status==='queued'||state?.status==='running')&&(state.cancel_requested ? <p role="status">已请求停止，等待寻优到达检查点。</p> : <button disabled={!enabled||stopping} onClick={async event=>{
      event.currentTarget.disabled=true;
      setStopping(true);
      try{
        const receipt=await agent.study(sessionId,id,'cancel');
        if(receipt.study_id!==id)throw Error();
        if(!receipt.cancel_requested&&['running','queued'].includes(receipt.status))throw Error();
        setRevision(v=>v+1);
      }catch{setStopping(false);setError('停止回执尚未核实，请重新读取。');}
    }}>{stopping?'正在请求停止…':'请求停止寻优'}</button>)}
    {(state?.error||error)&&<p role="alert">{state?.error||error}</p>}
    {state?.status==='failed'&&!canResume&&<p>核对训练输入和候选范围后，可在原训练方案中重新配置寻优。</p>}
    {error&&<button disabled={!enabled} onClick={()=>setRevision(v=>v+1)}>重新读取</button>}
    {result&&<>
      <StudyProtocol result={result}/>
      <p>{result.folds} 折 · {result.sample_evaluation&&result.sample_evaluation.mode!=='MIXED'&&['image','sample'].includes(result.grouping)?`实物定义 ${result.sample_evaluation.mode}`:grouping[result.grouping]}{result.group_count!==null&&`（${result.group_count} 组）`} · {result.samples} {result.evaluation_unit==='region'?'个标注区域':result.evaluation_unit==='center_pixel'?'中心像元':'条光谱'}。</p>
      <StudyHighlights result={result} enabled={enabled&&canAdopt} send={send}/>
      {result.component_upper_reached&&<p role="status">最高分潜变量已触及本次上界，可扩宽潜变量范围继续寻优。</p>}
      {result.evaluation_target!=='sample'&&ranked.length>0&&<><label>PLS-DA 曲线方案 <select value={choice} onChange={event=>setChoice(event.target.value)}>
        {[...new Set(ranked.map(row=>row.name))].map(name=><option key={name}>{name}</option>)}
      </select></label>
      {curve.length>0&&<Curve rows={curve}/>}</>}
      <CandidateSort value={sortKey} rows={candidates} onChange={setSort}/>
      <CandidateTable sortKey={sortKey} result={result} rows={topCandidates(sortCandidates(candidates,sortKey))} title="候选前十"
        enabled={enabled&&canAdopt} adopt={row=>send({kind:'study_adopt',study_id:result.study_id,candidate_id:row.id})}/>
      <button onClick={()=>onView(result)}>查看全部候选（共 {candidates.length} 条）</button>
    </>}
  </section>;
}
