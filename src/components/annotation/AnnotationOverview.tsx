import { memo, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPreviewQueue } from '../datasets/thumbnails.ts';
import type { CatalogRecord, DatasetTransport, Preview } from '../datasets/types.ts';
import { oversizedImage } from './QuickAnnotation.tsx';
import { annotations } from './api.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';
import { orderedLabels } from './working.ts';
import { DEFAULT_LUT } from './display/display.ts';
import { Icon, Sheet } from './WorkbenchControls.tsx';
import BatchPreparation from './BatchPreparation.tsx';
import SaveDialog from './SaveDialog.tsx';
import ProjectLabels from './ProjectLabels.tsx';
import { preparationRunning, type PreparationJob } from './preparation-api.ts';
import { createCardLoader, statuses, riskNames, type CardLoader, type CardOverlay, type Status, type Summary, type ReviewQueue } from './overview.ts';
import { useAnnotationOverview } from './useAnnotationOverview.ts';
import './annotation.css';
import './annotation-skin.css';
import './workspace.css';
import './overview.css';

type Props = {
  autoSetup?:boolean;
  records: CatalogRecord[]; datasets: DatasetTransport; detail?: string; disabled: boolean;
  projectId: string; projects: {id:string; name:string}[]; switchDisabled: boolean;
  versions: Record<string, number>; restricted: boolean;
  catalogError?: string | null; onReload():void;
  onProject(id:string):void; onOpen(id:string):void; onData():void; onGuard(value:boolean):void;
  onReviewQueue(value:ReviewQueue):void;
  onSaved(ids:string[]):void;
};
type Card = {
  record: CatalogRecord; directory: string; path:string; folder: Summary['folder']; summary?: Summary;
  status?: Status; error?: string;
};
const collator = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });
function groupKey(card: Card) {
  if (card.folder) return card.folder.id;
  if (card.status === 'read_only') return 'historical';
  if (oversizedImage(card.record)) return 'oversized';
  return card.summary?.mixed ? 'mixed' : 'unlinked';
}
const groupTitles: Record<string,string> = {
  historical: '历史只读', oversized: '超出自动标注尺寸', mixed: '混合目录', unlinked: '未关联目录类别',
};
const png = 'data:image/png;base64,';

const Picture = memo(function Picture({ card, loader, disabled, open }: {
  card: Card; loader: CardLoader; disabled: boolean; open(id:string):void;
}) {
  const {record, directory, summary, status, folder} = card;
  const ref = useRef<HTMLButtonElement>(null);
  const [visible, setVisible] = useState(false);
  const [base, setBase] = useState<Preview>();
  const [overlay, setOverlay] = useState<CardOverlay>();
  const [baseError, setBaseError] = useState('');
  const [maskError, setMaskError] = useState('');
  useEffect(() => {
    if (record.available) return loader.observe(ref.current!, setVisible);
    setVisible(false);
  }, [loader, record.available]);
  useEffect(() => {
    setBase(undefined); setBaseError('');
    if (visible && record.available) return loader.base(record.id, record.source_path, setBase,
      e => setBaseError(describeAnnotationError(e)), record.shape[2]);
  }, [visible, loader, record.id, record.source_path, record.available, record.shape[2]]);
  useEffect(() => {
    setOverlay(undefined); setMaskError('');
    if (visible && record.available && summary?.overlay && status !== 'processing') {
      return loader.overlay(summary, setOverlay, e => setMaskError(describeAnnotationError(e)));
    }
  }, [visible, loader, summary, status, record.available]);
  const current = overlay?.stamp === summary?.stamp && overlay?.revision === summary?.revision ? overlay : undefined;
  const pending = current?.pending ?? summary?.pending;
  const error = baseError || maskError || card.error || current?.issue;
  return <button type="button" ref={ref} className="ao-card" disabled={disabled || !record.available} onClick={() => open(record.id)}
    title={[record.source_path, error].filter(Boolean).join('\n')}>
    <span className="ao-image">
      {base && <img src={png+base.png_base64} alt="" decoding="async"/>}
      {base && current && <img src={png+current.png_base64} alt="" decoding="async"/>}
      {!base && <small>{baseError || !record.available ? '底图不可用' : '载入伪彩图…'}</small>}
      <span className="ao-status" data-status={status}>{status ? statuses[status] : '读取中'}
        {status === 'pending' && (pending ? ' '+pending : ' · 整图')}</span>
    </span>
    <strong>{record.display_name}</strong>
    <span className="ao-location" title={summary?.reason}>{summary?.risk && status===summary.status ? riskNames[summary.risk]+' · ' : ''}
      {summary?.deferred && '稍后 · '}{directory} · {folder?.name ?? groupTitles[groupKey(card)]}</span>
    <span className="ao-counts">
      {current?.legend.map(item => <span key={item.color+item.name}>
        <i style={{backgroundColor:item.color}}/>{item.name} × {item.count}
      </span>)}
      {error && <small className="ao-error">{error}</small>}
      {!error && !current?.legend.length && <small>{status === 'processing' ? '批量准备中' :
        summary?.overlay && !current ? '读取区域…' : '暂无区域'}</small>}
    </span>
  </button>;
}, (a,b) => a.loader === b.loader && a.disabled === b.disabled && a.open === b.open &&
  a.card.record === b.card.record && a.card.summary === b.card.summary && a.card.status === b.card.status &&
  a.card.folder === b.card.folder && a.card.error === b.card.error);

function PreparationSheet({ records, loader, projectId, onClose, onJob, onOpen, onGuard, invalidate }: {
  records: CatalogRecord[]; loader: CardLoader; projectId: string; onClose():void;
  onJob(job:PreparationJob):void; onOpen(id:string):void; onGuard(value:boolean):void; invalidate():void;
}) {
  const anchor = records[0];
  const [view, setView] = useState<SamView | null>(null);
  const [labels, setLabels] = useState<Label[]>();
  const [error, setError] = useState('');
  const [starting, setStarting] = useState(false);
  const guard = useRef(onGuard);
  guard.current = onGuard;
  useEffect(() => () => guard.current(false), []);
  useEffect(() => {
    let live = true;
    setView(null); setError('');
    const fail = (e:unknown) => { if (live) setError(describeAnnotationError(e)); };
    void annotations.labels(projectId).then(tree => { if (live) setLabels(orderedLabels(tree)); }, fail);
    const cancel = loader.base(anchor.id, anchor.source_path, image => {
      if (image.bands) setView({bands:image.bands, stretch:'auto', ...DEFAULT_LUT});
      else setError('批量自动标注需要三个不同的有效波段，可打开图片查看单波段。');
    }, fail, anchor.shape[2]);
    return () => { live = false; cancel(); };
  }, [anchor, loader, projectId]);
  return <Sheet title="自动标注" close={() => { if (!starting) onClose(); }}>
    {error && <p role="alert">{error}</p>}
    {!labels && !error && <p role="status">正在读取项目标签…</p>}
    {labels && <BatchPreparation overview id={anchor.id} records={records} projectId={projectId} labels={labels}
      level="L2" view={view} disabled={!!error || !view} blocked={false}
      onStarting={value => {setStarting(value); onGuard(value);}}
      onFolderLabels={async () => {
        invalidate();
        setLabels(orderedLabels(await annotations.labels(projectId)));
      }}
      onReferencesChanged={invalidate} onJob={onJob} onNavigate={id => { onClose(); onOpen(id); }}/>}
  </Sheet>;
}

export default function AnnotationOverview({autoSetup,records, datasets, detail, disabled, projectId, projects, switchDisabled,
    versions, restricted, onProject, onOpen, onData, onGuard, onSaved, onReviewQueue, catalogError, onReload}: Props) {
  const [refresh, setRefresh] = useState(0);
  const [batch, setBatch] = useState<CatalogRecord[]>();
  const [saveScope, setSaveScope] = useState<{images:{id:string; name:string}[]; batchRef?:string}>();
  const [saveNotice, setSaveNotice] = useState('');
  const savedCount = useRef(0);
  const guard = useRef(onGuard);
  guard.current = onGuard;
  useLayoutEffect(() => {
    if (!saveScope) return;
    guard.current(true);
    return () => guard.current(false);
  }, [saveScope]);
  const [flat, setFlat] = useState(false);
  const [status, setStatus] = useState('');
  const [category, setCategory] = useState('');
  const [search, setSearch] = useState('');
  const [scope, setScope] = useState('all');
  const [sort, setSort] = useState('priority');
  const [risk,setRisk] = useState('');
  const [directoryFilter,setDirectoryFilter]=useState('');
  const [collapsed, setCollapsed] = useState(new Set<string>());
  const scroll = useRef<HTMLDivElement>(null);
  const scrollTop = useRef(0);
  // Direct navigation into a task need not build a hidden gallery. After
  // its first visit keep the DOM and scroll position across edits.
  const [visited, setVisited] = useState(!detail);
  const mountGrid = visited || !detail;
  useLayoutEffect(() => {
    if (!detail && scroll.current) {
      setVisited(true);
      scroll.current.scrollTop = scrollTop.current;
    }
    if (detail) { setBatch(undefined); setSaveScope(undefined); setSaveNotice(''); }
  }, [detail]);
  const ids = useMemo(() => records.map(r => r.id), [records]);
  const enqueue = useMemo(() => createPreviewQueue(), []);
  const loader = useMemo(() => createCardLoader(datasets, enqueue), [datasets, enqueue, refresh]);
  const { rows, job, receive, loading, error } = useAnnotationOverview(ids, detail, !!batch || !!saveScope, versions, refresh, records);
  const running = preparationRunning(job);
  const openRef = useRef(onOpen);
  openRef.current = onOpen;
  const open = useMemo(() => (id:string) => openRef.current(id), []);
  const typed = search.trim().toLocaleLowerCase();
  const query = useDeferredValue(typed);
  const searching = query !== typed;
  useEffect(() => {
    scrollTop.current = 0;
    scroll.current?.scrollTo(0, 0);
  }, [status, category, scope, query, sort, flat, risk, directoryFilter]);
  const cards = useMemo(() => {
    // Keep the filtered review queue live even on a direct workbench entry.
    const tasks = new Map(job?.items.map(item => [item.cube_id, item]));
    const items: Card[] = [];
    for (const record of records) {
      const summary = rows.get(record.id);
      const task = tasks.get(record.id);
      const directory = summary?.directory ?? '读取中';
      const folder = summary?.folder ?? null;
      if (scope === 'batch' && !task) continue;
      const available = summary?.available ?? record.available;
      const issue = !available ? '源文件不可用 · '+(summary?.availability_reason ?? record.availability_reason ?? '请在数据页重新定位')
        : summary?.error || (summary?.status==='failed' ? task?.error?.detail ?? job?.error?.detail : undefined);
      items.push({record: available===record.available ? record : {...record,available},
        directory, path:summary?.directory_ref ?? '', folder, summary, status:summary?.status, error:issue});
    }
    return items;
  }, [records, rows, job, scope]);
  const paths = useMemo(()=>{
    const names = new Map(cards.filter(card=>card.path).map(card=>[card.path,card.directory]));
    const used = new Set<string>(), repeated = new Set<string>();
    for(const name of names.values()){
      if(used.has(name))repeated.add(name);
      used.add(name);
    }
    return Array.from(names,([path,name])=>[path,repeated.has(name)?name+' · '+path.slice(0,9):name] as const);
  },[cards]);
  const categories = useMemo(() => new Map(cards.map(card =>
    [groupKey(card), card.folder?.name ?? groupTitles[groupKey(card)]])), [cards]);
  const filtered = useMemo(() => {
    const result = cards.filter(card => (!status || card.status === status ||
        status==='unavailable' && !card.record.available) &&
      (!directoryFilter || card.path===directoryFilter) &&
      (!category || groupKey(card) === category) &&
      (!query || [card.record.display_name, card.directory, card.folder?.name].join(' ').toLocaleLowerCase().includes(query)));
    if(sort==='priority') result.sort((a,b)=>(a.summary?.priority??99)-(b.summary?.priority??99));
    if (sort === 'name') result.sort((a,b) => collator.compare(a.record.display_name,b.record.display_name));
    if (sort === 'pending') result.sort((a,b) => (b.summary?.pending ?? 0) - (a.summary?.pending ?? 0));
    return result;
  }, [cards, query, status, category, sort, directoryFilter]);
  const filters = useMemo(()=>Object.entries({'':'全部',review:'待核查',...riskNames,saved:'已保存'}).map(([key,name])=>{
    const items = !key ? filtered : filtered.filter(c=> key==='saved' ? c.status==='saved' :
      c.status===c.summary?.status && (key==='review' ? c.summary?.needs_review : c.summary?.risk===key));
    return {key,name,items};
  }),[filtered]);
  const matches = filters.find(f=>f.key===risk)!.items;
  const unavailable = matches.filter(card=>!card.record.available).length;
  const queue = useMemo(()=>{
    const pending = matches.filter(c=>c.record.available && c.summary?.needs_review && c.status===c.summary.status);
    const index = pending.findIndex(c=>c.record.id===detail);
    // Rotate ties after the current picture. Deferred items keep their lower priority.
    return pending.slice(index+1).concat(pending.slice(0,index+1))
      .sort((a,b)=>a.summary!.priority-b.summary!.priority).map(c=>c.record.id);
  },[matches,detail]);
  const updating = loading || searching || !!error || cards.some(c=>!c.summary);
  const narrowed = !!(status || category || query || directoryFilter || risk || scope==='batch');
  useLayoutEffect(()=>onReviewQueue({ids:queue,scope:matches.filter(c=>c.record.available).map(c=>c.record.id),
    loading:updating,filtered:narrowed,receive}),[onReviewQueue,queue,matches,updating,narrowed,receive]);
  const targets = useMemo(() => matches.filter(card => card.record.available).map(card => card.record), [matches]);
  // Freeze the visible scope on open. Successful receipts refresh the gallery
  // without removing rows from an in-progress retry.
  const pendingSave = useMemo(() => {
    const ready = new Map(job?.method === 'sam' ? job.items.filter(item => item.status === 'ready' && item.auto_job_ref)
      .map(item => [item.cube_id, item.auto_job_ref]) : []);
    const inBatch = (card: Card) => !!card.summary?.job_ref && ready.get(card.record.id) === card.summary.job_ref;
    const pending = matches.filter(card => card.record.available && ['pending','checked','whole','draft','legacy','stale'].includes(card.status??'')
      && (scope !== 'batch' || job?.method !== 'sam' || inBatch(card)));
    return {
      images: pending.map(({record}) => ({id:record.id, name:record.display_name})),
      batchRef: pending.every(inBatch) ? job?.job_ref ?? undefined : undefined,
    };
  }, [matches, job, scope]);
  const grid = useMemo(() => {
    if(!mountGrid)return null;
    const groups = new Map<string, Card[]>();
    for (const card of matches) {
      const key = flat ? 'all' : groupKey(card);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key)!.push(card);
    }
    return Array.from(groups, ([key, items]) => {
      const folded = collapsed.has(key);
      const count = (state:Status) => items.filter(c=>c.status === state).length;
      return <section key={key} className="ao-group">
        {!flat && <button className="ao-heading" aria-expanded={!folded} onClick={()=>setCollapsed(old=>{
          const next = new Set(old);
          if (folded) next.delete(key); else next.add(key);
          return next;
        })}>
          <Icon name={folded ? 'next' : 'down'}/>
          <i style={{backgroundColor:items[0].folder?.color ?? '#94a3b8'}}/>
          <strong>{categories.get(key)}</strong><span>{items.length} 张</span>
          <span>待核查 {items.filter(c=>c.summary?.needs_review && c.status===c.summary.status).length}</span><span>已保存 {count('saved')}</span>
          <span>未检出 {count('empty')}</span><span>失败 {count('failed')}</span>
        </button>}
        {!folded && key === 'oversized' && <p>超出自动标注尺寸限制，可打开图片手动标注。</p>}
        {!folded && key === 'unlinked' && <p>尚未关联目录类别，可在数据页核对关联或打开图片选择整图类别。</p>}
        {!folded && key === 'mixed' && <p>混合目录会跳过自动赋类。可打开图片，核对后手动选择整图类别。</p>}
        {!folded && <div className="ao-grid">{items.map(card=>
          <Picture key={card.record.id} card={card} loader={loader} disabled={disabled} open={open}/>)}</div>}
      </section>;
    });
  }, [matches, flat, categories, collapsed, loader, disabled, open, mountGrid]);
  const initialSetup=useRef(autoSetup);
  useEffect(()=>{
    if(initialSetup.current&&!disabled&&!updating&&targets.length){
      initialSetup.current=false;
      setBatch(targets);
    }
  },[disabled,updating,targets]);
  const invalidate = () => setRefresh(n => n+1);
  return <section className="annotation-workbench ui-page aw-workspace ao-overview" aria-label="标注总览"
    style={detail ? {display:'none'} : undefined}>
    <div className="ao-tools">
      <header>
        <h2>标注总览</h2><span>{matches.length} / {records.length} 张</span>
        <select aria-label="项目" disabled={switchDisabled} value={projectId} onChange={e=>onProject(e.target.value)}>
          {!projectId && <option value="" disabled>请选择项目</option>}
          {projects.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <select aria-label="图片范围" value={scope} onChange={e=>setScope(e.target.value)}>
          <option value="all">{restricted ? '当前任务范围' : '项目全部图片'}</option>
          <option value="batch" disabled={!job?.job_ref}>最近批次</option>
        </select>
        <button className="ao-refresh" onClick={()=>{invalidate();onReload();}} disabled={disabled && !catalogError}>刷新</button>
        <button disabled={disabled || updating || running || !pendingSave.images.length}
          title="核对当前筛选范围内待核对和已核查待保存的图片"
          onClick={()=>{savedCount.current=0; setSaveNotice(''); setSaveScope(pendingSave);}}>
          <Icon name="save"/>批量保存{pendingSave.images.length > 0 && ' · '+pendingSave.images.length+' 张'}
        </button>
        <button className="annotation-primary" disabled={disabled || updating || !targets.length}
          onClick={()=>{setSaveNotice(''); setBatch(targets);}}>
          {running ? '查看批量进度' : '开始自动标注'}</button>
      </header>
      <div className="ao-filters" aria-label="图片级核查统计">
        {filters.map(f=><button key={f.key} aria-pressed={risk===f.key} onClick={()=>setRisk(f.key)}>
          {f.name} {f.items.length}</button>)}
        <button disabled={disabled||updating||!queue.length} onClick={()=>open(queue[0])}>下一张待核查</button>
        {!updating && !queue.length && <small>当前筛选下没有待核查图片</small>}
      </div>
      <div className="ao-filters">
        <select aria-label="文件夹" value={directoryFilter} onChange={e=>setDirectoryFilter(e.target.value)}>
          <option value="">全部文件夹</option>
          {directoryFilter && !paths.some(([path])=>path===directoryFilter) && <option value={directoryFilter}>所选目录（0）</option>}
          {paths.map(([path,name])=><option key={path} value={path}>{name}</option>)}
        </select>
        <input type="search" aria-label="搜索图片或文件夹" placeholder="搜索图片、文件夹或类别" value={search} onChange={e=>setSearch(e.target.value)}/>
        <select aria-label="标注状态" value={status} onChange={e=>setStatus(e.target.value)}>
          <option value="">全部状态</option>
          <option value="unavailable">源文件不可用</option>
          {Object.entries(statuses).map(([key,name])=><option key={key} value={key}>{name}</option>)}
        </select>
        <select aria-label="文件夹类别" value={category} onChange={e=>setCategory(e.target.value)}>
          <option value="">全部文件夹类别</option>
          {category && !categories.has(category) && <option value={category}>所选类别（0）</option>}
          {Array.from(categories, ([key,name])=><option key={key} value={key}>{name}</option>)}
        </select>
        <select aria-label="排序" value={sort} onChange={e=>setSort(e.target.value)}>
          <option value="priority">异常优先</option><option value="original">目录顺序</option><option value="name">图片名称</option><option value="pending">待核对数优先</option>
        </select>
        <div className="ao-toggle">
          <button aria-pressed={!flat} onClick={()=>setFlat(false)}>按类别分组</button>
          <button aria-pressed={flat} onClick={()=>setFlat(true)}>平铺</button>
        </div>
      </div>
      {running && job && <div className="ao-progress" role="status">
        <progress value={job.processed_count ?? 0} max={job.total || 1}/>正在准备 {job.processed_count ?? 0} / {job.total} 张
      </div>}
      {loading && <small role="status">正在更新标注状态…</small>}
      {saveNotice && <small role="status">{saveNotice}</small>}
      {unavailable > 0 && <small>{unavailable} 张源文件不可用，已从自动标注中排除。<button onClick={onData}>前往数据页</button></small>}
      {(catalogError || error) && <div role="alert" className="ao-error">{catalogError || error}</div>}
    </div>
    <div className="ao-scroll" ref={scroll} aria-busy={searching} inert={searching}
      onScroll={e=>{if (!detail) scrollTop.current=e.currentTarget.scrollTop;}}>
      {grid}
      {!records.length && !restricted && !disabled ? <ProjectLabels records={records} onOpenData={onData} /> :
      !matches.length && !loading && <div className="ao-empty">{records.length ?
        <><p>当前筛选下没有图片</p><button onClick={()=>{setScope('all');setSearch('');setCategory('');setStatus('');setRisk('');setDirectoryFilter('');}}>清除筛选</button></> :
        <><p>当前范围没有可用图片</p><button onClick={onData}>前往数据页</button></>}</div>}
    </div>
    {saveScope && !detail && <SaveDialog id={saveScope.images[0].id} intent="batch" images={saveScope.images}
      initialIds={saveScope.images.slice(0,1000).map(image=>image.id)} batchRef={saveScope.batchRef}
      note="" includeContours disabled={disabled} cancel={()=>setSaveScope(undefined)}
      complete={async (results, done)=>{
        const saved = results.filter(row=>row.saved).map(row=>row.cube_id);
        onSaved(saved);
        savedCount.current += saved.length;
        const exportFailed=results.filter(row=>row.saved && !row.saved.export.ok).length;
        setSaveNotice('本次已保存 '+savedCount.current+' 张'+(exportFailed?'，其中 '+exportFailed+' 张导出失败':'')+
          (results.length>saved.length?'，另有 '+(results.length-saved.length)+' 张保存失败。':'。'));
        if (done) setSaveScope(undefined);
      }}/>}
    {batch && !detail && <PreparationSheet records={batch} loader={loader} projectId={projectId} onGuard={onGuard}
      onClose={()=>setBatch(undefined)} onOpen={onOpen} onJob={receive} invalidate={invalidate}/>}
  </section>;
}
