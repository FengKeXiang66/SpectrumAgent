import {useEffect,useRef,useState} from 'react';
import {extractions} from './extraction-api';
import {requestError} from './sse';

type Counts={name:string;total:number;covered:number;rows:number};
export type PatchPlan={
  size:number;recommended:number;meets_goal:boolean;threshold:number;rows:number;covered:number;
  classes:Counts[];images:Counts[];candidates:{size:number;covered:number}[];
};
type Layers={image:string;overlay:string;step:number};

const count=(n:number)=>n.toLocaleString('zh-CN');
const square=(n:number)=>n+'×'+n;
const pct=(n:number,total:number)=>total?(n*100/total).toFixed(1)+'%':'—';

function PatchImage({plan,sessionId,token}:{plan:PatchPlan;sessionId:string;token:string}){
  const [index,setIndex]=useState(0);
  const [layers,setLayers]=useState<Layers>();
  const [error,setError]=useState('');
  const [attempt,retry]=useState(0);
  const [original,setOriginal]=useState(false);
  const [zoom,setZoom]=useState(1);
  const box=useRef<HTMLDivElement>(null);
  const current=plan.images[index];
  const missed=plan.images.map((img,i)=>({img,i})).filter(({img})=>img.covered<img.total);
  const nextMiss=(missed.find(({i})=>i>index)??missed[0])?.i;
  useEffect(()=>{
    let ignore=false;
    extractions.call<Layers>('current',{session_id:sessionId,review_token:token,image_index:index})
      .then(data=>{if(!ignore)setLayers(data);})
      .catch(reason=>{if(!ignore)setError(requestError(reason));});
    return ()=>{ignore=true;};
  },[index,sessionId,token,attempt]);
  function select(next:number){
    if(next===index)return;
    setLayers(undefined);setError('');setIndex(next);
  }
  function center(){
    const el=box.current;
    if(el){
      el.scrollLeft=(el.scrollWidth-el.clientWidth)/2;
      el.scrollTop=(el.scrollHeight-el.clientHeight)/2;
    }
  }
  useEffect(center,[zoom,layers]);
  return <div className="patch-photo">
    <div className="patch-tools">
      <select aria-label="查看采样图片" value={index} onChange={e=>select(Number(e.target.value))}>
        {plan.images.map((image,i)=><option value={i} key={i}>{i+1} / {plan.images.length} · {image.name||'图片 '+(i+1)} · {image.rows} 块{image.total>image.covered?' · 漏 '+(image.total-image.covered):''}</option>)}
      </select>
      <button type="button" disabled={index===0} onClick={()=>select(index-1)}>上一张</button>
      <button type="button" disabled={index===plan.images.length-1} onClick={()=>select(index+1)}>下一张</button>
      <button type="button" aria-pressed={original} onClick={()=>setOriginal(!original)}>{original?'显示采样块':'看原图'}</button>
      <button type="button" aria-label="缩小预览" disabled={zoom===1} onClick={()=>setZoom(zoom/2)}>−</button>
      <span>{zoom}×</span>
      <button type="button" aria-label="放大预览" disabled={zoom===8} onClick={()=>setZoom(zoom*2)}>＋</button>
    </div>
    {layers?<div className="patch-frame" ref={box} tabIndex={0} aria-label="采样块预览，可滚动查看">
      <div style={{width:zoom*100+'%',height:zoom*100+'%'}}>
        <img onLoad={center} src={'data:image/png;base64,'+layers.image} alt="原图伪彩色合成"/>
        {!original&&<img src={'data:image/png;base64,'+layers.overlay} alt="本次采样块和未覆盖区域"/>}
      </div>
    </div>:error?<div role="alert">{error} <button type="button" onClick={()=>{setError('');retry(attempt+1);}}>重试</button></div>:
      <div className="patch-wait" role="status">正在读取本图并核对标注…</div>}
    <div className="patch-legend">
      {!original&&<><span>采样块</span><span>未采样区域</span></>}
      {nextMiss!==undefined&&nextMiss!==index&&<button type="button" onClick={()=>select(nextMiss)}>定位未采样区域</button>}
      <small>本图覆盖 {current.covered}/{current.total} 个区域{layers&&layers.step>1?' · 显示已缩小':''}</small>
    </div>
  </div>;
}

export default function PatchPreview({plan,total,token,sessionId,resize}:{
  plan:PatchPlan;total:number;token:string;sessionId?:string;resize:(size?:number)=>void;
}){
  const {recommended,size,covered,rows,classes,threshold}=plan;
  const choices=[...new Set([recommended-2,recommended,recommended+2,size])].filter(n=>n>=3&&n<=Math.max(31,size)).sort((a,b)=>a-b);
  const lost=classes.filter(c=>!c.rows);
  const low=classes.filter(c=>c.covered*100<c.total*threshold)
    .sort((a,b)=>a.covered/a.total-b.covered/b.total)[0];
  const capacity=plan.candidates.find(c=>c.size===size)?.covered;
  return <section className="patch-preview" aria-label="无重叠块均值预览">
    <div className="patch-stats" aria-live="polite">
      <strong>预计 {count(rows)} 条光谱</strong>
      <span>覆盖 {count(covered)} / {count(total)} 个区域（{pct(covered,total)}）</span>
      <span>未采样 {count(total-covered)} 个</span>
    </div>
    <div className="patch-tools">
      {choices.map(n=><button type="button" aria-pressed={n===size} key={n}
        onClick={()=>{if(n!==size)resize(n===recommended?undefined:n);}}>
        {n===recommended&&plan.meets_goal?'推荐 ':''}{square(n)}</button>)}
      <small>每块取一条平均光谱，完整落在同一区域内。</small>
    </div>
    {!plan.meets_goal&&<small>最小的 3×3 也无法让每类都达到 {threshold}% 覆盖，可改用区域均值。</small>}
    {!rows?<p role="alert">没有符合条件的完整块。请减小边长、检查过滤条件或改用区域均值。</p>:
      lost.length>0?<p role="alert">{lost.map(c=>c.name).join('、')} 没有取到光谱，请检查边长或过滤条件。</p>:
      low&&<small className="patch-caution">{low.name} 覆盖率最低，仅 {pct(low.covered,low.total)}。
        {plan.meets_goal&&size>recommended?'建议试试 '+square(recommended)+'。':'请核对未采样区域。'}</small>}
    {capacity!==undefined&&capacity>covered&&<small>有 {count(capacity-covered)} 个区域能放下完整块，但因上限或过滤未采样。</small>}
    {sessionId&&plan.images.length>0&&<PatchImage key={token} plan={plan} sessionId={sessionId} token={token}/>}
    <details className="sampling-options">
      <summary>查看各类别与推荐依据</summary>
      <table><thead><tr><th>类别</th><th>覆盖区域</th><th>覆盖率</th><th>预计光谱</th></tr></thead>
        <tbody>{classes.map(c=><tr key={c.name}><td>{c.name}</td><td>{c.covered}/{c.total}</td>
          <td>{pct(c.covered,c.total)}</td><td>{count(c.rows)}</td></tr>)}</tbody></table>
      <small>每个区域单独调整网格起点，块之间不重叠。在 3–31 的奇数边长中，优先选每类至少 {threshold}% 的区域都能放下的最大值。预计条数已考虑上限和过滤条件。</small>
      <small>每块得到一条光谱。同一原图的光谱应分在同一组，避免训练集和测试集重复。</small>
    </details>
  </section>;
}
