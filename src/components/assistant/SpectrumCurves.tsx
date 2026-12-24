import { useEffect, useState } from 'react';
import { agent } from './api';
import type { AssistantSession } from './useSession';
import type { Scalars } from './sse';

type Line = { axis?:number[]|null; name:string; unit:string; parameters:string; values:number[] };
export type TrialView = {
  axis:number[]; axis_unit:'nm'|'波段序号'; scope:string; paired:number; sampled:number;
  lines:Line[]; expires_in:number;
};

const colors = ['#657483','#087e78','#bc5520','#7950aa','#97630a','#2169a6'];
const tick = (v:number) => Number(v.toPrecision(5)).toString();

function plotKey(view:TrialView,line:Line) {
  return JSON.stringify([line.unit,line.axis??view.axis]);
}

function Plot({view,group}:{view:TrialView;group:string}) {
  const series = view.lines.filter(line=>plotKey(view,line)===group);
  const axis=series[0].axis??view.axis;
  const unit=series[0].unit;
  const [sample, setSample] = useState(Math.floor(axis.length/2));
  const values = series.flatMap(line=>line.values);
  const lo = Math.min(...values), hi = Math.max(...values);
  const x = (v:number) => axis.length===1 ? 305 : 76+458*(v-axis[0])/(axis[axis.length-1]-axis[0]);
  const y = (v:number) => hi===lo ? 98 : 176-156*(v-lo)/(hi-lo);
  return <div style={{marginTop:10}}>
    <strong>{unit}</strong>
    <svg viewBox="0 0 570 218" style={{width:'100%',display:'block'}} role="img"
      aria-label={unit+'逐波段中位数，横轴为'+view.axis_unit}>
      {(hi===lo?[lo]:[hi,(hi+lo)/2,lo]).map((v,i)=><g key={i}>
        <path d={`M76 ${y(v)}H534`} stroke="currentColor" opacity=".18"/>
        <text x={70} y={y(v)+5} textAnchor="end" fill="currentColor" fontSize={13}>{tick(v)}</text>
      </g>)}
      {series.map(line=><polyline key={line.name} fill="none"
        points={line.values.map((v,i)=>x(axis[i])+','+y(v)).join(' ')}
        strokeWidth={1.8} stroke={colors[view.lines.indexOf(line)]} strokeDasharray={line.name==='输入'?'5 3':undefined}/>)}
      <path d={`M${x(axis[sample])} 16V180`} stroke="currentColor" opacity=".4"/>
      {series.map(line=><circle key={line.name} cx={x(axis[sample])} cy={y(line.values[sample])} r="3.5"
        fill={colors[view.lines.indexOf(line)]}/>)}
      {[...new Set([axis[0],axis[axis.length-1]])].map(v=><text key={v} x={x(v)} y={203}
        textAnchor="middle" fontSize={14} fill="currentColor">{tick(v)}</text>)}
      <text x={305} y={203} fontSize={14} textAnchor="middle" fill="currentColor">{view.axis_unit}</text>
    </svg>
    <label>读数 · {tick(axis[sample])} {view.axis_unit}
      <input type="range" style={{width:'100%'}} min={0} max={axis.length-1} value={sample}
        onChange={e=>setSample(Number(e.target.value))}/>
    </label>
    {series.map(line=><div key={line.name}>
      <b style={{color:colors[view.lines.indexOf(line)]}}>{line.name} {tick(line.values[sample])}</b> · {line.parameters}
    </div>)}
  </div>;
}

export default function SpectrumCurves({session,summary}:{session:AssistantSession;summary:Scalars}) {
  const sid=session.active?.id;
  const group=summary.preprocess_group;
  const busy=session.state.busy || session.active?.request?.status==='running';
  const identity=JSON.stringify(session.workspace);
  const low=summary.nm_low, high=summary.nm_high;
  const step=typeof summary.view_step==='number'?summary.view_step:undefined;
  const key=JSON.stringify([sid,group,identity,session.active?.history_watermark,low,high,step]);
  const [result,setResult]=useState<{key:string;data?:TrialView}>();
  useEffect(()=>{
    setResult(undefined);
    if (!sid || busy || typeof group!=='string') return;
    let live=true, timer:number|undefined;
    const range:[number,number]|undefined=typeof low==='number' && typeof high==='number' ? [low,high] : undefined;
    void agent.preprocessTrial(sid,group,JSON.parse(identity),range,step).then(data=>{
      if (!live) return;
      setResult({key,data});
      timer=window.setTimeout(()=>setResult({key}),data.expires_in*1000);
    }).catch(()=>{if(live) setResult({key});});
    return ()=>{live=false;window.clearTimeout(timer);};
  },[sid,busy,key,group,identity,low,high,step]);
  if (busy || result?.key!==key) return <p role="status">正在核对本次曲线来源…</p>;
  const view=result.data;
  if (!view) return <p role="status">曲线已过期、来源变化或未完整发布，请重新试算。</p>;
  return <figure style={{margin:0,width:'100%',maxWidth:680,overflowWrap:'anywhere'}}>
    <figcaption>{view.scope} · 配对 {view.paired}/{view.sampled} 条 · 逐谱处理后取各波段中位数</figcaption>
    {[...new Set(view.lines.map(line=>plotKey(view,line)))].map(group=><Plot key={key+group} view={view} group={group}/>)}
  </figure>;
}
