import { useState } from 'react';
import { open } from '@tauri-apps/plugin-dialog';
import { requestError } from './sse';

export default function ProjectCreateForm({ disabled, error, onCreate, onCancel }: {
  disabled: boolean;
  error?: string | null;
  onCreate(name: string, outputRoot?: string): Promise<string | false>;
  onCancel?(): void;
}) {
  const [name, setName] = useState('');
  const [outputRoot, setOutputRoot] = useState('');
  const [busy, setBusy] = useState<'browse' | 'create' | null>(null);
  const [localError, setLocalError] = useState('');
  const locked = disabled || busy !== null;

  async function browse() {
    if (locked) return;
    setBusy('browse');
    setLocalError('');
    try {
      const path = await open({ directory: true, multiple: false });
      if (typeof path === 'string') setOutputRoot(path);
    } catch (failure) {
      setLocalError(requestError(failure));
    } finally {
      setBusy(null);
    }
  }

  async function create() {
    if (locked || !name.trim()) return;
    setBusy('create');
    setLocalError('');
    try {
      if (await onCreate(name.trim(), outputRoot.trim() || undefined)) {
        setName('');
        setOutputRoot('');
      }
    } catch (failure) {
      setLocalError(requestError(failure));
    } finally {
      setBusy(null);
    }
  }

  return <form className="project-create" aria-label="新建项目" onSubmit={event => {
    event.preventDefault();
    void create();
  }}>
    <label>项目名称<input value={name} maxLength={100} required disabled={locked}
      placeholder="例如：材料光谱分析" onChange={event => setName(event.target.value)} /></label>
    <details>
      <summary>保存位置（可选）</summary>
      <label>项目产物目录<input value={outputRoot} disabled={locked}
        onChange={event => setOutputRoot(event.target.value)} /></label>
      <button type="button" disabled={locked} onClick={() => void browse()}>浏览目录</button>
    </details>
    <p>{outputRoot.trim() ? `将在所选目录下创建项目文件夹。当前目录为 ${outputRoot.trim()}。`
      : '默认在本机的 SpectrumAgent 数据目录下创建独立项目文件夹。'}</p>
    {(localError || error) && <p role="alert">{localError || error}</p>}
    <div className="work-actions">
      <button type="submit" className="agent-primary" disabled={locked || !name.trim()}>
        {busy === 'create' ? '正在创建…' : '创建并打开'}
      </button>
      {onCancel && <button type="button" disabled={busy !== null} onClick={onCancel}>取消</button>}
    </div>
  </form>;
}
