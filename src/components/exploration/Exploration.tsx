import {createContext, useContext, useEffect, useRef, useState, type Dispatch, type SetStateAction} from 'react';
import {createPortal} from 'react-dom';
import {invoke} from '@tauri-apps/api/core';
import {spectralTables, type SpectralTable} from '../assistant/spectral-table-api';
import {tableLabel} from '../assistant/SpectralTablesPanel';
import './exploration.css';

type Source = {tableId?:string;tableName?:string;sessionId?:string;revision?:number;hasHoldout?:boolean};
type Holdout = {status:'running'|'failed'|'skipped'|'cancelled';reason?:string} |
  {status:'succeeded';n:number;test_usage:string;candidates:{name:string;accuracy?:number;macro_f1?:number;
    balanced_accuracy?:number;rmse?:number;r2?:number|null;mae?:number}[]};
type LocalLabels = {local_label_map?:Record<string,string>};
type Metrics = Record<string,{mean:number;std:number}>;
type Plan = {name:string;rank:number;wavelength_range_nm?:number[];excluded_ranges_nm?:{start_nm:number;stop_nm:number}[];
  preprocessing:{op:string;params:object}[];feature_selection?:object;model:{name:string;params:object};
  cv_metrics:Metrics;train_metrics?:Metrics;repro_notes:string};
type Report = {verified?:boolean;summary:string;findings:string[];limitations:string[];candidates:Plan[]};
const statuses = {queued:'排队中',running:'探索中',succeeded:'已完成',failed:'未完成',cancelled:'已停止'};
type Run = {run_id:string;created_at:string;status:keyof typeof statuses;step_index:number;max_steps:number;source:string;session_id?:string};
type Detail = Run & LocalLabels & {cv_folds?:number;phase?:'explore'|'wrap_up'|'finish';report?:Report;error?:string;user_note:string;session_id?:string;table_id?:string;
  holdout?:Holdout;has_html?:boolean;finished_at?:string;profile?:{fold_warning?:string;n_samples:number;n_splits:number};
  finish_summary?:{summary:string;highlights:string[];verified:boolean};
  steps:{step_index:number;purpose:string;code:string;stdout:string;stderr:string;exit_code:number|null;duration_ms:number}[]};

function request<T>(action:string, args:object={}){
  return invoke<T>('agent_forward',{request:{op:'exploration_'+action,...args}});
}
const active = (run:Run)=>run.status==='running'||run.status==='queued';
const score = (s:Metrics[string]|undefined)=>s?s.mean.toFixed(4)+' ± '+s.std.toFixed(4):'—';
const params = (p:object)=>Object.entries(p).map(([k,v])=>k+'='+JSON.stringify(v)).join('，');
const metricNames:Record<string,string>={accuracy:'准确率',balanced_accuracy:'平衡准确率',macro_f1:'Macro-F1',rmse:'RMSE',mae:'MAE',r2:'R²'};

export function instructions(p:Plan){
  return [
    '波段范围　'+(p.wavelength_range_nm?p.wavelength_range_nm.join('–')+' nm':'全部可用波段'),
    '屏蔽区间　'+(p.excluded_ranges_nm?.map(r=>r.start_nm+'–'+r.stop_nm+' nm').join('、')||'无'),
    '预处理　'+(p.preprocessing.map(s=>s.op+' '+params(s.params)).join(' → ')||'无'),
    '特征选择　'+(p.feature_selection?params(p.feature_selection):'无'),
    '模型　'+p.model.name+' '+params(p.model.params),
    '复现说明　'+p.repro_notes,
  ].join('\n');
}

function Labels({local_label_map:labels}:LocalLabels){
  if(!labels||!Object.keys(labels).length)return null;
  return <p className="ex-muted">类别编号对照：{Object.entries(labels).map(([id,name])=>id+'='+name).join(' · ')}（仅本地显示，不外发给模型）</p>;
}

export function Results({report,local_label_map}:{report:Report}&LocalLabels){
  const measured=report.verified!==false&&report.candidates.length>0;
  const [copy,setCopy]=useState('');
  async function copyPlan(p:Plan){
    try{await navigator.clipboard.writeText(instructions(p));setCopy('方案 '+p.rank+' 已复制');}
    catch{setCopy('复制失败，请手动选择方案文字复制');}
  }
  return <section>
    <h3>探索结论</h3>
    <Labels local_label_map={local_label_map}/>
    {!measured&&<p className="ex-warning">本轮未产出已验证的实测方案</p>}
    <p>{report.summary}</p>
    <ul>{report.findings.map((line,i)=><li key={i}>{line}</li>)}</ul>
    {measured&&<p className="ex-muted">以下为模型报告的折均值 ± 标准差。请在原流程中复现并独立验证。</p>}
    {measured&&report.candidates.map(p=><article key={p.rank}>
      <h3>#{p.rank}　{p.name}</h3>
      <table><thead><tr><th>指标</th><th>交叉验证</th><th>训练折</th></tr></thead>
        <tbody>{Object.entries(p.cv_metrics).map(([key,value])=><tr key={key}>
          <th>{metricNames[key]??key}</th><td>{score(value)}</td><td>{score(p.train_metrics?.[key])}</td>
        </tr>)}</tbody></table>
      <p className="ex-config">{instructions(p)}</p>
      <button type="button" onClick={()=>void copyPlan(p)}>复制方案配置说明</button>
    </article>)}
    <span role="status">{copy}</span>
    <h3>风险与局限</h3><ul>{report.limitations.map((line,i)=><li key={i}>{line}</li>)}</ul>
  </section>;
}

// One project-level activity signal for draft, table and sampling entrances.
export const ExplorationActivity=createContext<{id:string;setId:Dispatch<SetStateAction<string>>}>({id:'',setId:()=>{}});
const started='spectrum:exploration-started';

async function start(source:Source,user_note:string,evaluate=false,max_steps=30,cv_folds=3){
  const run=await request<Run>('start',{...(source.tableId?{table_id:source.tableId}:{session_id:source.sessionId}),
    ...(evaluate?{evaluate_holdout:true,draft_revision:source.revision}:{}),user_note,max_steps,cv_folds});
  window.dispatchEvent(new CustomEvent(started,{detail:run.run_id}));
}

export function ExploreButton({tableId,tableName,sessionId,revision,hasHoldout}:Source){
  const running=!!useContext(ExplorationActivity).id;
  const [maxSteps,setMaxSteps]=useState(30);
  const [cvFolds,setCvFolds]=useState(3);
  const [evaluate,setEvaluate]=useState(false);
  const [legacyReady,setLegacyReady]=useState(false);
  // Older cards predate the explicit holdout indicator. Never infer it from needs_test.
  useEffect(()=>{
    if(!sessionId||tableId||hasHoldout!==undefined||!revision||!('__TAURI_INTERNALS__' in window))return;
    let live=true;
    request<{revision:number;has_holdout:boolean}>('list',{session_id:sessionId}).then(info=>{
      if(live)setLegacyReady(info.revision===revision&&info.has_holdout===true);
    }).catch(()=>{if(live)setLegacyReady(false);});
    return ()=>{live=false;};
  },[sessionId,tableId,hasHoldout,revision]);
  const available=!!sessionId&&!tableId&&!!revision&&(hasHoldout??legacyReady);
  const [busy,setBusy]=useState(false);
  const [note,setNote]=useState('');
  const [error,setError]=useState('');
  const [sent,setSent]=useState(false);
  const disabled=busy||running;
  if(!tableId&&!sessionId)return null;
  async function launch(){
    if(disabled)return;
    setBusy(true);setError('');setSent(false);
    try{await start({tableId,sessionId,revision},note,available&&evaluate,maxSteps,cvFolds);setEvaluate(false);setSent(true);}
    catch(e){setError((e as {detail?:string})?.detail||'无法启动探索，请检查数据来源和模型设置。');}
    finally{setBusy(false);}
  }
  return <div className="explore-launch">
    <button type="button" disabled={disabled} className="ex-primary" onClick={()=>void launch()}>{running?'探索运行中…':busy?'正在启动…':'AI 方案探索'}</button>
    <details><summary>补充偏好（可选）</summary>
      <input aria-label="补充探索偏好" maxLength={1000} value={note} disabled={disabled} onChange={e=>setNote(e.target.value)}
        placeholder="例如，重点比较 1000–1650 nm"/>
      <div className="ex-budget">
        <label>最多步数
          <select disabled={disabled} value={maxSteps} onChange={e=>setMaxSteps(Number(e.target.value))}>
            {Array.from({length:36},(_,i)=><option key={i} value={i+5}>{i+5} 步</option>)}
          </select>
        </label>
        <label>交叉验证折数
          <select disabled={disabled} value={cvFolds} onChange={e=>setCvFolds(Number(e.target.value))}>
            {Array.from({length:9},(_,i)=><option key={i} value={i+2}>{i+2} 折</option>)}
          </select>
        </label>
      </div>
    </details>
    {available&&<div className="ex-holdout">
      <label><input type="checkbox" checked={evaluate} disabled={disabled} onChange={e=>setEvaluate(e.target.checked)}/>
        结束后本机盲测留出集</label>
      <small>不回传模型，测后记为已评估</small>
    </div>}
    <small>{tableId?'将整张光谱表'+(tableName?'「'+tableName+'」':'')+'用于开发':'AI 方案探索仅用草稿开发集'} · 最多 {maxSteps} 步 · {cvFolds} 折 · 30 分钟（收尾可另用 2 步及摘要提交） · 使用当前 API，可能产生费用</small>
    {sent&&!error&&<small role="status">已启动，可在对话中查看进度。</small>}
    {error&&<span role="alert">{error}</span>}
  </div>;
}

function elapsed(run:Detail){
  const end=run.finished_at?Date.parse(run.finished_at):Date.now();
  const seconds=Math.max(0,Math.floor((end-Date.parse(run.created_at))/1000));
  return Math.floor(seconds/60)+' 分 '+seconds%60+' 秒';
}

function ReportLinks({id}:{id:string}){
  const [error,setError]=useState('');
  async function open(directory:boolean){
    setError('');
    try{await invoke(directory?'open_exploration_directory':'open_exploration_report',{runId:id});}
    catch(e){setError(typeof e==='string'?e:'无法打开，请确认项目和报告完整性。');}
  }
  return <div className="ex-links">
    <button type="button" className="ex-primary" onClick={()=>void open(false)}>查看 HTML 报告</button>
    <button type="button" onClick={()=>void open(true)}>打开文件位置</button>
    {error&&<span role="alert">{error}</span>}
  </div>;
}

function HoldoutSummary({result}:{result:Holdout}){
  if(result.status==='running')return null;
  if(result.status!=='succeeded')return <p className="ex-warning">本机盲测未完成 · {result.reason}</p>;
  return <section className="ex-holdout">
    <strong>本机单次盲测，未回传模型</strong>
    <small> · {result.n.toLocaleString()} 条留出观测 · 已参与评估{result.test_usage!=='independent_test'?' · 仅作开发验证':''}</small>
    {result.candidates.map((row,i)=><p key={i}><b>{i+1}. {row.name}</b><br/>{row.accuracy!==undefined?
      '准确率 '+(100*row.accuracy).toFixed(2)+'% · Macro-F1 '+row.macro_f1?.toFixed(4)+' · 平衡准确率 '+((row.balanced_accuracy??0)*100).toFixed(2)+'%':
      'RMSE '+row.rmse?.toPrecision(5)+' · R² '+(row.r2?.toFixed(4)??'未定义')+' · MAE '+row.mae?.toPrecision(5)}</p>)}
  </section>;
}

type RunProps={run:Detail;act:(stop:boolean)=>void;busy:boolean};

function stepLabel(run:Detail,compact=false){
  if(run.holdout?.status==='running')return '本机盲测';
  if(run.phase==='finish')return '提交摘要';
  if(run.phase==='wrap_up')return '收尾 '+(run.step_index-run.max_steps)+'/2';
  const divider=compact?'/':' / ';
  return '第 '+run.step_index+divider+run.max_steps+' 步';
}

function currentStep(run:Detail){
  if(run.holdout?.status==='running')return 'AI 已退场 · 正在本机盲测';
  if(run.phase==='finish')return '正在整理探索结论…';
  if(run.phase==='wrap_up')return '正在生成报告和交付文件…';
  if(run.status==='queued')return '排队中';
  if(!run.step_index)return '准备开发集和运行环境…';
  const last=run.steps.at(-1);
  if(last?.step_index===run.step_index&&last.exit_code===null)return last.purpose;
  return '正在规划下一步…';
}

function scriptLabel(step:number,budget:number){
  return step>budget?'收尾 '+(step-budget)+'/2':'第 '+step+' 步';
}

function StepList({run}:{run:Detail}){
  const list=useRef<HTMLOListElement>(null);
  useEffect(()=>{
    if(list.current)list.current.scrollTop=list.current.scrollHeight;
  },[run.run_id,run.steps.length,run.status]);
  if(!run.steps.length)return null;
  return <ol className="ex-steps" aria-label="探索步骤" ref={list}>
    {run.steps.map(step=>{
      const status=step.exit_code===null?(active(run)?'running':'cancelled'):step.exit_code===0?'succeeded':'trial-error';
      return <li key={step.step_index}>
        <span className="ex-dot" data-state={status} role="img"
          aria-label={status==='trial-error'?'脚本失败':statuses[status]}/>
        <span className="ex-truncate" title={step.purpose}>{scriptLabel(step.step_index,run.max_steps)} · {step.purpose}</span>
        <small>{status==='running'?'运行中':(step.duration_ms/1000).toFixed(1)+'s'}</small>
      </li>;
    })}
  </ol>;
}

export function ExplorationRun({run,act,busy,dock=false}:RunProps&{dock?:boolean}){
  const running=active(run);
  const result=run.finish_summary;
  const testing=run.holdout?.status==='running';
  const retry=!running&&(run.status!=='succeeded'||result?.verified===false||run.report?.verified===false);
  return <>
    <div className="ex-overview">
      <div className="ex-line"><strong>{running?stepLabel(run):'已执行 '+run.steps.length+' 次脚本'}</strong>
        <span>已用时 {elapsed(run)}</span>
        {running&&!dock&&<button type="button" disabled={busy} onClick={()=>act(true)}>{testing?'停止盲测':'停止探索'}</button>}
      </div>
      {running&&<>
        <progress aria-label="探索进度" max={run.max_steps} value={testing?undefined:Math.min(run.max_steps,run.step_index)||undefined}/>
        <p>{currentStep(run)}</p>
      </>}
      {run.profile&&<small>开发集 · {run.profile.n_samples.toLocaleString()} 条光谱 · {run.profile.n_splits} 折交叉验证</small>}
      {run.profile?.fold_warning&&<p className="ex-warning">{run.profile.fold_warning}</p>}
      {run.error&&<p role="alert">{run.error}</p>}
      {result&&<>
        {!result.verified&&<p className="ex-warning">本轮未取得已确认的实测交叉验证结果。</p>}
        <p>{result.summary}</p>
        {!!result.highlights.length&&<ul>{result.highlights.map((line,i)=><li key={i}>{line}</li>)}</ul>}
        <Labels local_label_map={run.local_label_map}/>
      </>}
      {run.holdout&&(!dock||run.holdout.status!=='succeeded')&&<HoldoutSummary result={run.holdout}/>}
      {!dock&&run.has_html&&!testing&&<ReportLinks id={run.run_id}/>}
      {retry&&!dock&&(run.table_id||run.session_id)&&<button type="button" disabled={busy} onClick={()=>act(false)}>
        重新探索{run.session_id?'（使用该会话当前草稿）':''}</button>}
      {run.report&&(dock?<p>{run.report.summary} · 完整报告请在「历史与模型」中查看。</p>:
        <details><summary>查看旧版探索报告</summary><Results report={run.report} local_label_map={run.local_label_map}/></details>)}
    </div>
    <StepList run={run}/>
    {!dock&&!!run.steps.length&&<details><summary>查看执行过程（代码与输出） · {run.steps.length} 次</summary>
      {run.steps.map(s=><div key={s.step_index}><strong>{scriptLabel(s.step_index,run.max_steps)} · {s.purpose}</strong>
        <pre>{s.code}</pre>{s.stdout&&<pre>{s.stdout}</pre>}{s.stderr&&<pre>{s.stderr}</pre>}</div>)}
    </details>}
  </>;
}

function hiddenKey(sessionId:string,id:string){
  return 'spectrum:exploration-hidden:'+sessionId+':'+id;
}

// The API orders runs newest first. Closing the latest result must not reveal an older one.
export function dockRun(rows:Run[],sessionId?:string){
  const live=rows.find(active);
  if(live)return live;
  if(!sessionId)return;
  const latest=rows.find(row=>row.session_id===sessionId);
  if(!latest)return;
  try{if(sessionStorage.getItem(hiddenKey(sessionId,latest.run_id)))return;}
  catch{/* Storage is optional in restricted webviews. */}
  return latest;
}

function useExplorations(history:boolean,sessionId?:string){
  const {id:activeId,setId:setActiveId}=useContext(ExplorationActivity);
  const [rows,setRows]=useState<Run[]>([]);
  const [selected,setSelected]=useState('');
  const [detail,setDetail]=useState<Detail>();
  const [hidden,setHidden]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const current=history?(rows.find(row=>row.run_id===selected)??rows[0]):dockRun(rows,sessionId);
  const id=current?.run_id;
  function reload(){setError('');setRefresh(i=>i+1);}
  useEffect(()=>{
    if(!('__TAURI_INTERNALS__' in window))return;
    let live=true;
    let retry:number|undefined;
    function launched(event:Event){
      live=false;
      if(!history)setActiveId((event as CustomEvent<string>).detail);
      setSelected('');setHidden('');reload();
    }
    window.addEventListener(started,launched);
    request<Run[]>('list').then(list=>{
      if(!live)return;
      setRows(list);
      if(!history)setActiveId(list.find(active)?.run_id??'');
    }).catch(()=>{
      if(!live)return;
      setError('无法读取项目探索记录。');
      if(!history)retry=window.setTimeout(reload,5000);
    });
    return ()=>{live=false;window.clearTimeout(retry);window.removeEventListener(started,launched);};
  },[refresh,history,setActiveId]);
  useEffect(()=>{
    if(!id)return;
    let live=true;
    let timer:number|undefined;
    let retrying=false;
    async function poll(){
      try{
        const next=await request<Detail>('detail',{run_id:id});
        if(!live)return;
        if(retrying){setError('');retrying=false;}
        setDetail(next);
        setRows(list=>list.map(row=>row.run_id===id?{...row,status:next.status,step_index:next.step_index}:row));
        if(active(next))timer=window.setTimeout(poll,1000);
        else if(!history)setActiveId(previous=>previous===next.run_id?'':previous);
      }catch{
        if(!live)return;
        setError('无法读取探索进度。');
        if(current&&active(current)){retrying=true;timer=window.setTimeout(poll,3000);}
      }
    }
    void poll();
    return ()=>{live=false;window.clearTimeout(timer);};
  },[id,refresh,history,setActiveId]);
  const run=detail&&detail.run_id===id&&hidden!==id?detail:undefined;
  async function act(stop:boolean){
    if(!run)return;
    setBusy(true);setError('');
    try{
      if(stop){await request('cancel',{run_id:id});reload();}
      else await start({tableId:run.table_id,sessionId:run.session_id},run.user_note,false,run.max_steps,run.cv_folds);
    }catch(e){setError((e as {detail?:string})?.detail||'操作未完成，请核对当前项目和任务状态。');}
    finally{setBusy(false);}
  }
  function hide(){
    if(!run||!sessionId||active(run)||run.session_id!==sessionId)return false;
    setHidden(run.run_id);
    try{sessionStorage.setItem(hiddenKey(sessionId,run.run_id),'1');}catch{/* Keep hidden until unmounted. */}
    return true;
  }
  const warning=error&&<p role="alert">{error} <button type="button" onClick={reload}>刷新状态</button></p>;
  return {run,busy:busy||!!activeId&&activeId!==id,act,hide,rows,id,warning,select:(value:string)=>{setError('');setSelected(value);}};
}

export const EXPLORATION_DISMISS_HINT='已收起探索条，可在顶部「历史与模型」中随时查看探索记录与报告';

export function ExplorationToast({message}:{message:string}){
  return <div className="ex-toast" role="status" aria-live="polite">{message}</div>;
}

export function ExplorationDock({run,act,busy,hide}:RunProps&{hide:()=>void}){
  const [expanded,setExpanded]=useState(false);
  const running=active(run);
  const summary=running?'AI 方案探索 · '+stepLabel(run,true)+' · '+elapsed(run)+' · '+currentStep(run)
    :'AI 方案探索'+(run.status==='failed'?'失败':statuses[run.status])+(run.has_html?' · 已生成 HTML 报告':'');
  return <>
    {expanded&&<div className="explore-panel ex-drawer">
      <ExplorationRun run={run} busy={busy} act={act} dock/>
    </div>}
    <div className="ex-strip">
      <span className="ex-dot" data-state={run.status}/>
      <strong className="ex-truncate" title={summary}>{summary}</strong>
      {running?<button type="button" disabled={busy} onClick={()=>act(true)}>停止</button>:
        run.status==='succeeded'?run.has_html&&<ReportLinks id={run.run_id}/>:
        <button type="button" disabled={busy} onClick={()=>act(false)}>重新探索</button>}
      <button type="button" aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>{expanded?'▼ 收起':'▲ 展开'}</button>
      {!running&&<button type="button" aria-label="关闭探索进度" onClick={hide}>×</button>}
    </div>
  </>;
}

export function ExplorationStatus({sessionId,hidden}:{sessionId?:string;hidden?:boolean}){
  const {run,busy,act,hide,warning,id}=useExplorations(false,sessionId);
  const [noticeKey,setNoticeKey]=useState(0);
  useEffect(()=>{
    if(!noticeKey)return;
    const timer=window.setTimeout(()=>setNoticeKey(0),3650);
    return ()=>window.clearTimeout(timer);
  },[noticeKey]);
  function dismiss(){
    if(hide())setNoticeKey(n=>n+1);
  }
  const toast=noticeKey&&typeof document!=='undefined'
    ?createPortal(<ExplorationToast key={noticeKey} message={EXPLORATION_DISMISS_HINT}/>,document.body)
    :null;
  if(hidden||!run&&!(id&&warning))return toast;
  return <>
    <section className="ex-dock" aria-label="AI 方案探索进度">
      {warning}
      {run&&<ExplorationDock key={run.run_id} run={run} busy={busy} act={act} hide={dismiss}/>}
    </section>
    {toast}
  </>;
}

type DraftChoice = {revision:number;has_holdout:boolean;n_samples?:number|null;n_images?:number;task_type?:string};

export function LauncherSources({loading,draft,tables,choice,disabled,hasCompletedTraining,onChange,onClose}:{
  loading:boolean;draft:DraftChoice|null;tables:SpectralTable[];choice:string;disabled:boolean;
  hasCompletedTraining?:boolean;onChange:(value:string)=>void;onClose:()=>void;
}){
  const selected=tables.find(t=>choice==='table:'+t.id);
  return <>
    {!loading&&!draft&&hasCompletedTraining&&<small role="status">当前无编辑中的训练方案。如需继续调整后探索，可先在顶部「项目结果与模型」中沿用归档输入建立训练草稿{tables.length>0?'，或直接选择下方光谱表':''}。</small>}
    <div className="ex-launcher-head">
      <strong>AI 方案探索</strong>
      {!loading&&(draft||tables.length>0)&&(
        (draft&&tables.length>0)||tables.length>1?<select aria-label="选择探索数据源" disabled={disabled}
          value={choice} title={selected?tableLabel(selected):undefined} onChange={e=>onChange(e.target.value)}>
          {draft&&<option value="draft">当前训练方案 · 仅开发集（修订 {draft.revision}）</option>}
          {tables.map(t=><option key={t.id} value={'table:'+t.id}>光谱表 · {tableLabel(t)}</option>)}
        </select>:<small className="ex-launcher-source">{draft?'当前训练方案 · 仅开发集':'光谱表 · '+tableLabel(tables[0])}</small>
      )}
      <button type="button" className="ex-launcher-close" aria-label="关闭快捷启动" onClick={onClose}>×</button>
    </div>
  </>;
}

export function ExploreQuickLauncher({sessionId,hasDraft,hasCompletedTraining,initialNote='',onClose}:{
  sessionId?:string;hasDraft?:boolean;hasCompletedTraining?:boolean;initialNote?:string;onClose:()=>void;
}){
  const running=!!useContext(ExplorationActivity).id;
  const [loading,setLoading]=useState(true);
  const [draft,setDraft]=useState<DraftChoice|null>(null);
  const [tables,setTables]=useState<SpectralTable[]>([]);
  const [choice,setChoice]=useState('');
  const [note,setNote]=useState(initialNote);
  const [maxSteps,setMaxSteps]=useState(30);
  const [cvFolds,setCvFolds]=useState(3);
  const [evaluate,setEvaluate]=useState(false);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  useEffect(()=>{setNote(initialNote);},[initialNote]);
  useEffect(()=>{
    if(!('__TAURI_INTERNALS__' in window)){setLoading(false);return;}
    let live=true;
    setLoading(true);setError('');
    const draftReq=sessionId&&hasDraft?request<DraftChoice>('list',{session_id:sessionId}).catch(()=>null):Promise.resolve(null);
    const tablesReq=spectralTables.call<{tables:SpectralTable[]}>('list')
      .then(res=>res.tables.filter(t=>t.has_target&&t.storage_kind==='csv_v3')).catch(()=>[] as SpectralTable[]);
    void Promise.all([draftReq,tablesReq]).then(([d,list])=>{
      if(!live)return;
      const validDraft=d&&d.revision?d:null;
      setDraft(validDraft);
      setTables(list);
      setChoice(validDraft?'draft':list[0]?'table:'+list[0].id:'');
      setLoading(false);
    });
    return ()=>{live=false;};
  },[sessionId,hasDraft]);
  const selectedTable=choice.startsWith('table:')?tables.find(t=>t.id===choice.slice(6)):undefined;
  const useDraft=choice==='draft'&&!!draft&&!!sessionId;
  const canHoldout=useDraft&&draft.has_holdout;
  const disabled=busy||running||loading||!choice;
  async function launch(){
    if(disabled)return;
    setBusy(true);setError('');
    try{
      if(useDraft)await start({sessionId,revision:draft.revision},note,canHoldout&&evaluate,maxSteps,cvFolds);
      else if(selectedTable)await start({tableId:selectedTable.id,tableName:selectedTable.name},note,false,maxSteps,cvFolds);
      else return;
      onClose();
    }catch(e){setError((e as {detail?:string})?.detail||'无法启动探索，请检查数据来源和模型设置。');}
    finally{setBusy(false);}
  }
  return <section className="ex-dock ex-launcher-dock" aria-label="快捷启动 AI 方案探索"
    onKeyDown={e=>{if(e.key==='Escape'){e.stopPropagation();onClose();}}}>
    <div className="ex-launcher">
      <LauncherSources loading={loading} draft={draft} tables={tables} choice={choice} disabled={busy||running}
        hasCompletedTraining={hasCompletedTraining} onChange={value=>{setChoice(value);setEvaluate(false);}} onClose={onClose}/>
      {loading?<small>正在读取可用训练方案和项目光谱表…</small>:!choice?
        <p className="ex-warning">当前项目还没有可用于探索的训练方案或含目标列的光谱表。请先建立训练方案，或在「项目光谱表」中准备一张含目标列的表格。</p>:<>
        <input autoFocus aria-label="补充探索偏好" maxLength={1000} value={note} disabled={busy||running}
          onChange={e=>setNote(e.target.value)}
          onKeyDown={e=>{if(e.key==='Enter'&&!e.nativeEvent.isComposing&&!e.shiftKey){e.preventDefault();void launch();}}}
          placeholder="补充偏好（可选），例如：重点比较 1000–1650 nm、屏蔽 1430–1475 nm 水峰"/>
        <div className="ex-launcher-bar">
          <div className="ex-budget">
            <label>步数
              <select disabled={busy||running} value={maxSteps} onChange={e=>setMaxSteps(Number(e.target.value))}>
                {Array.from({length:36},(_,i)=><option key={i} value={i+5}>{i+5} 步</option>)}
              </select>
            </label>
            <label>折数
              <select disabled={busy||running} value={cvFolds} onChange={e=>setCvFolds(Number(e.target.value))}>
                {Array.from({length:9},(_,i)=><option key={i} value={i+2}>{i+2} 折</option>)}
              </select>
            </label>
            {canHoldout&&<label className="ex-launcher-holdout" title="不回传模型，测后记为已评估">
              <input type="checkbox" checked={evaluate} disabled={busy||running} onChange={e=>setEvaluate(e.target.checked)}/>
              结束后本机盲测留出集
            </label>}
          </div>
          <div className="ex-launcher-actions">
            <button type="button" disabled={disabled} className="ex-primary" onClick={()=>void launch()}>
              {running?'探索运行中…':busy?'正在启动…':'开始探索'}
            </button>
          </div>
        </div>
      </>}
      {error&&<p role="alert">{error}</p>}
    </div>
  </section>;
}

function HistoryList(){
  const {run,busy,act,rows,id,select,warning}=useExplorations(true);
  return <div className="explore-panel">
    {warning}
    {rows.length?<div className="ex-line">
      <select aria-label="本项目探索记录" value={id} onChange={e=>select(e.target.value)}>
        {rows.map(r=><option key={r.run_id} value={r.run_id}>{new Date(r.created_at).toLocaleString()} · {r.source==='draft'?'草稿':'光谱表'} · {statuses[r.status]}</option>)}
      </select>
    </div>:!warning&&<small>暂无探索记录</small>}
    {run&&<ExplorationRun key={id} run={run} busy={busy} act={act}/>}
  </div>;
}

export function ExplorationHistory(){
  const [open,setOpen]=useState(false);
  return <details className="ex-history" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>AI 方案探索 · 本项目探索历史</summary>
    {open&&<HistoryList/>}
  </details>;
}
