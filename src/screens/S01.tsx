import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import AssistantBar from '../components/assistant/AssistantBar';
import type { AssistantSession } from '../components/assistant/useSession';
import { displayName as datasetDisplayName } from '../components/datasets/types';
import '../components/assistant/assistant.css';
import SessionScope from '../components/assistant/SessionScope';
import ProjectManager from '../components/assistant/ProjectManager';
import ExperimentHistory from '../components/assistant/ExperimentHistory';
import WorkViewer, { type ViewerTarget } from '../components/assistant/WorkViewer';
import WorkflowGuidePanel from '../components/assistant/WorkflowGuidePanel';
import SpectralTablesPanel from '../components/assistant/SpectralTablesPanel';
import { type GuideTaskStatuses, type GuideTaskUpdate } from '../components/assistant/workflow-guide';
import { useSidebarResize } from '../components/assistant/useSidebarResize';

import { SampleEvaluationRevisions, sampleEvaluationRevisions } from '../components/assistant/ExperimentResults';

const tabs = {guide:'对话', tables:'项目 CSV', history:'历史与模型', viewer:'查看器', context:'上下文'} as const;
type WorkTab = keyof typeof tabs;
const localTime = new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
export default function S01({ session }: { session: AssistantSession }) {
  const { enabled, state, runtime, workspace, selected, selectedChoice, displayName, choices } = session;
  const [tab,setTab] = useState<WorkTab>('guide');
  const [collapsed,setCollapsed] = useState(false);
  const sidebarResize = useSidebarResize(collapsed);
  const [viewer,setViewer] = useState<{owner:string|undefined;target:ViewerTarget}|null>(null);
  const sessionId = session.active?.id;
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const [taskStatuses,setTaskStatuses] = useState<{owner?:string; tasks:GuideTaskStatuses}>({tasks:{}});
  const tasks = taskStatuses.owner === sessionId ? taskStatuses.tasks : undefined;
  const [extractionOpen,setExtractionOpen] = useState(false);
  const onTaskStatus = useCallback<GuideTaskUpdate>((owner, id, status, experimentId) => {
    setTaskStatuses(previous => {
      const tasks = previous.owner === owner ? previous.tasks : {};
      const archive = experimentId ?? undefined;
      return tasks[id]?.status === status && tasks[id]?.experimentId === archive
        ? previous : {owner, tasks: {...tasks, [id]: {status, experimentId: archive}}};
    });
  }, []);
  const [confirmRemoval,setConfirmRemoval] = useState<string|null>(null);
  const previousSession = useRef(sessionId);
  useEffect(()=>{
    if (previousSession.current && previousSession.current!==sessionId) {
      setViewer(null);setTab('guide');setCollapsed(false);setConfirmRemoval(null);setExtractionOpen(false);
    }
    previousSession.current=sessionId;
  },[sessionId]);
  const sessionButtonsDisabled = session.sessionControlsDisabled || session.sessionsLoading || !session.projectId;
  function openTab(next:WorkTab) {
    setTab(next);
    setCollapsed(false);
    if(next==='history'&&!sessionId&&!sessionButtonsDisabled)session.startNew();
  }
  function openViewer(target:ViewerTarget) {
    setViewer({owner:sessionId,target});
    openTab('viewer');
  }
  function fillComposer(prompt: string) {
    setTab('guide');
    session.setContent(prompt);
    const input = composerRef.current;
    if (!input) return;
    requestAnimationFrame(() => {
      if (composerRef.current === input && input.value === prompt) {
        input.focus();
        input.setSelectionRange(prompt.length, prompt.length);
      }
    });
  }
  const sampleRevisions = useMemo(() => sampleEvaluationRevisions(state.entries), [state.entries]);
  return <SampleEvaluationRevisions.Provider value={sampleRevisions}><section ref={sidebarResize.rootRef} style={sidebarResize.style} className="assistant-s01" data-drawer={collapsed?'closed':'compact'} data-resizing={sidebarResize.resizing||undefined} aria-label="S01 全屏助手">
    <aside className="assistant-s01-left" aria-label="会话">
      <ProjectManager session={session} />
      <SessionScope session={session} />
      <h3 className="agent-side-title">本项目的对话</h3>
      <button type="button" className="agent-primary" disabled={sessionButtonsDisabled} onClick={session.startNew}>新建对话</button>
      <p className="agent-side-hint">沿用本项目数据，单独保存消息和方案。</p>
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
                <button type="button" disabled={sessionButtonsDisabled} onClick={()=>void session.archiveSession(item.id)
                  .then(removed=>{if(removed)setConfirmRemoval(null);})}>
                  {session.archivingSessionId===item.id?'正在移除…':'确认移除'}</button>
                <button type="button" disabled={session.archivingSessionId===item.id} onClick={()=>{setConfirmRemoval(null);session.clearSessionsError();}}>取消</button>
              </div>:<button type="button" className="agent-session-remove-link" aria-label={'移除 '+title}
                disabled={sessionButtonsDisabled} onClick={()=>setConfirmRemoval(item.id)}>移除</button>}
            </li>;
          })}
        </ul>
        {session.sessionsLoading&&<p className="agent-side-hint" role="status">正在加载会话…</p>}
        {!session.sessions.length&&!session.sessionsLoading&&!session.sessionsError&&<p className="agent-side-hint">{session.projectId ? '本项目还没有对话。可以直接发送消息。' : '创建项目后即可开始对话。'}</p>}
      </div>
      {session.sessionsError&&<div className="agent-session-error"><p role="alert">{session.sessionsError}</p>
        {!session.sessions.length&&<button type="button" disabled={sessionButtonsDisabled}
          onClick={()=>void session.refreshSessions()}>重试加载</button>}</div>}
      {session.sessionsCursor&&<button type="button" disabled={sessionButtonsDisabled}
        onClick={()=>void session.loadMoreSessions()}>加载更多</button>}
    </aside>
    <div className="assistant-s01-mid">
        <nav className="work-tabs" aria-label="工作区视图">
          {Object.entries(tabs).map(([key,title])=><button key={key} aria-pressed={tab===key}
            onClick={()=>openTab(key as WorkTab)}>{title}</button>)}
        </nav>
      <div className="assistant-chat-view" hidden={tab!=='guide'}>
        <AssistantBar session={session} active={tab === 'guide'} onHistory={()=>openTab('history')} onViewer={openViewer} composerRef={composerRef} onTaskStatus={onTaskStatus}
          onOpenExtraction={()=>{setExtractionOpen(true);openTab('tables');}}/>
      </div>
      {tab!=='guide'&&<div className="work-panel assistant-main-view">
        {tab==='tables'&&(session.projectId?<SpectralTablesPanel key={session.projectId+':'+session.selectionEpoch}
          session={session} openExtraction={extractionOpen} onConversation={()=>openTab('guide')}/>:<p>请先创建或选择项目。</p>)}
        {tab==='history'&&(sessionId?<ExperimentHistory key={sessionId} sessionId={sessionId} enabled={enabled}
          onInfer={modelId=>fillComposer('使用模型 '+modelId+' 进行推理，数据目录为')}
          onAction={session.sendAction}
          onInferenceView={(result,fileIndex)=>openViewer({kind:'inference',result,fileIndex})}/>
          :<p role="status">{session.loading?'正在打开历史实验…':'会话尚未就绪。'}</p>)}
        {tab==='viewer'&&<WorkViewer key={sessionId} target={viewer?.owner===sessionId?viewer?.target??null:null}
          sessionId={sessionId} onOpen={openViewer} enabled={enabled&&!state.busy&&!state.pending}
          send={session.sendAction}/>}
        {tab==='context'&&<>
      <SessionScope session={session} compact />
      <p className="assistant-context" aria-label="当前对话对象">{workspace.cube_id
        ? `当前数据：${(selected && datasetDisplayName(selected)) || selectedChoice?.label || displayName || workspace.cube_id.slice(0, 8)}${workspace.gesture_ref ? ' · 已带入最近的画布提示' : ''}`
        : '可在工作台选择数据，或直接告诉助手要处理哪份数据。'}</p>
      <p className="assistant-runtime" aria-label="当前编排版本">{runtime?.skill_name
        ? `当前编排：${runtime.skill_name} · 工具目录 v${runtime.tool_catalogue_version} · 当前会话 ${session.active?.effective_tool_count ?? runtime.tool_count} 个工具`
        : '当前编排版本读取中…'}</p>
      {choices.length > 0 && <section className="assistant-datasets" aria-label="对话中的数据集选择">
        <p>可按序号选择，也可以继续说“第一个”或数据名称。</p>
        <ol>{choices.map(choice => <li key={choice.id}>
          <button disabled={!enabled || state.busy || !!state.pending} aria-pressed={workspace.cube_id === choice.id}
            onClick={() => { void session.selectCube(choice.id); }}>
            {choice.index}号 · {choice.label} · {choice.id.slice(0, 8)}
          </button>
          <details><summary>数据引用</summary><code>{choice.id}</code></details>
        </li>)}</ol>
      </section>}
        </>}
        </div>}
    </div>
    {collapsed&&<button className="work-drawer-toggle" aria-expanded={false} onClick={()=>setCollapsed(false)}>算子模板</button>}
    <div className="assistant-sidebar-frame" hidden={collapsed}>
    {!collapsed&&<div className="assistant-sidebar-resizer" {...sidebarResize.separatorProps}/>}
    <aside className="assistant-s01-right" id={sidebarResize.sidebarId} aria-label="工作侧栏" hidden={collapsed}>
      <header className="work-tabs"><strong>引导与算子</strong><button type="button" aria-label="收起工作侧栏" onClick={()=>setCollapsed(true)}>收起</button></header>
      <div className="work-panel"><WorkflowGuidePanel key={session.projectId+':'+(sessionId??'new')} session={session}
        tasks={tasks} onFill={fillComposer} onTables={()=>openTab('tables')}/></div>
    </aside>
    </div>
  </section></SampleEvaluationRevisions.Provider>;
}
