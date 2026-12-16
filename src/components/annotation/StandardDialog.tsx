import { useEffect, useRef, useState } from 'react';
import { automatic, type StandardFile, type StandardMeta, type StandardPlot, type StandardState } from './auto-api.ts';
import { describeAnnotationError, type Label } from './types.ts';

const example = `wavelength,PP-A,PP-B,PE
1100,0.12,0.13,0.68
1105,0.20,0.21,0.60
1110,0.28,0.29,0.52
1115,0.36,0.37,0.44
1120,0.44,0.45,0.36
1125,0.52,0.53,0.28
1130,0.60,0.61,0.20
1135,0.68,0.69,0.12`;
const norm=(s:string)=>s.normalize('NFKC').trim().toLowerCase();
const empty:StandardMeta={source:'',version:'',instrument:'',conditions:'',quantity:'unknown',processing:'unknown',unit:'nm',sampling:'centers'};
const quantity={reflectance:'反射率 0–1',percent:'百分反射率 0–100',absorbance:'吸光度',dn:'原始 DN',unknown:'请选择物理量'};
const sampling={centers:'同仪器、同通道响应',dense:'高分辨率 · 按本机 FWHM 积分'};
const processing={none:'无额外预处理',processed:'已预处理',unknown:'请选择处理条件'};
const fields={source:'曲线来源',version:'版本',instrument:'仪器型号',conditions:'测量条件'};
const format=(m:StandardMeta)=>[m.source,m.version,m.instrument,m.conditions,quantity[m.quantity],processing[m.processing],sampling[m.sampling]].join(' · ');

export function Comparison({plot,unit}:{plot:StandardPlot;unit:string}){
  const {axis,series}=plot;
  const [first,setFirst]=useState(0),[second,setSecond]=useState(Math.max(0,series.findIndex(s=>s.name.startsWith('本机 · ')))||1);
  const a=series[first]??series[0], b=series[second];
  const values=[...a.values,...(b?.values??[])];
  const min=Math.min(...values), max=Math.max(...values), end=axis[axis.length-1];
  return <section className="standard-plot">
    <div>{[a,b].map((s,i)=>s&&<select key={i} aria-label={'对比曲线 '+(i+1)} value={i?second:first}
      onChange={e=>(i?setSecond:setFirst)(Number(e.target.value))}>
      {series.map((r,j)=><option key={j} value={j}>{r.name}</option>)}</select>)}</div>
    <svg viewBox="0 0 620 108" role="img" aria-label="同尺度光谱对比">
      {[4,54,104].map(y=><path key={y} d={'M4 '+y+'H616'} stroke="#d7e6ed"/>)}
      {[a,b].map((s,i)=>s&&<polyline key={i} fill="none" stroke={i?'#874fa1':'#077986'} strokeWidth="2"
        strokeDasharray={i?'5 2':undefined} points={s.values.map((v,j)=>[4+612*(axis[j]-axis[0])/(end-axis[0]),
          104-100*(v-min)/(max-min||1)].join(',')).join(' ')}/>)}
    </svg>
    <small>{axis[0]} – {end} {unit} · 读数 {min.toPrecision(4)} – {max.toPrecision(4)} · 预览最多 160 点，计算使用完整曲线</small>
  </section>;
}

type Props={id:string;labels:Label[];close():void;useVersion(token:string):void};
export default function StandardDialog({id,labels,close,useVersion}:Props){
  const dialog=useRef<HTMLDialogElement>(null);
  const [state,setState]=useState<StandardState>(), [busy,setBusy]=useState(true), [error,setError]=useState('');
  const [path,setPath]=useState(''), [file,setFile]=useState<StandardFile>(), [meta,setMeta]=useState(empty);
  const [mapping,setMapping]=useState<(string|null)[]>([]), [preview,setPreview]=useState('');
  const [verifiedLabels,setVerifiedLabels]=useState<Record<string,{name:string;code:string}>>({});
  const active=state?.active;
  useEffect(()=>{
    const element=dialog.current!;
    let live=true;
    element.showModal();
    automatic.standards(id,{action:'current'}).then(r=>{if(live)setState(r);})
      .catch(e=>{if(live)setError(describeAnnotationError(e));}).finally(()=>{if(live)setBusy(false);});
    return ()=>{live=false;element.close();};
  },[id]);
  function reset(value=''){
    setPreview('');setError('');setPath(value);setFile(undefined);setMapping([]);setMeta(empty);
  }
  async function run(action:'choose'|'inspect'|'preview'|'apply'|'revoke'){
    if(busy||!state)return;
    setBusy(true);setError('');
    try{
      const revision=state.revision;
      if(action==='choose'||action==='inspect'){
        const chosen=action==='choose'?await (await import('@tauri-apps/plugin-dialog')).open({
          multiple:false,filters:[{name:'标准光谱库',extensions:['csv']}]}):path;
        if(typeof chosen!=='string')return;
        reset(chosen);
        const data=await automatic.standards(id,{action:'inspect',revision,path:chosen});
        setFile(data);
        if(active?.sha256===data.sha256){
          setMeta(active.metadata);setMapping(active.mapping);
        }else setMapping(data.names.map(()=>null));
      }else if(action==='revoke'){
        if(!window.confirm('撤销本项目当前外部标准库？旧建议将停止采纳，人工决定和历史版本保留。'))return;
        setState(await automatic.standards(id,{action,revision}));reset();
      }else if(file){
        const body={revision,path,sha256:file.sha256,mapping,metadata:meta};
        if(action==='preview'){
          const result=await automatic.standards(id,{...body,action});
          setVerifiedLabels(result.labels);setPreview(result.preview);
          dialog.current?.querySelector('main')?.scrollTo(0,0);
        }else{
          const result=await automatic.standards(id,{...body,action,preview});
          setState(result);reset();dialog.current?.querySelector('main')?.scrollTo(0,0);
        }
      }
    }catch(e){setError(describeAnnotationError(e));setPreview('');}
    finally{setBusy(false);}
  }
  return <dialog className="reference-dialog standard-dialog" ref={dialog} aria-label="外部标准光谱库"
    onCancel={e=>{e.preventDefault();if(!busy)close();}}>
    <header><div><h2>外部标准光谱库</h2>先核对曲线和映射，再用已确认的本机实物验证。材料目录只提供名称与编码。</div>
      <button disabled={busy} onClick={close}>{file?'取消并返回':'返回标注'}</button></header>
    <main><fieldset disabled={busy||!state}>
    {active&&!file&&<section className="reference-preview">
      <strong>当前版本 · {format(active.metadata)} · {state?.revision?.slice(0,10)}</strong>
      <p>{active.path} · {active.bands} 波段 · {active.metadata.unit} · SHA-256 {active.sha256.slice(0,12)}</p>
      <p>{active.names.map((n,i)=>{const k=active.mapping[i];return n+' → '+(k?active.labels[k].name:'排除');}).join('　')}</p>
      <Comparison plot={active.plot} unit={active.metadata.unit}/>
      {state?.issue&&<p className="annotation-warning">{state.issue}。请重新导入并核对本机实物及目标。</p>}
      <div className="standard-row"><button onClick={()=>reset(active.path)}>填入原路径以重新读取</button>
        <button onClick={()=>run('revoke')}>撤销使用</button></div>
    </section>}
    {!preview&&<>
      <h3>1　选择标准曲线</h3>
      <div className="standard-row"><button onClick={()=>run('choose')}>选择 CSV…</button>
        <input aria-label="CSV 路径" placeholder="或粘贴本机 CSV 绝对路径" value={path} onChange={e=>reset(e.target.value)}/>
        <button disabled={!path.trim()} onClick={()=>run('inspect')}>读取曲线</button></div>
      <details><summary>示例 CSV 与测量信息填写说明</summary>
        <p>复制下表另存为 UTF-8 CSV。首列为严格递增的波长，之后每列一条完整曲线。最多 4 MiB、128 条、8192 波段、256000 个读数。</p>
        <pre>{example}</pre>
        <p>示例为合成 nm 反射率。仅支持未经额外预处理的反射率。需核实 ENVI 头中 sensor type、measurement conditions 与下方一致，physical quantity 为 reflectance，preprocessing 为 none。声明缺失时请向数据提供方核实。</p>
        <p>所有波段均为必需。非同轴时只支持覆盖各波段全宽的高分辨率曲线，按声明的 FWHM 作矩形近似，不能替代实测响应函数。</p>
      </details>
    </>}
    {file&&<>
      <h3>{preview?'核对新版本 · 应用后旧建议停止采纳':'2　核对读数并补充测量信息'} · {file.bands} 波段 · {file.names.length} 条</h3>
      {preview&&<p className="reference-preview">{path} · {format(meta)} · SHA-256 {file.sha256.slice(0,12)}</p>}
      <Comparison key={file.sha256} plot={file.plot} unit={meta.unit}/>
      <fieldset disabled={!!preview}>
        <div className="standard-grid">
          {Object.entries(fields).map(([key,title])=><label key={key}>{title}
            <input aria-label={title} maxLength={80} value={meta[key as keyof StandardMeta]} onChange={e=>setMeta({...meta,[key]:e.target.value})}/></label>)}
          {Object.entries({unit:{nm:'nm',um:'μm'},quantity,processing,sampling}).map(([key,options])=>
            <select key={key} aria-label={key} value={key==='unit'&&meta.unit!=='nm'?'um':meta[key as keyof StandardMeta]} onChange={e=>setMeta({...meta,[key]:e.target.value})}>
              {Object.entries(options).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select>)}
        </div>
        <h3>3　逐条指定项目标签 · 已选 {mapping.filter(Boolean).length} 条</h3>
        <small>可将多条曲线映射到同一标签。背景不能选，已删除的标签需重新指定。外部曲线不计入独立实物数。</small>
        <table><tbody>{file.names.map((n,i)=>{
          const matches=labels.filter(l=>[norm(l.name),norm(l.code)].includes(norm(n)));
          const key=mapping[i];
          return <tr key={i}><td>{n}</td><td>{preview&&key?<strong>{verifiedLabels[key].name} · {verifiedLabels[key].code} · {key.slice(0,8)}</strong>:<select aria-label={'映射 '+n} value={key??''}
            onChange={e=>setMapping(mapping.map((k,j)=>i===j?e.target.value||null:k))}>
            <option value="">排除</option>
            {labels.filter(l=>!l.is_background).map(l=><option key={l.id} value={l.id}>{l.name} · {l.code} · {l.id.slice(0,8)}</option>)}
          </select>}</td><td>{key&&!labels.some(l=>l.id===key&&!l.is_background)?'标签已失效，请重新指定':
            matches.length>1?'同名或编码冲突，请核对 ID':matches[0]?.is_background?'匹配背景，不能使用':matches.length?'同名或同编码 · '+matches[0].name:''}</td></tr>;
        })}</tbody></table>
      </fieldset>
    </>}
    </fieldset></main>
    <footer><span role="status">{busy?'正在核对…':error||'应用版本只登记到项目，不会写入标注。'}</span>
      {file?<div className="standard-row">
        {preview&&<button disabled={busy} onClick={()=>setPreview('')}>返回修改</button>}
        <button disabled={busy||!mapping.some(Boolean)} className="annotation-primary" onClick={()=>run(preview?'apply':'preview')}>
          {preview?'应用此版本':'预览映射'}</button></div>:
        active&&<button disabled={busy||!!state?.issue} className="annotation-primary" onClick={()=>useVersion(state!.revision!)}>用本机样品核对</button>}
    </footer>
  </dialog>;
}
