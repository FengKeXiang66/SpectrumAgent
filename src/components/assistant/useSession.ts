import type {RefObject as ObjectInputRef} from 'react';
import type {SessionObject} from './api';
import {insertObject,occurrences,pinsFor,resolveMentions,withoutObject} from './object-refs';
import { displayName as recordName } from '../datasets/types';
import { composeOutgoingMessage, type Attachment } from './chat-drop';
import {canvasReceipt, type CanvasControl, type ChatScope} from './chat-annotation';
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { actionLabel, type UiAction } from './ui-actions';
import { canPrepareCsv, liveTask } from './workflow-actions';
import { agent, type BatchCard, type BatchScope, type BatchResult, type TaskCard, type MessageBody, type RuntimeInfo, type WorkspaceContext, type SessionDetail, type SessionSummary, type HistoryEvent, type CreateSessionInput, type Project } from './api.ts';
import { initialChat, reduceChat, requestError, validateWorkspaceEvent, createReplyStream, isPreview, type WorkspaceEventData, type ChatEntry, type AgentEvent } from './sse.ts';
import { catalogChanged, changedCubes, datasetChoices, proposedCandidates, parseBatchSummary } from './presentation.ts';
import type { DatasetReference } from '../datasets/types.ts';
import { recipesChanged, draftsChanged } from '../preprocess/recipe-events.ts';
import { executeLocalCommand, localCommandPattern, localInputLabel } from './local-commands.ts';

const CANVAS_ANNOTATION_TOOLS = new Set([
  'annotations.prepare', 'annotations.propose', 'annotations.apply_candidate',
  'annotations.mark_region', 'annotations.edit_region',
  'annotations.undo',
  'annotations.prepare_batch',
]);

const activeSessionKey = 'spectrumagent.active-session';
function savedSession(): string | null {
  try {
    const id=localStorage.getItem(activeSessionKey);
    return id && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id) ? id : null;
  } catch { return null; }
}
function rememberSession(id: string | null) {
  try { if (id) localStorage.setItem(activeSessionKey, id); else localStorage.removeItem(activeSessionKey); }
  catch { /* Backend session discovery remains available. */ }
}

type MessageDraft = {
  text:string; files:Attachment[]; objects?:SessionObject[];
  selection?:[number,number,'forward'|'backward'|'none'];
};
type ComposerBuffer = {draft:MessageDraft; unsent?:MessageDraft[]};
const emptyMessage = ():MessageDraft => ({text:'',files:[]});
const hasMessage = (draft:MessageDraft) => Boolean(draft.text || draft.files.length);

const SESSION_PAGE_SIZE = 20;

function summarize(detail: SessionDetail): SessionSummary {
  const {id,title,created_at,updated_at,pending,request,history_watermark} = detail;
  return {id,title,created_at,updated_at,pending:Boolean(pending),request,history_watermark};
}

function newSessionSummary(created: Pick<SessionSummary,'id'|'title'|'created_at'>): SessionSummary {
  const {id,title,created_at}=created;
  return {id,title,created_at,updated_at:created_at,pending:false,request:null,history_watermark:0};
}

function sessionOrder(a: SessionSummary, b: SessionSummary) {
  return b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id);
}

export default function useSession({ enabled, generation, bootId, workspace = {}, records = [], catalogPhase, displayName,
  onWorkspaceChange, onSessionReset, onWorkspaceDisplayChange, onWorkspaceNavigate, onBatchOpen, onBatchReset, onPreviewCandidate, onDataChanged, onCatalogChanged, onAnnotationOpen, onAnnotationOverview }: {
  enabled: boolean; generation: number; bootId?: string | null; workspace?: WorkspaceContext; records?: DatasetReference[]; displayName?: string;
  catalogPhase?: 'idle' | 'loading' | 'ready' | 'error';
  onSessionReset?(): void;
  onWorkspaceChange?(workspace: WorkspaceContext): void;
  onWorkspaceDisplayChange?(selection: WorkspaceEventData): void;
  onWorkspaceNavigate?(selection: WorkspaceEventData): void;
  onBatchOpen?(scope: BatchScope): void;
  onBatchReset?(): void;
  onAnnotationOpen?(cubeIds: string[], method: 'sam' | 'superpixels' | 'automatic'): void;
  onAnnotationOverview?(automatic?:boolean):void;
  onPreviewCandidate?(cubeId: string, candidateRef: string): void;
  onDataChanged?(cubeIds: string[]): void;
  onCatalogChanged?(projectChanged?: boolean): Promise<void>;
}) {
  const [state, dispatch] = useReducer(reduceChat, initialChat);
  const [replyStream]=useState(createReplyStream);
  // Unsaved form values are local to this app instance. Do not send them with chat turns.
  type Editor = import('./preprocessing-form').EditorState;
  const editorBuffers = useRef(new Map<string, {
    data: Editor; steps: Editor['steps']; name: string; axisId: string; recipeId: string;
  }>());
  const [inferenceEdits,setInferenceEdits] = useState<Record<string,import('./InferenceAdjustmentForm').InferenceEdit>>({});
  // A request retains its original buffer even while a different chat is visible.
  const buffers = useRef(new Map<string,ComposerBuffer>());
  const composer = useRef<ComposerBuffer>({draft:emptyMessage()});
  const [,redraw] = useReducer(n=>n+1,0);
  const typedInput = useRef<string | null>('');
  const disarm = useCallback(()=>{typedInput.current=composer.current.draft.text?null:'';},[]);
  function showComposer(project?:string, id?:string, adopt=false) {
    const key=JSON.stringify([project,id]);
    const buffer=adopt ? composer.current : buffers.current.get(key) ?? {draft:emptyMessage()};
    if(adopt)buffers.current.delete(JSON.stringify([project,null]));
    if(project)buffers.current.set(key,buffer);
    composer.current=buffer;
    disarm();
    redraw();
  }
  const {draft,unsent}=composer.current;
  const {text:content,files:pendingAttachments}=draft;
  const attachmentsRef=useMemo(()=>({get current(){return composer.current.draft.files;}}),[]);
  const replaceAttachments=useCallback((items:Attachment[])=>{
    composer.current.draft.files=items;
    redraw();
  },[]);
  const setContent=useCallback((next:string|((text:string)=>string))=>{
    const current=composer.current.draft;
    current.text=typeof next==='string'?next:next(current.text);
    current.selection=undefined;
    disarm();
    redraw();
  },[disarm]);
  const editComposer=(text:string)=>{
    if(!text||typedInput.current!==null)typedInput.current=text;
    composer.current.draft.text=text;
    redraw();
  };
  function toggleObject(row:SessionObject,input:ObjectInputRef<HTMLTextAreaElement|null>,range?:[number,number],onlyAdd=false){
    if(composer.current.draft!==draft)return;
    const exists=occurrences(draft.text).some(m=>m.alias===row.alias);
    const start=range?.[0]??draft.selection?.[0]??draft.text.length;
    const end=range?.[1]??start;
    const next=exists&&!range&&!onlyAdd?{text:withoutObject(draft.text,row.alias),caret:start}:insertObject(draft.text,row,start,end);
    draft.objects=[...(draft.objects??[]).filter(r=>r.alias!==row.alias),row];
    setContent(next.text);
    draft.selection=[next.caret,next.caret,'none'];
    requestAnimationFrame(()=>{
      if(composer.current.draft!==draft||draft.text!==next.text)return;
      input.current?.focus();input.current?.setSelectionRange(next.caret,next.caret);
    });
  }
  const restoreUnsent=()=>{
    const buffer=composer.current;
    if(!buffer.unsent?.length)return;
    const previous=buffer.draft;
    buffer.draft=buffer.unsent.shift()!;
    if(hasMessage(previous))buffer.unsent.push(previous);
    if(!buffer.unsent.length)buffer.unsent=undefined;
    disarm();
    redraw();
  };
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState<string>('');
  const [projectError, setProjectError] = useState<string | null>(null);
  const projectRef = useRef('');
  const [runtime, setRuntime] = useState<RuntimeInfo | null>(null);
  const [batchCards, setBatchCards] = useState<BatchCard[]>([]);
  const [taskCards, setTaskCards] = useState<TaskCard[]>([]);
  const callbacks = useRef({ onBatchOpen, onBatchReset, enabled, generation, bootId });
  callbacks.current = { onBatchOpen, onBatchReset, enabled, generation, bootId };
  const sessionId = useRef<string | null>(null);
  const creatingSession=useRef<Promise<string>|null>(null);
  // A lost create/activate response must not allocate another empty conversation on retry.
  const pendingCreation=useRef<{origin:string|null;body:CreateSessionInput;id?:string} | null>(null);
  const restoringSession=useRef<Promise<void>|null>(null);
  const latestRequest = useRef<string | null>(null);
  // Requests outlive the visible session. Only their sidebar summaries may change after switching.
  const sentAt = useRef<string | undefined>(undefined);
  const submitted = useRef(new Map<string,{requestId:string;stopped:boolean;created_at:string}>());
  const inFlight = useRef(false);
  const epoch = useRef(0);
  const [active, setActive] = useState<SessionDetail | null>(null);
  const [trainingPicker,setTrainingPicker]=useState(false);
  const [annotationLocked,setAnnotationLocked]=useState(false);
  const canvasControl=useRef<CanvasControl|null>(null);
  const [chatScope,setChatScope] = useState<ChatScope>();
  const openChatScope = (scope?:ChatScope) => {
    setAnnotationLocked(false);
    setChatScope(scope);
  };
  const activeRef = useRef<SessionDetail | null>(null);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [sessionsCursor, setSessionsCursor] = useState<string | null>(null);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [archivingSessionId, setArchivingSessionId] = useState<string | null>(null);
  const sessionRows = useRef<SessionSummary[]>([]);
  const listOperation = useRef<{overrides: Map<string, SessionSummary | null>} | null>(null);
  const sessionOperation = useRef<symbol | null>(null);
  const [historyBefore, setHistoryBefore] = useState<number | null>(null);
  const historyRows = useRef<HistoryEvent[]>([]);
  const localEntries=useRef<{after:number;entries:ChatEntry[]}[]>([]);
  const [recoveryFailed, setRecoveryFailed] = useState(false);
  const [loading, setLoading] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const stopRequested = useRef(false);
  const stopInFlight = useRef(false);
  const refreshing = useRef(false);
  const currentTicket = (ticket: number) => ticket === epoch.current && callbacks.current.enabled;
  // Reuse the task card's poll. The guide must not keep suggesting a running
  // task after the card has already reached a terminal state.
  const readAutomatic = useCallback(async (id:string)=>{
    const ticket=epoch.current;
    const result=await agent.automaticProgress(id);
    const next=result.automatic_task;
    const detail=activeRef.current;
    if (next && !['queued','running','canceling'].includes(next.status) &&
        epoch.current===ticket && detail?.id===id && detail.automatic_task?.job_ref===next.job_ref &&
        detail.automatic_task.control_ref===next.control_ref && detail.annotation_brief) {
      const {status,operation,total,done,failed,empty}=next;
      const updated={...detail,automatic_task:next,annotation_brief:{...detail.annotation_brief,
        task:{status,operation,total,done,failed,empty}}};
      activeRef.current=updated;
      setActive(updated);
    }
    return result;
  },[]);
  function setSessionRows(rows: SessionSummary[]) {
    sessionRows.current = rows;
    setSessions(rows);
  }
  function updateSessionRow(id: string, row: SessionSummary | null) {
    listOperation.current?.overrides.set(id,row);
    const rows = sessionRows.current.filter(item=>item.id!==id);
    if (row) rows.push(row);
    setSessionRows(rows.sort(sessionOrder));
  }
  function setSessionDetail(detail: SessionDetail) {
    if (detail.id!==sessionId.current || detail.project_id && detail.project_id!==projectRef.current ||
        callbacks.current.bootId && detail.boot_id!==callbacks.current.bootId) return;
    activeRef.current=detail;
    setActive(detail);
    updateSessionRow(detail.id,summarize(detail));
  }
  async function fetchSessions(cursor?: string) {
    if (!projectRef.current) {setSessionRows([]); setSessionsCursor(null); return [];}
    if (!callbacks.current.enabled || listOperation.current) return;
    const operation = {overrides:new Map<string, SessionSummary | null>()};
    const startingGeneration = callbacks.current.generation;
    const current = () => listOperation.current===operation && callbacks.current.enabled && callbacks.current.generation===startingGeneration;
    listOperation.current=operation;
    setSessionsLoading(true);
    setSessionsError(null);
    try {
      const page = await agent.listSessions({limit:SESSION_PAGE_SIZE,cursor});
      if (!current()) return;
      const rows = new Map((cursor ? sessionRows.current : []).map(item=>[item.id,item]));
      for (const item of page.sessions) if (!rows.has(item.id)) rows.set(item.id,item);
      for (const [id,item] of operation.overrides) {
        if (item) rows.set(id,item);
        else rows.delete(id);
      }
      const next=[...rows.values()].sort(sessionOrder);
      setSessionRows(next);
      setSessionsCursor(page.next_cursor);
      return next;
    } catch (error) {
      if (current()) setSessionsError(requestError(error));
    } finally {
      if (listOperation.current===operation) {
        listOperation.current=null;
        setSessionsLoading(false);
      }
    }
  }
  const refreshSessions=()=>fetchSessions();
  const loadMoreSessions=()=>sessionsCursor ? fetchSessions(sessionsCursor) : Promise.resolve(undefined);

  async function createGlobal(ticket:number) {
    const project=projectRef.current, origin=sessionId.current;
    let attempt=pendingCreation.current;
    if (!attempt || attempt.origin!==origin || attempt.body.project_id!==project) {
      attempt=pendingCreation.current={origin,body:{scope:{kind:'global'},request_id:crypto.randomUUID(),project_id:project}};
    }
    const created=await agent.createSession(attempt.body);
    if(!currentTicket(ticket) || project!==projectRef.current || sessionId.current!==origin ||
       !created.id || created.id===origin || created.project_id && created.project_id!==project)
      throw new Error('新对话归属已变化，请重新选择项目和光谱表。');
    attempt.id=created.id;
    updateSessionRow(created.id,newSessionSummary(created));
    return created.id;
  }
  async function activate(id:string) {
    const result=await agent.activateSession(id);
    if(result.session_id!==id)throw new Error('激活的对话与所选对话不一致，请重新选择。');
  }
  const ensureSession=async()=>{
    const ticket=epoch.current;
    if (!projectRef.current) throw new Error('请先新建项目');
    if (sessionOperation.current) throw new Error('请等待会话切换或移除完成');
    if(restoringSession.current) await restoringSession.current;
    if(!currentTicket(ticket))throw new Error('项目或会话已切换，请重新选择。');
    if(sessionId.current)return sessionId.current;
    if(creatingSession.current)return creatingSession.current;
    const creation=createGlobal(ticket).then(async id=>{
      await activate(id);
      if(!currentTicket(ticket))throw new Error('会话创建期间引擎已变化');
      pendingCreation.current=null;
      sessionId.current=id;
      showComposer(projectRef.current,id,true);
      rememberSession(id);
      return id;
    });
    creatingSession.current=creation;
    try{return await creation;}finally{if(creatingSession.current===creation)creatingSession.current=null;}
  };
  const displayEntries = (rows: HistoryEvent[]): ChatEntry[] => {
    const converted=rows.flatMap(row => {
    const meta = {requestId:row.request_id, at:row.created_at ? Date.parse(row.created_at) : undefined};
    if (row.kind==='decision' && row.payload.recover_request_id) return [];
    if (row.kind === 'decision') return [{...meta, event: 'user', data: {content: '确认决定：' + String(row.payload.decision ?? row.payload.action ?? '')}} as ChatEntry];
    if (row.kind === 'workspace') return []; // restoration never replays old navigation
    return [{event: row.kind, data: row.payload, ...meta} as ChatEntry];
    });
    for(const item of localEntries.current) {
      if((rows.at(-1)?.seq??0)<item.after)continue;
      if(item.after===0?Boolean(rows.length&&rows[0].seq>1):!rows.some(row=>row.seq===item.after))continue;
      const firstAfter=rows.find(row=>row.seq>item.after&&row.kind!=='workspace');
      const index=firstAfter?converted.findIndex(entry=>entry.requestId===firstAfter.request_id):converted.length;
      converted.splice(index<0?converted.length:index,0,...item.entries);
    }
    return converted;
  };
  const hasRunningRequest = () => activeRef.current?.request?.status==='running';
  const pendingBand = useRef<{id:string; request:string; group:string} | null>(null);
  const [bandApplying,setBandApplying] = useState(false);
  const [bandRevision,setBandRevision] = useState<{cube:string;revision:number}>();
  const reconcileBand = (id:string,request:string|null|undefined,events:AgentEvent[]) => {
    const pending = pendingBand.current;
    if (!pending || pending.id!==id || pending.request!==request) return;
    for (const event of events) {
      if (event.event!=='step' || event.data.tool!=='band_trial_apply'
          || event.data.result_summary.band_group!==pending.group) continue;
      const [cube]=changedCubes([event]);
      if (!cube) continue;
      pendingBand.current=null;
      setBandRevision({cube,revision:Number(event.data.result_summary.revision)});
      onDataChanged?.([cube]);
      break;
    }
  };
  const hydrate = (detail: SessionDetail, rows: HistoryEvent[], automatic=false) => {
    if (pendingBand.current) {
      for (const row of rows) if (row.kind==='step' && row.request_id===pendingBand.current?.request)
        reconcileBand(detail.id,row.request_id,[{event:'step',data:row.payload} as AgentEvent]);
    }
    if (detail.request?.status!=='running') setBandApplying(false);
    const pending = detail.pending;
    dispatch({ type: 'hydrate', automatic, entries: displayEntries(rows), busy:detail.request?.status==='running', pending: pending ?
      ('check_id' in pending ? {check_id: pending.check_id, tool: pending.tool, summary: pending.summary, reason: pending.reason, blocked:pending.blocked}
        : {plan_id: pending.plan_id, steps: pending.steps, reason: pending.reason, blocked:pending.blocked}) : null });
    const restored:TaskCard[]=rows.flatMap(row=>{
      const summary=row.kind==='step'&&['annotations.prepare_batch','annotations.task'].includes(String(row.payload.tool))
        ? row.payload.result_summary as Record<string,unknown> : null;
      const taskId=row.kind==='done'?row.payload.annotation_task_id:summary?.status==='accepted'?summary.task_id:null;
      return typeof taskId==='string'?[{taskId,sessionId:detail.id,generation,requestId:row.request_id,
        ...(typeof row.payload.annotation_flow_id==='string'?{authorizationId:row.payload.annotation_flow_id}:{}),
      }]:[];
    });
    if(detail.annotation_flow)restored.push({taskId:detail.annotation_flow.task_id,sessionId:detail.id,generation,
      requestId:detail.annotation_flow.request_id,targetCubeIds:detail.annotation_flow.cube_ids,
      onDemand:detail.annotation_flow.mode==='per_image',authorizationId:detail.annotation_flow.authorization_id});
    setTaskCards(current=>[...new Map([...current.filter(card=>card.sessionId===detail.id&&card.generation===generation),...restored]
      .map(card=>[card.taskId,{...current.find(old=>old.taskId===card.taskId),...card}])).values()]);
  };
  function clearSession() {
    replyStream.reset();
    const id=sessionId.current;
    const pending=id && submitted.current.get(id);
    const row=sessionRows.current.find(item=>item.id===id);
    if(id && row && pending)updateSessionRow(id,{...row,request:{
      request_id:pending.requestId,created_at:pending.created_at,status:'running',events_complete:0,boot_id:bootId??''
    }});
    const ticket = ++epoch.current;
    inFlight.current=false; creatingSession.current=null;
    latestRequest.current=null;
    setRecoveryFailed(false); setSyncError(null); setStopError(null); setStopping(false);
    stopRequested.current=false; stopInFlight.current=false; refreshing.current=false;
    sessionId.current=null; activeRef.current=null; setActive(null);
    openChatScope(); setTrainingPicker(false);
    dispatch({type:'reset'}); showComposer(); setBatchCards([]); setTaskCards([]);
    callbacks.current.onBatchReset?.(); onWorkspaceChange?.({}); onSessionReset?.();
    historyRows.current=[]; localEntries.current=[]; setHistoryBefore(null);
    return ticket;
  }
  const openSession = async (id: string, ticket = clearSession(), fromReceipt = false): Promise<boolean> => {
    setLoading(true);
    try {
      await activate(id);
      if (!currentTicket(ticket)) return false;
      const detail = await agent.getSession(id);
      if (!currentTicket(ticket)) return false;
      if (detail.id !== id || !detail.boot_id || callbacks.current.bootId && detail.boot_id!==callbacks.current.bootId
          || detail.scope.kind !== 'global') throw new Error('会话身份校验失败');
      if(detail.project_id && projectRef.current && detail.project_id!==projectRef.current) throw new Error('会话不属于当前项目');
      const page = await agent.getHistory(id);
      if (!currentTicket(ticket)) return false;
      if (page.session_id !== id) throw new Error('会话返回范围不一致');
      if (fromReceipt) ticket=clearSession();
      const pending=submitted.current.get(id);
      if(pending && detail.request?.status!=='running') {
        detail.request={request_id:pending.requestId,created_at:pending.created_at,status:'running',events_complete:0,boot_id:detail.boot_id};
      }
      if(pendingCreation.current?.id===id)pendingCreation.current=null;
      sessionId.current=id; showComposer(projectRef.current,id); setSessionDetail(detail);
      latestRequest.current = detail.request?.status==='running' ? detail.request.request_id : null;
      historyRows.current = page.events; setHistoryBefore(page.next_before); hydrate(detail, page.events);
      if (detail.canvas_focus?.cube_id) onWorkspaceChange?.(detail.canvas_focus);
      rememberSession(id);
      return true;
    } catch (error) {
      if (currentTicket(ticket)) {
        if (fromReceipt) {
          setSyncError('新方案已保存，打开失败。请从本条回执或会话列表打开。');
          return false;
        }
        if (error && typeof error === 'object' && 'error' in error && ['SESSION_NOT_FOUND','SESSION_ARCHIVED'].includes(String(error.error))) {
          if(pendingCreation.current?.id===id)pendingCreation.current=null;
          rememberSession(null);
          updateSessionRow(id,null);
          try {
            const latest = sessionRows.current[0]?.id ?? await agent.latestSession();
            if (!currentTicket(ticket)) return false;
            if (latest && latest !== id) return await openSession(latest,ticket);
          } catch(discoveryError) {
            if(currentTicket(ticket)){setRecoveryFailed(true);dispatch({type:'failed',detail:requestError(discoveryError)});}
          }
          return false;
        }
        setRecoveryFailed(true);dispatch({type: 'failed', detail: requestError(error)});
      }
      return false;
    }
    finally { if (currentTicket(ticket)) setLoading(false); }
  };
  function beginSessionChange(sameProject=false) {
    if (annotationLocked || !enabled || loading || archivingSessionId || sessionOperation.current || restoringSession.current) return null;
    if (sameProject && !projectRef.current) return null;
    if (!sameProject && (state.busy || inFlight.current || submitted.current.size ||
        activeRef.current?.request?.status==='running' || sessionRows.current.some(row=>row.request?.status==='running'))) return null;
    const operation=Symbol();
    sessionOperation.current=operation;
    return operation;
  }
  function endSessionChange(operation: symbol) {
    if (sessionOperation.current===operation) {sessionOperation.current=null;redraw();}
  }
  const clearSessionsError = () => setSessionsError(null);
  const switchSession = async (id: string): Promise<boolean> => {
    clearSessionsError();
    if (activeRef.current?.id===id) return true;
    const operation=beginSessionChange(true);
    if (!operation) return false;
    try { return await openSession(id); }
    finally { endSessionChange(operation); }
  };
  const createSession = async () => {
    if (!projectRef.current) return;
    const current=activeRef.current;
    if (!hasMessage(composer.current.draft) && !composer.current.unsent && !state.busy && !inFlight.current && current && !current.regression_rebuild && current.request?.status!=='running' && !current.title && current.history_watermark===0 &&
        !state.entries.length && !state.pending && (!current.workflow_state || current.workflow_state.stage==='empty')) return;
    const operation=beginSessionChange(true);
    if (!operation) return;
    const ticket=epoch.current;
    setLoading(true);
    try {
      const id=await createGlobal(ticket);
      if (await openSession(id) && sessionId.current===id) return id;
    } catch (error) {
      if (currentTicket(ticket)) setSessionsError(requestError(error));
    } finally {
      if (currentTicket(ticket)) setLoading(false);
      endSessionChange(operation);
    }
  };
  const openProject = async (id:string|null) => {
    clearSession(); rememberSession(null);
    projectRef.current=id ?? ''; setProjectId(id ?? ''); showComposer(id??undefined);
    setSessionRows([]); setSessionsCursor(null);
    const ticket=epoch.current;
    const [rows]=await Promise.all([refreshSessions(), onCatalogChanged?.(true)]);
    if(currentTicket(ticket) && projectRef.current===(id ?? '') && rows?.[0]) await openSession(rows[0].id);
  };
  const changeProject = async (id:string):Promise<boolean> => {
    if (id===projectRef.current) return true;
    const operation=beginSessionChange();
    if (!operation) return false;
    setLoading(true); setProjectError(null);
    try {
      await agent.selectProject(id);
      await openProject(id);
      return projectRef.current===id;
    } catch(error) {setProjectError(requestError(error));return false;}
    finally {setLoading(false);endSessionChange(operation);}
  };
  const deleteProject = async (id:string, name:string, token:string) => {
    const operation=beginSessionChange();
    if(!operation) return false;
    setLoading(true); setProjectError(null);
    let deleted=false;
    try {
      const receipt=await agent.deleteProject(id,name,token);
      if(!receipt.deleted || receipt.project_id!==id) throw new Error('项目删除回执不一致');
      deleted=true;
      setProjects(rows=>rows.filter(row=>row.id!==id));
      if(projectRef.current===id) await openProject(receipt.current_project_id);
      const page=await agent.listProjects();
      setProjects(page.projects);
      if(!page.projects.some(project=>project.id===projectRef.current) && page.current_project_id!==(projectRef.current||null))
        await openProject(page.current_project_id);
    } catch(error) {setProjectError(requestError(error));}
    finally {setLoading(false);endSessionChange(operation);}
    return deleted;
  };
  const createProject = async (name:string, outputRoot?:string) => {
    const operation=beginSessionChange();
    if(!operation) return false;
    setLoading(true); setProjectError(null);
    try {
      const item=await agent.createProject(name, outputRoot);
      setProjects(current=>[...current,item]);
      await agent.selectProject(item.id);
      await openProject(item.id);
      return projectRef.current === item.id ? item.id : false;
    } catch(error) {setProjectError(requestError(error));return false;}
    finally {setLoading(false);endSessionChange(operation);}
  };
  const countsVersion = useRef(0);
  const refreshProjectCounts = async () => {
    const version = ++countsVersion.current;
    const project = projectRef.current;
    try {
      const page = await agent.listProjects();
      if (version === countsVersion.current && callbacks.current.enabled &&
          callbacks.current.generation === generation && projectRef.current === project) setProjects(page.projects);
    } catch { /* A failed count refresh must not interrupt the current task. */ }
  };
  const tableSaved = (id: string) => {
    void refreshProjectCounts();
    window.dispatchEvent(new CustomEvent('spectrumagent:spectral-tables-changed',
      {detail:{projectId:projectRef.current,id}}));
  };
  const refreshProjects = async () => {
    const operation=beginSessionChange();
    if(!operation) return;
    setLoading(true); setProjectError(null);
    try {
      const page=await agent.listProjects();
      setProjects(page.projects);
      if(!page.projects.some(project=>project.id===projectRef.current)) await openProject(page.current_project_id);
    } catch(error) {setProjectError(requestError(error));}
    finally {setLoading(false);endSessionChange(operation);}
  };
  const startNew = () => { void createSession(); };
  async function prepareSelection(ids: string[], inNewSession: boolean) {
    if (state.pending || activeRef.current?.id !== active?.id || !currentTicket(actionEpoch)) return;
    await request({ui_action:{kind:'annotation_complete',cube_ids:ids}}, {newTraining:inNewSession});
  }
  const archiveSession = async (id: string): Promise<boolean> => {
    if (submitted.current.has(id) || sessionRows.current.some(row=>row.id===id && row.request?.status==='running') ||
        (id===sessionId.current && (state.busy || inFlight.current || activeRef.current?.request?.status==='running'))) return false;
    const operation=beginSessionChange(true);
    if (!operation) return false;
    let ticket=epoch.current;
    const wasCurrent=sessionId.current===id;
    let archived=false;
    setArchivingSessionId(id);
    setSessionsError(null);
    if (wasCurrent) setLoading(true);
    try {
      const receipt=await agent.archiveSession(id);
      if (!currentTicket(ticket)) return false;
      if (!receipt.archived || receipt.session_id!==id) throw new Error('会话归档回执不一致');
      archived=true;
      updateSessionRow(id,null);
      if (wasCurrent) {
        rememberSession(null);
        ticket=clearSession();
        const next=sessionRows.current[0]?.id ?? await agent.latestSession();
        if (currentTicket(ticket) && next && next!==id) await openSession(next,ticket);
      }
      return true;
    } catch (error) {
      if (currentTicket(ticket)) setSessionsError(requestError(error));
      return archived;
    } finally {
      if (currentTicket(ticket)) {
        setArchivingSessionId(null);
        if (wasCurrent) setLoading(false);
      }
      endSessionChange(operation);
    }
  };
  const selectCube = async (cube: string | null) => {
    if (annotationLocked || !sessionId.current || inFlight.current || sessionOperation.current || state.pending || loading || !enabled) return false;
    openChatScope();
    const id=sessionId.current, ticket=++epoch.current;
    refreshing.current=false;
    // Selection invalidates old card actions; App retains an already-open
    // batch's ready subset while moving to another member of that subset.
    setBatchCards([]);
    setLoading(true);
    try {
      const detail=await agent.selectCube(id,cube);
      if (!currentTicket(ticket) || sessionId.current!==id || detail.id!==id) return false;
      setSessionDetail(detail);onWorkspaceChange?.(cube ? {cube_id:cube} : {});
      return true;
    } catch (error) {if (currentTicket(ticket)) dispatch({type:'failed',detail:requestError(error)});return false;}
    finally {if (currentTicket(ticket))setLoading(false);}
  };
  const loadOlder = async () => {
    if (!sessionId.current || historyBefore===null || loading) return;
    const id=sessionId.current,ticket=epoch.current;
    try {
      const page=await agent.getHistory(id,{before:historyBefore});
      if (!currentTicket(ticket) || sessionId.current!==id || !activeRef.current) return;
      const all=[...page.events,...historyRows.current];
      historyRows.current=[...new Map(all.map(e=>[e.seq,e])).values()].sort((a,b)=>a.seq-b.seq);
      setHistoryBefore(page.next_before);
      dispatch({type:'prepend',entries:displayEntries(page.events)});
    } catch(error){if(currentTicket(ticket))dispatch({type:'failed',detail:requestError(error)});}
  };
  // A new engine invalidates transient cards, then restores the explicit last id.
  useEffect(() => {
    ++epoch.current;
    showComposer();
    openChatScope(); setTrainingPicker(false);
    localEntries.current=[];
    pendingBand.current=null;setBandApplying(false);setBandRevision(undefined);
    latestRequest.current = null;
    inFlight.current=false; activeRef.current=null;sessionId.current=null;setActive(null);
    stopRequested.current=false;stopInFlight.current=false;refreshing.current=false;setStopping(false);setStopError(null);setSyncError(null);
    creatingSession.current=null; submitted.current.clear();
    restoringSession.current=null;setLoading(false);
    sessionOperation.current=null;listOperation.current=null;setSessionRows([]);setSessionsCursor(null);
    setSessionsLoading(false);setSessionsError(null);setProjectError(null);setArchivingSessionId(null);
    dispatch({type:'reset'});setBatchCards([]);setTaskCards([]);callbacks.current.onBatchReset?.();setRuntime(null);
    if (!enabled) return;
    setLoading(true);
    void agent.getRuntime().then(value=>{if(callbacks.current.enabled && callbacks.current.generation===generation)setRuntime(value);}).catch(()=>undefined);
    const ticket=epoch.current;
    const listing=agent.listProjects().then(page=>{
      if(!currentTicket(ticket))return;
      setProjects(page.projects);setProjectId(page.current_project_id ?? '');projectRef.current=page.current_project_id ?? '';
      showComposer(projectRef.current);
      if (!projectRef.current) rememberSession(null);
      return refreshSessions();
    });
    const restoration=(async()=>{
      try {
        const available=await listing;
        const saved=savedSession();
        const previous=available?.find(row=>row.id===saved)?.id ?? available?.[0]?.id;
        if (currentTicket(ticket) && previous) await openSession(previous);
      } catch(error) {
        if(currentTicket(ticket)){setRecoveryFailed(true);dispatch({type:'failed',detail:requestError(error)});}
      } finally { if(currentTicket(ticket))setLoading(false); }
    })();
    restoringSession.current=restoration;
    void restoration.finally(()=>{if(restoringSession.current===restoration)restoringSession.current=null;});
    return ()=>{epoch.current++;replyStream.reset();};
  }, [enabled,generation]);

  const refreshSession = async () => {
    const id=sessionId.current,ticket=epoch.current;
    const project=projectRef.current;
    const anchor=latestRequest.current;
    if(!id||refreshing.current||inFlight.current||submitted.current.has(id))return;
    refreshing.current=true;
    try {
      const detail=await agent.getSession(id);
      const page=await agent.getHistory(id);
      if(!currentTicket(ticket)||sessionId.current!==id||latestRequest.current!==anchor||inFlight.current||
         projectRef.current!==project||callbacks.current.generation!==generation)return;
      if(detail.id!==id||page.session_id!==id||detail.project_id&&detail.project_id!==project||
         callbacks.current.bootId&&detail.boot_id!==callbacks.current.bootId)throw new Error('会话身份校验失败');
      setSessionDetail(detail);setRecoveryFailed(false);setSyncError(null);
      if(detail.request?.status!=='running'||detail.request.request_id!==anchor)setStopError(null);
      historyRows.current=page.events;setHistoryBefore(page.next_before);hydrate(detail,page.events);
      latestRequest.current=detail.request?.status==='running'?detail.request.request_id:null;
      if(detail.request?.status!=='running'){setStopping(false);stopRequested.current=false;}
    } finally {if(currentTicket(ticket))refreshing.current=false;}
  };
  // A transport timeout or a reloaded UI never means the server stopped.
  async function refreshBackground(id:string) {
    const row=sessionRows.current.find(item=>item.id===id);
    const project=projectRef.current;
    if(!row || sessionId.current===id || submitted.current.has(id))return;
    try {
      const detail=await agent.getSession(id);
      if(callbacks.current.enabled && callbacks.current.generation===generation && projectRef.current===project &&
         sessionId.current!==id && !submitted.current.has(id) && sessionRows.current.includes(row) &&
         detail.id===id && detail.scope.kind==='global' && (!bootId || detail.boot_id===bootId) &&
         (!detail.project_id || detail.project_id===project)) updateSessionRow(id,summarize(detail));
    } catch { /* Retry running rows without surfacing background errors in the active chat. */ }
  }
  useEffect(()=>{
    if(!enabled)return;
    const running=sessions.filter(row=>row.id!==sessionId.current && row.request?.status==='running');
    if(!running.length)return;
    const timer=setInterval(()=>{for(const row of running)void refreshBackground(row.id);},3000);
    return()=>clearInterval(timer);
  },[enabled,generation,sessions,active?.id]);

  // Reconcile a detached request until its authoritative lease is terminal.
  useEffect(()=>{
    if(!enabled||active?.request?.status!=='running')return;
    let closed=false;
    const timer=setInterval(()=>{
      if(!closed&&!inFlight.current)void refreshSession().catch(error=>{if(!closed)setStopError(requestError(error));});
    },1000);
    return()=>{closed=true;clearInterval(timer);};
  },[enabled,generation,active?.id,active?.request?.status]);

  // A task can outlive the chat request and even its card's history page.
  useEffect(()=>{
    if (!enabled || !active || active.request?.status==='running' ||
        !(active.workflow_actions?.objects.some(liveTask) || active.workflow_state?.stage.endsWith('_running'))) return;
    const ticket = epoch.current;
    const project = projectRef.current;
    let closed = false, reading = false;
    const timer = setInterval(async () => {
      if (reading || refreshing.current || inFlight.current || activeRef.current !== active || sessionOperation.current) return;
      reading = true;
      try {
        const detail = await agent.getSession(active.id);
        if (closed || !currentTicket(ticket) || inFlight.current || refreshing.current || activeRef.current !== active ||
            sessionId.current!==active.id || callbacks.current.generation!==generation || projectRef.current!==project ||
            detail.id !== active.id || detail.boot_id !== active.boot_id || detail.project_id&&detail.project_id!==project) return;
        if (detail.history_watermark!==active.history_watermark || detail.request?.status!==active.request?.status) {
          await refreshSession();
        } else {
          setSessionDetail(detail);
        }
      } catch (error) {
        if (!closed && currentTicket(ticket)) setSyncError(requestError(error));
      } finally { reading = false; }
    }, 2000);
    return () => { closed = true; clearInterval(timer); };
  }, [enabled, generation, active]);

  const stop = async () => {
    if(!enabled||stopInFlight.current)return;
    const requestId=latestRequest.current??activeRef.current?.request?.request_id;
    if(!requestId)return;
    const ticket=epoch.current;
    const pending=sessionId.current && submitted.current.get(sessionId.current);
    if(pending)pending.stopped=true;
    replyStream.discard();
    stopRequested.current=true;stopInFlight.current=true;setStopping(true);setStopError(null);
    try {
      // Session creation/HTTP admission can race the first stop click.
      for(let attempt=0;attempt<8;attempt++){
        if(!currentTicket(ticket))return;
        if(!inFlight.current&&activeRef.current?.request?.status!=='running'){setStopping(false);return;}
        const id=sessionId.current;
        if(id){
          try{
            const receipt=await agent.cancelRequest(id,requestId);
            if(!currentTicket(ticket)||sessionId.current!==id||latestRequest.current!==requestId)return;
            const previous=activeRef.current?.request;
            const recovered=receipt.status!=='running'&&previous?.request_id===requestId&&previous.boot_id===receipt.boot_id;
            if(receipt.session_id!==id||receipt.request_id!==requestId||
               (callbacks.current.bootId&&receipt.boot_id!==callbacks.current.bootId&&!recovered))throw new Error('停止回执身份校验失败');
            if(receipt.status!=='running'&&!inFlight.current)await refreshSession();
            return;
          }
          catch(error){
            const code=(error as {error?:string})?.error;
            if(code!=='REQUEST_NOT_FOUND'||attempt===7)throw error;
          }
        }
        await new Promise(resolve=>setTimeout(resolve,100));
      }
      if(currentTicket(ticket))setStopping(false);
    } catch(error){if(currentTicket(ticket)){setStopping(false);setStopError('停止回复尚未确认：'+requestError(error)+'。请核对会话状态。');}}
    finally{if(currentTicket(ticket))stopInFlight.current=false;}
  };
  const manualScope = (ids:string[]) => openChatScope({items:ids.map(id=>{
    const row = recordIndex.get(id);
    return {id,name:row ? recordName(row) : '图片'};
  })});
  const choices = useMemo(() => datasetChoices(state.entries, records), [state.entries, records]);
  const recordIndex = useMemo(() => new Map(records.map(record => [record.id, record])), [records]);
  const selected = workspace.cube_id ? recordIndex.get(workspace.cube_id) : undefined;
  const selectedChoice = choices.find(choice => choice.id === workspace.cube_id);
  const isBatchActive = (card: BatchCard) => callbacks.current.enabled
    && card.epoch === epoch.current && card.generation === callbacks.current.generation
    && (!card.sessionId || card.sessionId === sessionId.current)
    && (!card.requestId || card.requestId === latestRequest.current);
  const openBatch = (card: BatchCard) => {
    if (!isBatchActive(card) || state.busy || inFlight.current || !card.result?.readyMembers.length) return;
    callbacks.current.onBatchOpen?.({ result: card.result, epoch: card.epoch, generation: card.generation });
  };
  const retryBatch = (card: BatchCard) => {
    if (hasMessage(composer.current.draft) || !isBatchActive(card) || state.busy || inFlight.current || !card.result?.batchRef) return false;
    // The server restores the exact scope from the parent receipt. No version
    // id and no restated member list belong in a segmentation retry.
    setContent('仅重试本次范围的未就绪项：annotations.prepare_batch ' + JSON.stringify({
      retry_of: card.result.batchRef }));
    return true;
  };
  const actionEpoch=epoch.current;
  const sendAction = (ui_action:UiAction) => {
    if (ui_action.kind==='csv_start_training' && !currentTicket(actionEpoch)) return Promise.resolve();
    return request({ui_action});
  };
  const request = async (body: MessageBody, options: { fromComposer?: boolean; newTraining?:boolean } = {}) => {
    const canvasBinding=canvasControl.current?.binding;
    if (annotationLocked && !('content' in body && options.fromComposer && canvasControl.current?.canDiscuss)) {
      setSyncError('请先完成或取消画布中的操作。');return;
    }
    if (!projectRef.current || !enabled || recoveryFailed || inFlight.current || sessionOperation.current || loading || activeRef.current?.request?.status === 'running') return;
    if ('content' in body && !body.content.trim()) return;
    const local = 'content' in body && localCommandPattern.test(body.content.trim());
    if (local && (!options.fromComposer || typedInput.current !== body.content || body.operator_prompt)) {
      setSyncError('未执行本地命令。请清空输入框后亲自输入，或在本机设置中操作。');
      return;
    }
    if ('content' in body && body.operator_prompt) {
      try {
        const definition=JSON.parse(body.content);
        if(definition.project_id!==projectRef.current||definition.session_id!==sessionId.current) return;
      } catch { return; }
    }
    if ('ui_action' in body && state.pending) {
      // Only independently addressed cards may coexist with a generic approval.
      const a=body.ui_action;
      const addressed=('revision' in a && a.revision!==undefined) || ('study_preview_id' in a && !!a.study_preview_id)
        || 'study_id' in a || 'table_id' in a || 'source_ref' in a || 'operation_ref' in a
        || 'expected_revision' in a || a.kind==='inference_view_latest' || a.kind==='band_validation_start';
      if (!activeRef.current?.workflow_actions || !addressed) return;
    }
    if ('check_id' in body && (!state.pending || !('check_id' in state.pending) || state.pending.check_id !== body.check_id)) return;
    if ('plan_id' in body && (!state.pending || !('plan_id' in state.pending) || state.pending.plan_id !== body.plan_id)) return;
    const requestWorkspace = 'content' in body ? body.workspace ?? workspace : workspace;
    const bandAction = 'ui_action' in body && (body.ui_action.kind==='band_validation_start'||body.ui_action.kind==='band_trial_apply'||body.ui_action.kind==='band_trial_select')
      ? body.ui_action : null;
    if (bandAction && (!requestWorkspace.band_canvas || requestWorkspace.band_canvas.unfinished || !sessionId.current)) return;
    if(sessionId.current && submitted.current.has(sessionId.current))return;
    // Only an unversioned CSV action creates a plan. A versioned action edits its external test set.
    const action='ui_action' in body ? body.ui_action : undefined;
    const origin=activeRef.current;
    const creating=action?.kind==='csv_start_training' && action.revision===undefined;
    if (creating && (state.pending || origin?.pending || !canPrepareCsv(origin?.workflow_actions))) {
      setSyncError('请先在当前对话核对待办或运行中的任务，再新建训练方案。');
      return;
    }
    if (options.newTraining || (creating && origin?.workflow_state?.training_draft)) {
      const project=projectRef.current;
      const id=await createSession();
      if (!id || id!==sessionId.current || project!==projectRef.current || callbacks.current.generation!==generation) return;
      const target=activeRef.current;
      if (target?.id!==id || target.project_id!==project || target.pending || target.request ||
          !target.workflow_state || target.workflow_state.training_draft || !canPrepareCsv(target.workflow_actions) ||
          target.history_watermark || inFlight.current || sessionOperation.current) {
        setSyncError('新对话状态已变化，请核对当前方案后重新选择光谱表或图片。');
        return;
      }
    }
    let submittedId:string|undefined;
    const requestEpoch = epoch.current;
    const requestId = crypto.randomUUID();
    const created_at = new Date().toISOString();
    sentAt.current = created_at;
    latestRequest.current = requestId;
    replyStream.reset(requestId);
    const requestGeneration = generation;
    const requestProject = projectRef.current;
    inFlight.current = true;
    stopRequested.current=false;setStopping(false);setStopError(null);
    const displayedInput='content' in body ? localInputLabel(body.content) : '';
    const owner=composer.current;
    const outgoing=options.fromComposer?owner.draft:undefined;
    let accepted=false;
    if(outgoing){owner.draft=emptyMessage();disarm();redraw();}
    if ('ui_action' in body) dispatch({ type: 'send', at:Date.now(), content: actionLabel(body.ui_action), requestId });
    else if ('content' in body) dispatch({ type: 'send', at:Date.now(), content: displayedInput, requestId });
    else if ('recover_request_id' in body) dispatch({type:'recover'});
    else if ('check_id' in body) dispatch({ type: 'decision', decision: body.decision });
    else dispatch({ type: 'plan', ...body });
    try {
      if(local) {
        if(!currentTicket(requestEpoch))return;
        const localSessionId=await ensureSession();
        if(!currentTicket(requestEpoch))return;
        const persistLocal=async (answer:string,failed=false,viewKind?:'settings') => {
          try {
            const page=await agent.recordLocalExchange(localSessionId,{request_id:requestId,user_input:displayedInput,answer,failed,...(viewKind?{view_kind:viewKind}:{})});
            if(currentTicket(requestEpoch)) {historyRows.current=page.events;setHistoryBefore(page.next_before);}
            return true;
          } catch(error) {
            if(currentTicket(requestEpoch))setSyncError('本地操作已完成，但对话保存失败：'+requestError(error));
            return false;
          }
        };
        accepted=true;
        let answer:Awaited<ReturnType<typeof executeLocalCommand>>;
        try {answer=await executeLocalCommand(body.content, undefined, requestProject);}
        catch {
          const detail='本地命令失败，请在本机设置中核对配置。';
          const recorded=await persistLocal(detail,true);
          if(currentTicket(requestEpoch)) {
            const event:AgentEvent={event:'error',data:{code:'LOCAL_COMMAND_FAILED',detail}};
            if(!recorded)localEntries.current.push({after:historyRows.current.at(-1)?.seq??0,entries:[
              {event:'user',data:{content:displayedInput},requestId},{...event,requestId}]});
            dispatch({type:'events',events:[event],requestId});
          }
          return;
        }
        const recorded=await persistLocal(answer.content,false,answer.summary?.view_kind==='settings'?'settings':undefined);
        if(currentTicket(requestEpoch)) {
          const events:Extract<AgentEvent,{event:'step'|'done'}>[]=[...(answer.summary?[{event:'step' as const,data:{seq:1,tool:'ui.local',status:'ok',result_summary:answer.summary}}]:[]),
            {event:'done',data:{content:answer.content,step_count:0,request_status:'finished',reply_status:'replied'}}];
          if(!recorded)localEntries.current.push({after:historyRows.current.at(-1)?.seq??0,entries:[
            {event:'user',data:{content:displayedInput},requestId},...events.map(event=>({...event,requestId}))]});
          dispatch({type:'events',events,requestId});
        }
        return;
      }
      const requestSessionId=await ensureSession();
      // A different client may have saved a plan since the apparently empty chat was rendered.
      const first=creating && !origin?.workflow_state?.training_draft;
      const latest=first ? await agent.getSession(requestSessionId) : undefined;
      if(!currentTicket(requestEpoch) || callbacks.current.generation!==requestGeneration ||
         requestProject!==projectRef.current || requestSessionId!==sessionId.current)return;
      if (latest && (latest.id!==requestSessionId || latest.project_id!==requestProject ||
          !latest.boot_id || callbacks.current.bootId && latest.boot_id!==callbacks.current.bootId || !latest.workflow_state || latest.workflow_state.training_draft ||
          latest.pending || latest.request?.status==='running' || !canPrepareCsv(latest.workflow_actions))) {
        throw new Error('当前对话已变化，请核对方案后再用此表新建。');
      }
      if(stopRequested.current){dispatch({type:'failed',detail:'请求已停止，尚未提交执行。'});setStopping(false);return;}
      submittedId=requestSessionId;
      const pending={requestId,stopped:false,created_at};
      submitted.current.set(requestSessionId,pending);
      if (bandAction?.kind==='band_validation_start') setBandApplying(true);
      if (bandAction?.kind==='band_trial_apply') {
        pendingBand.current={id:requestSessionId,request:requestId,group:bandAction.group};
        setBandApplying(true);
      }
      const streamed:AgentEvent[]=[];
      let catalogRefresh: Promise<void> | undefined;
      const result = await agent.sendMessage(requestSessionId, 'content' in body
        ? { content: body.content, request_id: requestId,
            ...(!chatScope && !body.references && !body.operator_prompt && origin?.current_intake?.sampling_stamp
              ? {sampling_stamp:origin.current_intake.sampling_stamp} : {}),
            ...(chatScope && !body.references && !body.operator_prompt ? {sampling_cubes:chatScope.items.map(item=>item.id)} : {}),
            ...(body.references?{references:body.references}:{}), ...(body.operator_prompt?{operator_prompt:body.operator_prompt}:(requestWorkspace.cube_id ? { workspace: requestWorkspace } : {})) } : {...body,request_id:requestId,...(bandAction?{workspace:requestWorkspace}:{})}, event=>{
          if(['done','clarify','human_check','plan'].includes(event.event) ||
              event.event==='error' && event.data.code==='GOAL_CHANGED')accepted=true;
          if(!currentTicket(requestEpoch)||callbacks.current.generation!==requestGeneration||
             sessionId.current!==requestSessionId||submitted.current.get(requestSessionId)!==pending)return;
          if(isPreview(event)){
            if(!pending.stopped||event.event==='round_state')replyStream.receive(requestId,event);
            return;
          }
          const stoppedText=['done','clarify','error','human_check','plan'].includes(event.event)
            ? replyStream.finish(requestId) : undefined;
          if(event.event==='workspace')validateWorkspaceEvent(event.data);
          streamed.push(event);
          dispatch({type:'events',events:[event],requestId,at:Date.now(),streaming:true,stoppedText});
          // Refresh committed imports even if a later model/transport step fails.
          if (catalogChanged([event])) catalogRefresh = onCatalogChanged?.();
          if(event.event==='step'&&['annotations.prepare_batch','annotations.task'].includes(event.data.tool)&&event.data.result_summary.status==='accepted'
            &&typeof event.data.result_summary.task_id==='string'){
            const card:TaskCard={taskId:event.data.result_summary.task_id,sessionId:requestSessionId,generation,requestId};
            setTaskCards(current=>[...new Map([...current,card].map(item=>[item.taskId,item])).values()]);
          }
        },()=>submitted.current.get(requestSessionId)===pending && !pending.stopped && callbacks.current.enabled && callbacks.current.generation===requestGeneration);
      result.events=result.events.filter(event=>!isPreview(event));
      accepted ||= result.events.some(event=>['done','clarify','human_check','plan'].includes(event.event) ||
        event.event==='error' && event.data.code==='GOAL_CHANGED');
      if (callbacks.current.generation !== requestGeneration) return;
      if ('ui_action' in body && body.ui_action.kind === 'csv_import_confirm' && requestProject === projectRef.current) {
        for (const event of [...streamed,...result.events]) {
          if (event.event !== 'step' || event.data.status !== 'ok' || event.data.tool !== 'experiments.csv_import_presentation') continue;
          const {stage,table_id} = event.data.result_summary;
          if (stage === 'imported' && typeof table_id === 'string' && table_id) {
            tableSaved(table_id);
            break;
          }
        }
      }
      if (epoch.current !== requestEpoch) return;
      const buffered=result.events;
      result.events=[...streamed,...buffered];
      if (catalogChanged(buffered)) catalogRefresh = onCatalogChanged?.();
      // Navigation refreshes only the selected cube's name. Finish the full
      // catalog reload first so that it cannot be replaced by that narrow read.
      await catalogRefresh;
      if (epoch.current !== requestEpoch || callbacks.current.generation !== requestGeneration) return;
      // The button is bound to its intake. Agent navigation is checked against live state below.
      const intakeId = 'ui_action' in body && body.ui_action.kind === 'intake_enter_annotation'
        ? body.ui_action.intake_id : undefined;
      const annotationEntry = intakeId ? result.events.filter(event => event.event === 'done'
        && event.data.data_intake?.id === intakeId && !!event.data.annotation_target_cube_ids?.length).at(-1) : undefined;
      let manualTargets=annotationEntry?.event==='done'?annotationEntry.data.annotation_target_cube_ids:undefined;
      for (const event of result.events) if (event.event === 'workspace') validateWorkspaceEvent(event.data);
      dispatch({ type: 'events', events: buffered, requestId, at:Date.now() });
      for (const event of result.events) if(event.event==='step'&&event.data.status==='ok') {
        if(event.data.tool.startsWith('preprocess.draft_')) draftsChanged();
        if(event.data.tool === 'preprocess.form_update') { draftsChanged(); recipesChanged(); }
        if(event.data.tool === 'preprocess.adoption' && event.data.result_summary.preview_source === 'image') draftsChanged();
        if(['preprocess.recipe_create','preprocess.recipe_version_add','preprocess.draft_save','preprocess.recipe_delete','preprocess.recipe_restore'].includes(event.data.tool)) recipesChanged();
      }
      const batchSteps = result.events.filter(event => event.event === 'step' && event.data.tool === 'annotations.prepare_batch');
        const acceptedTasks = result.events.flatMap(event=>event.event==='step'&&['annotations.prepare_batch','annotations.task'].includes(event.data.tool)&&event.data.result_summary.status==='accepted'
          && typeof event.data.result_summary.task_id==='string'?[{taskId:event.data.result_summary.task_id,sessionId:sessionId.current!,generation,requestId}]:[]);
        if(acceptedTasks.length)setTaskCards(current=>[...new Map([...current,...acceptedTasks].map(c=>[c.taskId,c])).values()]);
        const cards = batchSteps.filter(event=>event.event==='step'&&event.data.result_summary.status!=='accepted').map((event, index): BatchCard => {
        if (event.event !== 'step') throw new Error('批次事件非法');
        return { result: event.data.status === 'ok' ? parseBatchSummary(event.data.result_summary) : null,
          stepStatus: event.data.status, epoch: requestEpoch, generation,
          sessionId: sessionId.current!, requestId,
          key: `${requestEpoch}:${state.entries.length}:${event.data.seq}:${index}` };
      });
      if (cards.length) setBatchCards(current => [...current, ...cards]);
      const needsCanvas = !batchSteps.length && result.events.some(event =>
        event.event === 'step' && event.data.status === 'ok' && CANVAS_ANNOTATION_TOOLS.has(event.data.tool));
      let lastWorkspace: WorkspaceEventData | null = null;
      for (const event of result.events) if (event.event === 'workspace') {
        onWorkspaceChange?.({ cube_id: event.data.cube_id, ...(event.data.gesture_ref ? { gesture_ref: event.data.gesture_ref } : {}) });
        onWorkspaceDisplayChange?.(event.data);
        lastWorkspace = event.data;
        if (!annotationEntry && (needsCanvas || event.data.stage === 'preprocess' || result.events.some(item => item.event === 'done'
            && item.data.data_intake?.stage === 'imported'))) onWorkspaceNavigate?.(event.data);
      }
      if (cards.length) {
        const last = cards.at(-1)!;
        if (isBatchActive(last) && last.result?.status === 'ready' && last.result.autoOpen
            && lastWorkspace?.stage === 'annotation' && lastWorkspace.cube_id === last.result.openCubeId) {
          callbacks.current.onBatchOpen?.({ result: last.result, epoch: requestEpoch, generation });
        }
      }
      for (const preview of proposedCandidates(result.events)) onPreviewCandidate?.(preview.cube_id, preview.candidate_ref);
      if (bandAction) reconcileBand(requestSessionId,requestId,result.events);
      const changed = bandAction ? [] : changedCubes(result.events, requestWorkspace);
      if (changed.length) onDataChanged?.(changed);
      const reviewImages=result.events.find(event=>event.event==='step' && event.data.status==='ok' &&
        event.data.result_summary.review_images===true);
      const id=requestSessionId;
      try {
        const detail=await agent.getSession(id);
        const page=await agent.getHistory(id);
        if (currentTicket(requestEpoch) && sessionId.current===id) {
          if(detail.id!==id||page.session_id!==id||!detail.boot_id||detail.project_id&&detail.project_id!==requestProject
            ||callbacks.current.bootId&&detail.boot_id!==callbacks.current.bootId)throw {error:'SESSION_IDENTITY_MISMATCH'};
          if('ui_action' in body && body.ui_action.kind==='inference_adjust' &&
              detail.workflow_state?.inference?.revision===body.ui_action.expected_revision+1 &&
              result.events.some(event=>event.event==='step' && event.data.tool==='experiments.inference_presentation' &&
                event.data.status==='ok' && event.data.result_summary.adjustment_saved===true))setInferenceEdit();
          const task=detail.automatic_task;
          if(!chatScope && reviewImages?.event==='step' && task &&
            reviewImages.data.result_summary.receipt_ref===task.job_ref){
            if(reviewImages.data.result_summary.review_saved_images===true){
              if(task.saved_images?.length)openChatScope({items:task.saved_images,saved:true});
            } else if(task.images?.length)openChatScope({batch:task.job_ref,items:task.images});
          }
          setSessionDetail(detail);historyRows.current=page.events;setHistoryBefore(page.next_before);
          hydrate(detail,page.events,true);setRecoveryFailed(false);setSyncError(null);
          // Only a live, completed chat can move focus. Hydration and recovery never replay navigation.
          if ('content' in body && detail.request?.request_id===requestId && detail.request.status==='completed'
              && !detail.pending && !pending.stopped && !stopRequested.current) {
            const canvas=canvasControl.current;
            const command=canvasReceipt(result.events);
            if(command && !detail.annotation_card){
              if(chatScope){
                if(!canvas||canvas.binding!==canvasBinding||!canvas.canDiscuss)
                  setSyncError('画布状态已变化，未执行本次画布操作。');
                else canvas.run(command.action==='open'?{action:'focus'}:command);
              }else if(command.action==='open'&&!canvas){
                const intake=detail.current_intake;
                if(command.intake_id && (command.intake_id!==intake?.id||intake.stage!=='imported'
                    ||command.targets?.length!==intake.imported_count))
                  setSyncError('当前导入批次已变化，请重新打开标注。');
                else {
                  manualTargets=command.targets??records.map(r=>r.id);
                  if(!manualTargets.length)setSyncError('当前没有可标注的图片，请先导入数据。');
                }
              }
            }
            if(chatScope && !annotationLocked && canvas && canvas.binding===canvasBinding && result.events.some(event=>
              event.event==='step' && event.data.status==='ok' && (
                detail.workflow_state?.sampling==='review' && event.data.tool==='experiments.sampling_presentation'
                || detail.annotation_card?.kind==='automatic' && event.data.tool==='automatic.plan'
                   && event.data.result_summary.stage==='preview'))){
              openChatScope();
            }
            const link=result.events.filter(event=>event.event==='step' && event.data.status==='ok'
              && event.data.tool==='experiments.csv_training_created').at(-1);
            const receipt=link?.event==='step' ? link.data.result_summary : undefined;
            const target=receipt?.target_session_id;
            if(typeof target==='string' && target && target!==id) {
              const next=await agent.getSession(target);
              if(!currentTicket(requestEpoch) || sessionId.current!==id || projectRef.current!==requestProject ||
                  callbacks.current.generation!==requestGeneration || latestRequest.current!==requestId)return;
              if(next.id!==target || next.project_id!==requestProject || next.boot_id!==detail.boot_id ||
                 next.scope.kind!=='global' || next.pending || next.request || !next.workflow_state?.training_draft?.active ||
                 next.workflow_state.training_draft.revision!==receipt?.revision) {
                setSyncError('新方案状态已变化，请在会话列表中核对。');
                return;
              }
              updateSessionRow(target,summarize(next));
              const operation=beginSessionChange(true);
              if (!operation)return;
              submitted.current.delete(id);
              try { await openSession(target,requestEpoch,true); }
              finally { endSessionChange(operation); }
            }
          }
        }
      } catch(error) {
        if(currentTicket(requestEpoch)&&sessionId.current===id){
          // The authenticated response already arrived. A failed readback does
          // not turn its completed tools or reply into a failed submission.
          setRecoveryFailed(true);
          setSyncError('本次响应已保留，但会话状态刷新失败：'+requestError(error)+'。请核对会话状态，未自动重发。');
        }
      }
      if (manualTargets?.length && currentTicket(requestEpoch) && sessionId.current===requestSessionId) {
        const targets = manualTargets;
        if (targets.some(cube => !recordIndex.has(cube))) {
          setSyncError('本次标注范围的数据列表尚未读全，请刷新数据列表后重试。');
        } else {
          try {
            const detail=await agent.selectCube(requestSessionId, targets[0]);
            if (currentTicket(requestEpoch) && sessionId.current === requestSessionId) {
              setSessionDetail(detail);
              manualScope(targets);
            }
          } catch (error) {
            if (currentTicket(requestEpoch)) setSyncError('工作台打开失败，请重试：'+requestError(error));
          }
        }
      }
    } catch (error) {
      if (epoch.current === requestEpoch) {
        if(!sessionId.current || error&&typeof error==='object'&&(error as {pre_execution?:boolean}).pre_execution){
          setRecoveryFailed(false);setStopError(null);
          dispatch({type:'failed',detail:requestError(error),preExecution:true});
          return;
        }
        setRecoveryFailed(true);
        dispatch({ type: 'failed', detail: requestError(error) + '；先核对会话状态和历史，未自动重发。' });
        const id=sessionId.current;
        if (id) {
          try { const detail=await agent.getSession(id);const page=await agent.getHistory(id);
            if(currentTicket(requestEpoch)&&sessionId.current===id&&detail.id===id&&page.session_id===id&&
               (!detail.project_id||detail.project_id===requestProject)&&(!callbacks.current.bootId||callbacks.current.bootId===detail.boot_id)){
              accepted ||= page.events.some(event=>event.request_id===requestId&&['done','clarify','human_check','plan'].includes(event.kind));
              setSessionDetail(detail);setRecoveryFailed(false);historyRows.current=page.events;setHistoryBefore(page.next_before);hydrate(detail,page.events);
            }
          } catch { /* Unknown remains unknown. A new send requires an explicit user action. */ }
        }
      }
    } finally {
      replyStream.finish(requestId);
      if(outgoing&&!accepted){
        if(hasMessage(owner.draft))(owner.unsent??=[]).push(outgoing);
        else owner.draft=outgoing;
        if(owner===composer.current){if(owner.draft===outgoing)disarm();redraw();}
      }
      if(submittedId && submitted.current.get(submittedId)?.requestId===requestId) {
        submitted.current.delete(submittedId);
        if(epoch.current!==requestEpoch)void refreshBackground(submittedId);
      }
      if (epoch.current===requestEpoch && bandAction && !hasRunningRequest()) setBandApplying(false);
      if (epoch.current === requestEpoch) {inFlight.current = false;setStopping(false);}
    }
  };
  const startAnnotation = async(mode:'per_image'|'all',targets?:string[])=>{
    if(!enabled||inFlight.current||sessionOperation.current||state.pending||loading)return;
    const cubeIds=targets?[...targets]:records.map(row=>row.id);
    if(!cubeIds.length)return;
    const ticket=epoch.current;inFlight.current=true;setLoading(true);
    const requestId=crypto.randomUUID();
    dispatch({type:'send',at:Date.now(),content:mode==='all'?'选择提前生成全部超像素':'选择逐张生成超像素',requestId});
    try {
      const id=await ensureSession();
      if(!currentTicket(ticket))return;
      const accepted=await agent.startAnnotation(id,cubeIds,mode,requestId);
      if(!currentTicket(ticket)||sessionId.current!==id)return;
      setTaskCards(current=>[...current,{taskId:accepted.task_id,sessionId:id,generation,requestId,targetCubeIds:cubeIds,onDemand:mode==='per_image',authorizationId:accepted.flow_id}]);
      const detail=await agent.getSession(id);
      const page=await agent.getHistory(id);
      if(currentTicket(ticket)){setSessionDetail(detail);historyRows.current=page.events;setHistoryBefore(page.next_before);hydrate(detail,page.events);}
    } catch(e){if(currentTicket(ticket))dispatch({type:'failed',detail:requestError(e)});}
    finally {if(currentTicket(ticket)){inFlight.current=false;setLoading(false);}}
  };
  const taskActive=(card:TaskCard)=>enabled&&card.sessionId===sessionId.current&&card.generation===generation;
  const prepareCube=async(cubeId:string,authorizationId?:string)=>{
    const id=sessionId.current,startingGeneration=callbacks.current.generation;
    if(!id)throw new Error('请先在助手中选择标注方式');
    const submitted=await agent.prepareCube(id,cubeId,crypto.randomUUID(),authorizationId);
    while(callbacks.current.enabled&&callbacks.current.generation===startingGeneration&&sessionId.current===id){
      const result=await agent.annotationTask(id,submitted.task_id);
      if(result.session_id!==id||result.task_id!==submitted.task_id||callbacks.current.bootId&&result.owner_boot_id!==callbacks.current.bootId)throw new Error('准备任务归属不一致');
      if(result.task_status==='completed'&&result.counts.ready===1)return;
      if(['completed','failed','canceled'].includes(result.task_status))throw new Error(result.error??'本图超像素未就绪，请返回助手核查或重试');
      await new Promise(resolve=>setTimeout(resolve,750));
    }
    throw new Error('会话或引擎已变化，已停止等待旧任务');
  };
  const openTask=(card:TaskCard,result:BatchResult)=>{
    if(!taskActive(card)||inFlight.current||state.busy)return;
    const targetCubeIds=card.targetCubeIds??result.members.map(m=>m.cubeId);
    const targets = new Set(targetCubeIds);
    if(result.readyMembers.some(m=>!targets.has(m.cubeId)))return;
    onDataChanged?.(result.readyMembers.map(m=>m.cubeId));
    callbacks.current.onBatchOpen?.({result,epoch:epoch.current,generation,targetCubeIds,onDemand:true,authorizationId:card.authorizationId??result.authorizationId});
  };
  const openAnnotation = async (cubeIds: string[], method: 'sam' | 'superpixels' | 'automatic' = 'automatic') => {
    if (annotationLocked || !enabled || inFlight.current || state.busy || !cubeIds.length || cubeIds.some(cube => !recordIndex.has(cube))) return;
    const ticket = epoch.current;
    try {
      const id = await ensureSession();
      const detail=await agent.selectCube(id, cubeIds[0]);
      if (currentTicket(ticket) && sessionId.current === id) {
        setSessionDetail(detail);
        if (method==='superpixels') onAnnotationOpen?.(cubeIds, method);
        else manualScope(cubeIds);
        return true;
      }
    } catch (failure) { if (currentTicket(ticket)) setSyncError(requestError(failure)); }
  };
  const retriedTask=(card:TaskCard,taskId:string,requestId:string,mode:'failed'|'remaining')=>{
    if(taskActive(card)){
      setTaskCards(current=>[...current,{...card,taskId,requestId}]);
      if(inFlight.current||state.busy||state.pending)return; // The journal is restored with the active request; do not clear its pending/busy state.
      dispatch({type:'send',at:Date.now(),content:mode==='failed'?'重试失败项':'继续未完成的超像素任务',requestId});
      dispatch({type:'events',requestId,events:[{event:'done',data:{content:'超像素任务已受理。',step_count:0,task_result:'working',annotation_task_id:taskId}}]});
    }
  };
  const focusCanvas=async(cubeId:string,focused:boolean)=>{
    const ticket=epoch.current;
    const id=focused?await ensureSession():sessionId.current;
    if(id){
      await agent.focusCanvas(id,cubeId,focused);
      if(focused&&!activeRef.current){
        const detail=await agent.getSession(id);
        if(currentTicket(ticket)&&sessionId.current===id){setSessionDetail(detail);}
      }
    }
  };
  const replying=state.busy || active?.request?.status==='running';
  const mentionRequest=useRef(0);
  const pendingMentions=useRef<MessageDraft|null>(null);
  async function resolveDraft(target:MessageDraft,text:string,interactive:boolean){
    const owner=sessionId.current,project=projectRef.current,ticket=epoch.current;
    if(!interactive&&pendingMentions.current===target)return false;
    if(interactive)pendingMentions.current=target;
    const serial=++mentionRequest.current,original=target.text,picked=target.objects;
    const current=()=>serial===mentionRequest.current&&target===composer.current.draft&&target.text===original
      &&target.objects===picked&&owner===sessionId.current&&project===projectRef.current&&ticket===epoch.current
      &&callbacks.current.generation===generation;
    try{
      if(!owner||!project)throw new Error();
      const rows=await resolveMentions(text,picked??[],async alias=>{
        const page=await agent.objects(owner,{project_id:project,search:alias});
        if(page.session_id!==owner||page.project_id!==project)throw new Error();
        return page.items;
      });
      if(!current())return false;
      target.objects=rows;
      redraw();
      return true;
    }catch{
      if(interactive&&current())setSyncError('引用未能核对，请在当前对话重新选择。消息未发送。');
      return false;
    }finally{
      if(interactive&&pendingMentions.current===target&&serial===mentionRequest.current)pendingMentions.current=null;
    }
  }
  useEffect(()=>{
    if(!active?.id||!occurrences(content).length||pinsFor(content,draft.objects))return;
    const timer=setTimeout(()=>{void resolveDraft(draft,content,false);},250);
    return ()=>clearTimeout(timer);
  },[draft,content,active?.id,projectId,generation]);
  const sendBlockedReason=!projectId?'请先创建或选择项目。':!enabled?'本机引擎尚未就绪，请稍后再发送。':loading?'正在载入会话，请稍后再发送。':
    archivingSessionId?'正在移除会话，请稍后再发送。':recoveryFailed?'会话状态尚未确认，请点击“核对会话状态”，不会自动重发原请求。':
    replying?'正在回复中，请等待回复完成或先停止回复。':null;
  const currentId=active?.request?.request_id;
  const recoveryInput=historyRows.current.find(row=>row.request_id===currentId && row.payload.recover_request_id)?.payload.recover_request_id;
  const recoveryId=typeof recoveryInput==='string'?recoveryInput:currentId;
  const related=state.entries.filter(entry=>entry.requestId===recoveryId);
  const original=related.find(entry=>entry.event==='user');
  const originalText=original?.event==='user'?original.data.content:'';
  const waiting=related.some(e=>e.event==='plan'||e.event==='human_check'||e.event==='clarify');
  const stopped=related.some(e=>e.event==='error' && e.data.code==='REQUEST_STOPPED');
  const recoveryNotice=waiting?'原请求正在等待确认或补充信息，尚未继续。':
    stopped?'已停止本次回复。已完成的操作保留。':
    active?.request?.status==='interrupted'&&active.request.boot_id!==active.boot_id?
      '引擎重启后，上一条回复已中断。已完成的步骤保留，原请求未自动重发。':
    related.some(e=>e.event==='step'&&e.data.status==='ok')?'已有步骤回执。可核对原请求并继续未完成的查询。':
    '尚未取得完整答复。可核对原请求，执行结果不明的操作不会重发。';
  const editKey = projectId+':'+active?.id;
  const inferenceEdit = inferenceEdits[editKey];
  const setInferenceEdit = (value?:import('./InferenceAdjustmentForm').InferenceEdit) => setInferenceEdits(current=>{
    const next={...current};
    if(value)next[editKey]=value;
    else delete next[editKey];
    return next;
  });
  return { replying, trainingPicker,setTrainingPicker,reloadCatalog:()=>onCatalogChanged?.(), generation, draft, unsent, restoreUnsent, disarm, pendingAttachments, attachmentsRef, replaceAttachments, inferenceEdit, setInferenceEdit, editorBuffers, projects, projectId, projectError, changeProject, createProject, deleteProject, refreshProjects, refreshProjectCounts, tableSaved, state, dispatch, content, setContent, runtime, request, sendAction, choices, selected, selectedChoice, startNew,
    toggleObject,prepareSelection, editComposer, submitComposer: async (text: string) => {
      const target=composer.current.draft;
      const content=composeOutgoingMessage(text,target.files);
      if(!occurrences(content).length)
        return request({content:composeOutgoingMessage(text,composer.current.draft.files)}, {fromComposer:true});
      if(!pinsFor(content,target.objects)){
        if(!await resolveDraft(target,content,true)||content!==composeOutgoingMessage(target.text,target.files))return;
      }
      const references=pinsFor(content,target.objects);
      if(!references)return;
      return request({content,...(references?{references}:{})}, {fromComposer:true});
    },
    enabled: enabled && !loading, canSend:sendBlockedReason===null, sendBlockedReason,
    active, activeSessionId:sessionId.current, historyBefore, loading, sessions, sessionsCursor, sessionsLoading, sessionsError, archivingSessionId,
    refreshSessions, loadMoreSessions, archiveSession, clearSessionsError,
    sessionSwitchDisabled:annotationLocked||!enabled||loading||!!archivingSessionId||!!sessionOperation.current||!projectId,
    sessionControlsDisabled:annotationLocked||!enabled||loading||!!submitted.current.size||sessions.some(row=>row.request?.status==='running')||state.busy||inFlight.current||!!archivingSessionId||active?.request?.status==='running',
    stop, stopping, stopError, syncError, replyStream, refreshSession,
    requestStartedAt:active?.request?.status==='running'?active.request.created_at:inFlight.current?sentAt.current:undefined,
    recoveryId,recoveryNotice,canEditOriginal:!!originalText&&!content,stopped,
    editLastRequest:()=>{if(originalText)setContent(draft=>draft||originalText);},
    continueRequest:()=>recoveryId && request({recover_request_id:recoveryId}),
    switchSession, selectCube, loadOlder, selectionEpoch: epoch.current, isCurrentEpoch: currentTicket, currentEpoch: () => epoch.current,
    bandApplying, bandRevision, workspace, records, catalogPhase, displayName, onWorkspaceChange, batchCards, isBatchActive, openBatch, retryBatch,
    readAutomatic, openAnnotationOverview:onAnnotationOverview, chatScope, openChatScope, canvasControl, annotationLocked, setAnnotationLocked,
    annotationChanged:(ids:string[])=>{onDataChanged?.(ids);},
    annotationSaved:async (ids:string[])=>{
      onDataChanged?.(ids);
      await Promise.all([refreshSession(), refreshProjectCounts(), onCatalogChanged?.()]);
    },
    taskCards, taskActive, openTask, retriedTask, startAnnotation, prepareCube, focusCanvas, bootId, ensureSession, openAnnotation };
}

export type AssistantSession = ReturnType<typeof useSession>;
