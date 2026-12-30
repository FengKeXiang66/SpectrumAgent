import {reportPreview} from './analysis-guide';
import type {Scalars} from './sse';

type Rows = [string,string[]][];
type Grid = {
  prepCount:number; modelCount:number; folds:number; seed:number;
  preparations:Rows; models:Rows; grouping:string; scoring:string;
  notice:string; hint?:string; source?:string; planNotice?:string;
};

function readGrid(raw:unknown):Grid|undefined {
  if(typeof raw!=='string')return;
  try {
    const grid=JSON.parse(raw);
    if([grid.preparations,grid.models].every(rows=>Array.isArray(rows)&&rows.every(row=>
      Array.isArray(row)&&typeof row[0]==='string'&&Array.isArray(row[1])&&row[1].every((v:unknown)=>typeof v==='string')))
      &&[grid.prepCount,grid.modelCount,grid.folds,grid.seed].every(Number.isInteger)
      &&[grid.grouping,grid.scoring,grid.notice,grid.hint??'',grid.source??'',grid.planNotice??''].every(s=>typeof s==='string'))return grid;
  } catch { /* Older or incomplete records retain their original text. */ }
}

function Choices({title,count,rows}:{title:string;count:number;rows:Rows}) {
  return <section className="study-options">
    <h4>{title}<span>{count} 组</span></h4>
    <dl>{rows.map(([name,items])=><div key={name}>
      <dt>{name}</dt><dd>{items.map((item,i)=><span key={i}>{item}</span>)}</dd>
    </div>)}</dl>
  </section>;
}

export default function StudyPreview({study,original}:{study:Scalars;original:string}) {
  const grid=readGrid(study.study_grid_json);
  const notes=[study.study_fold_note,study.study_advice,study.study_notes].filter(
    (note):note is string=>typeof note==='string'&&!!note);
  const advice=[...new Set(notes)].map(note=><p key={note} className="draft-advice">{note}</p>);
  if(!grid)return <>
    <p className="draft-todo">{String(study.study_overview)}</p>
    {study.study_sampling&&<p>{String(study.study_sampling)}</p>}{advice}
    <details className="draft-details"><summary>查看寻优配置与评价口径</summary><p>{original}</p></details>
  </>;
  if(reportPreview(study)){
    const search=study.analysis_search===true;
    const method=search?grid.models.map(([name])=>name).join('、'):study.task_type==='regression'?'PLS 回归':'PLS-DA';
    const score=study.task_type==='regression'?'用 RMSE 比较预测误差，越低越好':grid.scoring.includes('实物')?'以实物宏平均 F1 排序':'以宏平均 F1 排序，各类同等重要';
    return <div className="study-preview profile-comparison">
      {search?<><strong>哪种模型更适合这批数据？</strong>
        <p>用原谱和 {String(study.analysis_variant)} 分别建模，按相同分组验证。</p></>:
        <strong>原谱与 {String(study.analysis_variant)}，哪种更适合这批数据？</strong>}
      <p>{method} · {grid.grouping.replace('项目 CSV ','')} · {grid.folds} 折验证 · 共 {grid.prepCount*grid.modelCount} 个候选</p>
      {search&&typeof study.analysis_groups==='number'&&<p>沿用 {study.analysis_groups} 个训练组，不重新划分测试集。</p>}
      <p>{score}。只用训练集，正式训练需另行确认。</p>
      {advice}{grid.planNotice&&<p>{grid.planNotice}</p>}
      <details className="draft-details"><summary>查看参数与评分规则</summary>
        <Choices title="模型参数" count={grid.modelCount} rows={grid.models}/>
        <p>分折种子 {grid.seed} · {grid.scoring}</p>
        {study.study_sampling&&<p>{String(study.study_sampling)}</p>}
        <p>{grid.notice}</p>{grid.hint&&<p>{grid.hint}</p>}
      </details>
    </div>;
  }
  return <div className="study-preview">
    <div className="study-totals">
      <div><b>{grid.prepCount*grid.modelCount} 个候选</b><span>{grid.prepCount} 组预处理 × {grid.modelCount} 组模型</span></div>
      <div><b>{grid.folds} 折交叉验证</b><span>{grid.scoring} · 种子 {grid.seed}</span></div>
    </div>
    <dl className="study-context">
      <div><dt>分组</dt><dd>{grid.grouping}</dd></div>
      {study.study_sampling&&<div><dt>取谱</dt><dd>{String(study.study_sampling)}</dd></div>}
      {grid.source&&<div><dt>来源</dt><dd>归档实验 {grid.source}</dd></div>}
    </dl>
    {advice}
    {grid.hint&&<p className="draft-advice">{grid.hint}</p>}
    {grid.planNotice&&<p className="draft-todo">{grid.planNotice}</p>}
    <Choices title="预处理候选" count={grid.prepCount} rows={grid.preparations}/>
    <Choices title="模型候选" count={grid.modelCount} rows={grid.models}/>
    <details className="draft-details"><summary>仅使用训练集 · 查看评价与排序规则</summary><p>{grid.notice}</p></details>
  </div>;
}
