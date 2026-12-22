import { annotations } from './api.ts';
import SchemePicker from './SchemePicker.tsx';
import PreparationResults from './PreparationResults.tsx';
import { schemes, withSource, type Scheme, type SchemeSource } from './scheme-api.ts';
import { FolderOptions, SampleOptions, freezeSamples, oversizedImage, useCatalog, useFolderPlan, useSamples, type Source } from './QuickAnnotation.tsx';
import EvaluationDialog from './EvaluationDialog.tsx';
import StandardDialog from './StandardDialog.tsx';
import ReferenceDialog from './ReferenceDialog.tsx';
import { SkippedReferences } from './ReferenceQuality.tsx';
import { useEffect, useRef, useState } from 'react';
import type { DatasetReference } from '../datasets/types.ts';
import { automatic, defaultClassMapping, type AutoModel } from './auto-api.ts';
import { preparation, preparationRunning, type PreparationJob } from './preparation-api.ts';
import type { AnnotationLevel } from './annotationLevels.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';

type Props = { id: string; records: (DatasetReference & {shape?:[number,number,number]})[]; projectId?: string; level: AnnotationLevel; compact?: boolean;
  version?: string; onStarting?(value:boolean):void; onFolderLabels?():Promise<void>; overview?: boolean;
  view: SamView | null; labels: Label[]; disabled: boolean; blocked: boolean; autoBands?: boolean;
  onJob(job: PreparationJob, started?: boolean): void; following?: boolean; previewCube?: string; onFollow?(): void; onNavigate(id: string, method: 'sam' | 'superpixels'): void };
export default function BatchPreparation({ id, version, onStarting, onFolderLabels, records, projectId, level, compact, view, labels, disabled, blocked, onJob, onNavigate, onFollow, following, previewCube, overview, autoBands = overview }: Props) {
  const [job, setJob] = useState<PreparationJob | null>(null), [chosenScope, setScope] = useState('');
  const [custom,setCustom] = useState(new Set([id]));
  const [attached,setAttached]=useState(false);
  const [singleObject,setSingleObject]=useState(false);
  const [choice,setChoice]=useState<{project:string;plan:Scheme}>();
  const [editingScheme,setEditingScheme]=useState(false);
  const [loading, setLoading] = useState(true), [working, setWorking] = useState(false), [error, setError] = useState('');
  const [progressError, setProgressError] = useState('');
  const [standard,setStandard]=useState<string>();
  const [evaluating,setEvaluating] = useState(false);
  const [referencesOpen, setReferencesOpen] = useState(false);
  const [refineEdges, setRefineEdges] = useState(true);
  const [angleLimit, setAngleLimit] = useState(15);
  const [showResults, setShowResults] = useState(false);
  const [expanded,setExpanded]=useState(false);
  const [chosenSource, setSource] = useState<Source>();
  const configured = useRef(false);
  const [models, setModels] = useState<AutoModel[]>([]), [modelId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [radius, setRadius] = useState(1);
  const [density, setDensity] = useState<8 | 16 | 24>(8), [minimum, setMinimum] = useState(16);
  const callbacks = useRef({ onJob, onNavigate }); callbacks.current = { onJob, onNavigate };
  const operation = useRef(false), mounted = useRef(true);
  const receiptVersion = useRef(0);
  const running = preparationRunning(job), model = models.find(item => item.id === modelId);
  const unmapped = model?.classes.some(c => !labels.some(label => label.id === mapping[c.id]));
  const missingArchive = level==='L2' && !!modelId && !model;
  const method = level === 'L2' ? 'sam' : 'superpixels';
  const auto = level === 'L2';
  const labelKey = labels.map(label => label.id).join(',');
  const hasReceipt=!!job?.job_ref;
  const resultsVisible=hasReceipt && (running || following || showResults || level==='L0');
  const settingsVisible = !loading && !running && !following && !resultsVisible && (!compact || expanded);
  const {catalog,refresh} = useCatalog(id,records,auto && !!projectId && settingsVisible,
    JSON.stringify([projectId,labelKey,version,job?.job_ref,job?.status]));
  const samples = useSamples(catalog,auto && chosenSource==='folder_spectral');
  const suggested:Source = catalog?.folder ? 'folder' : samples.ready ? 'project' : 'direct';
  const source = chosenSource ?? (modelId ? 'direct' : suggested);
  const combined = auto && source === 'folder_spectral';
  const folderMode = auto && (source === 'folder' || combined);
  const assignment:SchemeSource = combined?'folder_spectral':folderMode?'folder':
    source==='project'||source==='standard' ? modelId?'joint':'reference' : modelId?'archive':'manual';
  const plan = auto && choice && choice.project===projectId
    ? withSource(choice.plan,assignment) : undefined;
  const samEdges = !plan && refineEdges;
  const remaining = records.filter(r=>{
    const state=catalog?.states[r.id];
    return state==='new' || state==='pending' || ((folderMode || plan) && !combined && state==='retry');
  });
  const defaultScope = records.length>1 && catalog && !catalog.error && (!compact || remaining.length) ? 'remaining' : 'current';
  const scope = auto ? chosenScope || defaultScope : chosenScope==='all' ? 'all' : 'current';
  const selected = scope==='current' ? records.filter(r=>r.id===id) : scope==='remaining' ? remaining
    : scope==='custom' ? records.filter(r=>custom.has(r.id)) : records;
  const oversized = auto ? selected.filter(oversizedImage) : [];
  const skipped = new Set(oversized.map(r=>r.id));
  const referenceImages = new Set(samples.selected.map(row=>row.cube_id));
  const targetsOnly = selected.filter(r=>!skipped.has(r.id) && (!combined || !referenceImages.has(r.id)));
  const includedRows = targetsOnly.filter(r => !folderMode || catalog?.directories?.[r.id]);
  const included = includedRows.map(r => r.id);
  const incompatible = auto && !plan && !autoBands && view && includedRows.find(r => {
    const shape = 'dataset' in r ? r.dataset.shape : r.shape;
    return shape && Math.max(...view.bands) >= shape[2];
  });
  const overLimit = selected.length > 1000;
  const recordIds = new Set(records.map(row => row.id));
  // The retry endpoint always replays the original receipt, including any
  // failed targets now outside the overview's filtered scope.
  const retryOutsideScope = overview && job?.items.some(row => row.status !== 'ready' && !recordIds.has(row.cube_id));
  const loadingCatalog = auto && !!projectId && !catalog && settingsVisible;
  const locked = disabled || blocked || loading || working || running || loadingCatalog;
  const folder = useFolderPlan(catalog,included,folderMode && settingsVisible,combined);
  const combinedIssue = !combined || !catalog || running ? '' :
    !samples.selected.length ? '请选择已确认保存的人工参考区域。' :
    samples.selected.length>256 || samples.selected.some(r=>!r.object_id.trim()) ? '请在「核对样本与实物编号」中补全编号或取消勾选，最多 256 条。' :
    !targetsOnly.length ? '没有可处理的目标图，参考图不参与分割。' :
    targetsOnly.some(r=>!['new','pending'].includes(catalog.states[r.id])) ? '所选图片已有核查进度或无法复用轮廓，请改选剩余图片或自定义范围。' :
    targetsOnly.length!==included.length ? '存在混合目录、未关联图片或目录层级不一致，请核对范围。' : '';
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
    void Promise.allSettled([preparation.read(id), automatic.models(id)]).then(([receipt, modelsResult]) => {
      if (stopped) return;
      if (version === receiptVersion.current) {
        if (receipt.status === 'fulfilled') receive(receipt.value);
        else setProgressError(describeAnnotationError(receipt.reason));
      }
      if (modelsResult.status === 'rejected') {
        setError(describeAnnotationError(modelsResult.reason)); return;
      }
      const listing = modelsResult.value; setModels(listing.items);
      try {
        if (configured.current) return;
        const saved = JSON.parse(localStorage.getItem(`spectrum.annotation.auto.${projectId}`) ?? 'null');
        const remembered = listing.items.find(item => item.id === saved?.modelId);
        if (saved?.modelId && !remembered) {
          setModelId(saved.modelId);
          setMapping({});
        } else if (remembered) {
          setModelId(remembered.id);
          setMapping(Object.fromEntries(remembered.classes.flatMap(c => {
            const label = saved.mapping?.[c.id] ?? c.label_id;
            return labels.some(l => l.id === label) ? [[c.id, label]] : [];
          })));
        }
        if ([0,1,2,3,5,10].includes(saved?.radius)) setRadius(saved.radius);
        if ([8,16,24,32].includes(saved?.density)) setDensity(saved.density===32 ? 24 : saved.density);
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
    if (operation.current) return;
    operation.current = true; setWorking(true); setError(''); if(started)onStarting?.(true);
    try { const value = await action(); if (mounted.current && value) receive(value, started); }
    catch (e) {
      if (mounted.current) {
        setError(describeAnnotationError(e));
        if(started)refresh();
        try { const current = await preparation.read(id); if (mounted.current) receive(current); } catch { /* Original error remains. */ }
      }
    } finally { operation.current = false; if (mounted.current) { setWorking(false); if(started)onStarting?.(false); } }
  };
  const inlineSamples = auto && source==='project' && !modelId && samples.selected.length>0 &&
    samples.selected.every(row => row.object_id.trim()) && samples.selected.length<=256 &&
    included.every(key=>['new','pending'].includes(catalog?.states[key]??''));
  const start = (resegment = false, reference_id?:string, targets?:string[]) => {
    if (combined && (resegment || combinedIssue || targets || modelId)) return;
    if ((plan && resegment) || (auto && editingScheme)) return;
    if (locked || missingArchive || level === 'L0' || overLimit || !included.length || (method === 'sam' && !view)) return;
    if (incompatible && !resegment) return;
    if (resegment && (!included.includes(id) || !window.confirm(
      '重新分割当前图片将开启新一轮核查，原拒绝和拆分不会带入新一轮。已有草稿保留，可放弃新一轮返回。继续吗？'))) return;
    if (method === 'sam') {
      try { localStorage.setItem(`spectrum.annotation.auto.${projectId}`, JSON.stringify({ modelId, mapping, radius, density, minimum })); }
      catch { /* Optional preferences. */ }
    }
    void perform(async () => {
      let folder_batch:string|undefined;
      if(plan && projectId){
        const result=await schemes.check(id,{project_id:projectId,cube_ids:targets??included,
          class_source:assignment,references_available:!!reference_id || !!samples.selected.length,
          single_object:folderMode && singleObject,edge_trim_radius:radius,min_pixels:minimum},[plan]);
        const check=result.checks[0];
        if(!check?.compatible)throw new Error('当前范围不适用此方案。'+(check?.issues[0]?.reason??'请重新核对。'));
        if(!mounted.current)return;
      }
      if(!resegment && folderMode) {
        if(!folder.plan || !folder.request || folder.error)throw new Error('请重新核对目录对应关系');
        if (combined) {
          reference_id = await freezeSamples(id,samples,included,false,angleLimit);
          if (!reference_id || folder.request.mode!=='folder_spectral') throw new Error('缺少组合模式的冻结凭据，请重新核对。');
        }
        const receipt = await annotations.importTreeApply({...folder.request,preview_token:folder.plan.preview_token});
        folder_batch = receipt.batch_id;
        setAttached(true);
        if (!folder_batch || (combined && receipt.authorized!==included.length)) throw new Error('目录关联范围不一致，请重新核对。');
        await onFolderLabels?.();
      }
      if(!resegment && inlineSamples && !reference_id) reference_id=await freezeSamples(id,samples,included,samEdges,angleLimit);
      const result = await preparation.start(id, { request_id: crypto.randomUUID(),
        ...(auto && autoBands ? {auto_bands:true} : {}),
        ...(folder_batch && singleObject ? {single_object:true} : {}),
        ...(plan ? {scheme:plan} : {}),
        ...(combined ? {mode:'folder_spectral' as const} : {}),
        cube_ids: targets ?? (resegment ? [id] : included), method, ...(folder_batch ? {folder_batch} : {}),
        ...(method === 'sam' && view ? { sam: { ...(reference_id ? {reference_id} : {}), ...(resegment ? {resegment:true} : {}),
          revision: 0, view, model_id: modelId || null, class_mapping: modelId ? mapping : {},
          edge_trim_radius: radius, points_per_side: density, min_pixels: minimum } } : {}) });
      setAttached(false);
      return result;
    }, true);
  };
  const resultAlerts=job?.items.filter(r=>r.status!=='ready' || r.statistics?.subject?.bright_edge).length??0;
  const canStart = !locked && !incompatible && !(auto && editingScheme) && !missingArchive && !overLimit && !!included.length && !combinedIssue &&
    (!auto || (!!view && !unmapped && (!folderMode || (!!folder.plan && !folder.error))));
  const setArchive = (value: string) => {
    setModelId(value);
    setMapping(defaultClassMapping(models.find(m => m.id === value)));
    configured.current = true;
  };
  const archiveOptions = models.map(m => <option key={m.id} value={'model:'+m.id}>{m.name}</option>);
  const prepare = () => {
    if (!canStart) return;
    if (!auto || source === 'direct' || folderMode || inlineSamples) start();
    else if (source === 'standard') setStandard('choose');
    else { setStandard(undefined); setReferencesOpen(true); }
  };
  const action = !auto ? '提前生成超像素' : source === 'project' && !inlineSamples ? '核对人工样本' :
    source === 'standard' ? '打开外部标准光谱库' :
    (combined ? (samples.fresh.length ? '授权并核验目录类别' : '核验目录类别') :
      inlineSamples && samples.fresh.length ? '授权并标注' : compact && scope==='current' ? '更新区域与推荐' : '开始自动标注') +
      (scope==='current' || !included.length || overLimit ? '' : ' '+included.length+' 张');
  const settings = level !== 'L0' && <div className="aw-setup">
    {loadingCatalog && <p role="status">正在识别图片和类别来源…</p>}
    {auto && catalog?.error && <p role="alert">无法识别剩余图片。{catalog.error}<button onClick={refresh}>重新识别</button></p>}
    <div className="ap-section">
    <label className="ap-field"><span>处理范围</span><select aria-label="处理范围" value={scope} disabled={locked} onChange={e => setScope(e.target.value)}>
      {auto && records.length>1 && <option value="remaining" disabled={!!catalog?.error}>剩余未标注（{remaining.length} 张）</option>}
      <option value="current">仅当前图片{overview ? ' · ' + records.find(r=>r.id===id)?.display_name : ''}</option>
      {records.length > 1 && <option value="all">全部 {records.length} 张图片</option>}
      {auto && records.length>1 && <option value="custom">自定义选择（{records.filter(r=>custom.has(r.id)).length} 张）</option>}
    </select></label>
    {auto && scope==='remaining' && catalog && !catalog.error && <small className="ap-caption">
      {remaining.length ? (records.length>remaining.length ? '已跳过 '+(records.length-remaining.length)+' 张已保存、有修改或不符合条件的图片' : '本次包含全部 '+records.length+' 张图片') : '没有剩余图片，请切换范围或查看上次结果。'}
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
      <label className="ap-field"><span>类别来源</span><select aria-label="类别来源" disabled={locked}
        value={source === 'direct' && modelId ? 'model:'+modelId : source}
        onChange={e => {
          const value = e.target.value;
          setEditingScheme(false);
          if (value === 'project' || value === 'standard') setSource(value);
          else { setSource(value==='folder'||value==='folder_spectral'?value:'direct'); setArchive(value.startsWith('model:') ? value.slice(6) : ''); }
        }}>
        {missingArchive && <option value={'model:'+modelId} disabled>原归档不可用</option>}
        <option value="folder">按文件夹名称{catalog?.folder ? '（推荐）':''}</option>
        <option value="folder_spectral">文件夹＋光谱辅助</option>
        <option value="project">人工标注样本{suggested==='project'?'（推荐）':''}</option>
        <option value="standard">外部标准光谱库</option>
        {!!models.length && <optgroup label="归档分类模型">{archiveOptions}</optgroup>}
        <option value="direct">仅分割，手动指定类别</option>
      </select></label>
      {folderMode && !loadingCatalog && !!included.length && <FolderOptions folder={folder} labels={labels} locked={locked}/>}
      {folderMode && !loadingCatalog && !included.length && !!selected.length && <p className="annotation-warning">当前范围没有可按目录赋类的图片，请调整范围或类别来源。</p>}
      {combined && <>
        <p className="annotation-hint">{singleObject
          ? '按目录赋类，光谱差异仅提醒。'
          : '只预填通过轮廓与光谱核验的区域。'}</p>
        <SampleOptions samples={samples} locked={locked}/>
        <label>{singleObject?'光谱角提醒阈值':'光谱角上限'}<select disabled={locked} value={angleLimit} onChange={e=>setAngleLimit(Number(e.target.value))}>
          <option value={0}>按样本自动校准</option>
          {[5,8,10,12,15,20,25,30].map(n=><option key={n} value={n}>{n}°</option>)}
        </select></label>
        {targetsOnly.length+skipped.size<selected.length && <small>已排除所选参考图。</small>}
        {combinedIssue && <p className="annotation-warning" role="alert">{combinedIssue}</p>}
      </>}
      {source==='project' && <>
        {!plan && <label><input type="checkbox" disabled={locked} checked={refineEdges} onChange={e=>setRefineEdges(e.target.checked)}/>
          用超像素和样本光谱修整 SAM 边缘</label>}
        {!modelId && <label>光谱角上限<select aria-label="光谱角上限" disabled={locked} value={angleLimit} onChange={e=>setAngleLimit(Number(e.target.value))}>
          {[5,8,10,12,15,20,25,30].map(n=><option key={n} value={n}>{n}°{n===15?'（默认）':''}</option>)}
          <option value={0}>按样本校准上限</option>
        </select></label>}
        <small>未通过质量核验的样本会被跳过，光谱角超限的区域需人工核查。</small>
      </>}
      {source==='project' && !modelId && <SampleOptions samples={samples} locked={locked}/>}
      {(source==='project'||source==='standard') && (models.length > 0 || missingArchive) && <label>联合模型
        <select disabled={locked} value={modelId ? 'model:'+modelId : ''} onChange={e=>setArchive(e.target.value.slice(6))}>
          {missingArchive && <option value={'model:'+modelId} disabled>原归档不可用</option>}
          <option value="">不使用归档模型</option>{archiveOptions}
        </select>
      </label>}
      {model?.classes.map(c => <label key={c.id}>{c.name}<select value={labels.some(l=>l.id===mapping[c.id]) ? mapping[c.id] : ''} disabled={locked}
        onChange={e => setMapping(previous => ({ ...previous, [c.id]: e.target.value }))}>
        <option value="">请选择项目标签</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}</select></label>)}
    {source==='project' && auto && (inlineSamples || !included.length) && <button className="aw-link" disabled={locked}
      onClick={()=>{setStandard(undefined);setReferencesOpen(true);}}>管理样本与授权</button>}
      {source==='standard' && <small>下一步选择标准库，并用本机样本验证。</small>}
      </div>
      <div className="ap-section">
      {projectId && <SchemePicker key={projectId} id={id} project={projectId} ids={included} records={records}
        active={plan} previous={job?.scheme} locked={locked} source={assignment}
        single={folderMode && singleObject} refs={!!samples.selected.length} radius={radius} minimum={minimum}
        open={editingScheme} setOpen={setEditingScheme}
        apply={value=>{
          if(folderMode && value?.recommended_single!=null)setSingleObject(value.recommended_single);
          setChoice(value?{project:projectId,plan:value}:undefined);
        }}/>}
      {folderMode && <label className="ap-check"><input type="checkbox" checked={singleObject} disabled={locked}
        onChange={e=>setSingleObject(e.target.checked)}/> 每张图只有一个目标，按目录直接赋类</label>}
      {folderMode && singleObject && <small className="ap-caption">{plan
        ? '仅在检出一个合格区域时预填类别。'
        : '自动保留主体，忽略背景和碎片。'}</small>}
      </div>
    </>}
    {incompatible && <p role="alert" className="annotation-warning">手选波段超出「{incompatible.display_name || incompatible.id}」的范围，请改用自动伪彩或调整波段。</p>}
    {overLimit && <p className="annotation-warning">每批最多 1000 张，请缩小范围。</p>}
    {!!oversized.length && <details className="annotation-warning"><summary>超出自动标注尺寸限制，将跳过 {oversized.length} 张</summary>
      {oversized.map(r=><p key={r.id}>{r.display_name || ('dataset' in r ? r.dataset.name : r.id)}</p>)}</details>}
    {folderMode && !combined && selected.length>included.length && scope!=='remaining' && <p className="annotation-hint">仅处理可安全赋类的 {included.length} 张，已有标注和核查进度保留。</p>}
    {attached && !working && <p className="annotation-hint">目录关联已保存，可在数据页撤销。组合模式重试会复用仍有效的相同关联。</p>}
    <div className="aw-secondary">
      {auto && <details><summary>高级设置 <span>{!plan && density===24 && '精细 · '}去边 {radius} px · 最小 {minimum} px</span></summary>
        <div className="annotation-auto-controls">
          <label>去边宽度<select value={radius} disabled={locked} onChange={e => setRadius(Number(e.target.value))}>
            {[0,1,2,3,5,10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
          {!plan && <label>搜索密度<select value={density} disabled={locked} onChange={e => setDensity(Number(e.target.value) as 8 | 16 | 24)}>
            <option value={8}>自动 · 未检出时细搜</option><option value={16}>细致搜索 · 16×16</option>
            <option value={24}>精细 · 24×24</option></select></label>}
          <label>最小区域<select value={minimum} disabled={locked} onChange={e => setMinimum(Number(e.target.value))}>
            {[4,16,64,256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
        </div>
        {plan ? <p className="annotation-hint">光谱指数使用方案中的波段，不受画布拉伸影响。重新准备只更新未核查候选。</p> : <>
          <p className="annotation-hint">{autoBands ? '逐图选择伪彩波段（R 80% / G 50% / B 20%）。' : '沿用画布波段与拉伸设置，可在「显示与取谱」里调整。'}最长边 4096，最多 150 万像素。更换模型后可更新未核查的推荐。</p>
          <p className="annotation-hint">重新分割会开启新一轮核查，不带入已有参考谱。</p>
          <button disabled={combined || locked || editingScheme || missingArchive || overLimit || !view || !included.includes(id) || !!unmapped}
            onClick={()=>start(true)}>重新分割本图</button>
          <button className="aw-link" disabled={locked} onClick={()=>setEvaluating(true)}>物体评估</button>
        </>}
      </details>}
    </div>
    <div className="ap-footer">
    <button className="annotation-primary aw-start-button" disabled={!canStart} onClick={prepare}>{working && !running ? '正在准备…' : action}</button>
      {auto && <small>生成候选后，在工作台核查并确认保存</small>}
    </div>
  </div>;
  const tabs = !following && !running && hasReceipt && level!=='L0' && <div className="ap-switch" role="group" aria-label="切换批量任务视图">
    <button type="button" aria-pressed={!resultsVisible} onClick={()=>setShowResults(false)}>标注设置</button>
    <button type="button" aria-pressed={resultsVisible} disabled={working || editingScheme} onClick={()=>setShowResults(true)}>
      最近结果 · {job?.total??0}{!!resultAlerts && <span className="ap-alert-count">{resultAlerts} 需关注</span>}
    </button>
  </div>;
  function results(){
    return job?.job_ref && <PreparationResults key={job.job_ref} job={job} running={running} working={working} following={following}
      currentId={overview?undefined:id} previewCube={previewCube} recordIds={recordIds} disabled={disabled || blocked || working}
      onOpen={cube=>callbacks.current.onNavigate(cube,job.method!)} onFollow={onFollow}
      onCancel={()=>void perform(()=>preparation.cancel(id,job.job_ref!))}
      onRetry={retryOutsideScope ? undefined : ()=>void perform(()=>preparation.retry(id,job.job_ref!), true)}>
      {job.reference_summary && <details><summary>本批参考谱 · {job.reference_summary.count} 条</summary>
        {job.reference_summary.reason}<SkippedReferences rows={job.reference_summary.skipped}/>
      </details>}
    </PreparationResults>;
  }
  return <section className={'annotation-preparation ap-panel' + (compact ? ' aw-compact' : '')} aria-label="批量准备与进度">
    {!resultsVisible && missingArchive && !loading && <p className="annotation-warning" role="alert">
      上次选择的归档模型已不可用。请在类别来源中另选模型，或
      <button disabled={locked} onClick={()=>{setArchive('');}}>取消归档参与</button>
      后重新核对范围。已有人工决定保留。
    </p>}
    {evaluating && <EvaluationDialog key={JSON.stringify([id,projectId])} id={id}
      records={selected.map(r=>({id:r.id,name:r.display_name || ('dataset' in r?r.dataset.name:r.id)}))}
      search={view?{view,revision:0,model_id:model?.id,class_mapping:model?mapping:{},
        edge_trim_radius:radius,min_pixels:minimum,points_per_side:density}:null}
      close={()=>setEvaluating(false)} />}
    {standard==='choose'&&level==='L2'&&<StandardDialog key={JSON.stringify([projectId,id])}
      id={id} labels={labels} close={()=>setStandard(undefined)}
      useVersion={token=>{setStandard(token);setReferencesOpen(true);}}/>}
    {referencesOpen && level==='L2' && <ReferenceDialog key={JSON.stringify([projectId,id,included,modelId,mapping])}
      crossAcquisition={samples.crossAcquisition} setCrossAcquisition={samples.setCrossAcquisition}
      id={id} labels={labels} targets={includedRows.map(r=>({id:r.id,name:r.display_name || ('dataset' in r?r.dataset.name:r.id)}))}
      standard={standard} refineEdges={samEdges} contourName={plan?.name} angleLimit={modelId ? undefined : angleLimit} archive={model?.name} locked={locked} close={()=>{setReferencesOpen(false);refresh();}}
      start={(token,ids)=>{setReferencesOpen(false);start(false,token,ids);}}/>}
    {compact && !running && !following && level!=='L0'
      ? <details className="ap-compact" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}>
          <summary>{auto?'批量标注设置与结果':'批量准备与评估'}{!expanded && !!resultAlerts && <span className="ap-alert-count">{resultAlerts} 需关注</span>}</summary>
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
