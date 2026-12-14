import {useState} from 'react';
import type { CatalogRecord } from '../components/datasets/types';
import type { CatalogState } from '../components/datasets/catalog';
import type {ProjectResultState} from '../components/project-results/useProjectResults';
import type {OverviewState} from '../components/project-results/useProjectsOverview';
import {categoryNames,statusNames,resultTime,type ResultRef} from '../components/project-results/api';
import ProjectCreateForm from '../components/assistant/ProjectCreateForm';
import SmokePanel from '../components/settings/SmokePanel';
import '../components/modeling/modeling.css';
import './light-screens.css';
import '../components/project-results/project-results.css';

const archiveKey = 'spectrum.workbench.archivedProjects.v1';
function readArchive(): string[] {
  try {
    const ids: unknown = JSON.parse(localStorage.getItem(archiveKey) ?? '[]');
    return Array.isArray(ids) ? ids.filter(id => typeof id === 'string') : [];
  } catch { return []; }
}

export default function S02({ records, catalogPhase, catalogError, results, projectName, projectId, tableCount=0,
  overview, detail=false, disabled=false, openingProject, projectError, onSelectProject, onOverview, onCreateProject,
  onOpenData, onOpenTables, onOpenResult, onOpenResults, onAssistant, onContinueAnnotation }: {
  records:CatalogRecord[]; results:ProjectResultState; projectName:string; projectId:string;
  catalogPhase:CatalogState['phase']; catalogError:string; tableCount?:number;
  overview:OverviewState; detail?:boolean; disabled?:boolean; openingProject:string|null; projectError:string|null;
  onSelectProject(id:string):void; onOverview():void;
  onCreateProject(name:string, outputRoot?:string):Promise<string|false>;
  onOpenData():void; onOpenTables():void; onOpenResult(result:ResultRef):void; onOpenResults():void; onAssistant():void; onContinueAnnotation():void;
}) {
  const [creating, setCreating] = useState(false);
  const [archived, setArchived] = useState(readArchive);
  const [showArchive, setShowArchive] = useState(false);
  const [archiveError, setArchiveError] = useState('');
  const all = overview.data?.projects ?? [];
  const tucked = all.filter(project => archived.includes(project.id));
  const visible = all.filter(project => showArchive || !archived.includes(project.id));
  const toggleArchive = (id: string) => {
    const next = archived.includes(id) ? archived.filter(key => key !== id) : [...archived, id];
    try {
      localStorage.setItem(archiveKey, JSON.stringify(next));
      setArchived(next); setArchiveError('');
    } catch { setArchiveError('本机未能保存归档设置，项目列表保持不变。'); }
  };
  const firstProject = !overview.loading && !overview.error && overview.data?.projects.length === 0;
  if(!detail)return <section className="model-panel project-workbench" aria-label="项目工作台">
    <header className="project-results-head"><div><h2>项目工作台</h2><p>在项目内导入光谱、处理数据和查看分析结果。</p></div>
      <div className="workbench-actions">
        {!firstProject && <button type="button" className="workbench-primary" aria-expanded={creating}
          onClick={() => setCreating(!creating)} disabled={disabled}>新建项目</button>}
        <button type="button" onClick={overview.refresh} disabled={overview.loading}>刷新项目</button>
        {!!tucked.length && <button type="button" aria-pressed={showArchive} onClick={() => setShowArchive(!showArchive)}>
          {showArchive ? '隐藏已归档' : '显示已归档'}（{tucked.length}）</button>}
      </div></header>
    {archiveError && <p role="alert">{archiveError}</p>}
    {!!tucked.length && <p role="status">本机工作台已归档 {tucked.length} 个项目。归档仅收起项目卡片，文件保持原位，随时可以恢复显示。</p>}
    {(creating || firstProject) && <div className="workbench-new-project">
      <h3>{firstProject ? '创建第一个项目' : '新建项目'}</h3>
      <ProjectCreateForm disabled={disabled} error={projectError} onCancel={firstProject ? undefined : () => setCreating(false)}
        onCreate={async (name, outputRoot) => {
          const id = await onCreateProject(name, outputRoot);
          if (id) setCreating(false);
          return id;
        }} />
    </div>}
    {projectError && !creating && !firstProject && <p role="alert">{projectError}</p>}
    {overview.error?<div className="project-results-empty" role="alert"><p>{overview.error}</p><button onClick={overview.refresh}>重试</button></div>
      :overview.loading?<p role="status">正在读取项目概览…</p>
      :visible.length ? <div className="workbench-projects">{visible.map(project=><article className="workbench-project-card" key={project.id}>
        <header><h3>{project.name}</h3>{project.id===projectId&&<span className="workbench-current">当前项目</span>}</header>
        <dl><div><dt>数据集</dt><dd>{project.dataset_count??0}</dd></div><div><dt>光谱表</dt><dd>{project.table_count??0}</dd></div>
          <div><dt>已保存模型</dt><dd>{project.model_count??'—'}</dd></div><div><dt>进行中任务</dt><dd>{project.active_count??'—'}</dd></div></dl>
        {!!project.attention_count&&<p className="workbench-attention">{project.attention_count} 项需要核对</p>}
        {project.error&&<p role="alert">{project.error}</p>}
        <p className="workbench-updated">最近活动：{project.updated_at?resultTime(project.updated_at):'暂不可用'}</p>
        <button className="workbench-enter" disabled={Boolean(openingProject)||(disabled&&project.id!==projectId)} onClick={()=>onSelectProject(project.id)}>
          {openingProject===project.id?'正在打开…':'进入项目 →'}</button>
        <button type="button" disabled={disabled || Boolean(project.active_count)}
          title="只更改本机工作台显示，项目及文件不会被移动或删除" onClick={() => toggleArchive(project.id)}>
          {archived.includes(project.id) ? '已归档 · 恢复显示' : '归档到本机列表'}</button>
      </article>)}</div> : null}
    <details className="workbench-local-check">
      <summary>试读内置 ENVI 示例</summary>
      <SmokePanel />
    </details>
    {disabled&&!openingProject&&<p role="status">当前操作完成后可进入其他项目。</p>}
  </section>;
  return <section className="model-panel project-workbench" aria-label="项目工作台详情">
    <button className="workbench-back" onClick={onOverview}>← 全部项目</button>
    <header className="project-results-head"><div><h2>{projectName} · 工作台</h2><p>本项目各个对话共用的数据、任务与结果。</p></div>
      <div className="workbench-actions"><button onClick={onAssistant}>继续项目对话</button><button disabled={!records.some(record => record.available)} onClick={onContinueAnnotation}>继续标注</button><button onClick={onOpenResults}>查看全部结果</button></div></header>
    {results.error?<p role="alert">{results.error}</p>:results.loading?<p role="status">正在读取当前项目任务与结果…</p>:results.data&&<div className="project-results-summary">
      {([['total','全部任务'],['succeeded','已完成'],['active','进行中'],['attention','需要核对']] as const).map(([key,label])=><article key={key}>{label}<strong>{results.data!.counts[key]}</strong></article>)}
    </div>}
    <div className="model-registry-list light-screen-cards">
      <article aria-label="数据集概览"><h3>项目数据</h3>
        {catalogPhase==='error'?<p role="alert">{catalogError}</p>:catalogPhase!=='ready'?<p role="status">正在读取已登记数据集…</p>:<p>已登记 {records.length} 个数据集 · {tableCount} 个光谱表。</p>}
        {catalogPhase==='ready' && records.some(row => !row.available) && <p className="workbench-attention">
          {records.filter(row => !row.available).length} 个数据集源文件不可用，请在数据页重新扫描或定位源文件。</p>}
        <div className="workbench-actions">
          <button className="workbench-primary" onClick={onOpenData}>导入或查看图像</button>
          <button onClick={onOpenTables}>导入或查看 CSV</button>
        </div>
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
