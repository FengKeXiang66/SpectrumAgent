import type { DatasetReference } from '../components/datasets/types';
import type { CatalogState } from '../components/datasets/catalog';
import type {ProjectResultState} from '../components/project-results/useProjectResults';
import type {OverviewState} from '../components/project-results/useProjectsOverview';
import {categoryNames,statusNames,resultTime,type ResultRef} from '../components/project-results/api';
import '../components/modeling/modeling.css';
import './light-screens.css';
import '../components/project-results/project-results.css';

export default function S02({ records, catalogPhase, catalogError, results, projectName, projectId, tableCount=0,
  overview, detail=false, disabled=false, openingProject, projectError, onSelectProject, onOverview,
  onOpenData, onOpenResult, onOpenResults, onAssistant, onContinueAnnotation }: {
  records:DatasetReference[]; results:ProjectResultState; projectName:string; projectId:string;
  catalogPhase:CatalogState['phase']; catalogError:string; tableCount?:number;
  overview:OverviewState; detail?:boolean; disabled?:boolean; openingProject:string|null; projectError:string|null;
  onSelectProject(id:string):void; onOverview():void;
  onOpenData():void; onOpenResult(result:ResultRef):void; onOpenResults():void; onAssistant():void; onContinueAnnotation():void;
}) {
  if(!detail)return <section className="model-panel project-workbench" aria-label="项目工作台">
    <header className="project-results-head"><div><h2>工作台 · 项目总览</h2><p>选择项目，查看数据、进展和已保存的成果。</p></div>
      <button onClick={overview.refresh} disabled={overview.loading}>刷新项目</button></header>
    {projectError&&<p role="alert">{projectError}</p>}
    {overview.error?<div className="project-results-empty" role="alert"><p>{overview.error}</p><button onClick={overview.refresh}>重试</button></div>
      :overview.loading?<p role="status">正在读取项目概览…</p>
      :!overview.data?.projects.length?<div className="project-results-empty"><p>还没有项目，先在智能助手中新建项目并导入数据。</p><button onClick={onAssistant}>前往智能助手</button></div>
      :<div className="workbench-projects">{overview.data.projects.map(project=><article className="workbench-project-card" key={project.id}>
        <header><h3>{project.name}</h3>{project.id===projectId&&<span className="workbench-current">当前项目</span>}</header>
        <dl><div><dt>数据集</dt><dd>{project.dataset_count??0}</dd></div><div><dt>光谱表</dt><dd>{project.table_count??0}</dd></div>
          <div><dt>已保存模型</dt><dd>{project.model_count??'—'}</dd></div><div><dt>进行中任务</dt><dd>{project.active_count??'—'}</dd></div></dl>
        {!!project.attention_count&&<p className="workbench-attention">{project.attention_count} 项需要核对</p>}
        {project.error&&<p role="alert">{project.error}</p>}
        <p className="workbench-updated">最近活动：{project.updated_at?resultTime(project.updated_at):'暂不可用'}</p>
        <button className="workbench-enter" disabled={Boolean(openingProject)||(disabled&&project.id!==projectId)} onClick={()=>onSelectProject(project.id)}>
          {openingProject===project.id?'正在打开…':'进入项目 →'}</button>
      </article>)}</div>}
    {disabled&&!openingProject&&<p role="status">当前操作完成后可进入其他项目。</p>}
  </section>;
  return <section className="model-panel project-workbench" aria-label="项目工作台详情">
    <button className="workbench-back" onClick={onOverview}>← 全部项目</button>
    <header className="project-results-head"><div><h2>{projectName} · 工作台</h2><p>本项目各个对话共用的数据、任务与结果。</p></div>
      <div className="workbench-actions"><button onClick={onAssistant}>继续项目对话</button><button onClick={onContinueAnnotation}>继续标注</button><button onClick={onOpenResults}>查看全部结果</button></div></header>
    {results.error?<p role="alert">{results.error}</p>:results.loading?<p role="status">正在读取当前项目任务与结果…</p>:results.data&&<div className="project-results-summary">
      {([['total','全部任务'],['succeeded','已完成'],['active','进行中'],['attention','需要核对']] as const).map(([key,label])=><article key={key}>{label}<strong>{results.data!.counts[key]}</strong></article>)}
    </div>}
    <div className="model-registry-list light-screen-cards">
      <article aria-label="数据集概览"><h3>项目数据</h3>
        {catalogPhase==='error'?<p role="alert">{catalogError}</p>:catalogPhase!=='ready'?<p role="status">正在读取已登记数据集…</p>:<p>已登记 {records.length} 个数据集 · {tableCount} 个光谱表。</p>}
        <button onClick={onOpenData}>查看项目数据</button>
      </article>
      <article aria-label="项目任务与结果概览"><h3>最近任务与结果</h3>
        {!results.loading&&!results.error&&results.data&&(results.data.items.length?<ul className="project-result-recent">{results.data.items.map(row=><li key={row.key}>
          <div className="workbench-result-heading"><button onClick={()=>onOpenResult({kind:row.kind,id:row.id})}>{row.name}</button><span>{statusNames[row.status]??row.status}</span></div>
          <small>{categoryNames[row.category]}{row.model?` · ${row.model}`:''} · {resultTime(row.created_at)}</small>
          <details className="workbench-result-source"><summary>来源对话</summary><p>{row.session_title}{row.session_archived?'（已移除）':''}</p></details>
        </li>)}</ul>:<p>本项目还没有任务或已保存结果，可在智能助手中开始。</p>)}
      </article>
    </div>
  </section>;
}
