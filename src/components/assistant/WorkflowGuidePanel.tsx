import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {objectFor,showInteraction} from './workflow-actions';
import {samplingLabel,guideFill,guideUndo,isManualIntakeReply,regressionGroups,operatorGroups,workflowGuide,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';

export function GuideActions({items,disabled,fill,onSampling}:{items:GuideAction[];onSampling?():void;disabled:boolean;fill(prompt:string):void}){
 return <div className="guide-actions">{items.map(item=><button type="button" key={item.label} disabled={disabled} onClick={()=>fill(item.prompt)}><span>{item.label}</span>{item.badge&&<small>{item.badge}</small>}</button>)}
  {onSampling&&<button type="button" disabled={disabled} onClick={onSampling}>{samplingLabel}</button>}
 </div>;
}
type GuideProps={session:AssistantSession;tasks?:GuideTaskStatuses;onFill(prompt:string):void;onSampling?():void;samplingHidden?:boolean};

export default function WorkflowGuidePanel({session,tasks,onFill,onSampling,samplingHidden}:GuideProps){
 const [lastFill,setLastFill]=useState<GuideFill|null>(null);
 const {stage,steps,actions,note,table,projectCsv}=workflowGuide(session,tasks);
 if(stage==='no_project')return <p className="guide-note">{note}</p>;
 const editing=stage==='training_draft_incomplete'||stage==='training_draft_ready';
 const disabled=!session.canSend||!!session.state.pending&&!session.active?.workflow_actions;
 const hasInput=editing||['archived_result','ready_for_training','study_preview','inference_draft'].includes(stage)
   ||session.records.length>0||session.projects?.some(p=>p.id===session.projectId&&(p.table_count??0)>0);
 const workflow=session.active?.workflow_state;
 const view=session.active?.workflow_actions;
 const workflowStage=workflow?.stage;
 const intake=session.active?.current_intake;
 const inIntake=intake && intake.stage!=='cancelled' &&
   (stage==='awaiting_annotation'||stage==='intake_active'||stage==='ready_for_training') &&
   (!workflowStage||workflowStage==='data_intake');
 const review=session.active?.annotation_card;
 const manual=inIntake && !review && isManualIntakeReply(session.state.entries.at(-1),intake.id);
 const advice=inIntake && review?.kind==='automatic' && review.blocked
   ? '自动标注暂时无法启动。请查看方案中的原因，补充条件后重新预览。'
   : manual ? '进入工作台，选中或绘制区域，核对类别后保存。' : note;
 const sampling=(!view||showInteraction(objectFor(view,'sampling','entry',undefined,'workspace'),'prepare')) &&
   workflowStage!=='sampling_running' && (workflowStage!=='sampling_review'||!!samplingHidden) &&
   session.records.some(r=>'workflow_status' in r && (r.workflow_status==='need_preprocess'||r.workflow_status==='ready')) ? onSampling : undefined;
 const previous=guideUndo(session.content,lastFill);
 const fill=(prompt:string)=>{setLastFill(guideFill(session.content,prompt,lastFill));onFill(prompt);};
 const train=workflow?.training_draft, infer=workflow?.inference, csv=workflow?.csv_import;
 const status=(ready:boolean)=>ready?'待确认':'待补充';
 const pending:{label:string;buttons?:{text:string;click:()=>void}[]}[]=[];
 if(view){
   for(const row of view.objects){
     if(row.kind==='entry'||row.kind==='archive'||row.status==='imported')continue;
     const buttons:{text:string;click:()=>void}[]=[];
     if(row.kind==='draft'&&row.domain==='training'&&train&&row.revision===train.revision){
       if(showInteraction(row,'resume')||showInteraction(row,'edit'))
         buttons.push({text:train.active?'回到编辑':'恢复原训练方案',click:()=>session.sendAction({kind:'experiment_resume',revision:train.revision})});
       if(showInteraction(row,'close'))buttons.push({text:'取消草稿',click:()=>session.sendAction({kind:'experiment_cancel',revision:train.revision})});
     }
     if(row.kind==='draft'&&row.domain==='study'&&workflow?.study?.preview_pending&&row.revision===train?.revision&&showInteraction(row,'close')){
       const id=workflow.study.study_id;
       buttons.push({text:'取消寻优预览',click:()=>session.sendAction({kind:'study_cancel',study_preview_id:id})});
     }
     if(row.kind==='draft'&&row.domain==='inference'&&infer&&row.revision===infer.revision){
       if(showInteraction(row,'edit'))buttons.push({text:'查看推理方案',click:()=>fill('查看推理方案')});
       if(showInteraction(row,'close'))buttons.push({text:'取消推理草稿',click:()=>session.sendAction({kind:'inference_cancel',revision:infer.revision})});
     }
     if(row.domain==='sampling'&&onSampling&&!session.state.pending&&showInteraction(row,'edit'))buttons.push({text:'打开采样卡',click:onSampling});
     if(row.status==='closed'&&!buttons.length)continue;
     pending.push({label:row.label+' · '+row.note,buttons});
   }
 }else{
 if(train&&!train.active&&train.run_status==='idle'&&!train.task_id&&workflow?.study&&!workflow.study.preview_pending
   &&!['queued','running'].includes(workflow.study.status))pending.push({label:`训练 · 修订 ${train.revision} · 已停用`,
   buttons:[{text:'恢复原训练方案',click:()=>session.sendAction({kind:'experiment_resume'})}]});
 if(train?.active&&train.run_status==='idle')pending.push({label:`训练 · 修订 ${train.revision} · ${train.awaiting_edit||train.experiment_id?'已训练，等待修改':status(train.ready)}`,buttons:[
  {text:'回到编辑',click:()=>session.sendAction({kind:'experiment_resume'})},
  {text:'取消',click:()=>session.sendAction({kind:'experiment_cancel'})}]});
 if(workflow?.study?.preview_pending)pending.push({label:'寻优 · 待确认',buttons:[{text:'取消寻优',click:()=>session.sendAction({kind:'study_cancel'})}]});
 if(infer?.active)pending.push({label:`推理 · 修订 ${infer.revision} · ${status(infer.ready)}`,buttons:[
  {text:'查看推理方案',click:()=>fill('查看推理方案')},
  {text:'取消推理草稿',click:()=>session.sendAction({kind:'inference_cancel'})}]});
 if(workflow?.sampling==='review')pending.push({label:'采样 · 待确认',buttons:onSampling?[{text:'打开采样卡',click:onSampling}]:[]});
 if(csv?.pending)pending.push({label:`CSV 导入 · ${status(csv.ready)}`});
 }
 const regression=train?.task_type==='regression';
 const groups=(regression?regressionGroups:operatorGroups).map(({title,actions:items})=><section className="guide-group" key={title}>
  <h4>{title}</h4><GuideActions items={items.filter(item=>item.label==='重采样为等距波长'
    ? projectCsv : !table||!['单像元','空间邻域','区域均值','区域中位数','腐蚀后均值','划分测试集'].includes(item.label))}
    disabled={disabled||!hasInput} fill={fill}/>
 </section>);
 const shortcuts=(!!actions.length||sampling)&&<GuideActions items={actions} disabled={disabled} fill={fill} onSampling={session.state.pending?undefined:sampling}/>;
 return <div className="workflow-guide" data-stage={stage}>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note" role="status">
    <span>已填入输入框，可直接编辑或按回车发送</span>
    {previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}
  </div>}
  {!inIntake&&<p className="guide-note">{regression?'连续目标回归 · PLSR / SVR / 随机森林回归':'支持分类与连续量回归，导入 CSV、NPZ 或 MAT 时可声明任务。'}</p>}
  {!view&&<ol className="guide-progress"  aria-label="工作进度">{steps.map(({label,status})=><li key={label} data-status={status}
    aria-current={status==='current'?'step':undefined}><span aria-hidden="true">{status==='done'?'✓':status==='current'?'●':'○'}</span>{label}</li>)}</ol>}
  <section className="guide-priority"><h3>下一步建议</h3><p className="guide-note">{advice}</p>
    {inIntake && shortcuts ? <details key={intake.id+intake.stage} className="guide-shortcuts"><summary>快捷指令</summary>{shortcuts}</details> : shortcuts}
  </section>
  {!!pending.length&&<section className="guide-pending"><h3>本对话的方案与任务</h3>
    {pending.map(({label,buttons},index)=><div key={index+label}><span>{label}</span>
      {buttons&&<span>{buttons.map(({text,click})=><button key={text} type="button" disabled={disabled} onClick={click}>{text}</button>)}</span>}
    </div>)}
  </section>}
  {editing?<section className="guide-operators" aria-label="当前阶段可用算子与模型"><h3>当前阶段可用算子与模型</h3>{groups}</section>
    :<details className="guide-operators"><summary>全部已支持算子与模型速查</summary><p className="guide-note">{hasInput?'点击即可填入输入框，直接编辑或续改方案。':'导入数据或建立训练方案后可一键填入。'}</p>{groups}</details>}
 </div>;
}
