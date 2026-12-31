import {useEffect, useRef, useState} from 'react';
import {createPortal} from 'react-dom';
import {invoke} from '@tauri-apps/api/core';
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
type Detail = Run & LocalLabels & {report?:Report;error?:string;user_note:string;session_id?:string;table_id?:string;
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

const started='spectrum:exploration-started';

async function start(source:Source,user_note:string,evaluate=false){
  const run=await request<Run>('start',{...(source.tableId?{table_id:source.tableId}:{session_id:source.sessionId}),
    ...(evaluate?{evaluate_holdout:true,draft_revision:source.revision}:{}),user_note,max_steps:30});
  window.dispatchEvent(new CustomEvent(started,{detail:run.run_id}));
}

export function ExploreButton({tableId,tableName,sessionId,revision,hasHoldout}:Source){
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
  if(!tableId&&!sessionId)return null;
  async function launch(){
    setBusy(true);setError('');setSent(false);
    try{await start({tableId,sessionId,revision},note,available&&evaluate);setEvaluate(false);setSent(true);}
    catch(e){setError((e as {detail?:string})?.detail||'无法启动探索，请检查数据来源和模型设置。');}
    finally{setBusy(false);}
  }
  return <div className="explore-launch">
    <button type="button" disabled={busy} className="ex-primary" onClick={()=>void launch()}>{busy?'正在启动…':'AI 自由探索'}</button>
    <details><summary>补充偏好（可选）</summary>
      <input aria-label="补充探索偏好" maxLength={1000} value={note} disabled={busy} onChange={e=>setNote(e.target.value)}
        placeholder="例如，重点比较 1000–1650 nm"/>
    </details>
    {available&&<div className="ex-holdout">
      <label><input type="checkbox" checked={evaluate} disabled={busy} onChange={e=>setEvaluate(e.target.checked)}/>
        探索结束后，用留出测试集做一次本机盲测（结果仅本机展示，不回传模型）</label>
      <small>一旦盲测，本批测试集即视为已参与评估。</small>
    </div>}
    <small>{tableId?'将整张光谱表'+(tableName?'「'+tableName+'」':'')+'用于开发':'AI 探索仅用草稿开发集'} · 最多 30 步，30 分钟 · 使用当前 API，可能产生费用</small>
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

export function ExplorationRun({run,act,busy}:{run:Detail;act:(stop:boolean)=>void;busy:boolean}){
  const running=active(run);
  const result=run.finish_summary;
  const testing=run.holdout?.status==='running';
  const latest=run.steps.at(-1);
  const retry=!running&&(run.status!=='succeeded'||result?.verified===false||run.report?.verified===false);
  return <>
    {running&&<>
      <div className="ex-line"><strong>{testing?'AI 已退场 · 正在本机盲测':<>第 {run.step_index} / {run.max_steps} 步</>}</strong>
        <span>已用时 {elapsed(run)}</span>
        <button type="button" disabled={busy} onClick={()=>act(true)}>{testing?'停止盲测':'停止探索'}</button></div>
      <progress aria-label="探索进度" max={run.max_steps} value={testing?undefined:run.step_index||undefined}/>
      <p>{testing?'按冻结方案预测，测试结果仅在本机计算。':!run.step_index?'准备开发集和运行环境…':latest?.step_index===run.step_index?
        latest.purpose:run.step_index===run.max_steps?'正在整理探索结论…':'正在规划下一步…'}</p>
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
    {run.holdout&&<HoldoutSummary result={run.holdout}/>}
    {run.has_html&&!testing&&<ReportLinks id={run.run_id}/>}
    {retry&&(run.table_id||run.session_id)&&<button type="button" disabled={busy} onClick={()=>act(false)}>
      重新探索{run.session_id?'（使用该会话当前草稿）':''}</button>}
    {run.report&&<details><summary>查看旧版探索报告</summary><Results report={run.report} local_label_map={run.local_label_map}/></details>}
    {!!run.steps.length&&<details><summary>查看执行过程（代码与输出） · {run.steps.length} 次</summary>
      {run.steps.map(s=><details key={s.step_index}><summary>第 {s.step_index} 步 · {s.purpose} · {s.exit_code===null?
        running?'运行中':'已中断':s.exit_code===0?'完成':'脚本失败'} · {s.duration_ms} ms</summary>
        <pre>{s.code}</pre>{s.stdout&&<pre>{s.stdout}</pre>}{s.stderr&&<pre>{s.stderr}</pre>}</details>)}
    </details>}
  </>;
}

export function ExplorationStatus({sessionId}:{sessionId?:string}){
  const [history,setHistory]=useState<Run[]>([]);
  const [id,setId]=useState('');
  const [detail,setDetail]=useState<Detail>();
  const [notice,setNotice]=useState<Detail>();
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [collapsed,setCollapsed]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const watching=useRef('');
  useEffect(()=>{
    if(!('__TAURI_INTERNALS__' in window))return;
    let live=true;
    function select(event:Event){
      live=false;
      const runId=(event as CustomEvent<string>).detail;
      watching.current=runId;
      setNotice(undefined);setError('');setCollapsed(false);setId(runId);
    }
    window.addEventListener(started,select);
    request<Run[]>('list').then(rows=>{
      if(!live)return;
      const current=rows.find(active)??rows.find(row=>row.session_id===sessionId||!row.session_id);
      watching.current=current&&active(current)?current.run_id:'';
      setHistory(rows);setId(current?.run_id??'');
      setCollapsed(!current||!active(current));
    }).catch(()=>{if(live)setError('无法读取项目探索记录。');});
    return ()=>{live=false;window.removeEventListener(started,select);};
  },[sessionId,refresh]);
  useEffect(()=>{
    if(!id)return;
    let live=true;
    const timers=new Map<string,number>();
    async function poll(runId:string){
      try{
        const next=await request<Detail>('detail',{run_id:runId});
        if(!live)return;
        if(runId===id)setDetail(next);
        setHistory(rows=>[next,...rows.filter(row=>row.run_id!==runId)].sort((a,b)=>b.created_at.localeCompare(a.created_at)));
        if(active(next)){
          watching.current=runId;
          timers.set(runId,window.setTimeout(()=>void poll(runId),1000));
        }else if(watching.current===runId){
          watching.current='';
          setNotice(next);
          if(runId===id)setCollapsed(false);
        }
      }catch{if(live)setError('无法读取探索进度。请刷新状态。');}
    }
    void poll(id);
    // Keep completion notifications alive while another history entry is selected.
    if(watching.current&&watching.current!==id)void poll(watching.current);
    return ()=>{live=false;timers.forEach(timer=>window.clearTimeout(timer));};
  },[id,refresh]);
  async function act(stop:boolean){
    setBusy(true);setError('');
    try{
      if(stop)await request('cancel',{run_id:id});
      else if(detail)await start({tableId:detail.table_id,sessionId:detail.session_id},detail.user_note);
    }catch(e){setError((e as {detail?:string})?.detail||'操作未完成，请核对当前项目和任务状态。');}
    finally{setBusy(false);}
  }
  if(!id&&!history.length&&!error)return null;
  const run=detail?.run_id===id?detail:undefined;
  const title=(r:Run)=>r.status==='succeeded'?'AI 自由探索已完成':'AI 自由探索 · '+statuses[r.status];
  return <section className="explore-panel" aria-label="AI 自由探索记录">
    <div className="ex-line">
      <strong>{run?title(run):'AI 自由探索'}</strong>
      {history.length>0&&<select aria-label="本项目探索记录" value={id} onChange={e=>{setError('');setId(e.target.value);setCollapsed(false);}}>
        {!id&&<option value="">本项目探索记录</option>}
        {history.map(r=><option key={r.run_id} value={r.run_id}>{new Date(r.created_at).toLocaleString()} · {r.source==='draft'?'草稿':'光谱表'} · {statuses[r.status]}</option>)}
      </select>}
      {run&&<button type="button" onClick={()=>setCollapsed(!collapsed)}>{collapsed?'展开':'收起'}</button>}
    </div>
    {error&&<p role="alert">{error} <button type="button" onClick={()=>{setError('');setRefresh(i=>i+1);}}>刷新状态</button></p>}
    {run&&!collapsed&&<ExplorationRun key={id} run={run} busy={busy} act={stop=>void act(stop)}/>}
    {notice&&createPortal(<div className="explore-notice" role="status"><strong>{title(notice)}</strong>
      {notice.has_html&&<ReportLinks id={notice.run_id}/>}
      <button type="button" onClick={()=>setNotice(undefined)}>关闭</button>
    </div>,document.body)}
  </section>;
}
