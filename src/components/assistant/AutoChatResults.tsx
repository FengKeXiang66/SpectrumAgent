import { useEffect, useRef, useState, useLayoutEffect, useMemo } from 'react';
import {readImageSummaries,savedAnnotation} from './TrainingSelection';
import type {Summary} from '../annotation/overview';
import { datasets } from '../datasets/api';
import { automatic, autoRunning, riskNames } from '../annotation/auto-api';
import { annotations } from '../annotation/api';
import { orderedLabels, workingView } from '../annotation/working';
import { describeAnnotationError, type Geometry, type Pixel } from '../annotation/types';
import { DEFAULT_LUT } from '../annotation/display/display';
import AnnotationCanvas from '../annotation/canvas/AnnotationCanvas';
import SaveDialog from '../annotation/SaveDialog';
import type { AssistantSession } from './useSession';
import { confirmsCanvas, tools, type CanvasCommand, type ChatImage, type ChatScope, type EditMode } from './chat-annotation';
import SamplingGoals, {type SamplingChoice} from './SamplingGoals';
import type {SamplingState} from './SamplingCard';
import './chat-canvas.css';

async function loadImage(item:ChatImage, project:string, previous?:FrameBase) {
  const [base,listing,job]=await Promise.all([
    previous ?? datasets.preview(item.id,{bands:'auto',stretch:'auto',size:'full'}),
    annotations.current(item.id), automatic.read(item.id,item.ref)
  ]);
  const working=workingView(listing.working);
  const revision=working.draft_revision;
  if (base.id!==item.id || working.project_id!==project || revision===undefined ||
      (item.ref && (job.job_ref!==item.ref || job.status!=='ready')) || autoRunning(job))
    throw new Error('图片或任务有变化，请重新核对。');
  if (job.status==='ready' && job.needs_refresh) throw new Error(job.needs_refresh);
  const [schemas,overlay]=await Promise.all([
    annotations.labels(project),
    job.status==='ready' && job.job_ref ? automatic.preview(item.id,job.job_ref) : undefined
  ]);
  if (overlay && (!overlay.erase_key || overlay.revision!==revision ||
    job.current_revision!==revision || base.width!==overlay.width || base.height!==overlay.height))
    throw new Error('轮廓已更新，请刷新。');
  const labels=orderedLabels(schemas).filter(l=>!l.is_background);
  const label=job.image_label_id ?? working.image_class?.label_id ?? '';
  const evidence=job.candidates.find(c=>c.segmentation_evidence)?.segmentation_evidence;
  const risks=new Set(job.candidates.flatMap(c=>c.risk && c.risk!=='normal' &&
    !['rejected','non_target','exclude'].includes(c.status)?[riskNames[c.risk]]:[]));
  return {base,savedId:listing.current?.id,working,job,revision,overlay,labels,label,evidence,risks:[...risks].join('、')};
}

type FrameBase=Awaited<ReturnType<typeof datasets.preview>>;
type Frame=Awaited<ReturnType<typeof loadImage>>;
type Pending={kind:'undo'}|{kind:'review';then?:'batch'|'single'|number}|{kind:'add'|'cut';geometry:Geometry}|{kind:'remove';point:Pixel}|{kind:'class';id:string};
type Props={onSavedView?:(active:boolean)=>void;sampling?:SamplingState;scope:ChatScope;session:AssistantSession};
const ignore=()=>{};
const detail=(e:unknown)=>e instanceof Error ? e.message : describeAnnotationError(e);

export function reviewScope(items:ChatImage[],rows:Summary[]){
  const index=new Map(rows.map(row=>[row.cube_id,row]));
  const ordered=items.map(item=>index.get(item.id)).filter((row):row is Summary=>!!row);
  const saved=ordered.filter(savedAnnotation);
  const remaining=ordered.filter(row=>!savedAnnotation(row));
  const review=remaining.filter(row=>row.needs_review||row.status==='pending');
  const failed=remaining.filter(row=>row.status==='failed');
  return {saved,remaining,review,failed,changed:ordered.filter(row=>row.dirty)};
}

export default function AutoChatResults({scope,session,sampling,onSavedView}:Props) {
  const {items,batch}=scope;
  const [position,setPosition]=useState(scope.start??0);
  const item=items[position];
  const [frame,setFrame]=useState<Frame>();
  const [mode,setMode]=useState<EditMode>('move');
  const [original,setOriginal]=useState(false);
  const [radius,setRadius]=useState(5);
  const [selected,setSelected]=useState('');
  const [pending,setPending]=useState<Pending>();
  const [save,showSave]=useState<'single'|'batch'>();
  const [afterSave,setAfterSave]=useState(false);
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [rows,setRows]=useState<Summary[]>();
  const [scopeError,setScopeError]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const {saved,remaining,review:toReview,failed,changed}=reviewScope(items,rows??[]);
  const savedIds=new Set(saved.map(row=>row.cube_id));
  const unsaved=items.filter(i=>!savedIds.has(i.id));
  const batchImages=useRef<ChatImage[]>([]);
  const setSave=(next?:'single'|'batch')=>{
    if(next==='batch') batchImages.current=unsaved;
    showSave(next);
  };
  const refreshScope=()=>{setRows(undefined);setRefresh(v=>v+1);};
  const closeSave=()=>{setSave(undefined);refreshScope();};
  useEffect(()=>{
    const controller=new AbortController();
    setScopeError(false);
    void readImageSummaries(items,controller.signal).then(summary=>{
      if(controller.signal.aborted)return;
      setRows(summary);
      if(!refresh&&scope.start===undefined){
        const initial=reviewScope(items,summary);
        const first=initial.review[0]??initial.remaining[0];
        if(first)setPosition(items.findIndex(image=>image.id===first.cube_id));
      }
    }).catch(()=>{if(!controller.signal.aborted)setScopeError(true);});
    return ()=>controller.abort();
  },[items,refresh,scope.start]);
  const [reload,setReload]=useState(0);
  const [newLabel,setNewLabel]=useState('');
  const [creating,setCreating]=useState(false);
  const writing=useRef(false);
  const ticket=useRef(0);
  const root=useRef<HTMLElement>(null);
  const project=session.projectId!;
  const live=()=>session.isCurrentEpoch(session.selectionEpoch) && !!root.current;
  const current=frame?.base.id===item.id ? frame : undefined;
  const disabled=busy || !session.canSend || !!session.state.pending || !!session.active?.annotation_card;
  const locked=disabled || !!save || !!pending || !!sampling?.busy;
  const resumeSampling=sampling?.status==='review'||sampling?.status==='running';
  const ready=!!rows && saved.length===items.length && !scopeError;
  const handoff=afterSave&&ready&&!!sampling&&!error&&!pending&&!save;
  useEffect(()=>{
    onSavedView?.(handoff);
    if(handoff)root.current?.scrollIntoView({block:'nearest'});
    return ()=>onSavedView?.(false);
  },[handoff,onSavedView]);
  const setLocked=session.setAnnotationLocked;
  useEffect(()=>{
    setLocked(busy || !!pending || !!save);
    return ()=>setLocked(false);
  },[setLocked,busy,pending,save]);
  const label=selected || current?.label || '';
  const readOnly=current?.working.image_class?.read_only;
  const evidence=current?.evidence;
  const combined=!!current?.overlay;
  const checked=current?.job.image_review?.status==='checked' && current.job.image_review.revision===current.revision;
  const needsCheck=combined && !checked && (changed.some(row=>row.cube_id===item.id) || current?.job.has_review_edits ||
    current?.job.can_prefill===false || !!current?.risks || current?.job.candidates.some(c=>c.status==='pending' && c.batch_allowed===false));
  const locate=(targets:Summary[])=>{
    const ids=new Set(targets.map(row=>row.cube_id));
    const next=items.findIndex((image,i)=>i>position&&ids.has(image.id));
    go(next<0?items.findIndex(image=>ids.has(image.id)):next);
  };
  async function configure(choice?:SamplingChoice){
    if(writing.current||!saved.length||locked)return;
    writing.current=true;setBusy(true);
    try{
      const latest=await readImageSummaries(items,new AbortController().signal);
      if(!live())return;
      const byId=new Map(latest.map(row=>[row.cube_id,row]));
      if(saved.some(row=>{
        const next=byId.get(row.cube_id);
        return !next||!savedAnnotation(next)||next.stamp!==row.stamp;
      })){
        setAfterSave(false);setRows(latest);setNotice('标注已变化，请核对已保存的图片范围。');return;
      }
      const ids=saved.map(row=>row.cube_id);
      close();
      if(choice&&sampling){
        await sampling.act({kind:'sampling_start',purpose:'inspect',...choice,images:ids.length,cube_ids:ids});
      }else await session.prepareSelection(ids,!!session.active?.workflow_state?.training_draft);
    }catch{if(live())setError('读取标注状态失败，请重试。');}
    finally{writing.current=false;if(live())setBusy(false);}
  }

  useEffect(()=>{
    const n=++ticket.current;
    setFrame(undefined);setOriginal(false);setPending(undefined);setSave(undefined);
    setMode('move');setSelected('');setError('');setNotice('');setCreating(false);setNewLabel('');
    void loadImage(item,project).then(value=>{
      if(ticket.current!==n)return;
      setFrame(value);
    }).catch(e=>{if(ticket.current===n)setError(detail(e));});
    return ()=>{ticket.current++;};
  },[item,project,reload]);

  // Writes use the displayed revision. The server owns the draft and its undo history.
  async function edit(action:()=>Promise<unknown>,message:string,change=true) {
    if (!current || disabled || writing.current || !live() || save) return false;
    setAfterSave(false);
    writing.current=true;setBusy(true);setError('');setNotice('');
    const n=ticket.current;
    let applied=false;
    try {
      const before=await annotations.working(item.id);
      if (!live() || n!==ticket.current) return false;
      if (before.project_id!==project || before.draft_revision!==current.revision)
        throw new Error('草稿有变化，请先刷新再操作。');
      await action();
      applied=true;
      if(!live())return false;
      setPending(undefined);
      if(change){
        session.annotationChanged([item.id]);
        refreshScope();
      }
      const next=await loadImage(item,project,current.base);
      if(!live() || n!==ticket.current)return false;
      setFrame(next);setNotice(message);setOriginal(false);setSelected('');
      return true;
    } catch(e) {
      if(live()){
        if(applied) setFrame(undefined);
        setError((applied?'草稿已更新，请刷新画布。':'')+detail(e));
      }
      return false;
    } finally {
      writing.current=false;
      if(live())setBusy(false);
    }
  }
  const autoFrame=()=>({job_ref:current!.job.job_ref!,revision:current!.revision,erase_key:current!.overlay!.erase_key!});
  function apply() {
    if(!pending || !current || readOnly)return;
    const op=pending;
    if(op.kind==='undo'){
      undo();
    } else if(op.kind==='review'){
      void edit(()=>automatic.decide(item.id,{job_ref:current.job.job_ref!,revision:current.revision,action:'finalize'}),
        '已确认本图轮廓，尚未正式保存。').then(ok=>{
        if(!ok || !live())return;
        if(typeof op.then==='number')setPosition(op.then);
        else if(op.then)setSave(op.then);
      });
    } else if(op.kind==='class') {
      void edit(()=>annotations.imageClass(item.id,current.revision,current.label||null,op.id),'已更改本图类别，请核对后保存。');
    } else if(op.kind==='remove'){
      void edit(()=>automatic.decide(item.id,{...autoFrame(),action:'remove_region',point:op.point}),'已删除该区域，可撤销。');
    } else if(op.kind==='cut'){
      void edit(()=>annotations.regions(item.id,op.geometry,'erase'),'已删除圈选范围内的标注。');
    } else if(label){
      void edit(()=>annotations.regions(item.id,op.geometry,'confirm',label),'已补入草稿，可继续绘制。');
    }
  }
  function choose(value:string) {
    if(!current || !value || value===label && !current.working.image_class?.conflict)return;
    if(current.label || current.working.image_class?.region_count || current.job.job_ref)
      setPending({kind:'class',id:value});
    else setSelected(value);
  }
  function changeMode(value:EditMode) {
    setOriginal(false);setError('');setNotice('');setMode(value);
  }
  function go(index:number){
    if(index<0 || index>=items.length){setNotice('请选择第 1 至 '+items.length+' 张图片。');return;}
    if(index!==position && needsCheck && changed.some(row=>row.cube_id===item.id)){
      setOriginal(false);setPending({kind:'review',then:index});return;
    }
    setPosition(index);
  }
  function review(kind:'single'|'batch'){
    if(!current || !rows)return;
    if(kind==='batch'&&!remaining.length){setNotice('没有待保存的图片。');return;}
    setOriginal(false);setError('');setNotice('');
    const next=kind==='batch' && items.length>1 && remaining.length ? 'batch':'single';
    if(combined && !checked && (needsCheck || next==='single')){
      setPending({kind:'review',then:next});return;
    }
    setSave(next);
  }
  function close(){
    session.openChatScope();
    if(changed.length)void session.refreshSession().catch(()=>{});
  }
  const undo=()=>void edit(()=>annotations.undo(item.id),'已撤销上一步。');
  // A reply belongs to the original image, edit and pending decision only.
  const binding=useMemo(()=>({}),[scope,item,current,pending,save,handoff,mode,label,original,radius]);
  function runCommand(op:CanvasCommand){
    if(!live()||writing.current||busy||sampling?.busy||session.state.pending||session.active?.annotation_card)return;
    root.current?.scrollIntoView({block:'nearest'});
    if(op.action==='cancel'){
      const closingSave=!!save;
      setPending(undefined);setSave(undefined);if(closingSave)refreshScope();setNotice('已取消当前选择。');return;
    }
    if(pending||save){setNotice('请先完成当前操作，或取消后再切换。');return;}
    setAfterSave(false);
    if(op.action==='focus')return;
    if(op.action==='goto'){
      if(Number.isSafeInteger(op.image_number))go(op.image_number-1);
    } else if(op.action==='next'||op.action==='prev')go(position+(op.action==='next'?1:-1));
    else if(op.action==='close')close();
    else if(!current)setNotice('请等图片载入后重试。');
    else if(op.action==='original'||op.action==='overlay'){changeMode('move');setOriginal(op.action==='original');}
    else if(op.action==='move')changeMode('move');
    else if(op.action==='batch'||op.action==='single'){
      if(!rows)setNotice('请等标注状态载入后重试。');
      else if(op.action==='single'&&(readOnly||savedIds.has(item.id)))setNotice('本图只读或已保存。');
      else review(op.action);
    } else if(readOnly)setNotice('本图只读，无法修改。');
    else if(op.action==='radius'){
      if(!Number.isInteger(op.radius)||op.radius<1||op.radius>32)setNotice('橡皮半径可选 1 到 32 像素。');
      else {changeMode('erase');setRadius(op.radius);}
    } else if(op.action==='label'){
      const target=current.labels.find(l=>l.name===op.label);
      if(!target)setNotice('未找到该类别，可先点「＋ 新标签」创建。');
      else if(target.id===label&&!current.working.image_class?.conflict)setNotice('当前类别已是「'+op.label+'」。');
      else {setOriginal(false);setNotice('');choose(target.id);}
    } else if(op.action==='undo')setPending({kind:'undo'});
    else if(op.action==='check'){
      if(combined&&!checked){setOriginal(false);setPending({kind:'review'});}
      else setNotice('可点击“保存本图”核对保存内容。');
    } else if(Object.hasOwn(tools,op.action))changeMode(op.action);
  }
  useLayoutEffect(()=>{
    const control=session.canvasControl;
    control.current={binding,canDiscuss:!busy&&!writing.current,run:runCommand,confirm(text){
      if(disabled||!confirmsCanvas(text,pending?.kind))return false;
      apply();return true;
    }};
    return ()=>{control.current=null;};
  });
  const nextStep=sampling&&(resumeSampling?
    <div className="work-actions">
      <span>已保存 {saved.length} 张图的标注。</span>
      <button type="button" disabled={locked} onClick={()=>{close();void sampling.act('resume');}}>查看当前采样方案</button>
      {handoff&&<button type="button" disabled={locked} onClick={()=>setAfterSave(false)}>查看标注</button>}
    </div>:
    <SamplingGoals images={saved.length} disabled={locked} choose={choice=>void configure(choice)}
      trainDirectly={()=>void configure()} back={handoff?()=>setAfterSave(false):undefined}/>);
  if(handoff)return <section className="chat-canvas sampling-handoff" ref={root} aria-label="保存结果" aria-live="polite">
    {nextStep}
    {notice&&<small>{notice}</small>}
  </section>;
  const canDraw=!!current && !locked && !readOnly && !original;
  const deletePoint=mode==='remove' && combined;
  const hint=mode==='move'?'滚轮缩放，拖动查看。选择工具可修改标注。':
    mode==='brush'?'按住左键沿目标边缘描一圈，松开后确认。':
    mode==='erase'?'按住左键擦除边缘，松开写入草稿。':
    mode==='polygon'?'逐点勾勒轮廓，点回起点闭合。':
    deletePoint?'点击要删除的区域，再确认删除。':'沿要删除的范围逐点圈选，点回起点闭合。';
  return <section className="chat-canvas" ref={root} aria-label="对话标注">
    <div className="cc-line cc-heading">
      <strong>{scope.saved?'查看与修正标注':batch?'核对标注':'手动标注'}</strong>
      <select aria-label="选择图片" value={position} disabled={locked} onChange={e=>go(+e.target.value)}>
        {items.map((i,k)=><option key={i.id} value={k}>{k+1} / {items.length} · {i.name}{savedIds.has(i.id)?' · 已保存':changed.some(row=>row.cube_id===i.id)?' · 草稿':''}</option>)}
      </select>
      <button disabled={locked || !position} onClick={()=>go(position-1)}>上一张</button>
      <button disabled={locked || position===items.length-1} onClick={()=>go(position+1)}>下一张</button>
      <button className="cc-end" disabled={busy || !!pending || !!save} onClick={close}>收起</button>
    </div>
    {scopeError?<p role="alert">标注状态读取失败 <button onClick={refreshScope}>重试</button></p>:!rows?<small>正在核对保存状态…</small>:
      <div className="cc-line">
        <small>已保存 {saved.length} / {items.length}{!ready&&' · 还有 '+(items.length-saved.length)+' 张待核对'}</small>
        {!!toReview.length&&<button disabled={locked} onClick={()=>locate(toReview)}>继续核查剩余 {toReview.length} 张</button>}
        {!toReview.length&&remaining.length>failed.length&&<button disabled={locked} onClick={()=>locate(remaining)}>继续核对</button>}
        {!!failed.length&&<button disabled={locked} onClick={()=>locate(failed)}>失败 {failed.length} 张</button>}
        {!!saved.length&&!pending&&!save&&!sampling&&<button className="draft-primary" disabled={locked} onClick={()=>void configure()}>
          使用已保存的 {saved.length} 张配置训练
        </button>}
      </div>}
    {current ? <>
      <div className="cc-line cc-label">
        <label>类别 <select aria-label="图片类别" disabled={locked || readOnly} value={label} onChange={e=>choose(e.target.value)}>
          <option disabled value="">选择类别</option>
          {current.labels.map(l=><option key={l.id} value={l.id}>{l.name}</option>)}
        </select></label>
        <button disabled={locked || readOnly} onClick={()=>setCreating(!creating)}>＋ 新标签</button>
        <button disabled={locked} className="cc-end" onClick={()=>{changeMode('move');setOriginal(!original);}}>{original?'显示标注':'查看原图'}</button>
      </div>
      {creating && <div className="cc-line">
        <input value={newLabel} disabled={locked} placeholder="标签名称" onChange={e=>setNewLabel(e.target.value)}/>
        <button disabled={locked || !newLabel.trim()} onClick={async ()=>{
          if(await edit(()=>annotations.ensureLabels(project,[newLabel.trim()]),'已更新标签，请选择本图类别。',false)){
            setCreating(false);setNewLabel('');
          }
        }}>创建</button>
      </div>}
      {!save && <div className="cc-line cc-tools" role="group" aria-label="标注工具">
        {(Object.keys(tools) as EditMode[]).map(key=><button key={key} disabled={locked || (key!=='move' && readOnly)}
          aria-pressed={mode===key && !original} onClick={()=>changeMode(key)}>{tools[key]}</button>)}
        <button disabled={locked || readOnly} onClick={undo}>撤销</button>
        {mode==='erase' && <label>半径 {radius} px <input aria-label="橡皮半径" type="range" min="1" max="32"
          value={radius} disabled={locked} onChange={e=>setRadius(+e.target.value)}/></label>}
      </div>}
      <AnnotationCanvas compact key={item.id} originalOnly={original} shape={[current.base.height,current.base.width,1]}
        base={current.base} working={current.working} labels={current.labels} candidateOverlay={current.overlay}
        segmentation={null} segments={null} selectedKey={null} manualStretch={false} lut={DEFAULT_LUT} inspection="edit"
        tool={mode==='move'||deletePoint?'click':mode==='remove'?'polygon':mode}
        panHeld={false} disabled={!canDraw || ((mode==='brush'||mode==='polygon')&&!label)}
        candidatePick={deletePoint} onCandidatePick={point=>{if(canDraw)setPending({kind:'remove',point});}}
        draft={pending && 'geometry' in pending?pending.geometry:null} eraseRadius={radius}
        prompt="point" brushPrompt={false} onSeed={ignore} onBlockClick={ignore} onBlockErase={ignore} onSpectrum={ignore}
        onGeometry={geometry=>{if(canDraw)setPending({kind:mode==='remove'?'cut':'add',geometry});}}
        onErase={runs=>edit(()=>combined ?
          automatic.decide(item.id,{...autoFrame(),action:'erase',erase_runs:runs}):
          annotations.regions(item.id,{erase_runs:runs,revision:current.revision},'erase'),'已擦除，可撤销。')}/>
      {pending ? <div className="cc-line">
        <strong>{pending.kind==='undo'?'撤销本图上一步标注修改？':pending.kind==='review'?'确认本图可见轮廓和补画区域？未保存前仍可撤销。':pending.kind==='class'?'整图所有区域改为「'+current.labels.find(l=>l.id===pending.id)?.name+'」？':
          pending.kind==='remove'?'删除所点区域？':pending.kind==='cut'?'删除圈内标注？':'把选区加入草稿？'}</strong>
        <button className="draft-primary" disabled={disabled} onClick={apply}>确认{pending.kind==='undo'?'撤销':pending.kind==='review'?'本图轮廓':pending.kind==='add'?'补标':pending.kind==='class'?'改类':'删除'}</button>
        <button disabled={busy} onClick={()=>setPending(undefined)}>取消</button>
      </div> : !save && <small>{readOnly?current.working.image_class?.reason:
        !label && (mode==='brush'||mode==='polygon')?'请先选择或创建类别。':original?'原图 · 点击「显示标注」恢复轮廓。':hint}</small>}
      {current.risks && <p role="alert">请检查{current.risks}</p>}
      {!pending && !save && <div className="cc-line">
        <small>{current.overlay?.legend?.map(l=>l.name+' × '+l.count).join('，')}
          {evidence?.indices.length===1 && ' · 第 '+(evidence.indices[0]+1)+' 波段 · 阈值 '+Number(evidence.threshold.toPrecision(5))}</small>
        {needsCheck && <button disabled={locked || readOnly} onClick={()=>{setOriginal(false);setPending({kind:'review'});}}>核查本图</button>}
        <button className="cc-end" disabled={locked || !rows || readOnly || savedIds.has(item.id)} onClick={()=>review('single')}>保存本图</button>
        {items.length>1 && !!remaining.length && <button className="draft-primary" disabled={locked} data-chat-step="batch" onClick={()=>review('batch')}>核对并保存本批</button>}
      </div>}
      {save && <>
        <SaveDialog chat={save==='batch'} inline={save==='single'} intent={save}
          id={save==='batch'?batchImages.current[0].id:item.id} note="" images={save==='batch'?batchImages.current:[item]}
          initialIds={batchImages.current.map(i=>i.id)}
          batchRef={save==='batch'?batch:undefined} includeContours disabled={disabled}
          onPublishing={setBusy} onSummary={value=>{
            if(value.items.some(row=>row.issues.includes('当前结果已保存'))) refreshScope();
          }} cancel={closeSave} complete={async (results,done)=>{
            if(!live())return;
            const ids=results.filter(r=>r.saved).map(r=>r.cube_id);
            if(ids.length){
              refreshScope();
              await session.annotationSaved(ids).catch(()=>{if(live())setError('已保存，刷新项目状态失败。');});
            }
            if(!live())return;
            if(done){
              setSave(undefined);
              const version=results.find(r=>r.cube_id===item.id)?.saved?.id;
              setBusy(true);
              try {
                const next=await loadImage(item,project,current.base);
                if(version && (next.savedId!==version || next.working.dirty))throw Error('标注版本已变化');
                if(live()){
                  setFrame(next);
                  setAfterSave(true);
                  setNotice(sampling?'':'已保存 '+ids.length+' 张图的标注。');
                }
              } catch {if(live()){
                setFrame(undefined);setError('标注已保存，请刷新画布查看。');
              }}
              finally {if(live())setBusy(false);}
            }
          }}/>
        {save==='single' && <button disabled={busy} onClick={closeSave}>返回修改</button>}
      </>}
    </> : !error && <p role="status">正在读取标注和原图…</p>}
    {notice && <p role="status">{notice}</p>}
    {sampling&&!!saved.length&&!pending&&!save&&!scopeError&&(
      ready?nextStep:
      <details className="sampling-options"><summary>只对已保存的 {saved.length} 张图采样</summary>
        {nextStep}
      </details>
    )}
    {error && <p role="alert">{error} <button disabled={busy || !!save} onClick={()=>setReload(v=>v+1)}>刷新画布</button></p>}
  </section>;
}
