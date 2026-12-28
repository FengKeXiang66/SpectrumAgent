import {useEffect, useRef, useState} from 'react';
import type {AssistantSession} from './useSession';
import {agent, type ProjectDeletionPreview} from './api';
import {requestError} from './sse';
import ProjectCreateForm from './ProjectCreateForm';
import ProjectPathsPanel from '../settings/ProjectPathsPanel';
import {settings, type ProjectPaths} from '../settings/settings-forward';
import {displayProjectName} from './project-names';
import SessionScope from './SessionScope';
import SidebarIcon from './SidebarIcon';

export function ProjectDeletionReview({preview, name, disabled, onName, onConfirm, onCancel}: {
  preview: ProjectDeletionPreview; name: string; disabled: boolean;
  onName(value: string): void; onConfirm(): void; onCancel(): void;
}) {
  return <section className="project-delete-review" aria-label="确认删除项目">
    <strong>删除「{preview.name}」？</strong>
    <p>{preview.dataset_count} 个数据集 · {preview.session_count} 个对话 · {preview.label_count} 个标签 · {preview.recipe_count} 个配方 · {preview.experiment_count} 个实验／寻优记录</p>
    {!!preview.table_count&&<p>另有 {preview.table_count} 个光谱表、{preview.table_run_count??0} 条建模／预测记录，将随项目一并永久删除。</p>}
    <p>项目及其全部内容将被永久删除，无法恢复。原始数据文件（ENVI 源文件）不会被删除。</p>
    <p>无需走完分析流程。未执行配置和已中断任务会随项目一并删除。</p>
    <p>删除当前项目后，会切换到其他可用项目；如果全部删除，则回到创建项目界面。</p>
    <label>输入项目名称确认<input value={name} disabled={disabled} autoComplete="off" onChange={e => onName(e.target.value)} /></label>
    <div className="work-actions">
      <button type="button" className="project-danger" disabled={disabled || name !== preview.name} onClick={onConfirm}>永久删除项目</button>
      <button type="button" disabled={disabled} onClick={onCancel}>取消</button>
    </div>
  </section>;
}

type Panel = 'create' | 'manage' | 'paths';
const panelTitles = { create: '新建项目', manage: '管理项目', paths: '保存位置' };

export default function ProjectManager({session}: {session: AssistantSession}) {
  const [panel, setPanel] = useState<Panel | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const [confirmation, setConfirmation] = useState('');
  const [pathStatus, setPathStatus] = useState<ProjectPaths | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [preview, setPreview] = useState<ProjectDeletionPreview | null>(null);
  const previewTicket = useRef(0);
  useEffect(() => {
    previewTicket.current++;
    setPreview(null); setConfirmation(''); setError(''); setPathStatus(null);
  }, [session.projectId]);
  useEffect(() => {
    if (!panel) return;
    const element = dialog.current!;
    element.showModal();
    if (panel === 'create') element.querySelector('input')?.focus();
    return () => element.close();
  }, [panel]);
  useEffect(() => {
    let active = true;
    if (session.projectId && session.enabled && !session.state.busy && panel !== 'paths') {
      void settings.getProjectPaths(session.projectId).then(value => {if(active)setPathStatus(value);})
        .catch(() => {if(active)setPathStatus(null);});
    }
    return () => {active = false;};
  }, [session.projectId, session.enabled, session.state.busy, session.state.entries.length, panel === 'paths']);

  const disabled = session.sessionControlsDisabled || !session.enabled || busy;
  const firstProject = !session.projectId && !session.projects.length;
  const locked = busy || session.loading;
  const storageError = pathStatus?.save_error || (pathStatus?.output_root && !pathStatus.output_enabled ? '保存目录不可用，请检查连接。' : '');
  function close() {
    previewTicket.current++;
    setPanel(null); setPreview(null); setError(''); setConfirmation('');
  }
  async function create(name: string, outputRoot?: string) {
    const id = await session.createProject(name, outputRoot);
    if (id) close();
    return id;
  }
  async function review(id: string) {
    const ticket = ++previewTicket.current;
    const epoch = session.currentEpoch();
    setBusy(true); setError(''); setPreview(null); setConfirmation('');
    try {
      const value = await agent.projectDeletionPreview(id);
      if (ticket === previewTicket.current && session.isCurrentEpoch(epoch)) setPreview(value);
    } catch (e) {if (ticket === previewTicket.current) setError(requestError(e));}
    finally {setBusy(false);}
  }
  const refresh = <button type="button" className="side-refresh" title="刷新项目列表" aria-label="刷新项目列表"
    disabled={disabled} onClick={() => void session.refreshProjects()}><SidebarIcon name="refresh" /></button>;

  return <section className="project-management" aria-label="项目管理">
    <header className="side-heading">
      <h3><SidebarIcon name="folder" size={18} />{firstProject ? '新建项目' : '当前项目'}</h3>
      {firstProject ? refresh : <button type="button" className="side-add" aria-label="新建项目"
        aria-haspopup="dialog" disabled={disabled} onClick={() => setPanel('create')}><SidebarIcon name="plus" size={15} />新建</button>}
    </header>
    {firstProject ? <ProjectCreateForm disabled={disabled} error={session.projectError} onCreate={create} /> : <>
      <SessionScope session={session} />
      <div className="side-tools">
        <button type="button" disabled={disabled} aria-haspopup="dialog" onClick={() => setPanel('manage')}>
          <SidebarIcon name="manage" />管理项目</button>
        <button type="button" disabled={disabled || !session.projectId} title={pathStatus?.data_root}
          aria-haspopup="dialog" onClick={() => setPanel('paths')}><SidebarIcon name="drive" />保存位置</button>
      </div>
      {storageError && <p role="alert">{storageError}</p>}
      {!panel && session.projectError && <p role="alert">{session.projectError}</p>}
    </>}
    {panel && <dialog ref={dialog} className="side-dialog" aria-labelledby="project-panel-title"
      onCancel={event => { event.preventDefault(); if (!locked) close(); }}>
      <header className="side-heading">
        <h3 id="project-panel-title">{preview ? '确认删除项目' : panelTitles[panel]}</h3>
        <button type="button" className="side-close" aria-label="关闭" disabled={locked} onClick={close}><SidebarIcon name="close" size={18} /></button>
      </header>
      {panel === 'create' && <ProjectCreateForm disabled={disabled} error={session.projectError} onCreate={create} onCancel={close} />}
      {panel === 'paths' && session.projectId && <ProjectPathsPanel key={session.projectId} projectId={session.projectId} onBusy={setBusy} />}
      {panel === 'manage' && !preview && <div className="project-management-list">
        <div className="side-heading"><span>共 {session.projects.length} 个项目</span>{refresh}</div>
        <ul aria-label="可用项目">{session.projects.map(project => {
          const name = displayProjectName(project, session.projects);
          return <li key={project.id}>
            <strong>{name}</strong>
            {project.id === session.projectId && <span className="side-current">当前</span>}
            <details><summary>更多</summary><button type="button" className="project-danger" aria-label={'删除项目 '+name}
              disabled={disabled} onClick={() => void review(project.id)}>删除项目</button></details>
          </li>;
        })}</ul>
        <p>删除前请先停止或取消运行中和排队中的任务。原始数据文件会保留。</p>
      </div>}
      {preview && <ProjectDeletionReview preview={preview} name={confirmation} disabled={disabled} onName={setConfirmation}
        onCancel={() => setPreview(null)} onConfirm={async () => {
          setBusy(true);
          try {if (await session.deleteProject(preview.id, confirmation, preview.confirmation_token)) close();}
          finally {setBusy(false);}
        }} />}
      {error && <p role="alert">{error}</p>}
      {panel === 'manage' && session.projectError && <p role="alert">{session.projectError}</p>}
    </dialog>}
  </section>;
}
