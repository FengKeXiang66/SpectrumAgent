import { useEffect, useRef, useState } from 'react';
import { describeError, type CatalogRecord, type DatasetTransport, type RelinkRequest, type RelinkResult } from './types';

const levels = { full: '完整内容一致', sample: '头文件和数据抽样一致', metadata: '旧记录仅能核对元数据', blocked: '跳过' };

export default function RelinkDialog({ rows, api, projectId, onClose, onApplied }: {
  rows: CatalogRecord[]; api: DatasetTransport; projectId: string;
  onClose(): void; onApplied(ids: string[]): void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [accepted, setAccepted] = useState(false);
  const [preview, setPreview] = useState<{ request: RelinkRequest; result: RelinkResult }>();
  const items = preview?.result.items ?? [];
  const count = items.filter(item => item.level !== 'blocked').length;
  const partial = items.some(item => item.level === 'sample' || item.level === 'metadata');
  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  const choose = async (directory: boolean) => {
    setBusy(true);
    try {
      const path = await api.chooseSource(directory);
      if (!path) return;
      setError(''); setAccepted(false); setPreview(undefined);
      const request = { project_id: projectId, cube_ids: rows.map(row => row.id), path, directory };
      const result = await api.relink(request);
      setPreview({ request, result });
    } catch (failure) { setError(describeError(failure)); }
    finally { setBusy(false); }
  };
  const confirm = async () => {
    if (!preview || busy || !count || (partial && !accepted)) return;
    setBusy(true); setError('');
    try {
      const result = await api.relink({ ...preview.request, preview_token: preview.result.preview_token, accept_partial: accepted });
      onApplied(result.applied);
    } catch (failure) {
      setError(describeError(failure)); setPreview(undefined);
    } finally { setBusy(false); }
  };
  return <dialog className="dataset-dialog dataset-relink" ref={dialog} aria-labelledby="relink-title"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <h3 id="relink-title">重新定位源文件 · {rows.length} 项</h3>
    <p>移动硬盘刚接回时，可先取消并重新扫描。文件已移动时，请选新位置，保持头文件、数据文件的名称和相对目录不变。</p>
    {!preview && <ul>{rows.map(row => <li key={row.id}><code>{row.source_path}</code></li>)}</ul>}
    <div className="dataset-toolbar">
      {rows.length === 1 && <button disabled={busy} onClick={() => void choose(false)}>选择同名头文件</button>}
      <button disabled={busy} onClick={() => void choose(true)}>选择新的公共目录</button>
    </div>
    {busy && <p role="status">正在核对源文件，大图像可能需要一些时间…</p>}
    {error && <p role="alert">{error}</p>}
    {preview && <>
      <p>原公共目录 <code>{preview.result.old_root}</code></p>
      <strong>可重连 {count} 项，跳过 {items.length - count} 项</strong>
      <ul>{items.map(item => <li key={item.cube_id}>
        <b>{levels[item.level]}</b> {item.reason}
        <code>{item.source}</code><code>→ {item.target}</code>
        {item.data_path && <code>配套文件 {item.data_path}</code>}
      </li>)}</ul>
      {partial && <label><input type="checkbox" checked={accepted} disabled={busy}
        onChange={event => setAccepted(event.target.checked)} />部分文件缺少完整内容校验，同规格图像可能来自不同样品。我已核实这些文件属于原样品。</label>}
    </>}
    <div className="dataset-dialog-actions">
      <button type="button" disabled={busy} onClick={onClose}>取消</button>
      <button type="button" disabled={busy || !count || (partial && !accepted)} onClick={() => void confirm()}>确认重连 {count} 项</button>
    </div>
  </dialog>;
}
