import {useEffect,useState} from 'react';
import useProjectResults from '../project-results/useProjectResults';
import {canPrepareCsv,objectFor,showInteraction} from './workflow-actions';
import {statusNames,type ProjectResultPage,type ResultRef} from '../project-results/api';
import {readImageSummaries,trainingImages,savedAnnotation} from './TrainingSelection';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import type { AssistantSession } from './useSession';
import { currentProjectName } from './SessionScope';
import SidebarIcon from './SidebarIcon';

export type ReviewKind='training'|'inference'|'study';
const reviewNames={training:'查看训练方案',inference:'查看推理方案',study:'查看寻优方案'};

export function reviewLinks(session:AssistantSession){
  const {active,activeSessionId,projectId}=session;
  if(!active||active.project_id!==projectId||active.id!==activeSessionId)return [];
  const state=active.workflow_state,view=active.workflow_actions;
  const train=state?.training_draft,infer=state?.inference,study=state?.study;
  const links:ReviewKind[]=[];
  function available(kind:ReviewKind,revision:number,ref?:string){
    if(!view)return true;
    const row=objectFor(view,kind,'draft',revision,ref);
    return showInteraction(row,'edit')||showInteraction(row,'confirm');
  }
  if(study?.preview_pending&&train?.run_status==='idle'&&available('study',train.revision,study.study_id))links.push('study');
  if(infer?.active&&infer.run_status==='idle'&&available('inference',infer.revision))links.push('inference');
  if(train?.active&&train.run_status==='idle'&&available('training',train.revision))links.push('training');
  return links;
}

type Props={
  onReview(kind:ReviewKind):void;
  session:AssistantSession; pickerId:string; conversationTitle?:string;
  onImport():void; onImportFile():void; onData():void; onTables():void;
  onResult(result:ResultRef|null):void; onSelectTraining():void; onContinue():void;
};
type Inventory={tables:SpectralTable[];saved:number;trainable:boolean;unfinished:number};
export function nextStep(props:Props, inventory:Inventory, page:ProjectResultPage){
  const {session,onData,onResult,onContinue,onTables,onSelectTraining}=props;
  const {tables,saved,trainable,unfinished}=inventory;
  const running=page.items.find(row=>['registered','running','queued'].includes(row.status));
  const prediction=page.items.find(row=>row.kind==='inference'&&row.status==='succeeded');
  const models=page.items.filter(row=>row.kind==='experiment'&&row.status==='succeeded');
  const open=(item?:ResultRef)=>()=>onResult(item?{kind:item.kind,id:item.id}:null);
  const annotate=()=>session.openAnnotationOverview?.();
  const review=reviewLinks(session)[0];
  const total=session.records.length;
  const step=(label:string,click?:()=>void,note='')=>({label,click,note});
  if(page.counts.active){
    const only=page.counts.active===1?(page.single_active??running):undefined;
    return step('查看任务进度',open(only),only&&running?[running.name,statusNames[running.status]].join(' · '):page.counts.active+' 项进行中');
  }
  if(session.content||session.pendingAttachments.length)return step('继续编辑',onContinue);
  if(review)return step(reviewNames[review],()=>props.onReview(review));
  if(unfinished)return step(saved?'继续标注':'开始标注',annotate,'已保存 '+saved+' / '+total+' 张');
  // Compare recorded import and result times only when both are available.
  const last=page.items.find(row=>row.status==='succeeded');
  if(!last&&page.counts.succeeded&&tables.length)return step('查看项目光谱表',onTables);
  const recent=last?tables.filter(t=>Date.parse(t.created_at)>Date.parse(last.created_at)):tables;
  if(!recent.length){
    if(prediction)return step('查看预测结果',open(prediction),'可查看明细或导出结果');
    if(models.length)return (page.model_count??models.length)===1
      ?step('查看归档模型',open(models[0]),models[0].name)
      :step('选择归档模型',open(),'在项目结果中选择模型');
  }
  if(trainable&&!recent.length)return step('配置训练方案',onSelectTraining,'已保存 '+saved+' 张');
  if(recent.length===1){
    const [table]=recent;
    if(table.has_target&&!canPrepareCsv(session.active?.workflow_actions))return step('查看项目光谱表',onTables);
    if(table.storage_kind==='csv_v3')return table.has_target
      ?step('用此表配置训练',()=>void session.sendAction({kind:'csv_start_training',table_id:table.id}),table.name)
      :step('用此表预测',()=>void session.sendAction({kind:'inference_from_csv',table_id:table.id}),table.name+' · 无目标值');
  }
  if(tables.length)return step('查看项目光谱表',onTables);
  if(total)return step('查看项目数据',onData,'已保存 '+saved+' / '+total+' 张');
  return step('导入数据');
}

function WelcomeAction(props:Props){
  const {session,pickerId}=props;
  const {projectId,records,catalogPhase}=session;
  const results=useProjectResults(projectId,true,session.generation,{limit:50});
  const [inventory,setInventory]=useState<Inventory|null>();
  const [retry,reload]=useState(0);
  const count=session.projects.find(p=>p.id===projectId)?.table_count;
  useEffect(()=>{
    setInventory(undefined);
    if(catalogPhase!=='ready')return;
    const controller=new AbortController();
    const {signal}=controller;
    Promise.all([readImageSummaries(records,signal),count===0?{tables:[]}:spectralTables.call<{tables:SpectralTable[]}>('list')])
      .then(([rows,{tables}])=>{
        if(signal.aborted)return;
        const images=trainingImages(records,rows);
        const saved=rows.filter(savedAnnotation).length;
        setInventory({saved,tables,trainable:new Set(images.map(i=>i.classId)).size>=2,
          unfinished:rows.filter(row=>row.available&&row.status!=='no_target'&&!savedAnnotation(row)).length});
      }).catch(()=>{if(!signal.aborted)setInventory(null);});
    return ()=>controller.abort();
  },[records,projectId,catalogPhase,count,retry]);
  if(catalogPhase==='error'||results.error||inventory===null)return <p role="alert">项目概况读取失败 <button onClick={()=>{results.refresh();reload(v=>v+1);void session.reloadCatalog();}}>重试</button></p>;
  if(catalogPhase!=='ready'||!inventory||!results.data)return <p role="status">正在读取项目概况…</p>;
  const {label,click,note}=nextStep(props,inventory,results.data);
  return <>
    {note&&<p>{note}</p>}
    <div className="welcome-tasks">
      <button type="button" disabled={!session.canSend} onClick={click} popoverTarget={click?undefined:pickerId}><strong>{label}</strong></button>
      {click&&<button type="button" popoverTarget={pickerId}>更多操作</button>}
    </div>
  </>;
}

export default function ProjectWelcome(props:Props) {
  const {session,pickerId,onImport,onImportFile,conversationTitle,onSelectTraining,onData,onTables,onResult}=props;
  const welcome = conversationTitle === undefined;
  const reviews=reviewLinks(session);
  const reviewButton=(kind:ReviewKind,menu=false)=><button key={kind} type="button"
    popoverTarget={menu?pickerId:undefined} popoverTargetAction={menu?'hide':undefined}
    onClick={()=>props.onReview(kind)}>{reviewNames[kind]}</button>;
  const disabled = !session.canSend || !!session.state.pending || !session.projectId;
  const pickerDisabled = welcome ? disabled : !session.enabled;
  return <header className={welcome ? 'project-welcome' : 'conversation-header'}
    aria-label={welcome ? '开始本项目的对话' : '当前对话：'+conversationTitle}>
    <div className="welcome-brand">
      <img src="/spectrum.svg" width="40" height="32" alt=""/>
      SpectrumAgent
    </div>
    {welcome ? <>
    <h2>今天想分析什么数据？</h2>
    <WelcomeAction {...props}/>
    </> : <><span className="conversation-title" title={conversationTitle}>{conversationTitle}</span>
      {reviews[0]&&reviewButton(reviews[0])}</>}
    <div id={pickerId} popover="auto" className="welcome-sources" role="group" aria-label="选择数据来源">
      <div className="source-heading"><strong>选择数据来源</strong>
        <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" aria-label="关闭"><SidebarIcon name="close"/></button>
      </div>
      {reviews.slice(welcome?0:1).map(kind=>reviewButton(kind,true))}
      <button type="button" disabled={pickerDisabled} popoverTarget={pickerId} popoverTargetAction="hide" onClick={onImport}>选择目录导入数据</button>
      <button type="button" disabled={pickerDisabled} popoverTarget={pickerId} popoverTargetAction="hide" onClick={onImportFile}>
        {welcome ? '选择文件导入（ENVI / CSV / NPZ / MAT）' : '选择文件'}</button>
      <button type="button" disabled={disabled} popoverTarget={pickerId} popoverTargetAction="hide"
        onClick={onData}>查看项目数据 · {currentProjectName(session)}</button>
      <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" onClick={onTables}>项目光谱表</button>
      <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" onClick={()=>onResult(null)}>项目结果与模型</button>
      {!!session.records.length&&session.openAnnotationOverview&&<>
        <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" onClick={()=>session.openAnnotationOverview?.()}>手动标注</button>
        <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" onClick={()=>session.openAnnotationOverview?.(true)}>自动标注</button>
      </>}
      {session.records.some(r=>'workflow_status' in r&&r.workflow_status!=='need_annotation')&&<button type="button" disabled={disabled} popoverTarget={pickerId} popoverTargetAction="hide"
        onClick={onSelectTraining}>选择已标注图片建方案</button>}
      <p>也可把 CSV / ENVI / NPZ / MAT 文件或目录拖入对话区，核对路径后点击发送。</p>
    </div>
  </header>;
}
