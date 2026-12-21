import { annotations } from './api.ts';
import SchemePicker from './SchemePicker.tsx';
import PreparationResults from './PreparationResults.tsx';
import { schemes, withSource, purificationPlan, type PurificationSource, type Trial, type TargetBrush, type Scheme, type SchemeSource } from './scheme-api.ts';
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
  targetBrush?:TargetBrush; drawTarget?():void;
  version?: string; onStarting?(value:boolean):void; onFolderLabels?():Promise<void>; onReferencesChanged?():void; overview?: boolean;
  view: SamView | null; labels: Label[]; disabled: boolean; blocked: boolean;
  onJob(job: PreparationJob, started?: boolean): void; following?: boolean; previewCube?: string; onFollow?(): void; onNavigate(id: string, method: 'sam' | 'superpixels'): void };
export default function BatchPreparation({ id, targetBrush, drawTarget, version, onStarting, onFolderLabels, onReferencesChanged, records, projectId, level, compact, view, labels, disabled, blocked, onJob, onNavigate, onFollow, following, previewCube, overview }: Props) {
  const [job, setJob] = useState<PreparationJob | null>(null), [chosenScope, setScope] = useState('');
  const [custom,setCustom] = useState(new Set([id]));
  const [attached,setAttached]=useState(false);
  const [singleObject,setSingleObject]=useState(false);
  const [checkChoice,setCheckChoice]=useState<{scope:string;enabled:boolean}>();
  const [independentScope,setIndependentScope]=useState('');
  const [material,setMaterial]=useState<PurificationSource>('interior');
  const [trial,setTrial]=useState<{key:string; row:Trial['results'][number]}>();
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
  const [models, setModels] = useState<AutoModel[]>([]), [archiveId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<8 | 16>(8), [minimum, setMinimum] = useState(16);
  const callbacks = useRef({ onJob, onNavigate }); callbacks.current = { onJob, onNavigate };
  const operation = useRef(false), mounted = useRef(true);
  const receiptVersion = useRef(0);
  const running = preparationRunning(job);
  const method = level === 'L2' ? 'sam' : 'superpixels';
  const auto = level === 'L2';
  const labelKey = labels.map(label => label.id).join(',');
  const {catalog,refresh} = useCatalog(id,records,auto && !!projectId && !running,
    JSON.stringify([projectId,labelKey,version,job?.job_ref,job?.status]));
  const modelId = (catalog?.expectedOnly && !chosenSource) || chosenSource==='folder' || chosenSource==='folder_spectral' ? '' : archiveId;
  const model = models.find(item => item.id === modelId);
  const unmapped = model?.classes.some(c => !labels.some(label => label.id === mapping[c.id]));
  const missingArchive = auto && !!modelId && !model;
  const normalSamples = useSamples(catalog,auto && chosenSource==='folder_spectral');
  const authorized = useSamples(catalog && {...catalog, rows:catalog.rows.filter(r=>r.material_eligible)},true);
  const suggested:Source = catalog?.expectedOnly || catalog?.folder ? 'folder' : normalSamples.ready ? 'project' : 'direct';
  const source = chosenSource ?? (modelId ? 'direct' : suggested);
  const combined = auto && source === 'folder_spectral';
  const folderMode = auto && (source === 'folder' || combined);
  const mapped = folderMode && !!catalog?.expectedOnly;
  const fromSamples = combined && material==='samples';
  const fromBrush = combined && material==='brush';
  const assignment:SchemeSource = combined?'folder_spectral':folderMode?'folder':
    source==='project'||source==='standard' ? modelId?'joint':'reference' : modelId?'archive':'manual';
  const plan = combined ? purificationPlan(material,targetBrush) : auto && choice && choice.project===projectId
    ? withSource(choice.plan,assignment) : undefined;
  const samEdges = !plan && refineEdges;
  const eligible = (key:string) => {
    const item=catalog?.expectations?.[key];
    return catalog?.states[key]!=='source_unavailable' && item?.status!=='skip' && item?.status!=='stale';
  };
  const remaining = records.filter(r=>{
    if(!eligible(r.id))return false;
    const state=catalog?.states[r.id];
    return state==='new' || state==='pending' || ((folderMode || plan) && !mapped && !combined && state==='retry');
  });
  const defaultScope = records.length>0 && catalog && !catalog.error ? 'remaining' : 'current';
  const scope = fromBrush ? 'current' : auto ? chosenScope || defaultScope : chosenScope==='all' ? 'all' : 'current';
  const selected = scope==='current' ? records.filter(r=>r.id===id) : scope==='remaining' ? remaining
    : scope==='custom' ? records.filter(r=>custom.has(r.id)) : records;
  const oversized = auto ? selected.filter(oversizedImage) : [];
  const skipped = new Set(oversized.map(r=>r.id));
  const mappedRows = selected.filter(r=>eligible(r.id) && !skipped.has(r.id));
  const projectCheck=auto && source==='project' && !modelId;
  const standalone=auto && source==='direct' && !modelId;
  const bases=mappedRows.flatMap(r=>catalog?.expectations?.[r.id]??[]);
  const basisKey=JSON.stringify([projectId,source,mapped,Array.from(new Set(bases.map(r=>r.batch_id)))]);
  const checkMaterial=(folderMode || projectCheck || standalone) && (checkChoice?.scope===basisKey ? checkChoice.enabled :
    mapped && bases.some(item=>item.material) && bases.every(item=>item.material));
  const materialMode=mapped || combined || checkMaterial || (folderMode && checkChoice?.scope===basisKey);
  const samples=checkMaterial ? authorized : normalSamples;
  const referenceImages = new Set(samples.selected.map(row=>row.cube_id));
  const targetsOnly = (auto ? mappedRows : selected).filter(r=>!skipped.has(r.id) &&
    (!(fromSamples || checkMaterial) || !referenceImages.has(r.id)) &&
    (!(mapped || checkMaterial) || ['new','pending'].includes(catalog?.states[r.id]??'')));
  const includedRows = targetsOnly.filter(r => !folderMode || mapped || catalog?.directories?.[r.id]);
  const included = includedRows.map(r => r.id);
  const isolationKey=JSON.stringify([projectId,basisKey,source,material,included.map(key=>[key,catalog?.expectations?.[key]]),
    samples.selected.map(r=>[r.key,r.revision,r.object_id.trim(),r.batch,r.cube_id,r.region_id,r.label_id,
      r.origin,r.allowed,r.purpose,r.material_eligible,r.unregistered]),samples.crossAcquisition]);
  const independent = checkMaterial && samples.selected.length>0 && independentScope===isolationKey;
  useEffect(()=>{
    if(catalog && independentScope && !independent)setIndependentScope('');
  },[catalog,independentScope,independent]);
  const overLimit = included.length > 1000;
  const processing=new Set(included);
  const skipCounts=new Map<string,number>();
  for(const row of scope==='remaining'?records:selected){
    if(processing.has(row.id))continue;
    const state=catalog?.states[row.id], status=catalog?.expectations?.[row.id]?.status;
    const reason=state==='source_unavailable'?'源文件不可用':status==='skip'?'人工排除或映射跳过':status==='stale'?'来源失效':
      referenceImages.has(row.id) && (checkMaterial || fromSamples)?'已作为参考':
      state==='saved'?'已保存':state==='review'||state==='draft'||state==='protected'?'受保护核查进度':
      oversizedImage(row)||state==='unavailable'?'无法处理':state==='busy'?'正在处理':'其他跳过';
    skipCounts.set(reason,(skipCounts.get(reason)??0)+1);
  }
  const uncovered=[...new Set(bases.filter(item=>item.label_id &&
    ((samples.groups.get(item.label_id)?.size??0)<2 || (samples.images.get(item.label_id)?.size??0)<2)).map(item=>item.name))];
  const recordIds = new Set(records.map(row => row.id));
  // The retry endpoint always replays the original receipt, including any
  // failed targets now outside the overview's filtered scope.
  const retryOutsideScope = job?.items.some(row => row.status !== 'ready' && !recordIds.has(row.cube_id));
  const loadingCatalog = auto && !!projectId && !catalog && !running;
  const locked = disabled || blocked || loading || working || running || loadingCatalog;
  const folder = useFolderPlan(catalog,included,folderMode && !mapped && !running,materialMode);
  const combinedIssue = !materialMode || !catalog || running ? '' :
    independent && samples.selected.length>256 ? '每轮最多选择 256 个参考区域。' :
    fromBrush && !targetBrush ? '请在当前图的波段选区中绘制目标笔画。' :
    fromSamples && !samples.selected.length ? '请选择已确认保存的人工前景区域，或改用自动内部取样。' :
    fromSamples && (samples.selected.length>256 || samples.selected.some(r=>!r.object_id.trim())) ? '请在「核对样本与实物编号」中补全编号或取消勾选，最多 256 条。' :
    !targetsOnly.length ? '没有可处理的目标图，已选参考图不参与分割。' :
    targetsOnly.some(r=>!['new','pending'].includes(catalog.states[r.id])) ? '所选图片已有核查进度或无法复用轮廓，请改选剩余图片或自定义范围。' :
    targetsOnly.length!==included.length ? '存在混合目录、未关联图片或目录层级不一致，请核对范围。' : '';
  const representative = included.includes(id)?id:included[0];
  const trialKey = JSON.stringify([projectId,representative,version,plan,singleObject,radius,minimum,
    fromSamples && samples.selected.map(r=>[r.key,r.revision,r.object_id]),samples.crossAcquisition]);
  const preview = trial?.key===trialKey ? trial.row : undefined;
  useEffect(()=>{
    if(!targetBrush || targetBrush.cube_id!==id)return;
    configured.current=true;setSource('folder_spectral');setModelId('');setMapping({});
    setChoice(undefined);setMaterial('brush');setExpanded(true);setShowResults(false);setEditingScheme(false);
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
  const inlineSamples = auto && source==='project' && !modelId && samples.selected.length>0 &&
    samples.selected.every(row => row.object_id.trim()) && samples.selected.length<=256 &&
    included.every(key=>['new','pending'].includes(catalog?.states[key]??''));
  const start = (resegment = false, reference_id?:string, targets?:string[]) => {
    if (targets && (!targets.length || targets.some(key=>!processing.has(key)))) {
      setError('核查范围已变化，请重新选择本次目标。');
      return;
    }
    if (materialMode && (resegment || combinedIssue || targets || modelId)) return;
    if ((plan && resegment) || (auto && editingScheme)) return;
    if (locked || missingArchive || level === 'L0' || overLimit || !included.length || (method === 'sam' && !view)) return;
    if (resegment && (!included.includes(id) || !window.confirm(
      '重新分割当前图片将开启新一轮核查，原拒绝和拆分不会带入新一轮。已有草稿保留，可放弃新一轮返回。继续吗？'))) return;
    if (method === 'sam' && !mapped) {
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
      if(materialMode && (fromSamples || independent)) {
        reference_id = await freezeSamples(id,samples,included,combined?'purify':false,undefined,!fromSamples);
        if(fromSamples && !reference_id)throw new Error('缺少合格的人工前景参考，请改用内部取样。');
      }
      if(!resegment && folderMode && !mapped) {
        if(!folder.plan || !folder.request || folder.error)throw new Error('请重新核对目录对应关系');
        if (materialMode && folder.request.mode!=='folder_spectral') throw new Error('请重新核对目录关联。');
        const receipt = await annotations.importTreeApply({...folder.request,preview_token:folder.plan.preview_token});
        folder_batch = receipt.batch_id;
        setAttached(true);
        if (!folder_batch || (materialMode && receipt.authorized!==included.length)) throw new Error('目录关联范围不一致，请重新核对。');
        await onFolderLabels?.();
      }
      if(!materialMode && !resegment && inlineSamples && !reference_id) reference_id=await freezeSamples(id,samples,included,samEdges,angleLimit);
      const result = await preparation.start(id, { request_id: crypto.randomUUID(),
        ...((folder_batch || mapped) && singleObject ? {single_object:true} : {}),
        ...(plan ? {scheme:materialMode ? withSource(plan,'folder_spectral') : plan} : {}),
        ...(materialMode ? {mode:mapped || projectCheck || standalone?'expected' as const:'folder_spectral' as const,
          material_check:!checkMaterial?'off' as const:independent?'independent' as const:'check' as const} : {}),
        cube_ids: targets ?? (resegment ? [id] : included), method, ...(folder_batch ? {folder_batch} : {}),
        ...(method === 'sam' && view ? { sam: { ...(reference_id ? {reference_id} : {}), ...(resegment ? {resegment:true} : {}),
          revision: 0, view, model_id: modelId || null, class_mapping: modelId ? mapping : {},
          edge_trim_radius: radius, points_per_side: density, min_pixels: minimum } } : {}) });
      setAttached(false);
      return result;
    }, true);
  };
  const hasReceipt=!!job?.job_ref;
  const resultsVisible=hasReceipt && (running || following || showResults || level==='L0');
  const resultAlerts=job?.items.filter(r=>r.status!=='ready' || r.statistics?.material?.automatic_blocked || r.statistics?.material?.conflict || r.statistics?.material?.unverified || r.statistics?.subject?.bright_edge || r.statistics?.purification?.skipped.length).length??0;
  const canStart = !locked && !(auto && editingScheme) && !missingArchive && !overLimit && !!included.length && !combinedIssue &&
    (!auto || (!!view && !unmapped && (!folderMode || mapped || (!!folder.plan && !folder.error))));
  const setArchive = (value: string) => {
    setModelId(value);
    setMapping(defaultClassMapping(models.find(m => m.id === value)));
    configured.current = true;
  };
  const archiveOptions = models.map(m => <option key={m.id} value={'model:'+m.id}>{m.name}</option>);
  const prepare = () => {
    if (!canStart) return;
    if (!auto || source === 'direct' || folderMode || inlineSamples || materialMode) start();
    else if (source === 'standard') setStandard('choose');
    else { setStandard(undefined); setReferencesOpen(true); }
  };
  const action = !auto ? '提前生成超像素' : source === 'project' && !inlineSamples && !materialMode ? '核对人工样本' :
    source === 'standard' ? '打开外部标准光谱库' :
    (materialMode ? (fromSamples && samples.fresh.length ? '授权并开始自动标注' : '开始自动标注') :
      inlineSamples && samples.fresh.length ? '授权并标注' : compact && scope==='current' ? '更新区域与推荐' : '开始自动标注') +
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
      本次处理 {included.length} 张{Array.from(skipCounts,([name,n])=>' · '+name+' '+n+' 张')}
      {!included.length && '。没有可处理的图片，请调整范围或查看最近结果。'}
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
      <details><summary>类别来源 · {mapped?'预期映射':folderMode?'文件夹':model?.name??(projectCheck?'项目样本':source==='standard'?'外部标准库':'手动指定')}</summary>
      <label className="ap-field"><span>类别来源</span><select aria-label="类别来源" disabled={locked}
        value={combined?'folder':source === 'direct' && modelId ? 'model:'+modelId : source}
        onChange={e => {
          const value = e.target.value;
          setEditingScheme(false);
          if (value === 'project' || value === 'standard') setSource(value);
          else { setSource(value==='folder'||value==='folder_spectral'?value:'direct'); setArchive(value.startsWith('model:') ? value.slice(6) : ''); }
        }}>
        {missingArchive && <option value={'model:'+modelId} disabled>原归档不可用</option>}
        <option value="folder">{catalog?.expectedOnly?'已确认的预期映射':catalog?.folder?'按文件夹名称（推荐）':'按文件夹名称'}</option>
        <option value="project">人工标注样本{suggested==='project'?'（推荐）':''}</option>
        <option value="standard">外部标准光谱库</option>
        {!!models.length && <optgroup label="归档分类模型">{archiveOptions}</optgroup>}
        <option value="direct">仅分割，手动指定类别</option>
      </select></label>
      </details>
      {catalog?.expectedOnly && <p className="annotation-hint">已设置预期类别，仅供核对。待核对图片仍可分割和人工指定类别。</p>}
      {folderMode && !mapped && !loadingCatalog && !!included.length && <FolderOptions folder={folder} labels={labels} locked={locked}/>}
      {folderMode && !mapped && !loadingCatalog && !included.length && !!selected.length && <p className="annotation-warning">当前范围没有可按目录赋类的图片，请调整范围或类别来源。</p>}
      {(folderMode || projectCheck || standalone) && <>
        <label className="ap-check"><input type="checkbox" disabled={locked} checked={checkMaterial}
          onChange={e=>{setCheckChoice({scope:basisKey,enabled:e.target.checked});setIndependentScope('');}}/> 材质核对</label>
        <small>仅在按材质分类时开启。没有预期类别时也可查找多材质，需人工指定类别。</small>
        {checkMaterial && <>
          {!samples.ready && <p className="annotation-hint">可以先生成物体轮廓和目录建议。补充参考样本后，可进一步检测疑似错放和多材质。</p>}
          {!!samples.selected.length && <small>已授权 {new Set(samples.selected.map(r=>r.object_group||r.object_id)).size} 件参考实物 · 可比较类别以本轮校准为准</small>}
          {!!uncovered.length && <small>参考不足或未覆盖 · {uncovered.join('、')}</small>}
          <SampleOptions samples={samples} locked={locked}/>
          <button type="button" className="aw-link" disabled={locked} onClick={()=>{setStandard(undefined);setReferencesOpen(true);}}>补充参考样本与管理授权</button>
          {!!samples.selected.length && <label><input type="checkbox" disabled={locked} checked={independent}
            onChange={e=>setIndependentScope(e.target.checked?isolationKey:'')}/> 确认实物编号真实，待处理图片中没有参考实物的重复采集</label>}
          {!!samples.selected.length && !independent && <small>未确认实物独立性时，只生成待核查轮廓。</small>}
        </>}
        {materialMode && !checkMaterial && <small>未核验 · 已关闭。轮廓生成后请人工指定类别。</small>}
        {combinedIssue && <p className="annotation-warning" role="alert">{combinedIssue}</p>}
      </>}
      <details><summary>高级设置 · 样本、模型与轮廓方案</summary>
      {source==='project' && !checkMaterial && <>
        {!plan && <label><input type="checkbox" disabled={locked} checked={refineEdges} onChange={e=>setRefineEdges(e.target.checked)}/>
          用超像素和样本光谱修整 SAM 边缘</label>}
        {!modelId && <label>光谱角上限<select aria-label="光谱角上限" disabled={locked} value={angleLimit} onChange={e=>setAngleLimit(Number(e.target.value))}>
          {[5,8,10,12,15,20,25,30].map(n=><option key={n} value={n}>{n}°{n===15?'（默认）':''}</option>)}
          <option value={0}>按样本校准上限</option>
        </select></label>}
        <small>未通过质量核验的样本会被跳过，光谱角超限的区域需人工核查。</small>
      </>}
      {projectCheck && !checkMaterial && <SampleOptions samples={samples} locked={locked}/>}
      {(source==='project'||source==='standard') && (models.length > 0 || missingArchive) && <label>联合模型
        <select disabled={locked} value={modelId ? 'model:'+modelId : ''} onChange={e=>setArchive(e.target.value.slice(6))}>
          {missingArchive && <option value={'model:'+modelId} disabled>原归档不可用</option>}
          <option value="">不使用归档模型</option>{archiveOptions}
        </select>
      </label>}
      {model?.classes.map(c => <label key={c.id}>{c.name}<select value={labels.some(l=>l.id===mapping[c.id]) ? mapping[c.id] : ''} disabled={locked}
        onChange={e => setMapping(previous => ({ ...previous, [c.id]: e.target.value }))}>
        <option value="">请选择项目标签</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}</select></label>)}
    {projectCheck && !checkMaterial && (inlineSamples || !included.length) && <button className="aw-link" disabled={locked}
      onClick={()=>{setStandard(undefined);setReferencesOpen(true);}}>管理样本与授权</button>}
      {source==='standard' && <small>下一步选择标准库，并用本机样本验证。</small>}
      {projectId && <SchemePicker key={projectId} id={id} project={projectId} ids={included} records={records}
        active={combined?undefined:plan} previous={job?.scheme} locked={locked} source={assignment}
        single={folderMode && singleObject} refs={!!samples.selected.length} radius={radius} minimum={minimum}
        open={editingScheme} setOpen={setEditingScheme}
        purify={()=>{
          setChoice(undefined);setSource('folder_spectral');setMaterial('interior');
        }}
        apply={value=>{
          if(combined)setSource('folder');
          if(folderMode && value?.recommended_single!=null)setSingleObject(value.recommended_single);
          setChoice(value?{project:projectId,plan:value}:undefined);
        }}/>}
      {combined && <>
        <label className="ap-field"><span>光谱参考</span><select value={material} disabled={locked}
          onChange={e=>setMaterial(e.target.value as PurificationSource)}>
          <option value="interior">自动内部取样</option>
          <option value="samples">已保存的人工前景</option>
          {drawTarget && <option value="brush">目标笔画 · 仅本图</option>}
        </select></label>
        <small className="ap-caption">{fromSamples?'修边共用所选前景谱。参考图不参与分割。':
          fromBrush?'只取本图笔画与候选重合的部分。':'逐个候选在内部取样，适合主体位于轮廓深处的图像。'}提纯只调整轮廓，材质核对使用提纯前的区域。</small>
        {fromSamples && !checkMaterial && <SampleOptions samples={samples} locked={locked} purify/>}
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
          <small>左侧 SAM {preview.purification?.before} px → 右侧提纯 {preview.pixels} px · {preview.count} 个候选</small>
          {preview.purification?.skipped.map(reason=><p key={reason} className="annotation-warning">保留 SAM 轮廓 · {reason}</p>)}
        </div>}
      </div>}
      </details>
      </div>
    </>}
    {overLimit && <p className="annotation-warning">每批最多 1000 张，请缩小范围。</p>}
    {!!oversized.length && <details className="annotation-warning"><summary>超出自动标注尺寸限制，将跳过 {oversized.length} 张</summary>
      {oversized.map(r=><p key={r.id}>{r.display_name || ('dataset' in r ? r.dataset.name : r.id)}</p>)}</details>}
    {folderMode && !mapped && !combined && selected.length>included.length && scope!=='remaining' && <p className="annotation-hint">仅处理可安全赋类的 {included.length} 张，已有标注和核查进度保留。</p>}
    {attached && !working && <p className="annotation-hint">目录关联已保存，可在数据页撤销。组合模式重试会复用仍有效的相同关联。</p>}
    <div className="aw-secondary">
      {auto && <details><summary>高级设置 · 分割参数与评估</summary>
        <div className="annotation-auto-controls">
          <label>去边宽度<select value={radius} disabled={locked} onChange={e => setRadius(Number(e.target.value))}>
            {[0,1,2,3,5,10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
          {(!plan || combined) && <label>搜索密度<select value={density} disabled={locked} onChange={e => setDensity(Number(e.target.value) as 8 | 16)}>
            <option value={8}>自动 · 未检出时细搜</option><option value={16}>细致搜索</option></select></label>}
          <label>最小区域<select value={minimum} disabled={locked} onChange={e => setMinimum(Number(e.target.value))}>
            {[4,16,64,256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
        </div>
        {plan && !combined ? <p className="annotation-hint">光谱指数使用方案中的波段，不受画布拉伸影响。重新准备只更新未核查候选。</p> : <>
          <p className="annotation-hint">{overview ? '使用首张图片的自动伪彩波段和拉伸设置。' : '沿用画布波段与拉伸设置。'}最长边 4096，最多 100 万像素。更换模型后可更新未核查的推荐。</p>
          {!materialMode && <><p className="annotation-hint">重新分割会开启新一轮核查，不带入已有参考谱。</p>
          <button disabled={locked || editingScheme || missingArchive || overLimit || !view || !included.includes(id) || !!unmapped}
            onClick={()=>start(true)}>重新分割本图</button></>}
          <button className="aw-link" disabled={locked} onClick={()=>setEvaluating(true)}>物体评估</button>
        </>}
      </details>}
    </div>
    <div className="ap-footer">
    <button className="annotation-primary aw-start-button" disabled={!canStart} onClick={prepare}>{working && !running ? '正在准备…' : action}</button>
      {auto && <small>核对后可在标注总览批量保存，或在单图中逐张保存</small>}
    </div>
  </div>;
  const tabs = !following && !running && hasReceipt && level!=='L0' && <div className="ap-switch" role="group" aria-label="切换批量任务视图">
    <button type="button" aria-pressed={!resultsVisible} onClick={()=>setShowResults(false)}>标注设置</button>
    <button type="button" aria-pressed={resultsVisible} disabled={working || editingScheme} onClick={()=>setShowResults(true)}>
      最近结果 · {job?.total??0}{!!resultAlerts && <span className="ap-alert-count">{resultAlerts} 项原始提示</span>}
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
    {referencesOpen && level==='L2' && <ReferenceDialog manageOnly={folderMode || materialMode} key={JSON.stringify([projectId,id,included,modelId,mapping])}
      crossAcquisition={samples.crossAcquisition} setCrossAcquisition={samples.setCrossAcquisition}
      id={id} labels={labels} targets={includedRows.map(r=>({id:r.id,name:r.display_name || ('dataset' in r?r.dataset.name:r.id)}))}
      standard={standard} refineEdges={samEdges} contourName={plan?.name} angleLimit={modelId ? undefined : angleLimit} archive={model?.name} locked={locked} close={()=>{setReferencesOpen(false);refresh();onReferencesChanged?.();}}
      start={(token,ids)=>{setReferencesOpen(false);start(false,token,ids);}}/>}
    {compact && !running && !following && level!=='L0'
      ? <details className="ap-compact" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}>
          <summary>{auto?'批量标注设置与结果':'批量准备与评估'}{!expanded && !!resultAlerts && <span className="ap-alert-count">{resultAlerts} 项原始提示</span>}</summary>
          {tabs}
          {!resultsVisible && settings}
          {resultsVisible && results()}
        </details>
      : <>{tabs}{resultsVisible ? results() : !following && settings}</>}
    {(error || progressError) && <p className="annotation-error" role="alert">{error || progressError}
      {progressError && !error && <button disabled={working} onClick={() => { void perform(() => preparation.read(id)); }}>重新读取任务</button>}</p>}
    {(error || progressError)?.includes('有效光谱不足') && <p className="annotation-hint" role="note">请在上方「核对样本与实物编号」里取消勾选提示的样本区域，或重新勾画该区域（只框物体主体，避开暗背景与过曝像素）并确认保存后再试。</p>}
  </section>;
}
