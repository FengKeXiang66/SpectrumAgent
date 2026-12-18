import { useEffect, useRef, useState } from 'react';
import { describeAnnotationError, type Label } from './types.ts';
import { similarColors } from './working.ts';
import FolderNameReview from './FolderNameReview.tsx';
import type { FolderSource } from './folderNames.ts';

const palette = ['#167d95', '#da7136', '#6b54c6', '#348044', '#d44977', '#bf9318'];

type Props = {
  allowManagement?: boolean;
  folders?: { records: readonly FolderSource[]; confirm(names: string[]): Promise<void> };
  labels: Label[]; selectedId: string | null; disabled: boolean; allowSelection?: boolean;
  onSelect(id: string): void; onCreate(name: string, color: string): Promise<void>; onDelete(id: string): Promise<void>;
};

export default function LabelPanel({ labels, selectedId, disabled, allowSelection = false, allowManagement = true, onSelect, onCreate, onDelete, folders }: Props) {
  const [error, setError] = useState('');
  const [name, setName] = useState('');
  const [color, setColor] = useState('');
  const suggested = color || palette.find(hex => !similarColors(hex, labels).length) || palette[labels.length % palette.length];
  const existing = labels.find(label => label.name.toLowerCase() === name.trim().toLowerCase());
  const similar = similarColors(suggested, labels);
  const [pending, setPending] = useState(false), [deleting, setDeleting] = useState<string | null>(null);
  const [manage, setManage] = useState(false);
  const [creating, setCreating] = useState(false);
  const locked = disabled || pending;
  const dialog = useRef<HTMLDialogElement>(null);
  const deletingLabel = labels.find(label => label.id === deleting);
  useEffect(() => {
    if (deletingLabel && !dialog.current?.open) dialog.current?.showModal();
  }, [deletingLabel]);
  const remove = async (id: string) => {
    if (locked) return;
    setError(''); setPending(true);
    try { await onDelete(id); setDeleting(null); }
    catch (failure) { setError(describeAnnotationError(failure)); }
    finally { setPending(false); }
  };
  return <section className="annotation-card aw-labels" aria-label="项目标签">
    <div className="aw-label-title">
      <h3>项目标签</h3>
      {!!labels.length && <>
        {allowManagement && <button type="button" disabled={locked} onClick={() => setManage(!manage)}>{manage ? '完成管理' : '管理'}</button>}
        <button type="button" disabled={locked} onClick={() => setCreating(!creating)}>{creating ? '取消' : '＋ 添加'}</button>
      </>}
    </div>
    <div className="annotation-labels">
      {labels.map(label => <div key={label.id} className="annotation-label-row"><button type="button"
        className={selectedId === label.id ? 'annotation-label selected' : 'annotation-label'}
        disabled={pending || (disabled && !allowSelection)} aria-pressed={selectedId === label.id} onClick={() => onSelect(label.id)}>
        <i className="annotation-swatch" style={{ backgroundColor: label.color_hex }} />
        <span className="annotation-label-name">{label.name}</span>
      </button>{manage && <button type="button" className="annotation-label-delete" disabled={locked}
        aria-label={`删除标签 ${label.name}`} onClick={() => { setDeleting(label.id); setError(''); }}>删除</button>}
      </div>)}
    </div>
    {!!folders?.records.length && <FolderNameReview {...folders} showExtra={false} labels={labels} disabled={locked}/>}
    {!labels.length && <p className="annotation-hint">也可手动添加类别，例如 PP 或 PE。本项目内所有图片共用。</p>}
    {(!labels.length || creating) && <form className="annotation-add-label" aria-label="添加项目标签" onKeyDown={event => event.stopPropagation()}
      onSubmit={async event => {
        event.preventDefault();
        if (locked || !name.trim()) return;
        setPending(true); setError('');
        try { await onCreate(name.trim(), suggested); setName(''); setColor(''); setCreating(false); }
        catch (failure) { setError(describeAnnotationError(failure)); }
        finally { setPending(false); }
      }}>
      <input aria-label="标签名称" placeholder="标签名称" value={name} disabled={locked}
        onChange={event => { setName(event.target.value); setError(''); }} />
      <input aria-label="标签颜色" type="color" value={existing?.color_hex ?? suggested}
        disabled={locked || !!existing} onChange={event => setColor(event.target.value)} />
      <button type="submit" disabled={locked || !name.trim()}>{existing ? '选用已有标签' : '添加并选中'}</button>
      {!existing && !!similar.length && <small>颜色与“{similar[0].name}”相近，可换色以便区分。</small>}
    </form>}
    {error && <p role="alert" className="annotation-error">{error}</p>}
    {deletingLabel && <dialog ref={dialog} className="annotation-label-confirm" aria-labelledby="delete-label-title"
      onKeyDown={event => event.stopPropagation()} onCancel={event => { if (pending) event.preventDefault(); else setDeleting(null); }}>
      <h4 id="delete-label-title">永久删除“{deletingLabel.name}”？</h4>
      <p>将清除所有图片当前工作态中该标签的标注及样品关联，删除后无法恢复。已经保存的 JSON 结果及其中的类别信息会保留。</p>
      <button type="button" disabled={locked} onClick={() => { void remove(deletingLabel.id); }}>永久删除</button>
      <button type="button" disabled={locked} autoFocus onClick={() => setDeleting(null)}>取消</button>
      {error && <p role="alert" className="annotation-error">{error}</p>}
    </dialog>}
  </section>;
}
