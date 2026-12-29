import {useEffect, useRef, useState} from 'react';
import {automatic, riskNames, type Risk, type ReferenceRow, type StandardState} from './auto-api.ts';
import {evaluation, methodNames, ratio, reasons, type Basis, type Preview, type Report,
  type Sample, type Scope, type Search, type Target} from './evaluation-api.ts';
import {describeAnnotationError} from './types.ts';
import {AcquisitionScope} from './ReferenceQuality.tsx';

type Props = {id:string; records:{id:string;name:string}[];search:Search|null;close():void};
const toggle = (ids:string[], id:string) => ids.includes(id)?ids.filter(i=>i!==id):[...ids,id];
const phases:Record<string,string> = {running:'评估中',canceling:'正在停止',completed:'评估完成',
  canceled:'已停止',interrupted:'上次评估中断',failed:'评估失败'};

function Description({basis:b,limitations=[]}:{basis:Basis;limitations?:string[]}) {
  const regions=b.images.flatMap(i=>i.regions);
  const selected=b.scope.targets.reduce((n,t)=>n+t.instances.length,0);
  return <div className="ev-intro">
    {limitations.length>0&&<div role="alert" className="annotation-warning">
      <strong>历史结果仅供追溯，不能证明独立性</strong>{limitations.map(v=><p key={v}>{v}</p>)}
    </div>}
    <strong>{b.images.length} 张 · {selected} 个实例{b.groups&&<> · {b.groups.object_id} 个已知实物 · {b.groups.batch} 个批次</>}</strong>
    <p>{limitations.length>0&&'原始设置 · '}{b.scope.purpose==='test'?'最终测试，不用于调参':'验证'} · 按{b.scope.grouping==='batch'?'批次及实物':'实物'}留出 ·
      {b.images.filter(i=>i.negative).length} 张无目标 · 排除 {regions.length-selected} 个区域</p>
    <p>同一组 SAM 轮廓 · {Object.keys(b.methods).map(k=>methodNames[k]).join(' / ')||'仅评估分割'}</p>
    {b.group_missing&&<p className="annotation-warning">有目标缺少分组，只报告观测结果，不能证明独立性。</p>}
    {Object.entries(b.methods).map(([k,v])=><div key={k}>{methodNames[k]} {v.name} · {v.labels.map(l=>b.labels[l]).join('、')}
      {v.params?.algorithm && <> · {v.params.algorithm}</>}
      {k==='external' && v.source?.algorithm && <>
        {' · '}{v.source.algorithm}
        {v.source.metadata?.version && <> · 库版本 {v.source.metadata.version}</>}
        {v.source.alignment && <> · {v.source.alignment}</>}
        {!!v.transform?.excluded?.length && <span className="annotation-warning"> · 已排除 {v.transform.excluded.length} 个波段</span>}
        {v.transform?.trim_reason && <small className="annotation-warning">{v.transform.trim_reason}</small>}
      </>}
      {v.examples&&<> · {v.examples.length} 条参考{v.groups&&<>，{v.groups.object_id} 个实物 · {v.groups.batch} 个批次</>}</>}
      {v.limitation&&<span className="annotation-warning"> · {v.limitation}</span>}</div>)}
    {b.methods.project?.examples&&<details><summary>{limitations.length?'原报告参考清单':'实际选用的参考区域'}</summary>
      {b.methods.project.examples.map(r=><div key={r.key}>{b.labels[r.label_id]} · {r.image} {r.region_id}
        {' · '}{r.object_id||'未登记实物'} · {r.batch||'未登记批次'}</div>)}
    </details>}
    <details><summary>逐图范围与实物分组</summary>
      <table><thead><tr><th>图片</th><th>标注范围</th><th>计分 / 前景区域</th><th>实物编号</th><th>批次</th></tr></thead>
        <tbody>{b.images.map((im,i)=><tr key={im.cube}>
          <td>{im.name}</td><td>{im.negative?'无目标':b.scope.targets[i].complete?'完整':'局部'}</td>
          <td>{b.scope.targets[i].instances.length} / {im.regions.length}</td>
          <td>{[...new Set(im.regions.map(r=>r.object_id||'缺失'))].join('、')||'—'}</td>
          <td>{[...new Set(im.regions.map(r=>r.batch||'缺失'))].join('、')||'—'}</td>
        </tr>)}</tbody></table>
    </details>
    <details><summary>评估依据与版本</summary>
      <pre>{JSON.stringify({分割:b.segmentation,配置:b.scope.search,方法:b.methods,
        图片:b.images.map(i=>({名称:i.name,版本:i.version,区域:i.regions}))},null,2)}</pre>
    </details>
  </div>;
}

function Scores({report}:{report:Report}) {
  const {summary:s,basis:b}=report, g=s.geometry, e=s.effort;
  const label=(key:string|null,fallback:string)=>key?b.labels[key]||key:fallback;
  const errors=Math.max(0,...Object.values(s.methods).map(m=>m.counts.wrong||0));
  return <>
    <div className="ev-stats">{[
      ['目标召回',ratio(g.matched,g.objects)],['漏检',g.miss||0],['背景误检',g.background||0],
      ['整图零候选',ratio(g.zero,g.images)],['过分割',ratio(g.split,g.objects)],['粘连',ratio(g.merge,g.candidates)]
    ].map(([k,v])=><div key={k}><small>{k}</small><strong>{v}</strong></div>)}</div>
    <p>完成 {g.images||0} 张，含 {g.negatives||0} 张无目标 · 候选 {g.candidates||0} · 多检 {g.extra||0} · 未标注 {g.unmarked||0} · 排除 {g.excluded||0} 个区域 · 失败 {s.excluded_images} 张</p>
    <small>按去边前轮廓与最终人工区域的 IoU ≥ 0.5 一对一匹配，优先匹配数量，再比较总 IoU。交集达到较小区域的 10% 计为关联。部分标注图未画处不计背景。</small>
    {Object.keys(s.methods).length>0&&<>
      <h3>分类对照 · 同一批匹配物体</h3>
      <table><thead><tr>{['方法','覆盖率','推荐中正确','检出且正确 / 全部','已知拒判','未知误接收','高票错分','需人工判断 / 候选'].map(v=><th key={v}>{v}</th>)}</tr></thead>
        <tbody>{Object.entries(s.methods).map(([k,{counts:c}])=><tr key={k}><th>{methodNames[k]}</th>
          <td>{ratio(c.offered,c.matched)}</td><td>{ratio(c.correct,c.offered)}</td><td>{ratio(c.correct,c.objects)}</td>
          <td>{ratio(c.reject,c.known)}</td><td>{ratio(c.unknown_accept,c.unknown)}</td><td>{k==='archive'?c.high_vote||0:'—'}</td>
          <td>{ratio(c.manual,c.candidates)}</td></tr>)}</tbody></table>
      <small>未知含显式标记或方法范围外类别。高票指一致率 ≥ 80%，不代表正确率。外部谱经本机核对后单独计分。人工判断量为回放中未推荐的候选。</small>
      {Object.entries(s.methods).map(([k,m])=><details key={k}><summary>{methodNames[k]} · 逐类指标与混淆</summary>
        <table><thead><tr><th>类别</th><th>精确率</th><th>召回率</th></tr></thead>
          <tbody>{m.classes.map(c=><tr key={c.label}><td>{b.labels[c.label]}</td><td>{ratio(c.tp,c.predicted)}</td><td>{ratio(c.tp,c.actual)}</td></tr>)}</tbody></table>
        {m.confusion.map((v,i)=><p key={i}>{label(v.truth,'未知')} → {label(v.guess,'拒判')} · {v.count}</p>)}
        <small>匹配对象中错分 {m.counts.wrong||0}，未知拒判 {ratio(m.counts.unknown_reject,m.counts.unknown)}，方法排除 {m.counts.excluded_images} 张。</small>
      </details>)}
    </>}
    <h3>实际核查记录</h3>
    <p>{e.recorded?`有记录 ${e.recorded} 张 · 改类 ${e.reclassified} · 拒绝或排除 ${e.rejected} · 手工或辅助补画 ${e.additions} · 拆分 ${e.splits}`:'缺少逐项核查记录'}
      {' · '}每百张人工用时 {e.per100_seconds==null?'缺失':(e.per100_seconds/60).toFixed(1)+' 分钟'}（实记 {e.timed||0} 张，缺失 {(g.images||0)-(e.timed||0)} 张）</p>
    <small>仅统计最终保留的决定。补画按核查图内手动新增区域计，可能包含已有手绘。时长来自本次填入的人工记录。</small>
    <p className="ev-intro">{report.limitations?.length?'旧报告存在限制，请重新评估后再作比较。':!g.images?'暂无有效评估结果':b.scope?.purpose==='test'?
      '最终独立测试只用于报告，不能据此选方法或调参。':(g.miss||0)+(g.merge||0)>=Math.max(1,errors)?
      '漏检或粘连数较多，建议先复查分割与搜索密度。':errors?'请先核对错分对象的边界，再比较代表谱与像素投票。':'暂缺支持更换分类方法的错误证据。'}</p>
  </>;
}

function Findings({id,report:r,open}:{id:string;report:Report;open:(run:string,index:number)=>void}) {
  const [filter,setFilter]=useState(''), [pick,setPick]=useState(0);
  const [image,setImage]=useState(''), [error,setError]=useState('');
  const d=r.detail;
  const rows=d?.rows?.map(row=>({...row,issues:[...new Set([...row.issues,...Object.values(d.methods)
    .flatMap(m=>m.matches.find(x=>x.region===row.region)?.issues??[])])]}))??[];
  const filtered=rows.filter(x=>!filter||filter==='zero'||x.issues.includes(filter));
  const current=filtered[pick]??filtered[0];
  const candidate=current?.candidate;
  useEffect(()=>{
    let active=true;
    setImage('');setError('');setPick(0);
    if(d?.status==='done') void evaluation.locate(id,r.run,r.index).then(v=>{
      if(active&&v.cube===d.cube)setImage(v.png_base64);
    }).catch(e=>{if(active)setError(describeAnnotationError(e));});
    return ()=>{active=false;};
  },[id,r.run,r.index,d?.cube,d?.status]);
  return <>
    <h3>按原因返查原图</h3>
    <div className="ev-line">
      <select aria-label="错误原因" value={filter} onChange={e=>{
        const key=e.target.value;setFilter(key);setPick(0);
        const index=r.images.findIndex(i=>!key||i.issues.includes(key));if(index>=0)open(r.run,index);
      }}><option value="">全部记录</option>{Object.entries(reasons).map(([k,v])=><option key={k} value={k}>{v} · {r.images.filter(i=>i.issues.includes(k)).length} 张</option>)}</select>
      {r.images.map((im,i)=>(!filter||im.issues.includes(filter))&&<button key={im.cube} aria-pressed={r.index===i}
        onClick={()=>open(r.run,i)}>{r.basis.images[i].name} · {im.error?'失败':im.count+' 个候选'}</button>)}
    </div>
    {filter&&!r.images.some(im=>im.issues.includes(filter))?<p>未发现该类问题</p>:d?.error?<p role="alert">{d.error}</p>:d?.shape&&<>
      <div className="ev-locate">
        <div>{image?<svg aria-label="原图区域定位" viewBox={`0 0 ${d.shape[1]} ${d.shape[0]}`}>
          <image href={'data:image/png;base64,'+image} width={d.shape[1]} height={d.shape[0]}/>
          {[current?.label?current.box:null,candidate!=null?d.boxes[candidate]:null].map((v,i)=>v&&
            <rect key={i} x={v[0]} y={v[1]} width={v[2]-v[0]} height={v[3]-v[1]} fill="none" vectorEffect="non-scaling-stroke"
              strokeWidth="2" stroke={i?'#ffaf32':'#34f7df'} strokeDasharray={i?'6 3':undefined}/>)}
        </svg>:error||'读取原图…'}<small>青色实框为人工区域，橙色虚框为候选。仅在此查看，核查进度保持原样。</small></div>
        <div>{filtered.map((v,i)=><button key={i} aria-pressed={current===v} onClick={()=>setPick(i)}>
          {v.label?r.basis.labels[v.label]+' '+v.region:'候选 '+((v.candidate??0)+1)} · {v.issues.map(k=>reasons[k]).join('、')||'已匹配'} {v.iou!=null&&'IoU '+v.iou.toFixed(2)}</button>)}
          {candidate!=null&&Object.entries(d.methods).map(([k,m])=>{
            const p=m.predictions[candidate];
            const issues=m.matches.find(v=>v.region===current.region)?.issues??[];
            return <p key={k}>{methodNames[k]} · {p.label_id?r.basis.labels[p.label_id]:'拒判'}
              {issues.length>0&&' · '+issues.map(issue=>reasons[issue]).join('、')}{' '}{p.agreement!=null&&'一致率 '+(100*p.agreement).toFixed(1)+'%'}<small>{riskNames[p.risk as Risk]||p.risk} · {p.reason}</small></p>;
          })}</div>
      </div></>}
  </>;
}

export default function EvaluationDialog({id,records,search,close}:Props) {
  const dialog=useRef<HTMLDialogElement>(null), serial=useRef(0);
  const [samples,setSamples]=useState<Sample[]>([]), [refs,setRefs]=useState<ReferenceRow[]>([]);
  const [standard,setStandard]=useState<StandardState>(), [external,setExternal]=useState(false);
  const [selected,setSelected]=useState<string[]>([]);
  const [targets,setTargets]=useState<Target[]>([]), [grouping,setGrouping]=useState<Scope['grouping']>('object');
  const [purpose,setPurpose]=useState<Scope['purpose']>('validation');
  const [crossAcquisition,setCrossAcquisition]=useState(false);
  const [preview,setPreview]=useState<Preview>(), [report,setReport]=useState<Report>();
  const [show,setShow]=useState(false), [error,setError]=useState(''), [busy,setBusy]=useState(false);
  const active=report?.status==='running'||report?.status==='canceling';
  const change=(t:Target)=>setTargets(prev=>prev.map(x=>x.cube===t.cube?t:x));
  function perform(fn:()=>Promise<void>){
    if(busy)return;
    setBusy(true);setError('');
    void fn().catch(e=>setError(describeAnnotationError(e))).finally(()=>setBusy(false));
  }
  async function read(run?:string,index=0){
    const turn=++serial.current;
    const data=await evaluation.read(id,run,index);
    if(turn===serial.current&&'run' in data){
      setReport(data);
      if(data.status==='running'||data.status==='canceling')setShow(true);
    }
  }
  useEffect(()=>{
    const node=dialog.current!;
    node.showModal();
    perform(async()=>{
      await read();
      const [list,catalog,source]=await Promise.all([evaluation.catalog(id,records.map(r=>r.id)),
        automatic.references(id,{action:'catalog'}),automatic.standards(id,{action:'current'})]);
      setSamples(list.images);
      setRefs(catalog.rows.filter(r=>r.allowed&&r.purpose==='reference'&&!r.reason&&!r.reserved&&!r.mapping_excluded));
      setStandard(source);
    });
    return ()=>{serial.current++;node.close();};
  },[]);
  useEffect(()=>{
    if(!active||!report)return;
    let stopped=false;
    const timer=setInterval(()=>{if(!stopped)void read(report.run,report.index).catch(e=>setError(describeAnnotationError(e)));},1300);
    return ()=>{stopped=true;clearInterval(timer);};
  },[active,report?.run,report?.index]);
  const scope:Scope|null=search?{targets,selected,grouping,purpose,standard_id:external?standard?.revision??undefined:undefined,
    cross_acquisition:!!selected.length && !external && crossAcquisition,
    search}:null;
  const viewing=(show||active)&&report;
  return <dialog ref={dialog} className="reference-dialog evaluation-dialog" aria-label="物体评估" onCancel={close}>
    <header><div><h2>物体评估</h2><small>独立重放 SAM 与参考谱评估，保留现有标注、草稿和准备任务</small></div>
      <div className="ev-line">{report&&!active&&<button onClick={()=>{setShow(!show);setError('');}}>{show?'评估设置':'查看报告'}</button>}
        <button onClick={close}>关闭</button></div></header>
    <main>{viewing?<><div className="ev-line"><strong>{phases[viewing.status]} · {viewing.processed}/{viewing.total} 张</strong>
      <select disabled={active} aria-label="评估记录" value={viewing.run} onChange={ev=>perform(()=>read(ev.target.value))}>
        {viewing.history.map(v=><option value={v.run} key={v.run}>{v.created} · {phases[v.status]}</option>)}</select>
      {active&&<progress max={viewing.total} value={viewing.processed}/>}</div>
      {viewing.message&&<p role="alert">{viewing.message}</p>}
      <Description basis={viewing.basis} limitations={viewing.limitations}/>{!active&&<Scores report={viewing}/>}
      {!active&&!!viewing.processed&&<Findings key={viewing.run} id={id} report={viewing} open={(run,index)=>perform(()=>read(run,index))}/>}
    </>:preview?<><h3>核对本轮范围与方法</h3><Description basis={preview.basis}/>
      <p>将用全部入选图片的同一组轮廓对照。独立测试数据不参与阈值选择、训练或反馈学习。</p>
    </>:<fieldset disabled={busy}>
      <div className="ev-line"><strong>1　选择已确认样品</strong>
        <select aria-label="评估用途" value={purpose} onChange={e=>setPurpose(e.target.value as Scope['purpose'])}><option value="validation">验证</option><option value="test">最终独立测试</option></select>
        <select aria-label="留出方式" value={grouping} onChange={e=>setGrouping(e.target.value as Scope['grouping'])}><option value="object">按实物留出</option><option value="batch">整批留出</option></select>
      </div>
      <p>请逐图确认每个勾选区域代表单个物体。未画完整时保留“局部标注”。实物和批次补充信息仅用于本次对照。</p>
      {samples.map(s=>{
        const t=targets.find(x=>x.cube===s.cube);
        return <div className="ev-sample" key={s.cube}><div className="ev-line">
          <label><input type="checkbox" disabled={!!s.issue} checked={!!t} onChange={()=>setTargets(t?targets.filter(x=>x!==t):
            [...targets,{cube:s.cube,complete:s.negative,instances:[],unknown:[],objects:{},batches:{}}])}/>
            {records.find(x=>x.id===s.cube)?.name} · {s.issue||(s.negative?'核查无目标':s.regions.length+' 个区域')}</label>
          {t&&<>{!s.negative&&<label><input type="checkbox" checked={t.complete} onChange={()=>change({...t,complete:!t.complete})}/>{t.complete?'已完整标注':'局部标注'}</label>}
            <label>人工实记秒数 <input type="number" min="1" max="86400" placeholder="缺失" value={t.seconds??''}
              onChange={e=>change({...t,seconds:e.target.value?Number(e.target.value):undefined})}/></label></>}
        </div>
          {t&&s.negative&&<small>无目标图可在验证中按实物留出检查背景误检，无需填写物体编号。当前无独立测试用途及批次凭据。</small>}
          {t&&!s.negative&&<><button onClick={()=>change({...t,instances:s.regions.map(r=>r.region_id)})}>确认各区域均为单个物体</button>
            {s.regions.map(r=>{
              const k=r.region_id;
              return <div className="ev-line" key={k}>
                <label><input type="checkbox" checked={t.instances.includes(k)} onChange={()=>change({...t,instances:toggle(t.instances,k),unknown:t.unknown.filter(i=>i!==k)})}/>
                  {r.name} · {k} · {r.pixels} px</label>
                <small>{r.purpose==='test'?'独立测试':r.allowed?'参考':'暂不用'} · {r.origin}</small>
                <input aria-label={'实物编号 '+k} placeholder="实物编号" readOnly={!!r.object_id} maxLength={80} value={r.object_id||t.objects[k]||''}
                  onChange={e=>change({...t,objects:{...t.objects,[k]:e.target.value}})}/>
                <input aria-label={'批次 '+k} placeholder="批次" readOnly={!!r.batch} maxLength={80} value={r.batch||t.batches[k]||''}
                  onChange={e=>change({...t,batches:{...t.batches,[k]:e.target.value}})}/>
                <label><input type="checkbox" disabled={!t.instances.includes(k)} checked={t.unknown.includes(k)} onChange={()=>change({...t,unknown:toggle(t.unknown,k)})}/>未知类</label>
              </div>;
            })}</>}
        </div>;
      })}
      <h3>2　选择对照方法</h3>
      <p>默认只评估分割。使用当前 RGB 视图与 SAM 生成设置。按实物留出时，请选择测试范围外、已登记实物编号的参考区域。</p>
      <div className="ev-line">
        <label><input type="checkbox" checked={external} disabled={!standard?.active||!!standard.issue}
          onChange={()=>setExternal(!external)}/>外部标准谱 · {standard?.issue||standard?.active?.metadata.version||'需先导入 CSV'}</label>
      </div>
      <details open><summary>项目参考谱 · 已选 {selected.length} 条</summary>
        {external ? <p>外部标准谱需核实参考图和目标图的测量信息，仅支持已校正的反射率。</p> :
          !!selected.length && <AcquisitionScope checked={crossAcquisition} onChange={setCrossAcquisition}/>}
        {!refs.length&&<p>暂无可用参考，可继续评估分割。</p>}
        {refs.map(r=><label key={r.key} className="ev-ref"><input type="checkbox" checked={selected.includes(r.key)}
          disabled={!selected.includes(r.key)&&(!r.object_id.trim() || (grouping==='batch'&&!r.batch.trim()) ||
            targets.some(t=>t.cube===r.cube_id))}
          onChange={()=>setSelected(toggle(selected,r.key))}/>{r.name} · {r.image} / {r.region_id} · {r.object_id||'未登记实物'} · {r.batch||'未登记批次'}</label>)}
      </details>
      {!search&&<p>请先加载本图的 RGB 视图。</p>}
    </fieldset>}</main>
    <footer><span role="status">{error||(busy?'正在核验…':viewing?'报告仅供核查，不会修改候选。':`已选 ${targets.length} 张`)}</span>
      {active&&report?<button disabled={busy||report.status==='canceling'} onClick={()=>perform(async()=>{await evaluation.cancel(id,report.run);await read(report.run);})}>停止评估</button>:
      viewing?<button onClick={()=>{setShow(false);setPreview(undefined);}}>返回设置</button>:
      preview&&scope?<div className="ev-line"><button disabled={busy} onClick={()=>setPreview(undefined)}>返回调整</button>
        <button disabled={busy} className="annotation-primary" onClick={()=>perform(async()=>{
          const result=await evaluation.start(id,scope,preview.token);setPreview(undefined);setShow(true);await read(result.run);
        })}>开始评估</button></div>:
      <button className="annotation-primary" disabled={busy||!scope||!targets.length||targets.some(t=>!t.instances.length&&!samples.find(s=>s.cube===t.cube)?.negative)}
        onClick={()=>perform(async()=>{if(scope)setPreview(await evaluation.preview(id,scope));})}>预览评估范围</button>}
    </footer>
  </dialog>;
}
