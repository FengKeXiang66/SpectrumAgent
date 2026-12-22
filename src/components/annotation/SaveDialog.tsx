import { useEffect, useRef, useState } from 'react';
import { publication, type SaveReceipt, type SaveSummary } from './api.ts';
import { describeAnnotationError } from './types.ts';

export type Intent = 'single' | 'next' | 'finish' | 'batch';
type Props = {
  id: string; note: string; intent: Intent; images: { id: string; name: string }[];
  inline?: boolean; batchRef?: string; disabled?: boolean; includeSuggestions?: boolean;
  initialIds?: string[]; onSelection?(ids: string[]): void;
  onPublishing?(value: boolean): void;
  cancel(): void; complete(results: SaveReceipt[], done: boolean): Promise<void>;
};

export default function SaveDialog({ id, note, intent, images, cancel, complete, inline, batchRef, disabled, includeSuggestions, initialIds, onSelection, onPublishing }: Props) {
  const batch = intent === 'batch';
  const dialog = useRef<HTMLDialogElement>(null), sending = useRef(false);
  const [requested, setSelected] = useState(() => initialIds ?? (inline ? images.map(i=>i.id) : batch ? [] as string[] : [id]));
  const defaultScope = useRef(inline && batch && !initialIds);
  const [omitted, setOmitted] = useState(0);
  const select = (ids: string[]) => {
    defaultScope.current = false;
    setOmitted(0);
    setSummary(null);
    setSelected(ids);
    onSelection?.(ids);
  };
  const [summary, setSummary] = useState<SaveSummary | null>(null);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [receipts, setReceipts] = useState<SaveReceipt[]>([]);
  const [uncertain, setUncertain] = useState(false);
  useEffect(() => {
    if (inline) return;
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, [inline]);
  const scope = JSON.stringify(images.map(i => i.id));
  useEffect(() => {
    let active = true;
    const selected = requested;
    let issued: string | null = null;
    const revoke = () => {
      if (issued && !sending.current) void publication.cancel(id, issued).catch(() => {});
    };
    setSummary(null); setError('');
    if (defaultScope.current) setOmitted(0);
    if (selected.length > 1000) setError('一次最多勾选 1000 张');
    else if (selected.some(key => !images.some(image => image.id === key))) setError('范围已变化，请关闭后重新选择');
    else if (selected.length) void publication.summary(id, selected, note, inline || includeSuggestions, batchRef, defaultScope.current)
      .then(value => {
        issued = value.operation;
        if (!active) { revoke(); return; }
        if (defaultScope.current && batchRef && issued && value.items.length < selected.length) {
          const returned = new Set(value.items.map(row=>row.cube_id));
          const subset = selected.filter(key=>returned.has(key));
          if (!returned.has(id) || subset.length!==value.items.length ||
              value.items.some((row,i)=>row.cube_id!==subset[i] || row.issues.length)) {
            setError('保存范围已变化，请重新核对'); return;
          }
          setOmitted(selected.length - subset.length);
        }
        if (defaultScope.current && !value.operation && value.items.length === selected.length &&
            value.items.every((row, i) => row.cube_id === selected[i])) {
          const eligible = value.items.filter(row => !row.issues.length).map(row => row.cube_id);
          if (eligible.includes(id) && eligible.length < selected.length) {
            // Recheck the narrowed scope for its own ticket. Never submit on selection.
            defaultScope.current = false;
            setOmitted(selected.length - eligible.length);
            setSelected(eligible);
            return;
          }
        }
        setSummary(value);
      })
      .catch(e => { if (active) setError(describeAnnotationError(e)); });
    return () => { active = false; revoke(); };
  }, [id, note, requested, scope, inline, includeSuggestions, batchRef]);
  const rows = summary?.items ?? [];
  const selected = defaultScope.current && batchRef && summary?.operation && rows.length < requested.length
    ? rows.map(row=>row.cube_id) : requested;
  const valid = rows.filter(row => !row.issues.length);
  const warnings = valid.filter(row=>row.spectral_warning).length;
  const overwrite = valid.filter(row => row.overwrite).length;
  const checking = selected.length > 0 && !summary && !error && !busy;
  const confirm = async () => {
    if (disabled || sending.current || !summary?.operation || rows.length !== selected.length ||
        rows.some((row, i) => row.cube_id !== selected[i] || row.issues.length)) return;
    sending.current = true; onPublishing?.(true); setBusy(true); setError('');
    try {
      const { results } = await publication.submit(id, summary);
      if (results.length !== selected.length || selected.some(key => !results.some(r => r.cube_id === key))) throw Error('回执范围不完整');
      const failed = results.filter(r => !r.saved?.export.ok);
      setUncertain(false); setReceipts(results); setSummary(null);
      if (failed.length) select(failed.map(r => r.cube_id));
      onPublishing?.(false);
      await complete(results, failed.length === 0);
    } catch (e) {
      setError(describeAnnotationError(e)); setUncertain(true);
    } finally { onPublishing?.(false); sending.current = false; setBusy(false); }
  };
  const details = <>
    {batch && !inline && <div className="review-actions">
      <button disabled={busy || uncertain || images.length>1000} onClick={()=>select(images.map(i=>i.id))}>全选</button>
      {rows.length>valid.length && !!valid.length && <button disabled={busy || uncertain}
        onClick={()=>select(valid.map(r=>r.cube_id))}>只选可保存的 {valid.length} 张</button>}
    </div>}
    {batch && <div className="save-choices">{images.map(image =>
      <label key={image.id}><input type="checkbox" disabled={busy || uncertain} checked={selected.includes(image.id)}
        onChange={e => select(e.target.checked ? [...selected, image.id] : selected.filter(key => key !== image.id))}/>
        {image.name}</label>)}</div>}
    {batch && rows.length > valid.length && <p role="alert">请取消勾选暂不可保存的图片，或返回工作台处理后再核对。</p>}
    {receipts.map(r => <p key={r.cube_id} role="status">{images.find(i => i.id === r.cube_id)?.name} · {r.saved?.export.ok ? '已保存' : r.error || '保存失败'} </p>)}
    {receipts.length > 0 && <p>请重新核对失败项后重试。</p>}
    {!inline && checking && <p role="status">正在核对源文件与草稿…</p>}
    <div className="save-rows">{rows.map(row => <section key={row.cube_id}>
      <strong>{images.find(i=>i.id===row.cube_id)?.name || row.filename} · {row.issues.length ? '暂不可保存' : row.overwrite ? '覆盖上次结果' : '新建'}</strong>
      {row.classes && <p>{row.regions} 个有效区域 · {Object.entries(row.classes).map(([name, n]) => name+' × '+n).join('，')}
        {' · 忽略 '+row.ignored.length+' 项'}{row.ignored.length ? '（'+row.ignored.join('、')+'）' : ''} · 不确定 {row.uncertain} 像素</p>}
      {row.issues.map(issue => <p key={issue} role="alert">{issue}</p>)}
      {row.spectral_warning && <p className="annotation-warning">光谱提醒 · {row.spectral_warning}</p>}
    </section>)}</div>
    {note && <p>备注 · {note}</p>}
    {!inline && error && <p role="alert">{error}</p>}

  </>;
  if (inline) {
    const totals = new Map<string, number>();
    for (const row of valid) for (const [name, n] of Object.entries(row.classes))
      totals.set(name, (totals.get(name) ?? 0) + n);
    const issues = rows.length - valid.length;
    const ignored = valid.reduce((n,r)=>n+(r.ignored?.length ?? 0),0);
    return <section className="aw-final" aria-label="确认自动标注">
      <strong>{batch ? '本批已选 '+selected.length+' 张' : '当前图片'}{summary && ' · '+valid.reduce((n,r)=>n+r.regions,0)+' 个可保存区域'}</strong>
      {checking && <p role="status">正在核对源文件、参考样本和草稿，尚未提交保存。</p>}
      {busy && batch && <p role="status">正在逐张保存并检查写入结果，请保持软件打开。</p>}
      {valid.length > 0 && <p>{[...totals].map(([name,n])=>name+' × '+n).join('　')}</p>}
      {warnings>0 && <p>{warnings} 张有光谱提醒，仍按目录保存。可在下方查看详情。</p>}
      {omitted>0 && <p>已跳过 {omitted} 张已保存或暂不可保存的图片，可在下方调整范围。</p>}
      {ignored>0 && <p>另有 {ignored} 个候选区域未纳入，原因见保存详情。</p>}
      {overwrite > 0 && <p className="annotation-warning">将覆盖 {overwrite} 张已有标注</p>}
      {note && <p>保存备注 · {note}</p>}
      {issues > 0 && <p role="alert">{issues} 张需处理 · {rows.find(row=>row.issues.length)?.issues[0]}</p>}
      {receipts.length>0 && <p role="status">已保存 {receipts.filter(r=>r.saved?.export.ok).length} 张，请核对失败项。</p>}
      {error && <p role="alert">{error}</p>}
      <details><summary>{batch ? '查看或调整保存范围' : '查看保存详情'}</summary>
        {batch && <div className="review-actions">
          <button disabled={busy || uncertain} onClick={()=>select(images.map(i=>i.id))}>全选</button>
          {images.some(i=>i.id===id) && <button disabled={busy || uncertain} onClick={()=>select([id])}>只选本图</button>}
        </div>}
        {details}
      </details>
      {issues && valid.length ? <button disabled={busy} onClick={()=>select(valid.map(r=>r.cube_id))}>只选可保存的 {valid.length} 张</button>
        : error && !uncertain ? <button disabled={busy} onClick={()=>select([...selected])}>重新核对</button>
        : <button className="annotation-primary" disabled={disabled || busy || !summary?.operation}
            onClick={event => { if (event.detail > 0) void confirm(); }}>
            {busy ? '保存中…' : uncertain ? '重查本次提交' : issues ? '请先处理异常' : !selected.length ? '请选择图片' :
              !summary ? '正在核对标注…' : batch ? '确认保存 '+selected.length+' 张' : '确认保存本图'}
          </button>}
    </section>;
  }
  return <dialog ref={dialog} className="annotation-save" aria-label="核对保存范围"
    onCancel={event => { event.preventDefault(); if (!sending.current) cancel(); }}
    onKeyDown={e => { if (e.key === 'Enter' || (e.key === ' ' && e.target instanceof HTMLButtonElement) || (e.ctrlKey && e.key.toLowerCase() === 's')) e.preventDefault(); }}>
    <h2>核对保存范围</h2>
    <p>已选 {selected.length} 张 · 可保存 {valid.length} 张 · 新建 {valid.length - overwrite} 张 · 覆盖 {overwrite} 张</p>
    {warnings>0 && <p>{warnings} 张有光谱提醒，仍按目录保存。</p>}
    {summary && <p>共 {valid.reduce((total, row) => total + row.regions, 0)} 个可保存区域 · 暂不可保存 {rows.length - valid.length} 张</p>}
    {details}
    <footer><button disabled={busy} onClick={cancel}>取消</button>
      <button className="annotation-primary" disabled={busy || !summary?.operation}
        onClick={event => { if (event.detail > 0) void confirm(); }}>
        {busy ? '保存中…' : uncertain ? '重查本次提交' : batch ? '确认保存所选 '+selected.length+' 张' :
          intent === 'next' ? '确认保存并下一张' : '确认保存本图'}</button></footer>
  </dialog>;
}
