import { useEffect, useRef, useState } from 'react';
import { agent } from './api';
import type { AssistantSession } from './useSession';
import './bandTrial.css';
import './samTrial.css';

type Plan = {letter:'A'|'B'|'C'|'D';radius:number;minimum:number};
type Result = Plan & {
  count:number; pixels:number; coverage:number; small:number; smallest:number|null; median:number|null; largest:number|null;
  overlap:number; excess:number; duplicates:number; at_limit:boolean; unprocessed:number; removed:number;
  subject_missing:boolean; overlay:string; difference?:string; delta?:number; common?:number; added?:number;
  lost?:number; net?:number; retained?:number; disappeared?:number;
};
type ImageView = {
  number:number; name:string; base:string; width:number; height:number;
  config:{radius:number;minimum:number;density:number;actual:number;limit:number;expanded:boolean;
    single:boolean;background:boolean;raw:number;bands:number[];edited:boolean;saved:boolean};
  rows:(Result | (Plan & {error:string}))[];
};
export type SamTrialView = {
  expires_in:number; current:boolean; scope:'current'|'session'|'intake'; based_on:string|null; small_limit:number;
  images:(ImageView|{number:number;error:string})[];
};
const signed = (value:number) => (value>0?'+':'')+value;
const scopes = {current:'当前图',session:'会话清单',intake:'导入清单'};

function Replay({image,view,session,inspect}:{
  image:ImageView;view:SamTrialView;session:AssistantSession;inspect:string;
}) {
  const {config:c,rows} = image;
  const [letter,choose] = useState([...inspect].find(x=>x!=='A') ?? inspect[0] ?? 'A');
  const [mode,setMode] = useState(inspect.length>1?'difference':'overlay');
  const [zoom,setZoom] = useState(1);
  const dialog = useRef<HTMLDialogElement>(null);
  const active = rows.find(row=>row.letter===letter) ?? rows[0];
  const baseline = rows[0];
  const controls = <div className="band-controls">
    {rows.map(row=><button type="button" key={row.letter} aria-pressed={active===row}
      onClick={()=>choose(row.letter)}>{row.letter} · {row.radius}/{row.minimum}</button>)}
    <select aria-label="图层" value={mode} onChange={e=>setMode(e.target.value)}>
      <option value="overlay">整图叠加</option><option value="difference">相对 A 的差异</option><option value="base">伪彩底图</option>
    </select>
  </div>;
  const legend = mode==='difference' ? <div className="sam-key">
    <span>共同保留</span><span>新增</span><span>消失</span> · 当前 {active.letter} 相对 A
  </div> : mode==='overlay' ? <div className="sam-key"><span>保留区域并集</span></div> : null;
  const layer = 'error' in active ? undefined : mode==='difference' ? active.difference : mode==='overlay' ? active.overlay : undefined;
  const picture = <div className="band-layers">
    <img alt={image.name+' 原任务伪彩底图'} src={'data:image/jpeg;base64,'+image.base}/>
    {layer && <img alt={active.letter+(mode==='difference'?' 与 A 的差异':' 整图轮廓')} src={'data:image/png;base64,'+layer}/>}
  </div>;
  const unavailable = 'error' in active ? active.error : mode==='difference' && !layer ? '基准 A 不可用，无法计算差异。' : '';
  const fill = (field:string)=>session.editComposer('基于最新组 SAM 方案 '+active.letter+'，其他参数保持不变，把'+field+'改为');
  return <>
    <strong>{image.name} · {image.width} × {image.height} · 已核验 {c.raw} 个原始掩膜</strong>
    <div>原内缩 {c.radius} px · 最小面积 {c.minimum} px² · 每边请求 {c.density} / 实际 {c.actual}
      {c.density===32?'（历史）':''}</div>
    <div className="sam-table">
      {rows.map((row,i)=>{
        const equal = rows.slice(0,i).find(r=>r.radius===row.radius && r.minimum===row.minimum);
        return <button key={row.letter} type="button" aria-pressed={active===row} onClick={()=>choose(row.letter)}>
          <strong>{row.letter}{i===0?' 基准':''} · {row.radius} px / {row.minimum} px²</strong>
          {equal && <small>与 {equal.letter} 参数相同</small>}
          {'error' in row ? <span>{row.error}</span> : <>
            <span>{row.count} 区 · {row.pixels} px（{(100*row.coverage).toFixed(2)}%）</span>
            {row.net != null ? <span>新增 {row.added} · 消失 {row.lost} · 净 {signed(row.net)} px</span> : <span>A 不可比</span>}
            <span>小区域 {row.small}{row.at_limit?' · 达上限':''}</span>
          </>}
        </button>;
      })}
    </div>
    <details className="sam-detail" open={!!inspect}>
      <summary>查看整图、同位置差异与统计</summary>
      {controls}
      {unavailable ? <div role="status">{unavailable}</div> : <>
        {legend}
        <button type="button" className="sam-open" onClick={()=>dialog.current?.showModal()}>
          {picture}放大查看 · 可在同一位置切换字母
        </button>
      </>}
      {'error' in active ? <div>{active.error}</div> : <>
        <div>面积最小 / 中位 / 最大（px²） {active.smallest ?? '—'} / {active.median ?? '—'} / {active.largest ?? '—'}</div>
        {active.net != null && !('error' in baseline) && <div>相对 A 区域数 {signed(active.delta!)} · 交集 {active.common} px ·
          A 的小区域 {baseline.small} 个，同源保留 {active.retained}、消失 {active.disappeared}</div>}
        <div>重叠候选 {active.overlap} · 重复计入 {active.excess} px（并集已扣除） · 去重剔除 {active.duplicates} ·
          背景剔除 {active.removed} · 上限 {c.limit}{c.expanded?'（已扩展）':''} · 未处理 {active.unprocessed}</div>
        {active.subject_missing && <div className="band-warning">未找到单物主体，沿用正式过滤的回退结果。</div>}
      </>}
      <div>伪彩原始索引 {c.bands.join(' / ')} · 单物{c.single?'开':'关'} · 背景过滤{c.background?'开':'关'}
        {c.edited?' · 已有人工调整':''}{c.saved?' · 有保存记录':''}</div>
    </details>
    {view.current && !('error' in active) && <div className="band-controls">
      <span>基于 {active.letter} 填写追问</span>
      {['内缩半径','最小区域面积'].map(label=><button key={label} type="button"
        disabled={!session.canSend || !!session.content} onClick={()=>fill(label)}>{label}</button>)}
    </div>}
    <div className="band-note">小区域 ≤ {view.small_limit} px²，按 A 的原始掩膜索引追踪。整图重放不扣草稿、人工决定和已保存区域，实际可写面积未知。不能据此判断物体数或准确率。</div>
    <dialog className="band-dialog" ref={dialog} aria-label="SAM 整图对照">
      <div className="band-controls"><strong>{image.name} · 缓存轮廓重放，未改画布</strong>
        <button type="button" onClick={()=>dialog.current?.close()}>关闭</button></div>
      {controls}{legend}
      <label>缩放 {zoom}× <input type="range" min={1} max={8} step={0.5} value={zoom}
        onChange={e=>setZoom(Number(e.target.value))}/></label>
      {unavailable && <div role="status">{unavailable} 下方仅显示底图。</div>}
      <div className="band-viewport"><div style={{width:zoom*100+'%'}}>{picture}</div></div>
    </dialog>
  </>;
}

export default function SamTrialCard({session,group,initial,inspected}:{
  session:AssistantSession;group:string;initial:boolean;inspected:unknown;
}) {
  const [open,setOpen]=useState(initial);
  const [retry,setRetry]=useState(0);
  const [index,select]=useState(0);
  const [result,setResult]=useState<{key:string;data?:SamTrialView}>();
  const sid=session.active?.id;
  const busy=session.state.busy || session.active?.request?.status==='running';
  const identity=JSON.stringify(session.workspace);
  const key=JSON.stringify([sid,group,identity,session.active?.history_watermark,retry]);
  useEffect(()=>{
    setResult(undefined);
    if (!open || busy || !sid) return;
    let live=true, timer:number|undefined;
    void agent.samTrial(sid,group,JSON.parse(identity)).then(data=>{
      if (!live) return;
      setResult({key,data});
      timer=window.setTimeout(()=>setResult({key}),data.expires_in*1000);
    }).catch(()=>{if(live) setResult({key});});
    return ()=>{live=false;window.clearTimeout(timer);};
  },[open,busy,sid,key,group,identity]);
  const view=result?.key===key ? result.data : undefined;
  const image=view?.images[index];
  return <details className="band-trial sam-card" open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>SAM · 缓存轮廓重放，未改画布</summary>
    {busy || result?.key!==key ? <div role="status">正在等待回执并核对来源…</div> :
      !view || !image ? <div role="status">结果已过期、依据变化或未完整发布。历史统计仅供核对。
        <button type="button" onClick={()=>setRetry(n=>n+1)}>重新读取</button></div> :
      <>
        <div>{scopes[view.scope]} · 全部方案可比 {view.images.filter(img=>!('error' in img) && img.rows.every(r=>!('error' in r))).length}/{view.images.length} 张
          {view.based_on?' · A 复现原 '+view.based_on:''}{!view.current?' · 历史组':''}</div>
        {view.scope!=='current' && <div className="band-controls">{view.images.map((img,i)=>
          <button type="button" key={img.number} aria-pressed={i===index} onClick={()=>select(i)}>
            第{img.number}张{'error' in img?' · 不可比':''}</button>)}</div>}
        {'error' in image ? <div className="band-warning">{image.error}</div> :
          <Replay key={image.number} image={image} view={view} session={session} inspect={typeof inspected==='string'?inspected:''}/>}
      </>}
  </details>;
}
