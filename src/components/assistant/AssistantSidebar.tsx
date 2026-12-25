import { useEffect, useState } from 'react';
import type { AssistantSession } from './useSession';
import ProjectManager from './ProjectManager';
import { ProjectHelp } from './SessionScope';
import SidebarIcon from './SidebarIcon';
import './sidebar.css';

const localTime = new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});

export default function AssistantSidebar({ session, sessionButtonsDisabled: fallbackDisabled,children }: {
  session: AssistantSession; sessionButtonsDisabled: boolean; children?: React.ReactNode;
}) {
  const sessionButtonsDisabled = session.sessionSwitchDisabled ?? fallbackDisabled;
  const { state } = session;
  const [confirmRemoval, setConfirmRemoval] = useState<string | null>(null);
  useEffect(() => setConfirmRemoval(null), [session.projectId, session.activeSessionId]);

  return <aside className="assistant-s01-left" aria-label="会话">
    <ProjectManager session={session} />
    {children}
    <header className="side-heading"><h3><SidebarIcon name="chat" size={18} />项目对话</h3></header>
    {session.projectId && <button type="button" className="agent-primary side-new-session" disabled={sessionButtonsDisabled}
      onClick={session.startNew}><SidebarIcon name="plus" size={17} />新建对话</button>}
    <div className="agent-session-scroll">
      <ul className="agent-session-list" aria-label="本项目的历史对话">
        {session.sessions.map(item=>{
          const title = item.title || '新会话 · '+item.id.slice(0,8);
          const current = item.id===session.activeSessionId;
          const running = item.request?.status==='running' || current&&state.busy;
          const pending = item.pending || current&&!!state.pending;
          const date = new Date(item.updated_at);
          return <li className="agent-session-item" key={item.id} data-active={current}>
            <button type="button" className="agent-session-open" disabled={sessionButtonsDisabled}
              aria-current={current?'true':undefined} onClick={()=>{setConfirmRemoval(null);void session.switchSession(item.id);}}>
              <span className="agent-session-name" title={title}>{title}</span>
              <small><time dateTime={item.updated_at}>{Number.isNaN(date.valueOf())?'—':localTime.format(date)}</time>
                {running&&<span className="agent-session-badge">执行中</span>}
                {pending&&<span className="agent-session-badge is-pending">待确认</span>}
              </small>
            </button>
            {confirmRemoval===item.id?<div className="agent-session-remove">
              <p>无需完成流程即可移除。仅从列表隐藏，保留项目数据、实验、模型和报告。</p>
              <button type="button" disabled={sessionButtonsDisabled || running} onClick={()=>void session.archiveSession(item.id)
                .then(removed=>{if(removed)setConfirmRemoval(null);})}>
                {session.archivingSessionId===item.id?'正在移除…':'确认移除'}</button>
              <button type="button" disabled={session.archivingSessionId===item.id} onClick={()=>{setConfirmRemoval(null);session.clearSessionsError();}}>取消</button>
            </div>:<button type="button" className="agent-session-remove-link" aria-label={'移除 '+title} title="从列表移除"
              disabled={sessionButtonsDisabled || running} onClick={()=>setConfirmRemoval(item.id)}><SidebarIcon name="archive" size={15} /></button>}
          </li>;
        })}
      </ul>
      {session.sessionsLoading&&<p className="agent-side-hint" role="status">正在加载会话…</p>}
      {!session.sessions.length&&!session.sessionsLoading&&!session.sessionsError&&<div className="side-empty">
        <SidebarIcon name="chat" size={22} />
        <p>{session.projectId ? '发送第一条消息，开始对话' : '创建项目后即可开始对话'}</p>
      </div>}
    </div>
    {session.sessionsError&&<div className="agent-session-error"><p role="alert">{session.sessionsError}</p>
      {!session.sessions.length&&<button type="button" disabled={sessionButtonsDisabled}
        onClick={()=>void session.refreshSessions()}>重试加载</button>}</div>}
    {session.sessionsCursor&&<button type="button" disabled={sessionButtonsDisabled}
      onClick={()=>void session.loadMoreSessions()}>加载更多</button>}
    <ProjectHelp />
  </aside>;
}
