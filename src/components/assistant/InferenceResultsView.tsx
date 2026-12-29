import { useEffect, useMemo, useRef, useState } from 'react';
import { agent, type InferenceResult } from './api';
import {spectralTables,type PredictionOrder,type PredictionView} from './spectral-table-api';
import {requestError} from './sse';
import {projectResults} from '../project-results/api';

import RegionVote,{type VoteMode} from './RegionVote';

type Row = InferenceResult['files'][number];
export type OpenInferenceView = (result:InferenceResult,fileIndex?:number,voting?:VoteMode)=>void;
const reasons:Record<string,string>={brightness:'亮度阈值排除',side_edges:'左右边缘屏蔽',
  quality_or_neighborhood:'质量或邻域无效',image_boundary:'图像外边界'};
const labels = (result:InferenceResult) => Object.keys(result.classes).sort((a,b)=>Number(a)-Number(b));
const path = (row:Row) => row.relative_path || row.name;
const num = (value:number) => value.toLocaleString();
const none = '无已分类样本';
const percent = (part:number,total:number) => total > 0 ? (100*part/total).toFixed(2)+'%' : '—';

function majority(row:Row, ids:string[]) {
  let best: string|null = null;
  let count = 0;
  for(const id of ids){
    const value = row.counts[id]??0;
    if(value>count){ best=id; count=value; }
  }
  if(best!==null&&ids.some(id=>id!==best&&row.counts[id]===count))return 'tie';
  return best;
}

export function InferenceSummary({result}:{result:InferenceResult}) {
  const counts=result.files?.map(row=>row.row_counts?.matched_truth_rows)??[];
  const noTruth=counts.length>0&&counts.every(value=>value===0);
  const score=noTruth?undefined:result.metrics;
  const origin=<p>模型 {result.model_id?.slice(0,8)??'未记录'} · 预测任务 {result.run_id?.slice(0,8)??'未记录'}
    {result.kind==='csv'&&' · 独立实物数量未知'}<br/>{result.note}</p>;
  if(result.task_type==='regression'){
    const d=result.distribution;
    return <section><h4>{result.target_name||'连续值'}{result.target_unit&&'（'+result.target_unit+'）'} · 连续预测分布</h4>
      {origin}
      {score?.rmse!=null&&<p>推理真值对照 · {score.n} 条
        {score.r2!=null&&' · R² '+score.r2.toFixed(4)} · RMSE {score.rmse.toFixed(4)}
        {score.mae!=null&&' · MAE '+score.mae.toFixed(4)} · 残差为预测减实测</p>}
      {d&&<><p>{d.n} 条 · 均值 {d.mean.toFixed(4)} · 标准差 {d.std.toFixed(4)}</p>
      <p>最小 / P5 / 中位数 / P95 / 最大 · {[d.min,d.p5,d.median,d.p95,d.max].map(v=>v.toFixed(4)).join(' / ')}</p></>}</section>;
  }
  const ids = labels(result);
  const count:Record<string,number> = {}, votes:Record<string,number> = {}, excludedByReason:Record<string,number> = {};
  let classified = 0, excluded = 0, unvoted = 0;
  for(const row of result.files){
    classified += row.classified;
    excluded += row.excluded;
    const winner = majority(row,ids);
    if(winner===null)unvoted++;
    else votes[winner]=(votes[winner]??0)+1;
    for(const id of ids)count[id]=(count[id]??0)+(row.counts[id]??0);
    for(const [reason,value] of Object.entries(row.exclusion_counts??{})){
      excludedByReason[reason]=(excludedByReason[reason]??0)+value;
    }
  }
  const unit = result.kind==='envi'?'像元':'条光谱';
  const images=result.kind==='envi';
  return <section aria-label="推理批次汇总">
    {origin}
    {score?.accuracy!=null&&<><p>推理真值对照 · {score.n} 条 · 准确率 {percent(score.correct,score.n)}
      {score.macro_f1!=null&&' · 宏平均 F1 '+score.macro_f1.toFixed(4)}</p>
      {score.confusion&&<div className="experiment-table"><table><caption>混淆矩阵（计数）</caption>
        <thead><tr><th>真值 ↓ ／预测 →</th>{score.confusion_labels.map(id=><th key={id}>{result.classes[id]}</th>)}</tr></thead>
        <tbody>{score.confusion.map((row,i)=><tr key={i}><th>{result.classes[score.confusion_labels[i]]}</th>
          {row.map((v,j)=><td key={j}>{v}</td>)}</tr>)}</tbody>
      </table></div>}</>}
    <p><strong>{num(result.files.length)} 个{result.kind==='csv'?'输入表':'文件'}</strong> · 已分类 {num(classified)} {unit} · 未分类 {num(excluded)} {unit}</p>
    {result.kind==='envi' && <p>已分类覆盖率 <strong>{percent(classified,classified+excluded)}</strong> · 按全部输入像元计算。多数票仅汇总已分类像元，不能用作准确率。</p>}
    {result.training_unit_note&&<p>{result.training_unit_note}</p>}
    {Object.keys(excludedByReason).length>0&&<p>未分类原因 · {Object.entries(excludedByReason)
      .map(([key,value])=>(reasons[key]??key)+' '+num(value)).join('，')}</p>}
    <div className="experiment-table"><table>
      <thead><tr><th>类别</th><th>已分类数量</th><th>占已分类比例</th><th>多数票文件数</th></tr></thead>
      <tbody>{ids.map(id=><tr key={id}><th>{result.classes[id]}</th><td>{num(count[id]??0)}</td>
        <td>{classified?((count[id]??0)/classified*100).toFixed(2)+'%':'—'}</td><td>{num(votes[id]??0)}</td></tr>)}
        {votes.tie>0&&<tr><th>最高票并列</th><td>—</td><td>—</td><td>{num(votes.tie)}</td></tr>}
        {unvoted>0&&<tr><th>{images?'无已分类像元':none}</th><td>—</td><td>—</td><td>{num(unvoted)}</td></tr>}</tbody>
    </table></div>
  </section>;
}

function rowUnits({row_counts:counts}:Row) {
  if(!counts)return null;
  return <small> · {counts.spectrum_rows} 行光谱{counts.distinct_sample_ids!=null&&` · ${counts.distinct_sample_ids} 个不同样品编号`}
    {counts.source_count!=null&&` · ${counts.source_count} 个来源编号`}
    {counts.batch_count!=null&&` · ${counts.batch_count} 个批次`}
    {counts.region_count!=null&&` · ${counts.region_count} 个区域`}{counts.matched_truth_rows!=null
      ?' · '+counts.matched_truth_rows+' 行匹配真值':' · 真值匹配数未知'}</small>;
}

export function InferenceFileTable({result,rows,onSelect,selected}:{result:InferenceResult;rows:Row[];
  onSelect?:(row:Row)=>void;selected?:number}) {
  if(result.task_type==='regression')return <ul>{rows.map(row=><li key={row.file_index}>
    {onSelect?<button type="button" onClick={()=>onSelect(row)} aria-pressed={selected===row.file_index}>{path(row)}</button>:path(row)} · {row.classified} 条预测{rowUnits(row)}</li>)}</ul>;
  const ids = labels(result);
  return <div className="experiment-table prediction-files"><table><caption>按文件统计的分类数量</caption>
    <thead><tr><th>{result.kind==='csv'?'输入表':'文件'}</th><th>多数票</th>
      {result.kind==='envi'&&<><th title="最高票类别占该图已分类像元的比例">最高票占比</th><th title="已分类像元占该图总像元的比例">覆盖率</th></>}
      <th>总数</th><th>已分类</th><th>未分类</th>{ids.map(id=><th key={id}>{result.classes[id]}</th>)}</tr></thead>
    <tbody>{rows.map(row=>{
      const winner = majority(row,ids);
      return <tr key={row.file_index}><th>{onSelect
        ?<button type="button" onClick={()=>onSelect(row)} aria-pressed={selected===row.file_index}>{path(row)}</button>
        :path(row)}{rowUnits(row)}</th><td>{winner===null?(result.kind==='envi'?'无已分类像元':none):winner==='tie'?'最高票并列':result.classes[winner]}</td>
        {result.kind==='envi'&&<><td>{winner===null?'—':percent(winner==='tie'?Math.max(...Object.values(row.counts)):row.counts[winner],row.classified)}</td><td>{percent(row.classified,row.total)}</td></>}
        <td>{num(row.total)}</td>
        <td>{num(row.classified)}</td><td>{num(row.excluded)}</td>{ids.map(id=><td key={id}>{num(row.counts[id]??0)}</td>)}</tr>;
    })}</tbody>
  </table></div>;
}

type ViewerProps={sessionId:string;result:InferenceResult;projectId?:string;voting?:VoteMode;onAnnotate?:()=>void};
function FileImages({sessionId,result,row,projectId,voting,onAnnotate}:ViewerProps&{row:Row}) {
  const [images,setImages] = useState<{input?:string;prediction?:string}>({});
  const [failed,setFailed] = useState<string[]>([]);
  const {model_id,run_id} = result;
  const index = row.file_index;
  const hasInput = !!row.preview_wavelengths_nm;
  useEffect(()=>{
    let active = true;
    for(const kind of (hasInput?['input','prediction']:['prediction']) as ('input'|'prediction')[]){
      void (projectId?projectResults.plot(projectId,run_id,`${kind}-${index}.png`,'inference'):agent.inferencePlot(sessionId,model_id,run_id,index,kind))
        .then(value=>{if(active)setImages(previous=>({...previous,[kind]:'data:image/png;base64,'+value.png_base64}));})
        .catch(()=>{if(active)setFailed(previous=>[...previous,kind]);});
    }
    return ()=>{active=false;};
  },[sessionId,model_id,run_id,index,hasInput,projectId]);
  const image = (kind:'input'|'prediction',title:string) => <figure><figcaption>{title}</figcaption>
    {images[kind]?<img className="experiment-plot" src={images[kind]} alt={title}/>
      :<p>{failed.includes(kind)?'读取失败或校验未通过。':'正在读取预览…'}</p>}
  </figure>;
  return <section aria-label="当前图像详情">
    <h3>{path(row)}</h3>
    <div aria-label="分类图图例">
      {result.background_colors&&result.foreground?.mode==='brightness_edges'&&<span className="inference-legend">
        <span style={{backgroundColor:result.background_colors.brightness}}/>低亮度筛除</span>}
      {labels(result).map(id=><span key={id} className="inference-legend"><span style={{backgroundColor:result.colors[id]}}/>{result.classes[id]}</span>)}
      <span className="inference-legend"><span style={{backgroundColor:result.background_colors?.other??'#e0e0e0'}}/>边缘或无效像元</span>
    </div>
    {result.task_type==='classification'&&sessionId?
      <RegionVote sessionId={sessionId} result={result} row={row} initial={voting} onAnnotate={onAnnotate}
        input={hasInput?image('input','输入伪彩'):<p>此归档没有输入伪彩。</p>} prediction={image('prediction','逐像元分类')}/>:
      <><div className="inference-image-pair">{hasInput?image('input','输入伪彩'):<p>此归档没有输入伪彩。</p>}
        {image('prediction','逐像元分类')}</div>
        {!sessionId&&result.task_type==='classification'&&<p>请回到来源对话，再打开此记录按区域投票。</p>}</>}
    {row.preview_wavelengths_nm&&<p>伪彩通道 {row.preview_wavelengths_nm.map(value=>value.toFixed(2)).join('／')} nm</p>}
    {row.region&&<p>推理子区域：行 {row.region.row_start}–{row.region.row_end}，列 {row.region.col_start}–{row.region.col_end}（输出 {row.region.shape.join(' × ')} ／ 原图 {row.region.full_shape.join(' × ')}）
      {row.region.training_overlap_pixels===0?' · 与模型训练标注区无重叠':row.region.training_overlap_pixels!=null
        ?` · 注意：与模型训练标注区重叠 ${row.region.training_overlap_pixels} 像元`:' · 与训练标注区的重叠情况未核验'}</p>}
    {row.edges&&<p>尺寸 {row.shape?.join(' × ')} · 左／右屏蔽 {row.edges.left}／{row.edges.right} 列</p>}
    {row.exclusion_counts&&<div className="experiment-table"><table><caption>未分类像元原因</caption><tbody>
      {Object.entries(row.exclusion_counts).map(([key,value])=><tr key={key}><th>{reasons[key]??key}</th><td>{num(value)}</td></tr>)}
    </tbody></table></div>}
  </section>;
}

export default function InferenceViewer({sessionId,result,fileIndex,projectId,voting,onAnnotate}:ViewerProps&{fileIndex?:number}) {
  const [search,setSearch] = useState('');
  const [vote,setVote] = useState('');
  const [page,setPage] = useState(()=>Math.max(0,Math.floor(result.files.findIndex(row=>row.file_index===fileIndex)/20)));
  const [selected,setSelected] = useState<number|undefined>(fileIndex??result.files[0]?.file_index);
  const ids = useMemo(()=>labels(result),[result]);
  const rows = useMemo(()=>{
    const query = search.trim().toLowerCase();
    return result.files.filter(row=>path(row).toLowerCase().includes(query)
      && (result.task_type==='regression'||!vote||(majority(row,ids)??'none')===vote));
  },[result,search,vote,ids]);
  const row = rows.find(item=>item.file_index===selected) ?? rows[page*20];
  return <section aria-label="推理文件查看器">
    <div className="work-actions">
      <input placeholder="搜索目录或文件名" aria-label="搜索目录或文件名" value={search}
        onChange={event=>{setSearch(event.target.value);setPage(0);setSelected(undefined);}}/>
      {result.task_type!=='regression'&&<select aria-label="筛选多数票类别" value={vote} onChange={event=>{setVote(event.target.value);setPage(0);setSelected(undefined);}}>
        <option value="">全部多数票</option>{ids.map(id=><option key={id} value={id}>{result.classes[id]}</option>)}
        <option value="tie">最高票并列</option>
        <option value="none">{result.kind==='envi'?'无已分类像元':none}</option>
      </select>}
    </div>
    {rows.length>0?<InferenceFileTable result={result} rows={rows.slice(page*20,page*20+20)}
      selected={row?.file_index} onSelect={item=>setSelected(item.file_index)}/>:<p>没有符合条件的文件。</p>}
    <div className="work-actions">
      <button disabled={page===0} onClick={()=>{setPage(page-1);setSelected(undefined);}}>上一页</button>
      <span>{rows.length?('第 '+(page+1)+' / '+Math.ceil(rows.length/20)+' 页 · '+rows.length+' 个文件'):'0 个文件'}</span>
      <button disabled={(page+1)*20>=rows.length} onClick={()=>{setPage(page+1);setSelected(undefined);}}>下一页</button>
    </div>
    {result.kind!=='envi'&&row&&<PredictionTable key={result.run_id+':'+row.file_index} result={result} row={row}/>}
    {result.kind==='envi'&&row&&<FileImages key={[sessionId,result.run_id,row.file_index,voting].join(':')} voting={voting} onAnnotate={onAnnotate} sessionId={sessionId} result={result} row={row} projectId={projectId}/>}
  </section>;
}

const predictionColumns:Record<string,string>={
  row_id:'行标识',sample_id:'样品编号',source_id:'来源编号',index:'原行号（从 0 开始）',
  class_id:'类别编号',class_name:'预测类别',true_class:'真实类别',prediction:'预测值',
  measured:'实测值',residual:'残差（预测减实测）',target_name:'回归目标',target_unit:'目标单位',
};

export function PredictionRows({data}:{data:PredictionView}){
  if(!data.rows.length)return <p>没有符合条件的预测记录。</p>;
  return <div className="spectral-preview"><table>
    <thead><tr>{data.columns.map(key=><th key={key} title={key}>
      {predictionColumns[key]??key.replace(/^response_/,'模型分数 · ')}</th>)}</tr></thead>
    <tbody>{data.rows.map(row=><tr key={row.index}>{data.columns.map(key=>{
      const value=row[key];
      return <td key={key} title={value==null?undefined:String(value)}>
        {typeof value==='number'&&(['prediction','measured','residual'].includes(key)||key.startsWith('response_'))
          ?Number(value.toPrecision(7)):value??'—'}
      </td>;
    })}</tr>)}</tbody>
  </table></div>;
}

function PredictionTable({result,row}:{result:InferenceResult;row:Row}){
  const [offset,setOffset]=useState(0);
  const [limit,setLimit]=useState(50);
  const [input,setInput]=useState('');
  const [search,setSearch]=useState('');
  const [label,setLabel]=useState('');
  const [sort,setSort]=useState<PredictionOrder>('row');
  const [data,setData]=useState<PredictionView>();
  const [error,setError]=useState('');
  const token=useRef(0);
  const {model_id,run_id}=result;
  const {file_index}=row;
  useEffect(()=>{
    const id=++token.current;
    setData(undefined);
    setError('');
    void spectralTables.viewInferencePredictions({model_id,run_id,file_index,offset,limit,
      search:search||undefined,label_filter:label||undefined,sort_by:sort})
      .then(page=>{if(id===token.current)setData(page);})
      .catch(reason=>{if(id===token.current)setError(requestError(reason));});
    return ()=>{token.current++;};
  },[model_id,run_id,file_index,offset,limit,search,label,sort]);
  const regression=data?data.task_type==='regression':result.task_type==='regression';
  const classes=data?.classes??Object.values(result.classes);
  return <section className="spectral-viewer" aria-label="逐条预测结果">
    <h3>逐条预测结果 · {path(row)}</h3>
    <form className="sv-tools" onSubmit={e=>{e.preventDefault();setOffset(0);setSearch(input.trim());}}>
      <input type="search" placeholder="搜索样品编号、行号或类别" aria-label="搜索样品编号、行号或类别"
        value={input} onChange={e=>setInput(e.target.value)}/>
      <button type="submit">搜索</button>
      {regression?<select aria-label="预测值排序" value={sort}
        onChange={e=>{setOffset(0);setSort(e.target.value as PredictionOrder);}}>
        <option value="row">按原行顺序</option>
        <option value="prediction_desc">预测值从高到低</option>
        <option value="prediction_asc">预测值从低到高</option>
      </select>:<select aria-label="筛选预测类别" value={label} onChange={e=>{setOffset(0);setLabel(e.target.value);}}>
        <option value="">全部预测类别</option>{classes.map(name=><option key={name}>{name}</option>)}
      </select>}
      <label>每页 <select value={limit} onChange={e=>{setOffset(0);setLimit(Number(e.target.value));}}>
        {[20,50,100].map(size=><option key={size}>{size}</option>)}</select> 条</label>
    </form>
    {error?<p role="alert">{error}</p>:data?<><p>命中 {data.filtered_rows} 条，共 {data.total_rows} 条</p>
      <PredictionRows data={data}/>
      <div className="sv-tools">
        <button disabled={!offset} onClick={()=>setOffset(Math.max(0,offset-limit))}>上一页</button>
        <span>第 {data.filtered_rows?offset+1:0}–{offset+data.rows.length} 条</span>
        <button disabled={offset+limit>=data.filtered_rows} onClick={()=>setOffset(offset+limit)}>下一页</button>
      </div>
    </>:<p role="status">正在读取逐条预测…</p>}
  </section>;
}
