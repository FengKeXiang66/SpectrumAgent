import { useEffect, useMemo, useRef, useState } from 'react';
import { describeError, type CatalogRecord, type DatasetTransport, type Preview } from './types';
import { createDatasetActions, emptyActions } from './actions.ts';
import { toggleSelectAll } from './selection.ts';
import { datasetSearchText, filterDatasets, type DatasetStatus } from './filters.ts';
import { createThumbnailQueue } from './thumbnails.ts';
import { DatasetDialog } from './RecycleView.ts';
import { BatchDatasetDialog } from './RecycleView.ts';
import BandCanvas from './BandCanvas';
import FolderLabels from './FolderLabels';
import RelinkDialog from './RelinkDialog';
import MeasurementDialog from './MeasurementDialog';
import BandQualityDialog from './BandQualityDialog';
import './datasets.css';
import './datasets-skin.css';
import { annotations } from '../annotation/api.ts';
import FolderNameReview from '../annotation/FolderNameReview.tsx';
import { orderedLabels } from '../annotation/working.ts';
import { describeAnnotationError, type Label } from '../annotation/types.ts';

const PAGE_SIZE = 20;

function Thumbnail({ id, request }: { id: string; request: ReturnType<typeof createThumbnailQueue> }) {
  const host = useRef<HTMLDivElement>(null);
  const [preview, setPreview] = useState<Preview | null>(null), [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    const element = host.current;
    if (!element) return;
    setPreview(null);
    setError('');
    setLoading(false);
    const load = () => {
      setLoading(true);
      return request(id, result => {
        setPreview(result);
        setLoading(false);
      }, failure => {
        setError(describeError(failure));
        setLoading(false);
      });
    };
    if (typeof IntersectionObserver === 'undefined') return load();
    let observing = true;
    let cancel: (() => void) | undefined;
    const observer = new IntersectionObserver(entries => {
      if (!observing || !entries.some(entry => entry.isIntersecting)) return;
      observing = false;
      observer.disconnect();
      cancel = load();
    });
    observer.observe(element);
    return () => {
      observing = false;
      observer.disconnect();
      cancel?.();
    };
  }, [id, request]);
  return <div ref={host} className="dataset-thumbnail-slot" aria-busy={loading || undefined}>
    {preview ? <BandCanvas preview={preview} thumbnail />
      : error ? <span title={error}>缩略图不可用</span>
      : loading ? <span>读取中…</span> : null}
  </div>;
}

type Callbacks = Parameters<typeof createDatasetActions>[1];
export default function DatasetPanel({ api, projectId, records, phase, error, focusSearch, onSearchFocused, onReload, onImported, onDeleted, onOpen, onOpenTables, onAttachAnnotations, onConfigurePreprocess }: {
  onOpenTables(): void;
  api: DatasetTransport; projectId: string; records: CatalogRecord[]; phase: 'idle'|'loading'|'ready'|'error'; error: string;
  focusSearch: boolean; onSearchFocused(): void; onReload(): void;
  onImported: Callbacks['imported']; onDeleted: Callbacks['deleted'];
  onOpen(screen: 's04'|'s05', record?: CatalogRecord): void;
  onConfigurePreprocess?(record: CatalogRecord): void;
  onAttachAnnotations?(record: CatalogRecord): void;
}) {
  const [raw, setRaw] = useState(false);
  const [folderScope,setFolderScope] = useState('');
  const [materialRevision,refreshMaterials] = useState(0);
  const [palette, setPalette] = useState<Label[]>();
  const [paletteError, setPaletteError] = useState('');
  const paletteRequest = useRef(0);
  useEffect(() => {
    if (!records.length || phase !== 'ready') return;
    const ticket = ++paletteRequest.current;
    void annotations.labels(projectId).then(tree => {
      if (ticket === paletteRequest.current) { setPalette(orderedLabels(tree)); setPaletteError(''); }
    }).catch(failure => {
      if (ticket === paletteRequest.current) setPaletteError(describeAnnotationError(failure));
    });
    return () => { paletteRequest.current++; };
  }, [projectId, phase, materialRevision, records.length]);
  const [relink, setRelink] = useState<CatalogRecord[]>([]);
  const [measurementRows, setMeasurementRows] = useState<CatalogRecord[]>([]);
  const [bandRows, setBandRows] = useState<CatalogRecord[]>([]);
  const [receipt, setReceipt] = useState('');
  const [materials, setMaterials] = useState<Record<string, Label[]>>({}), [materialError, setMaterialError] = useState('');
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<DatasetStatus>('');
  const [materialFilter, setMaterialFilter] = useState('');
  const [page, setPage] = useState(0);
  const searchInput = useRef<HTMLInputElement>(null);
  const requestThumbnail = useMemo(() => createThumbnailQueue(api), [api]);
  useEffect(() => {
    if (focusSearch && searchInput.current) {
      searchInput.current.focus();
      onSearchFocused();
    }
  }, [focusSearch, onSearchFocused]);
  useEffect(() => {
    let cancelled = false;
    void annotations.sampleLabels(projectId).then(rows => {
      if (!cancelled) { setMaterials(rows); setMaterialError(''); }
    })
      .catch(failure => { if (!cancelled) setMaterialError(describeAnnotationError(failure)); });
    return () => { cancelled = true; };
  }, [projectId, records, materialRevision]);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const presentIds = useMemo(() => new Set(records.map(row => row.id)), [records]);
  useEffect(() => { setCheckedIds(ids => ids.filter(id => presentIds.has(id))); }, [presentIds]);
  const [state, setState] = useState(emptyActions);
  const callbacks = useRef({ onImported, onDeleted });
  callbacks.current = { onImported, onDeleted };
  const actions = useRef<ReturnType<typeof createDatasetActions> | null>(null);
  useEffect(() => {
    const current = createDatasetActions(api, {
      imported: rows => callbacks.current.onImported(rows),
      deleted: async removed => {
        const ids = new Set(removed);
        setCheckedIds(currentIds => currentIds.filter(id => !ids.has(id)));
        await callbacks.current.onDeleted(removed);
      },
    }, setState, projectId);
    actions.current = current;
    return () => { current.dispose(); actions.current = null; };
  }, [api, projectId]);
  const disabled = state.busy || phase !== 'ready';
  const materialOptions = useMemo(() => {
    const options = new Map<string, Label>();
    for (const row of records) {
      for (const label of materials[row.id] ?? []) options.set(label.id, label);
    }
    return [...options.values()].sort((a, b) => a.name.localeCompare(b.name, 'zh-CN'));
  }, [records, materials]);
  const searching = Boolean(query.trim());
  const searchText = useMemo(() => searching ? records.map(row => datasetSearchText(row, materials)) : undefined,
    [searching, records, materials]);
  const filtered = useMemo(() => filterDatasets(records, materials, query, statusFilter, materialFilter, searchText),
    [records, materials, query, statusFilter, materialFilter, searchText]);
  const filteredIds = useMemo(() => new Set(filtered.map(row => row.id)), [filtered]);
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const pageRows = filtered.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);
  const pageIds = pageRows.map(row => row.id);
  const selectedIds = useMemo(() => checkedIds.filter(id => filteredIds.has(id)), [checkedIds, filteredIds]);
  const selected = useMemo(() => new Set(selectedIds), [selectedIds]);
  const missing = useMemo(() => filtered.filter(row => !row.available && (!selected.size || selected.has(row.id))),
    [filtered, selected]);
  const allSelected = pageIds.length > 0 && pageIds.every(id => selected.has(id));
  const hasFilter = Boolean(query.trim() || statusFilter || materialFilter);
  useEffect(() => setPage(current => Math.min(current, pageCount - 1)), [pageCount]);

  const folderIds = useMemo(() => selectedIds.length ? selectedIds : [...filteredIds], [selectedIds, filteredIds]);
  const scopeKey = useMemo(() => JSON.stringify([projectId, query, statusFilter, materialFilter, !!selectedIds.length, folderIds]),
    [projectId, query, statusFilter, materialFilter, selectedIds.length, folderIds]);
  useEffect(()=>{if(disabled || folderScope && folderScope!==scopeKey)setFolderScope('');},[disabled,folderScope,scopeKey]);

  function resetSelectionForFilter() {
    setPage(0);
    setCheckedIds([]);
  }

  return <section className="dataset-panel ui-page" aria-label="数据集管理">
    <div inert={state.dialog !== null || state.batchDialog !== null}>
      <h2>数据集</h2>
      <div className="dataset-toolbar">
        {api.chooseFiles && <button disabled={disabled} onClick={() => { void actions.current?.choose(raw, api.chooseFiles); }}>选择光谱文件</button>}
        <button disabled={disabled} onClick={() => { void actions.current?.choose(raw); }}>选择数据目录</button>
        <label><input type="checkbox" checked={raw} disabled={disabled} onChange={event => setRaw(event.target.checked)} /> 原始 DN 模式（未除 scale factor）</label>
        <button disabled={disabled} onClick={onOpenTables}>导入或查看 CSV</button>
        <button disabled={state.busy || phase === 'loading'} onClick={() => { setReceipt('重新扫描不会自动赋类，可按文件夹赋类查看差异。'); onReload(); }}>重新扫描源文件</button>
      </div>
      <p>已有 ROI 标注时，先导入原图，再在对应行点击“接入已有标注”。</p>
      {!!records.length && palette && <FolderNameReview records={records} labels={palette} disabled={disabled}
        confirm={async names => {
          await annotations.ensureLabels(projectId, names);
          const ticket = ++paletteRequest.current;
          const tree = await annotations.labels(projectId);
          if (ticket === paletteRequest.current) { setPalette(orderedLabels(tree)); setPaletteError(''); }
        }}/>}
      {paletteError && <p role="alert">项目标签读取失败。{paletteError}</p>}
      {receipt && <p role="status">{receipt}</p>}
      <p role="status">{state.message}</p>
      {phase === 'loading' && <p role="status">正在读取已登记数据集…</p>}
      {error && <pre role="alert">{error}</pre>}
      {state.busy && !state.dialog && !state.batchDialog && <progress aria-label="操作进度" {...(state.total ? { value: state.done, max: state.total } : {})} />}
      {state.error && <pre role="alert">{state.error}</pre>}
      {state.failedImports && <section className="dataset-import-failures" aria-label="导入失败项">
        <button type="button" disabled={disabled} onClick={() => void actions.current?.retryFailedImports()}>
          重试失败项（{state.failedImports.items.length}）
        </button>
        <span>沿用{state.failedImports.raw ? '原始 DN' : '数值缩放'}读取模式</span>
        <details>
          <summary>查看失败路径和原因</summary>
          <ul>{state.failedImports.items.map(item => <li key={item.path}>
            <code>{item.path}</code><pre>{item.error}</pre>
          </li>)}</ul>
        </details>
      </section>}
      <section className="dataset-filters" aria-label="数据检索与筛选">
        <label>搜索光谱数据<input type="search" ref={searchInput} value={query} placeholder="名称、源路径或标签"
          onChange={event => { setQuery(event.target.value); resetSelectionForFilter(); }} /></label>
        <label>状态<select value={statusFilter} onChange={event => { setStatusFilter(event.target.value as DatasetStatus); resetSelectionForFilter(); }}>
          <option value="">全部状态</option><option value="unlabeled">待标注</option><option value="labeled">已标注</option>
          <option value="processed">有配方结果</option><option value="unavailable">源文件不可用</option>
        </select></label>
        <label>材料标签<select value={materialFilter} onChange={event => { setMaterialFilter(event.target.value); resetSelectionForFilter(); }}>
          <option value="">全部标签</option>
          {materialFilter && !materialOptions.some(label => label.id === materialFilter) && <option value={materialFilter}>所选标签已不可用</option>}
          {materialOptions.map(label => <option key={label.id} value={label.id}>{label.code} · {label.name}</option>)}
        </select></label>
        {hasFilter && <button type="button" onClick={() => { setQuery(''); setStatusFilter(''); setMaterialFilter(''); resetSelectionForFilter(); }}>清除筛选</button>}
      </section>
      {materialError && <p role="alert">材料标签读取失败。{materialError}</p>}
      {records.length > 0 && <div className="dataset-toolbar dataset-selection">
        <button type="button" disabled={disabled} onClick={()=>setFolderScope(scopeKey)}>按文件夹赋类</button>
        <span aria-live="polite">匹配 {filtered.length} 个 / 共 {records.length} 个</span>
        <button type="button" disabled={disabled || !pageIds.length} onClick={() => setCheckedIds(toggleSelectAll(selectedIds, pageIds))}>
          {allSelected ? '取消本页全选' : '全选本页'}
        </button>
        {!!selectedIds.length && <button type="button" disabled={disabled} onClick={() => setCheckedIds([])}>清空选择</button>}
        {!!selectedIds.length && <button type="button" disabled={disabled || !!missing.length || selectedIds.length > 200}
          onClick={() => setMeasurementRows(filtered.filter(row => selected.has(row.id)))}>确认所选测量信息（{selectedIds.length}）</button>}
        {!!selectedIds.length && <button type="button" disabled={disabled || !!missing.length || selectedIds.length > 200}
          onClick={() => setBandRows(filtered.filter(row => selected.has(row.id)))}>所选波段质量（{selectedIds.length}）</button>}
        {!!selectedIds.length && (selectedIds.length > 200 || !!missing.length) && <span>测量确认和波段配置每次限 200 张可用图片</span>}
        {!!missing.length && <button disabled={disabled || missing.length > 200}
          onClick={() => setRelink(missing)}>按目录重连{selected.size ? '所选' : '匹配的'}失联项（{missing.length}）</button>}
        {missing.length > 200 && <span>请筛选或勾选，单次最多重连 200 项。</span>}
        <button type="button" className="dataset-danger" disabled={disabled || !selectedIds.length} onClick={() => {
          void actions.current?.requestBatchDelete(selectedIds);
        }}>批量删除（已选 {selectedIds.length} 个）</button>
      </div>}
      {pageCount > 1 && <nav className="dataset-pagination" aria-label="数据集分页">
        <button type="button" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>上一页</button>
        <span aria-live="polite">第 {currentPage + 1} / {pageCount} 页 · 每页 {PAGE_SIZE} 个</span>
        <button type="button" disabled={currentPage + 1 === pageCount} onClick={() => setPage(currentPage + 1)}>下一页</button>
      </nav>}
      <div className="dataset-table-scroll"><table aria-label="数据集列表">
        <thead><tr><th>选择</th><th>名称 / 源路径</th><th>材料类别</th><th>维度 L×S×B</th><th>波长范围 nm</th><th>读模式</th><th>预览与操作</th></tr></thead>
        <tbody>{pageRows.map(record => <tr key={record.id}>
          <td><input type="checkbox" aria-label={`选择数据集 ${record.display_name}`} disabled={disabled}
            checked={selected.has(record.id)} onChange={event => {
              const checked = event.target.checked;
              setCheckedIds(ids => checked ? [...new Set([...ids, record.id])] : ids.filter(id => id !== record.id));
            }} /></td>
          <td><strong>{record.display_name}</strong><code>{record.source_path}</code>{!record.available && <p className="dataset-unavailable">源文件不可用 {record.availability_reason}</p>}
            <span>{record.workflow_status === 'ready' ? '已标注 · 有配方结果' : record.workflow_status === 'need_preprocess' ? '已标注 · 可配置训练' : '待标注'}</span></td>
          <td>{materials[record.id]?.map(label => `${label.code} · ${label.name}`).join('、') || (materialError ? '—' : '未归类')}</td>
          <td>{record.shape.join('×')}</td><td>{record.wavelength_range?.join('–') ?? '未提供'}</td><td>{record.raw ? 'DN 原值' : '数值缩放'}</td>
          <td><div className="dataset-preview-row">
            {record.available && <Thumbnail id={record.id} request={requestThumbnail} />}
            <div className="dataset-row-actions">
              {!record.available && <button disabled={disabled} onClick={() => setRelink([record])}>定位源文件</button>}
              <button disabled={disabled || !record.available} onClick={() => onOpen('s04', record)}>查看</button>
              <button disabled={disabled || !record.available} onClick={() => onOpen('s05', record)}>标注</button>
              <details><summary>更多</summary>
              <button disabled={disabled || !record.available} onClick={() => setMeasurementRows([record])}>测量信息</button>
              <button disabled={disabled || !record.available} onClick={() => setBandRows([record])}>波段质量</button>
              {onAttachAnnotations && <button disabled={disabled || !record.available} onClick={() => onAttachAnnotations(record)}>接入已有标注</button>}
              {onConfigurePreprocess && <button disabled={disabled || !record.available} onClick={() => onConfigurePreprocess(record)}>配置预处理配方</button>}
              <button className="dataset-danger" disabled={disabled} onClick={() => { void actions.current?.requestDelete(record); }}>永久删除</button>
              </details>
            </div>
          </div></td>
        </tr>)}</tbody>
      </table>{phase === 'ready' && !pageRows.length && <p>{records.length ? '没有匹配的数据集。' : '暂无数据集。可选择光谱文件或目录导入。'}</p>}</div>

    </div>
    {folderScope && folderScope===scopeKey && !disabled && <FolderLabels project={projectId} ids={folderIds}
      scope={selectedIds.length?'跨页勾选':hasFilter?'当前筛选范围':'当前项目全部登记图片'}
      close={()=>setFolderScope('')} changed={message=>{setReceipt(message);refreshMaterials(n=>n+1);}}/>}
    {!!bandRows.length && <BandQualityDialog key={projectId} rows={bandRows} api={api} projectId={projectId}
      close={() => setBandRows([])} saved={changed => {
        setReceipt(changed ? `已更新 ${changed} 张图片的有效波段。请重新预览并冻结相关参考谱推荐。` : '有效波段未变化。');
        setBandRows([]);
      }}/>}
    {!!measurementRows.length && <MeasurementDialog key={projectId} rows={measurementRows} api={api} projectId={projectId}
      close={() => setMeasurementRows([])} saved={(count, conflicts) => {
        setReceipt(`已确认 ${count} 张图片的测量信息。涉及声明变化的参考谱推荐需重新预览并冻结。`
          + (conflicts ? `其中 ${conflicts} 张与头文件冲突或字段无法识别，暂不能匹配。` : ''));
        setMeasurementRows([]);
      }}/>}
    {!!relink.length && <RelinkDialog rows={relink} api={api} projectId={projectId} onClose={() => setRelink([])}
      onApplied={ids => {
        setReceipt(`已重连 ${ids.length} 项，保留原有标注和结果关联。其余 ${relink.length - ids.length} 项未更改。图片类别未自动变更，请按文件夹赋类预览差异。`);
        setCheckedIds(old => old.filter(id => !ids.includes(id)));
        setRelink([]);
        onReload();
      }} />}
    {state.dialog && <DatasetDialog dialog={state.dialog} onDecision={value => actions.current?.decide(value)} />}
    {state.batchDialog && <BatchDatasetDialog dialog={state.batchDialog} onDecision={value => actions.current?.decide(value)} />}
  </section>;
}
