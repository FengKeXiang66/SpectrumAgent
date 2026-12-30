import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {objectFor,showInteraction} from './workflow-actions';
import {draftAccess} from './ActiveActionDock';
import {reviewLinks} from './ProjectWelcome';
import {guideCards,inferenceDraft,samplingLabel,samplingExample,guideFill,guideUndo,workflowGuide,type Destination,type GuideFill,type GuideTaskStatuses} from './workflow-guide';

type Props={onNavigate?(target:Destination):void;session:AssistantSession;tasks?:GuideTaskStatuses;
 onFill(prompt:string):void;onSampling?(mode?:'resume'):void;samplingHidden?:boolean};

export default function ContextActions({session,tasks,onFill,onNavigate,onSampling,samplingHidden}:Props){
 const [lastFill,setLastFill]=useState<GuideFill|null>(null);
 const {stage,actions}=workflowGuide(session,tasks);
 if(stage==='no_project'||session.chatScope)return null;
 const disabled=!session.canSend||!!session.state.pending&&!session.active?.workflow_actions;
 const workflow=session.active?.workflow_state;
 const view=session.active?.workflow_actions;
 const workflowStage=workflow?.stage;
 const blocked=session.active?.annotation_card?.blocked;
 const resume=onSampling&&{text:'打开采样卡',click:()=>onSampling('resume')};
 const sampling=(!view||showInteraction(objectFor(view,'sampling','entry',undefined,'workspace'),'prepare')) &&
   workflow?.sampling!=='review'&&
   workflowStage!=='sampling_running' && (workflowStage!=='sampling_review'||!!samplingHidden) &&
   session.records.some(r=>'workflow_status' in r && (r.workflow_status==='need_preprocess'||r.workflow_status==='ready')) ? onSampling : undefined;
 const previous=guideUndo(session.content,lastFill);
 const fill=(example:string)=>{
   const prompt=session.content?session.content+'\n'+example:example;
   setLastFill(guideFill(session.content,prompt,null));onFill(prompt);
 };
 const train=workflow?.training_draft, infer=workflow?.inference, csv=workflow?.csv_import;
 // Keep the fallback close action only when the matching card is outside loaded history.
 const {entries}=session.state;
 const cards=guideCards(entries);
 function summary(index:number){
   const event=entries[index];
   return event?.event==='step'?event.data.result_summary:undefined;
 }
 const inferSummary=summary(cards.latestInferenceDraft);
 const hasTraining=draftAccess(workflow,{train:summary(cards.latestTrainingDraft)},view).current;
 const hasStudy=draftAccess(workflow,{study:summary(cards.latestStudyPreview)},view).current;
 const hasInference=!!inferSummary&&draftAccess(workflow,{infer:inferenceDraft(inferSummary)},view).current;
 const closeTraining=hasTraining||!train?[]:[{text:'关闭训练方案',click:()=>session.sendAction({kind:'experiment_cancel',revision:train.revision})}];
 const closeStudy=hasStudy?[]:[{text:'关闭寻优方案',click:()=>session.sendAction({kind:'study_cancel',study_preview_id:workflow?.study?.study_id})}];
 const closeInference=hasInference||!infer?[]:[{text:'关闭推理方案',click:()=>session.sendAction({kind:'inference_cancel',revision:infer.revision})}];
 const status=(ready:boolean)=>ready?'待确认':'待补充';
 const pending:{label:string;buttons?:{text:string;click:()=>void}[]}[]=[];
 if(view){
   for(const row of view.objects){
     if(row.kind==='entry'||row.kind==='archive'||row.status==='imported')continue;
     const buttons:{text:string;click:()=>void}[]=[];
     if(row.kind==='draft'&&row.domain==='training'&&train&&row.revision===train.revision){
       if(showInteraction(row,'resume')||showInteraction(row,'edit'))
         buttons.push({text:train.active?'继续编辑训练方案':'恢复编辑原训练方案',click:()=>session.sendAction({kind:'experiment_resume',revision:train.revision})});
       if(showInteraction(row,'close'))buttons.push(...closeTraining);
     }
     if(row.kind==='draft'&&row.domain==='study'&&workflow?.study?.preview_pending&&row.revision===train?.revision&&showInteraction(row,'close')){
       if(row.reference===workflow.study.study_id)buttons.push(...closeStudy);
     }
     if(row.kind==='draft'&&row.domain==='inference'&&infer&&row.revision===infer.revision){
       if(showInteraction(row,'close'))buttons.push(...closeInference);
     }
     if(row.domain==='sampling'&&resume&&!session.state.pending&&showInteraction(row,'edit'))buttons.push(resume);
     if(row.status==='closed'&&!buttons.length)continue;
     pending.push({label:row.label+' · '+row.note,buttons});
   }
 }else{
 if(train&&!train.active&&train.run_status==='idle'&&!train.task_id&&workflow?.study&&!workflow.study.preview_pending
   &&!['queued','running'].includes(workflow.study.status))pending.push({label:`训练 · 修订 ${train.revision} · 已停用`,
   buttons:[{text:'恢复编辑原训练方案',click:()=>session.sendAction({kind:'experiment_resume',revision:train.revision})}]});
 if(train?.active&&train.run_status==='idle')pending.push({label:`训练 · 修订 ${train.revision} · ${train.awaiting_edit||train.experiment_id?'已训练，等待修改':status(train.ready)}`,buttons:[
  {text:'继续编辑训练方案',click:()=>session.sendAction({kind:'experiment_resume',revision:train.revision})},
  ...closeTraining]});
 if(workflow?.study?.preview_pending)pending.push({label:'寻优 · 待确认',buttons:closeStudy});
 if(infer?.active)pending.push({label:`推理 · 修订 ${infer.revision} · ${status(infer.ready)}`,buttons:closeInference});
 if(workflow?.sampling==='review')pending.push({label:'采样 · 待确认',buttons:resume?[resume]:[]});
 if(csv?.pending)pending.push({label:`CSV 导入 · ${status(csv.ready)}`});
 }

 const links=actions.filter((item,i)=>item.destination&&(!blocked||item.destination!=='auto')&&
   actions.findIndex(a=>a.destination===item.destination)===i);
 for(const kind of reviewLinks(session))if(!links.some(l=>l.destination===kind))
   links.push({label:'查看方案',destination:kind,prompt:''});
 return <section className="workflow-guide" data-stage={stage}>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note" role="status">
    <span>已填入输入框，可直接编辑或按回车发送</span>
    {previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}
  </div>}
  {session.state.pending&&<p>请先在对话区批准或拒绝确认卡。</p>}
  {blocked&&<p>自动标注暂时无法启动，请核对标注卡。</p>}
  {!!pending.length&&<section className="guide-pending"><h3>本对话进行中的方案与任务</h3>
    {pending.map(({label,buttons},index)=><div key={index+label}><span>{label}</span>
      {buttons&&<span>{buttons.map(({text,click})=><button key={text} type="button" disabled={disabled} onClick={click}>{text}</button>)}</span>}
    </div>)}
  </section>}

  <details className="guide-shortcuts" open={!session.active?.current_intake}><summary>相关操作</summary>
   <div className="guide-actions">{links.map(({label,destination})=>destination&&
     <button type="button" key={destination} disabled={disabled} onClick={()=>onNavigate?.(destination)}>
       <span>{destination==='training'?'查看训练方案':destination==='inference'?'查看推理方案':destination==='study'?'查看寻优方案':label}</span>
     </button>)}
     {sampling&&!session.state.pending&&<button type="button" disabled={disabled} onClick={()=>fill(samplingExample)}>{samplingLabel}</button>}
   </div>
  </details>
 </section>;
}
