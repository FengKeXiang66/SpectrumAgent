import { Comparison } from './StandardDialog.tsx';
import { AcquisitionScope, ReferenceLimits, SkippedReferences } from './ReferenceQuality.tsx';
import { useEffect, useRef, useState } from 'react';
import { automatic, type ReferenceCatalog, type ReferencePlan, type ReferenceRow, type TestDeclaration } from './auto-api.ts';
import { describeAnnotationError, type Label } from './types.ts';

type Props = { manageOnly?:boolean; id:string; labels:Label[]; targets:{id:string;name:string}[]; standard?:string; archive?:string; locked:boolean;
  crossAcquisition:boolean; setCrossAcquisition(value:boolean):void;
  refineEdges?:boolean; contourName?:string; angleLimit?:number; close():void; start(token:string,ids:string[]):void };
const source:Record<string,string> = {manual:'人工绘制',manual_l2:'候选手选',algorithm:'辅助选区',reclassified:'人工改类',
  sam_manual:'SAM 选区人工赋类', band_manual:'波段选区人工赋类', batch:'批量采纳',folder:'目录采纳',recommendation:'采纳建议'};
const toggle=(ids:string[],key:string)=>ids.includes(key)?ids.filter(v=>v!==key):[...ids,key];

export default function ReferenceDialog({manageOnly,id,labels,targets,standard,archive,locked,close,start,refineEdges=true,contourName,angleLimit,
  crossAcquisition,setCrossAcquisition}:Props) {
  const dialog=useRef<HTMLDialogElement>(null), alive=useRef(false);
  const [rows,setRows]=useState<ReferenceRow[]>([]), [excluded,setExcluded]=useState<ReferenceCatalog['skipped']>([]);
  const [dirty,setDirty]=useState<string[]>([]), [selected,setSelected]=useState<string[]>([]);
  const [history,setHistory]=useState<TestDeclaration[]>([]);
  const [release,setRelease]=useState('');
  const omitted=useRef(new Set<string>());
  const [scope,setScope]=useState<string[]>(targets.map(t=>t.id));
  const [grouping,setGrouping]=useState<'object'|'batch'>('object'), [plan,setPlan]=useState<ReferencePlan>();
  const [busy,setBusy]=useState(true), [error,setError]=useState('');
  const available=(r:ReferenceRow)=>!r.reason && !r.reserved && r.allowed && r.purpose==='reference';
  function show(catalog:ReferenceCatalog) {
    setHistory(catalog.history??[]);setRelease('');
    setRows(catalog.rows);setExcluded(catalog.skipped.filter(row=>!targets.some(t=>t.id===row.cube_id)));setDirty([]);setPlan(undefined);
    setSelected(catalog.rows.filter(r=>available(r)&&!omitted.current.has(r.key)).map(r=>r.key));
  }
  useEffect(()=>{
    const element=dialog.current!;
    element.showModal();alive.current=true;
    let active=true;
    automatic.references(id,{action:'catalog',grouping}).then(v=>{if(active)show(v);})
      .catch(e=>{if(active)setError(describeAnnotationError(e));}).finally(()=>{if(active)setBusy(false);});
    return ()=>{active=false;alive.current=false;element.close();};
  },[id,grouping]);
  function edit(key:string, patch:Partial<ReferenceRow>){
    setRows(rows.map(r=>r.key===key?{...r,...patch}:r));
    setDirty([...new Set([...dirty,key])]);setPlan(undefined);
  }
  async function run(action:'configure'|'preview'|'freeze', retire?:TestDeclaration){
    if(busy||locked)return;
    setBusy(true);setError('');
    try{
      if(action==='configure'){
        const changes=rows.filter(r=>dirty.includes(r.key)).map(({key,object_id,batch,purpose,allowed,revision})=>
          ({key,object_id,batch,purpose,allowed,revision}));
        if(retire){
          if(dirty.length||retire.key!==release)return;
          changes.push({key:retire.key,revision:retire.revision,object_id:retire.object_id,
            batch:retire.batch,purpose:'exclude',allowed:false});
        }
        const v=await automatic.references(id,{action,changes,grouping});
        if(alive.current)show(v);
      }else{
        const v=await automatic.references(id,{action,...(standard?{standard_id:standard}:
          {cross_acquisition:crossAcquisition,edge_mode:refineEdges?'spectral' as const:'sam' as const,...(angleLimit?{angle_limit:angleLimit}:{})}),selected,targets:scope,grouping,preview:plan?.preview});
        if(!alive.current)return;
        if(action==='preview'){
          setPlan(v);
          requestAnimationFrame(()=>dialog.current?.querySelector('.reference-preview:last-child')?.scrollIntoView({block:'nearest'}));
        }
        else if(v.preview===plan?.preview)start(v.preview,scope);
      }
    }catch(e){setError(describeAnnotationError(e));setPlan(undefined);}
    finally{if(alive.current)setBusy(false);}
  }
  const chosen=rows.filter(r=>selected.includes(r.key));
  const overlap=chosen.some(r=>scope.includes(r.cube_id));
  return <dialog ref={dialog} className="reference-dialog" aria-label="项目参考谱" onCancel={e=>{e.preventDefault();if(!busy)close();}}>
    <header><div><h2>{standard?'本机样品核对 · 外部标准库 '+standard.slice(0,10):'项目参考谱'}</h2>同一件实物的多张照片请使用相同编号。待处理图片无需提前标注。</div>
      <button disabled={busy} onClick={close}>返回标注</button></header>
    <main>
      <div className="reference-totals">{labels.filter(l=>!l.is_background).map(l=>{
        const items=rows.filter(r=>r.label_id===l.id&&!r.reason&&!r.reserved);
        const count=(field:'object_group'|'cube_id'|'batch_group')=>new Set(items.map(r=>r[field]).filter(Boolean)).size;
        return <div key={l.id}><strong>{l.name}</strong> · {items.filter(available).length} 已授权 / {items.length} 可用区域
          <div>{items.some(r=>dirty.includes(r.key))?'保存后更新分组统计':items.length?
            count('cube_id')+' 图 · '+count('object_group')+' 件已知实物 · '+count('batch_group')+' 已知批次':
            rows.some(r=>r.label_id===l.id)?'已有标注，请查看下方不可用原因':'缺少已保存示例'}
          {items.some(r=>!r.object_id.trim())&&' · 有实物编号未知'}</div></div>;
      })}</div>
      <fieldset disabled={busy||locked}>
      <h3>1　核对已保存区域</h3>
      <p>用途与授权保存在当前项目。仅对勾选的已授权区域检查光谱质量，独立测试样品始终排除。</p>
      {standard ? <p>外部标准谱需核实参考图和目标图的测量信息，仅支持已校正的反射率。</p> :
        <AcquisitionScope checked={crossAcquisition} onChange={value=>{
          setCrossAcquisition(value);setPlan(undefined);setError('');
        }}/>}
      <p>下方“批次”仅用于划分留组，与采集批次分开记录。</p>
      <label>留组核对 <select value={grouping} disabled={!!dirty.length} onChange={e=>{
        setBusy(true);setPlan(undefined);setGrouping(e.target.value as typeof grouping);
      }}><option value="object">按独立实物</option><option value="batch">按批次及实物</option></select></label>
      {history.length>0&&<section className="reference-preview">
        <strong>仍生效的历史独立测试声明</strong>
        <p>覆盖保存不会解除测试限制。仅在核实原登记有误后解除，解除后仍需另行授权。</p>
        {history.map(h=><div key={h.key}>{h.image} / {h.region_id} · 实物 {h.object_id||'未知'} · 批次 {h.batch||'未知'}{' '}
          {release===h.key?<><button disabled={!!dirty.length} onClick={()=>run('configure',h)}>确认解除测试限制</button>
            <button onClick={()=>setRelease('')}>取消</button></>:
            <button disabled={!!dirty.length} onClick={()=>setRelease(h.key)}>核对并解除</button>}
        </div>)}
      </section>}
      {rows.length>0&&<table><thead><tr>{!manageOnly && <th>本轮</th>}<th>图片 / 区域</th><th>类别与来源</th><th>实物编号</th><th>批次</th><th>用途</th><th>允许参考</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.key}>
        {!manageOnly && <td><input type="checkbox" aria-label={'选入 '+r.image+' '+r.region_id} disabled={!available(r)||!!dirty.length}
          checked={selected.includes(r.key)&&available(r)} onChange={e=>{
            if(e.target.checked)omitted.current.delete(r.key);else omitted.current.add(r.key);
            setSelected(toggle(selected,r.key));setPlan(undefined);
          }}/></td>}
        <td>{r.image}<small>{r.region_id} · {r.pixels} px</small></td>
        <td>{r.name} · {source[r.origin]??r.origin}<small>{r.reason}</small>
          {r.restrictions?.map((why,i)=><small key={i} className="annotation-warning">独立测试限制 · {why} · 不参与学习</small>)}</td>
        <td><input aria-label="实物编号" placeholder="未知" maxLength={80} value={r.object_id} onChange={e=>edit(r.key,{object_id:e.target.value})}/></td>
        <td><input aria-label="批次" placeholder="未知" maxLength={80} value={r.batch} onChange={e=>edit(r.key,{batch:e.target.value})}/></td>
        <td><select aria-label="数据用途" value={r.purpose} onChange={e=>edit(r.key,{purpose:e.target.value as ReferenceRow['purpose'],allowed:false})}>
          <option value="exclude">暂不用</option><option value="reference" disabled={!!r.reason}>参考</option><option value="test">独立测试</option></select></td>
        <td><input aria-label="允许参考" type="checkbox" checked={r.allowed} disabled={!!r.reason||r.purpose==='test'||(!r.allowed&&r.reserved)}
          onChange={e=>edit(r.key,{allowed:e.target.checked,purpose:'reference'})}/></td>
      </tr>)}</tbody></table>}
      {!!dirty.length&&<button onClick={()=>run('configure')}>保存用途与授权 · {dirty.length} 项</button>}
      {!!excluded.length&&<details><summary>未纳入的图片 · {excluded.length}</summary>
        {excluded.map(r=><p key={r.cube_id}>{r.image} · {r.reason}</p>)}</details>}
      {!manageOnly && <><h3>2　选择待核查图片 · {scope.length} 张</h3>
      <div className="reference-targets">{targets.map(t=><label key={t.id}><input type="checkbox" checked={scope.includes(t.id)}
        onChange={()=>{setScope(toggle(scope,t.id));setPlan(undefined);}}/>{t.name}</label>)}</div>
      {overlap&&<p className="annotation-warning">参考图片和待核查图片重复，请取消一侧的勾选。</p>}
      <p>{contourName?'轮廓方案 · '+contourName+'。':'复用已有 SAM 候选或生成新候选。'}{!standard && refineEdges && '用局部超像素的平均光谱修整未核查边缘。'}保留已核查区域。{archive && '同时核对归档模型 '+archive}</p>
      {selected.length>256 && <p role="alert">每次最多选 256 个参考区域，请取消部分勾选。</p>}
      {plan&&<section className="reference-preview">
        <strong>本轮 {plan.examples.length} 条可靠参考 → {targets.filter(t=>scope.includes(t.id)).map(t=>t.name).join('、')}</strong>
        {plan.bands && <details>
          <summary>参考与目标共用 {plan.bands.indices.length} / {plan.bands.total} 个有效波段 · 查看原始编号</summary>
          <p>{plan.bands.indices.map(i => i+1).join('、')}</p>
        </details>}
        <SkippedReferences rows={plan.skipped}/>
        <ReferenceLimits params={plan.params}/>
        <small>参考与候选均需至少 4 个有效像素、有效率 ≥ 80%、离散度 ≤ 0.25。候选还需逐像素支持率 ≥ 80%。
          手动上限只控制距离，仍需通过留组校准和类别差距检查。光谱角不代表识别正确率。</small>
        {plan.external&&<>
          <h3>光谱角匹配 · {plan.external.source.metadata.source} · {plan.external.source.metadata.version}</h3>
          <p>{plan.external.source.metadata.instrument} · {plan.external.source.metadata.conditions} · {plan.external.source.alignment}</p>
          <p>已选独立实物　{plan.external.counts.map(c=>c.name+' '+c.objects+' 件').join('　')}</p>
          <Comparison key={plan.preview} plot={plan.external.plot} unit="nm · 反射率"/>
          <strong className={plan.external.reason?'annotation-warning':''}>{plan.external.reason||'本机核对通过，仅适用于本轮所选样品条件与目标范围'}</strong>
          {plan.external.checks.map((c,i)=><div key={c.key}>{plan.examples[i].image} / {plan.examples[i].region_id} · 已知 {plan.examples[i].name}
            {' → '}{c.closest} ({c.label}) · {c.angle.toFixed(3)}° · 异类差 {c.gap?.toFixed(3)??'不足'} · {c.passed?'相符':'请核对'}</div>)}
        </>}
        {plan.examples.map(r=><div key={r.key}>{r.name} · {r.image} / {r.region_id} · 中位谱 {r.valid}/{r.pixels} px · 方向离散度 {r.spread?.toFixed(3)}</div>)}
      </section>}</>}
      </fieldset>
    </main>
    <footer><span role="status">{busy?'正在核对来源…':error||(manageOnly?'保存授权后返回标注设置':'本轮已选 '+selected.length+' 条 · 仅生成建议')}</span>
      {manageOnly ? null : plan?<button className="annotation-primary" disabled={busy||locked||!plan.examples.length||!!plan.external?.reason} onClick={()=>run('freeze')}>确认范围并准备候选</button>:
        <button className="annotation-primary" disabled={busy||locked||overlap||!!dirty.length||!selected.length||!scope.length||selected.length>256}
          onClick={()=>run('preview')}>{standard?'核对适用范围与曲线':'用已保存核查结果更新推荐'}</button>}
    </footer>
  </dialog>;
}
