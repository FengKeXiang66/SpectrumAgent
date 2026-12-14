import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {samplingLabel,guideFill,guideUndo,regressionGroups,operatorGroups,workflowGuide,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';

export function GuideActions({items,disabled,fill}:{items:GuideAction[];disabled:boolean;fill(prompt:string):void}){
 return <div className="guide-actions">{items.map(item=><button type="button" key={item.label} disabled={disabled} onClick={()=>fill(item.prompt)}><span>{item.label}</span>{item.badge&&<small>{item.badge}</small>}</button>)}</div>;
}
type GuideProps={session:AssistantSession;tasks?:GuideTaskStatuses;onFill(prompt:string):void;onSampling?():void};

export default function WorkflowGuidePanel({session,tasks,onFill,onSampling}:GuideProps){
 const [lastFill,setLastFill]=useState<GuideFill|null>(null);
 const {stage,steps,actions,note,table,projectCsv}=workflowGuide(session,tasks);
 if(stage==='no_project')return <p className="guide-note">{note}</p>;
 const editing=stage==='training_draft_incomplete'||stage==='training_draft_ready';
 const disabled=!session.canSend||!!session.state.pending;
 const previous=guideUndo(session.content,lastFill);
 const fill=(prompt:string)=>{setLastFill(guideFill(session.content,prompt,lastFill));onFill(prompt);};
 const regression=session.active?.workflow_state?.training_draft?.task_type==='regression';
 const groups=(regression?regressionGroups:operatorGroups).map(({title,actions:items})=><section className="guide-group" key={title}>
  <h4>{title}</h4><GuideActions items={items.filter(item=>item.label==='重采样为等距波长'
    ? projectCsv : !table||!['空间邻域','划分测试集'].includes(item.label))}
    disabled={disabled||!editing} fill={fill}/>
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
    {!!actions.length&&<GuideActions items={actions} disabled={disabled} fill={fill}/>}
    {stage==='ready_for_training'&&actions.some(a=>a.label==='用当前已保存标注建立分类训练方案')&&onSampling&&<button className="guide-alternate" type="button" disabled={disabled}
      onClick={onSampling}>{samplingLabel}</button>}
  </section>
  {editing?<section className="guide-operators" aria-label="当前阶段可用算子与模型"><h3>当前阶段可用算子与模型</h3>{groups}</section>
    :<details className="guide-operators"><summary>全部已支持算子与模型速查</summary><p className="guide-note">建立训练方案后可一键填入。</p>{groups}</details>}
 </div>;
}
