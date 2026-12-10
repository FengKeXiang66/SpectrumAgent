import {useEffect, useRef, useState} from 'react';
import type {AssistantSession} from './useSession';
import {agent, type ProjectDeletionPreview} from './api';
import {requestError} from './sse';
import {open} from '@tauri-apps/plugin-dialog';
import ProjectPathsPanel from '../settings/ProjectPathsPanel';
import {settings, type ProjectPaths} from '../settings/settings-forward';
import {displayProjectName} from './project-names';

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

export default function ProjectManager({session}: {session: AssistantSession}) {
  const [creating, setCreating] = useState(false), [managing, setManaging] = useState(false);
  const [name, setName] = useState(''), [confirmation, setConfirmation] = useState('');
  const [outputRoot, setOutputRoot] = useState('');
  const [pathsOpen, setPathsOpen] = useState(false);
  const [pathStatus, setPathStatus] = useState<ProjectPaths | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [preview, setPreview] = useState<ProjectDeletionPreview | null>(null);
  const previewTicket = useRef(0);
  useEffect(() => {previewTicket.current++; setPreview(null); setConfirmation(''); setError(''); setPathStatus(null);}, [session.projectId]);
  useEffect(() => {
    let active = true;
    if (session.projectId && session.enabled && !session.state.busy) {
      void settings.getProjectPaths(session.projectId).then(value => {if(active)setPathStatus(value);})
        .catch(() => {if(active)setPathStatus(null);});
    }
    return () => {active = false;};
  }, [session.projectId, session.enabled, session.state.busy, session.state.entries.length, pathsOpen]);
  const disabled = session.sessionControlsDisabled || !session.enabled || busy;
  const firstProject = !session.loading && !session.projectId && !session.projects.length;
  const allProjects = session.projects;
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
  return <section className="project-management" aria-label="项目管理">
    <header><h3>项目</h3><button type="button" disabled={disabled} aria-expanded={creating || firstProject}
      onClick={() => {setCreating(!creating); setPreview(null);}}>新建项目</button>
      <button type="button" disabled={disabled} aria-expanded={managing}
        onClick={() => {setManaging(!managing); setPreview(null);}}>管理项目</button>
      <button type="button" disabled={disabled || !session.projectId} aria-expanded={pathsOpen} onClick={() => setPathsOpen(!pathsOpen)}>保存位置</button></header>
    {pathStatus && <p className="project-storage-status" role={pathStatus.save_error || (pathStatus.output_root && !pathStatus.output_enabled) ? 'alert' : undefined}>
      {pathStatus.save_error || (pathStatus.output_root ? (pathStatus.output_enabled ? '保存到：' : '保存目录不可用：') : '尚未选择保存位置；当前使用本机目录：')}
      <code style={{display:'block',overflowWrap:'anywhere',fontSize:11}}>{pathStatus.data_root}</code>
    </p>}
    {pathsOpen && session.projectId && <ProjectPathsPanel key={session.projectId} projectId={session.projectId}/>}
    {(creating || firstProject) && <div className="project-create">
      {firstProject && <p>请先创建第一个项目。</p>}
      <label>项目名称<input value={name} maxLength={100} disabled={disabled} placeholder="例如：鸡蛋受精识别" onChange={e => setName(e.target.value)} /></label>
      <label>保存位置（必选）<input value={outputRoot} disabled={disabled} placeholder="选择用于保存项目的目录" onChange={e => setOutputRoot(e.target.value)} /></label>
      <button type="button" disabled={disabled} onClick={async () => {
        setBusy(true); setError('');
        try {const chosen = await open({directory:true,multiple:false}); if (typeof chosen === 'string') setOutputRoot(chosen);}
        catch(e) {setError(requestError(e));} finally {setBusy(false);}
      }}>浏览保存位置…</button>
      <p>在所选位置创建独立项目文件夹，保存标注 JSON、导出数据、处理产物和各对话上下文。创建后切换到新项目。</p>
      {session.projectError && <p className="agent-session-error" role="alert">{session.projectError}</p>}
      <button type="button" disabled={disabled || !name.trim() || !outputRoot.trim()} onClick={async () => {
        setBusy(true);
        try {if (await session.createProject(name.trim(), outputRoot.trim())) {setName(''); setOutputRoot(''); setCreating(false);}}
        finally {setBusy(false);}
      }}>{busy ? '正在创建…' : firstProject ? '创建项目并开始' : '创建并切换'}</button>
      {!firstProject && <button type="button" disabled={busy} onClick={() => setCreating(false)}>取消</button>}
    </div>}
    {managing && <div className="project-management-list">
      <p>项目无需完成流程即可删除，原始数据文件不受影响；正在执行或排队的任务请先停止或取消。</p>
      <button type="button" disabled={disabled} onClick={() => void session.refreshProjects()}>刷新项目列表</button>
      <ul aria-label="可用项目">{session.projects.map(project => <li key={project.id}>
        <strong>{displayProjectName(project, allProjects)}{project.id === session.projectId && '（当前）'}</strong>
        <button type="button" className="project-danger" aria-label={'删除项目 '+displayProjectName(project, allProjects)}
          disabled={disabled} onClick={() => void review(project.id)}>删除</button>
      </li>)}</ul>
      {!session.projects.length && <p>暂无项目，请先新建。</p>}
    </div>}
    {preview && <ProjectDeletionReview preview={preview} name={confirmation} disabled={disabled} onName={setConfirmation}
      onCancel={() => setPreview(null)} onConfirm={async () => {
        setBusy(true);
        try {if (await session.deleteProject(preview.id, confirmation, preview.confirmation_token)) setPreview(null);}
        finally {setBusy(false);}
      }} />}
    {error && <p className="agent-session-error" role="alert">{error}</p>}
    {session.projectError && !creating && !firstProject && <p className="agent-session-error" role="alert">{session.projectError}</p>}
  </section>;
}
