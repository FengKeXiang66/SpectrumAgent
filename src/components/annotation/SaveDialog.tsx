import { useEffect, useRef, useState } from 'react';
import { publication, type SaveReceipt, type SaveSummary } from './api.ts';
import { describeAnnotationError } from './types.ts';

export type Intent = 'single' | 'next' | 'finish' | 'batch';
type Props = {
  id: string; note: string; intent: Intent; images: { id: string; name: string }[];
  inline?: boolean; batchRef?: string; disabled?: boolean; includeSuggestions?: boolean;
  initialIds?: string[];
  onPublishing?(value: boolean): void;
  cancel(): void; complete(results: SaveReceipt[], done: boolean): Promise<void>;
};

export default function SaveDialog({ id, note, intent, images, cancel, complete, inline, batchRef, disabled, includeSuggestions, initialIds, onPublishing }: Props) {
  const batch = intent === 'batch';
  const dialog = useRef<HTMLDialogElement>(null), sending = useRef(false);
  const [selected, setSelected] = useState(() => batch ? initialIds ?? [] : [id]);
  const [consent,setConsent] = useState<string>();
  const select = (ids: string[]) => {
    setConsent(undefined);
    setSummary(null);
    setSelected(ids);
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
    let issued: string | null = null;
    const revoke = () => {
      if (issued && !sending.current) void publication.cancel(id, issued).catch(() => {});
    };
    setSummary(null); setError('');
    if (selected.length > 1000) setError('一次最多勾选 1000 张');
    else if (selected.some(key => !images.some(image => image.id === key))) setError('范围已变化，请关闭后重新选择');
    else if (selected.length) void publication.summary(id, selected, note, inline || includeSuggestions, batchRef, consent)
      .then(value => {
        issued = value.operation;
        if (active) setSummary(value);
        else revoke();
      })
      .catch(e => { if (active) setError(describeAnnotationError(e)); });
    return () => { active = false; revoke(); };
  }, [id, note, selected, scope, inline, includeSuggestions, batchRef, consent]);
  const rows = summary?.items ?? [];
  const valid = rows.filter(row => !row.issues.length);
  const offers = rows.filter(row=>row.directory_offer);
  const offered = new Map<string,number>(), issues = new Map<string,number>();
  for(const row of offers) offered.set(row.directory_suggestion!,1+(offered.get(row.directory_suggestion!)??0));
  for(const row of rows) if(row.issues.length) issues.set(row.issues[0],1+(issues.get(row.issues[0])??0));
  const directoryOption = summary?.directory_token && <label style={{display:'block',border:'1px dashed currentColor',padding:8}}>
    <input type="checkbox" disabled={busy || uncertain || disabled} checked={consent===summary.directory_token}
      onChange={e=>{setSummary(null);setConsent(e.target.checked?summary.directory_token!:undefined);}}/>
    我已逐图核查，人工确认 {offers.length} 张目录建议（未获光谱核验）
    <br/>{Array.from(offered,([name,count])=>name+' × '+count+' 张').join(' · ')}
  </label>;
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
      setUncertain(false); setSummary(null);
      setReceipts(previous => [...previous.filter(r => r.saved?.export.ok), ...results]);
      if (failed.length) select(failed.map(r => r.cube_id));
      onPublishing?.(false);
      await complete(results, failed.length === 0);
    } catch (e) {
      setError(describeAnnotationError(e)); setUncertain(true);
    } finally { onPublishing?.(false); sending.current = false; setBusy(false); }
  };
  if (inline) {
    const row = rows[0];
    return <div className="aw-final">{directoryOption}
      {row?.overwrite && <p className="annotation-warning">将覆盖本图已有标注</p>}
      {row?.spectral_warning && <p className="annotation-warning">{row.spectral_warning}</p>}
      {!!row?.ignored?.length && <p>未纳入 {row.ignored.length} 项（{row.ignored.join('、')}）</p>}
      {row?.issues.map(issue => <p key={issue} role="alert">{issue}</p>)}
      {receipts.filter(r=>!r.saved?.export.ok).map(r => <p key={r.cube_id} role="alert">{r.error || '本图保存未完成，请重试。'}</p>)}
      {error && <p role="alert">{error}</p>}
      {error && !uncertain ? <button disabled={disabled || busy} onClick={()=>select([id])}>重新核对</button> :
        <button className="annotation-primary" disabled={disabled || busy || !summary?.operation}
          onClick={event => { if (event.detail > 0) void confirm(); }}>
          {busy ? '保存中…' : uncertain ? '重查本次提交' : checking ? '正在核对本图…' :
            intent === 'next' ? '保存并下一张' : '保存本图'}
        </button>}
    </div>;
  }
  const totals = new Map<string, number>();
  const saved = new Set(receipts.filter(r=>r.saved?.export.ok).map(r=>r.cube_id));
  const remaining = images.filter(image=>!saved.has(image.id));
  const selectedIds = new Set(selected);
  const byId = new Map(rows.map(row=>[row.cube_id, row]));
  const failures = new Map(receipts.filter(r=>!r.saved?.export.ok).map(r=>[r.cube_id, r.error || '保存失败，请重新核对后重试。']));
  for (const row of valid) for (const [name, n] of Object.entries(row.classes ?? {}))
    totals.set(name, (totals.get(name) ?? 0) + n);
  const details = <>
    {directoryOption}
    {!!issues.size && <p>{Array.from(issues,([reason,n])=>n+' 张 · '+reason).slice(0,3).join(' / ')}</p>}
    {batch && <div className="review-actions">
      <button disabled={busy || uncertain || remaining.length>1000} onClick={()=>select(remaining.map(i=>i.id))}>全选</button>
      <button disabled={busy || uncertain || !selected.length} onClick={()=>select([])}>清空选择</button>
      {rows.length>valid.length && !!valid.length && <button disabled={busy || uncertain}
        onClick={()=>select(valid.map(r=>r.cube_id))}>只选可保存的 {valid.length} 张</button>}
    </div>}
    {batch && rows.length > valid.length && <p role="alert">请取消勾选暂不可保存的图片，或返回工作台处理后再核对。</p>}
    {batch && saved.size > 0 && <p role="status">已保存 {saved.size} 张，已从本次选择中移除。</p>}
    {checking && <p role="status">正在核对源文件与草稿…</p>}
    <div className="save-rows">{remaining.map(image => {
      const row = byId.get(image.id);
      return <section key={image.id}>
        <label>
          {batch && <input type="checkbox" disabled={busy || uncertain} checked={selectedIds.has(image.id)}
            onChange={e => select(e.target.checked ? [...selected, image.id] : selected.filter(key => key !== image.id))}/>}
          <strong>{image.name}</strong>{row?.directory_suggestion && <span>目录建议 · {row.directory_suggestion}</span>}
          {row && <span>{row.issues.length ? '暂不可保存' : row.overwrite ? '覆盖上次结果' : '新建'}</span>}
        </label>
        {failures.has(image.id) && <p role="alert">{failures.get(image.id)}</p>}
        {row?.classes && <p>{row.regions} 个有效区域 · {Object.entries(row.classes).map(([name, n]) => name+' × '+n).join('，')}
          {!!row.ignored.length && ' · 忽略 '+row.ignored.length+' 项（'+row.ignored.join('、')+'）'}
          {!!row.uncertain && ' · 不确定 '+row.uncertain+' 像素'}</p>}
        {row?.issues.map(issue => <p key={issue} role="alert">{issue}</p>)}
        {row?.spectral_warning && <p className="annotation-warning">光谱提醒 · {row.spectral_warning}</p>}
      </section>;
    })}</div>
    {note && <p>备注 · {note}</p>}
    {error && <p role="alert">{error}</p>}
    {error && !uncertain && <button disabled={busy} onClick={()=>select([...selected])}>重新核对</button>}

  </>;
  return <dialog ref={dialog} className="annotation-save" aria-label="核对保存范围"
    onCancel={event => { event.preventDefault(); if (!sending.current) cancel(); }}
    onKeyDown={e => { if (e.key === 'Enter' || (e.key === ' ' && e.target instanceof HTMLButtonElement) || (e.ctrlKey && e.key.toLowerCase() === 's')) e.preventDefault(); }}>
    <h2>{batch ? '批量保存' : '核对保存范围'}</h2>
    {batch && images.length>1000 && <p>一次最多保存 1000 张，请分批选择。</p>}
    {batch && busy && <p role="status">正在逐张保存并检查写入结果，请保持软件打开。</p>}
    {batch && totals.size > 0 && <p>{[...totals].map(([name,n])=>name+' × '+n).join('　')}</p>}
    <p>已选 {selected.length} 张 · 可保存 {valid.length} 张 · 新建 {valid.length - overwrite} 张 · 覆盖 {overwrite} 张</p>
    {warnings>0 && <p>{warnings} 张有光谱提醒，仍按目录保存。</p>}
    {summary && <p>共 {valid.reduce((total, row) => total + row.regions, 0)} 个可保存区域 · 暂不可保存 {rows.length - valid.length} 张</p>}
    {details}
    <footer><button disabled={busy} onClick={cancel}>{issues.size?'返回核查':'取消'}</button>
      <button className="annotation-primary" disabled={disabled || busy || !summary?.operation}
        onClick={event => { if (event.detail > 0) void confirm(); }}>
        {busy ? '保存中…' : uncertain ? '重查本次提交' : batch ? '确认保存所选 '+selected.length+' 张' :
          intent === 'next' ? '确认保存并下一张' : '确认保存本图'}</button></footer>
  </dialog>;
}
