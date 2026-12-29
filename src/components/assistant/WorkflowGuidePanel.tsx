import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {objectFor,showInteraction} from './workflow-actions';
import {draftAccess} from './ActiveActionDock';
import {guideCards,inferenceDraft,samplingLabel,samplingExample,guideFill,guideUndo,isManualIntakeReply,regressionGroups,operatorGroups,imagePreviewGuide,experimentGuide,foregroundGuide,spectralPreviewGuide,taskQueryGuide,workflowGuide,type Destination,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';

export function GuideActions({items,disabled,fill,onSampling}:{items:GuideAction[];onSampling?():void;disabled:boolean;fill(prompt:string):void}){
 return <div className="guide-actions">{items.map(item=><button type="button" key={item.label} disabled={disabled} onClick={()=>fill(item.prompt)}><span>{item.label}</span>{item.badge&&<small>{item.badge}</small>}</button>)}
  {onSampling&&<button type="button" disabled={disabled} onClick={()=>fill(samplingExample)}>{samplingLabel}</button>}
 </div>;
}
type GuideProps={onLookup?(query:string):void;onNavigate?(target:Destination):void;session:AssistantSession;tasks?:GuideTaskStatuses;onFill(prompt:string):void;onSampling?(mode?:'resume'):void;samplingHidden?:boolean};

export default function WorkflowGuidePanel({session,tasks,onFill,onNavigate,onSampling,samplingHidden,onLookup}:GuideProps){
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
 const advice=review?.guide==='scope'?'选择本次要处理的图片。已保存的图片会跳过。'
   :review?.guide==='method'?'背景均匀可试单波段阈值，有复杂纹理可试 SAM。'
   :review?.chat_method?'剪边只收缩标注轮廓，细小目标建议先试 0 或 1 像素。'
   :inIntake && review?.kind==='automatic' && review.blocked
   ? '自动标注暂时无法启动。请查看方案中的原因，补充条件后重新预览。'
   : manual ? '直接在对话里编辑区域，核对类别后保存。' : note;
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
 // Keep the guide's close action only when the matching card is outside loaded history.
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
 const regression=train?.task_type==='regression';
 const available=(item:GuideAction)=>item.label==='重采样为等距波长'
   ? projectCsv : !table||!['单像元','空间邻域','区域均值','区域中位数','腐蚀后均值','划分测试集'].includes(item.label);
 const groups=(regression?regressionGroups:operatorGroups).map(({title,actions:items})=><section className="guide-group" key={title}>
  <h4>{title}</h4><GuideActions items={items.filter(available)}
    disabled={disabled||!hasInput} fill={fill}/>
 </section>);
 const examples=actions.filter(item=>!item.destination);
 const shortcuts=<>
   <div className="guide-actions">{actions.filter((item,i)=>item.destination&&actions.findIndex(a=>a.destination===item.destination)===i).map(({label,destination})=>destination&&
     <button type="button" key={label} disabled={disabled} onClick={()=>onNavigate?.(destination)}>
       <span>{destination==='training'?'查看训练方案':destination==='inference'?'查看推理方案':destination==='study'?'查看寻优方案':label}</span>
     </button>)}
     {sampling&&!session.state.pending&&<button type="button" disabled={disabled} onClick={()=>fill(samplingExample)}>{samplingLabel}</button>}
   </div>
   {!!examples.length&&<details><summary>填入示例</summary><GuideActions items={examples} disabled={disabled} fill={fill}/></details>}
 </>;
 if(session.chatScope)return <section className="workflow-guide">
   <h3>如何修正轮廓</h3>
   <p>漏标时选「手绘补标」，沿目标描一圈。边界清晰的物体也可以逐点画多边形。</p>
   <p>可说“橡皮调到 8 像素”修边。删除自动选区时，点中目标后再确认。手画区域可圈选删除。</p>
   <p>修改先写入草稿。请确认修正后的轮廓再保存，批量保存会跳过已有标注。</p>
 </section>;
 return <div className="workflow-guide" data-stage={stage}>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note" role="status">
    <span>已填入输入框，可直接编辑或按回车发送</span>
    {previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}
  </div>}
  {!inIntake&&<p className="guide-note">{regression?'连续目标回归 · PLSR / SVR / 随机森林回归':'支持分类与连续量回归，导入 CSV、NPZ 或 MAT 时可声明任务。'}</p>}
  {!view&&<ol className="guide-progress"  aria-label="工作进度">{steps.map(({label,status})=><li key={label} data-status={status}
    aria-current={status==='current'?'step':undefined}><span aria-hidden="true">{status==='done'?'✓':status==='current'?'●':'○'}</span>{label}</li>)}</ol>}
  <section className="guide-priority"><h3>下一步建议</h3><p className="guide-note">{advice}</p>
    {inIntake?<details key={intake.id+intake.stage} className="guide-shortcuts"><summary>快捷操作</summary>{shortcuts}</details>:shortcuts}
  </section>
  {!!pending.length&&<section className="guide-pending"><h3>本对话进行中的方案与任务</h3>
    {pending.map(({label,buttons},index)=><div key={index+label}><span>{label}</span>
      {buttons&&<span>{buttons.map(({text,click})=><button key={text} type="button" disabled={disabled} onClick={click}>{text}</button>)}</span>}
    </div>)}
  </section>}
  {editing&&<details className="guide-operators"><summary>当前阶段可用算子与模型 · 填入示例</summary>{groups}</details>}
  {onLookup?<div className="guide-actions">
    <button type="button" onClick={()=>onLookup('')}>全部已支持算子与模型速查</button>
    <button type="button" onClick={()=>onLookup(editing?'分类与回归':table?'光谱预处理':'取谱与采样')}>查看{editing?'分类与回归':table?'光谱预处理':'取谱与采样'}</button>
  </div>:null}
  <details className="guide-operators"><summary>{onLookup?'场景说明与对话示例':'全部已支持算子与模型速查'}</summary>
    <section className="guide-group"><h4>训练方案、划分与寻优候选</h4>
      {experimentGuide.map(note=><p key={note} className="guide-note">{note}</p>)}
    </section>
    <section className="guide-group"><h4>任务进度与断线核实</h4>
      {taskQueryGuide.map(note=><p key={note} className="guide-note">{note}</p>)}
    </section>
    <section className="guide-group"><h4>ENVI 分类推理 · 前景试算与整批采用</h4>
      {foregroundGuide.map(note=><p key={note} className="guide-note">{note}</p>)}
    </section>
    <section className="guide-group"><h4>工作台单图 · 预处理试算与配方草稿</h4>
      {imagePreviewGuide.map(note=><p key={note} className="guide-note">{note}</p>)}
    </section>
    <section className="guide-group"><h4>训练方案与项目 CSV · 预处理试算与采用</h4>
      {spectralPreviewGuide.map(note=><p key={note} className="guide-note">{note}</p>)}
    </section>
    <section className="guide-group"><h4>SAM 自动标注</h4>
      <p className="guide-note">需要已授权的原图和本地 SAM 权重。有原始轮廓时可只读比较内缩 0–10 像素、最小面积 4–10000 平方像素，每次最多 3 张图、4 个方案。</p>
      <p className="guide-note">可以说“把 SAM 的 B 带入已选图片，先看方案”。正式处理需核对类别、范围并单独确认。改密度需新搜索，可用 8、16、24、48、64。可直接询问进度、停止或重试失败项。</p>
    </section>
    {onLookup?null:editing ? [...operatorGroups, ...regressionGroups.slice(3)].map(group=>
      <section className="guide-group" key={group.title}><h4>{group.title}</h4>
        <p className="guide-note">{group.actions.filter(available).map(item=>item.label).join('、')}</p>
      </section>) :
      <><p className="guide-note">{hasInput?'点击即可填入输入框，直接编辑或续改方案。':'导入数据或建立训练方案后可填入示例。'}</p>{groups}</>}
  </details>
 </div>;
}
