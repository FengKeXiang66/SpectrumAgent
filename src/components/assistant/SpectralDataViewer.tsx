import {useEffect, useRef, useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import {spectralTables, type FileViewRequest, type SpectralViewData} from './spectral-table-api';
import type {ViewerTarget} from './WorkViewer';

type Local = Extract<ViewerTarget,{kind:'local_file'}>;
type Target = Local | Extract<ViewerTarget,{kind:'spectral_table'}>;
type Query = Omit<FileViewRequest,'path'>;
type Change = (patch:Query)=>void;
const fmt = (v:number|null) => v == null ? '—' : Number(v.toPrecision(7)).toString();
const palette = ['#1262aa','#c75016','#128362','#8845b6','#b52f66','#737c12','#147e98','#926132',
  '#4c55bf','#00704e','#993837','#4c6274'];
const keys = {matrix_key:'光谱矩阵',wavelength_key:'波长轴',label_key:'标签列',sample_key:'样品列'} as const;

export function OpenSpectralFile({onOpen}:{onOpen:(target:Local)=>void}) {
  const [error,setError] = useState(false);
  async function choose(){
    setError(false);
    try {
      const path = await open({multiple:false,filters:[{name:'光谱数据文件',extensions:['csv','npz','mat']}]});
      if(path)onOpen({kind:'local_file',path});
    } catch { setError(true); }
  }
  return <><button type="button" onClick={()=>void choose()}>打开本地 CSV / NPZ / MAT…</button>
    {error&&<span role="alert">无法打开文件选择窗口。</span>}</>;
}

function Quality({data}:{data:SpectralViewData}){
  const s=data.stats, t=s.target_summary;
  return <>
    <div className="sv-metrics">
      <div>行 × 波段 · {s.dtype}<strong>{s.n_rows} × {s.n_bands}</strong></div>
      <div>波长 · {s.wavelength_unit_note}<strong>{s.wavelength_min==null?'无波长轴':fmt(s.wavelength_min)+' – '+fmt(s.wavelength_max)}</strong>
        {s.uniform_step!=null&&<span>{s.uniform_step?'等距':'非等距'} · 步长 {fmt(s.min_step)}{!s.uniform_step&&' – '+fmt(s.max_step)}</span>}</div>
      <div>最小 / 中位 / 最大<strong>{fmt(s.min)} / {fmt(s.p50)} / {fmt(s.max)}</strong>
        均值 {fmt(s.mean)} · P5–P95 {fmt(s.p5)}–{fmt(s.p95)}</div>
      <div>异常与零值<strong>NaN {s.nan_count} · Inf {s.inf_count}</strong>
        零值 {s.zero_count}（{(s.zero_ratio*100).toFixed(2)}%） · ≥ 65535 饱和数 {s.saturated_count}</div>
    </div>
    {t.kind!=='none'&&<div className="sv-tools"><b>{t.column} · 缺失 {t.missing_count}</b>
      {t.kind==='categorical'?<>共 {t.total_classes} 类{t.total_classes>50?'（前 50 类）':''}
        {t.counts.map(c=><span className="sv-chip" key={c.label}>{c.label} · {c.count}</span>)}</>
        :<>范围 {fmt(t.min)} – {fmt(t.max)} · 均值 {fmt(t.mean)} · 标准差 {fmt(t.std)}</>}
    </div>}
    {!!data.fields.length&&<details><summary>字段结构明细（{data.fields.length}）</summary>
      <div className="spectral-preview"><table><thead><tr><th>键名</th><th>维度</th><th>类型</th><th>说明</th></tr></thead>
        <tbody>{data.fields.map(f=><tr key={f.name}><td>{f.name}</td><td>{f.shape.join(' × ')||'标量'}</td>
          <td>{f.dtype}</td><td>{f.note||'—'}</td></tr>)}</tbody></table></div></details>}
  </>;
}

function Chart({curves,clear}:{curves:SpectralViewData['curves'];clear:()=>void}){
  const [mode,setMode]=useState(0);
  const [hidden,setHidden]=useState<string[]>([]);
  const [hover,setHover]=useState<number|null>(null);
  const {x_values:x,series}=curves;
  const rows=series.filter(s=>s.kind==='row');
  const lines=series.map((s,i)=>({...s,color:palette[i%palette.length]}))
    .filter(s=>mode===2||(s.kind==='row')===(mode===1));
  const visible=lines.filter(s=>!hidden.includes(s.id));
  const values=visible.flatMap(s=>s.y_values.filter((v):v is number=>v!=null));
  if(!series.length)return <p>没有可绘制的二维光谱矩阵。仅一维字段时预览首个可读字段的前 100 项。</p>;
  const min=Math.min(...values), max=Math.max(...values);
  const start=Math.min(...x), end=Math.max(...x);
  const px=(i:number)=>start===end?400:86+692*(x[i]-start)/(end-start);
  const py=(v:number)=>max===min?108:192-168*(v-min)/(max-min);
  const point=hover!=null&&hover<x.length?hover:null;
  return <section className="sv-chart">
    <div className="sv-tools">{['类别/整体均值','选中行单谱','均值 + 单谱叠加'].map((name,i)=>
      <button key={name} aria-pressed={mode===i} onClick={()=>setMode(i)}>{name}</button>)}
      {curves.downsampled&&<span>已均匀抽稀至 {x.length} 点</span>}</div>
    <div className="sv-tools">已选 {rows.length}/8 {rows.map(s=>s.label).join('、')}
      <button disabled={!rows.length} onClick={clear}>清空选中行</button></div>
    {values.length?<svg viewBox="0 0 800 240" role="img" aria-label="光谱曲线" onMouseLeave={()=>setHover(null)}
      onMouseMove={e=>{
        const box=e.currentTarget.getBoundingClientRect();
        const at=800*(e.clientX-box.left)/box.width;
        setHover(x.reduce((best,_,i)=>Math.abs(px(i)-at)<Math.abs(px(best)-at)?i:best,0));
      }}>
      {[0,.5,1].map(t=><g key={t}><line x1="86" x2="778" y1={24+168*t} y2={24+168*t} stroke="#dae3ea"/>
        <text x="78" textAnchor="end" y={28+168*t}>{fmt(max-t*(max-min))}</text></g>)}
      <text x="86" y="218">{fmt(start)}</text><text x="778" textAnchor="end" y="218">{fmt(end)}</text>
      <text x="432" textAnchor="middle" y="226">{curves.x_label}</text>
      {visible.map(s=><g key={s.id} fill={s.color}>
        <path stroke={s.color} fill="none" strokeWidth="2" strokeDasharray={s.kind==='row'?'5 3':undefined}
          d={s.y_values.map((v,i)=>v==null?'':(s.y_values[i-1]==null?'M':'L')+px(i)+' '+py(v)).join(' ')}/>
        {s.y_values.map((v,i)=>v!=null&&s.y_values[i-1]==null&&s.y_values[i+1]==null?
          <circle key={i} cx={px(i)} cy={py(v)} r="3"/>:null)}
      </g>)}
      {point!=null&&<line x1={px(point)} x2={px(point)} y1="18" y2="192" stroke="#324963"/>}
    </svg>:<p>暂无可见的有限值，请选择表格行或开启图例。</p>}
    <div className="sv-tools">{point!=null&&<b>{curves.x_label} {fmt(x[point])}</b>}
      {lines.map(s=><button key={s.id} aria-pressed={!hidden.includes(s.id)} style={{borderLeft:'4px solid '+s.color}}
        onClick={()=>setHidden(prev=>prev.includes(s.id)?prev.filter(id=>id!==s.id):[...prev,s.id])}>
        {s.label}{point!=null&&!hidden.includes(s.id)&&' · '+fmt(s.y_values[point])}</button>)}</div>
  </section>;
}

export function SpectralContent({data,change}:{data:SpectralViewData;change:Change}){
  const {stats,table:t,selected,curves}=data;
  const [search,setSearch]=useState('');
  const [filter,setFilter]=useState('');
  const ids=curves.series.flatMap(s=>s.row_index==null?[]:[s.row_index]);
  const end=t.offset+t.rows.length;
  const bandEnd=t.band_offset+t.band_headers.length;
  const target=stats.target_summary;
  return <>
    {selected&&<div className="sv-tools">{(Object.keys(keys) as (keyof typeof keys)[]).map(key=>{
      const options=data.fields.filter(f=>{
        const vector=f.shape.length===1||(f.shape.length===2&&f.shape.includes(1));
        const numeric=/^(?:float|u?int|[<>][iuf])/.test(f.dtype);
        if(f.note)return false;
        if(key==='matrix_key')return numeric&&f.shape.length===2;
        return vector&&(key!=='wavelength_key'||numeric)&&
          f.shape.reduce((a,b)=>a*b,1)===(key==='wavelength_key'?stats.n_bands:stats.n_rows);
      });
      return <label key={key}>{keys[key]} <select value={selected[key]??''} onChange={e=>{
        setFilter('');setSearch('');
        change({offset:0,band_offset:0,label_filter:undefined,search:undefined,row_indices:undefined,
          ...(key==='matrix_key'?{label_key:undefined,wavelength_key:undefined,sample_key:undefined}:{}),
          [key]:e.target.value||undefined});
      }}><option value="">自动匹配</option>{options.map(f=><option key={f.name}>{f.name}</option>)}</select></label>;
    })}</div>}
    <Quality data={data}/>
    <Chart curves={curves} clear={()=>change({row_indices:[]})}/>
    <form className="sv-tools" onSubmit={e=>{e.preventDefault();change({offset:0,search:search.trim()||undefined});}}>
      {target.kind==='categorical'&&<label>标签 <select value={filter} onChange={e=>{
        setFilter(e.target.value); change({offset:0,label_filter:e.target.value||undefined});
      }}><option value="">全部</option>{target.counts.map(c=><option key={c.label}>{c.label}</option>)}</select></label>}
      <input type="search" placeholder="标签、样品、来源图或行号" value={search} onChange={e=>setSearch(e.target.value)}/>
      <button type="submit">搜索</button>
      <label>每页 <select value={t.limit} onChange={e=>change({offset:0,limit:Number(e.target.value)})}>
        <option>20</option><option>50</option></select></label>
    </form>
    {!!t.total_bands&&<div className="sv-tools">
      <button disabled={!t.band_offset} onClick={()=>change({band_offset:Math.max(0,t.band_offset-t.band_limit)})}>上一组波段</button>
      波段 {t.band_offset+1}–{bandEnd} / {t.total_bands}
      <button disabled={bandEnd>=t.total_bands} onClick={()=>change({band_offset:bandEnd})}>下一组波段</button>
    </div>}
    <div className="spectral-preview"><table><thead><tr><th>行号</th>
      {t.meta_columns.map(c=><th key={c.key}>{c.label}</th>)}{t.band_headers.map((h,i)=><th key={i}>{h}</th>)}
    </tr></thead><tbody>{t.rows.map(r=>{
      const checked=ids.includes(r.row_index);
      return <tr key={r.row_index} className={checked?'sv-selected':''}>
        <td>{!!t.total_bands&&<input type="checkbox" aria-label={'叠加第 '+(r.row_index+1)+' 行'} checked={checked}
          disabled={!checked&&ids.length>=8} onChange={()=>change({row_indices:checked?ids.filter(i=>i!==r.row_index):[...ids,r.row_index]})}/>}
          {r.row_index+1}</td>
        {t.meta_columns.map(c=><td key={c.key}>{r.meta[c.key]??'—'}</td>)}
        {r.values.map((v,i)=><td key={i}>{v??'—'}</td>)}</tr>;
    })}</tbody></table></div>
    <div className="sv-tools">
      <button disabled={!t.offset} onClick={()=>change({offset:Math.max(0,t.offset-t.limit)})}>上一页</button>
      第 {end?t.offset+1:0}–{end} 条，共 {t.filtered_rows} 条
      <button disabled={end>=t.filtered_rows} onClick={()=>change({offset:end})}>下一页</button>
    </div>
  </>;
}

export default function SpectralDataViewer({target,onOpen}:{target:Target;onOpen:(target:Local)=>void}){
  const [query,setQuery]=useState<Query>({});
  const [data,setData]=useState<SpectralViewData>();
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const token=useRef(0);
  const local=target.kind==='local_file';
  useEffect(()=>{
    if(local&&!target.path)return;
    const id=++token.current;
    setError('');setBusy(true);
    const request=local?spectralTables.viewFile({...query,path:target.path!})
      :spectralTables.viewTable({...query,table_id:target.tableId});
    request.then(result=>{if(token.current===id)setData(result);})
      .catch(reason=>{if(token.current===id)setError(reason?.detail||reason?.message||String(reason));})
      .finally(()=>{if(token.current===id)setBusy(false);});
    return ()=>{token.current++;};
  },[target,query,local]);
  return <section className="spectral-viewer" aria-busy={busy}>
    <div className="sv-tools">
      <strong>{data?.source.name??(local?target.path?.split(/[\\/]/).pop():target.name)}</strong>
      {data&&<span className="sv-chip">{data.source.format.toUpperCase()}</span>}
      <OpenSpectralFile onOpen={onOpen}/>
      {local&&target.path?.toLowerCase().endsWith('.csv')&&<label>编码 <select value={query.encoding??'utf-8-sig'}
        onChange={e=>{setData(undefined);setQuery({encoding:e.target.value as Query['encoding']});}}>
        <option value="utf-8-sig">UTF-8</option><option value="gb18030">GB18030</option></select></label>}
    </div>
    <p>{local?'只读浏览 · 未导入项目 · 未自动推断物理单位/阶段':'项目光谱表 · 只读浏览'}</p>
    {busy&&<p role="status">正在读取光谱数据…</p>}
    {error&&<p role="alert">{error}</p>}
    {data&&<SpectralContent data={data} change={patch=>setQuery(prev=>({...prev,...patch}))}/>}
  </section>;
}
