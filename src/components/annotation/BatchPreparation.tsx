import { annotations } from './api.ts';
import SchemePicker from './SchemePicker.tsx';
import { assignmentNames, schemes, withSource, type Scheme, type SchemeSource } from './scheme-api.ts';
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
  view: SamView | null; labels: Label[]; disabled: boolean; blocked: boolean;
  onJob(job: PreparationJob, started?: boolean): void; following?: boolean; previewCube?: string; onFollow?(): void; onNavigate(id: string, method: 'sam' | 'superpixels'): void };
const statusText = { queued: '等待串行队列', running: '正在准备', canceling: '正在停止', canceled: '已停止',
  completed: '准备结束', failed: '准备失败', interrupted: '上次准备已中断', empty: '尚未准备' };

export default function BatchPreparation({ id, version, onStarting, onFolderLabels, records, projectId, level, compact, view, labels, disabled, blocked, onJob, onNavigate, onFollow, following, previewCube, overview }: Props) {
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
  const [chosenSource, setSource] = useState<Source>();
  const configured = useRef(false);
  const [models, setModels] = useState<AutoModel[]>([]), [modelId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<8 | 16>(8), [minimum, setMinimum] = useState(16);
  const callbacks = useRef({ onJob, onNavigate }); callbacks.current = { onJob, onNavigate };
  const operation = useRef(false), mounted = useRef(true);
  const receiptVersion = useRef(0);
  const running = preparationRunning(job), model = models.find(item => item.id === modelId);
  const unmapped = model?.classes.some(c => !labels.some(label => label.id === mapping[c.id]));
  const missingArchive = level==='L2' && !!modelId && !model;
  const method = level === 'L2' ? 'sam' : 'superpixels';
  const auto = level === 'L2';
  const labelKey = labels.map(label => label.id).join(',');
  const {catalog,refresh} = useCatalog(id,records,auto && !!projectId && !running,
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
  const indexJob = job?.inner_dark || job?.scheme?.steps[0].id==='spectral_index_threshold';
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
  const overLimit = selected.length > 1000;
  const recordIds = new Set(records.map(row => row.id));
  const navigable = showResults && !following ? recordIds : null;
  // The retry endpoint always replays the original receipt, including any
  // failed targets now outside the overview's filtered scope.
  const retryOutsideScope = overview && job?.items.some(row => row.status !== 'ready' && !recordIds.has(row.cube_id));
  const loadingCatalog = auto && !!projectId && !catalog && !running;
  const locked = disabled || blocked || loading || working || running || loadingCatalog;
  const folder = useFolderPlan(catalog,included,folderMode && !running,combined);
  const combinedIssue = !combined || !catalog || running ? '' :
    !samples.selected.length ? '请选择已确认保存的人工参考区域。' :
    samples.selected.length>256 || samples.selected.some(r=>!r.object_id.trim()) ? '请在「核对样本与实物编号」中补全编号或取消勾选，最多 256 条。' :
    !targetsOnly.length ? '没有可处理的目标图，参考图不参与分割。' :
    targetsOnly.some(r=>!['new','pending'].includes(catalog.states[r.id])) ? '所选图片已有核查进度或无法复用轮廓，请改选剩余图片或自定义范围。' :
    targetsOnly.length!==included.length ? '存在混合目录、未关联图片或目录层级不一致，请核对范围。' : '';
  const receive = (value: PreparationJob, started = false) => {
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
        if ([8,16].includes(saved?.density)) setDensity(saved.density);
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
  const ready = job?.items.filter(row => row.status === 'ready') ?? [];
  const brightEdges = ready.filter(row => row.statistics?.subject?.bright_edge).length;
  const current = job?.items.find(row => row.cube_id === job.current_cube_id);
  const next = ready.find(row => row.cube_id === id) ?? ready.find(row => recordIds.has(row.cube_id));
  const processed = job?.processed_count ?? 0, total = job?.total ?? 0;
  const detail = !job?.detail ? '' : indexJob ? job.detail.phase :
    `${job.detail.phase} · ${job.detail.completed} / ${job.detail.total} ${job.detail.phase==='核对候选与推荐'?'个区域':'个搜索点'}`;
  const canStart = !locked && !(auto && editingScheme) && !missingArchive && !overLimit && !!included.length && !combinedIssue &&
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
    {auto && !compact && <p className="aw-intro">边界清晰、每个文件夹只含一类时，建议按文件夹名称标注。边界不清或同图多类时，先人工勾画并确认保存样本，再选「人工标注样本」处理剩余图片。核查结果后点击「确认保存」。</p>}
    {loadingCatalog && <p role="status">正在识别图片和类别来源…</p>}
    {auto && catalog?.error && <p role="alert">无法识别剩余图片。{catalog.error}<button onClick={refresh}>重新识别</button></p>}
    <label>处理范围<select aria-label="处理范围" value={scope} disabled={locked} onChange={e => setScope(e.target.value)}>
      {auto && records.length>1 && <option value="remaining" disabled={!!catalog?.error}>剩余未标注图片（{remaining.length} 张）</option>}
      <option value="current">仅当前图片{overview ? ' · ' + records.find(r=>r.id===id)?.display_name : ''}</option>
      {records.length > 1 && <option value="all">全部 {records.length} 张图片</option>}
      {auto && records.length>1 && <option value="custom">自定义选择（{records.filter(r=>custom.has(r.id)).length} 张）</option>}
    </select></label>
    {scope==='custom' && <div className="aq-list">{records.map(r=><label key={r.id}>
      <input type="checkbox" checked={custom.has(r.id)} disabled={locked} onChange={e=>{
        const next=new Set(custom);
        if(e.target.checked)next.add(r.id);else next.delete(r.id);
        setCustom(next);
      }}/>{r.display_name || ('dataset' in r?r.dataset.name:r.id)}</label>)}</div>}
    {auto && <>
      <label>类别来源<select aria-label="类别来源" disabled={locked}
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
      {folderMode && <>
        <FolderOptions folder={folder} labels={labels} locked={locked}/>
        <label><input type="checkbox" checked={singleObject} disabled={locked}
          onChange={e=>setSingleObject(e.target.checked)}/> 每张图只有一个目标，按目录直接赋类</label>
        {singleObject && <p className="annotation-hint">{plan
          ? '仅有一个合格区域时按目录预填。出现多个区域可选「仅最大区域」后再试运行。'
          : '自动选择完整主体，填补内部空洞，忽略背景和碎片。请确认目录类别正确。'}</p>}
      </>}
      {projectId && <SchemePicker key={projectId} id={id} project={projectId} ids={included} records={records}
        active={plan} previous={job?.scheme} locked={locked} source={assignment}
        single={folderMode && singleObject} refs={!!samples.selected.length} radius={radius} minimum={minimum}
        open={editingScheme} setOpen={setEditingScheme}
        apply={value=>{
          if(folderMode && value?.recommended_single!=null)setSingleObject(value.recommended_single);
          setChoice(value?{project:projectId,plan:value}:undefined);
        }}/>}
      {combined && <>
        <p className="annotation-hint">{singleObject
          ? '以目录类别为准，光谱差异只提醒，不阻止保存。选择「按文件夹名称」可跳过参考谱比对，速度更快。'
          : '自动跳过疑似背景。前景需通过光谱校准、像素支持率和轮廓检查才预填目录类别。'}</p>
        <SampleOptions samples={samples} locked={locked}/>
        <label>{singleObject?'光谱角提醒阈值':'光谱角上限'}<select disabled={locked} value={angleLimit} onChange={e=>setAngleLimit(Number(e.target.value))}>
          <option value={0}>按样本自动校准</option>
          {[5,8,10,12,15,20,25,30].map(n=><option key={n} value={n}>{n}°</option>)}
        </select></label>
        <p className="annotation-hint">请核实同一实物使用相同编号，参考图与目标实物需隔离。{targetsOnly.length+skipped.size<selected.length && '已排除所选参考图。'}</p>
        {combinedIssue && <p className="annotation-warning" role="alert">{combinedIssue}</p>}
      </>}
      {source==='project' && <>
        {!plan && <label><input type="checkbox" disabled={locked} checked={refineEdges} onChange={e=>setRefineEdges(e.target.checked)}/>
          用超像素和样本光谱修整 SAM 边缘</label>}
        {!modelId && <label>光谱角上限<select aria-label="光谱角上限" disabled={locked} value={angleLimit} onChange={e=>setAngleLimit(Number(e.target.value))}>
          {[5,8,10,12,15,20,25,30].map(n=><option key={n} value={n}>{n}°{n===15?'（默认）':''}</option>)}
          <option value={0}>按样本校准上限</option>
        </select></label>}
        <p className="annotation-hint">{plan ? '使用已选方案校验边界。' : samEdges ? '仅收窄与周围背景更接近的未核查边缘。' : '保留 SAM 轮廓及当前去边设置。'}
          {!modelId && !!angleLimit && <>手动上限 {angleLimit}° 只控制距离，超限区域需人工核查。</>}
          两种边缘设置都跳过不合格样本。独立对照、类别差距和区域质量均通过才可预填。</p>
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
    </>}
    {overLimit && <p className="annotation-warning">每批最多 1000 张，请缩小范围。</p>}
    {!!oversized.length && <details className="annotation-warning"><summary>超出自动标注尺寸限制，将跳过 {oversized.length} 张</summary>
      {oversized.map(r=><p key={r.id}>{r.display_name || ('dataset' in r ? r.dataset.name : r.id)}</p>)}</details>}
    {auto && scope==='remaining' && records.length>remaining.length && <p className="annotation-hint">
      已跳过 {records.length-remaining.length} 张已保存、有修改或不符合条件的图片。{!remaining.length && '请切换处理范围或继续核查。'}</p>}
    {folderMode && !combined && selected.length>included.length && scope!=='remaining' && <p className="annotation-hint">仅处理可安全赋类的 {included.length} 张，已有标注和核查进度保留。</p>}
    {auto && !folderMode && !inlineSamples && <p className="aw-source-note">{source === 'standard' ? '导入或选择标准库，用本机样品验证后再推荐。' :
      source === 'project' ? '使用已确认保存的样品，给其他图片推荐类别。' :
        model ? '核对模型类别与项目标签的对应关系后开始。' :
          compact ? '更新后由你指定类别。如需保留光谱推荐，请先选择对应来源。' :
            '有已标注样品或标准库时，可切换类别来源获取推荐。'}</p>}
    {source==='project' && auto && (inlineSamples || !included.length) && <button className="aw-link" disabled={locked}
      onClick={()=>{setStandard(undefined);setReferencesOpen(true);}}>管理样本与授权</button>}
    {attached && !working && <p className="annotation-hint">目录关联已保存，可在数据页撤销。组合模式重试会复用仍有效的相同关联。</p>}
    <button className="annotation-primary aw-start-button" disabled={!canStart} onClick={prepare}>{working && !running ? '正在准备…' : action}</button>
    <div className="aw-secondary">
      {auto && <details><summary>高级设置</summary>
        <div className="annotation-auto-controls">
          <label>去边宽度<select value={radius} disabled={locked} onChange={e => setRadius(Number(e.target.value))}>
            {[0,1,2,3,5,10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
          {!plan && <label>搜索密度<select value={density} disabled={locked} onChange={e => setDensity(Number(e.target.value) as 8 | 16)}>
            <option value={8}>自动 · 未检出时细搜</option><option value={16}>细致搜索</option></select></label>}
          <label>最小区域<select value={minimum} disabled={locked} onChange={e => setMinimum(Number(e.target.value))}>
            {[4,16,64,256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
        </div>
        {plan ? <p className="annotation-hint">光谱指数使用方案中的波段，不受画布拉伸影响。重新准备只更新未核查候选。</p> : <>
          <p className="annotation-hint">{overview ? '使用首张图片的自动伪彩波段和拉伸设置。' : '沿用画布波段与拉伸设置。'}最长边 4096，最多 100 万像素。更换模型后可更新未核查的推荐。</p>
          <p className="annotation-hint">重新分割会开启新一轮核查，不带入已有参考谱。</p>
          <button disabled={combined || locked || editingScheme || missingArchive || overLimit || !view || !included.includes(id) || !!unmapped}
            onClick={()=>start(true)}>重新分割本图</button>
          <button className="aw-link" disabled={locked} onClick={()=>setEvaluating(true)}>物体评估</button>
        </>}
      </details>}
    </div>
  </div>;
  return <section className={'annotation-preparation' + (compact ? ' aw-compact' : '')} aria-label="批量准备与进度">
    {missingArchive && !loading && <p className="annotation-warning" role="alert">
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
    {!following && (compact || running
      ? <details key={running ? 'active' : 'settings'}><summary>{auto ? '更新推荐与生成设置' : '批量准备与评估'}</summary>{settings}</details>
      : settings)}
    {job?.reference_summary && (!compact || running) && <div className="annotation-warning">
      最近一轮准备使用 {job.reference_summary.count} 条可靠参考。{job.reference_summary.reason}
      <SkippedReferences rows={job.reference_summary.skipped}/>
    </div>}
    {job?.job_ref && (following || running || total > 1 || ready.length < total || job.error || (next && next.cube_id !== id)) && <div className="annotation-preparation-progress" role="status" aria-live="polite">
      <div className="annotation-preparation-actions"><strong>{indexJob
        ? (assignmentNames[(job.scheme?.class_source??job.mode??'folder') as SchemeSource]+' · '+(job.scheme?.name??'亮环内暗区'))
        : job.mode==='folder_spectral'?'文件夹＋光谱辅助':job.method === 'sam' ? 'SAM 自动选区' : '超像素'} · {statusText[job.status]}</strong>
        {job.mode==='folder_spectral' && !running && ready.length<total && <small>目录关联已保存，重试未就绪项会沿用本轮目录和参考谱。若已失效，请重新准备。</small>}
        <span>已处理 {processed} / {total} 张 · {job.method === 'sam' ? '检出' : '就绪'} {job.ready_count ?? 0}{job.method === 'sam' ? ` · 未检出 ${job.empty_count ?? 0}` : ''} · 失败 {job.failed_count ?? 0}</span>
        {running ? <button disabled={working || job.status === 'canceling'} onClick={() => { void perform(() => preparation.cancel(id, job.job_ref!)); }}>
          {job.status === 'canceling' ? '正在停止…' : '停止准备'}</button> : !following && ready.length < total && (retryOutsideScope ?
            <small>上次批次含范围外的未就绪图片，请切换至原范围后重试。</small> : <button disabled={disabled || blocked || working}
            onClick={() => { void perform(() => preparation.retry(id, job.job_ref!), true); }}>重试未就绪项</button>)}
        {running && onFollow && <button onClick={onFollow}>跟随进度</button>}
        {!following && next && next.cube_id !== id && <button disabled={disabled || blocked || working} onClick={() => callbacks.current.onNavigate(next.cube_id, job.method!)}>核对已就绪图片</button>}
      </div>
      <progress aria-label="批量准备进度" max={Math.max(1, total)} value={processed} />
      {current && !following && <p>当前图片 {current.display_name}{detail && ' · '+detail}</p>}
      {current && following && current.cube_id===previewCube && detail && <p>{detail}</p>}
      {job.status === 'canceling' && <p>正在停止准备，已完成结果保留。</p>}
      {!following && (running || (job.empty_count ?? 0) > 0) && <p className="annotation-hint">{(job.empty_count ?? 0) > 0
        ? indexJob ? '未检出合格区域的图片已跳过，请调整方案或手动核查。' : '未检出区域时可重试，或在「调整标注」中点选物体。'
        : '请检查物体轮廓，核对类别并保存后才计入区域标注。'}</p>}
      {!running && job.items.some(r=>r.error?.code==='CACHE_MEMORY_BUDGET') &&
        <p className="annotation-warning">部分图片超过了内存预算。已保存的样本和标注仍保留，可点击「重试未就绪项」。若再次出现，请先关闭占用内存较多的程序。</p>}
      {!running && job.items.some(r=>r.error?.code==='REFERENCE_INVALID') &&
        <p className="annotation-warning">参考来源或目标状态已变化，请回到相应的项目参考谱或外部标准库重新核对范围。</p>}
      {!running && brightEdges > 0 && <p className="annotation-warning">{brightEdges} 张图片有局部强光遮挡，建议展开逐图结果抽查边界。</p>}
      <details onToggle={event=>setShowResults(event.currentTarget.open)}><summary>逐图结果与失败原因</summary>
      {showResults && <ul className="annotation-preparation-results">{job.items.map(row => <li key={row.cube_id}>
        <span>{row.display_name} · {({ pending: '等待', processing: '处理中', ready: '可核对', no_candidates: '未检出目标', failed: '失败', not_attempted: '未处理' })[row.status]}
          {row.candidate_count !== undefined ? row.candidate_count === 0 && row.covered_count ? ' · 已有标注覆盖' : ` · ${row.candidate_count} 个候选` : ''}{row.reused_contours?' · 已复用轮廓':''}{row.action==='refreshed'?' · 已更新推荐':''}
          {!!row.statistics?.background_removed && ` · 跳过疑似背景 ${row.statistics.background_removed} 个`}
          {row.statistics?.subject?.inner_dark && ' · 已提取亮环内暗区'}
          {row.statistics?.subject?.bright_edge && <strong> · 强光遮挡，建议抽查边界</strong>}
          {!!row.statistics?.skipped_masks && ` · 已忽略其他轮廓 ${row.statistics.skipped_masks} 个`}
          {row.statistics?.at_limit?' · 已达上限，可能漏检':''}{row.cache_notice && ' · '+row.cache_notice}
          {row.error ? ` · ${row.error.detail}` : ''}</span>
        {navigable?.has(row.cube_id) && ['ready','no_candidates'].includes(row.status) && row.cube_id !== id && <button disabled={disabled || blocked || working}
          onClick={() => callbacks.current.onNavigate(row.cube_id, job.method!)}>打开核对</button>}
      </li>)}</ul>}</details>
      {job.error && <p role="alert">{job.error.detail}</p>}
    </div>}
    {(error || progressError) && <p className="annotation-error" role="alert">{error || progressError}
      {progressError && !error && <button disabled={working} onClick={() => { void perform(() => preparation.read(id)); }}>重新读取任务</button>}</p>}
    {(error || progressError)?.includes('有效光谱不足') && <p className="annotation-hint" role="note">请在上方「核对样本与实物编号」里取消勾选提示的样本区域，或重新勾画该区域（只框物体主体，避开暗背景与过曝像素）并确认保存后再试。</p>}
  </section>;
}
