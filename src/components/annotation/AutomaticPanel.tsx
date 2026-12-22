import { useEffect, useRef, useState } from 'react';
import { automatic, autoRunning, unresolved, type Curves, type Decision, type ReviewAction, type AutoJob, type AutoCandidate } from './auto-api.ts';
import { drafts } from './draft-api.ts';
import { describeAnnotationError, type Label, type ReviewPreview, type SamView } from './types.ts';

export type AutoReviewController = { accept(): void; reject(): void; pick(point: [number, number]): void };
export type AutoReviewState = {
  imageLabel?:string;
  focusDetail?:string;
  focusRef?: string; focusBounds?: ReviewPreview['focus_bounds']; overview?: boolean;
  canFinalize?: boolean; cube?: string; jobRef?: string; revision?: number; prefilled?: number; pending: number; accepted: number; selected: boolean; status: string; saved?: boolean; checked?: boolean; noTarget?: boolean };

type Props = { id: string; projectId?: string; labels: Label[]; view: SamView | null; disabled: boolean; blocked: boolean;
  onPreview(value: ReviewPreview | null): void; onBusy(value: boolean): void; onApplied(): Promise<void>;
  onAdjust?():void;
  labelPanel?: React.ReactNode; drawing?: boolean; adjusting?: boolean; resume?: AutoReviewState; api?: typeof automatic; reviewOnly?: boolean; refreshVersion?: string;
  onController?(value: AutoReviewController | null): void; onState?(value: AutoReviewState): void };

export default function AutomaticPanel({ id, projectId, labels, disabled, blocked, onPreview, onBusy, onApplied, drawing, adjusting = true, resume, onAdjust, api = automatic, reviewOnly = false, refreshVersion, onController, onState }: Props) {
  const initialView = useRef(resume);
  const [job, setJob] = useState<AutoJob | null>(null), [selected, setSelected] = useState('');
  const [error,setError] = useState('');
  const [working, setWorking] = useState(false), [loading, setLoading] = useState(true);
  const [poll,setPoll] = useState(0);
  const callbacks = useRef({ onPreview, onBusy, onApplied, onController, onState }); callbacks.current = { onPreview, onBusy, onApplied, onController, onState };
  const alive = useRef(true), operation = useRef(false);
  const [loadedVersion, setLoadedVersion] = useState<string>();
  const [refreshAttempt, setRefreshAttempt] = useState(0);
  // Undo can finish in the workbench before this panel has read the restored revision.
  const refreshing = !!refreshVersion && loadedVersion !== refreshVersion;
  const running = autoRunning(job), locked = disabled || working || running || blocked || loading || refreshing;
  const [reason,setReason] = useState('');
  const [page,setPage] = useState(0), [overview,setOverview] = useState(false);
  const [split, setSplit] = useState(false), [axis,setAxis] = useState<'x'|'y'>('x'), [position,setPosition]=useState(50);
  const [guideReady,setGuideReady] = useState('');
  const [guideError,setGuideError] = useState('');
  const [pictures,setPictures] = useState<{key:string;images:Record<string,string>} | null>(null);
  const compact = reviewOnly && !adjusting;
  const priority = (c:AutoCandidate) => {
    // Whole-image mode projects the image label onto every unresolved region.
    // Use region risk even for those prefilled candidates.
    if (c.status==='later') return 3;
    if (c.status==='trim' || c.foreground==='suspect') return 0;
    return c.risk==='normal' ? 2 : !c.risk || c.risk==='miss' ? 1 : 0;
  };
  const pendingRegions = (candidates:AutoCandidate[]) => {
    const items = candidates.filter(unresolved);
    return reviewOnly ? items.sort((a,b)=>priority(a)-priority(b)) : items;
  };
  const pending = pendingRegions(job?.candidates ?? []);
  const painted = pending.filter(c=>!!c.draft_label_id);
  const accepted = job?.candidates.filter(c=>c.status==='accepted') ?? [];
  const filtered = pending;
  const lastPage = Math.max(0,Math.ceil(filtered.length/8)-1), currentPage = Math.min(page,lastPage);
  const shown = filtered.slice(currentPage*8,currentPage*8+8);
  const candidate = !compact && !overview ? shown.find(c=>c.candidate_ref===selected) : undefined;
  const first = shown[0];
  const selectingFirst = reviewOnly && !compact && !overview && !candidate && !!first;
  const focus = overview || job?.needs_refresh ? undefined :
    candidate ?? first ?? (!pending.length ? accepted.find(c=>c.candidate_ref===selected) ?? accepted[0] : undefined);
  const eligibleRefs = pending.filter(c=>c.batch_allowed && c.status==='pending').map(c=>c.candidate_ref);
  const [chosen,setChosen]=useState<string[]>([]);
  const [curves,setCurves]=useState<{key:string;data:Curves|null}|null>(null);
  const [evidenceOpen,setEvidenceOpen]=useState(false);
  const pageRefs = shown.filter(c=>eligibleRefs.includes(c.candidate_ref)).map(c=>c.candidate_ref);
  const mergeRefs = shown.filter(c=>chosen.includes(c.candidate_ref)).map(c=>c.candidate_ref);
  const selectedRefs = chosen.length ? (mergeRefs.every(r=>pageRefs.includes(r)) ? mergeRefs : []) : pageRefs;
  const key = [id,job?.job_ref,job?.current_revision,job?.image_label_id,job?.reference_id,job?.folder_batch,job?.statistics?.expanded].join(':');
  const galleryKey = key+':'+shown.map(c=>c.candidate_ref).join(',');
  const curveKey = key+':'+candidate?.candidate_ref;
  const guideKey = split && candidate ? [curveKey,axis,position].join(':') : '';
  useEffect(()=>setChosen([]),[galleryKey]);
  useEffect(()=>{
    if (!evidenceOpen || compact || !candidate || !job?.job_ref || job.needs_refresh || !api.spectra) return;
    if(curves?.key===curveKey && curves.data)return;
    let active=true;
    void api.spectra(id,job.job_ref,candidate.candidate_ref).then(data=>{
      if(active && data.candidate_ref===candidate.candidate_ref && (!data.reference_id || data.reference_id===job.reference_id)){
        setCurves({key:curveKey,data});
      }
    }).catch(()=>{if(active)setCurves({key:curveKey,data:null});});
    return ()=>{active=false;};
  },[api,id,curveKey,job?.needs_refresh,compact,evidenceOpen]);
  const stats = job?.statistics;
  const previewRef = candidate?.candidate_ref;
  const [displayed,setDisplayed] = useState<{job:typeof job;ref?:string}>();
  const canFinalize = job?.status==='ready' && !job.needs_refresh && !stats?.at_limit &&
    !job.image_review && !!pending.length && pending.length===eligibleRefs.length && !accepted.length && !!job.can_prefill;
  useEffect(()=>{if(compact){setSelected('');setSplit(false);setOverview(false);setPage(0);}},[compact]);
  const clearSelection = () => {setPage(0);setSelected('');setOverview(false);};
  useEffect(()=>{setSplit(false);setReason('');setPosition(50);},[curveKey]);
  useEffect(()=>{
    if (selectingFirst && first) setSelected(first.candidate_ref);
  }, [selectingFirst,first]);
  useEffect(()=>{if(!candidate)setEvidenceOpen(false);},[candidate]);

  useEffect(() => {
    alive.current = true; setLoading(true);
    let stopped = false;
    void api.read(id).then(current => {
      if (stopped) return;
      const previous = initialView.current;
      if (adjusting && previous?.cube === id && previous.jobRef === current.job_ref && previous.focusRef) {
        const index = pendingRegions(current.candidates).findIndex(c=>c.candidate_ref===previous.focusRef);
        setPage(Math.max(0, Math.floor(index/8)));
        setSelected(previous.focusRef);
      }
      setJob(current); setLoadedVersion(refreshVersion);
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
      .finally(() => { if (!stopped) setLoading(false); });
    return () => { stopped = true; alive.current = false; callbacks.current.onBusy(false); callbacks.current.onPreview(null); };
  }, [id, projectId, api, reviewOnly]);
  useEffect(() => { callbacks.current.onBusy(working || (!reviewOnly && running) || loading); }, [working, running, loading, reviewOnly]);
  useEffect(() => {
    if (!refreshing || loading || working) return;
    let stopped = false;
    void api.read(id).then(async value => {
      if (!stopped && value.replace_saved && value.status==='ready' && !value.saved_revision &&
          (job?.job_ref!==value.job_ref || job?.current_revision!==value.current_revision))
        await callbacks.current.onApplied();
      if (!stopped) { setJob(value); setLoadedVersion(refreshVersion); setError(''); }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); });
    return () => { stopped = true; };
  }, [id, api, refreshVersion, refreshing, loading, working, refreshAttempt]);
  useEffect(() => {
    if (refreshing || !running || !job?.job_ref) return;
    let stopped = false;
    const timer = setTimeout(() => {
      void api.read(id, job.job_ref!).then(async value => {
        if (stopped) return;
        setJob(value); setError('');
        if (value.status==='ready' && (value.replace_saved || (value.statistics?.expanded && !job.statistics?.expanded)))
          await callbacks.current.onApplied();
      })
        .catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
        .finally(() => { if (!stopped) setPoll(n => n + 1); });
    }, 1000);
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, api, running, job?.job_ref, poll, refreshing]);
  useEffect(() => {
    let stopped = false;
    // Retain the last frame while drawing. A changed revision blocks edits until
    // the new full-resolution preview has arrived.
    if (!drawing || job?.needs_refresh || job?.status !== 'ready') callbacks.current.onPreview(null);
    setGuideReady(''); setGuideError('');
    if (selectingFirst || refreshing || job?.needs_refresh || job?.status !== 'ready' || !job.job_ref) return;
    const known = pictures?.key===key ? pictures.images : {};
    const missing = !compact && !overview && reviewOnly ? shown.map(c=>c.candidate_ref).filter(ref=>!known[ref]) : [];
    void api.preview(id, job.job_ref, previewRef, split && candidate ? {axis,position,revision:job.current_revision} : undefined, missing).then(({images,...value}) => {
      if (stopped) return;
      if (images) setPictures({key,images:{...known,...images}});
      callbacks.current.onPreview(value); setDisplayed({job,ref:previewRef}); setGuideReady(guideKey);
    }).catch(e => {
      if (!stopped) {
        callbacks.current.onPreview(null);
        (guideKey ? setGuideError : setError)(describeAnnotationError(e));
      }
    });
    return () => { stopped = true; };
  }, [id, api, job, previewRef, split,axis,position,refreshing,drawing,selectingFirst,galleryKey,compact,overview,reviewOnly]);

  const perform = async (action: () => Promise<void>) => {
    if (operation.current) return;
    operation.current = true; setWorking(true); setError('');
    try { await action(); }
    catch (e) {
      if (alive.current) {
        setError(describeAnnotationError(e));
        // A failed HTTP receipt may follow a committed review. Recover server truth.
        try { setJob(await api.read(id, job?.job_ref ?? undefined)); await callbacks.current.onApplied(); } catch { /* Keep original error. */ }
      }
    } finally { operation.current = false; if (alive.current) setWorking(false); }
  };
  const review = (action: ReviewAction, target = candidate) => {
    if (action==='split' && (!guideKey || guideReady!==guideKey)) return;
    if (locked || !target || !job?.job_ref || displayed?.job!==job || displayed.ref!==target.candidate_ref) return;
    void perform(async () => {
      const current = await drafts.get(id);
      await api.review(id, { job_ref:job.job_ref!, candidate_ref:target.candidate_ref,
        revision:job.current_revision ?? current.revision, action, ...(action==='reject'?{reason}:{}),
        ...(action==='split'?{axis,position}:{}) });
      if (!alive.current) return;
      const next = await api.read(id, job.job_ref!);
      const visible = pendingRegions(next.candidates).slice(currentPage*8,currentPage*8+8);
      setReason(''); setJob(next);
      setSelected(visible.find(c=>c.candidate_ref!==target.candidate_ref)?.candidate_ref ?? '');
      if(action==='split')clearSelection();
      await callbacks.current.onApplied();
    });
  };
  useEffect(() => {
    if (compact || job?.needs_refresh) return;
    callbacks.current.onController?.({ accept: () => review('accept'), reject: () => review('reject'),
      pick: point => { if (locked || !job?.job_ref) return; void perform(async () => {
        const result = await api.pick(id, job.job_ref!, point);
        if (alive.current && result.candidate_ref) {
          const index = pending.findIndex(c=>c.candidate_ref===result.candidate_ref);
          clearSelection();setPage(Math.floor(Math.max(index,0)/8));setSelected(result.candidate_ref);
        }
      }); } });
    return () => callbacks.current.onController?.(null);
  }, [job, selected, locked, id, api,currentPage,overview,reason,compact,displayed]);
  const checked = !!job?.image_review && job.image_review.revision === job.current_revision;
  const saved = job?.saved_revision !== undefined && job.saved_revision === job.current_revision;
  useEffect(() => { callbacks.current.onState?.({ cube:id, imageLabel:job?.image_label_id, jobRef:job?.job_ref ?? undefined, revision:job?.current_revision,
      focusRef:focus?.candidate_ref, focusBounds:focus?.focus_bounds, overview,
      canFinalize:canFinalize && !refreshing, prefilled:painted.length, pending:pending.length, accepted:accepted.length,
      selected: !!candidate, status: loading ? 'loading' : job?.status ?? 'empty', saved, checked: checked && job?.image_review?.status === 'checked',
      noTarget: checked && job?.image_review?.status === 'no_target' }); }, [job, candidate, focus, overview, checked, saved, refreshing, canFinalize, id, loading]);
  const decide = (action: Decision, candidates = selectedRefs) => {
    if (!job?.job_ref || locked) return;
    if (action==='expand_limit' && job.has_review_edits && !window.confirm(
      '本图已有人工调整。将保留已核对的决定和手工标注，重新计算其余候选。继续吗？')) return;
    if (action === 'discard' && !window.confirm('放弃本轮的核查和编辑？将恢复开始前的草稿，已保存文件保持不变。')) return;
    void perform(async () => {
      const current = await drafts.get(id);
      await api.decide(id, {job_ref:job.job_ref!, revision:job.current_revision ?? current.revision, action,
        ...(action==='adopt'||action==='merge'?{candidates}:{}) });
      if (action==='expand_limit') {clearSelection();setPictures(null);}
      else setSelected('');
      setChosen([]); setJob(await api.read(id)); await callbacks.current.onApplied();
    });
  };
  if(drawing)return error?<p role="alert">{error}</p>:null;
  if(refreshing)return <div role="status">{error || '正在更新候选…'}{error && <button onClick={()=>setRefreshAttempt(n=>n+1)}>重试</button>}</div>;
  const title=labels.find(l=>l.id===job?.image_label_id)?.name;
  return <div className="annotation-auto-review-status" aria-label="区域核查">
    {error && <p role="alert">{error}</p>}
    {loading && <p>正在读取候选…</p>}
    {running && <p role="status">{job?.phase} · {job?.completed} / {job?.total}</p>}
    {job?.status==='canceled' ? <p role="status">上次生成已取消，已有标注保留。可在标注设置中重新选择图片。</p>
      : job?.error && <p role="alert">{job.error.detail}</p>}
    {job?.needs_refresh && <p role="alert">{job.needs_refresh}</p>}
    {job?.status==='ready' && !job.needs_refresh && <>
      <strong>{title} · {saved ? '本图已保存' : '待核对 '+pending.length+' · 已保留 '+accepted.length}</strong>
      {stats?.at_limit && <>
        <p role="alert">已达 {job.candidates.length} 个候选上限，可能漏检。尚有 {stats.unprocessed} 个原始掩膜未处理，数量不代表漏检物体数。</p>
        {job.expand_limit && <>
          <p className="annotation-hint">复用本图轮廓，上限提高至 {job.expand_limit} 个。搜索密度不变，生成后仍需核对保存。</p>
          <button type="button" className="annotation-primary" disabled={locked}
            onClick={()=>decide('expand_limit')}>提高上限并重新生成</button>
        </>}
        {job.cache_notice && <p className="annotation-hint">轮廓缓存不可用，需在生成设置中重新分割本图。</p>}
      </>}
      {stats && !!stats.density && <small>{stats.density===32 ? '历史搜索' : '搜索 '+stats.density+' × '+stats.density} · {stats.raw} 个原始掩膜{job.reused_contours?' · 复用轮廓':''}</small>}
      {!pending.length && !accepted.length && <p>没有目标轮廓，请补画或确认无目标。</p>}
      {compact && !saved && <button disabled={locked} onClick={onAdjust}>核对轮廓</button>}
      {!compact && <>
        <div className="review-actions">
          <button disabled={locked} onClick={()=>setOverview(!overview)}>{overview?'逐个核对':'查看整图'}</button>
          {shown.map((c,i)=><span key={c.candidate_ref}>
            {c.pixel_count>0 && <input type="checkbox" disabled={locked}
              aria-label={'勾选区域 '+(currentPage*8+i+1)} checked={chosen.includes(c.candidate_ref)}
              onChange={e=>setChosen(e.target.checked?[...chosen,c.candidate_ref]:chosen.filter(r=>r!==c.candidate_ref))}/>}
            <button aria-pressed={selected===c.candidate_ref} disabled={locked}
            onClick={()=>{setOverview(false);setSelected(c.candidate_ref);}}>
            {pictures?.key===key && pictures.images[c.candidate_ref] && <img width="48" alt="" src={'data:image/png;base64,'+pictures.images[c.candidate_ref]}/>}
            {currentPage*8+i+1} · {c.pixel_count} px</button></span>)}
        </div>
        {lastPage>0 && <div><button disabled={locked||!currentPage} onClick={()=>setPage(currentPage-1)}>上一页</button>
          {currentPage+1}/{lastPage+1}<button disabled={locked||currentPage===lastPage} onClick={()=>setPage(currentPage+1)}>下一页</button></div>}
        {candidate && <>
          {candidate.reason && <p role="status">{candidate.reason}</p>}
          <details open={evidenceOpen} onToggle={e=>setEvidenceOpen(e.currentTarget.open)}><summary>查看轮廓与光谱</summary>
            <CurveChart curves={curves?.key===curveKey ? curves.data : undefined}/>
          </details>
          <div className="review-actions">
            <button disabled={locked || displayed?.job!==job || displayed.ref!==candidate.candidate_ref} onClick={()=>review('accept')}>保留</button>
            <button disabled={locked || displayed?.job!==job || displayed.ref!==candidate.candidate_ref} onClick={()=>review('reject')}>删除</button>
            <button disabled={locked} onClick={()=>setSplit(!split)}>{split?'取消拆分':'拆分'}</button>
          </div>
          {split && <><select disabled={locked} value={axis} onChange={e=>setAxis(e.target.value as 'x'|'y')}>
            <option value="x">左右拆分</option><option value="y">上下拆分</option></select>
            <input aria-label="拆分位置" type="range" min={1} max={99} value={position} onChange={e=>setPosition(Number(e.target.value))}/>
            {guideError && <p role="alert">{guideError}</p>}
            <button disabled={locked || guideReady!==guideKey} onClick={()=>review('split')}>确认拆分</button></>}
        </>}
        {mergeRefs.length>1 && <button disabled={locked || displayed?.job!==job}
          onClick={()=>decide('merge',mergeRefs)}>合并所选轮廓（{mergeRefs.length}）</button>}
        {!!selectedRefs.length && <button disabled={locked || displayed?.job!==job} onClick={()=>decide('adopt')}>{chosen.length?'保留所选轮廓':'保留本页正常轮廓'}（{selectedRefs.length}）</button>}
        {!pending.length && !accepted.length && !checked && <button disabled={locked} onClick={()=>decide('no_target')}>确认无目标</button>}
      </>}
      {checked && <p role="status">{saved?'已保存':job.image_review?.status==='no_target'?'无目标，不写文件':'整图已核查，等待保存'}</p>}
    </>}
    {job?.job_ref && (!compact || job.replace_saved || !!job.needs_refresh || job.status!=='ready') && !running && !saved && <button disabled={locked} onClick={()=>decide('discard')}>放弃本轮</button>}
  </div>;
}

function CurveChart({curves}:{curves?:Curves|null}){
  if (!curves?.mean || (!curves.surround&&!curves.references?.length) || curves.axis.length<2)
    return <p className="annotation-hint">{curves===undefined?'读取区域与周边光谱…':'缺少可比曲线，周边或区域没有可用光谱。'}</p>;
  const {surround,axis,unit,references=[],median}=curves;
  const mean=median??curves.mean;
  const series=[...mean,...(surround??[]),...references.flatMap(r=>r.values)];
  const low=Math.min(...series),high=Math.max(...series);
  const points=(values:number[])=>values.map((n,i)=>[
    4+292*(axis[i]-axis[0])/(axis[axis.length-1]-axis[0]),76-70*(n-low)/(high-low||1)].join(',')).join(' ');
  return <figure className="l2-curves">
    <figcaption>{median?'区域中位谱':'区域均值'} · <span>{surround?'周边 3 像素均值':'周边没有有效光谱'}</span>
      {references.map((r,i)=><b key={i} style={{color:i?'#8a47ba':'#397738'}}> · {r.name}</b>)}</figcaption>
    <svg viewBox="0 0 300 80" role="img" aria-label="区域与周边实测光谱对比">
      <path stroke="#dbe4eb" d="M4 6H296M4 41H296M4 76H296"/>
      {surround&&<polyline fill="none" stroke="#b56516" strokeWidth="1.8" points={points(surround)}/>}
      <polyline fill="none" stroke="#087790" strokeWidth="2" points={points(mean)}/>
      {references.map((r,i)=><polyline key={i} strokeDasharray={i?'2 2':'6 2'} stroke={i?'#8a47ba':'#397738'}
        strokeWidth="1.7" fill="none" points={points(r.values)}/>)}
    </svg>
    <small>{axis[0]}–{axis[axis.length-1]} {unit} · 读数 {low.toPrecision(3)}–{high.toPrecision(3)}{!references.length && ' · 无类别参考谱'}</small>
  </figure>;
}
