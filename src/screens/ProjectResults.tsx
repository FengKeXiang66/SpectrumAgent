import {useState} from 'react';
import type {AssistantSession} from '../components/assistant/useSession';
import {categoryNames,statusNames,resultTime,type Category,type ResultRef} from '../components/project-results/api';
import useProjectResults from '../components/project-results/useProjectResults';
import ResultDetail from '../components/project-results/ResultDetail';
import '../components/project-results/project-results.css';

export default function ProjectResults({projectId,projectName,generation,initialResult:selected,onSource,onAssistant,session,onEdit,setSelected}:{projectId:string|null;projectName:string;generation:number;
  session:AssistantSession;onEdit(cube:string,run:string):void;setSelected(result:ResultRef|null):void;
  initialResult:ResultRef|null;onSource(sessionId:string):void;onAssistant():void}){
  const [category,setCategory]=useState<Category|''>(''),[status,setStatus]=useState(''),[search,setSearch]=useState(''),[offset,setOffset]=useState(0);
  const state=useProjectResults(projectId,true,generation,{offset,limit:20,...(category?{category}:{}),...(status?{status}:{}),...(search?{search}:{})});
  if(!projectId)return <section><h2>项目结果</h2><p>请先创建或选择项目。</p></section>;
  const page=state.data;
  return <section className="model-panel ui-page" aria-label="项目结果"><header className="project-results-head"><div><h2>{projectName} · 结果</h2><p>本项目各个对话的任务与已保存结果，和智能助手共用记录。</p></div><button onClick={state.refresh}>刷新</button></header>
    {selected&&<ResultDetail key={selected.kind+':'+selected.id} projectId={projectId} reference={selected} onSource={onSource} onClose={()=>setSelected(null)}
      session={session} onEdit={onEdit} onAssistant={onAssistant}/>}
    <div className="project-results-filters"><label>任务类型<select value={category} onChange={e=>{setCategory(e.target.value as Category|'');setOffset(0);}}><option value="">全部类型</option>{Object.entries(categoryNames).map(([key,name])=><option key={key} value={key}>{name}</option>)}</select></label>
      <label>状态<select value={status} onChange={e=>{setStatus(e.target.value);setOffset(0);}}><option value="">全部状态</option>{Object.entries(statusNames).map(([key,name])=><option key={key} value={key}>{name}</option>)}</select></label>
      <label>搜索结果或来源对话<input value={search} maxLength={100} onChange={e=>{setSearch(e.target.value);setOffset(0);}} placeholder="名称、对话或编号"/></label></div>
    {state.error?<p role="alert">{state.error}</p>:state.loading?<p role="status">正在读取当前项目结果…</p>:page&&<>
      {!!page.counts.active&&<div className="work-actions" aria-label="项目活动任务">
        <strong>{page.counts.active} 项进行中</strong>
        {Object.entries(page.active_statuses??{}).map(([key,count])=><button key={key}
          onClick={()=>{setCategory('');setSearch('');setStatus(key);setOffset(0);}}>
          {statusNames[key]}（{count}）</button>)}
      </div>}
      <p>共 {page.total} 条记录；第 {page.total?offset+1:0}–{Math.min(offset+page.items.length,page.total)} 条。</p>
      {page.items.length?<div className="project-result-table"><table><thead><tr>{['结果','类型','状态','来源对话','时间','操作'].map(s=><th key={s}>{s}</th>)}</tr></thead><tbody>{page.items.map(row=><tr key={row.key}>
        <th>{row.name}<small>{row.id.slice(0,8)}</small></th><td>{categoryNames[row.category]}</td><td>{statusNames[row.status]??row.status}</td><td>{row.session_title}{row.session_archived&&<small>对话已移除</small>}</td><td>{resultTime(row.created_at)}</td>
        <td><button onClick={()=>setSelected({kind:row.kind,id:row.id})}>查看{row.status==='succeeded'?'结果':'任务'}</button></td></tr>)}</tbody></table></div>:
        <div className="project-results-empty"><p>{category||status||search?'没有符合筛选条件的记录。':'本项目还没有任务或已保存结果。'}</p><button onClick={onAssistant}>前往智能助手</button></div>}
      <div className="project-results-pages"><button disabled={!offset} onClick={()=>setOffset(Math.max(0,offset-20))}>上一页</button><span>{page.total?Math.floor(offset/20)+1:0} / {Math.ceil(page.total/20)}</span><button disabled={offset+page.items.length>=page.total} onClick={()=>setOffset(offset+20)}>下一页</button></div>
    </>}
  </section>;
}
