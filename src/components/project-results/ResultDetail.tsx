import {useEffect,useRef,useState} from 'react';
import {projectResults,categoryNames,statusNames,resultTime,type ResultRef,type ResultDetail as Detail} from './api';
import {requestError} from '../assistant/sse';
import {InferenceExports} from '../assistant/InferenceTaskCard';
import ExperimentResults from '../assistant/ExperimentResults';
import type {ExperimentResult,InferenceResult,StudyResult} from '../assistant/api';
import InferenceViewer,{InferenceSummary} from '../assistant/InferenceResultsView';
import {StudyHighlights} from '../assistant/StudyCard';
import {StudyProtocol,CandidateSort,CandidateTable,RegressionRanking} from '../assistant/StudyLeaderboard';
import {candidatePage,candidatePageSize,compatibleCandidates,hasPrecisionRecall,sortCandidates,type CandidateSortKey} from '../assistant/study-ranking';
import LegacyModelResult from '../../screens/S08';
import {ImpactSummary} from '../preprocess/ImpactSummary';
import RebuildPanel from './RebuildPanel';
import type {AssistantSession} from '../assistant/useSession';

export function SavedStudy({data}:{data:StudyResult}){
  const [page,setPage]=useState(0),[sort,setSort]=useState<CandidateSortKey>('balanced');
  if(data.task_type==='regression')return <RegressionRanking result={data} readOnly/>;
  const candidates=compatibleCandidates(data);
  const sortKey=hasPrecisionRecall(candidates)?sort:'balanced';
  const rows=sortCandidates(candidates,sortKey),shown=candidatePage(rows,page);
  return <><StudyProtocol result={data}/><StudyHighlights result={data}/>
    <CandidateSort value={sortKey} rows={candidates} onChange={key=>{setSort(key);setPage(0);}}/>
    <CandidateTable sortKey={sortKey} rows={shown} result={data} title="已保存的寻优候选"/>
    <div className="project-results-pages"><button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button><span>{page+1} / {Math.max(1,Math.ceil(rows.length/candidatePageSize))}</span><button disabled={(page+1)*candidatePageSize>=rows.length} onClick={()=>setPage(page+1)}>下一页</button></div></>;
}
function SavedInference({data,projectId,session,owner}:{owner:string|null;data:InferenceResult;projectId:string;session:AssistantSession}){
  return <><InferenceSummary result={data}/>
    <InferenceExports result={data} enabled={session.enabled} ensureSession={session.ensureSession}/>
    <InferenceViewer sessionId={owner&&owner===session.activeSessionId?owner:''} onAnnotate={()=>session.openAnnotationOverview?.()} projectId={projectId} result={data}/></>;
}

export default function ResultDetail({projectId,reference,onSource,onClose,session,onEdit,onAssistant}:{projectId:string;reference:ResultRef;onSource(sessionId:string):void;onClose():void;
  session:AssistantSession;onEdit(cube:string,run:string):void;onAssistant():void}){
  const panel=useRef<HTMLElement>(null);
  useEffect(()=>{
    panel.current?.focus({preventScroll:true});
    panel.current?.scrollIntoView({block:'start'});
  },[reference.id,reference.kind]);
  const [detail,setDetail]=useState<Detail|null>(null),[error,setError]=useState(''),[retry,setRetry]=useState(0);
  useEffect(()=>{
    let active=true;setError('');
    void projectResults.detail(projectId,reference).then(result=>{
      if(result.project_id!==projectId||result.item.id!==reference.id||result.item.kind!==reference.kind)throw Error('结果身份不一致');
      if(active)setDetail(result);
    }).catch(e=>{if(active)setError(requestError(e));});
    return()=>{active=false;};
  },[projectId,reference.id,reference.kind,retry]);
  useEffect(()=>{
    if(!detail||!['queued','running','registered'].includes(detail.item.status))return;
    const timer=setTimeout(()=>setRetry(v=>v+1),5000);
    return()=>clearTimeout(timer);
  },[detail]);
  const item=detail?.item,data=detail?.data as Record<string,any>|null;
  return <section ref={panel} tabIndex={-1} className="project-result-detail" aria-label="项目结果详情"><header className="project-results-head"><h3>{item?.name??'结果详情'}</h3><button onClick={onClose}>收起详情</button></header>
    {error?<p role="alert">{error}<button onClick={()=>setRetry(x=>x+1)}>重新读取</button></p>:!detail?<p role="status">正在核对已保存结果…</p>:<>
      <p>{categoryNames[item!.category]} · {statusNames[item!.status]??item!.status} · {resultTime(item!.created_at)} · 任务或结果 {item!.id.slice(0,8)}</p>
      {detail.impact && <ImpactSummary data={detail.impact}/>}
      {item?.status==='succeeded'&&data&&<RebuildPanel session={session} item={item} task={data.task} onEdit={onEdit} onAssistant={onAssistant}/>}
      <p>来源：{item!.session_title}{item!.session_archived?'（已移除的对话，项目结果保留）':''} {item!.session_id&&!item!.session_archived&&<button onClick={()=>onSource(item!.session_id!)}>回到来源对话</button>}</p>
      {!data?<p>该任务尚无完整成功结果。可回到来源对话核对任务进度和错误；已完成产物保留。</p>:
        item!.kind==='experiment'||item!.kind==='experiment_task'?<ExperimentResults sessionId={session.active?.id??''}
          experimentId={data.experiment_id} projectId={projectId} initialResult={data as ExperimentResult}
          enabled={session.enabled} ensureSession={session.ensureSession} bandsDisabled={!session.canSend||!!session.state.pending}
          onPredict={action=>{onAssistant();return session.sendAction(action);}}/>:
        item!.kind==='study'?<SavedStudy data={data as StudyResult}/>:
        item!.kind==='inference'?<SavedInference owner={item!.session_id} session={session} projectId={projectId} data={data as InferenceResult}/>:
        item!.kind==='legacy_model'?<LegacyModelResult runId={item!.id} onOpen={()=>{}} onBackToList={onClose} onClose={onClose} backLabel="收起运行详情"/>:
        <><p>该处理已完成，产物与原任务一同保存在本项目中。</p><details><summary>查看处理参数与保存回执</summary><pre>{JSON.stringify(data,null,2)}</pre></details></>}
    </>}
  </section>;
}
