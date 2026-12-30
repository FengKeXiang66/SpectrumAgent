import {CiteResult} from './ObjectPanel';
import { manualRequest } from './chat-annotation';
import {analysisGuide,analysisCommand,reportPreview,previewDecision,adoptRequest} from './analysis-guide';
import { draftFacts } from './draft-receipt';
import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react';
import SamplingCard,{type SamplingState} from './SamplingCard';
import ActiveActionDock, {deriveActiveDock,draftAccess,samplingDock} from './ActiveActionDock';
import {canPrepareCsv,objectFor,showInteraction} from './workflow-actions';
import SplitDetailPanel, {type SplitDetail} from './SplitDetailPanel';
import RichMessage from './RichMessage';
import { extractDisplayAttachments, isDropInside, mergeAttachments, type Attachment } from './chat-drop';
import {ChangeTable,PredictionChoices} from './PredictionPicker';
import {asksForNext,flowHint,stepCommand,trainingConsent} from './conversation-path';
import './conversation-path.css';
import {currentPredictionOptions,predictionDecision} from './prediction-guide';
import InferenceDraftCard, { inferenceDraft, type InferenceDraft } from './InferenceDraftCard';
import { open } from '@tauri-apps/plugin-dialog';
import { scalarText, friendlyError, type ChatEntry, type PendingCheck, type Scalars } from './sse.ts';
import { readableText, entryBusiness, batchExplanation } from './presentation.ts';
import type { SendAction } from './ui-actions';
import type { AssistantSession } from './useSession';
import './assistant.css';
import PlanCard from './PlanCard.ts';
import BatchPrepareCard from './BatchPrepareCard.tsx';
import AsyncPrepareCard from './AsyncPrepareCard.tsx';
import { annotationChoices, choiceScope, taskPositions, replyPosition } from './annotation-timeline.ts';
import { SpeakerName, useSpeakers, WorkTrace } from './MessageHeader';
import { workByReply } from './workTrace';
import RequestStatus from './RequestStatus';
import MessageInput from './MessageInput';
import ResultCard from './ResultCard';
import ExperimentTaskCard from './ExperimentTaskCard';
import type { ViewerTarget, WavelengthDetails } from './WorkViewer';
import ExperimentResults from './ExperimentResults';
import InferenceTaskCard from './InferenceTaskCard';
import type { OpenInferenceView } from './InferenceResultsView';
import StudyCard from './StudyCard';
import InferenceAdjustmentForm from './InferenceAdjustmentForm';
import DataIntakeCard from './DataIntakeCard';
import AnnotationReviewCard from './AnnotationReviewCard';
import AutomaticTaskCard from './AutomaticTaskCard';
import SamplingGoals from './SamplingGoals';
import GroupSplitGuide,{type GroupPreviewCommand} from './GroupSplitGuide';
import {readGroupGuide} from './group-preview';
import SpatialSplitCard from './SpatialSplitCard';
import {DraftChanges} from './DraftReview';
import StudyPreview from './StudyPreview';
import BandValidationCard from './BandValidationCard';
import BandTrialCard, { BandEligibilityChoices } from './BandTrialCard';
import ForegroundLayers from './ForegroundLayers';
import SamTrialCard from './SamTrialCard';
import SpectrumCurves from './SpectrumCurves';
import ImageSplitCard from './ImageSplitCard';
import DataProfileCard from './DataProfileCard';
import TrainingSelection, {ImageRoles, type RoleChanges, type RoleItem} from './TrainingSelection';
import CsvImportCard from './CsvImportCard';
import { labelCommandText } from './label-names.ts';
import { formInputLabel } from './preprocessing-form';
import { regressionInputLabel } from './regression-plan-form';
import { currentProjectName } from './SessionScope';
import ProjectWelcome,{type ReviewKind} from './ProjectWelcome';
import SidebarIcon from './SidebarIcon';
import { annotationPreview, guideCards, isManualIntakeReply, unsavedWorkspacePrompt, type GuideTaskUpdate } from './workflow-guide';
import PreprocessingEditorCard from './PreprocessingEditorCard';

function entryText(entry: ChatEntry): string {
  switch (entry.event) {
    case 'user': return entry.data.content.startsWith('提交实物评价定义 ') ? '声明实物评价并生成报告' : entry.data.content.startsWith('应用推理参数 ') ? '应用推理参数微调' : regressionInputLabel(formInputLabel(labelCommandText(entry.data.content.replace(/^切换到普通对话：/,'').replace(/^草稿 [a-zA-Z0-9_.:-]+ 修订 [1-9]\d*[：:]\s*/,'').replace(/^(确认.+|取消当前(?:自动标注)?方案) #[0-9a-f]{32}$/,'$1'))));
    case 'step': return `${entry.data.seq}. ${entry.data.tool} · ${entry.data.status} · ${scalarText(entry.data.result_summary)}`;
    case 'clarify': return entry.data.question;
    case 'human_check': return `${entry.data.reason} · ${entry.data.tool} · ${scalarText(entry.data.summary)}`;
    case 'plan': return `${entry.data.reason} · ${entry.data.steps.length} 步`;
    case 'done': {
      // Show the compact summary for earlier intake replies without rewriting history.
      const old = /^按本批图片关联统计，区域标注另计。\\n未关联图片标签（(\d+) 张）/.exec(entry.data.content);
      if (old && !entry.data.content.slice(old[0].length).includes('\\n')) return '本批 '+old[1]+' 张未关联图片标签。';
      return entry.data.content.startsWith('按本批图片关联统计，区域标注另计。')
        ? entry.data.content.replaceAll('\\n','\n') : entry.data.content;
    }
    case 'error': return friendlyError(entry.data.code, entry.data.detail);
    case 'workspace': return '';
    case 'progress': return '';
  }
}

// The phase label is derived from the event type, never from invented state.
function agentName(event: ChatEntry['event'], business = '已回复'): string {
  switch (event) {
    case 'plan': return '执行计划';
    case 'clarify': return '需要补充信息';
    case 'human_check': return '人工确认';
    case 'done': return business === '已回复' ? '' : business;
    default: return '';
  }
}

function Chips({items,remove}:{items:Attachment[];remove?:(item:Attachment)=>void}){
  return <div className="attachment-chips">{items.map((item,i)=>
    <span key={i} title={item.path}><b>{item.kind==='dir'?'目录':item.kind.toUpperCase()}</b>
      <span>{item.name}</span>{remove&&<button type="button" aria-label={'移除 '+item.name} onClick={()=>remove(item)}>×</button>}
    </span>)}</div>;
}

function UserText({value}:{value:string}){
  const {text,attachments}=extractDisplayAttachments(value);
  return <>{attachments.length>0&&<Chips items={attachments}/>}{text}</>;
}

function DraftOptions({folded,children,selected}:{folded:boolean;children:React.ReactNode;selected?:boolean}){
  return folded?<details className="draft-details"><summary>{selected?'核对完整方案与训练设置':'查看方案与更多操作'}</summary>{children}</details>:<>{children}</>;
}

export function DraftCard({card,details,active,canAct,canConfirm,note,send,onViewer,onEdit,onPreprocess,onSelectTraining,roles,onRoles,groupCommand,hasReport,fromComparison}:{
  fromComparison?:boolean;
  hasReport?:boolean;
  groupCommand?:GroupPreviewCommand;
  roles:RoleChanges;onRoles:(changes:RoleChanges)=>void;
  canConfirm:boolean;note?:string;
  card:Scalars;details:string;active:boolean;canAct:boolean;send:SendAction;
  onViewer:(target:ViewerTarget)=>void;onEdit:()=>void;onPreprocess:()=>void;onSelectTraining:()=>void;
}) {
  let spectrum:WavelengthDetails|null = null;
  if(typeof card.wavelength_details==='string'){
    try {spectrum=JSON.parse(card.wavelength_details) as WavelengthDetails;} catch { /* Older cards still show full configuration. */ }
  }
  const split=card.draft_split_detail as unknown as SplitDetail|undefined;
  const revision = card.draft_revision;
  const pendingRoles = active && Object.keys(roles).length>0;
  const useDraft = canAct && !pendingRoles;
  const folds = card.study_folds;
  const changes = typeof card.draft_changes==='string' ? card.draft_changes.split('\n').filter(Boolean) : [];
  const warnings = typeof card.draft_warnings==='string' ? card.draft_warnings.split('\n').filter(Boolean) : [];
  const independenceDetail = typeof card.draft_independence_detail==='string' ? card.draft_independence_detail : '';
  const summaryLines = typeof card.draft_summary === 'string' ? card.draft_summary.split('\n') : [];
  const isImageLine = (line:string) => /^第 \d+ 张 · /.test(line);
  const pictures = typeof card.draft_images === 'string' ? card.draft_images : summaryLines.filter(isImageLine).join('\n');
  const summary = summaryLines.filter(line => !isImageLine(line)).join('\n');
  const plan=typeof card.draft_plan==='string'?card.draft_plan:undefined;
  const todo=typeof card.draft_todo==='string'?card.draft_todo:note;
  const guide=active&&!card.draft_awaiting_edit&&card.needs_test===true&&card.csv_selection===true&&
    typeof revision==='number'&&!card.draft_ready&&!card.study_preview_retained?readGroupGuide(card.csv_group_guide):undefined;
  const analyzed=hasReport||typeof card.analysis_profile_id==='string';
  const selected=active&&!!fromComparison&&card.draft_ready===true&&canConfirm&&!hasReport&&!card.draft_unapplied;
  const compact=active&&(hasReport||selected)&&card.draft_ready===true;
  const tableStep=active&&!guide&&!analyzed&&!selected&&card.csv_selection===true&&!card.draft_awaiting_edit&&(
    card.needs_test===true
      ?card.csv_grouped===true?'先展开分组清单，确认同一实物的图片在同一侧。可以直接告诉我哪些组用于测试。'
        :'当前表缺少可用分组。优先准备独立测试表，避免同一实物的光谱拆到两侧。'
      :card.draft_ready===true?card.has_preprocessing===true
        ?'先看预处理前后的训练集分布。核对模型和划分后，再开始训练。'
        :'可先用原始光谱建立基线，或在训练集内试算 SNV，再确认模型。'
      :null);
  const notices=<>
    {warnings.length>0&&<div className="draft-warnings" role="note">{warnings.map((item,index)=>
      <p key={index} className="draft-warning">⚠ {item}</p>)}</div>}
    {[card.draft_advice,card.draft_notes].filter((note): note is string=>typeof note==='string'&&!!note&&!details.includes(note)).map((note,index)=>
      <p key={index} className="draft-advice">{note}</p>)}
    {pendingRoles&&<p className="draft-warning" role="status">图片用途尚未应用。请先应用或重置选择，再体检、寻优或确认训练。</p>}
  </>;
  return <section className="draft-review" aria-label="训练方案">
    {!guide&&!compact&&<strong>{card.task_type==='regression'?'连续目标回归 · R² / RMSE / MAE / RPD / Bias':'分类'}
      {active&&canConfirm?' · 预检通过，尚未提交':''}</strong>}
    {typeof card.draft_unapplied==='string'&&card.draft_unapplied&&<section className="draft-unapplied">
      <strong>{card.draft_changed===false ? '本轮请求未生效（原方案保持不变）' : '本轮部分请求未生效'}</strong>
      <ul>{card.draft_unapplied.split('\n').filter(Boolean).map((item,index)=><li key={index}>{item}</li>)}</ul>
    </section>}
    {guide&&typeof revision==='number'?<>
      {guide.exploratory&&<p className="draft-advice">光谱物理量或数值阶段未声明，本次结果仅用于探索。</p>}
      <GroupSplitGuide key={guide.table_id+':'+revision} guide={guide} revision={revision}
        disabled={!useDraft} send={send} command={groupCommand}/>
    </>:!compact&&<p className="draft-todo">{active
      ? canConfirm||card.draft_ready===true?note??todo:todo
      : '历史训练方案，仅供查看。请以当前方案的审阅结果为准。'}</p>}
    {tableStep&&<p className="draft-advice">{tableStep}</p>}
    {active&&typeof card.analysis_warning==='string'&&<p role="status" className="draft-warning">{card.analysis_warning}</p>}
    {active&&analyzed&&!hasReport&&<p className="draft-advice">展开训练方案，点击“分析训练集”获取最新建议。</p>}
    {guide&&notices}
    {selected&&<>
      <strong>已采用推荐参数，正式训练前请核对。</strong>
      <p>{summaryLines.filter(line=>/^(训练表：|测试：|测试用途：|不设测试集|PLS-DA：|PLSR：|随机森林：|收缩 LDA|RFR：|预处理：)/.test(line))
        .map(line=>line.replace(/ · [a-f0-9]{8}$/i,'').replace('不附加步骤','原谱')
          .replace('测试用途：开发复现核验','测试用途：复核已有数据，不能代表新样本的表现')).join('\n')}</p>
      {warnings.map(item=><p key={item} className="draft-warning">{item}</p>)}
      {independenceDetail&&<p>请核对同一实物的光谱是否都在同一侧。</p>}
      <p>确认后用训练集拟合模型，再用测试集评价。</p>
      {typeof revision==='number'&&typeof card.draft_review_token==='string'&&<div className="work-actions">
        <button type="button" className="draft-primary" disabled={!useDraft} onClick={()=>send({
          kind:'experiment_confirm',revision,review_token:String(card.draft_review_token)})}>确认开始训练</button>
      </div>}
    </>}
    <DraftOptions selected={selected} folded={!!guide||analyzed||selected}>
      <DraftChanges changes={changes.map((change,index)=><li key={index}>{change}</li>)}/>
      {summary&&<p className="draft-summary">{summary}</p>}
      {active&&typeof revision==='number'&&typeof card.csv_table_id==='string'&&typeof card.csv_test_table_id==='string'&&
        <ChangeTable key={revision} disabled={!canAct} training exclude={[card.csv_table_id,card.csv_test_table_id]}
          onSelect={test_table_id=>send({kind:'csv_start_training',revision,table_id:String(card.csv_table_id),test_table_id})}/>}
      {!guide&&notices}
      <div className="work-actions">
        {active&&typeof revision==='number'&&typeof card.wavelength_label==='string'&&<button className="draft-primary" disabled={!useDraft}
          onClick={()=>send({kind:'wavelength_adopt',revision})}>
          <strong>采用建议并更新方案</strong><small>{card.wavelength_label}</small></button>}
        {spectrum&&<button onClick={()=>onViewer({kind:'wavelength',details:spectrum})}>查看波长详情</button>}
        {active&&!guide&&typeof card.input_kind==='string'&&<button disabled={!useDraft}
          onClick={()=>send({kind:'data_profile_run',source_kind:'active_draft'})}>
          {card.csv_selection===true&&card.needs_test===false?'分析训练集':card.has_preprocessing===true?'对比预处理前后分布':'查看训练集分布'}</button>}
        {active&&typeof revision==='number'&&typeof folds==='number'&&typeof card.study_label==='string'&&<button className="draft-primary" disabled={!useDraft}
          onClick={()=>send({kind:'study_auto_start',revision,folds})}>
          <strong>训练集内自动寻优</strong><small>{card.study_label}</small></button>}
      </div>
      {active&&<div className="work-actions">
        <button disabled={!useDraft} onClick={onPreprocess}>编辑预处理参数</button>
        <button disabled={!useDraft} onClick={onEdit}>在对话中改参</button>
        {(card.draft_workspace===true||!!card.draft_workspace_notes)&&<button type="button" disabled={!canAct}
          onClick={onSelectTraining}>另选图片建新方案</button>}
        <button type="button" disabled={!canAct} onClick={()=>send({kind:'experiment_cancel',revision:Number(revision)})}>关闭训练方案</button>
        {!selected&&canConfirm&&card.draft_ready===true&&typeof revision==='number'&&typeof card.draft_review_token==='string'&&<button className="draft-primary" disabled={!useDraft} onClick={()=>send({kind:'experiment_confirm',revision,review_token:String(card.draft_review_token)})}>
          开始训练</button>}
      </div>}
      {active&&typeof revision==='number'&&Array.isArray(card.draft_image_roles)&&
        <ImageRoles items={card.draft_image_roles as RoleItem[]} revision={revision} send={send} disabled={!canAct} changes={roles} onChange={onRoles}/>}
      {split ? <SplitDetailPanel detail={split}/> : pictures&&<details className="draft-details"><summary>{card.csv_selection?'分组清单与编号':'图片清单与编号'}</summary>
        {typeof card.draft_workspace_notes==='string'&&card.draft_workspace_notes&&<p>{card.draft_workspace_notes}</p>}
        <pre>{pictures}</pre>
      </details>}
      {independenceDetail&&<details className="draft-details"><summary>查看划分与独立性详情</summary>
        <pre>{independenceDetail}</pre>
      </details>}
      {plan&&!details.includes(plan)&&<details className="draft-details"><summary>完整配置 · 修订 {String(revision)}</summary>
        <pre>{plan}</pre>
      </details>}
      {details&&<RichMessage text={details}/>}
    </DraftOptions>
  </section>;
}

const pairingSections = {pairs:'配对明细', unused:'未配对原图', issues:'配对异常'} as const;

const ChatCanvas=lazy(()=>import('./AutoChatResults'));
type AssistantBarProps={onReview(kind:ReviewKind):void;session:AssistantSession;onData():void;onTables():void;onResult(result:import('../project-results/api').ResultRef|null):void;onHistory:()=>void;onViewer:(target:ViewerTarget)=>void;
  composerRef?: RefObject<HTMLTextAreaElement | null>;onTaskStatus?: GuideTaskUpdate;
  sampling?:SamplingState;active?:boolean;onOpenExtraction?:()=>void};
export default function AssistantBar({session,onReview,onData,onTables,onResult,onHistory,onViewer,composerRef,onTaskStatus,sampling,onOpenExtraction,active=true}:AssistantBarProps) {
  const speakers = useSpeakers();
  const traces = useMemo(()=>workByReply(session.state.entries),[session.state.entries]);
  const { enabled, state, content, setContent, request, choices, records } = session;
  const showInference:OpenInferenceView=(result,fileIndex,voting)=>onViewer({kind:'inference',result,fileIndex,voting});
  const [pickerError,setPickerError] = useState('');
  const [showHint,setShowHint]=useState(false);
  const [evaluation,setEvaluation]=useState<{session:string;model:string}>();
  useEffect(()=>{setShowHint(false);setEvaluation(undefined);},[session.activeSessionId,session.projectId]);
  useEffect(()=>{
    setPickerError(message=>message==='请先确认或取消当前标注操作。'||message==='请先完成或取消当前方案，再开始手动标注。'?'':message);
  },[session.annotationLocked,session.active?.annotation_card]);
  const [editorOpen,setEditorOpen] = useState<string|null>(null);
  const {trainingPicker,setTrainingPicker}=session;
  const editorOwner = session.projectId+':'+session.selectionEpoch;
  const [roleEdit,setRoleEdit]=useState<{key:string; changes:RoleChanges}>();
  const {latestIntake,latestTrainingDraft,latestInferenceDraft,latestStudyPreview}=guideCards(state.entries);
  const predictionOptions=useMemo(()=>currentPredictionOptions(state.entries),[state.entries]);
  const comparisons=new Map<string,Scalars>();
  for(const e of state.entries){
    if(e.event!=='step'||e.data.status!=='ok'||e.data.tool!=='experiments.study_preview')continue;
    const preview=e.data.result_summary;
    if(reportPreview(preview)&&typeof preview.study_preview_id==='string')
      comparisons.set(preview.study_preview_id,preview);
  }
  const lastStudy=state.entries[latestStudyPreview];
  const preview=lastStudy?.event==='step'?lastStudy.data.result_summary:undefined;
  const comparisonAccess=reportPreview(preview)?draftAccess(session.active?.workflow_state,{study:preview},session.active?.workflow_actions):null;
  const latestTrain=state.entries[latestTrainingDraft];
  const trainCard=latestTrain?.event==='step'?latestTrain.data.result_summary:undefined;
  const roleKey=JSON.stringify([editorOwner,session.active?.id,trainCard?.draft_revision,trainCard?.draft_review_token]);
  const roleChanges=roleEdit?.key===roleKey&&Array.isArray(trainCard?.draft_image_roles)
    &&draftAccess(session.active?.workflow_state,{train:trainCard},session.active?.workflow_actions).current
    ?roleEdit.changes:{};
  const rolesPending=Object.keys(roleChanges).length>0;
  useEffect(()=>{setRoleEdit(prev=>prev?.key===roleKey?prev:undefined);},[roleKey]);
  const localInput = useRef<HTMLTextAreaElement>(null);
  const input = composerRef ?? localInput;
  const pickerId = useId();
  const firstSend = useRef<{element: HTMLElement; before: DOMRect}[]>([]);
  const canvasCommand=useRef<((text:string)=>boolean)|null>(null);
  const groupCommand=useRef<((text:string)=>boolean)|null>(null);
  const grouping=!(sampling?.card?.status==='review'&&!sampling.hidden)&&
    !!trainCard?.csv_group_guide&&trainCard.needs_test===true&&
    draftAccess(session.active?.workflow_state,{train:trainCard},session.active?.workflow_actions).current;
  const reportAccess=draftAccess(session.active?.workflow_state,{train:trainCard},session.active?.workflow_actions);
  const report=reportAccess.current&&trainCard?.csv_selection===true&&trainCard.needs_test===false&&
    !trainCard.draft_awaiting_edit&&!trainCard.study_preview_retained&&!rolesPending&&
    !session.active?.workflow_state?.study?.preview_pending&&!session.active?.workflow_state?.training_draft?.awaiting_edit
      ?analysisGuide(state.entries,latestTrainingDraft,trainCard.draft_revision):undefined;
  const guideTarget=useRef<HTMLElement>(null);
  const studyPick=useRef<{id:string;candidate:number}|null>(null);
  const workflowStudy=session.active?.workflow_state?.study;
  const trainedDraft=session.active?.workflow_state?.training_draft;
  const activeStudy=workflowStudy&&!workflowStudy.preview_pending&&trainedDraft?.active&&trainedDraft.run_status==='idle'&&
    comparisons.get(workflowStudy.study_id)?.training_revision===trainedDraft.revision?workflowStudy.study_id:undefined;
  const latestPlan=activeStudy?comparisons.get(activeStudy):undefined;
  const adopted=reportAccess.confirm&&typeof trainCard?.adopted_study_id==='string'&&comparisons.has(trainCard.adopted_study_id)
    &&!trainCard.draft_unapplied&&!rolesPending&&editorOpen!==roleKey&&!report;
  const expandedSearch=latestPlan&&!latestPlan.analysis_search&&typeof latestPlan.analysis_profile_id==='string'&&typeof latestPlan.training_revision==='number'?
    {kind:'study_model_preview' as const,profile_id:latestPlan.analysis_profile_id,revision:latestPlan.training_revision}:undefined;
  const showReportGuide=!!report&&!grouping&&editorOpen!==roleKey&&!session.chatScope&&
    !(sampling?.card?.status==='review'&&!sampling.hidden);
  const [savedView,setSavedView]=useState(false);
  const canvas=session.chatScope;
  const welcome = !canvas && !session.loading && !state.entries.length && session.historyBefore == null &&
    !state.pending && !state.busy && !state.error && !session.syncError && !session.stopError &&
    !session.active?.current_intake && !session.active?.annotation_card && !session.active?.automatic_task &&
    !['running','interrupted','failed'].includes(session.active?.request?.status ?? '') &&
    !(sampling?.card && !sampling.hidden) && !sampling?.busy && !sampling?.error && !sampling?.actError;
  const container = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const positions = firstSend.current;
    firstSend.current = [];
    if (welcome || !active || !positions.length || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    // Animate from the actual welcome layout, including narrow panes and attached files.
    const motions = positions.map(({element, before}) => {
      const after = element.getBoundingClientRect();
      const x = before.left - after.left;
      const y = before.top - after.top;
      return element.animate([{transform: `translate(${x}px, ${y}px)`}, {transform: 'none'}],
        {duration: 280, easing: 'cubic-bezier(.2,.7,.3,1)'});
    });
    return () => motions.forEach(motion => motion.cancel());
  }, [welcome, active]);
  const {pendingAttachments=[],attachmentsRef,replaceAttachments}=session;
  const attach=useCallback((paths:string[],directory=false)=>{
    const result=mergeAttachments(attachmentsRef.current,paths,directory);
    replaceAttachments(result.attachments);
    setPickerError([result.rejected?'无效路径 '+result.rejected+' 个。':'',
      result.truncated?'最多添加 20 个附件，另有 '+result.truncated+' 个未添加。':''].join(''));
    input.current?.focus();
  },[input,replaceAttachments]);
  const scrollRoot=useRef<HTMLDivElement>(null);
  const pinned=useRef(true);
  const lastTop=useRef(0);
  const follow=useCallback(()=>{
    const root=scrollRoot.current;
    if(!root||!pinned.current)return;
    root.scrollTop=root.scrollHeight;
    lastTop.current=root.scrollTop;
  },[]);
  const [away,setAway]=useState(false);
  const [target,setTarget]=useState<HTMLLIElement|null>(null);
  const [samplingTarget,setSamplingTarget]=useState<HTMLDivElement|null>(null);
  const samplingAction=sampling?.hidden?undefined:samplingDock(sampling?.status??sampling?.card?.status,!!sampling?.card?.missing);
  let dock:ReturnType<typeof deriveActiveDock>=null;
  // More than one flow may qualify. Reattach to the last eligible message
  // even when a newer draft disappears without remounting the older card.
  const dockElement=useRef<HTMLLIElement|null>(null);
  useLayoutEffect(()=>{setTarget(dockElement.current);});
  useLayoutEffect(()=>{
    setPickerError('');
    setShowHint(false);
    pinned.current=true;
    setAway(false);
  },[editorOwner]);
  useLayoutEffect(()=>{
    const root=scrollRoot.current;
    if(!active||!root||welcome)return;
    if(canvas && !root.querySelector('.chat-canvas'))pinned.current=true;
    follow();
    if(typeof ResizeObserver==='undefined')return;
    const observer=new ResizeObserver(follow);
    observer.observe(root);
    for(const child of Array.from(root.children))observer.observe(child);
    return ()=>observer.disconnect();
  },[active,editorOwner,state.entries,state.busy,welcome,canvas,follow]);
  const located=useRef(0);
  useLayoutEffect(()=>{
    const request=sampling?.location;
    if(!request){located.current=0;return;}
    if(!active||!samplingTarget||located.current===request)return;
    located.current=request;
    pinned.current=false;
    samplingTarget.focus({preventScroll:true});
    samplingTarget.scrollIntoView({block:'start'});
  },[active,samplingTarget,sampling?.location]);
  function locatePanel(panel:HTMLElement|null){
    if(!panel)return;
    pinned.current=false;
    panel.focus({preventScroll:true});
    panel.scrollIntoView({block:'center'});
  }
  function reviewTraining(){
    const panel=scrollRoot.current?.querySelector<HTMLDetailsElement>('[data-current="training"] .draft-review > details.draft-details');
    if(panel){panel.open=true;locatePanel(panel.querySelector('summary'));}
  }
  function adjustTraining(){
    pinned.current=false;
    setEditorOpen(roleKey);
  }
  async function submit(){
    if(!session.canSend||state.busy||sampling?.busy)return;
    setPickerError('');
    const plain=!pendingAttachments.length&&!state.pending&&!session.loading;
    if(plain&&asksForNext(content)){
      setContent('');setShowHint(true);return;
    }
    setShowHint(false);
    if(!pendingAttachments.length && !state.pending && canvas && canvasCommand.current?.(content)){
      setContent('');return;
    }
    if(session.annotationLocked){setPickerError('请先确认或取消当前标注操作。');return;}
    if(plain&&!canvas&&!rolesPending&&canUseCurrentSession){
      const cmd=stepCommand(content);
      if(cmd&&runStep(cmd))return;
    }
    if(grouping&&!canvas&&!pendingAttachments.length&&!state.pending&&groupCommand.current?.(content)){
      setContent('');return;
    }
    if(comparisonAccess?.current&&typeof preview?.study_preview_id==='string'&&!canvas&&!pendingAttachments.length&&
        !state.pending&&!session.loading&&!rolesPending&&!(sampling?.card?.status==='review'&&!sampling.hidden)){
      const decision=previewDecision(content,preview.analysis_search===true,comparisonAccess.confirm);
      if(decision){
        pinned.current=true;
        return request({ui_action:{kind:decision,study_preview_id:preview.study_preview_id}},{fromComposer:true});
      }
    }
    if(!canvas&&!pendingAttachments.length&&!state.pending&&!session.loading&&!rolesPending&&
        !(sampling?.card?.status==='review'&&!sampling.hidden)){
      const last=state.entries[latestInferenceDraft];
      const proposal=last?.event==='step'?inferenceDraft(last.data.result_summary):undefined;
      if(!predictionOptions&&!session.inferenceEdit&&proposal&&session.active?.id===session.activeSessionId&&
        session.active?.project_id===session.projectId){
        const access=draftAccess(session.active?.workflow_state,{infer:proposal},session.active?.workflow_actions);
        const decision=predictionDecision(content,proposal,access.confirm);
        if(decision){
          pinned.current=true;
          return request({ui_action:decision},{fromComposer:true});
        }
      }
      const pick=studyPick.current;
      if(pick&&pick.id===activeStudy&&adoptRequest(content)){
        pinned.current=true;
        return request({ui_action:{kind:'study_adopt',study_id:pick.id,candidate_id:pick.candidate}},{fromComposer:true});
      }
      if(pick&&pick.id===activeStudy&&expandedSearch&&/^(?:比较更多模型|扩大寻优范围|预览建模与寻优方案)[。！!]*$/.test(content.trim())){
        pinned.current=true;
        return request({ui_action:expandedSearch},{fromComposer:true});
      }
      if(adopted&&typeof trainCard?.draft_revision==='number'&&typeof trainCard.draft_review_token==='string'&&
          trainingConsent(content)){
        pinned.current=true;
        return request({ui_action:{kind:'experiment_confirm',revision:trainCard.draft_revision,
          review_token:trainCard.draft_review_token}},{fromComposer:true});
      }
    }
    if(showReportGuide&&report&&!pendingAttachments.length&&!state.pending&&!session.loading){
      const cmd=analysisCommand(content,report);
      if(cmd){
        if(cmd==='advice'||(cmd==='compare'||cmd==='models')&&report.folds>0){
          pinned.current=true;
          return request({ui_action:{kind:cmd==='advice'?'data_profile_advice':cmd==='models'?'study_model_preview':'study_profile_preview',
            profile_id:report.profileId,revision:report.revision}},{fromComposer:true});
        }
        if(cmd==='edit')adjustTraining();
        else if(cmd==='review')reviewTraining();
        else locatePanel(guideTarget.current);
        setContent('');return;
      }
    }
    if(!pendingAttachments.length && !state.pending && manualRequest.test(content.trim())){
      if(canvas){scrollRoot.current?.querySelector('.chat-canvas')?.scrollIntoView({block:'nearest'});setContent('');return;}
      if(session.active?.annotation_card){
        setPickerError('请先完成或取消当前方案，再开始手动标注。');return;
      }
      const intake=session.active?.current_intake;
      if(intake?.stage==='imported'){
        return request({ui_action:{kind:'intake_enter_annotation',intake_id:intake.id}},{fromComposer:true});
      }
      if(records.length){
        const draft=session.draft;
        const opened=await session.openAnnotation(records.map(r=>r.id));
        if(opened&&session.isCurrentEpoch(session.selectionEpoch)&&draft.text===content&&!draft.files.length)setContent('');
        return;
      }
    }
    if(canvas && !pendingAttachments.length && /^(?:开始|预览|帮我)?自动标注/.test(content.trim()))session.openChatScope();
    if (welcome && container.current) {
      const shared = container.current.querySelectorAll<HTMLElement>('.welcome-brand, #assistant-compose-form, .welcome-keys');
      firstSend.current = Array.from(shared, element => ({element, before: element.getBoundingClientRect()}));
    }
    pinned.current=true;
    setAway(false);
    return session.submitComposer(content);
  }
  const [dragOver, setDragOver] = useState(false);
  const editDraft = useCallback((prompt:string) => {
    if(content||pendingAttachments.length){setPickerError('请先处理现有草稿，内容和附件已保留。');return;}
    setContent(prompt);
    const field = input.current;
    field?.focus();
    if (field) requestAnimationFrame(() => {
      if (document.activeElement === field && field.value === prompt)
        field.setSelectionRange(prompt.length, prompt.length);
    });
  }, [input, setContent, content, pendingAttachments]);
  useEffect(() => {
    if (!active || !enabled || !session.projectId || typeof window === 'undefined' || !('__TAURI_INTERNALS__' in window)) return;
    let disposed = false;
    let unlisten: (() => void) | undefined;
    const clear = () => setDragOver(false);
    window.addEventListener('blur', clear);
    void (async () => {
      const { getCurrentWebview } = await import('@tauri-apps/api/webview');
      if (disposed) return;
      const stop = await getCurrentWebview().onDragDropEvent(({payload}) => {
        if (disposed || !container.current) return;
        if (payload.type === 'leave') return clear();
        const inside = isDropInside(payload.position, container.current.getBoundingClientRect(), window.devicePixelRatio || 1);
        if (payload.type !== 'drop') return setDragOver(inside);
        clear();
        if (!inside) return;
        attach(payload.paths);
      });
      if (disposed) stop();
      else unlisten = stop;
    })().catch(() => {
      if (!disposed) setPickerError('拖放暂不可用，请使用“选择目录”或“选择文件”。');
    });
    return () => {
      disposed = true;
      window.removeEventListener('blur', clear);
      unlisten?.();
      clear();
    };
  }, [active, enabled, session.projectId, attach]);
  const sendAction:SendAction=action=>{
    if(action.kind==='experiment_explain'&&session.activeSessionId){
      setEvaluation({session:session.activeSessionId,model:action.experiment_id});
    }
    if(action.kind.startsWith('study_')||action.kind==='data_profile_advice'||action.kind.startsWith('inference_from_')||action.kind==='annotation_complete'||action.kind==='csv_start_training'||action.kind==='csv_group_split')pinned.current=true;
    return session.sendAction(action);
  };
  const view=session.active?.workflow_actions;
  const intakeOrigin=sampling?.card?.intake_origin;
  const imported=session.active?.current_intake;
  const otherBatch=!!(sampling?.card?.status==='succeeded'&&intakeOrigin&&imported?.stage==='imported'&&
    (intakeOrigin.id!==imported.id||intakeOrigin.count!==imported.imported_count));
  const canUseCurrentSession=!!session.active&&session.active.id===session.activeSessionId&&session.active.project_id===session.projectId;
  const workflowSnapshot=canUseCurrentSession?session.active?.workflow_state:undefined;
  const annotation=canUseCurrentSession?session.active?.annotation_card:undefined;
  const progress=canUseCurrentSession?session.active?.automatic_task:undefined;
  const liveSample=!otherBatch&&!sampling?.hidden?sampling?.card:undefined;
  const sampled=liveSample?.status==='succeeded'&&!!liveSample.table_id&&!liveSample.preset&&
    liveSample.spec.purpose!=='export'&&!workflowSnapshot?.training_draft?.active&&!workflowSnapshot?.inference?.active;
  const hint=flowHint({project:session.projectId,workflow:workflowSnapshot,brief:session.active?.annotation_brief,annotation,
    canvas:!!canvas,saved:savedView,grouping,analysis:showReportGuide?report?.folds:undefined,adopted,
    evaluated:!!evaluation&&!state.error&&evaluation.session===session.activeSessionId&&
      evaluation.model===workflowSnapshot?.latest_experiment_id,
    picking:!!predictionOptions,sampled,sampleMissing:!!liveSample?.missing,sampleReview:liveSample?.status==='review',
    autoReview:!!progress?.images?.length&&progress.status==='completed'&&!liveSample&&!workflowSnapshot?.training_draft,
    canAdopt:!!latestPlan&&workflowStudy?.status==='succeeded',hasPlan:!!comparisonAccess?.confirm,search:!!preview?.analysis_search,
    editing:rolesPending||!!session.inferenceEdit||editorOpen===roleKey});
  function runStep(cmd:NonNullable<ReturnType<typeof stepCommand>>){
    // Reuse the actual controls, including disabled fieldsets, local edits and
    // the exact review reference. Never confirm the last entry in a transcript.
    const stage=workflowSnapshot?.stage;
    const guards={
      folders:!annotation&&imported?.stage==='imported',
      labels:annotation?.kind==='mapping',
      preview:!annotation&&imported?.stage==='imported',
      screen:annotation?.kind==='automatic'&&annotation.guide==='method',
      annotate:annotation?.kind==='automatic'&&!annotation.blocked&&!annotation.guide&&annotation.operation==='start',
      sample:liveSample?.status==='review'&&!liveSample.missing&&!sampling?.restored,
      split:sampled,
      evaluate:stage==='experiment_archived',
      'report-a':true,'report-b':true,export:stage==='inference_completed'
    };
    if(!guards[cmd]){
      if(cmd==='split'&&sampling?.restored){
        setPickerError('请先核对当前批次和训练方案，再选择采样表。');return true;
      }
      if(!['sample','annotate','labels'].includes(cmd))return false;
      setPickerError('当前没有可直接确认的方案，请先核对最新卡片。');return true;
    }
    const ids:Partial<Record<typeof cmd,string|null|undefined>>={
      split:liveSample?.table_id,evaluate:workflowSnapshot?.latest_experiment_id,
      'report-a':report?.profileId,'report-b':workflowSnapshot?.latest_experiment_id,
      export:workflowSnapshot?.inference?.run_id
    };
    const candidates=Array.from(scrollRoot.current?.querySelectorAll<HTMLButtonElement>('button[data-chat-step]')??[])
      .filter(node=>node.dataset.chatStep===cmd&&(!ids[cmd]||node.dataset.chatId===ids[cmd]));
    const control=candidates.at(-1);
    if(!control||control.matches(':disabled')||(!ids[cmd]&&candidates.length!==1)){
      if(control)locatePanel(control);
      setPickerError('请在当前卡片核对范围和待补充的信息，确认后再继续。');return true;
    }
    setPickerError('');setContent('');pinned.current=true;
    control.click();
    return true;
  }
  const imageEntry=objectFor(view,'training','entry',undefined,'workspace');
  const canUseImages=imageEntry?showInteraction(imageEntry,'prepare'):canPrepareCsv(view);
  const samplingCard=sampling?.card&&!sampling.hidden&&
      <SamplingCard
        confirming={sampling.confirming} sessionId={session.activeSessionId??undefined} canTrain={canPrepareCsv(view)} canUseImages={canUseImages} newChat={!!session.active?.workflow_state?.training_draft} owner={sampling.owner} onViewer={onViewer} key={sampling.card.review_token} card={sampling.card} act={sampling.act} actError={sampling.actError} onHide={sampling.hide}
        disabled={sampling.busy||!session.canSend||!!state.pending||!!view&&sampling.card.status==='review'
          &&!showInteraction(objectFor(view,'sampling','draft'),sampling.card.missing?'edit':'confirm')} send={sendAction}/>;
  const trainingFromSample=sampling?.card?.status==='succeeded'&&session.active?.workflow_state?.training_draft?.active;
  const samplingItem=samplingCard&&<li key="sampling" data-event="sampling">
    <div ref={setSamplingTarget} tabIndex={-1}>
      {sampling?.restored||otherBatch||trainingFromSample?<details className="sampling-history" key={otherBatch?'previous':'restored'}>
        <summary>{otherBatch?'上次采样结果':'采样已完成 · 查看结果与预处理'}</summary>
        {samplingCard}
      </details>:samplingCard}
    </div>
  </li>;
  async function pickPath(directory:boolean, importing = false){
    setPickerError('');
    const ticket = session.currentEpoch();
    try{
      const selected=await open({title:directory?'选择数据目录':importing?'选择数据文件（ENVI / CSV / NPZ / MAT）':'选择数据文件',directory,multiple:!directory,
        ...(!directory&&importing?{filters:[{name:'高光谱或光谱表文件',extensions:['hdr','spe','img','dat','raw','csv','npz','mat']}]}:{})});
      if (!session.isCurrentEpoch(ticket)) return;
      if(selected)attach(Array.isArray(selected)?selected:[selected],directory);
    }catch{if (session.isCurrentEpoch(ticket)) setPickerError('无法打开文件选择器，请重试。');}
  }
  const renderCheck = (state: { pending: PendingCheck; busy: boolean }) => <section className="agent-check" aria-label="人工确认">
    <span className="agent-check-icon" aria-hidden="true">!</span>
    <p>{readableText(`${state.pending.reason} · ${state.pending.tool} · ${scalarText(state.pending.summary)}`, choices, records)}</p>
      <button disabled={!enabled || state.busy || state.pending.blocked || approvalBlocked} onClick={() => void request({ check_id: state.pending!.check_id, decision: 'approve' })}>批准</button>
      <button disabled={!enabled || state.busy} onClick={() => void request({ check_id: state.pending!.check_id, decision: 'reject' })}>拒绝</button>
  </section>;
  const pending=state.pending;
  const approval=pending&&('plan_id' in pending?objectFor(view,'plan','approval',undefined,pending.plan_id)
    :objectFor(view,'human_check','approval',undefined,pending.check_id));
  const approvalBlocked=!!view&&!showInteraction(approval??undefined,'confirm');
  const pendingAnchor=pending?state.entries.reduce((found,entry,index)=>(entry.event==='plan'&&'plan_id' in pending&&entry.data.plan_id===pending.plan_id
    ||entry.event==='human_check'&&'check_id' in pending&&entry.data.check_id===pending.check_id)?index:found,-1):-1;
  const pendingMessage=state.pending&&<li className="agent-msg agent-msg-ai" data-event="pending-action" key="pending-action">
    <SpeakerName speakers={speakers}/>
    <WorkTrace trace={traces.replies.get(pendingAnchor)}/>
    <div className="agent-bubble">
      <div className="agent-name">请确认</div>
      {approval&&<p>{approval.note}</p>}
      {'plan_id' in state.pending?<PlanCard key={state.pending.plan_id} plan={{...state.pending,blocked:state.pending.blocked||approvalBlocked}} disabled={!enabled||state.busy}
        onAction={async decision=>{if(state.pending&&'plan_id' in state.pending)await request({plan_id:state.pending.plan_id,...decision});}}/>
        :renderCheck({pending:state.pending,busy:state.busy})}
      <p className="assistant-hint">也可以直接回复“批准执行”“确认保存”或“拒绝”。</p>
    </div>
  </li>;
  if (!session.projectId && !session.loading) return <section className="assistant-bar" aria-label="S01 助手">
    <header className="assistant-heading"><h2>创建第一个项目</h2></header>
    <div className="assistant-content"><p>请在左侧填写项目名称，然后点击“创建并打开”。</p>
      <p>创建后即可导入 ENVI 数据、进行标注，并在项目中保存导出文件和对话上下文。</p></div>
  </section>;
  return <section className="assistant-bar assistant-conversation" ref={container} data-welcome={welcome || undefined} data-drag-over={dragOver || undefined} aria-label="S01 助手">
    {dragOver && <p className="assistant-drop-banner" role="status">松开即可添加附件（不会自动发送）</p>}
    <ProjectWelcome key={editorOwner} onReview={onReview} session={session} pickerId={pickerId}
      onSelectTraining={()=>setTrainingPicker(true)}
      conversationTitle={welcome ? undefined : session.loading ? '正在加载…' : session.active?.title || '新对话'}
      onImport={() => void pickPath(true, welcome)} onImportFile={() => void pickPath(false,welcome)} onData={onData} onResult={onResult} onTables={onTables} onContinue={()=>input.current?.focus()}/>
    {trainingPicker&&<TrainingSelection session={session} onClose={()=>setTrainingPicker(false)}/>}
    {!welcome && <>
    <div className="assistant-scroll-frame">
    <div className="assistant-content assistant-messages" ref={scrollRoot}
      onWheel={event=>{if(event.deltaY<0)pinned.current=false;}} onScroll={event=>{
      const el=event.currentTarget;
      if(!el.clientHeight)return;
      const gap=el.scrollHeight-el.clientHeight-el.scrollTop;
      // Layout changes (notably the action dock) can increase the gap
      // without scrolling up. Only an upward movement detaches the reader.
      if(gap<4)pinned.current=true;
      else if(el.scrollTop<lastTop.current-1)pinned.current=false;
      lastTop.current=el.scrollTop;
      setAway(!pinned.current&&gap>120);
    }}>
      {session.historyBefore!=null&&<button type="button" className="chat-older" disabled={!enabled} onClick={()=>void session.loadOlder()}>加载更早历史</button>}
    {(() => {
      // TASK-07b R2: step/error events leave the conversation flow. Steps fold
      // into a collapsible "执行日志" panel; errors surface via the alert below.
      const requestStart=state.entries.reduce((last,entry,index)=>entry.event==='user'?index:last,0);
      const logs = state.entries.slice(Math.max(0,requestStart)).filter(entry => entry.event === 'step');
      const modeChoices=annotationChoices(state.entries);
      const tasks=taskPositions(state.entries,session.taskCards??[]);
      const legacy=(session.batchCards??[]).map(card=>({card,start:state.entries.findIndex(entry=>!!card.requestId&&entry.requestId===card.requestId)}))
        .filter(item=>item.start>=0).map(item=>({...item,anchor:replyPosition(state.entries,item.start)}));
      const edit=session.inferenceEdit;
      const currentInference=session.active?.workflow_state?.inference;
      const latest=state.entries[latestInferenceDraft];
      const latestCard=latest?.event==='step'?inferenceDraft(latest.data.result_summary):undefined;
      const conflict=!!edit && (!currentInference?.active || currentInference.revision!==edit.revision ||
        !!latestCard && latestCard.probe_id!==edit.probeId);
      const owner = session.active?.project_id===session.projectId && session.active?.id===session.activeSessionId
        ? session.active : undefined;
      const restorePrompt = !content && !pendingAttachments.length && latestTrainingDraft < 0 &&
        unsavedWorkspacePrompt(state.entries, owner?.workflow_state);
      // Keep unsaved values recoverable even if a new revision replaces the edited card.
      const adjustment=edit&&owner&&<InferenceAdjustmentForm key={owner.id+':'+edit.revision}
        edit={edit} card={latestCard} sessionId={owner.id} enabled={enabled} save={session.setInferenceEdit} conflict={conflict}
        canAct={!conflict&&session.canSend&&!state.busy&&!state.pending}
        send={sendAction} onCancel={()=>session.setInferenceEdit()}/>;
      let adjustmentAttached=false;
      const review=owner?.annotation_card;
      const intake=owner?.current_intake;
      const facts=owner?.annotation_brief;
      const previewAction=annotationPreview(facts);
      const nextAnnotation=logs.find(row=>row.event==='step' && row.data.status==='ok' &&
        (row.data.tool==='annotation.guide' || row.data.tool==='annotation.review' &&
          row.data.result_summary.stage==='completed' &&
          ['labels','mapping','freeze','reuse'].includes(String(row.data.result_summary.kind))));
      const lastReply=state.entries.reduce((last,entry,index)=>entry.event==='done'?index:last,-1);
      const lastResponse=state.entries.reduce((last,entry,index)=>entry.event==='done'||entry.event==='clarify'?index:last,-1);
      const taskOffers = logs.flatMap(entry => {
        if (entry.event !== 'step' || entry.data.tool !== 'tasks.observe' || entry.data.status !== 'ok') return [];
        const {control_offer, detail} = entry.data.result_summary;
        if (typeof control_offer !== 'string' || (detail !== 'propose_stop' && detail !== 'reconcile')) return [];
        return [{offer_id:control_offer, stop:detail==='propose_stop'}];
      });
      const taskOffer = taskOffers.length===1 ? taskOffers[0] : undefined;
      const editStep = logs.find(row=>row.event==='step' && row.data.status==='ok' && row.data.tool==='experiment.edit_review');
      const editOffer = editStep?.event==='step' ? editStep.data.result_summary : undefined;
      const showNext=!canvas && lastReply>=requestStart && nextAnnotation?.event==='step' && !review && intake?.stage==='imported' &&
        !(nextAnnotation.data.result_summary.kind==='labels' && intake.mode==='unlabeled' && !facts?.mapping_record) &&
        !intake.annotation_retry && !['queued','running','canceling'].includes(facts?.task?.status??'');
      const manualOnly=nextAnnotation?.event==='step' && nextAnnotation.data.result_summary.kind==='manual';
      const reply=state.entries[lastReply];
      const inlineNext=showNext && reply?.event==='done' && reply.data.data_intake?.id===intake?.id;
      const manualRequested=isManualIntakeReply(reply,intake?.id);
      const nextDisabled=!enabled || state.busy || !!state.pending || session.loading || !session.canSend;
      const nextActions=showNext && intake && <>
        {!manualOnly && (facts?.remaining??intake.imported_count-intake.ready_count)>0 &&
          <button className="draft-primary" disabled={nextDisabled}
            onClick={()=>void sendAction({kind:facts?.selected&&!facts.expired?'intake_preview_chosen':'intake_preview_auto',intake_id:intake.id})}>
            {previewAction.label}</button>}
        <button className={manualOnly?'draft-primary':undefined} disabled={nextDisabled}
          onClick={()=>void sendAction({kind:'intake_enter_annotation',intake_id:intake.id})}>
          {facts?.selected?'打开本批人工标注':'进入人工标注'}</button>
      </>;
      const intakeCard=facts?.stage==='imported' && intake?.stage==='imported' && facts.imported===intake.imported_count
        ? {...intake,ready_count:facts.saved} : intake;
      const intakeComplete=intakeCard?.stage==='imported' && intakeCard.imported_count>0 &&
        intakeCard.ready_count===intakeCard.imported_count && !intakeCard.annotation_retry && !intakeCard.label_form_open;
      const showGoals=sampling&&intakeComplete&&!review&&!canvas&&!state.pending&&!manualRequested&&
        (!sampling.status||otherBatch||sampling.status==='failed')&&!sampling.error&&!owner?.workflow_state?.training_draft?.active&&
        !owner?.workflow_state?.inference?.active&&!['queued','running','canceling'].includes(facts?.task?.status??'')&&
        (!view||showInteraction(objectFor(view,'sampling','entry',undefined,'workspace'),'prepare'));
      const task=owner?.automatic_task;
      const finishedAuto=task?.status==='completed'&&intakeComplete;
      const autoCard=owner&&task&&!canvas&&!(finishedAuto&&sampling?.card&&!sampling.hidden&&!otherBatch)&&
        (review?.kind!=='automatic'||['queued','running','canceling'].includes(task.status))&&
        <AutomaticTaskCard key={[owner.id,owner.boot_id,task.job_ref,task.control_ref].join('-')}
          id={owner.id} initial={task} session={session}/>;
      const liveIntake=!canvas && review?.kind!=='automatic' && intakeCard && owner && <DataIntakeCard
        key={[owner.id,intakeCard.id,review?.review_ref,owner.mapping_paused].join('-')}
        card={intakeCard} guided={!!showGoals}
        sessionId={owner.id} active enabled={session.canSend && !state.pending}
        records={session.catalogPhase==='ready'?records:undefined}
        projectId={session.projectId} projectName={currentProjectName(session)} send={sendAction}
        mappingRecorded={facts?.mapping_record} mappingPaused={owner.mapping_paused} hideMapping={!!review&&review.kind!=='mapping'}
        mappingReview={review?.kind==='mapping'} hasNextActions={showNext} manualRequested={manualRequested}
        labelCount={facts?.stage==='imported' ? facts.label_count : undefined}
        canPreview={!review && !showNext && !['queued','running','canceling'].includes(facts?.task?.status??'')}
        message={content=>void request({content})}
        edit={editDraft} onSelectTraining={()=>setTrainingPicker(true)} onExtract={onOpenExtraction}>{inlineNext && nextActions}</DataIntakeCard>;
      const retainedStudyId = logs.find(entry=>entry.event==='step'&&entry.data.status==='ok'&&
        entry.data.tool==='experiments.study_preview_retained')?.data.result_summary.retained_study_preview_id;
      let latestSpatial = -1;
      let latestImageSplit = -1;
      let latestAudit = -1;
      const latestCsvBySource = new Map<Scalars[string], number>();
      const latestCreated = new Map<Scalars[string], number>();
      state.entries.forEach((entry, index) => {
        if (entry.event === 'step' && entry.data.status === 'ok') {
          if (entry.data.tool==='experiments.csv_training_created')
            latestCreated.set(entry.data.result_summary.target_session_id, index);
          if (entry.data.tool === 'experiments.workspace_split' && entry.data.result_summary.spatial_id) latestSpatial = index;
          if (entry.data.tool === 'experiments.workspace_split_preview') {
            const result = entry.data.result_summary;
            if (result.discarded) latestImageSplit = latestAudit = -1;
            else if (result.split_details_json) {
              if (result.preview_mode === 'audit') latestAudit = index;
              else {
                latestAudit = -1;
                latestImageSplit = index;
              }
            }
          }
          if (entry.data.tool === 'experiments.workspace_split_closed' || entry.data.tool === 'experiments.draft_cancelled')
            latestImageSplit = latestAudit = -1;
          if (entry.data.tool === 'experiments.draft_presentation' && latestImageSplit >= 0) {
            const previous = state.entries[latestImageSplit];
            if (previous.event === 'step' && entry.data.result_summary.draft_revision !== previous.data.result_summary.split_revision)
              latestImageSplit = -1;
          }
          if (entry.data.tool === 'experiments.draft_presentation' && latestSpatial >= 0) {
            const previous = state.entries[latestSpatial];
            if (previous.event === 'step' && entry.data.result_summary.draft_revision !== previous.data.result_summary.spatial_revision) latestSpatial = -1;
          }
        }
        if (entry.event === 'step' && entry.data.tool === 'experiments.csv_import_presentation')
          latestCsvBySource.set(entry.data.result_summary.source_ref, index);
      });
      // A button opens a fresh card after the current request, independent of older chat previews.
      let samplingAnchor=-1;
      let awaitingReply=false;
      state.entries.forEach((row,i)=>{
        if(row.event==='step'&&row.data.status==='ok'&&row.data.tool==='experiments.sampling_presentation'){
          samplingAnchor=i;
          awaitingReply=true;
        }else if(row.event==='user')awaitingReply=false;
        else if(awaitingReply&&(row.event==='clarify'||row.event==='done')){
          samplingAnchor=i;
          awaitingReply=false;
        }
      });
      const after=sampling?.buttonAfter;
      if(after!==undefined){
        samplingAnchor=after==='latest'?state.entries.length-1:state.entries.reduce((last,row,i)=>after&&row.requestId===after?i:last,-1);
      }
      let csv: {card: Scalars; index: number}|undefined;
      let draftCard: Scalars|undefined;
      let inferCard: InferenceDraft|undefined;
      let studyPreview: Scalars|undefined;
      let draftIndex = -1, studyIndex = -1;
      let pairedPreview: {id:string;canTrain:boolean;verify:boolean;replay?:string}|undefined;
      return <>
        <ol className="assistant-events" aria-label="对话记录" aria-live="polite">
          {sampling?.buttonAfter===''&&samplingItem}
          {state.entries.map((entry, index) => {
            if(entry.event==='error'&&entry.data.code==='REQUEST_STOPPED'&&!draftCard&&!inferCard)
              return <li key={index} className="agent-msg agent-msg-ai" data-event="stopped">
                <SpeakerName speakers={speakers}/>
                <WorkTrace trace={traces.replies.get(index)}/>
                <div className="agent-bubble"><div className="agent-name">已停止 · 未完成部分未保存</div>
                  {entry.stoppedText&&<div className="reply-partial">{entry.stoppedText}</div>}</div>
              </li>;
            if(entry.event==='user'){csv=undefined;draftCard=undefined;inferCard=undefined;studyPreview=undefined;pairedPreview=undefined;draftIndex=-1;studyIndex=-1;}
            if(entry.event==='step'&&entry.data.status==='ok'){
              const summary = entry.data.result_summary;
              if (entry.data.tool==='experiments.csv_training_created' && typeof summary.target_session_id==='string') {
                const target=summary.target_session_id;
                if(latestCreated.get(target)!==index)return null;
                return <li key={index}>原方案已保留。表 {String(summary.table_id).slice(0,8)} 的新方案已保存到独立对话。
                  <button type="button" disabled={state.busy || session.loading}
                    onClick={()=>void session.switchSession(target)}>打开新方案 · {target.slice(0,8)}（第 {summary.revision} 版）</button>
                </li>;
              }
              if (entry.data.tool === 'experiments.csv_import_presentation') csv = {card: summary, index};
              if(entry.data.tool==='experiments.draft_presentation'){
                draftCard=summary;inferCard=undefined;draftIndex=index;
              }
              if(entry.data.tool==='experiments.inference_presentation'){
                inferCard=inferenceDraft(summary);draftCard=undefined;draftIndex=index;
              }
              if(entry.data.tool==='experiments.study_preview'){studyPreview=summary;studyIndex=index;}
              if(typeof summary.pairing_preview_id==='string')pairedPreview={
                id:summary.pairing_preview_id,canTrain:summary.paired_training_available===true,
                verify:summary.center_action==='verify_centers',
                replay:summary.center_action==='prepare_training'&&typeof summary.replay_id==='string'?summary.replay_id:undefined};
            }
            const reply = entry.event==='clarify'||entry.event==='done';
            const csvView = reply ? csv : undefined;
            const retainedDraft = entry.event==='error' && !!(draftCard || inferCard);
            const card = reply||retainedDraft?draftCard:undefined;
            const inference = reply||retainedDraft?inferCard:undefined;
            const draftTitle = inference ? '推理方案' : '训练方案';
            const ready = inference?.ready ?? card?.draft_ready===true;
            const revision = inference?.revision ?? card?.draft_revision;
            const preview = reply?pairedPreview:undefined;
            const study = reply?studyPreview:undefined;
            const current = index>=requestStart;
            const retained = typeof retainedStudyId==='string'&&
              (study?.study_preview_id===undefined||study.study_preview_id===retainedStudyId);
            const workflow=session.active?.workflow_state;
            const access=draftAccess(workflow,{train:card,infer:inference,study},view);
            const {row}=access;
            const awaitingEdit = !inference && (card?.draft_awaiting_edit===true ||
              row?.actions.some(a=>a.missing.includes('draft_edit')) ||
              (workflow?.training_draft?.active && (workflow.training_draft.awaiting_edit || workflow.training_draft.experiment_id) && workflow.training_draft.revision===revision));
            const currentDraft = draftIndex>=0&&draftIndex===(inference?latestInferenceDraft:latestTrainingDraft)
              && access.visible;
            const studyActive = studyIndex===latestStudyPreview && access.current && (!!workflow||current||retained);
            if(reply||retainedDraft){csv=undefined;draftCard=undefined;inferCard=undefined;studyPreview=undefined;pairedPreview=undefined;draftIndex=-1;studyIndex=-1;}
            const actionsEnabled = enabled&&!state.busy&&!state.pending&&!session.loading;
            const draftEnabled = session.canSend && (!!view||actionsEnabled&&!workflow?.stage.endsWith('_running'));
            const progress = entry.event==='done'||entry.event==='clarify'||entry.event==='error'
              ? entry.data.step_plan?.note : undefined;
            const visible=index!==pendingAnchor&&!['step','workspace','progress'].includes(entry.event)
              && (entry.event!=='error'||retainedDraft||!!progress||traces.replies.has(index));
            const historical=modeChoices.get(index);
            const choice=historical && {...historical,active:historical.active && !!entry.requestId &&
              owner?.annotation_target_request===entry.requestId};
            const resolvedScope=choice&&!choice.selected&&(choice.cubeIds
              ?{cubeIds:choice.cubeIds,label:'本次已确定的数据'}
              :choiceScope(choice.text,records,choices,session.workspace?.cube_id));
            const scope=choice?.selected?{label:'该次选择范围',cubeIds:[],memberCount:choice.memberCount}
              :resolvedScope?{...resolvedScope,memberCount:resolvedScope.cubeIds.length||undefined}
                :{label:'尚未选择',cubeIds:[],memberCount:undefined};
            const outcome = entryBusiness(state.entries,state.entries.indexOf(entry));
            const scheme = owner?.automatic_task?.scheme;
            const queued = entry.event==='done' && scheme &&
              entry.data.content.startsWith(scheme+'，已提交，等待执行。') &&
              /等待执行。已处理 0\/\d+ 张。$/.test(entry.data.content);
            const actualText = queued ? '已提交「'+scheme+'」任务。' : entry.event==='done'&&outcome.hasTask?'超像素任务已受理，请查看任务卡片中的实时状态。':entry.event === 'done' && outcome.hasBatch
              ? outcome.batch ? batchExplanation(outcome.batch) : '本轮批量结果无法核验，未开启批量操作。' : entryText(entry);
            const editorKey = JSON.stringify([editorOwner,session.active?.id,revision,card?.draft_review_token]);
            const inlineAdjustment=!!(adjustment && inference && currentDraft && !conflict);
            if(inlineAdjustment)adjustmentAttached=true;
            const draftContent = inference
              ? <><InferenceDraftCard card={inference} active={currentDraft} canAct={currentDraft&&draftEnabled}
                  sessionId={session.active?.id} enabled={enabled}
                  editing={!!edit} onEdit={()=>{pinned.current=false;if(!edit)session.setInferenceEdit({
                    revision:inference.revision,probeId:inference.probe_id,values:{}});}}
                  canConfirm={access.confirm} note={currentDraft?row?.note:undefined} send={sendAction}/>
                  {inlineAdjustment&&adjustment}</>
              : card ? <><DraftCard card={currentDraft && awaitingEdit ? {...card,draft_changes:''} : card} details={retainedDraft?'':readableText(actualText, choices, records)} active={currentDraft}
                    fromComparison={typeof card.adopted_study_id==='string'&&comparisons.has(card.adopted_study_id)}
                    hasReport={currentDraft&&!!report}
                    groupCommand={currentDraft&&access.current&&!awaitingEdit&&editorOpen!==editorKey?groupCommand:undefined}
                    roles={currentDraft?roleChanges:{}} onRoles={changes=>setRoleEdit({key:roleKey,changes})}
                    onSelectTraining={()=>setTrainingPicker(true)}
                    canConfirm={access.confirm} note={awaitingEdit && !card.draft_awaiting_edit ? row?.note ?? '原实验已完成，修改方案后可重新确认训练。'
                      : row?.status==='input'&&typeof card.draft_todo==='string'?undefined:row?.note}
                    canAct={currentDraft&&draftEnabled} send={sendAction} onViewer={onViewer} onEdit={()=>input.current?.focus()}
                    onPreprocess={() => {pinned.current=false;setEditorOpen(editorKey);}}/>
                    {currentDraft&&editorOpen===editorKey&&<PreprocessingEditorCard session={session}
                      kind="classification" taskType={(card.task_type??workflow?.training_draft?.task_type)==='regression'?'regression':'classification'}
                      onClose={()=>setEditorOpen(null)}/>}
                </> : null;
            const showNext=showReportGuide&&report?.replyIndex===index;
            const comparing=reportPreview(study);
            const modelSearch=comparing&&study?.analysis_search===true;
            const resultId=entry.event==='step'?entry.data.result_summary.study_id:undefined;
            const sourcePreview=typeof resultId==='string'?comparisons.get(resultId):undefined;
            const candidate=visible&&reply?deriveActiveDock(workflow,{
              train:currentDraft&&card&&report?{...card,analysis_profile_id:report.profileId}:currentDraft?card:undefined,infer:currentDraft?inference:undefined,
              rolesPending,
              study:studyActive?study:undefined,
              csv:csvView&&csvView.index===latestCsvBySource.get(csvView.card.source_ref)?csvView.card:undefined,
              intake:!owner?.automatic_task && review?.kind!=='automatic' && index===latestIntake&&entry.event==='done'&&intake?.id===entry.data.data_intake?.id?intake:undefined
            },!draftEnabled || !!(inference && edit) || !!(card && editorOpen===editorKey),view,access):null;
            if(candidate)dock=candidate;
            return [visible&&<li ref={candidate?node=>{if(candidate===dock)dockElement.current=node;}:undefined} key={`message:${index}`} data-event={entry.event}
              tabIndex={currentDraft||studyActive?-1:undefined}
              data-current={currentDraft?(inference?'inference':'training'):studyActive?'study':undefined}
              data-draft={draftContent?(currentDraft?(ready?'ready':'incomplete'):'history'):undefined}
            className={`agent-msg ${entry.event === 'user' ? 'agent-msg-user' : 'agent-msg-ai'}`}>
            <SpeakerName speakers={speakers} user={entry.event==='user'}/>
            <WorkTrace trace={traces.replies.get(index)}/>
            <div className="agent-bubble" aria-label={entry.event === 'user' ? '我' : '智能助手'}>
              {entry.event !== 'user' && !(currentDraft&&card&&report) && (!draftContent||currentDraft) && <div className="agent-name">{draftContent
                ? draftTitle+(inference?' · 修订 '+String(revision):card?.turn_draft_changed||card?.draft_changed?' · 已保存至第 '+String(revision)+' 版':'')+(awaitingEdit ? ' · 已训练，等待修改' : inference && inference.editable !== true ? ' · 只读记录' : inference?.probe_id?' · 待选择前景':access.confirm?' · 待确认':' · 待核对')
                :modelSearch?(studyActive?'建模与寻优 · 待确认':'建模与寻优 · 历史记录'):comparing?(studyActive?'预处理对比 · 待确认':'预处理对比 · 历史记录'):study?(studyActive?(access.confirm?'寻优方案 · 待确认':'寻优方案 · 待核对'):'寻优方案 · 历史记录'):agentName(entry.event,outcome.label)}</div>}
              <div className="agent-text">
                {(reply || entry.event === 'error') && draftFacts(state.entries,index).map(fact =>
                  <p key={fact} className="assistant-hint">{fact}</p>)}
                {draftContent&&!(currentDraft&&card&&report)&&session.active&&typeof revision==='number'&&<CiteResult session={session} input={input}
                  kind={inference?'prediction':'training'} id={session.active.id} revision={revision}/>}
                {retainedDraft && <p role="alert" className="agent-error">{actualText}</p>}
                {card?.preflight === 'rechecked' && <small>本次已重新预检</small>}
                {progress && <strong aria-label="计划进度">{progress}</strong>}
                {entry.event === 'plan' && (!state.pending || !('plan_id' in state.pending) || state.pending.plan_id !== entry.data.plan_id)
                  ? <PlanCard plan={entry.data} decision={entry.decision} readOnly /> : entry.event === 'user' ? <><UserText value={entryText(entry)}/>
                    {!!entry.data.references?.length&&<details><summary>发送时的引用</summary>{entry.data.references.map(pin=>
                      <p key={pin.position}>@{pin.alias} · <code>{pin.id}</code> · 版本 {pin.version.slice(0,12)}</p>)}</details>}</>
                    : study ? <section className="draft-review">
                      <StudyPreview study={study} original={readableText(actualText,choices,records)}/>

                      {studyActive&&row&&(!comparing||!access.confirm)&&<p>{row.note}</p>}
                      {studyActive&&<div className="work-actions">
                        {access.confirm&&<button className="draft-primary" disabled={!draftEnabled||rolesPending||typeof study.study_preview_id!=='string'}
                          onClick={()=>typeof study.study_preview_id==='string'&&sendAction({kind:'study_confirm',study_preview_id:study.study_preview_id})}>{modelSearch?'确认寻优':comparing?'确认运行对比':String(study.study_confirm)}</button>}
                        <button type="button" disabled={!draftEnabled} onClick={()=>sendAction({kind:'study_cancel',study_preview_id:String(study.study_preview_id)})}>{comparing?'返回训练方案':'关闭寻优方案'}</button>
                        {!comparing&&study.task_type!=='regression'&&<>
                        <button disabled={!draftEnabled} onClick={()=>sendAction({kind:'study_switch_target',evaluation_target:'sample',study_preview_id:typeof study.study_preview_id==='string'?study.study_preview_id:undefined})}>改为实物评分（需已声明定义）</button>
                        <button disabled={!draftEnabled} onClick={()=>sendAction({kind:'study_switch_target',evaluation_target:'pixel',study_preview_id:typeof study.study_preview_id==='string'?study.study_preview_id:undefined})}>改为观测评分</button>
                        </>}
                      </div>}
                    </section>
                    : draftContent ? currentDraft ? draftContent : <details className="draft-history">
                      <summary>{draftTitle} · 修订 {String(revision)}</summary>{draftContent}</details>
                    : <><RichMessage text={readableText(actualText, choices, records)}/>
                      {readableText(actualText, choices, records) !== actualText && <details className="assistant-references">
                        <summary>查看完整引用</summary><p>{actualText}</p>
                      </details>}</>}
              </div>
              {showNext&&report&&<section className="analysis-next" tabIndex={-1} ref={guideTarget} aria-label="数据分析后的下一步">
                {report.folds?<><strong>接下来，选一个适合这批数据的模型。</strong>
                  <p>沿用当前划分，在训练集内用 {report.folds} 折验证比较{trainCard?.task_type==='regression'?' PLS 回归和随机森林':' PLS-DA、收缩 LDA 和随机森林'}。</p></>:
                  <strong>先处理报告里的复核项，再比较方案。</strong>}
                <div className="work-actions">
                  {report.folds?<><button type="button" className="draft-primary" disabled={!actionsEnabled||!draftEnabled}
                    onClick={()=>sendAction({kind:'study_model_preview',profile_id:report.profileId,revision:report.revision})}>预览建模与寻优方案</button>
                    <button type="button" disabled={!actionsEnabled||!draftEnabled}
                    onClick={()=>sendAction({kind:'study_profile_preview',profile_id:report.profileId,revision:report.revision})}>只对比预处理</button></>:
                    <button type="button" onClick={()=>locatePanel(scrollRoot.current?.querySelector<HTMLElement>('[data-report-index="'+report.profileIndex+'"]')??null)}>查看复核项</button>}
                  <button type="button" disabled={!actionsEnabled||!draftEnabled} onClick={adjustTraining}>调整预处理</button>
                  {report.replyIndex>latestTrainingDraft+1&&<button type="button" onClick={reviewTraining}>查看训练方案</button>}
                </div>
              </section>}
              {restorePrompt && index===state.entries.length-1 && <div className="work-actions">
                <button type="button" disabled={nextDisabled} onClick={()=>editDraft(restorePrompt)}>重新填入建稿要求</button>
                <span>核对后再发送，训练需另行确认。</span>
              </div>}
              {csvView && <CsvImportCard key={session.active?.id + ":" + csvView.index} card={csvView.card} sessionId={session.active?.id}
                view={view} current={workflow?.csv_import} onRefresh={async()=>{
                  if(session.isCurrentEpoch(session.selectionEpoch))await session.refreshSession();
                }}
                canAct={draftEnabled && csvView.index === latestCsvBySource.get(csvView.card.source_ref)} send={sendAction}/>}
              {entry.event==='done' && entry.data.data_intake && (index===latestIntake &&
                entry.data.data_intake.id===intake?.id && review?.kind!=='mapping' ? liveIntake :
                entry.data.data_intake.imported_count>0 && entry.data.data_intake.id!==intake?.id &&
                  <small>接入记录 · 导入 {entry.data.data_intake.imported_count} 张</small>)}
              {current && entry.event==='clarify' && editOffer && typeof editOffer.offer_id==='string'
                && typeof editOffer.revision==='number' && typeof editOffer.expires==='number' &&
                <div className="work-actions">
                  <button type="button" disabled={nextDisabled || editOffer.expires*1000<=Date.now()}
                    onClick={()=>void sendAction({kind:'experiment_edit_confirm',
                      offer_id:String(editOffer.offer_id),revision:Number(editOffer.revision)})}>
                    确认{String(editOffer.label)}
                  </button>
                </div>}
              {current && index===lastReply && entry.event==='done' && entry.data.topic==='task_query' && taskOffer &&
                <div className="work-actions">
                  <button type="button" disabled={nextDisabled} onClick={()=>void sendAction({
                    kind:taskOffer.stop?'task_stop_confirm':'task_reconcile_confirm', offer_id:taskOffer.offer_id
                  })}>{taskOffer.stop?'确认停止后台任务':'仅核对原执行记录'}</button>
                </div>}
              {index===lastReply && <BandEligibilityChoices session={session}/>}
              {index===lastReply && !inlineNext && nextActions && <div className="work-actions intake-actions">{nextActions}</div>}
              {preview&&<div className="work-actions">{Object.entries(pairingSections).map(([key,title])=>
                <button key={key} onClick={()=>onViewer({kind:'pairing',previewId:preview.id,section:key as keyof typeof pairingSections})}>{title}</button>)}
                {current && index===lastResponse && preview.verify && <button disabled={nextDisabled}
                  onClick={()=>void sendAction({kind:'center_action',action:'verify',preview_id:preview.id})}>核验中心取谱</button>}
                {current && index===lastResponse && preview.replay && <button disabled={nextDisabled}
                  onClick={()=>preview.replay&&void sendAction({kind:'center_action',action:'train',preview_id:preview.id,replay_id:preview.replay})}>用核验光谱建立训练草稿</button>}
                {current && index===lastResponse && preview.canTrain && <button disabled={nextDisabled}
                  onClick={()=>void sendAction({kind:'pairing_action',action:'train',preview_id:preview.id})}>用配对结果建立训练草稿</button>}
              </div>}
            </div>
          </li>,entry.event==='step'&&entry.data.status==='ok'&&
            ((entry.data.tool==='workspace.save_annotation' && entry.data.result_summary.status==='review_required') ||
             (entry.data.tool==='workspace.preprocess' && typeof entry.data.result_summary.review_cube_id==='string')) &&
            <li key={`review:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
              <p>请先核查标注并在工作台点击确认保存。</p>
              <button disabled={!enabled||state.busy||session.loading} onClick={()=>void session.openAnnotation(
                [String(entry.data.result_summary.review_cube_id ?? entry.data.result_summary.cube_id)],
                entry.data.result_summary.annotation_method==='sam'?'sam':'automatic')}>返回核查</button>
            </div></li>,entry.event==='step'&&entry.data.status==='ok'&&entry.data.tool==='annotations.open'&&typeof entry.data.result_summary.cube_id==='string'&&
            <li key={`annotation-open:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble"><p>选择物体轮廓后，一键确认类别。</p>
              <button disabled={!enabled||state.busy||session.loading} onClick={()=>void session.openAnnotation([String(entry.data.result_summary.cube_id)], entry.data.result_summary.annotation_method==='superpixels'?'superpixels':'sam')}>进入{entry.data.result_summary.annotation_method==='superpixels'?'超像素':'SAM 智能选物'}标注</button>
            </div></li>,entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.view_kind==='string'&&
            <li key={`result:${index}`} className="agent-msg agent-msg-ai" data-event="local-result"><ResultCard summary={entry.data.result_summary}/></li>,
            entry.event==='step' && entry.data.status==='ok' && ['annotations.band_validation','band_validation_start'].includes(entry.data.tool) &&
            typeof entry.data.result_summary.validation_id==='string' && session.active &&
            <li key={'validation:'+index+entry.data.result_summary.validation_id} className="agent-msg agent-msg-ai">
              <BandValidationCard session={session} reference={entry.data.result_summary.validation_id} initial={index>=requestStart}/>
            </li>,
            entry.event==='step' && entry.data.status==='ok' && entry.data.tool==='experiments.inference_foreground_preview' &&
            typeof entry.data.result_summary.layer==='string' && session.active && index>=requestStart &&
            state.entries.slice(index+1).some(e=>e.event==='done' && e.data.topic==='foreground_trial') &&
            <li key={'foreground:'+index} className="agent-msg agent-msg-ai">
              <ForegroundLayers session={session} summary={entry.data.result_summary}/>
            </li>,
            entry.event==='step' && entry.data.status==='ok' && entry.data.tool==='preprocess.preview' &&
            entry.data.result_summary.show_curves===true && session.active && index>=requestStart &&
            <li key={'spectra:'+index} className="agent-msg agent-msg-ai">
              <SpectrumCurves session={session} summary={entry.data.result_summary}/>
            </li>,
            entry.event==='step' && entry.data.status==='ok' && entry.data.tool==='annotations.sam_preview' &&
            typeof entry.data.result_summary.sam_group==='string' && session.active &&
            <li key={'sam:'+index+entry.data.result_summary.sam_group} className="agent-msg agent-msg-ai">
              <SamTrialCard session={session} group={entry.data.result_summary.sam_group}
                inspected={entry.data.result_summary.inspected} initial={index>=requestStart && entry.data.result_summary.show_image===true}/>
            </li>,
            entry.event==='step' && entry.data.status==='ok' && ['annotations.band_preview','band_trial_select','band_trial_apply'].includes(entry.data.tool) &&
            typeof entry.data.result_summary.band_group==='string' && session.active &&
            <li key={'band:'+index+entry.data.result_summary.band_group} className="agent-msg agent-msg-ai">
              <BandTrialCard session={session} group={entry.data.result_summary.band_group} level={entry.data.result_summary.evidence}
                initial={index>=requestStart}/>
            </li>,
            predictionOptions?.index===index&&owner&&
              <li key={'predict:'+index} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <PredictionChoices card={predictionOptions.card} send={sendAction}
                  disabled={!draftEnabled||!actionsEnabled||!!session.inferenceEdit||!!workflow?.stage.endsWith('_running')}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&entry.data.tool==='experiments.workspace_split_preview'&&
            typeof entry.data.result_summary.split_details_json==='string'&&session.active&&
            <li key={String(entry.data.result_summary.split_preview_id)} className="agent-msg agent-msg-ai">
              <ImageSplitCard card={entry.data.result_summary} send={sendAction}
                current={(index===latestImageSplit || index===latestAudit) && (!workflow || (!!workflow.training_draft?.active &&
                  workflow.training_draft.revision===entry.data.result_summary.split_revision))}
                disabled={!draftEnabled||!actionsEnabled||!!workflow?.stage.endsWith('_running')}/>
            </li>,
            index===latestSpatial&&entry.event==='step'&&session.active&&enabled&&
            <li key={String(entry.data.result_summary.spatial_id)} className="agent-msg agent-msg-ai">
              <SpatialSplitCard sessionId={session.active.id} card={entry.data.result_summary}
                disabled={!session.canSend||!!state.pending} send={sendAction}/>
            </li>,
            entry.event==='step'&&entry.data.status==='ok'&&entry.data.tool==='experiments.data_profile_presentation'&&
              entry.data.result_summary.advice_only!==true&&typeof entry.data.result_summary.profile_id==='string'&&session.active&&
              <li data-report-index={index} tabIndex={-1} key={'profile:'+entry.data.result_summary.profile_id+':'+index} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <DataProfileCard onAction={sendAction} bandsDisabled={!session.canSend||!!state.pending} sessionId={session.active.id}
                  adviceInChat={report?.profileIndex===index&&report.hasAdviceReply}
                  activeRevision={reportAccess.current&&(!report||report.profileIndex===index)?workflow?.training_draft?.revision:undefined}
                  profileId={entry.data.result_summary.profile_id} enabled={enabled}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.experiment_task_id==='string'&&session.active&&
              !state.entries.slice(0,index).some(old=>old.event==='step'&&old.data.result_summary.experiment_task_id===entry.data.result_summary.experiment_task_id)&&
              <li key={`experiment:${entry.data.result_summary.experiment_task_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <ExperimentTaskCard taskId={entry.data.result_summary.experiment_task_id} sessionId={session.active.id} enabled={enabled} bandsDisabled={!session.canSend||!!state.pending} onAction={sendAction} onHistory={onHistory} onInferenceView={showInference} onStatus={onTaskStatus}/>
                <CiteResult session={session} input={input} kind="task" id={entry.data.result_summary.experiment_task_id}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&entry.data.result_summary.status==='succeeded'&&
              typeof entry.data.result_summary.archived_experiment_id==='string'&&session.active&&
              (!['experiments.sample_evaluation_update','experiments.sample_evaluation_form'].includes(entry.data.tool) ||
                !state.entries.slice(0,index).some(previous=>previous.event==='step'&&previous.data.status==='ok'&&
                  previous.data.result_summary.archived_experiment_id===entry.data.result_summary.archived_experiment_id))&&
              <li key={`archived-experiment:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <ExperimentResults sessionId={session.active.id} experimentId={entry.data.result_summary.archived_experiment_id} openSampleForm={entry.data.tool==='experiments.sample_evaluation_get'} enabled={enabled} bandsDisabled={!session.canSend||!!state.pending} onAction={sendAction} onInferenceView={showInference}/>
                <CiteResult session={session} input={input} kind="model" id={entry.data.result_summary.archived_experiment_id}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.study_id==='string'&&session.active&&
              ((entry.data.tool==='experiments.study_result'&&entry.data.result_summary.show_card===true)||
                (entry.data.tool==='experiments.study'&&!state.entries.slice(0,index).some(old=>
                  old.event==='step'&&old.data.status==='ok'&&old.data.tool==='experiments.study'&&
                  old.data.result_summary.study_id===entry.data.result_summary.study_id)))&&
              <li key={`study:${index}:${entry.data.result_summary.study_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <StudyCard sessionId={session.active.id} id={entry.data.result_summary.study_id} comparison={sourcePreview?String(sourcePreview.analysis_variant):undefined}
                  search={sourcePreview?.analysis_search===true}
                  pickRef={activeStudy===resultId&&sourcePreview?studyPick:undefined}
                  onExpand={activeStudy===resultId&&expandedSearch?()=>{void sendAction(expandedSearch);}:undefined}
                  enabled={enabled&&!state.busy&&(!state.pending||!!view)}
                  revisionToResume={workflow?.training_draft?.revision}
                  canAdopt={(!sourcePreview||activeStudy===resultId)&&(!view||showInteraction(objectFor(view,'study','task',undefined,entry.data.result_summary.study_id),'adopt'))}
                  canResume={(!view||showInteraction(objectFor(view,'training','draft',workflow?.training_draft?.revision),'resume'))
                    && workflow?.study?.study_id===entry.data.result_summary.study_id && workflow?.training_draft?.active===false
                    && workflow.training_draft.run_status==='idle' && !workflow.training_draft.task_id && session.canSend}
                  send={sendAction} onView={result=>onViewer({kind:'study',result})} onStatus={onTaskStatus}/>
                <CiteResult session={session} input={input} kind="study" id={entry.data.result_summary.study_id}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.inference_run_id==='string'&&
              typeof entry.data.result_summary.model_id==='string'&&session.active&&
              !state.entries.slice(index+1).some(next=>next.event==='step'&&next.data.status==='ok'&&
                next.data.result_summary.inference_run_id===entry.data.result_summary.inference_run_id&&
                next.data.result_summary.model_id===entry.data.result_summary.model_id)&&
              <li key={`inference:${entry.data.result_summary.inference_run_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <InferenceTaskCard sessionId={session.active.id} modelId={entry.data.result_summary.model_id} runId={entry.data.result_summary.inference_run_id} enabled={enabled} onView={showInference} onStatus={onTaskStatus}/>
                <CiteResult session={session} input={input} kind="inference" id={entry.data.result_summary.inference_run_id}/>
              </div></li>,
            !canvas&&choice&&<li key={`choice:${index}`} className="agent-msg agent-msg-ai" data-event="annotation-choice">
            <div className="agent-bubble"><section aria-label="开始数据标注" className="batch-prepare-card">
              <p>人工标注范围：{scope.cubeIds.length||choice.selected?scope.label:'尚未选择'}{scope.memberCount!==undefined&&`，共 ${scope.memberCount} 张`}。可在工作台点选和核对区域。</p>
              {choice.selected?<p>已选择{choice.selected==='per_image'?'逐张生成':'提前生成全部'}。</p>:!scope.cubeIds.length?
                choice.active?<form className="annotation-range-choice" onSubmit={event=>{
                  event.preventDefault();
                  const input=event.currentTarget.elements.namedItem('annotation-range') as HTMLInputElement;
                  const range=choiceScope(input.value,records,choices,session.workspace?.cube_id,true);
                  if(!range?.cubeIds.length){input.setCustomValidity('请选择全部已导入数据，或填写有效范围，例如 D1–D5');input.reportValidity();return;}
                  void session.openAnnotation(range.cubeIds);
                }}>
                  <p>请选择需要标注的数据范围：</p>
                  <label>数据范围<input name="annotation-range" aria-label="标注数据范围" required placeholder="全部已导入数据或 D1–D5"
                    disabled={!enabled||state.busy||!!state.pending} onInput={event=>event.currentTarget.setCustomValidity('')}/></label>
                  <button type="button" disabled={!enabled||state.busy||!!state.pending||!records.length} onClick={event=>{
                    const input=event.currentTarget.form?.elements.namedItem('annotation-range') as HTMLInputElement|null;
                    if(input){input.value='全部已导入数据';input.setCustomValidity('');input.focus();}
                  }}>全部已导入数据（{records.length} 张）</button>
                  <button type="submit" disabled={!enabled||state.busy||!!state.pending||!records.length}>进入人工标注</button>
                </form>:<p>本轮未选择范围，可在后续对话中继续。</p>:<>
                <button disabled={!choice.active||!enabled||state.busy||!!state.pending||!scope.cubeIds.length}
                  onClick={()=>void session.openAnnotation(scope.cubeIds)}>进入人工标注</button>
              </>}
            </section></div>
          </li>,...(tasks.get(index)??[]).map(card=><li key={`task:${card.taskId}`} className="agent-msg agent-msg-ai" data-event="annotation-task">
            <div className="agent-bubble"><AsyncPrepareCard card={card} bootId={session.bootId}
              actionsDisabled={state.busy||!!state.pending||session.loading}
              disabled={!enabled||!session.taskActive(card)} onOpen={result=>session.openTask(card,result)}
              onRetry={(id,requestId,mode)=>session.retriedTask(card,id,requestId,mode)}/></div>
          </li>),...legacy.filter(item=>item.anchor===index).map(({card})=><li key={card.key} className="agent-msg agent-msg-ai" data-event="annotation-batch">
            <div className="agent-bubble">
              <BatchPrepareCard result={card.result}
                disabled={!enabled || state.busy || !session.isBatchActive(card)}
                onOpen={() => session.openBatch(card)} hasDraft={!!content||!!pendingAttachments.length} onRetry={() => session.retryBatch(card)} />

            </div>
          </li>),index===pendingAnchor&&pendingMessage,index===samplingAnchor&&samplingItem];})}
          {pendingAnchor<0&&pendingMessage}
          {samplingAnchor<0&&sampling?.buttonAfter!==''&&samplingItem}
          {!review && latestIntake<0 && !intakeComplete && liveIntake && <li className="agent-msg agent-msg-ai"><div className="agent-bubble">
            {liveIntake}</div></li>}
          {canvas && <li className="agent-msg agent-msg-ai chat-editor-entry" key={'annotation:'+editorOwner+':'+(canvas.saved?'saved:':'')+(canvas.batch??canvas.items[0].id)}>
            <Suspense fallback={<p>正在打开标注…</p>}>
              <ChatCanvas session={session} scope={canvas} onSavedView={setSavedView} command={canvasCommand} sampling={sampling}/>
            </Suspense>
          </li>}
          {autoCard&&<li className="agent-msg agent-msg-ai"><div className="agent-bubble">
            {finishedAuto&&showGoals?<details className="sampling-options">
              <summary>查看已完成的自动标注</summary>{autoCard}
            </details>:autoCard}
          </div></li>}
          {showGoals&&intakeCard&&<li className="agent-msg agent-msg-ai" data-event="sampling-goals">
            <div className="agent-bubble">
              <SamplingGoals images={intakeCard.ready_count} disabled={nextDisabled||sampling.busy}
                choose={choice=>void sampling.act({kind:'sampling_start',purpose:'inspect',...choice,images:intakeCard.ready_count,intake_id:intakeCard.id,sampling_stamp:intakeCard.sampling_stamp})}/>
            </div>
          </li>}
          {review && <li className="agent-msg agent-msg-ai"><div className="agent-bubble">
            {review.kind==='mapping' ? liveIntake :
              review.kind==='automatic' && !review.guide && !review.chat_method ? <details key={review.review_ref}><summary>查看自动标注方案</summary>
                <AnnotationReviewCard session={session} card={review}/>
              </details> :
              <AnnotationReviewCard key={JSON.stringify([owner?.id,review.review_ref,review.view_ref,review.kind,review.page,review.samples])}
                session={session} card={review}/>}
          </div></li>}
          {adjustment&&!adjustmentAttached&&<li key="infer-editor" className="agent-msg agent-msg-ai">
            <div className="agent-bubble">{adjustment}</div>
          </li>}
        </ol>
      </>;
    })()}
    {sampling?.busy&&!sampling.confirming&&<p role="status">正在核对采样方案…</p>}
    {(!sampling?.card||sampling.hidden)&&sampling?.actError&&<p role="alert">{sampling.actError}</p>}
    {sampling?.error&&<p role="alert">{sampling.error}</p>}
    <RequestStatus session={session} speakers={speakers} tail={traces.tail}/>
    {speakers.editor}
    {state.error && !session.stopped && !(state.entries.at(-1)?.event==='error' && traces.replies.has(state.entries.length-1)) && <p role="alert" className="agent-error">{state.error}</p>}
    {pickerError && <p role="alert" className="agent-error">{pickerError}</p>}
    </div>
    {away&&<button className="chat-bottom" aria-label="回到底部" onClick={()=>{
      // A smooth scroll targets an obsolete height while the reply grows.
      pinned.current=true;
      follow();
      setAway(false);
    }}>↓</button>}
    </div>
    {!canvas && <ActiveActionDock dock={samplingAction??dock} root={scrollRoot} target={samplingAction?samplingTarget:target} send={sendAction}/>}
    </>}
    <form id="assistant-compose-form" onSubmit={event => { event.preventDefault(); void submit(); }}>
      {showHint&&<aside className="conversation-next" role="status">
        <span>{hint.note}</span>
        {hint.prompt&&<button type="button" title="填入对话框，核对后发送" disabled={!!content||!!pendingAttachments.length}
          onClick={()=>{setShowHint(false);editDraft(hint.prompt!);}}>{hint.prompt}</button>}
        <button type="button" aria-label="收起下一步" onClick={()=>setShowHint(false)}>×</button>
      </aside>}
      <label htmlFor="assistant-message">对话</label>
      {session.unsent&&<button type="button" onClick={session.restoreUnsent}>切换未发送草稿（保留当前内容）</button>}
      {rolesPending&&<p className="assistant-hint" role="status">图片用途待应用。对话仍使用已保存的方案，请先在训练卡应用或重置选择。</p>}
      {pendingAttachments.length>0&&<Chips items={pendingAttachments} remove={item=>replaceAttachments(pendingAttachments.filter(v=>v!==item))}/>}
      <MessageInput attached={pendingAttachments.length>0} id="assistant-message" session={session} inputRef={input}
        placeholder={canvas?(savedView?'可以说“按区域采样”或“用 13×13 分块采样”':'可以说“下一张”“手绘补标”或“保存本图”'):sampling?.card?.status==='review'&&!sampling.hidden?
          (sampling.card.patch_preview?'可以说“改成 11×11”或“恢复推荐”':'可以说“分块采样”或“每个区域取中位数”'):
          sampling?.card?.status==='succeeded'&&!sampling.hidden&&!sampling.restored&&!otherBatch&&sampling.card.spec.purpose!=='export'&&
            sampled?'可以说“划分数据集”，先核对分组':
          comparisonAccess?.confirm?(preview?.analysis_search?'可以说“确认寻优”或“返回训练方案”':'可以说“确认运行对比”或“返回训练方案”'):
          adopted?'核对方案后，可以说“确认开始训练”':
          latestPlan&&workflowStudy?.status==='succeeded'?'可以说“采用推荐方案”，先核对再训练':
          showReportGuide?(report?.folds?'可以说“建模与寻优”或“调整预处理”':'可以说“查看训练方案”或“调整预处理”'):
          grouping?'可以说“按 8:2 划分”“每类留 1 组”或“确认划分”':
          imported?.stage==='imported'&&imported.ready_count>0&&imported.ready_count===imported.imported_count&&
            (!sampling?.status||otherBatch)&&!session.active?.workflow_state?.training_draft?.active?'可以说“按区域采样”或“分块采样”':
          welcome ? '描述你的分析需求，或拖入文件和目录…' : hint.prompt?'可以说“'+hint.prompt+'”或“下一步”':'继续提问，或拖入文件和目录…'}/>
      {welcome && pickerError && <p role="alert" className="agent-error">{pickerError}</p>}
      {!session.canSend&&!state.busy&&session.sendBlockedReason&&<p role="status" className="assistant-hint">{session.sendBlockedReason}</p>}
      <div className="assistant-compose-actions">
        <button type="button" className="welcome-add" disabled={welcome ? !session.canSend : !enabled} popoverTarget={pickerId}>
          <SidebarIcon name="plus"/>添加数据</button>
        {!welcome&&!state.busy&&!state.pending&&<button type="button" className="next-toggle" aria-expanded={showHint}
          onClick={()=>setShowHint(open=>!open)}>下一步</button>}
        <span className="welcome-project" title={'当前操作项目：'+currentProjectName(session)}>项目 · {currentProjectName(session)}</span>
      {session.replying&&<button type="button" className="agent-stop" disabled={!enabled||session.stopping} onClick={()=>void session.stop()}>{session.stopping?'正在停止回复…':'停止回复'}</button>}
      {!session.replying&&<button type="submit" form="assistant-compose-form" disabled={!session.canSend || !!sampling?.busy || (!content.trim()&&!pendingAttachments.length)} title={session.sendBlockedReason??(!content.trim()&&!pendingAttachments.length?'请输入补充信息，或在对话卡片中接受参数更新':undefined)}>发送</button>}
      </div>
    </form>
    {welcome && <p className="welcome-keys">Enter 发送<span>·</span>Shift + Enter 换行</p>}
  </section>;
}
