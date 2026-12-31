import { useEffect, useRef, useState } from 'react';
import { publication, type SaveReceipt, type SaveSummary } from './api.ts';
import { describeAnnotationError } from './types.ts';
import {AnnotationImpact} from '../preprocess/ImpactSummary';

export type Intent = 'single' | 'next' | 'finish' | 'batch';
type Props = {
  id: string; note: string; intent: Intent; images: { id: string; name: string }[];
  inline?: boolean; chat?: boolean; batchRef?: string; disabled?: boolean; includeContours?: boolean;
  initialIds?: string[]; resume?: SaveSummary;
  impactScope?: {project?:string;session?:string;epoch?:number;revision:number|null};
  onPublishing?(value: boolean): void;
  onSummary?(value: SaveSummary): void;
  cancel(): void; complete(results: SaveReceipt[], done: boolean): Promise<void>;
};

export default function SaveDialog({ id, note, intent, images, cancel, complete, inline, chat, batchRef, disabled, includeContours, initialIds, resume, onPublishing, onSummary, impactScope }: Props) {
  const batch = intent === 'batch';
  const dialog = useRef<HTMLDialogElement>(null), sending = useRef(false);
  const [requested, setSelected] = useState(() => batch ? initialIds ?? [] : [id]);
  const defaultScope = useRef(!!(!chat && batch && batchRef && includeContours && initialIds));
  const [omitted, setOmitted] = useState(0);
  const select = (ids: string[]) => {
    defaultScope.current = false;
    setOmitted(0);
    setSummary(null);
    setSelected(ids);
  };
  const [summary, setSummary] = useState<SaveSummary | null>(resume ?? null);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [receipts, setReceipts] = useState<SaveReceipt[]>([]);
  const [uncertain, setUncertain] = useState(!!resume);
  const unresolved = useRef(!!resume);
  const context = JSON.stringify([id,note,images.map(i=>i.id),batchRef,impactScope?.project,impactScope?.session,impactScope?.epoch]);
  const active = useRef(context), issuedFor = useRef(context), summaryHook = useRef(onSummary);
  summaryHook.current = onSummary;
  useEffect(()=>{ active.current=context; return ()=>{active.current='';}; },[context]);
  useEffect(() => {
    if (inline || chat) return;
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, [inline, chat]);
  useEffect(() => {
    if (unresolved.current) {
      if (issuedFor.current!==context) setError('保存范围已变化，请回到原图片核对本次提交。');
      return;
    }
    issuedFor.current=context;
    let active = true;
    let issued: string | null = null;
    const revoke = () => {
      if (issued && !sending.current && !unresolved.current) void publication.cancel(id, issued).catch(() => {});
    };
    setSummary(null); setError('');
    const selected = requested;
    if (defaultScope.current) setOmitted(0);
    if (selected.length > 1000) setError('一次最多勾选 1000 张');
    else if (selected.some(key => !images.some(image => image.id === key))) setError('范围已变化，请关闭后重新选择');
    else if (selected.length) void publication.summary(id, selected, note, inline || includeContours, batchRef, defaultScope.current)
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
        summaryHook.current?.(value);
      })
      .catch(e => { if (active) setError(describeAnnotationError(e)); });
    return () => { active = false; revoke(); };
  }, [id, note, requested, context, inline, includeContours, batchRef]);
  const rows = summary?.items ?? [];
  const selected = defaultScope.current && batchRef && summary?.operation && rows.length < requested.length
    ? rows.map(row=>row.cube_id) : requested;
  const preview = (row:SaveSummary['items'][number]) => impactScope?.project && row.overwrite && !busy && !uncertain &&
    !row.issues.length && (row.cube_id!==id || impactScope.revision===null || impactScope.revision===row.revision) ?
    <AnnotationImpact key={JSON.stringify([impactScope,row.cube_id,row.revision,summary?.operation])}
      projectId={impactScope.project} sessionId={impactScope.session} id={row.cube_id}
      revision={row.revision} projected={Boolean(row.prefilled)}/> : null;
  const valid = rows.filter(row => !row.issues.length);
  const issues = new Map<string,number>();
  for(const row of rows) if(row.issues.length) issues.set(row.issues[0],1+(issues.get(row.issues[0])??0));
  const overwrite = valid.filter(row => row.overwrite).length;
  const checking = selected.some(key=>!receipts.some(r=>r.cube_id===key && r.saved)) && !summary && !error && !busy;
  const confirm = async () => {
    if ((chat && overwrite) || disabled || sending.current || !summary?.operation || rows.length !== selected.length ||
        rows.some((row, i) => row.cube_id !== selected[i] || row.issues.length)) return;
    if (active.current!==context || issuedFor.current!==context) return;
    sending.current = true; onPublishing?.(true); setBusy(true); setError('');
    try {
      unresolved.current=true;
      const { results } = await publication.submit(id, summary);
      if (active.current!==context) return;
      if (results.length !== selected.length || selected.some(key => !results.some(r => r.cube_id === key))) throw Error('回执范围不完整');
      unresolved.current=false;
      const failed = results.filter(r => !r.saved);
      setUncertain(false); setSummary(null);
      setReceipts(previous => [...previous.filter(r => r.saved), ...results]);
      if (failed.length) select(failed.map(r => r.cube_id));
      await complete(results, !failed.length && results.every(r=>r.saved?.export.ok));
    } catch (e) {
      if (active.current!==context) return;
      setError((unresolved.current?'提交结果待核实。':'保存回执已收到，刷新失败。')+describeAnnotationError(e));
      setUncertain(unresolved.current);
    } finally {
      if (active.current===context) { onPublishing?.(false); setBusy(false); }
      sending.current = false;
    }
  };
  const activation = {
    onKeyDown(event: React.KeyboardEvent<HTMLButtonElement>){
      if (event.repeat && (event.key==='Enter'||event.key===' ')) event.preventDefault();
    },
    onClick(event: React.MouseEvent<HTMLButtonElement>){
      // A native keyboard click has zero detail. Require the button that owns focus.
      if (event.detail>1 || (!event.detail && (!event.isTrusted ||
          event.currentTarget!==event.currentTarget.ownerDocument.activeElement))) return;
      void confirm();
    },
  };
  const exportErrors=receipts.filter(r=>r.saved && !r.saved.export.ok).map(r=>
    <p key={r.cube_id} role="alert">{images.find(i=>i.id===r.cube_id)?.name} 已保存，导出失败。{r.saved?.export.error}</p>);
  if (inline) {
    const row = rows[0];
    return <div className="aw-final">
      {row?.classes && !row.issues.length && <p>整图类别 · {Object.keys(row.classes).join('、')} · {row.regions} 个有效区域</p>}
      {row?.overwrite && <p className="annotation-warning">将覆盖本图已有标注</p>}
      {row && preview(row)}
      {!!row?.ignored?.length && <p>未纳入 {row.ignored.length} 项（{row.ignored.join('、')}）</p>}
      {row?.issues.map(issue => <p key={issue} role="alert">{issue}</p>)}
      {exportErrors}
      {receipts.filter(r=>!r.saved).map(r => <p key={r.cube_id} role="alert">{r.error || '本图保存未完成，请重试。'}</p>)}
      {error && <p role="alert">{error}</p>}
      {error && !uncertain ? <button disabled={disabled || busy} onClick={()=>select([id])}>重新核对</button> :
        <button className="annotation-primary" disabled={disabled || busy || !summary?.operation}
          {...activation}>
          {busy ? '保存中…' : uncertain ? '重查本次提交' : checking ? '正在核对本图…' :
            intent === 'next' ? '保存并下一张' : '保存本图'}
        </button>}
    </div>;
  }
  const totals = new Map<string, number>();
  const saved = new Set(receipts.filter(r=>r.saved).map(r=>r.cube_id));
  const remaining = images.filter(image=>!saved.has(image.id));
  const selectedIds = new Set(selected);
  const byId = new Map(rows.map(row=>[row.cube_id, row]));
  const failures = new Map(receipts.filter(r=>!r.saved).map(r=>[r.cube_id, r.error || '保存失败，请重新核对后重试。']));
  for (const row of valid) for (const [name, n] of Object.entries(row.classes ?? {}))
    totals.set(name, (totals.get(name) ?? 0) + n);
  const details = <>
    {exportErrors}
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
    <div className="save-rows" style={chat?{maxHeight:'32vh',overflow:'auto',overflowWrap:'anywhere'}:undefined}>{remaining.map(image => {
      const row = byId.get(image.id);
      return <section key={image.id}>
        <label>
          {batch && <input type="checkbox" disabled={busy || uncertain} checked={selectedIds.has(image.id)}
            onChange={e => select(e.target.checked ? [...selected, image.id] : selected.filter(key => key !== image.id))}/>}
          <strong>{image.name}</strong>
          {row && <span>{row.issues.length ? '暂不可保存' : row.overwrite ? '覆盖上次结果' : '新建'}</span>}
        </label>
        {failures.has(image.id) && <p role="alert">{failures.get(image.id)}</p>}
        {row?.classes && <p>{row.regions} 个有效区域 · {Object.entries(row.classes).map(([name, n]) => name+' × '+n).join('，')}
          {!!row.ignored.length && ' · 忽略 '+row.ignored.length+' 项（'+row.ignored.join('、')+'）'}
          {!!row.uncertain && ' · 不确定 '+row.uncertain+' 像素'}</p>}
        {row?.issues.map(issue => <p key={issue} role="alert">{issue}</p>)}
        {row && preview(row)}
      </section>;
    })}</div>
    {note && <p>备注 · {note}</p>}
    {error && <p role="alert">{error}</p>}
    {error && !uncertain && <button disabled={busy} onClick={()=>select([...selected])}>重新核对</button>}

  </>;
  if (chat && batch) return <section aria-label="核对本批保存范围">
    <p role="status">{busy?'正在保存，请保持软件打开。':checking?'正在核对图片和标注…':
      '已选 '+selected.length+' 张，可新建 '+(valid.length-overwrite)+' 张。'}</p>
    {!!overwrite && <p role="alert">已有标注受保护，请取消勾选这些图片。</p>}
    <details open={!!(error || overwrite || issues.size || failures.size)}>
      <summary>选择要保存的图片</summary>{details}
    </details>
    <div className="work-actions">
      <button className="draft-primary" disabled={disabled || busy || !!overwrite || !summary?.operation}
        {...activation}>{busy?'保存中…':uncertain?'重查本次提交':(failures.size?'重试保存 ':'确认保存 ')+selected.length+' 张'}</button>
      <button disabled={busy} onClick={cancel}>返回核对</button>
    </div>
  </section>;
  return <dialog ref={dialog} className="annotation-save" aria-label="核对保存范围"
    onCancel={event => { event.preventDefault(); if (!sending.current) cancel(); }}
    onKeyDown={e => { if ((e.key==='Enter' && !(e.target instanceof HTMLButtonElement)) || (e.repeat && ['Enter',' '].includes(e.key)) || (e.ctrlKey && e.key.toLowerCase()==='s')) e.preventDefault(); }}>
    <h2>{batch ? '批量保存' : '核对保存范围'}</h2>
    {batch && images.length>1000 && <p>一次最多保存 1000 张，请分批选择。</p>}
    {batch && busy && <p role="status">正在逐张保存并检查写入结果，请保持软件打开。</p>}
    {batch && totals.size > 0 && <p>{[...totals].map(([name,n])=>name+' × '+n).join('　')}</p>}
    {omitted>0 && <p>已跳过 {omitted} 张已保存或暂不可保存的图片，可在列表中调整范围。</p>}
    <p>已选 {selected.length} 张 · 可保存 {valid.length} 张 · 新建 {valid.length - overwrite} 张 · 覆盖 {overwrite} 张</p>
    {summary && <p>共 {valid.reduce((total, row) => total + row.regions, 0)} 个可保存区域 · 暂不可保存 {rows.length - valid.length} 张</p>}
    {details}
    <footer><button disabled={busy} onClick={cancel}>{issues.size?'返回核查':'取消'}</button>
      <button className="annotation-primary" disabled={disabled || busy || !summary?.operation}
        {...activation}>
        {busy ? '保存中…' : uncertain ? '重查本次提交' : batch ? '确认保存所选 '+selected.length+' 张' :
          intent === 'next' ? '确认保存并下一张' : '确认保存本图'}</button></footer>
  </dialog>;
}
