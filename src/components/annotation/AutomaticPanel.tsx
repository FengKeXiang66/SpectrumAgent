import { useEffect, useRef, useState } from 'react';
import { automatic, riskNames, type Curves, type AutoCandidate, autoRunning, defaultClassMapping, unresolved, type Decision, type ReviewAction, type AutoJob, type AutoModel } from './auto-api.ts';
import { drafts } from './draft-api.ts';
import { ReferenceLimits, ReferencePixels, SkippedReferences } from './ReferenceQuality.tsx';
import { describeAnnotationError, type Label, type ReviewPreview, type SamView } from './types.ts';

export type AutoReviewController = { accept(labelId: string): void; reject(): void; pick(point: [number, number]): void };
export type AutoReviewState = {
  directorySuggestion?:string;
  focusDetail?:string;
  focusRef?: string; focusBounds?: ReviewPreview['focus_bounds']; overview?: boolean;
  canFinalize?: boolean; cube?: string; jobRef?: string; revision?: number; prefilled?: number; pending: number; accepted: number; selected: boolean; status: string; saved?: boolean; checked?: boolean; noTarget?: boolean };

type Props = { id: string; projectId?: string; labels: Label[]; view: SamView | null; disabled: boolean; blocked: boolean;
  onPreview(value: ReviewPreview | null): void; onBusy(value: boolean): void; onApplied(): Promise<void>;
  onAdjust?():void;
  labelPanel?: React.ReactNode; drawing?: boolean; adjusting?: boolean; resume?: AutoReviewState; api?: typeof automatic; reviewOnly?: boolean; refreshVersion?: string;
  onController?(value: AutoReviewController | null): void; onState?(value: AutoReviewState): void };

export default function AutomaticPanel({ id, projectId, labels, view, disabled, blocked, onPreview, onBusy, onApplied, drawing, adjusting = true, resume, labelPanel, onAdjust, api = automatic, reviewOnly = false, refreshVersion, onController, onState }: Props) {
  const initialView = useRef(resume);
  const [models, setModels] = useState<AutoModel[]>([]), [modelId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [job, setJob] = useState<AutoJob | null>(null), [selected, setSelected] = useState('');
  const [labelId, setLabelId] = useState(''), [error, setError] = useState('');
  const [working, setWorking] = useState(false), [loading, setLoading] = useState(true);
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<8 | 16>(8);
  const [minimum, setMinimum] = useState(16), [poll, setPoll] = useState(0);
  const callbacks = useRef({ onPreview, onBusy, onApplied, onController, onState }); callbacks.current = { onPreview, onBusy, onApplied, onController, onState };
  const alive = useRef(true), operation = useRef(false);
  const [loadedVersion, setLoadedVersion] = useState<string>();
  const [refreshAttempt, setRefreshAttempt] = useState(0);
  // Undo can finish in the workbench before this panel has read the restored revision.
  const refreshing = !!refreshVersion && loadedVersion !== refreshVersion;
  const running = autoRunning(job), locked = disabled || working || running || blocked || loading || refreshing;
  const [chosen, setChosen] = useState<string[]>([]), [reason, setReason] = useState('');
  const [risk, setRisk] = useState(''), [category, setCategory] = useState('');
  const [page, setPage] = useState(0), [overview, setOverview] = useState(false);
  const [split, setSplit] = useState(false), [axis,setAxis] = useState<'x'|'y'>('x'), [position,setPosition]=useState(50);
  const [guideReady,setGuideReady] = useState('');
  const [guideError,setGuideError] = useState('');
  const [detail,setDetail] = useState<{key:string; bounds:[number,number,number,number]}>();
  const [pictures,setPictures] = useState<{key:string;images:Record<string,string>} | null>(null);
  const [curves,setCurves] = useState<{key:string;data:Curves|null} | null>(null);
  const compact = reviewOnly && !adjusting;
  const expected = job?.folder_check;
  const purifying = job?.scheme?.steps[2]?.id==='sam_purify';
  const pending = job?.candidates.filter(unresolved) ?? [];
  const painted = pending.filter(c=>!!c.draft_label_id);
  const skipped = pending.filter(c=>c.angle_skipped).length;
  const remaining = pending.length - painted.length - skipped;
  const accepted = job?.candidates.filter(c=>c.status==='accepted') ?? [];
  const reviewRisk = (c:AutoCandidate) => c.material?.status==='conflict' || c.folder?.conflict ? 'conflict' : c.risk ?? 'unknown';
  const riskLabel = (c:AutoCandidate) => c.material?.review_required ?
    (c.material.image_mixed?'疑似多材质':'材质待核查') : c.material && !job?.folder_issue && !job?.reference_issue ?
    (c.material.status==='conflict'?'疑似错放':c.material.status==='verified'?(c.draft_label_id?'一致 · 已预填':'一致 · 待核查'):'未核验') : c.angle_skipped ? '超出光谱角上限' : c.draft_label_id ? (c.folder?.single_object?'目录已预填':expected?'已预填 · 待核查':'已自动标注') : c.folder?.token && !c.recommendation.label_id && reviewRisk(c)==='unknown'
    ? '请手动选择类别' : riskNames[reviewRisk(c)];
  const matches = (c:AutoCandidate) => (!risk || reviewRisk(c)===risk)
    && (!category || (c.folder?.token ? c.folder.label_id : c.recommendation.label_id ?? c.recommendation.ranking?.[0]?.label_id ?? 'none')===category);
  const filtered = pending.filter(matches);
  const [evidenceOpen,setEvidenceOpen]=useState(false);
  const lastPage = Math.max(0,Math.ceil(filtered.length/8)-1), currentPage = Math.min(page,lastPage);
  const shown = filtered.slice(currentPage*8,currentPage*8+8);
  const candidate = !compact && !overview ? shown.find(c=>c.candidate_ref===selected) : undefined;
  const first = (compact ? pending.find(c=>c.status==='pending' && c.material?.status==='conflict') : undefined) ??
    shown.find(c=>c.status==='pending' && !c.draft_label_id && !c.angle_skipped) ??
    shown.find(c=>!c.draft_label_id && !c.angle_skipped) ?? shown.find(c=>c.draft_label_id) ?? shown[0];
  const focus = overview || job?.needs_refresh ? undefined :
    candidate ?? first ?? (!pending.length ? accepted.find(c=>c.candidate_ref===selected) ?? accepted[0] : undefined);
  const suggested = shown.filter(c=>(expected ? !!c.folder?.token && c.draft_label_id===expected.label_id : !c.draft_label_id)
    && c.status==='pending' && c.risk==='normal' && c.batch_allowed && !c.folder?.reason && labels.some(l=>l.id===c.recommendation.label_id));
  const selectedRefs = suggested.map(c=>c.candidate_ref).filter(ref=>chosen.includes(ref));
  const key = [id,job?.job_ref,job?.current_revision,job?.reference_id,job?.reference_issue,expected?.batch_id,job?.folder_issue].join(':');
  const galleryKey = key+':'+shown.map(c=>c.candidate_ref).join(',');
  const curveKey = key+':'+candidate?.candidate_ref;
  const guideKey = split && candidate ? [curveKey,axis,position].join(':') : '';
  const labelName = (value?:string|null) => labels.find(l=>l.id===value)?.name ?? (value?'标签待核对':'未指定');
  const stats = job?.statistics;
  const material = stats?.material;
  const spatial = candidate?.material?.spatial;
  const quickRef = compact && focus && unresolved(focus) && focus.material?.status==='conflict' &&
    !material?.unresolved ? focus.candidate_ref : undefined;
  const previewRef = candidate?.candidate_ref ?? quickRef;
  const [displayed,setDisplayed] = useState<{job:typeof job;ref?:string}>();
  const quickLocked = locked || displayed?.job!==job || displayed?.ref!==quickRef;
  const zoom = candidate && !split && detail?.key===curveKey ? detail : undefined;
  const canFinalize = job?.status==='ready' && !job.needs_refresh && !stats?.at_limit && !material?.automatic_blocked &&
    material?.fast_save_allowed!==false &&
    !job.image_review && remaining===0 && painted.length+accepted.length>0;
  const simple = canFinalize && !!onState && (!expected || compact);
  useEffect(() => {
    if (compact) {
      setSelected(''); setSplit(false); setRisk(''); setCategory(''); setOverview(false); setPage(0); setChosen([]);
    }
  }, [compact]);
  const clearSelection = () => {setPage(0);setChosen([]);setSelected('');setOverview(false);};
  useEffect(()=>{setChosen([]); setSplit(false); setReason('');},[galleryKey]);
  useEffect(()=>{setSplit(false);setDetail(undefined);setReason('');setPosition(50);},[curveKey]);
  useEffect(()=>{
    if(compact || !reviewOnly || job?.status!=='ready' || !job.job_ref || !shown.length || !api.thumbnails)return;
    let active=true;
    void api.thumbnails(id,job.job_ref,shown.map(c=>c.candidate_ref)).then(value=>{
      if(active)setPictures({key:galleryKey,images:value.images});
    }).catch(()=>{if(active)setPictures({key:galleryKey,images:{}});});
    return ()=>{active=false;};
  },[api,galleryKey,job?.status,reviewOnly,compact]);
  useEffect(()=>{
    if(!evidenceOpen || compact || !reviewOnly || job?.status!=='ready' || !job.job_ref || !candidate || !api.spectra)return;
    let active=true;
    void api.spectra(id,job.job_ref,candidate.candidate_ref).then(data=>{
      if(active && (!data.reference_id || data.reference_id===job.reference_id) && data.candidate_ref===candidate.candidate_ref)setCurves({key:curveKey,data});
    }).catch(()=>{if(active)setCurves({key:curveKey,data:null});});
    return ()=>{active=false;};
  },[api,curveKey,job?.status,reviewOnly,compact,evidenceOpen]);
  const model = models.find(m => m.id === modelId);
  useEffect(() => {
    if (reviewOnly && !compact && !overview && !candidate && first) setSelected(first.candidate_ref);
  }, [reviewOnly, job, candidate, galleryKey, overview, compact, first]);

  useEffect(() => {
    alive.current = true; setLoading(true);
    let stopped = false;
    // BatchPreparation owns the model selector when this panel only reviews.
    void Promise.all([reviewOnly ? {items: [] as AutoModel[]} : api.models(id), api.read(id)]).then(([listing, current]) => {
      if (stopped) return;
      const previous = initialView.current;
      if (adjusting && previous?.cube === id && previous.jobRef === current.job_ref && previous.focusRef) {
        const index = current.candidates.filter(unresolved).findIndex(c=>c.candidate_ref===previous.focusRef);
        setPage(Math.max(0, Math.floor(index/8)));
        setSelected(previous.focusRef);
      }
      setModels(listing.items); setJob(current); setLoadedVersion(refreshVersion);
      if (reviewOnly) return;
      try {
        const saved = JSON.parse(localStorage.getItem(`spectrum.annotation.auto.${projectId}`) ?? 'null');
        const remembered = listing.items.find(m => m.id === saved?.modelId);
        if (remembered) {
          setModelId(remembered.id);
          setMapping(Object.fromEntries(remembered.classes.flatMap(c => {
            const label = saved.mapping?.[c.id] ?? c.label_id;
            return labels.some(l => l.id === label) ? [[c.id, label]] : [];
          })));
        }
        if ([0,1,2,3,5,10].includes(saved?.radius)) setRadius(saved.radius);
        if ([8,16].includes(saved?.density)) setDensity(saved.density);
        if ([4,16,64,256].includes(saved?.minimum)) setMinimum(saved.minimum);
      } catch { /* Preferences are optional; all mappings are revalidated by the backend. */ }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
      .finally(() => { if (!stopped) setLoading(false); });
    return () => { stopped = true; alive.current = false; callbacks.current.onBusy(false); callbacks.current.onPreview(null); };
  }, [id, projectId, api, reviewOnly]);
  useEffect(() => { callbacks.current.onBusy(working || (!reviewOnly && running) || loading); }, [working, running, loading, reviewOnly]);
  useEffect(() => {
    if (!refreshing || loading || working) return;
    let stopped = false;
    void api.read(id).then(value => {
      if (!stopped) { setJob(value); setLoadedVersion(refreshVersion); setError(''); }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); });
    return () => { stopped = true; };
  }, [id, api, refreshVersion, refreshing, loading, working, refreshAttempt]);
  useEffect(() => {
    if (refreshing || !running || !job?.job_ref) return;
    let stopped = false;
    const timer = setTimeout(() => {
      void api.read(id, job.job_ref!).then(value => { if (!stopped) { setJob(value); setError(''); } })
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
    if (refreshing || job?.needs_refresh || job?.status !== 'ready' || !job.job_ref) return;
    void api.preview(id, job.job_ref, previewRef, split && candidate ? {axis,position,revision:job.current_revision} : undefined).then(value => {
      if (!stopped) { callbacks.current.onPreview(value); setDisplayed({job,ref:previewRef}); setGuideReady(guideKey); }
    }).catch(e => {
      if (!stopped) {
        callbacks.current.onPreview(null);
        (guideKey ? setGuideError : setError)(describeAnnotationError(e));
      }
    });
    return () => { stopped = true; };
  }, [id, api, job, previewRef, split,axis,position,refreshing,drawing]);
  useEffect(() => { setLabelId(candidate?.recommendation.label_id ?? ''); }, [candidate?.candidate_ref,candidate?.recommendation.label_id,job?.reference_issue]);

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
  const generate = () => {
    if (locked || !view) return;
    void perform(async () => {
      const current = await drafts.get(id);
      const result = await api.start(id, { revision: current.revision, view, model_id: modelId || null,
        class_mapping: modelId ? mapping : {}, edge_trim_radius: radius, points_per_side: density, min_pixels: minimum });
      try { localStorage.setItem(`spectrum.annotation.auto.${projectId}`, JSON.stringify({ modelId, mapping, radius, density, minimum })); }
      catch { /* Preference persistence never blocks generation. */ }
      if (alive.current) { setSelected(''); setJob(await api.read(id, result.job_ref)); }
    });
  };
  const review = (action: ReviewAction, chosenLabel = labelId, target = candidate, choice:'manual'|'recommendation'|'folder'='manual') => {
    if (action==='split' && (!guideKey || guideReady!==guideKey)) return;
    if (locked || !target || !job?.job_ref || (action === 'accept' && !chosenLabel)) return;
    if (expected && action==='accept' && target.status==='pending' && chosenLabel===target.draft_label_id)
      choice='folder';
    void perform(async () => {
      const current = await drafts.get(id);
      await api.review(id, { ...(job.reference_id ? {reference_id:job.reference_id}:{}), job_ref: job.job_ref!, candidate_ref: target.candidate_ref,
        revision: job.current_revision ?? current.revision, action, ...(action === 'exclude' || action === 'reject' ? { reason } : {}),
        ...(action==='split'?{axis,position}:{}), ...(action==='accept'?{choice}:{}), ...(choice==='folder'?{folder_token:target.folder?.token}:{}), ...(action === 'accept' ? { label_id: chosenLabel } : {}) });
      if (!alive.current) return;
      const next = await api.read(id, job.job_ref!);
      setReason(''); setChosen(ids => ids.filter(ref => ref !== target.candidate_ref));
      const visible = next.candidates.filter(c=>unresolved(c) && matches(c)).slice(currentPage*8,currentPage*8+8);
      setJob(next); setSelected((visible.find(c=>c.status==='pending' && !c.draft_label_id) ?? visible.find(c=>c.status==='pending') ??
        visible.find(c=>c.candidate_ref!==selected))?.candidate_ref ?? '');
      if(action==='split'){clearSelection();setRisk('');setCategory('');}
      await callbacks.current.onApplied();
    });
  };
  useEffect(() => {
    if (compact || job?.needs_refresh) return;
    callbacks.current.onController?.({ accept: label => review('accept', label), reject: () => review('reject'),
      pick: point => { if (locked || !job?.job_ref) return; void perform(async () => {
        const result = await api.pick(id, job.job_ref!, point);
        if (alive.current && result.candidate_ref) {
          const index = pending.findIndex(c=>c.candidate_ref===result.candidate_ref);
          clearSelection();setRisk('');setCategory('');setPage(Math.floor(Math.max(index,0)/8));setSelected(result.candidate_ref);
        }
      }); } });
    return () => callbacks.current.onController?.(null);
  }, [job, selected, locked, id, api, risk,category,currentPage,overview,reason,compact]);
  const checked = !!job?.image_review && job.image_review.revision === job.current_revision;
  const saved = job?.saved_revision !== undefined && job.saved_revision === job.current_revision;
  useEffect(() => { callbacks.current.onState?.({ cube:id, jobRef:job?.job_ref ?? undefined, revision:job?.current_revision,
      focusRef:focus?.candidate_ref, focusDetail:zoom?.bounds.join(','), focusBounds:zoom?.bounds ?? focus?.focus_bounds, overview,
      directorySuggestion:refreshing?undefined:job?.directory_suggestion, canFinalize:canFinalize && !refreshing, prefilled:painted.length, pending:pending.length-skipped, accepted:accepted.length,
      selected: !!candidate, status: job?.status ?? 'empty', saved, checked: checked && job?.image_review?.status === 'checked',
      noTarget: checked && job?.image_review?.status === 'no_target' }); }, [job, candidate, focus, zoom, overview, checked, saved, refreshing, canFinalize, id]);
  const decide = (action: Decision, candidates = selectedRefs) => {
    if (!job?.job_ref || locked) return;
    if (action === 'discard' && !window.confirm('放弃本轮的核查和编辑？将恢复开始前的草稿，已保存文件保持不变。')) return;
    void perform(async () => {
      const current = await drafts.get(id);
      await api.decide(id, { ...(job.reference_id ? {reference_id:job.reference_id}:{}), job_ref: job.job_ref!, revision: job.current_revision ?? current.revision, action,
        ...(action === 'adopt' ? { candidates, ...(expected?.batch_id ? {folder_batch:expected.batch_id} : {}) } : {}) });
      setChosen([]); setSelected(''); setJob(await api.read(id)); await callbacks.current.onApplied();
    });
  };
  const rec = candidate?.recommendation;
  const activeLabel = labels.find(l=>l.id===rec?.label_id);
  if (reviewOnly && refreshing) return <div className="annotation-auto-review-status" aria-label="区域核查">
    {error && !working ? <><p role="alert">{error}</p>
      <button onClick={()=>{setError('');setRefreshAttempt(n=>n+1);}}>重新读取候选</button></>
      : <p role="status">正在同步候选与草稿…</p>}
  </div>;
  if (reviewOnly && job?.needs_refresh && !running) return <div className="annotation-auto-review-status">
    <p role="alert">{job.needs_refresh}</p>

    <button disabled={locked} onClick={()=>decide('discard')}>放弃本轮修改</button>
  </div>;
  if (drawing) return error ? <p role="alert">{error}</p> : null;
  if (reviewOnly) return <div className="annotation-auto-review-status" aria-label="区域核查">
    {error || job?.error ? <p role="alert">{error || job?.error?.detail}</p> :
      loading ? <p role="status">正在读取候选…</p> : running ? <p role="status">正在搜索物体，完成后可在画布上核对。</p> : null}
    {job?.error && <p className="annotation-hint">{job.status!=='ready' && '请先放弃失败任务，再'}在「调整标注」中补画。</p>}
    {job?.status === 'ready' && <>
      {job.directory_suggestion && <p style={{border:'1px dashed #ba8533',padding:8}}>虚线目录建议 · {job.directory_suggestion}（未核验，尚未采纳）</p>}
      {compact && focus && unresolved(focus) && !job.needs_refresh && !job.folder_issue && !job.reference_issue &&
        focus.material?.status==='conflict' && !material?.unresolved && <div className="annotation-warning">
          <strong>疑似错放</strong> · 目录预期 {expected?.name}，光谱更接近 {focus.material.detected_name}
          <div className="review-actions">
            {focus.material.detected_id && <button disabled={quickLocked} onClick={()=>review('accept',focus.material!.detected_id!,focus)}>采用 {focus.material.detected_name}</button>}
            {expected?.label_id && <button disabled={quickLocked} onClick={()=>review('accept',expected.label_id!,focus)}>保留 {expected.name}</button>}
            <button disabled={locked} onClick={onAdjust}>其他类别</button>
            <button disabled={quickLocked} onClick={()=>review('later','',focus)}>稍后处理</button>
          </div>
        </div>}
      {material?.mixed && <div className={material.unresolved?'annotation-warning':'annotation-hint'} role="status">
        <strong>{material.unresolved?'疑似多材质':'多材质提示已核查'} · {material.names?.join('、')}</strong>
        {!!material.unresolved && <p>待核查 {material.unresolved} 个候选。{material.codes?.includes('multiple_candidates')?'请逐区指定类别。':'可拆分、排除或重画。'}</p>}
        {!!material.unresolved && compact && <button disabled={locked} onClick={onAdjust}>定位其他材质并逐区核查</button>}
        {material.codes?.includes('small_secondary_region') && <p>请留意小部件。</p>}
        {material.removed && <p>修边去除区域发现其他材质迹象。</p>}
        {!!material.unresolved && <small>青绿为{material.names?.[0]}，紫红为其他材质，橙色为修边可能去除的异类。黄线为核查范围，白线为拟保留轮廓。</small>}
      </div>}
      {material?.incomplete && !!material.review_required && <p className="annotation-warning">多材质核查不完整，请检查整图，尤其是小物体和边缘。</p>}
      {!!stats?.background_removed && <p className="annotation-hint">已跳过 {stats.background_removed} 个疑似背景，不参与重叠判断和赋类。</p>}
      {job.single_object && !!painted.length && <p className="annotation-hint">
        {stats?.subject?.inner_dark ? '已提取亮环内暗区，排除外围光晕。' : stats?.subject?.enclosed ? '已从背景包围的区域提取主体。' : ''}
        已预填主体，请核查后保存。{stats?.skipped_masks ? `已忽略其他轮廓 ${stats.skipped_masks} 个。` : ''}
      </p>}
      {stats?.subject?.bright_edge && <p className="annotation-warning">局部强光遮住了部分边界，建议抽查。</p>}
      {painted[0]?.folder?.spectral_warning && <p className="annotation-warning">光谱提醒 · {painted[0].folder.spectral_warning}</p>}
      {expected && <>
        <p className="annotation-hint">{expected.material_version?'材质核对':purifying?'文件夹赋类＋光谱提纯':'文件夹＋光谱辅助'} · {expected.name?'预期 '+expected.name:'无唯一预期'} · 待核查 {remaining} 个</p>
        {!material?.automatic_blocked && !job.folder_issue && !job.reference_issue && compact && focus?.material && unresolved(focus) && focus.material.status!=='conflict' &&
          <p className={focus.material.status==='verified'?'annotation-hint':'annotation-warning'}>
            {focus.material.status==='unverified'?'未核验 · ':''}{focus.material.reason}</p>}
        {(job.folder_issue || job.reference_issue) && <p className="annotation-warning">光谱证据仅供回看，请重新准备或手动指定。已采纳的失效建议需撤销或人工改类。</p>}
        {job.folder_issue && <p className="annotation-warning">{job.folder_issue}</p>}
      </>}
      {(simple || (compact && painted.length+accepted.length>0) || !!job.region_legend?.length) && <section className="aw-assigned">
        <div className="aw-count"><strong>{expected ? `预填 ${painted.length} 个 · 已采纳 ${accepted.length} 个` : `本图已标注 ${painted.length+accepted.length} 个区域`}</strong>
          </div>
        <div className="aw-assigned-labels">{job.region_legend?.map(item=>
          <span key={item.name+item.color}><i style={{backgroundColor:item.color}}/>{item.name} × {item.count}</span>
        ) ?? labels.map(label=>{
          const count = painted.filter(c=>c.draft_label_id===label.id).length + accepted.filter(c=>c.reviewed_label_id===label.id).length;
          return count ? <span key={label.id}><i style={{backgroundColor:label.color_hex}}/>{label.name} × {count}</span> : null;
        })}</div>
        {compact && <small>{purifying?'点「调整标注」核对提纯轮廓和目录类别':expected ? '点「调整标注」核对逐区光谱和类别' : (painted.some(c=>c.folder?.token) ? '按文件夹标注' : painted.length ? '按推荐标注' : '类别已指定')+' · 如需修改，点「调整标注」'}</small>}
      </section>}
      {skipped>0 && <p className="annotation-hint">{skipped} 个区域超过光谱角上限，保存时留空。{compact && '可在「调整标注」中手动指定类别。'}</p>}
      {compact && !simple && remaining>0 && <p className="annotation-warning" role="status">
        还有 {remaining} 个区域需要核对，点「调整标注」处理。
      </p>}
      {!compact && !simple && <><div className="aw-count"><strong>{painted.length && !expected ? `已自动标注 ${painted.length} 个` : `已核查 ${job.candidates.length - pending.length} / ${job.candidates.length}`}</strong>
        {!overview && selectedRefs.length > 0
          ? <button disabled={locked} onClick={()=>decide('adopt')}>采纳所选 {selectedRefs.length} 项到草稿</button>
          : !overview && shown.length>1 && suggested.length===shown.length && !job.reference_issue
            ? <button disabled={locked} onClick={()=>decide('adopt',suggested.map(c=>c.candidate_ref))}>
              采纳本页 {shown.length} 项到草稿</button>
            : !!pending.length && <span>{expected ? `可预填 ${painted.length} 个` : `剩余 ${remaining} 个`}</span>}
      </div>
      {!!job.candidates.length && <progress aria-label="区域核查进度" max={job.candidates.length} value={job.candidates.length-(expected?pending.length:remaining)}/>}</>}
      {job.reference_issue && <p className="annotation-warning">{job.reference_issue}</p>}
      <SkippedReferences rows={job.reference_skipped}/>
      {purifying && compact && stats?.purification && <>
        <details><summary>查看轮廓提纯依据</summary>
          <p>提纯前后 {stats.purification.before} → {stats.purification.after} px · 去除 {stats.purification.removed} px</p>
        </details>
        {stats.purification.skipped.map(reason=><p key={reason} className="annotation-warning">已保留原轮廓 · {reason}</p>)}
      </>}
      {!purifying && !!candidate?.spectral_removed && <p className="annotation-hint">光谱修边已去除 {candidate.spectral_removed} 个疑似背景像素，请核对轮廓。</p>}
      {!expected && !job.reference_issue && !!rec?.reference?.nearest.length && !rec.standard &&
        <p className="annotation-hint">光谱最接近 {rec.reference.nearest[0].name}（{metric(rec.reference.nearest[0].angle)}°）
          {rec.reference.nearest[1] && <>，其次为 {rec.reference.nearest[1].name}（{metric(rec.reference.nearest[1].angle)}°）</>}。
          {candidate?.angle_skipped ? <>超过 {rec.reference.params.max_angle}°，不标注。</> :
            candidate?.draft_label_id ? <>已预填 {labelName(candidate.draft_label_id)}，可修改。</> : '请手动核对类别。'}</p>}
      {stats?.at_limit && <p className="annotation-warning">已达上限，可能漏检 · 仍有 {stats.unprocessed} 个原始掩膜未处理，数量不代表漏检物体数。</p>}
      {!compact && !!pending.length && <>
        <p className="annotation-hint">{overview ? '点击物体返回逐个核查。' : candidate?.draft_label_id ? '点下方标签改类，或选择非目标。' : material?.mixed ? '点物体定位，点标签确认当前区域。' : '黄色斜纹为当前物体，点标签确认并继续。'}</p>
        {!simple && <details className="aw-filters">
          <summary>筛选与批量采纳{(risk || category) && ' · 匹配 '+filtered.length+' / '+pending.length}</summary>
          <div className="review-actions">
            <select aria-label="按风险筛选" disabled={locked} value={risk} onChange={e=>{setRisk(e.target.value);clearSelection();}}>
              <option value="">全部风险</option>{Object.entries(riskNames).map(([k,v])=><option key={k} value={k}>{v} · {pending.filter(c=>reviewRisk(c)===k).length}</option>)}</select>
            <select aria-label="按类别筛选" disabled={locked} value={category} onChange={e=>{setCategory(e.target.value);clearSelection();}}>
              <option value="">全部类别</option><option value="none">无投票类别</option>{labels.map(l=><option key={l.id} value={l.id}>{l.name}</option>)}</select>
            <span>匹配 {filtered.length} / {pending.length}</span>
          </div>
          {!overview && !!suggested.length && <div className="review-actions">
            <button disabled={locked} onClick={()=>setChosen(selectedRefs.length===suggested.length?[]:suggested.map(c=>c.candidate_ref))}>
              {selectedRefs.length===suggested.length?'取消本页勾选':'勾选本页正常推荐'}</button>
            {!selectedRefs.length && <button disabled>采纳所选 0 项到草稿</button>}
          </div>}
        </details>}
        {!filtered.length && <button disabled={locked} onClick={()=>{clearSelection();setCategory('');setRisk('');}}>没有匹配区域，清除筛选</button>}
        <div className="review-actions">
          {lastPage>0 && <><button disabled={locked||!currentPage} onClick={()=>setPage(currentPage-1)}>前一页</button>
            {currentPage+1} / {lastPage+1}<button disabled={locked||currentPage===lastPage} onClick={()=>setPage(currentPage+1)}>后一页</button></>}
        </div>
        {!overview && !!shown.length && <div className="l2-thumbs" aria-label="待核查缩略图">
          {shown.map(c=>{
            const ref=c.candidate_ref, image=pictures?.key===galleryKey && pictures.images[ref];
            return <div key={ref} className="l2-thumb">
              <button disabled={locked} aria-pressed={ref===selected} onClick={()=>setSelected(ref)}>
                {image?<img alt="" src={'data:image/png;base64,'+image}/>:<span>{c.pixel_count} px</span>}
                <strong>#{job.candidates.indexOf(c)+1} · {c.angle_skipped?'留空':c.folder?.token?'目录 '+c.folder.name:c.recommendation.label_id?labelName(c.recommendation.label_id):'人工'}</strong>
                <small>{c.status==='trim'?'待修边':c.status==='later'?'稍后处理':riskLabel(c)}</small>
              </button>
              {suggested.includes(c) && <input aria-label={'勾选区域 '+(job.candidates.indexOf(c)+1)} type="checkbox" disabled={locked}
                checked={selectedRefs.includes(ref)} onChange={e=>setChosen(e.target.checked?[...selectedRefs,ref]:selectedRefs.filter(k=>k!==ref))}/>}
            </div>;
          })}
        </div>}
        {candidate && rec && <div className="l2-evidence">
          <div><strong>区域 {job.candidates.indexOf(candidate)+1} · {candidate.pixel_count} px · {riskLabel(candidate)}</strong>
            {spatial?.classes.some(r=>r.blocks.some(b=>b.mask==null)) && <p>部分证据仅提供外框位置参考，没有精确掩膜。</p>}
            {spatial?.codes.includes('mixed_within_region') && <p className="annotation-warning">
              区域内部可能包含 {spatial.classes.filter(r=>r.blocks.length).map(r=>r.name).join('、')}，已暂停自动提纯。</p>}
            {material?.mixed && spatial && !split && <div className="review-actions">
              {spatial.classes.map(r=>{
                const block=r.blocks.find(b=>b.source!=='original') ??
                  (r.label_id!==(spatial.display_primary??spatial.primary) ? r.blocks[0] : undefined);
                return block && <button key={r.label_id} disabled={locked}
                  onClick={()=>setDetail({key:curveKey,bounds:block.bounds})}>定位 {r.name}</button>;
              })}
              {zoom && <><button onClick={()=>setDetail(undefined)}>看完整区域</button>
                <small>定位只放大视图。选标签会确认整个候选，局部改类请先拆分。</small></>}
            </div>}
            {spatial?.classes.map(r=>r.blocks.some(b=>b.source!=='original') && <p key={r.label_id} className="annotation-warning">
              {r.blocks.some(b=>b.source==='geometry')?'几何去边':''}{r.blocks.some(b=>b.source==='spectral')?'光谱提纯':''}去除的部分更接近 {r.name}，已恢复核查范围，请检查是否为独立部件。</p>)}
            {purifying && candidate.purification && <>
              <p>轮廓提纯 · {candidate.purification.bands} 个有效波段</p>
              <p>SAM {candidate.purification.original} px · 去边后 {candidate.purification.before} px · 提纯{candidate.purification.restored?'拟保留':'后'} {candidate.purification.after} px</p>
              {candidate.purification.trim_skip_reason
                ? <p className="annotation-warning">已保留原轮廓 · {candidate.purification.trim_skip_reason}</p>
                : <p>光谱提纯{candidate.purification.restored?'已撤回，原拟去除':'去除'} {candidate.purification.removed} px（{ratio(candidate.purification.removed/candidate.purification.before)}）</p>}
              {candidate.folder?.reason && <p className="annotation-warning">{candidate.folder.reason}</p>}
            </>}
            {candidate.material && <p className={candidate.draft_label_id?'annotation-hint':'annotation-warning'}>
              {job.folder_issue || job.reference_issue || (candidate.material.review_required ? candidate.material.reason : candidate.folder?.reason || candidate.material.reason)}
            </p>}
            {expected && !candidate.material && !purifying && <FolderEvidence expected={expected.name} candidate={candidate}/>}
            {!expected && (rec.label_id || candidate.folder?.token || rec.reference || job.model || candidate.foreground==='suspect') &&
              <p>{candidate.angle_skipped?'留空':rec.label_id?'推荐 '+labelName(rec.label_id):candidate.folder?.token?'目录预填 '+candidate.folder.name:'待人工指定'} · {candidate.folder?.token && !rec.label_id
                ? '来自图片所在文件夹，请核对轮廓和类别' : rec.reason}</p>}
            <details onToggle={e=>setEvidenceOpen(e.currentTarget.open)}><summary>查看判断依据</summary>
              {spatial?.valid != null && <>
                <p>有效像素 {spatial.valid} · 未分类 {spatial.unknown} · 支持比例不代表正确率</p>
                {spatial.classes.map(r=><div key={r.label_id}>
                  <p>{r.name} · {r.pixels} px（{ratio(r.fraction)}）· 最大连通块 {r.largest} px</p>
                  {r.blocks.map((b,i)=><small key={i}>{b.source==='geometry'?'去边':b.source==='spectral'?'提纯':'原范围'} · {b.pixels} px · 光谱角 {metric(b.angle)}° · 类间差 {metric(b.gap)}° · 左上角 ({b.bounds[1]}, {b.bounds[0]}){b.mask==null?' · 仅显示外框':''}
                    {material?.mixed && !split && <button className="aw-link" disabled={locked} onClick={()=>setDetail({key:curveKey,bounds:b.bounds})}>定位</button>}<br/></small>)}
                </div>)}
              </>}
              {candidate.material && <p>核对范围 {candidate.material.checked_pixels} px · 最终轮廓 {candidate.pixel_count} px
                {rec.valid_fraction!=null && ' · 有效比例 '+ratio(rec.valid_fraction)}</p>}
              {!rec.label_id && !rec.reference && !job.model && !candidate.folder?.token && candidate.foreground!=='suspect' && <p>{rec.reason}</p>}
              {candidate.segmentation_evidence ? <p>{job.scheme?.name} · 原始波段 {candidate.segmentation_evidence.indices.join('、')}
                {' · '}{candidate.segmentation_evidence.automatic?'自动':'手动'}阈值 {Number(candidate.segmentation_evidence.threshold.toPrecision(6))}
                {' · '}保留 {(candidate.segmentation_evidence.retained*100).toFixed(1)}%</p>
                : stats?.subject?.inner_dark ? <p>轮廓来自旧版亮环内暗区预设。</p>
                : <p>轮廓 IoU 估计 {metric(candidate.predicted_iou)} · 稳定度 {metric(candidate.stability_score)} · 前景 {candidate.foreground==='suspect'?'疑似背景':candidate.foreground?'未见异常':'无依据'}</p>}
              {rec.reference && <div className="reference-ranking">
                <strong>{rec.standard?'外部标准库 · 光谱角匹配':'项目参考谱'} · {rec.reference.count} 条</strong>
                {rec.standard&&<p>{rec.standard.metadata.source} · {rec.standard.metadata.version} · {rec.standard.id.slice(0,10)} · {rec.standard.alignment}</p>}
                {rec.project&&<>
                  <p>项目参考谱 · {rec.project.reference.nearest.map(t=>t.name+' '+metric(t.angle)+'°').join(' / ')} · {rec.project.reason}</p>
                  <ReferencePixels match={rec.project.reference} valid={rec.valid_pixels}/>
                </>}
                {rec.reference.nearest.map((r,i)=><p key={r.label_id}>{i?'备选':'最近'} {r.name} · {metric(r.angle)}° · {rec.standard?'标准曲线':r.object_id||'实物未知'} · {r.image} / {r.region_id}</p>)}
                <ReferencePixels match={rec.reference} valid={rec.valid_pixels}/>
                <small>光谱角越小越相似，不代表正确率{rec.reference.gap!=null?' · 类间差 '+metric(rec.reference.gap)+'°':''}</small>
                {rec.reference.params.rule==='nearest_angle'
                  ? <p>{rec.reference.params.algorithm} · 区域中位谱最小角超过 {rec.reference.params.max_angle}° 留空。</p>
                  : <ReferenceLimits params={rec.reference.params} total={rec.reference.count}/>}
                {rec.archive && <p>归档模型 · {rec.archive.label_id?labelName(rec.archive.label_id):'未推荐'} · {rec.archive.reason} · 投票一致率 {ratio(rec.archive.agreement)}</p>}
              </div>}
              {!purifying && <p>有效像素 {rec.valid_pixels===undefined?'未评估':rec.valid_pixels+' / '+(candidate.material?.checked_pixels??candidate.pixel_count)+' · 有效率 '+ratio(rec.valid_fraction)}
                {rec.agreement!==undefined && <> · 投票一致率 {ratio(rec.agreement)}（不代表正确率）</>}</p>}
              {!!rec.ranking?.length && <p>{rec.ranking.slice(0,2).map((r,i)=>(i?'备选 ':'首位 ')+labelName(r.label_id)+' '+r.votes+' 票').join(' · ')}</p>}
              {!purifying && <p>{candidate.parent_ref?'人工拆分':rec.standard?'外部标准与本机区域中位谱':rec.reference?'项目参考谱 · 区域中位谱':rec.score_definition?(job.model?.name ?? '模型名称不可用'):'无可用推荐依据'}{!rec.reference&&<> · {rec.score_definition ?? '无类别响应'} · 无已验证的类别距离依据</>}</p>}
              {rec.outlier_fraction!==undefined && <p>偏离训练输入分布的光谱占比 {ratio(rec.outlier_fraction)}</p>}
              {rec.ranking?.map(r=><p key={r.class_id}>{labelName(r.label_id)} · {r.votes} 票 · 平均响应 {metric(r.score)}</p>)}
              <p>原始轮廓面积占比 {ratio(candidate.area_fraction)} · 图像边界覆盖 {ratio(candidate.border_fraction)}</p>
              <CurveChart curves={curves?.key===curveKey?curves.data:undefined}/>
            </details></div>
        </div>}
        {candidate && <div className="review-actions l2-decisions">
          {!expected && candidate.folder?.reason && <span className="annotation-warning">{candidate.folder.reason}</span>}
          {expected?.label_id && candidate.folder?.token && candidate.draft_label_id &&
            <button className="annotation-primary" disabled={locked} onClick={()=>review('accept',candidate.draft_label_id!,candidate,'folder')}>采纳目录类别 · {expected.name}</button>}
          {candidate.material && !candidate.draft_label_id && !job.folder_issue && !job.reference_issue && <>
            {candidate.material.detected_id && candidate.material.detected_id!==expected?.label_id &&
              <button disabled={locked} onClick={()=>review('accept',candidate.material!.detected_id!,candidate)}>采用 {candidate.material.detected_name}</button>}
            {expected?.label_id && <button disabled={locked} onClick={()=>review('accept',expected.label_id!,candidate)}>保留 {expected.name}</button>}
          </>}
          {!expected && activeLabel && !candidate.draft_label_id && <button className="annotation-primary" disabled={locked} onClick={()=>review('accept',activeLabel.id,candidate,'recommendation')}>
            接受推荐 · {activeLabel.name}</button>}
        </div>}
        {candidate && labelPanel}
        {candidate && <div className="review-actions">
          <button disabled={locked} onClick={() => review('non_target')}>非目标</button>
          <button disabled={locked} onClick={() => review('later')}>稍后处理</button>
        </div>}
        {candidate && <details onToggle={e=>{if(!e.currentTarget.open)setSplit(false);}}>
          <summary>拆分区域、修边或排除</summary>
          <div className="review-actions">
            <button disabled={locked} onClick={()=>review('reject')}>拒绝当前区域</button>
            <button disabled={locked} onClick={() => review('trim')}>待修边</button>
            <input aria-label="排除原因" value={reason} placeholder="排除原因" maxLength={300} onChange={e => setReason(e.target.value)}/>
            <button disabled={locked || !reason.trim()} onClick={() => review('exclude')}>排除</button>
            {candidate.status !== 'pending' && <small>{candidate.status === 'trim' ? '待修边，可直接补画后注明原因排除原候选' : '稍后处理'}</small>}
          </div>
          {candidate && candidate.pixel_count>0 && <div className="review-actions">
            <button disabled={locked} onClick={()=>setSplit(!split)}>{split?'取消拆分':'拆分区域'}</button>
            {split && <>
              <select aria-label="切线方向" value={axis} onChange={e=>setAxis(e.target.value as 'x'|'y')}><option value="x">左右拆分</option><option value="y">上下拆分</option></select>
              <input aria-label="切线位置" type="range" min="1" max="99" value={position} onChange={e=>setPosition(+e.target.value)}/>
              <span>{position}%</span><button disabled={locked || !guideKey || guideReady!==guideKey} onClick={()=>review('split')}>按切线拆分</button>
              {guideError && <small role="alert">{guideError}</small>}
            </>}
          </div>}
        </details>}
      </>}
      {!pending.length && !simple && <>
        <p className="aw-review-tip" role="status">{saved ? '本图已确认保存。' : checked ?
          job.image_review?.status === 'checked' ? '整图已核查，点击上方「保存标注」核对保存内容。' : '已核查无目标，不生成标注文件。' :
          job.candidates.length ? '本图候选已核对完成，请检查整图是否漏标。' : job.covered_count ? '现有标注已覆盖检出的目标，请检查整图。' :
          job.inner_dark && stats?.subject_missing ? '未找到可靠的亮环内暗区，已跳过外圈。请在「调整标注」中核查。' : '未检出目标，可重试或在「调整标注」中补画。'}</p>
        {!checked && !saved && <div className="review-actions">
          <button className="annotation-primary" disabled={locked} onClick={() => decide('checked')}>整图已核查</button>
          {!job.candidates.some(c => c.status === 'accepted') && <button disabled={locked} onClick={() => decide('no_target')}>核查无目标</button>}
        </div>}
      </>}
      {!compact && <>
      <div className="review-actions">
        {!!pending.length && <button disabled={locked} aria-pressed={overview} onClick={()=>{setOverview(!overview);setChosen([]);}}>{overview?'继续逐项':'整图回看'}</button>}

      </div>
      {job.candidates.some(c => c.status === 'accepted') && <details><summary>修改已采纳类别</summary>
        {job.candidates.map((c, i) => c.status === 'accepted' && <label key={c.candidate_ref}>区域 {i+1}
          <select onFocus={()=>{if (!pending.length) setSelected(c.candidate_ref);}} value={c.reviewed_label_id ?? ''} disabled={locked}
            onChange={e => review('accept', e.target.value, c)}>
            {labels.map(label => <option key={label.id} value={label.id}>{label.name}</option>)}
          </select>
          {!saved && c.reviewed_label_id && (c.choice==='folder' || c.choice==='batch' || c.choice==='directory_confirmed') &&
            <button disabled={locked} onClick={()=>review('accept',c.reviewed_label_id!,c)}>人工核实并保留此类</button>}
        </label>)}
      </details>}
      <details><summary>分割统计与推荐来源</summary>
        {job.reference_id && <p className={job.reference_issue?'annotation-warning':'annotation-hint'}>
          {job.standard?'外部标准库 '+job.standard.metadata.version:'项目参考谱'} · {job.reference_id.slice(0,8)} {job.reference_issue}</p>}
        {job.folder && <p className="annotation-hint">目录 {job.folder.directory} · {job.folder.name} · {job.folder.reason || (expected?.material_version?'仅预填已核验一致的有效区域':purifying?'光谱只确定轮廓，类别来自目录':expected?'仅预填通过光谱核验的区域':'已按目录为可靠前景标注类别')}</p>}
        {stats ? <details><summary>搜索 {stats.density} × {stats.density} · {stats.raw} 个原始掩膜 · {job.reused_contours?'复用轮廓':'分割统计'}</summary>
          <p>过小 {stats.small} · 超大 {stats.large} · 边条 {stats.strip} · 重复 {stats.duplicate} · 被覆盖 {stats.covered} · 部分重叠 {stats.overlap}</p>
        </details> : <p>旧任务缺少完整原始轮廓与统计，更新推荐前请重新生成。</p>}
        {job.cache_notice && <p>{job.cache_notice}</p>}
      </details>
      </>}
    </>}
    {(!compact || job?.status!=='ready') && !saved && job?.job_ref && !running && <button className="aw-link aw-discard" disabled={locked} onClick={() => decide('discard')}>放弃本轮修改</button>}
  </div>;

  return <section className="annotation-auto" aria-label="自动标注">
    <p>一键找出物体并去边，再核对类别。确认后的区域进入现有标注；已有标注不会被覆盖。</p>
    {!reviewOnly && <><div className="annotation-auto-controls">
      <label>类别推荐<select value={modelId} disabled={locked} onChange={e => {
        setModelId(e.target.value); setMapping(defaultClassMapping(models.find(m => m.id === e.target.value)));
      }}><option value="">自动选区，人工选类别</option>{models.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>
      <button className="annotation-primary" disabled={locked || !view || (!!model && model.classes.some(c => !mapping[c.id]))}
        onClick={generate}>{job?.status === 'ready' ? '重新生成候选' : '生成本图候选'}</button>
      {running && job?.job_ref && <button disabled={working || job.status === 'canceling'} onClick={() => {
        void perform(async () => { const value = await api.cancel(id, job.job_ref!); if (alive.current) setJob(value); });
      }}>{job.status === 'canceling' ? '正在取消…' : '取消生成'}</button>}
      <button disabled={working || loading} onClick={() => { void perform(async () => { setJob(await api.read(id)); }); }}>重新读取任务</button>
    </div>
      {!loading && !models.length && <p className="annotation-hint">当前项目没有可复用的归档分类模型。仍可自动生成选区，再人工赋类。</p>}
      {model && <details open={model.classes.some(c => !mapping[c.id])}><summary>核对模型类别对应关系</summary>
        {model.classes.map(c => <label key={c.id}>{c.name}<select value={mapping[c.id] ?? ''} disabled={locked}
          onChange={e => setMapping(previous => ({ ...previous, [c.id]: e.target.value }))}>
          <option value="">请选择项目标签</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
        </select></label>)}<p className="annotation-hint">推荐分数未经正确率校准，本阶段均需人工确认。</p></details>}
      <details><summary>生成设置</summary><div className="annotation-auto-controls">
        <label>去边宽度<select disabled={locked} value={radius} onChange={e => setRadius(Number(e.target.value))}>
          {[0, 1, 2, 3, 5, 10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
        <label>搜索密度<select disabled={locked} value={density} onChange={e => setDensity(Number(e.target.value) as 8 | 16)}>
          <option value={8}>快速 · 8×8</option><option value={16}>细致 · 16×16</option></select></label>
        <label>最小有效区域<select disabled={locked} value={minimum} onChange={e => setMinimum(Number(e.target.value))}>
          {[4, 16, 64, 256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
      </div></details></>}
    {blocked && <p role="status">请先确认或清除手工选区，再生成或核对候选。</p>}
    {running && !reviewOnly && <p role="status">{job?.phase} · {job?.completed ?? 0} / {job?.total ?? 0} 个搜索点。CPU 生成可能需要一段时间。</p>}
    {job?.error && <p role="alert">{job.error.code}：{job.error.detail}</p>}
    {job?.status === 'interrupted' && <p role="status">上次生成被中断，已有标注保留，请重新生成。</p>}
    {job?.status === 'canceled' && <p role="status">生成已取消，已有标注保留。</p>}
    {error && <p className="annotation-error" role="alert">{error}</p>}
    {job?.error && <p className="annotation-hint">{job.status!=='ready' && '请先放弃失败任务，再'}使用手绘或超像素继续标注。</p>}
    {job?.status === 'ready' && <>
      {job.reference_id && <p className={job.reference_issue?'annotation-warning':'annotation-hint'}>
        {job.standard?'外部标准库 '+job.standard.metadata.version:'项目参考谱'} · {job.reference_id.slice(0,8)} {job.reference_issue}</p>}
      <SkippedReferences rows={job.reference_skipped}/>
      {job.folder && <p className="annotation-hint">目录 {job.folder.directory} · {job.folder.name} · {job.folder.reason || '仅预填有效前景，仍需人工核查'}</p>}
      {stats?.at_limit && <p className="annotation-warning">已达上限，可能漏检 · 仍有 {stats.unprocessed} 个原始掩膜未处理，数量不代表漏检物体数。</p>}
      {stats ? <details><summary>搜索 {stats.density} × {stats.density} · {stats.raw} 个原始掩膜 · {job.reused_contours?'复用轮廓':'分割统计'}</summary>
        <p>过小 {stats.small} · 超大 {stats.large} · 边条 {stats.strip} · 重复 {stats.duplicate} · 被覆盖 {stats.covered} · 部分重叠 {stats.overlap}</p>
      </details> : <p>旧任务缺少完整原始轮廓与统计，更新推荐前请重新生成。</p>}
      {job.cache_notice && <p>{job.cache_notice}</p>}
      <p className="annotation-hint">本轮类别推荐：{expected?'文件夹＋光谱辅助':job.model?.name ?? '人工选类别'}。更换模型或设置后，重新生成才会更新候选。</p>
      <p role="status">待核对 {pending.length} 个 · 已确认 {job.candidates.filter(c => c.status === 'accepted').length} 个 · 已拒绝 {job.candidates.filter(c => c.status === 'rejected').length} 个</p>
      {!job.candidates.length && <p>未找到可用区域。可增加搜索密度、减小去边宽度或手动选取物体。</p>}
      <div className="annotation-auto-candidates" aria-label="自动生成的待核对区域">
        <button disabled={locked} aria-pressed={!selected} onClick={() => setSelected('')}>查看全部</button>
        {pending.map((c, index) => <button key={c.candidate_ref} disabled={locked} aria-pressed={selected === c.candidate_ref}
          onClick={() => setSelected(c.candidate_ref)}>区域 {index + 1} · {labels.find(l => l.id === c.recommendation.label_id)?.name ?? '待定'} · {c.pixel_count} px</button>)}
      </div>
      {candidate && <div className="annotation-auto-review">
        {expected ? <FolderEvidence expected={expected.name} candidate={candidate}/> :
          <p>{candidate.recommendation.reason}{candidate.recommendation.agreement !== undefined && ` · 区域内类别一致率 ${(candidate.recommendation.agreement*100).toFixed(1)}%（并非正确率）`}</p>}
        {candidate.recommendation.valid_pixels !== undefined && <p className="annotation-hint">有效像素 {candidate.recommendation.valid_pixels} / {candidate.pixel_count} · 有效率 {ratio(candidate.recommendation.valid_fraction)}</p>}
        {rec?.reference && <ReferencePixels match={rec.reference} valid={rec.valid_pixels}/>}
        <label>核对类别<select value={labelId} disabled={locked} onChange={e => setLabelId(e.target.value)}>
          <option value="">请选择类别</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
        </select></label>
        <button className="annotation-primary" disabled={locked || !labelId} onClick={() => review('accept',labelId,candidate,labelId===rec?.label_id?'recommendation':'manual')}>确认并下一个</button>
        <button disabled={locked} onClick={() => review('reject')}>拒绝此区域</button>
        <p className="annotation-hint">黄色斜纹为当前待标区域，黑黄轮廓标出物体边缘；淡青色为其他待核对区域。角标仅用于定位。需要重画时可拒绝候选，再补画或修边。核对完后请确认保存。</p>
      </div>}
    </>}
  </section>;
}


const metric = (n?:number|null) => n==null?'—':n.toFixed(3);
const ratio = (n?:number) => n===undefined?'—':(n*100).toFixed(1)+'%';

function FolderEvidence({expected,candidate}:{expected:string;candidate:AutoCandidate}) {
  const rec=candidate.recommendation, match=rec.reference, nearest=match?.nearest[0];
  const percentage=(n?:number)=>n==null?'不可用':ratio(n);
  return <>
    <p>目录预期 <strong>{expected}</strong> · 最近光谱 <strong>{nearest?.name ?? '不可用'}</strong></p>
    <p>光谱角 {nearest?metric(nearest.angle)+'°':'不可用'} · 类间差 {match?.gap==null?'不可用':metric(match.gap)+'°'}</p>
    <p>有效比例 {percentage(rec.valid_fraction)}{rec.valid_pixels!=null && `（${rec.valid_pixels}/${candidate.pixel_count}）`}
      · 支持率 {percentage(match?.support_fraction)} · 离散度 {match?.spread==null?'不可用':match.spread.toFixed(4)}</p>
    <p className={candidate.draft_label_id?'annotation-hint':'annotation-warning'}>
      {candidate.folder?.single_object && candidate.draft_label_id
        ? '已核对主体光谱，请人工确认。' : rec.reason}</p>
  </>;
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
