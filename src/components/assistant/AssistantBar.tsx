import { useEffect, useRef, useState, type RefObject } from 'react';
import OperatorPromptTemplate from './OperatorPromptTemplate';
import InferenceDraftCard, { inferenceDraft, type InferenceDraft } from './InferenceDraftCard';
import { open } from '@tauri-apps/plugin-dialog';
import { scalarText, friendlyError, type ChatEntry, type PendingCheck, type Scalars } from './sse.ts';
import { readableText, parseBatchSummary, entryBusiness, batchExplanation, preprocessingBusiness } from './presentation.ts';
import type { SendAction } from './ui-actions';
import type { AssistantSession } from './useSession';
import './assistant.css';
import PlanCard from './PlanCard.ts';
import BatchPrepareCard, { batchBusinessLabel } from './BatchPrepareCard.tsx';
import AsyncPrepareCard from './AsyncPrepareCard.tsx';
import { annotationChoices, choiceScope, taskPositions, replyPosition } from './annotation-timeline.ts';
import RequestStatus from './RequestStatus';
import MessageInput from './MessageInput';
import ResultCard from './ResultCard';
import ExperimentTaskCard from './ExperimentTaskCard';
import type { ViewerTarget, WavelengthDetails } from './WorkViewer';
import ExperimentResults from './ExperimentResults';
import InferenceTaskCard from './InferenceTaskCard';
import type { OpenInferenceView } from './InferenceResultsView';
import StudyCard from './StudyCard';
import ForegroundProbeCard from './ForegroundProbeCard';
import DataIntakeCard from './DataIntakeCard';
import { labelCommandText } from './label-names.ts';
import { formInputLabel, type EditorKind } from './preprocessing-form';
import PreprocessingEditorCard from './PreprocessingEditorCard';
import RegressionPlanCard from './RegressionPlanCard';
import { regressionInputLabel } from './regression-plan-form';
import { currentProjectName } from './SessionScope';
import ProjectWelcome from './ProjectWelcome';
import SpectralTablesPanel from './SpectralTablesPanel';
import { guideCards, type GuideTaskUpdate } from './workflow-guide';
import ExtractionPanel from './ExtractionPanel';
import { useCsvWorkflow } from './csv-workflow';

function entryText(entry: ChatEntry): string {
  switch (entry.event) {
    case 'user': return entry.data.content.startsWith('提交实物评价定义 ') ? '声明实物评价并生成报告' : entry.data.content.startsWith('应用推理参数 ') ? '应用推理参数微调' : regressionInputLabel(formInputLabel(labelCommandText(entry.data.content.replace(/^切换到普通对话：/,'').replace(/^草稿 [a-zA-Z0-9_.:-]+ 修订 [1-9]\d*[：:]\s*/,''))));
    case 'step': return `${entry.data.seq}. ${entry.data.tool} · ${entry.data.status} · ${scalarText(entry.data.result_summary)}`;
    case 'clarify': return entry.data.question;
    case 'human_check': return `${entry.data.reason} · ${entry.data.tool} · ${scalarText(entry.data.summary)}`;
    case 'plan': return `${entry.data.reason} · ${entry.data.steps.length} 步`;
    case 'done': return entry.data.content;
    case 'error': return friendlyError(entry.data.code, entry.data.detail);
    case 'workspace': return '';
    case 'progress': return '';
  }
}

// The phase label is derived from the event type, never from invented state.
function agentName(event: ChatEntry['event'], business = '已回复'): string {
  switch (event) {
    case 'plan': return '智能助手 · 执行计划';
    case 'clarify': return '智能助手 · 需要补充信息';
    case 'human_check': return '智能助手 · 人工确认';
    case 'done': return `智能助手 · ${business}`;
    default: return '智能助手';
  }
}

function DraftCard({card,details,active,canAct,send,onViewer,onEdit,onPreprocess}:{
  card:Scalars;details:string;active:boolean;canAct:boolean;send:SendAction;
  onViewer:(target:ViewerTarget)=>void;onEdit:()=>void;onPreprocess:()=>void;
}) {
  let spectrum:WavelengthDetails|null = null;
  if(typeof card.wavelength_details==='string'){
    try {spectrum=JSON.parse(card.wavelength_details) as WavelengthDetails;} catch { /* Older cards still show full configuration. */ }
  }
  const revision = card.draft_revision;
  const folds = card.study_folds;
  const changes = typeof card.draft_changes==='string' ? card.draft_changes.split('\n').filter(Boolean) : [];
  const summaryLines = typeof card.draft_summary === 'string' ? card.draft_summary.split('\n') : [];
  const isImageLine = (line:string) => /^第 \d+ 张 · /.test(line);
  const pictures = typeof card.draft_images === 'string' ? card.draft_images : summaryLines.filter(isImageLine).join('\n');
  const summary = summaryLines.filter(line => !isImageLine(line)).join('\n');
  return <section className="draft-review" aria-label="当前实验方案">
    {typeof card.draft_todo==='string'&&<p className="draft-todo">{card.draft_todo}</p>}
    {changes.length>0&&<section className="draft-changes" aria-label="本轮变更"><strong>本轮变更</strong>
      <ul>{changes.map((change,index)=><li key={index}>{change}</li>)}</ul>
    </section>}
    {summary&&<p className="draft-summary">{summary}</p>}
    {typeof card.draft_notes==='string'&&<p className="draft-notes">{card.draft_notes}</p>}
    <div className="work-actions">
      {active&&typeof revision==='number'&&typeof card.wavelength_label==='string'&&<button className="draft-primary" disabled={!canAct}
        onClick={()=>send({kind:'wavelength_adopt',revision})}>
        <strong>采用建议并更新方案</strong><small>{card.wavelength_label}</small></button>}
      {spectrum&&<button onClick={()=>onViewer({kind:'wavelength',details:spectrum})}>查看波长详情</button>}
      {active&&typeof revision==='number'&&typeof folds==='number'&&typeof card.study_label==='string'&&<button className="draft-primary" disabled={!canAct}
        onClick={()=>send({kind:'study_auto_start',revision,folds})}>
        <strong>训练集内自动寻优</strong><small>{card.study_label}</small></button>}
    </div>
    {active&&<div className="work-actions">
      <button disabled={!canAct} onClick={onPreprocess}>编辑预处理参数</button>
      <button disabled={!canAct} onClick={onEdit}>手动改参</button>
      {card.draft_ready===true&&typeof revision==='number'&&<button className="draft-primary" disabled={!canAct} onClick={()=>send({kind:'experiment_confirm',revision,review_token:typeof card.draft_review_token==='string'?card.draft_review_token:undefined})}>
        {card.study_folds?'直接运行当前方案':'确认训练'}</button>}
    </div>}
    {pictures&&<details className="draft-details" open={card.draft_ready!==true}><summary>图片清单与编号</summary>
      {typeof card.draft_workspace_notes==='string'&&card.draft_workspace_notes&&<p>{card.draft_workspace_notes}</p>}
      <pre>{pictures}</pre>
    </details>}
    <details className="draft-details"><summary>完整配置 · 修订 {String(revision)}</summary>
      <p>{changes.length ? details.replace(/\n本轮变更\n(?:• [^\n]*\n?)*/, '\n') : details}</p>
    </details>
  </section>;
}

const pairingSections = {pairs:'配对明细', unused:'未配对原图', issues:'配对异常'} as const;

export default function AssistantBar({session,onHistory,onViewer,composerRef,onTaskStatus}:{
  session:AssistantSession;onHistory:()=>void;onViewer:(target:ViewerTarget)=>void;
  composerRef?: RefObject<HTMLTextAreaElement | null>;
  onTaskStatus?: GuideTaskUpdate;
}) {
  const { enabled, state, content, setContent, request, choices, records } = session;
  const csvWorkflow = useCsvWorkflow();
  const showInference:OpenInferenceView=(result,fileIndex)=>onViewer({kind:'inference',result,fileIndex});
  const [pickerError,setPickerError] = useState('');
  const [editorKind, setEditorKind] = useState<EditorKind | null>(null);
  const [regressionOpen, setRegressionOpen] = useState(false);
  const [promptOpen,setPromptOpen]=useState(false);
  const regressionReceipt = useRef('');
  useEffect(() => {
    const entry = [...state.entries].reverse().find(item => item.event === 'step' && item.data.result_summary.regression_plan === true);
    const key = `${session.active?.id}:${entry?.event === 'step' ? entry.data.seq : ''}`;
    if (regressionReceipt.current !== key) {
      regressionReceipt.current = key;
      setRegressionOpen(!!entry);
    }
  }, [session.active?.id, state.entries]);
  const localInput = useRef<HTMLTextAreaElement>(null);
  const input = composerRef ?? localInput;
  const editDraft=(prompt:string)=>{setContent(prompt);input.current?.focus();};
  const prepareInference=(modelId:string)=>setContent('使用模型 '+modelId+' 进行推理，数据目录为');
  const sendAction=session.sendAction;
  async function pickPath(directory:boolean, importing = false){
    setPickerError('');
    const ticket = session.currentEpoch();
    try{
      const selected=await open({title:directory?'选择数据目录':importing?'选择 ENVI 头文件（同目录保留对应数据文件）':'选择数据文件',directory,multiple:false,
        ...(!directory&&importing?{filters:[{name:'ENVI 头文件',extensions:['hdr']}]}:{})});
      if (!session.isCurrentEpoch(ticket)) return;
      if(typeof selected==='string')editDraft(importing && !content.trim() ? '导入路径 "'+selected+'" 下的数据'
        : (content.trimEnd()+' "'+selected+'"').trimStart());
    }catch{if (session.isCurrentEpoch(ticket)) setPickerError('无法打开文件选择器，请重试。');}
  }
  const renderCheck = (state: { pending: PendingCheck; busy: boolean }) => <section className="agent-check" aria-label="人工确认">
    <span className="agent-check-icon" aria-hidden="true">!</span>
    <p>{readableText(`${state.pending.reason} · ${state.pending.tool} · ${scalarText(state.pending.summary)}`, choices, records)}</p>
      <button disabled={!enabled || state.busy || state.pending.blocked} onClick={() => void request({ check_id: state.pending!.check_id, decision: 'approve' })}>批准</button>
      <button disabled={!enabled || state.busy} onClick={() => void request({ check_id: state.pending!.check_id, decision: 'reject' })}>拒绝</button>
  </section>;
  if (!session.projectId && !session.loading) return <section className="assistant-bar" aria-label="S01 助手">
    <header className="assistant-heading"><h2>创建第一个项目</h2></header>
    <div className="assistant-content"><p>请在左侧填写项目名称并选择保存位置，然后点击“创建项目并开始”。</p>
      <p>创建后即可导入 ENVI 数据、进行标注，并在项目中保存导出文件和对话上下文。</p></div>
  </section>;
  return <section className="assistant-bar" aria-label="S01 助手">
    <header className="assistant-heading"><div className="assistant-heading-context"><h2>编排助手</h2>
      <p>项目：<strong>{currentProjectName(session)}</strong><span aria-hidden="true"> / </span>
        当前对话：{session.loading ? '正在加载…' : session.active?.title || (state.entries.length ? '未命名对话' : '新对话')}</p>
    </div>
      <button disabled={!enabled||session.loading} onClick={onHistory}>本项目历史与模型</button>
    </header>
    {session.projectId&&<SpectralTablesPanel key={session.projectId+':'+session.bootId} session={session}/>}
    <div className="assistant-content">
    {session.projectId&&<ExtractionPanel key={'extraction:'+session.projectId+':'+session.bootId} session={session}/>}
    {!state.entries.length && !session.loading && <ProjectWelcome session={session}
      onImport={() => void pickPath(true, true)} onImportFile={() => void pickPath(false,true)} onEdit={editDraft} onHistory={onHistory} />}
    {csvWorkflow.mode==='chat'&&<><div className="work-actions" aria-label="历史影像实验配置">
      <button disabled={!session.canSend || !!state.pending} onClick={()=>setPromptOpen(true)}>算子提示词模板</button>
      <button disabled={!session.canSend || !!state.pending} onClick={() => setEditorKind('classification')}>分类预处理参数</button>
      <button disabled={!session.canSend || !!state.pending} onClick={() => setEditorKind('recipe')}>回归／高级配方参数</button>
      <button disabled={!session.canSend || !!state.pending} onClick={() => setRegressionOpen(true)}>回归训练方案</button>
    </div>
    {editorKind && <PreprocessingEditorCard key={`${session.active?.id ?? 'new'}:${editorKind}`} session={session} kind={editorKind} onClose={() => setEditorKind(null)} />}
    {regressionOpen && <RegressionPlanCard key={`regression:${session.active?.id ?? 'new'}`} session={session} onClose={() => setRegressionOpen(false)} />}
    {promptOpen && <OperatorPromptTemplate key={`prompt:${session.projectId}:${session.active?.id??'new'}:${session.bootId}`} session={session} onClose={()=>setPromptOpen(false)}/>}</>}
    {session.historyBefore!==null && <button disabled={!enabled} onClick={()=>void session.loadOlder()}>加载更早历史</button>}
    {(() => {
      // TASK-07b R2: step/error events leave the conversation flow. Steps fold
      // into a collapsible "执行日志" panel; errors surface via the alert below.
      const requestStart=state.entries.reduce((last,entry,index)=>entry.event==='user'?index:last,0);
      const logs = state.entries.slice(Math.max(0,requestStart)).filter(entry => entry.event === 'step');
      const centerStep = logs.find(entry => entry.event === 'step' && entry.data.status === 'ok' && entry.data.result_summary.center_action);
      const splitReady = logs.find(entry => entry.event === 'step' && entry.data.tool === 'experiments.group_split'
        && entry.data.status === 'ok' && entry.data.result_summary.split_ready === true);
      const splitAction = logs.find(entry => entry.event === 'step' && entry.data.tool === 'experiments.group_split'
        && entry.data.status === 'ok' && (entry.data.result_summary.split_saved || entry.data.result_summary.split_baseline_ready));
      const splitCommand = splitAction?.event === 'step' && (splitAction.data.result_summary.split_saved
        ? '用已保存划分新建基线训练方案' : '确认执行');
      const centerAction = centerStep?.event === 'step' ? centerStep.data.result_summary.center_action : null;
      const pairedTraining = logs.find(entry => entry.event === 'step' && entry.data.result_summary.paired_training_available === true);
      const savedSplit = splitAction?.data.result_summary.split_id;
      const pendingSplit = splitReady?.data.result_summary.split_id;
      const splitId = typeof savedSplit==='string' ? savedSplit : typeof pendingSplit==='string' ? pendingSplit : undefined;
      const baselineRevision = splitAction?.data.result_summary.draft_revision;
      const pairedId = pairedTraining?.data.result_summary.pairing_preview_id;
      const pairedPreviewId = typeof pairedId==='string' ? pairedId : undefined;
      const centerId = centerStep?.data.result_summary.pairing_preview_id;
      const centerPreviewId = typeof centerId==='string' ? centerId : undefined;
      const pairingReady = logs.some(entry => entry.event === 'step' && entry.data.result_summary.pairing_ready === true);
      const centerCommand = centerAction === 'verify_centers' ? '核验中心取谱'
        : centerAction === 'prepare_training' ? '用本次取谱结果新建训练方案' : null;
      const modeChoices=annotationChoices(state.entries);
      const tasks=taskPositions(state.entries,session.taskCards??[]);
      const legacy=(session.batchCards??[]).map(card=>({card,start:state.entries.findIndex(entry=>!!card.requestId&&entry.requestId===card.requestId)}))
        .filter(item=>item.start>=0).map(item=>({...item,anchor:replyPosition(state.entries,item.start)}));
      const { latestDraft, latestIntake, latestStudyPreview } = guideCards(state.entries);
      let draftCard: Scalars|undefined;
      let inferCard: InferenceDraft|undefined;
      let draftIndex = -1;
      const retainedStudy = logs.find(entry=>entry.event==='step' && entry.data.status==='ok'
        && entry.data.tool==='experiments.study_preview_retained');
      const retainedStudyId = retainedStudy?.event==='step' ? retainedStudy.data.result_summary.retained_study_preview_id : undefined;
      let studyPreview: Scalars|undefined;
      let studyIndex = -1;
      let pairedPreview: string|undefined;
      return <>
        <ol className="assistant-events" aria-label="对话记录" aria-live="polite">
          {state.entries.map((entry, index) => {
            if(entry.event==='user'){draftCard=undefined;inferCard=undefined;draftIndex=-1;studyPreview=undefined;studyIndex=-1;pairedPreview=undefined;}
            if(entry.event==='step'&&entry.data.status==='ok'){
              const summary = entry.data.result_summary;
              if(entry.data.tool==='experiments.draft_presentation'){
                draftCard=summary;inferCard=undefined;draftIndex=index;
              }
              if(entry.data.tool==='experiments.inference_presentation'){
                inferCard=inferenceDraft(summary);draftCard=undefined;draftIndex=index;
              }
              if(entry.data.tool==='experiments.study_preview'){studyPreview=summary;studyIndex=index;}
              if(typeof summary.pairing_preview_id==='string')pairedPreview=summary.pairing_preview_id;
            }
            const reply = entry.event==='clarify'||entry.event==='done';
            const card = reply?draftCard:undefined;
            const inference = reply?inferCard:undefined;
            const currentDraft = draftIndex>=0 && draftIndex===latestDraft;
            const draftTitle = inference ? '推理方案' : '训练方案';
            const ready = inference?.ready ?? card?.draft_ready===true;
            const revision = inference?.revision ?? card?.draft_revision;
            const preview = reply?pairedPreview:undefined;
            const study = reply?studyPreview:undefined;
            const retained = study && studyIndex===latestStudyPreview && typeof retainedStudyId==='string'
              && (study.study_preview_id===undefined || study.study_preview_id===retainedStudyId);
            if(reply){draftCard=undefined;inferCard=undefined;draftIndex=-1;studyPreview=undefined;studyIndex=-1;pairedPreview=undefined;}
            const current = index>=requestStart;
            const actionsEnabled = enabled&&!state.busy&&!state.pending&&!session.loading;
            const canAct = current&&actionsEnabled;
            const visible=!['step','error','workspace','progress'].includes(entry.event);
            const choice=modeChoices.get(index);
            const resolvedScope=choice&&!choice.selected&&(choice.cubeIds
              ?{cubeIds:choice.cubeIds,label:'本次已确定的数据'}
              :choiceScope(choice.text,records,choices,session.workspace?.cube_id));
            const scope=choice?.selected?{label:'该次选择范围',cubeIds:[],memberCount:choice.memberCount}
              :resolvedScope?{...resolvedScope,memberCount:resolvedScope.cubeIds.length||undefined}
                :{label:'尚未选择',cubeIds:[],memberCount:undefined};
            const outcome = entryBusiness(state.entries,state.entries.indexOf(entry));
            const actualText = entry.event==='done'&&outcome.hasTask?'超像素任务已受理，请查看任务卡片中的实时状态。':entry.event === 'done' && outcome.hasBatch
              ? outcome.batch ? batchExplanation(outcome.batch) : '本轮批量结果无法核验，未开启批量操作。' : entryText(entry);
            const draftContent = inference
              ? <InferenceDraftCard card={inference} active={currentDraft} canAct={currentDraft&&actionsEnabled} send={sendAction}/>
              : card ? <DraftCard card={card} details={readableText(actualText, choices, records)} active={currentDraft}
                    canAct={currentDraft&&actionsEnabled} send={sendAction} onViewer={onViewer} onEdit={()=>editDraft('把实验方案改为')}
                    onPreprocess={() => setEditorKind('classification')}/> : null;
            return [visible&&<li key={`message:${index}`} data-event={entry.event}
              data-draft={draftContent?(currentDraft?(ready?'ready':'incomplete'):'history'):undefined}
            className={`agent-msg ${entry.event === 'user' ? 'agent-msg-user' : 'agent-msg-ai'}`}>
            <span className="agent-avatar" aria-hidden="true">{entry.event === 'user' ? '我' : 'AI'}</span>
            <div className="agent-bubble">
              {entry.event !== 'user' && (!draftContent||currentDraft) && <div className="agent-name">{draftContent
                ? draftTitle+(inference && inference.editable !== true ? ' · 只读记录' : ready?' · 待确认':' · 待补充')
                :study?'寻优方案 · 待确认':agentName(entry.event,outcome.label)}</div>}
              <div className="agent-text">
                {entry.event === 'plan' && (!state.pending || !('plan_id' in state.pending) || state.pending.plan_id !== entry.data.plan_id)
                  ? <PlanCard plan={entry.data} decision={entry.decision} readOnly /> : entry.event === 'user' ? entryText(entry)
                    : study ? <section className="draft-review">
                      <p className="draft-todo">{String(study.study_overview)}</p>
                      {study.study_fold_note&&<p>{String(study.study_fold_note)}</p>}
                      {study.study_sampling&&<p>{String(study.study_sampling)}</p>}
                      <details className="draft-details"><summary>查看寻优配置与评价口径</summary>
                        <p>{readableText(actualText,choices,records)}</p></details>
                      {studyIndex===latestStudyPreview&&(current||retained)&&<div className="work-actions"><button className="draft-primary" disabled={!actionsEnabled||typeof study.study_preview_id!=='string'}
                        onClick={()=>typeof study.study_preview_id==='string'&&sendAction({kind:'study_confirm',study_preview_id:study.study_preview_id})}>{String(study.study_confirm)}</button>
                        <button disabled={!actionsEnabled} onClick={()=>sendAction({kind:'study_switch_target',evaluation_target:'sample',study_preview_id:typeof study.study_preview_id==='string'?study.study_preview_id:undefined})}>改为实物评分（需已声明定义）</button>
                        <button disabled={!actionsEnabled} onClick={()=>sendAction({kind:'study_switch_target',evaluation_target:'pixel',study_preview_id:typeof study.study_preview_id==='string'?study.study_preview_id:undefined})}>改为观测评分</button></div>}
                    </section>
                    : draftContent ? currentDraft ? draftContent : <details className="draft-history">
                      <summary>{draftTitle} · 修订 {String(revision)}</summary>{draftContent}</details>
                    : <>{readableText(actualText, choices, records)}
                      {readableText(actualText, choices, records) !== actualText && <details className="assistant-references">
                        <summary>查看完整引用</summary><p>{actualText}</p>
                      </details>}</>}
              </div>
              {entry.event === 'done' && entry.data.data_intake && <DataIntakeCard key={entry.data.data_intake.id} card={entry.data.data_intake}
                projectId={session.active?.project_id === session.projectId ? session.projectId : undefined}
                projectName={session.active?.project_id === session.projectId ? currentProjectName(session) : undefined}
                active={index === latestIntake} enabled={enabled && !state.busy && !session.loading}
                send={sendAction} edit={editDraft} />}
              {preview&&<div className="work-actions">{Object.entries(pairingSections).map(([key,title])=>
                <button key={key} onClick={()=>onViewer({kind:'pairing',previewId:preview,section:key as keyof typeof pairingSections})}>{title}</button>)}</div>}
            </div>
          </li>,entry.event==='step'&&entry.data.status==='ok'&&entry.data.tool==='annotations.open'&&typeof entry.data.result_summary.cube_id==='string'&&
            <li key={`annotation-open:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble"><p>选择物体轮廓后，一键确认类别。</p>
              <button disabled={!enabled||state.busy||session.loading} onClick={()=>void session.openAnnotation([String(entry.data.result_summary.cube_id)], entry.data.result_summary.annotation_method==='superpixels'?'superpixels':'sam')}>进入{entry.data.result_summary.annotation_method==='superpixels'?'超像素':'SAM 智能选物'}标注</button>
            </div></li>,entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.view_kind==='string'&&
            <li key={`result:${index}`} className="agent-msg agent-msg-ai" data-event="local-result"><ResultCard summary={entry.data.result_summary}/></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.experiment_task_id==='string'&&session.active&&
              !state.entries.slice(0,index).some(old=>old.event==='step'&&old.data.result_summary.experiment_task_id===entry.data.result_summary.experiment_task_id)&&
              <li key={`experiment:${entry.data.result_summary.experiment_task_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <ExperimentTaskCard taskId={entry.data.result_summary.experiment_task_id} sessionId={session.active.id} enabled={enabled} onInfer={prepareInference} onAction={sendAction} onHistory={onHistory} onInferenceView={showInference} onStatus={onTaskStatus}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&entry.data.result_summary.status==='succeeded'&&
              typeof entry.data.result_summary.archived_experiment_id==='string'&&session.active&&
              (!['experiments.sample_evaluation_update','experiments.sample_evaluation_form'].includes(entry.data.tool) ||
                !state.entries.slice(0,index).some(previous=>previous.event==='step'&&previous.data.status==='ok'&&
                  previous.data.result_summary.archived_experiment_id===entry.data.result_summary.archived_experiment_id))&&
              <li key={`archived-experiment:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <ExperimentResults sessionId={session.active.id} experimentId={entry.data.result_summary.archived_experiment_id} openSampleForm={entry.data.tool==='experiments.sample_evaluation_get'} enabled={enabled} onInfer={prepareInference} onAction={sendAction} onInferenceView={showInference}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.study_id==='string'&&session.active&&
              !state.entries.slice(0,index).some(old=>old.event==='step'&&old.data.result_summary.study_id===entry.data.result_summary.study_id)&&
              <li key={`study:${entry.data.result_summary.study_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <StudyCard sessionId={session.active.id} id={entry.data.result_summary.study_id} enabled={enabled&&!state.busy&&!state.pending} send={sendAction} onView={result=>onViewer({kind:'study',result})} onStatus={onTaskStatus}/>
              </div></li>,
            entry.event==='step'&&entry.data.result_summary.foreground_probe===true&&session.active&&
              !state.entries.slice(index+1).some(next=>next.event==='step'&&next.data.result_summary.foreground_probe===true)&&
              <li key={`probe:${index}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <ForegroundProbeCard key={`${index}:${requestStart}`} sessionId={session.active.id} enabled={enabled} canAct={canAct} send={sendAction}/>
              </div></li>,
            entry.event==='step'&&entry.data.status==='ok'&&typeof entry.data.result_summary.inference_run_id==='string'&&
              typeof entry.data.result_summary.model_id==='string'&&session.active&&
              !state.entries.slice(0,index).some(old=>old.event==='step'&&old.data.result_summary.inference_run_id===entry.data.result_summary.inference_run_id)&&
              <li key={`inference:${entry.data.result_summary.inference_run_id}`} className="agent-msg agent-msg-ai"><div className="agent-bubble">
                <InferenceTaskCard sessionId={session.active.id} modelId={entry.data.result_summary.model_id} runId={entry.data.result_summary.inference_run_id} enabled={enabled} onView={showInference}/>
              </div></li>,
            choice&&<li key={`choice:${index}`} className="agent-msg agent-msg-ai" data-event="annotation-choice">
            <span className="agent-avatar" aria-hidden="true">AI</span>
            <div className="agent-bubble"><section aria-label="开始人工点选标注" className="batch-prepare-card">
              <p>选择 SAM 智能选物，或使用超像素点选。范围：{scope.cubeIds.length||choice.selected?scope.label:'尚未选择'}{scope.memberCount!==undefined&&`，共 ${scope.memberCount} 张`}。</p>
              {choice.selected?<p>已选择{choice.selected==='per_image'?'逐张生成':'提前生成全部'}。</p>:!scope.cubeIds.length?
                choice.active?<form className="annotation-range-choice" onSubmit={event=>{
                  event.preventDefault();
                  const input=event.currentTarget.elements.namedItem('annotation-range') as HTMLInputElement;
                  const mode=((event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement|null)?.value;
                  const range=choiceScope(input.value,records,choices,session.workspace?.cube_id,true);
                  if(!range?.cubeIds.length){input.setCustomValidity('请选择全部已导入数据，或填写有效范围，例如 D1–D5');input.reportValidity();return;}
                  if(mode==='per_image'||mode==='all')void session.startAnnotation(mode,range.cubeIds);
                  if(mode==='sam')void session.openAnnotation(range.cubeIds, 'sam');
                }}>
                  <p>先选择标注范围，再选择标注方式：</p>
                  <label>数据范围<input name="annotation-range" aria-label="标注数据范围" required placeholder="全部已导入数据或 D1–D5"
                    disabled={!enabled||state.busy||!!state.pending} onInput={event=>event.currentTarget.setCustomValidity('')}/></label>
                  <button type="button" disabled={!enabled||state.busy||!!state.pending||!records.length} onClick={event=>{
                    const input=event.currentTarget.form?.elements.namedItem('annotation-range') as HTMLInputElement|null;
                    if(input){input.value='全部已导入数据';input.setCustomValidity('');input.focus();}
                  }}>全部已导入数据（{records.length} 张）</button>
                  <button type="submit" name="annotation-mode" value="sam" disabled={!enabled||state.busy||!!state.pending||!records.length}>SAM 智能选物（推荐）</button>
                  <button type="submit" name="annotation-mode" value="per_image" disabled={!enabled||state.busy||!!state.pending||!records.length}>逐张生成超像素</button>
                  <button type="submit" name="annotation-mode" value="all" disabled={!enabled||state.busy||!!state.pending||!records.length}>提前生成全部</button>
                </form>:<p>本轮未选择范围，可在后续对话中继续。</p>:<>
                <p>请选择标注方式：</p>
                <button disabled={!choice.active||!enabled||state.busy||!!state.pending||!scope.cubeIds.length}
                  onClick={()=>void session.openAnnotation(scope.cubeIds, 'sam')}>SAM 智能选物（推荐）</button>
                <button disabled={!choice.active||!enabled||state.busy||!!state.pending||!scope.cubeIds.length}
                  onClick={()=>void session.startAnnotation('per_image',scope.cubeIds)}>逐张生成超像素</button>
                <button disabled={!choice.active||!enabled||state.busy||!!state.pending||!scope.cubeIds.length}
                  onClick={()=>void session.startAnnotation('all',scope.cubeIds)}>提前生成全部</button>
              </>}
            </section></div>
          </li>,...(tasks.get(index)??[]).map(card=><li key={`task:${card.taskId}`} className="agent-msg agent-msg-ai" data-event="annotation-task">
            <span className="agent-avatar" aria-hidden="true">AI</span>
            <div className="agent-bubble"><AsyncPrepareCard card={card} bootId={session.bootId}
              actionsDisabled={state.busy||!!state.pending||session.loading}
              disabled={!enabled||!session.taskActive(card)} onOpen={result=>session.openTask(card,result)}
              onRetry={(id,requestId,mode)=>session.retriedTask(card,id,requestId,mode)}/></div>
          </li>),...legacy.filter(item=>item.anchor===index).map(({card})=><li key={card.key} className="agent-msg agent-msg-ai" data-event="annotation-batch">
            <span className="agent-avatar" aria-hidden="true">AI</span><div className="agent-bubble">
              <BatchPrepareCard result={card.result}
                disabled={!enabled || state.busy || !session.isBatchActive(card)}
                onOpen={() => session.openBatch(card)} onRetry={() => session.retryBatch(card)} />

            </div>
          </li>)];})}
        </ol>
        {splitReady && !state.busy && !state.pending && <div>
          <button type="button" disabled={!enabled || session.loading} onClick={() => sendAction({kind:'split_action',action:'view',split_id:splitId})}>查看逐图明细</button>
          <button type="button" disabled={!enabled || session.loading} onClick={() => sendAction({kind:'split_action',action:'confirm',split_id:splitId})}>确认保存划分</button>
        </div>}
        {splitCommand && !state.busy && !state.pending && <button type="button" disabled={!enabled || session.loading}
          onClick={() => splitCommand==='确认执行'
            ? typeof baselineRevision==='number' && sendAction({kind:'experiment_confirm',revision:baselineRevision})
            : sendAction({kind:'split_action',action:'baseline',split_id:splitId})}>{splitCommand}</button>}
        {pairingReady && !state.busy && !state.pending && <div className="assistant-input-paths">
          <button type="button" disabled={!enabled || session.loading} onClick={() => sendAction({kind:'pairing_action',action:'approve'})}>按这个关系检查</button>
          <button type="button" disabled={!enabled || session.loading} onClick={() => sendAction({kind:'pairing_action',action:'edit'})}>调整目录用途</button>
        </div>}
        {pairedTraining && !state.busy && !state.pending && <button type="button" disabled={!enabled || session.loading}
          onClick={() => sendAction({kind:'pairing_action',action:'train',preview_id:pairedPreviewId})}>用本次配对结果新建训练方案</button>}
        {centerCommand && !state.busy && !state.pending && <button type="button" disabled={!enabled || session.loading}
          onClick={() => sendAction({kind:'center_action',action:centerCommand.startsWith('核验')?'verify':'train',preview_id:centerPreviewId})}>{centerCommand}</button>}
        {logs.length > 0 && <details className="assistant-logs" aria-label="执行日志">
          <summary>执行日志（{logs.length}）</summary>
          <ol>{logs.map((entry, index) => {
            if (entry.event !== 'step') return null;
            const {tool, result_summary: summary} = entry.data;
            const inspection = entry.data.status === 'ok' && tool === 'experiments.input_inspect' && summary.available === false
              ? '输入未识别' : entry.data.status === 'ok' && tool === 'experiments.draft_get' && summary.status === 'needs_input'
              ? '草稿待补充' : null;
            return <li key={index} className="agent-tool" data-event="step">
            <span className="agent-tool-name">{entry.data.tool}</span>
            <span className="agent-tool-detail">{scalarText(entry.data.result_summary) || '—'}</span>
            <span className={`agent-tool-status ${(!inspection && (entry.data.tool === 'annotations.prepare_batch'
              ? entry.data.status === 'ok' && parseBatchSummary(entry.data.result_summary)?.status === 'ready'
              : entry.data.status === 'ok' && (!['preprocess.run_batch','preprocess.draft_execute'].includes(entry.data.tool) || preprocessingBusiness(entry.data.result_summary).complete))) ? 'is-ok' : 'is-other'}`}>
              {inspection ?? (entry.data.tool === 'annotations.prepare_batch'
                ? entry.data.status === 'ok' && entry.data.result_summary.status === 'accepted' ? '已受理' : batchBusinessLabel(entry.data.status === 'ok' ? parseBatchSummary(entry.data.result_summary) : null)
                : entry.data.status === 'ok' ? ['preprocess.run_batch','preprocess.draft_execute'].includes(entry.data.tool)?preprocessingBusiness(entry.data.result_summary).label:'✓ 完成' : entry.data.status)}
            </span>
          </li>})}</ol>
        </details>}
      </>;
    })()}
    {state.pending && <div className="agent-pending">{'plan_id' in state.pending
      ? <PlanCard key={state.pending.plan_id} plan={state.pending} disabled={!enabled || state.busy}
        onAction={async decision => { if (state.pending && 'plan_id' in state.pending) await request({ plan_id: state.pending.plan_id, ...decision }); }} />
      : renderCheck({ pending: state.pending, busy: state.busy })}</div>}
    {state.pending && <p className="assistant-hint">也可以直接回复“批准执行”“确认保存”或“拒绝”，继续用对话操作。</p>}
    <RequestStatus session={session}/>
    {state.error && <p role="alert" className="agent-error">{state.error}</p>}
    {pickerError && <p role="alert" className="agent-error">{pickerError}</p>}
    </div>
    <form onSubmit={event => { event.preventDefault(); if(state.pending) void request({ content }); else void csvWorkflow.submit(); }}>
      <p className="assistant-hint">当前输入用途：{csvWorkflow.mode==='chat'?'普通对话／历史实验':csvWorkflow.mode==='modeling'?'所选 CSV 的分类／回归建模配置':csvWorkflow.mode==='csv'?'所选 CSV 的有序预处理配置':'所选已保存标注的光谱提取配置'}。可在右侧切换；切换不会取消或重算任务。</p>
      <p className="assistant-project-destination">当前操作项目：<strong>{currentProjectName(session)}</strong> · 新导入的数据保存在此项目</p>
      <label htmlFor="assistant-message">对话</label>
      <MessageInput id="assistant-message" session={session} inputRef={input}/>
      {!session.canSend&&!state.busy&&session.sendBlockedReason&&<p role="status" className="assistant-hint">{session.sendBlockedReason}</p>}
      {!content.trim()&&!!csvWorkflow.bound?.review.draft?.proposal.length&&!state.busy&&<p className="assistant-hint">请点击上方“接受以上回答与建议”；如仍有缺项，请在此输入补充信息后发送。</p>}
      <div className="assistant-compose-actions">
      <button type="button" disabled={!enabled} onClick={()=>void pickPath(true)}>选择目录</button>
      <button type="button" disabled={!enabled} onClick={()=>void pickPath(false)}>选择文件</button>
      {state.busy?<button type="button" className="agent-stop" disabled={!enabled||session.stopping} onClick={()=>void session.stop()}>{session.stopping?'正在停止…':'停止'}</button>
        :<button type="submit" disabled={!session.canSend || csvWorkflow.busy || !content.trim()} title={session.sendBlockedReason??(!content.trim()?'请输入补充信息，或接受上方参数更新':csvWorkflow.busy?'正在同步当前配置，请稍候':undefined)}>{csvWorkflow.busy?'正在同步配置…':'发送'}</button>}
      </div>
    </form>
  </section>;
}
