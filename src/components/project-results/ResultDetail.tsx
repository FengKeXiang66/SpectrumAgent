import {useEffect,useState} from 'react';
import {projectResults,categoryNames,statusNames,resultTime,type ResultRef,type ResultDetail as Detail} from './api';
import {requestError} from '../assistant/sse';
import ExperimentResults from '../assistant/ExperimentResults';
import type {ExperimentResult,InferenceResult,StudyResult} from '../assistant/api';
import InferenceViewer,{InferenceSummary} from '../assistant/InferenceResultsView';
import {StudyProtocol,StudyCandidateDetails,pct} from '../assistant/StudyLeaderboard';
import {compatibleCandidates,sortCandidates,modelLabel} from '../assistant/study-ranking';
import CsvSearchResults from '../assistant/CsvSearchResults';
import type {ModelingResult} from '../assistant/csv-modeling-api';
import {groupingName,independenceName} from '../assistant/ModelingResults';
import LegacyModelResult from '../../screens/S08';

const metrics:Record<string,string>={accuracy:'准确率',macro_f1:'宏平均 F1',macro_precision:'宏平均精确率',macro_recall:'宏平均召回率',
  r2:'R²',rmse:'RMSE',mae:'MAE',kappa:'Kappa',balanced_accuracy:'平衡准确率'};
const value=(v:unknown)=>v===null||v===undefined?'未定义':typeof v==='object'?JSON.stringify(v):String(v);

export function MetricTable({scores}:{scores:Record<string,Record<string,unknown>>}){
  const roles=Object.keys(scores).filter(role=>scores[role]&&typeof scores[role]==='object');
  const keys=[...new Set(roles.flatMap(role=>Object.keys(scores[role])))];
  return <div className="project-result-table"><table><caption>已保存的评价指标</caption><thead><tr><th>指标</th>{roles.map(role=><th key={role}>{{train:'训练集',test:'测试集',cv:'交叉验证'}[role]??role}</th>)}</tr></thead>
    <tbody>{keys.map(key=><tr key={key}><th>{metrics[key]??key}</th>{roles.map(role=><td key={role}>{value(scores[role][key])}</td>)}</tr>)}</tbody></table></div>;
}
function Preview({rows}:{rows:Record<string,unknown>[]}){
  const [page,setPage]=useState(0),columns=Object.keys(rows[0]??{}),shown=rows.slice(page*20,page*20+20);
  return rows.length?<><div className="project-result-table"><table><caption>已保存的结果预览</caption><thead><tr>{columns.map(key=><th key={key}>{key}</th>)}</tr></thead><tbody>
    {shown.map((row,i)=><tr key={i}>{columns.map(key=><td key={key}>{value(row[key])}</td>)}</tr>)}</tbody></table></div>
    {rows.length>20&&<div className="project-results-pages"><button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button><span>{page+1} / {Math.ceil(rows.length/20)}</span><button disabled={(page+1)*20>=rows.length} onClick={()=>setPage(page+1)}>下一页</button></div>}</>:null;
}
function SavedStudy({data}:{data:StudyResult}){
  const [page,setPage]=useState(0),[sort,setSort]=useState<'balanced'|'precision'|'recall'>('balanced');
  const rows=sortCandidates(compatibleCandidates(data),sort),shown=rows.slice(page*20,page*20+20);
  return <><StudyProtocol result={data}/><label>候选排序<select value={sort} onChange={e=>{setSort(e.target.value as typeof sort);setPage(0);}}><option value="balanced">Macro-F1</option><option value="precision">精确率</option><option value="recall">召回率</option></select></label>
    <div className="project-result-table"><table><caption>已保存的寻优候选</caption><thead><tr>{['候选','预处理','模型','验证 F1','精确率','召回率','准确率','状态'].map(s=><th key={s}>{s}</th>)}</tr></thead>
      <tbody>{shown.map(row=><tr key={row.id}><td>{row.id}{row.id===data.best?' · 最高分':''}</td><td>{row.name}</td><td>{modelLabel(row)}</td><td>{pct(row.cv_f1)}</td><td>{pct(row.cv_precision)}</td><td>{pct(row.cv_recall)}</td><td>{pct(row.cv_accuracy)}</td><td>{row.error??'有效'}</td></tr>)}</tbody></table></div>
    <div className="project-results-pages"><button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button><span>{page+1} / {Math.max(1,Math.ceil(rows.length/20))}</span><button disabled={(page+1)*20>=rows.length} onClick={()=>setPage(page+1)}>下一页</button></div>
    {shown.map(row=><StudyCandidateDetails key={row.id} row={row} classes={data.classes}/>)}</>;
}
function SavedModel({data}:{data:ModelingResult}){
  return <><p>{data.record.task==='classification'?'分类':'回归'} · {data.record.model.toUpperCase()} · 训练 {data.split.train_row_ids.length} 条，测试 {data.split.test_row_ids.length} 条。</p>
    <p>{groupingName(data.split.grouping)}；{independenceName(data.split.independence)}。观测数不等同实物样品数。</p>
    {data.search&&<CsvSearchResults report={data.search}/>}<MetricTable scores={data.evaluation.metrics}/>
    <p>{data.evaluation.score_note}</p>
    {data.preprocessing&&<p>训练集内拟合的处理链：{data.preprocessing.input_n_features} → {data.preprocessing.output_n_features} 个特征，测试集仅变换。</p>}
    <Preview rows={data.preview}/><details><summary>冻结方案与划分</summary><pre>{JSON.stringify({parameters:data.record.config,preprocessing:data.preprocessing,split:data.split},null,2)}</pre></details></>;
}
function SavedInference({data,projectId}:{data:InferenceResult;projectId:string}){
  return <><InferenceSummary result={data}/><p>未提供真值时不计算准确率；未分类数量不代表未知材质。</p>
    <InferenceViewer sessionId="" projectId={projectId} result={data}/></>;
}

export default function ResultDetail({projectId,reference,onSource,onClose}:{projectId:string;reference:ResultRef;onSource(sessionId:string):void;onClose():void}){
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
  return <section className="project-result-detail" aria-label="项目结果详情"><header className="project-results-head"><h3>{item?.name??'结果详情'}</h3><button onClick={onClose}>收起详情</button></header>
    {error?<p role="alert">{error}<button onClick={()=>setRetry(x=>x+1)}>重新读取</button></p>:!detail?<p role="status">正在核对已保存结果…</p>:<>
      <p>{categoryNames[item!.category]} · {statusNames[item!.status]??item!.status} · {resultTime(item!.created_at)}</p>
      <p>来源：{item!.session_title}{item!.session_archived?'（已移除的对话，项目结果保留）':''} {item!.session_id&&!item!.session_archived&&<button onClick={()=>onSource(item!.session_id!)}>回到来源对话</button>}</p>
      {!data?<p>该任务尚无完整成功结果。可回到来源对话核对任务进度和错误；已完成产物保留。</p>:
        item!.kind==='experiment'||item!.kind==='experiment_task'?<ExperimentResults sessionId={item!.session_id??''} experimentId={data.experiment_id} projectId={projectId} initialResult={data as ExperimentResult} enabled/>:
        item!.kind==='study'?<SavedStudy data={data as StudyResult}/>:
        item!.kind==='csv_model'?<SavedModel data={data as ModelingResult}/>:
        item!.kind==='inference'?<SavedInference projectId={projectId} data={data as InferenceResult}/>:
        item!.kind==='prediction'?<><p>已预测 {data.record.observations} 条观测；未提供真值，不计算评价指标。</p><p>{data.record.score_note}</p><Preview rows={data.preview}/>
          {data.record.visuals?.map((v:{image:string;png:string;source_id:string})=><figure key={v.image}><img src={v.png} alt="已保存预测图"/><figcaption>{v.source_id}</figcaption></figure>)}</>:
        item!.kind==='legacy_model'?<LegacyModelResult runId={item!.id} onOpen={()=>{}} onBackToList={onClose} onClose={onClose} backLabel="收起运行详情"/>:
        <><p>该处理已完成，产物与原任务一同保存在本项目中。</p><details><summary>查看处理参数与保存回执</summary><pre>{JSON.stringify(data,null,2)}</pre></details></>}
    </>}
  </section>;
}
