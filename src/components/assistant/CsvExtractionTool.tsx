import {useEffect,useRef,useState} from 'react';
import {extractions,extractionMethods,type ExtractionInput,type ExtractionMethod,type ExtractionReview} from './extraction-api';
import {requestError} from './sse';
import type {SpectralTable} from './spectral-table-api';
import type {AssistantSession} from './useSession';

const aggregate = new Set(['region_mean','region_median','eroded_mean']);
const integer = (raw:string, minimum:number) => {
  if(!/^\d+$/.test(raw.trim())||!Number.isSafeInteger(Number(raw))||Number(raw)<minimum)
    throw Error(minimum===0?'坐标须为 0 或正整数。':'提取参数须为正整数。');
  return Number(raw);
};

export default function CsvExtractionTool({session,onSaved}:{session:AssistantSession;onSaved(table:SpectralTable):void}){
  const [inputs,setInputs]=useState<ExtractionInput[]>([]);
  const [selected,setSelected]=useState<string[]>([]);
  const [method,setMethod]=useState<ExtractionMethod>('region_mean');
  const [name,setName]=useState(''),[step,setStep]=useState(''),[radius,setRadius]=useState('');
  const [minimum,setMinimum]=useState(''),[coordinates,setCoordinates]=useState('');
  const [ordinary,setOrdinary]=useState(false),[target,setTarget]=useState<'classification'|'none'>('classification');
  const [finite,setFinite]=useState(false);
  const [review,setReview]=useState<ExtractionReview|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState('');
  const flight=useRef(false);
  const request=useRef<{id:string;signature:string} | null>(null);
  const mounted=useRef(true);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  const saved=inputs.filter(item=>item.annotation_version_id);
  const disabled=!session.enabled||session.loading||busy||session.state.busy||Boolean(session.state.pending);
  const locked=Boolean(review&&!review.task);
  const unsettled=Boolean(review?.task&&!['succeeded','failed'].includes(review.task.status));
  const current=(epoch:number)=>mounted.current&&session.isCurrentEpoch(epoch);

  async function run(action:(sid:string,epoch:number)=>Promise<void>){
    if(flight.current)return;
    flight.current=true;setBusy(true);setError('');
    const epoch=session.currentEpoch();
    try{const sid=await session.ensureSession();if(current(epoch))await action(sid,epoch);}
    catch(e){if(current(epoch))setError(requestError(e));}
    finally{flight.current=false;if(current(epoch))setBusy(false);}
  }
  async function load(sid:string,epoch:number){
    const [options,state]=await Promise.all([extractions.call<{inputs:ExtractionInput[]}>('inputs',{session_id:sid}),
      extractions.call<{current:ExtractionReview|null}>('current',{session_id:sid})]);
    if(!current(epoch))return;
    const latest = new Map<string,ExtractionInput>();
    for(const item of options.inputs){
      const previous=latest.get(item.cube_id);
      if(!previous||item.annotation_version_id&&(!previous.annotation_version_id||
          (item.saved_at??'')>=(previous.saved_at??'')))latest.set(item.cube_id,item);
    }
    setInputs([...latest.values()]);
    setReview(state.current);
    if(state.current?.method)setMethod(state.current.method);
    if(state.current?.inputs)setSelected(state.current.inputs.map(input=>input.cube_id));
  }
  useEffect(()=>{
    if(session.enabled&&!session.loading)void run(load);
  },[session.selectionEpoch,session.enabled,session.loading]);

  function prepare(){
    return run(async(sid,epoch)=>{
      if(!ordinary)throw Error('请先确认按未知批次保存数据。');
      const sources=saved.filter(item=>selected.includes(item.cube_id));
      if(!sources.length)throw Error('请选择至少一幅已保存标注的影像。');
      const parameters:Record<string,unknown>={target_kind:target,grouping_basis:'unknown',
        precision:aggregate.has(method)?'float64':'preserve'};
      if(method==='stride')parameters.step=integer(step,1);
      if(method==='eroded_mean'){
        parameters.radius=integer(radius,1);
        parameters.minimum_retained_pixels=integer(minimum,1);
        parameters.quality_filter=finite?{mode:'enabled',rules:[{kind:'finite_spectrum'}],combination:'all'}:{mode:'disabled'};
      }
      if(method==='specified_pixels'){
        parameters.coordinates=coordinates.trim().split(/\r?\n/).map(line=>{
          const parts=line.trim().split(/[\s,，]+/);
          if(parts.length!==3)throw Error('每行输入影像编号、行、列，用空格或逗号分隔。');
          const source=saved[integer(parts[0],1)-1];
          if(!source||!selected.includes(source.cube_id))throw Error('像元坐标必须引用已选影像。');
          return {source_id:source.cube_id,row:integer(parts[1],0),col:integer(parts[2],0)};
        });
      }
      const body={session_id:sid,inputs:sources.map(item=>({cube_id:item.cube_id,annotation_version_id:item.annotation_version_id})),
        method,name:name.trim()||extractionMethods[method]+'光谱',parameters,ordinary_without_complete_batches:true,standalone:true};
      const signature=JSON.stringify(body);
      if(request.current?.signature!==signature)request.current={signature,id:crypto.randomUUID()};
      const result=await extractions.call<ExtractionReview>('prepare',{...body,client_request_id:request.current.id});
      consume(result,epoch);
    });
  }
  function consume(result:ExtractionReview,epoch:number){
    if(!current(epoch))return;
    setReview(result);
    if(result.dataset)onSaved(result.dataset);
  }
  function action(kind:'commit'|'cancel-draft'|'task'|'reconcile'){
    return run(async(sid,epoch)=>{
      if(!review)return;
      const token=review.review_token??review.draft_token;
      const result=await extractions.call<ExtractionReview>(kind,{session_id:sid,operation_ref:review.operation_ref,
        ...(['commit','cancel-draft'].includes(kind)?{review_token:token}:{})});
      if(kind==='cancel-draft'){
        if(current(epoch)){setReview(null);request.current=null;}
      }else consume(result,epoch);
    });
  }
  return <section aria-label="独立光谱提取导出">
    <p>从保存的区域标注提取光谱，结果保存到项目 CSV。训练与寻优在对话中单独配置。</p>
    <button type="button" disabled={disabled} onClick={()=>void run(load)}>刷新已保存标注与提取记录</button>
    <fieldset disabled={disabled||locked||unsettled}>
      <legend>选择影像与方法</legend>
      {!saved.length&&<p>请先在标注工作台保存区域标注。</p>}
      {!!saved.length&&<button type="button" onClick={()=>setSelected(saved.map(item=>item.cube_id))}>全选已保存标注影像</button>}
      {saved.map((item,index)=><label className="extraction-source" key={item.cube_id}><input type="checkbox"
        checked={selected.includes(item.cube_id)} onChange={event=>setSelected(event.target.checked
          ? [...selected,item.cube_id] : selected.filter(id=>id!==item.cube_id))}/>{index+1} · {item.display_name}</label>)}
      <label>提取方法<select value={method} onChange={e=>setMethod(e.target.value as ExtractionMethod)}>
        {Object.entries(extractionMethods).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
      <label>表名<input value={name} maxLength={100} onChange={e=>setName(e.target.value)} placeholder={extractionMethods[method]+'光谱'}/></label>
      <label>目标<select value={target} onChange={e=>setTarget(e.target.value as typeof target)}>
        <option value="classification">保留标注类别</option><option value="none">只导出光谱，无目标</option></select></label>
      {method==='specified_pixels'&&<label>像元坐标<textarea value={coordinates} onChange={e=>setCoordinates(e.target.value)}
        placeholder="每行：影像编号 行 列（行列从 0 开始）"/></label>}
      {method==='stride'&&<label>采样步长（像元）<input inputMode="numeric" value={step} onChange={e=>setStep(e.target.value)}/></label>}
      {method==='eroded_mean'&&<>
        <label>腐蚀半径（像元）<input inputMode="numeric" value={radius} onChange={e=>setRadius(e.target.value)}/></label>
        <label>区域最少保留像元数<input inputMode="numeric" value={minimum} onChange={e=>setMinimum(e.target.value)}/></label>
        <label><input type="checkbox" checked={finite} onChange={e=>setFinite(e.target.checked)}/>仅保留全部波段有限的像元</label>
      </>}
      <label><input type="checkbox" checked={ordinary} onChange={e=>setOrdinary(e.target.checked)}/>明确按普通数据保存，并保留未知批次与实物关系</label>
      <button type="button" disabled={!selected.length||!ordinary} onClick={()=>void prepare()}>核对提取方案</button>
    </fieldset>
    {locked&&<section aria-label="光谱提取核对">
      <p>{review?.draft?.question}</p>
      {review?.draft?.fields.length ? <ul>{review.draft.fields.map(item=><li key={item.field}>{item.label} · {item.verification==='verified'?'已核验':item.verification}</li>)}</ul>:null}
      <button type="button" disabled={disabled||!review?.review_token} onClick={()=>void action('commit')}>确认提取并保存 CSV</button>
      <button type="button" disabled={disabled||!(review?.draft_token||review?.review_token)} onClick={()=>void action('cancel-draft')}>取消提取草稿</button>
    </section>}
    {review?.task&&<p role="status">{review.dataset?'已保存项目 CSV：'+review.dataset.name:
      review.task.error?.detail??'提取状态：'+review.task.status}</p>}
    {unsettled&&<button type="button" disabled={disabled} onClick={()=>void action('task')}>查询原提取任务</button>}
    {review?.task?.status==='needs_reconciliation'&&<button type="button" disabled={disabled} onClick={()=>void action('reconcile')}>核对原提取产物</button>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}
