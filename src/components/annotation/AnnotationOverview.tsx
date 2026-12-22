import { memo, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPreviewQueue } from '../datasets/thumbnails.ts';
import type { CatalogRecord, DatasetTransport, Preview } from '../datasets/types.ts';
import { annotations } from './api.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';
import { orderedLabels } from './working.ts';
import { DEFAULT_LUT } from './display/display.ts';
import { Icon, Sheet } from './WorkbenchControls.tsx';
import BatchPreparation from './BatchPreparation.tsx';
import { oversizedImage } from './QuickAnnotation.tsx';
import ProjectLabels from './ProjectLabels.tsx';
import { preparationRunning, type PreparationJob } from './preparation-api.ts';
import { createCardLoader, statuses, type CardLoader, type CardOverlay, type Status, type Summary } from './overview.ts';
import { useAnnotationOverview } from './useAnnotationOverview.ts';
import './annotation.css';
import './annotation-skin.css';
import './workspace.css';
import './overview.css';

type Props = {
  records: CatalogRecord[]; datasets: DatasetTransport; detail?: string; disabled: boolean;
  projectId: string; projects: {id:string; name:string}[]; switchDisabled: boolean;
  versions: Record<string, number>; restricted: boolean;
  catalogError?: string | null; onReload():void;
  onProject(id:string):void; onOpen(id:string):void; onData():void; onGuard(value:boolean):void;
};
type Card = {
  record: CatalogRecord; directory: string; folder: Summary['folder']; summary?: Summary;
  status?: Status; error?: string; multipleLabels?: boolean;
};
const collator = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });
function groupKey(card: Card) {
  if (card.folder) return card.folder.id;
  if (oversizedImage(card.record)) return 'oversized';
  return card.multipleLabels || card.summary?.mixed ? 'mixed' : 'unlinked';
}
const groupTitles: Record<string,string> = {
  oversized: '超出自动标注尺寸', mixed: '混合目录', unlinked: '未关联目录类别',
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
    if (visible && record.available) return loader.base(record.id, record.source_path, setBase, e => setBaseError(describeAnnotationError(e)));
  }, [visible, loader, record.id, record.source_path, record.available]);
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
    <span className="ao-location">{directory} · {folder?.name ?? groupTitles[groupKey(card)]}</span>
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
    const fail = (e:unknown) => { if (live) setError(describeAnnotationError(e)); };
    void annotations.labels(projectId).then(tree => { if (live) setLabels(orderedLabels(tree)); }, fail);
    const cancel = loader.base(anchor.id, anchor.source_path, image => {
      if (image.bands) setView({bands:image.bands, stretch:'auto', ...DEFAULT_LUT});
      else setError('无法读取自动伪彩波段');
    }, fail);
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
      onJob={onJob} onNavigate={id => { onClose(); onOpen(id); }}/>}
  </Sheet>;
}

export default function AnnotationOverview({records, datasets, detail, disabled, projectId, projects, switchDisabled,
    versions, restricted, onProject, onOpen, onData, onGuard, catalogError, onReload}: Props) {
  const [refresh, setRefresh] = useState(0);
  const [batch, setBatch] = useState<CatalogRecord[]>();
  const [flat, setFlat] = useState(false);
  const [status, setStatus] = useState('');
  const [category, setCategory] = useState('');
  const [search, setSearch] = useState('');
  const [scope, setScope] = useState('all');
  const [sort, setSort] = useState('original');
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
    if (detail) setBatch(undefined);
  }, [detail]);
  const ids = useMemo(() => records.map(r => r.id), [records]);
  const enqueue = useMemo(() => createPreviewQueue(), []);
  const loader = useMemo(() => createCardLoader(datasets, enqueue), [datasets, enqueue, refresh]);
  const { rows, job, receive, loading, error } = useAnnotationOverview(ids, detail, !!batch, versions, refresh);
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
  }, [status, category, scope, query, sort, flat]);
  const cards = useMemo(() => {
    if (!mountGrid) return [];
    const tasks = new Map(job?.items.map(item => [item.cube_id, item]));
    const directories = new Map<string, Set<string>>();
    const items: Card[] = [];
    for (const record of records) {
      const summary = rows.get(record.id);
      const task = tasks.get(record.id);
      const directory = record.source_path.replaceAll('\\','/').split('/').slice(0,-1).join('/');
      const folder = summary?.folder ?? null;
      if (folder) {
        if (!directories.has(directory)) directories.set(directory, new Set());
        directories.get(directory)!.add(folder.id);
      }
      if (scope === 'batch' && !task) continue;
      let state = summary?.status;
      let issue = summary?.error;
      if (running && (task?.status === 'processing' || task?.status === 'pending')) state = 'processing';
      else if (task?.status === 'failed' || (['failed','interrupted'].includes(job?.status ?? '') &&
          (task?.status === 'processing' || task?.status === 'pending'))) {
        if (!state || state === 'new' || state === 'processing' || state === 'empty') state = 'failed';
        issue = task?.error?.detail ?? job?.error?.detail ?? issue;
      }
      if (!record.available) {
        state = 'failed';
        issue = '源文件不可用，请在数据页重新定位。';
      }
      items.push({record, directory, folder, summary, status:state, error:issue});
    }
    for (const item of items) {
      if ((directories.get(item.directory)?.size ?? 0) > 1) {
        item.folder = null;
        item.multipleLabels = true;
      }
      item.directory = item.directory.split('/').pop() || '根目录';
    }
    return items;
  }, [records, rows, job, running, scope, mountGrid]);
  const categories = useMemo(() => new Map(cards.map(card =>
    [groupKey(card), card.folder?.name ?? groupTitles[groupKey(card)]])), [cards]);
  const unavailable = useMemo(() => records.filter(record => !record.available).length, [records]);
  const matches = useMemo(() => {
    const result = cards.filter(card => (!status || card.status === status) &&
      (!category || groupKey(card) === category) &&
      (!query || [card.record.display_name, card.directory, card.folder?.name].join(' ').toLocaleLowerCase().includes(query)));
    if (sort === 'name') result.sort((a,b) => collator.compare(a.record.display_name,b.record.display_name));
    if (sort === 'pending') result.sort((a,b) => (b.summary?.pending ?? 0) - (a.summary?.pending ?? 0));
    return result;
  }, [cards, query, status, category, sort]);
  const targets = useMemo(() => matches.filter(card => card.record.available).map(card => card.record), [matches]);
  const grid = useMemo(() => {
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
          <span>待核对 {count('pending')}</span><span>已保存 {count('saved')}</span>
          <span>未检出 {count('empty')}</span><span>失败 {count('failed')}</span>
        </button>}
        {!folded && key === 'oversized' && <p>自动标注支持最长边 4096、最多 150 万像素。这些图片可手动标注。</p>}
        {!folded && key === 'unlinked' && <p>尚未关联目录类别，可在数据页核对关联或对剩余图片开始自动标注。</p>}
        {!folded && key === 'mixed' && <p>混合或多类目录不指定类别。可在数据页核对目录关联。</p>}
        {!folded && <div className="ao-grid">{items.map(card=>
          <Picture key={card.record.id} card={card} loader={loader} disabled={disabled} open={open}/>)}</div>}
      </section>;
    });
  }, [matches, flat, categories, collapsed, loader, disabled, open]);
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
        <button className="annotation-primary" disabled={disabled || searching ||
          (!running && !targets.length) || unavailable === records.length}
          onClick={()=>setBatch(targets.length ? targets : records.filter(record => record.available))}>
          {running ? '查看批量进度' : '开始自动标注'}</button>
      </header>
      <div className="ao-filters">
        <input type="search" aria-label="搜索图片或文件夹" placeholder="搜索图片、文件夹或类别" value={search} onChange={e=>setSearch(e.target.value)}/>
        <select aria-label="标注状态" value={status} onChange={e=>setStatus(e.target.value)}>
          <option value="">全部状态</option>
          {Object.entries(statuses).map(([key,name])=><option key={key} value={key}>{name}</option>)}
        </select>
        <select aria-label="文件夹类别" value={category} onChange={e=>setCategory(e.target.value)}>
          <option value="">全部文件夹类别</option>
          {category && !categories.has(category) && <option value={category}>所选类别（0）</option>}
          {Array.from(categories, ([key,name])=><option key={key} value={key}>{name}</option>)}
        </select>
        <select aria-label="排序" value={sort} onChange={e=>setSort(e.target.value)}>
          <option value="original">目录顺序</option><option value="name">图片名称</option><option value="pending">待核对数优先</option>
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
      {unavailable > 0 && <small>{unavailable} 张源文件不可用，已从自动标注中排除。<button onClick={onData}>前往数据页</button></small>}
      {(catalogError || error) && <div role="alert" className="ao-error">{catalogError || error}</div>}
    </div>
    <div className="ao-scroll" ref={scroll} aria-busy={searching} inert={searching}
      onScroll={e=>{if (!detail) scrollTop.current=e.currentTarget.scrollTop;}}>
      {grid}
      {!records.length && !restricted && !disabled ? <ProjectLabels records={records} onOpenData={onData} /> :
      !matches.length && !loading && <div className="ao-empty">{records.length ?
        <><p>当前筛选下没有图片</p><button onClick={()=>{setScope('all');setSearch('');setCategory('');setStatus('');}}>清除筛选</button></> :
        <><p>当前范围没有可用图片</p><button onClick={onData}>前往数据页</button></>}</div>}
    </div>
    {batch && !detail && <PreparationSheet records={batch} loader={loader} projectId={projectId} onGuard={onGuard}
      onClose={()=>setBatch(undefined)} onOpen={onOpen} onJob={receive} invalidate={invalidate}/>}
  </section>;
}
