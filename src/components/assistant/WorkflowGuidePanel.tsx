import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {samplingLabel,guideFill,guideUndo,regressionGroups,operatorGroups,workflowGuide,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';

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
 const disabled=!session.canSend||!!session.state.pending;
 const hasInput=editing||['archived_result','ready_for_training','study_preview','inference_draft'].includes(stage)
   ||session.records.length>0||session.projects?.some(p=>p.id===session.projectId&&(p.table_count??0)>0);
 const workflow=session.active?.workflow_state;
 const workflowStage=workflow?.stage;
 const sampling=workflowStage!=='sampling_running' && (workflowStage!=='sampling_review'||!!samplingHidden) &&
   session.records.some(r=>'workflow_status' in r && (r.workflow_status==='need_preprocess'||r.workflow_status==='ready')) ? onSampling : undefined;
 const previous=guideUndo(session.content,lastFill);
 const fill=(prompt:string)=>{setLastFill(guideFill(session.content,prompt,lastFill));onFill(prompt);};
 const train=workflow?.training_draft, infer=workflow?.inference, csv=workflow?.csv_import;
 const status=(ready:boolean)=>ready?'待确认':'待补充';
 const pending:{label:string;prompt?:string;open?:()=>void}[]=[];
 if(train?.active&&train.run_status==='idle')pending.push({label:`训练 · 修订 ${train.revision} · ${status(train.ready)}`,prompt:'回到训练方案编辑'});
 if(workflow?.study?.preview_pending)pending.push({label:'寻优 · 待确认',prompt:'取消寻优'});
 if(infer?.active)pending.push({label:`推理 · 修订 ${infer.revision} · ${status(infer.ready)}`,prompt:'查看推理方案'});
 if(workflow?.sampling==='review')pending.push({label:'采样 · 待确认',open:onSampling});
 if(csv?.pending)pending.push({label:`CSV 导入 · ${status(csv.ready)}`});
 const regression=train?.task_type==='regression';
 const groups=(regression?regressionGroups:operatorGroups).map(({title,actions:items})=><section className="guide-group" key={title}>
  <h4>{title}</h4><GuideActions items={items.filter(item=>item.label==='重采样为等距波长'
    ? projectCsv : !table||!['空间邻域','划分测试集'].includes(item.label))}
    disabled={disabled||!hasInput} fill={fill}/>
 </section>);
 return <div className="workflow-guide" data-stage={stage}>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note" role="status">
    <span>已填入输入框，可直接编辑或按回车发送</span>
    {previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}
  </div>}
  <p className="guide-note">{regression?'连续目标回归 · PLSR / SVR / 随机森林回归':'支持分类与连续量回归，导入 CSV、NPZ 或 MAT 时可声明任务。'}</p>
  <ol className="guide-progress"  aria-label="工作进度">{steps.map(({label,status})=><li key={label} data-status={status}
    aria-current={status==='current'?'step':undefined}><span aria-hidden="true">{status==='done'?'✓':status==='current'?'●':'○'}</span>{label}</li>)}</ol>
  <section className="guide-priority"><h3>当下优先建议</h3><p className="guide-note">{note}</p>
    {(!!actions.length||sampling)&&<GuideActions items={actions} disabled={disabled} fill={fill} onSampling={sampling}/>}
  </section>
  {!!pending.length&&<section className="guide-pending"><h3>本对话进行中的方案</h3>
    {pending.map(({label,prompt,open})=><div key={label}><span>{label}</span>
      {(prompt||open)&&<button type="button" disabled={disabled} onClick={prompt?()=>fill(prompt):open}>
        {prompt??'打开采样卡'}</button>}
    </div>)}
  </section>}
  {editing?<section className="guide-operators" aria-label="当前阶段可用算子与模型"><h3>当前阶段可用算子与模型</h3>{groups}</section>
    :<details className="guide-operators"><summary>全部已支持算子与模型速查</summary><p className="guide-note">{hasInput?'点击即可填入输入框，直接编辑或续改方案。':'导入数据或建立训练方案后可一键填入。'}</p>{groups}</details>}
 </div>;
}
