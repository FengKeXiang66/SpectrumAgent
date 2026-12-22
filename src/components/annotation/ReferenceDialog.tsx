import { AcquisitionScope } from './ReferenceQuality.tsx';
import { useEffect, useRef, useState } from 'react';
import { automatic, type ReferenceCatalog, type ReferenceRow, type TestDeclaration } from './auto-api.ts';
import { describeAnnotationError, type Label } from './types.ts';

type Props = { id:string; labels:Label[]; targets:{id:string;name:string}[]; locked:boolean;
  crossAcquisition:boolean; setCrossAcquisition(value:boolean):void; close():void };
const source:Record<string,string> = {manual:'人工绘制',manual_l2:'历史人工核查',algorithm:'辅助选区',reclassified:'人工改类',
  sam_manual:'SAM 选区人工赋类', band_manual:'波段选区人工赋类', batch:'批量采纳',folder:'目录采纳',recommendation:'历史建议'};

export default function ReferenceDialog({id,labels,targets,locked,close,crossAcquisition,setCrossAcquisition}:Props) {
  const dialog=useRef<HTMLDialogElement>(null), alive=useRef(false);
  const [rows,setRows]=useState<ReferenceRow[]>([]), [excluded,setExcluded]=useState<ReferenceCatalog['skipped']>([]);
  const [dirty,setDirty]=useState<string[]>([]);
  const [history,setHistory]=useState<TestDeclaration[]>([]);
  const [release,setRelease]=useState('');
  const [grouping,setGrouping]=useState<'object'|'batch'>('object');
  const [busy,setBusy]=useState(true), [error,setError]=useState('');
  const available=(r:ReferenceRow)=>!r.reason && !r.reserved && r.allowed && r.purpose==='reference';
  function show(catalog:ReferenceCatalog) {
    setHistory(catalog.history??[]);setRelease('');
    setRows(catalog.rows);setExcluded(catalog.skipped.filter(row=>!targets.some(t=>t.id===row.cube_id)));setDirty([]);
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
    setDirty([...new Set([...dirty,key])]);
  }
  async function configure(retire?:TestDeclaration){
    if(busy||locked)return;
    setBusy(true);setError('');
    try{
      const changes=rows.filter(r=>dirty.includes(r.key)).map(({key,object_id,batch,purpose,allowed,revision})=>
        ({key,object_id,batch,purpose,allowed,revision}));
      if(retire){
        if(dirty.length||retire.key!==release)return;
        changes.push({key:retire.key,revision:retire.revision,object_id:retire.object_id,
          batch:retire.batch,purpose:'exclude',allowed:false});
      }
      const v=await automatic.references(id,{action:'configure',changes,grouping});
      if(alive.current)show(v);
    }catch(e){setError(describeAnnotationError(e));}
    finally{if(alive.current)setBusy(false);}
  }
  return <dialog ref={dialog} className="reference-dialog" aria-label="项目参考谱" onCancel={e=>{e.preventDefault();if(!busy)close();}}>
    <header><div><h2>项目参考谱</h2>同一件实物的多张照片请使用相同编号。待处理图片无需提前标注。</div>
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
      <h3>核对已保存区域</h3>
      <p>用途与授权保存在当前项目。仅对已授权的区域检查光谱质量，独立测试样品始终排除。</p>
      <AcquisitionScope checked={crossAcquisition} onChange={value=>{
        setCrossAcquisition(value);setError('');
      }}/>
      <p>下方“批次”仅用于划分留组，与采集批次分开记录。</p>
      <label>留组核对 <select value={grouping} disabled={!!dirty.length} onChange={e=>{
        setBusy(true);setGrouping(e.target.value as typeof grouping);
      }}><option value="object">按独立实物</option><option value="batch">按批次及实物</option></select></label>
      {history.length>0&&<section className="reference-preview">
        <strong>仍生效的历史独立测试声明</strong>
        <p>覆盖保存不会解除测试限制。仅在核实原登记有误后解除，解除后仍需另行授权。</p>
        {history.map(h=><div key={h.key}>{h.image} / {h.region_id} · 实物 {h.object_id||'未知'} · 批次 {h.batch||'未知'}{' '}
          {release===h.key?<><button disabled={!!dirty.length} onClick={()=>configure(h)}>确认解除测试限制</button>
            <button onClick={()=>setRelease('')}>取消</button></>:
            <button disabled={!!dirty.length} onClick={()=>setRelease(h.key)}>核对并解除</button>}
        </div>)}
      </section>}
      {rows.length>0&&<table><thead><tr><th>图片 / 区域</th><th>类别与来源</th><th>实物编号</th><th>批次</th><th>用途</th><th>允许参考</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.key}>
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
      {!!dirty.length&&<button onClick={()=>configure()}>保存用途与授权 · {dirty.length} 项</button>}
      {!!excluded.length&&<details><summary>未纳入的图片 · {excluded.length}</summary>
        {excluded.map(r=><p key={r.cube_id}>{r.image} · {r.reason}</p>)}</details>}
      </fieldset>
    </main>
    <footer><span role="status">{busy?'正在核对来源…':error||'保存授权后返回标注设置'}</span>
    </footer>
  </dialog>;
}
