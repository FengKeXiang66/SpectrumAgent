import { useEffect, useRef, useState, type RefObject } from 'react';
import { datasets } from '../datasets/api';
import { automatic, autoRunning, riskNames } from '../annotation/auto-api';
import { annotations } from '../annotation/api';
import { orderedLabels, workingView } from '../annotation/working';
import { describeAnnotationError, type Geometry, type Pixel } from '../annotation/types';
import { DEFAULT_LUT } from '../annotation/display/display';
import AnnotationCanvas from '../annotation/canvas/AnnotationCanvas';
import SaveDialog from '../annotation/SaveDialog';
import type { AssistantSession } from './useSession';
import { editCommand, tools, type ChatImage, type ChatScope, type EditMode } from './chat-annotation';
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
  return {base,working,job,revision,overlay,labels,label,evidence,risks:[...risks].join('、')};
}

type FrameBase=Awaited<ReturnType<typeof datasets.preview>>;
type Frame=Awaited<ReturnType<typeof loadImage>>;
type Pending={kind:'review';then?:'batch'|'single'|number}|{kind:'add'|'cut';geometry:Geometry}|{kind:'remove';point:Pixel}|{kind:'class';id:string};
type Props={scope:ChatScope;session:AssistantSession;command:RefObject<((text:string)=>boolean)|null>};
const ignore=()=>{};
const detail=(e:unknown)=>e instanceof Error ? e.message : describeAnnotationError(e);

export default function AutoChatResults({scope,session,command}:Props) {
  const {items,batch}=scope;
  const [position,setPosition]=useState(scope.start??0);
  const item=items[position];
  const [frame,setFrame]=useState<Frame>();
  const [mode,setMode]=useState<EditMode>('move');
  const [original,setOriginal]=useState(false);
  const [radius,setRadius]=useState(5);
  const [selected,setSelected]=useState('');
  const [pending,setPending]=useState<Pending>();
  const [save,setSave]=useState<'single'|'batch'>();
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [changed,setChanged]=useState<string[]>([]);
  const [saved,setSaved]=useState<string[]>(()=>scope.saved ? items.map(i=>i.id) : []);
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
  const locked=disabled || !!save || !!pending;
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
  const needsCheck=combined && !checked && (changed.includes(item.id) || current?.job.has_review_edits ||
    current?.job.can_prefill===false || !!current?.risks || current?.job.candidates.some(c=>c.status==='pending' && c.batch_allowed===false));
  const remaining=items.filter(i=>!saved.includes(i.id));
  const summary=remaining.length ? remaining : [item];

  useEffect(()=>{
    const n=++ticket.current;
    setFrame(undefined);setOriginal(false);setPending(undefined);setSave(undefined);
    setMode('move');setSelected('');setError('');setNotice('');setCreating(false);setNewLabel('');
    void loadImage(item,project).then(value=>{
      if(ticket.current!==n)return;
      if(value.job.saved_revision!==value.revision){
        setSaved(prev=>prev.filter(id=>id!==item.id));
      }
      setFrame(value);
    }).catch(e=>{if(ticket.current===n)setError(detail(e));});
    return ()=>{ticket.current++;};
  },[item,project,reload]);

  // Writes use the displayed revision. The server owns the draft and its undo history.
  async function edit(action:()=>Promise<unknown>,message:string,change=true) {
    if (!current || disabled || writing.current || !live() || save) return false;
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
        setChanged(prev=>prev.includes(item.id)?prev:[...prev,item.id]);
        setSaved(prev=>prev.filter(id=>id!==item.id));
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
    if(op.kind==='review'){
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
    if(index!==position && needsCheck && changed.includes(item.id)){
      setOriginal(false);setPending({kind:'review',then:index});return;
    }
    setPosition(index);
  }
  function review(kind:'single'|'batch'){
    if(!current)return;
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
  useEffect(()=>{
    command.current=text=>{
      if(!disabled && pending) {
        const confirm=pending.kind==='class'?'确认改类':pending.kind==='review'?'确认本图轮廓':
          pending.kind==='add'?'确认补标':'确认删除';
        if(text.trim()===confirm){apply();return true;}
      }
      const op=editCommand(text);
      if(op===null)return false;
      if(op==='cancel') {
        if (!busy) {
          setPending(undefined);
          setSave(undefined);
          setNotice('已取消当前选择。');
        } else setNotice('正在写入，请稍候。');
        return true;
      }
      if(locked){setNotice('请先完成当前操作，或取消后再切换。');return true;}
      if(typeof op==='number')go(op);
      else if(op==='next'||op==='prev')go(position+(op==='next'?1:-1));
      else if(op==='close')close();
      else if(!current)setNotice('请等图片载入后重试。');
      else if(typeof op==='object'){
        if(readOnly)setNotice('本图只读，无法修改。');
        else if('radius' in op){
          if(op.radius<1 || op.radius>32)setNotice('橡皮半径可选 1 到 32 像素。');
          else {changeMode('erase');setRadius(op.radius);}
        } else {
          const target=current.labels.find(l=>l.name===op.label);
          if(!target)setNotice('未找到「'+op.label+'」，可先点「＋ 新标签」创建。');
          else if(target.id===label && !current.working.image_class?.conflict)setNotice('当前类别已是「'+op.label+'」。');
          else {setOriginal(false);setNotice('');choose(target.id);}
        }
      }
      else if(op==='undo'){if(!readOnly)undo();}
      else if(op==='check'){
        if(combined && !readOnly && !checked){setOriginal(false);setPending({kind:'review'});}
        else setNotice('可说“保存本图”核对保存内容。');
      }
      else if(op==='single'||op==='batch')review(op);
      else if(op==='original'||op==='overlay'){changeMode('move');setOriginal(op==='original');}
      else changeMode(op);
      root.current?.scrollIntoView({block:'nearest'});
      return true;
    };
    return ()=>{command.current=null;};
  });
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
        {items.map((i,k)=><option key={i.id} value={k}>{k+1} / {items.length} · {i.name}{saved.includes(i.id)?' · 已保存':changed.includes(i.id)?' · 草稿':''}</option>)}
      </select>
      <button disabled={locked || !position} onClick={()=>go(position-1)}>上一张</button>
      <button disabled={locked || position===items.length-1} onClick={()=>go(position+1)}>下一张</button>
      <button className="cc-end" disabled={busy || !!pending || !!save} onClick={close}>收起</button>
    </div>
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
        <strong>{pending.kind==='review'?'确认本图可见轮廓和补画区域？未保存前仍可撤销。':pending.kind==='class'?'整图所有区域改为「'+current.labels.find(l=>l.id===pending.id)?.name+'」？':
          pending.kind==='remove'?'删除所点区域？':pending.kind==='cut'?'删除圈内标注？':'把选区加入草稿？'}</strong>
        <button className="draft-primary" disabled={disabled} onClick={apply}>确认{pending.kind==='review'?'本图轮廓':pending.kind==='add'?'补标':pending.kind==='class'?'改类':'删除'}</button>
        <button disabled={busy} onClick={()=>setPending(undefined)}>取消</button>
      </div> : !save && <small>{readOnly?current.working.image_class?.reason:
        !label && (mode==='brush'||mode==='polygon')?'请先选择或创建类别。':original?'原图 · 点击「显示标注」恢复轮廓。':hint}</small>}
      {current.risks && <p role="alert">请检查{current.risks}</p>}
      {!pending && !save && <div className="cc-line">
        <small>{current.overlay?.legend?.map(l=>l.name+' × '+l.count).join('，')}
          {evidence?.indices.length===1 && ' · 第 '+(evidence.indices[0]+1)+' 波段 · 阈值 '+Number(evidence.threshold.toPrecision(5))}</small>
        {needsCheck && <button disabled={locked || readOnly} onClick={()=>{setOriginal(false);setPending({kind:'review'});}}>核查本图</button>}
        <button className="cc-end" disabled={locked || readOnly} onClick={()=>review('single')}>保存本图</button>
        {items.length>1 && !!remaining.length && <button className="draft-primary" disabled={locked} onClick={()=>review('batch')}>核对并保存本批</button>}
      </div>}
      {save && <>
        <SaveDialog chat={save==='batch'} inline={save==='single'} intent={save}
          id={save==='batch'?summary[0].id:item.id} note="" images={save==='batch'?summary:[item]} initialIds={summary.map(i=>i.id)}
          batchRef={save==='batch'?batch:undefined} includeContours disabled={disabled}
          onPublishing={setBusy} cancel={()=>setSave(undefined)} complete={async (results,done)=>{
            if(!live())return;
            const ids=results.filter(r=>r.saved?.export.ok).map(r=>r.cube_id);
            setSaved(prev=>[...new Set([...prev,...ids])]);
            setChanged(prev=>prev.filter(id=>!ids.includes(id)));
            if(done){
              setSave(undefined);
              setNotice('已保存并导出 '+ids.length+' 张。');
              setBusy(true);
              try {
                const [next]=await Promise.all([loadImage(item,project,current.base),session.annotationSaved(ids)]);
                if(live())setFrame(next);
              } catch {if(live()){
                setFrame(undefined);setError('标注已保存，请刷新画布查看。');
              }}
              finally {if(live())setBusy(false);}
            }else if(ids.length)session.annotationChanged(ids);
          }}/>
        {save==='single' && <button disabled={busy} onClick={()=>setSave(undefined)}>返回修改</button>}
      </>}
    </> : !error && <p role="status">正在读取标注和原图…</p>}
    {notice && <p role="status">{notice}</p>}
    {current && saved.length===items.length && !save && !pending && !session.active?.workflow_state?.training_draft?.active && <div className="cc-line">
      <button disabled={disabled} onClick={()=>{close();void session.sendAction({kind:'annotation_complete',cube_ids:items.map(i=>i.id)});}}>
        用已保存的 {saved.length} 张配置训练
      </button>
    </div>}
    {error && <p role="alert">{error} <button disabled={busy || !!save} onClick={()=>setReload(v=>v+1)}>刷新画布</button></p>}
  </section>;
}
