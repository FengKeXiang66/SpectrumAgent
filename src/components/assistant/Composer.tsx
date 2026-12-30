import type { RefObject } from 'react';
import { displayName } from '../datasets/types';
import { SCREEN_TITLE, type Screen } from '../../shell/screens';
import type { AssistantSession } from './useSession';
import './assistant.css';
import SessionScope from './SessionScope';
import RequestStatus from './RequestStatus';
import BandValidationCard from './BandValidationCard';
import BandTrialCard, { BandEligibilityChoices } from './BandTrialCard';
import ForegroundLayers from './ForegroundLayers';
import SamTrialCard from './SamTrialCard';
import SpectrumCurves from './SpectrumCurves';
import MessageInput from './MessageInput';

export default function Composer({ session, screen, inputRef, onExpand }: {
  session: AssistantSession; screen: Screen; inputRef: RefObject<HTMLTextAreaElement | null>; onExpand(): void;
}) {
  const { enabled, state, content, selected, workspace } = session;
  const attached=!!session.pendingAttachments?.length;
  const context = selected ? displayName(selected) : workspace.cube_id?.slice(0, 8) ?? '未选择';
  const latest=state.entries.at(-1);
  const tail=latest?.requestId ? state.entries.filter(e=>e.requestId===latest.requestId) :
    state.entries.slice(state.entries.reduce((n,e,i)=>e.event==='user'?i:n,0));
  const step = [...tail].reverse().find(e => e.event === 'step' && (e.data.tool==='annotations.sam_preview' || e.data.tool.startsWith('annotations.band_') || e.data.tool.startsWith('band_trial_') || e.data.tool==='band_validation_start'));
  const sam = step?.event==='step' && step.data.tool==='annotations.sam_preview' ? step.data.result_summary : undefined;
  const validation = step?.event==='step' && step.data.result_summary.validation_id;
  const trial = step?.event==='step' && step.data.result_summary.trial_id;
  const group = step?.event === 'step' && step.data.result_summary.band_group;
  const reply = tail.find(e => e.event === 'done');
  const handoff=tail.some(e=>e.event==='step'&&['workspace.annotation_check','experiments.workspace_training_prepare',
    'experiments.session_summary','workspace.current','experiments.draft_get','experiments.inference_get','annotations.observe'].includes(e.data.tool));
  const clarification=tail.find(e=>e.event==='clarify');
  const automatic = tail.some(e=>e.event==='step' && (e.data.tool.startsWith('automatic.') ||
    e.data.tool==='annotation.review' || e.data.tool==='annotations.observe' &&
      ['progress','results','errors','empty'].includes(String(e.data.result_summary.topic))));
  const failure = tail.find(e=>e.event==='error' && e.data.code.startsWith('BAND_'));
  const samNotice = tail.find(e=>(e.event==='done' || e.event==='clarify') && e.data.topic==='sam_trial');
  const trialNotice = tail.find(e=>(e.event==='done' || e.event==='clarify') && (e.data.topic==='preprocess_trial'||e.data.topic==='foreground_trial'));
  const foreground = tail.find(e=>e.event==='step' && e.data.tool==='experiments.inference_foreground_preview'
    && e.data.status==='ok' && e.data.result_summary.layer);
  const curves = tail.find(e=>e.event==='step' && e.data.tool==='preprocess.preview' && e.data.result_summary.show_curves===true);
  const reminder = tail.find(e=>e.event==='clarify' && e.data.topic==='band_trial');
  const previousBand = reminder && [...state.entries].reverse().find(e=>e.event==='step' &&
    (e.data.tool.startsWith('annotations.band_') || e.data.tool==='band_validation_start'));
  const previousRef = previousBand?.event==='step' && previousBand.data.result_summary.validation_id;
  return <footer className="composer" aria-label="常驻对话条">
    <RequestStatus session={session}/>
    {trialNotice && session.active && <div className="band-dock" role="status">
      <p style={{whiteSpace:'pre-line'}}>{trialNotice.event==='done' ? trialNotice.data.content :
        trialNotice.event==='clarify' ? trialNotice.data.question : null}</p>
      {foreground?.event==='step' && <ForegroundLayers session={session} summary={foreground.data.result_summary}/>}
      {curves?.event==='step' && <SpectrumCurves session={session} summary={curves.data.result_summary}/>}
    </div>}
    {handoff && clarification?.event==='clarify' &&
      <div className="band-dock" role="status" style={{whiteSpace:'pre-line'}}>{clarification.data.question}</div>}
    {reply?.event==='done' && (handoff || reply.data.topic==='task_query' || reply.data.topic==='task_control' || automatic && !samNotice) &&
      <div className="band-dock" role="status" style={{whiteSpace:'pre-line'}}>{reply.data.content}</div>}
    {state.busy && session.bandApplying && <div className="band-dock" role="status">正在处理波段操作，请等待回执。停止回复后请单独核实操作结果。</div>}
    {failure?.event==='error' && <div className="band-dock" role="alert">{failure.data.detail}</div>}
    {!step && samNotice && <div className="band-dock" role="status">
      {samNotice.event==='done' ? samNotice.data.content : samNotice.event==='clarify' ? samNotice.data.question : null}
    </div>}
    {reminder?.event==='clarify' && <div className="band-dock" role="status">{reminder.data.question}
      {typeof previousRef==='string' && <BandValidationCard session={session} reference={previousRef} initial/>}</div>}
    {step && !failure && session.active && <div className="band-dock">
      {sam ? <>
        {reply?.event==='done' && <p>{reply.data.content}</p>}
        {typeof sam.sam_group==='string' && <SamTrialCard session={session} group={sam.sam_group}
          inspected={sam.inspected} key={sam.sam_group} initial={sam.show_image===true}/>}
      </> : typeof validation === 'string'
        ? <>{reply?.event==='done' && <p>{reply.data.content}</p>}
          <BandValidationCard key={validation} session={session} reference={validation} initial/>
          {typeof trial==='string' && <BandTrialCard key={trial} session={session} group={trial} level={step.event==='step' && step.data.result_summary.trial_level}/>}</>
        : typeof group === 'string'
        ? <>
          {step.event==='step' && typeof step.data.result_summary.tradeoff==='string' && <p>{step.data.result_summary.tradeoff}</p>}
          <BandTrialCard key={group} session={session} group={group}
            level={step.event==='step' && step.data.result_summary.evidence} initial/>
        </>
        : reply?.event === 'done' && <details open><summary>波段查询</summary>{reply.data.content}<BandEligibilityChoices session={session}/></details>}
    </div>}
    <form onSubmit={event => { event.preventDefault(); void (session.interrupting ? session.sendInstruction('message') : session.submitComposer(content)); }}
      onKeyDown={event => {
        if (!event.ctrlKey) return;
        if (event.key.toLowerCase() === 'k') event.preventDefault();
      }}>
      <span className="agent-composer-icon" aria-hidden="true">◈</span>
      <span className="composer-context" title={`画布：${context} · 视图「${SCREEN_TITLE[screen]}」`}><SessionScope session={session} compact /> · 画布：{context} · 视图「{SCREEN_TITLE[screen]}」</span>
      <label htmlFor="composer-message">对话</label>
      <MessageInput attached={attached} inputRef={inputRef} id="composer-message" session={session}/>
      <div className="assistant-compose-actions">
      <span className="agent-composer-kb">Shift+Enter 换行</span>
      <button type="button" onClick={onExpand}>{attached?'查看附件（'+session.pendingAttachments.length+'）':'展开助手页'}</button>
      {session.interrupting&&<button type="submit" disabled={!session.interruptReady||!content.trim()}>插话</button>}
      {state.busy?<button type="button" className="agent-stop" disabled={!enabled||session.stopping} onClick={()=>void session.stop()}>{session.stopping?'正在停止回复…':'停止回复'}</button>
        :!session.interrupting&&<button type="submit" disabled={!session.canSend || (!content.trim()&&!attached)}>发送</button>}
      </div>
    </form>
  </footer>;
}
