import { annotations } from './api.ts';
import type { AutoStart } from './auto-api.ts';
import SchemePicker from './SchemePicker.tsx';
import PreparationResults from './PreparationResults.tsx';
import { schemes, withSource, purificationPlan, type PurificationSource, type Trial, type TargetBrush, type Scheme, type SchemeSource } from './scheme-api.ts';
import { FolderOptions, SampleOptions, freezeSamples, oversizedImage, useCatalog, useFolderPlan, useSamples, type Source } from './QuickAnnotation.tsx';
import EvaluationDialog from './EvaluationDialog.tsx';
import ReferenceDialog from './ReferenceDialog.tsx';
import { SkippedReferences } from './ReferenceQuality.tsx';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { DatasetReference } from '../datasets/types.ts';
import { preparation, preparationRunning, type PreparationJob } from './preparation-api.ts';
import type { AnnotationLevel } from './annotationLevels.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';

type SearchDensity = AutoStart['points_per_side'];
const searchDensities: Record<SearchDensity, string> = {
  8: '自动 · 未检出时细搜',
  16: '细致搜索 · 16×16',
  24: '精细 · 24×24',
  48: '高密度 · 48×48',
  64: '超高密度 · 64×64',
};

type Props = { id: string; records: (DatasetReference & {shape?:[number,number,number]})[]; projectId?: string; level: AnnotationLevel; compact?: boolean;
  imageLabel?:string|null;
  targetBrush?:TargetBrush; drawTarget?():void;
  version?: string; onStarting?(value:boolean):void; onFolderLabels?():Promise<void>; onReferencesChanged?():void; overview?: boolean; autoBands?: boolean;
  view: SamView | null; labels: Label[]; disabled: boolean; blocked: boolean;
  onJob(job: PreparationJob, started?: boolean): void; following?: boolean; previewCube?: string; onFollow?(): void; onNavigate(id: string, method: 'sam' | 'superpixels'): void };
export default function BatchPreparation({ id, imageLabel, targetBrush, drawTarget, version, onStarting, onFolderLabels, onReferencesChanged, records, projectId, level, compact, view, labels, disabled, blocked, onJob, onNavigate, onFollow, following, previewCube, overview, autoBands=overview }: Props) {
  const [job, setJob] = useState<PreparationJob | null>(null), [chosenScope, setScope] = useState('');
  const [custom,setCustom] = useState(new Set([id]));
  const [attached,setAttached]=useState(false);
  const [singleObject,setSingleObject]=useState(false);
  const [manual,setManual]=useState<{scope:string; label:string}>();
  const [purificationSource,setPurificationSource]=useState<PurificationSource>('interior');
  const [trial,setTrial]=useState<{key:string; row:Trial['results'][number]}>();
  const [choice,setChoice]=useState<{project:string;plan:Scheme}>();
  const [editingScheme,setEditingScheme]=useState(false);
  const [loading, setLoading] = useState(true), [working, setWorking] = useState(false), [error, setError] = useState('');
  const [progressError, setProgressError] = useState('');
  const [evaluating,setEvaluating] = useState(false);
  const [referencesOpen, setReferencesOpen] = useState(false);
  const [showResults, setShowResults] = useState(false);
  const [expanded,setExpanded]=useState(false);
  const [chosenSource, setSource] = useState<Source>();
  const configured = useRef(false);
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<SearchDensity>(8), [minimum, setMinimum] = useState(16);
  const callbacks = useRef({ onJob, onNavigate }); callbacks.current = { onJob, onNavigate };
  const operation = useRef(false), mounted = useRef(true);
  const receiptVersion = useRef(0);
  const running = preparationRunning(job);
  const method = level === 'L2' ? 'sam' : 'superpixels';
  const auto = level === 'L2';
  const labelKey = labels.map(label => label.id).join(',');
  const hasReceipt=!!job?.job_ref;
  const resultsVisible=hasReceipt && (running || following || showResults || level==='L0');
  const settingsVisible=!loading && !running && !following && !resultsVisible && (!compact || expanded);
  const {catalog,refresh} = useCatalog(id,records,auto && !!projectId && settingsVisible,
    JSON.stringify([projectId,labels.map(l=>[l.id,l.code,l.name,l.color_hex,l.is_background]),version,job?.job_ref,job?.status]));
  const samples = useSamples(catalog,auto && chosenSource==='folder_spectral');
  const source = chosenSource ?? (catalog?.expectedOnly || catalog?.folder ? 'folder' : 'direct');
  const combined = auto && source === 'folder_spectral';
  const folderMode = auto && (source === 'folder' || combined);
  const mapped = folderMode && !!catalog?.expectedOnly;
  const fromSamples = combined && purificationSource==='samples';
  const fromBrush = combined && purificationSource==='brush';
  const assignment:SchemeSource = combined || mapped ? 'folder_spectral' : folderMode ? 'folder' : 'manual';
  const plan = combined ? purificationPlan(purificationSource,targetBrush) : auto && choice && choice.project===projectId
    ? withSource(choice.plan,assignment) : undefined;
  const eligible = (key:string) => {
    const item=catalog?.expectations?.[key];
    return catalog?.states[key]!=='source_unavailable' && item?.status!=='skip' && item?.status!=='stale';
  };
  // A canceled search with no candidates or review decisions can run again
  // without a frozen sample round.
  const allowRetry = !mapped && !fromSamples && (folderMode || !!plan);
  const remaining = records.filter(r=>{
    if(!eligible(r.id))return false;
    const state=catalog?.states[r.id];
    return state==='new' || state==='pending' || (allowRetry && state==='retry');
  });
  const defaultScope = records.length>0 && catalog && !catalog.error ? 'remaining' : 'current';
  const scope = fromBrush ? 'current' : auto ? chosenScope || defaultScope : chosenScope==='all' ? 'all' : 'current';
  const selected = scope==='current' ? records.filter(r=>r.id===id) : scope==='remaining' ? remaining
    : scope==='custom' ? records.filter(r=>custom.has(r.id)) : records;
  const oversized = auto ? selected.filter(oversizedImage) : [];
  const skipped = new Set(oversized.map(r=>r.id));
  const mappedRows = selected.filter(r=>eligible(r.id) && !skipped.has(r.id));
  const boundByMapping=mapped || combined;
  const referenceImages = new Set(samples.selected.map(row=>row.cube_id));
  const targetsOnly = (auto ? mappedRows : selected).filter(r=>{
    if(skipped.has(r.id) || (fromSamples && referenceImages.has(r.id)))return false;
    if(!auto)return true;
    const state=catalog?.states[r.id];
    return state==='new' || state==='pending' || (state==='retry' && allowRetry);
  });
  const includedRows = targetsOnly.filter(r => !folderMode || (mapped ? !!catalog?.expectations?.[r.id]?.label_id : !!catalog?.directories?.[r.id]));
  const included = includedRows.map(r => r.id);
  const incompatible = auto && (!plan || combined) && !autoBands && view && includedRows.find(r => {
    const shape = 'dataset' in r ? r.dataset.shape : r.shape;
    return shape && Math.max(...view.bands)>=shape[2];
  });
  // A class chosen on the canvas applies only to that image. A batch needs
  // an explicit choice bound to the selected set of images.
  const manualScope = JSON.stringify([projectId, id, included]);
  const targetLabel = manual?.scope===manualScope ? manual.label
    : included.length===1 && included[0]===id ? imageLabel ?? '' : '';
  const overLimit = included.length > 1000;
  const processing=new Set(included);
  const skipCounts=new Map<string,number>();
  for(const row of scope==='remaining'?records:selected){
    if(processing.has(row.id))continue;
    const state=catalog?.states[row.id], status=catalog?.expectations?.[row.id]?.status;
    const reason=state==='source_unavailable'?'源文件不可用':status==='skip'?'人工排除或映射跳过':status==='stale'?'来源失效':
      catalog?.rescans?.[row.id]?.cache_missing?'需单图重新分割':
      referenceImages.has(row.id) && (fromSamples)?'已作为参考':
      state==='saved'?'已保存':state==='review'||state==='draft'||state==='protected'?'受保护核查进度':
      oversizedImage(row)||state==='unavailable'?'无法处理':state==='busy'?'正在处理':
      state==='retry' && (!allowRetry)?'上次未生成轮廓，需单独重试':
      folderMode && !mapped && !catalog?.directories?.[row.id] ? catalog?.folderSkipped?.[row.id] ?? '目录未匹配' : '其他跳过';
    skipCounts.set(reason,(skipCounts.get(reason)??0)+1);
  }
  const recordIds = new Set(records.map(row => row.id));
  // A legacy retry may also revalidate successes. Never send it from a narrower scope.
  const retryOutsideScope = job?.items.some(row => !recordIds.has(row.cube_id));
  const context = JSON.stringify([projectId,id,[...recordIds]]);
  const activeContext = useRef(context);
  useLayoutEffect(()=>{ activeContext.current=context; },[context]);
  const loadingCatalog = auto && !!projectId && !catalog && settingsVisible;
  const locked = disabled || blocked || loading || working || running || loadingCatalog;
  const folder = useFolderPlan(catalog,included,folderMode && !mapped && settingsVisible,boundByMapping);
  const activePreview = useRef<string | undefined>(undefined);
  useLayoutEffect(()=>{
    activePreview.current=folder.plan?.preview_token;
    return ()=>{activePreview.current=undefined;};
  },[id,projectId,folder.plan]);
  const combinedIssue = !boundByMapping || !catalog || running ? '' :
    fromBrush && !targetBrush ? '请在当前图的波段选区中绘制目标笔画。' :
    fromSamples && !samples.selected.length ? '请选择已确认保存的人工前景区域，或改用自动内部取样。' :
    fromSamples && (samples.selected.length>256 || samples.selected.some(r=>!r.object_id.trim())) ? '请在「核对样本与实物编号」中补全编号或取消勾选，最多 256 条。' :
    !targetsOnly.length ? '当前选择没有可处理的目标图，请查看处理范围中的跳过原因。' :
    !included.length ? '未找到有效图片类别，请核对范围。' : '';
  const representative = included.includes(id)?id:included[0];
  const trialKey = JSON.stringify([projectId,representative,version,plan,singleObject,radius,minimum,
    fromSamples && samples.selected.map(r=>[r.key,r.revision,r.object_id]),samples.crossAcquisition]);
  const preview = trial?.key===trialKey ? trial.row : undefined;
  useEffect(()=>{
    if(!targetBrush || targetBrush.cube_id!==id)return;
    configured.current=true;setSource('folder_spectral');
    setChoice(undefined);setPurificationSource('brush');setExpanded(true);setShowResults(false);setEditingScheme(false);
  },[id,targetBrush]);
  const receive = (value: PreparationJob, started = false) => {
    if (started || preparationRunning(value)) {
      setShowResults(true);
      setExpanded(true);
    }
    receiptVersion.current++;
    setProgressError(''); setJob(value); callbacks.current.onJob(value, started);
  };
  useEffect(() => {
    let stopped = false; mounted.current = true;
    const version = receiptVersion.current;
    void Promise.allSettled([preparation.read(id)]).then(([receipt]) => {
      if (stopped) return;
      if (version === receiptVersion.current) {
        if (receipt.status === 'fulfilled') receive(receipt.value);
        else setProgressError(describeAnnotationError(receipt.reason));
      }
      try {
        if (configured.current) return;
        const saved = JSON.parse(localStorage.getItem(`spectrum.annotation.auto.${projectId}`) ?? 'null');
        if ([0,1,2,3,5,10].includes(saved?.radius)) setRadius(saved.radius);
        if (saved?.density === 32) setDensity(24);
        else if (typeof saved?.density === 'number' && Object.hasOwn(searchDensities, saved.density)) setDensity(saved.density);
        if ([4,16,64,256].includes(saved?.minimum)) setMinimum(saved.minimum);
        if (projectId && saved) configured.current = true;
      } catch { /* Optional local preferences. */ }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
      .finally(() => { if (!stopped) setLoading(false); });
    return () => { stopped = true; mounted.current = false; };
  }, [id, projectId, labelKey]);
  useEffect(() => {
    if (!running) return;
    let stopped = false, timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      // A start, stop or retry may return before an older progress read.
      const version = receiptVersion.current;
      try {
        const value = await preparation.read(id);
        if (!stopped && version === receiptVersion.current) receive(value);
      } catch (e) {
        if (!stopped && version === receiptVersion.current) setProgressError(describeAnnotationError(e));
      }
      if (!stopped) timer = setTimeout(poll, 350);
    };
    timer = setTimeout(poll, 350);
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, running]);

  const perform = async (action: () => Promise<PreparationJob | undefined>, started = false) => {
    const currentScope = () => mounted.current && activeContext.current===context;
    if (operation.current || !currentScope()) return;
    operation.current = true; setWorking(true); setError(''); if(started)onStarting?.(true);
    try { const value = await action(); if (currentScope() && value) receive(value, started); }
    catch (e) {
      if (currentScope()) {
        setError(describeAnnotationError(e));
        if(started)refresh();
        try { const current = await preparation.read(id); if (currentScope()) receive(current); } catch { /* Original error remains. */ }
      }
    } finally { operation.current = false; if (mounted.current) { setWorking(false); if(started)onStarting?.(false); } }
  };
  const tryPurification = () => {
    if (!representative || !plan || !projectId || !combined || combinedIssue || locked) return;
    setTrial(undefined);
    void perform(async()=>{
      const reference_id = fromSamples ? await freezeSamples(id,samples,[representative],'purify') : undefined;
      if(fromSamples && samples.fresh.length) refresh();
      const result = await schemes.compare(id,{project_id:projectId,cube_ids:[representative],
        class_source:assignment,single_object:singleObject,edge_trim_radius:radius,min_pixels:minimum,
        reference_id,references_available:!!reference_id},[plan]);
      const row = result.results[0];
      if(row?.issue || !row?.png_base64)throw new Error(row?.issue || '未获得试运行轮廓');
      if(mounted.current)setTrial({key:trialKey,row});
      return undefined;
    });
  };
  // Only a confirmed current-image search may bypass batch eligibility.
  const current = records.find(r=>r.id===id);
  const rescan = eligible(id) && current && !oversizedImage(current) ? catalog?.rescans?.[id] : undefined;
  const rescanLabel = labels.find(l=>!l.is_background && l.id===(rescan?.label_id || targetLabel || imageLabel));
  const redoSaved = rescan?.saved && scope==='current';
  const restoreIndex = rescan?.index_scheme;
  const canRescan = (!rescan?.saved || redoSaved) && auto && !locked && !!view && (!plan || !!restoreIndex) && !editingScheme && !!rescanLabel &&
    (!!rescan || (!folderMode && included.includes(id) && !incompatible));
  const rememberSettings = () => {
    if (method === 'sam' && !mapped) {
      try { localStorage.setItem(`spectrum.annotation.auto.${projectId}`, JSON.stringify({ radius, density, minimum })); }
      catch { /* Optional preferences. */ }
    }
  };
  const rescanCurrent = () => {
    if (!canRescan || !view || !rescanLabel) return;
    if (restoreIndex) {
      if (!window.confirm('仅对「'+current?.display_name+'」按原方案「'+restoreIndex.name+'」重新计算？成功后替换本图未核查轮廓。')) return;
    } else if (redoSaved) {
      if (!window.confirm(`重新自动标注「${current?.display_name || id}」？沿用类别「${rescanLabel.name}」，搜索密度${searchDensities[density]}。\n将重新搜索整幅图片。保存前可放弃本轮恢复原标注，确认保存后将覆盖本图原标注。`)) return;
    } else if (!window.confirm(`仅重新分割「${current?.display_name || id}」？类别「${rescanLabel.name}」，搜索密度${searchDensities[density]}。\n重新运行 SAM，成功后替换本图待核查轮廓。已有草稿和其他图片保持不变。`)) return;
    rememberSettings();
    void perform(()=>preparation.start(id, {
      request_id:crypto.randomUUID(), cube_ids:[id], method:'sam',
      ...(autoBands ? {auto_bands:true} : {}),
      ...(restoreIndex ? {scheme:restoreIndex} : {}),
      ...(rescan ? {resegment_from:rescan.token} : {}),
      ...(rescan?.folder_batch ? {folder_batch:rescan.folder_batch, single_object:folderMode && singleObject} : {}),
      sam:{revision:0, view, resegment:true, points_per_side:density, edge_trim_radius:radius, min_pixels:minimum,
        ...(!rescan?.folder_batch ? {image_label_id:rescanLabel.id} : {})},
    }), true);
  };
  const start = () => {
    rememberSettings();
    void perform(async () => {
      let reference_id:string|undefined;
      let folder_batch:string|undefined;
      if(plan && projectId){
        const result=await schemes.check(id,{project_id:projectId,cube_ids:included,
          class_source:assignment,references_available:!!reference_id || !!samples.selected.length,
          single_object:folderMode && singleObject,edge_trim_radius:radius,min_pixels:minimum},[plan]);
        const check=result.checks[0];
        if(!check?.compatible)throw new Error('当前范围不适用此方案。'+(check?.issues[0]?.reason??'请重新核对。'));
        if(!mounted.current)return;
      }
      if(fromSamples) {
        reference_id = await freezeSamples(id,samples,included,'purify',undefined,false);
        if(fromSamples && !reference_id)throw new Error('缺少合格的人工前景参考，请改用内部取样。');
      }
      if(folderMode && !mapped) {
        // Scheme checks and reference freezing may outlive the original card.
        if(!mounted.current || !folder.plan || !folder.request || folder.error ||
           activePreview.current!==folder.plan.preview_token || folder.request.project_id!==projectId ||
           JSON.stringify(folder.request.cube_ids)!==JSON.stringify(included))
          throw new Error('目录或图片范围已变化，请重新预览并确认。');
        if (boundByMapping && folder.request.mode!=='folder_spectral') throw new Error('请重新核对目录关联。');
        const receipt = await annotations.importTreeApply({...folder.request,preview_token:folder.plan.preview_token});
        folder_batch = receipt.batch_id;
        setAttached(true);
        if (!folder_batch || receipt.authorized!==included.length) throw new Error('目录关联范围不一致，请重新核对。');
        await onFolderLabels?.();
      }
      const result = await preparation.start(id, { request_id: crypto.randomUUID(),
        ...((folder_batch || mapped) && singleObject ? {single_object:true} : {}),
        ...(plan ? {scheme:boundByMapping ? withSource(plan,'folder_spectral') : plan} : {}),
        ...(boundByMapping ? {mode:mapped?'expected' as const:'folder_spectral' as const} : {}),
        ...(auto && autoBands && (!plan || combined) ? {auto_bands:true} : {}),
        cube_ids: included, method, ...(folder_batch ? {folder_batch} : {}),
        ...(method === 'sam' && view ? { sam: { ...(reference_id ? {reference_id} : {}),
          revision: 0, view, ...(!folderMode ? {image_label_id:targetLabel}:{}),
          edge_trim_radius: radius, points_per_side: density, min_pixels: minimum } } : {}) });
      setAttached(false);
      return result;
    }, true);
  };
  const resultAlerts=job?.items.filter(r=>r.status!=='ready' || r.statistics?.subject?.bright_edge || r.statistics?.purification?.skipped.length).length??0;
  const canStart = level !== 'L0' && !locked && !incompatible && !(auto && editingScheme) && !overLimit && !!included.length && !combinedIssue &&
    (!auto || (!!view && (folderMode ? mapped || (!!folder.plan && !folder.error) : labels.some(l=>l.id===targetLabel && !l.is_background))));
  const prepare = () => { if (canStart) start(); };
  const action = !auto ? '提前生成超像素' : (fromSamples && samples.fresh.length ? '授权并开始自动标注' : '开始自动标注') +
      (scope==='current' || !included.length || overLimit ? '' : ' '+included.length+' 张');
  const settings = level !== 'L0' && <div className="aw-setup">
    {loadingCatalog && <p role="status">正在识别图片和类别来源…</p>}
    {auto && catalog?.error && <p role="alert">无法识别剩余图片。{catalog.error}<button onClick={refresh}>重新识别</button></p>}
    <div className="ap-section">
    <label className="ap-field"><span>处理范围</span><select aria-label="处理范围" value={scope} disabled={locked || fromBrush} onChange={e => setScope(e.target.value)}>
      {auto && <option value="remaining" disabled={!!catalog?.error}>剩余未标注（{remaining.length} 张）</option>}
      <option value="current">仅当前图片{overview ? ' · ' + records.find(r=>r.id===id)?.display_name : ''}</option>
      {records.length > 1 && <option value="all">全部 {records.length} 张图片</option>}
      {auto && records.length>1 && <option value="custom">自定义选择（{records.filter(r=>custom.has(r.id)).length} 张）</option>}
    </select></label>
    {auto && catalog && !catalog.error && <small className="ap-caption">
      {redoSaved ? '本图已有保存的标注，可调整下方搜索密度后单独重新标注。' : <>
      本次处理 {included.length} 张{Array.from(skipCounts,([name,n])=>' · '+name+' '+n+' 张')}
      {!included.length && !rescan?.cache_missing && '。没有可处理的图片，请调整范围或查看最近结果。'}
      </>}
    </small>}
    {scope==='custom' && <div className="aq-list ap-file-list">{records.map(r=><label key={r.id}>
      <input type="checkbox" checked={custom.has(r.id)} disabled={locked} onChange={e=>{
        const next=new Set(custom);
        if(e.target.checked)next.add(r.id);else next.delete(r.id);
        setCustom(next);
      }}/>{r.display_name || ('dataset' in r?r.dataset.name:r.id)}</label>)}</div>}
    </div>
    {auto && <>
      <div className="ap-section">
      <label className="ap-field"><span>图片类别来源</span><select aria-label="类别来源" disabled={locked} value={folderMode?'folder':'direct'}
        onChange={e=>{setEditingScheme(false);setSource(e.target.value==='folder'?'folder':'direct');}}>
        <option value="folder">{catalog?.expectedOnly?'已确认的预期映射':'按文件夹名称'}</option>
        <option value="direct">手动指定整批类别</option>
      </select></label>
      {!folderMode && <label className="ap-field">统一类别<select aria-label="统一类别" disabled={locked} value={targetLabel}
        onChange={e=>setManual({scope:manualScope,label:e.target.value})}><option value="">请选择类别</option>
        {labels.filter(l=>!l.is_background).map(l=><option key={l.id} value={l.id}>{l.name}</option>)}
      </select></label>}
      {mapped && <small>仅处理已确认唯一类别的图片。没有匹配的图片将跳过。</small>}
      {!mapped && selected.some(r=>catalog?.folderSkipped?.[r.id]) &&
        <p className="annotation-warning">按文件夹赋类时会跳过混合目录和背景目录。需要标注的图片请单独选中，核对后手动指定整图类别。</p>}
      <p className="annotation-hint">每张图可以有多个物体，全部目标区域继承该图类别。请核对范围再开始。</p>
      {folderMode && !mapped && !loadingCatalog && !!included.length && <FolderOptions folder={folder} labels={labels} locked={locked}/>}
      {folderMode && !mapped && !loadingCatalog && !included.length && !!targetsOnly.length && <p className="annotation-warning">未找到可用的目录类别。数字目录需与项目标签同名，请在「管理项目标签」中核对名称和目录层级。</p>}
      {combinedIssue && <p className="annotation-warning">{combinedIssue}</p>}
      <details open={scope==='custom' && custom.size===1 && !!plan || undefined}><summary>轮廓方案与光谱提纯</summary>
      <button className="aw-link" disabled={locked} onClick={()=>setReferencesOpen(true)}>管理参考样本与授权</button>
      {projectId && <SchemePicker key={projectId} id={id} project={projectId} ids={included} records={records}
        active={combined?undefined:plan} previous={job?.scheme} locked={locked} source={assignment}
        purifying={combined}
        single={folderMode && singleObject} refs={!!samples.selected.length} radius={radius} minimum={minimum}
        open={editingScheme} setOpen={setEditingScheme}
        purify={()=>{
          setChoice(undefined);setSource('folder_spectral');setPurificationSource('interior');
        }}
        apply={value=>{
          if(combined)setSource('folder');
          if(folderMode && value?.recommended_single!=null)setSingleObject(value.recommended_single);
          setChoice(value?{project:projectId,plan:value}:undefined);
        }}/>}
      {combined && <>
        <label className="ap-field"><span>光谱参考</span><select value={purificationSource} disabled={locked}
          onChange={e=>setPurificationSource(e.target.value as PurificationSource)}>
          <option value="interior">自动内部取样</option>
          <option value="samples">已保存的人工前景</option>
          {drawTarget && <option value="brush">目标笔画 · 仅本图</option>}
        </select></label>
        <small className="ap-caption">{fromSamples?'修边共用所选前景谱。参考图不参与分割。':
          fromBrush?'只取本图笔画与候选重合的部分。':'逐个候选在内部取样，适合主体位于轮廓深处的图像。'}提纯只调整轮廓。</small>
        {fromSamples && <SampleOptions samples={samples} locked={locked} purify/>}
        {fromBrush && <button type="button" className="aw-link" disabled={locked} onClick={drawTarget}>
          {targetBrush?'重新绘制目标笔画':'去波段选区绘制目标笔画'}</button>}
        {fromSamples && referenceImages.size>0 && <small className="ap-caption">已从目标范围排除所选参考图。</small>}
      </>}
      {folderMode && <label className="ap-check"><input type="checkbox" checked={singleObject} disabled={locked}
        onChange={e=>setSingleObject(e.target.checked)}/> 每张图只有一个目标，优先保留主体</label>}
      {folderMode && singleObject && <small className="ap-caption">{plan && !combined
        ? '仅在检出一个合格区域时预填类别。'
        : '自动保留主体，忽略背景和碎片。'}</small>}
      {combined && representative && <div>
        <button type="button" disabled={locked || !!combinedIssue} onClick={tryPurification}>
          {fromSamples && samples.fresh.length?'授权并试运行':'试运行'} · 复用已有 SAM 轮廓</button>
        <small className="ap-caption">{records.find(r=>r.id===representative)?.display_name??representative} · 不写入标注</small>
        {preview && <div>
          <div style={{display:'flex',gap:6}}>
            <img style={{width:'48%'}} alt="SAM 原选区" src={'data:image/png;base64,'+preview.before_png}/>
            <img style={{width:'48%'}} alt="光谱提纯后" src={'data:image/png;base64,'+preview.png_base64}/>
          </div>
          <small>覆盖像元 · {preview.before_pixels!=null && <>左侧 SAM {preview.before_pixels} px → </>}右侧提纯 {preview.pixels} px · {preview.count} 个候选</small>
          {preview.purification?.skipped.map(reason=><p key={reason} className="annotation-warning">保留 SAM 轮廓 · {reason}</p>)}
        </div>}
      </div>}
      </details>
      </div>
    </>}
    {incompatible && <p role="alert" className="annotation-warning">手选波段超出「{incompatible.display_name || incompatible.id}」的范围，请改用自动伪彩或调整波段。</p>}
    {overLimit && <p className="annotation-warning">每批最多 1000 张，请缩小范围。</p>}
    {!!oversized.length && <details className="annotation-warning"><summary>超出自动标注尺寸限制，将跳过 {oversized.length} 张</summary>
      {oversized.map(r=><p key={r.id}>{r.display_name || ('dataset' in r ? r.dataset.name : r.id)}</p>)}</details>}
    {folderMode && !mapped && !combined && selected.length>included.length && scope!=='remaining' && <p className="annotation-hint">仅处理可安全赋类的 {included.length} 张，已有标注和核查进度保留。</p>}
    {attached && !working && <p className="annotation-hint">目录关联已保存，可在数据页撤销。组合模式重试会复用仍有效的相同关联。</p>}
    <div className="aw-secondary">
      {auto && <details><summary>高级设置 · {(!plan || combined) && density >= 24 && searchDensities[density] + ' · '}去边 {radius} px · 最小 {minimum} px</summary>
        <div className="annotation-auto-controls">
          <label>去边宽度<select value={radius} disabled={locked} onChange={e => setRadius(Number(e.target.value))}>
            {[0,1,2,3,5,10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
          {(!plan || combined) && <label>搜索密度<select value={density} disabled={locked} onChange={e => setDensity(Number(e.target.value) as SearchDensity)}>
            {Object.entries(searchDensities).map(([n, label]) => <option key={n} value={Number(n)}>{label}</option>)}</select></label>}
          <label>最小区域<select value={minimum} disabled={locked} onChange={e => setMinimum(Number(e.target.value))}>
            {[4,16,64,256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
        </div>
        {plan && !combined ? <p className="annotation-hint">光谱指数使用方案中的波段，不受画布拉伸影响。重新准备只更新未核查候选。</p> : <>
          {density >= 48 && <p className="annotation-hint">每张图搜索 {density * density} 个网格点，适合密集小目标。耗时较长，建议先试一张。</p>}
          <p className="annotation-hint">{autoBands ? '逐图选择伪彩波段（R 80% / G 50% / B 20%）。' : '沿用画布波段与拉伸设置。'}最长边 4096，最多 200 万像素。</p>
          {!folderMode && !rescan && <button disabled={!canRescan} onClick={rescanCurrent}>重新分割本图</button>}
          <button className="aw-link" disabled={locked} onClick={()=>setEvaluating(true)}>物体评估</button>
        </>}
      </details>}
    </div>
    {auto && rescan && (!rescan.saved || redoSaved) && <div className="aw-secondary">
      <p className="annotation-hint">{rescan.cache_missing ? '本图原始轮廓缓存不可用，已跳过批量处理。' : ''}
        {!!rescan.density && !plan && rescan.density !== density && `上次搜索为 ${rescan.density}×${rescan.density}，本次选用${searchDensities[density]}。`}
        {restoreIndex ? '可按原光谱方案恢复本图，保留原类别与去边设置。' :
          plan ? '如需重新运行 SAM，请选择「SAM 自动选区」。' :
          `单独重新分割「${current?.display_name || id}」将沿用原类别「${rescanLabel?.name || '待核对'}」，不更改目录关联。`}</p>
      {restoreIndex ? <button type="button" disabled={!canRescan} onClick={rescanCurrent}>按原光谱方案恢复本图</button> :
       !plan && !redoSaved && <button type="button" disabled={!canRescan} onClick={rescanCurrent}>重新分割本图</button>}
    </div>}
    <div className="ap-footer">
    {auto && redoSaved && !plan ?
      <button className="annotation-primary aw-start-button" disabled={!canRescan} onClick={rescanCurrent}>重新自动标注本图</button> :
    <button className="annotation-primary aw-start-button" disabled={!canStart} onClick={prepare}>{working && !running ? '正在准备…' : action}</button>}
      {auto && <small>自动标注后可在图上修改并直接保存，也可在标注总览批量保存</small>}
    </div>
  </div>;
  const tabs = !following && !running && hasReceipt && level!=='L0' && <div className="ap-switch" role="group" aria-label="切换批量任务视图">
    <button type="button" aria-pressed={!resultsVisible} onClick={()=>setShowResults(false)}>标注设置</button>
    <button type="button" aria-pressed={resultsVisible} disabled={working || editingScheme} onClick={()=>setShowResults(true)}>
      最近结果 · {job?.total??0} 张{!!resultAlerts && <span className="ap-alert-count"> · {resultAlerts} 张需注意</span>}
    </button>
  </div>;
  function adjustOne(row:PreparationJob['items'][number]){
    if (!job || !recordIds.has(row.cube_id) || !projectId || locked || activeContext.current!==context) return;
    const folder=job.by_folder || !!job.mode;
    setScope(records.length===1?'current':'custom');
    setCustom(new Set([row.cube_id]));
    setSource(folder?'folder':'direct');
    setManual(row.image_label_id ? {scope:JSON.stringify([projectId,id,[row.cube_id]]),label:row.image_label_id} : undefined);
    setChoice(job.scheme?{project:projectId,plan:job.scheme}:undefined);
    setShowResults(false);
    setExpanded(true);
    configured.current=true;
  }
  function results(){
    return job?.job_ref && <PreparationResults key={job.job_ref} job={job} running={running} working={working} following={following}
      currentId={overview?undefined:id} previewCube={previewCube} recordIds={recordIds} disabled={disabled || blocked || working}
      onOpen={cube=>callbacks.current.onNavigate(cube,job.method!)} onFollow={onFollow}
      onCancel={()=>void perform(()=>preparation.cancel(id,job.job_ref!))}
      onRetryOne={cube=>{
        if(recordIds.has(cube) && activeContext.current===context && !running && !working)
          void perform(()=>preparation.retryOne(cube,job.job_ref!),true);
      }}
      onAdjust={auto && projectId && !job.dialogue_owned && !job.inner_dark && !job.reference_summary &&
        job.method==='sam' && (job.scheme?.steps[0].id==='spectral_index_threshold' || (!job.scheme && job.by_folder)) ? adjustOne : undefined}
      onRetry={retryOutsideScope || job.dialogue_owned ? undefined : ()=>void perform(()=>preparation.retry(id,job.job_ref!), true)}>
      {job.reference_summary && <details><summary>本批参考谱 · {job.reference_summary.count} 条</summary>
        {job.reference_summary.reason}<SkippedReferences rows={job.reference_summary.skipped}/>
      </details>}
    </PreparationResults>;
  }
  return <section className={'annotation-preparation ap-panel' + (compact ? ' aw-compact' : '')} aria-label="批量准备与进度">
    {evaluating && <EvaluationDialog key={JSON.stringify([id,projectId])} id={id}
      records={selected.map(r=>({id:r.id,name:r.display_name || ('dataset' in r?r.dataset.name:r.id)}))}
      search={view?{view,revision:0,
        edge_trim_radius:radius,min_pixels:minimum,points_per_side:density}:null}
      close={()=>setEvaluating(false)} />}
    {referencesOpen && level==='L2' && <ReferenceDialog key={JSON.stringify([projectId,id,included])}
      crossAcquisition={samples.crossAcquisition} setCrossAcquisition={samples.setCrossAcquisition}
      id={id} labels={labels} targets={includedRows.map(r=>({id:r.id,name:r.display_name || ('dataset' in r?r.dataset.name:r.id)}))}
      locked={locked} close={()=>{setReferencesOpen(false);refresh();onReferencesChanged?.();}}/>}
    {compact && !running && !following && level!=='L0'
      ? <details className="ap-compact" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}>
          <summary>{auto?'批量标注设置与结果':'批量准备与评估'}{!expanded && !!resultAlerts && <span className="ap-alert-count"> · {resultAlerts} 张需注意</span>}</summary>
          {tabs}
          {expanded && !resultsVisible && settings}
          {resultsVisible && results()}
        </details>
      : <>{tabs}{resultsVisible ? results() : !following && settings}</>}
    {(error || progressError) && <p className="annotation-error" role="alert">{error || progressError}
      {progressError && !error && <button disabled={working} onClick={() => { void perform(() => preparation.read(id)); }}>重新读取任务</button>}</p>}
    {(error || progressError)?.includes('有效光谱不足') && <p className="annotation-hint" role="note">请在上方「核对样本与实物编号」里取消勾选提示的样本区域，或重新勾画该区域（只框物体主体，避开暗背景与过曝像素）并确认保存后再试。</p>}
  </section>;
}
