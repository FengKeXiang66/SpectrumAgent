import {invoke} from '@tauri-apps/api/core';
import {useEffect,useRef,useState} from 'react';
import type {AssistantSession} from '../assistant/useSession';
import RegressionPlanCard from '../assistant/RegressionPlanCard';
import type {RegressionDocument} from '../assistant/regression-plan-form';
import {requestError} from '../assistant/sse';
import {ImpactSummary} from '../preprocess/ImpactSummary';
import {currentWorkspace,type ImpactSummary as Impact} from '../preprocess/current';
import type {ProjectResult} from './api';

type Member = {
  index:number;cube_id:string;original:string;run?:string;role:'train'|'holdout';name?:string;
  state:'reuse'|'compute'|'retry'|'blocked';reason:string;recipe_id?:string;target_id?:string;
  old_value:number;value?:number;recipe_changed?:boolean;definition_changed?:boolean;choices?:string[];
};
type Action='create'|'compute'|'assemble'|'abandon'|'resume_archive'|'select_run';
type Preview = {
  source:string;token:string;revision:number;status:'preview'|'draft'|'assembled';next?:Action;
  members:Member[];batch:number[];conflict:boolean;retry?:boolean;busy?:boolean;reason?:string;
  schema?:string;parameters?:RegressionDocument;history?:{succeeded:number;failed:number}[];
  original_pipeline?:unknown;recipe_changes?:Record<string,unknown>;
};
type Receipt = {request_id:string;action:Action;status:string;revision:number};
type Props = {session:AssistantSession;item:ProjectResult;task?:string;onEdit(cube:string,run:string):void;onAssistant():void};

export default function RebuildPanel({session,item,task,onEdit,onAssistant}:Props){
  const [view,setView]=useState<Preview>(),[impact,setImpact]=useState<{label:string;data:Impact}>();
  const [error,setError]=useState(''),[busy,setBusy]=useState(false),[showForm,setShowForm]=useState(true);
  const [copied,setCopied]=useState(false);
  const serial=useRef(0);
  const active=session.active, sid=active?.id, project=session.projectId, epoch=session.selectionEpoch;
  const current=(id:number)=>id===serial.current&&session.isCurrentEpoch(epoch);
  useEffect(()=>{
    setView(undefined);setImpact(undefined);setError('');setBusy(false);
    return ()=>{serial.current++;};
  },[sid,project,item.id,epoch,active?.selected_cube_id]);
  const archive=item.kind==='experiment'||item.kind==='experiment_task';
  const regression=item.kind==='legacy_model'&&task==='regression';
  const selection={session_id:sid,project_id:project,kind:item.kind,source_id:item.id};
  const run=async(action:Action|'preview',runId?:string)=>{
    if(!sid||!project||busy)return;
    const ticket=++serial.current;
    setBusy(true);setError('');setImpact(undefined);setView(undefined);
    try{
      if(action!=='preview'){
        const request_id=crypto.randomUUID();
        const receipt=await invoke<Receipt>('preprocess_forward',{request:{op:'rebuild',
          body:{...selection,request_id,action,revision:view?.revision,token:view?.token,...(runId?{run_id:runId}:{})}}});
        if(!current(ticket))return;
        if(receipt.request_id!==request_id||receipt.action!==action)throw Error('操作回执与当前请求不一致');
        await session.refreshSession();
        if(current(ticket))void session.refreshSessions().catch(()=>undefined);
        if(!current(ticket))return;
        if(action==='resume_archive'){setCopied(true);return;}
        if(action==='abandon')return;
      }
      const next=await invoke<Preview>('preprocess_forward',{request:{op:'rebuild',
        body:{...selection,request_id:crypto.randomUUID(),action:'preview'}}});
      if(current(ticket)&&next.source===item.id){setView(next);setShowForm(true);}
    }catch(e){if(current(ticket))setError(requestError(e)+' 请重新核对原任务和当前会话。');}
    finally{if(current(ticket))setBusy(false);}
  };
  const explain=async(member:Member,kind:'recipe'|'target')=>{
    const id=kind==='recipe'?member.recipe_id:member.target_id;
    if(!id||!project||!sid)return;
    const ticket=++serial.current;
    setBusy(true);setImpact(undefined);setError('');
    try{
      const data=await currentWorkspace.impact({project_id:project,session_id:sid,id,...(kind==='recipe'?{kind:'recipe' as const}:{kind:'target' as const})});
      if(current(ticket))setImpact({label:'样品 '+(member.index+1)+(kind==='recipe'?' 的配方':' 的目标值'),data});
    }catch(e){if(current(ticket))setError(requestError(e));}
    finally{if(current(ticket))setBusy(false);}
  };
  const workspace=()=>{
    session.setTrainingPicker(true);
    onAssistant();
  };
  const newSession=<button disabled={busy||session.sessionControlsDisabled} onClick={session.startNew}>保留现有工作并另建会话</button>;
  if(!regression&&!archive)return <section>
    <p>{item.kind==='study'?'请回来源对话选择并采用候选，重新审阅后独立确认训练。':
      item.kind==='inference'?'请在助手中重新选择冻结模型、新数据和统计区域。':
      item.kind==='extraction'?'请在助手中重新选择原表或 ROI，核对提取范围。':'请重新选择分类输入和划分。'}仅有摘要时无法还原历史文件。</p>
    <button onClick={onAssistant}>前往助手重新选择</button>
    {item.kind==='legacy_model'&&<button disabled={!session.canSend} onClick={workspace}>选择已标注图片建方案</button>}
  </section>;
  if(!active||active.scope.kind!=='global')return <section><p>需要当前项目的全局会话。</p>{newSession}</section>;
  const disabled=busy||!session.canSend||!!session.state.pending;
  const params=view?.parameters;
  const origin=active.regression_rebuild;
  const assembled=view?.status==='assembled'||(!view&&origin?.source===item.id&&origin.status==='assembled');
  return <section aria-label="基于原方案新建" style={{overflowWrap:'anywhere'}}>
    <h4>基于原方案新建 · {active.title||'当前对话'}</h4>
    {busy&&<p role="status">正在核对来源或处理已确认的范围，请等待回执…</p>}
    {error&&<p role="alert">{error}</p>}
    {session.state.pending&&<p>请先在助手中处理待确认事项。</p>}
    {archive?<><p>沿用归档输入会保留训练和测试分组。仍需核对文件、重选缺失的 ROI 并独立确认训练。也可重新选择当前已标注数据。</p>
      <button disabled={disabled||copied} onClick={()=>void run('resume_archive')}>确认沿用归档输入建立训练草稿</button>
      <button disabled={disabled} onClick={workspace}>选择已标注图片建方案</button>
      {newSession}{copied&&<p>已建立归档副本。<button disabled={disabled} onClick={()=>{
        onAssistant();const draft=active.workflow_state?.training_draft;
        if(draft)void session.sendAction({kind:'experiment_resume',revision:draft.revision});
      }}>在助手继续编辑训练方案</button></p>}</>:<>
      <p>只定位当前样品。历史摘要无法还原标注文件，返回编辑不会覆盖或自动保存标注。</p>
      {!assembled&&<button disabled={busy} onClick={()=>void run('preview')}>{origin?.source===item.id?'继续重建并核对范围':'只读核对原方案和当前输入'}</button>}
      {view?.conflict&&<p>当前会话已有其他方案。请切换会话或另建会话后重新核对。</p>}
      {newSession}
      {view?.reason&&<p role="status">{view.reason}</p>}
      {view?.members.some(m=>m.state==='blocked')&&<p>请在工作台确认标注，或在助手补齐测量值、配方和缺失运行后返回核对。重选只接受本会话的成功回执。</p>}
      {params&&<p>原目标 {view?.schema} · KS 留出比例 {params.test_ratio} · {params.cv_strategy==='loo'?'留一法':params.cv_folds+' 折'} · 种子 {params.seed} ·
        {params.n_components===undefined?' 请补选 LV 方式':params.n_components===null?' 自动选择 LV':' 固定 LV '+params.n_components}
        {params.max_components?'，上限 '+params.max_components:'，请补填上限'}。组装后可修改训练参数，须重新审阅完整划分。</p>}
      {view?.recipe_changes&&Object.entries(view.recipe_changes).map(([id,pipeline])=><details key={id}>
        <summary>样品 {view.members.filter(m=>m.recipe_id===id).map(m=>m.index+1).join('、')} 的配方参数变化</summary>
        <p>原方案</p><pre>{JSON.stringify(view.original_pipeline,null,2)}</pre>
        <p>当前方案</p><pre>{JSON.stringify(pipeline,null,2)}</pre></details>)}
      {!!view?.history?.length&&<details><summary>已提交 {view.history.length} 批</summary>{view.history.map((h,i)=><p key={i}>第 {i+1} 批成功 {h.succeeded}，失败 {h.failed}</p>)}</details>}
      {!!view?.members.length&&<>
        <p>修订 {view.revision} · 全部 {view.members.length} 个样品 · 可复用 {view.members.filter(m=>m.state==='reuse').length} · 待重算或重试 {view.members.filter(m=>['compute','retry'].includes(m.state)).length} · 待补齐 {view.members.filter(m=>m.state==='blocked').length}</p>
        <div className="project-result-table" style={{maxHeight:430,overflow:'auto'}}><table><thead><tr><th>样品与原角色</th><th>目标值与预处理</th><th>定位与只读影响</th></tr></thead>
          <tbody>{view.members.map(m=><tr key={m.cube_id}><td>{m.index+1}. {m.name??m.cube_id} · {m.role==='train'?'训练':'独立留出'}
            <details><summary>运行引用</summary>原运行 {m.original}{m.run&&m.run!==m.original&&<p>替换运行 {m.run}</p>}</details></td>
            <td>{m.old_value} → {m.value??'待补齐'}<br/>{view.batch.includes(m.index)&&<strong>本批 · </strong>}{m.reason}
              {m.recipe_changed&&<p>相对原方案配方已变更</p>}{m.definition_changed&&<p>目标定义已变化</p>}</td>
            <td><button disabled={disabled||view.status!=='draft'||view.conflict} onClick={()=>onEdit(m.cube_id,item.id)}>返回编辑标注</button>
              {!!m.choices?.length&&<details><summary>重选本会话有效运行（最多 5 条）</summary>
                {m.choices.map(id=><button key={id} disabled={disabled} onClick={()=>void run('select_run',id)}>确认选用 {id}</button>)}</details>}
              {m.recipe_id&&<button disabled={busy} onClick={()=>void explain(m,'recipe')}>配方影响</button>}
              {m.target_id&&<button disabled={busy} onClick={()=>void explain(m,'target')}>目标值影响</button>}</td></tr>)}</tbody>
        </table></div></>}
      {impact&&<><strong>{impact.label}</strong><ImpactSummary data={impact.data} preview/></>}
      {view?.next==='create'&&<button disabled={disabled} onClick={()=>void run('create')}>建立重建草稿，保留返回来源</button>}
      {view?.next==='compute'&&<><p>本批仅处理样品序号 {view.batch.map(i=>i+1).join('、')}，其他配方或批次需另行确认。</p>
        <button disabled={disabled} onClick={()=>void run('compute')}>{view.retry?'确认仅重试本批失败成员':'确认仅重算本批成员'}</button></>}
      {view?.next==='assemble'&&<button disabled={disabled} onClick={()=>void run('assemble')}>组装完整回归草稿，进入审阅</button>}
      {view?.status==='draft'&&<button disabled={disabled||view.busy} onClick={()=>void run('abandon')}>放弃重建，保留已保存修改及产物</button>}
      {assembled&&(showForm?<RegressionPlanCard session={session} onClose={()=>setShowForm(false)}/>:<button onClick={()=>setShowForm(true)}>继续审阅完整方案</button>)}
    </>}
    <button onClick={onAssistant}>返回助手</button>
  </section>;
}
