import type { AssistantSession } from './useSession';
import {displayProjectName} from './project-names';
import SidebarIcon from './SidebarIcon';

export function currentProjectName(session: AssistantSession) {
  if (!session.projectId && !session.loading) return '尚未创建项目';
  const project = session.projects.find(project => project.id === session.projectId);
  return (project && displayProjectName(project, session.projects))
    || (session.active?.project_id === session.projectId && session.active?.project_name) || '项目读取中…';
}

export default function SessionScope({session, compact = false}: {session: AssistantSession; compact?: boolean}) {
  const detail = session.active;
  const disabled = !session.enabled || session.sessionControlsDisabled || session.state.busy || session.loading
    || detail?.request?.status === 'running';
  const count = session.loading || !session.projectId ? undefined : session.catalogPhase !== undefined
    ? session.catalogPhase === 'ready' ? session.records.length : undefined
    : detail?.project_id === session.projectId ? detail?.total_members : undefined;
  const tableCount=session.projects.find(project=>project.id===session.projectId)?.table_count??0;
  const dataLabel = (count !== undefined ? `项目数据：${count} 个数据集` : '项目数据：待核对')+(tableCount?` · ${tableCount} 个光谱表`:'');
  const interrupted = detail?.request?.status === 'interrupted';
  if (compact) return <span className="project-scope-compact" aria-label="当前会话范围">
    项目：{currentProjectName(session)} · {dataLabel}
    {interrupted && <strong> · 请求中断，须核对已知执行结果后明确继续</strong>}
  </span>;
  return <section className="project-scope" aria-label="项目与对话">
    <label className="project-scope-label">
      <select aria-label="当前项目" title={currentProjectName(session)} value={session.projectId} disabled={disabled || !session.projects.length}
        onChange={event => void session.changeProject(event.target.value)}>
        {!session.projectId && <option value="">{session.loading ? '项目读取中…' : '选择项目'}</option>}
        {session.projects.map(project => <option key={project.id} value={project.id}>{displayProjectName(project, session.projects)}</option>)}
      </select>
      <SidebarIcon name="down" />
    </label>
    {session.projectId && <div className="project-data-count" aria-label="项目数据">
      <span><SidebarIcon name="data" size={15} />数据集 <b>{count ?? '—'}</b></span>
      <span><SidebarIcon name="table" size={15} />光谱表 <b>{session.loading?'—':tableCount}</b></span>
    </div>}
    {session.catalogPhase === 'error' && <p role="alert">数据集数量暂时无法读取。</p>}
  </section>;
}

export function ProjectHelp() {
  return <details className="project-help">
    <summary><SidebarIcon name="help" />项目与对话说明<SidebarIcon name="down" size={14} /></summary>
    <p>切换项目会同时切换数据和对话。项目内共享数据、标签、配方、实验和模型。</p>
    <p>打开原对话可继续上次的步骤。新对话单独保存消息和方案，无需重复导入数据。</p>
    <p>独立课题请新建项目。训练范围以方案卡中确认的样品为准。</p>
  </details>;
}
