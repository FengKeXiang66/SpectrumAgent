import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { acceptSnapshot, type ExitReason, type Snapshot } from './status';
import './ui/tokens.css';
import './ui/components.css';
import './screen-styles';
import { datasets } from './components/datasets/api';
import Composer from './components/assistant/Composer';
import useSession from './components/assistant/useSession';
import S02 from './screens/S02';
import TrainingTaskDock from './components/modeling/TrainingTaskDock';
import useProjectResults from './components/project-results/useProjectResults';
import useProjectsOverview from './components/project-results/useProjectsOverview';
import type {ResultRef} from './components/project-results/api';
import type { CatalogRecord, DatasetRecord, DatasetReference } from './components/datasets/types';
import { describeError } from './components/datasets/types';
import { createCatalogController, emptyCatalog } from './components/datasets/catalog';
import { recordsInOrder } from './components/datasets/selection.ts';
import AppShell from './shell/AppShell';
import { SCREEN_TITLE, type Screen } from './shell/screens';
import type { WorkspaceContext, BatchScope } from './components/assistant/api';
import { selectWorkspace, workspaceDisplay, type WorkspaceDisplay } from './components/assistant/presentation';
import type { WorkspaceEventData } from './components/assistant/sse';

const DatasetPanel = lazy(() => import('./components/datasets/DatasetPanel'));
const S01 = lazy(() => import('./screens/S01'));
const S04 = lazy(() => import('./screens/S04'));
const S09 = lazy(() => import('./screens/S09'));
const S11 = lazy(() => import('./screens/S11'));
const ProjectResults = lazy(() => import('./screens/ProjectResults'));
const AnnotationWorkbench = lazy(() => import('./components/annotation/AnnotationWorkbench'));
const AnnotationOverview = lazy(() => import('./components/annotation/AnnotationOverview'));

const reasons: Record<string, string> = {
  SpawnFailed: '无法启动引擎，请检查程序文件是否完整。',
  JobSetupFailed: '无法建立引擎进程保护。', ResumeFailed: '无法恢复引擎主线程。',
  ProcessIdentityFailed: '无法确认引擎进程身份。', ExitedBeforeReady: '引擎在就绪前退出，请检查程序文件与日志。',
  HandshakeInvalid: '握手文件校验失败，请通过数据目录检查文件并查看日志。',
  StartupTimeout: '引擎启动超过 90 秒，请查看启动日志与错误输出。', HealthIdentityMismatch: '引擎健康响应身份不匹配。',
  SmokeIdentityMismatch: '冒烟响应身份不匹配，已停止连接。', EngineExitedAfterReady: '引擎意外退出。',
};
const initial: Snapshot = { generation_id: 0, phase: 'Starting', pid: null, port: null, boot_id: null, failure: null, cleanup_complete: false };

function reasonCode(reason: ExitReason): string {
  if (typeof reason === 'string') return reason === 'StartupDeadline' ? '启动超时' : '工作线程不可用';
  if ('ProcessExit' in reason) return `退出码：${reason.ProcessExit.code}`;
  if ('Win32' in reason) return `Win32 错误码：${reason.Win32.code}（${reason.Win32.api}）`;
  return `身份校验：${reason.IdentityMismatch.layer}`;
}

export default function App() {
  const [status, setStatus] = useState<Snapshot>(initial);
  const [shellError, setShellError] = useState('');
  const [workspace, setWorkspace] = useState<WorkspaceContext>({});
  const [records, setRecords] = useState<CatalogRecord[]>([]);
  const availableRecords = useMemo(() => records.filter(row => row.available), [records]);
  const [catalog, setCatalog] = useState(emptyCatalog);
  const [catalogController] = useState(() => createCatalogController(datasets, next => { setRecords(next.records); setCatalog(next); }));
  const [refreshVersions, setRefreshVersions] = useState<Record<string, number>>({});
  const [overviewVersions, setOverviewVersions] = useState<Record<string, number>>({});
  const [reviewQueue,setReviewQueue]=useState<import('./components/annotation/overview.ts').ReviewQueue>({ids:[],scope:[],loading:true});
  const overviewChanges = useMemo(() => {
    const result = {...refreshVersions};
    for (const [id, version] of Object.entries(overviewVersions)) result[id] = (result[id] ?? 0) + version;
    return result;
  }, [refreshVersions, overviewVersions]);
  const [navigation, setNavigation] = useState<WorkspaceEventData | null>(null);
  const [annotationBatch, setAnnotationBatch] = useState<BatchScope | null>(null);
  const [annotationTargets, setAnnotationTargets] = useState<string[] | null>(null);
  const batch = useMemo(() => annotationBatch ? {
    datasetVersionId: annotationBatch.result.datasetVersionId,
    memberCount: annotationBatch.targetCubeIds?.length ?? annotationBatch.result.memberCount,
    readyCubeIds: annotationBatch.result.readyMembers.map(item => item.cubeId),
    onDemand: annotationBatch.onDemand,
  } : undefined, [annotationBatch]);
  const overviewRecords = useMemo(() => {
    if (batch) return recordsInOrder(records, annotationBatch?.targetCubeIds ?? batch.readyCubeIds);
    if (!annotationTargets) return records;
    const targets = new Set(annotationTargets);
    return records.filter(row => targets.has(row.id));
  }, [records, annotationBatch, batch, annotationTargets]);
  const annotationRecords = useMemo(() => overviewRecords.filter(row=>row.available), [overviewRecords]);
  const [autoSetup,setAutoSetup]=useState(false);
  const [annotationMethod, setAnnotationMethod] = useState<import('./components/annotation/annotationLevels.ts').AnnotationMode>('automatic');
  const annotationBatchRef = useRef<BatchScope | null>(null);
  const [workspaceName, setWorkspaceName] = useState('');
  const [previewCandidates, setPreviewCandidates] = useState<Record<string, string>>({});
  const [screen, setScreen] = useState<Screen>('s01');
  const [assistantCanvas,setAssistantCanvas]=useState<string>();
  const [focusDatasetSearch, setFocusDatasetSearch] = useState(false);
  const clearDatasetSearchFocus = useCallback(() => setFocusDatasetSearch(false), []);
  const [assistantTab, setAssistantTab] = useState<'guide' | 'tables' | 'recipe'>('guide');
  const [workbenchProject,setWorkbenchProject]=useState<string|null>(null);
  const [openingProject,setOpeningProject]=useState<string|null>(null);
  const workbenchOpening=useRef(false);
  const workbenchTicket=useRef(0);
  const [selected, setSelected] = useState<DatasetRecord | null>(null);
  const canvasAttached=screen==='s05' || (screen==='s01' && !!assistantCanvas && assistantCanvas===selected?.id);
  const [resultSelection, setResultSelection] = useState<ResultRef | null>(null);
  const [rebuildReturn,setRebuildReturn]=useState<{session:string;project:string;cube:string;run:string}|null>(null);
  const [navigationError, setNavigationError] = useState('');
  const [opening, setOpening] = useState(false);
  const openingTicket = useRef(0);
  const annotationNavigationBlocked=useRef(false);
  const returnToOverview = useRef<(() => void) | null>(null);
  const localDisplay = useRef<WorkspaceDisplay>({});
  const changeWorkspace = useCallback((next: WorkspaceContext) => {
    localDisplay.current = workspaceDisplay(localDisplay.current, next, catalogController.snapshot().records);
    setWorkspace(current => selectWorkspace(current, next)); setNavigation(null); setWorkspaceName(localDisplay.current.display_name ?? '');
    setSelected(current => current?.id === next.cube_id ? current : null);
  }, [catalogController]);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const session = useSession({ enabled: status.phase === 'Ready', generation: status.generation_id, bootId: status.boot_id,
    workspace: selected?.id === workspace.cube_id && canvasAttached
      ? workspace : { ...workspace, band_canvas: undefined },
    records, catalogPhase: catalog.phase, displayName: workspaceName, onWorkspaceChange: changeWorkspace,
    onSessionReset: () => {
      setAnnotationTargets(null);
      openingTicket.current++; setOpening(false); setSelected(null); setPreviewCandidates({});
      setNavigation(null); setNavigationError(''); setWorkspaceName(''); localDisplay.current={};
      if(screen !== 's02' && !workbenchOpening.current)setScreen('s01');
    },
    onWorkspaceDisplayChange: selection => {
      localDisplay.current = workspaceDisplay(localDisplay.current, selection, catalogController.snapshot().records);
      setWorkspaceName(localDisplay.current.display_name ?? '');
    },
    onWorkspaceNavigate: selection => {
      if(annotationNavigationBlocked.current){setNavigationError('请先完成当前标注提交，或确认、清除未提交的区域后再导航。');return;}
      annotationBatchRef.current = null; setAnnotationBatch(null); setAnnotationTargets(null); setNavigation(selection);
    },
    onBatchReset: () => { annotationBatchRef.current = null; setAnnotationBatch(null); },
    onAnnotationOverview: (automatic=false) => {
      if (annotationNavigationBlocked.current) { setNavigationError('请先完成或清除当前未提交区域。'); return; }
      openScreen('s05');setAutoSetup(automatic);
    },
    onAnnotationOpen: (cubeIds, method) => {
      if (annotationNavigationBlocked.current) { setNavigationError('请先完成或清除当前未提交区域。'); return; }
      annotationBatchRef.current = null; setAnnotationBatch(null);
      setAnnotationTargets(cubeIds); setAnnotationMethod(method);
      setNavigation({ cube_id: cubeIds[0], stage: 'annotation' });
    },
    onBatchOpen: scope => {
      if (scope.generation !== statusRef.current.generation_id || statusRef.current.phase !== 'Ready') return;
      if(annotationNavigationBlocked.current){setNavigationError('请先完成当前标注提交，或确认、清除未提交的区域后再打开任务。');return;}
      const target = scope.result.openCubeId;
      if (!target || !scope.result.readyMembers.some(item => item.cubeId === target)) return;
      annotationBatchRef.current = scope; setAnnotationBatch(scope);
      setAnnotationTargets(null); setAnnotationMethod('superpixels');
      setNavigation({ cube_id: target, stage: 'annotation' });
    },
    onPreviewCandidate: (cubeId, candidateRef) => setPreviewCandidates(current => ({ ...current, [cubeId]: candidateRef })),
    onCatalogChanged: projectChanged => {
      if(projectChanged) {
        catalogController.reset(statusRef.current.generation_id);
        setResultSelection(null);
      }
      return catalogController.load();
    },
    onDataChanged: cubeIds => setRefreshVersions(current => {
      const next = { ...current };
      for (const cubeId of cubeIds) next[cubeId] = (next[cubeId] ?? 0) + 1;
      return next;
    }) });
  // Keep a submitted stroke snapshot fixed until its response arrives.
  const bandLocked = session.bandApplying || (!!workspace.band_canvas?.strokes?.runs.length && session.state.busy);
  const sessionRef = useRef(session);
  sessionRef.current = session;
  const projectName=session.projects.find(project=>project.id===session.projectId)?.name??'当前项目';
  const workbenchDetail=Boolean(workbenchProject&&workbenchProject===session.projectId);
  const overview=useProjectsOverview(screen==='s02'&&!workbenchDetail&&status.phase==='Ready',status.generation_id);
  const dashboard=useProjectResults(session.projectId,screen==='s02'&&workbenchDetail&&status.phase==='Ready',status.generation_id,{limit:5});
  useEffect(() => {
    if (screen !== 's01') setAssistantTab('guide');
  }, [screen]);
  const createWorkbenchProject = async (name: string, outputRoot?: string): Promise<string | false> => {
    if (workbenchOpening.current || annotationNavigationBlocked.current) return false;
    const ticket = ++workbenchTicket.current;
    workbenchOpening.current = true;
    try {
      const id = await sessionRef.current.createProject(name, outputRoot);
      if (id && ticket === workbenchTicket.current) {
        setWorkbenchProject(id);
        overview.refresh();
      }
      return id;
    } finally {
      workbenchOpening.current = false;
    }
  };
  const enterWorkbenchProject=async(id:string, destination: 's02' | 's05' = 's02')=>{
    if(workbenchOpening.current||annotationNavigationBlocked.current)return;
    if(id===sessionRef.current.projectId){setWorkbenchProject(id);setScreen(destination);return;}
    if(sessionRef.current.sessionControlsDisabled)return;
    const ticket=++workbenchTicket.current,generation=statusRef.current.generation_id;
    workbenchOpening.current=true;setOpeningProject(id);setNavigationError('');
    try{
      const accepted=await sessionRef.current.changeProject(id);
      if(accepted&&ticket===workbenchTicket.current&&generation===statusRef.current.generation_id){
        setWorkbenchProject(id);setScreen(destination);
        if (destination === 's05') {
          setSelected(null); setAnnotationTargets(null); setAnnotationMethod('automatic');
          annotationBatchRef.current = null; setAnnotationBatch(null);
        }
      }
    }finally{workbenchOpening.current=false;setOpeningProject(null);}
  };
  const openProjectResult=(result:ResultRef|null)=>{setResultSelection(result);setScreen('s08');};
  const openResultSource=async(sessionId:string)=>{
    if(sessionRef.current.sessionControlsDisabled){setNavigationError('当前对话仍在处理，请先完成或核对任务后切换。');return;}
    const project=sessionRef.current.projectId;
    await sessionRef.current.switchSession(sessionId);
    if(sessionRef.current.projectId===project&&sessionRef.current.activeSessionId===sessionId)setScreen('s01');
  };
  const statusRef = useRef(status);
  statusRef.current = status;
  const openDataset = useCallback(async (id: string, nextScreen: Screen) => {
    if (statusRef.current.phase !== 'Ready') return;
    if (sessionRef.current.bandApplying) return;
    if(annotationNavigationBlocked.current){setNavigationError('请等待标注提交完成，并确认或清除未提交的区域后再切换。');return;}
    setAssistantCanvas(undefined);
    const startingSession = sessionRef.current.active?.id;
    const selectionEpoch = sessionRef.current.selectionEpoch;
    if (sessionRef.current.state.busy || sessionRef.current.loading) return;
    if (sessionRef.current.active) {
      const accepted=await sessionRef.current.selectCube(id);
      if (!accepted) return;
    }
    if (startingSession!==sessionRef.current.active?.id) return;
    const batch = annotationBatchRef.current;
    if (nextScreen === 's05' && batch && (batch.generation !== statusRef.current.generation_id
        || !(batch.onDemand ? batch.targetCubeIds?.includes(id) : batch.result.readyMembers.some(item => item.cubeId === id)))) {
      setNavigationError('目标不在当前批次就绪集合中，已停止打开。'); return;
    }
    if (catalogController.snapshot().phase !== 'ready') { setNavigationError('请等待数据目录加载完成，或重新加载后再打开。'); return; }
    const ticket = ++openingTicket.current, generation = statusRef.current.generation_id;
    const acceptedEpoch = sessionRef.current.currentEpoch();
    const current = () => ticket === openingTicket.current && generation === statusRef.current.generation_id
      && statusRef.current.phase === 'Ready' && startingSession === sessionRef.current.active?.id
      && sessionRef.current.isCurrentEpoch(acceptedEpoch) && (selectionEpoch<=acceptedEpoch);
    setOpening(true); setNavigationError(''); setSelected(null);
    try {
      // An assistant can reference a newly registered cube before the next
      // catalog refresh. Normal image navigation verifies just the target.
      if (!catalogController.snapshot().records.some(row => row.id === id)) {
        await catalogController.refreshNames([id]);
      }
      if (!current()) return;
      const latest = catalogController.snapshot();
      if (latest.phase !== 'ready') throw new Error(latest.error || '无法核验数据目录，请重试。');
      if (!latest.records.some(row => row.id === id)) throw new Error('数据集已不在当前项目中，请重新加载。');
      const detail = await datasets.open(id);
      if (!current()) return;
      if (catalogController.snapshot() !== latest) throw new Error('目录已更新，请重新选择数据集。');
      if (detail.id !== id) throw new Error('读取的数据与选择不一致，请重试。');
      catalogController.opened(detail);
      changeWorkspace({ cube_id: id }); setSelected(detail); setScreen(nextScreen);
    } catch (failure) {
      if (current()) {
        setNavigationError(describeError(failure)); setScreen(nextScreen === 's05' ? 's05' : 's03');
        if (failure && typeof failure === 'object' && 'error' in failure &&
            (failure.error === 'SOURCE_CHANGED' || failure.error === 'DATASET_NOT_FOUND')) void catalogController.load();
      }
    }
    finally { if (current()) setOpening(false); }
  }, [catalogController, changeWorkspace]);
  useEffect(() => {
    setShellError('');
    setWorkspace({}); setRecords([]); setRefreshVersions({}); setOverviewVersions({}); setNavigation(null); setWorkspaceName(''); setPreviewCandidates({});
    localDisplay.current = {};
    annotationBatchRef.current = null; setAnnotationBatch(null);
    setScreen('s01'); setFocusDatasetSearch(false); setSelected(null); setNavigationError(''); setResultSelection(null);
    workbenchTicket.current++;setWorkbenchProject(null);
    openingTicket.current++; setOpening(false); catalogController.reset(status.generation_id);
  }, [status.generation_id, catalogController]);
  useEffect(() => {
    if (status.phase !== 'Ready') return;
    void catalogController.load(status.generation_id);
    return () => catalogController.cancel();
  }, [status.phase, status.generation_id, catalogController]);
  useEffect(() => {
    localDisplay.current = workspaceDisplay(localDisplay.current, localDisplay.current, records);
    setWorkspaceName(localDisplay.current.display_name ?? '');
    setSelected(current => {
      if (!current) return current;
      const row = records.find(record => record.id === current.id);
      return row?.available ? { ...current, display_name: row.display_name } : null;
    });
  }, [records]);
  useEffect(() => {
    let disposed = false;
    const accept = (next: Snapshot) => {
      if (disposed) return;
      setStatus(previous => acceptSnapshot(previous, next));
    };
    // Subscribe before snapshot to cover the startup/registration race.
    const subscription = listen<Snapshot>('engine-status', event => accept(event.payload));
    void subscription.then(() => invoke<Snapshot>('engine_status')).then(accept)
      .catch(() => { if (!disposed) setShellError('无法读取外壳状态，请查看日志。'); });
    return () => { disposed = true; void subscription.then(unlisten => unlisten()); };
  }, []);
  useEffect(() => {
    if (!navigation) return;
    if (navigation.stage !== 'annotation' && navigation.stage !== 'preprocess') { setNavigation(null); return; }
    if (navigation.stage === 'preprocess') {
      if(screen==='s01')setAssistantTab('recipe');
      setNavigation(null);
      return;
    }
    void openDataset(navigation.cube_id, 's05');
  }, [navigation, openDataset]);
  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => {
      if (screen === 's01' || !event.ctrlKey || status.phase !== 'Ready') return;
      if (event.target instanceof Element && event.target.closest('.composer')) return;
      if (event.key.toLowerCase() === 'k') { event.preventDefault(); composerInput.current?.focus(); }
      if (event.key === 'Enter') { event.preventDefault(); void session.submitComposer(session.content); }
    };
    window.addEventListener('keydown', shortcut);
    return () => window.removeEventListener('keydown', shortcut);
  });
  useEffect(() => {
    if (!session.annotationLocked) {
      setNavigationError(current => current === '请先在对话中确认或取消当前标注操作。' ? '' : current);
    }
  }, [session.annotationLocked]);

  if (status.phase === 'Starting') return <div className="app" data-phase="Starting">
    <main className="failure-page" aria-busy="true">
      <h1>光谱数据 AI Agent</h1>
      <section role="status" aria-live="polite"><h2>正在启动本地工作台…</h2>
        <p>首次启动需加载运行库，可能耗时 30–60 秒。就绪后即可继续操作。</p>
      </section>
      {shellError && <p role="alert">{shellError}</p>}
    </main>
  </div>;
  const failure = status.failure;
  if (status.phase === 'Failed') return <div className="app" data-phase={status.phase}>
    <main className="failure-page">
      <h1>光谱数据 AI Agent</h1>
      <section role="alert">
        <h2>引擎启动或运行失败</h2>
        <p>{failure ? reasons[failure.kind] ?? '引擎发生错误，请查看日志。' : '无法获取失败详情，请查看日志。'}</p>
        {failure && <>
          <p>{reasonCode(failure.exit_reason)}</p>
          {failure.engine_error && <p>引擎短码：{failure.engine_error}</p>}
          <p>握手路径：<code>{failure.handshake_path}</code></p>
          <p>日志路径：<code>{failure.log_path}</code></p>
          {failure.stderr_path && <p>引擎错误输出：<code>{failure.stderr_path}</code></p>}
          <p>数据目录：<code>{failure.data_directory}</code></p>
        </>}
        <button disabled={!status.cleanup_complete} onClick={() => { void invoke('retry_engine').catch(() => setShellError('重试未执行，请查看日志。')); }}>重试</button>
        <button onClick={() => { void invoke('open_data_directory').catch(() => setShellError('无法打开数据目录。')); }}>打开数据目录</button>
        {shellError && <p role="alert">{shellError}</p>}
        {!status.cleanup_complete && <p>上一代引擎尚未完成清理，暂不能重试。</p>}
      </section>
    </main>
  </div>;
  if (status.phase === 'Stopping') return <p role="status">正在关闭</p>;

  const navigationSession = session.active?.id;
  const navigationEpoch = session.currentEpoch();
  const navigationGeneration = status.generation_id;
  const navigationCurrent = () => navigationSession === sessionRef.current.active?.id
    && navigationGeneration === statusRef.current.generation_id && sessionRef.current.isCurrentEpoch(navigationEpoch);
  const datasetScopeCurrent = () => navigationGeneration === statusRef.current.generation_id
    && statusRef.current.phase === 'Ready' && session.projectId === sessionRef.current.projectId;
  const annotationsSaved = (ids: string[]) => {
    if (!ids.length || !datasetScopeCurrent()) return;
    catalogController.updateWorkflow(new Map(ids.map(id => [id, 'need_preprocess' as const])));
    setOverviewVersions(old => {
      const next = {...old};
      for (const id of ids) next[id] = (next[id] ?? 0) + 1;
      return next;
    });
  };
  const openScreen = (next: Screen, record?: DatasetReference, run?: string, tab: 'guide' | 'tables' = 'guide') => {
    if (!navigationCurrent()) return;
    if (session.annotationLocked) { setNavigationError('请先在对话中确认或取消当前标注操作。'); return; }
    if (session.bandApplying) { setNavigationError('请等待波段操作回执。'); return; }
    if (next==='s01' && screen==='s05' && selected && workspace.band_canvas && !workspace.band_canvas.unfinished) {
      setAssistantCanvas(selected.id); setAssistantTab(tab); setNavigationError(''); setScreen(next); return;
    }
    if (screen==='s01' && canvasAttached && next==='s05' && !record) {
      setScreen('s05');setAssistantCanvas(undefined);setNavigationError('');return;
    }
    if(annotationNavigationBlocked.current){setNavigationError('请等待标注提交完成，并确认或清除未提交的区域后再切换。');return;}
    setAssistantCanvas(undefined);
    if (screen === 's05' && next === 's05' && !record && selected && returnToOverview.current) {
      returnToOverview.current();
      return;
    }
    openingTicket.current++; setOpening(false);
    workbenchTicket.current++;
    if(next==='s02')setWorkbenchProject(null);
    if(next==='s01')setAssistantTab(tab);
    setNavigation(null); setNavigationError('');
    setFocusDatasetSearch(next === 's10');
    if (next === 's10') { setScreen('s03'); return; }
    if (next === 's04' || next === 's05') { annotationBatchRef.current = null; setAnnotationBatch(null); setAnnotationTargets(null); }
    if (next === 's05') {
      setAutoSetup(false);setAnnotationMethod('automatic');
      if (!record) { setSelected(null); setScreen('s05'); return; }
    }
    if (next==='s08') setResultSelection(run?{kind:'legacy_model',id:run}:null);
    if (next === 's04' || next === 's05') {
      const id = record?.id ?? workspace.cube_id ?? selected?.id ?? records.find(row => row.available)?.id;
      if (id) { void openDataset(id, next); return; }
      setSelected(null);
    }
    if (session.state.busy && (next === 's04' || next === 's05')) return;
    setScreen(next);
  };
  const renderScreen = (destination=screen) => {
    switch (destination) {
      case 's01': return <S01 session={session} initialTab={assistantTab} onPage={next=>openScreen(next)}
        onData={()=>openScreen('s03')} onResult={openProjectResult} onResults={run=>openScreen('s08',undefined,run)} />;
      case 's03': return <>
        {!session.projectId ? <section className="model-panel" aria-label="项目数据">
          <h2>项目数据</h2><p>创建或打开项目后即可导入图像和光谱表。</p>
          <button type="button" onClick={() => openScreen('s02')}>打开项目工作台</button>
        </section> :
        <DatasetPanel key={`${status.generation_id}:${session.projectId}`} api={datasets} projectId={session.projectId}
          records={records} phase={catalog.phase} error={catalog.error}
          focusSearch={focusDatasetSearch} onSearchFocused={clearDatasetSearchFocus}
          onOpenTables={() => openScreen('s01', undefined, undefined, 'tables')}
          onReload={() => { if (datasetScopeCurrent()) void catalogController.load(status.generation_id); }} onImported={async rows => {
            if (datasetScopeCurrent()) await catalogController.imported(rows);
          }}
          onDeleted={async ids => {
            if (!datasetScopeCurrent()) return;
            catalogController.remove(ids);
            if (workspace.cube_id && ids.includes(workspace.cube_id)) { changeWorkspace({}); void session.selectCube(null); }
            setSelected(current => current && ids.includes(current.id) ? null : current);
            await catalogController.refreshNames();
          }} onOpen={openScreen} onAttachAnnotations={record => {
            setScreen('s01');
            void session.sendAction({kind:'attach_annotations',cube_id:record.id});
          }} onConfigurePreprocess={record => {
            if (!navigationCurrent() || annotationNavigationBlocked.current) return;
            void (async()=>{
              const epoch=session.currentEpoch();
              await session.ensureSession();
              const current=sessionRef.current;
              if(current.isCurrentEpoch(epoch)&&await current.selectCube(record.id)){
                setAssistantTab('recipe');setScreen('s01');
              }
            })().catch(()=>setNavigationError('无法打开当前图片，请核对项目后重试。'));
          }} />}
      </>;
      case 's04': return selected ? <S04 key={selected.id} record={selected} api={datasets} onClose={() => setScreen('s03')} />
        : <section aria-label="S04 数据查看器"><p>请先在数据屏选择数据集。</p><button onClick={() => setScreen('s03')}>返回数据屏</button></section>;
      case 's05': return <>
        {rebuildReturn&&rebuildReturn.project===session.projectId&&rebuildReturn.session===navigationSession
          &&rebuildReturn.cube===selected?.id&&session.active?.regression_rebuild?.source===rebuildReturn.run&&
          <button onClick={()=>openScreen('s08',undefined,rebuildReturn.run)}>返回原训练任务，重新核对保存后的范围</button>}
        <AnnotationOverview autoSetup={autoSetup} key={session.projectId} projectId={session.projectId} projects={session.projects}
          detail={selected?.id} records={overviewRecords}
          datasets={datasets} onReviewQueue={setReviewQueue} versions={overviewChanges} onSaved={annotationsSaved}
          catalogError={catalog.error || session.projectError} onReload={()=>void catalogController.load()}
          restricted={!!batch || !!annotationTargets} onGuard={blocked=>{annotationNavigationBlocked.current=blocked;}}
          disabled={opening || session.loading || session.state.busy || openingProject!==null || catalog.phase!=='ready'}
          switchDisabled={opening || session.sessionControlsDisabled || openingProject!==null}
          onProject={id=>{void enterWorkbenchProject(id,'s05');}} onData={()=>openScreen('s03')}
          onOpen={id=>{
            if (!navigationCurrent() || annotationNavigationBlocked.current) return;
            if (!batch && !annotationTargets) setAnnotationMethod('automatic');
            void openDataset(id,'s05');
          }}/>
        {selected && <AnnotationWorkbench key={selected.id} record={selected}
        assistantHidden={screen==='s01'} bandApplying={bandLocked}
        bandRevision={session.bandRevision?.cube===selected.id?session.bandRevision.revision:undefined}
        impactSession={navigationSession} impactEpoch={session.selectionEpoch}
        overviewAction={returnToOverview} reviewQueue={reviewQueue}
        onReviewChange={id=>setOverviewVersions(old=>({...old,[id]:(old[id]??0)+1}))}
        onFolderChange={()=>{
          if (!datasetScopeCurrent()) return;
          setOverviewVersions(old=>{
            const next = {...old};
            for (const row of annotationRecords) next[row.id] = (next[row.id] ?? 0) + 1;
            return next;
          });
        }}
        onOverview={()=>{
          if (annotationNavigationBlocked.current) return;
          openingTicket.current++; setOpening(false); setNavigation(null); setNavigationError(''); setSelected(null);
        }}
        initialMethod={annotationMethod}
        onSaved={id => annotationsSaved([id])}
        records={annotationRecords} projectRecords={availableRecords} datasets={datasets} batch={batch}
        prepareOnDemand={annotationBatch?.onDemand ? id=>session.prepareCube(id,annotationBatch.authorizationId) : undefined}
        onCanvasFocus={(id,focused)=>session.focusCanvas(id,focused)}
        onNavigationGuardChange={blocked=>{annotationNavigationBlocked.current=blocked;}}
        onReturnToAssistant={completedCubeIds => {
          setScreen('s01');
          if (!completedCubeIds?.length || !datasetScopeCurrent()) return;
          const current = sessionRef.current;
          if (!current.canSend || current.state.pending) {
            current.dispatch({ type: 'failed', detail: '标注已保存，暂时无法打开预处理配置。' + (current.sendBlockedReason ?? '请先处理当前对话中待确认的事项。') });
            return;
          }
          void current.request({ ui_action: { kind: 'annotation_complete', cube_ids: completedCubeIds } });
        }}
        onWorkspaceChange={next => { if (navigationCurrent()) changeWorkspace(next); }} refreshVersion={refreshVersions[selected.id] ?? 0}
        previewCandidateRef={previewCandidates[selected.id]}
        onNavigate={(next, method) => {
          if (!navigationCurrent()) return;
          if (annotationBatchRef.current && !(annotationBatchRef.current.onDemand ? annotationBatchRef.current.targetCubeIds?.includes(next.id) : annotationBatchRef.current.result.readyMembers.some(item => item.cubeId === next.id))) {
            setNavigationError('目标不在当前批次就绪集合中，已停止换图。'); return;
          }
          if (method) setAnnotationMethod(method);
          void openDataset(next.id, 's05');
        }} />}
      </>;
      case 's08': return <ProjectResults key={JSON.stringify([session.projectId,navigationSession,session.selectionEpoch])} projectId={session.projectId} projectName={projectName} generation={status.generation_id}
        initialResult={resultSelection} setSelected={setResultSelection} session={session}
        onEdit={(cube,run)=>{
          if(!navigationCurrent()||!navigationSession||!session.projectId||annotationNavigationBlocked.current||opening)return;
          setRebuildReturn({cube,run,session:navigationSession,project:session.projectId});
          annotationBatchRef.current=null;setAnnotationBatch(null);setAnnotationTargets(null);setAnnotationMethod('manual');
          void openDataset(cube,'s05');
        }} onSource={id=>{void openResultSource(id);}} onAssistant={()=>openScreen('s01')}/>;
      case 's02': return <S02 records={records} catalogPhase={catalog.phase} catalogError={catalog.error} results={dashboard} projectName={projectName} projectId={session.projectId}
        tableCount={overview.data?.projects.find(project=>project.id===session.projectId)?.table_count??session.projects.find(project=>project.id===session.projectId)?.table_count??0} overview={overview} detail={workbenchDetail}
        disabled={session.sessionControlsDisabled||openingProject!==null} openingProject={openingProject} projectError={session.projectError}
        onSelectProject={id=>{void enterWorkbenchProject(id);}} onOverview={()=>setWorkbenchProject(null)}
        onCreateProject={createWorkbenchProject}
        onOpenData={() => openScreen('s03')} onOpenTables={() => openScreen('s01', undefined, undefined, 'tables')}
        onOpenResult={openProjectResult} onOpenResults={()=>openProjectResult(null)} onAssistant={()=>openScreen('s01')} onContinueAnnotation={() => openScreen('s05')} />;
      case 's09': return <S09 records={records} />;
      case 's11': return <S11 status={status} onBack={() => openScreen('s02')} />;
      default: return <section className="screen-placeholder" data-screen={screen} aria-label={`${SCREEN_TITLE[screen]}（后续批次启用）`}>
        <p>本屏在后续批次启用。</p>
        <button onClick={() => setScreen('s03')}>返回数据屏</button>
      </section>;
    }
  };
  return <div className="app" data-phase={status.phase}>
    <AppShell screen={screen} bodyKey={canvasAttached?'s05':screen} onNavigate={next => openScreen(next)} topActions={<>
      <span aria-label="产品版本">版本 {__SPECTRUM_PRODUCT_VERSION__}</span>
      <TrainingTaskDock ready={status.phase === 'Ready'} bootId={status.boot_id} projectId={session.projectId}
        generation={status.generation_id} onResult={result => {
          if (annotationNavigationBlocked.current) { setNavigationError('请先确认或清除选区，并等待标注提交完成。'); return; }
          openProjectResult(result);
        }} onOpenResults={id => openScreen('s08', undefined, id)} />
      <button onClick={() => openScreen('s11')}>设置</button>
    </>} assistant={screen === 's01' ? null : <Composer session={session} screen={screen} inputRef={composerInput} onExpand={() => openScreen('s01')} />}>
      {(navigationError || shellError) && <pre role="alert">{navigationError || shellError}</pre>}
      {opening && <p role="status">正在核验源文件并读取数据详情…</p>}
      <Suspense fallback={<p role="status">正在加载{SCREEN_TITLE[screen]}…</p>}>
        {canvasAttached && <div style={{display:screen==='s05'?'contents':'none'}} inert={screen!=='s05'||bandLocked}>
          {renderScreen('s05')}
        </div>}
        {screen!=='s05' && renderScreen()}
      </Suspense>
    </AppShell>
  </div>;
}
