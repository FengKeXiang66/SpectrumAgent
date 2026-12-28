import SaveDialog, { type Intent } from './SaveDialog.tsx';
import type { SaveReceipt, SaveSummary } from './api.ts';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import type { DatasetRecord, DatasetReference, DatasetTransport, MeanSpectrum, Preview, SpectrumRegion } from '../datasets/types.ts';
import { displayName } from '../datasets/types.ts';
import { recordsInOrder } from '../datasets/selection.ts';
import { annotations, publication } from './api.ts';
import { automatic as autoApi } from './auto-api.ts';
import { describeAnnotationError, type AnnotationApi, type ExportResult, type Geometry, type JsonProjectionStatus, type LabelSchema, type Png, type Quality, type Seed, type SegmentsMap, type SuperpixelReport, type Working, type SamPrompt, type SamView } from './types.ts';
import { annotationBadge } from './annotationStatus.ts';
import { readSummaries, type ReviewQueue } from './overview.ts';
import SpectrumReview from './SpectrumReview.tsx';
import { eraseAndRefresh, formatReviewCos, formatReviewNumber } from './spectrumReview.ts';
import { candidateKey, editThenRead, orderedLabels, readWorking, recoverSelection, selectedCandidate, statistics, workingView } from './working.ts';
import { bindingProblem, changeLabelKey, chord, defaultPreferences, labelKey, resolveShortcut, type Command, type Preferences, type Tool } from './shortcuts.ts';
import AnnotationCanvas, { type PromptMode } from './canvas/AnnotationCanvas.tsx';
import LabelPanel from './LabelPanel.tsx';
import type { FolderSource } from './folderNames.ts';
import { pendingImages } from './pending.ts';
import CandidateQueue from './CandidateQueue.tsx';
import { drafts } from './draft-api.ts';
import DisplayToolbar, { SpectrumReadout } from './display/DisplayToolbar.tsx';
import { DEFAULT_LUT, changeLut, displayRequest, validRgb, wavelengthUnit, type CanvasStretch, type DisplayMode, type InspectionMode, type LutParameters, type Rgb } from './display/display.ts';
import './annotation.css';
import './annotation-skin.css';
import type { WorkspaceContext } from '../assistant/api.ts';
import { candidatePreviewKey } from '../assistant/presentation.ts';
import { createBlockEditQueue, type BlockEditQueue, type PendingBlockEdit } from './block-edits.ts';
import SamEdgeTrim from './SamEdgeTrim.tsx';
import { DEFAULT_EDGE_TRIM, EDGE_TRIM_KEY, edgeTrimPreferences, edgeTrimRadius, type EdgeTrimPreferences } from './samEdgeTrim.ts';
import { Icon, Popup, Sheet } from './WorkbenchControls.tsx';
import './workspace.css';
import AutomaticPanel, { type AutoImageState } from './AutomaticPanel.tsx';
import CanvasTools from './CanvasTools.tsx';
import BandSelection, { useBandSelection } from './BandSelection.tsx';
import BatchPreparation from './BatchPreparation.tsx';
import LiveImage, { LiveLegend, type LiveStage } from './LiveImage.tsx';
import { latestResult, livePreparation, playbackFrame, preparationRunning, type Playback, type PreparationJob } from './preparation-api.ts';
import { ASSISTED_METHODS, modeTools, modeToolName, type AnnotationLevel, type AnnotationMode } from './annotationLevels.ts';

type Props = { record: DatasetRecord; records: (DatasetReference & { workflow_status?: string })[]; datasets: DatasetTransport;
  impactSession?: string; impactEpoch?: number;
  projectRecords?: readonly FolderSource[];
  initialMethod?: AnnotationMode;
  api?: AnnotationApi; onNavigate(record: DatasetReference, method?: AnnotationMode): void;
  batch?: { datasetVersionId: string | null; memberCount: number; readyCubeIds: string[]; onDemand?:boolean }; onReturnToAssistant?(completedCubeIds?: string[]): void;
  prepareOnDemand?(id:string):Promise<void>;
  assistantHidden?:boolean; bandApplying?:boolean; bandRevision?:number;
  onCanvasFocus?(id:string,focused:boolean):Promise<void>;
  onNavigationGuardChange?(blocked:boolean):void;
  reviewQueue?:ReviewQueue;
  onReviewChange?(id:string):void;
  onOverview?():void;
  onFolderChange?():void;
  overviewAction?: {current: (()=>void) | null};
  onSaved?(id: string): void;
  onWorkspaceChange?(context: WorkspaceContext): void; refreshVersion?: number; previewCandidateRef?: string };
const preferenceKey = 'spectrum.annotation.shortcuts.v1';
const commandNames: Record<Command, string> = { confirm: '确认候选', undo: '撤销', diffuse: '扩散工具', brush: '画笔/涂鸦提示',
  polygon: '多边形', erase: '橡皮', click: '点选', previous: '上一张', next: '下一张', save: '保存', pan: '平移' };
function loadPreferences(): Preferences {
  try {
    const stored = JSON.parse(localStorage.getItem(preferenceKey) ?? 'null') as Preferences | null;
    if (stored && typeof stored.enabled === 'boolean' && stored.bindings && stored.labelKeys
        && Object.keys(stored.bindings).length === Object.keys(defaultPreferences().bindings).length
        && Object.keys(defaultPreferences().bindings).every(key => typeof stored.bindings[key as Command] === 'string')
        && !bindingProblem(stored.bindings)) return stored;
  } catch { /* Storage is optional. Sidecar working data is never stored here. */ }
  return defaultPreferences();
}

export default function AnnotationWorkbench({ record, records, projectRecords, datasets, api = annotations, onNavigate: navigateRecord,
  impactSession, impactEpoch,
  assistantHidden, bandApplying, bandRevision, onWorkspaceChange, refreshVersion = 0, previewCandidateRef, batch, onReturnToAssistant, prepareOnDemand, onCanvasFocus, onNavigationGuardChange, onSaved, onOverview, reviewQueue, onReviewChange, onFolderChange, overviewAction, initialMethod = 'automatic' }: Props) {
  const id = record.id;
  const [working, setWorking] = useState<Working | null>(null);
  const focusCallback=useRef(onCanvasFocus);focusCallback.current=onCanvasFocus;
  const workspaceCallback = useRef(onWorkspaceChange); workspaceCallback.current = onWorkspaceChange;
  useEffect(()=>{
    return()=>{void focusCallback.current?.(id,false).catch(()=>undefined);};
  },[id]);
  const [metadataCube, setMetadataCube] = useState<string>();
  const [schemas, setSchemas] = useState<LabelSchema[]>([]);
  const [hasSaved, setHasSaved] = useState(false), [projectName, setProjectName] = useState('');
  // undefined = listing not read yet; null = engine did not return the field.
  const [projectionStatus, setProjectionStatus] = useState<JsonProjectionStatus | null | undefined>(undefined);
  const [segmentation, setSegmentation] = useState<Png | null>(null);
  const [segments, setSegments] = useState<SegmentsMap | null>(null);
  const [reload, setReload] = useState(0);
  // A reopened dataset can have the same id. Only share choices within this load.
  const load = useMemo(() => ({ id, api, datasets, dataset: record.dataset, reload }), [id, api, datasets, record.dataset, reload]);
  type DisplayState = {
    load: typeof load; mode: DisplayMode; band: number; manual?: Rgb; auto?: Rgb;
    frame?: { png: Preview; stretch: CanvasStretch };
  };
  const initialDisplay = (): DisplayState => ({ load, mode: 'auto', band: 0 });
  const [display, setDisplay] = useState<DisplayState>(initialDisplay);
  if (display.load !== load) setDisplay(initialDisplay());
  const bandCount = record.dataset.shape[2], unit = wavelengthUnit(record.dataset.metadata);
  const changeMode = (mode: DisplayMode) => setDisplay(previous => ({ ...previous, mode }));
  const [displayStretch, setDisplayStretch] = useState<CanvasStretch>('auto');
  const [displayLut, setDisplayLut] = useState<LutParameters>({ ...DEFAULT_LUT });
  const [displayError, setDisplayError] = useState('');
  const [inspection, setInspection] = useState<InspectionMode>('edit');
  const [spectrum, setSpectrum] = useState<MeanSpectrum | null>(null);
  const [spectrumBusy, setSpectrumBusy] = useState(false), [spectrumError, setSpectrumError] = useState('');
  const spectrumTicket = useRef(0);
  const [selectedId, setSelectedId] = useState<string | null>(null), [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [tool, setTool] = useState<Tool>(initialMethod === 'manual' ? 'polygon' : initialMethod === 'superpixels' ? 'click' : 'diffuse'), [tab, setTab] = useState<AnnotationMode>(initialMethod);
  const [reviewOpen, setReviewOpen] = useState(false);
  const selectingBand = tab === 'band';
  const level: AnnotationLevel = tab === 'manual' || selectingBand ? 'L0' : tab === 'automatic' ? 'L2' : 'L1';
  const [autoBusy, setAutoBusy] = useState(false), [autoPreview, setAutoPreview] = useState<import('./types.ts').ReviewPreview | null>(null);
  const [autoState, setAutoState] = useState<AutoImageState>({ pending: 0, status: 'empty' });
  const erasing = tab === 'manual' && tool === 'erase';
  const [eraseRadius, setEraseRadius] = useState(5);
  const showReviewLayer = tab === 'automatic' || erasing || (autoState.cube === id && autoState.status === 'ready');
  const onNavigate = (next: DatasetReference, method: AnnotationMode =
    batch && !(erasing && autoState.status === 'ready') ? tab : 'automatic') => navigateRecord(next, method);
  const [preparationJob, setPreparationJob] = useState<PreparationJob | null>(null);
  const lastPrepared = useRef('');
  const preparationActive = preparationRunning(preparationJob);
  const preparedCurrent = preparationJob?.items.find(row => row.cube_id === id);
  const availableTools = modeTools(tab);
  const pointView = useRef<{config: SamView; view_ref: string} | null>(null);
  const [preparedView, setSamView] = useState<{ config: SamView; view_ref: string; device: string } | null>(null);
  const [samError, setSamError] = useState(''), [samLoading, setSamLoading] = useState(false);
  const [samPrompt, setSamPrompt] = useState<SamPrompt>({ points: [], point_labels: [] });
  const [edgeTrim, setEdgeTrim] = useState<EdgeTrimPreferences>(() => {
    try { return edgeTrimPreferences(JSON.parse(localStorage.getItem(EDGE_TRIM_KEY) ?? 'null')); }
    catch { return { ...DEFAULT_EDGE_TRIM }; }
  });
  const [prompt, setPrompt] = useState<PromptMode>('point'), [draft, setDraft] = useState<Geometry | null>(null);
  // Display defaults with provenance: TASK-04 §5.2, calibrated compactness.
  const [parameters, setParameters] = useState({ n_segments: 200, compactness: .5, pca_components: 5 });
  // TASK-04 §5.3: S1 example default / S05 UI guard default, both adjustable.
  const [threshold, setThreshold] = useState(.92), [queueMinimum, setQueueMinimum] = useState(.60);
  const [force, setForce] = useState(false), [lastSeed, setLastSeed] = useState<Seed | null>(null);
  const [lastGestureRef, setLastGestureRef] = useState<string | null>(null);
  const [draftRevision, setDraftRevision] = useState<number | null>(null);
  const eraseReady = !!autoPreview?.erase_key && autoPreview.revision === draftRevision &&
    autoState.revision === draftRevision && autoState.cube === id && !!autoState.jobRef;
  const pendingSelection = !!draft || selectingBand;
  const [targetBrush,setTargetBrush] = useState<import('./scheme-api.ts').TargetBrush>();
  const band = useBandSelection(api, id, working?.project_id, draftRevision, selectingBand, display.band, schemas);
  const [renderedBand, setRenderedBand] = useState<Png | null>(null);
  const [renderedBase, setRenderedBase] = useState<Preview | null>(null);
  const activeBand = selectingBand ? band.band : display.band;
  const activeMode = selectingBand || bandCount < 3 ? 'single' : display.mode;
  // An untouched manual selector follows auto, including for multi-image preparation.
  const displayRgb = display.manual;
  const previewMode = activeMode === 'rgb' && !displayRgb ? 'auto' : activeMode;
  const stretch = displayStretch === 'manual' ? 'none' : displayStretch;
  const bandConfiguration = selectingBand ? band.info?.configuration : undefined;
  const requestedRgb = previewMode === 'auto' ? display.auto : displayRgb;
  const png = display.frame?.stretch === displayStretch ? display.frame.png : null;
  const base = png && (!selectingBand || bandConfiguration) && (activeMode === 'single'
    ? !png.bands && png.band === activeBand
    : png.bands && png.bands.join(',') === requestedRgb?.join(',')) ? png : null;
  const effectiveLut = displayStretch === 'manual' ? displayLut : DEFAULT_LUT;
  const samConfig = useMemo<SamView | null>(() => base && base === renderedBase ? {
    bands: base.bands ?? [base.band, base.band, base.band],
    stretch,
    ...effectiveLut,
  } : null, [base, renderedBase, stretch, effectiveLut]);
  const samView = tab === 'sam' && preparedView?.config === samConfig ? preparedView : null;
  const currentSamView = useRef(samView);
  currentSamView.current = samView;
  const [note, setNote] = useState('');
  const [resume, setResume] = useState<SaveSummary>();
  const [intent, setIntent] = useState<Exclude<Intent, 'batch'> | null>(null);
  const [reviewEpoch, setReviewEpoch] = useState(0);
  const reviewChanged = useRef(onReviewChange);
  reviewChanged.current = onReviewChange;
  useEffect(()=>{
    if(draftRevision!==null) reviewChanged.current?.(id);
  },[id,draftRevision,reviewEpoch]);
  const postSave = useRef<((saved: boolean) => void) | null>(null);
  const [exportResult, setExportResult] = useState<ExportResult | null>(null), [exportStale, setExportStale] = useState(true);
  const [quality, setQuality] = useState<Quality | null>(null);
  const [lastDiffusion, setLastDiffusion] = useState<{ min: number; enqueued: boolean; blocked: number } | null>(null);
  const [preferences, setPreferences] = useState(loadPreferences), [panHeld, setPanHeld] = useState(false);
  const [starting, setStarting] = useState(false);
  const [liveStage, setLiveStage] = useState<LiveStage>();
  const [sheet, setSheet] = useState<'keys' | 'results' | null>(null);
  const [workingBusy, setBusy] = useState(true), [error, setError] = useState(''), [message, setMessage] = useState('正在读取工作态…');

  const [playback, setPlayback] = useState<Playback | null>(null);
  const canFollow = tab === 'automatic' && !draft && !intent && !sheet &&
    !reviewOpen && inspection === 'edit';
  const followable = canFollow ? livePreparation(preparationJob) : null;
  const live = canFollow ? playbackFrame(preparationJob, playback) : null;
  const mainImage = live?.item;
  const stage = liveStage?.cube === mainImage?.cube_id ? liveStage : undefined;
  const [checkingExit, setCheckingExit] = useState(false);
  const busy = workingBusy || autoBusy || starting || checkingExit;
  const [synchronized, setSynchronized] = useState(false);
  const guardCallback=useRef(onNavigationGuardChange);guardCallback.current=onNavigationGuardChange;
  useEffect(()=>{
    guardCallback.current?.(busy||pendingSelection||!!intent);
    return()=>guardCallback.current?.(false);
  },[busy,pendingSelection,intent]);
  const alive = useRef(true), busyRef = useRef(true);
  busyRef.current = busy;
  const clickQueue = useRef<BlockEditQueue | null>(null), clickingRef = useRef(false);
  const [clicking, setClicking] = useState(false);
  const [pendingClicks, setPendingClicks] = useState<readonly PendingBlockEdit[]>([]);
  const loadTicket = useRef(0);
  const segmentationRef = useRef<string | null>(null);
  const seenRefresh = useRef(refreshVersion);
  const focusedPreview = useRef<string | null>(null);
  const thresholdOnFocus = useRef(threshold), minimumOnFocus = useRef(queueMinimum);
  const labels = useMemo(() => orderedLabels(schemas), [schemas]), stats = statistics(working);
  // A version is only meaningful once at least one pixel carries a label;
  // browsing (zero labeled pixels) must never publish an empty version.
  const hasLabels = (stats?.labeled_pixels ?? 0) > 0;
  const taskRecords = useMemo(() => batch && !batch.onDemand
    ? recordsInOrder(records, batch.readyCubeIds) : records, [batch, records]);
  const reviewScope = useMemo(()=>new Set(reviewQueue?.scope),[reviewQueue?.scope]);
  const navigationRecords = useMemo(()=>reviewQueue?.filtered
    ? taskRecords.filter(item=>item.id===id || reviewScope.has(item.id)) : taskRecords,
    [taskRecords,id,reviewScope,reviewQueue?.filtered]);
  const reviewRecords = useMemo(()=>reviewQueue ? taskRecords.filter(item=>reviewScope.has(item.id)) : taskRecords,
    [taskRecords,reviewQueue,reviewScope]);
  const reviewIds = useMemo(()=>{
    const available=new Set(reviewRecords.map(item=>item.id));
    return reviewQueue?.ids.filter(key=>available.has(key)) ?? [];
  },[reviewQueue,reviewRecords]);
  const nextReview = reviewIds.find(key=>key!==id);
  const imageOptions = useMemo(() => navigationRecords.map(item =>
    <option key={item.id} value={item.id}>{displayName(item)}</option>), [navigationRecords]);
  const finishFollowing = (cube?: string) => {
    setPlayback(null);
    setLiveStage(undefined);
    if (!cube || cube === id || !canFollow || busyRef.current || !synchronized) return;
    const target = navigationRecords.find(item => item.id === cube);
    if (target) onNavigate(target, 'automatic');
  };
  const position = useMemo(() => navigationRecords.findIndex(item => item.id === id), [navigationRecords, id]);
  const pending = useMemo(() => pendingImages(navigationRecords, position), [navigationRecords, position]);
  const isLastImage = position >= 0 && position === navigationRecords.length - 1;
  const dirty = !!working?.params && (['n_segments', 'compactness', 'pca_components'] as const).some(key => parameters[key] !== working.params![key]);
  const batchReady = !batch || !!working?.params && working.superpixel_count > 0
    && working.params.n_segments === 200 && working.params.compactness === .5 && working.params.pca_components === 5
    && working.params.k === 3 && working.params.block_size === 32 && working.params.feature_version === 'pca-global-zscore-clip3-unit-v1';
  const readOnly = !!working?.image_class?.read_only;
  const ready = !!working && synchronized && !readOnly;
  const imageLabel = (autoState.cube===id ? autoState.imageLabel : null) ?? working?.image_class?.label_id;
  useEffect(()=>setSelectedId(imageLabel ?? null),[id,imageLabel]);
  const superpixelsReady = ready && !!segments && !!working?.params && !dirty && batchReady;
  const [bandDrawing, setBandDrawing] = useState(false);
  const bandBrush = selectingBand ? band.recommendation.brush : undefined;
  const baseReady = !!base && base === renderedBase;
  const bandBaseReady = baseReady && base.band === activeBand && !base.bands;
  const bandFrameReady = !bandBrush && !!band.preview && renderedBand === band.preview.overlay && bandBaseReady;
  const canApplyBand = ready && bandFrameReady && !band.recommendation.pending && !!band.preview?.token && labels.some(label => label.id === selectedId);
  const canvasReady = ready && baseReady && (selectingBand ? (bandBrush ? bandBaseReady : bandFrameReady)
    : tab === 'automatic' || !(tool === 'click' || (tool === 'diffuse' && tab !== 'sam')) || superpixelsReady);
  const canvasWorking = useMemo(() => working ? { ...working, queue: working.queue.filter(c => tab !== 'manual' && tab !== 'automatic' && tab !== 'band'
    && (tab === 'sam' ? !!samView && c.method === 'sam' && c.view_ref === samView.view_ref && c.revision === draftRevision : c.method !== 'sam')) } : null,
    [working, tab, samView?.view_ref, draftRevision]);
  const selected = selectedCandidate(canvasWorking, selectedKey);
  const badge = annotationBadge(projectionStatus, Number(hasSaved));
  useEffect(() => {
    if (!previewCandidateRef || focusedPreview.current === previewCandidateRef) return;
    const key = candidatePreviewKey(working, previewCandidateRef);
    if (key !== null) { setSelectedKey(key); setDraft(null); focusedPreview.current = previewCandidateRef; }
  }, [previewCandidateRef, working]);
  const geometry = draft ?? (selected && selected.method !== 'sam' ? { superpixels: selected.superpixels } : null);
  const samSelected = !draft && selected?.method === 'sam' && selected.view_ref === samView?.view_ref ? selected : null;
  const selectedTrim = samSelected?.edge_trim?.radius ?? 0;
  const edgeTrimValue = samSelected ? { enabled: selectedTrim > 0, radius: selectedTrim || edgeTrim.radius } : edgeTrim;
  const validThresholds = Number.isFinite(threshold) && threshold >= -1 && threshold <= 1
    && Number.isFinite(queueMinimum) && queueMinimum >= -1 && queueMinimum <= 1;

  useEffect(() => {
    setHasSaved(false); setResume(undefined); setIntent(null); setDraft(null);
    setProjectionStatus(undefined); // never show the previous cube's badge
    setDraftRevision(null); setLastGestureRef(null);
    pointView.current = null;
  }, [id]);

  useLayoutEffect(() => {
    workspaceCallback.current?.({ cube_id: id, gesture_ref: tab === 'sam' && !samView ? undefined : lastGestureRef ?? undefined,
      band_canvas: draftRevision === null ? undefined : {
        revision: draftRevision, label_id: selectedId ?? undefined,
        display_index: activeMode === 'single' ? activeBand : undefined,
        selection: band.request?.params, configuration: band.request?.configuration,
        strokes: selectingBand && band.request ? {
          generation: band.recommendation.generation, runs: band.recommendation.runs,
        } : undefined,
        unfinished: busy || clicking || !!live || !!sheet || !ready || !!draft || !!selectedKey || !!intent || bandDrawing ||
          !!targetBrush || preparationActive || (selectingBand && !band.request),
      },
      candidate_ref: samSelected?.candidate_ref, view_ref: tab === 'sam' ? samView?.view_ref : undefined,
      annotation_method: tab === 'manual' || tab === 'automatic' || tab === 'band' ? undefined : tab === 'sam' ? 'sam' : 'superpixels' });
  }, [id, lastGestureRef, samSelected?.candidate_ref, samView?.view_ref, tab, activeMode, activeBand,
    draftRevision, selectedId, band.request, busy, ready, draft, selectedKey, intent, bandDrawing, band.recommendation.generation, band.recommendation.runs, !!targetBrush,
    preparationActive, selectingBand, clicking, !!live, !!sheet]);

  const applyWorking = (next: Working) => {
    if (next.draft_revision !== undefined) setDraftRevision(next.draft_revision);
    setWorking(next); setSelectedKey(previous => recoverSelection(next, previous));
    if (next.params) setParameters({ n_segments: next.params.n_segments, compactness: next.params.compactness, pca_components: next.params.pca_components });
  };
  const applySegmentation = (report: SuperpixelReport) => {
    setSegmentation(report.overlay);
    setSegments({ png: report.segments_png, shape: report.segments_shape, counts: report.block_counts });
  };
  const applyRead = (loaded: Awaited<ReturnType<AnnotationApi['getSuperpixels']>>) => {
    if (segmentationRef.current && segmentationRef.current !== loaded.segmentation_ref) {
      setLastGestureRef(null); setLastSeed(null); setLastDiffusion(null); setDraft(null); setSelectedKey(null);
    }
    segmentationRef.current = loaded.segmentation_ref;
    if (loaded.status === 'ready') applySegmentation(loaded.report);
    else { setSegments(null); setSegmentation(null); }
  };
  const readCurrent = async (isLive: () => boolean, expected?:string) => {
    // The listing already includes the full working projection. Use that
    // single snapshot for both the canvas and the saved-version badge.
    const [listing, projects] = await Promise.all([api.current(id), api.projects()]);
    if (expected && (listing.current?.id!==expected || listing.current.cube_id!==id || listing.working.dirty))
      throw new Error('正式标注版本已变化，请刷新本图');
    const next = workingView(listing.working);
    if (!isLive()) return next;
    const tree = await api.labels(next.project_id);
    if (!isLive()) return next;
    setMetadataCube(id);
    setSchemas(tree); setHasSaved(!!listing.current);
    // Only the backend's disk truth decides the badge; versions alone cannot.
    setProjectionStatus(listing.json_projection ?? null);
    setProjectName(projects.find(project => project.id === next.project_id)?.name ?? next.project_id);
    return next;
  };
  useEffect(() => {
    let disposed = false;
    const ticket = ++loadTicket.current;
    const isLive = () => !disposed && alive.current && ticket === loadTicket.current;
    alive.current = true;
    busyRef.current = true; setBusy(true); setSynchronized(false);
    setSegments(null); setSegmentation(null);
    setQuality(null);
    setExportResult(null); setExportStale(true);
    void (async () => {
      try {
        if(focusCallback.current)await focusCallback.current(id,true);
        if(!isLive())return;
        let loaded: Awaited<ReturnType<AnnotationApi['getSuperpixels']>> | null = null;
        let loadFailure: unknown = null;
        try { loaded = await api.getSuperpixels(id); } catch (failure) { loadFailure = failure; }
        if (!isLive()) return;
        if (loaded?.status !== 'ready' && !loadFailure && prepareOnDemand && initialMethod !== 'band') {
          setMessage('正在为当前图片准备超像素…');
          await prepareOnDemand(id);
          if (!isLive()) return;
          loaded=await api.getSuperpixels(id);
          if(!isLive())return;
          if(loaded.status!=='ready')throw new Error('分割准备后仍不可读取，请核查任务状态');
        }
        if (loaded) applyRead(loaded);
        const next = await readCurrent(isLive);
        if (isLive() && next.draft_revision === undefined) {
          const currentDraft = await drafts.get(id);
          if (isLive()) setDraftRevision(currentDraft.revision);
        }
        if (!isLive()) return;
        applyWorking(next);
        if (isLive() && loadFailure) setError(describeAnnotationError(loadFailure));
        if (isLive()) setMessage(loadFailure ? '无法读取已有分割，请刷新重试。' : '');
        if (isLive()) setSynchronized(true);
      } catch (failure) { if (isLive()) setError(describeAnnotationError(failure)); }
      finally { if (isLive()) { setBusy(false); busyRef.current = false; } }
    })();
    return () => { disposed = true; alive.current = false; loadTicket.current++; };
  }, [api, datasets, id, record.dataset]);
  useEffect(() => {
    let cancelled = false;
    setDisplayError('');
    if (base) return;
    setRenderedBand(null);
    setDisplay(previous => previous.frame ? { ...previous, frame: undefined } : previous);
    if (selectingBand && !bandConfiguration) return;
    const request = async () => {
      try {
        const next = await datasets.preview(id, displayRequest(previewMode, activeBand, requestedRgb, stretch, bandCount));
        if (cancelled) return;
        if (next.id !== id || !next.png_base64 || next.width !== load.dataset.shape[1] || next.height !== load.dataset.shape[0] || (activeMode === 'single'
          ? next.bands || next.band !== activeBand
          : !validRgb(next.bands, bandCount) || (previewMode === 'rgb' && next.bands.join(',') !== requestedRgb?.join(',')))) {
          throw new Error('底图与请求不符，请重新加载图片。');
        }
        setDisplay(previous => previous.load !== load ? previous : {
          ...previous, frame: { png: next, stretch: displayStretch },
          ...(previewMode === 'auto' ? { auto: next.bands } : {}),
        });
      } catch (failure) {
        if (cancelled) return;
        setDisplayError(describeAnnotationError(failure));
      }
    };
    const timer = selectingBand ? window.setTimeout(request, 130) : undefined;
    if (!selectingBand) void request();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [load, base, datasets, id, activeMode, requestedRgb, activeBand, displayStretch, stretch, bandCount, selectingBand, bandConfiguration, previewMode]);
  useEffect(() => {
    let cancelled = false;
    setSamView(null); setSamPrompt({ points: [], point_labels: [] }); setSamError('');
    if (tab === 'sam') setLastGestureRef(null);
    if (tab !== 'sam' || !samConfig) { setSamLoading(false); return; }
    setSamLoading(true);
    const timer = window.setTimeout(() => {
      void api.samView(id, samConfig).then(value => {
        if (cancelled) return;
        setSamView({ ...value, config: samConfig });
      }).catch(failure => { if (!cancelled) setSamError(describeAnnotationError(failure)); })
        .finally(() => { if (!cancelled) setSamLoading(false); });
    }, 250);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [api, id, tab, samConfig]);
  useEffect(() => {
    spectrumTicket.current++; setSpectrum(null); setSpectrumError(''); setSpectrumBusy(false);
    return () => { spectrumTicket.current++; };
  }, [id]);
  const readSpectrum = async (region: SpectrumRegion) => {
    const ticket = ++spectrumTicket.current;
    setSpectrumBusy(true); setSpectrumError('');
    try {
      const next = await datasets.spectraMean(id, region);
      if (ticket === spectrumTicket.current) setSpectrum(next);
    } catch (failure) { if (ticket === spectrumTicket.current) setSpectrumError(describeAnnotationError(failure)); }
    finally { if (ticket === spectrumTicket.current) setSpectrumBusy(false); }
  };
  useEffect(() => { try { localStorage.setItem(preferenceKey, JSON.stringify(preferences)); } catch { /* Optional preferences only. */ } }, [preferences]);
  useEffect(() => { try { localStorage.setItem(EDGE_TRIM_KEY, JSON.stringify(edgeTrim)); } catch { /* Optional preferences only. */ } }, [edgeTrim]);

  const recoverWorking = async (isLive: () => boolean) => {
    try {
      if (!isLive()) return;
      const loaded = await api.getSuperpixels(id);
      if (!isLive()) return;
      applyRead(loaded);
      const recovered = await readCurrent(isLive);
      if (isLive()) { applyWorking(recovered); setSynchronized(true); }
    } catch { /* Leave editing disabled until a successful explicit refresh. */ }
  };
  const execute = async (operation: () => Promise<unknown>, success: string, metadata = false, afterRead?: (next: Working) => void, expected?:string): Promise<boolean> => {
    if (busyRef.current) return false;
    const ticket = loadTicket.current;
    const isLive = () => alive.current && ticket === loadTicket.current;
    busyRef.current = true; setBusy(true); setSynchronized(false); setError(''); setMessage('正在处理…');
    try {
      let next: Working;
      if (metadata) {
        await operation();
        if (!isLive()) return false;
        next = await readCurrent(isLive,expected);
      } else {
        next = await editThenRead(api, id, operation);
      }
      if (!isLive()) return false;
      applyWorking(next); setSynchronized(true);
      afterRead?.(next);
      if (isLive()) setMessage(success);
      return true;
    } catch (failure) {
      // A transport failure can follow a successful server write. Re-read the
      // sidecar instead of enabling edits against an obsolete queue/geometry.
      await recoverWorking(isLive);
      if (isLive()) setError(describeAnnotationError(failure));
      return false;
    } finally { if (isLive()) { setBusy(false); busyRef.current = false; } }
  };
  const refreshWorkState = async () => {
    if (busyRef.current) return;
    const ticket = loadTicket.current;
    const isLive = () => alive.current && ticket === loadTicket.current;
    busyRef.current = true; setBusy(true); setSynchronized(false); setError(''); setMessage('正在刷新工作态与超像素…');
    try {
      // Reconcile project label changes before attempting to attach segmentation.
      const next = await readWorking(api, id);
      if (!isLive()) return;
      applyWorking(next);
      const loaded = await api.getSuperpixels(id);
      if (!isLive()) return;
      applyRead(loaded);
      // Attachment can restore block summaries or invalidate old candidates.
      const attached = await readCurrent(isLive);
      if (!isLive()) return;
      applyWorking(attached);
      setSynchronized(true);
      setMessage(loaded.status === 'ready'
        ? '已刷新。'
        : '已刷新，当前图片尚无超像素。');
    } catch (failure) {
      if (isLive()) {
        setSegments(null); setSegmentation(null); setSynchronized(false);
        setError(describeAnnotationError(failure));
        setMessage('刷新未完成，超像素尚不可用；请核查错误后重试。');
      }
    } finally { if (isLive()) { setBusy(false); busyRef.current = false; } }
  };
  useEffect(() => {
    const ticket = loadTicket.current;
    const isLive = () => alive.current && ticket === loadTicket.current;
    const queue = createBlockEditQueue({
      submit: edit => api.regions(id, { superpixels: [edit.blockId] }, edit.action, edit.labelId),
      read: () => readWorking(api, id),
      onRead: next => {
        if (isLive()) { applyWorking(next); setMessage('点击标注已读回，可继续点选。'); }
      },
      onPending: next => { if (isLive()) setPendingClicks(next); },
      onActive: active => {
        if (!isLive()) return;
        clickingRef.current = active; setClicking(active);
        busyRef.current = active; setBusy(active);
        if (active) {
          guardCallback.current?.(true);
          setError(''); setQuality(null); setExportStale(true); setDraft(null);
          setMessage('可连续点选；点击正在按顺序保存。');
        }
      },
      onError: async (failure, interrupted) => {
        if (!isLive()) return;
        setSynchronized(false);
        await recoverWorking(isLive);
        if (isLive()) {
          setError(`${describeAnnotationError(failure)}\n${interrupted} 次点击的同步已中断；已尝试读取实际标注，请核对后重新点击未完成区域。`);
          setMessage('点击同步中断；未自动重试，避免重复提交。');
        }
      },
    });
    clickQueue.current = queue;
    setPendingClicks([]); setClicking(false); clickingRef.current = false;
    return () => { queue.dispose(); if (clickQueue.current === queue) clickQueue.current = null; };
  }, [api, datasets, id, record.dataset]);
  const editBlock = (blockId: number, action: 'confirm' | 'uncertain' | 'erase') => {
    if (!superpixelsReady || (busyRef.current && !clickingRef.current)) return;
    if (action === 'confirm' && !selectedId) { setError('请先选择一个已登记标签。'); return; }
    clickQueue.current?.enqueue({ blockId, action, ...(action === 'confirm' ? { labelId: selectedId! } : {}) });
  };
  useEffect(() => {
    if (seenRefresh.current === refreshVersion || busy) return;
    seenRefresh.current = refreshVersion;
    setExportStale(true);
    const ticket = loadTicket.current;
    void execute(async () => {
      const loaded = await api.getSuperpixels(id);
      if (!alive.current || ticket !== loadTicket.current) return;
      applyRead(loaded);
      if (working?.draft_revision === undefined) {
        const current = await drafts.get(id);
        if (alive.current) setDraftRevision(current.revision);
      }
      if (alive.current) setQuality(null);
    }, '已同步助手执行后的标注状态。', true, next=>{
      if (bandRevision===undefined || draftRevision===bandRevision || next.draft_revision!==bandRevision) return;
      if (selectingBand) closeBand();
      setReviewEpoch(n=>n+1);
    });
  }, [refreshVersion, busy, id]);
  const edit = async (action: 'confirm' | 'uncertain' | 'erase', target = geometry, labelId = selectedId) => {
    if (!ready || (!target && !samSelected)) { setError('请先点击物体生成候选，或完成一个手工区域。'); return false; }
    if (action === 'confirm' && !labelId) { setError('请先选择一个已登记标签。'); return false; }
    if (samSelected && !target) {
      if (action !== 'confirm' || draftRevision === null) return false;
      if (!samSelected.pixel_count) { setError('去边后没有可标注像素，请减小宽度或关闭自动去边。'); return false; }
      const candidate = samSelected;
      const done = await execute(() => api.samAccept(id, { candidate_ref: candidate.candidate_ref, revision: candidate.revision, label_id: labelId! }), '物体已标注，可继续点击下一个物体。', false, () => {
        setSelectedKey(null); setSamPrompt({ points: [], point_labels: [] });
      });
      setExportStale(true); setQuality(null);
      return done;
    }
    setExportStale(true);
    setQuality(null);
    if (erasing && action === 'erase' && target && 'erase_runs' in target && autoState.status === 'ready') {
      if (!eraseReady || !autoState.jobRef || !autoPreview?.erase_key || draftRevision === null) {
        setError('正在同步标注，请等轮廓显示后再擦除。');
        return false;
      }
      const job_ref = autoState.jobRef, erase_key = autoPreview.erase_key;
      const changed = await execute(() => autoApi.decide(id, {action:'erase', job_ref, revision:draftRevision,
        erase_key, erase_runs:target.erase_runs}), '已擦除所选像素，可撤销。');
      if (!changed) setReviewEpoch(n=>n+1);
      return changed;
    }
    const succeeded = await execute(() => api.regions(id, target!, action, action === 'confirm' ? labelId! : undefined),
      action === 'confirm' ? '区域已加入草稿。' : action === 'uncertain' ? '区域已记为不确定（-2）。' : '区域已擦除。');
    if (succeeded) { setDraft(null); setQuality(null); }
    return succeeded;
  };
  const refreshReview = async () => {
    if (!ready) return false;
    return execute(async () => {
      const result = await api.validate(id);
      if (alive.current) setQuality(result);
    }, '质量校验与谱线复核已刷新。');
  };
  const reviewBlockErase = (blockId: number) => eraseAndRefresh(blockId,
    block => edit('erase', { superpixels: [block] }), refreshReview);
  const generate = async () => {
    setQuality(null);
    const ticket = loadTicket.current;
    if (await execute(async () => {
      await api.superpixels(id, { ...parameters, force });
      if (!alive.current || ticket !== loadTicket.current) return;
      const loaded = await api.getSuperpixels(id);
      if (!alive.current || ticket !== loadTicket.current) return;
      if (loaded.status !== 'ready') throw new Error('已提交分割当前不可读，请核查后重试。');
      applyRead(loaded);
    }, '分割已准备并持久化；像素标注和撤销保留。分割引用变化时，旧候选与手势已失效。')) { setDraft(null); setQuality(null); setLastSeed(null); setLastDiffusion(null); }
  };
  const diffuse = async (seed: Seed) => {
    if (!superpixelsReady || !validThresholds) return;
    let admitted = false;
    await execute(async () => {
      const gesture = await drafts.storeGesture(id, seed);
      if (!alive.current) return;
      setLastGestureRef(gesture.gesture_ref); setLastSeed(seed); setDraft(null);
      const result = await api.diffuse(id, seed, { threshold, queue_min_similarity: queueMinimum });
      admitted = result.enqueued;
      if (alive.current) setLastDiffusion({ min: result.candidate.min_similarity, enqueued: result.enqueued, blocked: result.not_queued_reasons.below_queue_min_similarity });
      // Do not store result.queue: the subsequent GET working owns rendering.
    }, '扩散完成，请在右侧确认类别。', false, next => {
      if (admitted && next.queue.length) setSelectedKey(candidateKey(next.queue[next.queue.length - 1]));
    });
  };
  const segmentObject = async (seed: Seed, negative = false, additive = false) => {
    if (!ready || !samView || busyRef.current) return;
    if ('doodle' in seed) { setError('SAM 请使用单击、Shift+单击补点、右键排除或框选提示。'); return; }
    const next: SamPrompt = 'box' in seed ? { points: [], point_labels: [], box: seed.box }
      : negative || additive ? { ...samPrompt, points: [...samPrompt.points, seed.point], point_labels: [...samPrompt.point_labels, negative ? 0 : 1] }
      : { points: [seed.point], point_labels: [1] };
    if (!next.box && !next.point_labels.includes(1)) { setError('请先左键点击目标物体，再右键排除区域。'); return; }
    setSamPrompt(next);
    const checkView = () => {
      if (!alive.current || currentSamView.current !== samView) throw new Error('当前视图已变化，请重新点击物体。');
    };
    await execute(async () => {
      const current = await drafts.get(id);
      checkView();
      const gesture = await drafts.storeGesture(id, seed);
      checkView();
      setLastGestureRef(gesture.gesture_ref); setDraftRevision(current.revision);
      const result = await api.samPredict(id, { view_ref: samView.view_ref, revision: current.revision, prompt: next,
        edge_trim_radius: edgeTrimRadius(edgeTrim) });
      checkView();
      setSelectedKey(result.candidate_ref); setDraft(null);
    }, '物体轮廓已生成；点击标签即可标注，或先切换备选轮廓。');
  };
  const changeEdgeTrim = async (next: EdgeTrimPreferences) => {
    if (busyRef.current) return;
    if (!samSelected) { setEdgeTrim(next); return; }
    let nextRef: string | null = null;
    const updated = await execute(async () => {
      const result = await api.samTrim(id, { candidate_ref: samSelected.candidate_ref,
        revision: samSelected.revision, radius: edgeTrimRadius(next) });
      nextRef = result.candidate_ref;
    }, next.enabled ? '去边预览已更新；确认时保存彩色区域。' : '已恢复原始选区。', false,
    () => { if (nextRef) setSelectedKey(nextRef); });
    if (updated) setEdgeTrim(next);
  };
  const editRegion = async (point: [number, number], remove: boolean) => {
    if (!ready || busyRef.current || !eraseReady || !autoPreview?.erase_key || !autoState.jobRef ||
        draftRevision === null || !samConfig) return;
    const frame = {job_ref:autoState.jobRef, revision:draftRevision, erase_key:autoPreview.erase_key, point};
    const ticket = loadTicket.current;
    const changed = await execute(async () => {
      if (remove) return autoApi.decide(id, {...frame, action:'remove_region'});
      const view = pointView.current?.config === samConfig ? pointView.current : await api.samView(id, samConfig);
      pointView.current = {config:samConfig, view_ref:view.view_ref};
      if (!alive.current || ticket !== loadTicket.current) return;
      const prediction = await api.samPredict(id, {view_ref:view.view_ref, revision:frame.revision,
        prompt:{points:[point], point_labels:[1]}, edge_trim_radius:edgeTrimRadius(edgeTrim)});
      if (!alive.current || ticket !== loadTicket.current) return;
      return autoApi.decide(id, {...frame, action:'fill_region', sam_ref:prediction.candidate_ref});
    }, remove ? '已删除区域，可撤销。' : '已按图片类别补标，可撤销。');
    if (changed) { setQuality(null); setExportStale(true); }
  };
  const quickSave = async (mode: Exclude<Intent, 'batch'>): Promise<boolean> => {
    if (!autoState.jobRef || autoState.revision === undefined || busyRef.current) return false;
    const finalized = autoState.checked || await execute(
      () => autoApi.decide(id, { job_ref: autoState.jobRef!, revision: autoState.revision!, action: 'finalize' }),
      '正在保存整图标注…');
    if (!finalized || !alive.current) return false;
    const ticket=loadTicket.current;
    const live=()=>alive.current && ticket===loadTicket.current;
    let issued:SaveSummary|undefined;
    busyRef.current = true; setBusy(true); setError('');
    try {
      const summary = await publication.summary(id, [id], note);
      const row = summary.items?.[0];
      if (!live()) return false;
      if (summary.items.length!==1 || row?.cube_id!==id || row.issues?.length || !summary.operation) {
        setError(row?.issues?.[0] ?? '当前标注无法保存，请核对后重试。');
        return false;
      }
      if (row.overwrite && !window.confirm('确认用当前标注替换本图已保存的标注？取消将保留原标注和本轮草稿。')) {
        await publication.cancel(id, summary.operation);
        setMessage('已取消保存，草稿已保留。');
        return false;
      }
      issued=summary;
      const { results } = await publication.submit(id, summary);
      if (!live()) return false;
      issued=undefined;
      const receipt = results.find(item => item.cube_id === id);
      const ok = !!receipt?.saved?.export.ok;
      if (!ok) setError(receipt?.error ?? receipt?.saved?.export.error ?? '标注保存未完成，请重试。');
      // Hand the submission lock to execute() for the guarded read-back.
      busyRef.current = false;
      await completeSave(results, ok, mode);
      return ok;
    } catch (failure) {
      if (!live()) return false;
      if (issued) {
        setResume(issued); setIntent(mode);
        setError('提交结果待核实，请重查本次提交。');
        return true;
      }
      setError(describeAnnotationError(failure));
      return false;
    } finally { if (live()) { busyRef.current = false; setBusy(false); } }
  };
  const save = async (mode: Exclude<Intent, 'batch'> = 'single'): Promise<boolean> => {
    if (intent || busyRef.current) return false;
    if (pendingSelection) { setError('请先确认或取消选区，未确认的区域不会写入保存结果。'); postSave.current = null; return false; }
    if (!hasLabels && !canAutoFinalize) { setError('本图尚无已标注像素，请先确认标签后再保存。'); postSave.current = null; return false; }
    if (Array.from(note).length > 2000) { setError('保存备注超过 2000 字符，请缩短后再保存。'); postSave.current = null; return false; }
    if (!ready) { setError('工作态尚未成功读回，请先刷新后再保存。'); postSave.current = null; return false; }
    if (awaitingReview) { setError('请等待整图标注载入后再保存。'); postSave.current = null; return false; }
    if (canAutoFinalize && autoState.jobRef && autoState.revision !== undefined) {
      const saved = await quickSave(mode);
      if (!saved) postSave.current = null;
      return saved;
    }
    setIntent(mode);
    return true;
  };
  const cancelSave = () => { setResume(undefined); postSave.current = null; setIntent(null); };
  const completeSave = async (results: SaveReceipt[], done: boolean, mode = intent) => {
    const ticket=loadTicket.current;
    if (!alive.current) return;
    const saved = results.filter(row => row.saved);
    const current = saved.find(row => row.cube_id === id)?.saved;
    let refreshed = true;
    if (current) {
      refreshed = await execute(async () => {
        setQuality(current.quality); setExportResult(current.export); setExportStale(false);
      }, current.export.ok?'正式标注与聚合光谱已保存。':'正式标注已保存，导出失败。', true, undefined, current.id);
      if (!alive.current || loadTicket.current!==ticket) return;
      if (!refreshed) setError('已收到保存回执，刷新本图失败。请刷新工作态核对版本。');
      else if (!current.export.ok) setError('正式标注已保存，导出失败。'+(current.export.error??''));
      setHasSaved(true); setReviewEpoch(n => n+1);
    }
    if (!alive.current) return;
    for (const row of saved) onSaved?.(row.cube_id);
    if (!done) return;
    const after = postSave.current;
    cancelSave();
    after?.(!!current && refreshed);
    // Advance only after reading the saved image back.
    if ((!mode || mode === 'next') && current && refreshed && canNavigate(1)) {
      guardCallback.current?.(false);
      onNavigate(navigationRecords[position + 1]);
    }
  };
  const [exportFormat, setExportFormat] = useState<'csv'|'npz'|'mat'>('npz');
  const [dataExportPath, setDataExportPath] = useState('');
  useEffect(() => {setDataExportPath('');}, [id]);
  const exportData = async () => {
    await execute(async () => {
      const result = await api.export(id, exportFormat);
      if (alive.current) setDataExportPath(result.path);
    }, `标注数据已导出为 ${exportFormat.toUpperCase()}，保存在项目目录。`);
  };
  const canNavigate = (delta: number) => {
    const target = navigationRecords[position + delta];
    return !pendingSelection && !busyRef.current && synchronized && position >= 0 && !!target
      && (!batch || batch.onDemand || batch.readyCubeIds.includes(target.id));
  };
  const navigate = (delta: number) => {
    if (pendingSelection) { setError('请先确认或取消尚未提交的区域，再切换图片。'); return; }
    if (canNavigate(delta)) onNavigate(navigationRecords[position + delta]);
  };
  const saveAndNavigate = () => {
    if (pendingSelection) { setError('请先确认或取消尚未提交的区域，再切换图片。'); return; }
    if (canNavigate(1)) void save('next');
  };
  const finishAnnotation = () => {
    if (pendingSelection) { setError('请先确认或取消尚未提交的区域，再完成标注。'); return; }
    if (busyRef.current || !ready || !synchronized || (!hasLabels && !canAutoFinalize) || !isLastImage || !onReturnToAssistant) return;
    postSave.current = saved => {
      if (!saved || !alive.current) return;
      guardCallback.current?.(false);
      onReturnToAssistant([id]);
    };
    void save('finish');
  };
  const leaveWorkbench=(leave?:()=>void)=>{
    if(busyRef.current)return;
    if(pendingSelection){setError('请先确认或取消尚未提交的区域，再离开工作台。');return;}
    leave?.();
  };
  const backToOverview = async (next?:string) => {
    if (!onOverview || busyRef.current || intent || pendingClicks.length) return;
    if (pendingSelection) { setError('请先确认或取消尚未提交的区域，再返回全览。'); return; }
    busyRef.current = true;
    guardCallback.current?.(true);
    setCheckingExit(true);
    let leave = false;
    try {
      const [row] = await readSummaries([id]);
      if (!alive.current) return;
      const warning = [
        row.dirty ? '当前修改会保留为草稿，尚未确认保存。' : '',
        samSelected ? '当前 SAM 候选尚未赋类，不会写入草稿。' : '',
        note.trim() ? '离开后会清空本页的保存备注。' : '',
      ].join('');
      leave = !warning || window.confirm(warning+(next?'仍要核查下一张吗？':'仍要返回全览吗？'));
    } catch (failure) {
      if (next) { if(alive.current)setError(describeAnnotationError(failure)); }
      else if (alive.current) leave = window.confirm('无法核对草稿状态。'+describeAnnotationError(failure)+'\n仍要返回全览吗？');
    } finally {
      if (alive.current) {
        busyRef.current = false;
        setCheckingExit(false);
        guardCallback.current?.(false);
        if (leave && next) {
          const target=reviewRecords.find(item=>item.id===next);
          if(target)onNavigate(target,'automatic');
        } else if (leave) onOverview();
      }
    }
  };
  useEffect(() => {
    if (!overviewAction) return;
    overviewAction.current = () => { void backToOverview(); };
    return () => { overviewAction.current = null; };
  });
  // One toolbar owns both the canvas interaction and the inspector.
  const activate = (mode: AnnotationMode, next: Tool = mode === 'superpixels' ? 'click' : 'diffuse') => {
    if (busyRef.current) return;
    if (pendingSelection) { setError('请先确认或取消未确认选区，再切换工具。'); return; }
    if (mode === 'band') {
      guardCallback.current?.(true);
    }
    setInspection('edit'); setReviewOpen(false); setError(''); setMessage('');

    if (mode === tab && tool === next) return;
    setTab(mode); setTool(next);
    setPrompt(next === 'brush' && mode === 'prompt' ? 'doodle' : mode === 'prompt' ? 'box' : 'point');
    setSelectedKey(null); setLastGestureRef(null);
  };
  const closeBand = () => {
    setTab('manual'); setTool('polygon'); setRenderedBand(null);
    setError(''); setMessage('');
  };
  const applyBand = async () => {
    if (busyRef.current || !canApplyBand || !band.request || !band.preview?.token || !selectedId) return;
    const body = { ...band.request, label_id: selectedId, token: band.preview.token };
    setQuality(null); setExportStale(true);
    await execute(() => api.bandApply(id, body), '已将 ' + band.preview.available + ' 个像素加入草稿，可撤销。', false, closeBand);
  };
  const chooseTool = (next: Tool) => {
    if (next === 'erase') activate('manual', next);
    else if (availableTools.includes(next)) activate(tab, next);
    else if (next === 'polygon' || next === 'brush') activate('manual', next);
    else activate(next === 'click' ? 'superpixels' : 'diffuse');
  };
  const selectLabel = (labelId: string) => {
    if (busyRef.current && !clickingRef.current) return;
    if (readOnly || !labels.some(l=>l.id===labelId && !l.is_background)) return;
    const current = working?.image_class;
    if (current && (current.region_count || current.label_id || current.conflict || autoState.jobRef) &&
        (imageLabel !== labelId || current.conflict)) {
      const next = labels.find(l=>l.id===labelId)?.name;
      if (draftRevision == null || clickingRef.current || !window.confirm('整图改为「'+next+'」？本图所有区域将一起改类，轮廓保持不变。保存后同步图片类别。')) return;
      void execute(()=>api.imageClass(id,draftRevision,imageLabel ?? null,labelId),'已整图改类，请核查后保存。')
        .then(ok=>{if(ok){setDraft(null);setReviewEpoch(v=>v+1);}});
      return;
    }
    setSelectedId(labelId);
  };
  const undo = async () => {
    if (draft) { setDraft(null); setMessage('已取消未确认选区。'); return; }
    setQuality(null); setExportStale(true);
    if (await execute(() => api.undo(id), '已撤销一步。')) setReviewEpoch(n => n+1);
  };
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target;
      if (assistantHidden || bandApplying || bandDrawing || live || intent || sheet || (target instanceof HTMLElement && target.closest('dialog'))) return;
      if (target instanceof HTMLElement && target.closest('button,summary') && ['Enter', ' '].includes(event.key)) {
        if (event.repeat && target.closest('.aw-save, .aw-final')) event.preventDefault();
        return;
      }
      const editing = target instanceof HTMLElement && !!target.closest('input,textarea,select,[contenteditable="true"]');
      const action = resolveShortcut(event, labels, preferences, editing);
      if (!action || (busyRef.current && !clickingRef.current)) return;

      if ('labelId' in action) { event.preventDefault(); selectLabel(action.labelId); return; }
      if (busyRef.current) return;
      if (event.repeat && action.command !== 'pan') return;
      event.preventDefault();
      switch (action.command) {
        case 'confirm': if (selectingBand) break;
          if (tab !== 'automatic') void edit('confirm'); break;
        case 'undo': if (bandBrush) band.recommendation.undo(); else if (!selectingBand) void undo(); break;
        case 'save': postSave.current = null; void save(); break;
        case 'previous': navigate(-1); break;
        case 'next': navigate(1); break;
        case 'pan': setPanHeld(true); break;
        default: chooseTool(action.command);
      }
    };
    const onUp = (event: KeyboardEvent) => { if (chord(event) === preferences.bindings.pan) setPanHeld(false); };
    const blur = () => setPanHeld(false);
    window.addEventListener('keydown', onKey); window.addEventListener('keyup', onUp); window.addEventListener('blur', blur);
    return () => { window.removeEventListener('keydown', onKey); window.removeEventListener('keyup', onUp); window.removeEventListener('blur', blur); };
  });

  const parametersValid = Number.isInteger(parameters.n_segments) && parameters.n_segments > 0 && Number.isFinite(parameters.compactness) && parameters.compactness > 0;
  const deleteLabel = async (labelId: string) => {
    if (!await execute(() => api.deleteLabel(labelId), '标签已永久删除。', true)) throw new Error('删除未完成，请查看工作台错误详情。');
    onFolderChange?.();
    setSelectedId(previous => previous === labelId ? null : previous);
    setQuality(null); setExportStale(true);
  };
  const automatic = tab === 'automatic';
  const inReview = autoState.cube === id && autoState.status === 'ready';
  const saveImages = [{id, name:displayName(record)}];
  const awaitingReview = inReview && !eraseReady;
  const canAutoFinalize = inReview && autoState.cube === id && !awaitingReview && (autoState.pending > 0 || hasLabels) &&
    !autoState.saved && !!autoState.jobRef && autoState.revision !== undefined;
  const saveBlocked = busy || !ready || (!hasLabels && !canAutoFinalize) || pendingSelection || awaitingReview;
  const saveHint = pendingSelection ? '请先确认选区' : awaitingReview ? '正在载入整图标注' : canAutoFinalize ? '保存当前整图标注' : !hasLabels ? '请先标注区域' : '查看保存范围并确认';
  const stateText = pendingSelection ? '选区待确认' : hasLabels && !working?.dirty && hasSaved && !canAutoFinalize ? '已保存' : inReview && autoState.saved ? '已保存' :
    awaitingReview ? '载入中' : canAutoFinalize ? '待保存' :
      working?.dirty ? '草稿已修改' : badge.tone === 'present' ? '已有标注' : hasLabels && badge.label === '未标注' ? '草稿' : badge.label;
  const createLabels = async (create: (project: string) => Promise<string | undefined>) => {
    if (!working || busyRef.current) throw new Error('请等待当前操作完成');
    busyRef.current = true; setBusy(true);
    try {
      const selected = await create(working.project_id);
      const tree = await api.labels(working.project_id);
      if (!alive.current) return;
      setSchemas(tree);
      // Keep the polygon and never accept a pending SAM region on creation.
      if (selected && !imageLabel && !autoState.jobRef) setSelectedId(selected);
    } finally { busyRef.current = false; setBusy(false); }
  };
  const labelPanel = working && <LabelPanel labels={labels.filter(label=>!label.is_background)} selectedId={selectedId}
    allowManagement={!selectingBand}
    folders={!selectingBand && projectRecords ? { records: projectRecords, confirm: names => createLabels(async project => {
      const confirmed = await api.ensureLabels(project, names);
      return confirmed.length === 1 ? confirmed[0].id : undefined;
    }) } : undefined}
    disabled={busy || readOnly} allowSelection={clicking && !readOnly} onSelect={selectLabel} onCreate={(name, color_hex) => createLabels(async project_id => {
      const label = await api.addLabel({ project_id, name, color_hex });
      return !Array.isArray(label) && 'color_hex' in label ? label.id : undefined;
    })} onDelete={deleteLabel} />;
  const showReview = () => {
    setReviewOpen(!reviewOpen);
    if (!reviewOpen) void refreshReview();
  };
  const assisted = ASSISTED_METHODS.find(item => item.id === tab);
  return <section className="annotation-workbench ui-page aw-workspace" aria-label="标注工作台">
    <header className="aw-header">
      {onOverview ? <button disabled={busy || !!intent} onClick={()=>void backToOverview()}>
        <Icon name="previous"/>返回全览</button> : <div className="aw-image-icon"><Icon name="image" size={20}/></div>}
      {live && mainImage ? <>
        <strong className="aw-live-name" title={mainImage.display_name}>{mainImage.display_name}</strong>
        <span className="aw-live-status">第 {live.index + 1} / {live.order.length} 张</span>
        <button onClick={() => finishFollowing(mainImage.status === 'ready' ? mainImage.cube_id : undefined)}
          title={preparationActive ? '退出实时预览，后台继续标注' : '跳过剩余预览，进入核查'}>
          {preparationActive ? '暂停跟随' : '结束预览'}</button>
      </> : <>
      <select className="aw-file" aria-label="切换图片" value={id} title={projectName+' / '+displayName(record)}
        disabled={busy || position < 0 || !synchronized} onChange={event => {
          const index = navigationRecords.findIndex(item => item.id === event.target.value);
          if (index >= 0) navigate(index - position);
        }}>
        {imageOptions}
      </select>
      <span className={'aw-badge aw-' + badge.tone} role="status" title={badge.detail} aria-label="本图标注状态">{stateText}</span>
      <div className="aw-pager">
        <button aria-label="上一张" title="上一张" disabled={!canNavigate(-1)} onClick={()=>navigate(-1)}><Icon name="previous"/></button>
        <span>{batch ? '批内 ' : ''}{position + 1} / {navigationRecords.length}</span>
        <button aria-label="下一张" title="下一张" disabled={!canNavigate(1)} onClick={()=>navigate(1)}><Icon name="next"/></button>
      </div>
      {reviewQueue && <button disabled={busy || !!intent || !synchronized || !nextReview || reviewQueue.loading || preparationActive}
        onClick={()=>void backToOverview(nextReview)}>{reviewQueue.loading?'更新核查进度…':nextReview?
          '下一张待核查 · '+reviewIds.length:reviewIds.includes(id)?'仅本图待核查':'当前范围已核查完毕'}</button>}
      {batch && <button disabled={busy} onClick={()=>leaveWorkbench(onReturnToAssistant)}>返回助手</button>}
      <div className="aw-save">
        <button className={saveBlocked ? '' : 'annotation-primary'} title={saveHint} disabled={saveBlocked} onClick={e=>{if(e.detail<2)void save();}}><Icon name="save"/>保存标注</button>
        <Popup title="更多保存选项" icon="down" label={false}>
          <nav aria-label="切换数据集与保存">
            {pending.length > 0 && <button disabled={busy || !canNavigate(pending[0] - position)}
              onClick={() => navigate(pending[0] - position)}>下一张待标注（另有 {pending.length} 张）</button>}
            {isLastImage ? <button className="annotation-primary" disabled={busy || !ready || (!hasLabels && !canAutoFinalize) || pendingSelection || awaitingReview || !synchronized || !onReturnToAssistant}
              onClick={finishAnnotation}>保存本图并配置训练</button> :
              <button disabled={saveBlocked || !canNavigate(1)} onClick={saveAndNavigate}>保存并下一张 →</button>
            }
          </nav>
          <button onClick={() => setSheet('results')}>保存备注与导出</button>
        </Popup>
      </div>
      <Popup title="更多操作" icon="more" label={false}>
        <button disabled={busy || !ready || selectingBand} onClick={showReview}>{reviewOpen ? '返回标注画布' : '谱线复核'}</button>
        <button onClick={()=>setSheet('results')}>统计、校验与导出</button>
        <button onClick={()=>setSheet('keys')}>快捷键设置</button>
        <button disabled={busy} onClick={()=>{ setReload(n => n+1); void refreshWorkState(); }}>刷新工作态</button>
      </Popup>
      </>}
    </header>
    {intent && <SaveDialog key={id} resume={resume} id={id} note={note} intent={intent}
      impactScope={{project:working?.project_id,session:impactSession,epoch:impactEpoch,revision:draftRevision}}
      cancel={cancelSave} complete={completeSave} images={saveImages} />}
    {sheet === 'keys' && <Sheet title="快捷键设置" close={()=>setSheet(null)}>
      <p>数字键选择图片类别。点击键位后按下新组合键。</p>
      <label><input type="checkbox" checked={preferences.enabled} onChange={event => setPreferences({ ...preferences, enabled: event.target.checked })} />启用快捷键</label>
      <div className="annotation-shortcut-grid">{(Object.keys(commandNames) as Command[]).map(command => <label key={command}>{commandNames[command]}
        <input readOnly aria-label={`${commandNames[command]}快捷键`} value={preferences.bindings[command] === ' ' ? 'Space' : preferences.bindings[command]}
          onKeyDown={event => {
            event.preventDefault(); event.stopPropagation(); if (['Control', 'Meta', 'Shift', 'Alt'].includes(event.key)) return;
            const bindings = { ...preferences.bindings, [command]: chord(event) }; const problem = bindingProblem(bindings);
            if (problem) setError(problem); else { setPreferences({ ...preferences, bindings }); setError(''); }
          }} /></label>)}</div>
      <details><summary>标签数字键（0 仅背景；未绑定标签仅鼠标）</summary>{labels.map(label => <label key={label.id}>{label.code}
        <select disabled={label.shortcut_key === null} value={labelKey(label, preferences) ?? ''} onChange={event => {
          try { setPreferences(changeLabelKey(labels, preferences, label.id, event.target.value === '' ? null : Number(event.target.value))); setError(''); }
          catch (failure) { setError(describeAnnotationError(failure)); }
        }}><option value="">仅鼠标</option>{Array.from({ length: 10 }, (_, key) => key).filter(key => key !== 0 || label.is_background).map(key => <option key={key}>{key}</option>)}</select>
      </label>)}</details>
      {error && <p role="alert">{error}</p>}
      <button onClick={() => setPreferences(defaultPreferences())}>恢复默认键位</button>
    </Sheet>}
    {sheet === 'results' && <Sheet title="标注结果" close={()=>setSheet(null)}>
      <strong>{displayName(record)} · {badge.label}</strong>
      <p>{badge.detail}</p>
      {!readOnly && hasSaved && exportStale && <p>训练沿用已保存版本，当前草稿需确认保存后才会生效。</p>}
      <label>保存备注（可选）<textarea value={note} maxLength={2000} onChange={event => setNote(event.target.value)} /></label>
      <section className="annotation-card"><h3>本图统计</h3><dl className="annotation-statistics">
        {level === 'L2' ? <><dt>自动分割区域</dt><dd>{autoState.pending}</dd></> : <><dt>超像素数</dt><dd>{working?.superpixel_count ?? '—'}</dd></>}<dt>已确认</dt><dd>{stats ? `${stats.labeled_percent.toFixed(2)}%` : '—'}</dd>
        <dt>不确定</dt><dd>{stats ? `${stats.uncertain_percent.toFixed(2)}%` : '—'}</dd><dt>留白</dt><dd>{stats ? `${stats.blank_percent.toFixed(2)}%` : '—'}</dd>
        {level === 'L1' && <><dt>待确认（并集）</dt><dd>{stats?.pending_pixels.toLocaleString() ?? '—'} px</dd></>}
      </dl>{stats && <div className="annotation-progress" role="progressbar" aria-label="已标注像素占比" aria-valuenow={Number(stats.labeled_percent.toFixed(2))} aria-valuemin={0} aria-valuemax={100}><i style={{ width: `${Math.max(0, Math.min(100, stats.labeled_percent))}%` }} /></div>}
      </section>
      <CandidateQueue working={canvasWorking} labels={labels} selectedKey={selectedKey} disabled={busy || !ready} showCandidates={false}
        onSelect={key => { setSelectedKey(key); setDraft(null); }} />
      <section className="annotation-card" aria-label="保存与校验">
        <h3>导出标注数据</h3>
        <label>数据格式<select value={exportFormat} disabled={busy} onChange={e => setExportFormat(e.target.value as 'csv'|'npz'|'mat')}>
          <option value="csv">CSV</option><option value="npz">NPZ</option><option value="mat">MAT</option>
        </select></label>
        <button disabled={busy || !hasSaved} onClick={() => void exportData()}>导出上次已保存标注</button>
        <p>请先保存标注。导出当前已保存的已确认像素原值、区域归属、类别和 0 基行列坐标。数值含义未声明；权威说明为同目录 meta.json。</p>
        {!readOnly && hasSaved && exportStale && <p className="annotation-hint">将导出上次保存的快照；未保存的修改不会包含在导出中，如需包含请先保存标注。</p>}
        {dataExportPath && <label>导出文件<textarea readOnly rows={3} value={dataExportPath} onFocus={e => e.currentTarget.select()}/></label>}
        <details style={{ fontSize: 13 }}>
          <summary>保存与校验</summary>
          <p role="status">JSON 投影：{exportResult && !exportResult.ok ? '失败' : exportStale ? '过期' : '最新'}<small> · 仅表示本次工作态与已保存投影的相对新旧，不代表文件是否存在</small></p>
          {exportResult?.path && <div><label>JSON 绝对路径<textarea aria-label="JSON 绝对路径" rows={3} readOnly value={exportResult.path} onFocus={event => event.currentTarget.select()} /></label>
            <button disabled={busy} onClick={() => { void invoke('open_exports_directory', { cubeId: id }).catch(() => setError('无法打开 JSON 所在文件夹。')); }}>打开所在文件夹</button></div>}
          {exportResult && !exportResult.ok && exportResult.error && <p role="alert" className="annotation-error" style={{ color: '#a12622' }}>标注保存失败，请核查后重试。{exportResult.error}</p>}
          <button disabled={busy || !ready} onClick={() => { void refreshReview(); }}>校验当前工作态</button>
          {quality && <div className="annotation-quality"><h4>质量校验 · 当前原谱均值</h4><p>余弦阈值 {quality.threshold}（{quality.threshold_level}）· 可疑 {quality.suspicious.length} 项 · 高方差 {quality.high_variance.superpixel_ids.length} 项</p>
            <p className="annotation-hint">{quality.reference}</p><ul>{quality.suspicious.map(item => <li key={`${item.superpixel_id}:${item.label_index}`}>#{item.superpixel_id} · {labels[item.label_index]?.code} · {item.pixel_count} px · cos {formatReviewCos(item.cos)}</li>)}</ul>
            <p>高方差超像素：{quality.high_variance.superpixel_ids.join('、') || '无'}；τ={formatReviewNumber(quality.high_variance.tau)}</p>
            {Object.entries(quality.not_applicable).map(([name, reason]) => <p key={name}>{name}：{reason}</p>)}
          </div>}
        </details>
      </section>
      {error && <p role="alert">{error}</p>}
    </Sheet>}
    <div className="aw-layout">
      {live && mainImage && <section className="aw-stage aw-live-stage" aria-label="实时标注预览">
        <LiveImage key={live.jobRef + mainImage.cube_id}
          datasets={datasets} item={mainImage} search={live.detail?.search_png} onStage={setLiveStage}
          onAdvance={() => {
            if (!playback || !preparationJob) return;
            if (live.index + 1 < live.order.length) {
              setPlayback({...playback, index: live.index + 1});
            } else {
              finishFollowing(mainImage.status === 'ready' ? mainImage.cube_id : latestResult(preparationJob,live.order)?.cube_id);
            }
          }}/>
      </section>}
      <section className="aw-stage" aria-label="标注画布与工具" hidden={!!live}>
        <div className="aw-tools" role="group" aria-label="画布工具">
          {!inReview && !automatic && <button disabled={busy || !ready} onClick={()=>activate('automatic')}>
            <Icon name="auto"/>自动标注
          </button>}
          <button aria-pressed={selectingBand} disabled={busy || !ready || selectingBand}
            onClick={() => activate('band')}>波段选区</button>
          <CanvasTools mode={tab} tool={tool} activate={activate} bindings={preferences.bindings}
            showRegions={inReview} disabled={busy} editing={!reviewOpen && inspection === 'edit'}/>
          {tool==='erase' && inspection==='edit' && !reviewOpen && <label className="aw-eraser-size">
            橡皮直径
            <input type="range" min={0} max={40} step={1} value={eraseRadius} disabled={busy}
              aria-valuetext={2*eraseRadius+1+' 像素'} onChange={e=>setEraseRadius(Number(e.target.value))}/>
            <output>{2*eraseRadius+1} px</output>
          </label>}
          <button title="撤销一步" aria-label="撤销一步" className="aw-undo" disabled={busy || !ready || selectingBand} onClick={()=>void undo()}><Icon name="undo"/></button>
          <Popup title="显示与取谱" icon="adjust" label={false} className="aw-display" active={inspection!=='edit'}>
            <DisplayToolbar bands={bandCount} wavelengths={record.dataset.wavelengths} unit={unit} disabled={(tab === 'sam' || automatic) && busy}
              band={activeBand} onBand={value => setDisplay(previous => ({ ...previous, band: value }))}
              selectingBand={selectingBand} mode={activeMode} onMode={changeMode}
              rgb={displayRgb ?? display.auto ?? base?.bands} onRgb={manual => setDisplay(previous => ({ ...previous, manual }))}
              stretch={displayStretch} onStretch={setDisplayStretch} lut={displayLut} onLut={next => setDisplayLut(previous => changeLut(previous, next))}
              inspection={inspection} onInspection={setInspection} />
            {base?.bands && <p>伪彩 {base.bands.map((index, i) => `${'RGB'[i]}#${index}${unit && base.wavelengths?.[i] !== undefined ? ` · ${base.wavelengths[i]} ${unit}` : ''}`).join(' / ')}
              {previewMode === 'auto' && base.fallback && '（按波段序号选取）'}
            </p>}
          </Popup>
        </div>
        <div className="aw-notices">
          {error && <pre className="annotation-error" role="alert">{error}</pre>}
          {batch && level === 'L1' && tab !== 'sam' && !busy && !batchReady && <p className="annotation-warning" role="alert">当前批次分割已失效或参数已变化，点选暂不可用。请返回助手重新核验，或按单图流程核查后重试。</p>}
          {!busy && !synchronized && <p className="annotation-warning">工作态尚未成功读回，请先刷新；编辑暂不可用。</p>}
          {displayError && <p role="alert">{displayError} {activeMode !== 'single' &&
            <button onClick={() => changeMode('single')}>查看单波段</button>}</p>}
          {batch && <small>本次范围 · 就绪 {batch.readyCubeIds.length} / {batch.memberCount}</small>}
          {message && <span role="status">{message}</span>}
          {draft && <span>选区类别 · {labels.find(l=>l.id===selectedId)?.name ?? '未选择'}</span>}
          {inspection !== 'edit' && <span>仅查看光谱，不生成项目表</span>}
          {inspection !== 'edit' && <button onClick={()=>setInspection('edit')}>退出只读取谱</button>}
          {pendingClicks.length > 0 && <p role="status">正在同步 {pendingClicks.length} 次点击，可继续点选或切换标签。斜纹是待同步预览，统计以后台读回为准；同步完成后再保存、撤销、切图或退出。</p>}
          {spectrumBusy && <p role="status">正在读取光谱…</p>}{spectrumError && <p role="alert">{spectrumError}</p>}
        </div>
        {reviewOpen && <button className="aw-back" onClick={showReview}>返回标注画布</button>}
        {reviewOpen ? <div className="aw-spectrum">
          <SpectrumReview quality={quality} labels={labels} bands={record.dataset.shape[2]} wavelengths={record.dataset.wavelengths}
            disabled={busy || !ready} onRefresh={() => { void refreshReview(); }} onBlockErase={blockId => { void reviewBlockErase(blockId); }} />
        </div> :
          <AnnotationCanvas shape={record.dataset.shape} base={base} segmentation={level === 'L1' && tab !== 'sam' ? segmentation : null} segments={level === 'L1' ? segments : null} labels={labels} working={canvasWorking} selectedKey={selectedKey}
            candidateOverlay={selectingBand && base?.band === activeBand && !base.bands ? band.preview?.overlay : (automatic || tab === 'manual') && inReview ? autoPreview : null}
            onBaseRendered={setRenderedBase} onBandRendered={selectingBand ? setRenderedBand : undefined}
            manualStretch={displayStretch === 'manual'} lut={displayLut}
            inspection={inspection} onSpectrum={region => { void readSpectrum(region); }}
            bandBrush={bandBrush} onBandDrawing={setBandDrawing} candidatePick={selectingBand && !bandBrush}
            onCandidatePick={selectingBand ? band.pick : undefined}
            onRegionClick={automatic && inReview ? editRegion : undefined}
            tool={tool} prompt={prompt} disabled={busy || !canvasReady || (automatic && (!inReview || !eraseReady)) || (erasing && inReview && !eraseReady) || (tab === 'sam' && tool === 'diffuse' && (!samView || samLoading))} panHeld={panHeld} draft={draft} brushPrompt={tab === 'prompt'} samMode={tab === 'sam'}
            blockClicksEnabled={baseReady && !selectingBand && superpixelsReady && (!busy || clicking)} pendingClicks={pendingClicks}
            onSeed={(seed, negative, additive) => { if (tab === 'sam') void segmentObject(seed, negative, additive); else if (level === 'L1') void diffuse(seed); }} onGeometry={value => { setDraft(value); setSelectedKey(null); setMessage('选区已绘制；选择标签后确认，或标记为不确定。'); }}
            eraseRadius={eraseRadius} onErase={async runs => {
              if (draftRevision === null) { setError('请等待草稿载入后再擦除。'); return false; }
              return edit('erase', {erase_runs:runs, revision:draftRevision});
            }}
            onBlockClick={(blockId, uncertain) => editBlock(blockId, uncertain ? 'uncertain' : 'confirm')}
            onBlockErase={blockId => editBlock(blockId, 'erase')} />
        }
        {spectrum && inspection !== 'edit' && <div className="aw-readout">
          <button onClick={()=>setSpectrum(null)}>关闭谱线</button>
          {spectrum && <SpectrumReadout spectrum={spectrum} wavelengths={record.dataset.wavelengths} unit={unit} />}
        </div>}
      </section>
      <aside className="aw-inspector" aria-label="标注操作">
        <header>
          <h2><Icon name={automatic ? 'auto' : tab==='sam' ? 'pick' : 'brush'} size={20}/>
            {automatic ? '自动标注' : assisted?.name ?? modeToolName(tab,tool)}</h2>
        </header>
        {live && stage?.labels && stage.labels.reference===mainImage?.auto_job_ref &&
          <LiveLegend labels={stage.labels}/>}
        <div className="aw-scroll" hidden={!!live}>
          {readOnly ? <p role="status" className="annotation-warning">{working?.image_class?.reason}</p> :
            working && <label className="ap-field">图片类别
              <select value={selectedId ?? ''} disabled={busy || !!intent || !ready} onChange={e=>selectLabel(e.target.value)}>
                <option value="" disabled>请选择整图类别</option>
                {labels.filter(l=>!l.is_background).map(l=><option key={l.id} value={l.id}>{l.name}</option>)}
              </select>
            </label>}
          {working?.image_class?.conflict && !readOnly && <div role="alert">
              样品标签与图片类别不一致，请确认整图类别后保存。
              {imageLabel && <button disabled={!ready || busy || !!intent} onClick={()=>selectLabel(imageLabel)}>确认使用当前类别</button>}
            </div>}
          {automatic && metadataCube !== id && workingBusy && <p role="status">正在读取图片和项目标签…</p>}
          {automatic && inReview && !readOnly && <p className="annotation-hint">
            左键点击漏标物体，右键删除整块标注。拖动平移，滚轮缩放。修改后可撤销或直接保存。
          </p>}
          {!readOnly && showReviewLayer && metadataCube === id && <AutomaticPanel key={id} id={id}
            onState={setAutoState} refreshVersion={`${reviewEpoch}:${draftRevision}:${preparationJob?.job_ref ?? ''}:${preparedCurrent?.status ?? ''}:${preparedCurrent?.auto_job_ref ?? ''}`}
            disabled={workingBusy || !ready || pendingSelection || !!intent} onPreview={setAutoPreview} onBusy={setAutoBusy}
            onApplied={async () => {
              const next = await readWorking(api, id);
              const revision = next.draft_revision ?? (await drafts.get(id)).revision;
              if (!alive.current) return;
              setDraftRevision(revision); applyWorking(next); setQuality(null); setExportStale(true);
            }} />}
          {automatic && autoState.saved && <p className="annotation-hint">可用上方箭头查看其他图片。</p>}
          {selectingBand && level==='L2' && band.info && band.recommendation.target>=4 &&
            <button type="button" disabled={busy} onClick={()=>{
              setTargetBrush({cube_id:id, configuration:band.info!.configuration,
                runs:band.recommendation.runs.filter(r=>r[2]>0)});
              closeBand();setTab('automatic');setTool('diffuse');
              setInspection('edit');setReviewOpen(false);
            }}>用目标笔画提纯本图 · {band.recommendation.target} 像素</button>}
          {selectingBand && <BandSelection selection={band} wavelengths={record.dataset.wavelengths}
            disabled={busy} reviewed={bandFrameReady} canApply={canApplyBand} apply={() => void applyBand()} cancel={closeBand}>
            {labelPanel}
          </BandSelection>}
          {!automatic && !selectingBand && <>
            {tab === 'sam' && <div role="status"><p>点击物体，再点击标签确认。Shift 加左键补点，右键排除。</p>
              <label>提示方式<select value={prompt === 'box' ? 'box' : 'point'} onChange={e => { setPrompt(e.target.value as PromptMode); setTool('diffuse'); }}><option value="point">点选物体</option><option value="box">框选物体</option></select></label>
              {samLoading && <p>正在加载 SAM 2.1 Tiny 并编码当前伪彩图；首次加载耗时较长…</p>}
              {samView && <p>SAM 已就绪 · {samView.device} · 特征随当前伪彩缓存</p>}
              {samError && <p role="alert">{samError}。可直接手绘，或选择超像素。</p>}
              <SamEdgeTrim value={edgeTrimValue} candidate={samSelected} disabled={busy || !ready}
                onChange={next => { void changeEdgeTrim(next); }} />
            </div>}
            {tab==='manual' && <p className="aw-intro">{erasing ? '按住左键沿轮廓擦除，松开完成一笔。撤销可恢复上一笔。' : (tool==='polygon' ? '逐点单击勾出轮廓，点回起点闭合。' : '拖动描绘闭合轮廓，单击选一个像素。')+'选择标签后确认选区。'}</p>}
            {erasing && inReview && <p className="annotation-hint">擦除只修改草稿，保存后生效。</p>}
            {level === 'L1' && tab !== 'sam' && <><p className="annotation-hint">{tab === 'superpixels' ? '先生成超像素；参数变化后重新生成，已有像素标注保留。' : tab === 'diffuse' ? '单击种子区域，按当前阈值扩散；候选由人工确认标签。' : '选择单击、半开框选或涂鸦提示，生成一个候选。'}</p>
              <details open={!segments || dirty}><summary>超像素与扩散设置</summary>
                <div className="annotation-parameters">
                  <label>SLIC n<input type="number" min={1} step={1} disabled={busy} value={parameters.n_segments} onChange={event => setParameters({ ...parameters, n_segments: Number(event.target.value) })} /></label>
                  <label>compactness<input type="number" min={0} step="any" disabled={busy} value={parameters.compactness} onChange={event => setParameters({ ...parameters, compactness: Number(event.target.value) })} /></label>
                  <label>PCA 分量<select disabled={busy} value={parameters.pca_components} onChange={event => setParameters({ ...parameters, pca_components: Number(event.target.value) })}><option>3</option><option>5</option></select></label>
                  <label><input type="checkbox" disabled={busy} checked={force} onChange={event => setForce(event.target.checked)} />强制重算</label>
                  <button className="annotation-primary" disabled={busy || preparationActive || !working || !parametersValid} onClick={() => { void generate(); }}>生成本图超像素</button>
                </div>
                <div className="annotation-parameters">
                  <label>扩散阈值（默认 0.92）<input type="number" min={-1} max={1} step="any" value={threshold} disabled={busy} onFocus={() => { thresholdOnFocus.current = threshold; }} onChange={event => setThreshold(Number(event.target.value))} onBlur={() => { if (lastSeed && validThresholds && thresholdOnFocus.current !== threshold) void diffuse(lastSeed); }} /></label>
                  <label>入队下限（默认 0.60）<input type="number" min={-1} max={1} step="any" value={queueMinimum} disabled={busy} onFocus={() => { minimumOnFocus.current = queueMinimum; }} onChange={event => setQueueMinimum(Number(event.target.value))} onBlur={() => { if (lastSeed && validThresholds && minimumOnFocus.current !== queueMinimum) void diffuse(lastSeed); }} /></label>
                  <label>提示方式<select disabled={busy} value={prompt} onChange={event => {
                    if (draft) { setError('请先确认或清除未确认选区，再切换提示方式。'); return; }
                    activate('prompt'); setPrompt(event.target.value as PromptMode); setTool('diffuse');
                  }}><option value="point">单击</option><option value="box">框选</option><option value="doodle">涂鸦</option></select></label>
                </div>
                <p className="annotation-hint">已有种子时，阈值输入完成、移出输入框即重新扩散预览；也可点击“扩散到相似区域”。</p>
                {lastGestureRef && <p className="annotation-hint">最近的画布提示已自动带入对话，可直接说“用刚才的提示”。</p>}
                {!validThresholds && <p className="annotation-warning">两项余弦阈值都须为 [-1,1] 内的有限数。</p>}
                {lastDiffusion && <p className={lastDiffusion.enqueued ? 'annotation-hint' : 'annotation-warning'}>本次候选最小种子相似度 {lastDiffusion.min.toFixed(4)} · {lastDiffusion.enqueued ? '已入队' : `被护栏拦下，未入队 ${lastDiffusion.blocked} 项`}。</p>}
              </details>
            </>}
            {level === 'L1' && tab !== 'sam' && dirty && <p className="annotation-warning">参数已改，先重新生成超像素；已有标注按像素保留。</p>}
            {tool!=='erase' && labelPanel}
            <div className="annotation-actions">
              {(geometry || samSelected) && <button className="annotation-primary" disabled={busy || !ready || (!geometry && !samSelected) || !selectedId || (!!samSelected && !samSelected.pixel_count)} onClick={() => { void edit('confirm'); }}>确认选区</button>}
              {samSelected && <button disabled={busy} onClick={() => { void execute(() => api.samReject(id, samSelected.candidate_ref), '已取消该候选，草稿未修改。'); }}>取消此候选</button>}
              {lastSeed && level === 'L1' && tab !== 'sam' && <button disabled={busy || !superpixelsReady || !lastSeed || !validThresholds} onClick={() => { if (lastSeed) void diffuse(lastSeed); }}>扩散到相似区域（按当前阈值）</button>}
              {draft && <button disabled={busy} onClick={() => setDraft(null)}>清除未确认选区</button>}
              {geometry && <button disabled={busy || !ready || !geometry} onClick={() => { void edit('uncertain'); }}>标记“不确定”</button>}
            </div>
            {!!canvasWorking?.queue.length &&
              <CandidateQueue working={canvasWorking} labels={labels} selectedKey={selectedKey} disabled={busy || !ready} showCandidates={level === 'L1'}
                onSelect={key => { setSelectedKey(key); setDraft(null); }} />
            }
          </>}
        </div>
        {!intent && !live && !readOnly && (hasLabels || canAutoFinalize) && (!inReview || !autoState.saved) && !selectingBand && <div className="aw-final">
            <button className="annotation-primary" disabled={saveBlocked || (!isLastImage && !canNavigate(1))}
              onClick={e=>{if(e.detail<2) isLastImage ? void save() : saveAndNavigate();}}>{isLastImage ? '保存本图' : '保存并下一张'}</button>
          </div>}
        <div className="aw-prepare-slot" hidden={!automatic && (!assisted || tab==='sam') && !preparationActive}>
          {!readOnly && metadataCube === id && <BatchPreparation id={id} imageLabel={selectedId} records={reviewRecords}
            targetBrush={targetBrush?.cube_id===id?targetBrush:undefined}
            drawTarget={()=>activate('band')}
            onReferencesChanged={()=>{onFolderChange?.();setReviewEpoch(n=>n+1);}}
            onStarting={setStarting} version={`${reviewEpoch}:${draftRevision}:${autoState.saved}`}
            onFolderLabels={async ()=>{
              if (!working) return;
              onFolderChange?.();
              const tree=await api.labels(working.project_id);
              if (alive.current) { setSchemas(tree); setReviewEpoch(n=>n+1); }
            }} projectId={working?.project_id} level={level} compact={inReview || !automatic || autoState.cube!==id || autoState.status==='loading'}
            autoBands={previewMode === 'auto'} view={samConfig}
            labels={labels} disabled={busy || !ready || !!reviewQueue?.loading} blocked={pendingSelection}
            following={!!live}
            previewCube={stage?.phase === 'search' ? mainImage?.cube_id : undefined}
            onFollow={followable && !live ? () => setPlayback(followable) : undefined}
            onJob={(job, started) => {
              // Only leave the editor for an explicitly followed batch. A stopped
              // job or an old receipt discovered on mount must never switch images.
              if (started) {
                setLiveStage(undefined);
                setPlayback(livePreparation(job));
              } else if (playback && !playbackFrame(job, playback)) finishFollowing();
              reviewQueue?.receive?.(job);
              setPreparationJob(job);
              const row = job.items.find(item => item.cube_id === id);
              const key = `${job.job_ref}:${row?.status}:${row?.auto_job_ref ?? ''}`;
              if (row?.status === 'ready' && lastPrepared.current !== key && !busyRef.current && !pendingSelection) {
                lastPrepared.current = key;
                if (job.method === 'superpixels') void refreshWorkState();
              }
            }}
            onNavigate={(cube, method) => {
              if (busyRef.current || pendingSelection) return;
              const target = reviewRecords.find(item => item.id === cube);
              if (!target) return;
              if (cube !== id) onNavigate(target, method === 'sam' ? 'automatic' : 'superpixels');
              else activate(method === 'sam' ? 'automatic' : 'superpixels');
            }} />}
        </div>
        {live?.detail?.search_png && stage?.phase==='search' && <p className="aw-search-key">
          <i/>本批搜索点 <i/>初步轮廓
        </p>}
        {automatic && !inReview && !preparationActive && !live && <details className="aw-initial-labels"><summary>管理项目标签</summary>{labelPanel}</details>}
      </aside>
    </div>
  </section>;
}
