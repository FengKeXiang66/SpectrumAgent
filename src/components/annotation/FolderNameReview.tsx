import { useMemo, useState } from 'react';
import { describeAnnotationError, type Label } from './types.ts';
import { folderNames, nameKey, reviewedNames, type FolderSource } from './folderNames.ts';
import './folder-name-review.css';

type Props = {
  records: readonly FolderSource[];
  labels: Label[];
  disabled: boolean;
  showExtra?: boolean;
  previewOnly?: boolean;
  confirm(names: string[]): Promise<void>;
};

const pageSize = 20;

export default function FolderNameReview({ records, labels, disabled, confirm, showExtra = true,previewOnly }: Props) {
  const [depth, setDepth] = useState(0);
  const [page, setPage] = useState(0);
  const [open, setOpen] = useState<boolean>();
  const [drafts, setDrafts] = useState(new Map<string, { value: string; checked: boolean }>());
  const [extra, setExtra] = useState('');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [pending, setPending] = useState(false);
  const existing = useMemo(() => new Set(labels.map(label => nameKey(label.name))), [labels]);
  const groups = useMemo(() => folderNames(records, depth, existing), [records, depth, existing]);
  const missing = useMemo(() => groups.filter(row => !existing.has(nameKey(row.name))), [groups, existing]);
  const offset = Math.min(page, Math.max(0, Math.ceil(missing.length / pageSize) - 1)) * pageSize;
  const visible = missing.slice(offset, offset + pageSize);
  const entries = visible.map(row => ({ ...row, ...(
    drafts.get(row.name) ?? { value: row.name, checked: row.suggested }
  ) }));
  const additions = reviewedNames([...entries.filter(row => row.checked).map(row => row.value), extra], existing);
  const invalid = entries.some(row => row.checked && (!row.value.trim() || row.value.trim().length > 100));
  const expanded = open ?? (!labels.some(label => !label.is_background) && !!missing.length);
  const locked = disabled || pending;
  const submit = async () => {
    if (locked || invalid || !additions.length) return;
    setPending(true); setError(''); setMessage('');
    try {
      await confirm(additions);
      setMessage(previewOnly?'请查看对话中的标签预览。':'已确认 ' + additions.length + ' 个项目标签，同一项目的图片均可使用。');
      setExtra(''); setOpen(false); setPage(0); setDrafts(new Map());
    } catch (failure) { setError(describeAnnotationError(failure)); }
    finally { setPending(false); }
  };
  if (!records.length) return null;
  return <section className="folder-name-review" aria-label="从文件夹创建项目标签" onKeyDown={e => e.stopPropagation()}>
    <button type="button" disabled={locked} aria-expanded={expanded} onClick={() => setOpen(!expanded)}>
      {expanded ? '收起文件夹名称' : '从文件夹创建项目标签'}{missing.length > 0 && ' · ' + missing.length + ' 个待核对'}
    </button>
    {message && <p role="status">{message}</p>}
    {expanded && <fieldset disabled={locked}>
      <p>根据本项目全部可用图片识别。可修改名称或取消勾选。仅创建共享标签，不给图片或选区赋类。</p>
      <label>取名层级 <select value={depth} onChange={e => {
        setDepth(Number(e.target.value)); setPage(0); setDrafts(new Map()); setError('');
      }}>
        <option value={0}>自动识别</option><option value={1}>文件所在目录</option>
        <option value={2}>上一级目录</option><option value={3}>上两级目录</option>
      </select></label>
      {groups.length > missing.length && <p>已复用 {groups.length - missing.length} 个同名标签。</p>}
      {!groups.length && <p>未识别出目录名，可切换层级或手动输入。</p>}
      <div className="folder-name-rows">{entries.map(({ name, count, value, checked }) => {
        const update = (next: { checked: boolean; value: string }) => setDrafts(prev => new Map(prev).set(name, next));
        return <div className="folder-name-row" key={name}>
          <label title={name}><input type="checkbox" checked={checked} onChange={e => update({ value, checked: e.target.checked })}/>
            <span>{name} · {count} 张</span></label>
          <input type="text" aria-label={name + ' 的标签名称'} value={value} maxLength={100}
            onChange={e => update({ value: e.target.value, checked: true })}/>
        </div>;
      })}</div>
      {missing.length > pageSize && <div className="folder-name-pages">
        <button type="button" disabled={!offset} onClick={() => setPage(offset / pageSize - 1)}>上一页</button>
        {offset / pageSize + 1} / {Math.ceil(missing.length / pageSize)}
        <button type="button" disabled={offset + pageSize >= missing.length} onClick={() => setPage(offset / pageSize + 1)}>下一页</button>
      </div>}
      <div className="folder-name-actions">
        {showExtra && <input type="text" aria-label="补充项目标签" placeholder="也可手动输入类别" value={extra} maxLength={100} onChange={e => setExtra(e.target.value)}/>}
        <button type="button" disabled={invalid || !additions.length} onClick={() => void submit()}>
          {pending ? '正在处理…' : (previewOnly?'预览创建':'确认创建') + (missing.length > pageSize ? '本页' : '') + ' ' + additions.length + ' 个标签'}
        </button>
      </div>
      {invalid && <p role="alert">请填写 1 至 100 个字符的标签名，或取消勾选。</p>}
      {error && <p role="alert">{error}</p>}
    </fieldset>}
  </section>;
}
