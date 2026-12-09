import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {extractions,extractionMethods,extractionPrompt,extractionValue,boundExtractionAnswer,ExtractionGate,
  type ExtractionMethod,type ExtractionInput,type ExtractionReview} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';

type DatasetView={metadata:{matrix:{shape:number[]};targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;batch_ids:(string|null)[]};csv:{feature_columns:string[]}};
  preview:{info:Record<string,string|number|null>;features:string[]}[]};
const statuses:Record<string,string>={registered:'已受理，尚未开始',running:'正在提取',needs_reconciliation:'执行结果待核对',succeeded:'提取完成',failed:'执行失败'};

export default function ExtractionPanel({session}:{session:AssistantSession}) {
  const [expanded,setExpanded]=useState(true),[sources,setSources]=useState<ExtractionInput[]>([]),[selected,setSelected]=useState<string[]>([]);
  const [method,setMethod]=useState<ExtractionMethod>('region_mean'),[prompt,setPrompt]=useState(extractionPrompt('region_mean'));
  const [answer,setAnswer]=useState(''),[review,setReview]=useState<ExtractionReview|null>(null),[data,setData]=useState<DatasetView|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[dirty,setDirty]=useState(false),[uncertain,setUncertain]=useState(false),[notice,setNotice]=useState('');
  const gate=useRef(new ExtractionGate()),live=useRef(true),owner=useRef(session),request=useRef<{id:string;fresh:boolean}>({id:crypto.randomUUID(),fresh:false});
  owner.current=session;
  const disabled=busy||!session.canSend||!!session.state.pending;
  const locked=!!review?.task||uncertain;
  useEffect(()=>{live.current=true;return()=>{live.current=false;gate.current.invalidate();};},[]);
  async function run(work:(sid:string,current:()=>boolean)=>Promise<void>){
    const ticket=gate.current.begin();if(ticket===null)return;
    const epoch=owner.current.currentEpoch();const current=()=>live.current&&gate.current.current(ticket)&&owner.current.isCurrentEpoch(epoch);
    setBusy(true);setError('');setNotice('');
    try {const sid=await owner.current.ensureSession();if(current())await work(sid,current);}
    catch(e){if(current())setError(requestError(e));}
    finally{gate.current.finish(ticket);if(current())setBusy(false);}
  }
  function accept(value:ExtractionReview){setReview(value);setUncertain(false);if(value.method)setMethod(value.method);
    if(value.dataset)window.dispatchEvent(new CustomEvent('spectrumagent:spectral-tables-changed',{detail:{projectId:owner.current.projectId,id:value.dataset.id}}));}
  async function refresh(sid:string,ref:string,current:()=>boolean){
    const result=await extractions.call<{current:ExtractionReview|null}>('current',{session_id:sid});
    if(current()&&result.current?.operation_ref===ref)accept(result.current);
  }
  useEffect(()=>{
    gate.current.invalidate();setReview(null);setData(null);setSelected([]);setSources([]);setBusy(false);setDirty(false);setUncertain(false);setError('');
    setMethod('region_mean');setPrompt(extractionPrompt('region_mean'));setAnswer('');setNotice('');
    request.current={id:crypto.randomUUID(),fresh:false};
    if(!session.enabled||session.loading)return;
    void run(async(sid,current)=>{
      const [options,state]=await Promise.all([extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid}),
        extractions.call<{current:ExtractionReview|null}>('current',{session_id:sid})]);
      if(!current())return;setSources(options.inputs);
      if(state.current){accept(state.current);setSelected(state.current.inputs?.map(v=>v.cube_id)??[]);setPrompt(extractionPrompt(state.current.method??'region_mean'));}
      else setSelected(options.inputs.filter(v=>v.annotation_version_id&&v.cube_id===owner.current.workspace.cube_id).map(v=>v.cube_id));
    });
    // Epoch invalidates project, session and workspace selection replies. Creation
    // of the first session keeps the epoch, and must not cancel its first send.
  },[session.projectId,session.selectionEpoch,session.enabled,session.loading]);

  function edit(action:()=>void){gate.current.invalidate();setBusy(false);setDirty(true);setData(null);setError('');action();}
  function send(followup=false){void run(async(sid,current)=>{
    let next=review;
    if(!followup){
      if(next?.task||uncertain)throw Error('请先查询原任务；完成后使用“新建提取”，不会自动重算。');
      if(next&&dirty){
        const latest=await extractions.call<ExtractionReview>('review',{session_id:sid,operation_ref:next.operation_ref});if(!current())return;
        await extractions.call('cancel-draft',{session_id:sid,operation_ref:next.operation_ref,review_token:latest.review_token||latest.draft_token});if(!current())return;
        next=null;request.current={id:crypto.randomUUID(),fresh:true};
      }
      if(!next){
        const inputs=sources.filter(v=>selected.includes(v.cube_id)&&v.annotation_version_id).map(v=>({cube_id:v.cube_id,annotation_version_id:v.annotation_version_id}));
        if(!inputs.length)throw Error('请选择有已保存标注的源影像；请先导入影像并在标注工作台保存标注。');
        next=await extractions.call<ExtractionReview>('prepare',{session_id:sid,client_request_id:request.current.id,new_import_intent:request.current.fresh,
          inputs,method,name:extractionMethods[method]+'光谱',parameters:{}});if(!current())return;
        accept(next);setDirty(false);
      }
    }
    if(!next?.draft)throw Error('请读取当前配置后继续。');
    await owner.current.request({content:boundExtractionAnswer(followup?answer:prompt,next.draft),workspace:{}},{preserveComposer:true});
    if(current()){setAnswer('');await refresh(sid,next.operation_ref,current);}
  });}
  function execute(){if(!review?.review_token||dirty||locked)return;const fixed=review;
    void run(async(sid,current)=>{
      // Once sent, transport failure can only query this original operation.
      setUncertain(true);
      const value=await extractions.call<ExtractionReview>('commit',{session_id:sid,operation_ref:fixed.operation_ref,review_token:fixed.review_token});
      if(current())accept({...fixed,...value});
    });
  }
  function query(reconcile=false){if(!review)return;const ref=review.operation_ref;
    void run(async(sid,current)=>{
      try {const value=await extractions.call<ExtractionReview>(reconcile?'reconcile':'task',{session_id:sid,operation_ref:ref});if(current())accept({...review,...value});}
      catch(e){
        if(!reconcile&&typeof e==='object'&&e&&'error' in e&&e.error==='TASK_NOT_FOUND'){
          const value=await extractions.call<ExtractionReview>('review',{session_id:sid,operation_ref:ref});if(current()){accept(value);setNotice('已确认尚未受理；请核对当前参数后明确执行。');}
        }else throw e;
      }
    });
  }
  async function download(filename:string){if(!review?.dataset)return;const id=review.dataset.id;
    await run(async(_sid,current)=>{const destination=await save({defaultPath:filename});if(!current()||!destination)return;
      await spectralTables.download(id,filename,destination);if(current())setNotice('已保存经核验的'+filename+'副本。');});
  }
  return <details className="extraction-panel" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}>
    <summary>当前阶段 · 光谱提取</summary>
    <p>从源影像及已保存标注提取原始光谱，生成 CSV。预处理与建模尚未适配。</p>
    <button disabled={disabled||locked} onClick={()=>void run(async(sid,current)=>{
      const value=await extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid});if(current()){setSources(value.inputs);if(review)setDirty(true);}
    })}>刷新已保存标注</button>
    <fieldset disabled={disabled||locked}><legend>源影像与已保存标注</legend>
      {!sources.length&&<p>没有源影像，请先导入 ENVI 影像，然后在标注工作台保存标注。</p>}
      {sources.map(s=><label className="extraction-source" key={s.cube_id}><input type="checkbox" disabled={!s.annotation_version_id} checked={selected.includes(s.cube_id)}
        onChange={e=>edit(()=>setSelected(v=>e.target.checked?[...v,s.cube_id]:v.filter(id=>id!==s.cube_id)))}/>
        {s.display_name} · {s.annotation_version_id?'已保存标注'+(s.saved_at?' · '+s.saved_at:''):'尚未保存标注，请到标注工作台保存'}</label>)}
      <label>提取方法<select aria-label="提取方法" value={method} onChange={e=>edit(()=>{const m=e.target.value as ExtractionMethod;setMethod(m);setPrompt(extractionPrompt(m));})}>
        {Object.entries(extractionMethods).map(([id,label])=><option key={id} value={id}>{label}</option>)}</select></label>
      <label>自然语言提示词<textarea aria-label="提取提示词" rows={4} value={prompt} onChange={e=>edit(()=>setPrompt(e.target.value))}/></label>
      <button type="button" disabled={!selected.length||!prompt.trim()} onClick={()=>send()}>发送给 AI</button>
    </fieldset>
    {dirty&&review&&!locked&&<p role="status">提示词或输入已编辑，原执行绑定已停用；重新发送后核验新意图。</p>}
    {review?.draft&&!review.task&&<section aria-label="提取参数核对">
      <h4>核对当前提取配置 · {extractionMethods[review.method??method]}</h4>
      <p>固定输入：{review.inputs?.map(i=>i.display_name+'（已保存标注版本 '+i.annotation_version_id?.slice(0,8)+'）').join('、')}</p>
      <dl>{review.draft.fields.map(f=><div key={f.field}><dt>{f.label}</dt><dd>{f.field==='batches'&&f.value&&typeof f.value==='object'?Object.entries(f.value).map(([id,b])=>(review.inputs?.find(i=>i.cube_id===id)?.display_name??id)+'：'+extractionValue(b)).join('；'):extractionValue(f.value)}{f.verification==='proposed'?'（建议未接受）':f.verification==='stale'?'（已失效）':''}</dd></div>)}</dl>
      <p style={{whiteSpace:'pre-wrap'}}>{review.draft.question}</p>
      {!!review.draft.proposal.length&&<><h4>本轮待接受更新</h4><ul>{review.draft.proposal.map(p=><li key={p.field}>{p.label}：{p.action==='clear'?'清除':extractionValue(p.value)}</li>)}</ul>
        <button type="button" disabled={disabled||dirty||!review.draft_token} onClick={()=>void run(async(sid,current)=>{
          const value=await extractions.call<ExtractionReview>('accept-answer',{session_id:sid,operation_ref:review.operation_ref,review_token:review.draft_token,adopt_suggestions:true});if(current())accept(value);
        })}>接受以上回答与建议</button></>}
      <label>补充或修改参数<textarea aria-label="补充提取参数" rows={2} value={answer} disabled={disabled||dirty||locked} onChange={e=>setAnswer(e.target.value)}/></label>
      <button type="button" disabled={disabled||dirty||locked||!answer.trim()} onClick={()=>send(true)}>发送补充回答</button>
      <button type="button" disabled={disabled||dirty||locked||!review.review_token||review.draft.status!=='ready'} onClick={execute}>执行提取并保存 CSV</button>
    </section>}
    {(review?.task||uncertain)&&<section aria-label="提取任务状态"><h4>{uncertain?'执行响应尚未确认':statuses[review?.task?.status??'']??review?.task?.status}</h4>
      <p>保留原任务；查询和核对不会重新计算。</p><button disabled={disabled} onClick={()=>query()}>查询原任务</button>
      <button disabled={disabled} onClick={()=>query(true)}>核对原任务结果</button>
      {review?.task?.error&&<p role="alert">{review.task.error.detail}（{review.task.error.error??review.task.error.type}）</p>}
      {!!review?.task?.result&&<details><summary>原任务结果与原因</summary><p>{extractionValue(review.task.result)}</p></details>}
    </section>}
    {review?.dataset&&<section aria-label="提取 CSV 结果"><h4>{review.dataset.name}</h4><p>{review.dataset.n_samples} 条观测 · {review.dataset.n_bands} 个特征</p>
      <p>真实样品身份未知；观测行和区域数量不代表真实样品数。采集批次与目标按实际声明保留。</p>
      <button disabled={disabled} onClick={()=>void run(async(_sid,current)=>{const result=await spectralTables.call<DatasetView>('read',{table_id:review.dataset!.id});if(current())setData(result);})}>查看数据集</button>
      <button disabled={disabled} onClick={()=>void download('data.csv')}>下载 CSV</button><button disabled={disabled} onClick={()=>void download('metadata.json')}>下载元数据</button>
      {data&&<><p>目标：{extractionValue(data.metadata.targets.kind)}，缺目标 {data.metadata.targets.missing_count} 行；采集批次{data.metadata.rows.batch_ids.some(v=>v===null)?'含未知':'已声明'}。</p>
        <div className="spectral-preview"><table><caption>前 {data.preview.length} 条观测，全部特征</caption><thead><tr>{['观测','区域','样品','批次','行','列','目标',...data.metadata.csv.feature_columns].map(k=><th key={k}>{k}</th>)}</tr></thead>
          <tbody>{data.preview.map((r,i)=><tr key={i}>{['row_id','region_id','sample_id','batch_id','row','col','y'].map(k=><td key={k}>{r.info[k]??'未知／空'}</td>)}{r.features.map((v,j)=><td key={j}>{v}</td>)}</tr>)}</tbody></table></div></>}
    </section>}
    {review?.task&&['succeeded','failed'].includes(review.task.status)&&<button disabled={disabled} onClick={()=>{edit(()=>{setReview(null);setUncertain(false);setDirty(false);request.current={id:crypto.randomUUID(),fresh:true};});}}>新建提取</button>}
    {busy&&<p role="status">正在核验或处理，请稍候…</p>}{notice&&<p role="status">{notice}</p>}{error&&<p role="alert">{error}</p>}
  </details>;
}
