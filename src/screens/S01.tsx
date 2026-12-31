import { ShellPanels } from '../shell/AppShell';
import { useContext, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {useSampling} from '../components/assistant/SamplingCard';
import {reviewLinks,type ReviewKind} from '../components/assistant/ProjectWelcome';
import AssistantBar from '../components/assistant/AssistantBar';
import type { AssistantSession } from '../components/assistant/useSession';
import { displayName as datasetDisplayName } from '../components/datasets/types';
import '../components/assistant/assistant.css';
import SessionScope from '../components/assistant/SessionScope';
import AssistantSidebar from '../components/assistant/AssistantSidebar';
import ExperimentHistory from '../components/assistant/ExperimentHistory';
import WorkViewer, { type ViewerTarget } from '../components/assistant/WorkViewer';
import ObjectPanel from '../components/assistant/ObjectPanel';
import ContextActions from '../components/assistant/WorkflowGuidePanel';
import ToolPanel from '../components/assistant/ToolPanel';
import {pages,type Destination} from '../components/assistant/sidebar-catalog';
import '../components/assistant/tool-panel.css';
import PreprocessingEditorCard from '../components/assistant/PreprocessingEditorCard';
import RegressionPlanCard from '../components/assistant/RegressionPlanCard';
import {ExplorationActivity, ExplorationHistory} from '../components/exploration/Exploration';
import SpectralTablesPanel from '../components/assistant/SpectralTablesPanel';
import { type GuideTaskStatuses, type GuideTaskUpdate } from '../components/assistant/workflow-guide';
import { useSidebarResize } from '../components/assistant/useSidebarResize';

import { SampleEvaluationRevisions, sampleEvaluationRevisions } from '../components/assistant/ExperimentResults';

const tabs = {guide:'对话', tables:'项目光谱表', history:'历史与模型', recipe:'配方', regression:'回归方案', viewer:'查看器', context:'上下文'} as const;
type WorkTab = keyof typeof tabs;
const sideKey='spectrumagent.assistant.work-tab';
export default function S01({ session, initialTab = 'guide',resetEpoch = 0,onData,onResult,onResults,onPage }: { session: AssistantSession; initialTab?: 'guide' | 'tables' | 'recipe';resetEpoch?: number;onPage(page:typeof pages[keyof typeof pages]):void;onData():void;onResult(result:import('../components/project-results/api').ResultRef|null):void;onResults(run?:string):void }) {
  const { enabled, state, runtime, workspace, selected, selectedChoice, displayName, choices } = session;
  const [tab,setTab] = useState<WorkTab>(initialTab);
  useEffect(()=>setTab(initialTab),[initialTab,resetEpoch]);
  const panels=useContext(ShellPanels);
  const collapsed=!panels.guide;
  const menuOpen=panels.left;
  const sidebarResize = useSidebarResize(collapsed);
  const [tools,setTools]=useState(()=>{
    try{return !['guide','context'].includes(localStorage.getItem(sideKey)??'');}catch{return true;}
  });

  function switchSide(showTools:boolean){
    setTools(showTools);
    try{localStorage.setItem(sideKey,showTools?'tools':'context');}catch{/* In-memory preference. */}
  }
  function openToolPage(target:Destination){
    if(!session.isCurrentEpoch(session.selectionEpoch))return;
    if(window.innerWidth<1060)panels.showGuide(false);
    switch(target){
      case 'tables':case 'context':case 'history':case 'regression':case 'recipe':return openTab(target);
      case 'training':case 'inference':case 'study':case 'train':return navigateGuide(target);
      case 'sampling':return openSampling('resume');
      case 'data':return onData();
      case 'results':return onResults();
      default:return onPage(pages[target]);
    }
  }
  const [viewer,setViewer] = useState<{owner:string|undefined;project:typeof session.projectId;target:ViewerTarget}|null>(null);
  const sessionId = session.active?.id;
  const historySession = session.activeSessionId ?? sessionId;
  const [explorationId,setExplorationId]=useState('');
  useEffect(()=>{setExplorationId('');},[session.projectId]);
  const exploration=useMemo(()=>({id:explorationId,setId:setExplorationId}),[explorationId]);
  const [historyError,setHistoryError] = useState(false);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const [taskStatuses,setTaskStatuses] = useState<{owner?:string; tasks:GuideTaskStatuses}>({tasks:{}});
  const tasks = taskStatuses.owner === sessionId ? taskStatuses.tasks : undefined;
  const sampling=useSampling(session);
  function openSampling(mode:'open'|'resume'|'new'='open'){
    openTab('guide');
    void sampling.act(mode==='new'?{kind:'sampling_open',all_saved:true}:mode);
  }
  const onTaskStatus = useCallback<GuideTaskUpdate>((owner, id, status, experimentId) => {
    if(owner!==sessionId||!session.isCurrentEpoch(session.selectionEpoch))return;
    setTaskStatuses(previous => {
      const tasks = previous.owner === owner ? previous.tasks : {};
      const archive = experimentId ?? undefined;
      return tasks[id]?.status === status && tasks[id]?.experimentId === archive
        ? previous : {owner, tasks: {...tasks, [id]: {status, experimentId: archive}}};
    });
  }, [sessionId,session.selectionEpoch]);
  const projectView=viewer?.project===session.projectId&&(viewer?.target.kind==='local_file'||viewer?.target.kind==='spectral_table');
  useEffect(()=>{setViewer(prev=>prev?.project===session.projectId?prev:null);},[session.projectId]);
  const previousSession = useRef(sessionId);
  useEffect(()=>{
    if (previousSession.current && previousSession.current!==sessionId) {
      if(!projectView){setViewer(null);setTab('guide');}
    }
    previousSession.current=sessionId;
  },[sessionId]);
  const sessionButtonsDisabled = session.sessionControlsDisabled || session.sessionsLoading || !session.projectId;
  function openTab(next:WorkTab) {
    if(next==='context'){switchSide(false);panels.showGuide(true);return;}
    setHistoryError(false);
    setTab(next);
  }
  useEffect(()=>{
    if(tab!=='history'||historySession||sessionButtonsDisabled||historyError)return;
    let current=true;
    void session.ensureSession().catch(()=>{
      if(current&&session.isCurrentEpoch(session.selectionEpoch))setHistoryError(true);
    });
    return ()=>{current=false;};
  },[tab,historySession,sessionButtonsDisabled,historyError,session.selectionEpoch,session.projectId]);
  const sendFromTab: typeof session.sendAction = action => {
    openTab('guide');
    return session.sendAction(action);
  };
  function openViewer(target:ViewerTarget) {
    setViewer({owner:sessionId,project:session.projectId,target});
    openTab('viewer');
  }
  const [locate,setLocate]=useState<{kind:ReviewKind;epoch:number;before?:number|null}>();
  useEffect(()=>{
    if(!locate||tab!=='guide')return;
    if(!session.isCurrentEpoch(locate.epoch)||!reviewLinks(session).includes(locate.kind)){
      setLocate(undefined);
      return;
    }
    const card=composerRef.current?.closest('.assistant-bar')?.querySelector<HTMLElement>('[data-current="'+locate.kind+'"]');
    if(card){
      card.focus({preventScroll:true});
      card.scrollIntoView({block:'start'});
      setLocate(undefined);
    }else if(session.historyBefore!=null&&locate.before!==session.historyBefore&&!session.loading){
      setLocate({...locate,before:session.historyBefore});
      void session.loadOlder();
    }
  },[locate,tab,session.historyBefore,session.loading,state.entries,session.selectionEpoch]);
  function navigateGuide(target:import('../components/assistant/workflow-guide').Destination){
    const intake=session.active?.current_intake;
    if(target==='data')return onData();
    if(target==='models')return openTab('history');
    if(target==='result')return onResult(null);
    openTab('guide');
    if(target==='train')return session.setTrainingPicker(true);
    if(target==='prediction')return void session.sendAction({kind:'inference_view_latest'});
    if(target==='manual'||target==='auto'){
      if(intake?.stage==='imported'){
        const facts=session.active?.annotation_brief;
        return void session.sendAction({kind:target==='manual'?'intake_enter_annotation':
          facts?.selected&&!facts.expired?'intake_preview_chosen':'intake_preview_auto',intake_id:intake.id});
      }
      if(target==='manual')return void session.openAnnotation(session.records.filter(row=>!('available' in row)||row.available).map(r=>r.id));
      return session.openAnnotationOverview?.(true);
    }
    if(target==='training'||target==='inference'||target==='study'){
      setLocate({kind:target,epoch:session.selectionEpoch});
      return;
    }
    const field=composerRef.current;
    requestAnimationFrame(()=>{
      if(!field||field!==composerRef.current||!session.isCurrentEpoch(session.selectionEpoch))return;
      const selector=target==='task'?'.auto-job-card':'[data-current="'+target+'"]';
      const node=field.closest('.assistant-bar')?.querySelector(selector);
      if(node)node.scrollIntoView({block:'center'});
      else void session.refreshSession();
    });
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
  return <SampleEvaluationRevisions.Provider value={sampleRevisions}><section ref={sidebarResize.rootRef} style={sidebarResize.style} className="assistant-s01" data-menu={menuOpen?'open':'closed'} data-drawer={collapsed?'closed':'compact'} data-resizing={sidebarResize.resizing||undefined} aria-label="S01 全屏助手">
    <AssistantSidebar session={session} sessionButtonsDisabled={sessionButtonsDisabled} />
    <ExplorationActivity.Provider value={exploration}>
    <div className="assistant-s01-mid">
      <header className="studio-workbar">
        <nav className="studio-worktabs" aria-label="工作区视图">
          {Object.entries(tabs).map(([key,title])=><button key={key} type="button"
            aria-pressed={tab===key}
            onClick={()=>openTab(key as WorkTab)}>{title}</button>)}
        </nav>
      </header>
      <div className="assistant-chat-view" hidden={tab!=='guide'}>
        {locate&&locate.epoch===session.selectionEpoch&&<div role="status">
          {session.historyBefore!=null?'正在查找本对话的方案…':'没有找到匹配当前修订的卡片，请在对话上下文中核对方案状态。'}
          <button onClick={()=>setLocate(undefined)}>关闭</button></div>}
        <AssistantBar session={session} onReview={navigateGuide} onData={onData} onTables={()=>openTab('tables')} onResult={onResult} active={tab === 'guide'} onHistory={()=>openTab('history')} onViewer={openViewer} composerRef={composerRef} onTaskStatus={onTaskStatus}
          sampling={sampling} onOpenExtraction={openSampling}/>
      </div>
      {tab!=='guide'&&<div className="work-panel assistant-main-view">
        {tab==='recipe'&&<PreprocessingEditorCard key={sessionId+':'+session.selectionEpoch} session={session}
          kind="recipe" onClose={()=>openTab('guide')}/>}
        {tab==='regression'&&(session.active?.regression_rebuild?.status==='draft'?
          <button onClick={()=>onResults(session.active?.regression_rebuild?.source)}>继续核对重建范围，组装完整方案</button>:
          <RegressionPlanCard key={sessionId+':'+session.selectionEpoch} session={session} onClose={()=>openTab('guide')}/>)}
        {(tab==='history'||tab==='tables')&&session.projectId&&<ExplorationHistory key={session.projectId+':'+tab}/>}
        {tab==='tables'&&(session.projectId?<SpectralTablesPanel key={session.projectId+':'+session.selectionEpoch}
          session={session} onViewTable={(tableId,name)=>openViewer({kind:'spectral_table',tableId,name})}
          samplingStatus={sampling.status} onSampling={openSampling} onConversation={()=>openTab('guide')}/>:<p>请先创建或选择项目。</p>)}
        {tab==='history'&&(historySession?<ExperimentHistory key={historySession} sessionId={historySession} enabled={enabled}
          bandsDisabled={!session.canSend||!!state.pending}
          onAction={sendFromTab}
          onInferenceView={(result,fileIndex,voting)=>openViewer({kind:'inference',result,fileIndex,voting})}/>
          :historyError?<p role="alert">无法打开历史实验。<button onClick={()=>openTab('history')}>重试</button></p>
          :<p role="status">{session.projectId?'正在打开历史实验…':'请先创建或选择项目。'}</p>)}
        {tab==='viewer'&&<WorkViewer key={projectView?session.projectId:sessionId}
          target={viewer?.project===session.projectId&&(projectView||viewer?.owner===sessionId)?viewer?.target??null:null}
          sessionId={sessionId} onAnnotate={()=>session.openAnnotationOverview?.()} onOpen={openViewer} enabled={enabled&&!state.busy&&!state.pending}
          send={sendFromTab}/>}
        </div>}
    </div>
    </ExplorationActivity.Provider>
    <div className="assistant-sidebar-frame" hidden={collapsed}>
    {!collapsed&&<div className="assistant-sidebar-resizer" {...sidebarResize.separatorProps}/>}
    <aside className="assistant-s01-right" id={sidebarResize.sidebarId} aria-label="工作侧栏" hidden={collapsed}>
      <header className="work-tabs side-tabs">
        <button type="button" aria-pressed={tools} onClick={()=>switchSide(true)}>算子与工具</button>
        <button type="button" aria-pressed={!tools} onClick={()=>switchSide(false)}>对话上下文</button>
        <button type="button" aria-label="收起工作侧栏" onClick={()=>panels.showGuide(false)}>×</button>
      </header>
      <ToolPanel key={JSON.stringify([session.generation,session.projectId,sessionId,session.selectionEpoch])}
        onVote={(result,fileIndex,voting)=>{
          if(!session.isCurrentEpoch(session.selectionEpoch))return;
          if(window.innerWidth<1060)panels.showGuide(false);
          openViewer({kind:'inference',result,fileIndex,voting});
        }}
        session={session} active={tools&&!collapsed} onFill={fillComposer} onOpen={openToolPage}/>
      <div className="work-panel" hidden={tools}>
        <ObjectPanel key={JSON.stringify([session.generation,session.projectId,sessionId,session.selectionEpoch])}
          session={session} active={!collapsed&&!tools} onEdit={()=>{setTab('guide');if(window.innerWidth<1060)panels.showGuide(false);}} input={composerRef}/>
        <details className="context-runtime"><summary>当前对象与运行信息</summary>
      <SessionScope session={session} compact />
      <p className="assistant-context" aria-label="当前对话对象">{workspace?.cube_id
        ? `当前数据：${(selected && datasetDisplayName(selected)) || selectedChoice?.label || displayName || workspace.cube_id.slice(0, 8)}${workspace.gesture_ref ? ' · 已带入最近的画布提示' : ''}`
        : '可在工作台选择数据，或直接告诉助手要处理哪份数据。'}</p>
      <p className="assistant-runtime" aria-label="当前编排版本">{runtime?.skill_name
        ? `当前编排：${runtime.skill_name} · 工具目录 v${runtime.tool_catalogue_version} · 当前会话 ${session.active?.effective_tool_count ?? runtime.tool_count} 个工具`
        : '当前编排版本读取中…'}</p>
      {choices?.length > 0 && <section className="assistant-datasets" aria-label="对话中的数据集选择">
        <p>可按序号选择，也可以继续说“第一个”或数据名称。</p>
        <ol>{choices.map(choice => <li key={choice.id}>
          <button disabled={!enabled || state.busy || !!state.pending} aria-pressed={workspace.cube_id === choice.id}
            onClick={() => { void session.selectCube(choice.id); }}>
            {choice.index}号 · {choice.label} · {choice.id.slice(0, 8)}
          </button>
          <details><summary>数据引用</summary><code>{choice.id}</code></details>
        </li>)}</ol>
      </section>}
        </details>
        <section aria-label="从项目结果继续">
          {session.active?.regression_rebuild&&<button onClick={()=>onResults(session.active?.regression_rebuild?.source)}>
            {session.active.regression_rebuild.status==='assembled'?'查看原任务与完整回归方案':'查看原任务并继续回归重建'} · 修订 {session.active.regression_rebuild.revision}
          </button>}
          {session.projectId && !session.chatScope && <button onClick={()=>onResults()}>选择历史训练结果</button>}
        </section>
        <ContextActions key={session.projectId+':'+(sessionId??'new')} session={session}
        tasks={tasks} onNavigate={target=>{if(window.innerWidth<1060)panels.showGuide(false);navigateGuide(target);}} onFill={fillComposer} onSampling={openSampling} samplingHidden={sampling.hidden}/></div>
    </aside>
    </div>
  </section></SampleEvaluationRevisions.Provider>;
}
