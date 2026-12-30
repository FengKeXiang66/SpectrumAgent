import { useState } from 'react';
import { agent, type ExperimentResult, type ExperimentScore, type ImageErrors } from './api';

type Props = {sessionId:string;projectId?:string;result:ExperimentResult;score:ExperimentScore;role:'train'|'test';unit:string};
const metric = (value:number|null) => value==null?'未定义':value.toFixed(6);

type ImageRow = ImageErrors['rows'][number];

// Combine counts before taking the ratio when one image has several true classes.
function imageTotals(rows:ImageRow[],name:(label:number)=>string) {
  const totals=new Map<number,Pick<ImageRow,'index'|'number'|'name'|'n'|'correct'|'wrong'>&{errors:string[]}>();
  for(const row of rows) {
    const item=totals.get(row.index)??{index:row.index,number:row.number,name:row.name,
      n:0,correct:0,wrong:0,errors:[] as string[]};
    item.n+=row.n;
    item.correct+=row.correct;
    item.wrong+=row.wrong;
    for(const target of row.destinations)item.errors.push(`${name(row.label)} → ${name(target.label)} × ${target.count}`);
    totals.set(row.index,item);
  }
  return [...totals.values()].sort((a,b)=>b.wrong-a.wrong||a.index-b.index);
}

export default function ClassScores({sessionId,projectId,result,score,role,unit}:Props) {
  const [selected,setSelected]=useState<number|'all'|null>(null);
  const [data,setData]=useState<ImageErrors|null>(null);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState(false);
  const [limit,setLimit]=useState(20);
  const available=result.image_error_roles?.includes(role);
  const name=(label:number)=>result.classes[String(label)]??String(label);

  async function show(label:number|'all') {
    setSelected(label);
    setLimit(20);
    if(data||loading)return;
    setLoading(true);
    setError(false);
    try {
      const next=await agent.experimentImageErrors(projectId??sessionId,result.experiment_id,role,!!projectId);
      if(next.role!==role||next.n!==score.n||next.correct!==score.correct||
        next.evaluation_unit!==score.evaluation_unit||next.purpose!==score.purpose)throw Error();
      setData(next);
    } catch {setError(true);}
    finally {setLoading(false);}
  }

  const rows=selected==='all'?imageTotals(data?.rows??[],name):
    (data?.rows??[]).filter(row=>row.label===selected).map(row=>({...row,
      errors:row.destinations.map(target=>`${name(target.label)} × ${target.count}`)}));
  return <>
    <div className="experiment-table"><table>
      <caption>各类别指标{available&&<button type="button" aria-pressed={selected==='all'} onClick={()=>show('all')}>查看全部原图</button>}</caption>
      <thead><tr><th>类别</th><th>真值观测数</th><th>错分数</th><th>精确率</th><th>召回率</th><th>F1</th></tr></thead>
      <tbody>{score.per_class.map(row=>{
        const i=score.confusion_labels.indexOf(row.label);
        return <tr key={row.label}>
          <th scope="row">{available&&row.support>0?
            <button type="button" aria-pressed={selected===row.label} aria-label={`查看${row.name}逐图明细`}
              onClick={()=>show(row.label)}>{row.name} ›</button>:row.name}</th>
          <td>{row.support}</td><td>{row.support-score.confusion[i][i]}</td>
          <td>{metric(row.precision)}</td><td>{metric(row.recall)}</td><td>{metric(row.f1)}</td>
        </tr>;
      })}</tbody>
    </table></div>
    {selected!==null&&<section className="image-errors" aria-label="逐图错分明细">
      <div><strong>{role==='train'?'训练集拟合':'测试数据'} · {selected==='all'?'全部类别':name(selected)} · 逐图明细</strong>
        <button type="button" onClick={()=>setSelected(null)}>收起</button></div>
      {loading&&<p role="status">正在核对归档预测和来源记录…</p>}
      {error&&<p role="alert">无法核对这份归档的逐图记录，原指标仍可查看。<button type="button" onClick={()=>show(selected)}>重试</button></p>}
      {data&&<>
        {score.per_class.some(row=>row.label===selected&&row.precision===null)&&
          <p>没有任何{unit}被预测为该类，精确率未定义。</p>}
        <p>按错分数从多到少排列。{selected==='all'?
          `每行汇总一张图中实际参与评价的全部${unit}，准确率按${unit}计。`:
          `每行统计一张图中该真值类别的${unit}，召回率为判对数占真值数的比例。`}</p>
        <div className="experiment-table"><table>
          <thead><tr><th>原图</th><th>{selected==='all'?'观测数':'真值数'}</th><th>判对</th><th>错分</th><th>{selected==='all'?'准确率':'召回率'}</th><th>错分去向</th></tr></thead>
          <tbody>{rows.slice(0,limit).map(row=><tr key={row.index}>
            <th scope="row">{row.number==null?`第 ${row.index} 个输入`:`#${row.number}`} · {row.name}</th>
            <td>{row.n}</td><td>{row.correct}</td><td>{row.wrong}</td><td>{(100*row.correct/row.n).toFixed(2)}%</td>
            <td>{row.errors.join('、')||'—'}</td>
          </tr>)}</tbody>
        </table></div>
        {rows.length>limit&&<button type="button" onClick={()=>setLimit(limit+20)}>显示更多（剩余 {rows.length-limit} 行）</button>}
      </>}
    </section>}
  </>;
}
