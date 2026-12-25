import { useEffect, useState } from 'react';
import { datasets } from '../datasets/api';
import { automatic, riskNames } from '../annotation/auto-api';
import SaveDialog from '../annotation/SaveDialog';
import type { AutomaticProgress } from './api';
import type { AssistantSession } from './useSession';

type Images = NonNullable<AutomaticProgress['images']>;

async function loadImage(item: Images[number]) {
  const [base, overlay, job] = await Promise.all([
    datasets.preview(item.id,{bands:'auto',stretch:'auto',size:'full'}),
    automatic.preview(item.id,item.ref),
    automatic.read(item.id,item.ref),
  ]);
  if (base.id!==item.id || job.job_ref!==item.ref || job.status!=='ready' || job.needs_refresh ||
      !overlay.erase_key || overlay.revision!==job.current_revision ||
      base.width!==overlay.width || base.height!==overlay.height) throw Error('标注已变化');
  const evidence = job.candidates.find(c=>c.segmentation_evidence)?.segmentation_evidence;
  const risks = new Set(job.candidates.flatMap(c=>c.risk && c.risk!=='normal'?[riskNames[c.risk]]:[]));
  return {id:item.id, ref:item.ref, base:base.png_base64, overlay:overlay.png_base64, evidence,
    labels:overlay.legend?.map(row=>row.name+' × '+row.count).join('，'), risks:[...risks].join('、')};
}

export default function AutoChatResults({images,batch,session,requested,onSaved}:{
  images:Images; batch:string; session:AssistantSession; requested:boolean; onSaved:(n:number)=>void;
}) {
  const [open,setOpen]=useState(requested);
  const [index,setIndex]=useState(0);
  const [original,setOriginal]=useState(false);
  const [save,setSave]=useState(false);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState(false);
  const [reload,setReload]=useState(0);
  const [view,setView]=useState<Awaited<ReturnType<typeof loadImage>>>();
  const pos=Math.min(index,images.length-1);
  const item=images[pos];
  const current=view?.id===item.id && view.ref===item.ref ? view : undefined;
  const evidence=current?.evidence;
  const disabled=!session.canSend || !!session.state.pending;
  useEffect(()=>{if (requested) setOpen(true);},[requested]);
  const {id,ref,name}=item;
  useEffect(()=>{
    if (!open) return;
    let live=true;
    setError(false);
    setOriginal(false);
    setView(undefined);
    void loadImage({id,ref,name}).then(v=>{if (live) setView(v);})
      .catch(()=>{if (live) setError(true);});
    return ()=>{live=false;};
  },[open,id,ref,name,reload]);
  if (!open) return <button className="draft-primary" disabled={disabled}
    onClick={()=>setOpen(true)}>核对并保存 · {images.length} 张</button>;
  return <div className="auto-chat-results">
    <div className="work-actions">
      <button disabled={!pos || busy} onClick={()=>setIndex(pos-1)}>上一张</button>
      <span>{pos+1} / {images.length}</span>
      <button disabled={pos===images.length-1 || busy} onClick={()=>setIndex(pos+1)}>下一张</button>
      <button disabled={!current} onClick={()=>setOriginal(!original)}>{original?'显示标注':'查看原图'}</button>
    </div>
    <p>{name}</p>
    {current ? <>
      <div style={{position:'relative',background:'#152531'}}>
        <img alt="原图" style={{display:'block',width:'100%',height:'min(38vh,360px)',objectFit:'contain'}}
          src={'data:image/png;base64,'+current.base}/>
        {!original && <img alt="标注轮廓" style={{position:'absolute',inset:0,width:'100%',height:'100%',objectFit:'contain'}}
          src={'data:image/png;base64,'+current.overlay}/>}
      </div>
      <p>{current.labels}
        {evidence?.indices.length===1 && ' · 第 '+(evidence.indices[0]+1)+' 波段 · 阈值 '+Number(evidence.threshold.toPrecision(5))}</p>
      {current.risks && <p role="alert">请检查{current.risks}</p>}
    </> : error ? <p role="alert">无法核对当前轮廓，请刷新或到画布检查。
      <button onClick={()=>setReload(reload+1)}>刷新</button></p> : <p role="status">正在加载轮廓…</p>}
    {save ? <SaveDialog chat intent="batch" id={images[0].id} note="" images={images}
      initialIds={images.map(i=>i.id)} batchRef={batch} includeContours disabled={disabled}
      onPublishing={setBusy} cancel={()=>setSave(false)} complete={async (results,done)=>{
        onSaved(results.filter(r=>r.saved?.export.ok).length);
        if (done) {
          setSave(false);
          setIndex(0);
          setOpen(false);
          await session.refreshSession();
        }
      }}/> :
      <div className="work-actions">
        <button className="draft-primary" disabled={!current || disabled} onClick={()=>setSave(true)}>核对保存范围</button>
        <button disabled={disabled} onClick={()=>void session.openAnnotation([item.id],'sam')}>手动修正</button>
        <button onClick={()=>setOpen(false)}>收起</button>
      </div>}
  </div>;
}
